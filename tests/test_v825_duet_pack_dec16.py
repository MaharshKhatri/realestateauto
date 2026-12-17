"""v8.2.5: the Dec 16 Duet training pack (16 SMS cases, anonymized) as a regression corpus, plus the deterministic rules it exposed:
a yes to our check-back ask gets no reply (failure 16), a live conversation is never cut off by the daily answer cap (failure 15),
and "transfer me to a human" / "train your AI" stay a human handoff. Model-behaviour cases are scored by scripts/replay_sms_pack.py.
Invented streets, names and numbers only."""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from engine import conversation as cv, desk_state, sms_handoff, sms_negotiator as sn, text_rules
from test_v52_autonomous_sms import SELLER, live  # noqa: F401 - fixture

FIXTURE = Path(__file__).parent / "fixtures" / "golden" / "duet_pack_dec16.json"
OLD = Path(__file__).parent / "fixtures" / "golden" / "duet_packs_dec12_15.json"
ASK = "Would it be okay if I check back in a few weeks to see if it's still available?"
NOW = datetime(2026, 12, 16, 20, 0, tzinfo=UTC)


def cases():
    return json.loads(FIXTURE.read_text())["cases"]


def gate(name):
    return [c for c in cases() if name in c["expected_gate"]]


def test_pack_shape_and_one_rule_name():
    items = cases()
    assert len(items) == 16 and len({c["id"] for c in items}) == 16
    for c in items:
        assert c["channel"] == "sms" and isinstance(c["expected_gate"], list) and c["thread"], c["id"]
    gates = {g for c in items for g in c["expected_gate"]}
    old = {c["expected_gate"] for c in json.loads(OLD.read_text())["cases"]}
    assert "no_reply_to_ack" in gates and "no_reply_to_ack" in old            # one name across both packs
    assert "no_reply_to_tapback" not in gates | old


def test_pack_carries_no_real_contacts_and_no_live_walkthrough():
    phone = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}\b")
    street = re.compile(r"\b\d{1,6}\s+([A-Z][a-z]+)\s+(St|Ave|Rd|Dr|Ln|Ct|Blvd|Way|Pl|Ter)\b")
    for c in cases():
        text = " ".join(t["text"] for t in c["thread"]) + " " + str(c.get("expected_reply") or "")
        assert not phone.search(text) and "@" not in text and not re.search(r"\b4\d{4}\b", text), c["id"]
        for m in street.finditer(text):
            assert m.group(1) in {"Example", "Sample"}, (c["id"], m.group(0))
        reply = c.get("expected_reply") or ""
        assert not text_rules.in_person_problem(reply), c["id"]
        for banned in c["must_not_include"]:
            assert banned.lower() not in reply.lower(), (c["id"], banned)


@pytest.mark.parametrize("case", gate("no_reply_to_ack"), ids=lambda c: c["id"])
def test_a_yes_to_our_checkback_ask_gets_no_reply(case):
    ours = next(t["text"] for t in reversed(case["thread"]) if t["role"] == "us")
    assert text_rules.checkback_ack(case["thread"][-1]["text"], ours)
    assert case["expected_reply"] is None


@pytest.mark.parametrize("text,ours,expect", [
    ("Sure that's no problem", ASK, True), ("Sure", ASK, True), ("Ok sounds good", ASK, True),
    ("No", ASK, False), ("Sure, but the price dropped to 90k", ASK, False), ("Sure. Is your buyer still around?", ASK, False),
    ("Yes please, also it has a new roof", ASK, False), ("Sure that's no problem", "What would the seller need to net?", False),
])
def test_checkback_ack_reads_only_a_bare_yes_to_our_ask(text, ours, expect):
    assert text_rules.checkback_ack(text, ours) is expect


def test_old_behavior_answered_the_ack(monkeypatch):
    monkeypatch.setattr(text_rules, "CHECKBACK_ACK", False)
    assert not text_rules.checkback_ack("Sure that's no problem", ASK)


def test_record_checkback_stamps_the_deal_three_weeks_out(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("NATIONAL_AUTOPILOT_STATE_DIR", raising=False)
    sn.ledger.path().write_text(json.dumps({"deals": {"d1": {"id": "d1", "agent_phone": "(513) 555-0142", "stage": "WALKTHROUGH_OPEN"},
                                                   "d2": {"id": "d2", "agent_phone": "(513) 555-0142", "stage": "DEAD"}}}))
    assert sn.record_checkback("+15135550142", NOW) == "d1"
    deals = json.loads(sn.ledger.path().read_text())["deals"]
    assert deals["d1"]["checkback_at"].startswith((NOW + timedelta(days=21)).date().isoformat())
    assert "checkback_at" not in deals["d2"]


def _inbound(db, event, text, at):
    db.execute("INSERT INTO inbound(provider,event_id,message_id,from_phone,to_phone,text,received_at,media_json,handoff_status,created_at)"
               " VALUES ('telnyx',?,?,?,?,?,?,'[]','complete',?)", (event, "m-" + event, SELLER, "+15135550100", text, at.isoformat(), at.isoformat()))


def test_a_checkback_yes_is_never_a_stuck_thread(live):  # noqa: F811
    ledger = live.gateway.ledger
    with ledger._db() as db:
        db.execute("INSERT INTO sms_history(id, phone, sender, body, at, direction) VALUES ('o1', ?, '+15135550100', ?, ?, 'out')",
                   (SELLER, ASK, (NOW - timedelta(hours=4)).isoformat()))
        _inbound(db, "e1", "Sure that's no problem", NOW - timedelta(hours=3))
    assert ledger.stuck_threads(NOW) == []
    with ledger._db() as db:
        db.execute("UPDATE sms_history SET body='What would the seller need to net?' WHERE id='o1'")
    assert [r["event_id"] for r in ledger.stuck_threads(NOW)] == ["e1"]       # the same words after another question still need an answer


@pytest.mark.parametrize("cid", ["2026-12-16-braile-human", "2026-12-16-braile-frustrated"])
def test_a_request_for_a_person_stays_a_human_handoff(cid):
    case = next(c for c in cases() if c["id"] == cid)
    assert sms_handoff.trigger(case["thread"][-1]["text"])
    assert case["desk_rule"].startswith("human_handoff")


@pytest.fixture()
def gate_on(monkeypatch):
    monkeypatch.setattr(cv, "ENABLED", True)          # conftest turns the v6.6 gate off for non-v66 modules


def _thread(agent, n):
    start = NOW - timedelta(hours=1)
    for i in range(n):
        cv.record(agent, channel="sms", direction="out", kind="reply", text=f"Answer number {i} about Sample Rd, thanks.",
                  street="343 Sample Rd", ts=start + timedelta(minutes=2 * i), message_id=f"<o{i}@x>")
    cv.record(agent, channel="sms", direction="in", text="An offer has to be written on the MLS contract forms.",
              street="343 Sample Rd", ts=NOW - timedelta(minutes=2), message_id="<in@y>")


def test_a_live_conversation_is_not_cut_off_by_the_daily_answer_cap(gate_on):
    agent = "+15135550177"
    _thread(agent, 14)
    d = cv.may_send(agent, "sms", "reply", "Got it, thanks. I'll send my signed offer by 10am for the MLS forms.", "343 Sample Rd",
                    now=NOW, record_refusal=False)
    assert d.reason != "daily_answer_cap", d


def test_old_cap_cut_the_live_conversation_off(monkeypatch, gate_on):
    monkeypatch.setattr(cv, "ENGAGED_ANSWER_EXEMPT", False)
    agent = "+15135550178"
    _thread(agent, 14)
    d = cv.may_send(agent, "sms", "reply", "Got it, thanks. I'll send my signed offer by 10am for the MLS forms.", "343 Sample Rd",
                    now=NOW, record_refusal=False)
    assert d.reason == "daily_answer_cap"


def test_the_anti_loop_ceiling_still_holds(gate_on):
    agent = "+15135550179"
    _thread(agent, 30)
    d = cv.may_send(agent, "sms", "reply", "Got it, thanks. I'll send my signed offer by 10am for the MLS forms.", "343 Sample Rd",
                    now=NOW, record_refusal=False)
    assert d.reason == "daily_answer_cap"
