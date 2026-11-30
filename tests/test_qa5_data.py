"""
QA round 5, DATA (B1-B6): one set of numbers for every surface.

Fixed rows, dates derived from core.constants.agency_today / agency_yesterday (never the machine's clock: the
account is on Europe/London, the machine on EET).
"""

from datetime import date, timedelta

import pytest

from ai.tools import hp_tools
from core import constants

U = "u@example.com"


def _day(n: int) -> str:
    """The agency's yesterday minus n days."""
    return (constants.agency_yesterday() - timedelta(days=n)).isoformat()


def _calls(*days_calls, answered=0):
    return [{"date": d, "calls": c, "answered": answered, "inbound": 0, "outbound": c} for d, c in days_calls]


def _clients():
    """The round-5 shape in miniature: counted clients (one quiet in the window), a no-call-centre client that
    still logged calls, a paused one that dialled, and active clients with no call centre and no calls."""
    def g(gid, rows=None, status="Active", provider="hotprospector"):
        doc = {"user_id": U, "id": gid, "name": gid.title(), "client_status": status, "call_log_provider": provider,
               "hp_daily_calls_rule": "duration>=30s"}
        if rows is not None:
            doc["hp_daily_calls"] = rows
        return doc
    return [
        g("aura", _calls((_day(0), 40), (_day(3), 60), answered=10)),
        g("bbl", _calls((_day(1), 20))),
        g("marika", _calls((_day(30), 5))),                       # call centre, no calls in the last 7 days
        g("lizzie", _calls((_day(6), 9)), provider="none"),      # no call centre, still logged calls
        g("beaulea", _calls((_day(2), 1)), status="Inactive"),   # paused, dialled once
        g("glow", provider="none"),
        g("healthy", provider="none"),
        g("old", _calls((_day(2), 4)), status="Inactive", provider="none"),
    ]


# ── B1: one set of client counts ─────────────────────────────────────────────

def test_call_centre_counts_from_the_client_docs():
    s, e = constants.ghl_date_bounds("last_7d")
    out = hp_tools.call_centre_counts(_clients(), s, e)
    assert (out["clients_with_call_centre"], out["clients_with_calls"], out["clients_no_call_centre"]) == (3, 2, 3)
    assert [(r["name"], r["calls"], r["reason"]) for r in out["not_counted"]] == [
        ("Lizzie", 9, "no call centre linked"), ("Old", 4, "no call centre linked"), ("Beaulea", 1, "paused")]
    # the earlier key stays for readers of round 4's shape
    assert all(r["client"] == r["name"] for r in out["not_counted"])


async def test_call_center_stats_carry_the_same_counts_as_its_totals(mock_db):
    await mock_db["client_groups"].insert_many(_clients())
    out = await hp_tools.get_call_center_stats(mock_db, U, "last_7d")
    assert out["totals"]["clients_counted"] == out["clients_with_call_centre"] == 3
    assert out["totals"]["clients_with_calls"] == out["clients_with_calls"] == 2
    assert out["clients_no_call_centre"] == 3
    assert [(r["name"], r["calls"]) for r in out["not_counted"]] == [("Lizzie", 9), ("Old", 4), ("Beaulea", 1)]


async def test_named_clients_get_no_agency_counts(mock_db):
    await mock_db["client_groups"].insert_many(_clients())
    out = await hp_tools.get_call_center_stats(mock_db, U, "last_7d", group_ids=["aura"])
    assert "clients_with_call_centre" not in out


@pytest.mark.parametrize("preset", ["last_7d", "last_14d", "yesterday", "this_week", "this_month", "last_month",
                                    "maximum"])
async def test_client_groups_meta_counts_match_the_tool_for_the_same_window(mock_db, preset):
    from routers.client_groups import _call_centre_meta
    docs = _clients()
    await mock_db["client_groups"].insert_many([dict(d) for d in docs])
    resolved = constants.PRESET_ALIAS[preset]          # what /api/client-groups resolves date_preset to
    tool = await hp_tools.get_call_center_stats(mock_db, U, resolved)
    meta = _call_centre_meta(docs, resolved)
    for k in ("clients_with_call_centre", "clients_with_calls", "clients_no_call_centre"):
        assert meta[k] == tool[k], (preset, k)
    assert meta["not_counted"] == tool.get("not_counted", [])


# ── B2: the reps' total reconciles exactly ───────────────────────────────────

def _members(day: str, dials: int, hangups: int = 0):
    return {"user_id": U, "date": day, "agentId": f"a-{day}", "agentName": "Tabby",
            "metrics": {"outboundCall": dials, "inboundCall": 0, "hangups": hangups, "answered_calls": 1}}


async def test_rep_reconcile_line_adds_up_exactly(mock_db):
    import re
    from ai.tools import coach_tools
    await mock_db["client_groups"].insert_many(_clients())
    # Members data for three of the seven days; the store has no rows for the others (26-28 Nov in production).
    await mock_db["hotprospector_member_daily"].insert_many([
        _members(_day(6), 100, 10), _members(_day(5), 50, 5), _members(_day(3), 200, 15)])
    out = await coach_tools.get_rep_stats(mock_db, U, preset="last_7d", trend=False)
    r = out["reconcile"]
    # agency: aura 40 + 60, bbl 20; not counted: lizzie 9, old 4, beaulea 1
    assert (r["rep_calls"], r["agency_calls"], r["not_counted_calls"]) == (350, 120, 14)
    # no Members rows on day 4, 2, 1 and 0: aura 40 (day 0), bbl 20 (day 1), beaulea 1 + old 4 (day 2)
    assert r["days_without_member_data"] == [_day(4), _day(2), _day(1), _day(0)]
    assert r["uncovered_calls"] == 65
    assert r["extra_dials"] == 350 - (120 + 14 - 65) == 281
    line = r["line"]
    assert line.startswith("Reps 350 calls = agency 120 + not counted 14 (Lizzie 9, no call centre linked; ")
    assert "− 65 on " in line and "+ 281 extra dials" in line and "(30 of the reps' dials were hangups)" in line
    m = re.match(r"Reps (\d+) calls = agency (\d+) \+ not counted (\d+) \(.*\) \u2212 (\d+) on .* \+ (\d+) extra dials",
                 line)
    reps, agency, left, uncovered, extra = map(int, m.groups())
    assert reps == agency + left - uncovered + extra
    # the server swaps it in through the ready field every call answer uses
    assert out["counted_line"] == line
    # the agency connect rate beside the reps is the call log's (aura answered 10 a day on 2 days / 120 calls)
    stats = await hp_tools.get_call_center_stats(mock_db, U, "last_7d")
    assert out["totals"]["connect_rate"] == stats["totals"]["connect_rate"] == round(20 / 120 * 100, 1)


async def test_rep_reconcile_without_day_coverage_still_adds_up(mock_db):
    from ai.tools import coach_tools
    await mock_db["client_groups"].insert_many(_clients())
    y = constants.agency_yesterday()
    r = await coach_tools.rep_reconcile(mock_db, U, y - timedelta(days=6), y, rep_calls=100, rep_hangups=0)
    assert r["uncovered_calls"] == 0 and r["extra_dials"] == 100 - 120 - 14
    assert r["line"] == ("Reps 100 calls = agency 120 + not counted 14 (Lizzie 9, no call centre linked; Old 4, "
                         "no call centre linked; Beaulea 1, paused) − 34 logged calls no rep is credited with.")


# ── B3: one connect rate ─────────────────────────────────────────────────────

async def test_agency_call_totals_survive_the_result_cut(mock_db):
    """The agency result for 20 clients was over the 8k budget and the cut took `totals`: the answer made up a
    connect rate of 30.5% where the tool said 29.4%."""
    import json
    from ai.tools.result_shaping import serialize_with_truncation
    y = constants.agency_yesterday()
    await mock_db["client_groups"].insert_many([
        {"user_id": U, "id": f"c{i:02d}", "name": f"A rather long client name number {i:02d} (Lymphatic Package)",
         "client_status": "Active", "call_log_provider": "hotprospector", "hp_daily_calls_rule": "duration>=30s",
         "hp_daily_calls": [{"date": (y - timedelta(days=n)).isoformat(), "calls": 30 + i, "answered": 9,
                             "inbound": 2, "outbound": 28 + i, "transfers": 30 + i, "talk_time": 41.25}
                            for n in range(7)]}
        for i in range(25)])
    out = await hp_tools.get_call_center_stats(mock_db, U, "last_7d")
    text = serialize_with_truncation(out)
    cut = json.loads(text)
    assert cut.get("_truncated")                                  # the case the answer hit
    calls = sum(7 * (30 + i) for i in range(25))
    rate = round(25 * 7 * 9 / calls * 100, 1)
    totals_at = cut["preview"].index('"totals"')
    assert f'"connect_rate": {rate}' in cut["preview"][totals_at:] and f'"total_calls": {calls}' in cut["preview"]
    assert totals_at < cut["preview"].index('"call_center"')      # ahead of the per-client rows
    assert out["totals"]["connect_rate_rule"].startswith("answered calls (at least 30s) / calls")


def test_connect_rate_metric_is_answered_over_calls():
    """hp_connect_rate (custom metrics, reports, alerts) was leads called / leads, a reach rate under the connect
    rate's name; every tool's connect rate is answered (30s or more) / calls."""
    from services.metric_orchestrator import METRIC_REGISTRY
    assert METRIC_REGISTRY["hp_connect_rate"]["components"] == ("hp_answered_calls", "hp_total_calls")


def test_connect_rate_alert_value_is_answered_over_calls():
    from services import alert_service
    import inspect
    src = inspect.getsource(alert_service)
    i = src.index('metric == "hp_connect_rate"')
    assert 'cc["answered_calls"] / cc["total_calls"]' in src[i:i + 400]


# ── B5: Agency Ops Bird's Eye and chat state one spend and lead total ────────

def _meta_clients():
    """/dashboard summed cached last_7d buckets of active clients (2,743.35 / 746 on 30 Nov); chat summed every
    client for exactly the window (2,775.00 / 721): a paused client still spending (Plush Aesthetics, 111.49 / 20)
    and stale buckets (Contoured Body Bedford 14-20 Nov, 72.27 / 32; Lizzie Jayne's 22-28 Nov) made the gap."""
    s, e = constants.ghl_date_bounds("last_7d")
    stale_s = (date.fromisoformat(s) - timedelta(days=9)).isoformat()
    stale_e = (date.fromisoformat(e) - timedelta(days=9)).isoformat()
    written = (constants.agency_today() + timedelta(days=0)).isoformat() + "T02:00:00+00:00"

    def g(gid, spend, results, window, status="Active", daily=None):
        doc = {"user_id": U, "id": gid, "name": gid.title(), "client_status": status,
               "facebook_cache": {"currency": "GBP", "presets": {"last_7d": {
                   "window": {"start": window[0], "end": window[1]},
                   "metrics": {"insights": {"spend": spend, "results": results, "impressions": 1000, "clicks": 50}}}}}}
        if daily is not None:
            doc["meta_daily_spend"] = daily
            doc["meta_daily_spend_updated_at"] = written
        return doc
    day = lambda n: (date.fromisoformat(e) - timedelta(days=n)).isoformat()
    return [
        g("aura", 83.88, 24, (s, e)),
        g("plush", 111.49, 20, (s, e), status="Inactive"),                          # paused, still spending
        g("contoured", 72.27, 32, (stale_s, stale_e),                               # stale bucket, no spend now
          daily=[{"date": stale_e, "spend": 72.27, "results": 32, "impressions": 900, "clicks": 9}]),
        g("lizzie", 228.45, 73, (stale_s, stale_e),                                 # stale bucket, spending now
          daily=[{"date": day(0), "spend": 120.86, "results": 30, "impressions": 900, "clicks": 9},
                 {"date": day(3), "spend": 100.00, "results": 28, "impressions": 900, "clicks": 9}]),
    ]


def test_agency_window_totals_use_exact_windows_and_every_client():
    from ai.tools.summary_tools import agency_window_totals
    out = agency_window_totals(_meta_clients(), "last_7d")
    assert out["spend_total"] == round(83.88 + 111.49 + 0 + 220.86, 2)
    assert out["leads_total"] == 24 + 20 + 0 + 58
    assert out["leads_source"] == "meta" and out["currency"] == "GBP"
    assert out["paused_with_spend"] == [{"name": "Plush", "spend": 111.49, "leads": 20}]
    assert out["unread"] == []


async def test_agency_window_totals_equal_the_chat_tool(mock_db):
    from ai.tools.summary_tools import agency_window_totals, get_account_summary
    docs = _meta_clients()
    await mock_db["client_groups"].insert_many([dict(d) for d in docs])
    chat = await get_account_summary(mock_db, U, "last_7d")
    meta = agency_window_totals(docs, "last_7d")
    assert round(chat["overall"]["spend"], 2) == meta["spend_total"]
    assert chat["overall"]["leads"] == meta["leads_total"]


def test_client_groups_meta_carries_the_labelled_lead_total():
    from routers.client_groups import _agency_totals_meta
    meta = _agency_totals_meta(_meta_clients(), "last_7d")
    assert meta["leads_source"] == "meta" and meta["leads_total"] == 102 and meta["spend_total"] == 416.23


async def test_client_groups_endpoint_meta_has_the_counts_and_totals(mock_mongo_client, mock_db, monkeypatch):
    """Through GET /api/client-groups itself, with the daily series off (how /dashboard asks): the fields the
    frontend copies are all there, and the daily rows read for the totals are not served."""
    import contextlib
    from routers import client_groups

    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client
    monkeypatch.setattr(client_groups, "get_mongo_client", fake_client)
    calls = {d["id"]: d for d in _clients()}
    docs = []
    for d in _meta_clients():
        extra = calls.get(d["id"], {})
        docs.append({**extra, **d, **({"hp_daily_calls": extra["hp_daily_calls"]} if "hp_daily_calls" in extra else {})})
    docs += [d for gid, d in calls.items() if gid not in {x["id"] for x in docs}]
    await mock_db["client_groups"].insert_many(docs)
    out = await client_groups.get_client_groups(date_preset="last_7d", include_daily=False, current_user=U)
    meta = out["meta"]
    tool = await hp_tools.get_call_center_stats(mock_db, U, "last_7d")
    for k in ("clients_with_call_centre", "clients_with_calls", "clients_no_call_centre", "not_counted"):
        assert meta[k] == tool[k], k
    assert (meta["leads_source"], meta["leads_total"], meta["spend_total"]) == ("meta", 102, 416.23)
    assert all(g["facebook"].get("daily_spend") is None for g in out["client_groups"] if g.get("facebook"))
    assert all("meta_daily_spend_updated_at" not in g for g in out["client_groups"])


def test_agency_window_totals_label_what_a_page_load_cannot_read_live():
    """A Los Angeles account refreshed at 01:05 UTC (17:05 the day before, its time) has a bucket a day behind and
    daily rows whose last day was still running: used and labelled. An expired Meta connection has neither: left
    out and named (chat's live read fails for it too)."""
    from datetime import datetime, timezone
    from ai.tools.summary_tools import agency_window_totals
    s, e = constants.ghl_date_bounds("last_7d")
    early = datetime.combine(constants.agency_today(), datetime.min.time(), timezone.utc).replace(hour=1, minute=5)
    behind = ((date.fromisoformat(s) - timedelta(days=1)).isoformat(), (date.fromisoformat(e) - timedelta(days=1)).isoformat())
    la = {"user_id": U, "id": "lizzie", "name": "Lizzie", "ad_account_timezone": "America/Los_Angeles",
          "facebook_cache": {"currency": "GBP", "presets": {"last_7d": {
              "window": {"start": behind[0], "end": behind[1]},
              "metrics": {"insights": {"spend": 228.45, "results": 73}}}}},
          "meta_daily_spend_updated_at": early.isoformat(),
          "meta_daily_spend": [{"date": e, "spend": 20.0, "results": 5, "impressions": 10, "clicks": 1},
                               {"date": s, "spend": 30.0, "results": 6, "impressions": 10, "clicks": 1}]}
    expired = {"user_id": U, "id": "cb", "name": "Contoured", "meta_token_error": True,
               "facebook_cache": {"currency": "GBP", "presets": {"last_7d": {
                   "window": {"start": "2026-11-14", "end": "2026-11-20"},
                   "metrics": {"insights": {"spend": 72.27, "results": 32}}}}},
               "meta_daily_spend_updated_at": "2026-11-20T07:04:47", "meta_daily_spend": []}
    out = agency_window_totals([la, expired], "last_7d")
    assert (out["spend_total"], out["leads_total"]) == (50.0, 11)
    assert [p["name"] for p in out["partial_last_day"]] == ["Lizzie"]
    assert out["unread"] == [{"name": "Contoured", "reason": "Meta connection expired"}]


# ── B6: the Calls sub-tab says how many leads were called ────────────────────

async def test_call_center_returns_the_called_lead_total(mock_mongo_client, mock_db, monkeypatch):
    """The Calls tab shows the latest N calls by design (2 pages of 15 against 3,685 calls); the response says how
    many leads had a call in the range, and how many calls, so the tab can label its rows."""
    import contextlib
    from routers import hotprospector as hp

    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client

    async def creds(user_id, mongo_client):
        return {"api_uid": "x", "api_key": "y"}
    monkeypatch.setattr(hp, "get_mongo_client", fake_client)
    monkeypatch.setattr(hp, "get_hotprospector_credentials", creds)
    # mongomock has $substr but not $substrCP; on the ASCII ISO dates the endpoint reads they are the same.
    from mongomock import aggregate as mm
    real = mm._Parser._handle_string_operator
    monkeypatch.setattr(mm._Parser, "_handle_string_operator",
                        lambda self, op, values: real(self, "$substr" if op == "$substrCP" else op, values))
    s, e = constants.ghl_date_bounds("last_7d")
    before = (date.fromisoformat(s) - timedelta(days=1)).isoformat()

    def lead(i, *days):
        return {"user_id": U, "ghl_location_id": "loc", "created_at": f"2026-01-{i + 1:02d}",
                "lead_data": {"lead_id": str(i), "call_logs": [{"call_time_iso": f"{d}T10:00:00"} for d in days],
                              "call_logs_count": len(days)}}
    await mock_db["hotprospector_leads"].insert_many([
        lead(0, s, e), lead(1, e), lead(2, before), lead(3), *(lead(10 + i, s) for i in range(40))])
    out = await hp.get_hp_call_center(location_id=None, start_date=s, end_date=e, skip=0, limit=30, has_calls=True,
                                      refresh=False, current_user=U)
    assert out["called_leads_total"] == out["meta"]["called_leads_total"] == 42
    assert out["calls_total"] == 2 + 1 + 40
    assert len(out["data"]) == 30
