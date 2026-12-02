"""The media and sales briefs written to the Slack report rules."""
import json

import services.report_blocks as rb
from services import slack_brief_messages as bm
from services import slack_report_format as fmt

MEDIA = {
    "date": "Mon 30 Nov", "symbol": "£", "spend": 342, "leads": 84, "cpl": 4.07, "ctr": 4.4, "target": 4.0,
    "clients": [
        {"name": "Palm Peach Body Sculpt", "spend": 16, "leads": 1, "cpl": 16.13},
        {"name": "Filthy Gorgeous", "spend": 15, "leads": 2, "cpl": 7.71},
        {"name": "Healthy Glow", "spend": 15, "leads": 2, "cpl": 7.66},
        {"name": "V Rejuvederm", "spend": 15, "leads": 2, "cpl": 7.30},
        {"name": "Sculpted by Hayley", "spend": 13, "leads": 2, "cpl": 6.29},
        {"name": "BBL Bromley", "spend": 13, "leads": 3, "cpl": 4.30},
        {"name": "Silhouettes by Maxine", "spend": 17, "leads": 9, "cpl": 1.87},
        {"name": "Lizzie Jayne's Beauty", "spend": 39, "leads": 13, "cpl": 2.99},
        {"name": "Glow by Leanne", "spend": 2, "leads": 0, "cpl": None},
    ],
    "daily": [(f"Tue {17 + i}", v) for i, v in enumerate([380, 350, 355, 370, 400, 360, 380, 390, 395, 410, 420, 430, 430, 320])],
}
SALES = {
    "date": "Wed 26 Nov", "calls": 751, "calls_change": "down 6% on Tue", "talk_min": 554, "talk_change": "up 22% on Tue",
    "booked": 12, "closed": 0, "target_min": 60,
    "clients": [
        {"name": "Aura", "booked": 3, "closed": 0, "first_call_min": 2546},
        {"name": "BBL Lanarkshire", "booked": 0, "closed": 0, "first_call_min": 2531},
        {"name": "BBL Body Confidence", "booked": 1, "closed": 0, "first_call_min": 1285},
        {"name": "Autumn Rose Hair & Beauty", "booked": 4, "closed": 0, "first_call_min": 1099},
        {"name": "BBL Bromley", "booked": 4, "closed": 0, "first_call_min": 501},
        {"name": "Extra", "booked": 1, "closed": 0, "first_call_min": 480},
    ],
}


def _text(blocks):
    return json.dumps(blocks)


def test_media_brief_shape():
    m = bm.media_message(MEDIA)
    b = m["blocks"]
    assert b[0]["text"]["text"] == "Media buyers' brief · Mon 30 Nov"
    assert b[1]["text"]["text"].startswith("*£4.07 per lead, just over the £4.00 target.* 6 clients are over it. Palm Peach Body Sculpt is the worst: £16 for 1 lead.")
    assert b[2]["text"]["text"].split("\n") == ["*Ad spend:* £342", "*Leads:* 84", "*Cost per lead:* £4.07 (target £4.00)", "*CTR:* 4.4%"]
    table = next(x for x in b if x["type"] == "table")
    assert len(table["rows"]) == 6 and table["rows"][1][0]["text"] == "Palm Peach Body Sculpt"
    assert any(x["type"] == "context" and x["elements"][0]["text"].startswith("+1 more: BBL Bromley £4.30") for x in b)
    todo = b[-1]["text"]["text"]
    assert "☐ Today · Palm Peach Body Sculpt: pause or swap the creative" in todo and "☐ Wed · Glow by Leanne" in todo
    assert "|" not in _text(b)
    # the all-clients table and the chart are thread replies only
    assert [t["blocks"][-1]["type"] for t in m["thread"]] == ["table", "data_visualization"]
    assert "data_visualization" not in _text(b) and m["thread"][1]["blocks"][0]["title"].startswith("Spend steady at")


def test_sales_brief_shape():
    b = bm.sales_message(SALES)["blocks"]
    assert b[1]["text"]["text"] == "*12 calls booked, none closed.* Every client below waits 8 to 42 hours for a first call (target 60 min)."
    assert b[2]["text"]["text"].split("\n") == ["*Calls:* 751 (down 6% on Tue)", "*Talk time:* 9h 14m (up 22% on Tue)"]
    table = next(x for x in b if x["type"] == "table")
    assert [r[3]["text"] for r in table["rows"][1:]] == ["42h 26m", "42h 11m", "21h 25m", "18h 19m", "8h 21m"]
    assert "☐ Today · Aura and BBL Lanarkshire: call yesterday's new leads first" in b[-1]["text"]["text"]
    assert "|" not in _text(b)


def test_preset_validates_and_default_brief_uses_media():
    t = rb.default_template()
    assert t["preset"] == "media_brief"
    out = rb.validate({**t, "preset": "sales_brief", "thread": [{"type": "section", "text": {"type": "mrkdwn", "text": "x"}}]})
    assert out["preset"] == "sales_brief" and out["thread"]
    try:
        rb.validate({**t, "preset": "nope"})
        assert False
    except rb.TemplateError:
        pass


def test_markdown_pipe_table_becomes_a_table_block_and_typed_figures_are_refused():
    t = {"frequency": "daily", "time": "9:00 AM", "blocks": [{"type": "section", "text": {"type": "mrkdwn",
         "text": "| Client | Note |\n| --- | --- |\n| Aura | slow |"}}]}
    assert rb.validate(t)["blocks"][0]["type"] == "table"
    t["blocks"][0]["text"]["text"] = "| Client | Booked |\n| --- | --- |\n| Aura | 3 |"
    try:
        rb.validate(t)
        assert False
    except rb.TemplateError:
        pass


def test_ai_guides_carry_the_rules():
    assert "never Markdown pipes" in rb.BLOCKS_GUIDE and fmt.REPORT_RULES.splitlines()[0] in rb.BLOCKS_GUIDE
    from ai.orchestrator import _REPORT_DESIGNER_SYSTEM_PROMPT as p
    assert "media_brief" in p and "bold answer line" in p


def test_dump_render_check():
    import os
    out = os.environ.get("SLACK_RENDER_OUT")
    if not out:
        return
    os.makedirs(out, exist_ok=True)
    import services.slack_suggestion_notifier as n
    from tests.test_slack_report_format import DOCS
    docs = [dict(d) for d in DOCS]
    docs[0].update(status="applied", applied_action_type="pause_ads", decided_by={"source": "slack", "by": "U_MANI"})
    pb, _ = n.build_parent_blocks("sb_demo", docs)
    json.dump({"parent": pb, "replies": [n.build_state_blocks(d)[0] for d in docs]}, open(f"{out}/1-suggestions.json", "w"), indent=2, ensure_ascii=False)
    json.dump(bm.media_message(MEDIA), open(f"{out}/2-media-brief.json", "w"), indent=2, ensure_ascii=False)
    json.dump(bm.sales_message(SALES), open(f"{out}/3-sales-brief.json", "w"), indent=2, ensure_ascii=False)


def test_template_of_keeps_preset_and_thread():
    from services import slack_reports as sr
    t = sr.template_of({"frequency": "daily", "blocks": [], "preset": "sales_brief",
                        "thread": [{"type": "divider"}]})
    assert t["preset"] == "sales_brief" and t["thread"] == [{"type": "divider"}]
    assert "preset" not in sr.template_of({"frequency": "daily", "blocks": []})
