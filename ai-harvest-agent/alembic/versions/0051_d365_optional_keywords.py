"""Dynamics 365 lead radar: unstarred keyword tags.

Adds optional_keywords (JSON list of the unstarred keywords whose paired search found the row)
to d365_tenders and d365_signals. Same DDL the app runs at startup
(app.dynamic365.db.ensure_columns); idempotent.

Revision ID: 0051
Revises: 0050
Create Date: 2026-12-29

"""
from __future__ import annotations

from alembic import op

# revision identifiers, used by Alembic.
revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from app.dynamic365.db import ensure_columns

    ensure_columns(op.get_bind())


def downgrade() -> None:
    from sqlalchemy import inspect as sa_inspect

    inspector = sa_inspect(op.get_bind())
    for table in ("d365_tenders", "d365_signals"):
        if table in inspector.get_table_names() and "optional_keywords" in {c["name"] for c in inspector.get_columns(table)}:
            op.drop_column(table, "optional_keywords")
