"""
Manual re-enrichment + Apollo recruiter sweep — maintenance / backlog tool.
============================================================================

Why this exists
───────────────
Jobs that degraded to selector-only during a harvest (every LLM provider was
down) are queued in `reenrichment_tasks`. They're normally retried only at the
START of a background harvest — but that background task is scheduled *after* the
daily-cap gate, so once today's total hits MAX_JOBS_PER_DAY the harvest POST is
rejected (HTTP 429) and the backlog is never drained. This script runs the same
work directly, so it is UNAFFECTED by the daily cap (it never touches run_guard).

What it does (three phases, in order)
───────────────────────────────────
    Phase 1 — run_reenrichment_sweep(): replay each pending task's stored payload
              through the LLM (primary + configured fallback, via
              LLMService.extract_json), backfill the scraped_jobs row, and upsert
              recruiter identity. Drains the WHOLE backlog by default and retries
              aged tasks instead of expiring them (override with --max-age-days).
    Phase 2 — run_apollo_recruiter_sweep(): OFF unless --with-apollo. Recruiters
              that have a LinkedIn URL, no email, and have NEVER been sent to
              Apollo are looked up (by LinkedIn URL), at most --apollo-limit
              (default 100). A profile Apollo already tried is never re-sent.
    Phase 3 — run_outreach_sweep(): send the initial recruiter outreach for every
              job that now has a resolvable email but hasn't been contacted, reusing
              the end-of-harvest auto-outreach flow (same dedup/suppression/
              idempotency guards). GATED by OUTREACH_AUTO_SEND_ON_HARVEST — a no-op
              when that's off — and never re-contacts an already-emailed recruiter.
              It does NOT request phones itself (that's phase 4).
    Phase 4 — run_outreach_phone_sweep(): OFF unless --with-phones. The harvest's
              after-outreach Apollo phone step, applied to past sends: every contact
              that got a SENT initial outreach email (company/HR sends excluded, as in
              the harvest) and has never had an Apollo phone request, newest first, at
              most --phone-limit (default 100). Same gates as the harvest
              (APOLLO_REVEAL_PHONE + APOLLO_WEBHOOK_URL, LinkedIn URL, no phone yet,
              enrichment budget incl. outstanding phones). Phones cost ~8 credits each,
              charged when Apollo delivers them to the phone webhook.

Usage
─────
    # Default: re-extract + outreach, NO Apollo credits spent:
    python scripts/reenrich_and_apollo.py

    # Only re-extract jobs (no Apollo credits, no emails sent):
    python scripts/reenrich_and_apollo.py --skip-outreach

    # Opt in to Apollo for never-tried recruiters only (max 100 by default):
    python scripts/reenrich_and_apollo.py --skip-reenrich --skip-outreach --with-apollo
    python scripts/reenrich_and_apollo.py --with-apollo --apollo-limit 25

    # Recover the latest run's jobs first (e.g. the newest 83), no Apollo/emails:
    python scripts/reenrich_and_apollo.py --newest-first --reenrich-limit 83 --skip-outreach

    # Only request Apollo phones for already-emailed contacts (SPENDS CREDITS):
    python scripts/reenrich_and_apollo.py --skip-reenrich --skip-outreach --with-phones --phone-limit 25

    # Cap work / sends, and see per-task debug logs:
    python scripts/reenrich_and_apollo.py --reenrich-limit 100 --outreach-limit 50 --verbose

Runs against whatever DATABASE_URL / .env resolves to (the same DB the app uses) —
inside the container: `docker exec -it <api> python scripts/reenrich_and_apollo.py`.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Allow `python scripts/reenrich_and_apollo.py` from the project root (scripts/ is
# added to sys.path[0], not the project root, so `app` wouldn't otherwise import).
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.logging_config import configure_logging
from app.models.recruiter import RecruiterORM  # noqa: F401  — register the mapper so ScrapedJobORM.recruiter resolves
from app.services.outreach_phone_service import run_outreach_phone_sweep
from app.services.outreach_sweep_service import run_outreach_sweep
from app.services.recruiter_apollo_sweep import run_apollo_recruiter_sweep
from app.services.reenrichment_service import run_reenrichment_sweep

# "drain everything" defaults — large enough to cover any realistic backlog while
# still being an explicit, overridable number rather than an unbounded query.
_ALL = 1_000_000


async def _run(args: argparse.Namespace) -> None:
    if not args.skip_reenrich:
        print("== Phase 1: re-enrichment sweep (LLM re-extraction) ==")
        sweep = await run_reenrichment_sweep(
            limit=args.reenrich_limit, max_age_days=args.max_age_days,
            newest_first=args.newest_first,
        )
        print(
            f"  pending={sweep['pending']}  done={sweep['done']}  "
            f"expired={sweep['expired']}  still_pending={sweep['still_pending']}"
        )
        if sweep["still_pending"] and not sweep["done"]:
            print("  note: tasks left pending -- the LLM may still be unavailable. Re-run later.")
    else:
        print("== Phase 1: skipped (--skip-reenrich) ==")

    if args.with_apollo and not args.skip_apollo:
        print(f"== Phase 2: Apollo recruiter enrichment (never-tried only, limit {args.apollo_limit}) ==")
        apollo = await run_apollo_recruiter_sweep(limit=args.apollo_limit)
        print(
            f"  candidates={apollo['candidates']}  attempted={apollo['attempted']}  "
            f"emails_found={apollo['emails_found']}  skipped={apollo['skipped']}"
        )
        if apollo["candidates"] and not apollo["attempted"]:
            print("  note: nothing attempted -- check APOLLO_API_KEY, or all candidates are in cooldown.")
    else:
        print("== Phase 2: skipped (Apollo off — pass --with-apollo to spend credits) ==")

    if not args.skip_outreach:
        print("== Phase 3: auto-outreach (email not-yet-contacted enriched recruiters) ==")
        outreach = await run_outreach_sweep(limit=args.outreach_limit)
        if not outreach.get("enabled"):
            print("  note: OUTREACH_AUTO_SEND_ON_HARVEST is off -- no emails sent. Enable it to send.")
        else:
            print(
                f"  candidates={outreach.get('candidates', 0)}  eligible={outreach.get('eligible', 0)}  "
                f"sent={outreach.get('sent', 0)}  failed={outreach.get('failed', 0)}"
            )
            print(
                f"  skipped: already={outreach.get('skipped_already', 0)}  "
                f"suppressed={outreach.get('skipped_suppressed', 0)}  "
                f"unsubscribed={outreach.get('skipped_unsubscribed', 0)}  "
                f"no_email={outreach.get('skipped_no_email', 0)}  error={outreach.get('skipped_error', 0)}"
            )
    else:
        print("== Phase 3: skipped (--skip-outreach) ==")

    if args.with_phones:
        print(f"== Phase 4: Apollo phones for emailed contacts (never-requested only, limit {args.phone_limit}) ==")
        phones = await run_outreach_phone_sweep(limit=args.phone_limit)
        if phones["disabled"]:
            print("  note: phone reveal is off -- set APOLLO_REVEAL_PHONE=true and APOLLO_WEBHOOK_URL.")
        else:
            print(
                f"  candidates={phones['candidates']}  requested={phones['requested']}  "
                f"budget_stop={phones['budget']}  error={phones['error']}"
            )
            print(
                f"  skipped: no_linkedin={phones['no_linkedin']}  "
                f"already_has_phone={phones['already_has_phone']}  other={phones['other']}"
            )
            if phones["requested"]:
                print("  note: phones arrive asynchronously via the Apollo phone webhook.")
    else:
        print("== Phase 4: skipped (phones off — pass --with-phones to spend credits) ==")

    print("Done.")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Drain the re-enrichment backlog via the LLM, then Apollo-enrich the resulting recruiters."
    )
    parser.add_argument(
        "--reenrich-limit", type=int, default=_ALL,
        help="Max pending re-enrichment tasks to process (default: all).",
    )
    parser.add_argument(
        "--apollo-limit", type=int, default=100,
        help="Max recruiters to send to Apollo when --with-apollo is given (default: 100). "
             "Only never-tried recruiters are eligible.",
    )
    parser.add_argument(
        "--outreach-limit", type=int, default=_ALL,
        help="Max job rows to consider for outreach before per-recruiter dedup "
             "(default: all emailable, not-yet-contacted recruiters).",
    )
    parser.add_argument(
        "--max-age-days", type=int, default=_ALL,
        help="Retry tasks up to this age in days; older ones are marked expired "
             "(default: effectively unlimited, so nothing is expired).",
    )
    parser.add_argument(
        "--newest-first", action="store_true",
        help="Re-enrich the most recently queued tasks first (default: oldest first).",
    )
    parser.add_argument("--skip-reenrich", action="store_true", help="Skip phase 1 (LLM re-extraction).")
    parser.add_argument(
        "--with-apollo", action="store_true",
        help="Run phase 2 (Apollo enrichment — SPENDS CREDITS). Off by default.",
    )
    parser.add_argument(
        "--skip-apollo", action="store_true",
        help="No-op, kept for old command lines (phase 2 is already off unless --with-apollo).",
    )
    parser.add_argument(
        "--skip-outreach", action="store_true",
        help="Skip phase 3 (auto-outreach emails to enriched recruiters).",
    )
    parser.add_argument(
        "--with-phones", action="store_true",
        help="Run phase 4 (Apollo phone requests for already-emailed contacts — SPENDS "
             "CREDITS, ~8 per phone). Off by default.",
    )
    parser.add_argument(
        "--phone-limit", type=int, default=100,
        help="Max contacts to request phones for with --with-phones (default: 100).",
    )
    parser.add_argument("--verbose", action="store_true", help="Show per-task DEBUG logs.")
    args = parser.parse_args()

    configure_logging("DEBUG" if args.verbose else "INFO")
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
