"""Reminders calendar.

Adds reminders (app/models/reminder.py): one row per scheduled follow-up / call /
submission — kind, client, title, local due_date + due_time, optional poc /
requirement / note, status ("pending" | "done"), owned by its creator.
Tenant-scoped content table (RLS + apply_tenant).

Idempotent (safe alongside the app's startup create_all, which builds this new
table). Portable DDL (PostgreSQL + SQLite).

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-16

"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import inspect as sa_inspect

from alembic import op

# revision identifiers, used by Alembic.
revision = "0046"
down_revision = "0045"
branch_labels = None
depends_on = None

_TABLE = "reminders"


def upgrade() -> None:
    if _TABLE in set(sa_inspect(op.get_bind()).get_table_names()):
        return  # create_all (or a prior run) already made it
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(length=40), nullable=False, server_default="internal"),
        sa.Column("owner_email", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("owner_name", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("kind", sa.String(length=30), nullable=False),
        sa.Column("client", sa.String(length=255), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("due_date", sa.Date(), nullable=False),
        sa.Column("due_time", sa.Time(), nullable=False),
        sa.Column("poc", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("requirement", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=10), nullable=False, server_default="pending"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_reminders_tenant_id", _TABLE, ["tenant_id"])
    op.create_index("ix_reminders_owner_email", _TABLE, ["owner_email"])
    op.create_index("ix_reminders_due_date", _TABLE, ["due_date"])


def downgrade() -> None:
    if _TABLE in set(sa_inspect(op.get_bind()).get_table_names()):
        op.drop_table(_TABLE)
