"""SAM.gov channel ("sam-gov"): open US federal opportunities.

API (URLs in sources.yaml, searches.sam-gov): GET <url>?api_key=...&postedFrom=MM/dd/yyyy&postedTo=...
(range <= 1 year), limit <= 1000, offset; filters used here: title (a plain substring match on the
notice title), ncode (NAICS), rdlfrom (response deadline from). Each record's `description` is
only a link (endpoints.description_api) that needs another call. Docs:
open.gsa.gov/api/get-opportunities-public-api

Every call counts against the key's daily limit (SAM.gov: as low as 10/day without a role,
1,000 with one), so a run spends at most `max_calls_per_run` (sources.yaml `sam_gov`):
  1. one title search per starred keyword (canonical spelling), open notices of the last year;
  2. one pull per NAICS code, open notices posted in the last `posted_days` (SAM.gov has no
     full-text search, so these are listed whatever their title says);
  3. one title search per unstarred keyword (at most unstarred_keywords.max_searches);
  4. with the calls left: the description of each notice whose title mentions a keyword.
Every keyword is searched on its own; keywords are never combined in one query.
Nothing found is filtered out: every notice is saved whatever its type, deadline or wording, and
the table marks the ones whose text does not mention the keyword. HTTP 429 stops SAM.gov for the
run with an error and sets `limit_reached` / `retry_at` (from its Retry-After header) for the UI.

The key travels in the query string, so it is redacted from httpx's log lines and from every
error message this module produces.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from bs4 import BeautifulSoup

from app.dynamic365 import keywords as kwm
from app.dynamic365.config import get_settings
from app.dynamic365.crawler import Page
from app.dynamic365.db import merge_keywords
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import Tender
from app.dynamic365.text_utils import detect_d365_products

log = logging.getLogger(__name__)

# URLs come from sources.yaml (searches.sam-gov: url + endpoints.description_api / notice_page)
SOURCE_TYPE = "us_sam"
CHANNEL = "sam-gov"
_KEY_RX = re.compile(r"(api_key=)[^&\s\"']+", re.I)


def redact(text: str) -> str:
    out = _KEY_RX.sub(r"\1<hidden>", text or "")
    key = get_settings().sam_api_key
    return out.replace(key, "<hidden>") if key else out


class _RedactKey(logging.Filter):
    """httpx logs every request URL at INFO; SAM.gov's URLs carry the API key."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        if "api_key=" in msg:
            record.msg, record.args = redact(msg), ()
        return True


logging.getLogger("httpx").addFilter(_RedactKey())


class SamError(Exception):
    """A SAM.gov call failed; the message never contains the API key."""


class SamLimitReached(SamError):
    """HTTP 429: the key's daily request limit is used up. `retry_at`: when SAM.gov accepts
    calls again, None when it does not say."""

    def __init__(self, message: str, retry_at: datetime | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


def parse_retry_after(value: str | None) -> datetime | None:
    """A Retry-After header (HTTP date or seconds) as an aware UTC datetime, None if unusable."""
    value = (value or "").strip()
    try:
        if value.isdigit():
            return datetime.now(timezone.utc) + timedelta(seconds=int(value))
        at = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)


# --------------------------------------------------------------------------- config


@dataclass
class SamConfig:
    max_calls: int = 10
    posted_days: int = 30
    naics: list[str] = field(default_factory=list)


def load_config(path: Path | None = None) -> SamConfig:
    path = path or get_settings().sources_file
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("sam_gov") or {}
    return SamConfig(
        max_calls=int(data.get("max_calls_per_run", 10)),
        posted_days=int(data.get("posted_days", 30)),
        naics=[str(n) for n in data.get("naics") or []],
    )


# --------------------------------------------------------------------------- client


class SamClient:
    """SAM.gov calls with a per-run budget. Raises SamError / SamLimitReached."""

    def __init__(self, *, api_key: str | None = None, budget: int = 10, timeout_s: float = 60) -> None:
        from app.dynamic365.search import MissingEndpoint, endpoint, search_url

        key = api_key if api_key is not None else get_settings().sam_api_key
        self.api_key = (key or "").split("#")[0].strip().strip('"').strip("'")
        if not self.api_key:
            raise SamError("SAM_API_KEY is not set in ai-harvest-agent/.env")
        try:
            self.search_url = search_url(CHANNEL)
            self.description_url = endpoint(CHANNEL, "description_api")
        except MissingEndpoint as e:
            raise SamError(str(e)) from None
        self.budget, self.calls, self.timeout_s = budget, 0, timeout_s

    @property
    def left(self) -> int:
        return max(self.budget - self.calls, 0)

    async def _get(self, url: str, params: dict[str, Any]) -> httpx.Response:
        if not self.left:
            raise SamError("the SAM.gov call budget for this run is used up")
        self.calls += 1
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as c:
                r = await c.get(url, params={**params, "api_key": self.api_key})
        except httpx.HTTPError as e:
            raise SamError(redact(f"SAM.gov request failed: {type(e).__name__}: {e}")) from None
        if r.status_code == 429:
            raise SamLimitReached(
                "SAM.gov daily request limit reached for this API key (HTTP 429)",
                parse_retry_after(r.headers.get("retry-after")),
            )
        if r.status_code != 200:
            raise SamError(redact(f"SAM.gov HTTP {r.status_code}: {r.text[:200]}"))
        return r

    async def search(self, **params: Any) -> tuple[list[dict[str, Any]], int]:
        """(records, totalRecords)."""
        r = await self._get(self.search_url, {"offset": 0, **params})
        try:
            data = r.json()
        except ValueError:
            raise SamError("SAM.gov returned a non-JSON search response") from None
        return list(data.get("opportunitiesData") or []), int(data.get("totalRecords") or 0)

    async def description(self, notice_id: str) -> str:
        r = await self._get(self.description_url, {"noticeid": notice_id})
        try:
            body = r.json()
            raw = body.get("description") if isinstance(body, dict) else str(body)
        except ValueError:
            raw = r.text
        if not raw or "description not found" in raw.lower():
            return ""
        return BeautifulSoup(raw, "lxml").get_text(" ", strip=True)


# --------------------------------------------------------------------------- discover


def _sam_date(d: date) -> str:
    return f"{d:%m/%d/%Y}"


def parse_sam_date(value: Any) -> date | None:
    """'2027-02-08T17:00:00-05:00' / '2026-12-16' / '2026-12-16 10:00:00' -> date."""
    if not value:
        return None
    s = str(value).strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", s)
        return date.fromisoformat(m.group(1)) if m else None


def _hint_rank(title: str, hints: list[str]) -> int | None:
    t = title.lower()
    return next((i for i, h in enumerate(hints) if re.search(rf"(?<!\w){re.escape(h.lower())}(?!\w)", t)), None)


async def discover(
    keywords: list[str],
    report: Any,
    progress: Any,
    client: SamClient | None = None,
    *,
    optional: list[str] | None = None,
) -> tuple[list[SourceSpec], dict[str, list[str]]]:
    """Steps 1-4 (see the module docstring). Fills `report.sam` and `report.searches`.
    Returns every notice found and, per URL, the starred keywords it was found for (a NAICS pull
    is made for all of them). A notice an `optional` (unstarred) keyword's title search returned
    carries it in `hint["found_optional"]`."""
    cfg = load_config()
    today = date.today()
    sam: dict[str, Any] = {
        "calls": 0, "budget": cfg.max_calls, "title_searches": 0, "naics_pulls": 0, "descriptions_read": 0,
        "notices_seen": 0, "kept": 0, "mention": 0, "not_returned": 0, "errors": [],
        "limit_reached": False, "retry_at": None,
    }  # fmt: skip
    report.sam = sam

    def fail(msg: str) -> None:
        sam["errors"].append(msg)
        report.failures.append({"url": "SAM.gov", "type": "sam-gov", "error": msg})

    try:
        from app.dynamic365.search import MissingEndpoint, endpoint, load_unstarred_config

        notice_page = endpoint(CHANNEL, "notice_page")  # the link saved on each lead
        client = client or SamClient(budget=cfg.max_calls)
    except (SamError, MissingEndpoint) as e:
        fail(str(e))
        return [], {}

    notices: dict[str, dict[str, Any]] = {}  # noticeId -> record
    texts: dict[str, str] = {}  # noticeId -> description text, when read
    by_starred: dict[str, list[str]] = {}  # noticeId -> starred keywords it was found for
    by_optional: dict[str, list[str]] = {}  # noticeId -> unstarred keywords it was found for

    def add(recs: list[dict[str, Any]], total: int, kws: list[str], found: dict[str, list[str]]) -> None:
        sam["not_returned"] += max(total - len(recs), 0)  # more matches than one call returns
        for r in recs:
            if nid := r.get("noticeId"):
                notices.setdefault(nid, r)
                found[nid] = merge_keywords(found.get(nid), kws)
    stopped = False

    async def call(label: str, coro_fn, entry: dict[str, Any]):
        nonlocal stopped
        progress("searching", None, label=label)
        try:
            return await coro_fn()
        except SamLimitReached as e:
            stopped = True
            sam["limit_reached"] = True
            sam["retry_at"] = e.retry_at.isoformat() if e.retry_at else None
            entry["error"] = str(e)
            fail(str(e))
        except SamError as e:
            entry["error"] = str(e)
            fail(str(e))
        finally:
            sam["calls"] = client.calls
        return None

    seen_titles: set[str] = set()

    async def title_search(kw: str, *, starred: bool) -> None:
        """One keyword's title search (canonical spelling; aliases are searched once)."""
        term = kwm.canonical(kw)
        if term.lower() in seen_titles or stopped or not client.left:
            return
        seen_titles.add(term.lower())
        entry: dict[str, Any] = {"channel": "sam-gov", "keyword": kw, "query": f"title contains “{term}”"}
        if not starred:
            entry["optional"] = kw
        res = await call(
            f"SAM.gov: notices titled “{term}”",
            lambda: client.search(
                title=term, postedFrom=_sam_date(today - timedelta(days=364)), postedTo=_sam_date(today),
                rdlfrom=_sam_date(today), limit=100,
            ),
            entry,
        )
        sam["title_searches"] += 1
        if res is not None:
            recs, total = res
            entry["found"] = len(recs)
            add(recs, total, [kw], by_starred if starred else by_optional)
        report.searches.append(entry)

    # 1. each starred keyword
    for kw in keywords:
        await title_search(kw, starred=True)

    # 2. NAICS pulls (recent open IT notices)
    for code in cfg.naics:
        if stopped or not client.left:
            break
        entry = {"channel": "sam-gov", "keyword": None, "query": f"NAICS {code}, last {cfg.posted_days} days"}
        res = await call(
            f"SAM.gov: open NAICS {code} notices",
            lambda code=code: client.search(
                ncode=code, postedFrom=_sam_date(today - timedelta(days=cfg.posted_days)),
                postedTo=_sam_date(today), rdlfrom=_sam_date(today), limit=1000,
            ),
            entry,
        )
        sam["naics_pulls"] += 1
        if res is not None:
            recs, total = res
            entry["found"] = len(recs)
            add(recs, total, keywords, by_starred)
        report.searches.append(entry)

    # 3. each unstarred keyword
    for kw in kwm.optional_terms(keywords, optional or [])[: load_unstarred_config().max_searches]:
        await title_search(kw, starred=False)
    sam["notices_seen"] = len(notices)

    # 4. descriptions, for the notices whose title mentions a keyword
    wanted = [*keywords, *(optional or [])]
    for nid, r in notices.items():
        if stopped or not client.left:
            break
        if not kwm.matched_keywords(wanted, r.get("title") or ""):
            continue
        entry = {"channel": "sam-gov", "keyword": None, "query": f"description of {nid}"}
        text = await call(f"SAM.gov: reading notice {nid}", lambda nid=nid: client.description(nid), entry)
        if text is not None:
            sam["descriptions_read"] += 1
            texts[nid] = text

    specs: list[SourceSpec] = []
    found_by: dict[str, list[str]] = {}
    for nid, r in notices.items():
        url = notice_page.format(id=nid)
        mentioned = kwm.matched_keywords(wanted, f"{r.get('title') or ''}\n{texts.get(nid) or ''}")
        sam["mention"] += bool(mentioned)
        hint = {"record": r, "description": texts.get(nid), "keywords": mentioned}
        if nid in by_optional:
            hint["found_optional"] = by_optional[nid]
        specs.append(SourceSpec(
            url=url, type=SOURCE_TYPE, campaign="tenders", country="US",
            label=f"SAM.gov · {(r.get('title') or nid)[:80]}",
            search_keyword=(mentioned or by_starred.get(nid) or by_optional.get(nid) or [None])[0], hint=hint,
        ))  # fmt: skip
        found_by[url] = by_starred.get(nid, [])
    sam["kept"] = len(specs)
    sam["calls"] = client.calls
    return specs, found_by


# --------------------------------------------------------------------------- record -> Tender


def _buyer(path: str | None) -> str | None:
    parts = [p.strip() for p in (path or "").split(".") if p.strip()]
    if not parts:
        return None
    return parts[1] if len(parts) > 1 else parts[0]


def _contact(record: dict[str, Any]) -> dict[str, Any]:
    pocs = record.get("pointOfContact") or record.get("pointofContact") or []
    primary = next((p for p in pocs if (p.get("type") or "").lower() == "primary"), pocs[0] if pocs else {})
    return primary or {}


async def extract_sam_notice(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Tender]:
    """Builds the Tender from the SAM.gov API record the search already returned (no page fetch)."""
    from app.dynamic365.web import _service_type

    rec = (spec.hint or {}).get("record")
    if not rec:
        raise ExtractionError("no SAM.gov record for this notice (it is only read through a SAM.gov search)")
    desc = (spec.hint or {}).get("description") or None
    title = (rec.get("title") or "").strip() or spec.url
    poc = _contact(rec)
    award = rec.get("award") or {}
    text = f"{title}\n{desc or ''}"
    evidence = {k: kwm.evidence(k, text) for k in (spec.hint or {}).get("keywords") or []}
    return [Tender(
        uid=spec.url, source_url=spec.url, source_type=SOURCE_TYPE, campaign=spec.campaign, country="US",
        title=title, reference=rec.get("solicitationNumber") or None, ocid=None,
        notice_type=f"SAM.gov: {rec.get('type') or rec.get('baseType') or 'notice'}",
        status="open" if str(rec.get("active", "")).lower() == "yes" else "inactive",
        description=(desc[:2000] if desc else None),
        buyer_name=_buyer(rec.get("fullParentPathName")),
        buyer_contact_name=poc.get("fullName") or None, buyer_email=poc.get("email") or None,
        buyer_phone=poc.get("phone") or None,
        service_type=_service_type(text), d365_products=detect_d365_products(text),
        value_amount=float(award["amount"]) if str(award.get("amount") or "").replace(".", "", 1).isdigit() else None,
        value_currency="USD" if award.get("amount") else None,
        published_date=parse_sam_date(rec.get("postedDate")),
        tender_deadline=parse_sam_date(rec.get("responseDeadLine")),
        extraction_method="sam_api",
        raw={
            "noticeId": rec.get("noticeId"), "agency": rec.get("fullParentPathName"), "naics": rec.get("naicsCode"),
            "set_aside": rec.get("typeOfSetAsideDescription"), "type": rec.get("type"),
            "place_of_performance": rec.get("placeOfPerformance"), "keyword_evidence": evidence,
        },
    )]  # fmt: skip
