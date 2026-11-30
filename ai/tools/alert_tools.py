import logging
from datetime import datetime, timedelta

from ai.tools.registry import registry
from core.constants import METRIC_LABELS, OPERATOR_LABELS
from core.utils import mongo_to_dict
from services.alert_service import TRACKING_HELP, TRACKING_MODES, format_condition_display, evaluate_alert, tracking_error

logger = logging.getLogger(__name__)


# ── Executors ──────────────────────────────────────────────────────────────

async def get_alerts(db, user_id, status=None, **_):
    """List all alerts for the user, optionally filtered by status."""
    query = {"user_id": user_id}
    if status:
        query["status"] = status

    docs = await db["alerts"].find(query).sort("created_at", -1).to_list(None)

    alerts = []
    counts = {"total": 0, "active": 0, "triggered": 0, "paused": 0}

    for a in docs:
        d = mongo_to_dict(a)
        d["condition_display"] = format_condition_display(d.get("condition", {}))
        d["metric_label"] = METRIC_LABELS.get(
            d.get("condition", {}).get("metric", ""), "Unknown").replace(" ($)", "")
        alerts.append({
            "id": d.get("id"),
            "name": d.get("name"),
            "description": d.get("description", ""),
            "condition_display": d["condition_display"],
            "metric_label": d["metric_label"],
            "condition": d.get("condition"),
            "target_group_names": d.get("target_group_names", []),
            "status": d.get("status"),
            "last_triggered_at": d.get("last_triggered_at"),
            "trigger_count": d.get("trigger_count", 0),
            "snoozed_until": d.get("snoozed_until"),
        })
        s = d.get("status", "active")
        counts["total"] += 1
        if s in counts:
            counts[s] += 1

    return {"alerts": alerts, "counts": counts}


VALID_PERIODS = ("today", "day", "week", "month")
# The words a model or an owner uses for an alert's window, mapped to the four the evaluator reads (O14:
# a proposed alert used period "last_7d", which the evaluator does not know).
PERIOD_ALIASES = {
    "today": "today", "this_day": "today",
    "day": "day", "yesterday": "day", "daily": "day", "1d": "day", "last_1d": "day", "24h": "day",
    "week": "week", "weekly": "week", "7d": "week", "last_7d": "week", "last_7_days": "week",
    "this_week": "week", "this_week_mon_today": "week", "last_week": "week",
    "month": "month", "monthly": "month", "30d": "month", "last_30d": "month", "last_30_days": "month",
    "this_month": "month", "last_month": "month",
}


# How each saved period reads on a card.
PERIOD_WORDS = {"today": "a check on today so far", "day": "a daily check (yesterday)",
                "week": "a weekly check (last 7 days)", "month": "a monthly check (last 30 days)"}


def new_alert_id() -> str:
    """An opaque id: alert ids used to carry the owner's email (alert_<email>_<ms>), which then showed up
    in links and logs (O20). Existing ids keep working; nothing parses them."""
    from core.utils import opaque_id
    return opaque_id("alert")


async def prepare_alert(
    db, user_id,
    name="", metric="", operator="", value=0,
    period="day", type="warning", frequency="daily",
    target_group_ids=None,
    description="",
    notification_channels=None,
    tracking_mode=None,
    **_,
):
    """Check and normalise an alert without saving it: {"error"} or {"fields", "preview"}. `fields` is what
    insert_alert stores; `preview` is what the owner is shown before saying yes."""
    name = str(name or "").strip()
    if not name:
        return {"error": "Give the alert a name."}
    metric = str(metric or "").strip()
    if not metric.startswith("tag:") and not metric.startswith("custom:") and metric not in METRIC_LABELS:
        return {"error": f"Invalid metric '{metric}'. Valid: {', '.join(METRIC_LABELS.keys())}, 'tag:TAG_NAME' for GHL tags, or 'custom:METRIC_ID' for custom metrics."}
    if operator not in OPERATOR_LABELS:
        return {"error": f"Invalid operator '{operator}'. Valid: {', '.join(OPERATOR_LABELS.keys())}"}

    try:
        value = float(value)
    except (TypeError, ValueError):
        return {"error": f"Invalid value '{value}'. Must be a number."}

    asked_period = period
    period = PERIOD_ALIASES.get(str(period or "day").strip().lower())
    if period is None:
        return {"error": f"Invalid period '{asked_period}'. Valid: {', '.join(VALID_PERIODS)} "
                         "(today; day = yesterday; week = last 7 days; month = last 30 days)."}
    if problem := tracking_error(tracking_mode, metric, operator):
        return {"error": problem}

    # Alerts only ever target active clients. Empty = every active client, and the preview says so.
    active = await db["client_groups"].find(
        {"user_id": user_id, "client_status": {"$ne": "Inactive"}}, {"name": 1, "id": 1, "_id": 0},
    ).to_list(None)
    by_id = {g["id"]: g.get("name") for g in active}
    target_group_ids = [str(t) for t in (target_group_ids or []) if str(t).strip() and str(t) != "all"]
    unknown = [t for t in target_group_ids if t not in by_id]
    if unknown:
        return {"error": f"These target_group_ids are not active clients of this account: {', '.join(unknown)}. "
                         "Use ids from get_client_groups, or leave target_group_ids empty for every active client."}
    group_names = [by_id[t] for t in target_group_ids]
    covers = (", ".join(group_names) if group_names
              else f"all {len(active)} active clients (and any client added later)")

    fields = {
        "name": name,
        "description": description or "",
        "type": type if type in ("win", "warning") else "warning",
        "condition": {"metric": metric, "operator": operator, "value": value, "period": period},
        "target_group_ids": target_group_ids,
        "target_group_names": group_names,
        "notification_channels": list(notification_channels or ["in_app"]),
        "frequency": frequency or "daily",
        "tracking_mode": tracking_mode or "total",
    }
    preview = {
        "name": name,
        "condition": format_condition_display(fields["condition"]),
        "period": period,
        "covers": covers,
        "type": fields["type"],
        "frequency": fields["frequency"],
        "notifies": fields["notification_channels"],
    }
    if fields["tracking_mode"] != "total":
        preview["tracking_mode"] = fields["tracking_mode"]
    if asked_period != period:
        # Plain words (QA4 D8: the card showed "Period 'last_7d' is saved as 'week'").
        preview["period_note"] = f"Saved as {PERIOD_WORDS[period]}."
    return {"fields": fields, "preview": preview}


def describe_alert(preview: dict) -> str:
    """The preview as the lines an approval card shows."""
    lines = [f"When {preview['condition']} ({preview['period']})", f"Covers: {preview['covers']}",
             f"Type: {preview['type']} · checked {preview['frequency']} · notifies {', '.join(preview['notifies'])}"]
    if preview.get("tracking_mode"):
        lines.append(f"Checked {preview['tracking_mode'].replace('_', ' ')} (each one on its own figures)")
    if preview.get("period_note"):
        lines.append(preview["period_note"])
    return "\n".join(lines)


async def insert_alert(db, user_id, fields: dict, mongo_client=None) -> dict:
    """Save a prepared alert and evaluate it once."""
    alert_id = new_alert_id()
    now = datetime.utcnow()
    alert_doc = {
        "id": alert_id,
        "user_id": user_id,
        **fields,
        "status": "active",
        "last_triggered_at": None,
        "last_evaluated_at": None,
        "trigger_count": 0,
        "snoozed_until": None,
        "created_at": now,
        "updated_at": now,
    }

    await db["alerts"].insert_one(alert_doc)

    # Auto-evaluate immediately
    eval_msg = ""
    if mongo_client:
        try:
            eval_result = await evaluate_alert(alert_doc, mongo_client)
            update = {
                "last_evaluated_at": datetime.utcnow(),
                "last_eval_result": eval_result,
                "current_value": eval_result.get("current_value", 0.0),
                "progress_pct": eval_result.get("progress_pct", 0.0),
                "updated_at": datetime.utcnow(),
            }
            if eval_result.get("triggered"):
                update["status"] = "triggered"
                update["last_triggered_at"] = datetime.utcnow()
            await db["alerts"].update_one({"id": alert_id}, {"$set": update})
            eval_msg = f" Initial evaluation: {eval_result.get('message', '')}"
        except Exception as e:
            logger.warning(f"Auto-evaluation failed for {alert_id}: {e}")

    return {
        "success": True,
        "alert_id": alert_id,
        "name": fields["name"],
        "condition_display": format_condition_display(alert_doc["condition"]),
        "target_groups": fields["target_group_names"] or ["all active clients"],
        "notification_channels": fields["notification_channels"],
        "message": f"Alert '{fields['name']}' created successfully.{eval_msg}",
    }


async def create_alert(db, user_id, mongo_client=None, confirm_code=None, **args):
    """Two steps (O5): without confirm_code nothing is saved and a preview plus a one-time code comes back;
    the same arguments plus that code save it. In an agent chat in the app the call is a proposal instead
    (ai/orchestrator.py), approved on its card."""
    from ai.mcp.confirm import two_step
    args = {k: v for k, v in args.items() if k in _CREATE_FIELDS}
    prepared = await prepare_alert(db, user_id, **args)
    if "error" in prepared:
        return prepared

    async def preview():
        return prepared["preview"]

    async def execute():
        return await insert_alert(db, user_id, prepared["fields"], mongo_client)

    return await two_step(db, user_id, "create_alert", args, confirm_code, preview, execute)


_CREATE_FIELDS = ("name", "metric", "operator", "value", "period", "type", "frequency", "target_group_ids",
                  "description", "notification_channels", "tracking_mode")


async def update_alert(
    db, user_id, alert_id,
    name=None, status=None, type=None, frequency=None,
    metric=None, operator=None, value=None, period=None,
    target_group_ids=None, description=None,
    snooze_hours=None, tracking_mode=None,
    **_,
):
    """Update an existing alert. Only provided fields are changed."""
    alert = await db["alerts"].find_one({"id": alert_id, "user_id": user_id})
    if not alert:
        return {"error": f"Alert '{alert_id}' not found."}

    update_fields = {"updated_at": datetime.utcnow()}

    if name is not None:
        update_fields["name"] = name
    if description is not None:
        update_fields["description"] = description
    if status is not None:
        update_fields["status"] = status
    if type is not None:
        update_fields["type"] = type
    if frequency is not None:
        update_fields["frequency"] = frequency
    mode = tracking_mode if tracking_mode is not None else alert.get("tracking_mode")
    if tracking_mode is not None or (mode in ("per_campaign", "per_adset", "per_ad")
                                     and (metric is not None or operator is not None)):
        cond = alert.get("condition") or {}
        if problem := tracking_error(mode, metric or cond.get("metric"), operator or cond.get("operator")):
            return {"error": problem}
        if tracking_mode is not None:
            update_fields["tracking_mode"] = tracking_mode

    # Partial condition update — merge with existing
    if any(v is not None for v in (metric, operator, value, period)):
        condition = alert.get("condition", {})
        if metric is not None:
            if metric not in METRIC_LABELS:
                return {"error": f"Invalid metric '{metric}'. Valid: {', '.join(METRIC_LABELS.keys())}"}
            condition["metric"] = metric
        if operator is not None:
            if operator not in OPERATOR_LABELS:
                return {"error": f"Invalid operator '{operator}'. Valid: {', '.join(OPERATOR_LABELS.keys())}"}
            condition["operator"] = operator
        if value is not None:
            try:
                condition["value"] = float(value)
            except (TypeError, ValueError):
                return {"error": f"Invalid value '{value}'. Must be a number."}
        if period is not None:
            mapped = PERIOD_ALIASES.get(str(period).strip().lower())
            if mapped is None:
                return {"error": f"Invalid period '{period}'. Valid: {', '.join(VALID_PERIODS)}"}
            condition["period"] = mapped
        update_fields["condition"] = condition

    # Target groups — alerts only ever target active clients
    if target_group_ids is not None:
        groups = await db["client_groups"].find(
            {"id": {"$in": target_group_ids}, "user_id": user_id, "client_status": {"$ne": "Inactive"}},
            {"name": 1, "id": 1},
        ).to_list(None)
        update_fields["target_group_ids"] = [g["id"] for g in groups]
        update_fields["target_group_names"] = [g["name"] for g in groups]

    # Snooze
    if snooze_hours is not None:
        try:
            hours = int(snooze_hours)
        except (TypeError, ValueError):
            return {"error": f"Invalid snooze_hours '{snooze_hours}'. Must be an integer."}
        update_fields["status"] = "paused"
        update_fields["snoozed_until"] = datetime.utcnow() + timedelta(hours=hours)

    await db["alerts"].update_one({"id": alert_id}, {"$set": update_fields})

    return {
        "success": True,
        "alert_id": alert_id,
        "updated_fields": [k for k in update_fields if k != "updated_at"],
        "message": f"Alert '{alert.get('name')}' updated.",
    }


# ── Registration ───────────────────────────────────────────────────────────

_VALID_METRICS = ", ".join(METRIC_LABELS.keys())
_VALID_OPERATORS = "gt (>), lt (<), eq (=), neq (≠), pct_drop (% decrease), pct_rise (% increase)"
_VALID_PERIODS = "today, day (yesterday), week (last 7 days), month (last 30 days)"
_VALID_TYPES = "win, warning"
_VALID_FREQUENCIES = "realtime, hourly, daily, weekly"


def register_alert_tools():
    registry.register(
        name="get_alerts",
        description="List the user's alerts with their conditions, status, and trigger history.",
        parameters={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Filter by status: active, paused, or triggered. Omit for all.",
                },
            },
            "required": [],
        },
        executor=get_alerts,
    )

    registry.register(
        name="create_alert",
        description=(
            "Create a new alert that monitors a metric and triggers when a condition is met. "
            "The alert is auto-evaluated immediately after creation. "
            "Meta metrics (spend, impressions, clicks, reach, ctr, cpc, cpm, meta_leads, meta_conversion, cpl, cost_per_result, frequency) "
            "track Facebook/Meta Ads data. GHL metrics (ghl_leads, ghl_conversion) track GoHighLevel data. "
            "Call Center metrics track HotProspector data: per-client (hp_total_calls, hp_inbound, hp_outbound, hp_transfers, "
            "hp_leads_with_calls, hp_answered_calls, hp_talk_time, hp_connect_rate, hp_answer_rate) and account-wide per-agent "
            "(hp_agent_outbound, hp_agent_inbound, hp_agent_answered, hp_agent_convos, hp_agent_appts, hp_agent_talk_min, hp_agent_answer_rate). "
            "For GHL tags, use 'tag:TAG_NAME' as the metric (e.g., 'tag:Hot Lead', 'tag:booked consult hp'). "
            f"Valid operators: {_VALID_OPERATORS}. " + TRACKING_HELP + " "
            "Two steps: called without confirm_code it saves nothing and returns a preview (what it watches, "
            "which clients it covers) and a confirm_code; call again with the same arguments plus confirm_code "
            "only after the user says yes. In an agent chat in Birdy the call proposes the alert on an approval card."
        ),
        parameters={
            "type": "object",
            "properties": {
                "confirm_code": {"type": "string", "description": "The code from the preview, once the user agreed."},
                "name": {"type": "string", "description": "Alert name (e.g., 'High Spend Warning')."},
                "metric": {"type": "string", "description": f"Metric to monitor. Valid: {_VALID_METRICS}."},
                "operator": {"type": "string", "description": f"Comparison operator. Valid: {_VALID_OPERATORS}."},
                "value": {"type": "number", "description": "Threshold value."},
                "period": {"type": "string", "description": f"Time window for evaluation. Valid: {_VALID_PERIODS}. Default: day."},
                "type": {"type": "string", "description": f"Alert type. Valid: {_VALID_TYPES}. Default: warning."},
                "frequency": {"type": "string", "description": f"Check frequency. Valid: {_VALID_FREQUENCIES}. Default: daily."},
                "target_group_ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "Client group IDs to monitor. Omit for every active client (the preview says how many).",
                },
                "description": {"type": "string", "description": "Optional description."},
                "tracking_mode": {"type": "string", "enum": list(TRACKING_MODES),
                                  "description": "How it is checked (default total). per_campaign for 'any campaign'."},
            },
            "required": ["name", "metric", "operator", "value"],
        },
        executor=create_alert,
    )

    registry.register(
        name="update_alert",
        description=(
            "Update an existing alert. Can change name, type, frequency, status (active/paused), condition, "
            "target groups, or snooze it for a number of hours. Only provide fields you want to change."
        ),
        parameters={
            "type": "object",
            "properties": {
                "alert_id": {"type": "string", "description": "The alert ID to update (required)."},
                "name": {"type": "string", "description": "New alert name."},
                "status": {"type": "string", "description": "New status: active or paused."},
                "type": {"type": "string", "description": f"New type. Valid: {_VALID_TYPES}."},
                "frequency": {"type": "string", "description": f"New frequency. Valid: {_VALID_FREQUENCIES}."},
                "metric": {"type": "string", "description": f"New metric. Valid: {_VALID_METRICS}."},
                "operator": {"type": "string", "description": f"New operator. Valid: {_VALID_OPERATORS}."},
                "value": {"type": "number", "description": "New threshold value."},
                "period": {"type": "string", "description": f"New period. Valid: {_VALID_PERIODS}."},
                "target_group_ids": {
                    "type": "array", "items": {"type": "string"},
                    "description": "New target group IDs.",
                },
                "description": {"type": "string", "description": "New description."},
                "snooze_hours": {"type": "integer", "description": "Snooze alert for this many hours."},
                "tracking_mode": {"type": "string", "enum": list(TRACKING_MODES),
                                  "description": "total, per_client, per_campaign, per_adset or per_ad."},
            },
            "required": ["alert_id"],
        },
        executor=update_alert,
    )
