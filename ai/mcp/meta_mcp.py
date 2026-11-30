"""
ai/mcp/meta_mcp.py
--------------------
The Meta (Facebook Ads) insights tools (get_campaign_insights, get_adset_insights,
get_ad_insights, get_facebook_leads), registered onto the shared FastMCP server
(ai/mcp/server.py) served over the Model Context Protocol, mounted into the main
FastAPI app at /mcp (see main.py). This is a real MCP server — reachable by
external MCP clients (Claude Desktop, Claude Code, etc.), not just Birdy's own
orchestrator.

The insights logic is ai/tools/meta_tools._insights (one copy, shared with the
orchestrator's registry fallback).
"""

from core.database import get_db
from core.mongo_client import get_shared_mongo_client
from ai.mcp.access import READ
from ai.mcp.cards import card
from ai.mcp.server import mcp, current_user_id as _current_user_id
from ai.tools import meta_tools


# ---------------------------------------------------------------------------
# Tool executors
# ---------------------------------------------------------------------------

@mcp.tool(**READ)
async def get_campaign_insights(
    start_date: str | None = None,
    end_date: str | None = None,
    group_ids: list[str] | None = None,
    preset: str | None = None,
) -> dict:
    """Get Facebook campaign-level performance metrics (spend, impressions, clicks, CTR, CPC, CPM, results/leads). Uses the cached preset only when its dates are exactly the range asked for, else fetches the range live from Meta; window_served says which dates and source the numbers cover.

    Args:
        start_date: Start date in YYYY-MM-DD format
        end_date: End date in YYYY-MM-DD format
        group_ids: List of client group IDs to filter by. Omit to query all groups.
        preset: The window by name instead of dates (last_7d = the 7 complete days ending yesterday; also
            yesterday, last_14d, last_30d, this_week_mon_today, this_month, last_month). Use it for "last 7 days".
    """
    user_id = _current_user_id()
    db = get_db(get_shared_mongo_client())

    # The cached preset only when its dates are exactly the request, else Meta live (M1).
    return await meta_tools._insights(db, user_id, "campaigns", "facebook_campaign_insights", start_date, end_date, group_ids, preset)


@mcp.tool(**READ)
async def get_adset_insights(
    start_date: str | None = None,
    end_date: str | None = None,
    group_ids: list[str] | None = None,
    preset: str | None = None,
) -> dict:
    """Get Facebook ad set-level performance metrics (spend, impressions, clicks, CTR, CPC, CPM). Uses the cached preset only when its dates are exactly the range asked for, else fetches the range live from Meta; window_served says which dates and source the numbers cover.

    Args:
        start_date: Start date in YYYY-MM-DD format
        end_date: End date in YYYY-MM-DD format
        group_ids: List of client group IDs to filter by. Omit to query all groups.
        preset: The window by name instead of dates (last_7d = the 7 complete days ending yesterday; also
            yesterday, last_14d, last_30d, this_week_mon_today, this_month, last_month). Use it for "last 7 days".
    """
    user_id = _current_user_id()
    db = get_db(get_shared_mongo_client())

    # The cached preset only when its dates are exactly the request, else Meta live (M1).
    return await meta_tools._insights(db, user_id, "adsets", "facebook_adset_insights", start_date, end_date, group_ids, preset)


@mcp.tool(**READ, meta=card("ads"))
async def get_ad_insights(
    start_date: str | None = None,
    end_date: str | None = None,
    group_ids: list[str] | None = None,
    preset: str | None = None,
) -> dict:
    """Get Facebook individual ad-level performance metrics (spend, impressions, clicks, CTR, CPC, CPM, quality rankings). Uses the cached preset only when its dates are exactly the range asked for, else fetches the range live from Meta; window_served says which dates and source the numbers cover.

    Args:
        start_date: Start date in YYYY-MM-DD format
        end_date: End date in YYYY-MM-DD format
        group_ids: List of client group IDs to filter by. Omit to query all groups.
        preset: The window by name instead of dates (last_7d = the 7 complete days ending yesterday; also
            yesterday, last_14d, last_30d, this_week_mon_today, this_month, last_month). Use it for "last 7 days".
    """
    user_id = _current_user_id()
    db = get_db(get_shared_mongo_client())

    shaped = await meta_tools._insights(db, user_id, "ads", "facebook_ad_insights", start_date, end_date, group_ids,
                                        preset)
    if shaped.get("client_group"):  # one client: its money is in one currency (for the ad leaderboard card)
        g = await db["client_groups"].find_one({"id": shaped["client_group"]["id"], "user_id": user_id},
                                               {"ad_account_currency": 1, "facebook_cache.currency": 1, "_id": 0}) or {}
        shaped["currency"] = (g.get("facebook_cache") or {}).get("currency") or g.get("ad_account_currency")
    return shaped


@mcp.tool(**READ)
async def get_facebook_leads(
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 100,
    group_ids: list[str] | None = None,
) -> dict:
    """Get Facebook leads with contact info (name, email, phone) and which ad/campaign generated them. Sorted by newest first.

    Args:
        start_date: Start date in YYYY-MM-DD format
        end_date: End date in YYYY-MM-DD format
        limit: Max leads to return (default 100, max 200)
        group_ids: List of client group IDs to filter by. Omit to query all groups.
    """
    user_id = _current_user_id()
    db = get_db(get_shared_mongo_client())

    return await meta_tools.get_facebook_leads(
        db, user_id, start_date=start_date, end_date=end_date, limit=limit, group_ids=group_ids)


@mcp.tool(**READ)
async def get_top_ads(
    metric: str = "spend",
    limit: int = 5,
    preset: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    group_ids: list[str] | None = None,
    min_spend: float | None = None,
) -> dict:
    """The top N ads by one metric across every client: spend, leads, ctr, impressions or clicks highest first; cpl or cpm lowest first among ads with at least min_spend (default 20) and, for cpl, a lead. Every ad with spend in the window is ranked, not only kill / scale candidates. Returns ads (rank, ad, client, value_text, spend, leads, cpl), a ready `table` and `answer_line`, and the window (window_text).

    Use it for "top 5 ads by spend", "best ads by CPL", "which ads got the most leads".

    Args:
        metric: spend (default), leads, cpl, ctr, cpm, impressions or clicks.
        limit: How many ads, 1 to 25. Default 5.
        preset: The window by name, worked out by the server: last_7d (default), yesterday, last_14d, last_30d,
            last_week, this_week, mtd / this_month, last_month. Use it instead of dates.
        start_date: Start date, YYYY-MM-DD (instead of preset).
        end_date: End date, YYYY-MM-DD (inclusive).
        group_ids: Only these client group ids. Omit for every client.
        min_spend: Leave out ads below this spend.
    """
    from ai.tools.buyer_tools import dated, get_top_ads as _top
    db = get_db(get_shared_mongo_client())
    return await dated(_top)(db, _current_user_id(), metric=metric, limit=limit, preset=preset,
                             start_date=start_date, end_date=end_date, group_ids=group_ids, min_spend=min_spend)
