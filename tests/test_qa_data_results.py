"""
QA 2026-11-29 — result shaping (O2, O3, O7, O9, O10, O11).

O2: get_account_summary(preset="2026-10") read a cache key that doesn't exist and
answered £0 for everyone. Unknown presets are an error listing the valid ones;
a YYYY-MM month reads Meta's monthly figures.
O3: the summary was over the chat budget (ghl_top_tags on 20 rows) and the model
called it ~6 times; chat gets a compact form and a third identical call is refused.
O7: "top 5 clients" was the first 5 alphabetically.
O9-O11: one lead definition, spend per currency, CPL computed by the tool and a
rank-by-CPL option with a minimum spend.
"""

import json

import pytest

from ai.config import MAX_RESULT_CHARS
from ai.tools import compare_tools, ghl_tools, summary_tools
from ai.tools.registry import ToolRegistry
from ai.tools.result_shaping import serialize_with_truncation, shape_for_chat

U = "u@example.com"


def _g(gid, name, spend, results, currency="GBP", preset="last_7d", **extra):
    return {"id": gid, "user_id": U, "name": name,
            "facebook_cache": {"currency": currency, "presets": {preset: {"metrics": {"insights": {
                "spend": spend, "results": results, "total_leads": results + 3, "impressions": 1000,
                "clicks": 10, "reach": 500}}}}},
            "gohighlevel_cache": {"metrics": {"total_contacts": 9, "tag_breakdown": {f"tag {i}": i for i in range(30)}}},
            **extra}


# ── O2 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("call", [
    lambda db: summary_tools.get_account_summary(db, U, preset="last_fortnight"),
    lambda db: ghl_tools.get_ghl_opportunity_stats(db, U, preset="Oct 2026"),
    lambda db: ghl_tools.get_ghl_tag_breakdown(db, U, preset="last_90d"),
    lambda db: compare_tools.compare_periods(db, U, "last_fortnight", "this_week"),
])
async def test_unknown_presets_are_errors_listing_the_valid_ones(mock_db, call):
    out = await call(mock_db)
    assert "Unknown preset" in out["error"] and "last_30d" in out["error"]


async def test_compare_accepts_the_this_week_alias(mock_db):
    out = await compare_tools.compare_periods(mock_db, U, "last_7d", "this_week")
    from ai.tools.window_check import preset_dates
    assert "error" not in out and out["preset_b"] == "this_week"
    assert (out["window_b"]["start"], out["window_b"]["end"]) == preset_dates("this_week_mon_today")


async def test_a_calendar_month_reads_the_monthly_insights(mock_db, monkeypatch):
    await mock_db["client_groups"].insert_one(_g("g1", "Acme", 0, 0))
    seen = {}

    async def monthly(db, user_id, year, group_ids=None):
        seen["year"] = year
        return {"groups": [{"group_id": "g1", "group_name": "Acme", "months": [
            {"month": "2026-09", "spend": 1.0, "results": 1},
            {"month": "2026-10", "spend": 300.0, "results": 20, "impressions": 9000, "clicks": 90, "reach": 4000}]}]}

    monkeypatch.setattr("ai.tools.meta_live_tools.get_meta_insights_monthly", monthly)
    out = await summary_tools.get_account_summary(mock_db, U, preset="2026-10")
    assert seen == {"year": 2026}
    assert out["window"] == {"preset": "2026-10", "start": "2026-10-01", "end": "2026-10-31", "includes_today": False,
                             "window_text": "Thu 1 – Sat 31 Oct 2026"}   # in words (QA5 A3)
    row = out["groups"][0]
    assert (row["spend"], row["leads"], row["cpl"]) == (300.0, 20.0, 15.0)


# ── O9 / O10 / O11 ────────────────────────────────────────────────────────────

async def test_one_lead_count_and_a_tool_computed_cpl(mock_db):
    await mock_db["client_groups"].insert_one(_g("g1", "Palm Peach", 108.03, 16))
    out = await summary_tools.get_account_summary(mock_db, U)
    row = out["groups"][0]
    assert row["leads"] == 16 and row["cpl"] == 6.75
    assert "total_leads" not in row and "total_leads" not in out["overall"]
    assert "results" in out["lead_definition"]
    assert out["window"]["preset"] == "last_7d" and out["window"]["includes_today"] is False


async def test_spend_is_never_added_across_currencies(mock_db):
    await mock_db["client_groups"].insert_many([_g("g1", "UK", 100.0, 10, "GBP"), _g("g2", "US", 50.0, 5, "USD"),
                                                _g("g3", "UK2", 20.0, 2, "GBP")])
    out = await summary_tools.get_account_summary(mock_db, U)
    assert out["overall"]["spend"] is None and out["overall"]["cpl"] is None and "GBP" in out["overall"]["note"]
    assert out["totals_by_currency"]["GBP"]["spend"] == 120.0 and out["totals_by_currency"]["GBP"]["clients"] == 2
    assert out["totals_by_currency"]["USD"]["cpl"] == 10.0


async def test_rank_by_cpl_with_a_minimum_spend(mock_db):
    await mock_db["client_groups"].insert_many([
        _g("g1", "Cheap but tiny", 5.0, 5),      # CPL 1, below the minimum spend
        _g("g2", "Good", 100.0, 20),             # CPL 5
        _g("g3", "Big spender", 900.0, 30),      # CPL 30
        _g("g4", "No leads", 200.0, 0),
    ])
    out = await summary_tools.get_account_summary(mock_db, U, sort_by="cpl")
    names = [g["group_name"] for g in out["groups"]]
    assert names[:2] == ["Good", "Big spender"]
    assert [g.get("rank") for g in out["groups"][:2]] == [1, 2]
    assert set(names[2:]) == {"Cheap but tiny", "No leads"} and "rank" not in out["groups"][2]
    assert (await summary_tools.get_account_summary(mock_db, U, sort_by="vibes"))["error"]


# ── O3 ──────────────────────────────────────────────────────────────────────

async def test_the_chat_gets_a_compact_summary_that_fits(mock_db):
    await mock_db["client_groups"].insert_many([_g(f"g{i}", f"Client number {i}", 10.0 * i, i) for i in range(30)])
    raw = await summary_tools.get_account_summary(mock_db, U)
    chat = shape_for_chat("get_account_summary", raw)
    text = serialize_with_truncation(chat)
    assert len(text) < MAX_RESULT_CHARS and "_truncated" not in text
    assert "ghl_top_tags" not in text and len(chat["groups"]) == 20
    assert {"group_name", "spend", "leads", "cpl"} <= set(chat["groups"][0])


async def test_a_third_identical_tool_call_is_refused(mock_db, monkeypatch):
    from ai.orchestrator import run_chat
    from ai.providers.base import BaseLLMProvider, ProviderResponse, ToolCall

    runs = []

    async def summary(db, user_id, **kw):
        runs.append(kw)
        return {"ok": True}

    reg = ToolRegistry()
    reg.register("get_account_summary", "s", {"type": "object", "properties": {}}, summary)
    seen = []

    class Scripted(BaseLLMProvider):
        def __init__(self):
            self.model, self.n = "stub", 0

        async def chat_completion(self, messages, tools=None, tool_choice="auto", temperature=0.3, max_tokens=2048):
            seen.append(messages[-1])
            self.n += 1
            if self.n <= 3:
                return ProviderResponse(content=None, finish_reason="tool_calls", tool_calls=[
                    ToolCall(id=f"c{self.n}", name="get_account_summary", arguments=json.dumps({"preset": "last_7d"}))])
            return ProviderResponse(content="Done.")

    monkeypatch.setattr("ai.orchestrator.mcp_client.needs_mcp", lambda allowed: False)
    monkeypatch.setattr("ai.orchestrator.mcp_client.MCP_TOOL_NAMES", set())
    await run_chat(provider=Scripted(), tool_registry=reg, db=mock_db, user_id=U, message="biggest mover?")
    assert len(runs) == 2
    third = json.loads(seen[3]["content"])
    assert third["error"] == "repeated_call"


# ── O7 ──────────────────────────────────────────────────────────────────────

async def test_opportunity_stats_rank_by_the_asked_figure(mock_db):
    await mock_db["client_groups"].insert_many([
        {"id": f"g{i}", "user_id": U, "name": name, "ghl_location_id": f"l{i}",
         "ghl_opp_cache": {"last_30d": {"won": won, "won_revenue": rev, "total_opportunities": 10}}}
        for i, (name, won, rev) in enumerate([("Alpha", 1, 900.0), ("Bravo", 7, 100.0), ("Zulu", 4, 5000.0)])
    ])
    by_won = await ghl_tools.get_ghl_opportunity_stats(mock_db, U, preset="last_30d")
    assert [g["group_name"] for g in by_won["groups"]] == ["Bravo", "Zulu", "Alpha"]
    assert (by_won["shown"], by_won["total"], by_won["sorted_by"]) == (3, 3, "won")
    by_rev = await ghl_tools.get_ghl_opportunity_stats(mock_db, U, preset="last_30d", sort_by="won_revenue")
    assert by_rev["groups"][0]["group_name"] == "Zulu"


async def test_opportunity_stats_never_serve_lifetime_under_a_window_label(mock_db):
    await mock_db["client_groups"].insert_one({
        "id": "g1", "user_id": U, "name": "Acme", "ghl_location_id": "l1",
        "ghl_opp_cache": {"maximum": {"won": 99, "total_opportunities": 200}}})
    out = await ghl_tools.get_ghl_opportunity_stats(mock_db, U, preset="last_7d")
    assert out["groups"][0]["won"] == 0 and out["groups"][0]["note"]
    assert (await ghl_tools.get_ghl_opportunity_stats(mock_db, U))["groups"][0]["won"] == 99
