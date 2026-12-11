"""Active leads (My Workspace "Convert" → Active Leads page) — see app/models/active_lead.py.

Converting needs job access (ensure_job_access: the assignee, anyone on an
unassigned job, or an admin). A job converts once per tenant (409 on a repeat).
The Active Leads list shows a user the leads they converted; admins see every
lead in the tenant. Moving a lead back (revert_lead) deletes it — the job then
shows in My Workspace again, since the workspace only hides jobs with a lead.
Only the user who converted it, or an admin, may move it back.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_context import apply_tenant
from app.models.active_lead import ActiveLeadORM
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import ScrapedJobORM
from app.services.job_assignment_service import display_name_from_email, ensure_job_access

DEMAND_MAX = 10_000
LIST_MAX = 1000
HOLD_COMMENT_MAX = 2000
STATUS_ACTIVE = "active"
STATUS_HOLD = "hold"


def _poc_name(job: ScrapedJobORM | None) -> str:
    if job is None:
        return ""
    return (job.job_poster_name or "").strip() or (job.company_contact_name or "").strip()


def _same_user(email: str | None, user: AuthenticatedUser) -> bool:
    return bool(email) and email.lower() == (user.email or "").lower()


def can_revert(lead: ActiveLeadORM, user: AuthenticatedUser) -> bool:
    """Admins: any lead. Everyone else: only a lead they converted."""
    return user.is_admin or _same_user(lead.converted_by_email, user)


def lead_view(lead: ActiveLeadORM, job: ScrapedJobORM | None, user: AuthenticatedUser) -> dict[str, Any]:
    """API shape of one active lead (job fields are blank if the job row is gone)."""
    return {
        "id": lead.id,
        "job_id": lead.job_id,
        "job_title": job.job_title if job else "",
        "company": job.company if job else "",
        "source": job.source if job else "",
        "poc": _poc_name(job),
        "demand_count": lead.demand_count,
        "due_date": lead.due_date.isoformat() if lead.due_date else None,
        "converted_by_email": lead.converted_by_email or "",
        "converted_by_name": lead.converted_by_name or display_name_from_email(lead.converted_by_email or ""),
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
        "status": lead.status or STATUS_ACTIVE,
        "hold_comment": lead.hold_comment or "",
        "hold_by_name": lead.hold_by_name or display_name_from_email(lead.hold_by_email or ""),
        "hold_at": lead.hold_at.isoformat() if lead.hold_at else None,
        "can_revert": can_revert(lead, user),
    }


def _validate(demand_count: int, due_date: date) -> None:
    if demand_count < 1 or demand_count > DEMAND_MAX:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Demand count must be between 1 and {DEMAND_MAX}.")
    if due_date < date.today():
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="Due date cannot be in the past.")


async def convert_job(db: AsyncSession, job_id: str, user: AuthenticatedUser,
                      demand_count: int, due_date: date) -> dict[str, Any]:
    """Convert `job_id` into an active lead. 404 missing job, 403 locked job,
    409 already converted, 422 bad demand/due date."""
    _validate(demand_count, due_date)
    stmt = apply_tenant(select(ScrapedJobORM).where(ScrapedJobORM.id == job_id), ScrapedJobORM.tenant_id)
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    ensure_job_access(job.assigned_to_email, user)

    existing = apply_tenant(
        select(ActiveLeadORM.id).where(ActiveLeadORM.job_id == job_id), ActiveLeadORM.tenant_id,
    )
    if (await db.execute(existing)).first() is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="This job is already an active lead.")

    lead = ActiveLeadORM(
        tenant_id=job.tenant_id,
        job_id=job_id,
        demand_count=demand_count,
        due_date=due_date,
        converted_by_email=user.email or "",
        converted_by_name=display_name_from_email(user.email or ""),
    )
    db.add(lead)
    try:
        await db.commit()
    except IntegrityError:
        # Two clicks raced past the check above; the unique constraint caught it.
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="This job is already an active lead.") from None
    await db.refresh(lead)
    return lead_view(lead, job, user)


async def list_leads(db: AsyncSession, user: AuthenticatedUser) -> list[dict[str, Any]]:
    """Active leads, soonest due first: the user's own, or every lead for an admin."""
    stmt = (
        select(ActiveLeadORM, ScrapedJobORM)
        .outerjoin(ScrapedJobORM, (ScrapedJobORM.id == ActiveLeadORM.job_id)
                   & (ScrapedJobORM.tenant_id == ActiveLeadORM.tenant_id))
        .order_by(ActiveLeadORM.due_date.asc(), ActiveLeadORM.id.desc())
        .limit(LIST_MAX)
    )
    stmt = apply_tenant(stmt, ActiveLeadORM.tenant_id)
    if not user.is_admin:
        stmt = stmt.where(func.lower(ActiveLeadORM.converted_by_email) == (user.email or "").lower())
    rows = (await db.execute(stmt)).all()
    return [lead_view(lead, job, user) for lead, job in rows]


async def revert_lead(db: AsyncSession, lead_id: int, user: AuthenticatedUser) -> dict[str, Any]:
    """Move a lead back to My Workspace by deleting it. 404 missing (or another
    tenant's) lead, 403 when the caller neither converted it nor is an admin.
    Returns ``{"id", "job_id"}`` of the removed lead."""
    stmt = apply_tenant(select(ActiveLeadORM).where(ActiveLeadORM.id == lead_id), ActiveLeadORM.tenant_id)
    lead = (await db.execute(stmt)).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active lead not found")
    if not can_revert(lead, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only the user who converted this lead or an admin can move it back.")
    removed = {"id": lead.id, "job_id": lead.job_id}
    await db.delete(lead)
    await db.commit()
    return removed


async def _editable_lead(db: AsyncSession, lead_id: int, user: AuthenticatedUser) -> ActiveLeadORM:
    """The lead, if the caller converted it or is an admin (404 / 403 otherwise)."""
    stmt = apply_tenant(select(ActiveLeadORM).where(ActiveLeadORM.id == lead_id), ActiveLeadORM.tenant_id)
    lead = (await db.execute(stmt)).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Active lead not found")
    if not can_revert(lead, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only the user who converted this lead or an admin can change it.")
    return lead


async def _view_with_job(db: AsyncSession, lead: ActiveLeadORM, user: AuthenticatedUser) -> dict[str, Any]:
    stmt = select(ScrapedJobORM).where(ScrapedJobORM.id == lead.job_id,
                                       ScrapedJobORM.tenant_id == lead.tenant_id)
    job = (await db.execute(stmt)).scalar_one_or_none()
    return lead_view(lead, job, user)


async def hold_lead(db: AsyncSession, lead_id: int, user: AuthenticatedUser, comment: str) -> dict[str, Any]:
    """Put a lead on hold with a required comment (422 blank, 409 already on hold)."""
    comment = (comment or "").strip()
    if not comment:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="A comment is required to put a lead on hold.")
    if len(comment) > HOLD_COMMENT_MAX:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Comment must be {HOLD_COMMENT_MAX} characters or fewer.")
    lead = await _editable_lead(db, lead_id, user)
    if lead.status == STATUS_HOLD:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This lead is already on hold.")
    lead.status = STATUS_HOLD
    lead.hold_comment = comment
    lead.hold_by_email = user.email or ""
    lead.hold_by_name = display_name_from_email(user.email or "")
    lead.hold_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(lead)
    return await _view_with_job(db, lead, user)


async def activate_lead(db: AsyncSession, lead_id: int, user: AuthenticatedUser) -> dict[str, Any]:
    """Make an on-hold lead active again and clear its hold comment (409 if already active)."""
    lead = await _editable_lead(db, lead_id, user)
    if (lead.status or STATUS_ACTIVE) == STATUS_ACTIVE:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This lead is already active.")
    lead.status = STATUS_ACTIVE
    lead.hold_comment = None
    lead.hold_by_email = None
    lead.hold_by_name = None
    lead.hold_at = None
    await db.commit()
    await db.refresh(lead)
    return await _view_with_job(db, lead, user)
