"""
ai/mcp/hp_mcp.py
-----------------
HotProspector call-center stats per client. Wraps ai/tools/hp_tools.py; user_id always comes from the token.
"""

from ai.mcp.access import READ
from ai.mcp.server import mcp, current_user_id as _current_user_id
from ai.tools import hp_tools
from core.database import get_db
from core.mongo_client import get_shared_mongo_client


@mcp.tool(**READ)
async def get_call_center_stats(preset: str = "last_7d", group_ids: list[str] | None = None,
                                start_date: str | None = None, end_date: str | None = None,
                                compare_with: list[str] | None = None) -> dict:
    """HotProspector call-center stats per client for a date window: total, inbound and outbound calls, transfers, answered calls, talk time and leads called (leads_with_calls), plus connect_rate (answered / total calls; a call is answered when it lasted at least 30 seconds, so voicemail does not count).

    Use it for lead-quality questions. A cheap CPL with a low connect_rate means unreachable or low-intent leads.
    total_leads_all_time is every lead the client has in HotProspector, whatever the preset, so leads_called_rate
    (leads called / all leads: call-center coverage, an operations question, not a media one) is only given for
    preset "maximum" and is null otherwise. Up to 20 clients are returned, busiest first; `total` says how many
    have data, and group_ids narrows it. `totals` is the sum over every client counted: quote agency totals from
    it. Counts are summed from the per-day call rows over active clients with a call centre, the same as Bird's
    Eye and the Dashboard; clients set to "no call centre" are always left out, inactive ones unless named.
    counted_line states the total, the clients counted and the ones not counted (with their calls): copy it.

    Args:
        preset: today, yesterday, last_7d (default), last_14d, last_30d, last_week (Mon-Sun), mtd / this_month (the 1st to yesterday), this_week (Monday to today so far), last_month, this_quarter, last_quarter, this_year, last_year or maximum. The server works out the dates.
        group_ids: Optional client group ids (from get_client_groups). Omit for all clients.
        start_date: Optional explicit window start, YYYY-MM-DD (overrides preset). An impossible date is an error.
        end_date: Optional explicit window end (inclusive), YYYY-MM-DD. Defaults to start_date.
        compare_with: Client group ids to show next to the agency total, each with its own row and numbers
            (counted_in_totals says whether it is in the total). Use it for "compare X with the agency".
    """
    return await hp_tools.get_call_center_stats(
        get_db(get_shared_mongo_client()), _current_user_id(), preset=preset, group_ids=group_ids,
        start_date=start_date, end_date=end_date, compare_with=compare_with)
