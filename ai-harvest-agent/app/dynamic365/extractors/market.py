"""UAE campaign sources: tender listings, news articles, competitor sites."""
import re
from datetime import date
from typing import Any

from pydantic import BaseModel, Field

from app.dynamic365 import llm
from app.dynamic365.crawler import Page
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import Signal, Tender
from app.dynamic365.text_utils import EMAIL, detect_d365_products, find_dates, mentions_d365, parse_date, parse_money

# Bot-protection interstitials (Cloudflare; Anubis proof-of-work, served from /.within.website/).
# These are reported as blocked, never bypassed, and never saved as a lead.
_CHALLENGE = re.compile(
    r"Performing security verification|cf-challenge|Just a moment\.\.\.|Attention Required"
    r"|Making sure you(?:'|’)re not a bot|/\.within\.website/",
    re.I,
)


def short_error(err: str | None, status: int | None = None) -> str:
    """Crawl4AI errors include multi-line tracebacks; keep the meaningful part."""
    if not err:
        return f"HTTP {status}" if status else "unknown error"
    if "Timeout" in err and "exceeded" in err:
        return "page load timed out"
    for line in err.splitlines():
        line = line.strip()
        if line and not line.startswith(("Unexpected error in", "Code context")):
            return line.removeprefix("Error: ")[:200]
    return err.splitlines()[0][:200]


def _blocked_reason(page: Page | None) -> str | None:
    if page is None:
        return "page was not crawled"
    if not page.ok:
        return short_error(page.error, page.status_code)
    if _CHALLENGE.search(page.markdown[:3000]):
        return "bot-protection challenge page returned"
    if len(page.markdown) < 300:
        return "page content too short"
    return None


def _strip_md(text: str) -> str:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# Tender listings (tendersontime.com UAE ERP tenders)
# ---------------------------------------------------------------------------

class ListedTender(BaseModel):
    title: str
    buyer_name: str | None = None
    reference: str | None = None
    deadline: str | None = Field(None, description="Bid submission deadline, ISO date")
    published: str | None = Field(None, description="ISO date")
    description: str | None = None
    detail_url: str | None = None
    value: str | None = Field(None, description="Value with currency as written, e.g. AED 2,000,000")


class TenderListing(BaseModel):
    tenders: list[ListedTender]


_REF = re.compile(r"(?:TOT\s*Ref(?:erence)?|Ref(?:erence)?\s*(?:No\.?)?|Tender\s*(?:No\.?|Number|ID))\s*[:#.]?\s*([A-Z0-9][A-Z0-9/\-_.]{3,})", re.I)
_BUYER = re.compile(r"(?:Purchaser|Authority|Organi[sz]ation|Buyer|Issued by|Client)\s*(?:Name)?\s*[:\-]\s*([^\n|]{3,120})", re.I)
_DEADLINE = re.compile(r"(?:Deadline|Closing(?: Date)?|Due Date|Submission(?: Date)?|Last Date)\s*[:\-]?\s*([^\n|]{6,40})", re.I)


def parse_listing(markdown: str, base_url: str) -> list[dict[str, Any]]:
    """Heuristic parse of a public tender listing: each heading or bold/linked title that is
    followed by tender metadata (date / reference / 'tender') becomes one row."""
    lines = markdown.splitlines()
    starts = [
        i for i, ln in enumerate(lines)
        if re.match(r"^#{2,4}\s+\S", ln) or re.match(r"^\s*\*\*[^*]{15,}\*\*\s*$", ln)
    ]
    rows = []
    for n, i in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else min(len(lines), i + 40)
        block = "\n".join(lines[i:end])
        if not (re.search(r"tender|rfp|rfq|bid|procure", block, re.I) and (find_dates(block) or _REF.search(block))):
            continue
        title = _strip_md(re.sub(r"^#+\s*|\*\*", "", lines[i]))
        link = re.search(r"\]\((https?://[^)\s]+)\)", lines[i])
        dl = _DEADLINE.search(block)
        deadline = parse_date(dl.group(1)) if dl else None
        if not deadline:
            dates = find_dates(block)
            deadline = max(dates) if dates else None
        ref = _REF.search(block)
        buyer = _BUYER.search(block)
        amount, currency = parse_money(block)
        rows.append({
            "title": title,
            "detail_url": link.group(1) if link else None,
            "reference": ref.group(1) if ref else None,
            "buyer_name": _strip_md(buyer.group(1)) if buyer else None,
            "deadline": deadline,
            "description": _strip_md(block)[:800],
            "value_amount": amount,
            "value_currency": currency,
        })
    return rows


def _tender_from(spec: SourceSpec, n: int, row: dict[str, Any], method: str) -> Tender:
    text = f"{row.get('title', '')} {row.get('description') or ''}"
    products = detect_d365_products(text)
    uid = row.get("detail_url") or f"{spec.url}#{n}"
    return Tender(
        uid=uid,
        source_url=row.get("detail_url") or spec.url,
        source_type=spec.type,
        campaign=spec.campaign,
        country=spec.country or "AE",
        title=row["title"],
        reference=row.get("reference"),
        status="tender",
        description=row.get("description"),
        buyer_name=row.get("buyer_name"),
        service_type="implementation" if re.search(r"implement|supply|deploy", text, re.I) else None,
        d365_products=products,
        value_amount=row.get("value_amount"),
        value_currency=row.get("value_currency"),
        published_date=parse_date(row.get("published")) if isinstance(row.get("published"), str) else row.get("published"),
        tender_deadline=row.get("deadline") if not isinstance(row.get("deadline"), str) else parse_date(row["deadline"]),
        extraction_method=method,
        raw={"listing_url": spec.url, "mentions_d365": mentions_d365(text), **{k: (str(v) if v is not None else None) for k, v in row.items()}},
    )


async def extract_tender_listing(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Tender]:
    blocked = _blocked_reason(page)
    if blocked:
        manual = spec.manual.get("tenders") or []
        if manual:
            return [_tender_from(spec, n, {**t, "title": t["title"]}, "manual") for n, t in enumerate(manual)]
        raise ExtractionError(
            f"{spec.url} could not be read ({blocked}). The site is behind bot protection, which this tool does "
            "not bypass. Add the visible tender details under `manual.tenders` in sources.yaml to include them."
        )

    ext = await llm.extract(
        TenderListing,
        "This is a public listing of UAE ERP tenders. Extract every tender visible on the page. "
        "Do not invent details hidden behind a login or paywall.",
        page.markdown,
        spec.url,
    )
    if ext is not None:
        rows = []
        for t in ext.tenders:
            amount, currency = parse_money(t.value or "")
            rows.append({**t.model_dump(), "value_amount": amount, "value_currency": currency})
        method = "llm"
    else:
        rows = parse_listing(page.markdown, spec.url)
        method = "rules"
    if not rows:
        raise ExtractionError("No tenders recognised on the listing page")
    return [_tender_from(spec, n, r, method) for n, r in enumerate(rows)]


# ---------------------------------------------------------------------------
# News articles (UAE e-invoicing mandate)
# ---------------------------------------------------------------------------

class Deadline(BaseModel):
    label: str = Field(description="What must happen by this date, e.g. 'Large businesses appoint an ASP'")
    date: str = Field(description="ISO date exactly as stated in the article (day, month and year)")


class NewsExtraction(BaseModel):
    title: str
    published: str | None = Field(None, description="ISO publication date")
    organisation: str | None = Field(None, description="Main vendor/company the story is about")
    summary: str
    d365_products: list[str] = Field(default_factory=list)
    key_facts: list[str] = Field(default_factory=list)
    deadlines: list[Deadline] = Field(
        default_factory=list,
        description="Regulatory deadlines with a full day-month-year date stated in the article. "
        "Skip dates that give only a month or year.",
    )


_FULL_DATE = re.compile(
    r"\b\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{4}\b", re.I
)
_SUBJECT = re.compile(r"^(.*?)\s+(?:must|need to|needs to|should|will|are required to|is required to)\s", re.I)


def _dated_clauses(fact: str) -> list[tuple[str, date]]:
    """Split a sentence with several full dates into one label per date.
    'X must appoint an ASP by 30 Oct 2026 and go live on 1 Jan 2027' ->
    ('X must appoint an ASP by 30 Oct 2026', d1), ('X: go live on 1 Jan 2027', d2)."""
    out, prev_end = [], 0
    subject = _SUBJECT.match(fact)
    for m in _FULL_DATE.finditer(fact):
        d = parse_date(m.group(0).replace("Sept", "Sep"))
        if not d:
            continue
        segment = fact[prev_end:m.end()].strip(" ,;")
        segment = re.sub(r"^(?:and|then|with)\s+", "", segment, flags=re.I)
        if prev_end and subject:
            segment = f"{subject.group(1)}: {segment}"
        out.append((segment, d))
        prev_end = m.end()
    return out


_ORG_LEAD = re.compile(r"^([A-Z][\w&.\-]*(?:\s+[A-Z][\w&.\-]*){0,4})\s+(?:is|has|said|says|announced|launche[sd]|offers|today)\b")


def parse_article(markdown: str) -> dict[str, Any]:
    h1 = re.search(r"^#\s+(.+?)\s*$", markdown, re.M)
    if not h1:
        return {}
    title = h1.group(1).strip()
    rest = markdown[h1.end():]
    end = re.search(r"^(Disclaimer:|Sign up for:|## Share this)", rest, re.M)
    body = rest[: end.start()] if end else rest[:8000]
    lines = [ln.strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("![")]

    published = None
    for ln in lines[:4]:
        published = parse_date(ln.replace(".", ""))
        if published:
            break

    paragraphs = [ln for ln in lines if not re.match(r"^By\s", ln) and not parse_date(ln.replace(".", "")) and not ln.startswith("**")]
    lead = _strip_md(paragraphs[0]) if paragraphs else ""
    org = _ORG_LEAD.match(lead)

    facts: list[str] = []
    for ln in lines:
        m = re.match(r"^\*\*([^*]+?):?\*\*:?\s*(.*)$", ln)
        if not m:
            continue
        parts = [p.strip(" .") for p in re.split(r"(?:^|\s)-\s+", m.group(2)) if p.strip(" .")]
        facts.extend(_strip_md(p) for p in parts)

    deadlines, seen = [], set()
    for fact in facts:
        for label, d in _dated_clauses(fact):
            if d in seen:
                continue
            seen.add(d)
            deadlines.append({"label": label[:200], "date": d.isoformat()})
    deadlines.sort(key=lambda x: x["date"])

    return {
        "title": title,
        "published": published,
        "organisation": org.group(1) if org else None,
        "summary": lead[:600] or None,
        "key_facts": facts[:20],
        "deadlines": deadlines,
        "d365_products": detect_d365_products(f"{title}\n{body}"),
        "_body": body,
    }


async def extract_news(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Signal]:
    blocked = _blocked_reason(page)
    if blocked:
        raise ExtractionError(f"News page could not be read: {blocked}")

    parsed = parse_article(page.markdown)
    if not parsed:
        raise ExtractionError("No article headline found")
    body = parsed.pop("_body")
    method = "rules"

    ext = await llm.extract(
        NewsExtraction,
        "This news article is about the UAE e-invoicing mandate and Dynamics 365. Extract the mandate's phases "
        "and deadlines as stated, and facts a Dynamics 365 partner could use in outreach.",
        f"# {parsed['title']}\n{body}",
        spec.url,
    )
    if ext is not None:
        method = "llm"
        llm_deadlines = [
            {"label": d.label, "date": parse_date(d.date).isoformat()} for d in ext.deadlines if parse_date(d.date)
        ]
        parsed.update(
            title=ext.title or parsed["title"],
            published=parse_date(ext.published) or parsed["published"],
            organisation=ext.organisation or parsed["organisation"],
            summary=ext.summary,
            key_facts=ext.key_facts or parsed["key_facts"],
            deadlines=sorted(llm_deadlines, key=lambda x: x["date"]) or parsed["deadlines"],
            d365_products=ext.d365_products or parsed["d365_products"],
        )

    return [
        Signal(
            uid=spec.url,
            source_url=spec.url,
            source_type=spec.type,
            campaign=spec.campaign,
            kind="news",
            country=spec.country,
            title=parsed["title"],
            organisation=parsed["organisation"],
            posted_date=parsed["published"],
            summary=parsed["summary"],
            intent="e_invoicing" if re.search(r"e-?invoic", f"{parsed['title']} {body}", re.I) else "market_info",
            d365_products=parsed["d365_products"],
            key_facts=parsed["key_facts"],
            deadlines=parsed["deadlines"],
            extraction_method=method,
            raw={"article_text": _strip_md(body)[:6000]},
        )
    ]


# ---------------------------------------------------------------------------
# Competitor sites
# ---------------------------------------------------------------------------

class CompetitorExtraction(BaseModel):
    organisation: str
    summary: str = Field(description="What they sell that overlaps with a Dynamics 365 partner's offer")
    regions: list[str] = Field(default_factory=list)
    d365_products: list[str] = Field(default_factory=list)
    e_invoicing_offers: list[str] = Field(default_factory=list, description="Named e-invoicing products/services")
    key_facts: list[str] = Field(default_factory=list)


_OFFER = re.compile(r"e-?invoic|peppol|zatca|\bFTA\b|\bASP\b|tax", re.I)


def parse_competitor(markdown: str) -> dict[str, Any]:
    offers: list[str] = []
    no_images = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    for m in re.finditer(r"\[([^\]]{4,200})\]\(([^)\s]+)", no_images):
        text = _strip_md(m.group(1))
        if not _OFFER.search(text):
            continue
        text = re.sub(r"^(?:\d{2}-\d{2}-\d{4}\s+)", "", text).strip()
        text = re.sub(r"^(?:(?:CASE STUDY|BLOG|TRENDING READ · \d+ MIN|PRODUCT TOUR)\s+)+", "", text).strip()
        if not text:
            continue
        # near-duplicates: same text, one contained in another, or a "..."-truncated copy -> keep the longer
        key = text.rstrip(".… ").lower()
        dup = next((i for i, o in enumerate(offers) if key in o.lower() or o.rstrip(".… ").lower() in key), None)
        if dup is None:
            offers.append(text)
        elif len(text) > len(offers[dup]) and not text.endswith("..."):
            offers[dup] = text
    certs = re.findall(r"!\[([^\]]*(?:certif|partner)[^\]]*)\]", markdown, re.I)
    regions_line = re.search(r"Microsoft Solutions Partner\s*\|([^\n]+)", markdown)
    regions = [r.strip() for r in regions_line.group(1).split("|") if r.strip() and "Dynamics" not in r] if regions_line else []
    emails = sorted(set(EMAIL.findall(markdown)))
    tagline = re.search(r"^##\s+(We deliver[^\n]+|[^\n]*(?:partner|Dynamics 365)[^\n]*)$", markdown, re.M)
    return {
        "offers": offers[:15],
        "certifications": sorted(set(certs)),
        "regions": regions,
        "emails": emails,
        "tagline": _strip_md(tagline.group(1)) if tagline else None,
        "d365_products": detect_d365_products(markdown),
    }


async def extract_competitor(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Signal]:
    manual = spec.manual or {}
    blocked = _blocked_reason(page)
    if blocked:
        if not manual:
            raise ExtractionError(
                f"Competitor site could not be read ({blocked}); not bypassed. Add facts under `manual` in sources.yaml."
            )
        return [
            Signal(
                uid=spec.url, source_url=spec.url, source_type=spec.type, campaign=spec.campaign, kind="competitor",
                country=spec.country, title=spec.label or manual.get("organisation") or spec.url,
                organisation=manual.get("organisation"), summary=manual.get("summary"),
                intent=manual.get("intent", "market_info"), d365_products=manual.get("d365_products", []),
                key_facts=manual.get("key_facts", []) + [f"Not crawled automatically: {blocked}"],
                extraction_method="manual", raw={"manual": manual},
            )
        ]

    parsed = parse_competitor(page.markdown)
    organisation = manual.get("organisation") or page.metadata.get("title")
    summary = manual.get("summary") or parsed["tagline"] or page.metadata.get("description")
    facts = [f"E-invoicing / tax offer: {o}" for o in parsed["offers"]]
    if parsed["regions"]:
        facts.append(f"Regions: {', '.join(parsed['regions'])}")
    if parsed["certifications"]:
        facts.append(f"Certifications shown: {', '.join(parsed['certifications'])}")
    products = parsed["d365_products"] or manual.get("d365_products", [])
    method = "rules"

    ext = await llm.extract(
        CompetitorExtraction,
        "This is a competitor's website (a Microsoft Dynamics 365 partner). Summarise what they offer, "
        "focusing on UAE e-invoicing, regions served and Dynamics products.",
        page.markdown,
        spec.url,
    )
    if ext is not None:
        method = "llm"
        organisation = ext.organisation or organisation
        summary = ext.summary or summary
        products = ext.d365_products or products
        facts = (
            [f"E-invoicing offer: {o}" for o in ext.e_invoicing_offers]
            + ([f"Regions: {', '.join(ext.regions)}"] if ext.regions else [])
            + ext.key_facts
        )

    intent = "e_invoicing" if parsed["offers"] or manual.get("intent") == "e_invoicing" else "market_info"
    return [
        Signal(
            uid=spec.url, source_url=spec.url, source_type=spec.type, campaign=spec.campaign, kind="competitor",
            country=spec.country, title=spec.label or organisation or spec.url, organisation=organisation,
            summary=summary, intent=intent, d365_products=products, key_facts=facts,
            extraction_method=method,
            raw={"page_title": page.metadata.get("title"), "contact_emails": parsed["emails"], "offers": parsed["offers"]},
        )
    ]
