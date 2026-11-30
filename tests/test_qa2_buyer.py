"""QA round 2 (2026-11-29), AGENT group A8: Marketing Guru's budget cards while budgets are locked, and copying
an ad set in a CBO campaign (ai/team/buyer_proposals.py)."""

from ai.team import buyer_proposals as bp
from services import meta_buyer as mb
from tests.test_qa_buyer import ABO, _client, _propose, _stock, meta  # noqa: F401


async def test_a_budget_card_says_it_is_locked(mock_db, meta):  # noqa: F811
    await _client(mock_db)
    await _stock(mock_db, budgets=False)
    meta.objects["s1"] = dict(ABO)
    out, frame = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", change_pct=20)
    [prop] = frame.turn.proposals
    # the field the app shows in place of "Marketing Guru makes the change"
    assert prop["blocked_reason"] == {"code": "budgets_locked", "message": bp.LOCKED_CARD}
    assert prop["blocked_reason"]["message"] == ("Budget changes are off for Marketing Guru. Turn on 'Change budgets' "
                                                 "in its settings, or make this change yourself in Ads Manager.")
    # QA3 G4: the banner says it once; the card body is the change itself
    assert bp.LOCKED_CARD not in prop["detail"] and not prop["detail"].startswith("Budget changes are locked")
    # the agent is told to say so in this reply
    assert out["budgets_locked"] is True and "in this reply" in out["note"]


async def test_an_unlocked_budget_card_has_no_blocked_reason(mock_db, meta):  # noqa: F811
    await _client(mock_db)
    await _stock(mock_db, budgets=True)
    meta.objects["s1"] = dict(ABO)
    out, frame = await _propose(mock_db, bp.BUDGET, level="adset", object_id="s1", change_pct=20)
    assert "blocked_reason" not in frame.turn.proposals[0] and "budgets_locked" not in out


async def test_copying_a_cbo_ad_set_needs_no_ad_set_budget(mock_db, meta):  # noqa: F811
    await _client(mock_db)
    await _stock(mock_db)
    meta.objects["s2"] = {**ABO, "id": "s2", "daily_budget": None,
                          "campaign": {"id": "c2", "name": "CBO", "daily_budget": "9000"}}
    out, frame = await _propose(mock_db, bp.DUPLICATE, adset_id="s2")
    assert out["ok"] and out["proposed"]
    assert "campaign budget" in frame.turn.proposals[0]["detail"]


async def test_an_ad_id_copies_its_ad_set(mock_db, meta, monkeypatch):  # noqa: F811
    await _client(mock_db)
    await _stock(mock_db)
    meta.objects["s2"] = {**ABO, "id": "s2", "daily_budget": None,
                          "campaign": {"id": "c2", "name": "CBO", "daily_budget": "9000"}}
    meta.objects["ad9"] = {"id": "ad9", "adset_id": "s2"}
    real = mb.read_object

    async def read(token, object_id, level):
        if object_id == "ad9":       # what Meta says when an ad's id is read with ad set fields
            raise mb.MetaError("(#100) Tried accessing nonexisting field (daily_budget)")
        return await real(token, object_id, level)
    monkeypatch.setattr(mb, "read_object", read)
    out, frame = await _propose(mock_db, bp.DUPLICATE, adset_id="ad9")
    assert out["ok"], out
    prop = frame.turn.proposals[0]
    assert prop["payload"]["change"]["object_id"] == "s2" and "ad9 is an ad" in prop["detail"]
    # an id that is no ad either gets a plain error, never "lacks a daily budget"
    meta.objects.pop("ad9")
    bad, _ = await _propose(mock_db, bp.DUPLICATE, adset_id="ad9")
    assert not bad["ok"] and "not an ad set id" in bad["error"] and "daily budget" not in bad["error"]


def test_an_old_locked_card_reads_with_todays_wording():
    old = {"kind": bp.KIND, "status": "pending",
           "payload": {"change": {"type": "budget_change"}},
           "blocked_reason": {"code": bp.BUDGETS_LOCKED,
                              "message": "Budget changes are locked for Marketing Guru, so approving this won't change anything on Meta."}}
    out = bp.with_lock(old, True)
    assert out["blocked_reason"]["message"] == bp.LOCKED_CARD
    assert "Turn on 'Change budgets' in its settings" in out["blocked_reason"]["message"]
    # and the wording that said it could not be switched on is gone
    assert "can't be switched on" not in bp.LOCKED_NOTE and "yet" not in bp.LOCKED_CARD
