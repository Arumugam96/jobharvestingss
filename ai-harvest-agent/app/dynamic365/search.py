"""Keyword search: turn a keyword into the pages a channel's extractor reads.

RFP Discovery's "Run search" sends keywords + channels. For each (channel, keyword) the
channel's searcher queries the site's own search with the keyword as typed and returns the
results as Candidates (URL + the title/snippet the site shows). The LLM then picks the ones
that are actually about the keyword (pick_relevant -> llm.judge_relevance); the picked pages
become SourceSpecs and go through the channel's extractor.

The search URLs live in sources.yaml (`searches`, keyed by channel id):

  Contracts Finder    official search API (recently published notices)
  Find a Tender       the site's search form, in a real browser (the search needs JavaScript)
  Economic Times      /topic/<keyword> (ET's search)
  Dynamics Community  /search/?q=<keyword>, in a real browser (client-side results)

Why the LLM step: the sites match loosely ('dynamic 365' also returns 'Dynamic Market'
notices), and only something that understands the keyword can tell 'Microsoft Dynamics 365'
from a notice that merely shares a word. When the LLM is disabled or fails, nothing is
filtered: the site's own top results are read, in the site's order.

A channel needs both a searcher here and a URL in sources.yaml to be searchable; the others
(UAE listing behind Cloudflare, single news/competitor pages) are not offered in the UI.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import yaml
from bs4 import BeautifulSoup

from app.dynamic365 import keywords as kwm
from app.dynamic365 import llm
from app.dynamic365.config import get_settings
from app.dynamic365.extractors.base import ExtractContext

log = logging.getLogger(__name__)

class SearchError(Exception):
    """A site's search could not be run (reported per channel+keyword, never fatal)."""


class MissingEndpoint(SearchError):
    """sources.yaml has no URL for what a channel needs. Every URL the channels call lives in
    sources.yaml; there is no built-in default to fall back on."""


def load_searches(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """sources.yaml `searches`: channel id -> {url, method, endpoints}. Read on every call so an
    edit to the file applies to the next search."""
    path = path or get_settings().sources_file
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {cid: entry for cid, entry in (data.get("searches") or {}).items() if (entry or {}).get("url")}


@dataclass(frozen=True)
class PairConfig:
    max_pair_searches: int = 6  # paired / unstarred searches per site per run
    max_tags: int = 3  # keyword tags shown per lead in the table


def load_pair_config(path: Path | None = None) -> PairConfig:
    """sources.yaml `keyword_pairs` (how unstarred keywords are searched and tagged)."""
    path = path or get_settings().sources_file
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("keyword_pairs") or {}
    return PairConfig(
        max_pair_searches=max(int(data.get("max_pair_searches", 6)), 0),
        max_tags=max(int(data.get("max_tags", 3)), 1),
    )


@dataclass(frozen=True)
class SiteQuery:
    """One search on a site: a starred keyword alone, a starred + unstarred pair, or (for sites
    with one page per subject) an unstarred keyword alone."""

    query: str  # what is typed into the site's search
    keyword: str  # the starred keyword it is for; an unstarred-alone search: the unstarred one
    optional: str | None = None  # the unstarred keyword, when there is one

    @property
    def label(self) -> str:
        return f"{self.keyword} + {self.optional}" if self.optional and self.keyword != self.optional else self.keyword


def site_queries(starred: list[str], optional: list[str], cs: "ChannelSearch", max_pairs: int) -> list[SiteQuery]:
    """The searches one site runs: every starred keyword as typed (as before), then up to
    `max_pairs` searches for the unstarred keywords: paired with a starred keyword, or alone on
    a site that keys its pages by subject (`cs.pairs` False: Economic Times topic pages)."""
    out = [SiteQuery(k, k) for k in starred]
    if cs.pairs:
        out += [SiteQuery(p.query, p.starred, p.optional) for p in kwm.pairs(starred, optional, max_pairs)]
    else:
        out += [SiteQuery(o, o, o) for o in kwm.optional_terms(starred, optional)[: max(max_pairs, 0)]]
    return out


def search_url(channel_id: str) -> str:
    """The channel's search URL from sources.yaml; MissingEndpoint when it has none."""
    entry = load_searches().get(channel_id)
    if not entry:
        raise MissingEndpoint(f"no search URL for {channel_id!r} in sources.yaml")
    return entry["url"]


def endpoint(channel_id: str, name: str) -> str:
    """One of the channel's other URLs (sources.yaml `searches.<channel>.endpoints.<name>`), e.g.
    a detail API or the link format saved on each lead; MissingEndpoint when it is not there."""
    url = ((load_searches().get(channel_id) or {}).get("endpoints") or {}).get(name)
    if not url:
        raise MissingEndpoint(f"no '{name}' URL for {channel_id!r} in sources.yaml (searches.{channel_id}.endpoints)")
    return str(url)


@dataclass(frozen=True)
class Candidate:
    url: str
    text: str = ""  # what the site shows for the result (title, buyer, snippet) — what the LLM judges


# searcher(keyword, ctx, max_candidates) -> candidates in the site's own order
Searcher = Callable[[str, ExtractContext, int], Awaitable[list[Candidate]]]


@dataclass(frozen=True)
class ChannelSearch:
    source_type: str  # extractor type the result URLs are read with
    campaign: str
    country: str | None
    search: Searcher
    # False: the search returns a listing page whose items the extractor judges itself
    # (Economic Times topic page -> news_et asks the LLM per article).
    llm_judged: bool = True
    # False: the site has one page per subject (ET /topic/<slug>), so a two-keyword query finds
    # nothing; unstarred keywords are searched alone there instead of paired.
    pairs: bool = True


def candidate_pool(limit: int) -> int:
    """How many site results to show the LLM so that, after it drops the off-topic ones,
    up to `limit` relevant pages are usually left."""
    return min(50, limit * 3)


async def pick_relevant(keyword: str, candidates: list[Candidate], limit: int) -> tuple[list[Candidate], bool]:
    """The candidates the LLM judges to be about `keyword` (site order kept), capped at `limit`.
    Returns (picked, judged); judged=False means the LLM was off or failed and the site's top
    `limit` results were taken unfiltered."""
    keep = await llm.judge_relevance(keyword, [c.text or c.url for c in candidates])
    if keep is None:
        return candidates[:limit], False
    return [candidates[i] for i in keep][:limit], True


def _since() -> date:
    return date.today() - timedelta(days=get_settings().search_published_days)


# --------------------------------------------------------------------------- Contracts Finder


async def search_contracts_finder(keyword: str, ctx: ExtractContext, limit: int) -> list[Candidate]:
    # The keyword as typed (an exact phrase '"dynamic 365"' finds nothing; plain 'dynamic 365'
    # ranks the Dynamics 365 notices first).
    body = {
        "searchCriteria": {"keyword": keyword.strip(), "publishedFrom": _since().isoformat()},
        "size": limit,
    }
    api = search_url("contracts-finder")
    notice_page = endpoint("contracts-finder", "notice_page")
    try:
        resp = await ctx.http.post(api, json=body)
        resp.raise_for_status()
        items = [n.get("item") or {} for n in resp.json().get("noticeList") or []]
    except Exception as e:
        raise SearchError(f"Contracts Finder search API failed: {type(e).__name__}: {e}") from e
    return [
        Candidate(
            url=notice_page.format(id=it["id"]),
            text=" — ".join(filter(None, [it.get("title"), it.get("organisationName"), it.get("description")])),
        )
        for it in items if it.get("id")
    ][:limit]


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


def parse_fts_results(html: str, limit: int) -> list[Candidate]:
    """Results of a Find a Tender results page, in page order: the notice link (only links
    tagged origin=SearchResults, so navigation and 'recently viewed' notices are skipped) and
    the result block's text (title, buyer, description snippet)."""
    notice_page = endpoint("find-a-tender", "notice_page")
    out: list[Candidate] = []
    seen: set[str] = set()
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        m = re.search(r"/Notice/(\d{6}-\d{4})\b", a["href"])
        if not m or "origin=SearchResults" not in a["href"]:
            continue
        url = notice_page.format(id=m.group(1))
        if url in seen:
            continue
        seen.add(url)
        block = a.find_parent("div", class_="search-result") or a
        out.append(Candidate(url=url, text=block.get_text(" ", strip=True)))
        if len(out) >= limit:
            break
    return out


async def search_find_a_tender(keyword: str, ctx: ExtractContext, limit: int) -> list[Candidate]:
    since = _since()
    timeout = get_settings().search_timeout_ms

    async def submit(page) -> None:
        box = page.locator("input[name=keywords]").first
        await box.fill(keyword.strip())
        for part, value in (("day", since.day), ("month", since.month), ("year", since.year)):
            field = page.locator(f"input[name='published_from[{part}]']")
            if await field.count():
                await field.first.fill(str(value))
        async with page.expect_navigation(wait_until="domcontentloaded", timeout=timeout):
            await box.press("Enter")

    url = search_url("find-a-tender")
    try:
        html = await _browser_html(url, submit, "a[href*='origin=SearchResults']")
    except Exception as e:
        raise SearchError(f"Find a Tender search failed: {type(e).__name__}: {str(e).splitlines()[0][:200]}") from e
    return parse_fts_results(html, limit)


def parse_forum_results(html: str, limit: int, base: str) -> list[Candidate]:
    """Thread links of a forum search page, in page order, with the link text (thread title).
    `base` is the site root of the configured search URL."""
    out: list[Candidate] = []
    seen: set[str] = set()
    for a in BeautifulSoup(html, "lxml").find_all("a", href=True):
        m = re.search(r"/forums/thread/details/\?threadid=([0-9a-f-]{36})", a["href"], re.I)
        if not m:
            continue
        url = urljoin(base, f"/forums/thread/details/?threadid={m.group(1).lower()}")
        if url in seen:
            continue
        seen.add(url)
        out.append(Candidate(url=url, text=a.get_text(" ", strip=True)))
        if len(out) >= limit:
            break
    return out


async def search_dynamics_community(keyword: str, ctx: ExtractContext, limit: int) -> list[Candidate]:
    url = search_url("dynamics-community").format(q=quote(keyword.strip()))
    try:
        html = await _browser_html(url, None, "a[href*='threadid=']")
    except Exception as e:
        raise SearchError(f"Dynamics Community search failed: {type(e).__name__}: {str(e).splitlines()[0][:200]}") from e
    return parse_forum_results(html, limit, urljoin(url, "/"))


# --------------------------------------------------------------------------- Economic Times


def et_slug(keyword: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", keyword.lower()).strip("-")


async def search_economic_times(keyword: str, ctx: ExtractContext, limit: int) -> list[Candidate]:
    slug = et_slug(keyword)
    if not slug:
        return []
    # One listing page; news_et asks the LLM which of its articles are about the keyword.
    return [Candidate(url=search_url("economic-times").format(slug=slug))]


# --------------------------------------------------------------------------- registry

# channel id (discovery.CHANNELS) -> how to search it
CHANNEL_SEARCH: dict[str, ChannelSearch] = {
    "contracts-finder": ChannelSearch("uk_tender_cf", "uk_renewal", "UK", search_contracts_finder),
    "find-a-tender": ChannelSearch("uk_tender_fts", "uk_renewal", "UK", search_find_a_tender),
    "economic-times": ChannelSearch(
        "et_news", "market_insights", "IN", search_economic_times, llm_judged=False, pairs=False
    ),
    "dynamics-community": ChannelSearch("forum_post", "intent", None, search_dynamics_community),
}


# Channels planned across all keywords at once, with a per-run call budget, so they have no
# per-keyword searcher here: open-web search (web.py) and SAM.gov (sam.py). They are searchable
# when sources.yaml has their entry.
WEB_CHANNEL = "web-search"
SAM_CHANNEL = "sam-gov"
RUN_CHANNELS = {WEB_CHANNEL, SAM_CHANNEL}


def searchable(channel_id: str) -> bool:
    return (channel_id in CHANNEL_SEARCH or channel_id in RUN_CHANNELS) and channel_id in load_searches()
