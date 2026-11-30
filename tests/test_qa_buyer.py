"""QA brief 2026-11-29, Marketing Guru items M2 M3 M4 M7 M9 M10 M11 M12 M13 M14 M15. Meta is always faked
(services/meta_buyer's graph_get / graph_list / graph_post); mongomock; scripted providers."""

import json
from datetime import date, datetime, timedelta
from core.constants import agency_today

import pytest

from ai.agents.claims import CLAIMS
from ai.agents.store import AGENTS, TYPE_STOCK
from ai.team import buyer_proposals as bp
from ai.team import definitions as defs
from ai.team import delegation
from ai.team import proposals as team_proposals
from ai.team import route as rt
from ai.team import sub_agent_fit
from ai.tools import buyer_apply, buyer_tools as bt
from services import cpl_targets
from services import meta_buyer as mb
from tests.test_agent_team import G1, TeamProvider, U, call, chat, isolate, registry, say  # noqa: F401

ACT = "act_111"


class FakeMeta:
    """Graph objects by id, edge lists by path, every call recorded."""

    def __init__(self, objects=None, lists=None, fail=None):
        self.objects, self.lists, self.fail = dict(objects or {}), dict(lists or {}), dict(fail or {})
        self.gets, self.posts = [], []

    async def get(self, path, params, token):
        self.gets.append((path, dict(params)))
        if path in self.fail:
            raise self.fail[path]
        if path == "":
            return {i: self.objects.get(i, {}) for i in params["ids"].split(",")}
        if path == "me":
            return {"id": "1"}
        return dict(self.objects.get(path) or {})

    async def list(self, path, params, token, max_pages=5):
        self.gets.append((path, dict(params)))
        rows = self.lists.get(path, [])
        return rows(params) if callable(rows) else [dict(r) for r in rows]

    async def post(self, path, data, token):
        self.posts.append((path, dict(data)))
        if path.endswith("/copies"):
            return {"copied_adset_id": "copy1", "ad_object_ids": [{"copied_id": "x"}]}
        oid = path
        if oid in self.objects:
            for k in ("daily_budget", "lifetime_budget", "bid_strategy", "bid_amount"):
                if k in data:
                    self.objects[oid][k] = data[k]
        return {"success": True}


@pytest.fixture
def meta(monkeypatch):
    fake = FakeMeta()

    async def token(mongo_client, user_id):
        return "tok"

    async def token_doc(mongo_client, user_id):
        return {"access_token": "tok", "expires_at": datetime.utcnow() + timedelta(days=3)}

    monkeypatch.setattr(mb, "graph_get", fake.get)
    monkeypatch.setattr(mb, "graph_list", fake.list)
    monkeypatch.setattr(mb, "graph_post", fake.post)
    monkeypatch.setattr(mb, "token_for", token)
    monkeypatch.setattr(mb, "token_doc", token_doc)
    return fake


async def _client(db, gid=G1, name="Aura", act=ACT, **extra):
    await db["client_groups"].insert_one({"user_id": U, "id": gid, "name": name, "meta_ad_account_id": act,
                                          "ad_account_currency": "GBP", **extra})


def _frame(agent="media_buyer", **kw):
    return rt.new_turn(agent, **kw)


def _ctx(db):
    return {"db": db, "user_id": U, "mongo_client": db.client}


# ── money units ──────────────────────────────────────────────────────────────

def test_minor_units():
    assert mb.to_major("5000", "GBP") == 50.0 and mb.to_minor(50, "GBP") == 5000
    assert mb.to_major("5000", "JPY") == 5000.0 and mb.to_minor(5000, "JPY") == 5000
    assert mb.to_major(None, "GBP") is None


# ── M2: proposals in Marketing Guru's own chat ───────────────────────────────

async def test_m2_media_buyer_own_chat_proposes_with_the_same_card(mock_db, registry):
    p = TeamProvider({"media_buyer": [call("propose_action", title="Pause 'Spring' in Aura", detail="CPL 3x target",
                                           kind="other"), say("Proposed: waiting for your approval.")]})
    out = await chat(p, registry, mock_db, agent="media_buyer")
    assert "propose_action" in p.offered("media_buyer")
    [prop] = out["proposals"]
    assert prop["agent"] == "media_buyer" and prop["status"] == "pending" and prop["proposed_by"] == "media_buyer"
    assert (await mock_db["ai_conversation_log"].find_one({"role": "assistant"}))["proposals"][0]["id"] == prop["id"]


async def test_m2_sales_coach_own_chat_unchanged(mock_db, registry):
    p = TeamProvider({})
    await chat(p, registry, mock_db, agent="sales_coach")
    assert "propose_action" not in p.offered("sales_coach")


# ── M3: pacing and budgets ───────────────────────────────────────────────────

async def test_m3_pacing_lists_every_client_and_filters(mock_db):
    for i in range(7):
        await mock_db["client_groups"].insert_one({
            "user_id": U, "id": f"g{i}", "name": chr(65 + i) + "-client", "targets": {"monthly_spend": 1000},
            "facebook_cache": {"this_month": {"metrics": {"insights": {"spend": 100 * i}}}}})
    out = await bt.get_budget_pacing(mock_db, U)
    assert out["clients_total"] == 7 and len(out["clients"]) == 7
    assert sum(out["summary"].values()) == 7
    one = await bt.get_budget_pacing(mock_db, U, group_ids=["g3"])
    assert [c["client"]["id"] for c in one["clients"]] == ["g3"]


async def test_m3_get_budgets_cbo_abo_and_learning(mock_db, meta):
    await _client(mock_db)
    meta.lists[f"{ACT}/adsets"] = [
        {"id": "s1", "name": "ABO set", "campaign": {"id": "c1", "name": "ABO camp"}, "daily_budget": "2500",
         "budget_remaining": "1200", "bid_strategy": "LOWEST_COST_WITHOUT_CAP", "effective_status": "ACTIVE",
         "learning_stage_info": {"status": "FAIL", "conversions": 3}, "issues_info": [{"level": "AD_SET",
                                                                                        "error_summary": "Audience too small"}]},
        {"id": "s2", "name": "CBO set A", "campaign": {"id": "c2", "name": "CBO camp", "daily_budget": "10000"}},
        {"id": "s3", "name": "CBO set B", "campaign": {"id": "c2", "name": "CBO camp", "daily_budget": "10000"}},
    ]
    meta.lists[f"{ACT}/campaigns"] = [{"id": "c2", "name": "CBO camp", "daily_budget": "10000", "spend_cap": "0",
                                       "budget_remaining": "4000"}, {"id": "c1", "name": "ABO camp"}]
    out = await bt.get_budgets(mock_db, U, level="adset")
    [cl] = out["clients"]
    s1, s2, _ = cl["adsets"]
    assert s1["budget_level"] == "ABO" and s1["daily_budget"] == 25.0 and s1["budget_remaining"] == 12.0
    assert s1["learning"]["learning_limited"] is True and s1["issues"][0]["error_summary"] == "Audience too small"
    assert s2["budget_level"] == "CBO" and s2["campaign_daily_budget"] == 100.0 and "daily_budget" not in s2
    assert cl["total_daily_budget"] == 125.0       # the CBO campaign counted once
    assert json.loads(meta.gets[0][1]["filtering"]) == [{"field": "effective_status", "operator": "IN",
                                                         "value": ["ACTIVE"]}]
    camps = (await bt.get_budgets(mock_db, U, level="campaign"))["clients"][0]["campaigns"]
    assert camps[0]["budget_level"] == "CBO" and camps[0].get("spend_cap") is None and camps[1]["budget_level"] == "ABO"


async def test_m3_scoped_client_filters_its_campaigns(mock_db, meta):
    await _client(mock_db, meta_campaign_ids=["c9"])
    await bt.get_budgets(mock_db, U, level="campaign", include_paused=True)
    assert json.loads(meta.gets[0][1]["filtering"]) == [{"field": "id", "operator": "IN", "value": ["c9"]}]


# ── M4: CPL targets ──────────────────────────────────────────────────────────

def _ads(cpls, leads=4):
    return [{"spend": c * leads, "results": leads} for c in cpls]


def test_m4_derived_band_and_implausible_default():
    band = cpl_targets.derived_band(_ads([3.0, 4.0, 5.0]))
    assert band["median"] == 4.0 and band["low"] == 3.2 and band["high"] == 5.0
    res = cpl_targets.resolve(50, 50, band)
    assert res["source"] == "agency_default" and res["trusted"] is False and res["implausible"] is True
    assert res["target"] == 5.0 and "not a meaningful target" in res["note"]
    own = cpl_targets.resolve(6, 50, band)
    assert own["source"] == "own" and own["target"] == 6.0 and own["trusted"]
    none = cpl_targets.resolve(None, 50, None)
    assert none["source"] == "none" and none["target"] is None
    assert cpl_targets.derived_band(_ads([3.0], leads=1)) is None       # too little data


async def test_m4_get_cpl_targets_and_runner_context(mock_db):
    await mock_db["users"].insert_one({"user_id": U, "default_targets": {"cpl": 50}})
    await mock_db["client_groups"].insert_many([
        {"user_id": U, "id": "g1", "name": "Aura", "targets": {"cpl": 50},
         "facebook_cache": {"last_30d": {"ads": _ads([3.0, 4.0, 5.0])}}},
        {"user_id": U, "id": "g2", "name": "Beaulea", "targets": {"cpl": 8}}])
    out = await bt.get_cpl_targets(mock_db, U)
    assert out["counts"] == {"own": 1, "agency_default": 1, "none": 0} and out["implausible"] == ["Aura"]
    from ai.agents.snapshot import load_client_ctx
    ctx = await load_client_ctx(mock_db, U, "g1", {"_id": "a1"})
    assert ctx.target_cpl == 50 and ctx.target_source == "agency_default"
    assert (await load_client_ctx(mock_db, U, "g2", {"_id": "a1"})).target_source == "own"


# ── M7: learning phase and issues on ad set reads ────────────────────────────

def test_m7_adset_row_carries_learning_and_issues():
    from ai.tools.creative_tools import adset_row
    row = adset_row({"id": "s", "name": "S", "effective_status": "ACTIVE", "compatible": True, "reason": None,
                     "learning_stage_info": {"status": "LEARNING", "conversions": 12, "last_sig_edit_ts": 1764000000},
                     "issues_info": [{"level": "AD_SET", "error_code": 1, "error_summary": "x", "extra": 1}]})
    assert row["learning"]["status"] == "LEARNING" and row["learning"]["conversions_since_last_edit"] == 12
    assert row["learning"]["last_significant_edit"] and row["issues"] == [{"level": "AD_SET", "error_code": 1,
                                                                            "error_summary": "x"}]
    assert adset_row({"id": "s", "compatible": True, "reason": None})["learning"] is None
    from integrations.facebook_utils.meta_creative_reader import ADSET_FIELDS
    assert "learning_stage_info" in ADSET_FIELDS and "issues_info" in ADSET_FIELDS


# ── M9: the period and the booked definition travel with an ask ─────────────

async def test_m9_ask_carries_dates_and_booked_definition(mock_db, registry):
    from ai.team.setup import TEAM_AGENTS, row_id
    await mock_db[TEAM_AGENTS].insert_one({"_id": row_id("sales_coach", U), "user_id": U,
                                           "settings": {"outcomes": {"booked": {"kind": "tag", "value": "Booked Call"}}}})
    p = TeamProvider({
        "birdy": [call("ask_media_buyer", question="Which ads brought booked calls?", client="agency",
                       start_date="2026-11-16", end_date="2026-11-22"), say("ok")],
        "media_buyer": [say("Answer.")]})
    await chat(p, registry, mock_db, agent="birdy")
    asked = next(m for r, _, m in p.calls if r == "media_buyer")
    text = asked[-1]["content"]
    assert "Period: Mon 2026-11-16 to Sun 2026-11-22 (7 days, inclusive)" in text
    assert 'Booked means the GoHighLevel tag "Booked Call"' in text


async def test_m9_bad_dates_refused_and_window_inherited():
    frame = _frame()
    w, err = delegation.ask_window({"start_date": "2026-11-31"}, frame)
    assert w is None and "real days" in err
    frame.window = {"start_date": "2026-11-01", "end_date": "2026-11-07"}
    assert delegation.ask_window({}, frame) == (frame.window, None)
    assert "Sun 2026-11-01" in delegation.window_text(frame.window)


async def test_m9_no_booked_definition_says_so(mock_db):
    txt = await delegation.booked_text(mock_db, U, defs.MEDIA_BUYER, "How many booked?")
    assert "no definition of booked" in txt
    assert await delegation.booked_text(mock_db, U, defs.SALES_COACH, "How many booked?") == ""
    assert await delegation.booked_text(mock_db, U, defs.MEDIA_BUYER, "What was CPL?") == ""


# ── M10: a sub-agent's tools must fit its job ────────────────────────────────

def test_m10_fatigue_job_needs_the_daily_series():
    tools = {"compare_periods", "get_ad_insights", "get_ad_daily_series"}
    bad = sub_agent_fit.check(tools, "Creative Fatigue Monitor: flag ads whose CPL is rising", ["compare_periods"])
    assert bad["code"] == "tools_cant_do_job" and bad["add_tools"] == ["get_ad_daily_series"]
    assert sub_agent_fit.check(tools, "Creative Fatigue Monitor", ["get_ad_daily_series"]) is None
    assert sub_agent_fit.check(tools, "Morning spend summary", ["get_ad_insights"]) is None
    none = sub_agent_fit.check({"get_ad_insights"}, "watch ad fatigue", ["get_ad_insights"])
    assert none["missing"] and "No tool of yours" in none["error"]


async def test_m10_propose_sub_agent_refused_with_reason(mock_db, registry):
    from tests.test_agent_pinning import tool_call
    p = TeamProvider({"media_buyer": [tool_call("propose_sub_agent", {
        "name": "Creative Fatigue Monitor", "purpose": "Spot ads whose CPL is rising", "instructions": "Daily.",
        "tools": ["compare_periods"], "clients": "all"}), say("ok")]})
    await chat(p, registry, mock_db, agent="media_buyer")
    tool_msg = next(m for m in p.calls[-1][2] if m["role"] == "tool")
    body = json.loads(tool_msg["content"])
    assert body["ok"] is False and body["add_tools"] == ["get_ad_daily_series"]
    from ai.agents.sub_agents.core import SUB_AGENTS
    assert await mock_db[SUB_AGENTS].count_documents({}) == 0


# ── M11: ad-level daily series and fatigue ───────────────────────────────────

def _day(d, spend, imp, clicks, leads):
    return {"date": d, "spend": spend, "impressions": imp, "link_clicks": clicks, "leads": leads}


def test_m11_fatigue_score():
    tired = [_day(f"d{i}", 20, 1000, 20 if i < 4 else 8, 4 if i < 4 else 1) for i in range(8)]
    f = bt.fatigue(tired, 4.5, 75)
    assert f["label"] == "fatigued" and f["score"] >= 60 and any("CTR down" in r for r in f["reasons"])
    fresh = [_day(f"d{i}", 20, 1000, 20, 4) for i in range(8)]
    assert bt.fatigue(fresh, 1.3, 10)["label"] == "fresh"
    assert bt.fatigue([_day("d", 1, 10, 0, 0)] * 2, None, None)["label"] == "too_little_data"


async def test_m11_daily_series(mock_db, meta):
    await _client(mock_db)
    start = agency_today() - timedelta(days=4)

    def daily(params):
        if params.get("date_preset") == "maximum":
            return [{"ad_id": "a1", "impressions": "9000", "reach": "2000", "frequency": "4.5"}]
        assert params["time_increment"] == 1 and params["level"] == "ad"
        return [{"ad_id": "a1", "ad_name": "Hook", "date_start": (start + timedelta(days=i)).isoformat(),
                 "spend": "20", "impressions": "1000", "inline_link_clicks": "20" if i < 2 else "8",
                 "frequency": "1.1", "actions": [{"action_type": "lead", "value": "4" if i < 2 else "1"}]}
                for i in range(4)]
    meta.lists[f"{ACT}/insights"] = daily
    meta.objects["a1"] = {"created_time": (agency_today() - timedelta(days=70)).isoformat() + "T00:00:00+0000",
                          "effective_status": "ACTIVE"}
    out = await bt.get_ad_daily_series(mock_db, U, start_date=start.isoformat(),
                                       end_date=(start + timedelta(days=3)).isoformat())
    [ad] = out["clients"][0]["ads"]
    assert ad["lifetime_frequency"] == 4.5 and ad["creative_age_days"] == 70 and len(ad["daily"]) == 4
    assert ad["daily"][0]["cpl"] == 5.0 and ad["daily"][0]["ctr"] == 2.0 and ad["fatigue"]["label"] == "fatigued"
    assert out["window"]["start_date"] == start.isoformat()
    assert (await bt.get_ad_daily_series(mock_db, U, start_date="2026-01-01", end_date="2026-12-01"))["error"]


# ── M12: breakdowns ──────────────────────────────────────────────────────────

async def test_m12_breakdowns(mock_db, meta):
    await _client(mock_db)
    meta.lists[f"{ACT}/insights"] = [
        {"age": "25-34", "gender": "female", "spend": "60", "impressions": "3000", "inline_link_clicks": "30",
         "actions": [{"action_type": "lead", "value": "6"}]},
        {"age": "45-54", "gender": "male", "spend": "40", "impressions": "1000", "inline_link_clicks": "5"}]
    out = await bt.get_breakdowns(mock_db, U, breakdown="age_gender", start_date="2026-11-01", end_date="2026-11-07")
    assert meta.gets[-1][1]["breakdowns"] == "age,gender"
    top, low = out["clients"][0]["rows"]
    assert top["age"] == "25-34" and top["cpl"] == 10.0 and top["spend_share_pct"] == 60.0 and low["cpl"] is None
    await bt.get_breakdowns(mock_db, U, breakdown="hourly", start_date="2026-11-01", end_date="2026-11-01")
    assert "reach" not in meta.gets[-1][1]["fields"]
    assert "breakdown must be" in (await bt.get_breakdowns(mock_db, U, breakdown="zodiac"))["error"]


# ── M13: lead quality and cost per booked call ───────────────────────────────

async def test_m13_lead_quality_by_ad(mock_db, meta):
    from ai.team.setup import TEAM_AGENTS, row_id
    await _client(mock_db)
    await mock_db[TEAM_AGENTS].insert_one({"_id": row_id("sales_coach", U), "user_id": U,
                                           "settings": {"outcomes": {"booked": {"kind": "tag", "value": "booked"}}}})
    day = (agency_today() - timedelta(days=3)).isoformat()

    def contact(cid, tags, status, keys):
        return {"user_id": U, "client_group_id": G1, "client_group_name": "Aura", "contact_id": cid,
                "match_keys": keys, "contact_data": {"attributionSource": {"adId": "ad1", "utmContent": "Hook"},
                                                     "dateAdded": day + "T10:00:00Z", "tags": tags, "email": f"{cid}@x.com",
                                                     "opportunities": [{"status": status, "monetaryValue": 500}]}}
    await mock_db["ghl_contacts"].insert_many([contact("c1", ["Booked"], "won", ["e:c1"]),
                                               contact("c2", ["showed"], "open", ["e:c2"]),
                                               contact("c3", [], "open", ["e:c3"])])
    await mock_db["hotprospector_leads"].insert_one({"user_id": U, "match_keys": ["e:c1"],
                                                     "lead_data": {"call_logs": [{"duration": 95}, {"duration": 0}]}})
    meta.lists[f"{ACT}/insights"] = [{"ad_id": "ad1", "spend": "90"}]
    out = await bt.get_lead_quality_by_ad(mock_db, U)
    [row] = out["rows"]
    assert (row["leads"], row["called"], row["connected"], row["booked"], row["showed"], row["won"]) == (3, 1, 1, 1, 1, 1)
    assert row["spend"] == 90.0 and row["cpl"] == 30.0 and row["cost_per_booked"] == 90.0
    assert out["definitions"]["booked"] == {"kind": "tag", "value": "booked"}


# ── M14: proposal-only Meta changes ──────────────────────────────────────────

ABO = {"id": "s1", "name": "Winners", "account_id": "111", "daily_budget": "5000", "campaign_id": "c1",
       "campaign": {"id": "c1", "name": "Leads"}, "bid_strategy": "LOWEST_COST_WITHOUT_CAP"}


async def _stock(db, budgets=True, cap=None):
    guard = {"max_budget_change_pct": cap} if cap is not None else {}
    await db[AGENTS].insert_one({"_id": "stock1", "user_id": U, "type": TYPE_STOCK, "status": "active",
                                 "permissions": {"budgets": budgets}, "guardrails": guard})
    await db[CLAIMS].insert_one({"user_id": U, "client_group_id": G1, "agent_id": "stock1"})


async def _propose(db, name, frame=None, **args):
    frame = frame or _frame()
    out = json.loads(await bp.handle(name, {"client": G1, "why": "CPL £4 vs £9 account", **args}, frame, _ctx(db)))
    return out, frame


async def _approve(db, frame):
    await db["ai_conversation_log"].insert_one({"user_id": U, "role": "assistant", "proposals": frame.turn.proposals})
    pid = frame.turn.proposals[-1]["id"]
    await team_proposals.claim(db, U, pid, "pending", "approved")
    return pid


async def test_m14_budget_proposal_is_a_card_and_refuses_cbo_and_cap(mock_db, meta):
    await _client(mock_db)
    await _stock(mock_db)
    meta.objects["s1"] = dict(ABO)
    out, frame = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", change_pct=20)
    assert out["ok"] and out["proposed"]
    [prop] = frame.turn.proposals
    assert prop["kind"] == "apply_meta_change" and prop["agent"] == "media_buyer" and prop["status"] == "pending"
    assert prop["payload"]["proposal_id"] == prop["id"] and prop["payload"]["change"]["after"] == 60.0
    assert "50.00 GBP → 60.00 GBP (+20%)" in prop["detail"]
    assert not meta.posts
    over, _ = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", change_pct=80)
    assert not over["ok"] and "at most 50%" in over["error"]
    meta.objects["s2"] = {**ABO, "id": "s2", "daily_budget": None,
                          "campaign": {"id": "c2", "name": "CBO", "daily_budget": "9000"}}
    cbo, _ = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s2", change_pct=10)
    assert "CBO campaign" in cbo["error"]
    meta.objects["s3"] = {**ABO, "id": "s3", "account_id": "999"}
    foreign, _ = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s3", change_pct=10)
    assert "not one of Aura's" in foreign["error"]


async def test_m14_apply_only_after_approval_through_guardrails(mock_db, meta, monkeypatch):
    await _client(mock_db)
    await _stock(mock_db, budgets=False)
    meta.objects["s1"] = dict(ABO)

    async def no_ads(*a, **k):
        return []
    monkeypatch.setattr("ai.agents.meta_state.fetch_adset_ads", no_ads)
    _, frame = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", new_amount=60)
    pid = frame.turn.proposals[-1]["id"]
    await mock_db["ai_conversation_log"].insert_one({"user_id": U, "role": "assistant", "proposals": frame.turn.proposals})
    pending = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert not pending["ok"] and "not approved" in pending["error"] and not meta.posts
    await team_proposals.claim(mock_db, U, pid, "pending", "approved")
    blocked = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert blocked["outcome"] == "blocked" and blocked["blocked_reason"]["code"] == "no_permission" and not meta.posts
    await mock_db[AGENTS].update_one({"_id": "stock1"}, {"$set": {"permissions.budgets": True}})
    done = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert done["ok"] and done["outcome"] == "applied"
    assert meta.posts == [("s1", {"daily_budget": "6000"})]
    again = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert again["outcome"] == "already" and len(meta.posts) == 1
    stored = (await team_proposals.find(mock_db, U, pid))[2]
    assert stored["executed"]["changed"] == ["s1"]


async def test_m14_stale_proposal_refused(mock_db, meta):
    await _client(mock_db)
    await _stock(mock_db)
    meta.objects["s1"] = dict(ABO)
    _, frame = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", new_amount=60)
    pid = await _approve(mock_db, frame)
    meta.objects["s1"]["daily_budget"] = "7000"      # changed in Ads Manager since
    out = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert out["outcome"] == "refused" and "changed since" in out["error"] and not meta.posts


async def test_m14_shift_bid_and_duplicate(mock_db, meta, monkeypatch):
    await _client(mock_db)
    await _stock(mock_db)

    async def no_ads(*a, **k):
        return []
    monkeypatch.setattr("ai.agents.meta_state.fetch_adset_ads", no_ads)
    meta.objects["s1"] = dict(ABO)
    meta.objects["s2"] = {**ABO, "id": "s2", "name": "Testing", "daily_budget": "4000"}
    out, frame = await _propose(mock_db, bp.SHIFT, level="adset", from_id="s2", to_id="s1", amount=15)
    assert out["ok"]
    pid = await _approve(mock_db, frame)
    assert (await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid))["ok"]
    assert meta.posts == [("s2", {"daily_budget": "2500"}), ("s1", {"daily_budget": "6500"})]   # the cut first

    out, frame = await _propose(mock_db, bp.BID, level="adset", object_id="s1", bid_strategy="COST_CAP")
    assert "needs bid_amount" in out["error"]
    out, frame = await _propose(mock_db, bp.BID, level="adset", object_id="s1", bid_strategy="COST_CAP", bid_amount=8)
    pid = await _approve(mock_db, frame)
    assert (await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid))["ok"]
    assert meta.posts[-1] == ("s1", {"bid_strategy": "COST_CAP", "bid_amount": "800"})

    out, frame = await _propose(mock_db, bp.DUPLICATE, adset_id="s1")
    pid = await _approve(mock_db, frame)
    res = await buyer_apply.apply_meta_change(mock_db, U, proposal_id=pid)
    assert res["ok"] and res["executed"]["copied_adset_id"] == "copy1"
    path, data = meta.posts[-1]
    assert path == "s1/copies" and data["status_option"] == "PAUSED" and data["deep_copy"] == "true"


async def test_m14_tools_offered_through_the_chat(mock_db, registry, meta):
    await _client(mock_db)
    meta.objects["s1"] = dict(ABO)
    p = TeamProvider({"media_buyer": [call("propose_budget_change", level="adset", object_id="s1", change_pct=10,
                                           client=G1, why="CPL £4"), say("Waiting for your approval.")]})
    out = await chat(p, registry, mock_db, agent="media_buyer")
    offered = p.offered("media_buyer")
    assert {"propose_budget_change", "propose_shift_budget", "propose_bid_strategy", "propose_duplicate_adset"} <= set(offered)
    assert [x["kind"] for x in out["proposals"]] == ["apply_meta_change"]
    assert "apply_meta_change" in defs.WRITE_TOOLS and "apply_meta_change" in defs.write_tools("media_buyer")
    p2 = TeamProvider({})
    await chat(p2, registry, mock_db, agent="sales_coach")
    assert "propose_budget_change" not in p2.offered("sales_coach")


# ── M15: account health ──────────────────────────────────────────────────────

async def test_m15_account_health_flags(mock_db, meta):
    await _client(mock_db)
    meta.objects[ACT] = {"name": "Aura", "account_status": 3, "disable_reason": 0, "spend_cap": "100000",
                         "amount_spent": "95000", "balance": "42000", "currency": "GBP",
                         "funding_source_details": {"type": 1, "display_string": "Visa *1234"}}
    meta.lists[f"{ACT}/ads"] = [{"id": "ad1", "name": "Hook", "effective_status": "DISAPPROVED",
                                 "ad_review_feedback": {"global": {"Personal attributes": "Ad implies..."}}}]
    meta.lists[f"{ACT}/adsets"] = [{"id": "s1", "name": "Set", "effective_status": "ACTIVE",
                                    "learning_stage_info": {"status": "FAIL"}},
                                   {"id": "s2", "name": "Fine", "effective_status": "ACTIVE",
                                    "learning_stage_info": {"status": "SUCCESS"}}]
    out = await bt.get_account_health(mock_db, U)
    [c] = out["clients"]
    issues = " | ".join(f["issue"] for f in c["flags"])
    assert "unsettled (balance due)" in issues and "UNSETTLED" not in issues and "Spend cap 95% used" in issues and "1 ad(s) rejected" in issues
    assert "Learning Limited" in issues and not c["healthy"]
    assert c["ads_needing_attention"][0]["review_feedback"] == ["Personal attributes: Ad implies..."]
    assert [s["id"] for s in c["adsets_with_issues"]] == ["s1"] and c["account"]["funding"] == "Visa *1234"
    assert out["owner_login"]["valid"] is True and out["owner_login"]["flags"][0]["issue"].startswith("Meta connection expires")


async def test_m15_disabled_account_and_dead_token(mock_db, meta):
    await _client(mock_db)
    meta.objects[ACT] = {"account_status": 2, "disable_reason": 3, "currency": "GBP"}
    meta.fail["me"] = mb.MetaError("expired", code=190)
    out = await bt.get_account_health(mock_db, U)
    assert out["owner_login"]["valid"] is False
    assert any("disabled (payment risk)" in f["issue"] for f in out["clients"][0]["flags"])


# ── registration ─────────────────────────────────────────────────────────────

def test_tools_registered_for_marketing_guru_and_pinned():
    from ai.orchestrator import _AGENT_PINNED_GROUP_IDS_TOOLS
    from ai.tools.registry import ToolRegistry
    reg = ToolRegistry()
    bt.register_buyer_tools(reg)
    assert set(bt.READ_TOOLS) | {bt.APPLY_TOOL} <= set(reg.get_tool_names())
    assert set(bt.READ_TOOLS) <= set(defs.MEDIA_BUYER_READ) and set(bt.READ_TOOLS) <= _AGENT_PINNED_GROUP_IDS_TOOLS
    assert not set(bt.READ_TOOLS) & set(defs.SALES_COACH_READ)
    nested = defs.tool_names("media_buyer", nested=True)
    assert "get_budgets" in nested and "apply_meta_change" not in nested


# ── suggestion currency: never "$" by default (coordinator add-on to M4 / M19) ──

async def test_suggestion_currency_falls_back_to_the_real_currency(mock_db):
    from ai.suggestions.agents.useless_ad_purger import currency_symbol, resolve_currency
    assert await currency_symbol(mock_db, U, {"id": "g", "ad_account_currency": "gbp"}) == "£"
    assert await resolve_currency(mock_db, U, {"id": "g", "facebook_cache": {"original_currency": "EUR"}}) == "EUR"
    await mock_db["facebook_ad_insights"].insert_many([
        {"client_group_id": "g2", "date_start": "2026-11-01", "insight_data": {"account_currency": "USD"}},
        {"client_group_id": "g2", "date_start": "2026-11-20", "insight_data": {"account_currency": "GBP"}}])
    assert await resolve_currency(mock_db, U, {"id": "g2", "facebook_cache": {}}) == "GBP"   # latest row
    await mock_db["users"].insert_one({"user_id": U, "default_currency": "GBP"})
    assert await currency_symbol(mock_db, U, {"id": "g3", "facebook_cache": {}}) == "£"      # owner's default
    assert await currency_symbol(mock_db, "nobody", {"id": "g4", "facebook_cache": {}}) == "$"   # nothing says


async def test_agent_context_uses_the_currency_fallback(mock_db):
    from ai.agents.snapshot import load_client_ctx
    await mock_db["users"].insert_one({"user_id": U, "default_currency": "GBP"})
    await mock_db["client_groups"].insert_one({"user_id": U, "id": "lj", "name": "Lizzie Jayne", "targets": {"cpl": 9}})
    ctx = await load_client_ctx(mock_db, U, "lj", {"_id": "a1"})
    assert ctx.currency_symbol == "£"
