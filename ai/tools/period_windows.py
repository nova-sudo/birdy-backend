"""
ai/tools/period_windows.py
--------------------------
Real period-over-period figures (QA 2026-11-29, O3 / M5): one window next to the same-length window just
before it, per client and per ad.

Answers used to present "+37%" changes no tool had returned: the tools a model picked for "biggest mover"
or "which ads to kill" served one window only, and compare_periods could only pair two presets, whose
common pairs overlap (last_14d contains last_7d). This module gives every caller the two windows:

  previous_window(start, end)     the same number of days ending the day before `start`
  client_totals(...)              per-client totals for any window
  ad_rows(...)                    per-ad rows for any window
  change(now, before)             {leads_pct, cpl_pct, spend_pct, spend_stopped, ...}

Reads go through meta_tools.window_rows (the cached preset when its dates are exactly the window, else
Meta live). One exact shortcut avoids a live read for the commonest question, "last 7 days vs the 7
before": the 14-day bucket minus the 7-day bucket is the previous 7 days. Both buckets are written by the
same refresh, so the difference is exact; a client whose difference comes out negative (the buckets came
from different refreshes) is read live instead.
"""

from __future__ import annotations

from datetime import date, timedelta

from ai.tools.derived_metrics import _safe_float

SUM_KEYS = ("spend", "impressions", "clicks", "results")
DIFF_SOURCE = "cache:last_14d-last_7d"


def previous_window(start: str, end: str) -> tuple[str, str]:
    """The window of the same length ending the day before `start`."""
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    days = (e - s).days + 1
    pe = s - timedelta(days=1)
    return (pe - timedelta(days=days - 1)).isoformat(), pe.isoformat()


def month_to_date_pair(today: date | None = None) -> tuple[tuple[str, str], tuple[str, str]]:
    """((start, end), (prev_start, prev_end)): this month to date ending yesterday, and the same days of the
    month before (QA3 G13). On 29 Nov: 1-28 Nov against 1-28 Oct. The previous window is cut at the end of its
    month (1-31 Mar against 1-28 Feb). On the 1st, yesterday is the last day of the previous month, so the pair
    is that whole month against the same days of the month before it."""
    import calendar
    from core.constants import agency_today
    today = today or agency_today()
    end = today - timedelta(days=1)
    start = end.replace(day=1)
    prev_last = start - timedelta(days=1)
    prev_start = prev_last.replace(day=1)
    prev_end = prev_start.replace(day=min(end.day, calendar.monthrange(prev_start.year, prev_start.month)[1]))
    return (start.isoformat(), end.isoformat()), (prev_start.isoformat(), prev_end.isoformat())


def _bounds(preset):
    from core.constants import ghl_date_bounds
    return ghl_date_bounds(preset)


def _prev7() -> tuple[str, str]:
    """The 7 days before last_7d: last_14d's first day to the day before last_7d's first day."""
    s14, _ = _bounds("last_14d")
    s7, _ = _bounds("last_7d")
    return s14, (date.fromisoformat(s7) - timedelta(days=1)).isoformat()


def _num(v) -> float:
    return _safe_float(v) or 0.0


def totals(row: dict | None) -> dict | None:
    """{spend, impressions, clicks, results, leads, cpl, ctr, cpm} from summed figures, or None."""
    if row is None:
        return None
    t = {k: round(_num(row.get(k)), 2) for k in SUM_KEYS}
    t["leads"] = t["results"]
    t["cpl"] = round(t["spend"] / t["results"], 2) if t["results"] else None
    t["ctr"] = round(100 * t["clicks"] / t["impressions"], 2) if t["impressions"] else None
    t["cpm"] = round(1000 * t["spend"] / t["impressions"], 2) if t["impressions"] else None
    return t


def _diff(a: dict, b: dict) -> dict | None:
    """a - b per summed key, or None when any comes out negative (the buckets are not from one refresh)."""
    out = {}
    for k in SUM_KEYS:
        d = _num(a.get(k)) - _num(b.get(k))
        if d < -0.01:
            return None
        out[k] = max(0.0, d)
    return out


def _pct(now, before):
    if now is None or before is None or not before:
        return None
    return round(100 * (now - before) / before, 1)


def change(now: dict | None, before: dict | None) -> dict | None:
    """Percent changes from `before` to `now` (both totals()). pct is None when the earlier figure is 0 or
    missing; spend_stopped when spend went to zero; new when there was no spend before."""
    if now is None or before is None:
        return None
    stopped = bool(before["spend"] > 0 and now["spend"] <= 0)
    out = {
        "leads_pct": _pct(now["leads"], before["leads"]),
        "cpl_pct": _pct(now["cpl"], before["cpl"]),
        # Spend that went to zero is "stopped", never "-100%" (QA4 D13, the A2 format rule).
        "spend_pct": None if stopped else _pct(now["spend"], before["spend"]),
        "spend_stopped": stopped,
        "leads_delta": round(now["leads"] - before["leads"], 2),
    }
    if before["spend"] <= 0 and now["spend"] > 0:
        out["new"] = True
    out.update({"leads_text": pct_text(now["leads"], before["leads"]),
                "cpl_text": pct_text(now["cpl"], before["cpl"]),
                "spend_text": pct_text(now["spend"], before["spend"], stopped_word=True)})
    return out


def pct_text(now, before, stopped_word: bool = False) -> str:
    """A change as the answer writes it: '+12%', '-4%', 'stopped' (spend that went to zero, with stopped_word),
    'new' (nothing before), 'n/a'."""
    if now is None or before is None:
        return "n/a"
    if stopped_word and before > 0 and now <= 0:
        return "stopped"
    if not before:
        return "new" if now else "n/a"
    return f"{100 * (now - before) / before:+.0f}%"


async def _group_docs(db, user_id, group_ids, presets):
    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": list(group_ids)}
    from core.constants import BUCKET_WINDOW_FIELDS
    projection = {"_id": 0, "id": 1, "name": 1, "facebook_cache.currency": 1, "ad_account_currency": 1,
                  **{f: 1 for f in BUCKET_WINDOW_FIELDS}}
    for p in presets:
        projection[f"facebook_cache.presets.{p}.metrics"] = 1
        projection[f"facebook_cache.presets.{p}.window"] = 1
        projection[f"facebook_cache.{p}.metrics"] = 1
    return await db["client_groups"].find(query, projection).to_list(None)


def _cached_insights(doc: dict, preset: str) -> dict:
    fb = doc.get("facebook_cache") or {}
    bucket = (fb.get("presets") or {}).get(preset) or fb.get(preset) or {}
    return (bucket.get("metrics") or {}).get("insights") or {}


def _error_ids(errors, docs):
    """Group ids named in window_rows' "<name>: <error>" strings."""
    by_name = {d.get("name"): d.get("id") for d in docs}
    return {by_name[e.split(":", 1)[0]] for e in errors if e.split(":", 1)[0] in by_name}


async def _live_client_totals(db, user_id, start, end, ids, docs):
    from ai.tools.meta_tools import window_rows
    if not ids:
        return {}, {"start": start, "end": end, "source": "meta_live"}, []
    rows, served, errors = await window_rows(db, user_id, "campaigns", start, end, ids)
    if rows is None:
        return {}, served, errors
    out = {gid: {k: 0.0 for k in SUM_KEYS} for gid in ids}
    for r in rows.get("campaigns") or []:
        t = out.get(r.get("client_group_id"))
        if t is not None:
            for k in SUM_KEYS:
                t[k] += _num(r.get(k))
    for gid in _error_ids(errors, docs):
        out[gid] = None  # unknown, never zero
    return out, served, errors


DAILY_SOURCE = "daily_rows"


def daily_window_totals(group: dict, start: str, end: str, allow_partial: bool = False) -> dict | None:
    """Summed figures for [start, end] from the client's own daily Meta rows (meta_daily_spend), or None when
    those rows can't give the window exactly: written before the window's last day was over in the account's
    timezone (a partial day), rows without impressions and clicks, or rows in another currency than the cache.
    Days with no row had no spend (the rows list only days with spend)."""
    from datetime import datetime, timezone
    from core.constants import account_today
    rows = group.get("meta_daily_spend")
    at = group.get("meta_daily_spend_updated_at")
    if not isinstance(rows, list) or not at:
        return None
    try:
        at = at if isinstance(at, datetime) else datetime.fromisoformat(str(at))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    written_on = account_today(group.get("ad_account_timezone"), at).isoformat()
    if written_on < end or (written_on == end and not allow_partial):
        # The last day was still filling in when the rows were written (allow_partial takes those rows, written
        # during the window's last day in the account's timezone; never rows written before that day).
        return None
    cur = (group.get("facebook_cache") or {}).get("currency") or group.get("ad_account_currency")
    out = {k: 0.0 for k in SUM_KEYS}
    for r in rows:
        d = str(r.get("date") or "")
        if not (start <= d <= end):
            continue
        if "impressions" not in r or "clicks" not in r:
            return None
        if cur and r.get("currency") and r["currency"] != cur:
            return None
        out["spend"] += _num(r.get("spend"))
        out["impressions"] += _num(r.get("impressions"))
        out["clicks"] += _num(r.get("clicks"))
        out["results"] += _num(r.get("results"))
    return out


async def exact_totals(db, user_id, start: str, end: str, ids, docs=None) -> tuple[dict, list, dict]:
    """({group_id: summed figures or None}, errors, {group_id: source}) for exactly [start, end], for clients
    whose cached preset covers other dates (QA3 W1): from the client's daily rows when they cover the window,
    else read live from Meta. Never the stale bucket."""
    from core.constants import BUCKET_WINDOW_FIELDS
    ids = list(ids or [])
    if not ids:
        return {}, [], {}
    groups = await db["client_groups"].find(
        {"user_id": user_id, "id": {"$in": ids}},
        {"_id": 0, "id": 1, "name": 1, "meta_daily_spend": 1, "meta_daily_spend_updated_at": 1,
         "facebook_cache.currency": 1, "ad_account_currency": 1, **{f: 1 for f in BUCKET_WINDOW_FIELDS}},
    ).to_list(None)
    out, sources, live_ids = {}, {}, []
    for g in groups:
        t = daily_window_totals(g, start, end)
        if t is None:
            live_ids.append(g["id"])
        else:
            out[g["id"]], sources[g["id"]] = t, DAILY_SOURCE
    errors: list = []
    if live_ids:
        live, _, errors = await _live_client_totals(db, user_id, start, end, live_ids, docs or groups)
        out.update(live)
        sources.update({gid: "meta_live" for gid in live})
    return out, errors, sources


def _stale_ids(docs, preset, want) -> set:
    from core.constants import bucket_is_current
    return {d["id"] for d in docs if not bucket_is_current(d, preset, want)}


async def client_totals(db, user_id, start: str, end: str, group_ids=None):
    """
    ({group_id: totals() or None}, {group_id: {name, currency}}, window {start, end, source}, errors).
    None means the window could not be read for that client (never shown as zero).
    """
    from ai.tools.meta_tools import _pick_preset
    preset = _pick_preset(start, end) if start else None
    prev7 = _prev7()
    presets = [preset] if preset and preset != "maximum" else (["last_7d", "last_14d"] if (start, end) == prev7 else [])
    docs = await _group_docs(db, user_id, group_ids, presets)
    meta = {d["id"]: {"name": d.get("name"),
                      "currency": (d.get("facebook_cache") or {}).get("currency") or d.get("ad_account_currency")}
            for d in docs}
    ids = list(meta)
    errors: list = []
    raw: dict = {}
    if preset and preset != "maximum":
        stale = _stale_ids(docs, preset, (start, end))
        raw = {d["id"]: _cached_insights(d, preset) for d in docs if d["id"] not in stale}
        window = {"start": start, "end": end, "source": f"cache:{preset}"}
        if stale:  # cached for other dates: exactly this window from the daily rows or live (D2, W1)
            exact, errors, sources = await exact_totals(db, user_id, start, end, sorted(stale), docs)
            raw.update(exact)
            window.update(_rebuilt_counts(sources))
    elif (start, end) == prev7:
        s7, e7 = _bounds("last_7d")
        s14, e14 = _bounds("last_14d")
        # Both buckets must cover their own dates, or the difference is some other 7 days (W1).
        rebuild = _stale_ids(docs, "last_14d", (s14, e14)) | _stale_ids(docs, "last_7d", (s7, e7))
        for d in docs:
            if d["id"] in rebuild:
                continue
            diff = _diff(_cached_insights(d, "last_14d"), _cached_insights(d, "last_7d"))
            if diff is None:
                rebuild.add(d["id"])
            else:
                raw[d["id"]] = diff
        window = {"start": start, "end": end, "source": DIFF_SOURCE}
        if rebuild:
            exact, errors, sources = await exact_totals(db, user_id, start, end, sorted(rebuild), docs)
            raw.update(exact)
            window.update(_rebuilt_counts(sources))
    else:
        # Any other window: each client's daily rows when they cover it, else live (W1/W2).
        raw, errors, sources = await exact_totals(db, user_id, start, end, ids, docs)
        window = {"start": start, "end": end,
                  "source": DAILY_SOURCE if sources and all(v == DAILY_SOURCE for v in sources.values()) else "meta_live",
                  **_rebuilt_counts(sources)}
    return {gid: totals(raw.get(gid)) if gid in raw else None for gid in ids}, meta, window, errors


def _rebuilt_counts(sources: dict) -> dict:
    """{live_for, daily_rows_for}: how many clients were read some other way than the cached bucket."""
    out = {}
    live = sum(1 for v in sources.values() if v == "meta_live")
    daily = sum(1 for v in sources.values() if v == DAILY_SOURCE)
    if live:
        out["live_for"] = live
    if daily:
        out["daily_rows_for"] = daily
    return out


def _ad_key(r):
    return (r.get("client_group_id"), r.get("id"))


async def ad_rows(db, user_id, start: str, end: str, group_ids=None, last_7d_rows=None):
    """({(group_id, ad_id): row}, window {start, end, source}, errors) for one window. A row has the ad's
    identity (name, client, adset_id, campaign_id, status) and its summed figures. `last_7d_rows` (the
    last_7d ads, already read) saves reading that bucket twice for the previous 7 days."""
    from ai.tools.meta_tools import _cached_levels, _pick_preset, window_rows
    if (start, end) == _prev7():
        a = (await _cached_levels(db, user_id, "last_14d", ("ads",), group_ids))["ads"]
        if last_7d_rows is None:
            last_7d_rows = (await _cached_levels(db, user_id, "last_7d", ("ads",), group_ids))["ads"]
        b = {_ad_key(r): r for r in last_7d_rows}
        from ai.tools.meta_tools import stale_cache_groups
        # Both buckets must cover their own dates, or the difference is some other 7 days (QA3 W1).
        bad_groups = (await stale_cache_groups(db, user_id, "last_14d", _bounds("last_14d"), group_ids)
                      | await stale_cache_groups(db, user_id, "last_7d", _bounds("last_7d"), group_ids))
        out = {}
        for r in a:
            if r.get("client_group_id") in bad_groups:
                continue
            diff = _diff(r, b.get(_ad_key(r)) or {})
            if diff is None:
                bad_groups.add(r.get("client_group_id"))
                continue
            out[_ad_key(r)] = {**r, **diff}
        if not bad_groups:
            return out, {"start": start, "end": end, "source": DIFF_SOURCE}, []
        # A client whose two buckets disagree is read live, whole.
        out = {k: v for k, v in out.items() if k[0] not in bad_groups}
        rows, _, errors = await window_rows(db, user_id, "ads", start, end, sorted(bad_groups))
        for r in (rows or {}).get("ads") or []:
            out[_ad_key(r)] = r
        return out, {"start": start, "end": end, "source": DIFF_SOURCE, "live_for": len(bad_groups)}, errors
    rows, served, errors = await window_rows(db, user_id, "ads", start, end, group_ids)
    if rows is None:
        return None, None, errors
    preset_ok = _pick_preset(start, end)
    window = served or {"start": start, "end": end, "source": f"cache:{preset_ok}" if preset_ok else "meta_live"}
    return {_ad_key(r): r for r in rows.get("ads") or []}, window, errors


# ── compare_periods with explicit windows ────────────────────────────────────

def _compare_row(t: dict | None) -> dict | None:
    """totals() in compare_periods' metric shape (reach is not additive across a difference: left out)."""
    if t is None:
        return None
    return {"spend": t["spend"], "impressions": t["impressions"], "clicks": t["clicks"], "reach": None,
            "results": t["results"], "total_leads": None, "cpm": t["cpm"], "ctr": t["ctr"],
            "cpc": round(t["spend"] / t["clicks"], 2) if t["clicks"] else None}


def check_windows(start_a, end_a, start_b, end_b, allow_today: bool = False):
    """((start_a, end_a), (start_b, end_b), None) or (None, None, error), ordered so window a is the earlier one.
    Each ends yesterday at the latest (QA3 W14) unless allow_today (a named window that is today so far). Windows
    that share days are returned as they are: the caller moves them apart (window_check.separate_windows, QA4 D3)."""
    try:
        a = (date.fromisoformat(start_a), date.fromisoformat(end_a))
        b = (date.fromisoformat(start_b), date.fromisoformat(end_b))
    except (TypeError, ValueError):
        return None, None, "start_a, end_a, start_b and end_b must all be YYYY-MM-DD."
    if a[0] > a[1] or b[0] > b[1]:
        return None, None, "Each window's start must be on or before its end."
    if not allow_today:
        from ai.tools.window_check import clamp
        a0, a1, _, err_a = clamp(a[0], a[1])
        b0, b1, _, err_b = clamp(b[0], b[1])
        if err_a or err_b:
            return None, None, err_a or err_b
        a, b = (a0, a1), (b0, b1)
    if (b[1], b[0]) < (a[1], a[0]):
        a, b = b, a
    return (a[0].isoformat(), a[1].isoformat()), (b[0].isoformat(), b[1].isoformat()), None


async def window_pair(db, user_id, a: tuple, b: tuple, group_ids=None):
    """([{group_id, group_name, currency, period_a, period_b}], window_a, window_b, errors) per client.
    A period is None when that window could not be read for the client."""
    rows_a, meta, served_a, err_a = await client_totals(db, user_id, a[0], a[1], group_ids)
    rows_b, _, served_b, err_b = await client_totals(db, user_id, b[0], b[1], group_ids)
    out = [{"group_id": gid, "group_name": m["name"], "currency": m["currency"],
            "period_a": _compare_row(rows_a.get(gid)), "period_b": _compare_row(rows_b.get(gid))}
           for gid, m in meta.items()]
    return out, served_a, served_b, [*err_a, *err_b]
