"""A captured, signed Whop webhook cannot be replayed later.

The signature was checked but its timestamp was not, so an "active" event
recorded once could be sent again days later and revive a cancelled
subscription. Now a delivery signed more than 5 minutes from our clock is
refused, and an event older than the last one applied for its membership is
ignored, whichever signature scheme Whop used.
"""

import base64
import contextlib
import hashlib
import hmac
import json
import time

import httpx
import pytest
from fastapi import FastAPI

import billing

USER = "owner@agency.com"
SECRET = "ws_" + "ab" * 32
PLAN = "plan_growth_test"
EXTRA_PLAN = "plan_extra_test"


@pytest.fixture
def hook(mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def client():
        yield mock_mongo_client

    monkeypatch.setattr(billing, "get_mongo_client", client)
    monkeypatch.setattr(billing, "WHOP_WEBHOOK_SECRET", SECRET)
    monkeypatch.setattr(billing, "WHOP_PLAN_EXTRA_CLIENT", EXTRA_PLAN)
    monkeypatch.setattr(billing, "PLAN_METADATA", {
        PLAN: {"id": "scale", "name": "Scale", "max_clients": 25, "base_price": 497},
    })
    app = FastAPI()
    app.include_router(billing.router)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def users(mc):
    return mc[billing._db(mc).name]["users"]


def event(status, membership="mem_1", plan=PLAN, **extra):
    return json.dumps({
        "type": "membership.updated",
        "data": {"id": membership, "status": status, "plan": {"id": plan},
                 "metadata": {"user_id": USER}, "user": {"id": "user_w1"}, **extra},
    })


def whop_headers(body, ts):
    sig = hmac.new(SECRET.encode(), f"{ts}.{body}".encode(), hashlib.sha256).hexdigest()
    return {"x-whop-signature": f"t={ts},v1={sig}", "content-type": "application/json"}


def standard_headers(body, ts, msg_id="msg_1"):
    key = bytes.fromhex(SECRET[3:])
    sig = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.{body}".encode(), hashlib.sha256).digest()).decode()
    return {"webhook-id": msg_id, "webhook-timestamp": str(ts),
            "webhook-signature": f"v1,{sig}", "content-type": "application/json"}


SCHEMES = [whop_headers, standard_headers]


async def send(api, body, ts, headers=whop_headers):
    return await api.post("/api/billing/webhook", content=body, headers=headers(body, ts))


async def stored(mc):
    row = await users(mc).find_one({"user_id": USER})
    return (row or {}).get("subscription") or {}


# ── The timestamp window ──────────────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("headers", SCHEMES)
async def test_a_fresh_signed_event_is_applied(hook, mock_mongo_client, headers):
    resp = await send(hook, event("active"), int(time.time()), headers)
    assert resp.status_code == 200
    assert (await stored(mock_mongo_client))["status"] == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", SCHEMES)
@pytest.mark.parametrize("age", [301, 3 * 86400, -301])
async def test_an_event_signed_outside_five_minutes_is_refused(hook, mock_mongo_client, headers, age):
    resp = await send(hook, event("active"), int(time.time()) - age, headers)
    assert resp.status_code == 400
    assert await stored(mock_mongo_client) == {}


@pytest.mark.asyncio
async def test_replaying_an_old_active_event_does_not_revive_a_cancelled_plan(hook, mock_mongo_client):
    now = int(time.time())
    captured = event("active")
    await send(hook, captured, now - 200)   # applied when fresh
    await send(hook, event("canceled"), now - 100)
    assert (await stored(mock_mongo_client))["status"] == "canceled"

    # The attacker re-sends the captured request with its original signature.
    replay = await hook.post("/api/billing/webhook", content=captured,
                             headers=whop_headers(captured, now - 200))
    assert (await stored(mock_mongo_client))["status"] == "canceled"
    # Inside the window it is still signed and fresh, but older than the cancel.
    assert replay.status_code == 200


def test_a_bad_signature_is_refused_before_the_clock_is_checked():
    body = event("active")
    headers = whop_headers(body, int(time.time()) - 10_000)
    headers["x-whop-signature"] = headers["x-whop-signature"][:-4] + "0000"
    with pytest.raises(ValueError, match="HMAC mismatch"):
        billing._verify_webhook_signature(headers, body)


@pytest.mark.parametrize("ts,ok", [("1700000000", True), ("1700000000000", True),
                                   ("1700000401", False), ("1699999799", False),
                                   ("soon", False), ("", False)])
def test_timestamp_parsing(ts, ok):
    if ok:
        assert billing._check_webhook_timestamp(ts, now=1700000100) == 1700000000
    else:
        with pytest.raises(ValueError):
            billing._check_webhook_timestamp(ts, now=1700000100)


# ── Event order per membership ────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_older_active_event_arriving_late_does_not_undo_a_cancel(hook, mock_mongo_client):
    now = int(time.time())
    await send(hook, event("active"), now - 120)
    await send(hook, event("canceled"), now - 10)
    await send(hook, event("active", cancel_at_period_end=False), now - 60)
    assert (await stored(mock_mongo_client))["status"] == "canceled"


@pytest.mark.asyncio
async def test_an_older_cancel_arriving_late_does_not_end_a_renewed_plan(hook, mock_mongo_client):
    now = int(time.time())
    await send(hook, event("active"), now - 120)
    await send(hook, event("active", cancel_at_period_end=True), now - 10)
    await send(hook, event("canceled"), now - 60)
    sub = await stored(mock_mongo_client)
    assert sub["status"] == "active" and sub["cancel_at_period_end"] is True


@pytest.mark.asyncio
async def test_events_signed_in_the_same_second_still_apply(hook, mock_mongo_client):
    now = int(time.time())
    await send(hook, event("active"), now)
    await send(hook, event("canceled"), now)
    assert (await stored(mock_mongo_client))["status"] == "canceled"


@pytest.mark.asyncio
async def test_a_new_membership_is_not_held_back_by_the_old_ones_clock(hook, mock_mongo_client):
    # The old plan's cancel is signed after the new plan's purchase, yet the new plan applies.
    now = int(time.time())
    await send(hook, event("active", membership="mem_old"), now - 200)
    await send(hook, event("canceled", membership="mem_old"), now - 50)
    await send(hook, event("active", membership="mem_new"), now - 100)
    sub = await stored(mock_mongo_client)
    assert sub["whop_membership_id"] == "mem_new" and sub["status"] == "active"
    # Only the memberships still linked keep a clock entry.
    assert set(sub["webhook_ts"]) == {"mem_new"}


@pytest.mark.asyncio
async def test_extra_slot_add_on_ignores_an_older_event(hook, mock_mongo_client):
    now = int(time.time())
    await send(hook, event("active"), now - 300 + 5)
    await send(hook, event("active", membership="mem_x", plan=EXTRA_PLAN, quantity=3), now - 200)
    await send(hook, event("canceled", membership="mem_x", plan=EXTRA_PLAN), now - 50)
    # A late, older "active" for the add-on must not bring the slots back.
    await send(hook, event("active", membership="mem_x", plan=EXTRA_PLAN, quantity=3), now - 100)
    sub = await stored(mock_mongo_client)
    assert sub["extra_clients_paid"] == 0
    # The base plan's clock is kept alongside the add-on's.
    assert set(sub["webhook_ts"]) == {"mem_1", "mem_x"}


@pytest.mark.asyncio
async def test_base_plan_rewrite_keeps_the_add_on_clock(hook, mock_mongo_client):
    now = int(time.time())
    await send(hook, event("active"), now - 250)
    await send(hook, event("active", membership="mem_x", plan=EXTRA_PLAN, quantity=2), now - 200)
    await send(hook, event("active", cancel_at_period_end=True), now - 100)
    sub = await stored(mock_mongo_client)
    assert sub["webhook_ts"]["mem_x"] == now - 200
    assert sub["whop_extra_membership_id"] == "mem_x" and sub["extra_clients_paid"] == 2


@pytest.mark.asyncio
async def test_unsigned_mode_still_works_without_ordering(hook, mock_mongo_client, monkeypatch):
    # With no secret configured nothing is signed, so there is no clock to order by.
    monkeypatch.setattr(billing, "WHOP_WEBHOOK_SECRET", "")
    resp = await hook.post("/api/billing/webhook", content=event("active"),
                           headers={"content-type": "application/json"})
    assert resp.status_code == 200
    sub = await stored(mock_mongo_client)
    assert sub["status"] == "active" and "webhook_ts" not in sub
