"""
services/intake.py
------------------
The sign-up intake (/start): what a new agency shares so the Birdy team can set the account up for them.
One document per user in `onboarding_intakes`, keyed by `user_id`.

  status   draft -> submitted -> setup_done      ("live" is setup_done plus an active plan; not stored)
  step     the screen to resume on: share | integrations | confirm | done

The agency autosaves parts of it with PATCH. Dict parts merge one level deep, so a save of
{"basics": {"agency_name": ...}} leaves the other basics alone, and fields this code doesn't know
about are never dropped. Once the team marks it setup_done the intake is read-only to the agency.

Refusals are IntakeError(status, code, detail), the same {detail, code} shape as services/agency_context.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime
from urllib.parse import urlparse

from services import intake_files

COLLECTION = "onboarding_intakes"

DRAFT, SUBMITTED, SETUP_DONE = "draft", "submitted", "setup_done"
STATUSES = (DRAFT, SUBMITTED, SETUP_DONE)
STEPS = ("share", "integrations", "confirm", "done")
MODES = ("upload", "talk", "none")

# Parts the agency may save, and the type each must have.
DICT_PARTS = ("basics", "integrations", "clients", "funnel", "reporting", "agent", "items")
TEXT_PARTS = {"notes": 20_000}
PART_MAX_BYTES = 200_000          # one saved part, serialised
SECRET_FIELD = re.compile(r"(key|secret|password|token|last4)$", re.I)
BASICS_TEXT_MAX = 300
CLIENT_ROWS_MAX = 200
SAFE_FIELDS = {"hp_api_key_set"}


class IntakeError(Exception):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail

    @property
    def body(self) -> dict:
        return {"detail": self.detail, "code": self.code}


def now() -> datetime:
    return datetime.utcnow()


def iso(v):
    return v.isoformat() + "Z" if isinstance(v, datetime) else v


def source_to_api(src: dict) -> dict:
    """A source without its extracted text (that stays server-side) or its private file URL."""
    out = {k: v for k, v in src.items() if k not in ("text", "blob_url")}
    out["text_chars"] = len(src.get("text") or "")
    if "created_at" in out:
        out["created_at"] = iso(out["created_at"])
    return out


def to_api(doc: dict | None) -> dict | None:
    """The intake as the API returns it: no Mongo id, dates as ISO strings, sources without their text."""
    if not doc:
        return None
    out = {k: v for k, v in doc.items() if k != "_id"}
    out["sources"] = [source_to_api(s) for s in doc.get("sources") or []]
    for k in ("created_at", "updated_at", "submitted_at", "setup_done_at", "consent_at"):
        if k in out:
            out[k] = iso(out[k])
    return out


def new_intake(user_id: str) -> dict:
    at = now()
    return {
        "user_id": user_id,
        "status": DRAFT,
        "step": "share",
        "mode": "upload",
        "basics": {},
        "sources": [],
        "notes": "",
        "integrations": {},
        "clients": {"rows": [], "map_on_kickoff": False},
        "funnel": {},
        "reporting": {},
        "agent": {},
        "items": {},
        "summary": [],
        "checklist": {},
        "created_at": at,
        "updated_at": at,
    }


async def find(db, user_id: str) -> dict | None:
    return await db[COLLECTION].find_one({"user_id": user_id})


async def get_or_create(db, user_id: str) -> dict:
    """The caller's intake, created as a draft the first time it is asked for."""
    doc = await find(db, user_id)
    if doc:
        return doc
    # Only a new account gets one: never an admin, or an account that finished or began the old setup
    # (the same "untouched" rule /start applies in the browser, held here so it can't be skipped).
    user = await db["users"].find_one({"user_id": user_id}, {"role": 1, "onboarding": 1}) or {}
    ob = user.get("onboarding") or {}
    if user.get("role") == "admin" or ob.get("completed") or ob.get("step") or ob.get("data"):
        raise IntakeError(409, "not_new", "This account is already set up, so there's no intake to fill in")
    fresh = new_intake(user_id)
    # Upsert so two first loads at once still leave one document.
    await db[COLLECTION].update_one({"user_id": user_id}, {"$setOnInsert": fresh}, upsert=True)
    return await find(db, user_id)


def _check_size(part: str, value) -> None:
    try:
        size = len(json.dumps(value, default=str))
    except (TypeError, ValueError):
        raise IntakeError(400, "bad_value", f"{part} can't be saved")
    if size > PART_MAX_BYTES:
        raise IntakeError(400, "too_large", f"{part} is too large to save")


def _refuse_secrets(value, depth: int = 0) -> None:
    """Secrets never sit on the intake, at any depth: a HotProspector key goes straight to the
    encrypted connection (/api/hotprospector/connect)."""
    if depth > 6:
        raise IntakeError(400, "bad_value", "That value is nested too deeply")
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and SECRET_FIELD.search(k) and k not in SAFE_FIELDS:
                raise IntakeError(400, "secret_field", "Keys and passwords can't be saved here")
            _refuse_secrets(v, depth + 1)
    elif isinstance(value, list):
        for v in value:
            _refuse_secrets(v, depth + 1)


def _clean_sub(part: str, sub: str, v):
    """The value one autosave may store under part.sub, in the shape the rest of the intake reads."""
    from services import intake_schema as schema
    if part == "items":
        if sub not in schema.BY_KEY:
            raise IntakeError(400, "bad_value", f"{sub} isn't a setting")
        # The agency only ever saves its own answer; the model's answers come from the analysis job.
        value = schema.clean_value(sub, (v or {}).get("value") if isinstance(v, dict) else None)
        return {"status": "found" if value else "missing", "value": value, "source": [],
                "confidence": 1, "answered_by": "client"}
    if part == "basics":
        if v is not None and not isinstance(v, str):
            raise IntakeError(400, "bad_value", f"basics.{sub} must be text")
        return (v or "")[:BASICS_TEXT_MAX]
    if part == "clients":
        if sub == "map_on_kickoff":
            if not isinstance(v, bool):
                raise IntakeError(400, "bad_value", "clients.map_on_kickoff must be true or false")
        elif sub == "rows":
            if not isinstance(v, list) or len(v) > CLIENT_ROWS_MAX or not all(isinstance(r, dict) for r in v):
                raise IntakeError(400, "bad_value", "clients.rows must be a list of client rows")
            for r in v:
                if any(r.get(k) is not None and not isinstance(r.get(k), str)
                       for k in ("id", "name", "ghl_sub_account", "meta_ad_account", "status", "call_tool", "currency")):
                    raise IntakeError(400, "bad_value", "A client row has a field of the wrong type")
                if r.get("targets") is not None and not isinstance(r.get("targets"), dict):
                    raise IntakeError(400, "bad_value", "A client row's targets must be an object")
        else:
            raise IntakeError(400, "bad_value", f"clients.{sub} can't be saved here")
    return v


def build_update(patch) -> dict:
    """The $set for one autosave, or IntakeError for anything that isn't a known part of the right type."""
    if not isinstance(patch, dict) or not patch:
        raise IntakeError(400, "bad_body", "Nothing to save")
    sets: dict = {}
    for key, value in patch.items():
        if key in DICT_PARTS:
            if not isinstance(value, dict):
                raise IntakeError(400, "bad_value", f"{key} must be an object")
            _check_size(key, value)
            for sub, v in value.items():
                if not isinstance(sub, str) or not sub or "." in sub or sub.startswith("$"):
                    raise IntakeError(400, "bad_value", f"{key} has a bad field name")
                _refuse_secrets({sub: v})
                sets[f"{key}.{sub}"] = _clean_sub(key, sub, v)
        elif key in TEXT_PARTS:
            if not isinstance(value, str):
                raise IntakeError(400, "bad_value", f"{key} must be text")
            if len(value) > TEXT_PARTS[key]:
                raise IntakeError(400, "too_large", f"{key} is too long")
            sets[key] = value
        elif key == "mode":
            if value not in MODES:
                raise IntakeError(400, "bad_value", "mode must be upload, talk or none")
            sets[key] = value
        elif key == "step":
            if value not in STEPS or value == "done":
                raise IntakeError(400, "bad_value", "step must be share, integrations or confirm")
            sets[key] = value
        else:
            raise IntakeError(400, "unknown_field", f"{key} can't be saved here")
    return sets


def assert_editable(doc: dict) -> None:
    if doc.get("status") == SETUP_DONE:
        raise IntakeError(409, "locked", "Your setup is finished, so these answers can't be changed here")


async def save(db, user_id: str, patch) -> dict:
    """Autosave part of the caller's intake."""
    sets = build_update(patch)
    doc = await get_or_create(db, user_id)
    assert_editable(doc)
    sets["updated_at"] = now()
    await db[COLLECTION].update_one({"user_id": user_id}, {"$set": sets})
    return await find(db, user_id)


MAX_SOURCES = 30
TEXT_CAP = 60_000
SECTIONS = ("docs", "creative")


def _short(value, field: str, limit: int, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise IntakeError(400, "bad_value", f"{field} must be text")
    value = value.strip()
    if required and not value:
        raise IntakeError(400, "bad_value", f"{field} is required")
    if len(value) > limit:
        raise IntakeError(400, "too_large", f"{field} is too long")
    return value


def _link(raw) -> str:
    url = _short(raw, "Link", 2000, required=True)
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    try:
        p = urlparse(url)
    except ValueError:
        p = None
    if not p or p.scheme not in ("http", "https") or not p.hostname or "." not in p.hostname:
        raise IntakeError(400, "bad_link", "That doesn't look like a link")
    return url


def build_source(user_id: str, body) -> dict:
    """A new source from what the browser sent, or IntakeError. Files arrive already uploaded (or not,
    when the store is unreachable: the text still counts) with the text the browser read out of them."""
    if not isinstance(body, dict):
        raise IntakeError(400, "bad_body", "Nothing to add")
    section = body.get("section")
    if section not in SECTIONS:
        raise IntakeError(400, "bad_value", "section must be docs or creative")
    src = {"id": uuid.uuid4().hex[:12], "section": section, "created_at": now(),
           "label": _short(body.get("label"), "Label", 120)}
    kind = body.get("kind")
    if kind == "link":
        src.update(kind="link", url=_link(body.get("url")))
        return src
    if kind != "file":
        raise IntakeError(400, "bad_value", "kind must be file or link")
    mimes, limit = intake_files.LIMITS[section]
    mime, size = body.get("mime"), body.get("bytes")
    if mime not in mimes:
        raise IntakeError(400, "bad_value", "That file type can't be added here")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= limit:
        raise IntakeError(400, "bad_value", "File size is out of range")
    blob_url = body.get("blob_url")
    if blob_url is not None and not intake_files.is_own_upload(blob_url, user_id):
        raise IntakeError(400, "bad_upload", "That upload isn't yours")
    text = body.get("text")
    if text is not None and not isinstance(text, str):
        raise IntakeError(400, "bad_value", "text must be text")
    src.update(kind="file", name=_short(body.get("name"), "File name", 200, required=True), mime=mime,
               bytes=size, stored=bool(blob_url), note=_short(body.get("note"), "Note", 300) or None)
    if blob_url:
        src["blob_url"] = blob_url
    if text and text.strip():
        src["text"] = text.strip()[:TEXT_CAP]
    return src


async def add_source(db, user_id: str, body) -> dict:
    doc = await get_or_create(db, user_id)
    assert_editable(doc)
    src = build_source(user_id, body)
    res = await db[COLLECTION].update_one(
        {"user_id": user_id, f"sources.{MAX_SOURCES - 1}": {"$exists": False}},
        {"$push": {"sources": src}, "$set": {"updated_at": now()}},
    )
    if not res.matched_count:
        if src.get("blob_url"):
            await intake_files.delete_blobs([src["blob_url"]])
        raise IntakeError(400, "too_many", f"You can add up to {MAX_SOURCES} files and links")
    return await find(db, user_id)


async def remove_source(db, user_id: str, source_id: str) -> dict:
    doc = await get_or_create(db, user_id)
    assert_editable(doc)
    src = next((s for s in doc.get("sources") or [] if s.get("id") == source_id), None)
    if not src:
        raise IntakeError(404, "not_found", "That file or link is already gone")
    await db[COLLECTION].update_one({"user_id": user_id},
                                    {"$pull": {"sources": {"id": source_id}}, "$set": {"updated_at": now()}})
    if src.get("blob_url"):
        await intake_files.delete_blobs([src["blob_url"]])
    return await find(db, user_id)


async def status_of(db, user_id: str) -> str | None:
    doc = await db[COLLECTION].find_one({"user_id": user_id}, {"status": 1})
    return doc.get("status") if doc else None


async def create_intake_indexes(mongo_client) -> None:
    from core.database import DB_NAME
    db = mongo_client[DB_NAME]
    await db[COLLECTION].create_index([("user_id", 1)], name="idx_intake_user", unique=True, background=True)
    await db[COLLECTION].create_index([("status", 1), ("updated_at", -1)], name="idx_intake_status_updated",
                                      background=True)
