"""
ai/team/premise.py
------------------
QA3 G5: an ask must not carry a premise the asking agent's own figures contradict. After Birdy told the owner
"leads did not fall, they rose 12%", its ask to Sales Coach still said "explain the drop". The prompt said not
to; gpt-4o did it anyway, so the server checks every ask before it is sent:

  the ask's direction words (drop, fall, decline / rise, increase)  against
  the asking agent's own tool results this reply, for that metric and that client.

When they contradict, the ask is rewritten neutrally ("What changed in the leads for Aura over <window>?").
Pure text and JSON work on the run's tool results; nothing reads the database.
"""

from __future__ import annotations

import json
import re

_DOWN = re.compile(r"\b(drop(?:s|ped|ping)?|fall(?:s|ing|en)?|fell|declin(?:e|es|ed|ing)|decreas(?:e|es|ed|ing))\b",
                   re.I)
_UP = re.compile(r"\b(ris(?:e|es|ing|en)|rose|increas(?:e|es|ed|ing))\b", re.I)

# metric -> (words in the ask that name it, key tokens a tool result's change field carries for it)
METRICS = {
    "calls": (("call", "dial"), ("calls",)),
    "leads": (("lead",), ("leads", "results", "total_leads")),
    "spend": (("spend", "spent", "budget"), ("spend",)),
    "cpl": (("cpl", "cost per lead"), ("cpl",)),
    "bookings": (("book", "appointment"), ("booked", "bookings")),
    "wins": (("won", "wins", "closed", "deals", "sales"), ("won", "wins")),
}
_PCT_LEAF = ("pct_change", "change_pct", "delta", "change")
_CLIENT_KEYS = ("client_group_id", "group_id")


def metric_of(question: str) -> str | None:
    q = (question or "").lower()
    # The more specific first: "cost per lead" is CPL, not leads.
    for name in ("cpl", "spend", "bookings", "wins", "calls", "leads"):
        if any(w in q for w in METRICS[name][0]):
            return name
    return None


def claims(question: str) -> list[tuple[str, str]]:
    """[(direction, metric)] for each direction word in the question, with the metric named nearest to it
    ("explain the drop in leads from the calls side" -> down, leads)."""
    q = (question or "").lower()
    spots = []
    for name, (words, _) in METRICS.items():
        for w in words:
            spots.extend((m.start(), name) for m in re.finditer(re.escape(w), q))
    if not spots:
        return []
    out = []
    for direction, pat in (("down", _DOWN), ("up", _UP)):
        for m in pat.finditer(q):
            pos = m.start()
            metric = min(spots, key=lambda sp: (abs(sp[0] - pos), sp[0] < pos))[1]
            out.append((direction, metric))
    return list(dict.fromkeys(out))


def direction_of(question: str) -> str | None:
    down, up = bool(_DOWN.search(question or "")), bool(_UP.search(question or ""))
    if down == up:
        return None
    return "down" if down else "up"


def _is_change_field(path: list[str], tokens: tuple) -> bool:
    if not path:
        return False
    leaf = path[-1].lower()
    joined = ".".join(p.lower() for p in path)
    if "value_a" in leaf or "value_b" in leaf or leaf.endswith("_rate") or "rate" in leaf:
        return False
    names_metric = any(re.search(rf"(?:^|[._]){t}(?:$|[._])", joined) for t in tokens)
    if not names_metric:
        return False
    if leaf in _PCT_LEAF or leaf.endswith(("_pct", "_change", "_change_pct", "_delta")):
        return True
    # {"change_pct_latest_vs_previous": {"calls": -12.0}}: the metric itself under a change object
    return len(path) >= 2 and "change" in path[-2].lower() and leaf in tokens


def changes_for(results: list[str], metric: str, client_group_id: str | None) -> list[float]:
    """The metric's change values in these tool results: the client's own when it has any (or, for an agency
    ask, the ones outside any client's row); values in a client row that isn't the ask's are left out."""
    tokens = METRICS[metric][1]
    mine, loose = [], []

    def walk(obj, path, client):
        if isinstance(obj, dict):
            here = next((str(obj[k]) for k in _CLIENT_KEYS if obj.get(k)), None)
            if here is not None:
                client = here
            for k, v in obj.items():
                walk(v, [*path, str(k)], client)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, path, client)
        elif isinstance(obj, (int, float)) and not isinstance(obj, bool) and _is_change_field(path, tokens):
            if client is None:
                loose.append(float(obj))
            elif client_group_id and client == client_group_id:
                mine.append(float(obj))

    for text in results or []:
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            continue
        walk(parsed, [], None)
    if client_group_id:
        return mine or loose
    return loose


def _window_words(window: dict | None) -> str:
    if not window or not window.get("start_date"):
        return "the period asked about"
    from datetime import date
    a, b = date.fromisoformat(window["start_date"]), date.fromisoformat(window["end_date"])
    return (f"{a.strftime('%a')} {a.isoformat()}" if a == b
            else f"{a.strftime('%a')} {a.isoformat()} to {b.strftime('%a')} {b.isoformat()}")


def _pct(v: float) -> str:
    return f"{v:+.1f}%".replace(".0%", "%")


def neutral_ask(question: str, results: list[str] | None, client_group_id: str | None, client_name: str | None,
                window: dict | None) -> tuple[str, str | None]:
    """(the question to send, a note for the asking agent or None). The question comes back unchanged unless
    its direction contradicts the asker's own figures for that metric and client."""
    if not results:
        return question, None
    # A down word the figures contradict counts even when the question also quotes the rise ("explain the drop
    # in leads. Leads increased by 17%"): the asker's own words then carry the wrong premise on.
    hit = None
    for direction, metric in claims(question):
        values = changes_for(results, metric, client_group_id)
        if not values:
            continue
        rose, fell = any(v > 0 for v in values), any(v < 0 for v in values)
        if (direction == "down" and rose and not fell) or (direction == "up" and fell and not rose):
            hit = (direction, metric, values)
            break
    if hit is None:
        return question, None
    direction, metric, values = hit
    who = client_name or ("the agency" if not client_group_id else "this client")
    shown = max(values, key=abs)
    word = "drop" if direction == "down" else "rise"
    new = (f"What changed in the {metric} for {who} over {_window_words(window)}? My figures show {metric} "
           f"{_pct(shown)} against the period before, so there was no {word}. Say what did change and why, with "
           "your own figures and their dates.")
    note = (f"Your ask said the {metric} had a {word}, but your own figures this reply show {metric} {_pct(shown)}; "
            "it was sent as a neutral \"what changed\" question. Don't tell the owner there was a "
            f"{word}.")
    return new, note
