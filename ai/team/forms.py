"""
ai/team/forms.py
----------------
QA3 G11: a form an asked agent puts up reaches the owner as a real form, and its confirm goes back to that agent.

Sales Coach, asked through Birdy from Marketing Guru's chat, answered with its paid-analysis confirm form
(`:::ui [{"id": "call_count", "type": "radio", "confirm": true, ...}] :::`). The form never reached the owner as a
form: the route panel showed it as raw JSON, and Marketing Guru wrote "let me know your preference", a typed
answer that (QA2 A4) can never start paid work. A dead end.

  lift()      takes the `:::ui` blocks out of an asked agent's answer (the route panel shows the text only) and
              tags each confirm field with the agent that owns it, the client and what was asked.
  attach()    puts the lifted forms under the top-level reply, as real forms, and drops "let me know which"
              sentences that ask for a typed choice instead.
  forwarded() when the owner presses such a form's button, the [UI_RESPONSE] and the form it answers, so the
              orchestrator sends it straight to the owning agent, whose paid tool then sees the owner's press.
"""

from __future__ import annotations

import json
import re

UI_BLOCK = re.compile(r":::ui\s*(.*?)\s*:::", re.S)
OWNER_KEY = "ask_agent"          # the agent whose tool the confirm is for
CLIENT_KEY = "ask_client_group_id"
ABOUT_KEY = "ask_about"

_TYPED_CHOICE = re.compile(
    r"[^.!?\n]*\b(let me know (?:your|which|how many|if)|reply with|tell me (?:which|how many)|"
    r"type (?:the|a|how)|choose (?:to|whether)|you can choose|(?:please )?specify (?:how many|which|the number))\b[^.!?\n]*[.!?]?", re.I)

FORM_NOTE = ("{who} put up a confirm form; it is shown to the owner under your answer, as a form. Say in one line "
             "that the owner can pick there. Never ask them to type or tell you a choice, and don't copy the form.")


def _fields(body: str):
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return None
    return parsed


def lift(answer: str, *, owner: str, client_group_id: str | None, about: str) -> tuple[str, list[str]]:
    """(the answer without its :::ui blocks, the blocks as :::ui text, confirm fields tagged with the owner)."""
    forms = []

    def take(m: re.Match) -> str:
        parsed = _fields(m.group(1))
        if parsed is None:
            forms.append(m.group(0))
            return ""
        items = parsed if isinstance(parsed, list) else [parsed]
        for f in items:
            if isinstance(f, dict) and f.get("confirm"):
                f.setdefault(OWNER_KEY, owner)
                if client_group_id:
                    f.setdefault(CLIENT_KEY, client_group_id)
                f.setdefault(ABOUT_KEY, (about or "").split("\n")[0][:300])
        forms.append(":::ui\n" + json.dumps(parsed, ensure_ascii=False) + "\n:::")
        return ""

    text = without_forms(answer or "", take)
    return re.sub(r"\n{3,}", "\n\n", text).strip(), forms


_LEAD_IN = re.compile(r"[ \t]*:[ \t]*\n*[ \t]*$")


def without_forms(text: str, take=None) -> str:
    """The text with its :::ui blocks out. A lead-in that ended on a colon before a form ("Here's the scope of
    the recorded calls available for analysis:") now says where the form went: "... (form below)." (QA4 G9:
    the route panel ended on a bare colon)."""
    out, at = [], 0
    for m in UI_BLOCK.finditer(text or ""):
        before = text[at:m.start()]
        if take is not None:
            take(m)
        if _LEAD_IN.search(before):
            before = _LEAD_IN.sub(" (form below).\n", before)
        out.append(before)
        at = m.end()
    out.append((text or "")[at:])
    return "".join(out)


def attach(reply: str, forms: list[str]) -> str:
    """The lifted forms under the reply (once each), and no sentence asking for a typed choice."""
    if not forms:
        return reply
    text = _TYPED_CHOICE.sub("", reply or "")
    text = re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", text)).strip()
    new, seen = [], set()
    for f in dict.fromkeys(forms):
        parsed = _fields(UI_BLOCK.search(f).group(1)) if UI_BLOCK.search(f) else None
        items = parsed if isinstance(parsed, list) else [parsed]
        key = tuple(sorted(str(x.get("id")) for x in items if isinstance(x, dict))) or (f,)
        if key in seen or f in text:
            continue     # one form per question: the same confirm lifted from two agents is shown once
        seen.add(key)
        new.append(f)
    return (text + ("\n\n" + "\n\n".join(new) if new else "")).strip()


def forwarded(message: str, previous_reply: str | None, me: str) -> dict | None:
    """For a [UI_RESPONSE] answering a lifted confirm form that belongs to another agent: {agent, client_group_id,
    about, values, form}. None otherwise."""
    if not (message or "").lstrip().startswith("[UI_RESPONSE]") or not previous_reply:
        return None
    for m in UI_BLOCK.finditer(previous_reply):
        parsed = _fields(m.group(1))
        items = parsed if isinstance(parsed, list) else [parsed]
        for f in items:
            if isinstance(f, dict) and f.get("confirm") and f.get(OWNER_KEY) and f.get(OWNER_KEY) != me:
                try:
                    values = json.loads(message.lstrip()[len("[UI_RESPONSE]"):].strip() or "{}")
                except (TypeError, ValueError):
                    values = {}
                return {"agent": f[OWNER_KEY], "client_group_id": f.get(CLIENT_KEY), "about": f.get(ABOUT_KEY) or "",
                        "values": values, "form": m.group(0)}
    return None


# A paid call analysis offered in words with no form ("Let me know how many calls you'd like to analyze") is a
# dead end: a typed number never starts it (QA2 A4). The offer gets the confirm form the tool asks for.
_PAID_OFFER = re.compile(r"\b(paid analysis|analy[sz]e (?:the |some |more )?(?:call|recording)|analysis of the call|"
                         r"transcrib\w+ and analy[sz]\w*|how many calls you'?d like)", re.I)
CONFIRM_FORM = (':::ui\n[{"id": "call_count", "type": "radio", "label": "How many calls should Sales Coach analyse? '
                'It costs credits.", "options": [{"value": "5", "label": "5 calls"}, {"value": "10", "label": "10 calls"}, '
                '{"value": "15", "label": "15 calls"}], "confirm": true}]\n:::')


def ensure_confirm_form(reply: str, agent: str, client_group_id: str | None = None, lifted=None) -> str:
    """A reply offering a paid call analysis without its confirm form: the form goes in, the "let me know how
    many" sentence goes (QA3 G11). In another agent's reply (Marketing Guru passing Sales Coach's offer on) the
    form is tagged for Sales Coach, so pressing it runs Sales Coach's analysis."""
    # A checklist line ("☐ Wed · analyse call handling for X") is a task for the week, not an offer (QA4).
    offer_text = "\n".join(ln for ln in (reply or "").split("\n") if not re.match(r"\s*(?:[-*•]\s*)?☐", ln))
    if ":::ui" in (reply or "") or not _PAID_OFFER.search(offer_text):
        return reply
    if lifted:
        return reply      # an asked agent's own form is already going under the reply
    form = CONFIRM_FORM
    if agent != "sales_coach":
        _, lifted = lift(CONFIRM_FORM, owner="sales_coach", client_group_id=client_group_id,
                         about="the paid call analysis offered in this reply")
        form = lifted[0]
    text = _TYPED_CHOICE.sub("", reply)
    text = re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", text)).strip()
    return f"{text}\n\n{form}"
