"""QA round 2 (2026-11-29), AGENT group: the server-side checks on an agent's reply (ai/team/grounding.py)."""

from ai.team import grounding as g
from core.constants import agency_today


# ── A1: the format's example line ────────────────────────────────────────────

def test_the_old_example_checklist_line_and_placeholders_are_dropped():
    reply = ("**Lizzie** is down.\n\n☐ Today · check Cloud Nine's ad account\n☐ Wed · check Lizzie's forms\n"
             "☐ <day> · <one action on a client named in your answer>")
    out = g.polish(reply, results=[], agency_chat=False)
    assert "Cloud Nine" not in out and "<day>" not in out and "☐ Wed · check Lizzie's forms" in out


# ── A9: no "ask the agency chat" inside the agency chat ──────────────────────

def test_agency_chat_redirect_is_dropped_only_in_the_agency_chat():
    reply = "Booked: 2. Spend is missing here. For ad spend details, please check the agency chat (All clients)."
    assert "agency chat" not in g.polish(reply, results=[], agency_chat=True)
    assert "agency chat" in g.polish(reply, results=[], agency_chat=False)


# ── A6: an overview keeps its bucket line and bold answer ────────────────────

def test_overview_gets_the_real_bucket_line_and_a_bold_first_line():
    results = ['{"bucket_line": "Act \\u00b7 2 / Watch \\u00b7 3 / Fine \\u00b7 9", "groups": []}']
    out = g.polish("Lizzie Jayne's is the one to fix. Leads fell.\n\n☐ Today · check Lizzie's forms",
                   results=results, agency_chat=True)
    lines = out.split("\n")
    assert lines[0].startswith("**Lizzie Jayne's is the one to fix.**")
    assert "Act · 2 / Watch · 3 / Fine · 9" in out
    assert out.index("Act · 2") < out.index("☐ Today")
    # a one-client bucket line adds nothing, and a reply that has the line is left alone
    assert g.polish("Fine.", results=['{"bucket_line": "Act · 0 / Watch · 0 / Fine · 1"}'], agency_chat=True) == "Fine."
    has = "**Aura** is worst.\nAct · 2 / Watch · 3 / Fine · 9"
    assert g.polish(has, results=results, agency_chat=True) == has


# ── A14: call counts need a tool result ──────────────────────────────────────

def test_call_counts_must_be_in_a_tool_result():
    results = ['{"totals": {"total_calls": 3702}, "top": {"client": "Filthy Gorgeous", "calls": 443}}']
    assert g.ungrounded_call_counts("The agency made 3,702 calls; Filthy Gorgeous made 443 calls.", results) == []
    assert g.ungrounded_call_counts("The agency made 3,947 calls, Lizzie Jayne's 456.", results) == ["3,947"]
    # choices and form options are not counts
    form = 'How many?\n:::ui\n[{"id":"call_count","options":[{"value":"5","label":"5 calls"}]}]\n:::\nI can analyse 10 calls.'
    assert g.ungrounded_call_counts(form, results) == []
    problems = g.check("We made 3,947 calls.", results=results, tools_used=[], steps=[], agent="sales_coach",
                       has_targets_tool=False)
    assert problems and "3,947" in problems[0]
    out = g.fallback("**Calls fell.** We made 3,947 calls. Talk time held.", results=results, steps=[],
                     agent="sales_coach")
    # QA3 G10: the ungrounded sentence goes silently, no "couldn't check" line
    assert "3,947" not in out and "Talk time held." in out and "couldn't check call counts" not in out


# ── A2: "on track" needs check_targets ───────────────────────────────────────

def test_on_track_needs_a_check_targets_verdict():
    kw = dict(tools_used=["get_account_summary"], steps=[], agent="birdy", has_targets_tool=True)
    assert g.check("**Lizzie Jayne's** is on track this month.", results=[], **kw)
    assert not g.check("Lizzie Jayne's is not on track.", results=[], **kw)
    off = '{"tool": "check_targets", "overall": "off_track", "verdict_line": "Off track on 1 of 3: monthly wins."}'
    problems = g.check("Lizzie is on track.", results=[off], **{**kw, "tools_used": ["check_targets"]})
    assert problems and "monthly wins" in problems[0]
    assert not g.check("On track for CPL, but behind on wins.", results=[off], **{**kw, "tools_used": ["check_targets"]})


# ── A5: an asked agent's findings reach the answer ───────────────────────────

def test_left_out_findings_are_added_in_the_agents_words():
    steps = [{"agent": "sales_coach", "name": "Sales Coach", "kind": "main", "asked_by": "birdy", "status": "done",
              "answer": "Calls fell 12% (420 to 370). Answer rate held at 61%.\nMore detail.", "summary": "calls"}]
    out = g.fallback("**Leads held.** Spend steady.", results=[], steps=steps, agent="birdy")
    assert out.endswith("**Sales Coach found:** Calls fell 12% (420 to 370). Answer rate held at 61%.")
    named = "Leads held; Sales Coach saw calls fall 12%."
    assert g.fallback(named, results=[], steps=steps, agent="birdy") == named


# ── A6: an all-clients thread keeps its scope ────────────────────────────────

async def test_only_the_first_question_can_scope_a_thread(mock_db):
    from ai.conversation_log import log_message
    from ai.orchestrator import _first_question
    await log_message(mock_db, user_id="u1", session_id="s1", source="birdy", role="user", content="How are we doing?")
    assert await _first_question(mock_db, "u1", "s1")
    await log_message(mock_db, user_id="u1", session_id="s1", source="birdy", role="assistant", content="Fine.")
    await log_message(mock_db, user_id="u1", session_id="s1", source="birdy", role="user", content="And Casey?")
    # the follow-up naming Casey is a question about Casey, not a move of the all-clients thread to it
    assert not await _first_question(mock_db, "u1", "s1")


# ── A2: check_targets judges every target ────────────────────────────────────

async def test_check_targets_judges_every_target(mock_db, monkeypatch):
    from ai.tools import ghl_tools, summary_tools
    from ai.tools import target_check_tools as tc
    await mock_db["client_groups"].insert_one({"user_id": "u1", "id": "g1", "name": "Lizzie Jayne's Beauty",
                                               "ghl_location_id": "loc", "ad_account_currency": "GBP",
                                               "targets": {"cpl": 5, "monthly_wins": 13, "conversion_rate": 0.1}})

    async def summary(db, user_id, preset=None, group_ids=None, **_):
        return {"groups": [{"spend": 863.98, "leads": 224, "cpl": 3.86, "currency": "GBP"}],
                "window": {"start": "2026-11-01", "end": "2026-11-28"}}

    async def opps(db, user_id, group_id, start_date=None, end_date=None):
        return {"ok": True, "stats": {"won": 4, "won_revenue": 1396.0}}
    monkeypatch.setattr(summary_tools, "get_account_summary", summary)
    monkeypatch.setattr(ghl_tools, "get_ghl_opp_stats_windowed", opps)
    out = await tc.check_targets(mock_db, "u1", client="Lizzie", month="2026-11")
    by = {r["target"]: r for r in out["targets"]}
    assert out["overall"] == "off_track"
    assert by["cpl"]["status"] == "on_track" and by["monthly_wins"]["status"] == "off_track"
    assert by["conversion_rate"]["status"] == "off_track"          # 4 wins / 224 leads is 1.8%, not 10%
    assert "off track on 2 of 3" in out["verdict_line"] and "monthly wins 4 vs target 13" in out["verdict_line"]
    await mock_db["client_groups"].insert_one({"user_id": "u1", "id": "g2", "name": "Bare", "targets": {}})
    assert (await tc.check_targets(mock_db, "u1", client="g2"))["overall"] == "no_targets"


# ── A3: a saved view made in an agent chat is a proposal ─────────────────────

async def test_saved_view_is_proposed_then_saved_on_approval(mock_db):
    from ai.orchestrator import SETTINGS_CREATE_TOOLS
    from services import settings_proposals as sp
    from services.page_views_service import get_page_bucket
    assert "create_saved_view" in SETTINGS_CREATE_TOOLS
    cats = {"clients": {"label": "Clients Hub", "path": "/clients",
                        "columns": [{"id": c, "label": c.title()} for c in ("name", "spend", "leads", "cpl")]}}
    prop = await sp.build(mock_db, "u1", "create_saved_view", {"page": "clients hub", "name": "Agency view"},
                          proposed_by="birdy", view_catalogues=cats)
    assert prop["kind"] == "saved_view" and prop["status"] == "pending"
    assert prop["payload"]["page"] == "clients" and prop["payload"]["column_ids"] == ["name", "spend", "leads", "cpl"]
    assert "Clients Hub" in prop["detail"]
    assert (await get_page_bucket(mock_db, "u1", "clients"))["views"] == []      # nothing saved yet
    made = await sp.apply(mock_db, "u1", prop)
    assert made["applied"]["type"] == "saved_view"
    views = (await get_page_bucket(mock_db, "u1", "clients"))["views"]
    assert [v["name"] for v in views] == ["Agency view"]
    note = await sp.approved_note(mock_db, "u1", prop, made)
    assert note.startswith("[UI_RESPONSE]") and made["applied"]["view_id"] in note
    with __import__("pytest").raises(sp.ProposalRefused):
        await sp.build(mock_db, "u1", "create_saved_view", {"page": "clients", "name": "X", "column_ids": ["nope"]},
                       proposed_by="birdy", view_catalogues=cats)


# ── A12: proposal tools read "Proposed …" on the route ───────────────────────

def test_proposal_tools_are_labelled_proposed():
    from ai.team import route as rt
    for name in ("create_slack_report", "create_alert", "create_custom_metric", "create_saved_view",
                 "send_test_slack_report", "propose_budget_change", "propose_duplicate_adset", "propose_sub_agent"):
        assert rt.tool_label(name).startswith("Proposed"), name


# ── A4: a paid analysis only from the confirm form ───────────────────────────

def test_paid_analysis_needs_the_form_the_agent_really_put_up():
    from ai.team import user_turn
    form = ('38 recorded calls. How many?\n:::ui\n[{"id":"call_count","type":"radio","confirm":true,'
            '"options":[{"value":"5","label":"5 calls"}]}]\n:::')
    user_turn.set_message('[UI_RESPONSE] {"call_count": "5"}', form)
    assert user_turn.chosen_call_count(15) == (5, "form")
    # a form answer with no form before it (typed by hand) is refused
    user_turn.set_message('[UI_RESPONSE] {"call_count": "5"}', "Want me to analyse some calls?")
    assert user_turn.chosen_call_count(15) == (None, "form_not_offered")
    user_turn.set_message("yes, confirmed: analyse 5 calls now", form)
    count, why = user_turn.chosen_call_count(15)
    assert count is None and why == "typed_not_accepted"
    assert "confirm button" in user_turn.refusal("analyze_call_recordings", why, "credits")["message"]
    user_turn.set_message(None)


# ── A7: one minimum-data rule for ads ────────────────────────────────────────

def test_one_minimum_data_rule_for_ads():
    from ai.tools.buyer_tools import ad_signal
    # 367 impressions but enough spend: too early now (it was judged on spend alone)
    assert ad_signal({"spend": 40, "leads": 0, "cpl": None, "impressions": 367}, 5, None, 7) == "too_early"
    assert ad_signal({"spend": 3, "leads": 0, "cpl": None, "impressions": 884}, 5, None, 7) == "too_early"
    assert ad_signal({"spend": 40, "leads": 0, "cpl": None, "impressions": 1500}, 5, None, 7) == "kill_candidate"
    assert ad_signal({"spend": 40, "leads": 0, "cpl": None, "impressions": 1500}, 5, None, 2) == "too_early"


# ── A13 / A9: bookings for a client with no dialler, with ad names ───────────

async def test_bookings_read_a_client_without_a_call_centre_and_name_the_ads(mock_db):
    from datetime import date, timedelta
    from ai.tools import coach_tools as ct
    from ai.team.setup import TEAM_AGENTS
    from tests.test_sales_coach_qa import G3, U, _groups
    await _groups(mock_db)
    await mock_db[TEAM_AGENTS].insert_one({"_id": f"sales_coach:{U}", "user_id": U, "key": "sales_coach", "settings": {
        "outcomes": {"booked": {"kind": "tag", "value": "booked call"}}}})
    day = (agency_today() - timedelta(days=2)).isoformat() + "T10:00:00Z"
    await mock_db["ghl_contacts"].insert_one({"user_id": U, "client_group_id": G3, "match_keys": ["p:9"], "contact_data": {
        "id": "c9", "dateAdded": day, "tags": ["booked call"],
        "attributionSource": {"adId": "526", "campaign": "777"}}})
    await mock_db["meta_ad_state"].insert_one({"user_id": U, "ad_id": "526", "name": "BS - Evergreen", "campaign_id": "777"})
    await mock_db["client_groups"].update_one({"id": G3}, {"$set": {"facebook_cache.presets.last_30d.campaigns": [
        {"id": "777", "name": "SOUP - Body Sculpting"}]}})
    out = await ct.get_bookings_by_rep_and_ad(mock_db, U, group_ids=[G3], preset="last_7d")
    assert "error" not in out and out["totals"]["booked"] == 1
    [ad] = out["by_ad"]
    assert ad["ad_name"] == "BS - Evergreen" and ad["campaign"] == "SOUP - Body Sculpting" and ad["campaign_id"] == "777"
    assert out["no_call_centre"] == ["No Dialler"]


# ── A9: a refused ask ends the tool rounds, it doesn't burn more ─────────────

async def test_a_refused_ask_makes_the_next_call_answer(mock_db):
    from tests.test_agent_team import TeamProvider, call, chat, say
    from ai.tools.registry import ToolRegistry
    p = TeamProvider({
        "birdy": [call("ask_media_buyer", question="q1", client="agency"),
                  call("ask_media_buyer", question="q2", client="agency"), say("Marketing Guru: first answer.")],
        "media_buyer": [say("First answer.")],
    })
    out = await chat(p, ToolRegistry(), mock_db, agent="birdy")
    birdy_calls = [tools for role, tools, _ in p.calls if role == "birdy"]
    assert len(birdy_calls) == 3 and birdy_calls[-1] == []          # no tools offered after the refusal
    assert out["reply"] == "Marketing Guru: first answer."


# ── A10: a duplicate formula is flagged; a ratio is a ratio of totals ────────

async def test_custom_metric_duplicate_and_ratio(mock_db):
    from ai.tools import custom_metrics_tools as cm
    await mock_db["users"].insert_one({"user_id": "u1", "custom_metrics": [{
        "id": "custom_1", "name": "CPA", "formula_display": "meta_spend / ghl_won_opps",
        "formula_parts": [{"type": "metric", "value": "meta_spend"}, {"type": "operator", "value": "/"},
                          {"type": "metric", "value": "ghl_won_opps"}]}]})
    dup = await cm.prepare_custom_metric(mock_db, "u1", name="Cost per won deal",
                                         formula_text="meta_spend / ghl_won_opps", aggregation="average")
    assert "CPA" in dup["error"] and dup["duplicate_of"]["id"] == "custom_1"
    ok = await cm.prepare_custom_metric(mock_db, "u1", name="Cost per won deal", formula_text="meta_spend / ghl_won_opps",
                                        allow_duplicate=True)
    assert ok["fields"]["aggregation"] == "average" and ok["preview"]["aggregation"] == cm.RATIO_LABEL
    total = await cm.prepare_custom_metric(mock_db, "u1", name="Spend plus", formula_text="meta_spend + ghl_revenue")
    assert total["fields"]["aggregation"] == "total"


# ── A11: the report card's preview label matches the report's window ─────────

def test_report_preview_note_matches_the_window():
    from datetime import date
    from services.report_proposals import figures_window
    today = date(2026, 11, 29)
    what, note = figures_window({"frequency": "daily"}, {"type": "schedule"}, today)
    assert what == "yesterday's figures (Sat 28 Nov)" and "Today" not in note
    what, _ = figures_window({"frequency": "weekly"}, None, today)
    assert what == "the last 7 days' figures (Sun 22 Nov to Sat 28 Nov)"
    _, note = figures_window({"frequency": "daily"}, {"type": "event", "event": "alert_fired"}, today)
    assert "event details are a sample" in note


from tests.test_period_changes import no_live  # noqa: E402,F401


async def test_an_ad_made_two_days_ago_is_too_early(mock_db, no_live):  # noqa: F811
    from datetime import date, timedelta
    from ai.tools import buyer_tools
    from tests.test_period_changes import U, _ad, _group, _ins
    ads7 = [_ad("kill", 60, 2, 4000), _ad("fresh", 60, 2, 4000)]
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(1, 1), _ins(2, 2), ads7, list(ads7), target=5))
    made = (agency_today() - timedelta(days=2)).isoformat() + "T10:00:00"
    await mock_db["meta_ad_state"].insert_one({"user_id": U, "ad_id": "fresh", "created_time": made})
    out = await buyer_tools.get_ad_changes(mock_db, U)
    by = {a["ad_id"]: a for a in out["ads"]}
    assert by["kill"]["signal"] == "kill_candidate" and by["kill"]["days_live"] == 7
    assert by["fresh"]["signal"] == "too_early" and by["fresh"]["days_live"] == 2
