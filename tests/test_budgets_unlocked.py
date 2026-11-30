"""Marketing Guru's "Change budgets" permission, unlocked (QA round 5): off by default, the owner turns it on, and
then approving a budget card really changes the budget on Meta through ai/tools/buyer_apply.apply_meta_change.

End to end through the app's own routes: Marketing Guru proposes in its chat (POST /api/chat), the owner approves
the card (POST /api/chat/proposals/{id}/apply), Marketing Guru's apply turn calls apply_meta_change, and the write
reaches Meta. Meta is a fake (tests.test_qa_buyer.FakeMeta) or the sandbox Graph API (sandbox/meta_graph.py, with
every real request failing the test). Nothing here reaches the real Meta API or a real database."""

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from ai.suggestions import store as sug_store
from ai.team import buyer_proposals as bp
from ai.team import proposals as team_proposals
from ai.tools import buyer_apply
from ai.tools.buyer_tools import APPLY_TOOL
from services import meta_buyer as mb
from tests.test_agent_team import G1, TeamProvider, U, _use, api, call, isolate, registry, say  # noqa: F401
from tests.test_qa_buyer import ABO, AGENTS, _client, _stock, meta  # noqa: F401

LOCKED_TEXT = ("Budget changes are off for Marketing Guru. Turn on 'Change budgets' in its settings, or make this "
               "change yourself in Ads Manager.")


def _sync(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _with_apply(registry):
    """The real apply_meta_change, registered the way register_buyer_tools does."""
    registry.register(APPLY_TOOL, "apply", {"type": "object", "properties": {"proposal_id": {"type": "string"}},
                                            "required": ["proposal_id"]}, buyer_apply.apply_meta_change)
    return registry


@pytest.fixture
def no_adset_ads(monkeypatch):
    async def none(*a, **k):
        return []
    monkeypatch.setattr("ai.agents.meta_state.fetch_adset_ads", none)


def _propose_and_approve(api, monkeypatch, registry, *, apply=True, change=None):
    """Marketing Guru proposes a +20% daily budget on ad set s1 in its own chat, the owner approves the card, and
    Marketing Guru's apply turn calls apply_meta_change with that card's id. (card, approve response, provider)"""
    chat_router, app = api
    p = TeamProvider({"media_buyer": [call(bp.BUDGET, level="adset", object_id="s1", client=G1,
                                           why="CPL £4 vs £9 account", **(change or {"change_pct": 20})),
                                      say("Proposed: Winners 50 -> 60 GBP a day. Waiting for your approval.")]})
    _use(monkeypatch, chat_router, p, _with_apply(registry))
    client = TestClient(app)
    first = client.post("/api/chat", json={"message": "Scale Winners?", "agent": "media_buyer",
                                           "client_group_id": G1, "client_name": "Aura"}).json()
    [card] = first["proposals"]
    p.scripts["media_buyer"] = ([call(APPLY_TOOL, proposal_id=card["id"]), say("Done.")] if apply
                                else [say("Noted.")])
    r = client.post(f"/api/chat/proposals/{card['id']}/apply")
    assert r.status_code == 200, r.text
    return card, r.json(), p, client


# ── permission on: approving really changes the budget ────────────────────────

def test_on_approve_changes_the_budget_on_meta(api, monkeypatch, registry, mock_db, meta, no_adset_ads):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=True))
    meta.objects["s1"] = dict(ABO)                     # 5000 minor units = 50.00 GBP a day
    card, out, p, client = _propose_and_approve(api, monkeypatch, registry)

    # the card was an honest "Marketing Guru makes the change": no lock notice
    assert card["kind"] == "apply_meta_change" and "blocked_reason" not in card
    assert card["payload"]["change"] == {**card["payload"]["change"], "type": "budget_change", "object_id": "s1",
                                         "level": "adset", "before": 50.0, "after": 60.0, "currency": "GBP"}
    # the apply turn ran the real tool, which wrote the right object and amount, in minor units
    mb_turn = [c for c in p.calls if c[0] == "media_buyer"][-1]
    assert APPLY_TOOL in mb_turn[1]
    assert meta.posts == [("s1", {"daily_budget": "6000"})]
    assert out["reply"] == "Done." and out.get("blocked_reason") is None

    # recorded: executed on the proposal, the change journal, the activity feed
    stored = _sync(team_proposals.find(mock_db, U, card["id"]))[2]
    assert stored["status"] == "approved" and stored["executed"]["changed"] == ["s1"]
    assert stored["executed"]["type"] == "budget_change" and "blocked_reason" not in stored
    assert stored["applied"]["type"] == "changes"
    [rec] = stored["applied"]["changes"]
    assert rec["op"] == "meta_budget_changed" and rec["change"]["after"] == 60.0
    activity = _sync(mock_db[sug_store.ACTIVITY].find_one({"ref_id": card["id"]}))
    assert activity["kind"] == sug_store.KIND_ACTION_APPLIED and activity["applied_action_type"] == "budget_change"

    # no undo button: a live money change is reversed by a new proposal, and the card says how
    [listed] = client.get("/api/chat/proposals", params={"status": "approved"}).json()["proposals"]
    assert listed["id"] == card["id"] and listed["can_undo"] is False
    r = client.post(f"/api/chat/proposals/{card['id']}/undo")
    assert r.status_code == 409 and "propose the old budget back" in json.dumps(r.json())
    assert len(meta.posts) == 1


def test_a_card_made_while_off_goes_through_once_turned_on(api, monkeypatch, registry, mock_db, meta, no_adset_ads):
    """The card was made while Change budgets was off (it carries the lock notice); the owner switched it on, then
    approved: the change is made and the stale notice is gone from the card."""
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=False))
    meta.objects["s1"] = dict(ABO)
    chat_router, app = api
    p = TeamProvider({"media_buyer": [call(bp.BUDGET, level="adset", object_id="s1", client=G1, change_pct=20,
                                           why="CPL £4"), say("Proposed.")]})
    _use(monkeypatch, chat_router, p, _with_apply(registry))
    client = TestClient(app)
    [card] = client.post("/api/chat", json={"message": "Scale?", "agent": "media_buyer"}).json()["proposals"]
    assert card["blocked_reason"] == {"code": "budgets_locked", "message": LOCKED_TEXT}

    _sync(mock_db[AGENTS].update_one({"_id": "stock1"}, {"$set": {"permissions.budgets": True}}))
    # read again, the pending card no longer says it is off
    [pending] = client.get("/api/chat/proposals").json()["proposals"]
    assert "blocked_reason" not in pending
    p.scripts["media_buyer"] = [call(APPLY_TOOL, proposal_id=card["id"]), say("Done.")]
    out = client.post(f"/api/chat/proposals/{card['id']}/apply").json()
    assert meta.posts == [("s1", {"daily_budget": "6000"})] and out.get("blocked_reason") is None
    stored = _sync(team_proposals.find(mock_db, U, card["id"]))[2]
    assert "blocked_reason" not in stored and stored["executed"]["changed"] == ["s1"]


def test_on_but_the_agent_did_not_apply_drops_the_stale_notice(api, monkeypatch, registry, mock_db, meta):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=False))
    meta.objects["s1"] = dict(ABO)
    chat_router, app = api
    p = TeamProvider({"media_buyer": [call(bp.BUDGET, level="adset", object_id="s1", client=G1, change_pct=20,
                                           why="CPL £4"), say("Proposed.")]})
    _use(monkeypatch, chat_router, p, _with_apply(registry))
    client = TestClient(app)
    [card] = client.post("/api/chat", json={"message": "Scale?", "agent": "media_buyer"}).json()["proposals"]
    _sync(mock_db[AGENTS].update_one({"_id": "stock1"}, {"$set": {"permissions.budgets": True}}))
    p.scripts["media_buyer"] = [say("Checking first.")]
    out = client.post(f"/api/chat/proposals/{card['id']}/apply").json()
    assert out.get("blocked_reason") is None and not meta.posts
    assert "blocked_reason" not in _sync(team_proposals.find(mock_db, U, card["id"]))[2]


# ── permission off: still blocked, with the new wording ───────────────────────

def test_off_the_card_says_where_to_turn_it_on_and_approving_changes_nothing(api, monkeypatch, registry, mock_db,
                                                                              meta):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=False))
    meta.objects["s1"] = dict(ABO)
    card, out, p, client = _propose_and_approve(api, monkeypatch, registry)
    assert card["blocked_reason"] == {"code": "budgets_locked", "message": LOCKED_TEXT}
    # the agent was told the same, to say first in its reply
    assert "Change budgets" in bp.LOCKED_NOTE and "can't be switched on" not in bp.LOCKED_NOTE
    # approved anyway: the guardrail refuses, nothing is written, and the card says "Not made" with the reason
    assert not meta.posts
    assert out["blocked_reason"]["code"] == "no_permission"
    assert "Turn on 'Change budgets' in its settings" in out["blocked_reason"]["message"]
    assert set(out["blocked_reason"]) == {"code", "message"}           # no internal ids to the app
    stored = _sync(team_proposals.find(mock_db, U, card["id"]))[2]
    assert stored["status"] == "approved" and "executed" not in stored
    assert stored["blocked_reason"]["code"] == "no_permission"


def test_off_and_the_agent_only_talks_keeps_the_lock_on_the_card(api, monkeypatch, registry, mock_db, meta):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=False))
    meta.objects["s1"] = dict(ABO)
    card, out, _, _ = _propose_and_approve(api, monkeypatch, registry, apply=False)
    assert out["blocked_reason"] == {"code": "budgets_locked", "message": LOCKED_TEXT} and not meta.posts


# ── guardrails still hold when on, and Meta's refusal is a clear card error ──

def test_on_the_cap_still_holds_at_apply_time(api, monkeypatch, registry, mock_db, meta, no_adset_ads):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=True))
    meta.objects["s1"] = dict(ABO)
    # proposed at +40% under the default 50% cap, then the owner tightened it to 25%
    chat_router, app = api
    p = TeamProvider({"media_buyer": [call(bp.BUDGET, level="adset", object_id="s1", client=G1, change_pct=40,
                                           why="CPL £4"), say("Proposed.")]})
    _use(monkeypatch, chat_router, p, _with_apply(registry))
    client = TestClient(app)
    [card] = client.post("/api/chat", json={"message": "Scale?", "agent": "media_buyer"}).json()["proposals"]
    _sync(mock_db[AGENTS].update_one({"_id": "stock1"}, {"$set": {"guardrails.max_budget_change_pct": 25}}))
    p.scripts["media_buyer"] = [call(APPLY_TOOL, proposal_id=card["id"]), say("Blocked.")]
    out = client.post(f"/api/chat/proposals/{card['id']}/apply").json()
    assert not meta.posts and out["blocked_reason"]["code"] == "budget_cap" and "25%" in out["blocked_reason"]["message"]


def test_on_a_protected_tag_still_holds(api, monkeypatch, registry, mock_db, meta, no_adset_ads):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=True))
    meta.objects["s1"] = {**ABO, "name": "Evergreen winners"}           # "Evergreen" is protected by default
    _, out, _, _ = _propose_and_approve(api, monkeypatch, registry)
    assert not meta.posts and out["blocked_reason"]["code"] == "protected_tag"


def test_on_a_meta_refusal_is_a_card_error_not_a_success(api, monkeypatch, registry, mock_db, meta, no_adset_ads):
    _sync(_client(mock_db))
    _sync(_stock(mock_db, budgets=True))
    meta.objects["s1"] = dict(ABO)

    async def refuse(path, data, token):
        meta.posts.append((path, dict(data)))
        raise mb._error_from(httpx.Response(400, json={"error": {
            "code": 200, "message": "(#200) Requires ads_management permission to manage the object"}}))
    monkeypatch.setattr(mb, "graph_post", refuse)
    card, out, _, _ = _propose_and_approve(api, monkeypatch, registry)
    assert meta.posts == [("s1", {"daily_budget": "6000"})]          # tried once
    assert out["blocked_reason"]["code"] == "meta_error"
    assert "ads_management" in out["blocked_reason"]["message"]
    assert "Reconnect Meta" in out["blocked_reason"]["message"]
    stored = _sync(team_proposals.find(mock_db, U, card["id"]))[2]
    assert "executed" not in stored and "executing_at" not in stored   # free to retry once fixed
    assert stored["blocked_reason"]["code"] == "meta_error"


# ── currency: zero-decimal accounts are written in their base unit ────────────

async def test_zero_decimal_currency_is_not_multiplied_by_100(mock_db, meta, no_adset_ads):
    await _client(mock_db, ad_account_currency="JPY")
    await _stock(mock_db, budgets=True)
    meta.objects["s1"] = {**ABO, "daily_budget": "5000"}               # 5,000 JPY (offset 1)
    from tests.test_qa_buyer import _approve, _propose
    out, frame = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", change_pct=20)
    assert out["ok"] and frame.turn.proposals[-1]["payload"]["change"]["after"] == 6000.0
    pid = await _approve(mock_db, frame)
    done = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert done["outcome"] == "applied" and meta.posts == [("s1", {"daily_budget": "6000"})]


async def test_lifetime_budget_on_a_cbo_campaign(mock_db, meta):
    await _client(mock_db)
    await _stock(mock_db, budgets=True)
    meta.objects["c9"] = {"id": "c9", "name": "Launch", "account_id": "111", "lifetime_budget": "100000",
                          "daily_budget": None, "bid_strategy": "LOWEST_COST_WITHOUT_CAP"}
    from tests.test_qa_buyer import _approve, _propose
    out, frame = await _propose(mock_db, bp.BUDGET, level="campaign", object_id="c9", new_amount=1100)
    assert out["ok"], out
    pid = await _approve(mock_db, frame)
    done = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert done["outcome"] == "applied" and meta.posts == [("c9", {"lifetime_budget": "110000"})]


# ── the sandbox Graph API: the same write through Birdy's real HTTP code ──────

@pytest.fixture
def sandbox_meta(mock_db, monkeypatch):
    import sandbox
    sandbox.install()
    seen = []

    async def leak(self, request):
        seen.append(str(request.url))
        raise AssertionError(f"left the process: {request.url}")
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", leak)
    yield
    assert seen == [], f"requests left the process: {seen}"


async def test_sandbox_approved_budget_change_lands_in_the_sandbox(mock_db, mock_mongo_client, sandbox_meta,
                                                                    monkeypatch):
    from ai.agents.claims import CLAIMS
    from ai.agents.store import TYPE_STOCK
    from sandbox import make_credential, state
    from sandbox.world import world_for
    from tests.test_qa_buyer import _approve, _frame
    sbx = "tester@sandbox.birdy.test"
    tok = make_credential(sbx, "meta")
    await mock_db["users"].insert_one({"user_id": sbx, "email": sbx,
                                       "integrations": {"facebook": {"access_token": tok}}})
    w = world_for(sbx, overrides=await state.overrides(sbx))
    client = w.clients[1]
    adset = next(a for a in w.adsets(client) if a.daily_budget)
    await mock_db["client_groups"].insert_one({"user_id": sbx, "id": "g1", "name": client.name,
                                               "meta_ad_account_id": client.meta_ad_account_id,
                                               "ad_account_currency": "GBP"})
    await mock_db[AGENTS].insert_one({"_id": "stock1", "user_id": sbx, "type": TYPE_STOCK, "status": "active",
                                      "permissions": {"budgets": True}, "guardrails": {"protected_tags": []}})
    await mock_db[CLAIMS].insert_one({"user_id": sbx, "client_group_id": "g1", "agent_id": "stock1"})
    ctx = {"db": mock_db, "user_id": sbx, "mongo_client": mock_mongo_client}

    async def propose(**args):
        frame = _frame()
        out = json.loads(await bp.handle(bp.BUDGET, {"client": "g1", "why": "CPL", "level": "adset",
                                                     "object_id": adset.id, **args}, frame, ctx))
        return out, frame

    before = adset.daily_budget
    out, frame = await propose(change_pct=10)
    assert out["ok"], out
    change = frame.turn.proposals[-1]["payload"]["change"]
    assert change["before"] == before / 100 and "blocked_reason" not in frame.turn.proposals[-1]

    async def approve(frame):
        await mock_db["ai_conversation_log"].insert_one({"user_id": sbx, "role": "assistant",
                                                         "proposals": frame.turn.proposals})
        pid = frame.turn.proposals[-1]["id"]
        await team_proposals.claim(mock_db, sbx, pid, "pending", "approved")
        return pid
    pid = await approve(frame)
    done = await buyer_apply.apply_meta_change(mock_db, sbx, mongo_client=mock_mongo_client, proposal_id=pid)
    assert done["outcome"] == "applied", done
    after = world_for(sbx, overrides=await state.overrides(sbx)).find(adset.id).daily_budget
    assert after == mb.to_minor(change["after"], "GBP") == round(before * 1.1)

    # the sandbox, like Meta, refuses a daily budget under the minimum: a clear card error, nothing recorded
    out, frame = await propose(new_amount=0.5)
    if not out["ok"]:   # refused at proposal time (over the per-move cap): use a cap-free agent
        await mock_db[AGENTS].update_one({"_id": "stock1"}, {"$set": {"guardrails.max_budget_change_pct": None}})
        out, frame = await propose(new_amount=0.5)
    assert out["ok"], out
    pid = await approve(frame)
    failed = await buyer_apply.apply_meta_change(mock_db, sbx, mongo_client=mock_mongo_client, proposal_id=pid)
    assert failed["ok"] is False and failed["outcome"] == "failed" and failed["error"].startswith("Meta refused it:")
    stored = (await team_proposals.find(mock_db, sbx, pid))[2]
    assert stored["blocked_reason"]["code"] == "meta_error" and "executed" not in stored
    assert world_for(sbx, overrides=await state.overrides(sbx)).find(adset.id).daily_budget == after
