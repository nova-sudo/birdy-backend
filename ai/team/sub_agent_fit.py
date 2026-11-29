"""
ai/team/sub_agent_fit.py
------------------------
Before a sub-agent is proposed, check that the tools picked for it can do the job it is described with
(QA M10: a "Creative Fatigue Monitor" was proposed with compare_periods, which compares whole clients and
can't see one ad's CPL rising). Each capability is a job phrase and the tools that can do it; a job that
names one needs at least one of those tools. When the main agent has such a tool, the refusal says which to
add; when it has none, it says the job is outside what the sub-agent could do.

Deliberately conservative: only clear phrases count, so an ordinary job is never refused.
"""

from __future__ import annotations

import re

from ai.tools.attribution_tools import TOOL_NAME as CLOSES_BY_AD

# (label, pattern over name + purpose + instructions, tools that can do it)
CAPABILITIES = (
    ("follow one ad's results day by day (fatigue, rising CPL per ad, frequency)",
     r"fatigu|per[- ]ad\b|each ad\b|ad[- ]level (trend|cpl|series)|creative (decay|wear)|rising cpl|cpl (is )?rising|frequency",
     ("get_ad_daily_series",)),
    ("read budgets and pacing",
     r"pacing|\bbudgets?\b|overspend|underspend|spend cap",
     ("get_budget_pacing", "get_budgets")),
    ("split results by audience or placement",
     r"\bage\b|gender|placement|demograph|\bregion|hourly|by hour|device",
     ("get_breakdowns",)),
    ("check delivery, learning and rejected ads",
     r"learning( phase| limited)?|rejected|disapprov|delivery issue|account (health|status|disabled)|payment",
     ("get_account_health", "get_budgets", "list_adsets")),
    ("count booked calls or lead quality per ad",
     r"booked|booking|appointment|lead quality|cost per booked",
     ("get_lead_quality_by_ad", "get_sales_outcomes")),
    ("count closes or revenue per ad",
     r"closes? by ad|closes per ad|won deals? by ad|revenue (by|per) ad|cost per close",
     (CLOSES_BY_AD, "get_lead_quality_by_ad")),
)


def check(parent_tools: set[str], text: str, tools: list[str]) -> dict | None:
    """None when the picked tools fit the job; else {"error", "add_tools", "missing"}."""
    job = (text or "").lower()
    picked = set(tools or [])
    add, missing = [], []
    for label, pattern, can in CAPABILITIES:
        if not re.search(pattern, job):
            continue
        if picked & set(can):
            continue
        available = [t for t in can if t in parent_tools]
        if available:
            add.append((label, available[0]))
        else:
            missing.append(label)
    if not add and not missing:
        return None
    parts = []
    if add:
        parts.append("The tools picked can't do all of this job: " + "; ".join(
            f"to {label} it needs {tool}" for label, tool in add) + ". Add them and propose again.")
    if missing:
        parts.append("No tool of yours can " + " or ".join(missing) + ": drop that part of the job, or say "
                     "in your answer that it can't be done yet.")
    return {"error": " ".join(parts), "code": "tools_cant_do_job",
            "add_tools": [t for _, t in add], "missing": missing}
