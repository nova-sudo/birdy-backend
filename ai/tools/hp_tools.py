"""
ai/tools/hp_tools.py
--------------------
HotProspector (call center) chat tool. Reads the per-preset call stats that
services/hp_service.py caches onto each client_group under
`hotprospector_call_cache.{preset}` (same cache-first pattern as the Meta tools
in meta_tools.py — no live HotProspector call here).

Exposes `get_call_center_stats`, which closes the lead-quality funnel past GHL:
it lets the agent see whether an ad's leads are actually reachable (connect rate)
and worked (coverage), so a cheap CPL with a low connect rate is exposed as a
zombie-lead source rather than a win.
"""

from datetime import date, timedelta

from ai.tools.date_args import DateArgError, describe, parse_window, previous_window, window_info
from ai.tools.registry import registry
from services.hp_members import ANSWERED_MIN_SECONDS
from ai.config import MAX_RESULT_ITEMS
from core.constants import META_CACHE_PRESETS

MAX_TREND_DAYS = 90
_SUMMED = ("calls", "inbound", "outbound", "answered", "transfers")


ANSWERED_NOTE = (f"answered_calls are calls of at least {ANSWERED_MIN_SECONDS}s (a voicemail or ring-out also logs "
                 "talk time, so any-talk-time read ~98%); connect_rate = answered / calls. Per rep, "
                 "get_rep_stats gives HotProspector's own answered count, as the Members tab shows it.")


async def _stats_for_dates(db, user_id, start_date, end_date, group_ids):
    """get_call_center_stats for explicit dates, summed from the per-day call rows (`hp_daily_calls`), the
    rows the Sales Coach dashboard draws, so the two agree."""
    try:
        start, end = parse_window(start_date, end_date)
    except DateArgError as e:
        return {"error": str(e)}
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": group_ids}
    groups = await db["client_groups"].find(query, {"id": 1, "name": 1, "hp_daily_calls": 1, "_id": 0}).to_list(None)
    since, until = start.isoformat(), end.isoformat()
    results = []
    for g in groups:
        rows = g.get("hp_daily_calls")
        if not isinstance(rows, list) or not rows:
            continue
        t = _window_totals(rows, since, until)
        results.append({
            "client_group_id": g.get("id"), "client_group_name": g.get("name"),
            "total_calls": t["calls"], "inbound_count": t["inbound"], "outbound_count": t["outbound"],
            "transfers": t["transfers"], "answered_calls": t["answered"], "total_talk_min": t["talk_min"],
            "connect_rate": t["connect_rate"] if t["connect_rate"] is not None else 0.0,
        })
    results.sort(key=lambda r: r["total_calls"], reverse=True)
    return {"call_center": results[:MAX_RESULT_ITEMS], "total": len(results),
            "shown": min(len(results), MAX_RESULT_ITEMS), "window": window_info(start, end),
            "note": ANSWERED_NOTE}


async def get_call_center_stats(db, user_id, preset="last_7d", group_ids=None, start_date=None, end_date=None, **_):
    """Per-client HotProspector call stats for a date-window preset, read from the
    `hotprospector_call_cache` on client_groups, or for explicit dates (start_date/end_date, summed from the
    per-day rows). Adds derived connect_rate (answered / total calls) and leads_called_rate (leads worked /
    total leads)."""
    if start_date or end_date:
        return await _stats_for_dates(db, user_id, start_date or end_date, end_date, group_ids)
    if preset not in META_CACHE_PRESETS:
        # An unknown window used to come back empty, which read as "no data" (e.g. "last_week").
        return {"error": f"Unknown preset {preset!r}. Use one of: {', '.join(META_CACHE_PRESETS)}. "
                         "To compare a period with the one before it (this week against last week), "
                         "use get_call_trend instead."}
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": group_ids}

    groups = await db["client_groups"].find(
        query,
        {"id": 1, "name": 1, f"hotprospector_call_cache.{preset}": 1},
    ).to_list(None)

    results = []
    for g in groups:
        stats = (g.get("hotprospector_call_cache") or {}).get(preset)
        if not stats:
            # No HotProspector data cached for this client/preset — skip rather
            # than emit misleading zeros.
            continue

        total_calls = stats.get("total_calls", 0) or 0
        answered = stats.get("answered_calls", 0) or 0
        total_leads = stats.get("total_leads", 0) or 0
        leads_with_calls = stats.get("leads_with_calls", 0) or 0

        # The cache holds one lead count per client, all time, under every preset. Dividing a window's
        # called leads by it gave a coverage rate that meant nothing (47 called this week / 915 ever),
        # so the rate is only given where both sides cover the same period.
        all_time = preset == "maximum"
        results.append({
            "client_group_id": g.get("id"),
            "client_group_name": g.get("name"),
            "preset": preset,
            "total_calls": total_calls,
            "inbound_count": stats.get("inbound_count", 0),
            "outbound_count": stats.get("outbound_count", 0),
            "transfers": stats.get("transfers", 0),
            "answered_calls": answered,
            "total_talk_min": stats.get("total_talk_min", 0),
            "total_leads_all_time": total_leads,
            "leads_with_calls": leads_with_calls,
            # % of placed calls that connected (at least ANSWERED_MIN_SECONDS long).
            "connect_rate": round(answered / total_calls * 100, 1) if total_calls else 0.0,
            # % of leads that got >= 1 call — call-center coverage. Low coverage is
            # an operations gap, not a lead-quality problem.
            "leads_called_rate": (round(leads_with_calls / total_leads * 100, 1) if total_leads else 0.0)
                                 if all_time else None,
        })

    results.sort(key=lambda r: r["total_calls"], reverse=True)  # the cut keeps the busiest clients
    return {"call_center": results[:MAX_RESULT_ITEMS], "total": len(results),
            "shown": min(len(results), MAX_RESULT_ITEMS), "preset": preset,
            "note": "total_leads_all_time is every lead the client has in HotProspector, not the leads of "
                    "this period; leads_called_rate is given for preset=maximum only. " + ANSWERED_NOTE}


def _window_totals(rows, since: str, until: str) -> dict:
    out = {k: 0 for k in _SUMMED}
    talk = 0.0
    for r in rows:
        day = r.get("date") or ""
        if since <= day <= until:
            for k in _SUMMED:
                out[k] += r.get(k) or 0
            talk += r.get("talk_time") or r.get("talk_min") or 0
    out["talk_min"] = round(talk, 1)
    out["connect_rate"] = round(out["answered"] / out["calls"] * 100, 1) if out["calls"] else None
    return out


def _change(now, before):
    if not before or now is None:
        return None
    return round((now - before) / before * 100, 1)


MAX_TREND_PERIODS = 12
TREND_CLIENTS = 10


def _explicit_windows(start_date, end_date, compare_start_date, compare_end_date, periods, today):
    """[(since, until)] newest first for explicit dates: the window given, then either the compare window
    given or `periods - 1` windows of the same length before it."""
    start, end = parse_window(start_date, end_date, today=today)
    windows = [(start, end)]
    if compare_start_date or compare_end_date:
        c_start, c_end = parse_window(compare_start_date or compare_end_date, compare_end_date, today=today,
                                      name="compare")
        if (c_end - c_start) != (end - start):
            raise DateArgError("The two windows must be the same length to compare them "
                               f"({(end - start).days + 1} days against {(c_end - c_start).days + 1}).")
        windows.append((c_start, c_end))
    else:
        for _ in range(periods - 1):
            windows.append(previous_window(*windows[-1]))
    return windows


async def get_call_trend(db, user_id, days=7, periods=2, group_ids=None, start_date=None, end_date=None,
                         compare_start_date=None, compare_end_date=None, **_):
    """Call-centre activity in consecutive periods of `days` full days, newest first: the last
    `days` days, the `days` before them, and so on for `periods` periods (7 x 4 = the last four
    weeks, week by week). With start_date (and end_date) the newest period is those dates instead, and
    compare_start_date/compare_end_date set the other one (one Monday against another). Totals per period,
    plus the busiest clients' calls per period. Read from the per-day call rows on client_groups
    (`hp_daily_calls`), the rows the Sales Coach charts draw.
    Kept small on purpose: a tool result is cut at a few thousand characters."""
    try:
        days, periods = int(days), int(periods)
    except (TypeError, ValueError):
        return {"error": "days and periods must be whole numbers, e.g. days=7, periods=4"}
    explicit = bool(start_date or end_date or compare_start_date or compare_end_date)
    if not explicit and (days < 1 or days > MAX_TREND_DAYS):
        return {"error": f"days must be between 1 and {MAX_TREND_DAYS}"}
    if periods < 2 or periods > MAX_TREND_PERIODS:
        return {"error": f"periods must be between 2 and {MAX_TREND_PERIODS}"}
    today = date.today()
    if explicit:
        if not (start_date or end_date):
            return {"error": "Pass start_date (and end_date) for the newest window as well as the compare window."}
        try:
            spans = _explicit_windows(start_date or end_date, end_date, compare_start_date, compare_end_date,
                                      periods, today)
        except DateArgError as e:
            return {"error": str(e), "today": describe(today)}
        days = (spans[0][1] - spans[0][0]).days + 1
        if days * len(spans) > 400 and not (compare_start_date or compare_end_date):
            return {"error": "That reaches back more than a year. Use fewer or shorter periods."}
    elif days * periods > 366:
        return {"error": "That reaches back more than a year. Use fewer or shorter periods."}
    else:
        # spans[0] is the newest: the `days` full days ending yesterday (today is still filling in).
        spans = [(today - timedelta(days=days * (n + 1)), today - timedelta(days=days * n + 1)) for n in range(periods)]

    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": group_ids}
    groups = await db["client_groups"].find(query, {"id": 1, "name": 1, "hp_daily_calls": 1, "_id": 0}).to_list(None)

    windows = [(a.isoformat(), b.isoformat()) for a, b in spans]

    clients, all_rows = [], []
    for g in groups:
        rows = g.get("hp_daily_calls")
        if not isinstance(rows, list) or not rows:
            continue  # no call centre data for this client: left out, not shown as zeros
        per = [_window_totals(rows, since, until) for since, until in windows]
        all_rows.extend(rows)
        clients.append({
            "client_group_id": g.get("id"), "client_group_name": g.get("name"),
            "calls": [p["calls"] for p in per], "answered": [p["answered"] for p in per],
            "calls_change_pct": _change(per[0]["calls"], per[1]["calls"]),
        })
    if not clients:
        return {"error": "No call centre data is stored for these clients yet."}

    totals = [{**window_info(a, b, today), **_window_totals(all_rows, a.isoformat(), b.isoformat())} for a, b in spans]
    clients.sort(key=lambda c: c["calls"][0], reverse=True)
    return {
        "today": describe(today),
        "days_per_period": days,
        "periods": totals,                                   # newest first
        "change_pct_latest_vs_previous": {k: _change(totals[0][k], totals[1][k]) for k in (*_SUMMED, "talk_min")},
        "clients": clients[:TREND_CLIENTS], "total_clients": len(clients), "shown_clients": min(len(clients), TREND_CLIENTS),
        "note": "Periods and each client's calls/answered lists are newest first, each with its weekdays "
                "(from/to): name days by them. Without explicit dates, full days only and today is left out. "
                f"{ANSWERED_NOTE} Clients are the busiest in the newest period; pass group_ids for others. These "
                "are calls only: closed deals (won) and open opportunities come from get_ghl_opportunity_stats "
                "or get_ghl_opp_stats_windowed, and lead counts are not here.",
    }


# ── Schema ──────────────────────────────────────────────────────────────────

_CALL_CENTER_PARAMS = {
    "type": "object",
    "properties": {
        "preset": {
            "type": "string",
            "description": (
                "Date-window preset. One of: today, yesterday, last_7d, last_14d, "
                "last_30d, this_month, last_month, this_quarter, last_quarter, "
                "this_year, last_year, maximum. Default last_7d."
            ),
        },
        "group_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional client group ids to filter to (from get_client_groups).",
        },
        "start_date": {"type": "string", "description": "Explicit window start, YYYY-MM-DD (any dates, e.g. one "
                                                         "Monday). Overrides preset."},
        "end_date": {"type": "string", "description": "Explicit window end, inclusive, YYYY-MM-DD. Default start_date."},
    },
    "required": [],
}


def register_hp_tools():
    registry.register(
        name="get_call_center_stats",
        description=(
            "Get HotProspector call-center stats per client for a date window: total / "
            "inbound / outbound calls, transfers, answered calls, talk time, leads called, "
            "plus connect_rate (answered = at least 30s / total calls — lead reachability) and "
            "leads_called_rate (coverage). Use for lead-quality analysis: an ad with a "
            "cheap CPL but a low connect_rate is producing unreachable / low-intent leads. "
            "If leads_called_rate is low, that's a call-center coverage (operations) gap, "
            "not a media problem. Pass a preset, or start_date/end_date for any dates, and optional group_ids."
        ),
        parameters=_CALL_CENTER_PARAMS,
        executor=get_call_center_stats,
    )
    registry.register(
        name="get_call_trend",
        description=(
            "Call-centre activity in consecutive periods, newest first: calls, answered calls, connect "
            "rate, transfers and talk time per period, plus the busiest clients' calls per period. "
            "This week against last week is days=7, periods=2; the last month week by week is days=7, "
            "periods=4; month against month is days=30, periods=2. For named days or ranges (last Monday "
            "against the Monday before, 1-7 Oct against 1-7 Nov) pass start_date/end_date and "
            "compare_start_date/compare_end_date: work the dates out from today's date first. Each period "
            "comes back with its weekdays. Use this for any 'trend', 'per week', 'why did X drop / rise' or "
            "'compared with last week' question about calls."
        ),
        parameters={
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": f"Length of each period in days, 1 to {MAX_TREND_DAYS}. Default 7."},
                "periods": {"type": "integer", "description": f"How many consecutive periods, 2 to {MAX_TREND_PERIODS}. Default 2."},
                "group_ids": {"type": "array", "items": {"type": "string"},
                              "description": "Optional client group ids to filter to (from get_client_groups)."},
                "start_date": {"type": "string", "description": "Newest window's first day, YYYY-MM-DD. Overrides days."},
                "end_date": {"type": "string", "description": "Newest window's last day, inclusive. Default start_date."},
                "compare_start_date": {"type": "string", "description": "The window to compare with, first day. "
                                       "Default: the same length just before."},
                "compare_end_date": {"type": "string", "description": "The compare window's last day, inclusive."},
            },
            "required": [],
        },
        executor=get_call_trend,
    )
