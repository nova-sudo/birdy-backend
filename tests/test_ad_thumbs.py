"""The Ads gallery's thumbnail cache: signing, which links need it, and serving from Mongo."""

import pytest

from services import ad_thumbs

GROUP = "g1"
AD = "ad1"
FB = "https://www.facebook.com/ads/image/?d=AQabc"
CDN = "https://scontent.xx.fbcdn.net/v/t45/pic.jpg"


async def seed(db, source=FB, image=""):
    await db.client_groups.delete_many({})
    await db.client_groups.insert_one({
        "id": GROUP, "user_id": "u",
        "facebook_cache": {"entities": {"ads": [{"id": AD, "creative_thumbnail": source, "creative_image": image}]}},
    })


def fetcher(calls, body=b"\xff\xd8jpeg", ctype="image/jpeg", fail=False):
    async def fetch(url):
        calls.append(url)
        if fail:
            raise RuntimeError("boom")
        return body, ctype
    return fetch


def test_signature_round_trips_and_binds_to_the_ad():
    sig = ad_thumbs.sign(GROUP, AD)
    assert ad_thumbs.verify(GROUP, AD, sig)
    assert not ad_thumbs.verify(GROUP, "other", sig)
    assert not ad_thumbs.verify(GROUP, AD, "")


def test_only_facebook_ad_image_links_need_the_proxy():
    assert ad_thumbs.needs_proxy(FB)
    assert not ad_thumbs.needs_proxy(CDN)
    assert not ad_thumbs.needs_proxy("https://evil.com/ads/image/?d=1")
    assert not ad_thumbs.needs_proxy("https://www.facebook.com.evil.com/ads/image/")
    assert not ad_thumbs.needs_proxy("")


def test_with_proxy_tags_only_the_ads_that_need_it():
    ads = [
        {"id": "a", "creative_thumbnail": FB, "creative_image": ""},
        {"id": "b", "creative_thumbnail": FB, "creative_image": CDN},
        {"id": "c", "creative_thumbnail": CDN},
    ]
    out = ad_thumbs.with_proxy(GROUP, ads)
    assert out[0]["creative_proxy"] == f"/api/facebook/ad-thumb/{GROUP}/a?sig={ad_thumbs.sign(GROUP, 'a')}"
    assert "creative_proxy" not in out[1] and "creative_proxy" not in out[2]
    assert "creative_proxy" not in ads[0]  # the input is not changed


@pytest.mark.asyncio
async def test_a_miss_fetches_and_stores_then_a_hit_does_not_fetch(mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    await seed(db)
    calls = []
    first = await ad_thumbs.serve(db, GROUP, AD, fetcher(calls))
    assert (first.data, first.content_type) == (b"\xff\xd8jpeg", "image/jpeg")
    second = await ad_thumbs.serve(db, GROUP, AD, fetcher(calls))
    assert second.data == first.data
    assert calls == [FB]


@pytest.mark.asyncio
async def test_a_changed_source_is_fetched_again(mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    await seed(db)
    calls = []
    await ad_thumbs.serve(db, GROUP, AD, fetcher(calls))
    await seed(db, source="https://www.facebook.com/ads/image/?d=NEW")
    await ad_thumbs.serve(db, GROUP, AD, fetcher(calls))
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_a_failed_fetch_gives_the_source_and_stores_nothing(mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    await seed(db)
    assert await ad_thumbs.serve(db, GROUP, AD, fetcher([], fail=True)) == FB
    assert await db.ad_thumbnails.count_documents({}) == 0


@pytest.mark.asyncio
async def test_oversize_and_non_image_bodies_give_the_source(mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    await seed(db)
    big = b"x" * (ad_thumbs.MAX_BYTES + 1)
    assert await ad_thumbs.serve(db, GROUP, AD, fetcher([], body=big)) == FB
    assert await ad_thumbs.serve(db, GROUP, AD, fetcher([], ctype="text/html")) == FB
    assert await db.ad_thumbnails.count_documents({}) == 0


@pytest.mark.asyncio
async def test_a_source_that_is_not_a_facebook_ad_image_is_never_fetched(mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    await seed(db, source="https://evil.com/ads/image/?d=1")
    calls = []
    assert await ad_thumbs.serve(db, GROUP, AD, fetcher(calls)) == "https://evil.com/ads/image/?d=1"
    assert calls == []


@pytest.mark.asyncio
async def test_an_unknown_ad_is_none(mock_mongo_client):
    from core.database import DB_NAME
    db = mock_mongo_client[DB_NAME]
    await seed(db)
    assert await ad_thumbs.serve(db, GROUP, "missing", fetcher([])) is None
