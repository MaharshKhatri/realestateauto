"""2026-11-18 final polish: an e-mail handle is never a greeting name, a proof-of-funds ask on an offer already on the
table is never answered with a facts question, a note's partner blast obeys the tabled / $45K / 15% gate, and a queued
teaser in the old "co-buy ... profit split" copy is rewritten before it goes."""
from __future__ import annotations

from datetime import datetime

import pytest

from core.config import settings
from db.models import FirmOutbox
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from engine import human_copy as hc
from engine import partner_blast as pb
from engine import reply_negotiator as rn
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture

NOW = datetime(2026, 11, 18, 14, 45)


# -- 2.2 ------------------------------------------------------------------------------------------------------------
def test_an_email_handle_display_name_greets_by_the_stored_first_name(db):
    lead = listed(db)
    card = lead.contacts[0]
    card.name, card.email = "Stacy Stefani", "stacystefanirealtor@gmail.com"
    db.flush()
    who = gm.writer_contact(lead, "stacystefanirealtor@gmail.com", "Stacystefanirealtor", card=card, text="")
    assert f"Hi {hc.first_name(who.name)}," == "Hi Stacy,"


@pytest.mark.parametrize("name, email, handle", [
    ("Stacystefanirealtor", "stacystefanirealtor@gmail.com", True), ("Sellswithjane", "x@y.com", True),
    ("Kathy", "kathy.sample@broker.com", False), ("Stacy Stefani", "stacystefanirealtor@gmail.com", False),
])
def test_handle_like(name, email, handle):
    assert hc.handle_like(name, email) is handle


# -- 2.3 ------------------------------------------------------------------------------------------------------------
def test_a_pof_ask_on_an_offer_on_the_table_never_asks_for_facts(db, operator):  # noqa: F811
    lead = listed(db)
    lead.offer_amount = 475900
    db.flush()
    an = rn.analyze(db, lead, "Please send proof of funds. Ty", now=NOW)
    assert "square footage" not in an.reply_text and "put a number in writing" not in an.reply_text
    assert "$475,900 cash offer stands" in an.reply_text and an.headline.startswith("PROOF OF FUNDS FOR THE OFFER")


# -- 2.4 ------------------------------------------------------------------------------------------------------------
def test_a_note_blast_about_a_tabled_deal_is_refused(db, monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "economics_gate": True})
    lead = listed(db)
    dl.mark_tabled(db, lead, seller_floor=810000, reason="seller floor")
    db.flush()
    spec = {"county": "Essex", "subject": "As-is single-family", "buyer_body": "Hi.", "lead_id": lead.id}
    with pytest.raises(ValueError, match="tabled"):
        pb.queue(db, spec)
    dl.untable(db, lead.id)
    monkeypatch.setattr(pb, "deal_economics", lambda ld: {"profit": 30000, "roi": 0.10, "basis": 1})
    with pytest.raises(ValueError, match="45,000"):
        pb.queue(db, spec)


# -- 1.3 ------------------------------------------------------------------------------------------------------------
def test_old_teaser_copy_is_rewritten_before_it_goes(db):
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="esm@group.example")
    db.add(FirmOutbox(key="partner:old:esm@group.example", stream="s1", priority=fo.PRIORITY_PITCH, kind="partner_note",
                      to_email="esm@group.example", subject="As-is in Mercer", target_id=t.id, status="queued",
                      body="Hi, I have an as-is house in Mercer County. Would you co-buy with me, funding the deposit "
                           "for a profit split on the resale?"))
    db.flush()
    assert fo.rewrite_queued(db) == 1
    body = db.query(FirmOutbox).one().body
    assert "co-buy" not in body and "profit split" not in body
    assert "100% of the renovation and resale upside" in body and body.startswith("Hi, I have an as-is house")
