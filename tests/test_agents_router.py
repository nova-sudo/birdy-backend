import contextlib
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import routers.agents as agents_router
import routers.dashboard as dashboard_router
from ai.agents.defaults import DEFAULT_PARAMS
from ai.agents.store import create_agent, list_rules
from dependencies import get_current_user
from main import app
from agent_history_helpers import seed_history

U = "u1@example.com"
OTHER = "u2@example.com"


@pytest.fixture
def api(mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client

    monkeypatch.setattr(agents_router, "get_mongo_client", fake_client)
    monkeypatch.setattr(dashboard_router, "get_mongo_client", fake_client)
    state = {"user": U}
    app.dependency_overrides[get_current_user] = lambda: state["user"]
    client = TestClient(app)
    client.state = state
    yield client
    app.dependency_overrides.pop(get_current_user, None)


async def group(db, gid="g1", user=U, targets=None):
    doc = {"id": gid, "user_id": user, "name": gid}
    if targets is not None:
        doc["targets"] = targets
    await db["client_groups"].insert_one(doc)


def make_agent(api):
    r = api.post("/api/agents", json={"type": "custom", "name": "Rules"})
    assert r.status_code == 200, r.text
    return r.json()


def test_create_list_get(api):
    a = make_agent(api)
    assert a["id"] and "_id" not in a
    assert a["status"] == "draft" and a["permissions"]["budgets"] is False
    for k in ("last_run", "last_run_at", "scope", "guardrails", "client_caps", "training", "confidence"):
        assert k in a
    assert api.post("/api/agents", json={"type": "custom", "name": "Second"}).status_code == 200
    assert a["name"] == "Rules"
    assert a["id"] in [x["id"] for x in api.get("/api/agents").json()]
    assert api.get(f"/api/agents/{a['id']}").json()["id"] == a["id"]


@pytest.mark.parametrize("headers", [{}, {"Content-Type": "application/json"}])
def test_create_with_no_body_is_a_custom_agent(api, headers):
    """The old frontend posts nothing. It keeps working until the new one is deployed."""
    r = api.post("/api/agents", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["type"] == "custom" and r.json()["name"] == "Custom agent" and r.json()["status"] == "draft"


@pytest.mark.parametrize("body,status", [
    ({}, 400), ({"type": "custom"}, 400), ({"type": "custom", "name": "  "}, 400),
    ({"type": "custom", "name": "x" * 61}, 400), ({"type": "nope", "name": "x"}, 400)])
def test_create_with_a_body_is_still_validated(api, body, status):
    assert api.post("/api/agents", json=body).status_code == status


def test_a_name_cant_be_patched(api):
    """So AgentPatch has no name to check. If renaming is added, it needs the 1 to 60 check create has."""
    a = make_agent(api)
    assert api.patch(f"/api/agents/{a['id']}", json={"name": "New"}).status_code == 422
    assert api.get(f"/api/agents/{a['id']}").json()["name"] == "Rules"


def test_other_users_agent_404(api):
    a = make_agent(api)
    api.state["user"] = OTHER
    assert api.get("/api/agents").json() == []
    for method, path in [
        ("get", f"/api/agents/{a['id']}"),
        ("patch", f"/api/agents/{a['id']}"),
        ("get", f"/api/agents/{a['id']}/rules"),
        ("get", f"/api/agents/{a['id']}/work"),
        ("get", f"/api/agents/{a['id']}/memory"),
        ("delete", f"/api/agents/{a['id']}/memory/m1"),
        ("put", f"/api/agents/{a['id']}/client-targets/g1"),
    ]:
        kw = {"json": {}} if method in ("patch", "put") else {}
        assert getattr(api, method)(path, **kw).status_code == 404, path


async def test_patch_scope_and_foreign_group(api, mock_db):
    await group(mock_db, "g1")
    await group(mock_db, "gx", user=OTHER)
    a = make_agent(api)
    r = api.patch(f"/api/agents/{a['id']}", json={"scope": {"client_group_ids": ["g1"]}})
    assert r.status_code == 200
    assert r.json()["scope"]["client_group_ids"] == ["g1"]
    assert r.json()["scope"]["schedule"]["time"] == "07:00"


async def test_patch_rejects_foreign_client_group(api, mock_db):
    await group(mock_db, "gx", user=OTHER)
    a = make_agent(api)
    r = api.patch(f"/api/agents/{a['id']}", json={"scope": {"client_group_ids": ["gx"]}})
    assert r.status_code == 400


def test_patch_rejects_status_training_unknown(api):
    a = make_agent(api)
    for body in ({"status": "active"}, {"training": {}}, {"bogus": 1}):
        assert api.patch(f"/api/agents/{a['id']}", json=body).status_code == 422


async def test_budgets_off_by_default_and_the_owner_can_turn_them_on(api, mock_db):
    await group(mock_db, "g1")
    a = make_agent(api)
    assert a["permissions"]["budgets"] is False                         # off by default
    r = api.patch(f"/api/agents/{a['id']}", json={"permissions": {"budgets": True, "campaigns": True},
                                                 "guardrails": {"max_pauses_per_client_day": 5},
                                                 "client_caps": {"g1": 2}})
    assert r.status_code == 200
    p = r.json()["permissions"]
    assert p["budgets"] is True and p["campaigns"] is True              # the owner's switch sticks
    assert api.get(f"/api/agents/{a['id']}").json()["permissions"]["budgets"] is True
    # another permission saved later leaves it as it is; it goes off only when switched off
    assert api.patch(f"/api/agents/{a['id']}", json={"permissions": {"ads": False}}).json()["permissions"]["budgets"] is True
    assert api.patch(f"/api/agents/{a['id']}", json={"permissions": {"budgets": False}}).json()["permissions"]["budgets"] is False
    assert api.patch(f"/api/agents/{a['id']}", json={"permissions": {"budgets": "yes"}}).status_code == 400
    assert r.json()["guardrails"]["max_pauses_per_client_day"] == 5
    assert r.json()["guardrails"]["protect_last_live_ad"] is True
    assert r.json()["client_caps"] == {"g1": 2}


async def test_rules_list_and_patch(api, mock_db):
    await group(mock_db, "g1")
    a = make_agent(api)
    rules = api.get(f"/api/agents/{a['id']}/rules").json()
    assert len(rules) == 4 and all("id" in r and "_id" not in r for r in rules)
    pause = next(r for r in rules if r["kind"] == "pause_over_target")
    r = api.patch(f"/api/agents/{a['id']}/rules/{pause['id']}", json={
        "params": {"cpl_multiple": 2}, "client_overrides": {"g1": {"patience_spend": 30}},
        "mode": "flag", "enabled": False})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["params"]["cpl_multiple"] == 2 and b["params"]["patience_days"] == 3
    assert b["client_overrides"] == {"g1": {"patience_spend": 30}}
    assert b["mode"] == "flag" and b["enabled"] is False and b["version"] == 2
    assert api.patch(f"/api/agents/{a['id']}/rules/nope", json={"mode": "ask"}).status_code == 404


async def test_rule_patch_rejects_unknown_param(api, mock_db):
    await group(mock_db, "g1")
    a = make_agent(api)
    rid = api.get(f"/api/agents/{a['id']}/rules").json()[0]["id"]
    url = f"/api/agents/{a['id']}/rules/{rid}"
    assert api.patch(url, json={"params": {"nonsense": 1}}).status_code == 400
    kind = api.get(f"/api/agents/{a['id']}/rules").json()[0]["kind"]
    key = next(iter(DEFAULT_PARAMS[kind]))
    assert api.patch(url, json={"params": {key: -1}}).status_code == 400
    assert api.patch(url, json={"params": {key: "5"}}).status_code == 400
    assert api.patch(url, json={"client_overrides": {"g1": {"nonsense": 1}}}).status_code == 400
    assert api.patch(url, json={"client_overrides": {"g1": {key: -2}}}).status_code == 400
    await group(mock_db, "gx", user=OTHER)
    assert api.patch(url, json={"client_overrides": {"gx": {key: 1}}}).status_code == 400


def test_rule_patch_rejects_auto_mode(api):
    a = make_agent(api)
    rid = api.get(f"/api/agents/{a['id']}/rules").json()[0]["id"]
    url = f"/api/agents/{a['id']}/rules/{rid}"
    assert api.patch(url, json={"mode": "auto"}).status_code == 400
    assert api.patch(url, json={"mode": "weird"}).status_code == 400
    assert api.patch(url, json={"bogus": 1}).status_code == 422


async def test_client_target_merges(api, mock_db):
    await group(mock_db, "g1", targets={"cpa": 40, "monthly_wins": 12})
    await group(mock_db, "g2")
    a = make_agent(api)
    api.patch(f"/api/agents/{a['id']}", json={"scope": {"client_group_ids": ["g1"]}})
    r = api.put(f"/api/agents/{a['id']}/client-targets/g1", json={"cpl": 9.5})
    assert r.status_code == 200
    stored = (await mock_db["client_groups"].find_one({"id": "g1"}))["targets"]
    assert stored["cpl"] == 9.5 and stored["cpa"] == 40 and stored["monthly_wins"] == 12
    assert r.json()["targets"]["cpl"] == 9.5
    # An owned client outside the scope can still get a target (targets belong to
    # the client), and the scope is left alone. Unknown or foreign group -> 404.
    r2 = api.put(f"/api/agents/{a['id']}/client-targets/g2", json={"cpl": 1})
    assert r2.status_code == 200 and r2.json()["targets"]["cpl"] == 1
    assert api.get(f"/api/agents/{a['id']}").json()["scope"]["client_group_ids"] == ["g1"]
    assert api.put(f"/api/agents/{a['id']}/client-targets/zzz", json={"cpl": 1}).status_code == 404
    await group(mock_db, "gx", user=OTHER)
    assert api.put(f"/api/agents/{a['id']}/client-targets/gx", json={"cpl": 1}).status_code == 404
    # clearing
    api.put(f"/api/agents/{a['id']}/client-targets/g1", json={"cpl": None})
    stored = (await mock_db["client_groups"].find_one({"id": "g1"}))["targets"]
    assert "cpl" not in stored and stored["cpa"] == 40


async def test_work_open_and_auto_applied(api, mock_db):
    a = make_agent(api)
    now = datetime.utcnow()

    def sug(i, **kw):
        d = {"_id": i, "id": i, "user_id": U, "agent_id": a["id"], "status": "open",
             "created_at": now, "agent": "media_buying:pause_over_target",
             "rule_mode": "ask", "title": i}
        d.update(kw)
        return d

    await mock_db["ai_suggestions"].insert_many([
        sug("old", created_at=now - timedelta(hours=5)),
        sug("new"),
        sug("other_agent", agent_id="zzz"),
        sug("auto", status="applied", applied_at=now - timedelta(hours=2), decided_by={"actor": "birdy"}),
        sug("auto_old", status="applied", applied_at=now - timedelta(hours=30), decided_by={"actor": "birdy"}),
        sug("by_user", status="applied", applied_at=now, decided_by={"actor": "user"}),
    ])
    r = api.get(f"/api/agents/{a['id']}/work")
    assert r.status_code == 200
    j = r.json()
    assert [x["id"] for x in j["open"]] == ["new", "old"]
    assert [x["id"] for x in j["auto_applied"]] == ["auto"]
    assert j["open"][0]["rule_kind"] == "pause_over_target"
    assert j["open"][0]["rule_mode"] == "ask"


async def test_memory_list_and_delete(api, mock_db):
    from ai.agents.store import add_memory
    a = make_agent(api)
    m = await add_memory(mock_db, a["id"], text="x", kind="fact", source="note")
    r = api.get(f"/api/agents/{a['id']}/memory").json()
    assert [x["id"] for x in r] == [m["_id"]]
    assert api.delete(f"/api/agents/{a['id']}/memory/{m['_id']}").status_code == 200
    assert api.get(f"/api/agents/{a['id']}/memory").json() == []
    assert api.delete(f"/api/agents/{a['id']}/memory/{m['_id']}").status_code == 404


async def _suggestion(db, **kw):
    d = {"_id": "s1", "id": "s1", "user_id": U, "status": "open", "title": "Pause X",
         "client_name": "Aura", "client_group_id": "g1", "agent_id": "a1", "rule_id": "r1",
         "agent": "media_buying:pause_over_target", "created_at": datetime.utcnow()}
    d.update(kw)
    await db["ai_suggestions"].insert_one(d)


async def test_deny_records_reason_and_note(api, mock_db):
    await _suggestion(mock_db)
    r = api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "creative_stale", "note": "refresh soon"})
    # No action on this item, so nothing is learned (memory is None).
    assert r.status_code == 200 and r.json() == {"ok": True, "memory": None}
    assert (await mock_db["ai_suggestions"].find_one({"_id": "s1"}))["status"] == "dismissed"
    act = await mock_db["ai_activity"].find_one({"ref_id": "s1"})
    assert act["reason_code"] == "creative_stale" and act["note"] == "refresh soon"
    assert act["agent_id"] == "a1" and act["rule_id"] == "r1"


async def test_deny_rejects_unknown_reason(api, mock_db):
    await _suggestion(mock_db)
    r = api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "because"})
    assert r.status_code == 400
    assert (await mock_db["ai_suggestions"].find_one({"_id": "s1"}))["status"] == "open"


async def test_deny_other_users_suggestion_404(api, mock_db):
    await _suggestion(mock_db, user_id=OTHER)
    assert api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "other"}).status_code == 404


async def test_deny_busy_409(api, mock_db):
    await _suggestion(mock_db, applying_at=datetime.utcnow(), applying_token="t")
    assert api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "other"}).status_code == 409


async def test_suggestion_to_api_new_fields():
    out = dashboard_router._suggestion_to_api({
        "id": "s", "agent": "media_buying:revive_winner", "agent_id": "a", "rule_mode": "flag",
        "blocked_reason": {"code": "c", "message": "m"}, "auto_failed": True, "undone_at": None})
    assert out["rule_kind"] == "revive_winner" and out["agent_id"] == "a" and out["rule_mode"] == "flag"
    assert out["blocked_reason"]["code"] == "c" and out["auto_failed"] is True and out["undone_at"] is None
    assert dashboard_router._suggestion_to_api({"id": "x", "agent": "useless_ad_purger"})["rule_kind"] is None
    assert out["has_action"] is False
    assert out["applied_at"] is None
    assert dashboard_router._suggestion_to_api({"id": "y", "action": {"type": "pause_ads"}})["has_action"] is True


def test_schedule_validation_and_partial_merge(api):
    a = make_agent(api)
    url = f"/api/agents/{a['id']}"
    assert api.patch(url, json={"scope": {"schedule": {"tz": "Nope/Zone"}}}).status_code == 400
    assert api.patch(url, json={"scope": {"schedule": {"time": "7am"}}}).status_code == 400
    assert api.patch(url, json={"scope": {"schedule": {"time": "24:00"}}}).status_code == 400
    assert api.patch(url, json={"scope": {"schedule": "x"}}).status_code == 400
    assert api.patch(url, json={"scope": {"bogus": 1}}).status_code == 400
    r = api.patch(url, json={"scope": {"schedule": {"tz": "America/New_York"}}})
    assert r.status_code == 200
    assert r.json()["scope"]["schedule"] == {"time": "07:00", "tz": "America/New_York"}
    r = api.patch(url, json={"scope": {"schedule": {"time": "09:30"}}})
    assert r.json()["scope"]["schedule"] == {"time": "09:30", "tz": "America/New_York"}


async def test_client_caps_validated_and_negative_cpl_rejected(api, mock_db):
    await group(mock_db, "g1")
    a = make_agent(api)
    url = f"/api/agents/{a['id']}"
    assert api.patch(url, json={"client_caps": {"zzz": 2}}).status_code == 400
    assert api.patch(url, json={"client_caps": {"g1": -1}}).status_code == 400
    api.patch(url, json={"scope": {"client_group_ids": ["g1"]}})
    assert api.put(f"{url}/client-targets/g1", json={"cpl": -3}).status_code == 422


# --- final review I1 / I2: decisions on items that are no longer open ----------

async def test_deny_on_applied_item_is_409_and_stays_applied(api, mock_db):
    await _suggestion(mock_db, status="applied", action={"type": "pause_ads", "targets": [], "params": {}},
                      decided_by={"actor": "user", "source": "slack", "at": datetime.utcnow()})
    r = api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "other"})
    assert r.status_code == 409
    j = r.json()
    assert j["detail"] == "Already applied — undo it instead"
    assert j["outcome"] == "already" and j["status"] == "applied"
    assert j["decided_by"] == {"actor": "user", "source": "slack"}
    assert (await mock_db["ai_suggestions"].find_one({"_id": "s1"}))["status"] == "applied"
    assert await mock_db["ai_activity"].count_documents({"ref_id": "s1"}) == 0
    # Same for a plain dismiss.
    assert api.delete("/api/dashboard/suggestions/s1").status_code == 409
    assert (await mock_db["ai_suggestions"].find_one({"_id": "s1"}))["status"] == "applied"


async def test_repeat_dismiss_logs_once(api, mock_db):
    await _suggestion(mock_db)
    assert api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "other"}).status_code == 200
    assert api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "other"}).status_code == 200
    assert api.delete("/api/dashboard/suggestions/s1").status_code == 200
    assert await mock_db["ai_activity"].count_documents(
        {"ref_id": "s1", "kind": "suggestion_dismissed"}) == 1


async def test_approve_closed_item_is_409_closed(api, mock_db, monkeypatch):
    import ai.suggestions.actions as actions_mod
    writes = []

    async def no_write(*a, **kw):
        writes.append(a)
        return {"success": True}

    monkeypatch.setattr(actions_mod, "set_object_status", no_write)
    for status in ("resolved", "dismissed"):
        await mock_db["ai_suggestions"].delete_many({})
        await _suggestion(mock_db, status=status)
        r = api.post("/api/dashboard/suggestions/s1/apply")
        assert r.status_code == 409, status
        j = r.json()
        assert j["outcome"] == "closed" and j["status"] == status
        assert j["detail"] == "This item was already closed"
        assert (await mock_db["ai_suggestions"].find_one({"_id": "s1"}))["status"] == status
    assert writes == []


async def test_approve_applied_item_is_ok_already_with_status(api, mock_db):
    await _suggestion(mock_db, status="applied",
                      decided_by={"actor": "user", "source": "slack", "at": datetime.utcnow()})
    r = api.post("/api/dashboard/suggestions/s1/apply")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["outcome"] == "already" and j["status"] == "applied"
    assert j["decided_by"] == {"actor": "user", "source": "slack"}


# --- final review minors ---------------------------------------------------------

async def test_guardrail_values_validated(api, mock_db):
    a = make_agent(api)
    url = f"/api/agents/{a['id']}"
    for bad in ({"max_pauses_per_client_day": None}, {"max_pauses_per_client_day": "x"},
                {"max_pauses_per_client_day": 51}, {"max_pauses_per_client_day": True},
                {"protected_tags": "Evergreen"}, {"protected_tags": [""]}, {"protect_last_live_ad": "yes"}):
        assert api.patch(url, json={"guardrails": bad}).status_code == 400, bad
    ok = api.patch(url, json={"guardrails": {"max_pauses_per_client_day": 0, "protected_tags": ["Keep"]}})
    assert ok.status_code == 200 and ok.json()["guardrails"]["protected_tags"] == ["Keep"]


async def test_deny_note_length_capped(api, mock_db):
    await _suggestion(mock_db)
    r = api.post("/api/dashboard/suggestions/s1/deny", json={"reason_code": "other", "note": "x" * 2001})
    assert r.status_code == 422


async def test_delete_draft_agent_starts_over(api, mock_db):
    a = make_agent(api)
    for coll in ("agent_practice", "agent_memory", "agent_proposals", "agent_jobs", "agent_rule_versions"):
        await mock_db[coll].insert_one({"_id": f"{coll}-1", "agent_id": a["id"]})
    await mock_db["agent_practice"].insert_one({"_id": "keep", "agent_id": "someone-else"})

    api.state["user"] = OTHER
    assert api.delete(f"/api/agents/{a['id']}").status_code == 404
    api.state["user"] = U

    r = api.delete(f"/api/agents/{a['id']}")
    assert r.status_code == 200, r.text
    assert api.get("/api/agents").json() == []
    assert await mock_db["agent_rules"].count_documents({"agent_id": a["id"]}) == 0
    for coll in ("agent_practice", "agent_memory", "agent_proposals", "agent_jobs", "agent_rule_versions"):
        assert await mock_db[coll].count_documents({"agent_id": a["id"]}) == 0
    assert await mock_db["agent_practice"].count_documents({"_id": "keep"}) == 1

    b = make_agent(api)  # setup can begin again with a fresh agent
    assert b["id"] != a["id"] and b["status"] == "draft"


async def test_delete_refuses_an_active_agent(api, mock_db):
    a = make_agent(api)
    await mock_db["agents"].update_one({"_id": a["id"]}, {"$set": {"status": "active"}})
    r = api.delete(f"/api/agents/{a['id']}")
    assert r.status_code == 409
    assert api.get(f"/api/agents/{a['id']}").status_code == 200


async def test_history_endpoint_counts_and_errors(api, mock_db):
    for gid in ("g1", "g2", "g3"):
        await mock_db["client_groups"].insert_one(
            {"id": gid, "user_id": U, "name": f"Client {gid}", "meta_ad_account_id": f"act_{gid}"})
    await mock_db["client_groups"].insert_one({"id": "nometa", "user_id": U, "name": "No Meta"})
    await seed_history(mock_db, "g1")
    await seed_history(mock_db, "g2", status="error", error="no_access", oldest_done=None)
    agent = make_agent(api)
    r = api.patch(f"/api/agents/{agent['id']}", json={"scope": {"client_group_ids": ["g1", "g2", "nometa", "g3"]}})
    assert r.status_code == 200, r.text

    body = api.get(f"/api/agents/{agent['id']}/history").json()
    assert body == {"total": 3, "ready": 1, "clients": [
        {"client_group_id": "g1", "name": "Client g1", "status": "ready", "error": None},
        {"client_group_id": "g2", "name": "Client g2", "status": "error", "error": "no_access"},
        {"client_group_id": "g3", "name": "Client g3", "status": "pending", "error": None},
    ]}

    api.state["user"] = OTHER
    assert api.get(f"/api/agents/{agent['id']}/history").status_code == 404


async def test_history_endpoint_counts_a_topup_error_as_ready(api, mock_db):
    await mock_db["client_groups"].insert_one(
        {"id": "g1", "user_id": U, "name": "Acme", "meta_ad_account_id": "act_1"})
    await seed_history(mock_db, "g1", status="error", error="rate_limited", last_topup_at=datetime(2026, 10, 24))
    agent = make_agent(api)
    api.patch(f"/api/agents/{agent['id']}", json={"scope": {"client_group_ids": ["g1"]}})

    body = api.get(f"/api/agents/{agent['id']}/history").json()
    assert body["ready"] == 1
    assert body["clients"] == [{"client_group_id": "g1", "name": "Acme", "status": "ready", "error": "rate_limited"}]


# ---------------------------------------------------------------------------
# Setup steps and the per-agent Slack channel
# ---------------------------------------------------------------------------

def test_agent_api_has_all_steps(api):
    from ai.agents.store import STEP_KEYS
    a = make_agent(api)
    assert a["training"]["steps"] == {k: False for k in STEP_KEYS}
    assert a["description"] == "" and a["scope"]["slack_channel_id"] is None
    assert a["training"]["topics"]["pause"] is False  # the topics stay as they were


async def test_mark_step_rejects_unknown_key(mock_db):
    from ai.agents.store import mark_step
    agent = await create_agent(mock_db, U)
    await mark_step(mock_db, agent["_id"], "clients")
    saved = await mock_db.agents.find_one({"_id": agent["_id"]})
    assert saved["training"]["steps"] == {"clients": True}
    with pytest.raises(ValueError):
        await mark_step(mock_db, agent["_id"], "bogus")


async def test_patch_marks_steps(api, mock_db):
    await group(mock_db, "g1")
    a = make_agent(api)
    url = f"/api/agents/{a['id']}"
    r = api.patch(url, json={"scope": {"client_group_ids": []}})
    assert r.json()["training"]["steps"]["clients"] is False  # an empty scope isn't a choice yet
    r = api.patch(url, json={"scope": {"client_group_ids": ["g1"]}})
    assert r.json()["training"]["steps"]["clients"] is True
    assert r.json()["training"]["steps"]["permissions"] is False
    r = api.patch(url, json={"guardrails": {"max_pauses_per_client_day": 3}})
    assert r.json()["training"]["steps"]["permissions"] is True
    r = api.patch(url, json={"scope": {"schedule": {"time": "08:00"}}})
    steps = r.json()["training"]["steps"]
    assert steps["schedule"] is True and steps["slack"] is False and steps["purpose"] is False
    r = api.patch(url, json={"description": "Pauses ads over target"})
    assert r.status_code == 200 and r.json()["description"] == "Pauses ads over target"
    assert api.patch(url, json={"description": "x" * 281}).status_code == 400


async def test_patch_permissions_marks_permissions(api):
    a = make_agent(api)
    r = api.patch(f"/api/agents/{a['id']}", json={"permissions": {"campaigns": True}})
    assert r.json()["training"]["steps"]["permissions"] is True


async def test_patch_slack_channel(api, mock_db, monkeypatch):
    import services.slack_bot_service as sbs

    async def fake_has(db, user_id, channel_id):
        return user_id == U and channel_id == "C1"

    monkeypatch.setattr(sbs, "user_has_channel", fake_has)
    a = make_agent(api)
    url = f"/api/agents/{a['id']}"
    r = api.patch(url, json={"scope": {"slack_channel_id": "CX"}})
    assert r.status_code == 400
    assert api.get(url).json()["training"]["steps"]["slack"] is False
    r = api.patch(url, json={"scope": {"slack_channel_id": "C1"}})
    assert r.status_code == 200, r.text
    assert r.json()["scope"]["slack_channel_id"] == "C1"
    assert r.json()["training"]["steps"]["slack"] is True
    assert r.json()["scope"]["schedule"]["time"] == "07:00"  # the rest of the scope is kept
    r = api.patch(url, json={"scope": {"slack_channel_id": None}})  # back to the account's channel
    assert r.status_code == 200 and r.json()["scope"]["slack_channel_id"] is None
    assert api.patch(url, json={"scope": {"slack_channel_id": 5}}).status_code == 400


# ---------------------------------------------------------------------------
# Setup chat transcript (BirdyHub redesign, spec sections 3.3 and 5.1)
# ---------------------------------------------------------------------------

async def test_setup_chat_route_returns_latest_session(api, mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    a = make_agent(api)
    base = datetime(2026, 11, 3, 9)
    rows = [("s-old", "user", "earlier", 0, "agent_setup"), ("s-new", "user", "Pause ads that cost too much", 5, "agent_setup"),
            ("s-new", "assistant", "Here's the playbook.", 6, "agent_setup"),
            ("s-train", "user", "training chat", 9, "agent_training")]
    for sid, role, content, minute, page in rows:
        await db["ai_conversation_log"].insert_one({
            "user_id": U, "session_id": sid, "source": "birdy", "role": role, "content": content, "page": page,
            "agent_id": a["id"], "created_at": base + timedelta(minutes=minute),
            **({"agent_changes": [{"tool": "draft_playbook", "ui_block": "playbook"}]} if role == "assistant" else {})})
    r = api.get(f"/api/agents/{a['id']}/setup/chat")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["session_id"] == "s-new"
    assert [m["content"] for m in body["messages"]] == ["Pause ads that cost too much", "Here's the playbook."]
    assert body["messages"][1]["agent_changes"] == [{"tool": "draft_playbook", "ui_block": "playbook"}]


def test_setup_chat_route_empty_and_owner_checked(api):
    a = make_agent(api)
    assert api.get(f"/api/agents/{a['id']}/setup/chat").json() == {"session_id": None, "messages": []}
    api.state["user"] = OTHER
    assert api.get(f"/api/agents/{a['id']}/setup/chat").status_code == 404
