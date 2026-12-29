"""Database tables (main app's PostgreSQL). Every extractor returns Tender and/or Signal rows.

Separate SQLModel metadata from the app's `Base`; app/main.py's lifespan creates these
tables (`d365_*`) with create_tables(). Not tenant-scoped: they hold public market data
(procurement notices, news, forum posts) shared by every workspace.

`uid` is the upsert key: the source URL, or `url#n` when one page yields several rows.
"""
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import JSON, Column, DateTime
from sqlmodel import Field, SQLModel


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _tz_column(index: bool = False) -> Column:
    # TIMESTAMPTZ: values are timezone-aware UTC (asyncpg rejects them in a plain TIMESTAMP)
    return Column(DateTime(timezone=True), nullable=False, index=index)


class Tender(SQLModel, table=True):
    """A public procurement notice (UK Find a Tender / Contracts Finder, UAE tender listings)."""

    __tablename__ = "d365_tenders"

    id: int | None = Field(default=None, primary_key=True)
    uid: str = Field(index=True, unique=True)
    source_url: str
    source_type: str  # matches the `type` in sources.yaml
    campaign: str = Field(index=True)  # uk_renewal | uae_einvoicing | intent | market_insights
    country: str = "UK"

    title: str
    reference: str | None = None  # buyer reference, e.g. RSH0090
    ocid: str | None = None
    notice_type: str | None = None  # e.g. "UK7: Contract details notice"
    status: str | None = None  # planned | tender | awarded | ...
    description: str | None = None

    buyer_name: str | None = Field(default=None, index=True)
    buyer_contact_name: str | None = None
    buyer_email: str | None = None
    buyer_phone: str | None = None
    buyer_address: str | None = None

    incumbent_supplier: str | None = None
    service_type: str | None = None  # support | implementation | upgrade_migration | consultancy | partner_framework
    d365_products: list[str] = Field(default_factory=list, sa_column=Column(JSON))

    value_amount: float | None = None
    value_currency: str | None = None

    published_date: date | None = None
    tender_deadline: date | None = None
    contract_start: date | None = None
    contract_end: date | None = None
    extension_end: date | None = None
    # Best estimate of when this will next be competed (computed in scoring.py)
    renewal_date: date | None = Field(default=None, index=True)

    extraction_method: str = "rules"  # ocds_api | cf_api | rules, with "+llm" when the LLM refined it
    # Keywords whose site search found this row (accumulated by db.upsert across runs);
    # empty for rows that only came from the configured sources.yaml pages.
    search_keywords: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Unstarred keywords whose (paired) search found this row, accumulated like search_keywords.
    # Never decides what is saved; it makes the keyword's table tag "strong" when the row's text
    # also mentions it (pipeline.optional_strength).
    optional_keywords: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    raw: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    fetched_at: datetime = Field(default_factory=_now, sa_column=_tz_column())


class Signal(SQLModel, table=True):
    """Non-tender evidence: forum posts, news, competitor offers."""

    __tablename__ = "d365_signals"

    id: int | None = Field(default=None, primary_key=True)
    uid: str = Field(index=True, unique=True)
    source_url: str
    source_type: str
    campaign: str = Field(index=True)
    kind: str  # forum_post | news | competitor
    country: str | None = None

    title: str
    organisation: str | None = None  # company the signal is about / the poster's company
    author: str | None = None
    posted_date: date | None = None
    summary: str | None = None

    intent: str | None = None  # partner_search | migration | e_invoicing | implementation | market_info
    from_system: str | None = None  # e.g. Dynamics GP
    to_system: str | None = None  # e.g. Business Central
    d365_products: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    key_facts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # [{"label": "...", "date": "YYYY-MM-DD"}]
    deadlines: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))

    extraction_method: str = "rules"
    search_keywords: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # see Tender
    optional_keywords: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # see Tender
    raw: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    fetched_at: datetime = Field(default_factory=_now, sa_column=_tz_column())


class WebDomain(SQLModel, table=True):
    """What web search has learned about a domain (web.py). `seller` domains (pages sorted as
    vendor/partner marketing at least twice, never a lead) are skipped before any LLM call in
    later runs; `lead_source` domains produced at least one saved lead (e.g. a tender site web
    search uncovered). A lead always wins: a domain with a lead is never a seller."""

    __tablename__ = "d365_web_domains"

    id: int | None = Field(default=None, primary_key=True)
    domain: str = Field(index=True, unique=True)
    status: str = "unknown"  # unknown | seller | lead_source
    vendor_hits: int = 0
    lead_hits: int = 0
    example_url: str | None = None
    updated_at: datetime = Field(default_factory=_now, sa_column=_tz_column())


class CrawlLog(SQLModel, table=True):
    """One row per source per ingest run, so failures are visible through the API."""

    __tablename__ = "d365_crawl_log"

    id: int | None = Field(default=None, primary_key=True)
    url: str = Field(index=True)
    source_type: str
    ok: bool
    rows: int = 0
    error: str | None = None
    ran_at: datetime = Field(default_factory=_now, sa_column=_tz_column(index=True))
