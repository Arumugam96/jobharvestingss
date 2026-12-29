"""LinkedIn Feed review status on scraped_jobs.

Adds to scraped_jobs:

  * feed_status — VARCHAR(32) NOT NULL DEFAULT ''. The LinkedIn Feed review status
    (app/core/feed_status.py): chosen by the classifier LLM (hot_lead, warm_lead,
    vendor_opportunity, staffing_firm_post, bench_marketing, job_seeker, not_hiring,
    needs_review) or set by code (not_processed, extraction_failed, staffing_small,
    staffing_size_unknown). '' for every other source. Filtered by GET /jobs?review=.

Mirrored by main._ensure_scraped_jobs_columns (the app adds the column at startup).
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


def _has_column(table: str, column: str) -> bool:
    inspector = sa_inspect(op.get_bind())
    if table not in inspector.get_table_names():
        return False
    return column in {c["name"] for c in inspector.get_columns(table)}


def upgrade() -> None:
    if not _has_column("scraped_jobs", "feed_status"):
        op.add_column(
            "scraped_jobs",
            sa.Column("feed_status", sa.String(32), nullable=False, server_default=""),
        )


def downgrade() -> None:
    if _has_column("scraped_jobs", "feed_status"):
        op.drop_column("scraped_jobs", "feed_status")
