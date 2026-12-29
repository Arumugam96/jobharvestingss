"""
Job self-assignment routes ("Assign to me" on the Harvested Jobs table).

Endpoints
─────────
POST   /jobs/{id}/assign — claim the job for the current user (optional note);
                           409 if someone else already holds it
DELETE /jobs/{id}/assign — release the job; the assignee or an admin may do this
POST   /jobs/{id}/assign-to — admin: give a LinkedIn Feed lead to a Business Lead
                           (while LINKEDIN_FEED_ROUND_ROBIN_ASSIGN is off)
POST   /jobs/{id}/reject  — admin: reject a LinkedIn Feed lead after review (kept, hidden)
POST   /jobs/{id}/restore — admin: undo that rejection
GET    /jobs/assignment-reminders/summary — how many of my self-assigned jobs
                           reached N days (default 7) without a dismissed reminder
POST   /jobs/assignment-reminders/dismiss — dismiss every reminder due now

Both return {"job_id", "assigned_to"} where assigned_to is
{email, name, assigned_at, note} or null. See job_assignment_service.
"""
from __future__ import annotations

import structlog
from fastapi import APIRouter, Body, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_user, get_db_session, require_admin
from app.models.auth import AuthenticatedUser
from app.services.assignment_reminder_service import dismiss_due, due_summary
from app.services.job_assignment_service import (
    NOTE_MAX_LEN,
    assign_job,
    assign_job_to_business_lead,
    assignment_view,
    reject_feed_lead,
    rejection_view,
    restore_feed_lead,
    unassign_job,
)

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Jobs & Leads"])


class AssignJobRequest(BaseModel):
    note: str = Field(default="", max_length=NOTE_MAX_LEN, description="Optional comment shown with the assignment.")


@router.post(
    "/jobs/{job_id}/assign",
    status_code=status.HTTP_200_OK,
    summary="Assign a job to me",
    responses={404: {"description": "Job not found"}, 409: {"description": "Assigned to someone else"}},
)
async def assign_job_to_me(
    job_id: str,
    body: AssignJobRequest = Body(default_factory=AssignJobRequest),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Claim the job for the current user, optionally with a note shown beside the assignment.

    Calling it again on a job you already hold just updates the note. Returns
    `{"job_id", "assigned_to"}`; 404 if the job does not exist, 409 if someone else holds it.
    """
    job = await assign_job(db, job_id, current_user, body.note)
    logger.info("job_assigned", job_id=job_id, user=current_user.email)
    return {"job_id": job_id, "assigned_to": assignment_view(job)}


class AssignToLeadRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255, description="The Business Lead's email.")
    note: str = Field(default="", max_length=NOTE_MAX_LEN, description="Optional comment shown with the assignment.")


@router.post(
    "/jobs/{job_id}/assign-to",
    status_code=status.HTTP_200_OK,
    summary="Assign a LinkedIn Feed lead to a Business Lead (admins only)",
    responses={
        403: {"description": "Not an admin"},
        404: {"description": "Job not found"},
        409: {"description": "Feed round-robin is on (LINKEDIN_FEED_ROUND_ROBIN_ASSIGN=true)"},
        422: {"description": "Not a LinkedIn Feed lead, or not an active Business Lead"},
    },
)
async def assign_job_to_lead(
    job_id: str,
    body: AssignToLeadRequest,
    current_user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Give a LinkedIn Feed lead to one of its workspace's active Business Leads, with
    an optional note. Admins may reassign a lead someone already holds. Returns
    `{"job_id", "assigned_to"}` like POST /jobs/{id}/assign."""
    job = await assign_job_to_business_lead(db, job_id, body.email, current_user, body.note)
    logger.info("job_assigned_by_admin", job_id=job_id, admin=current_user.email,
                lead=job.assigned_to_email)
    return {"job_id": job_id, "assigned_to": assignment_view(job)}


@router.post(
    "/jobs/{job_id}/reject",
    status_code=status.HTTP_200_OK,
    summary="Reject a LinkedIn Feed lead after review (admins only)",
    responses={
        403: {"description": "Not an admin"},
        404: {"description": "Job not found"},
        422: {"description": "Not a LinkedIn Feed lead"},
    },
)
async def reject_feed_lead_route(
    job_id: str,
    current_user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Reject a LinkedIn Feed lead: kept in the database (with the LLM's decision) but
    hidden from Harvested Jobs; GET /jobs?review=rejected lists it, and
    POST /jobs/{id}/restore undoes it. Returns `{"job_id", "rejected": {...}}`."""
    job = await reject_feed_lead(db, job_id, current_user)
    logger.info("feed_lead_rejected", job_id=job_id, admin=current_user.email,
                company=job.company, title=job.job_title, feed_status=job.feed_status)
    return {"job_id": job.id, "rejected": rejection_view(job)}


@router.post(
    "/jobs/{job_id}/restore",
    status_code=status.HTTP_200_OK,
    summary="Undo the rejection of a LinkedIn Feed lead (admins only)",
    responses={
        403: {"description": "Not an admin"},
        404: {"description": "Job not found"},
        422: {"description": "Not a LinkedIn Feed lead"},
    },
)
async def restore_feed_lead_route(
    job_id: str,
    current_user: AuthenticatedUser = Depends(require_admin),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Show a rejected LinkedIn Feed lead in Harvested Jobs again.
    Returns `{"job_id", "rejected": null}`."""
    job = await restore_feed_lead(db, job_id, current_user)
    logger.info("feed_lead_restored", job_id=job_id, admin=current_user.email)
    return {"job_id": job.id, "rejected": None}


@router.delete(
    "/jobs/{job_id}/assign",
    status_code=status.HTTP_200_OK,
    summary="Release a job I assigned to myself",
    responses={403: {"description": "Assigned to someone else"}, 404: {"description": "Job not found"}},
)
async def unassign_job_route(
    job_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Release the job from the current user.

    Releasing an unassigned job is a no-op that still returns 200. Returns
    `{"job_id", "assigned_to": null}`; 404 if the job does not exist, 403 if another user holds it (admins may release any job).
    """
    job = await unassign_job(db, job_id, current_user)
    logger.info("job_unassigned", job_id=job_id, user=current_user.email)
    return {"job_id": job_id, "assigned_to": assignment_view(job)}


# Two path segments, so they never collide with GET /jobs/{job_id}.
@router.get(
    "/jobs/assignment-reminders/summary",
    status_code=status.HTTP_200_OK,
    summary="Count my self-assigned jobs due a reminder",
)
async def assignment_reminder_summary(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """`{"due", "days", "oldest_assigned_at"}`: jobs still assigned to me `days` (default 7)
    or more days after I claimed them, whose reminder I haven't dismissed. Polled by the bell."""
    return await due_summary(db, current_user)


@router.post(
    "/jobs/assignment-reminders/dismiss",
    status_code=status.HTTP_200_OK,
    summary="Dismiss my due self-assignment reminders",
)
async def dismiss_assignment_reminders(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Close every reminder due now. Each assignment reminds once; a new claim starts a new one."""
    updated = await dismiss_due(db, current_user)
    logger.info("assignment_reminders_dismissed", user=current_user.email, updated=updated)
    return {"updated": updated}
