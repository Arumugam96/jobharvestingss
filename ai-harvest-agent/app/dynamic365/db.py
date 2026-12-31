"""Database access for the lead radar: the main app's async engine (PostgreSQL in prod)."""
from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text as sa_text
from sqlalchemy.engine import Connection
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import get_settings as get_app_settings
from app.core.dependencies import get_engine
from app.dynamic365.models import CrawlLog, Signal, Tender, WebDomain

TABLES = [Tender.__table__, Signal.__table__, CrawlLog.__table__, WebDomain.__table__]
log = logging.getLogger(__name__)


def create_tables(conn: Connection) -> None:
    """Idempotent: creates the d365_* tables if missing, then adds columns introduced after
    a table was first created (create_all never alters an existing table). Run from
    app/main.py's lifespan; mirrored by alembic 0047/0048."""
    SQLModel.metadata.create_all(conn, tables=TABLES)
    ensure_columns(conn)


def ensure_columns(conn: Connection) -> None:
    """One-time, idempotent ADD COLUMN for d365_* tables created before a column existed."""
    inspector = sa_inspect(conn)
    tables = set(inspector.get_table_names())
    json_type = "JSON"  # JSON on PostgreSQL; SQLite stores it as TEXT affinity
    pending = [
        ("d365_tenders", "search_keywords", f"ALTER TABLE d365_tenders ADD COLUMN search_keywords {json_type}"),
        ("d365_signals", "search_keywords", f"ALTER TABLE d365_signals ADD COLUMN search_keywords {json_type}"),
        ("d365_tenders", "optional_keywords", f"ALTER TABLE d365_tenders ADD COLUMN optional_keywords {json_type}"),
        ("d365_signals", "optional_keywords", f"ALTER TABLE d365_signals ADD COLUMN optional_keywords {json_type}"),
    ]
    for table, column, ddl in pending:
        if table in tables and column not in {c["name"] for c in inspector.get_columns(table)}:
            conn.execute(sa_text(ddl))
            log.info("d365 column added: %s.%s", table, column)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """A session on the app's shared engine, for work inside or outside a request."""
    async with AsyncSession(get_engine(get_app_settings()), expire_on_commit=False) as session:
        yield session


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency."""
    async with session_scope() as session:
        yield session


def merge_keywords(*lists: list[str] | None) -> list[str]:
    """Union, first spelling wins, case-insensitive."""
    out: list[str] = []
    seen: set[str] = set()
    for kws in lists:
        for k in kws or []:
            key = k.strip().lower()
            if key and key not in seen:
                seen.add(key)
                out.append(k.strip())
    return out


async def touch_existing(session: AsyncSession, row: Tender | Signal) -> bool:
    """If a richer row is already saved for `row.uid` (as a tender or a signal), only add the
    keywords that found it again and return True."""
    for model in (Tender, Signal):
        old = (await session.exec(select(model).where(model.uid == row.uid))).first()
        if old and old.extraction_method != row.extraction_method:
            old.search_keywords = merge_keywords(old.search_keywords, row.search_keywords)
            old.optional_keywords = merge_keywords(old.optional_keywords, row.optional_keywords)
            session.add(old)
            return True
    return False


async def upsert(session: AsyncSession, row: Tender | Signal) -> None:
    """Insert or replace by `uid`. `search_keywords` and `optional_keywords` accumulate:
    re-reading a page (from another search, or the sources.yaml radar) never drops the
    keywords that found it."""
    model = type(row)
    existing = (await session.exec(select(model).where(model.uid == row.uid))).first()
    if existing:
        keywords = merge_keywords(existing.search_keywords, row.search_keywords)
        optional = merge_keywords(existing.optional_keywords, row.optional_keywords)
        for key, value in row.model_dump(exclude={"id"}).items():
            setattr(existing, key, value)
        existing.search_keywords = keywords
        existing.optional_keywords = optional
        session.add(existing)
    else:
        row.search_keywords = merge_keywords(row.search_keywords)
        row.optional_keywords = merge_keywords(row.optional_keywords)
        session.add(row)
