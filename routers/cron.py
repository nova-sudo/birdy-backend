"""
routers/cron.py
---------------
Vercel-cron-driven refresh endpoints.

Each endpoint is invoked by Vercel on a schedule defined in vercel.json,
authenticated via the `Authorization: Bearer ${CRON_SECRET}` header that
Vercel automatically injects on cron invocations.

The endpoints are deliberately thin — they orchestrate work that lives
in services/ and jobs/. Each call has a hard ~300s budget from Vercel's
serverless function timeout, so anything that exceeds that must be split
into resumable ticks (see meta_refresh_manager.execute_refresh's
max_seconds parameter).

Endpoints (Vercel crons invoke with GET):
    GET /api/cron/meta-tick         — every 1 min  (ongoing presets, nightly after 01:00 local)
    GET /api/cron/ghl-tick          — every 1 min  (GHL data, nightly after 01:00 local;
                                                    each daily run is a FULL
                                                    LOAD)
    GET /api/cron/hp-tick           — every 1 min  (HotProspector data, nightly after 01:00 local)
    GET /api/cron/meta-static-tick  — 1st of month (Last Month/Quarter/Year)
    GET /api/cron/ghl-tokens        — every 30 min (token rotation)
    GET /api/cron/alerts            — hourly       (alert evaluation)
    GET /api/cron/ensure-indexes    — daily 02:20  (create newly declared
                                                    indexes; kept out of app
                                                    startup so cold starts
                                                    don't wait on them)
    GET /api/cron/prune-call-payloads — daily 03:40 (strip call_logs raw bodies
                                                     past the retention window)
    GET /api/cron/attribution-tick  — every 5 min  (join identified visitors to
                                                    GHL contacts)
"""

import asyncio
import hmac
import logging
import os
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Header, HTTPException

from core.constants import META_ONGOING_PRESETS, META_STATIC_PRESETS
from core.database import DB_NAME
from dependencies import get_mongo_client
from services.attribution_service import run_match_tick
from services.client_refresh import GHL_CLAIM_HELD_MINUTES
from services.daily_refresh_slot import daily_due_clauses
from services.ghl_lead_push import push_pending_for_group

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/cron", tags=["cron"])


# ---------------------------------------------------------------------------
# Tuning knobs
# ---------------------------------------------------------------------------

# How many groups to claim per tick (parallel within one Vercel invocation).
# Bounded by 300s function timeout / worst-case single-group runtime.
META_GROUPS_PER_TICK = 5
# Two, not five. Five full-location syncs at once was most of a CPU alert on
# the dev cluster; now that the hourly run is incremental the tick is short
# enough that two per minute still clears every group well inside an hour.
GHL_GROUPS_PER_TICK = 2

# Wall-clock budget passed to execute_refresh per claimed Meta job.
# Leaves headroom for the function's own startup/shutdown overhead.
META_BUDGET_PER_JOB_SECONDS = 250

# Cadence. The daily Meta (ongoing presets), GHL and HotProspector refreshes
# fall due once a night just after midnight in the account's timezone, so the
# morning starts with yesterday complete (services/daily_refresh_slot.py).
# Only the static Meta presets still run on a rolling cutoff.
# Static presets (Last Month / Quarter / Year) change only when a month turns over, so a group is due once
# its last static refresh predates the latest boundary. A rolling 28 days missed the turn: groups refreshed
# on 21 Nov were 10 days old on 1 Dec and kept October as "Last Month" until 19 Dec.
# The boundary is noon UTC on the 1st, when the new month has begun in every ad account's timezone (UTC-12
# to UTC+14); a refresh before that would have Meta resolve last_month as the month before for accounts
# behind UTC.
STATIC_BOUNDARY_HOUR_UTC = 12


def static_month_boundary(now: datetime | None = None) -> datetime:
    """The latest 1st-of-month at STATIC_BOUNDARY_HOUR_UTC that is not after `now` (naive UTC)."""
    now = now or datetime.utcnow()
    b = now.replace(day=1, hour=STATIC_BOUNDARY_HOUR_UTC, minute=0, second=0, microsecond=0)
    if b > now:
        prev = b - timedelta(days=1)
        b = prev.replace(day=1)
    return b


def static_cutoff_hours(now: datetime | None = None) -> float:
    """schedule_stale_groups' cutoff for the static tier: due when last refreshed before the boundary."""
    now = now or datetime.utcnow()
    return (now - static_month_boundary(now)).total_seconds() / 3600
# How often a group gets a FULL LOAD instead of the hourly incremental pass.
# The incremental pass asks GHL only for contacts updated since the last run,
# which catches new and edited contacts but not deleted ones — only a full
# walk can notice that GHL stopped returning a contact and prune it.
# 20, not 24: the nightly runs land a few minutes apart, and at 24 a run that
# came 23h57m after the last one would have been only incremental.
GHL_FULL_RELOAD_HOURS = 20
# The incremental window starts this long before the previous run's stamp,
# so a contact edited while that run was in flight, or a clock a little
# behind GHL's, is picked up on the next pass rather than lost until the
# daily full load. Re-seeing a contact is an idempotent upsert.
GHL_INCREMENTAL_OVERLAP_MINUTES = 15

# Stale-claim recovery — a group stuck in "running" for longer than this is
# considered crashed and may be retried.
GHL_STALE_CLAIM_MINUTES = GHL_CLAIM_HELD_MINUTES  # defined once, in services/client_refresh.py

# A group whose sync failed waits this long before the tick claims it again.
# A failure leaves last_ghl_refresh untouched, so without a wait the failing
# group stays the oldest due one and is claimed first on every tick. In Oct
# 2026 two locations GHL had deactivated ("Location is not active") took both
# GHL_GROUPS_PER_TICK slots every minute for a week, and the other 51 groups
# never refreshed.
GHL_FAILURE_BACKOFF_HOURS = 6

# HotProspector refresh — Sales-Hub call-center data. The FIRST sync per group is a
# full history backfill; every refresh after that is the cheap incremental mode (only
# re-pulls the last few days of calls), so a sub-daily cadence is fine. Default 12h,
# env-tunable so the cadence can change without a redeploy. Fewer per tick than GHL
# because the windowed call fetch is heavier.
HP_GROUPS_PER_TICK = int(os.getenv("HP_GROUPS_PER_TICK", "3"))
HP_STALE_CLAIM_MINUTES = 10

# A group whose HP sync failed waits this long before the tick claims it again
# (same idea as GHL_FAILURE_BACKOFF_HOURS).
HP_FAILURE_BACKOFF_HOURS = 6

# HotProspector member-dashboard sync (account-level). The current-year backfill is
# resumable across ticks — a year of per-day getMemberDashboardData calls won't fit one.
HP_MEMBERS_PER_TICK = 3


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def _verify_cron_auth(authorization: str | None):
    """
    Vercel injects `Authorization: Bearer ${CRON_SECRET}` on cron invocations
    when the CRON_SECRET env var is set in the project.
    """
    expected_secret = os.getenv("CRON_SECRET")
    if not expected_secret:
        # If unset, fail closed — production deploys MUST configure this.
        logger.error("CRON_SECRET env var is not set — refusing cron invocation")
        raise HTTPException(status_code=503, detail="CRON_SECRET not configured")
    # Constant-time: a plain != stops at the first differing character, so response
    # timing could reveal how much of a guessed secret was right. Bytes, because
    # compare_digest refuses non-ASCII str and a header can carry anything.
    expected = f"Bearer {expected_secret}".encode("utf-8")
    sent = (authorization or "").encode("utf-8", "surrogateescape")
    if not hmac.compare_digest(sent, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


# ---------------------------------------------------------------------------
# Meta refresh — ongoing presets nightly, after midnight local
# ---------------------------------------------------------------------------

@router.get("/meta-tick")
async def meta_tick(authorization: str | None = Header(default=None)):
    """
    Drives the resumable Meta refresh state machine. Runs every minute.

    Each tick does two things:
      1. Schedule: enqueue refresh jobs for groups whose Meta cache is
         not refreshed since last night's slot and don't already have an
         open job.
      2. Work: atomically claim up to N jobs (pending, partial, or
         crash-recovered) and advance them in parallel within a per-job
         wall-clock budget. Jobs that run out of budget yield "partial"
         and resume on the next tick.
    """
    _verify_cron_auth(authorization)

    from services.meta_refresh_manager import (
        schedule_stale_groups,
        claim_next_jobs,
        execute_refresh,
    )

    from jobs.agent_history_jobs import advance_agent_history
    from ai.agents.history import AGENT_HISTORY_BUDGET_SECONDS

    tick_start = time.monotonic()
    async with get_mongo_client() as mongo_client:
        async def refresh_jobs():
            # 1. Schedule new work
            scheduled = await schedule_stale_groups(
                mongo_client,
                cutoff_hours=24,  # unused: due_clauses decides
                presets=META_ONGOING_PRESETS,
                limit=20,
                due_clauses=await daily_due_clauses(
                    mongo_client[DB_NAME], "last_meta_refresh", datetime.utcnow()
                ),
            )

            # 1b. Mop up static presets whose monthly sweep missed them.
            #
            # meta-static-tick fires once a month, and a group that happens to have
            # an open job at that moment is skipped — its Last Month / Last Quarter
            # / Last Year then read £0 for another 28 days, because nothing else
            # schedules them. Checking here too means a group is at most a few
            # minutes stale rather than up to a month, and it is what heals the 14
            # groups that never had these presets written at all.
            #
            # This costs one indexed-range query a minute and, because the cutoff
            # is 28 days, schedules a given group roughly once a month — the same
            # Meta call volume the monthly cron was always meant to make. The small
            # limit keeps a tick from filling with static work.
            scheduled += await schedule_stale_groups(
                mongo_client,
                cutoff_hours=static_cutoff_hours(),
                presets=META_STATIC_PRESETS,
                limit=3,
                stale_field="last_meta_static_refresh",
            )

            # 2. Claim and work
            jobs = await claim_next_jobs(mongo_client, n=META_GROUPS_PER_TICK)
            if jobs:
                await asyncio.gather(
                    *[
                        execute_refresh(
                            j["job_id"],
                            mongo_client,
                            max_seconds=META_BUDGET_PER_JOB_SECONDS,
                        )
                        for j in jobs
                    ],
                    return_exceptions=True,  # one bad job doesn't take down the tick
                )
            return scheduled, jobs

        # The refresh jobs and the agent ad-history pass run side by side; either
        # one raising is logged and must not 500 the tick or stop the other.
        refresh, agent_history = await asyncio.gather(
            refresh_jobs(),
            advance_agent_history(mongo_client, max_seconds=AGENT_HISTORY_BUDGET_SECONDS),
            return_exceptions=True,
        )

    out = {"ok": True, "scheduled": 0, "worked": 0}
    if isinstance(refresh, BaseException):
        logger.error(f"[meta-tick] refresh jobs raised: {refresh!r}", exc_info=refresh)
        out["refresh_error"] = repr(refresh)
    else:
        scheduled, jobs = refresh
        out.update(scheduled=len(scheduled), worked=len(jobs))
    if isinstance(agent_history, BaseException):
        logger.error(f"[meta-tick] agent history pass raised: {agent_history!r}", exc_info=agent_history)
        agent_history = repr(agent_history)
    out["agent_history"] = agent_history
    out["elapsed_seconds"] = round(time.monotonic() - tick_start, 2)
    return out


@router.get("/meta-static-tick")
async def meta_static_tick(authorization: str | None = Header(default=None)):
    """
    Refreshes the static Meta presets (Last Month, Last Quarter, Last Year).
    Fires once a month on the 1st at 12:05 UTC (see static_month_boundary) — those windows only change
    at period boundaries, so a monthly sweep is sufficient.

    Uses the same state machine as meta-tick. Because this only fires once a
    month, we schedule everything that's stale and then work through it.
    Each invocation processes up to META_GROUPS_PER_TICK groups; if there
    are more, subsequent meta-tick invocations will pick up the leftovers
    (they share the same meta_refresh_jobs queue).
    """
    _verify_cron_auth(authorization)

    from services.meta_refresh_manager import (
        schedule_stale_groups,
        claim_next_jobs,
        execute_refresh,
    )

    tick_start = time.monotonic()
    async with get_mongo_client() as mongo_client:
        # Schedule every group that hasn't had a *static* refresh in ~28 days.
        #
        # Read off last_meta_static_refresh, not last_meta_refresh. The latter
        # is rewritten every minute by meta-tick, so this query used to match
        # nothing at all and the monthly sweep scheduled zero groups — see
        # schedule_stale_groups for the measurements.
        #
        # Higher limit because this only runs once a month.
        scheduled = await schedule_stale_groups(
            mongo_client,
            cutoff_hours=static_cutoff_hours(),
            presets=META_STATIC_PRESETS,
            limit=1000,
            stale_field="last_meta_static_refresh",
        )

        # Work on a few right now; meta-tick will mop up the rest over time.
        jobs = await claim_next_jobs(mongo_client, n=META_GROUPS_PER_TICK)
        if jobs:
            await asyncio.gather(
                *[
                    execute_refresh(
                        j["job_id"],
                        mongo_client,
                        max_seconds=META_BUDGET_PER_JOB_SECONDS,
                    )
                    for j in jobs
                ],
                return_exceptions=True,
            )

    elapsed = time.monotonic() - tick_start
    return {
        "ok": True,
        "scheduled": len(scheduled),
        "worked": len(jobs),
        "elapsed_seconds": round(elapsed, 2),
    }


# ---------------------------------------------------------------------------
# GHL data refresh — nightly, after midnight local
# ---------------------------------------------------------------------------

def ghl_refresh_plan(group: dict, now: datetime) -> tuple[bool, datetime | None]:
    """
    Decide how the tick refreshes one claimed group.

    Returns (full_load, updated_since). A FULL LOAD when the group has never
    had one or its last one is older than GHL_FULL_RELOAD_HOURS; otherwise an
    incremental pass bounded at the previous refresh minus the overlap. A
    group that was never refreshed at all has nothing to bound by and gets a
    FULL LOAD too, which is also what the create path would have done.
    """
    last_full = group.get("last_ghl_full_refresh")
    last_any = group.get("last_ghl_refresh")
    if last_full is None or last_any is None:
        return True, None
    if now - last_full >= timedelta(hours=GHL_FULL_RELOAD_HOURS):
        return True, None
    return False, last_any - timedelta(minutes=GHL_INCREMENTAL_OVERLAP_MINUTES)


@router.get("/ghl-tick")
async def ghl_tick(authorization: str | None = Header(default=None)):
    """
    Refreshes GHL data for the stalest groups. Runs every minute.

    Hourly runs are incremental — GHL is asked only for contacts updated since
    the previous run — and each group gets one FULL LOAD a day for the prune
    (see ghl_refresh_plan). Before this every run was a FULL LOAD: 213k
    contacts re-upserted every hour and the derived caches rebuilt from three
    more passes over them, which is what kept tripping Atlas's query-targeting
    and CPU alerts.

    GHL doesn't have a separate job state machine (it's faster per group
    than Meta), so this uses an inline claim via a status flag on the
    client_groups document:

      - Eligible: ghl_location_id set, last_ghl_refresh older than cutoff
                  (or never), and ghl_refresh_status != "running" (or
                  "running" but stuck for >10 min)
      - Claim:   $set ghl_refresh_status="running", _ghl_claimed_at=now
      - On success: ghl_refresh_status="complete", last_ghl_refresh=now
      - On failure: ghl_refresh_status="error" — existing cache stays put

    Data-preservation: fetch_and_cache_ghl_data_optimized writes per-preset
    via dot-notation (verified upstream), so a failure on one preset
    doesn't clobber siblings.
    """
    _verify_cron_auth(authorization)

    from services.ghl_service import fetch_and_cache_ghl_data_optimized

    tick_start = time.monotonic()
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        client_groups = db["client_groups"]
        now = datetime.utcnow()
        due = await daily_due_clauses(db, "last_ghl_refresh", now)
        stale_lock_before = now - timedelta(minutes=GHL_STALE_CLAIM_MINUTES)

        # A lock is only a lock because it expires, and the claim time is what
        # expires it. Any group left running without one — written by an older
        # build, or by a caller that has since been fixed — would now be held
        # forever by the claim filter below. Give it a claim time as of now so
        # it releases itself in GHL_STALE_CLAIM_MINUTES instead.
        await client_groups.update_many(
            {"ghl_refresh_status": "running", "_ghl_claimed_at": {"$exists": False}},
            {"$set": {"_ghl_claimed_at": now}},
        )

        # Atomically claim up to N groups
        claimed: list[dict] = []
        for _ in range(GHL_GROUPS_PER_TICK):
            doc = await client_groups.find_one_and_update(
                {
                    "ghl_location_id": {"$exists": True, "$ne": None},
                    "$or": due,
                    # Either not running, or running-but-stuck.
                    #
                    # Note what is NOT here: a `_ghl_claimed_at does not exist`
                    # arm. It used to be, and it made the whole clause a no-op —
                    # every caller that marks a group running without stamping a
                    # claim time (refresh_all_job, and until recently the create
                    # and manual-refresh paths, which stamped nothing at all)
                    # stayed claimable, so the tick would start a second FULL
                    # LOAD of a location that was already mid-load. Two loads,
                    # two sync_batch_ids, and the prune in ghl_service STEP 4b
                    # deleting rows the other one had just written.
                    #
                    # A running group with no claim time is now treated as held,
                    # not stuck. The claim time is what expires a lock, so every
                    # caller that sets the status sets it too, and a caller that
                    # dies without clearing either is released by
                    # GHL_STALE_CLAIM_MINUTES like any other.
                    "$and": [
                        {
                            "$or": [
                                {"ghl_refresh_status": {"$ne": "running"}},
                                {"_ghl_claimed_at": {"$lt": stale_lock_before}},
                            ]
                        },
                        # Not inside a failure back-off (GHL_FAILURE_BACKOFF_HOURS).
                        {
                            "$or": [
                                {"_ghl_retry_after": None},
                                {"_ghl_retry_after": {"$lte": now}},
                            ]
                        },
                    ],
                },
                {
                    "$set": {
                        "ghl_refresh_status": "running",
                        "_ghl_claimed_at": now,
                    }
                },
                sort=[("last_ghl_refresh", 1)],  # oldest first
                projection={
                    "id": 1, "user_id": 1, "name": 1,
                    "ghl_location_id": 1,
                    "last_ghl_refresh": 1, "last_ghl_full_refresh": 1,
                },
            )
            if not doc:
                break
            claimed.append(doc)

        async def _refresh_one(group: dict):
            group_id = group["id"]
            user_id = group["user_id"]
            name = group.get("name", group_id)
            full_load, updated_since = ghl_refresh_plan(group, now)
            try:
                summary = await fetch_and_cache_ghl_data_optimized(
                    group_id=group_id,
                    ghl_location_id=group["ghl_location_id"],
                    user_id=user_id,
                    mongo_client=mongo_client,
                    is_initial_load=full_load,
                    updated_since=updated_since,
                )
                finished = datetime.utcnow()
                stamps = {
                    "ghl_refresh_status": "complete",
                    "last_ghl_refresh": finished,
                }
                if full_load:
                    stamps["last_ghl_full_refresh"] = finished
                await client_groups.update_one(
                    {"id": group_id},
                    {"$set": stamps,
                     "$unset": {"_ghl_claimed_at": "", "_ghl_retry_after": "", "ghl_refresh_error": ""}},
                )
                logger.info(
                    "[ghl-tick] OK '%s' (%s: %s new, %s updated, %s pruned)",
                    name, (summary or {}).get("mode", "FULL LOAD" if full_load else "INCREMENTAL"),
                    (summary or {}).get("new", "?"), (summary or {}).get("updated", "?"),
                    (summary or {}).get("pruned", "?"),
                )
                return True
            except Exception as e:
                err = str(e)[:200]
                logger.error(f"[ghl-tick] FAIL '{name}': {err}")
                await client_groups.update_one(
                    {"id": group_id},
                    {
                        "$set": {
                            "ghl_refresh_status": "error",
                            "ghl_refresh_error": err,
                            "_ghl_retry_after": datetime.utcnow() + timedelta(hours=GHL_FAILURE_BACKOFF_HOURS),
                        },
                        "$unset": {"_ghl_claimed_at": ""},
                    },
                )
                return False

        if claimed:
            results = await asyncio.gather(
                *[_refresh_one(g) for g in claimed],
                return_exceptions=True,
            )
            ok_count = sum(1 for r in results if r is True)
        else:
            ok_count = 0

    elapsed = time.monotonic() - tick_start
    return {
        "ok": True,
        "claimed": len(claimed),
        "succeeded": ok_count,
        "elapsed_seconds": round(elapsed, 2),
    }


# ---------------------------------------------------------------------------
# HotProspector data refresh — nightly, after midnight local (Sales-Hub call-center data)
# ---------------------------------------------------------------------------

@router.get("/hp-tick")
async def hp_tick(authorization: str | None = Header(default=None)):
    """
    Refreshes HotProspector call-center data for the stalest HP-provider groups.
    Runs every minute; the nightly slot (services/daily_refresh_slot.py) governs when a group is actually
    refetched (full history re-pull + per-preset stat re-derivation).

    Same inline atomic-claim pattern as ghl-tick, on a separate status flag
    (hp_refresh_status / _hp_claimed_at):

      - Eligible: call_log_provider == "hotprospector", ghl_location_id set,
                  last_hp_refresh older than cutoff (or never), and
                  hp_refresh_status != "running" (or running but stuck >10 min)
      - Claim:    $set hp_refresh_status="running", _hp_claimed_at=now
      - Success:  hp_refresh_status="complete" (last_hp_refresh + metrics are
                  written by fetch_and_cache_hp_call_center via update_many)
      - Failure:  hp_refresh_status="error" — existing cache stays put

    Groups that share a ghl_location_id are de-duped naturally: refreshing one
    stamps last_hp_refresh on all of them (update_many), so the siblings fall out
    of the stale filter without extra HotProspector calls.
    """
    _verify_cron_auth(authorization)

    from services.hp_service import fetch_and_cache_hp_call_center

    tick_start = time.monotonic()
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        client_groups = db["client_groups"]
        now = datetime.utcnow()
        due = await daily_due_clauses(db, "last_hp_refresh", now)
        stale_lock_before = now - timedelta(minutes=HP_STALE_CLAIM_MINUTES)

        # One sync per account at a time. HotProspector rate-limits per API
        # key (~5 requests a minute per method), and every client of an agency
        # shares the agency's key: three of its clients syncing at once
        # throttled each other until every one gave up with partial data.
        busy_users = set(await client_groups.distinct(
            "user_id",
            {"hp_refresh_status": "running", "_hp_claimed_at": {"$gte": stale_lock_before}},
        ))

        # Atomically claim up to N stale HP-provider groups, from different accounts.
        claimed: list[dict] = []
        for _ in range(HP_GROUPS_PER_TICK):
            doc = await client_groups.find_one_and_update(
                {
                    "user_id": {"$nin": list(busy_users)},
                    "call_log_provider": "hotprospector",
                    "ghl_location_id": {"$exists": True, "$ne": None},
                    "$or": due,
                    "$and": [
                        {
                            "$or": [
                                {"hp_refresh_status": {"$ne": "running"}},
                                {"_hp_claimed_at": {"$lt": stale_lock_before}},
                                {"_hp_claimed_at": {"$exists": False}},
                            ]
                        },
                        # Not inside a failure back-off (HP_FAILURE_BACKOFF_HOURS).
                        {
                            "$or": [
                                {"_hp_retry_after": None},
                                {"_hp_retry_after": {"$lte": now}},
                            ]
                        },
                    ],
                },
                {
                    "$set": {
                        "hp_refresh_status": "running",
                        "_hp_claimed_at": now,
                        "_hp_last_attempt_at": now,
                    }
                },
                # Least recently tried first, then oldest refresh. Sorting on
                # last_hp_refresh alone let a group that never finishes (killed
                # by the function timeout, so no refresh stamp and no error)
                # take its account's one slot on every tick: in Nov 2026 one
                # new client starved its 24 siblings for 12 days.
                sort=[("_hp_last_attempt_at", 1), ("last_hp_refresh", 1)],
                projection={
                    "id": 1, "user_id": 1, "name": 1,
                    "ghl_location_id": 1, "hp_backfill_status": 1, "hp_sync_progress": 1,
                },
            )
            if not doc:
                break
            claimed.append(doc)
            busy_users.add(doc["user_id"])

        async def _refresh_one(group: dict):
            group_id = group["id"]
            user_id = group["user_id"]
            name = group.get("name", group_id)
            # First time → full historical backfill; afterwards → cheap incremental.
            mode = "incremental" if group.get("hp_backfill_status") == "complete" else "backfill"
            try:
                result = await fetch_and_cache_hp_call_center(
                    user_id, group["ghl_location_id"], mongo_client, mode=mode,
                    resume=group.get("hp_sync_progress") or None,
                )
                if not result.get("success"):
                    raise RuntimeError(result.get("error", "fetch_failed"))
                if result.get("complete", True):
                    set_fields = {"hp_refresh_status": "complete"}
                    if mode == "backfill":
                        set_fields["hp_backfill_status"] = "complete"
                    unset = {"_hp_claimed_at": "", "hp_sync_progress": "", "hp_refresh_error": "",
                             "_hp_retry_after": ""}
                    state = "OK"
                else:
                    # Cut short — rate limit or time budget. Not a refresh: the
                    # group stays stale, so a following tick resumes it from here.
                    set_fields = {
                        "hp_refresh_status": "partial",
                        "hp_sync_progress": result.get("progress") or {},
                    }
                    unset = {"_hp_claimed_at": "", "_hp_retry_after": ""}
                    state = "PARTIAL"
                await client_groups.update_many(
                    {"user_id": user_id, "ghl_location_id": group["ghl_location_id"]},
                    {"$set": set_fields, "$unset": unset},
                )
                logger.info(
                    f"[hp-tick] {state} '{name}' ({mode}): {result['total_leads']} leads, "
                    f"{result['total_calls']} calls"
                )
                return True
            except Exception as e:
                err = str(e)[:200]
                logger.error(f"[hp-tick] FAIL '{name}' ({mode}): {err}")
                await client_groups.update_one(
                    {"id": group_id},
                    {
                        "$set": {
                            "hp_refresh_status": "error",
                            "hp_refresh_error": err,
                            "_hp_retry_after": datetime.utcnow() + timedelta(hours=HP_FAILURE_BACKOFF_HOURS),
                        },
                        "$unset": {"_hp_claimed_at": ""},
                    },
                )
                return False

        if claimed:
            results = await asyncio.gather(
                *[_refresh_one(g) for g in claimed],
                return_exceptions=True,
            )
            ok_count = sum(1 for r in results if r is True)
        else:
            ok_count = 0

    elapsed = time.monotonic() - tick_start
    return {
        "ok": True,
        "claimed": len(claimed),
        "succeeded": ok_count,
        "elapsed_seconds": round(elapsed, 2),
    }


# ---------------------------------------------------------------------------
# HotProspector member dashboards — daily (resumable current-year backfill)
# ---------------------------------------------------------------------------

@router.get("/hp-members-tick")
async def hp_members_tick(authorization: str | None = Header(default=None)):
    """
    Account-level member-dashboard sync. Per claimed user:
      - member_backfill not complete -> backfill the next chunk of current-year days
        (resumable; getMemberDashboardData is per-day so a year won't fit one tick).
      - complete but yesterday not yet stored -> finalize yesterday.
    today/yesterday are always served live by the endpoint, so the store only needs
    finalized past days.
    """
    _verify_cron_auth(authorization)

    from integrations.hotprospector import HotProspectorIntegration
    from services.hp_members import backfill_member_year, finalize_member_yesterday

    tick_start = time.monotonic()
    async with get_mongo_client() as mongo_client:
        users = mongo_client[DB_NAME]["users"]
        now = datetime.utcnow()
        stale_lock_before = now - timedelta(minutes=HP_STALE_CLAIM_MINUTES)
        yesterday = (now.date() - timedelta(days=1)).isoformat()

        claimed: list[dict] = []
        for _ in range(HP_MEMBERS_PER_TICK):
            doc = await users.find_one_and_update(
                {
                    "integrations.hotprospector.credentials.connected": True,
                    "$or": [
                        {"integrations.hotprospector.member_backfill.status": {"$ne": "complete"}},
                        {"integrations.hotprospector.member_backfill.last_finalized_date": {"$ne": yesterday}},
                    ],
                    "$and": [{"$or": [
                        {"integrations.hotprospector.member_backfill._claimed_at": {"$exists": False}},
                        {"integrations.hotprospector.member_backfill._claimed_at": {"$lt": stale_lock_before}},
                    ]}],
                },
                {"$set": {"integrations.hotprospector.member_backfill._claimed_at": now}},
                projection={
                    "user_id": 1,
                    "integrations.hotprospector.credentials": 1,
                    "integrations.hotprospector.member_backfill": 1,
                },
            )
            if not doc:
                break
            claimed.append(doc)

        async def _work(udoc):
            user_id = udoc["user_id"]
            hp = (udoc.get("integrations") or {}).get("hotprospector") or {}
            creds = hp.get("credentials") or {}
            mb = hp.get("member_backfill") or {}
            integration = HotProspectorIntegration(creds.get("api_uid"), creds.get("api_key"))
            try:
                if mb.get("status") != "complete":
                    await backfill_member_year(user_id, integration, mongo_client)
                else:
                    await finalize_member_yesterday(user_id, integration, mongo_client)
                return True
            except Exception as e:
                logger.error(f"[hp-members-tick] FAIL user={user_id}: {str(e)[:200]}")
                return False
            finally:
                await users.update_one(
                    {"user_id": user_id},
                    {"$unset": {"integrations.hotprospector.member_backfill._claimed_at": ""}},
                )

        if claimed:
            results = await asyncio.gather(*[_work(u) for u in claimed], return_exceptions=True)
            ok_count = sum(1 for r in results if r is True)
        else:
            ok_count = 0

    return {
        "ok": True,
        "claimed": len(claimed),
        "succeeded": ok_count,
        "elapsed_seconds": round(time.monotonic() - tick_start, 2),
    }


# ---------------------------------------------------------------------------
# GHL token rotation — 30-minute cadence
# ---------------------------------------------------------------------------

@router.get("/ghl-tokens")
async def ghl_tokens(authorization: str | None = Header(default=None)):
    """
    Regenerates GHL location tokens. Delegates to the existing job
    function so behavior stays identical to the legacy APScheduler path.
    """
    _verify_cron_auth(authorization)

    from jobs.ghl_jobs import refresh_tokens_for_all_users

    tick_start = time.monotonic()
    try:
        await refresh_tokens_for_all_users()
    except Exception as e:
        logger.error(f"[ghl-tokens] Refresh job raised: {e}", exc_info=True)
        # Still return 200 — Vercel retries failing crons aggressively and we
        # don't want a transient blip to spam-retry. The job logs its own errors.

    return {"ok": True, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


# ---------------------------------------------------------------------------
# Alert evaluation — hourly
# ---------------------------------------------------------------------------

@router.get("/ensure-indexes")
async def ensure_indexes_tick(authorization: str | None = Header(default=None)):
    """
    Creates any declared index that doesn't exist yet.

    This used to run in main.py's lifespan, where ~40 createIndex round-trips
    stood between a cold container and its first request. Here nobody is
    waiting on it. Daily is enough: adding an index is rare, and the cost of
    it landing hours late is a slower query, not a broken one — run
    `python -m scripts.ensure_indexes` after a deploy if that matters.
    """
    _verify_cron_auth(authorization)

    from core.indexes import ensure_indexes

    tick_start = time.monotonic()
    async with get_mongo_client() as mongo_client:
        result = await ensure_indexes(mongo_client)

    return {
        "ok": not result["failed"],
        "index_sets": result["ok"],
        "failed": result["failed"],
        "elapsed_seconds": round(time.monotonic() - tick_start, 2),
    }


@router.get("/alerts")
async def alerts(authorization: str | None = Header(default=None)):
    """
    Evaluates all active alerts. Delegates to the existing job function.
    """
    _verify_cron_auth(authorization)

    from jobs.alert_jobs import evaluate_all_alerts

    tick_start = time.monotonic()
    try:
        await evaluate_all_alerts()
    except Exception as e:
        logger.error(f"[alerts] Evaluation job raised: {e}", exc_info=True)

    return {"ok": True, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


# ---------------------------------------------------------------------------
# Birdy suggestion passes — weekly (Mondays) + monthly (1st)
# ---------------------------------------------------------------------------

@router.get("/suggestions-weekly")
async def suggestions_weekly(authorization: str | None = Header(default=None)):
    """Runs a weekly (last_7d) Birdy suggestion pass over all users."""
    _verify_cron_auth(authorization)

    from jobs.ai_suggestion_jobs import run_weekly_suggestions

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_weekly_suggestions()
    except Exception as e:
        logger.error(f"[suggestions-weekly] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/call-suggestions-daily")
async def call_suggestions_daily(authorization: str | None = Header(default=None)):
    """Daily: Sales Coach's call check (call volume, reach, speed to lead, reps) into its Suggestions."""
    _verify_cron_auth(authorization)

    from jobs.ai_suggestion_jobs import run_daily_call_suggestions

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_daily_call_suggestions()
    except Exception as e:
        logger.error(f"[call-suggestions-daily] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/agents-tick")
async def agents_tick(authorization: str | None = Header(default=None)):
    """Every 15 minutes: runs each BirdyHub agent that is due in its own timezone."""
    _verify_cron_auth(authorization)

    from jobs.agent_jobs import run_agents_tick

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_agents_tick()
    except Exception as e:
        logger.error(f"[agents-tick] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/creatives-tick")
async def creatives_tick(authorization: str | None = Header(default=None)):
    """Every minute: posts queued creatives, applies queued stock agent lines, tracks due creative
    tests (nightly per user) and adopts hand-posted CT- ads."""
    _verify_cron_auth(authorization)

    from jobs.creative_tracking import run_creatives_tick

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_creatives_tick()
    except Exception as e:
        logger.error(f"[creatives-tick] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/agents-outcomes")
async def agents_outcomes(authorization: str | None = Header(default=None)):
    """Daily 05:00 UTC: the 7-day outcome of each applied BirdyHub agent action."""
    _verify_cron_auth(authorization)

    from jobs.agent_jobs import run_agents_outcomes

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_agents_outcomes()
    except Exception as e:
        logger.error(f"[agents-outcomes] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/health-weekly")
async def health_weekly(authorization: str | None = Header(default=None)):
    """Recomputes every client's health band from its monthly closes goal.

    Scheduled Monday 06:00, measured through the previous Sunday. APScheduler
    runs this in-process off Vercel; on Vercel the platform cron calls here.
    """
    _verify_cron_auth(authorization)

    from jobs.health_jobs import run_weekly_health

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_weekly_health()
    except Exception as e:
        logger.error(f"[health-weekly] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/slack-reports")
@router.get("/slack-briefs")  # the old path, until every deploy's cron points at the new one
async def slack_briefs(authorization: str | None = Header(default=None)):
    """Posts every scheduled Slack report that is due. Every 5 minutes.

    The brief chosen in onboarding / Settings is the account's default report;
    see services/slack_reports.py for when one counts as due.
    """
    _verify_cron_auth(authorization)

    from jobs.brief_jobs import run_slack_briefs

    tick_start = time.monotonic()
    result = await run_slack_briefs()
    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


@router.get("/suggestions-monthly")
async def suggestions_monthly(authorization: str | None = Header(default=None)):
    """Runs a monthly (last_30d) Birdy suggestion pass over all users."""
    _verify_cron_auth(authorization)

    from jobs.ai_suggestion_jobs import run_monthly_suggestions

    tick_start = time.monotonic()
    result = None
    try:
        result = await run_monthly_suggestions()
    except Exception as e:
        logger.error(f"[suggestions-monthly] raised: {e}", exc_info=True)

    return {"ok": True, "result": result, "elapsed_seconds": round(time.monotonic() - tick_start, 2)}


# ---------------------------------------------------------------------------
# Call-log payload pruning — daily
# ---------------------------------------------------------------------------

@router.get("/prune-call-payloads")
async def prune_call_payloads(authorization: str | None = Header(default=None)):
    """
    Drop `raw_payload` and `headers` from call_logs older than the retention
    window, keeping the row itself.

    Why a cron rather than a TTL index: MongoDB TTL removes the whole
    document, and there is no per-field expiry. A TTL on call_logs would
    delete the call history itself, which every Sales Hub and Call Centre
    figure would notice.

    What is kept: every normalized field — direction, status, duration,
    started_at, ended_at, recording_url, contact details. No date preset,
    chart or report reads the two fields being removed. The call statistics
    are computed from `hotprospector_leads`, not from here
    (services/hp_service.py::_load_stored_calls), so nothing user-facing
    changes at any window including "maximum".

    What is lost: the verbatim webhook body, past the window. That is a
    forensic artifact for "the provider says they sent this call, did we
    receive it?" — not reporting data.

    Why it is needed: ingestion started in earnest in July 2026 and runs at
    roughly 50,000 calls a month. raw_payload + headers average ~1 KB per
    row, so this grows about 50 MB a month, unbounded. Pruning caps it near
    RETAIN_DAYS' worth.

    Idempotent — rows already pruned no longer match the filter.
    """
    _verify_cron_auth(authorization)

    RETAIN_DAYS = 90
    tick_start = time.monotonic()
    cutoff = datetime.utcnow() - timedelta(days=RETAIN_DAYS)

    modified = 0
    try:
        async with get_mongo_client() as mongo_client:
            db = mongo_client[DB_NAME]
            result = await db["call_logs"].update_many(
                {
                    "received_at": {"$lt": cutoff},
                    # Only rows that still carry a payload, so a re-run is a
                    # no-op rather than a full-collection write.
                    "$or": [
                        {"raw_payload": {"$exists": True}},
                        {"headers": {"$exists": True}},
                    ],
                },
                {"$unset": {"raw_payload": "", "headers": ""}},
            )
            modified = result.modified_count
        if modified:
            logger.info(
                "[prune-call-payloads] Stripped payloads from %d call_logs rows "
                "older than %d days", modified, RETAIN_DAYS,
            )
    except Exception as e:
        logger.error(f"[prune-call-payloads] raised: {e}", exc_info=True)

    return {
        "ok": True,
        "retain_days": RETAIN_DAYS,
        "pruned": modified,
        "elapsed_seconds": round(time.monotonic() - tick_start, 2),
    }


# ---------------------------------------------------------------------------
# Attribution — join identified visitors to their GHL contact
# ---------------------------------------------------------------------------

# One tick's worth of pending visitors. The queue only holds people who
# submitted a form and whose contact hasn't synced in yet, so it is normally
# near-empty; the cap exists for the burst after a client's ad goes live.
ATTRIBUTION_VISITORS_PER_TICK = int(os.getenv("ATTRIBUTION_VISITORS_PER_TICK", "300"))

# Clients whose captured leads get copied into their own GoHighLevel, per tick.
# Small on purpose: each one is an outbound API call per lead into someone
# else's CRM, and there is no hurry — the lead is already safe in Birdy.
ATTRIBUTION_PUSH_GROUPS_PER_TICK = int(os.getenv("ATTRIBUTION_PUSH_GROUPS_PER_TICK", "5"))


@router.get("/attribution-tick")
async def attribution_tick(authorization: str | None = Header(default=None)):
    """
    Retry the visitor → GoHighLevel contact join for everyone who has
    identified themselves but isn't matched yet.

    The retry exists because of an ordering gap, not a failure: someone submits
    a form and the tracker reports their email within milliseconds, but that
    contact only reaches ghl_contacts on the hourly GHL sync. Matching once at
    submission time would therefore miss nearly every lead.

    Driven from attribution_visitors rather than by scanning ghl_contacts, so
    the cost is proportional to leads waiting — not to how many contacts the
    account has.
    """
    _verify_cron_auth(authorization)

    tick_start = time.monotonic()
    result = {"scanned": 0, "matched": 0, "gave_up": 0}
    pushed = {}
    try:
        async with get_mongo_client() as mongo_client:
            result = await run_match_tick(mongo_client, limit=ATTRIBUTION_VISITORS_PER_TICK)
            pushed = await _push_landing_page_leads(mongo_client)
        if result["matched"] or result["gave_up"]:
            logger.info(
                "[attribution-tick] scanned=%d matched=%d gave_up=%d",
                result["scanned"], result["matched"], result["gave_up"],
            )
    except Exception as e:
        logger.error(f"[attribution-tick] raised: {e}", exc_info=True)

    return {
        "ok": True, **result, "ghl_push": pushed,
        "elapsed_seconds": round(time.monotonic() - tick_start, 2),
    }


async def _push_landing_page_leads(mongo_client) -> dict:
    """
    Second slice of the attribution tick: copy captured leads into the clients'
    own GoHighLevel, for the clients who asked for that.

    Only groups with `lead_collection.push_to_ghl` are even looked at, so an
    account that never opted in costs one indexed query per tick. Failures are
    logged and counted rather than raised — this is a best-effort copy, and the
    lead is already safe in Birdy either way.
    """
    db = mongo_client[DB_NAME]
    groups = await db["client_groups"].find(
        {"lead_collection.push_to_ghl": True},
        projection={"id": 1, "user_id": 1, "ghl_location_id": 1,
                    "lead_collection": 1, "_id": 0},
        limit=ATTRIBUTION_PUSH_GROUPS_PER_TICK,
    ).to_list(length=ATTRIBUTION_PUSH_GROUPS_PER_TICK)
    if not groups:
        return {}

    totals = {"groups": 0, "pushed": 0, "skipped": 0, "failed": 0}
    for group in groups:
        try:
            summary = await push_pending_for_group(group, mongo_client)
        except Exception as e:
            logger.error("[attribution-tick] GHL push failed for %s: %s",
                         group.get("id"), e, exc_info=True)
            continue
        if summary.get("skipped") in ("not_enabled", "no_ghl_location", "no_access_token"):
            continue
        totals["groups"] += 1
        for key in ("pushed", "skipped", "failed"):
            totals[key] += summary.get(key, 0)

    if totals["pushed"] or totals["failed"]:
        logger.info(
            "[attribution-tick] GHL push: groups=%d pushed=%d skipped=%d failed=%d",
            totals["groups"], totals["pushed"], totals["skipped"], totals["failed"],
        )
    return totals
