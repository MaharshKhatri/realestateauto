"""v5.6 item 14: "stop wasting my time", "no more", "remove me", "not interested" (with no question) in an e-mail on a deal thread ->
global suppression + the deal DEAD, both saved before any alert is built."""
from __future__ import annotations

import json

import pytest

from engine import deal_ledger
from test_national_autopilot import SAT, inbox, na, raw  # noqa: F401 - fixtures

AGENT = "bfc@agentnine.example.com"
BOOK = {AGENT: {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    file = tmp_path / "deals_ledger.json"
    file.write_text(json.dumps({"deals": {"MI|900 fir ln": {"id": "MI|900 fir ln", "street": "900 Fir Ln", "state": "MI", "stage": "FLOOR_CONFIRMED",
                                                           "agent_email": AGENT, "actions": {"a1": {"status": "pending", "to": AGENT}}}}}))
    monkeypatch.setattr(deal_ledger, "path", lambda: file)
    return file


@pytest.mark.parametrize("text, stop", [
    ("stop wasting my time", True),
    ("Please stop wasting my time.", True),
    ("No more", True),
    ("Remove me", True),
    ("Not interested", True),
    ("Not interested.", True),
    ("Not interested, thanks", True),
    ("Not interested at that price, what else do you have?", False),
    ("Not interested unless you can get to 150", False),
    ("I have no more questions, still available?", False),
    ("I have no more questions, still available", False),
    ("Please remove me from your list", True),
    ("Yes still available", False),
])
def test_exact_phrases(na, text, stop):  # noqa: F811
    assert na.is_hard_stop(text) is stop


@pytest.mark.parametrize("text", ["stop wasting my time", "No more", "Remove me", "Not interested"])
def test_suppressed_and_dead_before_any_alert(na, inbox, ledger, text):  # noqa: F811
    st = na.load_state()
    na.poll_inbox(st, BOOK, SAT, lambda s, b: None)                        # sets the cursor
    inbox.messages[2] = raw(f"Brian <{AGENT}>", "Re: 900 Fir Ln", text, "<h1@x>")
    seen = []

    def alert(subject, body):                                              # every alert sees both ledgers already written
        seen.append(subject)
        assert AGENT in na.load_state()["do_not_contact"]
        assert json.loads(ledger.read_text())["deals"]["MI|900 fir ln"]["stage"] == "DEAD"

    counts = na.poll_inbox(st, BOOK, SAT, alert)
    assert counts["opt_outs"] == 1 and seen and all("CALL-NOW" not in s for s in seen)
    deal = json.loads(ledger.read_text())["deals"]["MI|900 fir ln"]
    assert deal["stage"] == "DEAD" and deal["actions"]["a1"]["status"] == "superseded"
    assert na.load_thread_status()[na.normalize_street("900 Fir Ln")]["status"] == "dead"


def test_a_question_keeps_the_deal_alive(na, inbox, ledger):  # noqa: F811
    st = na.load_state()
    na.poll_inbox(st, BOOK, SAT, lambda s, b: None)
    inbox.messages[2] = raw(f"Brian <{AGENT}>", "Re: 900 Fir Ln", "Not interested at that price, what else do you have?", "<h2@x>")
    na.poll_inbox(st, BOOK, SAT, lambda s, b: None)
    assert AGENT not in na.load_state().get("do_not_contact", [])
    assert json.loads(ledger.read_text())["deals"]["MI|900 fir ln"]["stage"] == "FLOOR_CONFIRMED"


def test_a_partner_not_interested_stays_a_per_deal_pass(na, inbox, ledger):  # noqa: F811
    st = na.load_state()
    book = {"buyer@fundco.example.com": {"street": "900 Fir Ln", "subject": "Detroit buy box", "ts": "", "track": "partner"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Buyer <buyer@fundco.example.com>", "Re: Detroit buy box", "Not interested", "<h3@x>")
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert "buyer@fundco.example.com" not in na.load_state().get("do_not_contact", [])
    assert json.loads(ledger.read_text())["deals"]["MI|900 fir ln"]["stage"] == "FLOOR_CONFIRMED"
