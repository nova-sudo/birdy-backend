"""
Report flow v2: one card per Slack confirmation, the agent learns what happened on a card, and Agency Ops
brings another agent's report card back into its own chat. services/report_proposals.py,
ai/team/delegation.py, ai/team/proposals.py, ai/orchestrator.py, routers/chat.py, ai/mcp/alert_mcp.py,
ai/team/pinning.py. Mongomock, scripted providers and an in-process MCP hop only.
"""

import contextlib
import json
import types

import pytest
from fastapi.testclient import TestClient
from fastmcp.exceptions import ToolError

from ai import mcp_client
from ai.mcp import alert_mcp
from ai.mcp import slack_reports_mcp as t
from ai.team import definitions as defs
from ai.team import delegation
from ai.team import pinning
from ai.team import proposals as team_proposals
from services import report_proposals as rp
from services import slack_report_ops as ops
from services import slack_reports as sr
import credits
from test_agent_team import G1, U, TeamProvider, _use, api, call, chat, registry, say  # noqa: F401
from test_report_owner import ADS, CLIENT_LEVEL, _as, _tool_call  # noqa: F401

SCHEDULE = {"type": "schedule", "frequency": "daily", "time": "09:00"}
# What Marketing Guru's alert report shows: campaigns, so it is its report, not Birdy's.
CAMPAIGN_ALERT = {"frequency": "daily", "blocks": [
    {"type": "header", "text": {"type": "plain_text", "text": "{{event}}"}},
    {"type": "section", "text": {"type": "mrkdwn", "text": "{{alert_message}}\nCheck the campaigns over target."}}]}


class LiveProvider(TeamProvider):
    """A scripted provider whose steps may read the conversation so far (a callable gets the messages)."""

    async def chat_completion(self, messages, tools=None, **kw):
        from test_agent_team import role_of
        script = self.scripts.get(role_of(messages)) or []
        if script and callable(script[0]):
            script[0] = script[0](messages)
        return await super().chat_completion(messages, tools=tools, **kw)


def _tool_results(messages) -> list[dict]:
    out = []
    for m in messages:
        if m.get("role") == "tool":
            try:
                out.append(json.loads(m["content"]))
            except (TypeError, ValueError):
                out.append({"raw": m["content"]})
    return out


def _told(p, role) -> list[str]:
    return [m["content"] for r, _, msgs in p.calls if r == role for m in msgs if m.get("role") == "tool"]


def _last_told(p, role) -> str:
    """The newest tool result the agent saw (earlier turns' results are in its history too)."""
    return [m["content"] for m in [c for c in p.calls if c[0] == role][-1][2] if m.get("role") == "tool"][-1]


async def _slack(db, token=True):
    bot = {"team_id": "T1", "bot_user_id": "B1", "notify_channel_id": "C0BIRDY", "notify_channel_name": "birdy-ai"}
    if token:
        bot["bot_token_encrypted"] = "enc"
    await db["users"].update_one({"user_id": U}, {"$set": {"integrations.slack_bot": bot}}, upsert=True)


@pytest.fixture
def mcp_hop(monkeypatch):
    """The MCP hop an agent run makes, in process, with the real alert and Slack report tools."""
    tools = {n: getattr(t, n) for n in ("list_slack_reports", "create_slack_report", "update_slack_report",
                                        "send_test_slack_report")}
    tools.update({n: getattr(alert_mcp, n) for n in ("get_alerts", "create_alert")})
    from ai.mcp import stock_agent_mcp
    tools["send_test_agent_report"] = stock_agent_mcp.send_test_agent_report
    calls = []

    @contextlib.asynccontextmanager
    async def client_for(user_id, agent=None):
        yield types.SimpleNamespace(user_id=user_id, agent=agent)

    async def schemas(client, allowed):
        return [{"type": "function", "function": {"name": n, "description": tool.description,
                                                  "parameters": tool.parameters}}
                for n, tool in tools.items() if allowed is None or n in allowed]

    async def call_tool(client, name, args):
        calls.append((client.agent, name, args))
        _as(monkeypatch, client.agent)
        try:
            return json.dumps(await tools[name].fn(**args), default=str)
        except ToolError as e:
            return mcp_client.error_payload(name, str(e))

    async def no_eval(alert, mongo_client):
        return {"triggered": False, "message": "not triggered", "current_value": 3.1}

    monkeypatch.setattr(alert_mcp, "evaluate_alert", no_eval)
    monkeypatch.setattr("ai.orchestrator.mcp_client.needs_mcp", lambda allowed: True)
    monkeypatch.setattr("ai.orchestrator.mcp_client.mcp_client_for", client_for)
    monkeypatch.setattr("ai.orchestrator.mcp_client.get_mcp_schemas", schemas)
    monkeypatch.setattr("ai.orchestrator.mcp_client.call_mcp_tool", call_tool)
    credits._settings_cache["data"] = None
    yield calls
    credits._settings_cache["data"] = None


# ---------------------------------------------------------------------------
# C: the owner's failing chat, end to end, in Agency Ops' chat
# ---------------------------------------------------------------------------

def _alert_id(messages) -> str:
    return next(r["alert_id"] for r in _tool_results(messages) if r.get("alert_id"))


async def test_birdy_brings_marketing_gurus_alert_report_card_back_into_her_own_chat(mock_db, registry, mcp_hop):
    """Birdy proposes the CPL alert on a card (agent QA O5: nothing is saved before the owner approves it).
    Approving it tells her chat the alert's id and the next step; on her next turn her own report is refused
    (campaign level), she asks Marketing Guru with the alert id, and Guru's alert_fired report comes back as
    a card under Birdy's reply."""
    from services import settings_proposals
    await _slack(mock_db)
    asked = {}

    p1 = LiveProvider({"birdy": [
        _tool_call("create_alert", {"name": "CPL over £4", "metric": "cpl", "operator": "gt", "value": 4,
                                    "tracking_mode": "per_campaign", "notification_channels": ["in_app", "slack"]}),
        say("The alert is waiting for your approval on the card below.")]})
    first = await chat(p1, registry, mock_db, message="Alert me in Slack when CPL is over £4 for any campaign",
                       agent="birdy", session_id=None)
    [alert_card] = first["proposals"]
    assert alert_card["kind"] == "alert" and await mock_db["alerts"].count_documents({}) == 0

    # the owner approves the card (routers/chat.apply_proposal): created, and her chat is told how it went
    assert await team_proposals.claim(mock_db, U, alert_card["id"], team_proposals.PENDING, team_proposals.APPROVED)
    made = await settings_proposals.apply(mock_db, U, alert_card)
    await team_proposals.set_fields(mock_db, U, alert_card["id"], {"applied": made["applied"]})
    note = await settings_proposals.approved_note(mock_db, U, alert_card, made)
    assert await team_proposals.tell_chat(mock_db, U, alert_card["id"], note)
    alert_id = made["applied"]["alert_id"]
    assert (await mock_db["alerts"].find_one({"id": alert_id}))["tracking_mode"] == "per_campaign"
    # the next step, kept apart from what the owner sees (no raw trigger JSON)
    assert note.startswith("[UI_RESPONSE]") and alert_id in note and "never show them this" in note
    assert "in your next turn" in note

    def ask_guru(messages):
        asked["alert_id"] = alert_id
        return call("ask_media_buyer", client="agency", question=(
            f"Make a Slack report that posts when alert {alert_id} (CPL over £4 for any campaign) fires, "
            "naming the campaigns. Default channel."))

    def guru_proposes(messages):
        question = next(m["content"] for m in messages if m["role"] == "user")
        aid = question.split("alert ", 1)[1].split(" ", 1)[0]     # the id Birdy passed on
        return _tool_call("create_slack_report", {
            "name": "CPL alert", "template": CAMPAIGN_ALERT,
            "trigger": {"type": "event", "event": "alert_fired", "alert_id": aid}})

    p = LiveProvider({
        "birdy": [_tool_call("create_slack_report", {
                      "name": "CPL alert", "template": CAMPAIGN_ALERT,
                      "trigger": {"type": "event", "event": "alert_fired", "alert_id": alert_id}}),
                  ask_guru,
                  say("The alert is on; Marketing Guru's report card is below.")],
        "media_buyer": [call("get_alerts"), guru_proposes, say("Proposed the report.\nSUMMARY: alert report proposed")],
    })
    out = await chat(p, registry, mock_db, message="Approved. Post it to Slack.", agent="birdy",
                     session_id=first["session_id"])

    # her prompt knew the card's outcome
    assert any(f"approved: alert created, id {alert_id}" in m["content"]
               for _, _, msgs in p.calls for m in msgs if m.get("role") == "system")
    # Birdy's own create was refused (campaign level) and never sends the owner to another chat
    refused = next(c for c in _told(p, "birdy") if "Marketing Guru report" in c)
    assert "ask_media_buyer" in refused and "own chat" not in refused and "quickest" not in refused
    # Guru, asked, had the create tool itself (the trigger's shape is in its schema) and saw the alert
    assert "create_slack_report" in p.offered("media_buyer") and "get_alerts" in p.offered("media_buyer")
    guru_alerts = json.loads(_told(p, "media_buyer")[0])
    assert [a["id"] for a in guru_alerts["alerts"]] == [asked["alert_id"]]
    # the card: Guru's report, alert_fired on that alert, in Birdy's reply
    [card] = out["proposals"]
    assert card["kind"] == "slack_report" and card["agent"] == "media_buyer" and card["proposed_by"] == "media_buyer"
    assert card["payload"]["trigger"] == {"type": "event", "event": "alert_fired", "alert_id": asked["alert_id"]}
    assert card["schedule_label"] == "When an alert fires" and card["sends_to"]["channel_name"] == "birdy-ai"
    ask_result = json.loads(next(c for c in _told(p, "birdy") if '"agent": "Marketing Guru"' in c))
    assert ask_result["proposals"] == [{"id": card["id"], "title": "CPL alert"}]
    assert "under your answer, in this chat" in ask_result["note"] and "another agent's chat" in ask_result["note"]
    archived = await mock_db["ai_conversation_log"].find_one({"role": "assistant", "agent": "birdy",
                                                              "proposals.kind": "slack_report"})
    assert archived["proposals"][0]["id"] == card["id"]
    assert await mock_db[sr.REPORTS].count_documents({}) == 0


@pytest.mark.parametrize("trigger,extra", [
    ("alert_fired", {"alert_id": "AID"}),                                   # the event's name alone
    ({"event": "alert_fired", "alert_id": "AID"}, {}),                      # no type
    ({"type": "event", "event": "alert_fired"}, {"alert_id": "AID"}),       # the id beside the trigger
])
async def test_a_delegated_propose_action_takes_the_trigger_as_models_write_it(mock_db, registry, trigger, extra):
    """What made Guru's ask fail: propose_action's payload had no schema, so the trigger was guessed and
    refused ("trigger.type: Field required"). The usual guesses are made whole now."""
    await mock_db["alerts"].insert_one({"user_id": U, "id": "AID", "name": "CPL over £4"})
    payload = {"name": "CPL alert", "template": CAMPAIGN_ALERT,
               "trigger": json.loads(json.dumps(trigger)), **extra}
    p = TeamProvider({
        "birdy": [call("ask_media_buyer", question="Report for alert AID", client="agency"), say("Card below.")],
        "media_buyer": [call("propose_action", title="CPL alert", detail="d", kind="create_slack_report",
                             payload=payload), say("Proposed.")],
    })
    out = await chat(p, registry, mock_db, agent="birdy")
    [card] = out["proposals"]
    assert card["payload"]["trigger"] == {"type": "event", "event": "alert_fired", "alert_id": "AID"}


async def test_a_mistyped_alert_id_is_refused_with_the_fix(mock_db):
    with pytest.raises(ops.ReportError) as e:
        await rp.build(mock_db, U, "media_buyer", {"name": "CPL alert", "template": CAMPAIGN_ALERT,
                                                   "trigger": {"type": "event", "event": "alert_fired",
                                                               "alert_id": "alert_nope"}})
    assert "get_alerts" in rp.error_text(e.value) and "alert_nope" in rp.error_text(e.value)
    # any alert (no id) needs no lookup
    made = await rp.build(mock_db, U, "media_buyer", {"name": "Any alert", "template": CAMPAIGN_ALERT,
                                                      "trigger": "alert_fired"})
    assert made["payload"]["trigger"] == {"type": "event", "event": "alert_fired", "alert_id": None}


async def test_a_one_client_ask_sees_the_agency_wide_alert(mock_db):
    await mock_db["client_groups"].insert_one({"user_id": U, "id": G1, "name": "Aura"})
    await mock_db["alerts"].insert_many([
        {"user_id": U, "id": "all", "name": "Any campaign CPL", "target_group_ids": [], "status": "active",
         "trigger_count": 4, "condition": {}},
        {"user_id": U, "id": "other", "name": "Someone else", "target_group_ids": ["grp-x"], "status": "active",
         "condition": {}}])
    out = json.loads(await pinning.run_pinned("get_alerts", {}, db=mock_db, user_id=U, client_group_id=G1))
    [row] = out["alerts"]
    assert row["id"] == "all" and row["trigger_count"] is None    # covers others too: no mixed history


def test_delegated_runs_get_only_card_writes_and_sub_agents_none():
    for agent in defs.AGENT_KEYS:
        nested = set(defs.tool_names(agent, nested=True))
        assert nested & defs.WRITE_TOOLS == set(defs.CARD_TOOLS[agent])
        assert set(defs.CARD_TOOLS[agent]) <= set(defs.tool_names(agent, nested=True, one_client=True))
    from ai.agents.sub_agents.tools import parent_tool_names
    for main in defs.MAIN_AGENTS:
        assert not parent_tool_names(main) & defs.CARD_TOOL_NAMES


def test_prompts_ask_for_cards_not_text_confirmations():
    assert "Never ask \"shall I proceed?\"" in defs._TEAM and "[UI_RESPONSE]" in defs._TEAM
    assert "quickest" not in defs._BIRDY_ROLE and "Never tell the owner to go to" in defs._BIRDY_ROLE
    assert "`create_slack_report` yourself" in defs._DELEGATED


# ---------------------------------------------------------------------------
# A: a test send is a card
# ---------------------------------------------------------------------------

async def _report(db, owner="media_buyer", name="Ads watch", template=ADS):
    return (await rp.apply(db, U, await rp.build(db, U, owner, {"name": name, "trigger": SCHEDULE,
                                                                 "template": template})))["report"]


async def test_send_test_in_an_agents_chat_is_a_card(mock_db, registry, mcp_hop):
    await _slack(mock_db)
    made = await _report(mock_db)
    p = TeamProvider({"media_buyer": [_tool_call("send_test_slack_report", {"report_id": made["id"]}),
                                      say("The test card is below.")]})
    out = await chat(p, registry, mock_db, agent="media_buyer")
    assert [c for c in mcp_hop if c[1] == "send_test_slack_report"] == []      # no two-step preview
    [card] = out["proposals"]
    assert card["kind"] == "slack_report_test" and card["agent"] == "media_buyer"
    assert card["title"] == "Send a test: Ads watch"
    assert set(card["payload"]) == {"report_id", "template", "owner"} and card["payload"]["report_id"] == made["id"]
    assert card["payload"]["owner"] == "media_buyer" and card["payload"]["template"]["blocks"]
    assert card["sends_to"] == {"channel_id": "C0BIRDY", "channel_name": "birdy-ai", "default_channel": True}
    assert "don't ask them to confirm in text" in _told(p, "media_buyer")[0]


async def test_a_test_card_is_refused_up_front_when_it_could_not_send(mock_db, registry, mcp_hop):
    await _slack(mock_db, token=False)
    made = await _report(mock_db)
    p = TeamProvider({"media_buyer": [_tool_call("send_test_slack_report", {"report_id": made["id"]}),
                                      _tool_call("send_test_slack_report", {"report_id": "r_guess"}),
                                      say("Slack isn't connected.")]})
    out = await chat(p, registry, mock_db, agent="media_buyer")
    assert out["proposals"] == []
    told = _told(p, "media_buyer")
    assert "isn't connected" in told[0] and "never guess one" in told[1]


async def test_who_may_put_up_a_test_card(mock_db):
    await _slack(mock_db)
    guru = await _report(mock_db)
    with pytest.raises(ops.ReportError, match="Marketing Guru's report"):
        await rp.build_test(mock_db, U, "sales_coach", guru["id"])
    by_birdy = await rp.build_test(mock_db, U, "birdy", guru["id"])          # the owner presses it
    assert by_birdy["agent"] == "media_buyer" and by_birdy["proposed_by"] == "birdy"


async def test_one_waiting_test_card_per_report(mock_db, registry, mcp_hop):
    await _slack(mock_db)
    made = await _report(mock_db)
    send = _tool_call("send_test_slack_report", {"report_id": made["id"]})
    p = TeamProvider({"media_buyer": [send, send, say("Card below.")]})
    out = await chat(p, registry, mock_db, agent="media_buyer", session_id=None)
    assert len(out["proposals"]) == 1
    assert "already waiting" in _told(p, "media_buyer")[1]
    p2 = TeamProvider({"media_buyer": [send, say("Card above.")]})
    again = await chat(p2, registry, mock_db, agent="media_buyer", session_id=out["session_id"])
    assert again["proposals"] == [] and "already waiting" in _last_told(p2, "media_buyer")


async def test_in_a_slack_thread_a_test_keeps_its_two_steps(mock_db, registry, mcp_hop, monkeypatch):
    await _slack(mock_db)

    async def render_test(db, report):
        return {"channel": "C0BIRDY", "fallback": "Spend 10"}
    monkeypatch.setattr(ops, "render_test", render_test)
    made = await _report(mock_db, owner="birdy", name="Daily numbers", template=CLIENT_LEVEL)
    p = TeamProvider({"birdy": [_tool_call("send_test_slack_report", {"report_id": made["id"]}), say("Preview.")]})
    out = await chat(p, registry, mock_db, agent="birdy", source="slack")
    assert out["proposals"] == [] and [c[1] for c in mcp_hop] == ["send_test_slack_report"]


async def test_marketing_gurus_own_report_test_is_a_card_with_its_blocks(mock_db, registry, mcp_hop, monkeypatch):
    from ai.agents.stock import reports
    await mock_db["agents"].insert_one({"_id": "ag1", "user_id": U, "type": "stock_media_buying"})

    async def slack_for_test(db, agent):
        return object(), {"channel_id": "C0ADS", "channel_name": "ads"}

    async def build_test_message(db, agent, kind):
        return {"kind": kind, "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Test"}}],
                "text": "Test", "source": "sample"}
    monkeypatch.setattr(reports, "slack_for_test", slack_for_test)
    monkeypatch.setattr(reports, "build_test_message", build_test_message)
    p = TeamProvider({"media_buyer": [_tool_call("send_test_agent_report", {"kind": "morning"}), say("Card below.")]})
    out = await chat(p, registry, mock_db, agent="media_buyer")
    [card] = out["proposals"]
    assert card["kind"] == "slack_report_test" and card["payload"] == {"agent_id": "ag1", "kind": "summary"}
    assert card["preview_blocks"][0]["text"]["text"] == "Test" and card["title"] == "Send a test: Marketing Guru's morning report"
    assert card["sends_to"] == {"channel_id": "C0ADS", "channel_name": "ads", "default_channel": False}


# ---------------------------------------------------------------------------
# A + B through the app: approve a test, the chat is told
# ---------------------------------------------------------------------------

@pytest.fixture
def chat_api(api, monkeypatch, registry, mcp_hop):
    chat_router, app = api

    def run(scripts, provider=TeamProvider):
        p = provider(scripts)
        _use(monkeypatch, chat_router, p, registry)
        return p, TestClient(app)
    return run


def _run(coro):
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _session(db, session_id):
    return _run(db["ai_chat_sessions"].find_one({"_id": session_id}))


def test_approving_a_test_card_sends_it_and_tells_the_chat(chat_api, mock_db, monkeypatch):
    _run(_slack(mock_db))
    made = _run(_report(mock_db))
    sent = []

    async def send_test(db, report, with_channel=False):
        sent.append(report["id"])
        return {"status": sr.SENT, "error": None, "channel": "C0BIRDY"}
    monkeypatch.setattr(ops, "send_test", send_test)
    p, client = chat_api({"media_buyer": [_tool_call("send_test_slack_report", {"report_id": made["id"]}),
                                          say("Card below.")]})
    first = client.post("/api/chat", json={"message": "send a test", "agent": "media_buyer"}).json()
    card = first["proposals"][0]
    n = len(p.calls)
    res = client.post(f"/api/chat/proposals/{card['id']}/apply")
    assert res.status_code == 200 and len(p.calls) == n and sent == [made["id"]]
    assert res.json() == {"ok": True, "sent": {"channel_id": "C0BIRDY", "channel_name": "birdy-ai"},
                          "proposal_id": card["id"]}
    msgs = client.get(f"/api/chat/conversations/{first['session_id']}").json()["messages"]
    assert msgs[-2]["proposals"][0]["status"] == "approved"
    assert msgs[-2]["proposals"][0]["applied"] == {"type": "slack_report_test", "channel_name": "birdy-ai"}
    assert msgs[-1] == {"role": "user", "content": '[UI_RESPONSE] Sent a test of "Ads watch" to #birdy-ai.',
                        "tools_used": []}
    assert _session(mock_db, first["session_id"])["messages"][-1]["content"].startswith("[UI_RESPONSE] Sent a test")


def test_a_failed_test_stays_pending(chat_api, mock_db, monkeypatch):
    _run(_slack(mock_db))
    made = _run(_report(mock_db))

    async def send_test(db, report, with_channel=False):
        return {"status": sr.FAILED, "error": "not_in_channel", "channel": "C0BIRDY"}
    monkeypatch.setattr(ops, "send_test", send_test)
    _, client = chat_api({"media_buyer": [_tool_call("send_test_slack_report", {"report_id": made["id"]}),
                                          say("Card below.")]})
    card = client.post("/api/chat", json={"message": "test", "agent": "media_buyer"}).json()["proposals"][0]
    res = client.post(f"/api/chat/proposals/{card['id']}/apply")
    assert res.status_code == 409 and res.json()["detail"]["code"] == "test_failed"
    assert "not_in_channel" in res.json()["detail"]["message"]
    assert [x["id"] for x in client.get("/api/chat/proposals").json()["proposals"]] == [card["id"]]


def test_approving_marketing_gurus_test_card_posts_through_its_own_sender(chat_api, mock_db, monkeypatch):
    from ai.agents.stock import reports
    _run(mock_db["agents"].insert_one({"_id": "ag1", "user_id": U, "type": "stock_media_buying"}))

    async def slack_for_test(db, agent):
        return object(), {"channel_id": "C0ADS", "channel_name": "ads"}

    async def build_test_message(db, agent, kind):
        return {"kind": kind, "blocks": [], "text": "Test", "source": "latest"}

    async def send_test_message(db, agent, kind):
        return {"ok": True, "kind": kind, "channel_id": "C0ADS", "channel_name": "ads", "source": "latest"}
    for name, fn in (("slack_for_test", slack_for_test), ("build_test_message", build_test_message),
                     ("send_test_message", send_test_message)):
        monkeypatch.setattr(reports, name, fn)
    _, client = chat_api({"media_buyer": [_tool_call("send_test_agent_report", {"kind": "weekly"}), say("Below.")]})
    card = client.post("/api/chat", json={"message": "test weekly", "agent": "media_buyer"}).json()["proposals"][0]
    res = client.post(f"/api/chat/proposals/{card['id']}/apply").json()
    assert res["sent"] == {"channel_id": "C0ADS", "channel_name": "ads"}


# ---------------------------------------------------------------------------
# B: approve / decline a report card, and the agent knows
# ---------------------------------------------------------------------------

def _create(name="Daily numbers", template=CLIENT_LEVEL, **kw):
    return _tool_call("create_slack_report", {"name": name, "trigger": SCHEDULE, "template": template, **kw})


def test_after_approving_the_agent_knows_the_report_and_its_id(chat_api, mock_db):
    _run(_slack(mock_db))
    p, client = chat_api({"birdy": [_create(), say("The card is below."), say("Sending a test card.")]})
    first = client.post("/api/chat", json={"message": "daily numbers to slack", "agent": "birdy"}).json()
    card = first["proposals"][0]
    made = client.post(f"/api/chat/proposals/{card['id']}/apply").json()
    rid = made["report"]["id"]
    note = _session(mock_db, first["session_id"])["messages"][-1]["content"]
    assert note.startswith('[UI_RESPONSE] Approved the report card "Daily numbers": report created, id ' + rid)
    assert "owner birdy" in note and "every day · 09:00 to #birdy-ai" in note and "send_test_slack_report" in note
    # the next turn sees the note in its history and the card's state in its instructions
    client.post("/api/chat", json={"message": "send a test", "agent": "birdy", "session_id": first["session_id"]})
    messages = p.calls[-1][2]
    assert any(m["role"] == "user" and m["content"] == note for m in messages)
    assert "## Cards in this chat" in messages[0]["content"]
    assert f'"Daily numbers" (new Slack report): approved: report created, id {rid}' in messages[0]["content"]
    # the archive keeps it, so an expired session is rebuilt with it; the app's list hides it from titles
    rows = _run(mock_db["ai_conversation_log"].find({"session_id": first["session_id"], "role": "user"}).to_list(10))
    assert any(r["content"] == note and r["agent"] == "birdy" for r in rows)
    titles = client.get("/api/chat/conversations").json()["conversations"]
    assert not any(c["title"].startswith("[UI_RESPONSE]") for c in titles)


def test_declining_tells_the_chat(chat_api, mock_db):
    _, client = chat_api({"birdy": [_create(), say("Card below.")]})
    first = client.post("/api/chat", json={"message": "a report", "agent": "birdy"}).json()
    card = first["proposals"][0]
    client.post(f"/api/chat/proposals/{card['id']}/dismiss")
    msgs = client.get(f"/api/chat/conversations/{first['session_id']}").json()["messages"]
    assert msgs[-1]["content"] == ('[UI_RESPONSE] Declined the report card "Daily numbers". Nothing was created. '
                                   "Don't propose it again unless the owner asks.")


def test_the_card_brought_back_by_birdy_tells_birdys_chat(chat_api, mock_db):
    _run(_slack(mock_db))
    _, client = chat_api({
        "birdy": [call("ask_media_buyer", question="An ads report", client="agency"), say("Card below.")],
        "media_buyer": [_create("Ads watch", ADS), say("Proposed.\nSUMMARY: proposed")]})
    first = client.post("/api/chat", json={"message": "an ads report", "agent": "birdy"}).json()
    card = first["proposals"][0]
    client.post(f"/api/chat/proposals/{card['id']}/apply")
    note = _session(mock_db, first["session_id"])["messages"][-1]["content"]
    assert "owner media_buyer (Marketing Guru)" in note
    # Birdy can put up a test of any agent's report herself
    assert "send_test_slack_report with report_id" in note


async def test_the_same_report_twice_in_a_chat_never_makes_a_second_card(mock_db, registry, mcp_hop):
    p = TeamProvider({"birdy": [_create(), say("Card below.")]})
    first = await chat(p, registry, mock_db, agent="birdy")
    old = first["proposals"][0]
    # unchanged: refused, the card above stands
    p2 = TeamProvider({"birdy": [_create(), say("Still waiting on the card above.")]})
    second = await chat(p2, registry, mock_db, agent="birdy", session_id=first["session_id"])
    assert second["proposals"] == [] and "already waiting on the card above" in _last_told(p2, "birdy")
    # changed: the new card replaces the waiting one
    p3 = TeamProvider({"birdy": [_create(channel_id="C0OTHER", channel_name="other"), say("Updated card below.")]})
    third = await chat(p3, registry, mock_db, agent="birdy", session_id=first["session_id"])
    [new] = third["proposals"]
    assert new["id"] != old["id"] and "replaced the earlier card" in _last_told(p3, "birdy")
    found = await team_proposals.find(mock_db, U, old["id"])
    assert found[2]["status"] == "dismissed" and found[2]["superseded_by"] == new["id"]
    # twice in one answer: one card, the latest
    p4 = TeamProvider({"birdy": [_create("Weekly"), _create("Weekly", channel_id="C0X"), say("Card below.")]})
    fourth = await chat(p4, registry, mock_db, agent="birdy")
    assert len(fourth["proposals"]) == 1 and fourth["proposals"][0]["payload"]["channel_id"] == "C0X"


async def test_a_report_that_exists_is_not_proposed_again(mock_db):
    made = await _report(mock_db, owner="birdy", name="Daily numbers", template=CLIENT_LEVEL)
    with pytest.raises(ops.ReportError) as e:
        await rp.build(mock_db, U, "birdy", {"name": "daily numbers", "trigger": SCHEDULE})
    assert made["id"] in rp.error_text(e.value) and "update_slack_report" in rp.error_text(e.value)
    # another agent's report of the same name is not this agent's copy
    assert (await rp.build(mock_db, U, "media_buyer", {"name": "Daily numbers", "trigger": SCHEDULE,
                                                       "template": ADS}))["kind"] == "slack_report"


async def test_cards_block_lists_each_cards_state(mock_db):
    await mock_db["ai_conversation_log"].insert_one({"user_id": U, "session_id": "s1", "role": "assistant",
                                                     "proposals": [
        {"id": "a", "title": "Daily", "kind": "slack_report", "status": "pending"},
        {"id": "b", "title": "Old", "kind": "slack_report", "status": "dismissed", "superseded_by": "a"},
        {"id": "c", "title": "Send a test: Daily", "kind": "slack_report_test", "status": "approved",
         "applied": {"type": "slack_report_test", "channel_name": "ads"}}]})
    block = await team_proposals.chat_cards_block(mock_db, U, "s1")
    assert '"Daily" (new Slack report): waiting for the owner on its card' in block
    assert '"Old" (new Slack report): replaced by a newer card' in block
    assert "approved: test sent to #ads" in block
    assert await team_proposals.chat_cards_block(mock_db, U, "nothing") == ""


async def test_a_card_from_a_sub_agent_run_has_no_chat_to_tell(mock_db):
    assert await team_proposals.tell_chat(mock_db, U, "p_missing", "[UI_RESPONSE] x") is False
    assert delegation.CARDS_HERE_NOTE




@pytest.mark.parametrize("mode,owner_ok", [("per_campaign", "media_buyer"), ("per_ad", "media_buyer"),
                                           (None, "birdy")])
async def test_an_alert_that_tracks_campaigns_makes_its_report_marketing_gurus(mock_db, mode, owner_ok):
    """The template alone ({{alert_message}}) reads client-level; the alert's tracking_mode says campaigns."""
    await mock_db["alerts"].insert_one({"user_id": U, "id": "AID", "name": "Any campaign CPL",
                                        **({"tracking_mode": mode} if mode else {})})
    plain = {"frequency": "daily", "blocks": [{"type": "section", "text": {"type": "mrkdwn",
                                                                           "text": "{{alert_message}}"}}]}
    fields = {"name": "CPL alert", "template": plain,
              "trigger": {"type": "event", "event": "alert_fired", "alert_id": "AID"}}
    other = "birdy" if owner_ok == "media_buyer" else "sales_coach"
    assert (await rp.build(mock_db, U, owner_ok, dict(fields)))["agent"] == owner_ok
    if mode:
        with pytest.raises(ops.ReportError) as e:
            await rp.build(mock_db, U, other, dict(fields))
        assert "Marketing Guru report" in rp.error_text(e.value) and "tracks each" in rp.error_text(e.value)
        # approval checks it again, from the stored alert
        prop = await rp.build(mock_db, U, "media_buyer", dict(fields))
        prop["payload"]["owner"] = "birdy"
        with pytest.raises(ops.ReportError):
            await rp.apply(mock_db, U, prop)


async def test_the_same_alert_twice_in_a_chat_is_one_card(mock_db, registry, mcp_hop):
    """Like a report: an alert already waiting on its card in this chat is not proposed again."""
    make = _tool_call("create_alert", {"name": "CPL over £4", "metric": "cpl", "operator": "gt", "value": 4})
    p = TeamProvider({"birdy": [make, make, say("Card below.")]})
    first = await chat(p, registry, mock_db, agent="birdy", session_id=None)
    assert len(first["proposals"]) == 1 and "already waiting" in _told(p, "birdy")[1]
    p2 = TeamProvider({"birdy": [make, say("Still on the card above.")]})
    again = await chat(p2, registry, mock_db, agent="birdy", session_id=first["session_id"])
    assert again["proposals"] == [] and "already waiting" in _last_told(p2, "birdy")
