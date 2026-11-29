"""
services/full_funnel.py
-----------------------
The whole funnel for one client or the agency, from whatever data exists (QA round 2, D7):

  impressions -> clicks -> leads (Meta)  ->  matched -> contacted -> booked -> showed -> won (CRM and calls)

The `funnel` tool used to be the landing-page funnel only (views, form starts, opt-ins). For a client whose
leads come from Instant Forms or a form tool that posts straight to GoHighLevel, it answered "no landing page
activity" and the model filled the gap with opportunity totals ("Won Revenue: $1,396" for a GBP client).
Now the Meta and CRM stages are always built; the landing-page stages are added when they exist.

Meta stages are the same window figures every other tool gives (ai/tools/period_windows.client_totals, in the
owner's currency). The CRM stages follow the leads that arrived in the window (services/ad_leads), with their
state now, classified the same way as get_lead_quality_by_ad (ai/tools/buyer_tools.lead_states).
"""

from __future__ import annotations

from datetime import date, timedelta

DEFAULT_DAYS = 7
MAX_CLIENT_ROWS = 12

STAGES = (
    ("impressions", "Impressions"), ("clicks", "Clicks"), ("leads", "Leads"),
    ("tracked_leads", "Leads matched in Birdy"), ("contacted", "Contacted"), ("booked", "Booked"), ("showed", "Showed"), ("won", "Won (of these leads)"),
)
CRM_STAGES = ("contacted", "booked", "showed", "won")


def default_window(start: str | None, end: str | None) -> tuple[str, str]:
    """(start, end): end defaults to yesterday (today is still filling in), start to DEFAULT_DAYS before."""
    e = date.fromisoformat(end) if end else date.today() - timedelta(days=1)
    s = date.fromisoformat(start) if start else e - timedelta(days=DEFAULT_DAYS - 1)
    if s > e:
        raise ValueError("start_date is after end_date")
    return s.isoformat(), e.isoformat()


def money(value: float | None, currency: str | None) -> str | None:
    from ai.suggestions.agents.useless_ad_purger import _symbol
    if value is None:
        return None
    return f"{_symbol(currency)}{value:,.0f}" if abs(value) >= 100 else f"{_symbol(currency)}{value:,.2f}"


def stages_from(counts: dict) -> tuple[list[dict], dict | None]:
    """[{key, label, count, from_previous_pct, lost}] for the stages that have data, and the biggest leak: the
    step after the lead (contacted, booked, showed, won) keeping the smallest share of the one before it."""
    rows, prev, leak = [], None, None
    for key, label in STAGES:
        n = counts.get(key)
        if n is None:
            continue
        row = {"key": key, "label": label, "count": n}
        if prev is not None and prev["count"]:
            kept = 100 * n / prev["count"]
            row["from_previous_pct"] = round(kept, 1)
            row["lost"] = max(0, prev["count"] - n)
            # Ad steps keep a few percent by nature (CTR, click-to-lead rate) and leads -> matched is matching
            # coverage, so a leak is judged on the steps after the lead, where a lead is lost.
            if key in CRM_STAGES and (leak is None or kept < leak["kept_pct"]):
                leak = {"from": prev["label"], "to": label, "kept_pct": round(kept, 1), "lost": row["lost"]}
        rows.append(row)
        prev = row
    return rows, leak


async def _crm_counts(db, user_id, mongo_client, group_ids, start, end) -> tuple[dict, dict, dict]:
    """({group_id: {tracked_leads, contacted, booked, showed, won, revenue}}, definitions, notes)."""
    from ai.tools.buyer_tools import lead_states
    from services.ad_leads import fetch_ad_leads
    leads = await fetch_ad_leads(user_id, group_ids or None, start, end, mongo_client)
    states, booked_def, closed_def = await lead_states(db, user_id, leads)
    out: dict = {}
    for l, st in zip(leads, states):
        gid = l.get("client_group_id") or l.get("group_id")
        if not gid:
            continue
        c = out.setdefault(gid, {"tracked_leads": 0, "contacted": 0, "booked": 0, "showed": 0, "won": 0,
                                 "revenue": 0.0})
        c["tracked_leads"] += 1
        c["contacted"] += 1 if st["called"] else 0
        for k in ("booked", "showed", "won"):
            c[k] += 1 if st[k] else 0
        c["revenue"] += st["revenue"]
    defs = {"contacted": "at least one call to the lead (Hot Prospector)",
            "booked": booked_def or "an appointment / booked stage or tag (no booked definition in setup)",
            "showed": "a stage or tag named showed / show / attended",
            "won": closed_def or "a won opportunity"}
    return out, defs, {}


async def build(db, user_id, mongo_client, group_ids: list[str] | None, start: str, end: str,
                groups_meta: dict | None = None) -> dict:
    """{window, clients: [{group_id, group_name, currency, stages, biggest_leak, won_revenue, ...}], totals?}."""
    from ai.suggestions.agents.useless_ad_purger import resolve_currency
    from ai.tools import period_windows as pw
    meta_rows, meta, served, errors = await pw.client_totals(db, user_id, start, end, group_ids)
    crm, defs, _ = await _crm_counts(db, user_id, mongo_client, list(meta) if group_ids else None, start, end)
    # Contacted counts Hot Prospector calls: a client without it has no contact data, not a 0% step.
    docs = {g["id"]: g async for g in db["client_groups"].find(
        {"user_id": user_id, "id": {"$in": list(meta)}},
        {"_id": 0, "id": 1, "hotprospector_group_id": 1, "call_log_provider": 1, "ghl_location_id": 1,
         "ghl_opp_cache": 1})}
    dialler = {gid: bool(g.get("hotprospector_group_id")) and g.get("call_log_provider") != "none"
               for gid, g in docs.items()}
    # Wins, the one figure check_targets gives too (QA3 W2): opportunities won in the window. One client may be
    # read live; the agency view uses the cached window only.
    from ai.tools.ghl_tools import wins_in_window
    single = len(meta) == 1
    clients = []
    for gid, m in meta.items():
        t = meta_rows.get(gid)
        c = crm.get(gid) or {}
        counts = {}
        if t is not None:
            counts.update(impressions=int(t["impressions"]), clicks=int(t["clicks"]), leads=int(t["leads"]))
        if c.get("tracked_leads"):
            counts.update({k: c[k] for k in ("tracked_leads", *CRM_STAGES)})
            if not dialler.get(gid) or (not c["contacted"] and (c["booked"] or c["won"])):
                counts.pop("contacted")
            if not c["showed"] and c["won"]:
                # Wins with nobody "showed": attendance isn't tracked here, so it is no stage (not a 100% leak).
                counts.pop("showed")
        stages, leak = stages_from(counts)
        cur = (await resolve_currency(db, user_id, {"id": gid, "ad_account_currency": m.get("currency"),
                                                    "facebook_cache": {"currency": m.get("currency")}})
               if m.get("currency") else await resolve_currency(db, user_id, {"id": gid}))
        row = {"group_id": gid, "group_name": m.get("name"), "currency": cur, "stages": stages,
               "biggest_leak": leak, "tracked_leads": c.get("tracked_leads", 0)}
        if c.get("tracked_leads") and "showed" not in counts:
            row["showed_note"] = "No stage or tag marks who showed up, so Showed is left out."
        if c.get("tracked_leads") and "contacted" not in counts:
            row["contacted_note"] = "No call data for this client (no Hot Prospector), so Contacted is left out."
        if t is not None:
            row["spend"] = t["spend"]
            row["spend_text"] = money(t["spend"], cur)
        w = await wins_in_window(db, user_id, docs.get(gid) or {"id": gid}, start, end, live=single)
        if w["wins"] is not None:
            row["wins"] = w["wins"]
            row["wins_source"] = w["source"]
        if c.get("won"):
            row["won_revenue"] = round(c["revenue"], 2)
            row["won_revenue_text"] = money(c["revenue"], cur)
        if not c.get("tracked_leads"):
            row["crm_note"] = ("No leads from this window reached Birdy's lead list (Meta forms, GoHighLevel or the "
                               "tracking script), so contacted / booked / showed / won can't be counted.")
        clients.append(row)
    clients.sort(key=lambda r: -max([s["count"] for s in r["stages"] if s["key"] == "leads"] or [0]))
    return {"window": {"start": start, "end": end, **({"source": served.get("source")} if served else {})},
            "clients": clients, "definitions": defs, **({"errors": errors} if errors else {}),
            "wins_definition": ("wins: GoHighLevel opportunities marked won in the window, whenever the lead arrived "
                                "(the figure check_targets gives; quote it for 'how many wins'). The Won stage is "
                                "different: the window's leads that are won now, so it can be lower."),
            "basis": ("Meta stages: the window's impressions, clicks and leads (Meta's count). CRM stages: the leads "
                      "that arrived in the window and Birdy could match (tracked_leads, which can be fewer than "
                      "Meta's leads), with their state now; recent leads have had less time to book. "
                      "from_previous_pct is the share of the stage before; biggest_leak is the worst step after "
                      "the lead (clicks -> leads is the conversion rate, read it from the stages). Money is in each client's currency (spend_text, won_revenue_text): quote those.")}


def compact(row: dict) -> dict:
    """One short line a client for the agency view: stage counts by key, the leak as text, money as text."""
    out = {"client": row.get("group_name"), "group_id": row.get("group_id"),
           **{st["key"]: st["count"] for st in row.get("stages") or [] if st["key"] not in ("impressions",)}}
    leak = row.get("biggest_leak")
    if leak:
        out["leak"] = f"{leak['from']} -> {leak['to']}: {leak['kept_pct']:g}% kept"
    for k in ("spend_text", "won_revenue_text"):
        if row.get(k):
            out[k] = row[k]
    if row.get("wins") is not None:
        out["wins"] = row["wins"]
    return out


def agency_totals(rows: list[dict]) -> dict:
    """Stage counts summed over every client (counts add up across currencies; money does not)."""
    sums: dict = {}
    for r in rows:
        for st in r.get("stages") or []:
            sums[st["key"]] = sums.get(st["key"], 0) + st["count"]
    for key in ("contacted", "showed"):
        # Not tracked for some clients: a sum over the others would read as a leak.
        if any(key not in {st["key"] for st in r.get("stages") or []} and r.get("tracked_leads") for r in rows):
            sums.pop(key, None)
    stages, leak = stages_from(sums)
    return {"stages": stages, "biggest_leak": leak}
