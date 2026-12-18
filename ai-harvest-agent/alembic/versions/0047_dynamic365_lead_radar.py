"""Dynamics 365 lead radar (RFP Discovery page).

Adds d365_tenders, d365_signals and d365_crawl_log (app/dynamic365/models.py — SQLModel
tables on their own metadata, created at startup by app/main.py's lifespan via
app.dynamic365.db.create_tables). Public market data: NOT tenant-scoped.

Idempotent (safe alongside the startup create): only missing tables are created.

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-17

"""
from __future__ import annotations

from alembic import op

# revision identifiers, used by Alembic.
revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None

_TABLES = ("d365_crawl_log", "d365_signals", "d365_tenders")


def upgrade() -> None:
    from app.dynamic365.db import create_tables  # same DDL the app runs at startup

    create_tables(op.get_bind())


def downgrade() -> None:
    from sqlalchemy import inspect as sa_inspect

    existing = set(sa_inspect(op.get_bind()).get_table_names())
    for table in _TABLES:
        if table in existing:
            op.drop_table(table)
