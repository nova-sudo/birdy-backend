"""Formatters and block builders for the Slack report rules (services/slack_report_format.py)
and the batched suggestion post (services/slack_suggestion_notifier.py)."""
import os
from datetime import datetime

from cryptography.fernet import Fernet
os.environ.setdefault("AI_CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())

from mongomock_motor import AsyncMongoMockClient

from ai.suggestions import store
from core.database import DB_NAME
import services.slack_suggestion_notifier as n
from services import slack_report_format as fmt


def test_units():
    assert fmt.duration(2546) == "42h 26m"
    assert fmt.duration(553) == "9h 13m"
    assert fmt.duration(45) == "45m" and fmt.duration(540) == "9h"
    assert fmt.money(342) == "£342" and fmt.per_lead(4.07) == "£4.07"
    assert fmt.pct(4.44) == "4.4%" and fmt.pct_change(-6) == "down 6%"
    assert fmt.answer_line("Pause these 6", "They spent £784.") == "*Pause these 6.* They spent £784."
    assert fmt.label_line("Cost per lead", "£4.07", "target £4.00") == "*Cost per lead:* £4.07 (target £4.00)"


def test_top_table_caps_at_five_with_more_line_and_no_pipes():
    rows = [[f"C{i}", "£1", i, f"£{i}.00"] for i in range(7)]
    out = fmt.top_table(["Client", "Spend", "Leads", "Cost per lead"], rows)
    assert out[0]["type"] == "table" and len(out[0]["rows"]) == 6  # header + 5
    assert out[1]["elements"][0]["text"].startswith("+2 more")
    assert all(c["align"] == "left" for c in out[0]["column_settings"])
    assert "|" not in str(out)
    assert fmt.top_table(["a", "b"], rows[:2]) == []  # tables compare 3+ rows


def test_full_table_one_block_with_overflow_note():
    out = fmt.full_table(["a", "b"], [["x", "y"]] * 120)
    assert len(out[0]["rows"]) == 100 and "+21 more" in out[1]["elements"][0]["text"]


def _doc(i, client, cpl, spend=68.0, leads=10, status="open", **kw):
    return {"id": f"s{i}", "_id": f"s{i}", "client_group_id": client, "client_name": client, "agent": "media_buying:pause_over_target",
            "agent_id": "a1", "severity": "HIGH" if cpl > 6 else "MEDIUM", "title": f"Pause “Ad {i}”", "status": status,
            "stats": [{"label": "CPL", "value": f"£{cpl:.2f}"}], "action": {"type": "pause_ads", "targets": [{"object_id": f"ad{i}"}]},
            "evidence": {"cpl": cpl, "spend": spend, "leads": leads, "target_cpl": 4.0, "window_days": 30}, **kw}


DOCS = [_doc(1, "The Body Lab", 6.76), _doc(2, "V Rejuvederm", 4.65, 423, 91), _doc(3, "Aesthetics by Marika", 4.20, 55, 13),
        _doc(4, "Aesthetics by Marika", 4.10, 135, 33)]


def test_parent_groups_clients_and_sorts_worst_first():
    blocks, fallback = n.build_parent_blocks("sb_1", DOCS)
    assert blocks[0]["type"] == "header" and blocks[0]["text"]["text"] == "4 ads over the £4.00 target"
    assert blocks[1]["text"]["text"].startswith("*Pause these 4.*")
    lines = blocks[2]["text"]["text"].split("\n")
    assert lines[0] == "🔴 *The Body Lab* · £6.76 per lead"
    assert lines[-1] == "🟠 *Aesthetics by Marika* · 2 ads · £4.20 and £4.10 per lead"
    assert len(lines) == 3
    btn = blocks[-1]["elements"]
    assert btn[0]["text"]["text"] == "Pause all 4" and btn[0]["action_id"] == n.APPLY_ALL_ACTION
    assert btn[1]["text"]["text"] == "Open in Birdy" and "url" in btn[1]


def test_parent_ticks_line_and_offers_the_other_n():
    docs = [dict(d) for d in DOCS]
    docs[0].update(status="applied", applied_action_type="pause_ads", decided_by={"source": "slack", "by": "U1", "actor": "x"})
    blocks, _ = n.build_parent_blocks("sb_1", docs)
    assert "✅ ~The Body Lab · £6.76 per lead~ paused by <@U1>" in blocks[2]["text"]["text"]
    assert blocks[-1]["elements"][0]["text"]["text"] == "Pause the other 3"


def test_reply_open_and_applied_shapes():
    blocks, _ = n.build_state_blocks(DOCS[0])
    t = blocks[0]["text"]["text"]
    assert "*Cost per lead:* £6.76 (target £4.00)" in t and "*Spent:* £68 in 30 days for 10 leads" in t
    assert [e["action_id"] for e in blocks[1]["elements"]] == ["suggestion_apply", "suggestion_ignore"]
    done = dict(DOCS[0], status="applied", applied_action_type="pause_ads", applied_at=datetime(2026, 12, 1, 7, 12),
                decided_by={"source": "slack", "by": "U1", "at": datetime(2026, 12, 1, 7, 12)})
    blocks, _ = n.build_state_blocks(done)
    assert blocks[0]["text"]["text"].startswith("✅ ~") and "Paused by <@U1> · <!date^" in blocks[0]["text"]["text"]


class FakeSlack:
    def __init__(self):
        self.calls = []
        self.n = 0

    async def chat_postMessage(self, **kw):
        self.n += 1
        self.calls.append(("post", kw))
        return {"ts": f"1.{self.n}"}

    async def chat_update(self, **kw):
        self.calls.append(("update", kw))
        return {"ok": True}


async def test_post_batch_one_parent_replies_in_thread_then_click_updates_only(monkeypatch):
    import slack_sdk.web.async_client as ac
    fake = FakeSlack()
    monkeypatch.setattr(ac, "AsyncWebClient", lambda token=None: fake)

    async def token(db, user_id):
        return "tok"
    monkeypatch.setattr(n, "get_decrypted_bot_token_for_user", token)
    db = AsyncMongoMockClient()[DB_NAME]
    for d in DOCS:
        await db[store.SUGGESTIONS].insert_one({**d, "user_id": "u1", "created_at": datetime.utcnow()})

    assert await n.post_new_suggestions(db, "u1", DOCS, channel_id="C1") == 4
    posts = [kw for k, kw in fake.calls if k == "post"]
    assert len(posts) == 5 and "thread_ts" not in posts[0] and all(p["thread_ts"] == "1.1" for p in posts[1:])
    stored = await store.get_suggestion(db, "u1", "s1")
    assert stored["slack_batch_id"] and stored["slack_ts"] and stored["slack_channel"] == "C1"

    fake.calls.clear()
    await db[store.SUGGESTIONS].update_one({"_id": "s1"}, {"$set": {"status": "applied", "applied_action_type": "pause_ads",
                                           "decided_by": {"source": "slack", "by": "U9"}}})
    assert await n.sync_suggestion_message(db, "u1", await store.get_suggestion(db, "u1", "s1"), by="U9")
    kinds = [k for k, _ in fake.calls]
    assert kinds == ["update", "update"]  # the reply and the parent line; never a new post
    assert fake.calls[1][1]["ts"] == "1.1" and "paused by <@U9>" in fake.calls[1][1]["blocks"][2]["text"]["text"]
