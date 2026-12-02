"""A cache for the Ads gallery's thumbnails.

Meta gives many ads a creative_thumbnail of the form
`https://www.facebook.com/ads/image/?d=...`: a link Facebook builds for each
request, slow to open and slow to repeat. The gallery asks us for those
through a signed URL instead (`GET /api/facebook/ad-thumb/{group_id}/{ad_id}`);
we fetch the picture once, keep it in Mongo and serve it with long cache
headers. If the fetch fails or the picture is unsuitable we send the browser
to the original link, so nothing is worse than before.

The signature is the only authorisation (an <img> tag cannot send a bearer
token), so it binds one group and one ad. The only thing ever fetched
server-side is a facebook.com/ads/image link taken from the group's own cache.
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from core.config import JWT_SECRET

logger = logging.getLogger(__name__)

MAX_BYTES = 300 * 1024
FETCH_TIMEOUT = 8.0
TTL_SECONDS = 30 * 24 * 3600
COLLECTION = "ad_thumbnails"


@dataclass
class Thumb:
    data: bytes
    content_type: str


def sign(group_id: str, ad_id: str) -> str:
    key = (JWT_SECRET or "").encode()
    return hmac.new(key, f"{group_id}:{ad_id}".encode(), hashlib.sha256).hexdigest()[:32]


def verify(group_id: str, ad_id: str, sig: str) -> bool:
    return bool(sig) and hmac.compare_digest(sign(group_id, ad_id), str(sig))


def needs_proxy(url: str) -> bool:
    """A facebook.com/ads/image link: the slow, built-per-request kind."""
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return (
        parts.scheme == "https"
        and (host == "facebook.com" or host.endswith(".facebook.com"))
        and parts.path.startswith("/ads/image")
    )


def _source(ad: dict) -> str:
    """The picture the gallery would show: a full image, else the thumbnail."""
    return ad.get("creative_image") or ad.get("creative_thumbnail") or ""


def with_proxy(group_id: str, ads: list) -> list:
    """Copies of `ads`, each whose picture needs the proxy tagged with `creative_proxy`."""
    out = []
    for ad in ads or []:
        if needs_proxy(_source(ad)) and ad.get("id") is not None:
            ad_id = str(ad["id"])
            ad = {**ad, "creative_proxy": f"/api/facebook/ad-thumb/{group_id}/{ad_id}?sig={sign(group_id, ad_id)}"}
        out.append(ad)
    return out


async def fetch_image(url: str):
    """(bytes, content_type) of a picture, following Facebook's redirect."""
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, follow_redirects=True) as client:
        res = await client.get(url)
        res.raise_for_status()
        return res.content, res.headers.get("content-type", "").split(";")[0].strip().lower()


async def serve(db, group_id: str, ad_id: str, fetch=None):
    """The cached picture for an ad: a `Thumb`, a URL to redirect to, or None when the ad is unknown."""
    fetch = fetch or fetch_image  # looked up now, so a patched fetch_image is honoured
    group = await db.client_groups.find_one(
        {"id": group_id}, {"_id": 0, "facebook_cache.entities.ads": 1}
    )
    ads = (((group or {}).get("facebook_cache") or {}).get("entities") or {}).get("ads") or []
    ad = next((a for a in ads if str(a.get("id")) == str(ad_id)), None)
    if ad is None:
        return None
    source = _source(ad)
    if not needs_proxy(source):
        return source or None

    src_hash = hashlib.sha256(source.encode()).hexdigest()
    key = {"group_id": group_id, "ad_id": str(ad_id), "src_hash": src_hash}
    hit = await db[COLLECTION].find_one(key)
    if hit:
        return Thumb(bytes(hit["data"]), hit["content_type"])

    try:
        data, ctype = await fetch(source)
    except Exception as e:
        logger.info("ad thumbnail fetch failed for %s: %s", ad_id, e)
        return source
    if not ctype.startswith("image/") or not data or len(data) > MAX_BYTES:
        return source

    await db[COLLECTION].delete_many({"group_id": group_id, "ad_id": str(ad_id)})
    await db[COLLECTION].insert_one({**key, "content_type": ctype, "data": data, "created_at": datetime.now(timezone.utc)})
    return Thumb(data, ctype)


async def ensure_index(db) -> None:
    """Let Mongo drop pictures after 30 days. Cheap to call again."""
    await db[COLLECTION].create_index("created_at", expireAfterSeconds=TTL_SECONDS)
