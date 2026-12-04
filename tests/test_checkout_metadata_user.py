"""Whop checkout metadata names an account, but the browser writes it.

A buyer must not be able to put another account's email in metadata.user_id and
overwrite that account's paid plan with their own cheap one.
"""

import pytest

import billing

VICTIM, ATTACKER = "victim@agency.com", "attacker@example.com"
SCALE, STARTER = "plan_scale", "plan_starter"


@pytest.fixture(autouse=True)
def plans(monkeypatch):
    monkeypatch.setattr(billing, "PLAN_METADATA", {
        SCALE: {"id": "scale", "name": "Scale", "max_clients": 25, "base_price": 497},
        STARTER: {"id": "starter", "name": "Starter", "max_clients": 3, "base_price": 97},
    })


def event(membership_id, plan, *, buyer, metadata=None, status="active"):
    return {"id": membership_id, "plan": {"id": plan}, "status": status,
            "user": {"email": buyer, "id": f"whop_{buyer}"}, "metadata": metadata or {},
            "renewal_period_end": 1_900_000_000}


async def users(mc, *emails):
    for e in emails:
        await mc[billing._db(mc).name]["users"].insert_one({"user_id": e})


async def plan_of(mc, user):
    sub = await billing._get_sub(user, mc) or {}
    return sub.get("plan_id"), sub.get("whop_membership_id")


@pytest.mark.asyncio
async def test_unsigned_metadata_cannot_overwrite_another_accounts_paid_plan(mock_mongo_client):
    mc = mock_mongo_client
    await users(mc, VICTIM, ATTACKER)
    await billing._handle_membership(event("mem_victim", SCALE, buyer=VICTIM), mc)

    # The attacker buys Starter and writes the victim's email into the checkout metadata.
    await billing._handle_membership(
        event("mem_attacker", STARTER, buyer=ATTACKER, metadata={"user_id": VICTIM}), mc)

    assert await plan_of(mc, VICTIM) == ("scale", "mem_victim")          # untouched
    assert await plan_of(mc, ATTACKER) == ("starter", "mem_attacker")    # matched by their own email

    # So cancelling their cheap plan can't end the victim's either.
    await billing._handle_membership(event("mem_attacker", STARTER, buyer=ATTACKER, status="canceled",
                                           metadata={"user_id": VICTIM}), mc)
    assert (await billing._get_sub(VICTIM, mc))["status"] == "active"


@pytest.mark.asyncio
async def test_signed_metadata_is_trusted_even_with_a_different_whop_email(mock_mongo_client):
    mc = mock_mongo_client
    await users(mc, VICTIM)
    await billing._handle_membership(event("mem_old", STARTER, buyer=VICTIM), mc)

    signed = (await billing.checkout_metadata(current_user=VICTIM))["metadata"]
    await billing._handle_membership(event("mem_new", SCALE, buyer="personal@gmail.com", metadata=signed), mc)

    assert await plan_of(mc, VICTIM) == ("scale", "mem_new")


@pytest.mark.asyncio
@pytest.mark.parametrize("sig", ["0" * 64, "", None, 123])
async def test_a_wrong_signature_counts_as_unsigned(mock_mongo_client, sig):
    mc = mock_mongo_client
    await users(mc, VICTIM, ATTACKER)
    await billing._handle_membership(event("mem_victim", SCALE, buyer=VICTIM), mc)

    await billing._handle_membership(
        event("mem_attacker", STARTER, buyer=ATTACKER, metadata={"user_id": VICTIM, "birdy_sig": sig}), mc)

    assert await plan_of(mc, VICTIM) == ("scale", "mem_victim")


def test_a_signature_for_one_account_does_not_work_for_another():
    mine = billing.checkout_signature(ATTACKER)
    assert billing._signed_metadata_user({"user_id": ATTACKER, "birdy_sig": mine}) == ATTACKER
    assert billing._signed_metadata_user({"user_id": VICTIM, "birdy_sig": mine}) is None


@pytest.mark.asyncio
async def test_unsigned_metadata_still_works_where_it_cannot_hurt(mock_mongo_client):
    """Checkouts opened before the frontend sends birdy_sig keep linking."""
    mc = mock_mongo_client
    await users(mc, VICTIM)

    # No active plan yet: a first subscription, Whop email different from the Birdy one.
    await billing._handle_membership(
        event("mem_1", STARTER, buyer="personal@gmail.com", metadata={"user_id": VICTIM}), mc)
    assert await plan_of(mc, VICTIM) == ("starter", "mem_1")

    # Renewal of the membership already on the account.
    await billing._handle_membership(
        event("mem_1", STARTER, buyer="personal@gmail.com", metadata={"user_id": VICTIM}), mc)
    assert await plan_of(mc, VICTIM) == ("starter", "mem_1")

    # An upgrade bought with the same email as the account.
    await billing._handle_membership(event("mem_2", SCALE, buyer=VICTIM, metadata={"user_id": VICTIM}), mc)
    assert await plan_of(mc, VICTIM) == ("scale", "mem_2")


@pytest.mark.asyncio
async def test_top_ups_follow_the_same_rule(mock_mongo_client, monkeypatch):
    mc = mock_mongo_client
    await users(mc, VICTIM, ATTACKER)
    await billing._handle_membership(event("mem_victim", SCALE, buyer=VICTIM), mc)
    credited = []

    async def add_topup(db, user_id, amount, payment_id):
        credited.append(user_id)

    monkeypatch.setattr("credits.topup_plan_credits", lambda plan: 1000)
    monkeypatch.setattr("credits.add_topup", add_topup)
    await billing._handle_payment(
        {"id": "pay_1", "plan": {"id": "plan_topup"}, "user": {"email": ATTACKER}, "metadata": {"user_id": VICTIM}}, mc)
    assert credited == [ATTACKER]
