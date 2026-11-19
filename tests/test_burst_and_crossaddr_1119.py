"""2026-11-19 production bugs: (1) a burst of texts made one [njw-hold] e-mail each, (2) an agent answering from a different
address than the one we wrote to lost the human-only hold, (3) a recipient-side 5.7.0 (Mimecast) / 5.1.1 bounce.

Everything uses invented streets, names and addresses. Gmail is never contacted: a fake IMAP connection serves the
messages and a fake SMTP records what would go out."""
from __future__ import annotations

from datetime import datetime, timedelta
from email import policy
from email.message import EmailMessage

import pytest

from db.models import Contact, FirmReply, InboundReply, Interaction, SwarmState
from engine import agent_outreach as ao
from engine import ceo_audit
from engine import cold_guard
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from engine import gv_bridge as gv
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import T0, FakeIMAP, live, mail, opener  # noqa: F401 - pytest fixture
from tests.test_master_fixes import warm_hold  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import listed

NOW = datetime(2026, 11, 19, 10, 0)
RELAY = "15551112222.17325550199.Zz9@txt.voice.google.com"


@pytest.fixture()
def alerts(monkeypatch):
    """Every e-mail the desk would send to the operator's own inbox: [(subject, text)]."""
    out: list[tuple[str, str]] = []
    monkeypatch.setattr(ceo_audit, "mail", lambda text, now, smtp_factory=None, subject=None: out.append((subject, text)) or True)
    return out


def _firm_replies(db, email, texts, start=NOW):
    t = fo.upsert_target(db, kind="flipper", stream="s1", email=email, phone="(732) 555-0199")
    for i, text in enumerate(texts):
        db.add(FirmReply(message_id=f"<gv:{email}:{i}>", target_id=t.id, stream="s1", from_email=email,
                         subject="text message", received_at=start + timedelta(minutes=i), body_text=text,
                         intent="question", status="new"))
    db.commit()
    return t


# -- 1. burst coalescing ---------------------------------------------------------------------------------------------
def test_a_burst_of_texts_from_one_contact_is_one_hold_email_in_order(db, alerts):
    _firm_replies(db, "buyer@partner.example", [f"text number {i}" for i in range(1, 13)])
    dl.lock(db, email="buyer@partner.example")
    db.commit()
    stats = dl.send_alerts_stats(db, NOW, FakeSMTP)
    assert stats == {"sent": 1, "coalesced": 11}
    assert len(alerts) == 1 and alerts[0][0].startswith("[njw-hold] ") and "12 replies" in alerts[0][0]
    body = alerts[0][1]
    positions = [body.index(f"text number {i}") for i in range(1, 13)]
    assert positions == sorted(positions)                                           # oldest first
    assert "Nov 19 10:00 AM" in body and "Nov 19 10:11 AM" in body                  # with their times
    assert dl.send_alerts(db, NOW + timedelta(minutes=1), FakeSMTP) == 0            # announced once


def test_a_burst_inside_the_window_waits_and_a_later_burst_after_it_is_a_new_email(db, alerts):
    _firm_replies(db, "buyer@partner.example", ["first one", "second one"])
    dl.lock(db, email="buyer@partner.example")
    db.commit()
    assert dl.send_alerts(db, NOW, FakeSMTP) == 1
    # 10 minutes later two more texts: inside the 30-minute window they are kept, not mailed one by one
    for i, text in enumerate(["third one", "fourth one"]):
        db.add(FirmReply(message_id=f"<gv:late:{i}>", target_id=db.query(FirmReply).first().target_id, stream="s1",
                         from_email="buyer@partner.example", subject="text message",
                         received_at=NOW + timedelta(minutes=10 + i), body_text=text, intent="question", status="new"))
    db.commit()
    assert dl.send_alerts(db, NOW + timedelta(minutes=12), FakeSMTP) == 0 and len(alerts) == 1
    assert dl.send_alerts(db, NOW + timedelta(minutes=29), FakeSMTP) == 0
    # the window has passed: the two held texts leave together as the next e-mail
    assert dl.send_alerts_stats(db, NOW + timedelta(minutes=31), FakeSMTP) == {"sent": 1, "coalesced": 1}
    assert len(alerts) == 2 and "third one" in alerts[1][1] and "fourth one" in alerts[1][1] and "first one" not in alerts[1][1]
    assert dl.send_alerts(db, NOW + timedelta(minutes=32), FakeSMTP) == 0


def test_two_contacts_are_two_emails(db, alerts):
    _firm_replies(db, "a@partner.example", ["from a 1", "from a 2"])
    _firm_replies(db, "b@partner.example", ["from b 1"], start=NOW + timedelta(minutes=5))
    dl.lock(db, email="a@partner.example")
    dl.lock(db, email="b@partner.example")
    db.commit()
    assert dl.send_alerts_stats(db, NOW, FakeSMTP) == {"sent": 2, "coalesced": 1}
    assert {a[0].split("]")[1].split(":")[0].strip() for a in alerts} == {"a@partner.example", "b@partner.example"}


def _held_replies(db, lead, texts, addr="pat@broker.test"):
    for i, text in enumerate(texts):
        db.add(InboundReply(message_id=f"<held-{lead.id}-{i}@broker.test>", lead_id=lead.id, from_email=addr,
                            received_at=NOW + timedelta(minutes=i), body_text=text, status="needs_approval",
                            headline=f"read {i}", note="live negotiation", analysis_json={"reply_text": f"draft {i}"}))
    db.commit()


def test_a_burst_of_agent_replies_on_one_deal_is_one_card_with_the_last_draft(live, alerts):
    db = live
    lead = listed(db)
    dl.lock(db, lead_id=lead.id)
    _held_replies(db, lead, ["seller wants 400", "or maybe 390", "call me"])
    stats = dl.send_alerts_stats(db, NOW, FakeSMTP)
    assert stats == {"sent": 1, "coalesced": 2} and len(alerts) == 1 and "3 replies" in alerts[0][0]
    body = alerts[0][1]
    assert body.index("seller wants 400") < body.index("or maybe 390") < body.index("call me")
    assert "draft 2" in body and "draft 0" not in body and "NOT sent" in body        # the draft for the LAST one
    assert db.query(InboundReply).filter(InboundReply.status == "needs_approval").count() == 3   # nothing was sent or closed


def test_the_burst_path_never_writes_to_the_counterparty(live, alerts):
    db = live
    lead = listed(db)
    dl.lock(db, lead_id=lead.id)
    _held_replies(db, lead, ["one", "two"])
    FakeSMTP.sent = []
    dl.send_alerts(db, NOW, FakeSMTP)
    assert FakeSMTP.sent == []                                  # the (patched) operator card is the only mail, no SMTP


def test_gv_drafts_for_a_burst_are_one_sms_card_with_every_text(live, alerts):
    db = live
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="c@partner.example", phone="(732) 555-0199")
    for i, text in enumerate(["is it still there?", "hello?", "walk it thursday?"]):
        gv._store(t, gv.GVMessage(peer10="7325550199", peer_e164="+17325550199", relay_address=RELAY, body=text,
                                  date=NOW + timedelta(minutes=i), subject="SMS", message_id=f"<m{i}@voice>"))
    db.commit()
    r = gv.queue_or_send_gv_reply(db, t, "Thursday works.", now=NOW, smtp_factory=FakeSMTP, auto_send=False)
    assert r["status"] == "draft" and r["coalesced"] == "sent" and len(alerts) == 1
    assert alerts[0][0].startswith("[njw-sms] draft") and "3 texts" in alerts[0][0]
    assert alerts[0][1].index("is it still there?") < alerts[0][1].index("hello?") < alerts[0][1].index("walk it thursday?")
    assert "Thursday works." in alerts[0][1]
    # a second draft 5 minutes later: inside the window, so no second e-mail; it leaves with the next flush
    r2 = gv.queue_or_send_gv_reply(db, t, "See you then.", now=NOW + timedelta(minutes=5), smtp_factory=FakeSMTP,
                                   auto_send=False)
    assert r2["coalesced"] == "deferred" and len(alerts) == 1
    dl.flush_coalesced(db, NOW + timedelta(minutes=40), FakeSMTP)
    assert len(alerts) == 2 and "See you then." in alerts[1][1] and "hello?" not in alerts[1][1]


def test_a_burst_of_jv_agreement_holds_for_one_partner_and_house_is_one_alert(live, monkeypatch):
    import engine.cloud_desk as cd
    from db.models import FirmOutbox
    db = live
    lead = listed(db)
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="p@partner.example")
    for i in range(3):
        db.add(FirmOutbox(key=f"jvdoc:<gv:{i}>", stream="s1", priority=1, kind="reply", to_email=t.email, subject="Re: walk",
                          body="Attached is the JV agreement.", target_id=t.id, lead_id=lead.id, status="held",
                          reason="partner_deal_match: waits for the operator's release"))
    db.commit()
    sent: list[tuple[str, str]] = []
    monkeypatch.setenv("SMTP_USER", "jordan@example.test")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "p")
    monkeypatch.setattr(cd, "_send_self_files", lambda u, p, subject, text, files, smtp: sent.append((subject, text)))
    assert fo.send_match_alerts(db, NOW, FakeSMTP) == 1
    assert len(sent) == 1 and all(f"#{r.id}" in sent[0][1] for r in db.query(FirmOutbox).all())
    assert fo.send_match_alerts(db, NOW + timedelta(minutes=1), FakeSMTP) == 0          # all three are alerted
    db.add(FirmOutbox(key="jvdoc:<gv:9>", stream="s1", priority=1, kind="reply", to_email=t.email, subject="Re: walk",
                      body="Attached.", target_id=t.id, lead_id=lead.id, status="held", reason="partner_deal_match"))
    db.commit()
    assert fo.send_match_alerts(db, NOW + timedelta(minutes=10), FakeSMTP) == 0 and len(sent) == 1   # inside the window
    assert fo.send_match_alerts(db, NOW + timedelta(minutes=31), FakeSMTP) == 1 and len(sent) == 2   # a later burst


# -- 2. the agent answers from another address ------------------------------------------------------------------------
AOL = "patty.agent1@aol.com"


def _warm(db, lead):
    lead.offer_amount = 300000          # our written offer is on record: a live negotiation, nothing goes out by itself
    db.commit()


def _poll_one(db, raw, uid, minutes=45):
    fake = FakeIMAP({uid: raw})
    gm.set_imap_factory(lambda: fake)
    r = gm.poll_gmail_replies(now=T0 + timedelta(minutes=minutes), smtp_factory=FakeSMTP)
    db.expire_all()
    return r, fake


def _downloaded(fake):
    return [f[0] for f in fake.fetches if "HEADER.FIELDS" not in f[1]]


def test_a_reply_from_another_address_in_our_thread_matches_by_thread_and_the_warm_hold_applies(live, alerts, warm_hold):
    db = live
    lead = listed(db)
    first = opener(db, lead)
    _warm(db, lead)
    raw = mail(71, "Seller countered at 410 firm.", frm="Pat Agent <patty.agent1@aol.com>",
               subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    r, _ = _poll_one(db, raw, 71)
    row = db.query(InboundReply).one()
    assert r["matched"] == 1 and row.lead_id == lead.id and row.match_method == "thread" and row.from_email == AOL
    assert row.status == "needs_approval" and "live negotiation" in row.note
    assert dl.send_alerts(db, T0, FakeSMTP) == 1 and len(alerts) == 1 and alerts[0][0].startswith("[njw-hold] ")
    assert db.get(Contact, row.contact_id).email == "pat@broker.test"              # the card's address is untouched


def test_no_thread_headers_but_our_subject_and_the_agents_name_match_waits_for_approval(live, alerts, warm_hold):
    db = live
    lead = listed(db)
    first = opener(db, lead)
    inter = db.query(Interaction).filter_by(lead_id=lead.id, outcome="AGENT_OPENER_SENT").one()
    inter.notes = "Quick question on the listing"                                    # a subject with no street in it
    _warm(db, lead)
    raw = mail(72, "Seller countered at 410 firm.", frm='"Pat Agent" <patty.agent1@aol.com>',
               subject="Re: Quick question on the listing")
    r, fake = _poll_one(db, raw, 72)
    row = db.query(InboundReply).one()
    assert r["matched"] == 1 and row.lead_id == lead.id and row.match_method == "subject_name"
    assert row.status == "needs_approval"                                          # a name match never auto-answers
    assert row.analysis_json["reply_to_address"] == AOL
    assert dl.send_alerts(db, T0, FakeSMTP) == 1 and len(alerts) == 1


def test_the_signature_name_matches_when_the_display_name_is_only_the_address(live):
    db = live
    lead = listed(db)
    opener(db, lead)
    db.query(Interaction).filter_by(lead_id=lead.id, outcome="AGENT_OPENER_SENT").one().notes = "Quick question on the listing"
    db.commit()
    raw = mail(73, "Yes it is available.\n\nThanks,\nPat", frm="patty.agent1@aol.com", subject="Re: Quick question on the listing")
    r, fake = _poll_one(db, raw, 73)
    row = db.query(InboundReply).one()
    assert row.match_method == "subject_name" and row.status == "needs_approval" and _downloaded(fake) == ["73"]


def test_a_different_person_or_no_match_at_all_is_ignored_and_never_downloaded(live):
    db = live
    lead = listed(db)
    opener(db, lead)
    db.query(Interaction).filter_by(lead_id=lead.id, outcome="AGENT_OPENER_SENT").one().notes = "Quick question on the listing"
    db.commit()
    other = mail(74, "Yes available", frm='"Chris Stranger" <chris@other.test>', subject="Re: Quick question on the listing")
    unrelated = mail(75, "Hello", frm='"Pat Agent" <patty.agent1@aol.com>', subject="Re: Lunch on Friday")
    fake = FakeIMAP({74: other, 75: unrelated})
    gm.set_imap_factory(lambda: fake)
    r = gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    assert r["checked"] == 2 and r["matched"] == 0 and _downloaded(fake) == []
    assert db.query(InboundReply).count() == 0


def test_a_subject_match_with_the_wrong_signature_is_not_stored(live):
    db = live
    lead = listed(db)
    opener(db, lead)
    db.query(Interaction).filter_by(lead_id=lead.id, outcome="AGENT_OPENER_SENT").one().notes = "Quick question on the listing"
    db.commit()
    raw = mail(76, "Yes it is available.\n\nThanks,\nChris", frm="chris.realtor@aol.com", subject="Re: Quick question on the listing")
    r, _ = _poll_one(db, raw, 76)
    assert r["matched"] == 0 and db.query(InboundReply).count() == 0


def test_approving_a_cross_address_reply_answers_the_address_that_wrote(live):
    db = live
    lead = listed(db)
    first = opener(db, lead)
    _warm(db, lead)
    raw = mail(77, "Seller will take 410, firm. Send me your best.", frm="Pat Agent <patty.agent1@aol.com>",
               subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    _poll_one(db, raw, 77)
    row = db.query(InboundReply).one()
    FakeSMTP.sent = []
    gm.approve(db, row.id, body=(row.analysis_json.get("reply_text") or "Understood, thank you."),
               now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)
    assert FakeSMTP.sent and FakeSMTP.sent[-1]["To"] == AOL
    assert db.get(Contact, row.contact_id).email == "pat@broker.test"              # never saved by itself


def test_a_lock_on_the_agents_card_address_holds_an_answer_from_her_other_address(live, alerts):
    db = live
    lead = listed(db)
    first = opener(db, lead)
    dl.lock(db, email="pat@broker.test")                      # an address lock only: the deal itself is not locked
    db.commit()
    assert not dl.locked(db, lead_id=lead.id, email=AOL)
    raw = mail(78, "Yes, still available. What's your offer?", frm="Pat Agent <patty.agent1@aol.com>",
               subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    _poll_one(db, raw, 78)
    row = db.query(InboundReply).one()
    assert row.status == "needs_approval" and row.note.startswith("human-only deal")      # never an auto Touch 2
    assert dl.send_alerts(db, T0, FakeSMTP) == 1 and len(alerts) == 1


def test_approve_answers_the_recorded_reply_to_address(live):
    db = live
    lead = listed(db)
    first = opener(db, lead)
    _warm(db, lead)
    raw = mail(79, "Seller will take 410, firm.", frm="Pat Agent <patty.agent1@aol.com>",
               subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    _poll_one(db, raw, 79)
    row = db.query(InboundReply).one()
    row.from_email = "someone.else@broker.test"                # whatever the display address says, the recorded one wins
    db.commit()
    FakeSMTP.sent = []
    gm.approve(db, row.id, body=(row.analysis_json.get("reply_text") or "Understood, thank you."),
               now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)
    assert FakeSMTP.sent[-1]["To"] == AOL


# -- 3. recipient-side bounces: Mimecast 5.7.0, 5.1.1, 5.1.10, 5.4.1 -------------------------------------------------------
GOOGLE_FOOTER = "\n\nLearn more here: https://support.google.com/mail/?p=NoSuchUser\n"
MIMECAST = "550 5.7.0 Envelope blocked - User Block"


def _dsn(uid: int, recipient: str, diag: str, status: str, ours: str, *, final: bool = True) -> bytes:
    m = EmailMessage()
    m["From"], m["Subject"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification (Failure)"
    m["Message-ID"], m["Date"] = f"<dsn-{uid}@google.test>", format_datetime_utc(T0 + timedelta(minutes=46))
    final_line = f"Final-Recipient: rfc822; {recipient}\n" if final else ""
    m.set_content(f"Your message wasn't delivered to {recipient} because the remote server refused it.\n"
                  f"The response was: {diag}{GOOGLE_FOOTER}\n{final_line}Action: failed\nStatus: {status}\n"
                  f"Diagnostic-Code: smtp; {diag}\n\nMessage-ID: {ours}\nTo: {recipient}")
    return m.as_bytes(policy=policy.SMTP)


def format_datetime_utc(d):
    from email.utils import format_datetime
    return format_datetime(d)


def _bounce(db, raw, uid=1):
    gm.set_imap_factory(lambda: FakeIMAP({uid: raw}, uidvalidity=90 + uid))
    r = gm.poll_gmail_replies(now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)
    db.expire_all()
    return r


@pytest.mark.parametrize("status, diag", [("5.7.0", MIMECAST), ("5.1.1", "550 5.1.1 User unknown"),
                                          ("5.1.10", "550 5.1.10 RESOLVER.ADR.RecipientNotFound; Recipient not found"),
                                          ("5.4.1", "550 5.4.1 Recipient address rejected: Access denied")])
def test_recipient_rejected_bounces_are_hard_and_never_google_blocks(status, diag):
    flat = f"Your message wasn't delivered.\nThe response was: {diag}{GOOGLE_FOOTER}\nStatus: {status}\nDiagnostic-Code: smtp; {diag}"
    assert cold_guard.google_own_block(flat) is False and cold_guard.google_block_code(flat) is None
    assert cold_guard.block_code(flat) is None
    assert gm.soft_bounce(flat) is False                          # a hard bounce: counts toward the pause
    from core import mail as cmail
    assert cmail.hard_bounce_text(diag) is True                    # (the SMTP-time classifier agrees)
    parsed = gm.parse_message(_dsn(1, "pat@broker.test", diag, status, "<ours-1@example.test>"), 1)
    assert parsed.bounce and parsed.block_code is None and parsed.block_strong is False and parsed.soft_bounce is False
    assert parsed.bounced_addresses == ["pat@broker.test"]


def test_google_own_block_wording_still_pauses_and_is_a_block_code():
    own = ("550 5.7.1 Our system has detected that this message is likely unsolicited mail. To reduce the amount of spam "
           "sent to Gmail, this message has been blocked. https://support.google.com/mail/?p=UnsolicitedMessageError")
    assert cold_guard.google_own_block(own) and cold_guard.google_block_code(own) == "5.7.1"
    from core import mail as cmail
    assert cmail.hard_bounce_text(own) is False                    # never an "invalid address"


def test_a_mimecast_5_7_0_bounce_marks_the_agents_address_dead_without_pausing_cold_mail(live):
    db = live
    lead = listed(db)
    ours = opener(db, lead)["Message-ID"]
    r = _bounce(db, _dsn(1, "pat@broker.test", MIMECAST, "5.7.0", ours))
    assert r["bounce"] == 1
    c = db.query(Contact).filter_by(lead_id=lead.id, contact_type="LISTING_AGENT").one()
    assert c.email is None and "bounced" in c.notes and c.phone
    assert "pat@broker.test" in ao.bounced_emails(db)
    assert cold_guard.paused(db, T0) is None                       # no Gmail block, no global pause
    assert db.get(SwarmState, cold_guard.PAUSE_KEY) is None
    assert cold_guard.bounces_since(db, datetime(2020, 1, 1)) == ["pat@broker.test"]      # counted once
    with pytest.raises(RuntimeError, match="bounced before"):
        ao.deliver(ao.build_packet(listed(db), session=db, generate_loi=False), session=db, smtp_factory=FakeSMTP)


def test_a_bounce_for_an_address_that_is_on_no_card_still_marks_it_undeliverable(live):
    db = live
    lead = listed(db)
    ours = opener(db, lead)["Message-ID"]
    # the bounce names an address no listing-agent card carries (a partner's mailbox, an alternate address) and a
    # Message-ID that isn't ours: nothing on file to drop, but the address must never be written to again
    _bounce(db, _dsn(2, "ghost@example.test", MIMECAST, "5.7.0", "<unknown-1@example.test>"))
    assert "ghost@example.test" in ao.bounced_emails(db)
    assert cold_guard.paused(db, T0) is None and cold_guard.bounces_since(db, datetime(2020, 1, 1)) == ["ghost@example.test"]
    assert fo.stop_reason(db, "ghost@example.test") == "bounced before"


def test_a_5_1_1_bounce_without_a_final_recipient_line_still_finds_the_address(live):
    db = live
    ours = opener(db, listed(db))["Message-ID"]
    _bounce(db, _dsn(3, "nobody@example.test", "550 5.1.1 User unknown", "5.1.1", "<unknown-2@example.test>", final=False))
    assert "nobody@example.test" in ao.bounced_emails(db)


def test_a_bounce_on_a_firm_target_closes_it_and_the_outbox_refuses_it(live):
    db = live
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="buyer@mimecast.example")
    db.commit()
    _bounce(db, _dsn(4, "buyer@mimecast.example", MIMECAST, "5.7.0", "<unknown-3@example.test>"))
    t = db.get(type(t), t.id)
    assert t.stage == "LOST" and fo.stop_reason(db, "buyer@mimecast.example") == "bounced before"
    assert cold_guard.bounces_since(db, datetime(2020, 1, 1)) == ["buyer@mimecast.example"]   # once, not twice


def test_the_pool_charges_a_recipient_5_7_0_as_a_hard_bounce_and_never_a_block_code(live, monkeypatch):
    from engine import sender_pool
    db = live
    ours = opener(db, listed(db))["Message-ID"]
    calls = []
    monkeypatch.setattr(sender_pool, "pool_active", lambda *a, **k: True)
    monkeypatch.setattr(sender_pool, "record_bounce", lambda session, key, **kw: calls.append((key, kw)))
    _bounce(db, _dsn(5, "pat@broker.test", MIMECAST, "5.7.0", ours))
    assert calls and all(kw["hard"] is True and kw["block_code"] is None for _, kw in calls)


def test_the_five_bounce_pause_still_counts_a_hard_bounce_once(live):
    from datetime import timezone
    db = live
    for i in range(4):
        ao.record_bounce(db, f"old{i}@example.test")
    ao.record_bounce(db, "pat@broker.test")
    ao.record_bounce(db, "pat@broker.test")                          # the same address twice is still one bounce
    assert len(cold_guard.bounces_since(db, datetime(2020, 1, 1))) == 5


def test_a_bounce_naming_another_address_than_the_card_counts_once(live):
    db = live
    lead = listed(db)
    ours = opener(db, lead)["Message-ID"]
    _bounce(db, _dsn(6, "patty.agent1@aol.com", MIMECAST, "5.7.0", ours))          # our thread, but the alternate address
    assert {"patty.agent1@aol.com", "pat@broker.test"} <= ao.bounced_emails(db)
    assert cold_guard.bounces_since(db, datetime(2020, 1, 1)) == ["patty.agent1@aol.com"]
