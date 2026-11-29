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


async def get_account_summary(db, user_id, preset="last_7d", group_ids=None, sort_by="spend", min_spend=None):
    """
    High-level dashboard summary across all or selected client groups.
    Reads pre-aggregated metrics from facebook_cache and gohighlevel_cache, or Meta's monthly
    insights for a calendar month ("2026-10").
    """
    from core.constants import check_preset, month_window, preset_window

    month = month_window(preset)
    if month:
        canonical = None
        window = {"preset": preset, "start": month[0], "end": month[1], "includes_today": False}
    else:
        canonical, err = check_preset(preset, default="last_7d")
        if err:
            return {"error": err}
        window = preset_window(canonical)
    sort_by = (sort_by or "spend").strip().lower()
    if sort_by not in SORTS:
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
        projection.update({f"facebook_cache.presets.{canonical}.metrics": 1,
                           f"facebook_cache.{canonical}.metrics": 1})
    groups = await db["client_groups"].find(query, projection).to_list(None)

    errors = []
    month_rows = {}
    if month:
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
    for g in groups:
        fb = g.get("facebook_cache", {})
        if month:
            insights = month_rows.get(g.get("id")) or {}
        else:
            # Split shape first, legacy bucket second.
            preset_data = ((fb.get("presets") or {}).get(canonical) or fb.get(canonical) or {})
            insights = (preset_data.get("metrics") or {}).get("insights") or {}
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
            "ghl_contacts": None if month else ghl.get("total_contacts", 0),
            "ghl_top_tags": dict(
                sorted((tags_by_group.get(g.get("id")) or {}).items(), key=lambda x: x[1], reverse=True)[:5]),
        }
        enrich(row)
        row["leads"] = row["results"]
        row["cpl"] = round(row["spend"] / row["results"], 2) if row["results"] else None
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

    ranked, rank_note = _rank(per_group, sort_by, min_spend)
    shown = ranked[:MAX_RESULT_ITEMS]
    return {
        "overall": overall,
        "totals_by_currency": by_currency,
        "groups": shown,
        "preset": canonical or preset,
        "window": window,
        "lead_definition": LEAD_DEFINITION,
        "sorted_by": sort_by,
        "ranking": rank_note,
        "total_groups": len(per_group),
        "shown_groups": len(shown),
        **({"errors": errors} if errors else {}),
    }


def register_summary_tools():
    registry.register(
        name="get_account_summary",
        description=(
            "Get a high-level dashboard summary across all or selected client groups. "
            "Returns spend, leads and CPL per client and per currency (never summed across currencies), the "
            "window's exact dates, and GHL contact counts. leads = Meta's results; cpl is computed by the tool. "
            "Use this for overview questions like 'how am I doing overall' or 'total spend this month'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "preset": {
                    "type": "string",
                    "description": (f"Date range preset. Valid values: {_PRESET_LIST}. Default: last_7d (the 7 "
                                    "complete days ending yesterday). A calendar month as YYYY-MM (e.g. 2026-10) "
                                    "reads Meta's monthly figures. Anything else is an error."),
                },
                "sort_by": {
                    "type": "string", "enum": list(SORTS),
                    "description": ("Rank clients by spend (default), leads, ctr, cpm (highest first) or cpl "
                                    "(lowest first, only clients with spend >= min_spend). Use cpl for "
                                    "'top performers' / 'best clients'."),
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
