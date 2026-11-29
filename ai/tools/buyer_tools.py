"""
ai/tools/buyer_tools.py
-----------------------
Marketing Guru's media-buying reads (QA brief 2026-11-29, M3 M4 M11 M12 M13 M15) and the one write that
applies an owner-approved Meta change (M14).

Reads (every one takes group_ids, pinned server-side in a one-client run):
  get_budget_pacing       month-to-date spend against each client's monthly budget (cached, no Meta call)
  get_budgets             live: campaign or ad set budgets, CBO/ABO, daily/lifetime, remaining, spend cap,
                          bid strategy; ad sets also learning phase and delivery issues
  get_ad_daily_series     live: per-ad daily spend/leads/CPL/CTR, lifetime frequency, creative age and a
                          fatigue score
  get_ad_changes          per ad, this window vs the same-length window before, with % changes, the client's
                          target CPL and a kill / scale / too-early signal (last 7 days from the cache, else live)
  get_breakdowns          live: insights split by age, gender, placement, region, device or hour
  get_account_health      live: account status/disable reason, spend cap used, funding source, token expiry,
                          rejected or limited ads, ad set delivery issues
  get_lead_quality_by_ad  cached: form/CRM leads per ad joined to the GHL pipeline and Hot Prospector calls
                          (contacted, booked, showed, won), with live spend for cost per booked call
  get_cpl_targets         each client's CPL target: own, agency default or none, with the derived band

Write:
  apply_meta_change       applies ONE approved proposal from propose_budget_change / propose_bid_strategy /
                          propose_duplicate_adset / propose_shift_budget (ai/team/buyer_proposals.py). It reads
                          the change from the stored proposal (never from the model's arguments), refuses
                          unless the owner approved it and it has not run yet, re-reads the object live,
                          runs the agent guardrails (ai/agents/guardrails.check_guardrails), then writes.

Every live result says which window it covers (`window`), so an answer can state it.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import date, datetime, timedelta, timezone

from ai.tools.registry import registry
from core.utils import get_result_value
from services import meta_buyer as mb

logger = logging.getLogger(__name__)

MAX_LIVE_CLIENTS = 8
MAX_ROWS = 25
DEFAULT_DAYS = 14
MAX_DAYS = 92

GROUP_IDS = {"type": "array", "items": {"type": "string"},
             "description": "Client group ids from get_client_groups. Omit for every active client."}
DATES = {
    "start_date": {"type": "string", "description": "YYYY-MM-DD, first day (inclusive)."},
    "end_date": {"type": "string", "description": "YYYY-MM-DD, last day (inclusive). Default yesterday."},
}


def _fail(error: str, **kw) -> dict:
    return {"ok": False, "error": error, **kw}


def window(start_date, end_date, default_days: int = DEFAULT_DAYS, max_days: int = MAX_DAYS):
    """(start, end) ISO strings or an error string. End defaults to yesterday (today is partial)."""
    today = date.today()
    try:
        end = date.fromisoformat(end_date) if end_date else today - timedelta(days=1)
        start = date.fromisoformat(start_date) if start_date else end - timedelta(days=default_days - 1)
    except ValueError:
        return None, None, "Dates must be YYYY-MM-DD."
    if start > end:
        return None, None, "start_date is after end_date."
    if end > today:
        end = today
    if (end - start).days + 1 > max_days:
        return None, None, f"At most {max_days} days per call."
    return start.isoformat(), end.isoformat(), None


def _time_range(start: str, end: str) -> dict:
    return {"time_range": f'{{"since":"{start}","until":"{end}"}}'}


async def _accounts(db, user_id, group_ids):
    groups = await mb.client_accounts(db, user_id, group_ids)
    note = None
    if len(groups) > MAX_LIVE_CLIENTS:
        note = (f"{len(groups)} clients have ad accounts; this live read covers the first {MAX_LIVE_CLIENTS} by "
                "name. Pass group_ids for the others.")
        groups = groups[:MAX_LIVE_CLIENTS]
    return groups, note


async def _token(db, user_id, mongo_client):
    return await mb.token_for(mongo_client or db.client, user_id)


def _leads(row: dict) -> int:
    return int(get_result_value([row], "lead") or 0)


def _client(g: dict) -> dict:
    return {"id": g.get("id"), "name": g.get("name")}


# ── M3: pacing ───────────────────────────────────────────────────────────────

async def get_budget_pacing(db, user_id, mongo_client=None, group_ids=None, **_):
    from ai.mcp.pacing_mcp import PRESET, pace_row
    from ai.tools.derived_metrics import _safe_float
    today = datetime.now(timezone.utc).date()
    q = {"user_id": user_id}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    else:
        q["client_status"] = {"$ne": "Inactive"}
    groups = await db["client_groups"].find(
        q, {"id": 1, "name": 1, "targets.monthly_spend": 1, "facebook_cache.currency": 1, "ad_account_currency": 1,
            f"facebook_cache.presets.{PRESET}.metrics.insights.spend": 1,
            f"facebook_cache.{PRESET}.metrics.insights.spend": 1, "_id": 0}).to_list(None)
    clients = []
    for g in groups:
        fb = g.get("facebook_cache") or {}
        bucket = (fb.get("presets") or {}).get(PRESET) or fb.get(PRESET) or {}
        spend = _safe_float(((bucket.get("metrics") or {}).get("insights") or {}).get("spend")) or 0.0
        budget = _safe_float((g.get("targets") or {}).get("monthly_spend")) or None
        clients.append({"client": _client(g), "currency": fb.get("currency") or g.get("ad_account_currency"),
                        **pace_row(spend, budget, today)})
    clients.sort(key=lambda c: (c["budget"] is None, -((c["used_pct"] or 0) - c["expected_pct"]), -c["spend"]))
    with_budget = [c for c in clients if c["budget"]]
    return {
        "month": today.strftime("%Y-%m"), "day": today.day, "clients_total": len(clients),
        "clients": clients,
        "summary": {s: sum(1 for c in with_budget if c["status"] == s) for s in ("over", "on_pace", "under")}
        | {"no_budget": len(clients) - len(with_budget)},
        "basis": ("Month-to-date spend from the cached this-month numbers against each client's monthly_spend "
                  "target. budget null = no monthly budget set. Every client is listed; say how many."),
    }


# ── M3: budgets (+ M7 learning / issues on ad sets) ──────────────────────────

_CAMPAIGN_FIELDS = ("id,name,effective_status,objective,daily_budget,lifetime_budget,budget_remaining,spend_cap,"
                    "bid_strategy,start_time,stop_time")
_ADSET_FIELDS = ("id,name,effective_status,campaign_id,campaign{id,name,daily_budget,lifetime_budget,bid_strategy},"
                 "daily_budget,lifetime_budget,budget_remaining,bid_strategy,bid_amount,optimization_goal,"
                 "end_time,learning_stage_info,issues_info")


def _budget_mode(daily, lifetime) -> str:
    if daily:
        return "daily"
    if lifetime:
        return "lifetime"
    return "none"


def campaign_row(c: dict, cur) -> dict:
    daily, lifetime = mb.to_major(c.get("daily_budget"), cur), mb.to_major(c.get("lifetime_budget"), cur)
    cbo = bool(daily or lifetime)
    return {"id": c.get("id"), "name": c.get("name"), "status": c.get("effective_status"),
            "objective": c.get("objective"), "budget_level": "CBO" if cbo else "ABO",
            "budget_type": _budget_mode(daily, lifetime), "daily_budget": daily, "lifetime_budget": lifetime,
            "budget_remaining": mb.to_major(c.get("budget_remaining"), cur) if cbo else None,
            "spend_cap": mb.to_major(c.get("spend_cap"), cur) or None,
            "bid_strategy": c.get("bid_strategy"), "stop_time": c.get("stop_time")}


def adset_budget_row(a: dict, cur) -> dict:
    from ai.tools.creative_tools import _issues, _learning
    camp = a.get("campaign") or {}
    c_daily, c_life = mb.to_major(camp.get("daily_budget"), cur), mb.to_major(camp.get("lifetime_budget"), cur)
    daily, lifetime = mb.to_major(a.get("daily_budget"), cur), mb.to_major(a.get("lifetime_budget"), cur)
    cbo = bool(c_daily or c_life)
    row = {"id": a.get("id"), "name": a.get("name"), "status": a.get("effective_status"),
           "campaign": {"id": camp.get("id") or a.get("campaign_id"), "name": camp.get("name")},
           "budget_level": "CBO" if cbo else "ABO",
           "optimization_goal": a.get("optimization_goal"),
           "bid_strategy": a.get("bid_strategy") or camp.get("bid_strategy"),
           "bid_amount": mb.to_major(a.get("bid_amount"), cur),
           "learning": _learning(a.get("learning_stage_info")), "issues": _issues(a.get("issues_info"))}
    if cbo:
        row.update(budget_type=_budget_mode(c_daily, c_life), campaign_daily_budget=c_daily,
                   campaign_lifetime_budget=c_life,
                   note="CBO: the campaign holds the budget; change it at campaign level.")
    else:
        row.update(budget_type=_budget_mode(daily, lifetime), daily_budget=daily, lifetime_budget=lifetime,
                   budget_remaining=mb.to_major(a.get("budget_remaining"), cur))
    return row


async def get_budgets(db, user_id, mongo_client=None, level="adset", group_ids=None, include_paused=False, **_):
    if level not in ("campaign", "adset"):
        return _fail("level must be campaign or adset")
    groups, note = await _accounts(db, user_id, group_ids)
    if not groups:
        return _fail("No client with a Meta ad account matches.")
    try:
        token = await _token(db, user_id, mongo_client)
    except mb.MetaError as e:
        return _fail(e.message)
    statuses = None if include_paused else ["ACTIVE"]
    out, errors = [], []
    for g in groups:
        cur = g.get("currency")
        try:
            if level == "campaign":
                rows = await mb.graph_list(f"{g['act']}/campaigns", {
                    "fields": _CAMPAIGN_FIELDS,
                    **mb.filtering(mb.campaign_scope(g, "id"), ("effective_status", "IN", statuses))}, token)
                items = [campaign_row(r, cur) for r in rows]
            else:
                rows = await mb.graph_list(f"{g['act']}/adsets", {
                    "fields": _ADSET_FIELDS,
                    **mb.filtering(mb.campaign_scope(g), ("effective_status", "IN", statuses))}, token)
                items = [adset_budget_row(r, cur) for r in rows]
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": e.message})
            continue
        total_daily = sum((i.get("daily_budget") or i.get("campaign_daily_budget") or 0) for i in items
                          if level == "campaign" or i["budget_level"] == "ABO")
        if level == "adset":   # a CBO campaign's daily budget counts once, not once per ad set
            seen = set()
            for i in items:
                if i["budget_level"] == "CBO" and i["campaign"]["id"] not in seen:
                    seen.add(i["campaign"]["id"])
                    total_daily += i.get("campaign_daily_budget") or 0
        out.append({"client": _client(g), "currency": cur, "ad_account_id": g["act"], level + "s": items[:MAX_ROWS],
                    "count": len(items), "total_daily_budget": round(total_daily, 2)})
    return {"ok": True, "level": level, "status_filter": "all" if include_paused else "ACTIVE only",
            "clients": out, "errors": errors, "note": note,
            "basis": ("Live from Meta. CBO = campaign budget (Advantage campaign budget), ABO = ad set budgets. "
                      "Money is in each account's currency. learning.status: LEARNING, SUCCESS (exited) or FAIL "
                      "(Learning Limited); null = Meta returned none.")}


# ── M11: ad-level daily series and fatigue ───────────────────────────────────

def fatigue(days: list[dict], lifetime_frequency: float | None, age_days: int | None) -> dict:
    """A 0-100 fatigue score from the ad's own trend: CTR falling and CPL rising from the first half of the
    window to the second, frequency climbing and an ageing creative. Needs data in both halves."""
    half = len(days) // 2
    first, second = days[:half], days[half:]

    def agg(rows):
        s = sum(r["spend"] for r in rows)
        i = sum(r["impressions"] for r in rows)
        c = sum(r["link_clicks"] for r in rows)
        l = sum(r["leads"] for r in rows)
        return s, i, c, l

    s1, i1, c1, l1 = agg(first)
    s2, i2, c2, l2 = agg(second)
    parts, reasons = {}, []
    if i1 >= 500 and i2 >= 500 and c1:
        ctr1, ctr2 = c1 / i1, c2 / i2
        drop = max(0.0, (ctr1 - ctr2) / ctr1)
        parts["ctr"] = min(1.0, drop / 0.4)
        if drop >= 0.15:
            reasons.append(f"CTR down {drop * 100:.0f}%")
    if l1 >= 2 and s2 > 0:
        cpl1 = s1 / l1
        cpl2 = s2 / l2 if l2 else s2 * 2  # no leads in the second half: treat as a big rise
        rise = max(0.0, (cpl2 - cpl1) / cpl1)
        parts["cpl"] = min(1.0, rise / 0.6)
        if rise >= 0.2:
            reasons.append(f"CPL up {rise * 100:.0f}%" if l2 else "no leads in the second half")
    if lifetime_frequency:
        parts["frequency"] = min(1.0, max(0.0, (lifetime_frequency - 2.0) / 3.0))
        if lifetime_frequency >= 3:
            reasons.append(f"frequency {lifetime_frequency:.1f}")
    if age_days is not None:
        parts["age"] = min(1.0, max(0.0, (age_days - 30) / 60))
        if age_days >= 60:
            reasons.append(f"creative {age_days} days old")
    weights = {"ctr": 0.3, "cpl": 0.3, "frequency": 0.25, "age": 0.15}
    if "ctr" not in parts and "cpl" not in parts:
        return {"score": None, "label": "too_little_data", "reasons": ["not enough delivery in both halves"],
                "parts": parts}
    used = sum(weights[k] for k in parts)
    score = round(100 * sum(weights[k] * v for k, v in parts.items()) / used)
    label = "fatigued" if score >= 60 else "watch" if score >= 35 else "fresh"
    return {"score": score, "label": label, "reasons": reasons, "parts": {k: round(v, 2) for k, v in parts.items()}}


async def get_ad_daily_series(db, user_id, mongo_client=None, group_ids=None, start_date=None, end_date=None,
                              ad_ids=None, limit=10, **_):
    start, end, err = window(start_date, end_date)
    if err:
        return _fail(err)
    try:
        limit = max(1, min(int(limit or 10), 15))
    except (TypeError, ValueError):
        limit = 10
    groups, note = await _accounts(db, user_id, group_ids)
    if not groups:
        return _fail("No client with a Meta ad account matches.")
    try:
        token = await _token(db, user_id, mongo_client)
    except mb.MetaError as e:
        return _fail(e.message)
    wanted = [str(a) for a in ad_ids or [] if a] or None
    out, errors = [], []
    for g in groups:
        cur = g.get("currency")
        scope = mb.filtering(mb.campaign_scope(g), ("ad.id", "IN", wanted))
        try:
            daily = await mb.graph_list(f"{g['act']}/insights", {
                "level": "ad", "time_increment": 1, **_time_range(start, end), **scope,
                "fields": "ad_id,ad_name,adset_name,campaign_name,spend,impressions,reach,inline_link_clicks,"
                          "frequency,actions,date_start"}, token, max_pages=10)
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": e.message})
            continue
        by_ad: dict[str, dict] = {}
        for r in daily:
            ad = by_ad.setdefault(r.get("ad_id"), {"ad_id": r.get("ad_id"), "name": r.get("ad_name"),
                                                   "adset": r.get("adset_name"), "campaign": r.get("campaign_name"),
                                                   "days": []})
            ad["days"].append({"date": r.get("date_start"), "spend": mb.num(r.get("spend")),
                               "impressions": int(mb.num(r.get("impressions"))),
                               "link_clicks": int(mb.num(r.get("inline_link_clicks"))),
                               "frequency": round(mb.num(r.get("frequency")), 2), "leads": _leads(r)})
        ads = sorted(by_ad.values(), key=lambda a: -sum(d["spend"] for d in a["days"]))[:limit]
        ids = [a["ad_id"] for a in ads if a["ad_id"]]
        lifetime, meta = {}, {}
        if ids:
            try:
                for r in await mb.graph_list(f"{g['act']}/insights", {
                        "level": "ad", "date_preset": "maximum", "fields": "ad_id,impressions,reach,frequency",
                        **mb.filtering(("ad.id", "IN", ids))}, token):
                    lifetime[r.get("ad_id")] = r
                meta = await mb.graph_get("", {"ids": ",".join(ids), "fields": "created_time,effective_status"}, token)
            except mb.MetaError as e:
                errors.append({"client": _client(g), "error": f"lifetime frequency / creative age: {e.message}"})
        today = date.today()
        rows = []
        for a in ads:
            a["days"].sort(key=lambda d: d["date"] or "")
            lt = lifetime.get(a["ad_id"]) or {}
            freq = round(mb.num(lt.get("frequency")), 2) or None
            created = (meta.get(a["ad_id"]) or {}).get("created_time") if isinstance(meta, dict) else None
            age = None
            if created:
                try:
                    age = (today - date.fromisoformat(str(created)[:10])).days
                except ValueError:
                    age = None
            spend = sum(d["spend"] for d in a["days"])
            leads = sum(d["leads"] for d in a["days"])
            series = [{"date": d["date"], "spend": round(d["spend"], 2), "leads": d["leads"],
                       "cpl": round(d["spend"] / d["leads"], 2) if d["leads"] else None,
                       "ctr": round(100 * d["link_clicks"] / d["impressions"], 2) if d["impressions"] else None,
                       "frequency": d["frequency"]} for d in a["days"]]
            rows.append({"ad_id": a["ad_id"], "name": a["name"], "adset": a["adset"], "campaign": a["campaign"],
                         "status": (meta.get(a["ad_id"]) or {}).get("effective_status") if isinstance(meta, dict) else None,
                         "spend": round(spend, 2), "leads": leads, "cpl": round(spend / leads, 2) if leads else None,
                         "lifetime_frequency": freq, "lifetime_impressions": int(mb.num(lt.get("impressions"))) or None,
                         "creative_age_days": age, "fatigue": fatigue(a["days"], freq, age), "daily": series})
        out.append({"client": _client(g), "currency": cur, "ads": rows, "ads_with_spend": len(by_ad)})
    return {"ok": True, "window": {"start_date": start, "end_date": end}, "clients": out, "errors": errors,
            "note": note,
            "basis": ("Live from Meta, per ad per day; the biggest spenders first. lifetime_frequency is impressions "
                      "per person since the ad started. fatigue.score 0-100 (60+ fatigued, 35-59 watch) compares the "
                      "window's first half with its second: CTR falling, CPL rising, frequency and creative age. "
                      "too_little_data = not enough delivery to judge.")}


# ── M5: per-ad changes for kill / scale ──────────────────────────────────────

MIN_IMPRESSIONS_TO_JUDGE = 1000
MIN_TARGET_MULTIPLE = 1.5     # spend of 1.5x the target CPL is enough to judge (the shared "too early" rule)
MIN_DAYS_TO_JUDGE = 3         # and a window of at least 3 days (QA2 A7: one rule, all three must hold)
BUCKET_LIST_MAX = 15          # names per bucket list; `more` counts the rest, so a list always matches its count
KILL_CPL_MULTIPLE = 1.25      # CPL this far over target: a kill candidate
SCALE_CPL_RISE_PCT = 20       # CPL at or under target and not rising faster than this: a scale candidate
AD_CHANGE_SIGNALS = ("kill_candidate", "scale_candidate", "hold", "too_early", "no_target")


def enough_data(now: dict, target, days: int | None = None) -> bool:
    """The one minimum-data rule (QA2 A7): at least 1,000 impressions AND, when the client has a CPL target,
    spend of 1.5x it AND a window of 3 days or more. An ad with 367 impressions was judged on spend alone while
    one with 884 was "too early"; now neither is."""
    if now["impressions"] < MIN_IMPRESSIONS_TO_JUDGE:
        return False
    if target is not None and now["spend"] < MIN_TARGET_MULTIPLE * target:
        return False
    return days is None or days >= MIN_DAYS_TO_JUDGE


def ad_signal(now: dict, target, change: dict | None, days: int | None = None) -> str:
    """The minimum-data verdict first, then kill / scale / hold against the client's CPL target."""
    if not enough_data(now, target, days):
        return "too_early"
    if not now["leads"]:
        return "kill_candidate"
    if target is None:
        return "no_target"
    if now["cpl"] > KILL_CPL_MULTIPLE * target:
        return "kill_candidate"
    rising = ((change or {}).get("cpl_pct") or 0) > SCALE_CPL_RISE_PCT
    return "scale_candidate" if now["cpl"] <= target and not rising else "hold"


_BUCKET_LABELS = (("kill_candidate", "Kill"), ("scale_candidate", "Scale"), ("hold", "Hold"),
                  ("too_early", "Too early"), ("no_target", "No target"))


def _bucket_line(counts: dict) -> str:
    """The answer format's bucket line for ads, with every ad that spent: act = kill, watch = hold or no
    target, fine = scale, and too early apart."""
    return (f"Act · {counts['kill_candidate']} (kill) / Watch · {counts['hold'] + counts['no_target']} / "
            f"Fine · {counts['scale_candidate']} (scale) / Too early · {counts['too_early']}")


def _pct_text(ch: dict | None, key: str) -> str:
    if ch is None:
        return "n/a"
    if key == "spend_pct" and ch.get("spend_stopped"):
        return "stopped"
    v = ch.get(key)
    if v is None:
        return "new" if ch.get("new") else "n/a"
    return f"{v:+.0f}%"


def _ad_table(rows: list, per_side: int = 3) -> list:
    """Up to three kill and three scale candidates, biggest spend first, as table rows."""
    picked = ([r for r in rows if r["signal"] == "kill_candidate"][:per_side]
              + [r for r in rows if r["signal"] == "scale_candidate"][:per_side])
    return [{"ad": f"{r['ad']} · {r['client']}", "call": "kill" if r["signal"] == "kill_candidate" else "scale",
             "leads": _pct_text(r["change"], "leads_pct"), "cpl": _pct_text(r["change"], "cpl_pct"),
             "spend": _pct_text(r["change"], "spend_pct"), "cpl_now": r["now"]["cpl"], "target_cpl": r["target_cpl"]}
            for r in picked]


async def get_ad_changes(db, user_id, mongo_client=None, group_ids=None, start_date=None, end_date=None,
                         limit=10, **_):
    from ai.tools import period_windows as pw
    from core.constants import ghl_date_bounds
    from services import cpl_targets
    if not start_date and not end_date:
        start, end = ghl_date_bounds("last_7d")
    else:
        start, end, err = window(start_date, end_date, default_days=7)
        if err:
            return _fail(err)
    try:
        limit = max(1, min(int(limit or 10), 15))
    except (TypeError, ValueError):
        limit = 10
    prev_start, prev_end = pw.previous_window(start, end)
    now_rows, now_window, errors = await pw.ad_rows(db, user_id, start, end, group_ids)
    if now_rows is None:
        return _fail("; ".join(errors) or "Could not read the ads.")
    reuse = list(now_rows.values()) if (now_window or {}).get("source") == "cache:last_7d" else None
    before_rows, before_window, before_errors = await pw.ad_rows(db, user_id, prev_start, prev_end, group_ids, reuse)
    before_rows = before_rows or {}
    unread = {e.split(":", 1)[0] for e in before_errors}  # clients whose previous window failed
    targets = {t["client_group_id"]: t.get("target") for t in await cpl_targets.targets_for(db, user_id, group_ids)}

    zero = pw.totals({})
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    # An ad made inside the window has only the days since it was made (QA2 A7: a 2-day-old ad was a kill).
    created = {}
    ad_ids = [str(r.get("id")) for r in now_rows.values() if r.get("id")]
    if ad_ids:
        async for st in db["meta_ad_state"].find({"user_id": user_id, "ad_id": {"$in": ad_ids}},
                                                 {"_id": 0, "ad_id": 1, "created_time": 1}):
            with contextlib.suppress(TypeError, ValueError):
                created[st["ad_id"]] = date.fromisoformat(str(st.get("created_time"))[:10])
    end_day = date.fromisoformat(end)

    def live_days(ad_id) -> int:
        made = created.get(str(ad_id))
        return max(1, min(days, (end_day - made).days + 1)) if made else days

    rows, stopped = [], 0
    for key, r in now_rows.items():
        now = pw.totals(r)
        if now["spend"] <= 0:
            continue
        gid, name = r.get("client_group_id"), r.get("client_group_name")
        before = None if name in unread else (pw.totals(before_rows[key]) if key in before_rows else zero)
        ch = pw.change(now, before)
        if ch:
            ch.pop("leads_delta", None)
        target = targets.get(gid)
        rows.append({"ad": r.get("name"), "ad_id": r.get("id"), "client": name, "client_group_id": gid,
                     "status": r.get("status"),
                     "now": {k: now[k] for k in ("spend", "leads", "cpl", "impressions")},
                     "before": {k: before[k] for k in ("spend", "leads", "cpl")} if before else None,
                     "days_live": live_days(r.get("id")),
                     "change": ch, "target_cpl": target, "signal": ad_signal(now, target, ch, live_days(r.get("id")))})
    for key, r in before_rows.items():
        if pw.totals(r)["spend"] > 0 and pw.totals(now_rows.get(key) or {})["spend"] <= 0:
            stopped += 1
    rows.sort(key=lambda x: -x["now"]["spend"])
    counts = {s: sum(1 for x in rows if x["signal"] == s) for s in AD_CHANGE_SIGNALS}
    # Every bucket's ads, named, so the lists the answer copies always match the counts (QA2 A7).
    bucket_lists = {}
    for s, label in _BUCKET_LABELS:
        names = [f"{x['ad']} · {x['client']}" for x in rows if x["signal"] == s]
        if names:
            bucket_lists[label] = {"count": len(names), "ads": names[:BUCKET_LIST_MAX],
                                   **({"more": len(names) - BUCKET_LIST_MAX} if len(names) > BUCKET_LIST_MAX else {})}
    shown = rows[:limit]
    single = len({x["client_group_id"] for x in rows}) == 1
    for x in shown:
        if single:
            x.pop("client_group_id", None)
    out = {
        "ok": True, "window": now_window, "previous_window": before_window,
        # The answer's table and buckets, ready to copy: ad rows (never client totals), real counts.
        "table": _ad_table(rows),
        "buckets": {label: counts[s] for s, label in _BUCKET_LABELS if counts[s]},
        "bucket_line": _bucket_line(counts),
        "bucket_lists": bucket_lists,
        "ads": shown, "ads_with_spend": len(rows), "shown": len(shown), "sorted_by": "spend",
        "counts": {k: v for k, v in counts.items() if v}, "stopped_since_previous": stopped,
        "kill_candidates": (bucket_lists.get("Kill") or {}).get("ads", []),
        "scale_candidates": (bucket_lists.get("Scale") or {}).get("ads", []),
        "basis": (f"Each ad's window against the same number of days just before (previous_window). change pcts "
                  "are null when the earlier figure was 0; new = no spend before. signal: too_early = under "
                  f"{MIN_IMPRESSIONS_TO_JUDGE:,} impressions, or spend under {MIN_TARGET_MULTIPLE:g}x the client's "
                  f"target CPL, or a window under {MIN_DAYS_TO_JUDGE} days (no verdict yet: never a pause or kill "
                  "candidate); kill_candidate = no leads, or CPL over {KILL_CPL_MULTIPLE:g}x "
                  "target; scale_candidate = CPL at or under target and not rising more than "
                  f"{SCALE_CPL_RISE_PCT}%; hold = in between; no_target = no CPL target or band to judge against. "
                  "target_cpl is the client's own target, else the top of its derived band (get_cpl_targets). "
                  "Counts cover every ad with spend in the window. `table` is the answer's table (one row per ad, "
                  "kill then scale), `bucket_line` its bucket line, word for word, and `bucket_lists` the ads in "
                  "each bucket: put an ad only under the bucket it is listed in; quote only these figures."),
    }
    if errors or before_errors:
        out["errors"] = [*errors, *before_errors][:5]
    # Stay inside the chat's result budget: fewer rows, never a truncated result (counts cover every ad).
    import json
    from ai.config import MAX_RESULT_CHARS
    while len(out["ads"]) > 3 and len(json.dumps(out, default=str)) > MAX_RESULT_CHARS - 500:
        out["ads"].pop()
        out["shown"] = len(out["ads"])
    return out


# ── M12: breakdowns ──────────────────────────────────────────────────────────

BREAKDOWNS = {
    "age": "age", "gender": "gender", "age_gender": "age,gender", "country": "country", "region": "region",
    "publisher_platform": "publisher_platform", "platform_position": "publisher_platform,platform_position",
    "placement": "publisher_platform,platform_position", "device": "impression_device",
    "device_platform": "device_platform", "hourly": "hourly_stats_aggregated_by_advertiser_time_zone",
}
_LEVEL_IDS = {"account": (), "campaign": ("campaign_id", "campaign_name"),
              "adset": ("adset_id", "adset_name"), "ad": ("ad_id", "ad_name")}


async def get_breakdowns(db, user_id, mongo_client=None, breakdown="age", level="account", group_ids=None,
                         start_date=None, end_date=None, limit=MAX_ROWS, **_):
    if breakdown not in BREAKDOWNS:
        return _fail(f"breakdown must be one of {sorted(BREAKDOWNS)}")
    if level not in _LEVEL_IDS:
        return _fail(f"level must be one of {sorted(_LEVEL_IDS)}")
    start, end, err = window(start_date, end_date, default_days=7)
    if err:
        return _fail(err)
    try:
        limit = max(1, min(int(limit or MAX_ROWS), MAX_ROWS))
    except (TypeError, ValueError):
        limit = MAX_ROWS
    groups, note = await _accounts(db, user_id, group_ids)
    if not groups:
        return _fail("No client with a Meta ad account matches.")
    try:
        token = await _token(db, user_id, mongo_client)
    except mb.MetaError as e:
        return _fail(e.message)
    keys = BREAKDOWNS[breakdown].split(",")
    hourly = breakdown == "hourly"
    fields = ",".join([*_LEVEL_IDS[level], "spend", "impressions", "inline_link_clicks", "actions",
                       *(() if hourly else ("reach",))])
    out, errors = [], []
    for g in groups:
        try:
            rows = await mb.graph_list(f"{g['act']}/insights", {
                "level": level, "breakdowns": BREAKDOWNS[breakdown], "fields": fields, **_time_range(start, end),
                **mb.filtering(mb.campaign_scope(g))}, token, max_pages=10)
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": e.message})
            continue
        total = sum(mb.num(r.get("spend")) for r in rows) or 0.0
        shaped = []
        for r in rows:
            spend, imp, leads = mb.num(r.get("spend")), int(mb.num(r.get("impressions"))), _leads(r)
            clicks = int(mb.num(r.get("inline_link_clicks")))
            row = {k: r.get(k) for k in keys}
            row.update({k: r.get(k) for k in _LEVEL_IDS[level]})
            row.update(spend=round(spend, 2), spend_share_pct=round(100 * spend / total, 1) if total else 0.0,
                       impressions=imp, leads=leads, cpl=round(spend / leads, 2) if leads else None,
                       ctr=round(100 * clicks / imp, 2) if imp else None)
            shaped.append(row)
        shaped.sort(key=lambda x: -x["spend"])
        out.append({"client": _client(g), "currency": g.get("currency"), "total_spend": round(total, 2),
                    "rows": shaped[:limit], "rows_total": len(shaped)})
    return {"ok": True, "breakdown": breakdown, "meta_breakdowns": BREAKDOWNS[breakdown], "level": level,
            "window": {"start_date": start, "end_date": end}, "clients": out, "errors": errors, "note": note,
            "basis": "Live Meta insights with `breakdowns`; biggest spend first. Hourly rows have no reach."}


# ── M15: account health ──────────────────────────────────────────────────────

_ACCOUNT_FIELDS = ("name,account_status,disable_reason,spend_cap,amount_spent,balance,currency,"
                   "funding_source_details,is_prepay_account,timezone_name")
_BAD_AD_STATUSES = ["DISAPPROVED", "WITH_ISSUES", "PENDING_REVIEW", "PENDING_BILLING_INFO"]


def _review(feedback) -> list[str]:
    out = []
    if isinstance(feedback, dict):
        for k, v in (feedback.get("global") or {}).items():
            out.append(f"{k}: {v}" if v else str(k))
        for plat, reasons in (feedback.get("placement_specific") or {}).items():
            if isinstance(reasons, dict):
                out.extend(f"{plat} · {k}: {v}" for k, v in reasons.items())
    return out[:5]


def account_flags(acc: dict, cur) -> tuple[dict, list[dict]]:
    flags = []
    status = mb.ACCOUNT_STATUS.get(acc.get("account_status"), str(acc.get("account_status")))
    reason = mb.DISABLE_REASON.get(acc.get("disable_reason"), str(acc.get("disable_reason")))
    if status not in ("ACTIVE", "ANY_ACTIVE"):
        flags.append({"severity": "critical", "issue": f"Account is {status}"
                      + (f" ({reason})" if acc.get("disable_reason") not in (None, 0) else "")})
    cap, spent = mb.to_major(acc.get("spend_cap"), cur), mb.to_major(acc.get("amount_spent"), cur)
    cap_used = None
    if cap:
        cap_used = round(100 * (spent or 0) / cap, 1)
        if cap_used >= 100:
            flags.append({"severity": "critical", "issue": f"Spend cap reached ({spent:g} of {cap:g}): delivery stopped"})
        elif cap_used >= 85:
            flags.append({"severity": "warning", "issue": f"Spend cap {cap_used:g}% used ({spent:g} of {cap:g})"})
    funding = acc.get("funding_source_details") or {}
    ftype = mb.FUNDING_TYPE.get(funding.get("type"), funding.get("type")) if funding else None
    if not funding or ftype in ("UNSET", "FS_NULL"):
        flags.append({"severity": "warning", "issue": "No payment method readable on the account"})
    balance = mb.to_major(acc.get("balance"), cur)
    if status in ("UNSETTLED", "PENDING_SETTLEMENT", "IN_GRACE_PERIOD"):
        flags.append({"severity": "critical", "issue": f"Payment problem: account {status}, balance due {balance or 0:g}"})
    summary = {"status": status, "disable_reason": reason, "spend_cap": cap, "amount_spent_vs_cap": spent if cap else None,
               "spend_cap_used_pct": cap_used, "balance_due": balance, "prepaid": acc.get("is_prepay_account"),
               "funding": funding.get("display_string") if funding else None, "funding_type": ftype,
               "timezone": acc.get("timezone_name")}
    return summary, flags


async def _token_state(mongo_client, user_id, token) -> dict:
    doc = await mb.token_doc(mongo_client, user_id) or {}
    out = {"valid": None, "expires_at": None, "days_left": None}
    exp = doc.get("expires_at")
    if isinstance(exp, str):
        try:
            exp = datetime.fromisoformat(exp)
        except ValueError:
            exp = None
    if isinstance(exp, datetime):
        out["expires_at"] = exp.date().isoformat()
        out["days_left"] = (exp.replace(tzinfo=None) - datetime.utcnow()).days
    try:
        await mb.graph_get("me", {"fields": "id"}, token)
        out["valid"] = True
    except mb.MetaError as e:
        out["valid"] = False if e.code == 190 else None
        out["error"] = e.message
    return out


async def get_account_health(db, user_id, mongo_client=None, group_ids=None, **_):
    groups, note = await _accounts(db, user_id, group_ids)
    if not groups:
        return _fail("No client with a Meta ad account matches.")
    mongo_client = mongo_client or db.client
    try:
        token = await mb.token_for(mongo_client, user_id)
    except mb.MetaError as e:
        return _fail(e.message, token={"valid": False})
    tok = await _token_state(mongo_client, user_id, token)
    token_flags = []
    if tok["valid"] is False:
        token_flags.append({"severity": "critical", "issue": "Meta connection is invalid: reconnect Meta"})
    elif tok["days_left"] is not None and tok["days_left"] <= 7:
        token_flags.append({"severity": "warning", "issue": f"Meta connection expires in {max(tok['days_left'], 0)} days"})
    out, errors = [], []
    for g in groups:
        cur = g.get("currency")
        try:
            acc = await mb.graph_get(g["act"], {"fields": _ACCOUNT_FIELDS}, token)
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": e.message})
            continue
        cur = acc.get("currency") or cur
        summary, flags = account_flags(acc, cur)
        ads, adsets = [], []
        try:
            for a in await mb.graph_list(f"{g['act']}/ads", {
                    "fields": "id,name,effective_status,ad_review_feedback,issues_info,adset_id",
                    **mb.filtering(mb.campaign_scope(g), ("effective_status", "IN", _BAD_AD_STATUSES))}, token):
                from ai.tools.creative_tools import _issues
                ads.append({"id": a.get("id"), "name": a.get("name"), "status": a.get("effective_status"),
                            "review_feedback": _review(a.get("ad_review_feedback")), "issues": _issues(a.get("issues_info"))})
            for s in await mb.graph_list(f"{g['act']}/adsets", {
                    "fields": "id,name,effective_status,issues_info,learning_stage_info",
                    **mb.filtering(mb.campaign_scope(g), ("effective_status", "IN", ["ACTIVE", "WITH_ISSUES"]))}, token):
                from ai.tools.creative_tools import _issues, _learning
                learning, issues = _learning(s.get("learning_stage_info")), _issues(s.get("issues_info"))
                if issues or (learning or {}).get("learning_limited"):
                    adsets.append({"id": s.get("id"), "name": s.get("name"), "status": s.get("effective_status"),
                                   "learning": learning, "issues": issues})
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": f"ads / ad sets: {e.message}"})
        rejected = [a for a in ads if a["status"] == "DISAPPROVED"]
        if rejected:
            flags.append({"severity": "warning", "issue": f"{len(rejected)} ad(s) rejected in review"})
        if any(a["status"] == "WITH_ISSUES" for a in ads):
            flags.append({"severity": "warning", "issue": "Ads with delivery issues"})
        if any(s["issues"] for s in adsets):
            flags.append({"severity": "warning", "issue": f"{sum(1 for s in adsets if s['issues'])} ad set(s) with delivery issues"})
        limited = sum(1 for s in adsets if (s["learning"] or {}).get("learning_limited"))
        if limited:
            flags.append({"severity": "info", "issue": f"{limited} ad set(s) Learning Limited"})
        out.append({"client": _client(g), "ad_account_id": g["act"], "currency": cur, "account": summary,
                    "flags": flags, "ads_needing_attention": ads[:MAX_ROWS], "adsets_with_issues": adsets[:MAX_ROWS],
                    "healthy": not any(f["severity"] in ("critical", "warning") for f in flags)})
    out.sort(key=lambda c: (c["healthy"], -len(c["flags"])))
    return {"ok": True, "checked_at": mb.now_iso(), "token": {**tok, "flags": token_flags}, "clients": out,
            "errors": errors, "note": note,
            "basis": ("Live from Meta: account status and disable reason, spend cap used, payment method, ads in "
                      "review / rejected / with issues (with Meta's review feedback), ad sets with delivery issues "
                      "or Learning Limited, and whether the Meta connection works.")}


# ── M13: lead quality and cost per booked call by ad ─────────────────────────

_LQ_LEVELS = {"ad": ("ad_id", "ad_name"), "adset": ("adset_id", "adset_name"), "campaign": ("campaign_id", "campaign_name")}
CONNECTED_SECONDS = 30


def _norm(s) -> str:
    return str(s or "").strip().lower()


def _is_showed(name: str) -> bool:
    n = _norm(name).replace("-", " ")
    return ("show" in n or "attended" in n) and "no show" not in n and "noshow" not in n


async def _contacts(db, user_id: str, ids: list[str]) -> dict:
    if not ids:
        return {}
    out = {}
    async for c in db["ghl_contacts"].find({"user_id": user_id, "contact_id": {"$in": ids}},
                                           {"contact_id": 1, "contact_data.tags": 1, "contact_data.opportunities": 1}):
        out[c["contact_id"]] = c.get("contact_data") or {}
    return out


async def _stage_names(db, user_id: str) -> dict:
    try:
        from services.ghl_pipelines import COLLECTION
    except Exception:
        return {}
    names = {}
    async for doc in db[COLLECTION].find({"user_id": user_id}, {"pipelines": 1}):
        for p in doc.get("pipelines") or []:
            for s in (p or {}).get("stages") or []:
                if isinstance(s, dict) and s.get("id"):
                    names[s["id"]] = s.get("name") or ""
    return names


async def _calls_by_key(db, user_id: str, keys: set) -> dict:
    """match key -> (calls, connected calls) from Hot Prospector's cached leads."""
    if not keys:
        return {}
    out = {}
    async for d in db["hotprospector_leads"].find({"user_id": user_id, "match_keys": {"$in": list(keys)}},
                                                  {"match_keys": 1, "lead_data.call_logs": 1}):
        logs = (d.get("lead_data") or {}).get("call_logs") or []
        calls = len(logs)
        connected = sum(1 for c in logs if mb.num((c or {}).get("duration")) >= CONNECTED_SECONDS)
        for k in d.get("match_keys") or []:
            prev = out.get(k, (0, 0))
            out[k] = (prev[0] + calls, prev[1] + connected)
    return out


def _matches(defn: dict | None, tags: list, stage_ids: list) -> bool | None:
    if not defn:
        return None
    if defn.get("kind") == "tag":
        want = _norm(defn.get("value"))
        return any(_norm(t) == want for t in tags)
    return defn.get("value") in stage_ids


async def _spend_by(db, user_id, mongo_client, groups, level, start, end) -> tuple[dict, list]:
    ids_field = _LQ_LEVELS[level][0]
    try:
        token = await _token(db, user_id, mongo_client)
    except mb.MetaError as e:
        return {}, [{"error": f"spend: {e.message}"}]
    spend, errors = {}, []
    for g in groups:
        try:
            for r in await mb.graph_list(f"{g['act']}/insights", {
                    "level": level, "fields": f"{ids_field},spend", **_time_range(start, end),
                    **mb.filtering(mb.campaign_scope(g))}, token, max_pages=10):
                if r.get(ids_field):
                    spend[r[ids_field]] = spend.get(r[ids_field], 0.0) + mb.num(r.get("spend"))
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": f"spend: {e.message}"})
    return spend, errors


async def get_lead_quality_by_ad(db, user_id, mongo_client=None, level="ad", group_ids=None, start_date=None,
                                 end_date=None, limit=15, **_):
    from ai.team import setup as team_setup
    from services.ad_leads import fetch_ad_leads
    if level not in _LQ_LEVELS:
        return _fail(f"level must be one of {sorted(_LQ_LEVELS)}")
    start, end, err = window(start_date, end_date, default_days=30, max_days=180)
    if err:
        return _fail(err)
    try:
        limit = max(1, min(int(limit or 15), MAX_ROWS))
    except (TypeError, ValueError):
        limit = 15
    mongo_client = mongo_client or db.client
    try:
        leads = await fetch_ad_leads(user_id, group_ids or None, start, end, mongo_client)
    except ValueError as e:
        return _fail(str(e))
    settings = await team_setup.sales_coach_settings(db, user_id)
    defs = settings.get("outcomes") or {}
    booked_def, closed_def = defs.get("booked"), defs.get("closed")
    contacts = await _contacts(db, user_id, [l["ghl_contact_id"] for l in leads if l.get("ghl_contact_id")])
    stages = await _stage_names(db, user_id)
    calls = await _calls_by_key(db, user_id, {k for l in leads for k in l.get("match_keys") or []})
    id_field, name_field = _LQ_LEVELS[level]
    buckets: dict[str, dict] = {}
    for l in leads:
        key = l.get(id_field)
        if not key:
            continue
        b = buckets.setdefault(key, {"id": key, "name": l.get(name_field) or key, "client": l.get("group_name"),
                                     "leads": 0, "in_crm": 0, "called": 0, "connected": 0, "booked": 0,
                                     "showed": 0, "won": 0, "closed": 0, "revenue": 0.0})
        b["leads"] += 1
        c = contacts.get(l.get("ghl_contact_id")) or {}
        tags = c.get("tags") or l.get("ghl_tags") or []
        opps = [o for o in c.get("opportunities") or [] if isinstance(o, dict)]
        stage_ids = [o.get("pipelineStageId") or o.get("pipeline_stage_id") for o in opps]
        if l.get("ghl_matched"):
            b["in_crm"] += 1
        n_calls = n_conn = 0
        for k in l.get("match_keys") or []:
            if k in calls:
                n_calls, n_conn = calls[k]
                break
        b["called"] += 1 if n_calls else 0
        b["connected"] += 1 if n_conn else 0
        booked = _matches(booked_def, tags, stage_ids)
        if booked is None:   # no definition: an appointment-like stage or tag
            booked = any("book" in _norm(stages.get(s)) or "appoint" in _norm(stages.get(s)) for s in stage_ids) \
                or any("book" in _norm(t) or "appoint" in _norm(t) for t in tags)
        b["booked"] += 1 if booked else 0
        if any(_is_showed(stages.get(s)) for s in stage_ids) or any(_is_showed(t) for t in tags):
            b["showed"] += 1
        status = l.get("ghl_opportunity_status") or ""
        if status == "won":
            b["won"] += 1
            b["revenue"] += mb.num(l.get("ghl_opportunity_value"))
        closed = _matches(closed_def, tags, stage_ids)
        b["closed"] += 1 if (closed if closed is not None else status == "won") else 0
    groups = await mb.client_accounts(db, user_id, group_ids)
    spend, errors = await _spend_by(db, user_id, mongo_client, groups[:MAX_LIVE_CLIENTS], level, start, end) \
        if buckets else ({}, [])
    rows = []
    for b in buckets.values():
        s = spend.get(b["id"])
        rows.append({**b, "revenue": round(b["revenue"], 2),
                     "contact_rate_pct": round(100 * b["called"] / b["leads"], 1),
                     "booked_rate_pct": round(100 * b["booked"] / b["leads"], 1),
                     "spend": round(s, 2) if s is not None else None,
                     "cpl": round(s / b["leads"], 2) if s else None,
                     "cost_per_booked": round(s / b["booked"], 2) if s and b["booked"] else None,
                     "cost_per_won": round(s / b["won"], 2) if s and b["won"] else None})
    rows.sort(key=lambda r: (-(r["booked"]), r["cost_per_booked"] or 1e12, -r["leads"]))
    return {
        "ok": True, "level": level, "window": {"start_date": start, "end_date": end},
        "definitions": {"booked": booked_def or "no definition in Sales Coach's setup: an appointment/booked "
                                                "stage or tag is counted", "closed": closed_def or "won opportunity",
                        "showed": "a stage or tag named showed / show / attended (no setup definition)",
                        "contacted": "Hot Prospector has at least one call to the lead",
                        "connected": f"a call of {CONNECTED_SECONDS}s or more"},
        "total_leads": len(leads), "rows": rows[:limit], "rows_total": len(rows), "errors": errors,
        "basis": ("Leads that arrived in the window (Meta forms, GHL-attributed contacts and tracked forms), by the "
                  "ad that brought them in, with their CRM state now. Spend is live from Meta for the same window. "
                  "Recent leads have had less time to book: compare like windows."),
    }


# ── M4: CPL targets ──────────────────────────────────────────────────────────

async def get_cpl_targets(db, user_id, mongo_client=None, group_ids=None, **_):
    from services import cpl_targets
    rows = await cpl_targets.targets_for(db, user_id, group_ids)
    return {"clients": rows, "counts": {s: sum(1 for r in rows if r["source"] == s)
                                        for s in (cpl_targets.OWN, cpl_targets.DEFAULT, cpl_targets.NONE)},
            "implausible": [r["name"] for r in rows if r.get("implausible")],
            "basis": ("source own = set for this client; agency_default = copied from the agency's default for new "
                      "clients (not a judgement about this client); none = no target. `target` is what to compare a "
                      "CPL with: the own target, else the top of the derived band (the client's own median CPL x1.25 "
                      "over the last 30 days). Never call a client fine against an agency default.")}


# ── registration ─────────────────────────────────────────────────────────────

READ_TOOLS = ("get_budget_pacing", "get_budgets", "get_ad_daily_series", "get_ad_changes", "get_breakdowns",
              "get_account_health",
              "get_lead_quality_by_ad", "get_cpl_targets")
APPLY_TOOL = "apply_meta_change"


def register_buyer_tools(reg=registry):
    from ai.tools.buyer_apply import apply_meta_change
    reg.register("get_budget_pacing",
                 "This month's budget pacing per client: month-to-date spend against the client's monthly budget "
                 "(monthly_spend target) next to how far through the month we are, with projected month-end spend "
                 "and the day the budget runs out. Lists every client; cached numbers, no Meta call.",
                 {"type": "object", "properties": {"group_ids": GROUP_IDS}}, get_budget_pacing)
    reg.register("get_budgets",
                 "Live budgets from Meta. level campaign: each campaign's CBO/ABO, daily or lifetime budget, budget "
                 "remaining, spend cap and bid strategy. level adset: each ad set's budget (or its campaign's when "
                 "CBO), bid strategy and amount, optimization goal, learning phase (LEARNING / SUCCESS / FAIL = "
                 "Learning Limited) and delivery issues. Active only unless include_paused.",
                 {"type": "object", "properties": {
                     "level": {"type": "string", "enum": ["campaign", "adset"], "description": "Default adset"},
                     "group_ids": GROUP_IDS,
                     "include_paused": {"type": "boolean", "description": "Also paused ones. Default false."}}},
                 get_budgets)
    reg.register("get_ad_daily_series",
                 "Ad-level daily series from Meta for creative fatigue: per ad per day spend, leads, CPL, CTR and "
                 "frequency, plus lifetime frequency, creative age in days and a fatigue score (0-100) from CTR "
                 "falling, CPL rising, frequency and age. Biggest spenders first. Use for 'which ads are fatiguing', "
                 "'is this ad's CPL rising', 'per-ad trend'. Default the last 14 full days.",
                 {"type": "object", "properties": {
                     "group_ids": GROUP_IDS, **DATES,
                     "ad_ids": {"type": "array", "items": {"type": "string"}, "description": "Only these ads."},
                     "limit": {"type": "integer", "description": "Ads per client, max 15. Default 10."}}},
                 get_ad_daily_series)
    reg.register("get_ad_changes",
                 "Per-ad change for kill / scale decisions: each ad's spend, leads, CPL and impressions this window "
                 "next to the same number of days just before, with % changes (leads_pct, cpl_pct, spend_pct, "
                 "spend_stopped), the client's target CPL and a signal (too_early under 1.5x target CPL spend and "
                 "1,000 impressions; kill_candidate; scale_candidate; hold), plus counts over every ad. Use for "
                 "'which ads should I kill / scale', 'which ads got worse this week'. Default the last 7 full days "
                 "vs the 7 before (cached, no Meta call); other dates are read live.",
                 {"type": "object", "properties": {
                     "group_ids": GROUP_IDS, **DATES,
                     "limit": {"type": "integer", "description": "Ads to list, biggest spend first, max 15. Default 10."}}},
                 get_ad_changes)
    reg.register("get_breakdowns",
                 "Meta insights split by audience or placement: age, gender, age_gender, country, region, "
                 "publisher_platform, placement (platform + position), device, device_platform or hourly. Spend, "
                 "share of spend, leads, CPL and CTR per segment, at account, campaign, adset or ad level. Default "
                 "the last 7 full days.",
                 {"type": "object", "properties": {
                     "breakdown": {"type": "string", "enum": sorted(BREAKDOWNS)},
                     "level": {"type": "string", "enum": sorted(_LEVEL_IDS), "description": "Default account"},
                     "group_ids": GROUP_IDS, **DATES,
                     "limit": {"type": "integer", "description": f"Rows per client, max {MAX_ROWS}"}},
                  "required": ["breakdown"]},
                 get_breakdowns)
    reg.register("get_account_health",
                 "Ad account health and delivery diagnostics, live from Meta: account status and disable reason, "
                 "spend cap used, payment method and balance due, whether the Meta connection works and when it "
                 "expires, ads rejected / in review / with issues (with Meta's review feedback), and ad sets with "
                 "delivery issues or Learning Limited. Use for 'why is nothing spending', 'any rejected ads', "
                 "'account problems'.",
                 {"type": "object", "properties": {"group_ids": GROUP_IDS}}, get_account_health)
    reg.register("get_lead_quality_by_ad",
                 "Lead quality per ad (or ad set / campaign): leads, how many Hot Prospector called and connected "
                 "with, booked (as Sales Coach's setup defines it), showed, won and revenue, with live spend for "
                 "CPL, cost per booked call and cost per won. Use for 'which ads bring leads that book', 'cost per "
                 "booked call by ad', 'lead quality'. Default the last 30 days.",
                 {"type": "object", "properties": {
                     "level": {"type": "string", "enum": sorted(_LQ_LEVELS), "description": "Default ad"},
                     "group_ids": GROUP_IDS, **DATES,
                     "limit": {"type": "integer", "description": f"Rows, max {MAX_ROWS}. Default 15."}}},
                 get_lead_quality_by_ad)
    reg.register("get_cpl_targets",
                 "Each client's cost-per-lead target and where it comes from: set for this client (own), copied "
                 "from the agency's default for new clients, or none; with a derived band from the client's own "
                 "recent CPL and a flag when the default is implausible. Read it before judging any client's CPL "
                 "as good or bad.",
                 {"type": "object", "properties": {"group_ids": GROUP_IDS}}, get_cpl_targets)
    reg.register(APPLY_TOOL,
                 "Apply ONE Meta change the owner approved on its card (a budget change, budget shift, bid strategy "
                 "or ad set copy). Pass the proposal_id from the approved proposal. The change is read from the "
                 "stored proposal, checked against Meta and the agent's guardrails, then made. Refuses anything "
                 "not approved.",
                 {"type": "object", "properties": {"proposal_id": {"type": "string"}}, "required": ["proposal_id"]},
                 apply_meta_change)
