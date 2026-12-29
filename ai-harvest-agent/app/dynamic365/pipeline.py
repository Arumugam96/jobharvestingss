"""Ingest: keyword search -> crawl -> extract -> keyword check -> score -> upsert.

Each selected channel's site search (search.py, URLs in sources.yaml) is run for each starred
keyword, and the web-search channel runs its phrased open-web searches (web.py); the result
pages are read. There are no fixed pages: only what a search finds is read.

A row is saved only when its own text (title, description, facts, the evidence sentence its
extractor found) mentions at least one of the run's starred keywords (keywords.py, aliases
included). It is tagged with exactly the keywords it mentions (`search_keywords`), so a lead
counts for a keyword only when it really mentions it. Rows that fail the check, and pages an
extractor drops (expired, undated, too old), are reported under `dropped`, never as failures.

Unstarred keywords (`optional_keywords`) are searched after the starred ones, each paired with
a starred keyword (search.site_queries, web.plan_searches; SAM.gov makes no extra calls). They
never decide what is saved. A row records the unstarred keywords whose search returned it
(`optional_keywords`), which is what makes their tag "strong" (optional_strength).
"""
import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from app.dynamic365 import keywords as kwm
from app.dynamic365 import sam, web
from app.dynamic365.config import get_settings
from app.dynamic365.crawler import crawl_many, make_crawler, short_error
from app.dynamic365.db import merge_keywords, session_scope, upsert
from app.dynamic365.extractors import registry
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, LeadDropped, SourceSpec
from app.dynamic365.models import CrawlLog, Signal, Tender
from app.dynamic365.scoring import apply_renewal_date
from app.dynamic365.search import (
    CHANNEL_SEARCH,
    RUN_CHANNELS,
    SAM_CHANNEL,
    WEB_CHANNEL,
    SearchError,
    candidate_pool,
    load_pair_config,
    pick_relevant,
    site_queries,
)

log = logging.getLogger(__name__)


@dataclass
class IngestReport:
    sources: int = 0
    succeeded: int = 0
    rows: int = 0
    failures: list[dict] = field(default_factory=list)
    # one entry per (channel, keyword) site search, and one per web-search call
    searches: list[dict] = field(default_factory=list)
    # pages / rows read but not kept: {url, reason, keyword?}
    dropped: list[dict] = field(default_factory=list)
    # web-search summary (web.discover): searches run vs capped, hits, drop counts, kept per type
    web: dict[str, Any] | None = None
    # SAM.gov summary (sam.discover): calls used vs budget, notices seen / kept / not checked
    sam: dict[str, Any] | None = None
    # saved leads per starred keyword and lead type: {"Dynamics 365": {"Tender": 3, "Buyer request": 1}}
    by_keyword: dict[str, dict[str, int]] = field(default_factory=dict)


def row_text(row: Tender | Signal) -> str:
    """The text a row is checked against for the starred keywords."""
    parts: list[Any] = [row.title, getattr(row, "description", None), getattr(row, "summary", None),
                        *(getattr(row, "key_facts", None) or [])]
    ev = (row.raw or {}).get("keyword_evidence") if isinstance(row.raw, dict) else None
    if isinstance(ev, dict):
        parts += list(ev.values())
    return "\n".join(str(p) for p in parts if p)


def optional_strength(keyword: str, row: Tender | Signal, found: list[str] | None = None) -> str | None:
    """How strongly a lead is about an unstarred keyword: "strong" when the lead's text mentions
    it and a search for it found the lead or it is in the title; "medium" when the text mentions
    it at least twice or the quoted evidence does; None for a single passing mention (no tag)."""
    text = row_text(row)
    n = kwm.count(keyword, text)
    if not n:
        return None
    if kwm.matches(keyword, row.title) or any(kwm.same_product(keyword, f) for f in found or []):
        return "strong"
    ev = (row.raw or {}).get("keyword_evidence") if isinstance(row.raw, dict) else None
    if n >= 2 or (isinstance(ev, dict) and any(kwm.matches(keyword, str(v)) for v in ev.values() if v)):
        return "medium"
    return None


def tag_keywords(
    row: Tender | Signal, candidates: list[str], *, shown: list[str], found: list[str] | None = None
) -> list[tuple[str, str]]:
    """The unstarred keywords worth a tag on `row`, as (keyword, strength), strong first, in
    the given order otherwise. Spellings of a keyword already `shown` (the starred tags), or of
    one already picked, are left out ('D365' next to 'Dynamics 365')."""
    taken = list(shown)
    strong: list[tuple[str, str]] = []
    medium: list[tuple[str, str]] = []
    for k in candidates:
        if any(kwm.same_product(k, t) for t in taken):
            continue
        st = optional_strength(k, row, found)
        if st:
            (strong if st == "strong" else medium).append((k, st))
            taken.append(k)
    return strong + medium


def lead_label(row: Tender | Signal) -> str:
    if isinstance(row, Tender):
        return "Tender"
    return {"buyer_request": "Buyer request", "news": "News", "forum_post": "Forum"}.get(row.kind, row.kind.title())


# on_progress(event, spec, **info). Events: "searching" (label=...), "planned" (total=...),
# "crawling", "extracting" (spec), "done" (spec).
ProgressFn = Callable[..., None]


async def _search_specs(
    keywords: list[str],
    channels: list[str],
    ctx: ExtractContext,
    report: IngestReport,
    progress: ProgressFn,
    names: dict[str, str],
    optional: list[str] | None = None,
) -> tuple[list[SourceSpec], dict[str, list[str]]]:
    """Run every site search: each starred keyword, then the unstarred keywords (paired with a
    starred one, or alone on Economic Times; search.site_queries). Returns the result pages
    (deduplicated by URL) and, per URL, the starred keywords whose search returned it. A page an
    unstarred keyword's search returned carries it in `hint["found_optional"]`."""
    limit = get_settings().search_max_results
    max_pairs = load_pair_config().max_pair_searches
    specs: dict[str, SourceSpec] = {}
    found_by: dict[str, list[str]] = {}
    for cid in channels:
        cs = CHANNEL_SEARCH.get(cid)
        name = names.get(cid, cid)
        if cs is None:
            report.failures.append({"url": name, "type": cid, "error": f"{name} has no keyword search"})
            continue
        for sq in site_queries(keywords, optional or [], cs, max_pairs):
            q = sq.query
            entry: dict[str, Any] = {"channel": cid, "keyword": sq.keyword}
            if sq.optional:  # a starred-only search reports just its keyword, as before
                entry |= {"query": q, "optional": sq.optional}
            progress("searching", None, label=f"Searching {name} for “{q}”")
            try:
                candidates = await cs.search(q, ctx, candidate_pool(limit) if cs.llm_judged else limit)
                judged = False
                if cs.llm_judged and candidates:
                    progress("searching", None, label=f"Checking {len(candidates)} {name} results for “{q}”")
                    picked, judged = await pick_relevant(q, candidates, limit)
                else:
                    picked = candidates[:limit]
                urls = [c.url for c in picked]
            except SearchError as e:
                report.searches.append(entry | {"found": 0, "error": str(e)})
                report.failures.append({"url": name, "type": cid, "error": f"search “{q}”: {e}"})
                continue
            except Exception as e:  # a broken searcher must not stop the other channels
                log.exception("Search crashed: %s %r", cid, q)
                msg = f"{type(e).__name__}: {short_error(str(e))}"
                report.searches.append(entry | {"found": 0, "error": msg})
                report.failures.append({"url": name, "type": cid, "error": f"search “{q}”: {msg}"})
                continue
            # found: pages read; candidates: what the site returned; checked_by: "llm" when the
            # LLM picked the relevant ones, "site" when its results were taken unfiltered
            report.searches.append(entry | {
                "found": len(urls), "candidates": len(candidates), "checked_by": "llm" if judged else "site",
            })
            for url in urls:
                if sq.optional != sq.keyword:  # an unstarred-alone search found no starred keyword
                    found_by[url] = merge_keywords(found_by.get(url), [sq.keyword])
                if url not in specs:
                    # Economic Times reads only the topic articles about search_keyword: the
                    # unstarred word for its unstarred-alone searches
                    specs[url] = SourceSpec(
                        url=url, type=cs.source_type, campaign=cs.campaign, country=cs.country,
                        label=f"{name} · {sq.label}", search_keyword=sq.keyword,
                    )
                if sq.optional:
                    _add_found_optional(specs[url], [sq.optional])
    return list(specs.values()), found_by


def _add_found_optional(spec: SourceSpec, optional: list[str] | None) -> None:
    """Record on the page which unstarred keywords' searches returned it (saved on its rows as
    `optional_keywords`, the strongest tag signal)."""
    if optional:
        spec.hint["found_optional"] = merge_keywords(spec.hint.get("found_optional"), optional)


async def _run_channel_specs(
    channel: str, keywords: list[str], locations: list[str] | None, report: IngestReport, progress: ProgressFn,
    optional: list[str] | None = None,
) -> tuple[list[SourceSpec], dict[str, list[str]]]:
    """Web search / SAM.gov: planned across all keywords with a per-run call budget."""
    name = "Web search" if channel == WEB_CHANNEL else "SAM.gov"
    try:
        if channel == WEB_CHANNEL:
            return await web.discover(keywords, locations, report, progress, optional=optional)
        return await sam.discover(keywords, report, progress, optional=optional)
    except Exception as e:  # one channel must not stop the others
        log.exception("%s crashed", name)
        msg = f"{type(e).__name__}: {short_error(sam.redact(str(e)))}"
        report.failures.append({"url": name, "type": channel, "error": msg})
        return [], {}


async def ingest(
    *,
    keywords: list[str],
    channels: list[str],
    fresh: bool = False,
    locations: list[str] | None = None,
    channel_names: dict[str, str] | None = None,
    on_progress: ProgressFn | None = None,
    optional_keywords: list[str] | None = None,
) -> IngestReport:
    """Search the channels for the starred keywords (search.py, and web.py for the web-search
    channel with the picked `locations`), then crawl, extract, check and save what the searches
    found. `optional_keywords` (the unstarred pills) are searched too, paired with the starred
    ones; they never decide what is saved. Raises ValueError without keywords or channels."""
    keywords = [k.strip() for k in (keywords or []) if k.strip()]
    if not keywords or not channels:
        raise ValueError(
            "a run needs at least one keyword and one channel: only keyword searches are run"
        )
    optional = kwm.optional_terms(keywords, optional_keywords or [])
    progress = on_progress or (lambda *_a, **_k: None)
    reg = registry()
    report = IngestReport()

    s = get_settings()
    async with (
        make_crawler() as crawler,
        httpx.AsyncClient(headers={"User-Agent": s.http_user_agent}, follow_redirects=True, timeout=60) as http,
    ):
        ctx = ExtractContext(crawler=crawler, http=http, fresh=fresh)
        site_channels = [c for c in channels if c not in RUN_CHANNELS]
        specs, found_by = await _search_specs(
            keywords, site_channels, ctx, report, progress, channel_names or {}, optional
        )
        for channel in (SAM_CHANNEL, WEB_CHANNEL):  # SAM.gov first: exact data, cheap to merge
            if channel not in channels:
                continue
            known = {sp.url: sp for sp in specs}
            cspecs, cfound = await _run_channel_specs(channel, keywords, locations, report, progress, optional)
            for sp in cspecs:
                if sp.url in known:  # already read for a site search: keep what this search adds
                    _add_found_optional(known[sp.url], sp.hint.get("found_optional"))
                else:
                    specs.append(sp)
            for url, kws in cfound.items():
                found_by[url] = merge_keywords(found_by.get(url), kws)
        report.sources = len(specs)
        for sp in [sp for sp in specs if sp.type not in reg]:
            report.failures.append({"url": sp.url, "type": sp.type, "error": f"unknown source type {sp.type!r}"})
        specs = [sp for sp in specs if sp.type in reg]
        progress("planned", None, total=len(specs))

        prefetch_urls = [sp.url for sp in specs if reg[sp.type].prefetch]
        progress("crawling", None)
        pages = await crawl_many(crawler, prefetch_urls, fresh=fresh)

        lead_domains: dict[str, str] = {}
        # starred keywords: every saved lead that mentions one; unstarred: the leads it tags
        by_keyword: dict[str, Counter] = {k: Counter() for k in [*keywords, *optional]}
        for spec in specs:
            page = pages.get(spec.url)
            progress("extracting", spec)
            try:
                rows = await asyncio.wait_for(reg[spec.type].extractor(spec, page, ctx), timeout=s.source_timeout_s)
            except TimeoutError:
                log.warning("Extractor timed out after %ss for %s", s.source_timeout_s, spec.url)
                await _record(spec, ok=False, error=f"timed out after {s.source_timeout_s}s", report=report)
                progress("done", spec)
                continue
            except LeadDropped as e:
                _drop(report, spec.url, str(e), spec.search_keyword)
                await _record(spec, ok=True, rows=0, report=report)
                progress("done", spec)
                continue
            except ExtractionError as e:
                await _record(spec, ok=False, error=str(e), report=report)
                progress("done", spec)
                continue
            except Exception as e:  # keep one bad source from stopping the run
                log.exception("Extractor crashed for %s", spec.url)
                await _record(spec, ok=False, error=f"{type(e).__name__}: {short_error(str(e))}", report=report)
                progress("done", spec)
                continue

            saved = 0
            async with session_scope() as session:
                for row in rows:
                    mentioned = kwm.matched_keywords(keywords, row_text(row))
                    if not mentioned:
                        _drop(report, row.source_url, f"does not mention {', '.join(keywords)}", spec.search_keyword)
                        continue
                    if isinstance(row, Tender):
                        apply_renewal_date(row)
                    row.search_keywords = merge_keywords(row.search_keywords, mentioned)
                    found_opt = spec.hint.get("found_optional") or []
                    row.optional_keywords = merge_keywords(row.optional_keywords, found_opt)
                    await upsert(session, row)
                    saved += 1
                    for k in mentioned:
                        by_keyword[k][lead_label(row)] += 1
                    for k, _ in tag_keywords(row, optional, shown=mentioned, found=found_opt):
                        by_keyword[k][lead_label(row)] += 1
                await session.commit()
            if saved and spec.hint.get("web"):
                lead_domains.setdefault(spec.hint.get("domain") or "", spec.url)
            await _record(spec, ok=True, rows=saved, report=report)
            progress("done", spec)

    report.by_keyword = {k: dict(c) for k, c in by_keyword.items()}
    lead_domains.pop("", None)
    if lead_domains:
        try:
            await web.learn_domains({}, lead_domains)
        except Exception:  # domain memory is a convenience; never fail a run on it
            log.exception("Could not record web lead domains")
    return report


def _drop(report: IngestReport, url: str, reason: str, keyword: str | None) -> None:
    entry: dict[str, Any] = {"url": url, "reason": reason}
    if keyword:
        entry["keyword"] = keyword
    report.dropped.append(entry)


async def _record(
    spec: SourceSpec, *, ok: bool, report: IngestReport, rows: int = 0, error: str | None = None
) -> None:
    async with session_scope() as session:
        session.add(CrawlLog(url=spec.url, source_type=spec.type, ok=ok, rows=rows, error=error))
        await session.commit()
    if ok:
        report.succeeded += 1
        report.rows += rows
    else:
        entry: dict[str, Any] = {"url": spec.url, "type": spec.type, "error": error}
        if spec.search_keyword:
            entry["keyword"] = spec.search_keyword
        report.failures.append(entry)
