"""engine/contact_guard.py: the one gate every automated contact passes (2026-11-18)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core.config import settings
from db.models import FirmOutbox
from engine import agent_outreach as ao
from engine import contact_guard as cg
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import _world
from tests.test_partner_waterfall import _our_offer

ET = ZoneInfo("America/New_York")
OPEN = datetime(2026, 11, 19, 10, 0, tzinfo=ET)            # a Thursday, inside the window
NIGHT = datetime(2026, 11, 18, 19, 45, tzinfo=ET)          # 7:45 PM: the hour the old rules still sent at


@pytest.fixture(autouse=True)
def quiet_on(monkeypatch):
    monkeypatch.setitem(settings(), "contact_guard", {**settings()["contact_guard"], "quiet_hours": True})


def _t(db, email="p@x.example", **data):
    return fo.upsert_target(db, kind="flipper", stream="s1", email=email, phone="(732) 555-0100", data=data or None)


def test_quiet_hours_hold_cold_sends_and_every_text_until_8_35(live):
    db = live
    t = _t(db)
    d = cg.can_contact(db, t, None, "email", NIGHT)
    assert not d.ok and d.retry_at == datetime(2026, 11, 19, 8, 35) and "quiet hours" in d.reason
    assert cg.can_contact(db, t, None, "email", OPEN).ok
    assert cg.can_contact(db, t, None, "email", NIGHT, is_reply=True).ok            # an e-mail ANSWER keeps 8-8
    assert not cg.can_contact(db, t, None, "sms", NIGHT, is_reply=True).ok          # a text never goes at night
    assert cg.can_contact(db, t, None, "email", datetime(2026, 11, 19, 8, 29, tzinfo=ET)).retry_at is not None
    assert cg.can_contact(db, t, None, "email", datetime(2026, 11, 19, 18, 31, tzinfo=ET)).retry_at is not None


def test_a_daytime_only_contact_gets_nothing_before_9_or_after_5(live):
    db = live
    t = _t(db, daytime_only=True)
    assert not cg.can_contact(db, t, None, "email", datetime(2026, 11, 19, 8, 45, tzinfo=ET)).ok
    assert cg.can_contact(db, t, None, "email", datetime(2026, 11, 19, 8, 45, tzinfo=ET)).retry_at.hour == 9
    assert cg.can_contact(db, t, None, "email", datetime(2026, 11, 19, 12, 0, tzinfo=ET)).ok
    assert not cg.can_contact(db, t, None, "email", datetime(2026, 11, 19, 17, 30, tzinfo=ET)).ok


def test_a_signed_contract_only_buyer_waits_for_an_executed_contract(live):
    db = live
    _world(db)
    ld = _our_offer(db)
    t = _t(db, buyer_stage_pref="signed_contract_only")
    assert "signed contract" in cg.can_contact(db, t, ld, "email", OPEN).reason
    ld.status_stage = "UNDER_CONTRACT"
    db.flush()
    assert cg.can_contact(db, t, ld, "email", OPEN).ok
    assert cg.can_contact(db, _t(db, "d@x.example"), ld, "email", OPEN).ok          # the default tier hears about it


def test_it_folds_in_passes_dead_addresses_holds_and_the_operator_override(live):
    db = live
    _world(db)
    ld = _our_offer(db)
    other = _t(db, "other@x.example", passed_leads={str(ld.id): "2026-11-18"})
    assert cg.can_contact(db, other, ld, "email", OPEN).reason == "passed on this deal"
    assert cg.can_contact(db, other, None, "email", OPEN).ok                      # not the next house
    ao.record_bounce(db, "dead@x.example", sent=False)
    assert "dead address" in cg.can_contact(db, _t(db, "dead@x.example"), None, "email", OPEN).reason
    assert "cold e-mail" in cg.can_contact(db, _t(db, "stale@x.example", do_not_cold_email=1), None, "email", OPEN).reason
    assert "by hand" in cg.can_contact(db, _t(db, "hand@x.example", human_thread=1), None, "email", OPEN).reason
    dl.lock(db, lead_id=ld.id)
    assert cg.can_contact(db, _t(db, "w@x.example"), ld, "email", OPEN).reason == "human-only deal"
    hand = db.query(type(other)).filter_by(email="hand@x.example").one()
    assert cg.can_contact(db, hand, ld, "email", NIGHT, human=True).ok            # the operator's own send
    assert not cg.can_contact(db, other, ld, "email", OPEN, human=True).ok        # but never past a flagged pass


def test_a_domain_with_no_mail_server_is_quarantined_not_bounced(live):
    db = live
    calls = []

    def resolver(email):
        calls.append(email)
        return "the domain doesn't exist" if email.endswith("giordano-homes.test.invalid") else None
    t = _t(db, "tracey@giordano-homes.test.invalid")
    d = cg.can_contact(db, t, None, "email", OPEN, resolver=resolver)
    assert not d.ok and "dead domain" in d.reason
    other = _t(db, "someone@giordano-homes.test.invalid")                     # a second address at the same domain
    d2 = cg.can_contact(db, other, None, "email", OPEN, resolver=lambda e: None)
    assert not d2.ok and "quarantined" in d2.reason and len(calls) == 1       # no second lookup, no Gmail bounce
    assert cg.can_contact(db, _t(db, "ok@fine.test.invalid"), None, "email", OPEN, resolver=lambda e: None).ok


def test_send_due_holds_a_cold_note_at_night_without_looping_and_sends_it_in_the_window(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    t = _t(db, "late@x.example")
    db.add(FirmOutbox(key="partner:q:late", stream="s1", priority=PRIORITY_PITCH, kind="partner_note", to_email=t.email,
                      subject="x", body="y", target_id=t.id, status="queued"))
    db.add(FirmOutbox(key="reply:q:late", stream="s1", priority=PRIORITY_REPLY, kind="reply", to_email=t.email,
                      subject="Re: x", body="Answer.", target_id=t.id, status="queued"))
    db.commit()
    FakeSMTP.sent = []
    r = fo.send_due(now=NIGHT, smtp_factory=FakeSMTP, pace=False, limit=5)
    db.expire_all()
    st = {x.key: x.status for x in db.query(FirmOutbox)}
    assert st["partner:q:late"] == "queued" and st["reply:q:late"] == "sent" and r["sent"] == 1   # held, not dropped
    fo.send_due(now=OPEN, smtp_factory=FakeSMTP, pace=False, limit=5)
    db.expire_all()
    assert db.query(FirmOutbox).filter_by(key="partner:q:late").one().status == "sent"
