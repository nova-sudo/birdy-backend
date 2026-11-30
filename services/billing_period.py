"""
services/billing_period.py
--------------------------
The subscription's current period end, as of now (QA4 D14).

`subscription.current_period_end` is written only by Whop's membership webhooks (billing._handle_membership). A
trial that converted to a paid plan renews with a payment.succeeded event, which billing._handle_payment used to
skip for subscription plans, so the stored end stayed at the trial's end: /api/credits/status showed 2026-10-04 on
30 Nov, for a membership still "trialing" in Birdy and billed monthly by Whop since.

Two fixes:
  * billing._handle_payment re-reads the membership from Whop on a subscription payment and stores it, so the
    period end moves with every renewal;
  * period_end_now() never serves a past end for an active subscription: it rolls the stored end forward by whole
    billing months to the first end after now, and says it is estimated, until Whop's next event corrects it.
"""

from __future__ import annotations

import calendar
from datetime import datetime, timezone

ACTIVE_STATUSES = {"active", "trialing", "past_due", "canceling"}
MAX_ROLL_MONTHS = 36


def _parse(value) -> datetime | None:
    if isinstance(value, datetime):
        at = value
    else:
        try:
            at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _add_month(at: datetime, anchor_day: int) -> datetime:
    y, m = (at.year + 1, 1) if at.month == 12 else (at.year, at.month + 1)
    return at.replace(year=y, month=m, day=min(anchor_day, calendar.monthrange(y, m)[1]))


def period_end_now(sub: dict | None, now: datetime | None = None) -> dict:
    """{current_period_end, current_period_end_estimated}: the stored end when it is still ahead (or the
    subscription is not active), else the stored end rolled forward by whole months past now, estimated."""
    sub = sub or {}
    stored = sub.get("current_period_end")
    at = _parse(stored) if stored else None
    now = now or datetime.now(timezone.utc)
    if at is None or at > now or sub.get("status") not in ACTIVE_STATUSES or sub.get("status") == "canceling":
        return {"current_period_end": stored, "current_period_end_estimated": False}
    rolled, n = at, 0
    while rolled <= now and n < MAX_ROLL_MONTHS:
        rolled, n = _add_month(rolled, at.day), n + 1
    return {"current_period_end": rolled.isoformat().replace("+00:00", "Z") if str(stored).endswith("Z")
            else rolled.isoformat(), "current_period_end_estimated": True,
            "stored_period_end": stored}
