"""The signed thumbnail route, and the proxy link on the client-groups payload."""

import contextlib

import pytest
from fastapi import HTTPException

import routers.client_groups as cg
import routers.meta as meta
from services import ad_thumbs

USER = "user@example.com"
FB = "https://www.facebook.com/ads/image/?d=AQabc"


@pytest.fixture
def api(mock_mongo_client, monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client

    for mod in (cg, meta):
        monkeypatch.setattr(mod, "get_mongo_client", fake_client)
    return mock_mongo_client


async def a_group(db, with_presets=False):
    cache = {"entities": {"ads": [{"id": "ad1", "name": "Ad", "creative_thumbnail": FB, "creative_image": ""}]}}
    if with_presets:
        cache["presets"] = {"maximum": {"metrics": {}, "ads": {"ad1": {"spend": 1.0}}}}
        cache["ad_account_id"] = "act_1"
    await db["client_groups"].insert_one({"id": "g1", "user_id": USER, "name": "G1", "facebook_cache": cache})


@pytest.mark.asyncio
async def test_a_bad_signature_is_refused(api):
    from core.database import DB_NAME
    await a_group(api[DB_NAME])
    with pytest.raises(HTTPException) as e:
        await meta.get_ad_thumb("g1", "ad1", sig="nope")
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_a_good_signature_serves_the_picture_with_cache_headers(api, monkeypatch):
    from core.database import DB_NAME
    await a_group(api[DB_NAME])

    async def fake_fetch(url):
        return b"\xff\xd8jpeg", "image/jpeg"

    monkeypatch.setattr(ad_thumbs, "fetch_image", fake_fetch)
    res = await meta.get_ad_thumb("g1", "ad1", sig=ad_thumbs.sign("g1", "ad1"))
    assert res.status_code == 200
    assert res.body == b"\xff\xd8jpeg"
    assert res.media_type == "image/jpeg"
    assert "max-age=86400" in res.headers["cache-control"]


@pytest.mark.asyncio
async def test_a_failed_fetch_redirects_to_the_source(api, monkeypatch):
    from core.database import DB_NAME
    await a_group(api[DB_NAME])

    async def boom(url):
        raise RuntimeError("down")

    monkeypatch.setattr(ad_thumbs, "fetch_image", boom)
    res = await meta.get_ad_thumb("g1", "ad1", sig=ad_thumbs.sign("g1", "ad1"))
    assert res.status_code == 302
    assert res.headers["location"] == FB


@pytest.mark.asyncio
async def test_an_unknown_ad_is_404(api):
    from core.database import DB_NAME
    await a_group(api[DB_NAME])
    with pytest.raises(HTTPException) as e:
        await meta.get_ad_thumb("g1", "missing", sig=ad_thumbs.sign("g1", "missing"))
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_the_client_groups_payload_carries_the_proxy_link(api):
    from core.database import DB_NAME
    await a_group(api[DB_NAME], with_presets=True)
    out = await cg.get_client_groups(date_preset="maximum", include_daily=False, current_user=USER)
    ad = out["client_groups"][0]["facebook"]["ads"][0]
    assert ad["creative_proxy"] == f"/api/facebook/ad-thumb/g1/ad1?sig={ad_thumbs.sign('g1', 'ad1')}"
