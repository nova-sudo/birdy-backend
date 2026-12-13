"""Transactional email over SMTP (nodemailer-style settings). Used for alert emails; never raises into callers."""
import asyncio
import html as _html
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid

from core.constants import METRIC_LABELS
from core.config import EMAIL_FROM, FRONTEND_URL, SMTP_HOST, SMTP_PASS, SMTP_PORT, SMTP_SECURE, SMTP_USER
from services.ask_claude import alert_prompt, ask_claude_url

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10


def _build_message(to: str, subject: str, html: str, text: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = EMAIL_FROM, to, subject
    msg["Message-ID"] = make_msgid(domain=(SMTP_USER.split("@")[-1] if "@" in SMTP_USER else None))
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


def _send_sync(msg: EmailMessage) -> None:
    context = ssl.create_default_context()
    if SMTP_SECURE:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT_SECONDS, context=context) as smtp:
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=TIMEOUT_SECONDS) as smtp:
            smtp.starttls(context=context)
            smtp.login(SMTP_USER, SMTP_PASS)
            smtp.send_message(msg)


async def send_email(to: str, subject: str, html: str, text: str) -> bool:
    """Send one email over SMTP. False (logged, no secrets) when SMTP isn't configured or anything fails."""
    if not (SMTP_HOST and SMTP_USER and SMTP_PASS):
        logger.warning("email not sent: SMTP_HOST, SMTP_USER and SMTP_PASS must all be set")
        return False
    try:
        await asyncio.to_thread(_send_sync, _build_message(to, subject, html, text))
        return True
    except Exception as e:
        logger.warning("email not sent: %s", type(e).__name__)
        return False


# Design A "Lifted card" (mocks/email-design): the redesign's violet-tinted canvas, one white card, the framed
# mascot above it and the gradient button. Email-safe: tables and inline styles only; web fonts fall back.
_TEXT, _TEXT2, _MUTED, _LINE, _SUNKEN = "#000000", "#433F50", "#5F5C6E", "#E4E2ED", "#EFEEF5"
_CANVAS, _ACCENT, _TINT = "#F7F6FB", "#6544EE", "#F4F1FE"
_FONT = "Inter,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
_HEAD = "Poppins," + _FONT
_MASCOT = "/birdy-mascot-VmH3J7Wq.png"
PILL_COLOURS = {"green": ("#12703F", "#E8F4EE"), "red": ("#B4232C", "#FDEEEE"), "violet": (_ACCENT, _TINT)}
_PILLS = {"win": ("Win", "green"), "warning": ("Alert triggered", "red")}
_esc = _html.escape


def section_label(label: str) -> str:
    return (f'<div style="font-size:12px;font-weight:600;letter-spacing:.04em;text-transform:uppercase;color:{_MUTED};'
            f'margin:0 0 8px;font-family:{_FONT}">{_esc(label)}</div>')


def button(href: str, label: str) -> str:
    """The redesign's gradient primary; Outlook ignores the gradient and shows the plain purple."""
    return (f'<a href="{_esc(href)}" style="display:inline-block;background-color:#5B3BE4;'
            f'background-image:linear-gradient(180deg,#6D4EF0,#4F2FD8);color:#ffffff;text-decoration:none;font-size:14px;'
            f'font-weight:600;padding:11px 18px;border-radius:10px;margin:0 14px 8px 0;font-family:{_FONT}">{_esc(label)}</a>')


def text_link(href: str, label: str) -> str:
    return (f'<a href="{_esc(href)}" style="display:inline-block;color:{_ACCENT};text-decoration:none;font-size:14px;'
            f'font-weight:500;padding:11px 0;font-family:{_FONT}">{_esc(label)} &rarr;</a>')


def rows_table(rows: list[tuple[str, str]]) -> str:
    """Label/value rows split by hairlines ("What you shared")."""
    cells = "".join(
        f'<tr><td width="38%" style="padding:9px 12px 9px 0;border-top:1px solid {_LINE};color:{_MUTED};vertical-align:top">'
        f'{_esc(k)}</td><td style="padding:9px 0;border-top:1px solid {_LINE};color:{_TEXT};vertical-align:top">{_esc(v)}</td></tr>'
        for k, v in rows)
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border-collapse:collapse;'
            f'font-size:14px;line-height:1.5;font-family:{_FONT};margin:0 0 20px">{cells}</table>')


def steps_list(steps: list[tuple[str, str]], done: int = 0) -> str:
    """Numbered steps; the first `done` show a filled check ("What happens next")."""
    out = []
    for n, (title, note) in enumerate(steps, 1):
        dot = ("&#10003;", "#ffffff", _ACCENT) if n <= done else (str(n), _ACCENT, _TINT)
        out.append(
            f'<tr><td width="24" valign="top" style="padding:0 12px 14px 0"><div style="width:24px;height:24px;line-height:24px;'
            f'border-radius:12px;text-align:center;font-size:12px;font-weight:600;color:{dot[1]};background:{dot[2]}">{dot[0]}</div></td>'
            f'<td valign="top" style="padding:0 0 14px"><div style="font-size:14px;font-weight:600;color:{_TEXT}">{_esc(title)}</div>'
            f'<div style="font-size:13px;color:{_MUTED}">{_esc(note)}</div></td></tr>')
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" style="font-family:{_FONT};line-height:1.5;'
            f'margin:0 0 8px">{"".join(out)}</table>')


def layout(*, preheader: str, pill: str, pill_colour: str, title: str, lede: str, body: str, actions: str,
           footer: str) -> str:
    """Every Birdy email: canvas, framed mascot, the card (pill, title, lede, body, actions) and a footer.
    preheader, pill, title and lede are plain text and escaped here; body, actions and footer are built html."""
    fg, bg = PILL_COLOURS.get(pill_colour, PILL_COLOURS["violet"])
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:{_CANVAS}">
<div style="display:none;max-height:0;overflow:hidden">{_esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{_CANVAS}"><tr><td align="center" style="padding:28px 16px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:520px;font-family:{_FONT};color:{_TEXT}">
<tr><td style="padding:0 0 14px"><table role="presentation" cellpadding="0" cellspacing="0"><tr>
<td valign="bottom" align="center" style="width:36px;height:36px;border-radius:18px;background:#F3E8FF;border:1px solid #E9D5FF;overflow:hidden">
<img src="{_esc(FRONTEND_URL + _MASCOT)}" width="30" height="30" alt="Birdy" style="display:block;margin:0 auto"></td>
<td style="padding-left:10px;font-family:{_HEAD};font-size:15px;font-weight:600">Birdy</td></tr></table></td></tr>
<tr><td style="background:#ffffff;border:1px solid {_LINE};border-radius:16px;padding:26px;box-shadow:0 1px 2px rgba(30,20,60,.04),0 4px 14px rgba(30,20,60,.05)">
<span style="display:inline-block;background:{bg};color:{fg};font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px">&#9679; {_esc(pill)}</span>
<h1 style="font-family:{_HEAD};font-size:22px;line-height:1.25;font-weight:600;margin:12px 0 6px;color:{_TEXT}">{_esc(title)}</h1>
<p style="font-size:15px;line-height:1.55;color:{_TEXT2};margin:0 0 20px">{_esc(lede)}</p>
{body}
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-top:12px;border-top:1px solid {_SUNKEN}"><tr><td style="padding-top:18px">
{actions}
</td></tr></table></td></tr>
<tr><td align="center" style="padding:18px 20px 4px;font-size:12px;line-height:1.6;color:{_MUTED}">{footer}</td></tr>
</table></td></tr></table></body></html>"""


def _metric_value(metric: str, value) -> str:
    """'$47.20', '3.4%' or '1,240' from the metric's label unit ('Cost Per Lead ($)', 'CTR (%)')."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""
    label = METRIC_LABELS.get(metric or "", "")
    if "($)" in label:
        return f"${value:,.2f}"
    if "(%)" in label:
        return f"{value:,.1f}%"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}"


def _limit_text(condition: dict) -> tuple[str, str]:
    """(label, value) for the limit box: ('Alerts above', '$40.00'), ('Alerts on a', '20% rise'); ('', '') if unknown."""
    op, value, metric = condition.get("operator"), condition.get("value"), condition.get("metric")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "", ""
    if op in ("pct_drop", "pct_rise"):
        return "Alerts on a", f"{value:g}% {'drop' if op == 'pct_drop' else 'rise'}"
    label = {"gt": "Alerts above", "lt": "Alerts below", "eq": "Alerts at", "neq": "Alerts when not"}.get(op, "Your limit")
    return label, _metric_value(metric, value)


def render_alert_email(alert: dict, eval_result: dict) -> tuple[str, str, str]:
    """(subject, html, text). Every user-controlled string is escaped in the html."""
    name, message = alert.get("name") or "", eval_result.get("message") or ""
    clients = [r.get("group_name") for r in eval_result.get("per_client_results") or [] if r.get("triggered")]
    clients = [c for c in clients if c]
    view_url = f"{FRONTEND_URL}/alerts"
    ask_url = ask_claude_url(alert_prompt(alert))
    condition = alert.get("condition") or {}
    now = _metric_value(condition.get("metric"), eval_result.get("current_value"))
    limit_label, limit = _limit_text(condition)
    pill, pill_colour = _PILLS.get(alert.get("type"), _PILLS["warning"])
    now_color = PILL_COLOURS[pill_colour][0]

    stats = ""
    if now and limit:
        cell = f"padding:12px 14px;font-family:{_FONT}"
        stats = (
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="border:1px solid {_LINE};'
            f'border-radius:12px;border-collapse:separate;margin:0 0 18px">'
            f'<tr><td width="50%" style="{cell}"><div style="font-size:12px;color:{_MUTED}">Now</div>'
            f'<div style="font-family:{_HEAD};font-size:20px;font-weight:600;color:{now_color}">{_esc(now)}</div></td>'
            f'<td width="50%" style="{cell};border-left:1px solid {_LINE}">'
            f'<div style="font-size:12px;color:{_MUTED}">{_esc(limit_label)}</div>'
            f'<div style="font-family:{_HEAD};font-size:20px;font-weight:600;color:{_TEXT}">{_esc(limit)}</div></td></tr></table>')
    chips = ""
    if clients:
        chips = section_label("Clients involved") + '<div style="margin:0 0 6px">' + "".join(
            f'<span style="display:inline-block;border:1px solid {_LINE};border-radius:999px;padding:3px 10px;'
            f'font-size:13px;color:{_TEXT};margin:0 6px 6px 0">{_esc(c)}</span>' for c in clients) + "</div>"

    html = layout(
        preheader=message, pill=pill, pill_colour=pill_colour, title=name, lede=message, body=stats + chips,
        actions=button(view_url, "View in Birdy") + text_link(ask_url, "Ask Claude about this"),
        footer=f'You get this because email is on for this alert.<br><a href="{_esc(view_url)}" style="color:{_MUTED}">'
               f"Change alert settings</a> &middot; Birdy")

    text = f"{pill}: {name}\n\n{message}\n"
    if now and limit:
        text += f"\nNow: {now}\n{limit_label}: {limit}\n"
    if clients:
        text += "\nClients involved: " + ", ".join(clients) + "\n"
    text += (f"\nView in Birdy: {view_url}\nAsk Claude about this: {ask_url}\n"
             f"\nYou get this because email is on for this alert. Change alert settings: {view_url}\n")
    return f"Birdy alert: {name}", html, text


async def send_alert_email(db, alert: dict, eval_result: dict) -> bool:
    """Email the alert's owner (the user_id is the account email unless the user doc has one)."""
    user = await db["users"].find_one({"user_id": alert["user_id"]}, {"email": 1}) or {}
    to = user.get("email") or alert["user_id"]
    if "@" not in str(to):
        logger.warning("alert %s: no email address for user %s", alert.get("id"), alert["user_id"])
        return False
    subject, html, text = render_alert_email(alert, eval_result)
    ok = await send_email(to, subject, html, text)
    logger.info("alert %s: email to user %s %s", alert.get("id"), alert["user_id"], "sent" if ok else "failed")
    return ok
