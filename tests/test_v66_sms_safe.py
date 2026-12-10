"""v6.6 Part C: the person-aware SMS rungs after chat 1's templates, and --resolve-stuck."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from engine import conversation as cv
from engine import sms_safe

T0 = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
DEAL = {"street": "14 Example St", "agent_phone": "+16145550142", "state": "OH", "facts": {}}


def test_a_named_price_gets_an_acknowledgment_and_a_priced_draft_to_the_operator(monkeypatch):
    drafts = []
    monkeypatch.setattr(sms_safe, "priced_draft", lambda deal, inbound, now: drafts.append(inbound) or "")
    rungs = sms_safe.ladder(DEAL, "Seller wants $95,000 firm", T0)
    assert rungs[0] == sms_safe.PRICE_ACK and "$" not in rungs[0] and drafts == ["Seller wants $95,000 firm"]


def test_no_price_no_draft_and_the_next_unanswered_fact_comes_first():
    rungs = sms_safe.ladder(DEAL, "Got your text", T0)
    assert rungs[0] == "Thanks. Is it vacant or tenant-occupied right now?" and rungs[-1] == sms_safe.WRAP_UP
    assert all("$" not in r for r in rungs)


def test_an_answered_slot_is_never_asked_again_by_text():
    cv.record("+16145550142", channel="sms", direction="in", text="It's vacant and the roof is 5 years old.", ts=T0, street="14 Example St")
    rungs = sms_safe.ladder(DEAL, "anything else?", T0 + timedelta(hours=1))
    assert not any("vacant" in r for r in rungs) and not any("roof" in r for r in rungs)


def test_known_deal_facts_skip_their_questions():
    deal = {**DEAL, "facts": {"occupancy": "vacant", "systems_condition": "newer roof", "photos_external": True, "price_floor": 90000}}
    assert sms_safe.ladder(deal, "ok", T0) == [sms_safe.WRAP_UP]


def test_the_priced_draft_uses_the_ladder_and_never_texts_it(monkeypatch):
    from engine import desk_alerts, offer_ladder
    sent = []
    monkeypatch.setattr(offer_ladder, "next_rung", lambda deal: 72000)
    monkeypatch.setattr(offer_ladder, "self_audit", lambda *a, **k: [])
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, key, body: sent.append((kind, body)) or True)
    text = sms_safe.priced_draft(DEAL, "Seller wants 95k", T0)
    assert "$72,000" in text and sent[0][0] == "APPROVE-REPLY" and "sms_send.py" in sent[0][1]
    monkeypatch.setattr(offer_ladder, "next_rung", lambda deal: None)
    assert sms_safe.priced_draft(DEAL, "Seller wants 95k", T0) == ""


def test_disabled_ladder_is_empty(monkeypatch):
    monkeypatch.setattr(sms_safe, "ENABLED", False)
    assert sms_safe.ladder(DEAL, "hi", T0) == []


class FakeLedger:
    def __init__(self, rows):
        self.rows, self.reopened = rows, []

    def stuck_threads(self, now, *, min_age, max_age):
        return self.rows

    def reopen_handoff(self, provider, event_id):
        self.reopened.append(event_id)
        return True


def test_resolve_stuck_reopens_unanswered_texts_but_not_stops_or_binding_requests():
    rows = [{"provider": "telnyx", "event_id": "e1", "from_phone": "+16145550142", "text": "Is it still available?", "received_at": T0.isoformat()},
            {"provider": "telnyx", "event_id": "e2", "from_phone": "+16145550143", "text": "STOP", "received_at": T0.isoformat()}]
    led = FakeLedger(rows)
    dry = sms_safe.resolve_stuck(T0, dry_run=True, ledger=led)
    assert dry["stuck"] == 1 and dry["reopened"] == 0 and led.reopened == [] and dry["threads"][0].startswith("...0142")
    live = sms_safe.resolve_stuck(T0, ledger=led)
    assert live["reopened"] == 1 and led.reopened == ["e1"]
    assert "+1614" not in str(live)


def test_the_cli_requires_the_flag(capsys):
    assert sms_safe.main([]) == 2
