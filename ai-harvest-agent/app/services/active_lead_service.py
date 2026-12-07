"""Active leads (My Workspace "Convert" → Active Leads page) — see app/models/active_lead.py.

Converting needs job access (ensure_job_access: the assignee, anyone on an
unassigned job, or an admin). A job converts once per tenant (409 on a repeat).
The Active Leads list shows a user the leads they converted; admins see every
lead in the tenant.
"""
from __future__ import annotations

from datetime import date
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


def _poc_name(job: ScrapedJobORM | None) -> str:
    if job is None:
        return ""
    return (job.job_poster_name or "").strip() or (job.company_contact_name or "").strip()


def lead_view(lead: ActiveLeadORM, job: ScrapedJobORM | None) -> dict[str, Any]:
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
    return lead_view(lead, job)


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
    return [lead_view(lead, job) for lead, job in rows]
