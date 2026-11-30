"""
ai/team/route.py
----------------
One reply's route: which agents took part, in what order, what each was asked,
which tools it used, what it answered, and what it cost. This is the `route`
field of the chat response (CHAT ROUTE CONTRACT v1) and the payload of every
`event: route` on /api/chat/stream.

A `Turn` lives for one user reply. The agent the user addressed gets the first
step; every agent asked during the reply gets the next one, in the order it was
first involved. A reply an agent wrote alone has a one-step route.
"""

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from ai.team import definitions as defs

# ── Limits (design section 4) ─────────────────────────────────────────────────
MAX_ASKS_PER_REPLY = 3
# One-off helpers a main agent starts for itself (delegation.use_helper), across the whole reply.
# They do not count against the asks above.
MAX_HELPERS_PER_REPLY = 2
# Longest chain: main agent -> Birdy -> other main agent -> one sub-agent.
# Depth counts hops from the agent the user addressed (depth 0).
MAX_DEPTH = 3

# ── Time (Vercel kills the request at 300 s; the MCP token minted at the start
# of the top-level run lives 280 s, ai/mcp_client.py) ────────────────────────
TURN_BUDGET_SECONDS = 250        # the whole reply, including the parent's last answer
PARENT_RESERVE_SECONDS = 40      # kept back for the parent to answer after its last ask
ASK_TIMEOUT_SECONDS = 100        # one ask, at most
MIN_ASK_SECONDS = 15             # less time left than this: don't start an ask
FINAL_ANSWER_SECONDS = 30        # less time left than this: no more tools, the agent answers now
NESTED_MAX_TOOL_ITERATIONS = 6   # a delegated run's tool loop (the top level keeps 12)

LIMIT_ASKS, LIMIT_DEPTH, LIMIT_REPEAT = "asks", "depth", "repeat"

SUMMARY_MAX = 60

# Plain labels for the route's tool pills. Anything missing falls back to the name in words.
TOOL_LABELS = {
    "get_client_groups": "Client list",
    "get_account_summary": "Account summary",
    "compare_periods": "Period comparison",
    "get_alerts": "Alerts",
    "get_campaign_insights": "Campaign figures",
    "get_adset_insights": "Ad set figures",
    "get_ad_insights": "Ad figures",
    "get_top_ads": "Top ads",
    "get_meta_insights_live": "Live Meta figures",
    "get_meta_insights_monthly": "Monthly Meta figures",
    "get_facebook_leads": "Meta leads",
    "get_meta_leads_live": "Live Meta leads",
    "get_metrics_by_day_windows": "Figures by window",
    "get_daily_metrics": "Daily figures",
    "get_closes_by_ad": "Closes by ad",
    "get_tag_rollup_by_campaign": "Tags by campaign",
    "get_unified_lead_stats": "Lead totals",
    "get_ghl_opportunity_stats": "Pipeline totals",
    "get_ghl_opp_stats_windowed": "Pipeline for a period",
    "get_call_center_stats": "Call stats",
    "get_call_trend": "Calls against the period before",
    "get_sales_outcomes": "Booked, closed and speed to lead",
    "recall_conversations": "Earlier chats",
    "recent_changes": "Recent changes",
    "funnel": "Funnel",
    "check_targets": "Targets check",
    "get_fired_alerts": "Alerts that fired",
    "explain_alert": "Why an alert fired",
    "get_budget_pacing": "Budget pacing",
    "get_suggestions": "Agent suggestions",
    "refresh_client_data": "Refreshing data",
    "refresh_status": "Refresh progress",
    "list_view_columns": "Table columns",
    "create_saved_view": "Proposed a view",
    "dashboard_propose_widget": "Dashboard widget",
    "catalog_search": "Metric catalog",
    "propose_sub_agent": "Proposed a sub-agent",
    "use_helper": "Started a helper",
    "get_call_recordings_summary": "Call recordings",
    "analyze_call_recordings": "Call analysis",
    "find_ads": "Ad search",
    "list_ad_accounts": "Ad accounts",
    "list_adsets": "Ad sets",
    "list_creative_tests": "Creative tests",
    "get_creative_test": "Creative test",
    "list_lessons": "Lessons",
    "save_lesson": "Saved a lesson",
    "edit_lesson": "Edited a lesson",
    "remove_lesson": "Removed a lesson",
    "list_agent_lessons": "Agent's lessons",
    "list_sub_agent_lessons": "Sub-agents' lessons",
    "render_ui": "Chart",
    "propose_action": "Proposed a change",
    # Slack (SLACK_TOOLS): the route map shows these as a stop in Slack.
    "list_slack_reports": "Slack reports",
    "list_report_metrics": "Report metrics",
    "list_report_clients": "Report clients",
    # In an agent chat these only put a card up (QA2 A12): the route says so.
    "create_slack_report": "Proposed a report",
    "update_slack_report": "Changing the report",
    "delete_slack_report": "Deleting the report",
    "send_test_slack_report": "Proposed a test send",
    "preview_report": "Building the preview",
    "get_report_draft": "Report draft",
    "propose_report": "Proposing the report",
    "list_slack_channels": "Checking channels",
    "set_agent_slack_channel": "Setting the Slack channel",
    "send_test_agent_report": "Proposed a test send",
    "create_alert": "Proposed an alert",
    "create_custom_metric": "Proposed a custom metric",
    "propose_budget_change": "Proposed a budget change",
    "propose_shift_budget": "Proposed a budget move",
    "propose_bid_strategy": "Proposed a bid change",
    "propose_duplicate_adset": "Proposed an ad set copy",
    "post_weekly_report": "Posting the weekly report to Slack",
    "get_agent_slack_template": "Slack message template",
    "set_agent_slack_template": "Changing the Slack template",
    "reset_agent_slack_template": "Resetting the Slack template",
    # Every other tool an agent or the registry has (QA3 G14: the route said "get ad changes").
    "add_client_note": "Saved a client note",
    "add_exception": "Added an exception",
    "add_lesson": "Saved a lesson",
    "add_memory": "Saved a memory",
    "answer_topic": "Setup answer",
    "apply_card_lines": "Applied card lines",
    "apply_meta_change": "Applied a Meta change",
    "ask_practice_case": "Practice case",
    "compute_custom_metric": "Custom metric value",
    "confirm_playbook": "Confirmed the playbook",
    "create_call_alert": "Call alert",
    "dashboard_apply": "Dashboard change",
    "dashboard_describe": "Dashboard",
    "delete_call_alert": "Deleting a call alert",
    "delete_client_note": "Deleted a client note",
    "delete_custom_metric": "Deleting a custom metric",
    "dismiss_card": "Dismissed a card",
    "draft_client_message": "Drafted a client message",
    "draft_creative_test": "Drafted a creative test",
    "draft_follow_ups": "Drafted follow-ups",
    "draft_playbook": "Drafted the playbook",
    "edit_card": "Edited a card",
    "get_account_health": "Account health",
    "get_ad_changes": "Ad changes",
    "get_top_ads": "Top ads",
    "get_ad_daily_series": "Ads day by day",
    "get_bookings_by_rep_and_ad": "Bookings by rep and ad",
    "get_breakdowns": "Audience breakdowns",
    "get_budgets": "Budgets",
    "get_call_analyses": "Call analyses",
    "get_call_grades": "Call grades",
    "get_call_rubric": "Call rubric",
    "get_call_transcripts": "Call transcripts",
    "get_card": "Agent card",
    "get_client": "Client details",
    "get_client_notes": "Client notes",
    "get_cpl_targets": "CPL targets",
    "get_ghl_contacts": "CRM contacts",
    "get_ghl_opp_stats_monthly": "Pipeline by month",
    "get_ghl_tag_breakdown": "CRM tags",
    "get_lead_quality_by_ad": "Lead quality by ad",
    "get_lead_reach": "Lead reach",
    "get_objection_patterns": "Objection patterns",
    "get_playbook": "Playbook",
    "get_rep_stats": "Rep stats",
    "get_setup_state": "Setup progress",
    "get_uncalled_leads": "Uncalled leads",
    "get_unified_leads": "Leads",
    "grade_calls": "Grading calls",
    "list_available_metric_fields": "Metric fields",
    "list_call_alerts": "Call alerts",
    "list_custom_metrics": "Custom metrics",
    "pause_creative_ads": "Pausing test ads",
    "post_creative_test": "Posting a creative test",
    "run_preview": "Preview run",
    "save_setup_step": "Saved a setup step",
    "scale_creative_test": "Scaling a creative test",
    "set_call_rubric": "Changing the call rubric",
    "set_client_override": "Client override",
    "set_client_target": "Setting a client target",
    "set_purpose": "Setting the purpose",
    "set_rule_param": "Changing a rule",
    "set_schedule": "Setting the schedule",
    "set_slack": "Setting Slack",
    "show_block": "Setup form",
    "show_setup_step": "Setup step",
    "update_alert": "Changing an alert",
    "update_creative_targets": "Changing creative targets",
    "update_custom_metric": "Changing a custom metric",
}
# The tools that work on Slack: each route tool entry for one has kind "slack", and a step running one
# has doing_kind "slack", so the map shows Slack as a stop after the agent.
SLACK_TOOLS = frozenset({
    "list_slack_reports", "list_report_metrics", "list_report_clients", "create_slack_report",
    "update_slack_report", "delete_slack_report", "send_test_slack_report", "preview_report",
    "get_report_draft", "propose_report", "list_slack_channels", "set_agent_slack_channel",
    "send_test_agent_report", "post_weekly_report", "get_agent_slack_template", "set_agent_slack_template",
    "reset_agent_slack_template",
})
SLACK = "slack"

_DETAIL_KEYS = ("date_preset", "preset", "period", "window", "days", "level", "since", "until",
                "start_date", "end_date", "year", "query", "code")


def with_true_time(route: dict | None, seconds: float) -> dict | None:
    """A finished route with the reply's true time, from the request to the answer being sent: the checks
    before the turn and the saving after it included (QA M16: the map said 4-7s on ~30s answers). The first
    step, the addressed agent that ran the whole reply, gets the same time."""
    if not route:
        return route
    seconds = round(max(float(seconds), float(route.get("seconds") or 0)), 1)
    steps = [dict(s) for s in route.get("steps") or []]
    if steps:
        steps[0]["seconds"] = max(seconds, float(steps[0].get("seconds") or 0))
    return {**route, "seconds": seconds, "steps": steps}


def tool_kind(name: str) -> Optional[str]:
    """"slack" for a Slack tool, else None (the entry carries no kind)."""
    return SLACK if name in SLACK_TOOLS else None


def tool_entry(name: str, detail: Optional[str], result=None) -> dict:
    """One `step.tools` entry: {name, label, detail}, plus kind "slack" for a Slack tool. With the call's
    result, a proposal tool's label says what it really did (outcome_label)."""
    entry = {"name": name, "label": (outcome_label(name, result) if result is not None else None) or tool_label(name),
             "detail": detail if name.startswith("ask_") else dated_detail(detail, result)}
    if tool_kind(name):
        entry["kind"] = tool_kind(name)
    return entry


# A proposal tool's route label follows what really happened (QA3 G7: a refused duplicate metric still said
# "Proposed a custom metric").
OUTCOME_PREFIXES = ("Proposed", "Checked")
_DUPLICATE_OF = re.compile(r"existing custom metric '([^']+)'")


def outcome_label(name: str, result) -> Optional[str]:
    """The label for a proposal tool's call from its result: "Checked a custom metric: already exists as CPA"
    when it was refused as a duplicate, "Checked …: not proposed" for another refusal, "…: already waiting" when
    the same card is up already. None when the call did propose (the plain label stands)."""
    label = TOOL_LABELS.get(name) or ""
    if not label.startswith("Proposed "):
        return None
    try:
        parsed = json.loads(result) if isinstance(result, str) else result
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    noun = label[len("Proposed "):]
    if parsed.get("already_waiting"):
        return f"Checked {noun}: already waiting for approval"
    if parsed.get("ok") is False or parsed.get("error"):
        err = str(parsed.get("error") or "")
        dup = (parsed.get("duplicate_of") or {}).get("name") if isinstance(parsed.get("duplicate_of"), dict) else None
        m = _DUPLICATE_OF.search(err)
        if dup or m:
            return f"Checked {noun}: already exists as {dup or m.group(1)}"
        return f"Checked {noun}: not proposed"
    return None


_PRESET_BIT = re.compile(r"^(?:last_\w+|this_\w+|today|yesterday|maximum|lifetime|mtd)$", re.I)
_DATE_BIT = re.compile(r"\d{4}-\d{2}-\d{2}")


def dated_detail(detail: Optional[str], result=None) -> Optional[str]:
    """A tool row's detail with its real dates in place of the raw preset (QA4 G1: the route said "last_7d"):
    the result's own window when it states one ("22–28 Nov"), else the preset resolved to dates. Other bits
    (a level, a search) stay."""
    from ai.team import windows
    dates = windows.label(result) if result is not None else None
    bits = [b.strip() for b in (detail or "").split(", ") if b.strip()]
    rest, presets, isos = [], [], []
    for b in bits:
        if _DATE_BIT.search(b):
            isos.extend(_DATE_BIT.findall(b))
            continue
        (presets if _PRESET_BIT.match(b) else rest).append(b)
    if not dates and isos:
        days = sorted({windows._day(x) for x in isos} - {None})
        dates = windows.short(days[0], days[-1]) if days else None
    if not dates and presets:
        dates = windows.preset_label(presets[0])
        if not dates:
            rest = presets[:1] + rest
    if not dates:
        return detail
    return clip(", ".join([dates, *rest]), SUMMARY_MAX)


def tool_label(name: str) -> str:
    if name in TOOL_LABELS:
        return TOOL_LABELS[name]
    if name.startswith("ask_"):
        return "Asked " + name[4:].replace("_", " ").title()
    return name.replace("_", " ").capitalize()


def tool_detail(args: dict) -> Optional[str]:
    """A few words on what the call covered (its period, search, level), or None."""
    if not isinstance(args, dict):
        return None
    bits = []
    for k in _DETAIL_KEYS:
        v = args.get(k)
        if v in (None, "", [], {}):
            continue
        bits.append(f"{k.replace('_', ' ')} {v}" if k in ("days", "year", "level") else str(v))
    if args.get("start") and args.get("end"):
        bits.append(f"{args['start']} to {args['end']}")
    text = ", ".join(bits)
    return clip(text, SUMMARY_MAX) or None


def clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


_MD = re.compile(r"[*_`#>\[\]]|\(https?://[^)]*\)|:::ui[\s\S]*?:::|\[\[viz:\d+\]\]")
_SUMMARY_LINE = re.compile(r"^\s*SUMMARY:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def split_summary(answer: str) -> tuple[str, Optional[str]]:
    """(answer without its SUMMARY line, the summary) — the delegated prompt asks for one."""
    m = None
    for m in _SUMMARY_LINE.finditer(answer or ""):
        pass
    if not m:
        return (answer or "").strip(), None
    cleaned = (answer[: m.start()] + answer[m.end():]).strip()
    said = clip(m.group(1).strip(" .`"), SUMMARY_MAX)
    # "SUMMARY: Done" says nothing the step's status doesn't (QA4 G9: the route read ", Done Done").
    return cleaned, (None if is_bare_status(said) else said)


_BARE_STATUS = re.compile(r"^(?:done|answered|complete[d]?|finished|ok(?:ay)?|ready|success|n/?a|none)[.!]?$", re.I)


def is_bare_status(text: Optional[str]) -> bool:
    return bool(_BARE_STATUS.match((text or "").strip()))


def owner_text(text):
    """A route text as the owner may see it (QA5 A1, A3): no proposal / step ids (in markdown or with the
    underscore lost too), dates in words."""
    if not text or not isinstance(text, str):
        return text
    from ai.team import grounding, windows
    return windows.humanize_dates(grounding.scrub_ids(text))


def summarize(text: str) -> str:
    """First sentence of an answer in plain words, at most 60 characters."""
    plain = _MD.sub("", owner_text(text or "") or "")
    plain = " ".join(plain.split())
    first = re.split(r"(?<=[.!?])\s", plain, maxsplit=1)[0] if plain else ""
    return "" if is_bare_status(first) else clip(first, SUMMARY_MAX)


# ── Usage ─────────────────────────────────────────────────────────────────────

@dataclass
class Usage:
    """Token usage of one agent's run, updated after every model call, so a
    run cancelled by its timeout still counts what it spent."""
    agent: str
    depth: int
    model: Optional[str] = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_calls: int = 0
    kind: Optional[str] = None      # "helper" for a one-off helper's run; None for an agent
    name: Optional[str] = None      # the helper's name
    parent: Optional[str] = None    # the main agent that started the helper

    def add(self, response) -> None:
        self.model_calls += 1
        u = getattr(response, "usage", None)
        self.prompt_tokens += getattr(u, "input_tokens", 0) or 0
        self.completion_tokens += getattr(u, "output_tokens", 0) or 0


# ── Turn ──────────────────────────────────────────────────────────────────────

@dataclass
class Turn:
    """Everything shared by the runs of one user reply."""
    root_agent: str
    on_change: Optional[Callable[[dict], None]] = None
    t0: float = field(default_factory=lambda: time.monotonic())
    steps: list = field(default_factory=list)
    usages: list = field(default_factory=list)
    proposals: list = field(default_factory=list)
    asks: int = 0
    helpers: int = 0
    limit_hit: Optional[str] = None
    involved: bool = False      # a second agent took part (or was refused): the route is shown
    status: str = "working"
    credits_total: Optional[float] = None   # the charge actually debited, once known
    _rates: Optional[dict] = None           # credit settings, loaded once per reply
    budget: Optional[float] = None          # seconds for the whole reply; None = TURN_BUDGET_SECONDS
    locked: Optional[frozenset] = None      # agents not set up yet (ai/team/setup.py), read once per reply
    lifted_forms: list = field(default_factory=list)   # asked agents' :::ui forms, for the reply (ai/team/forms.py)
    forwarded: Optional[dict] = None        # the owner's press on a lifted form, for the agent that owns it

    # time
    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def budget_seconds(self) -> float:
        return TURN_BUDGET_SECONDS if self.budget is None else self.budget

    def time_left(self) -> float:
        return self.budget_seconds() - self.elapsed()

    def must_answer(self) -> bool:
        """Too little time left for another tool round: every agent in the reply answers now."""
        return self.time_left() <= FINAL_ANSWER_SECONDS

    def ask_timeout(self) -> float:
        """Seconds the next ask may run; <= 0 when no ask may start."""
        left = self.budget_seconds() - PARENT_RESERVE_SECONDS - self.elapsed()
        t = min(ASK_TIMEOUT_SECONDS, left)
        return t if t >= MIN_ASK_SECONDS else 0

    # limits
    def hit(self, limit: str) -> None:
        if self.limit_hit is None:
            self.limit_hit = limit

    # steps
    def add_step(self, agent: str, name: str, *, question: Optional[str], asked_by: Optional[str],
                 status: str = "working") -> dict:
        step = {
            "id": "s_" + uuid.uuid4().hex[:10],
            "agent": agent,
            "name": name,
            "kind": defs.kind_of(agent),
            "status": status,
            "summary": "",
            "question": question,
            "asked_by": asked_by,
            "tools": [],
            "doing": None,      # the tool in hand right now, in plain words; null between tools
            "doing_kind": None,  # "slack" while that tool is a Slack tool (SLACK_TOOLS); null otherwise
            "answer": None,
            "credits": 0.0,
            "seconds": 0.0,
        }
        self.steps.append(step)
        return step

    def step_for(self, agent: str) -> Optional[dict]:
        return next((s for s in self.steps if s["agent"] == agent), None)

    # credits
    def credits_for(self, usage: Usage) -> float:
        if not self._rates:
            return 0.0
        from credits import credits_for_usage
        return round(credits_for_usage(self._rates["rate_mode"], usage.model, usage.prompt_tokens,
                                       usage.completion_tokens, markup=self._rates["markup"]), 4)

    async def load_rates(self, db) -> None:
        if self._rates is not None:
            return
        try:
            from credits import get_credits_settings
            s = await get_credits_settings(db)
            self._rates = {"rate_mode": s["rate_mode"], "markup": s["markup"]}
        except Exception:
            self._rates = {}

    def totals(self) -> dict:
        return {
            "prompt_tokens": sum(u.prompt_tokens for u in self.usages),
            "completion_tokens": sum(u.completion_tokens for u in self.usages),
            "model_calls": sum(u.model_calls for u in self.usages),
        }

    def breakdown(self) -> list[dict]:
        """Per-agent usage for the ledger row: who spent what in this reply."""
        return [{"agent": u.agent, "depth": u.depth, "prompt_tokens": u.prompt_tokens,
                 "completion_tokens": u.completion_tokens, "model_calls": u.model_calls,
                 "credits": self.credits_for(u),
                 **({"kind": u.kind, "name": u.name, "parent": u.parent} if u.kind else {})}
                for u in self.usages]

    # output
    def to_route(self) -> Optional[dict]:
        # Always given for an agent's reply, even when it worked alone: the owner sees what the
        # agent is doing (its step, the tool in hand, the tools used) from the first moment.
        step_credits = [s["credits"] for s in self.steps]
        total = self.credits_total if self.credits_total is not None else round(sum(step_credits), 4)
        return {
            "status": self.status,
            "seconds": round(self.elapsed(), 1),
            "credits": total,
            "limit_hit": self.limit_hit,
            # Ids never reach the route row, the ask text or the panel (QA5 A1); dates are in words (A3).
            "steps": [dict(s, **{k: owner_text(s.get(k)) for k in ("question", "summary", "answer", "doing")},
                           tools=[{**t, **({"detail": owner_text(t["detail"])} if "detail" in t else {})}
                                  for t in s["tools"]])
                      for s in self.steps],
        }

    def changed(self) -> None:
        """Tell the stream the route changed (agent started, tool finished, agent answered)."""
        if self.on_change is None:
            return
        try:
            self.on_change(self.to_route())
        except Exception:
            pass


@dataclass
class Frame:
    """One agent's run inside a reply."""
    turn: Turn
    agent: str                  # "birdy" | "media_buyer" | "sales_coach" | "sub:<id>"
    depth: int
    chain: tuple                # agent keys from the addressed agent down to this one
    step: dict
    usage: Usage
    client_group_id: Optional[str] = None
    client_name: Optional[str] = None
    sub: object = None          # the SubAgent record, for "sub:<id>" frames
    parent_main: Optional[str] = None   # for a sub-agent: its main agent's key
    helper: bool = False        # a one-off helper (delegation.use_helper): reads only, asks and proposes nothing
    window: Optional[dict] = None   # {"start_date", "end_date"} this run was asked about (delegation, QA M9)

    def parent_is_birdy(self) -> bool:
        """Asked directly by Birdy (the chain ends ..., birdy, this agent)."""
        return len(self.chain) >= 2 and self.chain[-2] == defs.BIRDY

    @property
    def nested(self) -> bool:
        return self.depth > 0


def new_turn(agent: str, *, client_group_id=None, client_name=None, on_change=None, model=None) -> Frame:
    """The root frame of a reply addressed to `agent`."""
    turn = Turn(root_agent=agent, on_change=on_change)
    step = turn.add_step(agent, defs.NAMES[agent], question=None, asked_by=None)
    usage = Usage(agent=agent, depth=0, model=model)
    turn.usages.append(usage)
    return Frame(turn=turn, agent=agent, depth=0, chain=(agent,), step=step, usage=usage,
                 client_group_id=client_group_id, client_name=client_name)
