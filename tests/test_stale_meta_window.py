"""GET /api/client-groups must not serve a cached Meta bucket under a window it does not cover.

Beaulea Clinic (Meta connection expired, last refreshed 21 Nov) showed 14-20 Nov campaigns as "Last 7 days" on
2 Dec. A bucket more than a day behind the window is now served empty, with what it covers and why."""
import contextlib
from datetime import date, datetime, timedelta

from core import constants

U = "u@example.com"


def _shift(day: str, n: int) -> str:
    return (date.fromisoformat(day) - timedelta(days=n)).isoformat()


def _group(gid, lag_days, token_error=False):
    s, e = constants.ghl_date_bounds("last_7d")
    doc = {
        "user_id": U, "id": gid, "name": gid.title(), "client_status": "Active",
        "meta_ad_account_id": "act_1",
        "last_meta_refresh": datetime(2026, 11, 21, 7, 1, 42),
        "facebook_cache": {
            "currency": "GBP",
            "entities": {"campaigns": [{"id": "c1", "name": "Soup - Body Sculpting", "status": "ACTIVE"}],
                         "adsets": [], "ads": []},
            "presets": {"last_7d": {
                "window": {"start": _shift(s, lag_days), "end": _shift(e, lag_days)},
                "metrics": {"insights": {"spend": 177.41, "results": 22}},
                "campaigns": {"c1": {"spend": 177.41, "results": 22}},
                "adsets": {}, "ads": {},
            }},
        },
    }
    if token_error:
        doc["meta_token_error"] = True
    return doc


def test_current_and_one_day_behind_are_not_stale():
    from routers.client_groups import _stale_meta_window
    want = constants.ghl_date_bounds("last_7d")
    assert _stale_meta_window(_group("a", 0), "last_7d", want) is None
    assert _stale_meta_window(_group("a", 1), "last_7d", want) is None


def test_a_bucket_from_before_the_refresh_stopped_is_stale():
    from routers.client_groups import _stale_meta_window
    s, e = constants.ghl_date_bounds("last_7d")
    out = _stale_meta_window(_group("beaulea", 12, token_error=True), "last_7d", (s, e))
    assert out["covers"] == {"start": _shift(s, 12), "end": _shift(e, 12)}
    assert out["reason"] == "meta_token_expired"
    assert out["last_synced"].startswith("2026-11-21")


def test_all_time_is_never_stale():
    from routers.client_groups import _stale_meta_window
    assert _stale_meta_window(_group("a", 30), "maximum", (None, "2026-12-01")) is None


async def test_endpoint_serves_a_stale_client_empty(mock_mongo_client, mock_db, monkeypatch):
    from routers import client_groups

    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client
    monkeypatch.setattr(client_groups, "get_mongo_client", fake_client)
    await mock_db["client_groups"].insert_many([_group("fresh", 0), _group("beaulea", 12, token_error=True)])
    out = await client_groups.get_client_groups(date_preset="last_7d", include_daily=False, current_user=U)
    by_id = {g["id"]: g["facebook"] for g in out["client_groups"]}
    assert len(by_id["fresh"]["campaigns"]) == 1 and by_id["fresh"].get("stale") is None
    stale = by_id["beaulea"]
    assert stale["campaigns"] == [] and stale["metrics"] == {}
    assert stale["stale"]["reason"] == "meta_token_expired"


def test_a_failed_refresh_does_not_date_the_bucket():
    """Beaulea Clinic: Meta access lost 7 Oct, every refresh failed after, yet last_meta_refresh read 21 Nov.
    The unstamped bucket is dated from the last run that reached Meta (the daily-spend stamp), 30 Sep - 6 Oct."""
    from core.constants import bucket_window
    from routers.client_groups import _stale_meta_window
    g = _group("beaulea", 0, token_error=True)
    g["facebook_cache"]["presets"]["last_7d"].pop("window")
    g.update(meta_refresh_status="error", meta_daily_spend_updated_at="2026-10-07T04:24:04.747316",
             ad_account_timezone="Europe/London")
    w = bucket_window(g, "last_7d")
    assert (w["start"], w["end"]) == ("2026-09-30", "2026-10-06")
    out = _stale_meta_window(g, "last_7d", constants.ghl_date_bounds("last_7d"))
    assert out["covers"] == {"start": "2026-09-30", "end": "2026-10-06"}
    assert str(out["last_synced"]).startswith("2026-10-07")


def test_last_meta_success_wins_over_a_failed_refresh_stamp():
    from core.constants import meta_written_at
    g = {"last_meta_success": datetime(2026, 10, 7, 4), "last_meta_refresh": datetime(2026, 11, 21, 7),
         "meta_refresh_status": "error"}
    assert meta_written_at(g) == datetime(2026, 10, 7, 4)
    assert meta_written_at({"last_meta_refresh": datetime(2026, 11, 21, 7), "meta_refresh_status": "complete"}) \
        == datetime(2026, 11, 21, 7)
