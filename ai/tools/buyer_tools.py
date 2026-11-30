"""
ai/tools/buyer_tools.py
-----------------------
Marketing Guru's media-buying reads (QA brief 2026-11-29, M3 M4 M11 M12 M13 M15) and the one write that
applies an owner-approved Meta change (M14).

Reads (every one takes group_ids, pinned server-side in a one-client run):
  get_budget_pacing       month-to-date spend against each client's monthly budget, or its live Meta daily
                          budgets (CBO and ABO) when it has no monthly target; one short row per client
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
from ai.tools.window_check import PRESET_PARAM  # noqa: E402

DATES = {
    "start_date": {"type": "string", "description": "YYYY-MM-DD, first day (inclusive)."},
    "end_date": {"type": "string", "description": "YYYY-MM-DD, last day (inclusive). Default yesterday."},
    "preset": PRESET_PARAM,
}


def dated(fn):
    """A dated tool that also takes `preset` (the server works out its dates) and whose result says what its
    dates are: `window_check` with the preset they match, or a warning when a last-N-days-long window ends
    before yesterday (QA3 W1: the model passed 20-26 Nov for "the last 7 days" on 29 Nov)."""
    import functools

    @functools.wraps(fn)
    async def run(*args, preset=None, **kwargs):
        from ai.tools import window_check
        start, end, preset, err = window_check.resolve(preset, kwargs.get("start_date"), kwargs.get("end_date"))
        if err:
            return _fail(err)
        if preset:
            kwargs["start_date"], kwargs["end_date"] = start, end
        out = await fn(*args, **kwargs)
        w = (out or {}).get("window") if isinstance(out, dict) else None
        if isinstance(w, dict):
            start = w.get("start") or w.get("start_date") or start
            end = w.get("end") or w.get("end_date") or end
        return window_check.stamp(out, start, end, preset)
    return run


def _fail(error: str, **kw) -> dict:
    return {"ok": False, "error": error, **kw}


def window(start_date, end_date, default_days: int = DEFAULT_DAYS, max_days: int = MAX_DAYS):
    """(start, end) ISO strings or an error string. End defaults to yesterday (today is partial)."""
    from core.constants import agency_today
    today = agency_today()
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

PACING_ROWS = 20          # rows listed; the summary counts every client
PACING_LIVE_CONCURRENCY = 6
_PACING_FIELDS = ("id,daily_budget,lifetime_budget,effective_status,"
                  "adsets.limit(100){daily_budget,lifetime_budget,effective_status}")


def daily_budget_of(campaigns: list[dict], cur) -> dict:
    """{daily, cbo, abo, lifetime_only}: today's daily budget across ACTIVE campaigns, in the account currency.
    A CBO campaign's budget counts once at campaign level; an ABO campaign counts its active ad sets' budgets
    (D6: ad-set-only reads saw no budget on CBO accounts)."""
    daily, cbo, abo, lifetime_only = 0.0, 0, 0, 0
    for c in campaigns:
        if (c.get("effective_status") or "ACTIVE") != "ACTIVE":
            continue
        c_daily = mb.to_major(c.get("daily_budget"), cur)
        if c_daily or mb.to_major(c.get("lifetime_budget"), cur):
            cbo += 1
            daily += c_daily or 0.0
            lifetime_only += 0 if c_daily else 1
            continue
        for a in (c.get("adsets") or {}).get("data") or []:
            if (a.get("effective_status") or "ACTIVE") != "ACTIVE":
                continue
            a_daily = mb.to_major(a.get("daily_budget"), cur)
            if a_daily or mb.to_major(a.get("lifetime_budget"), cur):
                abo += 1
                daily += a_daily or 0.0
                lifetime_only += 0 if a_daily else 1
    return {"daily": round(daily, 2), "cbo": cbo, "abo": abo, "lifetime_only": lifetime_only}


async def _meta_daily_budgets(db, user_id, mongo_client, groups) -> tuple[dict, str | None]:
    """{group_id: daily_budget_of(...) with the daily budget in the display currency} for clients with an ad
    account, read live (one call a client); ({}, reason) without a Meta connection."""
    import asyncio
    from ai.tools.display_money import RATE_KEY, annotate_groups
    accounts = [g for g in groups if g.get("meta_ad_account_id")]
    if not accounts:
        return {}, None
    try:
        token = await _token(db, user_id, mongo_client)
    except mb.MetaError as e:
        return {}, e.message
    await annotate_groups(db, user_id, accounts)
    gate = asyncio.Semaphore(PACING_LIVE_CONCURRENCY)

    async def one(g):
        act = str(g["meta_ad_account_id"])
        act = act if act.startswith("act_") else f"act_{act}"
        cur = g.get("ad_account_currency")
        async with gate:
            try:
                rows = await mb.graph_list(f"{act}/campaigns", {
                    "fields": _PACING_FIELDS,
                    **mb.filtering(mb.campaign_scope(g, "id"), ("effective_status", "IN", ["ACTIVE"]))}, token)
            except mb.MetaError as e:
                return g["id"], {"error": _short_error(e.message)}
            except Exception as e:  # one account must not sink the read
                return g["id"], {"error": str(e)[:120]}
        b = daily_budget_of(rows, cur)
        b["daily"] = round(b["daily"] * (g.get(RATE_KEY) or 1.0), 2)
        return g["id"], b

    return dict(await asyncio.gather(*(one(g) for g in accounts))), None


async def budget_pacing(db, user_id, mongo_client=None, group_ids=None, read_meta=True) -> dict:
    """Pacing for every client, compact: one short row per client (D6). The budget is the monthly_spend
    target, else this month at the active Meta daily budgets (CBO campaigns and ABO ad sets) when Meta can be
    read. Spend is the cached month to date, in the owner's currency."""
    import calendar
    from ai.mcp.pacing_mcp import PRESET, pace_row
    from ai.tools.derived_metrics import _safe_float
    from core.constants import agency_today
    today = agency_today()
    days = calendar.monthrange(today.year, today.month)[1]
    q = {"user_id": user_id}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    else:
        q["client_status"] = {"$ne": "Inactive"}
    groups = await db["client_groups"].find(
        q, {"id": 1, "name": 1, "targets.monthly_spend": 1, "facebook_cache.currency": 1, "ad_account_currency": 1,
            "meta_ad_account_id": 1, "meta_campaign_ids": 1,
            f"facebook_cache.presets.{PRESET}.metrics.insights.spend": 1,
            f"facebook_cache.{PRESET}.metrics.insights.spend": 1, "_id": 0}).to_list(None)
    need_meta = [g for g in groups if not _safe_float((g.get("targets") or {}).get("monthly_spend"))]
    meta, meta_error = (await _meta_daily_budgets(db, user_id, mongo_client, need_meta)) if read_meta else ({}, None)
    clients = []
    for g in groups:
        fb = g.get("facebook_cache") or {}
        bucket = (fb.get("presets") or {}).get(PRESET) or fb.get(PRESET) or {}
        spend = _safe_float(((bucket.get("metrics") or {}).get("insights") or {}).get("spend")) or 0.0
        budget = _safe_float((g.get("targets") or {}).get("monthly_spend")) or None
        source, daily = ("monthly_target" if budget else None), None
        b = meta.get(g.get("id")) or {}
        if not budget and b.get("daily"):
            daily = b["daily"]
            budget, source = round(daily * days, 2), "meta_daily_budgets"
        row = pace_row(spend, budget, today)
        compact = {"client": _client(g),
                   "currency": fb.get("currency") or g.get("ad_account_currency"),
                   "spend": row["spend"], "budget": budget, "budget_source": source, "used_pct": row["used_pct"],
                   "projected": row["projected"], "status": row["status"], "runs_out_on": row["runs_out_on"]}
        # The daily budget in money on every row with a budget (QA3 W7): Meta's active daily budgets, or the
        # monthly target spread over the month's days.
        if daily is None and budget:
            daily = round(budget / days, 2)
        if daily is not None:
            compact["daily_budget"] = daily
        cur_code = fb.get("currency") or g.get("ad_account_currency")
        if budget:
            compact["budget_text"] = _money_text(budget, cur_code)
            compact["daily_budget_text"] = _money_text(daily, cur_code)
        if budget:
            compact["expected_by_now"] = round(budget * row["expected_pct"] / 100, 2)
            compact["expected_by_now_text"] = _money_text(compact["expected_by_now"], cur_code)
        compact["spend_text"] = _money_text(row["spend"], cur_code)
        if row["status"] == "over" and budget:
            # Over pace: how far ahead of the month's share of the budget, in money (W7).
            ahead = round(row["spend"] - budget * ((today.day - 0.5) / days), 2)
            compact["ahead_of_pace"] = ahead
            compact["ahead_of_pace_text"] = _money_text(ahead, cur_code)
        if b.get("error"):
            compact["meta_error"] = b["error"][:80]
        clients.append(compact)
    currencies = {c["currency"] for c in clients}
    expected = round((today.day - 0.5) / days * 100, 1)
    clients.sort(key=lambda c: (c["budget"] is None, -((c["used_pct"] or 0) - expected), -c["spend"]))
    with_budget = [c for c in clients if c["budget"]]
    # Short rows (the whole agency has to fit one result): nulls left out, one currency stated once.
    # The money texts and expected-by-now figures live in `table`; the rows stay short.
    _table_only = ("spend_text", "expected_by_now", "expected_by_now_text", "daily_budget_text", "ahead_of_pace_text")
    shown = [{k: v for k, v in c.items() if v is not None and k not in _table_only
              and not (k == "currency" and len(currencies) == 1)}
             for c in clients[:PACING_ROWS]]
    out = {
        **({"currency": next(iter(currencies))} if len(currencies) == 1 else {}),
        "month": today.strftime("%Y-%m"), "day": today.day, "days_in_month": days, "expected_pct": expected,
        "window": {"start": today.replace(day=1).isoformat(), "end": today.isoformat(), "includes_today": True,
                   "source": f"cache:{PRESET}"},
        "clients_total": len(clients), "clients_shown": len(shown), "clients": shown,
        "summary": {s: sum(1 for c in with_budget if c["status"] == s) for s in ("over", "on_pace", "under")}
        | {"no_budget": len(clients) - len(with_budget),
           "from_meta_budgets": sum(1 for c in clients if c["budget_source"] == "meta_daily_budgets")},
        "basis": ("Month-to-date spend (cached this_month, owner's currency) against the monthly_spend target, or, "
                  "with no target, this month at the client's active Meta daily budgets (CBO campaign budgets "
                  "plus ABO ad set budgets; budget_source says which). no_budget: neither exists. summary counts "
                  "every client; clients lists the first clients_shown."),
    }
    # The bucket counts against the rows listed (W7: 1 + 18 + 9 = 28 counted, 20 rows listed).
    listed = {st: sum(1 for c in clients[:PACING_ROWS] if c["status"] == st) for st in ("over", "on_pace", "under", "no_budget")}
    out["listed"] = listed
    line = (f"Over · {out['summary']['over']} / On pace · {out['summary']['on_pace']} / "
            f"Under · {out['summary']['under']} / No budget · {out['summary']['no_budget']}")
    if len(clients) > len(shown):
        hidden = {st: out["summary"][st] - listed[st] for st in listed if out["summary"][st] - listed[st]}
        line += (f" ({len(clients)} clients; {len(shown)} listed, {len(clients) - len(shown)} not listed: "
                 + ", ".join(f"{n} {st.replace('_', ' ')}" for st, n in hidden.items()) + ")")
        out["more"] = f"{len(clients) - len(shown)} more clients are counted in summary; pass group_ids to list them."
        out["not_listed"] = hidden
    out["summary_line"] = line
    out["bucket_line"] = line
    # The answer's table and first line, ready to copy (QA4 D7: the reply had no daily budgets and showed "105.4%"
    # under "Change in spend"). The AGENT side swaps them in.
    from ai.tools.window_check import window_text
    out["window_text"] = window_text(out["window"]["start"], out["window"]["end"])   # says today is partial
    out["table"] = pacing_table(clients[:PACING_ROWS])
    out["answer_line"] = pacing_answer_line(clients, today)
    if meta_error:
        out["meta_note"] = f"Meta budgets were not read ({meta_error}); only monthly targets count."
    return out


_PACE_WORDS = {"over": "Over", "under": "Under", "on_pace": "On pace", "no_budget": "No budget"}


def pace_text(c: dict) -> str:
    """'Over · 132%' (spent MTD as a share of expected by now), 'On pace · 98%', 'No budget'."""
    word = _PACE_WORDS.get(c.get("status"), c.get("status") or "—")
    if c.get("budget") and c.get("expected_by_now"):
        return f"{word} · {100 * c['spend'] / c['expected_by_now']:.0f}%"
    return word


def pacing_table(clients: list) -> str:
    """Client | Daily budget | Spent MTD | Expected by now | Pace, as markdown, in the order given."""
    lines = ["| Client | Daily budget | Spent MTD | Expected by now | Pace (spent / expected) |", "|---|---|---|---|---|"]
    for c in clients:
        lines.append(f"| {c['client']['name']} | {c.get('daily_budget_text') or '—'} | {c.get('spend_text') or '—'} "
                     f"| {c.get('expected_by_now_text') or '—'} | {pace_text(c)} |")
    return "\n".join(lines)


def pacing_answer_line(clients: list, today) -> str:
    """The bold first line: who is over pace, with money, else who is under, else all on pace."""
    over = [c for c in clients if c["status"] == "over"]
    under = [c for c in clients if c["status"] == "under"]
    month = today.strftime("%B")

    def who(cs):
        return "; ".join(f"{c['client']['name']} ({c.get('spend_text')} of {c.get('expected_by_now_text')} expected)"
                         for c in cs[:3]) + ("; …" if len(cs) > 3 else "")
    if over:
        n = len(over)
        line = f"**{n} client{'s are' if n != 1 else ' is'} over pace for {month}:** {who(over)}."
        if under:
            line += f" {len(under)} under pace."
        return line
    if under:
        n = len(under)
        return f"**No client is over pace for {month};** {n} under pace: {who(under)}."
    with_budget = sum(1 for c in clients if c.get("budget"))
    return f"**All {with_budget} clients with a budget are on pace for {month}.**"


async def get_budget_pacing(db, user_id, mongo_client=None, group_ids=None, **_):
    return await budget_pacing(db, user_id, mongo_client, group_ids)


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


BUDGET_ROWS_MULTI = 5   # rows a client when several clients are read: the result has to fit (D6)


_BRIEF_KEYS = ("id", "name", "status", "budget_level", "budget_type", "daily_budget", "lifetime_budget",
               "campaign_daily_budget", "campaign_lifetime_budget", "spend", "impressions", "leads")


def _drop_empty(row: dict, brief: bool = False) -> dict:
    """The row without empty fields; `brief` (several clients in one result) keeps only budget and spend, with
    learning as its status and issues as a count."""
    out = {k: v for k, v in row.items() if v not in (None, [], {})}
    if brief:
        short = {k: out[k] for k in _BRIEF_KEYS if k in out}
        if (out.get("learning") or {}).get("status"):
            short["learning"] = out["learning"]["status"]
        if out.get("issues"):
            short["issues"] = len(out["issues"])
        return short
    return out


async def _window_spend(g, token, level, start, end) -> dict:
    """{object id: {spend, impressions, leads}} for the window at `level`, every status (a paused ad set's
    spend still counts toward its campaign)."""
    key = f"{level}_id"
    rows = await mb.graph_list(f"{g['act']}/insights", {
        "level": level, "fields": f"{key},spend,impressions,actions", **_time_range(start, end),
        **mb.filtering(mb.campaign_scope(g))}, token, max_pages=5)
    return {str(r.get(key)): {"spend": round(mb.num(r.get("spend")), 2), "impressions": int(mb.num(r.get("impressions"))),
                              "leads": _leads(r)} for r in rows if r.get(key)}


async def get_budgets(db, user_id, mongo_client=None, level="adset", group_ids=None, include_paused=False,
                      start_date=None, end_date=None, **_):
    if level not in ("campaign", "adset"):
        return _fail("level must be campaign or adset")
    start, end, err = window(start_date, end_date, default_days=7)
    if err:
        return _fail(err)
    groups, note = await _accounts(db, user_id, group_ids)
    if not groups:
        return _fail("No client with a Meta ad account matches.")
    try:
        token = await _token(db, user_id, mongo_client)
    except mb.MetaError as e:
        return _fail(e.message)
    statuses = None if include_paused else ["ACTIVE"]
    per_client = MAX_ROWS if len(groups) == 1 else BUDGET_ROWS_MULTI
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
            errors.append({"client": _client(g), "error": _short_error(e.message)})
            continue
        # Every row carries its own spend for the window, CBO ad sets too (D2: they showed only "the
        # campaign holds the budget" and no spend, though Meta had 90.97 + 25.64 on them).
        try:
            spend = await _window_spend(g, token, level, start, end)
        except mb.MetaError as e:
            spend = None
            errors.append({"client": _client(g), "error": f"spend not read: {_short_error(e.message)}"})
        for i in items:
            if spend is not None:
                i.update(spend.get(str(i["id"])) or {"spend": 0.0, "impressions": 0, "leads": 0})
        total_daily = sum((i.get("daily_budget") or i.get("campaign_daily_budget") or 0) for i in items
                          if level == "campaign" or i["budget_level"] == "ABO")
        if level == "adset":   # a CBO campaign's daily budget counts once, not once per ad set
            seen = set()
            for i in items:
                if i["budget_level"] == "CBO" and i["campaign"]["id"] not in seen:
                    seen.add(i["campaign"]["id"])
                    total_daily += i.get("campaign_daily_budget") or 0
        items.sort(key=lambda i: -(i.get("spend") or 0))
        entry = {"client": _client(g), "currency": cur, "ad_account_id": g["act"],
                 level + "s": [_drop_empty(i, brief=len(groups) > 1) for i in items[:per_client]],
                 "count": len(items), "total_daily_budget": round(total_daily, 2)}
        if spend is not None:
            listed = {str(i["id"]) for i in items}
            window_total = round(sum(v["spend"] for v in spend.values()), 2)
            entry["window_spend"] = window_total
            unlisted = round(sum(v["spend"] for k, v in spend.items() if k not in listed), 2)
            if unlisted > 0.01:
                entry["spend_not_listed"] = unlisted
                entry["spend_not_listed_note"] = (f"{level}s not in this list (paused, ended or deleted) spent this "
                                                  "in the window; the rows plus this add up to window_spend.")
            hidden = round(sum(i.get("spend") or 0 for i in items[per_client:]), 2)
            if hidden > 0.01:
                entry["more_rows"] = {"rows": len(items) - per_client, "spend": hidden}
        out.append(entry)
    return {"ok": True, "level": level, "status_filter": "all" if include_paused else "ACTIVE only",
            "window": {"start_date": start, "end_date": end}, "clients": out, "errors": errors, "note": note,
            "basis": ("Live from Meta. CBO = campaign budget (Advantage campaign budget), ABO = ad set budgets. "
                      "spend / impressions / leads are each row's own for window (CBO ad sets included). "
                      "Biggest spend first. Money is in each account's currency. learning.status: LEARNING, "
                      "SUCCESS (exited) or FAIL (Learning Limited). With several clients each row is brief "
                      "(budget and spend); pass one client's group_ids for learning details and delivery issues.")}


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
            errors.append({"client": _client(g), "error": _short_error(e.message)})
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
                errors.append({"client": _client(g), "error": f"lifetime frequency / creative age: {_short_error(e.message)}"})
        from core.constants import agency_today
        today = agency_today()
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
BUCKET_NAMES_MAX = 3          # ads named on each bucket line (QA4 G6)
MIN_LEADS_TO_SCALE = 5        # a scale call needs more than the minimum to judge (QA4 G6: £15.21 and 3 leads)
MIN_SCALE_TARGET_MULTIPLE = 3  # ... and spend of 3x the target CPL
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
    if now["cpl"] <= target and not rising:
        # The minimum-data rule holds for scale too, and scaling spends more: it needs a few leads and spend of
        # 3x target behind it, or it is too early to scale (QA4 G6).
        if now["leads"] < MIN_LEADS_TO_SCALE or now["spend"] < MIN_SCALE_TARGET_MULTIPLE * target:
            return "too_early"
        return "scale_candidate"
    return "hold"


_BUCKET_LABELS = (("kill_candidate", "Kill"), ("scale_candidate", "Scale"), ("hold", "Hold"),
                  ("too_early", "Too early"), ("no_target", "No target"))


def against_target(r: dict) -> float:
    """An ad's CPL against its client's target (no leads: worst of all), the order every bucket names its ads in."""
    t, cpl = r.get("target_cpl"), r["now"].get("cpl")
    if not r["now"].get("leads"):
        return float("inf")
    return (cpl / t) if (t and cpl is not None) else (cpl or 0)


def _bucket_line(counts: dict, rows: list | None = None) -> str:
    """The answer format's bucket lines for ads, one line a group, with every ad that spent: act = kill,
    watch = hold or no target, fine = scale, and too early apart. With `rows`, each line names its worst one
    or two ads (Act and Watch: the highest CPL against target first) or best (Fine: the lowest), so the
    answer copies the groups whole (QA3 G1: kill/scale answers had no Act/Watch/Fine groups)."""
    watch = counts['hold'] + counts['no_target']
    if rows is None:
        return (f"Act · {counts['kill_candidate']} (kill) / Watch · {watch} / "
                f"Fine · {counts['scale_candidate']} (scale) / Too early · {counts['too_early']}")

    ratio = against_target

    def names(signals, best=False, n=BUCKET_NAMES_MAX, key=ratio):
        picked = sorted((r for r in rows if r["signal"] in signals), key=key, reverse=not best)[:n]
        text = ", ".join(f"{r['ad']} · {r['client']}" for r in picked)
        more = sum(1 for r in rows if r["signal"] in signals) - len(picked)
        return text + (f" and {more} more" if text and more > 0 else "")

    def line(label, count, signals, best=False, key=ratio):
        named = names(signals, best, key=key) if count else ""
        return f"{label} · {count}" + (f" — {named}" if named else "")

    # Too early names its ads too (QA4 G6: "Too early · 3" was counted, never named): the ones that spent most.
    early = line("Too early", counts["too_early"], ("too_early",), key=lambda r: r["now"]["spend"])

    return "\n".join([
        line("Act", counts["kill_candidate"], ("kill_candidate",)) + (" (kill)" if counts["kill_candidate"] else ""),
        line("Watch", watch, ("hold", "no_target")),
        line("Fine", counts["scale_candidate"], ("scale_candidate",), best=True)
        + (" (scale)" if counts["scale_candidate"] else ""),
        early + " (not enough data to judge yet)",
    ])


def _ad_answer_line(rows: list, counts: dict, start: str, end: str) -> str:
    """The answer's first line, ready to copy (QA3 G1): the kill / scale verdict in bold, then the worst ad
    with its own window figures."""
    total = len(rows)
    kill, scale, early = counts["kill_candidate"], counts["scale_candidate"], counts["too_early"]
    span = f"{start} to {end}"
    if not total:
        return f"**No ad spent from {span}**, so there is nothing to kill or scale."
    if not kill and not scale:
        return (f"**No ad is ready to kill or scale** from {span}: {early} of {total} ads that spent are too early "
                "to judge, the rest sit between the two.")
    head = (f"**Kill {kill}, scale {scale}**" if kill and scale else
            f"**Kill {kill}**, none to scale" if kill else f"**Scale {scale}**, none to kill")
    head += f" of {total} ads that spent from {span}"
    pick = next((r for r in rows if r["signal"] == ("kill_candidate" if kill else "scale_candidate")), None)
    if pick is None:
        return head + "."
    cur = pick.get("currency")
    bits = [f"{_money_text(pick['now']['spend'], cur)} spent", f"{int(pick['now']['leads'])} leads"]
    if pick["now"].get("leads") and pick["now"].get("cpl") is not None:
        bits.append(f"CPL {_money_text(pick['now']['cpl'], cur)}"
                    + (f" against a {_money_text(pick['target_cpl'], cur)} target" if pick.get("target_cpl") else ""))
    which = "biggest kill" if pick["signal"] == "kill_candidate" else "biggest scale"
    return f"{head}; {which} is {pick['ad']} · {pick['client']} ({', '.join(bits)})."


def _pct_text(ch: dict | None, key: str) -> str:
    if ch is None:
        return "n/a"
    if key == "spend_pct" and ch.get("spend_stopped"):
        return "stopped"
    v = ch.get(key)
    if v is None:
        return "new" if ch.get("new") else "n/a"
    return f"{v:+.0f}%"


def _money_text(v, currency) -> str | None:
    from ai.suggestions.agents.useless_ad_purger import _symbol
    return None if v is None else f"{_symbol(currency)}{v:,.2f}"


def _ad_table(rows: list, per_side: int = 3) -> list:
    """Up to three kill and three scale candidates, biggest spend first, as table rows. spend is the window's
    money and impressions its count (QA2 D8: the Spend column used to hold the spend % change, and
    impressions were not in the table, so rows cut from `ads` had none); the changes sit in *_change."""
    # The same ads, in the same order, as the bucket line names (QA5 A8: the Kill section named other ads than
    # "Act · 15"): one source for both.
    picked = (sorted((r for r in rows if r["signal"] == "kill_candidate"), key=against_target, reverse=True)[:per_side]
              + sorted((r for r in rows if r["signal"] == "scale_candidate"), key=against_target)[:per_side])
    return [{"ad": f"{r['ad']} · {r['client']}", "call": "kill" if r["signal"] == "kill_candidate" else "scale",
             "spend": _money_text(r["now"]["spend"], r.get("currency")), "impressions": int(r["now"]["impressions"]),
             "leads": int(r["now"]["leads"]), "cpl": _money_text(r["now"]["cpl"], r.get("currency")),
             "target_cpl": _money_text(r["target_cpl"], r.get("currency")),
             "spend_change": _pct_text(r["change"], "spend_pct"), "leads_change": _pct_text(r["change"], "leads_pct"),
             "cpl_change": _pct_text(r["change"], "cpl_pct")}
            for r in picked]


async def _display_currencies(db, user_id, group_ids) -> dict:
    """{group_id: the currency its cached Meta money is in} (the owner's, after the refresh converts)."""
    q = {"user_id": user_id}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    owner = (await db["users"].find_one({"user_id": user_id}, {"default_currency": 1, "_id": 0}) or {}).get("default_currency")
    out = {}
    async for g in db["client_groups"].find(q, {"_id": 0, "id": 1, "facebook_cache.currency": 1, "ad_account_currency": 1}):
        out[g["id"]] = (g.get("facebook_cache") or {}).get("currency") or owner or g.get("ad_account_currency")
    return out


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
    currencies = await _display_currencies(db, user_id, group_ids)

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
                     "status": r.get("status"), "currency": currencies.get(gid),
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
        "answer_line": _ad_answer_line(rows, counts, start, end),
        "bucket_line": _bucket_line(counts, rows),
        "bucket_lists": bucket_lists,
        "ads": shown, "ads_with_spend": len(rows), "shown": len(shown), "sorted_by": "spend",
        "counts": {k: v for k, v in counts.items() if v}, "stopped_since_previous": stopped,
        "kill_candidates": (bucket_lists.get("Kill") or {}).get("ads", []),
        "scale_candidates": (bucket_lists.get("Scale") or {}).get("ads", []),
        "basis": (f"Each ad's window against the same number of days just before (previous_window). change pcts "
                  "are null when the earlier figure was 0; new = no spend before. signal: too_early = under "
                  f"{MIN_IMPRESSIONS_TO_JUDGE:,} impressions, or spend under {MIN_TARGET_MULTIPLE:g}x the client's "
                  f"target CPL, or a window under {MIN_DAYS_TO_JUDGE} days, or (to scale) under "
                  f"{MIN_LEADS_TO_SCALE} leads or {MIN_SCALE_TARGET_MULTIPLE}x target spend (no verdict yet: never a "
                  f"pause, kill or scale candidate); kill_candidate = no leads, or CPL over {KILL_CPL_MULTIPLE:g}x "
                  "target; scale_candidate = CPL at or under target and not rising more than "
                  f"{SCALE_CPL_RISE_PCT}%; hold = in between; no_target = no CPL target or band to judge against. "
                  "target_cpl is the client's own target, else the top of its derived band (get_cpl_targets). "
                  "Counts cover every ad with spend in the window. `table` is the answer's table (one row per ad, "
                  "kill then scale: spend, impressions, leads and cpl are the window's own figures in the client's "
                  "currency, *_change the % changes), `answer_line` its bold first line and `bucket_line` its Act / Watch / Fine "
                  "lines, both word for word, and `bucket_lists` "
                  "the ads in each bucket: put an ad only under the bucket it is listed in; quote only these figures."),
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
            errors.append({"client": _client(g), "error": _short_error(e.message)})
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


PAYMENT_BALANCE_THRESHOLD = 250.0   # account currency; an unsettled balance past this is a payment problem


def account_flags(acc: dict, cur) -> tuple[dict, list[dict]]:
    flags = []
    status = mb.ACCOUNT_STATUS.get(acc.get("account_status"), str(acc.get("account_status")))
    reason = mb.DISABLE_REASON.get(acc.get("disable_reason"), str(acc.get("disable_reason")))
    balance = mb.to_major(acc.get("balance"), cur)
    # An unsettled balance under the threshold is the ordinary balance due that Meta bills at its threshold
    # (QA3 W8: Aura's £55.40 was a "payment problem"); only a failed payment (grace period), a disabled account or
    # an unsettled balance past the threshold is one.
    ordinary_balance = status in ("UNSETTLED", "PENDING_SETTLEMENT") and (balance or 0) < PAYMENT_BALANCE_THRESHOLD
    if status not in ("ACTIVE", "ANY_ACTIVE") and not ordinary_balance and status != "IN_GRACE_PERIOD":
        # Plain words, never Meta's codes (QA4 D8: health showed "IN_GRACE_PERIOD"); the grace period has its own
        # payment flag below.
        flags.append({"severity": "critical", "issue": f"Account is {status_words(status)}"
                      + (f" ({reason_words(reason)})" if acc.get("disable_reason") not in (None, 0) else "")})
    cap, spent = mb.to_major(acc.get("spend_cap"), cur), mb.to_major(acc.get("amount_spent"), cur)
    cap_used = None
    if cap:
        cap_used = round(100 * (spent or 0) / cap, 1)
        if cap_used >= 100:
            flags.append({"severity": "critical", "issue": f"Spend cap reached ({_money_text(spent or 0, cur)} of "
                                                           f"{_money_text(cap, cur)}): delivery stopped"})
        elif cap_used >= 85:
            flags.append({"severity": "warning", "issue": f"Spend cap {cap_used:.0f}% used ({_money_text(spent or 0, cur)} "
                                                          f"of {_money_text(cap, cur)})"})
    funding = acc.get("funding_source_details") or {}
    ftype = mb.FUNDING_TYPE.get(funding.get("type"), funding.get("type")) if funding else None
    if not funding or ftype in ("UNSET", "FS_NULL"):
        flags.append({"severity": "warning", "issue": "No payment method readable on the account"})
    if status == "IN_GRACE_PERIOD":
        # Money with its currency (QA5 A6: "balance due 57.88" had no £).
        flags.append({"severity": "critical", "issue": f"Payment failed: payment in grace period, balance due "
                                                       f"{_money_text(balance or 0, cur)}"})
    elif status == "DISABLED" and acc.get("disable_reason") == 3:
        flags.append({"severity": "critical", "issue": "Payment problem: account disabled for a payment risk"})
    elif status in ("UNSETTLED", "PENDING_SETTLEMENT") and not ordinary_balance:
        flags.append({"severity": "critical", "issue": f"Payment problem: unsettled balance {_money_text(balance or 0, cur)}, "
                                                       f"past the {_money_text(PAYMENT_BALANCE_THRESHOLD, cur)} threshold"})
    if ordinary_balance and status != "ACTIVE":
        status_note = (f"balance due {_money_text(balance or 0, cur)}, billed at the account's threshold: not a "
                       "payment problem")
    else:
        status_note = None
    summary = {"status": status_words(status), "status_code": status, **({"status_note": status_note} if status_note else {}),
               "disable_reason": reason_words(reason) if acc.get("disable_reason") not in (None, 0) else None, "spend_cap": cap, "amount_spent_vs_cap": spent if cap else None,
               "spend_cap_used_pct": cap_used, "balance_due": balance, "prepaid": acc.get("is_prepay_account"),
               "funding": funding.get("display_string") if funding else None, "funding_type": ftype,
               "timezone": acc.get("timezone_name")}
    return summary, flags


STATUS_WORDS = {"ACTIVE": "active", "ANY_ACTIVE": "active", "DISABLED": "disabled", "UNSETTLED": "unsettled (balance due)",
                "PENDING_RISK_REVIEW": "under Meta's risk review", "PENDING_SETTLEMENT": "waiting for a payment to settle",
                "IN_GRACE_PERIOD": "payment in grace period", "PENDING_CLOSURE": "closing", "CLOSED": "closed",
                "ANY_CLOSED": "closed"}
REASON_WORDS = {"ADS_INTEGRITY_POLICY": "ads integrity policy", "ADS_IP_REVIEW": "intellectual property review",
                "RISK_PAYMENT": "payment risk", "GRAY_ACCOUNT_SHUT_DOWN": "account shut down by Meta",
                "ADS_AFC_REVIEW": "ads review", "BUSINESS_INTEGRITY_RAR": "business integrity review",
                "PERMANENT_CLOSE": "permanently closed", "UNUSED_RESELLER_ACCOUNT": "unused reseller account",
                "UNUSED_ACCOUNT": "unused account", "UMBRELLA_AD_ACCOUNT": "umbrella ad account",
                "BUSINESS_MANAGER_INTEGRITY_POLICY": "Business Manager integrity policy",
                "MISREPRESENTED_AD_ACCOUNT": "misrepresented ad account",
                "AOAB_DESHARE_LEGAL_ENTITY": "legal entity unshared", "CTX_THREAD_REVIEW": "messaging review",
                "COMPROMISED_AD_ACCOUNT": "account compromised"}


def status_words(status) -> str:
    """Meta's account status in plain words ('payment in grace period'), never the code."""
    return STATUS_WORDS.get(str(status), str(status).replace("_", " ").lower())


def reason_words(reason) -> str:
    return REASON_WORDS.get(str(reason), str(reason).replace("_", " ").lower())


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


STALE_REFRESH_HOURS = 26
_ACCESS_ERRORS = ("#200", "(#10)", "code\":190", "auth/permission", "not grant", "expired", "reconnect")


def _short_error(text) -> str | None:
    if not text:
        return None
    t = str(text)
    if "NOT grant" in t or "#200" in t or "ads_read" in t or "ads_management" in t:
        return "Birdy lost permission to read ads on this ad account (the account owner removed access)"
    if "190" in t or "expired" in t.lower():
        return "Meta token for this ad account expired: reconnect Meta"
    return t[:140]


async def connection_health(db, user_id, group_ids=None) -> dict:
    """Per-client Meta connection from each client's own sync state (QA2 D5): the owner's login can be valid
    till January while four ad accounts have lost access. One row per client with an ad account, active or
    not: ok, no_access (the last refresh failed on permissions or a token error) or stale (no good refresh
    in STALE_REFRESH_HOURS). No Meta call."""
    q = {"user_id": user_id, "meta_ad_account_id": {"$nin": [None, ""]}}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    now = datetime.utcnow()
    rows = []
    async for g in db["client_groups"].find(q, {"_id": 0, "id": 1, "name": 1, "client_status": 1,
                                                 "meta_token_error": 1, "meta_token_error_at": 1,
                                                 "meta_refresh_status": 1, "meta_refresh_error": 1,
                                                 "last_meta_refresh": 1}):
        err = g.get("meta_refresh_error") if g.get("meta_refresh_status") in ("error", "failed") else None
        last = g.get("last_meta_refresh")
        last = last if isinstance(last, datetime) else None
        if g.get("meta_token_error") or (err and any(k in str(err) for k in _ACCESS_ERRORS)):
            state = "no_access"
        elif last is None or (now - last) > timedelta(hours=STALE_REFRESH_HOURS) or err:
            state = "stale"
        else:
            state = "ok"
        row = {"client": _client(g), "state": state, "active": g.get("client_status") != "Inactive",
               "last_refresh": last.isoformat(timespec="minutes") if last else None}
        if state != "ok":
            row["issue"] = _short_error(err) or ("No Meta refresh since " + row["last_refresh"] if last else
                                                 "Never refreshed")
            if g.get("meta_token_error_at"):
                row["since"] = str(g["meta_token_error_at"])[:16]
        rows.append(row)
    rows.sort(key=lambda r: ({"no_access": 0, "stale": 1, "ok": 2}[r["state"]], not r["active"],
                             (r["client"]["name"] or "").lower()))
    counts = {k: sum(1 for r in rows if r["state"] == k) for k in ("no_access", "stale", "ok")}
    return {"counts": counts, "clients": [r for r in rows if r["state"] != "ok"],
            "ok_clients": counts["ok"],
            "basis": ("Each client's own Meta sync: no_access = its last refresh failed on permissions or an "
                      "expired token, stale = no good refresh in the last day. Covers inactive clients too.")}


META_ACCESS_WORDS = "Meta connection expired, reconnect in Settings"


def access_line(connections: dict | None) -> str | None:
    """Every client Birdy can no longer read Meta for, named, in one line (QA5 A12: health named one client while
    other tools reported six): 'Meta connection expired, reconnect in Settings: Contoured Body Bedford; BBL
    Lanarkshire (paused); …'. None when every connection works."""
    rows = [r for r in (connections or {}).get("clients") or [] if r.get("state") == "no_access"]
    if not rows:
        return None
    names = [((r.get("client") or {}).get("name") if isinstance(r.get("client"), dict) else r.get("name"))
             for r in rows]
    shown = [f"{n} (paused)" if r.get("active") is False else n for n, r in zip(names, rows) if n]
    return f"{META_ACCESS_WORDS}: {'; '.join(shown)}."


async def meta_access_line(db, user_id, group_ids=None) -> str | None:
    """access_line from each client's own sync state: the one source every tool names these clients from."""
    try:
        return access_line(await connection_health(db, user_id, group_ids))
    except Exception:
        return None


def health_lines(connections: dict, clients: list, errors: list, token_flags: list) -> dict:
    """The health check's answer, ready to copy (QA3 G1: it had no bold answer line and no Act / Watch / Fine
    groups). One verdict a client: act = Meta access lost or a critical flag (account disabled, spend cap
    reached, a payment problem), watch = a stale sync, a warning flag or an account Birdy could not read,
    fine = the rest. {answer_line, bucket_line, health_buckets}."""
    verdict: dict = {}   # name -> (rank, issue)

    def put(name, rank, issue):
        if not name:
            return
        if name not in verdict or rank < verdict[name][0]:
            verdict[name] = (rank, issue)

    for c in clients:
        name = (c.get("client") or {}).get("name")
        crit = [f["issue"] for f in c.get("flags") or [] if f.get("severity") == "critical"]
        warn = [f["issue"] for f in c.get("flags") or [] if f.get("severity") == "warning"]
        put(name, 0 if crit else 1 if warn else 2, (crit or warn or [None])[0])
    for e in errors or []:
        put((e.get("client") or {}).get("name"), 1, e.get("error"))
    for r in (connections or {}).get("clients") or []:
        if r.get("active") is False:
            continue    # an inactive client's old login is not something to act on this week
        name = (r.get("client") or {}).get("name")
        put(name, 0 if r.get("state") == "no_access" else 1, r.get("issue"))
    groups = {k: sorted(((n, i) for n, (rank, i) in verdict.items() if rank == k), key=lambda x: x[0].lower())
              for k in (0, 1, 2)}

    def named(items, n=2, with_issue=True):
        return ", ".join(f"{name} ({issue})" if with_issue and issue else name for name, issue in items[:n])

    def line(label, items, with_issue=True):
        return f"{label} · {len(items)}" + (f" — {named(items, with_issue=with_issue)}" if items else "")

    act, watch, fine = groups[0], groups[1], groups[2]
    login = "; ".join(f["issue"] for f in token_flags or [])
    if act:
        answer = (f"**{len(act)} client{'s need' if len(act) != 1 else ' needs'} action:** "
                  + "; ".join(f"{n} ({i})" if i else n for n, i in act[:3]) + ("; …" if len(act) > 3 else "") + ".")
    elif watch:
        answer = (f"**No account needs action now;** {len(watch)} to watch: "
                  + "; ".join(f"{n} ({i})" if i else n for n, i in watch[:2]) + ".")
    else:
        answer = f"**All {len(fine)} ad accounts are healthy.**"
    if login:
        answer += f" Your own Meta login: {login}."
    return {"answer_line": answer,
            "bucket_line": "\n".join([line("Act", act), line("Watch", watch), line("Fine", fine, with_issue=False)]),
            "health_buckets": {"act": [n for n, _ in act], "watch": [n for n, _ in watch], "fine": len(fine)}}


HEALTH_CONCURRENCY = 6
HEALTH_ROWS_PER_CLIENT = 5   # ads / ad sets listed per client; the counts are in the flags


async def _health_one(g: dict, token: str) -> tuple[dict | None, list[dict]]:
    """(client row, errors) for one client's ad account, live from Meta."""
    errors = []
    cur = g.get("currency")
    try:
        acc = await mb.graph_get(g["act"], {"fields": _ACCOUNT_FIELDS}, token)
    except mb.MetaError as e:
        return None, [{"client": _client(g), "error": _short_error(e.message)}]
    cur = acc.get("currency") or cur
    summary, flags = account_flags(acc, cur)
    ads, adsets = [], []
    try:
        from ai.tools.creative_tools import _issues, _learning
        for a in await mb.graph_list(f"{g['act']}/ads", {
                "fields": "id,name,effective_status,ad_review_feedback,issues_info,adset_id",
                **mb.filtering(mb.campaign_scope(g), ("effective_status", "IN", _BAD_AD_STATUSES))}, token):
            ads.append({"id": a.get("id"), "name": a.get("name"), "status": a.get("effective_status"),
                        "review_feedback": _review(a.get("ad_review_feedback")), "issues": _issues(a.get("issues_info"))})
        for st in await mb.graph_list(f"{g['act']}/adsets", {
                "fields": "id,name,effective_status,issues_info,learning_stage_info",
                **mb.filtering(mb.campaign_scope(g), ("effective_status", "IN", ["ACTIVE", "WITH_ISSUES"]))}, token):
            learning, issues = _learning(st.get("learning_stage_info")), _issues(st.get("issues_info"))
            if issues or (learning or {}).get("learning_limited"):
                adsets.append({"id": st.get("id"), "name": st.get("name"), "status": st.get("effective_status"),
                               "learning": learning, "issues": issues})
    except mb.MetaError as e:
        errors.append({"client": _client(g), "error": f"ads / ad sets: {_short_error(e.message)}"})
    rejected = [a for a in ads if a["status"] == "DISAPPROVED"]
    if rejected:
        flags.append({"severity": "warning", "issue": f"{len(rejected)} ad(s) rejected in review"})
    if any(a["status"] == "WITH_ISSUES" for a in ads):
        flags.append({"severity": "warning", "issue": "Ads with delivery issues"})
    if any(x["issues"] for x in adsets):
        flags.append({"severity": "warning", "issue": f"{sum(1 for x in adsets if x['issues'])} ad set(s) with delivery issues"})
    limited = sum(1 for x in adsets if (x["learning"] or {}).get("learning_limited"))
    if limited:
        flags.append({"severity": "info", "issue": f"{limited} ad set(s) Learning Limited"})
    return {"client": _client(g), "ad_account_id": g["act"], "currency": cur, "account": summary,
            "flags": flags, "ads_needing_attention": ads[:HEALTH_ROWS_PER_CLIENT],
            "adsets_with_issues": adsets[:HEALTH_ROWS_PER_CLIENT],
            **({"more_ads": len(ads) - HEALTH_ROWS_PER_CLIENT} if len(ads) > HEALTH_ROWS_PER_CLIENT else {}),
            **({"more_adsets": len(adsets) - HEALTH_ROWS_PER_CLIENT} if len(adsets) > HEALTH_ROWS_PER_CLIENT else {}),
            "healthy": not any(f["severity"] in ("critical", "warning") for f in flags)}, errors


def _fit_health(out: dict) -> dict:
    """Inside the chat's result budget (QA3 W15: 33 clients' full rows were cut to about 9, so "Fine · 1").
    Healthy clients are names only in `fine`; past the budget the flagged rows lose their ad lists, then their
    account details, never a client."""
    import json
    from ai.config import MAX_RESULT_CHARS
    budget = MAX_RESULT_CHARS - 500
    size = lambda: len(json.dumps(out, default=str))  # noqa: E731
    for drop in (("ads_needing_attention", "adsets_with_issues"), ("account",)):
        if size() <= budget:
            break
        for c in out["clients"]:
            for k in drop:
                c.pop(k, None)
        out["rows_shortened"] = True
    if size() > budget:
        # One line per client: name, id and its issues.
        out["clients"] = [{"name": c["client"]["name"], "id": c["client"]["id"],
                           "worst": next((sv for sv in ("critical", "warning", "info")
                                          if any(f["severity"] == sv for f in c["flags"])), None),
                           "issues": [f["issue"] for f in c["flags"]]} for c in out["clients"]]
        out["rows_shortened"] = "one line per client: pass group_ids for a client's ads and ad sets"
    conn = out.get("connections")
    if size() > budget and isinstance(conn, dict) and conn.get("clients"):
        # Connection rows to name and state; every one stays.
        conn["clients"] = [{"name": (r.get("client") or {}).get("name") if isinstance(r.get("client"), dict)
                            else r.get("name") or r.get("client"), "state": r.get("state")} for r in conn["clients"]]
    return out


async def get_account_health(db, user_id, mongo_client=None, group_ids=None, **_):
    """Every active client's ad account (or the clients named), live from Meta, read a few at a time."""
    import asyncio
    connections = await connection_health(db, user_id, group_ids)
    groups = await mb.client_accounts(db, user_id, group_ids)
    if not groups:
        return _fail("No client with a Meta ad account matches.", connections=connections)
    mongo_client = mongo_client or db.client
    try:
        token = await mb.token_for(mongo_client, user_id)
    except mb.MetaError as e:
        return _fail(e.message, token={"valid": False}, connections=connections)
    tok = await _token_state(mongo_client, user_id, token)
    token_flags = []
    if tok["valid"] is False:
        token_flags.append({"severity": "critical", "issue": "Meta connection is invalid: reconnect Meta"})
    elif tok["days_left"] is not None and tok["days_left"] <= 7:
        token_flags.append({"severity": "warning", "issue": f"Meta connection expires in {max(tok['days_left'], 0)} days"})
    gate = asyncio.Semaphore(HEALTH_CONCURRENCY)

    async def one(g):
        async with gate:
            return await _health_one(g, token)
    results = await asyncio.gather(*(one(g) for g in groups))
    rows = [r for r, _ in results if r is not None]
    errors = [e for _, errs in results for e in errs]
    rows.sort(key=lambda c: (c["healthy"], -len(c["flags"])))
    flagged = [c for c in rows if not c["healthy"]]
    fine = [c for c in rows if c["healthy"]]
    checked = {"clients": len(groups), "read": len(rows), "unreadable": len(groups) - len(rows),
               "with_issues": len(flagged), "fine": len(fine)}
    out = {"ok": True, "checked_at": mb.now_iso(),
           # The answer's bold first line and its Act / Watch / Fine lines over every client read: copy them
           # word for word (QA3 G1).
           **health_lines(connections, rows, errors, token_flags),
           "checked": checked,
           "checked_line": (f"Checked {len(groups)} {'named' if group_ids else 'active'} clients' ad accounts: "
                            f"{len(flagged)} with issues, {len(fine)} fine"
                            + (f", {checked['unreadable']} unreadable (see errors)" if checked["unreadable"] else "")
                            + "."),
           "connections": connections,
           **({"meta_access_line": line} if (line := access_line(connections)) else {}),
           "owner_login": {**tok, "flags": token_flags,
                           "note": ("The owner's own Meta login only. Whether Birdy can still read each client's "
                                    "ad account is in connections: never say every client is connected from "
                                    "this alone.")},
           "clients": flagged,
           "fine": [{**c["client"], **({"info": [f["issue"] for f in c["flags"]]} if c["flags"] else {})}
                    for c in fine],
           "errors": errors,
           "basis": ("Live from Meta, every active client (or the clients named): account status and disable "
                     "reason, spend cap used, payment method, ads in review / rejected / with issues (with Meta's "
                     "review feedback), ad sets with delivery issues or Learning Limited. clients: the ones with "
                     "issues; fine: the healthy ones, by name. connections: each client's own sync state.")}
    return _fit_health(out)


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
        return {}, [{"error": f"spend: {_short_error(e.message)}"}]
    spend, errors = {}, []
    for g in groups:
        try:
            for r in await mb.graph_list(f"{g['act']}/insights", {
                    "level": level, "fields": f"{ids_field},spend", **_time_range(start, end),
                    **mb.filtering(mb.campaign_scope(g))}, token, max_pages=10):
                if r.get(ids_field):
                    spend[r[ids_field]] = spend.get(r[ids_field], 0.0) + mb.num(r.get("spend"))
        except mb.MetaError as e:
            errors.append({"client": _client(g), "error": f"spend: {_short_error(e.message)}"})
    return spend, errors


async def lead_states(db, user_id, leads: list[dict]) -> tuple[list[dict], dict | None, dict | None]:
    """Each lead's CRM and call state now, in the order given: {in_crm, called, connected, booked, showed, won,
    closed, revenue}, plus the booked and closed definitions from Sales Coach's setup. Shared by
    get_lead_quality_by_ad and the full funnel (services/full_funnel.py)."""
    from ai.team import setup as team_setup
    settings = await team_setup.sales_coach_settings(db, user_id)
    defs = settings.get("outcomes") or {}
    booked_def, closed_def = defs.get("booked"), defs.get("closed")
    contacts = await _contacts(db, user_id, [l["ghl_contact_id"] for l in leads if l.get("ghl_contact_id")])
    stages = await _stage_names(db, user_id)
    calls = await _calls_by_key(db, user_id, {k for l in leads for k in l.get("match_keys") or []})
    out = []
    for l in leads:
        c = contacts.get(l.get("ghl_contact_id")) or {}
        tags = c.get("tags") or l.get("ghl_tags") or []
        opps = [o for o in c.get("opportunities") or [] if isinstance(o, dict)]
        stage_ids = [o.get("pipelineStageId") or o.get("pipeline_stage_id") for o in opps]
        n_calls = n_conn = 0
        for k in l.get("match_keys") or []:
            if k in calls:
                n_calls, n_conn = calls[k]
                break
        booked = _matches(booked_def, tags, stage_ids)
        if booked is None:   # no definition: an appointment-like stage or tag
            booked = any("book" in _norm(stages.get(s)) or "appoint" in _norm(stages.get(s)) for s in stage_ids) \
                or any("book" in _norm(t) or "appoint" in _norm(t) for t in tags)
        status = l.get("ghl_opportunity_status") or ""
        closed = _matches(closed_def, tags, stage_ids)
        out.append({
            "in_crm": bool(l.get("ghl_matched")), "called": bool(n_calls), "connected": bool(n_conn),
            "booked": bool(booked),
            "showed": any(_is_showed(stages.get(s)) for s in stage_ids) or any(_is_showed(t) for t in tags),
            "won": status == "won", "closed": bool(closed if closed is not None else status == "won"),
            "revenue": mb.num(l.get("ghl_opportunity_value")) if status == "won" else 0.0,
        })
    return out, booked_def, closed_def


async def get_lead_quality_by_ad(db, user_id, mongo_client=None, level="ad", group_ids=None, start_date=None,
                                 end_date=None, limit=15, **_):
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
    states, booked_def, closed_def = await lead_states(db, user_id, leads)
    id_field, name_field = _LQ_LEVELS[level]
    buckets: dict[str, dict] = {}
    for l, st in zip(leads, states):
        key = l.get(id_field)
        if not key:
            continue
        b = buckets.setdefault(key, {"id": key, "name": l.get(name_field) or key, "client": l.get("group_name"),
                                     "leads": 0, "in_crm": 0, "called": 0, "connected": 0, "booked": 0,
                                     "showed": 0, "won": 0, "closed": 0, "revenue": 0.0})
        b["leads"] += 1
        for k in ("in_crm", "called", "connected", "booked", "showed", "won", "closed"):
            b[k] += 1 if st[k] else 0
        b["revenue"] += st["revenue"]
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


# ── QA4 D6: top N ads by a metric, across every client ──────────────────────

TOP_METRICS = {"spend": "Spend", "leads": "Leads", "cpl": "CPL", "ctr": "CTR", "cpm": "CPM",
               "impressions": "Impressions", "clicks": "Clicks"}
LOWEST_FIRST = ("cpl", "cpm")      # cheaper is better: the "top" ads are the lowest
TOP_MIN_SPEND_FOR_COST = 20.0      # a CPL or CPM on less spend than this means nothing
MAX_TOP_ADS = 25


def _top_value(t: dict, metric: str):
    return t.get("leads") if metric == "leads" else t.get(metric)


def _metric_text(v, metric: str, cur) -> str:
    if v is None:
        return "—"
    if metric in ("spend", "cpl", "cpm"):
        return _money_text(v, cur)
    if metric == "ctr":
        return f"{v:.2f}%"
    return f"{int(v):,}"


async def get_top_ads(db, user_id, metric="spend", limit=5, group_ids=None, start_date=None, end_date=None,
                      min_spend=None, **_):
    """The top N ads by one metric across every client (QA4 D6: "top 5 ads by spend" was answered from the
    kill / scale candidates only, so Palm Peach's £99.93 ad was missing). Every ad with spend in the window is
    ranked: spend, leads, ctr, impressions and clicks highest first; cpl and cpm lowest first, among ads with at
    least min_spend (and, for cpl, a lead). Returns the rows, a ready `table` and `answer_line`, and the window."""
    from ai.tools import period_windows as pw
    from ai.tools import window_check as wc
    metric = str(metric or "spend").strip().lower()
    metric = {"cost_per_lead": "cpl", "results": "leads", "amount_spent": "spend"}.get(metric, metric)
    if metric not in TOP_METRICS:
        return _fail(f"metric must be one of {', '.join(TOP_METRICS)}")
    try:
        limit = max(1, min(int(limit or 5), MAX_TOP_ADS))
    except (TypeError, ValueError):
        limit = 5
    if not start_date and not end_date:
        start, end = wc.preset_dates("last_7d")
    else:
        start, end, err = window(start_date, end_date, default_days=7)
        if err:
            return _fail(err)
    rows, served, errors = await pw.ad_rows(db, user_id, start, end, group_ids)
    if rows is None:
        return _fail("; ".join(errors) or "Could not read the ads.")
    currencies = await _display_currencies(db, user_id, group_ids)
    ads = []
    for r in rows.values():
        t = pw.totals(r)
        if not t or (t["spend"] <= 0 and t["impressions"] <= 0):
            continue
        ads.append({"ad": r.get("name") or r.get("id"), "ad_id": r.get("id"), "client": r.get("client_group_name"),
                    "client_group_id": r.get("client_group_id"), "status": r.get("status") or r.get("effective_status"),
                    "currency": currencies.get(r.get("client_group_id")),
                    **{k: t[k] for k in ("spend", "leads", "cpl", "ctr", "cpm", "impressions", "clicks")}})
    floor = None
    if metric in LOWEST_FIRST:
        floor = TOP_MIN_SPEND_FOR_COST if min_spend is None else float(min_spend)
        pool = [a for a in ads if a["spend"] >= floor and _top_value(a, metric) is not None
                and (metric != "cpl" or a["leads"])]
        pool.sort(key=lambda a: (_top_value(a, metric), -a["spend"]))
    else:
        pool = [a for a in ads if min_spend is None or a["spend"] >= float(min_spend)]
        pool.sort(key=lambda a: (-(_top_value(a, metric) or 0), -a["spend"]))
    top = pool[:limit]
    for i, a in enumerate(top, 1):
        a["rank"] = i
        a["spend_text"] = _money_text(a["spend"], a["currency"])
        a["cpl_text"] = _money_text(a["cpl"], a["currency"]) if a["cpl"] is not None else None
        a["value_text"] = _metric_text(_top_value(a, metric), metric, a["currency"])
    label = TOP_METRICS[metric]
    span = wc.short_span(served.get("start") or start, served.get("end") or end) if served else wc.short_span(start, end)
    extra = metric not in ("spend", "leads", "cpl")      # the ranked metric gets its own column only when needed
    lines = [f"| # | Ad · client | {label + ' | ' if extra else ''}Spend | Leads | CPL |",
             "|---|---|---|---|---|" + ("---|" if extra else "")]
    for a in top:
        lines.append(f"| {a['rank']} | {a['ad']} · {a['client']} | {a['value_text'] + ' | ' if extra else ''}"
                     f"{a['spend_text']} | {int(a['leads'])} | {a['cpl_text'] or '—'} |")
    order = "lowest first" if metric in LOWEST_FIRST else "highest first"
    if top:
        answer = (f"**Top {len(top)} ads by {label} ({span}):** "
                  + "; ".join(f"{a['ad']} · {a['client']} ({a['value_text']})" for a in top[:3])
                  + ("; …" if len(top) > 3 else "") + ".")
    else:
        answer = f"**No ad had spend in {span}.**"
    out = {"metric": metric, "order": order, "window": served or {"start": start, "end": end},
           "window_text": wc.window_text(start, end), "ads": top, "ranked_ads": len(pool), "ads_with_spend": len(ads),
           "clients": len({a["client_group_id"] for a in ads}), "table": "\n".join(lines), "answer_line": answer,
           "basis": (f"Every ad with spend in the window, across {'the clients asked for' if group_ids else 'every client'}"
                     f", ranked by {metric} {order}"
                     + (f" among ads with at least {floor:g} spend" + (" and a lead" if metric == "cpl" else "")
                        if floor is not None else "")
                     + ". leads = Meta's results. Copy answer_line and table; these are one window's levels, "
                       "not changes.")}
    if len({a["currency"] for a in ads if a["currency"]}) > 1:
        out["currency_note"] = "Ads spend in more than one currency: each row's money is in its own client's currency."
    if errors:
        out["errors"] = errors
    return out


# ── registration ─────────────────────────────────────────────────────────────

READ_TOOLS = ("get_budget_pacing", "get_budgets", "get_ad_daily_series", "get_ad_changes", "get_top_ads", "get_breakdowns",
              "get_account_health",
              "get_lead_quality_by_ad", "get_cpl_targets")
APPLY_TOOL = "apply_meta_change"


def register_buyer_tools(reg=registry):
    from ai.tools.buyer_apply import apply_meta_change
    reg.register("get_budget_pacing",
                 "This month's budget pacing per client: month-to-date spend against the client's monthly budget "
                 "(monthly_spend target) next to how far through the month we are, with projected month-end spend "
                 "and the day the budget runs out. With no monthly target the budget is this month at the active "
                 "Meta daily budgets (CBO campaign + ABO ad set budgets; budget_source says which). One short row per "
                 "client (first 20 listed, summary counts all).",
                 {"type": "object", "properties": {"group_ids": GROUP_IDS}}, get_budget_pacing)
    reg.register("get_budgets",
                 "Live budgets from Meta. level campaign: each campaign's CBO/ABO, daily or lifetime budget, budget "
                 "remaining, spend cap and bid strategy. level adset: each ad set's budget (or its campaign's when "
                 "CBO), bid strategy and amount, optimization goal, learning phase (LEARNING / SUCCESS / FAIL = "
                 "Learning Limited) and delivery issues. Every row has its own spend, impressions and leads for the "
                 "window (default the last 7 full days), CBO ad sets included. Active only unless include_paused.",
                 {"type": "object", "properties": {
                     "level": {"type": "string", "enum": ["campaign", "adset"], "description": "Default adset"},
                     "group_ids": GROUP_IDS,
                     "include_paused": {"type": "boolean", "description": "Also paused ones. Default false."},
                     **DATES}},
                 dated(get_budgets))
    reg.register("get_ad_daily_series",
                 "Ad-level daily series from Meta for creative fatigue: per ad per day spend, leads, CPL, CTR and "
                 "frequency, plus lifetime frequency, creative age in days and a fatigue score (0-100) from CTR "
                 "falling, CPL rising, frequency and age. Biggest spenders first. Use for 'which ads are fatiguing', "
                 "'is this ad's CPL rising', 'per-ad trend'. Default the last 14 full days.",
                 {"type": "object", "properties": {
                     "group_ids": GROUP_IDS, **DATES,
                     "ad_ids": {"type": "array", "items": {"type": "string"}, "description": "Only these ads."},
                     "limit": {"type": "integer", "description": "Ads per client, max 15. Default 10."}}},
                 dated(get_ad_daily_series))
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
                 dated(get_ad_changes))
    reg.register("get_top_ads",
                 "The top N ads by one metric across every client (or the clients in group_ids): spend, leads, "
                 "ctr, impressions or clicks highest first; cpl or cpm lowest first among ads with at least "
                 "min_spend (default 20) and, for cpl, a lead. Every ad with spend in the window is ranked, not "
                 "only kill / scale candidates. Returns ads (rank, ad, client, value_text, spend, leads, cpl), a "
                 "ready `table` and `answer_line` to copy, and the window. Use for 'top 5 ads by spend', 'best ads "
                 "by CPL', 'which ads got the most leads'. Default the last 7 full days.",
                 {"type": "object", "properties": {
                     "metric": {"type": "string", "enum": list(TOP_METRICS), "description": "Default spend"},
                     "limit": {"type": "integer", "description": f"How many ads, 1 to {MAX_TOP_ADS}. Default 5."},
                     "min_spend": {"type": "number", "description": "Leave out ads below this spend."},
                     "group_ids": GROUP_IDS, **DATES}},
                 dated(get_top_ads))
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
                 dated(get_breakdowns))
    reg.register("get_account_health",
                 "Ad account health and delivery diagnostics, live from Meta: account status and disable reason, "
                 "spend cap used, payment method and balance due, ads rejected / in review / with issues (with "
                 "Meta's review feedback), and ad sets with delivery issues or Learning Limited. connections gives "
                 "every client's own Meta connection (ok / no_access / stale, from its last sync, inactive clients "
                 "included); owner_login is only the owner's own login. Use for 'why is nothing spending', 'any "
                 "rejected ads', 'account problems', 'are all accounts connected'.",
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
                 dated(get_lead_quality_by_ad))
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
