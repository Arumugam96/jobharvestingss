"""
Manual job entry ("Add job" on My Workspace).

Endpoint
────────
POST /jobs/manual — create one job from a hand-filled form and assign it to the
                    caller. The job gets source "Manual" and its own small
                    harvest_runs row (source "Manual", status success), because
                    every scraped_jobs row needs a run; Manual runs never appear in
                    Run History (list_run_history only shows orchestrator + Feed
                    runs). The row goes through bulk_insert_scraped_jobs, so company
                    overrides, recruiter linking and location parsing apply exactly
                    as for a harvested job. It is then stamped as the caller's
                    manual claim (assign_job), so automated outreach skips it.

A job link that already exists in the tenant (normalize_job_url match) → 409 with
``{"detail": {"message", "existing_job_id"}}``. A blank link gets an internal
``manual://job/<uuid>`` id so the row still has a unique job_url.

Access: admins and business leads (same as PATCH /jobs/{id}); everyone else 403.
Returns ``{"job": <GET /jobs/{id} view>}`` with status 201.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_db_session, require_phone_logs_access
from app.core.job_url import normalize_job_url
from app.core.tenant_context import apply_tenant
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import ScrapedJobORM
from app.routes.job_edit_routes import HIRING_ENTITIES
from app.services.harvest_run_service import HarvestRunService, scraped_job_view
from app.services.job_assignment_service import assign_job

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Jobs & Leads"])

MANUAL_SOURCE = "Manual"
MANUAL_URL_PREFIX = "manual://job/"
WORK_MODES = ("remote", "hybrid", "onsite", "not_specified")
# Column limits (app/models/harvest_run.py) plus sane caps for Text columns.
_MAX_LEN = {
    "job_title": 500,
    "company": 500,
    "location": 500,
    "experience": 200,
    "salary": 200,
    "employment_type": 100,
    "job_url": 2000,
    "job_description": 50_000,
    "job_poster_name": 500,
    "job_poster_designation": 1000,
    "email_id": 320,
    "contact_number": 50,
}
_MAX_SKILLS = 50
_MAX_SKILL_LEN = 100
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Digits plus the usual phone punctuation; at least 7 digits.
_PHONE_RE = re.compile(r"^\+?[\d\s().-]+$")
_LIKE_ESCAPE = re.compile(r"([\\%_])")


class ManualJobRequest(BaseModel):
    """One hand-entered job. Only job_title and company are required."""

    job_title: str
    company: str
    location: str = ""
    work_mode: str = Field(default="not_specified", description=" | ".join(WORK_MODES))
    hiring_entity: str = Field(default="", description=" | ".join(HIRING_ENTITIES) + ' | "" (unclassified)')
    experience: str = ""
    salary: str = ""
    employment_type: str = ""
    job_url: str = Field(default="", description="http(s) link to the posting; blank = internal id")
    skills: list[str] = Field(default_factory=list)
    job_description: str = ""
    job_poster_name: str = ""
    job_poster_designation: str = ""
    email_id: str = Field(default="", description="Only a real address from the posting/client — never guessed")
    contact_number: str = Field(default="", description="Only a real number from the posting/client — never guessed")


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


def _clean(body: ManualJobRequest) -> dict[str, Any]:
    """Trimmed + validated fields as a bulk_insert_scraped_jobs job dict. 422 on bad input."""
    raw = body.model_dump()
    values: dict[str, Any] = {}
    for field, limit in _MAX_LEN.items():
        value = str(raw.get(field) or "").strip()
        if len(value) > limit:
            raise _unprocessable(f"{field} must be at most {limit} characters.")
        values[field] = value

    if not values["job_title"]:
        raise _unprocessable("Job title can't be empty.")
    if not values["company"]:
        raise _unprocessable("Company name can't be empty.")

    work_mode = (body.work_mode or "").strip().lower().replace("-", "").replace(" ", "")
    work_mode = {"onsite": "onsite", "notspecified": "not_specified", "": "not_specified"}.get(work_mode, work_mode)
    if work_mode not in WORK_MODES:
        raise _unprocessable(f"work_mode must be one of: {', '.join(WORK_MODES)}.")

    hiring_entity = (body.hiring_entity or "").strip()
    if hiring_entity and hiring_entity not in HIRING_ENTITIES:
        raise _unprocessable(f"hiring_entity must be one of: {', '.join(HIRING_ENTITIES)} (or empty).")

    url = values["job_url"]
    if url and not re.match(r"^https?://\S+$", url, re.IGNORECASE):
        raise _unprocessable("Job link must start with http:// or https:// and contain no spaces.")

    email = values["email_id"]
    if email and not _EMAIL_RE.match(email):
        raise _unprocessable("POC email doesn't look like an email address.")
    phone = values["contact_number"]
    if phone and (not _PHONE_RE.match(phone) or sum(c.isdigit() for c in phone) < 7):
        raise _unprocessable("POC phone must be a phone number (digits, spaces, + ( ) - .).")

    skills: list[str] = []
    seen: set[str] = set()
    for s in body.skills or []:
        s = str(s).strip()
        if not s or s.lower() in seen:
            continue
        if len(s) > _MAX_SKILL_LEN:
            raise _unprocessable(f"Each skill must be at most {_MAX_SKILL_LEN} characters.")
        seen.add(s.lower())
        skills.append(s)
    if len(skills) > _MAX_SKILLS:
        raise _unprocessable(f"At most {_MAX_SKILLS} skills.")

    return {
        "source": MANUAL_SOURCE,
        "job_title": values["job_title"],
        "company": values["company"],
        "location": values["location"],
        "work_mode": work_mode,
        "hiring_entity": hiring_entity or "Any",
        "is_gcc": hiring_entity == "GCC",
        "experience": values["experience"],
        "salary": values["salary"],
        "employment_type": values["employment_type"],
        "job_url": url or f"{MANUAL_URL_PREFIX}{uuid.uuid4().hex}",
        "skills": skills,
        "job_description": values["job_description"],
        "job_poster_name": values["job_poster_name"] or None,
        "job_poster_designation": values["job_poster_designation"] or None,
        "email_id": email or None,
        "contact_number": phone or None,
        "posted_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "scraped_at": datetime.now(timezone.utc),
    }


async def _find_existing_by_url(db: AsyncSession, url: str) -> str | None:
    """Id of a tenant job whose normalized job_url equals ``url``'s, else None."""
    key = normalize_job_url(url)
    if not key:
        return None
    # Pre-filter in SQL on the normalized prefix (stored URLs may carry a query
    # string / fragment / trailing slash), then confirm the exact key in Python.
    pattern = _LIKE_ESCAPE.sub(r"\\\1", key) + "%"
    stmt = apply_tenant(
        select(ScrapedJobORM.id, ScrapedJobORM.job_url)
        .where(func.lower(ScrapedJobORM.job_url).like(pattern, escape="\\"))
        .limit(50),
        ScrapedJobORM.tenant_id,
    )
    for row in (await db.execute(stmt)).all():
        if normalize_job_url(row.job_url) == key:
            return row.id
    return None


@router.post(
    "/jobs/manual",
    status_code=status.HTTP_201_CREATED,
    summary="Add a job by hand to my workspace",
    responses={403: {"description": "Admins and business leads only"},
               409: {"description": "A job with this link already exists"},
               422: {"description": "Invalid field value"}},
)
async def create_manual_job(
    body: ManualJobRequest,
    current_user: AuthenticatedUser = Depends(require_phone_logs_access),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Create one job from the form (source "Manual") and assign it to the caller.
    409 ``{"detail": {"message", "existing_job_id"}}`` when the job link already exists.
    Returns ``{"job": <job view>}``."""
    job_dict = _clean(body)
    if not job_dict["job_url"].startswith(MANUAL_URL_PREFIX):
        existing = await _find_existing_by_url(db, job_dict["job_url"])
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": "A job with this link already exists.", "existing_job_id": existing},
            )

    svc = HarvestRunService(db)
    now = datetime.now(timezone.utc)
    run_pk = await svc.create_run(
        run_id=now.strftime("%Y%m%d_%H%M%S") + "_manual",
        source=MANUAL_SOURCE,
        sources=[MANUAL_SOURCE],
        filters_snapshot={"created_by": current_user.email},
        started_at=now,
    )
    await svc.update_run(
        run_pk, status="success", progress=100, combined_count=1, completed_at=now,
        scrape_completed_at=now, message=f"Added by hand by {current_user.email}",
    )
    # auto_assign=False: the creator claims it below instead of the round-robin.
    await svc.bulk_insert_scraped_jobs(run_pk, [job_dict], auto_assign=False)
    jobs = await svc.list_jobs_for_run(run_pk)
    if not jobs:  # pragma: no cover — the insert above either adds the row or raises
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Job was not saved.")
    job = await assign_job(db, jobs[0].id, current_user)

    await db.flush()
    view = scraped_job_view(job)
    await db.commit()
    logger.info("manual_job_created", job_id=job.id, run_pk=run_pk, user=current_user.email,
                company=job.company, has_url=not job.job_url.startswith(MANUAL_URL_PREFIX))
    return {"job": view}
