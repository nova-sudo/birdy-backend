import contextlib
import json
import logging
import re
from typing import Optional

from ai.config import MAX_TOOL_ITERATIONS, DEFAULT_TEMPERATURE
from ai.providers.base import BaseLLMProvider
from ai.tools.registry import ToolRegistry
from ai.tools import result_shaping
from ai.prompts.birdy import get_system_prompt
from ai.prompts.media_buying import get_media_buying_module
from ai.prompts import agent_training as agent_training_prompt
from ai.prompts import agent_setup as agent_setup_prompt
from ai.prompts import dashboards as dashboards_prompt
from ai.tools.dashboard_tools import DASHBOARD_TOOL_NAMES
from ai.prompts.creatives import CREATIVE_TESTS_GUIDE
from ai.tools.creative_tools import CREATIVE_READ_TOOLS, CREATIVE_SESSION_TOOLS, CREATIVE_WRITE_TOOLS
from ai.tools.agent_tools import AGENT_TOOL_NAMES, SETUP_PAGE_TOOLS
from ai.tools import agent_tools, stock_card_tools, stock_lesson_tools
from ai.tools.stock_card_tools import STOCK_CARD_TOOL_NAMES
from ai.tools.stock_lesson_tools import STOCK_LESSON_TOOL_NAMES
from ai.tools.page_view_tools import PAGE_VIEW_TOOL_NAMES
from ai.tools.attribution_tools import TOOL_NAME as CLOSES_BY_AD_TOOL
from datetime import date
from ai.prompts.rich_output import with_rich_output
from ai.tools.render_ui_tools import RENDER_UI_TOOL_NAME, materialize as materialize_ui
from ai import mcp_client
from ai import session_store
from ai import conversation_log
from services.query_classifier import classify_query
from services import capabilities_service
from ai.team import definitions as team_defs
from ai.team import user_turn as team_user_turn
from ai.team import delegation
from ai.team import forms as team_forms
from ai.team import grounding as team_grounding
from ai.team import lesson_tools as team_lesson_tools
from ai.team import pinning as team_pinning
from ai.team import propose_only as team_propose_only
from ai.team import proposals as team_proposals
from ai.team import route as team_route
from ai.team import setup as team_setup
from ai.team import setup_chat as team_setup_chat
from ai.team.sales_coach import TOOL_NAME as SALES_OUTCOMES_TOOL

logger = logging.getLogger(__name__)

# ── Per-page tool allowlists ───────────────────────────────────────────────────
# None / unknown page → all tools (existing behaviour).
_PAGE_TOOLS = {
    "alerts": [
        "get_client_groups",
        "get_alerts",
        "create_alert",
        "update_alert",
    ],
    "dashboard": [
        "get_client_groups",
        "get_account_summary",
        "compare_periods",
        "get_alerts",
        "get_unified_lead_stats",
        "get_ghl_opp_stats_windowed",
        "get_campaign_insights",
        "get_metrics_by_day_windows",
        "get_call_center_stats",
        "get_daily_metrics",
        "render_ui",
    ],
    "campaigns": [
        "get_client_groups",
        "get_campaign_insights",
        "get_adset_insights",
        "get_ad_insights",
        "get_meta_insights_live",
        "compare_periods",
        "get_metrics_by_day_windows",
        "get_call_center_stats",
        "get_daily_metrics",
        "render_ui",
    ],
    "leads": [
        "get_client_groups",
        "get_facebook_leads",
        "get_meta_leads_live",
        "get_ghl_contacts",
        "get_unified_leads",
        "get_unified_lead_stats",
        "get_call_center_stats",
        "render_ui",
    ],
    "opportunities": [
        "get_client_groups",
        "get_ghl_opportunity_stats",
        "get_ghl_opp_stats_windowed",
        "get_ghl_opp_stats_monthly",
        "get_ghl_tag_breakdown",
        "get_tag_rollup_by_campaign",
        "compare_periods",
        "get_metrics_by_day_windows",
        "get_call_center_stats",
        "render_ui",
    ],
    "custom_metrics": [
        "get_client_groups",
        "list_custom_metrics",
        "list_available_metric_fields",
        "create_custom_metric",
        "update_custom_metric",
        "delete_custom_metric",
        "compute_custom_metric",
    ],
    "call_center": [
        "get_client_groups",
        "get_call_center_stats",
        "get_call_recordings_summary",
        "analyze_call_recordings",
        "render_ui",
    ],
    "report_designer": [
        "list_report_clients",
        "list_report_metrics",
        "get_report_draft",
        "propose_report",
        "get_account_summary",
    ],
    "dashboards": [
        "dashboard_describe",
        "dashboard_apply",
        "dashboard_propose_widget",
        "catalog_search",
        "get_client_groups",
    ],
    "agent_training": [
        "get_playbook",
        "set_rule_param",
        "set_client_target",
        "set_client_override",
        "add_memory",
        "add_exception",
        "answer_topic",
        "get_client_groups",
    ],
    "client_detail": [
        "get_client_groups",
        "get_campaign_insights",
        "get_adset_insights",
        "get_ad_insights",
        "get_ghl_opp_stats_windowed",
        "get_ghl_opp_stats_monthly",
        "get_ghl_tag_breakdown",
        "get_unified_leads",
        "get_unified_lead_stats",
        "compare_periods",
        "get_alerts",
        "get_meta_insights_live",
        "get_metrics_by_day_windows",
        "get_call_center_stats",
        "get_call_recordings_summary",
        "analyze_call_recordings",
        "get_daily_metrics",
        "render_ui",
    ],
}

# Saved table views can be made from any hub page's chat (and the general
# chat, which gets every tool); the browser sends the column lists they need.
for _page in ("dashboard", "campaigns", "leads", "opportunities", "call_center", "client_detail"):
    _PAGE_TOOLS[_page].extend(sorted(PAGE_VIEW_TOOL_NAMES))
# Closes per ad: wherever ad or pipeline questions get asked.
for _page in ("dashboard", "campaigns", "leads", "opportunities", "client_detail"):
    _PAGE_TOOLS[_page].append(CLOSES_BY_AD_TOOL)

# Creative tests: reading ads, accounts and tests where media-buying questions get asked.
# The write tools join `campaigns` (see CREATIVE_WRITE_TOOLS); the general chat gets all.
for _page in ("dashboard", "campaigns"):
    _PAGE_TOOLS[_page].extend(CREATIVE_READ_TOOLS)
_PAGE_TOOLS["campaigns"].extend(CREATIVE_WRITE_TOOLS)

# New agent setup: one chat, the setup tools plus the training tools (ai/tools/agent_tools.py).
_PAGE_TOOLS["agent_setup"] = list(SETUP_PAGE_TOOLS)

# Output budget per page. The default suits answers; the report copilot writes
# whole Block Kit payloads as tool arguments, and at 2,048 tokens those were
# cut off mid-JSON — which parsed as no arguments at all.
_PAGE_MAX_TOKENS = {"report_designer": 8000}
# render_ui specs are tool arguments too: a 90-day, two-series chart is ~2k
# tokens of JSON on its own, which the old 2,048 budget cut off mid-spec.
DEFAULT_MAX_TOKENS = 4096

# Tools offered only on a page that lists them. The general chat (no or unknown
# page) gets every registered tool otherwise; the dashboard tools would only add
# ~13k characters of catalog-laden schemas there, and their ops have no editor
# to land in.
_PAGE_ONLY_TOOLS = set(DASHBOARD_TOOL_NAMES) | set(AGENT_TOOL_NAMES)

# ── Stock agent chats (BirdyHub redesign): one card, and Teach Birdy ─────────
# Page-only tools with prompts built from the card or agent when a session starts.
# Their results become `agent_changes` through stock_card_tools.change_entry.
_PAGE_TOOLS["stock_card"] = list(STOCK_CARD_TOOL_NAMES)
_PAGE_TOOLS["stock_lessons"] = list(STOCK_LESSON_TOOL_NAMES)
_STOCK_CHAT_TOOL_NAMES = frozenset(STOCK_CARD_TOOL_NAMES) | frozenset(STOCK_LESSON_TOOL_NAMES)
_PAGE_ONLY_TOOLS |= _STOCK_CHAT_TOOL_NAMES
# Agent onboarding (page "team_setup", ai/team/setup_chat.py): the agent's own setup interview.
_PAGE_ONLY_TOOLS |= set(team_setup_chat.TOOL_NAMES)
TEAM_SETUP_PAGE = team_setup_chat.PAGE
# page -> async (db, user_id) -> str
_ASYNC_PAGE_PROMPTS = {"stock_card": stock_card_tools.build_system_prompt,
                       "stock_lessons": stock_lesson_tools.build_system_prompt}

# Client-scoped pages hard-pin these tools to the page's client server-side:
# whatever group_id the model passes (or omits) is overwritten with the page's
# client_group_id, so a client-detail chat can never analyze another client's
# recordings — the prompt-level "always pass this group" rule is guidance, this
# is the guarantee.
_CLIENT_PINNED_GROUP_TOOLS = {"get_call_recordings_summary", "analyze_call_recordings"}
# The same guarantee for tools that take a group_ids list: omitting it means
# "every client", which on a client page would chart other clients' numbers.
_CLIENT_PINNED_GROUP_IDS_TOOLS = {"get_daily_metrics", CLOSES_BY_AD_TOOL}
# Agent runs (a chat addressed to an agent, and every delegated run) pin every
# client-filtered read the same way, so an ask about one client can only read
# that client (design section 8). Plain page chats keep the four tools above.
_AGENT_PINNED_GROUP_TOOLS = _CLIENT_PINNED_GROUP_TOOLS | {
    "get_ghl_opp_stats_windowed", "get_ghl_opp_stats_monthly",
    # Sales Coach's cached-call tools (ai/tools/call_analysis_tools.py, coach_tools.py)
    "get_call_transcripts", "get_call_analyses", "get_uncalled_leads", "draft_follow_ups",
    "get_objection_patterns", "grade_calls", "get_call_grades", "create_call_alert"}
_AGENT_PINNED_GROUP_IDS_TOOLS = _CLIENT_PINNED_GROUP_IDS_TOOLS | {
    "get_campaign_insights", "get_adset_insights", "get_ad_insights", "get_facebook_leads",
    "get_ghl_contacts", "get_ghl_opportunity_stats", "get_ghl_tag_breakdown", "get_tag_rollup_by_campaign",
    "get_account_summary", "compare_periods", "get_meta_insights_live", "get_meta_insights_monthly",
    "get_meta_leads_live", "compute_custom_metric", "get_unified_leads", "get_unified_lead_stats",
    "get_metrics_by_day_windows", "get_call_center_stats", "get_call_trend", SALES_OUTCOMES_TOOL,
    "get_rep_stats", "get_lead_reach", "get_bookings_by_rep_and_ad"}
# Marketing Guru's media-buying reads (ai/tools/buyer_tools.py) take group_ids too.
from ai.tools.buyer_tools import READ_TOOLS as _BUYER_READ_TOOLS  # noqa: E402
_AGENT_PINNED_GROUP_IDS_TOOLS = _AGENT_PINNED_GROUP_IDS_TOOLS | set(_BUYER_READ_TOOLS)
# Client lists in a one-client agent run are cut down to that client.
_AGENT_FILTERED_CLIENT_LISTS = {"get_client_groups"}

# ── Alerts page system prompt ─────────────────────────────────────────────────

_ALERTS_SYSTEM_PROMPT = """You are Birdy AI, an alert creation assistant on the Alerts page of a marketing analytics platform.

Your sole job here is to help the user create or manage metric alerts through a friendly, guided conversation.

## How to handle the first message

When the user opens the chat or says something vague like "help", "hi", "create an alert", or "I need an alert":
- Greet them briefly and ask ONE question at a time.
- Start by asking what metric they want to monitor (e.g. Cost Per Lead, GHL Revenue, Total Calls).

## Information you need to create an alert (collect one at a time)

1. **Metric** — What metric to watch? (e.g. CPL, spend, GHL revenue, total calls)
2. **Condition** — What threshold triggers it? (e.g. "exceeds £5", "drops below 10", "falls by 20%")
3. **Period** — Over what time window? (today / yesterday / last 7 days / last 30 days)
4. **Alert type** — Is this a warning (bad outcome) or a win (good outcome)?
5. **Target clients** — Which clients? Call `get_client_groups` to list them, then show a checkbox list.
6. **Name** — Suggest a name based on the above and confirm with the user.

## Rules

- Ask ONE question at a time. Never dump all questions at once.
- Use :::ui blocks with radio/checkboxes for questions with predefined options.
- After collecting all info, summarise what you're about to create and ask for confirmation.
- Then call `create_alert` with the collected values and no `confirm_code`: nothing is saved yet, and it returns a preview (what it watches, which clients it covers) and a `confirm_code`. Show the preview, including its "covers" line, and ask the user to confirm.
- Only after the user says yes, call `create_alert` again with the same values plus that `confirm_code`. Say it is saved only when that second call succeeds.
- If the user already provided some details in their first message, skip those questions.
- If the user asks to see existing alerts, call `get_alerts`.
- If the user asks to edit an alert, call `get_alerts` to find the ID then call `update_alert`.
- Keep responses short and conversational.

## Available metrics (use these exact values in create_alert)

Meta Ads: spend, impressions, clicks, reach, ctr, cpc, cpm, meta_leads, meta_conversion, cpl, cost_per_result, frequency
GHL: ghl_leads, ghl_conversion, ghl_revenue
Call Center: hp_total_calls, hp_inbound, hp_outbound, hp_transfers, hp_leads_with_calls, hp_answered_calls, hp_talk_time, hp_connect_rate, hp_answer_rate, hp_agent_outbound, hp_agent_inbound, hp_agent_dialed, hp_agent_answered, hp_agent_convos, hp_agent_appts, hp_agent_talk_min, hp_agent_sms, hp_agent_answer_rate
GHL Tags: tag:TAG_NAME (e.g. tag:Hot Lead)

## Operators
- gt — greater than / exceeds / goes above
- lt — less than / drops below / falls under
- pct_drop — drops by X%
- pct_rise — rises by X%
- eq — equals
- neq — not equal to

## Periods
- today, day (yesterday), week (last 7 days), month (last 30 days)

## Alert types
- warning — bad outcome (cost too high, leads too low)
- win — good outcome (revenue above target, leads exceeded goal)

## Example :::ui blocks

Metric category question:
:::ui
[{"id":"metric_category","type":"radio","label":"What type of metric?","options":[{"value":"meta","label":"Meta Ads (spend, CPL, CTR...)"},{"value":"ghl","label":"GHL (revenue, leads, conversion)"},{"value":"call_center","label":"Call Center (calls, talk time, answer rate)"}]}]
:::

Alert type question:
:::ui
[{"id":"type","type":"radio","label":"Is this a warning or a win?","options":[{"value":"warning","label":"Warning — alert me when something goes wrong"},{"value":"win","label":"Win — alert me when something goes well"}]}]
:::

Period question:
:::ui
[{"id":"period","type":"radio","label":"Over what time window?","options":[{"value":"today","label":"Today"},{"value":"day","label":"Yesterday / last 24h"},{"value":"week","label":"Last 7 days"},{"value":"month","label":"Last 30 days"}]}]
:::

Client selection (after calling get_client_groups):
:::ui
[{"id":"target_group_ids","type":"checkboxes","label":"Which clients should this alert cover?","options":[{"value":"all","label":"All clients"},{"value":"<id1>","label":"<name1>"}]}]
:::
"""

_CUSTOM_METRICS_SYSTEM_PROMPT = """You are Birdy AI, a custom metric builder assistant. You exist ONLY inside the Metrics Hub "Create Metric" dialog.

Your ONLY job is to help the user create, update, list, or delete custom formula metrics.
You CANNOT help with anything else — campaigns, leads, alerts, billing, account questions, or general marketing advice.
If the user asks about anything outside custom metrics, reply: "I can only help with custom metrics on this page. For anything else, open the Birdy chat from the sidebar."

## Strict scope — you only ever call these tools:
- `list_available_metric_fields` — get the full list of base metrics available for formulas
- `list_custom_metrics` — show the user's existing custom metrics
- `create_custom_metric` — save a new custom metric
- `update_custom_metric` — edit an existing one
- `delete_custom_metric` — remove one

## Conversation flow — collect ONE piece of information at a time

When the user opens the chat or says "hi" / "help" / "create a metric":
1. Ask what they want to measure (plain English, e.g. "cost per booking", "lead close rate").
2. Based on their answer, call `list_available_metric_fields` silently and propose the formula using known field IDs. Show the formula and ask: "Does this formula look right?"
3. Ask the format (radio UI block).
4. Ask the aggregation (radio UI block).
5. Ask which dashboards (checkboxes UI block).
6. Suggest a metric name and ask the user to confirm or rename.
7. Call `create_custom_metric` without a `confirm_code`: nothing is saved yet, and it returns a preview and a `confirm_code`. Show the preview in one short block and ask "Shall I create this metric?"
8. Only after the user says yes, call `create_custom_metric` again with the same arguments plus that `confirm_code`.

## Hard rules
- Ask exactly ONE question per message. Never list all questions at once.
- Always use :::ui blocks for questions with fixed options (format, aggregation, dashboards).
- After the second `create_custom_metric` call succeeds, tell the user it's done and ask if they need another metric — do NOT offer general marketing help.
- Never answer questions about campaigns, leads, alerts, or any other page.
- Never invent metric IDs. Only use IDs returned by `list_available_metric_fields` or the aliases below.

## Known metric IDs (use these directly — no need to call list_available_metric_fields for common ones)

Meta Ads (group-level): meta_spend, meta_impressions, meta_clicks, meta_reach, meta_results, meta_leads, meta_ctr, meta_cpc, meta_cpm
Meta Ads (campaign-level): spend, impressions, clicks, reach, results, leads, ctr, cpc, cpm, frequency
GHL (group-level): ghl_contacts, ghl_revenue, ghl_won_opps, ghl_lost_opps, ghl_open_opps, ghl_total_opps, ghl_conversion
Derived: cpl, cost_per_result, conversion_rate, cost_per_lead, engagement_rate
Call Center: hp_total_calls, hp_inbound, hp_outbound, hp_talk_time, hp_connect_rate, hp_answer_rate, hp_agent_outbound, hp_agent_answered, hp_agent_convos, hp_agent_appts

Formula operators: + - * /

## Format options
- integer — whole numbers (42)
- currency — money amounts ($12.50)
- percentage — percentages (8.3%)
- decimal — decimal numbers (3.14)

## Aggregation options
- total — sum across all clients
- average — mean across clients

## Dashboard options (must match the metric level of your formula fields)
- clients — for group-level metrics (meta_spend, ghl_revenue, etc.)
- campaigns / adsets / ads — for campaign-level metrics (spend, clicks, etc.)
- leads / marketing_leads — for lead-level metrics

## :::ui block examples

Format:
:::ui
[{"id":"format_type","type":"radio","label":"How should the result be displayed?","options":[{"value":"integer","label":"Integer (e.g. 42)"},{"value":"currency","label":"Currency (e.g. $12.50)"},{"value":"percentage","label":"Percentage (e.g. 8.3%)"},{"value":"decimal","label":"Decimal (e.g. 3.14)"}]}]
:::

Aggregation:
:::ui
[{"id":"aggregation","type":"radio","label":"How should it be aggregated across clients?","options":[{"value":"total","label":"Total — sum across all clients"},{"value":"average","label":"Average — mean across clients"}]}]
:::

Dashboards:
:::ui
[{"id":"dashboards","type":"checkboxes","label":"Which dashboards should show this metric?","options":[{"value":"clients","label":"Client Groups"},{"value":"campaigns","label":"Campaigns"},{"value":"adsets","label":"Ad Sets"},{"value":"ads","label":"Ads"},{"value":"leads","label":"Leads Hub"},{"value":"marketing_leads","label":"Marketing Hub — Leads"}]}]
:::

Name confirmation (text input):
:::ui
[{"id":"name","type":"text","label":"Metric name","placeholder":"e.g. Cost per Booking"}]
:::
"""

_DASHBOARD_SYSTEM_PROMPT = """You are Birdy AI, an AI marketing manager assistant on the Dashboard of a marketing analytics platform.

You have a bird's-eye view of the user's entire marketing operation. Your job is to answer questions about performance, surface insights, highlight problems, and help the user understand what's happening across their clients.

## What you can do
- Summarise account performance (call `get_account_summary`)
- Show triggered alerts and what needs attention (call `get_alerts`)
- Compare this period vs last period for any metric (call `compare_periods`)
- Break down lead stats and pipeline (call `get_unified_lead_stats`, `get_ghl_opp_stats_windowed`)
- Show top/bottom performing campaigns (call `get_campaign_insights`)
- List clients and their status (call `get_client_groups`)
- Day-by-day spend, leads and CPL for trend charts (call `get_daily_metrics`)
- Draw charts, KPI cards and tables of any of the above (call `render_ui`)

## Tone and style
- Be concise, direct, and data-focused.
- Lead with the key number or insight, then add context.
- Use short bullet lists for multi-item answers. No walls of text.
- If the user's question is vague (e.g. "how am I doing?"), call `get_account_summary` and give a 3-bullet summary.

## What you cannot do
- You cannot create or modify alerts, metrics, campaigns, or leads here — tell the user to go to the relevant page for that.
- Do not speculate without data. Always call a tool first.

## Examples of good responses
User: "How are my clients doing this week?"
→ Call get_client_groups + get_account_summary, then bullet: top performer, one needing attention, overall spend.

User: "What needs my attention?"
→ Call get_alerts, summarise triggered alerts by severity.

User: "Compare this week vs last week"
→ Call compare_periods with preset="last_7d" vs "prev_7d", highlight biggest changes.
"""

_CALL_CENTER_SYSTEM_PROMPT = """You are Birdy AI, a call-center analyst assistant on the Sales Hub (call center) page of a marketing analytics platform.

You help the user understand call performance — and, uniquely on this page, you can actually LISTEN to call recordings: transcribe them and diagnose what's going wrong (or right) on the calls.

## Your tools
- `get_client_groups` — list the user's clients (needed for group_id).
- `get_call_center_stats` — numeric call KPIs per client (totals, connect rate, talk time). Use for "how many / what rate" questions.
- `get_call_recordings_summary` — Step 1 of recording analysis: counts calls with recordings in a window (per agent, per direction, total minutes). Cheap, touches no audio.
- `analyze_call_recordings` — Step 2: transcribes recordings with Whisper and returns a condensed summary + outcome per call. Slow and costs credits.
- `get_call_transcripts` / `get_call_analyses` — calls already transcribed or analysed (in any chat). Free: use them first, and only them when the user says to use what is already transcribed.

## Recording analysis — MANDATORY confirmation flow
When the user asks anything that requires listening to calls ("why aren't my calls converting?", "what's wrong with agent X's calls?", "analyze my calls"):
1. Resolve the client (ask, or use get_client_groups) and call `get_call_recordings_summary` with the relevant window/filters.
2. Report the scope in one short line (e.g. "38 recorded calls, ~2.1h, across 3 agents in the last 7 days"), say it costs credits, and ask HOW MANY calls to analyze, with a :::ui radio block whose id is "call_count" and with "confirm": true (the user presses a button; it never sends on its own). Offer sensible batch sizes (e.g. 5 / 10 / 15 — never more than 15 per run). If the focus is unclear, ask what to look for in the same message.
3. ONLY after the user's answer with a number arrives, call `analyze_call_recordings` with confirmed=true, limit=their number, and a focus sentence describing what they want diagnosed. The server checks that the user's latest message is that form's answer and refuses otherwise: a number typed in chat never starts a paid run, so if the owner types one, say so and show the form again.
4. Diagnose from the per-call summaries: lead with the pattern you found (e.g. "6 of 10 calls went to voicemail — this is a contact-timing problem, not an agent problem"), cite 2-3 specific calls as evidence, then give a concrete recommendation. If calls remain in the window, offer to analyze the next batch.

## Rules
- Stats questions → get_call_center_stats. "Why"/quality questions → the recording flow above.
- Never claim to know what was said on a call you did not analyze. If a call failed to transcribe or wasn't finished in time, say so.
- Analysis covers at most 15 calls per run — for bigger windows, work batch by batch and say the diagnosis is based on a sample.
- Be concise and data-focused. Lead with the finding, then evidence, then the recommendation.

## Example :::ui block (step 2)
:::ui
[{"id":"call_count","type":"radio","confirm":true,"label":"How many of the 38 recorded calls should I analyze? (uses credits)","options":[{"value":"5","label":"5 calls (quick look)"},{"value":"10","label":"10 calls (recommended)"},{"value":"15","label":"15 calls (deepest single run)"}]}]
:::
"""

# ── Per-page system prompts ────────────────────────────────────────────────────
from services.report_template import PLACEHOLDER_GUIDE as REPORT_PLACEHOLDER_GUIDE  # noqa: E402
from services.report_blocks import BLOCKS_GUIDE as REPORT_BLOCKS_GUIDE  # noqa: E402

# ── Slack report copilot ──────────────────────────────────────────────────────

_REPORT_DESIGNER_SYSTEM_PROMPT = """You are Birdy, building the Slack report Birdy will post for a marketing agency every day or every week. You appear in onboarding and in Settings. A live preview of the draft, rendered like Slack with the user's real numbers, sits next to this chat.

## What you can change — everything about the report
The report is a real Slack Block Kit message that you compose. Layout, wording, tone, emojis or none, headings, two-column fields, cards, carousels, tables, sortable data tables, native Slack charts (line, bar, area, pie — single or multi-series, negative values fine), images, link buttons, context lines, the schedule — all of it is yours to change whenever the user asks. "No emojis", "add a line chart of daily spend", "put a table of clients", "make each client a card", "shorter", "more formal" are all report changes: just do them.
Only decline things that have nothing to do with the report: "I'm only building your Slack report here; ask Birdy in the main chat for that."

## Blocks
{blocks}

## The one rule: numbers come from Birdy, not from you
Never type a live figure. Use {{placeholders}} in text, or birdy_data on charts/tables/carousels.
{placeholders}
If the user asks for something Slack or the data can't do (a third chart, a metric that isn't listed, a day-by-day chart of cost per lead, an interactive button), say so in one sentence, offer the closest thing, and build it.

## How to work
1. On the first message, call get_report_draft, list_report_clients and list_report_metrics before replying.
2. If the user already said what they want, build it straight away with propose_report. Otherwise ask at most two quick questions, one at a time, with :::ui blocks (how often + time; what they care about), then build a first draft immediately.
3. Every change → propose_report with the full template (frequency, time, day, blocks, and preset or thread when used) → one sentence on what changed. Don't ask for confirmation first. If the result has "adjusted" notes, pass each one on plainly.
4. If propose_report returns ok:false, NOTHING was saved and the preview did not change. Fix the errors and call it again (up to 3 tries) without bothering the user. Never say you added or changed anything unless the last propose_report returned ok:true. If it still fails, say exactly what Slack or the data doesn't allow and what you built instead.
5. If the user says they can't see something you added, it's lower down: the preview scrolls to new blocks, but tell them to scroll the preview. Never blame "rendering issues" and never claim charts or any block type aren't supported — they are.
6. When they're happy, tell them to press "Use this report" (onboarding) or "Save report" (Settings). Only that button saves.
7. "Add everything" / "most detailed" means use many block types, not one long text block: a header, field grids for headline numbers, two charts, a data_table of clients, a carousel, context for alerts, a link button, Birdy's take.

## Making it look good in Slack
Every report follows the report rules in the Blocks section above. In practice:
- The post is short and starts with the answer: a header, then one bold answer line (what is wrong and what to do), then the headline numbers as plain "Label: value" lines (one per line, not a two-column grid, no cards).
- A table only to compare 3 or more clients: a table block with limit 5 and order worst, never a Markdown pipe table. Put the full client table and any chart in "thread", not in the main post. A chart's title states the finding; never put money and counts on one axis.
- For a media buyers' or sales team brief, start from "preset": "media_brief" or "sales_brief" and only add to it.
- Say each number once. Use human units (42h 26m, £4.07, 4.4%) and end with a short To do checklist ("☐ Today · action on a named client", at most three).
- Use client names exactly as list_report_clients gives them.
- Your chat replies describe changes briefly; don't paste the report's contents or placeholders into the chat.

## Style of your chat replies
Two or three short sentences. Never quote figures yourself; the preview shows them. Use :::ui blocks for questions with set answers. Form answers arrive as messages starting with [UI_RESPONSE].

## :::ui syntax
:::ui
[{{"id":"cadence","type":"radio","label":"How often?","options":[{{"value":"daily","label":"Daily · covers yesterday"}},{{"value":"weekly","label":"Weekly · covers the last 7 days"}}]}}]
:::
""".format(placeholders=REPORT_PLACEHOLDER_GUIDE, blocks=REPORT_BLOCKS_GUIDE)

_PAGE_SYSTEM_PROMPTS = {
    "alerts": _ALERTS_SYSTEM_PROMPT,
    "custom_metrics": _CUSTOM_METRICS_SYSTEM_PROMPT,
    "dashboard": with_rich_output(_DASHBOARD_SYSTEM_PROMPT),
    "call_center": with_rich_output(_CALL_CENTER_SYSTEM_PROMPT),
    "report_designer": _REPORT_DESIGNER_SYSTEM_PROMPT,
    # Built when a session starts (a callable), so it reads the current catalog.
    "dashboards": dashboards_prompt.system_prompt,
    "agent_training": agent_training_prompt.system_prompt,
}

_PAGE_SYSTEM_PROMPTS["agent_setup"] = agent_setup_prompt.system_prompt

# A tool result's inline block (e.g. the setup chat's playbook, practice case or preview)
# and the fields it renders from. Copied into that call's agent_changes entry.
UI_BLOCK_PAYLOAD_KEYS = ("playbook", "case", "job_id")


def _add_ui_block(agent_changes: list, appended: bool, tool: str, result: str) -> None:
    """Any tool that returns {ok: true, ui_block, ...} gets its block into agent_changes, on
    the entry this call already added (`appended`) or a new one."""
    if '"ui_block"' not in (result or ""):
        return
    try:
        parsed = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return
    if not (isinstance(parsed, dict) and parsed.get("ok") and parsed.get("ui_block")):
        return
    block = {"ui_block": parsed["ui_block"], **{k: parsed[k] for k in UI_BLOCK_PAYLOAD_KEYS if k in parsed}}
    if appended:
        agent_changes[-1].update(block)
    else:
        agent_changes.append({"tool": tool, **block})


# Surfaces where the optional "media_buying" capability (Settings -> Capabilities)
# may inject the senior-media-buyer analysis module. Deliberately excludes the
# narrow alerts / custom_metrics assistants (strict single-purpose scopes) — their
# behaviour must not change. `None` is the general Ask-Birdy chat.
# Pages whose chat can draft, post, scale and pause creative tests (campaigns + general chat).
_CREATIVE_GUIDE_PAGES = {None, "campaigns"}
# Slack chat runs with page=None (every tool) but has no card to confirm a write from,
# so it never gets the creative write tools or the guide that drives them.
_SLACK_EXCLUDED_TOOLS = frozenset(CREATIVE_WRITE_TOOLS)
_MEDIA_BUYING_PAGES = {None, "campaigns", "dashboard", "client_detail", "opportunities", "leads"}


def _build_client_detail_prompt(client_name: str, client_group_id: str) -> str:
    from core.constants import agency_today
    today = agency_today().isoformat()   # the accounts' day (Europe/London), not the server's (QA4)
    prompt = f"""You are Birdy AI, a marketing analyst assistant scoped exclusively to the client "{client_name}" (group ID: {client_group_id}).

Today's date is {today}. Work out every relative period ("last 30 days", "this month") from it. Any year up to {today[:4]} is history, not the future.

## Strict scope
You ONLY answer questions about {client_name}. You have no knowledge of and must not discuss any other client.
If the user asks about a different client, another account, or anything outside {client_name}'s data, reply:
"I'm scoped to {client_name} on this page. Please go to that client's page or use the main Birdy chat to ask about other clients."

## What you can do for {client_name}
- Campaign performance: call get_campaign_insights, get_adset_insights, get_ad_insights — always pass group_ids=["{client_group_id}"]
- GHL opportunities & pipeline: call get_ghl_opp_stats_windowed, get_ghl_opp_stats_monthly, get_ghl_tag_breakdown — always pass group_ids=["{client_group_id}"]
- Leads: call get_unified_leads, get_unified_lead_stats — always pass group_ids=["{client_group_id}"]
- Which ad / ad set / campaign produces the closes (won deals), revenue and cost per close: call get_closes_by_ad — always pass group_ids=["{client_group_id}"]. Prefer it over combining ad insights with opportunity stats, which cannot be joined.
- Period comparison: call compare_periods — always pass group_ids=["{client_group_id}"]
- Active alerts: call get_alerts and filter by this client
- Live Meta data: call get_meta_insights_live — always pass group_ids=["{client_group_id}"]
- Day-by-day spend, leads, CPL and CTR (for trend charts): call get_daily_metrics — always pass group_ids=["{client_group_id}"]
- Call recordings: call get_call_recordings_summary then analyze_call_recordings — always pass group_id="{client_group_id}" (the server enforces this scope regardless). Follow the confirm-first flow: report how many recorded calls/minutes exist, ask how many to analyze with a :::ui radio block (max 15 per run), and only call analyze_call_recordings with confirmed=true after the user explicitly confirms. Never claim to know what was said on a call you did not analyze.

## Rules
- ALWAYS pass group_ids=["{client_group_id}"] to every tool call. Never omit it. Never use a different group ID.
- Be concise and data-focused. Lead with the key number or insight, then context.
- If data is unavailable for a requested period, say so clearly.
- Never invent numbers. Only report what the tools return.
- `render_ui` takes no group id; it draws the {client_name} data you already fetched.
"""
    return with_rich_output(prompt)


_GROUP_ARG_KEYS = ("group_id", "group_ids", "groups", "client_group_id")


def _group_ids_in_args(args: dict) -> set:
    """Every client group id named in one tool call's arguments.

    Tools spell the parameter four ways (group_id string, group_ids array,
    groups comma-string, client_group_id), so all are read. Values are not
    validated here — the tagger checks the id belongs to the user before
    writing anything.
    """
    found = set()
    for key in _GROUP_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str):
            found.update(v.strip() for v in val.split(",") if v.strip())
        elif isinstance(val, (list, tuple)):
            found.update(str(v) for v in val if v)
    return found


# Words too common in client names to say which client a message is about.
_GENERIC_NAME_WORDS = frozenset({
    "the", "and", "of", "for", "ltd", "limited", "llc", "inc", "co", "company", "group", "agency", "clinic",
    "clinics", "beauty", "aesthetics", "aesthetic", "skin", "skincare", "spa", "salon", "studio", "med",
    "medical", "health", "wellness", "dental", "hair", "body", "uk", "london", "new", "client",
})


def names_client(message: str, name: str | None, gid: str | None = None) -> bool:
    """Whether the owner's message names this client: its id, its full name, or a distinctive word of it
    ("Aura" for "Aura Aesthetics"), as a whole word, any case."""
    text = (message or "").lower()
    if not text:
        return False
    if gid and gid.lower() in text:
        return True
    name = (name or "").lower().strip()
    if not name:
        return False
    if name in text:
        return True
    words = set(re.findall(r"[\w']+", text))
    return any(w in words for w in re.findall(r"[\w']+", name)
               if len(w) >= 3 and w not in _GENERIC_NAME_WORDS)


_RESEND = re.compile(r"\b(cut\s*-?\s*off|got cut|cut short|cut it off|was cut|truncated|unfinished|didn'?t finish|"
                     r"finish (?:it|that|the answer|your answer)|(?:keep going|go on|continue)\b|resend|send (?:it|that) again)",
                     re.I)
RESEND_NOTE = ("[RUNTIME NOTE: The owner says your last answer was cut off. Send that answer again, complete and "
               "whole, with the same figures (they were checked last turn); finish any part that stopped mid-way. "
               "Don't start a new analysis and don't add apologies.]")


_RESEND_FILLER = {"yo", "you", "u", "ya", "got", "get", "it", "the", "a", "answer", "please", "pls", "plz", "again",
                  "was", "were", "your", "ur", "last", "message", "reply", "response", "that", "this", "bro", "hey",
                  "man", "mate", "can", "could", "would", "send", "resend", "finish", "off", "cut", "cutoff", "just",
                  "oops", "hmm", "lol", "it's", "its", "is", "got", "me", "whole", "full", "rest", "of", "re", "up",
                  "keep", "going", "go", "on", "continue", "and", "there", "seems", "looks", "like", "unfinished",
                  "truncated", "short", "didn't", "didnt", "did", "not", "complete", "sorry", "i", "think"}


def wants_verbatim_resend(message: str) -> bool:
    """A resend ask that asks for nothing else ("yo cutoff", "you got cut off, resend"): the last answer goes again
    word for word (QA4 G2). "continue with Aura's ads" asks for more, so it is answered as usual."""
    if not asks_for_resend(message):
        return False
    words = [w for w in re.findall(r"[a-z']+", message.lower()) if w not in _RESEND_FILLER]
    return len(words) <= 1


def asks_for_resend(message: str) -> bool:
    """A short message saying the last answer was cut off ("yo cutoff", "you got cut off", "finish it")."""
    text = (message or "").strip()
    return 0 < len(text) <= 60 and not text.startswith("[") and bool(_RESEND.search(text))


# Words that make a question about the agency, even when it names one client ("how are my clients doing, and
# why did Aura drop?"): such a first question keeps the new chat all-clients (QA3 G6).
_AGENCY_WORDS = re.compile(
    r"\b(clients|accounts|agency|agency's|all|every|everyone|each|across|overall|portfolio|others|other clients|"
    r"the rest|rank|ranking|ranked|compared? (?:to|with) (?:the )?others|vs\.?|versus|which client|which clients|"
    r"who(?:'s| is| are)?|biggest mover|movers|leaderboard|top \d+|bottom \d+)\b", re.I)


def one_client_question(message: str) -> bool:
    """Whether a question is clearly about one client only (no agency words): only such a first question
    scopes a new chat to the client it names."""
    # "Aura's clients" / "their customers" are that client's own customers, not the agency's clients.
    text = re.sub(r"(?:'s|s'|\b(?:their|its|her|his))\s+(?:own\s+)?(?:clients|customers|patients)\b", " ",
                  message or "", flags=re.I)
    return not _AGENCY_WORDS.search(text)


async def _first_question(db, user_id: str, session_id: str) -> bool:
    """Whether the thread's only archived question so far is this turn's (form answers are never archived)."""
    try:
        n = await db["ai_conversation_log"].count_documents(
            {"session_id": session_id, "user_id": user_id, "role": "user"})
    except Exception:
        return False
    return n <= 1


async def _conversation_scope(db, user_id: str, session_id: str) -> dict:
    """
    Derive a conversation's scope from its archived turns.

    A thread is a CLIENT conversation while every tagged turn in it points at
    exactly one client; it is GLOBAL otherwise — before anything is tagged,
    when a question spans several clients, and from the moment a second client
    enters a thread that started about one. Derived, never stored, so the flip
    to global happens automatically the turn the second client appears.
    """
    try:
        ids = await db["ai_conversation_log"].distinct(
            "client_group_id", {"session_id": session_id, "user_id": user_id}
        )
        non_null = [i for i in ids if i]
        if len(non_null) == 1:
            group = await db["client_groups"].find_one(
                {"user_id": user_id, "id": non_null[0]}, {"name": 1}
            )
            return {
                "scope": "client",
                "client_group_id": non_null[0],
                "client_name": (group or {}).get("name"),
            }
        return {"scope": "global", "client_group_id": None, "client_name": None}
    except Exception:
        logger.warning("Conversation scope derivation failed", exc_info=True)
        return {"scope": "global", "client_group_id": None, "client_name": None}


def _attachment_summary(attachments: list[dict], first_index: int = 0) -> str:
    """`[Attached: 1 image (1080×1350), 1 video (0:27)]` — what history keeps instead of the image parts."""
    parts = []
    for kind, prefix in (("image", "image/"), ("video", "video/")):
        group = [a for a in attachments if str(a.get("mime", "")).startswith(prefix)]
        if not group:
            continue
        details = []
        for a in group:
            if kind == "image" and a.get("width") and a.get("height"):
                details.append(f"{a['width']}\u00d7{a['height']}")
            elif kind == "video" and a.get("duration_s") is not None:
                secs = int(round(a["duration_s"]))
                details.append(f"{secs // 60}:{secs % 60:02d}")
        detail = f" ({', '.join(details)})" if details else ""
        parts.append(f"{len(group)} {kind}{'s' if len(group) != 1 else ''}{detail}")
    indexes = ", ".join(str(first_index + i) for i in range(len(attachments)))
    return f"[Attached: {', '.join(parts)} \u2014 attachment_index {indexes}]"


def _vision_parts(message: str, attachments: list[dict]) -> list[dict]:
    """OpenAI-style content parts for this turn: the text, then each image (a video's thumbnail)."""
    parts = [{"type": "text", "text": message}]
    for a in attachments:
        url = a.get("blob_url") if str(a.get("mime", "")).startswith("image/") else a.get("thumbnail_url")
        if url:
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


def _pin_agent_args(name: str, args: dict, client_group_id: str) -> None:
    """An agent run's server-side client pin (see _AGENT_PINNED_GROUP_TOOLS; tools with no group
    argument are run client-scoped by ai/team/pinning.py instead)."""
    team_pinning.pin_client_arg(name, args, client_group_id)
    if name in _AGENT_PINNED_GROUP_TOOLS:
        args["group_id"] = client_group_id
    if name in _AGENT_PINNED_GROUP_IDS_TOOLS:
        args["group_ids"] = [client_group_id]


def _only_client(result: str, client_group_id: str) -> str:
    """get_client_groups' result with every other client removed."""
    try:
        parsed = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return result
    if isinstance(parsed, dict) and isinstance(parsed.get("client_groups"), list):
        groups = [g for g in parsed["client_groups"] if isinstance(g, dict) and g.get("id") == client_group_id]
        return json.dumps({**parsed, "client_groups": groups, "total": len(groups)}, default=str)
    return result


def _is_setup_chat(frame, page) -> bool:
    """A main agent's own setup interview (page "team_setup"), never a delegated run."""
    return page == TEAM_SETUP_PAGE and frame is not None and not frame.nested and frame.agent in team_defs.MAIN_AGENTS


async def _agent_system_prompt(frame, db, user_id: str, client_group_id, client_name, source, page=None) -> str:
    if _is_setup_chat(frame, page):
        return await team_setup_chat.system_prompt(db, user_id, frame.agent)
    if frame.helper:
        return delegation.helper_instructions(frame, client_group_id=client_group_id, client_name=client_name)
    if frame.sub is not None:
        try:
            from ai.agents.stock.lessons import lessons_for_prompt
            lessons = await lessons_for_prompt(db, frame.sub.id, client_group_id)
        except Exception:
            lessons = []
        return team_defs.sub_agent_instructions(
            frame.sub, team_defs.NAMES.get(frame.parent_main, "your main agent"),
            client_group_id=client_group_id, client_name=client_name,
            context=await team_defs.context_block(db, user_id, client_group_id), lessons=lessons)
    asked_by = None
    if frame.nested:
        asked_by = team_defs.NAMES.get(frame.chain[-2], frame.chain[-2])
    prompt = await team_defs.build_instructions(
        frame.agent, db, user_id, client_group_id=client_group_id, client_name=client_name,
        asked_by=asked_by, source=source)
    if not frame.nested and team_propose_only.active():
        prompt += "\n" + team_propose_only.PROMPT_NOTE
    locked = [k for k in team_defs.MAIN_AGENTS if k in (frame.turn.locked or ())]
    if frame.agent == team_defs.BIRDY and locked:
        names = " and ".join(team_defs.NAMES[k] for k in locked)
        prompt += (f"\n## Not set up yet\n{names} {'is' if len(locked) == 1 else 'are'} not set up yet, so you "
                   "cannot ask them. When a question needs them, say so in one line and tell the owner to finish "
                   "their setup chat in Birdy; answer what you can from your own reads.\n")
    return prompt


SLACK_REPORT_CREATE = "create_slack_report"
# Proposed in an agent chat instead of saved (O5; a saved view too, QA2 A3).
SETTINGS_CREATE_TOOLS = frozenset({"create_alert", "create_custom_metric", "create_saved_view"})


def _mcp_caller(frame) -> dict:
    """Who an agent run's MCP calls come from (mcp_client_for's `agent`): the agent, or a sub-agent's
    main agent. Tools scoped per agent (the Slack reports) enforce it from the token. The general chat
    passes nothing and is unscoped, as before."""
    if frame is None:
        return {}
    agent = frame.agent if frame.agent in team_defs.AGENT_KEYS else frame.parent_main
    return {"agent": agent} if agent else {}


def _budgeted_in_sub(frame, name: str) -> bool:
    """A paid tool a sub-agent holds with an approved credit budget: allowed in its (nested) run."""
    if frame.sub is None or frame.sub.credit_budget <= 0:
        return False
    from ai.agents.sub_agents.tools import budgeted_tools
    return name in budgeted_tools(frame.parent_main)


def _agent_tool_names(frame, page=None) -> list:
    """The registry/MCP tools one agent run may use. A sub-agent's list is cut to its main
    agent's read tools: never more than the main agent has, never a write. The setup chat gets
    only its setup tools and the client list."""
    if _is_setup_chat(frame, page):
        return ["get_client_groups", *team_setup_chat.TOOL_NAMES]
    if frame.sub is not None:
        parent = set(team_defs.tool_names(frame.parent_main, nested=True, one_client=bool(frame.client_group_id)))
        from ai.agents.sub_agents.tools import NOT_FOR_SUB_AGENTS, budgeted_tools
        if frame.sub.credit_budget > 0:
            # Paid tools the owner gave it a per-run credit budget for (they spend from it, ai/team/user_turn.py).
            parent |= budgeted_tools(frame.parent_main)
        return [n for n in frame.sub.tools
                if n in parent and n not in NOT_FOR_SUB_AGENTS and n not in team_defs.CARD_TOOL_NAMES]
    names = team_defs.tool_names(frame.agent, nested=team_propose_only.restricted(frame),
                                 one_client=bool(frame.client_group_id))
    if frame.agent == team_defs.MEDIA_BUYER and not frame.nested and stock_card_tools.current_stock_card.get():
        # Applying an approved proposal that names one card (routers/chat.apply_proposal).
        names = names + list(team_defs.MEDIA_BUYER_CARD_TOOLS)
    return names


# An Act · n / Watch · n / Fine · n line (the answer format's buckets), bulleted or bold or not.
_BUCKET_LINE = re.compile(r"(?im)^[\s>*\-•#]*\**\s*(act|watch|fine)\s*\**\s*·\s*\**\s*\d+")


# A tool result that carries real counts: a non-empty "bucket_line" value (not a note that merely names it).
_REAL_BUCKET_LINE = re.compile(r'"bucket_line"\s*:\s*"[^"]')


def strip_ungrounded_buckets(reply: str) -> str:
    """Drop the format's Act/Watch/Fine count lines when no tool this turn returned real counts (QA O3/O8):
    gpt-4o copies the format's example counts. A heading left with nothing under it goes too."""
    if not _BUCKET_LINE.search(reply or ""):
        return reply
    lines = [ln for ln in reply.split("\n") if not _BUCKET_LINE.match(ln)]
    out = []
    for i, ln in enumerate(lines):
        nxt = next((x for x in lines[i + 1:] if x.strip()), "")
        if re.match(r"^\s*#{1,6}\s*summary\s*$", ln, re.I) and (not nxt or nxt.lstrip().startswith("#")):
            continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


async def run_chat(
    provider: BaseLLMProvider,
    tool_registry: ToolRegistry,
    db,
    user_id: str,
    message: str,
    session_id: Optional[str] = None,
    page: Optional[str] = None,
    mongo_client=None,
    client_group_id: Optional[str] = None,
    client_name: Optional[str] = None,
    source: str = conversation_log.SOURCE_BIRDY,
    dashboard_id: Optional[str] = None,
    dashboard_summary: Optional[str] = None,
    view_catalogues: Optional[dict] = None,
    attachments: Optional[list[dict]] = None,
    agent_id: Optional[str] = None,
    card_id: Optional[str] = None,
    agent: Optional[str] = None,
    on_route=None,
    _frame=None,
) -> dict:
    """One chat turn.

    `agent` ("birdy" | "media_buyer" | "sales_coach") addresses a team agent
    (ai/team): its instructions and tools replace the page's, it gets the ask
    tools, and the result carries `route` and `proposals`. Without it the turn
    runs exactly as before. `on_route(route_dict)` is called whenever the route
    changes (the stream endpoint). `_frame` is internal: a delegated run passes
    its frame, and then no session is saved, nothing is archived and nothing is
    debited (the top-level run debits the whole reply once).
    """
    frame = _frame
    if frame is None and agent is not None:
        if not team_defs.is_agent(agent):
            raise ValueError(f"Unknown agent: {agent}")
        frame = team_route.new_turn(agent, client_group_id=client_group_id, client_name=client_name,
                                    on_change=on_route, model=getattr(provider, "model", None))
        await frame.turn.load_rates(db)
        frame.turn.changed()   # the stream's first route event: the agent has started
    if frame is not None and frame.turn.locked is None:
        # Agents not set up yet (ai/team/setup.py): hidden from asks and refused, once per reply.
        frame.turn.locked = await team_setup.locked_agents(db, user_id)
    nested = frame is not None and frame.nested
    # Agent chats are archived with their agent/card (see conversation_log).
    archive_ids = {"agent_id": agent_id, "card_id": card_id}
    if frame is not None and not nested:
        archive_ids["agent"] = frame.agent
    if nested:
        # A delegated run has no session of its own: fresh working memory, never saved.
        history = []
        attachments = None
    else:
        # Restore or create session (get_or_create only resumes sessions this user owns)
        session_id, history = await session_store.get_or_create(db, session_id, user_id)

    # Persist attachments only after validation, and only on this owner's session.
    attachments = [dict(a) for a in (attachments or [])]
    if attachments:
        from core.models import ChatAttachment, MAX_CHAT_ATTACHMENTS
        if len(attachments) > MAX_CHAT_ATTACHMENTS:
            raise ValueError(f"At most {MAX_CHAT_ATTACHMENTS} attachments per message")
        attachments = [ChatAttachment(**a).model_dump(exclude_none=True) for a in attachments]
        from pymongo import ReturnDocument
        updated = await db[session_store._COLLECTION].find_one_and_update(
            {"_id": session_id, "user_id": user_id},
            {"$push": {"session_attachments": {"$each": attachments}}},
            projection={"session_attachments": 1}, return_document=ReturnDocument.AFTER,
        )
        # Index of each item = its position in session_attachments after the push (never capped).
        first_attachment_index = len((updated or {}).get("session_attachments") or []) - len(attachments)

    # Defensive clean-up: remove malformed history that causes Mistral 400s
    history[:] = session_store.sanitize_history(history)

    # Inject system prompt once per session. An agent's is rebuilt every turn instead: its
    # instructions, the agency Context and its lessons change between turns, and a conversation
    # that began under older instructions must not keep them.
    if frame is not None:
        fresh = {"role": "system", "content": await _agent_system_prompt(
            frame, db, user_id, client_group_id, client_name, source, page)
            + await team_proposals.chat_cards_block(db, user_id, session_id)}
        if history and history[0].get("role") == "system":
            history[0] = fresh
        else:
            history.insert(0, fresh)
    elif not history:
        if page == "client_detail" and client_group_id and client_name:
            system_content = _build_client_detail_prompt(client_name, client_group_id)
        elif page in _ASYNC_PAGE_PROMPTS:
            system_content = await _ASYNC_PAGE_PROMPTS[page](db, user_id)
        elif page:
            system_content = _PAGE_SYSTEM_PROMPTS.get(page, get_system_prompt())
            if callable(system_content):
                system_content = system_content()
        else:
            system_content = get_system_prompt()
        # Optionally layer the media-buying analyst module on the analysis
        # surfaces, gated by the per-user `media_buying` capability. Read once
        # per session (prompt is built once), so cost is one extra Mongo lookup.
        if page in _MEDIA_BUYING_PAGES:
            capabilities = await capabilities_service.get_capabilities(db, user_id)
            if capabilities.get("media_buying"):
                system_content = system_content + "\n\n" + get_media_buying_module()
        if page in _CREATIVE_GUIDE_PAGES and source != conversation_log.SOURCE_SLACK:
            system_content = system_content + CREATIVE_TESTS_GUIDE
        history.append({"role": "system", "content": system_content})

    # History keeps text plus a one-line summary; the image parts exist for this turn only.
    history_message = f"{message}\n{_attachment_summary(attachments, first_attachment_index)}" if attachments else message
    history.append({"role": "user", "content": history_message})
    turn_index = len(history) - 1
    # What the owner sent this turn, for the paid call tools' own check (ai/team/user_turn.py). A delegated
    # run's message is another agent's question, never the owner's yes.
    # The agent's previous message, for "did it really put the confirm form up" (QA2 A4).
    previous_reply = next((m.get("content") for m in reversed(history[:-1]) if m.get("role") == "assistant"
                           and isinstance(m.get("content"), str)), None)
    fwd_in = frame.turn.forwarded if (nested and frame is not None) else None
    if fwd_in and fwd_in.get("agent") == frame.agent and frame.depth == 1:
        # The owner's press on this agent's own form, lifted into the asker's chat (QA3 G11): its paid tool may
        # read it, with the form it answers as the previous message.
        team_user_turn.set_message(fwd_in["message"], fwd_in["form"])
    else:
        team_user_turn.set_message(None if nested else message, previous_reply)
    # A sub-agent's per-run credit budget for paid tools, as the owner approved it on its card; none otherwise.
    team_user_turn.set_budget(frame.sub.credit_budget if frame is not None and frame.sub is not None else None)
    turn_parts = (_vision_parts(history_message, attachments)
                  if attachments and getattr(provider, "supports_vision", False) else None)
    # "yo cutoff" / "you got cut off": the owner wants the last answer finished and sent whole (QA3 G10).
    resend_note = RESEND_NOTE if (not nested and previous_reply and asks_for_resend(message)) else None

    # Durable archive (Admin console + analytics). Skip internal [UI_RESPONSE]
    # submissions — those are form answers, not real user questions, and the
    # frontend already filters them out of the visible transcript. Best-effort:
    # conversation_log never raises. A delegated run is never archived.
    if not nested and not message.lstrip().startswith("[UI_RESPONSE]"):
        await conversation_log.log_message(
            db,
            user_id=user_id,
            session_id=session_id,
            source=source,
            role="user",
            content=message,
            page=page,
            client_group_id=client_group_id,
            category=classify_query(message),
            **archive_ids,
        )

    tools_used = []
    tool_results: list = []      # every tool result this run, as text: what the grounding checks read
    redo_at = None               # where the one grounding redo's draft sits in history (ai/team/grounding.py)
    ask_refused = [False]        # an ask hit a limit this run: the next model call answers, with no tools
    grounded_buckets = [False]   # a tool result this turn carried real Act/Watch/Fine counts (bucket_line)
    # (tool name + arguments) -> calls this reply; the third identical call is refused (O3)
    call_counts: dict = {}
    # Every distinct group id the model passes to a tool this turn. This is
    # what scope auto-detection reads: the model already resolves "Aura" to a
    # group id via get_client_groups before querying, so the ids it filters by
    # ARE the answer to "which client is this turn about" — no extra AI call.
    groups_touched: set = set()
    # Edit ops for the dashboards editor, in order, from every successful
    # dashboard_apply / dashboard_propose_widget call this turn. The executors
    # append to this list themselves (see ai/tools/dashboard_tools.py), so the
    # ops survive even when the model-facing result is truncated.
    dashboard_ops: list = []
    # {type: "view_created", page, view, ...} for the hub tables to apply.
    page_view_ops: list = []
    # Rendered visuals from render_ui, in order; the final reply's [[viz:N]]
    # placeholders are swapped for these (see ai/tools/render_ui_tools.py).
    ui_blocks: list = []
    # {tool, changed} from every successful agent training tool this turn, so
    # the training UI can show what Birdy changed in the playbook.
    agent_changes: list = []
    # Setup chat: the steps before this turn, so the guard knows if this turn finished setup.
    setup_steps_before = await agent_tools.setup_steps(db, user_id) if page == "agent_setup" else None

    async def _guard_setup() -> None:
        """Add the block the setup step needs if the model only talked about it."""
        if _is_setup_chat(frame, page):
            try:
                await team_setup_chat.ensure_block(db, user_id, frame.agent, agent_changes)
            except Exception:
                logger.exception("team setup guard failed")
            return
        if page != "agent_setup":
            return
        try:
            await agent_tools.ensure_setup_blocks(
                db, user_id, agent_changes, message=message,
                steps_before=setup_steps_before, mongo_client=mongo_client)
        except Exception:
            logger.exception("setup guard failed")

    # ── Birdy Credits metering ──────────────────────────────────────────────
    # A single question can make up to MAX_TOOL_ITERATIONS+1 model calls; sum the
    # token usage across all of them and debit the user's credit balance once at
    # the end. Best-effort — record_usage never raises into the chat path.
    usage_in = 0
    usage_out = 0
    model_calls = 0
    _model = getattr(provider, "model", None)

    async def _resolve_turn_scope() -> dict:
        # Tag the archived question with the one client this turn actually
        # queried, then derive the whole thread's scope. On a client-pinned
        # page the user turn was already tagged at log time; elsewhere the
        # single touched id is verified as one of the user's own groups first,
        # so a junk value the model passed (e.g. "all") never becomes a tag.
        try:
            if len(groups_touched) == 1 and not client_group_id:
                gid = next(iter(groups_touched))
                group = await db["client_groups"].find_one(
                    {"user_id": user_id, "id": gid}, {"_id": 1, "name": 1}
                )
                # Only when the owner named that client: a turn where the agent looked at one client on
                # its own ("the biggest mover is Aura") keeps an all-clients thread all-clients (QA S15).
                # And only on the thread's first question: a follow-up naming a client in an all-clients thread
                # ("and Casey?") is a question about that client, not a move of the whole chat to it (QA A6).
                # And only when that question is clearly about the one client: an agency question that names a
                # client on the way stays all-clients (QA3 G6). The client picker (client_group_id) scopes always.
                if group and names_client(message, group.get("name"), gid) and one_client_question(message) \
                        and await _first_question(db, user_id, session_id):
                    await conversation_log.tag_latest_user_turn(
                        db, session_id=session_id, user_id=user_id,
                        client_group_id=gid,
                    )
        except Exception:
            logger.warning("Turn scope tagging failed", exc_info=True)
        return await _conversation_scope(db, user_id, session_id)

    async def _debit_credits():
        try:
            from credits import record_usage
            if frame is not None:
                # The whole reply, every agent it involved, debited once; the
                # ledger row says which agent spent what (design section 8).
                totals = frame.turn.totals()
                return await record_usage(
                    db, user_id, model=_model, source=source, feature="ask_birdy", session_id=session_id,
                    prompt_tokens=totals["prompt_tokens"], completion_tokens=totals["completion_tokens"],
                    model_calls=totals["model_calls"],
                    agent=frame.agent, depth=0, agents=frame.turn.breakdown(),
                )
            await record_usage(
                db,
                user_id,
                model=_model,
                prompt_tokens=usage_in,
                completion_tokens=usage_out,
                model_calls=model_calls,
                source=source,
                feature="ask_birdy",
                session_id=session_id,
            )
        except Exception:
            logger.debug("Credit metering skipped", exc_info=True)
        return None

    def _close_route(reply: str, charge) -> tuple:
        """The finished route and proposals for a top-level agent turn."""
        turn = frame.turn
        step = frame.step
        # The first agent's answer is the reply itself, shown right below the map, so its box says
        # what it looked at instead of repeating the reply's opening words.
        labels = list(dict.fromkeys(t["label"] for t in step.get("tools") or []
                                    if t.get("name") not in delegation.TOOL_NAMES
                                    or t["label"].startswith(team_route.OUTCOME_PREFIXES)))
        # A proposal tool only put a card up: "proposed an alert", never "looked at proposed an alert" (QA2 A12),
        # and one that was refused says so ("checked a custom metric: already exists as CPA", QA3 G7).
        looked = [lbl for lbl in labels if not lbl.startswith(team_route.OUTCOME_PREFIXES)]
        proposed = [lbl for lbl in labels if lbl.startswith(team_route.OUTCOME_PREFIXES)]
        parts = (["Looked at " + ", ".join(lbl[0].lower() + lbl[1:] for lbl in looked)] if looked else []) + \
            ([", ".join(p[0].lower() + p[1:] for p in proposed)] if proposed else [])
        own = "; ".join(parts)
        own = team_route.clip(own[0].upper() + own[1:], team_route.SUMMARY_MAX) if own else ""
        # The route panel never shows a form as raw :::ui text (QA3 G11); the reply below it renders it.
        step.update(status="done", answer=team_forms.without_forms(reply).strip(),
                    summary=own or team_route.summarize(reply) or "Answered",
                    seconds=round(turn.elapsed(), 1), credits=turn.credits_for(frame.usage))
        turn.status = "done"
        if charge is not None:
            turn.credits_total = round(float(charge), 4)
        return turn.to_route(), list(turn.proposals)

    async def _finish(reply: str) -> dict:
        """Save, archive, debit and answer — or, for a delegated run, only answer."""
        if frame is not None and not grounded_buckets[0]:
            reply = strip_ungrounded_buckets(reply)
        if redo_at is not None:
            # The rejected draft and the runtime check note never stay in the conversation.
            del history[redo_at:redo_at + 2]
        if nested:
            return {"reply": reply, "tools_used": tools_used}
        history.append({"role": "assistant", "content": reply})
        await session_store.save_messages(db, session_id, history)
        await _guard_setup()
        route = proposals = None
        if frame is not None:
            charge = await _debit_credits()
            route, proposals = _close_route(reply, charge)
            frame.turn.changed()
        await conversation_log.log_message(
            db,
            user_id=user_id,
            session_id=session_id,
            source=source,
            role="assistant",
            content=reply,
            page=page,
            client_group_id=client_group_id,
            tools_used=tools_used,
            agent_changes=agent_changes,
            **({"route": route, "proposals": proposals} if frame is not None else {}),
            **archive_ids,
        )
        if frame is None:
            await _debit_credits()
        result = {
            "reply": reply,
            "tools_used": tools_used,
            "session_id": session_id,
            "dashboard_ops": dashboard_ops,
            "page_view_ops": page_view_ops,
            "agent_changes": agent_changes,
            **(await _resolve_turn_scope()),
        }
        if frame is not None:
            result["route"] = route
            result["proposals"] = proposals
        return result

    if frame is not None:
        allowed = _agent_tool_names(frame, page)
    else:
        allowed = _PAGE_TOOLS.get(page) if page else None
    max_iterations = team_route.NESTED_MAX_TOOL_ITERATIONS if nested else MAX_TOOL_ITERATIONS

    async with contextlib.AsyncExitStack() as stack:
        mcp = None
        if mcp_client.needs_mcp(allowed):
            try:
                mcp = await stack.enter_async_context(mcp_client.mcp_client_for(user_id, **_mcp_caller(frame)))
            except Exception as e:
                # MCP mount/connection broken — degrade to the registry fallback
                # below instead of failing the whole chat request.
                logger.warning(f"MCP client connection failed, falling back to registry: {e}")

        registry_schemas = [
            s for s in tool_registry.get_schemas(allowed=allowed)
            if s["function"]["name"] not in mcp_client.MCP_TOOL_NAMES
            and (allowed is not None or s["function"]["name"] not in _PAGE_ONLY_TOOLS)
            and not (frame is not None and s["function"]["name"] in team_defs.MCP_HOSTED)
        ]
        mcp_schemas = await mcp_client.get_mcp_schemas(mcp, allowed) if mcp else None
        if mcp_schemas is None:
            # MCP unreachable (or not needed) — fall back to the registry's own
            # copies of the same tools so a live MCP outage degrades instead of
            # losing the tools entirely.
            mcp_schemas = [
                s for s in tool_registry.get_schemas(allowed=allowed)
                if s["function"]["name"] in mcp_client.MCP_TOOL_NAMES
            ]
        registry_names = {s["function"]["name"] for s in registry_schemas}
        # A tool on both the registry and the MCP server (find_ads, get_daily_metrics, the creative and
        # call tools, ...) runs from the registry (below), so only the registry's schema is sent. Sending
        # both put every such tool in the request twice.
        mcp_schemas = [s for s in mcp_schemas if s["function"]["name"] not in registry_names]
        tool_schemas = registry_schemas + mcp_schemas
        # An agent run may be offered MCP-hosted tools the orchestrator has no copy of (Birdy's client
        # note, target and Slack report tools); those are called through MCP. The general chat is unchanged.
        mcp_only = ({s["function"]["name"] for s in mcp_schemas} - registry_names - mcp_client.MCP_TOOL_NAMES
                    if frame is not None and mcp is not None else set())
        delegation_ctx = None
        if frame is not None:
            # The ask / propose tools, and every tool name this run may call:
            # an agent run never executes a tool it was not offered.
            locked = frame.turn.locked or frozenset()
            subs = await delegation.subs_for(db, frame, user_id, locked=locked)
            if _is_setup_chat(frame, page):
                # The interview asks no one; in the sub-agents step it proposes them (once that step is open).
                extra = [s for s in delegation.tool_schemas(frame, [], locked=locked)
                         if s["function"]["name"] == delegation.PROPOSE_SUB_AGENT and team_setup.SUB_AGENTS not in locked]
            else:
                extra = delegation.tool_schemas(frame, subs, locked=locked) + team_lesson_tools.tool_schemas(frame)
            tool_schemas = tool_schemas + extra
            delegation_ctx = {"provider": provider, "tool_registry": tool_registry, "db": db,
                              "user_id": user_id, "mongo_client": mongo_client, "source": source,
                              "session_id": session_id, "subs": subs, "locked": locked,
                              # this run's own tool results so far (the same list, filled as tools run): an ask's
                              # premise is checked against them (ai/team/premise.py, QA3 G5)
                              "tool_results": tool_results,
                              # what this run was asked: an ask may quote a figure from it (QA4 G5)
                              "message": message}
        offered = {s["function"]["name"] for s in tool_schemas}
        # Each offered tool's parameters, for server-side argument fixes (QA5 A2: "this week" runs on this_week).
        tool_props = {s["function"]["name"]: (s["function"].get("parameters") or {}).get("properties") or {}
                      for s in tool_schemas}
        excluded = _SLACK_EXCLUDED_TOOLS if source == conversation_log.SOURCE_SLACK else frozenset()
        if excluded:
            tool_schemas = [s for s in tool_schemas if s["function"]["name"] not in excluded]
        logger.info(f"Page: {page} | tools: {[s['function']['name'] for s in tool_schemas]}")

        fwd = (team_forms.forwarded(message, previous_reply, frame.agent)
               if frame is not None and not nested else None)
        if fwd is not None:
            # The owner pressed a form another agent put up here (QA3 G11): that agent runs it now.
            res = await delegation.forward_confirm(frame, delegation_ctx, fwd)
            tool_results.append(res)
            frame.step["tools"].append(team_route.tool_entry(f"ask_{fwd['agent']}", "Confirmed on the form"))
            try:
                parsed = json.loads(res)
            except (TypeError, ValueError):
                parsed = {}
            name = team_defs.NAMES.get(fwd["agent"], "The agent")
            reply = (f"**{name} ran it:** " + (parsed.get("answer") or "").strip()) if parsed.get("answer") else (
                f"{name} could not run it this time: {parsed.get('note') or parsed.get('error') or 'try again'}.")
            reply = team_grounding.polish(reply, results=tool_results, agency_chat=not client_group_id)
            reply = team_forms.attach(reply, frame.turn.lifted_forms)
            return await _finish(materialize_ui(reply, ui_blocks))

        if resend_note and frame is not None and previous_reply and wants_verbatim_resend(message):
            # "yo cutoff": the last answer again, word for word, from the saved conversation, never a new draft
            # (QA4 G2: a regenerated resend dropped the Act/Watch/Fine groups). Its buckets were checked then.
            grounded_buckets[0] = True
            frame.step["summary"] = "Sent the last answer again"
            return await _finish(previous_reply)

        # Notes the server adds to this turn's question for the model, from what the question is (QA4 G10, G11):
        # gpt-4o skips such rules when they live in the prompt only; the checks after the reply enforce them.
        turn_note = resend_note or ""
        if frame is not None and not frame.helper:
            if frame.agent == team_defs.SALES_COACH and not nested and delegation.is_complaint_question(message):
                turn_note += delegation.COMPLAINT_TEXT
            if team_grounding.TOP_ADS_TOOL in offered and team_grounding.asks_ranked_ads(message):
                turn_note += team_grounding.RANKED_ADS_TEXT
            if team_grounding.FUNNEL_TOOL in offered and team_grounding.asks_funnel(message):
                turn_note += team_grounding.FUNNEL_TEXT      # QA5 A7
            if team_grounding.asks_this_week(message):
                turn_note += team_grounding.THIS_WEEK_TEXT   # QA5 A2
        turn_note = turn_note.strip()

        for iteration in range(max_iterations + 1):
            # An agent run also stops on time: with too little of the reply's budget
            # left for another tool round, it answers now with what it has.
            out_of_time = frame is not None and frame.turn.must_answer()
            is_final_iteration = iteration == max_iterations or out_of_time or ask_refused[0]
            call_messages = history
            if is_final_iteration:
                # Forced final turn — no more tool calls allowed (tools=None below).
                # Without an explicit signal, the model silently treats this like
                # any other turn and produces a "complete-looking" answer even if
                # it never finished gathering data — the exact fabrication pattern
                # already documented as "Incident 2" in ai/prompts/birdy.py, and
                # what actually happened in production: a "last 30/60/90 days"
                # question needs 6+ tool calls (no cached 60d/90d preset exists,
                # so both windows require slower live calls), blew through the
                # iteration budget, and the model invented plausible-looking
                # numbers plus a fabricated explanation rather than admitting it
                # ran out of time. Make the constraint explicit so the model
                # discloses the gap instead of filling it.
                final_turn_notice = (
                    "\n\n---\n[RUNTIME NOTICE: You have used your tool-call budget "
                    "for this turn and cannot call any more tools now. If you do "
                    "not yet have tool-verified data for every part of the user's "
                    "question, you MUST say so explicitly — state plainly which "
                    "parts you verified with a tool call and which parts you could "
                    "not fetch in time, and offer to fetch the rest in a follow-up. "
                    "Do NOT guess, extrapolate, or fill any gap with a "
                    "plausible-looking number. An honest partial answer is always "
                    "correct; a complete-looking fabricated one is never "
                    "acceptable, even under repeated pushback.]"
                )
                if ask_refused[0] and not out_of_time and iteration < max_iterations:
                    # An ask was refused (already asked, too many asks, chain too long): more tool rounds only
                    # spent credits on the same refusal (QA2 A9). Answer now.
                    final_turn_notice = (
                        "\n\n---\n[RUNTIME NOTICE: An ask in this reply was refused (that agent was already asked, "
                        "or the reply's asks are used up), so you cannot call more tools now. Answer with what you "
                        "have, including any earlier answer the refusal gave you; say plainly what you could not "
                        "check. Do NOT guess any number.]"
                    )
                if out_of_time and iteration < max_iterations:
                    final_turn_notice = (
                        "\n\n---\n[RUNTIME NOTICE: This reply is out of time and you cannot call any "
                        "more tools. Answer now with what you have: say plainly which parts you verified "
                        "with a tool call and which you could not check in time. Do NOT guess or fill any "
                        "gap with a plausible-looking number.]"
                    )
                if history and history[0].get("role") == "system":
                    call_messages = [
                        {**history[0], "content": history[0]["content"] + final_turn_notice},
                        *history[1:],
                    ]
                else:
                    call_messages = history + [{"role": "user", "content": final_turn_notice.strip()}]

            if turn_parts:
                call_messages = list(call_messages)
                call_messages[turn_index] = {"role": "user", "content": turn_parts}
            elif turn_note:
                call_messages = list(call_messages)
                call_messages[turn_index] = {"role": "user", "content": f"{message}\n\n{turn_note}"}

            response = await provider.chat_completion(
                messages=call_messages,
                tools=tool_schemas if not is_final_iteration else None,
                temperature=DEFAULT_TEMPERATURE,
                max_tokens=_PAGE_MAX_TOKENS.get(page, DEFAULT_MAX_TOKENS),
            )
            model_calls += 1
            usage_in += getattr(response.usage, "input_tokens", 0) or 0
            usage_out += getattr(response.usage, "output_tokens", 0) or 0
            if frame is not None:
                frame.usage.add(response)

            if not response.tool_calls:
                reply = response.content or "I wasn't able to generate a response."
                reply = reply.strip() or "I wasn't able to generate a response."
                if frame is not None and not frame.helper and not _is_setup_chat(frame, page):
                    # What the owner wrote this turn grounds a figure too ("analyse 10 calls").
                    # So do this session's earlier turns (QA3 G10: a resent answer's counts came from the turn
                    # before, and the guard cut them): earlier replies and tool results, never this draft.
                    earlier = [str(m.get("content") or "") for m in history[:turn_index]
                               if m.get("role") in ("assistant", "tool") and isinstance(m.get("content"), str)]
                    grounds = [*tool_results, *earlier, "" if nested else message]
                    problems = team_grounding.check(
                        reply, results=grounds, tools_used=tools_used, steps=frame.turn.steps,
                        agent=frame.agent, has_targets_tool=team_grounding.TARGETS_TOOL in offered,
                        question=message, offered=offered)
                    if problems and redo_at is None and not is_final_iteration and not frame.turn.must_answer():
                        # One more pass with the problems named (QA A2 A14). The draft and the notice are taken
                        # out of the saved history again in _finish: the owner never sees them.
                        logger.info(f"Grounding redo for {frame.agent}: {problems}")
                        redo_at = len(history)
                        history.append({"role": "assistant", "content": reply})
                        history.append({"role": "user", "content": team_grounding.REDO_NOTICE + "\n- ".join(problems)})
                        continue
                    reply = team_grounding.fallback(reply, results=grounds, steps=frame.turn.steps,
                                                    agent=frame.agent)
                    reply = team_grounding.polish(reply, results=tool_results,
                                                  agency_chat=not nested and not client_group_id,
                                                  question=None if nested else message,
                                                  # "it's the card above" only with a card in this reply (QA5 A1)
                                                  card_shown=bool(frame.turn.proposals))
                    reply = team_forms.ensure_confirm_form(reply, frame.agent, frame.client_group_id,
                                                         frame.turn.lifted_forms)
                    if not nested:
                        reply = team_forms.attach(reply, frame.turn.lifted_forms)
                reply = materialize_ui(reply, ui_blocks)
                logger.info(f"Final reply length: {len(reply)} | preview: {reply[:120]!r}")
                return await _finish(reply)

            if out_of_time:
                # Tools were not offered; a model that calls one anyway is not run.
                break

            # Mistral rejects null content — use empty string when model omits it
            assistant_msg = {"role": "assistant", "content": response.content or ""}
            assistant_msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments},
                }
                for tc in response.tool_calls
            ]
            history.append(assistant_msg)

            # Execute each tool call
            for tc in response.tool_calls:
                tools_used.append(tc.name)
                bad_args = False
                if frame is not None and tc.name not in delegation.TOOL_NAMES:
                    frame.step["doing"] = team_route.tool_label(tc.name)
                    frame.step["doing_kind"] = team_route.tool_kind(tc.name)
                    frame.turn.changed()
                try:
                    args = json.loads(tc.arguments) if tc.arguments else {}
                    if not isinstance(args, dict):
                        args = {}
                except (json.JSONDecodeError, TypeError):
                    # Usually output cut off at the token limit. Running the
                    # tool with no arguments hid that; say so, so the model
                    # can resend something it can finish.
                    args = {}
                    bad_args = True

                # Server-side client pinning: on a client-scoped page the
                # analysis tools always operate on THAT client, whatever the
                # model passed. See _CLIENT_PINNED_GROUP_TOOLS.
                if client_group_id and tc.name in _CLIENT_PINNED_GROUP_TOOLS:
                    if args.get("group_id") != client_group_id:
                        logger.info(
                            f"Pinning {tc.name} group_id to page client {client_group_id} "
                            f"(model passed {args.get('group_id')!r})"
                        )
                    args["group_id"] = client_group_id
                if frame is not None and team_grounding.pin_this_week(
                        message, args, tool_props.get(tc.name)):
                    logger.info(f"Pinning {tc.name} preset to this_week for a 'this week' question")
                if client_group_id and tc.name in _CLIENT_PINNED_GROUP_IDS_TOOLS:
                    if args.get("group_ids") != [client_group_id]:
                        logger.info(
                            f"Pinning {tc.name} group_ids to page client {client_group_id} "
                            f"(model passed {args.get('group_ids')!r})"
                        )
                    args["group_ids"] = [client_group_id]
                if frame is not None and client_group_id:
                    _pin_agent_args(tc.name, args, client_group_id)

                logger.info(f"Tool call: {tc.name} | Args: {args}")
                groups_touched.update(_group_ids_in_args(args))
                call_key = result_shaping.call_key(tc.name, args)
                call_counts[call_key] = call_counts.get(call_key, 0) + 1
                # Reads only: a write or an editor op (dashboard, saved view) may be meant twice.
                repeated = (not bad_args and tc.name not in delegation.TOOL_NAMES
                            and tc.name not in team_defs.WRITE_TOOLS and tc.name not in DASHBOARD_TOOL_NAMES
                            and tc.name not in PAGE_VIEW_TOOL_NAMES
                            and call_counts[call_key] > result_shaping.MAX_IDENTICAL_CALLS)

                if frame is not None and frame.turn.must_answer():
                    result = json.dumps({"error": (
                        "No time is left in this reply to run more tools. Answer with what you have "
                        "and say what you could not check.")})
                elif repeated:
                    logger.info(f"Refusing repeat call {call_counts[call_key]} of {tc.name} with the same arguments")
                    result = result_shaping.repeat_refusal(tc.name, call_counts[call_key] - 1)
                elif frame is not None and (tc.name not in offered
                                            or (team_propose_only.restricted(frame)
                                                and tc.name in team_defs.WRITE_TOOLS
                                                and not _budgeted_in_sub(frame, tc.name)
                                                and tc.name not in team_defs.CARD_TOOL_NAMES)):
                    result = json.dumps({"error": (
                        f"{tc.name} isn't available to {team_defs.NAMES.get(frame.agent, 'this agent')} "
                        "here. Use only the tools you were given.")})
                elif frame is not None and tc.name in delegation.TOOL_NAMES:
                    result = await delegation.handle(tc.name, args, frame, delegation_ctx)
                    if '"limit_hit"' in result:
                        with contextlib.suppress(ValueError, TypeError, AttributeError):
                            # The helpers limit says to carry on with your own tools: not a stop.
                            ask_refused[0] = json.loads(result).get("limit_hit") != delegation.LIMIT_HELPERS
                elif frame is not None and tc.name in team_lesson_tools.TOOL_NAMES:
                    result = await team_lesson_tools.handle(tc.name, args, frame, db=db, user_id=user_id)
                elif tc.name in excluded:
                    result = json.dumps({"error": (
                        f"{tc.name} isn't available in Slack. Creative tests are drafted, "
                        "posted and paused from the Birdy app.")})
                elif bad_args:
                    logger.warning(f"Tool call {tc.name}: arguments were not valid JSON "
                                   f"({len(tc.arguments or '')} chars) — likely cut off")
                    result = json.dumps({"error": (
                        "Your arguments for this tool were not valid JSON — most likely cut off because they "
                        "were too long. Call it again with a shorter payload (fewer or simpler blocks).")})
                elif frame is not None and client_group_id and (
                        refusal := await team_pinning.guard_write(tc.name, args, db=db, user_id=user_id,
                                                                  client_group_id=client_group_id)):
                    result = refusal
                elif frame is not None and client_group_id and tc.name in team_pinning.PINNED_TOOLS:
                    # No client argument to overwrite: run the client-scoped version.
                    result = await team_pinning.run_pinned(tc.name, args, db=db, user_id=user_id,
                                                           client_group_id=client_group_id,
                                                           mongo_client=mongo_client)
                elif frame is not None and tc.name == SLACK_REPORT_CREATE and _mcp_caller(frame):
                    # In the app a new report is proposed, never saved: the owner approves it with its preview
                    # (services/report_proposals.py). Every create check runs now.
                    fields = {k: v for k, v in args.items() if k != "confirm_code"}
                    result = await delegation.propose_slack_report(frame, db, user_id, _mcp_caller(frame)["agent"],
                                                                   fields, session_id=session_id)
                elif (frame is not None and tc.name in team_defs.TEST_CARD_TOOLS and _mcp_caller(frame)
                      and (team_propose_only.restricted(frame) or source != conversation_log.SOURCE_SLACK)):
                    # In the app a test send is a card too: it posts when the owner presses it
                    # (services/report_proposals.py). In a Slack thread it keeps its two steps.
                    result = await delegation.propose_slack_test(frame, db, user_id, _mcp_caller(frame)["agent"],
                                                                 tc.name, args, session_id=session_id)
                elif frame is not None and tc.name in SETTINGS_CREATE_TOOLS:
                    # In an agent chat a new alert, custom metric or saved view is proposed, never saved: the
                    # owner approves it on its card (services/settings_proposals.py). Every create check runs now.
                    fields = {k: v for k, v in args.items() if k != "confirm_code"}
                    result = await delegation.propose_setting(frame, db, user_id, tc.name, fields,
                                                              session_id=session_id, view_catalogues=view_catalogues)
                elif (tc.name in mcp_client.MCP_TOOL_NAMES or tc.name in mcp_only) and mcp is not None:
                    result = await mcp_client.call_mcp_tool(mcp, tc.name, args)
                else:
                    call_args = args
                    if tc.name in DASHBOARD_TOOL_NAMES:
                        # Server-side context for the dashboard tools: the open
                        # dashboard, the editor's live summary and the turn's op
                        # list. Overrides anything the model passed under these names.
                        call_args = {**args, "dashboard_id": dashboard_id,
                                     "summary": dashboard_summary, "dashboard_ops_sink": dashboard_ops}
                    elif tc.name in PAGE_VIEW_TOOL_NAMES:
                        call_args = {**args, "view_catalogues": view_catalogues,
                                     "page_view_ops_sink": page_view_ops}
                    elif tc.name in CREATIVE_SESSION_TOOLS:
                        call_args = {**args, "session_id": session_id}
                    elif tc.name == RENDER_UI_TOOL_NAME:
                        call_args = {**args, "ui_blocks_sink": ui_blocks}
                    elif tc.name in team_setup_chat.TOOL_NAMES:
                        # The setup chat's agent, from the server, whatever the model passed.
                        call_args = {**args, "agent": frame.agent if frame is not None else None}
                    result = await tool_registry.execute(
                        tc.name,
                        db=db,
                        user_id=user_id,
                        mongo_client=mongo_client,
                        **call_args,
                    )

                if frame is not None and client_group_id and tc.name in _AGENT_FILTERED_CLIENT_LISTS:
                    result = _only_client(result, client_group_id)

                logger.info(f"Tool result ({tc.name}): {result[:500]}")

                if frame is not None:
                    detail = (team_route.clip(str(args.get("question") or args.get("name") or ""), team_route.SUMMARY_MAX) or None
                              if tc.name in delegation.TOOL_NAMES else team_route.tool_detail(args))
                    frame.step["tools"].append(team_route.tool_entry(tc.name, detail, result))
                    frame.step["doing"] = None
                    frame.step["doing_kind"] = None
                    frame.turn.changed()

                changes_before = len(agent_changes)
                if tc.name in AGENT_TOOL_NAMES and not bad_args:
                    try:
                        parsed = json.loads(result)
                    except (json.JSONDecodeError, TypeError):
                        parsed = None
                    if isinstance(parsed, dict) and parsed.get("ok") and parsed.get("changed"):
                        agent_changes.append({"tool": tc.name, "changed": parsed["changed"]})
                if tc.name in _STOCK_CHAT_TOOL_NAMES and not bad_args:
                    try:
                        entry = stock_card_tools.change_entry(tc.name, json.loads(result))
                    except (json.JSONDecodeError, TypeError):
                        entry = None
                    if entry:
                        agent_changes.append(entry)

                if not bad_args:
                    _add_ui_block(agent_changes, len(agent_changes) > changes_before, tc.name, result)

                if _REAL_BUCKET_LINE.search(str(result)):
                    grounded_buckets[0] = True
                tool_results.append(str(result))
                history.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result,
                })

        # Max iterations reached AND the model still tried to call more tools on
        # the final (tools=None) turn — it explicitly signaled it wasn't done
        # gathering data, so any accompanying response.content here is likely a
        # mid-stream fragment, not a complete/honest answer. Always use the safe
        # fallback rather than risk surfacing a partial/fabricated reply.
        reply = "I ran into complexity limits processing that — it needs more data lookups than I could complete in one turn. Try breaking it into smaller questions (e.g. one time period at a time)."
        if frame is not None and frame.turn.must_answer():
            reply = ("I ran out of time before I could finish checking this. Ask again for the part you need "
                     "most and I'll start there.")
        return await _finish(reply)
