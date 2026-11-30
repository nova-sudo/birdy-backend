"""
ai/suggestions/call_findings.py
-------------------------------
Sales Coach's daily call check: deterministic findings about the call centre, written into ai_suggestions
through the same store the Media Buyer's suggestions use, so they show in Sales Coach's Suggestions tab
(platform "Calls" is what the frontend's section filter reads as a calls suggestion) and reach Slack the
same way. Flag-only: nothing here acts on anything.

Per client (active, with a call centre), from the cached rows the dashboard draws:
  volume_collapse   calls in the last 7 full days down CALL_DROP_PCT% or more on the 7 before
  low_reach         under REACH_PCT% of the last 7 days' new leads got a call (cohort funnel)
  slow_speed        median first-touch speed to lead over the owner's target (Sales Coach's setup)
Per rep (account-wide, Hot Prospector's Members store, no live call):
  rep_answer_drop   answer rate down ANSWER_DROP_PTS points or more on the 7 days before
  rep_talk_drop     talk time down TALK_DROP_PCT% or more on the 7 days before
Plus every active call alert the owner set in chat (ai/tools/coach_tools.create_call_alert).

Each finding has a stable dedup key (rule + client or rep), so a pass refreshes yesterday's item instead of
adding a new one, and close_stale_open resolves what the pass no longer reproduces.
"""

from __future__ import annotations

import hashlib
from core.constants import agency_today
import logging
import time
from datetime import date, timedelta

from ai.suggestions import store
from ai.suggestions.contracts import SEVERITY_HIGH, SEVERITY_MEDIUM, Evidence, Finding, Stat

logger = logging.getLogger(__name__)

AGENT = "sales_coach:call_check"
WINDOW = "daily"
PLATFORM = "Calls"
AGENCY_ID, AGENCY_NAME = "", "All clients"

CALL_DROP_PCT, CALL_DROP_MIN_BEFORE = 50, 20
REACH_PCT, REACH_MIN_LEADS = 50, 10
ANSWER_DROP_PTS, ANSWER_MIN_CALLS = 10, 50
TALK_DROP_PCT, TALK_MIN_BEFORE = 40, 60
SPEED_MIN_LEADS = 5


def _key(*parts) -> str:
    return "sug_" + hashlib.sha1("|".join([AGENT, *map(str, parts)]).encode()).hexdigest()[:20]


def _finding(rule, gid, name, severity, title, description, stats, raw, key_part) -> Finding:
    return Finding(agent=AGENT, client_group_id=gid, client_name=name, severity=severity, title=title,
                   description=description, evidence=Evidence(window=WINDOW, stats=stats, raw=raw),
                   platform=PLATFORM, icon="phone", rule_id=rule, dedup_key=_key(rule, key_part))


def _sum(rows, since: str, until: str, key: str) -> float:
    return sum((r.get(key) or 0) for r in rows if isinstance(r, dict) and since <= (r.get("date") or "") <= until)


def _weeks(today: date) -> tuple[tuple[str, str], tuple[str, str]]:
    last = ((today - timedelta(days=7)).isoformat(), (today - timedelta(days=1)).isoformat())
    before = ((today - timedelta(days=14)).isoformat(), (today - timedelta(days=8)).isoformat())
    return last, before


def _pct_drop(now, before):
    return round((before - now) / before * 100, 1) if before else None


# ── per client ────────────────────────────────────────────────────────────────

def client_findings(group: dict, *, today: date, rules: list[dict]) -> list[Finding]:
    gid, name = group["id"], group.get("name") or "Client"
    rows = group.get("hp_daily_calls") or []
    (l_s, l_e), (b_s, b_e) = _weeks(today)
    calls_now, calls_before = _sum(rows, l_s, l_e, "calls"), _sum(rows, b_s, b_e, "calls")
    funnel = (group.get("ghl_funnel_cache") or {}).get("last_7d") or {}
    leads, called = int(funnel.get("leads") or 0), int(funnel.get("called") or 0)
    reach = round(called / leads * 100, 1) if leads else None
    out = []
    drop = _pct_drop(calls_now, calls_before)
    own = [r for r in rules if r.get("client_group_id") == gid]
    drop_limit = next((r["threshold"] for r in own if r["metric"] == "calls_drop_pct"), CALL_DROP_PCT)
    if calls_before >= CALL_DROP_MIN_BEFORE and drop is not None and drop >= drop_limit:
        out.append(_finding(
            "volume_collapse", gid, name, SEVERITY_HIGH if drop >= 75 else SEVERITY_MEDIUM,
            f"Calls down {drop:.0f}% for {name}",
            f"{int(calls_now)} calls in the last 7 days against {int(calls_before)} the week before. Check the "
            "dialler is running and the reps are on shift.",
            [Stat("Calls (7d)", str(int(calls_now)), bad=True), Stat("Week before", str(int(calls_before))),
             Stat("Change", f"-{drop:.0f}%", bad=True)],
            {"calls": calls_now, "calls_before": calls_before, "drop_pct": drop, "threshold": drop_limit}, gid))
    reach_limit = next((r["threshold"] for r in own if r["metric"] == "reach_pct"), REACH_PCT)
    if leads >= REACH_MIN_LEADS and reach is not None and reach < reach_limit:
        out.append(_finding(
            "low_reach", gid, name, SEVERITY_HIGH if reach < 25 else SEVERITY_MEDIUM,
            f"Only {reach:.0f}% of {name}'s new leads got a call",
            f"{called} of {leads} leads added in the last 7 days have been called; {leads - called} have not. "
            "Leads that are never called cannot book.",
            [Stat("Reach", f"{reach:.0f}%", bad=True), Stat("New leads", str(leads)),
             Stat("Not called", str(leads - called), bad=True)],
            {"leads": leads, "called": called, "reach_pct": reach, "threshold": reach_limit}, f"reach|{gid}"))
    for r in own:
        if r["metric"] == "calls" and calls_now < r["threshold"]:
            out.append(_finding(
                "call_alert", gid, name, SEVERITY_MEDIUM, f"{name}: {int(calls_now)} calls in 7 days",
                f"Below the {r['threshold']:g} you set.", [Stat("Calls (7d)", str(int(calls_now)), bad=True)],
                {"rule": r.get("_id"), "calls": calls_now}, f"rule|{r.get('_id')}"))
    return out


async def speed_finding(db, user_id: str, group: dict, target_minutes, *, today: date) -> Finding | None:
    if not target_minutes:
        return None
    from ai.team.sales_coach import _hm, _quantile, lead_speeds
    start = (today - timedelta(days=7)).isoformat()
    end = (today - timedelta(days=1)).isoformat()
    m = await lead_speeds(db, user_id, group, start, end)
    seconds, leads = m["seconds"], m["leads"]
    if len(seconds) < SPEED_MIN_LEADS:
        return None
    median = _quantile(seconds, 0.5) / 60
    if median <= target_minutes:
        return None
    name = group.get("name") or "Client"
    within = sum(1 for s in seconds if s <= target_minutes * 60)
    return _finding(
        "slow_speed", group["id"], name, SEVERITY_MEDIUM,
        f"{name}: new leads wait {_hm(median)} for a first call",
        f"The median time to the first call over the last 7 days is {_hm(median)} (n={len(seconds)} called of "
        f"{leads} new leads), against a target of {target_minutes} min. {within} of {leads} were called within it.",
        [Stat("Median", _hm(median), bad=True), Stat("Target", f"{target_minutes} min"),
         Stat("Called", f"{len(seconds)} of {leads}")],
        {"median_minutes": round(median, 1), "n": len(seconds), "leads": leads, "within_target": within,
         "target": target_minutes}, f"speed|{group['id']}")


# ── per rep ───────────────────────────────────────────────────────────────────

async def _rep_sums(db, user_id: str, since: str, until: str) -> dict:
    from services.hp_members import _num
    reps: dict = {}
    async for d in db["hotprospector_member_daily"].find(
            {"user_id": user_id, "date": {"$gte": since, "$lte": until}},
            {"agentName": 1, "agentId": 1, "metrics": 1}):
        m = d.get("metrics") or {}
        b = reps.setdefault(d.get("agentName") or str(d.get("agentId")), {"calls": 0.0, "answered": 0.0, "talk": 0.0})
        b["calls"] += _num(m.get("outboundCall")) + _num(m.get("inboundCall"))
        b["answered"] += _num(m.get("answered_calls"))
        b["talk"] += _num(m.get("talkMin"))
    return reps


async def rep_findings(db, user_id: str, *, today: date, rules: list[dict]) -> list[Finding]:
    (l_s, l_e), (b_s, b_e) = _weeks(today)
    now, before = await _rep_sums(db, user_id, l_s, l_e), await _rep_sums(db, user_id, b_s, b_e)
    out = []
    for rep, n in now.items():
        p = before.get(rep)
        own = [r for r in rules if (r.get("rep") or "").lower() == str(rep).lower()]
        rate = n["answered"] / n["calls"] * 100 if n["calls"] else None
        if p and n["calls"] >= ANSWER_MIN_CALLS and p["calls"] >= ANSWER_MIN_CALLS and rate is not None:
            p_rate = p["answered"] / p["calls"] * 100
            limit = next((r["threshold"] for r in own if r["metric"] == "answer_rate_drop_pts"), ANSWER_DROP_PTS)
            if p_rate - rate >= limit:
                out.append(_finding(
                    "rep_answer_drop", AGENCY_ID, AGENCY_NAME, SEVERITY_MEDIUM,
                    f"{rep}'s answer rate fell to {rate:.0f}%",
                    f"{rep} reached {rate:.0f}% of {int(n['calls'])} calls in the last 7 days, down from "
                    f"{p_rate:.0f}% the week before. Check call times and the numbers they dial from.",
                    [Stat("Answer rate", f"{rate:.0f}%", bad=True), Stat("Week before", f"{p_rate:.0f}%"),
                     Stat("Calls", str(int(n["calls"])))],
                    {"rep": rep, "rate": round(rate, 1), "rate_before": round(p_rate, 1)}, f"answer|{rep}"))
        if p and p["talk"] >= TALK_MIN_BEFORE:
            drop = _pct_drop(n["talk"], p["talk"])
            limit = next((r["threshold"] for r in own if r["metric"] == "talk_min_drop_pct"), TALK_DROP_PCT)
            if drop is not None and drop >= limit:
                out.append(_finding(
                    "rep_talk_drop", AGENCY_ID, AGENCY_NAME, SEVERITY_MEDIUM,
                    f"{rep}'s talk time down {drop:.0f}%",
                    f"{int(n['talk'])} minutes on the phone in the last 7 days against {int(p['talk'])} the week "
                    "before.",
                    [Stat("Talk (7d)", f"{int(n['talk'])} min", bad=True), Stat("Week before", f"{int(p['talk'])} min")],
                    {"rep": rep, "talk": n["talk"], "talk_before": p["talk"]}, f"talk|{rep}"))
        for r in own:
            if r["metric"] == "answer_rate" and rate is not None and rate < r["threshold"]:
                out.append(_finding(
                    "call_alert", AGENCY_ID, AGENCY_NAME, SEVERITY_MEDIUM, f"{rep}'s answer rate is {rate:.0f}%",
                    f"Below the {r['threshold']:g}% you set.", [Stat("Answer rate", f"{rate:.0f}%", bad=True)],
                    {"rule": r.get("_id"), "rate": round(rate, 1)}, f"rule|{r.get('_id')}"))
    return out


# ── the pass ──────────────────────────────────────────────────────────────────

async def run_for_user(db, user_id: str, *, today: date | None = None, notify: bool = True) -> dict:
    today = today or agency_today()
    from ai.team import setup as team_setup
    from ai.tools.coach_tools import CALL_ALERTS, call_centre_groups
    rules = await db[CALL_ALERTS].find({"user_id": user_id, "active": True}).to_list(200)
    settings = await team_setup.sales_coach_settings(db, user_id)
    target = settings.get("speed_minutes")
    groups = await call_centre_groups(db, user_id)
    full = {g["id"]: g async for g in db["client_groups"].find(
        {"user_id": user_id, "id": {"$in": [g["id"] for g in groups]}},
        {"_id": 0, "id": 1, "name": 1, "ghl_location_id": 1, "hp_daily_calls": 1, "ghl_funnel_cache.last_7d": 1})}
    findings: list[Finding] = []
    for g in groups:
        doc = full.get(g["id"]) or g
        if not doc.get("hp_daily_calls"):
            continue
        findings += client_findings(doc, today=today, rules=rules)
        own_target = next((r["threshold"] for r in rules if r.get("client_group_id") == g["id"]
                           and r["metric"] == "speed_to_lead_minutes"), target)
        f = await speed_finding(db, user_id, doc, own_target, today=today)
        if f:
            findings.append(f)
    findings += await rep_findings(db, user_id, today=today, rules=rules)

    keep, created_docs = set(), []
    for f in findings:
        doc, created, _changed = await store.upsert_finding(db, user_id, f)
        if doc is None:
            continue
        keep.add(doc["_id"])
        if created:
            created_docs.append(doc)
            await store.log_activity(db, user_id, actor=store.ACTOR_BIRDY, kind=store.KIND_SUGGESTION_CREATED,
                                     title=f.title, client_name=f.client_name, client_group_id=f.client_group_id,
                                     ref_id=doc["_id"], window=WINDOW, label="Suggested by Sales Coach",
                                     rule_id=f.rule_id)
    resolved = await store.close_stale_open(db, user_id, AGENT, WINDOW, keep)
    if notify and created_docs:
        try:
            from services.slack_suggestion_notifier import post_new_suggestions
            await post_new_suggestions(db, user_id, created_docs)
        except Exception as e:
            logger.warning("call suggestions: Slack notify failed for %s: %s", user_id, e)
    return {"findings": len(findings), "created": len(created_docs), "resolved": resolved}


async def run_all_users(mongo_client, *, budget_seconds: float = 240.0) -> dict:
    from core.database import DB_NAME
    db = mongo_client[DB_NAME]
    started = time.monotonic()
    users = await db["client_groups"].distinct("user_id", {"hp_daily_calls.0": {"$exists": True}})
    totals = {"users": 0, "findings": 0, "created": 0, "resolved": 0}
    for user_id in users:
        if time.monotonic() - started > budget_seconds:
            totals["budget_hit"] = True
            break
        try:
            s = await run_for_user(db, user_id)
        except Exception as e:
            logger.error("call suggestions failed for %s: %s", user_id, e, exc_info=True)
            continue
        totals["users"] += 1
        for k in ("findings", "created", "resolved"):
            totals[k] += s[k]
    totals["elapsed_seconds"] = round(time.monotonic() - started, 2)
    return totals
