"""
services/hp_service.py
----------------------
HotProspector helper / service functions extracted from main.py.
"""

import copy
import hashlib
import os
import logging
from collections import Counter
from datetime import datetime, date, timedelta, timezone

from core.constants import agency_today
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pymongo import UpdateOne

from core.database import DB_NAME
from core.constants import META_CACHE_PRESETS, ghl_date_bounds
from utils.phone_normalize import normalize_phone, normalize_email
from services.hp_members import ANSWERED_RULE, is_answered
from integrations.gohighlevel import get_subaccount_tokens
from integrations.hotprospector import (
    HotProspectorIntegration,
    get_hotprospector_credentials,
    save_hotprospector_leads_to_collection,
    get_hotprospector_leads_from_collection,
    get_client_group_mapping,
)

logger = logging.getLogger(__name__)


def _in_window(iso, start, end):
    """True if an ISO timestamp's date falls within [start, end] (yyyy-mm-dd strings)."""
    if not iso:
        return False
    d = iso[:10]
    if start and d < start:
        return False
    if end and d > end:
        return False
    return True


def _dur_seconds(c):
    """Parse a normalized call's duration (may be int/float/stringy) to seconds (float)."""
    v = c.get("duration")
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return 0.0


def _compute_call_stats_all_presets(calls, total_leads):
    """
    Bucket every call into each date preset by call_time_iso. Returns
    {preset: {total_calls, inbound_count, outbound_count, transfers,
    leads_with_calls, total_leads, answered_calls, total_talk_min}}.
    "maximum" = all-time (no date filter).
    Mirrors GHL's cache_ghl_opp_stats_all_presets: fetch once, derive every preset.

    `calls` is the flat list of normalized calls for the location (matched or not);
    `leads_with_calls` counts distinct leads a call was matched to (matched_lead_id);
    `answered_calls` counts calls that connected (services/hp_members.is_answered: at least
    ANSWERED_MIN_SECONDS long, the Members tab's rule); `total_talk_min` is the summed talk
    time in minutes, over every call.
    """
    cache = {}
    for preset in META_CACHE_PRESETS:
        start, end = ghl_date_bounds(preset)  # (None, None) for "maximum"
        total = inbound = outbound = transfers = answered = 0
        talk_seconds = 0.0
        leads_with = set()
        for c in calls:
            in_win = True if (start is None and end is None) else _in_window(c.get("call_time_iso"), start, end)
            if not in_win:
                continue
            total += 1
            cs = c.get("call_status")
            if cs == "inbound":
                inbound += 1
            elif cs == "outbound":
                outbound += 1
            if c.get("transfer"):
                transfers += 1
            dur = _dur_seconds(c)
            if is_answered(dur):
                answered += 1
            if dur > 0:
                talk_seconds += dur
            # Count distinct contacted leads from each call's own HotProspector
            # leadId (phone-matched id as a fallback) so it isn't capped by the
            # paginated lead page.
            lid = c.get("lead_id") or c.get("matched_lead_id")
            if lid is not None and str(lid).strip():
                leads_with.add(str(lid))
        cache[preset] = {
            "total_calls": total,
            "inbound_count": inbound,
            "outbound_count": outbound,
            "transfers": transfers,
            "leads_with_calls": len(leads_with),
            "total_leads": total_leads,
            "answered_calls": answered,
            "total_talk_min": round(talk_seconds / 60, 1),
        }
    return cache


def _compute_daily_call_series(calls):
    """
    One row per calendar day, from ALL calls (matched or not) — same input as
    _compute_call_stats_all_presets, bucketed by day instead of by preset.

    Powers Sales-Hub's trend chart without paging the call-log endpoint: that
    chart used to fetch and bucket the account's entire call history client-
    side on every page load. This does it once, here, over the whole retained
    history — the API then serves the small result and the chart slices it to
    whatever window is selected (mirrors meta_daily_spend / ghl_daily_leads).

    `called` is a lifetime cohort count: each lead is counted once, on the day
    of their first-ever call, not "first call within whatever window is later
    selected". Slicing this series to a window therefore reads a lead
    contacted before the window started as zero even if they were called
    again inside it — the same tradeoff GHL's cohort funnel already accepts
    (see compute_cohort_funnel's "recent end under-reports" note). The
    Overview tile's leads_with_calls figure is unaffected — it's still the
    correct per-window count from _compute_call_stats_all_presets above.

    `leads_with_calls` is different: the number of distinct leads dialled that
    day, so a lead called on three days counts on each. Summed over a window it
    would exceed the preset's distinct count, so the dashboards catalog does not
    treat it as summable (hp_leads_with_calls is over:false, additive:false);
    the figure is stored for per-day reading only. There is no daily `hp_leads`: HotProspector leads carry
    no creation date to bucket on, and the preset's hp_leads is a lifetime
    count.
    """
    days: dict = {}
    first_call: dict = {}

    for c in calls:
        iso = c.get("call_time_iso")
        if not iso:
            continue
        day = iso[:10]
        row = days.setdefault(day, {
            "calls": 0, "inbound": 0, "outbound": 0, "answered": 0, "transfers": 0,
            "talk_seconds": 0.0, "leads": set(),
        })
        row["calls"] += 1
        cs = c.get("call_status")
        if cs == "inbound":
            row["inbound"] += 1
        elif cs == "outbound":
            row["outbound"] += 1
        if c.get("transfer"):
            row["transfers"] += 1
        dur = _dur_seconds(c)
        if is_answered(dur):
            row["answered"] += 1
        row["talk_seconds"] += dur
        # Distinct leads dialled this day, by the same id rule as the preset
        # stats' leads_with_calls (_compute_call_stats_all_presets).
        day_lid = c.get("lead_id") or c.get("matched_lead_id")
        if day_lid is not None and str(day_lid).strip():
            row["leads"].add(str(day_lid))

        lid = c.get("matched_lead_id") or c.get("lead_id")
        if lid is not None:
            lid = str(lid)
            if lid not in first_call or iso < first_call[lid]:
                first_call[lid] = iso

    called_by_day = Counter(iso[:10] for iso in first_call.values())

    return [
        {
            "date": day,
            "calls": row["calls"],
            "inbound": row["inbound"],
            "outbound": row["outbound"],
            "answered": row["answered"],
            "transfers": row["transfers"],
            "talk_min": round(row["talk_seconds"] / 60, 1),
            # Unrounded minutes under the hp_talk_time metric's name, so a window
            # summed from days matches total_talk_min instead of accumulating
            # per-day rounding (talk_min stays rounded for the Sales Hub).
            "talk_time": row["talk_seconds"] / 60,
            "leads_with_calls": len(row["leads"]),
            "called": called_by_day.get(day, 0),
        }
        for day, row in sorted(days.items())
    ]


async def fetch_hp_leads_for_group(
        ghl_location_id: str,
        current_user: str,
        mongo_client,
        hp_credentials: dict,
        location_name: str
):
    """Fetch HotProspector leads for a single group in parallel"""
    try:
        if not hp_credentials:
            return ghl_location_id, 0

        # Try cache first
        cached_leads, total_count = await get_hotprospector_leads_from_collection(
            current_user,
            ghl_location_id,
            mongo_client,
            skip=0,
            limit=None
        )

        # Fetch fresh if no cache
        if not cached_leads:
            integration = HotProspectorIntegration(
                hp_credentials.get("api_uid"),
                hp_credentials.get("api_key")
            )

            try:
                success, hp_leads = await integration.fetch_all_leads_from_ghl_location(ghl_location_id)
                if success:
                    normalized_leads = [
                        integration.normalize_lead(lead, ghl_location_id, location_name)
                        for lead in hp_leads
                    ]
                    await save_hotprospector_leads_to_collection(
                        current_user,
                        ghl_location_id,
                        normalized_leads,
                        mongo_client
                    )
                    total_count = len(normalized_leads)
                else:
                    total_count = 0
            except Exception as e:
                logger.error(f"Error fetching HP leads for {ghl_location_id}: {str(e)}")
                total_count = 0

        return ghl_location_id, total_count

    except Exception as e:
        logger.error(f"Error fetching HP leads for {ghl_location_id}: {str(e)}")
        return ghl_location_id, 0


async def fetch_and_cache_hp_data(
        group_id: str,
        ghl_location_id: str,
        user_id: str,
        mongo_client
):
    """Fetch Hot Prospector data and save to cache"""
    try:
        db = mongo_client[DB_NAME]
        client_groups_collection = db["client_groups"]

        # Get HP credentials
        hp_credentials = await get_hotprospector_credentials(user_id, mongo_client)
        if not hp_credentials:
            logger.info(f"No HP credentials for user {user_id}")
            return

        # Get location name
        subaccount_tokens = await get_subaccount_tokens(user_id, mongo_client)
        location_name = subaccount_tokens.get(ghl_location_id, {}).get("name", "Unknown Location")

        # Fetch HP leads
        location_id, count = await fetch_hp_leads_for_group(
            ghl_location_id,
            user_id,
            mongo_client,
            hp_credentials,
            location_name
        )

        cache_data = {
            "ghl_location_id": location_id,
            "name": location_name,
            "metrics": {
                "total_leads": count
            }
        }

        await client_groups_collection.update_one(
            {"id": group_id},
            {
                "$set": {
                    "hotprospector_cache": cache_data,
                    "last_hp_refresh": datetime.utcnow()
                }
            }
        )

        logger.info(f"Cached HP data for group {group_id}: {count} leads")

    except Exception as e:
        logger.error(f"Error caching HP data: {e}")
        raise


def _call_identity(c):
    """Stable de-dup key for a normalized call log."""
    rid = c.get("recording_id")
    if rid:
        return f"rid:{rid}"
    return f"k:{c.get('call_time_iso')}|{c.get('from_number')}|{c.get('to_number')}|{c.get('lead_id')}"


def _merge_calls(existing, recent):
    """Union of two normalized-call lists, de-duped by call identity."""
    seen, out = set(), []
    for c in (existing or []) + (recent or []):
        ident = _call_identity(c)
        if ident in seen:
            continue
        seen.add(ident)
        out.append(c)
    return out


async def _load_stored_calls(user_id, ghl_location_id, mongo_client):
    """All previously-stored (normalized) call logs for a location, flattened."""
    col = mongo_client[DB_NAME]["hotprospector_leads"]
    calls = []
    async for doc in col.find(
        {"user_id": user_id, "ghl_location_id": ghl_location_id},
        {"lead_data.call_logs": 1},
    ):
        calls.extend((doc.get("lead_data") or {}).get("call_logs") or [])
    return calls


# Fields apply_answered_rule needs on each client group.
ANSWERED_RULE_FIELDS = {"hp_daily_calls_rule": 1, "ghl_location_id": 1, "user_id": 1,
                        "hotprospector_call_cache.answered_rule": 1}
_REBUILT: dict = {}   # (user_id, location) -> (daily rows, preset stats), per process, for caches before the rule


def follows_answered_rule(group: dict) -> bool:
    """True when the group's call caches were written with the current answered rule (ANSWERED_RULE)."""
    return group.get("hp_daily_calls_rule") == ANSWERED_RULE


async def apply_answered_rule(groups: list, mongo_client) -> list:
    """The groups with hp_daily_calls (and the hotprospector_call_cache presets present) rebuilt in memory from the
    stored call log wherever they were written before the answered rule (QA3 W13), so an answered rate never
    depends on how old the cache is. Nothing is written: the next sync stamps them. Returns the same list."""
    for g in groups:
        if follows_answered_rule(g) or not g.get("ghl_location_id") or not g.get("user_id"):
            continue
        if not (g.get("hp_daily_calls") or g.get("hotprospector_call_cache")):
            continue
        today = agency_today().isoformat()
        key = (g["user_id"], g["ghl_location_id"], today)
        if any(k[2] != today for k in _REBUILT):
            _REBUILT.clear()   # windows move with the day
        if key not in _REBUILT:
            calls = await _load_stored_calls(g["user_id"], g["ghl_location_id"], mongo_client)
            if not calls:
                _REBUILT[key] = None
            else:
                total_leads = None
                cache = g.get("hotprospector_call_cache") or {}
                for v in cache.values():
                    if isinstance(v, dict) and v.get("total_leads") is not None:
                        total_leads = v["total_leads"]
                        break
                _REBUILT[key] = (_compute_daily_call_series(calls),
                                 _compute_call_stats_all_presets(calls, total_leads))
        rebuilt = _REBUILT.get(key)
        if rebuilt is None:
            continue
        rows, presets = rebuilt
        # Only `answered` is re-counted, capped at the stored calls: the call counts stay the ones every page
        # already shows (the stored log can hold a few calls logged after the cache was written).
        by_day = {r["date"]: r.get("answered") or 0 for r in rows}
        if isinstance(g.get("hp_daily_calls"), list):
            g["hp_daily_calls"] = [{**r, "answered": min(r.get("calls") or 0, by_day.get(r.get("date"), 0))}
                                   if isinstance(r, dict) else r for r in g["hp_daily_calls"]]
        cache = g.get("hotprospector_call_cache")
        if isinstance(cache, dict):
            for p in list(cache):
                if p in presets and isinstance(cache[p], dict):
                    cache[p] = {**cache[p], "answered_calls": min(cache[p].get("total_calls") or 0,
                                                                  presets[p].get("answered_calls") or 0)}
        g["answered_rule_rebuilt"] = True
    return groups


async def cache_hp_daily_calls_from_stored(group_id: str, user_id: str, ghl_location_id: str, mongo_client) -> int:
    """
    Recompute hp_daily_calls from already-stored call logs — no HotProspector
    API call. For backfilling groups refreshed before this field existed;
    fetch_and_cache_hp_call_center keeps it current on every live refresh.
    """
    db = mongo_client[DB_NAME]
    calls = await _load_stored_calls(user_id, ghl_location_id, mongo_client)
    rows = _compute_daily_call_series(calls)

    await db["client_groups"].update_many(
        {"user_id": user_id, "ghl_location_id": ghl_location_id},
        {"$set": {"hp_daily_calls": rows, "hp_daily_calls_rule": ANSWERED_RULE}},
    )
    return len(rows)


def _hp_call_source_event_id(call: dict, user_id: str) -> str:
    """
    Stable idempotency key for an HP call. Prefer HP's recordingId; when it
    isn't present (short abandoned calls, transfer legs, older records),
    fall back to a deterministic hash of the call's identifying fields so
    re-runs still dedupe on the (source, source_event_id) unique index.
    """
    rid = call.get("recording_id")
    if rid:
        return f"hp_{rid}"
    parts = [
        str(user_id or ""),
        str(call.get("from_number") or ""),
        str(call.get("to_number") or ""),
        str(call.get("call_time_iso") or call.get("call_time") or ""),
        str(call.get("duration") or ""),
        str(call.get("lead_id") or ""),
    ]
    digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"hp_h_{digest}"


def _hp_lead_number(call: dict):
    """The lead's number on an HP call. On an outbound call from_number is the agency's line."""
    if (call.get("call_status") or "").lower() == "outbound":
        return call.get("to_number") or call.get("from_number") or None
    return call.get("from_number") or call.get("to_number") or None


# HotProspector shows call times in the account's local time with no zone
# ("Oct 27, 2026 1:30 pm"). Read them in the owner's timezone, else this one.
HP_DEFAULT_TIMEZONE = "Europe/London"


def _hp_zone(name):
    try:
        return ZoneInfo(name or HP_DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(HP_DEFAULT_TIMEZONE)


def _hp_started_at(call, zone):
    """The call's start as naive UTC, the way call_logs stores times."""
    dt = _parse_iso_maybe(call.get("call_time_iso") or call.get("call_time"))
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def _parse_iso_maybe(value):
    """Best-effort ISO-8601 string → datetime; returns None on any failure."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


async def _persist_hp_calls_to_call_logs(
    calls,
    *,
    user_id: str,
    location_id: str,
    mongo_client,
):
    """
    Bulk-upsert each normalized HP call into the `call_logs` collection so
    /api/call_logs can serve HP calls the same way it serves GHL webhook
    calls. Dedup key: (source, source_event_id) — matches the existing
    unique index created by services/call_logs_service.create_call_logs_indexes.

    Field mapping — HP normalized call → call_logs schema:
        source          → "hotprospector"
        source_event_id → HP recordingId (or fallback hash — see above)
        contact_id      → matched_lead_id (NULL for unmatched calls; they
                          land under the "Unmatched" pseudo-lead in the UI)
        contact_phone   → the lead's end of the call: to_number on outbound,
                          from_number otherwise (whichever we've got)
        direction       → call_status ("inbound" / "outbound")
        duration_seconds→ duration (already seconds per HP API convention)
        started_at      → call_time_iso read in the owner's timezone, as UTC
        recording_url   → recording_url
        raw_payload     → full normalized call (keeps transfer, group,
                          city, state, speed_to_lead, etc. for debug)

    We $set on every upsert so a re-fetched call refreshes mutable fields
    (transfer often flips post-call). created_at / received_at stay stable
    via $setOnInsert.
    """
    if not calls:
        return

    col = mongo_client[DB_NAME]["call_logs"]
    owner = await mongo_client[DB_NAME]["users"].find_one({"user_id": user_id}, {"timezone": 1})
    zone = _hp_zone((owner or {}).get("timezone"))
    now = datetime.utcnow()
    ops = []

    for c in calls:
        event_id = _hp_call_source_event_id(c, user_id)
        matched = c.get("matched_lead_id")

        doc = {
            "source": "hotprospector",
            "source_event_id": event_id,
            "user_id": user_id,
            "location_id": location_id,
            "contact_id": str(matched) if matched is not None else None,
            "contact_phone": _hp_lead_number(c),
            "contact_email": None,
            "direction": (c.get("call_status") or None),
            "status": None,
            "duration_seconds": int(c.get("duration") or 0),
            "started_at": _hp_started_at(c, zone),
            "ended_at": None,
            "recording_url": c.get("recording_url") or None,
            "raw_payload": c,
            "updated_at": now,
        }

        ops.append(UpdateOne(
            {"source": "hotprospector", "source_event_id": event_id},
            {
                "$set": doc,
                "$setOnInsert": {
                    "created_at": now,
                    "received_at": now,
                    "headers": {},
                },
            },
            upsert=True,
        ))

    # Batch to keep individual bulk_write payloads bounded on large locations.
    BATCH = 1000
    for i in range(0, len(ops), BATCH):
        await col.bulk_write(ops[i:i + BATCH], ordered=False)


# One live refresh per client at a time, and none while hp-tick syncs the
# account: HotProspector's rate limit is per API key, shared by its clients.
HP_LIVE_CLAIM_SECONDS = 120
HP_CRON_CLAIM_MINUTES = 10  # routers/cron.py HP_STALE_CLAIM_MINUTES


async def claim_hp_live_refresh(client_groups, group_id: str, user_id: str, now: datetime) -> bool:
    """True when this request may run the live refresh for the group."""
    cron_running = await client_groups.find_one(
        {"user_id": user_id, "hp_refresh_status": "running",
         "_hp_claimed_at": {"$gte": now - timedelta(minutes=HP_CRON_CLAIM_MINUTES)}},
        {"_id": 1},
    )
    if cron_running:
        return False
    claimed = await client_groups.find_one_and_update(
        {"id": group_id, "$or": [
            {"_hp_live_claimed_at": None},
            {"_hp_live_claimed_at": {"$lt": now - timedelta(seconds=HP_LIVE_CLAIM_SECONDS)}},
        ]},
        {"$set": {"_hp_live_claimed_at": now}},
        projection={"_id": 1},
    )
    return claimed is not None


MAX_INCREMENTAL_LOOKBACK_DAYS = 30  # one HotProspector date window
MIN_HOLE_DAYS = 3  # a weekend is two quiet days; three or more in a row may be a missed sync


def incremental_lookback_days(stored_calls, last_complete, today: date, recent_days: int = 3,
                              cap: int = MAX_INCREMENTAL_LOOKBACK_DAYS) -> int:
    """How many days back an incremental sync must fetch so nothing is left missing.

    The nightly sync used to fetch the last `recent_days` only. When it did not run for longer
    than that (Nov 2026: ten days), the days it missed were never fetched again, and every
    call-centre figure covering them under-counted. So reach back to the last complete sync,
    and to the start of any run of MIN_HOLE_DAYS+ empty days inside the last `cap` days that
    has calls on both sides of it. A client that really made no calls then costs one wider
    request, which returns nothing."""
    days = recent_days
    if isinstance(last_complete, datetime):
        days = max(days, (today - last_complete.date()).days + 1)
    with_calls = sorted({(c.get("call_time_iso") or "")[:10] for c in stored_calls} - {""})
    floor = (today - timedelta(days=cap)).isoformat()
    for earlier, later in zip(with_calls, with_calls[1:]):
        if later < floor:
            continue
        try:
            gap_start = date.fromisoformat(earlier) + timedelta(days=1)
            gap = (date.fromisoformat(later) - gap_start).days
        except ValueError:
            continue
        if gap >= MIN_HOLE_DAYS:
            days = max(days, (today - gap_start).days + 1)
            break
    return max(recent_days, min(days, cap))


async def fetch_and_cache_hp_call_center(
        user_id: str,
        ghl_location_id: str,
        mongo_client,
        integration: HotProspectorIntegration = None,
        location_name: str = None,
        client_group_name: str = None,
        mode: str = "backfill",
        recent_days: int = 3,
        resume: dict | None = None,
        time_budget: float | None = None,
):
    """
    Fetch + cache the full call-center dataset for ONE GHL location: leads
    (SearchByUserInput) matched to their call logs (bulk FetchUserCallLog).

    Leads with no calls are kept with call_logs_count == 0. Persists leads (with
    nested call_logs) to the hotprospector_leads collection and refreshes metrics +
    last_hp_refresh on every client_group pointing at this location, so the
    cache-first endpoint can serve without re-hitting HotProspector.

    `integration` / `location_name` / `client_group_name` may be passed in by the
    cron to skip duplicate credential/token lookups; otherwise they're resolved here.
    This is the single canonical sync path shared by the endpoint and the cron — it
    replaces the old per-lead (N+1) call-log fetch.

    A sync can be cut short — HotProspector rate-limits hard (~5 requests a
    minute per method) — so it is resumable and never destructive:

      * `resume` = {"leads_offset": int, "windows_done": [window keys]} picks up
        a previous partial run: lead pages from that offset, call windows not
        yet done (see HotProspectorIntegration.call_windows).
      * Calls fetched this run are MERGED into the ones already stored, and
        matched against stored leads as well as the ones fetched this run, so a
        partial run adds to the cache and never replaces it with less.
      * `last_hp_refresh` is only stamped when the sync is complete. A partial
        run reports `complete: False` and its `progress` for the next run; it
        used to stamp the client refreshed with half the leads and no calls,
        and nothing retried for 24 hours.
      * `time_budget` (seconds, default 100) stops requesting more before the
        function timeout and saves what it has. A single rate-limited request
        can itself back off for up to HP_MAX_TOTAL_BACKOFF (180s), so the
        budget plus that stays under Vercel's 300s.

    Returns:
        {ghl_location_id, total_leads, total_calls, inbound, outbound, success,
         complete, progress[, error]}
    """
    import time as _time
    budget = time_budget if time_budget is not None else float(os.getenv("HP_SYNC_BUDGET_SECONDS", "100"))
    deadline = _time.monotonic() + budget
    resume = resume or {}
    db = mongo_client[DB_NAME]
    client_groups_collection = db["client_groups"]

    def _fail(error: str):
        return {
            "ghl_location_id": ghl_location_id,
            "total_leads": 0, "total_calls": 0, "inbound": 0, "outbound": 0,
            "success": False, "error": error,
            "complete": False, "progress": dict(resume),
        }

    # Resolve credentials / integration if the caller didn't supply one.
    if integration is None:
        credentials = await get_hotprospector_credentials(user_id, mongo_client)
        if not credentials:
            logger.info(f"No HP credentials for user {user_id}")
            return _fail("not_connected")
        integration = HotProspectorIntegration(
            credentials.get("api_uid"),
            credentials.get("api_key"),
        )

    # Resolve display names if not supplied.
    if location_name is None:
        subaccount_tokens = await get_subaccount_tokens(user_id, mongo_client)
        location_name = subaccount_tokens.get(ghl_location_id, {}).get("name", "Unknown Location")
    if client_group_name is None:
        mapping = await get_client_group_mapping(user_id, mongo_client)
        client_group_name = mapping.get(ghl_location_id)

    # mode="live" is the Sales-Hub request's refresh: the last few days of calls
    # against the stored leads. Re-paging every lead under the rate limit takes
    # minutes, so that stays with the nightly cron.
    live = mode == "live"
    # A resumed run whose earlier runs already walked every lead page goes
    # straight to the call windows (re-fetching the last page cost a rate-limit
    # wait that left no time for them).
    leads_done = bool(resume.get("leads_done"))
    if live:
        # Someone is waiting on the page: a rate limit gives up, not sleeps.
        integration.max_backoff = min(integration.max_backoff, budget)

    # 1. Leads — resuming from where a previous partial run stopped. The save
    #    is an upsert that never deletes, so pages fetched in earlier runs stay.
    if live or leads_done:
        leads_info = {"leads": [], "total_count": None}
    else:
        success, leads_info = await integration.fetch_all_leads_from_ghl_location(
            ghl_location_id, with_meta=True,
            start_offset=int(resume.get("leads_offset") or 0), deadline=deadline,
        )
        if not success:
            logger.warning(f"HP leads fetch failed for {ghl_location_id}: {leads_info}")
            return _fail(leads_info.get("error") if isinstance(leads_info, dict) else "fetch_failed")

    hp_leads = leads_info["leads"]
    total_lead_count = leads_info["total_count"]
    leads_truncated = bool(leads_info.get("truncated"))
    leads_next_offset = leads_info.get("next_offset")
    if leads_truncated:
        logger.warning(
            f"HP leads pagination truncated for {ghl_location_id}: "
            f"got {len(hp_leads)} of {total_lead_count}, next run resumes at {leads_next_offset}."
        )

    fresh_leads = [
        integration.normalize_lead(lead, ghl_location_id, location_name, client_group_name)
        for lead in hp_leads
    ]

    # Every lead stored for this location, with fresh copies replacing stale
    # ones. Calls are matched against all of them: a call for a lead fetched in
    # an earlier run must not fall into "Unmatched calls" because this run's
    # pages happened not to include it.
    db_leads = db["hotprospector_leads"]
    leads_by_id = {}
    stored_leads = {}  # untouched copies, to write only the leads that change
    async for doc in db_leads.find(
        {"user_id": user_id, "ghl_location_id": ghl_location_id}, {"lead_data": 1}
    ):
        lead = doc.get("lead_data") or {}
        if lead.get("id") is not None:
            stored_leads[str(lead["id"])] = copy.deepcopy(lead)
        if lead.get("_is_unmatched_bucket") or lead.get("id") is None:
            continue
        leads_by_id[str(lead["id"])] = lead
    for lead in fresh_leads:
        if lead.get("id") is not None:
            leads_by_id[str(lead["id"])] = lead
    normalized_leads = list(leads_by_id.values())
    if live or leads_done:
        # HotProspector's own count, from the last lead sync.
        group = await client_groups_collection.find_one(
            {"user_id": user_id, "ghl_location_id": ghl_location_id},
            {"hotprospector_cache.metrics.total_leads": 1},
        )
        stored_total = (((group or {}).get("hotprospector_cache") or {}).get("metrics") or {}).get("total_leads")
        # `or`: a resumed run whose last lead page came back empty stored 0.
        total_lead_count = stored_total or len(normalized_leads)

    # 2. Call logs, merged into what is already stored — never replacing it.
    existing = await _load_stored_calls(user_id, ghl_location_id, mongo_client)
    stored_match = {_call_identity(c): c.get("matched_lead_id") for c in existing}
    windows_done = set(resume.get("windows_done") or [])
    if mode in ("incremental", "live"):
        lookback = recent_days
        if not live:  # someone is waiting on a live refresh: it stays at the last few days
            synced = await client_groups_collection.find_one(
                {"user_id": user_id, "ghl_location_id": ghl_location_id}, {"last_hp_refresh": 1})
            lookback = incremental_lookback_days(
                existing, (synced or {}).get("last_hp_refresh"), agency_today(), recent_days)
            if lookback > recent_days:
                logger.info(f"HP incremental for {ghl_location_id}: reaching back {lookback} days to fill a gap")
        rec_ok, recent_raw = await integration.fetch_call_logs_for_location(
            ghl_location_id, lookback_days=lookback, **({"deadline": deadline} if live else {})
        )
        if not rec_ok:
            logger.warning(f"HP incremental call fetch failed for {ghl_location_id}")
        calls_complete = bool(rec_ok)
        fetched_raw = recent_raw or []
    else:
        _ok, fetched_raw, call_meta = await integration.fetch_call_logs_for_location(
            ghl_location_id, skip_windows=windows_done, deadline=deadline, with_meta=True,
        )
        windows_done |= set(call_meta["done"])
        calls_complete = call_meta["complete"]
    fetched_norm = [integration.normalize_user_call_log(raw, location_name) for raw in fetched_raw]
    normalized_calls = _merge_calls(existing, fetched_norm)

    complete = calls_complete and not leads_truncated
    progress = {} if complete else {
        "leads_offset": leads_next_offset if leads_truncated else int(resume.get("leads_offset") or 0),
        "leads_done": not leads_truncated,
        "windows_done": sorted(windows_done),
    }

    # 3. Nest each call under its lead, matched by phone (then email, then leadId).
    #    Leads with no calls keep an empty list. Calls that match no lead are still
    #    counted in the stats below (they just aren't shown per-lead).
    lead_by_key = {}
    for lead in normalized_leads:
        lead["call_logs"] = []
        for raw_phone in (lead.get("phone"), lead.get("mobile")):
            np = normalize_phone(raw_phone)
            if np:
                lead_by_key.setdefault(f"phone:{np}", lead)
        ne = normalize_email(lead.get("email"))
        if ne:
            lead_by_key.setdefault(f"email:{ne}", lead)
        lid = lead.get("id")
        if lid is not None:
            lead_by_key.setdefault(f"lead:{lid}", lead)

    for call in normalized_calls:
        call.pop("matched_lead_id", None)
        match = None
        # Phone match on either leg of the call (the lead's number is one of them).
        for num in (call.get("from_number"), call.get("to_number")):
            np = normalize_phone(num)
            if np and f"phone:{np}" in lead_by_key:
                match = lead_by_key[f"phone:{np}"]
                break
        # leadId fallback when phone didn't resolve.
        if match is None and call.get("lead_id") is not None:
            match = lead_by_key.get(f"lead:{str(call.get('lead_id'))}")
        if match is not None:
            match["call_logs"].append(call)
            call["matched_lead_id"] = match.get("id")

    for lead in normalized_leads:
        lead["call_logs_count"] = len(lead["call_logs"])

    # Write only what changed: new calls, calls now matched to a different
    # lead, and leads whose data or calls differ from what is stored.
    # Re-writing every stored call and lead on each run took clients with
    # thousands of calls past Vercel's 300s, so the run was killed before it
    # saved anything (Nov 2026: The Bodi Genie, Sculpt Clinic).
    def _call_changed(c):
        ident = _call_identity(c)
        return ident not in stored_match or stored_match[ident] != c.get("matched_lead_id")

    def _lead_changed(lead):
        return stored_leads.get(str(lead.get("id"))) != lead

    # 3c. Persist EVERY call (matched or not) as its own document in the
    #     shared call_logs collection. Sales-Hub doesn't consume this yet
    #     (it reads /api/hotprospector/call-center), but /api/call_logs now
    #     serves HP rows for future unification with the GHL webhook feed.
    await _persist_hp_calls_to_call_logs(
        [c for c in normalized_calls if _call_changed(c)],
        user_id=user_id,
        location_id=ghl_location_id,
        mongo_client=mongo_client,
    )

    # 3d. Synthetic "Unmatched calls" pseudo-lead. Every call that didn't
    #     hit a real lead by phone / email / leadId gets bucketed under one
    #     synthetic lead here, so the Sales-Hub "Leads" tab shows them and
    #     the visible call durations reconcile with Overview's Talk Time
    #     card (which sums ALL calls, matched or not). Only added when
    #     there are actually unmatched calls — an all-matched location
    #     stays clean.
    unmatched_calls = [c for c in normalized_calls if not c.get("matched_lead_id")]
    if unmatched_calls:
        unmatched_lead_id = f"__unmatched_{ghl_location_id}__"
        unmatched_lead = {
            "id": unmatched_lead_id,
            # first_name is what Sales-Hub's mapLead reads for the display
            # name (fullName = f"{first_name} {last_name}".trim()), so we
            # put the whole label there and leave last_name blank.
            "first_name": "Unmatched calls",
            "last_name": "",
            "email": None,
            "phone": None,
            "mobile": None,
            "company": None,
            "city": None,
            "state": None,
            "country_code": None,
            "tags": [],
            "ghl_location_id": ghl_location_id,
            "ghl_location_name": location_name,
            "client_name": client_group_name,
            "call_logs": unmatched_calls,
            "call_logs_count": len(unmatched_calls),
            "_is_unmatched_bucket": True,  # marker for future UI polish / filtering
        }
        normalized_leads.append(unmatched_lead)

    # 3b. All-time totals from ALL calls (matched or not).
    total_calls = len(normalized_calls)
    inbound = sum(1 for c in normalized_calls if c.get("call_status") == "inbound")
    outbound = sum(1 for c in normalized_calls if c.get("call_status") == "outbound")
    answered = sum(1 for c in normalized_calls if is_answered(_dur_seconds(c)))
    talk_min = round(sum(_dur_seconds(c) for c in normalized_calls) / 60, 1)

    # 4. Derive per-preset call stats (windowed by call_time) from ALL calls so the
    #    Sales-Hub Overview shows date-filtered KPIs per client — mirrors GHL's
    #    cache_ghl_opp_stats_all_presets (fetch once, bucket every preset).
    call_cache = _compute_call_stats_all_presets(normalized_calls, total_lead_count)
    daily_call_series = _compute_daily_call_series(normalized_calls)

    # 5. Persist leads (with nested call logs) to the cache collection.
    to_save = [l for l in normalized_leads if _lead_changed(l)]
    if to_save:
        await save_hotprospector_leads_to_collection(user_id, ghl_location_id, to_save, mongo_client)

    # 6. Refresh metrics + per-preset call stats + freshness on every
    #    client_group at this location (dot-notation so presets don't clobber).
    set_fields = {
        "hotprospector_cache.ghl_location_id": ghl_location_id,
        "hotprospector_cache.name": location_name,
        "hotprospector_cache.metrics.total_leads": total_lead_count,
        "hotprospector_cache.metrics.total_calls": total_calls,
        "hotprospector_cache.metrics.inbound_count": inbound,
        "hotprospector_cache.metrics.outbound_count": outbound,
        "hotprospector_cache.metrics.answered_calls": answered,
        "hotprospector_cache.metrics.total_talk_min": talk_min,
    }
    # Only a complete sync counts as a refresh. Stamping a partial one made it
    # look done, so hp-tick waited 24 hours and then fetched only recent days.
    # A live refresh has its own stamp: it must not stand in for the nightly one.
    if live:
        if complete:
            set_fields["last_hp_live_refresh"] = datetime.utcnow()
    elif complete:
        set_fields["last_hp_refresh"] = datetime.utcnow()
    for preset, stats in call_cache.items():
        set_fields[f"hotprospector_call_cache.{preset}"] = stats
    set_fields["hotprospector_call_cache.updated_at"] = datetime.utcnow().isoformat()
    set_fields["hp_daily_calls"] = daily_call_series
    set_fields["hp_daily_calls_rule"] = ANSWERED_RULE
    set_fields["hotprospector_call_cache.answered_rule"] = ANSWERED_RULE

    await client_groups_collection.update_many(
        {"user_id": user_id, "ghl_location_id": ghl_location_id},
        {"$set": set_fields},
    )

    logger.info(
        f"HP call-center cached for {ghl_location_id}: "
        f"{total_lead_count} leads ({len(normalized_leads)} on page), "
        f"{total_calls} calls (in={inbound}, out={outbound})"
    )
    return {
        "ghl_location_id": ghl_location_id,
        "total_leads": total_lead_count,
        "total_calls": total_calls,
        "inbound": inbound,
        "outbound": outbound,
        "success": True,
        "complete": complete,
        "progress": progress,
    }
