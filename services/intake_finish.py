"""
services/intake_finish.py
-------------------------
"Finish" on /start: check the intake is complete, mark it submitted, fill in what maps onto Birdy, and
tell the team and the agency.

What gets filled (each through the service that owns it, best effort: a failure is logged, never
blocks the agency):
  users              name, agency_name, default_currency, timezone (only fields still empty, so an
                     owner's own later edits win)
  agency_context     one line per answered setting on the matching Context card, keyed by setting
                     (finishing again updates them), plus the summary and talk-or-type text as notes
  Media Buying Agent zones, creative limits and change modes, if the agency already has one. Never
                     activated, and a mode is never set above "ask": the team decides on autonomy.

Clients, connections, Slack and custom KPIs are left for the team (decision 6 in the spec).
"""

from __future__ import annotations

import logging
import os
import re

import httpx

from core.config import FRONTEND_URL
from services import agency_context as ctx
from services import email_service as mail
from services import intake as svc
from services import intake_schema as schema
from services.email_service import send_email

from routers.onboarding import SUPPORTED_CURRENCIES  # the one list the account accepts

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TRACKER_RE = re.compile(r"track|client|roster|account", re.I)

# Which Context card a setting's line goes on.
CARD_OF = {
    "agency_basics": ctx.AGENCY, "team_roles": ctx.AGENCY, "revenue_model": ctx.AGENCY,
    "monthly_revenue_goal": ctx.AGENCY, "top_headache": ctx.AGENCY, "ad_platforms": ctx.AGENCY,
    "client_roster": ctx.AGENCY, "client_exceptions": ctx.AGENCY,
    "performance_zones": ctx.TARGETS, "sales_targets": ctx.TARGETS,
    "crm_mapping": ctx.HOW_WE_WORK, "calling_tool": ctx.HOW_WE_WORK, "calling_coverage": ctx.HOW_WE_WORK,
    "behind_rule_and_team": ctx.HOW_WE_WORK, "scheduled_reports": ctx.HOW_WE_WORK,
    "cross_client_sharing": ctx.HOW_WE_WORK, "custom_metrics_and_voice": ctx.HOW_WE_WORK,
    "ad_decision_rules": ctx.RULES, "cadence_and_autonomy": ctx.RULES, "hard_never_rules": ctx.RULES,
}
MODE_OF = {"Flag only": "flag", "Ask me first": "ask", "Auto-run": "ask"}   # never auto from the intake
CALL_TOOL = {"hotprospector": "Hot Prospector", "ghl_calls": "GoHighLevel calling", "none": "No calling"}


# --------------------------------------------------------------------------- checks

def _filled(v) -> bool:
    if v is None or v == "":
        return False
    if isinstance(v, (list, tuple)):
        return any(_filled(x) for x in v)
    if isinstance(v, dict):
        return any(_filled(x) for x in v.values())
    return True


def problems(doc: dict) -> list[str]:
    """What still stops the intake being finished (the same rules the page checks)."""
    out = []
    b = doc.get("basics") or {}
    if not (b.get("agency_name") and b.get("contact_name") and EMAIL_RE.match(b.get("contact_email") or "")
            and b.get("timezone") and b.get("currency")):
        out.append("Please add your agency name, your name, a valid email, timezone and currency.")
    i = doc.get("integrations") or {}
    if not (i.get("meta_profile") and i.get("meta_has_client_admin_access") and i.get("ghl_agency")
            and i.get("ghl_connection") and i.get("call_tool")):
        out.append("A few details are missing on the Integrations step.")
    if not _filled(((doc.get("items") or {}).get("top_headache") or {}).get("value")):
        out.append("Just pick your #1 headache so we know where to start.")
    clients = doc.get("clients") or {}
    tracker = any(s.get("section") == "docs" and TRACKER_RE.search(f"{s.get('label') or ''} {s.get('name') or ''} {s.get('url') or ''}")
                  for s in doc.get("sources") or [])
    complete = any(all((r.get(k) or "").strip() for k in ("name", "ghl_sub_account", "meta_ad_account"))
                   for r in clients.get("rows") or [])
    if not (tracker or clients.get("map_on_kickoff") or complete):
        out.append("Add at least one complete client row, or choose to map clients on the kickoff call.")
    agent = doc.get("agent") or {}
    if agent.get("autonomy") == "Auto-apply small changes" and agent.get("max_budget_change") in (None, ""):
        out.append("Set the biggest budget change Birdy can make without asking.")
    return out


# --------------------------------------------------------------------------- describing answers

def _num(n) -> str:
    return f"{n:,.0f}" if isinstance(n, (int, float)) and float(n).is_integer() else str(n)


def describe(key: str, value: dict) -> str:
    """One readable line for a setting's answer, for the Context card."""
    setting = schema.BY_KEY[key]
    if setting.get("defaults"):
        if value.get("use_birdy_defaults") is not False and not any(
                _filled(v) for k, v in value.items() if k != "use_birdy_defaults"):
            return ""
    parts = []
    for f in setting["fields"]:
        v = value.get(f["key"])
        if not _filled(v) or f["key"] == "use_birdy_defaults":
            continue
        if f["type"] == "toggle":
            if v is True:
                parts.append(f["label"])
        elif f["type"] == "rows":
            rows = ["; ".join(str(r.get(c["key"])) for c in f["columns"] if r.get(c["key"])) for r in v]
            parts.append(f"{f['label']}: " + " | ".join(r for r in rows if r))
        elif isinstance(v, list):
            parts.append(f"{f['label']}: {', '.join(map(str, v))}")
        else:
            parts.append(f"{f['label']}: {_num(v) if isinstance(v, (int, float)) else v}")
    if _filled(value.get("other")):
        parts.append(str(value["other"]))
    if len(setting["fields"]) == 1 and parts:  # "Calling tool: Hot Prospector", not "Calling tool: Calling tool: ..."
        parts = [p.split(": ", 1)[1] if p.startswith(setting["fields"][0]["label"] + ": ") else p for p in parts]
    return f"{setting['label']}: " + ". ".join(parts) if parts else ""


def context_lines(doc: dict) -> dict[str, tuple[str, str]]:
    items = doc.get("items") or {}
    lines: dict[str, tuple[str, str]] = {}
    for key, card in CARD_OF.items():
        value = dict((items.get(key) or {}).get("value") or {})
        if key == "agency_basics":
            value = {k: v for k, v in value.items() if k in ("niche", "core_offer")}  # the rest is on the account
        if key == "calling_tool" and (doc.get("integrations") or {}).get("call_tool"):
            value = {"tool": CALL_TOOL.get(doc["integrations"]["call_tool"], "")}
        text = describe(key, value) if value else ""
        if key == "crm_mapping":
            f = doc.get("funnel") or {}
            stages = " → ".join(x for x in (f.get("lead"), f.get("booked_call"), f.get("showed"), f.get("closed")) if x)
            own = ". ".join(x for x in (f"Pipeline: {f['pipeline']}" if f.get("pipeline") else "", f"Stages: {stages}" if stages else "") if x)
            text = "; ".join(x for x in (text, f"Funnel: {own}" if own else "") if x)
        if key == "scheduled_reports":
            r = doc.get("reporting") or {}
            if r.get("frequency"):
                when = r["frequency"] + (f" on {r['day']}" if r.get("frequency") == "Weekly" and r.get("day") else "")
                own = ", ".join(x for x in (when, f"at {r['time']}" if r.get("time") else "",
                                            f"with {', '.join(r['include'])}" if r.get("include") else "",
                                            r.get("audience") or "") if x)
                text = "; ".join(x for x in (text, f"Report: {own}") if x)
        if key == "cadence_and_autonomy":
            a = doc.get("agent") or {}
            own = ". ".join(x for x in (
                f"How hands-on: {a['autonomy']}" if a.get("autonomy") else "",
                f"up to {a['max_budget_change']}% budget change without asking" if a.get("max_budget_change") not in (None, "") else "",
                f"Kill and scale rules: {a['rules']}" if a.get("rules") else "") if x)
            text = "; ".join(x for x in (text, own) if x)
        if key == "client_roster":
            names = [r.get("name") for r in (doc.get("clients") or {}).get("rows") or [] if (r.get("name") or "").strip()]
            if names:
                text = "; ".join(x for x in (text, f"Clients: {', '.join(names[:30])}") if x)
        if text:
            lines[key] = (card, text[:ctx.ITEM_MAX])
    return lines


# --------------------------------------------------------------------------- filling Birdy

async def _fill_account(db, user_id: str, basics: dict) -> None:
    user = await db["users"].find_one({"user_id": user_id}, {"name": 1, "agency_name": 1, "default_currency": 1, "timezone": 1})
    if not user:
        return
    sets = {}
    if basics.get("contact_name") and not (user.get("name") or "").strip():
        sets["name"] = basics["contact_name"].strip()[:100]
    if basics.get("agency_name") and not (user.get("agency_name") or "").strip():
        sets["agency_name"] = basics["agency_name"].strip()[:120]
    if (basics.get("currency") or "").upper() in SUPPORTED_CURRENCIES and not user.get("default_currency"):
        sets["default_currency"] = basics["currency"].upper()
    if basics.get("timezone") and not user.get("timezone"):
        sets["timezone"] = basics["timezone"]
    if sets:
        await db["users"].update_one({"user_id": user_id}, {"$set": sets})


def agent_patch(doc: dict) -> dict:
    """The Media Buying Agent settings the intake answers map onto. Modes never go above "ask"."""
    items = doc.get("items") or {}
    patch: dict = {}
    zones = (items.get("performance_zones") or {}).get("value") or {}
    if zones.get("north_star") in (None, "CPL") and isinstance(zones.get("green"), (int, float)) \
            and isinstance(zones.get("red"), (int, float)) and zones["green"] < zones["red"]:
        patch["zones"] = {"currency": ((doc.get("basics") or {}).get("currency") or "").upper() or None,
                          "green_under": zones["green"], "red_over": zones["red"]}
    rules = (items.get("ad_decision_rules") or {}).get("value") or {}
    if rules.get("use_birdy_defaults") is False:
        creative = {k_to: rules[k_from] for k_from, k_to in (
            ("max_live_ads", "max_ads_live"), ("winner_days", "winner_days"), ("winner_leads", "winner_min_leads"),
            ("revive_cooldown_days", "revive_after_days"), ("downtrend_holdoff_pct", "major_downtrend_pct"))
            if isinstance(rules.get(k_from), (int, float)) and rules[k_from] > 0}
        if creative:
            patch["creative"] = creative
        if isinstance(rules.get("min_days_before_pause"), (int, float)) and rules["min_days_before_pause"] > 0:
            patch["scoring"] = {"min_days": int(rules["min_days_before_pause"])}
    cadence = (items.get("cadence_and_autonomy") or {}).get("value") or {}
    modes = {to: MODE_OF[cadence[frm]] for frm, to in (("remove_losers", "remove"), ("add_winners", "add"),
                                                       ("revive_winners", "revive")) if cadence.get(frm) in MODE_OF}
    autonomy = (doc.get("agent") or {}).get("autonomy")
    if not modes and autonomy:
        m = "flag" if autonomy == "Suggest only" else "ask"
        modes = {"remove": m, "add": m, "revive": m}
    if modes:
        patch["modes"] = modes
    return patch


async def _fill_agent(db, user_id: str, doc: dict) -> None:
    from ai.agents import store as agent_store
    from ai.agents.stock import agent_settings

    patch = agent_patch(doc)
    if not patch:
        return
    agent = await db[agent_store.AGENTS].find_one({"user_id": user_id, "type": agent_store.TYPE_STOCK})
    if not agent:
        return  # set up with the team; the Context lines carry the answers meanwhile
    try:
        await agent_settings.update_settings(db, user_id, agent, settings=patch)
    except agent_settings.SettingsError as e:
        logger.info("intake agent settings skipped: %s", e.body)


async def apply(db, user_id: str, doc: dict, first: bool = True) -> dict:
    """Fill what maps. Returns which parts went in, for the team's view. The agent is filled on the
    first finish only: after that the team may have tuned it, and an edited answer must not undo that."""
    done = {}
    steps = (
        ("account", lambda: _fill_account(db, user_id, doc.get("basics") or {})),
        ("context", lambda: ctx.put_intake_lines(db, user_id, context_lines(doc))),
        ("summary_note", lambda: ctx.put_intake_note(db, user_id, "summary", "What the sign-up intake picked up:\n- "
                                           + "\n- ".join(doc.get("summary") or []) if doc.get("summary") else "")),
        ("talk_note", lambda: ctx.put_intake_note(db, user_id, "notes", doc.get("notes") or "")),
        ("agent", lambda: _fill_agent(db, user_id, doc)),
    )
    for name, step in steps:
        if name == "agent" and not first:
            continue
        try:
            await step()
            done[name] = True
        except Exception as e:  # noqa: BLE001 - filling is best effort; the team has the intake
            logger.warning("intake apply %s failed (intake %s): %s", name, doc.get("_id"), e)
            done[name] = False
    return done


# --------------------------------------------------------------------------- telling people

async def _slack(doc: dict, first: bool) -> None:
    url = os.environ.get("INTAKE_SLACK_WEBHOOK_URL")
    if not url:
        return
    b = doc.get("basics") or {}
    i = doc.get("integrations") or {}
    files = sum(1 for s in doc.get("sources") or [] if s.get("kind") == "file")
    links = sum(1 for s in doc.get("sources") or [] if s.get("kind") == "link")
    text = (
        f"{'New sign-up intake' if first else 'Intake updated'}: *{b.get('agency_name') or 'Unnamed agency'}*\n"
        f"Contact: {b.get('contact_name') or '-'} · {b.get('timezone') or '-'} · {b.get('currency') or '-'}\n"
        f"Shared: {files} file(s), {links} link(s){', notes' if (doc.get('notes') or '').strip() else ''}\n"
        f"GHL: {i.get('ghl_connection') or '-'} · Calls: {CALL_TOOL.get(i.get('call_tool'), '-')}\n"
        f"Open: {FRONTEND_URL}/admin/onboarding"
    )
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            (await client.post(url, json={"text": text})).raise_for_status()
    except Exception as e:  # noqa: BLE001
        logger.warning("intake slack notify failed: %s", type(e).__name__)


NEXT_STEPS = [("Intake received", "Today"),
              ("We set up your account", "Clients, ad accounts and your agent, within one working day"),
              ("Kickoff call", "We walk you through Birdy and switch it on")]


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def shared_rows(doc: dict) -> list[tuple[str, str]]:
    """The "What you shared" recap: only the rows that have something in them."""
    sources = doc.get("sources") or []
    names = [(s.get("name") or "").strip()[:40] for s in sources if s.get("kind") == "file"]
    rows = []
    if names:
        shown = ", ".join(n for n in names[:3] if n)
        more = f" and {len(names) - 3} more" if len(names) > 3 else ""
        rows.append(("Files", _plural(len(names), "file") + (f" · {shown}{more}" if shown else "")))
    links = sum(1 for s in sources if s.get("kind") == "link")
    if links:
        rows.append(("Links", _plural(links, "link")))
    if (doc.get("notes") or "").strip():
        rows.append(("Notes", "Included"))
    i = doc.get("integrations") or {}
    tools = [t for t in ("GoHighLevel" if i.get("ghl_connection") else "",
                         CALL_TOOL.get(i.get("call_tool"), "") if i.get("call_tool") != "none" else "") if t]
    if tools:
        rows.append(("Integrations", " · ".join(tools)))
    return rows


def render_intake_email(doc: dict) -> tuple[str, str, str]:
    """(subject, html, text) for the agency once they finish. Their answers are escaped by the layout."""
    b = doc.get("basics") or {}
    first = " ".join((b.get("contact_name") or "").split()).split(" ")[0][:40]
    agency = " ".join((b.get("agency_name") or "").split())[:80]
    title = f"We've got your intake, {first}" if first else "We've got your intake"
    lede = (f"Thanks for setting up {agency or 'Birdy'}. Our team is reading everything you shared "
            "and will be in touch within one working day.")
    rows = shared_rows(doc)
    setup_url = f"{FRONTEND_URL}/start"
    body = (mail.section_label("What you shared") + mail.rows_table(rows) if rows else "") \
        + mail.section_label("What happens next") + mail.steps_list(NEXT_STEPS, done=1)
    html_body = mail.layout(
        preheader=lede, pill="Intake received", pill_colour="green", title=title, lede=lede, body=body,
        actions=mail.button(setup_url, "See your setup"),
        footer="You get this because you signed up for Birdy.<br>Questions? Just reply to this email. &middot; Birdy")
    text = f"{title}\n\n{lede}\n"
    if rows:
        text += "\nWhat you shared\n" + "".join(f"- {k}: {v}\n" for k, v in rows)
    text += "\nWhat happens next\n" + "".join(f"{n}. {t}: {note}\n" for n, (t, note) in enumerate(NEXT_STEPS, 1))
    text += (f"\nSee your setup: {setup_url}\n"
             "\nYou get this because you signed up for Birdy. Questions? Just reply to this email.\n")
    return title, html_body, text


async def _email(doc: dict) -> None:
    to = (doc.get("basics") or {}).get("contact_email")
    if not to or not EMAIL_RE.match(to):
        return
    await send_email(to, *render_intake_email(doc))


async def finish(db, user_id: str, body) -> dict:
    doc = await svc.get_or_create(db, user_id)
    svc.assert_editable(doc)
    if not isinstance(body, dict) or body.get("consent") is not True:
        raise svc.IntakeError(400, "consent", "Tick the box to authorise Birdy, then finish.")
    found = problems(doc)
    if found:
        raise svc.IntakeError(400, "incomplete", found[0])
    first = doc.get("status") == svc.DRAFT
    now = svc.now()
    sets = {"status": svc.SUBMITTED, "step": "done", "consent": True, "consent_at": now, "updated_at": now}
    if first:
        sets["submitted_at"] = now
    await db[svc.COLLECTION].update_one({"user_id": user_id, "status": {"$ne": svc.SETUP_DONE}}, {"$set": sets})
    doc = await svc.find(db, user_id)
    applied = await apply(db, user_id, doc, first)
    await db[svc.COLLECTION].update_one({"user_id": user_id}, {"$set": {
        **{f"applied.{k}": v for k, v in applied.items()}, "applied.at": svc.now()}})
    await _slack(doc, first)
    if first:
        await _email(doc)
    return await svc.find(db, user_id)
