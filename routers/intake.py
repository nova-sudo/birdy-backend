"""
routers/intake.py
-----------------
The sign-up intake behind /start (services/intake.py). Every route is the caller's own intake:
there is no id in the path, so one agency can never read or write another's.

  GET    /api/intake          the intake, created as a draft on first read
  PATCH  /api/intake          autosave parts: {basics?, notes?, mode?, step?, integrations?, clients?,
                              funnel?, reporting?, agent?, items?}

Refusals are {detail, code} JSON with their status, like routers/context.py.
"""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from core.database import DB_NAME
from dependencies import get_current_user, get_mongo_client
from services import intake as svc

router = APIRouter(prefix="/api/intake", tags=["intake"])


def _err(e: svc.IntakeError) -> JSONResponse:
    return JSONResponse(status_code=e.status, content=e.body)


@router.get("")
async def get_intake(current_user: str = Depends(get_current_user)):
    async with get_mongo_client() as mongo_client:
        db = mongo_client[DB_NAME]
        return svc.to_api(await svc.get_or_create(db, current_user))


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
