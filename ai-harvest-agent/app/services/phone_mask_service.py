"""Hides blocked phone numbers from everyone but admins.

A number is *blocked* once a logged call marked it do-not-call or invalid
(phone_contact_flags.dnc_at / invalid_at). Non-admins then get it as "••••••3210" in
every API response, so a blocked number never reaches their browser; admins see it and
can remove the flag (which unhides it). Other outcomes never hide a number.

Clients send a masked number back when they log a call (a blocked contact may still
ring in) or load its history. ``resolve_masked_phone`` maps it to the job's real
number, so a mask is never stored.
"""
from __future__ import annotations

import re
from typing import Any

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.contact_keys import phone_key
from app.core.tenant_context import apply_tenant
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import ScrapedJobORM
from app.models.phone_call_log import PhoneCallLogORM
from app.models.phone_contact_flag import PhoneContactFlagORM
from app.models.recruiter import RecruiterORM

MASK_CHAR = "•"
_QUERY_CHUNK = 1000

# Response fields holding one phone number.
_PHONE_FIELDS = frozenset({
    "phone", "contact_number", "phone_scraped", "phone_recruiter", "company_contact_phone",
    "job_poster_phone", "recruiter_phone",
})
# Posting text, which can quote the poster's number (LinkedIn Feed leads usually do).
_TEXT_FIELDS = frozenset({"job_description", "job_description_html"})
_TEXT_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,18}\d")


def hides_blocked_phones(user: Any) -> bool:
    """True when ``user`` must not see blocked numbers (every non-admin). A direct
    (non-HTTP) route call passes the Depends() default object: nothing is hidden."""
    return isinstance(user, AuthenticatedUser) and not user.is_admin


def mask_phone_number(phone: str) -> str:
    """"+91 98400 13210" → "••••••3210" (the last 2 digits only for a short number)."""
    key = phone_key(phone)
    return MASK_CHAR * 6 + key[-(4 if len(key) >= 8 else 2):]


def is_masked(phone: Any) -> bool:
    """True for a value produced by mask_phone_number."""
    return isinstance(phone, str) and MASK_CHAR in phone


def _collect_keys(node: Any, keys: set[str]) -> None:
    """Add the phone key of every number found in ``node`` (nested dicts / lists)."""
    if isinstance(node, dict):
        for name, value in node.items():
            if isinstance(value, str):
                if name in _PHONE_FIELDS:
                    keys.add(phone_key(value))
                elif name in _TEXT_FIELDS:
                    keys.update(phone_key(m) for m in _TEXT_PHONE_RE.findall(value))
            else:
                _collect_keys(value, keys)
    elif isinstance(node, (list, tuple)):
        for value in node:
            _collect_keys(value, keys)


def _masked_copy(node: Any, blocked: set[str]) -> Any:
    """A copy of ``node`` with every blocked number masked (the input may be cached)."""
    if isinstance(node, dict):
        out: dict[Any, Any] = {}
        for name, value in node.items():
            if isinstance(value, str) and name in _PHONE_FIELDS:
                hide = not is_masked(value) and phone_key(value) in blocked
                out[name] = mask_phone_number(value) if hide else value
            elif isinstance(value, str) and name in _TEXT_FIELDS:
                out[name] = _TEXT_PHONE_RE.sub(
                    lambda m: mask_phone_number(m[0]) if phone_key(m[0]) in blocked else m[0],
                    value)
            else:
                out[name] = _masked_copy(value, blocked)
        return out
    if isinstance(node, (list, tuple)):
        return [_masked_copy(value, blocked) for value in node]
    return node


async def blocked_keys(db: AsyncSession, keys: set[str]) -> set[str]:
    """The phone keys among ``keys`` flagged do-not-call or invalid (tenant-scoped)."""
    wanted = sorted(k for k in keys if k)
    F = PhoneContactFlagORM
    out: set[str] = set()
    for i in range(0, len(wanted), _QUERY_CHUNK):
        out.update((await db.execute(apply_tenant(
            select(F.phone_key).where(F.phone_key.in_(wanted[i:i + _QUERY_CHUNK]),
                                      or_(F.dnc_at.is_not(None), F.invalid_at.is_not(None))),
            F.tenant_id,
        ))).scalars().all())
    return out


async def mask_blocked_phones(payload: Any, user: Any, db: AsyncSession | None = None) -> Any:
    """``payload`` (a JSON-shaped response) with blocked numbers masked for a non-admin
    ``user``; returned unchanged for admins or when nothing in it is blocked. Without
    ``db`` it opens its own read session; if that read fails (the JSON-file fallback while
    the database is down) every number is masked, since none could be checked."""
    if not hides_blocked_phones(user):
        return payload
    keys: set[str] = set()
    _collect_keys(payload, keys)
    keys.discard("")
    if not keys:
        return payload
    if db is not None:
        blocked = await blocked_keys(db, keys)
    else:
        from app.services.harvest_run_service import db_read

        result = await db_read(lambda session: blocked_keys(session, keys))
        blocked = keys if result is None else result
    return _masked_copy(payload, blocked) if blocked else payload


async def job_numbers(db: AsyncSession, job_ids: list[str]) -> list[str]:
    """Every number shown on or called for these jobs (tenant-scoped)."""
    ids = [j for j in dict.fromkeys(job_ids) if j]
    if not ids:
        return []
    J, R, L = ScrapedJobORM, RecruiterORM, PhoneCallLogORM
    rows = (await db.execute(apply_tenant(
        select(J.contact_number, R.contact_number, J.company_contact_phone)
        .outerjoin(R, J.recruiter_id == R.id).where(J.id.in_(ids)), J.tenant_id,
    ))).all()
    called = (await db.execute(apply_tenant(
        select(L.phone).where(L.job_id.in_(ids), L.cleared_at.is_(None)).distinct(),
        L.tenant_id,
    ))).scalars().all()
    return list(dict.fromkeys(
        p.strip() for p in [*(v for row in rows for v in row), *called] if (p or "").strip()))


async def resolve_masked_phone(db: AsyncSession, job_id: str, phone: str) -> str:
    """The job's real number behind a masked ``phone`` (any other value is returned as
    is). 422 when the job has no such number."""
    if not is_masked(phone):
        return phone
    for number in await job_numbers(db, [job_id]):
        if mask_phone_number(number) == phone.strip():
            return number
    raise HTTPException(status_code=422, detail="This hidden number is no longer on the job.")
