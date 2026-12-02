import os as _os
from datetime import date as _date, datetime as _datetime, timedelta

# The agency's own day (QA4 D1/D2/F1): every preset window ("yesterday", "last 7 days", "last week", "this month")
# is worked out from the date in the accounts' timezone, never the server's or the browser's clock. At 00:50 EET on
# 30 Nov it is still 29 Nov in London, so yesterday is 28 Nov. Clients' accounts are mostly Europe/London.
AGENCY_TZ = _os.getenv("AGENCY_TIMEZONE", "Europe/London")


def agency_today(now=None) -> _date:
    """Today's date in the agency's timezone (AGENCY_TZ), the day every preset window is counted from."""
    return account_today(AGENCY_TZ, now)


def agency_yesterday(now=None) -> _date:
    """The last complete day in the agency's timezone: where every last_Nd window ends."""
    return agency_today(now) - timedelta(days=1)


# ---------------------------------------------------------------------------
# Meta preset taxonomy
# ---------------------------------------------------------------------------
#
# ONGOING — windows that keep shifting; need to refresh on a cadence (every
# 5h via Vercel cron, or the legacy hourly APScheduler on Azure).
#
# STATIC — windows that only change at period boundaries (1st of month,
# new quarter, new year). Refreshed by the monthly cron on the 1st.
# ---------------------------------------------------------------------------

META_ONGOING_PRESETS = [
    "maximum",
    "today",
    "yesterday",
    "this_week_mon_today",
    "last_7d",
    "last_14d",
    "last_30d",
    "this_month",
    "this_quarter",
    "this_year",
]

META_STATIC_PRESETS = [
    "last_month",
    "last_quarter",
    "last_year",
]

META_CACHE_PRESETS = META_ONGOING_PRESETS + META_STATIC_PRESETS

# Legacy tiered names — kept for backward compat with any callers that
# imported them. New code should use ONGOING / STATIC.
META_PRESETS_FREQUENT = [
    "today",
    "yesterday",
    "this_week_mon_today",
    "last_7d",
]

META_PRESETS_SLOW = [
    "maximum",
    "last_14d",
    "last_30d",
    "this_month",
    "last_month",
    "this_quarter",
    "last_quarter",
    "this_year",
    "last_year",
]

PRESET_ALIAS = {
    "maximum":             "maximum",
    "data_maximum":        "maximum",
    "today":               "today",
    "yesterday":           "yesterday",
    "this_week":           "this_week_mon_today",
    "this_week_mon_today": "this_week_mon_today",
    "last_7d":             "last_7d",
    "last_14d":            "last_14d",
    "last_30d":            "last_30d",
    "this_month":          "this_month",
    "last_month":          "last_month",
    "this_quarter":        "this_quarter",
    "last_quarter":        "last_quarter",
    "this_year":           "this_year",
    "last_year":           "last_year",
}

# The window immediately before each preset, for dashkit's `compare: 'previous'`.
# Only targets that are themselves cached presets (PRESET_ALIAS keys) are
# listed: the caches store one bucket per canonical preset. The rolling
# windows (last_7d / last_14d / last_30d) have no "previous N days" bucket;
# for Meta-backed metrics (daily rows in meta_daily_spend)
# services/dashboards_resolve computes their previous window from the daily
# rows instead, and for everything else they have no `previous`. this_week has no last_week bucket, so no `previous`.
# Whether a group actually holds the target bucket is checked per group by the
# resolver (_covers), so a missing bucket never produces an all-time fallback.
PREVIOUS_PRESET = {
    "this_month":   "last_month",
    "this_quarter": "last_quarter",
    "this_year":    "last_year",
    "today":        "yesterday",
}


def previous_preset(preset: str):
    """The cached preset covering the window before `preset`, or None when there is none."""
    target = PREVIOUS_PRESET.get(preset)
    return target if target in PRESET_ALIAS else None


# ---------------------------------------------------------------------------
# dashkit query windows (POST /api/dashboards/query)
# ---------------------------------------------------------------------------
# Inclusive date ranges for a dashkit window. last_Nd is the N complete days
# ending YESTERDAY (the one "last N days" definition, the same as Meta's own
# date_preset and GHL_PRESET_DATE_RANGE below), so a "last 7 days" chart has
# 7 points and never a partial today. this_* runs from the period's first day
# to today (today is partial there by definition), last_* is the whole
# preceding period. `maximum` has no start of its own (the query engine reads
# it from the data) and no previous period.

_ROLLING_DAYS = {"last_7d": 7, "last_14d": 14, "last_30d": 30}
_PERIOD_MONTHS = {"month": 1, "quarter": 3, "year": 12}


def _period_start(day: _date, period: str) -> _date:
    if period == "week":
        return day - timedelta(days=day.weekday())
    if period == "month":
        return day.replace(day=1)
    if period == "quarter":
        return day.replace(month=((day.month - 1) // 3) * 3 + 1, day=1)
    return day.replace(month=1, day=1)


def _period_before(start: _date, period: str) -> _date:
    """First day of the calendar period before the one starting on `start`."""
    if period == "week":
        return start - timedelta(days=7)
    index = start.year * 12 + (start.month - 1) - _PERIOD_MONTHS[period]
    return _date(index // 12, index % 12 + 1, 1)


_CALENDAR_PRESETS = {
    "this_week_mon_today": ("this", "week"),
    "this_month": ("this", "month"),
    "this_quarter": ("this", "quarter"),
    "this_year": ("this", "year"),
    "last_month": ("last", "month"),
    "last_quarter": ("last", "quarter"),
    "last_year": ("last", "year"),
}


def _parse_day(value) -> _date:
    """A strict YYYY-MM-DD date (no ISO week dates or other forms fromisoformat allows)."""
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f"Not a YYYY-MM-DD date: {value!r}")
    return _datetime.strptime(value, "%Y-%m-%d").date()


def bucket_spans_window(preset: str) -> bool:
    """
    Whether the cached bucket of canonical `preset` covers the same days as
    window_range: calendar windows, today and yesterday. Not maximum (no start).
    Not last_Nd either: those now end yesterday everywhere, but GHL buckets
    written before that change still span N+1 days until their next refresh,
    so the daily rows stay the source for them.
    """
    return preset in _CALENDAR_PRESETS or preset in ("today", "yesterday")


def window_range(window: dict, today: _date = None):
    """
    (from, to) inclusive dates for a dashkit window ({preset} or {from, to}).
    `from` is None for `maximum`. Raises ValueError for an unknown preset or a
    malformed / reversed custom range.
    """
    today = today or agency_today()
    if "preset" not in window:
        start, end = _parse_day(window.get("from")), _parse_day(window.get("to"))
        if start > end:
            raise ValueError(f"Window from {start} is after to {end}")
        return start, end
    preset = PRESET_ALIAS.get(window["preset"])
    if preset is None:
        raise ValueError(f"Unknown window preset {window['preset']!r}")
    if preset == "maximum":
        return None, today
    if preset == "today":
        return today, today
    if preset == "yesterday":
        day = today - timedelta(days=1)
        return day, day
    if preset in _ROLLING_DAYS:
        return today - timedelta(days=_ROLLING_DAYS[preset]), today - timedelta(days=1)
    kind, period = _CALENDAR_PRESETS[preset]
    start = _period_start(today, period)
    if kind == "this":
        return start, today
    prev = _period_before(start, period)
    return prev, start - timedelta(days=1)


def previous_window(window: dict, today: _date = None):
    """
    The period before a dashkit window, as inclusive (from, to) dates, or None
    for `maximum`:
      this_*      -> the preceding calendar period cut to the same elapsed
                     length, clamped to that period's last day (31 Mar's
                     this_month compares with 1-28 Feb, not 1 Feb-3 Mar);
      last_*      -> the preceding calendar period;
      everything else (today, yesterday, last_Nd, custom) -> the same number of
                     days immediately before.
    """
    today = today or agency_today()
    start, end = window_range(window, today)
    if start is None:
        return None
    preset = PRESET_ALIAS.get(window["preset"]) if "preset" in window else None
    if preset in _CALENDAR_PRESETS:
        kind, period = _CALENDAR_PRESETS[preset]
        prev_start = _period_before(start, period)
        prev_last = start - timedelta(days=1)
        if kind == "last":
            return prev_start, prev_last
        elapsed = (end - start).days
        return prev_start, min(prev_start + timedelta(days=elapsed), prev_last)
    length = (end - start).days + 1
    return start - timedelta(days=length), start - timedelta(days=1)


# (days back to start, days back to end), inclusive. The rolling last_Nd windows
# are the N complete days ending yesterday: Meta's date_preset=last_7d is that
# window, and it was (7, 0) here (8 days including a partial today), so one
# "last 7 days" meant two windows (M19). preset_window() states the dates.
GHL_PRESET_DATE_RANGE = {
    "maximum":             None,
    "today":               (0, 0),
    "yesterday":           (1, 1),
    "this_week_mon_today": "this_week_mon",
    "last_7d":             (7, 1),
    "last_14d":            (14, 1),
    "last_30d":            (30, 1),
    "this_month":          "this_month",
    "last_month":          "last_month",
    "this_quarter":        "this_quarter",
    "last_quarter":        "last_quarter",
    "this_year":           "this_year",
    "last_year":           "last_year",
}


# ---------------------------------------------------------------------------
# GHL date-bound helpers (shared by router + caching service)
# ---------------------------------------------------------------------------


def ghl_date_bounds(preset_key: str, today=None):
    """
    Convert a preset key to (start_iso, end_iso) date strings (yyyy-mm-dd).
    Returns (None, None) for 'maximum' (all-time). `today` (a date) gives the bounds as of
    that day, e.g. the ad account's own date when Meta resolved the preset.
    """
    today = today or agency_today()
    spec = GHL_PRESET_DATE_RANGE.get(preset_key)
    if spec is None:
        return None, None
    if isinstance(spec, tuple):
        start_days, end_days = spec
        return (
            (today - timedelta(days=start_days)).isoformat(),
            (today - timedelta(days=end_days)).isoformat(),
        )
    if spec == "this_week_mon":
        s = today - timedelta(days=today.weekday())
        return s.isoformat(), today.isoformat()
    if spec == "this_week_sun":
        s = today - timedelta(days=(today.weekday() + 1) % 7)
        return s.isoformat(), today.isoformat()
    if spec == "this_month":
        return today.replace(day=1).isoformat(), today.isoformat()
    if spec == "last_month":
        first_this = today.replace(day=1)
        last_prev = first_this - timedelta(days=1)
        first_prev = last_prev.replace(day=1)
        return first_prev.isoformat(), last_prev.isoformat()
    if spec == "this_quarter":
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        return today.replace(month=q_start_month, day=1).isoformat(), today.isoformat()
    if spec == "last_quarter":
        q_start_month = ((today.month - 1) // 3) * 3 + 1
        q_start = today.replace(month=q_start_month, day=1)
        last_q_end = q_start - timedelta(days=1)
        last_q_start_month = ((last_q_end.month - 1) // 3) * 3 + 1
        return last_q_end.replace(month=last_q_start_month, day=1).isoformat(), last_q_end.isoformat()
    if spec == "this_year":
        return today.replace(month=1, day=1).isoformat(), today.isoformat()
    if spec == "last_year":
        return today.replace(year=today.year - 1, month=1, day=1).isoformat(), today.replace(year=today.year - 1, month=12, day=31).isoformat()
    return None, None


def preset_window(preset_key: str) -> dict:
    """The dates a preset covers, for a tool result to state: {preset, start, end, includes_today}.
    start is None for maximum. includes_today says the last day is today and still filling."""
    start, end = ghl_date_bounds(preset_key)
    today = agency_today().isoformat()
    end = end or today
    return {"preset": preset_key, "start": start, "end": end, "includes_today": end == today}


def valid_presets() -> list:
    """The preset names a tool accepts (canonical names and their aliases)."""
    return list(PRESET_ALIAS)


def unknown_preset_error(preset) -> str:
    return (f"Unknown preset {preset!r}. Valid presets: {', '.join(PRESET_ALIAS)}. "
            "For a calendar month pass it as YYYY-MM (where the tool accepts that), or use a tool that "
            "takes start_date and end_date (get_meta_insights_live, get_meta_insights_monthly).")


def check_preset(preset, default: str = "maximum"):
    """(canonical preset, None) for a known preset or alias, else (None, error text). An empty value is
    `default`. Unknown values used to fall through to a cache miss and read as zeros (O2)."""
    if preset is None or (isinstance(preset, str) and not preset.strip()):
        return PRESET_ALIAS.get(default, default), None
    canonical = PRESET_ALIAS.get(str(preset).strip())
    if canonical is None:
        return None, unknown_preset_error(preset)
    return canonical, None


def month_window(value):
    """(first day, last day) ISO strings for a 'YYYY-MM' month, else None."""
    import re
    from calendar import monthrange
    m = re.fullmatch(r"(\d{4})-(\d{2})", str(value or "").strip())
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    if not 1 <= month <= 12:
        return None
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{monthrange(year, month)[1]:02d}"


def ghl_date_bounds_mmddyyyy(preset_key: str):
    """
    Same as ghl_date_bounds but returns dates in mm-dd-yyyy format
    as required by the GHL Opportunities Search API.
    Returns (None, None) for 'maximum'.
    """
    start_iso, end_iso = ghl_date_bounds(preset_key)
    if start_iso is None:
        return None, None
    # Convert yyyy-mm-dd → mm-dd-yyyy
    def _convert(iso_str):
        parts = iso_str.split("-")
        return f"{parts[1]}-{parts[2]}-{parts[0]}"
    return _convert(start_iso), _convert(end_iso)


METRIC_LABELS = {
    # Meta Ads
    "spend":            "Total Spend",
    "impressions":      "Impressions",
    "clicks":           "Clicks",
    "reach":            "Reach",
    "ctr":              "CTR (%)",
    "cpc":              "CPC ($)",
    "cpm":              "CPM ($)",
    "meta_leads":       "Meta Leads",
    "meta_conversion":  "Meta Conversion Rate (%)",
    "cpl":              "Cost Per Lead ($)",
    "cost_per_result":  "Cost Per Result ($)",
    "frequency":        "Ad Frequency",
    # GHL
    "ghl_leads":        "GHL Leads",
    "ghl_conversion":   "GHL Conversion Rate (%)",
    "ghl_revenue":      "GHL Revenue",
    "ghl_won_opps":     "Won Opps",
    "ghl_lost_opps":    "Lost Opps",
    "ghl_open_opps":    "Open Opps",
    "ghl_abandoned_opps": "Abandoned Opps",
    "ghl_total_opps":   "Total Opps",
    # Call Center (HotProspector) — per-client, date-windowed
    "hp_leads":            "Call Center Leads",
    "hp_total_calls":      "Total Calls",
    "hp_inbound":          "Inbound Calls",
    "hp_outbound":         "Outbound Calls",
    "hp_transfers":        "Call Transfers",
    "hp_leads_with_calls": "Leads Called",
    "hp_answered_calls":   "Answered Calls",
    "hp_talk_time":        "Talk Time (min)",
    "hp_connect_rate":     "Connect Rate (%)",
    "hp_answer_rate":      "Answer Rate (%)",
    # Call Center (HotProspector) — per-agent, account-wide
    "hp_agent_outbound":    "Agent Outbound Calls",
    "hp_agent_inbound":     "Agent Inbound Calls",
    "hp_agent_dialed":      "Agent Total Dials",
    "hp_agent_answered":    "Agent Answered Calls",
    "hp_agent_convos":      "Conversations",
    "hp_agent_appts":       "Appointments Set",
    "hp_agent_talk_min":    "Agent Talk Time (min)",
    "hp_agent_sms":         "SMS Sent",
    "hp_agent_answer_rate": "Agent Answer Rate (%)",
    # Legacy aliases (kept for backward compat with existing alerts)
    "lead_count":       "Lead Count",
    "conversion_rate":  "Conversion Rate (%)",
    # Creative tests (alert scope "creative_tests")
    "creative_verdict":     "Creative verdict",
    "creative_cpl":         "Creative CPL",
    "creative_ctr":         "Creative CTR",
    "creative_hook_rate":   "Creative hook rate",
    "creative_post_failed": "Creative post failed",
}

OPERATOR_LABELS = {
    "gt":       ">",
    "lt":       "<",
    "eq":       "=",
    "neq":      "≠",
    "pct_drop": "↓ %",
    "pct_rise": "↑ %",
}


def account_today(tz_name, now=None):
    """The ad account's current date: Meta resolves a date_preset in the account's timezone, so last_7d
    fetched at 01:00 UTC for a Los Angeles account still ends on the UTC day before. Server date when the
    timezone is unknown."""
    from datetime import timezone as _tz
    now = now or _datetime.now(_tz.utc)
    if tz_name:
        try:
            from zoneinfo import ZoneInfo
            return now.astimezone(ZoneInfo(tz_name)).date()
        except Exception:
            pass
    return now.date() if now.tzinfo else _date.today()


def stamped_window(preset_key: str, tz_name=None, now=None) -> dict:
    """{start, end, as_of}: the dates a preset fetched now covers in the account's timezone (QA2 D2), stored
    on each cached bucket so a reader can tell when the cache no longer covers the dates it would state."""
    day = account_today(tz_name, now)
    start, end = ghl_date_bounds(preset_key, day)
    return {"start": start, "end": end or day.isoformat(), "as_of": day.isoformat()}


# The client_groups fields bucket_window reads, for a projection.
BUCKET_WINDOW_FIELDS = ("ad_account_timezone", "last_meta_refresh", "last_meta_static_refresh", "last_meta_success",
                        "meta_refresh_status", "meta_daily_spend_updated_at")


def meta_written_at(group: dict):
    """When the client's ongoing Meta buckets were last actually written (a datetime or ISO string), or None.

    last_meta_refresh is rewritten when a refresh job fails too, so on its own it dates a bucket from a failed
    attempt: Beaulea Clinic lost Meta access on 7 Oct, failed every day after, and its 30 Sep - 6 Oct bucket
    read as current. last_meta_success is written only with the data; groups refreshed before it existed fall
    back to the daily-spend stamp (written only by a run that reached Meta) once their latest refresh failed."""
    if group.get("last_meta_success"):
        return group["last_meta_success"]
    if group.get("meta_refresh_status") in ("error", "failed"):
        return group.get("meta_daily_spend_updated_at")
    return group.get("last_meta_refresh")


def bucket_window(group: dict, preset_key: str) -> dict | None:
    """{start, end, stamped} for the dates a client's cached `preset_key` bucket really covers, or None when
    that can't be told (never refreshed).

    QA3 W1: buckets written before the refresh stamped them (QA2 D2) were taken as current, so a Los Angeles
    account refreshed at 01:13 UTC (17:13 the day before, its time) served 21-27 Nov as "last 7 days" when
    yesterday was 28 Nov, and an inactive client last refreshed on 21 Nov served 14-20 Nov. An unstamped
    bucket's dates are worked out from when it was written: the ongoing presets on every refresh
    (last_meta_refresh), the static ones on the monthly one (last_meta_static_refresh), each in the account's
    timezone, which is how Meta resolves a date_preset."""
    from datetime import timezone as _tz
    fb = group.get("facebook_cache") or {}
    bucket = (fb.get("presets") or {}).get(preset_key) or {}
    stamp = bucket.get("window") if isinstance(bucket, dict) else None
    if isinstance(stamp, dict) and stamp.get("end"):
        return {"start": stamp.get("start"), "end": stamp.get("end"), "stamped": True}
    at = group.get("last_meta_static_refresh") if preset_key in META_STATIC_PRESETS else None
    at = at or meta_written_at(group)
    if isinstance(at, str):
        try:
            at = _datetime.fromisoformat(at)
        except ValueError:
            at = None
    if not isinstance(at, _datetime):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=_tz.utc)
    w = stamped_window(preset_key, group.get("ad_account_timezone"), at)
    return {"start": w["start"], "end": w["end"], "stamped": False}


def bucket_is_current(group: dict, preset_key: str, want: tuple) -> bool:
    """True when the cached bucket covers exactly `want` (start, end). An all-time bucket (no start) is
    always taken as current, and so is one whose dates can't be told (no stamp and no refresh time: every
    refreshed client has one, so that is a bucket written some other way, e.g. by an import)."""
    if not want or not want[0]:
        return True
    w = bucket_window(group, preset_key)
    return w is None or (w["start"], w["end"]) == tuple(want)


def stamp_local_day(stamp) -> str | None:
    """The server-local calendar day (YYYY-MM-DD) of a cache stamp. Stamps are written in UTC (naive
    datetime.utcnow().isoformat(), or aware), while the preset windows are local days (date.today()); comparing
    the stamp's first ten characters with date.today() called a cache written at 23:30 UTC on 29 Nov "not today"
    on a server two hours ahead, already 30 Nov (QA3 W16)."""
    from datetime import datetime as _dt, timezone as _tz
    if not stamp:
        return None
    if isinstance(stamp, _dt):
        at = stamp
    else:
        try:
            at = _dt.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except ValueError:
            return str(stamp)[:10] or None
    if at.tzinfo is None:
        at = at.replace(tzinfo=_tz.utc)
    from zoneinfo import ZoneInfo
    return at.astimezone(ZoneInfo(AGENCY_TZ)).date().isoformat()
