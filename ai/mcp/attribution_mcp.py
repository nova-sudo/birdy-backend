"""
ai/mcp/attribution_mcp.py
--------------------------
Which ads produce the closes. Wraps ai/tools/attribution_tools.py; user_id always comes from the token.
"""

from datetime import datetime, timedelta, timezone
from typing import Literal

from fastmcp.exceptions import ToolError

from ai.mcp.access import READ
from ai.mcp.cards import card
from ai.mcp.client_mcp import resolve_client
from ai.mcp.server import mcp, current_user_id as _current_user_id
from ai.tools import attribution_tools
from core.database import get_db
from core.mongo_client import get_shared_mongo_client
from services import attribution_reports, lead_collection as lead_collection_service
from services.attribution_reports import AttributionInputError
from services.attribution_service import install_status


@mcp.tool(**READ)
async def get_closes_by_ad(level: Literal["ad", "adset", "campaign"] = "ad", start_date: str | None = None,
                           end_date: str | None = None, group_ids: list[str] | None = None, limit: int = 15) -> dict:
    """Which campaigns, ad sets or ads produce the closes (won GoHighLevel opportunities), with revenue, leads, close rate, spend and cost per close, best first.

    Use it for "which ad is generating the closes or sales", "best ad by revenue" and "cost per close by ad". It
    counts leads that arrived in the window, by the ad that brought them in, and their opportunity's current status.

    Args:
        level: ad (default), adset or campaign.
        start_date: Start of the lead-arrival window, YYYY-MM-DD. Defaults to 30 days before end_date.
        end_date: End of the window, YYYY-MM-DD. Defaults to today.
        group_ids: Optional client group ids (from get_client_groups). Omit for all clients.
        limit: Rows to return (1-15, default 15).
    """
    return await attribution_tools.get_closes_by_ad(
        get_db(get_shared_mongo_client()), _current_user_id(), mongo_client=get_shared_mongo_client(),
        level=level, start_date=start_date, end_date=end_date, group_ids=group_ids, limit=limit)


_DEFAULT_FUNNEL_DAYS = 30


async def _group(db, user_id: str, client: str) -> dict:
    return await resolve_client(db, user_id, client)


def _bad_input(e: AttributionInputError) -> ToolError:
    return ToolError(f"{e}. Use YYYY-MM-DD." if str(e).startswith("Invalid") else str(e))


@mcp.tool(**READ)
async def attribution_status(client: str) -> dict:
    """Whether one client's lead tracking is set up and working: is the Birdy tracking script live, has an ad click been seen, how many leads are attributed to an ad so far, plus the setup checklist (which stages are done and the next step to take).

    Use it for "is tracking working for Acme?", "why aren't Acme's leads attributed to ads?" or before trusting
    leads_by_ad and funnel numbers. Returns {group_id, group_name, status: {installed, last_seen_at,
    first_ad_click_seen, last_ad_id, attributed_leads}, diagnostics: {method, applicable, complete, stages, next_step}}.
    A name that matches several clients returns the candidates and nothing else.

    Args:
        client: The client's id (from get_client_groups) or its name (a unique part of it is enough).
    """
    db, user_id = get_db(get_shared_mongo_client()), _current_user_id()
    group = await _group(db, user_id, client)
    mongo_client = get_shared_mongo_client()
    return {
        "group_id": group["id"],
        "group_name": group.get("name"),
        "status": await install_status(group["id"], mongo_client),
        "diagnostics": await lead_collection_service.diagnose(group, mongo_client),
    }


@mcp.tool(**READ)
async def leads_by_ad(client: str, start_date: str | None = None, end_date: str | None = None) -> dict:
    """Leads attributed to each Meta ad for one client, by the ad that brought the person in (via Birdy's tracking script), most leads first. Returns {group_id, start, end, ads: [{ad_id, ad_name, adset_id, campaign_id, leads, deterministic_leads, last_lead_at}], attributed_leads}.

    Use it for "which ads are bringing in Acme's leads" (lead volume only). For which ads produce closes, revenue
    and cost per close, use get_closes_by_ad instead. Leads are counted by the date the contact was created.

    Args:
        client: The client's id (from get_client_groups) or its name (a unique part of it is enough).
        start_date: First day of the window, YYYY-MM-DD, inclusive. Omit for no lower bound.
        end_date: Last day of the window, YYYY-MM-DD, inclusive (leads created that day count). Omit for no upper bound.
    """
    mongo_client, user_id = get_shared_mongo_client(), _current_user_id()
    group = await _group(get_db(mongo_client), user_id, client)
    try:
        return await attribution_reports.leads_by_ad_report(user_id, group["id"], start_date, end_date, mongo_client,
                                                            inclusive_end_day=True)
    except AttributionInputError as e:
        raise _bad_input(e)


@mcp.tool(**READ, meta=card("funnel"))
async def funnel(client: str | None = None, start_date: str | None = None, end_date: str | None = None,
                 preset: str | None = None) -> dict:
    """The funnel from ad to sale, built from whatever data exists: impressions -> clicks -> leads (Meta) -> leads matched in Birdy -> contacted -> booked -> showed -> won (CRM and calls), each stage with its share of the stage before and the biggest leak. A client with a Birdy landing page also gets its page funnel (views, form starts, opt-ins) under landing_page.

    Use it for "where is the funnel leaking?", "where are we losing the most?", "how does Acme convert from
    click to sale". Omit client for every client, biggest first. It is not about which ads produce closes (use
    get_closes_by_ad) or which ads bring leads (use leads_by_ad). Money (spend_text, won_revenue_text) is
    already in the client's currency: quote it as given.

    Args:
        client: The client's id (from get_client_groups) or its name (a unique part of it is enough). Omit for all.
        start_date: Start of the window, YYYY-MM-DD. Defaults to 7 days before end_date.
        end_date: End of the window, YYYY-MM-DD. Defaults to yesterday (today is still filling in).
        preset: The window by name instead of dates, worked out by the server (last_7d = the 7 complete days
            ending yesterday, the default; also last_14d, last_30d, last_week (Mon-Sun), mtd / this_month /
            this_month_vs_last (the 1st to yesterday, against the same days of last month), last_month). Use it
            for "last 7 days", "this month so far" and the like; never work the dates out yourself.
    """
    from ai.tools import window_check
    from services import full_funnel
    mongo_client, user_id = get_shared_mongo_client(), _current_user_id()
    db = get_db(mongo_client)
    start_date, end_date, preset, perr = window_check.resolve(preset, start_date, end_date)
    if perr:
        raise ToolError(perr)
    result = await _funnel(db, mongo_client, user_id, client, start_date, end_date, preset)
    return window_check.stamp(result, result.get("start"), result.get("end"), preset)


async def _funnel(db, mongo_client, user_id, client, start_date, end_date, preset=None) -> dict:
    from services import full_funnel
    try:
        start, end = full_funnel.default_window(
            attribution_reports.parse_day(start_date, "start") if start_date else None,
            attribution_reports.parse_day(end_date, "end") if end_date else None)
    except AttributionInputError as e:
        raise _bad_input(e)
    except ValueError:
        raise ToolError("start must not be after end")
    group = await _group(db, user_id, client) if client else None
    out = await full_funnel.build(db, user_id, mongo_client, [group["id"]] if group else None, start, end)
    # QA3 G2: the same funnel for the window before, so the leak is a real change and the table is ready. The
    # month to date is compared with the same days of last month (QA4 D1: 1-29 Nov was set against 3-31 Oct).
    from ai.tools.window_check import previous_for
    prev_start, prev_end = previous_for(preset, start, end)
    try:
        before = await full_funnel.build(db, user_id, mongo_client, [group["id"]] if group else None,
                                         prev_start, prev_end)
    except Exception:
        before = None
    if group is None:
        rows = out["clients"]
        agency = full_funnel.agency_totals(rows)
        agency_before = full_funnel.agency_totals(before["clients"]) if before else None
        return {"window": out["window"], "start": start, "end": end, "group_name": "All clients",
                **full_funnel.with_previous(agency["stages"], (agency_before or {}).get("stages"), "The agency",
                                            start, end, prev_start if before else None, prev_end if before else None),
                "agency": agency,
                "clients": [full_funnel.compact(r) for r in rows[:full_funnel.MAX_CLIENT_ROWS]],
                "clients_total": len(rows), "definitions": out["definitions"], "wins_definition": out["wins_definition"], "basis": out["basis"],
                **({"errors": out["errors"]} if out.get("errors") else {})}
    row = (out["clients"] or [{"group_id": group["id"], "group_name": group.get("name"), "stages": []}])[0]
    row_before = next((r for r in (before or {}).get("clients") or [] if r.get("group_id") == row["group_id"]), None)
    row = {**row, **full_funnel.with_previous(row["stages"], (row_before or {}).get("stages"),
                                              row.get("group_name") or "This client", start, end,
                                              prev_start if before else None, prev_end if before else None)}
    result = {**row, "applicable": True, "start": start, "end": end, "window": out["window"],
              "definitions": out["definitions"], "wins_definition": out["wins_definition"], "basis": out["basis"], **({"errors": out["errors"]} if out.get("errors") else {})}
    try:
        page = await attribution_reports.funnel_report(group, start, end, mongo_client)
    except AttributionInputError as e:
        raise _bad_input(e)
    if page.get("applicable"):
        result["landing_page"] = {k: v for k, v in page.items() if k not in ("group_id", "group_name")}
    else:
        result["landing_page_note"] = page.get("reason")
    return result


@mcp.tool(**READ)
async def attribution_overview() -> dict:
    """One tracking row per client across all of the user's clients: tracking method, whether the script is installed and last seen, whether an ad click was seen, tracked leads and ad-attributed leads. Clients that haven't set up tracking come first. Returns {clients: [...]}.

    Use it for "which clients have tracking working and which need chasing". For one client's detail and next
    setup step use attribution_status.
    """
    return await attribution_reports.overview_report(_current_user_id(), get_shared_mongo_client())
