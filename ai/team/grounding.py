"""
ai/team/grounding.py
--------------------
Server-side checks on an agent's finished reply (QA round 2). gpt-4o ignores rules that live only in the
prompt, so these read what the run's tools actually returned:

  check()      before the reply is accepted: a list of problems the model must fix in one more pass (a "redo").
               - A14  call counts with no tool result holding them (the same idea as strip_ungrounded_buckets)
               - A2   "on track" with no check_targets result this run, or against what check_targets said
  fallback()   on every reply, after any redo: ungrounded call-count sentences are cut, and (A5) an asked main
               agent's findings the answer leaves out are appended in that agent's own words.
  polish()     always, on the final text:
               - A1   the answer format's old example checklist line and unfilled <placeholders> are dropped
               - A9   "ask in the agency chat (All clients)" is dropped from a reply that IS the agency chat
               - A6   when a tool returned a real bucket_line for several clients: the bucket line goes in if the
                      model left it out, and the first line is bolded if it has no bold answer

Everything here is pure text work on the reply and the run's tool results; nothing reads the database.
"""

from __future__ import annotations

import json
import re

# ── A1: the format's old example and unfilled placeholders ───────────────────

# The checklist example the answer format used to carry, copied verbatim into real answers (QA O12).
EXAMPLE_LINES = ("check Cloud Nine's ad account",)
_PLACEHOLDER_LINE = re.compile(r"(?m)^.*(?:☐\s*<day>|<one action on a client|Act · <n>|Watch · <n>|Fine · <n>).*\n?")


def strip_example_lines(reply: str) -> str:
    out = [ln for ln in (reply or "").split("\n") if not any(ex.lower() in ln.lower() for ex in EXAMPLE_LINES)]
    text = "\n".join(out)
    return _PLACEHOLDER_LINE.sub("", text)


# ── A9: "check the agency chat" inside the agency chat ───────────────────────

_AGENCY_CHAT = re.compile(r"[^.!?\n]*\bagency chat\b[^.!?\n]*[.!?]?", re.I)


def strip_agency_chat_redirect(reply: str) -> str:
    """Sentences sending the owner to "the agency chat (All clients)": only ever said by a one-client run, and
    wrong once its answer reaches an all-clients chat."""
    if not _AGENCY_CHAT.search(reply or ""):
        return reply
    text = _AGENCY_CHAT.sub("", reply)
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ── A6: bucket line and bold answer for an agency overview ───────────────────

_BUCKET_ANY = re.compile(r"(?im)^[\s>*\-•#]*\**\s*(act|watch|fine)\s*\**\s*·")
_COUNTS = re.compile(r"·\s*(\d+)")


def real_bucket_lines(results: list[str]) -> list[str]:
    """The non-empty `bucket_line` values in this run's tool results, in order."""
    found = []
    for text in results:
        for m in re.finditer(r'"bucket_line"\s*:\s*"((?:[^"\\]|\\.)+)"', text or ""):
            try:
                found.append(json.loads(f'"{m.group(1)}"'))
            except ValueError:
                found.append(m.group(1))
    return found


def _several(line: str) -> bool:
    return sum(int(n) for n in _COUNTS.findall(line or "")) >= 2


def _bold_first_line(reply: str) -> str:
    lines = reply.split("\n")
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        s = ln.strip()
        if "**" in s or s.startswith(("#", "|", "-", "*", "☐", ":::", ">", "[[")):
            return reply
        m = re.match(r"(.+?[.!?])(\s.*)?$", s)
        head, tail = (m.group(1), m.group(2) or "") if m else (s, "")
        lines[i] = f"**{head}**{tail}"
        return "\n".join(lines)
    return reply


def ensure_overview_shape(reply: str, bucket_line: str | None) -> str:
    """For an answer built on a several-client bucket_line: the bucket line is in it (copied word for word
    when the model left it out, before the checklist) and the first line carries a bold answer."""
    if not bucket_line or not _several(bucket_line):
        return reply
    if not _BUCKET_ANY.search(reply):
        lines = reply.rstrip().split("\n")
        at = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("☐")), len(lines))
        lines[at:at] = ([""] if at and lines[at - 1].strip() else []) + [bucket_line, ""]
        reply = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return _bold_first_line(reply)


def polish(reply: str, *, results: list[str], agency_chat: bool) -> str:
    reply = strip_example_lines(reply)
    if agency_chat:
        reply = strip_agency_chat_redirect(reply)
    lines = real_bucket_lines(results)
    if lines:
        reply = ensure_overview_shape(reply, lines[-1])
    return re.sub(r"\n{3,}", "\n\n", reply).strip() or reply


# ── A14: call counts ─────────────────────────────────────────────────────────

_CALL_WORDS = (r"(?:outbound|inbound|answered|unanswered|total|recorded|connected|missed|made|dialled|dialed|more|"
               r"fewer|new|long|short|booked|transcribed|graded|analy[sz]ed|of\s+the|of\s+its|of\s+their)\s+")
_CALL_COUNT = re.compile(
    rf"(?<![\d.£$€])(\d{{1,3}}(?:,\d{{3}})+|\d+)\s+(?:{_CALL_WORDS}){{0,2}}(?:calls?|dials?)\b"
    r"|\bcalls?\b[^.\n\d]{0,20}?[:=]\s*(\d{1,3}(?:,\d{3})+|\d+)", re.I)
# A number of calls the owner may choose, not a count: "analyse 5 calls", "up to 15 calls", a form's options.
_CHOICE_BEFORE = re.compile(r"(?:analy[sz]e|analy[sz]ing|grade|grading|transcribe|up to|at most|next|first|another|"
                            r"choose|pick)\s+$", re.I)
_UI_BLOCK = re.compile(r":::ui.*?:::", re.S)


def _norm(text: str) -> str:
    return re.sub(r"(?<=\d),(?=\d{3})", "", text or "")


def ungrounded_call_counts(reply: str, results: list[str]) -> list[str]:
    """Call counts in the reply that no tool result this run holds (as the same number)."""
    pool = _norm("\n".join(results))
    text = _UI_BLOCK.sub("", reply or "")
    out = []
    for m in _CALL_COUNT.finditer(text):
        raw = m.group(1) or m.group(2)
        if m.group(1) and _CHOICE_BEFORE.search(text[max(0, m.start() - 20):m.start()]):
            continue
        n = raw.replace(",", "")
        if int(n) < 2:
            continue
        if not re.search(rf"(?<![\d.]){n}(?![\d])", pool):
            out.append(raw)
    return list(dict.fromkeys(out))


def strip_call_count_sentences(reply: str, counts: list[str]) -> str:
    if not counts:
        return reply
    nums = "|".join(re.escape(c) for c in counts)
    sentence = re.compile(rf"[^.!?\n]*(?<![\d,])(?:{nums})(?![\d,])[^.!?\n]*[.!?]?")
    text = sentence.sub("", reply)
    text = re.sub(r"(?m)^[\s\-*•|]*$\n?", "", text)
    note = "I couldn't check call counts in this reply; ask again and I'll read them."
    return (re.sub(r"\n{3,}", "\n\n", text).strip() + "\n\n" + note).strip()


# ── A2: "on track" ───────────────────────────────────────────────────────────

TARGETS_TOOL = "check_targets"
_ON_TRACK = re.compile(r"(?<!not )(?<!n't )(?<!never )\bon[ -]track\b", re.I)


_OFF_TRACK = re.compile(r"\b(off[ -]track|not on[ -]track|isn't on[ -]track|behind|short of|miss(?:es|ing|ed)?|"
                        r"below (?:its |the )?target|above (?:its |the )?target|over (?:its |the )?target)\b", re.I)


def says_on_track(reply: str) -> bool:
    return bool(_ON_TRACK.search(reply or ""))


def says_off_track(reply: str) -> bool:
    return bool(_OFF_TRACK.search(reply or ""))


def targets_verdicts(results: list[str]) -> list[dict]:
    out = []
    for text in results:
        if '"check_targets"' not in (text or ""):
            continue
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict) and parsed.get("tool") == TARGETS_TOOL:
            out.append(parsed)
    return out


# ── the checks ───────────────────────────────────────────────────────────────

def missing_findings(reply: str, steps: list[dict], agent: str) -> list[dict]:
    """Steps this agent asked (done, with an answer) whose agent is never named in the reply."""
    low = (reply or "").lower()
    out = []
    for s in steps or []:
        if s.get("asked_by") != agent or s.get("status") != "done" or not (s.get("answer") or "").strip():
            continue
        if s.get("kind") not in ("main", "orchestrator"):
            continue    # a sub-agent or helper works for its main agent, which may fold it in unnamed
        # The asked agent, or one it asked in turn (Birdy passing on Sales Coach's answer), named anywhere.
        names = {str(s.get("name") or "")} | {str(x.get("name") or "") for x in steps if x.get("asked_by") == s.get("agent")}
        if not any(n and n.lower() in low for n in names):
            out.append(s)
    return out


def check(reply: str, *, results: list[str], tools_used: list[str], steps: list[dict], agent: str,
          has_targets_tool: bool) -> list[str]:
    """Problems with this reply, each as an instruction for one more pass; [] when it can stand."""
    problems = []
    counts = ungrounded_call_counts(reply, results)
    if counts:
        problems.append(
            f"Your reply states call counts ({', '.join(counts)}) that no tool result in this reply holds. Every "
            "call figure must come from a call tool in this reply (get_call_center_stats, get_call_trend, "
            "get_rep_stats; or the asked agent's answer). Read it now, or leave the counts out.")
    if says_on_track(reply) and has_targets_tool:
        verdicts = targets_verdicts(results)
        if not verdicts and TARGETS_TOOL not in tools_used:
            problems.append(
                "Your reply says the client is on track, but no check_targets result in this reply backs it. Call "
                "check_targets for that client and answer from its verdict_line: on track only when every target "
                "it checks is on track.")
        elif verdicts and any(v.get("overall") != "on_track" for v in verdicts) and not says_off_track(reply):
            off = "; ".join(v.get("verdict_line") or "" for v in verdicts if v.get("overall") != "on_track")
            problems.append(f"Your reply says on track, but check_targets says otherwise: {off} Answer from that.")
    # A5 (an asked agent's findings left out) costs no extra pass: fallback() adds them in its own words.
    return problems


def fallback(reply: str, *, results: list[str], steps: list[dict], agent: str) -> str:
    """After the redo: cut call counts still ungrounded and add findings still left out."""
    reply = strip_call_count_sentences(reply, ungrounded_call_counts(reply, results))
    for s in missing_findings(reply, steps, agent):
        text = (s.get("summary") or "").strip()
        answer = (s.get("answer") or "").strip()
        first = re.split(r"(?<=[.!?])\s", answer, maxsplit=2)
        found = " ".join(first[:2]).strip() if answer else text
        if found:
            reply = f"{reply.rstrip()}\n\n**{s['name']} found:** {found[:400]}"
    return reply


REDO_NOTICE = ("[RUNTIME CHECK] Your reply was not sent: fix the points below, then give your full answer again "
               "(call a tool if you need one). The owner never saw the first draft.\n- ")
