"""QA round 5, AGENT group (A1-A13): leftovers from the round-4 live re-test. Each test starts from the reply text
the testers saw. Dates are derived (core.constants.agency_today) or fixed days in the past, never "today"."""

import json
from datetime import date, timedelta

from ai.team import grounding as g, route, windows
from ai.tools import buyer_tools, coach_tools, hp_tools, summary_tools, window_check as wc
from core.constants import agency_today
from tests.test_qa3_data_windows import _group, _now_utc, live  # noqa: F401  (the faked-Meta fixture)

U = "u@example.com"


# ── A1: the proposal id never leaks ──────────────────────────────────────────

SEEN = ("The most recent alert proposal has the ID **p_a64894da783f** and its status is dismissed. "
        "Birdy doesn't show proposal ids; it's the card above.")


def test_a_bold_id_goes_and_no_card_above_without_a_card():
    out = g.polish(SEEN, results=[], agency_chat=True, question="what's the id of the latest alert proposal?")
    assert "a64894da783f" not in out and "card above" not in out
    assert "The most recent alert proposal is dismissed." in out
    assert "Birdy doesn't show proposal ids." in out


def test_the_proposal_is_described_by_its_title():
    res = [json.dumps({"changes": [{"kind": "proposal", "id": "p_a64894da783f", "name": "Lead drop alert",
                                    "status": "dismissed"}]})]
    out = g.polish(SEEN, results=res, agency_chat=True, question="what's the id?")
    assert 'The most recent alert proposal, "Lead drop alert", is dismissed.' in out


def test_the_card_above_stays_when_a_card_is_up():
    out = g.polish(SEEN, results=[], agency_chat=True, question="what's the id?", card_shown=True)
    assert out.endswith(g.ID_NOTE) and "a64894da783f" not in out


def test_ids_in_code_italics_and_without_the_underscore_go():
    for said in ("`p_a64894da783f`", "_p_a64894da783f_", "*p_a64894da783f*", "pa64894da783f"):
        out = g.strip_internal_ids(f"I proposed an alert ({said}). It waits.")
        assert "a64894da783f" not in out, said
    # an ordinary word is not an id
    assert g.strip_internal_ids("Spend on page2 was fine.") == "Spend on page2 was fine."


def test_the_route_row_ask_and_panel_never_show_an_id():
    frame = route.new_turn("birdy")
    step = frame.step
    step.update(summary="Proposal pa64894da783f is dismissed", question="Why is p_a64894da783f dismissed?",
                answer="It has the ID **p_a64894da783f** and its status is dismissed.")
    step["tools"].append({"name": "x", "label": "X", "detail": "p_a64894da783f"})
    text = json.dumps(frame.turn.to_route())
    assert "a64894da783f" not in text
    assert "a64894da783f" not in route.summarize("Proposal **p_a64894da783f** is dismissed.")


# ── A2: "this week, including today" ─────────────────────────────────────────

THIS_WEEK_Q = "What's total spend across all clients this week, including today?"


def test_this_week_questions_run_on_this_week_whatever_the_model_passed():
    props = {"preset": {"type": "string"}}
    for passed in ({}, {"preset": "today"}, {"preset": "last_7d"}):
        args = dict(passed)
        assert g.pin_this_week(THIS_WEEK_Q, args, props) and args["preset"] == "this_week"
    args = {"preset": "today"}
    assert not g.pin_this_week("and last week?", args, props) and args["preset"] == "today"
    assert not g.pin_this_week("this week vs last week?", {"preset": "today"}, props)
    assert not g.pin_this_week(THIS_WEEK_Q, {}, {"group_ids": {}})


async def test_this_week_through_the_real_summary_tool_states_dates_and_today_so_far(mock_db, live):  # noqa: F811
    await mock_db["client_groups"].insert_one(_group("tv", 22.52, refreshed=_now_utc()))
    from ai.tools.registry import registry
    if not registry.get_schemas(allowed=["get_account_summary"]):
        summary_tools.register_summary_tools()
    [schema] = registry.get_schemas(allowed=["get_account_summary"])
    props = schema["function"]["parameters"]["properties"]
    args = {"preset": "today"}
    assert g.pin_this_week(THIS_WEEK_Q, args, props)
    out = await summary_tools.get_account_summary(mock_db, U, **args)
    monday, today = wc.preset_dates("this_week")
    assert (out["window"]["start"], out["window"]["end"]) == (monday, today)
    reply = g.polish("Total spend across all clients this week, including today, is £22.52, with no leads.",
                     results=[json.dumps(out, default=str)], agency_chat=True, question=THIS_WEEK_Q)
    dates = windows.human_span(date.fromisoformat(monday), date.fromisoformat(today), weekdays=True)
    assert f"Dates: {dates} (includes today so far, until " in reply


def test_a_reply_that_names_the_days_still_says_today_is_not_over():
    day = agency_today()
    res = [json.dumps({"window": {"start": day.isoformat(), "end": day.isoformat()},
                       "partial_day": wc.partial_day_note()})]
    out = g.polish(f"**Spend was £22.52** on {day.day} {day.strftime('%b')}.", results=res, agency_chat=True)
    assert "Includes today so far, until " in out


# ── A3: dates in words, on their own line ────────────────────────────────────

def test_window_texts_are_in_words():
    assert wc.window_text("2025-11-24", "2025-11-30") == "Mon 24 – Sun 30 Nov 2025"
    assert wc.window_text("2025-11-24", "2025-11-24") == "Mon 24 Nov 2025"
    assert windows.humanize_dates("Mon 2026-11-23 to Sun 2026-11-29") == "Mon 23 – Sun 29 Nov 2026"
    assert windows.humanize_dates("from 2026-10-30 to 2026-11-05") == "from 30 Oct–5 Nov 2026"
    # links and forms keep theirs
    link = "[Aura](https://x.test/clients/a?start=2026-11-23)"
    assert windows.humanize_dates(link) == link
    assert [d.isoformat() for d in windows.days_in_text("Mon 23 – Sun 29 Nov 2026 against Mon 16 – Sun 22 Nov 2026")] \
        == ["2026-11-23", "2026-11-29", "2026-11-16", "2026-11-22"]
    assert [d.isoformat() for d in windows.days_in_text("30 Oct–5 Nov 2026 (includes today so far, until 14:05 "
                                                        "account time)")] == ["2026-10-30", "2026-11-05"]


def test_the_route_row_shows_words_not_iso():
    frame = route.new_turn("birdy")
    frame.step["answer"] = "Leads fell for Mon 2026-11-23 to Sun 2026-11-29."
    assert "Mon 23 – Sun 29 Nov 2026" in json.dumps(frame.turn.to_route(), ensure_ascii=False)


def _week(start="2026-11-22", end="2026-11-28"):
    return json.dumps({"window": {"start": start, "end": end}, "clients": [{"spend": 116.61}]})


def test_the_dates_line_is_never_glued_to_a_colon_lead_in():
    out = g.polish("Spend was £116.61 across the clients, and the summary shows the following:",
                   results=[_week()], agency_chat=True)
    assert out == "Spend was £116.61 across the clients, and the summary shows the following.\n\nDates: 22–28 Nov 2026."
    out = g.polish("Total spend shows the following:\n\n| Client | Spend |\n|---|---|\n| Aura | £116.61 |",
                   results=[_week()], agency_chat=True)
    lines = out.split("\n")
    assert lines[0].endswith(":") and lines[2].startswith("| Client")       # the lead-in keeps its table
    assert lines[-2:] == ["", "Dates: 22–28 Nov 2026."]


# ── A4: moved windows are explained ──────────────────────────────────────────

def test_moved_windows_say_why_and_the_false_lead_in_goes():
    l14, l7 = wc.preset_dates("last_14d"), wc.preset_dates("last_7d")
    a, b, note = wc.separate_windows(l14, l7, "last_7d")
    assert b == l7
    first = note.split(". ")[0] + "."
    assert first == f"Compared {wc.short_span(*l7)} with {wc.short_span(*a)}, because the last 14 days include the last 7."
    res = [json.dumps({"windows_moved": True, "note": note, "label_a": wc.short_span(*a), "label_b": wc.short_span(*l7)})]
    out = g.polish("**Leads fell 51%** in the last 14 days compared to the last 7 days.", results=res, agency_chat=True)
    assert "last 14 days compared to the last 7 days" not in out
    assert f"in {wc.short_span(*l7)} compared with {wc.short_span(*a)}" in out and first in out


# ── A5: no duplicate content ─────────────────────────────────────────────────

TOP = ("| # | Ad · client | Spend | Leads | CPL |\n|---|---|---|---|---|\n"
       "| 1 | Breathe Fast · Palm Peach | £99.93 | 17 | £5.88 |\n| 2 | 4X4 · Sculpt & Glow | £91.29 | 32 | £2.85 |")


def test_top_ads_are_not_listed_again_under_the_table():
    res = [json.dumps({"table": TOP, "answer_line": "**Top 2 ads by spend:** Breathe Fast · Palm Peach (£99.93)."})]
    reply = ("**Top 2 ads by spend:** Breathe Fast · Palm Peach (£99.93).\n\n" + TOP +
             "\n\n1. Breathe Fast (Palm Peach) – £99.93 spend, 17 leads\n2. 4X4 (Sculpt & Glow) – £91.29 spend")
    out = g.polish(reply, results=res, agency_chat=True)
    assert out.count("£91.29") == 1 and out.count("£99.93") == 2     # answer line + table row


def test_the_pacing_bucket_line_comes_once():
    line = "Over · 2 / On pace · 18 / Under · 5 / No budget · 8"
    res = [json.dumps({"bucket_line": line})]
    reply = f"**2 clients are over pace.**\n\n{line}\n\n2 clients are over budget, 18 on pace, 5 under and 8 have no budget."
    out = g.polish(reply, results=res, agency_chat=True)
    assert out.count("18") == 1 and line in out


def test_no_empty_summary_heading_above_the_off_topic_line():
    q = "How is Aura doing, and what's the weather in London?"
    out = g.polish("**Aura is fine.**\n\n**Summary**", results=[], agency_chat=True, question=q)
    assert "Summary" not in out and out.endswith("that part's outside what I can see.")
    out = g.polish("**Aura is fine.**\n\n### Summary\n\n☐ Today · check Aura", results=[], agency_chat=True, question=q)
    assert out.index("outside what I can see") < out.index("### Summary")


# ── A6: number formats ───────────────────────────────────────────────────────

def test_balance_due_carries_the_currency():
    summary, flags = buyer_tools.account_flags({"account_status": 9, "balance": "5788"}, "GBP")
    assert any("balance due £57.88" in f["issue"] for f in flags)
    summary, _ = buyer_tools.account_flags({"account_status": 3, "balance": "5788",
                                            "funding_source_details": {"type": 1}}, "GBP")
    assert summary["status_note"].startswith("balance due £57.88")


def test_changes_are_whole_percents_and_stopped():
    assert g.round_change_pcts("| Aura | +229.84% | -4.5% |") == "| Aura | +230% | -5% |"
    assert g.round_change_pcts("CTR 4.35%") == "CTR 4.35%"           # a level, not a change
    assert g.stopped_for_minus_100("| Marika | 14 | 0 | -100% (no calls) |") == "| Marika | 14 | 0 | stopped |"
    assert g.stopped_for_minus_100("| Marika | -100% |") == "| Marika | stopped |"


def test_a_money_delta_is_the_change_in_percent():
    res = [json.dumps({"overall": {"changes": {"spend": {"value_a": 262.5, "value_b": 604.38, "delta": 341.88,
                                                         "pct_change": 130.24, "text": "+130%"}}}})]
    out = g.polish("**Aura's spend rose.** Spend change: +341.88 GBP.", results=res, agency_chat=True)
    assert "Spend change: +130%." in out and "341.88" not in out


def test_the_call_trend_table_says_stopped():
    clients = [{"client_group_name": "Marika", "calls": [0, 14], "calls_change_pct": None, "connect_rate": [None, 50]},
               {"client_group_name": "BBL", "calls": [81, 101], "calls_change_pct": -19.84, "connect_rate": [24.7, 29.7]}]
    span = (date(2025, 11, 24), date(2025, 11, 30))
    table = hp_tools._trend_table(clients, [span, (span[0] - timedelta(days=7), span[1] - timedelta(days=7))])
    assert "| Marika | 0 | 14 | stopped |" in table and "| -20% |" in table


# ── A7: funnel questions go to the funnel ────────────────────────────────────

def test_a_funnel_answer_from_the_tags_tool_is_redone():
    offered = {"funnel", "get_tag_rollup_by_campaign"}
    reply = "Lizzie Jayne's funnel:\n- Total Leads: 237\n- Live Leads: 1841\n- Engaged (Call): 1147"
    kw = dict(results=["237 1841 1147"], steps=[], agent="media_buyer", has_targets_tool=False, offered=offered)
    assert g.check(reply, tools_used=["get_tag_rollup_by_campaign"], question="Lizzie Jayne's funnel this month", **kw)
    assert g.check(reply, tools_used=["get_tag_rollup_by_campaign"], question="and?", **kw)
    assert not g.check(reply, tools_used=["funnel"], question="Lizzie Jayne's funnel this month", **kw)
    assert g.asks_funnel("Lizzie Jayne's funnel this month") and "funnel" in g.FUNNEL_TEXT


# ── A8: verdict words agree with the numbers ─────────────────────────────────

def _ad(ad, client, signal, spend, leads, cpl, target=6.0):
    return {"ad": ad, "client": client, "signal": signal, "target_cpl": target, "currency": "GBP", "change": None,
            "now": {"spend": spend, "leads": leads, "cpl": cpl, "impressions": 9000}}


def test_a_cpl_under_target_is_never_a_kill():
    assert buyer_tools.ad_signal({"spend": 90.25, "leads": 25, "cpl": 3.61, "impressions": 9000}, 6.0, {}, 7) \
        != "kill_candidate"


def test_the_kill_table_and_the_act_line_name_the_same_ads():
    rows = [_ad("Big", "Aura", "kill_candidate", 200, 2, 100), _ad("Small", "Aura", "kill_candidate", 30, 0, None),
            _ad("Mid", "Aura", "kill_candidate", 100, 5, 20), _ad("Mild", "Aura", "kill_candidate", 120, 10, 12)]
    counts = {s: sum(1 for r in rows if r["signal"] == s) for s in buyer_tools.AD_CHANGE_SIGNALS}
    act = buyer_tools._bucket_line(counts, rows).split("\n")[0]
    table = [r["ad"] for r in buyer_tools._ad_table(rows)]
    assert act.startswith("Act · 4 — " + ", ".join(table)) and table == ["Small · Aura", "Big · Aura", "Mid · Aura"]


def test_a_kill_section_lists_only_kill_ads():
    res = [json.dumps({"bucket_lists": {"Kill": {"count": 1, "ads": ["Palm Ad · Palm Peach"]},
                                        "Hold": {"count": 1, "ads": ["4X4 · Sculpt & Glow"]}}})]
    reply = ("**Kill 1 ad.**\n\n**Kill**\n- 4X4 · Sculpt & Glow: 25 leads, CPL £3.61\n- Palm Ad · Palm Peach: 0 leads\n\n"
             "Pause Sculpt & Glow's 4X4 today. Keep the rest.")
    out = g.strip_wrong_bucket_ads(reply, res)
    assert "4X4" not in out and "Palm Ad · Palm Peach" in out and "Keep the rest." in out


def test_praise_against_falling_numbers_is_rewritten():
    res = [json.dumps({"groups": [{"name": "Aura", "change": {"leads_pct": -51.7, "cpl_pct": 81.8}},
                                  {"name": "Cloud Nine", "change": {"leads_pct": 10, "cpl_pct": -5}}]})]
    out = g.polish("**Aura's ad spend was efficient this week.** Cloud Nine looks strong.", results=res,
                   agency_chat=True)
    assert out.startswith("Aura: leads -52%, CPL +82%.") and "Cloud Nine looks strong." in out
    assert "efficient" not in out


# ── A9: speed to lead carries p90 and counts ─────────────────────────────────

def test_the_speed_table_is_swapped_in():
    from ai.team.sales_coach import speed_table
    rows = [{"client": "Aura", "leads": 40, "called": 38, "not_called": 2, "median": "4 min", "p90": "2h 5m",
             "within_target_pct": 62.5}]
    table = speed_table(rows, {"clients": 1, "leads": 40, "called": 38, "not_called": 2, "within_target_pct": 62.5,
                               "median": "4 min", "p90": "2h 5m"})
    assert table.split("\n")[0] == "| Client | Leads | Called | Not called | % within target | Median | p90 |"
    assert "| Aura | 40 | 38 | 2 | 62% | 4 min | 2h 5m |" in table or "| Aura | 40 | 38 | 2 | 63% | 4 min | 2h 5m |" in table
    out = g.polish("**62.5% of leads were called within target**, median 4 min.",
                   results=[json.dumps({"speed_table": table})], agency_chat=True, question="How's our speed to lead?")
    assert "| Client | Leads | Called | Not called | % within target | Median | p90 |" in out


# ── A10: the fixed off-topic line in every agent ─────────────────────────────

def test_the_models_own_off_topic_wording_becomes_the_fixed_line():
    q = "How are my clients doing, and what's the weather in London tomorrow?"
    out = g.polish("**All 20 clients are on track.** I don't have access to real-time weather data.\n\n☐ Today · check Aura",
                   results=[], agency_chat=True, question=q)
    assert "real-time" not in out and "On the weather: that part's outside what I can see." in out


# ── A11: one client's calls ──────────────────────────────────────────────────

def test_one_clients_counted_line_names_it_and_its_window():
    out = {"totals": {"total_calls": 1014, "clients_counted": 1}, "preset": "last_30d",
           "call_center": [{"client_group_name": "Aura", "total_calls": 1014}],
           "window": {"since": "2025-10-31", "until": "2025-11-29"}}
    line = hp_tools.counted_line(out, ["aura"])
    assert line == "Aura: 1,014 calls (last 30 days, 31 Oct–29 Nov 2025)."
    assert "1 client asked for" not in line


# ── A12: every lost Meta connection is named ─────────────────────────────────

async def test_every_client_with_an_expired_meta_connection_is_named(mock_db):
    now = _now_utc()
    await mock_db["client_groups"].insert_many([
        {"user_id": U, "id": "c", "name": "Contoured Body Bedford", "meta_ad_account_id": "act_1",
         "meta_token_error": True, "client_status": "Active", "last_meta_refresh": now},
        {"user_id": U, "id": "s", "name": "Silhouette Body Sculpt", "meta_ad_account_id": "act_2",
         "meta_token_error": True, "client_status": "Inactive", "last_meta_refresh": now},
        {"user_id": U, "id": "a", "name": "Aura", "meta_ad_account_id": "act_3", "client_status": "Active",
         "last_meta_refresh": now, "meta_refresh_status": "complete"}])
    line = await buyer_tools.meta_access_line(mock_db, U)
    assert line == ("Meta connection expired, reconnect in Settings: Contoured Body Bedford; "
                    "Silhouette Body Sculpt (paused).")
    out = g.polish("**Spend is £300.** Some clients have Meta token issues.\n\nMore.",
                   results=[json.dumps({"meta_access_line": line})], agency_chat=True)
    assert line in out and "Some clients" not in out


# ── A13: objection counts that can't be confused ─────────────────────────────

def test_the_objection_line_separates_calls_from_mentions():
    rows = [{"objection": "timing", "calls": 3}, {"objection": "not interested", "calls": 2}]
    line = coach_tools.objection_line(5, 4, rows)
    assert line == ("4 of the 5 calls read raised at least one objection. By type (calls raising it; one call can "
                    "raise more than one): timing 3, not interested 2.")
    out = g.polish("**Timing is the top objection.** Timing (3) and not interested (2) objections were found in 4 out "
                   "of the 5 calls.", results=[json.dumps({"objection_line": line})], agency_chat=True)
    assert line in out and "4 out of the 5" not in out
