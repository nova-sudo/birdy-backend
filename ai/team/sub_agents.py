"""
ai/team/sub_agents.py
---------------------
The one place the chat reads sub-agent records from.

Sub-agent storage, CRUD and approval live in another branch (feat/sub-agents).
Until it merges, `_source` below is a stub that returns no records, so no
`ask_sub_agent` tool is ever offered. Merging is a one-line change: point
`_source` at the real lister, e.g.

    from ai.sub_agents.store import list_sub_agents as _source

Contract the real lister must meet
    async def list_sub_agents(db, parent: str, user_id: str) -> list[dict | object]
      parent   "media_buyer" | "sales_coach" (the owning main agent's key)
      user_id  the owner; only that user's records
    Each record (a dict or an object with these attributes):
      id            str, stable
      name          str, shown in the route ("Lead quality checker")
      instructions  str, its own written instructions
      tools         list[str], tool names its main agent picked for it
    Optional:
      client_group_ids  list[str], clients it covers; empty or missing = all
      status            "active" (default) | "paused" | anything else; only
                        active records are callable

Whatever the record says, a sub-agent never gets a tool its main agent does
not have, and never a write tool (delegation.py intersects the lists).
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class SubAgent:
    id: str
    name: str
    instructions: str
    tools: tuple = ()
    client_group_ids: tuple = ()
    status: str = "active"
    parent: str = ""
    purpose: str = ""      # its one-line job, as the owner approved it
    credit_budget: float = 0.0   # credits one run may spend on paid tools, as approved on its card

    @property
    def key(self) -> str:
        """Its agent key in a route step: "sub:<id>"."""
        return f"sub:{self.id}"


async def _source(db, parent: str, user_id: str) -> list:
    """The owner's active specialist sub-agents, from the sub-agent store."""
    from ai.agents.sub_agents import list_sub_agents as _list
    rows = await _list(db, user_id, parent, status="active", kind="specialist")
    out = []
    for r in rows:
        clients = r.get("clients")
        out.append({**r, "client_group_ids": [] if clients == "all" else list(clients or [])})
    return out


def _get(rec, name, default=None):
    if isinstance(rec, dict):
        return rec.get(name, default)
    return getattr(rec, name, default)


def coerce(rec, parent: str) -> SubAgent | None:
    """A record from the source as a SubAgent, or None when it is unusable."""
    rid = _get(rec, "id") or _get(rec, "_id")
    name = _get(rec, "name")
    if not rid or not name:
        return None
    return SubAgent(
        id=str(rid), name=str(name),
        instructions=str(_get(rec, "instructions") or ""),
        tools=tuple(str(t) for t in (_get(rec, "tools") or ()) if t),
        client_group_ids=tuple(str(g) for g in (_get(rec, "client_group_ids") or ()) if g),
        status=str(_get(rec, "status") or "active"),
        parent=parent,
        purpose=" ".join(str(_get(rec, "purpose") or "").split()),
        credit_budget=_budget(_get(rec, "credit_budget")),
    )


def _budget(v) -> float:
    try:
        return max(0.0, float(v or 0))
    except (TypeError, ValueError):
        return 0.0


async def list_sub_agents(db, parent: str, user_id: str) -> list[SubAgent]:
    """The owner's active sub-agents under one main agent. Never raises."""
    try:
        rows = await _source(db, parent, user_id) or []
    except Exception:
        import logging
        logging.getLogger(__name__).warning("sub-agent listing failed", exc_info=True)
        return []
    out = []
    for r in rows:
        sub = coerce(r, parent)
        if sub and sub.status == "active":
            out.append(sub)
    return out
