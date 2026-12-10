"""v6.2c-4 item 1: a text thread is never only alerted. When every drafted answer is refused, a price-free template text goes through the
same gates and is sent; a finished inbound text that still has no answer is re-opened once so the next handoff retry drafts it again.
Invented numbers and streets only."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from engine import anthropic_client as ac, desk_alerts, human_copy as hc, sms_gateway, sms_negotiator as sn, text_rules
from engine import walkthrough_policy as wp
from test_v52_autonomous_sms import SELLER, live, seller_deal  # noqa: F401 - fixture

NOW = datetime(2026, 12, 9, 17, 0, tzinfo=UTC)


@pytest.fixture()
def alerts(monkeypatch):
    seen: list[tuple[str, str, str]] = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: seen.append((kind, entity, body)) or True)
    monkeypatch.setattr(ac, "api_key", lambda: "")                    # no model: the vetted options and the templates only
    return seen


def test_a_refused_draft_is_replaced_by_a_template_text_not_an_alert(alerts):
    reply = sn.Reply(("I'll swing by the house Thursday to see it.",), "d1")      # refused: in person
    out = sn._choose(reply, [], {}, NOW, inbound="Is the seller flexible on timing?", deal={"id": "d1"})
    assert out in text_rules.fallback_texts({"id": "d1"}, "Is the seller flexible on timing?")
    assert not [a for a in alerts if a[0] == "SMS-STUCK"]


def test_the_templates_are_price_free_and_never_in_person():
    for text in text_rules.fallback_texts({}, "What's your best offer?") + text_rules.fallback_texts({}, "ok"):
        assert "$" not in text and not text_rules.IN_PERSON.search(text) and not wp.problems(text)
        assert not hc.greeting_problem(text)


def test_when_every_template_was_already_sent_it_alerts_instead(alerts):
    history = [{"direction": "out", "body": t, "at": "2026-12-09T15:00:00+00:00"} for t in text_rules.fallback_texts({"id": "d1"}, "ok")]
    reply = sn.Reply(("I'll swing by the house Thursday to see it.",), "d1")
    assert sn._choose(reply, history, {}, NOW, inbound="ok", deal={"id": "d1"}) is None
    assert [a[0] for a in alerts] == ["SMS-STUCK"]                           # never the same text twice: the operator decides


def test_a_buyer_thread_never_gets_the_seller_template(alerts):
    reply = sn.Reply(("I'll swing by the house Thursday to see it.",), "d1")
    assert sn._choose(reply, [], {}, NOW, inbound="Send me deals", deal={"id": "d1"}, buyer=True) is None


def _row(db, event, text, at, *, phone=SELLER, status="complete"):
    db.execute("INSERT INTO inbound(provider,event_id,message_id,from_phone,to_phone,text,received_at,media_json,handoff_status,created_at)"
               " VALUES ('telnyx',?,?,?,?,?,?,'[]',?,?)", (event, "m-" + event, phone, "+15135550100", text, at.isoformat(), status, at.isoformat()))


def test_a_finished_text_with_no_answer_is_reopened_once(live, tmp_path):  # noqa: F811
    ledger = live.gateway.ledger
    with ledger._db() as db:
        _row(db, "e1", "Is it still available?", NOW - timedelta(hours=3))
        _row(db, "e0", "Earlier note", NOW - timedelta(hours=4))                         # not the latest: left alone
        _row(db, "e2", "Too fresh", NOW - timedelta(minutes=5), phone="+15135550199")    # under 15 minutes
        _row(db, "e3", "Too old", NOW - timedelta(hours=30), phone="+15135550198")       # the handler won't answer past 24 h
        _row(db, "e4", "STOP", NOW - timedelta(hours=2), phone="+15135550197")
    state = tmp_path / "redraft.json"
    assert sms_gateway.redraft_stuck(ledger, NOW, state_path=state) == 1
    with ledger._db() as db:
        status = {r["event_id"]: r["handoff_status"] for r in db.execute("SELECT event_id, handoff_status FROM inbound")}
    assert status == {"e1": "pending", "e0": "complete", "e2": "complete", "e3": "complete", "e4": "complete"}
    assert [r["event_id"] for r in ledger.pending_handoffs(now=NOW)] == ["e1"]           # the retry worker drafts it again
    ledger.mark_handoff("telnyx", "e1", error=None)                                       # answered nothing again
    assert sms_gateway.redraft_stuck(ledger, NOW + timedelta(minutes=5), state_path=state) == 0   # once per event, never a loop
    assert "telnyx:e1" in json.loads(state.read_text())


def test_an_answered_or_stopped_thread_is_not_reopened(live, tmp_path):  # noqa: F811
    ledger = live.gateway.ledger
    with ledger._db() as db:
        _row(db, "a1", "Is it still available?", NOW - timedelta(hours=3))
        db.execute("INSERT INTO sms_history(id, phone, sender, body, at) VALUES ('out-1', ?, '+15135550100', 'Yes, thanks.', ?)",
                   (SELLER, (NOW - timedelta(hours=2)).isoformat()))
        db.execute("INSERT INTO outbound(idempotency_key,to_phone,from_phone,body_sha256,status,created_at,updated_at)"
                   " VALUES ('out-1', ?, '+15135550100', 'x', 'sent', ?, ?)", (SELLER, NOW.isoformat(), NOW.isoformat()))
        _row(db, "a2", "hello?", NOW - timedelta(hours=3), phone="+15135550196")
    ledger.suppress("+15135550196", reason="stop", source="test", now=NOW)
    assert ledger.is_suppressed("+15135550196")
    assert sms_gateway.redraft_stuck(ledger, NOW, state_path=tmp_path / "r.json") == 0


def test_a_license_question_gets_the_truthful_template_never_a_license_claim(alerts):
    reply = sn.Reply(("I'll verify my partner's license status before the walkthrough.",), "deal")
    out = sn._choose(reply, [], {}, NOW, inbound="Is your partner a licensed agent?", deal={"city": "Fort Wayne", "state": "IN"})
    assert out.startswith("I'm not a licensed agent; I'm buying for myself or an investment partner.")
    assert "license status" not in out and not alerts


def test_a_template_that_leaves_their_question_unanswered_is_not_sent(alerts, monkeypatch):
    monkeypatch.setattr(text_rules, "suggestion", lambda deal, inbound, **kw: text_rules.SAFE_SUGGESTION)
    reply = sn.Reply(("I'll verify my partner's license status before the walkthrough.",), "deal")
    assert sn._choose(reply, [], {}, NOW, inbound="Is your partner a licensed agent?", deal={"city": "Fort Wayne", "state": "IN"}) is None
    assert [a[0] for a in alerts] == ["SMS-STUCK"]
