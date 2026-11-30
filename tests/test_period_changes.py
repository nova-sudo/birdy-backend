"""
QA 2026-11-29 — real period-over-period changes (O3, M5).

Answers showed "+37%" changes no tool had returned: "biggest mover" read one window (get_account_summary),
"which ads to kill" read all-time ad rows, and compare_periods could only pair overlapping presets. These
check the changes the tools now return, the 14-day-minus-7-day shortcut (no Meta call), the live fallback,
the one-window notes, and the per-ad kill / scale rows with the minimum-data verdict. Meta is never called:
window_rows' live path is replaced where a test needs it.
"""

import json

import pytest

from ai.config import MAX_RESULT_CHARS
from ai.tools import buyer_tools, compare_tools, meta_tools, period_windows as pw, summary_tools
from ai.tools.result_shaping import serialize_with_truncation, shape_for_chat
from core.constants import ghl_date_bounds

U = "u@example.com"


def _ins(spend, results, impressions=1000, clicks=50):
    return {"spend": spend, "results": results, "impressions": impressions, "clicks": clicks, "reach": 400}


def _group(gid, name, w7, w14, ads7=(), ads14=(), target=None):
    """A client with last_7d and last_14d buckets (account insights and ad rows)."""
    def bucket(ins, ads):
        return {"metrics": {"insights": ins}, "ads": [dict(a) for a in ads], "campaigns": [], "adsets": []}
    doc = {"id": gid, "user_id": U, "name": name,
           "facebook_cache": {"currency": "GBP", "last_7d": bucket(w7, ads7), "last_14d": bucket(w14, ads14)}}
    if target is not None:
        doc["targets"] = {"cpl": target}
    return doc


def _ad(ad_id, spend, results, impressions):
    return {"id": ad_id, "name": f"Ad {ad_id}", "status": "Active", "spend": spend, "results": results,
            "impressions": impressions, "clicks": 10}


@pytest.fixture
def no_live(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("Meta was called")
    monkeypatch.setattr(meta_tools, "_live_levels", boom)


def test_previous_window_is_the_same_length_just_before():
    assert pw.previous_window("2026-11-22", "2026-11-28") == ("2026-11-15", "2026-11-21")
    assert pw.previous_window("2026-11-01", "2026-11-30") == ("2026-10-02", "2026-10-31")


def test_change_fields():
    now, before = pw.totals(_ins(150, 10)), pw.totals(_ins(100, 20))
    ch = pw.change(now, before)
    assert ch["leads_pct"] == -50.0 and ch["spend_pct"] == 50.0 and ch["cpl_pct"] == 200.0
    assert ch["spend_stopped"] is False
    stopped = pw.change(pw.totals(_ins(0, 0)), before)
    assert stopped["spend_stopped"] is True and stopped["cpl_pct"] is None
    new = pw.change(now, pw.totals({}))
    assert new.get("new") is True and new["leads_pct"] is None


async def test_previous_7_days_is_14d_minus_7d_without_meta(mock_db, no_live):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30)))
    start, end = pw.previous_window(*ghl_date_bounds("last_7d"))
    rows, meta, window, errors = await pw.client_totals(mock_db, U, start, end)
    assert window["source"] == pw.DIFF_SOURCE and not errors
    assert rows["g1"]["spend"] == 100 and rows["g1"]["leads"] == 20 and rows["g1"]["cpl"] == 5


async def test_buckets_from_different_refreshes_are_read_live(mock_db, monkeypatch):
    # 14 days below 7 days: the buckets don't come from one refresh, so the difference is not used.
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(100, 5)))
    seen = {}

    async def live(db, user_id, level, start_date=None, end_date=None, group_ids=None, with_parent=False):
        seen.update(level=level, start=start_date, groups=group_ids)
        return ({"campaigns": [{"client_group_id": "g1", "spend": 80, "results": 4, "impressions": 900, "clicks": 9}]},
                {"start": start_date, "end": end_date, "source": "meta_live"}, [])
    monkeypatch.setattr(meta_tools, "window_rows", live)
    start, end = pw.previous_window(*ghl_date_bounds("last_7d"))
    rows, _, window, _ = await pw.client_totals(mock_db, U, start, end)
    assert seen == {"level": "campaigns", "start": start, "groups": ["g1"]}
    assert rows["g1"]["spend"] == 80 and window["live_for"] == 1


async def test_a_client_meta_could_not_read_has_no_change_not_a_zero(mock_db, monkeypatch):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30)))

    async def live(db, user_id, level, start_date=None, end_date=None, group_ids=None, with_parent=False):
        return {"campaigns": []}, {"start": start_date, "end": end_date, "source": "meta_live"}, ["Acme: rate limit"]
    monkeypatch.setattr(meta_tools, "window_rows", live)
    rows, _, _, errors = await pw.client_totals(mock_db, U, "2026-09-01", "2026-09-07")
    assert rows["g1"] is None and errors == ["Acme: rate limit"]


async def test_account_summary_vs_previous_gives_changes_and_real_bucket_counts(mock_db, no_live):
    await mock_db["client_groups"].insert_many([
        _group("g1", "Falling", _ins(150, 10), _ins(250, 30)),      # leads -50%, CPL +200%: act
        _group("g2", "Steady", _ins(100, 20), _ins(200, 41)),       # leads -2.4%: fine
        _group("g3", "Stopped", _ins(0, 0), _ins(90, 9)),           # spend went to zero: act
        _group("g4", "Idle", _ins(0, 0), _ins(0, 0)),
    ])
    out = await summary_tools.get_account_summary(mock_db, U, preset="last_7d", vs_previous=True)
    by = {g["group_name"]: g for g in out["groups"]}
    assert by["Falling"]["change"]["leads_pct"] == -50.0 and by["Falling"]["change"]["cpl_pct"] == 200.0
    assert by["Falling"]["before"] == {"spend": 100.0, "leads": 20.0, "cpl": 5.0}
    assert by["Stopped"]["change"]["spend_stopped"] is True
    assert out["previous_window"]["source"] == pw.DIFF_SOURCE
    assert out["buckets"]["act"] == {"count": 2, "clients": ["Falling", "Stopped"]}
    assert out["buckets"]["fine"]["count"] == 1 and out["buckets"]["idle"]["count"] == 1
    assert out["groups"][0]["group_name"] == "Falling"  # biggest move in leads first
    assert out["bucket_line"] == "Act · 2 / Watch · 0 / Fine · 1"
    assert "change" in out["note"]


async def test_account_summary_without_vs_previous_says_it_is_one_window(mock_db):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30)))
    out = await summary_tools.get_account_summary(mock_db, U, preset="last_7d")
    assert "not changes" in out["note"] and "vs_previous=true" in out["note"]
    assert "change" not in out["groups"][0]
    chat = json.loads(serialize_with_truncation(shape_for_chat("get_account_summary", out)))
    assert "not changes" in chat["note"]


async def test_vs_previous_has_no_previous_for_all_time(mock_db):
    out = await summary_tools.get_account_summary(mock_db, U, preset="maximum", vs_previous=True)
    assert "error" in out


async def test_summary_with_changes_fits_the_chat_budget(mock_db, no_live):
    await mock_db["client_groups"].insert_many([
        _group(f"hello@agency.example_{i:013d}_{i}", f"Client number {i} with a long name", _ins(100 + i, 10 + i),
               _ins(300, 80, impressions=2000, clicks=100)) for i in range(45)])
    out = await summary_tools.get_account_summary(mock_db, U, preset="last_7d", vs_previous=True)
    chat = serialize_with_truncation(shape_for_chat("get_account_summary", out))
    assert len(chat) <= MAX_RESULT_CHARS and "_truncated" not in chat
    assert sum(b["count"] for b in json.loads(chat)["buckets"].values()) == 45
    assert json.loads(chat)["groups"][0]["change"]


async def test_compare_periods_explicit_windows(mock_db, no_live):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30)))
    s7, e7 = ghl_date_bounds("last_7d")
    ps, pe = pw.previous_window(s7, e7)
    out = await compare_tools.compare_periods(mock_db, U, start_a=ps, end_a=pe, start_b=s7, end_b=e7)
    ch = out["groups"][0]["changes"]
    assert ch["results"]["pct_change"] == -50.0 and ch["spend"]["pct_change"] == 50.0
    assert out["window_a"]["source"] == pw.DIFF_SOURCE and out["window_b"]["source"] == "cache:last_7d"


async def test_compare_periods_moves_overlapping_windows_apart(mock_db, no_live):
    # QA4 D3: windows that share days are never compared; the later one is set against the days just before it.
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30)))
    s7, e7 = ghl_date_bounds("last_7d")
    s14, _ = ghl_date_bounds("last_14d")
    ps, pe = pw.previous_window(s7, e7)
    out = await compare_tools.compare_periods(mock_db, U, start_a=s14, end_a=e7, start_b=s7, end_b=e7)
    assert (out["window_a"]["start"], out["window_a"]["end"]) == (ps, pe)
    assert (out["window_b"]["start"], out["window_b"]["end"]) == (s7, e7)
    assert "share days" in out["note"] and out["windows_moved"] is True
    assert out["groups"][0]["changes"]["results"]["pct_change"] == -50.0


async def test_compare_periods_moves_overlapping_presets_apart(mock_db, no_live):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30)))
    out = await compare_tools.compare_periods(mock_db, U, "last_14d", "last_7d")
    s7, e7 = ghl_date_bounds("last_7d")
    assert (out["window_b"]["start"], out["window_b"]["end"]) == (s7, e7)
    assert out["window_a"]["end"] < s7 and "share days" in out["note"]
    # 20 leads in the 7 days before (30 in 14 minus 10 in 7) against 10 now: the real change, never 30 -> 10.
    assert out["groups"][0]["changes"]["results"]["pct_change"] == -50.0


async def test_mcp_compare_periods_takes_windows(mock_db, set_current_user, no_live):
    from ai.mcp import compare_mcp
    set_current_user(U)
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(150, 10), _ins(250, 30, 2500, 120)))
    s7, e7 = ghl_date_bounds("last_7d")
    ps, pe = pw.previous_window(s7, e7)
    fn = getattr(compare_mcp.compare_periods, "fn", compare_mcp.compare_periods)
    out = await fn(start_a=ps, end_a=pe, start_b=s7, end_b=e7)
    assert out["groups"][0]["changes"]["results"]["pct_change"] == -50.0
    assert out["groups"][0]["cpl_drivers"] is not None


async def test_insights_without_dates_say_all_time(mock_db):
    await mock_db["client_groups"].insert_one({"id": "g1", "user_id": U, "name": "Acme", "facebook_cache": {
        "maximum": {"ads": [_ad("a1", 10, 1, 500)], "adsets": [], "campaigns": [], "metrics": {}}}})
    out = await meta_tools.get_ad_insights(mock_db, U)
    assert out["window_served"]["source"] == "cache:maximum"
    assert "ALL TIME" in out["note"] and "get_ad_changes" in out["note"]


async def test_dated_insights_say_one_window_not_changes(mock_db):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(1, 1), _ins(1, 1), ads7=[_ad("a1", 10, 1, 500)]))
    s, e = ghl_date_bounds("last_7d")
    out = await meta_tools.get_ad_insights(mock_db, U, start_date=s, end_date=e)
    assert "not changes" in out["note"] and "ALL TIME" not in out["note"]


async def test_ad_changes_rows_signals_and_counts(mock_db, no_live):
    ads7 = [_ad("kill", 60, 2, 4000),     # CPL 30 against a 5 target
            _ad("scale", 40, 10, 3000),   # CPL 4, was 5
            _ad("early", 3, 0, 200),      # under 1.5x target spend and 1,000 impressions
            _ad("new", 20, 5, 1500)]
    ads14 = [_ad("kill", 100, 6, 7000), _ad("scale", 90, 20, 6000), _ad("early", 3, 0, 200),
             _ad("new", 20, 5, 1500), _ad("gone", 50, 5, 3000)]
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(1, 1), _ins(2, 2), ads7, ads14, target=5))
    out = await buyer_tools.get_ad_changes(mock_db, U)
    assert out["previous_window"]["source"] == pw.DIFF_SOURCE
    by = {a["ad_id"]: a for a in out["ads"]}
    assert by["kill"]["signal"] == "kill_candidate" and by["kill"]["change"]["leads_pct"] == -50.0
    assert by["kill"]["before"] == {"spend": 40.0, "leads": 4.0, "cpl": 10.0}
    assert by["scale"]["signal"] == "scale_candidate" and by["scale"]["change"]["cpl_pct"] == -20.0
    assert by["early"]["signal"] == "too_early"
    assert by["new"]["change"].get("new") is True
    assert out["counts"] == {"kill_candidate": 1, "scale_candidate": 2, "too_early": 1}
    assert out["stopped_since_previous"] == 1
    assert out["buckets"] == {"Kill": 1, "Scale": 2, "Too early": 1}
    # QA3 G1: one line a group, naming its worst (Act) or best (Fine) ads, plus a ready bold answer line
    lines = out["bucket_line"].split("\n")
    assert [ln.split(" — ")[0].split(" (")[0] for ln in lines] == ["Act · 1", "Watch · 0", "Fine · 2", "Too early · 1"]
    assert "kill · Acme" in lines[0] and lines[0].endswith("(kill)")
    assert out["answer_line"].startswith("**Kill 1, scale 2**")
    # QA2 D8: spend is money and impressions are there; the % changes have their own columns.
    assert out["table"][0] == {"ad": "Ad kill · Acme", "call": "kill", "spend": "£60.00", "impressions": 4000,
                               "leads": 2, "cpl": "£30.00", "target_cpl": "£5.00", "spend_change": "+50%",
                               "leads_change": "-50%", "cpl_change": "+200%"}
    assert {r["call"] for r in out["table"]} == {"kill", "scale"}
    assert [a["ad_id"] for a in out["ads"]] == ["kill", "scale", "new", "early"]  # biggest spend first


async def test_ad_changes_other_dates_read_both_windows(mock_db, monkeypatch):
    await mock_db["client_groups"].insert_one(_group("g1", "Acme", _ins(1, 1), _ins(2, 2), target=5))
    calls = []

    async def live(db, user_id, level, start_date=None, end_date=None, group_ids=None, with_parent=False):
        calls.append((level, start_date, end_date))
        spend = 50 if start_date == "2026-11-01" else 25
        return ({"ads": [{**_ad("a1", spend, 5, 2000), "client_group_id": "g1", "client_group_name": "Acme"}]},
                {"start": start_date, "end": end_date, "source": "meta_live"}, [])
    monkeypatch.setattr(meta_tools, "window_rows", live)
    out = await buyer_tools.get_ad_changes(mock_db, U, start_date="2026-11-01", end_date="2026-11-07")
    assert calls == [("ads", "2026-11-01", "2026-11-07"), ("ads", "2026-10-25", "2026-10-31")]
    assert out["ads"][0]["change"]["spend_pct"] == 100.0


def test_ad_changes_is_marketing_gurus():
    from ai.team import definitions as defs
    assert "get_ad_changes" in buyer_tools.READ_TOOLS and "get_ad_changes" in defs.MEDIA_BUYER_READ
