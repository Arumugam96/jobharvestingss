"""On-demand harvest report generation from the database.

Replaces the harvest-time result files (data/results/combined/*.json,
data/results/excel/*.xlsx, per-source data/results/<source>/*.json): the
JSON/Excel report is now built in memory, whenever it's needed (GET
/download/json, GET /download/excel, the post-harvest report email), from
ScrapedJobORM rows with each job's RecruiterORM contact info merged in —
scraped_job_view() fills email_id/contact_number from the linked recruiter's
official_email_id/contact_number when the job row itself scraped none.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import structlog

from app.core.contact_keys import email_key, linkedin_key, phone_key, unique_contact_counts
from app.core.job_url import posting_key
from app.models.harvest_run import ScrapedJobORM
from app.services.excel_export_service import ExcelExportService
from app.services.harvest_run_service import scraped_job_view

logger = structlog.get_logger(__name__)


def merged_job_dicts(jobs: list[ScrapedJobORM]) -> list[dict[str, Any]]:
    """ScrapedJobORM rows -> job dicts with recruiter contact info merged in
    (same view GET /jobs serves, so UI / downloads / email always agree).

    Drops job_description_html: the reports keep only the plain-text
    job_description so the JSON/Excel downloads stay tag-free — the HTML field
    exists purely for the UI's rich rendering."""
    out: list[dict[str, Any]] = []
    for j in jobs:
        view = scraped_job_view(j)
        view.pop("job_description_html", None)
        out.append(view)
    return out


def build_json_report_bytes(
    job_dicts: list[dict[str, Any]],
    *,
    run_id: str = "",
    executed_at: str = "",
    filters: dict | None = None,
) -> bytes:
    """The combined-JSON report payload (same shape the old
    data/results/combined/*_combined.json files had), as UTF-8 bytes."""
    payload = {
        "run_id":       run_id,
        "executed_at":  executed_at or datetime.now(timezone.utc).isoformat(),
        "total_found":  len(job_dicts),
        "sources":      sorted({(j.get("source") or "") for j in job_dicts if j.get("source")}),
        "filters":      filters or {},
        "jobs":         job_dicts,
    }
    return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


def build_excel_report_bytes(job_dicts: list[dict[str, Any]]) -> bytes:
    """The multi-sheet Excel workbook (same layout ExcelExportService always
    produced), as .xlsx bytes. Returns b"" if openpyxl is unavailable."""
    return ExcelExportService().build_bytes(job_dicts)


def _has(value: Any) -> bool:
    """True when ``value`` is non-empty after stripping whitespace (None/"" → False)."""
    return bool(value and str(value).strip())


def _contact_score(job: ScrapedJobORM) -> int:
    """How much contact data a row carries (job value, else linked recruiter's)."""
    r = job.recruiter
    return sum((
        _has(job.email_id) or _has(getattr(r, "official_email_id", "")),
        _has(job.contact_number) or _has(getattr(r, "contact_number", "")),
        _has(job.linkedin_profile_url) or _has(getattr(r, "linkedin_profile_url", "")),
        _has(job.job_poster_name) or _has(getattr(r, "name", "")),
    ))


def distinct_postings(jobs: list[ScrapedJobORM]) -> tuple[list[ScrapedJobORM], int]:
    """Collapse rows that are the same posting (app/core/job_url.posting_key —
    company + title + city, URL fallback) — e.g. one role found on LinkedIn AND Naukri, or
    reposted under a new URL. Keeps, per posting, the row with the most contact data
    (first seen on a tie); rows with no usable key are never collapsed. Returns
    (distinct rows in first-seen order, number of postings seen on 2+ sources)."""
    kept: dict[str, ScrapedJobORM] = {}
    sources: dict[str, set[str]] = {}
    out: list[ScrapedJobORM | str] = []
    for j in jobs:
        key = posting_key(j.company, j.job_title, j.job_url, getattr(j, "location", ""))
        if not key:
            out.append(j)
            continue
        sources.setdefault(key, set()).add(j.source or "")
        best = kept.get(key)
        if best is None:
            kept[key] = j
            out.append(key)
        elif _contact_score(j) > _contact_score(best):
            kept[key] = j
    distinct = [kept[x] if isinstance(x, str) else x for x in out]
    cross_source = sum(1 for srcs in sources.values() if len(srcs) > 1)
    return distinct, cross_source


def compute_harvest_insights(jobs: list[ScrapedJobORM]) -> dict[str, Any]:
    """Summary counts for the post-harvest report EMAIL (nothing in this is
    surfaced in the UI) — computed straight off the run's ScrapedJobORM rows and
    their eagerly-loaded RecruiterORM, so contact provenance is exact.

    Splits the harvest along the axes the business tracks:
      * source             — LinkedIn / Naukri / Dice
      * contactability     — how many records carry an email / phone / LinkedIn
        profile (the job's own scraped value, else the linked recruiter's
        enriched value — same merge scraped_job_view uses for the attachments)
      * per-source contacts — email / phone / linkedin per source
      * contact provenance  — free contacts (scraped on the page / extracted by
        the local LLM) vs paid Apollo enrichments (recruiter.enrichment_source
        == "apollo")

    Counts are over every ROW: ``total`` is the raw row count and a posting found
    on two sources counts once per source (the distinct_postings collapse — and its
    ``total_rows`` / ``cross_source_duplicates`` keys — was dropped on purpose by
    the "harvest total count bug fix").

    Contact columns match the run-detail header and the Harvested Jobs cards
    (GET /jobs/facets unique_*, harvest-agent/src/lib/jobsData.js
    uniqueContactStats): every email / phone a job shows — the job's own scraped
    value, its linked recruiter's enriched value AND the Company-tagged HR contact
    (company_contact_email / company_contact_phone) — counted as DISTINCT contacts
    (app.core.contact_keys), so a recruiter on ten jobs counts once. LinkedIn is the
    scraped poster profile URL, as in the UI.

      * ``per_source[src]["email" | "phone" | "linkedin"]`` — distinct contacts
        within that source (``jobs_with_email`` / ``jobs_with_phone`` keep the
        jobs-that-have-one counts).
      * ``unique_emails`` / ``unique_phones`` / ``unique_linkedin`` — distinct
        across ALL sources, so a contact found on two sources counts once (the
        Total row can be less than the per-source sum).
      * ``with_email`` / ``with_phone`` / ``with_linkedin`` — JOBS with that channel
        (same predicates as the /jobs contact filter).

    ``with_contact`` / ``apollo_enriched`` / ``local_llm_contacts`` cover the
    poster/recruiter contact only (provenance is the recruiter's
    enrichment_source). ``apollo_enriched`` counts postings whose contact came from
    an Apollo-sourced recruiter — NOT credits spent (see
    apollo_budget.credits_between)."""
    # total_rows = len(jobs)
    # jobs, cross_source_duplicates = distinct_postings(jobs)
    total = len(jobs)
    linkedin = naukri = dice = 0
    with_email = with_phone = with_contact = with_linkedin = 0
    apollo_enriched = local_llm_contacts = 0

    src_stats: dict[str, dict[str, int]] = {
        src: {"jobs": 0, "email": 0, "phone": 0, "linkedin": 0, "poster_name": 0,
              "jobs_with_email": 0, "jobs_with_phone": 0}
        for src in ("LinkedIn", "Naukri", "Dice")
    }
    all_contacts: list[dict[str, Any]] = []
    src_contacts: dict[str, list[dict[str, Any]]] = {src: [] for src in src_stats}

    for j in jobs:
        src = j.source or ""
        if src in src_stats:
            src_stats[src]["jobs"] += 1
        if src == "LinkedIn":
            linkedin += 1
        elif src == "Naukri":
            naukri += 1
        elif src == "Dice":
            dice += 1

        recruiter = j.recruiter
        # Every value the UI's jobContact() shows: scraped, recruiter, company HR contact.
        emails = (j.email_id, getattr(recruiter, "official_email_id", None),
                  getattr(j, "company_contact_email", None))
        phones = (j.contact_number, getattr(recruiter, "contact_number", None),
                  getattr(j, "company_contact_phone", None))
        contact = {
            "emails": emails, "phones": phones, "linkedin": j.linkedin_profile_url,
            # The UI's POC: the poster's name, else the Company-tagged contact's.
            "poc_name": (j.job_poster_name or "").strip()
            or (getattr(j, "company_contact_name", None) or "").strip(),
            "company": j.company,
        }
        all_contacts.append(contact)

        has_email = any(email_key(e) for e in emails)
        has_phone = any(phone_key(p) for p in phones)
        has_li = bool(linkedin_key(j.linkedin_profile_url))
        has_name = _has(j.job_poster_name) or _has(getattr(recruiter, "name", ""))
        # Poster/recruiter contact only — the provenance split below is about the
        # recruiter's enrichment source, which the company HR contact doesn't have.
        has_poster_contact = any(email_key(e) for e in emails[:2]) or any(
            phone_key(p) for p in phones[:2]
        )

        with_email += has_email
        with_phone += has_phone
        with_linkedin += has_li

        if src in src_stats:
            src_contacts[src].append(contact)
            src_stats[src]["jobs_with_email"] += has_email
            src_stats[src]["jobs_with_phone"] += has_phone
            src_stats[src]["poster_name"] += has_name

        if has_poster_contact:
            with_contact += 1
            if getattr(recruiter, "enrichment_source", "") == "apollo":
                apollo_enriched += 1
            else:
                local_llm_contacts += 1

    for src, rows in src_contacts.items():
        uniq = unique_contact_counts(rows)
        src_stats[src]["email"] = uniq["unique_emails"]
        src_stats[src]["phone"] = uniq["unique_phones"]
        src_stats[src]["linkedin"] = uniq["unique_linkedin"]

    return {
        "total":               total,
        # "total_rows":          total_rows,
        # "cross_source_duplicates": cross_source_duplicates,
        "linkedin":            linkedin,
        "non_linkedin":        naukri + dice,
        "naukri":              naukri,
        "dice":                dice,
        "with_email":          with_email,
        "with_phone":          with_phone,
        "with_linkedin":       with_linkedin,
        **unique_contact_counts(all_contacts),
        "with_contact":        with_contact,
        "local_llm_contacts":  local_llm_contacts,
        "apollo_enriched":     apollo_enriched,
        "per_source":          src_stats,
    }


def report_basename(run_id: str = "") -> str:
    """Consistent attachment/download filename stem for one report."""
    if run_id:
        return f"{run_id}_harvest"
    return f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_harvest"
