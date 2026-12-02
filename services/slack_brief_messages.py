"""
services/slack_brief_messages.py
--------------------------------
The two built-in briefs written to the Slack report rules (SPEC: one answer
post, detail in the thread): the media buyers' brief and the sales brief.

A report template opts in with `"preset": "media_brief" | "sales_brief"`; the
rest of the template (schedule, channel, blocks) is unchanged and its blocks
double as the loader that tells the engine which figures to read. Everything
here is pure: `media_message(data)` / `sales_message(data)` take plain figures
and return {"blocks", "text", "thread": [{"blocks", "text"}]}; the `*_data`
adapters read them off a report context. Wording and units come from
services/slack_report_format.py.
"""

from __future__ import annotations

from statistics import median

from services import slack_report_format as fmt

PRESETS = ("media_brief", "sales_brief")
DEFAULT_SPEED_TARGET_MIN = 60

# Placeholders the engine must load for each preset (the template's own blocks are not rendered).
_LOADERS = {
    "media_brief": "{{spend}} {{leads}} {{cpl}} {{ctr}}",
    "sales_brief": "{{booked}} {{closed}} {{speed_to_lead}} {{hp_total_calls}} {{hp_talk_time}}",
}


def loader_blocks(preset: str | None) -> list[dict]:
    text = _LOADERS.get(preset or "")
    return [{"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}] if text else []


def _change(now, before, day: str) -> str | None:
    if now is None or not before:
        return None
    return f"{fmt.pct_change((now - before) / before * 100)} on {day}"


# --- media buyers' brief ---------------------------------------------------------

def _chart_title(days: list[tuple[str, float]], sym: str) -> str:
    vals = [v for _, v in days]
    if len(vals) < 3:
        return "Daily ad spend"
    *prev, last = vals
    lo, hi = min(prev), max(prev)
    base = f"Spend steady at {fmt.money(lo, sym)}-{fmt.money(hi, sym)} a day"
    if last < lo * 0.9:
        return f"{base}, then down to about {fmt.money(last, sym)} on {days[-1][0].split()[0]}"
    if last > hi * 1.1:
        return f"{base}, then up to about {fmt.money(last, sym)} on {days[-1][0].split()[0]}"
    return base


def media_message(d: dict) -> dict:
    """d: {date, symbol, spend, leads, cpl, ctr, target, clients: [{name, spend, leads, cpl, target}],
    daily: [(label, spend)]}"""
    sym, target = d["symbol"], d.get("target")
    clients = d["clients"]
    over = sorted((c for c in clients if c.get("cpl") is not None and (c.get("target") or target)
                   and c["cpl"] > (c.get("target") or target)), key=lambda c: -c["cpl"])
    empty = sorted((c for c in clients if not c.get("leads") and (c.get("spend") or 0) > 0), key=lambda c: -c["spend"])

    cpl = d.get("cpl")
    if cpl is None:
        bold, rest = "No leads yet", f"{fmt.money(d.get('spend'), sym)} spent across {fmt.plural(len(clients), 'client')}."
    elif target and cpl > target:
        near = cpl <= target * 1.1
        bold = f"{fmt.per_lead(cpl, sym)} per lead, {'just ' if near else ''}over the {fmt.per_lead(target, sym)} target"
        w = over[0] if over else None
        rest = f"{fmt.plural(len(over), 'client')} {'is' if len(over) == 1 else 'are'} over it."
        if w:
            rest += f" {w['name']} is the worst: {fmt.money(w['spend'], sym)} for {fmt.plural(int(w['leads']), 'lead')}."
    elif target:
        bold, rest = f"{fmt.per_lead(cpl, sym)} per lead, under the {fmt.per_lead(target, sym)} target", "No client is over it." if not over else f"{fmt.plural(len(over), 'client')} still over it."
    else:
        bold, rest = f"{fmt.per_lead(cpl, sym)} per lead", f"Across {fmt.plural(len(clients), 'client')}."

    lines = [fmt.label_line("Ad spend", fmt.money(d.get("spend"), sym)),
             fmt.label_line("Leads", f"{int(d.get('leads') or 0):,}"),
             fmt.label_line("Cost per lead", fmt.per_lead(cpl, sym), f"target {fmt.per_lead(target, sym)}" if target else None)]
    if d.get("ctr") is not None:
        lines.append(fmt.label_line("CTR", fmt.pct(d["ctr"])))

    blocks = [fmt.header(f"Media buyers' brief · {d['date']}"),
              fmt.section(fmt.answer_line(bold, rest)), fmt.lines_section(lines)]

    rows = [[c["name"], fmt.money(c["spend"], sym), f"{int(c['leads'])}", fmt.per_lead(c["cpl"], sym)] for c in over]
    table = fmt.top_table(["Client", "Spend", "Leads", "Cost per lead"], rows)
    if table:
        blocks += [fmt.section(f"*Over target · {len(over)}* worst first"), *table]
    elif over:
        blocks.append(fmt.section("*Over target*\n" + "\n".join(
            f"{c['name']}: {fmt.per_lead(c['cpl'], sym)} per lead on {fmt.money(c['spend'], sym)}" for c in over)))

    todo = []
    if over:
        todo.append(("Today", f"{over[0]['name']}: pause or swap the creative"))
        best = min((c for c in clients if c.get("cpl") is not None and c not in over), key=lambda c: c["cpl"], default=None)
        if best:
            todo.append(("Today", f"Move {over[0]['name']}'s budget to {best['name']} ({fmt.per_lead(best['cpl'], sym)} per lead)"))
    for c in empty[:1]:
        todo.append(("Wed", f"{c['name']}: {fmt.money(c['spend'], sym)} spent, no leads. Check the ads are delivering"))
    if todo:
        blocks.append(fmt.section(fmt.todo_lines(todo)))

    thread = []
    by_spend = sorted(clients, key=lambda c: -(c.get("spend") or 0))
    all_rows = [[c["name"], fmt.money(c["spend"], sym), f"{int(c.get('leads') or 0)}",
                 fmt.per_lead(c["cpl"], sym) if c.get("cpl") is not None else "n/a"] for c in by_spend]
    tb = fmt.full_table(["Client", "Spend", "Leads", "Cost per lead"], all_rows)
    if tb:
        thread.append({"blocks": [fmt.section(f"*All clients* by spend · {fmt.plural(len(all_rows), 'row')}"), *tb],
                       "text": "All clients by spend"})
    daily = d.get("daily") or []
    if len(daily) >= 3 and any(v for _, v in daily):
        title = _chart_title(daily, sym)
        cats = [lbl for lbl, _ in daily]
        thread.append({"blocks": [{"type": "data_visualization", "title": title[:150], "chart": {
            "type": "line", "series": [{"name": "Ad spend", "data": [{"label": l, "value": round(v, 2)} for l, v in daily]}],
            "axis_config": {"categories": cats, "x_label": "Day"}}}], "text": title})
    return {"blocks": blocks, "text": f"Media buyers' brief: {fmt.per_lead(cpl, sym)} per lead", "thread": thread}


# --- sales brief -----------------------------------------------------------------

def sales_message(d: dict) -> dict:
    """d: {date, calls, calls_change, talk_min, talk_change, booked, closed, target_min,
    clients: [{name, booked, closed, first_call_min}]}"""
    clients = d["clients"]
    target = d.get("target_min") or DEFAULT_SPEED_TARGET_MIN
    slow = sorted((c for c in clients if c.get("first_call_min") is not None), key=lambda c: -c["first_call_min"])
    booked, closed = int(d.get("booked") or 0), int(d.get("closed") or 0)

    bold = f"{fmt.plural(booked, 'call')} booked, {'none closed' if not closed else f'{closed} closed'}"
    rest = ""
    over = [c for c in slow if c["first_call_min"] > target]
    if over:
        lo, hi = over[-1]["first_call_min"], over[0]["first_call_min"]
        span = (f"{round(lo / 60)} to {round(hi / 60)} hours" if hi >= 120 else f"{fmt.duration(lo)} to {fmt.duration(hi)}")
        rest = (f"Every client below waits {span} for a first call (target {target} min)."
                if len(over) == len(slow) else f"{len(over)} of {len(slow)} clients wait longer than {target} min for a first call, up to {fmt.duration(hi)}.")
    lines = []
    if d.get("calls") is not None:
        lines.append(fmt.label_line("Calls", f"{int(d['calls']):,}", d.get("calls_change")))
    if d.get("talk_min") is not None:
        lines.append(fmt.label_line("Talk time", fmt.duration(d["talk_min"]), d.get("talk_change")))

    blocks = [fmt.header(f"Sales brief · {d['date']}"), fmt.section(fmt.answer_line(bold, rest))]
    if lines:
        blocks.append(fmt.lines_section(lines))
    rows = [[c["name"], f"{int(c.get('booked') or 0)}", f"{int(c.get('closed') or 0)}", fmt.duration(c["first_call_min"])] for c in slow]
    table = fmt.top_table(["Client", "Booked", "Closed", "First call after"], rows)
    if table:
        blocks += [fmt.section("*Slowest first call* worst first"), *table]
    elif rows:
        blocks.append(fmt.section("*Slowest first call*\n" + "\n".join(f"{r[0]}: {r[3]}" for r in rows)))
    if over:
        names = " and ".join(c["name"] for c in over[:2])
        blocks.append(fmt.section(fmt.todo_lines([("Today", f"{names}: call yesterday's new leads first")])))

    thread = []
    if rows:
        thread.append({"blocks": [fmt.section(f"*All clients* · {fmt.plural(len(rows), 'row')}"),
                                  *fmt.full_table(["Client", "Booked", "Closed", "First call after"], rows)],
                       "text": "All clients"})
    return {"blocks": blocks, "text": f"Sales brief: {bold}", "thread": thread}


# --- from a report context ---------------------------------------------------------

def _symbol(ctx) -> str:
    from services import report_template as core
    return core.money(0, ctx.currency).replace("0", "").strip() or "£"


def _date_label(ctx) -> str:
    from services.report_blocks import _local_today
    return _local_today(ctx).strftime("%a %-d %b")


def media_data(ctx) -> dict:
    from services.report_blocks import _daily_series
    preset = ctx.preset({})
    clients = []
    for gid in ctx.groups:
        spend, leads = ctx.value("spend", gid, preset), ctx.value("leads", gid, preset)
        if not spend and not leads:
            continue
        cpl = ctx.value("cpl", gid, preset)
        clients.append({"name": ctx.names[gid], "spend": spend or 0, "leads": leads or 0,
                        "cpl": cpl if leads else None, "target": (ctx.groups[gid].get("targets") or {}).get("cpl")})
    targets = [c["target"] for c in clients if c.get("target")]
    cats, vals = _daily_series(ctx, "spend", list(ctx.groups), 14) if not ctx.sample else ([], [])
    return {"date": _date_label(ctx), "symbol": _symbol(ctx), "spend": ctx.value("spend", None, preset),
            "leads": ctx.value("leads", None, preset), "cpl": ctx.value("cpl", None, preset),
            "ctr": ctx.value("ctr", None, preset), "target": median(targets) if targets else None,
            "clients": clients, "daily": list(zip(cats, vals))}


def sales_data(ctx) -> dict:
    preset = ctx.preset({})
    day = "the last report"
    clients = []
    for gid in ctx.groups:
        booked, closed = ctx.value("booked", gid, preset), ctx.value("closed", gid, preset)
        speed = ctx.value("speed_to_lead", gid, preset)
        if booked is None and speed is None:
            continue
        clients.append({"name": ctx.names[gid], "booked": booked or 0, "closed": closed or 0, "first_call_min": speed})
    calls, talk = ctx.value("hp_total_calls", None, preset), ctx.value("hp_talk_time", None, preset)
    sales_rows = [r for (gid, p), r in ctx.sales.items() if p == preset and r.get("target")]
    return {"date": _date_label(ctx), "calls": calls, "talk_min": talk,
            "calls_change": _change(calls, ctx.before("hp_total_calls", None, preset), day),
            "talk_change": _change(talk, ctx.before("hp_talk_time", None, preset), day),
            "booked": ctx.value("booked", None, preset), "closed": ctx.value("closed", None, preset),
            "target_min": sales_rows[0]["target"] if sales_rows else None, "clients": clients}


def render_preset(preset: str, ctx) -> dict:
    return media_message(media_data(ctx)) if preset == "media_brief" else sales_message(sales_data(ctx))
