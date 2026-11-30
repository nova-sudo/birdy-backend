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
