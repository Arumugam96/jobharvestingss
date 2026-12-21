"""Ingest: pick the pages -> crawl -> extract -> score -> upsert.

Two ways to pick the pages:
- keyword search (`keywords` + `channels`): each channel's site search (search.py) is run
  for each keyword and the result pages are read; every row is tagged with the keywords
  whose search found it (`search_keywords`).
- radar (no keywords): the configured pages in sources.yaml, filtered by type/campaign/url.
"""
import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from app.dynamic365.config import get_settings
from app.dynamic365.crawler import crawl_many, make_crawler, short_error
from app.dynamic365.db import merge_keywords, session_scope, upsert
from app.dynamic365.extractors import registry
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import CrawlLog, Tender
from app.dynamic365.scoring import apply_renewal_date
from app.dynamic365.search import CHANNEL_SEARCH, SearchError, candidate_pool, pick_relevant

log = logging.getLogger(__name__)


def load_sources(path: Path | None = None) -> list[SourceSpec]:
    path = path or get_settings().sources_file
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [SourceSpec(**s) for s in data.get("sources", [])]


@dataclass
class IngestReport:
    sources: int = 0
    succeeded: int = 0
    rows: int = 0
    failures: list[dict] = field(default_factory=list)
    # keyword mode: one entry per (channel, keyword) search
    searches: list[dict] = field(default_factory=list)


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
) -> tuple[list[SourceSpec], dict[str, list[str]]]:
    """Run every (channel, keyword) search. Returns the result pages (deduplicated by URL)
    and, per URL, the keywords whose search returned it."""
    limit = get_settings().search_max_results
    specs: dict[str, SourceSpec] = {}
    found_by: dict[str, list[str]] = {}
    for cid in channels:
        cs = CHANNEL_SEARCH.get(cid)
        name = names.get(cid, cid)
        if cs is None:
            report.failures.append({"url": name, "type": cid, "error": f"{name} has no keyword search"})
            continue
        for kw in keywords:
            progress("searching", None, label=f"Searching {name} for “{kw}”")
            try:
                candidates = await cs.search(kw, ctx, candidate_pool(limit) if cs.llm_judged else limit)
                judged = False
                if cs.llm_judged and candidates:
                    progress("searching", None, label=f"Checking {len(candidates)} {name} results for “{kw}”")
                    picked, judged = await pick_relevant(kw, candidates, limit)
                else:
                    picked = candidates[:limit]
                urls = [c.url for c in picked]
            except SearchError as e:
                report.searches.append({"channel": cid, "keyword": kw, "found": 0, "error": str(e)})
                report.failures.append({"url": name, "type": cid, "error": f"search “{kw}”: {e}"})
                continue
            except Exception as e:  # a broken searcher must not stop the other channels
                log.exception("Search crashed: %s %r", cid, kw)
                msg = f"{type(e).__name__}: {short_error(str(e))}"
                report.searches.append({"channel": cid, "keyword": kw, "found": 0, "error": msg})
                report.failures.append({"url": name, "type": cid, "error": f"search “{kw}”: {msg}"})
                continue
            # found: pages read; candidates: what the site returned; checked_by: "llm" when the
            # LLM picked the relevant ones, "site" when its results were taken unfiltered
            report.searches.append({
                "channel": cid, "keyword": kw, "found": len(urls), "candidates": len(candidates),
                "checked_by": "llm" if judged else "site",
            })
            for url in urls:
                found_by[url] = merge_keywords(found_by.get(url), [kw])
                if url not in specs:
                    specs[url] = SourceSpec(
                        url=url, type=cs.source_type, campaign=cs.campaign, country=cs.country,
                        label=f"{name} · {kw}", search_keyword=kw,
                    )
    return list(specs.values()), found_by


async def ingest(
    *,
    types: set[str] | None = None,
    campaign: str | None = None,
    url: str | None = None,
    fresh: bool = False,
    keywords: list[str] | None = None,
    channels: list[str] | None = None,
    channel_names: dict[str, str] | None = None,
    on_progress: ProgressFn | None = None,
) -> IngestReport:
    """Crawl, extract and save. With `keywords` and `channels`, search those channels' sites
    for the keywords (search.py); otherwise read the matching sources.yaml pages."""
    progress = on_progress or (lambda *_a, **_k: None)
    reg = registry()
    report = IngestReport()
    keywords = [k.strip() for k in (keywords or []) if k.strip()]
    search_mode = bool(keywords and channels)

    s = get_settings()
    async with (
        make_crawler() as crawler,
        httpx.AsyncClient(headers={"User-Agent": s.http_user_agent}, follow_redirects=True, timeout=60) as http,
    ):
        ctx = ExtractContext(crawler=crawler, http=http, fresh=fresh)
        found_by: dict[str, list[str]] = {}
        if search_mode:
            specs, found_by = await _search_specs(keywords, channels or [], ctx, report, progress, channel_names or {})
        else:
            specs = [
                sp for sp in load_sources()
                if (types is None or sp.type in types)
                and (campaign is None or sp.campaign == campaign)
                and (url is None or sp.url == url)
            ]
        report.sources = len(specs)
        for sp in [sp for sp in specs if sp.type not in reg]:
            report.failures.append({"url": sp.url, "type": sp.type, "error": f"unknown source type {sp.type!r}"})
        specs = [sp for sp in specs if sp.type in reg]
        progress("planned", None, total=len(specs))

        prefetch_urls = [sp.url for sp in specs if reg[sp.type].prefetch]
        progress("crawling", None)
        pages = await crawl_many(crawler, prefetch_urls, fresh=fresh)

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
            except ExtractionError as e:
                await _record(spec, ok=False, error=str(e), report=report)
                progress("done", spec)
                continue
            except Exception as e:  # keep one bad source from stopping the run
                log.exception("Extractor crashed for %s", spec.url)
                await _record(spec, ok=False, error=f"{type(e).__name__}: {short_error(str(e))}", report=report)
                progress("done", spec)
                continue

            tags = found_by.get(spec.url, [])
            async with session_scope() as session:
                for row in rows:
                    if isinstance(row, Tender):
                        apply_renewal_date(row)
                    if tags:
                        row.search_keywords = merge_keywords(row.search_keywords, tags)
                    await upsert(session, row)
                await session.commit()
            await _record(spec, ok=True, rows=len(rows), report=report)
            progress("done", spec)

    return report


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
