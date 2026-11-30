"""
ai/tools/target_check_tools.py
------------------------------
`check_targets(client, month?)`: is a client on track against every target it has? (QA round 2, A2)

An agent said "on track" while the client had 4 wins against a target of 13, and "I don't have the exact number
of wins" when a tool had them. The verdict is computed here, per target, from the same reads the agents use:

  spend, leads, CPL       get_account_summary (this_month, or the calendar month asked)
  wins, won revenue       get_ghl_opp_stats_windowed (GoHighLevel opportunities won in the month)
  derived                 cpa = spend / wins, aov = won revenue / wins, conversion_rate = wins / leads

Count targets (monthly_wins, monthly_revenue, monthly_spend) are judged on the month-end pace, cost targets
(cpl, cpa) on the month so far, rates (conversion_rate, aov) on the month so far. The client is on track only
when every target it has is. `verdict_line` is the sentence to answer with.
"""

from __future__ import annotations

import calendar
import logging
from datetime import date, timedelta

from ai.tools.registry import registry

logger = logging.getLogger(__name__)

TOOL = "check_targets"
SPEND_BAND = (0.85, 1.10)      # monthly_spend is on track when the month-end pace lands in 85%..110% of it
IMPLAUSIBLE = 5                # a cost target 5x what the client achieves (or a fifth of it) is questioned

LABELS = {"cpl": "CPL", "cpa": "cost per win", "monthly_wins": "monthly wins", "monthly_revenue": "monthly revenue",
          "conversion_rate": "conversion rate (wins / leads)", "monthly_spend": "monthly spend", "aov": "average order value"}


def _money(v, cur) -> str:
    sym = {"GBP": "£", "USD": "$", "EUR": "€", "AUD": "A$", "CAD": "C$"}.get((cur or "").upper())
    return f"{sym}{v:,.2f}" if sym else f"{v:,.2f} {cur or ''}".strip()


def _fmt(key: str, v, cur) -> str:
    if v is None:
        return "n/a"
    if key in ("cpl", "cpa", "monthly_revenue", "monthly_spend", "aov"):
        return _money(v, cur)
    if key == "conversion_rate":
        return f"{v * 100:.1f}%"
    return f"{v:g}" if isinstance(v, (int, float)) and float(v).is_integer() else f"{v:,.1f}"


def _rate(v):
    """conversion_rate is stored as a fraction (0.1); a percent typed as 10 is read as 10%."""
    v = float(v)
    return v / 100 if v > 1 else v


async def _resolve(db, user_id: str, client: str) -> tuple[dict | None, str | None]:
    from ai.tools.group_tools import match_groups
    q = str(client or "").strip()
    if not q:
        return None, "Pass client: the client's group id or name."
    proj = {"_id": 0, "id": 1, "name": 1, "targets": 1, "ad_account_currency": 1, "ghl_location_id": 1}
    group = await db["client_groups"].find_one({"user_id": user_id, "id": q}, proj)
    if group:
        return group, None
    groups = await db["client_groups"].find({"user_id": user_id}, proj).to_list(None)
    hits = match_groups(groups, q)
    if len(hits) == 1:
        return hits[0], None
    if hits:
        return None, "Several clients match: " + ", ".join(f"{g.get('name')} ({g.get('id')})" for g in hits[:8])
    return None, f"No client matches {q!r}."


def _month(month: str | None, today: date) -> tuple[str, date, date, bool] | None:
    m = str(month or "").strip() or today.strftime("%Y-%m")
    try:
        y, mo = int(m[:4]), int(m[5:7])
        first = date(y, mo, 1)
    except (ValueError, IndexError):
        return None
    last = date(y, mo, calendar.monthrange(y, mo)[1])
    current = first <= today <= last
    if first > today:
        return None
    return m, first, last, current


async def check_targets(db, user_id, mongo_client=None, client=None, group_id=None, group_ids=None, month=None,
                        **_):
    from services import client_targets
    from ai.tools.summary_tools import get_account_summary
    if not client and group_ids:
        client = group_ids[0] if isinstance(group_ids, list) and group_ids else group_ids
    group, err = await _resolve(db, user_id, client or group_id)
    if err:
        return {"tool": TOOL, "error": err}
    from core.constants import agency_today
    today = agency_today()
    span = _month(month, today)
    if span is None:
        return {"tool": TOOL, "error": "month must be YYYY-MM, this month or earlier."}
    m, first, last, current = span
    targets = client_targets.clean(group.get("targets"))
    name = group.get("name")
    base = {"tool": TOOL, "client": name, "client_group_id": group["id"], "month": m}
    if not targets:
        return {**base, "overall": "no_targets", "targets": [],
                "verdict_line": f"{name} has no targets set, so there is nothing to be on or off track against."}

    # This month is the 1st to yesterday, the window the funnel and every other tool use, so wins are one number
    # (QA4 D4). On the 1st there is no complete day yet, so it is today so far.
    preset = (("mtd" if today.day > 1 else "today") if current else m)
    summary = await get_account_summary(db, user_id, preset=preset, group_ids=[group["id"]])
    row = next(iter(summary.get("groups") or []), {}) if isinstance(summary, dict) else {}
    window = (summary or {}).get("window") or {}
    cur = row.get("currency") or group.get("ad_account_currency")
    spend, leads, cpl = row.get("spend"), row.get("leads"), row.get("cpl")
    end = min(last, today - timedelta(days=1)) if current and today.day > 1 else min(last, today)
    opp_end = end.isoformat()
    wins = revenue = None
    notes = []
    if group.get("ghl_location_id"):
        # The one wins figure every tool gives (W2): opportunities won in the window.
        from ai.tools.ghl_tools import wins_in_window
        w = await wins_in_window(db, user_id, group, first.isoformat(), opp_end)
        if w["wins"] is not None:
            wins, revenue = w["wins"], w["won_revenue"]
        else:
            notes.append(f"Wins could not be read: {w['source']}.")
    else:
        notes.append("No GoHighLevel location is linked, so there are no wins to check.")

    days_in = (last - first).days + 1
    elapsed = (end - first).days + 1
    pace = days_in / elapsed if current and elapsed else 1.0
    actual = {
        "cpl": cpl, "monthly_spend": spend, "monthly_wins": wins, "monthly_revenue": revenue,
        "cpa": round(spend / wins, 2) if spend is not None and wins else None,
        "aov": round(revenue / wins, 2) if revenue is not None and wins else None,
        "conversion_rate": round(wins / leads, 4) if wins is not None and leads else None,
    }
    rows, off, unknown = [], [], []
    for key, goal in targets.items():
        goal = _rate(goal) if key == "conversion_rate" else float(goal)
        now = actual.get(key)
        row_out = {"target": key, "label": LABELS.get(key, key), "goal": goal, "actual": now}
        if now is None:
            row_out["status"] = "no_data"
            unknown.append(key)
        elif key in ("monthly_wins", "monthly_revenue"):
            proj = round(now * pace, 2)
            row_out.update(projected_month_end=proj, status="on_track" if proj >= goal else "off_track")
        elif key == "monthly_spend":
            proj = round(now * pace, 2)
            lo, hi = SPEND_BAND
            row_out.update(projected_month_end=proj,
                           status="on_track" if goal * lo <= proj <= goal * hi else "off_track")
        elif key in ("cpl", "cpa"):
            row_out["status"] = "on_track" if now <= goal else "off_track"
            if goal and now and (goal >= IMPLAUSIBLE * now or now >= IMPLAUSIBLE * goal):
                row_out["question_target"] = (f"The {LABELS[key]} target {_fmt(key, goal, cur)} is far from what "
                                              f"{name} achieves ({_fmt(key, now, cur)}): ask the owner if it is right.")
        else:   # conversion_rate, aov: higher is better
            row_out["status"] = "on_track" if now >= goal else "off_track"
        if row_out["status"] == "off_track":
            off.append(row_out)
        rows.append(row_out)

    def says(r):
        txt = f"{r['label']} {_fmt(r['target'], r['actual'], cur)} vs target {_fmt(r['target'], r['goal'], cur)}"
        if "projected_month_end" in r:
            txt += f" (month-end pace {_fmt(r['target'], r['projected_month_end'], cur)})"
        return txt

    period = f"{first.isoformat()} to {end.isoformat()}"
    if off:
        overall = "off_track"
        line = f"{name} is off track on {len(off)} of {len(rows)} targets ({period}): " + "; ".join(says(r) for r in off) + "."
    elif unknown:
        overall = "unknown"
        line = (f"{name} can't be called on track: no figure for " + ", ".join(LABELS.get(k, k) for k in unknown)
                + f" ({period}). The rest are on track: " + "; ".join(says(r) for r in rows if r["status"] == "on_track") + ".")
    else:
        overall = "on_track"
        line = f"{name} is on track on all {len(rows)} targets ({period}): " + "; ".join(says(r) for r in rows) + "."
    return {**base, "window": {"start": first.isoformat(), "end": end.isoformat(),
                               "figures_through": window.get("end") or end.isoformat()},
            "currency": cur, "overall": overall, "verdict_line": line, "targets": rows,
            "figures": {"spend": spend, "leads": leads, "cpl": cpl, "wins": wins, "won_revenue": revenue},
            **({"notes": notes} if notes else {}),
            "basis": ("Every target the client has, checked here. Counts (wins, revenue, spend) are judged on the "
                      "month-end pace (so far x days in month / days elapsed); CPL and cost per win on the month so "
                      "far; conversion rate = wins / leads. On track only when every target is. Answer with "
                      "verdict_line and quote these figures; never call the client on track otherwise.")}


def register_target_check_tools(reg=registry):
    reg.register(
        TOOL,
        "Is a client on track against its targets this month (or a past month)? Checks every target the client "
        "has (CPL, monthly wins, monthly revenue, conversion rate, monthly spend, cost per win, AOV) against the "
        "month's figures and its month-end pace, and returns a per-target status, an overall verdict and the "
        "verdict_line to answer with. Use it for any 'on track' or 'hitting targets' question.",
        {"type": "object", "properties": {
            "client": {"type": "string", "description": "The client's group id or name."},
            "month": {"type": "string", "description": "YYYY-MM. Default this month."},
        }, "required": ["client"]},
        check_targets,
    )
