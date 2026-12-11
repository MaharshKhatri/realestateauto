"""v6.8c (operator 2026-12-10: "I do not want to be confirming anything"): a text that asks for our number, or names theirs, gets the
offer ladder's next rung by itself, self-audited: never above the ceiling, never a number they turned down, never on a short sale."""
from __future__ import annotations

from datetime import datetime, timezone

from engine import offer_ladder, sms_safe

NOW = datetime(2026, 12, 11, 14, tzinfo=timezone.utc)


def _deal(**kw):
    d = {"id": "d1", "street": "227 Example Ave", "state": "OH", "ask": 99900, "buyer_max": 79920, "stage": "CONDITION_KNOWN",
         "sms_counters": {"m1": 71500}}
    d.update(kw)
    return d


def test_next_rung_goes_out_and_is_never_above_the_ceiling(monkeypatch):
    monkeypatch.setattr(offer_ladder, "remembered", lambda key: 0)
    text, rung = sms_safe.priced_text(_deal())
    lad = offer_ladder.compute(_deal(), key="d1")
    assert rung and rung <= lad.ceiling and f"${rung:,}" in text


def test_no_rung_left_means_no_number(monkeypatch):
    monkeypatch.setattr(offer_ladder, "next_rung", lambda deal, *a, **k: None)
    assert sms_safe.priced_text(_deal()) == ("", 0)


def test_ladder_sends_the_number_instead_of_the_holding_ack(monkeypatch):
    monkeypatch.setattr(sms_safe, "ENABLED", True)
    monkeypatch.setattr(sms_safe, "AUTO_PRICED", True)
    monkeypatch.setattr(sms_safe, "priced_text", lambda deal: ("Thanks for the number. My non-binding as-is cash offer is $74,500.", 74500))
    monkeypatch.setattr(sms_safe, "priced_draft", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no approval draft")))
    out = sms_safe.ladder(_deal(), "We need $95,000", NOW)
    assert out and "$74,500" in out[0] and sms_safe.PRICE_ACK not in out


def test_switch_off_keeps_the_approval_path(monkeypatch):
    monkeypatch.setattr(sms_safe, "ENABLED", True)
    monkeypatch.setattr(sms_safe, "AUTO_PRICED", False)
    called = []
    monkeypatch.setattr(sms_safe, "priced_draft", lambda *a, **k: called.append(1) or "")
    out = sms_safe.ladder(_deal(), "We need $95,000", NOW)
    assert called and sms_safe.PRICE_ACK in out
