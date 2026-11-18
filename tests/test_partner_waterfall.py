"""Money-partner e-mails show the deal economics (operator 2026-11-17):

1. the cold partner teaser adds rounded economics from the stored valuation (`partner_auto.teaser_economics`);
2. a partner's one-sentence non-circumvention gets the Investor Profit Waterfall Memo on our warm deals in their county
   (`research_firm.waterfall_memo`), never "I don't have one under contract today";
3. off-market-only buyers never get a partner note about a listed house.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmReply, FirmTarget, Interaction
from engine import firm_outbox as fo
from engine import partner_blast as pb
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import SAT, SAT_ET, SPEC, _partner, _target, _world


@pytest.fixture()
def teaser(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "teaser_economics": True})


@pytest.fixture()
def memo_on(monkeypatch):
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "waterfall_memo": True})


def _our_offer(db):
    """_world's live offer (Asbury Park, $475,900 against a $535,000 ask), re-valued so a buyer at our offer + $10K
    still makes money: ARV $700,000, $60,000 rehab."""
    from db.models import Lead
    ld = db.query(Lead).filter(Lead.offer_amount == 475900).one()
    v = ld.property.current_valuation
    v.arv_estimate = 700000
    v.assumptions_json = {**(v.assumptions_json or {}), "quant": {"arv": 700000, "repairs": 60000,
                                                                 "annual_taxes_used": 9000, "buyer_max": 495000}}
    ld.property.beds, ld.property.baths, ld.property.sqft = 3, 2, 1650
    ld.last_contact_at = SAT - timedelta(days=1)
    db.flush()
    return ld


# -- 1. the cold teaser ----------------------------------------------------------------------------------------------
def test_the_teaser_shows_rounded_economics_and_never_the_address(live, teaser):
    db = live
    _world(db)
    ld = _our_offer(db)
    e = pb.deal_economics(ld)
    assert e["basis"] == 485900 and e["profit"] > 0
    spec = pb.auto_spec(ld, "pof")
    body = spec["buyer_body"]
    assert "Target purchase ~$490,000, est. rehab ~$60,000, ARV ~$700,000 (nearby renovated sales)" in body
    profit = int(round(e["profit"] / 5000) * 5000)
    assert f"projected net investor profit ~${profit:,} (~{round(e['roi'] * 100)}% net return after rehab, taxes " \
           "and closing)" in body
    assert "475" not in body and "TEST ST" not in body.upper() and not fo.names_street(body)
    assert "Target purchase" in spec["summary"] and "Target purchase" in spec["agent_body"]
    res = pb.queue(db, {**spec, "key": "teaser"}, SAT_ET)               # the outbox takes it (no street, no blocks)
    db.commit()
    rows = db.query(FirmOutbox).filter(FirmOutbox.key.like("partner:teaser:%")).all()
    assert res["blast_queued"] >= 1 and rows and all(r.status == "queued" for r in rows)
    assert all("Target purchase ~$490,000" in r.body for r in rows)


def test_no_profit_or_no_valuation_falls_back_to_the_plain_note(live, teaser, monkeypatch):
    db = live
    _world(db)
    from db.models import Lead
    ld = db.query(Lead).filter(Lead.offer_amount == 475900).one()      # ARV $500K: a buyer at $485,900 loses money
    assert pb.teaser_line(ld) == ""
    assert "Target purchase" not in pb.auto_spec(ld, "pof")["buyer_body"]
    v = ld.property.current_valuation
    v.is_current = False
    db.flush()
    assert pb.deal_economics(ld) is None and pb.teaser_line(ld) == ""
    # and the setting off (the pre-2026-11-17 note) never adds it, even with good numbers
    v.is_current = True
    db.flush()
    _our_offer(db)
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "teaser_economics": False})
    assert "Target purchase" not in pb.auto_spec(ld, "pof")["buyer_body"]


# -- 2. the waterfall memo after the agreement ----------------------------------------------------------------------
def _agree(t, row, mid="<ok@shorepartners>"):
    return SimpleNamespace(message_id=mid, subject="Re: " + row.subject, from_email=t.email,
                           text="I agree not to contact the listing agent or seller directly without Maharsh.",
                           in_reply_to=row.message_id, references=[row.message_id], received=SAT)


def test_the_agreement_gets_the_waterfall_memo_in_their_thread(live, memo_on):
    db = live
    _world(db)
    ld = _our_offer(db)
    db.add(Interaction(lead_id=ld.id, channel="email", outcome="OFFER_SENT_TO_AGENT", occurred_at=SAT - timedelta(days=2)))
    t, row = _partner(db)
    db.commit()
    r = fo.handle_reply(db, _agree(t, row), t.id, SAT)
    db.commit()
    assert fo.nda_signed(db.get(FirmTarget, t.id)) and r.status == "memo_sent"
    memo = db.query(FirmOutbox).filter(FirmOutbox.key.like("memo:%")).one()
    assert (memo.status, memo.kind, memo.priority, memo.in_reply_to) == ("queued", "reply", fo.PRIORITY_REPLY,
                                                                        "<ok@shorepartners>")
    body = memo.body
    street = ld.property.street_address.title()
    assert street in body and "Asbury Park" in body and "Monmouth County" in body       # the address may go now
    assert "3 bed, 2 bath, 1,650 sqft, built 1925, taxes $9,000/yr, asking $535,000" in body
    # Prompt 4 item 4.2 (2026-11-18): the seller-side contract price and the fee never appear
    assert "Status: our cash offer is in with the listing agent." in body and "$475,900" not in body
    assert "Target All-In Buyer Acquisition Price: $485,900 cash, as-is" in body and "= Total all-in: $" in body
    assert "Assignment fee" not in body and "Purchase price" not in body
    assert "ARV estimate: $700,000" in body and "Projected net profit: $" in body and "verified" not in body
    assert "Comparable sales: 9 Comp St (" in body and "2026-08-01" not in body
    assert "It isn't under contract yet. When it is and attorney review ends, you (or your client) take it at the " \
           "Target All-In Acquisition Price shown." in body and "redacted proof of funds" in body
    assert "I'm a principal investor negotiating directly" in body
    assert "QUINN" not in body.upper()                                       # never the homeowner / defendant
    assert "I don't have one under contract" not in body


def test_status_says_negotiating_without_a_written_offer_and_nothing_goes_without_a_warm_deal(live, memo_on):
    db = live
    _world(db)
    ld = _our_offer(db)
    t, row = _partner(db)
    db.commit()
    db.get(FirmTarget, t.id).data_json = {"nda_signed": 1}
    memo = fo.waterfall_memo(db, db.get(FirmTarget, t.id), now=SAT)
    assert "Status: negotiating with the listing agent; nothing is in writing yet." in memo and "$475,900" not in memo
    assert "written offer of" not in memo and "under contract with" not in memo
    # a direct buyer lock for someone else, or a Daniel's Law suppression on the street: off the memo -> None
    from engine import deal_locks as dl
    dl.set_direct_buyer(db, ld.id, "Other Capital LLC")
    assert fo.waterfall_memo(db, db.get(FirmTarget, t.id), now=SAT) is None
    dl.set_direct_buyer(db, ld.id, "Matt Partner")                            # the partner himself is the buyer: fine
    assert fo.waterfall_memo(db, db.get(FirmTarget, t.id), now=SAT)
    from engine.compliance import suppress_address
    p = ld.property
    suppress_address(db, f"{p.street_address}, {p.city} NJ {p.zip_code}", source="daniels_law")
    db.flush()
    assert fo.waterfall_memo(db, db.get(FirmTarget, t.id), now=SAT) is None


def test_no_warm_deal_or_setting_off_sends_nothing_and_leaves_the_reply_for_a_person(live, memo_on, monkeypatch):
    db = live
    _world(db)                                     # ARV $500K: no profit at the buyer basis -> not a deal to offer
    t, row = _partner(db)
    db.commit()
    r = fo.handle_reply(db, _agree(t, row), t.id, SAT)
    db.commit()
    assert fo.nda_signed(db.get(FirmTarget, t.id)) and r.status == "new"
    assert db.query(FirmOutbox).filter(FirmOutbox.key.like("memo:%")).count() == 0
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "waterfall_memo": False})
    _our_offer(db)
    t2 = _target(db, "nia@shorepartners.example", "investor_agent", name="Nia Partner")
    from engine.streams.base import Outbound
    row2 = fo.enqueue(db, Outbound(stream="s1", key=f"partner:asbury-1114:{t2.email}", to=t2.email,
                                   subject="Two as-is Asbury Park houses", body="Hi Nia, two as-is deals.",
                                   kind="partner_note", target_id=t2.id), SAT)
    row2.status, row2.message_id = "sent", "<pn2@desk.example>"
    db.commit()
    fo.handle_reply(db, _agree(t2, row2, "<ok2@shorepartners>"), t2.id, SAT)
    assert db.query(FirmOutbox).filter(FirmOutbox.key.like("memo:%")).count() == 0


def test_the_memo_never_goes_before_the_agreement(live):
    db = live
    _world(db)
    _our_offer(db)
    t, _ = _partner(db)
    assert fo.waterfall_memo(db, t, now=SAT) is None


# -- 3. off-market-only buyers ---------------------------------------------------------------------------------------
def test_off_market_only_buyers_skip_listed_house_notes(live):
    db = live
    from engine import cloud_desk as cd
    _world(db)
    key = "k" * 32
    out = cd.apply_note(cd.seal_note([{"firm_target": {"kind": "flipper", "email": "quiet@offmkt.example",
                                                       "org": "Quiet Offmarket LLC", "county": "Monmouth",
                                                       "off_market_only": True}}], cd.public_hex(key)), key)
    assert out["note_done"] == 1 and "note_errors" not in out, out
    db.expire_all()
    t = db.query(FirmTarget).filter_by(email="quiet@offmkt.example").one()
    assert t.data_json.get("off_market_only")
    assert "quiet@offmkt.example" not in [c.email for c in pb.pick(db, "Monmouth", 15, now=SAT, key="x")]
    assert "quiet@offmkt.example" in [c.email for c in pb.pick(db, "Monmouth", 15, now=SAT, key="x", off_market=True)]
    res = pb.queue(db, {**SPEC, "key": "listed"}, SAT_ET)
    assert res["blast_queued"] >= 1
    assert db.query(FirmOutbox).filter_by(to_email="quiet@offmkt.example").count() == 0
    pb.queue(db, {**SPEC, "key": "pocket", "off_market": True}, SAT_ET)
    assert db.query(FirmOutbox).filter_by(to_email="quiet@offmkt.example", kind="partner_note").count() == 1


@pytest.mark.parametrize("text", ["If it's listed on the market I'm not interested.",
                                  "We only buy off-market, sorry.",
                                  "Off market deals only for us.",
                                  "I don't buy anything listed."])
def test_an_off_market_only_reply_flags_the_buyer_without_closing_it(live, text):
    db = live
    assert fo.classify(text) == "off_market_only"
    t, row = _partner(db)
    db.commit()
    mail = SimpleNamespace(message_id=f"<om{abs(hash(text))}@x>", subject="Re: " + row.subject, from_email=t.email,
                           text=text, in_reply_to=row.message_id, references=[row.message_id], received=SAT)
    r = fo.handle_reply(db, mail, t.id, SAT)
    db.commit()
    t = db.get(FirmTarget, t.id)
    assert t.data_json.get("off_market_only") and t.stage == "REPLIED" and r.status == "closed"
    assert t.email in pb.off_market_only_emails(db)
    assert fo.classify("Not interested.") == "not_interested"
    assert fo.classify("Yes, send it over") == "interested"


def test_a_plain_reply_is_not_off_market_only():
    for text in ("Is it listed?", "Yes, interested if it's still on the market", "What's the list price?"):
        assert fo.classify(text) != "off_market_only"
    assert FirmReply  # imported for the module's own fixtures


def test_i_will_not_contact_either_party_is_the_agreement_too(live, memo_on):
    """2026-11-17, Yara: "I will not contact either party and work with you" is the non-circumvention in her own words,
    so it unlocks the memo like the exact sentence does; "I will not contact you again" is not."""
    db = live
    _world(db)
    ld = _our_offer(db)
    db.add(Interaction(lead_id=ld.id, channel="email", outcome="OFFER_SENT_TO_AGENT", occurred_at=SAT - timedelta(days=2)))
    t, row = _partner(db)
    db.commit()
    mail = SimpleNamespace(message_id="<own@words>", subject="Re: " + row.subject, from_email=t.email,
                           text="I will not contact either party and work with you\nHow are you getting paid?",
                           in_reply_to=row.message_id, references=[row.message_id], received=SAT)
    r = fo.handle_reply(db, mail, t.id, SAT)
    db.commit()
    assert fo.nda_signed(db.get(FirmTarget, t.id)) and r.status == "memo_sent"
    assert not fo._AGREE.search("I will not contact you again") and fo._AGREE.search("we won't go around you")


def test_an_agreement_recorded_by_note_can_send_the_memo(live, memo_on):
    """{"nda_signed": e-mail, "via": "email", "memo": true}: an agreement the reader missed is recorded from the chat and
    the waterfall memo goes in their thread, answering their newest reply."""
    from engine import cloud_desk as cd
    db = live
    _world(db)
    ld = _our_offer(db)
    db.add(Interaction(lead_id=ld.id, channel="email", outcome="OFFER_SENT_TO_AGENT", occurred_at=SAT - timedelta(days=2)))
    t, row = _partner(db)
    db.add(FirmReply(message_id="<their@yes>", target_id=t.id, stream="s1", from_email=t.email,
                     subject="Re: " + row.subject, received_at=SAT, body_text="ok", intent="interested",
                     status="answered"))
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"nda_signed": t.email, "via": "email", "memo": True}], cd.public_hex(key))
    assert cd.apply_note(note, key, now=SAT)["note_done"] == 1
    db.expire_all()
    assert fo.nda_signed(db.get(FirmTarget, t.id))
    memo = db.query(FirmOutbox).filter(FirmOutbox.key == "memo:<their@yes>").one()
    assert memo.status == "queued" and memo.in_reply_to == "<their@yes>" and "Target All-In Buyer Acquisition Price" in memo.body


def test_a_closed_deal_and_another_states_house_are_never_in_the_memo(live, memo_on):
    """2026-11-17: a Westchester partner's memo carried two Ocean County houses, one whose seller had already turned
    us down. A plain no (REJECT) / dead / hard-passed lead is never pitched, and the memo stays in the partner's state."""
    from db.models import InboundReply
    db = live
    _world(db)
    ld = _our_offer(db)
    t, row = _partner(db)
    db.commit()
    assert [d.id for d in fo.warm_deals(db, db.get(FirmTarget, t.id), 3, SAT)] == [ld.id]
    # the seller's agent says no: the house drops out
    db.add(InboundReply(message_id="<no@seller>", lead_id=ld.id, from_email="agent@brokerage.example", status="dismissed",
                        intents_json=["REJECT"], created_at=SAT - timedelta(hours=2)))
    db.commit()
    assert fo.warm_deals(db, db.get(FirmTarget, t.id), 3, SAT) == []
    # a counter keeps it alive
    rep = db.query(InboundReply).filter(InboundReply.message_id == "<no@seller>").one()
    rep.intents_json = ["REJECT", "COUNTER"]
    db.commit()
    assert [d.id for d in fo.warm_deals(db, db.get(FirmTarget, t.id), 3, SAT)] == [ld.id]
    # a partner whose own counties are in New York hears about no New Jersey house
    monkey_state = fo._target_state
    try:
        fo._target_state = lambda session, counties: "NY"
        assert fo.warm_deals(db, db.get(FirmTarget, t.id), 3, SAT) == []
    finally:
        fo._target_state = monkey_state


def test_a_deal_we_stepped_back_from_is_not_pitched_unless_the_seller_came_down(live, memo_on):
    """2026-11-17: 52-54 Lakeview Ave / 54 N 4th St ("I'll step back for now", "I can't get to $380,000") went to a
    Passaic partner. Excluded until the agent comes back with a lower counter, or while their number sits above the
    buyer basis we would show."""
    from db.models import InboundReply
    db = live
    _world(db)
    ld = _our_offer(db)
    t, row = _partner(db)
    db.add(InboundReply(message_id="<held@seller>", lead_id=ld.id, from_email="agent@brokerage.example",
                        status="dismissed", intents_json=["COUNTER"], counter_amount=535000,
                        analysis_json={"reply_text": "Thanks for the number. $535,000 is more than the house works "
                                                     "for me as-is, so I'll step back for now."},
                        created_at=SAT - timedelta(hours=3)))
    db.commit()
    tt = db.get(FirmTarget, t.id)
    assert fo.warm_deals(db, tt, 3, SAT) == []                              # we stepped back, nothing changed
    db.add(InboundReply(message_id="<lower@seller>", lead_id=ld.id, from_email="agent@brokerage.example",
                        status="dismissed", intents_json=["COUNTER"], counter_amount=500000,
                        created_at=SAT - timedelta(hours=1)))
    db.commit()
    assert [d.id for d in fo.warm_deals(db, tt, 3, SAT)] == [ld.id]         # the seller came down
    ld.last_counter_amount = 600000                                        # above the $485,900 basis we would show
    db.commit()
    assert fo.warm_deals(db, tt, 3, SAT) == []
    ld.last_counter_amount = 480000
    db.commit()
    assert [d.id for d in fo.warm_deals(db, tt, 3, SAT)] == [ld.id]
