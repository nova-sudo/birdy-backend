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
