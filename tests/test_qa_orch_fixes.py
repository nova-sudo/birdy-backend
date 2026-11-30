"""
tests/test_qa_orch_fixes.py
---------------------------
The orchestration fixes from the agent QA of 2026-11-29 (briefs/2026-11-29-agent-qa-findings.md): the owner's
answer format and shared rules in every agent's prompt, the date line, explicit windows on asks, recent_changes,
the reply's true time on the route, chat titles and search, and an all-clients thread keeping its scope.
No model calls: prompts are built, tools run on the mock database.
"""

import contextlib
import json
from datetime import date, datetime, timedelta
from core.constants import agency_today

import pytest

import routers.chat as chat_router
from ai.conversation_log import log_message
from ai.orchestrator import names_client
from ai.prompts.answer_format import ANSWER_FORMAT
from ai.prompts.dates import date_line, week_windows
from ai.team import definitions as defs
from ai.team import delegation
from ai.team import recent_changes as rc
from ai.team import route as team_route

U = "owner@example.com"


# ── prompts ──────────────────────────────────────────────────────────────────

def test_the_mcp_server_and_the_agents_share_one_answer_format():
    from ai.mcp import voice
    assert ANSWER_FORMAT in voice.INSTRUCTIONS
    assert '"Act · <n>"' in ANSWER_FORMAT and "☐ <day> ·" in ANSWER_FORMAT and '"stopped"' in ANSWER_FORMAT
    # QA A1: no real-looking client or count in the format, the MCP text or the in-app addendum: gpt-4o copied
    # "☐ Today · check Cloud Nine's ad account" into real checklists.
    for text in (ANSWER_FORMAT, voice.INSTRUCTIONS, voice.STYLE_REMINDER, defs._ANSWER):
        assert "Cloud Nine" not in text and "Aura" not in text and "Act · 3" not in text


async def test_every_main_agent_gets_the_format_and_the_shared_rules(mock_db):
    for agent in defs.AGENT_KEYS:
        own = await defs.build_instructions(agent, mock_db, U, client_group_id=None, client_name=None, asked_by=None)
        assert ANSWER_FORMAT in own, agent
        for rule in ("Never substitute one metric for another", "A later stage can't cause an",
                     "1,000 impressions AND spend of at least 1.5x its target CPL", "Never state a status",
                     "unless a tool returned its proposal id", "at least as long as the client's close cycle",
                     "Check every target the client has", '"Which ads" is answered per ad'):
            assert rule in own, (agent, rule)
        # the general chat's headings rule would contradict the format: an agent run doesn't get it
        assert "Use `##` for main sections" not in own
        asked = await defs.build_instructions(agent, mock_db, U, client_group_id=None, client_name=None,
                                              asked_by="Birdy")
        assert ANSWER_FORMAT not in asked and "Never substitute one metric for another" in asked


def test_the_general_chat_keeps_its_formatting_rules():
    from ai.prompts.birdy import get_system_prompt
    full = get_system_prompt()
    assert "Use `##` for main sections" in full and "⟦g⟧" not in full


async def test_the_date_line_has_the_weekday_and_the_weeks(mock_db):
    line = date_line(date(2026, 11, 29))
    assert "Today is Sunday 2026-11-29" in line
    assert '"last week" is Mon 2026-11-16 to Sun 2026-11-22' in line
    assert '"this week" is Mon 2026-11-23 to Sun 2026-11-29' in line
    # on a Monday, "last Monday" is a week back, not today
    assert week_windows(date(2026, 11, 23))["last_monday"] == date(2026, 11, 16)
    text = await defs.build_instructions(defs.SALES_COACH, mock_db, U, client_group_id=None, client_name=None,
                                         asked_by=None)
    assert f"Today is {agency_today().strftime('%A')} {agency_today().isoformat()}" in text


def test_last_week_is_never_mapped_to_overlapping_presets():
    from ai.prompts.birdy import get_system_prompt
    for agent in (defs.BIRDY, defs.MEDIA_BUYER):
        text = get_system_prompt(defs.tool_names(agent, nested=False))
        assert "preset_a=`last_7d`, preset_b=`this_week_mon_today`" not in text
        assert "Last week is the previous Monday to Sunday" in text


async def test_out_of_scope_questions_get_a_clear_answer(mock_db):
    text = await defs.build_instructions(defs.BIRDY, mock_db, U, client_group_id="g1", client_name="Aura",
                                         asked_by=None)
    assert "this chat is about Aura only" in text and "never call it one" in text


def test_birdy_gets_the_mcp_tools_but_not_in_a_one_client_run():
    own = set(defs.tool_names(defs.BIRDY, nested=False))
    assert {"get_fired_alerts", "explain_alert", "get_budget_pacing", "get_suggestions", "refresh_client_data",
            "funnel", "compare_periods", "create_saved_view"} <= own
    assert "dashboard_propose_widget" not in own
    one = set(defs.tool_names(defs.BIRDY, nested=False, one_client=True))
    assert not one & {"get_fired_alerts", "explain_alert", "get_budget_pacing", "get_suggestions"}
    assert {"funnel", "refresh_client_data"} <= one
    assert "refresh_client_data" not in set(defs.tool_names(defs.BIRDY, nested=True))
    from ai.team.pinning import CLIENT_ARG_TOOLS
    assert {"funnel", "refresh_client_data", "refresh_status"} <= CLIENT_ARG_TOOLS


# ── asks carry their window ──────────────────────────────────────────────────

def test_an_ask_states_its_window():
    for tool in (delegation.ASK_MEDIA_BUYER, delegation.ASK_SALES_COACH, delegation.ASK_BIRDY):
        props = delegation._SCHEMAS[tool]["function"]["parameters"]["properties"]
        assert {"start_date", "end_date"} <= set(props)
    line, err = delegation.window_line("2026-11-16", "2026-11-22")
    assert not err and line.startswith("Window: Mon 2026-11-16 to Sun 2026-11-22 (7 days)")
    assert delegation.window_line(None, None) == ("", "")
    assert delegation.window_line("2026-11-16", None)[1]
    assert delegation.window_line("2026-11-31", "2026-12-01")[1]          # 31 November is not a day
    assert delegation.window_line("2026-11-22", "2026-11-16")[1]
    future = (agency_today() + timedelta(days=2)).isoformat()
    assert "future" in delegation.window_line(agency_today().isoformat(), future)[1]
    # the ask itself goes through the same checks (31 November is refused there too)
    assert delegation.ask_window({"start_date": "2026-11-31", "end_date": "2026-12-01"}, None)[1]


# ── recent_changes ───────────────────────────────────────────────────────────

async def test_recent_changes_lists_what_was_set_up_with_links(mock_db):
    now = datetime.utcnow()
    old = now - timedelta(days=30)
    await mock_db["alerts"].insert_many([
        {"id": "a1", "user_id": U, "name": "Aura CPL", "created_at": now, "target_group_ids": ["g1"],
         "target_group_names": ["Aura"], "status": "active"},
        {"id": "a0", "user_id": U, "name": "Old", "created_at": old, "target_group_ids": ["g1"]},
        {"id": "ax", "user_id": "someone@else.com", "name": "Not mine", "created_at": now},
    ])
    await mock_db["users"].insert_one({"user_id": U, "custom_metrics": [
        {"id": "m1", "name": "CPL by client", "created_at": now.isoformat()},
        {"id": "m0", "name": "Old metric", "created_at": old.isoformat()}]})
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "g1", "name": "Aura"})
    await mock_db["client_notes"].insert_one({"id": "n1", "user_id": U, "group_id": "g1", "body": "Paused for Xmas",
                                              "created_at": now, "source": "mcp"})
    await mock_db["slack_reports"].insert_one({"id": "r1", "user_id": U, "name": "Daily", "owner": "birdy",
                                               "created_at": now, "enabled": True})
    await mock_db["ai_conversation_log"].insert_one({
        "user_id": U, "session_id": "s1", "role": "assistant", "created_at": now, "content": "x",
        "proposals": [{"id": "p_1", "agent": "birdy", "title": "Alert on Aura", "kind": "create_alert",
                       "status": "pending", "proposed_by": "media_buyer", "client_group_id": "g1"}]})

    out = await rc.recent_changes(mock_db, U, days=7)
    kinds = {c["kind"]: c for c in out["changes"]}
    assert set(kinds) == {"alert", "custom_metric", "client_note", "slack_report", "proposal"}
    assert kinds["alert"]["name"] == "Aura CPL" and kinds["alert"]["link"].endswith("/alerts")
    assert kinds["client_note"]["link"].endswith("/clients/g1") and kinds["client_note"]["by"] == "an agent"
    assert kinds["proposal"]["status"] == "pending" and kinds["proposal"]["by"] == "Marketing Guru"
    assert all(c["name"] not in ("Old", "Old metric", "Not mine") for c in out["changes"])
    json.dumps(out)   # every value serialises

    # one client: only its own; agency-wide metrics and reports left out
    scoped = await rc.recent_changes(mock_db, U, days=7, client_group_id="g2")
    assert scoped["changes"] == []


async def test_recall_includes_recent_changes(mock_db):
    frame = team_route.new_turn(defs.BIRDY)
    out = json.loads(await delegation.handle(delegation.RECALL, {}, frame, {"db": mock_db, "user_id": U}))
    assert out["ok"] and "recent_changes" in out
    tools = {s["function"]["name"] for s in delegation.tool_schemas(frame, [])}
    assert {"recall_conversations", "recent_changes"} <= tools
    direct = json.loads(await delegation.handle(delegation.RECENT_CHANGES, {"days": 3}, frame,
                                                {"db": mock_db, "user_id": U}))
    assert direct["ok"] and direct["days"] == 3


# ── the route's true time ────────────────────────────────────────────────────

def test_the_finished_route_carries_the_true_time():
    route = {"status": "done", "seconds": 4.2, "steps": [{"agent": "birdy", "seconds": 4.2}, {"seconds": 2.0}]}
    out = team_route.with_true_time(route, 31.04)
    assert out["seconds"] == 31.0 and out["steps"][0]["seconds"] == 31.0 and out["steps"][1]["seconds"] == 2.0
    assert route["seconds"] == 4.2           # the original is not changed
    assert team_route.with_true_time(None, 3) is None


# ── titles and search ────────────────────────────────────────────────────────

@pytest.fixture
def chat_api(mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client

    monkeypatch.setattr(chat_router, "get_mongo_client", fake_client)
    return chat_router


async def _chat(db, sid, turns, start, **kw):
    for i, text in enumerate(turns):
        await log_message(db, user_id=U, session_id=sid, source="birdy",
                          role="user" if i % 2 == 0 else "assistant", content=text, **kw)
        await db["ai_conversation_log"].update_one({"session_id": sid, "content": text},
                                                   {"$set": {"created_at": start + timedelta(minutes=i)}})


def test_titles_skip_greetings_and_name_approvals():
    assert chat_router.chat_title(["hi", "Which client has the worst CPL?"]) == "Which client has the worst CPL?"
    assert chat_router.chat_title(["Hey!", "thanks"]) == "Hey!"
    assert chat_router.chat_title(["[UI_RESPONSE] {}", "hello there", "Aura leads?"]) == "Aura leads?"
    assert chat_router.chat_title([]) == "New Conversation"
    approval = chat_router.proposal_message({"title": "Alert on Aura CPL", "proposed_by": "media_buyer"})
    assert chat_router.chat_title([approval]) == "Approved: Alert on Aura CPL"
    assert "[APPROVED_PROPOSAL]" not in chat_router.chat_title([approval])


async def test_search_matches_titles_and_messages_with_a_snippet(chat_api, mock_db):
    base = datetime(2026, 11, 1, 9)
    await _chat(mock_db, "s1", ["Why did Aura's CPL rise?", "Spend went up."], base)
    await _chat(mock_db, "s2", ["hi", "Hello.", "How is Cloud Nine doing this week?",
                                "Cloud Nine spent £410 and the Lizzie Jayne account stopped on Tuesday."],
                base + timedelta(hours=1))
    await _chat(mock_db, "s3", ["Budget pacing?", "All on pace."], base + timedelta(hours=2))

    out = await chat_router.list_conversations(current_user=U, q="aura")
    assert [(c["session_id"], c["snippet"]) for c in out["conversations"]] == [("s1", None)]

    out = await chat_router.list_conversations(current_user=U, q="LIZZIE jayne")
    (hit,) = out["conversations"]
    assert hit["session_id"] == "s2" and hit["title"] == "How is Cloud Nine doing this week?"
    assert "Lizzie Jayne" in hit["snippet"] and len(hit["snippet"]) <= chat_router.SNIPPET_CHARS + 2

    # regex characters are matched as text
    assert (await chat_router.list_conversations(current_user=U, q="pacing?"))["conversations"][0]["session_id"] == "s3"
    assert (await chat_router.list_conversations(current_user=U, q=".*"))["conversations"] == []
    # the agent filter still applies, and no q means no snippet key
    assert (await chat_router.list_conversations(current_user=U, q="aura", agent="sales_coach"))["conversations"] == []
    assert "snippet" not in (await chat_router.list_conversations(current_user=U))["conversations"][0]


# ── an all-clients thread keeps its scope ────────────────────────────────────

def test_a_thread_is_scoped_only_when_the_owner_names_the_client():
    assert names_client("How is Aura doing?", "Aura Aesthetics")
    assert names_client("check cloud nine beauty", "Cloud Nine Beauty")
    assert names_client("look at g123", "Whatever", "g123")
    assert not names_client("Who is the biggest mover this week?", "Aura Aesthetics")
    assert not names_client("Which beauty clinic is worst?", "Cloud Nine Beauty")
    assert not names_client("", "Aura")
