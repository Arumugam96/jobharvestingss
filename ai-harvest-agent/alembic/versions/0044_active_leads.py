"""Active leads (My Workspace "Convert" → Active Leads page).

Adds active_leads (app/models/active_lead.py): one row per converted job with its
demand_count and due_date.

  * tenant_id     — tenant-scoped content table (RLS + apply_tenant).
  * job_id        — soft link to scraped_jobs.id (no FK; reconcile re-inserts rows).
  * demand_count, due_date, converted_by_email, converted_by_name, created_at.
  * UNIQUE (tenant_id, job_id) — a job converts once.

Idempotent (safe alongside the app's startup create_all, which builds this new
table). Portable DDL (PostgreSQL + SQLite).

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-07

"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import inspect as sa_inspect

from alembic import op

# revision identifiers, used by Alembic.
revision = "0044"
down_revision = "0043"
branch_labels = None
depends_on = None

_TABLE = "active_leads"


def upgrade() -> None:
    bind = op.get_bind()
    if _TABLE in set(sa_inspect(bind).get_table_names()):
        return  # create_all (or a prior run) already made it
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(length=40), nullable=False, server_default="internal"),
        sa.Column("job_id", sa.String(length=36), nullable=False),
        sa.Column("demand_count", sa.Integer(), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("converted_by_email", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("converted_by_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "job_id", name="uq_active_leads_tenant_job"),
    )
    op.create_index("ix_active_leads_tenant_id", _TABLE, ["tenant_id"])
    op.create_index("ix_active_leads_job_id", _TABLE, ["job_id"])
    op.create_index("ix_active_leads_converted_by_email", _TABLE, ["converted_by_email"])


def downgrade() -> None:
    bind = op.get_bind()
    if _TABLE in set(sa_inspect(bind).get_table_names()):
        op.drop_table(_TABLE)
