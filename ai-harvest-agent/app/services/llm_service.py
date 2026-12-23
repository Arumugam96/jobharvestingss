"""LLM wrapper with tool-use support for claude, local-LLM (Ollama) and OpenRouter
extraction paths."""
from __future__ import annotations

import asyncio
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import anthropic
import httpx
import structlog
from json_repair import repair_json
from tenacity import (
    retry,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.config import Settings
from app.core.exceptions import LLMError, LLMUnavailableError
from app.models.harvest_run import LlmCallType

logger = structlog.get_logger(__name__)


class _ResponseValidationError(Exception):
    """Raised inside the failover loop when a reachable provider returns an
    unusable payload (e.g. invalid JSON in json_mode). Treated like a provider
    outage so the chain fails over to the next provider (e.g. local → Claude),
    instead of the malformed response killing the whole extraction."""

_PROVIDER_CLAUDE = "claude"
_PROVIDER_OLLAMA = "ollama"
_PROVIDER_OPENROUTER = "openrouter"
# How long every provider (local Ollama, OpenRouter, Claude) is given to return a
# response: 5 minutes. Hardcoded default (not env-configurable by design) — a
# dead/slow server surfaces after this instead of stalling.
_LLM_RESPONSE_TIMEOUT_S = 300.0
_LOCAL_LLM_TIMEOUT_S = _LLM_RESPONSE_TIMEOUT_S
_OPENROUTER_TIMEOUT_S = _LLM_RESPONSE_TIMEOUT_S
# Context window sent with every local Ollama request. Pinned so a large extraction
# prompt isn't silently truncated by a smaller server default; keep it matched to the
# Ollama host's OLLAMA_CONTEXT_LENGTH so the model stays loaded at one size.
_LOCAL_NUM_CTX = 16384
# Anti-loop sampling for small local models (gemma4:e4b). Greedy decoding under
# format=json can lock into an endless whitespace / repeated-item loop, which Ollama
# aborts with HTTP 500 "token repeat limit reached". A mild repeat penalty, a small
# non-zero temperature and an output cap keep generation from running away.
_LOCAL_REPEAT_PENALTY = 1.15
_LOCAL_JSON_TEMPERATURE = 0.1
_LOCAL_NUM_PREDICT = 2048
# One extra attempt with stronger sampling when Ollama aborts a looping prediction.
_LOCAL_LOOP_RETRY_TEMPERATURE = 0.4
_LOCAL_LOOP_RETRY_REPEAT_PENALTY = 1.3
_OLLAMA_REPEAT_LIMIT_MARKER = "token repeat limit"
# Transient local-LLM failures (connection refused/reset, timeout, HTTP 429/5xx) are
# retried in place before the call is given up on: one wait per retry, so
# len(_LOCAL_RETRY_WAITS_S) + 1 attempts in total.
_LOCAL_RETRY_WAITS_S: tuple[float, ...] = (10.0, 30.0)
_LOCAL_RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
# After every attempt of a call has failed, later calls fail fast for this long
# instead of each paying the retries again; once it passes the server is tried
# again (it used to stay switched off for the rest of the run).
_LOCAL_DOWN_COOLDOWN_S = 60.0


def _is_repeat_limit_abort(response: httpx.Response) -> bool:
    """True when Ollama aborted the prediction because the model looped (HTTP 500)."""
    return (
        response.status_code == 500
        and _OLLAMA_REPEAT_LIMIT_MARKER in response.text.lower()
    )


def _local_failure_reason(exc: httpx.TransportError | httpx.HTTPStatusError) -> tuple[str, bool]:
    """(short reason for the error message, whether retrying might help) for a failed
    local-LLM request. A 4xx other than 408/429 (e.g. model not found) won't fix
    itself on retry."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return f"HTTP {status}", status in _LOCAL_RETRYABLE_STATUS
    if isinstance(exc, httpx.ConnectError):
        return "connection refused", True
    if isinstance(exc, httpx.TimeoutException):
        return f"timed out after {_LOCAL_LLM_TIMEOUT_S}s", True
    return f"connection error: {type(exc).__name__}", True


_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

# Tracks tenacity's attempt count for the retry-decorated call made by the
# current extract_json() invocation. A ContextVar (not an instance attribute)
# keeps this race-free across concurrent asyncio tasks (LinkedIn/Naukri/Dice
# scrape concurrently).
_retry_attempts: ContextVar[int] = ContextVar("llm_retry_attempts", default=0)


def _track_attempt(retry_state: Any) -> None:
    """Tenacity ``after`` hook: record the attempt number in the per-task ContextVar."""
    _retry_attempts.set(retry_state.attempt_number)


# ── Token usage tracking ──────────────────────────────────────────────────────

@dataclass
class _ProviderUsage:
    """Cumulative token counters for one provider (Claude or Ollama or openrouter)."""
    calls:         int = 0
    input_tokens:  int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        """Input plus output tokens."""
        return self.input_tokens + self.output_tokens

    def as_dict(self) -> dict[str, int]:
        """Counters (calls, input/output/total tokens) as a plain dict."""
        return {
            "calls":         self.calls,
            "input_tokens":  self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens":  self.total_tokens,
        }


def empty_usage_summary() -> dict[str, dict[str, int]]:
    """Zeroed usage summary shape — used by callers that never touched an
    LLMService instance (e.g. a harvest run that hit no LLM fallback)."""
    zero = _ProviderUsage().as_dict()
    return {
        "claude": dict(zero),
        "ollama": dict(zero),
        "openrouter": dict(zero),
        "total": dict(zero),
    }


# ── Tool definitions the LLM can call ────────────────────────────────────────────

HARVEST_TOOLS: list[dict[str, Any]] = [
    {
        "name": "navigate",
        "description": "Navigate the browser to a URL and get the page content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The URL to navigate to"},
                "wait_until": {
                    "type": "string",
                    "enum": ["load", "networkidle", "domcontentloaded"],
                    "description": "When to consider navigation complete",
                    "default": "networkidle",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "click",
        "description": "Click an element on the current page by CSS selector.",
        "input_schema": {
            "type": "object",
            "properties": {
                "selector": {"type": "string", "description": "CSS selector of the element to click"},
            },
            "required": ["selector"],
        },
    },
    {
        "name": "extract_data",
        "description": "Extract structured data from the current page content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "schema": {
                    "type": "object",
                    "description": "JSON schema describing the data to extract",
                },
                "instructions": {
                    "type": "string",
                    "description": "Natural language extraction instructions",
                },
            },
            "required": ["instructions"],
        },
    },
    {
        "name": "scroll",
        "description": "Scroll the page to load more content (infinite scroll).",
        "input_schema": {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "description": "Number of scroll actions", "default": 3},
            },
        },
    },
    {
        "name": "fill_form",
        "description": "Fill a form and submit it.",
        "input_schema": {
            "type": "object",
            "properties": {
                "fields": {
                    "type": "object",
                    "description": "Mapping of CSS selector → value",
                },
                "submit_selector": {
                    "type": "string",
                    "description": "CSS selector of the submit button",
                },
            },
            "required": ["fields", "submit_selector"],
        },
    },
    {
        "name": "finish",
        "description": "Signal that harvesting is complete and return the final structured result.",
        "input_schema": {
            "type": "object",
            "properties": {
                "data": {
                    "type": "object",
                    "description": "The final harvested and structured data",
                },
                "summary": {
                    "type": "string",
                    "description": "Brief summary of what was harvested",
                },
                "pages_visited": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of URLs visited",
                },
            },
            "required": ["data", "summary"],
        },
    },
]


class LLMMessage:
    """Helper to build messages list."""

    @staticmethod
    def user(content: str) -> dict[str, Any]:
        """Build a user-role message with plain-text content."""
        return {"role": "user", "content": content}

    @staticmethod
    def assistant(content: str) -> dict[str, Any]:
        """Build an assistant-role message with plain-text content."""
        return {"role": "assistant", "content": content}

    @staticmethod
    def tool_result(tool_use_id: str, content: str) -> dict[str, Any]:
        """Build the user-role message that returns a tool's output to Claude.

        ``tool_use_id`` must match the id of the tool_use block being answered.
        """
        return {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": content,
                }
            ],
        }


class LLMService:
    """Anthropic Claude/openrouter/LocalLLM client with retry logic and tool-use support."""

    def __init__(self, settings: Settings) -> None:
        """Copy provider settings (Claude, local Ollama, OpenRouter) and zero usage counters.

        Creates the AsyncAnthropic client eagerly; no network call is made here.
        """
        self._anthropic_api_key = settings.anthropic_api_key
        self.anthropic_client = anthropic.AsyncAnthropic(
            api_key=settings.anthropic_api_key, timeout=_LLM_RESPONSE_TIMEOUT_S
        )
        self.anthropic_model = settings.anthropic_model
        self.anthropic_max_tokens = settings.anthropic_max_tokens
        self.anthropic_temperature = settings.anthropic_temperature
        self._extraction_llm_model = settings.extraction_llm_model
        self._local_llm_url = settings.local_llm_url
        self._local_llm_model = settings.local_llm_model
        # monotonic time until which the local LLM is treated as down (0 = up)
        self._local_llm_down_until = 0.0
        self._openrouter_api_key = settings.openrouter_api_key
        self._openrouter_model = settings.openrouter_model
        self._extraction_fallback_model = settings.extraction_fallback_model
        self._debug_seq = 0
        self._usage: dict[str, _ProviderUsage] = {
            _PROVIDER_CLAUDE: _ProviderUsage(),
            _PROVIDER_OLLAMA: _ProviderUsage(),
            _PROVIDER_OPENROUTER: _ProviderUsage(),
        }
        self._call_log: list[dict[str, Any]] = []

    def get_call_log(self) -> list[dict[str, Any]]:
        """Per-call audit log recorded by extract_json() so far (this instance's
        lifetime) — provider, model, prompt/response text, tokens, latency,
        success/error, retry count. Independent of the file-based debug
        artifact, which only exists when a debug_dir is passed."""
        return list(self._call_log)

    def _record_usage(self, provider: str, input_tokens: int, output_tokens: int) -> None:
        """Add one call and its token counts to the provider's cumulative usage bucket."""
        bucket = self._usage.setdefault(provider, _ProviderUsage())
        bucket.calls += 1
        bucket.input_tokens += input_tokens or 0
        bucket.output_tokens += output_tokens or 0

    def get_usage_summary(self) -> dict[str, dict[str, int]]:
        """Cumulative token usage recorded by this LLMService instance so far,
        broken down per provider (claude / ollama / openrouter) plus a combined
        total. Scoped to this instance's lifetime — callers that create one
        LLMService per harvest run get a per-run total for free."""
        claude = self._usage.get(_PROVIDER_CLAUDE, _ProviderUsage())
        ollama = self._usage.get(_PROVIDER_OLLAMA, _ProviderUsage())
        openrouter = self._usage.get(_PROVIDER_OPENROUTER, _ProviderUsage())
        return {
            "claude": claude.as_dict(),
            "ollama": ollama.as_dict(),
            "openrouter": openrouter.as_dict(),
            "total": {
                "calls":         claude.calls + ollama.calls + openrouter.calls,
                "input_tokens":  claude.input_tokens + ollama.input_tokens + openrouter.input_tokens,
                "output_tokens": claude.output_tokens + ollama.output_tokens + openrouter.output_tokens,
                "total_tokens":  claude.total_tokens + ollama.total_tokens + openrouter.total_tokens,
            },
        }

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_not_exception_type(LLMUnavailableError),
        reraise=True,
        after=_track_attempt,
    )
    async def complete(
        self,
        messages: list[dict[str, Any]],
        system: str = "",
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
    ) -> anthropic.types.Message:
        """Call Claude and return the raw Message."""
        try:
            kwargs: dict[str, Any] = {
                "model": model or self.anthropic_model,
                "max_tokens": self.anthropic_max_tokens,
                "messages": messages,
            }
            if system:
                kwargs["system"] = system
            if tools:
                kwargs["tools"] = tools
            response = await self.anthropic_client.messages.create(**kwargs)
            self._record_usage(
                _PROVIDER_CLAUDE,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            logger.debug(
                "llm_response",
                stop_reason=response.stop_reason,
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
            )
            return response
        except anthropic.APIError as exc:
            # Provider-level failure — surface the raw Anthropic error and stop
            # everything that depends on the LLM (see LLMUnavailableError).
            raise LLMUnavailableError(f"Anthropic API error: {exc}") from exc

    async def complete_text(self, prompt: str, system: str = "", model: str | None = None) -> str:
        """Convenience wrapper returning plain text, routed through the centrally
        configured provider (EXTRACTION_LLM_MODEL) — see generate_text(). `model`
        overrides the Claude model id only (ignored for local/OpenRouter)."""
        text, _in, _out, _provider, anthropic_model = await self.generate_text(
            prompt, system, json_mode=False, model=model,
        )
        return text

    async def generate_text(
        self,
        prompt: str,
        system: str = "",
        *,
        json_mode: bool = False,
        model: str | None = None,
    ) -> tuple[str, int, int, str, str]:
        """Free-text (or JSON) generation routed through the centrally configured
        provider — Returns (text, input_tokens, output_tokens, provider, model). Set
        json_mode=True to ask the provider for a JSON object (Ollama format=json /
        OpenRouter response_format); leave False for plain text. `model` overrides
        the model id ONLY when the provider in use is Claude (local/OpenRouter models
        always come from config).
        """
        text, provider, resolved, input_tokens, output_tokens = await self._complete_text_with_failover(
            prompt, system, json_mode=json_mode, llm_model=model, log_calls=False,
        )
        return text, input_tokens, output_tokens, provider, resolved

    # ── Provider selection ────────────────────────────────────────────────────

    def resolve_target(self) -> tuple[str, str]:
        """Public accessor for the centrally configured (provider, model) pair —
        the same selection extraction and generation use. Callers (e.g.
        OutreachService) use it to stamp the provider/model on an audit row even
        when the call itself fails before generate_text() can report them back."""
        return self._resolve_target_string(self._extraction_llm_model)

    def provider_chain(self) -> list[tuple[str, str]]:
        """Public accessor for the ordered (provider, model) failover chain —
        lets callers check a provider is configured before relying on it."""
        return self._llm_chain()

    def provider_ready(self, provider: str) -> bool:
        """Whether ``provider`` has the credentials / endpoint it needs: Claude and
        OpenRouter need an API key; a local (Ollama) provider only needs a URL —
        reachability is learned on the first call (the circuit breaker)."""
        if provider == _PROVIDER_CLAUDE:
            return bool(self._anthropic_api_key)
        if provider == _PROVIDER_OPENROUTER:
            return bool(self._openrouter_api_key)
        return bool(self._local_llm_url)

    def _resolve_target_string(self, raw: str) -> tuple[str, str]:
        """
        Map a provider-selection string to (provider, model), with LOCAL_LLM_URL /
        LOCAL_LLM_MODEL as the local-LLM connection details and OPENROUTER_MODEL as
        the OpenRouter default:

          ""                          -> Claude, using the default anthropic_model
          "claude"                    -> Claude, using the default anthropic_model
          "ollama"                    -> local LLM at local_llm_url, model = local_llm_model
          "openrouter"                -> OpenRouter, model = openrouter_model
          anything else               -> local LLM at local_llm_url, using that value
                                          as the model name

        Matching is case-insensitive. There is no inline model-id form: a specific
        Claude / OpenRouter model is chosen via ANTHROPIC_MODEL / OPENROUTER_MODEL,
        so values like "claude-opus-4-8" or "openrouter/<id>" are local model names.
        """
        raw = (raw or "").strip()
        lowered = raw.lower()
        if not raw or lowered == _PROVIDER_CLAUDE:
            return _PROVIDER_CLAUDE, self.anthropic_model
        if lowered == _PROVIDER_OLLAMA:
            return _PROVIDER_OLLAMA, self._local_llm_model
        if lowered == _PROVIDER_OPENROUTER:
            return _PROVIDER_OPENROUTER, self._openrouter_model
        return _PROVIDER_OLLAMA, raw

    def _llm_chain(self) -> list[tuple[str, str]]:
        """Ordered (provider, model) pairs to try: the primary extraction target
        first, then AT MOST ONE configured fallback (EXTRACTION_FALLBACK_MODEL).
        The fallback is skipped when unset or when it resolves to the same provider
        as the primary — so the worst case is one extra call, never a long chain."""
        primary = self._resolve_target_string(self._extraction_llm_model)
        chain = [primary]
        fb_raw = (self._extraction_fallback_model or "").strip()
        if fb_raw:
            fallback = self._resolve_target_string(fb_raw)
            if fallback[0] != primary[0]:
                chain.append(fallback)
        return chain

    async def _complete_text_with_failover(
        self,
        prompt: str,
        system: str,
        *,
        json_mode: bool,
        call_type: str = LlmCallType.JOB_HARVEST,
        job_url: str | None = None,
        llm_model: str | None = None,
        log_calls: bool = True,
        validate: "Callable[[str], None] | None" = None,
    ) -> tuple[str, str, str, int | None, int | None]:
        """
        Tries the two-provider chain (local first, then the single configured fallback)
        until one returns text; only LLMUnavailableError (provider down) triggers
        failover — any other error propagates immediately. Raises
        LLMUnavailableError only when EVERY provider in the chain is unavailable.

        When log_calls=True (extraction) a call-log entry is appended for EVERY
        attempt, so the failed-local + successful-fallback pair are both visible in
        the llm_calls audit. generate_text passes log_calls=False to preserve its
        original behaviour (its outreach audit row is written separately by the
        caller). ``llm_model`` overrides the model id only for a Claude provider in
        the chain; other providers keep their configured model. Returns
        (text, provider, model, input_tokens, output_tokens)."""
        chain = self._llm_chain()
        last_exc: LLMUnavailableError | None = None
        for provider, model in chain:
            if provider == _PROVIDER_CLAUDE and llm_model:
                model = llm_model
            retry_token = _retry_attempts.set(0)
            start = time.monotonic()
            # Wall-clock instant this provider attempt began — recorded on the
            # call-log entry so llm_calls.called_at reflects when the call actually
            # happened, not when the end-of-run batch INSERT wrote the row.
            # (start/latency use time.monotonic(), which is not a wall clock.)
            called_at = datetime.now(timezone.utc)
            text: str | None = None
            input_tokens: int | None = None
            output_tokens: int | None = None
            error_message: str | None = None
            success = False
            try:
                if provider == _PROVIDER_OLLAMA:
                    text, input_tokens, output_tokens = await self._complete_text_local(
                        prompt, system, model, json_mode=json_mode
                    )
                elif provider == _PROVIDER_OPENROUTER:
                    text, input_tokens, output_tokens = await self._complete_text_openrouter(
                        prompt, system, model, json_mode=json_mode
                    )
                else:
                    response = await self.complete(
                        messages=[LLMMessage.user(prompt)], system=system, model=model
                    )
                    text = self.get_text(response)
                    input_tokens, output_tokens = response.usage.input_tokens, response.usage.output_tokens
                # A reachable provider can still return an unusable payload (e.g.
                # invalid/truncated JSON from a flaky local model). Validate before
                # accepting so we fail over to the next provider instead of letting
                # the bad response kill the extraction.
                if validate is not None:
                    try:
                        validate(text or "")
                    except Exception as vexc:
                        raise _ResponseValidationError(str(vexc)) from vexc
                success = True
                return text, provider, model, input_tokens, output_tokens
            except LLMUnavailableError as exc:
                # Provider is down — record it and fall through to the next in the chain.
                last_exc = exc
                error_message = str(exc)
                logger.warning(
                    "llm_provider_unavailable_failover", provider=provider, model=model, error=str(exc),
                )
            except _ResponseValidationError as exc:
                # Reachable but returned an unusable payload — fail over like an outage.
                last_exc = LLMUnavailableError(f"{provider} returned an unusable response: {exc}")
                error_message = str(exc)
                logger.warning(
                    "llm_response_invalid_failover", provider=provider, model=model, error=str(exc),
                )
            except Exception as exc:
                # Not a provider outage (e.g. malformed response) — do NOT fail over.
                error_message = str(exc)
                raise
            finally:
                if log_calls:
                    self._call_log.append({
                        "provider": provider,
                        "model": model,
                        "prompt": prompt,
                        "response": text,
                        "prompt_chars": len(prompt),
                        "response_chars": len(text) if text else 0,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "latency_ms": int((time.monotonic() - start) * 1000),
                        "called_at": called_at,
                        "success": success,
                        "error_message": error_message,
                        "retry_count": max(0, _retry_attempts.get() - 1),
                        "job_url": job_url,
                        "call_type": call_type,
                    })
                _retry_attempts.reset(retry_token)
        # Every provider in the chain was unavailable.
        raise last_exc if last_exc is not None else LLMUnavailableError(
            "no extraction provider is configured"
        )

    def _local_llm_unavailable_msg(self, model: str, url: str, reason: str) -> str:
        """User-facing error text for a down local LLM (``url`` is accepted but unused)."""
        name = self._local_llm_model or model
        return (
            f"SightSpectrum's Local LLM '{name}' is unavailable ({reason}) — the server "
            f"may be shut down. Contact the admin team."
        )

    async def _post_local(self, url: str, payload: dict[str, Any]) -> httpx.Response:
        """POST one generate request to Ollama (status is checked by the caller)."""
        async with httpx.AsyncClient(timeout=_LOCAL_LLM_TIMEOUT_S) as client:
            return await client.post(url, json=payload)

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        # Server outages (connection/timeout/HTTP errors) are retried inside the
        # method with their own backoff and surface as LLMUnavailableError —
        # don't retry those a second time here.
        retry=retry_if_not_exception_type(LLMUnavailableError),
        reraise=True,
        after=_track_attempt,
    )
    async def _complete_text_local(
        self, prompt: str, system: str, model: str, json_mode: bool = True
    ) -> tuple[str, int, int]:
        """Call a locally-deployed Ollama model. Returns (text, prompt_eval_count, eval_count).

        json_mode=True forces Ollama's JSON output (format=json) — correct for
        extraction and the outreach email. Pass False for free-text generation
        (harvest strategy planning, LinkedIn messages) so the model isn't coerced
        into emitting JSON."""
        url = f"{self._local_llm_url.rstrip('/')}/api/generate"

        # Short cooldown after a call exhausted all its retries — fail fast until it
        # passes, then try the server again (it is not switched off for the run).
        cooldown_left = self._local_llm_down_until - time.monotonic()
        if cooldown_left > 0:
            raise LLMUnavailableError(
                self._local_llm_unavailable_msg(
                    model, url, f"failed recently; retrying in {int(cooldown_left) + 1}s"
                )
            )

        # num_ctx pins the context window so a large extraction prompt isn't truncated;
        # repeat_penalty / num_predict guard against runaway repetition loops.
        options: dict[str, Any] = {
            "num_ctx": _LOCAL_NUM_CTX,
            "repeat_penalty": _LOCAL_REPEAT_PENALTY,
            "num_predict": _LOCAL_NUM_PREDICT,
        }
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "stream": False,
            "options": options,
        }
        if json_mode:
            payload["format"] = "json"
            options["temperature"] = _LOCAL_JSON_TEMPERATURE
        if system:
            payload["system"] = system

        logger.info("local_llm_request_started", model=model, prompt_chars=len(prompt))
        max_attempts = len(_LOCAL_RETRY_WAITS_S) + 1
        attempt = 0
        while True:
            attempt += 1
            _retry_attempts.set(attempt)  # call-log retry_count reflects these retries
            try:
                response = await self._post_local(url, payload)
                if _is_repeat_limit_abort(response):
                    # The model looped on this prompt — the server is healthy. Retry once
                    # with stronger anti-repetition sampling before giving up on it.
                    logger.warning(
                        "local_llm_repeat_loop_retry", model=model, prompt_chars=len(prompt),
                    )
                    options["temperature"] = _LOCAL_LOOP_RETRY_TEMPERATURE
                    options["repeat_penalty"] = _LOCAL_LOOP_RETRY_REPEAT_PENALTY
                    response = await self._post_local(url, payload)
                    if _is_repeat_limit_abort(response):
                        # Still looping: give up on THIS prompt only. No cooldown —
                        # the server is fine and later calls should go through.
                        logger.error(
                            "local_llm_repeat_loop_aborted", model=model, prompt_chars=len(prompt),
                        )
                        raise LLMUnavailableError(
                            f"Local LLM '{model}' got stuck in a repetition loop on this prompt "
                            f"(token repeat limit reached)"
                        )
                response.raise_for_status()
                break
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                reason, retryable = _local_failure_reason(exc)
                if retryable and attempt < max_attempts:
                    wait_s = _LOCAL_RETRY_WAITS_S[attempt - 1]
                    logger.warning(
                        "local_llm_retry", url=url, model=model, attempt=attempt,
                        max_attempts=max_attempts, wait_s=wait_s, reason=reason,
                    )
                    await asyncio.sleep(wait_s)
                    continue
                self._local_llm_down_until = time.monotonic() + _LOCAL_DOWN_COOLDOWN_S
                logger.error(
                    "local_llm_unavailable", url=url, model=model, attempts=attempt,
                    reason=reason, cooldown_s=_LOCAL_DOWN_COOLDOWN_S,
                    body=exc.response.text[:300] if isinstance(exc, httpx.HTTPStatusError) else None,
                )
                raise LLMUnavailableError(
                    self._local_llm_unavailable_msg(model, url, reason)
                ) from exc

        data = response.json()
        prompt_eval_count = data.get("prompt_eval_count", 0)
        eval_count = data.get("eval_count", 0)
        self._record_usage(_PROVIDER_OLLAMA, prompt_eval_count, eval_count)
        logger.info(
            "local_llm_request_succeeded", url=url, model=model,
            prompt_eval_count=prompt_eval_count,
            eval_count=eval_count, total_duration_ns=data.get("total_duration"),
        )
        return data.get("response", ""), prompt_eval_count, eval_count

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        # Provider down/unavailable → fail fast rather than retrying.
        retry=retry_if_not_exception_type(LLMUnavailableError),
        reraise=True,
        after=_track_attempt,
    )
    async def _complete_text_openrouter(
        self, prompt: str, system: str, model: str, json_mode: bool = True
    ) -> tuple[str, int, int]:
        """Call an OpenRouter chat-completions model (OpenAI-compatible REST API).
        Returns (text, prompt_tokens, completion_tokens).

        json_mode=True requests a JSON object (response_format) — correct for
        extraction and the outreach email. Pass False for free-text generation."""
        if not self._openrouter_api_key:
            raise LLMUnavailableError("OpenRouter extraction requested but OPENROUTER_API_KEY is not set")

        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        headers = {
            "Authorization": f"Bearer {self._openrouter_api_key}",
            "Content-Type": "application/json",
        }

        logger.info("openrouter_request_started", model=model, prompt_chars=len(prompt))
        try:
            async with httpx.AsyncClient(timeout=_OPENROUTER_TIMEOUT_S) as client:
                response = await client.post(_OPENROUTER_URL, json=payload, headers=headers)
            response.raise_for_status()
        except httpx.ConnectError as exc:
            logger.error("openrouter_connection_failed", model=model, error=str(exc))
            raise LLMUnavailableError(f"OpenRouter unreachable: {exc}") from exc
        except httpx.TimeoutException as exc:
            logger.error("openrouter_timeout", model=model, timeout_s=_OPENROUTER_TIMEOUT_S)
            raise LLMUnavailableError(f"OpenRouter ({model}) timed out after {_OPENROUTER_TIMEOUT_S}s") from exc
        except httpx.HTTPStatusError as exc:
            logger.error(
                "openrouter_http_error", model=model,
                status=exc.response.status_code, body=exc.response.text[:300],
            )
            raise LLMUnavailableError(
                f"OpenRouter returned HTTP {exc.response.status_code}: {exc.response.text[:300]}"
            ) from exc

        data = response.json()
        if data.get("error"):
            # OpenRouter can return HTTP 200 with an inline error object (e.g. the
            # requested model/provider is unavailable) — surface it as a failure
            # rather than passing an empty completion on to JSON parsing.
            logger.error("openrouter_inline_error", model=model, error=data["error"])
            raise LLMUnavailableError(f"OpenRouter error: {data['error']}")

        choices = data.get("choices") or []
        text = choices[0]["message"].get("content", "") if choices else ""
        usage = data.get("usage") or {}
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        self._record_usage(_PROVIDER_OPENROUTER, prompt_tokens, completion_tokens)
        logger.info(
            "openrouter_request_succeeded", model=model,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        )
        return text or "", prompt_tokens, completion_tokens

    def _save_extraction_debug_artifact(
        self, debug_dir: str | Path | None, provider: str, model: str, prompt: str, response_text: str,
    ) -> None:
        """Persist the raw request/response for a caller-supplied debug directory
        (e.g. data/debug/linkedin). No-op when debug_dir is not provided, so
        callers that don't need this (scraper_agent, harvest_agent) are unaffected."""
        if not debug_dir:
            return
        try:
            d = Path(debug_dir)
            d.mkdir(parents=True, exist_ok=True)
            self._debug_seq += 1
            stamp = f"{int(time.time())}_{self._debug_seq:04d}"
            artifact_path = d / f"llm_extraction_{provider}_{stamp}.json"
            artifact_path.write_text(
                json.dumps(
                    {
                        "provider": provider,
                        "model": model,
                        "prompt_chars": len(prompt),
                        "response_chars": len(response_text),
                        "prompt": prompt,
                        "response": response_text,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            logger.debug("llm_extraction_debug_saved", path=str(artifact_path))
        except Exception as exc:
            logger.debug("llm_extraction_debug_save_failed", error=str(exc))

    async def extract_json(
        self,
        content: str,
        schema_description: str,
        system: str = "",
        debug_dir: str | Path | None = None,
        job_url: str | None = None,
        call_type: str = "job_harvest",
    ) -> dict[str, Any]:
        """
        Ask the configured extraction LLM (Claude or a local Ollama model,
        selected via EXTRACTION_LLM_MODEL) to extract structured JSON from
        arbitrary content. Returns the same dict shape regardless of provider.

        job_url is an optional correlation key (e.g. the LinkedIn job this
        call is extracting for) recorded on the call-log entry — see
        get_call_log().

        call_type tags which workflow this call belongs to for the llm_calls
        audit table — one of LlmCallType's values (models.harvest_run). Defaults
        to "job_harvest"; contact-extraction callers pass "contact_harvest".
        Stamped onto the call-log entry so bulk_insert_llm_calls persists it.
        """
        prompt = (
            f"Extract the following data from the content below.\n\n"
            f"Schema: {schema_description}\n\n"
            f"Content:\n{content}\n\n"
            f"Return only valid JSON, no explanation."
        )
        logger.info(
            "llm_extraction_started",
            providers=[p for p, _ in self._llm_chain()],
            content_chars=len(content), prompt_chars=len(prompt),
        )

        # Clean markdown fences and parse. Passed to the failover helper as a
        # validator so a provider returning invalid JSON (e.g. a flaky local model)
        # triggers failover to the next provider (e.g. Claude) instead of killing
        # the extraction — a reachable-but-garbage response is no longer terminal.
        def _clean_and_parse(raw: str) -> dict[str, Any]:
            """Strip a leading markdown code fence and parse the reply as a JSON object.

            On a decode error, falls back to json_repair and returns the repair only if it is a
            non-empty dict; otherwise the JSONDecodeError is re-raised so failover moves on.
            A reply that parses to a non-object (array / scalar) raises ValueError, which
            the failover loop treats as an invalid response.
            """
            cleaned = (raw or "").strip()
            logger.debug(f"raw response from the LLM before cleaning = {cleaned}")
            if cleaned.startswith("```"):
                # "```json\n{...}\n```" -> drop the fence line; a fence with no
                # newline ("```{...}```") -> drop just the backticks.
                body = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
                cleaned = body.rsplit("```", 1)[0]
            try:
                parsed = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                repaired = repair_json(cleaned, return_objects=True)
                if isinstance(repaired, dict) and repaired:
                    logger.warning(
                        "llm_extraction_json_repaired",
                        error=str(exc), repaired_fields=list(repaired.keys()),
                    )
                    return repaired
                raise
            if not isinstance(parsed, dict):
                raise ValueError(f"expected a JSON object, got {type(parsed).__name__}")
            return parsed

        # Provider failover + per-attempt call-log recording live in the shared
        # helper. Only LLMUnavailableError (every provider down OR every provider
        # returned invalid JSON) escapes as such; other errors wrap as LLMError.
        try:
            text, provider, model, _in, _out = await self._complete_text_with_failover(
                prompt, system, json_mode=True, call_type=call_type, job_url=job_url,
                validate=_clean_and_parse,
            )
        except LLMUnavailableError as exc:
            # Every provider in the chain was down / returned garbage. Propagate
            # AS LLMUnavailableError (not wrapped into LLMError) so callers that
            # halt the whole run on an outage still see the right type. Must be
            # caught before LLMError below — LLMUnavailableError subclasses it.
            logger.warning("llm_extraction_all_providers_failed", error=str(exc))
            raise
        except LLMError:
            raise
        except Exception as exc:
            logger.error("llm_extraction_request_failed", error=str(exc))
            raise LLMError(f"extraction request failed: {exc}") from exc

        logger.info(
            "llm_extraction_response_received", provider=provider, model=model,
            response_chars=len(text),
        )
        self._save_extraction_debug_artifact(debug_dir, provider, model, prompt, text)

        # Validated already inside the failover loop, so this parse succeeds.
        parsed = _clean_and_parse(text)
        logger.info(
            "llm_extraction_succeeded", provider=provider, model=model,
            extracted_fields=list(parsed.keys()),
        )
        return parsed

    def get_tool_use(
        self, response: anthropic.types.Message
    ) -> tuple[str, str, dict[str, Any]] | None:
        """Return (tool_use_id, tool_name, tool_input) if the model wants to use a tool."""
        for block in response.content:
            if block.type == "tool_use":
                return block.id, block.name, block.input  # type: ignore[union-attr]
        return None

    def get_text(self, response: anthropic.types.Message) -> str:
        """Extract plain text from a response."""
        for block in response.content:
            if block.type == "text":
                return block.text
        return ""
