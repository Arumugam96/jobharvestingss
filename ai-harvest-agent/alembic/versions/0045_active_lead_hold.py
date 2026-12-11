"""Active leads: hold / active status with a mandatory hold comment.

Adds to active_leads:

  * status         — VARCHAR(10) NOT NULL DEFAULT 'active' ("active" | "hold").
  * hold_comment   — why the lead is on hold (required to put it on hold).
  * hold_by_email, hold_by_name, hold_at — who put it on hold, and when.

Making a lead active again clears the hold_* columns. Mirrored by
main._ensure_active_leads_columns (the app adds the columns at startup).
Idempotent. Portable DDL (PostgreSQL + SQLite).

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-11

"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import inspect as sa_inspect

from alembic import op

# revision identifiers, used by Alembic.
revision = "0045"
down_revision = "0044"
branch_labels = None
depends_on = None

_TABLE = "active_leads"
_COLUMNS = [
    sa.Column("status", sa.String(length=10), nullable=False, server_default="active"),
    sa.Column("hold_comment", sa.Text(), nullable=True),
    sa.Column("hold_by_email", sa.String(length=255), nullable=True),
    sa.Column("hold_by_name", sa.String(length=255), nullable=True),
    sa.Column("hold_at", sa.DateTime(timezone=True), nullable=True),
]


def upgrade() -> None:
    cols = {c["name"] for c in sa_inspect(op.get_bind()).get_columns(_TABLE)}
    for col in _COLUMNS:
        if col.name not in cols:
            op.add_column(_TABLE, col)


def downgrade() -> None:
    cols = {c["name"] for c in sa_inspect(op.get_bind()).get_columns(_TABLE)}
    for col in reversed(_COLUMNS):
        if col.name in cols:
            op.drop_column(_TABLE, col.name)
