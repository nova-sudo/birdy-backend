"""
Campaign / ad set / ad level data in Slack reports, and alert-fired reports that name what tripped:

- birdy_data "level" on tables, charts and carousels (validation keeps it; rows are campaigns with their client)
- the hints that steer a model off a `campaign_name` metric
- alerts checked per campaign (tracking_mode per_campaign) and the matches they carry on the event
- {{alert_matches}} and "source": "alert_matches" tables, in real sends, test sends and previews
"""
import contextlib
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.crypto import encrypt
from services import alert_matches
from services import report_blocks as rt
from services import report_owner
from services import slack_report_ops as ops
from services import slack_reports as sr
import services.report_events as ev

USER = "agency@x.com"
NAMES = {"g1": "Glow Clinic", "g2": "Smile Co"}
NOW = datetime(2026, 11, 29, 9, 0, tzinfo=timezone.utc)


def camp(cid, name, spend, leads, impressions=1000, clicks=50, reach=800):
    return {"id": cid, "name": name, "spend": spend, "results": leads, "impressions": impressions,
            "clicks": clicks, "reach": reach}


def split_cache(preset, campaigns, insights=None):
    """facebook_cache in the split shape: identity once, numbers per preset."""
    return {
        "entities": {"campaigns": [{"id": c["id"], "name": c["name"], "status": "Active"} for c in campaigns]},
        "presets": {preset: {
            "metrics": {"insights": insights or {"spend": sum(c["spend"] for c in campaigns),
                                                 "results": sum(c["results"] for c in campaigns)}},
            "campaigns": {c["id"]: {k: v for k, v in c.items() if k not in ("id", "name")} for c in campaigns},
        }},
    }


async def seed(db, *, preset="yesterday", slack=True):
    user = {"user_id": USER, "default_currency": "GBP", "timezone": "Europe/London"}
    if slack:
        user["integrations"] = {"slack_bot": {"bot_token_encrypted": encrypt("xoxb-test"), "notify_channel_id": "C_BIRDY"}}
    await db["users"].insert_one(user)
    await db["client_groups"].insert_many([
        {"id": "g1", "user_id": USER, "name": "Glow Clinic", "client_status": "Active",
         "facebook_cache": split_cache(preset, [camp("c1", "Lead gen · Spring", 52.0, 10),     # CPL 5.20
                                                camp("c2", "Retargeting", 30.0, 10),           # CPL 3.00
                                                camp("c3", "Paused test", 0, 0, impressions=0)])},
        # Legacy bucket shape (not refreshed since the split) still reads.
        {"id": "g2", "user_id": USER, "name": "Smile Co", "client_status": "Active",
         "facebook_cache": {preset: {"metrics": {"insights": {"spend": 90, "results": 20}},
                                     "campaigns": [camp("c9", "Smile always on", 90.0, 20),     # CPL 4.50
                                                   camp("c8", "Smile no leads", 25.0, 0)]}}},
    ])


def table(level_bd, kind="data_table", caption="Campaigns"):
    return {"type": kind, "caption": caption, "birdy_data": level_bd}


def template(*blocks, frequency="daily"):
    return {"frequency": frequency, "blocks": list(blocks)}


@pytest.fixture
def slack(monkeypatch):
    from slack_sdk.web.async_client import AsyncWebClient
    posts = []

    async def fake_post(self, **kw):
        posts.append(kw)
        return {"ok": True}

    monkeypatch.setattr(AsyncWebClient, "chat_postMessage", fake_post)
    return posts


def cells(rows):
    return [[c.get("text") for c in r] for r in rows]


# ── Validation ────────────────────────────────────────────────────────────────


def test_validation_keeps_level_and_its_options():
    clean = rt.validate(template(
        table({"level": "campaigns", "metrics": ["spend", "leads", "cpl"], "sort": "cpl", "order": "worst",
               "limit": 5, "client": "Glow Clinic", "total_row": True, "period": "last_7d"}),
        {"type": "data_visualization", "title": "Campaigns", "birdy_data": {"chart": "bar", "by": "campaign",
                                                                          "metrics": ["spend"]}},
        {"type": "carousel", "birdy_data": {"level": "ad", "metrics": ["spend", "cpl"], "limit": 3}},
    ), NAMES)
    t, c, k = (b["birdy_data"] for b in clean["blocks"])
    assert t == {"level": "campaign", "metrics": ["spend", "leads", "cpl"], "sort": "cpl", "order": "worst",
                 "limit": 5, "total_row": True, "period": "last_7d", "clients": ["g1"]}
    assert c["level"] == "campaign" and c["chart"] == "bar" and c["by"] == "client"
    assert k["level"] == "ad" and k["limit"] == 3
    # A stored template keeps its level, so the owner check still sees it as Marketing Guru's.
    assert report_owner.report_owner_for(clean) == report_owner.MEDIA_BUYER


@pytest.mark.parametrize("bd", [
    {"metrics": ["campaign_name", "spend"]},
    {"level": "campaign", "metrics": ["campaign_name", "cpl"]},
])
def test_a_campaign_name_metric_is_refused_with_the_right_way(bd):
    with pytest.raises(rt.TemplateError) as e:
        rt.validate(template(table(bd)), NAMES)
    text = " ".join(e.value.errors)
    assert '"level": "campaign"' in text and "not a metric" in text


def test_a_campaign_name_placeholder_points_at_level_and_alert_matches():
    with pytest.raises(rt.TemplateError) as e:
        rt.validate(template({"type": "section", "text": "Worst: {{campaign_name}}"}), NAMES)
    text = " ".join(e.value.errors)
    assert '"level": "campaign"' in text and "{{alert_matches}}" in text


@pytest.mark.parametrize("bd, message", [
    ({"level": "campaign", "metrics": ["ghl_won_opps"]}, "unknown at level=campaign"),
    ({"level": "region", "metrics": ["spend"]}, "level: campaign, adset or ad"),
    ({"level": "campaign", "metrics": ["spend"], "client": "Nobody"}, "no client called"),
])
def test_level_refusals(bd, message):
    with pytest.raises(rt.TemplateError) as e:
        rt.validate(template(table(bd)), NAMES)
    assert any(message in x for x in e.value.errors)


def test_a_level_chart_has_no_day_split_or_compare():
    with pytest.raises(rt.TemplateError) as e:
        rt.validate(template({"type": "data_visualization", "title": "x", "birdy_data": {
            "chart": "line", "level": "campaign", "metrics": ["spend"], "compare": "previous"}}), NAMES)
    assert any("work only for clients" in x for x in e.value.errors)


def test_alert_matches_source_is_for_tables():
    clean = rt.validate(template(table({"source": "alert_matches", "limit": 5}, caption="What tripped")), NAMES)
    assert clean["blocks"][0]["birdy_data"] == {"source": "alert_matches", "limit": 5}
    with pytest.raises(rt.TemplateError):
        rt.validate(template({"type": "data_visualization", "title": "x",
                              "birdy_data": {"chart": "bar", "source": "alert_matches"}}), NAMES)
    with pytest.raises(rt.TemplateError):
        rt.validate(template(table({"source": "campaigns"})), NAMES)


def test_repair_moves_a_level_written_on_the_block_into_birdy_data():
    fixed, _ = rt.fit_to_slack(template({"type": "data_table", "caption": "C", "level": "campaign",
                                         "metrics": ["spend", "cpl"], "sort": "cpl"}))
    assert fixed["blocks"][0]["birdy_data"]["level"] == "campaign"
    assert rt.validate(fixed, NAMES)["blocks"][0]["birdy_data"]["level"] == "campaign"


def test_a_third_level_chart_becomes_a_campaign_table():
    chart = {"type": "data_visualization", "title": "Campaigns",
             "birdy_data": {"chart": "bar", "level": "campaign", "metrics": ["cpl"], "order": "worst"}}
    fixed, notes = rt.fit_to_slack(template(chart, chart, chart))
    assert fixed["blocks"][2]["type"] == "data_table"
    assert fixed["blocks"][2]["birdy_data"]["level"] == "campaign" and notes


# ── Rendering campaign rows ───────────────────────────────────────────────────


async def render(db, tpl, **kw):
    clean = rt.validate(tpl, NAMES)
    ctx = await rt.build_context(db, USER, clean, NOW, **kw)
    return rt.render(clean, ctx)[0]


async def test_a_campaign_table_ranks_campaigns_across_clients(mock_db):
    await seed(mock_db)
    blocks = await render(mock_db, template(table({"level": "campaign", "metrics": ["spend", "leads", "cpl"],
                                                   "sort": "cpl", "order": "worst", "limit": 3, "total_row": True})))
    assert cells(blocks[0]["rows"]) == [
        ["Campaign", "Client", "Ad spend", "Leads", "Cost per lead"],
        ["Lead gen · Spring", "Glow Clinic", "£52", "10", "£5.20"],
        ["Smile always on", "Smile Co", "£90", "20", "£4.50"],
        ["Retargeting", "Glow Clinic", "£30", "10", "£3.00"],
        ["Total (top 3 of 4)", " ", "£172", "40", "£4.30"],
    ]
    # A CPL with no leads sorts last; the campaign without spend or impressions isn't listed.
    full = await render(mock_db, template(table({"level": "campaign", "metrics": ["cpl"], "order": "worst"})))
    assert [r[0] for r in cells(full[0]["rows"])][1:] == ["Lead gen · Spring", "Smile always on", "Retargeting",
                                                          "Smile no leads"]
    assert cells(full[0]["rows"])[-1][-1] == "n/a"


async def test_one_clients_campaigns_drop_the_client_column(mock_db):
    await seed(mock_db)
    blocks = await render(mock_db, template(table({"level": "campaign", "metrics": ["spend"], "clients": ["Smile Co"]})))
    assert cells(blocks[0]["rows"]) == [["Campaign", "Ad spend"], ["Smile always on", "£90"], ["Smile no leads", "£25"]]


async def test_a_campaign_chart_uses_the_existing_chart_shape(mock_db):
    await seed(mock_db)
    blocks = await render(mock_db, template({"type": "data_visualization", "title": "Spend by campaign",
                                             "birdy_data": {"chart": "bar", "level": "campaign", "metrics": ["spend"],
                                                            "limit": 2}}))
    chart = blocks[0]["chart"]
    assert chart["type"] == "bar"
    assert chart["axis_config"] == {"categories": ["Smile always on", "Lead gen · Spring"], "x_label": "Campaign"}
    assert chart["series"] == [{"name": "Ad spend", "data": [{"label": "Smile always on", "value": 90.0},
                                                             {"label": "Lead gen · Spring", "value": 52.0}]}]


async def test_a_campaign_carousel_and_a_window_without_data(mock_db):
    await seed(mock_db)
    blocks = await render(mock_db, template({"type": "carousel", "birdy_data": {"level": "campaign",
                                                                              "metrics": ["cpl"], "limit": 1}}))
    card = blocks[0]["elements"][0]
    assert card["title"]["text"] == "*Retargeting*" and card["subtitle"]["text"] == "Glow Clinic · yesterday"
    empty = await render(mock_db, template(table({"level": "campaign", "metrics": ["spend"], "period": "last_30d"})))
    assert empty[0]["type"] == "context" and "no data" in empty[0]["elements"][0]["text"]


async def test_an_account_with_no_data_previews_sample_campaigns(mock_db):
    await mock_db["users"].insert_one({"user_id": USER, "default_currency": "GBP"})
    await mock_db["client_groups"].insert_one({"id": "g1", "user_id": USER, "name": "Glow Clinic",
                                               "client_status": "Active"})
    blocks = await render(mock_db, template(table({"level": "campaign", "metrics": ["spend", "cpl"]})),
                          allow_sample=True, preview=True)
    assert len(blocks[0]["rows"]) == 4 and blocks[0]["rows"][1][1]["text"] == "Glow Clinic"


# ── Alerts checked per campaign ───────────────────────────────────────────────


def cpl_alert(**kw):
    return {"id": "a1", "user_id": USER, "name": "CPL over £4", "status": "active", "tracking_mode": "per_campaign",
            "condition": {"metric": "cpl", "operator": "gt", "value": 4, "period": "week"}, "target_group_ids": [],
            **kw}


async def test_a_per_campaign_alert_names_the_campaigns_that_tripped(mock_db, mock_mongo_client):
    from services.alert_service import evaluate_alert
    await seed(mock_db, preset="last_7d")
    result = await evaluate_alert(cpl_alert(), mock_mongo_client)
    assert result["triggered"] is True
    assert result["message"] == "Triggered for: Lead gen · Spring (Glow Clinic), Smile always on (Smile Co)"
    tripped = [(r["entity_name"], r["group_name"], r["current_value"]) for r in result["entity_results"] if r["triggered"]]
    assert tripped == [("Lead gen · Spring", "Glow Clinic", 5.2), ("Smile always on", "Smile Co", 4.5)]
    assert {r["group_id"]: r["triggered"] for r in result["per_client_results"]} == {"g1": True, "g2": True}
    # The client totals alone (Glow £82 / 20 leads = £4.10) would hide which campaign it is; Smile's no-lead
    # campaign has no CPL and isn't counted.
    assert all(r["entity_name"] != "Smile no leads" for r in result["entity_results"])


async def test_a_per_campaign_alert_below_the_line_says_which_is_closest(mock_db, mock_mongo_client):
    from services.alert_service import evaluate_alert
    await seed(mock_db, preset="last_7d")
    result = await evaluate_alert(cpl_alert(condition={"metric": "cpl", "operator": "gt", "value": 9, "period": "week"}),
                                  mock_mongo_client)
    assert result["triggered"] is False
    assert result["message"].startswith("No campaign past the threshold (7 days); closest Lead gen · Spring")


def test_tracking_mode_checks():
    from services.alert_service import tracking_error
    assert tracking_error(None, "cpl", "gt") is None
    assert tracking_error("per_campaign", "cpl", "gt") is None
    assert "operators gt, lt, eq or neq" in tracking_error("per_campaign", "cpl", "pct_rise")
    assert "metric must be one of" in tracking_error("per_adset", "ghl_leads", "gt")
    assert "Invalid tracking_mode" in tracking_error("per_region", "cpl", "gt")


def test_the_alert_job_emails_once_per_tripped_campaign():
    from jobs.alert_jobs import _firing_keys
    keys = _firing_keys({"entity_results": [{"group_id": "g1", "entity_id": "c1", "triggered": True},
                                            {"group_id": "g1", "entity_id": "c2", "triggered": False}]})
    assert keys == {"g1:c1"}


async def test_create_alert_takes_per_campaign(mock_db, set_current_user):
    from ai.mcp import alert_mcp
    set_current_user(USER)
    await seed(mock_db, preset="yesterday", slack=False)
    kw = dict(name="CPL over £4", metric="cpl", operator="gt", value=4, tracking_mode="per_campaign")
    first = await alert_mcp.create_alert.fn(**kw)            # two steps: a preview first, nothing saved
    assert first["preview"]["tracking_mode"] == "per_campaign" and await mock_db["alerts"].count_documents({}) == 0
    made = await alert_mcp.create_alert.fn(**kw, confirm_code=first["confirm_code"])
    stored = await mock_db["alerts"].find_one({"id": made["alert_id"]})
    assert stored["tracking_mode"] == "per_campaign"
    assert stored["last_eval_result"]["entity_results"][0]["entity_name"] == "Lead gen · Spring"
    bad = await alert_mcp.create_alert.fn(name="x", metric="cpl", operator="pct_rise", value=20,
                                          tracking_mode="per_campaign")
    assert "operators gt, lt, eq or neq" in bad["error"]
    upd = await alert_mcp.update_alert.fn(alert_id=made["alert_id"], operator="pct_drop")
    assert "error" in upd
    assert "per_campaign" in alert_mcp.create_alert.description


async def test_the_chat_tool_create_alert_takes_per_campaign(mock_db):
    from ai.tools import alert_tools
    await seed(mock_db, slack=False)
    kw = dict(name="CPL", metric="cpl", operator="gt", value=4, tracking_mode="per_campaign")
    first = await alert_tools.create_alert(mock_db, USER, **kw)
    made = await alert_tools.create_alert(mock_db, USER, **kw, confirm_code=first["confirm_code"])
    assert (await mock_db["alerts"].find_one({"id": made["alert_id"]}))["tracking_mode"] == "per_campaign"


# ── What tripped, in the report the alert sends ───────────────────────────────


def test_matches_from_each_kind_of_evaluation():
    alert = cpl_alert(target_group_names=["Glow Clinic"])
    per_client = {"triggered": True, "threshold": 4, "per_client_results": [
        {"group_name": "Glow Clinic", "triggered": True, "current_value": 4.1, "progress_pct": 100},
        {"group_name": "Smile Co", "triggered": False, "current_value": 3.0, "progress_pct": 75}]}
    assert [(m["level"], m["entity"]) for m in alert_matches.from_result(alert, per_client)] == [("client", "Glow Clinic")]
    total = {"triggered": True, "threshold": 4, "current_value": 4.4}
    assert alert_matches.from_result(alert, total)[0]["entity"] == "Glow Clinic"
    m = {"level": "campaign", "entity": "Lead gen", "client": "Glow", "metric": "cpl", "operator": "gt",
         "value": 5.2, "threshold": 4}
    assert alert_matches.line(m, "GBP") == "Lead gen (Glow): CPL £5.20, over £4.00"
    pct = {**m, "metric": "spend", "operator": "pct_rise", "value": 32.0, "threshold": 20}
    assert alert_matches.line(pct, "GBP") == "Lead gen (Glow): Spend +32%, limit +20%"


ALERT_REPORT = [
    {"type": "header", "text": "{{event}}"},
    {"type": "section", "text": {"type": "mrkdwn", "text": "*Campaigns past the limit*\n{{alert_matches}}"}},
    {"type": "data_table", "caption": "What tripped", "birdy_data": {"source": "alert_matches"}},
]


def alert_report(alert_id="a1"):
    return sr.new_report(USER, name="CPL alert", trigger={"type": "event", "event": "alert_fired", "alert_id": alert_id},
                         template={"version": 4, "frequency": "weekly",
                                   "blocks": rt.validate(template(*ALERT_REPORT, frequency="weekly"), NAMES)["blocks"]},
                         owner="media_buyer")


async def test_an_alert_fired_report_names_each_campaign_that_tripped(mock_db, mock_mongo_client, slack):
    from services.alert_service import evaluate_alert
    await seed(mock_db, preset="last_7d")
    await mock_db["slack_reports"].insert_one(alert_report())
    alert = cpl_alert()
    result = await evaluate_alert(alert, mock_mongo_client)

    await ev.alert_fired(mock_db, alert, result, wait=True)

    assert len(slack) == 1
    blocks = slack[0]["blocks"]
    assert blocks[0]["text"]["text"] == "Alert: CPL over £4"
    assert blocks[1]["text"]["text"] == ("*Campaigns past the limit*\n• Lead gen · Spring (Glow Clinic): CPL £5.20, "
                                         "over £4.00\n• Smile always on (Smile Co): CPL £4.50, over £4.00")
    assert cells(blocks[2]["rows"]) == [["Campaign", "Client", "CPL", "Threshold"],
                                        ["Lead gen · Spring", "Glow Clinic", "£5.20", "£4.00"],
                                        ["Smile always on", "Smile Co", "£4.50", "£4.00"]]
    assert blocks[2]["rows"][1][2]["type"] == "raw_number"
    stored = await mock_db["report_events"].find_one({})
    assert stored["payload"]["matches"][0]["entity"] == "Lead gen · Spring"
    assert not any("Test send" in str(b) for b in blocks)


async def test_names_in_matches_cannot_ping(mock_db, slack):
    await seed(mock_db)
    await mock_db["slack_reports"].insert_one(alert_report(alert_id=None))
    await ev.emit(mock_db, USER, "alert_fired", {"alert_id": "a1", "alert_name": "CPL", "matches": [
        {"level": "campaign", "entity": "<!channel> promo", "client": "Glow", "metric": "cpl", "operator": "gt",
         "value": 5, "threshold": 4}]}, wait=True)
    assert "&lt;!channel&gt; promo" in slack[0]["blocks"][1]["text"]["text"]


async def test_a_scheduled_send_of_a_matches_table_says_nothing_tripped(mock_db):
    await seed(mock_db)
    blocks = await render(mock_db, template(table({"source": "alert_matches"}, caption="What tripped")))
    assert blocks[0]["elements"][0]["text"] == "_What tripped: nothing tripped_"


async def test_a_test_send_uses_the_alerts_current_figures_marked_as_sample(mock_db, slack):
    await seed(mock_db, preset="last_7d")
    await mock_db["alerts"].insert_one(cpl_alert())
    report = alert_report()
    await mock_db["slack_reports"].insert_one(dict(report))

    assert (await ops.send_test(mock_db, report))["status"] == sr.SENT

    blocks = slack[0]["blocks"]
    text = str(blocks)
    assert "Glow Clinic" in text and "Lead gen · Spring" in text   # real campaigns, not a made-up clinic
    assert blocks[0] == alert_matches.SAMPLE_NOTE
    assert blocks[1]["text"]["text"] == "Alert: CPL over £4"
    assert cells(blocks[3]["rows"])[1] == ["Lead gen · Spring", "Glow Clinic", "£5.20", "£4.00"]
    stored = await mock_db["slack_reports"].find_one({"id": report["id"]})
    assert stored.get("last_figures") is None


async def test_a_test_send_with_nothing_tripping_shows_the_closest(mock_db, slack):
    await seed(mock_db, preset="last_7d")
    await mock_db["alerts"].insert_one(cpl_alert(condition={"metric": "cpl", "operator": "gt", "value": 50,
                                                            "period": "week"}))
    await ops.send_test(mock_db, alert_report())
    rows = cells(slack[0]["blocks"][3]["rows"])
    assert rows[1][0] == "Lead gen · Spring" and len(rows) == 4      # the three closest, as a sample


async def test_a_test_send_with_no_alert_lists_the_dearest_campaigns(mock_db, slack):
    await seed(mock_db, preset="last_7d")
    await ops.send_test(mock_db, alert_report(alert_id=None))
    rows = cells(slack[0]["blocks"][3]["rows"])
    assert rows[0] == ["Campaign", "Client", "CPL", "Threshold"]
    assert rows[1] == ["Lead gen · Spring", "Glow Clinic", "£5.20", "—"]


async def test_other_event_test_sends_use_real_names(mock_db, slack):
    await seed(mock_db)
    report = sr.new_report(USER, name="New", trigger={"type": "event", "event": "account_created"},
                           template={"version": 4, "frequency": "daily", "blocks": [
                               {"type": "section", "text": {"type": "mrkdwn", "text": "{{event}}"}}]})
    await ops.send_test(mock_db, report)
    assert slack[0]["blocks"][1]["text"]["text"] in ("New account: Glow Clinic", "New account: Smile Co")


# ── The preview endpoint ──────────────────────────────────────────────────────


@pytest.fixture
def designer(mock_mongo_client, monkeypatch):
    import routers.report_designer as api
    from dependencies import get_current_user

    @contextlib.asynccontextmanager
    async def fake_client():
        yield mock_mongo_client
    monkeypatch.setattr(api, "get_mongo_client", fake_client)
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_current_user] = lambda: USER
    return TestClient(app)


async def test_the_preview_endpoint_fills_campaign_tables_and_alert_matches(mock_db, designer):
    await seed(mock_db, preset="last_7d")
    await mock_db["alerts"].insert_one(cpl_alert())
    tpl = template(*ALERT_REPORT,
                   table({"level": "campaign", "metrics": ["spend", "cpl"], "sort": "cpl", "order": "worst", "limit": 2}),
                   frequency="weekly")
    res = designer.post("/api/report-designer/preview", json={"template": tpl, "owner": "media_buyer"})
    assert res.status_code == 200
    out = res.json()
    assert out["sample_event"] is True
    blocks = out["blocks"]
    assert blocks[0]["text"]["text"] == "Alert: CPL over £4"
    assert "Lead gen · Spring (Glow Clinic): CPL £5.20, over £4.00" in blocks[1]["text"]["text"]
    assert cells(blocks[2]["rows"])[1] == ["Lead gen · Spring", "Glow Clinic", "£5.20", "£4.00"]
    assert cells(blocks[3]["rows"]) == [["Campaign", "Client", "Ad spend", "Cost per lead"],
                                        ["Lead gen · Spring", "Glow Clinic", "£52", "£5.20"],
                                        ["Smile always on", "Smile Co", "£90", "£4.50"]]
    assert out["template"]["blocks"][3]["birdy_data"]["level"] == "campaign"


async def test_the_preview_takes_the_trigger(mock_db, designer):
    await seed(mock_db, preset="last_7d")
    await mock_db["alerts"].insert_many([cpl_alert(), cpl_alert(id="a2", name="Other", tracking_mode="total")])
    tpl = template({"type": "header", "text": "{{event}}"})
    trig = {"type": "event", "event": "alert_fired", "alert_id": "a2"}
    out = designer.post("/api/report-designer/preview", json={"template": tpl, "trigger": trig}).json()
    assert out["blocks"][0]["text"]["text"] == "Alert: Other"
    plain = designer.post("/api/report-designer/preview", json={"template": tpl}).json()
    assert "sample_event" not in plain and plain["blocks"][0]["text"]["text"] == "‹the event›"


# ── What the agents read ──────────────────────────────────────────────────────


async def test_list_report_metrics_says_what_works_per_level(mock_db):
    from ai.tools.report_designer_tools import list_report_metrics
    await seed(mock_db)
    out = await list_report_metrics(mock_db, USER)
    assert out["levels"]["campaign"]["metrics"] == ["spend", "leads", "cpl", "impressions", "reach", "clicks", "ctr",
                                                    "cpc", "cpm", "frequency"]
    assert "not metrics" in out["note"] and '"level": "campaign"' in out["blocks"]
    assert "{{alert_matches}}" in out["placeholders"]


def test_the_slack_report_tools_teach_level_and_alert_matches():
    from ai.mcp import slack_reports_mcp
    text = slack_reports_mcp.create_slack_report.description
    assert '"level": "campaign"' in text and "alert_matches" in text and "per_campaign" in text


def test_describe_says_campaign_rows():
    clean = rt.validate(template(table({"level": "campaign", "metrics": ["cpl"], "order": "worst", "limit": 5}),
                                 table({"source": "alert_matches"})), NAMES)
    lines = rt.describe(clean)
    assert lines[0] == "data_table of campaigns (cpl, sorted by cpl worst first, top 5)"
    assert lines[1].startswith("data_table of what tripped the alert")
