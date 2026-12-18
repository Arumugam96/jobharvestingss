"""Database access for the lead radar: the main app's async engine (PostgreSQL in prod)."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.engine import Connection
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import get_settings as get_app_settings
from app.core.dependencies import get_engine
from app.dynamic365.models import CrawlLog, Signal, Tender

TABLES = [Tender.__table__, Signal.__table__, CrawlLog.__table__]


def create_tables(conn: Connection) -> None:
    """Idempotent: creates the d365_* tables if missing (run from app/main.py's lifespan)."""
    SQLModel.metadata.create_all(conn, tables=TABLES)


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """A session on the app's shared engine, for work inside or outside a request."""
    async with AsyncSession(get_engine(get_app_settings()), expire_on_commit=False) as session:
        yield session


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency."""
    async with session_scope() as session:
        yield session


async def upsert(session: AsyncSession, row: Tender | Signal) -> None:
    """Insert or replace by `uid`."""
    model = type(row)
    existing = (await session.exec(select(model).where(model.uid == row.uid))).first()
    if existing:
        for key, value in row.model_dump(exclude={"id"}).items():
            setattr(existing, key, value)
        session.add(existing)
    else:
        session.add(row)
