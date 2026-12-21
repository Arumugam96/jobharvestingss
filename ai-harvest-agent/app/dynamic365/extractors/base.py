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


@dataclass
class SourceSpec:
    url: str
    type: str
    campaign: str
    country: str | None = None
    label: str | None = None
    notes: str | None = None
    # Hand-entered facts for sources that cannot be crawled (e.g. bot-protected sites)
    manual: dict[str, Any] = field(default_factory=dict)
    # Set when the page came from a keyword search (search.py), not from sources.yaml.
    # Listing extractors (Economic Times) use it to keep only results about the keyword.
    search_keyword: str | None = None


@dataclass
class ExtractContext:
    crawler: AsyncWebCrawler
    http: httpx.AsyncClient
    fresh: bool = False


Extractor = Callable[[SourceSpec, Page | None, ExtractContext], Awaitable[list[Tender | Signal]]]
