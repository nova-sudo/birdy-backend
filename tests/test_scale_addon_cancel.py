"""Finding 19: the extra-slot add-on when the Scale base plan is cancelled or ends.

The add-on is its own Whop membership. Cancelling the base in Whop's portal, or
the base ending some other way, used to leave the add-on billing $10 a slot.
It must end with the base, and come back if a Scale base is running again,
whichever order Whop sends the events in.
"""

import contextlib

import pytest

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
    calls = {"cancel": [], "uncancel": [], "refuse_uncancel": set()}

    async def cancel(membership_id, *, immediate=True):
        calls["cancel"].append((membership_id, immediate))

    async def uncancel(membership_id):
        calls["uncancel"].append(membership_id)
        if membership_id in calls["refuse_uncancel"]:
            raise RuntimeError("membership already ended")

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


async def sub(mc):
    return await billing._get_sub(USER, mc)


def use(monkeypatch, mc):
    @contextlib.asynccontextmanager
    async def client():
        yield mc

    monkeypatch.setattr(billing, "get_mongo_client", client)


# ── Cancelled in Whop's portal ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_portal_cancel_of_the_base_ends_the_add_on(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)

    await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=True), mock_mongo_client)

    assert whop["cancel"] == [("mem_extra", False)]           # at period end, like the base
    assert (await sub(mock_mongo_client))["extra_cancel_requested"] == "mem_extra"


@pytest.mark.asyncio
async def test_redelivered_portal_cancel_does_not_cancel_again(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    for _ in range(3):
        await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=True), mock_mongo_client)
    assert whop["cancel"] == [("mem_extra", False)]


@pytest.mark.asyncio
async def test_undoing_the_portal_cancel_brings_the_add_on_back(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=True), mock_mongo_client)

    await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=False), mock_mongo_client)

    assert whop["uncancel"] == ["mem_extra"]
    assert "extra_cancel_requested" not in await sub(mock_mongo_client)


# ── The base ends ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_base_ending_without_a_prior_cancel_ends_the_add_on(mock_mongo_client, whop):
    # A failed payment, say: no cancel_at_period_end event came first.
    await on_scale_with_slots(mock_mongo_client)

    await billing._handle_membership(event("mem_scale", SCALE, status="expired"), mock_mongo_client)

    assert whop["cancel"] == [("mem_extra", False)]
    s = await sub(mock_mongo_client)
    assert s["status"] == "expired" and s["extra_cancel_requested"] == "mem_extra"


@pytest.mark.asyncio
async def test_base_ending_after_the_portal_cancel_asks_only_once(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=True), mock_mongo_client)
    await billing._handle_membership(event("mem_scale", SCALE, status="canceled"), mock_mongo_client)
    assert whop["cancel"] == [("mem_extra", False)]


@pytest.mark.asyncio
async def test_a_stale_end_for_an_old_membership_leaves_the_add_on_alone(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_old", SCALE, status="canceled"), mock_mongo_client)
    assert whop["cancel"] == []


# ── Resubscribing to Scale, events in either order ────────────────────────────

@pytest.mark.asyncio
async def test_resubscribe_new_scale_first_then_old_ends(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)

    await billing._handle_membership(event("mem_scale_2", SCALE), mock_mongo_client)
    await billing._handle_membership(event("mem_scale", SCALE, status="canceled"), mock_mongo_client)

    assert whop["cancel"] == []                                # the old end is stale: no-op
    s = await sub(mock_mongo_client)
    assert s["whop_membership_id"] == "mem_scale_2" and s["status"] == "active"
    assert s["whop_extra_membership_id"] == "mem_extra" and "extra_cancel_requested" not in s


@pytest.mark.asyncio
async def test_resubscribe_old_ends_first_then_new_scale(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)

    await billing._handle_membership(event("mem_scale", SCALE, status="canceled"), mock_mongo_client)
    await billing._handle_membership(event("mem_scale_2", SCALE), mock_mongo_client)

    assert whop["cancel"] == [("mem_extra", False)]
    assert whop["uncancel"] == ["mem_extra"]                   # undone once Scale is running again
    s = await sub(mock_mongo_client)
    assert s["whop_membership_id"] == "mem_scale_2" and "extra_cancel_requested" not in s


@pytest.mark.asyncio
async def test_resume_refused_keeps_the_flag(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_scale", SCALE, status="canceled"), mock_mongo_client)
    whop["refuse_uncancel"].add("mem_extra")

    await billing._handle_membership(event("mem_scale_2", SCALE), mock_mongo_client)

    assert (await sub(mock_mongo_client))["extra_cancel_requested"] == "mem_extra"


@pytest.mark.asyncio
async def test_a_new_growth_plan_after_the_end_does_not_resume(mock_mongo_client, whop):
    await on_scale_with_slots(mock_mongo_client)
    await billing._handle_membership(event("mem_scale", SCALE, status="canceled"), mock_mongo_client)
    await billing._handle_membership(event("mem_growth", GROWTH), mock_mongo_client)
    assert whop["uncancel"] == []
    assert whop["cancel"] == [("mem_extra", False)]


# ── Birdy's own cancel and reactivate ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_birdy_cancel_then_webhook_does_not_cancel_twice(mock_mongo_client, whop, monkeypatch):
    await on_scale_with_slots(mock_mongo_client)
    use(monkeypatch, mock_mongo_client)

    await billing.cancel_subscription(current_user=USER)
    await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=True), mock_mongo_client)

    assert whop["cancel"] == [("mem_scale", False), ("mem_extra", False)]


@pytest.mark.asyncio
async def test_birdy_reactivate_on_scale_brings_both_back(mock_mongo_client, whop, monkeypatch):
    await on_scale_with_slots(mock_mongo_client)
    use(monkeypatch, mock_mongo_client)
    await billing.cancel_subscription(current_user=USER)

    await billing.reactivate_subscription(current_user=USER)
    await billing._handle_membership(event("mem_scale", SCALE, cancel_at_period_end=False), mock_mongo_client)

    assert whop["uncancel"] == ["mem_scale", "mem_extra"]     # once each, not again from the webhook
    assert "extra_cancel_requested" not in await sub(mock_mongo_client)
