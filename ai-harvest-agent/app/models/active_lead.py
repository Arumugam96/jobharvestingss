"""Active leads — My Workspace jobs converted into delivery demand.

  * active_leads — one row per converted job: how many positions the client wants
    (demand_count) and by when (due_date). Converting takes the job out of
    My Workspace (GET /jobs?assigned_to_me=true skips jobs with a row here) and
    lists it on the Active Leads page (GET /jobs/leads/active).

job_id is a soft link to scraped_jobs.id (no FK — run reconcile re-inserts job
rows, same as job_comments). One lead per job per tenant. Tenant-scoped content
table (RLS + apply_tenant).
"""
from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Date, DateTime, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.harvest import Base  # shared metadata — one create_all() for all tables


class ActiveLeadORM(Base):
    __tablename__ = "active_leads"
    __table_args__ = (
        UniqueConstraint("tenant_id", "job_id", name="uq_active_leads_tenant_job"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(40), nullable=False, server_default="'internal'", index=True
    )
    # scraped_jobs.id — soft link (no FK; run reconcile reinserts job rows).
    job_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    demand_count: Mapped[int] = mapped_column(Integer, nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False)
    converted_by_email: Mapped[str] = mapped_column(String(255), nullable=False, default="", index=True)
    converted_by_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # "active" or "hold". Putting a lead on hold needs a comment (why); making it
    # active again clears the hold fields.
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="active", server_default="active")
    hold_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    hold_by_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    hold_by_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    hold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
