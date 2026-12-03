"""2026-11-18 (Prompt 3): follow-up signatures, seller-email guard, the negotiator's no-after-offer / courtesy / deposit /
dual-agency answers, greetings and the tabled lock.

- 3.1 a follow-up builds a fresh sign-off: no old "--- Details ---" block, no "and/or assigns", no phone in an
  email-first week, the CAN-SPAM postal address and opt-out kept;
- 3.2 the priced Touch 2 body is two sentences and the net-to-seller point is made once;
- 3.3 one figure (never a range), no "assign" wording, a no to a written offer asks for their counter (never facts),
  a seller floor above our reach gets the one ballpark, a disclosed dual agent paid only by the seller;
- 3.4 the name they sign with, team greetings, no "Rd..", the buyer's name / address and the tiered deposit;
- 3.5 quoted history is stripped; courtesy closes and "we will forward to the seller" get timers and no e-mail.
"""
from __future__ import annotations

from datetime import datetime

import pytest

from core.config import settings
from db.models import Contact
from engine import agent_outreach as ao
from engine import autopilot
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from engine import human_copy as hc
from engine import reply_negotiator as rn
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture

NOW = datetime(2026, 11, 18, 14, 0)


# -- 3.4b / 3.4c ----------------------------------------------------------------------------------------------------
def test_street_never_keeps_a_trailing_period():
    assert hc.street("88 Pond Test Rd., Brick") == "88 Pond Test Rd"
    assert f"{hc.street('88 POND TEST RD.')}." == "88 Pond Test Rd."


@pytest.mark.parametrize("name, want", [
    ("Kathleen Sample", "Kathleen"), ("The Smith Group", "Smith Group Team"), ("Keller Team", "Keller Team"),
    ("The", "there"), ("ABC Realty LLC", "ABC Realty Team"), (None, "there"),
])
def test_first_name_reads_team_names_and_never_says_hi_the(name, want):
    assert hc.first_name(name) == want


# -- 3.3a / 3.3b ----------------------------------------------------------------------------------------------------
def test_the_seller_guard_turns_ranges_into_one_figure_and_drops_assign_wording():
    out = hc.seller_guard("My number is $465,000-$475,000, or $495,700 to $500,700. The buyer is Me and/or assigns; "
                          "I may assign the contract to another investor, with a short assignment rider.")
    # 2026-11-19 (M-P1-7): a collapsed range never moves the price up: the low end, rounded down to $1,000
    assert "around $465,000" in out and "around $495,000" in out
    assert "assign" not in out.lower() and "designated purchasing entity" in out
    assert "assign" not in hc.investor_disclosure("Maharsh Khatri").lower()


# -- 3.1 ------------------------------------------------------------------------------------------------------------
def test_a_follow_up_builds_a_fresh_signature_without_the_old_details_block(db, operator, monkeypatch):  # noqa: F811
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "email_only_until": "2099-01-01"})
    lead = listed(db)
    old = ("Hi Pat,\n\nIs it still available?\n\nThanks,\nJordan\nJordan Operator\n908-555-0100\n\n--- Details ---\n"
           "Who's buying: The buyer is \"Jordan Operator and/or assigns\"\nMail: PO Box 10, Edison, NJ 08817")
    for kind, anchor in (("opener", None), ("offer", 300300)):
        pk = ao.AgentPacket(lead_id=lead.id, property_id=lead.property.id, kind=kind, agent_contact_id=1,
                            agent_name="Pat Agent", agent_first="Pat", brokerage=None, agent_email="pat@broker.test",
                            agent_phone=None, address="88 Pond Test Rd., Brick", list_price=380000, dom=90,
                            anchor=anchor, best=310000, list_to_mao_75=None, subject="question", email_body=old,
                            sms_text="", mailto=None)
        body = autopilot.followup_packet(lead, pk).email_body
        assert "--- Details ---" not in body and "and/or assigns" not in body and "555-0100" not in body
        assert "PO Box 10, Edison, NJ 08817" in body and "rather I not email you again" in body and "Rd.." not in body
        if anchor:
            assert "around $301,000" in body and " to $" not in body


# -- 3.3c: a no to a written offer ----------------------------------------------------------------------------------
def test_a_no_to_our_written_offer_asks_for_their_counter_never_facts(db, operator, monkeypatch):  # noqa: F811
    from engine import quant_pricing as qp
    monkeypatch.setitem(qp.costs(), "negotiation", {**qp.costs()["negotiation"], "counter_inquiry": True})
    lead = listed(db)
    lead.offer_amount = 203000
    db.flush()
    an = rn.analyze(db, lead, "He will not be accepting your offer.\nJodi Monetti\n> On Nov 17, 2026, at 8:06 AM, "
                              "x@y.com wrote:\n> Could you confirm the bedrooms, baths and square footage?", now=NOW)
    assert an.kind == "counter_inquiry" and "REJECT" in an.parsed.intents
    assert "counter number" in an.reply_text and "$203,000 cash offer on the table" in an.reply_text
    assert "square footage" not in an.reply_text and "bedrooms" not in an.reply_text
    assert gm.parked_reason(db, lead, type("R", (), {"price": None, "id": 0})(), an) is None


# -- 3.5: courtesy closes and forwarding ---------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["I will definitely contact you should anything changes", "Please check back",
                                  "Thanks, let's keep in touch!", "Best of luck with your search."])
def test_a_courtesy_close_is_dismissed_with_a_21_day_timer_and_no_email(db, operator, text):  # noqa: F811
    lead = listed(db)
    an = rn.analyze(db, lead, text, now=NOW)
    assert {"ACK_WAIT", "COURTESY_CLOSE"} <= an.parsed.intents and "HARD_PASS" not in an.parsed.intents
    assert an.reply_text == "" and an.followup_at.date() == datetime(2026, 12, 9).date()


def test_a_courtesy_close_after_contract_talk_checks_back_in_12_days(db, operator, monkeypatch):  # noqa: F811
    lead = listed(db)
    monkeypatch.setattr(rn, "_contract_status_discussed", lambda s, l: True)
    an = rn.analyze(db, lead, "I will definitely contact you should anything change", now=NOW)
    assert an.followup_at.date() == datetime(2026, 11, 30).date()


def test_a_hard_no_is_still_a_hard_pass():
    assert not rn.courtesy_close("Not interested. Best of luck with your home search.")


def test_forwarding_to_the_seller_waits_four_business_days():
    w = rn.wait_promise("We will forward to the seller.", NOW)          # Wednesday
    assert w is not None and w.followup.date() == datetime(2026, 11, 24).date()


# -- 3.4d / 3.3d ----------------------------------------------------------------------------------------------------
def test_a_deposit_question_gets_the_buyer_name_address_and_tiered_deposit(db, operator):  # noqa: F811
    lead = listed(db)
    lead.offer_amount = 470000
    db.flush()
    line = rn.deposit_line(lead)
    assert "Jordan Operator, PO Box 10, Edison, NJ 08817" in line and "$5,000, paid after attorney review" in line
    an = rn.analyze(db, lead, "How much is the deposit and what is the buyer's name and address?", now=NOW)
    assert an.kind == "deposit_answer" and "$5,000" in an.reply_text


def test_an_offer_to_represent_us_gets_the_disclosed_dual_agent_line(db, operator):  # noqa: F811
    lead = listed(db)
    an = rn.analyze(db, lead, "Great, so I could be your buyer's agent.", now=NOW)
    assert "OFFERS_REP" in an.parsed.intents
    assert "paid solely by the Seller" in an.reply_text and "$0 brokerage fee owed by the Buyer" in an.reply_text


# -- 3.4a ------------------------------------------------------------------------------------------------------------
def test_the_greeting_uses_the_name_they_sign_with(db):
    lead = listed(db)
    card = lead.contacts[0]
    card.name = "Kathleen Sample"
    db.flush()
    signed = gm.signed_name(gm.quoted_cut("Sounds good.\n\nThanks,\nKathy\nOn Tue, Nov 17 x wrote:\n> Thanks,\n> Jordan"))
    who = gm.writer_contact(lead, "pat@broker.test", "Kathleen Sample", card=card, text=signed)
    assert hc.first_name(who.name) == "Kathy" and isinstance(who, Contact)
    assert gm.writer_contact(lead, "pat@broker.test", "Kathleen Sample", card=card, text="Tonya").name == "Kathleen Sample"


# -- the tabled lock (0.3) -------------------------------------------------------------------------------------------
def test_a_tabled_deal_records_the_floor_and_leaves_partner_pitches(db):
    lead = listed(db)
    dl.mark_tabled(db, lead, seller_floor=800000, reason="seller floor above our reach")
    db.flush()
    assert dl.tabled(db, lead.id)["seller_floor"] == 800000 and lead.last_counter_amount == 800000
    assert fo._closed_deal(db, lead)
