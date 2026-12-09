"""v6.2 step 3a: never the same text to one number twice in 24 h, never two unprompted texts to one number in 24 h. Invented numbers only."""
from __future__ import annotations

from datetime import timedelta

import pytest

from test_sms_gateway import FROM, NOW, TO, FakeProvider, config_for, permitted_contact

from engine.sms_gateway import InboundMessage, SMSDuplicate, SMSGateway


def _gw(tmp_path, provider=None):
    gw = SMSGateway(config_for(tmp_path, recipient_daily_cap=10), primary=provider or FakeProvider(), clock=lambda: NOW)
    gw.ledger.upsert_contact(permitted_contact(), now=NOW)
    return gw


def _send(gw, body, key, at):
    return gw.send_sms(contact=permitted_contact(), body=body, idempotency_key=key, now=at)


def test_the_same_body_twice_in_24_hours_is_refused_even_after_a_reply(tmp_path):
    gw = _gw(tmp_path)
    assert _send(gw, "Is the house on Example Ave still available?", "k1", NOW).status == "sent"
    gw.receive_inbound(InboundMessage(provider="telnyx", event_id="in1", message_id="in1", from_phone=TO, to_phone=FROM, text="Yes it is",
                                      received_at=NOW + timedelta(minutes=5)), now=NOW + timedelta(minutes=5))
    with pytest.raises(SMSDuplicate, match="same text"):
        _send(gw, "Is the house on  example ave still available?", "k2", NOW + timedelta(minutes=10))
    # a different answer after their reply goes
    assert _send(gw, "Great, what would the seller need to net?", "k3", NOW + timedelta(minutes=11)).status == "sent"


def test_a_second_unprompted_text_in_24_hours_is_refused_and_allowed_after_24_hours(tmp_path):
    gw = _gw(tmp_path)
    _send(gw, "First note about Example Ave.", "a1", NOW)
    with pytest.raises(SMSDuplicate, match="unprompted"):
        _send(gw, "Following up on Example Ave.", "a2", NOW + timedelta(hours=3))
    assert _send(gw, "Following up on Example Ave.", "a3", NOW + timedelta(hours=24, minutes=1)).status == "sent"


def test_a_failed_send_does_not_count(tmp_path):
    gw = _gw(tmp_path, FakeProvider(fail_accepted=False))
    with pytest.raises(Exception):  # noqa: B017 - the synthetic provider refusal
        _send(gw, "Example Ave note.", "f1", NOW)
    gw2 = SMSGateway(config_for(tmp_path, recipient_daily_cap=10), primary=FakeProvider(), clock=lambda: NOW)
    assert _send(gw2, "Example Ave note.", "f2", NOW + timedelta(minutes=1)).status == "sent"
