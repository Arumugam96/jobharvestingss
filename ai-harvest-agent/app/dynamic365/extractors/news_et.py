"""The Economic Times (economictimes.indiatimes.com) topic pages -> market-insight Signals.

A topic page (e.g. /topic/microsoft-dynamics-365) lists recent articles as
`<h2><a href=".../articleshow/<id>.cms">title</a></h2>` followed by a summary `<p>` and a
`<time>`. Each relevant article becomes one news Signal (uid = article URL, so an article
listed on several topic pages is stored once).

The listing is fetched with plain HTTP (the site serves it without JavaScript or a bot
challenge); the Crawl4AI browser is only a fallback. Article bodies are not fetched: the
listing snippet is enough to qualify the lead, and the article link is kept on the row.
"""
import re
from datetime import date, timedelta
from typing import Any, Literal
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from app.dynamic365 import llm
from app.dynamic365.crawler import Page, crawl_one, short_error
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import Signal
from app.dynamic365.text_utils import detect_d365_products, mentions_d365, parse_date

# Topic pages also list years-old articles; older than this they are not a lead any more.
MAX_AGE_DAYS = 730
MAX_ROWS = 25

# An article is kept when it is about Dynamics or the wider ERP/CRM market a Dynamics
# partner sells into. Topic pages mix in loosely related stories (generic AI, Windows).
_RELEVANT = re.compile(
    r"\bERP\b|\bCRM\b|enterprise resource planning|business central|navision|dynamics\s*(?:365|gp|nav|ax)"
    r"|digital transformation|finance (?:and|&) operations|\bSAP\b|oracle (?:fusion|netsuite|erp)|netsuite"
    r"|e-?invoic",
    re.I,
)

Intent = Literal["migration", "implementation", "e_invoicing", "partner_search", "market_info"]

# First match wins: a migration story usually also says "implement".
_INTENT_RULES: list[tuple[str, str]] = [
    (r"e-?invoic", "e_invoicing"),
    (r"migrat|transition\w*\s+(?:its|their|the)?\s*(?:ERP|CRM)|move[sd]?\s+(?:its|their)?\s*(?:ERP|CRM)|switch\w*\s+to|replac\w+", "migration"),
    (r"looking for (?:a\s+)?(?:partner|vendor|implementer)|seeks? (?:a\s+)?(?:partner|vendor)|\bRFP\b|tender", "partner_search"),
    # Not "deal"/"contract" on their own: business news uses them for everything.
    (r"implement|deploy|roll(?:s|ed)?\s*out|go(?:es)?[- ]live|went live|select(?:s|ed)|chooses|chose|inks|signs|signed|partner(?:s|ship)? with", "implementation"),
]

_ORG_LEAD = re.compile(
    r"^([A-Z][\w&.\-]*(?:\s+[A-Z][\w&.\-]*){0,4})\s+"
    r"(?:is|has|said|says|announced|launche[sd]|offers|inks|signs|signed|selects|selected|chooses|partners|expands|"
    r"bags|wins|deploys|implements|migrates|moves|to)\b"
)


def _intent(text: str) -> str:
    for pattern, label in _INTENT_RULES:
        if re.search(pattern, text, re.I):
            return label
    return "market_info"


def _et_date(text: str | None) -> date | None:
    """ET prints '29 Sep, 2026, 03:42 PM IST'."""
    if not text:
        return None
    return parse_date(re.sub(r"^(\d{1,2} \w{3,9}),", r"\1", text.strip()))


def _topic(url: str) -> str:
    m = re.search(r"/topic/([^/?#]+)", urlparse(url).path)
    return m.group(1).replace("-", " ") if m else urlparse(url).path.strip("/")


def parse_topic_page(html: str, base_url: str) -> list[dict[str, Any]]:
    """Every article on a topic page: title, absolute url, summary, published date.
    Navigation links elsewhere on the page are not inside an <h2>, so they are skipped."""
    soup = BeautifulSoup(html, "lxml")
    rows, seen = [], set()
    for h2 in soup.find_all("h2"):
        a = h2.find("a", href=True)
        if a is None or "/articleshow/" not in a["href"]:
            continue
        url = urljoin(base_url, a["href"]).split("?")[0]
        if url in seen:
            continue
        seen.add(url)
        box = h2.parent
        p = box.find("p") if box else None
        t = box.find("time") if box else None
        rows.append({
            "title": (a.get("title") or a.get_text(" ", strip=True)).strip(),
            "url": url,
            "summary": p.get_text(" ", strip=True) if p else None,
            "published": _et_date(t.get_text(strip=True) if t else None),
        })
    return rows


def recent(row: dict[str, Any], today: date | None = None) -> bool:
    today = today or date.today()
    return not (row["published"] and row["published"] < today - timedelta(days=MAX_AGE_DAYS))


def relevant(row: dict[str, Any], today: date | None = None) -> bool:
    """For a configured topic page (no keyword): recent, and about Dynamics / ERP / CRM.
    Keyword-search pages are judged by the LLM instead (see extract_et_topic)."""
    text = f"{row['title']} {row.get('summary') or ''}"
    return recent(row, today) and (mentions_d365(text) or bool(_RELEVANT.search(text)))


async def _about_keyword(rows: list[dict[str, Any]], keyword: str) -> list[dict[str, Any]]:
    """The articles the LLM judges to be about the keyword. ET's topic search matches loosely
    ('data engineering' also returns data-centre and aircraft-engine stories). With the LLM
    off or failing, every recent article on the page is kept (no filtering)."""
    keep = await llm.judge_relevance(keyword, [f"{r['title']} — {r.get('summary') or ''}" for r in rows])
    return rows if keep is None else [rows[i] for i in keep]


class ArticleInsight(BaseModel):
    index: int = Field(description="The [n] number of the article in the list")
    organisation: str | None = Field(None, description="Company the story is about (the buyer, not the vendor), if named")
    intent: Intent
    d365_products: list[str] = Field(default_factory=list)
    insight: str = Field(description="One sentence: why this matters to a Microsoft Dynamics 365 partner")


class ListingInsights(BaseModel):
    items: list[ArticleInsight]


_LLM_INSTRUCTIONS = (
    "These are Economic Times news snippets (India). For each numbered article, identify the organisation the "
    "story is about, the buying intent for a Microsoft Dynamics 365 partner (migration | implementation | "
    "e_invoicing | partner_search | market_info), the Dynamics/ERP products named, and one-sentence insight. "
    "Use only what the snippet states."
)


async def _fetch_html(spec: SourceSpec, ctx: ExtractContext) -> str:
    """Plain HTTP first; the Crawl4AI browser if that fails."""
    http_error = None
    try:
        resp = await ctx.http.get(spec.url)
        if resp.status_code == 200 and "/articleshow/" in resp.text:
            return resp.text
        http_error = f"HTTP {resp.status_code}"
    except Exception as e:  # network error -> try the browser
        http_error = f"{type(e).__name__}: {e}"
    page: Page = await crawl_one(ctx.crawler, spec.url, fresh=ctx.fresh)
    if page.ok and page.html:
        return page.html
    raise ExtractionError(
        f"Economic Times page could not be read (http: {http_error}; browser: {short_error(page.error, page.status_code)})"
    )


async def extract_et_topic(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Signal]:
    html = await _fetch_html(spec, ctx)
    articles = parse_topic_page(html, spec.url)
    if not articles:
        raise ExtractionError("No articles found on the Economic Times page (the page layout may have changed)")
    if spec.search_keyword:
        rows = await _about_keyword([a for a in articles if recent(a)], spec.search_keyword)
    else:
        rows = [a for a in articles if relevant(a)]
    rows = rows[:MAX_ROWS]
    topic = _topic(spec.url)

    insights: dict[int, ArticleInsight] = {}
    if rows:
        listing = "\n\n".join(
            f"[{i}] {r['title']}\n{r.get('summary') or ''}\nPublished: {r['published'] or 'unknown'}"
            for i, r in enumerate(rows)
        )
        ext = await llm.extract(ListingInsights, _LLM_INSTRUCTIONS, listing, spec.url)
        if ext is not None:
            insights = {it.index: it for it in ext.items if 0 <= it.index < len(rows)}

    signals = []
    for i, r in enumerate(rows):
        text = f"{r['title']}\n{r.get('summary') or ''}"
        org = _ORG_LEAD.match(r["title"])
        ins = insights.get(i)
        facts = [f"Economic Times search: {spec.search_keyword}" if spec.search_keyword else f"Economic Times topic: {topic}"]
        if ins and ins.insight:
            facts.insert(0, ins.insight)
        signals.append(
            Signal(
                uid=r["url"],
                source_url=r["url"],
                source_type=spec.type,
                campaign=spec.campaign,
                kind="news",
                country=spec.country or "IN",
                title=r["title"],
                organisation=(ins.organisation if ins and ins.organisation else (org.group(1) if org else None)),
                posted_date=r["published"],
                summary=r.get("summary"),
                intent=ins.intent if ins else _intent(text),
                d365_products=(ins.d365_products if ins and ins.d365_products else detect_d365_products(text)),
                key_facts=facts,
                extraction_method="llm" if ins else "rules",
                raw={"listing_url": spec.url, "topic": topic},
            )
        )
    return signals


__all__ = ["extract_et_topic", "parse_topic_page", "relevant"]
