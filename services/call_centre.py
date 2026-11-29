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
