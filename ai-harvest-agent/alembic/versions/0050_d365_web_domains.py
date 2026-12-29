"""Dynamics 365 lead radar: web-search domain memory.

Adds d365_web_domains (domains web search learned to skip as sellers, or found leads on).
The app creates the same table at startup (app.dynamic365.db.create_tables); idempotent.

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-29

"""
from __future__ import annotations

from alembic import op

# revision identifiers, used by Alembic.
revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from sqlmodel import SQLModel

    from app.dynamic365.models import WebDomain

    SQLModel.metadata.create_all(op.get_bind(), tables=[WebDomain.__table__])


def downgrade() -> None:
    from sqlalchemy import inspect as sa_inspect

    if "d365_web_domains" in sa_inspect(op.get_bind()).get_table_names():
        op.drop_table("d365_web_domains")
