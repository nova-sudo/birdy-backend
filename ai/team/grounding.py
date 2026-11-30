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
    if not _BUCKET_ANY.search(reply) and bucket_line.strip() not in reply:
        lines = reply.rstrip().split("\n")
        at = next((i for i, ln in enumerate(lines) if ln.lstrip().startswith("☐")), len(lines))
        lines[at:at] = ([""] if at and lines[at - 1].strip() else []) + [bucket_line, ""]
        reply = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return _bold_first_line(reply)


# ── QA3: ready-made answer lines, ids, empty headings, funnel table and leak, compare dates ──

def field_values(results: list[str], field: str) -> list[str]:
    """Every non-empty string value of `field` in this run's tool results, in order (JSON-escaped text
    read back, so a value holding newlines comes back whole)."""
    found = []
    for text in results:
        for m in re.finditer(rf'"{re.escape(field)}"\s*:\s*"((?:[^"\\]|\\.)+)"', text or ""):
            try:
                found.append(json.loads(f'"{m.group(1)}"'))
            except ValueError:
                found.append(m.group(1))
    return found


_ID = r"(?:p_[0-9a-f]{12}|s_[0-9a-f]{10}|helper-[0-9a-f]{10})"
# The same proposal id with its underscore lost to markdown (QA5 A1: the route row read "pa64894da783f").
_ID_BARE = re.compile(r"(?<![\w/=?&.\-])p(?=[0-9a-f]{0,11}\d)([0-9a-f]{12})(?![\w\-])")
# An id inside bold, italics or code: "**p_a64894da783f**", "`p_…`", "_p_…_".
_ID_WRAPPED = re.compile(rf"(\*{{1,3}}|_{{1,2}}|`)\s*({_ID})\s*\1")
# "… proposal has the ID p_… and its status is dismissed" -> "… proposal is dismissed" (QA5 A1).
_ID_HAS_STATUS = re.compile(rf"\s+(?:has|had|carries|with)\s+(?:the\s+|an?\s+)?(?:proposal\s+|card\s+)?id\s*"
                            rf"(?:of\s+|:\s*)?({_ID})\s*,?\s*(?:and\s+)?(?:its|the)\s+status\s+(is|was)\s+", re.I)


def normalize_ids(text: str) -> str:
    """Ids in one plain form before they are taken out: unwrapped from markdown, the underscore put back."""
    if not text:
        return text
    text = _ID_BARE.sub(lambda m: f"p_{m.group(1)}", text)
    return _ID_WRAPPED.sub(lambda m: m.group(2), text)


def proposal_names(results: list[str] | None) -> dict:
    """{proposal id: its title} from this run's tool results (recent_changes, proposal lists)."""
    names: dict = {}

    def walk(o):
        if isinstance(o, dict):
            pid = o.get("id")
            title = o.get("title") or o.get("name")
            if isinstance(pid, str) and re.fullmatch(_ID, pid) and isinstance(title, str) and title.strip():
                names.setdefault(pid, title.strip())
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for text in results or []:
        if "p_" not in (text or ""):
            continue
        try:
            walk(json.loads(text))
        except (TypeError, ValueError):
            continue
    return names
# A sentence: a full stop ends it only before a space or the line's end ("4.3%" stays whole).
_SENTENCE_ANY = re.compile(r"(?:[^.!?\n]|[.!?](?=\S))+[.!?]?[ \t]*")
_ID_PATTERNS = (
    # a sentence that is only there to give the id: "Its proposal ID is p_…, waiting on you."
    re.compile(rf"(?:^|(?<=[.!?:]\s))[ \t]*(?:its|the|this|that)\s+(?:(?:proposal|card)\s+)?id\s+is\s+`?{_ID}`?"
               r"[^.!?\n]*[.!?]?", re.I | re.M),
    # "(ID: p_…)", "[id p_…]", "(proposal p_…)"
    re.compile(rf"\s*[(\[]\s*(?:(?:proposal|card)\s+)?(?:id\b)?\s*[:#=]?\s*`?{_ID}`?\s*[)\]]", re.I),
    # ", its ID is p_…", "; the proposal id: p_…", " with id p_…"
    re.compile(rf"\s*[,;]?\s*(?:and\s+|with\s+)?(?:(?:its|the|whose|this|that)\s+)?(?:(?:proposal|card)\s+)?"
               rf"(?<![?&/=\w])id\s*(?:is\s+|[:=#]\s*)?`?{_ID}`?", re.I),
    re.compile(rf"(?<![=/\w])`?{_ID}`?"),
)
_NAMED_BY_ID = re.compile(rf"\b(proposal|card)\s+`?{_ID}`?", re.I)   # "Proposal p_… is waiting" -> "The proposal …"


# What a sentence looks like once its id is gone and it no longer reads (QA4 G4: "The proposal ID for the alert
# was, and its status is now declined."): the word "id" left behind, or a verb or preposition with nothing after.
_BROKEN = re.compile(r"\bids?\b|\b(?:was|is|are|were|be|reads|of|for|with|to|as|number|reference)\s*(?:[,.;:!?]|$)", re.I)
_ID_ANY = re.compile(_ID)


def _strip_id_sentence(m: re.Match) -> str:
    sent = m.group(0)
    if not _ID_ANY.search(sent) or re.search(rf"\]\([^)]*{_ID}", sent):
        return sent
    text = _NAMED_BY_ID.sub(lambda x: ("The " if x.group(1)[0].isupper() else "the ") + x.group(1).lower(), sent)
    for pat in _ID_PATTERNS:
        text = pat.sub("", text)
    text = re.sub(r"[ \t]+([.,;:!?])", r"\1", re.sub(r"\(\s*\)|\[\s*\]", "", text))
    return "" if _BROKEN.search(text) else sent


def strip_internal_ids(reply: str, names: dict | None = None) -> str:
    """Proposal, step and helper ids out of the reply (QA3 G3: "its ID is p_2e34a2500852"): the owner sees the
    card, never its id. Ids inside links are left alone. A sentence that no longer reads once its id is gone
    goes whole (QA4 G4). Ids in markdown or without their underscore go too, and "has the ID p_… and its status
    is dismissed" keeps the status, naming the proposal by its title when a tool gave it (QA5 A1)."""
    reply = normalize_ids(reply)
    if not re.search(_ID, reply or ""):
        return reply

    def has_status(m: re.Match) -> str:
        title = (names or {}).get(m.group(1))
        return (f', "{title}", ' if title else " ") + f"{m.group(2)} "
    reply = _ID_HAS_STATUS.sub(has_status, reply)
    text = _SENTENCE_ANY.sub(_strip_id_sentence, reply)
    text = _NAMED_BY_ID.sub(lambda m: ("The " if m.group(1)[0].isupper() else "the ") + m.group(1).lower(), text)
    for pat in _ID_PATTERNS:
        text = pat.sub("", text)
    text = re.sub(r"\(\s*\)|\[\s*\]", "", text)
    text = re.sub(r"[ \t]+([.,;:!?])", r"\1", text)
    text = re.sub(r"([,;:])(?=[.!?])", "", text)
    text = re.sub(r"[ \t]+\n", "\n", re.sub(r"[ \t]{2,}", " ", text))
    # a bullet or a line left holding only punctuation
    return re.sub(r"(?m)^[ \t]*(?:[\-*•]+[ \t]*[.,;:]?|[.,;:])[ \t]*(?:\n|$)", "", text).strip() or reply


ID_NOTE = "Birdy doesn't show proposal ids; it's the card above."
ID_NOTE_NO_CARD = "Birdy doesn't show proposal ids."
_CARD_ABOVE = re.compile(r"\s*(?:[;,]\s*|—\s*|\.\s+)(?:it'?s|it is|that'?s|see)\s+(?:in\s+)?the\s+card\s+above\b\.?|"
                         r"(?:^|(?<=[.!?]\s))(?:it'?s|it is|see)\s+(?:in\s+)?the\s+card\s+above\b\.?", re.I | re.M)


def scrub_ids(text: str | None) -> str | None:
    """Ids out of a route text (question, summary, answer, tool detail), QA5 A1: never the text back with its
    id when nothing else is left."""
    if not text:
        return text
    norm = normalize_ids(text)
    if not re.search(_ID, norm):
        return norm if norm != text else text
    out = strip_internal_ids(norm)
    return "" if re.search(_ID, out) and out == norm else out


def ensure_id_note(reply: str, question: str | None, had_id: bool, card_shown: bool = False) -> str:
    """When the owner asked for an id: the reply says Birdy doesn't show them (QA4 G4). "It's the card above"
    only when this reply really put a card up (QA5 A1: there was none)."""
    if not card_shown and re.search(r"card above", reply or "", re.I):
        reply = _CARD_ABOVE.sub(".", reply)
        reply = re.sub(r"\.{2,}", ".", re.sub(r"(?m)^\s*\.\s*", "", reply)).strip()
    if not question or not re.search(r"\bids?\b", question, re.I) or not (had_id or re.search(r"\bids?\b", reply or "", re.I)):
        return reply
    note = ID_NOTE if card_shown else ID_NOTE_NO_CARD
    if note.lower() in (reply or "").lower():
        return reply
    # A sentence still about the id ("I can't share the proposal ID") is replaced by the note.
    text = _SENTENCE_ANY.sub(lambda m: "" if re.search(r"\b(?:proposal|card)\s+ids?\b", m.group(0), re.I)
                             else m.group(0), reply or "")
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"(?m)^[ \t]+$", "", text)).strip()
    return f"{text}\n\n{note}".strip() if text else note


_HEADING = re.compile(r"^\s*(?:#{1,6}\s+\S.*|\*\*[^*\n]{1,40}\*\*:?|__[^_\n]{1,40}__:?)\s*$")


def _is_heading(line: str) -> bool:
    s = line.strip()
    return bool(_HEADING.match(line)) and not (s.startswith("**") and re.search(r"[.!?]\**:?$", s))


def strip_empty_headings(reply: str) -> str:
    """A heading with nothing under it (the next content line is another heading, or the reply ends) goes
    (QA3 G2: an empty "Buckets" heading). A one-line reply is never a heading."""
    lines = (reply or "").split("\n")
    if sum(1 for ln in lines if ln.strip()) <= 1:
        return reply
    out = []
    for i, ln in enumerate(lines):
        if _is_heading(ln):
            nxt = next((x for x in lines[i + 1:] if x.strip()), None)
            if nxt is None or _is_heading(nxt):
                continue
            # A buckets heading whose bucket lines were taken out (strip_ungrounded_buckets) is empty too.
            if re.search(r"bucket|act\W+watch\W+fine", ln, re.I) and not _GROUP_LINE.match(nxt):
                continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def _first_content(lines: list[str]) -> int | None:
    return next((i for i, ln in enumerate(lines) if ln.strip()), None)


def ensure_answer_line(reply: str, answer_line: str | None) -> str:
    """The answer's first line is a bold answer: when the model opened with a heading or a plain line, the
    tool's ready answer_line goes first (QA3 G1). Leading headings go either way (the format has none)."""
    if not answer_line:
        return reply
    lines = reply.split("\n")
    while (i := _first_content(lines)) is not None and lines[i].lstrip().startswith("#"):
        del lines[i]
    i = _first_content(lines)
    if i is not None and lines[i].lstrip().startswith("**"):
        return "\n".join(lines).strip()
    if answer_line.strip() in reply:
        return "\n".join(lines).strip()
    return (answer_line.strip() + "\n\n" + "\n".join(lines).strip()).strip()


_GROUP_LINE = re.compile(r"(?im)^[\s>*\-•#]*\**\s*(act|watch|fine|too early)\s*\**\s*·")
_TAIL = re.compile(r"^\s*(?:[-*•]\s*)?(☐|\[ \]|open in birdy|birdy ·)|^\s*#{1,6}\s*(?:checklist|this week|next steps)", re.I)


def ensure_groups(reply: str, bucket_line: str) -> str:
    """For a tool whose bucket_line is the Act / Watch / Fine groups, one line each (get_ad_changes,
    get_account_health): those lines, word for word, replace whatever bucket lines the model wrote, before the
    checklist (QA3 G1)."""
    if not bucket_line or "\n" not in bucket_line or not _several(bucket_line):
        return reply
    lines = [ln for ln in reply.split("\n") if not _GROUP_LINE.match(ln)]
    at = next((i for i, ln in enumerate(lines) if _TAIL.match(ln)), len(lines))
    block = bucket_line.strip().split("\n")
    lines[at:at] = ([""] if at and lines[at - 1].strip() else []) + block + [""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")


def replace_table(reply: str, table: str) -> str:
    """The reply's first markdown table becomes the tool's ready table (QA3 G2: change columns held plain
    numbers); with no table, it goes in after the first paragraph."""
    lines = reply.split("\n")
    start = next((i for i, ln in enumerate(lines) if _TABLE_ROW.match(ln)), None)
    block = table.strip().split("\n")
    if start is None:
        i = _first_content(lines) or 0
        end_par = next((j for j in range(i, len(lines)) if not lines[j].strip()), len(lines))
        lines[end_par:end_par] = [""] + block + [""]
    else:
        end = start
        while end < len(lines) and _TABLE_ROW.match(lines[end]):
            end += 1
        lines[start:end] = block
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_STAGE_WORDS = {"impression": "impressions", "click": "clicks", "matched": "matched",
                "contact": "contacted", "book": "booked", "show": "showed", "won": "won", "win": "won",
                "lead": "leads"}
_STAGE_RE = re.compile(r"\b(impressions?|clicks?|matched|contact(?:ed|s)?|book(?:ed|ings?)?|show(?:ed|s)?|won|wins?|"
                       r"leads?)\b", re.I)


def _stage_of(word: str) -> str:
    w = word.lower()
    for k, v in _STAGE_WORDS.items():
        if w.startswith(k):
            return v
    return w


_MATCHED = re.compile(r"\b(?:matched\s+leads?|leads?\s+matched(?:\s+in\s+birdy)?)\b", re.I)
# A sentence: a full stop only ends it before a space or the line's end, so "4.3%" stays in one piece.
_SENTENCE = re.compile(r"(?:[^.!?\n]|[.!?](?=\S))+[.!?]?")


def _label_stage(label) -> str:
    label = str(label or "")
    if "matched" in label.lower():
        return "matched"
    words = _STAGE_RE.findall(label)
    return _stage_of(words[0]) if words else label.lower()


def strip_wrong_leaks(reply: str, leak: dict | None) -> tuple[str, bool]:
    """Sentences calling a step other than the tool's `leak` a leak go (QA3 G2: matched -> booked was "a
    significant leak" while its rate rose). (reply, whether any went)."""
    if not leak:
        return reply, False
    want = (_label_stage(leak.get("from")), _label_stage(leak.get("to")))
    fell = str(leak.get("basis") or "the biggest fall").startswith("the biggest fall")
    dropped = False

    def keep(m: re.Match) -> str:
        nonlocal dropped
        sent = m.group(0)
        if "leak" not in sent.lower() or sent.lstrip().startswith("|"):
            return sent
        stages = [_stage_of(w) for w in _STAGE_RE.findall(_MATCHED.sub("matched", sent))]
        if len(stages) < 2:
            return sent
        if re.search(r"\b(no|not a|isn't a|wasn't a)\s+(?:\w+\s+)?leak", sent, re.I):
            return sent
        pair = tuple(stages[-2:])
        # When no step got worse, no step is a leak at all, the lowest one included.
        if fell and (pair == want or want[1] in stages and want[0] in stages):
            return sent
        dropped = True
        return ""

    text = _SENTENCE.sub(keep, reply)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]{2,}", " ", text)).strip(), dropped


def _funnel_parts(results: list[str]) -> tuple[str | None, dict | None, str | None]:
    """(table, leak, answer_line) from the last funnel result this run, else Nones."""
    for text in reversed(results):
        if '"leak_text"' not in (text or ""):
            continue
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            tables = field_values([text], "table")
            return (tables[-1] if tables else None), None, (field_values([text], "answer_line") or [None])[-1]
        if isinstance(parsed, dict):
            return parsed.get("table"), parsed.get("leak"), parsed.get("answer_line")
    return None, None, None


_PCT_CHANGE = re.compile(r"[+\-−]\s?\d+(?:\.\d+)?\s?%")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _says_date(reply: str, iso: str) -> bool:
    y, m, d = iso.split("-")
    mon, day = _MONTHS[int(m) - 1], str(int(d))
    low = reply.lower()
    sfx = r"(?:st|nd|rd|th)?"
    # "23 – Sun 29 Nov": a weekday may sit after the dash (QA5 A3's own format)
    to = r"\s*(?:[–—\-]|to|and|until|through|till)\s*(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s+)?"
    mo = mon.lower()
    return iso in reply or bool(re.search(
        rf"\b{day}{sfx}\s+{mo}|\b{mo}[a-z]*\.?\s+{day}{sfx}\b|"
        rf"\b{int(d):02d}/{int(m):02d}\b|\b{day}/{int(m)}\b|"
        # the start of a range: "22–28 Nov", "22nd to 28th November", "Nov 22–28" (its end is matched above)
        rf"\b{day}{sfx}{to}\d{{1,2}}{sfx}\s+{mo}|\b{mo}[a-z]*\.?\s+\d{{1,2}}{sfx}{to}{day}{sfx}\b", low))


def ensure_window_text(reply: str, window_text: str | None) -> str:
    """An answer that gives a % change states both windows: when the reply leaves a compared date out, the
    tool's window_text goes in under the first line (QA3 G8)."""
    if not window_text or not _PCT_CHANGE.search(_UI_BLOCK.sub("", reply or "")):
        return reply
    from ai.team import windows
    dates = [d.isoformat() for d in windows.days_in_text(window_text)]
    if not dates or all(_says_date(reply, d) for d in dates):
        return reply
    return insert_dates_line(reply, f"Dates: {window_text.rstrip('.')}.")


def insert_dates_line(reply: str, line: str) -> str:
    """The dates line on its own line (a paragraph of its own, QA5 A3: it was glued to "shows the following:"),
    under the first line; never between a colon lead-in and what it leads into, and a lead-in left with nothing
    after it loses its colon."""
    lines = (reply or "").split("\n")
    i = _first_content(lines) or 0
    if not lines or not lines[i].strip():
        return line
    if _TABLE_ROW.match(lines[i]):
        at = i
    elif lines[i].rstrip().endswith(":"):
        j = next((k for k in range(i + 1, len(lines)) if lines[k].strip()), None)
        if j is None:
            lines[i] = lines[i].rstrip()[:-1].rstrip() + "."
            at = i + 1
        else:
            at = next((k for k in range(j, len(lines)) if not lines[k].strip()), len(lines))
    else:
        at = i + 1
    block = [line]
    if at > 0 and lines[at - 1].strip():
        block = [""] + block
    if at < len(lines) and lines[at].strip():
        block = block + [""]
    lines[at:at] = block
    return "\n".join(lines)


# ── QA4 G7: any tool's ready table / counted_line goes in, not just the funnel's ──

def ready_table(results: list[str]) -> str | None:
    """The last markdown `table` a tool returned this run (funnel, budget pacing, top ads, call totals, ...)."""
    tables = [t for t in field_values(results, "table") if t.lstrip().startswith("|") and "\n" in t]
    return tables[-1] if tables else None


_LEFT_OUT_DENIAL = re.compile(r"[^.!?\n]*\b(?:no (?:clients?|one) (?:was|were) (?:left out|missed|excluded)|"
                              r"(?:none|no clients?) (?:left out|missed|excluded)|(?:data|results?|list) "
                              r"(?:was|were|is|got) (?:truncated|cut off)|truncated)\b[^.!?\n]*[.!?]?", re.I)


def ensure_counted_line(reply: str, counted_line: str | None) -> str:
    """The call totals' ready `counted_line` (what was counted and who wasn't, QA4 G7 / D9) is in the answer,
    word for word, after its first paragraph; sentences denying anyone was left out, or blaming truncated data,
    go when the line names clients not counted."""
    if not counted_line:
        return reply
    text = reply
    if re.search(r"not counted", counted_line, re.I):
        text = _LEFT_OUT_DENIAL.sub("", text)
        text = re.sub(r"[ \t]{2,}", " ", text)
    if counted_line.strip() in text:
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    lines = text.split("\n")
    i = _first_content(lines) or 0
    end_par = next((j for j in range(i, len(lines)) if not lines[j].strip()), len(lines))
    lines[end_par:end_par] = ["", counted_line.strip()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# ── QA4 G1: every answer that quotes windowed figures states its dates ───────

_QUOTED_FIGURE = re.compile(r"[£$€]\s?\d|\d\s?%|\b\d[\d,]*\s+(?:leads?|calls?|clicks?|bookings?|booked|wins?|sales|"
                            r"impressions|results|conversions|ads?|clients?)\b", re.I)


def _window_lines(results: list[str]) -> list[tuple[str, list[str]]]:
    """[(text for the Dates line, the ISO dates it covers)] for every distinct window this run's tools served."""
    from ai.team import windows
    out, seen = [], set()
    for text in results:
        wins = windows.result_windows(text)
        if not wins:
            day = windows.snapshot_day(text)
            if day and ("live", day) not in seen:
                seen.add(("live", day))
                out.append((f"read live on {windows.long(day, day)}", [day.isoformat()]))
            continue
        isos = [d.isoformat() for w in wins for d in w]
        key = tuple(isos)
        if key in seen:
            continue
        seen.add(key)
        given = field_values([text], "window_text")
        shown = given[-1] if given else " against ".join(windows.long(*w) for w in wins)
        out.append((shown, sorted(set(isos))))
    return out


def ensure_dates(reply: str, results: list[str]) -> str:
    """A reply quoting figures from a tool that served a window, without saying that window's dates, gets a
    "Dates: …" line under its first line (QA4 G1: a 2-client spend answer and a health check had no dates). One
    line, for every window it leaves out, at most three."""
    body = _UI_BLOCK.sub("", reply or "")
    if not _QUOTED_FIGURE.search(body) or re.search(r"(?im)^\s*\**dates?\**\s*:", body):
        return reply
    missing = [shown for shown, isos in _window_lines(results) if not all(_says_date(body, d) for d in isos)]
    if not missing:
        return reply
    return insert_dates_line(reply, f"Dates: {'; '.join(dict.fromkeys(missing[:3])).rstrip('.')}.")


# ── QA4 G3: an off-topic part of the question is answered, not skipped ───────

OFF_TOPICS = (
    ("weather", re.compile(r"\b(weather|forecast|raining|rainy|sunny|snowing|temperature (?:outside|today|tomorrow)|"
                           r"(?:will it|is it|going to|gonna) (?:be )?(?:rain|snow)\w*)\b", re.I)),
    ("news", re.compile(r"\b(?:the|today'?s|latest|world|political|breaking|in the)\s+news\b|\bheadlines\b", re.I)),
    ("sport", re.compile(r"\b(football|soccer|premier league|champions league|world cup|nba|nfl|cricket|tennis|"
                         r"formula (?:1|one)|f1 race|who won the (?:match|game|race|league|cup)|(?:match|game) score)\b",
                         re.I)),
    ("general knowledge", re.compile(r"\b(capital of|population of|who (?:is|was) the (?:president|prime minister|"
                                     r"king|queen)|stock price|share price|bitcoin|exchange rate|tell me a joke|"
                                     r"recipe for|how tall is|meaning of life)\b", re.I)),
)
_ADDRESSED = re.compile(r"outside what I can see|can'?t see|cannot see|don'?t have (?:access|data|a tool)|"
                        r"can'?t (?:check|tell|help with|look up)|no (?:access|data|tool) (?:to|for|on)|"
                        r"not something I can", re.I)
OFF_TOPIC_NOTE = "On the {topic}: that part's outside what I can see."
# A sentence that also ends at a full stop inside bold ("**Aura is fine.** I can't …" is two).
_SENTENCE_MD = re.compile(r"(?:[^.!?\n]|[.!?](?!\**(?:\s|$)))+[.!?]?\**[ \t]*")


def off_topic_parts(message: str | None) -> list[tuple[str, re.Pattern]]:
    text = (message or "").strip()
    if not text or text.startswith("["):
        return []
    return [(topic, pat) for topic, pat in OFF_TOPICS if pat.search(text)]


_ON_TOPIC = re.compile(r"\b(ads?|campaigns?|spend|spent|leads?|cpl|calls?|clients?|bookings?|booked|budget|"
                       r"meta|facebook|crm|pipeline|funnel|revenue|sales coach|guru|alerts?|reports?)\b", re.I)


def only_off_topic(question: str | None) -> bool:
    """An ask that is only an off-topic question (no ads, leads, calls or clients in it)."""
    q = question or ""
    return bool(off_topic_parts(q)) and not _ON_TOPIC.search(q)


def ensure_off_topic_note(reply: str, message: str | None) -> str:
    """Each clearly off-topic part of the owner's question (weather, news, sport, general knowledge) the reply
    doesn't touch gets one line saying it's outside what Birdy can see, before the checklist (QA4 G3)."""
    notes = []
    for topic, pat in off_topic_parts(message):
        note = OFF_TOPIC_NOTE.format(topic=topic)
        if note in (reply or ""):
            continue
        # The model's own wording ("I don't have access to real-time weather data") becomes the fixed line, in
        # every agent (QA5 A10).
        swapped = [False]

        def swap(m: re.Match) -> str:
            sent = m.group(0)
            if not _ADDRESSED.search(sent) or not (pat.search(sent) or topic.split()[0] in sent.lower()):
                return sent
            if swapped[0]:
                return ""
            swapped[0] = True
            return note + (" " if sent.endswith((" ", "\t")) else "")
        reply = _SENTENCE_MD.sub(swap, reply or "")
        if swapped[0] or pat.search(reply or ""):
            continue
        notes.append(note)
    reply = re.sub(r"[ \t]{2,}", " ", reply or "").strip()
    if not notes:
        return reply
    reply = strip_empty_headings(reply)
    lines = reply.rstrip().split("\n")
    at = next((i for i, ln in enumerate(lines) if _TAIL.match(ln)), len(lines))
    # Never under a heading of its own (QA5 A5: an empty "Summary" heading sat above it): before that heading.
    back = at
    while back > 0 and not lines[back - 1].strip():
        back -= 1
    if back > 0 and _is_heading(lines[back - 1]) and not _TAIL.match(lines[back - 1]):
        at = back - 1
    lines[at:at] = ([""] if at and lines[at - 1].strip() else []) + [" ".join(notes), ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_SCALE_WORDS = re.compile(r"\b(scal(?:e|ing)|increase (?:the |its )?budget|raise (?:the |its )?budget|put more (?:money|spend))\b",
                          re.I)


def _bucket_ads(results: list[str], label: str) -> set[str]:
    names = set()
    for text in results:
        if '"bucket_lists"' not in (text or ""):
            continue
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            continue
        for ad in ((parsed.get("bucket_lists") or {}).get(label) or {}).get("ads") or []:
            name = str(ad).split(" · ")[0].strip()
            if len(name) >= 4:
                names.add(name)
    return names


def strip_early_scale(reply: str, results: list[str]) -> str:
    """A sentence telling the owner to scale an ad the tool put under Too early goes (QA4 G6: "scale" on an ad
    with £15.21 and 3 leads). The bucket line still names it, under Too early."""
    early = _bucket_ads(results, "Too early") - _bucket_ads(results, "Scale")
    if not early:
        return reply

    def keep(m: re.Match) -> str:
        sent = m.group(0)
        if _GROUP_LINE.match(sent) or not _SCALE_WORDS.search(sent):
            return sent
        low = sent.lower()
        return "" if any(n.lower() in low for n in early) else sent

    text = _SENTENCE_ANY.sub(keep, reply)
    text = re.sub(r"(?m)^[ \t]*(?:[-*•☐]|\d+\.)[ \t]*(?:\w+[ \t]*·)?[ \t]*$\n?", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip() or reply


# ── QA5: duplicates, number formats, verdicts, moved windows, ready lines ──

def _parsed(results: list[str]):
    for text in results or []:
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            yield parsed


def _after_first_paragraph(reply: str, line: str) -> str:
    lines = (reply or "").split("\n")
    i = _first_content(lines) or 0
    end_par = next((j for j in range(i, len(lines)) if not lines[j].strip()), len(lines))
    lines[end_par:end_par] = ["", line.strip(), ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def ensure_ready_line(reply: str, line: str | None, drop: re.Pattern | None = None) -> str:
    """A tool's ready line is in the answer word for word, after its first paragraph; sentences `drop` matches
    (the model's own, vaguer or muddled version of it) go first."""
    if not line:
        return reply
    text = reply
    if drop is not None:
        text = _SENTENCE_ANY.sub(lambda m: "" if drop.search(m.group(0)) and line.strip() not in m.group(0)
                                 else m.group(0), text)
        text = re.sub(r"[ \t]{2,}", " ", re.sub(r"(?m)^[ \t]*(?:[-*•][ \t]*)?$\n?", "", text))
    if line.strip() in text:
        return re.sub(r"\n{3,}", "\n\n", text).strip()
    return _after_first_paragraph(text.strip(), line)


# A5: model lines that repeat a swapped-in table's rows
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_CELL_FIGURE = re.compile(r"[£$€]\s?\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?%")


def _table_rows(table: str) -> list[tuple[list[str], list[str]]]:
    """[(name parts, money / percent figures)] for each data row of a markdown table."""
    rows = []
    for ln in (table or "").split("\n")[2:]:
        if not _TABLE_ROW.match(ln):
            continue
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        names = [c for c in cells if re.search(r"[A-Za-z]{2}", c) and not _CELL_FIGURE.fullmatch(c)
                 and c.lower() not in ("stopped", "new", "n/a", "—")]
        figs = [f for c in cells for f in _CELL_FIGURE.findall(c)]
        if names:
            rows.append((names[0].split(" · "), figs))
    return rows


def dedupe_table_rows(reply: str, table: str | None) -> str:
    """After a ready table goes in, the model's own lines listing the same rows go (QA5 A5: the top 5 ads were
    listed again as plain lines under the table). The first line, bucket lines and the checklist stay."""
    if not table:
        return reply
    rows = _table_rows(table)
    if not rows:
        return reply
    lines = reply.split("\n")
    first = _first_content(lines)
    out = []
    for i, ln in enumerate(lines):
        if (i == first or not ln.strip() or _TABLE_ROW.match(ln) or _GROUP_LINE.match(ln) or _TAIL.match(ln)
                or ln.lstrip().startswith(("**", "#"))):
            out.append(ln)
            continue
        low = ln.lower()
        dup = False
        for parts, figs in rows:
            named = parts[0].lower() in low if len(parts[0]) >= 3 else all(p.lower() in low for p in parts)
            hits = sum(1 for f in figs if f in ln)
            if named and ((_LIST_ITEM.match(ln) and hits >= 1) or hits >= 2):
                dup = True
                break
        if not dup:
            out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


_BUCKET_PAIR = re.compile(r"([A-Za-z][A-Za-z ]*?)\s*·\s*(\d+)")


def dedupe_bucket_line(reply: str, bucket_line: str | None) -> str:
    """The bucket counts once (QA5 A5: budget pacing's line came twice, as chips and as text): model lines
    restating two or more of the bucket line's counts go, except the bucket line itself and the first line."""
    if not bucket_line:
        return reply
    pairs = [(lab.strip(), n) for lab, n in _BUCKET_PAIR.findall(bucket_line) if lab.strip()]
    if len(pairs) < 2:
        return reply
    exact = {ln.strip() for ln in bucket_line.split("\n") if ln.strip()}
    lines = reply.split("\n")
    first = _first_content(lines)
    out = []
    for i, ln in enumerate(lines):
        s = ln.strip()
        if i == first or not s or s in exact or _TABLE_ROW.match(ln) or _TAIL.match(ln):
            out.append(ln)
            continue
        plain = re.sub(r"[*_`]", "", s)
        hits = 0
        for lab, n in pairs:
            word = re.escape(lab.split()[0].lower() if lab.lower() != "no budget" else "no budget")
            if re.search(rf"\b{word}\w*\W{{0,6}}{n}\b|\b{n}\b[^.\n]{{0,30}}\b{word}", plain, re.I):
                hits += 1
        if hits >= 2 and plain not in exact:
            continue
        out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# A6: whole percents, money deltas as percents, "stopped"
_SIGNED_DEC_PCT = re.compile(r"(?<![\w.])([+\-−])\s?(\d+)\.(\d+)\s?%")


def _outside_ui(text: str, fn) -> str:
    out, last = [], 0
    for m in _UI_BLOCK.finditer(text or ""):
        out.append(fn(text[last:m.start()]))
        out.append(m.group(0))
        last = m.end()
    out.append(fn((text or "")[last:]))
    return "".join(out)


def round_change_pcts(reply: str) -> str:
    """A change is a whole percent (QA5 A6: a table showed "+229.84%"): '+229.84%' -> '+230%'."""
    def one(m: re.Match) -> str:
        v = int(float(f"{m.group(2)}.{m.group(3)}") + 0.5)
        return "0%" if v == 0 else f"{'-' if m.group(1) in '-−' else '+'}{v}%"
    return _outside_ui(reply, lambda t: _SIGNED_DEC_PCT.sub(one, t))


_SIGNED_MONEY = re.compile(r"(?<![\w.])([+\-−])\s?([£$€])?\s?(\d[\d,]*\.\d{1,2})(?:\s?(GBP|USD|EUR|AUD|CAD|NZD)\b)?")


def _delta_texts(results: list[str]) -> dict:
    """{abs(delta) rounded to 2: its change as a percent text} from compare results' change entries."""
    found: dict = {}

    def walk(o):
        if isinstance(o, dict):
            d, t = o.get("delta"), o.get("text")
            if isinstance(d, (int, float)) and isinstance(t, str) and re.fullmatch(r"[+\-]\d+%|stopped|new", t):
                found.setdefault(round(abs(d), 2), t)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for parsed in _parsed(results):
        walk(parsed)
    return found


def money_deltas_to_pct(reply: str, results: list[str]) -> str:
    """A change quoted as a money delta ("spend change +341.88 GBP") becomes the tool's percent for it (QA5 A6)."""
    deltas = _delta_texts(results)
    if not deltas:
        return reply

    def one(m: re.Match) -> str:
        if not (m.group(2) or m.group(4)):
            return m.group(0)
        v = round(float(m.group(3).replace(",", "")), 2)
        return deltas.get(v, m.group(0))
    return _outside_ui(reply, lambda t: _SIGNED_MONEY.sub(one, t))


_MINUS_100 = re.compile(r"[\-−]100(?:\.0+)?\s?%(?:\s*\((?:no (?:calls?|spend|leads?))\))?")


def stopped_for_minus_100(reply: str) -> str:
    """'-100%' in a table cell, or '-100% (no calls)' anywhere, says "stopped" (QA5 A6, the A2 rule)."""
    def line(ln: str) -> str:
        if _TABLE_ROW.match(ln):
            return re.sub(rf"(\|\s*){_MINUS_100.pattern}(\s*\|)", r"\1stopped\2", ln)
        return re.sub(r"[\-−]100(?:\.0+)?\s?%\s*\(no (?:calls?|spend)\)", "stopped", ln)
    return _outside_ui(reply, lambda t: "\n".join(line(x) for x in t.split("\n")))


# A8: kill / scale sections from the tool's buckets; no praise against falling numbers
def _bucket_pairs(results: list[str]) -> dict:
    """{bucket label: [(ad, client)]} from the last get_ad_changes result this run."""
    out: dict = {}
    for parsed in _parsed(results):
        lists = parsed.get("bucket_lists")
        if isinstance(lists, dict):
            out = {label: [tuple((str(a).split(" · ", 1) + [""])[:2]) for a in (v or {}).get("ads") or []]
                   for label, v in lists.items()}
    return out


def _mentions_ad(text: str, ad: tuple) -> bool:
    low = text.lower()
    name, client = ad[0].strip().lower(), ad[1].strip().lower()
    if not name or name not in low:
        return False
    return len(name) >= 8 or (bool(client) and client in low)


_KILL_WORDS = re.compile(r"\b(kill|pause|turn(?:ing)? off|switch(?:ing)? off|cut)\b", re.I)
_SECTION_HEAD = re.compile(r"^\s*(?:#{1,6}\s*|\*\*)?[^|☐]{0,40}?\b(kill|pause|scale)\w*\b[^|]{0,30}?(?:\*\*)?:?\s*$", re.I)


def strip_wrong_bucket_ads(reply: str, results: list[str]) -> str:
    """A kill (or scale) the reply names that the tool put in another bucket goes (QA5 A8: "Sculpt & Glow 4X4",
    25 leads at a CPL under target, sat under Kill): a Kill or Scale section lists only that bucket's ads, and a
    sentence telling the owner to kill or pause an ad only stands for an ad in Kill."""
    buckets = _bucket_pairs(results)
    if not buckets:
        return reply
    every = [a for ads in buckets.values() for a in ads]
    kill, scale = buckets.get("Kill") or [], buckets.get("Scale") or []

    def wrong(text: str, allowed: list) -> bool:
        named = [a for a in every if _mentions_ad(text, a)]
        return bool(named) and not any(a in allowed for a in named)

    out, section = [], None
    for ln in reply.split("\n"):
        s = ln.strip()
        if _GROUP_LINE.match(ln) or _TAIL.match(ln):
            section = None
            out.append(ln)
            continue
        head = _SECTION_HEAD.match(ln) if s and not _TABLE_ROW.match(ln) else None
        if head:
            section = kill if head.group(1).lower() in ("kill", "pause") else scale
            out.append(ln)
            continue
        if not s:
            out.append(ln)
            continue
        if section is not None and (_LIST_ITEM.match(ln) or _TABLE_ROW.match(ln)):
            if not re.match(r"^\s*\|[\s\-:|]+\|\s*$", ln) and wrong(ln, section):
                continue
            out.append(ln)
            continue
        if not _TABLE_ROW.match(ln):
            section = None
        if _TABLE_ROW.match(ln):
            if re.search(r"\|\s*kill\s*\|", ln, re.I) and wrong(ln, kill):
                continue
            out.append(ln)
            continue
        ln = _SENTENCE_ANY.sub(lambda m: "" if _KILL_WORDS.search(m.group(0)) and wrong(m.group(0), kill)
                               else m.group(0), ln)
        if ln.strip() and not re.fullmatch(r"\s*(?:[-*•]|\d+[.)])?\s*", ln):
            out.append(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() or reply


_PRAISE = re.compile(r"\b(efficient(?:ly)?|efficiency|strong(?:ly)?|healthy|solid)\b", re.I)
BAD_CHANGE_PCT = 30


def _change_pct(ch: dict, *keys) -> float | None:
    for k in keys:
        v = ch.get(k)
        if isinstance(v, (int, float)):
            return float(v)
        if isinstance(v, dict) and isinstance(v.get("pct_change"), (int, float)):
            return float(v["pct_change"])
    return None


def _row_name(o: dict) -> str | None:
    for k in ("name", "client_group_name", "client"):
        v = o.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict) and isinstance(v.get("name"), str):
            return v["name"].strip()
    return None


def falling_clients(results: list[str]) -> dict:
    """{client: (leads %, cpl %)} for each client a tool's change shows with leads down or CPL up by more than
    BAD_CHANGE_PCT."""
    out: dict = {}

    def walk(o):
        if isinstance(o, dict):
            ch = o.get("change") if isinstance(o.get("change"), dict) else o.get("changes")
            name = _row_name(o)
            if isinstance(ch, dict) and name:
                leads = _change_pct(ch, "leads_pct", "total_leads", "results", "leads")
                cpl = _change_pct(ch, "cpl_pct", "cpl", "cost_per_result")
                if (leads is not None and leads < -BAD_CHANGE_PCT) or (cpl is not None and cpl > BAD_CHANGE_PCT):
                    out.setdefault(name, (leads, cpl))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for parsed in _parsed(results):
        walk(parsed)
    return out


def _named_rows(results: list[str]) -> set:
    names = set()

    def walk(o):
        if isinstance(o, dict):
            if isinstance(o.get("change") or o.get("changes"), dict) and _row_name(o):
                names.add(_row_name(o))
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    for parsed in _parsed(results):
        walk(parsed)
    return names


def neutral_verdicts(reply: str, results: list[str]) -> str:
    """"Efficient", "strong" or "healthy" about a client whose leads fell or CPL rose by more than 30% (QA5 A8:
    Aura's spend was "efficient" at leads -51.7%, CPL +81.8%) becomes the plain change: "Aura: leads -52%,
    CPL +82%."."""
    bad = falling_clients(results)
    if not bad or not _PRAISE.search(reply or ""):
        return reply
    only = next(iter(bad)) if len(bad) == 1 else None
    one_client = len(_named_rows(results)) == 1

    def pct(v):
        return "n/a" if v is None else f"{v:+.0f}%"

    def one(m: re.Match) -> str:
        sent = m.group(0)
        if not _PRAISE.search(sent) or sent.lstrip().startswith("|") or _GROUP_LINE.match(sent):
            return sent
        who = next((n for n in bad if n.lower() in sent.lower()), None)
        if who is None and only and (only.split()[0].lower() in sent.lower() or one_client):
            who = only      # a one-client answer's "the spend was efficient" is about that client
        if who is None:
            return sent
        leads, cpl = bad[who]
        plain = f"{who}: leads {pct(leads)}, CPL {pct(cpl)}."
        if plain in reply:
            return ""
        lead = re.match(r"^\s*(?:[-*•]\s+|\*\*)?", sent).group(0)
        return (lead if lead.strip() in ("-", "*", "•") else "") + plain + (" " if sent.endswith(" ") else "")
    return re.sub(r"[ \t]{2,}", " ", _SENTENCE_MD.sub(one, reply)).strip()


# A4: moved windows are explained
_LAST_N_PAIR = re.compile(r"(?:the\s+)?(?:last|past|previous)\s+(\d+)\s+days?\s+(?:compared\s+(?:to|with)|vs\.?|versus|"
                          r"against)\s+(?:the\s+)?(?:last|past|previous)\s+(\d+)\s+days?", re.I)


def ensure_moved_note(reply: str, results: list[str]) -> str:
    """When the tool moved two overlapping windows apart (windows_moved), its note is in the answer and a lead-in
    still comparing "the last 14 days to the last 7 days" names the dates really compared (QA5 A4)."""
    moved = None
    for parsed in _parsed(results):
        if parsed.get("windows_moved") and parsed.get("note"):
            moved = parsed
    if not moved:
        return reply
    a, b = moved.get("label_a"), moved.get("label_b")
    if a and b:
        reply = _LAST_N_PAIR.sub(f"{b} compared with {a}", reply)
    note = str(moved["note"]).split(". ")[0].rstrip(".") + "."
    if note in reply:
        return reply
    return _after_first_paragraph(reply, note)


# A2: today so far
_PARTIAL_SAID = re.compile(r"so far|isn'?t (?:over|complete|finished)|not (?:over|complete|finished)|still filling|"
                           r"partial day|until \d{1,2}:\d{2}", re.I)


def ensure_partial_day(reply: str, results: list[str]) -> str:
    """A reply quoting figures from a window that runs to today says today isn't over (QA5 A2)."""
    notes = field_values(results, "partial_day")
    if not notes or _PARTIAL_SAID.search(reply or "") or not _QUOTED_FIGURE.search(_UI_BLOCK.sub("", reply or "")):
        return reply
    note = notes[-1].strip().rstrip(".")
    return insert_dates_line(reply, note[0].upper() + note[1:] + ".")


# A9: speed to lead
_SPEED_TOPIC = re.compile(r"speed[ -]to[ -]lead|first call|time to (?:call|first)|how (?:fast|quickly)|p90|"
                          r"within (?:the )?target", re.I)


def speed_table_for(results: list[str], question: str | None, reply: str) -> str | None:
    tables = [t for t in field_values(results, "speed_table") if t.lstrip().startswith("|")]
    if not tables or not (_SPEED_TOPIC.search(question or "") or _SPEED_TOPIC.search(reply or "")):
        return None
    return tables[-1]


def swap_speed_table(reply: str, table: str) -> str:
    """The speed-to-lead table (Client | Leads | Called | Not called | % within target | Median | p90) in place of
    the model's speed table, or after the first paragraph (QA5 A9)."""
    lines = reply.split("\n")
    start = next((i for i, ln in enumerate(lines) if _TABLE_ROW.match(ln)
                  and re.search(r"median|within|speed|p90|called", ln, re.I)), None)
    if start is None:
        return dedupe_table_rows(_after_first_paragraph(reply, table), table)
    end = start
    while end < len(lines) and _TABLE_ROW.match(lines[end]):
        end += 1
    lines[start:end] = table.strip().split("\n")
    return dedupe_table_rows(re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip(), table)


# A13 / A12: their muddled versions
_OBJECTION_COUNT = re.compile(r"\b\d+\s+(?:out\s+)?of\s+(?:the\s+)?\d+\s+(?:recorded\s+|analy[sz]ed\s+)?calls\b|"
                              r"\bobjections?\b[^.\n]*\(\d+\)", re.I)
_VAGUE_META = re.compile(r"\b(?:some|a few|several|certain|multiple|\d+)\s+clients?\b[^.\n]{0,40}\b(?:meta\s+)?"
                         r"(?:token|connection|access|permission)s?\b|\b(?:lost|no) permission\b|\btoken (?:issue|problem|error)s?\b",
                         re.I)


def _strip_dangling_colon(reply: str) -> str:
    return re.sub(r"[ \t]*:[ \t]*$", ".", reply.rstrip()) if reply.rstrip().endswith(":") else reply


def polish(reply: str, *, results: list[str], agency_chat: bool, question: str | None = None,
           card_shown: bool = False) -> str:
    reply = strip_example_lines(reply)
    reply = normalize_ids(reply)
    had_id = bool(re.search(_ID, reply or ""))
    reply = strip_internal_ids(reply, proposal_names(results))
    reply = windows_mod().humanize_dates(reply)
    if agency_chat:
        reply = strip_agency_chat_redirect(reply)
    _, leak, funnel_answer = _funnel_parts(results)
    table = ready_table(results)
    if table:
        reply = replace_table(reply, table)
        reply = dedupe_table_rows(reply, table)
    speed = speed_table_for(results, question, reply)
    if speed:
        reply = swap_speed_table(reply, speed)
    if leak:
        reply, dropped = strip_wrong_leaks(reply, leak)
        if dropped and funnel_answer and funnel_answer not in reply:
            reply = f"{funnel_answer}\n\n{reply}".strip()
    answers = field_values(results, "answer_line")
    if answers:
        reply = ensure_answer_line(reply, answers[-1])
    reply = strip_early_scale(reply, results)
    reply = strip_wrong_bucket_ads(reply, results)
    reply = neutral_verdicts(reply, results)
    lines = real_bucket_lines(results)
    if lines:
        reply = dedupe_bucket_line(reply, lines[-1])
        reply = ensure_groups(reply, lines[-1])
        reply = ensure_overview_shape(reply, lines[-1])
    counted = field_values(results, "counted_line")
    if counted:
        reply = ensure_counted_line(reply, counted[-1])
    objections = field_values(results, "objection_line")
    if objections:
        reply = ensure_ready_line(reply, objections[-1], _OBJECTION_COUNT)
    access = field_values(results, "meta_access_line")
    if access:
        reply = ensure_ready_line(reply, access[-1], _VAGUE_META)
    reply = ensure_moved_note(reply, results)
    windows = field_values(results, "window_text")
    if windows:
        reply = ensure_window_text(reply, windows[-1])
    reply = ensure_dates(reply, results)
    reply = ensure_partial_day(reply, results)
    reply = money_deltas_to_pct(reply, results)
    reply = round_change_pcts(reply)
    reply = stopped_for_minus_100(reply)
    reply = strip_empty_headings(reply)
    if question is not None:
        reply = ensure_off_topic_note(reply, question)
    reply = ensure_id_note(reply, question, had_id, card_shown)
    reply = strip_empty_headings(reply)
    reply = _strip_dangling_colon(reply)
    return re.sub(r"\n{3,}", "\n\n", reply).strip() or reply


def windows_mod():
    from ai.team import windows
    return windows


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
    # Only the ungrounded sentences go, silently (QA3 G10: "I couldn't check call counts in this reply; ask
    # again and I'll read them" confused the owner on a follow-up).
    return re.sub(r"\n{3,}", "\n\n", text).strip() or reply


def _complaint(question: str) -> bool:
    from ai.team.delegation import is_complaint_question
    return is_complaint_question(question)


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


# ── QA4 G11: "top N ads by X" is answered from the ranked-ads tool ───────────

TOP_ADS_TOOL = "get_top_ads"
_RANKED_ADS_Q = re.compile(
    r"\b(?:top|best|worst|biggest|highest|lowest|bottom)\s+(?:\d+\s+|five\s+|ten\s+|three\s+)?(?:\w+\s+){0,2}?ads?\b"
    r"|\bads?\s+(?:ranked|sorted|ordered)\b|\brank(?:ing)?\s+(?:the\s+|my\s+|all\s+)?ads\b"
    r"|\b(?:which|what)\s+ads?\s+(?:spent|got|had|brought)\s+(?:the\s+)?(?:most|least|highest|lowest)\b", re.I)
_RANKED_LIST = re.compile(r"(?m)^\s*(?:\d+[.)]|\|\s*\d+\s*\|)")
RANKED_ADS_TEXT = ("\n\n[RUNTIME NOTE: This asks for ads ranked by a metric. Answer it from get_top_ads (every ad "
                   "across the clients, sorted by that metric, with its window), never from get_ad_changes, whose "
                   "lists hold only the kill / scale buckets.]")


def asks_ranked_ads(message: str | None) -> bool:
    return bool(_RANKED_ADS_Q.search(message or ""))


def lists_ranked_ads(reply: str) -> bool:
    """A reply that ranks ads: three or more numbered (or ranked table) rows, about ads and a metric."""
    body = _UI_BLOCK.sub("", reply or "")
    return (len(_RANKED_LIST.findall(body)) >= 3 and bool(re.search(r"\bads?\b", body, re.I))
            and bool(re.search(r"\b(spend|spent|leads?|cpl|cost per lead|ctr|clicks)\b", body, re.I)))


# ── QA5 A2: "this week (including today)" is Monday to today, worked out by the server ──

_THIS_WEEK = re.compile(r"\bthis\s+week\b|\bweek\s+to\s+date\b|\bso\s+far\s+this\s+week\b", re.I)
_OTHER_WEEK = re.compile(r"\b(?:last|previous|past)\s+week\b|\bthis\s+week\s+(?:vs\.?|versus|against|compared)", re.I)
# What the model passes for "this week" instead (QA5 A2: today's £22.52 was called this week's spend).
_THIS_WEEK_WRONG = (None, "", "today", "yesterday", "last_7d", "this_week_mon_today", "week_to_date")
THIS_WEEK_TEXT = ("\n\n[RUNTIME NOTE: \"This week\" is Monday to today so far: call the tools with "
                  "preset='this_week' (the server works out the dates and says today isn't over), never 'today' or "
                  "'last_7d'. State the dates and that today is still filling in.]")


def asks_this_week(message: str | None) -> bool:
    return bool(_THIS_WEEK.search(message or "")) and not _OTHER_WEEK.search(message or "")


def pin_this_week(message: str | None, args: dict, props: dict | None) -> bool:
    """For a "this week" question, a tool that takes a `preset` runs on this_week (Monday to today), whatever the
    model passed (QA5 A2). True when the args were changed."""
    if not asks_this_week(message) or not isinstance(args, dict) or "preset" not in (props or {}):
        return False
    enum = (props.get("preset") or {}).get("enum")
    if enum and "this_week" not in enum:
        return False
    if args.get("preset") not in _THIS_WEEK_WRONG or args.get("start_date") or args.get("end_date"):
        return False
    args["preset"] = "this_week"
    return True


# ── QA5 A7: a funnel question is answered from the funnel tool ───────────────

FUNNEL_TOOL = "funnel"
_FUNNEL_Q = re.compile(r"\bfunnel\b|\bfrom\s+leads?\s+to\s+(?:booked|won|sales?|close)", re.I)
_STAGE_LINE = re.compile(r"(?im)^[\s>*\-•|#\d.)]*\**\s*(?:total\s+|live\s+|new\s+)?(?:leads?|impressions|clicks|"
                         r"engaged(?:\s*\([^)]*\))?|contacted|called|booked|showed|show[ -]ups?|won|closed|sales)\**\s*"
                         r"[:|–\-]\s*\**\s*[£$€]?\d")
FUNNEL_TEXT = ("\n\n[RUNTIME NOTE: This asks for a funnel. Answer it from the funnel tool (every stage from the same "
               "leads and window, with its dates), never from get_tag_rollup_by_campaign, whose tag counts are not "
               "funnel stages.]")


def asks_funnel(message: str | None) -> bool:
    return bool(_FUNNEL_Q.search(message or ""))


def lists_funnel_stages(reply: str) -> bool:
    return len(_STAGE_LINE.findall(_UI_BLOCK.sub("", reply or ""))) >= 3


# ── QA4 G10: a complaint question asked straight to Sales Coach reads the calls first ──

CALL_CONTENT_TOOLS = ("get_objection_patterns", "get_call_transcripts", "get_call_analyses")


def check(reply: str, *, results: list[str], tools_used: list[str], steps: list[dict], agent: str,
          has_targets_tool: bool, question: str | None = None, offered=None) -> list[str]:
    """Problems with this reply, each as an instruction for one more pass; [] when it can stand."""
    problems = []
    offered = set(offered or ())
    if TOP_ADS_TOOL in offered and TOP_ADS_TOOL not in tools_used and (
            asks_ranked_ads(question) or lists_ranked_ads(reply)):
        problems.append(
            "This ranks ads by a metric, but get_top_ads did not run in this reply. Call get_top_ads (the metric "
            "asked, the window, every client) and answer from its result: get_ad_changes only lists the kill / "
            "scale buckets, so its ads are not the top ads.")
    if FUNNEL_TOOL in offered and FUNNEL_TOOL not in tools_used and (
            asks_funnel(question) or (lists_funnel_stages(reply) and "get_tag_rollup_by_campaign" in tools_used)):
        problems.append(
            "This is a funnel, but the funnel tool did not run in this reply. Call funnel (the client, the window "
            "asked, e.g. preset mtd for 'this month') and answer from its stages, table and dates: tag counts from "
            "get_tag_rollup_by_campaign are not funnel stages (Live Leads 1,841 above Total Leads 237 can't be a "
            "funnel).")
    if agent == "sales_coach" and question and _complaint(question) and (offered & set(CALL_CONTENT_TOOLS)) \
            and not any(t in tools_used for t in CALL_CONTENT_TOOLS):
        problems.append(
            "This asks what people say or complain about on the calls. Before answering, read the free cached call "
            "content: get_objection_patterns for this client and period, then get_call_transcripts or "
            "get_call_analyses. Quote what they show and say what they can't; name a cause only when the calls show "
            "it, and only then offer a paid analysis with its confirm form.")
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


_FIGURE = re.compile(r"[£$€]?\d[\d,]*(?:\.\d+)?%?")


def uses_findings(reply: str, answer: str) -> bool:
    """Whether the reply already carries an asked agent's findings: two or more of its figures (counts,
    percents, money; not years or dates) are in the reply (QA3 G9: "Birdy found: …" repeated the answer)."""
    def figures(text):
        text = re.sub(r"\d{4}-\d{2}-\d{2}", " ", text or "")
        return {f.strip(",").replace(",", "") for f in _FIGURE.findall(text)
                if not re.fullmatch(r"(?:19|20)\d\d", f.strip(",")) and len(f.strip(",%£$€")) >= 1}
    mine, theirs = figures(reply), figures(answer)
    theirs = {f for f in theirs if f.strip("%£$€") not in {"0", "1", "2"}}
    if theirs:
        return len(mine & theirs) >= min(2, len(theirs))
    # No figures to match on: the same words (most of the finding's words are already in the reply).
    words = lambda t: set(re.findall(r"[a-z']{4,}", (t or "").lower()))  # noqa: E731
    found = words(finding_text(answer))
    return len(found) >= 4 and len(found & words(reply)) >= 0.6 * len(found)


def finding_text(answer: str, summary: str = "", limit: int = 400) -> str:
    """The first whole sentences of an asked agent's answer, at most `limit` characters, never cut mid-sentence
    and never ending on a lead-in ("Here are the key findings:") (QA3 G9)."""
    text = _UI_BLOCK.sub("", answer or "").strip() or (summary or "").strip()
    text = re.sub(r"\s+", " ", re.sub(r"(?m)^\s*(?:[#>|\-*•]+|\d+\.)\s*", "", text))
    sentences = re.findall(r"(?:[^.!?:]|[.!?:](?=\S))+[.!?:]?", text)
    out = []
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if sent.endswith(":"):
            break                       # a lead-in to a list we don't carry: stop before it
        if len(" ".join([*out, sent])) > limit:
            break
        out.append(sent)
        if len(out) == 2:
            break
    found = " ".join(out).strip()
    return found if re.search(r"[.!?]$", found) else ""


def fallback(reply: str, *, results: list[str], steps: list[dict], agent: str) -> str:
    """After the redo: cut call counts still ungrounded and add findings still left out."""
    reply = strip_call_count_sentences(reply, ungrounded_call_counts(reply, results))
    for s in missing_findings(reply, steps, agent):
        if uses_findings(reply, s.get("answer") or ""):
            continue
        if _ADDRESSED.search(s.get("answer") or "") and len(s.get("answer") or "") < 200:
            continue    # "That's outside what I can see": nothing to pass on (QA4 G3)
        found = finding_text(s.get("answer") or "", s.get("summary") or "")
        if found:
            reply = f"{reply.rstrip()}\n\n**{s['name']} found:** {found}"
    return reply


REDO_NOTICE = ("[RUNTIME CHECK] Your reply was not sent: fix the points below, then give your full answer again "
               "(call a tool if you need one). The owner never saw the first draft.\n- ")
