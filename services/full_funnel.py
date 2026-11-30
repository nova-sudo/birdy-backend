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

WINS_LABEL = "Won (wins in the window)"
STAGES = (
    ("impressions", "Impressions"), ("clicks", "Clicks"), ("leads", "Leads"),
    ("tracked_leads", "Leads matched in Birdy"), ("contacted", "Contacted"), ("booked", "Booked"), ("showed", "Showed"), ("won", "Won (of these leads)"),
)
CRM_STAGES = ("contacted", "booked", "showed", "won")


def default_window(start: str | None, end: str | None) -> tuple[str, str]:
    """(start, end): end defaults to yesterday (today is still filling in), start to DEFAULT_DAYS before."""
    from core.constants import agency_yesterday
    e = date.fromisoformat(end) if end else agency_yesterday()
    s = date.fromisoformat(start) if start else e - timedelta(days=DEFAULT_DAYS - 1)
    if s > e:
        raise ValueError("start_date is after end_date")
    return s.isoformat(), e.isoformat()


def money(value: float | None, currency: str | None) -> str | None:
    from ai.suggestions.agents.useless_ad_purger import _symbol
    if value is None:
        return None
    return f"{_symbol(currency)}{value:,.0f}" if abs(value) >= 100 else f"{_symbol(currency)}{value:,.2f}"


def stages_from(counts: dict, labels: dict | None = None) -> tuple[list[dict], dict | None]:
    """[{key, label, count, from_previous_pct, lost}] for the stages that have data, and the biggest leak: the
    step after the lead (contacted, booked, showed, won) keeping the smallest share of the one before it."""
    rows, prev, leak = [], None, None
    for key, label in STAGES:
        label = (labels or {}).get(key, label)
        n = counts.get(key)
        if n is None:
            continue
        row = {"key": key, "label": label, "count": n}
        if prev is not None and prev["count"] and not (key == "won" and n > prev["count"]):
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
        # One wins figure (QA4 D4: check_targets said 4 wins, the funnel's Won stage 3, and the answer quoted the
        # stage): the Won stage IS the wins check_targets gives, opportunities won in the window. The window's own
        # leads that are won now stay a separate figure (won_from_window_leads), never a stage called Won.
        w = await wins_in_window(db, user_id, docs.get(gid) or {"id": gid}, start, end, live=single)
        cohort_won = counts.get("won")
        as_wins = w["wins"] is not None and cohort_won is not None
        if as_wins:
            counts["won"] = int(w["wins"])
        stages, leak = stages_from(counts, {"won": WINS_LABEL} if as_wins else None)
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
        if w["wins"] is not None:
            row["wins"] = w["wins"]
            row["wins_source"] = w["source"]
            if cohort_won is not None:
                row["won_from_window_leads"] = cohort_won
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
            "wins_definition": ("wins: GoHighLevel opportunities marked won in the window, whenever the lead arrived: "
                                "the figure check_targets gives, and the Won stage when wins could be read (one "
                                "number; quote it for 'how many wins'). won_from_window_leads is a different "
                                "figure (the window's own leads that are won now): never call it wins."),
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


# ── QA3 G2: the leak against the previous period, and the answer's table ─────

_STEP_KEYS = CRM_STAGES   # the steps a leak is judged on (see stages_from)


def _short(day: str) -> str:
    d = date.fromisoformat(day)
    return f"{d.day} {d.strftime('%b')}"


def _span(start: str, end: str) -> str:
    if start == end:
        return _short(start)
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    return f"{s.day}–{_short(end)}" if (s.year, s.month) == (e.year, e.month) else f"{_short(start)}–{_short(end)}"


def previous_window(start: str, end: str) -> tuple[str, str]:
    """The same number of days just before [start, end]."""
    s, e = date.fromisoformat(start), date.fromisoformat(end)
    days = (e - s).days + 1
    return (s - timedelta(days=days)).isoformat(), (s - timedelta(days=1)).isoformat()


def _pct(now, before) -> str:
    if before in (None, 0) or now is None:
        return "new" if (now and before == 0) else "n/a"
    return f"{(now - before) / before * 100:+.0f}%"


def leak_vs_previous(stages: list[dict], before: list[dict] | None) -> dict | None:
    """The step that got worst: the biggest fall in step rate (share kept of the stage before) against the
    previous period, in points. With no previous period, or when no step fell, the lowest step rate, saying
    so. {from, to, kept_pct, kept_pct_before, change_pts, basis} or None when no step has a rate."""
    prev = {s["key"]: s for s in before or []}
    steps = []
    for i, st in enumerate(stages):
        if st["key"] not in _STEP_KEYS or st.get("from_previous_pct") is None or i == 0:
            continue
        b = prev.get(st["key"])
        rate_before = (b or {}).get("from_previous_pct")
        # Only a like-for-like step: the same stage before it in both periods.
        if b is not None and before and [x["key"] for x in before].index(st["key"]) > 0:
            pb = before[[x["key"] for x in before].index(st["key"]) - 1]["key"]
            if pb != stages[i - 1]["key"]:
                rate_before = None
        steps.append({"from": stages[i - 1]["label"], "to": st["label"], "kept_pct": st["from_previous_pct"],
                      "kept_pct_before": rate_before, "lost": st.get("lost"),
                      "change_pts": (round(st["from_previous_pct"] - rate_before, 1)
                                     if rate_before is not None else None)})
    if not steps:
        return None
    fell = [s for s in steps if s["change_pts"] is not None and s["change_pts"] < 0]
    if fell:
        worst = min(fell, key=lambda s: s["change_pts"])
        return {**worst, "basis": "the biggest fall in step rate against the previous period"}
    worst = min(steps, key=lambda s: s["kept_pct"])
    compared = any(s["change_pts"] is not None for s in steps)
    return {**worst, "basis": ("no step rate fell against the previous period: this is the lowest step rate, "
                               "and it did not get worse" if compared else
                               "the lowest step rate (no previous period to compare)")}


def leak_text(leak: dict | None) -> str:
    if not leak:
        return "no step after the lead has data to judge"
    text = f"{leak['from']} → {leak['to']}, {leak['kept_pct']:g}% kept"
    if leak.get("kept_pct_before") is not None:
        text += f" (was {leak['kept_pct_before']:g}%, {leak['change_pts']:+g} pts)"
    return text


def funnel_table(stages: list[dict], before: list[dict] | None, start: str, end: str,
                 prev_start: str | None, prev_end: str | None) -> str:
    """The answer's funnel table as markdown, with its real headers: counts for both periods, the count's %
    change, and the step rates (share of the stage before) for both."""
    prev = {s["key"]: s for s in before or []}
    now_h, before_h = _span(start, end), (_span(prev_start, prev_end) if prev_start else None)
    if before_h:
        head = (f"| Stage | {now_h} | {before_h} | Change | Step rate {now_h} | Step rate {before_h} |\n"
                "|---|---|---|---|---|---|")
    else:
        head = f"| Stage | {now_h} | Step rate |\n|---|---|---|"
    lines = [head]
    for st in stages:
        rate = f"{st['from_previous_pct']:g}%" if st.get("from_previous_pct") is not None else "—"
        if before_h:
            b = prev.get(st["key"])
            bc = f"{b['count']:,}" if b else "—"
            brate = f"{b['from_previous_pct']:g}%" if b and b.get("from_previous_pct") is not None else "—"
            lines.append(f"| {st['label']} | {st['count']:,} | {bc} | {_pct(st['count'], (b or {}).get('count'))} "
                         f"| {rate} | {brate} |")
        else:
            lines.append(f"| {st['label']} | {st['count']:,} | {rate} |")
    return "\n".join(lines)


def answer_line(who: str, leak: dict | None, start: str, end: str) -> str:
    span = _span(start, end)
    if not leak:
        return f"**{who}'s funnel has no step after the lead to judge** for {span}."
    if leak["basis"].startswith("the biggest fall"):
        return (f"**{who}'s biggest leak is {leak['from']} → {leak['to']}**: {leak['kept_pct']:g}% kept in {span}, "
                f"down from {leak['kept_pct_before']:g}% ({leak['change_pts']:+g} pts).")
    if leak.get("kept_pct_before") is not None:
        return (f"**No step of {who}'s funnel got worse** in {span}; the lowest step is {leak['from']} → "
                f"{leak['to']} at {leak['kept_pct']:g}% kept (was {leak['kept_pct_before']:g}%).")
    return f"**{who}'s weakest step is {leak['from']} → {leak['to']}**: {leak['kept_pct']:g}% kept in {span}."


def with_previous(stages: list[dict], before: list[dict] | None, who: str, start: str, end: str,
                  prev_start: str | None, prev_end: str | None) -> dict:
    """The fields the funnel tool adds for the answer: leak (against the previous period), table, answer_line."""
    leak = leak_vs_previous(stages, before)
    return {"leak": leak, "leak_text": leak_text(leak),
            "previous_window": {"start": prev_start, "end": prev_end} if prev_start else None,
            "table": funnel_table(stages, before, start, end, prev_start, prev_end),
            "answer_line": answer_line(who, leak, start, end),
            "answer_note": ("Copy answer_line as the first line and `table` as the table, word for word. The leak is "
                            "`leak` only: never call another step a leak, and never call a step whose rate rose "
                            "a leak.")}
