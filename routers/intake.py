"""
routers/intake.py
-----------------
The sign-up intake behind /start (services/intake.py). Every route is the caller's own intake:
there is no id in the path, so one agency can never read or write another's.

  GET    /api/intake          the intake, created as a draft on first read
  PATCH  /api/intake          autosave parts: {basics?, notes?, mode?, step?, integrations?, clients?,
                              funnel?, reporting?, agent?, items?}
  POST   /api/intake/upload-grant      {section, mime, bytes} -> {grant, path_prefix} for a private Blob upload
  POST   /api/intake/sources           add a file (already uploaded, with its text) or a link
  DELETE /api/intake/sources/{id}      remove one, and its stored file
  POST   /api/intake/finish            {consent: true}: submit, fill what maps, tell the team
  POST   /api/intake/analyse           start the AI reading (background); GET .../analyse/status to poll

Refusals are {detail, code} JSON with their status, like routers/context.py.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from fastapi.responses import JSONResponse

from core.database import DB_NAME
from dependencies import get_current_user, get_mongo_client
from services import intake as svc
from services import intake_analysis, intake_files, intake_finish, intake_schema

router = APIRouter(prefix="/api/intake", tags=["intake"])


def _err(e: svc.IntakeError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content=e.body)


@router.get("")
async def get_intake(current_user: str = Depends(get_current_user)):
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        return svc.to_api(await svc.get_or_create(db, current_user))


@router.get("/schema")
async def get_schema(current_user: str = Depends(get_current_user)):
    """The 20 settings the Confirm step asks about (services/intake_schema.py is the one copy)."""
    return {"groups": intake_schema.GROUPS, "settings": intake_schema.SETTINGS,
            "no_calling": list(intake_schema.NO_CALLING)}


@router.patch("")
async def patch_intake(request: Request, current_user: str = Depends(get_current_user)):
    try:
        body = await request.json()
    except Exception:
        return _err(svc.IntakeError(400, "bad_body", "Nothing to save"))
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        try:
            return svc.to_api(await svc.save(db, current_user, body))
        except svc.IntakeError as e:
            return _err(e)


async def _json_body(request: Request):
    try:
        return await request.json()
    except Exception:
        return None


@router.post("/upload-grant")
async def upload_grant(request: Request, current_user: str = Depends(get_current_user)):
    body = await _json_body(request) or {}
    try:
        return intake_files.issue_grant(current_user, body.get("section"), body.get("mime"), body.get("bytes"),
                                        datetime.now(timezone.utc))
    except intake_files.FileError as e:
        return _err(svc.IntakeError(400, "bad_file", str(e)))
    except RuntimeError:
        return _err(svc.IntakeError(503, "storage_off", "File storage isn't available right now"))


@router.post("/sources")
async def add_source(request: Request, current_user: str = Depends(get_current_user)):
    body = await _json_body(request)
    async with get_mongo_client() as mongo_client:
        try:
            return svc.to_api(await svc.add_source(mongo_client[DB_NAME], current_user, body))
        except svc.IntakeError as e:
            return _err(e)


@router.delete("/sources/{source_id}")
async def remove_source(source_id: str, current_user: str = Depends(get_current_user)):
    async with get_mongo_client() as mongo_client:
        try:
            return svc.to_api(await svc.remove_source(mongo_client[DB_NAME], current_user, source_id))
        except svc.IntakeError as e:
            return _err(e)


async def _analyse_job(user_id: str):
    async with get_mongo_client() as mongo_client:
        await intake_analysis.run(mongo_client[DB_NAME], user_id)


@router.post("/analyse")
async def analyse(background_tasks: BackgroundTasks, current_user: str = Depends(get_current_user)):
    async with get_mongo_client() as mongo_client:
        try:
            started = await intake_analysis.start(mongo_client[DB_NAME], current_user)
        except svc.IntakeError as e:
            return _err(e)
    if started:
        background_tasks.add_task(_analyse_job, current_user)
    return {"status": "running"}


@router.get("/analyse/status")
async def analyse_status(current_user: str = Depends(get_current_user)):
    async with get_mongo_client() as mongo_client:
        return await intake_analysis.status(mongo_client[DB_NAME], current_user)


@router.post("/finish")
async def finish(request: Request, current_user: str = Depends(get_current_user)):
    body = await _json_body(request)
    async with get_mongo_client() as mongo_client:
        try:
            return svc.to_api(await intake_finish.finish(mongo_client[DB_NAME], current_user, body))
        except svc.IntakeError as e:
            return _err(e)
