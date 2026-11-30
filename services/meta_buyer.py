"""
services/meta_buyer.py
----------------------
Live Meta Graph reads and the few guarded writes Marketing Guru's tools need: budgets, bid strategy,
ad set copies, account health, breakdowns and ad-level daily series.

Graph version matches the rest of the codebase (v25.0). Money fields Meta returns on campaigns, ad sets
and ad accounts (daily_budget, lifetime_budget, budget_remaining, spend_cap, amount_spent, balance,
bid_amount) are in the account currency's minor unit (cents for GBP/USD/EUR; the base unit for the
zero-decimal currencies below). `to_major` / `to_minor` convert, so a tool never shows the model cents.
Insights `spend` is already in major units.

Writes here are called ONLY from ai/tools/buyer_tools.apply_meta_change, after the owner approved the
proposal card and the guardrails passed (ai/agents/guardrails.check_guardrails). Nothing else writes.

`graph_get` / `graph_post` are the only network calls: tests replace them.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

import httpx

from integrations.facebook_utils.facebook import get_facebook_token

logger = logging.getLogger(__name__)

GRAPH = "https://graph.facebook.com/v25.0"
MAX_PAGES = 5
PAGE_LIMIT = 200

# Meta's currencies with offset 1 (no minor unit in the API).
ZERO_DECIMAL = frozenset({"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"})

ACCOUNT_STATUS = {1: "ACTIVE", 2: "DISABLED", 3: "UNSETTLED", 7: "PENDING_RISK_REVIEW", 8: "PENDING_SETTLEMENT",
                  9: "IN_GRACE_PERIOD", 100: "PENDING_CLOSURE", 101: "CLOSED", 201: "ANY_ACTIVE", 202: "ANY_CLOSED"}
DISABLE_REASON = {0: "NONE", 1: "ADS_INTEGRITY_POLICY", 2: "ADS_IP_REVIEW", 3: "RISK_PAYMENT",
                  4: "GRAY_ACCOUNT_SHUT_DOWN", 5: "ADS_AFC_REVIEW", 6: "BUSINESS_INTEGRITY_RAR", 7: "PERMANENT_CLOSE",
                  8: "UNUSED_RESELLER_ACCOUNT", 9: "UNUSED_ACCOUNT", 10: "UMBRELLA_AD_ACCOUNT",
                  11: "BUSINESS_MANAGER_INTEGRITY_POLICY", 12: "MISREPRESENTED_AD_ACCOUNT",
                  13: "AOAB_DESHARE_LEGAL_ENTITY", 14: "CTX_THREAD_REVIEW", 15: "COMPROMISED_AD_ACCOUNT"}
FUNDING_TYPE = {0: "UNSET", 1: "CREDIT_CARD", 2: "FACEBOOK_WALLET", 3: "FACEBOOK_PAID_CREDIT",
                4: "FACEBOOK_EXTENDED_CREDIT", 5: "ORDER", 6: "INVOICE", 7: "FACEBOOK_TOKEN", 8: "EXTERNAL_FUNDING",
                9: "FEE", 10: "FX", 11: "DISCOUNT", 12: "PAYPAL_TOKEN", 13: "PAYPAL_BILLING_AGREEMENT", 14: "FS_NULL",
                15: "EXTERNAL_DEPOSIT", 16: "TAX", 17: "DIRECT_DEBIT", 18: "DUMMY", 19: "ALTPAY", 20: "STORED_BALANCE"}

BID_STRATEGIES = ("LOWEST_COST_WITHOUT_CAP", "LOWEST_COST_WITH_BID_CAP", "COST_CAP", "LOWEST_COST_WITH_MIN_ROAS")
NEEDS_BID_AMOUNT = ("LOWEST_COST_WITH_BID_CAP", "COST_CAP")


class MetaError(Exception):
    def __init__(self, message: str, code: int | None = None, status: int = 502):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


# ── money ────────────────────────────────────────────────────────────────────

def _offset(currency: str | None) -> int:
    return 1 if (currency or "").upper() in ZERO_DECIMAL else 100


def to_major(value, currency: str | None) -> float | None:
    """A Meta minor-unit money string ("5000") as a number in the account currency (50.0). None when unset."""
    if value in (None, ""):
        return None
    try:
        return round(float(value) / _offset(currency), 2)
    except (TypeError, ValueError):
        return None


def to_minor(value: float, currency: str | None) -> int:
    return int(round(float(value) * _offset(currency)))


def num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


# ── transport ────────────────────────────────────────────────────────────────

def _error_from(resp) -> MetaError:
    try:
        err = resp.json().get("error") or {}
    except Exception:
        err = {}
    code = err.get("code")
    msg = err.get("error_user_msg") or err.get("message") or f"HTTP {resp.status_code}"
    if resp.status_code == 429 or code in (4, 17, 32, 613):
        msg = "Meta API rate limit reached. Try again in a few minutes."
    elif code == 190:
        msg = "The Meta connection has expired or was revoked. Reconnect Meta in Birdy's settings."
    elif code == 200 or (code == 10 and "permission" in msg.lower()):
        # The token lacks ads_management, or the person who connected Meta can't manage this ad account.
        msg = (f"Meta says Birdy's connection isn't allowed to change this ({msg}). Reconnect Meta in Birdy's "
               "settings, allow managing ads (ads_management), and check that the connected Facebook user can "
               "manage this ad account.")
    return MetaError(msg, code=code, status=resp.status_code)


async def graph_get(path: str, params: dict, token: str) -> dict:
    url = path if path.startswith("http") else f"{GRAPH}/{path.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.get(url, params={**params, "access_token": token})
    except httpx.HTTPError as e:
        raise MetaError(f"Could not reach Meta: {e}") from e
    if resp.status_code != 200:
        raise _error_from(resp)
    return resp.json()


async def graph_post(path: str, data: dict, token: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(f"{GRAPH}/{path.lstrip('/')}", data={**data, "access_token": token})
    except httpx.HTTPError as e:
        raise MetaError(f"Could not reach Meta: {e}") from e
    if resp.status_code != 200:
        raise _error_from(resp)
    return resp.json()


async def graph_list(path: str, params: dict, token: str, max_pages: int = MAX_PAGES) -> list[dict]:
    """Every row of a paged edge, up to max_pages pages."""
    rows: list[dict] = []
    data = await graph_get(path, {"limit": PAGE_LIMIT, **params}, token)
    for _ in range(max_pages):
        rows.extend(data.get("data") or [])
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            break
        data = await graph_get(nxt, {}, token)
    return rows


async def token_for(mongo_client, user_id: str) -> str:
    doc = await get_facebook_token(user_id, mongo_client)
    if not doc or not doc.get("access_token"):
        raise MetaError("No Meta connection. Connect Meta in Birdy's settings first.", status=401)
    return doc["access_token"]


async def token_doc(mongo_client, user_id: str) -> dict | None:
    return await get_facebook_token(user_id, mongo_client)


def filtering(*clauses) -> dict:
    """The Graph `filtering` param from (field, operator, value) clauses; {} when there are none."""
    out = [{"field": f, "operator": op, "value": v} for f, op, v in clauses if v is not None]
    return {"filtering": json.dumps(out)} if out else {}


# ── client accounts ──────────────────────────────────────────────────────────

async def client_accounts(db, user_id: str, group_ids: list[str] | None) -> list[dict]:
    """The user's client groups that have a Meta ad account (owner-scoped), in name order."""
    q: dict[str, Any] = {"user_id": user_id, "meta_ad_account_id": {"$nin": [None, ""]}}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    else:
        q["client_status"] = {"$ne": "Inactive"}
    rows = await db["client_groups"].find(
        q, {"_id": 0, "id": 1, "name": 1, "meta_ad_account_id": 1, "meta_campaign_ids": 1,
            "ad_account_currency": 1, "facebook_cache.currency": 1}).to_list(None)
    for r in rows:
        act = str(r["meta_ad_account_id"])
        r["act"] = act if act.startswith("act_") else f"act_{act}"
        r["currency"] = r.get("ad_account_currency") or (r.get("facebook_cache") or {}).get("currency")
        r.pop("facebook_cache", None)
    return sorted(rows, key=lambda r: (r.get("name") or "").lower())


def campaign_scope(group: dict, field: str = "campaign.id"):
    """A filtering clause keeping a group to its own campaigns on a shared account, or None."""
    ids = group.get("meta_campaign_ids")
    return (field, "IN", list(ids)) if ids is not None else (field, "IN", None)


# ── budget objects (read before a write, and the write) ───────────────────────

BUDGET_FIELDS = "id,name,effective_status,daily_budget,lifetime_budget,budget_remaining,bid_strategy"


async def read_object(token: str, object_id: str, level: str) -> dict:
    fields = BUDGET_FIELDS + (",bid_amount,campaign_id,campaign{id,name,daily_budget,lifetime_budget},account_id"
                              if level == "adset" else ",spend_cap,account_id")
    return await graph_get(str(object_id), {"fields": fields}, token)


async def account_currency(token: str, account_id: str) -> str | None:
    act = account_id if str(account_id).startswith("act_") else f"act_{account_id}"
    return (await graph_get(act, {"fields": "currency"}, token)).get("currency")


async def set_budget(token: str, object_id: str, *, daily_minor: int | None = None,
                     lifetime_minor: int | None = None) -> dict:
    data = {}
    if daily_minor is not None:
        data["daily_budget"] = str(int(daily_minor))
    if lifetime_minor is not None:
        data["lifetime_budget"] = str(int(lifetime_minor))
    if not data:
        raise MetaError("No budget to set", status=400)
    return await graph_post(str(object_id), data, token)


async def set_bid(token: str, object_id: str, bid_strategy: str, bid_minor: int | None = None) -> dict:
    data = {"bid_strategy": bid_strategy}
    if bid_minor is not None:
        data["bid_amount"] = str(int(bid_minor))
    return await graph_post(str(object_id), data, token)


async def copy_adset(token: str, adset_id: str, *, deep_copy: bool = True, rename_suffix: str = " - Copy") -> dict:
    """A copy of an ad set (and its ads when deep_copy), always created PAUSED: a copy never spends
    until someone turns it on."""
    data = {"deep_copy": "true" if deep_copy else "false", "status_option": "PAUSED",
            "rename_options": json.dumps({"rename_strategy": "ONLY_TOP_LEVEL_RENAME", "rename_suffix": rename_suffix})}
    return await graph_post(f"{adset_id}/copies", data, token)


def now_iso() -> str:
    return datetime.utcnow().isoformat()
