"""Dynamics Community forum threads (community.dynamics.com) -> intent Signals.

The original poster's question is the buying signal; replies are only summarised as
facts (reply count, whether partners are already pitching, latest activity).
"""
import re
from typing import Literal

from pydantic import BaseModel, Field

from app.dynamic365 import llm
from app.dynamic365.crawler import Page
from app.dynamic365.extractors.base import ExtractContext, ExtractionError, SourceSpec
from app.dynamic365.models import Signal
from app.dynamic365.text_utils import EMAIL, detect_d365_products, parse_date

Intent = Literal["partner_search", "migration", "implementation", "support", "e_invoicing", "how_to", "other"]

_SYSTEMS = {
    "dynamics gp": "Dynamics GP", "gp": "Dynamics GP", "great plains": "Dynamics GP",
    "dynamics nav": "Dynamics NAV", "nav": "Dynamics NAV", "navision": "Dynamics NAV",
    "dynamics ax": "Dynamics AX", "ax": "Dynamics AX",
    "dynamics sl": "Dynamics SL", "sl": "Dynamics SL",
    "quickbooks": "QuickBooks", "sage": "Sage", "sap": "SAP", "netsuite": "NetSuite", "xero": "Xero",
    "business central": "Business Central", "bc": "Business Central",
    "d365 bc": "Business Central", "dynamics 365 business central": "Business Central",
    "f&o": "Finance & Operations", "finance and operations": "Finance & Operations",
    "finance & operations": "Finance & Operations",
}
_SYS_ALT = "|".join(sorted((re.escape(k) for k in _SYSTEMS), key=len, reverse=True))
_MIGRATION = re.compile(
    rf"\b(?:microsoft\s+)?({_SYS_ALT})\s+(?:to|→|->|into)\s+(?:microsoft\s+)?(?:dynamics\s+365\s+)?({_SYS_ALT})\b", re.I
)
_PARTNER_SEARCH = re.compile(
    r"(looking for|recommend\w*|need|find|search\w* for|switch\w*|change|replace|new)\b.{0,60}\b(partner|consultant|reseller|vendor|implementer)",
    re.I,
)
_UNHAPPY_PARTNER = re.compile(
    r"used\s+([A-Z][\w&.\-]*(?:\s+[A-Z][\w&.\-]*){0,3})\s+for\b[^.]{0,80}?\b(?:not happy|unhappy|dissatisfied|disappointed|poor|bad)",
)
_POSTED = re.compile(r"\*\*Posted on\*\*\s+(\d{1,2} \w{3,9} \d{4})[^\n]*?\bby\s+\[([^\]]+)\]")
_REPLY = re.compile(
    r"^\[([^\]]+)\]\(https://community\.dynamics\.com/profile/[^)]*\)[^\n]*?\son (\d{1,2} \w{3,9} \d{4}) at", re.M
)
_PITCH = re.compile(r"reach (?:out|us)|happy to (?:help|chat|demonstrate)|feel free to|we (?:have|offer|developed)|our (?:solution|team|company)|demo|contact us", re.I)


class ForumExtraction(BaseModel):
    title: str
    author: str | None = None
    posted_date: str | None = Field(None, description="ISO date the original question was posted")
    organisation: str | None = Field(None, description="The original poster's company, only if stated")
    ask_summary: str = Field(description="One or two sentences: what the original poster wants")
    intent: Intent
    from_system: str | None = Field(None, description="System being migrated from, e.g. Dynamics GP")
    to_system: str | None = Field(None, description="System being migrated to, e.g. Business Central")
    d365_products: list[str] = Field(default_factory=list)
    current_partner: str | None = Field(None, description="Existing partner/vendor the poster names, if any")
    key_facts: list[str] = Field(
        default_factory=list,
        description="Facts useful to a Dynamics partner: users, country, industry, timeline, pain points, "
        "whether other partners/ISVs are already pitching in the replies",
    )


_LLM_INSTRUCTIONS = (
    "This is a Microsoft Dynamics Community forum thread. Extract the ORIGINAL POSTER's question as a sales "
    "signal for a Dynamics 365 partner. Base intent, ask_summary and migration fields on the original post only; "
    "use replies only for key_facts (e.g. which partners or ISVs replied with offers)."
)


def _thread_text(markdown: str) -> str:
    """Strip site navigation and the 'Helpful resources' footer."""
    start = re.search(r"^#\s+\S", markdown, re.M)
    text = markdown[start.start():] if start else markdown
    end = re.search(r"^(?:Join the conversation|## Helpful resources)", text, re.M)
    return text[: end.start()] if end else text


def _norm_system(name: str | None) -> str | None:
    if not name:
        return None
    return _SYSTEMS.get(name.strip().lower(), name.strip())


_UI_LINE = re.compile(r"^\s*(?:\*\s*)?(?:Suggested answer|Verified answer|Like\s*\(\d+\)|Report\b.*|\(\d+\))\s*$", re.I)


def _clean(text: str) -> str:
    text = text.replace("\\(", "(").replace("\\)", ")")
    text = re.sub(r"\(javascript:[^)]*\)\)?", "()", text)  # javascript:void(0) link targets
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)  # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links -> text
    lines = [ln for ln in text.splitlines() if ln.strip() and not _UI_LINE.match(ln)]
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def parse_thread(markdown: str) -> dict:
    """Rule-based parse of a thread page. Returns a dict of Signal fields plus raw extras."""
    text = _thread_text(markdown)
    title_m = re.search(r"^#\s+(.+?)\s*$", text, re.M)
    title = title_m.group(1).strip() if title_m else ""

    posted = _POSTED.search(text)
    author = posted.group(2).strip() if posted else None
    posted_date = parse_date(posted.group(1)) if posted else None

    body = ""
    if posted:
        after = text[posted.end():]
        after = after.split("\n", 1)[1] if "\n" in after else ""
        stop = re.search(r"^(Categories:|Reply to this post)", after, re.M)
        body = _clean(after[: stop.start()] if stop else after[:3000])

    categories = []
    cat_m = re.search(r"^Categories:\s*\n(.*?)^Reply to this post", text, re.M | re.S)
    if cat_m:
        categories = re.findall(r"\[([^\]]+)\]\(", cat_m.group(1))

    all_responses = re.search(r"All responses \((\d+)\)", text)
    answers = re.search(r"Answers \((\d+)\)", text)

    replies = []
    reply_matches = list(_REPLY.finditer(text))
    for i, m in enumerate(reply_matches):
        end = reply_matches[i + 1].start() if i + 1 < len(reply_matches) else len(text)
        reply_body = text[m.end():end].split("\n", 1)[1] if "\n" in text[m.end():end] else ""  # drop rest of header line
        replies.append({"author": m.group(1), "date": parse_date(m.group(2)), "text": _clean(reply_body)})
    # Replies by the original poster are follow-ups, not responses
    responders = [r for r in replies if r["author"] != author]
    pitching = sorted({r["author"] for r in responders if _PITCH.search(r["text"])})

    op_text = f"{title}\n{body}"
    mig = _MIGRATION.search(op_text)
    from_system, to_system = (_norm_system(mig.group(1)), _norm_system(mig.group(2))) if mig else (None, None)

    if _PARTNER_SEARCH.search(op_text):
        intent = "partner_search"
    elif mig or re.search(r"\bmigrat", op_text, re.I):
        intent = "migration"
    elif re.search(r"\bimplement", op_text, re.I):
        intent = "implementation"
    else:
        intent = "how_to"

    facts: list[str] = []
    unhappy = _UNHAPPY_PARTNER.search(body)
    if unhappy:
        facts.append(f"Unhappy with current partner: {unhappy.group(1)}")
    if re.search(r"\b(?:other|fellow)\s+(?:BC\s+|NAV\s+|GP\s+)?(?:developers|consultants|partners)\b|\bour (?:clients|customers)\b|\bcustomers have\b|\bmy clients\b", body, re.I):
        facts.append("Poster appears to be a consultant/developer working for clients, not an end customer")
    if categories:
        facts.append(f"Forum category: {', '.join(categories)}")
    if all_responses:
        n_ans = int(answers.group(1)) if answers else 0
        facts.append(f"{all_responses.group(1)} responses, {n_ans} marked as answer")
    if pitching:
        facts.append(f"Already pitched by: {', '.join(pitching)}")
    op_followups = [r for r in replies if r["author"] == author]
    if op_followups:
        facts.append(f"Original poster replied {len(op_followups)} time(s); last: {op_followups[-1]['text'][:160]}")
    dates = [r["date"] for r in replies if r["date"]]
    if dates:
        facts.append(f"Latest activity {max(dates).isoformat()}")

    sentences = re.split(r"(?<=[.?!])\s+", body)
    summary = " ".join(sentences[:3])[:500] if body else None

    return {
        "title": title,
        "author": author,
        "posted_date": posted_date,
        "summary": summary,
        "intent": intent,
        "from_system": from_system,
        "to_system": to_system,
        "d365_products": detect_d365_products(f"{op_text}\n{' '.join(categories)}"),
        "key_facts": facts,
        "raw": {
            "question": body,
            "categories": categories,
            "response_count": int(all_responses.group(1)) if all_responses else None,
            "replies": [{**r, "date": r["date"].isoformat() if r["date"] else None, "text": r["text"][:600]} for r in replies],
            "emails_in_thread": sorted(set(EMAIL.findall(text))),
        },
        "_thread_text": text,
    }


async def extract_forum_post(spec: SourceSpec, page: Page | None, ctx: ExtractContext) -> list[Signal]:
    if page is None or not page.ok or not page.markdown:
        from app.dynamic365.extractors.market import short_error

        reason = short_error(page.error, page.status_code) if page else "page was not crawled"
        raise ExtractionError(f"Forum page not crawled: {reason}")

    parsed = parse_thread(page.markdown)
    if not parsed["title"] or not parsed["author"]:
        raise ExtractionError("Page did not look like a Dynamics Community thread (no title/author found)")
    thread_text = parsed.pop("_thread_text")
    method = "rules"

    ext = await llm.extract(ForumExtraction, _LLM_INSTRUCTIONS, thread_text, spec.url)
    if ext is not None:
        method = "llm"
        parsed.update(
            title=ext.title or parsed["title"],
            author=ext.author or parsed["author"],
            posted_date=parse_date(ext.posted_date) or parsed["posted_date"],
            summary=ext.ask_summary,
            intent=ext.intent,
            from_system=ext.from_system or parsed["from_system"],
            to_system=ext.to_system or parsed["to_system"],
            d365_products=ext.d365_products or parsed["d365_products"],
        )
        # Keep the rule-computed thread stats, add the LLM's qualitative facts
        rule_facts = [f for f in parsed["key_facts"] if re.match(r"\d+ responses|Latest activity|Already pitched", f)]
        facts = list(ext.key_facts)
        if ext.current_partner:
            facts.insert(0, f"Current partner: {ext.current_partner}")
        parsed["key_facts"] = facts + [f for f in rule_facts if f not in facts]
        organisation = ext.organisation
    else:
        organisation = None

    return [
        Signal(
            uid=spec.url,
            source_url=spec.url,
            source_type=spec.type,
            campaign=spec.campaign,
            kind="forum_post",
            country=spec.country,
            title=parsed["title"],
            organisation=organisation,
            author=parsed["author"],
            posted_date=parsed["posted_date"],
            summary=parsed["summary"],
            intent=parsed["intent"],
            from_system=parsed["from_system"],
            to_system=parsed["to_system"],
            d365_products=parsed["d365_products"],
            key_facts=parsed["key_facts"],
            extraction_method=method,
            raw=parsed["raw"],
        )
    ]


__all__ = ["extract_forum_post", "parse_thread", "ForumExtraction"]
