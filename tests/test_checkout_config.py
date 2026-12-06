"""
tests/test_checkout_config.py
-----------------------------
The checkout the app opens for a plan, and how an affiliate gets onto it.

Whop credits an affiliate's commission for a checkout *configuration* created
with the affiliate on it, not for the one the embedded checkout makes itself
from an `affiliateCode` option (checked against Whop's sandbox: the first paid
$97 with no payout line, the second paid $10 with "Affiliate payout −$3.00").
"""

import contextlib
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import billing

USER = "new@agency.com"
PLAN = "plan_starter"


class FakeStatusError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code
        self.body = {"error": {"type": "bad_request", "message": message}}


class FakeWhop:
    def __init__(self, fail_on_affiliate=None):
        self.calls = []
        self.fail_on_affiliate = fail_on_affiliate
        self.checkout_configurations = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if kwargs.get("affiliate_code") and self.fail_on_affiliate:
            raise self.fail_on_affiliate
        return SimpleNamespace(id="ch_1", affiliate_code=kwargs.get("affiliate_code"))


@pytest.fixture
def whop(monkeypatch):
    fake = FakeWhop()
    monkeypatch.setattr(billing, "_whop", lambda: fake)
    return fake


@pytest.fixture
def api(mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client

    monkeypatch.setattr(billing, "get_mongo_client", fake_client)
    monkeypatch.setattr(billing, "_targetable_plans", lambda: [{"plan_id": PLAN}])
    return billing


@pytest.mark.asyncio
async def test_the_affiliate_and_the_account_ride_on_the_configuration(whop):
    config = await billing.create_checkout_config(PLAN, USER, "terseallergy")

    assert config.id == "ch_1"
    assert whop.calls == [
        {"plan_id": PLAN, "metadata": {"user_id": USER}, "affiliate_code": "terseallergy"}
    ]


@pytest.mark.asyncio
async def test_no_affiliate_means_no_affiliate_code(whop):
    await billing.create_checkout_config(PLAN, USER, None)

    assert whop.calls == [{"plan_id": PLAN, "metadata": {"user_id": USER}}]


@pytest.mark.asyncio
async def test_a_code_whop_refuses_is_dropped_not_fatal(whop):
    whop.fail_on_affiliate = FakeStatusError(
        400, "The affiliate code you provided is not a valid Whop user."
    )

    config = await billing.create_checkout_config(PLAN, USER, "ghost")

    assert config.id == "ch_1"
    assert "affiliate_code" not in whop.calls[-1]
    assert len(whop.calls) == 2


@pytest.mark.asyncio
async def test_any_other_whop_failure_still_fails(whop):
    whop.fail_on_affiliate = FakeStatusError(403, "Actor is missing checkout_configuration:create")

    with pytest.raises(HTTPException) as exc:
        await billing.create_checkout_config(PLAN, USER, "terseallergy")

    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_the_endpoint_uses_the_code_saved_at_signup(api, whop, mock_db):
    await mock_db["users"].insert_one({"user_id": USER, "referred_by": {"code": "terseallergy"}})

    out = await api.checkout_config(api.CheckoutConfigRequest(plan_id=PLAN), USER)

    assert out == {"id": "ch_1", "affiliate": True}
    assert whop.calls[0]["affiliate_code"] == "terseallergy"


@pytest.mark.asyncio
async def test_a_buyer_who_was_not_referred_checks_out_plain(api, whop, mock_db):
    await mock_db["users"].insert_one({"user_id": USER})

    out = await api.checkout_config(api.CheckoutConfigRequest(plan_id=PLAN), USER)

    assert out == {"id": None, "affiliate": False}
    assert whop.calls == []


@pytest.mark.asyncio
async def test_a_plan_that_is_not_for_sale_is_refused(api, whop):
    with pytest.raises(HTTPException) as exc:
        await api.checkout_config(api.CheckoutConfigRequest(plan_id="plan_secret"), USER)

    assert exc.value.status_code == 400
    assert whop.calls == []
