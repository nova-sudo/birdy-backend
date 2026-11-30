"""
services/report_proposals.py
----------------------------
A new Slack report made from the in-app chat waits for the owner's approval, with a preview
(the owner's pick 1A). Any agent's `create_slack_report` in its chat, and a delegated agent's
`propose_action` with kind create_slack_report, run every check a create runs (the fields, the
template, the account's report limit and the agent's area, services/report_owner.py) and store a
`kind: "slack_report"` proposal instead of the report:

    {id, agent: the report's owner, title: its name, detail, kind: "slack_report",
     payload: {name, owner, trigger, channel_id, channel_name, enabled, template},   (cleaned)
     sends_to: {channel_id, channel_name, default_channel}, schedule_label, status: "pending",
     proposed_by, client_group_id}

The app's card loads the preview itself (POST /api/report-designer/preview with the template and
owner). Approving it (routers/chat.apply_proposal) creates the report here, deterministically, with
no agent run: the checks run again first, since the account may have changed meanwhile.

A test send is a card too (`kind: "slack_report_test"`): an agent's send_test_slack_report or
send_test_agent_report in the app proposes it, and approving it posts the test, with no agent run:

    {id, agent: the report's owner, title: "Send a test: <name>", detail, kind: "slack_report_test",
     payload: {report_id, template, owner} | {agent_id, kind},  preview_blocks (agent reports only),
     sends_to: {channel_id, channel_name, default_channel}, status: "pending", proposed_by, client_group_id}

What happened on a card goes back into its chat as a hidden `[UI_RESPONSE]` note (outcome_note), so the
agent's next turn knows the report's id, and a second proposal of the same report in one chat replaces
the card waiting for it instead of adding a duplicate (ai/team/delegation.propose_slack_report).
"""

import uuid
from core.constants import agency_today

from pydantic import ValidationError

from services import report_blocks as rt
from services import report_owner
from services import slack_report_ops as ops
from services import slack_reports as sr

KIND = "slack_report"
TEST_KIND = "slack_report_test"
KINDS = frozenset({KIND, TEST_KIND})
FIELDS = ("name", "trigger", "channel_id", "channel_name", "enabled", "template")
PROPOSED_NOTE = ("Proposed: the owner sees the report as a card with a live Slack preview under your answer, in "
                 "this chat, and approves, changes or declines it there. Nothing is saved until they approve. Say "
                 "in one line that the card is below; don't ask them to confirm in text, don't paste the "
                 "report's content or ids, and don't call create_slack_report again for it unless they ask for "
                 "a change (that replaces the card). You learn what they did on the card in your next turn.")
REPLACED_NOTE = ("This replaced the earlier card for the same report in this chat, which is withdrawn. Say in one line "
                 "that the updated card is below.")
UNCHANGED_NOTE = ("That report is already waiting on the card above, unchanged, so no new card was made. Say it is "
                  "waiting on the card above; don't propose it again.")
TEST_PROPOSED_NOTE = ("Proposed: the owner sees a \"Send a test\" card with the message's preview under your answer, "
                      "and the test posts when they press it. Nothing is posted yet. Say in one line that the card "
                      "is below; don't ask them to confirm in text and don't paste the message.")
TEST_WAITING_NOTE = "A test of this report is already waiting on the card above. Say so; don't propose it again."


def error_text(e: ops.ReportError) -> str:
    """A refusal in words an agent acts on: a template's errors listed, else the detail."""
    d = e.detail
    if isinstance(d, dict) and d.get("errors"):
        return ("The report content isn't valid, so nothing was saved. Fix these and call again: "
                + "; ".join(str(x) for x in d["errors"]))
    return str(d)


def _trigger(fields: dict):
    """The trigger as the models write it, made whole: "alert_fired" alone, {"event": ...} without its type,
    {"frequency", "time"} without its type, or an alert id passed beside the trigger. Anything else is
    left for ReportBody to refuse with its own message."""
    t = fields.get("trigger")
    if isinstance(t, str) and t.strip() in sr.EVENTS:
        t = {"type": "event", "event": t.strip()}
    if isinstance(t, dict):
        t = dict(t)
        if not t.get("type"):
            if t.get("event") in sr.EVENTS:
                t["type"] = "event"
            elif t.get("frequency") or t.get("time"):
                t["type"] = "schedule"
        if t.get("type") == "event" and t.get("event") == "alert_fired" and not t.get("alert_id") \
                and fields.get("alert_id"):
            t["alert_id"] = fields["alert_id"]
    return t


def body_of(owner: str, fields: dict) -> ops.ReportBody:
    """The create request, from a tool's arguments or a proposal's payload; a bad value is a ReportError."""
    fields = {**fields, "trigger": _trigger(fields)}
    try:
        return ops.ReportBody(**{k: fields[k] for k in FIELDS if fields.get(k) is not None}, owner=owner)
    except ValidationError as e:
        problems = "; ".join(f"{'.'.join(str(p) for p in err['loc']) or 'input'}: {err['msg']}" for err in e.errors())
        raise ops.ReportError(400, f"Invalid report: {problems}")


def check_area(owner: str, name, template, alert: dict | None = None) -> None:
    area = report_owner.report_area(template if isinstance(template, dict) else None, name)
    mode = (alert or {}).get("tracking_mode")
    if mode in ALERT_LEVEL_MODES:
        # An alert that tracks each campaign / ad set / ad trips on those: its report ({{alert_matches}}
        # lists them) is Marketing Guru's, which the template alone can't show (the mode is on the alert).
        why = f"sent by alert {alert.get('name') or alert.get('id')!r}, which tracks {ALERT_LEVEL_MODES[mode]}"
        area = report_owner.ReportArea(owner=report_owner.MIXED if area.calls else report_owner.MEDIA_BUYER,
                                       ads=(*area.ads, why), calls=area.calls)
    why = report_owner.refusal(owner, area)
    if why:
        raise ops.ReportError(403, why)


ALERT_LEVEL_MODES = {"per_campaign": "each campaign", "per_adset": "each ad set", "per_ad": "each ad"}


async def _alert_of(db, user_id: str, trigger) -> dict | None:
    """The alert an alert_fired trigger names, or None (any alert, another event, a schedule)."""
    t = trigger if isinstance(trigger, dict) else (trigger.model_dump() if hasattr(trigger, "model_dump") else {})
    if t.get("event") != "alert_fired" or not t.get("alert_id"):
        return None
    return await db["alerts"].find_one({"user_id": user_id, "id": t["alert_id"]},
                                       {"_id": 0, "id": 1, "name": 1, "tracking_mode": 1})


async def _check_alert(db, user_id: str, trigger) -> None:
    """An alert_fired trigger that names an alert must name one of the owner's alerts: a mistyped id would
    make a report that never sends."""
    alert_id = getattr(trigger, "alert_id", None)
    if getattr(trigger, "event", None) != "alert_fired" or not alert_id:
        return
    if not await db["alerts"].find_one({"user_id": user_id, "id": alert_id}, {"_id": 1}):
        raise ops.ReportError(400, f"No alert has the id {alert_id!r}. Call get_alerts and pass the alert's exact "
                                   "id as trigger.alert_id, or leave alert_id out to send when any alert fires.")


async def _check_new_name(db, user_id: str, owner: str, name) -> None:
    """An agent proposing a report it already has (the owner approved its card earlier) would make a second
    copy: refused, with the report's id, so the agent changes the one that exists instead."""
    want = str(name or "").strip().casefold()
    if not want:
        return
    async for r in db[sr.REPORTS].find({"user_id": user_id}, {"_id": 0, "id": 1, "name": 1, "owner": 1}):
        if str(r.get("name") or "").strip().casefold() == want and sr.owner_of(r) == owner:
            raise ops.ReportError(409, f"You already have a report called {r.get('name')!r} (id {r.get('id')}), so "
                                       "nothing new was proposed. To change it, use update_slack_report with that id; "
                                       "for a test, send_test_slack_report. Only make a second one if the owner asks "
                                       "for another report, under a different name.")


def same_report(a: dict, b: dict) -> bool:
    """Whether two report proposals' payloads are the same report (nothing for the owner to see again)."""
    keys = ("name", "owner", "trigger", "channel_id", "enabled", "template")
    pa, pb = a.get("payload") or {}, b.get("payload") or {}
    return all(pa.get(k) == pb.get(k) for k in keys)


def same_name(a: dict, b: dict) -> bool:
    name = lambda p: str((p.get("payload") or {}).get("name") or p.get("title") or "").strip().casefold()  # noqa: E731
    return bool(name(a)) and name(a) == name(b) and (a.get("agent") == b.get("agent"))


async def build(db, user_id: str, owner: str, fields: dict, *, proposed_by: str | None = None,
                client_group_id: str | None = None) -> dict:
    """The pending proposal for a report `owner` would create; ReportError when a create would refuse it.
    Nothing is written."""
    body = body_of(owner, fields)
    await _check_alert(db, user_id, body.trigger)
    check_area(owner, fields.get("name"), fields.get("template"), await _alert_of(db, user_id, body.trigger))
    await _check_new_name(db, user_id, owner, body.name)
    report = await ops.prepare_report(db, user_id, body)
    payload = {"name": report["name"], "owner": owner, "trigger": report["trigger"],
               "channel_id": report.get("channel_id"), "channel_name": report.get("channel_name"),
               "enabled": report.get("enabled", True), "template": report["template"]}
    return {
        "id": "p_" + uuid.uuid4().hex[:12],
        "agent": owner,
        "title": report["name"],
        "detail": "; ".join(rt.describe(report["template"]))[:1000],
        "kind": KIND,
        "payload": payload,
        "sends_to": await ops.sends_to(db, user_id, payload["channel_id"], payload["channel_name"]),
        "schedule_label": ops.schedule_label(report["trigger"]),
        # the line the card shows over its live preview (QA2 A11), for the window the report covers
        "preview_note": figures_window(report["template"], report["trigger"])[1],
        "status": "pending",
        "proposed_by": proposed_by or owner,
        "client_group_id": client_group_id,
    }


async def apply(db, user_id: str, proposal: dict) -> dict:
    """Create the approved report: {"ok": True, "report": {id, owner, name}}. ReportError when it no longer
    passes (the report limit was reached, a client was removed, ...)."""
    payload = proposal.get("payload") or {}
    owner = payload.get("owner") or proposal.get("agent")
    if owner not in report_owner.NAMES:
        raise ops.ReportError(422, "proposal_has_no_owner")
    check_area(owner, payload.get("name"), payload.get("template"),
               await _alert_of(db, user_id, payload.get("trigger")))
    made = (await ops.create_report(db, user_id, body_of(owner, payload)))["report"]
    return {"ok": True, "report": {"id": made["id"], "owner": made["owner"], "name": made["name"]}}


# ---------------------------------------------------------------------------
# Test sends as cards
# ---------------------------------------------------------------------------

NOT_CONNECTED = "Slack isn't connected, so no test can be sent. Tell the owner to connect it in Settings first."
NO_CHANNEL = ("This report has no Slack channel and no default Birdy channel is set, so no test can be sent. "
              "Tell the owner to pick a channel for it first.")


async def _slack_connected(db, user_id: str) -> bool:
    user = await db["users"].find_one({"user_id": user_id}, {"integrations.slack_bot.bot_token_encrypted": 1}) or {}
    return bool(((user.get("integrations") or {}).get("slack_bot") or {}).get("bot_token_encrypted"))


def _day(d) -> str:
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


def figures_window(template: dict | None, trigger: dict | None = None, today=None) -> tuple[str, str]:
    """(what the figures cover, e.g. "yesterday's figures (Sat 28 Nov)", the card's preview note) for a report.
    QA2 A11: the card said "Today's real numbers" over a report that covers yesterday. A daily report covers
    yesterday, a weekly one the 7 complete days ending yesterday (services/report_template.PERIODS)."""
    from datetime import date, timedelta
    from services.report_template import PERIODS
    today = today or agency_today()
    frequency = (template or {}).get("frequency")
    if frequency not in PERIODS:
        frequency = "weekly" if (trigger or {}).get("frequency") == "weekly" else "daily"
    end = today - timedelta(days=1)
    if PERIODS[frequency]["days"] == 1:
        what = f"yesterday's figures ({_day(end)})"
    else:
        start = end - timedelta(days=PERIODS[frequency]["days"] - 1)
        what = f"the last {PERIODS[frequency]['days']} days' figures ({_day(start)} to {_day(end)})"
    event = (trigger or {}).get("type") == "event"
    note = f"Real numbers: {what}" + ("; the event details are a sample" if event else "") + \
        ". Your Slack shows it like this."
    return what, note


def _proposal(owner: str, title: str, detail: str, kind: str, payload: dict, sends_to: dict, *,
              proposed_by: str | None, client_group_id: str | None, **extra) -> dict:
    return {"id": "p_" + uuid.uuid4().hex[:12], "agent": owner, "title": title[:120], "detail": detail[:1000],
            "kind": kind, "payload": payload, "sends_to": sends_to, "status": "pending",
            "proposed_by": proposed_by or owner, "client_group_id": client_group_id, **extra}


async def build_test(db, user_id: str, caller: str, report_id: str, *, proposed_by: str | None = None,
                     client_group_id: str | None = None) -> dict:
    """A pending "send a test" card for one Slack report; ReportError when a test could not be sent.
    Marketing Guru and Sales Coach test only their own reports; Birdy may put up a test of any agent's
    report (the owner presses it, and nothing about the report changes). Nothing is posted."""
    report = await ops.get_report(db, user_id, str(report_id or ""))
    owner = sr.owner_of(report)
    if caller != report_owner.BIRDY and owner != caller:
        raise ops.ReportError(403, f"That is {report_owner.NAMES[owner]}'s report, so only {report_owner.NAMES[owner]} "
                                   "sends a test of it. Ask Birdy with ask_birdy to pass it on.")
    if not await _slack_connected(db, user_id):
        raise ops.ReportError(409, NOT_CONNECTED)
    sends = await ops.sends_to(db, user_id, report.get("channel_id"), report.get("channel_name"))
    if not sends.get("channel_id"):
        raise ops.ReportError(409, NO_CHANNEL)
    where = f"#{sends['channel_name']}" if sends.get("channel_name") else "its Slack channel"
    sample = " (event details are a sample)" if (report.get("trigger") or {}).get("type") == "event" else ""
    what, note = figures_window(report.get("template"), report.get("trigger"))
    return _proposal(owner, f"Send a test: {report['name']}",
                     f"Posts it to {where} now with {what}{sample}. Not recorded as a send.",
                     TEST_KIND, {"report_id": report["id"], "template": report.get("template"), "owner": owner},
                     sends, proposed_by=proposed_by or caller, client_group_id=client_group_id,
                     schedule_label=ops.schedule_label(report.get("trigger")), preview_note=note)


async def _stock_agent(db, user_id: str, agent_id=None) -> dict:
    from ai.agents.store import AGENTS, TYPE_STOCK
    q = {"user_id": user_id, "type": TYPE_STOCK, **({"_id": agent_id} if agent_id else {})}
    found = await db[AGENTS].find_one(q)
    if found is None:
        raise ops.ReportError(404, "No media buying agent is set up yet, so there is no morning or weekly report.")
    return found


async def build_agent_test(db, user_id: str, kind: str, *, proposed_by: str | None = None,
                           client_group_id: str | None = None) -> dict:
    """A pending "send a test" card for one of Marketing Guru's own reports (morning, weekly or a client
    card), with the message's blocks rendered now (`preview_blocks`): there is no template to preview."""
    from ai.agents.stock import reports
    found = await _stock_agent(db, user_id)
    try:
        kind = reports.kind_for_test(kind)
        _, slack = await reports.slack_for_test(db, found)
        message = await reports.build_test_message(db, found, kind)
    except reports.ReportError as e:
        raise ops.ReportError(e.status, e.detail)
    name = reports.TEST_NAMES[kind]
    sends = {"channel_id": slack["channel_id"], "channel_name": slack.get("channel_name"), "default_channel": False}
    figures = "the latest real figures" if message["source"] == "latest" else "sample figures"
    where = f"#{sends['channel_name']}" if sends.get("channel_name") else "its Slack channel"
    return _proposal(report_owner.MEDIA_BUYER, f"Send a test: Marketing Guru's {name}",
                     f"Posts it to {where} now with {figures}, marked as a test, without buttons.",
                     TEST_KIND, {"agent_id": found["_id"], "kind": kind}, sends,
                     proposed_by=proposed_by, client_group_id=client_group_id, preview_blocks=message["blocks"])


async def apply_test(db, user_id: str, proposal: dict) -> dict:
    """Post the approved test: {"ok": True, "sent": {channel_id, channel_name}}. ReportError when it could
    not be sent (Slack disconnected, the report deleted, Slack refused)."""
    payload = proposal.get("payload") or {}
    if payload.get("agent_id"):
        from ai.agents.stock import reports
        found = await _stock_agent(db, user_id, payload["agent_id"])
        try:
            res = await reports.send_test_message(db, found, payload.get("kind") or "summary")
        except reports.ReportError as e:
            raise ops.ReportError(e.status, e.detail)
        return {"ok": True, "sent": {"channel_id": res["channel_id"], "channel_name": res.get("channel_name")}}
    report = await ops.get_report(db, user_id, str(payload.get("report_id") or ""))
    if not await _slack_connected(db, user_id):
        raise ops.ReportError(409, "Slack isn't connected. Connect it in Settings, then try again.")
    res = await ops.send_test(db, report, with_channel=True)
    if res["status"] != sr.SENT:
        raise ops.ReportError(409, f"The test was not sent: {res.get('error') or 'nothing to send'}.")
    sends = await ops.sends_to(db, user_id, report.get("channel_id"), report.get("channel_name"))
    return {"ok": True, "sent": {"channel_id": res.get("channel") or sends.get("channel_id"),
                                 "channel_name": sends.get("channel_name")}}


# ---------------------------------------------------------------------------
# What happened on a card, told to the chat it is in
# ---------------------------------------------------------------------------

def _channel(sends: dict | None) -> str:
    sends = sends or {}
    if sends.get("channel_name"):
        return f"#{sends['channel_name']}"
    return "the default Birdy channel" if sends.get("default_channel", True) else "its Slack channel"


def approved_note(proposal: dict, made: dict, chat_agent: str | None = None) -> str:
    """The hidden note after the owner approved a new-report card: what exists now, with its id. `chat_agent`
    is the agent whose chat the card is in (Birdy's, for a report another agent proposed through her)."""
    r = made.get("report") or {}
    owner = r.get("owner") or proposal.get("agent")
    when = (proposal.get("schedule_label") or ops.schedule_label((proposal.get("payload") or {}).get("trigger"))).lower()
    test = (f"If the owner wants a test, call send_test_slack_report with report_id {r.get('id')}: it puts up a card."
            if chat_agent in (None, report_owner.BIRDY, owner) else
            f"A test of it is sent by {report_owner.NAMES.get(owner, owner)}.")
    return (f"[UI_RESPONSE] Approved the report card \"{proposal.get('title')}\": report created, id {r.get('id')}, "
            f"owner {owner} ({report_owner.NAMES.get(owner, owner)}), sends {when} to "
            f"{_channel(proposal.get('sends_to'))}. It exists now; don't propose it again. {test}")


def test_sent_note(proposal: dict, sent: dict) -> str:
    name = str(proposal.get("title") or "").removeprefix("Send a test: ")
    return f"[UI_RESPONSE] Sent a test of \"{name}\" to {_channel({**(sent or {}), 'default_channel': False})}."


def declined_note(proposal: dict) -> str:
    what = {KIND: "report card", TEST_KIND: "test card"}.get(proposal.get("kind"), "card")
    after = {KIND: " Nothing was created.", TEST_KIND: " Nothing was posted."}.get(proposal.get("kind"),
                                                                                    " Nothing changed.")
    return (f"[UI_RESPONSE] Declined the {what} \"{proposal.get('title')}\".{after} Don't propose it again "
            "unless the owner asks.")
