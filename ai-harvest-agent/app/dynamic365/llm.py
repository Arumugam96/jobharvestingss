"""Optional LLM step, through the main app's LLMService (whichever provider
EXTRACTION_LLM_MODEL selects — a local Ollama model by default).

Returns None when D365_LLM_ENABLED is off or the call fails, so callers fall back to
rule-based extraction / template emails.
"""
from __future__ import annotations

import json
import logging
from typing import TypeVar

from json_repair import repair_json
from pydantic import BaseModel, ValidationError

from app.config import get_settings as get_app_settings
from app.dynamic365.config import get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

_SYSTEM = (
    "You extract facts from public tenders, web pages and news for a team looking for new business. "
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


async def complete(prompt: str, system: str, max_tokens: int = 4000) -> str | None:
    if not get_settings().llm_enabled:
        return None
    try:
        text, *_ = await _service().generate_text(prompt, system)
    except Exception as e:
        log.error("LLM completion failed: %s", e)
        return None
    return text.strip() or None
