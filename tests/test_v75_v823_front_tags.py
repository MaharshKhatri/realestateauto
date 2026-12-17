"""(Named test_v75_* so conftest runs it under the same v7.5 contract-blast rules as tests/test_v75_contract_blast.py.)
v8.2.3 (operator 2026-12-17): a per-deal operator list `front_tags` puts the buyers whose Duet sheet tag names one of them at the very
front of that signed deal's contract pitches (already-staged ones too). Ordering only: every send gate is unchanged. Only
scripts/pin_buyer_price.py --front-tag writes the field. Invented buyers, streets and numbers only."""
from __future__ import annotations

import json

from engine import contract_blast as cb, desk_dispatch
from tests.test_v75_contract_blast import KEY, MON, _pitches, desk  # noqa: F401  (fixture)

TAG = "14_EXAMPLE_BUYER_AGENT"


def _tag(desk, ns, tag=TAG):
    for i in ns:
        desk.registry[i - 1]["tag"] = tag


def _order(deal):
    rows = desk_dispatch.candidates({KEY: deal})
    acts = deal["actions"]
    return [acts[aid]["to"] for _lane, _ev, _d, aid in rows if "@" in str(acts[aid]["to"])]


def test_tagged_buyers_go_to_the_front_of_the_deals_contract_pitches(desk):
    _tag(desk, [37, 38, 39])
    desk.put(front_tags=[TAG])
    cb.sweep(MON)
    first = _order(desk.get())[:3]
    # fails on v8.2.2: no front tag, so these low-ranked buyers sat behind the others in the same contract lane
    assert sorted(first) == ["buyer37@invest-example.com", "buyer38@invest-example.com", "buyer39@invest-example.com"]
    lanes = {a["to"]: a["lane"] for a in _pitches(desk.get(), "email")}
    assert lanes["buyer37@invest-example.com"] <= cb.LANE - cb.FRONT_LANE < lanes["buyer1@invest-example.com"]


def test_without_front_tags_the_tag_changes_nothing(desk):
    _tag(desk, [37, 38, 39])
    desk.put()
    cb.sweep(MON)
    assert all(a["lane"] > cb.LANE - 1 for a in _pitches(desk.get(), "email"))


def test_an_already_staged_tagged_pitch_moves_to_the_front(desk):
    desk.put()
    cb.sweep(MON)                                                   # staged with no front tags
    _tag(desk, [40])
    with open(desk_dispatch.deal_ledger.path()) as fh:
        doc = json.load(fh)
    doc["deals"][KEY]["front_tags"] = [TAG]
    from engine import desk_state
    desk_state.atomic(desk_dispatch.deal_ledger.path(), json.dumps(doc))
    cb.sweep(MON, force=True)
    assert _order(desk.get())[0] == "buyer40@invest-example.com"


def test_tag_matching_is_exact_per_tag_and_case_blind():
    deal = {"front_tags": [TAG]}
    assert cb.front_tagged(deal, {"tag": "buyer agent; " + TAG.lower()})
    assert not cb.front_tagged(deal, {"tag": TAG + "_X"})
    assert not cb.front_tagged({}, {"tag": TAG})


def test_setter_sets_and_clears_front_tags(tmp_path, monkeypatch):
    from engine import deal_ledger
    from scripts import pin_buyer_price
    path = tmp_path / "deal_ledger.json"
    path.write_text(json.dumps({"deals": {"d1": {"id": "d1", "street": "14 Example Ave", "state": "OH", "stage": "UNDER_CONTRACT"}}}))
    monkeypatch.setattr(deal_ledger, "path", lambda: path)
    monkeypatch.setattr(deal_ledger, "doc", lambda: json.loads(path.read_text()))
    assert pin_buyer_price.main(["--street", "14 Example Ave", "--state", "OH", "--front-tag", TAG.lower()]) == 0
    assert json.loads(path.read_text())["deals"]["d1"]["front_tags"] == [TAG]
    assert pin_buyer_price.main(["--street", "14 Example Ave", "--state", "OH", "--clear-front-tags"]) == 0
    assert "front_tags" not in json.loads(path.read_text())["deals"]["d1"]
