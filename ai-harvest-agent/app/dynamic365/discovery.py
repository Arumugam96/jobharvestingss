"""Adapters for the RFP Discovery page (harvest-agent/src/pages/RFPDiscovery.jsx).

- Connections: the channels the user picks, grouped; only channels with a keyword search
  (search.py + its URL in sources.yaml) are offered.
- Runs: "Run search" searches each selected channel's site for each keyword and reads the
  results (`pipeline.ingest(keywords=..., channels=...)`) in the background so the browser
  can poll progress. Only one run at a time (one headless browser per run).
- Requests: tenders + signals flattened into the row shape the page's table renders. With
  keywords, only rows a search for one of them found, never a text match.
  Every saved row is listed; `type` says whether a tender is still open (`tender_type`).
"""
import asyncio
import logging
import re
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

from sqlmodel import select

from app.dynamic365.db import merge_keywords, session_scope
from app.dynamic365.extractors.base import SourceSpec
from app.dynamic365.models import Signal, Tender
from app.dynamic365 import sam, web
from app.dynamic365 import keywords as kwm
from app.dynamic365.pipeline import ingest, row_text, tag_keywords
from app.dynamic365.scoring import score_signal, score_tender
from app.dynamic365.search import SAM_CHANNEL, WEB_CHANNEL, load_searches, load_unstarred_config, searchable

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
    SAM_CHANNEL: {
        "name": "SAM.gov", "domain": "sam.gov (US federal)",
        "group": "US public tenders", "types": {"us_sam"},
    },
    WEB_CHANNEL: {
        "name": "Web search", "domain": "open web (LangSearch)",
        "group": "Web", "types": {"web_tender", "web_request", "web_news", "web_page"},
    },
}
_CHANNEL_BY_TYPE = {t: cid for cid, ch in CHANNELS.items() for t in ch["types"]}


def channel_for(source_type: str) -> str | None:
    return _CHANNEL_BY_TYPE.get(source_type)


async def connections() -> list[dict[str, Any]]:
    """The searchable channels (a searcher in search.py and a URL in sources.yaml), grouped for
    the Connections picker. Channels without a keyword search are not offered."""
    searches = load_searches()
    max_unstarred = load_unstarred_config().max_searches
    groups: dict[str, list[dict[str, Any]]] = {}
    for cid, ch in CHANNELS.items():
        if not searchable(cid):
            continue
        item = {
            "id": cid,
            "name": ch["name"],
            "domain": ch["domain"],
            "connected": True,
            "searchable": True,
            "search_url": searches[cid]["url"],
            "search_method": searches[cid].get("method"),
            # unstarred keywords searched per run (web search and SAM.gov: inside their own cap)
            "max_unstarred_searches": max_unstarred,
        }
        if cid == WEB_CHANNEL:
            cfg = web.load_config()
            item |= {"locations": cfg.locations, "default_locations": cfg.default_locations,
                     "max_searches": cfg.max_searches,
                     "phrasings": sum(len(v) for v in cfg.phrasings.values())}
        elif cid == SAM_CHANNEL:
            item["max_calls"] = sam.load_config().max_calls
        groups.setdefault(ch["group"], []).append(item)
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
    locations: list[str] | None = None  # web search only; None = the configured default
    optional_keywords: list[str] = field(default_factory=list)  # unstarred: also searched, never required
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
MAX_RUN_KEYWORDS = 25  # starred + unstarred per run (the page caps its pills at the same number)


def list_runs() -> list[Run]:
    return sorted(_runs.values(), key=lambda r: r.started_at, reverse=True)


def get_run(run_id: str) -> Run | None:
    return _runs.get(run_id)


def active_run() -> Run | None:
    return next((r for r in _runs.values() if r.status == "running"), None)


def start_run(
    keywords: list[str],
    channel_ids: list[str],
    fresh: bool = True,
    locations: list[str] | None = None,
    optional_keywords: list[str] | None = None,
) -> Run:
    """Start a background run: each selected channel's site is searched for each keyword
    (only searchable channels are allowed); web search also uses `locations` (None = the
    configured default, [] = no location). `optional_keywords` (unstarred) are searched too,
    each on its own, after them. Everything the searches return is saved. Raises RunBusy / ValueError."""
    types_for(channel_ids)  # validate first: a bad request is a 422 even while busy
    keywords = [k.strip() for k in keywords if k.strip()]
    if not keywords:
        raise ValueError("enter at least one keyword: only keyword searches are run")
    optional = kwm.optional_terms(keywords, optional_keywords or [])
    if len(keywords) + len(optional) > MAX_RUN_KEYWORDS:
        raise ValueError(f"a search takes at most {MAX_RUN_KEYWORDS} keywords, starred and unstarred together")
    unsearchable = [CHANNELS[c]["name"] for c in channel_ids if not searchable(c)]
    if unsearchable:
        raise ValueError(f"no keyword search for: {', '.join(unsearchable)}")
    active = active_run()
    if active:
        raise RunBusy(active)
    # the page count is only known once the searches have run ("planned")
    if locations is None and WEB_CHANNEL in channel_ids:
        locations = web.load_config().default_locations
    run = Run(id=uuid.uuid4().hex[:12], keywords=keywords, sources=channel_ids, fresh=fresh, total=0,
              locations=locations if WEB_CHANNEL in channel_ids else None, optional_keywords=optional)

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
            report = await ingest(
                keywords=keywords, channels=channel_ids, fresh=fresh, on_progress=on_progress,
                locations=locations, channel_names={c: CHANNELS[c]["name"] for c in channel_ids},
                optional_keywords=optional,
            )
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
_COUNTRY = {"UK": "United Kingdom", "AE": "United Arab Emirates", "IN": "India", "US": "United States"}
# currency shown for a tender that states no value currency of its own
_COUNTRY_CURRENCY = {"UK": "GBP", "US": "USD", "AE": "AED", "UAE": "AED", "IN": "INR"}
_SIGNAL_TYPE = {"forum_post": "Forum", "news": "News", "competitor": "Competitor", "buyer_request": "Buyer request",
                "tender_page": "Tender page", "vendor": "Vendor page", "info": "Article", "job": "Job ad",
                "web_page": "Web page"}


def _source_name(source_type: str, url: str) -> str:
    cid = channel_for(source_type)
    if cid == WEB_CHANNEL or not cid:  # web leads: the site they were found on
        host = urlparse(url).netloc
        return host[4:] if host.startswith("www.") else host
    return CHANNELS[cid]["name"]


def _evidence(raw: dict[str, Any] | None) -> dict[str, str] | None:
    """keyword -> the sentence on the page that mentions it (web leads)."""
    ev = raw.get("keyword_evidence") if isinstance(raw, dict) else None
    if not isinstance(ev, dict):
        return None
    return {k: v for k, v in ev.items() if v} or None


# OCDS / Contracts Finder statuses, and Find a Tender notice codes (UK1-3 planning, UK4 open,
# UK5 and up award / contract / termination)
_PLANNED_STATUS = re.compile(r"^\s*(planning|planned|future)", re.I)
_DEAD_STATUS = re.compile(r"^\s*(awarded|cancel|complete|unsuccessful|withdrawn|closed|inactive)", re.I)
_UK_CODE = re.compile(r"^\s*UK(\d+)\b", re.I)


def tender_type(t: Tender, window: str | None) -> str:
    """What the table calls a tender: Tender (open for bids), Planned, Renewal (a running
    contract with a known end), Closed, or Notice when nothing says which."""
    m = _UK_CODE.match(t.notice_type or "")
    code = int(m.group(1)) if m else 4
    if code < 4 or _PLANNED_STATUS.match(t.status or ""):
        return "Planned"
    dead = code > 4 or bool(_DEAD_STATUS.match(t.status or ""))
    if window == "open_now" and not dead:
        return "Tender"
    if window in ("in_window", "later"):
        return "Renewal"
    return "Closed" if dead or window == "expired" else "Notice"


def _tender_row(t: Tender, today: date) -> dict[str, Any]:
    sc = score_tender(t, today)
    # The "deadline" column: the bid deadline, or for a running contract the date it is next
    # likely to be competed (renewal radar).
    kind = tender_type(t, sc.window)
    due, due_kind = (t.renewal_date, "renewal") if kind == "Renewal" else (t.tender_deadline, "closing")
    currency = t.value_currency or _COUNTRY_CURRENCY.get(t.country, "GBP")
    return {
        "id": f"tender-{t.id}", "lead_kind": "tender", "lead_id": t.id, "uid": t.uid,
        "type": kind,
        "title": t.title, "ref": t.reference,
        "buyer": t.buyer_name or "—", "location": _COUNTRY.get(t.country, t.country),
        "sourceName": _source_name(t.source_type, t.source_url), "sourceUrl": t.source_url,
        "posted": t.published_date.isoformat() if t.published_date else None,
        "due": due.isoformat() if due else None, "dueKind": due_kind,
        "value": t.value_amount, "currency": currency,
        "locale": _LOCALE.get(currency, "en-GB"),
        "match": sc.score, "window": sc.window, "reasons": sc.reasons,
        "contactName": t.buyer_contact_name, "email": t.buyer_email, "phone": t.buyer_phone,
        "description": t.description, "products": t.d365_products, "serviceType": t.service_type,
        "incumbent": t.incumbent_supplier,
        "contractStart": t.contract_start.isoformat() if t.contract_start else None,
        "contractEnd": t.contract_end.isoformat() if t.contract_end else None,
        "extensionEnd": t.extension_end.isoformat() if t.extension_end else None,
        "campaign": t.campaign, "extraction": t.extraction_method, "evidence": _evidence(t.raw),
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
        "campaign": s.campaign, "extraction": s.extraction_method, "evidence": _evidence(s.raw),
    }


def _tags(lead: Tender | Signal, matched: list[str], also: list[str], max_tags: int) -> list[dict[str, Any]]:
    """The keyword tags a row shows, most relevant first, at most `max_tags`: the starred
    keywords that found it ("unconfirmed" when the lead's text does not mention it, e.g. a
    SAM.gov category listing), then unstarred ones by strength (pipeline.optional_strength:
    strong = its search found the lead or it is in the title; medium = mentioned at least
    twice or in the quoted evidence; a single passing mention gets no tag). Unstarred
    candidates: the page's current unstarred pills (`also`) and the ones whose search
    found the lead (saved on it), so a lead keeps its tags with no pills typed."""
    found = list(lead.optional_keywords or [])
    candidates = merge_keywords(also, found)
    picked = tag_keywords(lead, candidates, shown=matched, found=found) if candidates else []
    text = row_text(lead)
    tags = [{"keyword": k, "starred": True, "strength": "strong" if kwm.matches(k, text) else "unconfirmed"}
            for k in matched]
    tags += [{"keyword": k, "starred": False, "strength": st} for k, st in picked]
    if not tags:  # found only by unstarred searches, and its text mentions none of them
        tags = [{"keyword": k, "starred": False, "strength": "unconfirmed"} for k in found]
    return tags[:max_tags]


async def requests(
    keywords: list[str] | None = None,
    channel_ids: list[str] | None = None,
    also: list[str] | None = None,
) -> list[dict[str, Any]]:
    """All leads as table rows, best first. With `keywords`, only the rows a site search for
    one of them found (`search_keywords`, case-insensitive) — the result of "Run search",
    not a text filter over everything saved. With `channel_ids`, only rows from those channels.
    Each row carries `keyword` (the first requested keyword that found it, else the first
    keyword that ever found it), `keywords` (every keyword that ever found it) and
    `matchedKeywords` (the requested ones that found it; all of them without `keywords`).

    `also` (unstarred keywords): with `keywords`, rows a search for one of them found are listed
    too. Each row gets
    `tags` ([{keyword, starred, strength}], the most relevant few, see `_tags`) and
    `alsoKeywords` (the unstarred keywords among them)."""
    wanted = {k.strip().lower(): k.strip() for k in (keywords or []) if k.strip()}
    optional = merge_keywords([k for k in (also or []) if k.strip()])
    also_wanted = {k.lower() for k in optional}
    max_tags = load_unstarred_config().max_tags
    types = types_for(channel_ids) if channel_ids else None
    today = date.today()
    async with session_scope() as session:
        tenders = (await session.exec(select(Tender))).all()
        signals = (await session.exec(select(Signal))).all()
    leads: list[Tender | Signal] = [
        t for t in tenders if types is None or t.source_type in types
    ]
    leads += [s for s in signals if types is None or s.source_type in types]
    out = []
    for lead in leads:
        found_by = lead.search_keywords or []
        matched = [k for k in found_by if k.lower() in wanted] if wanted else list(found_by)
        if wanted and not matched and not also_wanted & {k.lower() for k in lead.optional_keywords or []}:
            continue
        row = _tender_row(lead, today) if isinstance(lead, Tender) else _signal_row(lead, today)
        row["keyword"] = matched[0] if matched else None
        row["keywords"] = found_by
        row["matchedKeywords"] = matched
        row["tags"] = _tags(lead, matched, optional, max_tags)
        row["alsoKeywords"] = [t["keyword"] for t in row["tags"] if not t["starred"]]
        out.append(row)
    return sorted(out, key=lambda r: r["match"], reverse=True)
