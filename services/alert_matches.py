"""
services/alert_matches.py
-------------------------
What tripped an alert, for the Slack report it sends (trigger alert_fired).

An alert checked per campaign / ad set / ad (tracking_mode per_campaign | per_adset | per_ad,
services/alert_service.py) names each one that crossed; a per-client alert names the clients; a
total alert the scope it adds up. `from_result` turns an evaluation into these matches, which ride
on the event (services/report_events.alert_fired) and fill:

    {{alert_matches}}                       • Lead gen · Spring (Glow Clinic): CPL £5.20, over £4.00
    {"type": "data_table", "caption": "What tripped", "birdy_data": {"source": "alert_matches"}}
                                            Campaign | Client | CPL | Threshold

A test send or a preview has no firing, so `sample_payload` builds one from the alert's real
current figures (the closest campaigns when none has tripped), marked as a sample.
"""

from __future__ import annotations

from datetime import datetime

from core.constants import METRIC_LABELS
from services import report_entities as ents
from services.report_template import CURRENCY_SYMBOLS

MAX_MATCHES = 25

_SHORT = {"cpl": "CPL", "cost_per_result": "Cost per result", "ctr": "CTR", "cpc": "CPC", "cpm": "CPM",
          "spend": "Spend", "meta_leads": "Leads", "frequency": "Frequency"}
_MONEY = {"spend": False, "ghl_revenue": False, "cpl": True, "cost_per_result": True, "cpc": True, "cpm": True}
_PERCENT = {"ctr", "meta_conversion", "conversion_rate", "ghl_conversion", "hp_connect_rate", "hp_answer_rate",
            "hp_agent_answer_rate"}
_WORDS = {"gt": "over", "lt": "under", "eq": "at", "neq": "not"}
ENTITY_LABELS = {**ents.LEVEL_LABELS, "client": "Client", "account": "Scope"}


def metric_label(metric: str) -> str:
    if metric in _SHORT:
        return _SHORT[metric]
    if metric.startswith("tag:"):
        return f"Tag {metric[4:]}"
    return METRIC_LABELS.get(metric, metric).replace(" ($)", "").replace(" (%)", "")


def fmt_value(metric: str, value, currency: str, operator: str | None = None) -> str:
    if value is None:
        return "n/a"
    value = float(value)
    if operator in ("pct_drop", "pct_rise"):
        return f"{value:+.0f}%"
    if metric in _MONEY:
        symbol = CURRENCY_SYMBOLS.get((currency or "").upper(), f"{(currency or '').upper()} ")
        return f"{symbol}{value:,.2f}" if _MONEY[metric] else f"{symbol}{value:,.0f}"
    if metric in _PERCENT:
        return f"{value:.1f}%"
    if metric == "frequency":
        return f"{value:.2f}"
    return f"{value:,.0f}" if abs(value - round(value)) < 0.005 else f"{value:,.2f}"


def fmt_threshold(m: dict, currency: str) -> str:
    if m.get("threshold") is None:
        return ""
    op = m.get("operator")
    if op in ("pct_drop", "pct_rise"):
        return f"{'-' if op == 'pct_drop' else '+'}{float(m['threshold']):g}%"
    return fmt_value(m.get("metric") or "", m["threshold"], currency)


def _match(alert: dict, level: str, entity: str, client: str, value, threshold) -> dict:
    cond = alert.get("condition") or {}
    return {"level": level, "entity": entity or "", "client": client or "", "metric": cond.get("metric") or "",
            "operator": cond.get("operator") or "", "value": value, "threshold": threshold}


def from_result(alert: dict, result: dict, *, tripped_only: bool = True, limit: int = MAX_MATCHES) -> list[dict]:
    """The matches an evaluation names: tripped campaigns / ad sets / ads, else tripped clients, else the scope."""
    threshold = result.get("threshold", (alert.get("condition") or {}).get("value"))
    if result.get("entity_results") is not None:
        rows = [r for r in result["entity_results"] if r.get("triggered") or not tripped_only]
        return [_match(alert, r.get("level") or result.get("level") or "campaign", r.get("entity_name"),
                       r.get("group_name"), r.get("current_value"), r.get("threshold", threshold))
                for r in rows[:limit]]
    if result.get("per_client_results"):
        rows = [r for r in result["per_client_results"] if r.get("triggered") or not tripped_only]
        rows = sorted(rows, key=lambda r: -(r.get("progress_pct") or 0))
        return [_match(alert, "client", r.get("group_name"), "", r.get("current_value"), threshold)
                for r in rows[:limit]]
    if result.get("triggered") or not tripped_only:
        scope = ", ".join(alert.get("target_group_names") or []) or "All clients"
        return [_match(alert, "account", scope, "", result.get("current_value"), threshold)]
    return []


def line(m: dict, currency: str) -> str:
    """"Lead gen · Spring (Glow Clinic): CPL £5.20, over £4.00"."""
    who = m.get("entity") or "—"
    if m.get("client") and m["client"] != who:
        who = f"{who} ({m['client']})"
    text = f"{who}: {metric_label(m.get('metric') or '')} {fmt_value(m.get('metric') or '', m.get('value'), currency, m.get('operator'))}"
    limit = fmt_threshold(m, currency)
    if limit:
        word = "limit" if m.get("operator") in ("pct_drop", "pct_rise") else _WORDS.get(m.get("operator"), "vs")
        text += f", {word} {limit}"
    return text


def text(matches: list[dict], currency: str, limit: int = 10) -> str:
    """One bullet per match on new lines, or "" when there are none."""
    if not matches:
        return ""
    lines = [f"• {line(m, currency)}" for m in matches[:limit]]
    if len(matches) > limit:
        lines.append(f"_+{len(matches) - limit} more_")
    return "\n" + "\n".join(lines)


def table_rows(matches: list[dict], currency: str, limit: int = 50) -> list[list[dict]] | None:
    """A table's rows: the entity, its client (for campaigns, ad sets and ads), the figure and the threshold."""
    if not matches:
        return None
    matches = matches[:limit]
    levels = {m.get("level") for m in matches}
    entity_label = ENTITY_LABELS.get(next(iter(levels)), "Name") if len(levels) == 1 else "Name"
    with_client = any(m.get("client") for m in matches)
    metric = matches[0].get("metric") or ""
    head = [entity_label] + (["Client"] if with_client else []) + [metric_label(metric), "Threshold"]
    out = [[{"type": "raw_text", "text": h} for h in head]]
    for m in matches:
        row = [{"type": "raw_text", "text": (m.get("entity") or "—")[:200]}]
        if with_client:
            row.append({"type": "raw_text", "text": (m.get("client") or "—")[:200]})
        v = m.get("value")
        row.append({"type": "raw_number", "value": round(float(v), 4),
                    "text": fmt_value(m.get("metric") or "", v, currency, m.get("operator"))}
                   if isinstance(v, (int, float)) else {"type": "raw_text", "text": "n/a"})
        row.append({"type": "raw_text", "text": fmt_threshold(m, currency) or "—"})
        out.append(row)
    return out


# ── Samples for test sends and previews ───────────────────────────────────────


async def _pick_alert(db, user_id: str, alert_id: str | None) -> dict | None:
    if alert_id:
        return await db["alerts"].find_one({"id": alert_id, "user_id": user_id}, {"_id": 0})
    # No alert named (the report listens to any): the one most likely to fire it, the newest per-campaign
    # alert first, else the newest alert.
    alerts = await db["alerts"].find({"user_id": user_id, "status": {"$ne": "paused"}}, {"_id": 0}).to_list(200)
    if not alerts:
        return None
    alerts.sort(key=lambda a: (a.get("tracking_mode") in ents.TRACKING_LEVELS,
                               a.get("updated_at") or a.get("created_at") or datetime.min), reverse=True)
    return alerts[0]


async def _current_result(db, alert: dict) -> dict:
    """The alert checked now against the cached figures, for a per-entity alert; else its last evaluation."""
    from services.alert_service import _entity_result
    level = ents.TRACKING_LEVELS.get(alert.get("tracking_mode") or "")
    if not level:
        return alert.get("last_eval_result") or {}
    period = (alert.get("condition") or {}).get("period", "day")
    preset = {"today": "today", "day": "yesterday", "week": "last_7d", "month": "last_30d"}.get(period, "yesterday")
    label = {"today": "today", "day": "yesterday", "week": "7 days", "month": "month"}.get(period, period)
    query = {"user_id": alert["user_id"], "client_status": {"$ne": "Inactive"}}
    if alert.get("target_group_ids"):
        query["id"] = {"$in": alert["target_group_ids"]}
    groups = await db["client_groups"].find(
        query, {"_id": 0, "id": 1, "name": 1, **ents.projection([level], [preset])}).to_list(1000)
    return _entity_result(alert, groups, level, preset, label)


async def _campaign_fallback(db, user_id: str) -> list[dict]:
    """No alert at all: the account's three dearest campaigns by CPL over the last 7 days."""
    rows = (await ents.load(db, user_id, ["campaign"], ["last_7d"])).get(("campaign", "last_7d"), [])
    rows = [r for r in rows if ents.figure("cpl", r["raw"]) is not None]
    rows.sort(key=lambda r: -ents.figure("cpl", r["raw"]))
    return [{"level": "campaign", "entity": r["name"], "client": r["client_name"], "metric": "cpl",
             "operator": "gt", "value": round(ents.figure("cpl", r["raw"]), 2), "threshold": None} for r in rows[:3]]


async def sample_payload(db, user_id: str, trigger: dict | None) -> dict:
    """An alert_fired payload for a test send or preview, from real current figures, marked `sample`."""
    trigger = trigger or {}
    alert = await _pick_alert(db, user_id, trigger.get("alert_id"))
    if alert:
        result = await _current_result(db, alert)
        matches = from_result(alert, result)
        if not matches:   # nothing past the threshold right now: show the closest, as a sample of the shape
            matches = from_result(alert, result, tripped_only=False, limit=3)
        names = [m["entity"] for m in matches] if not matches or matches[0]["level"] in ("client", "account") \
            else [m["client"] for m in matches]
        return {"alert_id": alert.get("id"), "alert_name": alert.get("name") or "Alert",
                "alert_message": f"Sample · {result.get('message') or 'how this alert looks when it fires'}",
                "account_name": names_label(names), "matches": matches, "sample": True}
    matches = await _campaign_fallback(db, user_id)
    return {"alert_id": None, "alert_name": "Cost per lead above target",
            "alert_message": "Sample · your campaigns with the highest cost per lead",
            "account_name": names_label([m["client"] for m in matches]), "matches": matches, "sample": True}


def names_label(names: list[str], shown: int = 2) -> str:
    """['Glow', 'Smile', 'Bright', 'Ortho'] → 'Glow, Smile +2'."""
    names = list(dict.fromkeys(n for n in names if n))
    more = f" +{len(names) - shown}" if len(names) > shown else ""
    return ", ".join(names[:shown]) + more


SAMPLE_NOTE = {"type": "context", "elements": [{"type": "mrkdwn", "text": (
    "_Test send: a sample built from current figures. Nothing has fired._")}]}
