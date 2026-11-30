"""
QA 2026-11-29 — finding clients and write safety (O1, O5, O14, O20).

O1: get_client_groups returned every client with its free-text notes, over the
8 KB budget, so clients past ~20 alphabetically were lost; delegation needed an
exact id. Notes are gone, `query` finds a client by name, and an ask accepts a name.
O5: create_custom_metric / create_alert saved immediately, even after "just
propose it". In an agent chat they are proposals on the existing card, created on
approval with no agent run; elsewhere they are two steps with a server code.
O14: an alert proposed with period last_7d (unknown to the evaluator) targeting a
truncated list. Periods are mapped; empty targets mean every active client, stated.
O20: new alert and metric ids carried the owner's email.
"""

import json

import pytest
from fastapi.testclient import TestClient

from ai.config import MAX_RESULT_CHARS
from ai.mcp import alert_mcp, custom_metrics_mcp
from ai.team import delegation
from ai.team import route as rt
from ai.tools import alert_tools, custom_metrics_tools, group_tools
from ai.tools.result_shaping import serialize_with_truncation
from test_agent_team import G1, G2, U, TeamProvider, _use, api, chat, groups, registry, say  # noqa: F401
from test_agent_pinning import mcp  # noqa: F401
from test_report_owner import _tool_call  # noqa: F401


# ── O1 ──────────────────────────────────────────────────────────────────────

async def _many_clients(db, n=49):
    names = [f"Client {i:02d} Studio" for i in range(n - 2)] + ["Lizzie Jayne Aesthetics", "Palm Peach Beauty"]
    await db["client_groups"].insert_many([
        {"user_id": U, "id": f"g{i}", "name": name, "notes": "Long free-text notes. " * 40}
        for i, name in enumerate(names)])


async def test_client_list_has_no_notes_and_fits(mock_db):
    await _many_clients(mock_db)
    out = await group_tools.get_client_groups(mock_db, U)
    assert out["total"] == 49 and all("notes" not in g for g in out["client_groups"])
    text = serialize_with_truncation(out)
    assert len(text) < MAX_RESULT_CHARS and "Palm Peach Beauty" in text


@pytest.mark.parametrize("query, name", [
    ("lizzie jayne", "Lizzie Jayne Aesthetics"),
    ("Lizzie Jayne's", "Lizzie Jayne Aesthetics"),
    ("lizzy", "Lizzie Jayne Aesthetics"),
    ("PALM PEACH", "Palm Peach Beauty"),
])
async def test_query_finds_a_client_by_name(mock_db, query, name):
    await _many_clients(mock_db)
    out = await group_tools.get_client_groups(mock_db, U, query=query)
    assert [g["name"] for g in out["client_groups"]] == [name] and out["all_clients"] == 49


async def test_query_with_no_match_says_so(mock_db):
    await _many_clients(mock_db)
    out = await group_tools.get_client_groups(mock_db, U, query="zzz nothing")
    assert out["client_groups"] == [] and "49" in out["note"]


async def test_an_ask_accepts_a_client_name(mock_db, groups):
    frame = rt.new_turn("media_buyer")
    ok, gid, name, note = await delegation._resolve_client(mock_db, U, frame, "aura")
    assert (ok, gid, name) == (True, G1, "Aura")
    ok, *_ , note = await delegation._resolve_client(mock_db, U, frame, "nobody")
    assert ok is False and "query" in note


# ── O14 + O20: alerts ───────────────────────────────────────────────────────

async def _active(db):
    await db["client_groups"].insert_many([
        {"user_id": U, "id": G1, "name": "Aura"}, {"user_id": U, "id": G2, "name": "Beaulea"},
        {"user_id": U, "id": "g-old", "name": "Gone", "client_status": "Inactive"}])


async def test_alert_periods_are_mapped_and_all_clients_is_stated(mock_db):
    await _active(mock_db)
    out = await alert_tools.prepare_alert(mock_db, U, name="CPL", metric="cpl", operator="gt", value=7,
                                          period="last_7d")
    assert out["fields"]["condition"]["period"] == "week"
    assert out["preview"]["covers"].startswith("all 2 active clients")
    assert out["preview"]["period_note"] == "Saved as a weekly check (last 7 days)."   # plain words (QA4 D8)
    bad = await alert_tools.prepare_alert(mock_db, U, name="CPL", metric="cpl", operator="gt", value=7,
                                          period="fortnight")
    assert "Invalid period" in bad["error"]


async def test_alert_targets_must_be_active_clients(mock_db):
    await _active(mock_db)
    out = await alert_tools.prepare_alert(mock_db, U, name="CPL", metric="cpl", operator="gt", value=7,
                                          target_group_ids=[G1, "g-old", "g-typo"])
    assert "g-old" in out["error"] and "g-typo" in out["error"]


async def test_mcp_create_alert_is_two_steps_with_an_opaque_id(mock_db, set_current_user):
    set_current_user(U)
    await _active(mock_db)
    args = dict(name="Cloud Nine CPL", metric="cpl", operator="gt", value=7, period="week", target_group_ids=[G1])
    first = await alert_mcp.create_alert.fn(**args)
    assert first["needs_confirmation"] is True and first["preview"]["covers"] == "Aura"
    assert await mock_db["alerts"].count_documents({}) == 0
    assert "error" in await alert_mcp.create_alert.fn(**{**args, "value": 8}, confirm_code=first["confirm_code"])
    first = await alert_mcp.create_alert.fn(**args)
    made = await alert_mcp.create_alert.fn(**args, confirm_code=first["confirm_code"])
    assert made["success"] is True and U not in made["alert_id"] and "@" not in made["alert_id"]
    assert await mock_db["alerts"].count_documents({}) == 1


# ── O5 + O20: custom metrics ─────────────────────────────────────────────────

async def test_mcp_create_custom_metric_is_two_steps_with_an_opaque_id(mock_db, set_current_user):
    set_current_user(U)
    args = dict(name="CPL by client", formula_text="meta_spend / meta_leads", format_type="currency")
    first = await custom_metrics_mcp.create_custom_metric.fn(**args)
    assert first["needs_confirmation"] is True and first["preview"]["name"] == "CPL by client"
    assert await mock_db["users"].count_documents({"custom_metrics.0": {"$exists": True}}) == 0
    made = await custom_metrics_mcp.create_custom_metric.fn(**args, confirm_code=first["confirm_code"])
    metric_id = made["metric"]["id"]
    assert metric_id.startswith("custom_") and U not in metric_id and "@" not in metric_id


# ── O5: an agent chat proposes, the card creates ─────────────────────────────

ALERT_ARGS = {"name": "Aura CPL over 7", "metric": "cpl", "operator": "gt", "value": 7, "period": "last_7d"}
METRIC_ARGS = {"name": "CPL by Client", "formula_text": "meta_spend / meta_leads", "format_type": "currency"}


async def test_birdys_create_in_its_chat_is_a_proposal_not_a_save(mock_db, registry, mcp):
    await _active(mock_db)
    p = TeamProvider({"birdy": [_tool_call("create_alert", ALERT_ARGS), _tool_call("create_custom_metric", METRIC_ARGS),
                                say("Both are waiting for your approval.")]})
    out = await chat(p, registry, mock_db, agent="birdy", message="just propose it, don't apply")
    assert await mock_db["alerts"].count_documents({}) == 0
    assert await mock_db["users"].count_documents({"custom_metrics.0": {"$exists": True}}) == 0
    assert "create_alert" not in registry.seen and "create_custom_metric" not in registry.seen
    alert, metric = out["proposals"]
    assert alert["kind"] == "alert" and alert["agent"] == "birdy" and alert["status"] == "pending"
    assert "all 2 active clients" in alert["detail"] and "week" in alert["detail"]
    assert metric["kind"] == "custom_metric" and "meta_spend / meta_leads" in metric["detail"]
    told = [json.loads(m["content"]) for _, _, msgs in p.calls for m in msgs if m.get("role") == "tool"]
    assert all(t["proposed"] is True for t in told[:2])


async def test_a_refused_create_is_an_error_and_no_proposal(mock_db, registry, mcp):
    await _active(mock_db)
    p = TeamProvider({"birdy": [_tool_call("create_alert", {**ALERT_ARGS, "period": "fortnight"}), say("Fixing it.")]})
    out = await chat(p, registry, mock_db, agent="birdy")
    assert not out.get("proposals")


@pytest.fixture
def chat_api(api, monkeypatch, registry, mcp):
    chat_router, app = api

    def run(scripts):
        p = TeamProvider(scripts)
        _use(monkeypatch, chat_router, p, registry)
        return p, TestClient(app)
    return run


def test_approve_creates_the_alert_without_an_agent_run(chat_api, mock_db):
    p, client = chat_api({"birdy": [_tool_call("create_alert", ALERT_ARGS), say("Proposed.")]})
    prop = client.post("/api/chat", json={"message": "alert me", "agent": "birdy"}).json()["proposals"][0]
    n = len(p.calls)
    res = client.post(f"/api/chat/proposals/{prop['id']}/apply")
    assert res.status_code == 200 and len(p.calls) == n
    body = res.json()
    assert body["ok"] is True and body["applied"]["type"] == "alert" and "Created the alert" in body["reply"]
    assert client.post(f"/api/chat/proposals/{prop['id']}/apply").status_code == 404


def test_approve_creates_the_metric(chat_api, mock_db):
    p, client = chat_api({"birdy": [_tool_call("create_custom_metric", METRIC_ARGS), say("Proposed.")]})
    prop = client.post("/api/chat", json={"message": "a metric", "agent": "birdy"}).json()["proposals"][0]
    res = client.post(f"/api/chat/proposals/{prop['id']}/apply")
    assert res.status_code == 200 and res.json()["applied"]["metric_id"].startswith("custom_")


def test_decline_saves_nothing(chat_api, mock_db):
    _, client = chat_api({"birdy": [_tool_call("create_alert", ALERT_ARGS), say("Proposed.")]})
    prop = client.post("/api/chat", json={"message": "alert me", "agent": "birdy"}).json()["proposals"][0]
    assert client.post(f"/api/chat/proposals/{prop['id']}/dismiss").json()["status"] == "dismissed"
    assert client.post(f"/api/chat/proposals/{prop['id']}/apply").status_code == 404


async def test_apply_checks_again(mock_db):
    from services import settings_proposals as sp
    await _active(mock_db)
    prop = await sp.build(mock_db, U, "create_alert", {**ALERT_ARGS, "target_group_ids": [G1]}, proposed_by="birdy")
    await mock_db["client_groups"].update_one({"id": G1}, {"$set": {"client_status": "Inactive"}})
    with pytest.raises(sp.ProposalRefused):
        await sp.apply(mock_db, U, prop)
    assert await mock_db["alerts"].count_documents({}) == 0
