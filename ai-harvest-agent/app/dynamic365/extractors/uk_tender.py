"""UK public tender extractors.

- Find a Tender (/Notice/<id>, /procurement/<ocid>): official OCDS API, markdown fallback.
- Contracts Finder (/Notice/<guid>): official v2 notice API, markdown fallback.
- Contracts Finder attachments: fetched inside the Crawl4AI browser (the site serves
  attachments as downloads to a browser session), then parsed with pdfplumber.
"""
import asyncio
import base64
import io
import logging
import re
from datetime import date
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel

from app.dynamic365 import keywords as kwm
from app.dynamic365 import llm
from app.dynamic365.config import get_settings
from app.dynamic365.crawler import Page, crawl_one, run_config, short_error
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import Tender
from app.dynamic365.text_utils import EMAIL, detect_d365_products, mentions_d365, parse_date, parse_money, section

log = logging.getLogger(__name__)
# pdfminer logs every PDF token at DEBUG; with the app at LOG_LEVEL=DEBUG that made one
# 15-page attachment take many minutes to parse. Also pinned in app/core/logging_config.py.
logging.getLogger("pdfminer").setLevel(logging.WARNING)

DOWNLOAD_DIR = get_settings().downloads_dir


def _endpoint(channel: str, name: str) -> str:
    """A detail-API URL from sources.yaml (searches.<channel>.endpoints.<name>). Looked up
    before the API call, so a missing URL is an error for the notice, never silently replaced
    by reading the page instead."""
    from app.dynamic365.search import MissingEndpoint, endpoint

    try:
        return endpoint(channel, name)
    except MissingEndpoint as e:
        raise ExtractionError(str(e)) from None

ServiceType = Literal["support", "implementation", "upgrade_migration", "consultancy", "partner_framework"]

# --------------------------------------------------------------------------- shared rules

_OCID_RE = re.compile(r"ocds-[a-z0-9]+-[a-z0-9]+", re.I)

# Checked against the title first, then the description; first match wins.
_SERVICE_RULES: list[tuple[str, str]] = [
    (r"framework|partner services|\bpartner\b", "partner_framework"),
    (r"upgrade|migrat", "upgrade_migration"),
    (r"support|maintenance|\bBAU\b|managed service", "support"),
    (r"implement|transformation to|roll-?out|deploy|new system", "implementation"),
    (r"consultan|developer|advis|contractor", "consultancy"),
]


def classify_service_type(title: str | None, description: str | None = None) -> str | None:
    for text in (title or "", description or ""):
        for pattern, label in _SERVICE_RULES:
            if re.search(pattern, text, re.I):
                return label
    return None


def products_for(text: str) -> list[str]:
    products = detect_d365_products(text)
    # "CRM Dynamics 365" word order is not covered by the shared patterns
    if re.search(r"\bCRM\b", text) and mentions_d365(text) and "CRM / Customer Engagement" not in products:
        products = [p for p in products if p != "Dynamics 365"] + ["CRM / Customer Engagement"]
    return products


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise ValueError(d)


def extension_months(text: str) -> int | None:
    """'extended ... for one period of up to 12 months' / 'a further 12-month extension'."""
    patterns = [
        r"extended[^.]{0,60}?up to (\d+)\s*months?",
        r"further (\d+)[- ]?months?\s+extension",
        r"(\d+)[- ]?months?\s+extension",
    ]
    for p in patterns:
        m = re.search(p, text or "", re.I)
        if m:
            return int(m.group(1))
    return None


def _amount(value: dict | None) -> tuple[float | None, str | None]:
    if not value:
        return None, None
    amount = value.get("amount") if value.get("amount") is not None else value.get("amountGross")
    return (float(amount) if amount is not None else None), value.get("currency")


def _base_tender(spec: SourceSpec, **fields: Any) -> Tender:
    fields.setdefault("title", spec.label or spec.url)
    if not fields.get("title"):
        fields["title"] = spec.label or spec.url
    return Tender(
        uid=fields.pop("uid", spec.url),
        source_url=spec.url,
        source_type=spec.type,
        campaign=spec.campaign,
        country=spec.country or "UK",
        **fields,
    )


class _Refinement(BaseModel):
    service_type: ServiceType | None = None
    d365_products: list[str] = []


async def _llm_refine(t: Tender, text: str) -> None:
    """Optional: let the LLM correct the work type and product list. No-op unless D365_LLM_ENABLED."""
    result = await llm.extract(
        _Refinement,
        "Classify this public-sector procurement. "
        "service_type: support | implementation | upgrade_migration | consultancy | partner_framework. "
        "d365_products: software products or technologies named in the text.",
        text[:20_000],
        t.source_url,
    )
    if result is None:
        return
    if result.service_type:
        t.service_type = result.service_type
    if result.d365_products:
        t.d365_products = result.d365_products
    t.extraction_method = f"{t.extraction_method}+llm"


# --------------------------------------------------------------------------- Find a Tender

def find_ocid(url: str, markdown: str = "") -> str | None:
    m = _OCID_RE.search(urlparse(url).path)
    if m:
        return m.group(0).lower()
    m = re.search(r"OCID\)?:\s*(ocds-[a-z0-9]+-[a-z0-9]+)", markdown or "", re.I)
    return m.group(1).lower() if m else None


def _notice_id(url: str) -> str | None:
    m = re.search(r"/Notice/([\w-]+)", url)
    return m.group(1) if m else None


def _all_documents(cr: dict) -> list[dict]:
    docs: list[dict] = []
    for holder in [cr.get("tender", {}), cr.get("planning", {})] + cr.get("awards", []) + cr.get("contracts", []):
        docs.extend(holder.get("documents", []) or [])
    return [d for d in docs if d.get("noticeType")]


def _buyer(cr: dict) -> dict[str, Any]:
    buyers = [p for p in cr.get("parties", []) if "buyer" in (p.get("roles") or [])]
    if not buyers and cr.get("buyer"):
        buyers = [cr["buyer"]]
    if not buyers:
        return {}
    # prefer the entry carrying a named contact
    buyers.sort(key=lambda p: not (p.get("contactPoint") or {}).get("name"))
    out: dict[str, Any] = {"buyer_name": buyers[0].get("name")}
    for p in buyers:
        cp = p.get("contactPoint") or {}
        out.setdefault("buyer_contact_name", cp.get("name") or None)
        out.setdefault("buyer_email", cp.get("email") or None)
        out.setdefault("buyer_phone", cp.get("telephone") or None)
        addr = p.get("address") or {}
        parts = [addr.get(k) for k in ("streetAddress", "locality", "postalCode", "countryName")]
        if any(parts):
            out.setdefault("buyer_address", ", ".join(x for x in parts if x))
    return {k: v for k, v in out.items() if v}


def _period(*candidates: dict | None) -> tuple[date | None, date | None, date | None]:
    for p in candidates:
        if p and (p.get("startDate") or p.get("endDate")):
            start, end = parse_date(p.get("startDate")), parse_date(p.get("endDate"))
            ext = parse_date(p.get("maxExtentDate"))
            return start, end, (ext if ext and (not end or ext > end) else None)
    return None, None, None


def map_ocds_release(cr: dict, notice_url: str, keyword: str | None = None) -> list[dict[str, Any]]:
    """Map an OCDS compiledRelease to Tender field dicts.

    Returns one dict per lot that mentions the searched `keyword` when the procurement has
    several lots and some do; otherwise a single dict for the whole notice. Each dict carries
    `_lot_id` (or None).
    """
    tender = cr.get("tender", {}) or {}
    awards, contracts = cr.get("awards", []) or [], cr.get("contracts", []) or []
    lots = tender.get("lots", []) or []
    notice_id = _notice_id(notice_url)

    docs = _all_documents(cr)
    this_doc = next((d for d in docs if notice_id and str(d.get("url", "")).endswith(notice_id)), None)
    latest_doc = max(docs, key=lambda d: d.get("datePublished", ""), default=None)
    doc = this_doc or latest_doc
    notice_type = None
    if doc:
        desc = re.sub(r"\s+on Find a Tender$", "", doc.get("description") or "")
        notice_type = f"{doc['noticeType']}: {desc}" if desc else doc["noticeType"]

    reference = tender.get("id") if tender.get("id") and tender.get("id") != cr.get("ocid") else None
    common: dict[str, Any] = {
        "ocid": cr.get("ocid"),
        "reference": reference,
        "notice_type": notice_type,
        "published_date": parse_date((doc or {}).get("datePublished") or cr.get("date")),
        "tender_deadline": parse_date((tender.get("tenderPeriod") or {}).get("endDate")),
        "extraction_method": "ocds_api",
        **_buyer(cr),
    }
    base_title = tender.get("title") or ""
    base_desc = tender.get("description") or ""

    def award_for_lot(lot_id: str | None) -> dict | None:
        if lot_id is None:
            return None
        return next((a for a in awards if lot_id in (a.get("relatedLots") or [])), None)

    def contract_for(award: dict | None) -> dict | None:
        if award is None:
            return None
        return next((c for c in contracts if c.get("awardID") == award.get("id")), None)

    def build(lot: dict | None) -> dict[str, Any]:
        if lot is not None:
            award = award_for_lot(lot.get("id"))
            contract = contract_for(award)
        else:
            contract = next(
                (c for c in contracts if notice_id and any(str(d.get("url", "")).endswith(notice_id) for d in c.get("documents", []))),
                None,
            ) or (contracts[0] if contracts else None)
            award = next((a for a in awards if contract and a.get("id") == contract.get("awardID")), None) or (
                awards[0] if awards else None
            )
            lot = lots[0] if len(lots) == 1 else None

        title = base_title
        if lot is not None and lot.get("title") and len(lots) > 1:
            title = f"{base_title} - Lot {lot.get('id')}: {lot['title']}"
        description = "\n\n".join(x for x in [base_desc, (lot or {}).get("description")] if x)

        amount, currency = None, None
        for v in [(contract or {}).get("value"), (award or {}).get("value"), (lot or {}).get("value"), tender.get("value")]:
            amount, currency = _amount(v)
            if amount is not None:
                break

        start, end, ext = _period(
            (contract or {}).get("period"), (award or {}).get("contractPeriod"),
            (lot or {}).get("contractPeriod"), tender.get("contractPeriod"),
        )
        suppliers = [s.get("name") for s in (award or {}).get("suppliers", []) if s.get("name")]
        if (contract or {}).get("status") or (award or {}).get("status"):
            # an active award outranks a lot marked cancelled/complete
            status = f"awarded ({(contract or {}).get('status') or award.get('status')})"
        else:
            status = (lot or {}).get("status") or tender.get("status")
        text = f"{title}\n{description}"
        return {
            **common,
            "_lot_id": (lot or {}).get("id") if len(lots) > 1 else None,
            "title": title,
            "description": description or None,
            "status": status,
            "incumbent_supplier": "; ".join(suppliers) or None,
            "value_amount": amount,
            "value_currency": currency,
            "contract_start": start,
            "contract_end": end,
            "extension_end": ext,
            "service_type": classify_service_type(title, description),
            "d365_products": products_for(text),
            "raw": {
                "ocid": cr.get("ocid"),
                "lot_id": (lot or {}).get("id"),
                "renewal": ((contract or {}).get("renewal") or (lot or {}).get("renewal") or {}).get("description"),
                "procurement_method": tender.get("procurementMethodDetails"),
                "notices": [d.get("url") for d in docs],
            },
        }

    if keyword and len(lots) > 1:
        relevant = [lot for lot in lots if kwm.matches(keyword, f"{lot.get('title', '')} {lot.get('description', '')}")]
        if relevant:
            return [build(lot) for lot in relevant]
    return [build(None)]


def parse_fts_markdown(md: str) -> dict[str, Any]:
    """Rule-based fallback for a Find a Tender notice page."""
    out: dict[str, Any] = {"extraction_method": "rules"}
    if m := re.search(r"^# (.+)$", md, re.M):
        out["title"] = m.group(1).strip()
        if b := re.search(r"^\s*\*\s+(.+)$", md[m.end():m.end() + 300], re.M):
            out["buyer_name"] = b.group(1).strip()
    if m := re.search(r"^(?:#+\s*\[)?((?:UK|F)\d+): ([^-\]\n]+?)\s*(?:-|\]|$)", md, re.M):
        out["notice_type"] = f"{m.group(1)}: {m.group(2).strip()}"
    if m := re.search(r"^Published (\d{1,2} \w+ \d{4})", md, re.M):
        out["published_date"] = parse_date(m.group(1))
    out["ocid"] = find_ocid("", md)
    if ref := section(md, "Reference"):
        out["reference"] = ref.splitlines()[0].strip()
    desc = section(md, "Description")
    out["description"] = desc or None

    value_txt = section(md, "Contract value") or section(md, "Estimated value") or section(md, "Total value (estimated)")
    out["value_amount"], out["value_currency"] = parse_money(value_txt)

    dates_txt = section(md, "Contract dates") or section(md, "Contract dates (estimated)")
    if m := re.search(r"(\d{1,2} \w+ \d{4}) to (\d{1,2} \w+ \d{4})", dates_txt):
        out["contract_start"], out["contract_end"] = parse_date(m.group(1)), parse_date(m.group(2))
    if m := re.search(r"Possible extension to (\d{1,2} \w+ \d{4})", dates_txt):
        out["extension_end"] = parse_date(m.group(1))
    deadline_txt = section(md, "Tender submission deadline") or section(md, "Submission deadline")
    if m := re.search(r"(\d{1,2} \w+ \d{4})", deadline_txt):
        out["tender_deadline"] = parse_date(m.group(1))

    authority = section(md, "Contracting authority Contracting authority") or section(md, "Contracting authority")
    if m := re.search(r"^### (.+)$", authority, re.M):
        out["buyer_name"] = m.group(1).strip()
    if m := EMAIL.search(authority):
        out["buyer_email"] = m.group(0)
    supplier = section(md, "Supplier Supplier")
    if m := re.search(r"^### (.+)$", supplier, re.M):
        out["incumbent_supplier"] = m.group(1).strip()

    text = f"{out.get('title', '')}\n{desc}"
    out["service_type"] = classify_service_type(out.get("title"), desc)
    out["d365_products"] = products_for(text)
    return {k: v for k, v in out.items() if v not in (None, "", [])} | {"d365_products": out["d365_products"]}


async def _dates_from_linked_notice(ctx: ExtractContext, notice_url: str) -> dict[str, Any]:
    page = await crawl_one(ctx.crawler, notice_url, fresh=ctx.fresh)
    if not page.ok or len(page.markdown) < 1500:
        return {}
    parsed = parse_fts_markdown(page.markdown)
    return {k: parsed[k] for k in ("contract_start", "contract_end", "extension_end", "value_amount", "value_currency") if k in parsed}


async def extract_find_tender(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Tender]:
    markdown = page.markdown if page and page.ok else ""
    release_api, record_api = _endpoint("find-a-tender", "release_api"), _endpoint("find-a-tender", "record_api")
    ocid = find_ocid(spec.url, markdown)
    if not ocid and (notice_id := _notice_id(spec.url)):
        # The release API resolves a notice ID to its OCID without needing the page
        try:
            resp = await ctx.http.get(release_api.format(notice_id=notice_id))
            resp.raise_for_status()
            releases = resp.json().get("releases") or []
            ocid = (releases[0].get("ocid") if releases else None) or None
        except Exception as e:
            log.warning("OCDS release lookup failed for %s: %s", spec.url, e)

    rows: list[dict[str, Any]] = []
    if ocid:
        try:
            resp = await ctx.http.get(record_api.format(ocid=ocid))
            resp.raise_for_status()
            records = resp.json().get("records") or []
            if records and records[0].get("compiledRelease"):
                rows = map_ocds_release(records[0]["compiledRelease"], spec.url, spec.search_keyword)
        except Exception as e:  # API failure -> markdown fallback
            log.warning("OCDS API failed for %s (%s): %s", spec.url, ocid, e)

    if not rows and not markdown:
        # Find a Tender pages sometimes navigate mid-capture; one retry without overlay removal
        retry = await crawl_one(ctx.crawler, spec.url, fresh=True, remove_overlay_elements=False)
        markdown = retry.markdown if retry.ok else ""
        page = retry
    if not rows:
        if not markdown:
            raise ExtractionError(
                f"No OCDS data for {ocid or 'unknown OCID'} and the page crawl failed "
                f"({short_error(page.error) if page else 'not crawled'})"
            )
        rows = [parse_fts_markdown(markdown)]
    else:
        # Page markdown fills gaps the OCDS record leaves (notice type on old-format notices, dates)
        md_fields = parse_fts_markdown(markdown) if markdown else {}
        for row in rows:
            for key in ("notice_type", "contract_start", "contract_end", "extension_end", "value_amount", "value_currency"):
                if not row.get(key) and md_fields.get(key) and row.get("_lot_id") is None:
                    row[key] = md_fields[key]
        # Procurement pages with no contract dates: read the most recent linked notice
        for row in rows:
            if not row.get("contract_end"):
                links = re.findall(r"\((https://www\.find-tender\.service\.gov\.uk/Notice/[\w-]+)\)", markdown)
                target = (row["raw"].get("notices") or [None])[-1] or (links[0] if links else None)
                if target and target != spec.url:
                    for k, v in (await _dates_from_linked_notice(ctx, target)).items():
                        if row.get(k) is None:
                            row[k] = v

    tenders = []
    for row in rows:
        lot_id = row.pop("_lot_id", None)
        uid = spec.url if (len(rows) == 1 or lot_id is None) else f"{spec.url}#lot-{lot_id}"
        t = _base_tender(spec, uid=uid, **row)
        await _llm_refine(t, f"{t.title}\n{t.description or ''}")
        tenders.append(t)
    return tenders


# --------------------------------------------------------------------------- Contracts Finder

def _cf_notice_id(url: str) -> str | None:
    m = re.search(r"/Notice/([0-9a-f-]{36})", url, re.I)
    return m.group(1) if m else None


def map_cf_notice(data: dict) -> dict[str, Any]:
    n = data.get("notice") or {}
    awards = data.get("awards") or []
    cd = n.get("contactDetails") or {}
    address = ", ".join(x for x in [cd.get("address1"), cd.get("address2"), cd.get("town"), cd.get("postcode"), cd.get("country")] if x)
    award = awards[0] if awards else {}
    start = parse_date(award.get("startDate") or n.get("start"))
    end = parse_date(award.get("endDate") or n.get("end"))
    description = n.get("description") or ""
    months = extension_months(description)
    value = n.get("valueHigh") or n.get("valueLow") or award.get("value")
    title = n.get("title") or ""
    return {
        "title": title,
        "reference": n.get("identifier") or None,
        "notice_type": f"Contracts Finder: {n.get('type', 'Notice')} ({n.get('status', '')})".replace(" ()", ""),
        "status": (n.get("status") or "").lower() or None,
        "description": description or None,
        "buyer_name": n.get("organisationName") or (data.get("organisation") or {}).get("name"),
        "buyer_contact_name": cd.get("name") or None,
        "buyer_email": cd.get("email") or None,
        "buyer_phone": cd.get("phone") or None,
        "buyer_address": address or None,
        "incumbent_supplier": "; ".join(a["supplierName"] for a in awards if a.get("supplierName")) or None,
        "value_amount": float(value) if value else None,
        "value_currency": "GBP" if value else None,
        "published_date": parse_date(n.get("publishedDate")),
        "tender_deadline": parse_date(n.get("deadlineDate")),
        "contract_start": start,
        "contract_end": end,
        "extension_end": add_months(end, months) if (end and months) else None,
        "service_type": classify_service_type(title, description),
        "d365_products": products_for(f"{title}\n{description}"),
        "extraction_method": "cf_api",
        "raw": {"notice_id": n.get("id"), "procedure": n.get("procedureType"), "cpv": n.get("cpvCodes")},
    }


def _cf_field(md: str, label: str) -> str:
    m = re.search(rf"^#+\s*\*\*{re.escape(label)}\*\*\s*\n(.+?)(?=\n#|\Z)", md, re.M | re.S)
    return m.group(1).strip() if m else ""


def parse_cf_markdown(md: str) -> dict[str, Any]:
    out: dict[str, Any] = {"extraction_method": "rules"}
    if m := re.search(r"^# (.+)$", md, re.M):
        out["title"] = m.group(1).strip()
        if b := re.search(r"^## (.+)$", md[m.end():m.end() + 200], re.M):
            out["buyer_name"] = b.group(1).strip()
    out["reference"] = _cf_field(md, "Procurement reference") or None
    out["value_amount"], out["value_currency"] = parse_money(_cf_field(md, "Total value of contract") or _cf_field(md, "Value of contract"))
    out["published_date"] = parse_date(_cf_field(md, "Published date"))
    out["tender_deadline"] = parse_date(_cf_field(md, "Closing date"))
    out["contract_start"] = parse_date(_cf_field(md, "Contract start date"))
    out["contract_end"] = parse_date(_cf_field(md, "Contract end date"))
    desc = section(md, "Description").split("* * *")[0].strip()
    out["description"] = desc or None
    if months := extension_months(desc):
        if out["contract_end"]:
            out["extension_end"] = add_months(out["contract_end"], months)
    if m := re.search(r"^(Awarded contract|Open opportunity|Closed|Future opportunity)", md, re.M):
        out["status"] = m.group(1).lower()
        out["notice_type"] = f"Contracts Finder: {m.group(1)}"
    award = section(md, "Award information")
    if m := re.search(r"^#### \*\*(.+?)\*\*\s*$\n(?!\d)", award.split("This contract was awarded")[-1], re.M):
        out["incumbent_supplier"] = m.group(1).strip()
    buyer = section(md, "About the buyer")
    if m := EMAIL.search(buyer):
        out["buyer_email"] = m.group(0)
    if addr := _cf_field(buyer, "Address"):
        out["buyer_address"] = re.sub(r"\s*\n\s*", ", ", addr)
    out["service_type"] = classify_service_type(out.get("title"), desc)
    out["d365_products"] = products_for(f"{out.get('title', '')}\n{desc}")
    return {k: v for k, v in out.items() if v not in (None, "")}


async def extract_contracts_finder(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Tender]:
    fields: dict[str, Any] | None = None
    notice_api = _endpoint("contracts-finder", "notice_api")
    notice_id = _cf_notice_id(spec.url)
    if notice_id:
        try:
            resp = await ctx.http.get(notice_api.format(notice_id=notice_id))
            resp.raise_for_status()
            fields = map_cf_notice(resp.json())
        except Exception as e:
            log.warning("Contracts Finder API failed for %s: %s", spec.url, e)
    if fields is None:
        if not (page and page.ok and page.markdown):
            raise ExtractionError(f"Contracts Finder API and page crawl both failed ({short_error(page.error) if page else 'not crawled'})")
        fields = parse_cf_markdown(page.markdown)
    t = _base_tender(spec, **fields)
    await _llm_refine(t, f"{t.title}\n{t.description or ''}")
    return [t]


# --------------------------------------------------------------------------- attachments

async def browser_download(ctx: ExtractContext, url: str) -> tuple[bytes, str, str | None]:
    """Fetch a file inside the Crawl4AI browser session (same origin), returning
    (bytes, content_type, filename). Contracts Finder serves attachments only to a browser session."""
    origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
    js = f"""
    const r = await fetch({url!r}, {{credentials: 'include'}});
    const b = new Uint8Array(await r.arrayBuffer());
    let s = ''; for (let i = 0; i < b.length; i += 32768) s += String.fromCharCode.apply(null, b.subarray(i, i + 32768));
    const t = document.createElement('textarea'); t.id = 'c4a-download';
    t.setAttribute('data-status', r.status);
    t.setAttribute('data-ct', r.headers.get('content-type') || '');
    t.setAttribute('data-cd', r.headers.get('content-disposition') || '');
    t.textContent = btoa(s); document.body.prepend(t);
    """
    result = await ctx.crawler.arun(f"{origin}/", config=run_config(fresh=True, js_code=js, delay_before_return_html=3.0))
    html = result.html or ""
    m = re.search(r'<textarea id="c4a-download"([^>]*)>([A-Za-z0-9+/=]*)</textarea>', html)
    if not m:
        raise ExtractionError(f"Attachment download did not complete ({short_error(result.error_message) if result.error_message else 'no data returned'})")
    attrs = dict(re.findall(r'data-(\w+)="([^"]*)"', m.group(1)))
    if attrs.get("status") != "200":
        raise ExtractionError(f"Attachment request returned HTTP {attrs.get('status')}")
    fname = None
    if fm := re.search(r'filename="?([^";]+)', attrs.get("cd", "").replace("&quot;", '"')):
        fname = fm.group(1)
    return base64.b64decode(m.group(2)), attrs.get("ct", ""), fname


def _pdf_text(data: bytes, max_pages: int = 15) -> str:
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        return "\n".join((p.extract_text() or "") for p in pdf.pages[:max_pages])


def _docx_text(data: bytes) -> str:
    try:
        import docx  # python-docx, optional
    except ImportError as e:
        raise ExtractionError("Attachment is a Word document but python-docx is not installed") from e
    return "\n".join(p.text for p in docx.Document(io.BytesIO(data)).paragraphs)


def parse_gcloud_order_form(text: str) -> dict[str, Any]:
    """Rule-based parse of a G-Cloud call-off contract order form (Part A)."""
    t = re.sub(r"-\n(?=[a-z])", "", text[:20_000])  # rejoin hyphenated line breaks

    def grab(pattern: str, flags: int = re.S) -> str | None:
        m = re.search(pattern, t, flags)
        return re.sub(r"\s+", " ", m.group(1)).strip() if m else None

    out: dict[str, Any] = {"extraction_method": "rules"}
    out["title"] = grab(r"Call-Off Contract title\s+(.+?)\n\s*Call-Off Contract description")
    out["description"] = grab(r"Call-Off Contract description\s+(.+?)\n\s*Start date")
    out["reference"] = grab(r"Call-Off Contract reference\s+(\S+)")
    out["contract_start"] = parse_date(grab(r"Start date\s+(\d{2}/\d{2}/\d{4})"))
    out["contract_end"] = parse_date(grab(r"Expiry date\s+(\d{2}/\d{2}/\d{4})"))
    if out["contract_end"] and (months := extension_months(t)):
        out["extension_end"] = add_months(out["contract_end"], months)
    out["value_amount"], out["value_currency"] = parse_money(grab(r"(maximum of £[\d,.]+)") or "")
    if m := re.search(r"Between\s+(.+?)\n\s*And\s*\n(.+?)\n", t, re.S):
        out["buyer_name"] = re.sub(r"\s+", " ", m.group(1)).strip()
        out["incumbent_supplier"] = m.group(2).strip()
    framework = grab(r"\b(G-Cloud \d+)")
    out["notice_type"] = f"{framework} call-off contract (attachment)" if framework else "Contract document (attachment)"
    out["status"] = "awarded"
    emails = [e for e in EMAIL.findall(t) if "redacted" not in e.lower()]
    if emails:
        out["buyer_email"] = emails[0]
    title, desc = out.get("title") or "", out.get("description") or ""
    out["service_type"] = classify_service_type(title, desc)
    out["d365_products"] = products_for(f"{title}\n{desc}\n{t[:8000]}")
    return {k: v for k, v in out.items() if v not in (None, "")}


class _ContractDoc(BaseModel):
    title: str | None = None
    buyer_name: str | None = None
    incumbent_supplier: str | None = None
    reference: str | None = None
    contract_start: date | None = None
    contract_end: date | None = None
    extension_end: date | None = None
    value_amount: float | None = None
    value_currency: str | None = None
    service_type: ServiceType | None = None
    d365_products: list[str] = []


async def extract_attachment(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Tender]:
    try:
        data, content_type, filename = await browser_download(ctx, spec.url)
    except ExtractionError as e:
        raise ExtractionError(f"Could not fetch attachment: {e}") from e

    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^\w.\- ]", "_", filename or Path(urlparse(spec.url).path).name or "attachment")
    (DOWNLOAD_DIR / safe).write_bytes(data)

    if "pdf" in content_type or data[:4] == b"%PDF":
        text = await asyncio.to_thread(_pdf_text, data)
    elif "word" in content_type or (filename or "").lower().endswith(".docx"):
        text = await asyncio.to_thread(_docx_text, data)
    else:
        raise ExtractionError(f"Unsupported attachment type {content_type!r} ({filename})")
    if not text.strip():
        raise ExtractionError("Attachment has no extractable text (scanned document?)")

    fields = parse_gcloud_order_form(text)
    refined = await llm.extract(
        _ContractDoc,
        "Extract the contract terms from this public-sector contract document. extension_end is the latest "
        "date the contract could run to if all extension options are used. value_amount excludes VAT.",
        text[:30_000],
        spec.url,
    )
    if refined is not None:
        for key, value in refined.model_dump().items():
            if value not in (None, [], "") and not fields.get(key):
                fields[key] = value
        fields["extraction_method"] = "rules+llm"
    fields["raw"] = {"filename": filename, "content_type": content_type, "bytes": len(data), "saved_as": f"data/downloads/{safe}"}
    return [_base_tender(spec, **fields)]
