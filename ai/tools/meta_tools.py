import asyncio

from integrations.facebook_utils.lead_fields import contact_fields
from ai.tools.registry import registry
from ai.tools.derived_metrics import enrich
from ai.config import MAX_RESULT_ITEMS
from core.utils import mongo_to_dict
from core.constants import agency_today as _agency_today
from services.facebook_cache_shape import read_preset


def _build_insights_query(user_id, start_date=None, end_date=None, group_ids=None):
    query = {"user_id": user_id}
    if group_ids:
        query["client_group_id"] = {"$in": group_ids}
    if start_date or end_date:
        date_filter = {}
        if start_date:
            date_filter["$gte"] = start_date
        if end_date:
            date_filter["$lte"] = end_date
        query["date_start"] = date_filter
    return query


async def _legacy_insights_query(db, user_id, start_date=None, end_date=None, group_ids=None):
    """
    Query for the legacy per-day insights collections, or None if nothing may be read.

    Those rows were stored per ad account before campaign scoping and cover
    every campaign on it, so they are wrong for a group with chosen campaigns
    (meta_campaign_ids not None). Such groups are left out; their answer is
    their own cache, which is empty until the scoped refresh fills it.
    """
    scoped_q = {"user_id": user_id, "meta_campaign_ids": {"$ne": None}}
    if group_ids:
        scoped_q["id"] = {"$in": group_ids}
    scoped = [g["id"] for g in await db["client_groups"].find(
        scoped_q, {"_id": 0, "id": 1}).to_list(None)]

    query = _build_insights_query(user_id, start_date, end_date, group_ids)
    if scoped:
        if group_ids:
            allowed = [g for g in group_ids if g not in set(scoped)]
            if not allowed:
                return None
            query["client_group_id"] = {"$in": allowed}
        else:
            query["client_group_id"] = {"$nin": scoped}
    return query


_EMPTY_INSIGHTS = {
    "insights": [], "total": 0,
    "note": "Meta data for the selected campaigns is still syncing.",
}


async def _legacy_insights(db, collection, user_id, start_date, end_date, group_ids):
    query = await _legacy_insights_query(db, user_id, start_date, end_date, group_ids)
    if query is None:
        return dict(_EMPTY_INSIGHTS)
    cursor = db[collection].find(query, _PROJECTION).sort("date_start", -1).limit(MAX_RESULT_ITEMS)
    docs = await cursor.to_list(length=MAX_RESULT_ITEMS)
    return {"insights": [_flatten_insight(d) for d in docs], "total": len(docs)}


def _flatten_insight(doc):
    """Extract key metrics from insight_data into a flat dict for the AI."""
    data = doc.get("insight_data", {})
    flat = {
        "campaign_id": doc.get("campaign_id") or data.get("campaign_id"),
        "campaign_name": doc.get("campaign_name") or data.get("campaign_name"),
        "adset_id": doc.get("adset_id") or data.get("adset_id"),
        "adset_name": doc.get("adset_name") or data.get("adset_name"),
        "ad_id": doc.get("ad_id") or data.get("ad_id"),
        "ad_name": doc.get("ad_name") or data.get("ad_name"),
        "date_start": doc.get("date_start"),
        "client_group_id": doc.get("client_group_id"),
        "client_group_name": doc.get("client_group_name"),
        "spend": data.get("spend"),
        "impressions": data.get("impressions"),
        "clicks": data.get("clicks"),
        "ctr": data.get("ctr"),
        "cpc": data.get("cpc"),
        "cpm": data.get("cpm"),
        "reach": data.get("reach"),
        "results": data.get("results"),
    }
    return enrich(flat)


# Only fetch the fields we need from MongoDB
_PROJECTION = {
    "_id": 0, "campaign_id": 1, "campaign_name": 1, "adset_id": 1,
    "adset_name": 1, "ad_id": 1, "ad_name": 1, "date_start": 1,
    "client_group_id": 1, "client_group_name": 1, "insight_data": 1,
}


# ---------------------------------------------------------------------------
# Helpers: read from facebook_cache on client_groups (where the data lives)
# ---------------------------------------------------------------------------

_LIVE_LEVEL = {"campaigns": "campaign", "adsets": "adset", "ads": "ad"}
LIVE_CONCURRENCY = 4
# Each child level's parent: an ad set's campaign, an ad's ad set (M8 reconciliation).
_PARENT = {"adsets": ("campaigns", "campaign_id"), "ads": ("adsets", "adset_id")}


def _range_of(start_date, end_date):
    """(start, end) ISO strings, end defaulting to today; ValueError on a malformed date."""
    from datetime import date as _date
    s = _date.fromisoformat(start_date).isoformat() if start_date else None
    e = _date.fromisoformat(end_date).isoformat() if end_date else _agency_today().isoformat()
    if s and s > e:
        raise ValueError(f"start_date {s} is after end_date {e}")
    return s, e


def _pick_preset(start_date, end_date):
    """
    The cached preset whose real dates are exactly [start_date, end_date], or None.

    This used to map a range to the nearest preset by its LENGTH, so 1-7 Oct and
    1-7 Nov both came back as last_7d's numbers (M1). A cached bucket is used now
    only when its own dates (core.constants.ghl_date_bounds, the same windows the
    refresh fetched) equal the request; anything else is fetched live.
    No dates at all is all time ("maximum").
    """
    from core.constants import META_CACHE_PRESETS, ghl_date_bounds

    if not start_date and not end_date:
        return "maximum"
    try:
        s, e = _range_of(start_date, end_date)
    except ValueError:
        return None
    if not s:
        return None
    for preset in ("today", "yesterday", *[p for p in META_CACHE_PRESETS if p not in ("maximum", "today", "yesterday")]):
        if ghl_date_bounds(preset) == (s, e):
            return preset
    return None


# Ad rows carry the creative: full ad copy and signed image URLs, ~1.7k chars an
# ad. Nineteen ads came to 33k characters against an 8k result budget, so every
# ad-level answer was truncated before the model saw a single number. The model
# needs the numbers and a way to name the ad, not the creative itself.
_CREATIVE_DROP = ("creative_body", "creative_image", "creative_thumbnail", "creative_video_id")


def _spend(r):
    try:
        return float(r.get("spend") or 0)
    except (TypeError, ValueError):
        return 0.0


def _results(r):
    try:
        return float(r.get("results") or 0)
    except (TypeError, ValueError):
        return 0.0


def unlisted_rows(rows: list, parents: list, parent_key: str) -> list:
    """
    One "Unlisted" row per parent whose children don't add up to it (M8: a campaign at
    £116.61 whose only listed ad set had £90.97). Meta leaves deleted and archived
    children out of the nested lists, so their spend was simply missing. The row
    carries the difference, so the children always reconcile to the parent.
    """
    listed = {}
    for r in rows:
        key = (r.get("client_group_id"), r.get(parent_key))
        sp, rs = listed.get(key, (0.0, 0.0))
        listed[key] = (sp + _spend(r), rs + _results(r))
    out = []
    for p in parents:
        gap = _spend(p) - listed.get((p.get("client_group_id"), p.get("id")), (0.0, 0.0))[0]
        if gap <= 0.01:
            continue
        gap_results = max(0.0, _results(p) - listed.get((p.get("client_group_id"), p.get("id")), (0.0, 0.0))[1])
        out.append({
            "id": None, "name": f"Unlisted under {p.get('name') or p.get('id')}",
            parent_key: p.get("id"), "spend": round(gap, 2), "results": round(gap_results, 2),
            "cpl": round(gap / gap_results, 2) if gap_results else None,
            "client_group_id": p.get("client_group_id"), "client_group_name": p.get("client_group_name"),
            "unlisted": True,
            "note": "Spend Meta reports on the parent but on none of its listed children "
                    "(deleted or archived ones, which Meta leaves out of the list).",
        })
    return out


def shape_cached_insights(rows: list, parents: list | None = None, parent_key: str | None = None) -> dict:
    """Biggest spenders first, without the creative payload. Rows past the cut are summed into
    one "other" row and, with `parents`, unlisted children get a row each, so the listed rows
    always add up to the parent and the total (M8)."""
    ordered = sorted(rows, key=_spend, reverse=True)
    extra = unlisted_rows(rows, parents, parent_key) if parents and parent_key else []
    # One client (every client page, most questions): say so once, not per row.
    groups = {(r.get("client_group_id"), r.get("client_group_name")) for r in ordered}
    single = len(groups) == 1
    room = MAX_RESULT_ITEMS - min(len(extra), 3)
    shown, rest = ordered[:room], ordered[room:]
    out = []
    for r in shown + extra:
        row = {}
        for k, v in r.items():
            if k in _CREATIVE_DROP or (single and k in ("client_group_id", "client_group_name")):
                continue
            row[k] = round(v, 2) if isinstance(v, float) else v
        if row.get("cost_per_result") == row.get("cpl"):
            row.pop("cost_per_result", None)
        if isinstance(row.get("creative_title"), str) and len(row["creative_title"]) > 80:
            row["creative_title"] = row["creative_title"][:80] + "…"
        out.append(row)
    if rest:
        rest_spend = sum(_spend(r) for r in rest)
        rest_results = sum(_results(r) for r in rest)
        out.append({
            "id": None, "name": f"Other {len(rest)} rows (smaller spend, not listed)",
            "spend": round(rest_spend, 2), "results": round(rest_results, 2),
            "cpl": round(rest_spend / rest_results, 2) if rest_results else None,
            "rows": len(rest), "other": True,
        })
    shaped = {"insights": out, "total": len(rows), "shown": len(shown), "sorted_by": "spend",
              "total_spend": round(sum(_spend(r) for r in rows) + sum(_spend(r) for r in extra), 2)}
    if extra:
        shaped["unlisted_rows"] = len(extra)
    if single and ordered:
        gid, gname = next(iter(groups))
        shaped["client_group"] = {"id": gid, "name": gname}
    return shaped


async def _cached_levels(db, user_id, preset, levels, group_ids=None):
    """{level: rows} from facebook_cache's `preset` bucket on each client group."""
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": group_ids}

    groups = await db["client_groups"].find(
        query,
        {
            "id": 1, "name": 1,
            # Split shape: identity once, plus this preset's metrics.
            "facebook_cache.entities": 1,
            f"facebook_cache.presets.{preset}": 1,
            # Legacy bucket, for groups not yet refreshed since the split.
            f"facebook_cache.{preset}": 1,
        },
    ).to_list(None)

    out = {level: [] for level in levels}
    for g in groups:
        cache = g.get("facebook_cache", {})
        # read_preset prefers the split shape and falls back to the legacy
        # bucket, so this works either side of the migration. The flat
        # top-level campaigns/adsets/ads are deliberately no longer consulted:
        # they are the ALL-TIME copies, so falling back to them served
        # lifetime rows under whatever window was asked for.
        bucket = read_preset(cache, preset)
        for level in levels:
            for item in bucket.get(level, []) or []:
                item["client_group_id"] = g.get("id")
                item["client_group_name"] = g.get("name")
                enrich(item)
                out[level].append(item)
    return out


async def stale_cache_groups(db, user_id, preset, want: tuple, group_ids=None) -> set:
    """Ids of the clients whose cached `preset` bucket does not cover exactly `want` (start, end): stamped with
    other dates, or unstamped and written when the preset meant other dates (core.constants.bucket_window,
    QA3 W1), or never written. Those are read for the exact window instead, never stated as it."""
    from core.constants import BUCKET_WINDOW_FIELDS, bucket_is_current
    if not want or not want[0]:
        return set()
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": list(group_ids)}
    projection = {"_id": 0, "id": 1, f"facebook_cache.presets.{preset}.window": 1,
                  **{f: 1 for f in BUCKET_WINDOW_FIELDS}}
    docs = await db["client_groups"].find(query, projection).to_list(None)
    return {d.get("id") for d in docs if not bucket_is_current(d, preset, want)}


async def _get_cached_data(db, user_id, level, group_ids=None, start_date=None, end_date=None):
    """
    Rows from the facebook_cache preset whose dates are exactly the request, or [] when no
    preset matches (the caller then goes live). Never a nearer preset's numbers (M1).
    """
    preset = _pick_preset(start_date, end_date)
    if preset is None:
        return []
    return (await _cached_levels(db, user_id, preset, (level,), group_ids))[level]


async def _live_levels(db, user_id, start, end, levels, group_ids=None):
    """({level: rows}, errors) for an arbitrary window, straight from Meta (ai/tools/meta_live_tools.py)."""
    from ai.tools.meta_live_tools import _fetch_insights_live, _get_token_and_groups

    access_token, groups, err = await _get_token_and_groups(db, user_id, group_ids)
    out = {level: [] for level in levels}
    if err and not groups:
        return out, [err]
    errors = []
    # A few accounts at a time: one by one, an agency of 40 clients took over a minute.
    gate = asyncio.Semaphore(LIVE_CONCURRENCY)

    async def fetch(g):
        async with gate:
            from ai.tools.display_money import convert_live
            # In the cached presets' currency, so a live window and a cached one compare (D1).
            return convert_live(await _fetch_insights_live(g["meta_ad_account_id"], access_token, start, end,
                                                           g.get("meta_campaign_ids")), g)

    groups = [g for g in groups if not (g.get("meta_campaign_ids") is not None and len(g["meta_campaign_ids"]) == 0)]
    fetched = await asyncio.gather(*(fetch(g) for g in groups))
    for g, data in zip(groups, fetched):
        if "error" in data:
            errors.append(f"{g.get('name')}: {data['error']}")
            continue
        for level in levels:
            for item in data.get(level, []) or []:
                item["client_group_id"] = g["id"]
                item["client_group_name"] = g["name"]
                enrich(item)
                out[level].append(item)
    return out, errors


async def window_rows(db, user_id, level, start_date=None, end_date=None, group_ids=None, with_parent=False):
    """
    ({level: rows}, window_served, errors) for one window: the cached preset when its dates are
    exactly the request, else Meta live. window_served = {start, end, source} says which, so an
    answer can state the dates it covers (M1). `with_parent` also reads the parent level (an ad
    set's campaigns, an ad's ad sets) for reconciliation.
    """
    try:
        start, end = _range_of(start_date, end_date)
    except ValueError as exc:
        return None, None, [f"Dates must be YYYY-MM-DD: {exc}"]
    levels = (level, _PARENT[level][0]) if with_parent and level in _PARENT else (level,)
    preset = _pick_preset(start_date, end_date)
    if preset is not None:
        from core.constants import ghl_date_bounds
        rows = await _cached_levels(db, user_id, preset, levels, group_ids)
        p_start, p_end = ghl_date_bounds(preset)
        served = {"start": p_start, "end": p_end or end, "source": f"cache:{preset}"}
        stale = await stale_cache_groups(db, user_id, preset, (p_start, p_end or end), group_ids)
        if not stale:
            return rows, served, []
        # A bucket fetched for other dates (an account whose day has not turned yet, a refresh that missed
        # midnight) would be stated as this window: those clients are read live for the exact dates (D2).
        for lv in levels:
            rows[lv] = [r for r in rows[lv] if r.get("client_group_id") not in stale]
        if p_start:
            live, errors = await _live_levels(db, user_id, p_start, p_end or end, levels, sorted(stale))
            for lv in levels:
                rows[lv].extend(live.get(lv) or [])
            return rows, {**served, "live_for": len(stale)}, errors
        return rows, served, []
    if not start:
        return None, None, ["Give a start_date with the end_date, or neither for all time."]
    rows, errors = await _live_levels(db, user_id, start, end, levels, group_ids)
    return rows, {"start": start, "end": end, "source": "meta_live"}, errors


_CHANGE_TOOL = {"ads": "get_ad_changes", "adsets": "get_ad_changes (per ad) or compare_periods with dates",
                "campaigns": "compare_periods with start_a/end_a/start_b/end_b"}


def window_note(level: str, start_date=None, end_date=None) -> str:
    """The note a one-window insight result carries: levels, not changes, and all time when undated."""
    note = (f"These are one window's levels, not changes: never write them as a % change. For changes "
            f"against the previous period call {_CHANGE_TOOL.get(level, 'compare_periods')}.")
    if not start_date and not end_date:
        note = ("No dates were given, so these figures are ALL TIME (since each ad started), not this week. "
                "Pass start_date and end_date for a recent window. " + note)
    return note


async def _insights(db, user_id, level, collection, start_date=None, end_date=None, group_ids=None, preset=None):
    from ai.tools import window_check
    start_date, end_date, preset, err = window_check.resolve(preset, start_date, end_date)
    if err:
        return {"error": err}
    out = await _insights_for(db, user_id, level, collection, start_date, end_date, group_ids)
    return window_check.stamp(out, start_date, end_date, preset)


async def _insights_for(db, user_id, level, collection, start_date, end_date, group_ids):
    rows, served, errors = await window_rows(db, user_id, level, start_date, end_date, group_ids, with_parent=True)
    if rows is None:
        return {"error": errors[0]}
    if rows[level]:
        parent_level, parent_key = _PARENT.get(level, (None, None))
        shaped = shape_cached_insights(rows[level], rows.get(parent_level), parent_key)
        shaped["window_served"] = served
        shaped["note"] = window_note(level, start_date, end_date)
        if errors:
            shaped["errors"] = errors
        return shaped

    # Nothing in the cache or from Meta: the per-day insights collection (never for scoped groups).
    legacy = await _legacy_insights(db, collection, user_id, served["start"], served["end"], group_ids)
    legacy["window_served"] = {**served, "source": "daily_rows" if legacy.get("insights") else served["source"]}
    if legacy.get("insights"):
        legacy["note"] = window_note(level, start_date, end_date)
    if errors:
        legacy["errors"] = errors
    return legacy


# ---------------------------------------------------------------------------
# Tool executors
# ---------------------------------------------------------------------------

async def get_campaign_insights(db, user_id, start_date=None, end_date=None, group_ids=None, preset=None):
    return await _insights(db, user_id, "campaigns", "facebook_campaign_insights", start_date, end_date, group_ids, preset)


async def get_adset_insights(db, user_id, start_date=None, end_date=None, group_ids=None, preset=None):
    return await _insights(db, user_id, "adsets", "facebook_adset_insights", start_date, end_date, group_ids, preset)


async def get_ad_insights(db, user_id, start_date=None, end_date=None, group_ids=None, preset=None):
    return await _insights(db, user_id, "ads", "facebook_ad_insights", start_date, end_date, group_ids, preset)


async def get_facebook_leads(db, user_id, start_date=None, end_date=None, limit=100, group_ids=None):
    limit = min(int(limit), 200)
    query = {"user_id": user_id}
    if group_ids:
        query["client_group_id"] = {"$in": group_ids}
    if start_date or end_date:
        date_filter = {}
        if start_date:
            date_filter["$gte"] = start_date
        if end_date:
            date_filter["$lte"] = end_date + "T23:59:59+9999"
        query["lead_data.created_time"] = date_filter

    cursor = db["facebook_leads"].find(
        query,
        {"lead_data": 1, "lead_id": 1, "client_group_name": 1, "client_group_id": 1},
    ).sort("lead_data.created_time", -1).limit(limit)

    docs = await cursor.to_list(length=limit)
    leads = []
    for doc in docs:
        ld = doc.get("lead_data", {})
        # Leads stored before the sync read a form's own question labels have the name and phone only
        # in field_data.
        name, email, phone = contact_fields(ld.get("field_data"))
        leads.append({
            # The sync stores Meta's lead id as lead_id (on the row and in lead_data), never as "id".
            "lead_id": doc.get("lead_id") or ld.get("lead_id") or ld.get("id"),
            "full_name": ld.get("full_name") or name,
            "email": ld.get("email") or email,
            "phone_number": ld.get("phone_number") or phone,
            "ad_name": ld.get("ad_name", ""),
            "campaign_name": ld.get("campaign_name", ""),
            "created_time": ld.get("created_time", ""),
            "group_name": doc.get("client_group_name", ""),
        })
    return {"leads": leads, "total": len(leads)}


from ai.tools.window_check import PRESET_PARAM  # noqa: E402

# ── Schema definitions ──────────────────────────────────────────────────────

_INSIGHTS_PARAMS = {
    "type": "object",
    "properties": {
        "start_date": {"type": "string", "description": (
            "Start date, YYYY-MM-DD. Leave both dates out only for all-time totals; for any recent or "
            "'this week' question pass the dates (last 7 days = the 7 days ending yesterday).")},
        "end_date": {"type": "string", "description": "End date, YYYY-MM-DD (inclusive)."},
        "preset": PRESET_PARAM,
        "group_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of client group IDs to filter by. Omit to query all groups.",
        },
    },
    "required": [],
}

_LEADS_PARAMS = {
    "type": "object",
    "properties": {
        "start_date": {"type": "string", "description": "Start date in YYYY-MM-DD format"},
        "end_date": {"type": "string", "description": "End date in YYYY-MM-DD format"},
        "limit": {"type": "integer", "description": "Max leads to return (default 100, max 200)"},
        "group_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "List of client group IDs to filter by. Omit to query all groups.",
        },
    },
    "required": [],
}


def register_meta_tools():
    registry.register(
        name="get_campaign_insights",
        description="Get Facebook campaign-level performance metrics (spend, impressions, clicks, CTR, CPC, CPM, results/leads). Uses the cached preset only when its dates are exactly the range asked for, else fetches the range live from Meta; window_served says which dates and source the numbers cover. Rows past the first 20 are summed into one other row, and child spend Meta does not list (deleted or archived) is an Unlisted row, so rows always add up.",
        parameters=_INSIGHTS_PARAMS,
        executor=get_campaign_insights,
    )
    registry.register(
        name="get_adset_insights",
        description="Get Facebook ad set-level performance metrics (spend, impressions, clicks, CTR, CPC, CPM). Uses the cached preset only when its dates are exactly the range asked for, else fetches the range live from Meta; window_served says which dates and source the numbers cover. Rows past the first 20 are summed into one other row, and child spend Meta does not list (deleted or archived) is an Unlisted row, so rows always add up.",
        parameters=_INSIGHTS_PARAMS,
        executor=get_adset_insights,
    )
    registry.register(
        name="get_ad_insights",
        description="Get Facebook individual ad-level performance metrics (spend, impressions, clicks, CTR, CPC, CPM, quality rankings). Uses the cached preset only when its dates are exactly the range asked for, else fetches the range live from Meta; window_served says which dates and source the numbers cover. Rows past the first 20 are summed into one other row, and child spend Meta does not list (deleted or archived) is an Unlisted row, so rows always add up.",
        parameters=_INSIGHTS_PARAMS,
        executor=get_ad_insights,
    )
    registry.register(
        name="get_facebook_leads",
        description="Get Facebook leads with contact info (name, email, phone) and which ad/campaign generated them. Sorted by newest first.",
        parameters=_LEADS_PARAMS,
        executor=get_facebook_leads,
    )
