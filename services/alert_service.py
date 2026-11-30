import os
import logging
from datetime import datetime, timedelta

from core.constants import METRIC_LABELS, OPERATOR_LABELS
from core.database import DB_NAME

logger = logging.getLogger(__name__)


def format_condition_display(condition: dict) -> str:
    op  = OPERATOR_LABELS.get(condition.get("operator", ""), condition.get("operator", ""))
    val = condition.get("value", 0)
    if condition.get("operator") in ("pct_drop", "pct_rise"):
        return f"{op} {val}%"
    return f"{op} {val}"


def _evaluate_formula_parts(formula_parts: list, row_data: dict) -> float:
    from services.metric_orchestrator import evaluate_formula
    return evaluate_formula(formula_parts, group={}, row=row_data)


def _get_insights(group: dict, preset: str) -> dict:
    fb = group.get("facebook_cache") or {}
    # Split shape first (facebook_cache.presets.<preset>), then the legacy
    # bucket for groups not yet refreshed since the split, then the flat
    # lifetime metrics as a last resort.
    preset_data = (fb.get("presets") or {}).get(preset) or fb.get(preset) or {}
    insights = (preset_data.get("metrics") or {}).get("insights") or {}
    if not insights:
        insights = (fb.get("metrics") or {}).get("insights") or {}
    return insights


def _raw_metric(insights: dict, metric: str) -> float:
    mapping = {
        "spend": "spend", "impressions": "impressions", "clicks": "clicks",
        "reach": "reach", "ctr": "ctr", "cpc": "cpc", "cpm": "cpm",
        "cost_per_result": "cost_per_result",
        "meta_leads": "results",
    }
    key = mapping.get(metric, metric)
    return float(insights.get(key, 0) or 0)


def _sum_insights_field(client_groups: list, wider_preset: str, current_preset: str, metric: str) -> float:
    rate_metrics = {"ctr", "cpc", "cpm", "cpl", "conversion_rate", "meta_conversion", "cost_per_result", "frequency"}

    if metric not in rate_metrics:
        wider_sum   = sum(_raw_metric(_get_insights(g, wider_preset), metric) for g in client_groups)
        current_sum = sum(_raw_metric(_get_insights(g, current_preset), metric) for g in client_groups)
        return max(0.0, wider_sum - current_sum)

    w_spend = w_impr = w_clicks = w_reach = w_results = 0.0
    c_spend = c_impr = c_clicks = c_reach = c_results = 0.0
    for g in client_groups:
        wi = _get_insights(g, wider_preset)
        ci = _get_insights(g, current_preset)
        w_spend   += float(wi.get("spend", 0) or 0)
        w_impr    += float(wi.get("impressions", 0) or 0)
        w_clicks  += float(wi.get("clicks", 0) or 0)
        w_reach   += float(wi.get("reach", 0) or 0)
        w_results += float(wi.get("results", 0) or 0)
        c_spend   += float(ci.get("spend", 0) or 0)
        c_impr    += float(ci.get("impressions", 0) or 0)
        c_clicks  += float(ci.get("clicks", 0) or 0)
        c_reach   += float(ci.get("reach", 0) or 0)
        c_results += float(ci.get("results", 0) or 0)

    p_spend   = max(0.0, w_spend - c_spend)
    p_impr    = max(0.0, w_impr - c_impr)
    p_clicks  = max(0.0, w_clicks - c_clicks)
    p_reach   = max(0.0, w_reach - c_reach)
    p_results = max(0.0, w_results - c_results)

    if metric == "ctr":             return (p_clicks / p_impr * 100) if p_impr else 0.0
    elif metric == "cpc":           return (p_spend / p_clicks) if p_clicks else 0.0
    elif metric == "cpm":           return (p_spend / p_impr * 1000) if p_impr else 0.0
    elif metric == "cost_per_result": return (p_spend / p_results) if p_results else 0.0
    elif metric == "frequency":     return (p_impr / p_reach) if p_reach else 0.0
    return 0.0


def _compute_metric_from_preset(client_groups: list, preset: str, metric: str) -> float:
    total_spend = total_impr = total_clicks = total_reach = total_results = 0.0
    for g in client_groups:
        ins = _get_insights(g, preset)
        total_spend   += float(ins.get("spend", 0) or 0)
        total_impr    += float(ins.get("impressions", 0) or 0)
        total_clicks  += float(ins.get("clicks", 0) or 0)
        total_reach   += float(ins.get("reach", 0) or 0)
        total_results += float(ins.get("results", 0) or ins.get("total_leads", 0) or 0)

    if metric == "spend":           return total_spend
    if metric == "impressions":     return total_impr
    if metric == "clicks":          return total_clicks
    if metric == "reach":           return total_reach
    if metric in ("meta_leads",):   return total_results
    if metric == "ctr":             return (total_clicks / total_impr * 100) if total_impr else 0.0
    if metric == "cpc":             return (total_spend / total_clicks) if total_clicks else 0.0
    if metric == "cpm":             return (total_spend / total_impr * 1000) if total_impr else 0.0
    if metric == "cost_per_result": return (total_spend / total_results) if total_results else 0.0
    if metric == "frequency":       return (total_impr / total_reach) if total_reach else 0.0
    return 0.0


# ─────────────────────────────────────────────────────────────────────────────
# Core evaluator — one scope = one set of groups (all groups OR one group).
# All queries are scoped to scoped_group_ids, guaranteeing per-client isolation.
# ─────────────────────────────────────────────────────────────────────────────

async def _evaluate_scope(
    *,
    client_groups,
    scoped_group_ids,
    metric,
    operator,
    threshold,
    period,
    period_days,
    meta_preset,
    pct_config,
    ghl_date_filter,
    user_id,
    db,
    mongo_client,
    alert,
    period_label,
):
    # ── Meta / ad metrics ────────────────────────────────────────────────────
    total_spend = total_impressions = total_clicks = total_reach = total_results = 0.0
    for g in client_groups:
        fb = g.get("facebook_cache") or {}
        # Split shape first, legacy bucket second, flat lifetime last.
        bucket = (fb.get("presets") or {}).get(meta_preset) or fb.get(meta_preset) or {}
        ins = (bucket.get("metrics") or {}).get("insights") or {}
        if not ins:
            ins = (fb.get("metrics") or {}).get("insights") or {}
        total_spend       += float(ins.get("spend", 0) or 0)
        total_impressions += float(ins.get("impressions", 0) or 0)
        total_clicks      += float(ins.get("clicks", 0) or 0)
        total_reach       += float(ins.get("reach", 0) or 0)
        total_results     += float(ins.get("results", 0) or ins.get("actions", 0) or 0)

    meta_leads = sum(
        float((_get_insights(g, meta_preset).get("results", 0) or
               _get_insights(g, meta_preset).get("total_leads", 0) or 0))
        for g in client_groups
    )

    # ── Call Center (HotProspector) — per-preset call stats summed across scope ─
    cc = {
        "total_calls": 0.0, "inbound_count": 0.0, "outbound_count": 0.0,
        "transfers": 0.0, "leads_with_calls": 0.0, "total_leads": 0.0,
        "answered_calls": 0.0, "total_talk_min": 0.0,
    }
    for g in client_groups:
        call_cache = g.get("hotprospector_call_cache") or {}
        stats = call_cache.get(meta_preset)
        if not isinstance(stats, dict):
            stats = call_cache.get("maximum") if isinstance(call_cache.get("maximum"), dict) else {}
        if not stats:
            stats = (g.get("hotprospector_cache") or {}).get("metrics") or {}
        for k in cc:
            cc[k] += float(stats.get(k, 0) or 0)

    # ── GHL — scoped to this scope's group IDs only ───────────────────────────
    now = datetime.utcnow()
    ghl_base_q = {"user_id": user_id}
    if scoped_group_ids:
        ghl_base_q["client_group_id"] = {"$in": scoped_group_ids}

    ghl_leads_q = {**ghl_base_q, "contact_data.dateAdded": ghl_date_filter}
    ghl_leads   = float(await db["ghl_contacts"].count_documents(ghl_leads_q))

    # Opportunity stats
    ghl_won = ghl_lost = ghl_open = ghl_abandoned = ghl_total_ops = 0.0
    opp_metrics = (
        "ghl_conversion", "ghl_won_opps", "ghl_lost_opps",
        "ghl_open_opps", "ghl_abandoned_opps", "ghl_total_opps",
    )
    if metric in opp_metrics:
        for doc in await db["ghl_contacts"].aggregate([
            {"$match": ghl_base_q},
            {"$unwind": {"path": "$contact_data.opportunities", "preserveNullAndEmptyArrays": False}},
            {"$group": {
                "_id": {"$ifNull": ["$contact_data.opportunities.status", "open"]},
                "count": {"$sum": 1},
            }},
        ]).to_list(None):
            ghl_total_ops += doc["count"]
            if doc["_id"] == "won":         ghl_won = doc["count"]
            elif doc["_id"] == "lost":      ghl_lost = doc["count"]
            elif doc["_id"] == "open":      ghl_open = doc["count"]
            elif doc["_id"] == "abandoned": ghl_abandoned = doc["count"]

    # Revenue
    ghl_revenue = 0.0
    if metric == "ghl_revenue":
        rev = await db["ghl_contacts"].aggregate([
            {"$match": ghl_base_q},
            {"$unwind": {"path": "$contact_data.opportunities", "preserveNullAndEmptyArrays": False}},
            {"$match": {"contact_data.opportunities.status": "won"}},
            {"$group": {"_id": None, "total": {"$sum": {"$ifNull": [{"$toDouble": "$contact_data.opportunities.monetaryValue"}, 0]}}}},
        ]).to_list(1)
        if rev:
            ghl_revenue = float(rev[0].get("total", 0))

    # ── Resolve current_value ─────────────────────────────────────────────────
    custom_metric = None
    current_value = 0.0

    if metric in ("ghl_leads", "lead_count"):
        current_value = ghl_leads
    elif metric == "meta_leads":
        current_value = meta_leads
    elif metric == "ghl_revenue":
        current_value = ghl_revenue
    elif metric == "ghl_conversion":
        current_value = (ghl_won / ghl_total_ops * 100) if ghl_total_ops else 0.0
    elif metric == "ghl_won_opps":       current_value = ghl_won
    elif metric == "ghl_lost_opps":      current_value = ghl_lost
    elif metric == "ghl_open_opps":      current_value = ghl_open
    elif metric == "ghl_abandoned_opps": current_value = ghl_abandoned
    elif metric == "ghl_total_opps":     current_value = ghl_total_ops
    elif metric in ("meta_conversion", "conversion_rate"):
        current_value = (meta_leads / total_clicks * 100) if total_clicks else 0.0
    elif metric == "spend":       current_value = total_spend
    elif metric == "impressions": current_value = total_impressions
    elif metric == "clicks":      current_value = total_clicks
    elif metric == "reach":       current_value = total_reach
    elif metric == "ctr":
        current_value = (total_clicks / total_impressions * 100) if total_impressions else 0.0
    elif metric == "cpc":
        current_value = (total_spend / total_clicks) if total_clicks else 0.0
    elif metric == "cpm":
        current_value = (total_spend / total_impressions * 1000) if total_impressions else 0.0
    elif metric == "cpl":
        # Rate metric: spend / leads for THIS scope only (not a sum of individual CPLs)
        current_value = (total_spend / meta_leads) if meta_leads else 0.0
    elif metric == "cost_per_result":
        current_value = (total_spend / total_results) if total_results else 0.0
    elif metric == "frequency":
        current_value = (total_impressions / total_reach) if total_reach else 0.0
    # ── Call Center (HotProspector) per-client metrics ────────────────────────
    elif metric == "hp_leads":            current_value = cc["total_leads"]
    elif metric == "hp_total_calls":      current_value = cc["total_calls"]
    elif metric == "hp_inbound":          current_value = cc["inbound_count"]
    elif metric == "hp_outbound":         current_value = cc["outbound_count"]
    elif metric == "hp_transfers":        current_value = cc["transfers"]
    elif metric == "hp_leads_with_calls": current_value = cc["leads_with_calls"]
    elif metric == "hp_answered_calls":   current_value = cc["answered_calls"]
    elif metric == "hp_talk_time":        current_value = cc["total_talk_min"]
    elif metric == "hp_connect_rate":
        # One connect rate everywhere (QA5 B3): answered calls (30s or more) / calls, as every call tool gives it.
        current_value = (cc["answered_calls"] / cc["total_calls"] * 100) if cc["total_calls"] else 0.0
    elif metric == "hp_answer_rate":
        current_value = (cc["answered_calls"] / cc["total_calls"] * 100) if cc["total_calls"] else 0.0
    # ── Call Center (HotProspector) per-agent, account-wide metrics ────────────
    elif metric.startswith("hp_agent_"):
        from services.hp_members import aggregate_account_member_metrics
        from core.constants import ghl_date_bounds
        cc_start, cc_end = ghl_date_bounds(meta_preset)
        # aggregate_account_member_metrics indexes mongo_client[DB_NAME] itself, so
        # it needs the raw AsyncIOMotorClient — NOT the already-resolved `db` handle.
        agent_totals = await aggregate_account_member_metrics(user_id, cc_start, cc_end, mongo_client)
        current_value = float(agent_totals.get(metric, 0) or 0)
    elif metric.startswith("tag:"):
        tag_name = metric[4:]
        current_value = float(await db["ghl_contacts"].count_documents(
            {**ghl_leads_q, "contact_data.tags": tag_name}
        ))
    elif metric.startswith("custom:"):
        custom_id = metric[7:]
        user_doc = await db["users"].find_one({"user_id": user_id}, {"custom_metrics": 1})
        custom_metrics_list = user_doc.get("custom_metrics", []) if user_doc else []
        custom_metric = next((m for m in custom_metrics_list if m.get("id") == custom_id), None)
        if custom_metric and custom_metric.get("formula_parts"):
            row_data = {
                "spend": total_spend, "meta_spend": total_spend,
                "impressions": total_impressions, "meta_impressions": total_impressions,
                "clicks": total_clicks, "meta_clicks": total_clicks,
                "reach": total_reach, "meta_reach": total_reach,
                "results": total_results, "meta_results": total_results,
                "meta_leads": meta_leads,
                "ghl_contacts": ghl_leads, "ghl_leads": ghl_leads,
                "ghl_revenue": ghl_revenue,
                "ghl_won_opps": ghl_won, "ghl_lost_opps": ghl_lost,
                "ghl_open_opps": ghl_open, "ghl_abandoned_opps": ghl_abandoned,
                "ghl_total_opps": ghl_total_ops,
                "leads": ghl_leads,
                "hp_leads": cc["total_leads"],
                "hp_total_calls": cc["total_calls"],
                "hp_inbound": cc["inbound_count"],
                "hp_outbound": cc["outbound_count"],
                "hp_transfers": cc["transfers"],
                "hp_leads_with_calls": cc["leads_with_calls"],
                "hp_answered_calls": cc["answered_calls"],
                "hp_talk_time": cc["total_talk_min"],
                "ctr": (total_clicks / total_impressions * 100) if total_impressions else 0,
                "cpc": (total_spend / total_clicks) if total_clicks else 0,
                "cpm": (total_spend / total_impressions * 1000) if total_impressions else 0,
                "meta_ctr": (total_clicks / total_impressions * 100) if total_impressions else 0,
                "meta_cpc": (total_spend / total_clicks) if total_clicks else 0,
                "meta_cpm": (total_spend / total_impressions * 1000) if total_impressions else 0,
            }
            current_value = _evaluate_formula_parts(custom_metric["formula_parts"], row_data)

    # ── Metric label ──────────────────────────────────────────────────────────
    if metric.startswith("tag:"):
        metric_label = f"Tag: {metric[4:]}"
    elif metric.startswith("custom:"):
        metric_label = custom_metric.get("name", metric[7:]) if custom_metric else metric[7:]
    else:
        metric_label = METRIC_LABELS.get(metric, metric)

    # ── Pct change operators ──────────────────────────────────────────────────
    if operator in ("pct_drop", "pct_rise"):
        pct_period_days = max(period_days, 1)

        async def _ghl_lead_counts_scoped():
            pct_q = {"user_id": user_id}
            if scoped_group_ids:
                pct_q["client_group_id"] = {"$in": scoped_group_ids}
            curr_start = (now - timedelta(days=pct_period_days)).isoformat()
            prev_start = (now - timedelta(days=pct_period_days * 2)).isoformat()
            result = await db["ghl_contacts"].aggregate([
                {"$match": {**pct_q, "contact_data.dateAdded": {"$gte": prev_start}}},
                {"$facet": {
                    "current":  [{"$match": {"contact_data.dateAdded": {"$gte": curr_start}}}, {"$count": "n"}],
                    "previous": [{"$match": {"contact_data.dateAdded": {"$gte": prev_start, "$lt": curr_start}}}, {"$count": "n"}],
                }},
            ]).to_list(1)
            doc = result[0] if result else {}
            c = float(doc.get("current", [{}])[0].get("n", 0) if doc.get("current") else 0)
            p = float(doc.get("previous", [{}])[0].get("n", 0) if doc.get("previous") else 0)
            return c, p

        def _prev_ad_metric(m):
            if pct_config.get("mode") == "subtract":
                return _sum_insights_field(client_groups, pct_config["wider"], meta_preset, m)
            elif pct_config.get("mode") == "direct":
                return _compute_metric_from_preset(client_groups, pct_config["previous"], m)
            return 0.0

        curr_val = prev_val = 0.0

        if metric in ("ghl_leads", "lead_count"):
            curr_val, prev_val = await _ghl_lead_counts_scoped()
        elif metric in ("ghl_conversion", "ghl_revenue", "ghl_won_opps", "ghl_lost_opps",
                        "ghl_open_opps", "ghl_abandoned_opps", "ghl_total_opps"):
            curr_val = current_value
            prev_val = float(alert.get("current_value", 0) or 0)
            if prev_val == 0.0 and alert.get("last_evaluated_at") is None:
                prev_val = curr_val
        elif metric.startswith("hp_"):
            # Call-center metrics have no windowed-subtraction source; compare
            # against the previously stored value (same approach as GHL opps).
            curr_val = current_value
            prev_val = float(alert.get("current_value", 0) or 0)
            if prev_val == 0.0 and alert.get("last_evaluated_at") is None:
                prev_val = curr_val
        elif metric == "meta_leads":
            curr_val = current_value
            prev_val = _prev_ad_metric("meta_leads")
        elif metric == "cpl":
            curr_val = current_value  # spend/leads for this scope
            prev_spend      = _prev_ad_metric("spend")
            prev_meta_leads = _prev_ad_metric("meta_leads")
            prev_val = (prev_spend / prev_meta_leads) if prev_meta_leads else 0.0
        elif metric in ("meta_conversion", "conversion_rate"):
            curr_val = current_value
            prev_clicks     = _prev_ad_metric("clicks")
            prev_meta_leads = _prev_ad_metric("meta_leads")
            prev_val = (prev_meta_leads / prev_clicks * 100) if prev_clicks else 0.0
        elif metric.startswith("tag:"):
            tag_name = metric[4:]
            tag_base = {"user_id": user_id, "contact_data.tags": tag_name}
            if scoped_group_ids:
                tag_base["client_group_id"] = {"$in": scoped_group_ids}
            curr_start = (now - timedelta(days=pct_period_days)).isoformat()
            prev_start = (now - timedelta(days=pct_period_days * 2)).isoformat()
            doc = (await db["ghl_contacts"].aggregate([
                {"$match": {**tag_base, "contact_data.dateAdded": {"$gte": prev_start}}},
                {"$facet": {
                    "current":  [{"$match": {"contact_data.dateAdded": {"$gte": curr_start}}}, {"$count": "n"}],
                    "previous": [{"$match": {"contact_data.dateAdded": {"$gte": prev_start, "$lt": curr_start}}}, {"$count": "n"}],
                }},
            ]).to_list(1) or [{}])[0]
            curr_val = float(doc.get("current", [{}])[0].get("n", 0) if doc.get("current") else 0)
            prev_val = float(doc.get("previous", [{}])[0].get("n", 0) if doc.get("previous") else 0)
        else:
            curr_val = current_value
            prev_val = _prev_ad_metric(metric)

        pct_change = ((curr_val - prev_val) / prev_val * 100) if prev_val > 0 else 0.0
        if metric not in ("ghl_conversion", "ghl_revenue", "ghl_won_opps", "ghl_lost_opps",
                          "ghl_open_opps", "ghl_abandoned_opps", "ghl_total_opps") \
                and not metric.startswith("hp_"):
            current_value = pct_change

        if operator == "pct_drop":
            triggered    = pct_change <= -threshold
            progress_pct = min(100.0, (abs(min(pct_change, 0)) / threshold * 100)) if threshold > 0 else 0.0
            message      = f"{metric_label} changed {pct_change:+.1f}% vs prior {period_label} (threshold: ↓{threshold}%)"
        else:
            triggered    = pct_change >= threshold
            progress_pct = min(100.0, max(0.0, pct_change / threshold * 100)) if threshold > 0 else 0.0
            message      = f"{metric_label} changed {pct_change:+.1f}% vs prior {period_label} (threshold: ↑{threshold}%)"

        return {
            "triggered":     triggered,
            "current_value": current_value,
            "progress_pct":  round(progress_pct, 1),
            "threshold":     threshold,
            "message":       message,
        }

    # ── Simple operators ──────────────────────────────────────────────────────
    triggered    = False
    progress_pct = 0.0

    if operator == "gt":
        triggered    = current_value > threshold
        progress_pct = min(100.0, (current_value / threshold * 100)) if threshold > 0 else (100.0 if current_value > 0 else 0.0)
        message      = f"{metric_label} is {current_value:.2f} ({period_label}), threshold > {threshold}"
    elif operator == "lt":
        progress_pct = min(100.0, max(0.0, (1 - (current_value - threshold) / threshold) * 100)) if threshold > 0 else (100.0 if current_value <= threshold else 0.0)
        triggered    = current_value < threshold
        message      = f"{metric_label} is {current_value:.2f} ({period_label}), threshold < {threshold}"
    elif operator == "eq":
        triggered    = abs(current_value - threshold) < 0.01
        diff         = abs(current_value - threshold)
        progress_pct = max(0.0, 100.0 - (diff / max(threshold, 1) * 100))
        message      = f"{metric_label} is {current_value:.2f} ({period_label}), target = {threshold}"
    elif operator == "neq":
        triggered    = abs(current_value - threshold) >= 0.01
        diff         = abs(current_value - threshold)
        progress_pct = min(100.0, (diff / max(threshold, 1) * 100)) if not triggered else 100.0
        message      = f"{metric_label} is {current_value:.2f} ({period_label}), watching for ≠ {threshold}"

    return {
        "triggered":     triggered,
        "current_value": current_value,
        "progress_pct":  round(progress_pct, 1),
        "threshold":     threshold,
        "message":       message,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Per campaign / ad set / ad (tracking_mode per_campaign | per_adset | per_ad)
# ─────────────────────────────────────────────────────────────────────────────

ENTITY_OPERATORS = ("gt", "lt", "eq", "neq")
TRACKING_MODES = ("total", "per_client", "per_campaign", "per_adset", "per_ad")
TRACKING_HELP = (
    "tracking_mode: total (default; every chosen client added up, one check), per_client (each client on its own), "
    "per_campaign / per_adset / per_ad (each Meta campaign, ad set or ad on its own figures; the alert fires when any "
    "one crosses, and names which: use it for 'any campaign' alerts such as CPL over 4 for any campaign). "
    "per_campaign / per_adset / per_ad take Meta metrics (spend, impressions, clicks, reach, ctr, cpc, cpm, cpl, "
    "cost_per_result, meta_leads, frequency, meta_conversion) and the operators gt, lt, eq, neq."
)


def tracking_error(tracking_mode: str | None, metric: str | None, operator: str | None) -> str | None:
    """Why this tracking_mode can't be used (unknown, or a metric / operator it can't check), or None."""
    if tracking_mode is None:
        return None
    if tracking_mode not in TRACKING_MODES:
        return f"Invalid tracking_mode '{tracking_mode}'. Valid: {', '.join(TRACKING_MODES)}."
    return entity_check_error(tracking_mode, metric, operator)
MAX_ENTITY_RESULTS = 100   # stored on the alert's last_eval_result: the tripped ones first, then the closest


def entity_check_error(tracking_mode: str | None, metric: str | None, operator: str | None) -> str | None:
    """Why an alert can't be checked per campaign / ad set / ad, or None when it can (or isn't one)."""
    from services import report_entities as ents
    level = ents.TRACKING_LEVELS.get(tracking_mode or "")
    if not level:
        return None
    if metric not in ents.ALERT_METRICS:
        return (f"tracking_mode={tracking_mode} checks each {ents.LEVEL_LABELS[level].lower()} on its own Meta "
                f"figures, so the metric must be one of {', '.join(ents.ALERT_METRICS)}.")
    if operator not in ENTITY_OPERATORS:
        return (f"tracking_mode={tracking_mode} takes the operators gt, lt, eq or neq (a % change is checked "
                "per client or in total).")
    return None


def _progress(operator: str, value: float, threshold: float) -> float:
    if operator == "gt":
        return min(100.0, value / threshold * 100) if threshold > 0 else (100.0 if value > 0 else 0.0)
    if operator == "lt":
        return (min(100.0, max(0.0, (1 - (value - threshold) / threshold) * 100)) if threshold > 0
                else (100.0 if value <= threshold else 0.0))
    diff = abs(value - threshold)
    if operator == "eq":
        return max(0.0, 100.0 - diff / max(threshold, 1) * 100)
    return 100.0 if diff >= 0.01 else min(100.0, diff / max(threshold, 1) * 100)


def _trips(operator: str, value: float, threshold: float) -> bool:
    return {"gt": value > threshold, "lt": value < threshold, "eq": abs(value - threshold) < 0.01,
            "neq": abs(value - threshold) >= 0.01}.get(operator, False)


def evaluate_entities(groups: list, level: str, metric: str, operator: str, threshold: float, preset: str) -> list:
    """Each campaign / ad set / ad with spend in the window, checked against the condition on its own figures.
    Rows whose metric can't be worked out (a CPL with no leads) are left out. Tripped first (furthest past the
    line first), then the closest."""
    from services import report_entities as ents
    out = []
    for g in groups:
        for row in ents.group_rows(g, level, preset):
            value = ents.figure(ents.ALERT_METRICS[metric], row["raw"])
            if value is None:
                continue
            out.append({
                "level": level, "entity_id": row["id"], "entity_name": row["name"],
                "group_id": row["client_id"], "group_name": row["client_name"],
                "current_value": round(value, 4), "threshold": threshold,
                "triggered": _trips(operator, value, threshold),
                "progress_pct": round(_progress(operator, value, threshold), 1),
                "spend": round(row["raw"]["spend"], 2),
            })

    def how_far(r):  # past (or toward) the line, uncapped, so the worst offender leads
        v = r["current_value"]
        if operator == "gt" and threshold > 0:
            return v / threshold
        if operator == "lt" and v > 0:
            return threshold / v
        return r["progress_pct"] / 100

    out.sort(key=lambda r: (not r["triggered"], -how_far(r), -r["spend"]))
    return out


def _entity_result(alert: dict, groups: list, level: str, preset: str, period_label: str) -> dict:
    from services import report_entities as ents
    condition = alert.get("condition", {})
    metric, operator = condition.get("metric", ""), condition.get("operator", "")
    threshold = float(condition.get("value", 0))
    noun = ents.LEVEL_LABELS[level].lower()
    problem = entity_check_error(alert.get("tracking_mode"), metric, operator)
    if problem:
        return {"triggered": False, "current_value": 0.0, "progress_pct": 0.0, "threshold": threshold,
                "message": problem, "entity_results": [], "level": level}
    results = evaluate_entities(groups, level, metric, operator, threshold, preset)
    label = METRIC_LABELS.get(metric, metric).replace(" ($)", "").replace(" (%)", "")
    tripped = [r for r in results if r["triggered"]]
    if tripped:
        names = [f"{r['entity_name']} ({r['group_name']})" for r in tripped]
        more = f" +{len(names) - 3} more" if len(names) > 3 else ""
        message = f"Triggered for: {', '.join(names[:3])}{more}"
    elif results:
        top = results[0]
        message = (f"No {noun} past the threshold ({period_label}); closest {top['entity_name']} "
                   f"({top['group_name']}) {label} {top['current_value']:.2f}, threshold "
                   f"{OPERATOR_LABELS.get(operator, operator)} {threshold}")
    else:
        message = f"No {noun} has {label} figures for {period_label}"
    worst = results[0] if results else None
    # A per-client rollup, so screens that read per_client_results see which clients have a tripped campaign.
    per_client = {}
    for r in results:
        c = per_client.setdefault(r["group_id"], {"group_id": r["group_id"], "group_name": r["group_name"],
                                                  "triggered": False, "current_value": r["current_value"],
                                                  "progress_pct": r["progress_pct"], "threshold": threshold})
        c["triggered"] = c["triggered"] or r["triggered"]
    return {
        "triggered": bool(tripped),
        "current_value": worst["current_value"] if worst else 0.0,
        "progress_pct": worst["progress_pct"] if worst else 0.0,
        "threshold": threshold,
        "message": message,
        "level": level,
        "entity_results": results[:MAX_ENTITY_RESULTS],
        "per_client_results": list(per_client.values()),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

async def evaluate_alert(alert: dict, mongo_client) -> dict:
    """
    Evaluate whether an alert condition is triggered.

    tracking_mode = "total"      → aggregate all selected clients, one evaluation.
    tracking_mode = "per_client" → evaluate each client independently;
                                   triggered = True if ANY client crosses threshold.
                                   per_client_results has the full breakdown.
    tracking_mode = "per_campaign" | "per_adset" | "per_ad"
                                 → evaluate each campaign / ad set / ad on its own Meta
                                   figures; triggered = True if ANY crosses. entity_results
                                   names each one (tripped first), per_client_results rolls
                                   them up by client.
    """
    if alert.get("scope") == "creative_tests":
        from services.creatives.alerts import evaluate_creative_alert
        return await evaluate_creative_alert(alert, mongo_client[DB_NAME])

    condition     = alert.get("condition", {})
    metric        = condition.get("metric", "")
    operator      = condition.get("operator", "")
    threshold     = float(condition.get("value", 0))
    period        = condition.get("period", "day")
    user_id       = alert.get("user_id")
    group_ids     = alert.get("target_group_ids", [])
    tracking_mode = alert.get("tracking_mode", "total")

    db = mongo_client[DB_NAME]

    PERIOD_TO_META_PRESET = {"today": "today", "day": "yesterday", "week": "last_7d", "month": "last_30d"}
    PERIOD_PCT_COMPARISON = {
        "day":   {"mode": "subtract", "wider": "last_7d"},
        "week":  {"mode": "subtract", "wider": "last_14d"},
        "month": {"mode": "direct",   "previous": "last_month"},
    }
    PERIOD_TO_DAYS = {"today": 0, "day": 1, "week": 7, "month": 30}
    PERIOD_LABEL   = {"today": "today", "day": "yesterday", "week": "7 days", "month": "month"}

    meta_preset  = PERIOD_TO_META_PRESET.get(period, "yesterday")
    period_days  = PERIOD_TO_DAYS.get(period, 1)
    pct_config   = PERIOD_PCT_COMPARISON.get(period, {})
    period_label = PERIOD_LABEL.get(period, period)

    # Projection — include current + comparison presets
    projection = {
        "id": 1, "name": 1,
        # Split shape and legacy bucket — _get_insights prefers the former.
        f"facebook_cache.presets.{meta_preset}.metrics.insights": 1,
        f"facebook_cache.{meta_preset}.metrics.insights": 1,
        "facebook_cache.metrics.insights": 1,
        # Call Center (HotProspector) per-preset call stats + lifetime summary
        f"hotprospector_call_cache.{meta_preset}": 1,
        "hotprospector_call_cache.maximum": 1,
        "hotprospector_cache.metrics": 1,
    }
    if pct_config.get("mode") == "subtract":
        projection[f"facebook_cache.presets.{pct_config['wider']}.metrics.insights"] = 1
        projection[f"facebook_cache.{pct_config['wider']}.metrics.insights"] = 1
    elif pct_config.get("mode") == "direct":
        projection[f"facebook_cache.presets.{pct_config['previous']}.metrics.insights"] = 1
        projection[f"facebook_cache.{pct_config['previous']}.metrics.insights"] = 1

    # GHL date filter — built once, shared
    now = datetime.utcnow()
    if period == "today":
        ghl_date_filter = {"$gte": now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()}
    elif period == "day":
        ghl_date_filter = {
            "$gte": (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
            "$lt":  now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
        }
    else:
        ghl_date_filter = {"$gte": (now - timedelta(days=period_days)).isoformat()}

    from services import report_entities as ents
    level = ents.TRACKING_LEVELS.get(tracking_mode)
    if level:
        projection.update(ents.projection([level], [meta_preset]))

    # Fetch all relevant group docs once — alerts only ever apply to active clients
    groups_query = {"user_id": user_id, "client_status": {"$ne": "Inactive"}}
    if group_ids:
        groups_query["id"] = {"$in": group_ids}

    all_groups = await db["client_groups"].find(groups_query, projection).to_list(None)

    if not all_groups:
        return {
            "triggered":     False,
            "current_value": 0.0,
            "progress_pct":  0.0,
            "threshold":     threshold,
            "message":       "No client groups found for this alert",
        }

    scope_kwargs = dict(
        metric=metric,
        operator=operator,
        threshold=threshold,
        period=period,
        period_days=period_days,
        meta_preset=meta_preset,
        pct_config=pct_config,
        ghl_date_filter=ghl_date_filter,
        user_id=user_id,
        db=db,
        mongo_client=mongo_client,
        alert=alert,
        period_label=period_label,
    )

    try:
        # ── PER-CAMPAIGN / AD SET / AD mode ───────────────────────────────────
        if level:
            return _entity_result(alert, all_groups, level, meta_preset, period_label)

        # ── TOTAL mode ────────────────────────────────────────────────────────
        if tracking_mode != "per_client":
            return await _evaluate_scope(
                client_groups=all_groups,
                scoped_group_ids=[g["id"] for g in all_groups],
                **scope_kwargs,
            )

        # ── PER-CLIENT mode ───────────────────────────────────────────────────
        per_client_results = []
        any_triggered      = False

        for group in all_groups:
            result = await _evaluate_scope(
                client_groups=[group],
                scoped_group_ids=[group["id"]],
                **scope_kwargs,
            )
            result["group_id"]   = group.get("id")
            result["group_name"] = group.get("name", group.get("id", "Unknown"))
            per_client_results.append(result)
            if result["triggered"]:
                any_triggered = True

        worst = max(per_client_results, key=lambda r: r.get("progress_pct", 0))
        triggered_names = [r["group_name"] for r in per_client_results if r["triggered"]]
        summary_message = (
            f"Triggered for: {', '.join(triggered_names)}"
            if triggered_names
            else worst.get("message", "No clients triggered")
        )

        return {
            "triggered":          any_triggered,
            "current_value":      worst["current_value"],
            "progress_pct":       worst["progress_pct"],
            "threshold":          threshold,
            "message":            summary_message,
            "per_client_results": per_client_results,
        }

    except Exception as e:
        logger.error(f"Error evaluating alert {alert.get('id')}: {e}", exc_info=True)
        return {
            "triggered":     False,
            "current_value": 0.0,
            "progress_pct":  0.0,
            "threshold":     threshold,
            "message":       str(e),
        }

ALERT_CHANNELS = ("in_app", "slack", "email")


def normalize_channels(channels) -> list[str]:
    """Validate and de-duplicate (order kept) an alert's notification_channels.
    Raises ValueError naming the allowed values."""
    allowed = ", ".join(ALERT_CHANNELS)
    if not isinstance(channels, (list, tuple)):
        raise ValueError(f"notification_channels must be a list of: {allowed}.")
    bad = [c for c in channels if c not in ALERT_CHANNELS]
    if bad:
        raise ValueError(f"Invalid notification channel(s) {bad}. Allowed values: {allowed}.")
    return list(dict.fromkeys(channels)) or ["in_app"]
