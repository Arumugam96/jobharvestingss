"""Self-assignment of harvested jobs ("Assign to me" on the Harvested Jobs table).

A user claims a job for themselves, optionally with a note. Once claimed, the job
is locked to that user: everyone can still see the row (and who owns it) in
GET /jobs, but only the assignee (or an admin) can open its detail or run
outreach on it — the routes call ensure_job_access() before doing either. The
assignee can release the job again, and so can an admin; nobody else can.

Admins can also hand a LinkedIn Feed lead to a Business Lead
(assign_job_to_business_lead, POST /jobs/{id}/assign-to) while feed round-robin
(LINKEDIN_FEED_ROUND_ROBIN_ASSIGN) is off, and reject one after review
(reject_feed_lead / restore_feed_lead — kept but hidden, never deleted).

Identity is the user's email (users have no separate display name); the shown
name is derived from it at claim time. Matching is case-insensitive.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant_context import apply_tenant
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import ScrapedJobORM

NOTE_MAX_LEN = 1000


def display_name_from_email(email: str) -> str:
    """"Get's the name of the user using their email"."""
    local = (email or "").split("@", 1)[0]
    words = [w for w in local.replace("_", ".").replace("-", ".").split(".") if w]
    return " ".join(w.capitalize() for w in words) or email


def assignment_view(job: ScrapedJobORM) -> dict[str, Any] | None:
    """The `assigned_to` block of a job's API view; None when unassigned."""
    email = getattr(job, "assigned_to_email", None)
    if not email:
        return None
    assigned_at = getattr(job, "assigned_at", None)
    return {
        "email": email,
        "name": getattr(job, "assigned_to_name", "") or display_name_from_email(email),
        "assigned_at": assigned_at.isoformat() if assigned_at else None,
        "note": getattr(job, "assignment_note", "") or "",
    }


def _same_user(email: str | None, user: AuthenticatedUser) -> bool:
    """Case-insensitive match of an assignee email against the user; False if email is empty."""
    return bool(email) and email.lower() == (user.email or "").lower()


def ensure_job_access(assigned_to: dict[str, Any] | str | None, user: AuthenticatedUser) -> None:
    """Raise 403 when the job is assigned to someone other than `user`.

    Accepts either an assignment_view() block or the raw assigned_to_email.
    Admins bypass the lock: they can open and work on any assigned job (but
    the assignee or an admin can release it — see unassign_job)."""
    if not assigned_to or user.is_admin:
        return
    email = assigned_to.get("email") if isinstance(assigned_to, dict) else assigned_to
    if _same_user(email, user):
        return
    name = assigned_to.get("name") if isinstance(assigned_to, dict) else display_name_from_email(email)
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"This job is assigned to {name}. Only they can open or work on it.",
    )


async def assign_job(db: AsyncSession, job_id: str, user: AuthenticatedUser, note: str = "") -> ScrapedJobORM:
    """Claim `job_id` for `user` (or update the note if they already own it).

    A single conditional UPDATE, so two users clicking at once can't both win:
    it only matches while the job is unassigned or already the caller's. A new
    claim stamps assigned_at and clears the reminder dismissal (a fresh 7-day
    reminder); a note edit by the owner keeps both, so it never reschedules it."""
    note = (note or "").strip()[:NOTE_MAX_LEN]
    new_claim = or_(ScrapedJobORM.assigned_to_email.is_(None), ScrapedJobORM.assigned_to_email == "")
    stmt = apply_tenant(
        update(ScrapedJobORM)
        .where(
            ScrapedJobORM.id == job_id,
            or_(
                ScrapedJobORM.assigned_to_email.is_(None),
                func.lower(ScrapedJobORM.assigned_to_email) == (user.email or "").lower(),
            ),
        )
        .values(
            assigned_to_email=user.email,
            assigned_to_name=display_name_from_email(user.email),
            assigned_at=case((new_claim, datetime.now(timezone.utc)), else_=ScrapedJobORM.assigned_at),
            assignment_note=note,
            # A new manual claim is "" (manual — auto outreach then skips it); the
            # owner editing the note of an auto-assigned job keeps its source.
            assignment_source=case((new_claim, ""), else_=ScrapedJobORM.assignment_source),
            assignment_reminder_done_at=case(
                (new_claim, None), else_=ScrapedJobORM.assignment_reminder_done_at),
        ),
        ScrapedJobORM.tenant_id,
    )
    result = await db.execute(stmt)

    row = await db.execute(select(ScrapedJobORM).where(ScrapedJobORM.id == job_id))
    job = row.scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    if result.rowcount == 0:
        await db.refresh(job)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Already assigned to {job.assigned_to_name or display_name_from_email(job.assigned_to_email)}.",
        )
    await db.commit()
    await db.refresh(job)
    return job


async def unassign_job(db: AsyncSession, job_id: str, user: AuthenticatedUser) -> ScrapedJobORM:
    """Release `job_id`. The current assignee or an admin may do this (My Workspace
    "Unassign"); anyone else gets 403. Tenant-scoped: another tenant's job is a 404."""
    row = await db.execute(
        apply_tenant(select(ScrapedJobORM).where(ScrapedJobORM.id == job_id), ScrapedJobORM.tenant_id)
    )
    job = row.scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    if not job.assigned_to_email:
        return job
    if not user.is_admin and not _same_user(job.assigned_to_email, user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Only {job.assigned_to_name or job.assigned_to_email} or an admin can release this job.",
        )
    job.assigned_to_email = None
    job.assigned_to_name = ""
    job.assigned_at = None
    job.assignment_note = ""
    job.assignment_source = ""
    job.assignment_reminder_done_at = None
    await db.commit()
    await db.refresh(job)
    return job


async def assign_job_to_business_lead(
    db: AsyncSession, job_id: str, lead_email: str, admin: AuthenticatedUser, note: str = "",
) -> ScrapedJobORM:
    """Admin "Assign to Business Lead" for a LinkedIn Feed lead (POST /jobs/{id}/assign-to).

    Available while LINKEDIN_FEED_ROUND_ROBIN_ASSIGN is off (the default) — feed leads
    are then not dealt out automatically. ``lead_email`` must be an active Business
    Lead of the lead's tenant. An admin may reassign a lead someone already holds;
    re-picking the current owner only updates the note. Stored with
    assignment_source "admin". Raises 403 (not an admin), 404 (unknown job / other
    tenant), 409 (feed round-robin is on, or the lead was rejected) or 422 (not a feed lead / not a Business Lead)."""
    # Imported lazily: auto_assignment_service imports this module.
    from app.services.auto_assignment_service import (
        SOURCE_ADMIN,
        business_lead_email,
        feed_round_robin_enabled,
        is_feed_source,
    )

    if not admin.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")
    row = await db.execute(
        apply_tenant(select(ScrapedJobORM).where(ScrapedJobORM.id == job_id), ScrapedJobORM.tenant_id)
    )
    job = row.scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    if not is_feed_source(job.source):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Only LinkedIn Feed leads can be assigned to a Business Lead by an admin.",
        )
    if job.rejected_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This lead was rejected. Restore it before assigning it.",
        )
    if feed_round_robin_enabled():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="LinkedIn Feed leads are assigned round-robin "
                   "(LINKEDIN_FEED_ROUND_ROBIN_ASSIGN=true), so admin assignment is off.",
        )
    lead = await business_lead_email(db, lead_email or "", job.tenant_id)
    if lead is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"{(lead_email or '').strip() or 'That user'} is not an active Business Lead "
                   "of this lead's workspace.",
        )
    same_owner = (job.assigned_to_email or "").strip().lower() == lead.lower()
    job.assigned_to_email = lead
    job.assigned_to_name = display_name_from_email(lead)
    job.assignment_note = (note or "").strip()[:NOTE_MAX_LEN]
    job.assignment_source = SOURCE_ADMIN
    if not same_owner:  # a new owner gets a fresh claim time and 7-day reminder
        job.assigned_at = datetime.now(timezone.utc)
        job.assignment_reminder_done_at = None
    await db.commit()
    await db.refresh(job)
    return job


async def _feed_lead_for_review(db: AsyncSession, job_id: str, admin: AuthenticatedUser) -> ScrapedJobORM:
    """The LinkedIn Feed lead an admin reviews; 403 / 404 / 422 otherwise."""
    from app.services.auto_assignment_service import is_feed_source

    if not admin.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admins only")
    row = await db.execute(
        apply_tenant(select(ScrapedJobORM).where(ScrapedJobORM.id == job_id), ScrapedJobORM.tenant_id)
    )
    job = row.scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    if not is_feed_source(job.source):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Only LinkedIn Feed leads can be rejected.",
        )
    return job


def rejection_view(job: ScrapedJobORM) -> dict[str, Any] | None:
    """The `rejected` block of a job's API view; None when not rejected."""
    if job.rejected_at is None:
        return None
    email = job.rejected_by_email or ""
    return {
        "email": email,
        "name": display_name_from_email(email) if email else "",
        "rejected_at": job.rejected_at.isoformat(),
    }


async def reject_feed_lead(db: AsyncSession, job_id: str, admin: AuthenticatedUser) -> ScrapedJobORM:
    """Admin review action: reject a LinkedIn Feed lead (POST /jobs/{id}/reject).

    The row is kept, with the LLM's decision beside the admin's, but hidden from
    GET /jobs (unless review=rejected) and from auto-assignment / phone requests;
    a later feed run skips the same post. Undone by restore_feed_lead. Rejecting
    again keeps the first rejection. Raises 403 (not an admin), 404 (unknown job /
    other tenant) or 422 (not a LinkedIn Feed lead)."""
    job = await _feed_lead_for_review(db, job_id, admin)
    if job.rejected_at is None:
        job.rejected_at = datetime.now(timezone.utc)
        job.rejected_by_email = (admin.email or "").strip().lower()
        await db.commit()
        await db.refresh(job)
    return job


async def restore_feed_lead(db: AsyncSession, job_id: str, admin: AuthenticatedUser) -> ScrapedJobORM:
    """Undo an admin rejection (POST /jobs/{id}/restore): the lead shows in GET /jobs
    again. Same errors as reject_feed_lead."""
    job = await _feed_lead_for_review(db, job_id, admin)
    if job.rejected_at is not None:
        job.rejected_at = None
        job.rejected_by_email = None
        await db.commit()
        await db.refresh(job)
    return job
