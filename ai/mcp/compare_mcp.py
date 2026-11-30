"""
ai/mcp/compare_mcp.py
----------------------
The compare_periods tool, registered onto the shared FastMCP server
(ai/mcp/server.py) served over the Model Context Protocol, mounted into the
main FastAPI app at /mcp (see main.py). This is a real MCP server —
reachable by external MCP clients (Claude Desktop, Claude Code, etc.), not
just Birdy's own orchestrator.

Business logic here is a straight port of ai/tools/compare_tools.py — see
that module for the (unchanged, still-registered) fallback path used by the
orchestrator if the MCP path is unavailable.
"""

import math

from core.database import get_db
from core.mongo_client import get_shared_mongo_client
from ai.tools.derived_metrics import enrich, _safe_float
from ai.config import MAX_RESULT_ITEMS
from ai.mcp.access import READ
from ai.mcp.cards import card
from ai.mcp.server import mcp, current_user_id as _current_user_id

_PRESET_LIST = (
    "maximum, today, yesterday, this_week_mon_today, last_7d, last_14d, "
    "last_30d, this_month, last_month, this_quarter, last_quarter, this_year, last_year"
)

_COMPARE_METRICS = [
    "spend", "impressions", "clicks", "reach", "results",
    "total_leads", "cpm", "cpc", "ctr",
]

_COMPARE_PERIODS_DESCRIPTION = (
    "Compare two periods per client with absolute and percentage change for each metric. Name the window with "
    "`period` and the server picks both windows: period='mtd' (or 'this_month_vs_last') for 'this month so far vs "
    "last month' (1st to yesterday against the same days of last month), 'last_week' for last week (Mon-Sun) vs "
    "the week before, 'this_week' for this week so far vs the same days last week, 'last_7d' for the last 7 days "
    "vs the 7 before. Never work the dates out yourself. Two presets (preset_a the baseline, preset_b the "
    "comparison) or two explicit windows (start_a..end_a, start_b..end_b) also work; windows that share days are "
    "never compared: the later one is compared with the window just before it, and `note` says so. Quote the "
    "dates from label_a / label_b / dates_line. "
    "Use when the user says 'vs', 'compared to', 'change from', etc. "
    "cpl is spend / results (Meta's lead count), the same CPL every other tool gives; total_leads is the "
    "leads Birdy collected, which can differ by a few. "
    "Each client and the overall total also have cpl_drivers, which splits the CPL change into what moved it: "
    "cpm (cost per 1,000 impressions), ctr (clicks per impression) and lead_rate (leads per click). Each step "
    "has from, to and effect (its share of the CPL change, in money; the effects add up to the change), and "
    "biggest names the step with the largest effect. cpl_drivers is null when either period has no leads, "
    "clicks or impressions. Use it to answer 'why did CPL change?'. "
    f"Valid presets: {_PRESET_LIST}."
)


_DRIVERS = (("cpm", "CPM"), ("ctr", "CTR"), ("lead_rate", "Lead rate"))


def _cpl_drivers(a: dict, b: dict) -> dict | None:
    """Split the CPL change from a to b into CPM, CTR and lead-rate steps.

    CPL = spend/impressions x impressions/clicks x clicks/leads, so ln(CPL_b/CPL_a) is the sum of the three
    factors' log ratios; each step gets that share of the money change (they add up exactly). A higher CTR or
    lead rate lowers CPL, so those effects have the opposite sign to their own change.
    """
    def parts(r):
        # Meta's results, the same lead count the CPL itself is built on (see derived_metrics.enrich).
        leads_key = "results" if r.get("results") is not None else "total_leads"
        imp, clk, leads, spend = (_safe_float(r.get(k)) or 0 for k in ("impressions", "clicks", leads_key, "spend"))
        if min(imp, clk, leads, spend) <= 0:
            return None
        return {"cpl": spend / leads, "cpm": spend / imp * 1000, "ctr": clk / imp * 100, "lead_rate": leads / clk * 100}

    pa, pb = parts(a), parts(b)
    if not pa or not pb:
        return None
    total = pb["cpl"] - pa["cpl"]
    logs = {"cpm": math.log(pb["cpm"] / pa["cpm"]), "ctr": math.log(pa["ctr"] / pb["ctr"]),
            "lead_rate": math.log(pa["lead_rate"] / pb["lead_rate"])}
    whole = sum(logs.values())
    steps = [{"key": k, "label": label, "from": round(pa[k], 2), "to": round(pb[k], 2),
              "effect": round(total * logs[k] / whole, 2) if abs(whole) > 1e-9 else 0.0} for k, label in _DRIVERS]
    return {"from": round(pa["cpl"], 2), "to": round(pb["cpl"], 2), "steps": steps,
            "biggest": max(steps, key=lambda st: abs(st["effect"]))["key"] if abs(total) > 0.005 else None}


def _compute_changes(a: dict, b: dict) -> dict:
    """Compute delta and pct_change for each metric between two enriched dicts."""
    changes = {}
    all_keys = _COMPARE_METRICS + ["cpl", "conversion_rate", "frequency", "cost_per_result"]
    for key in all_keys:
        val_a = _safe_float(a.get(key))
        val_b = _safe_float(b.get(key))

        delta = None
        pct = None
        if val_a is not None and val_b is not None:
            delta = round(val_b - val_a, 4)
            if val_a != 0:
                pct = round((delta / val_a) * 100, 2)

        changes[key] = {"value_a": val_a, "value_b": val_b, "delta": delta, "pct_change": pct}
        if key == "spend" and val_a and val_a > 0 and val_b is not None and val_b <= 0:
            # Spend that went to zero is "stopped", never "-100%" (QA4 D13).
            changes[key].update(pct_change=None, stopped=True, text="stopped")
        elif val_a is not None and val_b is not None:
            from ai.tools.period_windows import pct_text
            changes[key]["text"] = pct_text(val_b, val_a)
    return changes


@mcp.tool(description=_COMPARE_PERIODS_DESCRIPTION, **READ, meta=card("scorecard"))
async def compare_periods(preset_a: str | None = None, preset_b: str | None = None,
                          group_ids: list[str] | None = None, start_a: str | None = None, end_a: str | None = None,
                          start_b: str | None = None, end_b: str | None = None,
                          period: str | None = None) -> dict:
    """
    Args:
        period: One window by name, compared with the window before it, both worked out by the server: mtd or
            this_month_vs_last (this month so far vs the same days of last month), last_week, this_week,
            last_7d, last_14d, last_30d, last_month, yesterday, today. Use it instead of presets or dates.
        preset_a: Baseline (older) preset.
        preset_b: Comparison (current) preset.
        group_ids: Filter to specific group IDs. Omit for all groups.
        start_a: Baseline (earlier) window's first day, YYYY-MM-DD. Use start_a/end_a/start_b/end_b instead of
            presets for any two windows; they must not overlap.
        end_a: Baseline window's last day, YYYY-MM-DD (inclusive).
        start_b: Comparison (later) window's first day, YYYY-MM-DD.
        end_b: Comparison window's last day, YYYY-MM-DD (inclusive).
    """
    user_id = _current_user_id()
    db = get_db(get_shared_mongo_client())

    # Rows for two presets or two explicit windows (one copy, ai/tools/compare_tools.gather_pair).
    from ai.tools.compare_tools import gather_pair, window_text_for
    rows, header, err = await gather_pair(db, user_id, preset_a, preset_b, group_ids, start_a, end_a, start_b, end_b,
                                          period=period)
    if err:
        return {"error": err}

    per_group = []
    totals_a = {"spend": 0, "impressions": 0, "clicks": 0, "reach": 0, "results": 0, "total_leads": 0}
    totals_b = {**totals_a}

    for g in rows:
        row_a, row_b = g["period_a"], g["period_b"]
        both = row_a is not None and row_b is not None
        if row_a is not None:
            enrich(row_a)
        if row_b is not None:
            enrich(row_b)

        per_group.append({
            **g,
            "changes": _compute_changes(row_a, row_b) if both else None,
            "cpl_drivers": _cpl_drivers(row_a, row_b) if both else None,
        })

        if both:
            for k in totals_a:
                totals_a[k] += row_a.get(k, 0) or 0
                totals_b[k] += row_b.get(k, 0) or 0

    # Past the cap, keep the clients that spend most (either period), not the first the database returned.
    per_group.sort(key=lambda r: max((r["period_a"] or {}).get("spend") or 0, (r["period_b"] or {}).get("spend") or 0),
                   reverse=True)

    overall_a = enrich({**totals_a})
    overall_b = enrich({**totals_b})

    return {
        "overall": {
            "period_a": overall_a,
            "period_b": overall_b,
            "changes": _compute_changes(overall_a, overall_b),
            "cpl_drivers": _cpl_drivers(overall_a, overall_b),
        },
        "groups": per_group[:MAX_RESULT_ITEMS],
        "preset_a": header.get("preset_a"),
        "preset_b": header.get("preset_b"),
        **{k: v for k, v in header.items() if k not in ("preset_a", "preset_b")},
        "total_groups": len(per_group),
        # Both windows in one line: an answer giving a change states them (QA3 G8).
        "window_text": window_text_for(header, preset_a, preset_b, start_a, end_a, start_b, end_b),
    }
