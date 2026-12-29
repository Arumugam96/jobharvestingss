"""Web search channel ("web-search"): open-web LangSearch searches turned into checked leads.

1. Plan   every starred keyword x phrasing (sources.yaml `web_search`) x location picked in the
          UI, in priority order (first phrasing of each lead type first), then the same for
          each unstarred keyword paired with a starred one ('Dynamics 365 Business Central'),
          cut at `max_searches_per_run` for the WHOLE run (paired searches are cut first).
2. Search LangSearch with `summary: true`, so each hit arrives with page text.
3. Filter (no LLM, no page fetch): never-lead domains, learned seller domains, hits that do not
          mention any starred keyword (keywords.py), pages whose text is plainly a seller's
          ("our services", "book a demo" ... and no tender wording).
4. Sort   the rest with the LLM in small batches: tender / buyer_request / buying_news / vendor /
          info / job / other, each with an `evidence` phrase that must be an exact quote from the
          text it was given. A missing or invented quote rejects the hit. If the LLM is off or
          fails, nothing is kept and the run says so.
5. Learn  domains sorted as seller twice (and never a lead) are skipped in later runs; domains
          that produced a saved lead are remembered as lead sources (d365_web_domains).
6. Read   each kept page (`extract_web_lead`): the LLM fills the lead's fields from the page
          text only; every date must also be found in the page text. Tenders need a closing date
          that is still ahead; buyer requests and news need a date within web_lead_max_age_days.
          Anything that fails a check is dropped with its reason (LeadDropped), never padded.

Links to Find a Tender / Contracts Finder notices skip steps 4 and 6: they go to the official
API extractors (uk_tender.py), which are exact.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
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
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, LeadDropped, SourceSpec
from app.dynamic365.langsearch import Hit, LangSearch, LangSearchError
from app.dynamic365.models import Signal, Tender, WebDomain
from app.dynamic365.text_utils import detect_d365_products, find_dates, parse_date, parse_money

log = logging.getLogger(__name__)

LEAD_TYPES = ("tender", "buyer_request", "buying_news")
LABELS = (*LEAD_TYPES, "vendor", "info", "job", "other")
# lead type -> (source type the extractor registry knows, campaign)
SOURCE_TYPE = {"tender": "web_tender", "buyer_request": "web_request", "buying_news": "web_news"}
CAMPAIGN = {"tender": "tenders", "buyer_request": "intent", "buying_news": "market_insights"}
SELLER_AFTER = 2  # vendor verdicts (with no lead ever) before a domain is skipped as a seller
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
    skip_domains: list[str] = field(default_factory=list)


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
        skip_domains=[str(d).lower() for d in data.get("skip_domains") or []],
    )


@dataclass(frozen=True)
class PlannedSearch:
    keyword: str  # the starred keyword as the user typed it
    lead_type: str
    query: str
    location: str | None = None
    optional: str | None = None  # the unstarred keyword of a paired search


def _clean_locations(locations: list[str] | None) -> list[str]:
    out: list[str] = []
    for loc in locations or []:
        loc = re.sub(r"\s+", " ", str(loc)).strip()
        if loc and loc.lower() not in {x.lower() for x in out}:
            out.append(loc)
    return out


def plan_searches(
    keywords: list[str], locations: list[str] | None, cfg: WebConfig, pairs: list[kwm.Pair] | None = None
) -> tuple[list[PlannedSearch], int]:
    """(searches to run, how many were possible before the cap). Every starred keyword's
    searches come first, then the unstarred `pairs` ('Dynamics 365 Business Central'), so the
    cap cuts paired searches before any starred one. Within each group the order is phrasing
    rank (each lead type's 1st phrasing, then each one's 2nd ...), then location, then lead
    type, then keyword: a cap cuts the least important searches, every location gets all
    three lead types before the next location, and every keyword gets the same phrasings."""
    depth = max((len(v) for v in cfg.phrasings.values()), default=0)
    locs: list[str | None] = list(_clean_locations(locations)) or [None]
    plan: list[PlannedSearch] = []
    seen: set[str] = set()
    # (starred keyword, unstarred keyword or None, the {kw} text)
    groups = [
        [(kw, None, kwm.canonical(kw)) for kw in keywords],
        [(p.starred, p.optional, p.query) for p in pairs or []],
    ]
    for terms in groups:
        for i in range(depth):
            rank = [(t, cfg.phrasings[t][i]) for t in LEAD_TYPES if i < len(cfg.phrasings.get(t, []))]
            for loc in locs:
                for lead_type, phrasing in rank:
                    for kw, optional, text in terms:
                        q = re.sub(r"\s+", " ", phrasing.format(kw=text, loc=loc or "")).strip()
                        if q.lower() in seen:  # 'dynamic 365' and 'D365' starred together search once
                            continue
                        seen.add(q.lower())
                        plan.append(PlannedSearch(kw, lead_type, q, loc, optional))
    return plan[: max(cfg.max_searches, 0)], len(plan)


# --------------------------------------------------------------------------- rules (no LLM)

_TENDER_RX = re.compile(
    r"invitation (?:to tender|for bids?)|request for (?:proposals?|quotations?|tenders?|information)|"
    r"\b(?:RFP|RFQ|RFI|ITT|IFB|EOI)\b|expressions? of interest|tender (?:notice|reference|documents?|no\.?)|"
    r"contract notice|procurement notice|closing date|submission deadline|bids? (?:due|deadline)",
    re.I,
)
_VENDOR_RX = re.compile(
    r"\bour (?:services|team|experts|consultants|clients|customers|solutions)\b|certified (?:microsoft )?partner|"
    r"\b(?:gold|solutions) partner\b|book a (?:demo|call|consultation)|request a demo|"
    r"free (?:consultation|assessment|demo|trial)|contact us (?:today|now)|get a (?:free )?quote|"
    r"\bwe (?:help|offer|provide|deliver|specialise|specialize)\b",
    re.I,
)


def rule_signals(text: str) -> tuple[int, int]:
    """(tender wording hits, seller wording hits) in a hit's title + text."""
    return len(_TENDER_RX.findall(text)), len(_VENDOR_RX.findall(text))


def _domain_in(domain: str, domains: set[str] | list[str]) -> bool:
    return any(domain == d or domain.endswith("." + d) for d in domains)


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
    "You sort web search results for a Microsoft Dynamics 365 partner that is looking for SALES LEADS: "
    "organisations that want to BUY Dynamics 365 work. For each numbered result choose one type:\n"
    "- tender: a procurement notice, RFP, RFQ, invitation to tender/bid or expression of interest "
    "published by (or for) the buying organisation.\n"
    "- buyer_request: a post or page where an organisation or person asks for a Dynamics 365 "
    "partner, consultant, implementation, migration or support.\n"
    "- buying_news: news that a named organisation has chosen, is implementing, or is moving to "
    "Dynamics 365.\n"
    "- vendor: a page by a company that SELLS Dynamics services or products (partner, consultancy, "
    "reseller, ISV), including its service pages, blogs and marketing case studies.\n"
    "- info: guides, explainers, comparisons, documentation, directories or lists of partners.\n"
    "- job: a job advert.\n"
    "- other: anything else.\n"
    "For each result also give `evidence`: copy, word for word, a short phrase (3-15 words) from "
    "that result's own text that shows its type; and `organisation`: the buying organisation's "
    "name if the text states it, else null. Return one item per result."
)


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def quote_found(quote: str | None, text: str) -> bool:
    """Whether `quote` is really in `text` (case and spacing ignored; >= 3 words)."""
    q = _norm(quote).strip(" .\"'“”")
    return len(q.split()) >= 3 and q in _norm(text)


@dataclass
class Candidate:
    hit: Hit
    keywords: list[str]  # starred keywords the hit's title/text mentions
    lead_types: list[str]  # lead types of the phrasings that found it
    queries: list[str]
    route: str | None = None  # official extractor type, when the link is an official notice
    optional: list[str] = field(default_factory=list)  # unstarred keywords whose paired search found it

    @property
    def text(self) -> str:
        return f"{self.hit.title}\n{self.hit.text}"


async def classify(
    cands: list[Candidate],
) -> tuple[list[tuple[Candidate, _Label]], Counter, list[str]]:
    """LLM verdict per candidate. Returns (verified labels, drop counts, errors)."""
    kept: list[tuple[Candidate, _Label]] = []
    drops: Counter = Counter()
    errors: list[str] = []
    for start in range(0, len(cands), CLASSIFY_BATCH):
        batch = cands[start : start + CLASSIFY_BATCH]
        shown = [f"{c.hit.title}\n{c.hit.text[:CLASSIFY_TEXT_CHARS]}" for c in batch]
        listing = "\n\n".join(
            f"[{i}] ({c.hit.domain}) {s}" for i, (c, s) in enumerate(zip(batch, shown, strict=True))
        )
        res = await llm.extract(_Labels, _CLASSIFY, listing, "web search results")
        if res is None:
            drops["classification failed"] += len(batch)
            errors.append(
                f"the LLM could not sort {len(batch)} web results (disabled, down or invalid reply)"
            )
            continue
        by_index = {it.index: it for it in res.items if 0 <= it.index < len(batch)}
        for i, c in enumerate(batch):
            it = by_index.get(i)
            if it is None:
                drops["not sorted by the LLM"] += 1
                continue
            it.type = (it.type or "").strip().lower()
            if it.type not in LABELS:
                drops["not sorted by the LLM"] += 1
            elif not quote_found(it.evidence, shown[i]):
                drops["LLM evidence not in the text"] += 1
            elif it.type in LEAD_TYPES:
                kept.append((c, it))
            else:
                drops[it.type] += 1
                if it.type == "vendor":
                    kept.append((c, it))  # returned so the caller can learn the seller domain
    return kept, drops, errors


# --------------------------------------------------------------------------- domain memory


async def seller_domains() -> set[str]:
    async with session_scope() as s:
        rows = (await s.exec(select(WebDomain).where(WebDomain.status == "seller"))).all()
    return {r.domain for r in rows}


async def learn_domains(vendor: dict[str, str], leads: dict[str, str]) -> list[str]:
    """Record vendor verdicts and saved leads per domain; returns domains newly marked seller."""
    if not vendor and not leads:
        return []
    newly: list[str] = []
    now = datetime.now(timezone.utc)
    async with session_scope() as s:
        for domain in {*vendor, *leads}:
            row = (await s.exec(select(WebDomain).where(WebDomain.domain == domain))).first()
            if row is None:
                row = WebDomain(domain=domain, example_url=vendor.get(domain) or leads.get(domain))
            before = row.status
            row.vendor_hits += 1 if domain in vendor else 0
            row.lead_hits += 1 if domain in leads else 0
            if row.lead_hits:
                row.status = "lead_source"
                row.example_url = leads.get(domain) or row.example_url
            elif row.vendor_hits >= SELLER_AFTER:
                row.status = "seller"
            row.updated_at = now
            if row.status == "seller" and before != "seller":
                newly.append(domain)
            s.add(row)
        await s.commit()
    return newly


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
    """Steps 1-5. Returns the pages to read and, per URL, the starred keywords it mentions.
    Fills `report.web` and appends one `report.searches` entry per LangSearch call.
    `locations=None` uses the configured default (UAE); `[]` searches without a location.
    `optional` (unstarred keywords) adds paired searches after the starred ones, inside the
    same cap; a page they found carries them in `hint["found_optional"]`."""
    from app.dynamic365.search import load_pair_config

    cfg = load_config()
    if locations is None:
        locations = cfg.default_locations
    pairs = kwm.pairs(keywords, optional or [], load_pair_config().max_pair_searches) if optional else []
    plan, possible = plan_searches(keywords, locations, cfg, pairs)
    web: dict[str, Any] = {
        "planned": possible,
        "run": 0,
        "cap": cfg.max_searches,
        "skipped_by_cap": max(possible - len(plan), 0),
        "locations": _clean_locations(locations),
        "hits": 0,
        "unique": 0,
        "sent_to_llm": 0,
        "dropped": {},
        "kept": {t: 0 for t in LEAD_TYPES},
        "official_links": 0,
        "new_seller_domains": [],
        "errors": [],
    }
    report.web = web
    drops: Counter = Counter()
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
        if ps.optional:
            entry["optional"] = ps.optional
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
                    kwm.matched_keywords(keywords, f"{h.title}\n{h.text}"),
                    [ps.lead_type],
                    [ps.query],
                    official_route(h.url),
                    [ps.optional] if ps.optional else [],
                )
            else:
                c.lead_types = list(dict.fromkeys([*c.lead_types, ps.lead_type]))
                c.queries.append(ps.query)
                if ps.optional and ps.optional not in c.optional:
                    c.optional.append(ps.optional)
    web["unique"] = len(pool)

    sellers = await seller_domains()
    vendor_seen: dict[str, str] = {}
    to_sort: list[Candidate] = []
    official: list[Candidate] = []
    for c in pool.values():
        dom = c.hit.domain
        if _domain_in(dom, cfg.skip_domains):
            drops["never-lead site"] += 1
        elif _domain_in(dom, sellers):
            drops["learned seller site"] += 1
        elif not c.keywords:
            drops["does not mention the keyword"] += 1
        elif c.route:
            official.append(c)
        else:
            tender_w, vendor_w = rule_signals(c.text)
            if vendor_w >= 2 and not tender_w:
                drops["seller wording"] += 1
                vendor_seen.setdefault(dom, c.hit.url)
            else:
                to_sort.append(c)

    web["sent_to_llm"] = len(to_sort)
    if to_sort:
        progress("searching", None, label=f"Sorting {len(to_sort)} web results (buyer or seller)")
    labelled, llm_drops, llm_errors = await classify(to_sort) if to_sort else ([], Counter(), [])
    drops.update(llm_drops)
    for err in llm_errors:
        web["errors"].append(err)
        report.failures.append({"url": "Web search", "type": "web-search", "error": err})

    specs: list[SourceSpec] = []
    found_by: dict[str, list[str]] = {}
    for c, label in labelled:
        if label.type == "vendor":
            vendor_seen.setdefault(c.hit.domain, c.hit.url)
            continue
        web["kept"][label.type] += 1
        specs.append(_spec(c, label.type, label.organisation, label.evidence))
        found_by[c.hit.url] = c.keywords
    for c in official:
        web["official_links"] += 1
        specs.append(_spec(c, "tender", None, None, source_type=c.route))
        found_by[c.hit.url] = c.keywords

    web["new_seller_domains"] = await learn_domains(vendor_seen, {})
    web["dropped"] = dict(drops)
    return specs, found_by


def _spec(c: Candidate, lead_type: str, organisation: str | None, evidence: str | None,
          source_type: str | None = None) -> SourceSpec:  # fmt: skip
    return SourceSpec(
        url=c.hit.url,
        type=source_type or SOURCE_TYPE[lead_type],
        campaign="uk_renewal" if source_type else CAMPAIGN[lead_type],
        country="UK" if source_type else None,
        label=f"Web · {c.hit.title[:80] or c.hit.domain}",
        search_keyword=c.keywords[0] if c.keywords else None,
        hint={
            "web": True,
            "lead_type": lead_type,
            "keywords": c.keywords,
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
    "This page was found as a possible tender / RFP for Microsoft Dynamics 365 work. From the page "
    "text only, fill: title (the notice title), buyer_name (the organisation buying), reference, "
    "country, closing_date (the deadline for bids / responses), published_date, value (as written, "
    "with currency) and description (one or two sentences on what is being bought). Copy dates "
    "exactly as the page states them, converted to YYYY-MM-DD. Use null for anything the page does "
    "not state; never guess."
)
_SIGNAL_PROMPT = (
    "This page was found as a possible {what} about Microsoft Dynamics 365. From the page text only, "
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
    starred = hint.get("keywords") or ([spec.search_keyword] if spec.search_keyword else [])
    mentioned = kwm.matched_keywords(starred, text)
    if not mentioned:
        raise LeadDropped(f"the page does not mention {', '.join(starred) or 'the keyword'}")
    evidence = {k: kwm.evidence(k, text) for k in mentioned}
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
        ext = await llm.extract(_WebTender, _TENDER_PROMPT, text[:EXTRACT_TEXT_CHARS], spec.url)
        if ext is None:
            raise ExtractionError("the LLM could not read the tender page")
        closing = _page_date(ext.closing_date, on_page)
        if closing is None:
            raise LeadDropped("no closing date stated on the page")
        if closing < today:
            raise LeadDropped(f"closed on {closing:%d %b %Y}")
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
                status="open",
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
        "request for a Dynamics 365 partner or consultant"
        if lead_type == "buyer_request"
        else "news item"
    )
    ext = await llm.extract(
        _WebSignal, _SIGNAL_PROMPT.format(what=what), text[:EXTRACT_TEXT_CHARS], spec.url
    )
    if ext is None:
        raise ExtractionError("the LLM could not read the page")
    posted = _page_date(ext.posted_date, on_page)
    if posted is None:
        raise LeadDropped("no publication date stated on the page")
    max_age = get_settings().web_lead_max_age_days
    if posted < today - timedelta(days=max_age):
        raise LeadDropped(f"posted {posted:%d %b %Y}, older than {max_age} days")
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
