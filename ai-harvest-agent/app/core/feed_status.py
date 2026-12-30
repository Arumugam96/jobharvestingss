"""LinkedIn Feed review statuses (scraped_jobs.feed_status).

The classifier LLM picks one of LLM_STATUSES for every post it judges; the agent
sets one of the CODE_STATUSES itself when the LLM could not judge the post, or when
the company-size rule (run after enrichment) decides a staffing firm's post.
Other sources leave feed_status empty. Kept here, dependency-free, so the agent,
the GET /jobs filter and the tests share one vocabulary.
"""
from __future__ import annotations

# ── chosen by the classifier LLM ──────────────────────────────────────────────
HOT_LEAD = "hot_lead"
WARM_LEAD = "warm_lead"
VENDOR_OPPORTUNITY = "vendor_opportunity"
STAFFING_FIRM_POST = "staffing_firm_post"
BENCH_MARKETING = "bench_marketing"
JOB_SEEKER = "job_seeker"
NOT_HIRING = "not_hiring"
NEEDS_REVIEW = "needs_review"

LLM_STATUSES: tuple[str, ...] = (
    HOT_LEAD, WARM_LEAD, VENDOR_OPPORTUNITY, STAFFING_FIRM_POST,
    BENCH_MARKETING, JOB_SEEKER, NOT_HIRING, NEEDS_REVIEW,
)

# Prompt wording for each LLM status (one line each — small local model).
LLM_STATUS_DEFINITIONS: dict[str, str] = {
    HOT_LEAD: "a direct employer (product company, enterprise or GCC) with an urgent or "
              "large IT need: immediate joiners, many roles, bulk hiring, a new team or centre",
    WARM_LEAD: "a direct employer with a routine IT opening (even one role, no urgency)",
    VENDOR_OPPORTUNITY: "a direct employer inviting staffing vendors to register / empanel, "
                        "or sharing a requirement for vendors to fill",
    STAFFING_FIRM_POST: "a staffing firm or prime vendor passing on its client's requirement "
                        "or posting its own openings",
    BENCH_MARKETING: "a staffing firm promoting its bench, hotlist or available consultants",
    JOB_SEEKER: "a person looking for a job or announcing they are open to work",
    NOT_HIRING: "commentary, hiring trends, company news, ads, courses, events, or a "
                "repost with no details",
    NEEDS_REVIEW: "unclear: the employer cannot be identified, the post is mixed or vague, "
                  "or you are not sure",
}

# ── set by code ───────────────────────────────────────────────────────────────
NOT_PROCESSED = "not_processed"                  # LLM cap reached / LLM down / error
EXTRACTION_FAILED = "extraction_failed"          # classified, extraction returned nothing
STAFFING_SMALL = "staffing_small"                # older rows only: small firms are now dropped
STAFFING_SIZE_UNKNOWN = "staffing_size_unknown"  # size rule: size not found

CODE_STATUSES: tuple[str, ...] = (
    NOT_PROCESSED, EXTRACTION_FAILED, STAFFING_SMALL, STAFFING_SIZE_UNKNOWN,
)
ALL_STATUSES: tuple[str, ...] = LLM_STATUSES + CODE_STATUSES

# Classifier category → status, used when the LLM's review_status is missing or
# not one of LLM_STATUSES (the category is the older, finer-grained label).
CATEGORY_TO_STATUS: dict[str, str] = {
    "urgent_direct_hiring": HOT_LEAD,
    "direct_hiring": WARM_LEAD,
    "vendor_registration": VENDOR_OPPORTUNITY,
    "vendor_requirement": VENDOR_OPPORTUNITY,
    "staffing_firm_post": STAFFING_FIRM_POST,
    "vendor_marketing": BENCH_MARKETING,
    "job_seeker": JOB_SEEKER,
    "hiring_trends": NOT_HIRING,
    "ad_promo": NOT_HIRING,
    "company_promo": NOT_HIRING,
    "repost_no_info": NOT_HIRING,
    "non_staffing_vendor": NOT_HIRING,
    "irrelevant": NOT_HIRING,
}

# A direct-employer status the LLM gave to a post it also says is by a staffing
# firm — the two disagree; the staffing flag wins.
_DIRECT_EMPLOYER_STATUSES = (HOT_LEAD, WARM_LEAD, VENDOR_OPPORTUNITY)


def _normalize(value: object) -> str:
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def resolve_llm_status(classification: dict, min_confidence: float) -> str:
    """The review status for a classified post.

    The LLM's review_status when valid, else the status its category maps to, else
    needs_review. A direct-employer status on a post the LLM also flagged as a
    staffing firm's becomes staffing_firm_post; confidence below min_confidence
    becomes needs_review. An empty classification (no reply) is needs_review."""
    if not classification:
        return NEEDS_REVIEW
    status = _normalize(classification.get("review_status"))
    if status not in LLM_STATUSES:
        status = CATEGORY_TO_STATUS.get(_normalize(classification.get("category")), NEEDS_REVIEW)
    staffing = (classification.get("is_staffing_firm")
                or _normalize(classification.get("category")) == STAFFING_FIRM_POST)
    if status in _DIRECT_EMPLOYER_STATUSES and staffing:
        status = STAFFING_FIRM_POST
    try:
        conf = float(classification.get("confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    if conf < min_confidence:
        status = NEEDS_REVIEW
    return status
