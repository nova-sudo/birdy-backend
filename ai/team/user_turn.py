"""
ai/team/user_turn.py
--------------------
The owner's latest message in this chat turn, for tools that must not act on the model's word alone.

Paid call work (transcribing, grading) used to run on a model-set `confirmed=true`: a radio-only form that
auto-submitted, or a model that decided the owner had agreed, was enough. Now the tool also reads what the
owner actually sent this turn (set by ai/orchestrator.run_chat for a top-level turn; a delegated run, a
scheduled run and the MCP server set nothing) and only goes ahead when that message chose a number of calls:

  [UI_RESPONSE] {"call_count": "10"}           the owner pressed the confirm form's button, and the agent's
                                               previous message really put that form up (form_offered)
  [APPROVED_PROPOSAL] ... "kind": "analyze_call_recordings", "payload": {"limit": 5}   the owner approved a card

Typed text never starts paid work (QA2 A4: "yes, confirmed: analyse 5 calls now" ran a paid analysis). It is
still read, so the refusal can say the owner must press the form's button.

Request-scoped: a ContextVar, so one request's message never reaches another's tools.
"""

import json
import logging
import re
from contextvars import ContextVar

logger = logging.getLogger(__name__)

UI_RESPONSE = "[UI_RESPONSE]"
APPROVED_PROPOSAL = "[APPROVED_PROPOSAL]"

current_user_message: ContextVar[str | None] = ContextVar("current_user_message", default=None)
# Whether the agent's previous message in this chat put up a confirm form (a :::ui block with "confirm": true).
# None = not known (set by nothing, e.g. a direct tool call in a test); False refuses a form answer.
form_offered: ContextVar[bool | None] = ContextVar("form_offered", default=None)
_CONFIRM_FORM = re.compile(r":::ui.*?\"confirm\"\s*:\s*true.*?:::", re.S | re.I)

_COUNT_KEY = re.compile(r"count|calls|limit|number|how_?many|batch", re.I)
_NUMBER = re.compile(r"(?<![\d.])(\d{1,3})(?![\d.])")
_GO_WORDS = re.compile(r"\b(call|calls|analy[sz]e|analysis|transcri\w*|listen|grade|grading|score|yes|yep|ok|okay|go|do|run|"
                       r"sure|please|confirm\w*)\b", re.I)
_REFUSAL = re.compile(r"\b(don'?t|do not|never|without|no need|not now|cancel|stop)\b", re.I)
SHORT_REPLY = 25


_UNKNOWN = object()


def set_message(message: str | None, previous_reply=_UNKNOWN):
    """Called by run_chat for a top-level turn, with the agent's previous message in the chat (None when there
    is none). Left out, whether a form was offered is not known and not checked. Returns the token."""
    form_offered.set(None if message is None or previous_reply is _UNKNOWN
                     else bool(_CONFIRM_FORM.search(previous_reply or "")))
    return current_user_message.set(message)


def _int_in(value, max_count: int) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and float(value).is_integer():
        n = int(value)
    elif isinstance(value, str):
        m = _NUMBER.search(value)
        if not m or len(_NUMBER.findall(value)) != 1:
            return None
        n = int(m.group(1))
    else:
        return None
    return n if 1 <= n <= max_count else None


def _from_form(text: str, max_count: int) -> int | None:
    try:
        values = json.loads(text[len(UI_RESPONSE):].strip() or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(values, dict):
        return None
    keyed = [n for k, v in values.items() if _COUNT_KEY.search(str(k)) and (n := _int_in(v, max_count))]
    if keyed:
        return keyed[0]
    found = {n for v in values.values() if (n := _int_in(v, max_count))}
    return found.pop() if len(found) == 1 else None


def _from_approval(text: str, max_count: int, kinds: tuple) -> int | None:
    m = re.search(r"<<<\s*(\{.*\})\s*>>>", text, re.S)
    if not m:
        return None
    try:
        proposal = json.loads(m.group(1))
    except ValueError:
        return None
    if proposal.get("kind") not in kinds:
        return None
    payload = proposal.get("payload") if isinstance(proposal.get("payload"), dict) else {}
    for key in ("limit", "call_count", "calls", "count"):
        if (n := _int_in(payload.get(key), max_count)):
            return n
    return None


def _from_text(text: str, max_count: int) -> int | None:
    if _REFUSAL.search(text):
        return None
    numbers = {int(n) for n in _NUMBER.findall(text)}
    numbers = {n for n in numbers if 1 <= n <= max_count}
    if len(numbers) != 1:
        return None
    if len(text.strip()) > SHORT_REPLY and not _GO_WORDS.search(text):
        return None
    return numbers.pop()


def chosen_call_count(max_count: int, kinds: tuple = ("analyze_call_recordings",),
                      message: str | None = None) -> tuple[int | None, str]:
    """(the number of calls the owner chose in their latest message, how they chose it).

    The count is None when the latest message chose no number (the second value then says why). `kinds` are the
    proposal kinds whose approval counts as a choice."""
    text = current_user_message.get() if message is None else message
    if not isinstance(text, str) or not text.strip():
        return None, "no_user_message"
    text = text.strip()
    if text.startswith(UI_RESPONSE):
        if message is None and form_offered.get() is False:
            return None, "form_not_offered"
        n = _from_form(text, max_count)
        return n, "form" if n else "form_without_count"
    if text.startswith(APPROVED_PROPOSAL):
        n = _from_approval(text, max_count, kinds)
        return n, "approved_proposal" if n else "approval_of_something_else"
    n = _from_text(text, max_count)
    return None, "typed_not_accepted" if n else "message_without_count"


def refusal(tool: str, why: str, cost_note: str) -> dict:
    """The tool result when the owner has not chosen a number of calls in their latest message."""
    typed = (" The owner typed a number, but typed text never starts paid work: only the form's confirm "
             "button does. Say so in one line and put the form up again." if why == "typed_not_accepted" else "")
    return {
        "error": "owner_confirmation_required",
        "why": why,
        "message": (
            f"{tool} only runs when the owner presses the confirm button on a form choosing how many calls "
            f"({cost_note}). That did not happen, so nothing ran and nothing was charged.{typed} Show the scope "
            "and the cost, and ask with a :::ui form whose answer is the number of calls (a field with id "
            "\"call_count\" and \"confirm\": true, so the owner presses a button). Never set confirmed=true until "
            "their answer arrives."),
    }


def log_trigger(tool: str, user_id: str, trigger: str, count: int | None, accepted: bool) -> None:
    logger.info("paid call work %s: user=%s trigger=%s count=%s accepted=%s", tool, user_id, trigger, count, accepted)


# ── a sub-agent's credit budget ───────────────────────────────────────────────
# A sub-agent has no owner message to confirm with. A paid tool may still run inside one when the owner approved
# a per-run credit budget on its card (ai/agents/sub_agents/core.py, credit_budget): run_chat sets it for the
# sub-agent's run, and each paid call spends from it. {"left": credits} or None.

paid_budget: ContextVar[dict | None] = ContextVar("sub_agent_paid_budget", default=None)


def set_budget(credits) -> None:
    try:
        credits = float(credits or 0)
    except (TypeError, ValueError):
        credits = 0.0
    paid_budget.set({"left": credits} if credits > 0 else None)


def budget_left() -> float | None:
    b = paid_budget.get()
    return b["left"] if b else None


def spend_budget(credits: float) -> None:
    b = paid_budget.get()
    if b:
        b["left"] = max(0.0, round(b["left"] - float(credits or 0), 2))
