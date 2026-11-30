"""
ai/mcp/summary_mcp.py
----------------------
The account summary tool (get_account_summary), registered onto the shared
FastMCP server (ai/mcp/server.py) served over the Model Context Protocol,
mounted into the main FastAPI app at /mcp (see main.py). This is a real MCP
server — reachable by external MCP clients (Claude Desktop, Claude Code,
etc.), not just Birdy's own orchestrator.

Business logic here is a straight port of ai/tools/summary_tools.py — see
that module for the (unchanged, still-registered) fallback path used by the
orchestrator if the MCP path is unavailable.
"""

from core.database import get_db
from core.mongo_client import get_shared_mongo_client
from ai.tools.derived_metrics import enrich, _safe_float
from ai.config import MAX_RESULT_ITEMS
from ai.mcp.access import READ
from ai.mcp.cards import card
from ai.mcp.server import mcp, current_user_id as _current_user_id
from ai.tools import summary_tools

# Valid presets for the schema description
_PRESET_LIST = (
    "maximum, today, yesterday, this_week_mon_today, last_7d, last_14d, "
    "last_30d, this_month, last_month, this_quarter, last_quarter, this_year, last_year"
)

_GET_ACCOUNT_SUMMARY_DESCRIPTION = (
    "Get a high-level dashboard summary across all or selected client groups. "
    "Returns aggregated spend, leads, CPL, conversion rate, frequency, and GHL contact counts. "
    "leads (= results) is Meta's lead count and cpl is spend / leads, computed by the tool: the same CPL every "
    "other tool gives. Spend and CPL are totalled per currency (totals_by_currency), never across currencies. "
    "window gives the exact dates. "
    "Use this for overview questions like 'how am I doing overall' or 'total spend this month'. "
    "Without vs_previous these are one window's levels, not changes. With vs_previous=true each client also "
    "gets `change` (leads_pct, cpl_pct, spend_pct, spend_stopped) against the same-length window just before "
    "(the previous month for a month), an act/watch/fine `bucket`, and bucket counts over every client: use it "
    "for 'biggest mover', 'what changed', 'week on week' and health checks."
)


@mcp.tool(description=_GET_ACCOUNT_SUMMARY_DESCRIPTION, **READ, meta=card("summary"))
async def get_account_summary(preset: str = "last_7d", group_ids: list[str] | None = None,
                              sort_by: str | None = None, min_spend: float | None = None,
                              vs_previous: bool = False, compare_with: list[str] | None = None) -> dict:
    """
    High-level dashboard summary across all or selected client groups.
    Reads pre-aggregated metrics from facebook_cache and gohighlevel_cache.

    Args:
        preset: Date range preset. Valid values: maximum, today, yesterday, this_week_mon_today,
            last_7d, last_14d, last_30d, this_month, last_month, this_quarter, last_quarter,
            this_year, last_year, or a calendar month as YYYY-MM (e.g. 2026-10). Default: last_7d
            (the 7 complete days ending yesterday). last_week is the Monday to Sunday before this week, a
            different window from last_7d. mtd (or this_month) is the 1st of this month to
            yesterday, compared with the same days of last month under vs_previous: use it for 'this month so far'.
            An unknown preset is an error.
        group_ids: Filter to specific group IDs. Omit for all groups.
        compare_with: Client group ids that must have their own row next to the agency totals (for "compare X
            with the agency"), wherever they rank.
        sort_by: spend (default), leads, ctr, cpm (highest first) or cpl (lowest first, among clients
            with spend >= min_spend). Use cpl for "top performers".
        min_spend: Leave out clients below this spend (default 20 when sort_by is cpl).
        vs_previous: Add per-client % changes against the same-length window just before, and
            act/watch/fine buckets. Ranks by the size of the change in leads unless sort_by is given.
    """
    user_id = _current_user_id()
    db = get_db(get_shared_mongo_client())
    return await summary_tools.get_account_summary(db, user_id, preset=preset, group_ids=group_ids,
                                                   sort_by=sort_by, min_spend=min_spend, vs_previous=vs_previous,
                                                   compare_with=compare_with)
