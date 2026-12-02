"""
routers/client_groups.py
------------------------
Client group CRUD and related endpoints extracted from main.py.
"""

import asyncio
import logging
import os
import time
import re
from collections import Counter
from datetime import date as _date, datetime, timedelta
from core.constants import agency_today
from typing import Optional, List
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response

from core.database import DB_NAME
from core.constants import META_CACHE_PRESETS, PRESET_ALIAS, GHL_PRESET_DATE_RANGE, ghl_date_bounds
from core.models import ClientGroupRequest, MetaCampaignsRequest, RenameClientRequest
from core.utils import mongo_to_dict, get_result_value, iso_day_end, iso_day_range
from dependencies import get_current_user, get_mongo_client
from billing_middleware import check_client_limit

# Integration imports
from integrations.gohighlevel import (
    ghl_integration,
    ensure_fresh_agency_token,
    get_subaccount_tokens,
    save_subaccount_token,
    fetch_location_details,
    get_contact_count_from_ghl,
)
from integrations.facebook_utils.facebook import get_facebook_token
from integrations.facebook_utils.facebook_leads import (
    fetch_and_cache_facebook_leads_FIXED,
)
from integrations.facebook_utils.facebook_campaigns import (
    fetch_and_cache_campaign_insights,
)
from integrations.facebook_utils.facebook_adsets import (
    fetch_and_cache_adset_insights,
)
from integrations.facebook_utils.facebook_ads import (
    fetch_and_cache_ad_insights,
)
from integrations.facebook_utils.facebook_optimized import (
    fetch_all_accounts_parallel,
)
from integrations.hotprospector import (
    get_hotprospector_credentials,
    get_hotprospector_leads_from_collection,
    save_hotprospector_leads_to_collection,
    HotProspectorIntegration,
)
# The one spelling of "this client has no call centre". Imported rather than
# repeated so the writer here and the reader in call_logs.py cannot drift —
# a second spelling would silently re-enable everything this value turns off.
from routers.call_logs import NO_CALL_CENTRE
from services import ad_thumbs
from services.call_centre import has_call_centre

# Service imports
from services.meta_service import (
    get_facebook_data,
    save_facebook_data,
    fetch_meta_data_for_group,
    fetch_meta_all_presets_for_group,
    update_preset_lead_counts,
)
from services.ghl_service import (
    fetch_and_cache_ghl_data_optimized,
    get_ghl_contacts_sorted,
    get_tag_metrics_from_cache,
)
from services.ad_leads import fetch_ad_leads, opp_rollup
from services import client_rename as client_rename_svc
from services import client_refresh as refresh_svc
from services import client_targets as client_targets_service
from services import lead_collection as lead_collection_service
from services.contact_classifier import classify_contact_type
from services.ghl_pipelines import ordered_pipelines
from services.facebook_cache_shape import read_preset
# Called through the module so tests can swap the live Graph listing.
from services import meta_campaign_scope as meta_scope_svc

logger = logging.getLogger(__name__)

router = APIRouter()

# Health is derived weekly from the client's monthly closes goal — see
# services/client_health.py for the rule and jobs/health_jobs.py for the pass
# that writes it. There is deliberately no endpoint to set it by hand: the
# Monday run would overwrite any such value, leaving two sources of truth that
# silently disagree. A client the pass has never reached reads as Healthy.
CLIENT_HEALTH_VALUES = ("Healthy", "Warning", "Critical")
DEFAULT_CLIENT_HEALTH = "Healthy"


# ---------------------------------------------------------------------------
# GET /api/client-groups/daily
# ---------------------------------------------------------------------------
#
# Registered ahead of /api/client-groups/{group_id} below, or "daily" would be
# read as a group id.


def _client_counts(groups: list) -> dict:
    from services.call_centre import CLIENT_COUNTS_NOTE, client_counts
    return {**client_counts(groups), "note": CLIENT_COUNTS_NOTE}


def _fresh_call_stats(call_cache: dict, stats: dict, daily_calls, preset: str) -> dict:
    """The preset's call stats, rebuilt from the per-day rows when the cache was not computed today (its
    rolling windows are then the wrong days). leads_with_calls is a distinct count the day rows cannot sum, so
    a rebuilt bucket carries None for it."""
    from datetime import date as _d
    from core.constants import ghl_date_bounds
    from core.constants import stamp_local_day
    stamp = stamp_local_day((call_cache or {}).get("updated_at"))
    if not stats or not stamp or stamp == agency_today().isoformat() or not isinstance(daily_calls, list):
        return stats
    since, until = ghl_date_bounds(preset)
    lo, hi = since or "", until or "9999-12-31"
    rows = [r for r in daily_calls if isinstance(r, dict) and lo <= (r.get("date") or "") <= hi]
    total = sum(r.get("calls") or 0 for r in rows)
    return {**stats, "total_calls": total,
            "inbound_count": sum(r.get("inbound") or 0 for r in rows),
            "outbound_count": sum(r.get("outbound") or 0 for r in rows),
            "transfers": sum(r.get("transfers") or 0 for r in rows),
            "answered_calls": sum(r.get("answered") or 0 for r in rows),
            "total_talk_min": round(sum((r.get("talk_time") or r.get("talk_min") or 0) for r in rows), 1),
            "leads_with_calls": None, "stale_cache_rebuilt": True}

@router.get("/api/client-groups/daily")
async def get_client_groups_daily(current_user: str = Depends(get_current_user)):
    """
    The per-day series, on their own.

    These are the trend lines four hubs chart — `gohighlevel.daily_leads`,
    `facebook.daily_spend`, `hotprospector.daily_calls` — and they were the
    majority of what /api/client-groups sent: 57% of the response on a measured
    account, against 2% for the Meta metrics the KPI tiles actually read first.
    Every tile on those pages therefore waited on hundreds of kilobytes of
    history before it could show a number.

    Splitting them off lets a hub ask for its figures and its history at the
    same time and paint whichever lands first. Nothing is aggregated here that
    wasn't before — the caller merges these back onto the groups and the
    existing arithmetic runs unchanged.

    No date_preset. The series are stored whole and served whole (each row is a
    day; how many rows exist is a retention question, not a query one), so the
    answer is the same for every window. Leaving the parameter off means moving
    the date picker doesn't refetch them at all.
    """
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]

        groups = await db["client_groups"].find(
            {"user_id": current_user},
            {"_id": 0, "id": 1, "ghl_daily_leads": 1, "meta_daily_spend": 1, "hp_daily_calls": 1,
             "hp_daily_calls_rule": 1, "ghl_location_id": 1, "user_id": 1, "call_log_provider": 1},
        ).to_list(None)
        from services.hp_service import apply_answered_rule
        await apply_answered_rule(groups, mongo_client)   # QA3 W13

    def rows(value):
        # Same tolerance the main endpoint applies: anything that isn't a list
        # is absent rather than empty, so a chart can tell "no data yet" from
        # "no activity" instead of drawing a confident flat zero.
        return value if isinstance(value, list) else None

    series = {
        group["id"]: {
            "daily_leads": rows(group.get("ghl_daily_leads")),
            "daily_spend": rows(group.get("meta_daily_spend")),
            # A client set to "no call centre" serves no call rows (QA3 W12: Lizzie Jayne's row showed 9 calls
            # from rows left by an earlier sync); call_centre says so for the row.
            "daily_calls": rows(group.get("hp_daily_calls")) if has_call_centre(group) else None,
            "call_centre": "linked" if has_call_centre(group) else "not_linked",
        }
        for group in groups
        if group.get("id")
    }

    return {"series": series}


# ---------------------------------------------------------------------------
# GET /api/client-groups
# ---------------------------------------------------------------------------

# A bucket may trail the window by a day (an account in a timezone behind the agency's, between midnight and the next
# refresh) without being blanked; further behind is a client whose Meta refresh stopped.
STALE_META_GRACE_DAYS = 1


def _stale_meta_window(group: dict, preset_key: str, want: tuple) -> dict | None:
    """{covers: {start, end}, last_synced, reason} when the client's cached `preset_key` bucket covers dates
    that end more than STALE_META_GRACE_DAYS before the window asked for, else None.

    The dashboard served whatever the bucket last held under the window's heading: a client whose Meta
    connection expired on 21 Nov showed 14-20 Nov as "last 7 days" on 2 Dec. All-time windows are never stale."""
    from core.constants import bucket_window, meta_written_at
    if not want or not want[0] or not want[1]:
        return None
    w = bucket_window(group, preset_key)
    if not w or not w.get("end"):
        return None
    try:
        lag = (_date.fromisoformat(str(want[1])[:10]) - _date.fromisoformat(str(w["end"])[:10])).days
    except ValueError:
        return None
    if lag <= STALE_META_GRACE_DAYS:
        return None
    synced = meta_written_at(group)
    return {
        "covers": {"start": w.get("start"), "end": w["end"]},
        "last_synced": synced.isoformat() if isinstance(synced, datetime) else synced,
        "reason": "meta_token_expired" if group.get("meta_token_error") else "not_refreshed",
    }


def _call_centre_meta(groups: list, preset) -> dict:
    """clients_with_call_centre, clients_with_calls, clients_no_call_centre and not_counted for the preset's
    window, from hp_tools.call_centre_counts: the function get_call_center_stats returns them from (QA5 B1)."""
    from ai.tools.hp_tools import call_centre_counts, call_window
    try:
        return call_centre_counts(groups, *call_window(preset))
    except Exception:
        logger.warning("call-centre counts failed", exc_info=True)
        return {"not_counted": []}


def _agency_totals_meta(groups: list, preset) -> dict:
    """The agency's spend and leads for the preset with where the leads come from (leads_source "meta": Meta's
    results), by get_account_summary's rules, so Agency Ops' Bird's Eye states chat's numbers (QA5 B5)."""
    from ai.tools.summary_tools import agency_window_totals
    try:
        return agency_window_totals(groups, preset)
    except Exception:
        logger.warning("agency totals failed", exc_info=True)
        return {}


def _not_counted_meta(groups: list, preset) -> list:
    """hp_tools.not_counted for the preset's window, from the docs this request read."""
    from ai.tools.hp_tools import not_counted_rows
    from core.constants import ghl_date_bounds
    try:
        since, until = ghl_date_bounds(preset) if preset else (None, None)
        return not_counted_rows(groups, since, until)
    except Exception:
        return []


def _account_days() -> dict:
    """{account_today, account_yesterday, account_timezone}: the day every preset window counts from, in the
    agency's timezone (QA4 F1: Bird's Eye used the browser's date, so at 00:50 EET its "last 7 days" ran 23-29 Nov,
    a partial today included, while the tools served 22-28 Nov). last_Nd ends on account_yesterday."""
    from core.constants import AGENCY_TZ, agency_today
    from datetime import timedelta as _td
    today = agency_today()
    return {"account_today": today.isoformat(), "account_yesterday": (today - _td(days=1)).isoformat(),
            "account_timezone": AGENCY_TZ}


@router.get("/api/client-groups")
async def get_client_groups(
    date_preset: Optional[str] = "maximum",
    include_daily: bool = True,
    current_user: str = Depends(get_current_user),
):
    """
    Return all client groups for the current user.

    include_daily  serve the per-day series (`gohighlevel.daily_leads`,
                   `facebook.daily_spend`, `hotprospector.daily_calls`).

                   Defaults to TRUE, and deliberately so. Only the hubs that
                   draw trend charts read these — 6.38 MB across 67 groups, of
                   which the Clients page alone carried 3.79 MB of lead history
                   it never plots — so the saving comes from callers opting
                   OUT, not from callers having to know to opt in.

                   Defaulting it off was a mistake, shipped and reverted: any
                   caller unaware of the parameter silently lost its data. A
                   stale bundle, a cached page, a direct API consumer or the AI
                   tools would all render zeros with no error, which is exactly
                   what happened — the Lead Hub tiles read 0 while its own
                   table, served by a different endpoint, read 1,459.

                   A new parameter must not change what existing callers get.
                   Opting out costs a caller nothing worse than a larger
                   payload; opting in wrongly costs it correctness.

    Meta metrics  -> served from facebook_cache.<preset_key> sub-document.
    GHL contacts  -> total_contacts always lifetime (from gohighlevel_cache);
                     new_contacts aggregated live from ghl_contacts filtered
                     by contact_data.dateAdded for the requested window.
    GHL funnel    -> metrics.funnel is the cohort funnel for the requested
                     preset (leads/in_crm/called/closes for the contacts
                     created in that window), read from ghl_funnel_cache.
                     None when that preset has not been cached yet — there is
                     deliberately no lifetime fallback, see below.

    Accepted date_preset values:
        maximum (default) | today | yesterday | this_week | this_week_mon_today |
        this_week_sun_today | last_3d | last_7d | last_14d | last_28d | last_30d |
        last_90d | this_month | last_month | this_quarter | last_quarter |
        this_year | last_year
    """
    async with get_mongo_client() as mongo_client:
        try:
            start_time = time.time()

            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            # Resolve alias -> canonical cache key
            resolved_preset = PRESET_ALIAS.get(date_preset or "maximum", "maximum")

            # -- GHL: compute ISO date bounds for the window --
            ghl_start, ghl_end = ghl_date_bounds(resolved_preset)
            is_all_time = ghl_start is None

            # -- GHL: aggregate new_contacts + windowed tag_breakdown --
            ghl_windowed: dict = {}
            if not is_all_time:
                contacts_col = db["ghl_contacts"]
                # Two-stage aggregation: count contacts, then unwind tags in Mongo
                # Bounds come from ghl_date_bounds, not from the caller, so a
                # ValueError here would be our bug rather than bad input — let
                # it surface instead of quietly filtering on nonsense.
                ghl_date_match = {
                    "user_id": current_user,
                    "contact_data.dateAdded": iso_day_range(ghl_start, ghl_end),
                }
                # Counts only. The tag breakdown used to be the other half of a
                # $facet here, and its $unwind forced a FETCH of every contact
                # in the window — 180,106 documents, 1,530 ms, on every page
                # load. It is precomputed per preset now
                # (services/ghl_tag_cache.py) and read below.
                pipeline = [
                    {"$match": ghl_date_match},
                    {"$group": {
                        "_id": "$client_group_id",
                        "new_contacts": {"$sum": 1},
                    }},
                ]
                for row in await contacts_col.aggregate(pipeline).to_list(None):
                    ghl_windowed[row["_id"]] = {
                        "new_contacts": row["new_contacts"],
                        "tag_breakdown": {},
                    }

                # Tag columns, from the cache. A group with no cached row is a
                # group that has not been refreshed since the cache was added —
                # it renders empty tag columns rather than blocking the page.
                from services.ghl_tag_cache import get_tag_breakdowns
                for group_id, tags in (
                    await get_tag_breakdowns(current_user, resolved_preset, mongo_client)
                ).items():
                    if group_id not in ghl_windowed:
                        ghl_windowed[group_id] = {"new_contacts": 0, "tag_breakdown": {}}
                    ghl_windowed[group_id]["tag_breakdown"] = tags
                    # NOTE: Opportunity stats are now read from ghl_opp_cache (per-preset),
                    # no longer aggregated live from contact_data.opportunities

            # -- Fetch groups from DB --
            # Only project the specific preset bucket requested, not all 13
            fb_projection = {
                # Split shape: entity identity once, plus this preset's metrics.
                # Projecting only the requested preset is the whole point —
                # pulling all thirteen was most of the 13.5 MB this endpoint
                # used to return.
                "facebook_cache.entities": 1,
                f"facebook_cache.presets.{resolved_preset}": 1,
                # Legacy bucket, for groups not yet refreshed since the split.
                f"facebook_cache.{resolved_preset}": 1,
                # The ads behind each client's derived CPL band (cpl_target below); already
                # projected whole when last_30d is the window (a sub-path would collide).
                **({"facebook_cache.presets.last_30d.ads": 1, "facebook_cache.last_30d.ads": 1}
                   if resolved_preset != "last_30d" else {}),
                "facebook_cache.ad_account_id": 1,
                "facebook_cache.name": 1,
                "facebook_cache.currency": 1,
                "facebook_cache.original_currency": 1,
                "facebook_cache.total_leads": 1,
                "facebook_cache.lead_source": 1,
                "facebook_cache.metrics": 1,
                # facebook_cache.campaigns/.adsets/.ads are deliberately NOT
                # projected. They are the flat all-time copies kept for
                # backward compatibility, and the only path that read them was
                # the no-cached-window fallback — which served a lifetime
                # campaign list under whatever window was asked for. Measured
                # on this user: 4.25 MB of a 17.90 MB response, for data no
                # correct branch uses.
            }
            client_groups = await client_groups_collection.find(
                {"user_id": current_user},
                {
                    "_id": 1, "id": 1, "name": 1,
                    "ghl_location_id": 1, "meta_ad_account_id": 1,
                    # Which dialler — if any — backs this client's call
                    # figures. "none" means they told us at onboarding that
                    # they don't call their leads, and every call-centre
                    # number on the Sales Hub and the Portfolio Dashboard
                    # renders as unavailable rather than as a real-looking 0.
                    # Projected here because that decision is per client and
                    # every one of those screens reads this list.
                    "call_log_provider": 1,
                    # Campaign scoping on a shared Meta ad account. The cached
                    # account campaign list feeds meta_scope and is dropped
                    # from the payload below.
                    "meta_campaign_ids": 1, "meta_account_campaigns": 1,
                    "ad_account_currency": 1, "notes": 1,
                    "created_at": 1, "updated_at": 1,
                    "gohighlevel_cache": 1,
                    f"ghl_opp_cache.{resolved_preset}": 1,
                    "ghl_opp_cache.maximum": 1,
                    f"ghl_funnel_cache.{resolved_preset}": 1,
                    # Per-day series, only when the caller charts them. meta_daily_spend is read either way:
                    # the agency totals rebuild a stale preset bucket from it (QA5 B5); it is only served when
                    # include_daily.
                    **({"ghl_daily_leads": 1,
                        "hp_daily_calls": 1} if include_daily else {}),
                    "meta_daily_spend": 1, "meta_daily_spend_updated_at": 1,
                    "ad_account_timezone": 1, "last_meta_static_refresh": 1,
                    **fb_projection,
                    "hotprospector_cache": 1,
                    f"hotprospector_call_cache.{resolved_preset}": 1,
                    "hotprospector_call_cache.maximum": 1,
                    "hotprospector_call_cache.updated_at": 1,
                    # Read to rebuild a stale preset bucket (see _fresh_call_stats);
                    # served only when the caller asked for the daily series.
                    "hp_daily_calls": 1,
                    "last_ghl_refresh": 1, "last_meta_refresh": 1, "last_hp_refresh": 1,
                    # With meta_daily_spend_updated_at, when the Meta buckets were really written (meta_written_at).
                    "last_meta_success": 1, "meta_refresh_status": 1,
                    "status": 1,
                    "meta_token_error": 1,
                    "client_status": 1,
                    "health": 1,
                    "health_detail": 1,
                    # The Client Detail goals strip measures actuals against
                    # these, and health is derived from monthly_wins.
                    "targets": 1,
                },
            ).to_list(None)

            if not client_groups:
                return {
                    "client_groups": [],
                    "meta": {
                        "total_groups": 0,
                        "total_ghl_locations": 0,
                        "total_meta_ad_accounts": 0,
                        "total_hotprospector_enabled": 0,
                        **_account_days(),
                        "clients_with_call_centre": 0, "clients_with_calls": 0, "clients_no_call_centre": 0,
                        "not_counted": [],
                    },
                    "message": "No client groups found",
                }

            # Call caches written before the answered rule are rebuilt from the call log (QA3 W13).
            from services.hp_service import apply_answered_rule
            await apply_answered_rule(client_groups, mongo_client)

            # Siblings per Meta ad account, from the groups already loaded —
            # one pass here instead of a query per group.
            groups_by_account: dict = {}
            for g in client_groups:
                if g.get("meta_ad_account_id"):
                    groups_by_account.setdefault(g["meta_ad_account_id"], []).append(g)

            # The CPL target each client is judged against, resolved the way the chat resolves it (QA2 D3): its
            # own target, else its derived band. A stored target equal to the agency's default for new clients
            # says nothing about the client (a £50 default against £4 leads made every client "under").
            from services import cpl_targets as _cpl
            agency_default_cpl = await _cpl.agency_default_cpl(db, current_user)
            # Whether the agency default itself is implausible across the clients (W10), from the same bands.
            _default_check = _cpl.default_check(agency_default_cpl, [_cpl.band_for_group(g) for g in client_groups
                                                                     if g.get("client_status") != "Inactive"])

            # The dates this window covers, as the agency totals read them, for the stale-bucket check.
            from ai.tools.summary_tools import _window_for
            want_window = _window_for(resolved_preset)

            result = []
            for group in client_groups:
                group_data = mongo_to_dict(group)
                _res = _cpl.resolve((group.get("targets") or {}).get("cpl"), agency_default_cpl,
                                    _cpl.band_for_group(group))
                group_data["cpl_target"] = _cpl.api_target(_res, _default_check)
                group_data["meta_campaign_ids"] = group.get("meta_campaign_ids")
                group_data["meta_scope"] = meta_scope_svc.scope_summary(group, [
                    g for g in groups_by_account.get(group.get("meta_ad_account_id"), [])
                    if g.get("id") != group.get("id")
                ])
                group_data.pop("meta_account_campaigns", None)
                # Health is manually set and most clients have never had one
                # chosen, so resolve the default here rather than leaving every
                # consumer to invent its own fallback.
                group_data["health"] = group_data.get("health") or DEFAULT_CLIENT_HEALTH
                gid = group_data.get("id") or ""

                # -- GHL: merge lifetime cache + windowed counts + preset opp stats --
                ghl_cache = group.get("gohighlevel_cache") or {}
                ghl_opp_cache = group.get("ghl_opp_cache") or {}
                legacy_stats = (ghl_cache.get("metrics") or {}).get("opportunity_stats") or {}

                # Pick the per-preset stats. A zero-activity preset is a legitimate
                # result (means "no won/lost/open events in this window") and must
                # be used as-is rather than falling back to lifetime. Only fall
                # back if the preset is genuinely missing from the cache.
                preset_stats = ghl_opp_cache.get(resolved_preset)
                if isinstance(preset_stats, dict):
                    preset_opp = preset_stats
                elif isinstance(ghl_opp_cache.get("maximum"), dict):
                    # Preset missing — use lifetime snapshot as backup
                    preset_opp = ghl_opp_cache["maximum"]
                else:
                    # No per-preset cache at all — fall back to legacy (pre-migration) data
                    preset_opp = legacy_stats

                # The cohort funnel deliberately has NO lifetime fallback. Every
                # other cache here quietly serves "maximum" when the requested
                # preset is missing, which is how the dashboard funnel ended up
                # showing all-time call counts beside a windowed lead count. An
                # absent preset is reported as absent so the UI can say so.
                preset_funnel = (group.get("ghl_funnel_cache") or {}).get(resolved_preset)
                if not isinstance(preset_funnel, dict):
                    preset_funnel = None

                # Daily new-lead counts for the Leads page chart — whole
                # retained window, same reasoning as Meta's daily_spend: a
                # few hundred small rows, served once so the chart doesn't
                # need a second request when the range changes.
                daily_leads = group.get("ghl_daily_leads")
                if not isinstance(daily_leads, list):
                    daily_leads = None

                if is_all_time:
                    ghl_cache_copy = {**ghl_cache}
                    metrics = ghl_cache_copy.get("metrics") or {}
                    if preset_opp:
                        metrics = {**metrics, "opportunity_stats": preset_opp}
                    ghl_cache_copy["metrics"] = {**metrics, "funnel": preset_funnel}
                    ghl_cache_copy["daily_leads"] = daily_leads
                    group_data["gohighlevel"] = ghl_cache_copy
                else:
                    windowed = ghl_windowed.get(gid, {})
                    cached_metrics = ghl_cache.get("metrics") or {}
                    group_data["gohighlevel"] = {
                        **ghl_cache,
                        "metrics": {
                            **cached_metrics,
                            "total_contacts": windowed.get("new_contacts", 0),
                            "tag_breakdown": windowed.get("tag_breakdown", {}),
                            "opportunity_stats": preset_opp,
                            "funnel": preset_funnel,
                            "lifetime_total_contacts": cached_metrics.get("total_contacts", 0),
                        },
                        "daily_leads": daily_leads,
                    }

                # -- HP cache + per-preset windowed call stats (Sales-Hub Overview) --
                hp_cache = group.get("hotprospector_cache", {}) or {}
                hp_call_cache = group.get("hotprospector_call_cache") or {}
                hp_preset_stats = hp_call_cache.get(resolved_preset)
                if not isinstance(hp_preset_stats, dict):
                    hp_preset_stats = (
                        hp_call_cache.get("maximum")
                        if isinstance(hp_call_cache.get("maximum"), dict)
                        else {}
                    )
                # Daily call series for the Sales-Hub trend chart — whole
                # retained window, sliced client-side to the selected range.
                # See hp_service.py's _compute_daily_call_series.
                daily_calls = group.get("hp_daily_calls")
                if not isinstance(daily_calls, list):
                    daily_calls = None

                # One window rule (QA round 2, C2): a preset bucket is only right on the
                # day it was computed, so a stale one is rebuilt from the per-day rows
                # the trend chart slices (its distinct lead count cannot be summed from
                # days and is withheld). A client set to "no call centre" serves no call
                # data at all: its caches stop updating and read as a frozen week
                # (Lizzie Jayne's: 93 leads called from 23 Nov beside 9 calls).
                hp_preset_stats = _fresh_call_stats(hp_call_cache, hp_preset_stats, daily_calls, resolved_preset)
                if not include_daily:
                    daily_calls = None
                if not has_call_centre(group):
                    hp_cache, hp_preset_stats, daily_calls = {}, {}, None

                group_data["hotprospector"] = {
                    **hp_cache,
                    "call_stats": hp_preset_stats,
                    "daily_calls": daily_calls,
                }
                # QA3 W12: an explicit state, so a row says "no call centre linked" rather than 0 leads.
                group_data["call_centre"] = ({"linked": True, "state": "linked", "label": None}
                                             if has_call_centre(group) else
                                             {"linked": False, "state": "not_linked",
                                              "label": "No call centre linked"})

                # -- Meta: read preset sub-document --
                facebook_cache = group.get("facebook_cache") or {}
                # Prefers facebook_cache.entities + .presets.<key> and falls
                # back to the legacy per-preset bucket, so a group that has not
                # refreshed since the split still serves. The rehydrated shape
                # is identical either way — this is a storage change, and the
                # response must not move.
                preset_doc = read_preset(facebook_cache, resolved_preset)
                # A bucket from before the client's Meta refresh stopped is not this window's data: serve
                # the empty shape with what it does cover, never its rows under this heading.
                meta_stale = _stale_meta_window(group, resolved_preset, want_window)
                if meta_stale:
                    preset_doc = None

                # Measured per-day spend for the whole retained window. The
                # caller slices it to the selected range — it is a few hundred
                # small entries, and serving it whole means the chart does not
                # need a second request when the range changes.
                daily_spend = group.get("meta_daily_spend")
                if not isinstance(daily_spend, list) or not include_daily:
                    daily_spend = None

                if preset_doc and isinstance(preset_doc, dict):
                    group_data["facebook"] = {
                        "ad_account_id": facebook_cache.get("ad_account_id", group.get("meta_ad_account_id", "")),
                        "name": facebook_cache.get("name", ""),
                        "currency": facebook_cache.get("currency", ""),
                        "total_leads": facebook_cache.get("total_leads", 0),
                        # Which source those leads came from — instant forms,
                        # GoHighLevel's own ad attribution, both, or nothing.
                        # The tables label the count rather than implying every
                        # lead is a form submission with a contact behind it.
                        "lead_source": facebook_cache.get("lead_source", "none"),
                        "campaigns": preset_doc.get("campaigns", []),
                        "adsets": preset_doc.get("adsets", []),
                        "ads": ad_thumbs.with_proxy(group["id"], preset_doc.get("ads", [])),
                        "metrics": preset_doc.get("metrics", {}),
                        "date_preset": resolved_preset,
                        "daily_spend": daily_spend,
                    }
                else:
                    # No cached data for this window. Build the same shape with
                    # empty entity lists rather than spreading the raw cache:
                    # that used to fall back to facebook_cache's flat
                    # campaigns/adsets/ads, which are the *all-time* copies, so
                    # a group with nothing in the last 30 days was served its
                    # lifetime campaign list under a 30-day heading. Spreading
                    # the cache would now also leak the `entities` and `presets`
                    # sub-documents, which no consumer understands.
                    group_data["facebook"] = {
                        "ad_account_id": facebook_cache.get("ad_account_id", group.get("meta_ad_account_id", "")),
                        "name": facebook_cache.get("name", ""),
                        "currency": facebook_cache.get("currency", ""),
                        "total_leads": facebook_cache.get("total_leads", 0),
                        "lead_source": facebook_cache.get("lead_source", "none"),
                        "campaigns": [],
                        "adsets": [],
                        "ads": [],
                        "metrics": {},
                        "date_preset": resolved_preset,
                        "daily_spend": daily_spend,
                        # Set when the cached rows were dropped for covering older dates.
                        "stale": meta_stale,
                    }

                group_data.pop("meta_daily_spend", None)
                # Read for the agency totals only (QA5 B5); the response stays as it was.
                for k in ("meta_daily_spend_updated_at", "ad_account_timezone", "last_meta_static_refresh",
                          "last_meta_success", "meta_refresh_status"):
                    group_data.pop(k, None)
                group_data.pop("ghl_daily_leads", None)
                group_data.pop("hp_daily_calls", None)

                group_data.pop("gohighlevel_cache", None)
                group_data.pop("facebook_cache", None)
                group_data.pop("hotprospector_cache", None)
                group_data.pop("ghl_opp_cache", None)
                group_data.pop("ghl_funnel_cache", None)

                result.append(group_data)

            elapsed = time.time() - start_time
            logger.info(
                f"Served {len(result)} client groups "
                f"[preset={resolved_preset}] in {elapsed:.3f}s"
            )

            return {
                "client_groups": result,
                "meta": {
                    "total_groups": len(result),
                    "date_preset": resolved_preset,
                    "is_all_time": is_all_time,
                    "total_ghl_locations": sum(1 for g in result if g.get("gohighlevel", {}).get("location_id")),
                    "total_meta_ad_accounts": sum(1 for g in result if g.get("facebook", {}).get("ad_account_id")),
                    "total_hotprospector_enabled": sum(
                        1 for g in result
                        if g.get("hotprospector", {}).get("metrics", {}).get("total_leads", 0) > 0
                    ),
                    # One set of client counts for every surface (QA3 W5).
                    "client_counts": _client_counts(client_groups),
                    # The backend's day, so the frontend's preset windows match the tools' (QA4 F1).
                    **_account_days(),
                    # The call-centre client counts and the clients the agency call totals leave out, with
                    # their calls and why, from the function get_call_center_stats uses (QA4 F2/F3, QA5 B1).
                    **_call_centre_meta(client_groups, resolved_preset),
                    # Spend and leads for the window, labelled, from get_account_summary's rules (QA5 B5).
                    **_agency_totals_meta(client_groups, resolved_preset),
                },
                "message": f"Successfully fetched {len(result)} client groups from cache",
            }

        except Exception as e:
            logger.error(
                f"Error fetching client groups for user {current_user}: {str(e)}",
                exc_info=True,
            )
            raise HTTPException(
                status_code=500,
                detail=f"Failed to fetch client groups: {str(e)}",
            )


# ---------------------------------------------------------------------------
# POST /api/client-groups
# ---------------------------------------------------------------------------

async def _initial_client_data_load(
    group_id: str,
    user_id: str,
    ghl_location_id: str | None,
    meta_ad_account_id: str | None,
    ad_account_currency: str | None,
    name: str,
) -> None:
    """
    First pull of a new client's GHL and Meta data, after the response has gone.

    This used to run inside the create request. On a real client the GHL full
    load takes over a minute — 3,247 contacts took seventy seconds — which is
    long enough for a browser or proxy to time out. The request would be
    cancelled mid-load and the group left at "creating" forever, with its data
    arriving underneath it moments later. Two separate commits went into making
    that failure survivable before it was worth admitting that a multi-minute
    job simply does not belong in an HTTP request. Bulk import has always done
    this in the background.

    Opens its own Mongo client: the request-scoped one is closed by the time
    this runs.

    Both fetches are best-effort. On failure last_ghl_refresh and
    last_meta_refresh stay None, which the cron ticks read as maximally stale,
    so the group is picked up within the minute either way.

    The GHL load claims the group first. A new group has no last_ghl_refresh,
    which is exactly what the every-minute ghl-tick treats as maximally stale,
    so without a claim the tick starts a *second* FULL LOAD of the same location
    seconds after this one begins — and the two loads' prunes delete each
    other's contacts. That is how Aura lost 1,500 of 3,247.
    """
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        if ghl_location_id:
            try:
                await db.client_groups.update_one(
                    {"id": group_id},
                    {"$set": {
                        "ghl_refresh_status": "running",
                        "_ghl_claimed_at": datetime.utcnow(),
                    }},
                )
                await fetch_and_cache_ghl_data_optimized(
                    group_id, ghl_location_id, user_id, mongo_client,
                    is_initial_load=True,
                )
                await db.client_groups.update_one(
                    {"id": group_id},
                    {"$set": {
                        "ghl_refresh_status": "complete",
                        "last_ghl_refresh": datetime.utcnow(),
                    },
                     "$unset": {"_ghl_claimed_at": "", "ghl_refresh_error": ""}},
                )
            except Exception as e:
                logger.error(
                    "Initial GHL load failed for %s (%s) — the cron will retry: %s",
                    group_id, name, e, exc_info=True,
                )
                # Release the claim so the retry can happen within the minute
                # rather than waiting out the stale window.
                await db.client_groups.update_one(
                    {"id": group_id},
                    {"$set": {"ghl_refresh_status": "error"},
                     "$unset": {"_ghl_claimed_at": ""}},
                )

        if meta_ad_account_id:
            from services.meta_refresh_manager import start_refresh

            try:
                await start_refresh(
                    group_id, user_id,
                    {
                        "meta_ad_account_id": meta_ad_account_id,
                        "ad_account_currency": ad_account_currency,
                        "name": name,
                    },
                    mongo_client,
                )
            except Exception as e:
                logger.error(
                    "Initial Meta refresh failed to start for %s (%s) — the cron will retry: %s",
                    group_id, name, e, exc_info=True,
                )


async def _live_account_campaigns(user_id: str, ad_account_id: str, mongo_client) -> list:
    """The account's campaigns straight from Graph, or an HTTP error."""
    token = await get_facebook_token(user_id, mongo_client)
    if not token or not token.get("access_token"):
        raise HTTPException(
            status_code=400,
            detail="No Meta token available. Please connect Meta in Settings.",
        )
    campaigns = await meta_scope_svc.fetch_account_campaigns(ad_account_id, token["access_token"])
    if campaigns is None:
        raise HTTPException(
            status_code=502,
            detail="Couldn't load this ad account's campaigns from Meta. Please try again.",
        )
    return campaigns


async def _store_account_campaigns(db, user_id: str, ad_account_id: str, campaigns: list) -> None:
    """Cache a just-fetched campaign list on every group using the account,
    so meta_scope is current without waiting for the next refresh."""
    await db.client_groups.update_many(
        {"user_id": user_id, "meta_ad_account_id": ad_account_id},
        {"$set": {
            "meta_account_campaigns": campaigns,
            "meta_account_campaigns_at": datetime.utcnow().isoformat(),
        }},
    )


async def _schedule_meta_refreshes(db, background_tasks: BackgroundTasks, user_id: str,
                                   group_ids: list) -> None:
    """Claim and start a Meta refresh for each group, as the manual refresh does."""
    for gid in group_ids:
        await db.client_groups.update_one(
            {"id": gid, "user_id": user_id}, {"$set": {"meta_refresh_status": "running"}}
        )
        doc = await db.client_groups.find_one({"id": gid, "user_id": user_id})
        if doc:
            background_tasks.add_task(_run_refresh, gid, "meta", user_id, doc)


@router.post("/api/client-groups")
async def create_client_group_optimized(
    request: ClientGroupRequest,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user),
):
    """
    Create a new client group with OPTIMIZED GHL data fetching.

    Features:
    - Fetches ALL contacts in descending chronological order
    - Calculates tag metrics and stores in cache
    - Smart data organization (user > client_group > contacts)
    """
    async with get_mongo_client() as mongo_client:
        await check_client_limit(current_user, mongo_client)
        try:
            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            if not request.name:
                raise HTTPException(status_code=400, detail="Client group name is required")

            # DUPLICATE CHECK
            # A Meta ad account on its own is no longer exclusive: several
            # groups may share one, each owning chosen campaigns. That rule is
            # checked below against the live campaign list.
            duplicate_filter = {"user_id": current_user}

            if request.ghl_location_id and request.meta_ad_account_id:
                duplicate_filter["$and"] = [
                    {"ghl_location_id": request.ghl_location_id},
                    {"meta_ad_account_id": request.meta_ad_account_id},
                ]
            elif request.ghl_location_id:
                duplicate_filter["ghl_location_id"] = request.ghl_location_id
            else:
                duplicate_filter = None

            if duplicate_filter:
                existing = await client_groups_collection.find_one(
                    duplicate_filter, {"name": 1, "id": 1}
                )
                if existing:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"A client group named \"{existing.get('name')}\" already uses "
                            f"{'this GHL location' if request.ghl_location_id else ''}"
                            f"{' and ' if request.ghl_location_id and request.meta_ad_account_id else ''}"
                            f"{'this Meta ad account' if request.meta_ad_account_id else ''}. "
                            f"Each integration can only be linked to one client group at a time."
                        ),
                    )

            # SHARED META AD ACCOUNT
            # Validated before anything is written (including the GHL token
            # below), so a rejected selection leaves no trace.
            meta_campaign_ids = (
                list(dict.fromkeys(request.meta_campaign_ids))
                if request.meta_campaign_ids is not None and request.meta_ad_account_id
                else None
            )
            account_siblings: list = []
            live_campaigns = None
            if request.meta_ad_account_id:
                account_siblings = await meta_scope_svc.siblings(
                    db, current_user, request.meta_ad_account_id
                )
                if account_siblings or meta_campaign_ids is not None:
                    live_campaigns = await _live_account_campaigns(
                        current_user, request.meta_ad_account_id, mongo_client
                    )
                    names = {c["id"]: c.get("name") for c in live_campaigns if c.get("id")}
                    try:
                        meta_scope_svc.validate_selection(
                            "__new_group__", meta_campaign_ids, account_siblings, names
                        )
                    except meta_scope_svc.ScopeConflict as e:
                        raise HTTPException(status_code=409, detail=e.message)

            # STEP 1: Generate GHL location token if provided
            if request.ghl_location_id:
                agency_token = await ensure_fresh_agency_token(current_user, mongo_client)
                if not agency_token:
                    raise HTTPException(
                        status_code=400,
                        detail="No agency token available. Please connect GoHighLevel in Settings.",
                    )

                company_id = agency_token.get("company_id")
                access_token = agency_token.get("access_token")

                if not company_id or not access_token:
                    raise HTTPException(status_code=400, detail="Invalid agency token")

                success, loc_tokens = await ghl_integration.generate_location_token(
                    company_id, request.ghl_location_id, access_token
                )

                if not success:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Failed to generate location token: {loc_tokens.get('error', 'Unknown error')}",
                    )

                location_details = await fetch_location_details(
                    request.ghl_location_id, loc_tokens.get("access_token")
                )

                contact_count = await get_contact_count_from_ghl(
                    request.ghl_location_id, loc_tokens.get("access_token")
                )

                await save_subaccount_token(
                    current_user,
                    request.ghl_location_id,
                    loc_tokens,
                    mongo_client,
                    location_details,
                    contact_count=contact_count,
                )

                logger.info(f"Generated and saved token for GHL location {request.ghl_location_id}")

            # Checked before the insert, not after: the Meta refresh now runs in
            # the background, so a currency problem raised later would surface as
            # a log line against a client that had already been created.
            if request.meta_ad_account_id and not request.ad_account_currency:
                raise HTTPException(
                    status_code=400,
                    detail="ad_account_currency is required when meta_ad_account_id is provided",
                )

            # STEP 2: Create client group
            group_id = f"{current_user}_{int(datetime.now().timestamp())}"
            client_group = {
                "id": group_id,
                "user_id": current_user,
                "name": request.name,
                "ad_account_currency": request.ad_account_currency,
                "ghl_location_id": request.ghl_location_id,
                "meta_ad_account_id": request.meta_ad_account_id,
                # None = every campaign on the account (unshared only).
                "meta_campaign_ids": meta_campaign_ids,
                "hotprospector_group_id": request.hotprospector_group_id,
                # "ghl" is the fallback for a caller that said nothing, not a
                # floor. "none" — the onboarding wizard's "I don't currently
                # call my leads" — is a deliberate answer and has to survive
                # this line intact: coercing it would hand the client a call
                # centre they explicitly said they don't have, and every
                # downstream screen would go back to drawing zeroes.
                # Normalised so a stray "None"/" NONE " still lands on the one
                # spelling every read path compares against.
                "call_log_provider": (request.call_log_provider or "ghl").strip().lower(),
                # Same question the bulk-import review step asks per row. A
                # client added one at a time used to skip it entirely and land
                # on "unknown", so the tracking portal opened at step one for a
                # client whose answer the person had already had in mind.
                # normalize_method maps anything unrecognised (including None,
                # from an older caller) back to "unknown", which changes
                # nothing about how the client behaves.
                "lead_collection": {
                    **lead_collection_service.DEFAULT,
                    "method": lead_collection_service.normalize_method(
                        request.lead_collection_method
                    ),
                    "form_provider": lead_collection_service.normalize_provider(
                        request.form_provider
                    ),
                },
                "notes": request.notes or "",
                # Pre-filled from the agency's saved defaults, which is what
                # the wizard's "Save these as your defaults?" step promises.
                # Nothing read them before, so every client after the first
                # arrived with no targets — and a client with no target has no
                # expectation to miss, which the weekly health pass resolves
                # to Healthy. They were silently unmonitored.
                "targets": await client_targets_service.defaults_for(
                    current_user, db
                ),
                "created_at": datetime.now(),
                "updated_at": datetime.now(),
                # Settled from the start. The data arrives in the background,
                # and the Clients table already distinguishes "exists but has no
                # figures yet" from "still being created" — isAwaitingFirstData
                # drives the loading row, so nothing here needs to claim the
                # client is half-made. It also means a "creating" status can no
                # longer outlive the process that set it.
                "status": "complete",
                "status_message": "Created — data is syncing in the background",
                "gohighlevel_cache": {},
                "facebook_cache": {},
                "hotprospector_cache": {},
                # Per-preset call-center stats (Sales-Hub Overview / Client Hub
                # call columns). Seeded empty; the hp-tick cron backfills it on the
                # next run because last_hp_refresh is None (mirrors meta/ghl caches).
                "hotprospector_call_cache": {},
                "last_ghl_refresh": None,
                "last_meta_refresh": None,
                "last_hp_refresh": None,
                "client_status": "Active"
            }

            # A form we can't read off the page needs somewhere to post to, and
            # that needs a secret. Minted now so the tracking portal has one to
            # show as soon as the client exists, rather than making someone come
            # back and press a button for it. Mirrors the bulk-import path.
            if lead_collection_service.normalize_method(
                request.lead_collection_method
            ) in lead_collection_service.NEEDS_WEBHOOK:
                client_group["lead_collection"]["webhook_secret"] = (
                    lead_collection_service.new_webhook_secret()
                )

            await client_groups_collection.insert_one(client_group)
            logger.info(f"Created client group {group_id}")
            from services.report_events import emit
            await emit(mongo_client[DB_NAME], current_user, "account_created",
                       {"account_name": client_group.get("name")})

            converted: list = []
            if live_campaigns is not None:
                if account_siblings:
                    # First share of the account: siblings still on "all"
                    # are split down to the campaigns nobody else owns.
                    try:
                        applied = await meta_scope_svc.apply_selection(
                            db, current_user, group_id, meta_campaign_ids, live_campaigns
                        )
                    except meta_scope_svc.ScopeConflict as e:
                        # Lost a race with another save since the check above.
                        await client_groups_collection.delete_one({"id": group_id})
                        raise HTTPException(status_code=409, detail=e.message)
                    converted = applied["converted"]
                await _store_account_campaigns(
                    db, current_user, request.meta_ad_account_id, live_campaigns
                )
                # The new group's own first load is _initial_client_data_load.
                await _schedule_meta_refreshes(
                    db, background_tasks, current_user, [c["id"] for c in converted]
                )

            # The first data pull happens after the response. See
            # _initial_client_data_load for why it cannot live in this request.
            background_tasks.add_task(
                _initial_client_data_load,
                group_id,
                current_user,
                request.ghl_location_id,
                request.meta_ad_account_id,
                request.ad_account_currency,
                request.name,
            )

            final_group = await client_groups_collection.find_one({"id": group_id})
            # The account's campaign list is picker data, served by its own
            # endpoint; it does not belong in the group payload.
            final_group.pop("meta_account_campaigns", None)

            return {
                "client_group": mongo_to_dict(final_group),
                "converted": converted,
                "message": "Client group created successfully",
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error creating client group: {str(e)}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Failed to create client group: {str(e)}")


# ---------------------------------------------------------------------------
# POST /api/client-groups/refresh-all          — start the cycle
# DELETE /api/client-groups/refresh-all        — stop it
# GET  /api/client-groups/refresh-all/status   — poll progress
#
# Registered here, ahead of every /api/client-groups/{group_id}... route below,
# because Starlette matches routes in registration order — a {group_id} path
# param would otherwise swallow "refresh-all" as a literal group id and 404.
# ---------------------------------------------------------------------------

@router.post("/api/client-groups/refresh-all")
async def start_refresh_all(current_user: str = Depends(get_current_user)):
    """Start a staggered refresh cycle: one group every 15 min."""
    from jobs.refresh_all_job import start_cycle
    return start_cycle()


@router.delete("/api/client-groups/refresh-all")
async def stop_refresh_all(current_user: str = Depends(get_current_user)):
    """Cancel a running refresh cycle."""
    from jobs.refresh_all_job import stop_cycle
    return stop_cycle()


@router.get("/api/client-groups/refresh-all/status")
async def refresh_all_status(current_user: str = Depends(get_current_user)):
    """Get progress of the current refresh cycle."""
    from jobs.refresh_all_job import get_cycle_status
    return get_cycle_status()


# ---------------------------------------------------------------------------
# GET /api/client-groups/{group_id}/tag-metrics
# ---------------------------------------------------------------------------

@router.get("/api/client-groups/{group_id}/tag-metrics")
async def get_client_group_tag_metrics(
    group_id: str,
    current_user: str = Depends(get_current_user),
):
    """
    Get tag metrics for a client group.
    """
    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            group = await client_groups_collection.find_one({
                "id": group_id,
                "user_id": current_user,
            })

            if not group:
                raise HTTPException(status_code=404, detail="Client group not found")

            tag_metrics = await get_tag_metrics_from_cache(
                mongo_client, group_id, current_user
            )

            total_contacts = (
                group.get("gohighlevel_cache", {})
                .get("metrics", {})
                .get("total_contacts", 0)
            )

            return {
                "tag_metrics": tag_metrics,
                "total_contacts": total_contacts,
                "total_unique_tags": len(tag_metrics),
                "message": f"Retrieved metrics for {len(tag_metrics)} unique tags",
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error getting tag metrics: {str(e)}")
            raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# GET /api/contacts/ghl-sorted
# ---------------------------------------------------------------------------

@router.get("/api/contacts/ghl-sorted")
async def get_ghl_contacts_sorted_endpoint(
    group_id: str = Query(...),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=100, ge=1, le=500),
    current_user: str = Depends(get_current_user),
):
    """
    Get GHL contacts in DESCENDING chronological order (newest first).
    """
    async with get_mongo_client() as mongo_client:
        try:
            start_time = time.time()

            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            group = await client_groups_collection.find_one({
                "id": group_id,
                "user_id": current_user,
            })

            if not group:
                raise HTTPException(status_code=404, detail="Client group not found")

            skip = (page - 1) * limit

            contacts, total_count = await get_ghl_contacts_sorted(
                current_user, group_id, mongo_client, skip=skip, limit=limit
            )

            elapsed = time.time() - start_time
            total_pages = (total_count + limit - 1) // limit

            logger.info(
                f"Fetched page {page} in descending order: {len(contacts)} contacts "
                f"in {elapsed:.3f}s"
            )

            return {
                "contacts": contacts,
                "meta": {
                    "total_contacts": total_count,
                    "current_page": page,
                    "total_pages": total_pages,
                    "per_page": limit,
                    "returned": len(contacts),
                    "has_next": page < total_pages,
                    "has_prev": page > 1,
                    "sort_order": "dateAdded_desc",
                },
                "message": f"Retrieved {len(contacts)} contacts in descending chronological order",
                "performance": {
                    "response_time_ms": int(elapsed * 1000),
                },
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error fetching sorted contacts: {str(e)}")
            raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# POST /api/contacts/ghl/refresh-incremental
# ---------------------------------------------------------------------------

@router.post("/api/contacts/ghl/refresh-incremental")
async def refresh_ghl_incremental(
    group_id: str = Query(...),
    current_user: str = Depends(get_current_user),
):
    """
    Smart incremental refresh for GHL contacts.
    Only fetches NEW contacts since last refresh.
    """
    async with get_mongo_client() as mongo_client:
        try:
            start_time = time.time()

            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            group = await client_groups_collection.find_one({
                "id": group_id,
                "user_id": current_user,
            })

            if not group:
                raise HTTPException(status_code=404, detail="Client group not found")

            if not group.get("ghl_location_id"):
                raise HTTPException(
                    status_code=400,
                    detail="Client group does not have a GHL location",
                )

            logger.info(f"Starting incremental refresh for group {group_id}")

            await fetch_and_cache_ghl_data_optimized(
                group_id,
                group["ghl_location_id"],
                current_user,
                mongo_client,
                is_initial_load=False,
            )

            updated_group = await client_groups_collection.find_one({"id": group_id})

            total_contacts = (
                updated_group.get("gohighlevel_cache", {})
                .get("metrics", {})
                .get("total_contacts", 0)
            )

            tag_metrics = (
                updated_group.get("gohighlevel_cache", {})
                .get("metrics", {})
                .get("tag_breakdown", {})
            )

            elapsed = time.time() - start_time

            logger.info(
                f"Incremental refresh complete for group {group_id}: "
                f"{total_contacts} total contacts, {len(tag_metrics)} unique tags "
                f"in {elapsed:.2f}s"
            )

            return {
                "success": True,
                "message": f"Incremental refresh completed for '{group['name']}'",
                "group_id": group_id,
                "total_contacts": total_contacts,
                "total_unique_tags": len(tag_metrics),
                "refresh_mode": "incremental",
                "timestamp": datetime.utcnow().isoformat(),
                "performance": {
                    "response_time_seconds": round(elapsed, 2),
                },
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error in incremental refresh: {e}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail=f"Failed to refresh contacts: {str(e)}",
            )


# ---------------------------------------------------------------------------
# GET /api/client-groups/{group_id}/status
# ---------------------------------------------------------------------------

@router.get("/api/client-groups/{group_id}/status")
async def get_client_group_status(
    group_id: str,
    current_user: str = Depends(get_current_user),
):
    """
    Get the current status of a client group creation.
    Use this endpoint to poll for completion status.
    """
    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            group = await client_groups_collection.find_one(
                {"id": group_id, "user_id": current_user},
                {
                    "status": 1,
                    "status_message": 1,
                    "creation_progress": 1,
                    "updated_at": 1,
                },
            )

            if not group:
                raise HTTPException(status_code=404, detail="Client group not found")

            return {
                "status": group.get("status", "unknown"),
                "status_message": group.get("status_message", ""),
                "progress": group.get("creation_progress", {}),
                "updated_at": group.get("updated_at").isoformat() if group.get("updated_at") else None,
                "is_complete": group.get("status") == "complete",
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error checking status: {str(e)}")
            raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# GET /api/client-groups/{group_id}
# ---------------------------------------------------------------------------

@router.get("/api/client-groups/{group_id}")
async def get_client_group_comprehensive(
    group_id: str,
    current_user: str = Depends(get_current_user),
):
    """
    OPTIMIZED: Fetch comprehensive data for a single client group.

    Performance improvements:
    - Parallel fetching of all integrations (GHL, Meta, HP)
    - Single-pass lead processing
    - Efficient caching strategy (1.5 days = 129600 seconds)
    - Reduced database queries
    """
    async with get_mongo_client() as mongo_client:
        try:
            start_time = time.time()

            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            # STEP 1: Fetch client group and check cache
            group = await client_groups_collection.find_one({
                "id": group_id,
                "user_id": current_user,
            })

            if not group:
                raise HTTPException(status_code=404, detail="Client group not found")

            CACHE_DURATION_SECONDS = 929600
            cache_age = None
            has_fresh_cache = False

            if all([
                group.get("gohighlevel_cache"),
                group.get("facebook_cache"),
                group.get("last_ghl_refresh"),
            ]):
                refresh_times = [
                    t for t in [
                        group.get("last_ghl_refresh"),
                        group.get("last_meta_refresh"),
                        group.get("last_hp_refresh"),
                    ]
                    if t is not None
                ]
                if refresh_times:
                    oldest_refresh = min(refresh_times)
                    cache_age = (datetime.utcnow() - oldest_refresh).total_seconds()
                    has_fresh_cache = cache_age < CACHE_DURATION_SECONDS

            group_info = mongo_to_dict(group)
            group_info["meta_campaign_ids"] = group.get("meta_campaign_ids")
            group_info["meta_scope"] = (
                meta_scope_svc.scope_summary(group, await meta_scope_svc.siblings(
                    db, current_user, group["meta_ad_account_id"], exclude_group_id=group_id,
                ))
                if group.get("meta_ad_account_id") else None
            )
            group_info.pop("meta_account_campaigns", None)

            # Initialize response structure
            response_data = {
                "group_info": group_info,
                "ghl_data": {},
                "meta_data": {},
                "hotprospector_data": {},
                "insights": {},
                "marketing": {},
                "leads": {},
                "call_center": {},
                "cache_info": {
                    "used_cache": has_fresh_cache,
                    "cache_age_seconds": cache_age,
                    "cache_duration_seconds": CACHE_DURATION_SECONDS,
                },
            }

            # STEP 2: Parallel data fetching
            async def fetch_ghl_data():
                """Fetch GHL data with caching"""
                if not group.get("ghl_location_id"):
                    return None

                try:
                    ghl_location_id = group["ghl_location_id"]

                    if has_fresh_cache and group.get("gohighlevel_cache"):
                        cached = group["gohighlevel_cache"]
                        return {
                            "location_id": ghl_location_id,
                            "location_name": cached.get("name", ""),
                            "location_address": cached.get("address"),
                            "total_contacts": cached.get("metrics", {}).get("total_contacts", 0),
                            "contacts": [],
                            "status_breakdown": {"Open": 0, "Won": 0, "Abandoned": 0, "Lost": 0},
                            "total_value": 0,
                            "from_cache": True,
                        }

                    subaccount_tokens = await get_subaccount_tokens(current_user, mongo_client)
                    location_data = subaccount_tokens.get(ghl_location_id, {})

                    contacts = location_data.get("contacts", [])
                    contacts_updated_at = location_data.get("contacts_updated_at")
                    cache_valid = contacts_updated_at and (datetime.now() - contacts_updated_at).total_seconds() < CACHE_DURATION_SECONDS

                    if not cache_valid and location_data.get("access_token"):
                        success, fresh_contacts = await ghl_integration.fetch_location_contacts(
                            ghl_location_id, location_data.get("access_token"), limit=100
                        )
                        if success:
                            contacts = fresh_contacts

                    ghl_leads = []
                    contact_status_counts = {"Open": 0, "Won": 0, "Abandoned": 0, "Lost": 0}
                    total_contact_value = 0

                    for contact in contacts:
                        contact_status = contact.get("contactType", "Open")
                        if contact_status not in contact_status_counts:
                            contact_status = "Open"
                        contact_status_counts[contact_status] += 1

                        contact_value = 0
                        custom_fields = contact.get("customField", {})
                        if isinstance(custom_fields, dict):
                            try:
                                contact_value = float(custom_fields.get("value", 0) or 0)
                            except (ValueError, TypeError):
                                contact_value = 0
                        total_contact_value += contact_value

                        ghl_leads.append({
                            "id": contact.get("id"),
                            "name": contact.get("fullName", ""),
                            "email": contact.get("email", ""),
                            "phone": contact.get("phone", ""),
                            "status": contact_status,
                            "source": "GHL",
                            "created": contact.get("dateAdded", ""),
                            "tags": contact.get("tags", []),
                            "value": contact_value,
                            "businessName": location_data.get("name", ""),
                            "contactType": contact.get("contactType", "contact"),
                            "website": contact.get("website", ""),
                            "address1": contact.get("address1", ""),
                            "country": contact.get("country", ""),
                        })

                    return {
                        "location_id": ghl_location_id,
                        "location_name": location_data.get("name", ""),
                        "location_address": location_data.get("address"),
                        "total_contacts": len(contacts),
                        "contacts": ghl_leads,
                        "status_breakdown": contact_status_counts,
                        "total_value": total_contact_value,
                        "from_cache": False,
                    }

                except Exception as e:
                    logger.error(f"Error fetching GHL data: {str(e)}")
                    return None

            async def fetch_meta_data():
                """Fetch Meta data with caching"""
                if not group.get("meta_ad_account_id"):
                    return None

                try:
                    meta_ad_account_id = group["meta_ad_account_id"]
                    # A group owning chosen campaigns of a shared account may
                    # only be served its own cache. The live and account_data
                    # paths below are account-wide — they would show every
                    # sharer's spend as this group's.
                    scoped = group.get("meta_campaign_ids") is not None

                    if (has_fresh_cache or scoped) and group.get("facebook_cache"):
                        cached = group["facebook_cache"]
                        primary_preset = (
                            cached.get("data_maximum")
                            or cached.get("maximum")
                            or {}
                        )
                        if primary_preset:
                            summary_insights = primary_preset.get("metrics", {}).get("insights", {})
                            campaigns = primary_preset.get("campaigns", [])
                            adsets = primary_preset.get("adsets", [])
                            ads = primary_preset.get("ads", [])
                        else:
                            summary_insights = cached.get("metrics", {}).get("insights", {})
                            campaigns = cached.get("campaigns", [])
                            adsets = cached.get("adsets", [])
                            ads = cached.get("ads", [])
                        return {
                            "ad_account_id": meta_ad_account_id,
                            "campaigns": campaigns,
                            "adsets": adsets,
                            "ads": ads,
                            "leads": [],
                            "summary": summary_insights,
                            "from_cache": True,
                        }

                    if scoped:
                        # Cache cleared by a selection change; the refresh
                        # started with it fills it shortly.
                        return {
                            "ad_account_id": meta_ad_account_id,
                            "campaigns": [],
                            "adsets": [],
                            "ads": [],
                            "leads": [],
                            "summary": {},
                            "from_cache": True,
                            "syncing": True,
                        }

                    token = await get_facebook_token(current_user, mongo_client)
                    if not token or not token.get("access_token"):
                        return None

                    account_data = await get_facebook_data(
                        current_user, meta_ad_account_id, "account_data", mongo_client
                    )

                    if not account_data:
                        async with httpx.AsyncClient(timeout=300.0) as client:
                            response = await client.get(
                                f"https://graph.facebook.com/v25.0/{meta_ad_account_id}/campaigns",
                                params={
                                    "fields": "name,status,insights.date_preset(maximum){actions,spend,results,reach,impressions,cpm,clicks,cpc,ctr},adsets{name,status,insights.date_preset(maximum){actions,spend,results,impressions,cpm,clicks,cpc,ctr}},ads{name,adset_id,status,insights.date_preset(maximum){actions,spend,results,impressions,cpm,clicks,cpc,ctr}}",
                                    "access_token": token["access_token"],
                                },
                            )
                            if response.status_code == 200:
                                account_data = response.json()
                                await save_facebook_data(
                                    current_user,
                                    meta_ad_account_id,
                                    account_data,
                                    "account_data",
                                    mongo_client,
                                )

                    campaigns_list = []
                    adsets_list = []
                    ads_list = []

                    total_spend = 0
                    total_impressions = 0
                    total_clicks = 0
                    total_reach = 0
                    total_results = 0

                    if account_data:
                        for campaign in account_data.get("data", []):
                            campaign_insights = campaign.get("insights", {}).get("data", [])
                            campaign_spend = 0
                            campaign_impressions = 0
                            campaign_clicks = 0
                            campaign_reach = 0
                            campaign_results = 0

                            if campaign_insights:
                                insight = campaign_insights[0]
                                try:
                                    campaign_spend = float(insight.get("spend", 0) or 0)
                                    campaign_impressions = int(insight.get("impressions", 0) or 0)
                                    campaign_clicks = int(insight.get("clicks", 0) or 0)
                                    campaign_reach = int(insight.get("reach", 0) or 0)
                                    campaign_results = get_result_value(campaign_insights, "lead")

                                    total_spend += campaign_spend
                                    total_impressions += campaign_impressions
                                    total_clicks += campaign_clicks
                                    total_reach += campaign_reach
                                    total_results += campaign_results
                                except (ValueError, TypeError):
                                    pass

                            campaigns_list.append({
                                "id": campaign.get("id"),
                                "name": campaign.get("name"),
                                "status": campaign.get("status", "").title(),
                                "spend": round(campaign_spend, 2),
                                "impressions": campaign_impressions,
                                "clicks": campaign_clicks,
                                "reach": campaign_reach,
                                "results": campaign_results,
                                "cpm": round((campaign_spend / campaign_impressions * 1000), 2) if campaign_impressions > 0 else 0,
                                "cpc": round((campaign_spend / campaign_clicks), 2) if campaign_clicks > 0 else 0,
                                "ctr": round((campaign_clicks / campaign_impressions * 100), 2) if campaign_impressions > 0 else 0,
                                "leads": campaign_results,
                            })

                            for adset in campaign.get("adsets", {}).get("data", []):
                                adset_insights = adset.get("insights", {}).get("data", [])
                                if adset_insights:
                                    insight = adset_insights[0]
                                    adsets_list.append({
                                        "id": adset.get("id"),
                                        "name": adset.get("name"),
                                        "status": adset.get("status", "").title(),
                                        "spend": round(float(insight.get("spend", 0) or 0), 2),
                                        "impressions": int(insight.get("impressions", 0) or 0),
                                        "clicks": int(insight.get("clicks", 0) or 0),
                                    })

                            for ad in campaign.get("ads", {}).get("data", []):
                                ad_insights = ad.get("insights", {}).get("data", [])
                                if ad_insights:
                                    insight = ad_insights[0]
                                    ads_list.append({
                                        "id": ad.get("id"),
                                        "campaign_id": campaign.get("id"),
                                        "adset_id": ad.get("adset_id"),
                                        "name": ad.get("name"),
                                        "status": ad.get("status", "").title(),
                                        "spend": round(float(insight.get("spend", 0) or 0), 2),
                                        "impressions": int(insight.get("impressions", 0) or 0),
                                        "clicks": int(insight.get("clicks", 0) or 0),
                                    })

                        leads_data = await get_facebook_data(
                            current_user, meta_ad_account_id, "leads", mongo_client
                        )

                        if not leads_data:
                            leads_data = []

                        total_leads = len(leads_data) if isinstance(leads_data, list) else 0

                        avg_cpm = (total_spend / total_impressions * 1000) if total_impressions > 0 else 0
                        avg_cpc = (total_spend / total_clicks) if total_clicks > 0 else 0
                        avg_ctr = (total_clicks / total_impressions * 100) if total_impressions > 0 else 0
                        cost_per_lead = (total_spend / total_leads) if total_leads > 0 else 0

                        return {
                            "ad_account_id": meta_ad_account_id,
                            "campaigns": campaigns_list,
                            "adsets": adsets_list,
                            "ads": ads_list,
                            "leads": leads_data,
                            "summary": {
                                "total_campaigns": len(campaigns_list),
                                "total_adsets": len(adsets_list),
                                "total_ads": len(ads_list),
                                "total_leads": total_leads,
                                "total_spend": round(total_spend, 2),
                                "total_impressions": total_impressions,
                                "total_clicks": total_clicks,
                                "total_reach": total_reach,
                                "total_results": total_results,
                                "avg_cpm": round(avg_cpm, 2),
                                "avg_cpc": round(avg_cpc, 2),
                                "avg_ctr": round(avg_ctr, 2),
                                "cost_per_lead": round(cost_per_lead, 2),
                            },
                            "from_cache": False,
                        }

                    return None

                except Exception as e:
                    logger.error(f"Error fetching Meta data: {str(e)}")
                    return None

            async def fetch_hp_data():
                """Fetch HotProspector data with caching"""
                if not group.get("ghl_location_id"):
                    return None

                # A client who told us they don't call their leads has no call
                # centre to read, and this branch is expensive — it pages every
                # lead out of HotProspector and then their call logs. Left
                # alone it would also *invent* the thing the client said they
                # don't have: HP credentials are account-wide, so any lead of
                # theirs that happened to exist upstream would come back and be
                # rendered as this client's call activity.
                if (group.get("call_log_provider") or "").strip().lower() == NO_CALL_CENTRE:
                    return None

                try:
                    hp_credentials = await get_hotprospector_credentials(current_user, mongo_client)
                    if not hp_credentials:
                        return None

                    ghl_location_id = group["ghl_location_id"]

                    if has_fresh_cache and group.get("hotprospector_cache"):
                        cached = group["hotprospector_cache"]
                        return {
                            "ghl_location_id": ghl_location_id,
                            "total_leads": cached.get("metrics", {}).get("total_leads", 0),
                            "leads": [],
                            "total_calls": 0,
                            "from_cache": True,
                        }

                    cached_leads, total_count = await get_hotprospector_leads_from_collection(
                        current_user, ghl_location_id, mongo_client, skip=0, limit=None
                    )

                    if not cached_leads:
                        integration = HotProspectorIntegration(
                            hp_credentials.get("api_uid"),
                            hp_credentials.get("api_key"),
                        )

                        success, hp_leads = await integration.fetch_all_leads_from_ghl_location(ghl_location_id)

                        if success:
                            location_name = response_data.get("ghl_data", {}).get("location_name", "")
                            cached_leads = [
                                integration.normalize_lead(lead, ghl_location_id, location_name, group.get("name"))
                                for lead in hp_leads
                            ]

                            await save_hotprospector_leads_to_collection(
                                current_user, ghl_location_id, cached_leads, mongo_client
                            )

                    if cached_leads:
                        lead_ids = [str(lead.get("id")) for lead in cached_leads if lead.get("id")]
                        integration = HotProspectorIntegration(
                            hp_credentials.get("api_uid"),
                            hp_credentials.get("api_key"),
                        )
                        call_logs_map = await integration.fetch_call_logs_for_leads_batch(lead_ids)

                        for lead in cached_leads:
                            lead_id = str(lead.get("id"))
                            lead["call_logs"] = call_logs_map.get(lead_id, [])
                            lead["call_logs_count"] = len(lead["call_logs"])

                    total_calls = sum(lead.get("call_logs_count", 0) for lead in (cached_leads or []))

                    return {
                        "ghl_location_id": ghl_location_id,
                        "total_leads": len(cached_leads) if cached_leads else 0,
                        "leads": cached_leads or [],
                        "total_calls": total_calls,
                        "from_cache": False,
                    }

                except Exception as e:
                    logger.error(f"Error fetching HP data: {str(e)}")
                    return None

            # Execute all fetches in parallel
            ghl_data, meta_data, hp_data = await asyncio.gather(
                fetch_ghl_data(),
                fetch_meta_data(),
                fetch_hp_data(),
                return_exceptions=True,
            )

            if isinstance(ghl_data, Exception):
                logger.error(f"GHL fetch failed: {ghl_data}")
                ghl_data = None
            if isinstance(meta_data, Exception):
                logger.error(f"Meta fetch failed: {meta_data}")
                meta_data = None
            if isinstance(hp_data, Exception):
                logger.error(f"HP fetch failed: {hp_data}")
                hp_data = None

            if ghl_data:
                response_data["ghl_data"] = ghl_data
            if meta_data:
                response_data["meta_data"] = meta_data
            if hp_data:
                response_data["hotprospector_data"] = hp_data

            # STEP 3: Build aggregated views (single pass)
            all_leads = []

            if ghl_data and ghl_data.get("contacts"):
                all_leads.extend(ghl_data["contacts"])

            if meta_data and meta_data.get("leads"):
                for lead in meta_data["leads"]:
                    all_leads.append({
                        "id": lead.get("id"),
                        "name": lead.get("full_name", ""),
                        "email": lead.get("email", ""),
                        "phone": lead.get("phone_number", ""),
                        "status": "Open",
                        "created": lead.get("created_time", ""),
                        "businessName": group.get("name", ""),
                        "callCount": 0,
                        "lastContact": "N/A",
                        "value": 0,
                    })

            if hp_data and hp_data.get("leads"):
                hp_leads_dict = {
                    (lead.get("email") or "").lower().strip(): lead
                    for lead in hp_data["leads"]
                    if lead.get("email")
                }

                for lead in all_leads:
                    email = (lead.get("email") or "").lower().strip()
                    if email in hp_leads_dict:
                        hp_lead = hp_leads_dict[email]
                        lead["callCount"] = hp_lead.get("call_logs_count", 0)
                        lead["call_logs"] = hp_lead.get("call_logs", [])
                        if hp_lead.get("call_logs"):
                            last_call = max(hp_lead["call_logs"], key=lambda x: x.get("created_date", ""))
                            lead["lastContact"] = last_call.get("created_date", "N/A")

            status_breakdown = ghl_data.get("status_breakdown", {}) if ghl_data else {}
            response_data["insights"] = {
                "tag_with_best_roas": {
                    "tag_name": "Summer Sale",
                    "roas": 3.5,
                    "change_percentage": 15,
                },
                "offer_with_best_booking_rate": {
                    "offer_name": "Free Consultation",
                    "booking_rate": 0.18,
                    "change_percentage": 8,
                },
                "avg_booking_delay_days": {
                    "days": 2.3,
                    "change_percentage": 12,
                },
                "total_bookings_this_month": {
                    "count": status_breakdown.get("Won", 0),
                    "change_percentage": 18,
                },
            }

            response_data["marketing"] = {
                "campaigns": meta_data.get("campaigns", []) if meta_data else [],
                "adsets": meta_data.get("adsets", []) if meta_data else [],
                "ads": meta_data.get("ads", []) if meta_data else [],
                "summary": meta_data.get("summary", {}) if meta_data else {},
            }

            response_data["leads"] = {
                "all_leads": all_leads,
                "status_breakdown": status_breakdown,
                "total_leads": len(all_leads),
                "qualified_leads": status_breakdown.get("Won", 0),
                "conversion_rate": round(
                    (status_breakdown.get("Won", 0) / len(all_leads) * 100) if len(all_leads) > 0 else 0,
                    2,
                ),
            }

            total_calls = hp_data.get("total_calls", 0) if hp_data else 0
            response_data["call_center"] = {
                "total_calls": total_calls,
                "leads_with_calls": sum(1 for lead in all_leads if lead.get("callCount", 0) > 0),
                "avg_calls_per_lead": round(
                    (total_calls / len(all_leads)) if len(all_leads) > 0 else 0,
                    2,
                ),
                "leads_by_call_count": all_leads,
            }

            elapsed = time.time() - start_time
            logger.info(
                f"Fetched comprehensive data for group {group_id} in {elapsed:.2f}s "
                f"(cache: {has_fresh_cache}, {len(all_leads)} leads, {total_calls} calls)"
            )

            return {
                "success": True,
                "data": response_data,
                "message": f"Successfully fetched comprehensive data for client group {group_id}",
                "performance": {
                    "response_time_ms": int(elapsed * 1000),
                    "used_cache": has_fresh_cache,
                    "cache_age_seconds": cache_age,
                    "cache_duration_seconds": CACHE_DURATION_SECONDS,
                },
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error fetching comprehensive data for client group {group_id}: {str(e)}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Failed to fetch client group data: {str(e)}")


# ---------------------------------------------------------------------------
# PATCH /api/client-groups/{group_id}/notes
# ---------------------------------------------------------------------------

@router.patch("/api/client-groups/{group_id}/notes")
async def update_client_group_notes(
    group_id: str,
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """Update notes for a client group"""
    async with get_mongo_client() as mongo_client:
        try:
            body = await request.json()
            notes = body.get("notes", "")

            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            result = await client_groups_collection.update_one(
                {"id": group_id, "user_id": current_user},
                {
                    "$set": {
                        "notes": notes,
                        "updated_at": datetime.now(),
                    }
                },
            )

            if result.matched_count == 0:
                raise HTTPException(status_code=404, detail="Client group not found")

            return {"message": "Notes updated successfully"}

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error updating notes: {str(e)}")
            raise HTTPException(status_code=500, detail=f"Failed to update notes: {str(e)}")


# ---------------------------------------------------------------------------
# POST /api/prefetch-data
# ---------------------------------------------------------------------------

@router.post("/api/prefetch-data")
async def prefetch_marketing_data(
    current_user: str = Depends(get_current_user),
):
    """Prefetch all marketing data in the background"""
    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]
            client_groups = await db["client_groups"].find(
                {"user_id": current_user},
                {"meta_ad_account_id": 1},
            ).to_list(None)

            account_ids = list(set(
                group["meta_ad_account_id"]
                for group in client_groups
                if group.get("meta_ad_account_id")
            ))

            if not account_ids:
                return {"message": "No ad accounts to prefetch", "prefetched": 0}

            token = await get_facebook_token(current_user, mongo_client)
            if not token:
                return {"message": "No Meta token available", "prefetched": 0}

            asyncio.create_task(
                fetch_all_accounts_parallel(
                    current_user, mongo_client, token, account_ids
                )
            )

            return {
                "message": "Prefetch started",
                "account_ids": account_ids,
                "prefetched": len(account_ids),
                "note": "Data will be cached in ~2-5 seconds",
            }

        except Exception as e:
            logger.error(f"Prefetch error: {str(e)}")
            return {"message": "Prefetch failed", "error": str(e), "prefetched": 0}


# ---------------------------------------------------------------------------
# GET /api/contacts/ghl-paginated
# ---------------------------------------------------------------------------

@router.get("/api/contacts/ghl-paginated")
async def get_ghl_contacts_paginated_v2(
        page: int = Query(default=1, ge=1),
        limit: int = Query(default=15, ge=1, le=500),
        groups: str = Query(default=""),
        start_date: Optional[str] = Query(default=None),
        end_date: Optional[str] = Query(default=None),
        source: Optional[str] = Query(default=None),
        tags: Optional[str] = Query(default=None),
        contact_type: Optional[str] = Query(default=None),
        current_user: str = Depends(get_current_user),
):
    """
    Fetch GHL contacts with server-side filtering, pagination, and optional
    currency conversion on opportunity values.

    Returns contacts in DESCENDING order (newest first).

    Filter params
    -------------
    source       : comma-separated list — contact must match ANY of them
                   (exact match within comma-separated GHL source strings)
    tags         : comma-separated list — contact must have ALL of them
    contact_type : exact match on contactType field
    """
    async with get_mongo_client() as mongo_client:
        try:
            start_time = time.time()

            db = mongo_client[DB_NAME]
            contacts_collection = db["ghl_contacts"]
            users_collection = db["users"]

            user_doc = await users_collection.find_one(
                {"user_id": current_user},
                {"default_currency": 1},
            )
            user_currency = user_doc.get("default_currency") if user_doc else None
            logger.info(f"User [{current_user}] default currency: {user_currency}")

            group_ids = [g.strip() for g in groups.split(",") if g.strip()] if groups else []

            query: dict = {"user_id": current_user}

            if group_ids:
                query["client_group_id"] = {"$in": group_ids}

            # Shared by the source / tags / contact_type filters below.
            _EMPTY = {None, "", "null", "undefined", "None"}

            try:
                date_filter = iso_day_range(start_date, end_date)
            except ValueError as exc:
                # Previously this logged and dropped the bound, which quietly
                # widened the window and returned more rows than were asked for.
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            if date_filter:
                query["contact_data.dateAdded"] = date_filter

            # ── source filter (EXACT match within comma-separated values) ────
            from urllib.parse import unquote

            if source not in _EMPTY:
                selected_sources = [unquote(s).strip() for s in source.split(",") if s.strip()]
                if selected_sources:
                    # Build regex patterns that match exact values within comma-separated strings
                    # e.g., "Facebook" matches "Facebook", "Facebook, Google", "Google, Facebook"
                    # but NOT "My Facebook Page" or "Facebook Ads"
                    source_conditions = [
                        {"contact_data.source": {
                            "$regex": f"(?:^|,\\s*){re.escape(s)}(?:\\s*,|$)",
                            "$options": "i"
                        }}
                        for s in selected_sources
                    ]
                    if len(source_conditions) == 1:
                        query["contact_data.source"] = source_conditions[0]["contact_data.source"]
                    else:
                        existing_or = query.pop("$or", None)
                        if existing_or:
                            query["$and"] = [{"$or": existing_or}, {"$or": source_conditions}]
                        else:
                            query["$or"] = source_conditions

            if tags not in _EMPTY:
                selected_tags = [unquote(t).strip() for t in tags.split(",") if t.strip()]
                if selected_tags:
                    tag_conditions = [
                        {"contact_data.tags": {"$elemMatch": {"$regex": f"^{re.escape(t)}$", "$options": "i"}}}
                        for t in selected_tags
                    ]
                    if len(tag_conditions) == 1:
                        query["contact_data.tags"] = tag_conditions[0]["contact_data.tags"]
                    else:
                        existing_or = query.pop("$or", None)
                        if existing_or:
                            query["$and"] = [{"$or": existing_or}, {"$or": tag_conditions}]
                        else:
                            query["$or"] = tag_conditions

            if contact_type not in _EMPTY:
                query["contact_data.contactType"] = contact_type

            # ── total count (filtered) ───────────────────────────────────────
            total_contacts = await contacts_collection.count_documents(query)
            logger.info(
                f"Contacts found: {total_contacts} "
                f"[user={current_user}, groups={group_ids or 'all'}, "
                f"source={source!r}, tags={tags!r}, type={contact_type!r}]"
            )

            # ── opportunity stats from ghl_opp_cache ─────────────────────────
            opportunity_stats = {"won": 0, "lost": 0, "open": 0, "abandoned": 0}
            total_value = 0.0

            matching_preset = None
            if start_date not in _EMPTY and end_date not in _EMPTY:
                try:
                    norm_start = start_date[:10]
                    norm_end = end_date[:10]
                    for p in META_CACHE_PRESETS:
                        s, e = ghl_date_bounds(p)
                        if s == norm_start and e == norm_end:
                            matching_preset = p
                            break
                except Exception:
                    pass
            elif start_date in _EMPTY and end_date in _EMPTY:
                matching_preset = "maximum"

            group_query: dict = {"user_id": current_user}
            if group_ids:
                group_query["id"] = {"$in": group_ids}

            preset_to_use = matching_preset or "maximum"
            groups_col = db["client_groups"]
            group_docs = await groups_col.find(
                group_query,
                {
                    "id": 1,
                    f"ghl_opp_cache.{preset_to_use}": 1,
                    "ghl_opp_cache.maximum": 1,
                    "_id": 0,
                },
            ).to_list(None)

            for g in group_docs:
                cache = g.get("ghl_opp_cache") or {}
                stats = cache.get(preset_to_use) or cache.get("maximum") or {}
                for k in opportunity_stats:
                    opportunity_stats[k] += int(stats.get(k, 0) or 0)
                total_value += float(stats.get("won_revenue", 0) or 0)

            total_opportunities = sum(opportunity_stats.values())

            # ── empty result short-circuit ───────────────────────────────────
            if total_contacts == 0:
                return {
                    "contacts": [],
                    "meta": {
                        "total_contacts": 0,
                        "current_page": page,
                        "total_pages": 0,
                        "per_page": limit,
                        "has_next": False,
                        "has_prev": False,
                        "stats": {
                            "total_opportunities": 0,
                            "won": 0,
                            "lost": 0,
                            "open": 0,
                            "abandoned": 0,
                            "conversion_rate": 0,
                            "total_value": 0,
                        },
                    },
                    "message": "No contacts found",
                }

            # ── pagination ───────────────────────────────────────────────────
            skip = (page - 1) * limit
            total_pages = (total_contacts + limit - 1) // limit

            cursor = contacts_collection.find(
                query,
                {
                    "contact_data": 1,
                    "client_group_name": 1,
                    "location_name": 1,
                    "client_group_id": 1,
                    "location_id": 1,
                },
            ).sort("contact_data.dateAdded", -1).skip(skip).limit(limit)

            contact_docs = await cursor.to_list(length=limit)
            logger.info(
                f"Page {page}: fetched {len(contact_docs)} contacts "
                f"| user_currency={user_currency}"
            )

            # ── currency conversion helper ────────────────────────────────────
            def convert_opportunity(opp: dict) -> dict:
                if not user_currency or not opp:
                    return opp

                opp = opp.copy()
                monetary_fields = ["monetaryValue", "value", "amount"]
                opp_id = opp.get("id", "unknown")
                opp_currency = "GBP"

                if opp_currency == user_currency:
                    opp["display_currency"] = user_currency
                    return opp

                from utils.currency_exchange import CurrencyService
                for field in monetary_fields:
                    if field in opp and opp[field] is not None:
                        try:
                            original = float(opp[field])
                            converted = CurrencyService.convert(
                                amount=original,
                                from_currency=opp_currency,
                                to_currency=user_currency,
                            )
                            opp[f"{field}_original"] = original
                            opp[f"{field}_original_currency"] = opp_currency
                            opp[field] = converted
                            logger.info(
                                f"Opportunity [{opp_id}] {field}: "
                                f"{opp_currency} {original} -> {user_currency} {converted}"
                            )
                        except Exception as e:
                            logger.error(
                                f"Opportunity [{opp_id}] failed to convert {field}: {e}"
                            )

                opp["display_currency"] = user_currency
                opp["original_currency"] = opp_currency
                return opp

            # ── format contacts ───────────────────────────────────────────────
            contacts = []
            for doc in contact_docs:
                contact = doc.get("contact_data", {})

                # Normalise email
                email = contact.get("email")
                if email is None or (isinstance(email, str) and not email.strip()):
                    email = f"no_email_ghl_{contact.get('id')}"
                elif isinstance(email, str):
                    email = email.strip().lower()

                # Normalise name
                contact_name = (contact.get("contactName") or "").strip()
                if not contact_name:
                    first = (contact.get("firstName") or "").strip()
                    last = (contact.get("lastName") or "").strip()
                    contact_name = f"{first} {last}".strip() or "Unknown"

                # Convert opportunities
                raw_opps = contact.get("opportunities") or []
                converted_opps = [convert_opportunity(o) for o in raw_opps]

                contacts.append({
                    "contactId": contact.get("id"),
                    "contactName": contact_name,
                    "firstName": contact.get("firstName") or "",
                    "lastName": contact.get("lastName") or "",
                    "email": email,
                    "phone": contact.get("phone") or "",
                    "locationId": doc.get("location_id"),
                    "groupName": doc.get("client_group_name", "Unknown Group"),
                    "dateAdded": contact.get("dateAdded") or "",
                    "dateUpdated": contact.get("dateUpdated") or "",
                    "dateOfBirth": contact.get("dateOfBirth") or "",
                    "tags": contact.get("tags") or [],
                    "source": contact.get("source") or "",
                    # `type` reflects Birdy's lead/contact classification, NOT GHL's
                    # raw contact type. Rule: Facebook paid social == "lead", else
                    # "contact". See services/contact_classifier.py.
                    "type": classify_contact_type(contact),
                    "contactType": classify_contact_type(contact),
                    "address1": contact.get("address1") or "",
                    "city": contact.get("city") or "",
                    "state": contact.get("state") or "",
                    "postalCode": contact.get("postalCode") or "",
                    "country": contact.get("country") or "",
                    "timezone": contact.get("timezone") or "",
                    "companyName": contact.get("companyName") or "",
                    "website": contact.get("website") or "",
                    "businessId": contact.get("businessId") or "",
                    "dnd": contact.get("dnd", False),
                    "dndSettings": contact.get("dndSettings") or {},
                    "customFields": contact.get("customFields") or [],
                    "followers": contact.get("followers") or [],
                    "assignedTo": contact.get("assignedTo") or "",
                    "opportunities": converted_opps,
                    "attributionSource": contact.get("attributionSource") or {},
                    "lastAttributionSource": contact.get("lastAttributionSource") or {},
                    "display_currency": user_currency,
                })

            elapsed = time.time() - start_time
            logger.info(
                f"ghl-paginated page {page} → {len(contacts)} contacts "
                f"in {elapsed:.3f}s"
            )

            return {
                "contacts": contacts,
                "meta": {
                    "total_contacts": total_contacts,
                    "current_page": page,
                    "total_pages": total_pages,
                    "per_page": limit,
                    "returned": len(contacts),
                    "has_next": page < total_pages,
                    "has_prev": page > 1,
                    "sort_order": "newest_first",
                    "date_filtered": bool(date_filter),
                    "start_date": start_date,
                    "end_date": end_date,
                    "display_currency": user_currency,
                    "stats": {
                        "total_opportunities": total_opportunities,
                        "won": opportunity_stats["won"],
                        "lost": opportunity_stats["lost"],
                        "open": opportunity_stats["open"],
                        "abandoned": opportunity_stats["abandoned"],
                        "conversion_rate": (
                            round(
                                (opportunity_stats["won"] / total_opportunities) * 100, 1
                            )
                            if total_opportunities > 0
                            else 0
                        ),
                        "total_value": round(total_value, 2),
                    },
                },
                "message": (
                        f"Retrieved {len(contacts)} contacts (newest first)"
                        + (
                            f" from {start_date} to {end_date}"
                            if date_filter
                            else ""
                        )
                ),
                "performance": {
                    "response_time_ms": int(elapsed * 1000),
                    "source": "mongodb",
                },
            }

        except Exception as e:
            logger.error(
                f"Error fetching paginated contacts for user {current_user}: {e}",
                exc_info=True,
            )
            raise HTTPException(
                status_code=500,
                detail=f"Failed to fetch contacts: {str(e)}",
            )


# ---------------------------------------------------------------------------
# GET /api/campaigns/tag-rollup  — Tag counts per campaign/adset/ad
# ---------------------------------------------------------------------------

@router.get("/api/campaigns/tag-rollup")
async def get_campaign_tag_rollup(
    groups: str = Query(default=""),
    current_user: str = Depends(get_current_user),
):
    """
    Aggregate GHL contact tags by campaign/adset/ad attribution.
    Returns tag counts grouped by campaignId, adset (utmMedium), and adId.
    """
    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]

            group_ids = [g.strip() for g in groups.split(",") if g.strip()] if groups else []
            match_q = {"user_id": current_user}
            if group_ids:
                match_q["client_group_id"] = {"$in": group_ids}

            pipeline = [
                {"$match": match_q},
                {"$unwind": {"path": "$contact_data.tags", "preserveNullAndEmptyArrays": False}},
                {"$group": {
                    "_id": {
                        "campaign_id": {"$ifNull": ["$contact_data.attributionSource.campaignId", ""]},
                        "adset": {"$ifNull": ["$contact_data.attributionSource.utmMedium", ""]},
                        "ad_id": {"$ifNull": ["$contact_data.attributionSource.adId", ""]},
                        "tag": "$contact_data.tags",
                    },
                    "count": {"$sum": 1},
                }},
            ]

            docs = await db["ghl_contacts"].aggregate(pipeline).to_list(None)

            by_campaign = {}
            by_adset = {}
            by_ad = {}

            for doc in docs:
                tag = doc["_id"]["tag"]
                count = doc["count"]
                cid = doc["_id"]["campaign_id"]
                adset = doc["_id"]["adset"]
                aid = doc["_id"]["ad_id"]

                if cid:
                    by_campaign.setdefault(cid, {})[tag] = by_campaign.get(cid, {}).get(tag, 0) + count
                if adset:
                    by_adset.setdefault(adset, {})[tag] = by_adset.get(adset, {}).get(tag, 0) + count
                if aid:
                    by_ad.setdefault(aid, {})[tag] = by_ad.get(aid, {}).get(tag, 0) + count

            return {
                "by_campaign": by_campaign,
                "by_adset": by_adset,
                "by_ad": by_ad,
            }

        except Exception as e:
            logger.error(f"Error computing tag rollup: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# GET /api/campaigns/opp-rollup  — GHL opp counts per campaign/adset/ad
# ---------------------------------------------------------------------------

@router.get("/api/campaigns/opp-rollup")
async def get_campaign_opp_rollup(
    groups: str = Query(default=""),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    current_user: str = Depends(get_current_user),
):
    """
    Attribute GHL opportunity outcomes (won/lost/open/abandoned) down to the
    campaign/ad set/ad that produced the lead.

    Counts are rolled up by campaign_id, adset_id and ad_id, and the response
    shape mirrors /api/campaigns/tag-rollup so the frontend can overlay per-row
    values onto the campaigns/adsets/ads tables.

    Leads come from services/ad_leads.py, which resolves both Meta instant forms
    and the ad id GoHighLevel captures itself. Before that this walked
    `facebook_leads` alone and matched each row to a contact by match_keys — so
    a client running their own landing page had no rows to walk and every GHL
    column on their ads tables was blank. Their leads *are* GHL contacts, so for
    those the join the old code performed is already done.

    A lead with no opportunity contributes to `contacts` but not to `total`,
    which is what makes total/contacts a real conversion rate.
    """
    async with get_mongo_client() as mongo_client:
        try:
            group_ids = [g.strip() for g in groups.split(",") if g.strip()] if groups else None

            try:
                leads = await fetch_ad_leads(
                    current_user, group_ids, start_date, end_date, mongo_client
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            return opp_rollup(leads)

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error computing opp rollup: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# GET /api/leads/unified
# ---------------------------------------------------------------------------

PIPELINES_BUDGET_SECONDS = 3.0  # a cold pipeline cache must not hold up the leads table


async def _group_pipelines(db, user_id: str, group_id: str) -> list:
    """One client group's CRM pipelines (cached 6h), or [] — never raises.

    [] when the group is not the user's, has no GoHighLevel location, has no
    token, or GHL does not answer within PIPELINES_BUDGET_SECONDS.
    """
    try:
        group = await db["client_groups"].find_one(
            {"id": group_id, "user_id": user_id},
            {"ghl_location_id": 1, "gohighlevel.location_id": 1},
        )
        if not group:
            return []
        location_id = group.get("ghl_location_id") or (group.get("gohighlevel") or {}).get("location_id")
        if not location_id:
            return []
        return await asyncio.wait_for(
            ordered_pipelines(db, user_id, location_id), PIPELINES_BUDGET_SECONDS,
        )
    except Exception as e:  # incl. asyncio.TimeoutError
        logger.warning("unified leads: pipelines unavailable for group %s: %s", group_id, e)
        return []


async def _stage_contact_counts(ghl_col, query: dict) -> dict:
    """stageId -> number of contacts under `query` with at least one opportunity in it.

    One aggregation over the same filtered set the table pages through; a
    contact with two opportunities in one stage counts once.
    """
    counts: dict = {}
    pipeline = [
        {"$match": query},
        {"$unwind": "$contact_data.opportunities"},
        {"$group": {"_id": {
            "c": "$_id", "s": "$contact_data.opportunities.pipelineStageId",
        }}},
        {"$group": {"_id": "$_id.s", "count": {"$sum": 1}}},
    ]
    async for row in ghl_col.aggregate(pipeline):
        if row.get("_id"):
            counts[row["_id"]] = int(row.get("count") or 0)
    return counts


LEAD_STAGES = ("meta", "crm", "called", "closed", "lost")
# One client's distinct contact match keys above which the stage sets are not
# built (meta.lead_stages omitted, lead_stage ignored). Each contact has one or
# two keys (email, phone), so this is ~25k+ contacts; at ~30 bytes a key the
# largest condition list stays near 1.5 MB, well under Mongo's 16 MB command cap
# even though the count aggregation carries the key lists three times.
LEAD_STAGE_MAX_KEYS = 50_000


async def _lead_stage_conditions(ghl_col, meta_col, hp_col, user_id: str, query: dict) -> Optional[dict]:
    """One client's lead stages as Mongo conditions on ghl_contacts, or None if too big.

    `meta` and `called` live on other collections, so they become
    `match_keys: {$in: [...]}` over exactly the keys the enrichment step joins
    on: a Meta lead (`facebook_leads`) or a call-centre lead with at least one
    call (`hotprospector_leads`, `lead_data.call_logs_count > 0`) of this user
    sharing a match key. Only keys of this client's contacts under `query` are
    looked up, and only keys are fetched (distinct).

    `closed` / `lost` / `called` / `crm` partition the contacts: closed has a
    won opportunity; lost has opportunities, all lost or abandoned; called and
    crm split the rest on the call keys (contacts with no opportunities or no
    match keys land in crm). `meta` overlaps them.
    """
    contact_keys = [k for k in await ghl_col.distinct("match_keys", query) if isinstance(k, str) and k]
    if len(contact_keys) > LEAD_STAGE_MAX_KEYS:
        logger.warning(
            "unified leads: %d match keys exceeds %d, lead stages skipped", len(contact_keys), LEAD_STAGE_MAX_KEYS,
        )
        return None
    meta_keys: list = []
    called_keys: list = []
    if contact_keys:
        meta_raw, called_raw = await asyncio.gather(
            meta_col.distinct("match_keys", {"user_id": user_id, "match_keys": {"$in": contact_keys}}),
            hp_col.distinct("match_keys", {
                "user_id": user_id, "match_keys": {"$in": contact_keys},
                "lead_data.call_logs_count": {"$gt": 0},
            }),
        )
        wanted = set(contact_keys)
        # distinct returns every key of the matched docs; keep the client's.
        meta_keys = sorted(wanted.intersection(k for k in meta_raw if isinstance(k, str)))
        called_keys = sorted(wanted.intersection(k for k in called_raw if isinstance(k, str)))

    won = {"contact_data.opportunities": {"$elemMatch": {"status": {"$regex": "^won$", "$options": "i"}}}}
    lost = {
        "contact_data.opportunities.0": {"$exists": True},
        "contact_data.opportunities": {"$not": {"$elemMatch": {
            "status": {"$not": re.compile(r"^(lost|abandoned)$", re.IGNORECASE)},
        }}},
    }
    still_open = {"$nor": [won, lost]}
    return {
        "meta": {"match_keys": {"$in": meta_keys}},
        "crm": {"$and": [still_open, {"match_keys": {"$nin": called_keys}}]},
        "called": {"$and": [still_open, {"match_keys": {"$in": called_keys}}]},
        "closed": won,
        "lost": lost,
    }


async def _lead_stage_counts(ghl_col, query: dict, conditions: dict) -> dict:
    """{"all", "meta", "crm", "called", "closed", "lost"} over `query`, one $facet aggregation."""
    facets = {"all": [{"$count": "n"}]}
    for name in LEAD_STAGES:
        facets[name] = [{"$match": conditions[name]}, {"$count": "n"}]
    rows = await ghl_col.aggregate([{"$match": query}, {"$facet": facets}]).to_list(1)
    row = rows[0] if rows else {}
    return {name: int(((row.get(name) or [{}])[0]).get("n") or 0) for name in ("all",) + LEAD_STAGES}


@router.get("/api/leads/unified")
async def get_unified_leads(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=15, ge=1, le=500),
    groups: str = Query(default=""),
    start_date: Optional[str] = Query(default=None),
    end_date: Optional[str] = Query(default=None),
    source: List[str] = Query(default=[]),
    tag: List[str] = Query(default=[]),
    opportunity_status: Optional[str] = Query(default=None),
    stage_id: Optional[str] = Query(default=None),
    lead_stage: Optional[str] = Query(default=None),
    current_user: str = Depends(get_current_user),
):
    """
    Unified leads endpoint: returns GHL contacts enriched with Meta and HP data.
    Matches across sources using normalized email/phone match_keys.

    `opportunity_status` (open|won|lost|abandoned) filters the leads list + its
    pagination server-side to contacts that have an opportunity in that status; the
    stats cards stay on the full unfiltered set.

    With exactly one group in `groups`: each opportunity gains `pipelineStageName`
    and `pipelineName`, `meta.pipelines` lists the client's CRM pipelines with a
    per-stage contact count (over the table's filters, ignoring `stage_id`), and
    `stage_id` narrows the table + its paging to contacts with an opportunity in
    that stage. With more or fewer groups, `stage_id` is ignored.

    Also with exactly one group: `meta.lead_stages` counts the contacts per lead
    stage (all, meta, crm, called, closed, lost; see _lead_stage_conditions) over
    the table's filters incl. `stage_id`, ignoring `lead_stage`, and `lead_stage`
    (one of LEAD_STAGES) narrows the table + its paging. `meta.pipelines` stage
    counts follow `lead_stage` (and still ignore `stage_id`). If the stages can't
    be computed, `meta.lead_stages` is omitted and `lead_stage` ignored.
    """
    import time as _time
    pipelines_task = None
    async with get_mongo_client() as mongo_client:
        try:
            start_time = _time.time()
            db = mongo_client[DB_NAME]
            ghl_col = db["ghl_contacts"]
            meta_col = db["facebook_leads"]
            hp_col = db["hotprospector_leads"]

            group_ids = [g.strip() for g in groups.split(",") if g.strip()] if groups else []
            single_group = len(group_ids) == 1
            # Started now so a cold pipeline cache overlaps the contact queries.
            pipelines_task = (
                asyncio.create_task(_group_pipelines(db, current_user, group_ids[0]))
                if single_group else None
            )

            # Build GHL query (same as ghl-paginated)
            query = {"user_id": current_user}
            if group_ids:
                query["client_group_id"] = {"$in": group_ids}
            try:
                date_filter = iso_day_range(start_date, end_date)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if date_filter:
                query["contact_data.dateAdded"] = date_filter

            # ── source filter (EXACT match within comma-separated values) ────
            selected_sources = [unquote(s).strip() for s in source if s.strip()]
            selected_tags = [unquote(t).strip() for t in tag if t.strip()]

            logger.info(f"Selected sources: {selected_sources}")
            logger.info(f"Selected tags: {selected_tags}")

            # Build regex patterns that match exact values within comma-separated strings
            source_conditions = [
                {"contact_data.source": {
                    "$regex": f"(?:^|,\\s*){re.escape(s)}(?:\\s*,|$)",
                    "$options": "i"
                }}
                for s in selected_sources
            ]
            tag_conditions = [
                {"contact_data.tags": {"$elemMatch": {"$regex": f"^{re.escape(t)}$", "$options": "i"}}}
                for t in selected_tags
            ]

            all_filter_conditions = source_conditions + tag_conditions

            if all_filter_conditions:
                and_clauses = []
                base_query = {k: v for k, v in query.items() if k not in ("$and", "$or")}
                query.clear()

                for k, v in base_query.items():
                    and_clauses.append({k: v})

                and_clauses.append({"$or": all_filter_conditions})
                query["$and"] = and_clauses

            logger.info(f"Final MongoDB query: {query}")

            # ── Opportunity-status tab filter (server-side) ──────────────────
            # Filter the leads LIST (and its pagination) to contacts that have at
            # least one opportunity in the selected status. The stats pipelines below
            # keep using the unfiltered `query` so the cards show the full breakdown.
            table_query = query
            if opportunity_status and opportunity_status.strip().lower() != "all":
                opp_cond = {"contact_data.opportunities": {"$elemMatch": {
                    "status": {"$regex": f"^{re.escape(opportunity_status.strip())}$", "$options": "i"}
                }}}
                table_query = {"$and": [query, opp_cond]}

            # ── Pipeline stage + lead stage (single client only) ─────────────
            # Each set of counts ignores its own filter and follows the other,
            # so every choice shows what picking it would list.
            stage_counts: dict = {}
            lead_stages_meta = None
            if single_group:
                stage_cond = (
                    {"contact_data.opportunities.pipelineStageId": stage_id.strip()}
                    if stage_id and stage_id.strip() else None
                )
                lead_cond = None
                try:
                    conditions = await _lead_stage_conditions(ghl_col, meta_col, hp_col, current_user, query)
                    if conditions is not None:
                        counted_q = {"$and": [table_query, stage_cond]} if stage_cond else table_query
                        lead_stages_meta = await _lead_stage_counts(ghl_col, counted_q, conditions)
                        wanted = (lead_stage or "").strip().lower()
                        lead_cond = conditions.get(wanted) if wanted in LEAD_STAGES else None
                except Exception as e:
                    logger.warning("unified leads: lead stages unavailable for group %s: %s", group_ids[0], e)
                    lead_stages_meta = None
                    lead_cond = None
                if lead_cond is not None:
                    table_query = {"$and": [table_query, lead_cond]}
                stage_counts = await _stage_contact_counts(ghl_col, table_query)
                if stage_cond:
                    table_query = {"$and": [table_query, stage_cond]}

            # Paginate GHL contacts (filtered)
            total_contacts = await ghl_col.count_documents(table_query)
            logger.info(f"Total contacts found: {total_contacts}")
            total_pages = max(1, -(-total_contacts // limit))
            skip = (page - 1) * limit

            contact_docs = await ghl_col.find(table_query).sort(
                "contact_data.dateAdded", -1
            ).skip(skip).limit(limit).to_list(limit)

            # Collect all match_keys from this page
            all_keys = set()
            for doc in contact_docs:
                for key in (doc.get("match_keys") or []):
                    all_keys.add(key)

            # Parallel lookup in Meta and HP collections
            meta_matches = {}
            hp_matches = {}

            if all_keys:
                keys_list = list(all_keys)
                meta_q = {"user_id": current_user, "match_keys": {"$in": keys_list}}
                hp_q = {"user_id": current_user, "match_keys": {"$in": keys_list}}

                meta_docs, hp_docs = await asyncio.gather(
                    meta_col.find(meta_q).to_list(None),
                    hp_col.find(hp_q).to_list(None),
                )

                # Build ad→campaign/adset lookup from facebook_cache
                ad_to_meta = {}
                ad_name_to_meta = {}
                if True:
                    group_docs = await db["client_groups"].find(
                        {"user_id": current_user},
                        {
                            # Only id -> name maps are built below, which is
                            # exactly what facebook_cache.entities holds — and
                            # it holds it once rather than per preset. Falls
                            # back to the legacy maximum bucket for groups not
                            # yet refreshed since the split.
                            "facebook_cache.entities": 1,
                            "facebook_cache.maximum.ads": 1,
                            "facebook_cache.maximum.campaigns": 1,
                            "facebook_cache.maximum.adsets": 1,
                        }
                    ).to_list(None)
                    for gdoc in group_docs:
                        fb = gdoc.get("facebook_cache") or {}
                        preset = fb.get("entities") or fb.get("maximum") or {}
                        camp_map = {
                            c["id"]: c.get("name", "")
                            for c in (preset.get("campaigns") or [])
                        }
                        adset_map = {
                            a["id"]: {"name": a.get("name", ""), "campaign_id": a.get("campaign_id", "")}
                            for a in (preset.get("adsets") or [])
                        }
                        for ad in (preset.get("ads") or []):
                            cid = ad.get("campaign_id", "")
                            asid = ad.get("adset_id", "")
                            resolution = {
                                "campaign_name": camp_map.get(cid, ""),
                                "campaign_id": cid,
                                "adset_name": adset_map.get(asid, {}).get("name", ""),
                                "adset_id": asid,
                                "ad_name": ad.get("name", ""),
                            }
                            aid = ad.get("id")
                            if aid:
                                ad_to_meta[aid] = resolution
                            aname = ad.get("name")
                            if aname:
                                ad_name_to_meta[aname] = resolution

                for md in meta_docs:
                    ld = md.get("lead_data", {})
                    campaign_name = ld.get("campaign_name") or ""
                    adset_name = ld.get("adset_name") or ""
                    campaign_id = ld.get("campaign_id") or ""
                    adset_id = ld.get("adset_id") or ""
                    ad_id = ld.get("ad_id") or ""

                    if not campaign_name or not adset_name:
                        resolved = None
                        if ad_id and ad_id in ad_to_meta:
                            resolved = ad_to_meta[ad_id]
                        elif ld.get("ad_name") and ld["ad_name"] in ad_name_to_meta:
                            resolved = ad_name_to_meta[ld["ad_name"]]
                        if resolved:
                            if not campaign_name:
                                campaign_name = resolved.get("campaign_name", "")
                                campaign_id = resolved.get("campaign_id", "") or campaign_id
                            if not adset_name:
                                adset_name = resolved.get("adset_name", "")
                                adset_id = resolved.get("adset_id", "") or adset_id
                            if not ad_id:
                                ad_id = resolved.get("ad_id", "") if "ad_id" in resolved else ad_id

                    enrichment = {
                        "campaign_name": campaign_name,
                        "campaign_id": campaign_id,
                        "ad_name": ld.get("ad_name", ""),
                        "ad_id": ad_id,
                        "adset_name": adset_name,
                        "adset_id": adset_id,
                        "created_time": ld.get("created_time", ""),
                        "form_id": ld.get("form_id", ""),
                    }
                    for key in (md.get("match_keys") or []):
                        meta_matches[key] = enrichment

                for hd in hp_docs:
                    ld = hd.get("lead_data", {})
                    enrichment = {
                        "call_logs_count": ld.get("call_logs_count", 0),
                        "last_call_date": "",
                    }
                    calls = ld.get("call_logs") or []
                    if calls:
                        enrichment["last_call_date"] = calls[0].get("call_time", "")
                    for key in (hd.get("match_keys") or []):
                        hp_matches[key] = enrichment

            # ── Stats (lead/contact counts + lead-filtered opportunity stats) ──
            #
            # `lead_count` / `contact_count`: total contacts under the current
            # filter, bucketed by Birdy's lead/contact classification
            # (services/contact_classifier.py). Powers the top row of cards
            # added to the Leads page.
            #
            # `opportunity_stats`: opportunities for contacts where
            # `lead_type == "lead"` ONLY — bottom row of cards is now lead-
            # filtered per product decision (2026-06-01). The previous version
            # used a pre-aggregated ghl_opp_cache that has no lead_type
            # dimension, so we recompute from ghl_contacts here. Cost is
            # bounded by the contact count under filter.
            count_pipeline = [
                {"$match": query},
                {"$group": {"_id": "$lead_type", "count": {"$sum": 1}}},
            ]
            lead_count = 0
            contact_count = 0
            async for row in ghl_col.aggregate(count_pipeline):
                bucket = row.get("_id")
                cnt = int(row.get("count") or 0)
                if bucket == "lead":
                    lead_count += cnt
                else:
                    # Treat null / "contact" / any legacy value as "contact"
                    contact_count += cnt

            opportunity_stats = {"won": 0, "lost": 0, "open": 0, "abandoned": 0}
            total_value = 0.0
            opp_pipeline = [
                {"$match": {**query, "lead_type": "lead"}},
                {"$unwind": "$contact_data.opportunities"},
                {"$group": {
                    "_id": "$contact_data.opportunities.status",
                    "count": {"$sum": 1},
                    "value": {"$sum": {
                        "$ifNull": ["$contact_data.opportunities.monetaryValue", 0]
                    }},
                }},
            ]
            async for row in ghl_col.aggregate(opp_pipeline):
                status = (row.get("_id") or "").lower()
                cnt = int(row.get("count") or 0)
                if status in opportunity_stats:
                    opportunity_stats[status] = cnt
                if status == "won":
                    total_value += float(row.get("value") or 0)

            total_opportunities = sum(opportunity_stats.values())

            # ── Top missing-email client group (Lead Hub insight card) ───────
            #
            # Names the client group with the most contacts missing an email,
            # under the same filter as everything else above. Only meaningful
            # as a *comparison* across groups — with exactly one group_id
            # selected there is nothing to compare it to, so it's left null
            # rather than reporting "the worst of one".
            top_missing_email_group = None
            if len(group_ids) != 1:
                missing_email_pipeline = [
                    {"$match": {
                        **query,
                        "$or": [
                            {"contact_data.email": {"$exists": False}},
                            {"contact_data.email": None},
                            {"contact_data.email": ""},
                        ],
                    }},
                    {"$group": {"_id": "$client_group_name", "count": {"$sum": 1}}},
                    {"$sort": {"count": -1}},
                    {"$limit": 1},
                ]
                async for row in ghl_col.aggregate(missing_email_pipeline):
                    if row.get("_id") and row.get("count"):
                        top_missing_email_group = {"name": row["_id"], "count": int(row["count"])}

            # ── Pipelines (single client only) ───────────────────────────────
            pipelines_meta = None
            stage_names: dict = {}
            if pipelines_task is not None:
                pipelines_meta = []
                for p in await pipelines_task:
                    if not p.get("stages"):
                        continue
                    pipelines_meta.append({
                        "id": p["id"],
                        "name": p.get("name"),
                        "stages": [
                            {"id": st["id"], "name": st.get("name"), "count": stage_counts.get(st["id"], 0)}
                            for st in p["stages"]
                        ],
                    })
                    for st in p["stages"]:
                        stage_names[st["id"]] = (st.get("name"), p.get("name"))

            def _opps_out(opps):
                if not single_group:
                    return opps
                out = []
                for o in opps:
                    if not isinstance(o, dict):
                        out.append(o)
                        continue
                    stage_name, pipeline_name = stage_names.get(o.get("pipelineStageId"), (None, None))
                    out.append({**o, "pipelineStageName": stage_name, "pipelineName": pipeline_name})
                return out

            # Format contacts with enrichment
            contacts = []
            for doc in contact_docs:
                contact = doc.get("contact_data", {})
                doc_keys = doc.get("match_keys") or []

                has_meta = any(k in meta_matches for k in doc_keys)
                has_hp = any(k in hp_matches for k in doc_keys)

                meta_enrich = None
                hp_enrich = None
                for k in doc_keys:
                    if k in meta_matches and not meta_enrich:
                        meta_enrich = meta_matches[k]
                    if k in hp_matches and not hp_enrich:
                        hp_enrich = hp_matches[k]

                if meta_enrich and (not meta_enrich.get("campaign_name") or not meta_enrich.get("adset_name")):
                    attr = contact.get("attributionSource") or {}
                    if not meta_enrich.get("campaign_name") and attr.get("campaign"):
                        meta_enrich["campaign_name"] = attr["campaign"]
                    if not meta_enrich.get("campaign_id") and attr.get("campaignId"):
                        meta_enrich["campaign_id"] = attr["campaignId"]
                    if not meta_enrich.get("adset_name") and attr.get("utmMedium"):
                        meta_enrich["adset_name"] = attr["utmMedium"]
                    if not meta_enrich.get("ad_name") and attr.get("utmContent"):
                        meta_enrich["ad_name"] = attr["utmContent"]
                    if not meta_enrich.get("ad_id") and attr.get("adId"):
                        meta_enrich["ad_id"] = attr["adId"]

                # Normalize email
                email = contact.get("email")
                if not email or (isinstance(email, str) and not email.strip()):
                    email = f"no_email_ghl_{contact.get('id')}"
                elif isinstance(email, str):
                    email = email.strip().lower()

                # Normalize name
                contact_name = contact.get("contactName", "") or ""
                if not contact_name:
                    first = (contact.get("firstName") or "").strip()
                    last = (contact.get("lastName") or "").strip()
                    contact_name = f"{first} {last}".strip() or "Unknown"

                formatted = {
                    "contactId": contact.get("id"),
                    "contactName": contact_name,
                    "firstName": contact.get("firstName") or "",
                    "lastName": contact.get("lastName") or "",
                    "email": email,
                    "phone": contact.get("phone") or "",
                    "locationId": doc.get("location_id"),
                    "groupName": doc.get("client_group_name", "Unknown Group"),
                    "dateAdded": contact.get("dateAdded") or "",
                    "dateUpdated": contact.get("dateUpdated") or "",
                    "dateOfBirth": contact.get("dateOfBirth") or "",
                    "tags": contact.get("tags") or [],
                    "source": contact.get("source") or "",
                    # `type` reflects Birdy's lead/contact classification, NOT GHL's
                    # raw contact type. Rule: Facebook paid social == "lead", else
                    # "contact". See services/contact_classifier.py.
                    "type": classify_contact_type(contact),
                    "contactType": classify_contact_type(contact),
                    "address1": contact.get("address1") or "",
                    "city": contact.get("city") or "",
                    "state": contact.get("state") or "",
                    "postalCode": contact.get("postalCode") or "",
                    "country": contact.get("country") or "",
                    "timezone": contact.get("timezone") or "",
                    "companyName": contact.get("companyName") or "",
                    "website": contact.get("website") or "",
                    "businessId": contact.get("businessId") or "",
                    "dnd": contact.get("dnd", False),
                    "dndSettings": contact.get("dndSettings") or {},
                    "customFields": contact.get("customFields") or [],
                    "followers": contact.get("followers") or [],
                    "assignedTo": contact.get("assignedTo") or "",
                    "opportunities": _opps_out(contact.get("opportunities") or []),
                    "attributionSource": contact.get("attributionSource") or {},
                    "lastAttributionSource": contact.get("lastAttributionSource") or {},
                    "sources": {
                        "ghl": True,
                        "meta": has_meta,
                        "hp": has_hp,
                    },
                    "meta_enrichment": meta_enrich,
                    "hp_enrichment": hp_enrich,
                }
                contacts.append(formatted)

            elapsed = _time.time() - start_time

            meta_extra = {"pipelines": pipelines_meta} if pipelines_meta is not None else {}
            if lead_stages_meta is not None:
                meta_extra["lead_stages"] = lead_stages_meta
            return {
                "contacts": contacts,
                "meta": {
                    **meta_extra,
                    "total_contacts": total_contacts,
                    "current_page": page,
                    "total_pages": total_pages,
                    "per_page": limit,
                    "returned": len(contacts),
                    "has_next": page < total_pages,
                    "has_prev": page > 1,
                    "sort_order": "newest_first",
                    "date_filtered": bool(start_date or end_date),
                    "start_date": start_date,
                    "end_date": end_date,
                    "stats": {
                        "lead_count": lead_count,
                        "contact_count": contact_count,
                        "total_opportunities": total_opportunities,
                        "won": opportunity_stats["won"],
                        "lost": opportunity_stats["lost"],
                        "open": opportunity_stats["open"],
                        "abandoned": opportunity_stats["abandoned"],
                        "conversion_rate": round(
                            (opportunity_stats["won"] / total_opportunities) * 100, 1
                        ) if total_opportunities > 0 else 0,
                        "total_value": round(total_value, 2),
                        "top_missing_email_group": top_missing_email_group,
                    },
                },
                "message": f"Retrieved {len(contacts)} unified leads (newest first)",
                "performance": {
                    "response_time_ms": int(elapsed * 1000),
                    "source": "unified",
                },
            }

        except Exception as e:
            logger.error(f"Error fetching unified leads: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Failed to fetch unified leads: {str(e)}")
        finally:
            if pipelines_task is not None and not pipelines_task.done():
                pipelines_task.cancel()


# ---------------------------------------------------------------------------
# PATCH /api/client-groups/{group_id}/meta-campaigns
# ---------------------------------------------------------------------------

@router.patch("/api/client-groups/{group_id}/meta-campaigns")
async def update_meta_campaigns(
    group_id: str,
    request: MetaCampaignsRequest,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user),
):
    """
    Save which campaigns of its Meta ad account this group owns (null = all).

    Siblings still on "all" are split to the remainder (`converted`). Every
    group whose selection changed has its Meta cache cleared and a refresh
    started; until it lands the detail endpoint serves an empty, syncing block.
    """
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        group = await db.client_groups.find_one(
            {"id": group_id, "user_id": current_user},
            {"_id": 0, "id": 1, "meta_ad_account_id": 1},
        )
        if not group:
            raise HTTPException(status_code=404, detail="Client group not found")
        ad_account_id = group.get("meta_ad_account_id")
        if not ad_account_id:
            raise HTTPException(status_code=400, detail="This client has no Meta ad account")

        live_campaigns = await _live_account_campaigns(current_user, ad_account_id, mongo_client)
        try:
            applied = await meta_scope_svc.apply_selection(
                db, current_user, group_id, request.campaign_ids, live_campaigns
            )
        except LookupError:
            raise HTTPException(status_code=404, detail="Client group not found")
        except meta_scope_svc.ScopeConflict as e:
            raise HTTPException(status_code=409, detail=e.message)

        await _store_account_campaigns(db, current_user, ad_account_id, live_campaigns)
        await _schedule_meta_refreshes(
            db, background_tasks, current_user, applied["changed_group_ids"]
        )

        saved = await db.client_groups.find_one(
            {"id": group_id, "user_id": current_user},
            {"_id": 0, "id": 1, "meta_ad_account_id": 1, "meta_campaign_ids": 1,
             "meta_account_campaigns": 1},
        )
        others = await meta_scope_svc.siblings(
            db, current_user, ad_account_id, exclude_group_id=group_id
        )
        return {
            "meta_campaign_ids": saved.get("meta_campaign_ids"),
            "converted": applied["converted"],
            "meta_scope": meta_scope_svc.scope_summary(saved, others),
        }


# ---------------------------------------------------------------------------
# POST /api/client-groups/{group_id}/refresh/{integration}
# ---------------------------------------------------------------------------

@router.post("/api/client-groups/{group_id}/refresh/{integration}")
async def refresh_integration_data(
    group_id: str,
    integration: str,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user),
):
    """Kick off a full invalidate + refresh for a single integration on a group."""
    if integration not in ("meta", "ghl"):
        raise HTTPException(status_code=400, detail="integration must be 'meta' or 'ghl'")

    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        group = await db.client_groups.find_one({"id": group_id, "user_id": current_user})
        if not group:
            raise HTTPException(status_code=404, detail="Client group not found")

        await refresh_svc.claim_refresh(db, group_id, integration)

    background_tasks.add_task(_run_refresh, group_id, integration, current_user, group)
    return {"status": "started", "integration": integration}


async def _run_refresh(group_id: str, integration: str, user_id: str, group: dict):
    """Background task: full invalidate + refresh for one integration."""
    await refresh_svc.run_refresh(group_id, integration, user_id, group)


# ---------------------------------------------------------------------------
# GET /api/client-groups/{group_id}/refresh-status
# ---------------------------------------------------------------------------

@router.get("/api/client-groups/{group_id}/refresh-status")
async def get_refresh_status(
    group_id: str,
    current_user: str = Depends(get_current_user),
):
    """Poll the refresh status for a group's integrations."""
    async with get_mongo_client() as mongo_client:
        status = await refresh_svc.get_refresh_status(mongo_client, group_id, current_user)
        if status is None:
            raise HTTPException(status_code=404, detail="Client group not found")
        return status


# ---------------------------------------------------------------------------
# DELETE /api/client-groups/{group_id}
# ---------------------------------------------------------------------------

@router.delete("/api/client-groups/{group_id}")
async def delete_client_group(
    group_id: str,
    current_user: str = Depends(get_current_user),
):
    """
    Permanently delete a client group and all associated data:
      1. GHL contacts (ghl_contacts collection)
      2. The client group document itself
      3. Its own lines on the agency Context (agency_context)
    """
    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]
            client_groups_collection = db["client_groups"]

            # Verify ownership
            group = await client_groups_collection.find_one(
                {"id": group_id, "user_id": current_user},
                {"id": 1, "name": 1, "meta_ad_account_id": 1},
            )
            if not group:
                raise HTTPException(status_code=404, detail="Client group not found")

            group_name = group.get("name", group_id)

            # Read before the delete: the group's cached ads help place lead
            # rows that were stored without a campaign id.
            ad_campaigns = None
            if group.get("meta_ad_account_id"):
                try:
                    ad_campaigns = await meta_scope_svc.account_ad_campaigns(
                        db, current_user, group["meta_ad_account_id"]
                    )
                except Exception as e:
                    logger.warning(f"Could not read ad map before deleting {group_id}: {e}")

            # 1. Delete all GHL contacts for this group
            contacts_result = await db["ghl_contacts"].delete_many(
                {"user_id": current_user, "client_group_id": group_id}
            )
            logger.info(
                f"Deleted {contacts_result.deleted_count} GHL contacts "
                f"for group {group_id} ('{group_name}')"
            )

            # 2. Delete the client group itself
            await client_groups_collection.delete_one(
                {"id": group_id, "user_id": current_user}
            )
            logger.info(f"Deleted client group {group_id} ('{group_name}') for user {current_user}")

            # 3. Its own lines on the agency Context (services/agency_context.py). The group is
            # already gone, so a failure here is logged, never a 500.
            context_removed = 0
            try:
                from services.agency_context import delete_client_lines
                context_removed = await delete_client_lines(db, current_user, group_id)
            except Exception as e:
                logger.error(f"Context clean-up after deleting {group_id} failed: {e}", exc_info=True)

            # Its Meta leads go to whichever sibling owns their campaigns now,
            # or become unassigned. The siblings keep their own selections.
            # The group is already gone, so a failure here must not turn a
            # successful delete into a 500; the next selection save or delete
            # on the account reassigns again.
            if group.get("meta_ad_account_id"):
                try:
                    await meta_scope_svc.on_group_deleted(
                        db, current_user, group["meta_ad_account_id"], ad_campaigns
                    )
                except Exception as e:
                    logger.error(
                        f"Lead reassignment after deleting {group_id} failed: {e}",
                        exc_info=True,
                    )

            return {
                "success": True,
                "message": f"Client group '{group_name}' and all associated data have been deleted",
                "deleted": {
                    "group_id": group_id,
                    "ghl_contacts_removed": contacts_result.deleted_count,
                    "context_lines_removed": context_removed,
                },
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error deleting client group {group_id}: {str(e)}", exc_info=True)
            raise HTTPException(
                status_code=500,
                detail=f"Failed to delete client group: {str(e)}",
            )

# ---------------------------------------------------------------------------
# PATCH /api/client-groups/{group_id}/client-status
# ---------------------------------------------------------------------------

@router.patch("/api/client-groups/{group_id}/name")
async def rename_client_group(
    group_id: str,
    request: RenameClientRequest,
    current_user: str = Depends(get_current_user),
):
    """Rename a client group and the copies of its name on other records."""
    try:
        name = client_rename_svc.clean_name(request.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        group = await db["client_groups"].find_one_and_update(
            {"id": group_id, "user_id": current_user},
            {"$set": {"name": name, "updated_at": datetime.now()}},
            projection={"id": 1, "user_id": 1, "name": 1, "ghl_location_id": 1},
        )
        if not group:
            raise HTTPException(status_code=404, detail="Client group not found")

        # The name is already saved, and Meta and GHL syncs stamp it on their
        # records again, so a failure here must not report the rename as failed.
        try:
            await client_rename_svc.update_name_copies(db, group, group.get("name") or "", name)
        except Exception as e:
            logger.error(f"Name copies not updated after renaming {group_id}: {e}", exc_info=True)

    return {"message": "Client renamed", "name": name}


@router.patch("/api/client-groups/{group_id}/client-status")
async def update_client_status(
    group_id: str,
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """Update the client_status (Active / Inactive) for a client group"""
    async with get_mongo_client() as mongo_client:
        try:
            body = await request.json()
            client_status = body.get("client_status", "").strip()

            if client_status not in ("Active", "Inactive"):
                raise HTTPException(
                    status_code=400,
                    detail="client_status must be 'Active' or 'Inactive'",
                )

            db = mongo_client[DB_NAME]
            result = await db["client_groups"].update_one(
                {"id": group_id, "user_id": current_user},
                {"$set": {"client_status": client_status, "updated_at": datetime.now()}},
            )

            if result.matched_count == 0:
                raise HTTPException(status_code=404, detail="Client group not found")

            return {"message": "Client status updated successfully", "client_status": client_status}

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error updating client status: {str(e)}")
            raise HTTPException(status_code=500, detail=f"Failed to update client status: {str(e)}")

# ---------------------------------------------------------------------------
# PATCH /api/client-groups/call-log-provider
# ---------------------------------------------------------------------------

CALL_LOG_PROVIDERS = ("ghl", "hotprospector", NO_CALL_CENTRE)


@router.patch("/api/client-groups/call-log-provider")
async def update_call_log_provider(
    request: Request,
    current_user: str = Depends(get_current_user),
):
    """
    Set which call centre one or more clients use: "hotprospector", "ghl" or
    "none".

    The choice was only ever asked when a client was created, so a client set
    to "none" during onboarding stayed "none" after the agency connected
    HotProspector — the Sales Hub kept saying "call centre not available" with
    no way to change it. Body: {"group_ids": [...], "provider": "..."}.

    Switching to HotProspector requires the account to have it connected, and
    clears the client's HotProspector refresh stamp so the next hp-tick (every
    minute) pulls its call history straight away.
    """
    body = await request.json()
    provider = str(body.get("provider") or "").strip().lower()
    group_ids = body.get("group_ids") or []

    if provider not in CALL_LOG_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail="provider must be one of: " + ", ".join(CALL_LOG_PROVIDERS),
        )
    if not isinstance(group_ids, list) or not group_ids or not all(isinstance(g, str) for g in group_ids):
        raise HTTPException(status_code=400, detail="group_ids must be a non-empty list of client ids")

    async with get_mongo_client() as mongo_client:
        if provider == "hotprospector":
            if not await get_hotprospector_credentials(current_user, mongo_client):
                raise HTTPException(
                    status_code=400,
                    detail="Connect HotProspector in Settings → Integrations first.",
                )

        update = {"call_log_provider": provider, "updated_at": datetime.now()}
        if provider == "hotprospector":
            update.update({"last_hp_refresh": None, "hp_refresh_status": None})

        db = mongo_client[DB_NAME]
        result = await db["client_groups"].update_many(
            {"id": {"$in": group_ids[:500]}, "user_id": current_user},
            {"$set": update},
        )

    logger.info(
        "call_log_provider=%s for %d of %d groups (%s)",
        provider, result.matched_count, len(group_ids), current_user,
    )
    return {"provider": provider, "updated": result.matched_count}


# ---------------------------------------------------------------------------
# GET /api/leads/filter-options
# ---------------------------------------------------------------------------

@router.get("/api/leads/filter-options")
async def get_leads_filter_options(
        groups: str = Query(default=""),
        start_date: Optional[str] = Query(default=None),
        end_date: Optional[str] = Query(default=None),
        current_user: str = Depends(get_current_user),
):
    """
    Return distinct filter values for the FilterPanel component.

      sources  — atomic values split from GHL's comma-separated source strings
      types    — distinct contactType values
      tags     — distinct tag strings

    All three DB lookups run in parallel.

    Query params
    ------------
    groups     : comma-separated client_group_id values (omit = all groups)
    start_date : YYYY-MM-DD  inclusive lower bound on dateAdded
    end_date   : YYYY-MM-DD  inclusive upper bound on dateAdded
    """
    async with get_mongo_client() as mongo_client:
        try:
            db = mongo_client[DB_NAME]
            ghl_col = db["ghl_contacts"]

            # ── group IDs ────────────────────────────────────────────────────
            group_ids = [g.strip() for g in groups.split(",") if g.strip()] if groups else []

            # ── base match ───────────────────────────────────────────────────
            match_q: dict = {"user_id": current_user}
            if group_ids:
                match_q["client_group_id"] = {"$in": group_ids}

            # ── date filter ──────────────────────────────────────────────────
            try:
                date_filter = iso_day_range(start_date, end_date)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            if date_filter:
                match_q["contact_data.dateAdded"] = date_filter

            # ── sources pipeline ─────────────────────────────────────────────
            # Splits "Facebook, Google" → ["Facebook", "Google"] inside Mongo
            # so the FilterPanel receives clean atomic values.
            sources_pipeline = [
                {"$match": {
                    **match_q,
                    "contact_data.source": {
                        "$exists": True,
                        "$type": "string",
                        "$ne": "",
                    },
                }},
                {"$addFields": {
                    "_src_trimmed": {"$trim": {"input": "$contact_data.source"}},
                }},
                {"$project": {
                    "_src_parts": {"$split": ["$_src_trimmed", ","]},
                }},
                {"$unwind": "$_src_parts"},
                {"$project": {
                    "_src": {"$trim": {"input": "$_src_parts"}},
                }},
                {"$match": {"_src": {"$ne": ""}}},
                {"$group": {"_id": "$_src"}},
                {"$sort": {"_id": 1}},
            ]

            # ── tags pipeline ────────────────────────────────────────────────
            tags_pipeline = [
                {"$match": {
                    **match_q,
                    "contact_data.tags": {
                        "$exists": True,
                        "$not": {"$size": 0},
                    },
                }},
                {"$unwind": "$contact_data.tags"},
                {"$match": {
                    "contact_data.tags": {"$type": "string", "$ne": ""},
                }},
                {"$group": {
                    "_id": {"$trim": {"input": "$contact_data.tags"}},
                }},
                {"$match": {"_id": {"$ne": ""}}},
                {"$sort": {"_id": 1}},
            ]

            # ── run all three in parallel ────────────────────────────────────
            types_raw, sources_docs, tags_docs = await asyncio.gather(
                ghl_col.distinct("contact_data.contactType", match_q),
                ghl_col.aggregate(sources_pipeline).to_list(None),
                ghl_col.aggregate(tags_pipeline).to_list(None),
            )

            def _clean(lst):
                return sorted({
                    v.strip()
                    for v in lst
                    if v and isinstance(v, str) and v.strip()
                })

            sources = sorted({
                doc["_id"] for doc in sources_docs if doc.get("_id")
            })
            tags = sorted({
                doc["_id"] for doc in tags_docs if doc.get("_id")
            })
            types = _clean(types_raw)

            logger.info(
                f"filter-options [user={current_user}, groups={group_ids or 'all'}] "
                f"→ {len(sources)} sources, {len(types)} types, {len(tags)} tags"
            )

            return {
                "sources": sources,
                "types": types,
                "tags": tags,
            }

        except Exception as e:
            logger.error(f"Error fetching filter options: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))