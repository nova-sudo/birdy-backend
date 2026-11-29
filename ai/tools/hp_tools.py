"""
ai/tools/hp_tools.py
--------------------
HotProspector (call center) chat tools. Every window is summed from the per-day call rows
services/hp_service.py caches onto each client_group (`hp_daily_calls`), over one client set
(call_groups: active clients with a call centre), the same rows and set Bird's Eye and the
Dashboard use (QA round 2, C3). No live HotProspector call here.

Exposes `get_call_center_stats`, which closes the lead-quality funnel past GHL:
it lets the agent see whether an ad's leads are actually reachable (connect rate)
and worked (coverage), so a cheap CPL with a low connect rate is exposed as a
zombie-lead source rather than a win.
"""

from datetime import date, timedelta

from ai.tools.date_args import (DateArgError, compare_window_text, describe, parse_window, previous_window,
                                 window_info)
from ai.tools.registry import registry
from services.hp_members import ANSWERED_MIN_SECONDS
from ai.config import MAX_RESULT_ITEMS
from core.constants import META_CACHE_PRESETS

MAX_TREND_DAYS = 90
_SUMMED = ("calls", "inbound", "outbound", "answered", "transfers")


ANSWERED_NOTE = (f"answered_calls are calls of at least {ANSWERED_MIN_SECONDS}s (a voicemail or ring-out also logs "
                 "talk time, so any-talk-time read ~98%); connect_rate = answered / calls. Per rep, "
                 "get_rep_stats gives HotProspector's own answered count, as the Members tab shows it.")


CLIENT_SET_NOTE = ("Clients counted: active clients with a call centre linked (Bird's Eye and the Dashboard count "
                   "the same set); a client set to 'no call centre' or paused is left out unless named in group_ids, "
                   "and `not_counted` lists those that still logged calls in the window. "
                   "Counts are summed from the per-day call rows, the same rows Bird's Eye and the Dashboard draw; "
                   "quote totals from `totals`, never add the rows up yourself.")


async def call_groups(db, user_id, group_ids=None, fields=None) -> list[dict]:
    """The one client set every call figure uses (QA round 2, C3): clients with a call centre, active ones unless
    group_ids names them. A client set to "no call centre" keeps whatever call caches an earlier sync left, so it
    is always left out."""
    from services.call_centre import has_call_centre, is_active
    from services.hp_service import ANSWERED_RULE_FIELDS, apply_answered_rule
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": list(group_ids)}
    proj = {"_id": 0, "id": 1, "name": 1, "client_status": 1, "call_log_provider": 1, **(fields or {})}
    if any(k.startswith(("hp_daily_calls", "hotprospector_call_cache")) for k in proj):
        proj.update(ANSWERED_RULE_FIELDS)
    rows = await db["client_groups"].find(query, proj).to_list(None)
    rows = [g for g in rows if has_call_centre(g) and (group_ids or is_active(g))]
    # Caches written before the answered rule are rebuilt from the call log, never served as they are (W13).
    return await apply_answered_rule(rows, db.client)


def _cache_is_today(cache: dict) -> bool:
    """A preset bucket is only right on the day it was computed: last_7d computed on 23 Nov is 16-22 Nov."""
    from core.constants import stamp_local_day
    return stamp_local_day((cache or {}).get("updated_at")) == date.today().isoformat()


async def _stats_for_window(db, user_id, since: str | None, until: str | None, group_ids, *, preset=None):
    """Per client and in total, from the per-day call rows (`hp_daily_calls`) over [since, until] (None: all
    retained days). leads_with_calls is a distinct count that the day rows cannot sum, so it comes from the preset
    cache, and only when that cache was computed today."""
    fields = {"hp_daily_calls": 1}
    if preset:
        fields[f"hotprospector_call_cache.{preset}"] = 1
        fields["hotprospector_call_cache.updated_at"] = 1
    groups = await call_groups(db, user_id, group_ids, fields)
    lo, hi = since or "", until or "9999-12-31"
    results = []
    for g in groups:
        rows = g.get("hp_daily_calls")
        if not isinstance(rows, list) or not rows:
            continue          # no call data for this client: left out, not shown as zeros
        t = _window_totals(rows, lo, hi)
        row = {
            "client_group_id": g.get("id"), "client_group_name": g.get("name"),
            "total_calls": t["calls"], "inbound_count": t["inbound"], "outbound_count": t["outbound"],
            "transfers": t["transfers"], "answered_calls": t["answered"], "total_talk_min": t["talk_min"],
            "connect_rate": t["connect_rate"] if t["connect_rate"] is not None else 0.0,
        }
        if preset:
            cache = g.get("hotprospector_call_cache") or {}
            bucket = cache.get(preset) if isinstance(cache.get(preset), dict) else {}
            fresh = _cache_is_today(cache)
            row["preset"] = preset
            row["leads_with_calls"] = bucket.get("leads_with_calls") if fresh and bucket else None
            row["total_leads_all_time"] = bucket.get("total_leads") if fresh and bucket else None
            # The lead count is all time, so a coverage rate only means something over all time.
            row["leads_called_rate"] = (round((bucket.get("leads_with_calls") or 0) / bucket["total_leads"] * 100, 1)
                                        if preset == "maximum" and fresh and bucket.get("total_leads") else None)
        results.append(row)
    results.sort(key=lambda r: r["total_calls"], reverse=True)    # the cut keeps the busiest clients
    totals = {k: sum(r[k] for r in results) for k in ("total_calls", "inbound_count", "outbound_count", "transfers",
                                                        "answered_calls")}
    totals["total_talk_min"] = round(sum(r["total_talk_min"] for r in results), 1)
    totals["connect_rate"] = (round(totals["answered_calls"] / totals["total_calls"] * 100, 1)
                              if totals["total_calls"] else 0.0)
    totals["clients_counted"] = len(results)
    totals["clients_with_calls"] = sum(1 for r in results if r["total_calls"])
    return results, totals


async def not_counted(db, user_id, since: str | None, until: str | None, group_ids=None) -> list[dict]:
    """Clients left out of the call totals that still logged calls in the window (QA3 W3): set to "no call
    centre" or paused, with their calls, so nothing disappears silently. Empty when group_ids names clients."""
    if group_ids:
        return []
    from services.call_centre import has_call_centre, is_active
    lo, hi = since or "", until or "9999-12-31"
    out = []
    async for g in db["client_groups"].find({"user_id": user_id}, {"_id": 0, "id": 1, "name": 1, "client_status": 1,
                                                                   "call_log_provider": 1, "hp_daily_calls": 1}):
        if has_call_centre(g) and is_active(g):
            continue
        rows = g.get("hp_daily_calls")
        calls = sum(r.get("calls") or 0 for r in rows if lo <= (r.get("date") or "") <= hi) if isinstance(rows, list) else 0
        if calls:
            out.append({"client": g.get("name"), "client_group_id": g.get("id"), "calls": calls,
                        "reason": "no call centre linked" if not has_call_centre(g) else "paused"})
    return sorted(out, key=lambda r: -r["calls"])


async def _stats_for_dates(db, user_id, start_date, end_date, group_ids):
    """get_call_center_stats for explicit dates, summed from the per-day call rows (`hp_daily_calls`), the
    rows the Sales Coach dashboard draws, so the two agree."""
    try:
        start, end = parse_window(start_date, end_date)
    except DateArgError as e:
        return {"error": str(e)}
    results, totals = await _stats_for_window(db, user_id, start.isoformat(), end.isoformat(), group_ids)
    out = {"call_center": results[:MAX_RESULT_ITEMS], "total": len(results),
           "shown": min(len(results), MAX_RESULT_ITEMS), "window": window_info(start, end), "totals": totals,
           "note": f"{CLIENT_SET_NOTE} {ANSWERED_NOTE}"}
    left_out = await not_counted(db, user_id, start.isoformat(), end.isoformat(), group_ids)
    if left_out:
        out["not_counted"] = left_out
    if not group_ids:
        from services.call_centre import client_counts_for
        out["client_counts"] = await client_counts_for(db, user_id)
    return out


async def get_call_center_stats(db, user_id, preset="last_7d", group_ids=None, start_date=None, end_date=None, **_):
    """Per-client HotProspector call stats for a date-window preset or explicit dates (start_date/end_date), and
    the total across them. Every window is summed from the per-day call rows, the source Bird's Eye and the
    Dashboard use, over one client set (call_groups), so the three agree (QA round 2, C3). The per-preset cache
    used to be read here: it is only right on the day it was computed, and a client set to "no call centre" kept a
    frozen one (Lizzie Jayne's: 456 "last 7 days" calls from 16-22 Nov, served on 29 Nov)."""
    from services.call_centre import not_linked
    if (nl := await not_linked(db, user_id, group_ids)) is not None:
        return nl
    if start_date or end_date:
        return await _stats_for_dates(db, user_id, start_date or end_date, end_date, group_ids)
    if preset not in META_CACHE_PRESETS:
        # An unknown window used to come back empty, which read as "no data" (e.g. "last_week").
        return {"error": f"Unknown preset {preset!r}. Use one of: {', '.join(META_CACHE_PRESETS)}. "
                         "To compare a period with the one before it (this week against last week), "
                         "use get_call_trend instead."}
    from core.constants import ghl_date_bounds
    since, until = ghl_date_bounds(preset)
    results, totals = await _stats_for_window(db, user_id, since, until, group_ids, preset=preset)
    out = {"call_center": results[:MAX_RESULT_ITEMS], "total": len(results),
           "shown": min(len(results), MAX_RESULT_ITEMS), "preset": preset, "totals": totals,
           "note": ("leads_with_calls (distinct leads called) comes from today's per-preset cache and is null where "
                    "that cache is not from today; leads_called_rate is given for preset=maximum only. "
                    f"{CLIENT_SET_NOTE} {ANSWERED_NOTE}")}
    if since and until:
        out["window"] = window_info(date.fromisoformat(since), date.fromisoformat(until))
    left_out = await not_counted(db, user_id, since, until, group_ids)
    if left_out:
        out["not_counted"] = left_out
    if not group_ids:
        from services.call_centre import client_counts_for
        out["client_counts"] = await client_counts_for(db, user_id)
    return out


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


TREND_SORTS = ("drop", "rise", "busiest")


async def get_call_trend(db, user_id, days=7, periods=2, group_ids=None, start_date=None, end_date=None,
                         compare_start_date=None, compare_end_date=None, sort="drop", **_):
    """Call-centre activity in consecutive periods of `days` full days, newest first: the last
    `days` days, the `days` before them, and so on for `periods` periods (7 x 4 = the last four
    weeks, week by week). With start_date (and end_date) the newest period is those dates instead, and
    compare_start_date/compare_end_date set the other one (one Monday against another). Totals per period,
    plus the busiest clients' calls per period. Read from the per-day call rows on client_groups
    (`hp_daily_calls`), the rows the Sales Coach charts draw.
    Clients are listed biggest drop first (sort="drop", the default: "why did calls drop"), biggest rise first
    (sort="rise"), or busiest first (sort="busiest"). Before QA round 2 (C8) they were always busiest first, so
    "why did calls drop" named clients whose calls had risen.
    Kept small on purpose: a tool result is cut at a few thousand characters."""
    from services.call_centre import not_linked
    if (nl := await not_linked(db, user_id, group_ids)) is not None:
        return nl
    sort = str(sort or "drop").strip().lower()
    if sort not in TREND_SORTS:
        return {"error": f"sort must be one of {', '.join(TREND_SORTS)}"}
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

    groups = await call_groups(db, user_id, group_ids, {"hp_daily_calls": 1})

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
            "calls_change": per[0]["calls"] - per[1]["calls"],
            "calls_change_pct": _change(per[0]["calls"], per[1]["calls"]),
        })
    if not clients:
        return {"error": "No call centre data is stored for these clients yet."}

    totals = [{**window_info(a, b, today), **_window_totals(all_rows, a.isoformat(), b.isoformat())} for a, b in spans]
    if sort == "drop":
        clients.sort(key=lambda c: (c["calls_change"], -c["calls"][1]))
    elif sort == "rise":
        clients.sort(key=lambda c: (-c["calls_change"], -c["calls"][0]))
    else:
        clients.sort(key=lambda c: c["calls"][0], reverse=True)
    fell = sum(1 for c in clients if c["calls_change"] < 0)
    rose = sum(1 for c in clients if c["calls_change"] > 0)
    order = {"drop": "biggest drop first", "rise": "biggest rise first", "busiest": "busiest first"}[sort]
    return {
        "today": describe(today),
        "days_per_period": days,
        "periods": totals,                                   # newest first
        "change_pct_latest_vs_previous": {k: _change(totals[0][k], totals[1][k]) for k in (*_SUMMED, "talk_min")},
        # The two windows that change compares, for the answer to state (QA3 G8).
        "window_text": compare_window_text(spans[0][0], spans[0][1], spans[1][0], spans[1][1]),
        "clients": clients[:TREND_CLIENTS], "total_clients": len(clients), "shown_clients": min(len(clients), TREND_CLIENTS),
        "clients_order": order, "clients_fell": fell, "clients_rose": rose,
        "note": "Newest first; periods carry weekdays (from/to), window_text both windows: state them "
                "with any change. Full days only unless dates are given. "
                f"{ANSWERED_NOTE} calls_change = newest period minus the one before; to explain a drop, name only "
                "clients whose calls_change is negative. Active clients with a call centre only. Calls only: deals "
                "come from get_ghl_opportunity_stats or get_ghl_opp_stats_windowed; no lead counts here.",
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
            "leads_called_rate (coverage), and `totals` across the clients: quote agency totals from it. Always call "
            "this (or get_call_trend) before stating any call count; never give a count from memory. Use for lead-quality analysis: an ad with a "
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
                "sort": {"type": "string", "enum": list(TREND_SORTS),
                         "description": "Client order: drop (default, biggest fall first: 'why did calls drop'), "
                                        "rise (biggest rise first) or busiest."},
            },
            "required": [],
        },
        executor=get_call_trend,
    )
