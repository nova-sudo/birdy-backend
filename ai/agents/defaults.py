"""
ai/agents/defaults.py
---------------------
Default rule parameters, modes, guardrails and permissions for a new agent.
Every value here is editable per agent (and per client for rule params).
"""

RULE_KINDS = ("pause_over_target", "revive_winner", "flag_no_spend", "flag_declining")

DEFAULT_PARAMS: dict[str, dict] = {
    "pause_over_target": {
        "patience_spend": 60,
        "patience_days": 3,
        "cpl_multiple": 1.5,
        "zero_lead_spend": 80,
        "recent_window_days": 7,
    },
    "revive_winner": {
        # A revival is judged on the ad's old numbers, so a long pause makes them stale (QA M4): revive
        # only ads paused between these two. An old stored rule with min_paused_days >= max_paused_days
        # uses this default min instead (evaluators/revive_winner.py).
        "min_paused_days": 7,
        "max_paused_days": 30,
        "min_leads": 5,
        "max_creative_age_days": 90,
    },
    "flag_no_spend": {"hours": 24},
    "flag_declining": {"pct_rise": 30, "min_leads": 10, "window_days": 7},
}

# Modes are flag | ask | auto.
DEFAULT_MODE = {
    "pause_over_target": "ask",
    "revive_winner": "ask",
    "flag_no_spend": "flag",
    "flag_declining": "flag",
}

DEFAULT_GUARDRAILS = {
    "max_pauses_per_client_day": 3,
    "protect_last_live_ad": True,
    "protected_tags": ["Evergreen"],
    # Largest budget change (up or down) one approved proposal may make, in percent (QA M14).
    "max_budget_change_pct": 50,
}

DEFAULT_PERMISSIONS = {
    "ads": True,
    "adsets": True,
    "campaigns": False,
    "budgets": False,
}

# Why a user denied a work item. Stored on the activity entry; a repeated code
# on one rule drives rule-change proposals.
DENY_REASONS = ("still_learning", "client_wants_on", "creative_stale", "target_wrong", "other")
