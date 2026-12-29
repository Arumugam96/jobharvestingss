"""LangSearch web search, used by the RFP Discovery "Web search" channel (web.py).

API: POST <sources.yaml searches.web-search.url>, ``Authorization: Bearer <key>``, body
``{"query", "count", "summary"}``; results in ``data.webPages.value[]`` with ``name`` / ``url`` /
``snippet`` / ``summary`` / ``datePublished``. ``summary: true`` returns several hundred to a few
thousand characters of the page's text, which is what the buyer/seller check reads before any
page is opened. LangSearch is semantic search over its own index: it ignores quotes and
operators, and in our tests (Dec 2026) its ``freshness`` filter had no visible effect, so dates
are always taken from the page itself, never from LangSearch.

Free plan: a few requests per second plus per-minute and daily limits (HTTP 429 when exceeded).
Calls are made one at a time, at least ``min_gap_s`` apart, and retried on 429/5xx.

Settings: LANGSEARCH_API_KEY in ai-harvest-agent/.env (see config.py). The key is only ever sent
in the Authorization header.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from app.dynamic365.config import get_settings

CHANNEL = "web-search"  # its URL is sources.yaml searches.web-search.url
RETRY_STATUS = {429, 500, 502, 503, 504}


class LangSearchError(Exception):
    """A LangSearch call failed (bad key, quota, network); reported per search, never fatal."""


@dataclass(frozen=True)
class Hit:
    url: str
    title: str
    text: str  # LangSearch's page summary (or snippet when no summary came back)
    date: str | None = None  # LangSearch's datePublished: informational only, never trusted

    @property
    def domain(self) -> str:
        return domain_of(self.url)


def domain_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def valid_url(url: str) -> bool:
    p = urlparse(url or "")
    return p.scheme in ("http", "https") and bool(p.hostname)


class LangSearch:
    def __init__(self, *, api_key: str | None = None, count: int = 10, min_gap_s: float = 1.0,
                 retries: int = 2, timeout_s: float = 30) -> None:  # fmt: skip
        key = api_key if api_key is not None else get_settings().langsearch_api_key
        self.api_key = (key or "").strip().strip('"').strip("'")
        if not self.api_key:
            raise LangSearchError("LANGSEARCH_API_KEY is not set in ai-harvest-agent/.env")
        from app.dynamic365.search import MissingEndpoint, search_url

        try:
            self.url = search_url(CHANNEL)
        except MissingEndpoint as e:
            raise LangSearchError(str(e)) from None
        self.count, self.min_gap_s, self.retries, self.timeout_s = count, min_gap_s, retries, timeout_s
        self.calls = 0
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def search(self, query: str, *, summary: bool = True) -> list[Hit]:
        """One LangSearch call -> hits (deduplicated by URL). Raises LangSearchError."""
        async with self._lock:  # one request at a time, at least min_gap_s apart
            wait = self._last + self.min_gap_s - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                raw = await self._post({"query": query, "count": self.count, "summary": summary})
            finally:
                self._last = time.monotonic()
                self.calls += 1
        values = (((raw or {}).get("data") or {}).get("webPages") or {}).get("value") or []
        hits: list[Hit] = []
        seen: set[str] = set()
        for v in values:
            url = (v.get("url") or "").strip()
            if not valid_url(url) or url in seen:
                continue
            seen.add(url)
            hits.append(
                Hit(
                    url=url,
                    title=(v.get("name") or "").strip(),
                    text=(v.get("summary") or v.get("snippet") or "").strip(),
                    date=v.get("datePublished") or None,
                )
            )
        return hits

    async def _post(self, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        error = "no response"
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            for attempt in range(self.retries + 1):
                try:
                    r = await client.post(self.url, headers=headers, json=body)
                    if r.status_code == 200:
                        data = r.json()
                        if str(data.get("code", 200)) == "200":
                            return data
                        error = f"code {data.get('code')}: {data.get('msg') or data.get('message')}"
                    else:
                        error = f"HTTP {r.status_code}: {r.text[:200]}"
                        if r.status_code not in RETRY_STATUS:
                            break
                except httpx.HTTPError as exc:
                    error = f"{type(exc).__name__}: {exc}"[:200]
                if attempt < self.retries:
                    await asyncio.sleep(min(20.0, 2 * 2**attempt) * random.uniform(1.0, 1.3))
        raise LangSearchError(f"LangSearch: {error}")
