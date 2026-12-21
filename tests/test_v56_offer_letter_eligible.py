"""v5.6 item 5: offer_letter.eligible() only when the agent asked in writing (WRITTEN), the price is at or under our ceiling,
and that number was not already rejected. Condition facts alone never trigger a letter."""
import pytest

from engine import offer_letter

DEAL = {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "underwriting": {"flip_max": 100000},
        "facts": {"occupancy": "vacant", "systems_condition": "new roof", "photos_available": True},
        # v8.3.0: a written offer needs a funded exit: assignment authority, deposit coverage and buyer POF evidence
        "assignment_allowed": True, "assignment_costs": 0, "unrestricted_cash": 0, "emd_required": 0,
        "assignment_authority_url": "https://example.org/assignment", "authority_expires_at": "2030-01-01T00:00:00+00:00",
        "cash_source_url": "https://example.org/cash", "cash_expires_at": "2030-01-01T00:00:00+00:00",
        # v5.6 item 16: a confirmed buyer number ($100K, so written offers up to $99K) backs every written offer
        "buyers": {"buyer@fundco.example.test": {"anti_circumvention_confirmed": True, "committed_price": 100000,
                                                 "pof_verified": True, "commitment_message_id": "msg-1",
                                                 "pof_evidence_url": "https://example.org/pof",
                                                 "evidence_expires_at": "2030-01-01T00:00:00+00:00"}}}


@pytest.mark.parametrize("text", ["Please send your written offer to me.", "Email the offer to agent@example.test",
                                  "Can you submit an LOI?", "Offers submitted via email only."])
def test_written_request_under_ceiling(text):
    assert offer_letter.eligible(DEAL, text, 90000)


@pytest.mark.parametrize("text", ["It is vacant and the roof is new.", "What's your number?", "Call me about it."])
def test_condition_facts_or_a_verbal_ask_never_trigger_a_letter(text):
    assert offer_letter.ineligible_reason(DEAL, text, 90000) == "not_asked_in_writing"


def test_price_above_ceiling_or_unknown_ceiling():
    assert offer_letter.ineligible_reason(DEAL, "Send your written offer.", 100001) == "price_above_ceiling"
    assert offer_letter.ineligible_reason({**DEAL, "underwriting": {}}, "Send your written offer.", 50000) == "price_above_ceiling"
    assert offer_letter.ineligible_reason(DEAL, "Send your written offer.", None) == "no_price"


def test_an_already_rejected_number_is_never_written():
    deal = {**DEAL, "rejected_offers": {"evt1": 90000}}
    assert offer_letter.ineligible_reason(deal, "Send your written offer.", 90000) == "price_already_rejected"
    assert offer_letter.eligible(deal, "Send your written offer.", 95000)
