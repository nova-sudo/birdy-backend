"""
services/slack_report_format.py
-------------------------------
The one place Slack reports get their look. Every report (suggestions, media
brief, sales brief, anything the AI designs) builds its message from these
helpers so the rules hold everywhere:

  * one post per report; detail and buttons go in the thread
  * the first line is the answer, in bold: what is wrong and what to do
  * numbers as plain "Label: value" lines, each number said once
  * tables only to compare 3+ rows: max 5, worst first, then "+N more";
    the full table goes in the thread. Always a real Slack table block
  * charts only in the thread, titled with the finding
  * human units: 42h 26m, £4.07, 4.4%
  * a button click edits the existing message (chat.update), never posts

Pure functions, no I/O.
"""

from __future__ import annotations

MAX_TABLE_ROWS = 5
HEADER_LIMIT = 150

# The rules, as text for the prompts of the AI that writes or designs reports.
REPORT_RULES = """Slack report rules (every report, including new ones):
1. One post per report. Detail, full tables, charts and buttons for single items go in the thread.
2. The first line is the answer, in bold: what is wrong and what to do. Someone must be able to act from the first two lines.
3. Numbers are plain "Label: value" lines, one per line. No cards, no side-by-side columns, no repeating a number.
4. A table only compares 3 or more rows: at most 5, worst first, then a "+N more" line. The full table goes in the thread. Use a real table block, never Markdown pipes (| a | b |), which Slack shows as raw characters.
5. A chart only goes in the thread, only when the trend matters, and its title states the finding. Never put money and counts on one axis.
6. Human units: durations as 42h 26m (never 2545.7 minutes), money in the client's currency (£4.07 per lead, whole pounds for spend), percentages with one decimal (4.4%).
7. End with a short To do checklist, at most three lines: "☐ Today · action on a named client".
8. A button click edits the existing message. It never posts a new one."""


# --- units --------------------------------------------------------------------

def duration(minutes) -> str:
    """42h 26m, 9h 13m, 45m, 9h. Minutes in, rounded to whole minutes."""
    if minutes is None:
        return "n/a"
    total = max(0, round(float(minutes)))
    h, m = divmod(total, 60)
    if h and m:
        return f"{h}h {m}m"
    return f"{h}h" if h else f"{m}m"


def money(amount, symbol: str = "£", decimals: int = 0) -> str:
    """£342 for spend, money(4.07, decimals=2) -> £4.07 for a per-lead cost."""
    if amount is None:
        return "n/a"
    return f"{symbol}{float(amount):,.{decimals}f}"


def per_lead(amount, symbol: str = "£") -> str:
    return money(amount, symbol, 2)


def pct(value, decimals: int = 1) -> str:
    """4.4% (value is already a percent, not a ratio)."""
    if value is None:
        return "n/a"
    return f"{float(value):.{decimals}f}%"


def pct_change(value) -> str:
    """'down 6%' / 'up 22%' from a signed percent."""
    if value is None:
        return "n/a"
    v = round(float(value))
    return f"{'up' if v >= 0 else 'down'} {abs(v)}%"


def plural(n: int, word: str, many: str | None = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


# --- text ---------------------------------------------------------------------

def escape(text) -> str:
    """Slack mrkdwn control characters out of names we did not write."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def label_line(label: str, value, note: str | None = None) -> str:
    """*Label:* value (note)"""
    return f"*{label}:* {value}" + (f" ({note})" if note else "")


def answer_line(bold: str, rest: str = "") -> str:
    """The bold answer, then the one or two sentences that back it."""
    bold = bold.strip().rstrip(".")
    return f"*{bold}.*" + (f" {rest.strip()}" if rest and rest.strip() else "")


def todo_lines(items: list[tuple[str, str]], limit: int = 3) -> str:
    """'*To do*' then '☐ Today · text' lines. items: [(day, action)]."""
    lines = [f"☐ {day} · {text}" for day, text in items[:limit]]
    return ("*To do*\n" + "\n".join(lines)) if lines else ""


# --- blocks -------------------------------------------------------------------

def header(text: str) -> dict:
    return {"type": "header", "text": {"type": "plain_text", "text": text[:HEADER_LIMIT], "emoji": True}}


def section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:2900]}}


def context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text[:2900]}]}


def lines_section(lines: list[str]) -> dict:
    """The "Label: value" lines, one per line, in one section."""
    return section("\n".join(lines))


def table_block(columns: list[str], rows: list[list]) -> dict:
    """A real Slack table block. Every column left aligned, numbers included."""
    width = len(columns)

    def cell(v):
        return {"type": "raw_text", "text": str(v) if v not in (None, "") else " "}

    body = [[cell(c) for c in (list(r) + [""] * width)[:width]] for r in rows]
    return {
        "type": "table",
        "column_settings": [{"align": "left"} for _ in columns],
        "rows": [[cell(c) for c in columns]] + body,
    }


def top_table(columns: list[str], rows: list[list], *, limit: int = MAX_TABLE_ROWS,
              more_names: bool = True) -> list[dict]:
    """Rows must already be worst first. Returns [table block, "+N more" context]
    (the context only when rows were cut). Tables compare 3+ rows; fewer come
    back as an empty list so the caller uses plain lines instead."""
    if len(rows) < 3:
        return []
    shown, rest = rows[:limit], rows[limit:]
    out = [table_block(columns, shown)]
    if rest:
        tail = ""
        if more_names:
            tail = ": " + ", ".join(f"{r[0]} {r[-1]}" for r in rest[:3])
            if len(rest) > 3:
                tail += ", ..."
        out.append(context(f"+{len(rest)} more{tail}"))
    return out


def full_table(columns: list[str], rows: list[list], max_rows: int = 99, max_chars: int = 9000) -> list[dict]:
    """The thread's all-rows table: one table block cut at Slack's row and
    character caps, with a context line saying how many rows did not fit."""
    kept, chars = [], 0
    for r in rows:
        chars += sum(len(str(c)) for c in r)
        if len(kept) >= max_rows or chars > max_chars:
            break
        kept.append(r)
    out = [table_block(columns, kept)] if kept else []
    if len(kept) < len(rows):
        out.append(context(f"+{len(rows) - len(kept)} more rows in Birdy"))
    return out


def button(text: str, action_id: str, value: str, *, style: str | None = None, url: str | None = None,
           confirm: dict | None = None) -> dict:
    b = {"type": "button", "action_id": action_id, "text": {"type": "plain_text", "text": text}, "value": value}
    if style:
        b["style"] = style
    if url:
        b["url"] = url
    if confirm:
        b["confirm"] = confirm
    return b


def confirm_dialog(title: str, text: str, ok: str = "Do it") -> dict:
    return {"title": {"type": "plain_text", "text": title}, "text": {"type": "mrkdwn", "text": text},
            "confirm": {"type": "plain_text", "text": ok}, "deny": {"type": "plain_text", "text": "Cancel"}}


def message(blocks: list[dict], fallback: str) -> dict:
    """A post: blocks + the notification text."""
    return {"blocks": blocks, "text": fallback}


def update_args(channel: str, ts: str, blocks: list[dict], fallback: str) -> dict:
    """Arguments for chat.update. A click edits; it never calls chat.postMessage."""
    return {"channel": channel, "ts": ts, "blocks": blocks, "text": fallback}


def slack_time(dt) -> str:
    """A time Slack shows in each viewer's own zone."""
    if dt is None:
        return ""
    import calendar
    ts = calendar.timegm(dt.utctimetuple())
    return f"<!date^{ts}^{{time}}|{dt.strftime('%H:%M')} UTC>"
