"""
services/intake_schema.py
-------------------------
The 20 settings Birdy needs from a new agency, ported from the design build's birdySchema
(~/Desktop/Birdy/mocks/signup-intake/lovable-bundle/birdySchema-*.js). The AI reading fills these from
what the agency shared; the agency confirms or edits them on the Confirm step; the team sets the
account up from them.

An item is stored on the intake as items[key] = {status, value, source, confidence, answered_by}:
  status       missing | partial | found
  value        {field key: value}, only the fields below, of the right type
  source       labels of what it was read from ("Your notes", a file name, "Your website")
  confidence   0..1
  answered_by  ai | client
"""

from __future__ import annotations

GROUPS = {
    1: "Agency & business model",
    2: "Tech stack & client roster",
    3: "Media buying playbook & guardrails",
    4: "Sales / call centre",
    5: "Reports, custom metrics & voice",
}

STAGES = ["Meta Lead", "In CRM", "Called", "Booked", "Showed", "Closed", "Lost"]
MODES = ["Flag only", "Ask me first", "Auto-run"]
# With these calling answers the call-centre items (conditional) don't apply.
NO_CALLING = ("No calling", "Clients call their own")


def _f(type_, key, label, **kw):
    return {"type": type_, "key": key, "label": label, **kw}


SETTINGS: list[dict] = [
    {"key": "agency_basics", "num": 1, "group": 1, "label": "Agency basics", "question": "A few basics about the agency.",
     "fields": [_f("text", "agency_name", "Agency name"), _f("url", "website", "Website"),
                _f("text", "contact_name", "Contact name"), _f("email", "contact_email", "Contact email"),
                _f("text", "timezone", "Timezone"), _f("text", "currency", "Primary currency"),
                _f("text", "niche", "Niche / verticals"), _f("text", "core_offer", "Core offer")]},
    {"key": "team_roles", "num": 2, "group": 1, "label": "Team", "question": "Who on your team will use Birdy?",
     "fields": [_f("rows", "members", "Team members", columns=[
         {"key": "name", "label": "Name"}, {"key": "email", "label": "Email"},
         {"key": "role", "label": "Role", "options": ["Founder", "Media Buyer", "Account Manager", "Sales/Call Centre Manager"]}])]},
    {"key": "revenue_model", "num": 3, "group": 1, "label": "Revenue model", "question": "How do you charge clients?",
     "fields": [_f("toggle", "retainer", "Monthly retainers"), _f("number", "avg_retainer", "Avg fee per client", money=True, show_if={"field": "retainer", "equals": True}),
                _f("toggle", "commission", "Commission"),
                _f("segmented", "commission_type", "Commission type", options=["% of client sales", "Flat fee per close/booking"], show_if={"field": "commission", "equals": True}),
                _f("number", "commission_amount", "Commission (% or fee)", show_if={"field": "commission", "equals": True}), _f("number", "avg_client_sale", "Avg client sale value", money=True, show_if={"field": "commission", "equals": True}),
                _f("toggle", "setup_fees", "Setup / onboarding fees"), _f("number", "setup_fee", "Setup fee", money=True, show_if={"field": "setup_fees", "equals": True}),
                _f("number", "new_clients_per_month", "Avg new clients per month", show_if={"field": "setup_fees", "equals": True})]},
    {"key": "monthly_revenue_goal", "num": 4, "group": 1, "label": "Monthly revenue goal",
     "question": "What's your current monthly agency revenue target?",
     "fields": [_f("number", "amount", "Target per month", money=True), _f("segmented", "currency", "Currency", options=["£", "$", "€"])]},
    {"key": "top_headache", "num": 5, "group": 1, "label": "Top headache",
     "question": "What's the #1 headache Birdy should solve in week one?",
     "fields": [_f("chips", "headaches", "Pick what hurts most", other=True, options=[
         "Spotting bad ads fast", "Call centre not calling leads", "Client reporting takes forever",
         "Knowing which clients are at risk", "Team accountability"])]},
    {"key": "ad_platforms", "num": 6, "group": 2, "label": "Ad platforms & billing",
     "question": "Which ad platforms do you run, and how is billing set up?",
     "fields": [_f("chips", "platforms", "Platforms", options=["Meta", "Google", "TikTok"]),
                _f("segmented", "bm_ownership", "Ad accounts", options=["Agency BM", "Client-owned", "Mixed"]),
                _f("segmented", "payment", "Payment", options=["Prepaid", "Card", "Mixed"]),
                _f("toggle", "multi_currency", "Some clients bill in other currencies")]},
    {"key": "crm_mapping", "num": 7, "group": 2, "label": "CRM & funnel mapping",
     "question": "Which CRM do you use, and what do you call each funnel stage?",
     "fields": [_f("segmented", "crm", "CRM", options=["GoHighLevel", "HubSpot", "Close", "Other"])]
     + [_f("text", "stage_" + s.lower().replace(" ", "_"), s) for s in STAGES]},
    {"key": "calling_tool", "num": 8, "group": 2, "label": "Calling tool", "question": "How are leads called?",
     "fields": [_f("segmented", "tool", "Calling tool", options=[
         "Hot Prospector", "GoHighLevel calling", "Other", "Clients call their own", "No calling"])]},
    {"key": "client_roster", "num": 9, "group": 2, "label": "Client roster", "question": "How many clients are you running right now?",
     "fields": [_f("number", "active", "Active clients"), _f("number", "inactive", "Inactive clients"),
                _f("toggle", "hide_inactive", "Hide inactive clients in Birdy"),
                _f("url", "tracker", "Master client tracker (link)")]},
    {"key": "client_exceptions", "num": 10, "group": 2, "label": "Client exceptions",
     "question": "Any VIP, fragile or special-rule clients? Any team nicknames?",
     "fields": [_f("rows", "rules", "Exceptions", columns=[{"key": "client", "label": "Client"}, {"key": "rule", "label": "Rule or nickname"}])]},
    {"key": "performance_zones", "num": 11, "group": 3, "label": "Performance zones",
     "question": "What's your North Star metric, and where are the lines?",
     "fields": [_f("segmented", "north_star", "North Star", options=["CPL", "Cost per Booking", "Cost per Close", "ROAS"]),
                _f("number", "green", "Green line (crushing it)", money=True), _f("number", "target", "Target / max limit", money=True),
                _f("number", "red", "Red line (act now)", money=True)]},
    {"key": "ad_decision_rules", "num": 12, "group": 3, "label": "Ad decision rules", "question": "How should Birdy judge ads?",
     "defaults": {"max_live_ads": 4, "min_days_before_pause": 3, "min_spend_multiple": 2, "winner_leads": 8,
                  "winner_days": 14, "revive_cooldown_days": 60, "max_winner_age_days": 90,
                  "downtrend_holdoff_pct": 30, "fatigue_cpl_pct": 35},
     "fields": [_f("number", "max_live_ads", "Max live ads per ad set"),
                _f("number", "min_days_before_pause", "Min days before pausing"),
                _f("number", "min_spend_multiple", "Min spend before pausing (× limit)"),
                _f("number", "winner_leads", "Winner: leads"), _f("number", "winner_days", "Winner: over days"),
                _f("number", "revive_cooldown_days", "Cooldown before reviving (days)"),
                _f("number", "max_winner_age_days", "Max winner age (days)"),
                _f("number", "downtrend_holdoff_pct", "Downtrend hold-off (%)"),
                _f("number", "fatigue_cpl_pct", "Fatigue threshold (+% CPL)"),
                _f("toggle", "use_birdy_defaults", "Use Birdy defaults")]},
    {"key": "cross_client_sharing", "num": 13, "group": 3, "label": "Cross-client sharing",
     "question": "Should winning ads be reused across similar clients?",
     "fields": [_f("toggle", "reuse", "Reuse winning ads across similar clients"),
                _f("text", "categories", "Service / treatment categories"),
                _f("text", "geo_rules", "Geographic or exclusivity rules")]},
    {"key": "cadence_and_autonomy", "num": 14, "group": 3, "label": "Cadence & autonomy",
     "question": "When should Birdy audit, and how much can it do alone?",
     "fields": [_f("segmented", "schedule", "Audit schedule", options=["Daily, all clients", "Batch A/B days"]),
                _f("text", "time", "Time"), _f("segmented", "remove_losers", "Remove losing ads", options=MODES),
                _f("segmented", "revive_winners", "Turn winners back on", options=MODES),
                _f("segmented", "add_winners", "Add winning ads", options=MODES)]},
    {"key": "hard_never_rules", "num": 15, "group": 3, "label": "Hard never rules",
     "question": "When should Birdy never touch anything?",
     "fields": [_f("chips", "never", "Never touch during", options=["Weekends", "Launch week", "Bank holidays"]),
                _f("text", "spend_policy", "Spend policy / other")]},
    {"key": "calling_coverage", "num": 16, "group": 4, "label": "Calling coverage", "question": "Who calls your leads?",
     "conditional": True,
     "fields": [_f("chips", "callers", "Who calls", options=["In-house setters", "Outsourced call centre", "AI + human handoff"]),
                _f("text", "covered_clients", "Which clients have calling")]},
    {"key": "sales_targets", "num": 17, "group": 4, "label": "Sales targets", "question": "What targets should your callers hit?",
     "conditional": True,
     "fields": [_f("number", "speed_to_lead_mins", "Speed to lead (mins)"), _f("number", "min_called_pct", "Min new leads called (%)"),
                _f("number", "booking_rate", "Booking rate (%)"), _f("number", "show_rate", "Show rate (%)"),
                _f("number", "close_rate", "Close rate (%)")]},
    {"key": "behind_rule_and_team", "num": 18, "group": 4, "label": "Behind rule & setters",
     "question": "When is the call centre 'behind', and who's on it?", "conditional": True,
     "fields": [_f("chips", "behind_signals", "Counts as behind", options=[
         "Low reach", "Slow first call", "Calling old leads instead of new", "Zero calls today"]),
                _f("text", "thresholds", "Thresholds"),
                _f("rows", "setters", "Setters", columns=[{"key": "name", "label": "Name"}, {"key": "email", "label": "Email"}]),
                _f("url", "scripts", "Call scripts (link)")]},
    {"key": "scheduled_reports", "num": 19, "group": 5, "label": "Scheduled reports", "question": "Which reports would you like, and where?",
     "fields": [_f("chips", "reports", "Reports", options=[
         "Agency Morning Roundup", "Media Buyer Scoreboard", "Daily Call Centre Review",
         "Weekly Call Centre Review", "Creative Leaderboard"]),
                _f("text", "time", "Delivery time"),
                _f("segmented", "destination", "Destination", options=["Birdy Chat", "Slack"]),
                _f("text", "slack_channel", "Slack channel", show_if={"field": "destination", "equals": "Slack"})]},
    {"key": "custom_metrics_and_voice", "num": 20, "group": 5, "label": "Custom metrics & voice",
     "question": "Any custom KPIs, and how should Birdy talk?",
     "fields": [_f("rows", "kpis", "Custom KPIs", columns=[{"key": "name", "label": "Name"}, {"key": "formula", "label": "Formula"}]),
                _f("segmented", "tone", "Tone", options=["Direct", "Friendly", "Formal"]),
                _f("rows", "vocabulary", "Say X, not Y", columns=[{"key": "say", "label": "Say"}, {"key": "not", "label": "Not"}]),
                _f("text", "banned_words", "Banned words")]},
]

BY_KEY = {s["key"]: s for s in SETTINGS}
KEYS = [s["key"] for s in SETTINGS]

TEXT_MAX = 500
ROWS_MAX = 50


def _clean_text(v, limit=TEXT_MAX):
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        v = str(v)
    if not isinstance(v, str):
        return None
    v = v.strip()
    return v[:limit] if v else None


def _clean_number(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v if v == v and abs(v) < 1e12 else None  # drop NaN and absurd values
    if isinstance(v, str):
        t = v.strip().replace(",", "").lstrip("£$€").rstrip("%").strip()
        try:
            n = float(t)
        except ValueError:
            return None
        return int(n) if n.is_integer() else n
    return None


def clean_field(field: dict, v):
    """The value in the type the field takes, or None to drop it."""
    t = field["type"]
    if t in ("text", "url", "email"):
        return _clean_text(v)
    if t == "number":
        return _clean_number(v)
    if t == "toggle":
        return v if isinstance(v, bool) else None
    if t == "segmented":
        return v if v in field.get("options", []) else None
    if t == "chips":
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list):
            return None
        picked = [o for o in field.get("options", []) if o in v]
        return picked or None
    if t == "rows":
        if not isinstance(v, list):
            return None
        cols = field["columns"]
        rows = []
        for r in v[:ROWS_MAX]:
            if not isinstance(r, dict):
                continue
            row = {}
            for c in cols:
                val = _clean_text(r.get(c["key"]), 200)
                if val and c.get("options") and val not in c["options"]:
                    val = None
                if val:
                    row[c["key"]] = val
            if row:
                rows.append(row)
        return rows or None
    return None


def clean_value(key: str, value) -> dict:
    """Only the item's own fields, each of the right type. Chips may carry an `other` text."""
    setting = BY_KEY.get(key)
    if not setting or not isinstance(value, dict):
        return {}
    out = {}
    for field in setting["fields"]:
        if field["key"] in value:
            v = clean_field(field, value[field["key"]])
            if v is not None:
                out[field["key"]] = v
    if any(f.get("other") for f in setting["fields"]):
        other = _clean_text(value.get("other"), 200)
        if other:
            out["other"] = other
    return out


def is_conditional_off(items: dict) -> bool:
    """True when the calling answer means the call-centre items don't apply."""
    tool = ((items or {}).get("calling_tool") or {}).get("value", {}).get("tool")
    return tool in NO_CALLING


def prompt_spec() -> str:
    """The settings as the AI is shown them: key, question, and each field with its type and options."""
    lines = []
    for s in SETTINGS:
        lines.append(f"{s['key']}: {s['question']}")
        for f in s["fields"]:
            extra = ""
            if f.get("options"):
                extra = f" one of {f['options']}" if f["type"] == "segmented" else f" any of {f['options']}"
            if f["type"] == "rows":
                extra = " list of {" + ", ".join(
                    c["key"] + (f" (one of {c['options']})" if c.get("options") else "") for c in f["columns"]) + "}"
            lines.append(f"  - {f['key']} ({f['type']}{extra}): {f['label']}")
        if any(f.get("other") for f in s["fields"]):
            lines.append("  - other (text): anything that isn't one of the options")
    return "\n".join(lines)
