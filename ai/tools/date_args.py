"""
ai/tools/date_args.py
---------------------
Explicit date windows for the call tools ("Monday 17 Nov against Monday 10 Nov", "1-7 Oct").

A date the calendar doesn't have ("31 November") or a window that ends before it starts is an error that says
so, never a silent fallback to a preset. Every window comes back with its weekdays, so the model can say
"Mon 17 Nov" and be checked.
"""

from datetime import date, timedelta

MAX_WINDOW_DAYS = 400


class DateArgError(ValueError):
    pass


def parse_day(value, name: str) -> date:
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise DateArgError(f"{name} must be a date written YYYY-MM-DD")
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        raise DateArgError(f"{name} {value!r} is not a real date (YYYY-MM-DD; e.g. November has 30 days)") from None


def parse_window(start_date, end_date, *, today: date | None = None, name: str = "") -> tuple[date, date]:
    """(start, end), both inclusive. end defaults to start (one day). Refuses windows that end before they
    start, start after today, or are longer than MAX_WINDOW_DAYS."""
    today = today or date.today()
    label = f"{name} " if name else ""
    start = parse_day(start_date, f"{label}start_date")
    end = parse_day(end_date, f"{label}end_date") if end_date not in (None, "") else start
    if end < start:
        raise DateArgError(f"{label}end_date {end.isoformat()} is before start_date {start.isoformat()}")
    if start > today:
        raise DateArgError(f"{label}start_date {start.isoformat()} is in the future (today is {describe(today)})")
    if (end - start).days + 1 > MAX_WINDOW_DAYS:
        raise DateArgError(f"{label}window is longer than {MAX_WINDOW_DAYS} days")
    # Ends yesterday at the latest: today isn't complete (QA3 W14); only the "today" preset includes it.
    from ai.tools.window_check import clamp
    start, end, _, err = clamp(start, end, today)
    if err:
        raise DateArgError(f"{label}{err}")
    return start, end


def describe(d: date) -> str:
    """'Mon 2026-11-17'."""
    return f"{d.strftime('%a')} {d.isoformat()}"


def window_info(start: date, end: date, today: date | None = None) -> dict:
    today = today or date.today()
    out = {"since": start.isoformat(), "until": end.isoformat(), "from": describe(start), "to": describe(end),
           "days": (end - start).days + 1}
    if end >= today:
        out["includes_today"] = True   # today is still filling in (the "today" preset only)
    from ai.tools.window_check import clamp_note
    if note := clamp_note(end.isoformat()):
        out["clamped"] = note
    return out


def previous_window(start: date, end: date) -> tuple[date, date]:
    """The window of the same length just before [start, end]."""
    length = (end - start).days + 1
    return start - timedelta(days=length), start - timedelta(days=1)
