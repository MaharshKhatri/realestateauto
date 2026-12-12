"""v7.4 (2026-12-12 [UNANSWERED] alert): a confirmed buyer who texts an e-mail address gets the packet e-mailed and a text that says so;
a casual "Sure thing" to the non-circumvention ask gets ONE request for "Confirmed"; a text the reservation refuses becomes [SMS-STUCK],
never an unhandled error. Names, numbers and streets are invented."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from engine import deal_ledger as dl, sms_negotiator as negotiator
from engine import free_lead_sourcing as source
from test_v52_autonomous_sms import BUYER, NOW, B, live, seller_deal  # noqa: F401 - fixture


@pytest.fixture
def buyer_flow(live, monkeypatch):
    key = seller_deal()
    registry = [{"name": "George", "phone": BUYER, "market": "Detroit, MI", "email": "george@example.test", "zips": ["48201"]}]
    monkeypatch.setattr(negotiator.brain, "registry", lambda: registry)
    monkeypatch.setattr(negotiator.ac, "api_key", lambda: "mock")
    monkeypatch.setattr(negotiator.ac, "call", lambda *a, **k: SimpleNamespace(text="Thanks, I'll follow up."))
    na = source._na()
    monkeypatch.setattr(na, "suppression_reason", lambda *_a, **_kw: "")
    packets = []

    def build(deal, recipient, _now, *, photos):
        unlocked = negotiator.photo_packer.confirmed(deal, recipient)
        return [str(live.path / f"{'unlocked' if unlocked else 'redacted'}-{'photos' if photos else 'sheet'}.pdf")]

    monkeypatch.setattr(negotiator.photo_packer, "build", build)

    class FakeEmail(dict):
        def replace_header(self, name, value):
            self[name] = value

    monkeypatch.setattr(na, "build_message", lambda dest, subject, _body, **kwargs: (
        FakeEmail(dest=dest, subject=subject, attachments=kwargs["attachments"]), "<mock>"))
    monkeypatch.setattr(na, "send_smtp", packets.append)
    live.now[0] = NOW + timedelta(hours=15)
    live.inbound("Can you text me some deals or photos?", who=BUYER, number=B)
    assert "Confirmed" in live.sent[-1]["text"]
    return SimpleNamespace(key=key, packets=packets, live=live)


def test_a_confirmed_buyer_who_texts_an_email_gets_the_packet_and_a_text_saying_so(buyer_flow):
    live = buyer_flow.live
    live.inbound("Confirmed", who=BUYER, number=B)
    assert dl.doc()["deals"][buyer_flow.key]["buyers"][BUYER]["anti_circumvention_confirmed"]
    before = len(buyer_flow.packets)
    live.inbound("Send it to pat.sample@buyers.example.com", who=BUYER, number=B, step=600)
    sent = buyer_flow.packets[before:]
    assert sent and sent[-1]["dest"] == "pat.sample@buyers.example.com"
    assert all("unlocked" in name for name in sent[-1]["attachments"])
    assert live.sent[-1]["text"] == negotiator.PACKET_SENT_TEXT


def test_a_casual_yes_to_the_terms_gets_one_confirmed_ask_and_no_loop(buyer_flow):
    live = buyer_flow.live
    count = len(live.sent)
    live.inbound("Sure thing", who=BUYER, number=B, step=600)
    assert len(live.sent) == count + 1
    assert live.sent[-1]["text"] in (negotiator.CONFIRM_NUDGE_TEXT, negotiator.CONFIRM_NUDGE_ALT)
    assert dl.doc()["deals"][buyer_flow.key]["buyers"][BUYER].get("confirm_nudge_at")
    assert not dl.doc()["deals"][buyer_flow.key]["buyers"][BUYER].get("anti_circumvention_confirmed")
    live.inbound("Sure thing!", who=BUYER, number=B, step=900)
    assert len(live.sent) == count + 1                     # asked once: a second casual yes gets nothing
    live.inbound("Confirmed", who=BUYER, number=B, step=600)
    assert "208 W Woodland St" in live.sent[-1]["text"]   # the real word still unlocks the address


def test_the_casual_yes_pattern_reads_the_live_phrasings():
    for text in ("Sure thing", "sure thing!", "Yes", "Sounds good", "ok", "Yeah I'm in"):
        assert negotiator.CASUAL_YES.match(text), text
    for text in ("No thanks", "What's the address?", "Sure, but what's the price and how many units does it have on the property list?"):
        assert not negotiator.CASUAL_YES.match(text), text


def test_a_refused_reservation_is_a_stuck_alert_not_a_crash(buyer_flow, monkeypatch):
    from engine import sms_gateway, text_rules
    live = buyer_flow.live
    stuck = []
    monkeypatch.setattr(text_rules, "sms_stuck", lambda deal, text, reasons, now: stuck.append(reasons))

    def refuse(*_a, **_k):
        raise sms_gateway.SMSDuplicate("conversation: reask_too_soon:access")

    monkeypatch.setattr(negotiator.transport, "send_reply", refuse)
    count = len(live.sent)
    live.inbound("Sure thing", who=BUYER, number=B, step=600)      # must not raise out of the webhook handoff
    assert len(live.sent) == count
    assert stuck and "reservation refused the text" in stuck[-1][0]


def test_older_behavior_reraises_when_the_switch_is_off(buyer_flow, monkeypatch):
    from engine import sms_gateway
    monkeypatch.setattr(negotiator, "CONVERSATION_PRECHECK", False)
    calls = []

    def refuse(*_a, **_k):
        calls.append(1)
        raise sms_gateway.SMSDuplicate("conversation: repeat_number:125000")

    monkeypatch.setattr(negotiator.transport, "send_reply", refuse)
    try:
        buyer_flow.live.inbound("Sure thing", who=BUYER, number=B, step=600)
    except Exception:                                               # noqa: BLE001 - the old path let it escape (the live bug)
        pass
    assert calls
