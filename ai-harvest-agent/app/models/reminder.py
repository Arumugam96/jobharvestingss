"""Reminders — scheduled follow-ups, calls and submissions (Reminders calendar page).

  * reminders — one row per reminder: what is scheduled (kind) for which client,
    on which local date + time, with optional POC / requirement / note context.
    The owner is the user who created it. status is "pending" or "done".

Dates and times are the user's wall-clock values (no timezone), exactly as typed
in the form — the calendar shows them back unchanged. Tenant-scoped content table
(RLS + apply_tenant).
"""
from __future__ import annotations

from datetime import date, datetime, time

from sqlalchemy import Date, DateTime, Integer, String, Text, Time, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models.harvest import Base  # shared metadata — one create_all() for all tables


class ReminderORM(Base):
    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(
        String(40), nullable=False, server_default="'internal'", index=True
    )
    owner_email: Mapped[str] = mapped_column(String(255), nullable=False, default="", index=True)
    owner_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    client: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    due_time: Mapped[time] = mapped_column(Time, nullable=False)
    poc: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    requirement: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # "pending" or "done".
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default="pending", server_default="pending"
    )

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
