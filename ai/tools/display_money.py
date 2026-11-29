"""
ai/tools/display_money.py
-------------------------
One currency for every Meta figure a tool returns (QA round 2, D1 / D10).

The Meta refresh stores the cached presets (facebook_cache) converted from the ad account's currency into
the owner's currency (users.default_currency): an agency in GBP sees a USD ad account in pounds. The live
reads (get_meta_insights_live, get_meta_insights_monthly, get_daily_metrics, any window no preset covers)
returned Meta's raw figures in the account's own currency, with no currency on them. Lizzie Jayne's is a USD
account shown in GBP: this_month came out at £633 from the cache and "£864" from Meta live, which was $864.
The two looked like a 27% undercount, and a change computed across a cached and a live window was off by
the exchange rate.

annotate_groups() gives each client group its display currency and the rate from its account currency;
convert() / convert_live() apply it to a row or to a whole live fetch, the same fields the refresh converts.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

# Money fields, as the Meta refresh converts them (services/meta_service.py), plus the derived cpl.
MONEY_KEYS = ("spend", "cpm", "cpc", "cpp", "cost_per_result", "cpl", "daily_budget", "lifetime_budget",
              "budget_remaining")
CURRENCY_KEY, ACCOUNT_CURRENCY_KEY, RATE_KEY = "_display_currency", "_account_currency", "_fx_rate"


async def owner_currency(db, user_id) -> str | None:
    """users.default_currency, upper case, or None when it can't be read."""
    try:
        u = await db["users"].find_one({"user_id": user_id}, {"default_currency": 1, "_id": 0})
    except Exception as e:  # a test double without a users collection, a network blip
        logger.debug("display currency lookup failed for %s: %s", user_id, e)
        return None
    cur = (u or {}).get("default_currency") if isinstance(u, dict) else None
    return str(cur).upper() if cur else None


def rate(account_currency: str | None, display_currency: str | None) -> float:
    """account -> display rate; 1.0 when either is unknown, they match, or no rate exists (left unconverted)."""
    if not account_currency or not display_currency or account_currency == display_currency:
        return 1.0
    from services.creatives.verdict import fx_rate
    r = fx_rate(account_currency, display_currency)
    return float(r) if r else 1.0


async def annotate_groups(db, user_id, groups: list[dict]) -> list[dict]:
    """Set each group's display currency, account currency and rate (in place). The display currency is the
    owner's currency when the refresh could convert into it, else the account's own."""
    owner = await owner_currency(db, user_id)
    for g in groups:
        acct = (g.get("ad_account_currency") or ((g.get("facebook_cache") or {}).get("original_currency"))
                or None)
        acct = str(acct).upper() if acct else None
        r = rate(acct, owner)
        display = owner if (owner and (r != 1.0 or acct in (None, owner))) else acct
        g[CURRENCY_KEY], g[ACCOUNT_CURRENCY_KEY], g[RATE_KEY] = display, acct, r
    return groups


def currency_of(g: dict) -> str | None:
    return g.get(CURRENCY_KEY) or g.get("ad_account_currency")


def convert(row: dict | None, r: float) -> dict | None:
    """Money fields of one row times `r`, in place."""
    if not row or r == 1.0:
        return row
    for k in MONEY_KEYS:
        v = row.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            row[k] = round(v * r, 4 if k == "cpl" else 2)
    return row


def convert_live(data: dict, g: dict) -> dict:
    """A live fetch (campaigns / adsets / ads / metrics.insights / months / days) into g's display currency."""
    r = g.get(RATE_KEY) or 1.0
    if r == 1.0 or not isinstance(data, dict) or data.get("error"):
        return data
    for key in ("campaigns", "adsets", "ads", "months", "days"):
        for row in data.get(key) or []:
            convert(row, r)
    convert((data.get("metrics") or {}).get("insights"), r)
    return data


def money_note(g: dict) -> dict:
    """{currency, account_currency?, fx_rate?} for a group's result: what the money is in."""
    out = {"currency": currency_of(g)}
    if g.get(RATE_KEY, 1.0) != 1.0:
        out["account_currency"] = g.get(ACCOUNT_CURRENCY_KEY)
        out["fx_rate"] = round(g[RATE_KEY], 6)
    return out
