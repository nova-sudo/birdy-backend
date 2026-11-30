"""
ai/tools/coach_tools.py
-----------------------
Sales Coach's own tools beyond the call stats (QA brief 2026-11-29, S4, S12, S16-S20). Every read is from
Birdy's cached data; the only paid one is grade_calls, which needs the owner's choice of how many calls.

  get_rep_stats             per rep: calls, answered, answer rate, talk time, bookings, with a trend (S4)
  get_lead_reach            one client set, one "called" rule: new leads that got a call / new leads (S12)
  get_bookings_by_rep_and_ad   booked and closed (the owner's definitions) by last caller and by ad (S18)
  get_uncalled_leads        new leads nobody has called yet (S19)
  draft_follow_ups          follow-up messages for them, as a suggestion: never sent (S19)
  get_objection_patterns    objections across analysed and graded calls, with booking rate and quotes (S17)
  grade_calls / get_call_grades / get_call_rubric / set_call_rubric   the agency rubric (S16, S13)
  create_call_alert / list_call_alerts / delete_call_alert   thresholds the daily call check uses (S20)
"""

from __future__ import annotations

import hashlib
import logging
import re
import uuid
from datetime import date, datetime, timedelta

from ai.tools.date_args import DateArgError, describe, parse_window, previous_window, window_info
from core.constants import agency_today as _agency_today

logger = logging.getLogger(__name__)

NO_CALL_CENTRE = "none"


# ── shared helpers ────────────────────────────────────────────────────────────

def resolve_window(preset=None, start_date=None, end_date=None, default="last_7d") -> tuple[date | None, date | None]:
    """(start, end) inclusive, from explicit dates or a preset. (None, None) is all time. Raises DateArgError."""
    if start_date or end_date:
        return parse_window(start_date or end_date, end_date)
    from core.constants import META_CACHE_PRESETS, ghl_date_bounds
    from ai.tools import window_check as wc
    preset = preset or default
    if wc.canonical_preset(preset) in ("mtd", "this_month", "last_week", "this_week", "this_quarter"):
        # Worked out on the server, the same windows as every other tool (QA4 D1/D2).
        s, e = wc.preset_dates(preset)
        return date.fromisoformat(s), date.fromisoformat(e)
    if preset not in META_CACHE_PRESETS:
        raise DateArgError(f"Unknown preset {preset!r}. Use one of: {', '.join(META_CACHE_PRESETS)}, "
                           "or start_date/end_date.")
    s, e = ghl_date_bounds(preset)
    return (date.fromisoformat(s) if s else None), (date.fromisoformat(e) if e else None)


def _label(start, end) -> dict | str:
    return window_info(start, end) if start and end else "all time"


def _in(day, start: date | None, end: date | None) -> bool:
    if start is None and end is None:
        return True
    if not day:
        return False
    d = str(day)[:10]
    return (start is None or d >= start.isoformat()) and (end is None or d <= end.isoformat())


def _pct(n, d):
    return round(n / d * 100, 1) if d else None


async def call_centre_groups(db, user_id: str, group_ids=None) -> list[dict]:
    """The one client set every Sales Coach reach figure uses: active clients with a call centre (a call
    log provider other than none) and a CRM location. The Bird's Eye funnel, its list and the dashboard's reach
    should use the same set (frontend: lib/section-birds-eye callCentreGroups)."""
    q = {"user_id": user_id, "client_status": {"$ne": "Inactive"}, "ghl_location_id": {"$nin": [None, ""]}}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    rows = await db["client_groups"].find(q, {"_id": 0, "id": 1, "name": 1, "ghl_location_id": 1,
                                              "call_log_provider": 1}).to_list(None)
    return [g for g in rows if str(g.get("call_log_provider") or "").strip().lower() != NO_CALL_CENTRE]


async def _client_counts(db, user_id):
    from services.call_centre import client_counts_for
    return await client_counts_for(db, user_id)


async def crm_groups(db, user_id: str, group_ids=None) -> list[dict]:
    """Active clients with a CRM location, call centre or not: bookings and closes are CRM tags and stages, so
    a client with no dialler still has them (QA2 A13: Skin Beautiful was "not linked" though it has bookings)."""
    q = {"user_id": user_id, "client_status": {"$ne": "Inactive"}, "ghl_location_id": {"$nin": [None, ""]}}
    if group_ids:
        q["id"] = {"$in": list(group_ids)}
    return await db["client_groups"].find(q, {"_id": 0, "id": 1, "name": 1, "ghl_location_id": 1,
                                              "call_log_provider": 1}).to_list(None)


async def _ad_names(db, user_id: str, ads: list[dict]) -> None:
    """Fill a missing ad name, and a campaign given only as its id, from Birdy's Meta cache (QA2 A9: the
    answer showed "Ad with ID 52614925670197 in the campaign 52614925664397")."""
    ids = [a["ad_id"] for a in ads if a.get("ad_id") and (not a.get("ad_name") or str(a.get("campaign") or "").isdigit())]
    if not ids:
        return
    states = {d["ad_id"]: d async for d in db["meta_ad_state"].find(
        {"user_id": user_id, "ad_id": {"$in": ids}}, {"_id": 0, "ad_id": 1, "name": 1, "campaign_id": 1})}
    camp_ids = {str(a.get("campaign")) for a in ads if str(a.get("campaign") or "").isdigit()}
    camp_names = {}
    if camp_ids:
        async for g in db["client_groups"].find({"user_id": user_id}, {"_id": 0, "facebook_cache.presets": 1}):
            for bucket in ((g.get("facebook_cache") or {}).get("presets") or {}).values():
                for c in (bucket or {}).get("campaigns") or []:
                    if str(c.get("id")) in camp_ids and c.get("name"):
                        camp_names[str(c["id"])] = c["name"]
    for a in ads:
        st = states.get(a.get("ad_id")) or {}
        if not a.get("ad_name") and st.get("name"):
            a["ad_name"] = st["name"]
        camp = str(a.get("campaign") or "")
        if camp.isdigit():
            a["campaign_id"] = camp
            a["campaign"] = camp_names.get(camp)


async def _called_keys(db, user_id: str, location: str) -> set:
    """Match keys HotProspector has at least one call against: the cohort funnel's rule for "called"
    (services/ghl_service.cache_ghl_cohort_funnel_all_presets)."""
    keys: set = set()
    async for doc in db["hotprospector_leads"].find(
            {"user_id": user_id, "ghl_location_id": location, "lead_data.call_logs_count": {"$gt": 0}},
            {"match_keys": 1, "_id": 0}):
        keys.update(doc.get("match_keys") or [])
    return keys


def _name(data: dict) -> str:
    full = " ".join(str(data.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
    return full or str(data.get("contactName") or data.get("name") or "").strip() or "Unnamed lead"


# ── S4: per rep ───────────────────────────────────────────────────────────────

class _DbAsClient:
    """get_member_dashboard_range reads mongo_client[DB_NAME]; this hands it the db the tool was given."""
    def __init__(self, db):
        self._db = db

    def __getitem__(self, _name):
        return self._db


class _NoLiveHp:
    async def get_member_dashboard_data(self, _date):
        return False, {}


async def _hp_integration(db, user_id: str, mongo_client):
    try:
        from integrations.hotprospector import HotProspectorIntegration, get_hotprospector_credentials
        creds = await get_hotprospector_credentials(user_id, mongo_client)
        if creds and creds.get("api_uid") and creds.get("api_key"):
            return HotProspectorIntegration(creds.get("api_uid"), creds.get("api_key")), True
    except Exception:
        logger.warning("rep stats: no Hot Prospector client for %s", user_id, exc_info=True)
    return _NoLiveHp(), False


def _rep_row(r: dict) -> dict:
    d = r.get("dashboard") or {}
    calls = (d.get("outboundCall") or 0) + (d.get("inboundCall") or 0)
    answered = d.get("answered_calls") or 0
    talk = d.get("talkMin") or 0
    return {"rep": r.get("agentName") or r.get("agentEmail") or str(r.get("agentId")), "calls": calls,
            "outbound": d.get("outboundCall") or 0, "inbound": d.get("inboundCall") or 0, "answered": answered,
            # answered > calls means Hot Prospector's own counts disagree (services/hp_members._fill_missing_calls):
            # no rate rather than 800%.
            "answer_rate": _pct(answered, calls) if answered <= calls else None,
            "conversations": d.get("convos") or 0,
            "talk_min": talk, "talk_min_per_answered": round(talk / answered, 1) if answered else None,
            "bookings": d.get("Appts") or 0, "hangups": _int(d.get("hangups"))}


def _int(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _day_spans(days: list[str]) -> str:
    """'26–29 Nov', or '23 Nov, 26–29 Nov' for days that are not one run."""
    from ai.tools.window_check import short_span
    runs: list[list[date]] = []
    for d in sorted(date.fromisoformat(x) for x in days):
        if runs and d - runs[-1][-1] == timedelta(days=1):
            runs[-1].append(d)
        else:
            runs.append([d])
    return ", ".join(short_span(r[0].isoformat(), r[-1].isoformat()) for r in runs)


async def _calls_on_days(db, user_id, days: list[str]) -> int:
    """Calls the per-day call rows hold on these days, over every client: the counted ones and the not-counted
    ones together, so the reconcile line can take out exactly what the agency and not-counted terms put in."""
    want = set(days)
    total = 0
    async for g in db["client_groups"].find({"user_id": user_id}, {"_id": 0, "hp_daily_calls": 1}):
        rows = g.get("hp_daily_calls")
        if isinstance(rows, list):
            total += sum(r.get("calls") or 0 for r in rows if isinstance(r, dict) and r.get("date") in want)
    return total


REP_RECONCILE_NOTE = ("Hot Prospector's Members data counts every dial a rep makes (hangups and calls never logged "
                      "to a client included); the call log keeps one row per logged call.")


async def rep_reconcile(db, user_id, start: date | None, end: date | None, rep_calls: int, rep_hangups: int,
                        covered_days: set | None = None) -> dict:
    """How the reps' call total lines up with the agency call total, as a line that adds up exactly (QA5 B2: reps
    5,058 against 3,685 for the agency for 23-29 Nov was explained only as "dials not counted in the call log").
    The agency total is the call log of active clients with a call centre (get_call_center_stats); the reps' total
    is Hot Prospector's Members data, which (a) has no rows on some days (the store held none for 26-28 Nov), so
    the agency's calls on those days are not in the reps' total, and (b) counts every dial, so on the days it
    covers it holds more than the call log (1,790 dials against 592 logged calls on 23 Nov):

        reps = agency + not counted - calls on days with no Members data + extra dials

    covered_days: the days the Members data came back for (get_member_dashboard_range's `covered`); None when
    unknown, and then no day is taken out."""
    from ai.tools.hp_tools import _stats_for_window, not_counted
    s, e = (start.isoformat() if start else None), (end.isoformat() if end else None)
    _, totals = await _stats_for_window(db, user_id, s, e, None)
    left_out = await not_counted(db, user_id, s, e)
    agency, other = totals["total_calls"], sum(r["calls"] for r in left_out)
    missing: list[str] = []
    if covered_days is not None and start and end:
        missing = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)
                   if (start + timedelta(days=i)).isoformat() not in covered_days]
    uncovered = await _calls_on_days(db, user_id, missing) if missing else 0
    extra = rep_calls - (agency + other - uncovered)
    line = f"Reps {rep_calls:,} calls = agency {agency:,}"
    if other:
        # Named, with their calls (QA4 D9), the same clients get_call_center_stats lists as not counted.
        line += (f" + not counted {other:,} ("
                 + "; ".join(f"{r.get('name') or r['client']} {r['calls']:,}, {r['reason']}" for r in left_out) + ")")
    if uncovered:
        line += (f" \u2212 {uncovered:,} on {_day_spans(missing)} (Hot Prospector's Members data has no rows for "
                 f"{'that day' if len(missing) == 1 else 'those days'})")
    if extra > 0:
        line += (f" + {extra:,} extra dials in the Members data that no client's call log holds"
                 + (f" ({rep_hangups:,} of the reps' dials were hangups)" if rep_hangups else ""))
    elif extra < 0:
        line += f" \u2212 {-extra:,} logged calls no rep is credited with"
    line += "."
    return {"rep_calls": rep_calls, "agency_calls": agency, "not_counted_calls": other,
            "gap": rep_calls - agency - other, "uncovered_calls": uncovered, "days_without_member_data": missing,
            "extra_dials": extra, "line": line, "note": REP_RECONCILE_NOTE, "not_counted": left_out,
            "agency_connect_rate": totals.get("connect_rate")}


async def _member_rows(db, user_id, start: date | None, end: date | None, mongo_client,
                       covered: set | None = None) -> tuple[list[dict], bool]:
    from services.hp_members import get_member_dashboard_range
    client = mongo_client if mongo_client is not None else _DbAsClient(db)
    integration, live = await _hp_integration(db, user_id, client)
    rows = await get_member_dashboard_range(user_id, start.isoformat() if start else None,
                                            end.isoformat() if end else None, integration, client, covered=covered)
    return [_rep_row(r) for r in rows], live


async def _client_rep_rows(db, user_id, groups: list[dict], start: date | None, end: date | None) -> list[dict]:
    """Per rep for some clients, from the call log (Members data has no client)."""
    from services.hp_members import is_answered
    q = {"user_id": user_id, "location_id": {"$in": [g["ghl_location_id"] for g in groups]}}
    if start or end:
        rng = {}
        if start:
            rng["$gte"] = datetime.combine(start, datetime.min.time())
        if end:
            rng["$lt"] = datetime.combine(end + timedelta(days=1), datetime.min.time())
        q["started_at"] = rng
    reps: dict = {}
    async for c in db["call_logs"].find(q, {"duration_seconds": 1, "direction": 1, "raw_payload.caller_name": 1}):
        rep = (c.get("raw_payload") or {}).get("caller_name") or "unknown"
        b = reps.setdefault(rep, {"calls": 0, "outbound": 0, "inbound": 0, "answered": 0, "talk": 0.0})
        b["calls"] += 1
        b["outbound" if c.get("direction") == "outbound" else "inbound"] += 1
        secs = c.get("duration_seconds") or 0
        b["talk"] += secs
        b["answered"] += 1 if is_answered(secs) else 0
    return [{"rep": rep, "calls": b["calls"], "outbound": b["outbound"], "inbound": b["inbound"],
             "answered": b["answered"], "answer_rate": _pct(b["answered"], b["calls"]),
             "talk_min": round(b["talk"] / 60, 1),
             "talk_min_per_answered": round(b["talk"] / 60 / b["answered"], 1) if b["answered"] else None}
            for rep, b in reps.items()]


REP_ROWS_MAX = 15


async def get_rep_stats(db, user_id, preset="last_7d", start_date=None, end_date=None, group_ids=None, trend=True,
                        mongo_client=None, **_):
    """Per rep (Hot Prospector member): calls, answered, answer rate, talk time and bookings for a window, and
    the change against the window before it."""
    try:
        start, end = resolve_window(preset, start_date, end_date)
    except DateArgError as e:
        return {"error": str(e)}
    from services.hp_members import ANSWERED_MIN_SECONDS
    if group_ids:
        groups = await call_centre_groups(db, user_id, group_ids)
        if not groups:
            from services.call_centre import not_linked
            return await not_linked(db, user_id, group_ids) or {"error": "None of those clients has a call centre linked."}
        rows = await _client_rep_rows(db, user_id, groups, start, end)
        booked = await _bookings(db, user_id, groups, start, end)
        for r in rows:
            r["bookings"] = booked["by_rep"].get(r["rep"], {}).get("booked") if booked["defined"] else None
        source = (f"the call log for {', '.join(g.get('name') or g['id'] for g in groups[:5])}: answered = at "
                  f"least {ANSWERED_MIN_SECONDS}s; bookings = the owner's booked definition, credited to the "
                  "lead's last caller" if booked["defined"] else
                  f"the call log for those clients: answered = at least {ANSWERED_MIN_SECONDS}s; bookings are "
                  "not defined in Sales Coach's setup, so none are given")
        live = True
    else:
        covered: set = set()
        rows, live = await _member_rows(db, user_id, start, end, mongo_client, covered)
        source = ("Hot Prospector's Members data (the Members tab): answered and bookings (appointments) are "
                  "Hot Prospector's own counts, across every client")
    rows = [r for r in rows if r["calls"] or r.get("bookings")]
    if not rows:
        return {"error": "No rep activity is stored for this window.", "window": _label(start, end)}
    prev_rows = {}
    if trend and start and end:
        p_start, p_end = previous_window(start, end)
        if group_ids:
            prev = await _client_rep_rows(db, user_id, groups, p_start, p_end)
        else:
            prev, _live = await _member_rows(db, user_id, p_start, p_end, mongo_client)
        prev_rows = {r["rep"]: r for r in prev}
        for r in rows:
            p = prev_rows.get(r["rep"])
            if p:
                r["vs_previous"] = {
                    "calls_pct": _pct(r["calls"] - p["calls"], p["calls"]),
                    "answer_rate_pts": (round(r["answer_rate"] - p["answer_rate"], 1)
                                        if r["answer_rate"] is not None and p["answer_rate"] is not None else None),
                    "talk_min_pct": _pct(r["talk_min"] - p["talk_min"], p["talk_min"]),
                    **({"bookings": p.get("bookings")} if p.get("bookings") is not None else {})}
    rows.sort(key=lambda r: r["calls"], reverse=True)
    total_calls = sum(r["calls"] for r in rows)
    total_answered = sum(r["answered"] for r in rows)
    out = {
        "window": _label(start, end),
        **({"previous_window": window_info(*previous_window(start, end))} if prev_rows else {}),
        "reps": rows[:REP_ROWS_MAX], "total_reps": len(rows), "shown": min(len(rows), REP_ROWS_MAX),
        "totals": {"calls": total_calls, "answered": total_answered, "answer_rate": _pct(total_answered, total_calls),
                   "talk_min": round(sum(r["talk_min"] for r in rows), 1)},
        "source": source,
    }
    if not group_ids:
        out["reconcile"] = await rep_reconcile(db, user_id, start, end, total_calls,
                                               sum(r.get("hangups") or 0 for r in rows), covered)
        # The ready line the server puts in the answer word for word (grounding.ensure_counted_line, QA5 B2).
        out["counted_line"] = out["reconcile"]["line"]
        # The agency's connect rate is the call log's, as every call tool gives it (QA5 B3: 30.5% against 29.4%);
        # answer_rate above is Hot Prospector's own Members count and is not a connect rate.
        from ai.tools.hp_tools import CONNECT_RATE_RULE
        out["totals"]["connect_rate"] = out["reconcile"]["agency_connect_rate"]
        out["totals"]["connect_rate_rule"] = CONNECT_RATE_RULE
    if not live:
        out["note"] = "Hot Prospector could not be reached, so yesterday and today are missing from these figures."
    return out


# ── S12: reach ────────────────────────────────────────────────────────────────

async def get_lead_reach(db, user_id, preset="last_7d", group_ids=None, **_):
    """Per client: new leads in the window and how many got at least one call (the cohort funnel's leads and
    called). Every active client with a call centre is listed, lowest reach first, 0% included."""
    from core.constants import META_CACHE_PRESETS
    if preset not in META_CACHE_PRESETS:
        return {"error": f"Unknown preset {preset!r}. Use one of: {', '.join(META_CACHE_PRESETS)}."}
    groups = await call_centre_groups(db, user_id, group_ids)
    if not groups:
        from services.call_centre import not_linked
        return await not_linked(db, user_id, group_ids) or {"error": "No active client has a call centre linked."}
    caches = {g["id"]: g.get("ghl_funnel_cache") or {} async for g in db["client_groups"].find(
        {"user_id": user_id, "id": {"$in": [g["id"] for g in groups]}}, {"id": 1, f"ghl_funnel_cache.{preset}": 1})}
    rows, not_ready = [], []
    for g in groups:
        f = caches.get(g["id"], {}).get(preset)
        if not isinstance(f, dict):
            not_ready.append(g.get("name") or g["id"])
            continue
        leads, called = int(f.get("leads") or 0), int(f.get("called") or 0)
        rows.append({"client_group_id": g["id"], "name": g.get("name"), "new_leads": leads, "called": called,
                     "reach_pct": _pct(called, leads), "not_called": max(0, leads - called)})
    rows.sort(key=lambda r: (r["reach_pct"] is None, r["reach_pct"] if r["reach_pct"] is not None else 0,
                             -r["new_leads"]))
    leads = sum(r["new_leads"] for r in rows)
    called = sum(r["called"] for r in rows)
    return {
        "preset": preset, "clients": rows[:25], "total_clients": len(rows), "shown": min(len(rows), 25),
        "totals": {"new_leads": leads, "called": called, "reach_pct": _pct(called, leads)},
        **({"not_ready": not_ready} if not_ready else {}),
        **({} if group_ids else {"client_counts": await _client_counts(db, user_id)}),
        "definition": ("Reach = new leads (contacts added in the window) that got at least one Hot Prospector call "
                       "/ new leads. One client set: active clients with a call centre. Clients with 0 new leads "
                       "have no reach (null), not 0%."),
    }


# ── S18: booked and closed by rep and by ad ───────────────────────────────────

def _is_outcome(data: dict, definition: dict | None) -> bool:
    if not definition:
        return False
    if definition.get("kind") == "tag":
        want = str(definition.get("value") or "").strip().lower()
        return any(isinstance(t, str) and t.strip().lower() == want for t in data.get("tags") or [])
    stage = definition.get("value")
    return any(isinstance(o, dict) and (o.get("pipelineStageId") or o.get("pipeline_stage_id")) == stage
               for o in data.get("opportunities") or [])


async def _last_callers(db, user_id: str, location: str, keys: set) -> dict:
    """match key -> the last rep who called that lead (by call time)."""
    if not keys:
        return {}
    out: dict = {}
    async for doc in db["hotprospector_leads"].find(
            {"user_id": user_id, "ghl_location_id": location, "match_keys": {"$in": sorted(keys)}},
            {"match_keys": 1, "lead_data.call_logs.caller_name": 1, "lead_data.call_logs.call_time_iso": 1}):
        calls = [c for c in (doc.get("lead_data") or {}).get("call_logs") or [] if isinstance(c, dict)]
        calls = [c for c in calls if c.get("caller_name")]
        if not calls:
            continue
        last = max(calls, key=lambda c: str(c.get("call_time_iso") or ""))
        for k in doc.get("match_keys") or []:
            prev = out.get(k)
            if prev is None or str(last.get("call_time_iso") or "") > prev[1]:
                out[k] = (last["caller_name"], str(last.get("call_time_iso") or ""))
    return {k: v[0] for k, v in out.items()}


NO_AD_NOTE = "GoHighLevel recorded no ad for this booking"


def booking_attribution(data: dict) -> tuple[dict, str | None]:
    """(attribution, ad id) for a GoHighLevel contact: the first touch (attributionSource) when it names an ad,
    else the last touch (lastAttributionSource). QA3 W11: 2,551 contacts name their ad only in the last touch."""
    for key in ("attributionSource", "lastAttributionSource"):
        attr = data.get(key) or {}
        if attr.get("adId"):
            return attr, str(attr["adId"])
    return data.get("attributionSource") or data.get("lastAttributionSource") or {}, None


def recorded_source(data: dict) -> str | None:
    """What GoHighLevel did record for a contact with no ad: "Referral via calendar, from bit.ly, landing
    claim-discount.com/..." (W11: Skin Beautiful's booking came through a calendar link from Instagram)."""
    from urllib.parse import urlparse
    attr = data.get("attributionSource") or data.get("lastAttributionSource") or {}
    parts = []
    if attr.get("sessionSource") or attr.get("medium"):
        parts.append(" via ".join(str(x) for x in (attr.get("sessionSource"), attr.get("medium")) if x))
    if attr.get("referrer"):
        parts.append("from " + (urlparse(str(attr["referrer"])).netloc or str(attr["referrer"])[:40]))
    if attr.get("url"):
        u = urlparse(str(attr["url"]))
        parts.append("landing " + ((u.netloc + u.path) or str(attr["url"]))[:80])
    if not parts and data.get("source"):
        parts.append(f"source '{data['source']}'")
    return ", ".join(parts) or None


async def _bookings(db, user_id: str, groups: list[dict], start, end) -> dict:
    from ai.team import setup as team_setup
    settings = await team_setup.sales_coach_settings(db, user_id)
    outcomes = settings.get("outcomes") or {}
    booked_def, closed_def = outcomes.get("booked"), outcomes.get("closed")
    by_rep: dict = {}
    by_ad: dict = {}
    totals = {"booked": 0, "closed": 0, "booked_no_caller": 0, "booked_no_ad": 0}
    if not (booked_def or closed_def):
        return {"defined": False, "by_rep": {}, "by_ad": {}, "totals": totals, "definitions": {}}
    for g in groups:
        contacts = await db["ghl_contacts"].find(
            {"user_id": user_id, "client_group_id": g["id"]},
            {"_id": 0, "match_keys": 1, "contact_data.dateAdded": 1, "contact_data.tags": 1,
             "contact_data.opportunities": 1, "contact_data.attributionSource": 1}).to_list(None)
        hits = []
        for c in contacts:
            data = c.get("contact_data") or {}
            if not _in(data.get("dateAdded"), start, end):
                continue
            b, cl = _is_outcome(data, booked_def), _is_outcome(data, closed_def)
            if b or cl:
                hits.append((c, data, b, cl))
        keys = {k for c, *_ in hits for k in c.get("match_keys") or []}
        callers = await _last_callers(db, user_id, g["ghl_location_id"], keys)
        for c, data, b, cl in hits:
            rep = next((callers[k] for k in c.get("match_keys") or [] if k in callers), None)
            attr, ad_key = booking_attribution(data)
            r = by_rep.setdefault(rep or "no call logged", {"booked": 0, "closed": 0})
            a = by_ad.setdefault(ad_key or f"no ad recorded:{g['id']}", {
                "ad_id": ad_key, "ad_name": attr.get("utmContent"), "campaign": attr.get("campaign"),
                "client": g.get("name"), "booked": 0, "closed": 0,
                **({} if ad_key else {"note": NO_AD_NOTE, "recorded_sources": []})})
            if not ad_key:
                seen = recorded_source(data)
                if seen and seen not in a["recorded_sources"] and len(a["recorded_sources"]) < 3:
                    a["recorded_sources"].append(seen)
            for flag, k in ((b, "booked"), (cl, "closed")):
                if flag:
                    r[k] += 1
                    a[k] += 1
                    totals[k] += 1
            if b and not rep:
                totals["booked_no_caller"] += 1
            if b and not ad_key:
                totals["booked_no_ad"] += 1
    return {"defined": True, "by_rep": by_rep, "by_ad": by_ad, "totals": totals,
            "definitions": {"booked": booked_def, "closed": closed_def}}


async def get_bookings_by_rep_and_ad(db, user_id, group_ids=None, preset="last_30d", start_date=None, end_date=None, **_):
    """Booked and closed, as the owner defined them in Sales Coach's setup, for contacts added in the window:
    by the rep who last called each one, and by the ad the contact came from (GoHighLevel's attribution)."""
    try:
        start, end = resolve_window(preset, start_date, end_date, default="last_30d")
    except DateArgError as e:
        return {"error": str(e)}
    groups = await crm_groups(db, user_id, group_ids)
    if not groups:
        return {"error": "None of those clients has a CRM (GoHighLevel) linked, so there are no bookings to read."}
    res = await _bookings(db, user_id, groups, start, end)
    if not res["defined"]:
        return {"error": "Sales Coach's setup has no booked or closed definition yet. Say so; never use won "
                         "opportunities as bookings."}
    reps = sorted(({"rep": k, **v} for k, v in res["by_rep"].items()), key=lambda r: -r["booked"])
    ads = sorted(res["by_ad"].values(), key=lambda a: (-a["booked"], -a["closed"]))
    await _ad_names(db, user_id, ads[:15])
    no_dialler = [g.get("name") for g in groups
                  if str(g.get("call_log_provider") or "").strip().lower() in ("", NO_CALL_CENTRE)]
    return {
        "window": _label(start, end), "definitions": res["definitions"], "totals": res["totals"],
        "by_rep": reps[:15], "by_ad": ads[:15], "ads_total": len(ads),
        "basis": ("Contacts added in the window that carry the booked (or closed) tag or sit in that stage now. "
                  "Each is credited to the last rep who called them (Birdy has no time for the tag itself) and to "
                  "the ad GoHighLevel recorded for them (attributionSource, else lastAttributionSource). A row with ad_id null "
                  "means GoHighLevel recorded no ad for those bookings: say exactly that, with recorded_sources (what "
                  "it did record), never 'no ad recorded'. Cost per "
                  "booked call per ad = that ad's spend (Marketing Guru, via ask_birdy) / booked. Spend per booked "
                  "appointment per client: get_sales_outcomes (spend_per_booked), answered yourself; never with won "
                  "opportunities."),
        **({"no_call_centre": no_dialler,
            "note": ("These clients have no call centre linked, so their bookings show under 'no call logged': "
                     + ", ".join(no_dialler) + ". Their bookings still count.")} if no_dialler else {}),
    }


# ── S19: uncalled leads and follow-up drafts ─────────────────────────────────

UNCALLED_MAX = 25


async def _uncalled(db, user_id: str, group: dict, start, end) -> tuple[list[dict], int]:
    called = await _called_keys(db, user_id, group["ghl_location_id"])
    contacts = await db["ghl_contacts"].find(
        {"user_id": user_id, "client_group_id": group["id"]},
        {"_id": 0, "contact_id": 1, "id": 1, "match_keys": 1, "contact_data.id": 1, "contact_data.firstName": 1,
         "contact_data.lastName": 1, "contact_data.contactName": 1, "contact_data.dateAdded": 1,
         "contact_data.attributionSource.utmContent": 1, "contact_data.source": 1}).to_list(None)
    leads, out = 0, []
    for c in contacts:
        data = c.get("contact_data") or {}
        if not _in(data.get("dateAdded"), start, end):
            continue
        leads += 1
        if any(k in called for k in c.get("match_keys") or []):
            continue
        out.append({"contact_id": data.get("id") or c.get("contact_id") or c.get("id"), "name": _name(data),
                    "first_name": str(data.get("firstName") or "").strip() or None,
                    "added": str(data.get("dateAdded") or "")[:16],
                    "source": (data.get("attributionSource") or {}).get("utmContent") or data.get("source")})
    out.sort(key=lambda r: r["added"])  # oldest first: the longest wait
    return out, leads


async def get_uncalled_leads(db, user_id, group_id=None, since=None, preset="last_7d", **_):
    """New leads (contacts added since a date, or in a preset window) that no rep has called yet, oldest first."""
    try:
        start, end = resolve_window(None if since else preset, since, _agency_today().isoformat() if since else None)
    except DateArgError as e:
        return {"error": str(e)}
    groups = await call_centre_groups(db, user_id, [group_id] if group_id else None)
    if not groups and group_id:
        from services.call_centre import not_linked
        if (nl := await not_linked(db, user_id, [group_id])) is not None:
            return nl
    if not groups:
        return {"error": "That client has no call centre and CRM linked." if group_id else
                "No active client has a call centre linked."}
    clients, all_rows = [], []
    for g in groups:
        rows, leads = await _uncalled(db, user_id, g, start, end)
        clients.append({"client_group_id": g["id"], "name": g.get("name"), "new_leads": leads,
                        "not_called": len(rows), "reach_pct": _pct(leads - len(rows), leads)})
        all_rows.extend({**r, "client": g.get("name")} for r in rows)
    clients.sort(key=lambda c: (-c["not_called"]))
    out = {"window": _label(start, end), "clients": clients[:20],
           "totals": {"new_leads": sum(c["new_leads"] for c in clients),
                      "not_called": sum(c["not_called"] for c in clients)}}
    if group_id or len(groups) == 1:
        out["leads"] = all_rows[:UNCALLED_MAX]
        out["shown"] = min(len(all_rows), UNCALLED_MAX)
    out["note"] = ("Not called = no Hot Prospector call is logged against the lead's email or phone. "
                   "draft_follow_ups proposes messages for them; nothing is sent.")
    return out


FOLLOW_UP_AGENT = "sales_coach:follow_up_drafts"
MESSAGE_MAX = 480
DRAFTS_MAX = 25


PREVIEW_MAX = 160


def _leads_phrase(n: int) -> str:
    """'1 new lead has' / '3 new leads have'."""
    return f"{n} new lead has" if n == 1 else f"{n} new leads have"


def _clip(text: str, limit: int) -> str:
    """The text whole when it fits, else cut at the last word boundary before `limit` with '…' (never mid-word:
    "call you b")."""
    text = str(text or "")
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut and not text[limit - 1].isspace():
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:.-") + "…"


def _fill(template: str, lead: dict) -> str:
    first = lead.get("first_name") or (lead.get("name") or "").split(" ")[0] or "there"
    return re.sub(r"\{\{?\s*first_name\s*\}?\}", first, template)


async def draft_follow_ups(db, user_id, group_id, message, contact_ids=None, since=None, preset="last_7d",
                           channel="sms", **_):
    """Follow-up drafts for a client's uncalled leads, kept as one suggestion in Sales Coach's Suggestions for the
    owner. Nothing is sent: the owner sends them (or calls) from GoHighLevel."""
    message = " ".join(str(message or "").split())
    if not message:
        return {"error": "Write the message, with {first_name} where the lead's name goes."}
    if len(message) > MESSAGE_MAX:
        return {"error": f"Keep the message under {MESSAGE_MAX} characters (it is a text)."}
    if channel not in ("sms", "email", "call_script"):
        return {"error": "channel is sms, email or call_script"}
    found = await get_uncalled_leads(db, user_id, group_id=group_id, since=since, preset=preset)
    if "error" in found:
        return found
    leads = found.get("leads") or []
    if contact_ids:
        wanted = {str(c) for c in contact_ids}
        leads = [l for l in leads if str(l.get("contact_id")) in wanted]
    if not leads:
        return {"error": "No uncalled leads match, so there is nothing to draft."}
    leads = leads[:DRAFTS_MAX]
    drafts = [{"contact_id": l["contact_id"], "name": l["name"], "added": l["added"], "message": _fill(message, l)}
              for l in leads]
    client = found["clients"][0]
    from ai.suggestions import store
    from ai.suggestions.contracts import SEVERITY_MEDIUM, Evidence, Finding, Stat
    finding = Finding(
        agent=FOLLOW_UP_AGENT, client_group_id=client["client_group_id"], client_name=client["name"] or "",
        severity=SEVERITY_MEDIUM, icon="phone", platform="Calls",
        title=f"Follow up {len(drafts)} uncalled lead{'s' if len(drafts) != 1 else ''} for {client['name']}",
        description=(f"{_leads_phrase(len(drafts))} had no call. Sales Coach drafted a "
                     f"{channel.replace('_', ' ')} for each; nothing was sent. First: {drafts[0]['name']} "
                     f"({drafts[0]['added'][:10]}): “{_clip(drafts[0]['message'], PREVIEW_MAX)}”"),
        evidence=Evidence(window=str(found["window"].get("since") if isinstance(found["window"], dict) else "all"),
                          stats=[Stat("Not called", str(client["not_called"]), bad=True),
                                 Stat("Reach", f"{client['reach_pct']}%" if client["reach_pct"] is not None else "n/a"),
                                 Stat("Drafts", str(len(drafts)))],
                          raw={"drafts": drafts, "channel": channel, "template": message}),
        dedup_key="sug_" + hashlib.sha1(f"{FOLLOW_UP_AGENT}|{client['client_group_id']}|"
                                        f"{date.today().isoformat()}".encode()).hexdigest()[:20],
    )
    doc, _created, _changed = await store.upsert_finding(db, user_id, finding)
    return {"proposed": True, "suggestion_id": (doc or {}).get("id"), "client": client["name"],
            "channel": channel, "drafts": drafts[:10], "drafts_total": len(drafts),
            "note": ("Proposed only: nothing was sent. The drafts wait in Sales Coach's Suggestions; the owner sends "
                     "them (or calls) from GoHighLevel. Say so.")}


# ── S17: objection patterns ───────────────────────────────────────────────────

def _norm_label(label: str) -> str:
    words = re.sub(r"[^a-z0-9 ]+", " ", str(label or "").lower()).split()
    stop = {"the", "a", "an", "too", "very", "is", "it", "its", "of", "to"}
    return " ".join(w for w in words if w not in stop)[:40] or "other"


# Objections said in so many words, for transcripts nobody analysed or graded (QA round 2, C6). Free and
# deterministic: each hit's quote is the sentence of the transcript that holds it, so every quote is real.
OBJECTION_PHRASES = {
    "price": ("too expensive", "quite expensive", "bit expensive", "too much money", "can't afford",
              "cannot afford", "out of my budget", "bit pricey", "too pricey", "cheaper"),
    "not interested": ("not interested", "no longer interested", "changed my mind", "don't want it",
                       "not for me"),
    "timing": ("not right now", "not at the moment", "after christmas", "in the new year", "bad time",
               "can't talk", "cannot talk", "won't be able to talk", "too close to the", "next year"),
    "needs to ask partner": ("ask my husband", "ask my partner", "speak to my husband", "talk to my husband",
                             "speak to my partner", "talk to my partner", "check with my"),
    "too far away": ("too far", "far away", "can't get there", "how far is"),
    "did not sign up": ("don't remember", "didn't fill", "never filled", "didn't sign up", "didn't apply",
                        "don't recall"),
    "think about it": ("think about it", "have a think", "let me think"),
    "booked elsewhere": ("already booked", "somewhere else", "another clinic", "already had it"),
    "wants details in writing": ("send me over", "send me the price", "send me some information",
                                 "send me the details", "email me the"),
}


def transcript_objections(text: str) -> list[tuple[str, str]]:
    """[(label, quote)] for each objection said in the transcript, the quote being the sentence it is in."""
    sentences = [x.strip() for x in re.split(r"(?<=[.?!])\s+", " ".join(str(text or "").split())) if x.strip()]
    out = []
    for label, phrases in OBJECTION_PHRASES.items():
        hit = next((x for x in sentences if any(p in x.lower().replace("’", "'") for p in phrases)), None)
        if hit:
            out.append((label, hit[:160]))
    return out


def _quote_is_real(quote, transcript) -> bool:
    from services.call_grading import _norm
    return bool(quote) and bool(transcript) and len(_norm(quote)) >= 4 and _norm(quote) in _norm(transcript)


async def get_objection_patterns(db, user_id, group_id=None, preset="last_30d", start_date=None, end_date=None, **_):
    """The objections leads raised, grouped, with how often each came up, how often those calls still booked, and
    2-3 quotes. From calls Birdy analysed or graded and, since QA round 2 (C6), every other call with a cached
    transcript (objections said in so many words). Every quote is checked against the call's transcript. Free:
    reads stored analyses and transcripts only."""
    try:
        start, end = resolve_window(preset, start_date, end_date, default="last_30d")
    except DateArgError as e:
        return {"error": str(e)}
    from services.call_grading import GRADES
    from ai.tools.call_analysis_tools import checked_analysis
    groups = await call_centre_groups(db, user_id, [group_id] if group_id else None)
    if not groups:
        return {"error": "That client has no call centre linked." if group_id else "No client has a call centre."}
    rng = {}
    if start:
        rng["$gte"] = datetime.combine(start, datetime.min.time())
    if end:
        rng["$lt"] = datetime.combine(end + timedelta(days=1), datetime.min.time())
    calls: dict = {}   # call id -> {booked: bool|None, source, objections: [(label, quote)]}
    q = {"user_id": user_id, "location_id": {"$in": [g["ghl_location_id"] for g in groups]},
         "$or": [{"batch_analysis": {"$exists": True}}, {"transcript": {"$exists": True, "$nin": [None, ""]}}]}
    if rng:
        q["started_at"] = rng
    transcripts: dict = {}
    async for d in db["call_logs"].find(q, {"batch_analysis": 1, "transcript": 1, "duration_seconds": 1}):
        cid, text = str(d["_id"]), d.get("transcript") or ""
        transcripts[cid] = text
        if d.get("batch_analysis"):
            a = checked_analysis(d)
            objs = [(o.get("label"), o.get("quote") if (not text or _quote_is_real(o.get("quote"), text)) else None)
                    for o in a.get("objections") or [] if isinstance(o, dict) and o.get("label")]
            if text and not any(qt for _, qt in objs):
                objs += [(l, qt) for l, qt in transcript_objections(text)
                         if _norm_label(l) not in {_norm_label(x) for x, _ in objs}]
            calls[cid] = {"booked": a.get("outcome") == "appointment_set", "source": "analysis", "objections": objs}
        else:
            calls[cid] = {"booked": None, "source": "transcript", "objections": transcript_objections(text)}
    gq = {"user_id": user_id, "client_group_id": {"$in": [g["id"] for g in groups]}}
    if rng:
        gq["started_at"] = rng
    async for gdoc in db[GRADES].find(gq, {"call_id": 1, "booked": 1, "objections": 1}):
        c = calls.setdefault(gdoc["call_id"], {"booked": False, "source": "grade", "objections": []})
        c["booked"] = bool(c["booked"]) or bool(gdoc.get("booked"))
        c["source"] = "grade" if c["source"] == "transcript" else c["source"]
        have = {_norm_label(l) for l, _ in c["objections"]}
        c["objections"] += [(o.get("label"), o.get("quote")) for o in gdoc.get("objections") or []
                            if isinstance(o, dict) and _norm_label(o.get("label")) not in have]
    if not calls:
        return {"window": _label(start, end), "patterns": [],
                "note": "No call in this window has a transcript, an analysis or a grade, so there are no objections "
                        "to group. grade_calls or analyze_call_recordings transcribe calls (both cost credits and "
                        "need the owner's yes)."}
    patterns: dict = {}
    for cid, c in calls.items():
        for label, quote in c["objections"]:
            key = _norm_label(label)
            p = patterns.setdefault(key, {"objection": key, "calls": 0, "booked": 0, "outcome_known": 0,
                                          "quotes": [], "ids": set()})
            if cid in p["ids"]:
                continue
            p["ids"].add(cid)
            p["calls"] += 1
            if c["booked"] is not None:
                p["outcome_known"] += 1
                p["booked"] += 1 if c["booked"] else 0
            if quote and len(p["quotes"]) < 3 and quote[:160] not in p["quotes"]:
                p["quotes"].append(quote[:160])
    with_objection = sum(1 for c in calls.values() if c["objections"])
    rows = sorted(patterns.values(), key=lambda p: -p["calls"])
    for p in rows:
        p.pop("ids")
        p["booking_rate_pct"] = _pct(p["booked"], p["outcome_known"])
        p["share_of_calls_pct"] = _pct(p["calls"], len(calls))
    known = [c for c in calls.values() if c["booked"] is not None]
    sources = {k: sum(1 for c in calls.values() if c["source"] == k) for k in ("analysis", "grade", "transcript")}
    return {"window": _label(start, end), "calls_read": len(calls), "calls_by_source": sources,
            "calls_with_objection": with_objection, "objection_line": objection_line(len(calls), with_objection, rows),
            "booking_rate_all_pct": _pct(sum(1 for c in known if c["booked"]), len(known)), "patterns": rows[:12],
            "cost": "none: stored analyses, grades and transcripts",
            "note": ("A sample, not every call: calls analysed or graded, plus every other transcribed call "
                     "(objections said in so many words). Quotes are the call's own words, checked against its "
                     "transcript. booking_rate_pct is over the calls whose outcome is known (outcome_known); a "
                     "transcript alone has no outcome. Say how many calls this read.")}


def objection_line(calls_read: int, with_objection: int, rows: list[dict]) -> str:
    """The counts in one line the answer copies, worded so the two can't be confused (QA5 A13: "timing (3) and not
    interested (2)… found in 4 out of the 5 calls"): '4 of the 5 calls read raised at least one objection. By type
    (calls raising it; one call can raise more than one): timing 3, not interested 2.'"""
    head = (f"{with_objection} of the {calls_read} call{'s' if calls_read != 1 else ''} read raised at least one "
            f"objection.")
    if not rows:
        return head
    types = ", ".join(f"{p['objection']} {p['calls']}" for p in rows[:6]) + (", …" if len(rows) > 6 else "")
    return f"{head} By type (calls raising it; one call can raise more than one): {types}."


# ── S16 / S13: grading ────────────────────────────────────────────────────────

async def _gradeable(db, user_id, group_id, agent_name, start, end, limit) -> tuple[dict, list, list, dict, dict]:
    """(group, eligible, needs_transcript, skipped, counts) for a client's calls of MIN_GRADE_SECONDS or more in
    the window. eligible: transcribed calls that can be graded now; needs_transcript: recorded calls not
    transcribed yet, which grading can transcribe first (QA round 2, C7: no call had ever been transcribed, so
    grading always found nothing, even for Pamela at Aura's 2-minute calls)."""
    from services import call_analysis_service as cas
    from services.call_grading import MIN_GRADE_SECONDS, skip_reason
    group = await cas._resolve_group(db, user_id, group_id)
    s_dt = datetime.combine(start, datetime.min.time()) if start else None
    e_dt = datetime.combine(end + timedelta(days=1), datetime.min.time()) if end else None
    base = cas._build_match(user_id, group["ghl_location_id"], start_dt=s_dt, end_dt=e_dt, agent_name=agent_name,
                            min_duration_seconds=0)
    coll = db["call_logs"]
    long_q = {**base, "duration_seconds": {"$gte": MIN_GRADE_SECONDS}}
    docs = await coll.find(long_q, {"started_at": 1, "direction": 1, "duration_seconds": 1, "transcript": 1,
                                    "recording_url": 1, "batch_analysis.outcome": 1, "raw_payload.caller_name": 1,
                                    "raw_payload.lead_name": 1}).sort("started_at", -1).to_list(500)
    eligible, needs, skipped = [], [], {}
    for d in docs:
        has_text = isinstance(d.get("transcript"), str) and d["transcript"].strip()
        if not has_text and d.get("recording_url"):
            why = skip_reason({**d, "transcript": None})
            if why in (None, "not transcribed yet"):
                needs.append(d)
                continue
        elif not has_text:
            why = "no recording to transcribe"
        else:
            why = skip_reason(d)
        if why:
            skipped[why] = skipped.get(why, 0) + 1
        else:
            eligible.append(d)
    in_window = await coll.count_documents(base)
    if in_window > len(docs):
        skipped = {f"shorter than {MIN_GRADE_SECONDS // 60} minutes": in_window - len(docs), **skipped}
    counts = {"calls_in_window": in_window, f"calls_{MIN_GRADE_SECONDS // 60}min_plus": len(docs),
              "with_recording": sum(1 for d in docs if d.get("recording_url")),
              "transcribed": sum(1 for d in docs if isinstance(d.get("transcript"), str) and d["transcript"].strip())}
    return group, eligible, needs, skipped, counts


async def _transcribe_for_grading(db, user_id, docs, session_id=None) -> tuple[list, float]:
    """Transcribe recorded calls before grading (Whisper, Birdy's key, metered as call analysis). Returns the
    docs that now have a transcript and the audio seconds paid for."""
    import httpx
    from openai import AsyncOpenAI
    from services import call_analysis_service as cas
    if not docs:
        return [], 0.0
    if not cas.OPENAI_API_KEY:
        raise ValueError("OPENAI_API_KEY is not configured — transcription needs it.")
    client = AsyncOpenAI(api_key=cas.OPENAI_API_KEY)
    out, seconds = [], 0.0
    async with httpx.AsyncClient(timeout=cas.DOWNLOAD_TIMEOUT_SECONDS) as http:
        for d in docs:
            t = await cas._transcribe_one(client, http, db["call_logs"], d)
            seconds += t.get("audio_seconds") or 0.0
            if t.get("transcript"):
                out.append({**d, "transcript": t["transcript"]})
    if seconds > 0:
        try:
            from credits import record_audio_usage
            await record_audio_usage(db, user_id, audio_seconds=seconds, model=cas.WHISPER_MODEL,
                                     feature="call_grading", session_id=session_id)
        except Exception:
            logger.debug("grading transcription metering skipped", exc_info=True)
    return out, seconds


async def grade_calls(db, user_id, group_id, agent_name=None, preset="last_30d", start_date=None, end_date=None,
                      limit=10, confirmed=False, session_id=None, **_):
    """Grade a client's calls of 2 minutes or more against the agency rubric, transcribing recorded ones first
    when they have no transcript yet (within the credit estimate the owner approves). Without confirmed=true (or
    without the owner's choice of a number in their latest message) it only says what it would grade and what it
    costs."""
    from services import call_grading as cg
    from ai.team import user_turn
    try:
        start, end = resolve_window(preset, start_date, end_date, default="last_30d")
        limit = max(1, min(int(limit or 10), cg.MAX_GRADE_CALLS))
    except (DateArgError, TypeError, ValueError) as e:
        return {"error": str(e)}
    try:
        group, eligible, needs, skipped, counts = await _gradeable(db, user_id, group_id, agent_name, start, end,
                                                                   limit)
    except ValueError as e:
        return {"error": str(e)}
    rubric = await cg.get_rubric(db, user_id)
    already = set()
    for d in eligible:
        if await db[cg.GRADES].find_one({"_id": cg.grade_id(user_id, d["_id"], rubric["version"])}, {"_id": 1}):
            already.add(d["_id"])
    try:
        from credits import get_credits_settings
        markup = float((await get_credits_settings(db)).get("markup") or 1.0)
    except Exception:
        markup = 1.0

    def cost_of(batch):
        new = [d for d in batch if d["_id"] not in already]
        audio = sum(d.get("duration_seconds") or 0 for d in new if not d.get("transcript"))
        return cg.estimate_credits(len(new), audio, markup)

    scope = {"client": group.get("name"), "window": _label(start, end), "rep": agent_name,
             "eligible_calls": len(eligible), "already_graded": len(already),
             "need_transcribing_first": len(needs), "skipped": skipped, "counts": counts,
             "rubric": [c["label"] for c in rubric["criteria"]],
             "rubric_is_default": rubric["is_default"]}
    if not eligible and not needs:
        why = ", ".join(f"{n} {k}" for k, n in skipped.items()) or "none"
        return {**scope, "error": "nothing_to_grade",
                "note": (f"Nothing to grade: {counts['calls_in_window']} calls in this scope, "
                         f"{counts['calls_2min_plus']} of 2 minutes or more, none gradeable ({why}), and none of "
                         "them has a recording left to transcribe. Calls under 2 "
                         "minutes and calls that did not reach the lead are never graded. Say these counts.")}
    ordered = sorted(eligible, key=lambda d: d["_id"] in already, reverse=True) + needs
    batch = ordered[:limit]
    cost = cost_of(batch)
    budget = user_turn.budget_left()
    if budget is not None:
        # A sub-agent whose per-run credit budget the owner approved on its card (sub_agents/core.credit_budget).
        if cost > budget:
            fit = []
            for d in batch:
                if cost_of(fit + [d]) > budget:
                    break
                fit.append(d)
            if not fit:
                return {**scope, "error": "over_budget", "estimated_credits": cost,
                        "note": f"Grading costs about {cost} credits; this run has {budget} left. Say what "
                                "could not be graded."}
            batch = fit
            cost = cost_of(batch)
        user_turn.spend_budget(cost)
        trigger = "sub_agent_budget"
        user_turn.log_trigger("grade_calls", user_id, trigger, len(batch), accepted=True)
    else:
        if confirmed is not True:
            to_transcribe = sum(1 for d in batch if not d.get("transcript"))
            return {**scope, "error": "confirmation_required", "calls_to_grade": len(batch),
                    "calls_to_transcribe_first": to_transcribe, "estimated_credits": cost,
                    "message": ("Nothing ran. Tell the owner what would be graded"
                                + (f" ({to_transcribe} of them transcribed first)" if to_transcribe else "")
                                + f", that it costs about {cost} credits (already graded calls are free), and ask "
                                "how many calls with a :::ui form (id \"call_count\", \"confirm\": true). Call "
                                "again with confirmed=true only after their answer.")}
        count, trigger = user_turn.chosen_call_count(cg.MAX_GRADE_CALLS, kinds=("grade_calls",))
        user_turn.log_trigger("grade_calls", user_id, trigger, count, accepted=count is not None)
        if count is None:
            return user_turn.refusal("grade_calls", trigger, f"grading costs about {cost} credits")
        batch = batch[:count]
    transcribed_now = 0
    untranscribed = [d for d in batch if not d.get("transcript")]
    if untranscribed:
        try:
            done, _secs = await _transcribe_for_grading(db, user_id, untranscribed, session_id=session_id)
        except ValueError as e:
            return {**scope, "error": str(e)}
        transcribed_now = len(done)
        by_id = {d["_id"]: d for d in done}
        rest = []
        for d in batch:
            d = by_id.get(d["_id"], d)
            if not d.get("transcript"):
                skipped["could not be transcribed"] = skipped.get("could not be transcribed", 0) + 1
                continue
            why = cg.skip_reason(d)
            if why:
                skipped[why] = skipped.get(why, 0) + 1
                continue
            rest.append(d)
        batch = rest
    res = await cg.grade_calls(db, user_id, batch, group=group, session_id=session_id) if batch else {
        "rows": [], "graded_now": 0}
    rows = res["rows"]
    summary = cg.summarize(rows, rubric["criteria"])
    calls = [{"call_id": r.get("call_id"), "rep": r.get("rep"), "lead": r.get("lead_name"),
              "duration_seconds": r.get("duration_seconds"), "overall": r.get("overall"), "booked": r.get("booked"),
              "scores": {k: v for k, v in (r.get("scores") or {}).items()}, "coaching": r.get("coaching"),
              **({"error": r["error"]} if r.get("error") else {})} for r in rows]
    return {**scope, "skipped": skipped, "graded": len(rows), "graded_now": res["graded_now"],
            "transcribed_now": transcribed_now, "estimated_credits": cost, "confirmed_by": trigger, "calls": calls,
            **summary,
            "note": ("Each score cites the call's own words (quote); a score with no quote found in the transcript "
                     "is null ('no evidence'). Calls transcribed first and then found not to have reached the lead "
                     "are in skipped. Grades and transcripts are kept: get_call_grades reads them back for free.")}


async def get_call_grades(db, user_id, group_id=None, agent_name=None, preset="last_30d", start_date=None,
                          end_date=None, limit=10, **_):
    """Grades already made with the agency rubric: per rep averages per criterion, a weekly trend, and the
    lowest-scoring calls with their quotes. Free."""
    from services import call_grading as cg
    try:
        start, end = resolve_window(preset, start_date, end_date, default="last_30d")
    except DateArgError as e:
        return {"error": str(e)}
    rubric = await cg.get_rubric(db, user_id)
    q = {"user_id": user_id, "rubric_version": rubric["version"]}
    if group_id:
        q["client_group_id"] = group_id
    if agent_name:
        q["rep"] = {"$regex": f"^{re.escape(agent_name.strip())}$", "$options": "i"}
    if start or end:
        rng = {}
        if start:
            rng["$gte"] = datetime.combine(start, datetime.min.time())
        if end:
            rng["$lt"] = datetime.combine(end + timedelta(days=1), datetime.min.time())
        q["started_at"] = rng
    rows = await db[cg.GRADES].find(q, {"_id": 0}).sort("started_at", -1).to_list(500)
    if not rows:
        return {"window": _label(start, end), "graded": 0,
                "note": "No call in this scope has been graded with the current rubric. grade_calls grades "
                        "transcribed calls (costs credits; needs the owner's yes)."}
    summary = cg.summarize(rows, rubric["criteria"])
    worst = sorted((r for r in rows if r.get("overall") is not None), key=lambda r: r["overall"])[:max(1, min(int(limit or 10), 15))]
    return {"window": _label(start, end), "graded": len(rows), "rubric": [c["label"] for c in rubric["criteria"]],
            **summary,
            "lowest_calls": [{"call_id": r["call_id"], "rep": r.get("rep"), "client": r.get("client_name"),
                              "overall": r["overall"], "coaching": r.get("coaching"),
                              "evidence": {k: v.get("quote") for k, v in (r.get("scores") or {}).items() if v.get("quote")}}
                             for r in worst],
            "cost": "none: stored grades"}


async def get_call_rubric(db, user_id, **_):
    from services import call_grading as cg
    r = await cg.get_rubric(db, user_id)
    return {**r, "skips": f"calls under {cg.MIN_GRADE_SECONDS // 60} minutes, and calls that did not reach the lead",
            "scale": f"0-{cg.SCORE_MAX} per criterion, each with a quote from the call"}


async def set_call_rubric(db, user_id, criteria, **_):
    """Replace the agency's call rubric (the owner asked for the change in this chat)."""
    from services import call_grading as cg
    try:
        r = await cg.set_rubric(db, user_id, criteria)
    except cg.GradingError as e:
        return {"error": str(e)}
    return {"ok": True, **r, "note": "Saved. Calls are graded with this rubric from now on; earlier grades keep "
                                     "their own version and are not mixed with new ones."}


# ── S20: call alert thresholds ────────────────────────────────────────────────

CALL_ALERTS = "call_alert_rules"
CALL_ALERT_DRAFTS = "call_alert_drafts"
ALERT_METRICS = {
    "calls": "calls in the last 7 days",
    "calls_drop_pct": "drop in calls, last 7 days against the 7 before (%)",
    "reach_pct": "share of the last 7 days' new leads that got a call (%)",
    "answer_rate": "a rep's answer rate over the last 7 days (%)",
    "answer_rate_drop_pts": "drop in a rep's answer rate against the 7 days before (points)",
    "talk_min_drop_pct": "drop in a rep's talk time against the 7 days before (%)",
    "speed_to_lead_minutes": "median minutes to a new lead's first call, last 7 days",
}
REP_METRICS = frozenset({"answer_rate", "answer_rate_drop_pts", "talk_min_drop_pct"})
DROP_METRICS = frozenset({"calls_drop_pct", "answer_rate_drop_pts", "talk_min_drop_pct", "speed_to_lead_minutes"})


def _turn_hash() -> str | None:
    from ai.team import user_turn
    msg = user_turn.current_user_message.get()
    return hashlib.sha1(msg.encode()).hexdigest() if isinstance(msg, str) and msg.strip() else None


async def create_call_alert(db, user_id, metric, threshold, group_id=None, rep=None, confirm_id=None, **_):
    """A threshold the daily call check watches (one client, or one rep). The first call returns a preview and a
    confirm_id; the rule is saved only when called again with it in a later turn, after the owner said yes."""
    from ai.team import user_turn
    if confirm_id:
        draft = await db[CALL_ALERT_DRAFTS].find_one({"_id": confirm_id, "user_id": user_id})
        if not draft:
            return {"error": "That confirm_id is unknown or expired. Preview the alert again."}
        now_hash = _turn_hash()
        msg = user_turn.current_user_message.get() or ""
        if now_hash is None or now_hash == draft.get("turn") or user_turn._REFUSAL.search(msg):
            return {"error": "owner_confirmation_required",
                    "message": "Show the preview and wait for the owner's yes in their next message before saving."}
        rule = draft["rule"]
        await db[CALL_ALERTS].insert_one({**rule, "_id": draft["rule_id"], "created_at": datetime.utcnow()})
        await db[CALL_ALERT_DRAFTS].delete_one({"_id": confirm_id})
        return {"ok": True, "saved": rule, "id": draft["rule_id"],
                "note": "Saved. The daily call check (06:30 UTC) raises a suggestion in Sales Coach's Suggestions "
                        "whenever it is crossed."}
    if metric not in ALERT_METRICS:
        return {"error": f"metric must be one of {sorted(ALERT_METRICS)}"}
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        return {"error": "threshold must be a number"}
    if metric in REP_METRICS and not rep:
        return {"error": f"{metric} is per rep: pass rep (the rep's name as get_rep_stats shows it)."}
    if metric not in REP_METRICS and not group_id:
        return {"error": f"{metric} is per client: pass group_id."}
    name = None
    if group_id:
        g = await db["client_groups"].find_one({"user_id": user_id, "id": group_id}, {"name": 1})
        if not g:
            return {"error": "Unknown client. Call get_client_groups and pass its id."}
        name = g.get("name")
    direction = "above" if metric in DROP_METRICS else "below"
    rule = {"user_id": user_id, "metric": metric, "threshold": threshold, "direction": direction,
            "client_group_id": group_id, "client_name": name, "rep": (rep or "").strip() or None, "active": True}
    draft_id = "cad_" + uuid.uuid4().hex[:12]
    await db[CALL_ALERT_DRAFTS].insert_one({"_id": draft_id, "user_id": user_id, "rule": rule,
                                            "rule_id": "car_" + uuid.uuid4().hex[:12], "turn": _turn_hash(),
                                            "created_at": datetime.utcnow()})
    who = f"rep {rule['rep']}" if rule["rep"] else name
    return {"preview": f"Flag {who} when {ALERT_METRICS[metric]} is {direction} {threshold:g}.",
            "confirm_id": draft_id,
            "note": "Nothing is saved yet. Show the preview; when the owner says yes, call create_call_alert "
                    "again with only confirm_id."}


async def list_call_alerts(db, user_id, **_):
    rows = await db[CALL_ALERTS].find({"user_id": user_id, "active": True}, {"user_id": 0}).to_list(100)
    return {"alerts": [{"id": r["_id"], **{k: v for k, v in r.items() if k not in ("_id", "created_at")}}
                       for r in rows],
            "defaults": "Without rules of its own, the daily check flags: calls down 50%+ week on week (20+ calls "
                        "before), reach under 50% (10+ new leads), a rep's answer rate down 10+ points (50+ calls), "
                        "talk time down 40%+, and speed to lead over the setup's target (5+ leads)."}


async def delete_call_alert(db, user_id, alert_id, **_):
    res = await db[CALL_ALERTS].update_one({"_id": alert_id, "user_id": user_id}, {"$set": {"active": False}})
    return {"ok": bool(res.modified_count)} if res.matched_count else {"error": "No such call alert."}


# ── registration ──────────────────────────────────────────────────────────────

READ_TOOLS = ("get_rep_stats", "get_lead_reach", "get_bookings_by_rep_and_ad", "get_uncalled_leads",
              "get_objection_patterns", "get_call_grades", "get_call_rubric", "list_call_alerts")
WRITE_TOOLS = ("grade_calls", "set_call_rubric", "draft_follow_ups", "create_call_alert", "delete_call_alert")

_WINDOW = {
    "preset": {"type": "string", "description": "today, yesterday, last_7d, last_14d, last_30d, this_month, "
                                                "last_month, this_quarter, last_quarter, this_year, maximum."},
    "start_date": {"type": "string", "description": "Explicit first day, YYYY-MM-DD (overrides preset)."},
    "end_date": {"type": "string", "description": "Explicit last day, inclusive. Default start_date."},
}
_GROUPS = {"group_ids": {"type": "array", "items": {"type": "string"}, "description": "Client group ids. Default: every client."}}


def _obj(props: dict, required=()) -> dict:
    return {"type": "object", "properties": props, "required": list(required)}


SPECS = {
    "get_rep_stats": (
        "Per rep (Hot Prospector member): calls, answered, answer rate, talk time and bookings for a window, and "
        "the change against the window before. Without group_ids it is the Members tab's own data (Hot "
        "Prospector's answered and appointments, across every client); with group_ids it is those clients' "
        "call log (answered = 30s+) and bookings as the owner defined them. Use it for any question about "
        "callers, reps, agents or 'who'.",
        _obj({**_WINDOW, **_GROUPS, "trend": {"type": "boolean", "description": "Compare with the window before. Default true."}}),
        get_rep_stats),
    "get_lead_reach": (
        "Reach per client: new leads in the window and how many got at least one call, lowest first, every "
        "active client with a call centre included (0% too). The one definition of 'called' and 'reach'.",
        _obj({"preset": _WINDOW["preset"], **_GROUPS}), get_lead_reach),
    "get_bookings_by_rep_and_ad": (
        "Booked and closed (the owner's definitions from your setup, a tag or stage, never 'won') for contacts "
        "added in the window, by the rep who last called each one and by the ad they came from.",
        _obj({**_WINDOW, **_GROUPS}), get_bookings_by_rep_and_ad),
    "get_uncalled_leads": (
        "New leads no rep has called yet, oldest first, per client with reach. One client (group_id) lists the "
        "leads themselves.",
        _obj({"group_id": {"type": "string"}, "since": {"type": "string", "description": "YYYY-MM-DD: leads added since."},
              "preset": _WINDOW["preset"]}), get_uncalled_leads),
    "draft_follow_ups": (
        "Draft a follow-up for each of one client's uncalled leads from your message ({first_name} is filled "
        "in). It only proposes: the drafts go to Sales Coach's Suggestions for the owner, and nothing is sent.",
        _obj({"group_id": {"type": "string"}, "message": {"type": "string"},
              "contact_ids": {"type": "array", "items": {"type": "string"}},
              "since": {"type": "string"}, "preset": _WINDOW["preset"],
              "channel": {"type": "string", "enum": ["sms", "email", "call_script"]}},
             ["group_id", "message"]), draft_follow_ups),
    "get_objection_patterns": (
        "The objections leads raised, grouped, from calls already analysed or graded: how often each came up, "
        "the booking rate on those calls, and 2-3 quotes. Free. One client or every client.",
        _obj({"group_id": {"type": "string"}, **_WINDOW}), get_objection_patterns),
    "grade_calls": (
        "Grade one client's already-transcribed calls against the agency rubric (opening, discovery, objection "
        "handling, booking attempt, compliance, or the owner's own): per-call and per-rep scores, each with a "
        "quote from the call. Skips calls under 2 minutes and calls that did not reach the lead. Costs credits: "
        "call it first without confirmed to get the scope and cost, ask the owner how many calls, and only then "
        "call with confirmed=true.",
        _obj({"group_id": {"type": "string"}, "agent_name": {"type": "string", "description": "One rep."}, **_WINDOW,
              "limit": {"type": "integer", "description": "1-15"}, "confirmed": {"type": "boolean"}}, ["group_id"]),
        grade_calls),
    "get_call_grades": (
        "Grades already made: per rep averages per criterion, a weekly trend, and the lowest calls with their "
        "quotes. Free.",
        _obj({"group_id": {"type": "string"}, "agent_name": {"type": "string"}, **_WINDOW,
              "limit": {"type": "integer"}}), get_call_grades),
    "get_call_rubric": ("The agency's call rubric (criteria and what a good call does).", _obj({}), get_call_rubric),
    "set_call_rubric": (
        "Replace the agency's call rubric when the owner asks: the full list of criteria, each {key, label, good}.",
        _obj({"criteria": {"type": "array", "items": {"type": "object", "properties": {
            "key": {"type": "string"}, "label": {"type": "string"}, "good": {"type": "string"}}}}}, ["criteria"]),
        set_call_rubric),
    "create_call_alert": (
        "A threshold the daily call check watches, per client (calls, calls_drop_pct, reach_pct, "
        "speed_to_lead_minutes) or per rep (answer_rate, answer_rate_drop_pts, talk_min_drop_pct). The first call "
        "previews it; call again with only confirm_id after the owner's yes.",
        _obj({"metric": {"type": "string", "enum": sorted(ALERT_METRICS)}, "threshold": {"type": "number"},
              "group_id": {"type": "string"}, "rep": {"type": "string"}, "confirm_id": {"type": "string"}}),
        create_call_alert),
    "list_call_alerts": ("The call alert thresholds in force, and the defaults.", _obj({}), list_call_alerts),
    "delete_call_alert": ("Turn off a call alert threshold (its id from list_call_alerts).",
                          _obj({"alert_id": {"type": "string"}}, ["alert_id"]), delete_call_alert),
}


def register_coach_tools(tool_registry=None):
    from ai.tools.registry import registry
    reg = tool_registry or registry
    for name, (description, parameters, executor) in SPECS.items():
        reg.register(name=name, description=description, parameters=parameters, executor=executor)
