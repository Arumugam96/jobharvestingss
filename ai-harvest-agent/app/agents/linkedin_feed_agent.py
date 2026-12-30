"""
LinkedIn Feed Prospect Agent: turns LinkedIn posts into PROSPECT COMPANIES for
SightSpectrum, an IT staffing / recruitment vendor — direct clients and GCCs
(never staffing firms) that could partner with us because they have a high or
immediate hiring need.

What this agent keeps
─────────────────────
Posts by (or about) the hiring company itself — a direct client or a GCC (global
capability / captive centre); the LLM decides keep vs drop and labels which:
  • urgent_direct_hiring (hot lead): the company is hiring IT people with a high
    or immediate need — urgent / immediate joiners, many positions, bulk or
    drive hiring, a new team or centre being built.
  • direct_hiring (warm lead): the company has a routine IT opening.
  • vendor_registration: the company is empanelling / onboarding staffing or
    recruitment vendors or partners.
  • vendor_requirement: the company shares a contract / C2C / C2H / third-party
    requirement for vendors or partners to fill.
The two vendor asks are kept only with LINKEDIN_FEED_KEEP_VENDOR_ASKS=true (default
off: IT hiring posts only; vendor asks are recorded as "dropped_vendor_ask").
LINKEDIN_FEED_KEEP_ALL (default on) — every IT post is stored: it is classified AND
extracted by the LLM, whatever the decision. Non-IT posts are still dropped: the LLM
says it_relevance=false, or the post has no IT term at all (no LLM call is spent on
it; an unjudged post is kept only if it has one). A post the pipeline would drop is
stored "flagged" (passed_filter=false) with why in scraped_jobs.filter_reason, and
every row carries the LLM's decision (keep/drop, category, confidence, urgency,
reason) in filter_reason too, so an admin can check it, then assign or delete the
lead. Posts the LLM never judged (call cap reached, LLM down, an error) are stored
unprocessed with the post text, author and URL only — never invented details.

With LINKEDIN_FEED_KEEP_ALL off, these are dropped (reason only in feed_diag.json):
posts without vendor/hiring keywords, job seekers,
commentary and ads, staffing firms' bench / hotlist marketing, empty extractions.

Small companies (up to 200 employees, the UI's "Small" tier) are never stored,
whatever the post says and whatever LINKEDIN_FEED_KEEP_ALL is. Unknown size is kept.

Repeats: a post already stored by an earlier run (same post URL, or same author and
text when LinkedIn gives no URL or a new one) is skipped before any LLM call.

Staffing / recruitment firms (company-size rule, _drop_staffing_companies): a post
by a staffing firm that otherwise passes every classifier gate is extracted and
judged AFTER company enrichment has looked up its size —
  • above 500 employees → kept as a normal lead;
  • size unknown        → kept, flagged;
  • 500 or fewer        → dropped.
Leads whose fate depends on a size rule are not saved incrementally; the route's
final replace_run_jobs reconcile writes them, so a dropped one is never stored.

Where it reads posts (the `mode` argument)
──────────────────────────────────────────
  • "feed":   the authenticated Home Feed (/feed/), scrolled.
  • "search": LinkedIn post search (/search/results/content/) for each configured
              vendor phrase, sorted by latest. The Home Feed is ranked and changes
              on every load, so vendor posts are rare there; search finds them.
  • "both":   feed first, then search (default when search is enabled).
Posts are de-duplicated across all of these by their activity URN.

How it reads a page (mirrors what a person or a browsing assistant does)
────────────────────────────────────────────────────────────────────────
  • Finds each post by LinkedIn's "Feed post" accessibility heading, falling back
    to activity-URN containers, then to large list items. Hashed CSS class names
    are only used as optional hints.
  • Clicks every "…more" so the full post text is read.
  • Records the author (from the first profile/company link, skipping "X likes
    this" lines), the post's outbound links (registration forms, lnkd.in) and
    whether the post is promoted. Promoted posts are kept: a company paying to
    promote "vendor registration open" is a lead.
  • If no post element matches at all, splits the page's text on the "Feed post"
    headings so a LinkedIn layout change can't silently yield 0 posts.

Pipeline: keyword pre-filter → LLM classify → LLM extract → staffing-firm check →
validate + score → company details → staffing-industry check.
A failed LLM call is retried; the run stops only after several consecutive
failures (one malformed reply no longer ends the run).

Security / integrity contract (identical to the other LinkedIn agents)
──────────────────────────────────────────────────────────────────────
• Reuses the authenticated session (session file / persistent Chrome profile).
• NO login automation. Auth is verified by the `li_at` cookie. When it is absent
  on a headed run, the browser waits on LinkedIn's login page for up to 5 minutes
  (a "login needed" banner opens the Live Browser) so a person can log in; the
  session is then saved and the run continues. Headless runs, or a wait that
  times out, raise FeedAuthError and the caller points at
  POST /linkedin-setup-session.
• The LLM NEVER fabricates contact/company info: email, phone and registration
  link are kept only when they appear verbatim in the post (or its links).
• Only publicly-visible post content is stored.
"""
from __future__ import annotations

import asyncio
import re
from html import escape as html_escape
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from urllib.parse import quote, urlencode

import structlog

from app.config import Settings, get_settings
from app.core.contact_grounding import ground_email, ground_phone
from app.core.contact_normalize import normalize_email, normalize_phone
from app.core import feed_status as fs
from app.core.dependencies import get_llm_service
from app.core.text_formatting import description_text_to_html, sanitize_description_html
from app.core.exceptions import LLMUnavailableError
from app.models.harvest_run import LlmCallType
from app.services import run_guard
from app.services.feed_tenant_classifier import normalize_market
from app.agents.linkedin_agent import (
    _LI_COMPANY_SLUG_RE,
    _clean,
    _delay,
    _infer_work_mode,
    _llm_extract_company_fields,
    _resolve_company_url_from_links,
    _resolve_posted_date,
    _scrape_linkedin_company_card_text,
    _wait_for_page_text_stable,
)
from app.core.company_size import band_to_tier, normalize_company_size, parse_company_size_band
from app.core.location import parse_location
from app.agents.linkedin_lead_agent import _clean_mailto
from app.agents.prospect_intelligence_agent import _HIRING_DOMAIN_MAP, _classify_hiring_domain

if TYPE_CHECKING:
    from playwright.async_api import Page

    from app.services.llm_service import LLMService

logger = structlog.get_logger(__name__)

FEED_URL = "https://www.linkedin.com/feed/"
SEARCH_URL = "https://www.linkedin.com/search/results/content/"
_GATED_PATHS = ("/login", "/checkpoint", "/challenge", "/authwall", "/uas/")
LOGIN_URL = "https://www.linkedin.com/login"

# Manual-login wait: when the session is missing/expired on a headed run, keep the
# browser on LinkedIn's login page this long (polling every _LOGIN_POLL_S) so a
# person can log in through the Live Browser; the run then continues by itself.
_LOGIN_WAIT_S = 300
_LOGIN_POLL_S = 2

# Run modes accepted by harvest(): where posts are read from.
MODE_FEED, MODE_SEARCH, MODE_BOTH = "feed", "search", "both"
MODES = (MODE_FEED, MODE_SEARCH, MODE_BOTH)
_DATE_POSTED_VALUES = ("past-24h", "past-week", "past-month")

# Batch size for the incremental-persistence callback: flush finalized leads to
# the DB every N so the frontend's live "leads saved" counter ticks steadily and
# a mid-run crash keeps what was already extracted.
_PERSIST_BATCH = 5

# Staffing / recruitment firms are competitors. True = drop every one (classifier
# and extraction stages). False = KEEP a staffing firm whose company size is above
# 500 employees (decided in _drop_staffing_companies, after company enrichment has
# filled the size); one whose size is unknown is kept flagged for review, and one
# with ≤ 500 employees is dropped.
_DROP_ALL_STAFFING_FIRMS = False
_STAFFING_KEEP_MIN_EMPLOYEES = 501   # band lower bound ≥ 501 ⇔ "above 500"

# Why a post the LLM judged would have been dropped (review reason prefix).
_DROP_LABELS = {
    "classified_not_prospect": "LLM rejected the post",
    "dropped_vendor_ask":      "vendor ask (LINKEDIN_FEED_KEEP_VENDOR_ASKS is off)",
}

# Max chars of a single post's text handed to the LLM.
_POST_TEXT_MAX_CHARS = 6_000

# LLM resilience: retry a failed call this many times (with backoff); stop the
# whole run only after this many consecutive failures.
_LLM_POST_RETRIES = 1
_LLM_RETRY_BACKOFF_S = 5.0
_LLM_FAILURE_STREAK_ABORT = 3

# Categories the classifier may assign. Only the keeper categories become leads;
# the rest name why a post was dropped, for the audit trail.
_FEED_CATEGORIES = (
    "urgent_direct_hiring", "vendor_registration", "vendor_requirement",
    "direct_hiring", "staffing_firm_post", "vendor_marketing", "job_seeker",
    "hiring_trends", "ad_promo", "company_promo", "repost_no_info",
    "non_staffing_vendor", "irrelevant", "other",
)
_KEEPER_CATEGORIES = ("urgent_direct_hiring", "vendor_registration", "vendor_requirement")
_VENDOR_ASK_CATEGORIES = ("vendor_registration", "vendor_requirement")
_URGENCY_LEVELS = ("high", "normal", "none")
# review_status definitions for the classifier prompt ("hot_lead = …; warm_lead = …").
_STATUS_PROMPT = "; ".join(f"{k} = {v}" for k, v in fs.LLM_STATUS_DEFINITIONS.items())

# requester_type (LLM) → scraped_jobs.hiring_entity (existing vocabulary).
_HIRING_ENTITY_MAP = {
    "end_client": "Direct Client", "gcc": "GCC", "staffing_firm": "Staffing Firm",
}
_REQUESTER_TYPES = tuple(_HIRING_ENTITY_MAP)


def _term_re(terms: set[str] | tuple[str, ...]) -> re.Pattern[str]:
    """Case-insensitive alternation of `terms`, matched on word boundaries so short
    tokens (e.g. "ai", "msp", "rfp") can't match inside longer words."""
    return re.compile(
        r"(?<![a-z0-9])(?:"
        + "|".join(sorted((re.escape(t) for t in terms if t), key=len, reverse=True))
        + r")(?![a-z0-9])",
        re.IGNORECASE,
    )


# Vendor-intent phrases strong enough to make a post a candidate on their own.
_VENDOR_STRONG_TERMS = (
    "vendor", "vendors", "vendor partner", "vendor partners", "vendor onboarding",
    "vendor registration", "empanel", "empanelment", "empanelled", "empaneled",
    "empanelling", "c2c", "corp to corp", "corp-to-corp", "c2h", "contract to hire",
    "contract-to-hire", "third party", "third-party", "3rd party",
    "staffing partner", "staffing partners", "recruitment partner", "recruitment partners",
    "hiring partner", "hiring partners", "talent partner", "talent partners",
    "implementation partner", "implementation partners", "delivery partner",
    "delivery partners", "prime vendor", "subcontract", "sub-contract", "subcontracting",
    "sub vendor", "sub-vendor", "subvendor", "supplier registration", "supplier onboarding",
    "staffing agency", "staffing agencies", "recruitment agency", "recruitment agencies",
    "placement agency", "placement agencies", "recruitment firms", "staffing firms",
    "staffing companies", "consultancies", "staff augmentation", "outsourcing partner",
    "rfp", "rfq", "rfi", "msp",
)
# Weaker phrases: a candidate only together with an IT term.
_VENDOR_WEAK_TERMS = (
    "contract", "contractual", "freelance", "requirement", "requirements",
    "share profiles", "share resumes", "share your profiles", "send profiles",
    "submit profiles", "profiles", "partner", "partners", "partnership", "agency",
    "agencies", "consultants", "consulting firms", "bench", "hotlist",
)
_VENDOR_STRONG_RE = _term_re(_VENDOR_STRONG_TERMS)
_VENDOR_WEAK_RE = _term_re(_VENDOR_WEAK_TERMS)

# High / immediate hiring-need phrases: a candidate together with an IT term (a
# company urgently hiring IT people directly is a staffing prospect).
_URGENCY_TERMS = (
    "urgent", "urgently", "urgent hiring", "urgent requirement", "immediate",
    "immediately", "immediate joiner", "immediate joiners", "immediate joining",
    "joining immediately", "early joiners", "asap", "notice period", "serving notice",
    "multiple openings", "multiple positions", "multiple roles", "bulk hiring",
    "mass hiring", "hiring drive", "walk-in", "walk in drive", "hiring spree",
    "openings", "positions open", "positions", "vacancies", "we are hiring",
    "we're hiring", "hiring now", "actively hiring", "scaling our team",
    "scaling the team", "expanding our team", "growing our team", "building a team",
    "building our team", "new team", "new office", "new centre", "new center",
    "ramp up", "ramp-up", "headcount",
)
_URGENCY_RE = _term_re(_URGENCY_TERMS)

# IT / technology terminology, flattened from the hiring-domain keyword map plus
# generic role words. Word-boundary matched (see _term_re).
_IT_TERMS: set[str] = {
    kw.strip() for kws, _domain in _HIRING_DOMAIN_MAP for kw in kws if kw.strip()
} | {
    "developer", "developers", "engineer", "engineers", "software", "programming",
    "programmer", "coding", "full stack", "fullstack", "backend", "back-end", "frontend",
    "front-end", "web developer", "data engineer", "data scientist", "devops", "sdet",
    "tester", "python", "java", "javascript", "typescript", "react", "angular", "node",
    ".net", "c#", "golang", "kubernetes", "aws", "azure", "gcp", "sql", "sap", "salesforce",
    "servicenow", "oracle", "machine learning", "ai/ml", "ml engineer", "cloud",
    "cybersecurity", "it", "it services", "it staffing", "it recruitment", "tech hiring",
    "software engineer", "sre", "qa engineer", "technology", "tech",
}
_IT_TERM_RE = _term_re(_IT_TERMS)

StatusCallback = Callable[[str], Awaitable[None]]
BatchCallback = Callable[[list["FeedLead"]], Awaitable[None]]


# ══════════════════════════════════════════════════════════════════════════════
# Types
# ══════════════════════════════════════════════════════════════════════════════

class FeedAuthError(RuntimeError):
    """Raised when LinkedIn can't be reached as an authenticated user (no li_at
    cookie). The caller surfaces an action_required hint pointing at
    POST /linkedin-setup-session."""


class FeedBrowserClosedError(RuntimeError):
    """Raised when the browser / tab / context went away mid-run (window closed in
    the Live Browser, Chrome crash, OOM). NOT an auth problem: posts already
    collected are still processed and saved."""


_BROWSER_CLOSED_MARKERS = (
    "target page, context or browser has been closed",
    "target closed",
    "browser has been closed",
    "context has been closed",
    "page has been closed",
    "browser has disconnected",
    "connection closed",
)


def _is_browser_closed_error(exc: BaseException) -> bool:
    """True when a Playwright error means the page/context/browser is gone."""
    if isinstance(exc, FeedBrowserClosedError):
        return True
    msg = str(exc).lower()
    return any(m in msg for m in _BROWSER_CLOSED_MARKERS)


def _safe_url(page: Any) -> str:
    """page.url for logging; never raises (the page may already be closed)."""
    try:
        return str(page.url)[:120]
    except Exception:
        return "?"


def _page_closed(page: Any) -> bool | None:
    """page.is_closed() for logging; None when it can't be determined."""
    try:
        return bool(page.is_closed())
    except Exception:
        return None


def _post_text_to_html(text: str) -> str:
    """Plain post text → escaped HTML that keeps the author's line breaks: blank
    lines split paragraphs, single newlines become <br> (bullets → <ul> via
    description_text_to_html would reflow casual posts, so it isn't used here)."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", (text or "").replace("\r", ""))]
    return "".join(
        "<p>" + "<br>".join(html_escape(line.strip()) for line in p.split("\n")) + "</p>"
        for p in paras if p
    )


def _build_description_html(
    *, summary: str, details: list[tuple[str, str]], skills: list[str],
    post_html: str, post_text: str,
) -> str:
    """Rich job_description_html for a feed lead, in the same sanitized subset the
    LinkedIn Jobs agent stores: the LLM's requirement summary, a "Key details"
    list, skills, then the ORIGINAL post — its own DOM markup when captured
    (line breaks, links, hashtags), else its text with line breaks kept."""
    parts: list[str] = []
    if summary:
        parts.append(description_text_to_html(summary))
    rows = []
    for label, value in details:
        if not value:
            continue
        if label == "Registration link" and re.match(r"^https?://", value, re.I):
            v = f'<a href="{html_escape(value, quote=True)}">{html_escape(value)}</a>'
        else:
            v = html_escape(value)
        rows.append(f"<li><strong>{html_escape(label)}:</strong> {v}</li>")
    if rows:
        parts.append("<h3>Key details</h3><ul>" + "".join(rows) + "</ul>")
    if skills:
        parts.append("<h3>Skills</h3><p>" + html_escape(", ".join(skills)) + "</p>")
    post = sanitize_description_html(post_html) if post_html else ""
    if not post:
        post = _post_text_to_html(post_text)
    if post:
        parts.append("<h3>Original post</h3>" + post)
    return sanitize_description_html("".join(parts)) if parts else ""


@dataclass
class FeedLead:
    """One validated prospect-company lead extracted from a LinkedIn post."""
    # ── Opportunity ───────────────────────────────────────────────────────────
    job_title:        str = ""             # roles needed, or a generic opportunity label
    company:          str = ""             # the hiring company (staffing firm only via the size rule)
    location:         str = ""
    salary:           str = ""             # rate / budget, only if stated
    employment_type:  str = ""             # engagement model: C2C, C2H, Contract, Empanelment…
    work_mode:        str = "not_specified"
    skills:           list[str] = field(default_factory=list)
    description:      str = ""
    description_html: str = ""             # sanitized rich HTML (summary + details + original post)
    posted_date:      str = ""             # YYYY-MM-DD (resolved in Python) or ""
    domain:           str = "IT"           # IT sub-domain (display only)
    opportunity_type: str = ""             # urgent_direct_hiring | vendor_registration | vendor_requirement
    requester_type:   str = "unknown"      # end_client | gcc | staffing_firm | unknown
    hiring_urgency:   str = ""             # high | normal | none (classifier)
    urgency_evidence: str = ""             # the post's own words showing the need
    how_to_engage:    str = ""
    registration_link: str = ""            # only if verbatim in the post / its links
    # ── Poster info ───────────────────────────────────────────────────────────
    recruiter_name:        str = ""
    recruiter_title:       str = ""
    recruiter_company:     str = ""
    recruiter_profile_url: str = ""
    recruiter_email:       str = ""        # only if verbatim in the post
    recruiter_phone:       str = ""        # only if verbatim in the post
    # ── Hiring company details ────────────────────────────────────────────────
    # LLM (only if stated in the post) first; gaps filled after extraction by
    # _enrich_lead_companies (cache → LinkedIn About page → Apollo) when
    # LINKEDIN_FEED_COMPANY_ENRICHMENT is on. Never guessed.
    company_linkedin_url: str = ""         # https://www.linkedin.com/company/<slug>/ (grounded in the post's links)
    company_size:         str = ""         # canonical "<band> employees"
    company_country:      str = ""         # company HQ, not the job location
    company_state:        str = ""
    company_industry:     str = ""
    # ── Provenance / meta ─────────────────────────────────────────────────────
    post_url:        str = ""              # post permalink (from URN)
    post_urn:        str = ""
    is_repost:       bool = False
    is_promoted:     bool = False
    found_via:       list[str] = field(default_factory=list)  # "feed" / "search: <query>"
    category:        str = ""
    lead_confidence: float = 0.0
    # Client market judged by the extraction LLM's "tenant_id" (client_us → "US",
    # client_in → "IN", else "unknown"). It decides the row's tenant in
    # app/services/feed_tenant_classifier.py; phone/location are only the fallback.
    market:          str = "unknown"
    # Why this lead's company looks like a staffing / recruitment firm ("" = it
    # doesn't): set in _process_posts, judged by _drop_staffing_companies.
    staffing_signal: str = ""
    # Set when the pipeline would drop the lead but it is kept for a manual check
    # (LINKEDIN_FEED_KEEP_ALL) → passed_filter=false ("Flagged" in the UI).
    review_reason:   str = ""
    # The LLM classifier's decision in words ("LLM keep · urgent_direct_hiring ·
    # confidence 0.90 · …: reason"); stored on every row in filter_reason.
    llm_decision:    str = ""
    # Review status (app/core/feed_status.py): the classifier LLM's review_status
    # (hot_lead, warm_lead, …) or one set by code (not_processed, staffing_small, …).
    feed_status:     str = ""

    def to_scraped_job_dict(self) -> dict[str, Any]:
        """Map onto ScrapedJobORM's canonical dict shape (see
        HarvestRunService.bulk_insert_scraped_jobs). source="LinkedIn Feed"
        distinguishes these rows from LinkedIn Jobs / Naukri / Dice. String fields
        are capped at their column sizes so a long LLM value can't fail the insert."""
        return {
            "source":                 "LinkedIn Feed",
            "job_title":              self.job_title[:500],
            "company":                self.company[:500],
            "location":               self.location[:500],
            "salary":                 self.salary,
            "experience":             "",
            "posted_date":            self.posted_date[:100],
            "job_url":                self.post_url,
            "job_description":        self.description,
            "job_description_html":   self.description_html,
            "skills":                 self.skills,
            "work_mode":              self.work_mode,
            "company_url":            self.company_linkedin_url[:500],
            "company_size":           self.company_size[:100],
            "company_country":        self.company_country[:100],
            "company_state":          self.company_state[:100],
            "employment_type":        self.employment_type[:100],
            "job_type":               self.opportunity_type,
            "domain":                 (self.domain or "IT")[:50],
            "hiring_entity":          _HIRING_ENTITY_MAP.get(self.requester_type, "Ambiguous"),
            "job_poster_name":        self.recruiter_name or None,
            "job_poster_designation": self.recruiter_title or None,
            "linkedin_profile_url":   self.recruiter_profile_url or None,
            "current_company":        self.recruiter_company or self.company or None,
            "email_id":               self.recruiter_email or None,
            "contact_number":         self.recruiter_phone or None,
            "lead_confidence":        self.lead_confidence,
            "passed_filter":          not self.review_reason,
            # Review reason + the LLM's decision; VARCHAR(255) on Postgres.
            "filter_reason":          " — ".join(
                x for x in (self.review_reason, self.llm_decision) if x)[:255],
            "feed_status":            self.feed_status[:32],
        }


# ══════════════════════════════════════════════════════════════════════════════
# Candidate filter (deterministic, no LLM)
# ══════════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════════
# Posting date (deterministic, no LLM)
# ══════════════════════════════════════════════════════════════════════════════

_URN_ID_RE = re.compile(r"urn:li:(?:activity|ugcPost|share):(\d+)")
_URN_EPOCH_FLOOR = datetime(2010, 1, 1, tzinfo=timezone.utc)

# Feed posts show their age as a bare short form with no "ago" ("3h •", "2d •",
# "1w •", "3mo •", "1yr •"), which linkedin_agent._resolve_posted_date (built for
# the Jobs page's "3 days ago") never matches. On the feed a bare "m" = minutes.
_FEED_AGE_RE = re.compile(
    r"(?<![\w])(?P<num>\d+)\s*(?P<unit>years?|yrs?|y|months?|mos?|weeks?|w|days?|d|"
    r"hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
    re.IGNORECASE,
)


def _date_from_urn(urn: str, harvest_date: datetime) -> str | None:
    """Exact posting date (UTC, YYYY-MM-DD) decoded from a LinkedIn post URN.

    LinkedIn post IDs are snowflake-style: the top 41 bits of the 64-bit ID are
    the creation time in Unix milliseconds (id >> 22). Returns None when the URN
    is missing or the decoded time is implausible (before 2010 / in the future)."""
    m = _URN_ID_RE.search(urn or "")
    if not m:
        return None
    try:
        created = datetime.fromtimestamp((int(m.group(1)) >> 22) / 1000, tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
    if created < _URN_EPOCH_FLOOR or created > harvest_date + timedelta(days=1):
        return None
    return created.strftime("%Y-%m-%d")


def _date_from_feed_age(timestamp: str, harvest_date: datetime) -> str | None:
    """Convert a feed age label ("3h", "2d •", "1w • Edited", "3mo") to YYYY-MM-DD."""
    m = _FEED_AGE_RE.search(timestamp or "")
    if not m:
        return None
    num, unit = int(m.group("num")), m.group("unit").lower()
    if unit.startswith("y"):
        days = num * 365
    elif unit.startswith("mo"):
        days = num * 30
    elif unit.startswith("w"):
        days = num * 7
    elif unit.startswith("d"):
        days = num
    else:  # hours / minutes / seconds → today
        days = 0
    return (harvest_date - timedelta(days=days)).strftime("%Y-%m-%d")


def _resolve_feed_posted_date(raw: dict, text: str, harvest_date: datetime) -> str:
    """Best available posting date for a feed post; never empty, so the date
    filter (which compares YYYY-MM-DD strings) can always see the row.

    Priority: URN-encoded creation time (exact) → the post's age label → a
    relative/absolute phrase in the post text → the harvest date (when seen)."""
    timestamp = _clean(raw.get("timestamp", ""))
    return (
        _date_from_urn(str(raw.get("urn") or ""), harvest_date)
        or _date_from_feed_age(timestamp, harvest_date)
        or _resolve_posted_date(timestamp, harvest_date)
        or _resolve_posted_date(text, harvest_date)
        or harvest_date.strftime("%Y-%m-%d")
    )


def _is_candidate(text: str) -> bool:
    """Cheap first-stage gate: keep a post if it uses a strong vendor phrase, or a
    weaker vendor phrase (contract, requirement, share profiles…) or a hiring-urgency
    phrase (urgent, immediate joiners, multiple openings…) together with an IT term.
    Broad recall: this only removes obviously-irrelevant posts to cut LLM cost;
    the LLM makes the actual keep/drop decision."""
    raw = text or ""
    if len(raw) < 12:
        return False
    if _VENDOR_STRONG_RE.search(raw):
        return True
    return bool(
        (_VENDOR_WEAK_RE.search(raw) or _URGENCY_RE.search(raw)) and _IT_TERM_RE.search(raw)
    )


_ORIGINAL_POST_MARK = "--- Original post ---"
# LinkedIn's own text around a post when only the whole card's text could be read:
# "Feed post <author> <headline> 29m • Edited • Follow …" and "… 12 reactions Like
# Comment Repost Send". Both change between two readings of the same post.
_POST_HEADER_RE = re.compile(
    r"^Feed post\b.{0,600}?\s\d+\s?(?:s|m|h|d|w|mo|yr|y)\s*•(?:\s*Edited\s*•)?"
    r"(?:\s*(?:Follow|Following|Connect|Join|Subscribe)\b)?", re.IGNORECASE)
_POST_FOOTER_RE = re.compile(
    r"(?:\s\d[\d,]*\s+(?:reactions?|comments?|reposts?)\b[\s\d,•·]*)*"
    r"\sLike\s+Comment\s+(?:Repost|Share)\b.*$", re.IGNORECASE)
_MIN_REPEAT_TEXT = 40  # shorter texts are too generic to call two posts the same


def post_text_key(text: str) -> str:
    """Comparison form of a post's text (raw, or a stored feed row's job_description):
    LinkedIn's header / footer removed, words only, lowercase. "" when too short. The
    whole text counts, so two openings sharing the same intro stay different posts."""
    body = _clean((text or "").split(_ORIGINAL_POST_MARK)[-1])[:_POST_TEXT_MAX_CHARS]
    body = _POST_FOOTER_RE.sub("", _POST_HEADER_RE.sub("", body))
    key = " ".join(re.findall(r"\w+", body.lower()))
    return key if len(key) >= _MIN_REPEAT_TEXT else ""


def _author_key(name: str) -> str:
    return _clean(name or "").lower()


def _search_url(query: str, date_posted: str = "") -> str:
    """LinkedIn post-search URL for `query`, newest first, optionally limited to a
    date window (past-24h / past-week / past-month; anything else = any time)."""
    params = {"keywords": query, "origin": "FACETED_SEARCH", "sortBy": '"date_posted"'}
    if date_posted in _DATE_POSTED_VALUES:
        params["datePosted"] = f'"{date_posted}"'
    return f"{SEARCH_URL}?{urlencode(params, quote_via=quote)}"


def _url_key(url: str) -> str:
    """Comparison form of a URL: no scheme, no www., no trailing slash, lowercase."""
    u = re.sub(r"^https?://", "", (url or "").strip().lower())
    return re.sub(r"^www\.", "", u).rstrip("/")


def _ground_link(link: str | None, links: list[str], text: str) -> str:
    """Keep an LLM-returned link only if it is one of the post's own links or is
    written in the post text. Returns the grounded URL or ""."""
    link = (link or "").strip()
    if not link or not re.match(r"^(https?://)?[\w.-]+\.[a-z]{2,}(/\S*)?$", link, re.I):
        return ""
    key = _url_key(link)
    for candidate in links:
        if _url_key(candidate) == key:
            return candidate
    if key and key in (text or "").lower():
        return link if link.lower().startswith("http") else f"https://{link}"
    return ""


# ══════════════════════════════════════════════════════════════════════════════
# Hiring-company details (deterministic, no LLM)
# ══════════════════════════════════════════════════════════════════════════════

# Fields that make up a lead's company details, in FeedLead / CompanyORM naming.
_COMPANY_FIELDS = ("company_size", "company_country", "company_state", "company_industry")


def _company_slug(url: str) -> str:
    """Lower-cased slug of a linkedin.com/company/<slug> URL, or ""."""
    if "linkedin.com" not in (url or "").lower():
        return ""
    m = _LI_COMPANY_SLUG_RE.search(url or "")
    return m.group(1).strip().lower() if m else ""


def _canonical_company_url(slug: str) -> str:
    return f"https://www.linkedin.com/company/{slug}/" if slug else ""


def _company_links(raw: dict) -> list[dict]:
    """The post's LinkedIn company-page candidates ({text, href}) from the DOM."""
    out = []
    for c in raw.get("company_links") or []:
        if isinstance(c, dict) and _company_slug(str(c.get("href") or "")):
            out.append({"text": str(c.get("text") or ""), "href": str(c.get("href") or "")})
    return out


def _company_links_block(raw: dict) -> str:
    """The company-page candidates as prompt lines ("Name — URL")."""
    links = _company_links(raw)
    return "\n".join(f"{c['text']} — {c['href']}" for c in links) if links else "(none)"


def _ground_company_url(llm_url: str, company: str, raw: dict) -> str:
    """The hiring company's LinkedIn page, only ever one linked in the post: the
    LLM's pick when it is one of the post's company links, else a name match
    against those links' text. Returned canonical (…/company/<slug>/) or ""."""
    links = _company_links(raw)
    if not links:
        return ""
    slugs = {_company_slug(c["href"]) for c in links}
    picked = _company_slug(llm_url)
    if picked and picked in slugs:
        return _canonical_company_url(picked)
    if company:
        return _canonical_company_url(
            _company_slug(_resolve_company_url_from_links(company, links))
        )
    return ""


def _company_size_band(raw: str) -> str:
    """A stated headcount mapped to the canonical "<band> employees" form, or ""
    when it doesn't parse as an employee range (never guessed)."""
    raw = (raw or "").strip()
    if not raw:
        return ""
    band = parse_company_size_band(raw)
    if band:
        return band
    norm = normalize_company_size(raw)
    return f"{norm} employees" if norm else ""


# ══════════════════════════════════════════════════════════════════════════════
# In-browser post collection
# ══════════════════════════════════════════════════════════════════════════════

# Click every "…more" / "see more" toggle inside <main> so the full post text is in
# the DOM before it is read. Comment / result "show more" buttons are skipped.
_EXPAND_JS = r"""() => {
    let n = 0;
    const root = document.querySelector('main') || document.body;
    for (const b of root.querySelectorAll('button, [role="button"]')) {
        const t = ((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')).trim().toLowerCase();
        if (!(/(…|\.\.\.)\s*(see )?more\b/.test(t) || /^see more\b/.test(t))) continue;
        if (/comment|repl|result|jobs/.test(t)) continue;
        if (b.getAttribute('aria-expanded') === 'true') continue;
        try { b.click(); n++; } catch (e) { /* ignore */ }
        if (n >= 40) break;
    }
    return n;
}"""

# Enumerate post containers, most-stable signal first:
#   1. LinkedIn's accessibility heading "Feed post" that every post carries
#      (present on the Home Feed in both the old and the hashed-class DOM);
#   2. containers carrying the activity URN (old DOM, search results);
#   3. large list items inside <main> (last resort, e.g. search-result cards).
# For each post we return raw fields; Python does dedup + parsing.
_COLLECT_POSTS_JS = r"""() => {
    const SEL = 'div.feed-shared-update-v2, '
        + 'div[data-urn*="urn:li:activity"], div[data-id*="urn:li:activity"], '
        + 'div[data-urn*="urn:li:ugcPost"], div[data-id*="urn:li:ugcPost"], '
        + 'div[data-urn*="urn:li:share"], div[data-id*="urn:li:share"]';
    const URN_RE = /urn:li:(?:activity|ugcPost|share):\d+/;
    const URN_ENC_RE = /urn%3Ali%3A(?:activity|ugcPost|share)%3A\d+/;
    const SOCIAL_RE = /\b(likes|loves|celebrates|supports|finds|commented|reposted|follows|followed by|reacted)\b/i;

    function pickText(root, sels) {
        for (const s of sels) {
            const el = root.querySelector(s);
            if (el && el.textContent && el.textContent.trim()) return el.textContent.trim();
        }
        return '';
    }
    // Inner HTML of the first non-empty match — the post body's own markup
    // (line breaks, links, hashtags), sanitized server-side like the LinkedIn
    // Jobs agent's job_description_html.
    function pickHtml(root, sels) {
        for (const s of sels) {
            const el = root.querySelector(s);
            if (el && el.textContent && el.textContent.trim()) return el.innerHTML || '';
        }
        return '';
    }
    function outermost(arr) {
        return arr.filter(el => !arr.some(o => o !== el && o.contains(el)));
    }

    let strategy = 'heading';
    let found = [];
    for (const h of document.querySelectorAll('h2, h3')) {
        if (!/^feed post\b/i.test((h.textContent || '').trim())) continue;
        const c = h.closest(SEL) || h.closest('[role="listitem"], article, [role="article"]') || h.parentElement;
        if (c && !found.includes(c)) found.push(c);
    }
    if (!found.length) {
        strategy = 'urn';
        found = outermost(Array.from(document.querySelectorAll(SEL)));
    }
    if (!found.length) {
        strategy = 'listitem';
        found = outermost(Array.from(document.querySelectorAll(
            'main [role="listitem"], main li, main article'
        )).filter(el => (el.innerText || '').trim().length >= 150));
    }

    const out = [];
    for (const el of found) {
        try {
            const fullText = (el.innerText || el.textContent || '').trim();
            if (fullText.length < 40) continue;

            // Activity URN: own attribute → descendant → ancestor → anywhere in the HTML.
            let urn = el.getAttribute('data-urn') || el.getAttribute('data-id') || '';
            if (!URN_RE.test(urn)) {
                const inner = el.querySelector('[data-urn*="urn:li:"], [data-id*="urn:li:"]');
                urn = inner ? (inner.getAttribute('data-urn') || inner.getAttribute('data-id') || '') : '';
            }
            if (!URN_RE.test(urn) && el.parentElement) {
                const anc = el.parentElement.closest('[data-urn*="urn:li:"], [data-id*="urn:li:"]');
                if (anc) urn = anc.getAttribute('data-urn') || anc.getAttribute('data-id') || '';
            }
            let m = URN_RE.exec(urn);
            if (!m) {
                const html = (el.outerHTML || '').slice(0, 300000);
                m = URN_RE.exec(html) || URN_ENC_RE.exec(html);
            }
            try { urn = m ? decodeURIComponent(m[0]) : ''; } catch (e) { urn = m ? m[0] : ''; }

            // Author: actor selectors (old DOM), else the first named profile/company
            // link that isn't a "X likes this" social-proof line.
            let authorName = pickText(el, [
                '.update-components-actor__title span[aria-hidden="true"]',
                '.update-components-actor__name span[aria-hidden="true"]',
                '.update-components-actor__name',
                '.update-components-actor__title',
            ]);
            let profileUrl = '';
            const actorLink = el.querySelector('a.update-components-actor__meta-link');
            if (actorLink) profileUrl = actorLink.href || '';
            if (!authorName || !profileUrl) {
                for (const a of el.querySelectorAll('a[href*="/in/"], a[href*="/company/"]')) {
                    const name = (a.innerText || '').trim().split('\n')[0].trim();
                    if (!name || name.length > 80) continue;
                    const ctx = ((a.parentElement && a.parentElement.innerText) || '').slice(0, 200);
                    if (SOCIAL_RE.test(ctx) && !ctx.includes('•')) continue;
                    if (!authorName) authorName = name;
                    if (!profileUrl) profileUrl = a.href || '';
                    break;
                }
            }

            const headline = pickText(el, [
                '.update-components-actor__description',
                '.update-components-actor__subtitle',
            ]);

            let timestamp = pickText(el, [
                '.update-components-actor__sub-description span[aria-hidden="true"]',
                '.update-components-actor__sub-description',
                'time',
            ]);
            if (!timestamp) {
                const tm = /(?:^|\s)(\d+\s?(?:s|m|h|d|w|mo|yr|y))\s*•/.exec(fullText.slice(0, 600));
                if (tm) timestamp = tm[1];
            }

            let text = pickText(el, [
                '.update-components-text',
                '.feed-shared-update-v2__description',
                '.feed-shared-inline-show-more-text',
                '[data-test-id="main-feed-activity-card__commentary"]',
                'span.break-words',
            ]);
            let textHtml = text && text.length >= 20 ? pickHtml(el, [
                '.update-components-text',
                '.feed-shared-update-v2__description',
                '.feed-shared-inline-show-more-text',
                '[data-test-id="main-feed-activity-card__commentary"]',
                'span.break-words',
            ]) : '';
            if (!text || text.length < 20) text = fullText;

            const head = fullText.slice(0, 400);
            const header = el.querySelector('.update-components-header, .update-components-actor__supplementary-actor-info');
            const headerTxt = header ? (header.textContent || '').toLowerCase() : '';
            const isRepost = headerTxt.includes('repost') || headerTxt.includes('reshare') || /reposted this/i.test(head);
            const isPromoted = /\bPromoted\b/.test(head);

            // Outbound links (registration forms, lnkd.in…). LinkedIn's /redir/
            // wrapper is unwrapped; other linkedin.com links are skipped except forms/events.
            const links = [];
            for (const a of el.querySelectorAll('a[href]')) {
                let h = a.href || '';
                if (!/^https?:/i.test(h)) continue;
                let u;
                try { u = new URL(h); } catch (e) { continue; }
                const host = u.hostname.toLowerCase();
                const isLi = host === 'linkedin.com' || host.endsWith('.linkedin.com');
                if (isLi && u.pathname.startsWith('/redir/')) {
                    const target = u.searchParams.get('url');
                    if (!target) continue;
                    h = target;
                } else if (isLi && !/^\/(forms|events)\//.test(u.pathname)) {
                    continue;
                }
                if (!links.includes(h)) links.push(h);
                if (links.length >= 10) break;
            }

            // LinkedIn company pages linked in the post (author, @mentions, reshared
            // company), as {text, href} candidates for the hiring company's page.
            const companyLinks = [];
            for (const a of el.querySelectorAll('a[href*="/company/"]')) {
                const href = (a.href || '').split('?')[0].split('#')[0];
                if (!/linkedin\.com\/company\/[^\/]+/i.test(href)) continue;
                const name = ((a.innerText || '').trim().split('\n')[0].trim())
                    || (a.getAttribute('aria-label') || '').trim();
                if (!name || name.length > 120) continue;
                const ctx = ((a.parentElement && a.parentElement.innerText) || '').slice(0, 200);
                if (SOCIAL_RE.test(ctx) && !ctx.includes('•')) continue;
                if (companyLinks.some(c => c.href === href)) continue;
                companyLinks.push({ text: name, href: href });
                if (companyLinks.length >= 8) break;
            }

            const mailto = el.querySelector('a[href^="mailto:"]');
            var mailtoEmail = mailto
                ? (mailto.href || '').replace(/^mailto:/i, '').split('?')[0].trim() : '';
            try { mailtoEmail = decodeURIComponent(mailtoEmail).trim(); } catch (e) { /* raw */ }

            out.push({
                urn: urn,
                author_name: authorName,
                author_profile_url: profileUrl,
                author_headline: headline,
                timestamp: timestamp,
                text: text,
                full_text: fullText.slice(0, 8000),
                text_html: (textHtml || '').slice(0, 40000),
                is_repost: isRepost,
                is_promoted: isPromoted,
                links: links,
                company_links: companyLinks,
                mailto: mailtoEmail,
            });
        } catch (e) { /* skip malformed post */ }
    }
    return { count: found.length, strategy: strategy, posts: out };
}"""

# Last-resort reader: split <main>'s visible text on the "Feed post" headings.
# Used only when no post element matched at all, so a layout change degrades to
# plain-text posts (no URN / author link) instead of 0 posts.
_PAGE_TEXT_JS = r"""() => {
    const main = document.querySelector('main') || document.body;
    const txt = (main.innerText || '');
    const parts = txt.split(/\n\s*Feed post(?: number \d+)?\s*\n/i).slice(1);
    return parts.map(p => p.trim()).filter(p => p.length >= 60).slice(0, 60);
}"""

# Scroll nudges + "Show more results" for search pages. Returns nothing.
_SCROLL_JS = r"""() => {
    const scroller = document.scrollingElement || document.documentElement;
    scroller.scrollTo(0, scroller.scrollHeight);
    const posts = document.querySelectorAll(
        'div.feed-shared-update-v2, div[data-urn*="urn:li:activity"], div[data-id*="urn:li:activity"], main [role="listitem"], main li'
    );
    if (posts.length) posts[posts.length - 1].scrollIntoView({block: 'end'});
    window.dispatchEvent(new Event('scroll'));
    for (const b of document.querySelectorAll('main button')) {
        if (/^show more results$/i.test((b.innerText || '').trim())) { try { b.click(); } catch (e) {} break; }
    }
}"""


# ══════════════════════════════════════════════════════════════════════════════
# Agent
# ══════════════════════════════════════════════════════════════════════════════

class LinkedInFeedAgent:
    """
    Harvests prospect-company leads from LinkedIn (Home Feed and/or post search).

    One instance per run. Owns an LLMService whose token usage + per-call audit
    log the caller persists to llm_calls.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        llm_service: "LLMService | None" = None,
    ) -> None:
        """Read the scroll/stop limits, search settings, LLM call cap and confidence
        gate from settings. The harvest start time is fixed here so every relative
        post date in the run resolves against the same reference point."""
        self._settings = settings or get_settings()
        self._llm_service = llm_service or get_llm_service(self._settings)
        self._llm_calls_made = 0
        self._llm_failure_streak = 0
        self._harvest_started_at = datetime.now(timezone.utc)

        s = self._settings
        self._max_posts        = int(s.linkedin_feed_max_posts)
        self._max_scrolls      = int(s.linkedin_feed_max_scrolls)
        self._min_scrolls      = int(s.linkedin_feed_min_scrolls)
        self._scroll_delay_ms  = int(s.linkedin_feed_scroll_delay_ms)
        self._no_new_rounds    = int(s.linkedin_feed_no_new_stop_rounds)
        self._empty_dom_rounds = int(s.linkedin_feed_empty_dom_stop_rounds)
        self._llm_max_calls    = int(s.linkedin_feed_llm_max_calls)
        self._min_confidence   = float(s.linkedin_feed_min_confidence)
        self._keep_vendor_asks = bool(getattr(s, "linkedin_feed_keep_vendor_asks", False))
        self._search_queries   = list(s.linkedin_feed_search_query_list)
        self._search_date      = str(s.linkedin_feed_search_date_posted or "").strip()
        self._search_scrolls   = int(s.linkedin_feed_search_max_scrolls)
        self._search_max_posts = int(s.linkedin_feed_search_max_posts_per_query)
        self._company_enrich   = bool(s.linkedin_feed_company_enrichment)
        self._company_page_max = max(0, int(s.linkedin_feed_company_page_max_visits))
        self._keep_all         = bool(getattr(s, "linkedin_feed_keep_all", True))
        # Post URLs an admin rejected earlier (skip_post_urls): skipped, never stored again.
        self._skip_urls: set[str] = set()
        # Posts already stored by earlier runs (skip_saved_posts), plus this run's own.
        self._saved_urls: set[str] = set()
        self._saved_texts: set[tuple[str, str]] = set()  # (author key, post_text_key)

        # Per-source collection counts ("feed", "search: <q>") for the diagnostic.
        self._source_counts: dict[str, int] = {}

        # Set by harvest(): whether a person can log in through the Live Browser
        # (headed run) and which LinkedIn account's session to save after a login.
        self._headless: bool = True
        self._account:  str  = "1"

        # Set by harvest() when post collection stopped early (browser closed,
        # navigation/auth failure mid-search) but already-collected posts were
        # still processed. "" = collection finished normally. Read by the route.
        self.collection_error: str = ""
        # Why/when the browser went away (page/context close or crash events).
        self._browser_events: list[str] = []

    def default_mode(self) -> str:
        """"both" when post search is enabled in settings, else "feed"."""
        return MODE_BOTH if self._settings.linkedin_feed_search_enabled else MODE_FEED

    def get_token_usage(self) -> dict:
        """LLM token-usage summary for this agent's calls (an empty summary when no LLM service)."""
        if self._llm_service is None:
            from app.services.llm_service import empty_usage_summary
            return empty_usage_summary()
        return self._llm_service.get_usage_summary()

    def get_llm_call_log(self) -> list[dict]:
        """Per-call LLM log from the service ([] when no LLM service is configured)."""
        if self._llm_service is None:
            return []
        return self._llm_service.get_call_log()

    # ── Public entry point ──────────────────────────────────────────────────────

    async def harvest(
        self,
        headless: bool = True,
        slow_mo: int = 0,
        on_status: StatusCallback | None = None,
        on_batch: BatchCallback | None = None,
        mode: str | None = None,
        queries: list[str] | None = None,
    ) -> list[FeedLead]:
        """Read posts from the Home Feed and/or post search (`mode`), then return
        validated prospect-company leads. `queries` (non-empty) replaces the configured
        post-search phrases for this run — the RFP Discovery page's keywords. Raises
        FeedAuthError when the session is not authenticated, ValueError for an unknown mode."""
        mode = mode or self.default_mode()
        if mode not in MODES:
            raise ValueError(f"Unknown LinkedIn feed mode {mode!r}; expected one of {MODES}")
        if queries:
            self._search_queries = list(queries)

        from app.scrapers.browser_manager import BrowserManager, PersistentBrowserManager
        from app.services.config_service import ConfigService
        from app.services.session_manager import SessionManager, account_profile_dir

        _cfg           = ConfigService().load()
        chrome_profile = _cfg.browser.chrome_profile
        account        = _cfg.sources.linkedin_account
        self._headless = headless
        self._account  = str(account or "1")
        sm = SessionManager("linkedin", account)
        storage_state_arg = sm.storage_state_arg()

        if storage_state_arg:
            logger.debug("linkedin_feed_using_session_file", session_file=storage_state_arg, account=account)
        else:
            logger.warning(
                "linkedin_feed_no_session_file",
                account=account,
                hint=f"No session file at {sm.session_path} — falling back to Chrome profile "
                     f"{account_profile_dir(chrome_profile, account)}. "
                     "Run POST /linkedin-setup-session to create it.",
            )

        def _new_browser_ctx() -> Any:
            """A fresh browser context on the same session (post collection, and
            again for the company-page step after the browser was closed)."""
            if storage_state_arg:
                return BrowserManager(
                    headless=headless, slow_mo=slow_mo, storage_state=storage_state_arg,
                )
            return PersistentBrowserManager(
                profile_dir=account_profile_dir(chrome_profile, account),
                headless=headless, slow_mo=slow_mo,
            )

        browser_ctx = _new_browser_ctx()

        logger.info(
            "linkedin_feed_harvest_start",
            mode=mode, headless=headless, account=self._account,
            session=("session_file" if storage_state_arg else "chrome_profile"),
            search_queries=self._search_queries if mode != MODE_FEED else [],
            search_date=self._search_date or "any",
            max_posts=self._max_posts, max_scrolls=self._max_scrolls,
            search_max_scrolls=self._search_scrolls,
            search_max_posts_per_query=self._search_max_posts,
            llm_max_calls=self._llm_max_calls, min_confidence=self._min_confidence,
            has_on_batch=on_batch is not None,
        )

        # ── Phase 1: collect posts (needs the browser) ─────────────────────────
        # Posts are only held in memory until Phase 2, so a failure here used to
        # discard everything collected so far. Now an interruption after some posts
        # were collected is logged and Phase 2 still runs on what we have.
        collected: dict[str, dict] = {}
        try:
            async with browser_ctx as bm:
                page = await bm.new_page()
                self._watch_browser(page)
                if mode in (MODE_FEED, MODE_BOTH):
                    await self._open(page, FEED_URL, on_status=on_status)
                    await self._collect_from_page(
                        page, collected, label="feed", max_new=self._max_posts,
                        max_scrolls=self._max_scrolls, min_scrolls=self._min_scrolls,
                        on_status=on_status,
                    )
                if mode in (MODE_SEARCH, MODE_BOTH):
                    await self._run_searches(page, collected, on_status=on_status)
        except Exception as exc:
            logger.warning(
                "linkedin_feed_collection_interrupted",
                error_type=type(exc).__name__, error=str(exc)[:500],
                posts_collected=len(collected), sources=dict(self._source_counts),
                browser_events=self._browser_events,
                will_process_collected=bool(collected),
            )
            if not collected:
                if isinstance(exc, FeedAuthError) or not _is_browser_closed_error(exc):
                    raise
                raise FeedBrowserClosedError(
                    f"Browser closed before any posts were collected: {exc}"
                ) from exc
            self.collection_error = f"{type(exc).__name__}: {str(exc)[:300]}"

        raw_posts = list(collected.values())
        logger.info(
            "linkedin_feed_collection_done",
            posts_collected=len(raw_posts), sources=dict(self._source_counts),
            interrupted=bool(self.collection_error),
        )
        if on_status and self.collection_error:
            await on_status(
                f"Browser stopped early — processing the {len(raw_posts)} posts already collected…"
            )

        # ── Phase 2: classify + extract + persist (no browser needed) ──────────
        leads = await self._process_posts(raw_posts, on_status=on_status, on_batch=on_batch)

        # ── Phase 3: fill company details the posts didn't state ───────────────
        # Runs on accepted leads only. The mutated leads are what the route's final
        # reconcile (replace_run_jobs) persists; batches flushed during Phase 2
        # carry only the LLM's values until then.
        if leads and self._company_enrich and not run_guard.is_stop_requested():
            try:
                await self._enrich_lead_companies(leads, _new_browser_ctx, on_status=on_status)
            except Exception as exc:
                logger.warning(
                    "linkedin_feed_company_enrichment_failed",
                    error_type=type(exc).__name__, error=str(exc)[:300], exc_info=True,
                )

        # ── Phase 3b: company-size rule for staffing firms ─────────────────────
        # Drops small companies too. For staffing firms: keep (>500 employees), flag for
        # review (size unknown) or drop. The route's final reconcile writes the result.
        leads = self._drop_staffing_companies(leads)

        logger.info(
            "linkedin_feed_harvest_completed",
            mode=mode, posts_collected=len(raw_posts), leads=len(leads),
            llm_calls=self._llm_calls_made, sources=self._source_counts,
            collection_error=self.collection_error or None,
        )
        return leads

    def _watch_browser(self, page: "Page") -> None:
        """Log page/context close + crash events so a "browser has been closed"
        error can be traced to its cause (window closed in the Live Browser, renderer
        crash, context shut down…)."""
        def _record(event: str) -> None:
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
            self._browser_events.append(f"{stamp} {event}")
            logger.warning("linkedin_feed_browser_event", event=event, url=_safe_url(page))

        try:
            page.on("close", lambda *_: _record("page_closed"))
            page.on("crash", lambda *_: _record("page_crashed"))
            page.context.on("close", lambda *_: _record("context_closed"))
            page.context.on("page", lambda p: logger.info(
                "linkedin_feed_browser_new_tab", url=_safe_url(p),
            ))
            browser = page.context.browser
            if browser is not None:
                browser.on("disconnected", lambda *_: _record("browser_disconnected"))
        except Exception as exc:
            logger.debug("linkedin_feed_browser_watch_failed", error=str(exc))

    # ── Open + auth-gate a page ─────────────────────────────────────────────────

    async def _open(self, page: "Page", url: str, on_status: StatusCallback | None = None) -> None:
        """Navigate to `url`, dismiss overlays and verify the session is logged in.

        When the session is missing/expired on a headed run, waits up to
        _LOGIN_WAIT_S for a person to log in through the Live Browser, saves the new
        session and reopens `url`. Raises FeedAuthError if navigation fails, or if
        the session is not authenticated and can't be (headless run, or the login
        wait timed out / was stopped)."""
        await self._goto(page, url)

        if await self._is_authenticated(page):
            logger.info("linkedin_feed_page_ready", url=page.url[:120])
            return

        logger.warning("linkedin_feed_not_authenticated", url=page.url[:80])
        if self._headless:
            # Nobody can type into a headless browser — fail fast as before.
            self._flag_login_required(
                "LinkedIn session expired — the LinkedIn Feed run stopped", waiting=False,
            )
            raise FeedAuthError(
                "LinkedIn is not authenticated (no li_at cookie). "
                "Run POST /linkedin-setup-session to log in once."
            )

        await self._wait_for_login(page, on_status)

        # Logged in: back to the page this step wanted, and re-verify.
        await self._goto(page, url)
        if not await self._is_authenticated(page):
            logger.warning("linkedin_feed_not_authenticated_after_login", url=page.url[:80])
            raise FeedAuthError(
                "LinkedIn still not authenticated after login (redirected to "
                f"{page.url[:80]}). Run POST /linkedin-setup-session to log in."
            )
        logger.info("linkedin_feed_page_ready", url=page.url[:120], after_login=True)

    async def _goto(self, page: "Page", url: str) -> None:
        """Navigate to `url` and dismiss overlays. Raises FeedBrowserClosedError when
        the browser/tab is gone, FeedAuthError on any other navigation failure."""
        logger.info("linkedin_feed_navigate", url=url[:160], page_closed=_page_closed(page))
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            await page.wait_for_timeout(3_000)
        except Exception as exc:
            closed = _is_browser_closed_error(exc)
            logger.error(
                "linkedin_feed_navigation_failed", url=url[:120], error=str(exc)[:500],
                browser_closed=closed, page_closed=_page_closed(page),
                browser_events=self._browser_events,
            )
            if closed:
                raise FeedBrowserClosedError(
                    f"Browser was closed while opening {url[:80]}: {exc}"
                ) from exc
            raise FeedAuthError(f"Could not open LinkedIn ({url[:80]}): {exc}") from exc
        await self._dismiss_overlays(page)

    @staticmethod
    async def _is_authenticated(page: "Page") -> bool:
        """Logged in = li_at cookie present AND not parked on a login/checkpoint
        page. Auth is confirmed by the cookie, not URL shape (LinkedIn will show a
        guest shell without redirecting) — same check as the other agents."""
        try:
            cookies = await page.context.cookies()
        except Exception:
            cookies = []
        has_li_at = any(c.get("name") == "li_at" for c in cookies)
        return has_li_at and not any(p in page.url for p in _GATED_PATHS)

    async def _wait_for_login(self, page: "Page", on_status: StatusCallback | None) -> None:
        """Keep this run's (headed) browser on LinkedIn's login page for up to
        _LOGIN_WAIT_S so a person can log in via the Live Browser (MFA/checkpoint
        included). Raises a "login needed" banner whose button opens the Live
        Browser. On success saves the session file (future runs reuse it) and
        clears the banner; raises FeedAuthError on timeout or a stop request."""
        minutes = max(1, _LOGIN_WAIT_S // 60)
        logger.info(
            "linkedin_feed_waiting_for_login", timeout_s=_LOGIN_WAIT_S, account=self._account,
        )
        self._flag_login_required(
            "LinkedIn login needed — the LinkedIn Feed run is waiting in the Live Browser",
            waiting=True,
        )
        if on_status:
            await on_status(
                f"LinkedIn login needed — open the Live Browser and log in "
                f"(waiting up to {minutes} minutes)…"
            )

        # Put the login form on screen unless LinkedIn already redirected there
        # (a logged-out "guest shell" feed has no form to type into).
        if not any(p in page.url for p in _GATED_PATHS):
            try:
                await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=20_000)
            except Exception as exc:
                logger.debug("linkedin_feed_login_page_nav_failed", error=str(exc))

        waited = 0
        while waited < _LOGIN_WAIT_S:
            if run_guard.is_stop_requested():
                logger.info("linkedin_feed_login_wait_stopped_by_user", waited_s=waited)
                self._clear_login_required()
                raise FeedAuthError("Run stopped while waiting for LinkedIn login.")
            await page.wait_for_timeout(_LOGIN_POLL_S * 1_000)
            waited += _LOGIN_POLL_S
            if await self._is_authenticated(page):
                logger.info("linkedin_feed_login_detected", waited_s=waited, account=self._account)
                await self._save_session(page)
                self._clear_login_required()
                if on_status:
                    await on_status("LinkedIn login detected — starting the feed harvest…")
                return

        logger.error("linkedin_feed_login_timeout", timeout_s=_LOGIN_WAIT_S)
        self._flag_login_required(
            f"LinkedIn login not completed within {minutes} minutes — "
            "the LinkedIn Feed run stopped",
            waiting=False,
        )
        raise FeedAuthError(
            f"LinkedIn login not completed within {minutes} minutes. "
            "Start the run again and log in through the Live Browser."
        )

    async def _save_session(self, page: "Page") -> None:
        """Persist the freshly logged-in session to the account's session file so
        later runs (feed and jobs harvest) reuse it. Best-effort."""
        try:
            from app.services.session_manager import SessionManager
            await SessionManager("linkedin", self._account).save_session(page)
        except Exception as exc:
            logger.warning("linkedin_feed_session_save_failed", error=str(exc))

    def _flag_login_required(self, reason: str, *, waiting: bool) -> None:
        """Raise the global "LinkedIn login needed" banner. waiting=True: this run's
        own browser is on the login page (the banner opens the Live Browser, with a
        countdown); False: nobody is waiting — the banner starts the setup flow."""
        try:
            from app.services import login_required as lr
            lr.raise_login_required(
                lr.SOURCE_LINKEDIN, account=self._account, reason=reason,
                waiting_s=_LOGIN_WAIT_S if waiting else None,
                action={"type": lr.ACTION_LIVE_BROWSER} if waiting else None,
            )
            if not waiting:
                lr.set_waiting(
                    lr.SOURCE_LINKEDIN, self._account, None,
                    action=lr.default_action(lr.SOURCE_LINKEDIN, self._account, lr.KIND_LOGIN),
                )
        except Exception as exc:
            logger.debug("linkedin_feed_login_required_flag_failed", error=str(exc))

    def _clear_login_required(self) -> None:
        """Clear this account's pending "LinkedIn login needed" banner (errors only logged)."""
        try:
            from app.services import login_required as lr
            lr.clear(lr.SOURCE_LINKEDIN, self._account, kind=lr.KIND_LOGIN)
        except Exception as exc:
            logger.debug("linkedin_feed_login_required_clear_failed", error=str(exc))

    async def _dismiss_overlays(self, page: "Page") -> None:
        """Close any visible dismiss/close popups (e.g. messaging bubbles); failures are ignored."""
        for sel in (
            "button[aria-label='Dismiss']",
            "button.msg-overlay-bubble-header__control--close",
            "button[aria-label='Close']",
        ):
            try:
                btn = page.locator(sel).first
                if await btn.is_visible(timeout=800):
                    await btn.click()
                    await page.wait_for_timeout(300)
            except Exception:
                pass

    # ── Post search ─────────────────────────────────────────────────────────────

    async def _run_searches(
        self, page: "Page", collected: dict[str, dict], on_status: StatusCallback | None = None,
    ) -> None:
        """Run LinkedIn post search for every configured vendor phrase and add the
        results to `collected`. A failing query is logged and skipped; an auth
        failure (FeedAuthError) propagates."""
        queries = self._search_queries
        if not queries:
            logger.warning("linkedin_feed_search_no_queries")
            return
        for i, query in enumerate(queries, start=1):
            if run_guard.is_stop_requested():
                logger.info("linkedin_feed_search_stopped_by_user", query=query)
                break
            logger.info(
                "linkedin_feed_search_query_start",
                query=query, n=i, of=len(queries), collected_so_far=len(collected),
            )
            if on_status:
                await on_status(f"Searching LinkedIn posts: \"{query}\" ({i}/{len(queries)})…")
            try:
                await self._open(page, _search_url(query, self._search_date), on_status=on_status)
            except (FeedAuthError, FeedBrowserClosedError):
                # The browser is gone / not logged in: later queries would fail the
                # same way. harvest() still processes the posts collected so far.
                logger.warning(
                    "linkedin_feed_search_aborted", query=query, n=i, of=len(queries),
                    remaining_queries=queries[i:], collected_so_far=len(collected),
                )
                raise
            except Exception as exc:
                logger.warning("linkedin_feed_search_open_failed", query=query, error=str(exc))
                continue
            new = await self._collect_from_page(
                page, collected, label=f"search: {query}", max_new=self._search_max_posts,
                max_scrolls=self._search_scrolls, min_scrolls=0, on_status=on_status,
            )
            logger.info(
                "linkedin_feed_search_query_done", query=query, new=new, total=len(collected),
            )

    # ── Scroll-collect a page ───────────────────────────────────────────────────

    async def _expand_posts(self, page: "Page") -> None:
        """Click every "…more" toggle so full post text is readable. If a click
        navigated away (some layouts open the post), go back."""
        before = page.url.split("?")[0]
        try:
            clicked = int(await page.evaluate(_EXPAND_JS) or 0)
        except Exception as exc:
            logger.debug("linkedin_feed_expand_failed", error=str(exc))
            return
        if not clicked:
            return
        await page.wait_for_timeout(600)
        if page.url.split("?")[0] != before:
            logger.info("linkedin_feed_expand_navigated_back", to=page.url[:100])
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=15_000)
                await page.wait_for_timeout(1_500)
            except Exception:
                pass

    async def _read_page_posts(self, page: "Page") -> tuple[int, str, list[dict]]:
        """Return (container_count, strategy, posts) for the posts currently rendered.
        Falls back to splitting the page text when no post element matched."""
        try:
            result = await page.evaluate(_COLLECT_POSTS_JS)
        except Exception as exc:
            logger.warning("linkedin_feed_collect_eval_failed", error=str(exc))
            result = {"count": 0, "strategy": "error", "posts": []}
        count = int(result.get("count", 0) or 0)
        posts = list(result.get("posts", []) or [])
        strategy = str(result.get("strategy") or "")
        if count == 0:
            try:
                parts = await page.evaluate(_PAGE_TEXT_JS) or []
            except Exception:
                parts = []
            posts = [{"urn": "", "text": p, "full_text": p, "page_text_fallback": True} for p in parts]
            count, strategy = len(posts), "page_text"
        return count, strategy, posts

    async def _collect_from_page(
        self,
        page: "Page",
        collected: dict[str, dict],
        *,
        label: str,
        max_new: int,
        max_scrolls: int,
        min_scrolls: int,
        on_status: StatusCallback | None = None,
    ) -> int:
        """Scroll the current page, adding de-duplicated posts (keyed by URN, else
        text) to `collected`, until: `max_new` new posts, `max_scrolls` scrolls, N
        scrolls with no new posts (after `min_scrolls`), or M empty reads. A post
        seen again keeps the longer text and records every place it was found.
        Returns the number of new posts. Cooperative-stop aware."""
        added_total = 0
        no_new_streak = 0
        empty_dom_streak = 0
        prev_height = 0

        await _wait_for_page_text_stable(page, stable_rounds=3, max_polls=30)

        for scroll_i in range(max_scrolls + 1):
            if run_guard.is_stop_requested():
                logger.info("linkedin_feed_collect_stopped_by_user", source=label, scroll=scroll_i)
                break

            await self._expand_posts(page)
            dom_count, strategy, posts = await self._read_page_posts(page)

            if dom_count == 0:
                empty_dom_streak += 1
                logger.info("linkedin_feed_empty_dom", source=label, scroll=scroll_i, streak=empty_dom_streak)
                if empty_dom_streak >= self._empty_dom_rounds:
                    logger.info("linkedin_feed_stop_empty_dom", source=label, scroll=scroll_i)
                    break
            else:
                empty_dom_streak = 0

            added = 0
            for p in posts:
                key = (p.get("urn") or "").strip() or _clean(p.get("full_text") or p.get("text", ""))[:120]
                if not key:
                    continue
                existing = collected.get(key)
                if existing is not None:
                    if len(p.get("full_text") or "") > len(existing.get("full_text") or ""):
                        p["found_via"] = existing.get("found_via", [])
                        existing = collected[key] = p
                    if label not in existing.setdefault("found_via", []):
                        existing["found_via"].append(label)
                    continue
                p["found_via"] = [label]
                collected[key] = p
                added += 1
                if added_total + added >= max_new:
                    break
            added_total += added
            no_new_streak = 0 if added else no_new_streak + 1

            if on_status:
                await on_status(f"Collecting posts ({label})… {len(collected)} gathered")
            logger.info(
                "linkedin_feed_scroll",
                source=label, scroll=scroll_i, dom_count=dom_count, strategy=strategy,
                new=added, total=len(collected), no_new_streak=no_new_streak,
            )

            if added_total >= max_new:
                logger.info("linkedin_feed_stop_max_posts", source=label, total=added_total)
                break
            # Honour the "no new posts" early-stop only after a minimum number of
            # scrolls: LinkedIn often serves a barren batch before loading more.
            if no_new_streak >= self._no_new_rounds and scroll_i >= min_scrolls:
                logger.info("linkedin_feed_stop_no_new", source=label, scroll=scroll_i)
                break
            if scroll_i >= max_scrolls:
                logger.info("linkedin_feed_stop_max_scrolls", source=label, scroll=scroll_i)
                break

            # If the document grew, the infinite-scroll loader fired; don't treat a
            # slow-rendering batch as the end of the page.
            new_height = await self._scroll(page)
            if new_height > prev_height + 50:
                no_new_streak = 0
            prev_height = new_height

        self._source_counts[label] = self._source_counts.get(label, 0) + added_total
        logger.info("linkedin_feed_collect_done", source=label, new=added_total, total=len(collected))
        return added_total

    async def _scroll(self, page: "Page") -> int:
        """Trigger the page's infinite-scroll loader and return the document scroll
        height afterwards (so the caller can detect real growth).

        Three nudges: scroll the document to the bottom, pull the last rendered post
        into view (works whichever ancestor actually scrolls), and a real wheel
        gesture over the viewport centre (a wheel at (0,0) lands on the fixed top
        nav). On search pages a "Show more results" button is clicked as well."""
        try:
            await page.evaluate(_SCROLL_JS)
        except Exception as exc:
            logger.debug("linkedin_feed_scroll_eval_failed", error=str(exc))
        try:
            await page.mouse.move(683, 450)
            await page.mouse.wheel(0, 3000)
        except Exception:
            pass
        await page.wait_for_timeout(self._scroll_delay_ms)
        try:
            return int(await page.evaluate(
                "() => (document.scrollingElement || document.documentElement).scrollHeight"
            ))
        except Exception:
            return 0

    # ── LLM processing ──────────────────────────────────────────────────────────

    async def _call_llm(self, fn: Callable[[], Awaitable[dict]]) -> dict:
        """Run one LLM call with retry. Retries `_LLM_POST_RETRIES` times with
        backoff on LLMUnavailableError (which also covers one unusable reply);
        re-raises when retries are exhausted. Resets the failure streak on success."""
        for attempt in range(_LLM_POST_RETRIES + 1):
            try:
                result = await fn()
                self._llm_failure_streak = 0
                return result
            except LLMUnavailableError:
                self._llm_failure_streak += 1
                if attempt >= _LLM_POST_RETRIES or self._llm_failure_streak >= _LLM_FAILURE_STREAK_ABORT:
                    raise
                await asyncio.sleep(_LLM_RETRY_BACKOFF_S * (attempt + 1))
        return {}

    def skip_post_urls(self, urls) -> None:
        """Posts to skip in _process_posts: LinkedIn Feed leads an admin rejected after
        review (scraped_jobs.rejected_at). Compared by permalink, before any LLM call."""
        self._skip_urls = {u for u in (urls or ()) if u}

    def skip_saved_posts(self, urls, posts) -> None:
        """Posts earlier runs already stored: permalinks, and (author, job_description)
        pairs that catch a post with no URL or one posted again under a new URL."""
        self._saved_urls = {u for u in (urls or ()) if u}
        self._saved_texts = set()
        for author, description in posts or ():
            self._remember_text(author, post_text_key(description))

    def _remember_text(self, author: str, key: str) -> None:
        if key:
            # The author-less entry matches a later reading that has no author name.
            self._saved_texts |= {(_author_key(author), key), ("", key)}

    @staticmethod
    def _text_keys(raw: dict, text: str) -> set[str]:
        """The post's text keys: a stored description holds its body or the whole card."""
        return {k for k in (post_text_key(raw.get("text") or ""), post_text_key(text)) if k}

    def _is_repeat(self, raw: dict, text: str) -> bool:
        """True when this post is already stored, or already a lead of this run."""
        author = _author_key(raw.get("author_name", ""))
        return self._permalink(raw.get("urn", "")) in self._saved_urls or any(
            (author, k) in self._saved_texts for k in self._text_keys(raw, text))

    def _remember_post(self, raw: dict, text: str) -> None:
        """Called once a post became a lead — not before, so a second copy of a post
        whose LLM call failed still gets its chance."""
        if url := self._permalink(raw.get("urn", "")):
            self._saved_urls.add(url)
        for k in self._text_keys(raw, text):
            self._remember_text(raw.get("author_name", ""), k)

    async def _process_posts(
        self,
        raw_posts: list[dict],
        on_status: StatusCallback | None = None,
        on_batch: BatchCallback | None = None,
    ) -> list[FeedLead]:
        """Turn collected posts into prospect leads via filter -> LLM classify -> LLM extract.

        A cheap keyword filter runs first, so only candidate posts cost LLM calls.
        A post whose LLM call still fails after a retry is skipped (stage
        "llm_error"); processing stops on a user stop request, at the per-run LLM
        call cap, or after _LLM_FAILURE_STREAK_ABORT consecutive LLM failures. Posts
        never reached are recorded as "not_processed". Leads are handed to on_batch
        every _PERSIST_BATCH and at the end; a per-post diagnostic (feed_diag.json)
        is written.
        """
        leads: list[FeedLead] = []
        pending: list[FeedLead] = []
        diag: list[dict] = []
        cat_counts: dict[str, int] = {}
        candidates = 0
        classified_yes = 0
        stop_reason = ""
        last_idx = -1
        llm_down = False  # LINKEDIN_FEED_KEEP_ALL: LLM aborted → store the rest unprocessed

        logger.info(
            "linkedin_feed_processing_start",
            posts=len(raw_posts), llm_calls_made=self._llm_calls_made,
            llm_max_calls=self._llm_max_calls, min_confidence=self._min_confidence,
            persist=on_batch is not None,
        )
        if on_status and raw_posts:
            await on_status(f"Classifying {len(raw_posts)} collected posts…")

        for idx, raw in enumerate(raw_posts):
            last_idx = idx
            if run_guard.is_stop_requested():
                stop_reason = "stopped_by_user"
                break

            text = _clean(raw.get("full_text") or raw.get("text", ""))
            rec: dict = {
                "idx":         idx,
                "author":      raw.get("author_name", ""),
                "urn":         raw.get("urn", ""),
                "found_via":   raw.get("found_via", []),
                "is_repost":   bool(raw.get("is_repost")),
                "is_promoted": bool(raw.get("is_promoted")),
                "text_len":    len(text),
                "snippet":     text[:280],
                "stage":       "collected",
            }

            if self._skip_urls and self._permalink(rec["urn"]) in self._skip_urls:
                rec["stage"] = "skipped_admin_rejected"
                diag.append(rec)
                logger.info("linkedin_feed_post_skipped_rejected", idx=idx, urn=rec["urn"][:40])
                continue

            if self._is_repeat(raw, text):
                rec["stage"] = "skipped_already_saved"
                diag.append(rec)
                logger.info("linkedin_feed_post_skipped_repeat", idx=idx, urn=rec["urn"][:40],
                            author=rec["author"][:60])
                continue

            if on_status and idx and idx % _PERSIST_BATCH == 0:
                await on_status(
                    f"Checking posts… {idx}/{len(raw_posts)}, {len(leads)} leads found")

            keyword_match = _is_candidate(text)
            # LINKEDIN_FEED_KEEP_ALL stores IT posts only: a post with no IT term at
            # all is not sent to the LLM, and an unjudged one is kept only with one.
            it_term = bool(_IT_TERM_RE.search(text))
            if not keyword_match and not (self._keep_all and it_term):
                rec["stage"] = "dropped_not_it" if self._keep_all else "filtered_out_not_candidate"
                diag.append(rec)
                logger.info(
                    "linkedin_feed_post_filtered", idx=idx, urn=rec["urn"][:40],
                    author=rec["author"][:60], text_len=len(text), snippet=text[:120],
                )
                continue
            if keyword_match:
                candidates += 1
                logger.info(
                    "linkedin_feed_post_candidate", idx=idx, urn=rec["urn"][:40],
                    author=rec["author"][:60], found_via=rec["found_via"], snippet=text[:120],
                )
            else:  # LINKEDIN_FEED_KEEP_ALL: an IT post — the LLM judges it anyway
                rec["keyword_match"] = False
                logger.info("linkedin_feed_post_no_keywords_kept", idx=idx,
                            urn=rec["urn"][:40], snippet=text[:120])

            if llm_down or self._llm_calls_made >= self._llm_max_calls:
                if self._keep_all and not it_term:  # unjudged and no IT term → drop
                    rec["stage"] = "dropped_not_it_unclassified"
                    diag.append(rec)
                    continue
                if not self._keep_all:
                    logger.warning("linkedin_feed_llm_cap_reached", cap=self._llm_max_calls, idx=idx)
                    rec["stage"] = "skipped_llm_cap"
                    diag.append(rec)
                    stop_reason = "llm_cap"
                    break
                why = ("LLM unavailable" if llm_down
                       else f"LLM call cap ({self._llm_max_calls}) reached")
                lead = self._raw_lead(raw, text, f"Not classified: {why}", keyword_match)
                rec["stage"] = "stored_unclassified"
            else:
                try:
                    classification = await self._call_llm(lambda t=text, r=raw: self._classify(t, r))
                    cat = str(classification.get("category") or "unknown")
                    rec.update(
                        category=cat,
                        is_prospect=classification.get("is_prospect"),
                        is_staffing_firm=classification.get("is_staffing_firm"),
                        hiring_urgency=classification.get("hiring_urgency"),
                        it_relevance=classification.get("it_relevance"),
                        confidence=classification.get("confidence"),
                        reason=classification.get("reason"),
                    )
                    cat_counts[cat] = cat_counts.get(cat, 0) + 1
                    status = fs.resolve_llm_status(classification, self._min_confidence)
                    rec["review_status"] = status
                    keeper = self._is_keeper(classification)
                    # A staffing firm's post that passes every other gate goes on to
                    # extraction; the company-size rule decides it after enrichment.
                    deferred = not keeper and self._is_deferred_staffing(classification)
                    logger.info(
                        "linkedin_feed_post_classified", idx=idx, urn=rec["urn"][:40],
                        category=cat, keeper=keeper, deferred_staffing=deferred,
                        is_prospect=classification.get("is_prospect"),
                        is_staffing_firm=classification.get("is_staffing_firm"),
                        hiring_urgency=classification.get("hiring_urgency"),
                        it_relevance=classification.get("it_relevance"),
                        confidence=classification.get("confidence"),
                        reason=str(classification.get("reason") or "")[:200],
                        empty_reply=not classification,
                    )
                    rejected = not keeper and not deferred
                    # The LLM says it is not an IT post: dropped even with
                    # LINKEDIN_FEED_KEEP_ALL (an empty reply is unknown → kept flagged).
                    not_it = classification.get("it_relevance") is False
                    drop_stage = ""
                    if rejected:
                        drop_stage = (
                            "dropped_vendor_ask"
                            if self._is_vendor_ask_off(classification)
                            else "classified_not_prospect"
                        )
                        if not self._keep_all or not_it:
                            rec["stage"] = "dropped_not_it" if self._keep_all else drop_stage
                            diag.append(rec)
                            continue
                    else:
                        classified_yes += 1
                    decision = self._llm_decision(classification, not rejected, keyword_match)

                    if self._llm_calls_made >= self._llm_max_calls:
                        if not self._keep_all:
                            rec["stage"] = "skipped_llm_cap_before_extract"
                            diag.append(rec)
                            stop_reason = "llm_cap"
                            break
                        lead = self._raw_lead(raw, text, "Not extracted: LLM call cap reached",
                                              keyword_match, decision, status)
                        rec["stage"] = "stored_unextracted"
                    else:
                        extracted = await self._call_llm(lambda t=text, r=raw: self._extract(t, r))
                        staffing_why = self._staffing_reason(extracted)
                        if not staffing_why and deferred:
                            staffing_why = "classifier"
                        if staffing_why:
                            rec["staffing_signal"] = staffing_why
                        drop_staffing = bool(staffing_why and _DROP_ALL_STAFFING_FIRMS)
                        if drop_staffing and not self._keep_all and not rejected:
                            rec["stage"] = "dropped_staffing_firm"
                            diag.append(rec)
                            logger.info("linkedin_feed_post_dropped_staffing", idx=idx,
                                        urn=rec["urn"][:40], signal=staffing_why,
                                        company=str(extracted.get("hiring_company") or "")[:80])
                            continue
                        lead = self._finalize(raw, text, classification, extracted)
                        if lead is None:
                            if not self._keep_all:
                                rec["stage"] = "dropped_empty_extraction"
                                diag.append(rec)
                                continue
                            lead = self._raw_lead(raw, text, "LLM extraction returned nothing",
                                                  keyword_match, decision, fs.EXTRACTION_FAILED)
                            rec["stage"] = "stored_empty_extraction"
                        else:
                            lead.llm_decision = decision
                            lead.feed_status = status
                            if rejected:  # LINKEDIN_FEED_KEEP_ALL
                                lead.review_reason = f"Would be dropped: {_DROP_LABELS[drop_stage]}"
                                rec["stage"] = f"stored_{drop_stage}"
                            elif drop_staffing:  # LINKEDIN_FEED_KEEP_ALL
                                lead.review_reason = "Would be dropped: staffing firm"
                                lead.feed_status = fs.STAFFING_FIRM_POST
                                rec["stage"] = "stored_dropped_staffing_firm"
                            else:
                                lead.staffing_signal = staffing_why
                                rec["stage"] = "lead_pending_size_check" if staffing_why else "lead"
                    rec["lead_confidence"] = lead.lead_confidence
                except LLMUnavailableError as exc:
                    rec["stage"] = "llm_error"
                    rec["error"] = str(exc)[:300]
                    if self._llm_failure_streak >= _LLM_FAILURE_STREAK_ABORT:
                        logger.error("linkedin_feed_llm_unavailable", error=str(exc), processed=idx)
                        if not self._keep_all:
                            diag.append(rec)
                            stop_reason = "llm_unavailable"
                            break
                        llm_down = True  # the rest are stored unprocessed
                    else:
                        logger.warning("linkedin_feed_post_llm_error", idx=idx, error=str(exc))
                    if not self._keep_all or not it_term:
                        diag.append(rec)
                        continue
                    lead = self._raw_lead(raw, text, f"Not classified: LLM error ({str(exc)[:80]})",
                                          keyword_match)
                    rec["stage"] = "stored_llm_error"
                except Exception as exc:
                    # One bad post must never abort the whole harvest.
                    logger.warning(
                        "linkedin_feed_post_failed", idx=idx, urn=rec["urn"][:40],
                        error_type=type(exc).__name__, error=str(exc), exc_info=True,
                    )
                    rec["stage"] = "error"
                    rec["error"] = str(exc)[:300]
                    if not self._keep_all or not it_term:
                        diag.append(rec)
                        continue
                    lead = self._raw_lead(raw, text, f"Processing error ({type(exc).__name__})",
                                          keyword_match)
                    rec["stage"] = "stored_error"

            diag.append(rec)
            leads.append(lead)
            self._remember_post(raw, text)
            if self._awaits_size_check(lead):
                # Kept, flagged or dropped by the size rules after enrichment — saved by
                # the route's final reconcile only, so a dropped one is never stored.
                continue
            pending.append(lead)
            if on_batch and len(pending) >= _PERSIST_BATCH:
                await self._flush(pending, on_batch, on_status, len(leads))
                pending = []

        # Record posts never reached so the diagnostic accounts for every post.
        if stop_reason:
            first_unrecorded = last_idx if stop_reason == "stopped_by_user" else last_idx + 1
            for idx in range(first_unrecorded, len(raw_posts)):
                raw = raw_posts[idx]
                diag.append({
                    "idx": idx, "author": raw.get("author_name", ""),
                    "found_via": raw.get("found_via", []),
                    "snippet": _clean(raw.get("full_text") or raw.get("text", ""))[:280],
                    "stage": "not_processed",
                })

        if pending and on_batch:
            await self._flush(pending, on_batch, on_status, len(leads))

        logger.info(
            "linkedin_feed_processing_done",
            posts=len(raw_posts), candidates=candidates,
            classified_prospect=classified_yes, leads=len(leads),
            categories=cat_counts, stop_reason=stop_reason or None,
        )
        self._write_diag(
            diag, cat_counts, len(raw_posts), candidates, classified_yes, len(leads),
            source_counts=dict(self._source_counts), stop_reason=stop_reason,
        )
        return leads

    @staticmethod
    def _write_diag(
        diag: list[dict], cat_counts: dict[str, int],
        posts: int, candidates: int, classified_yes: int, leads: int,
        source_counts: dict[str, int] | None = None, stop_reason: str = "",
    ) -> None:
        """Best-effort per-run diagnostic dump so a '0 leads' run is explainable:
        every collected post with its snippet, where it was found and the stage it
        stopped at, plus a summary (per-source counts, category histogram, why
        processing stopped early). Written to the bind-mounted data dir
        (ai-harvest-agent/data/results/lead_intelligence/feed_diag.json on the
        host). Never raises."""
        try:
            import json as _json
            import pathlib as _pl
            d = _pl.Path("data/results/lead_intelligence")
            d.mkdir(parents=True, exist_ok=True)
            (d / "feed_diag.json").write_text(
                _json.dumps(
                    {
                        "summary": {
                            "posts_collected":               posts,
                            "posts_by_source":               source_counts or {},
                            "candidates":                    candidates,
                            "classified_prospect":           classified_yes,
                            "leads":                         leads,
                            "category_counts":               cat_counts,
                            "stop_reason":                   stop_reason or None,
                        },
                        "posts": diag,
                    },
                    ensure_ascii=False, indent=2,
                ),
                encoding="utf-8",
            )
            logger.info("linkedin_feed_diag_written", path=str(d / "feed_diag.json"), summary_leads=leads)
        except Exception as exc:
            logger.warning("linkedin_feed_diag_write_failed", error=str(exc))

    async def _flush(
        self,
        pending: list[FeedLead],
        on_batch: BatchCallback,
        on_status: StatusCallback | None,
        total: int,
    ) -> None:
        """Hand a copy of the pending leads to on_batch and report the running saved count.

        Persistence errors are logged and swallowed so the harvest keeps going.
        """
        logger.info(
            "linkedin_feed_batch_flush", batch=len(pending), total_leads=total,
            titles=[lead.job_title[:60] for lead in pending],
        )
        try:
            await on_batch(list(pending))
            if on_status:
                await on_status(f"Extracting prospect companies… {total} saved")
        except Exception as exc:
            logger.warning(
                "linkedin_feed_batch_flush_failed", batch=len(pending),
                error_type=type(exc).__name__, error=str(exc), exc_info=True,
            )

    @staticmethod
    def _staffing_reason(extracted: dict) -> str:
        """Why the extracted hiring company is a staffing / recruitment firm ("" when
        it isn't): the extraction LLM's requester_type, or the shared name-based
        master lists for the hiring company or the poster's stated company."""
        from app.services.company_location_contact_service import is_staffing_company

        if str(extracted.get("requester_type") or "").strip().lower() == "staffing_firm":
            return "llm_requester_type"
        for key in ("hiring_company", "recruiter_company"):
            name = str(extracted.get(key) or "").strip()
            if name and is_staffing_company({"company": name}):
                return f"name_match:{key}"
        return ""

    def _awaits_size_check(self, lead: FeedLead) -> bool:
        """Whether _drop_staffing_companies may still drop ``lead``: it looks like a
        staffing firm, is small, or its size is only known after company enrichment."""
        return bool(
            lead.staffing_signal
            or band_to_tier(lead.company_size) == "Small"
            or (self._company_enrich and lead.company and not lead.company_size)
        )

    def _is_vendor_ask_off(self, c: dict) -> bool:
        """A vendor ask (empanelment / vendor requirement) while LINKEDIN_FEED_KEEP_VENDOR_ASKS
        is off — dropped, and recorded as such in feed_diag.json."""
        return not self._keep_vendor_asks and c.get("category") in _VENDOR_ASK_CATEGORIES

    @staticmethod
    def _llm_decision(c: dict, kept: bool, keyword_match: bool = True) -> str:
        """The classifier's decision in words, stored on every row (filter_reason):
        "LLM keep|drop · <category> · confidence 0.90 · urgency high · …: <reason>"."""
        if not c:
            return "LLM drop · no answer from the classifier"
        try:
            conf = float(c.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        parts = [f"LLM {'keep' if kept else 'drop'}", str(c.get("category") or "unknown"),
                 f"confidence {conf:.2f}"]
        urgency = str(c.get("hiring_urgency") or "").strip().lower()
        if urgency:
            parts.append(f"urgency {urgency}")
        if c.get("is_staffing_firm"):
            parts.append("staffing firm")
        if not c.get("it_relevance"):
            parts.append("not IT")
        if not keyword_match:
            parts.append("no vendor/hiring keywords")
        text = " · ".join(parts)
        reason = _clean(str(c.get("reason") or ""))[:140]
        return f"{text}: {reason}" if reason else text

    def _raw_lead(
        self, raw: dict, text: str, why: str, keyword_match: bool = True, decision: str = "",
        status: str = fs.NOT_PROCESSED,
    ) -> FeedLead:
        """A flagged lead for a post the LLM didn't (fully) process, kept by
        LINKEDIN_FEED_KEEP_ALL: only what the page itself shows — the post text, its
        author and URL — never extracted or guessed company / contact details."""
        if not keyword_match:
            why = f"{why} · no vendor/hiring keywords"
        profile_url = (raw.get("author_profile_url") or "").split("?")[0].strip()
        if profile_url and "/in/" not in profile_url.lower():
            profile_url = ""  # company/school link, not a person's profile
        post_text = (str(raw.get("text") or "").strip() or text)[:_POST_TEXT_MAX_CHARS]
        lead = FeedLead(
            feed_status=status,
            job_title=("LinkedIn post (not extracted)" if decision
                       else "LinkedIn post (not processed by the LLM)"),
            recruiter_name=_clean(raw.get("author_name", "")),
            recruiter_title=_clean(raw.get("author_headline", "")),
            recruiter_profile_url=profile_url,
            description=text[:20_000],
            description_html=_build_description_html(
                summary="", details=[], skills=[],
                post_html=str(raw.get("text_html") or ""), post_text=post_text,
            ),
            posted_date=_date_from_urn(str(raw.get("urn") or ""), self._harvest_started_at) or "",
            domain="",
            post_url=self._permalink(raw.get("urn", "")),
            post_urn=str(raw.get("urn") or ""),
            is_repost=bool(raw.get("is_repost")),
            is_promoted=bool(raw.get("is_promoted")),
            found_via=list(raw.get("found_via") or []),
        )
        lead.review_reason = why
        lead.llm_decision = decision
        logger.info("linkedin_feed_post_stored_unprocessed", urn=lead.post_urn[:40], why=why)
        return lead

    def _is_deferred_staffing(self, c: dict) -> bool:
        """A post the classifier marks as a staffing firm's that would otherwise be a
        keeper: passed on to extraction so the company-size rule
        (_drop_staffing_companies) can judge it once the size is known. Never when
        _DROP_ALL_STAFFING_FIRMS. is_prospect is ignored (the prompt reserves it for
        direct employers); the category must be a keeper one or "staffing_firm_post"
        (the firm's own / its client's requirement), so bench / hotlist marketing,
        job seekers and the rest stay dropped. IT relevance, the urgency rule, the
        vendor-ask switch and the confidence gate apply exactly as in _is_keeper."""
        cat = c.get("category")
        if _DROP_ALL_STAFFING_FIRMS or self._is_vendor_ask_off(c):
            return False
        if not (c.get("is_staffing_firm") or cat == "staffing_firm_post"):
            return False
        try:
            conf = float(c.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            conf = 0.0
        urgency = str(c.get("hiring_urgency") or "").strip().lower()
        return bool(
            (cat in _KEEPER_CATEGORIES or cat == "staffing_firm_post")
            and c.get("it_relevance")
            and (cat in _VENDOR_ASK_CATEGORIES or urgency == "high")
            and conf >= self._min_confidence
        )

    def _is_keeper(self, c: dict) -> bool:
        """Accept an IT post (it_relevance) whose resolved review status is a hot or warm
        lead — the label the admin sees decides, so a warm lead is never rejected.
        resolve_llm_status already turns staffing firms and low confidence into other
        statuses. Vendor asks are kept only when LINKEDIN_FEED_KEEP_VENDOR_ASKS is on."""
        if not c.get("it_relevance"):
            return False
        status = fs.resolve_llm_status(c, self._min_confidence)
        if status == fs.VENDOR_OPPORTUNITY:
            return bool(self._keep_vendor_asks and c.get("is_prospect"))
        return status in (fs.HOT_LEAD, fs.WARM_LEAD)

    @staticmethod
    def _post_context(raw: dict) -> str:
        """Poster / flags / links header shared by the classify and extract prompts."""
        author = _clean(raw.get("author_name", ""))
        headline = _clean(raw.get("author_headline", ""))
        links = [str(x) for x in (raw.get("links") or []) if x][:10]
        return (
            f"---POSTER---\n{author or '(unknown)'} — {headline or '(no headline)'}\n"
            f"---PROMOTED POST---\n{'yes' if raw.get('is_promoted') else 'no'}\n"
            f"---LINKS IN POST---\n{chr(10).join(links) if links else '(none)'}\n"
        )

    # ── Stage 2: classification ─────────────────────────────────────────────────

    async def _classify(self, text: str, raw: dict) -> dict:
        """Ask the LLM whether a post shows a PROSPECT company for an IT staffing
        vendor (one LLM call). Returns the classifier dict (is_prospect,
        is_staffing_firm, hiring_urgency, it_relevance, category, confidence, reason)
        or {} on an empty reply."""
        content = (
            f"{self._post_context(raw)}\n"
            f"---POST TEXT---\n{text[:_POST_TEXT_MAX_CHARS]}"
        )
        if self._keep_vendor_asks:
            prospect_rule = (
                '"is_prospect": bool (true ONLY if the company that needs the people is a '
                "DIRECT EMPLOYER (not a staffing firm) AND either is hiring IT people, "
                "urgently or not, or openly asks for staffing vendors / partners — so an IT "
                "staffing company could partner with it), "
            )
            target = (
                "companies hiring IT people, urgently (hot lead) or routinely (warm lead), or "
                "companies asking for staffing vendors"
            )
        else:
            prospect_rule = (
                '"is_prospect": bool (true ONLY if a DIRECT EMPLOYER (not a staffing firm) is '
                "itself hiring IT people, whether the need is urgent (hot_lead) or a routine "
                "opening (warm_lead). A post asking for "
                "vendors, agencies or partners, or sharing a C2C / C2H requirement, is NOT a "
                "prospect — label it vendor_registration / vendor_requirement and set false), "
            )
            target = (
                "companies that are themselves hiring IT people, urgently (hot lead) or with "
                "a routine opening (warm lead). Staffing-partnership posts (vendor "
                "empanelment, C2C / C2H requirements, 'looking for staffing partners') are NOT what we want"
            )
        schema = (
            '{"is_staffing_firm": bool (true if the poster or the company posting is a '
            "staffing / recruitment / manpower / placement agency, an IT consultancy that "
            "supplies contractors, or a prime vendor / implementation partner passing on "
            "its CLIENT's requirement. Tells: the poster headline names a staffing, "
            "recruitment, manpower or contract-consulting firm, or a role like IT "
            "recruiter / bench sales / US IT recruiter at an agency; the post says 'for our "
            "client', 'for one of our clients', 'end client', 'implementation partner', "
            "'prime vendor', C2C, W2, bench or hotlist. NOT a tell by itself: a company name with "
            "'Solutions', 'Technologies' or 'Services', or a poster who is an HR / talent "
            "acquisition person hiring for their OWN company -> false. Judge from the "
            "headline and the post), "
            '"hiring_urgency": "high" | "normal" | "none" (high = an immediate or large '
            "need stated in the post: urgent, immediate joiners, ASAP, many positions or "
            "roles at once, bulk / drive hiring, a new team, office or centre being built, "
            "a deadline to fill; normal = routine single opening; none = not hiring), "
            f"{prospect_rule}"
            '"it_relevance": bool (judge the ROLES being hired, not the company\'s '
            "industry. true if at least one role is IT / software / technology: developers, "
            "data, AI, cloud/DevOps, QA, SAP/Salesforce/ServiceNow, cybersecurity, IT "
            "support, technical architect or IT project manager, etc. — also at a bank, "
            "hospital or factory. false if every role is non-IT (sales, HR, recruiter, "
            "accounts, nurse, civil / mechanical / electrical), even at an IT company), "
            f'"category": one of {list(_FEED_CATEGORIES)} (urgent_direct_hiring = a direct '
            "employer hiring with a HIGH need; direct_hiring = a direct employer with a "
            "routine need; vendor_registration = a direct employer inviting staffing / "
            "recruitment vendors to register, empanel or partner; vendor_requirement = a "
            "direct employer sharing a requirement for vendors / partners to fill; "
            "staffing_firm_post = any post by a staffing firm or prime vendor (its client's "
            "requirement, its own openings); vendor_marketing = a staffing firm promoting "
            "its bench / hotlist / services; non_staffing_vendor = seeking suppliers of "
            "goods or non-staffing services; ad_promo = an ad for a product, course or "
            "event; others as named), "
            f'"review_status": one of {list(fs.LLM_STATUSES)} — the label an admin '
            f"reviewing this post sees: {_STATUS_PROMPT}, "
            '"confidence": number between 0 and 1 (how sure you are of review_status), '
            '"reason": str (one short sentence explaining review_status)}'
        )
        system = (
            "You screen LinkedIn posts for SightSpectrum, an IT staffing and recruitment "
            f"vendor looking for DIRECT-EMPLOYER companies it can partner with: {target}. "
            "A direct employer is either a DIRECT CLIENT (a product, enterprise or "
            "services company hiring for itself) or a GCC (a global capability / captive "
            "centre: a multinational's own India technology or development centre). "
            "Staffing firms are competitors, never prospects — even when they write "
            "'urgent hiring' or 'immediate joiners' for a client, or post about staffing "
            "partnerships. Decide from the SEMANTIC "
            "MEANING of the whole post and the poster's headline, not keyword presence. "
            "Examples: 'Acme is hiring 15 Java developers, immediate joiners' posted by "
            "Acme's own TA team -> urgent_direct_hiring. 'We are opening our Hyderabad "
            "engineering centre and hiring 50 engineers' -> urgent_direct_hiring. 'Hiring "
            "10 Java developers for one of our clients in Pune, immediate joiners' by a "
            "recruiter at a staffing company -> staffing_firm_post. 'We are empanelling "
            "recruitment agencies for our IT hiring' -> vendor_registration. 'Looking for "
            "staffing partners to work with us on C2C requirements' by a staffing company "
            "-> vendor_marketing. 'We have one opening for a Java developer, apply here' by the "
            "company's own HR -> direct_hiring, warm_lead, is_prospect true. 'Our bank needs "
            "a data analyst' -> direct_hiring, warm_lead, it_relevance true. 'Our software "
            "company is hiring HR and sales executives' -> it_relevance false. "
            "'Our bench: 5 Java consultants available' -> vendor_marketing. "
            "A promoted post can still be a prospect. Return only the schema fields, no "
            "commentary."
        )
        self._llm_calls_made += 1
        result = await self._get_llm_service().extract_json(
            content=content,
            schema_description=schema,
            system=system,
            call_type=LlmCallType.FEED_CLASSIFY,
        )
        return result or {}

    # ── Stage 3: extraction (verbatim-only, no fabrication) ─────────────────────

    async def _extract(self, text: str, raw: dict) -> dict:
        """Ask the LLM to extract the opportunity and poster fields from a confirmed
        prospect post (one LLM call).

        The posting date is resolved in Python first and passed in (stored back as
        "_resolved_date"); the prompt forbids invented companies/emails/phones/links.
        The exact content sent is stored as "_source_text" so _finalize can ground
        the returned email/phone/link against it."""
        profile_url = (raw.get("author_profile_url") or "").strip()
        mailto = _clean_mailto(raw.get("mailto"))

        resolved_date = _resolve_feed_posted_date(raw, text, self._harvest_started_at)

        schema = (
            '{"hiring_company": str (the company that needs the people: the end client if '
            "named, else the poster's company; empty if not stated — do NOT guess), "
            '"hiring_company_linkedin_url": str or null (the LinkedIn company page of '
            "hiring_company, copied EXACTLY from the LINKEDIN COMPANY PAGES list; null if "
            "none of them is that company), "
            '"company_size": str or null (hiring_company\'s employee count or range ONLY if '
            'the post states it, e.g. "10,001+ employees", "a 500-member team"; never '
            "estimate from brand recognition), "
            '"company_industry": str or null (hiring_company\'s industry ONLY if stated), '
            '"company_headquarters": str or null (hiring_company\'s headquarters as "city, '
            "state, country\" ONLY if the post states where the company is headquartered "
            "or based — NOT the job/work location), "
            '"requester_type": "end_client" | "gcc" | "staffing_firm" | "unknown" (end_client '
            "= the company itself needs the people/services; gcc = the hiring company is a "
            "global capability / captive centre — a multinational's own India technology, "
            "development or innovation centre (e.g. 'X India GCC', 'our Hyderabad "
            "technology centre'); staffing_firm = a staffing / recruitment / consulting firm "
            "or prime vendor passing on its client's requirement), "
            '"opportunity_type": "urgent_direct_hiring" | "vendor_registration" | '
            '"vendor_requirement", '
            '"urgency_evidence": str (words copied from the post that show a high or '
            'immediate need, e.g. "immediate joiners", "20 openings"; empty if none), '
            '"engagement_model": str (e.g. C2C, C2H, Contract, Third-party payroll, Vendor '
            "empanelment, Staff augmentation; empty if not stated), "
            '"roles": list[str] (roles / positions needed, as written; empty list if none), '
            '"positions_count": str (empty if not stated), '
            '"location": str (city/region and Remote/Hybrid/On-site if stated; empty otherwise), '
            '"duration": str (contract duration; empty if not stated), '
            '"rate_or_budget": str (empty if not disclosed), '
            '"skills": list[str] (technologies/skills explicitly named; empty list if none), '
            '"requirement_summary": str (1-2 sentences: what the company needs and how '
            "urgently, using only facts in the post), "
            '"how_to_engage": str (how to respond, as stated, e.g. "share profiles to …", '
            '"fill the registration form", "apply via link"; empty if not stated), '
            '"registration_link": str or null (a URL copied EXACTLY from the post text or the '
            "LINKS list; null if none), "
            '"deadline": str (empty if not stated), '
            '"posted": str or null (copy the pre-calculated date given below verbatim; '
            "do not derive it yourself; null if marked unavailable), "
            '"recruiter_name": str or null (the poster, null if unknown), '
            '"recruiter_title": str or null (their designation, null if unknown), '
            '"recruiter_company": str or null (only if explicitly stated), '
            '"recruiter_email": str or null (ONLY if an email appears verbatim in the '
            "text — never guess or construct one; if masked/partial, null), "
            '"recruiter_phone": str or null (ONLY if a phone number appears verbatim — '
            "never guess; E.164 with country code when unambiguous; if masked/partial, null), "
            '"tenant_id": "client_in" | "client_us" | "unknown" (the ONE field you must '
            "judge rather than copy: is this an Indian or a USA opportunity? Decide from the "
            "WHOLE post — where the work is, the rate currency, phone codes, time zones, "
            "visa terms. client_us = United States (USD or $/hr rates, W2 / C2C / 1099 / "
            "H1B / GC / USC / EAD / OPT, EST/CST/PST, US cities/states, +1 numbers). "
            "client_in = India (INR / LPA / lakh / crore, Indian cities/states, IST, +91 "
            "numbers, notice period, immediate joiners, PF / third-party payroll). unknown "
            "only when there are no cues or they are truly mixed)}"
        )
        system = (
            "You extract structured data from a single LinkedIn post in which a company "
            "has an IT hiring need or is looking for staffing vendors. Extract ONLY what is "
            "explicitly present. NEVER fabricate, infer, or construct a company, email, "
            "phone, link, location, rate, or requirement that is not literally in the "
            "text (e.g. do not build an email from a name and company). If a field is not "
            "present, return empty/null. Return only the schema fields, no commentary."
        )
        content = (
            f"{self._post_context(raw)}"
            f"---POSTER PROFILE URL---\n{profile_url or '(none)'}\n"
            f"---LINKEDIN COMPANY PAGES---\n{_company_links_block(raw)}\n"
            f"---MAILTO LINK---\n{mailto or '(none)'}\n"
            f"---POSTING DATE (pre-calculated)---\n{resolved_date or 'unavailable'}\n\n"
            f"---POST TEXT---\n{text[:_POST_TEXT_MAX_CHARS]}"
        )
        self._llm_calls_made += 1
        result = await self._get_llm_service().extract_json(
            content=content,
            schema_description=schema,
            system=system,
            call_type=LlmCallType.FEED_EXTRACT,
        )
        result = result or {}
        result["_resolved_date"] = resolved_date
        result["_source_text"] = content
        return result

    # ── Validate + confidence ───────────────────────────────────────────────────

    def _finalize(
        self, raw: dict, text: str, classification: dict, extracted: dict,
    ) -> FeedLead | None:
        """Build a validated FeedLead, or None when the extraction came back empty.

        The LLM's email/phone/registration link are kept only when grounded in the
        content it was sent (extracted["_source_text"], else the post text + mailto)
        or the post's own links; a DOM mailto address is the email fallback."""
        # "tenant_id" / "market" are always filled ("unknown" at worst) — they don't
        # make an empty extraction non-empty.
        if not any(
            not str(k).startswith("_") and k not in ("tenant_id", "market") and v
            for k, v in extracted.items()
        ):
            logger.info("linkedin_feed_lead_dropped_empty_extraction", urn=str(raw.get("urn", ""))[:40])
            return None

        def _s(key: str) -> str:
            return str(extracted.get(key) or "").strip()

        def _list(key: str, limit: int) -> list[str]:
            vals = extracted.get(key) or []
            if isinstance(vals, str):
                vals = [vals]
            return [str(v).strip() for v in vals if str(v).strip()][:limit]

        category = str(classification.get("category") or "")
        opportunity = _s("opportunity_type")
        if not self._keep_vendor_asks:  # IT-hiring-only mode: the classifier kept it as such
            opportunity = "urgent_direct_hiring"
        elif opportunity not in _KEEPER_CATEGORIES:
            opportunity = category if category in _KEEPER_CATEGORIES else "vendor_requirement"
        if fs.resolve_llm_status(classification, self._min_confidence) == fs.WARM_LEAD:
            opportunity = "direct_hiring"  # a routine opening is not labelled urgent
        requester = _s("requester_type").lower()
        if requester not in _REQUESTER_TYPES:
            requester = "unknown"
        # The classifier already judged the poster a direct employer (not a staffing
        # firm) when it kept the post as a prospect.
        if (requester == "unknown" and classification.get("is_prospect")
                and not classification.get("is_staffing_firm")):
            requester = "end_client"

        roles = _list("roles", 10)
        if roles:
            job_title = ", ".join(roles[:3])[:250]
        elif opportunity == "vendor_registration":
            job_title = "Vendor empanelment / registration"
        elif opportunity == "urgent_direct_hiring":
            job_title = "Urgent IT hiring"
        elif opportunity == "direct_hiring":
            job_title = "IT hiring"
        else:
            job_title = "Contract staffing requirement"

        urgency = str(classification.get("hiring_urgency") or "").strip().lower()
        urgency = urgency if urgency in _URGENCY_LEVELS else ""
        # Evidence is kept only when it is literally in the post (no paraphrase).
        evidence = _s("urgency_evidence")[:300]
        if evidence and evidence.lower() not in (text or "").lower():
            evidence = ""

        # Poster identity: prefer the DOM-scraped author over the LLM's echo.
        author_name = _clean(raw.get("author_name", "")) or _s("recruiter_name")
        profile_url = (raw.get("author_profile_url") or "").split("?")[0].strip()
        if profile_url and "/in/" not in profile_url.lower():
            profile_url = ""  # company/school link, not a person's profile

        # Grounding: an LLM-returned contact must be written in what it was given.
        mailto = _clean_mailto(raw.get("mailto"))
        source_text = extracted.get("_source_text") or text
        sources = [source_text, mailto]
        email = ground_email(normalize_email(extracted.get("recruiter_email")), sources)[0]
        phone = ground_phone(normalize_phone(extracted.get("recruiter_phone")), sources)[0]
        email = normalize_email(email) or ""
        phone = normalize_phone(phone) or ""
        if not email and mailto:
            email = normalize_email(mailto) or ""
        links = [str(x) for x in (raw.get("links") or []) if x]
        registration_link = _ground_link(extracted.get("registration_link"), links, f"{text} {source_text}")

        company = _s("hiring_company") or _s("company")
        company_url = _ground_company_url(_s("hiring_company_linkedin_url"), company, raw)
        hq = _s("company_headquarters")
        _, company_state, company_country = parse_location(hq) if hq else ("", "", "")
        location = _s("location")
        skills = _list("skills", 20)
        engagement = _s("engagement_model")
        how_to_engage = _s("how_to_engage")
        posted = extracted.get("_resolved_date") or _s("posted")

        details = [
            ("Hiring need", evidence),
            ("Engagement", engagement),
            ("Roles", ", ".join(roles)),
            ("Positions", _s("positions_count")),
            ("Duration", _s("duration")),
            ("Rate / budget", _s("rate_or_budget")),
            ("Deadline", _s("deadline")),
            ("How to engage", how_to_engage),
            ("Registration link", registration_link),
        ]
        body = _clean(raw.get("text") or "") or text
        description = "\n".join(
            [_s("requirement_summary")]
            + [f"{k}: {v}" for k, v in details if v]
            + ["", _ORIGINAL_POST_MARK, body[:_POST_TEXT_MAX_CHARS]]
        ).strip()[:20_000]

        description_html = _build_description_html(
            summary=_s("requirement_summary"),
            details=details,
            skills=skills,
            post_html=str(raw.get("text_html") or ""),
            # Unflattened text keeps the author's line breaks (body is _clean()ed).
            post_text=(str(raw.get("text") or "").strip() or body)[:_POST_TEXT_MAX_CHARS],
        )

        domain = _classify_hiring_domain("", _clean(raw.get("author_headline", "")), [job_title, description])
        domain = (domain.split(",")[0].strip() if domain and domain != "NOT_FOUND" else "IT")

        lead = FeedLead(
            job_title=job_title,
            company=company,
            location=location,
            salary=_s("rate_or_budget"),
            employment_type=engagement,
            work_mode=_infer_work_mode(f"{location} {description}"),
            skills=skills,
            description=description,
            description_html=description_html,
            posted_date=posted,
            domain=domain,
            opportunity_type=opportunity,
            requester_type=requester,
            hiring_urgency=urgency,
            urgency_evidence=evidence,
            how_to_engage=how_to_engage,
            registration_link=registration_link,
            recruiter_name=author_name,
            recruiter_title=_s("recruiter_title") or _clean(raw.get("author_headline", "")),
            recruiter_company=_s("recruiter_company"),
            recruiter_profile_url=profile_url,
            recruiter_email=email,
            recruiter_phone=phone,
            company_linkedin_url=company_url,
            company_size=_company_size_band(_s("company_size")),
            company_country=company_country,
            company_state=company_state,
            company_industry=_s("company_industry")[:200],
            post_url=self._permalink(raw.get("urn", "")),
            post_urn=str(raw.get("urn") or ""),
            is_repost=bool(raw.get("is_repost")),
            is_promoted=bool(raw.get("is_promoted")),
            found_via=list(raw.get("found_via") or []),
            category=opportunity,
            market=normalize_market(extracted.get("tenant_id") or extracted.get("market")),
        )
        lead.lead_confidence = self._score(lead, classification, text, roles)
        logger.info(
            "linkedin_feed_lead",
            title=lead.job_title, company=lead.company, type=lead.opportunity_type,
            urgency=lead.hiring_urgency, requester=lead.requester_type,
            poster=lead.recruiter_name, has_email=bool(lead.recruiter_email),
            has_phone=bool(lead.recruiter_phone), has_link=bool(lead.registration_link),
            confidence=lead.lead_confidence,
        )
        return lead

    def _score(self, lead: FeedLead, classification: dict, text: str, roles: list[str]) -> float:
        """Blend the classifier's own confidence with a count of independent
        supporting signals — a lead is stronger when several agree. Each signal is a
        real, present piece of evidence."""
        try:
            llm_conf = float(classification.get("confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            llm_conf = 0.0
        llm_conf = max(0.0, min(1.0, llm_conf))

        signals = [
            # explicit vendor language, or a stated high / immediate need
            bool(_VENDOR_STRONG_RE.search(text or "")) or bool(lead.urgency_evidence)
            or lead.hiring_urgency == "high",
            bool(lead.company),                                    # who needs the people
            bool(roles) or lead.opportunity_type == "vendor_registration",  # concrete ask
            bool(lead.how_to_engage or lead.registration_link
                 or lead.recruiter_email or lead.recruiter_phone),  # a way to respond
            bool(lead.recruiter_name),                             # poster identity
            bool(classification.get("it_relevance")),              # IT relevance
        ]
        signal_fraction = sum(1 for s in signals if s) / len(signals)
        return round(0.5 * llm_conf + 0.5 * signal_fraction, 3)

    # ── Stage 4: company details (size / HQ / industry) ─────────────────────────

    async def _enrich_lead_companies(
        self,
        leads: list[FeedLead],
        new_browser_ctx: Callable[[], Any],
        on_status: StatusCallback | None = None,
    ) -> dict:
        """Fill each accepted lead's company size / HQ country+state / industry,
        once per unique hiring company, stopping as soon as size AND country are
        known. Order:
          1. the extraction LLM's values (already on the leads, stated in the post);
          2. the CompanyORM cache — a company already enriched (by any source, any
             run) is never fetched again;
          3. the company's LinkedIn About page, only when the post links it
             (capped at LINKEDIN_FEED_COMPANY_PAGE_MAX_VISITS per run);
          4. Apollo organization enrichment (DB-capped spend; also gated by
             APOLLO_ENRICH_COMPANY + an API key inside run_company_waterfall).
        Each step fills gaps only; nothing is guessed. Results are written back to
        the cache and onto every lead of that company. Returns a counts summary."""
        from app.core.company_domain import is_placeholder_company
        from app.core.dependencies import get_session_factory
        from app.services.company_enrichment_service import (
            COMPANY_ENRICH_CAP,
            run_company_waterfall,
        )
        from app.services.company_service import (
            company_needs_enrichment,
            get_companies_by_keys,
            normalize_company_key,
            upsert_company_enrichment,
        )

        # One entry per hiring company, seeded from its leads' LLM values.
        groups: dict[str, list[FeedLead]] = {}
        for lead in leads:
            name = (lead.company or "").strip()
            key = normalize_company_key(name) if name and not is_placeholder_company(name) else ""
            if key:
                groups.setdefault(key, []).append(lead)
        if not groups:
            return {"companies": 0}

        info: dict[str, dict] = {}
        for key, group in groups.items():
            d: dict[str, Any] = {"name": group[0].company.strip(), "url": "", "domain": "",
                                 "apollo_attempted": False, "sources": []}
            d.update({f: "" for f in _COMPANY_FIELDS})
            for lead in group:
                d["url"] = d["url"] or lead.company_linkedin_url
                for f in _COMPANY_FIELDS:
                    d[f] = d[f] or getattr(lead, f)
            if any(d[f] for f in _COMPANY_FIELDS):
                d["sources"].append("llm")
            info[key] = d

        def _complete(d: dict) -> bool:
            return bool(d["company_size"] and d["company_country"])

        def _fill(d: dict, values: dict, source: str) -> None:
            added = False
            for f in _COMPANY_FIELDS:
                v = str(values.get(f) or "").strip()
                if v and not d[f]:
                    d[f] = v
                    added = True
            if added:
                d["sources"].append(source)

        session_factory = get_session_factory(self._settings)
        async with session_factory() as db:
            cached = await get_companies_by_keys(db, set(groups))

        todo: list[str] = []
        for key, d in info.items():
            row = cached.get(key)
            if row is not None:
                _fill(d, {f: getattr(row, f, "") or "" for f in _COMPANY_FIELDS}, "cache")
            if not _complete(d) and company_needs_enrichment(row):
                todo.append(key)
        todo = todo[:COMPANY_ENRICH_CAP]

        # LinkedIn About pages — only companies the post linked, one browser session.
        visit = [k for k in todo if info[k]["url"]][: self._company_page_max]
        visited = 0
        if visit:
            if on_status:
                await on_status(f"Reading {len(visit)} company LinkedIn pages…")
            llm = self._get_llm_service()
            try:
                async with new_browser_ctx() as bm:
                    page = await bm.new_page()
                    for i, key in enumerate(visit):
                        if run_guard.is_stop_requested():
                            break
                        d = info[key]
                        try:
                            text = await _scrape_linkedin_company_card_text(page, d["url"])
                            visited += 1
                            if text and self._llm_calls_made < self._llm_max_calls:
                                self._llm_calls_made += 1
                                _fill(d, await _llm_extract_company_fields(llm, text, d["url"]), "linkedin")
                            elif not text:
                                logger.info("linkedin_feed_company_card_empty", url=d["url"])
                        except Exception as exc:
                            logger.warning("linkedin_feed_company_page_failed", url=d["url"],
                                           error_type=type(exc).__name__, error=str(exc)[:300])
                            if _is_browser_closed_error(exc):
                                break
                        if i < len(visit) - 1:
                            await _delay(page, self._settings.linkedin_profile_visit_delay_min_ms,
                                         self._settings.linkedin_profile_visit_delay_max_ms)
            except Exception as exc:
                logger.warning("linkedin_feed_company_browser_failed",
                               error_type=type(exc).__name__, error=str(exc)[:300])

        # Apollo — whatever is still missing size or country.
        apollo_keys = [k for k in todo if not _complete(info[k])]
        if apollo_keys and on_status:
            await on_status(f"Enriching {len(apollo_keys)} companies via Apollo…")
        for key in apollo_keys:
            if run_guard.is_stop_requested():
                break
            d = info[key]
            try:
                data = await run_company_waterfall(self._settings, company_name=d["name"])
            except Exception as exc:
                logger.debug("linkedin_feed_company_apollo_failed", company=d["name"], error=str(exc))
                continue
            d["apollo_attempted"] = bool(data.get("apollo_attempted"))
            d["domain"] = data.get("domain", "") or d["domain"]
            _fill(d, data, "apollo")

        # Cache what this run learned (stamps the company as enriched, so it is
        # not re-fetched) — companies actually worked on, or fully stated by the LLM.
        write = set(todo) | {k for k, d in info.items() if k not in cached and _complete(d)}
        for key in write:
            d = info[key]
            try:
                async with session_factory() as db:
                    await upsert_company_enrichment(
                        db, company_key=key, company_name=d["name"], domain=d["domain"],
                        company_size=d["company_size"], company_country=d["company_country"],
                        company_state=d["company_state"], company_industry=d["company_industry"],
                        apollo_attempted=d["apollo_attempted"],
                    )
                    await db.commit()
            except Exception as exc:
                logger.warning("linkedin_feed_company_cache_write_failed", company=d["name"], error=str(exc))

        filled = 0
        for key, group in groups.items():
            d = info[key]
            for lead in group:
                lead.company_linkedin_url = lead.company_linkedin_url or d["url"]
                for f in _COMPANY_FIELDS:
                    if not getattr(lead, f) and d[f]:
                        setattr(lead, f, d[f])
                filled += bool(lead.company_size)
            logger.info("linkedin_feed_company_details", company=d["name"], sources=d["sources"],
                        size=d["company_size"], country=d["company_country"],
                        industry=d["company_industry"], linkedin_url=d["url"])

        summary = {"companies": len(groups), "enriched": len(todo), "linkedin_pages": visited,
                   "apollo": len(apollo_keys), "leads_with_size": filled}
        logger.info("linkedin_feed_company_enrichment_done", **summary)
        return summary

    # ── Stage 5: staffing-industry check ────────────────────────────────────────

    def _drop_staffing_companies(self, leads: list[FeedLead]) -> list[FeedLead]:
        """Apply the company-size rules, after company enrichment has filled the sizes.
        Any company in the "Small" tier (up to 200 employees) is dropped, flagged or
        not; an unknown size is kept. Then the staffing-firm rule:
        a lead counts as a staffing firm when the
        industry / name lists say so, or (unless _DROP_ALL_STAFFING_FIRMS) when the
        extraction LLM's requester_type, the poster's company or the classifier did
        (lead.staffing_signal). Other non-staffing leads pass through untouched.

        For a staffing firm:
          • band starts above 500 employees → kept as a normal lead;
          • size unknown → kept with review_reason (flagged, passed_filter=false);
          • 500 or fewer → dropped, even when flagged earlier.
        With _DROP_ALL_STAFFING_FIRMS every staffing firm is flagged (keep-all on) or
        dropped, whatever its size. Any other lead already flagged earlier (LLM
        rejection, unprocessed post) is kept as it is."""
        from types import SimpleNamespace

        from app.core.company_size import band_lower_bound
        from app.services.company_location_contact_service import is_staffing_company

        kept: list[FeedLead] = []
        for lead in leads:
            size = (lead.company_size or "").strip()
            size_floor = band_lower_bound(size)
            why = self._staffing_evidence(lead, is_staffing_company, SimpleNamespace)
            small_staffing = bool(
                why and size_floor is not None and size_floor < _STAFFING_KEEP_MIN_EMPLOYEES)
            if band_to_tier(size) == "Small" or small_staffing:
                logger.info("linkedin_feed_lead_dropped_small_company", company=lead.company,
                            size=size, staffing_signal=why, url=lead.post_url)
                continue
            if lead.review_reason or not why:  # already flagged, or not a staffing firm
                kept.append(lead)
                continue
            if size_floor is None:
                lead.review_reason = (
                    f"Staffing firm ({why}), company size unknown — check before use"
                )
                lead.feed_status = fs.STAFFING_SIZE_UNKNOWN
                logger.info("linkedin_feed_lead_flagged_staffing_unknown_size",
                            company=lead.company, signal=why, url=lead.post_url)
                kept.append(lead)
                continue
            if not _DROP_ALL_STAFFING_FIRMS and size_floor >= _STAFFING_KEEP_MIN_EMPLOYEES:
                lead.feed_status = fs.STAFFING_FIRM_POST  # kept: large staffing firm
                logger.info("linkedin_feed_lead_kept_large_staffing",
                            company=lead.company, size=size, signal=why, url=lead.post_url)
                kept.append(lead)
                continue
            # Only reached with _DROP_ALL_STAFFING_FIRMS: a large staffing firm.
            if self._keep_all:
                lead.review_reason = f"Would be dropped: staffing firm ({why}), {size}"
                lead.feed_status = fs.STAFFING_FIRM_POST
                logger.info("linkedin_feed_lead_flagged_staffing",
                            company=lead.company, size=size, signal=why, url=lead.post_url)
                kept.append(lead)
                continue
            logger.info("linkedin_feed_lead_dropped_staffing_industry",
                        company=lead.company, industry=lead.company_industry,
                        size=size, signal=why, url=lead.post_url)
        return kept

    @staticmethod
    def _staffing_evidence(lead: FeedLead, is_staffing_company, namespace) -> str:
        """Why ``lead``'s company counts as a staffing firm, in words for the review
        reason ("" = it doesn't)."""
        industry = (lead.company_industry or "").strip()
        if is_staffing_company({"company": lead.company}, namespace(company_industry=industry)):
            return f"industry: {industry}" if industry else "company name"
        if _DROP_ALL_STAFFING_FIRMS:
            return ""
        if lead.requester_type == "staffing_firm":
            return "post reads as a staffing firm"
        if lead.recruiter_company and is_staffing_company({"company": lead.recruiter_company}):
            return f"poster works at {lead.recruiter_company[:60]}"
        signal = lead.staffing_signal or ""
        if signal == "classifier":
            return "classifier"
        if signal.startswith("name_match"):
            return "company name"
        if signal:
            return "post reads as a staffing firm"
        return ""

    @staticmethod
    def _permalink(urn: str) -> str:
        """Build the post URL from an activity / ugcPost / share URN ("" otherwise)."""
        urn = (urn or "").strip()
        if re.fullmatch(r"urn:li:(?:activity|ugcPost|share):\d+", urn):
            return f"https://www.linkedin.com/feed/update/{urn}/"
        return ""

    def _get_llm_service(self) -> "LLMService":
        """The LLM service, created on first use when none was injected. (This method
        was accidentally removed in f43447c, which made every classify call raise
        AttributeError and every feed run end with 0 leads.)"""
        if self._llm_service is None:
            from app.services.llm_service import LLMService
            self._llm_service = LLMService(self._settings)
        return self._llm_service
