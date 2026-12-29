"""SAM.gov channel ("sam-gov"): open US federal opportunities that mention a starred keyword.

API (URLs in sources.yaml, searches.sam-gov): GET <url>?api_key=...&postedFrom=MM/dd/yyyy&postedTo=...
(range <= 1 year), limit <= 1000, offset; filters used here: title (a plain substring match on the
notice title), ncode (NAICS), rdlfrom (response deadline from). Each record's `description` is
only a link (endpoints.description_api) that needs another call. Docs:
open.gsa.gov/api/get-opportunities-public-api

Every call counts against the key's daily limit (SAM.gov: as low as 10/day without a role,
1,000 with one), so a run spends at most `max_calls_per_run` (sources.yaml `sam_gov`):
  1. one title search per starred keyword (canonical spelling), open notices of the last year;
  2. one pull per NAICS code, open notices posted in the last `posted_days`;
  3. with the calls left: descriptions of pulled notices whose title looks like ERP / CRM /
     Microsoft work (`title_hints`, strongest first), checked for the keyword. Notices whose
     title mentions an unstarred keyword are read first; unstarred keywords add no calls.
A notice is kept only when its title or description mentions a starred keyword (keywords.py),
it is one of `notice_types`, and its response deadline is still ahead. Unchecked notices are
counted in the report, never saved unchecked. HTTP 429 stops SAM.gov for the run with an error.

The key travels in the query string, so it is redacted from httpx's log lines and from every
error message this module produces.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml
from bs4 import BeautifulSoup

from app.dynamic365 import keywords as kwm
from app.dynamic365.config import get_settings
from app.dynamic365.crawler import Page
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
    """HTTP 429: the key's daily request limit is used up."""


# --------------------------------------------------------------------------- config


@dataclass
class SamConfig:
    max_calls: int = 10
    posted_days: int = 30
    naics: list[str] = field(default_factory=list)
    notice_types: list[str] = field(default_factory=list)
    title_hints: list[str] = field(default_factory=list)


def load_config(path: Path | None = None) -> SamConfig:
    path = path or get_settings().sources_file
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("sam_gov") or {}
    return SamConfig(
        max_calls=int(data.get("max_calls_per_run", 10)),
        posted_days=int(data.get("posted_days", 30)),
        naics=[str(n) for n in data.get("naics") or []],
        notice_types=[str(t) for t in data.get("notice_types") or []],
        title_hints=[str(h) for h in data.get("title_hints") or []],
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
            raise SamLimitReached("SAM.gov daily request limit reached for this API key (HTTP 429)")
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
    """Steps 1-3 (see the module docstring). Fills `report.sam` and `report.searches`.
    `optional` (unstarred keywords) costs no calls: pulled notices whose title mentions one get
    their description read before the `title_hints` ones. A notice is still kept only when it
    mentions a starred keyword."""
    cfg = load_config()
    today = date.today()
    sam: dict[str, Any] = {
        "calls": 0, "budget": cfg.max_calls, "title_searches": 0, "naics_pulls": 0, "descriptions_read": 0,
        "notices_seen": 0, "kept": 0, "not_checked": 0, "dropped": {}, "errors": [],
    }  # fmt: skip
    report.sam = sam
    drops: dict[str, int] = {}

    def drop(reason: str, n: int = 1) -> None:
        drops[reason] = drops.get(reason, 0) + n

    def fail(msg: str) -> None:
        sam["errors"].append(msg)
        report.failures.append({"url": "SAM.gov", "type": "sam-gov", "error": msg})

    try:
        from app.dynamic365.search import MissingEndpoint, endpoint

        notice_page = endpoint(CHANNEL, "notice_page")  # the link saved on each lead
        client = client or SamClient(budget=cfg.max_calls)
    except (SamError, MissingEndpoint) as e:
        fail(str(e))
        return [], {}

    notices: dict[str, dict[str, Any]] = {}  # noticeId -> record
    texts: dict[str, str] = {}  # noticeId -> description text, when read
    stopped = False

    async def call(label: str, coro_fn, entry: dict[str, Any]):
        nonlocal stopped
        progress("searching", None, label=label)
        try:
            return await coro_fn()
        except SamLimitReached as e:
            stopped = True
            entry["error"] = str(e)
            fail(str(e))
        except SamError as e:
            entry["error"] = str(e)
            fail(str(e))
        finally:
            sam["calls"] = client.calls
        return None

    # 1. title search per starred keyword (canonical spelling; aliases searched together once)
    seen_titles: set[str] = set()
    for kw in keywords:
        term = kwm.canonical(kw)
        if term.lower() in seen_titles or stopped or not client.left:
            continue
        seen_titles.add(term.lower())
        entry: dict[str, Any] = {"channel": "sam-gov", "keyword": kw, "query": f"title contains “{term}”"}
        res = await call(
            f"SAM.gov: notices titled “{term}”",
            lambda term=term: client.search(
                title=term, postedFrom=_sam_date(today - timedelta(days=364)), postedTo=_sam_date(today),
                rdlfrom=_sam_date(today), limit=100,
            ),
            entry,
        )
        sam["title_searches"] += 1
        if res is not None:
            recs, total = res
            entry["found"] = len(recs)
            if total > len(recs):
                drop("more title matches than one call returns", total - len(recs))
            for r in recs:
                notices.setdefault(r.get("noticeId") or "", r)
        report.searches.append(entry)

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
            if total > len(recs):
                drop("more NAICS notices than one call returns", total - len(recs))
            for r in recs:
                notices.setdefault(r.get("noticeId") or "", r)
        report.searches.append(entry)
    notices.pop("", None)
    sam["notices_seen"] = len(notices)

    # 3. which notices mention a keyword: title first, then descriptions for the likely ones
    allowed = {t.lower() for t in cfg.notice_types}
    keep: dict[str, list[str]] = {}
    to_read: list[tuple[int, str]] = []
    for nid, r in notices.items():
        if allowed and (r.get("type") or r.get("baseType") or "").lower() not in allowed:
            drop("not an open solicitation type (award, special notice ...)")
            continue
        deadline = parse_sam_date(r.get("responseDeadLine"))
        if deadline is None:
            drop("no response deadline")
            continue
        if deadline < today:
            drop("response deadline passed")
            continue
        mentioned = kwm.matched_keywords(keywords, r.get("title") or "")
        if mentioned:
            keep[nid] = mentioned
            continue
        # an unstarred keyword in the title outranks every generic title hint
        rank = -1 if kwm.matched_keywords(optional or [], r.get("title") or "") else _hint_rank(
            r.get("title") or "", cfg.title_hints
        )
        if rank is None:
            drop("title not about ERP / CRM / Microsoft work")
        else:
            to_read.append((rank, nid))

    for _, nid in sorted(to_read):
        if stopped or not client.left:
            sam["not_checked"] += 1
            continue
        entry = {"channel": "sam-gov", "keyword": None, "query": f"description of {nid}"}
        text = await call(f"SAM.gov: reading notice {nid}", lambda nid=nid: client.description(nid), entry)
        if text is None:
            sam["not_checked"] += 1
            continue
        sam["descriptions_read"] += 1
        texts[nid] = text
        mentioned = kwm.matched_keywords(keywords, f"{notices[nid].get('title', '')}\n{text}")
        if mentioned:
            keep[nid] = mentioned
        else:
            drop("description does not mention the keyword")
    if sam["not_checked"]:
        drop("description not read (call budget used up or the call failed)", sam["not_checked"])

    specs: list[SourceSpec] = []
    found_by: dict[str, list[str]] = {}
    for nid, mentioned in keep.items():
        url = notice_page.format(id=nid)
        specs.append(SourceSpec(
            url=url, type=SOURCE_TYPE, campaign="tenders", country="US",
            label=f"SAM.gov · {(notices[nid].get('title') or nid)[:80]}", search_keyword=mentioned[0],
            hint={"record": notices[nid], "description": texts.get(nid), "keywords": mentioned},
        ))  # fmt: skip
        found_by[url] = mentioned
    sam["kept"] = len(specs)
    sam["calls"] = client.calls
    sam["dropped"] = drops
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
