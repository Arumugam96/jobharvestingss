// LinkedIn Feed review statuses (scraped_jobs.feed_status) — mirrors the backend's
// app/core/feed_status.py. The first eight are chosen by the classifier LLM; the
// rest are set by code (LLM never judged the post, or the company-size rule).
export const FEED_STATUSES = {
  hot_lead:              { label: "Hot lead",              bg: "#ECFDF5", fg: "#047857", hint: "Direct employer with an urgent or large IT need — assign now" },
  warm_lead:             { label: "Warm lead",             bg: "#F0FDF4", fg: "#15803D", hint: "Direct employer with a routine IT opening" },
  vendor_opportunity:    { label: "Vendor opportunity",    bg: "#EFF6FF", fg: "#1D4ED8", hint: "Direct employer inviting staffing vendors or sharing a vendor requirement" },
  staffing_firm_post:    { label: "Staffing firm",         bg: "#F5F3FF", fg: "#6D28D9", hint: "A staffing firm / prime vendor passing on a client's requirement" },
  bench_marketing:       { label: "Bench marketing",       bg: "#FDF2F8", fg: "#BE185D", hint: "A staffing firm promoting its bench or hotlist" },
  job_seeker:            { label: "Job seeker",            bg: "#FEF2F2", fg: "#B91C1C", hint: "A person looking for a job" },
  not_hiring:            { label: "Not hiring",            bg: "#F3F4F6", fg: "#4B5563", hint: "Commentary, news, ads or a repost with no details" },
  needs_review:          { label: "Needs review",          bg: "#FFFBEB", fg: "#B45309", hint: "Unclear or low-confidence — read the post and decide" },
  not_processed:         { label: "Not processed",         bg: "#F3F4F6", fg: "#6B7280", hint: "The LLM never judged this post (call cap, LLM down or an error)" },
  extraction_failed:     { label: "Extraction failed",     bg: "#FFF7ED", fg: "#C2410C", hint: "Classified, but the LLM extracted nothing" },
  staffing_small:        { label: "Staffing (small)",      bg: "#F5F3FF", fg: "#7C3AED", hint: "Staffing firm with 500 or fewer employees" },
  staffing_size_unknown: { label: "Staffing (size unknown)", bg: "#F5F3FF", fg: "#7C3AED", hint: "Staffing firm whose company size was not found" },
};

export const FEED_STATUS_FILTER_OPTIONS = Object.entries(FEED_STATUSES).map(
  ([value, s]) => ({ value, label: `Status: ${s.label}` }),
);
