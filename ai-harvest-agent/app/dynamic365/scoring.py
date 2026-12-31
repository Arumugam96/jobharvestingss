"""Renewal dates and lead scoring (0-100) with human-readable reasons."""
from dataclasses import dataclass, field
from datetime import date

from app.dynamic365 import keywords as kwm
from app.dynamic365.config import get_settings
from app.dynamic365.models import Signal, Tender

# Commercial weight by kind of work: support/migration contracts recur, which is what a radar is for.
_SERVICE_WEIGHT = {
    "support": 25,
    "upgrade_migration": 25,
    "implementation": 22,
    "partner_framework": 20,
    "consultancy": 12,
}
_INTENT_WEIGHT = {
    "partner_search": 40,
    "migration": 35,
    "e_invoicing": 30,
    "implementation": 30,
    "market_info": 10,
}


def apply_renewal_date(t: Tender) -> None:
    """Next likely competition date: the end of the latest possible term, else contract end,
    else (for open tenders) the submission deadline."""
    t.renewal_date = t.extension_end or t.contract_end or t.tender_deadline


def _mentioned(lead: Tender | Signal, body: str | None) -> list[str]:
    """The keywords whose search found the lead that its own text really mentions."""
    keywords = [*(lead.search_keywords or []), *(lead.optional_keywords or [])]
    return kwm.matched_keywords(keywords, f"{lead.title}\n{body or ''}")


@dataclass
class Score:
    score: int
    reasons: list[str] = field(default_factory=list)
    window: str | None = None  # open_now | in_window | later | expired | unknown


def score_tender(t: Tender, today: date | None = None) -> Score:
    today = today or date.today()
    window_days = get_settings().renewal_window_days
    pts, reasons = 0, []

    if mentioned := _mentioned(t, t.description):
        pts += 20
        reasons.append(f"Mentions {', '.join(mentioned)}")
    if t.service_type in _SERVICE_WEIGHT:
        pts += _SERVICE_WEIGHT[t.service_type]
        reasons.append(f"Work type: {t.service_type.replace('_', ' ')}")

    window = "unknown"
    if t.tender_deadline and t.tender_deadline >= today:
        window = "open_now"
        pts += 35
        reasons.append(f"Open for bids until {t.tender_deadline:%d %b %Y}")
    elif t.renewal_date:
        days = (t.renewal_date - today).days
        if days < 0:
            window = "expired"
            pts += 5
            reasons.append(f"Term ended {t.renewal_date:%d %b %Y} - check for a follow-on notice")
        elif days <= window_days:
            window = "in_window"
            pts += 35 if days <= 180 else 28
            reasons.append(f"Re-tender due in ~{days // 30} months ({t.renewal_date:%d %b %Y})")
        else:
            window = "later"
            pts += 12
            reasons.append(f"Re-tender expected {t.renewal_date:%b %Y}")

    if t.value_amount:
        if t.value_amount >= 250_000:
            pts += 12
        elif t.value_amount >= 50_000:
            pts += 7
        else:
            pts += 3
        reasons.append(f"Value {t.value_currency or ''} {t.value_amount:,.0f}".strip())
    if t.buyer_email or t.buyer_contact_name:
        pts += 8
        reasons.append("Named buyer contact available")

    return Score(min(pts, 100), reasons, window)


def score_signal(s: Signal, today: date | None = None) -> Score:
    today = today or date.today()
    pts, reasons = 0, []
    if s.intent in _INTENT_WEIGHT:
        pts += _INTENT_WEIGHT[s.intent]
        reasons.append(f"Intent: {s.intent.replace('_', ' ')}")
    if mentioned := _mentioned(s, s.summary):
        pts += 15
        reasons.append(f"Mentions {', '.join(mentioned)}")
    if s.from_system and s.to_system:
        pts += 10
        reasons.append(f"Migration {s.from_system} -> {s.to_system}")
    upcoming = [d for d in s.deadlines if d.get("date") and d["date"] >= today.isoformat()]
    if upcoming:
        pts += 20
        first = min(upcoming, key=lambda d: d["date"])
        reasons.append(f"Deadline: {first.get('label', '')} {first['date']}".strip())
    if s.posted_date:
        age = (today - s.posted_date).days
        if age <= 90:
            pts += 15
            reasons.append("Posted in the last 90 days")
        elif age > 365:
            pts -= 10
            reasons.append(f"Older post ({s.posted_date:%b %Y}) - may be stale")
    if s.kind == "competitor":
        pts = min(pts, 30)
        reasons.append("Competitor intelligence, not a buyer")
    return Score(max(0, min(pts, 100)), reasons, None)
