"""Read/query helpers over the `email_outreach` send log (app/models/outreach.py).

The send log is written by app/routes/outreach_routes.py on every send attempt.
These helpers turn it into the source of truth for:
  * whether a job/recruiter has already been contacted (icon state, dedup guard)
  * the ordered outreach thread (initial + follow-ups + linkedin) for a job
  * the recent-outreach list shown on the Outreach page
  * the prior message that seeds a follow-up draft

All reads filter to `status == "sent"` where "has this been sent?" is the
question; the raw thread/history reads return every attempt (sent + failed) so
the UI can show delivery outcomes.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.job_url import normalize_job_url
from app.core.tenant_context import apply_tenant, get_current_tenant_id
from app.models.harvest_run import ScrapedJobORM
from app.models.outreach import EmailOutreachORM
from app.models.outreach_reply import OutreachReplyORM
from app.models.recruiter import RecruiterORM
from app.services.email_service import outreach_sender_email


def outreach_to_dict(row: EmailOutreachORM, contact_name: str | None = None) -> dict[str, Any]:
    """Serialize one send-log row for the API (matches the frontend's expectations).

    ``contact_name`` (the recruiter/poster name, resolved by the caller via
    contact_names_for_rows) is folded in for the Mail-logs Contact column — the
    send row itself doesn't store it. Delivery-engagement fields carry the Mailjet
    event state; they are None until a webhook advances them (or for LinkedIn rows)."""
    return {
        "id": row.id,
        # Marks this as a mail we SENT (vs. an inbound reply, direction="inbound",
        # which the reply service merges into the same thread). The frontend thread
        # renders the two sides distinctly.
        "direction": "outbound",
        "job_id": row.job_id,
        "recruiter_id": row.recruiter_id,
        "channel": row.channel,
        "outreach_kind": row.outreach_kind,
        "parent_outreach_id": row.parent_outreach_id,
        "provider_message_id": row.provider_message_id,
        "company": row.company,
        "client_type": row.client_type,
        "tone": row.tone,
        "template_id": row.template_id,
        "contact_name": contact_name,
        "to_email": row.to_email,
        # `from_email` is the salesperson address used as Reply-To; the visible From
        # is the shared outreach mailbox (SMTP_SENDER_MAIL), resolved from config.
        "from_email": row.from_email,
        "sender_email": outreach_sender_email(get_settings()) if row.channel == "email" else "",
        "subject": row.subject,
        "body": row.body,
        "body_html": row.body_html,
        "llm_generated": row.llm_generated,
        "fallback_used": row.fallback_used,
        "status": row.status,
        "error_message": row.error_message,
        "delivery_status": row.delivery_status,
        "delivered_at": row.delivered_at.isoformat() if row.delivered_at else None,
        "opened_at": row.opened_at.isoformat() if row.opened_at else None,
        "bounced_at": row.bounced_at.isoformat() if row.bounced_at else None,
        "replied_at": row.replied_at.isoformat() if row.replied_at else None,
        "events": row.events or [],
        "sent_by": row.sent_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def contact_names_for_rows(
    db: AsyncSession, rows: list[EmailOutreachORM]
) -> dict[str, str]:
    """Map job_id → contact (poster/recruiter) name for a batch of outreach rows via
    a single lookup on scraped_jobs (recruiter eager-loaded). Jobs with no resolvable
    name are omitted. Used to fold contact_name into the Mail-logs list without
    storing it on the send row."""
    job_ids = {r.job_id for r in rows if r.job_id}
    if not job_ids:
        return {}
    jobs = (
        await db.execute(
            apply_tenant(select(ScrapedJobORM), ScrapedJobORM.tenant_id).where(
                ScrapedJobORM.id.in_(job_ids)
            )
        )
    ).scalars().all()
    names: dict[str, str] = {}
    for job in jobs:
        name = (job.job_poster_name or "").strip()
        if not name and job.recruiter is not None:
            name = (job.recruiter.person_name or "").strip()
        if name:
            names[job.id] = name
    return names


# ── Mailjet delivery-event application ───────────────────────────────────────────
# Mailjet's "sent" event = accepted by the recipient's mail server (= delivered);
# there is no separate "delivered" event. Positive progression never downgrades and
# never overrides a terminal bounce/blocked/spam.
_NEG_STATUS = {"bounce": "bounced", "blocked": "blocked", "spam": "spam"}
_POS_RANK = {"delivered": 1, "opened": 2, "clicked": 3}


def _is_undeliverable(ev_name: str, ev: dict) -> bool:
    """True when a delivery event means the address is permanently undeliverable and
    must never be retried: an ESP block, or a HARD bounce. Soft bounces are transient
    (recoverable) and spam complaints do not suppress (product decision) — neither
    returns True here. Feeds suppress_bounced() in record_delivery_events."""
    if ev_name == "blocked":
        return True
    if ev_name == "bounce":
        # Mailjet flags hard bounces with hard_bounce=true on the bounce event. The
        # Brevo path sets the same flag for hard_bounce/invalid_email (soft_bounce
        # leaves it false), since BREVO_EVENT_MAP collapses every bounce to "bounce".
        return bool(ev.get("hard_bounce"))
    return False

# Brevo (transactional webhook) event names → the internal vocab _apply_delivery_event
# understands (which was modelled on Mailjet's). Brevo's "delivered" maps to our "sent"
# (both mean "accepted by the recipient server"); proxy opens (Apple Mail Privacy et al.)
# count as opens; hard/soft bounce and invalid_email all land as a negative "bounce".
# Names with no entry (request/deferred/error/sent) are ignored by record_brevo_events.
BREVO_EVENT_MAP = {
    "delivered": "sent",
    "opened": "open",
    "unique_opened": "open",
    "first_opening": "open",   # Brevo's first-open event (fires once per recipient)
    "firstopening": "open",
    "proxy_open": "open",
    "unique_proxy_open": "open",
    "click": "click",
    "hard_bounce": "bounce",
    "soft_bounce": "bounce",
    "invalid_email": "bounce",
    "blocked": "blocked",
    "spam": "spam",
    "unsubscribed": "unsub",
}


def _event_time(raw: Any) -> datetime:
    """Webhook unix timestamp as a UTC datetime; falls back to now if missing/invalid."""
    try:
        return datetime.fromtimestamp(int(raw), tz=timezone.utc)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)


def _apply_delivery_event(
    row: EmailOutreachORM, event: str | None, occurred_at: datetime, url: str | None = None
) -> bool:
    """Mutate one send row for a single Mailjet event; return True if it changed.

    Records EVERY event in the ordered `events` trail (so the UI can show every
    status the mail hit) and advances the headline `delivery_status`/timestamps for
    the events that represent forward progress. When the event carries a `url` (a
    click's target link), it's stored on the trail entry so the detail page can show
    exactly what the recipient clicked."""
    ev = (event or "").strip().lower()
    if not ev:
        return False
    # Append to the ordered trail first — even events that don't move the headline
    # (an open after a click, a duplicate sent, a spam). Reassign (not list.append)
    # so SQLAlchemy detects the JSON mutation and flushes it.
    entry = {"event": ev, "at": occurred_at.isoformat()}
    link = (url or "").strip()
    if link:
        entry["url"] = link
    row.events = [*(row.events or []), entry]
    changed = True
    current = row.delivery_status
    if ev == "unsub":
        # Unsubscribe is surfaced as its own terminal headline; the actual
        # suppression (DB write) happens in record_delivery_events, which has the
        # session. Don't let it be overwritten by a stray later positive event.
        if current != "unsubscribed":
            row.delivery_status = "unsubscribed"
        return changed
    if ev in _NEG_STATUS:
        if row.bounced_at is None:
            row.bounced_at = occurred_at
            changed = True
        if current != _NEG_STATUS[ev]:
            row.delivery_status = _NEG_STATUS[ev]
            changed = True
        return changed
    if current in _NEG_STATUS.values() or current == "unsubscribed":
        return changed  # terminal state — ignore any late positive event
    if ev == "sent":
        if row.delivered_at is None:
            row.delivered_at = occurred_at
            changed = True
        if _POS_RANK.get(current, 0) < _POS_RANK["delivered"]:
            row.delivery_status = "delivered"
            changed = True
    elif ev == "open":
        if row.opened_at is None:
            row.opened_at = occurred_at
            changed = True
        if _POS_RANK.get(current, 0) < _POS_RANK["opened"]:
            row.delivery_status = "opened"
            changed = True
    elif ev == "click":
        if row.opened_at is None:
            row.opened_at = occurred_at  # a click implies an open
            changed = True
        if _POS_RANK.get(current, 0) < _POS_RANK["clicked"]:
            row.delivery_status = "clicked"
            changed = True
    return changed


async def record_delivery_events(db: AsyncSession, events: list[dict], source: str = "mailjet_webhook") -> int:
    """Apply a batch of provider event objects to their outreach rows — matched by the
    CustomID we set at send time (= the row id). Returns the number of rows changed.
    ``source`` labels any resulting suppression (the Brevo path passes "brevo_webhook").

    An ``unsub`` event is routed through the suppression store (keyed by the event's
    email, so it suppresses globally even if the exact send row can't be matched);
    every other event advances the matched row's delivery state + event trail."""
    # Imported lazily to avoid an import cycle (suppression_service → models only,
    # but this keeps the module graph clean since the webhook path is the only user).
    from app.services.suppression_service import add_suppression, suppress_bounced

    updated = 0
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        custom_id = ev.get("CustomID")
        ev_name = (ev.get("event") or "").strip().lower()

        if ev_name == "unsub":
            email = ev.get("email")
            if not email and custom_id:  # fall back to the matched row's recipient
                row = await get_by_id(db, str(custom_id))
                email = row.to_email if row else None
            if email:
                await add_suppression(
                    db, email=email, source=source, raw_payload=ev,
                    event_time=_event_time(ev.get("time")),
                )
                updated += 1
            continue  # add_suppression already stamps the row(s); skip the generic path

        # Terminal delivery failure (hard bounce / ESP block) → do-not-contact, so no
        # future send retries a dead address. Suppress by the event's email (like unsub,
        # even if the send row can't be matched); then fall through to still stamp the
        # matched row's "bounced"/"blocked" delivery status below.
        if _is_undeliverable(ev_name, ev):
            email = ev.get("email")
            if not email and custom_id:
                matched = await get_by_id(db, str(custom_id))
                email = matched.to_email if matched else None
            if email:
                await suppress_bounced(
                    db, email=email,
                    reason="blocked" if ev_name == "blocked" else "hard_bounce",
                    source=source, raw_payload=ev,
                    event_time=_event_time(ev.get("time")),
                )

        if not custom_id:
            continue
        row = await get_by_id(db, str(custom_id))
        if row is None:
            continue
        if _apply_delivery_event(row, ev.get("event"), _event_time(ev.get("time")), url=ev.get("url")):
            updated += 1
    return updated


async def record_brevo_events(db: AsyncSession, events: list[dict]) -> int:
    """Apply a batch of Brevo transactional-webhook events to their outreach rows, reusing
    the Mailjet path. Each Brevo event is normalized to the internal shape
    record_delivery_events expects — CustomID from the ``X-Mailin-custom`` header we set at
    send time (= the row id), the event name mapped via BREVO_EVENT_MAP, the timestamp from
    ``ts_event``/``ts``, and the recipient email — then delegated, so matching-by-id, the
    terminal-state guards, the events trail, and unsub→suppression are all shared with the
    Mailjet path. Brevo events with no internal mapping (request/deferred/error/sent) are
    dropped. Returns the number of rows changed."""
    normalized: list[dict] = []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        orig = (ev.get("event") or "").strip().lower()
        internal = BREVO_EVENT_MAP.get(orig)
        if internal is None:
            continue  # unmapped Brevo event (request/deferred/error/…) — nothing to record
        normalized.append({
            "CustomID": ev.get("X-Mailin-custom") or ev.get("x-mailin-custom"),
            "event": internal,
            "time": ev.get("ts_event") or ev.get("ts"),
            "email": ev.get("email"),
            # Brevo puts the clicked target on the "link" field (Mailjet uses "url");
            # carry it through so a click entry records exactly what was clicked.
            "url": ev.get("link") or ev.get("URL") or ev.get("url"),
            # BREVO_EVENT_MAP collapses hard_bounce/soft_bounce/invalid_email all to
            # "bounce", but only HARD failures suppress. Preserve that here (Mailjet
            # sends hard_bounce=true natively) so _is_undeliverable can tell them apart.
            "hard_bounce": orig in ("hard_bounce", "invalid_email"),
        })
    if not normalized:
        return 0
    return await record_delivery_events(db, normalized, source="brevo_webhook")


async def sent_status_for_jobs(db: AsyncSession, job_ids: list[str]) -> dict[str, dict]:
    """Latest successful send per job, split by channel — powers the row icons.

    Returns { job_id: { "email": {...} | absent, "linkedin": {...} | absent } }
    where each channel entry is the most-recent sent row's summary plus a
    per-channel followup_count. Only jobs with at least one sent row appear.
    """
    ids = [j for j in {*(job_ids or [])} if j]
    if not ids:
        return {}
    rows = (
        await db.execute(
            apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id)
            .where(
                EmailOutreachORM.job_id.in_(ids),
                EmailOutreachORM.status == "sent",
            )
            .order_by(EmailOutreachORM.created_at.asc())
        )
    ).scalars().all()

    out: dict[str, dict] = {}
    for row in rows:  # ascending → last write per (job, channel) wins as "latest"
        job_bucket = out.setdefault(row.job_id, {})
        channel = row.channel or "email"
        entry = job_bucket.get(channel)
        if entry is None:
            entry = {
                "status": "sent",
                "last_sent_at": None,
                "outreach_id": None,
                "outreach_kind": "initial",
                "followup_count": 0,
            }
            job_bucket[channel] = entry
        entry["last_sent_at"] = row.created_at.isoformat() if row.created_at else None
        entry["outreach_id"] = row.id
        entry["outreach_kind"] = row.outreach_kind or "initial"
        if (row.outreach_kind or "") == "followup":
            entry["followup_count"] += 1
    return out


async def thread_messages(
    db: AsyncSession,
    *,
    job_id: str | None = None,
    recruiter_id: str | None = None,
    limit: int = 200,
) -> list[EmailOutreachORM]:
    """Every send attempt (sent + failed) for a job or recruiter, oldest first —
    the outreach thread/history for that contact."""
    if not job_id and not recruiter_id:
        return []
    stmt = apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id)
    if job_id:
        stmt = stmt.where(EmailOutreachORM.job_id == job_id)
    if recruiter_id:
        stmt = stmt.where(EmailOutreachORM.recruiter_id == recruiter_id)
    stmt = stmt.order_by(EmailOutreachORM.created_at.asc()).limit(limit)
    return list((await db.execute(stmt)).scalars().all())


async def emails_for_job(
    db: AsyncSession,
    job_id: str | None,
    job_url: str | None,
    *,
    limit: int = 100,
) -> list[EmailOutreachORM]:
    """Every EMAIL send attempt (initial + follow-ups, sent + failed) for one job,
    newest first — the job detail page's "Outreach email" panel.

    Matched by ``job_id`` OR the normalized ``job_url``: auto-outreach rows carry
    the normalized job_url (stable across replace_run_jobs re-inserts), manual
    sends from the Jobs UI carry only the job_id. Tenant-scoped. Read-only."""
    preds = []
    if job_id:
        preds.append(EmailOutreachORM.job_id == job_id)
    key = normalize_job_url(job_url)
    if key:
        preds.append(EmailOutreachORM.job_url == key)
    if not preds:
        return []
    stmt = (
        apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id)
        .where(EmailOutreachORM.channel == "email", or_(*preds))
        .order_by(EmailOutreachORM.created_at.desc())
        .limit(limit)
    )
    return list((await db.execute(stmt)).scalars().all())


# Bounds for a client-supplied timezone offset (minutes). Real-world offsets span
# UTC-12:00..UTC+14:00; anything outside +/-14h is clamped.
_TZ_OFFSET_MIN_LIMIT = 840


def _clamp_tz_offset(tz_offset_min: int | None) -> int:
    """Coerce a JS `Date.getTimezoneOffset()` value into -840..840 (0 when absent/bad)."""
    try:
        v = int(tz_offset_min or 0)
    except (TypeError, ValueError):
        return 0
    return max(-_TZ_OFFSET_MIN_LIMIT, min(_TZ_OFFSET_MIN_LIMIT, v))


def _parse_day(
    raw: str | None, *, end: bool = False, tz_offset_min: int | None = 0
) -> datetime | None:
    """Parse a 'YYYY-MM-DD' filter value as a LOCAL calendar day and return its
    boundary as a UTC datetime: local start-of-day, or the start of the NEXT local
    day when `end` (so `created_at < end` is inclusive).

    `tz_offset_min` uses JS `Date.getTimezoneOffset()` semantics — minutes of
    UTC minus local (IST = -330, US Eastern = 300). Local midnight + offset = UTC
    instant, so 0 (the default) keeps the old UTC-day behaviour exactly."""
    if not raw:
        return None
    try:
        d = datetime.fromisoformat(str(raw)[:10]).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    d = d + timedelta(minutes=_clamp_tz_offset(tz_offset_min))
    return d + timedelta(days=1) if end else d


def _engagement_predicate(engagement: str | None):
    """Map a Mail-logs engagement-card key to its row predicate. MUST mirror the
    bucket counts in `outreach_list_stats` so a card's number matches the rows it
    filters to (e.g. 'opened' uses `opened_at IS NOT NULL`, which — since a click
    implies an open — includes clicked rows, exactly like the count). Returns None
    for an unknown/empty key so callers can no-op."""
    if not engagement:
        return None
    key = engagement.strip().lower()
    if key == "opened":
        return EmailOutreachORM.opened_at.isnot(None)
    if key == "replied":
        # Mirrors the "replied" count below: a send is "replied" once the inbound
        # reply webhook stamps its replied_at (denormalized from outreach_replies).
        return EmailOutreachORM.replied_at.isnot(None)
    if key == "auto_replied":
        return _has_auto_reply()
    if key in ("clicked", "unsubscribed", "blocked", "bounced"):
        return EmailOutreachORM.delivery_status == key
    return None


def _has_auto_reply():
    """Predicate: the send got at least one auto-reply (OOO, auto-acknowledgement…).
    Auto-replies never stamp replied_at, so this is the only way to see them per send."""
    return (
        select(OutreachReplyORM.id)
        .where(
            OutreachReplyORM.outreach_id == EmailOutreachORM.id,
            OutreachReplyORM.is_auto_reply.is_(True),
        )
        .exists()
    )


def _apply_list_filters(
    stmt, *, search=None, company=None, date_from=None, date_to=None, engagement=None,
    tz_offset_min=0,
):
    """Apply the Mail-logs list filters to a base `select(EmailOutreachORM)`:
      * `search` (point of contact) → joined poster/recruiter name OR recipient email
      * `company` → EmailOutreachORM.company (real column)
      * `date_from`/`date_to` → created_at range (end is inclusive), read as the
        caller's local calendar days via `tz_offset_min` (JS getTimezoneOffset)
      * `engagement` → one engagement-card bucket (opened/clicked/unsubscribed/blocked/bounced)
    Outerjoins to scraped_jobs/recruiters are 1:1 on the PK, so no row multiplication.
    Tenant-scoped first (belt-and-suspenders alongside RLS) so both the list and the
    stat counts that share this base only ever see the caller's tenant's rows."""
    stmt = apply_tenant(stmt, EmailOutreachORM.tenant_id)
    if search:
        like = f"%{search.strip()}%"
        stmt = (
            stmt.outerjoin(ScrapedJobORM, EmailOutreachORM.job_id == ScrapedJobORM.id)
            .outerjoin(RecruiterORM, ScrapedJobORM.recruiter_id == RecruiterORM.id)
            .where(
                or_(
                    func.coalesce(
                        func.nullif(ScrapedJobORM.job_poster_name, ""), RecruiterORM.person_name
                    ).ilike(like),
                    EmailOutreachORM.to_email.ilike(like),
                )
            )
        )
    if company:
        stmt = stmt.where(EmailOutreachORM.company.ilike(f"%{company.strip()}%"))
    df = _parse_day(date_from, tz_offset_min=tz_offset_min)
    dt = _parse_day(date_to, end=True, tz_offset_min=tz_offset_min)
    if df is not None:
        stmt = stmt.where(EmailOutreachORM.created_at >= df)
    if dt is not None:
        stmt = stmt.where(EmailOutreachORM.created_at < dt)
    eng = _engagement_predicate(engagement)
    if eng is not None:
        stmt = stmt.where(eng)
    return stmt


async def recent_outreach(
    db: AsyncSession,
    *,
    search: str | None = None,
    company: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    engagement: str | None = None,
    page: int = 1,
    page_size: int = 100,
    tz_offset_min: int = 0,
) -> tuple[list[EmailOutreachORM], int]:
    """Server-side paginated + filtered recent-outreach list for the Mail logs page.
    Returns `(rows, total)` where `total` is the whole filtered count (across pages),
    mirroring HarvestRunService.list_scraped_jobs."""
    base = _apply_list_filters(
        select(EmailOutreachORM), search=search, company=company,
        date_from=date_from, date_to=date_to, engagement=engagement,
        tz_offset_min=tz_offset_min,
    )
    total = (await db.execute(select(func.count()).select_from(base.subquery()))).scalar_one()
    stmt = (
        base.order_by(EmailOutreachORM.created_at.desc())
        .offset(max(0, (page - 1) * page_size))
        .limit(page_size)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return rows, total


async def template_stats(
    db: AsyncSession,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    tz_offset_min: int = 0,
) -> list[dict[str, Any]]:
    """Per-template engagement for INITIAL emails that went out (status 'sent' and a
    template_id), tenant-scoped and optionally date-filtered like the Mail-logs list.

    A send counts as replied when it — or a direct follow-up of it — has a human reply
    (replied_at; auto-replies never stamp it), so a template gets credit for replies
    that arrive after the first nudge. Rates are fractions of `sent` (0 when none).
    Rows are ordered by sent volume, largest first."""
    followup = aliased(EmailOutreachORM)
    thread_replied = or_(
        EmailOutreachORM.replied_at.isnot(None),
        select(followup.id).where(
            followup.parent_outreach_id == EmailOutreachORM.id,
            followup.replied_at.isnot(None),
        ).exists(),
    )
    base = _apply_list_filters(
        select(EmailOutreachORM), date_from=date_from, date_to=date_to,
        tz_offset_min=tz_offset_min,
    ).where(
        EmailOutreachORM.status == "sent",
        EmailOutreachORM.outreach_kind == "initial",
        EmailOutreachORM.template_id.isnot(None),
    ).subquery()
    # Re-select from the filtered subquery so the aggregate sees exactly the filtered rows.
    sq = aliased(EmailOutreachORM, base)
    replied_ids = select(EmailOutreachORM.id).where(thread_replied)
    stmt = (
        select(
            sq.template_id,
            func.count(),
            func.count(sq.opened_at),
            func.sum(case((sq.id.in_(replied_ids), 1), else_=0)),
        )
        .group_by(sq.template_id)
        .order_by(func.count().desc())
    )
    out: list[dict[str, Any]] = []
    for template_id, sent, opened, replied in (await db.execute(stmt)).all():
        sent, opened, replied = int(sent), int(opened or 0), int(replied or 0)
        out.append({
            "template_id": template_id,
            "sent": sent,
            "opened": opened,
            "replied": replied,
            "open_rate": round(opened / sent, 4) if sent else 0.0,
            "reply_rate": round(replied / sent, 4) if sent else 0.0,
        })
    return out


async def outreach_list_stats(
    db: AsyncSession,
    *,
    search: str | None = None,
    company: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    tz_offset_min: int = 0,
) -> dict[str, int]:
    """Whole-dataset engagement counts over the *filtered* Mail-logs set (so the stat
    panel stays accurate under pagination). Each count is a subquery over the shared
    filtered base; the UI shows every count as a percentage of `sent`.

      * sent         — successfully dispatched (status=='sent'); the "emails delivered"
                       headline AND the denominator for every percentage
      * failed       — send rejected by the relay at send time (status=='failed')
      * opened       — a recorded open (opened_at set; a click implies an open). Brevo's
                       'opened'/'first_opening' both feed this.
      * clicked      — headline delivery_status 'clicked'
      * unsubscribed — headline 'unsubscribed'
      * blocked      — headline 'blocked'
      * bounced      — headline 'bounced' (soft/hard/invalid collapse here; shown as
                       "Soft bounce" since only soft bounces are enabled)
      * auto_replied — sends that received at least one auto-reply (OOO etc.)
    """
    base = _apply_list_filters(
        select(EmailOutreachORM), search=search, company=company, date_from=date_from,
        date_to=date_to, tz_offset_min=tz_offset_min,
    )

    async def _count(stmt) -> int:
        """Row count of the given filtered select."""
        return (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()

    async def _status(value: str) -> int:
        """Count of filtered rows whose headline delivery_status equals ``value``."""
        return await _count(base.where(EmailOutreachORM.delivery_status == value))

    return {
        "sent": await _count(base.where(EmailOutreachORM.status == "sent")),
        "failed": await _count(base.where(EmailOutreachORM.status == "failed")),
        "opened": await _count(base.where(EmailOutreachORM.opened_at.isnot(None))),
        "clicked": await _status("clicked"),
        # Replies received — a send whose replied_at was stamped by the inbound-reply
        # webhook. Scoped to the same filtered set as every other count.
        "replied": await _count(base.where(EmailOutreachORM.replied_at.isnot(None))),
        # Sends that got an automatic response (OOO etc.) — shown as its own card;
        # mirrors _engagement_predicate("auto_replied").
        "auto_replied": await _count(base.where(_has_auto_reply())),
        "unsubscribed": await _status("unsubscribed"),
        "blocked": await _status("blocked"),
        "bounced": await _status("bounced"),
    }


async def latest_sent_email(
    db: AsyncSession,
    *,
    job_id: str | None = None,
    recruiter_id: str | None = None,
) -> EmailOutreachORM | None:
    """Most-recent successfully-sent EMAIL for a job/recruiter — the prior
    message a follow-up draft is built from."""
    if not job_id and not recruiter_id:
        return None
    stmt = apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id).where(
        EmailOutreachORM.channel == "email",
        EmailOutreachORM.status == "sent",
    )
    if job_id:
        stmt = stmt.where(EmailOutreachORM.job_id == job_id)
    if recruiter_id:
        stmt = stmt.where(EmailOutreachORM.recruiter_id == recruiter_id)
    stmt = stmt.order_by(EmailOutreachORM.created_at.desc()).limit(1)
    return (await db.execute(stmt)).scalar_one_or_none()


async def initial_email_sent(
    db: AsyncSession,
    *,
    job_id: str | None = None,
    recruiter_id: str | None = None,
) -> EmailOutreachORM | None:
    """The first successfully-sent INITIAL email for a job/recruiter, if any —
    the duplicate-send guard for initial outreach."""
    if not job_id and not recruiter_id:
        return None
    stmt = apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id).where(
        EmailOutreachORM.channel == "email",
        EmailOutreachORM.outreach_kind == "initial",
        EmailOutreachORM.status == "sent",
    )
    if job_id:
        stmt = stmt.where(EmailOutreachORM.job_id == job_id)
    if recruiter_id:
        stmt = stmt.where(EmailOutreachORM.recruiter_id == recruiter_id)
    stmt = stmt.order_by(EmailOutreachORM.created_at.asc()).limit(1)
    return (await db.execute(stmt)).scalar_one_or_none()


async def posting_already_emailed(db: AsyncSession, job_url: str | None) -> EmailOutreachORM | None:
    """The first successfully-sent INITIAL email for a given source posting
    (keyed by normalized job_url), if any — the cross-run posting-dedup backstop.

    Source-level harvest dedup is the primary guard (a re-seen posting isn't even
    re-scraped); this covers the gaps it can't: the manual sweep and within-run
    cross-source overlap. Returns None when no job_url is given (nothing to match)."""
    key = normalize_job_url(job_url)
    if not key:
        return None
    stmt = (
        apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id)
        .where(
            EmailOutreachORM.channel == "email",
            EmailOutreachORM.outreach_kind == "initial",
            EmailOutreachORM.status == "sent",
            EmailOutreachORM.job_url == key,
        )
        .order_by(EmailOutreachORM.created_at.asc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


# ── Recipient-level guards (auto-outreach) ─────────────────────────────────────
# Deliberately NOT tenant-scoped: they protect the PERSON on the other end, who
# must not be emailed twice in a day (or after replying) just because two tenants
# harvested the same company.

def _utc(dt: datetime) -> datetime:
    """Aware → UTC (SQLite compares stored UTC strings; Postgres doesn't care)."""
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt


async def recipient_emailed_since(db: AsyncSession, email: str, since: datetime) -> bool:
    """True when a successfully-sent INITIAL email went to ``email`` (any job, any
    tenant) at or after ``since``."""
    addr = (email or "").strip().lower()
    if not addr:
        return False
    stmt = select(EmailOutreachORM.id).where(
        EmailOutreachORM.channel == "email",
        EmailOutreachORM.outreach_kind == "initial",
        EmailOutreachORM.status == "sent",
        func.lower(EmailOutreachORM.to_email) == addr,
        func.coalesce(EmailOutreachORM.sent_at, EmailOutreachORM.created_at) >= _utc(since),
    ).limit(1)
    return (await db.execute(stmt)).first() is not None


async def recipient_has_replied(db: AsyncSession, email: str) -> bool:
    """True when ``email`` ever replied to any of our sends (any tenant)."""
    addr = (email or "").strip().lower()
    if not addr:
        return False
    stmt = select(EmailOutreachORM.id).where(
        func.lower(EmailOutreachORM.to_email) == addr,
        EmailOutreachORM.replied_at.isnot(None),
    ).limit(1)
    return (await db.execute(stmt)).first() is not None


async def companies_replied_since(db: AsyncSession, since: datetime) -> set[str]:
    """Normalized company keys (company_service.normalize_company_key) of every
    company where someone replied to one of our sends at or after ``since``."""
    from app.services.company_service import normalize_company_key

    stmt = select(EmailOutreachORM.company).where(
        EmailOutreachORM.replied_at.isnot(None),
        EmailOutreachORM.replied_at >= _utc(since),
    ).distinct()
    return {k for (c,) in (await db.execute(stmt)).all() if (k := normalize_company_key(c or ""))}


async def get_by_id(db: AsyncSession, outreach_id: str) -> EmailOutreachORM | None:
    """Fetch one outreach send row by id, or None.

    Not tenant-scoped (unlike the list/stat queries here): webhook handlers use it to
    match provider events, which arrive without a tenant context. User-facing paths
    must use get_by_id_for_tenant instead.
    """
    return (
        await db.execute(select(EmailOutreachORM).where(EmailOutreachORM.id == outreach_id))
    ).scalar_one_or_none()


async def get_by_id_for_tenant(db: AsyncSession, outreach_id: str) -> EmailOutreachORM | None:
    """Fetch one outreach send row by id within the current tenant (apply_tenant), or
    None — the lookup for user-facing paths, so a client tenant can't read or follow up
    another tenant's send by guessing its id."""
    stmt = apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id).where(
        EmailOutreachORM.id == outreach_id
    )
    return (await db.execute(stmt)).scalar_one_or_none()


# ── Send claim (duplicate-initial-send guard) ───────────────────────────────────
# Both send paths (the manual route and auto-outreach) write the send-log row as
# status "pending" BEFORE the SMTP hand-off, re-checking for an existing initial
# send in the same transaction, then flip it to "sent"/"failed" afterwards. A
# concurrent second attempt sees the pending row and backs off. On Postgres the
# re-check is serialized with a transaction-scoped advisory lock per job and per
# recipient (released at commit); SQLite serializes writers on its own. Every
# "has this been sent?" read here filters status == "sent", so a pending row is
# never shown or counted as sent.
PENDING_STATUS = "pending"


def _lock_key(name: str) -> int:
    """Stable signed 64-bit advisory-lock key for ``name``."""
    return int.from_bytes(hashlib.sha1(name.encode("utf-8")).digest()[:8], "big", signed=True)


async def _lock_send_keys(db: AsyncSession, row: EmailOutreachORM) -> None:
    """Take Postgres transaction-scoped advisory locks on the send's job and recipient
    (sorted, so two claimers never deadlock). No-op on other dialects."""
    if db.get_bind().dialect.name != "postgresql":
        return
    keys = set()
    if row.job_id:
        keys.add(_lock_key(f"outreach-initial:job:{row.job_id}"))
    if row.recruiter_id:
        keys.add(_lock_key(f"outreach-initial:recruiter:{row.recruiter_id}"))
    if row.to_email:
        keys.add(_lock_key(f"outreach-initial:to:{row.to_email.strip().lower()}"))
    for key in sorted(keys):
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


async def _existing_initial_claim(
    db: AsyncSession, row: EmailOutreachORM, recipient_since: datetime | None
) -> EmailOutreachORM | None:
    """An initial email (sent OR pending) that makes ``row`` a duplicate: same job/
    recruiter as initial_email_sent matches (tenant-scoped the same way), or — when
    ``recipient_since`` is given — any tenant's initial send to the same address since
    then (mirrors recipient_emailed_since)."""
    live = EmailOutreachORM.status.in_(("sent", PENDING_STATUS))
    if row.job_id or row.recruiter_id:
        stmt = apply_tenant(select(EmailOutreachORM), EmailOutreachORM.tenant_id).where(
            EmailOutreachORM.channel == "email",
            EmailOutreachORM.outreach_kind == "initial",
            EmailOutreachORM.id != row.id,
            live,
        )
        if row.job_id:
            stmt = stmt.where(EmailOutreachORM.job_id == row.job_id)
        if row.recruiter_id:
            stmt = stmt.where(EmailOutreachORM.recruiter_id == row.recruiter_id)
        hit = (
            await db.execute(stmt.order_by(EmailOutreachORM.created_at.asc()).limit(1))
        ).scalar_one_or_none()
        if hit is not None:
            return hit
    addr = (row.to_email or "").strip().lower()
    if recipient_since is not None and addr:
        stmt = select(EmailOutreachORM).where(
            EmailOutreachORM.channel == "email",
            EmailOutreachORM.outreach_kind == "initial",
            EmailOutreachORM.id != row.id,
            live,
            func.lower(EmailOutreachORM.to_email) == addr,
            func.coalesce(EmailOutreachORM.sent_at, EmailOutreachORM.created_at)
            >= _utc(recipient_since),
        ).limit(1)
        return (await db.execute(stmt)).scalar_one_or_none()
    return None


async def claim_initial_send(
    db: AsyncSession,
    row: EmailOutreachORM,
    *,
    check: bool = True,
    recipient_since: datetime | None = None,
) -> EmailOutreachORM | None:
    """Claim a send by adding ``row`` (built with status "pending") to the session.

    With ``check`` (initial sends without a user-confirmed re-send) it first locks the
    job/recipient (Postgres) and re-checks for an existing sent-or-pending initial
    email (see _existing_initial_claim); if one exists it is returned and ``row`` is
    NOT added. Returns None when the claim succeeded. The caller must COMMIT before the
    SMTP hand-off so concurrent claimers see the pending row, then record the outcome
    with apply_send_outcome / finalize_send."""
    if check:
        await _lock_send_keys(db, row)
        existing = await _existing_initial_claim(db, row, recipient_since)
        if existing is not None:
            return existing
    db.add(row)
    await db.flush()
    return None


def apply_send_outcome(
    row: EmailOutreachORM,
    *,
    status: str,
    provider_message_id: str | None,
    error_message: str | None,
) -> None:
    """Record the SMTP outcome on a claimed (pending) row: the transport status, the
    Message-ID and error, and — on success — the same optimistic delivered seed
    build_email_outreach_row applies (delivery_status "delivered", delivered_at = the
    send-attempt time)."""
    row.status = status
    row.provider_message_id = provider_message_id
    row.error_message = error_message
    if status == "sent":
        row.delivery_status = "delivered"
        row.delivered_at = row.sent_at or datetime.now(timezone.utc)


async def finalize_send(
    db: AsyncSession,
    outreach_id: str,
    *,
    status: str,
    provider_message_id: str | None,
    error_message: str | None,
) -> bool:
    """Load a claimed row by id (unscoped — it was just written by this process) and
    apply_send_outcome to it. Returns False when the row is gone."""
    row = await get_by_id(db, outreach_id)
    if row is None:
        return False
    apply_send_outcome(
        row, status=status, provider_message_id=provider_message_id,
        error_message=error_message,
    )
    return True


def build_email_outreach_row(
    *,
    id: str,
    job_id: str | None,
    recruiter_id: str | None,
    provider_message_id: str | None,
    company: str,
    client_type: str,
    tone: str,
    to_email: str,
    from_email: str,
    subject: str,
    body: str,
    fallback_used: bool,
    status: str,
    error_message: str | None,
    sent_by: str,
    outreach_kind: str = "initial",
    parent_outreach_id: str | None = None,
    sent_at: datetime | None = None,
    body_html: str | None = None,
    job_url: str | None = None,
    template_id: str | None = None,
) -> EmailOutreachORM:
    """Construct an EmailOutreachORM send-log row for an EMAIL outreach send — the
    single source of truth for the row shape shared by the manual send route
    (outreach_routes.send_email) and the automated end-of-harvest sweep
    (auto_outreach_service), so the two writers can't drift.

    Seeds the optimistic delivery lifecycle exactly as the manual route did: a
    successful hand-off to Mailjet (``status == "sent"`` — send_email_with_attachments
    raises otherwise) counts as delivered immediately, so the row shows "Delivered"
    without waiting on a webhook; the event webhook only advances it further
    (opened/clicked) or to a terminal negative (bounced/blocked/spam). A failed send
    leaves the delivery fields NULL, as does a "pending" claim (claim_initial_send),
    whose outcome is applied later by apply_send_outcome / finalize_send."""
    delivered = status == "sent"
    when = sent_at or datetime.now(timezone.utc)
    return EmailOutreachORM(
        id=id,
        tenant_id=get_current_tenant_id(),
        job_id=job_id,
        recruiter_id=recruiter_id,
        channel="email",
        outreach_kind=outreach_kind,
        parent_outreach_id=parent_outreach_id,
        provider_message_id=provider_message_id,
        company=company,
        client_type=client_type,
        tone=tone or "",
        # Initial-email template (outreach_templates); "" collapses to NULL.
        template_id=(template_id or "").strip() or None,
        to_email=to_email,
        from_email=from_email,
        subject=subject,
        body=body,
        body_html=body_html,
        attachment_name="",
        llm_generated=not fallback_used,
        fallback_used=fallback_used,
        status=status,
        error_message=error_message,
        # The real send-attempt instant, recorded for BOTH sent and failed rows
        # (unlike delivered_at, which is success-only). `when` is the caller's
        # captured send time, else now().
        sent_at=when,
        # Normalized source posting key — the cross-run posting-dedup backstop
        # (posting_already_emailed matches on it). "" collapses to NULL.
        job_url=normalize_job_url(job_url) or None,
        delivery_status="delivered" if delivered else None,
        delivered_at=when if delivered else None,
        sent_by=sent_by,
    )
