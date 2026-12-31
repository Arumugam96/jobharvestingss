"""
POST /run-harvest-agent — unified harvest trigger (async / background).
GET  /harvest-status/{job_id} — live status polling.

Design contract
───────────────
• POST accepts ONLY {} or {"config_id": "active"}.  No search criteria.
  All harvesting parameters come from harvest_config.json.
• The endpoint returns HTTP 202 immediately with a job_id.
  The harvest runs in the background and can be polled via GET /harvest-status/{job_id}.

Execution flow (background task)
────────────────────────────────
1. Load harvest_config.json  (config_service)
2. Determine enabled sources
3. Run sources in priority order: Naukri → LinkedIn → Dice  (via OrchestratorAgent)
4. Apply business filters (domain / hiring entity / GCC / salary / work mode)
5. Run company verification if enabled
6. Save per-source result files to data/results/<source>/
7. Update data/results/run_history/run_history.json
8. Mark job complete in JobTracker

Response (202)
──────────────
{
    "job_id":  "a1b2c3d4...",
    "status":  "running",
    "message": "Harvest started in background"
}

Poll GET /harvest-status/{job_id} for progress and final results.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.agents.orchestrator_agent import OrchestratorAgent, OrchestratorResult
from app.config import get_settings
from app.core.dependencies import get_current_user
from app.core.exceptions import DailyJobLimitExceededError, JobAlreadyRunningError, LLMUnavailableError
from app.core.proactor import needs_proactor, run_in_proactor
from app.core.tenant_context import get_current_tenant_id
from app.models.auth import AuthenticatedUser
from app.models.harvest_run import HarvestRunORM
from app.services.config_service import ConfigService
from app.services.email_service import EmailSender
from app.services.harvest_notification_service import send_harvest_report
from app.services.harvest_run_service import (
    CONTACT_FILTER_TOKENS,
    HarvestRunService,
    data_source_mode,
    db_read,
    db_write,
    final_save_timeout,
    resolve_read,
)
from app.services.harvest_backup_service import write_harvest_backup
from app.services import run_guard
from app.services.job_tracker import JobTracker
from app.services.phone_mask_service import mask_blocked_phones
from app.services.reenrichment_service import run_reenrichment_sweep  # noqa: F401 — sweep disabled below; kept for tests' monkeypatch
from app.services.report_service import compute_harvest_insights, merged_job_dicts
from app.services.run_history_service import RunHistoryService
from app.services.source_status import (
    finalize_source_status,
    initial_source_status,
    per_source_counts,
)

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["Harvest Agent"])

_config_svc  = ConfigService()
_history_svc = RunHistoryService()


# ── Request model ──────────────────────────────────────────────────────────────

class HarvestAgentRequest(BaseModel):
    """
    Execution trigger payload.

    Only config_id is accepted — no search criteria.
    All harvesting parameters are loaded from harvest_config.json.
    """
    config_id: str = "active"


# ── Helpers ────────────────────────────────────────────────────────────────────

def _make_run_id() -> str:
    """Build a unified-harvest run id: the UTC timestamp (YYYYmmdd_HHMMSS)."""
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _err(msg: str, reason: str = "") -> JSONResponse:
    """Failure body `{"status": "failed", "message", "reason"?}` returned with HTTP 200."""
    body: dict[str, Any] = {"status": "failed", "message": msg}
    if reason:
        body["reason"] = reason
    return JSONResponse(status_code=200, content=body)


def _filters_snapshot(cfg) -> dict:
    """Snapshot of the config's search filters, stored as the run row's `filters_snapshot`."""
    f = cfg.filters
    return {
        "keyword":                  f.keyword,
        "location":                 f.location,
        "job_type":                 f.job_type,
        "work_mode":                f.work_mode,
        "search_window_hours":      f.search_window_hours,
        "max_jobs":                 f.max_jobs,
        "domain":                   f.domain,
        "hiring_entity":            f.hiring_entity,
        "gcc_mode":                 f.gcc_mode,
        "salary_min":               f.salary_min,
        "salary_max":               f.salary_max,
        "salary_currency":          f.salary_currency,
        "include_undisclosed_salary": f.include_undisclosed_salary,
        "naukri_company_types":     list(f.naukri_company_types),
        "verification_enabled":     f.verification.enabled,
    }


async def _persist_reenrich_queue(run_pk: str, queue: list[dict], log) -> None:
    """Store jobs that degraded to selector-only (all LLM providers down) as
    pending reenrichment_tasks, and flag their scraped_jobs rows as pending, so a
    later run's start-of-run sweep can re-extract them. No-op on a healthy run."""
    if not queue:
        return
    try:
        inserted = await db_write(
            lambda db: HarvestRunService(db).enqueue_reenrichment(run_pk, queue)
        )
        urls = [it["job_url"] for it in queue if it.get("job_url")]
        await db_write(lambda db: HarvestRunService(db).mark_extraction_pending(run_pk, urls))
        log.info("harvest_reenrich_enqueued", queued=inserted, degraded=len(queue))
    except Exception as exc:
        log.warning("harvest_reenrich_enqueue_failed", error=str(exc))


def _run_to_job_status_dict(run: HarvestRunORM) -> dict[str, Any]:
    """Maps a HarvestRunORM row onto the exact shape JobStatus.to_dict()
    already returns, so GET /harvest-status/{job_id} is unchanged for callers
    (plus the additive per-source `sources` map — see _public_sources)."""
    return {
        "job_id":       run.job_id or "",
        "run_id":       run.run_id,
        "status":       run.status,
        "progress":     run.progress,
        "message":      run.message or "",
        "linkedin":     run.linkedin_count,
        "naukri":       run.naukri_count,
        "dice":         run.dice_count,
        "combined":     run.combined_count,
        "started_at":   run.started_at.isoformat() if run.started_at else "",
        "completed_at": run.completed_at.isoformat() if run.completed_at else "",
        "excel_path":   run.excel_path or "",
        "json_path":    run.json_path or "",
        "error":        run.error or "",
        "token_usage":  run.token_usage or {},
        "sources":      _public_sources(getattr(run, "source_status", None), run.status, run.error or ""),
    }


def _public_sources(snapshot: dict | None, run_status: str, run_error: str = "") -> dict[str, Any]:
    """Per-source live status for GET /harvest-status — one
    {state, count, message, reason, error, updated_at} entry per ENABLED source,
    keyed "naukri" | "linkedin" | "dice". {} for runs that predate it. Once the
    run has ended, a source still marked pending/running (process restart, run
    aborted) is reported as failed/skipped rather than spinning forever."""
    if not isinstance(snapshot, dict):
        return {}
    return finalize_source_status(snapshot, run_status or "", run_error)


def _run_to_history_entry(run: HarvestRunORM) -> dict[str, Any]:
    """Maps a HarvestRunORM row onto the exact shape RunHistoryService.make_entry()
    already returns, so GET /run-history[/{run_id}] is unchanged for callers."""
    # run_type lets the UI render a LinkedIn Home Feed lead run distinctly from a
    # job-harvest run — they share the Run History page. source=None → job harvest
    # (multi-source orchestrator); source="LinkedIn Feed" → feed lead run.
    run_type = "feed" if run.source == "LinkedIn Feed" else "harvest"
    return {
        "run_id":         run.run_id,
        "sources":        run.sources or [],
        "source":         run.source,
        "run_type":       run_type,
        "started_at":     run.started_at.isoformat() if run.started_at else "",
        "completed_at":   run.completed_at.isoformat() if run.completed_at else "",
        "status":         run.status,
        "jobs_found":     run.combined_count,
        "verified_jobs":  run.verified_jobs,
        "direct_clients": run.direct_clients,
        "gcc":            run.gcc,
        "staffing_firms": run.staffing_firms,
        "ambiguous":      run.ambiguous,
        "error":          run.error,
        # Post-harvest phase split: scrape end + {"scrape_s","outreach_s","resdex_sweep_s"}.
        "scrape_completed_at": (
            run.scrape_completed_at.isoformat()
            if getattr(run, "scrape_completed_at", None) else ""
        ),
        "phase_timings":  getattr(run, "phase_timings", None) or {},
        "phone_insights_sent_at": (
            run.phone_insights_sent_at.isoformat()
            if getattr(run, "phone_insights_sent_at", None) else None
        ),
    }


# ══════════════════════════════════════════════════════════════════════════════
# Naukri recruiter pre-flight (Resdex) — one background check at harvest start
# ══════════════════════════════════════════════════════════════════════════════

# Strong refs so a fire-and-forget pre-flight task isn't garbage-collected mid-run.
_preflight_tasks: set[asyncio.Task] = set()

RECRUITER_PREFLIGHT_REASON = (
    "Resdex candidate search (after this harvest) needs the Naukri recruiter login"
)


def _should_preflight_recruiter(enabled: list[str]) -> bool:
    """One recruiter-session check at harvest start, so a logged-out Resdex session
    is flagged while the (long) harvest runs instead of at the end. Only when Resdex
    is on; skipped for a recruiter-mode Naukri harvest (its own pre-check covers
    it), while the login window holds the recruiter profile, and when a
    "Naukri recruiter login needed" request is already pending."""
    settings = get_settings()
    if not settings.resdex_enabled:
        return False
    if "naukri" in enabled and settings.naukri_browser_mode == "recruiter":
        return False
    from app.agents.naukri_recruiter_agent import login_window_open
    from app.services import login_required

    if login_window_open():
        return False
    if login_required.pending(login_required.SOURCE_NAUKRI_RECRUITER) is not None:
        return False
    return True


async def _recruiter_preflight() -> None:
    """Headless verify of the recruiter profile; logged out → raise the global
    "Naukri recruiter login needed" request. Never raises."""
    try:
        from app.agents.naukri_recruiter_agent import NaukriRecruiterAgent, login_window_open
        from app.services import login_required

        if login_window_open():
            return

        def _factory():
            """Build the headless recruiter verify coroutine (no legacy session import)."""
            return NaukriRecruiterAgent(headless=True).verify(import_legacy=False)

        result = await run_in_proactor(_factory) if needs_proactor() else await _factory()
        logged_in = bool((result or {}).get("logged_in"))
        logger.info("naukri_recruiter_preflight", logged_in=logged_in)
        if not logged_in:
            login_required.raise_login_required(
                login_required.SOURCE_NAUKRI_RECRUITER, reason=RECRUITER_PREFLIGHT_REASON,
            )
    except Exception as exc:
        logger.warning("naukri_recruiter_preflight_failed", error=str(exc))


def _start_recruiter_preflight(enabled: list[str]) -> asyncio.Task | None:
    """Fire the pre-flight in the background when it applies — never awaited by the
    harvest, never raises into it. Returns the task (tests) or None."""
    try:
        if not _should_preflight_recruiter(enabled):
            return None
        task = asyncio.create_task(_recruiter_preflight(), name="naukri-recruiter-preflight")
        _preflight_tasks.add(task)
        task.add_done_callback(_preflight_tasks.discard)
        return task
    except Exception as exc:
        logger.warning("naukri_recruiter_preflight_not_started", error=str(exc))
        return None


# ══════════════════════════════════════════════════════════════════════════════
# Background harvest task
# ══════════════════════════════════════════════════════════════════════════════

# Strong refs so a fire-and-forget harvest task isn't garbage-collected mid-run.
_harvest_tasks: set[asyncio.Task] = set()


def _on_harvest_task_done(task: asyncio.Task) -> None:
    """Done-callback for a background harvest task: drop its strong ref and log
    an exception (or cancellation) it ended with, so a failure is never silent."""
    _harvest_tasks.discard(task)
    if task.cancelled():
        logger.warning("harvest_task_cancelled", task=task.get_name())
        return
    exc = task.exception()
    if exc is not None:
        logger.error("harvest_task_failed", task=task.get_name(), error=str(exc), exc_info=exc)


async def _run_harvest_background(
    job_id:   str,
    run_id:   str,
    config:   Any,
    now_iso:  str,
    enabled:  list[str],
    run_pk:   str | None = None,
    wait_for_login: bool = True,
) -> None:
    """Background entry point — releases the single-flight guard no matter how
    the run ends (success, LLM outage, or unexpected failure).

    An exception escaping the pipeline (e.g. in post-scrape reporting) is logged
    with its stack trace and NOT re-raised; the run is first driven to a terminal
    status by _finalize_unfinished_run, so a row stuck at 'running' can't make
    run_guard.db_conflict reject every later run until a restart."""
    state: dict[str, Any] = {}
    try:
        await _run_harvest_background_impl(
            job_id, run_id, config, now_iso, enabled, run_pk, wait_for_login, state=state,
        )
    except Exception as exc:
        logger.exception(
            "harvest_background_unhandled", job_id=job_id, run_id=run_id, error=str(exc),
        )
        await _finalize_unfinished_run(job_id, run_pk, state, exc)
    finally:
        run_guard.end()


async def _finalize_unfinished_run(
    job_id: str, run_pk: str | None, state: dict[str, Any], exc: Exception,
) -> None:
    """Write a terminal status for a run whose pipeline raised. Never raises.

    No-op once the pipeline already wrote its terminal status (state["terminal"]).
    If the scrape finished and its jobs were saved (state["result"] + state["saved"])
    the run keeps its scrape outcome (stopped / success / no_results) with an error
    note naming the failed post-scrape step; otherwise it is marked failed."""
    if state.get("terminal"):
        return
    try:
        err = f"{type(exc).__name__}: {exc}"
        result: OrchestratorResult | None = state.get("result")
        snap = (state.get("latest_sources") or {}).get("snap") or {}
        fields: dict[str, Any] = {}
        if result is not None and state.get("saved"):
            stopped = run_guard.is_stop_requested()
            status_str = "stopped" if stopped else (
                "success" if result.total_jobs > 0 else "no_results"
            )
            error = f"Post-harvest step failed: {err}"
            message = (
                f"Harvest finished — {result.total_jobs} jobs saved (post-harvest step failed)"
            )
            snap = result.source_status or snap
            fields = {
                "combined_count":      result.total_jobs,
                "scrape_completed_at": result.completed_at,
                "report_pending":      stopped and result.total_jobs > 0,
            }
        else:
            status_str, error, message = "failed", err, f"Harvest failed: {exc}"
        now = datetime.now(timezone.utc)
        final_sources = finalize_source_status(snap, status_str, error)
        JobTracker.update(
            job_id, status=status_str, progress=100, message=message, error=error,
            completed_at=now.isoformat(), sources=final_sources,
        )
        if run_pk:
            await db_write(lambda db: HarvestRunService(db).update_run(
                run_pk, status=status_str, progress=100, message=message, error=error,
                completed_at=now, source_status=final_sources, **fields,
            ))
    except Exception as fin_exc:
        logger.exception("harvest_finalize_failed", job_id=job_id, error=str(fin_exc))


async def _run_harvest_background_impl(
    job_id:   str,
    run_id:   str,
    config:   Any,
    now_iso:  str,
    enabled:  list[str],
    run_pk:   str | None = None,
    wait_for_login: bool = True,
    state:    dict[str, Any] | None = None,
) -> None:
    """Runs the full harvest in a background asyncio task, updating JobTracker.

    `state` (optional, filled in place) records progress for the caller's
    failure handling: "latest_sources" (live per-source snapshot holder),
    "result" (once the scrape returned), "saved" (once its jobs were persisted)
    and "terminal" (once a terminal run status was written)."""
    state = {} if state is None else state
    log = logger.bind(job_id=job_id, run_id=run_id, sources=enabled)
    log.info("harvest_background_start")

    # Resdex pre-flight: one non-blocking recruiter-session check in the background
    # so a logout is surfaced (global login banner) while this long run proceeds.
    _start_recruiter_preflight(enabled)

    # Apollo's own credit reading before any enrichment — the report's "credits this
    # run" is the reading at report time minus this one (None → snapshot fallback).
    from app.services import apollo_credit_usage
    apollo_start = await apollo_credit_usage.take_snapshot()

    # Per-source live status (GET /harvest-status `sources`): every enabled source
    # starts "pending"; the orchestrator's SourceStatusTracker then reports each
    # source's own state/count/message via _on_source_status below. `latest`
    # keeps the newest snapshot so the failure paths can finalize it.
    latest_sources: dict[str, dict] = {"snap": initial_source_status(enabled)}
    state["latest_sources"] = latest_sources
    JobTracker.update(job_id, sources=latest_sources["snap"])
    if run_pk:
        await db_write(lambda db: HarvestRunService(db).update_run(
            run_pk, source_status=latest_sources["snap"],
        ))

    # Re-enrichment sweep: retry jobs that degraded to selector-only on an earlier
    # run because the LLM was down. Runs before scraping so a recovered LLM
    # backfills the backlog; bounded by REENRICHMENT_SWEEP_LIMIT and self-limiting
    # if the LLM is still down. Never raises — a sweep failure must not block the run.
    # Disabled for now (re-enable by uncommenting the block below).
    # try:
    #     JobTracker.update(job_id, progress=5, message="Re-enriching earlier jobs…")
    #     sweep = await run_reenrichment_sweep()
    #     if sweep.get("done") or sweep.get("expired"):
    #         log.info("harvest_reenrichment_sweep", **sweep)
    # except Exception as exc:
    #     log.warning("harvest_reenrichment_sweep_failed", error=str(exc))

    JobTracker.update(job_id, progress=10, message="Starting orchestrator")

    # Source-level cross-run dedup (LinkedIn): load the set of job_urls already
    # harvested within the lookback window so the agent skips re-scraping them —
    # they never re-enter the pipeline (no re-extract, no re-email). Best-effort:
    # a load failure must not block the run (falls back to no skip).
    _settings = get_settings()
    already_harvested: set[str] = set()
    if _settings.harvest_dedup_at_source:
        try:
            already_harvested = await db_read(
                lambda db: HarvestRunService(db).recent_harvested_job_urls(
                    _settings.harvest_skip_already_harvested_days
                )
            ) or set()
            log.info(
                "harvest_source_dedup_loaded",
                known_urls=len(already_harvested),
                within_days=_settings.harvest_skip_already_harvested_days,
            )
        except Exception as exc:
            log.warning("harvest_source_dedup_load_failed", error=str(exc))

    # The tenant's company overrides + DB keyword terms — read once per run (so
    # admin edits apply to the next harvest without a restart). Best-effort: a
    # load failure (None) classifies with the JSON lists only and skips the LLM
    # hiring-entity check (it needs the cache to know who was already asked).
    from app.services.company_classification_service import load_classification_context

    classification_context = await db_read(lambda db: load_classification_context(db))
    if classification_context is None:
        log.warning("harvest_classification_context_load_failed")
    else:
        log.info(
            "harvest_classification_context_loaded",
            overrides=len(classification_context.overrides),
            keywords=sum(len(v) for v in classification_context.keywords.values()),
        )

    orch = OrchestratorAgent(
        config, already_harvested=already_harvested,
        classification_context=classification_context,
    )

    async def _on_status(msg: str) -> None:
        """Mirror an orchestrator status message onto the JobTracker entry and the log."""
        # Surfaces live progress (e.g. "waiting for LinkedIn login…") to
        # GET /harvest-status/{job_id} while the run is still in flight.
        JobTracker.update(job_id, message=msg)
        log.info("harvest_status_update", message=msg)

    # ── Incremental persistence + live progress ───────────────────────────────
    # As each LinkedIn page (and each other source) is scraped, persist those
    # jobs to the DB immediately so a mid-scrape crash/kill keeps them — and bump
    # a live "jobs saved" count the frontend polls via GET /harvest-status. These
    # rows are RAW (pre-classification/dedup); the end-of-run reconcile below
    # replaces them atomically with the final result.all_jobs.
    main_loop = asyncio.get_event_loop()
    # Decided HERE, on the main loop: inside the proactor worker thread
    # needs_proactor() sees that thread's ProactorEventLoop and returns False,
    # so asking it from within _do_write would never marshal.
    marshal_to_main = needs_proactor()
    saved_counter = {"n": 0}

    async def _do_write(coro):
        """Await a DB write coroutine, marshalled onto the main loop when the scrape runs on the
        proactor worker thread (the asyncpg pool belongs to the main loop).
        """
        # On Windows --reload, run_all runs on a proactor worker thread; the
        # asyncpg pool is bound to the main loop, so marshal DB writes back to it.
        # On Linux/EC2 (needs_proactor False) run_all is on the main loop already.
        if marshal_to_main:
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, main_loop))
        return await coro

    async def _persist(unified: list) -> None:
        """Persist a batch of raw scraped jobs as soon as they are scraped and bump the live count.

        Only rows that actually landed are counted. Never raises: the end-of-run reconcile rewrites
        the final job set anyway. No-op without a run row or with an empty batch.
        """
        if not run_pk or not unified:
            return
        try:
            dicts = [j.to_dict() for j in unified]

            async def _insert(db) -> bool:
                """Bulk-insert the batch; True tells success apart from a swallowed error."""
                await HarvestRunService(db).bulk_insert_scraped_jobs(run_pk, dicts)
                return True

            # db_write swallows DB errors (→ None): only count rows that landed,
            # so "N jobs saved" never runs ahead of the database.
            if await _do_write(db_write(_insert)) is not True:
                log.warning("harvest_incremental_persist_not_saved", batch=len(dicts))
                return
            saved_counter["n"] += len(dicts)
            n = saved_counter["n"]
            msg = f"Harvesting… {n} jobs saved so far"
            JobTracker.update(job_id, combined=n, message=msg)
            await _do_write(db_write(lambda db: HarvestRunService(db).update_run(run_pk, combined_count=n, message=msg)))
            log.info("harvest_incremental_persist", saved=n, batch=len(dicts))
        except Exception as exc:
            # Best-effort: a persist hiccup must never abort the scrape — the
            # end-of-run reconcile re-writes the canonical set regardless.
            log.warning("harvest_incremental_persist_failed", error=str(exc))

    async def _on_source_status(snapshot: dict) -> None:
        """Record the orchestrator's per-source state/count snapshot in JobTracker and the run row.

        Also mirrors the per-source counts onto the legacy linkedin/naukri/dice count fields. The DB
        write is best-effort.
        """
        # Per-source state/count/message from the orchestrator's tracker — already
        # throttled there (state/count changes immediately, message-only changes
        # at most every few seconds). Mirrors the live per-source counts onto the
        # legacy linkedin/naukri/dice fields so they rise during the run too.
        latest_sources["snap"] = snapshot
        counts = per_source_counts(snapshot)
        JobTracker.update(job_id, sources=snapshot, **counts)
        if not run_pk:
            return
        try:
            await _do_write(db_write(lambda db: HarvestRunService(db).update_run(
                run_pk,
                source_status=snapshot,
                **{f"{src}_count": n for src, n in counts.items()
                   if src in ("linkedin", "naukri", "dice")},
            )))
        except Exception as exc:
            log.warning("harvest_source_status_persist_failed", error=str(exc))

    try:
        # wait_for_login: a manually-triggered run (POST /run-harvest-agent)
        # passes True — if LinkedIn isn't authenticated, pause and wait for a
        # human to log in via "Watch Live Browser" instead of failing
        # immediately. The scheduled/unattended path passes False: no one is
        # present to complete a login, so fail fast instead of hanging.
        if needs_proactor():
            log.debug("using_proactor_thread")
            result: OrchestratorResult = await run_in_proactor(
                lambda: orch.run_all(
                    wait_for_login=wait_for_login, on_status=_on_status, on_persist=_persist,
                    on_source_status=_on_source_status,
                )
            )
        else:
            result = await orch.run_all(
                wait_for_login=wait_for_login, on_status=_on_status, on_persist=_persist,
                on_source_status=_on_source_status,
            )
    except LLMUnavailableError as exc:
        # The extraction LLM went down mid-run AND no other enabled source
        # completed (an outage that only stops LinkedIn while Naukri/Dice finish
        # does NOT land here — run_all returns normally with result.llm_outage
        # set). Surface the provider error verbatim (the local-LLM message names
        # LOCAL_LLM_MODEL + "contact the admin team"), but KEEP whatever jobs
        # were scraped before the outage.
        err_msg = exc.message
        log.error("harvest_background_llm_unavailable", error=err_msg)
        partial: OrchestratorResult | None = getattr(exc, "partial_result", None)
        final_sources = finalize_source_status(
            (partial.source_status if partial is not None and partial.source_status else None)
            or latest_sources["snap"],
            "failed", err_msg,
        )

        if partial is not None and partial.all_jobs:
            # Local backup first (replaced by the next harvest) — the jobs survive
            # even if the DB save below fails or the process dies mid-save.
            partial_dicts = [j.to_dict() for j in partial.all_jobs]
            await write_harvest_backup(
                run_id=run_id, run_pk=run_pk, status="failed", jobs=partial_dicts,
            )
            if run_pk:
                # Replace any provisional incrementally-persisted rows with the
                # partial set (delete + insert atomically).
                saved = await db_write(
                    lambda db: HarvestRunService(db).replace_run_jobs(run_pk, partial_dicts),
                    timeout=final_save_timeout(len(partial_dicts)),
                ) is True
                await write_harvest_backup(
                    run_id=run_id, run_pk=run_pk, status="failed", jobs=partial_dicts,
                    db_saved=saved,
                )
        if run_pk and partial is not None:
            if partial.llm_calls:
                await db_write(lambda db: HarvestRunService(db).bulk_insert_llm_calls(run_pk, partial.llm_calls))
            await _persist_reenrich_queue(run_pk, partial.reenrich_queue, log)

        partial_count = partial.total_jobs if partial is not None else 0
        try:
            _history_svc.append(
                RunHistoryService.make_entry(
                    run_id       = run_id,
                    sources      = enabled,
                    started_at   = datetime.now(timezone.utc),
                    completed_at = datetime.now(timezone.utc),
                    status       = "failed",
                    jobs_found   = partial_count,
                    error        = err_msg,
                )
            )
        except Exception as hist_exc:
            log.warning("history_save_failed", error=str(hist_exc))
        JobTracker.update(
            job_id,
            status       = "failed",
            progress     = 100,
            message      = "LLM unavailable — scraping stopped",
            error        = err_msg,
            combined     = partial_count,
            completed_at = datetime.now(timezone.utc).isoformat(),
            sources      = final_sources,
        )
        if run_pk:
            await db_write(lambda db: HarvestRunService(db).update_run(
                run_pk,
                status         = "failed",
                progress       = 100,
                message        = "LLM unavailable — scraping stopped",
                error          = err_msg,
                combined_count = partial_count,
                completed_at   = datetime.now(timezone.utc),
                source_status  = final_sources,
            ))
        state["terminal"] = True

        await send_harvest_report(
            EmailSender(get_settings()),
            config.notifications,
            run_id     = run_id,
            status     = "failed",
            total_jobs = partial_count,
            sources    = enabled,
            error      = err_msg,
        )
        return
    except Exception as exc:
        log.exception("harvest_background_error", error=str(exc))
        failed_sources = finalize_source_status(latest_sources["snap"], "failed", str(exc))
        try:
            _history_svc.append(
                RunHistoryService.make_entry(
                    run_id       = run_id,
                    sources      = enabled,
                    started_at   = datetime.now(timezone.utc),
                    completed_at = datetime.now(timezone.utc),
                    status       = "failed",
                    jobs_found   = 0,
                    error        = str(exc),
                )
            )
        except Exception as hist_exc:
            log.warning("history_save_failed", error=str(hist_exc))
        JobTracker.update(
            job_id,
            status       = "failed",
            progress     = 100,
            message      = f"Harvest failed: {exc}",
            error        = str(exc),
            completed_at = datetime.now(timezone.utc).isoformat(),
            sources      = failed_sources,
        )
        if run_pk:
            await db_write(lambda db: HarvestRunService(db).update_run(
                run_pk,
                status        = "failed",
                progress      = 100,
                message       = f"Harvest failed: {exc}",
                error         = str(exc),
                completed_at  = datetime.now(timezone.utc),
                source_status = failed_sources,
            ))
        state["terminal"] = True

        # ── Alert configured recipients that the run failed (best-effort) ────────
        await send_harvest_report(
            EmailSender(get_settings()),
            config.notifications,
            run_id     = run_id,
            status     = "failed",
            total_jobs = 0,
            sources    = enabled,
            error      = str(exc),
        )
        return

    state["result"] = result
    # Final per-source status (counts already aligned with jobs_by_source by
    # run_all). Falls back to the last live snapshot if the result carries none.
    result_sources = result.source_status or latest_sources["snap"]
    JobTracker.update(
        job_id,
        progress = 70,
        message  = "Saving results",
        linkedin = len(result.jobs_by_source.get("LinkedIn", [])),
        naukri   = len(result.jobs_by_source.get("Naukri",   [])),
        dice     = len(result.jobs_by_source.get("Dice",     [])),
        combined = result.total_jobs,
        sources  = result_sources,
    )
    if run_pk:
        await db_write(lambda db: HarvestRunService(db).update_run(
            run_pk,
            progress       = 70,
            message        = "Saving results",
            linkedin_count = len(result.jobs_by_source.get("LinkedIn", [])),
            naukri_count   = len(result.jobs_by_source.get("Naukri",   [])),
            dice_count     = len(result.jobs_by_source.get("Dice",     [])),
            combined_count = result.total_jobs,
            source_status  = result_sources,
        ))

    # ── Persist the final deduped/filtered/verified job list + LLM call log ──
    # The database is now the only store — per-source/combined JSON and Excel
    # result files are no longer written; reports are generated from these
    # rows on demand (GET /download/{json,excel}, the report email below).
    # Reconcile: replace_run_jobs atomically deletes the provisional rows written
    # incrementally during the scrape and inserts the final classified/deduped
    # set, so the end state is exactly result.all_jobs with no duplicates.
    persisted = False
    scraped_dicts = [j.to_dict() for j in result.all_jobs]
    run_state = "stopped" if run_guard.is_stop_requested() else "completed"
    # Local JSON backup of the final job list, written BEFORE the DB save (one
    # file, replaced by the next harvest) — so the jobs survive a failed save or
    # a process death mid-save. Rewritten below with the save's outcome.
    await write_harvest_backup(run_id=run_id, run_pk=run_pk, status=run_state, jobs=scraped_dicts)
    if run_pk:
        # Its own, job-count-scaled timeout — the default 30s DB-write cap rolled
        # large runs' final save back.
        persisted = await db_write(
            lambda db: HarvestRunService(db).replace_run_jobs(run_pk, scraped_dicts),
            timeout=final_save_timeout(len(scraped_dicts)),
        ) is True
        if not persisted:
            # The DB still holds the provisional incremental rows (or nothing) —
            # never report from those; fall back to the in-memory final list.
            log.error(
                "harvest_final_persist_failed", jobs=len(scraped_dicts),
                note="report built from the in-memory job list; jobs kept in the local backup",
            )
    await write_harvest_backup(
        run_id=run_id, run_pk=run_pk, status=run_state, jobs=scraped_dicts,
        db_saved=persisted,  # False (kept by the next run) when there's no DB run row
    )
    if run_pk:
        await db_write(lambda db: HarvestRunService(db).bulk_insert_llm_calls(run_pk, result.llm_calls))
        await _persist_reenrich_queue(run_pk, result.reenrich_queue, log)
    if result.company_llm_overrides:
        # Cache the LLM's hiring-entity verdicts (source "llm") so each company is
        # asked once per tenant — never overwrites an existing (manual) row.
        from app.services.company_classification_service import save_llm_overrides

        cached = await db_write(lambda db: save_llm_overrides(db, result.company_llm_overrides))
        log.info("harvest_company_llm_overrides_cached",
                 verdicts=len(result.company_llm_overrides), added=cached)
    state["saved"] = True

    # A cooperative user-stop lets run_all() return normally with the jobs
    # gathered so far (the scrape loops break and return early — see
    # linkedin_agent). Persist them exactly like a normal completion, but mark
    # the run "stopped", flag its report as owed (report_pending), and skip the
    # post-harvest phase + email — the next successful run merges these jobs
    # into its own report.
    stopped = run_guard.is_stop_requested()

    status_str = "stopped" if stopped else ("success" if result.total_jobs > 0 else "no_results")
    # LinkedIn stopped on an extraction-LLM outage but the other source(s)
    # completed: the run still succeeds (status above is unchanged); the outage
    # is recorded on the run's error field + final message, and per-source in
    # `sources.linkedin` (state=failed, reason="LLM unavailable").
    outage_note = (
        f"LinkedIn stopped — LLM unavailable: {result.llm_outage}" if result.llm_outage else ""
    )
    if outage_note:
        log.warning("harvest_linkedin_llm_outage_isolated", error=result.llm_outage, status=status_str)

    phase_timings: dict[str, float] = {
        "scrape_s": round((result.completed_at - result.started_at).total_seconds(), 1),
    }

    # ── This run's rows (report attachments, insights, outreach) ─────────────
    # Built from the DB so the recruiter-merged email/phone (scraped_job_view) is
    # what recipients see; the ORM rows also carry contact provenance (linked
    # recruiter) for the insights and are what outreach needs. Falls back to the
    # in-memory scraped list if the DB mirror failed.
    run_rows: list = []
    report_dicts: list[dict] = []
    if run_pk and persisted:
        try:
            run_rows = list(
                await db_read(lambda db: HarvestRunService(db).list_jobs_for_run(run_pk)) or []
            )
            if run_rows:
                report_dicts = merged_job_dicts(run_rows)
        except Exception as exc:
            log.exception("harvest_report_rows_failed", error=str(exc))
    if not report_dicts:
        report_dicts = [j.to_dict() for j in result.all_jobs]

    # ── Deferred reports owed by previously user-stopped runs ─────────────────
    # Their jobs ride along in THIS report's attachments (and get this run's
    # outreach pass) — but never in this run's counts. Only when notifications
    # are enabled — otherwise leave them pending rather than silently clearing a
    # report that never actually went out. Cleared after the email is sent.
    pending_runs: list = []
    pending_rows: list = []
    pending_dicts: list[dict] = []
    if not stopped and config.notifications.enabled:
        try:
            pending = await db_read(
                lambda db: HarvestRunService(db).list_pending_report_runs()
            ) or []
            for pend in pending:
                if pend.id == run_pk:
                    continue
                pend_rows = await db_read(
                    lambda db, pend_pk=pend.id: HarvestRunService(db).list_jobs_for_run(pend_pk)
                ) or []
                pending_runs.append(pend)
                pending_rows.extend(pend_rows)
                pending_dicts.extend(merged_job_dicts(pend_rows))
        except Exception as exc:
            # Leave those runs report_pending — the next run retries the merge.
            log.exception("harvest_pending_reports_merge_failed", error=str(exc))
            pending_runs, pending_rows, pending_dicts = [], [], []

    # ── Post-harvest phase: Resdex search + outreach, Apollo Resdex sweep ─────
    # The run stays "running" (scrape_completed_at marks the scrape end) until
    # this phase finishes, so the duration covers it and a restart mid-phase is
    # reconciled as success (fail_stale_running). A user stop skips it entirely.
    post_started_at = datetime.now(timezone.utc)
    if not stopped:
        post_msg = "Post-harvest: Resdex search & outreach…"
        JobTracker.update(job_id, progress=80, message=post_msg)
        if run_pk:
            await db_write(lambda db: HarvestRunService(db).update_run(
                run_pk,
                progress            = 80,
                message             = post_msg,
                scrape_completed_at = result.completed_at,
                combined_count      = result.total_jobs,
            ))

        # Automated end-of-harvest outreach (best-effort): an initial recruiter
        # email for every harvested job with a resolvable email, logged to
        # email_outreach. Gated by OUTREACH_AUTO_SEND_ON_HARVEST; idempotent via
        # initial_email_sent. Runs over this run's rows + any deferred runs' rows.
        from app.services.auto_outreach_service import run_auto_outreach_after_harvest

        t0 = time.monotonic()
        try:
            await run_auto_outreach_after_harvest(
                run_rows + pending_rows, run_id=run_id,
                company_sizes=config.filters.company_sizes,
                # Apollo phones only for THIS run's jobs, not the deferred runs'.
                phone_run_pk=run_pk,
            )
        except Exception as exc:
            log.exception("harvest_post_outreach_failed", error=str(exc))
        phase_timings["outreach_s"] = round(time.monotonic() - t0, 1)

        # Apollo-contact Resdex catch-up (best-effort): earlier jobs whose
        # Apollo-enriched contact arrived after their own harvest get the same
        # Resdex search + outreach now — still inside this run's single-flight
        # guard, so the recruiter browser profile is never shared. Off unless
        # RESDEX_ENABLED and RESDEX_INCLUDE_APOLLO_CONTACTS; honours a stop request.
        from app.services.outreach_sweep_service import run_apollo_resdex_sweep

        t0 = time.monotonic()
        try:
            await run_apollo_resdex_sweep(run_id=run_id, company_sizes=config.filters.company_sizes)
        except Exception as exc:
            log.exception("harvest_post_resdex_sweep_failed", error=str(exc))
        phase_timings["resdex_sweep_s"] = round(time.monotonic() - t0, 1)

        # Apollo phones requested by THIS run's outreach arrive asynchronously (webhook,
        # usually minutes later). Wait for them (bounded) and re-read the rows so the
        # report carries the delivered numbers — the snapshot above predates outreach.
        t0 = time.monotonic()
        waited = await _wait_for_outreach_phones(
            post_started_at, job_id=job_id, run_pk=run_pk, log=log,
        )
        if waited:
            phase_timings["phone_wait_s"] = round(time.monotonic() - t0, 1)
            run_rows, report_dicts, pending_dicts = await _reload_report_rows(
                run_pk, run_rows, report_dicts, pending_runs, pending_dicts, log=log,
            )

    # ── Final status: only now is the run complete ───────────────────────────
    finished = result.completed_at if stopped else datetime.now(timezone.utc)
    elapsed_seconds = (finished - result.started_at).total_seconds()
    history_entry = RunHistoryService.make_entry(
        run_id          = run_id,
        sources         = result.sources_executed,
        started_at      = result.started_at,
        completed_at    = finished,
        status          = status_str,
        jobs_found      = result.total_jobs,
        verified_jobs   = result.verified_jobs,
        direct_clients  = result.direct_clients,
        gcc             = result.gcc,
        staffing_firms  = result.staffing_firms,
        ambiguous       = result.ambiguous,
        error           = outage_note or None,
    )
    try:
        _history_svc.append(history_entry)
    except Exception as exc:
        log.warning("history_save_failed", error=str(exc))

    log.info(
        "harvest_completed",
        run_id         = run_id,
        total          = result.total_jobs,
        verified       = result.verified_jobs,
        direct_clients = result.direct_clients,
        gcc            = result.gcc,
        staffing_firms = result.staffing_firms,
        ambiguous      = result.ambiguous,
        sources        = result.sources_executed,
        runtime_min    = round(elapsed_seconds / 60, 1),
        phase_timings  = phase_timings,
        combined_path  = result.combined_path,
        token_usage    = result.token_usage.get("total", {}),
    )

    final_message = (
        f"Harvest stopped — {result.total_jobs} jobs saved"
        if stopped
        else f"Harvest complete — {result.total_jobs} jobs found"
    )
    if outage_note:
        final_message += " (LinkedIn stopped: LLM unavailable)"
    final_sources = finalize_source_status(result_sources, status_str, outage_note)
    JobTracker.update(
        job_id,
        status       = status_str,
        progress     = 100,
        message      = final_message,
        completed_at = finished.isoformat(),
        excel_path   = result.excel_path   or "",
        json_path    = result.combined_path or "",
        token_usage  = result.token_usage,
        error        = outage_note,
        sources      = final_sources,
    )
    if run_pk:
        await db_write(lambda db: HarvestRunService(db).update_run(
            run_pk,
            status              = status_str,
            progress            = 100,
            message             = final_message,
            error               = outage_note or None,
            source_status       = final_sources,
            completed_at        = finished,
            scrape_completed_at = result.completed_at,
            phase_timings       = phase_timings,
            excel_path          = result.excel_path or None,
            json_path           = result.combined_path or None,
            token_usage         = result.token_usage,
            verified_jobs       = result.verified_jobs,
            direct_clients      = result.direct_clients,
            gcc                 = result.gcc,
            staffing_firms      = result.staffing_firms,
            ambiguous           = result.ambiguous,
            sources             = result.sources_executed,
            # A stopped run with jobs owes a deferred report; a stopped run with
            # zero jobs has nothing to defer.
            report_pending      = stopped and result.total_jobs > 0,
        ))
    state["terminal"] = True

    # A user-stopped run defers its report: jobs are saved and flagged
    # report_pending above, and the email goes out with the next successful run.
    if stopped:
        log.info("harvest_stopped_report_deferred", run_id=run_id, total=result.total_jobs)
        return

    # ── Email the report to configured recipients (best-effort) ──────────────
    # Report-email-only insights (never surfaced in the UI) from THIS run's rows:
    # distinct postings (the same posting on two sources counts once), source
    # split, contactability and contact provenance. Deferred runs' jobs are only
    # in the attachments, noted as "+N jobs from earlier stopped run(s)".
    insights = compute_harvest_insights(run_rows) if run_rows else None
    # Apollo's own credit figures (cycle / today / this run) — None if unreachable.
    # A user-stopped run's report is merged into this one (pending_runs), so its
    # Apollo spend belongs here too: measure "this run" credits from the earliest
    # merged stopped run's start instead of this run's own start.
    credits_from = result.started_at
    for pend in pending_runs:
        p_start = apollo_credit_usage._utc(pend.started_at)
        if p_start and (credits_from is None or p_start < apollo_credit_usage._utc(credits_from)):
            credits_from = p_start
    if credits_from != result.started_at:
        apollo_usage = await apollo_credit_usage.report_usage(None, credits_from)
    else:
        apollo_usage = await apollo_credit_usage.report_usage(apollo_start, result.started_at)
    # "Today" = Apollo's consumed now minus the consumed stored on the previous
    # completed run (no midnight window). No previous reading → left as computed.
    if apollo_usage:
        prev = await db_read(lambda db: HarvestRunService(db).get_previous_apollo_usage(run_pk))
        if prev and prev.get("consumed") is not None:
            now_cycle = apollo_usage.get("cycle_start")
            now_cycle = now_cycle.isoformat() if isinstance(now_cycle, datetime) else now_cycle
            prev_cycle = prev.get("cycle_start")
            if prev_cycle and now_cycle and prev_cycle != now_cycle:
                apollo_usage["today"] = int(apollo_usage["consumed"])  # billing cycle reset
            else:
                apollo_usage["today"] = max(0, int(apollo_usage["consumed"]) - int(prev["consumed"]))
    # Persist the snapshot so the next run's report can show "previous run" usage.
    if run_pk and apollo_usage:
        serializable = {
            k: (v.isoformat() if isinstance(v, datetime) else v)
            for k, v in apollo_usage.items()
        }
        await db_write(lambda db: HarvestRunService(db).update_run(
            run_pk, apollo_usage=serializable,
        ))
    if insights is not None:
        if pending_dicts:
            insights["deferred_jobs"] = len(pending_dicts)
        # Credits this run's API enrichment calls consumed (the local
        # apollo_credit_ledger, purpose="enrichment") — not Apollo's account-wide
        # counter, which also counts UI exports, Recruiter Finder lookups and charges
        # outside the app. Distinct from insights["apollo_enriched"], the number of
        # postings whose contact is Apollo-sourced.
        run_credits = await _apollo_credits_since(credits_from, log)
        if run_credits is not None:
            insights["apollo_credits_run"] = run_credits

    await send_harvest_report(
        EmailSender(get_settings()),
        config.notifications,
        run_id      = run_id,
        status      = status_str,
        total_jobs  = insights["total"] if insights else result.total_jobs,
        sources     = result.sources_executed,
        job_dicts   = report_dicts + pending_dicts,
        insights    = insights,
        apollo_usage = apollo_usage,
        run_timing  = {
            "started":    result.started_at,
            "completed":  finished,
            "duration_s": elapsed_seconds,
            "phases":     phase_timings,
        },
    )
    for pend in pending_runs:
        await db_write(
            lambda db, pend_pk=pend.id: HarvestRunService(db).clear_report_pending(pend_pk)
        )
    if pending_runs:
        log.info("deferred_reports_merged", runs=len(pending_runs), jobs=len(pending_dicts))

    # ── Schedule phone outreach insights email (24h after completion) ──────
    try:
        import functools

        from app.services.phone_insights_service import send_phone_outreach_insights
        from app.core.tenant_context import get_current_tenant_id
        from app.main import app as _app
        from datetime import timedelta as td

        scheduler = getattr(_app.state, "scheduler", None)
        if scheduler and run_pk:
            insights_run_at = datetime.now(timezone.utc) + td(hours=24)
            insights_job_id = f"phone_insights_{run_pk}"
            sources_label = (
                " + ".join(result.sources_executed)
                if result.sources_executed
                else "Harvest"
            )
            _tenant = get_current_tenant_id()
            _run_pk = run_pk
            _run_id = run_id
            _src_label = sources_label

            # functools.partial, NOT a lambda: APScheduler's asyncio executor awaits
            # the job only when the callable itself is a coroutine function — a
            # lambda returning a coroutine was never awaited (the email never went).
            # Fast path only: the restart-safe interval sweep in app/main.py also
            # sends it, and phone_insights_sent_at makes the two send exactly once.
            scheduler.schedule_one_shot(
                job_id=insights_job_id,
                job_fn=functools.partial(
                    send_phone_outreach_insights,
                    run_id=_run_pk,
                    tenant_id=_tenant,
                    run_display_id=_run_id,
                    sources_label=_src_label,
                ),
                run_at=insights_run_at,
                name=f"Phone insights for {run_id}",
            )
            log.info("phone_insights_scheduled", run_id=run_id, run_at=str(insights_run_at))
    except Exception as exc:
        log.warning("phone_insights_schedule_failed", run_id=run_id, error=str(exc))


_PHONE_WAIT_POLL_S = 15


async def _wait_for_outreach_phones(
    since: datetime, *, job_id: str, run_pk: str | None, log: Any,
) -> bool:
    """Block until every Apollo phone request this run's outreach created (pending
    rows, source="outreach", requested since the post-harvest phase began) is settled,
    or ``HARVEST_REPORT_PHONE_WAIT_S`` (default 300 s) passes. Returns True when there
    was anything to wait for (→ the caller re-reads the rows). Honours a stop request.
    Never raises."""
    from app.services.apollo_phone_service import count_pending_since

    limit = max(0, int(get_settings().harvest_report_phone_wait_s or 0))
    if limit == 0:
        return False
    try:
        pending = await count_pending_since(since, source="outreach")
        if not pending:
            return False
        log.info("harvest_report_phone_wait_start", pending=pending, limit_s=limit)
        deadline = time.monotonic() + limit

        async def _status(n: int) -> None:
            # Message changes every poll (count / time left) so the UI stall watchdog,
            # which keys on the message, doesn't flag this wait as "no progress".
            left = max(0, int(deadline - time.monotonic()))
            msg = (f"Waiting for Apollo phone numbers before the report email — "
                   f"{n} pending, {left // 60}m {left % 60:02d}s left…")
            JobTracker.update(job_id, progress=90, message=msg)
            if run_pk:
                await db_write(lambda db: HarvestRunService(db).update_run(
                    run_pk, progress=90, message=msg,
                ))

        await _status(pending)
        while pending and time.monotonic() < deadline and not run_guard.is_stop_requested():
            await asyncio.sleep(min(_PHONE_WAIT_POLL_S, max(1.0, deadline - time.monotonic())))
            now_pending = await count_pending_since(since, source="outreach")
            pending = pending if now_pending is None else now_pending
            if pending:
                await _status(pending)
        log.info("harvest_report_phone_wait_done", still_pending=pending)
        return True
    except Exception as exc:
        log.warning("harvest_report_phone_wait_failed", error=str(exc))
        return False


async def _reload_report_rows(
    run_pk: str | None,
    run_rows: list,
    report_dicts: list[dict],
    pending_runs: list,
    pending_dicts: list[dict],
    *,
    log: Any,
) -> tuple[list, list[dict], list[dict]]:
    """Re-read this run's (and merged stopped runs') rows after the phone wait, so the
    report picks up delivered numbers. Keeps the earlier snapshot on any failure."""
    if not run_pk:
        return run_rows, report_dicts, pending_dicts
    try:
        fresh = list(
            await db_read(lambda db: HarvestRunService(db).list_jobs_for_run(run_pk)) or []
        )
        if fresh:
            run_rows, report_dicts = fresh, merged_job_dicts(fresh)
        if pending_runs:
            fresh_pending: list[dict] = []
            for pend in pending_runs:
                rows = await db_read(
                    lambda db, pend_pk=pend.id: HarvestRunService(db).list_jobs_for_run(pend_pk)
                ) or []
                fresh_pending.extend(merged_job_dicts(rows))
            if fresh_pending:
                pending_dicts = fresh_pending
    except Exception as exc:
        log.warning("harvest_report_reload_failed", error=str(exc))
    return run_rows, report_dicts, pending_dicts


async def _apollo_credits_since(started_at: datetime, log: Any) -> int | None:
    """Apollo credits the app's API enrichment calls consumed since ``started_at``
    (None if unknown)."""
    try:
        from app.services import apollo_budget

        return await apollo_budget.credits_between(started_at, purpose="enrichment")
    except Exception as exc:
        log.warning("harvest_apollo_credits_lookup_failed", error=str(exc))
        return None


# ══════════════════════════════════════════════════════════════════════════════
# POST /run-harvest-agent
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/run-harvest-agent", status_code=status.HTTP_202_ACCEPTED)
async def run_harvest_agent(body: HarvestAgentRequest = HarvestAgentRequest()) -> Any:
    """
    Trigger a full harvest run from the current harvest_config.json settings.

    Returns immediately (HTTP 202) with a `job_id`.
    Poll **GET /harvest-status/{job_id}** for live progress and final results.

    All search filters (keyword, location, job_type, work_mode, domain,
    hiring_entity, GCC mode, salary, verification) are read from the saved
    config — this endpoint accepts **no** filter parameters.

    Execution order: Naukri (1) → LinkedIn (2) → Dice (3)
    """
    config  = _config_svc.load()
    run_id  = _make_run_id()
    now_iso = datetime.now(timezone.utc).isoformat()

    logger.info(
        "config_loaded",
        keyword              = config.filters.keyword,
        location             = config.filters.location,
        job_type             = config.filters.job_type,
        work_mode            = config.filters.work_mode,
        search_window_hours  = config.filters.search_window_hours,
        max_jobs             = config.filters.max_jobs,
        domain               = config.filters.domain,
        hiring_entity        = config.filters.hiring_entity,
    )

    enabled = [
        src for src in ["naukri", "linkedin", "dice"]
        if getattr(config.sources, src, False)
    ]
    if not enabled:
        return _err(
            "No sources enabled",
            "Enable at least one source (linkedin, naukri, or dice) in harvest_config.json",
        )

    # ── Global daily cap: reject before claiming the single-flight slot ───────
    budget = await run_guard.daily_budget_conflict()
    if budget is not None:
        raise DailyJobLimitExceededError(budget["used"], budget["limit"])

    # ── Single-flight: reject if a harvest is already running ─────────────────
    # DB backstop first (catches a run left 'running' by a previous process),
    # then an atomic in-process claim. try_begin() has no await between its
    # check and set, so two near-simultaneous starts (a double-click, two tabs,
    # two users) can't both pass it — the first wins, the rest get 409. The old
    # check_conflict()+begin() pair awaited the DB read between check and set,
    # leaving that race open (both could start and drive the same Chrome
    # profile at once — exactly what this guard exists to prevent).
    # The 409's details hide another tenant's run (run_guard.conflict_details).
    db_conflict = await run_guard.db_conflict()
    if db_conflict is not None:
        raise JobAlreadyRunningError("", details=run_guard.conflict_details(db_conflict))

    job_id = uuid4().hex
    conflict = run_guard.try_begin(job_id, run_id, None)
    if conflict is not None:
        raise JobAlreadyRunningError("", details=run_guard.conflict_details(conflict))

    # The slot is now claimed. Anything that fails before the background task is
    # scheduled must release it, or the lock would stick until the next restart.
    try:
        JobTracker.create(job_id, run_id)

        run_pk = await db_write(lambda db: HarvestRunService(db).create_run(
            run_id           = run_id,
            job_id           = job_id,
            source           = None,
            sources          = enabled,
            filters_snapshot = _filters_snapshot(config),
            started_at       = datetime.now(timezone.utc),
        ))

        logger.info(
            "harvest_agent_queued",
            job_id    = job_id,
            run_id    = run_id,
            sources   = enabled,
            keyword   = config.filters.keyword,
            config_id = body.config_id,
        )

        task = asyncio.create_task(
            _run_harvest_background(job_id, run_id, config, now_iso, enabled, run_pk),
            name = f"harvest-{job_id}",
        )
        _harvest_tasks.add(task)
        task.add_done_callback(_on_harvest_task_done)
    except Exception:
        # Background task never started → its finally: run_guard.end() will
        # never fire, so release the slot here. end() is idempotent.
        run_guard.end()
        raise

    return JSONResponse(
        status_code = status.HTTP_202_ACCEPTED,
        content = {
            "job_id":  job_id,
            "run_id":  run_id,
            "status":  "running",
            "message": "Harvest started in background — poll GET /harvest-status/{job_id}",
        },
    )


# ══════════════════════════════════════════════════════════════════════════════
# POST /run-harvest-agent/stop
# ══════════════════════════════════════════════════════════════════════════════

@router.post("/run-harvest-agent/stop", status_code=status.HTTP_200_OK)
async def stop_harvest_agent() -> Any:
    """Request a cooperative stop of the in-flight harvest.

    Sets a stop flag the running scrape polls at its loop checkpoints; the run
    then returns the jobs gathered so far, which are persisted to the DB and the
    run is marked 'stopped'. No report email is sent now — those jobs are merged
    into the next successful run's report. This never hard-kills the browser, so
    the persistent Chrome profile closes cleanly (no lock corruption).

    Safe to call when nothing is running (returns status 'idle'). Only the
    run's own tenant, or the all-access internal tenant, may stop it; another
    tenant gets 403 (the run itself stays global: the browser profile is shared).
    """
    active = run_guard.active_run()
    if active is None:
        return {"status": "idle", "message": "No harvest is currently running."}
    if not run_guard.visible_to_tenant(active, get_current_tenant_id()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The running harvest belongs to another workspace and can't be stopped here.",
        )

    run_guard.request_stop()
    job_id = active.get("job_id")
    if job_id:
        JobTracker.update(job_id, message="Stop requested — finishing current step and saving jobs…")
    logger.info("harvest_stop_requested", requested_by_tenant=get_current_tenant_id(), **active)
    return {
        "status":  "stopping",
        "job_id":  job_id,
        "run_id":  active.get("run_id"),
        "message": "Stop requested — the run will halt shortly and save its jobs.",
    }


# ══════════════════════════════════════════════════════════════════════════════
# GET /active-run
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/active-run", status_code=status.HTTP_200_OK)
async def get_active_run() -> Any:
    """Whether a harvest is currently running (any source). The frontend calls
    this on load and after a run ends to freeze/unfreeze its Run controls, so a
    second browser tab reflects a run started elsewhere. Cheap: no polling loop
    needed, single indexed lookup.

    `active` stays global for every tenant (all runs share one Chrome profile, so
    a second start must be blocked), but another tenant's run is reported as a
    generic busy state: job_id/run_id/source are null unless the caller's tenant
    owns the run or is the all-access internal tenant."""
    conflict = await run_guard.check_conflict()
    if conflict is not None and not run_guard.visible_to_tenant(conflict, get_current_tenant_id()):
        conflict = {}  # busy, details hidden
    return {
        "active": conflict is not None,
        "job_id": (conflict or {}).get("job_id"),
        "run_id": (conflict or {}).get("run_id"),
        "source": (conflict or {}).get("source"),
    }


# ══════════════════════════════════════════════════════════════════════════════
# GET /harvest-status/{job_id}
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/harvest-status/{job_id}", status_code=status.HTTP_200_OK)
async def get_harvest_status(job_id: str) -> Any:
    """
    Poll the status of a background harvest job.

    Returns progress (0–100), per-source counts, and output file paths
    once the harvest completes.

    Possible `status` values:
    - `running`    — harvest is in progress
    - `success`    — harvest completed with results
    - `no_results` — harvest completed but found no matching jobs
    - `failed`     — harvest error (check `error` field)
    - `stopped`    — harvest was stopped by the user (partial jobs saved; report deferred)

    `sources` carries live per-source status for each ENABLED source, e.g.
    `{"naukri": {"state": "running", "count": 40, "message": "...", "reason": "",
    "error": "", "updated_at": "..."}}` — state is pending | running | done |
    failed | skipped. A LinkedIn LLM outage while other sources complete shows as
    `sources.linkedin.state == "failed"` (reason "LLM unavailable") on a
    `success`/`no_results` run whose `error` notes the outage.
    """
    mode = data_source_mode()
    run, source = await resolve_read(
        mode,
        lambda: db_read(lambda db: HarvestRunService(db).get_by_job_id(job_id)),
        lambda: JobTracker.get(job_id),
    )
    # Global daily cap (MAX_JOBS_PER_DAY, 0 = unlimited) so the frontend progress
    # cards can show Max / Saved / Remaining without duplicating the env value.
    max_per_day = get_settings().max_jobs_per_day
    # Live DB count of rows persisted today (across all of today's runs) — backs
    # the "Jobs Saved" card so it reflects real scraped_jobs rows, climbing as
    # each batch inserts. Best-effort: db_read returns None if the DB is
    # unavailable → fall back to the run's own combined_count below.
    saved_today = await db_read(lambda db: HarvestRunService(db).jobs_saved_today())

    if source == "database":
        if run is None:
            return JSONResponse(
                status_code = 404,
                content     = {"detail": f"No harvest job found with id '{job_id}'"},
            )
        payload = _run_to_job_status_dict(run)
        payload["max_jobs_per_day"] = max_per_day
        payload["jobs_saved_today"] = saved_today if saved_today is not None else payload.get("combined", 0)
        return payload

    # source == "json": run is whatever JobTracker.get() returned (predates
    # the DB mirror, or DATA_SOURCE=json / DB temporarily unavailable in "auto").
    if run is None:
        return JSONResponse(
            status_code = 404,
            content     = {"detail": f"No harvest job found with id '{job_id}'"},
        )
    payload = run.to_dict()
    payload["sources"] = _public_sources(payload.get("sources"), payload.get("status", ""), payload.get("error", ""))
    payload["max_jobs_per_day"] = max_per_day
    payload["jobs_saved_today"] = saved_today if saved_today is not None else payload.get("combined", 0)
    return payload


# ══════════════════════════════════════════════════════════════════════════════
# GET /run-history
# ══════════════════════════════════════════════════════════════════════════════

@router.get("/run-history", status_code=status.HTTP_200_OK)
async def get_run_history() -> Any:
    """Return all harvest run history entries, newest first."""
    mode = data_source_mode()
    runs, source = await resolve_read(
        mode,
        # Includes multi-source job-harvest runs AND LinkedIn Home Feed lead runs,
        # each tagged by run_type so the UI can render the two kinds distinctly.
        lambda: db_read(lambda db: HarvestRunService(db).list_run_history()),
        lambda: _history_svc.list_all(),
    )
    if source == "database":
        entries = [_run_to_history_entry(r) for r in runs] if runs else []
        # `runs` is capped at 50 by list_run_history; report the real count
        # and aggregate stats separately so the stat cards aren't stuck at
        # the list's cap.
        total = await db_read(lambda db: HarvestRunService(db).count_run_history())
        agg = await db_read(lambda db: HarvestRunService(db).aggregate_run_history_stats())
        agg = agg or {}
        return {
            "total_runs": total if total is not None else len(entries),
            "total_jobs": agg.get("total_jobs", 0),
            "total_direct_clients": agg.get("total_direct_clients", 0),
            "runs": entries,
        }

    runs_list = runs or []
    return {
        "total_runs": len(runs_list),
        "total_jobs": sum(r.get("jobs_found", 0) or 0 for r in runs_list),
        "total_direct_clients": sum(r.get("direct_clients", 0) or 0 for r in runs_list),
        "runs": runs_list,
    }


# Declared BEFORE /run-history/{run_id} so "contact-match" isn't captured as a run_id.
@router.get("/run-history/contact-match", status_code=status.HTTP_200_OK)
async def get_run_history_contact_match(
    contact: str = Query(
        "",
        description="Contact availability — comma-separated tokens, OR-combined, same as GET /jobs' "
                    "`contact`: email | email_poster | email_company | mobile | linkedin | no_email | "
                    "no_mobile | no_linkedin | none | resdex",
    ),
) -> Any:
    """Display run_ids of runs with ≥1 job matching ANY selected contact token —
    backs the Run History page's Contact filter. Unknown tokens are dropped
    (like GET /jobs); the echoed `contact` lists the tokens actually applied.
    DB-only: the JSON file store has no per-run job index (or Resdex data), so
    the JSON path — and a DB read error — yield an empty list."""
    tokens = [
        t for t in dict.fromkeys(tok.strip() for tok in contact.split(","))
        if t in CONTACT_FILTER_TOKENS
    ]
    run_ids: list[str] = []
    if tokens and data_source_mode() != "json":
        run_ids = await db_read(
            lambda db: HarvestRunService(db).list_run_ids_matching_contact(tokens)
        ) or []
    return {"contact": tokens, "run_ids": run_ids}


@router.get("/run-history/{run_id}", status_code=status.HTTP_200_OK)
async def get_run_history_entry(
    run_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> Any:
    """Return a single run history entry by run_id.

    GET /run-history lists orchestrator runs (source IS NULL) AND LinkedIn Home
    Feed lead runs (source "LinkedIn Feed", run_id suffix "_feed"), so the detail
    lookup must resolve both — otherwise opening a feed run 404s."""
    mode = data_source_mode()

    async def _lookup(db: Any) -> Any:
        svc = HarvestRunService(db)
        run = await svc.get_by_run_id(run_id, source=None)
        if run is None:
            run = await svc.get_by_run_id(run_id, source="LinkedIn Feed")
        return run

    run, source = await resolve_read(
        mode,
        lambda: db_read(_lookup),
        lambda: _history_svc.get(run_id),
    )
    if source == "database":
        if run is None:
            return JSONResponse(
                status_code=404,
                content={"detail": f"No result found for run_id '{run_id}'"},
            )
        return await mask_blocked_phones(_run_to_history_entry(run), current_user)

    entry = run
    if entry is None:
        return JSONResponse(
            status_code=404,
            content={"detail": f"No result found for run_id '{run_id}'"},
        )
    return await mask_blocked_phones(entry, current_user)
