"""Outreach templates: record which initial-email template each send used.

Adds to email_outreach:

  * template_id — VARCHAR(40) NULL, indexed. The app/prompts/outreach_templates.py id
    ("classic" | "profile_offer" | "talent_market" | "short_direct" | "multi_role" |
    "vendor_onboarding" | "existing_client") the body was written from. NULL on
    follow-ups, LinkedIn rows and sends made before this column. Powers the
    per-template reply-rate stats (GET /outreach/template-stats).

Mirrored by main._ensure_email_outreach_columns (the app adds the column at startup).
Idempotent. Portable DDL (PostgreSQL + SQLite).

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-21

"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import inspect as sa_inspect

from alembic import op

# revision identifiers, used by Alembic.
revision = "0048"
down_revision = "0047"
branch_labels = None
depends_on = None

_TABLE = "email_outreach"
_INDEX = "ix_email_outreach_template_id"


def upgrade() -> None:
    insp = sa_inspect(op.get_bind())
    cols = {c["name"] for c in insp.get_columns(_TABLE)}
    if "template_id" not in cols:
        op.add_column(_TABLE, sa.Column("template_id", sa.String(length=40), nullable=True))
    if _INDEX not in {i["name"] for i in insp.get_indexes(_TABLE)}:
        op.create_index(_INDEX, _TABLE, ["template_id"])


def downgrade() -> None:
    insp = sa_inspect(op.get_bind())
    if _INDEX in {i["name"] for i in insp.get_indexes(_TABLE)}:
        op.drop_index(_INDEX, table_name=_TABLE)
    if "template_id" in {c["name"] for c in insp.get_columns(_TABLE)}:
        op.drop_column(_TABLE, "template_id")
