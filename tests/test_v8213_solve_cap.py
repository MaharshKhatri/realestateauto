"""v8.2.13 (ported from v8.2.8, never deployed): a stale buyer-max solve no longer outranks the underwriting, and a vision-flagged ceiling
states no number. A Detroit deal (Dec 18) had a flip buyer max of $36,500 and a $62,500 ladder ceiling from a remembered solve.
All data is invented."""
from __future__ import annotations


import pytest

from engine import offer_ladder as ol

def _deal(**under):
    return {"id": "d-elm", "stage": "NEGOTIATING", "state": "OH", "ask": 120000,
            "underwriting": {"arv": 110000, "rehab": 20000, "flex_buyer_max": 85800, **under}}


@pytest.fixture
def stale_solve(monkeypatch):
    monkeypatch.setattr(ol, "remembered", lambda key: 215386)


def test_a_stale_solve_never_outranks_the_underwriting(stale_solve):
    ladder = ol.compute(_deal(), key="d-elm")
    assert ladder.buyer_max <= 85800
    assert ladder.ceiling < 90000 and "underwriting" in ladder.sources


def test_the_old_rule_let_the_stale_solve_win(stale_solve, monkeypatch):
    monkeypatch.setattr(ol, "SOLVE_CAPPED_BY_UNDERWRITING", False)
    monkeypatch.setattr(ol, "VISION_BLOCK", False)
    assert ol.compute(_deal(), key="d-elm").ceiling >= 115000          # the bug: a number near the ask on a $110K-ARV house


def test_a_lower_solve_still_governs(monkeypatch):
    monkeypatch.setattr(ol, "remembered", lambda key: 60000)
    assert ol.compute(_deal(), key="d-elm").buyer_max <= 60000


def test_a_vision_flagged_ceiling_states_no_number(stale_solve):
    deal = _deal(ceiling_needs_vision_check=True)
    ladder = ol.compute(deal, key="d-elm")
    assert not ladder.ok and "vision" in ladder.why
    assert ol.next_rung(deal, key="d-elm") is None


def test_a_committed_buyer_lifts_the_vision_block(stale_solve, monkeypatch):
    from engine import deal_ledger
    monkeypatch.setattr(deal_ledger, "best_buyer_number", lambda deal: 80000)
    assert ol.compute(_deal(ceiling_needs_vision_check=True), key="d-elm").ok
