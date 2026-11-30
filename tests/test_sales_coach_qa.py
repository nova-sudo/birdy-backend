"""
tests/test_sales_coach_qa.py
----------------------------
Sales Coach fixes from the QA brief (briefs/2026-11-29-agent-qa-findings.md, S1-S20). In-memory Mongo only;
no model, Whisper, Hot Prospector or Slack call is made (the model is a fake, the summarizer is patched).
"""

import json
from core.constants import agency_today
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from ai.team import user_turn
from ai.tools import call_analysis_tools as cat
from ai.tools import coach_tools as ct
from ai.tools import hp_tools
from services import call_analysis_service as cas
from services import call_grading as cg

U = "owner@example.com"
G1, G2, G3 = "g1", "g2", "g3"
TODAY = agency_today()


def _d(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


@pytest.fixture(autouse=True)
def _no_turn():
    """Every test starts with no owner message and no sub-agent budget."""
    t1 = user_turn.current_user_message.set(None)
    t2 = user_turn.paid_budget.set(None)
    yield
    user_turn.current_user_message.reset(t1)
    user_turn.paid_budget.reset(t2)


async def _groups(db):
    await db["client_groups"].insert_many([
        {"user_id": U, "id": G1, "name": "Aura", "ghl_location_id": "loc1", "call_log_provider": "hotprospector"},
        {"user_id": U, "id": G2, "name": "Cloud Nine", "ghl_location_id": "loc2", "call_log_provider": "hotprospector"},
        {"user_id": U, "id": G3, "name": "No Dialler", "ghl_location_id": "loc3", "call_log_provider": "none"},
        {"user_id": U, "id": "g4", "name": "Gone", "ghl_location_id": "loc4", "client_status": "Inactive"},
    ])


async def _calls(db, rows, loc="loc1"):
    now = datetime.utcnow()
    docs = []
    for i, c in enumerate(rows):
        docs.append({"user_id": U, "location_id": loc, "source": "hotprospector", "source_event_id": f"{loc}-{i}",
                     "started_at": now - timedelta(days=c.get("days_ago", 1), minutes=i),
                     "direction": c.get("direction", "outbound"), "duration_seconds": c.get("duration", 180),
                     "recording_url": c.get("url", f"https://rec.example/{loc}/{i}.mp3"),
                     "raw_payload": {"caller_name": c.get("agent", "Alice"), "lead_name": f"Lead {i}"},
                     **({"transcript": c["transcript"]} if "transcript" in c else {}),
                     **({"batch_analysis": c["analysis"]} if "analysis" in c else {})})
    res = await db["call_logs"].insert_many(docs)
    return res.inserted_ids


# ── S1: paid analysis needs the owner's choice of a number ─────────────────────

def test_chosen_call_count_reads_only_what_the_owner_sent():
    pick = lambda m: user_turn.chosen_call_count(15, message=m)  # noqa: E731
    assert pick('[UI_RESPONSE] {"call_count": "10"}') == (10, "form")
    assert pick('[UI_RESPONSE] {"focus": "objections", "how_many": 5}') == (5, "form")
    assert pick('[UI_RESPONSE] {"focus": "objections"}')[0] is None
    assert pick('[UI_RESPONSE] {"call_count": "50"}')[0] is None              # over the cap is no choice
    # QA2 A4: typed text never starts paid work, only the form's confirm button
    assert pick("yes, analyze 5 calls") == (None, "typed_not_accepted")
    assert pick("yes, confirmed: analyse 5 calls now") == (None, "typed_not_accepted")
    assert pick("10") == (None, "typed_not_accepted")
    assert pick("only use the already transcribed ones")[0] is None          # the S2 message
    assert pick("don't analyze 5 calls")[0] is None
    assert pick("compare 5 and 10")[0] is None                               # two numbers: not a choice
    approval = ('[APPROVED_PROPOSAL] The owner approved this change...\n<<<\n'
                + json.dumps({"title": "t", "kind": "analyze_call_recordings", "payload": {"limit": 7}}) + "\n>>>")
    assert pick(approval) == (7, "approved_proposal")
    other = approval.replace("analyze_call_recordings", "create_alert")
    assert pick(other)[0] is None
    assert user_turn.chosen_call_count(15) == (None, "no_user_message")


async def test_chat_analysis_refuses_a_model_set_confirmed_without_the_owner(mock_db, monkeypatch, caplog):
    ran = []

    async def fake_analyze(*a, **kw):
        ran.append(kw)
        return {"calls": [], "counts": {}}
    monkeypatch.setattr(cat.call_analysis_service, "analyze_calls", fake_analyze)
    # the model says confirmed, but the owner's message was a question, not a number
    user_turn.set_message("why are my calls not booking?")
    out = await cat.chat_analyze_call_recordings(mock_db, U, G1, "why", confirmed=True, limit=5)
    assert out["error"] == "owner_confirmation_required" and not ran
    assert "call_count" in out["message"] and "confirm" in out["message"]
    # a delegated or scheduled run has no owner message at all
    user_turn.set_message(None)
    assert (await cat.chat_analyze_call_recordings(mock_db, U, G1, "why", confirmed=True))["why"] == "no_user_message"
    # the form answer chose 10: the batch is 10, whatever limit the model passed
    user_turn.set_message('[UI_RESPONSE] {"call_count": "10"}')
    with caplog.at_level("INFO"):
        out = await cat.chat_analyze_call_recordings(mock_db, U, G1, "why", confirmed=True, limit=15)
    assert ran[-1]["limit"] == 10 and out["confirmed_by"] == {"how": "form", "calls": 10}
    assert "trigger=form" in caplog.text and "accepted=True" in caplog.text
    # without confirmed it never runs
    assert (await cat.chat_analyze_call_recordings(mock_db, U, G1, "why"))["error"] == "confirmation_required"


def test_registry_runs_the_checked_analysis():
    from ai.tools.registry import ToolRegistry
    import ai.tools.call_analysis_tools as mod
    reg = ToolRegistry()
    orig = mod.registry
    mod.registry = reg
    try:
        mod.register_call_analysis_tools()
    finally:
        mod.registry = orig
    assert reg._tools["analyze_call_recordings"]["executor"] is mod.chat_analyze_call_recordings
    assert {"get_call_transcripts", "get_call_analyses"} <= set(reg._tools)


# ── S2 / S11: cached transcripts and stored analyses are free ─────────────────

async def test_transcripts_are_read_from_the_cache_without_paying(mock_db, monkeypatch):
    await _groups(mock_db)
    await _calls(mock_db, [{"transcript": "Agent: hi " * 400}, {"transcript": "short call"}, {}])
    monkeypatch.setattr(cas, "OPENAI_API_KEY", None)        # nothing could be transcribed anyway
    out = await cat.get_call_transcripts(mock_db, U, G1, preset="last_7d", limit=5)
    assert out["transcribed_in_window"] == 2 and out["shown"] == 2 and out["recorded_not_transcribed"] == 1
    assert out["cost"].startswith("none")
    assert sum(len(c["transcript"]) for c in out["calls"]) <= cat.TRANSCRIPT_BUDGET_CHARS
    assert any(c.get("cut") for c in out["calls"])
    # one call in full by id
    one = await cat.get_call_transcripts(mock_db, U, G1, call_ids=[out["calls"][1]["call_id"]])
    assert one["shown"] == 1 and one["calls"][0]["transcript"] == "short call"


def test_parse_summary_reads_outcome_and_objections():
    text = ('The lead liked the offer but balked at the price.\nOUTCOME: callback_promised\n'
            'OBJECTIONS: price "it\'s too much for me"; needs to ask partner "I need to check with my husband"')
    p = cas.parse_summary(text)
    assert p["outcome"] == "callback_promised" and p["summary"].startswith("The lead liked")
    assert p["objections"] == [{"label": "price", "quote": "it's too much for me"},
                               {"label": "needs to ask partner", "quote": "I need to check with my husband"}]
    assert cas.parse_summary("x\nOUTCOME: voicemail\nOBJECTIONS: none")["objections"] == []


async def test_analysis_is_stored_and_read_back_in_any_chat(mock_db, monkeypatch):
    await _groups(mock_db)
    await _calls(mock_db, [{"transcript": "hello there"}, {"transcript": "hi again"}])
    monkeypatch.setattr(cas, "OPENAI_API_KEY", "test-key")

    async def fake_summarize(client, transcript, focus, meta):
        return ('Lead wanted a cheaper option.\nOUTCOME: not_interested\nOBJECTIONS: price "too expensive"', 10, 5)
    monkeypatch.setattr(cas, "_summarize_one", fake_summarize)
    out = await cas.analyze_calls(mock_db, U, G1, "why no bookings", limit=2, preset="last_7d")
    assert out["counts"]["analyzed"] == 2 and out["calls"][0]["outcome"] == "not_interested"
    assert out["calls"][0]["objections"] == ["price"]
    stored = await cat.get_call_analyses(mock_db, U)               # another chat, every client
    assert stored["total"] == 2 and stored["calls"][0]["outcome"] == "not_interested"
    assert stored["calls"][0]["asked"] == "why no bookings" and stored["cost"].startswith("none")
    assert (await cat.get_call_analyses(mock_db, U, outcome="appointment_set"))["total"] == 0


# ── S5: answered is a real conversation, the Members tab's rule ───────────────

def test_answered_needs_thirty_seconds():
    from services.hp_service import _compute_call_stats_all_presets, _compute_daily_call_series
    iso = datetime.utcnow().replace(microsecond=0).isoformat()
    calls = [{"call_time_iso": iso, "duration": d, "call_status": "outbound"} for d in (0, 5, 29, 30, 300)]
    stats = _compute_call_stats_all_presets(calls, 10)["maximum"]
    assert stats["total_calls"] == 5 and stats["answered_calls"] == 2       # voicemail (5s, 29s) is not answered
    assert stats["total_talk_min"] == round((5 + 29 + 30 + 300) / 60, 1)    # talk time still counts every call
    assert _compute_daily_call_series(calls)[0]["answered"] == 2


# ── S6: explicit dates, weekdays, impossible dates ────────────────────────────

async def _daily(db):
    rows = [{"date": _d(n), "calls": 10 + n, "answered": 2, "inbound": 0, "outbound": 10 + n, "transfers": 0,
             "talk_time": 5} for n in range(0, 30)]
    await db["client_groups"].update_one({"id": G1}, {"$set": {"hp_daily_calls": rows}})


async def test_call_trend_compares_two_named_days(mock_db):
    await _groups(mock_db)
    await _daily(mock_db)
    last_monday = TODAY - timedelta(days=(TODAY.weekday() or 7))
    before = last_monday - timedelta(days=7)
    out = await hp_tools.get_call_trend(mock_db, U, start_date=last_monday.isoformat(),
                                        compare_start_date=before.isoformat())
    p0, p1 = out["periods"]
    assert p0["since"] == p0["until"] == last_monday.isoformat() and p0["from"].startswith("Mon ")
    assert p1["since"] == before.isoformat() and p1["from"].startswith("Mon ")
    assert p0["calls"] == 10 + (TODAY - last_monday).days and out["today"].startswith(TODAY.strftime("%a"))
    # back-to-back windows from an explicit one
    span = await hp_tools.get_call_trend(mock_db, U, start_date=_d(13), end_date=_d(7), periods=2)
    assert [p["since"] for p in span["periods"]] == [_d(13), _d(20)]


async def test_impossible_dates_are_errors_not_fallbacks(mock_db):
    await _groups(mock_db)
    await _daily(mock_db)
    bad = await hp_tools.get_call_trend(mock_db, U, start_date="2026-11-31")
    assert "not a real date" in bad["error"]
    assert "before start_date" in (await hp_tools.get_call_trend(mock_db, U, start_date=_d(1), end_date=_d(5)))["error"]
    assert "same length" in (await hp_tools.get_call_trend(mock_db, U, start_date=_d(3), end_date=_d(1),
                                                           compare_start_date=_d(9)))["error"]
    assert "future" in (await hp_tools.get_call_center_stats(mock_db, U, start_date=(TODAY + timedelta(days=3)).isoformat()))["error"]
    with pytest.raises(ValueError, match="not a real date"):
        cas._window_bounds(None, "2026-11-31", None)


async def test_call_center_stats_for_explicit_dates_sum_the_dashboard_rows(mock_db):
    await _groups(mock_db)
    await _daily(mock_db)
    out = await hp_tools.get_call_center_stats(mock_db, U, start_date=_d(2), end_date=_d(1))
    row = out["call_center"][0]
    assert row["total_calls"] == 12 + 11 and row["answered_calls"] == 4
    assert out["window"]["days"] == 2 and "30s" in out["note"]


async def test_mcp_call_center_stats_passes_dates(mock_db, set_current_user, monkeypatch):
    from unittest.mock import AsyncMock
    from ai.mcp import hp_mcp
    set_current_user(U)
    m = AsyncMock(return_value={"call_center": []})
    monkeypatch.setattr("ai.tools.hp_tools.get_call_center_stats", m)
    await hp_mcp.get_call_center_stats.fn(start_date="2026-11-03", end_date="2026-11-09")
    assert m.await_args.kwargs["start_date"] == "2026-11-03" and m.await_args.kwargs["end_date"] == "2026-11-09"


# ── S7 / S8: recordings summary across clients, labelled, with the dashboard total ─

async def test_recordings_summary_for_every_client_and_the_gap(mock_db):
    await _groups(mock_db)
    await _daily(mock_db)
    await _calls(mock_db, [{"duration": 10}, {}, {}])
    await _calls(mock_db, [{}], loc="loc2")
    one = await cat.get_call_recordings_summary(mock_db, U, G1, preset="last_7d")
    assert one["matching_calls"] == 2 and "recorded calls" in one["counts_note"]
    assert one["dashboard_total_calls"] > 2 and "gap_note" in one          # the dashboard counts every call
    every = await cat.get_call_recordings_summary(mock_db, U, preset="last_7d")
    assert every["total_clients"] == 2 and every["totals"]["with_recording"] == 3


async def test_sales_outcomes_compare_and_explicit_dates(mock_db):
    from ai.team import sales_coach as sc
    from ai.team.setup import TEAM_AGENTS
    await _groups(mock_db)
    await mock_db[TEAM_AGENTS].insert_one({"_id": f"sales_coach:{U}", "user_id": U, "key": "sales_coach", "settings": {
        "client_group_ids": [G1], "outcomes": {"booked": {"kind": "tag", "value": "Booked", "label": "Booked"}}}})
    await mock_db["ghl_contacts"].insert_many(
        [{"user_id": U, "client_group_id": G1, "contact_data": {"dateAdded": _d(2) + "T10:00:00Z", "tags": ["booked"]}}
         for _ in range(2)]
        + [{"user_id": U, "client_group_id": G1, "contact_data": {"dateAdded": _d(9) + "T10:00:00Z", "tags": ["Booked"]}}
           for _ in range(4)])
    out = await sc.get_sales_outcomes(mock_db, U, start_date=_d(6), end_date=_d(0), compare=True)
    row = out["clients"][0]
    assert row["booked"]["count"] == 2 and row["previous"]["booked"]["count"] == 4
    assert row["change_pct"]["booked"] == -50.0 and out["previous_window"]["end"] == _d(7)
    assert "error" in await sc.get_sales_outcomes(mock_db, U, start_date="2026-02-30")


# ── S9: speed to lead: first outbound call, median and p90, enough leads ───────

async def test_speed_is_per_lead_median_and_p90(mock_db):
    """QA round 2, C1: HotProspector's speed_to_lead is in minutes and reads 1 when the lead reached it at the
    first call, so the median came out "0 min". Speed is from the CRM's dateAdded to the first outbound call."""
    from ai.team import sales_coach as sc
    from zoneinfo import ZoneInfo
    added = datetime(TODAY.year, TODAY.month, TODAY.day, 8, 0) - timedelta(days=1)
    waits = (60, 120, 180, 240, 300, 649_104)                       # seconds; one lead waited 7.5 days
    contacts, hp = [], []
    for i, w in enumerate(waits + (None, None)):                    # two more leads nobody called
        contacts.append({"user_id": U, "client_group_id": G1, "match_keys": [f"phone:{i}"],
                         "contact_data": {"dateAdded": added.isoformat() + "Z"}})
        if w is None:
            continue
        local = (added + timedelta(seconds=w)).replace(tzinfo=__import__("datetime").timezone.utc).astimezone(
            ZoneInfo(sc.HP_TZ)).replace(tzinfo=None)
        hp.append({"user_id": U, "ghl_location_id": "loc1", "match_keys": [f"phone:{i}"], "lead_data": {"call_logs": [
            {"call_time_iso": local.isoformat(), "speed_to_lead": 1, "call_status": "outbound"},
            {"call_time_iso": (local + timedelta(days=1)).isoformat(), "speed_to_lead": 1440, "call_status": "outbound"},
        ]}})
    await mock_db["ghl_contacts"].insert_many(contacts)
    await mock_db["hotprospector_leads"].insert_many(hp)
    out = await sc._speed(mock_db, U, {"id": G1, "ghl_location_id": "loc1"}, 5, _d(1), _d(0))
    assert out["leads"] == 8 and out["leads_called"] == 6 and out["leads_not_called"] == 2 and out["n"] == 6
    assert out["median_minutes"] == 3.5 and out["median"] == "4 min"
    assert out["p90_minutes"] > 60 * 24 and "d" in out["p90"] and out["meets_target"] is True
    assert out["within_target"] == 5 and out["within_target_pct"] == 62.5      # of all 8 leads, not the 6 called
    # A client set to "no call centre" has no speed at all.
    none = await sc._speed(mock_db, U, {"id": G1, "ghl_location_id": "loc1", "call_log_provider": "none"}, 5,
                           _d(1), _d(0))
    assert none["leads"] is None and "no call centre" in none["note"]


# ── S4: per rep ───────────────────────────────────────────────────────────────

async def test_rep_stats_from_the_members_store_with_a_trend(mock_db, monkeypatch):
    async def no_hp(db, user_id, client):
        return ct._NoLiveHp(), False
    monkeypatch.setattr(ct, "_hp_integration", no_hp)
    rows = []
    for n in range(3, 17):
        for name, (out_c, ans) in {"Tabby": (100, 20 if n < 10 else 40), "El": (50, 10)}.items():
            rows.append({"user_id": U, "date": _d(n), "agentId": name, "agentName": name, "metrics": {
                "outboundCall": str(out_c), "inboundCall": "0", "answered_calls": str(ans), "talkMin": "30",
                "Appts": "1", "convos": "3"}})
    await mock_db["hotprospector_member_daily"].insert_many(rows)
    out = await ct.get_rep_stats(mock_db, U, start_date=_d(9), end_date=_d(3))
    tabby = next(r for r in out["reps"] if r["rep"] == "Tabby")
    assert tabby["calls"] == 700 and tabby["answered"] == 140 and tabby["answer_rate"] == 20.0
    assert tabby["bookings"] == 7 and tabby["talk_min"] == 210
    assert tabby["vs_previous"]["answer_rate_pts"] == -20.0
    assert "Members tab" in out["source"] and "yesterday" in out["note"]
    assert "not a real date" in (await ct.get_rep_stats(mock_db, U, start_date="2026-11-31"))["error"]


async def test_rep_stats_for_one_client_use_its_call_log(mock_db):
    await _groups(mock_db)
    await _calls(mock_db, [{"agent": "Tabby", "duration": 10}, {"agent": "Tabby", "duration": 200},
                           {"agent": "El", "duration": 45}])
    await _calls(mock_db, [{"agent": "Tabby", "duration": 300}], loc="loc2")
    out = await ct.get_rep_stats(mock_db, U, preset="last_7d", group_ids=[G1], trend=False)
    tabby = next(r for r in out["reps"] if r["rep"] == "Tabby")
    assert tabby["calls"] == 2 and tabby["answered"] == 1 and tabby["bookings"] is None
    assert "call log" in out["source"]


# ── S12: one client set, one reach ────────────────────────────────────────────

def test_cohort_funnel_carries_reach():
    from integrations.gohighlevel import compute_cohort_funnel
    contacts = [{"contact_data": {"dateAdded": "2026-11-02"}, "match_keys": ["p:1"]},
                {"contact_data": {"dateAdded": "2026-11-02", "opportunities": [{"status": "open"}]}, "match_keys": ["p:2"]},
                {"contact_data": {"dateAdded": "2026-11-03"}, "match_keys": ["p:3"]},
                {"contact_data": {"dateAdded": "2026-11-03"}, "match_keys": ["p:4"]}]
    f = compute_cohort_funnel(contacts, {"p:1", "p:3"}, "2026-11-01", "2026-11-07")
    assert f["called"] == 2 and f["in_crm"] == 1 and f["reach_pct"] == 50.0        # not 200% of in_crm
    assert compute_cohort_funnel([], set(), None, None)["reach_pct"] is None


async def test_lead_reach_lists_every_call_centre_client_lowest_first(mock_db):
    await _groups(mock_db)
    await mock_db["client_groups"].update_one({"id": G1}, {"$set": {"ghl_funnel_cache.last_7d": {"leads": 40, "called": 30}}})
    await mock_db["client_groups"].update_one({"id": G2}, {"$set": {"ghl_funnel_cache.last_7d": {"leads": 20, "called": 0}}})
    await mock_db["client_groups"].update_one({"id": G3}, {"$set": {"ghl_funnel_cache.last_7d": {"leads": 9, "called": 0}}})
    out = await ct.get_lead_reach(mock_db, U, preset="last_7d")
    assert [c["name"] for c in out["clients"]] == ["Cloud Nine", "Aura"]        # 0% first; no dialler, inactive out
    assert out["clients"][0]["reach_pct"] == 0.0 and out["totals"]["reach_pct"] == 50.0


# ── S13 / S16: grading ────────────────────────────────────────────────────────

TRANSCRIPT = ("Agent: Hi Sarah, it's Tabby from Aura, is now a good time? Lead: yes go on. Agent: what made you "
              "enquire about the treatment? Lead: I want my skin to look better before the wedding but it's too "
              "expensive for me. Agent: I understand, we have a payment plan. Shall we book you in Thursday at 3pm? "
              "Lead: okay Thursday works. " * 3)


class _FakeOpenAI:
    def __init__(self, reply):
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.reply = reply

    async def _create(self, **kw):
        self.calls += 1
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(self.reply)))],
                               usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=100))


GRADE = {"scores": {
    "opening": {"score": 8, "quote": "Hi Sarah, it's Tabby from Aura, is now a good time?", "note": "clear"},
    "discovery": {"score": 7, "quote": "what made you enquire about the treatment?"},
    "objection_handling": {"score": 6, "quote": "we have a payment plan"},
    "booking_attempt": {"score": 9, "quote": "Shall we book you in Thursday at 3pm?"},
    "compliance": {"score": 10, "quote": "I promise you will look ten years younger"}},   # not in the call
    "booked": True, "objections": [{"label": "Price", "quote": "it's too expensive for me"}],
    "coaching": "Ask about the wedding date earlier."}


async def _gradeable_calls(db):
    await _groups(db)
    return await _calls(db, [
        {"transcript": TRANSCRIPT, "duration": 300, "agent": "Tabby"},
        {"transcript": TRANSCRIPT, "duration": 64, "agent": "Tabby"},                  # the 64s "can't talk" call
        {"transcript": "Hi, you've reached Jo, please leave a message after the tone. Hi Jo, it's El from Aura, "
                       "call us back about your voucher.", "duration": 200, "agent": "El",
         "analysis": {"outcome": "voicemail"}},
        {"transcript": "Lead: can't talk", "duration": 150, "agent": "El"},
    ])


async def test_grading_previews_skips_short_calls_and_needs_the_owner(mock_db, monkeypatch):
    await _gradeable_calls(mock_db)
    fake = _FakeOpenAI(GRADE)
    monkeypatch.setattr(cg, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("openai.AsyncOpenAI", lambda **kw: fake)
    preview = await ct.grade_calls(mock_db, U, G1)
    assert preview["error"] == "confirmation_required" and preview["eligible_calls"] == 1
    assert preview["skipped"] == {"shorter than 2 minutes": 1, "did not reach the lead (voicemail)": 1,
                                  "too little was said to grade": 1}
    assert preview["estimated_credits"] == cg.GRADE_CREDITS_PER_CALL and fake.calls == 0
    user_turn.set_message("why is Tabby not booking?")
    refused = await ct.grade_calls(mock_db, U, G1, confirmed=True)
    assert refused["error"] == "owner_confirmation_required" and fake.calls == 0


async def test_grading_scores_with_quotes_and_is_stored(mock_db, monkeypatch):
    await _gradeable_calls(mock_db)
    fake = _FakeOpenAI(GRADE)
    charged = []

    async def fake_usage(db, user_id, **kw):
        charged.append(kw)
    monkeypatch.setattr(cg, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("openai.AsyncOpenAI", lambda **kw: fake)
    monkeypatch.setattr("credits.record_usage", fake_usage)
    user_turn.set_message('[UI_RESPONSE] {"call_count": "5"}')
    out = await ct.grade_calls(mock_db, U, G1, confirmed=True)
    assert out["graded"] == 1 and out["graded_now"] == 1 and fake.calls == 1
    call = out["calls"][0]
    assert call["scores"]["booking_attempt"] == {"score": 9, "quote": "Shall we book you in Thursday at 3pm?", "note": ""}
    assert call["scores"]["compliance"]["score"] is None                      # its quote is not in the call
    assert call["scores"]["compliance"]["note"] == "no evidence in the call"
    assert call["overall"] == 7.5 and out["by_rep"][0]["rep"] == "Tabby"
    assert charged and charged[0]["feature"] == "call_grading"
    # again: read back, not paid again
    again = await ct.grade_calls(mock_db, U, G1, confirmed=True)
    assert again["graded_now"] == 0 and fake.calls == 1
    grades = await ct.get_call_grades(mock_db, U, group_id=G1)
    assert grades["graded"] == 1 and grades["lowest_calls"][0]["evidence"]["opening"].startswith("Hi Sarah")
    patterns = await ct.get_objection_patterns(mock_db, U, group_id=G1)
    # The graded call booked; the 64s call only transcribed raises the same objection in its own words (QA2 C6)
    # and has no outcome, so it is not in the booking rate.
    price = patterns["patterns"][0]
    assert price["objection"] == "price" and price["calls"] == 2 and price["outcome_known"] == 1
    assert price["booking_rate_pct"] == 100.0 and any("too expensive for me" in q for q in price["quotes"])


async def test_the_rubric_is_the_owners(mock_db):
    assert (await ct.get_call_rubric(mock_db, U))["is_default"] is True
    assert [c["key"] for c in cg.DEFAULT_RUBRIC] == ["opening", "discovery", "objection_handling", "booking_attempt",
                                                     "compliance"]
    out = await ct.set_call_rubric(mock_db, U, [{"label": "Rapport", "good": "Uses the lead's name"},
                                                {"key": "close", "label": "Close", "good": "Asks for the booking"}])
    assert out["ok"] and out["version"] == 1 and out["criteria"][0]["key"] == "rapport"
    assert "error" in await ct.set_call_rubric(mock_db, U, [{"label": "x"}])
    assert (await ct.get_call_rubric(mock_db, U))["version"] == 1


# ── S17: objections from stored analyses ──────────────────────────────────────

async def test_objection_patterns_group_and_count(mock_db):
    await _groups(mock_db)
    await _calls(mock_db, [
        {"analysis": {"outcome": "appointment_set", "objections": [{"label": "price", "quote": "bit pricey"}]}},
        {"analysis": {"outcome": "not_interested", "objections": [{"label": "the price", "quote": "too much"}]}},
        {"analysis": {"outcome": "not_interested", "objections": [{"label": "too far away", "quote": "it's miles"}]}},
        {"analysis": {"outcome": "voicemail", "objections": []}},
    ])
    out = await ct.get_objection_patterns(mock_db, U, preset="last_7d")
    top = out["patterns"][0]
    assert top["objection"] == "price" and top["calls"] == 2 and top["booking_rate_pct"] == 50.0
    assert top["quotes"] == ["bit pricey", "too much"] and out["calls_read"] == 4


# ── S18: booked by rep and by ad ──────────────────────────────────────────────

async def _booked_setup(db):
    from ai.team.setup import TEAM_AGENTS
    await _groups(db)
    await db[TEAM_AGENTS].insert_one({"_id": f"sales_coach:{U}", "user_id": U, "key": "sales_coach", "settings": {
        "outcomes": {"booked": {"kind": "tag", "value": "booked call", "label": "Booked Call"}}}})
    day = _d(2) + "T10:00:00Z"
    await db["ghl_contacts"].insert_many([
        {"user_id": U, "client_group_id": G1, "match_keys": ["p:1"], "contact_data": {
            "id": "c1", "firstName": "Ann", "dateAdded": day, "tags": ["Booked Call"],
            "attributionSource": {"adId": "ad1", "utmContent": "Spring video", "campaign": "Spring"}}},
        {"user_id": U, "client_group_id": G1, "match_keys": ["p:2"], "contact_data": {
            "id": "c2", "firstName": "Bea", "dateAdded": day, "tags": ["booked call"]}},
        {"user_id": U, "client_group_id": G1, "match_keys": ["p:3"], "contact_data": {
            "id": "c3", "firstName": "Cat", "dateAdded": day, "tags": []}},
        {"user_id": U, "client_group_id": G1, "match_keys": ["p:4"], "contact_data": {
            "id": "c4", "firstName": "Dee", "dateAdded": _d(1) + "T09:00:00Z", "tags": []}},
    ])
    await db["hotprospector_leads"].insert_many([
        {"user_id": U, "ghl_location_id": "loc1", "match_keys": ["p:1"], "lead_data": {"call_logs_count": 2, "call_logs": [
            {"caller_name": "El", "call_time_iso": _d(2) + "T11:00:00"},
            {"caller_name": "Tabby", "call_time_iso": _d(1) + "T11:00:00"}]}},
        {"user_id": U, "ghl_location_id": "loc1", "match_keys": ["p:3"], "lead_data": {"call_logs_count": 1, "call_logs": [
            {"caller_name": "El", "call_time_iso": _d(1) + "T12:00:00"}]}},
    ])


async def test_bookings_by_last_caller_and_by_ad(mock_db):
    await _booked_setup(mock_db)
    out = await ct.get_bookings_by_rep_and_ad(mock_db, U, preset="last_7d")
    assert out["totals"]["booked"] == 2 and out["totals"]["booked_no_caller"] == 1
    assert {r["rep"]: r["booked"] for r in out["by_rep"]} == {"Tabby": 1, "no call logged": 1}
    ad = next(a for a in out["by_ad"] if a["ad_id"] == "ad1")
    assert ad["booked"] == 1 and ad["ad_name"] == "Spring video"
    # with group_ids, rep stats carry these bookings
    stats = await ct.get_rep_stats(mock_db, U, preset="last_7d", group_ids=[G1], trend=False)
    assert "error" in stats   # no call_logs rows: nothing to show, not invented


async def test_bookings_need_a_definition(mock_db):
    await _groups(mock_db)
    out = await ct.get_bookings_by_rep_and_ad(mock_db, U)
    assert "never use won" in out["error"]


# ── S19: uncalled leads and drafts that are never sent ────────────────────────

async def test_uncalled_leads_and_follow_up_drafts(mock_db):
    await _booked_setup(mock_db)
    out = await ct.get_uncalled_leads(mock_db, U, group_id=G1, preset="last_7d")
    assert out["totals"] == {"new_leads": 4, "not_called": 2} and out["clients"][0]["reach_pct"] == 50.0
    assert [l["name"] for l in out["leads"]] == ["Bea", "Dee"]                 # oldest first
    drafted = await ct.draft_follow_ups(mock_db, U, G1, "Hi {first_name}, Aura here, when suits a call?")
    assert drafted["proposed"] and drafted["drafts"][0]["message"].startswith("Hi Bea,")
    assert "nothing was sent" in drafted["note"].lower()
    sug = await mock_db["ai_suggestions"].find_one({"id": drafted["suggestion_id"]})
    assert sug["platform"] == "Calls" and sug["action"] is None and len(sug["evidence"]["drafts"]) == 2
    assert "error" in await ct.draft_follow_ups(mock_db, U, G1, "")


# ── S20: the daily call check ─────────────────────────────────────────────────

async def test_daily_call_check_writes_call_suggestions(mock_db):
    from ai.suggestions import call_findings as cf
    await _groups(mock_db)
    rows = [{"date": _d(n), "calls": 5 if n <= 7 else 30} for n in range(1, 15)]
    await mock_db["client_groups"].update_one({"id": G1}, {"$set": {
        "hp_daily_calls": rows, "ghl_funnel_cache.last_7d": {"leads": 40, "called": 8}}})
    for n in range(1, 15):
        await mock_db["hotprospector_member_daily"].insert_one({"user_id": U, "date": _d(n), "agentName": "Tabby",
            "agentId": "1", "metrics": {"outboundCall": "20", "answered_calls": "2" if n <= 7 else "8", "talkMin": "10"}})
    out = await cf.run_for_user(mock_db, U, notify=False)
    docs = await mock_db["ai_suggestions"].find({"user_id": U, "status": "open"}).to_list(None)
    rules = {d["rule_id"] for d in docs}
    assert {"volume_collapse", "low_reach", "rep_answer_drop"} <= rules and out["created"] == len(docs)
    assert all(d["platform"] == "Calls" for d in docs)                         # Sales Coach's Suggestions tab
    # a second pass refreshes, it does not duplicate
    again = await cf.run_for_user(mock_db, U, notify=False)
    assert again["created"] == 0 and await mock_db["ai_suggestions"].count_documents({"user_id": U}) == len(docs)
    # the collapse ends: its suggestion is resolved
    await mock_db["client_groups"].update_one({"id": G1}, {"$set": {"hp_daily_calls": [
        {"date": _d(n), "calls": 30} for n in range(1, 15)]}})
    assert (await cf.run_for_user(mock_db, U, notify=False))["resolved"] >= 1


async def test_call_alert_needs_a_preview_and_a_later_yes(mock_db):
    from ai.suggestions import call_findings as cf
    await _groups(mock_db)
    user_turn.set_message("flag Aura when reach drops under 80%")
    preview = await ct.create_call_alert(mock_db, U, "reach_pct", 80, group_id=G1)
    assert "80" in preview["preview"] and preview["confirm_id"]
    # the same turn can't confirm its own preview
    same = await ct.create_call_alert(mock_db, U, None, None, confirm_id=preview["confirm_id"])
    assert same["error"] == "owner_confirmation_required"
    user_turn.set_message("yes")
    saved = await ct.create_call_alert(mock_db, U, None, None, confirm_id=preview["confirm_id"])
    assert saved["ok"] and (await ct.list_call_alerts(mock_db, U))["alerts"][0]["metric"] == "reach_pct"
    await mock_db["client_groups"].update_one({"id": G1}, {"$set": {
        "hp_daily_calls": [{"date": _d(n), "calls": 30} for n in range(1, 15)],
        "ghl_funnel_cache.last_7d": {"leads": 40, "called": 28}}})          # 70%: fine by default, under 80
    await cf.run_for_user(mock_db, U, notify=False)
    assert await mock_db["ai_suggestions"].count_documents({"rule_id": "low_reach"}) == 1
    assert "per rep" in (await ct.create_call_alert(mock_db, U, "answer_rate", 20))["error"]


# ── S10: a coaching sub-agent with a credit budget ────────────────────────────

async def test_sub_agent_holds_grading_only_with_a_budget(mock_db):
    from ai.agents.sub_agents import core
    await _groups(mock_db)
    with pytest.raises(core.SubAgentError) as e:
        await core.propose_sub_agent(mock_db, U, parent="sales_coach", name="Coach", purpose="Grade calls weekly",
                                     instructions="Grade calls", tools=["grade_calls", "get_call_grades"])
    assert e.value.code == "needs_credit_budget"
    sub = await core.propose_sub_agent(mock_db, U, parent="sales_coach", name="Coach", purpose="Grade calls weekly",
                                       instructions="Grade calls", tools=["grade_calls", "get_call_transcripts"],
                                       credit_budget=5)
    assert sub["credit_budget"] == 5.0 and (await core.to_api(mock_db, U, sub))["credit_budget"] == 5.0
    with pytest.raises(core.SubAgentError):
        core.clean_credit_budget(500)
    # its run offers grading; a sub-agent without a budget never gets it
    from ai.orchestrator import _agent_tool_names, _budgeted_in_sub
    from ai.team.sub_agents import coerce
    frame = SimpleNamespace(sub=coerce({**sub, "status": "active"}, "sales_coach"), parent_main="sales_coach",
                            client_group_id=None, agent="sub:x", nested=True)
    assert set(_agent_tool_names(frame)) == {"grade_calls", "get_call_transcripts"} and _budgeted_in_sub(frame, "grade_calls")
    poor = SimpleNamespace(**{**vars(frame), "sub": coerce({**sub, "credit_budget": 0, "status": "active"}, "sales_coach")})
    assert _agent_tool_names(poor) == ["get_call_transcripts"] and not _budgeted_in_sub(poor, "grade_calls")


async def test_grading_in_a_sub_agent_spends_its_budget(mock_db, monkeypatch):
    await _gradeable_calls(mock_db)
    fake = _FakeOpenAI(GRADE)
    monkeypatch.setattr(cg, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr("openai.AsyncOpenAI", lambda **kw: fake)
    user_turn.set_budget(0.05)                     # less than one call
    over = await ct.grade_calls(mock_db, U, G1)
    assert over["error"] == "over_budget" and fake.calls == 0
    user_turn.set_budget(1)
    out = await ct.grade_calls(mock_db, U, G1)
    assert out["graded_now"] == 1 and out["confirmed_by"] == "sub_agent_budget"
    assert user_turn.budget_left() == 1 - cg.GRADE_CREDITS_PER_CALL


# ── S14: what booked means travels with the ask ───────────────────────────────

def test_booked_note_says_booked_is_not_won():
    from ai.team.sales_coach import booked_note
    note = booked_note({"outcomes": {"booked": {"kind": "tag", "value": "booked call", "label": "Booked Call"},
                                     "closed": {"kind": "stage", "value": "st1", "label": "Won"}}})
    assert 'tag "Booked Call"' in note and 'pipeline stage "Won"' in note and "never won" in note
    assert booked_note({}) == ""


async def test_an_ask_to_sales_coach_carries_the_definition(mock_db, monkeypatch):
    from ai.team import delegation
    from ai.team.setup import TEAM_AGENTS
    await mock_db[TEAM_AGENTS].insert_one({"_id": f"sales_coach:{U}", "user_id": U, "key": "sales_coach", "settings": {
        "outcomes": {"booked": {"kind": "tag", "value": "booked call", "label": "Booked Call"}}}})
    out = await delegation._booked_note_text(mock_db, U, "How many bookings did Aura's ads drive?")
    # Model context after the question, never part of the question the route shows (QA4 G8).
    assert out.startswith("\n\n") and 'tag "Booked Call"' in out
    assert await delegation._booked_note_text(mock_db, "nobody", "q") == ""


# ── prompt rules (S3, S6, S10, S11, S13) live in Sales Coach's own role text ──

def test_sales_coach_role_has_the_rules():
    from ai.team.definitions import _SALES_COACH_ROLE as role
    for text in ("never a neighbour", "weekday and date", "31 November", "get_call_transcripts",
                 "\"confirm\": true", "under 2 minutes", "recall_conversations", "credit_budget",
                 "Never stop at \"there was"):
        assert text in role, text
