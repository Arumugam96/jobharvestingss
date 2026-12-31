"""Web search channel ("web-search"): open-web LangSearch searches turned into rows.

1. Plan   every starred keyword x phrasing (sources.yaml `web_search`) x location picked in the
          UI, in priority order (first phrasing of each lead type first), then the same for
          each unstarred keyword on its own (keywords are never combined in one search), cut at
          `max_searches_per_run` for the WHOLE run (unstarred searches are cut first).
2. Search LangSearch with `summary: true`, so each hit arrives with page text.
3. Label  every hit with the LLM in small batches: tender / buyer_request / buying_news / vendor /
          info / job / other. The label only decides how the hit is read and what the table calls
          it; no hit is left out. If the LLM is off or fails, hits are saved as "other".
4. Read   tender, buyer-request and news pages (`extract_web_lead`): the LLM fills the lead's
          fields from the page text only, and a date is used only when it is also found in the
          page text (otherwise it stays empty). Every other hit, and any page that cannot be
          read, is saved from the search result itself (`search_result_row`).

Links to Find a Tender / Contracts Finder notices skip steps 3 and 4: they go to the official
API extractors (uk_tender.py), which are exact.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel
from sqlmodel import select

from app.dynamic365 import keywords as kwm
from app.dynamic365 import llm
from app.dynamic365.config import get_settings
from app.dynamic365.crawler import Page
from app.dynamic365.db import session_scope
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.langsearch import Hit, LangSearch, LangSearchError
from app.dynamic365.models import Signal, Tender, WebDomain
from app.dynamic365.text_utils import detect_d365_products, find_dates, parse_date, parse_money

log = logging.getLogger(__name__)

LEAD_TYPES = ("tender", "buyer_request", "buying_news")
LABELS = (*LEAD_TYPES, "vendor", "info", "job", "other")
# lead type -> (source type the extractor registry knows, campaign)
SOURCE_TYPE = {"tender": "web_tender", "buyer_request": "web_request", "buying_news": "web_news"}
CAMPAIGN = {"tender": "tenders", "buyer_request": "intent", "buying_news": "market_insights"}
PAGE_TYPE = "web_page"  # hits saved from the search result, without reading the page
RESULT_METHOD = "web_search_result"
# label -> Signal.kind of a row saved from the search result alone
RESULT_KIND = {"tender": "tender_page", "buyer_request": "buyer_request", "buying_news": "news",
               "vendor": "vendor", "info": "info", "job": "job"}  # fmt: skip
CLASSIFY_BATCH = 8  # hits per LLM call (small local models: keep the prompt well inside 8k)
CLASSIFY_TEXT_CHARS = 600
EXTRACT_TEXT_CHARS = 12_000


# --------------------------------------------------------------------------- config + plan


@dataclass
class WebConfig:
    max_searches: int = 15
    results_per_search: int = 10
    phrasings: dict[str, list[str]] = field(default_factory=dict)
    locations: list[str] = field(default_factory=list)
    default_locations: list[str] = field(default_factory=list)


def load_config(path: Path | None = None) -> WebConfig:
    path = path or get_settings().sources_file
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("web_search") or {}
    phr = data.get("phrasings") or {}
    return WebConfig(
        max_searches=int(data.get("max_searches_per_run", 15)),
        results_per_search=int(data.get("results_per_search", 10)),
        phrasings={t: [p for p in (phr.get(t) or []) if p] for t in LEAD_TYPES},
        locations=[str(x) for x in data.get("locations") or []],
        default_locations=[str(x) for x in data.get("default_locations") or []],
    )


@dataclass(frozen=True)
class PlannedSearch:
    keyword: str  # the one keyword searched, as the user typed it
    lead_type: str
    query: str
    location: str | None = None
    starred: bool = True


def _clean_locations(locations: list[str] | None) -> list[str]:
    out: list[str] = []
    for loc in locations or []:
        loc = re.sub(r"\s+", " ", str(loc)).strip()
        if loc and loc.lower() not in {x.lower() for x in out}:
            out.append(loc)
    return out


def plan_searches(
    keywords: list[str], locations: list[str] | None, cfg: WebConfig, optional: list[str] | None = None
) -> tuple[list[PlannedSearch], int]:
    """(searches to run, how many were possible before the cap). Every starred keyword's
    searches come first, then those of the unstarred `optional` ones, so the
    cap cuts unstarred searches before any starred one. Within each group the order is phrasing
    rank (each lead type's 1st phrasing, then each one's 2nd ...), then location, then lead
    type, then keyword: a cap cuts the least important searches, every location gets all
    three lead types before the next location, and every keyword gets the same phrasings."""
    depth = max((len(v) for v in cfg.phrasings.values()), default=0)
    locs: list[str | None] = list(_clean_locations(locations)) or [None]
    plan: list[PlannedSearch] = []
    seen: set[str] = set()
    for terms, starred in ((keywords, True), (optional or [], False)):
        for i in range(depth):
            rank = [(t, cfg.phrasings[t][i]) for t in LEAD_TYPES if i < len(cfg.phrasings.get(t, []))]
            for loc in locs:
                for lead_type, phrasing in rank:
                    for kw in terms:
                        q = re.sub(r"\s+", " ", phrasing.format(kw=kwm.canonical(kw), loc=loc or "")).strip()
                        if q.lower() in seen:  # 'dynamic 365' and 'D365' starred together search once
                            continue
                        seen.add(q.lower())
                        plan.append(PlannedSearch(kw, lead_type, q, loc, starred))
    return plan[: max(cfg.max_searches, 0)], len(plan)


# --------------------------------------------------------------------------- official links

_FTS_NOTICE = re.compile(
    r"find-tender\.service\.gov\.uk/(?:Notice/\d{6}-\d{4}|procurement/ocds-[\w-]+)", re.I
)
_CF_NOTICE = re.compile(r"contractsfinder\.service\.gov\.uk/Notice/[0-9a-f-]{36}", re.I)


def official_route(url: str) -> str | None:
    """Source type for links the official tender APIs read exactly, else None."""
    if _FTS_NOTICE.search(url):
        return "uk_tender_fts"
    if _CF_NOTICE.search(url):
        return "uk_tender_cf"
    return None


# --------------------------------------------------------------------------- LLM sorting


class _Label(BaseModel):
    index: int
    type: str
    organisation: str | None = None
    evidence: str | None = None


class _Labels(BaseModel):
    items: list[_Label] = []


_CLASSIFY = (
    "You sort web search results about {subject} for a team looking for NEW BUSINESS. For each "
    "numbered result choose one type:\n"
    "- tender: a procurement notice, RFP, RFQ, invitation to tender/bid or expression of interest "
    "published by (or for) the buying organisation.\n"
    "- buyer_request: a post or page where an organisation or person asks for a supplier, partner, "
    "consultant or help with it.\n"
    "- buying_news: news that a named organisation has chosen, bought or is adopting it.\n"
    "- vendor: a page by a company that SELLS it (products, services, consultancy, reseller), "
    "including its service pages, blogs and marketing case studies.\n"
    "- info: guides, explainers, comparisons, documentation or directories.\n"
    "- job: a job advert.\n"
    "- other: anything else.\n"
    "For each result also give `evidence`: copy, word for word, a short phrase (3-15 words) from "
    "that result's own text that shows its type; and `organisation`: the buying organisation's "
    "name if the text states it, else null. Return one item per result."
)


def _subject(keywords: list[str]) -> str:
    return ", ".join(f"“{kwm.canonical(k)}”" for k in keywords) or "the searched subject"


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def quote_found(quote: str | None, text: str) -> bool:
    """Whether `quote` is really in `text` (case and spacing ignored; >= 3 words)."""
    q = _norm(quote).strip(" .\"'“”")
    return len(q.split()) >= 3 and q in _norm(text)


@dataclass
class Candidate:
    hit: Hit
    keywords: list[str]  # starred keywords whose search found it
    lead_types: list[str]  # lead types of the phrasings that found it
    queries: list[str]
    route: str | None = None  # official extractor type, when the link is an official notice
    optional: list[str] = field(default_factory=list)  # unstarred keywords whose search found it

    @property
    def text(self) -> str:
        return f"{self.hit.title}\n{self.hit.text}"


async def classify(
    cands: list[Candidate], keywords: list[str]
) -> tuple[list[tuple[Candidate, _Label]], list[str]]:
    """Every candidate with its LLM label ("other" when the LLM gave none), and the errors."""
    labelled: list[tuple[Candidate, _Label]] = []
    errors: list[str] = []
    for start in range(0, len(cands), CLASSIFY_BATCH):
        batch = cands[start : start + CLASSIFY_BATCH]
        shown = [f"{c.hit.title}\n{c.hit.text[:CLASSIFY_TEXT_CHARS]}" for c in batch]
        listing = "\n\n".join(
            f"[{i}] ({c.hit.domain}) {s}" for i, (c, s) in enumerate(zip(batch, shown, strict=True))
        )
        res = await llm.extract(_Labels, _CLASSIFY.format(subject=_subject(keywords)), listing, "web search results")
        if res is None:
            errors.append(
                f"the LLM could not sort {len(batch)} web results (disabled, down or invalid reply); "
                "they are saved unsorted"
            )
        by_index = {it.index: it for it in (res.items if res else []) if 0 <= it.index < len(batch)}
        for i, c in enumerate(batch):
            it = by_index.get(i) or _Label(index=i, type="other")
            it.type = (it.type or "").strip().lower()
            if it.type not in LABELS:
                it.type = "other"
            if not quote_found(it.evidence, shown[i]):  # an invented quote proves nothing
                it.evidence = it.organisation = None
            labelled.append((c, it))
    return labelled, errors


# --------------------------------------------------------------------------- domain memory


async def learn_domains(leads: dict[str, str]) -> None:
    """Remember the domains that gave saved leads (domain -> a lead's URL)."""
    now = datetime.now(timezone.utc)
    async with session_scope() as s:
        for domain, url in leads.items():
            row = (await s.exec(select(WebDomain).where(WebDomain.domain == domain))).first()
            row = row or WebDomain(domain=domain)
            row.lead_hits += 1
            row.status, row.example_url, row.updated_at = "lead_source", url, now
            s.add(row)
        await s.commit()


async def list_domains() -> list[dict[str, Any]]:
    async with session_scope() as s:
        rows = (await s.exec(select(WebDomain))).all()
    return sorted(
        (r.model_dump(exclude={"id"}) for r in rows),
        key=lambda d: (d["status"], -d["lead_hits"], -d["vendor_hits"]),
    )


# --------------------------------------------------------------------------- discover


async def discover(
    keywords: list[str],
    locations: list[str] | None,
    report: Any,
    progress: Any,
    client: LangSearch | None = None,
    *,
    optional: list[str] | None = None,
) -> tuple[list[SourceSpec], dict[str, list[str]]]:
    """Steps 1-3. Returns one spec per hit and, per URL, the starred keywords that found it.
    Fills `report.web` and appends one `report.searches` entry per LangSearch call.
    `locations=None` uses the configured default (UAE); `[]` searches without a location.
    `optional` (unstarred keywords) are searched on their own after the starred ones, inside the
    same cap; a page they found carries them in `hint["found_optional"]`."""
    from app.dynamic365.search import load_unstarred_config

    cfg = load_config()
    if locations is None:
        locations = cfg.default_locations
    extra = kwm.optional_terms(keywords, optional or [])[: load_unstarred_config().max_searches]
    plan, possible = plan_searches(keywords, locations, cfg, extra)
    web: dict[str, Any] = {
        "planned": possible,
        "run": 0,
        "cap": cfg.max_searches,
        "skipped_by_cap": max(possible - len(plan), 0),
        "locations": _clean_locations(locations),
        "hits": 0,
        "unique": 0,
        "kept": {t: 0 for t in LABELS},
        "official_links": 0,
        "errors": [],
    }
    report.web = web
    try:
        client = client or LangSearch(count=cfg.results_per_search)
    except LangSearchError as e:
        web["errors"].append(str(e))
        report.failures.append({"url": "Web search", "type": "web-search", "error": str(e)})
        return [], {}

    pool: dict[str, Candidate] = {}
    for n, ps in enumerate(plan, 1):
        progress("searching", None, label=f"Web search {n}/{len(plan)}: {ps.query}")
        entry: dict[str, Any] = {
            "channel": "web-search",
            "keyword": ps.keyword,
            "query": ps.query,
            "lead_type": ps.lead_type,
            "location": ps.location,
        }
        if not ps.starred:
            entry["optional"] = ps.keyword
        try:
            hits = await client.search(ps.query)
        except LangSearchError as e:
            entry |= {"found": 0, "error": str(e)}
            report.searches.append(entry)
            report.failures.append(
                {"url": "Web search", "type": "web-search", "error": f"“{ps.query}”: {e}"}
            )
            continue
        finally:
            web["run"] += 1
        entry["found"] = len(hits)
        report.searches.append(entry)
        web["hits"] += len(hits)
        for h in hits:
            c = pool.get(h.url)
            if c is None:
                pool[h.url] = Candidate(
                    h,
                    [ps.keyword] if ps.starred else [],
                    [ps.lead_type],
                    [ps.query],
                    official_route(h.url),
                    [] if ps.starred else [ps.keyword],
                )
            else:
                c.lead_types = list(dict.fromkeys([*c.lead_types, ps.lead_type]))
                c.queries.append(ps.query)
                found = c.keywords if ps.starred else c.optional
                if ps.keyword not in found:
                    found.append(ps.keyword)
    web["unique"] = len(pool)

    official = [c for c in pool.values() if c.route]
    to_sort = [c for c in pool.values() if not c.route]
    if to_sort:
        progress("searching", None, label=f"Sorting {len(to_sort)} web results")
    labelled, llm_errors = await classify(to_sort, [*keywords, *extra])
    for err in llm_errors:
        web["errors"].append(err)
        report.failures.append({"url": "Web search", "type": "web-search", "error": err})

    specs: list[SourceSpec] = []
    found_by: dict[str, list[str]] = {}
    for c, label in labelled:
        web["kept"][label.type] += 1
        specs.append(_spec(c, label.type, label.organisation, label.evidence))
        found_by[c.hit.url] = c.keywords
    for c in official:
        web["official_links"] += 1
        specs.append(_spec(c, "tender", None, None, source_type=c.route))
        found_by[c.hit.url] = c.keywords
    return specs, found_by


def _spec(c: Candidate, lead_type: str, organisation: str | None, evidence: str | None,
          source_type: str | None = None) -> SourceSpec:  # fmt: skip
    return SourceSpec(
        url=c.hit.url,
        type=source_type or SOURCE_TYPE.get(lead_type, PAGE_TYPE),
        campaign="uk_renewal" if source_type else CAMPAIGN.get(lead_type, "market_insights"),
        country="UK" if source_type else None,
        label=f"Web · {c.hit.title[:80] or c.hit.domain}",
        search_keyword=next(iter([*c.keywords, *c.optional]), None),
        hint={
            "web": True,
            "lead_type": lead_type,
            "keywords": [*c.keywords, *c.optional],
            "title": c.hit.title,
            "text": c.hit.text,
            "organisation": organisation,
            "evidence": evidence,
            "queries": c.queries[:3],
            "domain": c.hit.domain,
            **({"found_optional": list(c.optional)} if c.optional else {}),
        },
    )


# --------------------------------------------------------------------------- read a kept page

_US_DATE = re.compile(
    r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})\b",
    re.I,
)


def dates_on_page(text: str) -> set[date]:
    """Every date written on the page (UK/ISO forms via text_utils, plus 'January 30, 2027')."""
    found = set(find_dates(text))
    for m in _US_DATE.finditer(text):
        raw = (
            re.sub(r"(\d)(st|nd|rd|th)", r"\1", m.group(1)).replace(".", "").replace("Sept", "Sep")
        )
        raw = re.sub(r"\s+", " ", raw.replace(",", "")).strip()
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                found.add(datetime.strptime(raw, fmt).date())
                break
            except ValueError:
                continue
    return found


class _WebTender(BaseModel):
    title: str | None = None
    buyer_name: str | None = None
    reference: str | None = None
    country: str | None = None
    closing_date: str | None = None
    published_date: str | None = None
    value: str | None = None
    description: str | None = None


class _WebSignal(BaseModel):
    title: str | None = None
    organisation: str | None = None
    posted_date: str | None = None
    summary: str | None = None
    need: str | None = None
    intent: str | None = None


_TENDER_PROMPT = (
    "This page was found as a possible tender / RFP about {subject}. From the page "
    "text only, fill: title (the notice title), buyer_name (the organisation buying), reference, "
    "country, closing_date (the deadline for bids / responses), published_date, value (as written, "
    "with currency) and description (one or two sentences on what is being bought). Copy dates "
    "exactly as the page states them, converted to YYYY-MM-DD. Use null for anything the page does "
    "not state; never guess."
)
_SIGNAL_PROMPT = (
    "This page was found as a possible {what} about {subject}. From the page text only, "
    "fill: title, organisation (the organisation that is buying / asking / adopting), posted_date "
    "(when the post or article was published, YYYY-MM-DD as stated on the page), summary (one or two "
    "sentences), need (what they want or what they chose, in a short phrase) and intent, one of "
    "partner_search | implementation | migration | support | market_info. Use null for anything "
    "the page does not state; never guess."
)
_INTENTS = {"partner_search", "implementation", "migration", "support", "market_info"}


def _service_type(text: str) -> str | None:
    t = text.lower()
    if re.search(r"\bsupport\b|maintenance|managed service", t):
        return "support"
    if re.search(r"upgrade|migrat", t):
        return "upgrade_migration"
    if re.search(r"implement|deploy|supply and install", t):
        return "implementation"
    if re.search(r"consult", t):
        return "consultancy"
    return None


def _page_date(value: str | None, on_page: set[date]) -> date | None:
    d = parse_date(value) if value else None
    return d if d and d in on_page else None


def search_result_row(spec: SourceSpec) -> Signal:
    """A hit saved from the search result alone (its title and text as LangSearch gave them):
    pages that are not tenders, requests or news, and pages that could not be read."""
    hint = spec.hint or {}
    text = f"{hint.get('title') or ''}\n{hint.get('text') or ''}"
    label = hint.get("lead_type") or "other"
    return Signal(
        uid=spec.url,
        source_url=spec.url,
        source_type=PAGE_TYPE,
        campaign=spec.campaign,
        kind=RESULT_KIND.get(label, "web_page"),
        title=(hint.get("title") or spec.label or spec.url).strip(),
        organisation=hint.get("organisation"),
        summary=(hint.get("text") or "").strip()[:2000] or None,
        key_facts=["From the search result only; the page itself was not read"],
        extraction_method=RESULT_METHOD,
        raw={
            "domain": hint.get("domain"),
            "queries": hint.get("queries"),
            "sort_evidence": hint.get("evidence"),
            "keyword_evidence": {k: kwm.evidence(k, text) for k in hint.get("keywords") or []},
        },
    )


async def extract_search_result(
    spec: SourceSpec, page: Page | None, ctx: ExtractContext
) -> list[Tender | Signal]:
    return [search_result_row(spec)]


async def extract_web_lead(
    spec: SourceSpec, page: Page | None, ctx: ExtractContext
) -> list[Tender | Signal]:
    from app.dynamic365.extractors.market import (
        _blocked_reason,
    )  # shared "could the page be read" check

    blocked = _blocked_reason(page)
    if blocked:
        raise ExtractionError(f"could not read the page: {blocked}")
    text = page.markdown
    hint = spec.hint or {}
    searched = hint.get("keywords") or ([spec.search_keyword] if spec.search_keyword else [])
    subject = _subject(searched)
    evidence = {k: kwm.evidence(k, text) for k in kwm.matched_keywords(searched, text)}
    lead_type = hint.get("lead_type") or "tender"
    on_page = dates_on_page(text)
    today = date.today()
    common_raw = {
        "domain": hint.get("domain"),
        "queries": hint.get("queries"),
        "sort_evidence": hint.get("evidence"),
        "keyword_evidence": evidence,
    }

    if lead_type == "tender":
        ext = await llm.extract(_WebTender, _TENDER_PROMPT.format(subject=subject), text[:EXTRACT_TEXT_CHARS], spec.url)
        if ext is None:
            raise ExtractionError("the LLM could not read the tender page")
        closing = _page_date(ext.closing_date, on_page)
        amount, currency = parse_money(ext.value or "") if ext.value else (None, None)
        return [
            Tender(
                uid=spec.url,
                source_url=spec.url,
                source_type=spec.type,
                campaign=spec.campaign,
                country=(ext.country or "—").strip(),
                title=(ext.title or spec.label or spec.url).strip(),
                reference=ext.reference,
                notice_type="Web tender",
                status=None if closing is None else "open" if closing >= today else "closed",
                description=ext.description,
                buyer_name=ext.buyer_name or hint.get("organisation"),
                service_type=_service_type(f"{ext.title or ''} {ext.description or ''}"),
                d365_products=detect_d365_products(text),
                value_amount=amount,
                value_currency=currency,
                published_date=_page_date(ext.published_date, on_page),
                tender_deadline=closing,
                extraction_method="web+llm",
                raw=common_raw,
            )
        ]

    what = (
        "request for a supplier, partner or consultant"
        if lead_type == "buyer_request"
        else "news item"
    )
    ext = await llm.extract(
        _WebSignal, _SIGNAL_PROMPT.format(what=what, subject=subject), text[:EXTRACT_TEXT_CHARS], spec.url
    )
    if ext is None:
        raise ExtractionError("the LLM could not read the page")
    posted = _page_date(ext.posted_date, on_page)
    intent = (ext.intent or "").strip().lower()
    facts = [
        f
        for f in (
            f"Need: {ext.need}" if ext.need else None,
            *(f"Mentions {k}: “{e}”" for k, e in evidence.items() if e),
        )
        if f
    ]
    return [
        Signal(
            uid=spec.url,
            source_url=spec.url,
            source_type=spec.type,
            campaign=spec.campaign,
            kind="buyer_request" if lead_type == "buyer_request" else "news",
            title=(ext.title or spec.label or spec.url).strip(),
            organisation=ext.organisation or hint.get("organisation"),
            posted_date=posted,
            summary=ext.summary,
            intent=intent if intent in _INTENTS else None,
            d365_products=detect_d365_products(text),
            key_facts=facts,
            extraction_method="web+llm",
            raw=common_raw,
        )
    ]
