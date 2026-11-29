"""The extra-client-slot add-on when the base plan leaves Scale.

The add-on is its own Whop membership. Only Scale can use the slots, so leaving
Scale must end the add-on, and Birdy must never lose the link to it, or it keeps
billing with nothing in Birdy able to cancel it.
"""

import pytest
from fastapi import HTTPException

import billing

USER = "owner@agency.com"
SCALE, GROWTH, EXTRA = "plan_scale", "plan_growth", "plan_extra"


@pytest.fixture(autouse=True)
def plans(monkeypatch):
    monkeypatch.setattr(billing, "PLAN_METADATA", {
        SCALE: {"id": "scale", "name": "Scale", "max_clients": 25, "base_price": 497},
        GROWTH: {"id": "growth", "name": "Growth", "max_clients": 10, "base_price": 297},
    })
    monkeypatch.setattr(billing, "WHOP_PLAN_EXTRA_CLIENT", EXTRA)


@pytest.fixture
def whop(monkeypatch):
    calls = {"cancel": [], "uncancel": [], "refuse": set()}

    async def cancel(membership_id, *, immediate=True):
        calls["cancel"].append((membership_id, immediate))
        if membership_id in calls["refuse"]:
            raise HTTPException(status_code=502, detail="Whop rejected the request: missing membership:cancel")

    async def uncancel(membership_id):
        calls["uncancel"].append(membership_id)

    monkeypatch.setattr(billing, "cancel_membership", cancel)
    monkeypatch.setattr(billing, "uncancel_membership", uncancel)
    return calls


def event(membership_id, plan, status="active", **extra):
    return {"id": membership_id, "plan": {"id": plan}, "status": status, "user": {"email": USER},
            "renewal_period_end": 1_900_000_000, **extra}


async def on_scale_with_slots(mc, qty=3):
    await mc[billing._db(mc).name]["users"].insert_one({"user_id": USER})
    await billing._handle_membership(event("mem_scale", SCALE), mc)
    await billing._handle_membership(event("mem_extra", EXTRA, quantity=qty), mc)


async def subscription(mc):
    return await billing._get_sub(USER, mc)


@pytest.mark.asyncio
async def test_leaving_scale_ends_the_add_on_and_keeps_the_link(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)

    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)

    sub = await subscription(mock_mongo_client)
    assert whop["cancel"] == [("mem_extra", False)]          # at period end: this period is paid
    assert sub["plan_id"] == "growth"
    assert sub["whop_extra_membership_id"] == "mem_extra"    # used to be dropped here
    assert sub["extra_cancel_requested"] == "mem_extra"


@pytest.mark.asyncio
async def test_growth_does_not_count_the_kept_slots(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client, qty=3)
    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)

    status = await _status(mock_mongo_client)
    assert status["client_limit"] == 10 and status["extra_clients_paid"] == 0


@pytest.mark.asyncio
async def test_redelivered_events_do_not_cancel_again(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    for _ in range(3):
        await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)
    assert whop["cancel"] == [("mem_extra", False)]


@pytest.mark.asyncio
async def test_a_refused_cancel_keeps_the_link_and_is_retried(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    whop["refuse"].add("mem_extra")

    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)
    sub = await subscription(mock_mongo_client)
    assert sub["whop_extra_membership_id"] == "mem_extra" and "extra_cancel_requested" not in sub

    whop["refuse"].clear()
    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)   # next event retries
    assert whop["cancel"] == [("mem_extra", False), ("mem_extra", False)]
    assert (await subscription(mock_mongo_client))["extra_cancel_requested"] == "mem_extra"


@pytest.mark.asyncio
async def test_staying_on_scale_keeps_the_add_on(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client, qty=2)
    await billing._handle_membership(event("mem_scale", SCALE, renewal_period_end=1_903_000_000), mock_mongo_client)

    assert whop["cancel"] == []
    status = await _status(mock_mongo_client)
    assert status["client_limit"] == 27 and status["extra_clients_paid"] == 2


@pytest.mark.asyncio
async def test_after_leaving_scale_the_customers_cancel_still_works(mock_mongo_client, whop, monkeypatch):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)
    whop["cancel"].clear()
    _use(monkeypatch, mock_mongo_client)

    await billing.cancel_subscription(current_user=USER)
    assert whop["cancel"] == [("mem_growth", False)]          # the add-on is already ending: not asked twice

    await billing.reactivate_subscription(current_user=USER)
    assert whop["uncancel"] == ["mem_growth"]                  # slots Growth can't use are not revived


@pytest.mark.asyncio
async def test_account_deletion_still_reaches_the_add_on(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)
    assert billing._membership_ids(await subscription(mock_mongo_client)) == ["mem_growth", "mem_extra"]


def _use(monkeypatch, mc):
    import contextlib

    @contextlib.asynccontextmanager
    async def client():
        yield mc

    monkeypatch.setattr(billing, "get_mongo_client", client)


async def _status(mc):
    import contextlib

    @contextlib.asynccontextmanager
    async def client():
        yield mc

    real = billing.get_mongo_client
    billing.get_mongo_client = client
    try:
        return await billing.billing_status(current_user=USER)
    finally:
        billing.get_mongo_client = real
