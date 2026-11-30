"""
ai/team/windows.py
------------------
QA4 G1: the dates a tool result covers, read off the result itself, for the reply's "Dates:" line and the route
row ("Account summary · 22–28 Nov" instead of the raw "last_7d").

Tools say their window in a few shapes: a ready `window_text`, or a dict under `window` / `window_check` /
`window_a` + `window_b` / `period` with since/until, start/end or start_date/end_date (or those keys at the top
level). Pure JSON work; nothing reads the database.
"""

from __future__ import annotations

import json
import re
from datetime import date

_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
_PAIRS = (("since", "until"), ("start_date", "end_date"), ("start", "end"), ("from_date", "to_date"))
_WINDOW_KEYS = ("window", "window_check", "period", "window_b", "window_a", "current_window", "previous_window")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _day(v) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _pair(d) -> tuple[date, date] | None:
    if not isinstance(d, dict):
        return None
    for a, b in _PAIRS:
        s, e = _day(d.get(a)), _day(d.get(b))     # "since" alone runs to now: not a window to state
        if s and e and s <= e:
            return s, e
    return None


def _parse(result):
    if isinstance(result, dict):
        return result
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


_RAW_WINDOW = re.compile(r'"(window_text|window|window_check|period|window_b|window_a|checked_at)"\s*:\s*("[^"]*"|\{[^{}]*\})')


def _from_raw(result) -> dict | None:
    """The window fields of a result cut down to a text preview (serialize_with_truncation), read off the text."""
    text = result if isinstance(result, str) else None
    if not text or '"preview"' not in text:
        return None
    text = text.replace('\\"', '"')
    found = {}
    for m in _RAW_WINDOW.finditer(text):
        if m.group(1) in found:
            continue
        try:
            found[m.group(1)] = json.loads(m.group(2))
        except ValueError:
            continue
    return found or None


_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_DATE_TOKEN = re.compile(r"(?P<iso>\d{4}-\d{2}-\d{2})|(?P<year>\b20\d\d\b)|"
                         r"(?P<month>\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\b\.?)|"
                         r"(?P<day>(?<![\d:.])\b\d{1,2}(?:st|nd|rd|th)?\b(?![:.]\d))", re.I)


def days_in_text(text: str | None, year: int | None = None) -> list[date]:
    """The dates a window line names, in order, whether ISO ('2026-11-23') or in words ('Mon 23 – Sun 29 Nov 2026',
    '30 Oct–5 Nov', '23 Nov against 16 Nov'), QA5 A3. A day takes the next month (and year) written after it; a
    missing year is `year` (the agency's by default)."""
    out: list[list] = []          # [day, month or None, year or None]
    for m in _DATE_TOKEN.finditer(text or ""):
        if m.group("iso"):
            d = _day(m.group("iso"))
            if d:
                out.append([d.day, d.month, d.year])
        elif m.group("day"):
            out.append([int(re.match(r"\d+", m.group("day")).group(0)), None, None])
        elif m.group("month"):
            mon = _MONTHS.index(m.group("month")[:3].title()) + 1
            for item in out:
                if item[1] is None:
                    item[1] = mon
        elif m.group("year"):
            for item in out:
                if item[2] is None and item[1] is not None:
                    item[2] = int(m.group("year"))
    if year is None:
        from core.constants import agency_today
        year = agency_today().year
    days = []
    for d, mon, y in out:
        if mon is None:
            continue
        try:
            days.append(date(y or year, mon, d))
        except ValueError:
            continue
    return days


def human_span(s: date, e: date, weekdays: bool = False) -> str:
    """A window in words for the owner (QA5 A3: 'Mon 2026-11-23 to Sun 2026-11-29' leaked): 'Mon 23 – Sun 29 Nov
    2026' with weekdays, '23–29 Nov 2026' without; one day 'Mon 23 Nov 2026'."""
    def wd(d):
        return f"{_WEEKDAYS[d.weekday()]} " if weekdays else ""
    if s == e:
        return f"{wd(s)}{s.day} {_MONTHS[s.month - 1]} {s.year}"
    if not weekdays:
        return long(s, e)
    if (s.year, s.month) == (e.year, e.month):
        return f"{wd(s)}{s.day} – {wd(e)}{e.day} {_MONTHS[e.month - 1]} {e.year}"
    if s.year == e.year:
        return f"{wd(s)}{s.day} {_MONTHS[s.month - 1]} – {wd(e)}{e.day} {_MONTHS[e.month - 1]} {e.year}"
    return f"{wd(s)}{s.day} {_MONTHS[s.month - 1]} {s.year} – {wd(e)}{e.day} {_MONTHS[e.month - 1]} {e.year}"


_WD = r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*\.?,?\s+"
_ISO_SPAN = re.compile(rf"(?<![\w/=?&\-])({_WD})?(\d{{4}}-\d{{2}}-\d{{2}})(?![\w\-])"
                       rf"(?:\s*(?:to|–|—|-|through|until|till)\s*({_WD})?(\d{{4}}-\d{{2}}-\d{{2}})(?![\w\-]))?")
_KEEP_RAW = re.compile(r":::ui.*?:::|\]\([^)]*\)|`[^`\n]*`", re.S)


def humanize_dates(text: str | None) -> str:
    """Raw ISO dates in owner-facing text in words ('Mon 2026-11-23 to Sun 2026-11-29' -> 'Mon 23 – Sun 29 Nov
    2026'), QA5 A3. Forms, links and code are left alone."""
    if not text or not _ISO.search(text):
        return text

    def one(m: re.Match) -> str:
        s, e = _day(m.group(2)), _day(m.group(4)) if m.group(4) else None
        if s is None or (m.group(4) and e is None):
            return m.group(0)
        e = e or s
        if e < s:
            return m.group(0)
        return human_span(s, e, weekdays=bool(m.group(1) or m.group(3)))

    out, last = [], 0
    for k in _KEEP_RAW.finditer(text):
        out.append(_ISO_SPAN.sub(one, text[last:k.start()]))
        out.append(k.group(0))
        last = k.end()
    out.append(_ISO_SPAN.sub(one, text[last:]))
    return "".join(out)


def result_windows(result) -> list[tuple[date, date]]:
    """The windows a tool result says it covers, the later first: [(start, end)], [] when it says none."""
    parsed = _parse(result)
    if parsed and "preview" in parsed and parsed.get("_truncated"):
        parsed = {**(_from_raw(result) or {}), **{k: v for k, v in parsed.items() if k != "preview"}}
    if not parsed:
        return []
    text = parsed.get("window_text")
    if isinstance(text, str):
        days = days_in_text(text)
        if len(days) >= 4:
            return [(days[0], days[1]), (days[2], days[3])]
        if len(days) == 2 and "against" in text:
            return [(days[0], days[0]), (days[1], days[1])]
        if len(days) >= 2:
            return [(days[0], days[1])]
        if len(days) == 1:
            return [(days[0], days[0])]
    out = []
    for key in _WINDOW_KEYS:
        p = _pair(parsed.get(key))
        if p and p not in out:
            out.append(p)
            if key in ("window", "window_check", "period"):
                break       # the result's own window; previous_window only counts beside window_a/b
    if not out:
        p = _pair(parsed)
        if p:
            out.append(p)
    return out[:2]


def short(s: date, e: date) -> str:
    """'22–28 Nov', '30 Oct–28 Nov', '28 Nov'."""
    if s == e:
        return f"{s.day} {_MONTHS[s.month - 1]}"
    if (s.year, s.month) == (e.year, e.month):
        return f"{s.day}–{e.day} {_MONTHS[e.month - 1]}"
    return f"{s.day} {_MONTHS[s.month - 1]}–{e.day} {_MONTHS[e.month - 1]}"


def long(s: date, e: date) -> str:
    """'22–28 Nov 2026' (both years when they differ)."""
    if s.year != e.year:
        return f"{s.day} {_MONTHS[s.month - 1]} {s.year}–{e.day} {_MONTHS[e.month - 1]} {e.year}"
    return f"{short(s, e)} {e.year}"


def label(result) -> str | None:
    """The route row's dates for one result: '22–28 Nov', or '22–28 Nov vs 15–21 Nov' for a comparison."""
    wins = result_windows(result)
    if not wins:
        return None
    return " vs ".join(short(*w) for w in wins)


def preset_label(preset: str) -> str | None:
    """A preset's dates as the server resolves them today ('last_7d' -> '22–28 Nov'); None for an unknown or
    open-ended preset."""
    try:
        from core.constants import ghl_date_bounds
        s, e = ghl_date_bounds(str(preset))
    except Exception:
        return None
    s, e = _day(s), _day(e)
    return short(s, e) if s and e else None


def snapshot_day(result) -> date | None:
    """The day a live snapshot was read (`checked_at`), for a result with no window of its own (account health)."""
    parsed = _parse(result)
    if parsed and parsed.get("_truncated"):
        parsed = {**(_from_raw(result) or {}), **parsed}
    if not parsed or result_windows(result):
        return None
    return _day(parsed.get("checked_at") or parsed.get("as_of"))
