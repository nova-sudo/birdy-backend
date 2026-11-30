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

from contextvars import ContextVar
from datetime import date, timedelta

LAST_N_PRESETS = {"last_7d": 7, "last_14d": 14, "last_30d": 30}
# Presets a date-taking tool accepts in place of dates (QA4 D1/D2/D5: the model passed 30 Oct-28 Nov for "this month
# so far", and labelled 15-21 Nov "last week (16-22 Nov)"; the server works every one of these out instead).
WINDOW_PRESETS = ("today", "yesterday", "last_7d", "last_14d", "last_30d", "this_week", "last_week", "mtd",
                  "this_month", "last_month", "this_quarter", "last_quarter", "this_week_mon_today")
# Other names for them. this_month_vs_last names a comparison; as one window it is the month to date.
PRESET_NAMES = {"month_to_date": "mtd", "this_month_so_far": "mtd", "this_month_vs_last": "mtd",
                "mtd_vs_last_month": "mtd", "this_week_mon_today": "this_week", "week_to_date": "this_week",
                "last_week_mon_sun": "last_week", "previous_week": "last_week", "this_week_vs_last": "this_week",
                "last_week_vs_previous": "last_week"}
MAX_LAG_DAYS = 3

PRESET_PARAM = {
    "type": "string", "enum": list(WINDOW_PRESETS) + ["this_month_vs_last"],
    "description": ("The window by name, worked out by the server in the account's timezone; never compute "
                    "dates yourself. last_7d = the 7 complete days ending yesterday (likewise last_14d, last_30d); "
                    "last_week = Monday to Sunday of last week; this_week = Monday to today (today so far); mtd / "
                    "this_month / this_month_vs_last = the 1st of this month to yesterday; today = today so far. "
                    "start_date / end_date are ignored when it is given."),
}


def canonical_preset(preset) -> str | None:
    """The WINDOW_PRESETS name for a preset or one of its other names, else None."""
    p = str(preset or "").strip().lower()
    p = PRESET_NAMES.get(p, p)
    return p if p in WINDOW_PRESETS else None


def account_day() -> date:
    """Today in the agency's timezone (core.constants.agency_today)."""
    from core.constants import agency_today
    return agency_today()


def partial_day_note(now=None) -> str:
    """'includes today so far, until 14:05 account time'."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from core.constants import AGENCY_TZ
    now = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(AGENCY_TZ))
    return f"includes today so far, until {now.strftime('%H:%M')} account time"


def preset_dates(preset, day: date | None = None) -> tuple:
    """(start, end) ISO strings for a WINDOW_PRESETS name (or another name for one), worked out from `day` (the
    agency's today by default), or (None, None) for an unknown name. Every window ends yesterday except today and
    this_week, which run to today (today so far)."""
    from core.constants import ghl_date_bounds
    p = canonical_preset(preset)
    if p is None:
        return None, None
    day = day or account_day()
    yesterday = day - timedelta(days=1)
    monday = day - timedelta(days=day.weekday())
    if p == "today":
        return day.isoformat(), day.isoformat()
    if p == "this_week":
        return monday.isoformat(), day.isoformat()
    if p == "last_week":
        return (monday - timedelta(days=7)).isoformat(), (monday - timedelta(days=1)).isoformat()
    if p in ("mtd", "this_month"):
        return yesterday.replace(day=1).isoformat(), yesterday.isoformat()
    if p == "this_quarter":
        q = ((yesterday.month - 1) // 3) * 3 + 1
        return yesterday.replace(month=q, day=1).isoformat(), yesterday.isoformat()
    return ghl_date_bounds(p, day)


def previous_for(preset, start: str, end: str) -> tuple:
    """(start, end) of the window a preset's window is compared with: the same days of the month before for the
    month to date (1-28 Nov against 1-28 Oct, cut at the end of a shorter month), the month before for last_month,
    the same weekdays of the week before for this_week / last_week, else the same number of days just before."""
    import calendar
    p = canonical_preset(preset)
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    month_end = (e + timedelta(days=1)).day == 1
    if p is None and s.day == 1 and (s.year, s.month) == (e.year, e.month):
        # Dates given that are a whole month, or the month to date (the 1st to yesterday), are compared the
        # same way as the named windows.
        if month_end:
            p = "last_month"
        elif e == account_day() - timedelta(days=1):
            p = "mtd"
    if p in ("mtd", "this_month") and s.day == 1:
        prev_last = s - timedelta(days=1)
        prev_start = prev_last.replace(day=1)
        last_day = calendar.monthrange(prev_start.year, prev_start.month)[1]
        return prev_start.isoformat(), prev_start.replace(day=min(e.day, last_day)).isoformat()
    if p == "last_month" and s.day == 1 and month_end:
        prev_last = s - timedelta(days=1)
        return prev_last.replace(day=1).isoformat(), prev_last.isoformat()
    if p in ("this_week", "last_week"):
        return (s - timedelta(days=7)).isoformat(), (e - timedelta(days=7)).isoformat()
    days = (e - s).days + 1
    return (s - timedelta(days=days)).isoformat(), (s - timedelta(days=1)).isoformat()


def short_span(start: str, end: str) -> str:
    """'16-22 Nov', '30 Oct-5 Nov', '28 Nov' (an en dash between the days)."""
    s, e = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])

    def one(d):
        return f"{d.day} {d.strftime('%b')}"
    if s == e:
        return one(s)
    if (s.year, s.month) == (e.year, e.month):
        return f"{s.day}\u2013{one(e)}"
    return f"{one(s)}\u2013{one(e)}"


def window_text(start, end, now=None) -> str | None:
    """One window's dates for the answer to copy: 'Mon 16 – Sun 22 Nov 2026', with the partial-day note when
    it runs to today. None without dates."""
    if not start or not end:
        return None
    try:
        s, e = date.fromisoformat(str(start)[:10]), date.fromisoformat(str(end)[:10])
    except ValueError:
        return None

    from ai.team.windows import human_span
    # In words, never ISO (QA5 A3): 'Mon 23 – Sun 29 Nov 2026'.
    text = human_span(s, e, weekdays=True)
    if e >= account_day():
        text += f" ({partial_day_note(now)})"
    return text


def pair_text(start_a, end_a, start_b, end_b) -> str | None:
    """Both windows of a comparison, the later first: '16-22 Nov against 9-15 Nov'."""
    if not (start_a and end_a and start_b and end_b):
        return None
    return f"{short_span(start_b, end_b)} against {short_span(start_a, end_a)}"


def overlaps(a: tuple, b: tuple) -> bool:
    return bool(a[0] and b[0]) and a[0] <= b[1] and b[0] <= a[1]


def separate_windows(a: tuple, b: tuple, preset_b=None) -> tuple:
    """(a, b, note or None) with a the earlier window. Two windows that share days are never compared (QA4 D3:
    last_14d against last_7d reported "leads -51%" for 15-28 Nov against 22-28 Nov, while the real change was 76 to
    73): the later-ending window (the shorter one when they end together) is kept and compared with the window
    just before it instead, with a note saying so."""
    if not overlaps(a, b):
        return a, b, None
    def key(w):
        return (w[1], w[0])   # later end first; on the same end, the later start (the shorter window)
    keep, other = (b, a) if key(b) >= key(a) else (a, b)
    prev = previous_for(preset_b if keep is b else None, keep[0], keep[1])
    # The move said the way the answer copies it (QA5 A4): "Compared 23-29 Nov with 16-22 Nov, because the last
    # 14 days include the last 7."
    note = (f"Compared {short_span(*keep)} with {short_span(*prev)}, because {_overlap_words(other, keep)}. Two "
            f"windows that share days are never compared: a change between them would count the same days twice.")
    return prev, keep, note


def _window_words(w: tuple) -> str:
    """'the last 7 days', 'last week', 'this week', 'this month', else '16-22 Nov'."""
    for name, words in (("last_7d", "the last 7 days"), ("last_14d", "the last 14 days"), ("last_30d", "the last 30 days"),
                        ("last_week", "last week"), ("this_week", "this week"), ("mtd", "this month")):
        if tuple(preset_dates(name)) == tuple(w):
            return words
    return short_span(*w)


def _overlap_words(other: tuple, keep: tuple) -> str:
    """Why two windows were moved apart: 'the last 14 days include the last 7'."""
    o, k = _window_words(other), _window_words(keep)
    contains = other[0] <= keep[0] and keep[1] <= other[1]
    if o.startswith("the last ") and k.startswith("the last ") and contains:
        return f"{o} include {k[:-len(' days')]}"
    if contains:
        return f"{o} {'include' if o.startswith('the last ') else 'includes'} {k}"
    return f"{o} and {k} share days"


CLAMP_NOTE = "Ends yesterday (today isn't complete)"
# The last clamp in this task: {"end": served end, "note": ...}, read back by check() and date_args.window_info.
_CLAMPED: ContextVar = ContextVar("window_clamped", default=None)


def clamp(start, end, today: date | None = None) -> tuple:
    """(start, end, note or None, error or None) for an explicit window (QA3 W14: the model passed 22-29 Nov on
    29 Nov, so the funnel counted half of today). An end of today or later becomes yesterday, with a note; a
    window that starts today or later is refused, since only the "today" preset may include today. Dates keep
    their type (str or date)."""
    _CLAMPED.set(None)
    if not end:
        return start, end, None, None
    try:
        e = end if isinstance(end, date) else date.fromisoformat(str(end)[:10])
        s = None if not start else (start if isinstance(start, date) else date.fromisoformat(str(start)[:10]))
    except ValueError:
        return start, end, None, None
    today = today or account_day()
    yesterday = today - timedelta(days=1)
    if e < today:
        return start, end, None, None
    if s is not None and s > yesterday:
        return start, end, None, (f"{s.isoformat()} to {e.isoformat()} has no complete day (today, "
                                  f"{today.isoformat()}, isn't complete). Use preset 'today' for today so far, or a "
                                  f"window ending {yesterday.isoformat()}.")
    note = f"{CLAMP_NOTE}: asked to {e.isoformat()}, served to {yesterday.isoformat()}."
    _CLAMPED.set({"end": yesterday.isoformat(), "note": note})
    return start, (yesterday if isinstance(end, date) else yesterday.isoformat()), note, None


def clamp_note(end) -> str | None:
    """The clamp note when `end` is the end the last clamp served."""
    c = _CLAMPED.get()
    return c["note"] if c and end is not None and str(end)[:10] == c["end"] else None


def resolve(preset, start_date, end_date) -> tuple:
    """(start, end, preset or None, error or None). A preset wins over dates and is worked out here
    (preset_dates); explicit dates are clamped to end yesterday (clamp)."""
    if not preset:
        start_date, end_date, _, err = clamp(start_date, end_date)
        return start_date, end_date, None, err
    canonical = canonical_preset(preset)
    if canonical is None:
        return None, None, None, f"preset must be one of {', '.join(WINDOW_PRESETS)}"
    s, e = preset_dates(canonical)
    if s and e and s > e:
        return None, None, canonical, f"{canonical} has no complete day yet (today is {account_day().isoformat()})."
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
    today = today or account_day()
    yesterday = today - timedelta(days=1)
    days = (e - s).days + 1
    out = {"since": s.isoformat(), "until": e.isoformat(), "days": days, "yesterday": yesterday.isoformat()}
    if note := clamp_note(e):
        out["clamped"] = note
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
        # Every windowed result states its dates in words (QA4 D5), and says when today is still filling in.
        if text := window_text(start, end):
            result.setdefault("window_text", text)
        if str(end)[:10] >= account_day().isoformat():
            result["partial_day"] = partial_day_note()
    return result
