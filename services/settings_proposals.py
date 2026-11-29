"""
services/settings_proposals.py
------------------------------
A new alert or custom metric made from an agent chat in the app waits for the owner's approval (O5): it was
saved the moment the model called create_alert / create_custom_metric, including after "just propose it,
don't apply". Like a Slack report (services/report_proposals.py), the call runs every check a create runs
and stores a proposal instead:

    {id, agent: "birdy", title, detail (the preview, as lines), kind: "alert" | "custom_metric",
     payload: the checked fields insert_* stores, preview, status: "pending", proposed_by, client_group_id}

The app shows it on the existing proposal card (ProposalCard: title, detail, Approve / Decline), so no new
UI is needed. Approving it (routers/chat.apply_proposal) creates it here with no agent run, after checking
it again: the account may have changed meanwhile (a client went inactive, a formula's metric was removed).
"""

import uuid

ALERT = "alert"
METRIC = "custom_metric"
KINDS = (ALERT, METRIC)
# The create tool each kind stands for.
TOOL_KIND = {"create_alert": ALERT, "create_custom_metric": METRIC}

PROPOSED_NOTE = ("Proposed; waiting for the owner's approval. Nothing is saved yet: the owner sees it on a card "
                 "below your answer and approves or declines it there. Tell them it is waiting for their "
                 "approval, say what it covers (the preview), and don't call the create tool again for it.")

WAITING_NOTE = ("That is already waiting for the owner's approval on its card, unchanged, so no new card was made. "
                "Say it is waiting on the card; don't propose it again.")


class ProposalRefused(Exception):
    pass


async def _prepare(db, user_id: str, kind: str, args: dict) -> dict:
    from ai.tools import alert_tools, custom_metrics_tools
    args = {k: v for k, v in (args or {}).items() if k != "confirm_code"}
    if kind == ALERT:
        prepared = await alert_tools.prepare_alert(db, user_id, **args)
    else:
        prepared = await custom_metrics_tools.prepare_custom_metric(db, user_id, **args)
    if "error" in prepared:
        raise ProposalRefused(prepared["error"])
    return prepared


async def build(db, user_id: str, tool: str, args: dict, *, proposed_by: str, client_group_id=None) -> dict:
    """The pending proposal for what `tool` (create_alert / create_custom_metric) would create with `args`;
    ProposalRefused when the create would refuse it. Nothing is written."""
    from ai.tools import alert_tools, custom_metrics_tools
    kind = TOOL_KIND[tool]
    prepared = await _prepare(db, user_id, kind, args)
    preview = prepared["preview"]
    if kind == ALERT:
        title, detail = f"New alert: {preview['name']}", alert_tools.describe_alert(preview)
    else:
        title, detail = f"New custom metric: {preview['name']}", custom_metrics_tools.describe_metric(preview)
    return {
        "id": "p_" + uuid.uuid4().hex[:12],
        "agent": "birdy",
        "title": title[:120],
        "detail": detail[:1000],
        "kind": kind,
        # the tool's own arguments: checked again on approval
        "payload": {k: v for k, v in (args or {}).items() if k != "confirm_code"},
        "preview": preview,
        "status": "pending",
        "proposed_by": proposed_by,
        "client_group_id": client_group_id,
    }


async def approved_note(db, user_id: str, proposal: dict, made: dict) -> str:
    """The hidden [UI_RESPONSE] note for the card's chat once the owner approved it (report flow v2: agents
    learn card outcomes): what exists now, with its id. An alert that should post to Slack but has no Slack
    report yet gets the next step the direct create_alert gives (ai/mcp/alert_mcp.NEXT_STEP_AGENT), now that
    the alert has an id to name."""
    applied = made.get("applied") or {}
    title = proposal.get("title")
    if applied.get("type") != ALERT:
        return (f"[UI_RESPONSE] Approved the card \"{title}\": custom metric created, id {applied.get('metric_id')}. "
                "It exists now; don't propose it again.")
    alert_id = applied.get("alert_id")
    note = (f"[UI_RESPONSE] Approved the card \"{title}\": alert created, id {alert_id}. It exists now; don't "
            "propose it again.")
    channels = ((proposal.get("preview") or {}).get("notifies")
                or (proposal.get("payload") or {}).get("notification_channels") or [])
    if "slack" in channels:
        from ai.mcp import alert_mcp
        try:
            slack = await alert_mcp._slack_note(db, user_id, alert_id)
        except Exception:
            slack = None
        if slack and slack != alert_mcp.SLACK_NEEDS_REPORT:
            note += f" For the owner: {slack}"
        elif slack:
            name = ((proposal.get("preview") or {}).get("name") or "Alert")[:70]
            note += " " + alert_mcp.NEXT_STEP_AGENT.format(name=name, alert_id=alert_id).replace(
                "in this same turn", "in your next turn")
    return note


async def apply(db, user_id: str, proposal: dict, mongo_client=None) -> dict:
    """Create the approved alert or metric: {"ok": True, "reply", "applied"}. ProposalRefused when it no
    longer passes its checks."""
    from ai.tools import alert_tools, custom_metrics_tools
    kind = proposal.get("kind")
    if kind not in KINDS:
        raise ProposalRefused("not_a_settings_proposal")
    prepared = await _prepare(db, user_id, kind, proposal.get("payload") or {})
    if kind == ALERT:
        made = await alert_tools.insert_alert(db, user_id, prepared["fields"], mongo_client)
        return {"ok": True, "reply": f"Created the alert {made['name']}. It covers {prepared['preview']['covers']}.",
                "applied": {"type": ALERT, "alert_id": made["alert_id"]}}
    made = await custom_metrics_tools.insert_custom_metric(db, user_id, prepared["fields"])
    return {"ok": True, "reply": f"Created the custom metric {made['metric']['name']}.",
            "applied": {"type": METRIC, "metric_id": made["metric"]["id"]}}
