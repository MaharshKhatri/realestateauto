"""v5.7 item 4: every inbound text reaches the operator with our answer, and the hourly [DESK-DIGEST] groups every inbound by deal."""
from __future__ import annotations

import sqlite3
from datetime import timedelta

from engine import deal_ledger as dl, desk_digest, sms_negotiator as neg
from test_v52_autonomous_sms import NOW, SELLER, live, seller_deal  # noqa: F401 - fixture


def test_an_inbound_text_is_mailed_with_our_answer(live, monkeypatch):
    mails = []
    monkeypatch.setattr(neg.desk_alerts, "emit", lambda kind, entity, body, **kw: mails.append((kind, entity, body)))
    seller_deal()
    live.inbound("It is vacant, roof is 10 years old.")
    sms = [m for m in mails if m[0] == "SMS-REPLY"]
    assert len(sms) == 1
    kind, entity, body = sms[0]
    assert entity.startswith("208 W Woodland St")
    assert "It is vacant, roof is 10 years old." in body
    assert ("We answered:\n" + live.sent[-1]["text"]) in body if live.sent else "Nothing was sent back" in body


def test_stop_texts_are_never_mailed(live, monkeypatch):
    mails = []
    monkeypatch.setattr(neg.desk_alerts, "emit", lambda kind, *a, **kw: mails.append(kind))
    seller_deal()
    live.inbound("STOP")
    assert "SMS-REPLY" not in mails


def test_inbound_bodies_are_kept_beside_our_replies(live):
    seller_deal()
    live.inbound("Is it vacant?")
    con = sqlite3.connect(live.path / "sms_compliance.db")
    rows = con.execute("SELECT direction, body FROM sms_history WHERE phone=?", (SELLER,)).fetchall()
    assert ("in", "Is it vacant?") in rows


def test_the_digest_groups_inbound_by_deal_and_is_silent_when_nothing_came(live, monkeypatch):
    mails = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: mails.append((kind, body)))
    assert desk_digest.run(NOW)["desk_digest"] == 0 and mails == []
    seller_deal()
    live.inbound("Roof is 20 years old.")
    later = live.now[0] + timedelta(minutes=61)
    result = desk_digest.run(later)
    assert result["desk_digest"] == 1 and result["sms_in"] >= 1
    digests = [b for k, b in mails if k == "DESK-DIGEST"]
    assert len(digests) == 1
    assert "208 W Woodland St" in digests[0] and "Roof is 20 years old." in digests[0]
    assert desk_digest.run(later + timedelta(minutes=5))["desk_digest"] == 0          # not again inside the hour


def test_digest_says_waiting_for_an_unsent_email():
    deal = {"id": "d1", "street": "1 Example St", "stage": "INQUIRY", "observed": {"m1": NOW.isoformat()},
            "actions": {"a": {"kind": "reply", "status": "held", "updated": NOW.isoformat(), "body": "Thanks."}}}
    import engine.deal_ledger as ledger
    orig = ledger.doc
    try:
        ledger.doc = lambda: {"deals": {"d1": deal}}
        body, counts = desk_digest.build(NOW, NOW - timedelta(minutes=5))
    finally:
        ledger.doc = orig
    assert "Waiting to e-mail (reply)" in body and counts["answered"] == 0
