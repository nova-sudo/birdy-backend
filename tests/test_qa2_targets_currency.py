"""QA round 2: D3 (the £50 agency default judged as a client's CPL target) and D10 (Lizzie Jayne's suggestions
written with "$" over pound figures)."""

import time

import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from ai.suggestions.agents.useless_ad_purger import currency_symbol, resolve_currency
from core.config import JWT_ALGORITHM, JWT_SECRET

U = "owner@example.com"


def _ads(cpls, leads=4):
    return {f"a{i}": {"spend": c * leads, "results": leads} for i, c in enumerate(cpls)}


def _app_client(user=U):
    from main import app
    token = pyjwt.encode({"sub": user, "exp": int(time.time()) + 600, "type": "access"}, JWT_SECRET,
                         algorithm=JWT_ALGORITHM)
    c = TestClient(app)
    c.cookies.set("auth_token", token)
    return c


async def _seed(mock_db):
    await mock_db["users"].insert_one({"user_id": U, "default_currency": "GBP", "default_targets": {"cpl": 50}})
    fc = {"currency": "GBP", "entities": {"ads": [{"id": f"a{i}", "name": f"Ad {i}"} for i in range(3)],
                                          "campaigns": [], "adsets": []},
          "presets": {"last_30d": {"ads": _ads([3.0, 4.0, 5.0])}, "last_7d": {"metrics": {"insights": {}}}}}
    await mock_db["client_groups"].insert_many([
        {"user_id": U, "id": "g1", "name": "Default-target client", "targets": {"cpl": 50.0}, "facebook_cache": fc},
        {"user_id": U, "id": "g2", "name": "Own-target client", "targets": {"cpl": 6}, "facebook_cache": fc},
    ])


@pytest.mark.parametrize("preset", ["last_7d", "last_30d"])
async def test_d3_client_groups_serve_the_resolved_cpl_target(mock_db, preset):
    await _seed(mock_db)
    r = _app_client().get(f"/api/client-groups?date_preset={preset}")
    assert r.status_code == 200, r.text
    by_id = {g["id"]: g for g in r.json()["client_groups"]}
    d = by_id["g1"]["cpl_target"]
    # Not £50: the band from its own ads (median 4, top 5), and flagged as an implausible default.
    assert d["source"] == "agency_default" and d["trusted"] is False and d["implausible"] is True
    assert d["target"] == 5.0 and d["band"] == {"median": 4.0, "low": 3.2, "high": 5.0}
    own = by_id["g2"]["cpl_target"]
    assert own["source"] == "own" and own["target"] == 6.0 and own["trusted"] is True
    assert by_id["g1"]["targets"]["cpl"] == 50.0      # the stored setting itself is untouched


async def test_d10_suggestion_currency_is_the_currency_the_money_is_in(mock_db):
    # A USD ad account whose cached money the refresh converted to the owner's GBP.
    lizzie = {"id": "lj", "ad_account_currency": "USD", "facebook_cache": {"currency": "GBP", "original_currency": "USD"}}
    assert await resolve_currency(mock_db, U, lizzie) == "GBP"
    assert await currency_symbol(mock_db, U, lizzie) == "£"
    # Not loaded with the group: read from the stored document.
    await mock_db["client_groups"].insert_one({"id": "lj2", "user_id": U, **{k: v for k, v in lizzie.items() if k != "id"}})
    assert await resolve_currency(mock_db, U, {"id": "lj2", "ad_account_currency": "USD"}) == "GBP"
    # Nothing cached yet: the owner's currency, which is what the refresh will convert into.
    await mock_db["users"].insert_one({"user_id": U, "default_currency": "GBP"})
    assert await resolve_currency(mock_db, U, {"id": "new", "ad_account_currency": "USD", "facebook_cache": {}}) == "GBP"


async def test_d10_agent_cards_keep_the_account_currency_of_raw_meta_rows(mock_db):
    """agent_ad_days stores Meta's spend unconverted, so the stock agents' cards stay in the account's currency."""
    from ai.agents.snapshot import load_client_ctx
    await mock_db["users"].insert_one({"user_id": U, "default_currency": "GBP"})
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "lj", "name": "Lizzie", "ad_account_currency": "USD",
                                               "facebook_cache": {"currency": "GBP", "original_currency": "USD"}})
    ctx = await load_client_ctx(mock_db, U, "lj", {"_id": "a1"})
    assert ctx.currency_symbol == "$"
    assert await currency_symbol(mock_db, U, {"id": "lj", "ad_account_currency": "USD",
                                              "facebook_cache": {"currency": "GBP"}}) == "£"
