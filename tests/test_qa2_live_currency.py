"""
QA round 2, D1: month-to-date spend looked 27% low.

Lizzie Jayne's is a USD ad account in a GBP agency. The cached presets are stored converted into the owner's
currency (£633 for 1-28 Nov); the live tools returned Meta's raw dollars ($864) with no currency on them, so
"live Meta" read as £864 and the cache looked like it had lost a quarter of the spend. Every live read now
comes back in the cached presets' currency and says so.
"""

import pytest

import ai.mcp.meta_live_mcp as mcp_mod
import ai.tools.meta_live_tools as tools_mod
import ai.tools.multi_window_tools as mw_mod
from ai.tools import display_money as dm
from core.database import DB_NAME

USER = "owner@example.com"
RATE = 0.74347


@pytest.fixture
def db(mock_mongo_client, monkeypatch):
    monkeypatch.setattr("services.creatives.verdict._converter_rate", lambda a, b: RATE if (a, b) == ("USD", "GBP") else 1.0)
    return mock_mongo_client[DB_NAME]


async def _seed(db, account_currency="USD"):
    await db["users"].insert_one({"user_id": USER, "default_currency": "GBP"})
    await db["client_groups"].insert_one({"id": "g1", "name": "Lizzie", "user_id": USER,
                                          "meta_ad_account_id": "act_1", "ad_account_currency": account_currency})


def _live_payload(*_a, **_k):
    camp = {"id": "c1", "name": "C", "status": "Active", "spend": 865.23, "impressions": 87603, "clicks": 4263,
            "reach": 1, "results": 224, "cpm": 9.88, "cpc": 0.2, "ctr": 4.87}
    return {"campaigns": [dict(camp)], "adsets": [], "ads": [],
            "metrics": {"insights": {"spend": 865.23, "results": 224, "cpm": 9.88, "cpc": 0.2}}}


@pytest.fixture
def token(monkeypatch):
    async def tok(*_a, **_k):
        return {"access_token": "T"}
    for m in (tools_mod, mcp_mod, mw_mod):
        monkeypatch.setattr(m, "get_facebook_token", tok)


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["tools", "mcp"])
async def test_live_insights_come_back_in_the_cached_currency(db, token, monkeypatch, set_current_user, via):
    await _seed(db)
    set_current_user(USER)

    async def fetch(*a, **k):
        return _live_payload()
    mod = tools_mod if via == "tools" else mcp_mod
    monkeypatch.setattr(mod, "_fetch_insights_live", fetch)
    if via == "tools":
        out = await tools_mod.get_meta_insights_live(db, USER, "2026-11-01", "2026-11-28")
    else:
        out = await mcp_mod.get_meta_insights_live.fn("2026-11-01", "2026-11-28")
    g = out["groups"][0]
    assert g["currency"] == "GBP" and g["account_currency"] == "USD"
    assert g["aggregated_metrics"]["spend"] == round(865.23 * RATE, 2)   # £643.27, not "£865.23"
    assert g["items"][0]["spend"] == round(865.23 * RATE, 2)
    assert g["aggregated_metrics"]["results"] == 224                    # counts are never converted


@pytest.mark.asyncio
async def test_monthly_and_daily_series_are_converted_too(db, token, monkeypatch):
    await _seed(db)

    async def monthly(*a, **k):
        return {"months": [{"month": "2026-11", "spend": 100.0, "results": 10, "cpm": 5.0}]}

    async def daily(*a, **k):
        # Yesterday, inside the 2-day window on any date (it was a fixed 27 Nov, outside it from 30 Nov on).
        day = (__import__("datetime").date.today() - __import__("datetime").timedelta(days=1)).isoformat()
        return {"days": [{"date_start": day, "spend": 100.0, "impressions": 1, "clicks": 1, "reach": 1,
                          "results": 4}]}
    monkeypatch.setattr(tools_mod, "_fetch_monthly_insights_live", monthly)
    monkeypatch.setattr(mw_mod, "_fetch_daily_insights", daily)
    out = await tools_mod.get_meta_insights_monthly(db, USER, 2026)
    assert out["groups"][0]["months"][0]["spend"] == round(100 * RATE, 2)
    assert out["groups"][0]["currency"] == "GBP"
    d = await mw_mod.get_daily_metrics(db, USER, days=2)
    assert d["groups"][0]["currency"] == "GBP"
    assert sum(x["spend"] for x in d["groups"][0]["days"]) == pytest.approx(round(100 * RATE, 2))


@pytest.mark.asyncio
async def test_same_currency_account_is_untouched(db):
    await _seed(db, account_currency="GBP")
    g = (await db["client_groups"].find({}, {"_id": 0}).to_list(None))
    await dm.annotate_groups(db, USER, g)
    assert g[0][dm.RATE_KEY] == 1.0 and dm.money_note(g[0]) == {"currency": "GBP"}
    row = {"spend": 10.0}
    assert dm.convert_live({"campaigns": [row]}, g[0])["campaigns"][0]["spend"] == 10.0
