"""
services/call_centre.py
-----------------------
Which clients have a call centre, one rule for every call figure Birdy serves (QA round 2, C2, C3, C10).

A client whose `call_log_provider` is "none" told Birdy it does not call its leads. Hot Prospector credentials are
account-wide, so such a client can still hold call caches (`hotprospector_call_cache`, `hp_daily_calls`) from an
earlier sync or from leads that happen to share its CRM location; those caches stop updating, and serving them
mixed a frozen week into live totals (Lizzie Jayne's: "93 leads called" from a 23 Nov cache beside 9 calls).
Every reader of call figures asks has_call_centre first and treats a "none" client as having no call data.
"""

from __future__ import annotations

NO_CALL_CENTRE = "none"


def has_call_centre(group: dict | None) -> bool:
    """True unless the client is set to "no call centre". A missing provider reads as yes (older clients)."""
    return str((group or {}).get("call_log_provider") or "").strip().lower() != NO_CALL_CENTRE


def is_active(group: dict | None) -> bool:
    return str((group or {}).get("client_status") or "Active").strip().lower() != "inactive"


CLIENT_COUNTS_NOTE = ("clients: every client; active: not paused; active_with_call_centre: active with a call centre "
                      "linked, the set every agency call total counts; active_no_call_centre: active, set to 'no call "
                      "centre'; paused: inactive clients.")


def client_counts(groups: list[dict]) -> dict:
    """The client counts every surface states (QA3 W5: Bird's Eye said 21 and 20 clients, the Dashboard had 22
    rows and the tool listed 20), from one list of client groups (needs client_status and call_log_provider)."""
    active = [g for g in groups if is_active(g)]
    with_cc = [g for g in active if has_call_centre(g)]
    return {"clients": len(groups), "active": len(active), "active_with_call_centre": len(with_cc),
            "active_no_call_centre": len(active) - len(with_cc), "paused": len(groups) - len(active)}


async def client_counts_for(db, user_id: str) -> dict:
    groups = await db["client_groups"].find({"user_id": user_id},
                                            {"_id": 0, "client_status": 1, "call_log_provider": 1}).to_list(None)
    return client_counts(groups)


NOT_LINKED = "no call centre linked"


async def not_linked(db, user_id: str, group_ids) -> dict | None:
    """When every client named in group_ids is set to "no call centre": the answer a call tool gives instead of
    zero calls and zero leads (QA3 W12: Lizzie Jayne's showed 9 calls and 0 leads). None otherwise. Display only:
    the client's setting is never changed."""
    if not group_ids:
        return None
    groups = await db["client_groups"].find({"user_id": user_id, "id": {"$in": list(group_ids)}},
                                            {"_id": 0, "id": 1, "name": 1, "call_log_provider": 1}).to_list(None)
    if not groups or any(has_call_centre(g) for g in groups):
        return None
    names = [g.get("name") or g.get("id") for g in groups]
    return {"call_centre": NOT_LINKED, "clients": names,
            "error": (f"{', '.join(names)}: {NOT_LINKED} (set to 'no call centre' in its settings), so Birdy has no "
                      "calls, leads called or speed to lead for it. Say 'no call centre linked', never 0 calls or 0 "
                      "leads. Its bookings and wins from GoHighLevel tags still count (get_sales_outcomes).")}
