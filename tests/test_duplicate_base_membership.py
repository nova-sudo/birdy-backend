"""
tests/test_duplicate_base_membership.py
---------------------------------------
Two live base memberships for one Birdy account (finding 22).

Pressing Pay twice, or buying a new plan while the old one still runs, leaves
Whop billing two base memberships. Birdy stores one membership id, so the other
used to fall off the account: it kept billing, and neither the Settings cancel
button nor account deletion could reach it. The webhook now keeps the newer
membership and cancels the other; if Whop refuses, the id stays on the account
so cancel and deletion still end it.
"""

import pytest
from fastapi import HTTPException

import billing

USER = "owner@agency.com"
PLANS = {
    "plan_growth": {"id": "growth", "name": "Growth", "max_clients": 10, "base_price": 297},
    "plan_scale": {"id": "scale", "name": "Scale", "max_clients": 25, "base_price": 497},
}


@pytest.fixture
def mc(mock_mongo_client, monkeypatch):
    monkeypatch.setattr(billing, "PLAN_METADATA", PLANS)
    monkeypatch.setattr(billing, "WHOP_PLAN_EXTRA_CLIENT", "plan_extra")
    monkeypatch.setenv("MONGODB_DB", "billing_test")
    return mock_mongo_client


@pytest.fixture
def whop(monkeypatch):
    cancels, uncancels = [], []
    cancels_refused: set[str] = set()

    async def fake_cancel(membership_id, *, immediate=True):
        cancels.append((membership_id, immediate))
        if membership_id in cancels_refused:
            raise HTTPException(status_code=502, detail="Actor is missing all required permissions")
        return {"id": membership_id}

    async def fake_uncancel(membership_id):
        uncancels.append(membership_id)
        return {"id": membership_id}

    monkeypatch.setattr(billing, "cancel_membership", fake_cancel)
    monkeypatch.setattr(billing, "uncancel_membership", fake_uncancel)
    return {"cancels": cancels, "uncancels": uncancels, "refuse": cancels_refused}


def membership(mid, *, plan="plan_growth", status="active", created_at=None, **extra):
    data = {
        "id": mid,
        "plan": {"id": plan},
        "status": status,
        "user": {"id": "user_whop", "email": USER},
        "metadata": {"user_id": USER},
        **extra,
    }
    if created_at is not None:
        data["created_at"] = created_at
    return data


async def stored(mc) -> dict:
    row = await billing._db(mc)["users"].find_one({"user_id": USER})
    return (row or {}).get("subscription") or {}


# ── paying twice ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_paying_twice_cancels_the_first_membership(mc, whop):
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_2", created_at=1_005), mc)

    assert whop["cancels"] == [("mem_1", True)]
    sub = await stored(mc)
    assert sub["whop_membership_id"] == "mem_2"
    assert sub["whop_replaced_membership_ids"] == ["mem_1"]
    assert "whop_stray_membership_ids" not in sub


@pytest.mark.asyncio
async def test_events_out_of_order_keep_the_newer_membership(mc, whop):
    """A new plan bought while the old runs: if the old one's event lands last,
    it must not take over the account or cancel the new plan."""
    await billing._handle_membership(membership("mem_new", plan="plan_scale", created_at=2_000), mc)
    await billing._handle_membership(membership("mem_old", created_at=1_000), mc)

    assert whop["cancels"] == [("mem_old", True)]
    sub = await stored(mc)
    assert sub["whop_membership_id"] == "mem_new"
    assert sub["plan_id"] == "scale"


@pytest.mark.asyncio
async def test_iso_created_at_is_compared_too(mc, whop):
    await billing._handle_membership(membership("mem_new", created_at="2026-12-01T10:00:05Z"), mc)
    await billing._handle_membership(membership("mem_old", created_at="2026-12-01T10:00:00Z"), mc)

    assert whop["cancels"] == [("mem_old", True)]
    assert (await stored(mc))["whop_membership_id"] == "mem_new"


@pytest.mark.asyncio
async def test_late_events_for_a_cancelled_duplicate_are_ignored(mc, whop):
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_2", created_at=1_005), mc)

    # Whop redelivers mem_1's "active" event after Birdy cancelled it.
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    # And its cancellation event arrives.
    await billing._handle_membership(membership("mem_1", status="canceled", created_at=1_000), mc)

    assert whop["cancels"] == [("mem_1", True)]
    sub = await stored(mc)
    assert sub["whop_membership_id"] == "mem_2"
    assert sub["status"] == "active"


# ── what is not a duplicate ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_same_membership_again_cancels_nothing(mc, whop):
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_1", created_at=1_000, cancel_at_period_end=True), mc)

    assert whop["cancels"] == []


@pytest.mark.asyncio
async def test_resubscribing_after_the_old_plan_ended_cancels_nothing(mc, whop):
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_1", status="expired", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_2", created_at=5_000), mc)

    assert whop["cancels"] == []
    assert (await stored(mc))["whop_membership_id"] == "mem_2"


@pytest.mark.asyncio
async def test_an_old_plan_already_set_to_end_is_left_to_end(mc, whop):
    """The customer cancelled and then bought again: the old one bills no more,
    so cutting the rest of its period short gains nothing."""
    await billing._handle_membership(membership("mem_1", created_at=1_000, cancel_at_period_end=True), mc)
    await billing._handle_membership(membership("mem_2", created_at=5_000), mc)
    # The old one's own events keep arriving until it ends.
    await billing._handle_membership(membership("mem_1", status="canceling", created_at=1_000), mc)

    assert whop["cancels"] == []
    assert (await stored(mc))["whop_membership_id"] == "mem_2"


@pytest.mark.asyncio
async def test_the_extra_slot_add_on_is_not_a_duplicate(mc, whop):
    await billing._handle_membership(membership("mem_base", plan="plan_scale", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_extra", plan="plan_extra", quantity=2), mc)

    assert whop["cancels"] == []
    sub = await stored(mc)
    assert sub["whop_membership_id"] == "mem_base"
    assert sub["whop_extra_membership_id"] == "mem_extra"


# ── when Whop refuses the cancel ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_refused_cancel_keeps_the_duplicate_reachable(mc, whop):
    whop["refuse"].add("mem_1")
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_2", created_at=1_005), mc)

    sub = await stored(mc)
    assert sub["whop_membership_id"] == "mem_2"
    assert sub["whop_stray_membership_ids"] == ["mem_1"]
    # Settings cancel and account deletion both read this list.
    assert billing._membership_ids(sub) == ["mem_2", "mem_1"]
    # Undoing a cancellation must not revive the duplicate.
    assert billing._membership_ids(sub, include_strays=False) == ["mem_2"]


@pytest.mark.asyncio
async def test_a_stray_is_retried_and_never_takes_over(mc, whop):
    whop["refuse"].add("mem_1")
    await billing._handle_membership(membership("mem_1"), mc)  # no created_at to order by
    await billing._handle_membership(membership("mem_2"), mc)

    whop["refuse"].clear()
    await billing._handle_membership(membership("mem_1"), mc)

    assert whop["cancels"] == [("mem_1", True), ("mem_1", True)]
    sub = await stored(mc)
    assert sub["whop_membership_id"] == "mem_2"
    assert sub.get("whop_stray_membership_ids", []) == []
    assert sub["whop_replaced_membership_ids"] == ["mem_1"]


@pytest.mark.asyncio
async def test_a_stray_that_ends_on_its_own_leaves_the_list(mc, whop):
    whop["refuse"].add("mem_1")
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_2", created_at=1_005), mc)

    await billing._handle_membership(membership("mem_1", status="canceled", created_at=1_000), mc)

    sub = await stored(mc)
    assert sub.get("whop_stray_membership_ids", []) == []
    assert sub["status"] == "active" and sub["whop_membership_id"] == "mem_2"


@pytest.mark.asyncio
async def test_settings_cancel_reaches_a_stray(mc, whop, monkeypatch):
    import contextlib

    @contextlib.asynccontextmanager
    async def fake_client():
        yield mc

    monkeypatch.setattr(billing, "get_mongo_client", fake_client)
    whop["refuse"].add("mem_1")
    await billing._handle_membership(membership("mem_1", created_at=1_000), mc)
    await billing._handle_membership(membership("mem_2", created_at=1_005), mc)
    whop["refuse"].clear()
    whop["cancels"].clear()

    await billing.cancel_subscription(current_user=USER)
    assert whop["cancels"] == [("mem_2", False), ("mem_1", False)]

    await billing.reactivate_subscription(current_user=USER)
    assert whop["uncancels"] == ["mem_2"]
