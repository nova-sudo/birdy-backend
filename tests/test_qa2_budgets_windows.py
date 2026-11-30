"""QA round 2: D2 (ad-set spend under CBO, the window every result states) and D6 (compact pacing that reads
CBO budgets). Meta is faked through services/meta_buyer; mongomock."""

import json
from datetime import datetime, timezone

import pytest

from ai.tools import buyer_tools as bt
from ai.tools import meta_tools as mt
from core import constants
from tests.test_qa_buyer import ACT, FakeMeta, meta, _client  # noqa: F401
from tests.test_agent_team import U



# ── D2: CBO ad sets carry their own spend ────────────────────────────────────

async def test_d2_cbo_adsets_carry_spend_and_reconcile(mock_db, meta):
    await _client(mock_db)
    meta.lists[f"{ACT}/adsets"] = [
        {"id": "s1", "name": "Testing", "campaign": {"id": "c1", "name": "CBO", "daily_budget": "1666"}},
    ]
    meta.lists[f"{ACT}/insights"] = [   # the paused "Main" ad set spent too
        {"adset_id": "s1", "spend": "90.97", "impressions": "9903", "actions": []},
        {"adset_id": "s2", "spend": "25.64", "impressions": "3068", "actions": []},
    ]
    out = await bt.get_budgets(mock_db, U, level="adset", start_date="2026-11-22", end_date="2026-11-28")
    [cl] = out["clients"]
    [s1] = cl["adsets"]
    assert s1["budget_level"] == "CBO" and s1["spend"] == 90.97 and s1["impressions"] == 9903
    assert cl["window_spend"] == 116.61 and cl["spend_not_listed"] == 25.64
    assert out["window"] == {"start_date": "2026-11-22", "end_date": "2026-11-28"}
    ins = next(p for path, p in meta.gets if path == f"{ACT}/insights")
    assert ins["level"] == "adset" and json.loads(ins["time_range"]) == {"since": "2026-11-22", "until": "2026-11-28"}


def test_d2_stamped_window_is_the_accounts_own_day():
    now = datetime(2026, 11, 29, 1, 13, tzinfo=timezone.utc)      # 17:13 on the 28th in Los Angeles
    assert constants.stamped_window("last_7d", "America/Los_Angeles", now) == {
        "start": "2026-11-21", "end": "2026-11-27", "as_of": "2026-11-28"}
    assert constants.stamped_window("last_7d", "Europe/London", now)["end"] == "2026-11-28"
    assert constants.stamped_window("this_month", None, now)["start"] == "2026-11-01"


async def test_d2_stale_cached_bucket_is_read_live_for_the_stated_dates(mock_db, monkeypatch):
    s, e = constants.ghl_date_bounds("last_7d")
    fresh = {"window": {"start": s, "end": e}, "campaigns": {"c1": {"spend": 10.0}}}
    old = {"window": {"start": "2020-01-01", "end": "2020-01-07"}, "campaigns": {"c2": {"spend": 99.0}}}
    for gid, bucket, cid in (("g1", fresh, "c1"), ("g2", old, "c2")):
        await mock_db["client_groups"].insert_one({
            "user_id": U, "id": gid, "name": gid, "facebook_cache": {
                "entities": {"campaigns": [{"id": cid, "name": cid}], "adsets": [], "ads": []},
                "presets": {"last_7d": bucket}}})
    asked = {}

    async def live(db, user_id, start, end, levels, group_ids=None):
        asked.update(start=start, end=end, ids=group_ids)
        return {lv: [{"id": "c2", "spend": 12.0, "client_group_id": "g2"}] for lv in levels}, []
    monkeypatch.setattr(mt, "_live_levels", live)
    rows, served, _ = await mt.window_rows(mock_db, U, "campaigns", s, e)
    assert asked == {"start": s, "end": e, "ids": ["g2"]} and served["live_for"] == 1
    assert sorted(r["spend"] for r in rows["campaigns"]) == [10.0, 12.0]     # never the 2020 bucket's 99


# ── D6: pacing is compact and reads CBO budgets ──────────────────────────────

def test_d6_daily_budget_counts_cbo_once_and_abo_adsets():
    camps = [
        {"daily_budget": "1666", "effective_status": "ACTIVE",
         "adsets": {"data": [{"daily_budget": None, "effective_status": "ACTIVE"}] * 3}},   # CBO
        {"effective_status": "ACTIVE", "adsets": {"data": [{"daily_budget": "500", "effective_status": "ACTIVE"},
                                                           {"daily_budget": "700", "effective_status": "PAUSED"}]}},
    ]
    assert bt.daily_budget_of(camps, "GBP") == {"daily": 21.66, "cbo": 1, "abo": 1, "lifetime_only": 0}


async def test_d6_pacing_uses_meta_budgets_without_a_target_and_stays_small(mock_db, meta):
    for i in range(40):
        await mock_db["client_groups"].insert_one({
            "user_id": U, "id": f"g{i}", "name": f"Client {i:02d}", "meta_ad_account_id": f"act_{i}",
            "ad_account_currency": "GBP", "facebook_cache": {"currency": "GBP", "presets": {
                "this_month": {"metrics": {"insights": {"spend": 10.0 * i}}}}}})
        meta.lists[f"act_{i}/campaigns"] = [{"daily_budget": "1666", "effective_status": "ACTIVE"}]
    out = await bt.get_budget_pacing(mock_db, U)
    assert out["clients_total"] == 40 and out["summary"]["no_budget"] == 0
    assert out["summary"]["from_meta_budgets"] == 40 and out["clients_shown"] == bt.PACING_ROWS
    row = out["clients"][0]
    assert row["budget_source"] == "meta_daily_budgets" and row["daily_budget"] == 16.66
    assert out["currency"] == "GBP" and "currency" not in row
    assert len(json.dumps(out)) < 8000      # MAX_RESULT_CHARS: the whole agency fits one result


async def test_d6_budgets_across_clients_are_brief(mock_db, meta):
    for i in range(3):
        await _client(mock_db, gid=f"g{i}", name=f"C{i}", act=f"act_{i}")
        meta.lists[f"act_{i}/adsets"] = [
            {"id": f"s{n}", "name": f"Set {n}", "campaign": {"id": "c", "daily_budget": "1000"},
             "learning_stage_info": {"status": "LEARNING"}, "optimization_goal": "LEAD_GENERATION"}
            for n in range(9)]
        meta.lists[f"act_{i}/insights"] = [{"adset_id": f"s{n}", "spend": str(n), "actions": []} for n in range(9)]
    out = await bt.get_budgets(mock_db, U, level="adset")
    cl = out["clients"][0]
    assert len(cl["adsets"]) == bt.BUDGET_ROWS_MULTI and cl["adsets"][0]["spend"] == 8.0
    assert cl["adsets"][0]["learning"] == "LEARNING" and "optimization_goal" not in cl["adsets"][0]
    assert cl["more_rows"] == {"rows": 4, "spend": 6.0}


# ── D5: per-client connection health ─────────────────────────────────────────

async def test_d5_connections_come_from_each_clients_own_sync(mock_db, meta):
    from datetime import timedelta
    now = datetime.utcnow()
    perm = ('maximum: Facebook auth/permission error for account act_2: {"error":{"message":"(#200) Ad account '
            'owner has NOT grant ads_management or ads_read permission"}}')
    await mock_db["client_groups"].insert_many([
        {"user_id": U, "id": "ok", "name": "Aura", "meta_ad_account_id": "act_1", "ad_account_currency": "GBP",
         "meta_refresh_status": "complete", "last_meta_refresh": now},
        {"user_id": U, "id": "cbb", "name": "Contoured Body Bedford", "meta_ad_account_id": "act_2",
         "meta_refresh_status": "error", "meta_token_error": True, "meta_refresh_error": perm,
         "last_meta_refresh": now - timedelta(days=8)},
        {"user_id": U, "id": "bbl", "name": "BBL Lanarkshire", "client_status": "Inactive",
         "meta_ad_account_id": "act_3", "meta_refresh_status": "error", "meta_refresh_error": perm,
         "last_meta_refresh": now - timedelta(days=8)},
    ])
    meta.objects["act_1"] = {"account_status": 1, "currency": "GBP"}
    meta.fail["act_2"] = __import__("services.meta_buyer", fromlist=["MetaError"]).MetaError(perm, code=200)
    out = await bt.get_account_health(mock_db, U)
    con = out["connections"]
    assert con["counts"] == {"no_access": 2, "stale": 0, "ok": 1}
    assert [c["client"]["name"] for c in con["clients"]] == ["Contoured Body Bedford", "BBL Lanarkshire"]
    # Plain words, never the scope name (QA4 D8).
    assert "lost permission to read ads" in con["clients"][0]["issue"] and con["clients"][1]["active"] is False
    assert "ads_read" not in con["clients"][0]["issue"]
    assert "token" not in out and "connections" in out["owner_login"]["note"]
