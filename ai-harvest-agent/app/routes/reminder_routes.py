"""
Reminder routes (Reminders calendar page) — see reminder_service.

Endpoints
─────────
GET   /reminders/items        — my reminders + my phone-log reminders (admins: everyone's)
POST  /reminders/items        — create a reminder (owned by the caller)
PATCH /reminders/items/{id}   — mark done / reopen {status} and/or move {date} (snooze)

Served under /reminders/ (sub-paths only) so a hard load of the bare /reminders
SPA page falls through to index.html in nginx, like /demand and /outreach.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

import structlog
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_user, get_db_session
from app.models.auth import AuthenticatedUser
from app.services import reminder_service as rs
from app.services.phone_mask_service import mask_blocked_phones

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/reminders", tags=["Reminders"])


class CreateReminderRequest(BaseModel):
    type: rs.ReminderKind = Field(..., description="What is scheduled.")
    company: str = Field(..., min_length=1, max_length=255, description="Client name.")
    title: str = Field(..., min_length=1, max_length=120)
    date: dt.date
    time: dt.time
    poc: str = Field("", max_length=255, description="Point of contact.")
    role: str = Field("", max_length=255, description="Requirement.")
    note: str = Field("", max_length=500)


class UpdateReminderRequest(BaseModel):
    status: Literal["pending", "done"] | None = None
    date: dt.date | None = Field(None, description="New date (snooze).")


@router.get("/items", summary="List reminders (Reminders calendar)")
async def list_reminders(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """`{"items": [reminder, ...], "calls": [call log, ...]}` — the caller's stand-alone
    reminders and phone-log reminders (call views with `follow_up_due_at`); every
    owner's for admins."""
    return {"items": await rs.list_reminders(db, current_user),
            "calls": await mask_blocked_phones(
                await rs.list_call_reminders(db, current_user), current_user, db)}


@router.post("/items", status_code=status.HTTP_201_CREATED, summary="Create a reminder")
async def create_reminder(
    body: CreateReminderRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    reminder = await rs.create_reminder(
        db, current_user, kind=body.type, client=body.company.strip(), title=body.title.strip(),
        due_date=body.date, due_time=body.time, poc=body.poc.strip(),
        requirement=body.role.strip(), note=body.note.strip(),
    )
    logger.info("reminder_created", reminder_id=reminder["id"], user=current_user.email)
    return reminder


@router.patch("/items/{reminder_id}", summary="Mark a reminder done / reopen it, or move its date",
              responses={403: {"description": "Not your reminder"},
                         404: {"description": "Reminder not found"}})
async def update_reminder(
    reminder_id: int,
    body: UpdateReminderRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    return await rs.update_reminder(db, reminder_id, current_user,
                                    new_status=body.status, due_date=body.date)
