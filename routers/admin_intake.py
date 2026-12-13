"""
routers/admin_intake.py
-----------------------
The Birdy team's view of sign-up intakes (admin console > Onboarding). Every route is require_admin,
which also refuses impersonation sessions.

  GET   /api/admin/intakes                         list (status?, search?)
  GET   /api/admin/intakes/{id}                    one intake, with the owner's email
  GET   /api/admin/intakes/{id}/sources/{sid}/file the stored file, streamed from the private store
  GET   /api/admin/intakes/{id}/sources/{sid}/text the text read out of it
  POST  /api/admin/intakes/{id}/analyse            run the AI reading again
  PATCH /api/admin/intakes/{id}/checklist          {meta|ghl|slack|hp|clients: "done"|"todo"}
  POST  /api/admin/intakes/{id}/setup-done         finish setup: the agency is released to checkout

{id} is the intake document's id. Accounts are keyed by email (users.user_id), so the routes never
take the user id: an email in the path would sit in URLs, browser history and access logs.
"""

import logging
import re

from bson import ObjectId
from bson.errors import InvalidId
from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from core.database import DB_NAME
from dependencies import get_mongo_client, require_admin
from services import intake as svc
from services import intake_analysis, intake_files

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/intakes", tags=["admin-intake"])

CHECKLIST_KEYS = ("meta", "ghl", "slack", "hp", "clients")
LIST_MAX = 300


def _err(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail, "code": code})


async def _by_id(db, intake_id: str) -> dict | None:
    try:
        oid = ObjectId(intake_id)
    except (InvalidId, TypeError):
        return None
    return await db[svc.COLLECTION].find_one({"_id": oid})


def _admin_api(doc: dict) -> dict:
    out = svc.to_api(doc)
    out["id"] = str(doc["_id"])
    return out


@router.get("")
async def list_intakes(status: str | None = None, search: str | None = None, admin_email: str = Depends(require_admin)):
    q: dict = {}
    if status in svc.STATUSES:
        q["status"] = status
    if search and search.strip():
        rx = {"$regex": re.escape(search.strip()[:80]), "$options": "i"}
        q["$or"] = [{"basics.agency_name": rx}, {"basics.contact_name": rx}, {"basics.contact_email": rx}]
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        docs = await db[svc.COLLECTION].find(q, {"sources.text": 0}).sort("updated_at", -1).to_list(LIST_MAX)
    rows = []
    for d in docs:
        b = d.get("basics") or {}
        items = d.get("items") or {}
        rows.append({
            "id": str(d["_id"]), "email": d["user_id"],
            "agency_name": b.get("agency_name"), "contact_name": b.get("contact_name"),
            "status": d.get("status"), "step": d.get("step"),
            "sources": len(d.get("sources") or []),
            "found": sum(1 for v in items.values() if (v or {}).get("status") in ("found", "partial")),
            "submitted_at": svc._iso(d.get("submitted_at")), "updated_at": svc._iso(d.get("updated_at")),
        })
    return {"intakes": rows}


@router.get("/{intake_id}")
async def get_one(intake_id: str, admin_email: str = Depends(require_admin)):
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        doc = await _by_id(db, intake_id)
        if not doc:
            return _err(404, "not_found", "No such intake")
        owner = await db["users"].find_one({"user_id": doc["user_id"]}, {"_id": 0, "name": 1}) or {}
        hp = await db["users"].count_documents(
            {"user_id": doc["user_id"], "integrations.hotprospector.credentials": {"$exists": True}}, limit=1)
    out = _admin_api(doc)
    out["owner"] = {"email": doc["user_id"], "name": owner.get("name")}
    out["hp_connected"] = bool(hp)
    return out


async def _source(intake_id: str, source_id: str):
    async with get_mongo_client() as mongo_client:
        doc = await _by_id(mongo_client[DB_NAME], intake_id)
    src = next((s for s in (doc or {}).get("sources") or [] if s.get("id") == source_id), None)
    return (doc["user_id"], src) if src else (None, None)


@router.get("/{intake_id}/sources/{source_id}/file")
async def download(intake_id: str, source_id: str, admin_email: str = Depends(require_admin)):
    user_id, src = await _source(intake_id, source_id)
    if not src or not src.get("blob_url"):
        return _err(404, "not_found", "No stored file for that source")
    if not intake_files.is_own_upload(src["blob_url"], user_id):
        return _err(409, "not_ours", "That file isn't in the intake store")
    try:
        body, ctype = await intake_files.open_blob(src["blob_url"])
    except (intake_files.FileError, RuntimeError) as e:
        return _err(502, "unreadable", str(e))
    name = re.sub(r'[^A-Za-z0-9._ -]+', "-", src.get("name") or "file")[:120]
    logger.info("intake file downloaded by an admin: %s/%s", intake_id, source_id)
    return StreamingResponse(body, media_type=ctype,
                             headers={"Content-Disposition": f'attachment; filename="{name}"',
                                      "Cache-Control": "no-store"})


@router.get("/{intake_id}/sources/{source_id}/text")
async def source_text(intake_id: str, source_id: str, admin_email: str = Depends(require_admin)):
    _, src = await _source(intake_id, source_id)
    if not src:
        return _err(404, "not_found", "No such source")
    return PlainTextResponse(src.get("text") or "", headers={"Cache-Control": "no-store"})


async def _analyse_job(user_id: str):
    async with get_mongo_client() as mongo_client:
        await intake_analysis.run(mongo_client[DB_NAME], user_id)


@router.post("/{intake_id}/analyse")
async def reanalyse(intake_id: str, background_tasks: BackgroundTasks, admin_email: str = Depends(require_admin)):
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        doc = await _by_id(db, intake_id)
        if not doc:
            return _err(404, "not_found", "No such intake")
        if doc.get("status") == svc.SETUP_DONE:
            return _err(409, "locked", "Setup is done; this intake is read-only")
        user_id = doc["user_id"]
        try:
            started = await intake_analysis.start(db, user_id)
        except svc.IntakeError as e:
            return _err(e.status, e.code, e.detail)
    if started:
        background_tasks.add_task(_analyse_job, user_id)
    return {"status": "running"}


@router.patch("/{intake_id}/checklist")
async def checklist(intake_id: str, request: Request, admin_email: str = Depends(require_admin)):
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict) or not body or any(k not in CHECKLIST_KEYS or v not in ("done", "todo") for k, v in body.items()):
        return _err(400, "bad_body", f"Send {{key: 'done'|'todo'}} for keys {', '.join(CHECKLIST_KEYS)}")
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        doc = await _by_id(db, intake_id)
        if not doc:
            return _err(404, "not_found", "No such intake")
        if doc.get("status") == svc.SETUP_DONE:
            return _err(409, "locked", "Setup is done; this intake is read-only")
        await db[svc.COLLECTION].update_one(
            {"_id": doc["_id"]}, {"$set": {**{f"checklist.{k}": v for k, v in body.items()}, "updated_at": svc._now()}})
        return _admin_api(await _by_id(db, intake_id))


@router.post("/{intake_id}/setup-done")
async def setup_done(intake_id: str, admin_email: str = Depends(require_admin)):
    """The team has set the account up. The intake goes read-only, and the account's setup is marked
    complete, so the next login shows only the plan step (checkout) and then the app."""
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        doc = await _by_id(db, intake_id)
        if not doc:
            return _err(404, "not_found", "No such intake")
        user_id = doc["user_id"]
        if doc.get("status") == svc.DRAFT:
            return _err(409, "not_submitted", "The agency hasn't finished the intake yet")
        now = datetime.utcnow()
        await db[svc.COLLECTION].update_one({"_id": doc["_id"]}, {"$set": {
            "status": svc.SETUP_DONE, "setup_done_at": now, "setup_done_by": admin_email, "updated_at": now}})
        await db["users"].update_one({"user_id": user_id}, {"$set": {
            "onboarding.completed": True, "onboarding.completed_at": now, "updated_at": now}})
        logger.info("intake %s marked setup done", intake_id)
        return _admin_api(await _by_id(db, intake_id))
