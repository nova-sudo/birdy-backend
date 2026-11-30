"""
QA round 3, W1 (and W13, G13): "last 7 days" is the 7 complete days ending yesterday in every tool.

A cached preset bucket written before buckets were stamped was taken as current, so a Los Angeles account
refreshed at 01:13 UTC (17:13 the day before, its time) served 21-27 Nov as "last 7 days" on 29 Nov, and an
inactive client refreshed on 21 Nov served 14-20 Nov. And the model, left to work the dates out, passed 20-26 Nov.
The guard below fails if a summary, compare, funnel or ad tool serves a window that doesn't end yesterday, or
serves a stale bucket's numbers under the preset's name. Meta is never called: the live path is faked.
"""

from datetime import date, datetime, timedelta, timezone
from core.constants import agency_today

import pytest

from ai.tools import buyer_tools, compare_tools, meta_tools, period_windows as pw, summary_tools, window_check
from core import constants
from core.constants import ghl_date_bounds
from services import full_funnel

U = "u@example.com"
YESTERDAY = (agency_today() - timedelta(days=1)).isoformat()
S7, E7 = ghl_date_bounds("last_7d")


def _days(start, n, spend):
    d0 = date.fromisoformat(start)
    return [{"date": (d0 + timedelta(days=i)).isoformat(), "spend": spend, "impressions": 100, "clicks": 10,
             "results": 1, "leads": 1, "currency": "GBP"} for i in range(n)]


# The agency's date is the reader's "today" (QA4): the test accounts sit in the agency's timezone, so a bucket
# refreshed now covers the dates the reader asks for wherever and whenever the tests run.
LOCAL_TZ = constants.AGENCY_TZ


def _now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _bucket(spend, results=10, ads=()):
    return {"metrics": {"insights": {"spend": spend, "results": results, "impressions": 1000, "clicks": 50,
                                     "reach": 500}},
            "campaigns": {"c1": {"spend": spend, "results": results}},
            "adsets": {}, "ads": {a: {"spend": spend, "results": results, "impressions": 2000} for a in ads}}


def _group(gid, spend, *, refreshed, tz=LOCAL_TZ, daily=None, daily_at=None, ads=()):
    buckets = {p: _bucket(spend, ads=ads) for p in ("last_7d", "last_14d", "last_30d", "last_month")}
    doc = {"id": gid, "user_id": U, "name": gid, "ad_account_timezone": tz, "meta_ad_account_id": f"act_{gid}",
           "last_meta_refresh": refreshed, "last_meta_static_refresh": refreshed,
           "facebook_cache": {"currency": "GBP", "presets": buckets,
                              "entities": {"campaigns": [{"id": "c1", "name": "Camp"}], "adsets": [],
                                           "ads": [{"id": a, "name": a, "adset_id": "s1"} for a in ads]}}}
    if daily is not None:
        doc["meta_daily_spend"] = daily
        doc["meta_daily_spend_updated_at"] = (daily_at or _now_utc()).isoformat()
    return doc


@pytest.fixture
def live(monkeypatch):
    """Meta live, faked: every stale client spent 7.0 a day in the window asked for."""
    asked = []

    async def fake(db, user_id, start, end, levels, group_ids=None):
        asked.append((start, end, tuple(group_ids or ())))
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        return {lv: [{"id": "c1" if lv == "campaigns" else "ad1", "name": "live", "spend": 7.0 * days,
                      "results": 2, "impressions": 500, "clicks": 20, "client_group_id": gid, "client_group_name": gid}
                     for gid in (group_ids or ())] for lv in levels}, []
    monkeypatch.setattr(meta_tools, "_live_levels", fake)
    return asked


# ── the cached bucket's real dates ───────────────────────────────────────────

def test_unstamped_bucket_dates_come_from_the_refresh_time_in_the_accounts_timezone():
    at = datetime(2026, 11, 29, 1, 13)       # UTC, naive as Mongo returns it: 17:13 on the 28th in LA
    la = {"ad_account_timezone": "America/Los_Angeles", "last_meta_refresh": at}
    assert constants.bucket_window(la, "last_7d") == {"start": "2026-11-21", "end": "2026-11-27", "stamped": False}
    uk = {"ad_account_timezone": "Europe/London", "last_meta_refresh": at}
    assert constants.bucket_window(uk, "last_7d")["end"] == "2026-11-28"
    stamped = {"facebook_cache": {"presets": {"last_7d": {"window": {"start": "2026-11-22", "end": "2026-11-28"}}}}}
    assert constants.bucket_window(stamped, "last_7d")["stamped"] is True
    assert constants.bucket_is_current(uk, "last_7d", ("2026-11-22", "2026-11-28"))
    assert not constants.bucket_is_current(la, "last_7d", ("2026-11-22", "2026-11-28"))


async def test_stale_cache_groups_sees_unstamped_buckets(mock_db):
    await mock_db["client_groups"].insert_many([
        _group("fresh", 10.0, refreshed=_now_utc()),
        _group("old", 99.0, refreshed=_now_utc() - timedelta(days=3)),
    ])
    assert await meta_tools.stale_cache_groups(mock_db, U, "last_7d", (S7, E7)) == {"old"}


# ── the guard: every tool's last_7d ends yesterday, and never with a stale bucket ──

async def test_guard_summary_serves_exactly_the_window_ending_yesterday(mock_db, live):
    # "daily": stale bucket, daily rows written today cover the window; "live": stale, no daily rows.
    await mock_db["client_groups"].insert_many([
        _group("fresh", 10.0, refreshed=_now_utc()),
        _group("daily", 99.0, refreshed=_now_utc() - timedelta(days=2), daily=_days(S7, 7, 3.0)),
        _group("live", 99.0, refreshed=_now_utc() - timedelta(days=2)),
    ])
    out = await summary_tools.get_account_summary(mock_db, U, preset="last_7d")
    assert out["window"]["end"] == YESTERDAY and out["window"]["start"] == S7
    rows = {g["group_id"]: g for g in out["groups"]}
    assert rows["fresh"]["spend"] == 10.0 and "source" not in rows["fresh"]
    assert rows["daily"]["spend"] == 21.0 and rows["daily"]["source"] == "daily_rows"
    assert rows["live"]["spend"] == 49.0 and rows["live"]["source"] == "meta_live"
    assert all(g["spend"] != 99.0 for g in out["groups"])          # the stale bucket is never served
    assert live == [(S7, E7, ("live",))]


async def test_guard_daily_rows_with_a_partial_last_day_are_not_used(mock_db, live):
    # Written before yesterday was over in the account's timezone: the last day is partial, so read live.
    written = _now_utc() - timedelta(days=1, hours=12)
    await mock_db["client_groups"].insert_one(
        _group("la", 99.0, refreshed=written, daily=_days(S7, 7, 3.0), daily_at=written))
    out = await summary_tools.get_account_summary(mock_db, U, preset="last_7d")
    assert out["groups"][0]["source"] == "meta_live" and out["groups"][0]["spend"] == 49.0


async def test_guard_compare_rebuilds_a_stale_preset(mock_db, live):
    await mock_db["client_groups"].insert_many([
        _group("fresh", 10.0, refreshed=_now_utc()),
        _group("old", 99.0, refreshed=_now_utc() - timedelta(days=2)),
    ])
    out = await compare_tools.compare_periods(mock_db, U, preset_a="last_month", preset_b="last_7d")
    assert out["window_b"] == {"start": S7, "end": YESTERDAY}
    rows = {g["group_id"]: g for g in out["groups"]}
    assert rows["old"]["period_b"]["spend"] == 49.0 and rows["fresh"]["period_b"]["spend"] == 10.0


async def test_guard_previous_7_days_needs_both_buckets_current(mock_db, live):
    await mock_db["client_groups"].insert_one(_group("old", 99.0, refreshed=_now_utc() - timedelta(days=2)))
    start, end = pw.previous_window(S7, E7)
    rows, _, window, _ = await pw.client_totals(mock_db, U, start, end)
    assert rows["old"]["spend"] == 49.0 and window["live_for"] == 1   # never 14d - 7d of other dates (0.0)


async def test_guard_ad_and_insight_tools_end_yesterday(mock_db, live):
    await mock_db["client_groups"].insert_many([
        _group("fresh", 10.0, refreshed=_now_utc(), ads=("a1",)),
        _group("old", 99.0, refreshed=_now_utc() - timedelta(days=2), ads=("a2",)),
    ])
    ins = await meta_tools.get_campaign_insights(mock_db, U, preset="last_7d")
    assert ins["window_served"]["end"] == YESTERDAY and ins["window_check"]["preset"] == "last_7d"
    assert sorted(r["spend"] for r in ins["insights"]) == [10.0, 49.0]
    changes = await buyer_tools.get_ad_changes(mock_db, U)
    assert changes["window"]["end"] == YESTERDAY
    assert all(r["now"]["spend"] != 99.0 for r in changes["ads"])
    dated = await buyer_tools.dated(buyer_tools.get_ad_changes)(mock_db, U, preset="last_7d")
    assert dated["window_check"]["preset"] == "last_7d" and dated["window"]["end"] == YESTERDAY


def test_guard_funnel_default_window_ends_yesterday():
    assert full_funnel.default_window(None, None) == (S7, YESTERDAY)
    assert window_check.resolve("last_7d", "2020-01-01", "2020-01-07")[:3] == (S7, E7, "last_7d")


def test_a_wrongly_worked_out_last_7_days_is_flagged():
    today = date(2026, 11, 29)
    info = window_check.check("2026-11-20", "2026-11-26", today)
    assert "NOT the last 7 days" in info["warning"] and info["last_n"] == {
        "preset": "last_7d", "start": "2026-11-22", "end": "2026-11-28"}
    assert window_check.check("2026-11-22", "2026-11-28", today)["preset"] == "last_7d"
    assert "warning" not in window_check.check("2026-10-01", "2026-10-07", today)   # a real past week


# ── G13: month to date ending yesterday vs the same days of the month before ──

def test_month_to_date_pair():
    assert pw.month_to_date_pair(date(2026, 11, 29)) == (("2026-11-01", "2026-11-28"), ("2026-10-01", "2026-10-28"))
    assert pw.month_to_date_pair(date(2026, 4, 1)) == (("2026-03-01", "2026-03-31"), ("2026-02-01", "2026-02-28"))


# ── W13: answered means 30s+, however old the call cache ─────────────────────

async def test_call_caches_written_before_the_answered_rule_are_rebuilt_from_the_call_log(mock_db):
    from ai.tools import hp_tools
    from services import hp_service
    hp_service._REBUILT.clear()
    # Aura on 29 Nov: rows from before the rule counted every call with any talk time as answered.
    day = "2026-11-10"
    calls = [{"call_time_iso": f"{day}T10:{i:02d}:00", "duration": 45 if i < 3 else 8, "call_status": "outbound",
              "lead_id": f"l{i}"} for i in range(10)]
    await mock_db["hotprospector_leads"].insert_one(
        {"user_id": U, "ghl_location_id": "loc1", "lead_data": {"call_logs": calls}})
    await mock_db["client_groups"].insert_one({
        "id": "aura", "user_id": U, "name": "Aura", "ghl_location_id": "loc1", "call_log_provider": "hotprospector",
        "hp_daily_calls": [{"date": day, "calls": 10, "answered": 10, "inbound": 0, "outbound": 10, "transfers": 0}],
        "hotprospector_call_cache": {"updated_at": "2026-11-10T01:00:00",
                                     "last_7d": {"total_calls": 10, "answered_calls": 10, "leads_with_calls": 10}}})
    out = await hp_tools.get_call_center_stats(mock_db, U, start_date=day, end_date=day)
    assert out["totals"]["answered_calls"] == 3 and out["totals"]["connect_rate"] == 30.0
    trend = await hp_tools.get_call_trend(mock_db, U, start_date=day, end_date=day,
                                          compare_start_date="2026-11-03", compare_end_date="2026-11-03")
    assert trend["periods"][0]["answered"] == 3
    # Once the sync has written them with the rule, the rows are served as they are.
    await mock_db["client_groups"].update_one({"id": "aura"}, {"$set": {
        "hp_daily_calls_rule": hp_service.ANSWERED_RULE,
        "hp_daily_calls": [{"date": day, "calls": 10, "answered": 4, "inbound": 0, "outbound": 10, "transfers": 0}]}})
    out = await hp_tools.get_call_center_stats(mock_db, U, start_date=day, end_date=day)
    assert out["totals"]["answered_calls"] == 4


# ── W2: one wins figure; last week is Monday to Sunday ───────────────────────

async def test_wins_are_opportunities_won_in_the_window_in_every_tool(mock_db, monkeypatch):
    from ai.tools import ghl_tools
    s, e = ghl_date_bounds("this_month")
    group = {"id": "lj", "ghl_location_id": "loc", "ghl_opp_cache": {
        "updated_at": datetime.now(timezone.utc).isoformat(), "this_month": {"won": 4, "won_revenue": 1396.0}}}
    assert (await ghl_tools.wins_in_window(mock_db, U, group, s, e))["wins"] == 4

    async def live(db, user_id, gid, start, end):
        return {"ok": True, "stats": {"won": 2, "won_revenue": 10.0}}
    monkeypatch.setattr(ghl_tools, "get_ghl_opp_stats_windowed", live)
    assert (await ghl_tools.wins_in_window(mock_db, U, group, "2026-10-01", "2026-10-31"))["source"] == "ghl_live"
    assert (await ghl_tools.wins_in_window(mock_db, U, group, "2026-10-01", "2026-10-31", live=False))["wins"] is None


async def test_last_week_is_monday_to_sunday_not_last_7d(mock_db, live):
    await mock_db["client_groups"].insert_one(_group("tv", 99.0, refreshed=_now_utc()))
    out = await summary_tools.get_account_summary(mock_db, U, preset="last_week")
    mon, sun = summary_tools.last_week_window()
    assert (out["window"]["start"], out["window"]["end"]) == (mon, sun)
    assert date.fromisoformat(mon).weekday() == 0 and date.fromisoformat(sun).weekday() == 6
    # On a Monday last week is last_7d (and the fresh bucket is right); any other day it is read for Mon-Sun.
    assert out["groups"][0]["spend"] == (99.0 if agency_today().weekday() == 0 else 49.0)
    assert summary_tools.last_week_window(date(2026, 11, 29)) == ("2026-11-16", "2026-11-22")


# ── W3 / W4 / W5 / W6: one client set for calls, reps reconciled, counts, speed for every client ──

async def _call_clients(mock_db):
    day = "2026-11-24"
    def g(gid, calls, status="Active", provider="hotprospector"):
        return {"id": gid, "user_id": U, "name": gid, "client_status": status, "call_log_provider": provider,
                "hp_daily_calls_rule": "duration>=30s",
                "hp_daily_calls": [{"date": day, "calls": calls, "answered": 1, "inbound": 0, "outbound": calls}]}
    await mock_db["client_groups"].insert_many([
        g("a", 100), g("b", 0), g("lizzie", 9, provider="none"), g("paused", 1, status="Inactive")])
    return day


async def test_call_totals_count_active_clients_with_a_call_centre_and_list_the_rest(mock_db):
    from ai.tools import hp_tools
    day = await _call_clients(mock_db)
    out = await hp_tools.get_call_center_stats(mock_db, U, start_date=day, end_date=day)
    assert out["totals"]["total_calls"] == 100
    assert out["totals"]["clients_counted"] == 2 and out["totals"]["clients_with_calls"] == 1
    assert out["not_counted"] == [
        {"name": "lizzie", "client": "lizzie", "client_group_id": "lizzie", "calls": 9, "reason": "no call centre linked"},
        {"name": "paused", "client": "paused", "client_group_id": "paused", "calls": 1, "reason": "paused"}]
    assert out["client_counts"] == {"clients": 4, "active": 3, "active_with_call_centre": 2,
                                    "active_no_call_centre": 1, "paused": 1}


async def test_rep_calls_reconcile_with_the_agency_total(mock_db):
    from ai.tools import coach_tools
    day = date.fromisoformat(await _call_clients(mock_db))
    r = await coach_tools.rep_reconcile(mock_db, U, day, day, rep_calls=150, rep_hangups=30)
    assert (r["agency_calls"], r["not_counted_calls"], r["gap"]) == (100, 10, 40)
    assert r["line"].startswith("Reps 150 calls = agency 100 + not counted 10") and "+ 40 extra dials" in r["line"]


def test_speed_summary_covers_every_active_client_with_a_call_centre():
    from ai.team.sales_coach import speed_summary
    groups = [{"id": "a", "ghl_location_id": "l", "call_log_provider": "hotprospector"},
              {"id": "n", "ghl_location_id": "l", "call_log_provider": "none"}]
    rows = [{"client_group_id": "a", "name": "A", "speed_to_lead": {"leads": 10, "leads_called": 4,
                                                                   "within_target": 2, "within_target_pct": 20.0}},
            {"client_group_id": "n", "name": "N", "speed_to_lead": {"leads": None}}]
    out, totals = speed_summary(rows, groups)
    assert [r["client"] for r in out] == ["A"]
    assert {k: totals[k] for k in ("clients", "leads", "called", "within_target", "within_target_pct")} == \
        {"clients": 1, "leads": 10, "called": 4, "within_target": 2, "within_target_pct": 20.0}
    assert totals["not_called"] == 6


# ── W7: pacing rows carry the daily budget; the counts say what isn't listed ──

async def test_pacing_rows_have_daily_budget_and_counts_match_rows(mock_db, monkeypatch):
    monkeypatch.setattr(buyer_tools, "PACING_ROWS", 2)
    for i, (spend, budget) in enumerate([(900, 1000), (10, 1000), (500, 1000)]):
        await mock_db["client_groups"].insert_one({
            "id": f"g{i}", "user_id": U, "name": f"C{i}", "targets": {"monthly_spend": budget},
            "facebook_cache": {"currency": "GBP", "presets": {"this_month": {"metrics": {"insights": {"spend": spend}}}}}})
    out = await buyer_tools.budget_pacing(mock_db, U, read_meta=False)
    assert all(c["daily_budget"] > 0 and c["budget_text"].startswith("£") for c in out["clients"])
    assert sum(out["listed"].values()) == 2 and sum(out["not_listed"].values()) == 1
    assert "3 clients; 2 listed, 1 not listed" in out["summary_line"]


# ── W8: an ordinary balance due is not a payment problem ─────────────────────

def test_an_ordinary_balance_due_is_not_a_payment_problem():
    base = {"spend_cap": None, "amount_spent": "0", "currency": "GBP",
            "funding_source_details": {"type": 1, "display_string": "Visa *1234"}}
    summary, flags = buyer_tools.account_flags({**base, "account_status": 3, "balance": "5540"}, "GBP")
    assert not flags and "not a payment problem" in summary["status_note"]      # Aura's £55.40
    _, flags = buyer_tools.account_flags({**base, "account_status": 3, "balance": "90000"}, "GBP")
    assert any("past the" in f["issue"] for f in flags)
    _, flags = buyer_tools.account_flags({**base, "account_status": 9, "balance": "1000"}, "GBP")
    assert any(f["issue"].startswith("Payment failed") for f in flags)
    _, flags = buyer_tools.account_flags({**base, "account_status": 2, "disable_reason": 3, "balance": "0"}, "GBP")
    assert any("payment risk" in f["issue"] for f in flags)


# ── W9: the budgets lock is worked out when proposals are read ───────────────

async def test_an_old_budget_card_shows_the_lock_when_read(mock_db, monkeypatch):
    from ai.team import buyer_proposals as bp, proposals as tp
    old = {"id": "p_000000000001", "kind": bp.KIND, "status": "pending", "agent": "media_buyer",
           "payload": {"change": {"type": bp.ACTION_BUDGET_CHANGE, "object_id": "c1"}}}
    dup = {**old, "id": "p_000000000002", "payload": {"change": {"type": bp.ACTION_DUPLICATE_ADSET}}}

    async def locked(db, user_id):
        return True
    monkeypatch.setattr(bp, "budgets_locked", locked)
    shown = await tp.present(mock_db, U, [old, dup])
    assert shown[0]["blocked_reason"]["code"] == bp.BUDGETS_LOCKED and "blocked_reason" not in shown[1]

    async def unlocked(db, user_id):
        return False
    monkeypatch.setattr(bp, "budgets_locked", unlocked)
    stored = {**old, "blocked_reason": {"code": bp.BUDGETS_LOCKED, "message": bp.LOCKED_CARD}}
    assert "blocked_reason" not in (await tp.present(mock_db, U, [stored]))[0]


# ── W10: cpl_target says what it is; the agency default is flagged when implausible ──

def test_cpl_target_carries_the_derived_target_and_the_default_flag():
    from services import cpl_targets as ct
    band = {"median": 4.71, "low": 3.77, "high": 5.88}
    check = ct.default_check(50, [band, {"median": 3.0}, {"median": 3.4}])
    assert check["implausible_default"] and check["ratio"] == 14.7
    out = ct.api_target(ct.resolve(50, 50, band), check)
    assert out["target"] == 5.88 and out["source"] == "agency_default" and out["source_used"] == "derived"
    assert out["target_label"] == "from its own history" and out["implausible_default"] is True
    own = ct.api_target(ct.resolve(8, 50, band), check)
    assert own["target"] == 8 and own["target_label"] == "client target" and own["implausible_default"] is False
    assert not ct.default_check(5, [band])["implausible_default"]


# ── W11: a booking's ad comes from the first or last touch; none is said plainly ──

def test_booking_ad_falls_back_to_the_last_touch_and_says_when_there_is_none():
    from ai.tools.coach_tools import booking_attribution, recorded_source
    attr, ad = booking_attribution({"attributionSource": {"medium": "calendar"},
                                    "lastAttributionSource": {"adId": "123", "campaign": "C"}})
    assert ad == "123" and attr["campaign"] == "C"
    skin = {"attributionSource": {"sessionSource": "Referral", "medium": "calendar", "referrer": "https://bit.ly/4alGGFO",
                                  "url": "https://claim-discount.com/skin-beautiful-50-off-bodysculpting/"}}
    assert booking_attribution(skin)[1] is None
    assert recorded_source(skin) == ("Referral via calendar, from bit.ly, "
                                     "landing claim-discount.com/skin-beautiful-50-off-bodysculpting/")


# ── W14: an explicit window ends yesterday at the latest, and says so ────────

def test_an_explicit_window_ending_today_is_clamped_to_yesterday():
    from ai.tools import window_check as wc
    from ai.tools.date_args import DateArgError, parse_window, window_info
    today = agency_today()
    y = today - timedelta(days=1)
    s, e, _, err = wc.resolve(None, (today - timedelta(days=7)).isoformat(), today.isoformat())
    assert err is None and e == y.isoformat()
    assert wc.check(s, e)["clamped"].startswith("Ends yesterday (today isn't complete)")
    assert wc.resolve(None, today.isoformat(), today.isoformat())[3]           # today alone: use the preset
    a, b = parse_window((today - timedelta(days=3)).isoformat(), (today + timedelta(days=2)).isoformat())
    assert b == y and window_info(a, b)["clamped"].startswith("Ends yesterday")
    with pytest.raises(DateArgError):
        parse_window(today.isoformat(), today.isoformat())
    assert "clamped" not in (wc.check(*wc.resolve(None, "2026-01-01", "2026-01-07")[:2]) or {})


async def test_funnel_with_an_end_of_today_serves_through_yesterday(mock_db):
    from ai.tools import period_windows as pw
    today = agency_today()
    a, b, err = pw.check_windows((today - timedelta(days=15)).isoformat(), (today - timedelta(days=8)).isoformat(),
                                 (today - timedelta(days=7)).isoformat(), today.isoformat())
    assert err is None and b[1] == (today - timedelta(days=1)).isoformat()


# ── W15: account health covers every active client and says how many ────────

async def test_account_health_reads_every_active_client_and_fits(mock_db, monkeypatch):
    from services import meta_buyer as mb
    for i in range(30):
        await mock_db["client_groups"].insert_one({"id": f"h{i}", "user_id": U, "name": f"Client {i:02d}",
                                                   "meta_ad_account_id": f"{1000 + i}", "client_status": "Active"})

    async def token_for(*a, **k):
        return "tok"

    async def graph_get(obj, params, token):
        n = int(obj.split("_")[1]) - 1000
        return {"account_status": 1, "currency": "GBP", "amount_spent": "0", "balance": "0",
                "funding_source_details": {"type": 1, "display_string": "Visa"}} if n % 3 else \
               {"account_status": 2, "disable_reason": 1, "currency": "GBP"}

    async def graph_list(path, params, token):
        return [{"id": f"ad{j}", "name": "An ad with a long name " * 3, "effective_status": "DISAPPROVED",
                 "ad_review_feedback": {"global": {"Policy": "x" * 200}}} for j in range(8)] if "/ads" in path else []

    async def tok_state(*a, **k):
        return {"valid": True, "days_left": 50}
    monkeypatch.setattr(mb, "token_for", token_for)
    monkeypatch.setattr(mb, "graph_get", graph_get)
    monkeypatch.setattr(mb, "graph_list", graph_list)
    monkeypatch.setattr(buyer_tools, "_token_state", tok_state)
    out = await buyer_tools.get_account_health(mock_db, U)
    assert out["checked"]["clients"] == 30 and out["checked"]["read"] == 30
    assert len(out["clients"]) + len(out["fine"]) == 30
    assert out["checked_line"].startswith("Checked 30 active clients' ad accounts")
    import json
    from ai.config import MAX_RESULT_CHARS
    assert len(json.dumps(out, default=str)) <= MAX_RESULT_CHARS


# ── W12: "no call centre linked" is said, never 0 calls / 0 leads ─────────────

async def test_a_no_call_centre_client_says_so_in_the_call_tools(mock_db):
    from ai.tools import coach_tools, hp_tools
    await mock_db["client_groups"].insert_one({
        "id": "lz", "user_id": U, "name": "Lizzie", "client_status": "Active", "call_log_provider": "none",
        "ghl_location_id": "loc", "hp_daily_calls": [{"date": "2026-11-24", "calls": 9, "answered": 1}]})
    for out in (await hp_tools.get_call_center_stats(mock_db, U, group_ids=["lz"]),
                await hp_tools.get_call_center_stats(mock_db, U, group_ids=["lz"], start_date="2026-11-22",
                                                     end_date="2026-11-28"),
                await hp_tools.get_call_trend(mock_db, U, group_ids=["lz"]),
                await coach_tools.get_lead_reach(mock_db, U, group_ids=["lz"])):
        assert out["call_centre"] == "no call centre linked" and out["clients"] == ["Lizzie"]
        assert "never 0 calls" in out["error"]
    assert (await mock_db["client_groups"].find_one({"id": "lz"}))["call_log_provider"] == "none"   # untouched
