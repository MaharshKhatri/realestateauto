"""2026-11-17: the hard pass, thread-state reconciliation, the dead / quiet check-back notes, the net-to-seller framing
on every priced offer, and the below-floor ballpark.

27 Demo Ave: "Not interested. Thank you for your time and wish you the best in your home search. Also client not
interested in assignment of contract." got the $515,000 ceiling e-mail + PDF again two minutes later. 9 N Example Ave:
"Please call other agents with nonsense. Have a great evening". Another agent: "Hi we went thru this already"."""
from __future__ import annotations

import inspect
from datetime import datetime, timedelta

import pytest

from core.config import settings
from db.models import InboundReply, Interaction
from engine import agent_outreach as ao
from engine import contracts
from engine import deal_locks as dl
from engine import gmail_autopilot as gm
from engine import human_copy as hc
from engine import quant_pricing as qp
from engine import reply_negotiator as rn
from tests.factories import add_contact, make_lead
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import T0, FakeIMAP, live, mail, opener  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture
from tests.test_tri_state import PHILLY, YONKERS, _text

NOW = datetime(2026, 10, 20, 9, 0)
ASBURY = ("Not interested. Thank you for your time and wish you the best in your home search. Also client not "
          "interested in assignment of contract.")
NONSENSE = "Please call other agents with nonsense. Have a great evening"
THRU = "Hi we went thru this already"


@pytest.fixture()
def hard(monkeypatch):
    monkeypatch.setitem(qp.costs(), "negotiation", {**(qp.costs().get("negotiation") or {}), "hard_pass": True})


@pytest.fixture()
def ballpark(monkeypatch):
    monkeypatch.setitem(qp.costs(), "negotiation", {**(qp.costs().get("negotiation") or {}), "ballpark_math": True})
    # our final ($297,000) is 78% of the $380,000 ask: under an 80% gate the house is ask-first (no written number)
    monkeypatch.setitem(settings()["outreach"], "min_list_to_mao_75", 0.80)


@pytest.fixture()
def net(monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "net_to_seller": True})


def _poll(db, lead, uid, text, minutes=45):
    first = opener(db, lead)
    reply = mail(uid, text, subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    gm.set_imap_factory(lambda: FakeIMAP({uid: reply}))
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=minutes), smtp_factory=FakeSMTP)
    db.expire_all()
    return db.query(InboundReply).filter_by(lead_id=lead.id).order_by(InboundReply.id.desc()).first()


# -- 1. the hard-pass intent ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    ASBURY, NONSENSE, THRU, "We have been through this already.", "Not interested.", "Seller is not interested at this "
    "time, thanks", "Good luck with your home search!", "Best of luck in your search", "Hi, please stop wasting my time",
    "Not interested. It's still available if your number changes.",       # "still available" never wins over it
])
def test_a_closed_door_reads_as_a_hard_pass(hard, text):
    assert "HARD_PASS" in rn.parse_reply(text).intents


@pytest.mark.parametrize("text", [
    "Are you still interested?", "If you're not interested in the tenants, let me know.",
    "Not interested, way too low.", "Seller is not interested in an offer at that price.",
    "Also client not interested in assignment of contract.", "How is your home search going?",
    "Not interested, I'll let you know if that changes", "Yes it's still available. What's your number?",
])
def test_questions_conditions_and_price_noes_are_not_a_hard_pass(hard, text):
    assert "HARD_PASS" not in rn.parse_reply(text).intents


def test_off_by_default_in_the_shared_fixtures():
    assert "HARD_PASS" not in rn.parse_reply(ASBURY).intents


def test_the_reader_drafts_nothing_and_marks_the_lead_dead(db, operator, hard):
    lead = listed(db)
    lead.offer_amount, lead.next_followup_at = 515000, NOW + timedelta(days=2)
    a = rn.analyze(db, lead, "Not interested. Still available if you come up to asking.", now=NOW)
    assert a.kind == "hard_pass_no_reply" and a.reply_text == "" and a.sms_text == "" and a.followup_at is None
    assert gm.reply_price(a) is None
    rn.record(db, lead, a, "Not interested. Still available if you come up to asking.", now=NOW)
    assert lead.status_stage == "DEAD" and lead.next_followup_at is None and "dead: hard_pass" in lead.notes
    assert dl.locked(db, lead_id=lead.id) and "hard_pass" in dl.dead_reason(db, lead.id)
    assert not dl.locked(db, email="pat@broker.test")                       # a polite no holds this house only


def test_asbury_is_dismissed_with_no_reply_and_nothing_ever_goes_out(live, hard):
    db = live
    lead = listed(db)
    lead.offer_amount = 515000
    db.commit()
    row = _poll(db, lead, 81, ASBURY)
    sent = len(FakeSMTP.sent)                                               # (the opener went out inside _poll)
    assert row.status == "dismissed" and row.note.startswith("hard_pass")
    assert "HARD_PASS" in row.intents_json and not (row.analysis_json or {}).get("reply_text")
    db.refresh(lead)
    assert lead.status_stage == "DEAD" and lead.next_followup_at is None
    assert gm.auto_approve(now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)["sent"] == []
    assert gm.send_due(now=T0 + timedelta(minutes=58), smtp_factory=FakeSMTP) == 0
    with pytest.raises(gm.ApprovalError, match="blocked: hard_pass"):
        gm.send_custom_reply(db, lead.id, "My ceiling stays $515,000.", smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == sent
    assert dl.send_alerts(db, T0, FakeSMTP) == 0                            # dismissed: no [njw-hold] for it


def test_call_other_agents_with_nonsense_holds_the_agent_everywhere(live, hard):
    db = live
    lead = listed(db)
    db.commit()
    row = _poll(db, lead, 82, NONSENSE)
    assert row.status == "dismissed" and row.note.startswith("hard_pass")
    assert dl.locked(db, lead_id=lead.id) and dl.locked(db, email="pat@broker.test")


# -- 2. thread-state reconciliation --------------------------------------------------------------------------------
def test_a_hard_pass_anywhere_in_the_thread_blocks_every_later_send(live, hard):
    """The newest inbound reply is a hard pass even though one of our e-mails went out after it; a reply stored before
    the rule (no HARD_PASS in its intents) still counts, and a later "still available" gets nothing."""
    db = live
    lead = listed(db)
    db.commit()
    first = opener(db, lead)
    db.add(InboundReply(message_id="<old-pass@broker.test>", lead_id=lead.id, from_email="pat@broker.test",
                        subject="Re: x", received_at=T0.replace(tzinfo=None) + timedelta(minutes=10),
                        body_text=THRU, status="dismissed", intents_json=["REJECT"], match_method="thread"))
    db.add(Interaction(lead_id=lead.id, channel="email_smtp", outcome="AGENT_FOLLOWUP_SENT", notes="ours, after it",
                       occurred_at=T0.replace(tzinfo=None) + timedelta(minutes=20)))
    db.commit()
    assert dl.dead_reason(db, lead.id).startswith("hard_pass")
    later = mail(83, "Yes, it's still available. What's your offer?", subject=f"Re: {first['Subject']}",
                 in_reply_to=first["Message-ID"])
    gm.set_imap_factory(lambda: FakeIMAP({83: later}))
    n = len(FakeSMTP.sent)
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    db.expire_all()
    row = db.query(InboundReply).filter_by(message_id="<agent-83@broker.test>").one()
    assert row.status == "needs_approval" and row.note.startswith("hard_pass"), row.note   # seen, never sent
    db.refresh(lead)
    assert lead.status_stage == "DEAD" and dl.locked(db, lead_id=lead.id)
    assert gm.send_due(now=T0 + timedelta(minutes=58), smtp_factory=FakeSMTP) == 0
    assert gm.auto_approve(now=T0 + timedelta(minutes=59), smtp_factory=FakeSMTP)["sent"] == []
    with pytest.raises(gm.ApprovalError, match="blocked: hard_pass"):
        gm.approve(db, row.id, smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == n
    packet = ao.build_packet(lead, generate_loi=False, session=db)
    with pytest.raises(RuntimeError, match="blocked: hard_pass"):
        ao.deliver(packet, session=db, smtp_factory=FakeSMTP)
    assert lead.id not in {c["lead_id"] for c in gm.pick_cards(db, 10, now=T0)[0]}


def test_a_waiting_hard_pass_read_before_the_rule_is_closed_on_the_next_check(live, monkeypatch):
    db = live
    lead = listed(db)
    db.commit()
    row = _poll(db, lead, 84, ASBURY)                                      # rule off: it waits as before
    assert row.status in ("needs_approval", "dismissed")
    row.status, row.note = "needs_approval", "old reading"
    db.commit()
    monkeypatch.setitem(qp.costs(), "negotiation", {**(qp.costs().get("negotiation") or {}), "hard_pass": True})
    gm.refresh_open_replies(db, now=T0 + timedelta(hours=1))
    db.commit()
    db.refresh(row)
    db.refresh(lead)
    assert row.status == "dismissed" and row.note.startswith("hard_pass") and lead.status_stage == "DEAD"


def test_the_partner_sweep_and_the_nudges_skip_dead_leads():
    from engine import partner_blast
    src = inspect.getsource(partner_blast.auto_run)
    assert '"DEAD"' in src and "daily_sweep" in src                         # the sweep's own stage filter
    assert "DEAD" in str(dl.DEAD_STAGES)


# -- 3. sealed-note "dead" and "quiet_checkback_days" ----------------------------------------------------------------
def test_note_marks_a_lead_dead_and_another_for_a_quiet_check_back(live):
    from engine import cloud_desk as cd
    db = live
    dead = listed(db)
    later = listed(db)
    for ld, uid in ((dead, 85), (later, 86)):
        db.add(InboundReply(message_id=f"<w{uid}@broker.test>", lead_id=ld.id, from_email="pat@broker.test",
                            subject="Re: x", received_at=T0.replace(tzinfo=None), body_text="Maybe in the spring.",
                            status="needs_approval", match_method="thread"))
    dead.next_followup_at = datetime(2026, 11, 20, 10, 0)
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"lead": dead.id, "dead": "seller_passed"},
                         {"street": later.property.street_address, "quiet_checkback_days": 30}], cd.public_hex(key))
    out = cd.apply_note(note, key, now=T0)
    assert out["note_done"] == 2 and out["dead_marked"] == 1 and out["quiet_checkbacks"] == 1, out
    assert "note_errors" not in out and FakeSMTP.sent == []
    db.expire_all()
    assert dead.status_stage == "DEAD" and dead.next_followup_at is None and "dead: seller_passed" in dead.notes
    assert dl.locked(db, lead_id=dead.id) and dl.dead_reason(db, dead.id).startswith("dead:")
    rows = {r.lead_id: r for r in db.query(InboundReply).all()}
    assert rows[dead.id].status == "dismissed" and "seller_passed" in rows[dead.id].note
    assert rows[later.id].status == "dismissed" and "no e-mail" in rows[later.id].note
    assert later.next_followup_at == datetime(2026, 12, 4, 10, 0) and later.status_stage != "DEAD"
    with pytest.raises(gm.ApprovalError, match="blocked: dead"):
        gm.send_custom_reply(db, dead.id, "One more thought.", smtp_factory=FakeSMTP)


# -- 4. the net-to-seller framing -----------------------------------------------------------------------------------
NET = "Why it nets the seller more"


def _never_pays_the_agent(text: str) -> None:
    low = text.lower()
    assert "keeps the full commission" not in low and "pay you" not in low and "your commission" not in low


def test_every_priced_e_mail_states_the_three_advantages_in_one_sentence(db, operator, net):
    line = hc.net_to_seller_line()
    assert line.count(".") == 1 and "21-30 days or on the seller's preferred date" in line
    assert "no buyer-agent commission" in line and "$0 inspection or repair credits" in line and "leave unwanted" in line
    _never_pays_the_agent(line)
    lead = listed(db)
    packet = ao.build_packet(lead, generate_loi=False, session=db, reply_flags={"ANSWERED"})
    assert packet.kind == "offer" and NET in packet.email_body and hc.lint(packet.email_body) == []
    priced = rn.analyze(db, lead, "Seller countered at $305,000.", now=NOW)
    assert NET in priced.reply_text and hc.lint(priced.reply_text, max_words=90) == [] and priced.style == []
    nothing = rn.analyze(db, lead, "Who are you?", now=NOW)
    assert NET not in nothing.reply_text                                    # only priced answers carry it
    for text in (packet.email_body, priced.reply_text):
        _never_pays_the_agent(text)


def test_the_live_thread_and_a_chat_reply_carry_it_too(live, net, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "conversational_replies": True})
    lead = listed(db)
    db.commit()
    gm.send_custom_reply(db, lead.id, "We can do $290,000 cash, as-is.", price=290000, smtp_factory=FakeSMTP)
    body = FakeSMTP.sent[-1].get_body(preferencelist=("plain",)).get_content()
    assert NET in body and "investor buying as a principal" in body
    gm.send_custom_reply(db, lead.id, "Thanks, talk soon.", smtp_factory=FakeSMTP)
    assert NET not in FakeSMTP.sent[-1].get_body(preferencelist=("plain",)).get_content()


def test_the_loi_states_the_same_advantages_and_closing_window_in_every_state(db, operator, net):
    nj = listed(db)
    text = _text(contracts.build_loi(nj, 290000))
    assert "Within 21-30 days after attorney review, or on the Seller's preferred date" in text
    assert "no buyer-agent commission is requested from Seller" in text and "$0 inspection or repair credits" in text
    assert "On or before 30 days" not in text
    pa = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000,
                   **{**PHILLY, "street_address": "9 PA HARD ST"})
    add_contact(db, pa, contact_type="LISTING_AGENT", name="Pat Agent", email="pat@broker.test", company="Liberty")
    text = _text(contracts.build_loi(pa, 200000))
    assert "Within 21-30 days after the due-diligence period, or on the Seller's preferred date" in text
    assert "no buyer-agent commission" in text and "not assigned or sold to anyone for a fee" in text
    assert "and/or assigns" not in text                                     # PA stays a direct purchase
    ny = make_lead(db, sheriff_days=None, stale_listing=True, list_price=520000,
                   **{**YONKERS, "street_address": "9 NY HARD ST"})
    add_contact(db, ny, contact_type="LISTING_AGENT", name="Pat Agent", email="pat@broker.test", company="Hudson")
    text = _text(contracts.build_loi(ny, 410000))
    assert "Within 21-30 days after the contract of sale is signed, or on the Seller's preferred date" in text
    assert "formal contract of sale drafted by the Seller's attorney" in text and "no buyer-agent commission" in text


def test_off_in_the_shared_fixtures(db, operator):
    lead = listed(db)
    assert NET not in rn.analyze(db, lead, "Seller countered at $305,000.", now=NOW).reply_text
    assert "On or before 30 days after attorney review" in _text(contracts.build_loi(lead, 290000))


# -- 5. the below-floor ballpark ------------------------------------------------------------------------------------
def test_an_ask_first_house_gets_the_three_line_ballpark(db, operator, ballpark):
    lead = listed(db)
    a = rn.analyze(db, lead, "Yes it's still available. What's your number?", now=NOW)
    assert "Nearby renovated sales run about $500,000" in a.reply_text
    assert "less roughly $65,000 in updates and about $70,000 in taxes, carrying and closing costs" in a.reply_text
    assert "my as-is cash number around $297,000" in a.reply_text
    assert "Would the seller consider a written offer near that?" in a.reply_text
    assert a.kind != "touch2" and gm.reply_price(a) is None and lead.offer_amount is None
    assert hc.lint(a.reply_text) == []


def test_no_ballpark_without_sound_numbers_or_after_a_ceiling(db, operator, ballpark):
    lead = listed(db)
    assert rn.ballpark_numbers(db, lead) is not None
    lead.property.current_valuation.confidence_score = 45
    assert rn.ballpark_numbers(db, lead) is None
    lead.property.current_valuation.confidence_score = 80
    dl.record_ceiling(db, lead.id)
    assert rn.ballpark_numbers(db, lead) is None
    other = listed(db)
    other.property.current_valuation.verdict = "PASS"
    assert rn.ballpark_numbers(db, other) is None


def test_the_ballpark_goes_out_once_by_itself_with_no_loi(live, ballpark):
    db = live
    lead = listed(db)
    db.commit()
    row = _poll(db, lead, 87, "Yes, it's still available. What's your offer?")
    assert row.status == "auto_queued", row.note
    assert gm.send_due(now=T0 + timedelta(minutes=58), smtp_factory=FakeSMTP) == 1
    sent = FakeSMTP.sent[-1]
    body = sent.get_body(preferencelist=("plain",)).get_content()
    assert "my as-is cash number around $297,000" in body and not list(sent.iter_attachments())
    db.expire_all()
    assert lead.offer_amount is None and rn.ballpark_sent(db, lead.id)
    assert rn.ballpark_numbers(db, lead) is None                             # once per lead


def test_ballpark_is_off_in_the_shared_fixtures(db, operator, monkeypatch):
    monkeypatch.setitem(settings()["outreach"], "min_list_to_mao_75", 0.80)
    lead = listed(db)
    a = rn.analyze(db, lead, "Yes it's still available. What's your number?", now=NOW)
    assert "as-is cash number around" not in a.reply_text and "need to net" in a.reply_text


def test_the_accepted_offer_is_another_buyers_offer():
    """2026-11-17, 88 W Specimen Ave: 'The ACCEPTED offer is ABOVE ASKING' is someone else's deal, never our acceptance."""
    from engine import reply_negotiator as rn
    p = rn.parse_reply("The ACCEPTED offer is ABOVE ASKING AND STARTS WITH A 7.")
    assert "ACCEPT" not in p.intents and "UNDER_CONTRACT" in p.intents
    assert "ACCEPT" in rn.parse_reply("The seller accepted your offer, please send the contract").intents
