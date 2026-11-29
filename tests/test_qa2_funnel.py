"""QA round 2, D7: the funnel had no stages for a client without a landing page (Lizzie Jayne's), and the
answer wrote its won revenue in dollars for a GBP client (D10)."""

from services import full_funnel as ff


def test_d7_stages_from_whatever_exists_and_the_real_leak():
    counts = {"impressions": 26831, "clicks": 1517, "leads": 71, "tracked_leads": 71, "contacted": 11,
              "booked": 4, "won": 1}
    stages, leak = ff.stages_from(counts)
    assert [s["key"] for s in stages] == ["impressions", "clicks", "leads", "tracked_leads", "contacted", "booked", "won"]
    assert stages[4]["from_previous_pct"] == 15.5 and stages[4]["lost"] == 60
    # Not impressions -> clicks (that is CTR): the worst real step.
    assert leak == {"from": "Leads matched in Birdy", "to": "Contacted", "kept_pct": 15.5, "lost": 60}
    only_meta, _ = ff.stages_from({"impressions": 10, "clicks": 2, "leads": 1})
    assert [s["key"] for s in only_meta] == ["impressions", "clicks", "leads"]


async def test_d7_build_for_a_client_with_no_landing_page(mock_db, mock_mongo_client, monkeypatch):
    from ai.tools import period_windows as pw
    await mock_db["users"].insert_one({"user_id": "u", "default_currency": "GBP"})
    await mock_db["client_groups"].insert_one({"user_id": "u", "id": "lj", "hotprospector_group_id": "hp1"})

    async def totals(db, user_id, start, end, group_ids=None):
        t = pw.totals({"spend": 225.47, "impressions": 26831, "clicks": 1517, "results": 71})
        return {"lj": t}, {"lj": {"name": "Lizzie Jayne's", "currency": "GBP"}}, {"start": start, "end": end}, []

    async def leads(*a, **k):
        return [{"client_group_id": "lj", "ghl_opportunity_status": "won", "ghl_opportunity_value": 1396}] + \
               [{"client_group_id": "lj"} for _ in range(70)]
    monkeypatch.setattr(pw, "client_totals", totals)
    monkeypatch.setattr("services.ad_leads.fetch_ad_leads", leads)
    out = await ff.build(mock_db, "u", mock_mongo_client, ["lj"], "2026-11-22", "2026-11-28")
    [row] = out["clients"]
    keys = [s["key"] for s in row["stages"]]
    assert keys[:4] == ["impressions", "clicks", "leads", "tracked_leads"] and "won" in keys
    assert "showed" not in keys and row["showed_note"]          # wins but no attendance tracking
    assert "contacted" not in keys and row["contacted_note"]    # a win with no call: calls aren't tracked
    assert row["won_revenue_text"] == "£1,396" and row["spend_text"] == "£225"
    assert ff.compact(row)["won_revenue_text"] == "£1,396"
