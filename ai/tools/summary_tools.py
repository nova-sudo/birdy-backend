from ai.tools.registry import registry
from ai.tools.derived_metrics import enrich, _safe_float
from ai.config import MAX_RESULT_ITEMS

# Valid presets for the schema description
_PRESET_LIST = (
    "maximum, today, yesterday, this_week_mon_today, last_7d, last_14d, "
    "last_30d, this_month, last_month, this_quarter, last_quarter, this_year, last_year"
)


LEAD_DEFINITION = ("leads = Meta's lead count for the window (results, the figure Ads Manager shows); "
                   "cpl = spend / leads, computed by the tool. Quote these, don't recompute them.")
SORTS = ("spend", "leads", "cpl", "ctr", "cpm")
# Ranking by CPL ignores clients that spent too little for their CPL to mean anything.
DEFAULT_MIN_SPEND_FOR_CPL = 20.0
_SUM_KEYS = ("spend", "impressions", "clicks", "reach", "results")


def _round2(v):
    return round(v, 2) if isinstance(v, float) else v


def _totals_by_currency(rows: list) -> dict:
    """{currency: totals} — money is never added across currencies (O10)."""
    out = {}
    for r in rows:
        cur = r.get("currency") or "unknown"
        t = out.setdefault(cur, {**{k: 0 for k in _SUM_KEYS}, "clients": 0})
        for k in _SUM_KEYS:
            t[k] += r.get(k) or 0
        t["clients"] += 1
    for cur, t in out.items():
        enrich(t)
        t["leads"] = t["results"]
        t["cpl"] = round(t["spend"] / t["results"], 2) if t["results"] else None
        out[cur] = {k: _round2(v) for k, v in t.items() if k not in ("cost_per_result",)}
    return out


def _rank(rows: list, sort_by: str, min_spend) -> tuple:
    """(rows in rank order, note). cpl ranks lowest first among clients with spend >= min_spend and leads;
    the others go last, unranked."""
    if sort_by == "cpl":
        floor = DEFAULT_MIN_SPEND_FOR_CPL if min_spend is None else float(min_spend)
        ranked = sorted((r for r in rows if r["spend"] >= floor and r.get("cpl") is not None),
                        key=lambda r: r["cpl"])
        rest = sorted((r for r in rows if r not in ranked), key=lambda r: r["spend"], reverse=True)
        for i, r in enumerate(ranked, 1):
            r["rank"] = i
        return ranked + rest, (f"Ranked by CPL, lowest first, among the {len(ranked)} clients with spend >= {floor:g} "
                               f"and at least one lead; {len(rest)} others follow unranked.")
    key = {"leads": "results"}.get(sort_by, sort_by)
    ordered = sorted(rows, key=lambda r: (r.get(key) is None, -(r.get(key) or 0)))
    if min_spend is not None:
        ordered = [r for r in ordered if r["spend"] >= float(min_spend)]
    for i, r in enumerate(ordered, 1):
        r["rank"] = i
    return ordered, f"Ranked by {sort_by}, highest first."


async def _month_rows(db, user_id, month: str, group_ids):
    """Per-client Meta rows for one calendar month ('2026-10'), from the monthly insights path."""
    from ai.tools.meta_live_tools import get_meta_insights_monthly
    year = int(month[:4])
    data = await get_meta_insights_monthly(db, user_id, year, group_ids=group_ids)
    if data.get("error"):
        return None, data["error"]
    rows, errors = {}, []
    for g in data.get("groups") or []:
        if g.get("error"):
            errors.append(f"{g.get('group_name')}: {g['error']}")
            continue
        m = next((m for m in g.get("months") or [] if m.get("month") == month), None) or {}
        rows[g["group_id"]] = {k: m.get(k) for k in ("spend", "impressions", "clicks", "reach", "results", "cpm", "cpc", "ctr")}
    return rows, errors


# vs_previous buckets (O3): a rule the answer can quote, so "Act · n / Watch · n / Fine · n" are real counts.
ACT_PCT, WATCH_PCT, MIN_LEADS_TO_ACT = 30, 15, 5
MAX_CHANGE_ROWS = 12
BUCKET_RULE = (f"act: spend stopped, or leads down {ACT_PCT}%+ or CPL up {ACT_PCT}%+ with at least "
               f"{MIN_LEADS_TO_ACT} leads in one of the two windows; watch: leads down or CPL up {WATCH_PCT}%+ "
               "(or an act-sized move on fewer leads); fine: the rest that spent; idle: no spend in either window.")


def _rebuilt_insights(t: dict | None) -> dict:
    """A rebuilt window's sums in the cached insights' shape (reach can't be summed from days: left out)."""
    if not t:
        return {}
    imp, clicks, spend = t.get("impressions") or 0, t.get("clicks") or 0, t.get("spend") or 0
    return {"spend": round(spend, 2), "impressions": imp, "clicks": clicks, "results": t.get("results") or 0,
            "cpm": round(1000 * spend / imp, 2) if imp else None, "cpc": round(spend / clicks, 2) if clicks else None,
            "ctr": round(100 * clicks / imp, 2) if imp else None}


def _bucket(row: dict) -> str:
    ch, before = row.get("change"), row.get("before")
    if ch is None:
        return "unknown"
    if not row["spend"] and not (before or {}).get("spend"):
        return "idle"
    if ch.get("spend_stopped"):
        return "act"
    leads_down = -(ch.get("leads_pct") or 0)
    cpl_up = ch.get("cpl_pct") or 0
    if not row["leads"] and (before or {}).get("leads"):
        leads_down = 100
    move = max(leads_down, cpl_up)
    enough = max(row["leads"] or 0, (before or {}).get("leads") or 0) >= MIN_LEADS_TO_ACT
    if move >= ACT_PCT and enough:
        return "act"
    if move >= WATCH_PCT:
        return "watch"
    return "fine"


def _move(r: dict) -> float:
    ch = r.get("change") or {}
    return max(-(ch.get("leads_pct") or 0), ch.get("cpl_pct") or 0)


def _bucket_summary(rows: list) -> dict:
    """{bucket: {count, clients}}: every act and watch client, worst first; fine lists its two best (the
    biggest improvement); idle and unknown are counts."""
    out = {}
    for name in ("act", "watch", "fine", "idle", "unknown"):
        members = sorted((r for r in rows if r.get("bucket") == name), key=_move, reverse=name != "fine")
        if not members:
            continue
        entry = {"count": len(members)}
        if name in ("act", "watch"):
            entry["clients"] = [r["group_name"] for r in members]
        elif name == "fine":
            entry["best"] = [r["group_name"] for r in members[:2]]
        out[name] = entry
    return out


LAST_WEEK_NAMES = ("last_week", "last_week_mon_sun")
# Named windows read for exactly their dates (period_windows.client_totals) rather than a cached bucket.
SERVER_WINDOWS = ("last_week", "this_week", "mtd", "this_month", "this_quarter")


def last_week_window(today=None) -> tuple[str, str]:
    """(Monday, Sunday) of the calendar week before this one, in the agency's timezone (QA4 D2)."""
    from ai.tools.window_check import preset_dates
    return preset_dates("last_week", today)


def _previous_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


async def _previous_rows(db, user_id, window: dict, month: str | None, group_ids):
    """({group_id: totals or None}, previous window, errors) for the window before `window`: the month before a
    month, the same days of last month for the month to date, the week before a week (window_check.previous_for),
    else the same number of days just before."""
    from ai.tools import period_windows as pw
    if month:
        prev = _previous_month(month)
        rows, errors = await _month_rows(db, user_id, prev, group_ids)
        if rows is None:
            return {}, None, [errors] if isinstance(errors, str) else errors
        from core.constants import month_window
        s, e = month_window(prev)
        return ({gid: pw.totals(r) for gid, r in rows.items()},
                {"start": s, "end": e, "source": "meta_monthly"}, errors)
    from ai.tools.window_check import previous_for
    start, end = previous_for(window.get("preset"), window["start"], window["end"])
    by_gid, _, served, errors = await pw.client_totals(db, user_id, start, end, group_ids)
    return by_gid, served, errors


def _window_for(preset) -> tuple:
    """(start, end) get_account_summary reads for a preset: the server's windows (this week, last week, the month
    to date) from window_check, the cache presets from preset_window; (None, end) is all time."""
    from ai.tools import window_check as wc
    from core.constants import PRESET_ALIAS, preset_window
    named = wc.canonical_preset(preset)
    if named in SERVER_WINDOWS:
        return wc.preset_dates(named)
    w = preset_window(PRESET_ALIAS.get(preset, preset))
    return w["start"], w["end"]


def agency_window_totals(groups: list, preset: str) -> dict:
    """The agency's Meta spend and leads for a preset, by get_account_summary's rules, from client docs already
    read (QA5 B5: /dashboard said 2,743 and 783 leads for the last 7 days, chat 2,779.24 and 726). Every client
    counts, a paused one still spending included, and each client's figures cover exactly the window: its cached
    bucket when that covers the window, else its daily Meta rows. Chat reads the rest live, which a page load can't:
    rows written while the window's last day was still running in the account's timezone are used and listed in
    `partial_last_day`; a client with no figures for the dates (an expired Meta connection) is left out and listed
    in `unread`. leads are Meta's results (leads_source "meta"), never GoHighLevel's collected leads.
    Needs id, name, client_status, facebook_cache (currency and the preset's bucket with its window),
    ad_account_currency, meta_daily_spend(_updated_at) and the bucket window fields."""
    from ai.tools.period_windows import daily_window_totals
    from core.constants import PRESET_ALIAS, bucket_is_current
    from services.call_centre import is_active
    key = PRESET_ALIAS.get(preset, preset)
    start, end = _window_for(preset)
    spend = leads = 0.0
    currencies, paused, unread, partial, clients = set(), [], [], [], 0
    for g in groups:
        fb = g.get("facebook_cache") or {}
        if start and not bucket_is_current(g, key, (start, end)):
            t = daily_window_totals(g, start, end)
            if t is None and (t := daily_window_totals(g, start, end, allow_partial=True)) is not None:
                # Rows written while the window's last day was still running in the account's timezone (a Los
                # Angeles account refreshed at 01:05 UTC, 17:05 its time): chat reads these live.
                partial.append({"name": g.get("name"), "as_of": str(g.get("meta_daily_spend_updated_at") or ""),
                                "timezone": g.get("ad_account_timezone")})
            if t is None:
                if is_active(g) or (((fb.get("presets") or {}).get(key) or fb.get(key) or {}).get("metrics") or {}
                                    ).get("insights"):
                    unread.append({"name": g.get("name"),
                                   "reason": ("Meta connection expired" if g.get("meta_token_error")
                                              else "no figures for these dates")})
                continue
            s_, r_ = t.get("spend") or 0, t.get("results") or 0
        else:
            bucket = (fb.get("presets") or {}).get(key) or fb.get(key) or {}
            ins = (bucket.get("metrics") or {}).get("insights") or {}
            s_, r_ = _safe_float(ins.get("spend")) or 0, _safe_float(ins.get("results")) or 0
        if not (s_ or r_):
            continue
        clients += 1
        spend += s_
        leads += r_
        cur = fb.get("currency") or g.get("ad_account_currency")
        if cur:
            currencies.add(cur)
        if not is_active(g):
            paused.append({"name": g.get("name"), "spend": round(s_, 2), "leads": int(r_)})
    mixed = len(currencies) > 1
    return {"spend_total": None if mixed else round(spend, 2), "leads_total": int(leads), "leads_source": "meta",
            "currency": None if mixed else (next(iter(currencies)) if currencies else None),
            "clients_with_spend": clients, "paused_with_spend": paused, "unread": unread,
            "partial_last_day": partial, "totals_window": {"start": start, "end": end}}


async def get_account_summary(db, user_id, preset="last_7d", group_ids=None, sort_by=None, min_spend=None,
                              vs_previous=False, compare_with=None):
    """
    High-level dashboard summary across all or selected client groups.
    Reads pre-aggregated metrics from facebook_cache and gohighlevel_cache, or Meta's monthly
    insights for a calendar month ("2026-10").
    """
    from core.constants import check_preset, month_window, preset_window

    from ai.tools import window_check as wc
    month = month_window(preset)
    named = wc.canonical_preset(preset)
    # Windows the server works out (QA4 D1/D2): last week is Mon-Sun, never last_7d (QA3 W2); this month is the 1st
    # to yesterday, never a bucket that runs into today; this week is Monday to today so far.
    week = wc.preset_dates(named) if named in SERVER_WINDOWS else None
    if week:
        canonical = None
        window = {"preset": named, "start": week[0], "end": week[1],
                  "includes_today": week[1] >= wc.account_day().isoformat()}
    elif month:
        canonical = None
        window = {"preset": preset, "start": month[0], "end": month[1], "includes_today": False}
    else:
        canonical, err = check_preset(preset, default="last_7d")
        if err:
            return {"error": err}
        window = preset_window(canonical)
    sort_by = (sort_by or ("change" if vs_previous else "spend")).strip().lower()
    if vs_previous and not window.get("start"):
        return {"error": "vs_previous needs a window with a start: all time (maximum) has no previous period."}
    if sort_by not in SORTS and not (vs_previous and sort_by == "change"):
        return {"error": f"Unknown sort_by {sort_by!r}. Valid: {', '.join(SORTS)}."}
    if min_spend is not None:
        try:
            min_spend = float(min_spend)
        except (TypeError, ValueError):
            return {"error": "min_spend must be a number"}

    query = {"user_id": user_id}
    if group_ids:
        query["id"] = {"$in": group_ids}

    projection = {"id": 1, "name": 1, "facebook_cache.currency": 1, "ad_account_currency": 1,
                  "gohighlevel_cache.metrics": 1, "_id": 0}
    if canonical:
        # Metrics only — this reads the account-level insights, never the
        # entity lists, so it needs the preset's metrics from whichever
        # shape the document is in but no entity identity to rehydrate.
        from core.constants import BUCKET_WINDOW_FIELDS
        projection.update({f"facebook_cache.presets.{canonical}.metrics": 1,
                           f"facebook_cache.presets.{canonical}.window": 1,
                           f"facebook_cache.{canonical}.metrics": 1,
                           **{f: 1 for f in BUCKET_WINDOW_FIELDS}})
    groups = await db["client_groups"].find(query, projection).to_list(None)

    # A bucket fetched for other dates is never stated as this window (QA3 W1: 21-27 Nov served as "last 7
    # days" when yesterday was 28 Nov): those clients are rebuilt for exactly the window, from their daily
    # rows or live.
    rebuilt, rebuilt_sources, rebuild_errors = {}, {}, []
    if canonical and window.get("start"):
        from core.constants import bucket_is_current
        from ai.tools import period_windows as pw
        stale_ids = [g.get("id") for g in groups
                     if not bucket_is_current(g, canonical, (window["start"], window["end"]))]
        if stale_ids:
            rebuilt, rebuild_errors, rebuilt_sources = await pw.exact_totals(
                db, user_id, window["start"], window["end"], stale_ids)

    errors = list(rebuild_errors)
    month_rows = {}
    if week:
        from ai.tools import period_windows as pw
        by_gid, _, served, errors = await pw.client_totals(db, user_id, week[0], week[1], group_ids)
        month_rows = {gid: t or {} for gid, t in by_gid.items()}
        window["source"] = (served or {}).get("source")
        tags_by_group = {}
    elif month:
        month_rows, errors = await _month_rows(db, user_id, preset, group_ids)
        if month_rows is None:
            return {"error": errors}
        tags_by_group = {}
    else:
        # Top tags for the same window as the rest of the row, not all time.
        from services.ghl_tag_cache import windowed_tags
        tags_by_group = await windowed_tags(db, user_id, canonical, {
            g.get("id"): (g.get("gohighlevel_cache", {}).get("metrics", {}).get("tag_breakdown") or {}) for g in groups})

    per_group = []
    stale_windows = {}
    for g in groups:
        fb = g.get("facebook_cache", {})
        if month or week:
            insights = month_rows.get(g.get("id")) or {}
        else:
            # Split shape first, legacy bucket second.
            preset_data = ((fb.get("presets") or {}).get(canonical) or fb.get(canonical) or {})
            insights = (preset_data.get("metrics") or {}).get("insights") or {}
            if g.get("id") in rebuilt_sources or g.get("id") in rebuilt:
                t = rebuilt.get(g.get("id"))
                insights = _rebuilt_insights(t)
                stale_windows[g.get("id")] = rebuilt_sources.get(g.get("id")) if t is not None else "unread"
        ghl = g.get("gohighlevel_cache", {}).get("metrics", {})

        row = {
            "group_id": g.get("id"),
            "group_name": g.get("name"),
            "currency": fb.get("currency") or g.get("ad_account_currency"),
            "spend": _safe_float(insights.get("spend")) or 0,
            "impressions": _safe_float(insights.get("impressions")) or 0,
            "clicks": _safe_float(insights.get("clicks")) or 0,
            "reach": _safe_float(insights.get("reach")) or 0,
            # One lead definition (O9): Meta's results. total_leads (the leads Birdy collected) is left out:
            # two lead counts in one answer read as two different numbers.
            "results": _safe_float(insights.get("results")) or 0,
            "cpm": _safe_float(insights.get("cpm")),
            "cpc": _safe_float(insights.get("cpc")),
            "ctr": _safe_float(insights.get("ctr")),
            "ghl_contacts": None if (month or week) else ghl.get("total_contacts", 0),
            "ghl_top_tags": dict(
                sorted((tags_by_group.get(g.get("id")) or {}).items(), key=lambda x: x[1], reverse=True)[:5]),
        }
        enrich(row)
        row["leads"] = row["results"]
        row["cpl"] = round(row["spend"] / row["results"], 2) if row["results"] else None
        if g.get("id") in stale_windows:
            row["source"] = stale_windows[g.get("id")]
            if stale_windows[g.get("id")] == "unread":
                row["note"] = "This window could not be read for this client (Meta refused the live read)."
        per_group.append(row)

    by_currency = _totals_by_currency(per_group)
    currencies = [c for c in by_currency if c != "unknown"]
    totals = {k: sum(r[k] for r in per_group) for k in _SUM_KEYS}
    totals["ghl_contacts"] = sum(r["ghl_contacts"] or 0 for r in per_group)
    overall = enrich({**totals})
    overall["leads"] = overall["results"]
    overall["cpl"] = round(overall["spend"] / overall["results"], 2) if overall["results"] else None
    if len(currencies) > 1:
        # Money in two currencies does not add up (O10): no agency-wide spend or CPL, only per currency.
        for k in ("spend", "cpl", "cpm", "cpc", "cost_per_result"):
            overall[k] = None
        overall["note"] = (f"Clients spend in {', '.join(currencies)}: spend and CPL are totalled per currency in "
                           "totals_by_currency, never added across currencies.")
    else:
        overall["currency"] = currencies[0] if currencies else None

    previous = None
    if vs_previous:
        from ai.tools import period_windows as pw
        # A calendar month is compared with the month before it; any other window with the same number of
        # days just before it.
        whole_month = preset if month else (window["start"][:7] if canonical == "last_month" else None)
        before_rows, previous, prev_errors = await _previous_rows(db, user_id, window, whole_month, group_ids)
        errors = [*errors, *(prev_errors or [])]
        for r in per_group:
            now = pw.totals(r)
            before = before_rows.get(r["group_id"])
            r["before"] = {k: before[k] for k in ("spend", "leads", "cpl")} if before else None
            r["change"] = pw.change(now, before)
            r["bucket"] = _bucket(r)
        buckets = _bucket_summary(per_group)

    if vs_previous and sort_by == "change":
        ranked = sorted(per_group, key=lambda r: (r.get("change") is None,
                                                  -abs((r.get("change") or {}).get("leads_delta") or 0),
                                                  -(r["spend"] or 0)))
        for i, r in enumerate(ranked, 1):
            r["rank"] = i
        rank_note = "Ranked by the size of the change in leads, biggest first."
    else:
        ranked, rank_note = _rank(per_group, sort_by, min_spend)
    # A row with its change is twice the size: fewer rows, while `buckets` still covers every client.
    shown = ranked[:MAX_CHANGE_ROWS if vs_previous else MAX_RESULT_ITEMS]
    if compare_with:
        # A client named to compare with the agency always has its own row (QA4 D12), wherever it ranks.
        named = [compare_with] if isinstance(compare_with, str) else list(compare_with)
        shown = [*shown, *(r for r in ranked if r["group_id"] in named and r not in shown)]
    extra = {}
    if vs_previous:
        extra = {
            "previous_window": previous,
            "buckets": buckets,
            "bucket_line": " / ".join(f"{k.title()} · {buckets.get(k, {}).get('count', 0)}" for k in ("act", "watch", "fine")),
            "bucket_rule": BUCKET_RULE,
            "note": ("change compares each client's window with previous_window (the same number of days just "
                     "before; the previous month for a month). Quote only these change fields as percents; "
                     "pct is null when the earlier figure was 0. Bucket counts cover every client."),
        }
        if window.get("includes_today"):
            extra["note"] += " The current window includes today, which is still filling in."
    else:
        extra = {"note": ("These are one window's levels, not changes: never write them as a % change. For "
                          "changes against the previous period call get_account_summary with vs_previous=true.")}
    window["window_text"] = wc.window_text(window.get("start"), window.get("end"))
    if previous and previous.get("start"):
        extra["dates_line"] = wc.pair_text(previous["start"], previous["end"], window["start"], window["end"])
    if window.get("includes_today"):
        extra["partial_day"] = wc.partial_day_note()
    if errors:
        # The clients whose Meta can't be read, named from one source (QA5 A12).
        from ai.tools.buyer_tools import meta_access_line
        if access := await meta_access_line(db, user_id, group_ids):
            extra["meta_access_line"] = access
    return {
        "overall": overall,
        "totals_by_currency": by_currency,
        "window_text": window["window_text"],
        "groups": shown,
        "preset": canonical or preset,
        "window": window,
        "lead_definition": LEAD_DEFINITION,
        "sorted_by": sort_by,
        "ranking": rank_note,
        "total_groups": len(per_group),
        "shown_groups": len(shown),
        **extra,
        **({"rebuilt": {"clients": len(stale_windows),
                        "note": ("These clients' cached figures covered other dates, so they were read for exactly "
                                 "this window: source daily_rows (their daily Meta rows) or meta_live. Every row "
                                 "covers `window`.")}} if stale_windows else {}),
        **({"errors": errors} if errors else {}),
    }


def register_summary_tools():
    registry.register(
        name="get_account_summary",
        description=(
            "Get a high-level dashboard summary across all or selected client groups. "
            "Returns spend, leads and CPL per client and per currency (never summed across currencies), the "
            "window's exact dates, and GHL contact counts. leads = Meta's results; cpl is computed by the tool. "
            "Use this for overview questions like 'how am I doing overall' or 'total spend this month'. "
            "Without vs_previous these are one window's levels, not changes. With vs_previous=true each client "
            "also gets `change` (leads_pct, cpl_pct, spend_pct, spend_stopped) against the same-length window "
            "just before (the previous month for a month), an act/watch/fine `bucket`, and bucket counts over "
            "every client: use it for 'biggest mover', 'what changed', 'week on week' and health checks."
        ),
        parameters={
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "description": (f"Date range preset. Valid values: {_PRESET_LIST}. Default: last_7d (the 7 "
                                    "complete days ending yesterday). last_week = the Monday to Sunday before this week (a different "
                                    "window from last_7d: use it for 'last week'). mtd / this_month = the 1st of this month to yesterday, compared with the same days of last month under vs_previous: use it for 'this month so far'. A calendar month as YYYY-MM (e.g. 2026-10) "
                                    "reads Meta's monthly figures. Anything else is an error."),
                },
                "sort_by": {
                    "type": "string", "enum": [*SORTS, "change"],
                    "description": ("Rank clients by spend (default), leads, ctr, cpm (highest first) or cpl "
                                    "(lowest first, only clients with spend >= min_spend). Use cpl for "
                                    "'top performers' / 'best clients'. change (with vs_previous): the "
                                    "biggest move in leads first."),
                },
                "vs_previous": {
                    "type": "boolean",
                    "description": ("Add per-client % changes against the same-length window just before, and "
                                    "act/watch/fine buckets. Ranks by the size of the change in leads unless "
                                    "sort_by is given."),
                },
                "compare_with": {
                    "type": "array", "items": {"type": "string"},
                    "description": ("Client group ids that must have their own row next to the agency totals "
                                    "(for 'compare X with the agency'), wherever they rank."),
                },
                "min_spend": {
                    "type": "number",
                    "description": f"Leave out clients below this spend. Default {DEFAULT_MIN_SPEND_FOR_CPL:g} when sort_by=cpl.",
                },
                "group_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Filter to specific group IDs. Omit for all groups.",
                },
            },
            "required": [],
        },
        executor=get_account_summary,
    )
