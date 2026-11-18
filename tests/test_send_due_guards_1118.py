"""2026-11-18 sprint: a row already queued to a role inbox (sales@ / info@) or a retired brokerage domain
(@coldwellbankermoves.com / @cbmoves.com) never drains from the outbox; the retired domain is never rewritten to a guessed
address; "I am going to pass" is a no; a thread the operator started by hand gets no automatic answer; a deal's partner
fee is the one quoted to that partner, else the deal's default for new partners."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.config import settings
from db.models import FirmOutbox
from engine import cold_guard
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE_ET
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture


@pytest.mark.parametrize("addr", ["sales@newagainhouses.com", "info@brokerage.com", "contact@x.com",
                                  "twanita.bragg@coldwellbankermoves.com", "jane@cbmoves.com"])
def test_role_inboxes_and_retired_domains_are_risky(addr):
    assert cold_guard.risky_address(addr)


def test_a_retired_domain_is_never_rewritten_to_a_guess():
    assert "current address" in cold_guard.risky_address("twanita.bragg@coldwellbankermoves.com")
    assert cold_guard.risky_address("twanita.bragg@cbrealty.com") is None      # a real address there is fine


def test_send_due_skips_pre_queued_role_inbox_and_retired_domain_rows(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    for i, to in enumerate(("sales@newagainhouses.com", "info@shorebuyers.example",
                            "twanita.bragg@coldwellbankermoves.com")):
        t = fo.upsert_target(db, kind="flipper", stream="s1", email=to)
        db.add(FirmOutbox(key=f"partner:pre:{i}", stream="s1", priority=PRIORITY_PITCH, kind="partner_note",
                          to_email=to, subject="As-is in Monmouth", body="Hi, a note.", target_id=t.id,
                          status="queued"))
    db.commit()
    FakeSMTP.sent = []
    fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=10)
    db.expire_all()
    rows = db.query(FirmOutbox).filter(FirmOutbox.key.like("partner:pre:%")).all()
    assert FakeSMTP.sent == [] and all(r.status == "skipped" and r.reason.startswith("role_or_dead") for r in rows)


def test_a_reply_in_a_thread_from_a_role_inbox_still_goes(live, monkeypatch):
    db = live
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="info@shorebuyers.example")
    db.add(FirmOutbox(key="reply:x", stream="s1", priority=PRIORITY_REPLY, kind="reply", to_email=t.email,
                      subject="Re: x", body="Answer.", target_id=t.id, status="queued"))
    db.commit()
    FakeSMTP.sent = []
    fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False)
    assert len(FakeSMTP.sent) == 1


def test_going_to_pass_is_a_no():
    assert fo.classify("I have already been in it. I am going to pass.") == "not_interested"
    assert fo.classify("I'll pass, thanks") == "not_interested"


def test_a_hand_started_thread_gets_no_automatic_answer(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "waterfall_memo": True})
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="will@scotthomes.example",
                         data={"human_thread": 1})
    db.add(FirmOutbox(key="manual:will", stream="s1", priority=PRIORITY_PITCH, kind="partner_note",
                      to_email=t.email, subject="(sent by hand)", body="x", target_id=t.id, status="sent"))
    db.commit()
    mail = SimpleNamespace(message_id="<w1@x>", subject="Re: deals", from_email=t.email, in_reply_to=None,
                           references=[], received=None,
                           text="Please send the details. I agree not to contact the listing agent or seller directly "
                                "without Maharsh.")
    r = fo.handle_reply(db, mail, t.id)
    db.commit()
    assert r.status == "new" and not db.query(FirmOutbox).filter(FirmOutbox.status == "queued").count()


def test_a_quoted_partner_keeps_their_fee_and_new_partners_see_the_default(db):
    dl.set_partner_fees(db, 7, default=20_000, locked={"Will@WescottHomes.net": 10_000})
    db.flush()
    assert dl.locked_fee(db, 7, "will@wescotthomes.net") == 10_000
    assert dl.locked_fee(db, 7, "new@buyer.example") == 20_000 and dl.locked_fee(db, 7) == 20_000
