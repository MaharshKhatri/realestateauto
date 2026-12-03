"""Priority ordering of live conversations and the placeholder gate. Synthetic data only."""
from __future__ import annotations

from engine import auto_negotiator as an
from engine.deal_priority import priority, reply_weight


def test_a_price_inside_our_reach_ranks_above_a_gap():
    inside = priority({"price": 50_000, "max_buy": 60_000, "seller_number": True, "wants_offer": True})
    gap = priority({"price": 68_000, "max_buy": 60_000, "seller_number": True, "wants_offer": True})
    assert inside.score > gap.score
    assert inside.spread == 10_000


def test_dead_terms_and_missing_numbers_score_zero_with_a_reason():
    for facts in ({"price": 50_000, "max_buy": 60_000, "nonrefundable_emd": True}, {"price": 50_000, "max_buy": 60_000, "emd_required": 5_000},
                  {"price": 100_000, "max_buy": 60_000}, {"price": None, "max_buy": 60_000}):
        p = priority(facts)
        assert p.score == 0 and p.why


def test_unverified_value_lowers_the_probability():
    base = {"price": 50_000, "max_buy": 60_000, "seller_number": True}
    assert priority({**base, "arv_unverified": True}).p_close < priority(base).p_close


def test_reply_weights_put_signatures_and_calls_first():
    assert reply_weight("READY-TO-SIGN") > reply_weight("CALL-REQUIRED") > reply_weight("REVIEW") > reply_weight("UNDER_CONTRACT")


def test_an_unfilled_signature_or_contact_is_caught():
    for body in ("Hi Test Agent,\n\nThanks,\nOperator\n\nYour Company LLC, ", "Please call [Carlos' Phone Number / Email].", "Hi {{name}},"):
        assert an._UNFILLED.search(body), body
    clean = "Hi Test Agent,\n\nIs 123 Oak St still available? The operator of the building said so.\n\nThanks,\nTest\nTest Co [EXTERNAL]"
    assert not an._UNFILLED.search(clean)
