"""QA round 4, AGENT group (G1-G11): dates, verbatim resend, off-topic parts, ids, ask figures, too-early ads,
generic swap-ins, ask texts, route glitches, complaint grounding and ranked-ads routing."""

import json

from ai import orchestrator as orch
from ai.team import forms, grounding as g, premise, route, windows
from ai.tools import buyer_tools


# ── G1: dates in replies and in the route row ────────────────────────────────

def _summary(start="2026-11-22", end="2026-11-28"):
    return json.dumps({"window": {"preset": "last_7d", "start": start, "end": end}, "clients": [{"spend": 116.61}]})


def test_a_reply_quoting_windowed_figures_gets_its_dates():
    out = g.polish("**Cloud Nine spent £116.61** and got 15 leads.", results=[_summary()], agency_chat=True)
    # its own paragraph (QA5 A3)
    assert out.split("\n")[1:3] == ["", "Dates: 22–28 Nov 2026."]


def test_a_reply_that_states_the_range_is_left_alone():
    for said in ("from 22–28 Nov", "22nd to 28th November", "Nov 22–28"):
        reply = f"**Cloud Nine spent £116.61** {said}."
        assert g.polish(reply, results=[_summary()], agency_chat=True) == reply, said
    # raw ISO dates are put in words (QA5 A3), and need no Dates line
    assert g.polish("**Cloud Nine spent £116.61** 2026-11-22 to 2026-11-28.", results=[_summary()],
                    agency_chat=True) == "**Cloud Nine spent £116.61** 22–28 Nov 2026."


def test_no_dates_line_without_figures_or_without_a_window():
    assert "Dates:" not in g.polish("All clients look fine.", results=[_summary()], agency_chat=True)
    assert "Dates:" not in g.polish("Spend was £10.", results=[json.dumps({"spend": 10})], agency_chat=True)


def test_window_shapes_are_read():
    assert windows.label(json.dumps({"window_check": {"since": "2026-11-22", "until": "2026-11-28"}})) == "22–28 Nov"
    assert windows.label(json.dumps({"window": {"start_date": "2026-10-30", "end_date": "2026-11-28"}})) == "30 Oct–28 Nov"
    assert windows.label(json.dumps({"window_text": "Mon 2026-11-23 against Mon 2026-11-16"})) == "23 Nov vs 16 Nov"
    assert windows.label(json.dumps({"window_text": "Mon 23 Nov 2026 against Mon 16 Nov 2026"})) == "23 Nov vs 16 Nov"


def test_the_route_row_shows_dates_not_the_preset():
    entry = route.tool_entry("get_account_summary", route.tool_detail({"preset": "last_7d"}), _summary())
    assert entry["detail"] == "22–28 Nov"
    # no window in the result: the preset is resolved to dates
    assert "last_7d" not in (route.dated_detail("last_7d", "{}") or "")
    # other bits stay
    assert route.dated_detail("level ad, last_7d", _summary()) == "22–28 Nov, level ad"


# ── G2: the resend is the previous answer, word for word ─────────────────────

def test_only_a_bare_cutoff_is_resent_verbatim():
    for m in ("yo cutoff", "you got cut off", "You got cut off, resend it please", "finish it"):
        assert orch.wants_verbatim_resend(m), m
    for m in ("continue with Aura's ads", "keep going on the Aura breakdown", "how did Aura do?"):
        assert not orch.wants_verbatim_resend(m), m


# ── G3: off-topic parts ──────────────────────────────────────────────────────

def test_an_off_topic_part_left_out_is_answered():
    out = g.polish("**Aura is fine.**\n\n☐ Today · check Aura", results=[], agency_chat=True,
                   question="How is Aura doing, and what's the weather in London tomorrow?")
    assert "On the weather: that part's outside what I can see." in out
    assert out.index("outside what I can see") < out.index("☐ Today")


def test_an_off_topic_part_the_reply_covers_is_left_alone():
    # the model's own wording becomes the fixed line (QA5 A10)
    reply = "**Aura is fine.** I can't check the weather."
    assert g.polish(reply, results=[], agency_chat=True, question="Aura? also weather?") == \
        "**Aura is fine.** On the weather: that part's outside what I can see."
    assert g.polish("**Aura is fine.**", results=[], agency_chat=True, question="any news on Aura?") == "**Aura is fine.**"


# ── G4: an id that leaves a broken sentence ──────────────────────────────────

def test_a_sentence_broken_by_its_id_goes_whole():
    out = g.strip_internal_ids("The proposal ID for the alert was p_2e34a2500852, and its status is now declined. "
                               "Aura is fine.")
    assert out == "Aura is fine."
    assert g.strip_internal_ids("I proposed an alert (ID: p_2e34a2500852). It waits.") == "I proposed an alert. It waits."


def test_asked_for_the_id_the_reply_says_birdy_shows_none():
    out = g.polish("The proposal ID for the alert was p_2e34a2500852.", results=[], agency_chat=True,
                   question="what's the proposal id?")
    assert out == g.ID_NOTE_NO_CARD      # no card in this reply (QA5 A1)
    out = g.polish("The proposal ID for the alert was p_2e34a2500852.", results=[], agency_chat=True,
                   question="what's the proposal id?", card_shown=True)
    assert out == g.ID_NOTE


# ── G5: ask figures come from this reply's tools ─────────────────────────────

def test_an_ungrounded_figure_is_taken_out_of_the_ask():
    q, note = premise.strip_ungrounded_figures("Why was there a 51% drop in calls for Aura?", [], "why did Aura drop?")
    assert q == "Why was there a drop in calls for Aura?" and "51%" in note
    q, note = premise.strip_ungrounded_figures("Explain the 51% drop", [json.dumps({"calls_pct": -50.9})], "")
    assert q == "Explain the 51% drop" and note is None
    q, _ = premise.strip_ungrounded_figures("Aura's calls fell 20%", [], "calls fell 20% for Aura, why?")
    assert q == "Aura's calls fell 20%"


# ── G6: too early is named; scale needs data ─────────────────────────────────

def _row(ad, signal, spend=50.0, leads=5, cpl=10.0, target=12.0):
    return {"ad": ad, "client": "Aura", "signal": signal, "target_cpl": target,
            "now": {"spend": spend, "leads": leads, "cpl": cpl, "impressions": 3000}}


def test_the_bucket_line_names_up_to_three_ads_a_bucket():
    rows = [_row(f"E{i}", "too_early", spend=10 + i) for i in range(5)] + [_row("K", "kill_candidate", leads=0)]
    counts = {s: sum(1 for r in rows if r["signal"] == s) for s in buyer_tools.AD_CHANGE_SIGNALS}
    early = buyer_tools._bucket_line(counts, rows).split("\n")[3]
    assert early.startswith("Too early · 5 — E4 · Aura, E3 · Aura, E2 · Aura and 2 more")


def test_scale_needs_leads_and_spend():
    now = {"spend": 15.21, "leads": 3, "cpl": 5.07, "impressions": 2000}
    assert buyer_tools.ad_signal(now, 6.0, {"cpl_pct": 0}, 7) == "too_early"
    now = {"spend": 60.0, "leads": 12, "cpl": 5.0, "impressions": 5000}
    assert buyer_tools.ad_signal(now, 6.0, {"cpl_pct": 0}, 7) == "scale_candidate"


def test_scale_advice_on_a_too_early_ad_goes():
    res = [json.dumps({"bucket_lists": {"Too early": {"count": 1, "ads": ["Glow Promo · Aura"]},
                                        "Scale": {"count": 1, "ads": ["Big Winner · Aura"]}}})]
    out = g.strip_early_scale("Scale Glow Promo now. Scale Big Winner by 20%.\n☐ Today · scale Glow Promo", res)
    assert "Glow Promo" not in out and "Scale Big Winner by 20%." in out


# ── G7: any tool's table and counted_line ────────────────────────────────────

def test_a_pacing_table_is_swapped_in():
    table = "| Client | Daily budget | Spent MTD | Expected by now | Pace |\n|---|---|---|---|---|\n| Aura | £20 | £600 | £580 | 103% |"
    res = [json.dumps({"table": table, "answer_line": "**2 clients are over budget.**"})]
    out = g.polish("Pacing:\n\n| Client | Change in spend |\n|---|---|\n| Aura | 105.4% |", results=res, agency_chat=True)
    assert out.startswith("**2 clients are over budget.**") and "| Client | Daily budget |" in out
    assert "Change in spend" not in out


def test_the_counted_line_reaches_the_answer():
    line = "3,691 calls across 19 active clients with a call centre; not counted: Lizzie Jayne's 9 (no call centre linked)"
    out = g.polish("**3,691 calls last week.** No clients were left out.\n\nMore.", results=[json.dumps({"counted_line": line})],
                   agency_chat=True)
    assert line in out and "left out" not in out


# ── G8: the booked definition is model context, not the ask's question ───────

def test_the_route_question_has_no_tool_names():
    import inspect
    from ai.team import delegation
    src = inspect.getsource(delegation.handle)
    assert "_booked_note_text" in src and "question = await" not in src


# ── G9: route glitches ───────────────────────────────────────────────────────

def test_a_lifted_form_leaves_a_pointer_not_a_colon():
    answer = 'Here\'s the scope of the recorded calls available for analysis:\n\n:::ui\n[{"id": "call_count", "confirm": true}]\n:::'
    text, lifted = forms.lift(answer, owner="sales_coach", client_group_id=None, about="q")
    assert text == "Here's the scope of the recorded calls available for analysis (form below)." and lifted


def test_a_bare_status_summary_is_dropped():
    assert route.split_summary("Answer.\nSUMMARY: Done")[1] is None
    assert route.split_summary("Answer.\nSUMMARY: 212 calls checked")[1] == "212 calls checked"
    assert route.summarize("Done.") == ""


# ── G10 / G11: grounding by tool routing ─────────────────────────────────────

def _check(reply, *, question, tools_used, agent, offered):
    return g.check(reply, results=[], tools_used=tools_used, steps=[], agent=agent, has_targets_tool=False,
                   question=question, offered=offered)


def test_a_complaint_to_sales_coach_must_read_the_calls_first():
    q = "Why do Aura's clients keep complaining?"
    offered = {"get_objection_patterns", "get_call_recordings_summary"}
    assert _check("They complain.", question=q, tools_used=["get_call_recordings_summary"], agent="sales_coach",
                  offered=offered)
    assert not _check("They complain.", question=q, tools_used=["get_objection_patterns"], agent="sales_coach",
                      offered=offered)
    assert not _check("They complain.", question=q, tools_used=[], agent="media_buyer", offered=offered)


def test_top_ads_must_come_from_the_ranked_tool():
    offered = {"get_top_ads", "get_ad_changes"}
    q = "What are my top 5 ads by spend?"
    assert g.asks_ranked_ads(q) and g.asks_ranked_ads("which ads spent the most last week")
    assert _check("1. A", question=q, tools_used=["get_ad_changes"], agent="media_buyer", offered=offered)
    assert not _check("1. A", question=q, tools_used=["get_top_ads"], agent="media_buyer", offered=offered)
    ranked = "1. Palm Peach ad · £99.93 spend\n2. Sculpt ad · £91.29 spend\n3. Lizzie ad · £86.52 spend"
    assert _check(ranked, question="and?", tools_used=["get_ad_changes"], agent="media_buyer", offered=offered)
    # not offered (yet): no redo it could never satisfy
    assert not _check(ranked, question=q, tools_used=[], agent="media_buyer", offered={"get_ad_changes"})


def test_an_off_topic_ask_is_never_sent():
    assert g.only_off_topic("Is it going to rain in Manchester this weekend?")
    assert not g.only_off_topic("Did the rain hurt Aura's leads this weekend?")


def test_a_finding_that_is_only_outside_what_it_sees_is_not_appended():
    steps = [{"asked_by": "media_buyer", "agent": "birdy", "name": "Birdy", "kind": "orchestrator", "status": "done",
              "answer": "That's outside what I can see."}]
    assert "Birdy found" not in g.fallback("**Aura is down.**", results=[], steps=steps, agent="media_buyer")


def test_a_checklist_task_is_not_a_paid_offer():
    reply = "**Calls fell.**\n\n☐ Wed · Analyze call handling for The Cosmetic Clinic MCR"
    assert forms.ensure_confirm_form(reply, "sales_coach") == reply
