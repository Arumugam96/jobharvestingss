
"""Standalone checks and load tests for the LLM configured in .env.

Usage:
    python check_local_llm.py
    python check_local_llm.py health

    # Concurrent load testing
    python check_local_llm.py load
    python check_local_llm.py load --requests 20 --concurrency 5
    python check_local_llm.py load --requests 50 --concurrency 10 --timeout 300

    # Outreach email prompt testing
    python check_local_llm.py email
    python check_local_llm.py email --variant short --job naukri_new --runs 3
    python check_local_llm.py email --show-prompt

Load testing sends requests directly to the configured Ollama server.
Email testing continues to use LLMService and the production provider routing.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import re
import statistics
import sys
import time

import httpx

from app.config import get_settings
from app.prompts import outreach_prompts
from app.services.llm_service import LLMService
from app.services.outreach_service import OutreachService


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------

def configure_console() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")


def model_matches(configured_model: str, available_models: list[str]) -> bool:
    """Match Ollama model names, allowing an omitted :latest tag."""
    configured = configured_model.strip()

    if configured in available_models:
        return True

    if ":" not in configured:
        return f"{configured}:latest" in available_models

    return False


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

async def check_health(
    url: str,
    model: str,
) -> bool:
    print(f"LOCAL_LLM_URL   = {url}")
    print(f"LOCAL_LLM_MODEL = {model}")
    print()

    timeout = httpx.Timeout(90.0)

    async with httpx.AsyncClient(timeout=timeout) as client:

        # 1. Server connectivity
        print(f"[1/3] Checking Ollama server at {url} ...")

        try:
            response = await client.get(f"{url}/api/tags")
            response.raise_for_status()

        except httpx.ConnectError as exc:
            print(f"FAILED: Cannot connect to Ollama: {exc}")
            print("Check whether Ollama is running.")
            return False

        except httpx.HTTPError as exc:
            print(f"FAILED: Ollama server returned an error: {exc}")
            return False

        print("OK: Ollama server is reachable.")

        # 2. Model availability
        print(f"\n[2/3] Checking model '{model}' ...")

        try:
            available_models = [
                item.get("name", "")
                for item in response.json().get("models", [])
            ]

        except (ValueError, AttributeError) as exc:
            print(f"FAILED: Invalid model-list response: {exc}")
            return False

        if not model_matches(model, available_models):
            print(f"FAILED: Model '{model}' not found.")
            print(f"Available models: {available_models}")
            return False

        print("OK: Model is available.")

        # 3. Real generation
        print("\n[3/3] Testing real generation ...")

        payload = {
            "model": model,
            "prompt": "generate a large paragraph explaining how the natural language has been evolved in the today's generation. not less than 1k words",
            "stream": False,
        }

        try:
            response = await client.post(
                f"{url}/api/generate",
                json=payload,
            )
            response.raise_for_status()

            result = response.json()

        except httpx.TimeoutException:
            print("FAILED: Generation timed out after 90 seconds.")
            return False

        except httpx.HTTPError as exc:
            print(f"FAILED: Generation request failed: {exc}")
            return False

        except ValueError as exc:
            print(f"FAILED: Invalid generation response: {exc}")
            return False

        generated_text = result.get("response", "").strip()

        print(f"OK: Model responded: {generated_text!r}")
        print("\nLocal LLM health check passed.")

        return True


# ---------------------------------------------------------------------------
# Concurrent load testing
# ---------------------------------------------------------------------------

async def generate_request(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    request_id: int,
    semaphore: asyncio.Semaphore,
    prompt: str,
) -> dict:

    payload = {
        "model": model,
        "prompt": f"Request ID: {request_id}\n{prompt}",
        "stream": False,
    }

    async with semaphore:

        start = time.perf_counter()

        try:
            response = await client.post(
                f"{url}/api/generate",
                json=payload,
            )

            response.raise_for_status()

            result = response.json()

            elapsed = time.perf_counter() - start

            return {
                "request_id": request_id,
                "status": "success",
                "duration": elapsed,
                "response": result.get("response", "").strip(),
                "prompt_tokens": result.get("prompt_eval_count", 0),
                "generated_tokens": result.get("eval_count", 0),
                "error": None,
            }

        except Exception as exc:

            elapsed = time.perf_counter() - start

            return {
                "request_id": request_id,
                "status": "failed",
                "duration": elapsed,
                "response": None,
                "prompt_tokens": 0,
                "generated_tokens": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }


def percentile(values: list[float], percent: int) -> float:
    """Calculate percentile using nearest-rank method."""
    if not values:
        return 0.0

    ordered = sorted(values)
    index = max(0, math.ceil(percent / 100 * len(ordered)) - 1)

    return ordered[index]


async def run_load_test(
    url: str,
    model: str,
    total_requests: int,
    concurrency: int,
    timeout: float,
    prompt: str,
) -> int:

    print("\n" + "=" * 65)
    print("OLLAMA CONCURRENT LOAD TEST")
    print("=" * 65)

    print(f"Server             : {url}")
    print(f"Model              : {model}")
    print(f"Total requests     : {total_requests}")
    print(f"Max concurrency    : {concurrency}")
    print(f"Request timeout    : {timeout}s")
    print(f"Prompt length      : {len(prompt)} characters")

    print("=" * 65)

    semaphore = asyncio.Semaphore(concurrency)

    limits = httpx.Limits(
        max_connections=concurrency,
        max_keepalive_connections=concurrency,
    )

    request_timeout = httpx.Timeout(
        timeout=timeout,
        connect=15.0,
        pool=30.0,
    )

    async with httpx.AsyncClient(
        timeout=request_timeout,
        limits=limits,
    ) as client:

        tasks = [
            generate_request(
                client=client,
                url=url,
                model=model,
                request_id=request_id,
                semaphore=semaphore,
                prompt=prompt,
            )
            for request_id in range(1, total_requests + 1)
        ]

        print("\nSubmitting concurrent requests...\n")

        start = time.perf_counter()

        results = await asyncio.gather(*tasks)

        total_duration = time.perf_counter() - start

    # Results
    successful = [
        item for item in results
        if item["status"] == "success"
    ]

    failed = [
        item for item in results
        if item["status"] == "failed"
    ]

    durations = [
        item["duration"] for item in results
    ]

    successful_durations = [
        item["duration"] for item in successful
    ]

    generated_tokens = sum(
        item["generated_tokens"] for item in successful
    )

    prompt_tokens = sum(
        item["prompt_tokens"] for item in successful
    )

    # Individual results
    print("=" * 65)
    print("INDIVIDUAL REQUEST RESULTS")
    print("=" * 65)

    for item in results:

        print(
            f"Request {item['request_id']:03d} | "
            f"{item['status'].upper():7s} | "
            f"{item['duration']:8.2f}s | "
            f"Tokens: {item['generated_tokens']:4d}"
        )

        if item["error"]:
            print(f"    Error: {item['error']}")

        elif item["response"]:
            print(f"    Response: {item['response'][:150]}")

    # Summary
    print("\n" + "=" * 65)
    print("LOAD TEST SUMMARY")
    print("=" * 65)

    print(f"Total requests          : {total_requests}")
    print(f"Successful requests     : {len(successful)}")
    print(f"Failed requests         : {len(failed)}")

    print(f"Total execution time    : {total_duration:.2f}s")

    if durations:
        print(f"Average latency         : {statistics.mean(durations):.2f}s")
        print(f"Minimum latency         : {min(durations):.2f}s")
        print(f"Maximum latency         : {max(durations):.2f}s")
        print(f"P50 latency             : {percentile(durations, 50):.2f}s")
        print(f"P95 latency             : {percentile(durations, 95):.2f}s")

    if successful_durations:
        print(
            f"Average success latency : "
            f"{statistics.mean(successful_durations):.2f}s"
        )

    if total_duration > 0:
        print(
            f"Successful throughput  : "
            f"{len(successful) / total_duration:.2f} req/s"
        )

        print(
            f"Generated token speed   : "
            f"{generated_tokens / total_duration:.2f} tokens/s"
        )

    print(f"Prompt tokens processed : {prompt_tokens}")
    print(f"Generated tokens        : {generated_tokens}")

    print("=" * 65)

    if failed:
        print("\nFAILED REQUEST DETAILS")

        for item in failed:
            print(
                f"Request {item['request_id']}: "
                f"{item['error']}"
            )

    return 0 if not failed else 1


# ---------------------------------------------------------------------------
# Email prompt-tuning test
# ---------------------------------------------------------------------------

SAMPLE_JOBS: dict[str, tuple[str, dict]] = {
    "naukri_new": ("new", {
        "company": "Acme Technologies",
        "job_title": "Senior Data Engineer",
        "source": "Naukri",
        "job_url": "https://www.naukri.com/job-listings-senior-data-engineer-123",
        "job_poster_name": "Priya Sharma",
    }),

    "linkedin_active": ("active", {
        "company": "Globex Corporation",
        "job_title": "Azure DevOps Engineer",
        "source": "LinkedIn",
        "job_url": "https://www.linkedin.com/jobs/view/456",
        "job_poster_name": "Rahul Verma",
    }),

    "dice_new": ("new", {
        "company": "Initech",
        "job_title": "Java Full Stack Developer (Spring Boot, React)",
        "source": "Dice",
        "job_url": "https://www.dice.com/job-detail/789",
        "job_poster_name": "",
    }),

    "unknown": ("unknown", {
        "company": "",
        "job_title": "SAP FICO Consultant",
        "source": "",
        "job_url": "",
        "job_poster_name": "",
    }),
}


VARIANTS = (
    "baseline",
    "friendly",
    "direct",
    "short",
    "no_references",
    "regenerate",
    "custom",
)

CUSTOM_SYSTEM_PROMPT = outreach_prompts.EMAIL_SYSTEM_PROMPT


def _without_style_references(system: str) -> str:
    return re.sub(
        r"EXAMPLE \(.*?(?=KEEP IN MIND:)",
        "",
        system,
        flags=re.S,
    )


def build_variant(
    variant: str,
    client_type: str,
    job: dict,
    sender_email: str,
) -> tuple[str, str]:

    system = outreach_prompts.EMAIL_SYSTEM_PROMPT

    if variant == "baseline":
        user = outreach_prompts.build_email_prompt(
            client_type, "Formal", job, sender_email
        )

    elif variant == "friendly":
        user = outreach_prompts.build_email_prompt(
            client_type, "Friendly", job, sender_email
        )

    elif variant == "direct":
        user = outreach_prompts.build_email_prompt(
            client_type, "Direct", job, sender_email
        )

    elif variant == "short":
        user = outreach_prompts.build_email_prompt(
            client_type, "Formal", job, sender_email
        )
        user += (
            "\n\nKeep the whole body under 50 words "
            "— one sentence per paragraph."
        )

    elif variant == "no_references":
        system = _without_style_references(system)
        user = outreach_prompts.build_email_prompt(
            client_type, "Formal", job, sender_email
        )

    elif variant == "regenerate":
        user = outreach_prompts.build_email_prompt(
            client_type, "Formal", job, sender_email
        )
        user += (
            "\n\nProduce a distinctly different variation "
            "from any previous version."
        )

    elif variant == "custom":
        system = CUSTOM_SYSTEM_PROMPT
        user = outreach_prompts.build_email_prompt(
            client_type, "Formal", job, sender_email
        )

    else:
        raise ValueError(f"Unknown variant: {variant}")

    return system, user


def _quality_checks(
    pitch: str,
    job: dict,
) -> list[tuple[str, bool]]:

    title = (job.get("job_title") or "").strip()
    platform = outreach_prompts.job_platform(job)

    others = [
        p for p in outreach_prompts.PLATFORM_NAMES
        if p != platform
    ]

    words = len(pitch.split())
    lower = pitch.lower()

    forbidden = others if platform else outreach_prompts.PLATFORM_NAMES

    return [
        (f"job title verbatim ({title!r})", not title or title in pitch),
        ("no [bracket] placeholders", not re.search(r"\[[^\]]+\]", pitch)),
        ("no greeting written by model",
         not re.match(r"\s*(hi|hello|hey|dear)\b", lower)),
        ("no self-intro / sign-off",
         not outreach_prompts._SELF_INTRO_RE.match(pitch.strip())
         and "regards" not in lower),
        (f"no wrong platform (job is {platform or 'unknown'})",
         not any(re.search(rf"\b{p.lower()}\b", lower) for p in forbidden)),
        ("no 'SightSpectrum' in body", "sightspectrum" not in lower),
        ("no 'contract (IT) professionals'",
         not re.search(r"contract (it )?professionals", lower)),
        ("no 'next week'", "next week" not in lower),
        (f"length 40-90 words (got {words})", 40 <= words <= 90),
    ]


async def _run_one(
    llm: LLMService,
    variant: str,
    job_key: str,
    sender_email: str,
    show_prompt: bool,
) -> bool:

    client_type, job = SAMPLE_JOBS[job_key]

    system, user = build_variant(
        variant, client_type, job, sender_email
    )

    print("=" * 80)
    print(
        f"VARIANT: {variant}   JOB: {job_key} "
        f"(client_type={client_type})"
    )
    print("=" * 80)

    if show_prompt:
        print("--- system prompt ---")
        print(system.strip())

        print("--- user prompt ---")
        print(user.strip())
        print()

    start = time.monotonic()

    try:
        text, in_tok, out_tok, provider, model = (
            await llm.generate_text(
                user,
                system,
                json_mode=True,
            )
        )

    except Exception as exc:
        print(f"FAILED: LLM call raised: {exc}\n")
        return False

    elapsed = time.monotonic() - start

    print(
        f"provider={provider} model={model} "
        f"tokens={in_tok}/{out_tok} time={elapsed:.1f}s"
    )

    parsed = OutreachService._parse_email_json(text)

    if not parsed:
        print(
            "FAILED: Response was not valid "
            "{subject, body} JSON."
        )
        print("--- raw response ---")
        print(text)
        print()
        return False

    llm_subject, pitch = parsed

    fixed_pitch, corrections = (
        outreach_prompts.correct_platform_mentions(
            pitch,
            job,
        )
    )

    print(f"\nLLM subject (ignored in prod): {llm_subject}")
    print("\n--- LLM body (raw) ---")
    print(pitch)

    if corrections:
        print(
            f"\nPlatform post-check rewrote "
            f"{corrections} mention(s)."
        )

    subject = outreach_prompts.build_email_subject(job)

    body = outreach_prompts.append_closing(
        fixed_pitch,
        sender_email,
        intro=outreach_prompts.build_intro(sender_email, job),
        greeting=outreach_prompts.build_greeting(job),
    )

    print("\n--- FINAL EMAIL ---")
    print(f"Subject: {subject}\n")
    print(body)

    print("\n--- Quality checks ---")

    all_ok = True

    for label, ok in _quality_checks(fixed_pitch, job):
        all_ok &= ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {label}")

    print()

    return all_ok


async def email_test(
    variants: list[str],
    job_keys: list[str],
    runs: int,
    show_prompt: bool,
) -> int:

    settings = get_settings()

    llm = LLMService(settings)

    provider, model = llm.resolve_target()

    sender_email = outreach_prompts.ACTIVE_SENDER_EMAIL

    print(
        f"Generating with provider={provider} model={model} "
        f"(EXTRACTION_LLM_MODEL={settings.extraction_llm_model!r})"
    )

    print(
        f"Variants: {', '.join(variants)} "
        f"Jobs: {', '.join(job_keys)} "
        f"Runs each: {runs}\n"
    )

    results: list[tuple[str, str, int, bool]] = []

    for variant in variants:
        for job_key in job_keys:
            for run in range(1, runs + 1):

                ok = await _run_one(
                    llm,
                    variant,
                    job_key,
                    sender_email,
                    show_prompt,
                )

                results.append(
                    (variant, job_key, run, ok)
                )

    print("=" * 80)
    print("EMAIL TEST SUMMARY")
    print("=" * 80)

    for variant, job_key, run, ok in results:
        print(
            f"  {'PASS' if ok else 'FAIL'} "
            f"{variant:<14} {job_key:<16} run {run}"
        )

    passed = sum(ok for *_, ok in results)

    print(
        f"\n{passed}/{len(results)} generations "
        "passed every check."
    )

    return 0 if passed == len(results) else 1


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

async def main() -> int:

    configure_console()

    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "mode",
        nargs="?",
        default="health",
        choices=("health", "load", "email"),
    )

    # Load-test arguments
    parser.add_argument(
        "--requests",
        type=int,
        default=10,
        help="Total load-test requests (default: 10)",
    )

    parser.add_argument(
        "--concurrency",
        type=int,
        default=5,
        help="Maximum simultaneous requests (default: 5)",
    )

    parser.add_argument(
        "--timeout",
        type=float,
        default=180,
        help="Per-request timeout in seconds (default: 180)",
    )

    parser.add_argument(
        "--prompt",
        type=str,
        default="Reply with exactly one word: OK",
        help="Prompt used for each load-test request",
    )

    # Email-test arguments
    parser.add_argument(
        "--variant",
        choices=VARIANTS,
        action="append",
        help="Email prompt variant (repeatable)",
    )

    parser.add_argument(
        "--job",
        choices=tuple(SAMPLE_JOBS),
        action="append",
        help="Sample job to test (repeatable)",
    )

    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="Email generations per variant/job pair",
    )

    parser.add_argument(
        "--show-prompt",
        action="store_true",
        help="Print email system and user prompts",
    )

    args = parser.parse_args()

    if args.mode == "email":

        if args.runs < 1:
            parser.error("--runs must be at least 1")

        return await email_test(
            variants=args.variant or list(VARIANTS),
            job_keys=args.job or list(SAMPLE_JOBS),
            runs=args.runs,
            show_prompt=args.show_prompt,
        )

    if args.requests < 1:
        parser.error("--requests must be at least 1")

    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")

    if args.timeout <= 0:
        parser.error("--timeout must be greater than zero")

    settings = get_settings()

    url = settings.local_llm_url.rstrip("/")
    model = settings.local_llm_model

    if not url or not model:
        print("FAILED: LOCAL_LLM_URL or LOCAL_LLM_MODEL is empty.")
        return 1

    if args.mode == "health":

        healthy = await check_health(url, model)

        return 0 if healthy else 1

    if args.mode == "load":

        # Verify server and model before starting the load test.
        healthy = await check_health(url, model)

        if not healthy:
            print("\nLoad test aborted: health check failed.")
            return 1

        return await run_load_test(
            url=url,
            model=model,
            total_requests=args.requests,
            concurrency=args.concurrency,
            timeout=args.timeout,
            prompt=args.prompt,
        )

    return 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
