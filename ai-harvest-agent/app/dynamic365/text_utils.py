"""Shared helpers for rule-based extraction."""
import re
from datetime import date, datetime

_D365_PATTERNS: list[tuple[str, str]] = [
    (r"business\s*central|\bD365\s*BC\b|\bBC\b(?=.{0,40}dynamics)", "Business Central"),
    (r"finance\s*(?:&|and)\s*operations|\bF\s*&\s*O\b|\bD365\s*F&?O\b|finance and supply chain", "Finance & Operations"),
    (r"\bD365\s*CRM\b|dynamics\s*(?:365\s*)?crm|\bCRM\b.{0,20}dynamics\s*365|customer engagement|dynamics 365 sales|dynamics 365 customer service", "CRM / Customer Engagement"),
    (r"dataverse|power\s*platform|power\s*apps", "Power Platform"),
    (r"dynamics\s*gp|\bgreat plains\b", "Dynamics GP"),
    (r"dynamics\s*nav|navision", "Dynamics NAV"),
    (r"dynamics\s*ax\b", "Dynamics AX"),
]
_D365_GENERIC = re.compile(r"dynamics\s*365|\bD365\b|microsoft dynamics", re.I)


def detect_d365_products(text: str) -> list[str]:
    found = [name for pat, name in _D365_PATTERNS if re.search(pat, text, re.I)]
    if not found and _D365_GENERIC.search(text):
        found.append("Dynamics 365")
    return found


def mentions_d365(text: str) -> bool:
    return bool(_D365_GENERIC.search(text)) or bool(detect_d365_products(text))


_DATE_FORMATS = ("%d %B %Y", "%d %b %Y", "%Y-%m-%d", "%d/%m/%Y", "%B %d, %Y", "%b %d, %Y", "%d-%m-%Y", "%d.%m.%Y")


def parse_date(value: str | None) -> date | None:
    """Parse common UK/ISO date strings; tolerates trailing times and ordinal suffixes."""
    if not value:
        return None
    if isinstance(value, date):
        return value
    v = value.strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}T", v):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).date()
        except ValueError:
            pass
    v = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", v)
    v = re.split(r",\s*\d{1,2}[:.]\d{2}|\s+\d{1,2}[:.]\d{2}", v)[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    return None


_DATE_IN_TEXT = re.compile(
    r"\b(\d{1,2}(?:st|nd|rd|th)?\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})\b",
    re.I,
)


def find_dates(text: str) -> list[date]:
    out = []
    for m in _DATE_IN_TEXT.finditer(text):
        d = parse_date(m.group(1).replace("Sept", "Sep"))
        if d:
            out.append(d)
    return out


_MONEY = re.compile(r"(£|€|\$|AED|USD|GBP)\s?([\d,]+(?:\.\d+)?)\s*(m|million|k)?", re.I)
_CURRENCY = {"£": "GBP", "€": "EUR", "$": "USD"}


def parse_money(text: str) -> tuple[float | None, str | None]:
    m = _MONEY.search(text or "")
    if not m:
        return None, None
    sym, num, mult = m.groups()
    amount = float(num.replace(",", ""))
    if mult:
        amount *= 1_000_000 if mult.lower().startswith("m") else 1_000
    return amount, _CURRENCY.get(sym, sym.upper())


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def section(markdown: str, heading: str) -> str:
    """Text under a Markdown heading (any level) up to the next heading of the same or higher level."""
    m = re.search(rf"^(#+)\s+{re.escape(heading)}\s*$", markdown, re.M | re.I)
    if not m:
        return ""
    level = len(m.group(1))
    rest = markdown[m.end():]
    nxt = re.search(rf"^#{{1,{level}}}\s", rest, re.M)
    return rest[: nxt.start()].strip() if nxt else rest.strip()
