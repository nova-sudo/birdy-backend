"""
routers/affiliates.py
---------------------
The Affiliate Hub: who is an affiliate, and what their referrals have earned.

Admins invite people. Figures come from the "Affiliate payout" fee Whop puts on
each payment, kept one row per payment in `affiliate_sales`. Whop's own
affiliate totals stayed at zero in its sandbox after paid sales, so they are
not used.

No commission overrides are ever created here: with a per-plan override on an
affiliate, Whop's sandbox answered 500 when their referral tried to pay.
"""

import os
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import billing
from dependencies import get_current_user, get_mongo_client, require_admin

router = APIRouter()

RATE = int(os.getenv("WHOP_AFFILIATE_RATE", "30"))
STILL_PAYING = timedelta(days=35)       # monthly plans, with a few days' grace
PAYOUT_DELAY = timedelta(days=30)       # Whop pays 30 days after a payment
FEE_SETTLES = timedelta(hours=1)        # until then, "no affiliate fee" isn't final
SYNC_EVERY = timedelta(minutes=2)
_PAYOUT_NAME = re.compile(r"\(@([^)]+)\)")


def _aware(value):
    """Whop sends aware datetimes (or ISO text); Mongo hands them back naive, in UTC."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _money(value) -> float:
    return round(float(value or 0), 2)


# ── figures ──────────────────────────────────────────────────────────────────

def summarize(sales: list, as_of: datetime) -> dict:
    """Every headline figure for one affiliate's sales, as they stood at `as_of`."""
    kept = [s for s in sales if not s["refunded"] and _aware(s["paid_at"]) <= as_of]
    latest = {}
    for s in sorted(kept, key=lambda s: _aware(s["paid_at"])):
        latest[s["buyer"]] = s
    active = {b: s for b, s in latest.items() if as_of - _aware(s["paid_at"]) <= STILL_PAYING}

    by_plan = {}
    for plan_id in {s["plan_id"] for s in kept}:
        rows = [s for s in kept if s["plan_id"] == plan_id]
        by_plan[plan_id] = {
            "referrals": len({s["buyer"] for s in rows}),
            "still_paying": sum(1 for s in active.values() if s["plan_id"] == plan_id),
            "earned": _money(sum(s["commission"] for s in rows)),
        }

    return {
        "earned": _money(sum(s["commission"] for s in kept)),
        "referrals": len(latest),
        "still_paying": len(active),
        "monthly": _money(sum(s["commission"] for s in active.values())),
        "revenue": _money(sum(s["revenue"] for s in kept)),
        "last_30_days": _money(sum(s["commission"] for s in kept if as_of - _aware(s["paid_at"]) <= PAYOUT_DELAY)),
        "by_plan": by_plan,
    }


def history(sales: list, now: datetime, days: int = 90) -> list:
    """One point per day, oldest first, each the running figures at that day's end."""
    out = []
    for back in range(days - 1, -1, -1):
        day = (now - timedelta(days=back)).date()
        end = min(now, datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=timezone.utc))
        stats = summarize(sales, end)
        out.append({"date": day.isoformat(), **{k: stats[k] for k in ("earned", "referrals", "still_paying", "monthly")}})
    return out


# ── sync ─────────────────────────────────────────────────────────────────────

async def sync_sales(db) -> None:
    """Bring `affiliate_sales` up to date. A payment's fees are read once; after
    that only its refund state can change. Rows with no affiliate are kept too,
    so they are never asked about again."""
    now = datetime.now(timezone.utc)
    known = {r["payment_id"]: r async for r in db["affiliate_sales"].find({}, {"payment_id": 1, "refunded": 1})}
    try:
        async with billing._whop() as whop:
            async for item in whop.payments.list(company_id=billing._require_company_id()):
                p = item.to_dict()
                if p.get("status") != "paid" or not p.get("paid_at"):
                    continue
                refunded = bool(p.get("refunded_at"))
                row = known.get(p["id"])
                if row:
                    if row.get("refunded") != refunded:
                        await db["affiliate_sales"].update_one({"payment_id": p["id"]}, {"$set": {"refunded": refunded}})
                    continue

                fees = [f.to_dict() async for f in whop.payments.list_fees(p["id"])]
                fee = next((f for f in fees if f.get("type") == "affiliate_fee"), None)
                paid_at = _aware(p["paid_at"])
                if not fee and now - paid_at < FEE_SETTLES:
                    continue
                name = _PAYOUT_NAME.search(fee.get("name") or "") if fee else None
                await db["affiliate_sales"].insert_one({
                    "payment_id": p["id"],
                    "username": name.group(1) if name else None,
                    "commission": _money(fee["amount"]) if fee else 0,
                    "revenue": _money(p.get("subtotal")),
                    "plan_id": (p.get("plan") or {}).get("id"),
                    "buyer": (p.get("user") or {}).get("id") or p["id"],
                    "paid_at": paid_at,
                    "refunded": refunded,
                })
    except HTTPException:
        raise
    except Exception as e:
        raise billing._whop_http_error(e, "read affiliate sales") from e


async def _sync_if_stale(db) -> None:
    state = await db["affiliate_sync"].find_one({"_id": "sales"})
    now = datetime.now(timezone.utc)
    if state and now - _aware(state["at"]) < SYNC_EVERY:
        return
    await sync_sales(db)
    await db["affiliate_sync"].update_one({"_id": "sales"}, {"$set": {"at": now}}, upsert=True)


def _plans() -> list:
    return [{"plan_id": plan_id, "name": meta["name"]} for plan_id, meta in billing.PLAN_METADATA.items()]


async def _sales_of(db, username: str) -> list:
    return [s async for s in db["affiliate_sales"].find({"username": username}, {"_id": 0})]


# ── the affiliate's own view ─────────────────────────────────────────────────

@router.get("/api/affiliates/status")
async def my_status(current_user: str = Depends(get_current_user)):
    """Whether to offer the hub at all. Cheap: no Whop calls."""
    async with get_mongo_client() as mc:
        me = await billing._db(mc)["affiliates"].find_one({"email": current_user.lower()}, {"_id": 1})
    return {"affiliate": bool(me)}

@router.get("/api/affiliates/me")
async def my_affiliate(current_user: str = Depends(get_current_user)):
    async with get_mongo_client() as mc:
        db = billing._db(mc)
        me = await db["affiliates"].find_one({"email": current_user.lower()})
        if not me:
            return {"affiliate": False}
        await _sync_if_stale(db)
        sales = await _sales_of(db, me["username"])
    now = datetime.now(timezone.utc)
    return {
        "affiliate": True,
        "username": me["username"],
        "rate": RATE,
        "plans": _plans(),
        **summarize(sales, now),
        "history": history(sales, now),
    }


# ── admin ────────────────────────────────────────────────────────────────────

class InviteRequest(BaseModel):
    email: str                      # the person's Birdy login
    whop_username: str | None = None


@router.get("/api/admin/affiliates")
async def list_affiliates(admin: str = Depends(require_admin)):
    async with get_mongo_client() as mc:
        db = billing._db(mc)
        await _sync_if_stale(db)
        people = [a async for a in db["affiliates"].find({}, {"_id": 0})]
        now = datetime.now(timezone.utc)
        rows = []
        for person in people:
            stats = summarize(await _sales_of(db, person["username"]), now)
            stats.pop("by_plan")
            rows.append({"email": person["email"], "username": person["username"], **stats})
    rows.sort(key=lambda r: r["earned"], reverse=True)
    totals = {k: _money(sum(r[k] for r in rows)) for k in ("earned", "last_30_days", "revenue", "referrals")}
    return {"rate": RATE, "rows": rows, "totals": totals}


@router.post("/api/admin/affiliates")
async def invite(body: InviteRequest, admin: str = Depends(require_admin)):
    email = body.email.strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Enter the email they sign in to Birdy with.")
    identifier = (body.whop_username or "").strip().lstrip("@") or email

    async with get_mongo_client() as mc:
        db = billing._db(mc)
        if await db["affiliates"].find_one({"email": email}):
            raise HTTPException(status_code=409, detail="That person is already an affiliate.")
        try:
            async with billing._whop() as whop:
                created = await whop.affiliates.create(
                    company_id=billing._require_company_id(), user_identifier=identifier
                )
        except HTTPException:
            raise
        except Exception as e:
            raise billing._whop_http_error(e, "add the affiliate") from e

        username = created.user.username
        if await db["affiliates"].find_one({"username": username}):
            raise HTTPException(status_code=409, detail=f"@{username} is already linked to another email.")
        await db["affiliates"].insert_one({
            "email": email, "username": username, "whop_affiliate_id": created.id,
            "invited_by": admin, "invited_at": datetime.now(timezone.utc),
        })
    return {"email": email, "username": username}


@router.delete("/api/admin/affiliates/{email}")
async def remove(email: str, admin: str = Depends(require_admin)):
    """Closes their hub. Whop's own affiliate record, and their link, are left alone."""
    async with get_mongo_client() as mc:
        result = await billing._db(mc)["affiliates"].delete_one({"email": email.lower()})
    if not result.deleted_count:
        raise HTTPException(status_code=404, detail="No affiliate with that email.")
    return {"removed": email.lower()}
