"""Optional LLM step, through the main app's LLMService (whichever provider
EXTRACTION_LLM_MODEL selects — a local Ollama model by default).

Returns None when D365_LLM_ENABLED is off or the call fails, so callers fall back to
rule-based extraction / template emails.
"""
from __future__ import annotations

import json
import logging
import re
from typing import TypeVar

from json_repair import repair_json
from pydantic import BaseModel, Field, ValidationError

from app.config import get_settings as get_app_settings
from app.dynamic365.config import get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

_SYSTEM = (
    "You extract sales-intelligence data for a Microsoft Dynamics 365 partner. "
    "Use only facts stated in the page. Leave a field null when the page does not state it. "
    "Dates must be ISO YYYY-MM-DD. Reply with one JSON object only."
)


def _service():
    from app.services.llm_service import LLMService  # only imported when the LLM is enabled

    return LLMService(get_app_settings())


async def extract(schema: type[T], instructions: str, content: str, source_url: str) -> T | None:
    s = get_settings()
    if not s.llm_enabled:
        return None
    if len(content) > s.llm_max_input_chars:
        log.info("Content for %s is %d chars; sending first %d", source_url, len(content), s.llm_max_input_chars)
        content = content[: s.llm_max_input_chars]
    prompt = (
        f"{instructions}\n\nReturn JSON matching this JSON Schema:\n"
        f"{json.dumps(schema.model_json_schema())}\n\nSource URL: {source_url}\n\n<page>\n{content}\n</page>"
    )
    try:
        text, *_ = await _service().generate_text(prompt, _SYSTEM, json_mode=True)
        return schema.model_validate(json.loads(repair_json(text)))
    except (ValidationError, ValueError) as e:
        log.warning("LLM output for %s did not match %s: %s", source_url, schema.__name__, e)
    except Exception as e:  # provider down / timeout -> rules fallback
        log.error("LLM extraction failed for %s: %s", source_url, e)
    return None


class _Relevant(BaseModel):
    relevant: list[int] = Field(
        default_factory=list, description="The [n] numbers of the results that are about the keyword"
    )


_RELEVANCE_INSTRUCTIONS = (
    'A user searched public tender and news sites for: "{keyword}". Below are the numbered '
    "search results (title and snippet). Return the numbers of the results that are genuinely "
    "about what the user searched for. Treat spelling variants, singular/plural and "
    "abbreviations as the same thing (e.g. 'dynamic 365' = 'Microsoft Dynamics 365' = 'D365'). "
    "Leave out results that only share a word with the search (e.g. a 'Dynamic Market' notice "
    "for 'dynamic 365'). If none are relevant, return an empty list."
)
# Small local models: keep each result short so a batch fits the context window.
_RELEVANCE_SNIPPET_CHARS = 300
_WS = re.compile(r"\s+")


async def judge_relevance(keyword: str, texts: list[str]) -> list[int] | None:
    """Which search results are about `keyword`, decided by the LLM from each result's text
    (title + snippet as the site shows it). Returns the indexes to keep, in order; None when
    the LLM is disabled or fails, so the caller keeps the site's results unfiltered."""
    if not texts:
        return []
    snippets = [_WS.sub(" ", t or "").strip()[:_RELEVANCE_SNIPPET_CHARS] for t in texts]
    listing = "\n".join(f"[{i}] {s}" for i, s in enumerate(snippets))
    result = await extract(
        _Relevant, _RELEVANCE_INSTRUCTIONS.format(keyword=keyword.strip()), listing, f"keyword search: {keyword}"
    )
    if result is None:
        return None
    keep = sorted({i for i in result.relevant if 0 <= i < len(texts)})
    log.info("LLM kept %d of %d results for %r", len(keep), len(texts), keyword)
    return keep


async def complete(prompt: str, system: str, max_tokens: int = 4000) -> str | None:
    if not get_settings().llm_enabled:
        return None
    try:
        text, *_ = await _service().generate_text(prompt, system)
    except Exception as e:
        log.error("LLM completion failed: %s", e)
        return None
    return text.strip() or None
