"""
tests/test_affiliates.py
------------------------
The Affiliate Hub's figures, built from the "Affiliate payout" fee on each
Whop payment, and who may see them.
"""

import contextlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routers import affiliates as hub

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)


def sale(pid, buyer, days_ago, commission=29.1, plan="plan_starter", refunded=False, username="jules"):
    return {
        "payment_id": pid, "username": username, "buyer": buyer, "plan_id": plan,
        "commission": commission, "revenue": round(commission / 0.3, 2), "refunded": refunded,
        "paid_at": NOW - timedelta(days=days_ago),
    }


def test_figures_add_up_per_buyer_and_per_plan():
    stats = hub.summarize(
        [sale("p1", "a", 40), sale("p2", "a", 10), sale("p3", "b", 50, 89.1, "plan_growth")], NOW
    )

    assert stats["earned"] == 147.3
    assert stats["referrals"] == 2
    assert stats["still_paying"] == 1          # b last paid 50 days ago
    assert stats["monthly"] == 29.1
    assert stats["last_30_days"] == 29.1
    assert stats["by_plan"]["plan_growth"] == {"referrals": 1, "still_paying": 0, "earned": 89.1}


def test_a_refunded_payment_counts_for_nothing():
    stats = hub.summarize([sale("p1", "a", 3, refunded=True)], NOW)

    assert (stats["earned"], stats["referrals"], stats["still_paying"]) == (0, 0, 0)


def test_history_is_cumulative_and_ends_today():
    days = hub.history([sale("p1", "a", 2), sale("p2", "b", 0)], NOW, days=4)

    assert [d["earned"] for d in days] == [0, 29.1, 29.1, 58.2]
    assert days[-1]["date"] == "2026-12-06"


def payment(pid, hours_ago=2, refunded=False, status="paid"):
    return {
        "id": pid, "status": status, "paid_at": datetime.now(timezone.utc) - timedelta(hours=hours_ago),
        "refunded_at": NOW if refunded else None, "subtotal": 97.0,
        "plan": {"id": "plan_starter"}, "user": {"id": "user_" + pid},
    }


class Item(SimpleNamespace):
    def to_dict(self):
        return dict(self.__dict__)


async def aiter_items(rows):
    for row in rows:
        yield Item(**row)


class FakeWhop:
    def __init__(self):
        self.rows, self.fees, self.fee_calls, self.invited = [], {}, [], []
        self.payments = SimpleNamespace(list=lambda **kw: aiter_items(self.rows), list_fees=self._fees)
        self.affiliates = SimpleNamespace(create=self._create)

    def _fees(self, pid):
        self.fee_calls.append(pid)
        return aiter_items(self.fees.get(pid, []))

    async def _create(self, company_id, user_identifier):
        self.invited.append(user_identifier)
        return SimpleNamespace(id="aff_1", user=SimpleNamespace(username="jules"))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


FEE = {"type": "affiliate_fee", "name": "Affiliate payout (@jules)", "amount": 29.1, "currency": "usd"}


@pytest.fixture
def whop(monkeypatch):
    fake = FakeWhop()
    monkeypatch.setattr(hub.billing, "_whop", lambda: fake)
    monkeypatch.setattr(hub.billing, "_require_company_id", lambda: "biz_1")
    return fake


@pytest.fixture
def db(mock_db, mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client

    monkeypatch.setattr(hub, "get_mongo_client", fake_client)
    monkeypatch.setattr(hub.billing, "_db", lambda client: mock_db)
    return mock_db


@pytest.mark.asyncio
async def test_sync_reads_each_payments_fees_once_and_keeps_refunds_current(whop, db):
    whop.rows = [payment("p1"), payment("p2"), payment("p3", status="open")]
    whop.fees = {"p1": [FEE]}

    await hub.sync_sales(db)
    whop.rows[0] = payment("p1", refunded=True)
    await hub.sync_sales(db)

    assert whop.fee_calls == ["p1", "p2"]
    row = await db["affiliate_sales"].find_one({"payment_id": "p1"})
    assert (row["username"], row["commission"], row["refunded"]) == ("jules", 29.1, True)


@pytest.mark.asyncio
async def test_a_fresh_payment_with_no_fee_yet_is_looked_at_again(whop, db):
    whop.rows = [payment("p1", hours_ago=0)]

    await hub.sync_sales(db)
    whop.fees = {"p1": [FEE]}
    await hub.sync_sales(db)

    assert (await db["affiliate_sales"].find_one({"payment_id": "p1"}))["username"] == "jules"


@pytest.mark.asyncio
async def test_someone_not_invited_sees_no_figures(whop, db):
    assert await hub.my_affiliate("stranger@x.com") == {"affiliate": False}
    assert await hub.my_status("stranger@x.com") == {"affiliate": False}
    assert whop.fee_calls == []


@pytest.mark.asyncio
async def test_inviting_links_the_login_email_to_the_whop_affiliate(whop, db):
    await hub.invite(hub.InviteRequest(email=" Jules@Agency.com "), "admin@birdy.ai")
    whop.rows, whop.fees = [payment("p1")], {"p1": [FEE]}

    mine = await hub.my_affiliate("jules@agency.com")

    assert whop.invited == ["jules@agency.com"]
    assert (mine["affiliate"], mine["username"], mine["earned"]) == (True, "jules", 29.1)
    listed = await hub.list_affiliates("admin@birdy.ai")
    assert listed["rows"][0]["email"] == "jules@agency.com"
    assert listed["totals"]["earned"] == 29.1


@pytest.mark.asyncio
async def test_the_whop_username_is_used_when_given_and_a_second_invite_is_refused(whop, db):
    await hub.invite(hub.InviteRequest(email="j@a.com", whop_username="@jules"), "admin@birdy.ai")

    with pytest.raises(HTTPException) as exc:
        await hub.invite(hub.InviteRequest(email="j@a.com"), "admin@birdy.ai")

    assert whop.invited == ["jules"]
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_removing_someone_closes_their_hub(whop, db):
    await hub.invite(hub.InviteRequest(email="j@a.com"), "admin@birdy.ai")

    await hub.remove("j@a.com", "admin@birdy.ai")

    assert await hub.my_affiliate("j@a.com") == {"affiliate": False}
