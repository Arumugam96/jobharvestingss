"""Starred keywords: the spelling we search with, and the check that a lead really mentions one.

A lead counts for a keyword only when the keyword, or one of its aliases, appears in the lead's
own text (`matches`). The search engines' word for it is never enough: 'dynamic 365' also
returns 'Dynamic purchasing system' notices, and web search returns pages that merely sit near
the topic. Matching is case-insensitive, on word boundaries, and tolerant of spacing.

Aliases come from the lead-sources brief (D365 Lead Sources, 17 Dec 2026): each group's first
entry is the canonical spelling used in searches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

ALIAS_GROUPS: list[list[str]] = [
    ["Dynamics 365", "Dynamic 365", "D365", "MS Dynamics 365", "Microsoft Dynamics 365"],
    ["Business Central", "D365 BC", "Dynamics 365 Business Central"],
    [
        "Finance and Operations",
        "Finance & Operations",
        "D365 F&O",
        "D365 FO",
        "Dynamics 365 Finance",
    ],
    ["Dynamics CRM", "Dynamics 365 CRM", "D365 CRM", "Dynamics 365 Customer Engagement"],
    ["Dynamics 365 Sales", "D365 Sales"],
    ["Customer Engagement", "Dynamics 365 Customer Engagement", "D365 CE"],
    ["Power Platform", "Microsoft Power Platform"],
    ["Dynamics AX", "Axapta", "Microsoft Dynamics AX"],
    ["Dynamics NAV", "Navision", "Microsoft Dynamics NAV"],
    ["Dynamics GP", "Great Plains", "Microsoft Dynamics GP"],
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _group_of(keyword: str) -> list[str] | None:
    k = _norm(keyword)
    return next((g for g in ALIAS_GROUPS if k in {_norm(a) for a in g}), None)


def canonical(keyword: str) -> str:
    """The spelling searches use: 'dynamic 365' / 'D365' -> 'Dynamics 365'; unknown keywords
    are kept as typed (trimmed)."""
    group = _group_of(keyword)
    return group[0] if group else re.sub(r"\s+", " ", keyword.strip())


def terms(keyword: str) -> list[str]:
    """Every spelling that counts as the keyword: its alias group, else just the keyword."""
    return list(_group_of(keyword) or [keyword.strip()])


def _term_regex(term: str) -> str:
    words = term.split()
    parts = []
    for w in words:
        if w.lower() in ("dynamics", "dynamic"):
            parts.append("dynamics?")  # 'Dynamic 365' is a common misspelling of 'Dynamics 365'
        else:
            parts.append(re.escape(w))
    body = r"[\s\-]*".join(parts)  # 'D365' / 'D 365', 'Business-Central', line breaks
    # word boundaries only where the term starts/ends with a word character ('F&O' ends in O)
    left = r"(?<![\w])" if re.match(r"\w", term) else ""
    right = r"(?![\w])" if re.search(r"\w$", term) else ""
    return f"{left}{body}{right}"


@lru_cache(maxsize=256)
def pattern(keyword: str) -> re.Pattern[str]:
    alts = sorted({_term_regex(t) for t in terms(keyword) if t.strip()}, key=len, reverse=True)
    return re.compile("|".join(alts), re.I)


def matches(keyword: str, text: str | None) -> str | None:
    """The spelling of `keyword` found in `text` (as written there), or None."""
    if not text or not keyword.strip():
        return None
    m = pattern(keyword).search(text)
    return m.group(0) if m else None


def matched_keywords(keywords: list[str], text: str | None) -> list[str]:
    """The keywords (as given) that `text` mentions, in the given order."""
    return [k for k in keywords if matches(k, text)]


def count(keyword: str, text: str | None) -> int:
    """How many times `text` mentions `keyword` (any alias spelling)."""
    if not text or not keyword.strip():
        return 0
    return len(pattern(keyword).findall(text))


def same_product(a: str, b: str) -> bool:
    """'D365' and 'Dynamics 365' are the same keyword (one alias group)."""
    return canonical(a).lower() == canonical(b).lower()


# --------------------------------------------------------------------------- unstarred keywords
# Starred keywords are searched one by one (a lead must mention at least ONE of them, so they
# are never ANDed into one query). Each unstarred keyword is searched paired with a starred
# one ('Dynamics 365 Business Central'): precise, and its results almost always pass the
# starred check, which still decides what is saved.


def optional_terms(starred: list[str], optional: list[str]) -> list[str]:
    """The unstarred keywords worth searching: trimmed, one per alias group, in the given
    order, leaving out spellings of a starred keyword ('D365' when 'Dynamics 365' is starred)."""
    out: list[str] = []
    for k in (re.sub(r"\s+", " ", k).strip() for k in optional):
        if k and not any(same_product(k, s) for s in [*starred, *out]):
            out.append(k)
    return out


@dataclass(frozen=True)
class Pair:
    starred: str  # as the user typed it
    optional: str  # as the user typed it

    @property
    def query(self) -> str:
        """Both canonical spellings: 'Dynamics 365 Business Central'. When the unstarred one
        already contains the starred one ('Dynamics 365 Sales'), it is used alone."""
        s, o = canonical(self.starred), canonical(self.optional)
        return o if s.lower() in o.lower() else f"{s} {o}"


def pairs(starred: list[str], optional: list[str], limit: int | None = None) -> list[Pair]:
    """Each unstarred keyword with each starred one, starred-major: every unstarred keyword is
    paired with the first starred keyword before any is paired with the second, so a `limit`
    cuts repeats first. Spellings of one keyword are searched once."""
    stars: list[str] = []
    for s in (s.strip() for s in starred):
        if s and not any(same_product(s, x) for x in stars):
            stars.append(s)
    out: list[Pair] = []
    seen: set[str] = set()
    for s in stars:
        for o in optional_terms(stars, optional):
            p = Pair(s, o)
            if p.query.lower() not in seen:
                seen.add(p.query.lower())
                out.append(p)
    return out if limit is None else out[: max(limit, 0)]


def evidence(keyword: str, text: str | None, width: int = 220) -> str | None:
    """The sentence (or a window of text) around the first mention of `keyword`."""
    if not text:
        return None
    m = pattern(keyword).search(text)
    if not m:
        return None
    start = max(text.rfind(".", 0, m.start()), text.rfind("\n", 0, m.start())) + 1
    end_candidates = [i for i in (text.find(".", m.end()), text.find("\n", m.end())) if i != -1]
    end = min(end_candidates) + 1 if end_candidates else len(text)
    if end - start > width:  # very long sentence: centre a window on the match
        start = max(m.start() - width // 2, 0)
        end = min(start + width, len(text))
    return re.sub(r"\s+", " ", text[start:end]).strip()
