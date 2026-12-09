"""v6.1 items 6 and 7: an [UNSENT-DRAFT] alert for any drafted reply still waiting after 30 minutes in reply hours, and every call the
operator owes stays in the daily digest until it is logged done."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import auto_negotiator, calls_owed, deal_ledger, desk_alerts, desk_state, unsent_drafts

NOW = datetime(2026, 12, 9, 17, 0, tzinfo=timezone.utc)          # 12:00 PM ET, inside reply hours


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    sent = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, entity, body)) or True)
    calls_owed.path().unlink(missing_ok=True)
    unsent_drafts._seen_path().unlink(missing_ok=True)
    yield sent


def _deal(**over):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        data["deals"].clear()
        data["deals"]["d1"] = {"id": "d1", "street": "14 Example Ave", "state": "MI", "agent_name": "Pat Example", "agent_phone": "5555550100",
                               "ask": 90_000, "facts": {"price_floor": 60_000}, "buyers": {}, "last_cash_offer": 48_000, **over}
    return deal_ledger.doc()["deals"]["d1"]


@pytest.mark.parametrize("text", ["Can you give me a call?", "Please call me at your convenience", "Easier to talk on the phone",
                                  "Let's hop on a quick call"])
def test_call_requests_are_recognized(text):
    assert calls_owed.asked(text)


@pytest.mark.parametrize("text", ["Send it by email please", "Let's talk by email", "The seller called me yesterday"])
def test_non_requests_are_not(text):
    assert not calls_owed.asked(text)


def test_a_call_request_stays_in_the_digest_until_logged_done():
    deal = _deal()
    assert calls_owed.note(deal, "Can you give me a call about this one?", NOW, who="Pat Example")
    assert not calls_owed.note(deal, "Call me please", NOW + timedelta(hours=1))       # one open request per deal
    lines = calls_owed.digest_lines(NOW + timedelta(days=1))
    assert lines[0].startswith("CALLS YOU OWE (1")
    assert "[CALL-NOW] 14 Example Ave (MI) Pat Example 5555550100" in lines[1]
    assert "their number $60,000" in lines[1] and "our offer $48,000" in lines[1] and 'Say: "Hi Pat' in lines[1]
    assert calls_owed.digest_lines(NOW + timedelta(days=2))                           # still there the next day
    assert calls_owed.done("14 Example", NOW) == 1
    assert calls_owed.digest_lines(NOW + timedelta(days=2)) == []


def test_a_call_note_after_the_request_closes_it():
    deal = _deal()
    calls_owed.note(deal, "Please call me", NOW)
    _deal(call_notes=[{"at": (NOW + timedelta(hours=2)).isoformat(), "text": "spoke"}])
    assert calls_owed.owed(NOW + timedelta(hours=3)) == []


def test_the_ledger_records_a_call_request_from_the_seller_side():
    deal = _deal()
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        deal_ledger.apply_message(data["deals"]["d1"], who="pat@example.com", role="seller", text="Give me a call when you can.",
                                  message_id="<m1@example.com>", now=NOW)
    assert "d1" in calls_owed.doc()["calls"] and deal


def _approval(minutes_old: int, **over):
    data = {"next_id": 2, "items": [{"id": 1, "status": "pending", "kind": "reply", "body": "Hi Pat, thanks.", "street": "14 Example Ave",
                                    "mailbox": "pool1", "scenario": "AMBIGUOUS", "reasons": ["asks a question"],
                                    "created": (NOW - timedelta(minutes=minutes_old)).isoformat(), **over}]}
    auto_negotiator._na().atomic_write_json(auto_negotiator.approvals_path(), data)


def test_an_unsent_draft_alerts_once_after_30_minutes_with_its_reason(_isolated, monkeypatch):
    monkeypatch.setattr(auto_negotiator._na(), "reply_window_open", lambda now: True)
    _approval(20)
    assert unsent_drafts.tick(NOW)["alerted"] == 0
    _approval(31)
    out = unsent_drafts.tick(NOW)
    assert out == {"unsent": 1, "alerted": 1}
    kind, entity, body = _isolated[0]
    assert kind == "UNSENT-DRAFT" and "14 Example Ave" in entity and "asks a question" in body and "--approvals send 1" in body
    assert unsent_drafts.tick(NOW + timedelta(minutes=10))["alerted"] == 0          # once


def test_escalations_and_off_hours_do_not_alert(_isolated, monkeypatch):
    na = auto_negotiator._na()
    _approval(90, kind="escalation")
    monkeypatch.setattr(na, "reply_window_open", lambda now: True)
    assert unsent_drafts.tick(NOW)["unsent"] == 0
    _approval(90)
    monkeypatch.setattr(na, "reply_window_open", lambda now: False)
    assert unsent_drafts.tick(NOW) == {"unsent": 0, "alerted": 0} and not _isolated
