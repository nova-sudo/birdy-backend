"""
services/intake_files.py
------------------------
Files an agency shares on /start, stored in a PRIVATE Vercel Blob store (its own read-write token,
INTAKE_BLOB_READ_WRITE_TOKEN), so an uploaded SOP or client tracker is never reachable by URL alone.

The auth cookie lives on the backend domain, so the Next upload route can't see the user: the backend
signs a short grant (same scheme and secret as services/creatives/upload_grant.py, marked "p": "intake"
so a creatives grant can't be used here or the other way round) and the Next route checks it before
issuing a Blob client token. Each upload goes under an owner prefix only the backend can work out, which
is how a source URL is later proved to be the caller's.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx

from services.creatives.upload_grant import _sign  # same HMAC scheme as the creatives grant

logger = logging.getLogger(__name__)

MB = 1024 * 1024
DOC_MIMES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
    "text/markdown",
    "text/csv",
}
MEDIA_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif", "video/mp4", "video/quicktime"}
LIMITS = {"docs": (DOC_MIMES, 20 * MB), "creative": (MEDIA_MIMES, 50 * MB)}
GRANT_TTL = timedelta(minutes=10)
PRIVATE_HOST_SUFFIX = ".private.blob.vercel-storage.com"
BLOB_DELETE_URL = "https://blob.vercel-storage.com/delete"
BLOB_API_VERSION = "13"


class FileError(ValueError):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _secret() -> str:
    secret = os.environ.get("CREATIVE_UPLOAD_SECRET")
    if not secret:
        raise RuntimeError("CREATIVE_UPLOAD_SECRET is not configured")
    return secret


def _token() -> str | None:
    return os.environ.get("INTAKE_BLOB_READ_WRITE_TOKEN") or None


def configured() -> bool:
    return bool(_token() and os.environ.get("CREATIVE_UPLOAD_SECRET"))


def owner_prefix(user_id: str) -> str:
    return f"intake/u-{_sign(_secret(), f'intake-owner:{user_id}')[:32]}/"


def issue_grant(user_id: str, section: str, mime: str, size, now: datetime) -> dict:
    """A signed grant for one upload, and the path prefix it must go under. FileError when refused."""
    if section not in LIMITS:
        raise FileError("Unknown section")
    mimes, limit = LIMITS[section]
    if mime not in mimes:
        raise FileError("That file type can't be uploaded here")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise FileError("File size must be positive")
    if size > limit:
        raise FileError(f"Files here are limited to {limit // MB} MB")
    if not _token():
        raise RuntimeError("INTAKE_BLOB_READ_WRITE_TOKEN is not configured")
    exp = int(now.astimezone(timezone.utc).timestamp() + GRANT_TTL.total_seconds())
    payload = _b64(json.dumps({"u": user_id, "m": mime, "s": size, "exp": exp, "p": "intake"},
                              separators=(",", ":")).encode())
    return {"grant": f"{payload}.{_sign(_secret(), payload)}", "path_prefix": owner_prefix(user_id)}


def _store_id() -> str | None:
    parts = (_token() or "").split("_")
    return parts[3].lower() if len(parts) > 4 and parts[3] else None


def is_own_upload(url, user_id: str) -> bool:
    """A URL on our private intake store, under this user's owner prefix, and nothing else."""
    store = _store_id()
    if not store or not isinstance(url, str):
        return False
    try:
        p = urlparse(url)
        port = p.port
    except ValueError:
        return False
    if p.scheme != "https" or port is not None or p.username or p.password or p.query or p.fragment:
        return False
    if p.hostname != f"{store}{PRIVATE_HOST_SUFFIX}" or ".." in p.path or "%" in p.path:
        return False
    try:
        return p.path.startswith(f"/{owner_prefix(user_id)}")
    except RuntimeError:
        return False


async def delete_blobs(urls: list[str]) -> None:
    """Best-effort delete; logs and carries on when the store can't be reached."""
    token = _token()
    if not urls or not token:
        return
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(BLOB_DELETE_URL, json={"urls": urls}, headers={
                "Authorization": f"Bearer {token}", "x-api-version": BLOB_API_VERSION,
                "content-type": "application/json"})
            r.raise_for_status()
    except Exception as e:  # noqa: BLE001 - a stray file must never block the agency
        logger.warning("intake blob delete failed: %s", e)


async def open_blob(url: str):
    """Stream a private intake file (admin download). Returns (async byte iterator, content type)."""
    token = _token()
    if not token:
        raise RuntimeError("INTAKE_BLOB_READ_WRITE_TOKEN is not configured")
    client = httpx.AsyncClient(timeout=60)
    req = client.build_request("GET", url, headers={"Authorization": f"Bearer {token}"})
    resp = await client.send(req, stream=True)
    if resp.status_code != 200:
        await resp.aclose()
        await client.aclose()
        raise FileError(f"The file couldn't be read ({resp.status_code})")

    async def body():
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()
            await client.aclose()

    return body(), resp.headers.get("content-type", "application/octet-stream")
