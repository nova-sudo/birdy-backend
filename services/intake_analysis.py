"""
services/intake_analysis.py
---------------------------
"Analyse & continue": read what the agency shared (notes, file text, link names, their website) and
pre-fill the 20 settings (services/intake_schema.py), the client rows and a short summary.

Runs as a background task; the browser polls status. One model call (gpt-4o, JSON mode). Everything it
returns is cleaned against the schema, so anything off-schema is dropped, and an answer the agency gave
themselves (answered_by "client") is never overwritten. Free to the agency: the usage is written to the
ai_usage ledger with 0 credits, feature "intake", so the team can see the cost.
"""

from __future__ import annotations

import asyncio
from html.parser import HTMLParser
import ipaddress
import json
import logging
import os
import socket
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import httpx

from services import intake as svc
from services import intake_schema as schema

logger = logging.getLogger(__name__)

MODEL = "gpt-4o"
TIME_CAP_S = 90
STALE_AFTER = timedelta(minutes=5)
SOURCE_CHARS = 120_000          # all file text together, as sent to the model
WEBSITE_CHARS = 15_000
WEBSITE_BYTES = 600_000
CLIENT_ROWS_MAX = 60
RUNS_MAX = 6                    # free model runs an agency can start; the team can always re-run
SUMMARY_MAX = 6


# --------------------------------------------------------------------------- website (best effort)

def _public_ip(host: str) -> str | None:
    """The address to connect to, when every address the host resolves to is public; else None.
    Never fetch our own network or cloud metadata. The caller connects to this exact address, so a
    second lookup (DNS rebinding) can't swap in a private one."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return None
    ips = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return None
        if not ip.is_global or ip.is_multicast:
            return None
        ips.append(ip)
    return str(ips[0]) if ips else None


class _TextParser(HTMLParser):
    """Visible text, title and meta description. A linear parser: no regex backtracking on hostile HTML."""
    SKIP = {"script", "style", "noscript", "svg", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.title, self.desc, self._skip, self._in_title = [], [], "", 0, False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            a = dict(attrs)
            if (a.get("name") or "").lower() == "description":
                self.desc = a.get("content") or ""

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title.append(data)
        elif not self._skip:
            self.parts.append(data)


def _page_text(raw: str) -> str:
    p = _TextParser()
    try:
        p.feed(raw)
        p.close()
    except Exception:  # noqa: BLE001 - malformed markup just ends the read
        pass
    head = " ".join(x for x in (" ".join("".join(p.title).split()), " ".join(p.desc.split())) if x)
    return (head + "\n" + " ".join(" ".join(p.parts).split())).strip()[:WEBSITE_CHARS]


async def fetch_website(url: str | None) -> str:
    """The text of the agency's home page, or "" when it can't be read safely in time."""
    if not url:
        return ""
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False,
                                     headers={"User-Agent": "BirdyIntake/1.0"}) as client:
            for _ in range(4):  # follow up to 3 redirects, checking each host
                p = urlparse(url)
                if p.scheme not in ("http", "https") or not p.hostname or p.port not in (None, 80, 443):
                    return ""
                ip = await asyncio.to_thread(_public_ip, p.hostname)
                if not ip:
                    return ""
                # Connect to the checked address; Host and TLS (SNI and certificate check) keep the name.
                at = f"[{ip}]" if ":" in ip else ip
                pinned = p._replace(netloc=at + (f":{p.port}" if p.port else "")).geturl()
                async with client.stream("GET", pinned, headers={"Host": p.netloc.rsplit("@", 1)[-1]},
                                         extensions={"sni_hostname": p.hostname}) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers.get("location", ""))
                        continue
                    if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
                        return ""
                    body = b""
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) >= WEBSITE_BYTES:
                            break
                    return await asyncio.to_thread(
                        _page_text, body[:WEBSITE_BYTES].decode(r.encoding or "utf-8", errors="replace"))
    except Exception as e:  # noqa: BLE001 - the website is a nice-to-have
        logger.info("intake website fetch skipped: %s", e)
    return ""


# --------------------------------------------------------------------------- prompt

def build_material(intake: dict, website_text: str) -> tuple[str, list[str]]:
    """What the model reads, and the labels of the sources it came from."""
    parts, labels = [], []
    notes = (intake.get("notes") or "").strip()
    if notes:
        parts.append(f"### Your notes\n{notes}")
        labels.append("Your notes")
    budget = SOURCE_CHARS
    for s in intake.get("sources") or []:
        name = s.get("name") or s.get("label") or s.get("url") or "File"
        if s.get("kind") == "link":
            parts.append(f"### Link: {s.get('label') or ''} {s.get('url')}".strip())
            continue
        text = (s.get("text") or "")[:max(budget, 0)]
        if text:
            budget -= len(text)
            parts.append(f"### File: {name}\n{text}")
            labels.append(name)
    if website_text:
        parts.append(f"### Your website\n{website_text}")
        labels.append("Your website")
    return "\n\n".join(parts), labels


def build_prompt(intake: dict, material: str, labels: list[str]) -> str:
    basics = intake.get("basics") or {}
    return (
        "You are setting up Birdy, an AI media-buying and call-centre assistant, for a marketing agency. "
        "Read what the agency shared and fill in as many of Birdy's settings as the material actually supports.\n\n"
        "Rules:\n"
        "- Only use facts from the material. Never guess or invent numbers, names or rules. Leave a setting out "
        "when the material doesn't say.\n"
        "- Use the exact option strings given. Numbers are plain numbers (no currency signs).\n"
        "- confidence is 0..1: 0.9+ only when the material says it plainly.\n"
        f"- source lists which of these it came from: {json.dumps(labels)}.\n"
        "- clients: every client business named in the material (e.g. a client tracker), at most 60.\n"
        "- summary: 3 to 6 short plain sentences on how this agency runs, written to the agency ('You run…').\n\n"
        f"Agency: {basics.get('agency_name') or 'unknown'}; currency {basics.get('currency') or 'unknown'}.\n\n"
        "Settings (key: question, then fields):\n"
        f"{schema.prompt_spec()}\n\n"
        "Reply with ONLY a JSON object:\n"
        '{"summary": [string], "items": {"<setting key>": {"value": {"<field key>": ...}, "confidence": number, '
        '"source": [string]}}, "clients": [{"name": string, "ghl_sub_account": string, "meta_ad_account": string, '
        '"monthly_ad_budget": number}]}\n\n'
        f"Material:\n{material}"
    )


# --------------------------------------------------------------------------- result cleaning

def clean_result(raw, labels: list[str], current_items: dict) -> dict:
    """The model's answer reduced to what the schema allows. Never touches an item the agency answered."""
    raw = raw if isinstance(raw, dict) else {}
    items = {}
    for key, item in (raw.get("items") or {}).items():
        if key not in schema.BY_KEY or not isinstance(item, dict):
            continue
        if (current_items.get(key) or {}).get("answered_by") == "client":
            continue
        value = schema.clean_value(key, item.get("value"))
        if not value:
            continue
        try:
            conf = max(0.0, min(1.0, float(item.get("confidence", 0.5))))
        except (TypeError, ValueError):
            conf = 0.5
        src = [s for s in item.get("source") or [] if s in labels][:5] if isinstance(item.get("source"), list) else []
        items[key] = {"status": "found" if conf >= 0.6 else "partial", "value": value, "source": src,
                      "confidence": round(conf, 2), "answered_by": "ai"}
    summary = [s.strip()[:300] for s in raw.get("summary") or [] if isinstance(s, str) and s.strip()][:SUMMARY_MAX]
    clients = []
    seen = set()
    for c in raw.get("clients") or []:
        if not isinstance(c, dict):
            continue
        name = schema.clean_text(c.get("name"), 120)
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        row = {"id": f"ai-{len(clients) + 1}", "name": name, "from_ai": True}
        for k in ("ghl_sub_account", "meta_ad_account"):
            v = schema.clean_text(c.get(k), 300)
            if v:
                row[k] = v
        budget = schema._clean_number(c.get("monthly_ad_budget"))
        if budget is not None and budget >= 0:
            row["monthly_ad_budget"] = budget
        clients.append(row)
        if len(clients) >= CLIENT_ROWS_MAX:
            break
    return {"items": items, "summary": summary, "clients": clients}


# --------------------------------------------------------------------------- job

async def _call_model(prompt: str) -> tuple[dict, dict]:
    from openai import AsyncOpenAI

    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set")
    client = AsyncOpenAI(api_key=api_key)
    completion = await client.chat.completions.create(
        model=MODEL, max_tokens=4000, temperature=0.1, response_format={"type": "json_object"},
        messages=[{"role": "user", "content": prompt}],
    )
    text = (completion.choices[0].message.content or "").strip()
    usage = completion.usage
    return json.loads(text), {"prompt_tokens": getattr(usage, "prompt_tokens", 0) or 0,
                              "completion_tokens": getattr(usage, "completion_tokens", 0) or 0}


async def _log_usage(db, user_id: str, usage: dict) -> None:
    """Free to the agency: a 0-credit ledger row so the cost is still visible."""
    try:
        await db["ai_usage"].insert_one({
            "user_id": user_id, "credits": 0, "created_at": datetime.now(timezone.utc),
            "source": "intake", "feature": "intake", "model": MODEL, "mode": "free",
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0), "model_calls": 1,
        })
    except Exception as e:  # noqa: BLE001
        logger.warning("intake usage log failed: %s", e)


async def run(db, user_id: str) -> None:
    """The background job: read, call the model, merge the cleaned result into the intake."""
    coll = db[svc.COLLECTION]
    intake = None
    try:
        intake = await svc.find(db, user_id)
        if not intake:
            return
        website = await fetch_website((intake.get("basics") or {}).get("website"))
        material, labels = build_material(intake, website)
        if not material.strip():
            await coll.update_one({"user_id": user_id}, {"$set": {
                "analysis.status": "done", "analysis.finished_at": svc.now(), "analysis.read": []}})
            return
        raw, usage = await asyncio.wait_for(_call_model(build_prompt(intake, material, labels)), TIME_CAP_S)
        await _log_usage(db, user_id, usage)
        fresh = await svc.find(db, user_id) or intake
        result = clean_result(raw, labels, fresh.get("items") or {})
        sets = {f"items.{k}": v for k, v in result["items"].items()}
        sets.update({"summary": result["summary"], "analysis.status": "done",
                     "analysis.finished_at": svc.now(), "analysis.read": labels, "updated_at": svc.now()})
        # Suggest clients only while the agency hasn't started their own list.
        if result["clients"] and not ((fresh.get("clients") or {}).get("rows")):
            sets["clients.rows"] = result["clients"]
        await coll.update_one({"user_id": user_id, "status": {"$ne": svc.SETUP_DONE}}, {"$set": sets})
    except Exception as e:  # noqa: BLE001
        logger.warning("intake analysis failed (intake %s): %s", (intake or {}).get("_id"), e)
        await coll.update_one({"user_id": user_id}, {"$set": {
            "analysis.status": "failed", "analysis.finished_at": svc.now()}})


async def start(db, user_id: str, by_team: bool = False) -> bool:
    """Mark a run as started. False when one is already running (and not stale). Runs are free, so an
    agency gets RUNS_MAX of them; the team's re-runs from the admin console don't count."""
    doc = await svc.get_or_create(db, user_id)
    svc.assert_editable(doc)
    a = doc.get("analysis") or {}
    if a.get("status") == "running" and a.get("started_at") and svc.now() - a["started_at"] < STALE_AFTER:
        return False
    if not by_team and (doc.get("analysis_runs") or 0) >= RUNS_MAX:
        raise svc.IntakeError(429, "too_many_runs",
                              "We've read your material enough times. Carry on and we'll pick up the rest on the kickoff call.")
    sets = {"analysis": {"status": "running", "started_at": svc.now()}}
    await db[svc.COLLECTION].update_one({"user_id": user_id}, {"$set": sets, **({} if by_team else {"$inc": {"analysis_runs": 1}})})
    return True


async def run_job(user_id: str) -> None:
    """Background task body: a fresh connection, then run()."""
    from core.database import DB_NAME
    from dependencies import get_mongo_client
    async with get_mongo_client() as mongo_client:
        await run(mongo_client[DB_NAME], user_id)


async def status(db, user_id: str) -> dict:
    doc = await svc.find(db, user_id) or {}
    a = doc.get("analysis") or {}
    st = a.get("status") or "idle"
    if st == "running" and a.get("started_at") and svc.now() - a["started_at"] >= STALE_AFTER:
        st = "failed"
    return {"status": st}
