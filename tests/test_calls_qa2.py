"""
tests/test_calls_qa2.py
-----------------------
Call-data fixes from the QA round 2 brief (briefs/2026-11-29-agent-qa-round2.md, CALLS C1-C10). In-memory Mongo
only; no model, Whisper or Hot Prospector call is made.
"""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ai.team import user_turn

U = "owner@example.com"
TODAY = date.today()


def _d(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


@pytest.fixture(autouse=True)
def _no_turn():
    t1 = user_turn.current_user_message.set(None)
    t2 = user_turn.paid_budget.set(None)
    yield
    user_turn.current_user_message.reset(t1)
    user_turn.paid_budget.reset(t2)


def _days(calls_by_day: dict) -> list[dict]:
    return [{"date": _d(n), "calls": c, "answered": c // 2, "inbound": 0, "outbound": c, "transfers": 0,
             "talk_time": c} for n, c in calls_by_day.items()]


async def _clients(db):
    await db["client_groups"].insert_many([
        {"user_id": U, "id": "a", "name": "Aura", "call_log_provider": "hotprospector", "ghl_location_id": "la",
         "hp_daily_calls": _days({1: 50, 8: 20})},
        {"user_id": U, "id": "b", "name": "Bloom", "call_log_provider": "hotprospector", "ghl_location_id": "lb",
         "hp_daily_calls": _days({1: 10, 8: 90})},
        {"user_id": U, "id": "c", "name": "Calm", "call_log_provider": "hotprospector", "ghl_location_id": "lc",
         "hp_daily_calls": _days({1: 30, 8: 40})},
        # Set to "no call centre", with a frozen cache an earlier sync left (Lizzie Jayne's).
        {"user_id": U, "id": "lz", "name": "Lizzie", "call_log_provider": "none", "ghl_location_id": "ll",
         "hp_daily_calls": _days({1: 456}),
         "hotprospector_call_cache": {"last_7d": {"total_calls": 456, "leads_with_calls": 93},
                                      "updated_at": "2026-11-23T10:53:16"}},
        {"user_id": U, "id": "gone", "name": "Gone", "client_status": "Inactive", "hp_daily_calls": _days({1: 7})},
    ])


# ── C3: one source and one client set for call totals ─────────────────────────

async def test_call_totals_skip_no_call_centre_and_inactive_clients(mock_db):
    from ai.tools.hp_tools import get_call_center_stats
    await _clients(mock_db)
    out = await get_call_center_stats(mock_db, U, preset="last_7d")
    names = [r["client_group_name"] for r in out["call_center"]]
    assert names == ["Aura", "Calm", "Bloom"] and out["totals"]["total_calls"] == 90
    same = await get_call_center_stats(mock_db, U, start_date=_d(7), end_date=_d(1))
    assert same["totals"]["total_calls"] == 90          # a preset and the same explicit dates agree
    # Named explicitly, an inactive client is counted; a "no call centre" one never is.
    named = await get_call_center_stats(mock_db, U, preset="last_7d", group_ids=["gone", "lz"])
    assert [r["client_group_name"] for r in named["call_center"]] == ["Gone"]


# ── C8: "why did calls drop" lists the biggest drop first ─────────────────────

async def test_call_trend_lists_biggest_drop_first(mock_db):
    from ai.tools.hp_tools import get_call_trend
    await _clients(mock_db)
    out = await get_call_trend(mock_db, U, days=7, periods=2)
    assert [c["client_group_name"] for c in out["clients"]] == ["Bloom", "Calm", "Aura"]
    assert [c["calls_change"] for c in out["clients"]] == [-80, -10, 30]
    assert out["clients_fell"] == 2 and out["clients_rose"] == 1 and out["clients_order"] == "biggest drop first"
    rise = await get_call_trend(mock_db, U, days=7, periods=2, sort="rise")
    assert rise["clients"][0]["client_group_name"] == "Aura"
    assert "error" in await get_call_trend(mock_db, U, sort="sideways")


# ── C2: impossible Dashboard and rep rows ─────────────────────────────────────

def test_a_stale_preset_bucket_is_rebuilt_from_the_day_rows():
    from routers.client_groups import _fresh_call_stats
    rows = _days({1: 5, 2: 4, 6: 1, 9: 99})
    stale = {"total_calls": 456, "leads_with_calls": 93, "answered_calls": 447}
    out = _fresh_call_stats({"updated_at": "2026-01-01T10:00:00"}, stale, rows, "last_7d")
    assert out["total_calls"] == 10 and out["leads_with_calls"] is None and out["answered_calls"] <= 10
    fresh = _fresh_call_stats({"updated_at": datetime.utcnow().isoformat()}, stale, rows, "last_7d")
    assert fresh is stale                                   # computed today: served as it is


def test_no_call_centre_clients_have_no_call_metrics():
    from services.call_centre import has_call_centre
    from services.metric_orchestrator import _hp_call_stats
    group = {"call_log_provider": "none", "hotprospector_call_cache": {"last_7d": {"total_calls": 456}}}
    assert not has_call_centre(group) and _hp_call_stats(group, "last_7d") == {}
    assert has_call_centre({}) and has_call_centre({"call_log_provider": "hotprospector"})


async def test_rep_answered_never_exceeds_calls(mock_db):
    """Hot Prospector's Members data left a rep's inbound calls out of inboundCall but counted them answered."""
    from ai.tools import coach_tools as ct

    async def no_hp(db, user_id, client):
        return ct._NoLiveHp(), False
    day = _d(5)
    await mock_db["hotprospector_member_daily"].insert_many([
        {"user_id": U, "date": day, "agentId": "1", "agentName": "Hadley", "metrics": {
            "outboundCall": "1", "inboundCall": "0", "answered_calls": "8", "talkMin": "1"}},
        {"user_id": U, "date": day, "agentId": "2", "agentName": "Nobody Logged", "metrics": {
            "outboundCall": "1", "inboundCall": "0", "answered_calls": "3"}},
    ])
    at = datetime.fromisoformat(day + "T10:00:00")
    await mock_db["call_logs"].insert_many(
        [{"user_id": U, "started_at": at, "direction": "inbound", "raw_payload": {"caller_name": "Hadley"}}
         for _ in range(44)])
    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(ct, "_hp_integration", no_hp)
    try:
        out = await ct.get_rep_stats(mock_db, U, start_date=day, end_date=day, trend=False)
    finally:
        mp.undo()
    reps = {r["rep"]: r for r in out["reps"]}
    assert reps["Hadley"]["calls"] == 45 and reps["Hadley"]["answered"] == 8 and reps["Hadley"]["answer_rate"] == 17.8
    assert reps["Nobody Logged"]["answer_rate"] is None          # still inconsistent: no 300%


# ── C1: the daily slow-speed check uses the CRM arrival time ──────────────────

async def test_slow_speed_finding_counts_called_of_all_leads(mock_db):
    from ai.suggestions import call_findings as cf
    from ai.team.sales_coach import HP_TZ
    added = datetime(TODAY.year, TODAY.month, TODAY.day, 8, 0) - timedelta(days=2)
    contacts, hp = [], []
    for i in range(7):
        contacts.append({"user_id": U, "client_group_id": "a", "match_keys": [f"phone:{i}"],
                         "contact_data": {"dateAdded": added.isoformat() + "Z"}})
        if i < 5:                                      # 5 called 3 hours later, 2 never called
            local = (added + timedelta(hours=3)).replace(tzinfo=timezone.utc).astimezone(ZoneInfo(HP_TZ))
            hp.append({"user_id": U, "ghl_location_id": "la", "match_keys": [f"phone:{i}"], "lead_data": {
                "call_logs": [{"call_time_iso": local.replace(tzinfo=None).isoformat(), "call_status": "outbound",
                               "speed_to_lead": 1}]}})
    await mock_db["ghl_contacts"].insert_many(contacts)
    await mock_db["hotprospector_leads"].insert_many(hp)
    f = await cf.speed_finding(mock_db, U, {"id": "a", "name": "Aura", "ghl_location_id": "la"}, 60, today=TODAY)
    assert f is not None and "3h" in f.title
    assert f.evidence.raw["n"] == 5 and f.evidence.raw["leads"] == 7 and f.evidence.raw["within_target"] == 0


# ── Follow-up drafts: plural and a preview cut at a word ──────────────────────

def test_follow_up_text_pluralises_and_cuts_at_a_word():
    from ai.tools.coach_tools import _clip, _leads_phrase
    assert _leads_phrase(1) == "1 new lead has" and _leads_phrase(3) == "3 new leads have"
    msg = "Hi Mary, it's Cloud Nine about your body sculpting voucher. We tried to reach you today and would love to " \
          "call you back at a time that suits you, just reply with a day."
    out = _clip(msg, 160)
    assert len(out) <= 160 and out.endswith("…") and msg.startswith(out[:-1]) and msg[len(out) - 1] == " "
    assert _clip("short one", 160) == "short one"


async def test_follow_up_suggestion_for_one_lead_reads_right(mock_db):
    from ai.tools import coach_tools as ct
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "a", "name": "Aura", "ghl_location_id": "la",
                                               "call_log_provider": "hotprospector"})
    await mock_db["ghl_contacts"].insert_one({"user_id": U, "client_group_id": "a", "match_keys": ["phone:1"],
                                              "contact_data": {"id": "c1", "firstName": "Mary",
                                                               "dateAdded": _d(1) + "T10:00:00Z"}})
    long = "Hi {first_name}, " + "we would love to call you back about the voucher you grabbed " * 4
    out = await ct.draft_follow_ups(mock_db, U, "a", long)
    assert out["proposed"] and out["drafts_total"] == 1
    sug = await mock_db["ai_suggestions"].find_one({"user_id": U})
    assert sug["description"].startswith("1 new lead has had no call") and "1 new leads" not in sug["description"]
    quoted = sug["description"].split("“", 1)[1].rstrip("”")
    assert quoted.endswith("…") and len(quoted) <= ct.PREVIEW_MAX
    assert out["drafts"][0]["message"].startswith("Hi Mary,") and not out["drafts"][0]["message"].endswith("…")


# ── C4: voicemail is decided from the transcript and duration ─────────────────

KARLA = ("Hi Carrier, it's Nania, just calling about the body sculpting from Guerlain and Beauty. Oh, I did reply to "
         "one of the messages, I'm no longer interested. Oh, what seems to be the issue? Is it the pricing or "
         "something? No, no, no, I wanted to do it for my wedding but it was like too close to the wedding.")
VOICEMAIL = ("Hi, you've reached Sam. I can't take your call right now, please leave a message after the tone. "
             "Hi Sam, it's Alex from Cloud Nine about the voucher, give us a call back when you can.")


def test_outcome_comes_from_the_transcript_not_a_default():
    from services import call_analysis_service as cas
    assert cas.classify_outcome("voicemail", KARLA, 39) == "not_interested"
    assert cas.classify_outcome("voicemail", "Hi Topeka. Yeah. Hi, it's Alex about the voucher. Sorry, what's it "
                                "about? Okay, I'll think about it, thanks.", 73) == "connected"
    assert cas.classify_outcome("connected", VOICEMAIL, 25) == "voicemail"
    assert cas.classify_outcome("voicemail", "Hello?", 4) == "voicemail"          # nothing said: not reached
    assert cas.classify_outcome("connected", "", 3) == "no_answer"
    assert cas.classify_outcome("voicemail", None, 40) == "voicemail"           # nothing to check against


def test_outcome_run_into_the_summary_is_still_read():
    from services import call_analysis_service as cas
    p = cas.parse_summary('Topeka did not remember the form and declined. OUTCOME: voicemail. OBJECTIONS: '
                          'not interested "No, no, no treatments"')
    assert p["outcome"] == "voicemail" and p["summary"].endswith("declined.") and "OUTCOME" not in p["summary"]
    assert p["objections"] == [{"label": "not interested", "quote": "No, no, no treatments"}]


async def test_stored_voicemail_tags_are_corrected_on_read(mock_db):
    from ai.tools import call_analysis_tools as cat
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "a", "name": "Aura", "ghl_location_id": "la"})
    now = datetime.utcnow() - timedelta(days=2)       # inside last_7d, which ends yesterday
    await mock_db["call_logs"].insert_many([
        {"user_id": U, "location_id": "la", "started_at": now, "duration_seconds": 39, "transcript": KARLA,
         "raw_payload": {"lead_name": "Karla"}, "batch_analysis": {"summary": "No longer interested.",
                                                                   "outcome": "voicemail", "objections": []}},
        {"user_id": U, "location_id": "la", "started_at": now, "duration_seconds": 25, "transcript": VOICEMAIL,
         "raw_payload": {"lead_name": "Sam"}, "batch_analysis": {"summary": "Left a message.", "outcome": "other"}},
    ])
    out = await cat.get_call_analyses(mock_db, U, group_id="a")
    assert {c["lead_name"]: c["outcome"] for c in out["calls"]} == {"Karla": "not_interested", "Sam": "voicemail"}
    vm = await cat.get_call_analyses(mock_db, U, group_id="a", outcome="voicemail")
    assert [c["lead_name"] for c in vm["calls"]] == ["Sam"] and vm["total"] == 1


# ── C5: one sentence holds every recording count and what it counts ───────────

async def test_recordings_summary_says_what_each_count_is(mock_db):
    from ai.tools import call_analysis_tools as cat
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "a", "name": "Aura", "ghl_location_id": "la",
                                               "call_log_provider": "hotprospector",
                                               "hp_daily_calls": [{"date": _d(2), "calls": 30}]})
    at = datetime.utcnow() - timedelta(days=2)
    await mock_db["call_logs"].insert_many(
        [{"user_id": U, "location_id": "la", "started_at": at, "duration_seconds": 60,
          **({"recording_url": f"https://rec/{i}.mp3"} if i < 12 else {})} for i in range(14)]
        + [{"user_id": U, "location_id": "la", "started_at": at, "duration_seconds": 5} for _ in range(3)])
    one = await cat.get_call_recordings_summary(mock_db, U, "a", preset="last_7d")
    assert (one["matching_calls"], one["with_recording"]) == (14, 12)
    assert one["counts_line"] == ("14 calls of 20s or more are in the call log for this window; 12 of them have a "
                                  "recording and 0 of those are already transcribed. The dashboard counts 30 calls "
                                  "in all (every length).")
    every = await cat.get_call_recordings_summary(mock_db, U, preset="last_7d")
    assert "12 of them have a recording" in every["counts_line"]


# ── C6: objection patterns read cached transcripts, with real quotes ──────────

async def test_objection_patterns_read_transcripts_and_quote_them(mock_db):
    from ai.tools import coach_tools as ct
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "a", "name": "Aura", "ghl_location_id": "la",
                                               "call_log_provider": "hotprospector"})
    at = datetime.utcnow() - timedelta(days=3)
    await mock_db["call_logs"].insert_many([
        # analysed, but the model's quote is not in the transcript: the real sentence is used instead
        {"user_id": U, "location_id": "la", "started_at": at, "duration_seconds": 39, "transcript": KARLA,
         "batch_analysis": {"summary": "x", "outcome": "not_interested",
                            "objections": [{"label": "timing", "quote": "words nobody said"}]}},
        # only transcribed: never analysed or graded
        {"user_id": U, "location_id": "la", "started_at": at, "duration_seconds": 300,
         "transcript": "It sounds lovely. Honestly it's a bit expensive for me right now. I'll have to ask my "
                       "husband first. Okay, thank you."},
    ])
    out = await ct.get_objection_patterns(mock_db, U, group_id="a")
    assert out["calls_read"] == 2 and out["calls_by_source"] == {"analysis": 1, "grade": 0, "transcript": 1}
    p = {r["objection"]: r for r in out["patterns"]}
    assert p["price"]["quotes"] == ["Honestly it's a bit expensive for me right now."]
    assert p["needs ask partner"]["quotes"] == ["I'll have to ask my husband first."]
    assert p["price"]["booking_rate_pct"] is None and p["price"]["outcome_known"] == 0   # a transcript has no outcome
    assert "words nobody said" not in str(out)
    assert any("no longer interested" in q for r in out["patterns"] for q in r["quotes"])
