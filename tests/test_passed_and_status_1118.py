"""2026-11-18 scan & harden: a buyer or agent who passed (a flag, LOST, or their own reply) is excluded from the outbox, memos
and blasts; a dead address (550 5.1.1) is kept off every list; a listing the operator flagged pending / removed is not
pitched to partners, mailed cold or re-valued until it is confirmed live."""
from __future__ import annotations

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmReply
from engine import agent_outreach as ao
from engine import cloud_desk as cd
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import partner_blast as pb
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE_ET
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import _world
from tests.test_partner_waterfall import _our_offer

KEY = "k" * 32
PASS_TEXT = "I have already been in it. I am going to pass."


def _note(items):
    return cd.apply_note(cd.seal_note(items, cd.public_hex(KEY)), KEY)


# -- passed partners ----------------------------------------------------------------------------------------------------
def test_a_pass_is_read_from_a_flag_a_stage_or_their_own_reply(live):
    db = live
    flagged = fo.upsert_target(db, kind="investor_agent", stream="s1", email="a@x.example", data={"passed_1102": "2026-11-18"})
    said = fo.upsert_target(db, kind="investor_agent", stream="s1", email="b@x.example")
    db.add(FirmReply(message_id="<b1@x>", target_id=said.id, from_email="b@x.example", body_text=PASS_TEXT))
    fine = fo.upsert_target(db, kind="investor_agent", stream="s1", email="c@x.example")
    db.add(FirmReply(message_id="<c1@x>", target_id=fine.id, from_email="c@x.example",
                     body_text="I'll pass this along to my buyer, send the address."))
    db.flush()
    assert fo.passed(db, flagged) and fo.passed(db, said) and fo.passed(db, fine) is None
    assert fo.passed(db, said, flags_only=True) is None                       # the operator's own answers still go
    cleared = fo.upsert_target(db, kind="investor_agent", stream="s1", email="a@x.example", data={"passed": 0})
    assert fo.passed(db, cleared) is not None                                 # passed_1102 still set; clear it by key
    fo.upsert_target(db, kind="investor_agent", stream="s1", email="a@x.example", data={"passed_1102": ""})
    assert fo.passed(db, db.get(type(flagged), flagged.id)) is None


def test_the_outbox_and_the_memo_skip_a_partner_who_passed(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", data={"nda_signed": 1})
    db.add(FirmReply(message_id="<j1@x>", target_id=t.id, from_email="josh@sack.example", body_text=PASS_TEXT))
    db.add(FirmOutbox(key="memo:<j1@x>", stream="s1", priority=PRIORITY_REPLY, kind="reply", to_email=t.email,
                      subject="Re: x", body="the numbers", target_id=t.id, status="queued"))
    db.commit()
    FakeSMTP.sent = []
    fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False)
    db.expire_all()
    row = db.query(FirmOutbox).filter_by(key="memo:<j1@x>").one()
    assert FakeSMTP.sent == [] and row.status == "skipped" and "pass" in row.reason
    assert fo.queue_memo(db, db.get(type(t), t.id), "<j1@x>", t.email, "Re: x", force=True) is False


def test_the_operators_own_answer_to_a_text_pass_still_goes(live):
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example")
    db.add(FirmReply(message_id="<j2@x>", target_id=t.id, from_email="josh@sack.example", body_text=PASS_TEXT))
    db.flush()
    assert fo.stop_reason(db, t.email, t, human=True) is None and fo.stop_reason(db, t.email, t)


def test_a_blast_never_picks_a_passed_partner(live):
    db = live
    _world(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", county="Monmouth")
    db.add(FirmReply(message_id="<j3@x>", target_id=t.id, from_email="josh@sack.example", body_text=PASS_TEXT))
    flagged = fo.upsert_target(db, kind="flipper", stream="s1", email="flag@x.example", county="Monmouth",
                               data={"passed": 1})
    db.flush()
    from engine.gmail_autopilot import now_eastern
    emails, _domains, _offices = pb.blocked(db, "Monmouth", now_eastern(), 3, "k")
    assert "josh@sack.example" in emails and flagged.email in emails


def test_i_will_pass_it_along_is_not_a_no():
    assert fo.classify("I'll pass this along to my partner") != "not_interested"
    assert fo.classify("I am going to pass.") == "not_interested" and fo.classify("I'll pass, thanks") == "not_interested"


# -- dead addresses ---------------------------------------------------------------------------------------------------------
def test_a_dead_address_is_recorded_and_never_re_queued(live):
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="margaret.panaro@foxroach.com")
    db.add(FirmOutbox(key="partner:k:margaret", stream="s1", priority=PRIORITY_PITCH, kind="partner_note",
                      to_email=t.email, subject="x", body="y", target_id=t.id, status="queued"))
    db.commit()
    assert _note([{"dead_email": ["Margaret.Panaro@foxroach.com"]}])["note_done"] == 1
    db.expire_all()
    assert "margaret.panaro@foxroach.com" in ao.bounced_emails(db)
    assert fo.stop_reason(db, "margaret.panaro@foxroach.com") == "bounced before"
    assert db.query(FirmOutbox).filter_by(key="partner:k:margaret").one().status == "skipped"


# -- listing status flags ------------------------------------------------------------------------------------------------------
def test_a_flagged_listing_is_not_pitched_mailed_cold_or_re_valued(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "economics_gate": True})
    _world(db)
    ld = _our_offer(db)
    db.commit()
    monkeypatch.setattr(pb, "deal_economics", lambda lead, email=None: {"profit": 80_000, "roi": 0.19, "basis": 485_900,
                                                                        "all_in": 640_000, "rehab": 95_000, "arv": 817_000})
    assert pb.auto_spec(ld, "pof") is not None
    out = _note([{"lead": ld.id, "status_check": {"status": "pending", "since": "2026-11-14"}}])
    assert out["note_done"] == 1
    db.expire_all()
    flag = dl.status_check(db, ld.id)
    assert flag["status"] == "pending" and flag["since"] == "2026-11-14"
    assert pb.auto_spec(db.get(type(ld), ld.id), "pof") is None
    packet = type("P", (), {"lead_id": ld.id, "agent_email": "agent@broker.example"})()
    monkeypatch.setattr(ao, "smtp_ready", lambda: (True, ""))
    with pytest.raises(RuntimeError, match="flagged pending"):
        ao.deliver(packet, session=db)
    assert _note([{"lead": ld.id, "status_check": False}])["note_done"] == 1
    db.expire_all()
    assert dl.status_check(db, ld.id) is None
