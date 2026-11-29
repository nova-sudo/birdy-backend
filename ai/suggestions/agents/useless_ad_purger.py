"""
ai/suggestions/agents/useless_ad_purger.py
------------------------------------------
The first analyzer subagent: finds active ads that are wasting spend and proposes
pausing them.

Detection is 100% deterministic (no LLM) — a pause is a real-money action, so it
must never rest on a fabricated number. An ad is "underperforming" when, in the
window:

  * it spent a meaningful amount but produced ZERO leads (clear waste), or
  * its cost-per-lead exceeds the client's TARGET, where the target is:
        1. the value of an existing `cost_per_result`/`cpl` ceiling ALERT the
           agency already set for this client (operator "gt"), else
        2. a relative baseline = the median CPL of the client's other converting
           ads, scaled by the account's strictness profile.

Each offending ad becomes its own single-ad pause suggestion (so the same ad
shared across client-groups dedupes to one). How aggressively ads are flagged is
set by a per-account strictness profile (lenient / balanced / strict), which also
caps how many ads one client can surface per pass. The LLM composer later
rewrites the copy from these exact numbers.
"""

import logging
import statistics

from ai.tools.derived_metrics import enrich
from ai.suggestions.contracts import (
    Action,
    AnalyzerContext,
    Evidence,
    Finding,
    Stat,
    ACTION_PAUSE_ADS,
    SEVERITY_HIGH,
    SEVERITY_MEDIUM,
    WINDOW_MONTHLY,
    WINDOW_WEEKLY,
)

logger = logging.getLogger(__name__)

# window → the facebook_cache preset that holds its numbers.
_WINDOW_PRESET = {
    WINDOW_WEEKLY: "last_7d",
    WINDOW_MONTHLY: "last_30d",
}


# ── Strictness profiles ───────────────────────────────────────────────────────
# The user picks one per account (Settings → Birdy suggestions). "strict" is LESS
# lenient — lower spend bars, tighter CPL tolerance, and more suggestions per
# client; "lenient" only surfaces the most egregious waste; "balanced" is the
# default and matches the original behaviour. Values are account-currency.
# max_per_client caps how many ads one client can surface per pass so a large
# account (hundreds of ads) can't flood the feed — the worst offenders by spend win.
STRICTNESS_PROFILES = {
    "lenient": {
        "min_spend": {WINDOW_WEEKLY: 60.0, WINDOW_MONTHLY: 200.0},
        "zero_lead_floor": {WINDOW_WEEKLY: 100.0, WINDOW_MONTHLY: 300.0},
        "baseline_multiplier": 2.25,
        "high_multiplier": 2.0,
        "max_per_client": 2,
    },
    "balanced": {
        "min_spend": {WINDOW_WEEKLY: 30.0, WINDOW_MONTHLY: 100.0},
        "zero_lead_floor": {WINDOW_WEEKLY: 50.0, WINDOW_MONTHLY: 150.0},
        "baseline_multiplier": 1.75,
        "high_multiplier": 1.5,
        "max_per_client": 3,
    },
    "strict": {
        "min_spend": {WINDOW_WEEKLY: 15.0, WINDOW_MONTHLY: 50.0},
        "zero_lead_floor": {WINDOW_WEEKLY: 25.0, WINDOW_MONTHLY: 75.0},
        "baseline_multiplier": 1.35,
        "high_multiplier": 1.3,
        "max_per_client": 6,
    },
}
DEFAULT_STRICTNESS = "balanced"
STRICTNESS_LEVELS = ("lenient", "balanced", "strict")


def _profile(strictness: str | None) -> dict:
    return STRICTNESS_PROFILES.get(strictness or DEFAULT_STRICTNESS, STRICTNESS_PROFILES[DEFAULT_STRICTNESS])

_CURRENCY_SYMBOLS = {
    "USD": "$", "GBP": "£", "EUR": "€", "AUD": "A$", "CAD": "C$",
    "NZD": "NZ$", "AED": "د.إ", "INR": "₹", "ZAR": "R", "JPY": "¥",
}


def _symbol(currency: str | None) -> str:
    if not currency:
        return "$"
    return _CURRENCY_SYMBOLS.get(currency.upper(), f"{currency.upper()} ")


_INSIGHT_COLLECTIONS = ("facebook_ad_insights", "facebook_adset_insights", "facebook_campaign_insights")


async def resolve_currency(db, user_id: str | None, group: dict) -> str | None:
    """The currency a client's suggestions are written in: the one its money is stored in. The Meta refresh
    converts the cached presets and the per-day insight rows from the ad account's currency into the owner's
    (facebook_cache.currency = users.default_currency), so a USD account in a GBP agency has pound figures.
    Reading the account currency first wrote those pounds with "$" (QA2 D10, Lizzie Jayne's). Order:
    facebook_cache.currency, the owner's default currency, then the account's own currency (ad_account_currency,
    facebook_cache.original_currency, the latest insights row). None when nothing says."""
    fc = group.get("facebook_cache") or {}
    gid = group.get("id")
    try:
        cur = fc.get("currency")
        if not cur and gid is not None and db is not None and "facebook_cache" not in group:
            row = await db["client_groups"].find_one({"id": gid, "user_id": user_id},
                                                     {"facebook_cache.currency": 1, "facebook_cache.original_currency": 1,
                                                      "_id": 0}) or {}
            fc = row.get("facebook_cache") or {}
            cur = fc.get("currency")
        if cur:
            return str(cur).upper()
        if user_id and db is not None:
            u = await db["users"].find_one({"user_id": user_id}, {"default_currency": 1, "_id": 0}) or {}
            if u.get("default_currency"):
                return str(u["default_currency"]).upper()
        cur = group.get("ad_account_currency") or fc.get("original_currency")
        if cur:
            return str(cur).upper()
        if gid is not None and db is not None:
            for coll in _INSIGHT_COLLECTIONS:
                row = await db[coll].find_one({"client_group_id": gid, "insight_data.account_currency": {"$nin": [None, ""]}},
                                              {"insight_data.account_currency": 1, "_id": 0}, sort=[("date_start", -1)])
                if row:
                    return str(row["insight_data"]["account_currency"]).upper()
    except Exception as e:
        logger.warning("currency fallback failed for %s: %s", gid, e)
        cur = group.get("ad_account_currency") or fc.get("original_currency")
        return str(cur).upper() if cur else None
    return None


async def account_currency(db, user_id: str | None, group: dict) -> str | None:
    """The ad account's own currency: what raw Meta rows are in (agent_ad_days keeps spend unconverted, see
    integrations/facebook_utils/meta_ad_daily.py). ad_account_currency, facebook_cache.original_currency, the
    latest insights row, then the owner's currency (an account with nothing stored yet)."""
    cur = group.get("ad_account_currency") or (group.get("facebook_cache") or {}).get("original_currency")
    if cur:
        return str(cur).upper()
    gid = group.get("id")
    try:
        if gid is not None and db is not None:
            row = await db["client_groups"].find_one({"id": gid, "user_id": user_id},
                                                     {"ad_account_currency": 1, "facebook_cache.original_currency": 1,
                                                      "_id": 0}) or {}
            cur = row.get("ad_account_currency") or (row.get("facebook_cache") or {}).get("original_currency")
            if cur:
                return str(cur).upper()
            for coll in _INSIGHT_COLLECTIONS:
                row = await db[coll].find_one({"client_group_id": gid, "insight_data.account_currency": {"$nin": [None, ""]}},
                                              {"insight_data.account_currency": 1, "_id": 0}, sort=[("date_start", -1)])
                if row:
                    return str(row["insight_data"]["account_currency"]).upper()
    except Exception as e:
        logger.warning("account currency lookup failed for %s: %s", gid, e)
    return await resolve_currency(db, user_id, {"id": None, "facebook_cache": {}}) if user_id else None


async def currency_symbol(db, user_id: str | None, group: dict, *, raw_meta: bool = False) -> str:
    """The symbol for a client's money: the cached (converted) money by default; raw_meta for figures read
    straight from Meta in the account's own currency."""
    return _symbol(await (account_currency if raw_meta else resolve_currency)(db, user_id, group))


def _is_active(status) -> bool:
    return str(status or "").strip().upper() == "ACTIVE"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


async def _resolve_target_cpl(ctx: AnalyzerContext, client_group_id: str) -> tuple[float | None, str]:
    """
    Return (target_cpl, source). source ∈ {"alert","baseline","none"}.

    Prefers an existing agency-defined ceiling alert for this client; the caller
    falls back to a relative baseline when this returns None.
    """
    try:
        cursor = ctx.db["alerts"].find({
            "user_id": ctx.user_id,
            "condition.metric": {"$in": ["cost_per_result", "cpl"]},
            "condition.operator": "gt",
            "status": {"$in": ["active", "triggered"]},
        })
        alerts = await cursor.to_list(length=100)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("purger: alert lookup failed for %s: %s", ctx.user_id, e)
        alerts = []

    # Prefer an alert explicitly targeting this client; else any account-wide one.
    scoped = [a for a in alerts if client_group_id in (a.get("target_group_ids") or [])]
    account_wide = [a for a in alerts if not (a.get("target_group_ids") or [])]
    pool = scoped or account_wide
    values = [
        _num((a.get("condition") or {}).get("value"))
        for a in pool
    ]
    values = [v for v in values if v is not None and v > 0]
    if values:
        # Most conservative (lowest ceiling) wins.
        return min(values), "alert"
    return None, "none"


class UselessAdPurger:
    """Subagent implementing the CPA-based ad-purge heuristic."""

    name = "useless_ad_purger"

    async def analyze(self, ctx: AnalyzerContext, client_group: dict, window: str) -> list[Finding]:
        preset = _WINDOW_PRESET.get(window)
        if not preset:
            return []

        cache = (client_group.get("facebook_cache") or {}).get(preset) or {}
        ads = cache.get("ads") or []
        if not ads:
            return []

        client_group_id = client_group.get("id")
        client_name = client_group.get("name") or "Client"
        symbol = await currency_symbol(getattr(ctx, "db", None), getattr(ctx, "user_id", None) or client_group.get("user_id"),
                                       client_group)
        profile = _profile((ctx.config or {}).get("strictness") if ctx else None)
        min_spend = profile["min_spend"].get(window, 30.0)
        zero_floor = profile["zero_lead_floor"].get(window, 50.0)

        # Enrich a copy of each ad so we don't mutate the cached doc.
        rows = []
        for ad in ads:
            row = enrich(dict(ad))
            row["_spend"] = _num(row.get("spend")) or 0.0
            row["_leads"] = _num(row.get("results")) or 0.0
            row["_cpl"] = _num(row.get("cost_per_result"))
            rows.append(row)

        # Baseline from ACTIVE + converting ads with real spend (fallback target).
        converting_cpls = [
            r["_cpl"] for r in rows
            if _is_active(r.get("status")) and r["_leads"] > 0 and r["_cpl"] and r["_spend"] >= min_spend
        ]
        baseline = None
        account_median = None
        if len(converting_cpls) >= 2:
            account_median = round(statistics.median(converting_cpls), 2)
            baseline = round(account_median * profile["baseline_multiplier"], 2)

        # Target: alert ceiling first, else baseline.
        target, target_source = await _resolve_target_cpl(ctx, client_group_id)
        if target is None and baseline is not None:
            target, target_source = baseline, "baseline"

        # Evaluate each active ad → ONE finding per offending ad (so a shared ad
        # across client-groups dedupes to a single suggestion downstream).
        offenders = []
        for r in rows:
            if not _is_active(r.get("status")):
                continue
            spend = r["_spend"]
            leads = r["_leads"]
            cpl = r["_cpl"]
            if spend < min_spend:
                continue

            reason = None
            if leads == 0 and spend >= zero_floor:
                reason = "zero_leads"
            elif target is not None and cpl is not None and cpl > target:
                reason = "over_target"

            if reason:
                offenders.append({
                    "object_id": str(r.get("id")),
                    "name": r.get("name") or "Ad",
                    "spend": round(spend, 2),
                    "leads": int(leads),
                    "cpl": round(cpl, 2) if cpl is not None else None,
                    "reason": reason,
                })

        # Cap to the worst offenders by spend so a large account can't flood the feed.
        offenders.sort(key=lambda o: o["spend"], reverse=True)
        offenders = offenders[: profile["max_per_client"]]

        return [
            self._build_ad_finding(
                client_group_id=client_group_id,
                client_name=client_name,
                window=window,
                preset=preset,
                symbol=symbol,
                target=target,
                target_source=target_source,
                account_median=account_median,
                high_multiplier=profile["high_multiplier"],
                offender=off,
            )
            for off in offenders
        ]

    def _build_ad_finding(self, *, client_group_id, client_name, window, preset, symbol,
                          target, target_source, high_multiplier, offender,
                          account_median=None) -> Finding:
        """Build one suggestion for a single underperforming ad."""
        cpl = offender["cpl"]
        spend = offender["spend"]
        leads = offender["leads"]
        name = offender["name"]
        window_label = "7d" if window == WINDOW_WEEKLY else "30d"

        high = offender["reason"] == "zero_leads" or (
            cpl is not None and target is not None and cpl > target * high_multiplier
        )
        severity = SEVERITY_HIGH if high else SEVERITY_MEDIUM

        stats = []
        if cpl is not None:
            stats.append(Stat("CPL", f"{symbol}{cpl:.2f}", bad=True))
        # The baseline target is the account median SCALED by the strictness
        # multiplier — a flagging threshold, not the median itself. Label them
        # separately; the composer rewrites copy from these labels, and calling
        # the threshold "Acct median" made it tell users the median was higher
        # than it is.
        if target is not None and target_source == "alert":
            stats.append(Stat("Target", f"{symbol}{target:.2f}"))
        elif target is not None and account_median is not None:
            stats.append(Stat("Acct median", f"{symbol}{account_median:.2f}"))
        stats.append(Stat(f"Spent ({window_label})", f"{symbol}{spend:.0f}"))
        stats.append(Stat("Leads", str(leads), bad=(leads == 0)))

        # Deterministic template copy — always safe to show even with no LLM.
        if offender["reason"] == "zero_leads":
            basis = f"spent {symbol}{spend:.0f} over the last {window_label} with 0 leads"
        elif target_source == "alert" and target is not None:
            basis = f"is at {symbol}{cpl:.2f} cost-per-lead over the last {window_label}, above your {symbol}{target:.0f} target"
        elif target_source == "baseline" and target is not None and account_median is not None:
            basis = f"is at {symbol}{cpl:.2f} cost-per-lead over the last {window_label}, well above this account's {symbol}{account_median:.2f} median"
        else:
            basis = f"spent {symbol}{spend:.0f} over the last {window_label} with poor return"
        title = f"Pause underperforming ad — {name}"
        description = f"'{name}' {basis}. Pausing it frees that budget for your top performers."

        action = Action(
            type=ACTION_PAUSE_ADS,
            targets=[{"object_id": offender["object_id"], "object_type": "ad", "name": name}],
            params={},
        )
        evidence = Evidence(
            window=window,
            stats=stats,
            raw={
                "preset": preset,
                "target": target,
                "target_source": target_source,
                "account_median": account_median,
                "ad": name,
                "ad_id": offender["object_id"],
                "spend": spend,
                "leads": leads,
                "cpl": cpl,
                "reason": offender["reason"],
            },
        )
        return Finding(
            agent=self.name,
            client_group_id=client_group_id,
            client_name=client_name,
            severity=severity,
            title=title,
            description=description,
            evidence=evidence,
            action=action,
            platform="Meta Ads",
            confidence=0.9 if offender["reason"] == "zero_leads" else 0.75,
            icon="pause",
        )
