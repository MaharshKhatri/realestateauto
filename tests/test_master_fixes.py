"""The 2026-11-14 master fixes: no personal-schedule words, one ceiling per house, live negotiations held for the
operator, the polite close when the seller is firm at the ask, the 75% floor on a first written number, and replies in
a live thread that read like a person (no Offer Summary / Details block, no opt-out line)."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from core.config import settings
from db.models import FirmReply, InboundReply
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from engine import offer_math as om
from engine import quant_pricing as qp
from engine import reply_negotiator as rn
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import T0, FakeIMAP, live, mail, opener  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture

NOW = datetime(2026, 10, 20, 9, 0)


@pytest.fixture()
def conversational(monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "conversational_replies": True})


@pytest.fixture()
def warm_hold(monkeypatch):
    monkeypatch.setitem(settings(), "deal_locks", {**(settings().get("deal_locks") or {}), "warm_human_only": True})


@pytest.fixture()
def polite(monkeypatch):
    monkeypatch.setitem(qp.costs(), "negotiation", {**(qp.costs().get("negotiation") or {}), "polite_close_at_ask": True})


@pytest.fixture()
def floor(monkeypatch):
    monkeypatch.setitem(settings(), "firm", {**(settings().get("firm") or {}), "min_offer_to_ask": 0.75})


def _poll(db, lead, uid, text):
    first = opener(db, lead)
    reply = mail(uid, text, subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    gm.set_imap_factory(lambda: FakeIMAP({uid: reply}))
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    db.expire_all()
    return db.query(InboundReply).filter_by(lead_id=lead.id).one()


# -- FIX 1: never "class" / "exam" in a business e-mail ---------------------------------------------------------------
def test_personal_schedule_words_are_caught_but_a_property_class_is_not():
    from engine import human_copy as hc
    assert hc.personal_words("I'm in classes most of the day") == "classes"
    assert hc.personal_words("Subject", "after my exam I'll call") == "exam"
    assert hc.personal_words("a class 4 property", "first-class service", "the classic colonial") is None
    for words in (rn.analyze.__doc__ or "",):
        assert "in classes" not in words


def test_deliver_refuses_a_class_line_and_the_negotiator_never_writes_one(live):
    db = live
    lead = listed(db)
    db.commit()
    with pytest.raises(gm.ApprovalError, match="personal-schedule"):
        gm.send_custom_reply(db, lead.id, "Sorry, I'm in class until 3, I'll call after.", smtp_factory=FakeSMTP)
    assert FakeSMTP.sent == []
    a = rn.analyze(db, lead, "Please call me to discuss.", now=NOW)
    assert "tied up in meetings and property reviews" in a.reply_text and "class" not in a.reply_text.lower()


def test_firm_answers_and_queued_rows_never_carry_a_class_line(live):
    from engine.streams.base import Outbound
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="pat@shore.example", name="Pat Partner")
    db.add(FirmReply(message_id="<c1@shore>", target_id=t.id, stream="s1", from_email=t.email,
                     subject="Re: Two as-is houses", status="new", intent="question"))
    db.commit()
    rid = db.query(FirmReply).one().id
    with pytest.raises(fo.AddressBlocked, match="personal-schedule"):
        fo.answer_reply(db, rid, "I'm between classes today; I'll call tonight.", now=T0)
    row = fo.enqueue(db, Outbound(stream="s1", key="x:1", to=t.email, subject="Re: x", body="After my exam I'll send it.",
                                  kind="reply", target_id=t.id, commercial=False,
                                  priority=fo.PRIORITY_REPLY), T0)
    db.commit()
    assert row.status == "queued"
    fo.send_due(now=T0.replace(hour=11), smtp_factory=FakeSMTP, pace=False)
    db.expire_all()
    assert db.get(type(row), row.id).status == "blocked" and "personal-schedule" in db.get(type(row), row.id).reason


# -- FIX 3 Rule C: one ceiling per house --------------------------------------------------------------------------------
def test_the_ceiling_goes_out_once_per_house(live):
    db = live
    lead = listed(db)
    db.commit()
    gm.send_custom_reply(db, lead.id, "My best and final is $290,000 cash, as-is.", price=290000, smtp_factory=FakeSMTP)
    db.commit()
    assert dl.ceiling_sent(db, lead.id) and len(FakeSMTP.sent) == 1
    with pytest.raises(gm.ApprovalError, match="already went out once"):
        gm.send_custom_reply(db, lead.id, "Just to repeat, my ceiling is $290,000.", smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == 1
    gm.send_custom_reply(db, lead.id, "Thanks, talk soon.", smtp_factory=FakeSMTP)    # anything else still goes
    assert len(FakeSMTP.sent) == 2


# -- FIX 3 Rule A: a live negotiation is never answered by itself -------------------------------------------------------
def test_a_reply_on_a_lead_with_an_offer_waits_for_the_operator(live, warm_hold):
    db = live
    lead = listed(db)
    lead.offer_amount = 292000
    db.commit()
    row = _poll(db, lead, 71, "Seller can do 330,000 if you can close in 30 days.")
    assert row.status == "needs_approval" and row.note.startswith("live negotiation")
    assert dl.human_only(db, lead_id=lead.id) and not dl.locked(db, lead_id=lead.id)
    assert gm.auto_approve(now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)["sent"] == []


def test_warm_reads_the_stage_and_logged_offers_on_a_lead_with_no_offer_amount(db, warm_hold):
    """2026-11-14 6:04 PM: warm() read lead.stage (the field is status_stage) and crashed a desk run on a lead with no
    offer on record."""
    from db.models import Interaction
    lead = listed(db)
    assert not dl.warm(db, lead.id) and not dl.human_only(db, lead_id=lead.id)
    lead.status_stage = "NEGOTIATING"
    db.flush()
    assert dl.warm(db, lead.id)
    lead.status_stage = "CONTACTED"
    db.add(Interaction(lead_id=lead.id, channel="email_smtp", outcome="OFFER_SENT_TO_AGENT", notes="offer"))
    db.flush()
    assert dl.warm(db, lead.id) and dl.human_only(db, lead_id=lead.id)


def test_a_plain_no_after_our_offer_is_still_parked_silently(live, warm_hold):
    db = live
    lead = listed(db)
    lead.offer_amount = 297000
    db.commit()
    row = _poll(db, lead, 72, "Not interested. Thank you for your time.")
    assert row.status == "dismissed" and row.note.startswith("parked:")


# -- FIX 4: firm at the ask, or our number already in writing: the polite close ----------------------------------------
def test_firm_at_ask_gets_the_polite_close_with_no_number(db, operator, polite):
    lead = listed(db)
    a = rn.analyze(db, lead, "Seller wants 380k firm.", now=NOW)
    assert a.verdict == "RED" and a.headline.startswith("FIRM AT $380,000")
    assert "Understood, thank you for letting me know!" in a.reply_text
    assert "My as-is cash numbers don't reach $380,000 right now" in a.reply_text and "$297,000" not in a.reply_text
    assert "of work" not in a.reply_text and "taxes" not in a.reply_text


def test_a_no_after_our_written_number_never_repeats_the_ceiling(db, operator, polite):
    lead = listed(db)
    lead.offer_amount = 285_000
    a = rn.analyze(db, lead, "Not interested, too low.", now=NOW)
    assert a.verdict == "RED" and "$297,000" not in a.reply_text and "$285,000" not in a.reply_text
    assert "don't reach $380,000" in a.reply_text and "please keep me in mind" in a.reply_text


# -- FIX 5: the 75% floor -----------------------------------------------------------------------------------------------
def test_floor_blocks_a_first_number_under_75_pct_unless_the_seller_is_distressed(db, floor):
    lead = listed(db)
    assert om.floor_block(db, lead, 292000, ask=380000) is None              # 77%
    low = om.floor_block(db, lead, 292000, ask=420000)                       # 70%
    assert low and "ask what the seller needs to net" in low
    assert om.floor_block(db, lead, 292000, ask=420000, seller_net=350000) is None   # their own lower number is the base
    from db.models import DistressSignal
    db.add(DistressSignal(property_id=lead.property_id, signal_type="ESTATE_OWNER", source="test", source_ref="e1",
                          active=True))
    db.flush()
    db.expire(lead.property)
    assert om.floor_block(db, lead, 292000, ask=420000) is None


def test_note_price_refuses_a_number_under_the_floor(db, operator, monkeypatch):
    lead = listed(db)
    monkeypatch.setitem(settings(), "firm", {**(settings().get("firm") or {}), "min_offer_to_ask": 0.80})
    try:
        price = om.note_price(db, lead, "firm")
    except ValueError as exc:
        assert "floor 80%" in str(exc) or "no number" in str(exc) or "living area" in str(exc)
    else:
        pytest.fail(f"a {price:,.0f} first number under 80% of the $380,000 ask went out")


# -- FIX 2: a live thread reads like a person ---------------------------------------------------------------------------
def test_negotiator_answers_in_a_live_thread_carry_no_form_blocks(db, operator, conversational):
    lead = listed(db)
    priced = rn.analyze(db, lead, "Seller countered at $305,000.", now=NOW)
    for text in (priced.reply_text,):
        assert "--- Offer Summary ---" not in text and "--- Details ---" not in text
        assert '"no more"' not in text and "PO Box 10" not in text and "and/or assigns" not in text
    assert "best and final is $297,000" in priced.reply_text
    assert "investor buying as a principal" in priced.reply_text and "named before attorney review ends" in priced.reply_text
    nothing = rn.analyze(db, lead, "Not interested.", now=NOW)
    assert "--- Details ---" not in nothing.reply_text and '"no more"' not in nothing.reply_text
    from engine import human_copy as hc
    assert hc.lint(priced.reply_text, max_words=90) == []


def test_a_direct_buyer_keeps_its_not_assignable_line_in_a_live_thread(db, operator, conversational):
    lead = listed(db)
    dl.set_direct_buyer(db, lead.id, "Sample Shore Partners LLC")
    a = rn.analyze(db, lead, "Seller countered at $305,000.", now=NOW)
    assert "Sample Shore Partners LLC" in a.reply_text and "not assignable" in a.reply_text
    assert "may include my investment partner" not in a.reply_text


def test_operator_reply_in_a_live_thread_is_signed_with_no_opt_out(live, conversational):
    db = live
    lead = listed(db)
    db.commit()
    gm.send_custom_reply(db, lead.id, "Thanks Pat, that helps. I'll look again tonight.", smtp_factory=FakeSMTP)
    body = FakeSMTP.sent[-1].get_content()
    assert "Thanks," in body and '"no more"' not in body and "Mail:" not in body
    gm.send_custom_reply(db, lead.id, "I can do $292,000 cash, as-is.", price=292000, smtp_factory=FakeSMTP)
    body = FakeSMTP.sent[-1].get_body(preferencelist=("plain",)).get_content()
    assert "investor buying as a principal" in body and '"no more"' not in body



def test_email_first_week_never_invites_a_call(db, operator, monkeypatch):
    """Operator 2026-11-15: the cell can't call or text this week. Until outreach.email_only_until no copy invites a
    call: the partner's agreement ask and the answer to "call me" stay on e-mail."""
    from datetime import date
    from engine import human_copy as hc
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "email_only_until": "2026-11-22"})
    assert hc.email_only(date(2026, 11, 22)) and not hc.email_only(date(2026, 11, 23))
    monkeypatch.setattr(hc, "email_only", lambda today=None: True)
    assert "call" not in fo.NC_ASK_EMAIL.lower() and "by email" in fo.NC_ASK_EMAIL
    an = rn.analyze(db, listed(db), "Please call me to discuss.", now=NOW)
    assert "fastest on email this week" in an.reply_text and "where does the seller need to be" in an.reply_text
    assert "or text" not in an.reply_text and "give you a call" not in an.reply_text
    assert hc.busy_line() == hc.EMAIL_ONLY_LINE
    monkeypatch.setattr(hc, "email_only", lambda today=None: False)
    assert "e-mail or text is the fastest" in rn.analyze(db, listed(db), "Please call me to discuss.", now=NOW).reply_text


def test_email_first_week_drops_the_phone_from_signatures(db, operator, monkeypatch):
    """Operator 2026-11-16: an agent dialed the number under our signature and it didn't work. During an email-first
    week no signature prints the phone (the operator's details keep it for scripts and documents)."""
    from engine import human_copy as hc
    op = hc.operator()
    assert op["phone"]
    monkeypatch.setattr(hc, "email_only", lambda today=None: True)
    assert hc.sig_phone(op) == "" and op["phone"] not in "\n".join(hc.signature_lines(op))
    assert op["phone"] not in hc.compose("s", "Hi,", ["One line."]).text
    monkeypatch.setattr(hc, "email_only", lambda today=None: False)
    assert op["phone"] in hc.signature_lines(op)


def test_a_bare_will_do_sign_off_waits_quietly():
    """949 US Hwy (2026-11-16): "I will Thank You! Have a great Day!" and Stacy's "Will do" are nothing to answer: a
    wait with no day named, so no hold and no e-mail; anything with a number or a question is read as before."""
    for text in ("I will Thank You! Have a great Day!\nDonna Fera\nRealtor", "Will do\nStacy Stefani",
                 "Will do. Thanks!", "Ok, I will. Have a good weekend!"):
        assert rn.wait_promise(text, NOW) is not None, text
    for text in ("I will present it at 450k", "I will. Is it cash?", "I will send the lease", "Thank you!"):
        assert rn.wait_promise(text, NOW) is None, text


def test_forward_attachments_saves_only_the_files(tmp_path, monkeypatch):
    """A sealed note's "attach_from": the inbound message's PDFs are found by Gmail id (X-GM-MSGID, read-only) and
    saved for the answer; the body text is not kept."""
    from email.message import EmailMessage
    from engine import gmail_autopilot as gm
    msg = EmailMessage()
    msg["From"], msg["Subject"] = "agent@example.com", "lease"
    msg.set_content("Here is the info that you have requested.")
    msg.add_attachment(b"%PDF-1.4 lease", maintype="application", subtype="pdf", filename="lease 2024.pdf")
    msg.add_attachment(b"%PDF-1.4 ledger", maintype="application", subtype="pdf", filename="payments.pdf")
    blob, calls = msg.as_bytes(), []

    class FakeImap:
        def login(self, u, p): return "OK", [b""]
        def list(self): return "OK", [b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"']
        def select(self, box, readonly=False):
            calls.append(("select", box, readonly)); return "OK", [b"1"]
        def response(self, what): return "OK", [b"7"]
        def uid(self, cmd, *args):
            calls.append((cmd, args))
            if cmd == "SEARCH":
                return "OK", [b"42"]
            return "OK", [(b"1 (UID 42 BODY[] {%d}" % len(blob), blob), b")"]
        def close(self): pass
        def logout(self): pass

    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    monkeypatch.setattr(gm, "credentials", lambda: ("me@example.com", "abcdabcdabcdabcd"))
    gm.set_imap_factory(lambda: FakeImap())
    try:
        files = gm.forward_attachments("1a1e4ee7561d0dec", tmp_path)
    finally:
        gm.set_imap_factory(None)
    assert sorted(p.name for p in files) == ["lease 2024.pdf", "payments.pdf"]
    assert ("select", '"[Gmail]/All Mail"', True) in calls
    assert ("SEARCH", (None, "X-GM-MSGID", str(int("1a1e4ee7561d0dec", 16)))) in calls
    assert all("BODY.PEEK" in str(c[1]) for c in calls if c[0] == "FETCH")
    with pytest.raises(gm.GmailError):
        gm.forward_attachments("not-an-id", tmp_path)
