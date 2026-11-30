from datetime import date, timedelta

from ai.tools.registry import registry
from ai.tools.derived_metrics import enrich, _safe_float
from ai.config import MAX_RESULT_ITEMS

_PRESET_LIST = (
    "maximum, today, yesterday, this_week_mon_today, last_7d, last_14d, "
    "last_30d, this_month, last_month, this_quarter, last_quarter, this_year, last_year"
)

_COMPARE_METRICS = [
    "spend", "impressions", "clicks", "reach", "results",
    "total_leads", "cpm", "cpc", "ctr",
]


def _compute_changes(a: dict, b: dict) -> dict:
    """Compute delta and pct_change for each metric between two enriched dicts."""
    changes = {}
    all_keys = _COMPARE_METRICS + ["cpl", "conversion_rate", "frequency", "cost_per_result"]
    for key in all_keys:
        val_a = _safe_float(a.get(key))
        val_b = _safe_float(b.get(key))

        delta = None
        pct = None
        if val_a is not None and val_b is not None:
            delta = round(val_b - val_a, 4)
            if val_a != 0:
                pct = round((delta / val_a) * 100, 2)

        changes[key] = {"value_a": val_a, "value_b": val_b, "delta": delta, "pct_change": pct}
        if key == "spend" and val_a and val_a > 0 and val_b is not None and val_b <= 0:
            # Spend that went to zero is "stopped", never "-100%" (QA4 D13).
            changes[key].update(pct_change=None, stopped=True, text="stopped")
        elif val_a is not None and val_b is not None:
            from ai.tools.period_windows import pct_text
            changes[key]["text"] = pct_text(val_b, val_a)
    return changes


async def _preset_pair(db, user_id, preset_a, preset_b, group_ids):
    """Per-client rows for two cached presets: [{group_id, group_name, currency, period_a, period_b}]."""
    from core.constants import BUCKET_WINDOW_FIELDS, bucket_is_current, ghl_date_bounds
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": group_ids}

    groups = await db["client_groups"].find(
        query,
        {
            "id": 1, "name": 1,
            # Split shape and legacy bucket — preferred in that order below.
            f"facebook_cache.presets.{preset_a}.metrics": 1,
            f"facebook_cache.presets.{preset_b}.metrics": 1,
            f"facebook_cache.{preset_a}.metrics": 1,
            f"facebook_cache.{preset_b}.metrics": 1,
            "facebook_cache.currency": 1,
            f"facebook_cache.presets.{preset_a}.window": 1,
            f"facebook_cache.presets.{preset_b}.window": 1,
            **{f: 1 for f in BUCKET_WINDOW_FIELDS},
            "_id": 0,
        },
    ).to_list(None)

    # A bucket fetched for other dates is rebuilt for the preset's real dates, never compared as them (W1).
    from ai.tools import period_windows as pw
    rebuilt = {}
    for preset in {preset_a, preset_b}:
        want = ghl_date_bounds(preset)
        stale = [g["id"] for g in groups if not bucket_is_current(g, preset, want)]
        if stale:
            exact, _, _ = await pw.exact_totals(db, user_id, want[0], want[1], stale)
            rebuilt[preset] = exact

    out = []
    for g in groups:
        fb = g.get("facebook_cache", {})
        _split = fb.get("presets") or {}

        def _period(preset):
            if g.get("id") in rebuilt.get(preset, {}):
                return pw._compare_row(pw.totals(rebuilt[preset][g["id"]]))
            bucket = _split.get(preset) or fb.get(preset) or {}
            insights = (bucket.get("metrics") or {}).get("insights") or {}
            return {k: _safe_float(insights.get(k)) or 0 for k in _COMPARE_METRICS}

        out.append({
            "group_id": g.get("id"), "group_name": g.get("name"), "currency": fb.get("currency"),
            "period_a": _period(preset_a), "period_b": _period(preset_b),
        })
    return out


def overlap_warning(preset_a, preset_b):
    """A warning when two presets' dates overlap (last_14d contains last_7d), else None."""
    from core.constants import ghl_date_bounds
    a, b = ghl_date_bounds(preset_a), ghl_date_bounds(preset_b)
    if not a[0] or not b[0]:
        return None
    if a[0] <= b[1] and b[0] <= a[1]:
        return (f"{preset_a} ({a[0]}..{a[1]}) and {preset_b} ({b[0]}..{b[1]}) overlap, so these changes count the "
                "same days twice and are not period-over-period changes. For a real change pass explicit "
                "windows (start_a/end_a/start_b/end_b), e.g. the same number of days just before.")
    return None


# Presets whose cached bucket is a complete window: two of them that don't overlap are compared from the cache.
_COMPLETE_PRESETS = ("yesterday", "last_7d", "last_14d", "last_30d", "last_month", "last_quarter", "last_year")


def resolve_pair(preset_a=None, preset_b=None, period=None) -> tuple:
    """((start_a, end_a), (start_b, end_b), note, asked) or (None, None, error, None): the two windows a comparison
    by name covers, worked out on the server (QA4 D1/D2/D3), window a the earlier.

      period                  that window against the one before it (window_check.previous_for): mtd /
                              this_month_vs_last = 1st to yesterday against the same days of last month,
                              last_week = Mon-Sun against the week before, last_7d = against the 7 days before
      preset_b alone          the same as period=preset_b
      last_month + this_month the month to date against the same days of last month, never 1-29 Nov against
                              all of October
      two that share days     the later one against the window just before it, with a note (never a change
                              between overlapping windows)
    """
    from ai.tools import window_check as wc
    if not period and preset_b and not preset_a:
        period = preset_b
    if not period and preset_a and preset_b:
        ca, cb = wc.canonical_preset(preset_a), wc.canonical_preset(preset_b)
        if cb in ("mtd", "this_month") and ca in ("last_month", "mtd", "this_month"):
            period = preset_b
        elif cb in ("this_week",) and ca in ("last_week", "this_week"):
            period = preset_b
        elif cb == "last_week" and ca == "last_week":
            period = preset_b
    if period:
        p = wc.canonical_preset(period)
        if p is None:
            return None, None, f"period must be one of {', '.join(wc.WINDOW_PRESETS)} (or this_month_vs_last).", None
        b = wc.preset_dates(p)
        if p == "this_week":   # a comparison counts complete days: Monday to yesterday
            b = (b[0], (date.fromisoformat(b[1]) - timedelta(days=1)).isoformat())
            if b[0] > b[1]:
                return None, None, "This week has no complete day yet (today is Monday): compare last_week instead.", None
        a = wc.previous_for(p, *b)
        return a, b, None, {"period": str(period)}
    from core.constants import check_preset, ghl_date_bounds
    windows = []
    for name in (preset_a, preset_b):
        if wc.canonical_preset(name) is not None:
            windows.append(wc.preset_dates(name))
            continue
        canonical, err = check_preset(name)
        bounds = ghl_date_bounds(canonical) if canonical else (None, None)
        if err or not bounds[0]:
            return None, None, (err or f"{name!r} has no dates to compare (all time has no period before it)."), None
        if canonical.startswith("this_"):   # this year so far: complete days only
            bounds = (bounds[0], min(bounds[1], (wc.account_day() - timedelta(days=1)).isoformat()))
        windows.append(bounds)
    a, b = windows
    a, b, note = wc.separate_windows(a, b, preset_b)
    return a, b, note, {"preset_a": str(preset_a), "preset_b": str(preset_b)}


async def gather_pair(db, user_id, preset_a=None, preset_b=None, group_ids=None,
                      start_a=None, end_a=None, start_b=None, end_b=None, period=None):
    """(rows, header, error): per-client period_a/period_b rows from two presets, one named period against the one
    before it, or two explicit windows, and the result's header (which windows, any note). Two windows that share
    days are never compared: the later one is compared with the window just before it instead (QA4 D3)."""
    from ai.tools import period_windows as pw
    from ai.tools import window_check as wc
    from core.constants import check_preset
    note, asked = None, None
    if not any((start_a, end_a, start_b, end_b)):
        if not (preset_a or preset_b or period):
            return None, None, "Pass period, or preset_a and preset_b, or start_a, end_a, start_b and end_b."
        ca, cb = check_preset(preset_a)[0] if preset_a else None, check_preset(preset_b)[0] if preset_b else None
        if (not period and ca in _COMPLETE_PRESETS and cb in _COMPLETE_PRESETS
                and not wc.overlaps(wc.preset_dates(ca), wc.preset_dates(cb))):
            # Two complete cached windows that don't share days: straight from the cache.
            rows = await _preset_pair(db, user_id, ca, cb, group_ids)
            from core.constants import preset_window
            header = {"preset_a": ca, "preset_b": cb,
                      "window_a": {k: preset_window(ca)[k] for k in ("start", "end")},
                      "window_b": {k: preset_window(cb)[k] for k in ("start", "end")}}
            _label(header)
            return rows, header, None
        a, b, note, asked = resolve_pair(preset_a, preset_b, period)
        if a is None:
            return None, None, note
        start_a, end_a, start_b, end_b = a[0], a[1], b[0], b[1]
    # A named window that runs to today (today, this week so far) keeps today; explicit dates end yesterday.
    keep_today = note is None and asked is not None and end_b >= wc.account_day().isoformat()
    a, b, err = pw.check_windows(start_a, end_a, start_b, end_b, allow_today=keep_today)
    if err:
        return None, None, err
    a, b, sep_note = wc.separate_windows(a, b)
    note = note or sep_note
    rows, window_a, window_b, errors = await pw.window_pair(db, user_id, a, b, group_ids)
    header = {"window_a": window_a, "window_b": window_b, **(asked or {})}
    info = wc.check(b[0], b[1])
    if info and (info.get("warning") or info.get("clamped")):  # a wrong "last N days" (W1) or clamped (W14)
        header["window_check"] = info
    if note:
        header["note"] = note
        header["windows_moved"] = True
    if b[1] >= wc.account_day().isoformat():
        header["partial_day"] = wc.partial_day_note()
    if errors:
        header["errors"] = errors
    _label(header)
    return rows, header, None


def _label(header: dict) -> None:
    """label_a / label_b ('15-21 Nov') and the one line both windows are stated in, from the dates served, so a
    heading can never name other days than the figures under it (QA4 D2)."""
    from ai.tools import window_check as wc
    wa, wb = header.get("window_a") or {}, header.get("window_b") or {}
    if wa.get("start") and wb.get("start"):
        header["label_a"] = wc.short_span(wa["start"], wa.get("end") or wa["start"])
        header["label_b"] = wc.short_span(wb["start"], wb.get("end") or wb["start"])
        header["dates_line"] = f"{header['label_b']} against {header['label_a']}"


_TOTAL_KEYS = ("spend", "impressions", "clicks", "reach", "results", "total_leads")


def window_text_for(header: dict | None, preset_a=None, preset_b=None, start_a=None, end_a=None, start_b=None,
                    end_b=None) -> str | None:
    """The comparison's two windows as one line (later first) for the answer to copy (QA3 G8), from the windows
    served when the header has them, else the dates asked for."""
    from ai.tools.date_args import compare_window_text
    header = header or {}
    wa, wb = header.get("window_a") or {}, header.get("window_b") or {}
    if wa.get("start") and wb.get("start"):
        return compare_window_text(wb["start"], wb.get("end") or wb["start"], wa["start"], wa.get("end") or wa["start"])
    if start_a and start_b:
        return compare_window_text(start_b, end_b or start_b, start_a, end_a or start_a)
    pa, pb = header.get("preset_a") or preset_a, header.get("preset_b") or preset_b
    if pa and pb:
        from core.constants import ghl_date_bounds
        a, b = ghl_date_bounds(pa), ghl_date_bounds(pb)
        if a[0] and b[0]:
            return compare_window_text(b[0], b[1], a[0], a[1])
    return None


async def compare_periods(db, user_id, preset_a=None, preset_b=None, group_ids=None,
                          start_a=None, end_a=None, start_b=None, end_b=None, period=None):
    """
    Compare two periods side-by-side with absolute and percentage change: two date presets, or two explicit
    windows (start_a..end_a the baseline, start_b..end_b the comparison). Period a is the baseline.
    """
    rows, header, err = await gather_pair(db, user_id, preset_a, preset_b, group_ids, start_a, end_a, start_b, end_b,
                                          period=period)
    if err:
        return {"error": err}

    per_group = []
    totals_a = {k: 0 for k in _TOTAL_KEYS}
    totals_b = {**totals_a}

    for g in rows:
        row_a, row_b = g["period_a"], g["period_b"]
        if row_a is not None:
            enrich(row_a)
        if row_b is not None:
            enrich(row_b)
        per_group.append({
            **g,
            "changes": _compute_changes(row_a, row_b) if row_a is not None and row_b is not None else None,
        })
        if row_a is not None and row_b is not None:
            for k in totals_a:
                totals_a[k] += (row_a.get(k) or 0)
                totals_b[k] += (row_b.get(k) or 0)

    # Past the cap, keep the clients that spend most (either period), not the first the database returned.
    per_group.sort(key=lambda r: max((r["period_a"] or {}).get("spend") or 0, (r["period_b"] or {}).get("spend") or 0),
                   reverse=True)

    overall_a = enrich({**totals_a})
    overall_b = enrich({**totals_b})

    return {
        "overall": {
            "period_a": overall_a,
            "period_b": overall_b,
            "changes": _compute_changes(overall_a, overall_b),
        },
        "groups": per_group[:MAX_RESULT_ITEMS],
        "preset_a": header.get("preset_a"),
        "preset_b": header.get("preset_b"),
        **{k: v for k, v in header.items() if k not in ("preset_a", "preset_b")},
        "total_groups": len(per_group),
        "window_text": window_text_for(header, preset_a, preset_b, start_a, end_a, start_b, end_b),
    }


COMPARE_DESCRIPTION = (
    "Compare two periods per client with absolute and percentage change for each metric. Name the window with "
    "`period` and the server picks both windows: period='mtd' (or 'this_month_vs_last') for 'this month so far vs "
    "last month' (1st to yesterday against the same days of last month), 'last_week' for last week (Mon-Sun) vs "
    "the week before, 'this_week' for this week so far vs the same days last week, 'last_7d' for the last 7 days "
    "vs the 7 before. Never work the dates out yourself. Two presets (preset_a the baseline, preset_b the "
    "comparison) or two explicit windows (start_a..end_a, start_b..end_b) also work; windows that share days are "
    "never compared: the later one is compared with the window just before it, and `note` says so. Quote the "
    "dates from label_a / label_b / dates_line. Use when the user says 'vs', 'compared to', 'change from', etc."
)
PERIOD_PARAM = {
    "type": "string",
    "enum": ["mtd", "this_month_vs_last", "this_month", "last_month", "last_week", "this_week", "last_7d",
             "last_14d", "last_30d", "yesterday", "today", "this_quarter", "last_quarter"],
    "description": ("One window by name, compared with the window before it; the server works out both "
                    "(mtd = 1st of the month to yesterday against the same days of last month; last_week = "
                    "Mon-Sun against the week before). Use this instead of presets or dates."),
}
WINDOW_PARAMS = {
    "start_a": {"type": "string", "description": "Baseline (earlier) window's first day, YYYY-MM-DD. Use with end_a, start_b, end_b instead of presets."},
    "end_a": {"type": "string", "description": "Baseline window's last day, YYYY-MM-DD (inclusive)."},
    "start_b": {"type": "string", "description": "Comparison (later) window's first day, YYYY-MM-DD."},
    "end_b": {"type": "string", "description": "Comparison window's last day, YYYY-MM-DD (inclusive)."},
}


def register_compare_tools():
    registry.register(
        name="compare_periods",
        description=COMPARE_DESCRIPTION,
        parameters={
            "type": "object",
            "properties": {
                "preset_a": {
                    "type": "string",
                    "description": f"Baseline period preset. Valid: {_PRESET_LIST}.",
                },
                "preset_b": {
                    "type": "string",
                    "description": f"Comparison period preset. Valid: {_PRESET_LIST}.",
                },
                "period": PERIOD_PARAM,
                **WINDOW_PARAMS,
                "group_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filter to specific group IDs. Omit for all groups.",
                },
            },
            "required": [],
        },
        executor=compare_periods,
    )
