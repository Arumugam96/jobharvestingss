"""Ingest: load sources.yaml -> crawl -> extract -> score -> upsert."""
import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml

from app.dynamic365.config import get_settings
from app.dynamic365.crawler import crawl_many, make_crawler, short_error
from app.dynamic365.db import session_scope, upsert
from app.dynamic365.extractors import registry
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import CrawlLog, Tender
from app.dynamic365.scoring import apply_renewal_date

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


ProgressFn = Callable[[str, SourceSpec | None], None]


async def ingest(
    *,
    types: set[str] | None = None,
    campaign: str | None = None,
    url: str | None = None,
    fresh: bool = False,
    on_progress: ProgressFn | None = None,
) -> IngestReport:
    """Crawl, extract and save the matching sources.

    `on_progress(event, spec)` is called with event "planned" (spec None, once the source list
    is known), "crawling" (spec None, while pages are fetched in parallel), "extracting" before
    each source, and "done" after each source whether it succeeded or failed.
    """
    progress = on_progress or (lambda _event, _spec: None)
    reg = registry()
    specs = [
        s for s in load_sources()
        if (types is None or s.type in types)
        and (campaign is None or s.campaign == campaign)
        and (url is None or s.url == url)
    ]
    report = IngestReport(sources=len(specs))
    unknown = [s for s in specs if s.type not in reg]
    for s in unknown:
        report.failures.append({"url": s.url, "error": f"unknown source type {s.type!r}"})
    specs = [s for s in specs if s.type in reg]
    progress("planned", None)

    s = get_settings()
    async with (
        make_crawler() as crawler,
        httpx.AsyncClient(headers={"User-Agent": s.http_user_agent}, follow_redirects=True, timeout=60) as http,
    ):
        prefetch_urls = [sp.url for sp in specs if reg[sp.type].prefetch]
        progress("crawling", None)
        pages = await crawl_many(crawler, prefetch_urls, fresh=fresh)
        ctx = ExtractContext(crawler=crawler, http=http, fresh=fresh)

        for spec in specs:
            page = pages.get(spec.url)
            progress("extracting", spec)
            try:
                rows = await asyncio.wait_for(
                    reg[spec.type].extractor(spec, page, ctx), timeout=s.source_timeout_s
                )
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

            async with session_scope() as session:
                for row in rows:
                    if isinstance(row, Tender):
                        apply_renewal_date(row)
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
        report.failures.append({"url": spec.url, "type": spec.type, "error": error})
