"""Extractor contract.

An extractor is `async def extract(spec, page, ctx) -> list[Tender | Signal]`.
- `page` is the Crawl4AI result for `spec.url` (already crawled by the pipeline),
  or None when the source type sets `prefetch=False` (the extractor fetches itself).
- Extractors may make extra requests through `ctx` (official APIs, downloads).
- Use the LLM (app.llm.extract) when available, and always keep a rule-based fallback
  so the demo works without an API key. Record which one ran in `extraction_method`.
- Raise ExtractionError for a clear, user-facing failure reason.
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from crawl4ai import AsyncWebCrawler

from app.dynamic365.crawler import Page
from app.dynamic365.models import Signal, Tender


class ExtractionError(Exception):
    pass


class LeadDropped(ExtractionError):
    """The page was read but is not a lead we keep (expired, undated, too old, does not mention
    the keyword...). Reported as dropped with its reason, never as a failure."""


@dataclass
class SourceSpec:
    url: str
    type: str
    campaign: str
    country: str | None = None
    label: str | None = None
    notes: str | None = None
    # Set when the page came from a keyword search (search.py), not from sources.yaml.
    # Listing extractors (Economic Times) use it to keep only results about the keyword.
    search_keyword: str | None = None
    # What the search already knows about the page (web search: lead type, the starred
    # keywords to check, the LLM's quoted evidence). Never stored as a lead's data.
    hint: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractContext:
    crawler: AsyncWebCrawler
    http: httpx.AsyncClient
    fresh: bool = False


Extractor = Callable[[SourceSpec, Page | None, ExtractContext], Awaitable[list[Tender | Signal]]]
