"""
QA 2026-11-29 — data windows (M1, M8, M19).

M1: a past range (1-7 Oct, 1-7 Nov) came back as last_7d's numbers, because the
cache preset was picked by the range's LENGTH. The cache is used now only when a
preset's own dates equal the request; anything else goes live, and every result
says which dates it covers (window_served).
M8: a campaign at 116.61 listed one ad set at 90.97. Children now reconcile to
the parent with an "Unlisted" row, and rows past the cut become one "other" row.
M19: "last 7 days" was 8 days including a partial today in one place and 7 days
ending yesterday in another (Meta). It is the 7 complete days ending yesterday.
"""

from datetime import date, timedelta
from core.constants import agency_today

import pytest

from ai.tools import meta_tools
from core.constants import ghl_date_bounds, preset_window, window_range
from core.utils import preset_date_bounds

U = "u@example.com"
TODAY = agency_today()
YESTERDAY = TODAY - timedelta(days=1)


# ── M19: one "last N days" ───────────────────────────────────────────────────

@pytest.mark.parametrize("preset, days", [("last_7d", 7), ("last_14d", 14), ("last_30d", 30)])
def test_last_n_days_is_n_complete_days_ending_yesterday(preset, days):
    start, end = ghl_date_bounds(preset)
    assert end == YESTERDAY.isoformat()
    assert (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 == days
    assert preset_date_bounds(preset) == (start, end)
    assert window_range({"preset": preset}) == (date.fromisoformat(start), date.fromisoformat(end))
    assert preset_window(preset)["includes_today"] is False


def test_this_month_says_today_is_partial():
    assert preset_window("this_month") == {"preset": "this_month", "start": TODAY.replace(day=1).isoformat(),
                                           "end": TODAY.isoformat(), "includes_today": True}


# ── M1: the cache only for its own dates ─────────────────────────────────────

def test_pick_preset_matches_dates_not_length():
    s, e = ghl_date_bounds("last_7d")
    assert meta_tools._pick_preset(s, e) == "last_7d"
    assert meta_tools._pick_preset(None, None) == "maximum"
    assert meta_tools._pick_preset(YESTERDAY.isoformat(), YESTERDAY.isoformat()) == "yesterday"
    assert meta_tools._pick_preset(TODAY.isoformat(), TODAY.isoformat()) == "today"
    # the same length, other dates: no preset
    assert meta_tools._pick_preset("2026-10-01", "2026-10-07") is None
    assert meta_tools._pick_preset("2026-11-01", "2026-11-07") is None
    assert meta_tools._pick_preset("bad", "2026-11-07") is None


def _group_with_cache(gid="g1", **buckets):
    # the legacy bucket shape (facebook_cache.<preset>), which read_preset still reads
    return {"id": gid, "user_id": U, "name": "Acme", "facebook_cache": buckets}


async def test_exact_preset_reads_the_cache_and_says_so(mock_db, monkeypatch):
    await mock_db["client_groups"].insert_one(_group_with_cache(last_7d={
        "campaigns": [{"id": "c1", "name": "Camp", "spend": 70.0, "results": 7}]}))

    async def no_live(*a, **k):
        raise AssertionError("an exact preset must not go live")

    monkeypatch.setattr(meta_tools, "_live_levels", no_live)
    s, e = ghl_date_bounds("last_7d")
    out = await meta_tools.get_campaign_insights(mock_db, U, start_date=s, end_date=e)
    assert out["window_served"] == {"start": s, "end": e, "source": "cache:last_7d"}
    assert out["insights"][0]["spend"] == 70.0


async def test_a_past_range_goes_live_with_its_own_dates(mock_db, monkeypatch):
    await mock_db["client_groups"].insert_one(_group_with_cache(last_7d={
        "campaigns": [{"id": "c1", "name": "Camp", "spend": 70.0}]}))
    seen = {}

    async def live(db, user_id, start, end, levels, group_ids=None):
        seen.update(start=start, end=end, levels=levels)
        return {lv: [{"id": "c1", "name": "Camp", "spend": 12.5, "client_group_id": "g1",
                      "client_group_name": "Acme"}] if lv == "campaigns" else [] for lv in levels}, []

    monkeypatch.setattr(meta_tools, "_live_levels", live)
    oct_ = await meta_tools.get_campaign_insights(mock_db, U, start_date="2026-10-01", end_date="2026-10-07")
    assert seen == {"start": "2026-10-01", "end": "2026-10-07", "levels": ("campaigns",)}
    assert oct_["window_served"] == {"start": "2026-10-01", "end": "2026-10-07", "source": "meta_live"}
    assert oct_["insights"][0]["spend"] == 12.5  # never last_7d's 70


async def test_bad_dates_are_an_error_not_all_time(mock_db):
    out = await meta_tools.get_ad_insights(mock_db, U, start_date="2026-11-07", end_date="2026-11-01")
    assert "error" in out


# ── M8: children reconcile to the parent ─────────────────────────────────────

async def test_adsets_reconcile_to_their_campaign(mock_db):
    await mock_db["client_groups"].insert_one(_group_with_cache(last_7d={
        "campaigns": [{"id": "c1", "name": "Spring", "spend": 116.61, "results": 10}],
        "adsets": [{"id": "s1", "name": "Broad", "campaign_id": "c1", "spend": 90.97, "results": 8}]}))
    s, e = ghl_date_bounds("last_7d")
    out = await meta_tools.get_adset_insights(mock_db, U, start_date=s, end_date=e)
    rows = out["insights"]
    assert [r["name"] for r in rows] == ["Broad", "Unlisted under Spring"]
    assert rows[1]["spend"] == pytest.approx(25.64) and rows[1]["results"] == 2
    assert sum(r["spend"] for r in rows) == pytest.approx(116.61)
    assert out["unlisted_rows"] == 1 and out["total_spend"] == pytest.approx(116.61)


def test_rows_past_the_cut_become_one_other_row():
    rows = [{"id": str(i), "spend": float(i + 1), "results": 1, "client_group_id": "g1",
             "client_group_name": "Acme"} for i in range(25)]
    shaped = meta_tools.shape_cached_insights(rows)
    other = shaped["insights"][-1]
    assert other["other"] is True and other["rows"] == 5
    assert other["spend"] == sum(range(1, 6))
    assert sum(r["spend"] for r in shaped["insights"]) == sum(range(1, 26))
    assert shaped["shown"] == 20 and shaped["total"] == 25


def test_live_items_reconcile_too():
    from ai.tools.meta_live_tools import shape_live_items
    data = {"campaigns": [{"id": "c1", "name": "Spring", "spend": 50.0, "results": 5}],
            "adsets": [{"id": "s1", "campaign_id": "c1", "name": "A", "spend": 30.0, "results": 3}]}
    out = shape_live_items(data, "adset", {"id": "g1", "name": "Acme"})
    assert [r["spend"] for r in out["items"]] == [30.0, 20.0]
    assert out["total_items"] == 1
