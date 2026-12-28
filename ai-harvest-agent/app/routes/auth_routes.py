"""OTP-based email authentication endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.core.dependencies import get_current_user, get_db_session, get_email_sender
from app.core.security import client_ip, create_access_token
from app.models.auth import (
    AuthenticatedUser,
    MessageResponse,
    RequestOTPIn,
    TokenResponse,
    VerifyOTPIn,
)
from app.services.auth_service import (
    AuthService,
    OTPRequestError,
    OTPVerifyError,
    OTPVerifyThrottledError,
)
from app.services.email_service import EmailSender
from app.services.session_service import SessionService

router = APIRouter(prefix="/auth", tags=["Auth"])

GENERIC_OTP_SENT_MESSAGE = "If the email address is eligible, an OTP has been sent."


def _set_session_cookie(response: Response, token: str, settings: Settings) -> None:
    """Attach the persistent session as a Secure, HttpOnly, SameSite cookie."""
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.session_lifetime_days * 86_400,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite=settings.session_cookie_samesite,
        domain=settings.session_cookie_domain or None,
        path="/",
    )


def _clear_session_cookie(response: Response, settings: Settings) -> None:
    """Delete the session cookie — attributes must match those it was set with."""
    response.delete_cookie(
        key=settings.session_cookie_name,
        secure=settings.session_cookie_secure,
        samesite=settings.session_cookie_samesite,
        domain=settings.session_cookie_domain or None,
        path="/",
    )


@router.post("/request-otp", response_model=MessageResponse, summary="Request a login OTP")
async def request_otp(
    payload: RequestOTPIn,
    request: Request,
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    email_sender: EmailSender = Depends(get_email_sender),
) -> MessageResponse | JSONResponse:
    """Email a one-time login code to `email`.

    Any previous unused code for the address is invalidated. Always answers with the same generic
    message (so it does not reveal whether the email is known); returns 429 with a `Retry-After`
    header when a code was requested too recently for the email, or the client IP has made
    too many OTP requests in the throttle window.
    """
    service = AuthService(db, settings, email_sender)
    try:
        await service.request_otp(payload.email, client_ip=client_ip(request))
    except OTPRequestError as exc:
        # Returned (not raised): raising here would propagate through
        # get_db_session's dependency and roll back anything the service
        # already persisted for this request.
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": exc.message},
            headers=headers,
        )
    return MessageResponse(message=GENERIC_OTP_SENT_MESSAGE)


@router.post("/verify-otp", response_model=TokenResponse, summary="Verify OTP and obtain an access token")
async def verify_otp(
    payload: VerifyOTPIn,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    email_sender: EmailSender = Depends(get_email_sender),
) -> TokenResponse | JSONResponse:
    """Verify the emailed OTP, sign the user in and return a bearer access token.

    On success the user is created if new (tenant chosen by `workspace`, else by email domain), a
    persistent session is minted and set as the HttpOnly session cookie, and a JWT is returned for
    API clients. Returns 401 for a wrong, expired, already-used or attempt-exhausted code; a wrong
    code still counts against the attempt cap. Every failure also counts against the client IP;
    after too many in the throttle window the IP gets 429 (with `Retry-After`) instead.
    """
    service = AuthService(db, settings, email_sender)
    try:
        user = await service.verify_otp(
            payload.email, payload.otp, workspace=payload.workspace,
            client_ip=client_ip(request),
        )
    except OTPVerifyThrottledError as exc:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": "Too many failed attempts. Please try again later."},
            headers={"Retry-After": str(exc.retry_after)},
        )
    except OTPVerifyError:
        # Returned (not raised) so the failed-attempt increment the service
        # just recorded survives — see AuthService.verify_otp for why.
        return JSONResponse(
            status_code=status.HTTP_401_UNAUTHORIZED,
            content={"detail": "Invalid or expired OTP"},
        )

    # Mint the persistent session and set it as an HttpOnly cookie so the browser
    # stays signed in across refreshes/restarts without re-OTP. The access_token
    # is still returned for backward compatibility (Swagger / API clients) — the
    # web app ignores it and relies solely on the cookie.
    session_token = await SessionService(db, settings).create_session(
        user.id, request.headers.get("user-agent", "")
    )
    _set_session_cookie(response, session_token, settings)
    access_token = create_access_token(subject=user.id, email=user.email, settings=settings)
    return TokenResponse(access_token=access_token)


@router.post("/logout", response_model=MessageResponse, summary="Revoke the current session")
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> MessageResponse:
    """Revoke the session behind the cookie (if any) and clear it. Safe to call
    without a valid session — always returns 200 so logout never gets stuck."""
    cookie_token = request.cookies.get(settings.session_cookie_name)
    if cookie_token:
        await SessionService(db, settings).revoke(cookie_token)
    _clear_session_cookie(response, settings)
    return MessageResponse(message="Logged out")


@router.get("/me", summary="Get the current authenticated user + tenant slip")
async def read_current_user(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The user plus their tenant's "slip" — branding + feature flags the frontend
    renders from (theme accent, brand name, which nav items to show). The backend
    still enforces data access independently via RLS + query scoping; this is
    presentation only."""
    from sqlalchemy import select

    from app.models.tenant import TenantORM

    tenant_row = (
        await db.execute(select(TenantORM).where(TenantORM.id == current_user.tenant_id))
    ).scalar_one_or_none()
    cfg = (tenant_row.config or {}) if tenant_row is not None else {}
    return {
        **current_user.model_dump(),
        # True only when the backend runs with AUTH_ENABLED=false (dev bypass).
        # The frontend uses it at runtime to show the tenant-switcher pill even
        # in production builds; with auth on it's always False.
        "auth_bypass": not settings.auth_enabled,
        "tenant": {
            "id": current_user.tenant_id,
            "name": tenant_row.name if tenant_row else "SightSpectrum",
            "type": tenant_row.type if tenant_row else "internal",
            "region": tenant_row.region if tenant_row else "",
            "theme": cfg.get("theme", {}),
            # feedAdminAssign: admins get "Assign to BL" on LinkedIn Feed rows while
            # feed round-robin is off (POST /jobs/{id}/assign-to). Server-wide, not
            # per tenant; the endpoint enforces it too.
            "features": {
                **cfg.get("features", {}),
                "feedAdminAssign": not settings.linkedin_feed_round_robin_assign,
            },
        },
    }
