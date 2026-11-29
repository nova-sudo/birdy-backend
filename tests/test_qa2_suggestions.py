"""QA round 2: D4 (a stale card contradicting the data) and D9 (CPL-rise cards with no money on them)."""

from datetime import date, datetime, timedelta

from ai.agents import store as agent_store
from ai.agents.defaults import DEFAULT_PARAMS
from ai.agents.evaluators import flag_declining
from ai.agents.snapshot import AdDay, ClientCtx
from ai.suggestions import store, views

U = "owner@example.com"


async def _sug(db, sid, agent_id, severity="MEDIUM", spend=None, created=0):
    await db[store.SUGGESTIONS].insert_one({
        "_id": sid, "id": sid, "user_id": U, "status": store.STATUS_OPEN, "agent_id": agent_id,
        "agent": "media_buying:flag_declining", "severity": severity, "title": sid,
        "evidence": {"spend_now": spend} if spend is not None else {},
        "created_at": datetime(2026, 11, 1) + timedelta(days=created)})


async def test_d4_items_of_a_deleted_agent_are_not_listed(mock_db):
    await mock_db[agent_store.AGENTS].insert_one({"_id": "live", "user_id": U, "status": "active"})
    await _sug(mock_db, "fake-it-112pct", "gone")      # Fake it's card from 9 Nov, its agent deleted since
    await _sug(mock_db, "current", "live")
    await _sug(mock_db, "legacy", None)                 # weekly-pass items have no agent: kept
    ids = {d["_id"] for d in await views.list_open(mock_db, U)}
    assert ids == {"current", "legacy"}


async def test_d4_deleting_an_agent_resolves_its_open_items(mock_db):
    await mock_db[agent_store.AGENTS].insert_one({"_id": "draft", "user_id": U, "status": "draft"})
    await _sug(mock_db, "s1", "draft")
    assert await agent_store.delete_draft_agent(mock_db, U, "draft") is True
    doc = await mock_db[store.SUGGESTIONS].find_one({"_id": "s1"})
    assert doc["status"] == store.STATUS_RESOLVED and doc["resolved_reason"] == "agent_deleted"


def test_d9_cpl_rise_card_carries_the_spend_at_stake():
    as_of = date(2026, 11, 29)
    rows = [AdDay("a", "s", "c1", "Ad", as_of - timedelta(days=o), 10.0, 1, "Camp") for o in range(8, 15)]
    rows += [AdDay("a", "s", "c1", "Ad", as_of - timedelta(days=o), 20.0, 1, "Camp") for o in range(1, 8)]
    rule = {"_id": "r", "kind": "flag_declining", "params": DEFAULT_PARAMS["flag_declining"]}
    [f] = flag_declining.evaluate(rule, ClientCtx("g", "Fake it", "£", 9.0), {"a": rows}, {}, {}, as_of)
    assert f.evidence.raw["spend_at_stake"] == 140.0
    assert any(s.label == "Spent (7d)" and s.value == "£140" for s in f.evidence.stats)
    assert "22 Nov–28 Nov vs 15 Nov–21 Nov" in f.description


async def test_d9_open_items_come_most_severe_then_most_money_first(mock_db):
    await _sug(mock_db, "small", None, spend=20.0, created=3)
    await _sug(mock_db, "big", None, spend=140.0, created=1)
    await _sug(mock_db, "high", None, severity="HIGH", spend=5.0, created=0)
    docs = await views.list_open(mock_db, U)
    assert [d["_id"] for d in docs] == ["high", "big", "small"]
    assert views.suggestion_to_api(docs[1])["spend_at_stake"] == 140.0
