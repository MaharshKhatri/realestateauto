"""v5.6 item 16: buyer-first pricing. No written seller offer above the best CONFIRMED buyer number less the $5K fee floor; with no confirmed
buyer number the seller is asked for their net (or told the numbers are being finalized when the net is known) and the deal is pitched to
buyers first."""
from datetime import datetime, timezone

from engine import deal_ledger, offer_letter

BUYER = {"anti_circumvention_confirmed": True, "committed_price": 100000, "pof_verified": True,
         "commitment_message_id": "msg-1", "pof_evidence_url": "https://example.org/pof",
         "evidence_expires_at": "2030-01-01T00:00:00+00:00"}
DEAL = {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "underwriting": {"flip_max": 120000}, "facts": {},
        "assignment_allowed": True, "assignment_costs": 0, "unrestricted_cash": 0, "emd_required": 0,
        "assignment_authority_url": "https://example.org/assignment", "authority_expires_at": "2030-01-01T00:00:00+00:00",
        "cash_source_url": "https://example.org/cash", "cash_expires_at": "2030-01-01T00:00:00+00:00"}
ASK = "Please send your written offer."


def test_no_confirmed_buyer_number_means_no_written_offer():
    assert offer_letter.ineligible_reason(DEAL, ASK, 90000) == "no_confirmed_buyer_number"
    unconfirmed = {**DEAL, "buyers": {"b@x.test": {"committed_price": 100000}}}                     # never agreed not to go around us
    withdrawn = {**DEAL, "buyers": {"b@x.test": {**BUYER, "withdrawn": True}}}
    assert offer_letter.ineligible_reason(unconfirmed, ASK, 90000) == "no_confirmed_buyer_number"
    assert offer_letter.ineligible_reason(withdrawn, ASK, 90000) == "no_confirmed_buyer_number"


def test_the_cap_is_the_best_confirmed_number_less_5k():
    deal = {**DEAL, "buyers": {"a@x.test": BUYER, "b@x.test": {**BUYER, "committed_price": 110000}, "c@x.test": {"committed_price": 150000}}}
    assert deal_ledger.best_buyer_number(deal) == 110000 and deal_ledger.buyer_cap(deal) == 105000
    assert offer_letter.eligible(deal, ASK, 105000)
    assert offer_letter.ineligible_reason(deal, ASK, 105001) == "above_buyer_number_less_fee"


def test_the_seller_reply_asks_for_the_net_or_holds_without_a_number():
    assert deal_ledger.buyer_first_reply(DEAL) == "Before I put a number in writing, what does the seller need to net on an as-is cash close?"
    known = {**DEAL, "facts": {"price_floor": 85000}}
    reply = deal_ledger.buyer_first_reply(known)
    assert reply == deal_ledger.BUYER_FIRST_HOLD
    assert "$" not in reply and not any(ch.isdigit() for ch in reply)


def test_a_seller_written_ask_with_no_buyer_number_gets_the_net_question_and_buyers_first(tmp_path, monkeypatch):
    from engine import sms_negotiator
    file = tmp_path / "deals_ledger.json"
    file.write_text('{"deals": {"d1": {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "stage": "FLOOR_CONFIRMED"}}}')
    monkeypatch.setattr(deal_ledger, "path", lambda: file)
    now = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
    sms_negotiator.mark_buyers_first("d1", now)
    sms_negotiator.mark_buyers_first("d1", now.replace(hour=16))                                 # the first time stays
    assert deal_ledger.doc()["deals"]["d1"]["buyers_first_at"] == now.isoformat()


from test_v52_autonomous_sms import live, seller_deal  # noqa: E402,F401 - fixture


def test_sms_written_ask_without_a_buyer_number_gets_no_number(live):  # noqa: F811
    key = seller_deal()                                                   # floor known, no confirmed buyer
    live.inbound("Please email your written offer, seller needs 45k.")
    text = live.sent[-1]["text"]
    assert "$" not in text and text == deal_ledger.BUYER_FIRST_HOLD
    assert deal_ledger.doc()["deals"][key].get("buyers_first_at")


def test_sms_written_ask_with_a_confirmed_buyer_can_go_up_to_the_cap(live):  # noqa: F811
    key = seller_deal()
    with __import__("engine.desk_state", fromlist=["edit"]).edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][key].update(assignment_allowed=True, assignment_costs=0, unrestricted_cash=0, emd_required=0,
                                 assignment_authority_url="https://example.org/assignment",
                                 authority_expires_at="2030-01-01T00:00:00+00:00",
                                 cash_source_url="https://example.org/cash", cash_expires_at="2030-01-01T00:00:00+00:00")
        doc["deals"][key]["buyers"] = {"b@fundco.example.test": {**BUYER, "committed_price": 60000}}
    live.inbound("Please email your written offer, seller needs 45k.")
    assert deal_ledger.doc()["deals"][key].get("buyers_first_at") is None
