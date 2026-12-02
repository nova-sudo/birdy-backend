"""
services/slack_suggestion_notifier.py
-------------------------------------
Posts Birdy suggestions to a user's chosen Slack channel: ONE parent post per
agent per run (headline, bold answer line, one line per client, "Pause all" +
"Open in Birdy") and one thread reply per suggestion carrying "Do it for me" /
"Ignore". A click edits the reply (chat.update) and ticks the line on the
parent; it never posts. The parent's ts lives in `slack_suggestion_batches`,
each reply's ts on the suggestion (`slack_ts`, with `slack_batch_id`).
Button values carry the suggestion id (or the batch id); clicks are handled in
routers/slack_interactions.py. Wording and units come from
services/slack_report_format.py.

Multi-tenant + fail-safe: the channel + bot token are resolved per Birdy user
(get_notify_target). If the user hasn't connected Slack OR hasn't chosen a
channel, this is a silent no-op — so it's safe to call after every pass,
including in tests (which have neither).
"""

import logging
import os
import re
import uuid

from ai.suggestions import store
from ai.suggestions.contracts import (
    ACTION_ADOPT_CREATIVE_AD,
    ACTION_RETRY_CREATIVE_POST,
    ACTION_SCALE_CREATIVE,
)
from services import slack_report_format as fmt
from services.slack_bot_service import get_notify_target, get_decrypted_bot_token_for_user

logger = logging.getLogger(__name__)

_SEV_EMOJI = {"HIGH": "🔴", "MEDIUM": "🟠", "OPPORTUNITY": "🟢"}
_MAX_SECTION_CHARS = 2900  # Slack section text cap (see slack_block_formatter)

# Creative test actions (ai/suggestions/creative_findings.py): their own confirm
# copy and applied wording; none of them can be undone.
_CREATIVE_CONFIRM = {
    ACTION_RETRY_CREATIVE_POST: "Birdy will retry posting the ad for *{client}*.",
    ACTION_ADOPT_CREATIVE_AD: "Birdy will link this ad to its creative test for *{client}*.",
}
_CREATIVE_APPLIED = {
    ACTION_SCALE_CREATIVE: "Opened the wizard",
    ACTION_RETRY_CREATIVE_POST: "Retried the post",
    ACTION_ADOPT_CREATIVE_AD: "Adopted the ad",
}
_FRONTEND_URL = os.getenv("FRONTEND_URL", "https://birdy-beta.vercel.app").rstrip("/")
_OPEN_PATH = "/hub/agents/media-buying"
APPLY_ALL_ACTION = "suggestion_batch_apply"
_SYMBOL_RE = re.compile(r"^[^\d\s-]+")


# --- facts out of a suggestion doc ---------------------------------------------

def is_pausable(doc: dict) -> bool:
    """An open suggestion whose action is a real pause (flag-mode items never write)."""
    a = doc.get("action") or {}
    return a.get("type") == "pause_ads" and doc.get("rule_mode") != "flag" and \
        (doc.get("status") or store.STATUS_OPEN) == store.STATUS_OPEN


def _raw(doc: dict) -> dict:
    return doc.get("evidence") if isinstance(doc.get("evidence"), dict) else {}


def _symbol(doc: dict) -> str:
    for st in doc.get("stats") or []:
        m = _SYMBOL_RE.match(str(st.get("value") or ""))
        if m:
            return m.group(0)
    return "£"


def _ad_name(doc: dict) -> str:
    m = re.search(r"[“\"']([^”\"']+)[”\"']", doc.get("title") or "")
    return m.group(1) if m else (doc.get("title") or "Suggestion")


def _cpl(doc: dict):
    return _raw(doc).get("cpl")


def _is_ad_finding(doc: dict) -> bool:
    return (doc.get("action") or {}).get("type") == "pause_ads" or "target_cpl" in _raw(doc)


def _emoji(doc: dict) -> str:
    return _SEV_EMOJI.get(doc.get("severity") or "", "•")


def _who(doc: dict, by: str | None) -> str:
    d = doc.get("decided_by") or {}
    who = by or (d.get("by") if d.get("source") == "slack" else None)
    if who:
        return f" by <@{who}>"
    return " in Birdy" if d else ""


def _when(doc: dict) -> str:
    at = (doc.get("decided_by") or {}).get("at") or doc.get("applied_at") or doc.get("dismissed_at")
    return fmt.slack_time(at) if at else ""


def _detail(doc: dict) -> str:
    """The short per-ad phrase on the parent: '£6.76 per lead' or 'no leads, £68 spent'."""
    raw, sym = _raw(doc), _symbol(doc)
    if _cpl(doc) is not None:
        return f"{fmt.per_lead(_cpl(doc), sym)} per lead"
    if "spend" in raw:
        return f"no leads, {fmt.money(raw.get('spend'), sym)} spent"
    return fmt.escape(doc.get("title"))[:100]


def _group_detail(docs: list[dict]) -> str:
    """One line for one client: '£6.76 per lead' or '2 ads · £4.20 and £4.10 per lead'."""
    if len(docs) == 1:
        return _detail(docs[0])
    if all(_is_ad_finding(d) for d in docs):
        costs = [fmt.per_lead(_cpl(d), _symbol(d)) for d in docs if _cpl(d) is not None]
        none = len(docs) - len(costs)
        parts = [fmt.plural(len(docs), "ad")]
        if costs:
            joined = costs[0] if len(costs) == 1 else ", ".join(costs[:-1]) + " and " + costs[-1]
            parts.append(joined + " per lead")
        if none:
            parts.append(f"{none} with no leads")
        return " · ".join(parts)
    return fmt.plural(len(docs), "item") + " · " + fmt.escape(docs[0].get("title"))[:80]


def _sort_key(doc: dict):
    sev = {"HIGH": 0, "MEDIUM": 1}.get(doc.get("severity") or "", 2)
    return (sev, -(_cpl(doc) if _cpl(doc) is not None else 1e9))


def _client_groups(docs: list[dict]) -> list[list[dict]]:
    """Docs grouped per client, worst client first (severity, then highest CPL)."""
    groups: dict[str, list[dict]] = {}
    for d in sorted(docs, key=_sort_key):
        groups.setdefault(d.get("client_group_id") or d.get("client_name") or d["id"], []).append(d)
    return list(groups.values())


# --- parent post -----------------------------------------------------------------

def _headline_and_answer(docs: list[dict]) -> tuple[str, str]:
    n = len(docs)
    open_docs = [d for d in docs if (d.get("status") or store.STATUS_OPEN) == store.STATUS_OPEN]
    if all(_is_ad_finding(d) and _raw(d).get("target_cpl") for d in docs):
        sym = _symbol(docs[0])
        targets = {_raw(d).get("target_cpl") for d in docs}
        tgt = f" the {fmt.money(next(iter(targets)), sym, 2)} target" if len(targets) == 1 else " target"
        headline = f"{fmt.plural(n, 'ad')} over{tgt}"
        costs = [_cpl(d) for d in docs if _cpl(d) is not None]
        spend = sum(float(_raw(d).get("spend") or 0) for d in docs)
        if not open_docs:
            return headline, fmt.answer_line("All handled")
        verb = f"Pause these {len(open_docs)}" if len(open_docs) == n else f"{len(open_docs)} still open"
        rest = f"They spent {fmt.money(spend, sym)} in 30 days"
        if costs:
            rest += f" at {fmt.per_lead(min(costs), sym)} to {fmt.per_lead(max(costs), sym)} per lead" \
                if len(costs) > 1 and min(costs) != max(costs) else f" at {fmt.per_lead(costs[0], sym)} per lead"
        return headline, fmt.answer_line(verb, rest + ".")
    headline = f"{fmt.plural(n, 'thing')} to look at" if n != 1 else "1 thing to look at"
    top = sorted(docs, key=_sort_key)[0]
    if not open_docs:
        return headline, fmt.answer_line("All handled")
    return headline, fmt.answer_line(f"Start with {fmt.escape(top.get('client_name') or 'the first one')}",
                                     f"{len(open_docs)} open, one reply each below.")


def _line(group: list[dict], by: str | None = None) -> str:
    first = group[0]
    client = fmt.escape(first.get("client_name") or "Client")
    open_g = [d for d in group if (d.get("status") or store.STATUS_OPEN) == store.STATUS_OPEN]
    if open_g:
        text = f"{_emoji(open_g[0])} *{client}* · {_group_detail(open_g)}"
        if len(open_g) < len(group):
            text += f" ({len(group) - len(open_g)} of {len(group)} handled)"
        return text
    status = first.get("status")
    detail = f"{client} · {_group_detail(group)}"
    if status == store.STATUS_APPLIED:
        verb = "re-enabled" if first.get("applied_action_type") == "enable_ads" else "paused"
        mark = "✅"
    elif status == store.STATUS_DISMISSED:
        verb, mark = "ignored", "🚫"
    else:
        return f"✔️ ~{detail}~ resolved"
    return f"{mark} ~{detail}~ {verb}{_who(first, by if len(group) == 1 else None)}"


def build_parent_blocks(batch_id: str, docs: list[dict], *, by: str | None = None) -> tuple[list[dict], str]:
    """The one post per agent per run. Rebuilt from the batch's current docs on every click."""
    headline, answer = _headline_and_answer(docs)
    lines = [_line(g, by) for g in _client_groups(docs)]
    blocks = [fmt.header(headline), fmt.section(answer), fmt.section("\n".join(lines))]

    pausable = [d for d in docs if is_pausable(d)]
    done = sum(1 for d in docs if is_pausable_kind(d) and (d.get("status") or "") != store.STATUS_OPEN)
    buttons = []
    if pausable and (len(pausable) > 1 or done):
        if not done:
            label = f"Pause all {len(pausable)}"
        else:
            label = f"Pause the other {len(pausable)}" if len(pausable) > 1 else "Pause the other one"
        buttons.append(fmt.button(label, APPLY_ALL_ACTION, batch_id, style="primary", confirm=fmt.confirm_dialog(
            f"{label}?", f"Birdy will pause {fmt.plural(len(pausable), 'ad')} on Meta.")))
    buttons.append(fmt.button("Open in Birdy", "suggestion_open_birdy", batch_id, url=f"{_FRONTEND_URL}{_OPEN_PATH}"))
    blocks.append({"type": "actions", "block_id": f"suggestion_batch|{batch_id}", "elements": buttons})
    return blocks, f"{headline}. {re.sub(r'[*_~]', '', answer)}"


def is_pausable_kind(doc: dict) -> bool:
    return (doc.get("action") or {}).get("type") == "pause_ads" and doc.get("rule_mode") != "flag"


# --- reply (one per suggestion) ------------------------------------------------------

def _reply_title(doc: dict) -> str:
    client = fmt.escape(doc.get("client_name") or "Client")
    return f"{client} · {fmt.escape(_ad_name(doc))}" if _is_ad_finding(doc) else f"{client} · {fmt.escape(doc.get('title'))}"


def _facts(doc: dict) -> list[str]:
    raw, sym = _raw(doc), _symbol(doc)
    if _is_ad_finding(doc) and "spend" in raw:
        lines = []
        if _cpl(doc) is not None:
            target = raw.get("target_cpl")
            lines.append(fmt.label_line("Cost per lead", fmt.per_lead(_cpl(doc), sym),
                                        f"target {fmt.per_lead(target, sym)}" if target else None))
        leads = raw.get("leads") or 0
        lines.append(fmt.label_line("Spent", f"{fmt.money(raw.get('spend'), sym)} in {raw.get('window_days') or 30} days for {fmt.plural(int(leads), 'lead')}"))
        return lines
    lines = [fmt.escape(doc["description"])] if doc.get("description") else []
    lines += [fmt.label_line(st.get("label"), fmt.escape(st.get("value"))) for st in doc.get("stats") or []]
    return lines


def _scale_button(doc: dict) -> dict:
    """Scaling is never applied from Slack: the button opens the wizard, where
    posting takes a second click."""
    from ai.suggestions.creative_findings import scale_path

    test_id = ((doc.get("action") or {}).get("params") or {}).get("test_id")
    return fmt.button("Open the wizard", "suggestion_open_wizard", doc["id"], style="primary",
                      url=f"{_FRONTEND_URL}{scale_path(test_id)}")


def build_suggestion_blocks(doc: dict) -> tuple[list[dict], str]:
    """An open suggestion's thread reply: what it is, the facts, Do it for me / Ignore."""
    client = doc.get("client_name") or "Client"
    text = "\n".join([f"{_emoji(doc)} *{_reply_title(doc)}*", *_facts(doc)])
    section = fmt.section(text)

    elements = []
    action = doc.get("action")
    atype = (action or {}).get("type")
    if atype == ACTION_SCALE_CREATIVE:
        elements.append(_scale_button(doc))
    elif action and doc.get("rule_mode") != "flag":  # flag-mode items never write
        verb = "pause" if atype == "pause_ads" else "update"
        confirm = _CREATIVE_CONFIRM.get(atype, "Birdy will {verb} the ad(s) for *{client}*.")
        elements.append(fmt.button("Do it for me", "suggestion_apply", doc["id"], style="primary",
                                   confirm=fmt.confirm_dialog("Do it for me?", confirm.format(verb=verb, client=client))))
    elements.append(fmt.button("Ignore", "suggestion_ignore", doc["id"]))
    actions_block = {"type": "actions", "block_id": f"suggestion|{doc['id']}", "elements": elements}
    return [section, actions_block], f"Birdy suggestion: {doc.get('title') or 'Suggestion'} — {client}"


def build_state_blocks(doc: dict, by: str | None = None) -> tuple[list[dict], str]:
    """
    The reply for a suggestion's CURRENT state. Every state change, in the
    dashboard or in Slack, re-renders through here, so they can't drift apart.
    """
    status = doc.get("status") or store.STATUS_OPEN
    title, client = _reply_title(doc), doc.get("client_name") or "Client"
    when = _when(doc)
    tail = f"{who_verb(doc, status, by)}" + (f" · {when}" if when else "")

    if status == store.STATUS_OPEN:
        return build_suggestion_blocks(doc)

    if status == store.STATUS_APPLIED:
        atype = doc.get("applied_action_type") or (doc.get("action") or {}).get("type")
        blocks = [fmt.section(f"✅ ~{title}~\n{tail}")]
        if atype not in _CREATIVE_APPLIED:  # creative actions can't be undone
            blocks.append({"type": "actions", "block_id": f"suggestion|{doc.get('id')}",
                           "elements": [fmt.button("Undo", "suggestion_undo", doc.get("id"))]})
        return blocks, f"{tail.split(' · ')[0]} — {client}"

    if status == store.STATUS_DISMISSED:
        return [fmt.section(f"🚫 ~{title}~\n{tail}")], f"Ignored — {client}"

    # resolved (auto-closed because it no longer reproduces) / anything else
    return [fmt.section(f"✔️ ~{title}~\nResolved, no longer a problem")], f"Resolved — {client}"


def who_verb(doc: dict, status: str, by: str | None) -> str:
    if status == store.STATUS_APPLIED:
        atype = doc.get("applied_action_type") or (doc.get("action") or {}).get("type")
        verb = _CREATIVE_APPLIED.get(atype) or ("Re-enabled" if atype == "enable_ads" else "Paused")
    else:
        verb = "Ignored"
    return f"{verb}{_who(doc, by)}"


# --- posting and editing -------------------------------------------------------------

async def _client_for(db, user_id: str, bot_token: str | None = None):
    bot_token = bot_token or await get_decrypted_bot_token_for_user(db, user_id)
    if not bot_token:
        return None
    from slack_sdk.web.async_client import AsyncWebClient
    return AsyncWebClient(token=bot_token)


async def sync_batch_parent(db, user_id: str, batch_id: str, by: str | None = None, client=None) -> bool:
    """Re-render the parent post (ticks the lines) with chat.update."""
    batch = await store.get_slack_batch(db, user_id, batch_id)
    if not batch:
        return False
    client = client or await _client_for(db, user_id)
    if not client:
        return False
    docs = await store.batch_suggestions(db, user_id, batch_id)
    if not docs:
        return False
    blocks, fallback = build_parent_blocks(batch_id, docs, by=by)
    try:
        await client.chat_update(**fmt.update_args(batch["channel"], batch["ts"], blocks, fallback))
        return True
    except Exception as e:
        logger.warning("slack notifier: parent sync failed for %s: %s", batch_id, e)
        return False


async def sync_suggestion_message(db, user_id: str, doc: dict, by: str | None = None) -> bool:
    """
    Re-render this suggestion's thread reply AND its line on the parent to match
    its current state. Edits only; no-op when it was never posted to Slack.
    """
    ts, channel = doc.get("slack_ts"), doc.get("slack_channel")
    if not ts or not channel:
        return False
    client = await _client_for(db, user_id)
    if not client:
        return False
    blocks, fallback = build_state_blocks(doc, by=by)
    ok = False
    try:
        await client.chat_update(**fmt.update_args(channel, ts, blocks, fallback))
        ok = True
    except Exception as e:
        logger.warning("slack notifier: state sync failed for %s: %s", doc.get("id"), e)
    if doc.get("slack_batch_id"):
        await sync_batch_parent(db, user_id, doc["slack_batch_id"], by=by, client=client)
    return ok


async def post_batch(db, user_id: str, docs: list[dict], *, bot_token: str, channel_id: str) -> str | None:
    """One parent post for these docs, then one thread reply each. Returns the parent ts."""
    from slack_sdk.web.async_client import AsyncWebClient
    client = AsyncWebClient(token=bot_token)
    batch_id = "sb_" + uuid.uuid4().hex[:16]
    blocks, fallback = build_parent_blocks(batch_id, docs)
    try:
        resp = await client.chat_postMessage(channel=channel_id, text=fallback, blocks=blocks)
    except Exception as e:
        logger.warning("slack notifier: parent post failed for %d suggestions: %s", len(docs), e)
        return None
    parent_ts = resp.get("ts")
    if not parent_ts:
        return None
    try:
        await store.create_slack_batch(db, user_id, batch_id=batch_id, channel=channel_id, ts=parent_ts,
                                       agent_key=str(docs[0].get("agent_id") or docs[0].get("agent") or ""))
    except Exception as e:
        logger.warning("slack notifier: batch not saved (%s): clicks won't tick the parent", e)
    for d in sorted(docs, key=_sort_key):
        rb, rf = build_state_blocks(d)
        try:
            r = await client.chat_postMessage(channel=channel_id, thread_ts=parent_ts, text=rf, blocks=rb)
            if r.get("ts"):
                await store.set_slack_message(db, user_id, d["id"], channel_id, r["ts"], batch_id=batch_id)
        except Exception as e:
            logger.warning("slack notifier: reply failed for suggestion %s: %s", d.get("id"), e)
    return parent_ts


async def post_new_suggestions(db, user_id: str, docs: list[dict], *, channel_id: str | None = None) -> int:
    """Post a run's new suggestions: one parent per agent, one reply per suggestion.
    Returns how many suggestions were posted. `channel_id` is an agent's own
    channel; without one, the account's notify channel."""
    if not docs:
        return 0
    if channel_id:
        bot_token = await get_decrypted_bot_token_for_user(db, user_id)
    else:
        bot_token, channel_id = await get_notify_target(db, user_id)
    if not bot_token or not channel_id:
        return 0  # Slack not configured for this user → silent no-op

    by_agent: dict[str, list[dict]] = {}
    for d in docs:
        by_agent.setdefault(str(d.get("agent_id") or d.get("agent") or ""), []).append(d)
    posted = 0
    for group in by_agent.values():
        if await post_batch(db, user_id, group, bot_token=bot_token, channel_id=channel_id):
            posted += len(group)
    return posted


async def update_suggestions(db, user_id: str, docs: list[dict]) -> int:
    """
    Re-render already-posted replies (and their parents) after a same-window
    refresh changed the copy or stats. Docs must carry slack_ts + slack_channel.
    """
    updated = 0
    for doc in docs:
        if doc.get("slack_ts") and doc.get("slack_channel") and await sync_suggestion_message(db, user_id, doc):
            updated += 1
    return updated
