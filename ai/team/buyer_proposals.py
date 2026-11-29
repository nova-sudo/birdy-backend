"""
ai/team/buyer_proposals.py
--------------------------
Marketing Guru's proposal-only Meta changes (QA M14). Each tool reads the object live, checks it belongs to
the client and that the change makes sense (CBO vs ABO, the agent's max_budget_change_pct), and stores ONE
pending proposal of kind `apply_meta_change` on the reply: the same approval card every other proposal
uses (ai/team/proposals.py, the app's ProposalCard). Nothing changes on Meta here.

  propose_budget_change    a campaign (CBO) or ad set (ABO) daily or lifetime budget, to an amount or by a %
  propose_shift_budget     move daily budget from one ad set / campaign to another of the same client
  propose_bid_strategy     a campaign's or ad set's bid strategy (and cap / cost-cap amount)
  propose_duplicate_adset  copy an ad set (with its ads), created PAUSED

On approval the owner's click hands the proposal to Marketing Guru's own chat (routers/chat.apply_proposal);
it calls `apply_meta_change(proposal_id)` (ai/tools/buyer_apply.py), which reads the change from the stored
proposal, re-checks Meta and the guardrails, and only then writes.
"""

from __future__ import annotations

import json
import logging
import uuid

from ai.suggestions.contracts import (ACTION_BID_STRATEGY, ACTION_BUDGET_CHANGE, ACTION_DUPLICATE_ADSET,
                                      ACTION_SHIFT_BUDGET)
from ai.team import definitions as defs
from ai.team import route as rt
from services import meta_buyer as mb

logger = logging.getLogger(__name__)

KIND = "apply_meta_change"
BUDGET = "propose_budget_change"
SHIFT = "propose_shift_budget"
BID = "propose_bid_strategy"
DUPLICATE = "propose_duplicate_adset"
TOOL_NAMES = frozenset({BUDGET, SHIFT, BID, DUPLICATE})
BID_CHOICES = ("LOWEST_COST_WITHOUT_CAP", "LOWEST_COST_WITH_BID_CAP", "COST_CAP")

_CLIENT = {"type": "string", "description": "The client's group id (ignored in a one-client conversation)."}
_WHY = {"type": "string", "description": "Why, with the figures behind it (window, spend, CPL, leads)."}


def _schema(name, description, props, required):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": {**props, "client": _CLIENT, "why": _WHY},
        "required": [*required, "why"]}}}


SCHEMAS = [
    _schema(BUDGET, "Propose a budget change for the owner to approve on a card. Nothing changes now. Use "
            "level campaign for a CBO campaign and adset for an ABO ad set (get_budgets says which). Give either "
            "new_amount (in the account currency) or change_pct (e.g. 20 or -15).",
            {"level": {"type": "string", "enum": ["campaign", "adset"]},
             "object_id": {"type": "string", "description": "The campaign or ad set id."},
             "new_amount": {"type": "number"}, "change_pct": {"type": "number"},
             "budget_type": {"type": "string", "enum": ["daily", "lifetime"],
                             "description": "Default: whichever budget it already has."}},
            ["level", "object_id"]),
    _schema(SHIFT, "Propose moving daily budget from one ad set (or CBO campaign) to another of the same client, "
            "for the owner to approve on a card. Nothing changes now. Both must have their own daily budget.",
            {"level": {"type": "string", "enum": ["campaign", "adset"]},
             "from_id": {"type": "string"}, "to_id": {"type": "string"},
             "amount": {"type": "number", "description": "Daily amount to move, in the account currency."}},
            ["level", "from_id", "to_id", "amount"]),
    _schema(BID, "Propose a bid strategy change for the owner to approve on a card. Nothing changes now. A cost cap "
            "or bid cap needs bid_amount (in the account currency).",
            {"level": {"type": "string", "enum": ["campaign", "adset"]},
             "object_id": {"type": "string"},
             "bid_strategy": {"type": "string", "enum": list(BID_CHOICES)},
             "bid_amount": {"type": "number"}},
            ["level", "object_id", "bid_strategy"]),
    _schema(DUPLICATE, "Propose copying an ad set (with its ads) for the owner to approve on a card. Nothing changes "
            "now; on approval the copy is created PAUSED, so it never spends until someone turns it on.",
            {"adset_id": {"type": "string"},
             "deep_copy": {"type": "boolean", "description": "Copy its ads too. Default true."}},
            ["adset_id"]),
]


def offered(frame) -> bool:
    """Marketing Guru itself, in its own chat or asked by Birdy. Not its sub-agents (their tools are the
    owner-approved list) and never a helper."""
    return not frame.helper and frame.agent == defs.MEDIA_BUYER


def schemas(frame) -> list[dict]:
    return list(SCHEMAS) if offered(frame) else []


def _result(ok: bool, **kw) -> str:
    return json.dumps({"ok": ok, **kw}, default=str)


def _money(v, cur) -> str:
    return f"{v:,.2f} {cur or ''}".strip()


async def _group(db, user_id, frame, client) -> dict | None:
    gid = frame.client_group_id or (str(client).strip() if client else None)
    if not gid or gid == "agency":
        return None
    rows = await mb.client_accounts(db, user_id, [gid])
    return rows[0] if rows else None


def _same_account(obj: dict, group: dict) -> bool:
    return str(obj.get("account_id") or "").replace("act_", "") == group["act"].replace("act_", "")


def _in_scope(obj: dict, group: dict, level: str) -> bool:
    ids = group.get("meta_campaign_ids")
    if ids is None:
        return True
    cid = obj.get("id") if level == "campaign" else (obj.get("campaign_id") or (obj.get("campaign") or {}).get("id"))
    return cid in ids


async def _stock_agent(db, user_id) -> dict | None:
    from ai.agents.store import AGENTS, TYPE_STOCK
    return await db[AGENTS].find_one({"user_id": user_id, "type": TYPE_STOCK})


async def _cap(db, user_id) -> float | None:
    from ai.agents.defaults import DEFAULT_GUARDRAILS
    agent = await _stock_agent(db, user_id) or {}
    cap = {**DEFAULT_GUARDRAILS, **(agent.get("guardrails") or {})}.get("max_budget_change_pct")
    return float(cap) if cap is not None else None


async def _read(token, object_id, level, group) -> tuple[dict | None, str | None]:
    try:
        obj = await mb.read_object(token, object_id, level)
    except mb.MetaError as e:
        return None, e.message
    if not _same_account(obj, group) or not _in_scope(obj, group, level):
        return None, f"That {level} is not one of {group.get('name')}'s."
    return obj, None


def _budget_of(obj: dict, cur, budget_type: str | None):
    daily, lifetime = mb.to_major(obj.get("daily_budget"), cur), mb.to_major(obj.get("lifetime_budget"), cur)
    kind = budget_type or ("daily" if daily else "lifetime" if lifetime else None)
    return kind, (daily if kind == "daily" else lifetime)


def _cbo_refusal(obj: dict, level: str, cur) -> str | None:
    if level != "adset":
        return None
    camp = obj.get("campaign") or {}
    if mb.to_major(camp.get("daily_budget"), cur) or mb.to_major(camp.get("lifetime_budget"), cur):
        return (f"This ad set is in a CBO campaign ('{camp.get('name')}', id {camp.get('id')}): its budget is the "
                "campaign's. Propose the change at level campaign.")
    return None


def _store(frame, *, title: str, detail: str, change: dict, group: dict) -> str:
    pid = "p_" + uuid.uuid4().hex[:12]
    payload = {"proposal_id": pid, "change": change, "client_group_id": group["id"],
               "ad_account_id": group["act"], "apply_with": f"apply_meta_change(proposal_id='{pid}')"}
    frame.turn.proposals.append({
        "id": pid, "agent": defs.MEDIA_BUYER, "title": rt.clip(title, 120), "detail": rt.clip(detail, 1000),
        "kind": KIND, "payload": payload, "status": "pending",
        "proposed_by": frame.agent, "client_group_id": group["id"],
    })
    frame.turn.changed()
    return _result(True, proposed=True, id=pid,
                   note=("Saved as a proposal with an approval card under your answer. Nothing has changed on Meta. "
                         "Say it is waiting for the owner's approval, and mention its id."))


async def handle(name: str, args: dict, frame, ctx: dict) -> str:
    if not offered(frame):
        return _result(False, error="Only Marketing Guru proposes Meta changes.")
    args = args or {}
    db, user_id = ctx["db"], ctx["user_id"]
    group = await _group(db, user_id, frame, args.get("client"))
    if group is None:
        return _result(False, error="Pass client: the client's group id (from get_client_groups) with a Meta ad account.")
    why = str(args.get("why") or "").strip()
    try:
        token = await mb.token_for(ctx.get("mongo_client") or db.client, user_id)
    except mb.MetaError as e:
        return _result(False, error=e.message)
    cur = group.get("currency")
    try:
        if name == BUDGET:
            return await _budget(frame, db, user_id, token, group, cur, args, why)
        if name == SHIFT:
            return await _shift(frame, db, user_id, token, group, cur, args, why)
        if name == BID:
            return await _bid(frame, token, group, cur, args, why)
        if name == DUPLICATE:
            return await _duplicate(frame, token, group, args, why)
    except (TypeError, ValueError) as e:
        return _result(False, error=f"Bad arguments: {e}")
    return _result(False, error="Unknown proposal tool.")


async def _budget(frame, db, user_id, token, group, cur, args, why) -> str:
    level = args.get("level")
    if level not in ("campaign", "adset"):
        return _result(False, error="level must be campaign or adset")
    obj, err = await _read(token, str(args.get("object_id") or ""), level, group)
    if err:
        return _result(False, error=err)
    refusal = _cbo_refusal(obj, level, cur)
    if refusal:
        return _result(False, error=refusal)
    kind, before = _budget_of(obj, cur, args.get("budget_type"))
    if not before:
        return _result(False, error=(f"This {level} has no {kind or 'own'} budget"
                                     + (" (its ad sets hold the budgets: ABO)." if level == "campaign" else ".")))
    if args.get("new_amount") is not None:
        after = round(float(args["new_amount"]), 2)
    elif args.get("change_pct") is not None:
        after = round(before * (1 + float(args["change_pct"]) / 100), 2)
    else:
        return _result(False, error="Give new_amount or change_pct.")
    if after <= 0 or after == before:
        return _result(False, error="The new budget must be above zero and different from the current one.")
    pct = (after - before) / before * 100
    cap = await _cap(db, user_id)
    if cap is not None and abs(pct) > cap + 1e-9:
        lo, hi = round(before * (1 - cap / 100), 2), round(before * (1 + cap / 100), 2)
        return _result(False, error=(f"That is {pct:+.0f}%; Marketing Guru's guardrail allows at most {cap:g}% per "
                                     f"change ({_money(lo, cur)} to {_money(hi, cur)}). Propose a smaller step."))
    change = {"type": ACTION_BUDGET_CHANGE, "level": level, "object_id": obj["id"], "name": obj.get("name"),
              "budget_type": kind, "before": before, "after": after, "currency": cur,
              "budget_level": "CBO" if level == "campaign" else "ABO"}
    title = f"{'Raise' if after > before else 'Lower'} {kind} budget of '{obj.get('name')}' to {_money(after, cur)}"
    detail = (f"{group.get('name')} · {change['budget_level']} {level} · {kind} budget {_money(before, cur)} → "
              f"{_money(after, cur)} ({pct:+.0f}%).\n{why}")
    return _store(frame, title=title, detail=detail, change=change, group=group)


async def _shift(frame, db, user_id, token, group, cur, args, why) -> str:
    level = args.get("level")
    if level not in ("campaign", "adset"):
        return _result(False, error="level must be campaign or adset")
    amount = round(float(args.get("amount") or 0), 2)
    if amount <= 0:
        return _result(False, error="amount must be above zero")
    src, err = await _read(token, str(args.get("from_id") or ""), level, group)
    if err:
        return _result(False, error=err)
    dst, err = await _read(token, str(args.get("to_id") or ""), level, group)
    if err:
        return _result(False, error=err)
    if src["id"] == dst["id"]:
        return _result(False, error="from_id and to_id are the same.")
    for o in (src, dst):
        refusal = _cbo_refusal(o, level, cur)
        if refusal:
            return _result(False, error=refusal)
    s_before, d_before = mb.to_major(src.get("daily_budget"), cur), mb.to_major(dst.get("daily_budget"), cur)
    if not s_before or not d_before:
        return _result(False, error="Both must have their own daily budget to shift between them.")
    s_after, d_after = round(s_before - amount, 2), round(d_before + amount, 2)
    if s_after <= 0:
        return _result(False, error=f"That would leave '{src.get('name')}' with no budget ({_money(s_before, cur)} now).")
    cap = await _cap(db, user_id)
    for before, after, o in ((s_before, s_after, src), (d_before, d_after, dst)):
        pct = abs(after - before) / before * 100
        if cap is not None and pct > cap + 1e-9:
            return _result(False, error=(f"That changes '{o.get('name')}' by {pct:.0f}%; the guardrail allows {cap:g}% "
                                         "per change. Move less."))
    change = {"type": ACTION_SHIFT_BUDGET, "level": level, "currency": cur, "amount": amount,
              "moves": [{"object_id": src["id"], "name": src.get("name"), "before": s_before, "after": s_after},
                        {"object_id": dst["id"], "name": dst.get("name"), "before": d_before, "after": d_after}]}
    title = f"Move {_money(amount, cur)}/day from '{src.get('name')}' to '{dst.get('name')}'"
    detail = (f"{group.get('name')} · daily budgets: '{src.get('name')}' {_money(s_before, cur)} → {_money(s_after, cur)}; "
              f"'{dst.get('name')}' {_money(d_before, cur)} → {_money(d_after, cur)}. Total unchanged.\n{why}")
    return _store(frame, title=title, detail=detail, change=change, group=group)


async def _bid(frame, token, group, cur, args, why) -> str:
    level, strategy = args.get("level"), args.get("bid_strategy")
    if level not in ("campaign", "adset"):
        return _result(False, error="level must be campaign or adset")
    if strategy not in BID_CHOICES:
        return _result(False, error=f"bid_strategy must be one of {list(BID_CHOICES)}")
    obj, err = await _read(token, str(args.get("object_id") or ""), level, group)
    if err:
        return _result(False, error=err)
    amount = args.get("bid_amount")
    if strategy in mb.NEEDS_BID_AMOUNT:
        if amount is None or float(amount) <= 0:
            return _result(False, error=f"{strategy} needs bid_amount (in {cur or 'the account currency'}).")
        amount = round(float(amount), 2)
    else:
        amount = None
    before = {"bid_strategy": obj.get("bid_strategy"), "bid_amount": mb.to_major(obj.get("bid_amount"), cur)}
    if before["bid_strategy"] == strategy and before["bid_amount"] == amount:
        return _result(False, error="That is already its bid strategy.")
    change = {"type": ACTION_BID_STRATEGY, "level": level, "object_id": obj["id"], "name": obj.get("name"),
              "currency": cur, "before": before, "after": {"bid_strategy": strategy, "bid_amount": amount}}
    label = strategy.replace("_", " ").lower() + (f" at {_money(amount, cur)}" if amount else "")
    title = f"Bid strategy of '{obj.get('name')}' to {label}"
    detail = (f"{group.get('name')} · {level} · {before['bid_strategy'] or 'unknown'} → {strategy}"
              + (f" ({_money(amount, cur)})" if amount else "") + f"\n{why}")
    return _store(frame, title=title, detail=detail, change=change, group=group)


async def _duplicate(frame, token, group, args, why) -> str:
    obj, err = await _read(token, str(args.get("adset_id") or ""), "adset", group)
    if err:
        return _result(False, error=err)
    deep = args.get("deep_copy") is not False
    change = {"type": ACTION_DUPLICATE_ADSET, "level": "adset", "object_id": obj["id"], "name": obj.get("name"),
              "deep_copy": deep, "status_option": "PAUSED"}
    title = f"Copy ad set '{obj.get('name')}'" + (" with its ads" if deep else "")
    detail = (f"{group.get('name')} · the copy is created PAUSED in the same campaign; it spends nothing until "
              f"someone turns it on.\n{why}")
    return _store(frame, title=title, detail=detail, change=change, group=group)
