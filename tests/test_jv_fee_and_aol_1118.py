"""2026-11-18: the held JV agreement prints the fee the partner was quoted (a $10,000-locked partner's PDF said $495,900 /
$20,000, the new-buyer default); AOL mailboxes get no cold e-mail (replies from them still go); a soft DNS failure marks an
address dead without counting toward the cold-mail pause."""
from __future__ import annotations

import base64
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from core.config import settings
from db.models import FirmOutbox
from engine import agent_outreach as ao
from engine import cloud_desk as cd
from engine import cold_guard
from engine import contracts
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE_ET
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import SAT, _world
from tests.test_partner_waterfall import _our_offer

KEY = "k" * 32


@pytest.fixture()
def live_fees(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "dynamic_fee": True})


def _pdf_text(row: FirmOutbox) -> str:
    att = row.attachments_json[0]
    path = Path("/tmp") / f"jv-test-{row.id}.pdf"
    path.write_bytes(base64.b64decode(att["b64"]))
    return " ".join(" ".join((p.extract_text() or "") for p in PdfReader(str(path)).pages).split())


def test_the_held_jv_agreement_prints_the_fee_that_partner_was_quoted(live, live_fees):
    db = live
    _world(db)
    ld = _our_offer(db)                                            # contract price $475,900
    early = fo.upsert_target(db, kind="flipper", stream="s1", email="will@early.example", name="Will Early",
                             data={"nda_signed": 1, "pitched_leads": [ld.id]})
    late = fo.upsert_target(db, kind="flipper", stream="s1", email="new@late.example", name="Nora Late",
                            data={"nda_signed": 1, "pitched_leads": [ld.id]})
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"will@early.example": 10_000})
    db.commit()
    rows = {}
    for t in (early, late):
        mail = SimpleNamespace(message_id=f"<walk-{t.id}@p>", subject="Re: deals", from_email=t.email,
                               text="I'd like to walk it Thursday.", in_reply_to=None, references=[], received=SAT)
        r = fo.handle_reply(db, mail, t.id, SAT)
        assert r.intent == "partner_deal_match"
        rows[t.email] = db.query(FirmOutbox).filter(FirmOutbox.key == f"jvdoc:<walk-{t.id}@p>").one()
    db.commit()
    locked_text, default_text = _pdf_text(rows["will@early.example"]), _pdf_text(rows["new@late.example"])
    assert "$485,900" in locked_text and "$10,000" in locked_text and "$495,900" not in locked_text
    assert "$495,900" in default_text and "$20,000" in default_text and "$485,900" not in default_text
    assert "$485,900" in rows["will@early.example"].body and "$495,900" in rows["new@late.example"].body


@pytest.mark.parametrize("addr", ["glenkellyrealestate@aol.com", "fsimo30550@aol.com", "x@mail.aol.com"])
def test_aol_gets_no_cold_mail(addr):
    assert cold_guard.risky_address(addr)


def test_a_reply_from_an_aol_address_is_still_answered(live):
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="agent@aol.com")
    db.add(FirmOutbox(key="reply:aol", stream="s1", priority=PRIORITY_REPLY, kind="reply", to_email=t.email,
                      subject="Re: x", body="Answer.", target_id=t.id, status="queued"))
    db.add(FirmOutbox(key="partner:cold:aol", stream="s1", priority=PRIORITY_PITCH, kind="partner_note", to_email=t.email,
                      subject="x", body="y", target_id=t.id, status="queued"))
    db.commit()
    FakeSMTP.sent = []
    fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=5)
    db.expire_all()
    status = {r.key: r.status for r in db.query(FirmOutbox)}
    assert status["reply:aol"] == "sent" and status["partner:cold:aol"] == "skipped"


def test_a_soft_dead_address_is_kept_off_every_list_without_counting_toward_the_pause(live, monkeypatch):
    db = live
    counted = []
    monkeypatch.setattr(cold_guard, "log_bounce", lambda s, a: counted.append(a))
    out = cd.apply_note(cd.seal_note([{"dead_email": ["nnamdi@infinitihomesllc.com"], "soft": True},
                                      {"dead_email": ["hard@dead.example"]}], cd.public_hex(KEY)), KEY)
    assert out["note_done"] == 2
    db.expire_all()
    assert {"nnamdi@infinitihomesllc.com", "hard@dead.example"} <= set(ao.bounced_emails(db))
    assert counted == ["hard@dead.example"]
