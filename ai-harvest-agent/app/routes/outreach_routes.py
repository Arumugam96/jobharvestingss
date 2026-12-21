"""Recruiter outreach API — LLM-generated email + LinkedIn messages composed
from the Harvested Jobs table, sent over the existing SMTP transport.

Endpoints (Swagger-visible, session-authenticated like the other public routers):
  POST /outreach/generate-email      draft a recruiter email (tone + audience + template aware)
  GET  /outreach/templates           initial-email templates (id + label) for the composer
  GET  /outreach/template-stats      per-template sent / open / reply rates
  POST /outreach/generate-followup   draft a follow-up email from the prior outreach
  POST /outreach/generate-linkedin   draft a LinkedIn outreach message
  POST /outreach/send-email          send a (possibly edited) email; dedup-guarded, logged
  POST /outreach/log-linkedin        record a manually-sent LinkedIn message
  GET  /outreach/status              latest sent state per job (row icons)
  GET  /outreach/history             outreach thread for a job/recruiter/reply, or recent list
  GET  /outreach/replies             inbound replies list (Mail-logs Replies / Auto-replies views)

Generation is audited in the shared `llm_calls` table (call_type email_generation /
email_followup / linkedin_generation, run_id NULL). Sends (email + linkedin) are logged
in `email_outreach`, which is the source of truth for the "already contacted" state.
"""
from __future__ import annotations

import hmac
import html
import math
import re
import time
from datetime import datetime, timezone
from uuid import uuid4

import structlog
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.dependencies import get_current_user, get_db_session, get_email_sender, get_llm_service
from app.core.tenant_context import bind_session_tenant, get_current_tenant_id
from app.core.text_formatting import normalize_job_title
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import LlmCallType
from app.models.outreach import EmailOutreachORM
from app.services.active_clients import classify_client
from app.services.email_service import EmailSender, render_outreach_email_html
from app.services.harvest_run_service import (
    HarvestRunService,
    insert_llm_call,
    open_roles_key,
    scraped_job_view,
)
from app.services.job_assignment_service import assignment_view, ensure_job_access
from app.services.llm_service import LLMService
from app.services.outreach_service import OutreachService
from app.services.outreach_log_service import (
    PENDING_STATUS,
    apply_send_outcome,
    build_email_outreach_row,
    claim_initial_send,
    contact_names_for_rows,
    get_by_id_for_tenant,
    latest_sent_email,
    outreach_list_stats,
    outreach_to_dict,
    recent_outreach,
    record_brevo_events,
    record_delivery_events,
    sent_status_for_jobs,
    template_stats,
    thread_messages,
)
from app.services.outreach_reply_service import (
    auto_replied_outreach_ids,
    get_reply,
    list_replies,
    mark_all_replies_read,
    mark_reply_read,
    notification_dict,
    recent_replies,
    record_inbound_replies,
    replies_for_thread,
    reply_list_dict,
    reply_to_dict,
    reply_view_counts,
    sent_subjects,
    unread_reply_count,
)
from app.services.suppression_service import (
    add_suppression,
    is_suppressed,
    verify_unsubscribe_token,
)
from app.prompts import outreach_templates
from app.prompts.outreach_prompts import TONES

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/outreach", tags=["Outreach"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ── Request models ───────────────────────────────────────────────────────────

class GenerateEmailRequest(BaseModel):
    job_id: str = Field(..., description="Scraped job id (the row's id).")
    mode: str = Field(default="Formal", description="Tone: Formal | Friendly | Direct.")
    regenerate: bool = Field(default=False, description="Ask for a distinctly different variation.")
    template: str = Field(
        default="",
        description="Initial-email template id (GET /outreach/templates); empty = pick automatically.",
    )


class GenerateLinkedinRequest(BaseModel):
    job_id: str = Field(..., description="Scraped job id (the row's id).")
    regenerate: bool = Field(default=False, description="Ask for a distinctly different variation.")


class SendEmailRequest(BaseModel):
    to_email: str = Field(..., description="Recipient address (editable in the UI).")
    from_email: str = Field(..., description="Visible sender address (editable in the UI).")
    subject: str = Field(..., description="Email subject.")
    body: str = Field(..., description="Plain-text email body.")
    job_id: str | None = Field(default=None, description="Source job id, for logging/classification.")
    tone: str = Field(default="", description="Tone the body was generated with.")
    client_type: str = Field(default="", description="active | new | unknown (recomputed if job_id given).")
    fallback_used: bool = Field(default=False, description="True if the body came from the static template.")
    template_id: str = Field(
        default="", description="Template the draft was generated from (generate-email's template_id).",
    )
    parent_outreach_id: str | None = Field(
        default=None, description="Set when this send is a follow-up to an earlier outreach row."
    )
    force: bool = Field(
        default=False, description="Bypass the duplicate-initial-send guard (user confirmed a re-send)."
    )


class GenerateFollowupRequest(BaseModel):
    job_id: str = Field(..., description="Scraped job id (the row's id).")
    parent_outreach_id: str | None = Field(
        default=None, description="The outreach being followed up; defaults to the latest sent email for the job."
    )
    mode: str = Field(default="Formal", description="Tone: Formal | Friendly | Direct.")
    regenerate: bool = Field(default=False, description="Ask for a distinctly different variation.")


class LogLinkedinRequest(BaseModel):
    job_id: str = Field(..., description="Scraped job id (the row's id).")
    message: str = Field(default="", description="The LinkedIn message text the user copied and sent manually.")


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _load_job_view(db: AsyncSession, job_id: str, user: AuthenticatedUser) -> dict:
    """Load a scraped job as its public view dict, plus the ORM-only `_recruiter_id`.

    Raises 404 if the job does not exist and 403 if another user has assigned it to themselves.
    """
    job = await HarvestRunService(db).get_scraped_job_by_id(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {job_id} not found")
    # Outreach on a job someone else has assigned to themselves is theirs alone.
    ensure_job_access(job.assigned_to_email, user)
    view = scraped_job_view(job)
    view["_recruiter_id"] = job.recruiter_id  # ORM-only field, not in the public view
    return view


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/generate-email
# ═══════════════════════════════════════════════════════════════════════════════

@router.post("/generate-email", status_code=status.HTTP_200_OK)
async def generate_email(
    body: GenerateEmailRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    llm_service: LLMService = Depends(get_llm_service),
) -> dict:
    """Draft a recruiter outreach email for a job. Audience (active/new/unknown)
    is derived from the company; tone is the requested mode. The body template is
    `body.template` when it names a known template, else picked automatically
    (outreach_templates.select_template — existing client, company with several open
    roles, TA/vendor contact, or a rotation of generic templates). Records the LLM call
    in `llm_calls` (call_type=email_generation)."""
    view = await _load_job_view(db, body.job_id, current_user)
    tone = body.mode if body.mode in TONES else "Formal"
    client_type = classify_client(view.get("company") or "")
    deck_url = get_settings().outreach_deck_url

    requested = (body.template or "").strip()
    if requested in outreach_templates.TEMPLATES:
        template_id = requested
    else:
        open_roles = (await HarvestRunService(db).open_roles_by_company(
            [view.get("company") or ""], days=outreach_templates.MULTI_ROLE_LOOKBACK_DAYS,
        )).get(open_roles_key(view.get("company")), 0)
        template_id = outreach_templates.select_template(view, client_type, open_roles=open_roles)

    draft = await OutreachService(llm_service).generate_email(
        view, client_type, tone, regenerate=body.regenerate,
        sender_email=current_user.email, deck_url=deck_url, template_id=template_id,
    )

    await insert_llm_call(
        db,
        call_type=LlmCallType.EMAIL_GENERATION,
        provider=draft.meta.provider,
        model=draft.meta.model,
        prompt=draft.meta.prompt,
        response=draft.meta.response,
        input_tokens=draft.meta.input_tokens,
        output_tokens=draft.meta.output_tokens,
        latency_ms=draft.meta.latency_ms,
        success=draft.meta.success,
        error_message=draft.meta.error_message,
        job_url=view.get("job_url"),
    )

    return {
        "subject": draft.subject,
        "body": draft.body,
        "from_email": current_user.email,
        "to_email": view.get("email_id") or "",
        "client_type": client_type,
        "tone": tone,
        "fallback_used": draft.fallback_used,
        "template_id": draft.template_id,
        "deck_url": deck_url,
        # Sent to the composer so its Preview can render the job title as the same
        # bold blue new-tab link the delivered email gets (see _outreach_body_to_html).
        "job_title": view.get("job_title") or "",
        "job_url": view.get("job_url") or "",
    }


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/generate-linkedin
# ═══════════════════════════════════════════════════════════════════════════════

@router.post("/generate-linkedin", status_code=status.HTTP_200_OK)
async def generate_linkedin(
    body: GenerateLinkedinRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    llm_service: LLMService = Depends(get_llm_service),
) -> dict:
    """Draft a single generic LinkedIn outreach message for a job. Records the
    LLM call in `llm_calls` (call_type=linkedin_generation)."""
    view = await _load_job_view(db, body.job_id, current_user)

    draft = await OutreachService(llm_service).generate_linkedin(view, regenerate=body.regenerate)

    await insert_llm_call(
        db,
        call_type=LlmCallType.LINKEDIN_GENERATION,
        provider=draft.meta.provider,
        model=draft.meta.model,
        prompt=draft.meta.prompt,
        response=draft.meta.response,
        input_tokens=draft.meta.input_tokens,
        output_tokens=draft.meta.output_tokens,
        latency_ms=draft.meta.latency_ms,
        success=draft.meta.success,
        error_message=draft.meta.error_message,
        job_url=view.get("job_url"),
    )

    return {"message": draft.message, "fallback_used": draft.fallback_used}


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/send-email
# ═══════════════════════════════════════════════════════════════════════════════

@router.post("/send-email", status_code=status.HTTP_200_OK)
async def send_email(
    body: SendEmailRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    email_sender: EmailSender = Depends(get_email_sender),
) -> dict:
    """Send a (possibly edited) outreach email with the corporate-overview pptx
    attached. The visible From is the shared "harvest agent" identity (same
    sender as the OTP email); the composer's address (`from_email`) becomes the
    Reply-To so the recruiter's reply reaches the salesperson. Always returns 200
    with a `status` so the failed row is persisted (raising would roll back the
    session).

    Duplicate-safe: the send-log row is first claimed as "pending" and committed (an
    initial send re-checks for an existing sent/pending initial email in the same
    transaction — status "duplicate" if found, unless `force`), then the SMTP hand-off
    runs and the row is flipped to "sent"/"failed" and committed; a failure of that
    last commit is logged at error level. A `parent_outreach_id` must be a send
    visible to the caller's tenant (404 otherwise)."""
    to_email = (body.to_email or "").strip()
    from_email = (body.from_email or "").strip()
    logger.info(f"the Email from {from_email} is sent to {to_email}")
    if not _EMAIL_RE.match(to_email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid recipient email")
    if from_email and not _EMAIL_RE.match(from_email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid sender email")
    if not (body.subject or "").strip() or not (body.body or "").strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Subject and body are required")

    # Do-not-contact guard: never send to an address that has unsubscribed. Return a
    # 200 with an explicit status (like the duplicate guard) so the UI can surface it
    # without treating it as a hard error.
    if await is_suppressed(db, to_email):
        logger.info("outreach_send_suppressed", to=to_email)
        return {"status": "suppressed", "error": "This recipient has unsubscribed and cannot be emailed."}

    # Recompute company / recruiter link / audience from the job when available.
    company, recruiter_id, client_type = "", None, body.client_type or "unknown"
    job_title, job_url = "", ""
    if body.job_id:
        job = await HarvestRunService(db).get_scraped_job_by_id(body.job_id)
        if job is not None:
            # Only job-linked sends are assignment-guarded; a send without job_id is
            # recruiter-level (not tied to any one job), so it stays unguarded.
            ensure_job_access(job.assigned_to_email, current_user)
            company = job.company or ""
            recruiter_id = job.recruiter_id
            client_type = classify_client(company)
            # Normalize so the posting-link matcher looks for the same clean title the
            # (view-based) generated body contains — otherwise the link won't attach.
            job_title = normalize_job_title(job.job_title or "")
            job_url = job.job_url or ""

    # A send is a follow-up when it's linked to a prior outreach; otherwise it's an
    # initial contact. Generate ≠ Sent — the row is claimed as "pending" before the
    # SMTP attempt below, and becomes status="sent" only on a real success.
    outreach_kind = "followup" if body.parent_outreach_id else "initial"
    if body.parent_outreach_id and await get_by_id_for_tenant(db, body.parent_outreach_id) is None:
        # The parent must be a send this tenant can see — never thread onto another
        # tenant's row.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Parent outreach not found",
        )

    # No file attachment: the corporate-overview deck is delivered as a link in the
    # body (OUTREACH_DECK_URL) rather than a ~7 MB attachment, keeping the send fast.
    # Pre-generate the row id so it can ride along as the Mailjet CustomID: delivery
    # event webhooks echo it back, letting us map events to this exact send.
    outreach_id = str(uuid4())
    sent_at = datetime.now(timezone.utc)

    # Row shape lives in build_email_outreach_row, shared with the automated
    # end-of-harvest sweep so the two writers can't drift. body_html is the same render
    # the send builds (signature card included) so the log records the message as
    # actually delivered. Written as "pending" first: the send claim.
    row = build_email_outreach_row(
        id=outreach_id,
        job_id=body.job_id,
        recruiter_id=recruiter_id,
        outreach_kind=outreach_kind,
        parent_outreach_id=body.parent_outreach_id,
        provider_message_id=None,
        company=company,
        client_type=client_type,
        tone=body.tone or "",
        to_email=to_email,
        from_email=from_email,
        subject=body.subject,
        body=body.body,
        body_html=render_outreach_email_html(body.body, job_title, job_url),
        fallback_used=body.fallback_used,
        status=PENDING_STATUS,
        error_message=None,
        sent_by=current_user.email,
        sent_at=sent_at,
        # Only initial emails are attributed to a template (follow-ups have their own copy).
        template_id=(
            body.template_id
            if outreach_kind == "initial" and body.template_id in outreach_templates.TEMPLATES
            else None
        ),
    )

    # Duplicate-send guard (initial only): if this job/recruiter was already emailed
    # (or a send is in flight) and the user hasn't explicitly confirmed a re-send,
    # don't send again — report the existing send so the UI can ask for confirmation.
    # The re-check and the pending insert happen in one transaction, committed BEFORE
    # the SMTP hand-off, so a concurrent request (double click, auto-outreach) sees it.
    existing = await claim_initial_send(
        db, row, check=(outreach_kind == "initial" and not body.force),
    )
    if existing is not None:
        return {"status": "duplicate", "existing": outreach_to_dict(existing)}
    await db.commit()
    await bind_session_tenant(db)  # the commit ended the tenant-bound transaction

    send_status, error_message, message_id = "sent", None, None
    try:
        message_id = await email_sender.send_email_with_attachments(
            recipients=[to_email],
            subject=body.subject,
            body=body.body,
            from_email=from_email or None,
            reply_to=from_email or None,
            as_html=True,
            job_title=job_title,
            job_url=job_url,
            custom_id=outreach_id,
        )
    except Exception as exc:  # Mailjet/config failure — record and report, don't 500
        send_status, error_message = "failed", str(exc)
        logger.warning("outreach_send_failed", to=to_email, error=str(exc))

    # Flip the claimed row to its real outcome (incl. the optimistic delivered seed).
    apply_send_outcome(
        row, status=send_status, provider_message_id=message_id, error_message=error_message,
    )
    try:
        await db.commit()
    except Exception as exc:  # the email may be out — the row is stuck "pending"
        await db.rollback()
        logger.error(
            "outreach_send_persist_failed", outreach_id=outreach_id, job_id=body.job_id,
            to=to_email, send_status=send_status, error=str(exc),
        )

    if send_status == "sent" and outreach_kind == "initial":
        # Apollo phone for the contact we just emailed — fire-and-forget so it never
        # delays or fails this response; eligibility (LinkedIn URL, no phone yet, budget)
        # is checked there. Works with or without a recruiter row.
        from app.services.outreach_phone_service import schedule_phone_after_outreach

        schedule_phone_after_outreach(recruiter_id=recruiter_id, job_id=body.job_id, to_email=to_email)

    return {"status": send_status, "error": error_message, "outreach_id": row.id}


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/generate-followup
# ═══════════════════════════════════════════════════════════════════════════════

@router.post("/generate-followup", status_code=status.HTTP_200_OK)
async def generate_followup(
    body: GenerateFollowupRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    llm_service: LLMService = Depends(get_llm_service),
) -> dict:
    """Draft a follow-up outreach email for a job, using the prior outreach as
    context so it reads as a second-touch nudge rather than a fresh introduction.
    The prior message is the explicit `parent_outreach_id` if given (and visible to
    the caller's tenant), else the latest successfully-sent email for the
    job/recruiter. Records the LLM call in
    `llm_calls` (call_type=email_followup)."""
    view = await _load_job_view(db, body.job_id, current_user)
    tone = body.mode if body.mode in TONES else "Formal"
    client_type = classify_client(view.get("company") or "")
    deck_url = get_settings().outreach_deck_url

    prior = None
    if body.parent_outreach_id:
        # Tenant-scoped: another tenant's send (to_email/subject/body) is never read.
        prior = await get_by_id_for_tenant(db, body.parent_outreach_id)
    if prior is None:
        prior = await latest_sent_email(db, job_id=body.job_id, recruiter_id=view.get("_recruiter_id"))

    prior_subject = prior.subject if prior else ""
    prior_body = prior.body if prior else ""
    prior_sent_at = prior.created_at.isoformat() if (prior and prior.created_at) else ""

    draft = await OutreachService(llm_service).generate_followup_email(
        view, client_type, tone,
        prior_subject=prior_subject, prior_body=prior_body, prior_sent_at=prior_sent_at,
        regenerate=body.regenerate, sender_email=current_user.email, deck_url=deck_url,
    )

    await insert_llm_call(
        db,
        call_type=LlmCallType.EMAIL_FOLLOWUP,
        provider=draft.meta.provider,
        model=draft.meta.model,
        prompt=draft.meta.prompt,
        response=draft.meta.response,
        input_tokens=draft.meta.input_tokens,
        output_tokens=draft.meta.output_tokens,
        latency_ms=draft.meta.latency_ms,
        success=draft.meta.success,
        error_message=draft.meta.error_message,
        job_url=view.get("job_url"),
    )

    return {
        "subject": draft.subject,
        "body": draft.body,
        "from_email": current_user.email,
        # Default the recipient to whoever received the prior email, else the job's contact.
        "to_email": (prior.to_email if prior else "") or view.get("email_id") or "",
        "client_type": client_type,
        "tone": tone,
        "fallback_used": draft.fallback_used,
        "deck_url": deck_url,
        "job_title": view.get("job_title") or "",
        "job_url": view.get("job_url") or "",
        # Echoed so the composer links the follow-up send back to its parent row.
        "parent_outreach_id": (prior.id if prior else None),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/log-linkedin  — record a manually-sent LinkedIn message
# ═══════════════════════════════════════════════════════════════════════════════

@router.post("/log-linkedin", status_code=status.HTTP_200_OK)
async def log_linkedin_sent(
    body: LogLinkedinRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Record that a LinkedIn outreach message was sent to a recruiter. There is
    no programmatic LinkedIn transport — the user copies the generated message,
    sends it in LinkedIn, then marks it sent here, which writes a channel="linkedin"
    send-log row so the UI icon reflects a real, DB-backed sent state."""
    job = await HarvestRunService(db).get_scraped_job_by_id(body.job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Job {body.job_id} not found")
    ensure_job_access(job.assigned_to_email, current_user)

    company = job.company or ""
    row = EmailOutreachORM(
        tenant_id=get_current_tenant_id(),
        job_id=body.job_id,
        recruiter_id=job.recruiter_id,
        channel="linkedin",
        outreach_kind="initial",
        company=company,
        client_type=classify_client(company),
        tone="",
        to_email="",
        from_email="",
        subject="",
        body=body.message or "",
        attachment_name="",
        llm_generated=True,
        fallback_used=False,
        status="sent",
        error_message=None,
        sent_by=current_user.email,
    )
    db.add(row)
    await db.flush()
    return {"status": "sent", "outreach_id": row.id}


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/status  — latest sent state per job (powers the row icons)
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/status", status_code=status.HTTP_200_OK)
async def outreach_status(
    job_ids: str = Query(..., description="Comma-separated scraped job ids."),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Batch lookup of the latest successful outreach per job, split by channel —
    the source of truth for the sent/not-sent icons. Returns
    { job_id: { "email": {...}, "linkedin": {...} } } for jobs that have any sent row."""
    ids = [x.strip() for x in (job_ids or "").split(",") if x.strip()]
    return await sent_status_for_jobs(db, ids)


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/history  — outreach thread for a job/recruiter, or recent list
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/history", status_code=status.HTTP_200_OK)
async def outreach_history(
    job_id: str | None = Query(default=None, description="Filter to one job's outreach thread."),
    recruiter_id: str | None = Query(default=None, description="Filter to one recruiter's outreach thread."),
    reply_id: str | None = Query(default=None, description="Thread an inbound reply belongs to (or the reply alone when unmatched)."),
    limit: int = Query(default=200, ge=1, le=500, description="Thread branch (job_id/recruiter_id) row cap."),
    search: str = Query(default="", description="List branch: point-of-contact name / recipient email."),
    company: str = Query(default="", description="List branch: company name (partial)."),
    date_from: str = Query(default="", description="List branch: sent on/after (YYYY-MM-DD)."),
    date_to: str = Query(default="", description="List branch: sent on/before (YYYY-MM-DD)."),
    engagement: str = Query(default="", description="List branch: one engagement-card bucket (replied/auto_replied/opened/clicked/unsubscribed/blocked/bounced)."),
    tz_offset_min: int = Query(default=0, description="List branch: caller's JS Date.getTimezoneOffset() (UTC minus local, minutes; IST = -330) so date_from/date_to are local days. Clamped to -840..840."),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """With a job_id/recruiter_id/reply_id: the ordered outreach thread (initial +
    follow-ups + linkedin + received replies) for that contact. With none: the
    server-paginated + filtered recent-outreach list for the Mail logs page. Each item
    carries the resolved contact_name plus the delivery-engagement fields.

    Reading a thread is open to everyone in the tenant (anyone who can see the row in
    Mail logs can read it). Job ownership is enforced where it matters, on sending a
    follow-up. The thread response says who owns the job (``assigned_to``) and whether
    the caller may follow up (``can_follow_up``) so the UI can explain it."""
    if reply_id:
        reply = await get_reply(db, reply_id)
        if reply is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reply not found")
        if not job_id and not recruiter_id:
            job_id, recruiter_id = reply.job_id, reply.recruiter_id
            if not job_id and not recruiter_id and reply.outreach_id:
                send = await get_by_id_for_tenant(db, reply.outreach_id)
                if send is not None:
                    job_id, recruiter_id = send.job_id, send.recruiter_id
            if not job_id and not recruiter_id:
                # Unmatched reply (couldn't be tied to a send): show it on its own.
                return {"items": [reply_to_dict(reply)], "assigned_to": None, "can_follow_up": False}
    if job_id or recruiter_id:
        assigned_to = None
        can_follow_up = True
        if job_id:
            job = await HarvestRunService(db).get_scraped_job_by_id(job_id)
            if job is not None:
                assigned_to = assignment_view(job)
                try:
                    ensure_job_access(job.assigned_to_email, current_user)
                except HTTPException:
                    can_follow_up = False
        rows = await thread_messages(db, job_id=job_id, recruiter_id=recruiter_id, limit=limit)
        names = await contact_names_for_rows(db, rows)
        sends = [outreach_to_dict(r, contact_name=names.get(r.job_id)) for r in rows]
        # Merge inbound replies into the same thread so the conversation reads two-sided
        # (sends + received replies), ordered oldest-first by time like the sends.
        replies = await replies_for_thread(
            db, job_id=job_id, recruiter_id=recruiter_id, outreach_ids=[r.id for r in rows]
        )
        items = sends + [reply_to_dict(rp) for rp in replies]
        items.sort(key=lambda m: m.get("created_at") or "")
        return {"items": items, "assigned_to": assigned_to, "can_follow_up": can_follow_up}

    rows, total = await recent_outreach(
        db, search=search or None, company=company or None,
        date_from=date_from or None, date_to=date_to or None,
        engagement=engagement or None, page=page, page_size=page_size,
        tz_offset_min=tz_offset_min,
    )
    names = await contact_names_for_rows(db, rows)
    auto_ids = await auto_replied_outreach_ids(db, [r.id for r in rows])
    items = []
    for r in rows:
        item = outreach_to_dict(r, contact_name=names.get(r.job_id))
        item["auto_replied"] = r.id in auto_ids
        items.append(item)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, math.ceil(total / page_size)) if page_size else 1,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/stats  — whole-dataset sent/failed counts over the filtered set
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/stats", status_code=status.HTTP_200_OK)
async def outreach_stats(
    search: str = Query(default=""),
    company: str = Query(default=""),
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    tz_offset_min: int = Query(default=0, description="Caller's JS Date.getTimezoneOffset() (UTC minus local, minutes) so date_from/date_to are local days. Clamped to -840..840."),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """{sent, failed} over the whole filtered Mail-logs set, so the stat tiles stay
    accurate under pagination (the loaded page is only 100 rows)."""
    filters = dict(
        search=search or None, company=company or None,
        date_from=date_from or None, date_to=date_to or None,
    )
    stats = await outreach_list_stats(db, tz_offset_min=tz_offset_min, **filters)
    # Tab badges for the Replies / Auto-replies views (reply rows, not sends).
    stats["views"] = await reply_view_counts(db, **filters)
    return stats


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/templates + /outreach/template-stats
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/templates", status_code=status.HTTP_200_OK)
async def list_templates(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    """Initial-email templates the composer can request via generate-email's `template`."""
    return {
        "templates": [
            {"id": t.id, "label": t.label} for t in outreach_templates.TEMPLATES.values()
        ],
    }


@router.get("/template-stats", status_code=status.HTTP_200_OK)
async def outreach_template_stats(
    date_from: str = Query(default=""),
    date_to: str = Query(default=""),
    tz_offset_min: int = Query(default=0, description="Caller's JS Date.getTimezoneOffset() (UTC minus local, minutes)."),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Sent / opened / replied counts and rates per initial-email template, so the
    templates can be compared (classic is the control group). Only sends made after
    template tracking began carry a template_id."""
    rows = await template_stats(
        db, date_from=date_from or None, date_to=date_to or None, tz_offset_min=tz_offset_min,
    )
    labels = {t.id: t.label for t in outreach_templates.TEMPLATES.values()}
    for r in rows:
        r["label"] = labels.get(r["template_id"], r["template_id"])
    return {"templates": rows}


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/replies  — Mail-logs Replies / Auto-replies views
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/replies", status_code=status.HTTP_200_OK)
async def outreach_replies(
    kind: str = Query(default="human", pattern="^(human|auto)$", description="human = replies from a person; auto = auto-replies (OOO etc.)."),
    search: str = Query(default="", description="Sender name / email."),
    company: str = Query(default=""),
    date_from: str = Query(default="", description="Received on/after (YYYY-MM-DD)."),
    date_to: str = Query(default="", description="Received on/before (YYYY-MM-DD)."),
    unread: bool = Query(default=False, description="Only unread replies."),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=100, ge=1, le=500),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """One page of inbound replies, newest first, plus tab counts for both views
    (``counts``) over the same filters. Each item links to its thread via
    outreach_id / job_id / recruiter_id (or its own id when unmatched)."""
    filters = dict(
        search=search or None, company=company or None,
        date_from=date_from or None, date_to=date_to or None,
    )
    rows, total = await list_replies(
        db, auto=(kind == "auto"), unread_only=unread, page=page, page_size=page_size, **filters
    )
    subjects = await sent_subjects(db, [r.outreach_id for r in rows if r.outreach_id])
    return {
        "items": [reply_list_dict(r, subjects.get(r.outreach_id or "")) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, math.ceil(total / page_size)) if page_size else 1,
        "counts": await reply_view_counts(db, **filters),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/notifications  — unread inbound replies (bell + toast feed)
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/notifications", status_code=status.HTTP_200_OK)
async def outreach_notifications(
    limit: int = Query(default=20, ge=1, le=100, description="Max unread replies to return."),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Unread inbound replies for the current tenant, newest first, plus the total
    unread count — polled by the in-app reply notification (bell badge + toast). Each
    item deep-links to its thread (/mail/{outreach_id})."""
    rows = await recent_replies(db, limit=limit, unread_only=True)
    return {
        "unread": await unread_reply_count(db),
        "items": [notification_dict(r) for r in rows],
    }


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/replies/{reply_id}/read  — mark one reply read / unread
# POST /outreach/replies/read-all         — clear the whole unread badge
# ═══════════════════════════════════════════════════════════════════════════════

@router.post("/replies/{reply_id}/read", status_code=status.HTTP_200_OK)
async def mark_reply_read_route(
    reply_id: str,
    read: bool = Query(default=True, description="Set read=false to restore unread."),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Mark a single reply read (the user opened its thread) — clears it from the
    bell. Tenant-scoped; a 404 means the reply isn't visible to this tenant."""
    changed = await mark_reply_read(db, reply_id, read=read)
    if not changed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reply not found")
    return {"status": "ok", "unread": await unread_reply_count(db)}


@router.post("/replies/read-all", status_code=status.HTTP_200_OK)
async def mark_all_replies_read_route(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Mark every unread reply of the caller's own tenant read (the bell's "Mark all
    read") — an internal user's click never clears client tenants' replies. ``unread``
    is what remains visible to the caller afterwards (non-zero for an internal user
    while client tenants still have unread replies)."""
    count = await mark_all_replies_read(db)
    return {"status": "ok", "marked": count, "unread": await unread_reply_count(db)}


# ═══════════════════════════════════════════════════════════════════════════════
# GET /outreach/suppressed  — is this recipient on the do-not-contact list?
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/suppressed", status_code=status.HTTP_200_OK)
async def outreach_suppressed(
    email: str = Query(..., description="Recipient email to check against the unsubscribe list."),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Lets the composer disable sending + show a banner up front when the recipient
    has unsubscribed (the send route enforces it regardless)."""
    return {"suppressed": await is_suppressed(db, email)}


# ═══════════════════════════════════════════════════════════════════════════════
# POST /outreach/mailjet-events — Mailjet delivery-event webhook (unauthenticated)
# ═══════════════════════════════════════════════════════════════════════════════

# A SEPARATE router, mounted WITHOUT the session-auth dependency (Mailjet's callback
# carries no login cookie). Guarded instead by a shared token in the URL query. Same
# /outreach prefix so it's covered by the existing nginx proxy allowlist.
webhook_router = APIRouter(prefix="/outreach", tags=["Outreach"])

# WARN-ONLY mode: a webhook with no configured token still accepts requests (product
# decision), but says so in the log — at most once per endpoint per this interval.
_NO_TOKEN_WARN_INTERVAL_SECONDS = 3600.0
_no_token_warned_at: dict[str, float] = {}


def _check_webhook_token(endpoint: str, token: str | None, expected: str) -> None:
    """Guard an unauthenticated provider webhook by its shared URL token.

    With a configured ``expected`` token the supplied one must match — compared in
    constant time (hmac.compare_digest) — else 401. With none configured the request
    is accepted (WARN-ONLY) and a warning is logged, rate-limited to once per
    ``_NO_TOKEN_WARN_INTERVAL_SECONDS`` per endpoint."""
    if expected:
        if not hmac.compare_digest((token or "").encode("utf-8"), expected.encode("utf-8")):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid webhook token",
            )
        return
    now = time.monotonic()
    last = _no_token_warned_at.get(endpoint)
    if last is None or now - last >= _NO_TOKEN_WARN_INTERVAL_SECONDS:
        _no_token_warned_at[endpoint] = now
        logger.warning("webhook_accepted_without_token", endpoint=endpoint)


@webhook_router.post("/mailjet-events", status_code=status.HTTP_200_OK)
async def mailjet_events(
    payload: list[dict] | dict | None = Body(default=None),
    token: str | None = Query(default=None, description="Shared webhook secret (MAILJET_WEBHOOK_TOKEN)."),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Receive Mailjet event callbacks (sent/open/click/bounce/blocked/spam) and
    advance the matching outreach row's delivery engagement. Mailjet posts either a
    single event object or a batch array; both are handled. Always returns 200 so
    Mailjet doesn't retry on a benign no-match."""
    settings = get_settings()
    _check_webhook_token(
        "mailjet-events", token, (settings.mailjet_webhook_token or "").strip(),
    )
    events = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else []
    updated = await record_delivery_events(db, events)
    logger.info("mailjet_events_received", count=len(events), updated=updated)
    return {"received": len(events), "updated": updated}


@webhook_router.post("/brevo-events", status_code=status.HTTP_200_OK)
async def brevo_events(
    payload: list[dict] | dict | None = Body(default=None),
    token: str | None = Query(default=None, description="Shared webhook secret (BREVO_WEBHOOK_TOKEN)."),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """Receive Brevo transactional event callbacks (delivered/opened/click/bounce/spam/
    unsubscribed) and advance the matching outreach row's delivery engagement — matched by
    the X-Mailin-custom header (= the send row id) Brevo echoes back. Brevo posts a single
    event object or a batch array; both are handled. Always returns 200 so Brevo doesn't
    retry on a benign no-match."""
    settings = get_settings()
    _check_webhook_token("brevo-events", token, (settings.brevo_webhook_token or "").strip())
    events = payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else []
    updated = await record_brevo_events(db, events)
    logger.info("brevo_events_received", count=len(events), updated=updated)
    return {"received": len(events), "updated": updated}


@webhook_router.post("/inbound-reply", status_code=status.HTTP_200_OK)
async def brevo_inbound_reply(
    payload: dict | list | None = Body(default=None),
    token: str | None = Query(default=None, description="Shared webhook secret (BREVO_INBOUND_TOKEN, falls back to BREVO_WEBHOOK_TOKEN)."),
    db: AsyncSession = Depends(get_db_session),
    email_sender: EmailSender = Depends(get_email_sender),
) -> dict:
    """Receive Brevo inbound-parse callbacks (prospect replies to our outreach) and
    capture each as an OutreachReplyORM row: matched to the send it answers (In-Reply-To
    / References → provider_message_id, with a sender-email fallback), the matched send's
    replied_at stamped, and the reply forwarded to the tenant's alert mailbox. Unauthenticated
    (Brevo carries no login cookie) — guarded by a shared token in the URL query, same as the
    event webhooks. Always 200 so Brevo doesn't retry on a benign no-match."""
    settings = get_settings()
    expected = (settings.brevo_inbound_token or settings.brevo_webhook_token or "").strip()
    _check_webhook_token("inbound-reply", token, expected)
    result = await record_inbound_replies(db, payload, email_sender)
    return {"received": result["received"], "stored": result["stored"],
            "matched": result["matched"], "forwarded": result["forwarded"]}


# ═══════════════════════════════════════════════════════════════════════════════
# GET/POST /outreach/unsubscribe — recipient-facing opt-out (unauthenticated)
# ═══════════════════════════════════════════════════════════════════════════════

def _unsub_page(message: str, ok: bool = True) -> str:
    """Minimal self-contained confirmation page for the unsubscribe link."""
    accent = "#047857" if ok else "#B91C1C"
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Unsubscribe</title></head>"
        "<body style=\"margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;"
        "background:#f1f5f9;color:#0f172a;\">"
        "<div style='max-width:520px;margin:12vh auto;background:#fff;border:1px solid #e2e8f0;"
        "border-radius:14px;padding:32px 34px;box-shadow:0 12px 30px rgba(15,23,42,.08);'>"
        f"<div style='width:44px;height:44px;border-radius:50%;background:{accent}1a;color:{accent};"
        "display:flex;align-items:center;justify-content:center;font-size:22px;font-weight:700;'>"
        f"{'✓' if ok else '!'}</div>"
        f"<h1 style='font-size:19px;margin:16px 0 8px;'>{'Unsubscribed' if ok else 'Link problem'}</h1>"
        f"<p style='font-size:14px;line-height:1.6;color:#475569;margin:0;'>{message}</p>"
        "</div></body></html>"
    )


@webhook_router.get("/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_page(
    u: str | None = Query(default=None, description="Signed unsubscribe token."),
    db: AsyncSession = Depends(get_db_session),
) -> HTMLResponse:
    """Recipient clicks the unsubscribe link in an outreach email → suppress the
    address and show a confirmation page."""
    email = verify_unsubscribe_token(u)
    if not email:
        return HTMLResponse(_unsub_page("This unsubscribe link is invalid or malformed.", ok=False), status_code=400)
    await add_suppression(db, email=email, source="self_link")
    logger.info("outreach_unsubscribed", source="self_link")
    # The email is HTML-escaped: the page must never render token content as markup.
    return HTMLResponse(_unsub_page(
        f"<strong>{html.escape(email)}</strong> has been removed from our outreach list. "
        "You won't receive further emails from us."
    ))


@webhook_router.post("/unsubscribe", status_code=status.HTTP_200_OK)
async def unsubscribe_oneclick(
    u: str | None = Query(default=None, description="Signed unsubscribe token."),
    db: AsyncSession = Depends(get_db_session),
) -> dict:
    """RFC 8058 one-click unsubscribe (the target of the List-Unsubscribe-Post
    header) — Gmail/Outlook POST here directly; suppress and return 200."""
    email = verify_unsubscribe_token(u)
    if email:
        await add_suppression(db, email=email, source="list_unsubscribe")
        logger.info("outreach_unsubscribed", source="list_unsubscribe")
    return {"status": "ok"}
