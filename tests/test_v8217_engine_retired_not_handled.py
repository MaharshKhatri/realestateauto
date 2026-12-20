"""v8.2.17: an approval the reply engine retired when it only SCHEDULED a reply is not evidence of an answer (2026-12-19 reconciliation)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from engine import unanswered

NOW = datetime(2026, 12, 19, 14, 0, tzinfo=timezone.utc)
MID = "<owed@example.test>"
RETIRED = {"id": 7, "message_id": MID, "status": "superseded", "superseded_why": "handled by the autonomous reply engine"}


def _inb():
    return SimpleNamespace(message_id=MID, mailbox="pool5", date=NOW - timedelta(hours=20), folder="inbox")


def _state(what="ai_scheduled"):
    return {"decisions": {MID: {"what": what, "ts": (NOW - timedelta(hours=19)).isoformat()}}, "processed": [MID]}


def test_an_engine_retired_approval_does_not_hide_an_unanswered_reply():
    got = unanswered.email_reason(_inb(), {"street": "12 Example St", "state": "OH"}, approvals=[RETIRED], an_state=_state())
    assert got is not None and "scheduled but not sent" in got[0]


def test_an_engine_retired_approval_does_not_block_the_orphan_requeue():
    assert unanswered.orphan_scheduled(_inb(), approvals=[RETIRED], an_state=_state(), now=NOW)


def test_other_superseded_rows_still_count_as_handled():
    manual = {**RETIRED, "superseded_why": "answered by hand in Gmail"}
    assert unanswered.email_reason(_inb(), {"street": "12 Example St", "state": "OH"}, approvals=[manual], an_state=_state()) is None
    assert not unanswered.orphan_scheduled(_inb(), approvals=[manual], an_state=_state(), now=NOW)


def test_a_sent_decision_is_never_listed():
    assert unanswered.email_reason(_inb(), {"street": "12 Example St", "state": "OH"}, approvals=[RETIRED], an_state=_state("ai_sent")) is None


def test_switch_off_restores_the_old_reading(monkeypatch):
    monkeypatch.setattr(unanswered, "ENGINE_RETIRE_HONEST", False)
    assert unanswered.email_reason(_inb(), {"street": "12 Example St", "state": "OH"}, approvals=[RETIRED], an_state=_state()) is None
    assert not unanswered.orphan_scheduled(_inb(), approvals=[RETIRED], an_state=_state(), now=NOW)


def test_a_sent_scheduled_reply_records_ai_sent():
    from engine import ai_negotiator as ai
    src = open(ai.__file__).read()
    i = src.index('st["ai_pending"].pop(key, None)\n            if SENT_DECIDES:')
    assert 'an.decided(st, inb.message_id, "ai_sent", now)' in src[i:i + 300]


def test_buyer_pitch_staging_off_stages_nothing(monkeypatch):
    from engine import anthropic_dispo_brain as brain
    calls = []
    monkeypatch.setattr(brain.ledger, "enqueue", lambda *a, **k: calls.append(a) or True, raising=False)
    monkeypatch.setenv("BUYER_PITCH_STAGING", "off")
    deal = {"id": "d1", "priority": 0, "stage": "BUYER_MATCHED", "city": "Columbus", "state": "OH"}
    assert brain.pitch(deal, [{"phone": "6145550100", "city": "Columbus", "state": "OH"}], NOW) == 0
    assert calls == []
    monkeypatch.setenv("BUYER_PITCH_STAGING", "on")
    assert brain.pitch_staging_on()
