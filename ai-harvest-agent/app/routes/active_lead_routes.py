"""
Active lead routes (My Workspace "Convert" → Active Leads page) — see active_lead_service.

Endpoints
─────────
GET   /jobs/leads/active           — my active leads (admins: every lead), soonest due first
POST  /jobs/{id}/convert-lead      — convert a job {demand_count, due_date}
DELETE /jobs/leads/{lead_id}       — move a lead back to My Workspace (converter or admin)
POST  /jobs/leads/{lead_id}/hold     — put a lead on hold {comment} (comment required)
POST  /jobs/leads/{lead_id}/activate — make an on-hold lead active again

Converting honours the self-assignment lock (403 when the job is assigned to
someone else; admins pass). Served under /jobs/, which nginx already proxies for
fetch() calls.
"""
from __future__ import annotations

from datetime import date

import structlog
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_user, get_db_session
from app.models.auth import AuthenticatedUser
from app.services import active_lead_service as als

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Jobs & Leads"])


class ConvertLeadRequest(BaseModel):
    demand_count: int = Field(..., ge=1, le=als.DEMAND_MAX, description="Positions the client wants filled.")
    due_date: date = Field(..., description="Delivery date (YYYY-MM-DD), today or later.")


class HoldLeadRequest(BaseModel):
    comment: str = Field(..., min_length=1, max_length=als.HOLD_COMMENT_MAX,
                         description="Why the lead is on hold (required).")


@router.get("/jobs/leads/active", status_code=status.HTTP_200_OK,
            summary="List active leads (Active Leads page)")
async def list_active_leads(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """`{"items": [lead, ...]}` — the caller's leads; every lead in the tenant for admins."""
    return {"items": await als.list_leads(db, current_user)}


@router.post("/jobs/{job_id}/convert-lead", status_code=status.HTTP_201_CREATED,
             summary="Convert a job into an active lead",
             responses={403: {"description": "Assigned to someone else"}, 404: {"description": "Job not found"},
                        409: {"description": "Already converted"},
                        422: {"description": "Bad demand count or due date"}})
async def convert_job_to_lead(
    job_id: str,
    body: ConvertLeadRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    lead = await als.convert_job(db, job_id, current_user, body.demand_count, body.due_date)
    logger.info("job_converted_to_lead", job_id=job_id, user=current_user.email,
                demand_count=body.demand_count, due_date=body.due_date.isoformat())
    return lead


@router.delete("/jobs/leads/{lead_id}", status_code=status.HTTP_200_OK,
               summary="Move an active lead back to My Workspace",
               responses={403: {"description": "Not your lead"}, 404: {"description": "Lead not found"}})
async def revert_active_lead(
    lead_id: int,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Deletes the lead; the job shows in My Workspace again. Returns ``{"id", "job_id"}``."""
    removed = await als.revert_lead(db, lead_id, current_user)
    logger.info("active_lead_reverted", lead_id=lead_id, job_id=removed["job_id"], user=current_user.email)
    return removed


@router.post("/jobs/leads/{lead_id}/hold", status_code=status.HTTP_200_OK,
             summary="Put an active lead on hold (comment required)",
             responses={403: {"description": "Not your lead"}, 404: {"description": "Lead not found"},
                        409: {"description": "Already on hold"}, 422: {"description": "Missing comment"}})
async def hold_active_lead(
    lead_id: int,
    body: HoldLeadRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    lead = await als.hold_lead(db, lead_id, current_user, body.comment)
    logger.info("active_lead_held", lead_id=lead_id, user=current_user.email)
    return lead


@router.post("/jobs/leads/{lead_id}/activate", status_code=status.HTTP_200_OK,
             summary="Make an on-hold lead active again",
             responses={403: {"description": "Not your lead"}, 404: {"description": "Lead not found"},
                        409: {"description": "Already active"}})
async def activate_active_lead(
    lead_id: int,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    lead = await als.activate_lead(db, lead_id, current_user)
    logger.info("active_lead_activated", lead_id=lead_id, user=current_user.email)
    return lead
