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
    from core.constants import agency_today
    return stamp_local_day((cache or {}).get("updated_at")) == agency_today().isoformat()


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


def not_counted_rows(groups, since: str | None, until: str | None) -> list[dict]:
    """not_counted over client docs already read (needs id, name, client_status, call_log_provider,
    hp_daily_calls): also /api/client-groups meta.not_counted (QA4 F2/F3)."""
    from services.call_centre import has_call_centre, is_active
    lo, hi = since or "", until or "9999-12-31"
    out = []
    for g in groups:
        if has_call_centre(g) and is_active(g):
            continue
        rows = g.get("hp_daily_calls")
        calls = sum(r.get("calls") or 0 for r in rows if isinstance(r, dict) and lo <= (r.get("date") or "") <= hi) \
            if isinstance(rows, list) else 0
        if calls:
            # `name` is the round-5 field every surface reads (B1); `client` stays for round 4's readers.
            out.append({"name": g.get("name"), "client": g.get("name"), "client_group_id": g.get("id"),
                        "calls": calls, "reason": "no call centre linked" if not has_call_centre(g) else "paused"})
    return sorted(out, key=lambda r: -r["calls"])


def call_window(preset) -> tuple:
    """(since, until) a preset counts in get_call_center_stats: the server's windows (this week, last week, the
    month to date) from window_check, every other preset from ghl_date_bounds; (None, None) is all time."""
    from ai.tools import window_check as wc
    from core.constants import ghl_date_bounds
    if wc.canonical_preset(preset) in SERVER_WINDOWS:
        return wc.preset_dates(preset)
    try:
        return ghl_date_bounds(preset) if preset else (None, None)
    except Exception:
        return None, None


def _counted(g: dict) -> bool:
    """In the agency call totals: active, with a call centre, and with call rows (_stats_for_window's set)."""
    from services.call_centre import has_call_centre, is_active
    rows = g.get("hp_daily_calls")
    return has_call_centre(g) and is_active(g) and isinstance(rows, list) and bool(rows)


def call_centre_counts(groups, since: str | None, until: str | None) -> dict:
    """The client counts every call surface states for one window (QA5 B1: Bird's Eye said 19 and 20, the
    Dashboard 18 and 19, MCP 13 with no call centre where Bird's Eye said 12), from client docs already read
    (id, name, client_status, call_log_provider, hp_daily_calls). get_call_center_stats and /api/client-groups
    meta both return this, so the numbers can't drift:
      clients_with_call_centre  active clients with a call centre and call rows: the set the totals count
      clients_with_calls        those of them with at least one call in the window
      clients_no_call_centre    active clients set to "no call centre", whether or not they logged calls
      not_counted               clients left out that still logged calls in the window, with why"""
    from services.call_centre import has_call_centre, is_active
    lo, hi = since or "", until or "9999-12-31"
    counted = [g for g in groups if _counted(g)]
    return {"clients_with_call_centre": len(counted),
            "clients_with_calls": sum(1 for g in counted if _window_totals(g["hp_daily_calls"], lo, hi)["calls"]),
            "clients_no_call_centre": sum(1 for g in groups if is_active(g) and not has_call_centre(g)),
            "not_counted": not_counted_rows(groups, since, until)}


async def call_centre_counts_for(db, user_id, since: str | None, until: str | None) -> dict:
    groups = await db["client_groups"].find({"user_id": user_id}, {"_id": 0, "id": 1, "name": 1, "client_status": 1,
                                                                   "call_log_provider": 1, "hp_daily_calls": 1}
                                            ).to_list(None)
    return call_centre_counts(groups, since, until)


async def not_counted(db, user_id, since: str | None, until: str | None, group_ids=None) -> list[dict]:
    """Clients left out of the call totals that still logged calls in the window (QA3 W3): set to "no call
    centre" or paused, with their calls, so nothing disappears silently. Empty when group_ids names clients."""
    if group_ids:
        return []
    groups = await db["client_groups"].find({"user_id": user_id}, {"_id": 0, "id": 1, "name": 1, "client_status": 1,
                                                                   "call_log_provider": 1, "hp_daily_calls": 1}
                                            ).to_list(None)
    return not_counted_rows(groups, since, until)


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


SERVER_WINDOWS = ("mtd", "this_month", "last_week", "this_week", "this_quarter")


async def _stats_for_preset_window(db, user_id, start: str, end: str, group_ids) -> dict:
    """get_call_center_stats for a named window that runs to today (this week so far), from the per-day rows."""
    results, totals = await _stats_for_window(db, user_id, start, end, group_ids)
    from ai.tools import window_check as wc
    out = {"call_center": results[:MAX_RESULT_ITEMS], "total": len(results),
           "shown": min(len(results), MAX_RESULT_ITEMS), "totals": totals,
           "window": window_info(date.fromisoformat(start), date.fromisoformat(end)),
           "partial_day": wc.partial_day_note(), "note": f"{CLIENT_SET_NOTE} {ANSWERED_NOTE}"}
    left_out = await not_counted(db, user_id, start, end, group_ids)
    if left_out:
        out["not_counted"] = left_out
    return out


def counted_line(out: dict, group_ids=None) -> str | None:
    """The call total and the clients it covers in one line the answer copies (QA4 D9: chat said "no clients were
    left out" while not_counted held three): '3,691 calls across 19 active clients with a call centre; not counted:
    Lizzie Jayne's 9, Beaulea 1, The Bodi Genie 1 (no call centre linked)'."""
    t = out.get("totals") or {}
    if "total_calls" not in t:
        return None
    n = t.get("clients_counted", 0)
    w = out.get("window") or {}
    rows = out.get("call_center") or []
    if group_ids and len(group_ids) == 1 and len(rows) == 1 and rows[0].get("client_group_name"):
        # One client: "Aura: 1,014 calls (last 30 days, 31 Oct–29 Nov 2026)", never "across the 1 client asked for;
        # no client with calls was left out" (QA5 A11), and always which window it is.
        return f"{rows[0]['client_group_name']}: {t['total_calls']:,} calls ({_window_words(out)})."
    who = (f"the {n} client{'s' if n != 1 else ''} asked for" if group_ids else
           f"{n} active client{'s' if n != 1 else ''} with a call centre")
    line = f"{t['total_calls']:,} calls across {who}"
    if not group_ids and t.get("clients_with_calls") is not None and t["clients_with_calls"] != n:
        line += f" ({t['clients_with_calls']} with calls)"
    left = out.get("not_counted") or []
    if left:
        by_reason: dict = {}
        for r in left:
            by_reason.setdefault(r.get("reason") or "not counted", []).append(f"{r['client']} {r['calls']:,}")
        line += "; not counted: " + "; ".join(f"{', '.join(v)} ({k})" for k, v in by_reason.items())
    else:
        line += "; no client with calls was left out"
    w = out.get("window") or {}
    if isinstance(w, dict) and w.get("since"):
        from ai.tools.window_check import short_span
        line += f" ({short_span(w['since'], w['until'])})"
    return line + "."


_PRESET_WORDS = {"last_7d": "last 7 days", "last_14d": "last 14 days", "last_30d": "last 30 days", "today": "today so far",
                 "yesterday": "yesterday", "this_week": "this week so far", "last_week": "last week", "mtd": "this month",
                 "this_month": "this month", "last_month": "last month", "maximum": "all time"}


def _window_words(out: dict) -> str:
    """'last 7 days, 23–29 Nov 2026', '23–29 Nov 2026' for explicit dates, 'all time'."""
    w = out.get("window") if isinstance(out.get("window"), dict) else {}
    named = _PRESET_WORDS.get(str(out.get("preset") or ""))
    if w.get("since") and w.get("until"):
        from ai.team.windows import human_span
        span = human_span(date.fromisoformat(str(w["since"])[:10]), date.fromisoformat(str(w["until"])[:10]))
        return f"{named}, {span}" if named and named != "all time" else span
    return named or "all time"


async def _named_rows(db, user_id, ids, since, until, shown_ids) -> list[dict]:
    """Rows for clients named to compare with the agency (QA4 D12: "compare Lizzie with the agency" gave her a row
    of "-"), from their own per-day call rows even when they are not in the agency total."""
    from services.call_centre import has_call_centre, is_active
    lo, hi = since or "", until or "9999-12-31"
    rows = []
    async for g in db["client_groups"].find({"user_id": user_id, "id": {"$in": list(ids)}},
                                            {"_id": 0, "id": 1, "name": 1, "client_status": 1,
                                             "call_log_provider": 1, "hp_daily_calls": 1}):
        if g["id"] in shown_ids:
            continue
        counted = has_call_centre(g) and is_active(g)
        daily = g.get("hp_daily_calls") if isinstance(g.get("hp_daily_calls"), list) else []
        t = _window_totals(daily, lo, hi)
        row = {"client_group_id": g["id"], "client_group_name": g.get("name"), "total_calls": t["calls"],
               "inbound_count": t["inbound"], "outbound_count": t["outbound"], "transfers": t["transfers"],
               "answered_calls": t["answered"], "total_talk_min": t["talk_min"],
               "connect_rate": t["connect_rate"] if t["connect_rate"] is not None else 0.0,
               "counted_in_totals": counted}
        if not counted:
            row["reason"] = "no call centre linked" if not has_call_centre(g) else "paused"
        if not daily:
            row["note"] = "No call rows are stored for this client."
        rows.append(row)
    return rows


async def get_call_center_stats(db, user_id, preset="last_7d", group_ids=None, start_date=None, end_date=None,
                                compare_with=None, **_):
    """get_call_center_stats with the line the answer copies (counted_line) and, for clients named in
    compare_with, their own rows next to the agency's (QA4 D9, D12)."""
    out = await _call_center_stats(db, user_id, preset, group_ids, start_date, end_date)
    if not isinstance(out, dict) or out.get("error"):
        return out
    if not group_ids:
        # The counts Bird's Eye and the Dashboard copy, from the same function as their meta (QA5 B1).
        w = out.get("window") if isinstance(out.get("window"), dict) else {}
        counts = await call_centre_counts_for(db, user_id, w.get("since"), w.get("until"))
        out.update({k: v for k, v in counts.items() if k != "not_counted" or v})
    if compare_with:
        ids = [compare_with] if isinstance(compare_with, str) else list(compare_with)
        w = out.get("window") if isinstance(out.get("window"), dict) else {}
        shown = {r.get("client_group_id") for r in out.get("call_center") or []}
        extra = await _named_rows(db, user_id, ids, w.get("since"), w.get("until"), shown)
        for r in out.get("call_center") or []:
            if r.get("client_group_id") in ids:
                r["counted_in_totals"] = True
        out["call_center"] = [*(out.get("call_center") or []), *extra]
        out["compared_clients"] = [r for r in out["call_center"] if r.get("client_group_id") in ids]
    if line := counted_line(out, group_ids):
        out["counted_line"] = line
    w = out.get("window") if isinstance(out.get("window"), dict) else {}
    if w.get("since"):
        from ai.tools.window_check import window_text
        out["window_text"] = window_text(w["since"], w["until"])   # with the partial-day note for today (D5)
    if isinstance(out.get("totals"), dict) and "connect_rate" in out["totals"]:
        out["totals"]["connect_rate_rule"] = CONNECT_RATE_RULE
    return _totals_first(out)


CONNECT_RATE_RULE = f"answered calls (at least {ANSWERED_MIN_SECONDS}s) / calls, over the same clients and days"
_FIRST = ("counted_line", "window_text", "totals", "window", "preset", "partial_day", "clients_with_call_centre",
          "clients_with_calls", "clients_no_call_centre", "not_counted", "compared_clients")


def _totals_first(out: dict) -> dict:
    """The totals and ready lines ahead of the per-client rows (QA5 B3: the agency result was 9.3k characters, cut
    at 8k, and the cut took `totals` with it, so the answer gave a connect rate of 30.5% where totals said 29.4%)."""
    return {**{k: out[k] for k in _FIRST if k in out}, **{k: v for k, v in out.items() if k not in _FIRST}}


async def _call_center_stats(db, user_id, preset="last_7d", group_ids=None, start_date=None, end_date=None):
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
    from ai.tools import window_check as wc
    if wc.canonical_preset(preset) in SERVER_WINDOWS:
        # Worked out on the server (QA4 D1/D2): last week Mon-Sun, this month the 1st to yesterday.
        s, e = wc.preset_dates(preset)
        if e < wc.account_day().isoformat():
            out = await _stats_for_dates(db, user_id, s, e, group_ids)
        else:
            out = await _stats_for_preset_window(db, user_id, s, e, group_ids)
        out["preset"] = wc.canonical_preset(preset)
        return out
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


def _explicit_windows(start_date, end_date, compare_start_date, compare_end_date, periods, today, same_length=True):
    """[(since, until)] newest first for explicit dates: the window given, then either the compare window
    given or `periods - 1` windows of the same length before it."""
    start, end = parse_window(start_date, end_date, today=today)
    windows = [(start, end)]
    if compare_start_date or compare_end_date:
        c_start, c_end = parse_window(compare_start_date or compare_end_date, compare_end_date, today=today,
                                      name="compare")
        if same_length and (c_end - c_start) != (end - start):
            raise DateArgError("The two windows must be the same length to compare them "
                               f"({(end - start).days + 1} days against {(c_end - c_start).days + 1}).")
        windows.append((c_start, c_end))
    else:
        for _ in range(periods - 1):
            windows.append(previous_window(*windows[-1]))
    return windows


TREND_SORTS = ("drop", "rise", "busiest")
TREND_TABLE_ROWS = 8


async def get_call_trend(db, user_id, days=7, periods=2, group_ids=None, start_date=None, end_date=None,
                         compare_start_date=None, compare_end_date=None, sort="drop", period=None, **_):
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
    if period:
        # A named window against the one before it, both worked out here (QA4 D1): mtd = the 1st to yesterday
        # against the same days of last month, last_week = Mon-Sun against the week before.
        from ai.tools import window_check as wc
        if wc.canonical_preset(period) is None:
            return {"error": f"period must be one of {', '.join(wc.WINDOW_PRESETS)} (or this_month_vs_last)"}
        s, e = wc.preset_dates(period)
        e = min(e, (wc.account_day() - timedelta(days=1)).isoformat())
        if s > e:
            return {"error": f"{period} has no complete day yet; use last_week or last_7d."}
        start_date, end_date = s, e
        compare_start_date, compare_end_date = wc.previous_for(period, s, e)
        periods = 2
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
    from core.constants import agency_today
    today = agency_today()
    if explicit:
        if not (start_date or end_date):
            return {"error": "Pass start_date (and end_date) for the newest window as well as the compare window."}
        try:
            spans = _explicit_windows(start_date or end_date, end_date, compare_start_date, compare_end_date,
                                      periods, today, same_length=not period)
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
            # Each client's own connect rate per period (QA4 D11: every row showed the agency's 29.8%).
            **({"connect_rate": [p["connect_rate"] for p in per]} if len(per) == 2 else {}),
            "calls_change": per[0]["calls"] - per[1]["calls"],
            "calls_change_pct": _change(per[0]["calls"], per[1]["calls"]),
        })
    if not clients:
        return {"error": "No call centre data is stored for these clients yet."}

    totals = [{**window_info(a, b, today), **_window_totals(all_rows, a.isoformat(), b.isoformat())} for a, b in spans]
    # By the size of the % change (QA4 D11: Marika's -100% came last, below BBL's -19.7%, when it was sorted by
    # calls lost); a client with no calls before has no % and goes after, by calls.
    if sort == "drop":
        clients.sort(key=lambda c: (c["calls_change_pct"] is None, c["calls_change_pct"] or 0, c["calls_change"]))
    elif sort == "rise":
        clients.sort(key=lambda c: (c["calls_change_pct"] is None, -(c["calls_change_pct"] or 0), -c["calls_change"]))
    else:
        clients.sort(key=lambda c: c["calls"][0], reverse=True)
    fell = sum(1 for c in clients if c["calls_change"] < 0)
    rose = sum(1 for c in clients if c["calls_change"] > 0)
    order = {"drop": "biggest % drop first", "rise": "biggest % rise first", "busiest": "busiest first"}[sort]
    table = _trend_table(clients[:TREND_TABLE_ROWS], spans)
    return {
        "today": describe(today),
        "days_per_period": days,
        "periods": totals,                                   # newest first
        "change_pct_latest_vs_previous": {k: _change(totals[0][k], totals[1][k]) for k in (*_SUMMED, "talk_min")},
        # The two windows that change compares, for the answer to state (QA3 G8).
        "window_text": compare_window_text(spans[0][0], spans[0][1], spans[1][0], spans[1][1]),
        "clients": clients[:TREND_CLIENTS], "total_clients": len(clients), "shown_clients": min(len(clients), TREND_CLIENTS),
        "clients_order": order, "clients_fell": fell, "clients_rose": rose,
        **({"table": table} if len(spans) == 2 else {}),
        "note": "Newest first; periods carry weekdays (from/to), window_text both windows: state them "
                "with any change. Full days only unless dates are given. "
                f"{ANSWERED_NOTE} calls_change = newest period minus the one before; to explain a drop, name only "
                "clients whose calls_change is negative. Active clients with a call centre only. Calls only: deals "
                "come from get_ghl_opportunity_stats or get_ghl_opp_stats_windowed; no lead counts here.",
    }


def _trend_table(clients: list, spans) -> str:
    """The clients' calls in the two newest periods as the answer's table, in the order given, each with its own
    connect rate (QA4 D11)."""
    from ai.tools.window_check import short_span
    now_h, before_h = short_span(*[d.isoformat() for d in spans[0]]), short_span(*[d.isoformat() for d in spans[1]])
    lines = [f"| Client | Calls {now_h} | Calls {before_h} | Change | Connect rate {now_h} | Connect rate {before_h} |",
             "|---|---|---|---|---|---|"]

    def rate(v):
        return "—" if v is None else f"{v:g}%"
    for c in clients:
        pct = c["calls_change_pct"]
        # A whole percent, and "stopped" when calls went to none (QA5 A6: "+229.84%", "-100% (no calls)").
        change = (f"{pct:+.0f}%" if pct is not None else ("new" if c["calls"][0] else "—"))
        if c["calls"][1] and not c["calls"][0]:
            change = "stopped"
        cr = c.get("connect_rate") or [None, None]
        lines.append(f"| {c['client_group_name']} | {c['calls'][0]:,} | {c['calls'][1]:,} | {change} | "
                     f"{rate(cr[0])} | {rate(cr[1])} |")
    return "\n".join(lines)


# ── Schema ──────────────────────────────────────────────────────────────────

_CALL_CENTER_PARAMS = {
    "type": "object",
    "properties": {
        "preset": {
            "type": "string",
            "description": (
                "Date-window preset. One of: today, yesterday, last_7d, last_14d, "
                "last_30d, last_week (Mon-Sun), mtd / this_month (the 1st to yesterday), this_week (Monday to "
                "today so far), last_month, this_quarter, last_quarter, this_year, last_year, maximum. "
                "Default last_7d. The server works out the dates."
            ),
        },
        "group_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional client group ids to filter to (from get_client_groups).",
        },
        "compare_with": {
            "type": "array", "items": {"type": "string"},
            "description": ("Client group ids to show next to the agency total: each gets its own row with its "
                            "numbers (counted_in_totals says whether it is in the total). Use it for 'compare X "
                            "with the agency' instead of group_ids."),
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
                "period": {"type": "string", "description": (
                    "A named window against the one before it, both worked out by the server: mtd or "
                    "this_month_vs_last (the 1st to yesterday against the same days of last month), last_week "
                    "(Mon-Sun against the week before), this_week (Monday to yesterday against the same days last "
                    "week), last_7d. Use it instead of days/periods or dates for those questions.")},
                "sort": {"type": "string", "enum": list(TREND_SORTS),
                         "description": "Client order: drop (default, biggest fall first: 'why did calls drop'), "
                                        "rise (biggest rise first) or busiest."},
            },
            "required": [],
        },
        executor=get_call_trend,
    )
