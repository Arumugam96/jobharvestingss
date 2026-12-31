"""
LinkedIn Harvest Agent API routes.

Visible endpoints (Swagger)
───────────────────────────
  POST   /run-linkedin-agent             trigger a LinkedIn harvest run now
  POST   /linkedin-setup-session         open Chrome profile for one-time manual login
  GET    /linkedin-auth-status           check current LinkedIn session state (non-destructive)
  GET    /linkedin-results               list all saved LinkedIn result files
  GET    /linkedin-results/{run_id}      retrieve one saved result
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.agents.linkedin_agent import (
    LinkedInAgent,
    LinkedInLoginError,
    LinkedInScrapedJob,
)
from app.core.dependencies import get_current_user, require_admin
from app.core.proactor import needs_proactor, run_in_proactor
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import HarvestRunORM, ScrapedJobORM
from app.services import run_guard
from app.models.response_models import LinkedInJob, LinkedInRunResponse
from app.services.config_service import ConfigService
from app.services.harvest_run_service import (
    HarvestRunService,
    data_source_mode,
    db_read,
    db_write,
    filters_view,
    resolve_read,
    run_to_result_summary,
)
from app.services.phone_mask_service import mask_blocked_phones
from app.services.linkedin_storage_service import LinkedInStorageService

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["LinkedIn Harvest Agent"])

# ── Auth-state detection constants ────────────────────────────────────────────

_GATED     = ("/login", "/checkpoint", "/challenge", "/authwall", "/uas/")
_MFA_PATHS = ("/checkpoint", "/challenge")


def _detect_auth_state(url: str) -> str:
    """Return a structured auth state string based on the current browser URL."""
    if any(p in url for p in _MFA_PATHS):
        return "mfa_required"
    if any(p in url for p in ("/login", "/authwall", "/uas/")):
        return "login_required"
    if "linkedin.com" in url:
        return "logged_in"
    return "unknown"

_config_svc  = ConfigService()
_storage_svc = LinkedInStorageService()


# ── Request models ─────────────────────────────────────────────────────────────

class SetupSessionRequest(BaseModel):
    """Body for POST /linkedin-setup-session. `account` selects which LinkedIn
    identity to log in as; restricted to the two supported ids (also prevents
    path traversal via the account-keyed session filename / profile dir)."""
    account: Literal["1", "2"] = "1"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _make_run_id(keyword: str, location: str) -> str:
    """Build a run id: UTC timestamp + "_linkedin_" + a 30-char keyword/location slug."""
    ts   = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    slug = re.sub(r"[^a-z0-9]+", "_", f"{keyword} {location}".lower()).strip("_")
    return f"{ts}_linkedin_{slug[:30]}"


def _err(msg: str, reason: str = "") -> JSONResponse:
    """Failure body `{"status": "failed", "message", "reason"?}` returned with HTTP 200."""
    body: dict[str, Any] = {"status": "failed", "message": msg}
    if reason:
        body["reason"] = reason
    return JSONResponse(status_code=200, content=body)


def _to_linkedin_job(j: LinkedInScrapedJob) -> LinkedInJob:
    """Map a scraped LinkedIn job onto the API response model (source fixed to "LinkedIn")."""
    return LinkedInJob(
        job_title       = j.job_title,
        company         = j.company,
        location        = j.location,
        salary          = j.salary,
        experience      = j.experience,
        posted_date     = j.posted_date,
        job_url         = j.job_url,
        job_description = j.job_description,
        skills          = j.skills,
        work_mode       = j.work_mode,
        company_url     = j.company_url,
        employment_type = j.employment_type,
        source          = "LinkedIn",
        job_poster_name         = j.job_poster_name,
        job_poster_designation  = j.job_poster_designation,
        linkedin_profile_url    = j.linkedin_profile_url,
        job_poster_company      = j.job_poster_company,
        job_poster_email        = j.job_poster_email,
        job_poster_phone        = j.job_poster_phone,
    )


def _to_scraped_job_dict(j: LinkedInScrapedJob) -> dict[str, Any]:
    """LinkedInScrapedJob -> ScrapedJobORM's canonical dict shape (see
    HarvestRunService.bulk_insert_scraped_jobs)."""
    return {
        "source":                 "LinkedIn",
        "job_title":              j.job_title,
        "company":                j.company,
        "location":               j.location,
        "salary":                 j.salary,
        "experience":             j.experience,
        "posted_date":            j.posted_date,
        "job_url":                j.job_url,
        "job_description":        j.job_description,
        "skills":                 j.skills,
        "work_mode":              j.work_mode,
        "company_url":            j.company_url,
        "company_size":           j.company_size,
        "employment_type":        j.employment_type,
        "job_poster_name":        j.job_poster_name,
        "job_poster_designation": j.job_poster_designation,
        "linkedin_profile_url":   j.linkedin_profile_url,
        "current_company":        j.job_poster_company,
        "email_id":               j.job_poster_email,
        "contact_number":         j.job_poster_phone,
    }


def _scraped_job_to_linkedin_dict(j: ScrapedJobORM) -> dict[str, Any]:
    """ScrapedJobORM -> the exact dict shape LinkedInJob.model_dump() produces."""
    return {
        "job_title":              j.job_title,
        "company":                j.company,
        "location":               j.location,
        "salary":                 j.salary,
        "experience":             j.experience,
        "posted_date":            j.posted_date,
        "job_url":                j.job_url,
        "job_description":        j.job_description,
        "skills":                 j.skills,
        "work_mode":              j.work_mode,
        "company_url":            j.company_url,
        "employment_type":        j.employment_type,
        "source":                 j.source,
        "job_poster_name":        j.job_poster_name,
        "job_poster_designation": j.job_poster_designation,
        "linkedin_profile_url":   j.linkedin_profile_url,
        "job_poster_company":     j.current_company,
        "job_poster_email":       j.email_id,
        "job_poster_phone":       j.contact_number,
    }


def _run_to_linkedin_payload(run: HarvestRunORM) -> dict[str, Any]:
    """HarvestRunORM (+ its ScrapedJobORM rows) -> the payload shape the old
    per-run JSON files (_storage_svc.save_results) used to have."""
    return {
        "run_id":      run.run_id,
        "executed_at": run.started_at.isoformat() if run.started_at else "",
        "status":      run.status,
        "source":      "LinkedIn",
        "total_found": run.combined_count,
        "filters":     filters_view(run.filters_snapshot),
        "jobs":        [_scraped_job_to_linkedin_dict(j) for j in run.jobs],
        "token_usage": run.token_usage or {},
    }


# ══════════════════════════════════════════════════════════════════════════════
# POST /run-linkedin-agent
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/run-linkedin-agent", status_code=status.HTTP_200_OK)
async def run_linkedin_agent() -> Any:
    """
    Trigger a LinkedIn harvest run using the current harvest_config.json settings.
    Edit search filters via PUT /harvest-config or the Rule Engine UI.
    Returns: run_id, status, source, total_found, saved_to, jobs.
    """
    config = _config_svc.load()
    f      = config.filters

    run_id  = _make_run_id(f.keyword, f.location)
    now_iso = datetime.now(timezone.utc).isoformat()

    log = logger.bind(run_id=run_id, keyword=f.keyword, location=f.location)
    log.info("linkedin_search_started", max_jobs=f.max_jobs)

    async def _do_harvest() -> tuple[list[LinkedInScrapedJob], dict, list[dict], list[dict]]:
        """Run the LinkedIn scrape; returns (jobs, token usage, LLM call log, re-enrich queue)."""
        agent = LinkedInAgent()
        jobs = await agent.harvest(
            filters  = f,
            headless = config.browser.resolved_headless,
            slow_mo  = config.browser.slow_mo_ms,
        )
        return jobs, agent.get_token_usage(), agent.get_llm_call_log(), agent.get_reenrich_queue()

    # Single-flight: reject if a harvest is already running (raises 409).
    async with run_guard.single_flight(run_id, "LinkedIn"):
        try:
            if needs_proactor():
                log.debug("using_proactor_thread")
                scraped, token_usage, llm_calls, reenrich_queue = await run_in_proactor(_do_harvest)
            else:
                scraped, token_usage, llm_calls, reenrich_queue = await _do_harvest()

        except LinkedInLoginError as exc:
            log.error("linkedin_login_failed", error=str(exc))
            return _err("LinkedIn login failed — check credentials or run /linkedin-save-session", str(exc))

        except Exception as exc:
            log.exception("linkedin_harvest_error", error=str(exc))
            return _err("LinkedIn harvest failed", str(exc) or "Unexpected error during scraping")

    log.info("linkedin_jobs_extracted", total=len(scraped))

    jobs = [_to_linkedin_job(j) for j in scraped]
    log.info("linkedin_token_usage", **token_usage["total"])

    async def _mirror_run_to_db(response: LinkedInRunResponse) -> None:
        """Best-effort mirror of this run into the DB: run row, token usage, jobs and LLM calls.

        Jobs whose extraction fell back to selectors only (all LLM providers down) are queued for
        re-enrichment and flagged pending. Each step goes through db_write, so DB errors are logged
        and swallowed; nothing more is written if the run row could not be created.
        """
        run_pk = await db_write(lambda db: HarvestRunService(db).create_run(
            run_id           = run_id,
            source           = "LinkedIn",
            sources          = ["LinkedIn"],
            filters_snapshot = f.model_dump(),
            started_at       = datetime.now(timezone.utc),
        ))
        if not run_pk:
            return
        await db_write(lambda db: HarvestRunService(db).update_run(
            run_pk,
            status         = response.status,
            completed_at   = datetime.now(timezone.utc),
            json_path      = response.saved_to or None,
            combined_count = response.total_found,
            token_usage    = token_usage,
        ))
        await db_write(lambda db: HarvestRunService(db).bulk_insert_scraped_jobs(
            run_pk, [_to_scraped_job_dict(j) for j in scraped],
        ))
        await db_write(lambda db: HarvestRunService(db).bulk_insert_llm_calls(run_pk, llm_calls))
        # Store any jobs that degraded to selector-only (all LLM providers down)
        # for re-enrichment on a later run, and flag their rows as pending.
        if reenrich_queue:
            await db_write(lambda db: HarvestRunService(db).enqueue_reenrichment(run_pk, reenrich_queue))
            await db_write(lambda db: HarvestRunService(db).mark_extraction_pending(
                run_pk, [it["job_url"] for it in reenrich_queue if it.get("job_url")],
            ))

    # ── No results ────────────────────────────────────────────────────────────
    if not jobs:
        response = LinkedInRunResponse(
            run_id      = run_id,
            status      = "no_results",
            source      = "LinkedIn",
            total_found = 0,
            executed_at = now_iso,
            saved_to    = "",
            jobs        = [],
            token_usage = token_usage,
        )
        await _mirror_run_to_db(response)
        return response.model_dump()

    # ── Success ───────────────────────────────────────────────────────────────
    response = LinkedInRunResponse(
        run_id      = run_id,
        status      = "success",
        source      = "LinkedIn",
        total_found = len(jobs),
        executed_at = now_iso,
        saved_to    = "",
        jobs        = jobs,
        token_usage = token_usage,
    )

    # Results are persisted to the database only (see _mirror_run_to_db) —
    # no per-run JSON file is written anymore; GET /linkedin-results reads
    # the DB, with the file store kept solely as a legacy fallback.
    log.info("linkedin_jobs_saved", count=len(jobs))

    await _mirror_run_to_db(response)
    return response.model_dump()


# ══════════════════════════════════════════════════════════════════════════════
# POST /linkedin-setup-session
# ══════════════════════════════════════════════════════════════════════════════

@router.post(
    "/linkedin-setup-session",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_admin)],
)
async def setup_linkedin_session(body: SetupSessionRequest | None = None) -> Any:
    """
    Opens Chrome with the dedicated harvest agent profile directory.

    **Admins only** (403 otherwise): it drives the shared internal browser and
    replaces the account's LinkedIn session for every tenant.

    **Account**: `account` in the request body ("1" or "2") selects which
    LinkedIn identity to log in as. Each account uses its own isolated Chrome
    profile dir and saves its own session file, so logging into account "2"
    never detects or overwrites account "1"'s session. Defaults to "1".

    **Session reuse**: if the account's Chrome profile already has a valid
    LinkedIn session the endpoint returns immediately without opening a login page.

    **MFA**: if LinkedIn requests multi-factor authentication, leave the browser
    open, complete MFA in the window, and the session is saved automatically.

    Profile directory: data/chrome_profile[_<account>] (base configurable in
    harvest_config.json). Times out after 10 minutes.
    """
    from app.scrapers.browser_manager import PersistentBrowserManager
    from app.services.session_manager import SessionManager, account_profile_dir

    account        = (body.account if body else "1")
    config         = ConfigService().load()
    chrome_profile = account_profile_dir(config.browser.chrome_profile, account)

    async def _open_for_login() -> dict:
        """Open a headed persistent-profile browser and wait for LinkedIn to be logged in.

        Clears stale Chrome Singleton* lock files first. Reuses an existing session when the home
        page lands logged in and the `li_at` cookie is present; otherwise opens the login page and
        polls every 2 s for up to 10 minutes (MFA included). Saves the session file on success and
        returns the auth result dict; raises RuntimeError on timeout.
        """
        from pathlib import Path as _Path

        # ── Step 0: Clear Chrome profile lock files before launching ─────────
        # Prevents "browser has been closed" crash when a previous Playwright
        # instance left the profile locked (e.g. after a headless auth check).
        _profile_path = _Path(chrome_profile)
        for _lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            _lf = _profile_path / _lock
            if _lf.exists():
                try:
                    _lf.unlink()
                    logger.info("chrome_profile_lock_cleared", lock=_lock)
                except Exception:
                    pass

        async with PersistentBrowserManager(
            profile_dir = chrome_profile,
            headless    = False,
        ) as pbm:
            page = await pbm.new_page()

            # ── Step 1: Navigate to LinkedIn home — checks session in ONE pass ─
            # LinkedIn redirects to /feed if already logged in, or to /login if not.
            # This avoids a double-navigation (feed → login) that can cause a race.
            logger.info(
                "linkedin_browser_launched",
                msg     = "Browser launched. Navigating to LinkedIn…",
                profile = chrome_profile,
            )
            await page.goto(
                "https://www.linkedin.com/",
                wait_until = "domcontentloaded",
                timeout    = 30_000,
            )
            await page.wait_for_timeout(3_000)

            state = _detect_auth_state(page.url)

            if state == "logged_in":
                # Verify li_at is actually present — URL alone can be a false positive
                # when LinkedIn serves a cached shell without issuing an auth token.
                ctx_cookies = await pbm.context.cookies()
                li_at_ok    = any(c["name"] == "li_at" for c in ctx_cookies)
                if li_at_ok:
                    logger.info(
                        "linkedin_session_valid",
                        msg = "Session already valid — skipping login page.",
                        url = page.url,
                    )
                    sm = SessionManager("linkedin", account)
                    await sm.save_session(page)
                    return {
                        "auth_status": "logged_in",
                        "action":      "session_reused",
                        "account":     account,
                        "profile":     chrome_profile,
                    }
                # li_at missing: LinkedIn served cached shell without auth token
                logger.warning(
                    "linkedin_session_false_positive",
                    msg = "URL shows /feed but li_at is absent — session not valid. Forcing fresh login.",
                    url = page.url,
                )
                state = "login_required"

            # ── Step 2: Session expired — navigate to login if not already there
            logger.info(
                "linkedin_session_expired",
                msg = "Session expired — opening LinkedIn login page.",
                url = page.url[:80],
            )
            if state not in ("login_required", "mfa_required"):
                await page.goto(
                    "https://www.linkedin.com/login",
                    wait_until = "domcontentloaded",
                    timeout    = 30_000,
                )
                await page.wait_for_timeout(2_000)
                state = _detect_auth_state(page.url)

            logger.info(
                "linkedin_login_page_opened",
                msg     = "LinkedIn login page is open. Please enter your credentials in the browser window.",
                profile = chrome_profile,
            )

            # ── Step 3: Poll for auth state transitions (10 min) ─────────────
            prev_state = state
            for _ in range(300):   # 300 × 2 s = 10 min
                await page.wait_for_timeout(2_000)
                url   = page.url
                state = _detect_auth_state(url)

                if state != prev_state:
                    if state == "mfa_required":
                        logger.info(
                            "linkedin_mfa_detected",
                            msg         = "LinkedIn requested MFA. Complete authentication in the browser window.",
                            url         = url[:80],
                            next_action = "Enter the code from your authenticator app or SMS.",
                        )
                    elif state == "login_required":
                        logger.info("linkedin_login_page", url=url[:80])
                    elif state == "logged_in":
                        logger.info(
                            "linkedin_login_success",
                            msg = "Authentication successful.",
                            url = url[:80],
                        )
                    prev_state = state

                if state == "logged_in":
                    # Verify li_at is present before accepting the logged_in state
                    ctx_cookies = await pbm.context.cookies()
                    if any(c["name"] == "li_at" for c in ctx_cookies):
                        break
                    # li_at still absent — wait for it to be set
                    state = prev_state
            else:
                raise RuntimeError("Setup timed out — login not completed within 10 minutes")

            # ── Step 4: Persist to Chrome profile (auto) + sessions JSON ────
            sm = SessionManager("linkedin", account)
            await sm.save_session(page)
            logger.info(
                "linkedin_session_saved",
                account      = account,
                profile      = chrome_profile,
                session_file = str(sm.session_path),
                msg          = "Session saved. Future runs will reuse it automatically.",
            )

        return {
            "auth_status": "logged_in",
            "action":      "logged_in_and_saved",
            "account":     account,
            "profile":     chrome_profile,
        }

    try:
        if needs_proactor():
            result: dict = await run_in_proactor(_open_for_login)
        else:
            result = await _open_for_login()
        # Logged in (fresh or reused) → settle any global "LinkedIn login needed"
        # request for this account.
        try:
            from app.services import login_required
            login_required.clear(login_required.SOURCE_LINKEDIN, account,
                                 kind=login_required.KIND_LOGIN)
        except Exception as exc:
            logger.debug("linkedin_login_required_clear_failed", error=str(exc))
        return {
            "status":  "ready",
            "message": "LinkedIn session active. Future /run-linkedin-agent calls will reuse it automatically.",
            **result,
        }
    except Exception as exc:
        logger.error("linkedin_setup_session_failed", account=account, error=str(exc))
        return _err("Failed to set up LinkedIn session", str(exc))


# ══════════════════════════════════════════════════════════════════════════════
# GET /linkedin-auth-status
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/linkedin-auth-status", status_code=status.HTTP_200_OK)
async def linkedin_auth_status() -> Any:
    """
    Check current LinkedIn session state.

    Uses the saved session file of the configured LinkedIn account
    (harvest_config sources.linkedin_account) with a non-persistent browser —
    avoids locking the Chrome profile directory so POST /linkedin-setup-session
    can always launch cleanly. "logged_in" requires both a non-gated URL and the
    li_at session cookie (the same check setup-session uses).

    Returns one of:
      `{"status": "logged_in"}`        — session is valid, harvesting can start
      `{"status": "login_required"}`   — session expired, call POST /linkedin-setup-session
      `{"status": "mfa_required"}`     — checkpoint page, call POST /linkedin-setup-session
      `{"status": "no_session"}`       — no session file, call POST /linkedin-setup-session
      `{"status": "error", ...}`       — browser failed to launch
    """
    from app.scrapers.browser_manager import BrowserManager
    from app.services.session_manager import SessionManager

    account = str(_config_svc.load().sources.linkedin_account or "1")
    sm = SessionManager("linkedin", account)

    if not sm.session_exists():
        logger.info("linkedin_auth_status_no_session")
        return {
            "status":  "no_session",
            "message": "No session file found. Call POST /linkedin-setup-session to log in.",
        }

    async def _check() -> dict:
        # Use non-persistent BrowserManager with session file — never locks Chrome profile
        """Open /feed/ headless with the saved session file and classify where LinkedIn lands.

        A non-gated URL without the li_at cookie counts as "login_required".
        Returns `{"status", "url", "message"}`, or `{"status": "error"}` if navigation fails.
        """
        async with BrowserManager(
            headless      = True,
            storage_state = sm.storage_state_arg(),
        ) as bm:
            page = await bm.new_page()
            try:
                await page.goto(
                    "https://www.linkedin.com/feed/",
                    wait_until = "domcontentloaded",
                    timeout    = 25_000,
                )
                await page.wait_for_timeout(2_000)
                url   = page.url
                state = _detect_auth_state(url)
                if state == "logged_in":
                    # URL alone can be a false positive (cached shell, guest page) —
                    # require the li_at auth cookie, as /linkedin-setup-session does.
                    cookies = await page.context.cookies()
                    if not any(c["name"] == "li_at" for c in cookies):
                        state = "login_required"
                logger.info("linkedin_auth_status_checked", state=state, url=url[:80],
                            account=account)
                result: dict = {"status": state, "url": url}
                if state == "logged_in":
                    result["message"] = "Session valid — harvest agent can start immediately."
                elif state == "mfa_required":
                    result["message"] = "LinkedIn requested MFA. Call POST /linkedin-setup-session and complete MFA in the browser window."
                else:
                    result["message"] = "Session expired. Call POST /linkedin-setup-session to log in."
                return result
            except Exception as exc:
                return {"status": "error", "error": str(exc)}

    try:
        if needs_proactor():
            result: dict = await run_in_proactor(_check)
        else:
            result = await _check()
        return result
    except Exception as exc:
        logger.error("linkedin_auth_status_error", error=str(exc))
        return {"status": "error", "error": str(exc)}


# ══════════════════════════════════════════════════════════════════════════════
# GET /linkedin-results
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/linkedin-results", status_code=status.HTTP_200_OK)
async def list_linkedin_results() -> Any:
    """List all saved LinkedIn harvest run files, newest first."""
    mode = data_source_mode()
    runs, source = await resolve_read(
        mode,
        lambda: db_read(lambda db: HarvestRunService(db).list_runs(source="LinkedIn")),
        lambda: _storage_svc.list_results(),
    )
    if source == "database":
        results = [run_to_result_summary(r) for r in runs] if runs else []
        return {"total_runs": len(results), "results": results}

    return {"total_runs": len(runs), "results": runs}


# ══════════════════════════════════════════════════════════════════════════════
# GET /linkedin-results/{run_id}
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/linkedin-results/{run_id}", status_code=status.HTTP_200_OK)
async def get_linkedin_result(
    run_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    """Return the full JSON payload for a single saved LinkedIn run."""
    mode = data_source_mode()
    run, source = await resolve_read(
        mode,
        lambda: db_read(lambda db: HarvestRunService(db).get_by_run_id(run_id, source="LinkedIn")),
        lambda: _storage_svc.get_result(run_id),
    )
    if source == "database":
        if run is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No LinkedIn result found for run_id '{run_id}'",
            )
        return await mask_blocked_phones(_run_to_linkedin_payload(run), current_user)

    data = run
    if data is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No LinkedIn result found for run_id '{run_id}'",
        )
    return await mask_blocked_phones(data, current_user)
