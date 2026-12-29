"""LinkedIn Feed review: status and admin rejection on scraped_jobs.

Adds to scraped_jobs:

  * feed_status — VARCHAR(32) NOT NULL DEFAULT ''. The LinkedIn Feed review status
    (app/core/feed_status.py): chosen by the classifier LLM (hot_lead, warm_lead,
    vendor_opportunity, staffing_firm_post, bench_marketing, job_seeker, not_hiring,
    needs_review) or set by code (not_processed, extraction_failed, staffing_small,
    staffing_size_unknown). '' for every other source. Filtered by GET /jobs?review=.
  * rejected_at — TIMESTAMPTZ NULL, and rejected_by_email — TEXT NULL. An admin's
    "Reject" of a LinkedIn Feed lead after review (POST /jobs/{id}/reject): the row
    is kept but hidden from GET /jobs unless review=rejected, and a later feed run
    skips the same post. POST /jobs/{id}/restore clears both.

Mirrored by main._ensure_scraped_jobs_columns (the app adds the columns at startup).
Idempotent. Portable DDL (PostgreSQL + SQLite).

Note: two earlier revisions share the id "0048" (d365 search keywords and
email_outreach.template_id); this revision follows that id.

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-28

"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import inspect as sa_inspect

from alembic import op

# revision identifiers, used by Alembic.
revision = "0049"
down_revision = "0048"
branch_labels = None
depends_on = None

_COLUMNS = (
    sa.Column("feed_status", sa.String(32), nullable=False, server_default=""),
    sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("rejected_by_email", sa.Text(), nullable=True),
)


def _existing(table: str) -> set[str] | None:
    inspector = sa_inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    existing = _existing("scraped_jobs")
    if existing is None:
        return
    for column in _COLUMNS:
        if column.name not in existing:
            op.add_column("scraped_jobs", column.copy())


def downgrade() -> None:
    existing = _existing("scraped_jobs") or set()
    for column in reversed(_COLUMNS):
        if column.name in existing:
            op.drop_column("scraped_jobs", column.name)
