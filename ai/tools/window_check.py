"""
ai/tools/window_check.py
------------------------
"Last 7 days" is one window for every tool (QA3 W1): the 7 complete days ending yesterday.

The tools that take start_date / end_date had the model work the dates out, and gpt-4o got them wrong: asked for
"the last 7 days" on 29 Nov it passed 20-26 Nov to the campaign and ad tools and 21-27 Nov to the funnel, while
the chart used 22-28 Nov. The tools served those dates faithfully, and the answer called them "the last 7 days".

Two fixes, both here:
  resolve(preset, start, end)   a `preset` argument the server turns into dates, so the model never computes them
  check(start, end)             what a result says about its dates: the preset they are exactly, or, for a
                                window the length of last_7d / 14d / 30d that ends a few days before yesterday, a
                                warning that it is NOT the last N days, with the real dates.
"""

from __future__ import annotations

from datetime import date, timedelta

LAST_N_PRESETS = {"last_7d": 7, "last_14d": 14, "last_30d": 30}
# Presets a date-taking tool accepts in place of dates.
WINDOW_PRESETS = ("yesterday", "last_7d", "last_14d", "last_30d", "this_week_mon_today", "this_month",
                  "last_month", "this_quarter", "last_quarter")
MAX_LAG_DAYS = 3

PRESET_PARAM = {
    "type": "string", "enum": list(WINDOW_PRESETS),
    "description": ("The window by name, worked out by the server: last_7d = the 7 complete days ending "
                    "yesterday (likewise last_14d, last_30d). Use it for 'last 7 days' and the like instead of "
                    "computing dates; start_date / end_date are ignored when it is given."),
}


def resolve(preset, start_date, end_date) -> tuple:
    """(start, end, preset or None, error or None). A preset wins over dates."""
    if not preset:
        return start_date, end_date, None, None
    from core.constants import check_preset, ghl_date_bounds
    canonical, err = check_preset(preset)
    if err or canonical not in WINDOW_PRESETS:
        return None, None, None, (err or f"preset must be one of {', '.join(WINDOW_PRESETS)}")
    s, e = ghl_date_bounds(canonical)
    return s, e, canonical, None


def check(start: str | None, end: str | None, today: date | None = None) -> dict | None:
    """{since, until, days, yesterday, preset?, warning?, last_n?} for a dated window, or None without dates."""
    if not start or not end:
        return None
    try:
        s, e = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])
    except ValueError:
        return None
    from core.constants import ghl_date_bounds
    today = today or date.today()
    yesterday = today - timedelta(days=1)
    days = (e - s).days + 1
    out = {"since": s.isoformat(), "until": e.isoformat(), "days": days, "yesterday": yesterday.isoformat()}
    for preset, n in LAST_N_PRESETS.items():
        ps, pe = ghl_date_bounds(preset, today)
        if (s.isoformat(), e.isoformat()) == (ps, pe):
            out["preset"] = preset
            return out
    for preset, n in LAST_N_PRESETS.items():
        lag = (yesterday - e).days
        if days == n and 1 <= lag <= MAX_LAG_DAYS:
            ps, pe = ghl_date_bounds(preset, today)
            out["last_n"] = {"preset": preset, "start": ps, "end": pe}
            out["warning"] = (f"These {n} days end on {e.isoformat()}, {lag} day{'s' if lag > 1 else ''} before "
                              f"yesterday ({yesterday.isoformat()}), so they are NOT the last {n} days, which are "
                              f"{ps} to {pe}. Never call this window 'the last {n} days'; if that is what was "
                              f"asked, call again with preset='{preset}'.")
    return out


def stamp(result: dict, start, end, preset=None) -> dict:
    """Adds `window_check` (and the preset asked for) to a tool result dict, in place."""
    if not isinstance(result, dict):
        return result
    info = check(start, end)
    if info is not None:
        if preset:
            info["asked_preset"] = preset
        result["window_check"] = info
    return result
