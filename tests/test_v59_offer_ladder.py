"""v5.9: the computed ceiling, the offer ladder and the self-audit every seller-side reply passes before it goes out."""
from datetime import datetime, timedelta, timezone

import pytest

from engine import deal_ledger, offer_ladder as ol

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
_EXPIRY = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
DEAL = {"id": "lad1", "street": "14 Example Ave", "state": "MI", "ask": 120_000, "underwriting": {"flip_max": 100_000},
        "assignment_allowed": True, "assignment_authority_url": "https://example.org/assignment", "authority_expires_at": _EXPIRY,
        "assignment_costs": 0, "unrestricted_cash": 10_000, "emd_required": 0,
        "cash_source_url": "https://example.org/cash", "cash_expires_at": _EXPIRY,
        "buyers": {"b@example.com": {"anti_circumvention_confirmed": True, "committed_price": 101_000, "pof_verified": True,
                                     "pof_evidence_url": "https://example.org/pof", "commitment_message_id": "<pof>",
                                     "evidence_expires_at": _EXPIRY}}}


def test_the_ceiling_and_every_rung_come_from_buyer_max():
    lad = ol.compute(DEAL)
    assert lad.buyer_max == 100_000 and lad.ceiling == 95_000               # buyer max less the $5K fee floor
    assert lad.rungs == (85_000, 90_000, 95_000) and max(lad.rungs) <= lad.ceiling


def test_the_ceiling_never_goes_above_the_ask_the_operator_or_a_committed_buyer(monkeypatch):
    monkeypatch.setattr(deal_ledger, "BUYER_FIRST", True)                     # conftest pins it off for pre-v5.6 fixtures
    assert ol.compute({**DEAL, "ask": 80_000}).ceiling == 80_000
    assert ol.compute({**DEAL, "operator_ceiling": 70_000}).ceiling == 70_000
    committed = {**DEAL, "buyers": {"b@x.example": {"anti_circumvention_confirmed": True, "committed_price": 60_000}}}
    assert ol.compute(committed).ceiling == 55_000
    assert not ol.compute({"id": "x"}).ok                                      # no underwriting = no number


def test_a_solve_the_sender_remembered_is_the_buyer_max():
    ol.remember("solve1", 140_000)
    assert ol.compute({**DEAL, "id": "solve1"}).buyer_max == 140_000
    assert ol.compute({**DEAL, "id": "solve1", "cash_buyer_max": 90_000}).buyer_max == 90_000


def test_next_rung_climbs_and_never_repeats_a_rejected_number():
    deal = {**DEAL, "last_cash_offer": 85_000}
    assert ol.next_rung(deal) == 90_000
    deal["rejected_offers"] = {"m1": 90_000}
    assert ol.next_rung(deal) == 95_000
    deal["rejected_offers"]["m2"] = 95_000
    assert ol.next_rung(deal) is None                                         # the ladder is used up: no higher number exists
    assert ol.next_rung({**DEAL, "last_cash_offer": 95_000}) is None


def test_the_audit_refuses_a_number_above_the_ceiling_or_one_they_rejected():
    assert any("above the ceiling" in p for p in ol.self_audit("Could the seller do $96,000 cash as-is?", deal=DEAL))
    assert not ol.self_audit("Could the seller do $95,000 cash as-is?", deal=DEAL)
    rejected = {**DEAL, "rejected_offers": {"m1": 90_000}}
    assert any("turned down" in p for p in ol.self_audit("Would the seller take $90,000?", deal=rejected))
    assert any("no computed ceiling" in p for p in ol.self_audit("Would the seller take $50,000?", deal={"id": "none"}))


def test_their_own_number_quoted_back_and_deposits_are_not_our_offer():
    body = "My as-is numbers don't reach $150,000 right now. Could the seller share photos?"
    assert not ol.self_audit(body, deal=DEAL, theirs=["Seller wants $150,000."])
    assert not ol.self_audit("Earnest money of $1,000 goes to title in 3 business days. Does that work?", deal=DEAL)


def test_never_ask_the_same_question_three_times():
    ours = ["Hi Pat, is the seller open to an as-is offer?", "Following up: is the seller open to an as-is offer?"]
    problems = ol.self_audit("Is the seller open to an as-is offer?", deal=DEAL, ours=ours)
    assert any(p.startswith("asks again") for p in problems)
    invited = ol.self_audit("Would the seller consider a cash as-is offer?", deal=DEAL, theirs=["Yes, send me your offer."])
    assert any("already invited" in p for p in invited)
    assert not ol.self_audit("What does the seller need to net?", deal=DEAL, ours=ours)


def test_no_bare_acknowledgments():
    assert ol.bare_ack("Hi Pat,\n\nThanks for the update!\n\nBest,\nMaharsh")
    assert ol.bare_ack("Got it, thank you.")
    assert not ol.bare_ack("Thanks. Could you send a few interior photos?")
    assert not ol.bare_ack("Thanks, I'll send the written offer today.")
    assert any("bare acknowledgment" in p for p in ol.self_audit("Sounds good, thanks!", deal=DEAL))


@pytest.mark.parametrize("claim", ["My funding partners are ready.", "I have the cash ready to close.", "Proof of funds is attached.",
                                   "We're fully funded.", "Our private lender approved it."])
def test_claims_of_funds_we_dont_have_are_refused(claim):
    assert any("funds" in p for p in ol.self_audit(claim + " When can we talk?", deal=DEAL))


@pytest.mark.parametrize("wording", ["My buyer would want to walk it first. When works?", "My local partner can walk it Friday. Does that work?"])
def test_local_partner_and_my_buyer_wording_stays(wording):
    assert not [p for p in ol.self_audit(wording, deal=DEAL) if "funds" in p]


@pytest.mark.parametrize("text", ["We don't work with wholesalers.", "Sorry, the seller won't work with wholesalers",
                                  "No wholesalers please.", "We do not deal with wholesalers."])
def test_we_dont_work_with_wholesalers_is_dead(text):
    deal = deal_ledger.doc()["deals"].setdefault("ws", {"id": "ws", "stage": "INQUIRY"})
    deal_ledger.apply_message(deal, who="agent@example.test", role="seller", text=text, message_id="m-" + text[:6], now=NOW)
    assert deal["stage"] == "DEAD" and deal["no_wholesalers"]
    assert any("wholesalers" in p for p in ol.self_audit("Is the seller open to other terms?", theirs=[text]))


def test_a_no_to_our_number_is_recorded_and_never_resent():
    deal = {"id": "rj", "stage": "FLOOR_CONFIRMED", "last_cash_offer": 85_000, "underwriting": {"flip_max": 100_000}}
    deal_ledger.apply_message(deal, who="agent@example.test", role="seller", text="That's way too low, the seller won't accept it.",
                              message_id="rj1", now=NOW)
    assert deal_ledger.rejected_prices(deal) == {85_000}
    assert any("turned down" in p for p in ol.self_audit("Could the seller do $85,000?", deal=deal))
    accepted = {"id": "ok", "last_cash_offer": 85_000}
    deal_ledger.apply_message(accepted, who="a@example.test", role="seller", text="The seller accepted your offer.", message_id="ok1", now=NOW)
    assert not deal_ledger.rejected_prices(accepted)


def test_the_email_gate_reads_the_whole_thread():
    from types import SimpleNamespace as NS

    from engine import auto_negotiator as an
    ours = NS(own=True, folder="sent", text="Hi Pat, is the seller open to an as-is offer?")
    theirs = NS(own=False, folder="inbox", text="Yes, please send your offer.")
    io = NS(thread_messages=lambda mailbox, inb: [ours, theirs])
    inb = NS(mailbox="pool1", text="Any update?", subject="Re: 14 Example Ave")
    rec = {"street": "14 Example Ave", "state": "MI"}
    bad, warn = an.thread_audit(inb, "Hi Pat,\n\nIs the seller open to an as-is offer?\n\nThanks,\nMaharsh", rec=rec, io=io, state="MI", auto=True)
    assert bad and not warn
    bad, warn = an.thread_audit(inb, "Hi Pat,\n\nIs the seller open to an as-is offer?\n\nThanks,\nMaharsh", rec=rec, io=io, state="MI", auto=False)
    assert not bad and warn                                                  # the operator's own reply: a warning, not a block
    bad, _ = an.thread_audit(inb, "Hi Pat,\n\nMy funding partners can close fast. What does the seller need to net?", rec=rec, io=io, state="MI", auto=False)
    assert bad
