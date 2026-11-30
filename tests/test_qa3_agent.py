"""QA round 3, AGENT group (G1-G14): server-side answer shape, ids, premises, scope, route labels, forms, windows."""

import json
from datetime import date, timedelta
from core.constants import agency_today

from ai import orchestrator as orch
from ai.team import delegation, forms, grounding as g, premise, route
from ai.tools import buyer_tools
from ai.tools.date_args import compare_window_text
from services import full_funnel


# ── G1: health check and kill/scale answers get the bold line and the groups ──

def test_health_lines_bucket_every_client():
    clients = [
        {"client": {"name": "Aura"}, "flags": [{"severity": "critical", "issue": "Account is DISABLED"}]},
        {"client": {"name": "Bodi"}, "flags": [{"severity": "warning", "issue": "Spend cap 90% used"}]},
        {"client": {"name": "Casey"}, "flags": []},
        {"client": {"name": "Dee"}, "flags": [{"severity": "info", "issue": "1 ad set(s) Learning Limited"}]},
    ]
    conns = {"clients": [{"client": {"name": "Ezra"}, "state": "no_access", "active": True, "issue": "token expired"},
                         {"client": {"name": "Old"}, "state": "no_access", "active": False, "issue": "x"}]}
    out = buyer_tools.health_lines(conns, clients, [], [])
    assert out["answer_line"].startswith("**2 clients need action:**") and "Aura (Account is DISABLED)" in out["answer_line"]
    act, watch, fine = out["bucket_line"].split("\n")
    assert act.startswith("Act · 2 — ") and "Ezra (token expired)" in act
    assert watch.startswith("Watch · 1 — Bodi") and fine == "Fine · 2 — Casey, Dee"
    assert "Old" not in out["bucket_line"]


def test_polish_puts_the_answer_line_and_groups_in():
    res = [json.dumps({"answer_line": "**Kill 1, scale 2** of 5 ads.",
                       "bucket_line": "Act · 1 — A · X (kill)\nWatch · 2 — B · Y\nFine · 2 — C · Z (scale)\nToo early · 1"})]
    out = g.polish("### Kill / scale\nHere are the ads.\n\nAct · 3\nWatch · 1\n\n☐ Today · pause A", results=res,
                   agency_chat=True)
    lines = out.split("\n")
    assert lines[0] == "**Kill 1, scale 2** of 5 ads." and "###" not in out
    assert "Act · 3" not in out and "Act · 1 — A · X (kill)" in out and "Too early · 1" in out
    assert out.index("Fine · 2") < out.index("☐ Today")


# ── G2: funnel leak, ready table, empty headings ─────────────────────────────

def _stages(counts):
    return full_funnel.stages_from(counts)[0]


def test_leak_is_the_biggest_fall_against_the_previous_period():
    now = _stages({"leads": 100, "tracked_leads": 90, "contacted": 60, "booked": 6, "won": 2})
    before = _stages({"leads": 100, "tracked_leads": 90, "contacted": 50, "booked": 6, "won": 1})
    leak = full_funnel.leak_vs_previous(now, before)
    # contacted -> booked fell from 12% to 10%; matched -> contacted rose: never the leak
    assert (leak["from"], leak["to"]) == ("Contacted", "Booked") and leak["change_pts"] == -2.0
    fields = full_funnel.with_previous(now, before, "Aura", "2026-11-22", "2026-11-28", "2026-11-15", "2026-11-21")
    assert fields["answer_line"].startswith("**Aura's biggest leak is Contacted → Booked**")
    header = fields["table"].split("\n")[0]
    assert header == "| Stage | 22–28 Nov | 15–21 Nov | Change | Step rate 22–28 Nov | Step rate 15–21 Nov |"
    assert "| Contacted | 60 | 50 | +20% | 66.7% | 55.6% |" in fields["table"]


def test_no_fall_says_the_lowest_step_did_not_get_worse():
    now = _stages({"leads": 100, "tracked_leads": 100, "contacted": 50, "booked": 23})
    before = _stages({"leads": 100, "tracked_leads": 100, "contacted": 50, "booked": 20})
    leak = full_funnel.leak_vs_previous(now, before)
    assert "did not get worse" in leak["basis"]
    assert "No step" in full_funnel.answer_line("Aura", leak, "2026-11-22", "2026-11-28")


def test_polish_swaps_in_the_funnel_table_and_drops_a_wrong_leak():
    leak = {"from": "Contacted", "to": "Booked", "kept_pct": 10, "kept_pct_before": 12, "change_pts": -2}
    res = [json.dumps({"leak": leak, "leak_text": "x", "table": "| Stage | 22–28 Nov |\n|---|---|\n| Leads | 5 |",
                       "answer_line": "**Aura's biggest leak is Contacted → Booked**: 10% kept."})]
    reply = ("Matched → booked is a significant leak (4.3% to 4.6%). Clicks look fine.\n\n### Buckets\n\n"
             "| Client | Leads change |\n|---|---|\n| A | +71 |\n\n☐ Today · call Aura")
    out = g.polish(reply, results=res, agency_chat=True)
    assert out.startswith("**Aura's biggest leak is Contacted → Booked**")
    assert "significant leak" not in out and "Clicks look fine." in out
    assert "| Leads | 5 |" in out and "+71" not in out
    assert "Buckets" not in out


def test_empty_headings_go_but_a_one_line_bold_answer_stays():
    assert g.strip_empty_headings("**Fine.** ok\n\n### Buckets\n\n## Next\n☐ Today · x") == "**Fine.** ok\n\n## Next\n☐ Today · x"
    assert g.strip_empty_headings("**All good**") == "**All good**"


# ── G3: ids ──────────────────────────────────────────────────────────────────

def test_proposal_ids_never_reach_the_owner():
    assert g.strip_internal_ids("The card is waiting; its ID is p_2e34a2500852.") == "The card is waiting."
    assert g.strip_internal_ids("I proposed it (ID: p_2e34a2500852). Approve it below.") == "I proposed it. Approve it below."
    assert g.strip_internal_ids("Proposal p_2e34a2500852 is waiting.") == "The proposal is waiting."
    assert g.strip_internal_ids("A.\n\nB p_2e34a2500852 c.\n\nD") == "A.\n\nB c.\n\nD"
    assert "p_2e34a2500852" not in g.polish("Waiting (p_2e34a2500852).", results=[], agency_chat=False)


# ── G4 is in tests/test_qa2_buyer.py (detail without the lock sentence) ──────

# ── G5: an ask's premise against the asker's own figures ─────────────────────

def test_a_drop_ask_against_rising_figures_is_asked_neutrally():
    results = [json.dumps({"overall": {"changes": {"results": {"value_a": 10, "value_b": 12, "pct_change": 20.0}}},
                           "groups": [{"group_id": "g1", "changes": {"results": {"pct_change": 20.0}}},
                                      {"group_id": "g2", "changes": {"results": {"pct_change": -50.0}}}]})]
    window = {"start_date": "2026-11-16", "end_date": "2026-11-22"}
    q, note = premise.neutral_ask("Explain the drop in leads for Aura last week", results, "g1", "Aura", window)
    assert q.startswith("What changed in the leads for Aura over Mon 2026-11-16 to Sun 2026-11-22?")
    assert "drop" not in q.split("?")[0] and "+20%" in q and note
    # g2's leads did fall: the ask stands
    q2, note2 = premise.neutral_ask("Why did leads drop for Bee?", results, "g2", "Bee", window)
    assert note2 is None and q2 == "Why did leads drop for Bee?"
    # no figures for the metric: unchanged
    assert premise.neutral_ask("Why did calls fall?", results, "g1", "Aura", window)[1] is None


def test_call_trend_change_fields_count_for_calls():
    results = [json.dumps({"change_pct_latest_vs_previous": {"calls": 12.5, "connect_rate": -3},
                           "clients": [{"client_group_id": "g1", "calls_change_pct": 12.5, "calls_change": 9}]})]
    assert premise.changes_for(results, "calls", "g1") == [12.5, 9.0]
    assert premise.changes_for(results, "calls", None) == [12.5]


# ── G6: a new chat's first question only scopes when it is about one client ──

def test_agency_questions_keep_a_new_chat_all_clients():
    assert orch.one_client_question("why did Aura's leads drop last week?")
    assert not orch.one_client_question("how are my clients doing, and why did Aura drop?")
    assert not orch.one_client_question("which accounts need attention? Aura looks odd")
    assert not orch.one_client_question("compare Aura with the others")


# ── G7: route label from the real outcome ────────────────────────────────────

def test_a_refused_duplicate_metric_is_not_proposed_on_the_route():
    refused = json.dumps({"ok": False, "error": "That is the same formula as your existing custom metric 'CPA' (x)."})
    assert route.tool_entry("create_custom_metric", None, refused)["label"] == \
        "Checked a custom metric: already exists as CPA"
    assert route.tool_entry("create_custom_metric", None, json.dumps({"ok": True, "proposed": True}))["label"] == \
        "Proposed a custom metric"
    assert route.outcome_label("create_alert", json.dumps({"ok": True, "already_waiting": True})) == \
        "Checked an alert: already waiting for approval"
    assert route.outcome_label("get_ad_changes", refused) is None


# ── G8: compares state their dates ───────────────────────────────────────────

def test_compare_window_text_and_the_reply_states_it():
    # in words, never ISO (QA5 A3)
    assert compare_window_text("2026-11-23", "2026-11-23", "2026-11-16", "2026-11-16") == \
        "Mon 23 Nov 2026 against Mon 16 Nov 2026"
    res = [json.dumps({"window_text": "Mon 23 Nov 2026 against Mon 16 Nov 2026"})]
    out = g.polish("**Calls fell -30%** on Monday.", results=res, agency_chat=True)
    assert out.split("\n")[2] == "Dates: Mon 23 Nov 2026 against Mon 16 Nov 2026."
    said = "**Calls fell -30%** on 23 Nov against 16 Nov."
    assert g.polish(said, results=res, agency_chat=True) == said


def test_compare_tools_window_text_from_presets_and_windows():
    from ai.tools.compare_tools import window_text_for
    assert window_text_for({"window_a": {"start": "2026-11-09", "end": "2026-11-15"},
                            "window_b": {"start": "2026-11-16", "end": "2026-11-22"}}) == \
        "Mon 16 – Sun 22 Nov 2026 against Mon 9 – Sun 15 Nov 2026"
    assert window_text_for({}, start_a="2026-11-16", end_a="2026-11-16", start_b="2026-11-23", end_b="2026-11-23") == \
        "Mon 23 Nov 2026 against Mon 16 Nov 2026"


# ── G9: delegated findings ───────────────────────────────────────────────────

ANSWER = ("During 2026-11-01 to 2026-11-28, Aura's calls fell 34% to 120 calls. Answered fell 20%. "
          "Here are the key findings:\n- one\n- two")


def test_findings_are_whole_sentences_with_no_dangling_lead_in():
    assert g.finding_text(ANSWER) == ("During 2026-11-01 to 2026-11-28, Aura's calls fell 34% to 120 calls. "
                                      "Answered fell 20%.")
    assert g.finding_text("Here are the key findings:\n- calls 5") == ""
    assert not g.finding_text("x" * 500).endswith("x" * 3) or len(g.finding_text("x" * 500)) == 0


def test_findings_already_used_are_not_appended():
    steps = [{"asked_by": "media_buyer", "status": "done", "answer": ANSWER, "kind": "main", "name": "Birdy",
              "agent": "birdy"}]
    used = "Aura's calls fell 34% to 120 in November."
    assert g.fallback(used, results=[ANSWER], steps=steps, agent="media_buyer") == used
    out = g.fallback("Spend is steady.", results=[ANSWER], steps=steps, agent="media_buyer")
    assert out.endswith("**Birdy found:** During 2026-11-01 to 2026-11-28, Aura's calls fell 34% to 120 calls. "
                        "Answered fell 20%.")


# ── G10: call counts on a follow-up, and "cutoff" ────────────────────────────

def test_ungrounded_call_counts_go_silently():
    out = g.fallback("Aura made 456 calls. Spend rose.", results=[], steps=[], agent="sales_coach")
    assert out == "Spend rose." and "couldn't check" not in out


def test_earlier_turns_ground_call_counts():
    assert g.ungrounded_call_counts("Aura made 456 calls.", ["earlier reply: Aura made 456 calls"]) == []


def test_cutoff_means_resend():
    for m in ("yo cutoff", "you got cut off", "finish it", "it was cut off?"):
        assert orch.asks_for_resend(m), m
    assert not orch.asks_for_resend("why did calls drop at Aura last week compared with the week before that?")
    assert not orch.asks_for_resend("[UI_RESPONSE] {}")


# ── G11: a nested agent's form ───────────────────────────────────────────────

FORM = ':::ui\n[{"id": "call_count", "type": "radio", "options": ["5", "10", "15"], "confirm": true}]\n:::'


def test_a_nested_form_is_lifted_attached_and_forwarded():
    text, lifted = forms.lift(f"I can analyse calls.\n\n{FORM}", owner="sales_coach", client_group_id="g1",
                              about="why complaints")
    assert text == "I can analyse calls." and len(lifted) == 1 and ":::ui" not in text
    field = json.loads(lifted[0].split("\n")[1])[0]
    assert field[forms.OWNER_KEY] == "sales_coach" and field[forms.CLIENT_KEY] == "g1"
    reply = forms.attach("Sales Coach can review calls. You can choose to review 5, 10, or 15 calls. Let me know "
                         "your preference.", lifted)
    assert "Let me know" not in reply and "choose to review" not in reply and reply.endswith(":::")
    fwd = forms.forwarded('[UI_RESPONSE] {"call_count": "10"}', reply, "media_buyer")
    assert fwd["agent"] == "sales_coach" and fwd["values"] == {"call_count": "10"} and fwd["client_group_id"] == "g1"
    assert forms.forwarded('[UI_RESPONSE] {"call_count": "10"}', reply, "sales_coach") is None
    assert forms.forwarded("10 please", reply, "media_buyer") is None


def test_the_forwarded_press_counts_as_the_owner_choosing():
    from ai.team import user_turn
    user_turn.set_message('[UI_RESPONSE] {"call_count": "10"}', FORM)
    assert user_turn.form_offered.get() is True


# ── G12: complaints are answered from the calls ──────────────────────────────

def test_complaint_asks_read_the_calls_first():
    assert "get_objection_patterns" in delegation.complaint_text("why do their clients keep complaining?")
    assert delegation.complaint_text("how many calls last week?") == ""


# ── G13: windows end yesterday; month to date against the same days ──────────

def test_windows_end_yesterday_and_month_to_date_compares_same_days():
    today = agency_today()
    w = delegation._complete_days({"start_date": (today - timedelta(days=5)).isoformat(),
                                   "end_date": today.isoformat()})
    assert w["end_date"] == (today - timedelta(days=1)).isoformat()
    assert delegation._complete_days({"start_date": today.isoformat(), "end_date": today.isoformat()})["end_date"] \
        == today.isoformat()
    assert delegation.previous_for(date(2026, 11, 1), date(2026, 11, 28)) == (date(2026, 10, 1), date(2026, 10, 28))
    assert delegation.previous_for(date(2026, 3, 1), date(2026, 3, 30)) == (date(2026, 2, 1), date(2026, 2, 28))
    assert delegation.previous_for(date(2026, 11, 16), date(2026, 11, 22)) == (date(2026, 11, 9), date(2026, 11, 15))
    assert "2026-10-01..2026-10-28" in delegation.change_text({"start_date": "2026-11-01", "end_date": "2026-11-28"},
                                                              "why did calls drop")


# ── G14: every tool has a human label ────────────────────────────────────────

def test_every_tool_has_a_route_label():
    import main  # noqa: F401  registers every tool
    from ai.team import definitions as defs
    from ai.tools.registry import registry
    names = set(registry.get_tool_names())
    for agent in defs.AGENT_KEYS:
        for nested in (False, True):
            for one in (False, True):
                names |= set(defs.tool_names(agent, nested=nested, one_client=one))
    missing = sorted(n for n in names if n not in route.TOOL_LABELS and not n.startswith("ask_"))
    assert missing == []
    assert route.tool_label("get_ad_changes") == "Ad changes"


def test_ready_lines_survive_truncation_and_groups_go_before_a_bulleted_checklist():
    from ai.tools import result_shaping
    big = {"answer_line": "**2 clients need action:** A; B.", "bucket_line": "Act · 2 — A\nWatch · 1 — C\nFine · 9",
           "clients": ["x" * 200] * 200}
    out = json.loads(result_shaping.serialize_with_truncation(big))
    assert out["_truncated"] and out["answer_line"] == big["answer_line"] and out["bucket_line"] == big["bucket_line"]
    reply = g.polish("**2 clients need action.**\n\n### Checklist\n- ☐ Today · fix A",
                     results=[json.dumps(out)], agency_chat=True)
    assert reply.index("Fine · 9") < reply.index("- ☐ Today")


def test_no_step_is_called_a_leak_when_none_got_worse():
    leak = {"from": "Leads matched in Birdy", "to": "Booked", "kept_pct": 5.5, "kept_pct_before": 5.1,
            "change_pts": 0.4, "basis": "no step rate fell against the previous period: this is the lowest"}
    reply = ("**No step got worse.**\n\nThe biggest leak is from Leads matched in Birdy to Booked, with 5.5% kept, "
             "slightly better than 5.1%. Bookings held.")
    out, dropped = g.strip_wrong_leaks(reply, leak)
    assert dropped and "biggest leak" not in out and "Bookings held." in out


def test_the_live_g5_ask_is_rewritten():
    results = [json.dumps({"groups": [{"group_id": "g1", "changes": {"results": {"pct_change": 17.39}}}]})]
    q = ("Explain the drop in leads for Aura from the calls side over the last 7 days. Leads increased by 17.39% "
         "from 23 to 27, but we need to understand the calls.")
    new, note = premise.neutral_ask(q, results, "g1", "Aura", None)
    assert note and new.startswith("What changed in the leads for Aura") and "drop in leads" not in new


def test_a_paid_offer_in_words_gets_the_confirm_form():
    reply = ("Nothing cached shows why. I can proceed with a paid analysis of the call recordings. Let me know how "
             "many calls you'd like to analyze.")
    out = forms.ensure_confirm_form(reply, "sales_coach")
    assert out.endswith(":::") and '"confirm": true' in out and "Let me know" not in out
    passed_on = forms.ensure_confirm_form(reply, "media_buyer", "g1")
    fwd = forms.forwarded('[UI_RESPONSE] {"call_count": "5"}', passed_on, "media_buyer")
    assert fwd["agent"] == "sales_coach" and fwd["client_group_id"] == "g1"
    text, lifted = forms.lift(out, owner="sales_coach", client_group_id="g1", about="q")
    assert lifted and ":::ui" not in text


def test_a_reply_that_says_the_same_gets_no_birdy_found():
    steps = [{"asked_by": "media_buyer", "status": "done", "kind": "main", "name": "Birdy", "agent": "birdy",
              "answer": "That's outside what I can see. I don't have access to call content or transcripts."}]
    reply = ("That's outside what I can see. I don't have access to call content or transcripts. Check with "
             "Sales Coach.")
    assert g.fallback(reply, results=[], steps=steps, agent="media_buyer") == reply


def test_their_clients_is_still_one_client_and_birdy_passes_complaints_on():
    assert orch.one_client_question("why in calls do Aura's clients keep complaining?")
    assert "ask_sales_coach" in delegation.complaint_text("why do Aura's clients complain?", "birdy")


def test_the_same_confirm_lifted_twice_shows_once():
    _, a = forms.lift(FORM, owner="sales_coach", client_group_id="g1", about="q\n(defs)")
    _, b = forms.lift(FORM, owner="sales_coach", client_group_id=None, about="other")
    out = forms.attach("Sales Coach can analyse calls.", a + b)
    assert out.count(":::ui") == 1 and "(defs)" not in out
    assert forms.ensure_confirm_form("I can run a paid analysis.", "birdy", "g1", lifted=a) == "I can run a paid analysis."
