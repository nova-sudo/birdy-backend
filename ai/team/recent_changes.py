"""
ai/team/recent_changes.py
-------------------------
recent_changes: what was set up in the workspace in the last N days, newest first, each with a Birdy link, so an
agent can answer "what did you change?" or pick up from another chat (QA 2026-11-29, O19):

  alerts          db.alerts (created_at)                        /alerts
  custom metrics  users.custom_metrics (created_at, ISO text)   /metrics
  Slack reports   slack_reports (created_at), with their owner  /hub
  client notes    client_notes (created_at), with the client     /clients/<id>
  proposals       the agents' proposals in chat replies          their chat, with their current status

A one-client run sees only that client's alerts, notes and proposals (custom metrics and Slack reports are
agency-wide and left out). Read-only; also folded into recall_conversations.
"""

from datetime import datetime, timedelta

from core.config import FRONTEND_URL

TOOL_NAME = "recent_changes"
DEFAULT_DAYS = 7
MAX_DAYS = 90
PER_KIND = 10

SCHEMA = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "What was set up in this workspace in the last N days, newest first, each with a Birdy link: alerts, "
            "custom metrics, Slack reports (with the agent that owns each), client notes, and the agents' "
            "proposals (with their status: pending, approved, dismissed). Use it for \"what did you change / set "
            "up lately\", before setting something up that may already exist, and when the owner refers to "
            "something made in another chat."),
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer", "description": f"How far back, 1 to {MAX_DAYS}. Default {DEFAULT_DAYS}."},
        }, "required": []},
    },
}


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


def _days(value) -> int:
    try:
        return max(1, min(int(value or DEFAULT_DAYS), MAX_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_DAYS


async def recent_changes(db, user_id: str, *, days=DEFAULT_DAYS, client_group_id: str | None = None) -> dict:
    """{"days", "since", "changes": [{kind, name, created_at, link, ...}], "counts"}: newest first."""
    from ai.team import proposals as team_proposals
    from ai.team.definitions import NAMES
    from services import client_notes
    from services import slack_reports as sr

    days = _days(days)
    since = datetime.utcnow() - timedelta(days=days)
    out: list[dict] = []

    q = {"user_id": user_id, "created_at": {"$gte": since}}
    if client_group_id:
        q["target_group_ids"] = client_group_id
    async for a in db["alerts"].find(q, {"_id": 0}).sort("created_at", -1).limit(PER_KIND):
        out.append({"kind": "alert", "id": a.get("id"), "name": a.get("name"), "created_at": a.get("created_at"),
                    "status": a.get("status"), "clients": a.get("target_group_names") or [],
                    "link": f"{FRONTEND_URL}/alerts"})

    nq = {"user_id": user_id, "created_at": {"$gte": since}}
    if client_group_id:
        nq["group_id"] = client_group_id
    notes = await db[client_notes.COLLECTION].find(nq, {"_id": 0}).sort("created_at", -1).limit(PER_KIND).to_list(PER_KIND)
    names = {}
    if notes:
        ids = list({n.get("group_id") for n in notes})
        names = {g["id"]: g.get("name") async for g in db["client_groups"].find(
            {"user_id": user_id, "id": {"$in": ids}}, {"_id": 0, "id": 1, "name": 1})}
    for n in notes:
        gid = n.get("group_id")
        out.append({"kind": "client_note", "id": n.get("id"), "name": str(n.get("body") or "")[:120],
                    "created_at": n.get("created_at"), "client": names.get(gid),
                    "by": "an agent" if n.get("source") == "mcp" else "the owner",
                    "link": f"{FRONTEND_URL}/clients/{gid}"})

    if not client_group_id:
        user = await db["users"].find_one({"user_id": user_id}, {"custom_metrics": 1}) or {}
        cutoff = since.isoformat()
        metrics = [m for m in user.get("custom_metrics") or [] if str(m.get("created_at") or "") >= cutoff]
        metrics.sort(key=lambda m: str(m.get("created_at") or ""), reverse=True)
        for m in metrics[:PER_KIND]:
            out.append({"kind": "custom_metric", "id": m.get("id"), "name": m.get("name"),
                        "created_at": m.get("created_at"), "formula": m.get("formula_display"),
                        "link": f"{FRONTEND_URL}/metrics"})
        async for r in db[sr.REPORTS].find({"user_id": user_id, "created_at": {"$gte": since}},
                                           {"_id": 0, "id": 1, "name": 1, "created_at": 1, "owner": 1,
                                            "enabled": 1}).sort("created_at", -1).limit(PER_KIND):
            owner = sr.owner_of(r)
            out.append({"kind": "slack_report", "id": r.get("id"), "name": r.get("name"),
                        "created_at": r.get("created_at"), "owner": NAMES.get(owner, owner),
                        "enabled": r.get("enabled"), "link": f"{FRONTEND_URL}/hub"})

    pq = {"user_id": user_id, "role": "assistant", "proposals.0": {"$exists": True}, "created_at": {"$gte": since}}
    props = []
    async for r in db[team_proposals.LOG].find(pq, {"_id": 0, "session_id": 1, "proposals": 1, "created_at": 1}):
        mine = [p for p in r.get("proposals") or []
                if not client_group_id or p.get("client_group_id") == client_group_id]
        if not mine:
            continue
        for p in await team_proposals.present(db, user_id, mine, origin=team_proposals.ORIGIN_CHAT,
                                              session_id=r.get("session_id")):
            props.append((r.get("created_at"), r.get("session_id"), p))
    props.sort(key=lambda x: x[0] or datetime.min, reverse=True)
    for created, sid, p in props[:PER_KIND]:
        by = p.get("proposed_by") or p.get("agent")
        out.append({"kind": "proposal", "id": p.get("id"), "name": p.get("title"), "created_at": created,
                    "status": p.get("status"), "owner": NAMES.get(p.get("agent"), p.get("agent")),
                    "by": NAMES.get(by, by), "session_id": sid, "link": f"{FRONTEND_URL}/ask-birdy"})

    out.sort(key=lambda c: str(_iso(c.get("created_at")) or ""), reverse=True)
    for c in out:
        c["created_at"] = _iso(c.get("created_at"))
    counts: dict = {}
    for c in out:
        counts[c["kind"]] = counts.get(c["kind"], 0) + 1
    return {"days": days, "since": since.date().isoformat(), "changes": out, "counts": counts}
