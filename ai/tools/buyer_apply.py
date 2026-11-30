"""
ai/tools/buyer_apply.py
-----------------------
`apply_meta_change(proposal_id)`: the only path that makes a budget, bid or ad set copy change on Meta
(QA M14). Called by Marketing Guru in the turn the owner's approval starts (routers/chat.apply_proposal).

Order, first failure wins (nothing is written unless every step passes):
  1. find     the proposal by id, owner-scoped: kind apply_meta_change, Marketing Guru's, status approved
  2. claim    atomically mark it executing, so a repeat call or a second turn never writes twice
  3. re-read  each object live: it must still be the client's and its budget / bid unchanged since the
              proposal (a stale proposal is refused: propose again)
  4. guard    ai/agents/guardrails.check_guardrails with the stock (Marketing Guru) agent: the acting-agent
              claim, the "budgets" permission, max_budget_change_pct, protected tags; for an ad set budget
              also check_adset_contents_live (live ad names, taught exceptions)
  5. write    services/meta_buyer, then record it on the proposal (proposals.record + `executed`) and in the
              activity feed

The change always comes from the stored proposal, never from the model's arguments.
"""

from __future__ import annotations

import logging
from datetime import datetime

from ai.suggestions.contracts import (ACTION_BID_STRATEGY, ACTION_BUDGET_CHANGE, ACTION_DUPLICATE_ADSET,
                                      ACTION_SHIFT_BUDGET)
from ai.team import proposals as team_proposals
from services import meta_buyer as mb

logger = logging.getLogger(__name__)

KIND = "apply_meta_change"
OP = {ACTION_BUDGET_CHANGE: "meta_budget_changed", ACTION_SHIFT_BUDGET: "meta_budget_shifted",
      ACTION_BID_STRATEGY: "meta_bid_changed", ACTION_DUPLICATE_ADSET: "meta_adset_copied"}


def _fail(error: str, **kw) -> dict:
    return {"ok": False, "error": error, **kw}


async def _claim(db, user_id: str, pid: str) -> bool:
    now = datetime.utcnow()
    for coll, _ in team_proposals._collections():
        res = await db[coll].update_one(
            {"user_id": user_id, "proposals": {"$elemMatch": {"id": pid, "status": team_proposals.APPROVED,
                                                               "executing_at": {"$exists": False}}}},
            {"$set": {"proposals.$.executing_at": now}})
        if res.modified_count:
            return True
    return False


async def _release(db, user_id: str, pid: str, reason: dict) -> None:
    for coll, _ in team_proposals._collections():
        res = await db[coll].update_one({"user_id": user_id, "proposals.id": pid},
                                        {"$unset": {"proposals.$.executing_at": ""},
                                         "$set": {"proposals.$.blocked_reason": reason}})
        if res.matched_count:
            return


async def clear_block(db, user_id: str, pid: str) -> None:
    """Drop a stored refusal: the change went through (a retry), or the card was just approved and its
    "Change budgets is off" notice was about the pending card (apply sets a new one if it is refused)."""
    for coll, _ in team_proposals._collections():
        res = await db[coll].update_one({"user_id": user_id, "proposals.id": pid},
                                        {"$unset": {"proposals.$.blocked_reason": ""}})
        if res.matched_count:
            return


def _targets(change: dict) -> list[dict]:
    otype = change.get("level") or "adset"
    if change.get("type") == ACTION_SHIFT_BUDGET:
        return [{"object_id": m["object_id"], "object_type": otype, "name": m.get("name")} for m in change["moves"]]
    return [{"object_id": change["object_id"], "object_type": otype, "name": change.get("name")}]


def _moves(change: dict) -> list[dict]:
    if change.get("type") == ACTION_SHIFT_BUDGET:
        return change["moves"]
    if change.get("type") == ACTION_BUDGET_CHANGE:
        return [{"object_id": change["object_id"], "before": change["before"], "after": change["after"]}]
    return []


async def _still_as_proposed(token, change: dict, act: str, cur) -> str | None:
    """None when every object is still the client's and unchanged since the proposal; else why not."""
    level = change.get("level") or "adset"
    if change["type"] == ACTION_DUPLICATE_ADSET:
        objs = [(change["object_id"], None)]
    elif change["type"] == ACTION_BID_STRATEGY:
        objs = [(change["object_id"], change["before"])]
    elif change["type"] == ACTION_SHIFT_BUDGET:
        objs = [(m["object_id"], m["before"]) for m in change["moves"]]
    else:
        objs = [(change["object_id"], change["before"])]
    for oid, before in objs:
        try:
            obj = await mb.read_object(token, oid, level)
        except mb.MetaError as e:
            return f"Couldn't read it from Meta, so nothing was changed: {e.message}"
        if str(obj.get("account_id") or "").replace("act_", "") != act.replace("act_", ""):
            return "That object is no longer on this client's ad account."
        if change["type"] == ACTION_BID_STRATEGY:
            now = {"bid_strategy": obj.get("bid_strategy"), "bid_amount": mb.to_major(obj.get("bid_amount"), cur)}
            if now != before:
                return "Its bid strategy changed since the proposal. Nothing was changed: propose it again."
        elif before is not None:
            key = "lifetime_budget" if change.get("budget_type") == "lifetime" else "daily_budget"
            if mb.to_major(obj.get(key), cur) != before:
                return ("Its budget changed since the proposal (now "
                        f"{mb.to_major(obj.get(key), cur)}). Nothing was changed: propose it again.")
    return None


async def _guard(db, mongo_client, user_id: str, proposal: dict, change: dict) -> dict | None:
    from ai.agents.guardrails import check_adset_contents_live, check_guardrails
    from ai.agents.store import AGENTS, TYPE_STOCK, list_memory
    agent = await db[AGENTS].find_one({"user_id": user_id, "type": TYPE_STOCK})
    if agent is None:
        return {"code": "no_agent", "message": "Marketing Guru's agent is not set up, so it can't change Meta."}
    doc = {"user_id": user_id, "client_group_id": proposal.get("client_group_id"), "title": proposal.get("title"),
           "agent": "media_buying:chat", "action": {"type": change["type"], "targets": _targets(change),
                                                    "params": {"budget_moves": _moves(change)}}}
    g = await check_guardrails(db, agent, doc, now_utc=datetime.utcnow())
    if g.ok and change["type"] in (ACTION_BUDGET_CHANGE, ACTION_SHIFT_BUDGET) and change.get("level") == "adset":
        g = await check_adset_contents_live(db, mongo_client, agent, doc, now_utc=datetime.utcnow(),
                                            memories=await list_memory(db, agent["_id"], active_only=True))
    return None if g.ok else {"code": g.reason, "message": g.message, "agent_id": agent["_id"]}


async def _write(token, change: dict, cur) -> dict:
    t = change["type"]
    if t == ACTION_BUDGET_CHANGE:
        minor = mb.to_minor(change["after"], cur)
        if change.get("budget_type") == "lifetime":
            await mb.set_budget(token, change["object_id"], lifetime_minor=minor)
        else:
            await mb.set_budget(token, change["object_id"], daily_minor=minor)
        return {"changed": [change["object_id"]]}
    if t == ACTION_SHIFT_BUDGET:
        done = []
        # The cut first: if the raise then fails, total spend went down, never up.
        for m in change["moves"]:
            try:
                await mb.set_budget(token, m["object_id"], daily_minor=mb.to_minor(m["after"], cur))
            except mb.MetaError as e:
                return {"changed": done, "failed": {"object_id": m["object_id"], "error": e.message}}
            done.append(m["object_id"])
        return {"changed": done}
    if t == ACTION_BID_STRATEGY:
        after = change["after"]
        amount = mb.to_minor(after["bid_amount"], cur) if after.get("bid_amount") else None
        await mb.set_bid(token, change["object_id"], after["bid_strategy"], amount)
        return {"changed": [change["object_id"]]}
    if t == ACTION_DUPLICATE_ADSET:
        res = await mb.copy_adset(token, change["object_id"], deep_copy=bool(change.get("deep_copy", True)))
        return {"changed": [change["object_id"]], "copied_adset_id": res.get("copied_adset_id"),
                "copied_objects": len(res.get("ad_object_ids") or [])}
    raise ValueError(f"unknown change type {t}")


async def apply_meta_change(db, user_id, mongo_client=None, proposal_id=None, **_):
    pid = str(proposal_id or "").strip()
    if not pid:
        return _fail("Pass the approved proposal's proposal_id.")
    found = await team_proposals.find(db, user_id, pid)
    if found is None:
        return _fail("No such proposal.")
    proposal = found[2]
    if proposal.get("kind") != KIND or proposal.get("agent") != "media_buyer":
        return _fail("That proposal is not a Meta change of Marketing Guru's.")
    if proposal.get("status") != team_proposals.APPROVED:
        return _fail("The owner has not approved this proposal, so nothing was changed. Never make a Meta change "
                     "without an approved card: propose it and wait.")
    if proposal.get("executed"):
        return {"ok": True, "outcome": "already", "executed": proposal["executed"]}
    payload = proposal.get("payload") or {}
    change = payload.get("change") or {}
    if change.get("type") not in OP:
        return _fail("The proposal has no change Birdy knows how to make.")
    if not await _claim(db, user_id, pid):
        return _fail("This change is already being made (or was made).", outcome="already")
    mongo_client = mongo_client or db.client
    try:
        token = await mb.token_for(mongo_client, user_id)
        cur = change.get("currency")
        why = await _still_as_proposed(token, change, payload.get("ad_account_id") or "", cur)
        if why:
            await _release(db, user_id, pid, {"code": "stale", "message": why})
            return _fail(why, outcome="refused")
        blocked = await _guard(db, mongo_client, user_id, proposal, change)
        if blocked:
            await _release(db, user_id, pid, blocked)
            return _fail(blocked["message"], outcome="blocked", blocked_reason=blocked)
        res = await _write(token, change, cur)
    except mb.MetaError as e:
        await _release(db, user_id, pid, {"code": "meta_error", "message": e.message})
        return _fail(f"Meta refused it: {e.message}", outcome="failed")
    except BaseException:
        await _release(db, user_id, pid, {"code": "error", "message": "Failed before the change was confirmed."})
        raise
    executed = {"at": datetime.utcnow(), "type": change["type"], **res}
    await team_proposals.set_fields(db, user_id, pid, {"executed": executed})
    await clear_block(db, user_id, pid)
    team_proposals.record({"op": OP[change["type"]], "proposal_id": pid, "change": change, **res})
    try:
        from ai.suggestions import store
        await store.log_activity(db, user_id, actor=store.ACTOR_USER, kind=store.KIND_ACTION_APPLIED,
                                 title=proposal.get("title") or "Meta change", client_group_id=proposal.get("client_group_id"),
                                 ref_id=pid, label="Approved by you", source="chat",
                                 applied_action_type=change["type"],
                                 note=None if not res.get("failed") else f"Partly done: {res['failed']['error']}")
    except Exception:
        logger.warning("apply_meta_change: activity log failed for %s", pid, exc_info=True)
    if res.get("failed"):
        return {"ok": False, "outcome": "partial", "executed": executed,
                "error": f"Only part went through: {res['failed']['error']}. Tell the owner exactly what changed."}
    return {"ok": True, "outcome": "applied", "executed": executed,
            "note": "Done on Meta. Say exactly what changed, with the before and after."}
