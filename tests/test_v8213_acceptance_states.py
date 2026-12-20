"""v8.2.13: a seller message moves a deal one documented step at a time (counter / conditional / accepted / executed claim), and a
declined offer no longer keeps a deal buyer-ready. Streets, names and numbers are invented."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import buyer_first, deal_ledger as dl, desk_alerts, money_safety as ms

NOW = datetime(2026, 12, 18, 20, tzinfo=timezone.utc)
OFFERS = [53_000]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **kw: True)
    return tmp_path


def _deal(street="1 Example Ave", offer=53_000, **extra):
    return dl.upsert(street, "OH", NOW, city="Dayton", zip="45402", agent_email="agent@example.com", last_cash_offer=offer,
                     stage="CONDITION_KNOWN", underwriting={"flip_max": 70_000}, **extra)


def _say(key, text, mid="<m1>", at=NOW):
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="agent@example.com", role="seller", text=text, message_id=mid, now=at)
    return dl.doc()["deals"][key]


# -- the classifier, one case per directive line ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, kind, price", [
    ("The seller will accept $71,000. They are not interested in anything in the $50,000s.", "counter", 71_000),
    ("Seller declined your offer but would accept $90,000.", "counter", 90_000),
    ("The seller accepted another buyer's offer.", "none", None),
    ("The other buyer stopped responding, so feel free to send an offer.", "none", None),
    ("The seller is willing to accept your $53,000 offer subject to proof of funds.", "conditional", 53_000),
    ("Please send a written offer.", "none", None),
    ("The seller is willing to accept your $53,000 non-binding offer. Can you send proof of funds?", "conditional", 53_000),
    ("The seller accepted your offer subject to a walkthrough.", "conditional", 53_000),
    ("The agreement is fully executed, signed by all parties.", "executed_claim", None),
    ("Once it's fully executed I'll send it to title.", "none", None),
    ("The seller accepted your offer!", "accepted", 53_000),
    ("Would the seller accept $60,000?", "none", None),
])
def test_each_reading(text, kind, price):
    reading = ms.acceptance(text, OFFERS)
    assert reading["kind"] == kind
    assert reading["price"] == price


# -- the ledger -----------------------------------------------------------------------------------------------------------------------
def test_a_different_number_is_a_counter_never_an_acceptance_at_our_offer(desk):
    key = _deal()
    deal = _say(key, "The seller will accept $71,000. They are not interested in anything in the $50,000s.")
    assert "accepted_at" not in deal and "accepted_price" not in deal
    assert deal["last_counter_amount"] == 71_000
    assert deal["status_evidence"][-1]["kind"] == "counter" and deal["status_evidence"][-1]["message_id"] == "<m1>"


def test_refusal_plus_counter_is_a_counter(desk):
    deal = _say(_deal(street="2 Example Ave"), "Seller declined your offer but would accept $90,000.")
    assert "accepted_at" not in deal and deal["last_counter_amount"] == 90_000


def test_another_buyers_acceptance_changes_nothing(desk):
    deal = _say(_deal(street="3 Example Ave"), "The seller accepted another buyer's offer.")
    assert "accepted_at" not in deal and "seller_willing_at" not in deal


def test_the_other_buyer_going_quiet_is_not_an_acceptance(desk):
    deal = _say(_deal(street="4 Example Ave"), "The other buyer stopped responding, so feel free to send an offer.")
    assert "accepted_at" not in deal and "seller_willing_at" not in deal


def test_willing_subject_to_proof_of_funds_is_conditional(desk):
    deal = _say(_deal(street="5 Example Ave"), "The seller is willing to accept your $53,000 offer subject to proof of funds.")
    assert "accepted_at" not in deal
    assert deal["seller_willing_price"] == 53_000 and deal["seller_willing_message_id"] == "<m1>"


def test_a_request_for_a_written_offer_is_not_an_acceptance(desk):
    deal = _say(_deal(street="6 Example Ave"), "Please send a written offer.")
    assert "accepted_at" not in deal and "seller_willing_at" not in deal


def test_a_non_binding_indication_is_conditional(desk):
    deal = _say(_deal(street="7 Example Ave"),
                "The seller is willing to accept your $53,000 non-binding offer. Can you send proof of funds?")
    assert "accepted_at" not in deal and deal["seller_willing_price"] == 53_000


def test_conditional_acceptance_is_conditional(desk):
    deal = _say(_deal(street="8 Example Ave"), "The seller accepted your offer subject to a walkthrough.")
    assert "accepted_at" not in deal and deal["seller_willing_price"] == 53_000


def test_a_claim_of_full_execution_never_sets_contract_executed(desk):
    deal = _say(_deal(street="9 Example Ave"), "The agreement is fully executed, signed by all parties.")
    assert not deal.get("contract_executed") and deal.get("stage") != "UNDER_CONTRACT"
    assert deal["execution_claim_message_id"] == "<m1>"


def test_an_unconditional_yes_to_our_number_is_accepted_with_evidence(desk):
    deal = _say(_deal(street="10 Example Ave"), "The seller accepted your offer!")
    assert deal["accepted_price"] == 53_000 and deal["accepted_message_id"] == "<m1>"


# -- buyer hunting --------------------------------------------------------------------------------------------------------------------
def test_a_declined_offer_does_not_keep_the_deal_buyer_ready(desk):
    key = _deal(street="11 Example Ave")
    deal = dl.doc()["deals"][key]
    assert buyer_first.ready_reason(deal) == "offer_in_writing"
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        doc["deals"][key].setdefault("rejected_offers", {})["<m1>"] = 53_000
    assert buyer_first.ready_reason(dl.doc()["deals"][key]) == ""


def test_a_counter_out_of_reach_is_not_buyer_ready(desk):
    deal = _say(_deal(street="12 Example Ave"), "Seller declined your offer but would accept $150,000.")
    assert buyer_first.ready_reason(deal) == ""


def test_a_stale_ready_stamp_is_cleared_and_its_pitches_skipped(desk):
    key = _deal(street="13 Example Ave")
    assert buyer_first.mark_ready(NOW) == 1
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        row = doc["deals"][key]
        row.setdefault("actions", {})["a1"] = {"kind": "metro_pitch", "status": "pending"}
        row.setdefault("rejected_offers", {})["<m1>"] = 53_000
    buyer_first.mark_ready(NOW + timedelta(minutes=30))
    deal = dl.doc()["deals"][key]
    assert "buyer_ready_at" not in deal and deal["buyer_ready_cleared_reason"] == "offer_in_writing"
    assert deal["actions"]["a1"]["status"] == "skipped" and deal["actions"]["a1"]["last_skip"] == "not_ready"


def test_a_signed_deal_keeps_its_ready_stamp(desk):
    key = _deal(street="14 Example Ave")
    buyer_first.mark_ready(NOW)
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        doc["deals"][key].update(contract_executed=True, rejected_offers={"<m1>": 53_000})
    buyer_first.mark_ready(NOW + timedelta(minutes=30))
    assert dl.doc()["deals"][key].get("buyer_ready_at")


def test_strict_off_restores_the_old_acceptance(desk, monkeypatch):
    monkeypatch.setattr(ms, "ACCEPTANCE_STRICT", False)
    deal = _say(_deal(street="15 Example Ave"), "The seller accepted your offer!")
    assert deal["accepted_price"] == 53_000
