"""Harvest workflow ORM models: run tracking, scraped jobs, and LLM call audit log.

Covers the LinkedIn/Naukri/Dice job-board pipeline (both the multi-source
orchestrator flow and the three standalone single-source flows) — distinct
from the unrelated generic web-harvester tables in app/models/harvest.py.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.harvest import Base  # shared metadata — one Base.metadata.create_all() for all tables


# ── ORM Models ───────────────────────────────────────────────────────────────────

class HarvestRunORM(Base):
    __tablename__ = "harvest_runs"

    # Owning tenant (app/models/tenant.py). Backfilled to 'internal'; RLS + the
    # app-level scoping helper both key off this column.
    tenant_id: Mapped[str] = mapped_column(String(40), nullable=False, server_default="'internal'", index=True)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    job_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    run_id: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    # NULL = multi-source orchestrator run; "LinkedIn" | "Naukri" | "Dice" = single-source run
    source: Mapped[str | None] = mapped_column(String(20), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="running")
    sources: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    filters_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    progress: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    linkedin_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    naukri_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dice_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    combined_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    verified_jobs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    direct_clients: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    gcc: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    staffing_firms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ambiguous: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    excel_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    json_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_usage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Per-source live status for a multi-source run — {source: {state, count,
    # message, reason, error, updated_at}} for each ENABLED source (state ∈
    # pending|running|done|failed|skipped). Written by the orchestrator's
    # SourceStatusTracker (app/services/source_status.py) as each source changes
    # state / scrapes a batch; served as GET /harvest-status `sources`. NULL for
    # runs that predate it and for single-source runs. JSONB on PostgreSQL.
    source_status: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    # A run that ended via user-requested stop persists its partial jobs but does
    # NOT send its report email. report_pending=True marks it as owed; the next
    # successful run merges these jobs into its own report, then clears the flag.
    report_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the scrape itself finished (jobs persisted) — the run stays "running"
    # through the post-harvest Resdex/outreach phase until completed_at. Lets
    # fail_stale_running close a run cut short in that phase as success.
    scrape_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Wall-clock seconds per phase: {"scrape_s", "outreach_s", "resdex_sweep_s"}.
    phase_timings: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    # Apollo's own credit reading at run completion (apollo_credit_usage.report_usage):
    # {consumed, limit, left_over, today, run, cycle_start, cycle_end, taken_at}.
    # Stored so the next run's report can show "previous run" / "yesterday" usage
    # without re-querying Apollo for a past point in time.
    apollo_usage: Mapped[dict | None] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=True
    )
    # When the 24h phone-outreach insights email went out — stamped by the periodic
    # sweep (app/services/phone_insights_service.py) so it's sent exactly once.
    phone_insights_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    jobs: Mapped[list["ScrapedJobORM"]] = relationship(back_populates="run", lazy="selectin")


class ScrapedJobORM(Base):
    __tablename__ = "scraped_jobs"
    __table_args__ = (Index("ix_scraped_jobs_run_source", "run_id", "source"),)

    # Owning tenant (app/models/tenant.py) — stamped directly (not only via
    # run_id) so jobs filter/RLS without a join. Backfilled to 'internal'.
    tenant_id: Mapped[str] = mapped_column(String(40), nullable=False, server_default="'internal'", index=True)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("harvest_runs.id"), nullable=False, index=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    job_title: Mapped[str] = mapped_column(String(500), nullable=False)
    company: Mapped[str] = mapped_column(String(500), nullable=False)
    location: Mapped[str] = mapped_column(String(500), nullable=False)
    # Job-location country/state parsed from the free-text `location` at insert
    # time (app/core/location.py::parse_location) — powers a display-time Country
    # filter/facet in the UI while `location` is still shown verbatim. Never used
    # to drop jobs. "" when the location carries no recognised country token.
    country: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    # Scraped free text with no reliable length ceiling — Text, not String(255).
    # Job boards occasionally emit long descriptive salary/experience strings
    # that overflow 255 in larger datasets (they were short in the small local
    # sample but not on the full EC2 data).
    salary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    experience: Mapped[str] = mapped_column(Text, nullable=False, default="")
    posted_date: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    job_url: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    job_description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Sanitized inner HTML of the LinkedIn description container
    job_description_html: Mapped[str] = mapped_column(Text, nullable=False, default="")
    skills: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    work_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="not_specified")
    # Present on LinkedIn/Dice's own scraped dataclasses (and their *Job response
    # models) but not on UnifiedJob — kept here so /linkedin-results and
    # /dice-results don't lose data relative to the file-based responses.
    company_url: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    company_size: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    # Company HQ location (country/state) from Apollo organization enrichment —
    # NOT derived from the job's own `location`. Powers a separate "Company
    # country" display-time filter/facet. "" until a run enriches the company via
    # Apollo (unlike `country`/`state`, this can't be backfilled deterministically).
    company_country: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    company_state: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    employment_type: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    job_type: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    domain: Mapped[str] = mapped_column(String(50), nullable=False, default="Any")
    hiring_entity: Mapped[str] = mapped_column(String(50), nullable=False, default="Any")
    is_gcc: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    verification_status: Mapped[str] = mapped_column(String(30), nullable=False, default="pending")
    # LLM-extraction state for the re-enrichment workflow:
    #   "ok"      — extracted normally (selector or LLM) — the default for every row
    #   "pending" — every LLM provider was down at scrape time; this row holds
    #               selector-only data and a reenrichment_tasks row is queued
    #   "failed"  — re-enrichment never succeeded within the retention window
    # Set by targeted UPDATE (not through UnifiedJob.to_dict), so it survives the
    # end-of-run replace_run_jobs delete+reinsert.
    extraction_status: Mapped[str] = mapped_column(String(20), nullable=False, default="ok")
    # BusinessFilterService annotation — the filter no longer removes jobs, it
    # flags them. passed_filter=False means the job failed a filter rule but is
    # still retained/shown; filter_reason records the first failing stage+value.
    passed_filter: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    filter_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # LinkedIn Feed review status (app/core/feed_status.py): chosen by the classifier
    # LLM (hot_lead, warm_lead, vendor_opportunity, …) or set by code (not_processed,
    # staffing_small, …). Empty for every other source.
    feed_status: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    # Admin "Reject" of a LinkedIn Feed lead after review: the row is kept (with the
    # LLM's decision beside the admin's) but hidden from GET /jobs unless
    # review=rejected; a later feed run skips the same post. NULL = not rejected.
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    rejected_by_email: Mapped[str | None] = mapped_column(Text, nullable=True)
    job_poster_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    # LinkedIn "poster headline" free text — no real length ceiling (scraped
    # values exceed 255 chars), so Text not String(255). Mirrors
    # RecruiterORM.designation / linkedin_headline.
    job_poster_designation: Mapped[str | None] = mapped_column(Text, nullable=True)
    linkedin_profile_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    current_company: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    contact_number: Mapped[str | None] = mapped_column(String(50), nullable=True)
    # ── Company+location HR contact (Apollo fallback) ────────────────────────────
    # A location-specific HR/recruiting contact discovered via Apollo for this job's
    # (company, job-location) when NO recruiter/poster email could be resolved. Kept
    # SEPARATE from the poster fields above (job_poster_name/email_id/
    # linkedin_profile_url are never overwritten) and attached at insert time from the
    # company_location_contacts cache (see bulk_insert_scraped_jobs). Outreach uses
    # company_contact_email as the last-resort recipient (scraped_job_view →
    # outreach_to_email). "" when none was found / the job already had an email.
    company_contact_name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    company_contact_title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    company_contact_email: Mapped[str] = mapped_column(Text, nullable=False, default="")
    company_contact_phone: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    company_contact_location: Mapped[str] = mapped_column(Text, nullable=False, default="")
    company_contact_source: Mapped[str] = mapped_column(String(30), nullable=False, default="")
    # Canonical recruiter identity (app/models/recruiter.py), resolved at
    # insert time by app/services/recruiter_service.py::upsert_recruiter.
    # job_poster_name/linkedin_profile_url above stay as-is — the raw
    # snapshot scraped for *this* job — this FK is the merged identity link
    # that lets one recruiter's many job postings be queried together.
    recruiter_id: Mapped[str | None] = mapped_column(ForeignKey("recruiters.id"), nullable=True, index=True)
    # LLM lead-quality score (0.0–1.0) for the LinkedIn Home Feed workflow — a
    # genuine IT-hiring post classified + extracted from the feed carries the
    # confidence the classifier assigned (blended with independent signal count).
    # Nullable: rows from every other source/flow (LinkedIn Jobs/Naukri/Dice) leave
    # it NULL, so it never affects their reads.
    lead_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    # ── Self-assignment ("Assign to me" on the Harvested Jobs table) ─────────────
    # Claimed by one user, the job is locked to them: anyone else can still see the
    # row in the list but can't open its detail or run outreach on it (see
    # app/services/job_assignment_service.py). NULL assigned_to_email = unassigned.
    # assigned_to_name is the display name derived from the email at claim time.
    assigned_to_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    assigned_to_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    assignment_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # When the assignee dismissed this assignment's "still assigned after N days"
    # reminder (app/services/assignment_reminder_service.py). NULL = not dismissed.
    # Reset to NULL whenever the job is newly claimed, so each assignment gets one
    # reminder, due at assigned_at + settings.assignment_reminder_days.
    assignment_reminder_done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # How the assignee was set: "" = a manual "Assign to me" claim (and every
    # assignment older than this column), "auto" = round-robin to a Business Lead,
    # "demand" = the Business Lead who ran the Demand search
    # (app/services/auto_assignment_service.py). Automated post-harvest outreach
    # skips only manual claims, so auto-assigned jobs still get the initial email.
    assignment_source: Mapped[str] = mapped_column(String(20), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # Real scrape/collection instant (app-set in the orchestrator converters);
    # distinct from created_at, which is the batch-insert time. Nullable — NULL on
    # rows written before this column or where the source didn't stamp it.
    scraped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    run: Mapped[HarvestRunORM] = relationship(back_populates="jobs")
    # lazy="selectin": the recruiter must be loaded eagerly — read paths merge
    # RecruiterORM.official_email_id/contact_number into the job's own
    # email/phone (see harvest_run_service.scraped_job_view), and a lazy load
    # would raise MissingGreenlet under the async session.
    recruiter: Mapped["RecruiterORM | None"] = relationship(back_populates="jobs", lazy="selectin")


class LlmCallType:
    """Purpose discriminator for LlmCallORM.call_type — lets one audit table
    cover every LLM call across the app, tagged by which workflow it belongs to
    so rows are easy to classify:
    """
    JOB_HARVEST = "job_harvest"
    CONTACT_HARVEST = "contact_harvest"
    COMPANY_ENRICH = "company_enrich"
    FEED_CLASSIFY = "feed_classify"
    FEED_EXTRACT = "feed_extract"
    EMAIL_GENERATION = "email_generation"
    EMAIL_FOLLOWUP = "email_followup"
    LINKEDIN_GENERATION = "linkedin_generation"
    RESDEX_REQUIREMENTS = "resdex_requirements"
    RESDEX_PROFILE_EXTRACT = "resdex_profile_extract"
    COMPANY_CLASSIFY = "company_classify"  # hiring-entity check for Ambiguous companies


class LlmCallORM(Base):
    __tablename__ = "llm_calls"

    tenant_id: Mapped[str] = mapped_column(String(40), nullable=False, server_default="'internal'", index=True)  # owning tenant
    __table_args__ = (Index("ix_llm_calls_run_called_at", "run_id", "called_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Nullable: harvest/extraction calls belong to a run; ad-hoc outreach
    # generations (email/linkedin from the UI) have no harvest run, so they are
    # stored with run_id=NULL. FK constraint kept, only NOT NULL dropped.
    run_id: Mapped[str | None] = mapped_column(ForeignKey("harvest_runs.id"), nullable=True, index=True)
    # What this LLM call was for — see LlmCallType. Defaults to "job_harvest";
    # pre-rename rows retain the legacy "harvest" DB server-default value.
    call_type: Mapped[str] = mapped_column(String(30), nullable=False, default=LlmCallType.JOB_HARVEST)
    # Denormalized correlation key, not a hard FK — the LLM fallback fires mid-scrape,
    # before ScrapedJobORM rows exist for the run's final deduped job list.
    job_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    model: Mapped[str] = mapped_column(String(100), nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    response: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    response_chars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    called_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ReenrichmentTaskORM(Base):
    """A job whose LLM extraction degraded to selector-only because every LLM
    provider (local + configured fallback) was down at scrape time. Stores the
    exact replayable extraction payload (content/schema/system) so a later
    harvest run's start-of-run sweep can re-run extraction once the LLM is back
    and backfill the scraped_jobs row — without re-scraping the (possibly
    expired) LinkedIn page. Retried until it succeeds or ages past the retention
    window (settings.reenrichment_max_age_days), after which it is marked failed.

    Linked to its scraped_jobs row by (run_id, job_url) — stable across the
    end-of-run replace_run_jobs delete+reinsert, unlike the row's UUID.
    """
    __tablename__ = "reenrichment_tasks"

    tenant_id: Mapped[str] = mapped_column(String(40), nullable=False, server_default="'internal'", index=True)  # owning tenant
    __table_args__ = (Index("ix_reenrichment_tasks_status", "status", "first_seen_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    run_id: Mapped[str] = mapped_column(ForeignKey("harvest_runs.id"), nullable=False, index=True)
    job_url: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    # Replay payload — passed verbatim to LLMService.extract_json on retry.
    content: Mapped[str] = mapped_column(Text, nullable=False)
    schema_description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    system: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # "pending" — awaiting a successful re-extraction
    # "done"    — re-enriched; the scraped_jobs row was backfilled
    # "failed"  — aged past the retention window without success
    # (No index=True here — the composite ix_reenrichment_tasks_status below leads
    # with `status`, so it already serves status lookups; a second index would
    # collide on the auto-generated name.)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CompanyORM(Base):
    """Company-level enrichment cache — one row per unique company (keyed by a
    normalized company name). Populated by the company-enrichment pass
    (app/services/company_service.py, driven from the LinkedIn agent) via Apollo's
    organizations/enrich, so a company's size / HQ location is fetched ONCE and
    reused across every job of that company
    """
    __tablename__ = "companies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Normalized company name (app/services/company_service.py::normalize_company_key).
    company_key: Mapped[str] = mapped_column(String(600), nullable=False, unique=True, index=True)
    company_name: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    domain: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    company_size: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    company_country: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    company_state: Mapped[str] = mapped_column(String(120), nullable=False, default="")
    company_industry: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # True once Apollo was actually queried for this company (hit or miss) — with
    # apollo_enriched_at, powers the once-only rule so a miss is never retried
    # on a later run.
    apollo_attempted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    apollo_enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Apollo organization id (company_enrichment_service.resolve_apollo_org) — resolving
    # it costs a credit (organizations/enrich, mixed_companies/search), so it's cached
    # here once and reused by every location / run / feature that searches this
    # company's people. apollo_org_resolved_at stamps every resolve attempt (hit or
    # miss) so a company Apollo doesn't know is never re-billed.
    apollo_org_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    apollo_org_resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CompanyLocationContactORM(Base):
    """Location-aware HR-contact cache — one row per (company, job-location).

    A company can post from multiple locations with different recruiters, so the HR
    outreach contact is cached by BOTH the normalized company name and a normalized
    location key (app/core/location.py::normalize_location_key), never by company
    alone. Populated by the discovery pass
    (app/services/company_location_contact_service.py) via Apollo
    (company → org → HR people filtered by person_locations → revealed email) and
    attached to each email-less job of that (company, location) at insert time
    (bulk_insert_scraped_jobs), analogous to how CompanyORM feeds size/HQ location.

    Caches both hits and negatives: hr_contact_attempted_at stamps every real search
    so the search-once rule prevents re-billing a (company, location) that
    returned nothing. A cap-deferred search (daily budget exhausted) writes
    NO row, so it is retried the next day. Global (not tenant-scoped), mirroring
    CompanyORM — the contact is a public fact about a company location and the Apollo
    API key is account-wide.
    """
    __tablename__ = "company_location_contacts"
    __table_args__ = (
        UniqueConstraint("company_key", "location_key", name="uq_company_location_contacts_keys"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # Normalized company name (company_service.normalize_company_key) + normalized
    # job location (location.normalize_location_key) — together the dedup key.
    company_key: Mapped[str] = mapped_column(String(600), nullable=False, index=True)
    location_key: Mapped[str] = mapped_column(String(300), nullable=False, index=True)
    company_name: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    location: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    domain: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    hr_contact_name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    hr_contact_title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    hr_contact_email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    hr_contact_phone: Mapped[str] = mapped_column(String(50), nullable=False, default="")
    # True once Apollo was actually searched for this (company, location) — with
    # hr_contact_attempted_at, powers the once-only rule so a negative is never
    # re-searched.
    apollo_attempted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hr_contact_attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class CompanyLocationCandidateORM(Base):
    """The HR shortlist behind a CompanyLocationContactORM row — up to
    company_contact_shortlist_size people per (company, job-location), from Apollo's
    FREE people search (id / name / title; email locked).

    Outreach rotates through them in ``rank`` order, one person per company+location
    per day, wrapping back to the first after the last (the pointer is the most
    recent ``last_emailed_at``). An email is revealed — the only Apollo credit spent —
    only when the rotation reaches that person; ``no_email`` marks a reveal that
    found nothing so it's never paid for twice. The rotation's current pick is
    copied onto the parent row's hr_contact_* fields, which bulk_insert_scraped_jobs
    attaches to email-less jobs. Global (not tenant-scoped), like the parent row.
    """
    __tablename__ = "company_location_candidates"
    __table_args__ = (
        UniqueConstraint(
            "company_key", "location_key", "apollo_person_id",
            name="uq_company_location_candidates_person",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    company_key: Mapped[str] = mapped_column(String(600), nullable=False, index=True)
    location_key: Mapped[str] = mapped_column(String(300), nullable=False)
    apollo_person_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    title: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    # 0 = first in the rotation (recruiters / talent acquisition rank highest).
    rank: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # False once a shortlist refresh no longer returns this person (likely left).
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    email: Mapped[str] = mapped_column(String(320), nullable=False, default="")
    email_status: Mapped[str] = mapped_column(String(40), nullable=False, default="")
    revealed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    no_email: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ApolloUsageORM(Base):
    """Global per-UTC-day Apollo credit-call counter — the hard daily cap backstop
    (app/services/apollo_budget.py).

    Apollo credits are account-wide (one API key), the harvest runs in a detached
    task / proactor thread, and scheduled runs are separate triggers, so the counter
    must be DB-backed (not in-memory) to hold across runs/processes. One row per
    usage_date; `count` is bumped atomically before each credit-spending ApolloClient
    call, and the bump is refused once it would exceed settings.apollo_daily_cap.
    Global (not tenant-scoped) — the cap protects one shared API key.
    """
    __tablename__ = "apollo_daily_usage"

    usage_date: Mapped[datetime] = mapped_column(Date, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ApolloPurposeUsageORM(Base):
    """Per-UTC-day Apollo credit-call counter broken down by purpose
    (app/services/apollo_budget.py).

    Sits alongside the global ``apollo_daily_usage`` counter: every credit still
    reserves against the global cap, and ``purpose="enrichment"`` (harvest/maintenance
    contact enrichment) must ALSO pass settings.apollo_enrichment_daily_cap via its row
    here. Other purposes (e.g. "finder") are counted for observability only. Global
    (not tenant-scoped) — like the global cap, it protects one shared API key.
    """
    __tablename__ = "apollo_purpose_usage"

    usage_date: Mapped[datetime] = mapped_column(Date, primary_key=True)
    purpose: Mapped[str] = mapped_column(String(20), primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ApolloCreditLedgerORM(Base):
    """Append-only log of Apollo credits ACTUALLY consumed (app/services/apollo_budget.py).

    The daily counters above hold pre-flight reservations that ``apollo_budget.settle``
    reconciles down to the real charge once Apollo responds; this ledger records one
    row per call that really consumed credits (the response's ``credits_consumed`` when
    Apollo reports it, else the billable records it returned — never failed / empty /
    no-match / free-search calls). Timestamped so a harvest run can report the credits
    it spent between its start and its report (``apollo_budget.credits_between``).
    Global (not tenant-scoped) — like the counters, it tracks one shared API key.
    """
    __tablename__ = "apollo_credit_ledger"
    __table_args__ = (Index("ix_apollo_credit_ledger_created_at", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    purpose: Mapped[str] = mapped_column(String(20), nullable=False, default="")
    endpoint: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    credits: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class ApolloCreditSnapshotORM(Base):
    """Point-in-time readings of Apollo's OWN credit counter (POST
    /usage_stats/credit_usage_stats → ``lead_credit``), taken every 15 min and at each
    harvest run's start (app/services/apollo_credit_usage.py).

    Apollo only reports usage for the whole billing cycle, so "credits today" / "credits
    this run" are the difference between two readings. Unlike the ledger above (what
    this app inferred it spent), these count EVERY credit the account was charged —
    including Apollo-UI exports and charges the app can't see in a response.
    """
    __tablename__ = "apollo_credit_snapshots"
    __table_args__ = (Index("ix_apollo_credit_snapshots_taken_at", "taken_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    taken_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    consumed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    credit_limit: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cycle_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
