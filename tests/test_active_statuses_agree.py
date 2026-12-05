"""Every billing check agrees on which Whop statuses grant access.

The status page and credits counted past_due and canceling as subscribed while
every access gate allowed only active/trialing, so a customer who had cancelled
at period end was shown a plan and credits, yet locked out and sent to pick a plan.
"""

import contextlib

import pytest
from fastapi import HTTPException

import billing
import billing_middleware
import credits
from billing_middleware import (ACTIVE_STATUSES, check_client_limit, needs_plan, plan_client_limit,
                                require_active_subscription)

USER = "owner@agency.com"
GRANTS = ["active", "trialing", "past_due", "canceling"]
ENDED = ["canceled", "expired", "completed", "unresolved", "", None]


def sub(status):
    # max_clients as the webhook stores it: the status page reads it, the gates use PLAN_LIMITS.
    return {"status": status, "plan_id": "growth", "max_clients": 10, "whop_membership_id": "mem_1"}


def test_there_is_one_list():
    assert set(ACTIVE_STATUSES) == set(GRANTS)
    assert billing.ACTIVE_STATUSES is ACTIVE_STATUSES
    assert credits.ACTIVE_STATUSES is ACTIVE_STATUSES


@pytest.mark.parametrize("status", GRANTS)
def test_statuses_that_grant_access_pass_every_sync_check(status):
    s = sub(status)
    assert plan_client_limit(s) == 10
    assert not needs_plan({"subscription": s})
    assert credits._allowance_for(s) == 6000


@pytest.mark.parametrize("status", ENDED)
def test_ended_statuses_fail_every_sync_check(status):
    s = sub(status)
    assert plan_client_limit(s) == 0
    assert needs_plan({"subscription": s})
    assert credits._allowance_for(s) == 0


@pytest.fixture
def billing_db(mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def client():
        yield mock_mongo_client

    monkeypatch.setattr(billing, "get_mongo_client", client)
    return mock_mongo_client


async def _with(mc, status):
    db = mc[billing._db(mc).name]
    await db["users"].insert_one({"user_id": USER, "subscription": sub(status)})


@pytest.mark.asyncio
@pytest.mark.parametrize("status", GRANTS)
async def test_shown_as_subscribed_means_let_in(billing_db, status):
    await _with(billing_db, status)
    shown = await billing.billing_status(current_user=USER)
    assert shown["subscribed"] is True and shown["client_limit"] == 10
    assert (await require_active_subscription(USER, billing_db))["status"] == status
    assert await check_client_limit(USER, billing_db) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["canceled", "expired"])
async def test_shown_as_unsubscribed_means_kept_out(billing_db, status):
    await _with(billing_db, status)
    shown = await billing.billing_status(current_user=USER)
    assert shown["subscribed"] is False
    for gate in (require_active_subscription, check_client_limit):
        with pytest.raises(HTTPException) as exc:
            await gate(USER, billing_db)
        assert exc.value.status_code == 402


def test_the_gates_use_the_shared_list(monkeypatch):
    # A status added to the list reaches every gate, with nothing else to update.
    monkeypatch.setattr(billing_middleware, "ACTIVE_STATUSES", frozenset({"active", "paused_for_test"}))
    assert plan_client_limit(sub("paused_for_test")) == 10
    assert not needs_plan({"subscription": sub("paused_for_test")})
