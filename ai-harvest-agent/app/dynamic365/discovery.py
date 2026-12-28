"""Adapters for the RFP Discovery page (harvest-agent/src/pages/RFPDiscovery.jsx).

- Connections: the channels the user picks, grouped; `searchable` marks the ones with a
  keyword search (search.py).
- Runs: "Run search" searches each selected channel's site for each keyword and reads the
  results (`pipeline.ingest(keywords=..., channels=...)`) in the background so the browser
  can poll progress. Only one run at a time (one headless browser per run).
- Requests: tenders + signals flattened into the row shape the page's table renders. With
  keywords, only rows a search for one of them found (`search_keywords`), never a text match.
  Tenders are listed only while live (`is_live_tender`): open for bids, never awarded /
  cancelled / planning, and on Find a Tender a UK4 Tender notice.
"""
import asyncio
import logging
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlmodel import col, select

from app.dynamic365.config import get_settings
from app.dynamic365.db import session_scope
from app.dynamic365.extractors.base import SourceSpec
from app.dynamic365.models import CrawlLog, Signal, Tender
from app.dynamic365.pipeline import ingest, load_sources
from app.dynamic365.scoring import score_signal, score_tender
from app.dynamic365.search import searchable

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- connections

# channel id -> display info + the sources.yaml `type`s it covers. A new source type must be
# added here as well as in extractors/__init__.py.
CHANNELS: dict[str, dict[str, Any]] = {
    "find-a-tender": {
        "name": "Find a Tender", "domain": "find-tender.service.gov.uk",
        "group": "UK public tenders", "types": {"uk_tender_fts"},
    },
    "contracts-finder": {
        "name": "Contracts Finder", "domain": "contractsfinder.service.gov.uk",
        "group": "UK public tenders", "types": {"uk_tender_cf", "uk_tender_attachment"},
    },
    "uae-tenders": {
        "name": "UAE tender listings", "domain": "tendersontime.com",
        "group": "UAE e-invoicing", "types": {"uae_tender_listing"},
    },
    "uae-news": {
        "name": "E-invoicing news", "domain": "uaetechnewstracker.com",
        "group": "UAE e-invoicing", "types": {"news"},
    },
    "competitors": {
        "name": "Competitor websites", "domain": "dynamicsstream.com",
        "group": "UAE e-invoicing", "types": {"competitor"},
    },
    "dynamics-community": {
        "name": "Dynamics Community forum", "domain": "community.dynamics.com",
        "group": "Intent signals", "types": {"forum_post"},
    },
    "economic-times": {
        "name": "The Economic Times", "domain": "economictimes.indiatimes.com",
        "group": "Market insights", "types": {"et_news"},
    },
}
_CHANNEL_BY_TYPE = {t: cid for cid, ch in CHANNELS.items() for t in ch["types"]}


def channel_for(source_type: str) -> str | None:
    return _CHANNEL_BY_TYPE.get(source_type)


async def connections() -> list[dict[str, Any]]:
    """Channels grouped for the Connections picker, with each channel's configured sources
    and the result of their last crawl."""
    specs = load_sources()
    last: dict[str, CrawlLog] = {}
    async with session_scope() as session:
        for row in (await session.exec(select(CrawlLog).order_by(col(CrawlLog.ran_at).desc()))).all():
            last.setdefault(row.url, row)

    groups: dict[str, list[dict[str, Any]]] = {}
    for cid, ch in CHANNELS.items():
        mine = [s for s in specs if s.type in ch["types"]]
        if not mine and not searchable(cid):
            continue
        runs = [last[s.url] for s in mine if s.url in last]
        groups.setdefault(ch["group"], []).append({
            "id": cid,
            "name": ch["name"],
            "domain": ch["domain"],
            "connected": True,
            # False: no site search (bot-protected listing, single fixed pages) — only the
            # configured pages are read, so the page can't be used in a keyword search.
            "searchable": searchable(cid),
            "sources": len(mine),
            "labels": [s.label or s.url for s in mine],
            "last_run": max((r.ran_at for r in runs), default=None),
            "ok": sum(r.ok for r in runs),
            "failed": sum(not r.ok for r in runs),
        })
    return [{"group": g, "items": items} for g, items in groups.items()]


def types_for(channel_ids: list[str]) -> set[str]:
    unknown = [c for c in channel_ids if c not in CHANNELS]
    if unknown:
        raise ValueError(f"unknown source(s): {', '.join(unknown)}")
    return {t for c in channel_ids for t in CHANNELS[c]["types"]}


# --------------------------------------------------------------------------- runs


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Run:
    id: str
    keywords: list[str]
    sources: list[str]
    fresh: bool
    total: int
    status: str = "running"  # running | done | failed
    done: int = 0
    current: str | None = None
    started_at: datetime = field(default_factory=_now)
    finished_at: datetime | None = None
    report: dict[str, Any] | None = None
    error: str | None = None

    def out(self) -> dict[str, Any]:
        return asdict(self)


class RunBusy(Exception):
    def __init__(self, run: Run):
        super().__init__(f"a search is already running ({run.id})")
        self.run = run


_runs: dict[str, Run] = {}
_tasks: set[asyncio.Task] = set()
_MAX_KEPT = 20


def list_runs() -> list[Run]:
    return sorted(_runs.values(), key=lambda r: r.started_at, reverse=True)


def get_run(run_id: str) -> Run | None:
    return _runs.get(run_id)


def active_run() -> Run | None:
    return next((r for r in _runs.values() if r.status == "running"), None)


def start_run(keywords: list[str], channel_ids: list[str], fresh: bool = True) -> Run:
    """Start a background run for the selected channels. With keywords, each channel's site
    is searched for each keyword (only searchable channels are allowed); without, the
    channels' configured sources.yaml pages are re-read. Raises RunBusy / ValueError."""
    types = types_for(channel_ids)  # validate first: a bad request is a 422 even while busy
    keywords = [k.strip() for k in keywords if k.strip()]
    if keywords:
        unsearchable = [CHANNELS[c]["name"] for c in channel_ids if not searchable(c)]
        if unsearchable:
            raise ValueError(f"no keyword search for: {', '.join(unsearchable)}")
    active = active_run()
    if active:
        raise RunBusy(active)
    # keyword runs only know their page count once the searches have run ("planned")
    total = 0 if keywords else len([s for s in load_sources() if s.type in types])
    run = Run(id=uuid.uuid4().hex[:12], keywords=keywords, sources=channel_ids, fresh=fresh, total=total)

    def on_progress(event: str, spec: SourceSpec | None = None, **info: Any) -> None:
        if event == "searching":
            run.current = info.get("label")
        elif event == "planned":
            run.total = info.get("total", run.total)
        elif event == "crawling":
            run.current = f"Fetching {run.total} page{'s' if run.total != 1 else ''}"
        elif event == "extracting" and spec:
            run.current = spec.label or spec.url
        elif event == "done":
            run.done += 1

    async def _go() -> None:
        try:
            if keywords:
                report = await ingest(
                    keywords=keywords, channels=channel_ids, fresh=fresh, on_progress=on_progress,
                    channel_names={c: CHANNELS[c]["name"] for c in channel_ids},
                )
            else:
                report = await ingest(types=types, fresh=fresh, on_progress=on_progress)
            run.report = report.__dict__
            run.status = "done"
        except Exception as e:  # surfaced to the UI via GET /runs/{id}
            log.exception("RFP discovery run %s failed", run.id)
            run.status, run.error = "failed", f"{type(e).__name__}: {e}"[:500]
        finally:
            run.current = None
            run.finished_at = _now()

    task = asyncio.create_task(_go())  # needs a running loop: call from an async endpoint
    _tasks.add(task)  # keep a reference so the task is not garbage-collected mid-run
    task.add_done_callback(_tasks.discard)
    # Registered only once the task exists, so a failure above can't leave a phantom "running" run.
    _runs[run.id] = run
    for stale in list_runs()[_MAX_KEPT:]:
        _runs.pop(stale.id, None)
    return run


# --------------------------------------------------------------------------- requests (table rows)

_LOCALE = {"GBP": "en-GB", "AED": "en-AE", "EUR": "en-IE", "USD": "en-US", "INR": "en-IN"}
_COUNTRY = {"UK": "United Kingdom", "AE": "United Arab Emirates", "IN": "India"}
_SIGNAL_TYPE = {"forum_post": "Forum", "news": "News", "competitor": "Competitor"}


def _source_name(source_type: str, url: str) -> str:
    cid = channel_for(source_type)
    return CHANNELS[cid]["name"] if cid else urlparse(url).netloc


# Tender statuses that mean there is nothing left to bid on: OCDS planning/closed states, an
# award ("awarded (active)"), Contracts Finder's "awarded contract" / "closed" / "withdrawn".
_DEAD_STATUS = re.compile(
    r"^\s*(awarded|cancel|complete|unsuccessful|withdrawn|planning|planned|closed|future)", re.I
)
_FTS_CODE = re.compile(r"^\s*((?:UK|F)\d+)\b", re.I)


def is_live_tender(t: Tender, today: date) -> bool:
    """Whether a tender belongs in the RFP Discovery list: open for bids today (never a
    "Renewal" row), not awarded/cancelled/planning, and for Find a Tender a live notice code
    (UK4 Tender notice by default). Awarded, planning and cancelled notices stay in the DB
    for the renewal radar (/radar) but are not shown as requests."""
    if score_tender(t, today).window != "open_now":
        return False
    if t.status and _DEAD_STATUS.match(t.status):
        return False
    if t.source_type == "uk_tender_fts":
        m = _FTS_CODE.match(t.notice_type or "")
        live = {c.upper() for c in get_settings().live_fts_notice_codes}
        return bool(m) and m.group(1).upper() in live
    if t.source_type == "uk_tender_cf":
        # Contracts Finder has no UK codes; its equivalent of UK4 is an open "Contract" notice
        # ("Open opportunity"), not a Pipeline / pre-procurement (future opportunity) notice.
        kind = (t.notice_type or "").lower()
        return (t.status or "").lower() in ("open", "open opportunity") and not any(
            w in kind for w in ("pipeline", "preprocurement", "pre-procurement", "future")
        )
    return True


def _tender_row(t: Tender, today: date) -> dict[str, Any]:
    sc = score_tender(t, today)
    open_now = sc.window == "open_now"
    # The "deadline" column: the bid deadline while a tender is open, otherwise the date the
    # contract is next likely to be competed (renewal radar).
    due, due_kind = (t.tender_deadline, "closing") if open_now else (t.renewal_date, "renewal")
    return {
        "id": f"tender-{t.id}", "lead_kind": "tender", "lead_id": t.id, "uid": t.uid,
        "type": "Tender" if open_now else "Renewal",
        "title": t.title, "ref": t.reference,
        "buyer": t.buyer_name or "—", "location": _COUNTRY.get(t.country, t.country),
        "sourceName": _source_name(t.source_type, t.source_url), "sourceUrl": t.source_url,
        "posted": t.published_date.isoformat() if t.published_date else None,
        "due": due.isoformat() if due else None, "dueKind": due_kind,
        "value": t.value_amount, "currency": t.value_currency or "GBP",
        "locale": _LOCALE.get(t.value_currency or "GBP", "en-GB"),
        "match": sc.score, "window": sc.window, "reasons": sc.reasons,
        "contactName": t.buyer_contact_name, "email": t.buyer_email, "phone": t.buyer_phone,
        "description": t.description, "products": t.d365_products, "serviceType": t.service_type,
        "incumbent": t.incumbent_supplier,
        "contractStart": t.contract_start.isoformat() if t.contract_start else None,
        "contractEnd": t.contract_end.isoformat() if t.contract_end else None,
        "extensionEnd": t.extension_end.isoformat() if t.extension_end else None,
        "campaign": t.campaign, "extraction": t.extraction_method,
    }


def _signal_row(s: Signal, today: date) -> dict[str, Any]:
    sc = score_signal(s, today)
    upcoming = sorted(d["date"] for d in s.deadlines if d.get("date") and d["date"] >= today.isoformat())
    return {
        "id": f"signal-{s.id}", "lead_kind": "signal", "lead_id": s.id, "uid": s.uid,
        "type": _SIGNAL_TYPE.get(s.kind, s.kind.title()),
        "title": s.title, "ref": None,
        "buyer": s.organisation or s.author or "—", "location": _COUNTRY.get(s.country or "", s.country or "—"),
        "sourceName": _source_name(s.source_type, s.source_url), "sourceUrl": s.source_url,
        "posted": s.posted_date.isoformat() if s.posted_date else None,
        "due": upcoming[0] if upcoming else None, "dueKind": "deadline",
        "value": None, "currency": None, "locale": "en-GB",
        "match": sc.score, "window": None, "reasons": sc.reasons,
        # Forum posters' personal contact details are deliberately never collected.
        "contactName": None, "email": None, "phone": None,
        "description": s.summary, "products": s.d365_products, "serviceType": s.intent,
        "keyFacts": s.key_facts, "deadlines": s.deadlines,
        "migration": f"{s.from_system} -> {s.to_system}" if s.from_system or s.to_system else None,
        "campaign": s.campaign, "extraction": s.extraction_method,
    }


async def requests(keywords: list[str] | None = None, channel_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """All leads as table rows, best first. With `keywords`, only the rows a site search for
    one of them found (`search_keywords`, case-insensitive) — the result of "Run search",
    not a text filter over everything saved. With `channel_ids`, only rows from those channels.
    Each row carries `keyword` (the first requested keyword that found it, else the first
    keyword that ever found it) and `keywords` (all of them)."""
    wanted = {k.strip().lower(): k.strip() for k in (keywords or []) if k.strip()}
    types = types_for(channel_ids) if channel_ids else None
    today = date.today()
    async with session_scope() as session:
        tenders = (await session.exec(select(Tender))).all()
        signals = (await session.exec(select(Signal))).all()
    pairs: list[tuple[dict[str, Any], list[str]]] = []
    pairs += [
        (_tender_row(t, today), t.search_keywords or [])
        for t in tenders
        if (types is None or t.source_type in types) and is_live_tender(t, today)
    ]
    pairs += [(_signal_row(s, today), s.search_keywords or []) for s in signals if types is None or s.source_type in types]
    out = []
    for row, found_by in pairs:
        if wanted:
            kw = next((k for k in found_by if k.lower() in wanted), None)
            if kw is None:
                continue
        else:
            kw = found_by[0] if found_by else None
        row["keyword"] = kw
        row["keywords"] = found_by
        out.append(row)
    return sorted(out, key=lambda r: r["match"], reverse=True)
