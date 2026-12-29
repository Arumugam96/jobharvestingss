"""FastAPI application factory and lifespan."""
from __future__ import annotations
import asyncio
import hashlib
import io
import sys
import structlog

# Force UTF-8 on Windows: prevents charmap encode errors when job titles/descriptions
# contain characters outside cp1252 (e.g. ‑ non-breaking hyphen). Reconfigure the
# EXISTING streams in place — wrapping their .buffer in a new TextIOWrapper made two
# wrappers share one buffer, and when the extra wrapper was garbage-collected it
# closed that buffer (under pytest: its capture tmpfile → "I/O operation on closed
# file" before any test ran).
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, io.UnsupportedOperation):
            pass  # not a reconfigurable text stream (e.g. replaced/redirected) — leave it
from contextlib import asynccontextmanager
from typing import AsyncGenerator
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import inspect as sa_inspect, text as sa_text
from app.config import get_settings
from app.core.logging_config import configure_logging
from app.core.dependencies import get_current_user, get_engine
from app.core.exceptions import HarvestException, harvest_exception_handler
from app.core.middleware import LoggingMiddleware, RateLimitMiddleware
import app.models.auth  # noqa: F401 — registers users / otp_verifications on Base.metadata
import app.models.harvest_run  # noqa: F401 — registers harvest_runs / scraped_jobs / llm_calls on Base.metadata
import app.models.recruiter  # noqa: F401 — registers recruiters on Base.metadata
import app.models.recruiter_finder  # noqa: F401 — registers recruiter_finder_usage/jobs/items on Base.metadata
import app.models.apollo_phone  # noqa: F401 — registers apollo_phone_requests / apollo_webhook_events on Base.metadata
import app.models.outreach  # noqa: F401 — registers email_outreach on Base.metadata
import app.models.outreach_reply  # noqa: F401 — registers outreach_replies on Base.metadata
import app.models.phone_call_log  # noqa: F401 — registers phone_call_logs on Base.metadata
import app.models.phone_contact_flag  # noqa: F401 — registers phone_contact_flags on Base.metadata
import app.models.job_comment  # noqa: F401 — registers job_comments on Base.metadata
import app.models.active_lead  # noqa: F401 — registers active_leads on Base.metadata
import app.models.reminder  # noqa: F401 — registers reminders on Base.metadata
import app.models.job_assignment_rotation  # noqa: F401 — registers job_assignment_rotation on Base.metadata
import app.models.company_override  # noqa: F401 — registers company_overrides / classification_keywords on Base.metadata
import app.models.resdex  # noqa: F401 — registers resdex_searches / resdex_candidates / resdex_candidate_emails / resdex_daily_usage on Base.metadata
import app.models.suppression  # noqa: F401 — registers email_suppressions on Base.metadata
import app.models.tenant  # noqa: F401 — registers tenants on Base.metadata
from app.models.harvest import Base
from app.routes import harvest, agents, tasks, health, job_parser, linkedin_harvest
from app.routes.auth_routes import router as auth_router
from app.routes.user_admin_routes import router as user_admin_router
from app.routes.harvest_routes import router as harvest_agent_router
from app.routes.linkedin_routes import router as linkedin_agent_router
from app.routes.linkedin_feed_routes import router as linkedin_feed_router
from app.routes.naukri_routes import router as naukri_agent_router
from app.routes.naukri_recruiter_routes import router as naukri_recruiter_router
from app.routes.login_required_routes import router as login_required_router
from app.routes.dice_routes import router as dice_agent_router
from app.routes.run_harvest_agent import router as run_harvest_agent_router
from app.routes.frontend_routes import router as frontend_router
from app.routes.job_assignment_routes import router as job_assignment_router
from app.routes.job_comment_routes import router as job_comment_router
from app.routes.active_lead_routes import router as active_lead_router
from app.routes.reminder_routes import router as reminder_router
from app.routes.job_edit_routes import router as job_edit_router
from app.routes.manual_job_routes import router as manual_job_router
from app.routes.company_classification_routes import router as company_classification_router
from app.routes.phone_verification_routes import router as phone_verification_router
from app.routes.prospect_routes import router as prospect_intelligence_router
from app.routes.recruiter_routes import router as recruiter_discovery_router
from app.routes.recruiter_finder_routes import router as recruiter_finder_router, webhook_router as recruiter_finder_webhook_router
from app.routes.demand_routes import router as demand_router
from app.routes.lead_intelligence_routes import router as lead_intelligence_router
from app.routes.outreach_routes import router as outreach_router, webhook_router as outreach_webhook_router
from app.dynamic365.db import create_tables as create_d365_tables
from app.dynamic365.routes import router as dynamic365_router
from app.services.job_tracker import JobTracker
from app.services.playwright_service import PlaywrightService
from app.services.scheduler_service import SchedulerService

settings = get_settings()
configure_logging(settings.log_level)

logger   = structlog.get_logger(__name__)

def _ensure_scraped_jobs_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for columns added to the
    pre-existing scraped_jobs table (create_all only creates missing tables,
    never alters an existing one)."""
    inspector = sa_inspect(sync_conn)
    if "scraped_jobs" not in inspector.get_table_names():
        return  # brand-new DB — create_all above already made this table with the columns
    existing_cols = {c["name"] for c in inspector.get_columns("scraped_jobs")}
    # Postgres wants TIMESTAMPTZ to match DateTime(timezone=True); SQLite ignores
    # the affinity, so a plain TIMESTAMP is fine there.
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    # (column name, ADD COLUMN DDL) — constant DEFAULTs, portable SQL only.
    # TRUE works as a boolean default on both PostgreSQL and SQLite (>=3.23).
    pending = [
        ("recruiter_id",  "ALTER TABLE scraped_jobs ADD COLUMN recruiter_id VARCHAR(36)"),
        ("passed_filter", "ALTER TABLE scraped_jobs ADD COLUMN passed_filter BOOLEAN NOT NULL DEFAULT TRUE"),
        ("filter_reason", "ALTER TABLE scraped_jobs ADD COLUMN filter_reason VARCHAR(255) NOT NULL DEFAULT ''"),
        # LinkedIn Feed review status (app/core/feed_status.py); '' for other sources.
        # Mirrored in alembic 0049.
        ("feed_status", "ALTER TABLE scraped_jobs ADD COLUMN feed_status VARCHAR(32) NOT NULL DEFAULT ''"),
        # Admin "Reject" of a LinkedIn Feed lead (hidden, kept). Mirrored in alembic 0049.
        ("rejected_at",       f"ALTER TABLE scraped_jobs ADD COLUMN rejected_at {ts_type}"),
        ("rejected_by_email", "ALTER TABLE scraped_jobs ADD COLUMN rejected_by_email TEXT"),
        ("job_description_html", "ALTER TABLE scraped_jobs ADD COLUMN job_description_html TEXT NOT NULL DEFAULT ''"),
        # LinkedIn Home Feed lead-quality score (0.0–1.0), NULL for every other
        # source. DOUBLE PRECISION has REAL affinity on SQLite, so it's portable.
        ("lead_confidence", "ALTER TABLE scraped_jobs ADD COLUMN lead_confidence DOUBLE PRECISION"),
        # Re-enrichment workflow state: "ok" | "pending" | "failed" (see
        # ScrapedJobORM.extraction_status). Default 'ok' so existing rows are
        # treated as already-extracted.
        ("extraction_status", "ALTER TABLE scraped_jobs ADD COLUMN extraction_status VARCHAR(20) NOT NULL DEFAULT 'ok'"),
        # LinkedIn employee-range band captured per job (display-only size filter).
        ("company_size", "ALTER TABLE scraped_jobs ADD COLUMN company_size VARCHAR(100) NOT NULL DEFAULT ''"),
        # Job-location country/state parsed from the free-text `location` at
        # insert time (app/core/location.py) — display-only Country filter/facet.
        ("country", "ALTER TABLE scraped_jobs ADD COLUMN country VARCHAR(100) NOT NULL DEFAULT ''"),
        ("state",   "ALTER TABLE scraped_jobs ADD COLUMN state VARCHAR(100) NOT NULL DEFAULT ''"),
        # Company HQ location from Apollo org enrichment — separate "Company
        # country" filter/facet (distinct from the job-location country above).
        ("company_country", "ALTER TABLE scraped_jobs ADD COLUMN company_country VARCHAR(100) NOT NULL DEFAULT ''"),
        ("company_state",   "ALTER TABLE scraped_jobs ADD COLUMN company_state VARCHAR(100) NOT NULL DEFAULT ''"),
        # Real scrape/collection time (app-set in the orchestrator converters);
        # nullable so existing rows stay NULL rather than needing a constant
        # default. Mirrored in alembic 0012.
        ("scraped_at",      f"ALTER TABLE scraped_jobs ADD COLUMN scraped_at {ts_type}"),
        # Company+location HR contact discovered via Apollo when the job had no
        # recruiter/poster email — stored SEPARATELY from the poster fields so they're
        # never overwritten (outreach uses company_contact_email as last resort).
        ("company_contact_name",     "ALTER TABLE scraped_jobs ADD COLUMN company_contact_name TEXT NOT NULL DEFAULT ''"),
        ("company_contact_title",    "ALTER TABLE scraped_jobs ADD COLUMN company_contact_title TEXT NOT NULL DEFAULT ''"),
        ("company_contact_email",    "ALTER TABLE scraped_jobs ADD COLUMN company_contact_email TEXT NOT NULL DEFAULT ''"),
        ("company_contact_phone",    "ALTER TABLE scraped_jobs ADD COLUMN company_contact_phone VARCHAR(50) NOT NULL DEFAULT ''"),
        ("company_contact_location", "ALTER TABLE scraped_jobs ADD COLUMN company_contact_location TEXT NOT NULL DEFAULT ''"),
        ("company_contact_source",   "ALTER TABLE scraped_jobs ADD COLUMN company_contact_source VARCHAR(30) NOT NULL DEFAULT ''"),
        # Self-assignment lock ("Assign to me"). Mirrored in alembic 0029.
        ("assigned_to_email", "ALTER TABLE scraped_jobs ADD COLUMN assigned_to_email VARCHAR(255)"),
        ("assigned_to_name",  "ALTER TABLE scraped_jobs ADD COLUMN assigned_to_name VARCHAR(255) NOT NULL DEFAULT ''"),
        ("assigned_at",       f"ALTER TABLE scraped_jobs ADD COLUMN assigned_at {ts_type}"),
        ("assignment_note",   "ALTER TABLE scraped_jobs ADD COLUMN assignment_note TEXT NOT NULL DEFAULT ''"),
        # Dismissal of the 7-day self-assignment reminder. Mirrored in alembic 0037.
        ("assignment_reminder_done_at", f"ALTER TABLE scraped_jobs ADD COLUMN assignment_reminder_done_at {ts_type}"),
        # How the assignee was set: "" manual claim | "auto" round-robin | "demand"
        # Demand-search owner. Auto outreach skips only manual claims. Mirrored in alembic 0039.
        ("assignment_source", "ALTER TABLE scraped_jobs ADD COLUMN assignment_source VARCHAR(20) NOT NULL DEFAULT ''"),
    ]
    for name, ddl in pending:
        if name not in existing_cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("scraped_jobs_column_added", column=name)


def _ensure_recruiter_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for columns added to the
    pre-existing recruiters table (Apollo enrichment provenance). Mirrors
    _ensure_scraped_jobs_columns — create_all never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    if "recruiters" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the columns
    existing_cols = {c["name"] for c in inspector.get_columns("recruiters")}
    # Postgres wants TIMESTAMPTZ to match DateTime(timezone=True); SQLite ignores
    # the type affinity, so a plain TIMESTAMP is fine there.
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    pending = [
        ("enrichment_source",  "ALTER TABLE recruiters ADD COLUMN enrichment_source VARCHAR(50) NOT NULL DEFAULT ''"),
        ("apollo_enriched_at", f"ALTER TABLE recruiters ADD COLUMN apollo_enriched_at {ts_type}"),
        # Extra Apollo people-match details mapped onto the recruiter row.
        ("secondary_email",      "ALTER TABLE recruiters ADD COLUMN secondary_email VARCHAR(255) NOT NULL DEFAULT ''"),
        ("address",              "ALTER TABLE recruiters ADD COLUMN address TEXT NOT NULL DEFAULT ''"),
        ("city",                 "ALTER TABLE recruiters ADD COLUMN city VARCHAR(120) NOT NULL DEFAULT ''"),
        ("state",                "ALTER TABLE recruiters ADD COLUMN state VARCHAR(120) NOT NULL DEFAULT ''"),
        ("country",              "ALTER TABLE recruiters ADD COLUMN country VARCHAR(120) NOT NULL DEFAULT ''"),
        ("company_linkedin_url", "ALTER TABLE recruiters ADD COLUMN company_linkedin_url TEXT NOT NULL DEFAULT ''"),
        # Company HQ location from the Apollo organization match — merged onto the
        # job's company_country/company_state at insert time (display-time filter).
        ("company_state",        "ALTER TABLE recruiters ADD COLUMN company_state VARCHAR(120) NOT NULL DEFAULT ''"),
        ("company_country",      "ALTER TABLE recruiters ADD COLUMN company_country VARCHAR(120) NOT NULL DEFAULT ''"),
        # Global outreach opt-out mirror (source of truth is email_suppressions).
        ("unsubscribed",         "ALTER TABLE recruiters ADD COLUMN unsubscribed BOOLEAN NOT NULL DEFAULT FALSE"),
        ("unsubscribed_at",      f"ALTER TABLE recruiters ADD COLUMN unsubscribed_at {ts_type}"),
        # Recruiter Contact Finder provenance (app/services/recruiter_finder_service.py).
        ("source_label",         "ALTER TABLE recruiters ADD COLUMN source_label VARCHAR(60) NOT NULL DEFAULT ''"),
        ("requested_by",         "ALTER TABLE recruiters ADD COLUMN requested_by VARCHAR(120)"),
        # Apollo person id learned from a people/match — maps an async phone delivery
        # (apollo_phone_service) back to the harvest recruiter. Mirrored in alembic 0033.
        ("apollo_person_id",     "ALTER TABLE recruiters ADD COLUMN apollo_person_id VARCHAR(60)"),
    ]
    for name, ddl in pending:
        if name not in existing_cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("recruiters_column_added", column=name)
    # Postgres and SQLite (>=3.8) both support IF NOT EXISTS on CREATE INDEX.
    sync_conn.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS ix_recruiters_apollo_person_id ON recruiters (apollo_person_id)"
    ))


def _ensure_llm_calls_columns(sync_conn) -> None:
    """One-time, idempotent migration for the pre-existing llm_calls table so it
    can also hold ad-hoc outreach LLM calls: add the `call_type` purpose tag and
    drop NOT NULL on `run_id` (outreach generations have no harvest run). Mirrors
    the other _ensure_* helpers — create_all never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    if "llm_calls" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table from the model
    columns = {c["name"]: c for c in inspector.get_columns("llm_calls")}
    if "call_type" not in columns:
        sync_conn.execute(sa_text(
            "ALTER TABLE llm_calls ADD COLUMN call_type VARCHAR(30) NOT NULL DEFAULT 'harvest'"
        ))
        logger.info("llm_calls_column_added", column="call_type")
    # Drop NOT NULL on run_id so outreach calls can be stored with run_id=NULL.
    # Postgres-only: SQLite can't ALTER a column's nullability, but a fresh
    # SQLite DB already gets nullable=True straight from the model via create_all.
    if sync_conn.dialect.name == "postgresql":
        run_id_col = columns.get("run_id")
        if run_id_col is not None and not run_id_col.get("nullable", True):
            sync_conn.execute(sa_text("ALTER TABLE llm_calls ALTER COLUMN run_id DROP NOT NULL"))
            logger.info("llm_calls_run_id_nullable")


def _ensure_companies_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for columns added to the
    pre-existing companies table (the cached Apollo organization id). Mirrors the
    other _ensure_* helpers — create_all never alters an existing table. Mirrored
    in alembic 0022."""
    inspector = sa_inspect(sync_conn)
    if "companies" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table from the model
    existing_cols = {c["name"] for c in inspector.get_columns("companies")}
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    pending = [
        ("apollo_org_id",          "ALTER TABLE companies ADD COLUMN apollo_org_id VARCHAR(64) NOT NULL DEFAULT ''"),
        ("apollo_org_resolved_at", f"ALTER TABLE companies ADD COLUMN apollo_org_resolved_at {ts_type}"),
    ]
    for name, ddl in pending:
        if name not in existing_cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("companies_column_added", column=name)


def _ensure_harvest_runs_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for columns added to the
    pre-existing harvest_runs table. Mirrors the other _ensure_* helpers —
    create_all never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    if "harvest_runs" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table from the model
    existing_cols = {c["name"] for c in inspector.get_columns("harvest_runs")}
    # report_pending: a user-stopped run persists its jobs but defers its report
    # email; the next successful run merges those jobs in and clears the flag.
    # FALSE is a portable boolean default on PostgreSQL and SQLite (>=3.23).
    if "report_pending" not in existing_cols:
        sync_conn.execute(sa_text(
            "ALTER TABLE harvest_runs ADD COLUMN report_pending BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        logger.info("harvest_runs_column_added", column="report_pending")
    # source_status: per-source live status (state/count/message/error) for a
    # multi-source run — GET /harvest-status `sources`. Nullable, no default
    # (older runs stay NULL). JSONB on PostgreSQL; SQLite gives JSON TEXT
    # affinity. Mirrored in alembic 0019.
    if "source_status" not in existing_cols:
        json_type = "JSONB" if sync_conn.dialect.name == "postgresql" else "JSON"
        sync_conn.execute(sa_text(
            f"ALTER TABLE harvest_runs ADD COLUMN source_status {json_type}"
        ))
        logger.info("harvest_runs_column_added", column="source_status")
    # scrape_completed_at + phase_timings: the run stays "running" through the
    # post-harvest Resdex/outreach phase; scrape end + per-phase seconds are
    # recorded separately. Nullable, no default. Mirrored in alembic 0027.
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    json_type = "JSONB" if sync_conn.dialect.name == "postgresql" else "JSON"
    for col, col_type in (
        ("scrape_completed_at", ts_type),
        ("phase_timings",       json_type),
        ("apollo_usage",        json_type),
        # When the 24h phone-outreach insights email went out (the periodic sweep
        # in app/services/phone_insights_service.py stamps it). Mirrored in 0033.
        ("phone_insights_sent_at", ts_type),
    ):
        if col not in existing_cols:
            sync_conn.execute(sa_text(f"ALTER TABLE harvest_runs ADD COLUMN {col} {col_type}"))
            logger.info("harvest_runs_column_added", column=col)


def _ensure_apollo_phone_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing Apollo phone
    tables: apollo_phone_requests gained purpose / source / linkedin_url
    (harvest-enrichment phones), apollo_webhook_events
    gained reprocessed_at / reprocess_note (the backfill). Mirrors alembic 0033 —
    create_all never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    tables = set(inspector.get_table_names())
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    if "apollo_phone_requests" in tables:
        cols = {c["name"] for c in inspector.get_columns("apollo_phone_requests")}
        pending = [
            ("purpose", "ALTER TABLE apollo_phone_requests ADD COLUMN purpose VARCHAR(20) NOT NULL DEFAULT 'finder'"),
            ("source", "ALTER TABLE apollo_phone_requests ADD COLUMN source VARCHAR(40) NOT NULL DEFAULT 'contact_finder'"),
            ("linkedin_url", "ALTER TABLE apollo_phone_requests ADD COLUMN linkedin_url TEXT"),
            ("scraped_job_id", "ALTER TABLE apollo_phone_requests ADD COLUMN scraped_job_id VARCHAR(36)"),
        ]
        for name, ddl in pending:
            if name not in cols:
                sync_conn.execute(sa_text(ddl))
                logger.info("apollo_phone_requests_column_added", column=name)
    if "apollo_webhook_events" in tables:
        cols = {c["name"] for c in inspector.get_columns("apollo_webhook_events")}
        pending = [
            ("reprocessed_at", f"ALTER TABLE apollo_webhook_events ADD COLUMN reprocessed_at {ts_type}"),
            ("reprocess_note", "ALTER TABLE apollo_webhook_events ADD COLUMN reprocess_note TEXT NOT NULL DEFAULT ''"),
        ]
        for name, ddl in pending:
            if name not in cols:
                sync_conn.execute(sa_text(ddl))
                logger.info("apollo_webhook_events_column_added", column=name)


def _ensure_email_outreach_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for columns added to the
    pre-existing email_outreach table (channel / follow-up threading / provider
    message id / Mailjet delivery engagement). Mirrors the other _ensure_* helpers
    — create_all never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    if "email_outreach" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the columns
    existing_cols = {c["name"] for c in inspector.get_columns("email_outreach")}
    # PostgreSQL uses TIMESTAMPTZ; SQLite ignores the type affinity so plain
    # TIMESTAMP is fine there (mirrors _ensure_recruiter_columns).
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    pending = [
        ("channel",             "ALTER TABLE email_outreach ADD COLUMN channel VARCHAR(20) NOT NULL DEFAULT 'email'"),
        ("outreach_kind",       "ALTER TABLE email_outreach ADD COLUMN outreach_kind VARCHAR(20) NOT NULL DEFAULT 'initial'"),
        ("parent_outreach_id",  "ALTER TABLE email_outreach ADD COLUMN parent_outreach_id VARCHAR(36)"),
        ("provider_message_id", "ALTER TABLE email_outreach ADD COLUMN provider_message_id VARCHAR(255)"),
        # Mailjet delivery engagement — nullable, updated by the event webhook.
        ("delivery_status",     "ALTER TABLE email_outreach ADD COLUMN delivery_status VARCHAR(20)"),
        ("delivered_at",        f"ALTER TABLE email_outreach ADD COLUMN delivered_at {ts_type}"),
        ("opened_at",           f"ALTER TABLE email_outreach ADD COLUMN opened_at {ts_type}"),
        ("bounced_at",          f"ALTER TABLE email_outreach ADD COLUMN bounced_at {ts_type}"),
        ("replied_at",          f"ALTER TABLE email_outreach ADD COLUMN replied_at {ts_type}"),
        # Full ordered event trail (JSON list). Postgres accepts JSON; SQLite gives
        # it TEXT affinity — both fine for a JSON-serialised list.
        ("events",              "ALTER TABLE email_outreach ADD COLUMN events JSON"),
        # Rendered HTML part as actually delivered (signature card included);
        # NULL for LinkedIn rows and pre-existing sends. Mirrored in alembic 0009.
        ("body_html",           "ALTER TABLE email_outreach ADD COLUMN body_html TEXT"),
        # Real send-attempt time (app-set for sent AND failed rows), distinct from
        # created_at (insert time) and delivered_at (success-only). Alembic 0012.
        ("sent_at",             f"ALTER TABLE email_outreach ADD COLUMN sent_at {ts_type}"),
        # Normalized source posting URL — cross-run posting-dedup backstop.
        # Alembic 0013. Indexed below (for the posting_already_emailed lookup).
        ("job_url",             "ALTER TABLE email_outreach ADD COLUMN job_url VARCHAR(500)"),
        # Initial-email template id (outreach_templates) — per-template reply stats.
        # Alembic 0048. Indexed below.
        ("template_id",         "ALTER TABLE email_outreach ADD COLUMN template_id VARCHAR(40)"),
    ]
    for name, ddl in pending:
        if name not in existing_cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("email_outreach_column_added", column=name)
    # Index the posting-dedup key on pre-existing tables (create_all makes it on a
    # fresh DB). IF NOT EXISTS is portable on PostgreSQL and SQLite.
    sync_conn.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS ix_email_outreach_job_url ON email_outreach (job_url)"
    ))
    # Recipient lookup for the one-initial-email-per-address-per-day guard
    # (auto_outreach_service / outreach_log_service.recipient_emailed_since). Alembic 0020.
    sync_conn.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS ix_email_outreach_to_email_lower ON email_outreach (lower(to_email))"
    ))
    # Per-template reply-rate stats (GET /outreach/template-stats). Alembic 0048.
    sync_conn.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS ix_email_outreach_template_id ON email_outreach (template_id)"
    ))


def _ensure_outreach_replies_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing outreach_replies
    table. is_auto_reply tags auto-generated replies (OOO, delivery notifications)
    so they don't count as real prospect replies."""
    inspector = sa_inspect(sync_conn)
    if "outreach_replies" not in inspector.get_table_names():
        return
    existing_cols = {c["name"] for c in inspector.get_columns("outreach_replies")}
    pending = [
        ("is_auto_reply", "ALTER TABLE outreach_replies ADD COLUMN is_auto_reply BOOLEAN NOT NULL DEFAULT FALSE"),
    ]
    for name, ddl in pending:
        if name not in existing_cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("outreach_replies_column_added", column=name)


def _ensure_recruiter_finder_jobs_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing
    recruiter_finder_jobs table. `personas` stores the ordered, newline-joined
    "Who to look up" roles a bulk upload was started with — the enrichment worker
    walks them top-to-bottom per company and reveals the first role that yields a
    contact. Mirrors the other _ensure_* helpers (and alembic 0018) — create_all
    never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    if "recruiter_finder_jobs" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the column
    cols = {c["name"] for c in inspector.get_columns("recruiter_finder_jobs")}
    if "personas" not in cols:
        sync_conn.execute(sa_text(
            "ALTER TABLE recruiter_finder_jobs ADD COLUMN personas TEXT NOT NULL DEFAULT ''"
        ))
        logger.info("recruiter_finder_jobs_column_added", column="personas")


def _ensure_recruiter_finder_items_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing
    recruiter_finder_items table: `phone_status` (PENDING while Apollo's async phone
    webhook is outstanding, then VERIFIED/PUBLIC/NOT_FOUND…) and `apollo_person_id`
    (correlates the delivery). Mirrors alembic 0023 — create_all never alters an
    existing table."""
    inspector = sa_inspect(sync_conn)
    if "recruiter_finder_items" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the columns
    cols = {c["name"] for c in inspector.get_columns("recruiter_finder_items")}
    pending = [
        ("phone_status", "ALTER TABLE recruiter_finder_items ADD COLUMN phone_status VARCHAR(20) NOT NULL DEFAULT ''"),
        ("apollo_person_id", "ALTER TABLE recruiter_finder_items ADD COLUMN apollo_person_id VARCHAR(60)"),
    ]
    for name, ddl in pending:
        if name not in cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("recruiter_finder_items_column_added", column=name)


def _ensure_phone_call_logs_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing phone_call_logs
    table: the call outcome, its outcome-specific details and the proof of call
    (the call-log popup). Mirrors alembic 0031 — create_all never alters an
    existing table."""
    inspector = sa_inspect(sync_conn)
    if "phone_call_logs" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the columns
    cols = {c["name"] for c in inspector.get_columns("phone_call_logs")}
    pending = [
        ("call_outcome", "ALTER TABLE phone_call_logs ADD COLUMN call_outcome VARCHAR(40) NOT NULL DEFAULT ''"),
        ("outcome_details", "ALTER TABLE phone_call_logs ADD COLUMN outcome_details TEXT NOT NULL DEFAULT ''"),
        ("proof", "ALTER TABLE phone_call_logs ADD COLUMN proof TEXT NOT NULL DEFAULT ''"),
    ]
    for name, ddl in pending:
        if name not in cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("phone_call_logs_column_added", column=name)
    _ensure_phone_call_logs_owner(sync_conn, cols)


def _ensure_phone_call_logs_owner(sync_conn, cols: set[str]) -> None:
    """phone_call_logs.assigned_to_user_id (FK users.id, indexed): the owner of each
    call record. Added once to a pre-existing table and backfilled from called_by_email
    (case-insensitive match to users.email); later boots skip. Mirrors alembic 0036."""
    if "assigned_to_user_id" in cols:
        return
    sync_conn.execute(sa_text(
        "ALTER TABLE phone_call_logs ADD COLUMN assigned_to_user_id VARCHAR(36) "
        "REFERENCES users(id) ON DELETE SET NULL"
    ))
    sync_conn.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS ix_phone_call_logs_assigned_to_user_id "
        "ON phone_call_logs (assigned_to_user_id)"
    ))
    filled = sync_conn.execute(sa_text(_PHONE_OWNER_BACKFILL)).rowcount
    logger.info("phone_call_logs_column_added", column="assigned_to_user_id", backfilled=filled)


def _ensure_phone_contact_keys(sync_conn) -> None:
    """Per-contact call history keys numbers by their trailing 10 digits
    (phone_verification_service.normalize_phone = contact_keys.phone_key). One-time,
    idempotent: re-key phone_contact_flags rows still on the old all-digits key, merging
    rows that collapse onto one (tenant, key) — rekey_phone_contact_flags — and, on
    PostgreSQL, index phone_call_logs by (tenant_id, that key). Mirrors alembic 0040."""
    from app.services.phone_verification_service import rekey_phone_contact_flags

    changed = rekey_phone_contact_flags(sync_conn)
    if changed:
        logger.info("phone_contact_flags_rekeyed", rows=changed)
    if sync_conn.dialect.name == "postgresql" and "phone_call_logs" in set(
        sa_inspect(sync_conn).get_table_names()
    ):
        sync_conn.execute(sa_text(
            "CREATE INDEX IF NOT EXISTS ix_phone_call_logs_tenant_phone_key ON phone_call_logs "
            "(tenant_id, right(regexp_replace(phone, '\\D', '', 'g'), 10))"
        ))


# Owner of legacy call rows = the user whose email logged them (no match → NULL).
_PHONE_OWNER_BACKFILL = (
    "UPDATE phone_call_logs SET assigned_to_user_id = ("
    " SELECT u.id FROM users u WHERE lower(u.email) = lower(phone_call_logs.called_by_email)"
    " LIMIT 1) "
    "WHERE assigned_to_user_id IS NULL AND called_by_email <> ''"
)


def _ensure_users_role_column(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN for the pre-existing users table: `role`
    ("user" | "admin"). Every existing user becomes "user"; promote admins with
    scripts/set_user_role.py or the User roles page. Mirrors alembic 0034."""
    inspector = sa_inspect(sync_conn)
    if "users" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the column
    cols = {c["name"] for c in inspector.get_columns("users")}
    if "role" not in cols:
        sync_conn.execute(sa_text(
            "ALTER TABLE users ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'user'"
        ))
        logger.info("users_column_added", column="role")


def _ensure_roles(sync_conn) -> None:
    """Seed the roles table (SEED_ROLES: admin / business_lead / user — label and
    description re-synced every boot), normalise users.role to a lower-case seeded key
    (an unknown hand-edited value falls back to "user"; "Admin " stays admin), then on
    PostgreSQL add the users.role → roles.name FK to a pre-existing users table.
    Idempotent. Mirrors alembic 0036."""
    from app.models.auth import SEED_ROLES, USER_ROLE

    inspector = sa_inspect(sync_conn)
    tables = set(inspector.get_table_names())
    if "roles" not in tables or "users" not in tables:
        return
    for r in SEED_ROLES:
        updated = sync_conn.execute(sa_text(
            "UPDATE roles SET label = :label, description = :description WHERE name = :name"
        ), r).rowcount
        if not updated:
            sync_conn.execute(sa_text(
                "INSERT INTO roles (name, label, description) VALUES (:name, :label, :description)"
            ), r)
            logger.info("role_seeded", role=r["name"])
    sync_conn.execute(sa_text(
        "UPDATE users SET role = lower(trim(role)) WHERE role <> lower(trim(role))"
    ))
    demoted = sync_conn.execute(sa_text(
        "UPDATE users SET role = :fallback WHERE role NOT IN (SELECT name FROM roles)"
    ), {"fallback": USER_ROLE}).rowcount
    if demoted:
        logger.warning("users_unknown_role_reset", count=demoted, role=USER_ROLE)
    if sync_conn.dialect.name != "postgresql":
        return
    has_fk = any(fk.get("referred_table") == "roles" for fk in inspector.get_foreign_keys("users"))
    if not has_fk:
        sync_conn.execute(sa_text(
            "ALTER TABLE users ADD CONSTRAINT fk_users_role_roles FOREIGN KEY (role) "
            "REFERENCES roles (name) ON UPDATE CASCADE"
        ))
        logger.info("users_role_fk_added")


def _ensure_active_leads_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing active_leads
    table: hold/active status plus the mandatory hold comment (who and when).
    Mirrors the other _ensure_* helpers and alembic 0045."""
    inspector = sa_inspect(sync_conn)
    if "active_leads" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the columns
    existing_cols = {c["name"] for c in inspector.get_columns("active_leads")}
    ts_type = "TIMESTAMPTZ" if sync_conn.dialect.name == "postgresql" else "TIMESTAMP"
    pending = [
        ("status",        "ALTER TABLE active_leads ADD COLUMN status VARCHAR(10) NOT NULL DEFAULT 'active'"),
        ("hold_comment",  "ALTER TABLE active_leads ADD COLUMN hold_comment TEXT"),
        ("hold_by_email", "ALTER TABLE active_leads ADD COLUMN hold_by_email VARCHAR(255)"),
        ("hold_by_name",  "ALTER TABLE active_leads ADD COLUMN hold_by_name VARCHAR(255)"),
        ("hold_at",       f"ALTER TABLE active_leads ADD COLUMN hold_at {ts_type}"),
    ]
    for name, ddl in pending:
        if name not in existing_cols:
            sync_conn.execute(sa_text(ddl))
            logger.info("active_leads_column_added", column=name)


def _ensure_resdex_searches_columns(sync_conn) -> None:
    """One-time, idempotent ADD COLUMN backfill for the pre-existing resdex_searches
    table: `contact_source` — the origin of the outreach contact that triggered the
    search (job_post | recruiter_profile | apollo | apollo_hr), shown as a badge on
    the job detail page (alembic 0024); `tier_queries` — all T1..T3 queries + filters
    built for the search (alembic 0035). create_all never alters an existing table."""
    inspector = sa_inspect(sync_conn)
    if "resdex_searches" not in inspector.get_table_names():
        return  # brand-new DB — create_all already made this table with the column
    cols = {c["name"] for c in inspector.get_columns("resdex_searches")}
    if "contact_source" not in cols:
        sync_conn.execute(sa_text(
            "ALTER TABLE resdex_searches ADD COLUMN contact_source VARCHAR(30) NOT NULL DEFAULT ''"
        ))
        logger.info("resdex_searches_column_added", column="contact_source")
    if "tier_queries" not in cols:
        sync_conn.execute(sa_text("ALTER TABLE resdex_searches ADD COLUMN tier_queries JSON"))
        logger.info("resdex_searches_column_added", column="tier_queries")


def _backfill_scraped_jobs_location(sync_conn) -> None:
    """One-time data backfill: populate country/state on pre-existing scraped_jobs
    rows by re-parsing their free-text `location` (app/core/location.py).

    Rows harvested before location parsing was wired into bulk_insert_scraped_jobs
    have country=''/state='' even when their `location` clearly names a country
    (e.g. "Cairo, Cairo, Egypt"). New inserts already set these. Idempotent: only
    rows still missing BOTH country and state are considered, and only those whose
    location actually parses to something are UPDATEd — so after the first pass the
    only rows re-examined are genuinely unparseable ones (e.g. "Remote"), which is
    cheap. Company HQ location (company_country/state) is NOT backfilled here — it
    needs the Apollo/scraping waterfall and fills on the next harvest of a company."""
    from app.core.location import parse_location

    inspector = sa_inspect(sync_conn)
    if "scraped_jobs" not in inspector.get_table_names():
        return
    cols = {c["name"] for c in inspector.get_columns("scraped_jobs")}
    if not {"country", "state", "location"} <= cols:
        return  # columns not present yet (ensure-columns runs before this)

    rows = sync_conn.execute(sa_text(
        "SELECT id, location FROM scraped_jobs "
        "WHERE (country = '' OR country IS NULL) AND (state = '' OR state IS NULL) "
        "AND location IS NOT NULL AND location <> ''"
    )).fetchall()
    updated = 0
    for row_id, location in rows:
        _, st, ctry = parse_location(location or "")
        if not st and not ctry:
            continue
        sync_conn.execute(
            sa_text("UPDATE scraped_jobs SET country = :c, state = :s WHERE id = :id"),
            {"c": ctry, "s": st, "id": row_id},
        )
        updated += 1
    if updated:
        logger.info("scraped_jobs_location_backfilled", rows=updated)


# ── Multi-tenancy (see app/models/tenant.py) ────────────────────────────────
# Content tables that carry a tenant_id and get an RLS policy. `users` also gets
# tenant_id (below) but NOT RLS (auth lookups must always resolve). `companies`
# is a global public cache and stays untenanted.
_TENANT_CONTENT_TABLES = [
    "harvest_runs", "scraped_jobs", "llm_calls", "reenrichment_tasks",
    "harvest_jobs", "harvest_results", "email_outreach", "outreach_replies",
    "recruiters", "recruiter_discovery_runs", "email_suppressions",
    # Recruiter Contact Finder (recruiter_finder_usage is a standalone counter scoped
    # by explicit tenant_id in SQL, like apollo_daily_usage — so NOT listed here).
    "recruiter_finder_jobs", "recruiter_finder_items", "recruiter_finder_reveal_log",
    # Async Apollo phone requests (apollo_webhook_events is a global diagnostics log —
    # not listed).
    "apollo_phone_requests",
    # Resdex candidate matching (resdex_daily_usage is a global counter — not listed).
    "resdex_searches", "resdex_candidates", "resdex_candidate_emails",
    # Phone call verification log (Harvested Jobs "Verify mobile number").
    "phone_call_logs",
    # Phone-level flags set by logged calls (invalid / do-not-call / warm).
    "phone_contact_flags",
    # Company classification overrides + editable keyword lists (alembic 0041).
    "company_overrides", "classification_keywords",
    # Job comments (My Workspace "Comments" column; alembic 0043).
    "job_comments",
    # Active leads (My Workspace "Convert" → Active Leads page; alembic 0044).
    "active_leads",
    # Reminders calendar (alembic 0046).
    "reminders",
]


def _ensure_tenant_columns(sync_conn) -> None:
    """Idempotent ADD COLUMN tenant_id on the pre-existing content tables + users
    (create_all never alters an existing table). The column DEFAULT 'internal'
    backfills every existing row to the internal tenant; then index it."""
    inspector = sa_inspect(sync_conn)
    tables = set(inspector.get_table_names())
    for table in _TENANT_CONTENT_TABLES + ["users"]:
        if table not in tables:
            continue  # brand-new DB — create_all already made it with tenant_id
        cols = {c["name"] for c in inspector.get_columns(table)}
        if "tenant_id" not in cols:
            sync_conn.execute(sa_text(
                f"ALTER TABLE {table} ADD COLUMN tenant_id VARCHAR(40) NOT NULL DEFAULT 'internal'"
            ))
            logger.info("tenant_id_column_added", table=table)
        # Portable IF NOT EXISTS (PostgreSQL + SQLite >= 3.8). Matches the model's
        # index name convention so create_all on a fresh DB is a no-op here.
        sync_conn.execute(sa_text(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_tenant_id ON {table} (tenant_id)"
        ))


def _ensure_email_suppressions_scope(sync_conn) -> None:
    """email_suppressions went from one row per address to one per (tenant_id, email,
    reason) — a do-not-call row is tenant-scoped (app/models/suppression.py). Idempotent:
    swap the old UNIQUE index on email for a plain one, then add the composite unique
    index. Runs after _ensure_tenant_columns (needs tenant_id). Mirrors alembic 0042."""
    inspector = sa_inspect(sync_conn)
    if "email_suppressions" not in inspector.get_table_names():
        return
    for ix in inspector.get_indexes("email_suppressions"):
        if ix["name"] == "ix_email_suppressions_email" and ix.get("unique"):
            sync_conn.execute(sa_text("DROP INDEX ix_email_suppressions_email"))
            logger.info("email_suppressions_email_unique_dropped")
    if sync_conn.dialect.name == "postgresql":
        for uc in inspector.get_unique_constraints("email_suppressions"):
            if uc.get("column_names") == ["email"] and uc.get("name"):
                sync_conn.execute(sa_text(
                    f'ALTER TABLE email_suppressions DROP CONSTRAINT "{uc["name"]}"'))
    sync_conn.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS ix_email_suppressions_email ON email_suppressions (email)"
    ))
    sync_conn.execute(sa_text(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_email_suppressions_tenant_email_reason "
        "ON email_suppressions (tenant_id, email, reason)"
    ))


def _ensure_tenants_seeded(sync_conn) -> None:
    """Upsert the seed tenants (internal / client_us / client_in). SEED_TENANTS is
    authoritative for name/type/region/config (there is no admin UI editing them),
    so existing rows are re-synced on every boot — a config change in code reaches
    an already-seeded DB on the next deploy. `is_active` is left untouched on
    existing rows: deactivation is a runtime decision, not a seed value."""
    import json as _json

    from app.models.tenant import SEED_TENANTS

    inspector = sa_inspect(sync_conn)
    if "tenants" not in inspector.get_table_names():
        return
    # A JSON column needs an explicit cast from a text-bound param on PostgreSQL;
    # SQLite stores JSON as TEXT so the plain param is fine.
    config_ph = "CAST(:config AS JSON)" if sync_conn.dialect.name == "postgresql" else ":config"
    for t in SEED_TENANTS:
        params = {"id": t["id"], "name": t["name"], "type": t["type"],
                  "region": t["region"], "config": _json.dumps(t["config"])}
        exists = sync_conn.execute(
            sa_text("SELECT 1 FROM tenants WHERE id = :id"), {"id": t["id"]}
        ).first()
        if exists:
            sync_conn.execute(
                sa_text(
                    "UPDATE tenants SET name = :name, type = :type, region = :region, "
                    f"config = {config_ph} WHERE id = :id"
                ),
                params,
            )
            continue
        sync_conn.execute(
            sa_text(
                "INSERT INTO tenants (id, name, type, region, config, is_active) "
                f"VALUES (:id, :name, :type, :region, {config_ph}, :is_active)"
            ),
            {**params, "is_active": True},
        )
        logger.info("tenant_seeded", tenant=t["id"])


_RLS_PREDICATE = (
    "current_setting('app.tenant_id', true) IS NULL "
    "OR current_setting('app.tenant_id', true) = '' "
    "OR current_setting('app.tenant_id', true) = '__all__' "
    "OR tenant_id = current_setting('app.tenant_id', true)"
)
# Stamped on each policy (COMMENT ON POLICY) so a later boot can tell the installed
# policy already has this exact definition — pg_policies.qual holds Postgres's
# re-deparsed form, which never matches the source text verbatim.
_RLS_POLICY_MARKER = (
    "tenant_isolation v:" + hashlib.sha256(_RLS_PREDICATE.encode()).hexdigest()[:16]
)


def _rls_tables_already_current(sync_conn) -> set[str]:
    """Content tables whose RLS is already fully in place: ENABLE + FORCE flags set
    (pg_class.relrowsecurity / relforcerowsecurity) and a ``tenant_isolation``
    policy (pg_policy) stamped with the current _RLS_POLICY_MARKER."""
    rows = sync_conn.execute(sa_text(
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
        "       obj_description(p.oid, 'pg_policy') AS note "
        "FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = current_schema() "
        "JOIN pg_policy p ON p.polrelid = c.oid AND p.polname = 'tenant_isolation' "
        "WHERE c.relkind IN ('r', 'p')"
    )).all()
    return {
        name for name, rls_on, rls_forced, note in rows
        if rls_on and rls_forced and note == _RLS_POLICY_MARKER
    }


def _ensure_rls_policies(sync_conn) -> None:
    """PostgreSQL-only: enable Row-Level Security on every content table so the DB
    itself refuses cross-tenant rows. The policy is PERMISSIVE when app.tenant_id
    is unset/'' (preserves current behaviour before Phase 1 binds it) and treats
    the '__all__' sentinel as full access (internal/admin). Once a per-tenant
    value is bound in get_db_session, reads/writes are auto-scoped.

    Idempotent and cheap on re-boot: a table whose flags are already set and whose
    policy carries the current definition marker is skipped, so the ALTER TABLE /
    DROP+CREATE POLICY (ACCESS EXCLUSIVE locks) only run when something changed.

    NOTE: FORCE makes the table *owner* subject to policies, but a PostgreSQL
    *superuser* still bypasses RLS entirely. If the app connects as the default
    (superuser) `harvest` role, RLS stays dormant and the app-level scoping helper
    is the effective guard; point the app at a non-superuser role to activate it."""
    if sync_conn.dialect.name != "postgresql":
        return
    current = _rls_tables_already_current(sync_conn)
    changed = 0
    for table in _TENANT_CONTENT_TABLES:
        if table in current:
            continue
        sync_conn.execute(sa_text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        sync_conn.execute(sa_text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        sync_conn.execute(sa_text(f"DROP POLICY IF EXISTS tenant_isolation ON {table}"))
        sync_conn.execute(sa_text(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING ({_RLS_PREDICATE}) WITH CHECK ({_RLS_PREDICATE})"
        ))
        sync_conn.execute(sa_text(
            f"COMMENT ON POLICY tenant_isolation ON {table} IS '{_RLS_POLICY_MARKER}'"
        ))
        changed += 1
    logger.info("rls_policies_ensured", tables=len(_TENANT_CONTENT_TABLES), changed=changed)


# Secrets still at their code defaults / webhook tokens left empty. Startup only
# WARNS about these (by decision) — it never refuses to boot.
_DEFAULT_SECRET_FIELDS = ("jwt_secret_key", "app_secret_key", "api_key")
_REQUIRED_WEBHOOK_TOKENS = (
    "brevo_webhook_token", "brevo_inbound_token", "apollo_webhook_token",
    "mailjet_webhook_token",
)


def _warn_insecure_settings(cfg) -> list[str]:
    """Log one loud warning per insecure setting and return the offending names.

    Flags JWT_SECRET_KEY / APP_SECRET_KEY / API_KEY still equal to their code
    defaults (only while auth is enabled) and empty webhook tokens (those webhooks
    then accept unauthenticated calls). Never raises — startup must not fail here."""
    flagged: list[str] = []
    fields = type(cfg).model_fields
    if cfg.auth_enabled:
        for name in _DEFAULT_SECRET_FIELDS:
            if getattr(cfg, name, None) == fields[name].default:
                flagged.append(name)
                logger.warning(
                    "insecure_default_secret",
                    setting=name.upper(),
                    message=f"{name.upper()} is still the built-in default — set a "
                            "strong random value in .env",
                )
    for name in _REQUIRED_WEBHOOK_TOKENS:
        if not (getattr(cfg, name, "") or "").strip():
            flagged.append(name)
            message = (f"{name.upper()} is empty — its webhook endpoint accepts "
                       "unauthenticated requests")
            if name == "brevo_inbound_token" and (cfg.brevo_webhook_token or "").strip():
                message = ("BREVO_INBOUND_TOKEN is empty — /outreach/inbound-reply falls "
                           "back to BREVO_WEBHOOK_TOKEN; set its own token")
            logger.warning("webhook_token_empty", setting=name.upper(), message=message)
    return flagged


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Startup: warn about insecure settings, launch browser pool + scheduler.
    Shutdown: clean up both."""
    logger.info("startup", env=settings.app_env, model=settings.extraction_llm_model)
    _warn_insecure_settings(settings)  # warn-only by decision; never blocks startup

    # Restore any in-flight job states from the previous process
    JobTracker.load_from_disk()

    # ── Database tables ────────────────────────────────────────────────────────
    # No migration tool — SQLAlchemy's create_all is idempotent (skips tables
    # that already exist), so this is safe to run on every startup.
    engine = get_engine(settings)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Dynamics 365 lead radar tables (d365_tenders / d365_signals / d365_crawl_log)
        # live on their own SQLModel metadata, not Base — create them separately.
        # Idempotent, mirrored by alembic 0047.
        await conn.run_sync(create_d365_tables)
        # create_all only creates missing tables — it never alters an
        # existing one, so columns added to the pre-existing scraped_jobs table
        # (recruiter_id, passed_filter, filter_reason) each need a one-time,
        # idempotent ADD COLUMN here.
        await conn.run_sync(_ensure_scraped_jobs_columns)
        # recruiters gained Apollo provenance columns (enrichment_source,
        # apollo_enriched_at) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_recruiter_columns)
        # llm_calls gained a call_type tag + nullable run_id so it can also hold
        # outreach (email/linkedin) generation calls, not just harvest calls.
        await conn.run_sync(_ensure_llm_calls_columns)
        # harvest_runs gained report_pending (deferred report for user-stopped
        # runs) and source_status (per-source live status) — same idempotent
        # ADD COLUMN treatment.
        await conn.run_sync(_ensure_harvest_runs_columns)
        # companies gained the cached Apollo organization id (apollo_org_id +
        # apollo_org_resolved_at) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_companies_columns)
        # email_outreach gained channel + follow-up threading (outreach_kind,
        # parent_outreach_id) + provider_message_id — same idempotent treatment.
        await conn.run_sync(_ensure_email_outreach_columns)
        # outreach_replies gained is_auto_reply (OOO / auto-responder tagging).
        await conn.run_sync(_ensure_outreach_replies_columns)
        # recruiter_finder_jobs gained personas (the ordered multi-select "Who to
        # look up" for a bulk upload) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_recruiter_finder_jobs_columns)
        # recruiter_finder_items gained phone_status + apollo_person_id (async Apollo
        # phone delivery) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_recruiter_finder_items_columns)
        # resdex_searches gained contact_source (origin of the contact that
        # triggered the search) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_resdex_searches_columns)
        # active_leads gained hold/active status + hold comment — same treatment.
        await conn.run_sync(_ensure_active_leads_columns)
        # phone_call_logs gained call_outcome + outcome_details + proof (the
        # call-log popup) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_phone_call_logs_columns)
        # One phone key everywhere (trailing 10 digits): re-key + merge old flag rows,
        # index the call-history key on Postgres. Idempotent.
        await conn.run_sync(_ensure_phone_contact_keys)
        # users gained role (user | admin) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_users_role_column)
        # roles table (admin / business_lead / user) seeded, users.role normalised to a
        # seeded key and tied to it with a FK — after the column exists, before any
        # login can insert a user.
        await conn.run_sync(_ensure_roles)
        # apollo_phone_requests gained purpose/source/linkedin_url and
        # apollo_webhook_events gained reprocessed_at/reprocess_note (harvest
        # enrichment phones + backfill) — same idempotent ADD COLUMN treatment.
        await conn.run_sync(_ensure_apollo_phone_columns)
        # Data backfill: re-parse country/state onto scraped_jobs rows harvested
        # before location parsing was wired (columns above exist but stayed empty).
        await conn.run_sync(_backfill_scraped_jobs_location)
        # Multi-tenancy: add tenant_id to every content table + users (backfilled
        # to 'internal'), seed the tenants, and install the RLS policies. Order
        # matters — columns first, then seed, then policies.
        await conn.run_sync(_ensure_tenant_columns)
        # email_suppressions: unique per (tenant, email, reason) — tenant-scoped DNC.
        await conn.run_sync(_ensure_email_suppressions_scope)
        await conn.run_sync(_ensure_tenants_seeded)
        await conn.run_sync(_ensure_rls_policies)

    # Reconcile stale 'running' runs left by a previous process (a harvest runs
    # in a detached task that doesn't survive a restart). Without this, the
    # single-flight guard's DB backstop would treat a dead run as active and
    # reject every new start with 409. Best-effort — never block startup.
    try:
        from app.services.harvest_run_service import HarvestRunService, db_write
        stale = await db_write(lambda db: HarvestRunService(db).fail_stale_running())
        if stale:
            logger.info("stale_running_runs_reconciled", count=stale)
    except Exception as exc:
        logger.warning("stale_run_reconcile_failed", error=str(exc))

    # Same reconcile for the Contact Finder's detached enrichment jobs — a restart
    # orphans any running/queued job, so fail them (and their in-flight items) so a
    # retry can resume. Best-effort — never block startup.
    try:
        from app.services.recruiter_finder_service import fail_stale_jobs
        stale_finder = await fail_stale_jobs()
        if stale_finder:
            logger.info("stale_finder_jobs_reconciled", count=stale_finder)
    except Exception as exc:
        logger.warning("stale_finder_reconcile_failed", error=str(exc))

    # Re-check stored replies still filed as human ones against the current auto-reply
    # detection (OOO / auto-responders captured before a pattern was known), moving them
    # to Auto-replies and fixing their send's replied_at. Idempotent; best-effort.
    try:
        from app.services.harvest_run_service import db_write
        from app.services.outreach_reply_service import reclassify_auto_replies
        await db_write(reclassify_auto_replies, timeout=120)
    except Exception as exc:
        logger.warning("auto_reply_reclassify_failed", error=str(exc))

    # ── Playwright pool (optional — demo routes create their own browser) ─────
    # On Windows with --reload, uvicorn forces SelectorEventLoop which cannot
    # spawn Playwright's browser subprocess.  The pool is skipped gracefully;
    # scraper routes use run_in_proactor() to launch browsers in a worker thread.
    #
    # We temporarily install a custom asyncio exception handler to suppress the
    # "Task exception was never retrieved" noise that Playwright's internal
    # Connection.run() background Task emits when the subprocess fails on
    # SelectorEventLoop.  The handler is restored to default afterward.
    loop = asyncio.get_event_loop()
    if sys.platform == "win32":
        def _suppress_not_impl(loop, context):
            """Swallow NotImplementedError task noise; forward everything else to default."""
            if isinstance(context.get("exception"), NotImplementedError):
                return
            loop.default_exception_handler(context)
        loop.set_exception_handler(_suppress_not_impl)

    playwright_service = PlaywrightService(settings)
    try:
        await playwright_service.start()
        app.state.playwright = playwright_service
        logger.info("playwright_ready", pool_size=settings.playwright_pool_size)
    except NotImplementedError:
        logger.info(
            "playwright_pool_skipped",
            reason="SelectorEventLoop (uvicorn --reload on Windows) — scraper routes use ProactorEventLoop thread",
        )
        app.state.playwright = None
    except Exception as exc:
        logger.warning("playwright_pool_unavailable", error=str(exc))
        app.state.playwright = None
    finally:
        if sys.platform == "win32":
            loop.set_exception_handler(None)   # restore default handler

    # ── APScheduler ───────────────────────────────────────────────────────────
    scheduler = SchedulerService()
    scheduler.start()
    app.state.scheduler = scheduler

    # Apply schedule from config (if enabled)
    try:
        from app.services.config_service import ConfigService
        from app.routes.harvest_routes import _apply_schedule
        cfg = ConfigService().load()
        if cfg.schedule.enabled:
            await _apply_schedule(scheduler, cfg)
            logger.info("scheduler_schedule_applied", frequency=cfg.schedule.frequency)
    except Exception as exc:
        logger.warning("scheduler_setup_failed", error=str(exc))

    # Reply poller (DNS-free alternative to the Brevo inbound-parse webhook). Runs only
    # when REPLY_TRACKING_MODE is "imap" or "graph"; pulls new replies from the mailbox
    # on a timer and funnels them through the same capture pipeline the webhook uses.
    # imap → generic IMAP mailbox; graph → Microsoft 365 via Microsoft Graph.
    try:
        if settings.reply_tracking_mode == "imap":
            from app.services.imap_reply_poller import poll_once
            scheduler.schedule_reply_poll(
                job_fn           = poll_once,
                interval_seconds = settings.imap_poll_interval_seconds,
                enabled          = True,
                name             = "IMAP Reply Poller",
            )
        elif settings.reply_tracking_mode == "graph":
            from app.services.graph_reply_poller import poll_once
            scheduler.schedule_reply_poll(
                job_fn           = poll_once,
                interval_seconds = settings.graph_poll_interval_seconds,
                enabled          = True,
                name             = "Microsoft Graph Reply Poller",
            )
    except Exception as exc:
        logger.warning("reply_poll_setup_failed", error=str(exc))

    # Contact Finder async phones: expire requests Apollo never delivered within
    # APOLLO_PHONE_PENDING_TTL_MINUTES (linked statuses → NOT_FOUND). Cheap no-op when
    # nothing is pending, so it's registered unconditionally.
    try:
        from app.services.apollo_phone_service import expire_stale
        scheduler.schedule_interval_job(
            job_id           = "apollo_phone_expiry",
            job_fn           = expire_stale,
            interval_seconds = 600,
            name             = "Apollo phone request expiry",
        )
    except Exception as exc:
        logger.warning("apollo_phone_expiry_setup_failed", error=str(exc))

    # Phone outreach insights email, 24h after a multi-source run completes. Restart-
    # safe: state is harvest_runs.phone_insights_sent_at (the one-shot scheduled at run
    # end lives in the in-memory job store and is lost on restart).
    try:
        from app.services.phone_insights_service import send_due_phone_insights
        scheduler.schedule_interval_job(
            job_id           = "phone_insights_sweep",
            job_fn           = send_due_phone_insights,
            interval_seconds = 1800,
            name             = "Phone outreach insights (24h after run)",
        )
    except Exception as exc:
        logger.warning("phone_insights_sweep_setup_failed", error=str(exc))

    # Weekly harvest report — Fridays at 18:00 IST.
    try:
        from app.services.weekly_report_service import send_weekly_report
        scheduler.schedule_cron_job(
            job_id      = "weekly_harvest_report",
            job_fn      = send_weekly_report,
            day_of_week = "fri",
            hour        = 18,
            minute      = 0,
            timezone    = "Asia/Kolkata",
            name        = "Weekly harvest report (Fridays 18:00 IST)",
        )
    except Exception as exc:
        logger.warning("weekly_report_setup_failed", error=str(exc))

    # Apollo's own credit counter, read every 15 min (free call) so the harvest report
    # can show true "credits today" (diff vs. the last reading before IST midnight).
    try:
        from app.services.apollo_credit_usage import snapshot_job
        if settings.apollo_api_key:
            scheduler.schedule_interval_job(
                job_id           = "apollo_credit_snapshot",
                job_fn           = snapshot_job,
                interval_seconds = 900,
                name             = "Apollo credit usage snapshot",
            )
    except Exception as exc:
        logger.warning("apollo_credit_snapshot_setup_failed", error=str(exc))

    yield  # ← app runs here

    # ── Shutdown ──────────────────────────────────────────────────────────────
    try:
        await playwright_service.stop()
    except Exception:
        pass
    scheduler.stop()
    logger.info("shutdown_complete")


def create_app() -> FastAPI:
    """Build the FastAPI app: middleware, exception handlers and every router.

    Internal ``/api/v1/*`` routers are hidden from Swagger. Public routers require a
    logged-in user via ``get_current_user``, except auth and the provider webhooks
    (Mailjet events, Apollo phone delivery), which are guarded by URL tokens instead.
    Rate limiting is only added in production. Startup work lives in ``lifespan``.
    """
    app = FastAPI(
        title        = "AI Harvest Agent — Enterprise Job Intelligence Platform",
        version      = "1.0.0",
        description  = "",
        openapi_tags = [],
        docs_url     = "/docs",
        redoc_url    = None,
        openapi_url  = "/openapi.json",
        swagger_ui_parameters = {
            "defaultModelsExpandDepth": -1,
            "defaultModelExpandDepth":  -1,
            "defaultModelRendering":    "example",
            "docExpansion":             "full",
            "tryItOutEnabled":          True,
            "displayRequestDuration":   True,
            "filter":                   False,
            "showExtensions":           False,
            "showCommonExtensions":     False,
            "syntaxHighlight.theme":    "monokai",
        },
        lifespan = lifespan,
    )

    # ── Middleware ────────────────────────────────────────────────────────────
    app.add_middleware(
        CORSMiddleware,
        allow_origins    = settings.cors_origins_list,
        allow_credentials = True,
        allow_methods    = ["*"],
        allow_headers    = ["*"],
    )
    app.add_middleware(LoggingMiddleware)
    if settings.is_production:
        app.add_middleware(RateLimitMiddleware, requests_per_minute=60)

    # ── Exception Handlers ────────────────────────────────────────────────────
    app.add_exception_handler(HarvestException, harvest_exception_handler)  # type: ignore[arg-type]

    # ── Internal routers — hidden from Swagger ────────────────────────────────
    prefix = settings.api_v1_prefix
    app.include_router(health.router,            tags=["Health"],           include_in_schema=False)
    app.include_router(harvest.router,           prefix=f"{prefix}/harvest",        tags=["Harvest"],          include_in_schema=False)
    app.include_router(agents.router,            prefix=f"{prefix}/agents",         tags=["Agents"],           include_in_schema=False)
    app.include_router(tasks.router,             prefix=f"{prefix}/tasks",          tags=["Tasks"],            include_in_schema=False)
    app.include_router(job_parser.router,        prefix=f"{prefix}/jobs",           tags=["Job Parser"],       include_in_schema=False)
    app.include_router(linkedin_harvest.router,  prefix=f"{prefix}/jobs/linkedin",  tags=["LinkedIn Harvest"], include_in_schema=False)

    # ── Public endpoints (Swagger-visible) ────────────────────────────────────
    # auth_router stays open (login must be reachable pre-token). Every other
    # public router requires a logged-in user; when settings.auth_enabled is
    # False, get_current_user short-circuits to a dev user so these still work.
    protected = [Depends(get_current_user)]
    app.include_router(auth_router)                   # POST /auth/request-otp, /auth/verify-otp, GET /auth/me
    app.include_router(user_admin_router, dependencies=protected)             # GET /auth/users, PATCH /auth/users/{id}/role (admins only)
    app.include_router(frontend_router, dependencies=protected)               # GET /jobs, /lead-intelligence, /download/*, /health
    app.include_router(job_assignment_router, dependencies=protected)         # POST/DELETE /jobs/{id}/assign ("Assign to me")
    app.include_router(job_comment_router, dependencies=protected)            # /jobs/{id}/comments, /jobs/comments/latest (My Workspace)
    app.include_router(active_lead_router, dependencies=protected)            # POST /jobs/{id}/convert-lead, GET /jobs/leads/active (Active Leads)
    app.include_router(reminder_router, dependencies=protected)               # /reminders/items (Reminders calendar)
    app.include_router(job_edit_router, dependencies=protected)               # PATCH /jobs/{id} (edit job details)
    app.include_router(manual_job_router, dependencies=protected)             # POST /jobs/manual (Add job on My Workspace)
    app.include_router(company_classification_router, dependencies=protected) # /company-overrides, /classification-keywords (admins)
    app.include_router(phone_verification_router, dependencies=protected)     # /jobs/{id}/phone-verification, /phone-verifications/* (call log + follow-ups)
    app.include_router(run_harvest_agent_router, dependencies=protected)      # POST /run-harvest-agent, GET /harvest-status/{id}, /run-history
    app.include_router(linkedin_agent_router, dependencies=protected)         # POST /run-linkedin-agent  +  results endpoints
    app.include_router(linkedin_feed_router, dependencies=protected)          # POST /run-linkedin-feed-agent (Home Feed leads)
    app.include_router(harvest_agent_router, dependencies=protected)          # POST /run-harvest  +  management endpoints
    app.include_router(naukri_agent_router, dependencies=protected)           # POST /run-naukri-agent  +  results endpoints
    app.include_router(naukri_recruiter_router, dependencies=protected)       # /naukri-recruiter/* (recruiter session status/verify/login)
    app.include_router(login_required_router, dependencies=protected)         # /login-required (global "log in via Live Browser" banner)
    app.include_router(dice_agent_router, dependencies=protected)             # POST /run-dice-agent  +  dice results endpoints
    app.include_router(prospect_intelligence_router, dependencies=protected)  # POST /run-prospect-intelligence
    app.include_router(recruiter_discovery_router, dependencies=protected)    # POST /run-recruiter-discovery
    app.include_router(recruiter_finder_router, dependencies=protected)       # POST /recruiter-finder/* (Apollo Contact Finder)
    app.include_router(demand_router, dependencies=protected)                 # /demand/* (Demand Search: upload → Resdex candidates)
    app.include_router(lead_intelligence_router, dependencies=protected)      # POST /run-lead-intelligence, GET /lead-intelligence, /download/lead-intelligence/*
    app.include_router(outreach_router, dependencies=protected)               # POST /outreach/generate-email, /generate-linkedin, /send-email
    app.include_router(dynamic365_router, dependencies=protected)             # /dynamic365/* (RFP Discovery: connections, runs, requests, outreach drafts)
    # Mailjet delivery-event webhook — unauthenticated (Mailjet has no login
    # cookie); guarded by a shared token in the URL query instead.
    app.include_router(outreach_webhook_router)                               # POST /outreach/mailjet-events
    # Apollo async phone delivery — unauthenticated (Apollo has no login cookie);
    # guarded by APOLLO_WEBHOOK_TOKEN in the URL query instead.
    app.include_router(recruiter_finder_webhook_router)                       # POST /recruiter-finder/apollo-phone-webhook

    return app


app = create_app()
