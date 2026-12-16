"""Reminders (Reminders calendar page) — see app/models/reminder.py.

A user sees and changes the reminders they own (created); admins see and change
every reminder in the tenant. Request bodies are validated by the route models.

The calendar also shows phone-log reminders — the reminder time set when logging a
call (phone_call_logs.follow_up_due_at). Those stay in phone_call_logs (no copy
here): list_call_reminders only reads them, with the same owner scope, and they are
dismissed through the existing /phone-verifications/follow-ups/{id}/done.
"""
from __future__ import annotations

from datetime import date, time
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_context import apply_tenant, get_current_tenant_id
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import ScrapedJobORM
from app.models.phone_call_log import PhoneCallLogORM
from app.models.reminder import ReminderORM
from app.services.job_assignment_service import display_name_from_email
from app.services.phone_verification_service import call_view

ReminderKind = Literal[
    "Follow-up", "Call", "LinkedIn touch", "WhatsApp nudge",
    "Submission", "Interview", "Rate confirmation",
]
STATUS_PENDING = "pending"
LIST_MAX = 2000


def reminder_view(r: ReminderORM, user: AuthenticatedUser) -> dict[str, Any]:
    """API shape of one reminder (`date` YYYY-MM-DD, `time` HH:MM); `mine` = owned by `user`."""
    return {
        "id": r.id,
        "type": r.kind,
        "company": r.client,
        "title": r.title,
        "date": r.due_date.isoformat(),
        "time": r.due_time.strftime("%H:%M"),
        "poc": r.poc or "",
        "role": r.requirement or "",
        "note": r.note or "",
        "status": r.status or STATUS_PENDING,
        "owner": r.owner_name or display_name_from_email(r.owner_email or ""),
        "owner_email": r.owner_email or "",
        "mine": (r.owner_email or "").lower() == (user.email or "").lower(),
    }


async def list_reminders(db: AsyncSession, user: AuthenticatedUser) -> list[dict[str, Any]]:
    """The caller's reminders (every reminder in the tenant for admins), by date then time."""
    stmt = apply_tenant(
        select(ReminderORM)
        .order_by(ReminderORM.due_date, ReminderORM.due_time, ReminderORM.id)
        .limit(LIST_MAX),
        ReminderORM.tenant_id,
    )
    if not user.is_admin:
        stmt = stmt.where(func.lower(ReminderORM.owner_email) == (user.email or "").lower())
    return [reminder_view(r, user) for r in (await db.execute(stmt)).scalars()]


async def list_call_reminders(db: AsyncSession, user: AuthenticatedUser) -> list[dict[str, Any]]:
    """Phone-log reminders (not cleared) as call views plus company / job_title / mine —
    the caller's own calls, every caller's for admins. Soonest due first."""
    L = PhoneCallLogORM
    stmt = apply_tenant(
        select(L, ScrapedJobORM.company, ScrapedJobORM.job_title)
        .outerjoin(ScrapedJobORM, ScrapedJobORM.id == L.job_id)  # the job may be gone
        .where(L.follow_up_due_at.is_not(None), L.cleared_at.is_(None))
        .order_by(L.follow_up_due_at, L.id)
        .limit(LIST_MAX),
        L.tenant_id,
    )
    email = (user.email or "").lower()
    if not user.is_admin:
        stmt = stmt.where(func.lower(L.called_by_email) == email)
    return [
        {**call_view(row, proof_src=False), "company": company or "", "job_title": job_title or "",
         "mine": (row.called_by_email or "").lower() == email}
        for row, company, job_title in (await db.execute(stmt)).all()
    ]


async def create_reminder(db: AsyncSession, user: AuthenticatedUser, *, kind: str, client: str,
                          title: str, due_date: date, due_time: time, poc: str = "",
                          requirement: str = "", note: str = "") -> dict[str, Any]:
    """Create a pending reminder owned by the caller."""
    reminder = ReminderORM(
        tenant_id=get_current_tenant_id(),
        owner_email=user.email or "",
        owner_name=display_name_from_email(user.email or ""),
        kind=kind, client=client, title=title, due_date=due_date, due_time=due_time,
        poc=poc, requirement=requirement, note=note, status=STATUS_PENDING,
    )
    db.add(reminder)
    await db.commit()
    await db.refresh(reminder)
    return reminder_view(reminder, user)


async def update_reminder(db: AsyncSession, reminder_id: int, user: AuthenticatedUser, *,
                          new_status: str | None = None,
                          due_date: date | None = None) -> dict[str, Any]:
    """Mark done / reopen (`new_status`) and/or move (`due_date`, e.g. snooze) a reminder.
    404 when missing or another tenant's, 403 when the caller neither owns it nor is an admin."""
    stmt = apply_tenant(select(ReminderORM).where(ReminderORM.id == reminder_id),
                        ReminderORM.tenant_id)
    reminder = (await db.execute(stmt)).scalar_one_or_none()
    if reminder is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found")
    if not user.is_admin and (reminder.owner_email or "").lower() != (user.email or "").lower():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only the reminder's owner or an admin can change it.")
    if new_status is not None:
        reminder.status = new_status
    if due_date is not None:
        reminder.due_date = due_date
    await db.commit()
    await db.refresh(reminder)
    return reminder_view(reminder, user)
