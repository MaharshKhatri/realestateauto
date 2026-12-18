"""v8.2.11: occupancy in buyer copy only from a verified statement; private numbers and stale prices named; reply categories."""
from __future__ import annotations

from datetime import datetime

import pytest

from engine import deal_ledger, dispo_launch, photo_packer, property_record, reply_categories

NOW = datetime(2026, 12, 18, 14, 0)


def _deal(**facts):
    return {"city": "Columbus", "state": "OH", "stage": "UNDER_CONTRACT", "facts": dict(facts)}


def test_unverified_vacant_never_reaches_buyer_copy():
    """The Dec 18 case: the ledger held occupancy "vacant" with nothing behind it, and buyer copy said "Vacant"."""
    deal = _deal(occupancy="vacant")
    assert property_record.buyer_occupancy(deal) == ""
    assert "Vacant" not in photo_packer.summary(deal)
    assert dispo_launch.occupancy_line(deal) == "Not yet verified"


def test_verified_statement_is_shown_with_its_evidence():
    out = deal_ledger.facts("The house is vacant and on a lockbox.")
    assert out["occupancy"] == "vacant" and "vacant" in out["occupancy_evidence"]
    deal = _deal(**out)
    assert property_record.buyer_occupancy(deal) == "vacant"
    assert "Vacant" in photo_packer.summary(deal)
    assert dispo_launch.occupancy_line(deal) == "Vacant"


@pytest.mark.parametrize("text", [
    "Is it vacant?",
    "It is not vacant right now.",
    "It will be vacant at closing.",
    "Delivered vacant if the price works.",
    "> The house is vacant",
    "Vacant land next door is for sale.",
])
def test_questions_negation_future_quotes_and_land_are_not_statements(text):
    assert deal_ledger.occupancy_statement(text) is None
    assert "occupancy" not in deal_ledger.facts(text)


def test_rented_reads_as_tenant_occupied():
    out = deal_ledger.facts("Currently rented at $950 a month.")
    assert property_record.buyer_occupancy(_deal(**out)) == "tenant-occupied"


def test_leaks_and_stale_price():
    deal = {"facts": {"price_floor": 99500}, "buyer_price": 118000, "seller_phone": "6145550100"}
    assert property_record.leaks("We can do $99,500 if you move fast", deal)
    assert not property_record.leaks("Buyer price is $118,000 cash", deal)
    assert property_record.stale_price("Still $125,000 if you want it", deal)
    assert not property_record.stale_price("It's $118,000 as-is", deal)


def test_buyer_view_drops_past_dates_and_private_fields():
    deal = {"city": "Columbus", "state": "OH", "stage": "UNDER_CONTRACT", "walkthrough_window": "2026-12-15",
            "closing_cutoff": "2026-12-30", "buyer_max": 130000, "facts": {}}
    view = property_record.buyer_view(deal, now=NOW)
    assert "walkthrough_window" not in view and view.get("closing_cutoff")
    assert not set(view) & property_record.PRIVATE_FIELDS


@pytest.mark.parametrize("text,category", [
    ("STOP", "stop_dnc"),
    ("please remove me, not interested in your price", "stop_dnc"),
    ("Wrong number", "wrong_number"),
    ("What's the price?", "price_request"),
    ("I have 4 buyers, my fee is $5,000", "commission_request"),
    ("Can you send proof of funds?", "proof_of_funds"),
    ("Is this an assignment?", "assignment_question"),
    ("Can I see it Monday?", "walkthrough_scheduling"),
    ("hmm", "ambiguous"),
])
def test_reply_categories(text, category):
    assert reply_categories.categorize(text) == category


def test_financial_and_binding_categories_never_auto_answer():
    for name in reply_categories.FINANCIAL_OR_BINDING:
        assert not reply_categories.may_auto_answer(name)
        assert reply_categories.policy(name).escalate.startswith("always")
    assert len(reply_categories.POLICIES) == 22
    assert reply_categories.categorize("Price?", answered_before=True) == "price_request"
    assert reply_categories.categorize("Is it vacant?", answered_before=True) == "previously_answered"
