"""
ai/prompts/dates.py
-------------------
The date line every agent's prompt ends with: today with its weekday, and the calendar weeks spelled out, so
"last Monday", "this week" and "last week" mean the same dates to every agent (QA 2026-11-29: S6, O4, O8).
"""

from datetime import date, timedelta
from core.constants import agency_today


def _d(day: date) -> str:
    return f"{day.strftime('%a')} {day.isoformat()}"


def week_windows(today: date | None = None) -> dict:
    """This week (Monday to today), last week (the previous Monday to Sunday) and last Monday, as ISO dates."""
    today = today or agency_today()
    monday = today - timedelta(days=today.weekday())
    last_monday = monday - timedelta(days=7)
    return {"today": today, "this_week": (monday, today), "last_week": (last_monday, monday - timedelta(days=1)),
            "last_monday": monday if today != monday else last_monday}


def date_line(today: date | None = None) -> str:
    """Today's date with its weekday, and what the relative weeks mean in dates."""
    w = week_windows(today)
    (tw0, tw1), (lw0, lw1) = w["this_week"], w["last_week"]
    return (f"\nToday is {w['today'].strftime('%A')} {w['today'].isoformat()}. Weeks run Monday to Sunday: "
            f"\"this week\" is {_d(tw0)} to {_d(tw1)} (today is still filling in), \"last week\" is {_d(lw0)} to "
            f"{_d(lw1)}, \"last Monday\" is {_d(w['last_monday'])}. \"Last 7 days\" is the 7 complete days ending "
            "yesterday, a different window from last week. Name the dates of every window you report.\n")
