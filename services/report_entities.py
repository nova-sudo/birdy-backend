"""
services/report_entities.py
---------------------------
Meta campaigns, ad sets and ads as rows, for Slack reports (a `birdy_data` binding with
`level`) and for alerts checked per campaign / ad set / ad (services/alert_service.py).

The rows come from the same place the data tools read them (ai/tools/meta_tools.py:
get_campaign_insights / get_adset_insights / get_ad_insights): each client's
`facebook_cache`, one date preset at a time, through `read_preset` (split shape or legacy
bucket). Rates are worked out from the row's own sums — CPL is spend / Meta's results, the
figure Ads Manager and every other Birdy tool shows (ai/tools/derived_metrics.enrich).
"""

from __future__ import annotations

from services.facebook_cache_shape import read_preset

# level → the facebook_cache list it reads
LEVELS = {"campaign": "campaigns", "adset": "adsets", "ad": "ads"}
LEVEL_LABELS = {"campaign": "Campaign", "adset": "Ad set", "ad": "Ad"}
# What a model writes for a level → the level
LEVEL_ALIASES = {
    "campaign": "campaign", "campaigns": "campaign",
    "adset": "adset", "adsets": "adset", "ad_set": "adset", "ad_sets": "adset", "ad set": "adset", "ad sets": "adset",
    "ad": "ad", "ads": "ad",
}

# Report metrics (services/report_template.CATALOG ids) a campaign, ad set or ad row has.
LEVEL_METRICS = ("spend", "leads", "cpl", "impressions", "reach", "clicks", "ctr", "cpc", "cpm", "frequency")

# Alert metrics (core.constants.METRIC_LABELS ids) an alert can check per campaign / ad set / ad.
ALERT_METRICS = {
    "spend": "spend", "impressions": "impressions", "clicks": "clicks", "reach": "reach",
    "ctr": "ctr", "cpc": "cpc", "cpm": "cpm", "cpl": "cpl", "cost_per_result": "cpl",
    "meta_leads": "leads", "frequency": "frequency",
    "meta_conversion": "conversion", "conversion_rate": "conversion",
}
# Alert tracking modes that check each entity on its own.
TRACKING_LEVELS = {"per_campaign": "campaign", "per_adset": "adset", "per_ad": "ad"}

# Names a model reaches for when it wants a campaign column. None of them is a metric.
NAME_WORDS = frozenset({"campaign_name", "campaign", "campaigns", "adset_name", "adset", "ad_set", "ad_name", "ad",
                        "ads", "entity", "campaign_id", "creative", "creative_name"})

NAME_HINT = ('Campaign names are not a metric. Add "level": "campaign" (or "adset" / "ad") to the birdy_data of a '
             'data_table, table, chart or carousel and its rows are campaigns: the campaign and client names fill the '
             'first columns by themselves, e.g. {"type": "data_table", "caption": "Campaigns by CPL", "birdy_data": '
             '{"level": "campaign", "metrics": ["spend", "leads", "cpl"], "sort": "cpl", "order": "worst", "limit": 10}}. '
             'In a report sent when an alert fires, {{alert_matches}} (or a table with "birdy_data": {"source": '
             '"alert_matches"}) names the campaigns that tripped it.')


def level_of(value) -> str | None:
    return LEVEL_ALIASES.get(str(value or "").strip().lower()) if value else None


def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def raw(row: dict) -> dict:
    """The sums a row carries, as numbers. Leads are Meta's results (total_leads only when there are none)."""
    results = row.get("results")
    leads = results if results not in (None, "") else row.get("total_leads")
    return {"spend": _num(row.get("spend")), "impressions": _num(row.get("impressions")),
            "clicks": _num(row.get("clicks")), "reach": _num(row.get("reach")), "leads": _num(leads)}


def figure(metric: str, sums: dict) -> float | None:
    """A metric from sums (one row's, or several added together); None when it can't be worked out."""
    s = sums
    if metric in ("spend", "impressions", "clicks", "reach", "leads"):
        return s[metric]
    ratios = {"cpl": ("spend", "leads", 1), "ctr": ("clicks", "impressions", 100), "cpc": ("spend", "clicks", 1),
              "cpm": ("spend", "impressions", 1000), "frequency": ("impressions", "reach", 1),
              "conversion": ("leads", "clicks", 100)}
    if metric in ratios:
        num, den, scale = ratios[metric]
        return s[num] / s[den] * scale if s[den] else None
    return None


def add(rows: list[dict]) -> dict:
    out = {"spend": 0.0, "impressions": 0.0, "clicks": 0.0, "reach": 0.0, "leads": 0.0}
    for r in rows:
        for k in out:
            out[k] += r["raw"][k]
    return out


def group_rows(group: dict, level: str, preset: str) -> list[dict]:
    """One client's rows at this level for one preset: {id, name, level, client_id, client_name, campaign_id, raw}.
    Rows with no spend and no impressions in the window are left out."""
    items = read_preset(group.get("facebook_cache") or {}, preset).get(LEVELS[level]) or []
    out = []
    for item in items:
        sums = raw(item)
        if not sums["spend"] and not sums["impressions"]:
            continue
        out.append({"id": str(item.get("id") or ""), "name": item.get("name") or LEVEL_LABELS[level],
                    "level": level, "client_id": group.get("id"), "client_name": group.get("name") or "Client",
                    "campaign_id": item.get("campaign_id"), "raw": sums})
    return out


def projection(levels, presets) -> dict:
    """The facebook_cache fields the rows of these levels and presets need (the ads' creatives stay behind)."""
    proj = {}
    for level in levels:
        kind = LEVELS[level]
        for f in ("id", "name", "campaign_id"):
            proj[f"facebook_cache.entities.{kind}.{f}"] = 1
        for p in presets:
            proj[f"facebook_cache.presets.{p}.{kind}"] = 1
            proj[f"facebook_cache.{p}.{kind}"] = 1
    return proj


async def load(db, user_id: str, levels, presets, group_ids=None) -> dict[tuple[str, str], list[dict]]:
    """{(level, preset): rows across the user's active clients (or these ones)}. Pure reads."""
    levels, presets = set(levels), set(presets)
    if not levels or not presets:
        return {}
    query = {"user_id": user_id, "client_status": {"$ne": "Inactive"}}
    if group_ids is not None:
        query["id"] = {"$in": list(group_ids)}
    groups = await db["client_groups"].find(
        query, {"_id": 0, "id": 1, "name": 1, **projection(levels, presets)}).to_list(length=1000)
    return {(lv, p): [r for g in groups for r in group_rows(g, lv, p)] for lv in levels for p in presets}


def sample_rows(level: str, client_names: list[str]) -> list[dict]:
    """Made-up rows for an account with no data yet, so a preview still shows the table's shape."""
    names = client_names or ["Your first client"]
    base = [("Lead gen · Always on", 96.0, 14), ("Retargeting · 30 days", 41.0, 4), ("Offer test · Spring", 63.0, 5)]
    rows = []
    for i, (name, spend, leads) in enumerate(base):
        label = name if level == "campaign" else f"{LEVEL_LABELS[level]} {i + 1} · {name.split(' · ')[0]}"
        rows.append({"id": f"sample{i}", "name": label, "level": level, "client_id": None,
                     "client_name": names[i % len(names)], "campaign_id": None,
                     "raw": {"spend": spend, "impressions": spend * 90, "clicks": spend * 1.2, "reach": spend * 60,
                             "leads": float(leads)}})
    return rows
