"""Deal locks (2026-11-14): 1534 Asbury Ave's "Not interested ... client not interested in assignment of contract" got the
same $511,800 ceiling e-mail and PDF it had received two days earlier, assignment line and all."""
from __future__ import annotations

from datetime import timedelta

from db.models import FirmOutbox, FirmReply, InboundReply
from engine import contracts
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import T0, FakeIMAP, live, mail, opener  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import listed


def _poll(db, lead, uid, text):
    first = opener(db, lead)
    reply = mail(uid, text, subject=f"Re: {first['Subject']}", in_reply_to=first["Message-ID"])
    gm.set_imap_factory(lambda: FakeIMAP({uid: reply}))
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    db.expire_all()
    return db.query(InboundReply).filter_by(lead_id=lead.id).one()


def test_a_no_after_our_written_ceiling_is_parked_with_no_reply(live):
    db = live
    lead = listed(db)
    lead.offer_amount = 511800
    db.commit()
    row = _poll(db, lead, 61, "Not interested. Thank you for your time and wish you the best in your home search.")
    sent_before = len(FakeSMTP.sent)                                    # (the opener went out inside _poll)
    assert row.status == "dismissed" and row.note.startswith("parked:") and "$511,800" in row.note
    assert gm.auto_approve(now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)["sent"] == []
    assert len(FakeSMTP.sent) == sent_before                           # nothing went out


def test_no_assignment_locks_the_deal_and_a_held_reply_is_announced_not_sent(live, monkeypatch):
    db = live
    lead = listed(db)
    db.commit()
    row = _poll(db, lead, 62, "Not interested. Also client not interested in assignment of contract.")
    assert "NO_ASSIGNMENT" in (row.intents_json or [])
    assert dl.no_assignment(db, lead.id) and dl.human_only(db, lead_id=lead.id)
    assert row.status == "needs_approval" and row.note.startswith("human-only deal")
    assert gm.auto_approve(now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)["sent"] == []
    monkeypatch.setenv("SMTP_USER", "jordan@example.test")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "p")
    alerts = []
    import engine.cloud_desk as cd
    monkeypatch.setattr(cd, "_send_self_files", lambda *a, **k: alerts.append((a[2], a[3])))
    assert dl.send_alerts(db, T0, FakeSMTP) == 1 and alerts[0][0].startswith("[njw-hold] ")
    assert "client not interested in assignment" in alerts[0][1]
    assert dl.send_alerts(db, T0, FakeSMTP) == 0                      # announced once


def test_a_locked_lead_holds_a_plain_still_available_too(live):
    db = live
    lead = listed(db)
    db.commit()
    first = opener(db, lead)                    # the opener went out before the operator locked the deal
    dl.lock(db, lead_id=lead.id)
    db.commit()
    reply = mail(63, "Yes, it's still available. What's your offer?", subject=f"Re: {first['Subject']}",
                 in_reply_to=first["Message-ID"])
    gm.set_imap_factory(lambda: FakeIMAP({63: reply}))
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    db.expire_all()
    row = db.query(InboundReply).filter_by(lead_id=lead.id).one()
    assert row.status == "needs_approval" and "human-only" in row.note
    assert gm.send_due(now=T0 + timedelta(minutes=58), smtp_factory=FakeSMTP) == 0


def test_a_direct_buyer_is_named_on_the_loi_and_the_offer_is_not_assignable(live):
    db = live
    lead = listed(db)
    dl.set_direct_buyer(db, lead.id, "Sample Shore Partners LLC")
    db.commit()
    doc = contracts.build_loi(lead, 500000)
    flat = " ".join(str(b) for b in doc.blocks)
    assert "From: Sample Shore Partners LLC" in flat and "not assignable" in flat and "and/or assigns" not in flat
    line = dl.disclosure(db, lead.id, "Jordan Operator")
    assert "Sample Shore Partners LLC" in line and "not assignable" in line and "may assign" not in line
    assert dl.human_only(db, lead_id=lead.id)                          # a direct deal is human-only too


def test_a_human_only_address_gets_only_the_operators_own_answers(live):
    from engine.streams.base import Outbound
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="partner@shore.example", name="Pat Partner")
    db.add(FirmReply(message_id="<p1@shore>", target_id=t.id, stream="s1", from_email=t.email,
                     subject="Re: Two as-is houses", status="new", intent="interested"))
    db.commit()
    dl.lock(db, email=t.email)
    auto = fo.enqueue(db, Outbound(stream="s1", key="ncask:x", to=t.email, subject="Re: x", body="Both are in town.",
                                   kind="reply", target_id=t.id, commercial=False), T0)
    assert auto.status == "blocked" and "human-only" in auto.reason
    rid = db.query(FirmReply).one().id
    mine = fo.answer_reply(db, rid, "Great speaking with you; the lease packages follow.", now=T0)
    assert mine.status == "queued"
    assert db.query(FirmOutbox).filter_by(status="queued").count() == 1
