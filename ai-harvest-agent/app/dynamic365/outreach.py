"""Outreach drafts: the app LLM when D365_LLM_ENABLED, otherwise a deterministic template."""
from pydantic import BaseModel

from app.dynamic365 import llm
from app.dynamic365.models import Signal, Tender
from app.dynamic365.scoring import Score

SENDER = "a Microsoft Dynamics 365 partner"

_SYSTEM = (
    "You write short, specific B2B outreach emails for a Microsoft Dynamics 365 partner. "
    "Reference only the facts provided. No invented claims, client names, or statistics. "
    "UK public sector: respect procurement rules - never ask for inside information on a live tender; "
    "for open tenders, point to bidding through the official process and offer pre-market engagement only "
    "where the notice invites it. Under 150 words. Plain text. Return 'Subject: ...' on the first line."
)


class OutreachDraft(BaseModel):
    to_name: str | None
    to_email: str | None
    subject: str
    body: str
    method: str  # llm | template
    caution: str | None = None


def _facts_tender(t: Tender, sc: Score) -> str:
    return "\n".join(filter(None, [
        f"Buyer: {t.buyer_name}",
        f"Contact: {t.buyer_contact_name or ''} {t.buyer_email or ''}".strip(),
        f"Notice: {t.title} ({t.notice_type or 'notice'}) {t.source_url}",
        f"Reference: {t.reference}" if t.reference else None,
        f"Work type: {t.service_type}" if t.service_type else None,
        f"Products: {', '.join(t.d365_products)}" if t.d365_products else None,
        f"Incumbent: {t.incumbent_supplier}" if t.incumbent_supplier else None,
        f"Contract end: {t.contract_end}" if t.contract_end else None,
        f"Latest possible end incl. extensions: {t.extension_end}" if t.extension_end else None,
        f"Tender deadline: {t.tender_deadline}" if t.tender_deadline else None,
        f"Renewal window: {sc.window}",
    ]))


def _facts_signal(s: Signal, sc: Score) -> str:
    return "\n".join(filter(None, [
        f"Source: {s.kind} {s.source_url}",
        f"Title: {s.title}",
        f"Organisation: {s.organisation}" if s.organisation else None,
        f"Author: {s.author}" if s.author else None,
        f"Summary: {s.summary}" if s.summary else None,
        f"Intent: {s.intent}" if s.intent else None,
        f"Migration: {s.from_system} -> {s.to_system}" if s.from_system or s.to_system else None,
        f"Products: {', '.join(s.d365_products)}" if s.d365_products else None,
        "Deadlines: " + "; ".join(f"{d.get('label')}: {d.get('date')}" for d in s.deadlines) if s.deadlines else None,
    ]))


def _template_tender(t: Tender, sc: Score) -> tuple[str, str, str | None]:
    caution = None
    if sc.window == "open_now":
        caution = "Tender is open: engage only through the official procurement process."
        subject = f"{t.title} - bid interest"
        opener = (f"We've seen your notice '{t.title}' and intend to respond through the published process "
                  f"before {t.tender_deadline:%d %B %Y}.")
    else:
        when = f" ahead of {t.renewal_date:%B %Y}" if t.renewal_date else ""
        subject = f"Dynamics 365 {(t.service_type or 'support').replace('_', ' ')}{when}"
        opener = (f"I noticed {t.buyer_name or 'your organisation'}'s contract '{t.title}' "
                  f"is due for renewal{when}.")
    products = ", ".join(t.d365_products) or "Dynamics 365"
    body = (
        f"Hello {t.buyer_contact_name or 'there'},\n\n{opener} As {SENDER} working with {products}, "
        "we'd welcome the chance to take part in any pre-market engagement or supplier events you run "
        "for the next term.\n\nCould you let me know if a market engagement exercise is planned?\n\nKind regards,"
    )
    return subject, body, caution


def _template_signal(s: Signal) -> tuple[str, str, str | None]:
    if s.intent == "e_invoicing":
        subject = "UAE e-invoicing readiness for Dynamics 365"
        deadline = next((d for d in sorted(s.deadlines, key=lambda d: d.get("date") or "")), None)
        when = f" before the {deadline['label']} deadline ({deadline['date']})" if deadline else ""
        body = (f"Hello,\n\nWith the UAE e-invoicing mandate approaching{when}, Dynamics 365 users need their "
                "invoicing flows connected to an accredited service provider. We help Business Central and "
                "Finance & Operations customers get compliant without disrupting finance operations.\n\n"
                "Would a 20-minute readiness check be useful?\n\nKind regards,")
    elif s.intent == "migration":
        subject = f"{s.from_system or 'Your'} to {s.to_system or 'Business Central'} migration"
        body = (f"Hello {s.author or ''},\n\nI saw your question about moving from {s.from_system or 'your current system'} "
                f"to {s.to_system or 'Business Central'}. We run these migrations regularly and are happy to share "
                "a migration checklist, no strings attached.\n\nKind regards,")
    else:
        subject = "Dynamics 365 partner support"
        body = (f"Hello {s.author or ''},\n\nI saw your post looking for Dynamics 365 partner help. "
                "We'd be glad to have a short call to understand what you need.\n\nKind regards,")
    caution = "Forum contact: reply through the forum or a public business channel; don't scrape personal data." \
        if s.kind == "forum_post" else None
    return subject, body, caution


async def draft_for_tender(t: Tender, sc: Score) -> OutreachDraft:
    subject, body, caution = _template_tender(t, sc)
    text = await llm.complete(f"Write the outreach email.\n\nFacts:\n{_facts_tender(t, sc)}", _SYSTEM)
    method = "template"
    if text:
        subject, body, method = _split(text, subject)
    return OutreachDraft(to_name=t.buyer_contact_name, to_email=t.buyer_email, subject=subject, body=body,
                         method=method, caution=caution)


async def draft_for_signal(s: Signal, sc: Score) -> OutreachDraft:
    subject, body, caution = _template_signal(s)
    text = await llm.complete(f"Write the outreach email.\n\nFacts:\n{_facts_signal(s, sc)}", _SYSTEM)
    method = "template"
    if text:
        subject, body, method = _split(text, subject)
    return OutreachDraft(to_name=s.author, to_email=None, subject=subject, body=body, method=method, caution=caution)


def _split(text: str, fallback_subject: str) -> tuple[str, str, str]:
    lines = text.strip().splitlines()
    if lines and lines[0].lower().startswith("subject:"):
        return lines[0].split(":", 1)[1].strip(), "\n".join(lines[1:]).strip(), "llm"
    return fallback_subject, text.strip(), "llm"
