"""Keyword search: turn a keyword into the pages a channel's extractor reads.

RFP Discovery's "Run search" sends keywords + channels. For each (channel, keyword) the
channel's searcher queries the site's own search and returns result URLs; those become
SourceSpecs and go through the same extractors as the configured sources.yaml pages.

  Contracts Finder    official search API (keyword as a phrase, recently published)
  Find a Tender       the site's search form, in a real browser (the search needs JavaScript)
  Economic Times      /topic/<keyword> (ET's search); articles are then checked for the keyword
  Dynamics Community  /search/?q=<keyword>, in a real browser (client-side results)

Channels without an entry here (UAE listing behind Cloudflare, single news/competitor
pages) have no keyword search; the UI shows them as unavailable for a search.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from app.dynamic365.config import get_settings
from app.dynamic365.extractors.base import ExtractContext

log = logging.getLogger(__name__)

CF_SEARCH_API = "https://www.contractsfinder.service.gov.uk/api/rest/2/search_notices/json"
CF_NOTICE = "https://www.contractsfinder.service.gov.uk/Notice/{id}"
FTS_SEARCH = "https://www.find-tender.service.gov.uk/Search/Results"
FTS_NOTICE = "https://www.find-tender.service.gov.uk/Notice/{id}"
ET_TOPIC = "https://economictimes.indiatimes.com/topic/{slug}"
FORUM_SEARCH = "https://community.dynamics.com/search/?q={q}"
FORUM_BASE = "https://community.dynamics.com/"


class SearchError(Exception):
    """A site's search could not be run (reported per channel+keyword, never fatal)."""


Searcher = Callable[[str, ExtractContext, int], Awaitable[list[str]]]


@dataclass(frozen=True)
class ChannelSearch:
    source_type: str  # extractor type the result URLs are read with
    campaign: str
    country: str | None
    search: Searcher


def phrase(keyword: str) -> str:
    """Multi-word keywords are searched as an exact phrase."""
    k = keyword.strip()
    return f'"{k}"' if " " in k and not k.startswith('"') else k


def _since() -> date:
    return date.today() - timedelta(days=get_settings().search_published_days)


# --------------------------------------------------------------------------- Contracts Finder


async def search_contracts_finder(keyword: str, ctx: ExtractContext, limit: int) -> list[str]:
    body = {"searchCriteria": {"keyword": phrase(keyword), "publishedFrom": _since().isoformat()}, "size": limit}
    try:
        resp = await ctx.http.post(CF_SEARCH_API, json=body)
        resp.raise_for_status()
        items = [n.get("item") or {} for n in resp.json().get("noticeList") or []]
    except Exception as e:
        raise SearchError(f"Contracts Finder search API failed: {type(e).__name__}: {e}") from e
    return [CF_NOTICE.format(id=it["id"]) for it in items if it.get("id")][:limit]


# --------------------------------------------------------------------------- browser searches


async def _browser_html(url: str, prepare: Callable | None = None, wait_selector: str | None = None) -> str:
    """Open `url` in a headless browser, optionally run `prepare(page)` (fill + submit a form),
    wait for `wait_selector`, and return the rendered HTML. Uses the image's Playwright
    Chromium (the same build Crawl4AI drives); one short-lived browser per search."""
    from playwright.async_api import TimeoutError as PwTimeout
    from playwright.async_api import async_playwright

    timeout = get_settings().search_timeout_ms
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            if prepare is not None:
                await prepare(page)
            if wait_selector:
                try:
                    await page.wait_for_selector(wait_selector, timeout=timeout)
                except PwTimeout:
                    pass  # no results rendered in time -> parse whatever is there (often 0 hits)
            return await page.content()
        finally:
            await browser.close()


def parse_fts_results(html: str, limit: int) -> list[str]:
    """Notice links of a Find a Tender results page (only links tagged origin=SearchResults,
    so navigation and 'recently viewed' notices are skipped)."""
    out: list[str] = []
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        m = re.search(r"/Notice/(\d{6}-\d{4})\b", a["href"])
        if not m or "origin=SearchResults" not in a["href"]:
            continue
        url = FTS_NOTICE.format(id=m.group(1))
        if url not in out:
            out.append(url)
        if len(out) >= limit:
            break
    return out


async def search_find_a_tender(keyword: str, ctx: ExtractContext, limit: int) -> list[str]:
    since = _since()
    timeout = get_settings().search_timeout_ms

    async def submit(page) -> None:
        box = page.locator("input[name=keywords]").first
        await box.fill(phrase(keyword))
        for part, value in (("day", since.day), ("month", since.month), ("year", since.year)):
            field = page.locator(f"input[name='published_from[{part}]']")
            if await field.count():
                await field.first.fill(str(value))
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
            await box.press("Enter")

    try:
        html = await _browser_html(FTS_SEARCH, submit, "a[href*='origin=SearchResults']")
    except Exception as e:
        raise SearchError(f"Find a Tender search failed: {type(e).__name__}: {str(e).splitlines()[0][:200]}") from e
    return parse_fts_results(html, limit)


def parse_forum_results(html: str, limit: int) -> list[str]:
    out: list[str] = []
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        m = re.search(r"/forums/thread/details/\?threadid=([0-9a-f-]{36})", a["href"], re.I)
        if not m:
            continue
        url = urljoin(FORUM_BASE, f"forums/thread/details/?threadid={m.group(1).lower()}")
        if url not in out:
            out.append(url)
        if len(out) >= limit:
            break
    return out


async def search_dynamics_community(keyword: str, ctx: ExtractContext, limit: int) -> list[str]:
    try:
        html = await _browser_html(FORUM_SEARCH.format(q=quote(keyword.strip())), None, "a[href*='threadid=']")
    except Exception as e:
        raise SearchError(f"Dynamics Community search failed: {type(e).__name__}: {str(e).splitlines()[0][:200]}") from e
    return parse_forum_results(html, limit)


# --------------------------------------------------------------------------- Economic Times


def et_slug(keyword: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", keyword.lower()).strip("-")


async def search_economic_times(keyword: str, ctx: ExtractContext, limit: int) -> list[str]:
    slug = et_slug(keyword)
    if not slug:
        return []
    # One listing page; news_et keeps only its articles that mention the keyword.
    return [ET_TOPIC.format(slug=slug)]


# --------------------------------------------------------------------------- registry

# channel id (discovery.CHANNELS) -> how to search it
CHANNEL_SEARCH: dict[str, ChannelSearch] = {
    "contracts-finder": ChannelSearch("uk_tender_cf", "uk_renewal", "UK", search_contracts_finder),
    "find-a-tender": ChannelSearch("uk_tender_fts", "uk_renewal", "UK", search_find_a_tender),
    "economic-times": ChannelSearch("et_news", "market_insights", "IN", search_economic_times),
    "dynamics-community": ChannelSearch("forum_post", "intent", None, search_dynamics_community),
}


def searchable(channel_id: str) -> bool:
    return channel_id in CHANNEL_SEARCH
