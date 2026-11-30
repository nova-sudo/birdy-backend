"""
QA round 4, DATA (D1-D14): dates worked out on the server, in the account's timezone.

Every date here is derived (from a fixed day passed in, or from core.constants.agency_today), never from the
machine's clock: the testers ran at 00:5x EET on 30 Nov, when it was still 29 Nov in London.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from ai.tools import buyer_tools, compare_tools, hp_tools, period_windows as pw, summary_tools, window_check as wc
from core import constants

U = "u@example.com"


# ── the agency's day (D1, D2, F1) ────────────────────────────────────────────

def test_agency_today_is_the_london_day_not_the_machines():
    at = datetime(2026, 11, 29, 22, 55, tzinfo=timezone.utc)       # 00:55 EET on the 30th
    assert constants.agency_today(at) == date(2026, 11, 29)
    assert constants.agency_yesterday(at) == date(2026, 11, 28)
    summer = datetime(2026, 7, 1, 23, 30, tzinfo=timezone.utc)      # 00:30 BST on 2 Jul
    assert constants.agency_today(summer) == date(2026, 7, 2)


def test_preset_bounds_count_from_the_agency_day(monkeypatch):
    monkeypatch.setattr(constants, "agency_today", lambda now=None: date(2026, 11, 29))
    assert constants.ghl_date_bounds("last_7d") == ("2026-11-22", "2026-11-28")
    assert wc.preset_dates("last_7d") == ("2026-11-22", "2026-11-28")


def test_client_groups_meta_states_the_backends_yesterday():
    from routers.client_groups import _account_days
    days = _account_days()
    today = constants.agency_today()
    assert days == {"account_today": today.isoformat(), "account_yesterday": (today - timedelta(days=1)).isoformat(),
                    "account_timezone": constants.AGENCY_TZ}


def test_client_groups_meta_names_the_clients_the_call_totals_leave_out():
    from routers.client_groups import _not_counted_meta
    s, e = constants.ghl_date_bounds("last_7d")
    groups = [{"id": "a", "name": "Aura", "hp_daily_calls": [{"date": e, "calls": 50}]},
              {"id": "lj", "name": "Lizzie Jayne's", "call_log_provider": "none", "hp_daily_calls": [{"date": e, "calls": 9}]},
              {"id": "b", "name": "Beaulea", "client_status": "Inactive", "hp_daily_calls": [{"date": s, "calls": 1}]},
              {"id": "old", "name": "Old", "call_log_provider": "none", "hp_daily_calls": [{"date": "2020-01-01", "calls": 4}]}]
    assert _not_counted_meta(groups, "last_7d") == [
        {"name": "Lizzie Jayne's", "client": "Lizzie Jayne's", "client_group_id": "lj", "calls": 9, "reason": "no call centre linked"},
        {"name": "Beaulea", "client": "Beaulea", "client_group_id": "b", "calls": 1, "reason": "paused"}]


# ── D1: month to date ────────────────────────────────────────────────────────

@pytest.mark.parametrize("day, now, before", [
    (date(2026, 11, 29), ("2026-11-01", "2026-11-28"), ("2026-10-01", "2026-10-28")),
    (date(2027, 3, 31), ("2027-03-01", "2027-03-30"), ("2027-02-01", "2027-02-28")),   # cut at Feb's end
    (date(2026, 12, 1), ("2026-11-01", "2026-11-30"), ("2026-10-01", "2026-10-30")),   # on the 1st: last month
])
def test_mtd_is_the_first_to_yesterday_against_the_same_days_of_last_month(day, now, before):
    for name in ("mtd", "this_month", "this_month_vs_last", "month_to_date"):
        assert wc.preset_dates(name, day) == now
        assert wc.previous_for(name, *now) == before
    assert pw.month_to_date_pair(day) == (now, before)


def _capture_pair(monkeypatch):
    seen = {}

    async def window_pair(db, user_id, a, b, group_ids=None):
        seen["a"], seen["b"] = a, b
        return [], {"start": a[0], "end": a[1]}, {"start": b[0], "end": b[1]}, []
    monkeypatch.setattr(pw, "window_pair", window_pair)
    return seen


@pytest.mark.parametrize("kwargs", [{"period": "mtd"}, {"period": "this_month_vs_last"},
                                    {"preset_a": "last_month", "preset_b": "this_month"},
                                    {"preset_b": "mtd"}])
async def test_compare_resolves_month_to_date_on_the_server(monkeypatch, kwargs):
    seen = _capture_pair(monkeypatch)
    today = constants.agency_today()
    if today.day == 1:
        pytest.skip("on the 1st the month to date is last month")
    out = await compare_tools.compare_periods(None, U, **kwargs)
    now, before = pw.month_to_date_pair(today)
    assert (seen["b"], seen["a"]) == (now, before)
    assert out["label_b"] == wc.short_span(*now) and out["label_a"] == wc.short_span(*before)
    assert "note" not in out


def test_funnel_dates_from_the_first_to_yesterday_compare_with_the_same_days_of_last_month():
    yesterday = constants.agency_yesterday()
    if yesterday.day == 1:
        pytest.skip("a one-day month to date")
    start = yesterday.replace(day=1).isoformat()
    ps, pe = wc.previous_for(None, start, yesterday.isoformat())     # the funnel's explicit-dates path
    assert ps[8:] == "01" and int(pe[8:]) <= yesterday.day and ps[:7] < start[:7]
    # a named preset resolves to the same window and the same previous one
    s, e = wc.preset_dates("this_month")
    assert (s, e) == (start, yesterday.isoformat()) and wc.previous_for("this_month", s, e) == (ps, pe)


async def test_funnel_tool_compares_mtd_with_the_same_days_of_last_month(monkeypatch, mock_db, set_current_user):
    from ai.mcp import attribution_mcp
    from services import full_funnel
    set_current_user(U)
    windows = []

    async def build(db, user_id, mc, group_ids, start, end, groups_meta=None):
        windows.append((start, end))
        return {"window": {"start": start, "end": end}, "clients": [], "definitions": {}, "wins_definition": "",
                "basis": ""}
    monkeypatch.setattr(full_funnel, "build", build)
    if constants.agency_today().day == 1:
        pytest.skip("on the 1st the month to date is last month")
    fn = getattr(attribution_mcp.funnel, "fn", attribution_mcp.funnel)
    out = await fn(preset="this_month_vs_last")
    now, before = pw.month_to_date_pair(constants.agency_today())
    assert windows == [now, before]
    assert out["previous_window"] == {"start": before[0], "end": before[1]}


# ── D2: last week ────────────────────────────────────────────────────────────

def test_last_week_is_monday_to_sunday_in_the_agency_day():
    assert wc.preset_dates("last_week", date(2026, 11, 29)) == ("2026-11-16", "2026-11-22")   # a Sunday
    assert wc.preset_dates("last_week", date(2026, 11, 30)) == ("2026-11-23", "2026-11-29")   # a Monday
    assert summary_tools.last_week_window(date(2026, 11, 29)) == ("2026-11-16", "2026-11-22")
    assert wc.previous_for("last_week", "2026-11-16", "2026-11-22") == ("2026-11-09", "2026-11-15")


def _vision_rows():
    # Thee Vision Studio's daily Meta rows (live 16-22 Nov: £98.98 / 15 leads; 15-21 Nov is £116.12 / 16).
    figures = {"2026-11-15": (27.66, 2), "2026-11-16": (20.12, 2), "2026-11-17": (14.7, 3), "2026-11-18": (14.15, 2),
               "2026-11-19": (14.25, 4), "2026-11-20": (17.0, 3), "2026-11-21": (8.24, 0), "2026-11-22": (10.52, 1),
               "2026-11-23": (0.77, 0)}
    return [{"date": d, "spend": s, "impressions": 100, "clicks": 5, "results": r, "leads": r, "currency": "GBP"}
            for d, (s, r) in figures.items()]


def test_last_week_figures_are_the_days_queried():
    group = {"meta_daily_spend": _vision_rows(), "meta_daily_spend_updated_at": "2026-11-29T01:13:13",
             "ad_account_timezone": "Europe/London", "facebook_cache": {"currency": "GBP"}}
    t = pw.totals(pw.daily_window_totals(group, *wc.preset_dates("last_week", date(2026, 11, 29))))
    assert (t["spend"], t["leads"]) == (98.98, 15)


async def test_summary_last_week_labels_come_from_the_dates_read(monkeypatch):
    read = []

    async def client_totals(db, user_id, start, end, group_ids=None):
        read.append((start, end))
        return {"g": pw.totals({"spend": 98.98, "results": 15})}, {"g": {"name": "Vision", "currency": "GBP"}}, \
            {"start": start, "end": end, "source": "daily_rows"}, []

    class Groups:
        def find(self, *a, **k):
            class C:
                async def to_list(self, n):
                    return [{"id": "g", "name": "Vision", "facebook_cache": {"currency": "GBP"}}]
            return C()
    monkeypatch.setattr(pw, "client_totals", client_totals)
    out = await summary_tools.get_account_summary({"client_groups": Groups()}, U, preset="last_week", vs_previous=True)
    week = wc.preset_dates("last_week")
    before = wc.previous_for("last_week", *week)
    assert read == [week, before]
    assert (out["window"]["start"], out["window"]["end"]) == week
    assert out["dates_line"] == f"{wc.short_span(*week)} against {wc.short_span(*before)}"
    assert out["previous_window"]["start"] == before[0]


# ── D3: overlapping windows ──────────────────────────────────────────────────

def test_overlapping_windows_are_moved_apart():
    day = date(2026, 11, 29)
    a, b, note = wc.separate_windows(wc.preset_dates("last_14d", day), wc.preset_dates("last_7d", day))
    assert (a, b) == (("2026-11-15", "2026-11-21"), ("2026-11-22", "2026-11-28"))
    assert "share days" in note
    # windows that don't touch are left as they are
    assert wc.separate_windows(a, b) == (a, b, None)


@pytest.mark.parametrize("kwargs", [{"preset_a": "last_14d", "preset_b": "last_7d"},
                                    {"preset_a": "last_30d", "preset_b": "last_7d"}])
async def test_compare_never_hands_overlapping_windows_to_the_model(monkeypatch, kwargs):
    seen = _capture_pair(monkeypatch)
    out = await compare_tools.compare_periods(None, U, **kwargs)
    s7, e7 = wc.preset_dates("last_7d")
    assert seen["b"] == (s7, e7) and seen["a"] == wc.previous_for("last_7d", s7, e7)
    assert seen["a"][1] < seen["b"][0]
    assert out["windows_moved"] is True and "share days" in out["note"]


async def test_explicit_overlapping_windows_are_moved_apart_too(monkeypatch):
    seen = _capture_pair(monkeypatch)
    y = constants.agency_yesterday()
    await compare_tools.compare_periods(None, U, start_a=(y - timedelta(days=13)).isoformat(), end_a=y.isoformat(),
                                        start_b=(y - timedelta(days=6)).isoformat(), end_b=y.isoformat())
    assert seen["b"] == ((y - timedelta(days=6)).isoformat(), y.isoformat())
    assert seen["a"] == ((y - timedelta(days=13)).isoformat(), (y - timedelta(days=7)).isoformat())


# ── D4: one wins number ──────────────────────────────────────────────────────

async def test_funnel_won_stage_is_the_wins_check_targets_gives(mock_db, mock_mongo_client, monkeypatch):
    from services import full_funnel as ff
    await mock_db["client_groups"].insert_one({"user_id": "u", "id": "lj", "hotprospector_group_id": "hp1",
                                               "ghl_location_id": "loc"})

    async def totals(db, user_id, start, end, group_ids=None):
        return ({"lj": pw.totals({"spend": 225.0, "impressions": 26831, "clicks": 1517, "results": 71})},
                {"lj": {"name": "Lizzie Jayne's", "currency": "GBP"}}, {"start": start, "end": end}, [])

    async def leads(*a, **k):
        return [{"client_group_id": "lj", "ghl_opportunity_status": "won"} for _ in range(3)] + \
               [{"client_group_id": "lj", "ghl_stage": "booked"} for _ in range(10)] + \
               [{"client_group_id": "lj"} for _ in range(58)]

    async def wins(db, user_id, group, start, end, live=True):
        return {"wins": 4, "won_revenue": 800.0, "source": "ghl_live"}
    monkeypatch.setattr(pw, "client_totals", totals)
    monkeypatch.setattr("services.ad_leads.fetch_ad_leads", leads)
    monkeypatch.setattr("ai.tools.ghl_tools.wins_in_window", wins)
    out = await ff.build(mock_db, "u", mock_mongo_client, ["lj"], "2026-11-01", "2026-11-28")
    [row] = out["clients"]
    won = next(s for s in row["stages"] if s["key"] == "won")
    assert won["count"] == row["wins"] == 4 and won["label"] == ff.WINS_LABEL
    assert row["won_from_window_leads"] == 3


# ── D5: windows say their dates, and when today is still filling in ──────────

def test_today_and_this_week_carry_dates_and_a_partial_day_note():
    today = constants.agency_today().isoformat()
    for name in ("today", "this_week"):
        s, e = wc.preset_dates(name)
        assert e == today
        out = wc.stamp({}, s, e, name)
        assert out["window_text"].startswith(wc.window_text(s, e)[:10])
        assert out["partial_day"].startswith("includes today so far, until ")
        assert out["partial_day"].endswith(" account time")
    s, e = wc.preset_dates("last_7d")
    assert "partial_day" not in wc.stamp({}, s, e, "last_7d")


# ── D6: top N ads ────────────────────────────────────────────────────────────

async def test_top_ads_ranks_every_ad_not_only_kill_and_scale(monkeypatch):
    rows = {("g1", "a1"): {"id": "a1", "name": "Breathe Fast", "client_group_id": "g1",
                           "client_group_name": "Palm Peach", "spend": 99.93, "results": 17, "impressions": 4000,
                           "clicks": 80},
            ("g2", "a2"): {"id": "a2", "name": "4X4", "client_group_id": "g2", "client_group_name": "Sculpt & Glow",
                           "spend": 91.29, "results": 32, "impressions": 3000, "clicks": 60},
            ("g3", "a3"): {"id": "a3", "name": "Tiny", "client_group_id": "g3", "client_group_name": "Other",
                           "spend": 5.0, "results": 2, "impressions": 100, "clicks": 3},
            ("g3", "a4"): {"id": "a4", "name": "Off", "client_group_id": "g3", "client_group_name": "Other",
                           "spend": 0, "results": 0, "impressions": 0, "clicks": 0}}
    asked = []

    async def ad_rows(db, user_id, start, end, group_ids=None, last_7d_rows=None):
        asked.append((start, end))
        return rows, {"start": start, "end": end, "source": "cache:last_7d"}, []

    async def currencies(db, user_id, group_ids):
        return {"g1": "GBP", "g2": "GBP", "g3": "GBP"}
    monkeypatch.setattr(pw, "ad_rows", ad_rows)
    monkeypatch.setattr(buyer_tools, "_display_currencies", currencies)
    out = await buyer_tools.get_top_ads(None, U, metric="spend", limit=5)
    assert asked == [wc.preset_dates("last_7d")]
    assert [a["ad"] for a in out["ads"]] == ["Breathe Fast", "4X4", "Tiny"]
    assert out["ads"][0]["value_text"] == "£99.93" and out["ads_with_spend"] == 3
    assert out["answer_line"].startswith("**Top 3 ads by Spend (") and "Palm Peach" in out["answer_line"]
    assert out["table"].splitlines()[0] == "| # | Ad · client | Spend | Leads | CPL |"
    assert out["table"].splitlines()[2].startswith("| 1 | Breathe Fast · Palm Peach | £99.93 | 17 |")
    assert out["window_text"]
    cpl = await buyer_tools.get_top_ads(None, U, metric="cpl", limit=5)
    assert [a["ad"] for a in cpl["ads"]] == ["4X4", "Breathe Fast"]      # lowest first, 5.0 spend left out
    named = await buyer_tools.dated(buyer_tools.get_top_ads)(None, U, metric="leads", preset="last_week")
    assert asked[-1] == wc.preset_dates("last_week") and named["window_check"]["since"] == asked[-1][0]
    assert "get_top_ads" in buyer_tools.READ_TOOLS


# ── D7: pacing table ─────────────────────────────────────────────────────────

def test_pacing_table_and_answer_line_carry_money():
    rows = [{"client": {"name": "Aura"}, "status": "over", "spend": 1054.0, "budget": 1000.0,
             "daily_budget_text": "£33.33", "spend_text": "£1,054.00", "expected_by_now": 800.0,
             "expected_by_now_text": "£800.00"},
            {"client": {"name": "Bloom"}, "status": "no_budget", "spend": 20.0, "budget": None, "spend_text": "£20.00"}]
    table = buyer_tools.pacing_table(rows).splitlines()
    assert table[0] == "| Client | Daily budget | Spent MTD | Expected by now | Pace (spent / expected) |"
    assert table[2] == "| Aura | £33.33 | £1,054.00 | £800.00 | Over · 132% |"
    assert table[3] == "| Bloom | — | £20.00 | — | No budget |"
    line = buyer_tools.pacing_answer_line(rows, date(2026, 11, 29))
    assert line == "**1 client is over pace for November:** Aura (£1,054.00 of £800.00 expected)."


# ── D8: plain words ──────────────────────────────────────────────────────────

def test_statuses_and_periods_are_plain_words():
    from ai.tools import alert_tools
    assert buyer_tools.status_words("IN_GRACE_PERIOD") == "payment in grace period"
    assert "ads_read" not in buyer_tools._short_error("(#200) Ad account owner has NOT grant ads_read permission")
    summary, flags = buyer_tools.account_flags({"account_status": 9, "balance": 5000, "currency": "GBP",
                                                "funding_source_details": {"type": 1}}, "GBP")
    assert summary["status"] == "payment in grace period" and summary["status_code"] == "IN_GRACE_PERIOD"
    assert all("IN_GRACE_PERIOD" not in f["issue"] for f in flags)
    assert alert_tools.PERIOD_WORDS["week"] == "a weekly check (last 7 days)"


# ── D9: who the call total counts ────────────────────────────────────────────

def test_counted_line_names_the_clients_left_out():
    out = {"totals": {"total_calls": 3691, "clients_counted": 19},
           "not_counted": [{"client": "Lizzie Jayne's", "calls": 9, "reason": "no call centre linked"},
                           {"client": "Beaulea", "calls": 1, "reason": "no call centre linked"},
                           {"client": "The Bodi Genie", "calls": 1, "reason": "no call centre linked"}],
           "window": {"since": "2026-11-22", "until": "2026-11-28"}}
    assert hp_tools.counted_line(out) == (
        "3,691 calls across 19 active clients with a call centre; not counted: Lizzie Jayne's 9, Beaulea 1, "
        "The Bodi Genie 1 (no call centre linked) (22–28 Nov).")


async def test_rep_reconcile_names_the_not_counted_clients(monkeypatch):
    from ai.tools import coach_tools

    async def stats(db, user_id, s, e, group_ids):
        return [], {"total_calls": 3691, "clients_counted": 19}

    async def left(db, user_id, s, e, group_ids=None):
        return [{"client": "Lizzie Jayne's", "calls": 9, "reason": "no call centre linked"},
                {"client": "Beaulea", "calls": 2, "reason": "no call centre linked"}]
    monkeypatch.setattr(hp_tools, "_stats_for_window", stats)
    monkeypatch.setattr(hp_tools, "not_counted", left)
    out = await coach_tools.rep_reconcile(None, U, date(2026, 11, 22), date(2026, 11, 28), 5064, 0)
    assert "plus 11 on clients not counted (Lizzie Jayne's 9, no call centre linked, Beaulea 2" in out["line"]
    assert out["gap"] == 5064 - 3691 - 11


# ── D10: speed to lead rows ──────────────────────────────────────────────────

def test_speed_summary_rows_have_p90_and_not_called():
    from ai.team.sales_coach import speed_summary
    rows = [{"client_group_id": "g", "name": "Aura",
             "speed_to_lead": {"leads": 10, "leads_called": 4, "leads_not_called": 6, "median": "5 min",
                               "p90": "2h", "within_target": 2, "within_target_pct": 20.0,
                               "_seconds": [60, 120, 300, 7200]}}]
    out, totals = speed_summary(rows, [{"id": "g", "ghl_location_id": "loc", "call_log_provider": "hotprospector"}])
    assert out[0]["p90"] == "2h" and out[0]["not_called"] == 6
    assert totals["not_called"] == 6 and totals["p90"]


# ── D11: calls-drop table ────────────────────────────────────────────────────

async def test_call_drop_is_sorted_by_percent_with_each_clients_connect_rate(mock_db):
    y = constants.agency_yesterday()

    def rows(now, before, ans_now, ans_before):
        out = [{"date": (y - timedelta(days=n)).isoformat(), "calls": now, "answered": ans_now} for n in range(7)]
        return out + [{"date": (y - timedelta(days=n)).isoformat(), "calls": before, "answered": ans_before}
                      for n in range(7, 14)]
    await mock_db["client_groups"].insert_many([
        {"user_id": "u", "id": "m", "name": "Marika", "hp_daily_calls": rows(0, 2, 0, 1)},          # -100%, -14
        {"user_id": "u", "id": "b", "name": "BBL", "hp_daily_calls": rows(81, 101, 20, 30)},       # -19.8%, -140
    ])
    out = await hp_tools.get_call_trend(mock_db, "u", days=7, periods=2)
    assert [c["client_group_name"] for c in out["clients"]] == ["Marika", "BBL"]
    assert out["clients_order"] == "biggest % drop first"
    table = out["table"].splitlines()
    assert table[2].startswith("| Marika | 0 | 14 | -100% (no calls) | — | 50% |")
    assert "| 24.7% | 29.7% |" in table[3]


# ── D12: a named client next to the agency ───────────────────────────────────

async def test_named_client_gets_its_own_row_even_when_not_counted(mock_db):
    y = constants.agency_yesterday().isoformat()
    await mock_db["client_groups"].insert_many([
        {"user_id": "u", "id": "a", "name": "Aura", "hotprospector_group_id": "h", "call_log_provider": "hotprospector",
         "hp_daily_calls": [{"date": y, "calls": 50, "answered": 10}]},
        {"user_id": "u", "id": "lj", "name": "Lizzie Jayne's", "call_log_provider": "none",
         "hp_daily_calls": [{"date": y, "calls": 9, "answered": 3}]}])
    out = await hp_tools.get_call_center_stats(mock_db, "u", preset="yesterday", compare_with=["lj"])
    [lj] = out["compared_clients"]
    assert lj["total_calls"] == 9 and lj["counted_in_totals"] is False and lj["reason"] == "no call centre linked"
    assert out["totals"]["total_calls"] == 50
    assert "not counted: Lizzie Jayne's 9 (no call centre linked)" in out["counted_line"]


# ── D13: stopped, never -100% ────────────────────────────────────────────────

def test_spend_that_went_to_zero_is_stopped():
    ch = pw.change(pw.totals({"spend": 0, "results": 0}), pw.totals({"spend": 50, "results": 5}))
    assert ch["spend_stopped"] and ch["spend_pct"] is None and ch["spend_text"] == "stopped"
    changes = compare_tools._compute_changes({"spend": 50}, {"spend": 0})
    assert changes["spend"]["text"] == "stopped" and changes["spend"]["pct_change"] is None
    from ai.mcp import compare_mcp
    assert compare_mcp._compute_changes({"spend": 50}, {"spend": 0})["spend"]["text"] == "stopped"


# ── D14: the billing period end ──────────────────────────────────────────────

def test_a_past_period_end_rolls_forward_for_a_live_subscription():
    from services.billing_period import period_end_now
    now = datetime(2026, 11, 30, 0, 50, tzinfo=timezone.utc)
    out = period_end_now({"status": "trialing", "current_period_end": "2026-10-04T05:34:20.517Z"}, now)
    assert out["current_period_end"].startswith("2026-12-04T05:34:20") and out["current_period_end_estimated"]
    ahead = period_end_now({"status": "active", "current_period_end": "2026-12-19T10:20:25Z"}, now)
    assert ahead == {"current_period_end": "2026-12-19T10:20:25Z", "current_period_end_estimated": False}
    ended = period_end_now({"status": "canceled", "current_period_end": "2026-10-04T05:34:20Z"}, now)
    assert ended["current_period_end_estimated"] is False


async def test_a_subscription_payment_refreshes_the_membership(monkeypatch):
    import billing
    seen = []

    async def refresh(payment, mc):
        seen.append(payment["membership"]["id"])
    monkeypatch.setattr(billing, "_refresh_membership", refresh)
    monkeypatch.setattr(billing, "PLAN_METADATA", {"plan_scale": {"id": "scale", "name": "Scale", "max_clients": 25}})
    monkeypatch.setattr("credits.topup_plan_credits", lambda plan_id: 0)
    await billing._handle_payment({"id": "pay_1", "plan": {"id": "plan_scale"}, "membership": {"id": "mem_1"}}, None)
    assert seen == ["mem_1"]
