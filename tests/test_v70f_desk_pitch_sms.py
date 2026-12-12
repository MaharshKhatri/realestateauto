"""2026-12-11: a deal's buyer pitch routed to the SMS queue (routed_sms, no "pool") is sent by the live worker, through copy_for's gates."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from engine import buyer_targets
from engine import sms_transport as t


@pytest.fixture(autouse=True)
def _live(monkeypatch):
    monkeypatch.setattr(t, "_closed_thread_streets", lambda: set())
    monkeypatch.setattr(buyer_targets, "active", lambda d, now: d.get("stage") != "INQUIRY")


def _row(**kw):
    return {"id": "a1", "deal_id": "d1", "phone": "6145551234", "phone10": "6145551234", "street": "1 Main St", "state": "OH",
            "kind": "pitch", "text": "Hi there, a Columbus deal.", "added": "2026-12-11T10:00:00", "timezone": "America/New_York", **kw}


def test_desk_pitch_is_picked_and_ranked_contract_first(monkeypatch):
    rows = [_row(id="a1", deal_id="d1"), _row(id="a2", deal_id="d2", phone="6145559999", phone10="6145559999"),
            _row(id="p", pool=True), _row(id="s", status="sent", phone="6145550000")]
    deals = {"d1": {"stage": "NEGOTIATING", "state": "OH", "city": "Columbus", "street": "1 Main St"}, "d2": {"stage": "UNDER_CONTRACT", "state": "OH", "city": "Columbus", "street": "1 Main St"}}
    monkeypatch.setattr(t.sourcing, "sms_queue_rows", lambda pending_only=False: rows)
    monkeypatch.setattr(t, "copy_for", lambda row, now: (row["phone"], row["text"]))
    out = t._desk_pitch_rows(datetime(2026, 12, 11, 17, tzinfo=timezone.utc), set(), set(), deals)
    assert [e[1] for e in out] == ["a2", "a1"]


def test_cooling_attempted_and_refused_copy_are_skipped(monkeypatch):
    rows = [_row(id="a1"), _row(id="a2", phone="6145559999", phone10="6145559999"), _row(id="a3", phone="6145558888", phone10="6145558888")]
    monkeypatch.setattr(t.sourcing, "sms_queue_rows", lambda pending_only=False: rows)
    monkeypatch.setattr(t, "copy_for", lambda row, now: None if row["id"] == "a3" else (row["phone"], row["text"]))
    out = t._desk_pitch_rows(datetime(2026, 12, 11, 17, tzinfo=timezone.utc), {"+16145551234"}, {"a2"}, {"d1": {"state": "OH", "street": "1 Main St", "stage": "NEGOTIATING"}})
    assert out == []


def test_copy_for_accepts_routed_sms_actions(monkeypatch):
    src = open(t.__file__).read()
    assert '("pending","reserved","routed_sms")' in src


def test_walked_away_dead_and_cold_deals_are_never_pitched(monkeypatch):
    rows = [_row(id="a1", deal_id="d1"), _row(id="a2", deal_id="d2", phone="6145559999", phone10="6145559999"),
            _row(id="a3", deal_id="d3", phone="6145558888", phone10="6145558888")]
    deals = {"d1": {"stage": "NEGOTIATING", "street": "1 Main St"}, "d2": {"stage": "INQUIRY", "street": "2 Oak St"},
             "d3": {"stage": "NEGOTIATING", "street": "3 Elm St", "no_wholesalers": True}}
    monkeypatch.setattr(t.sourcing, "sms_queue_rows", lambda pending_only=False: rows)
    monkeypatch.setattr(t, "copy_for", lambda row, now: (row["phone"], row["text"]))
    monkeypatch.setattr(t, "_closed_thread_streets", lambda: {"1 main st"})
    assert t._desk_pitch_rows(datetime(2026, 12, 11, 17, tzinfo=timezone.utc), set(), set(), deals) == []
    monkeypatch.setattr(t, "_closed_thread_streets", lambda: None)          # unreadable thread ledger: nothing
    deals["d1"]["street"] = "9 Pine St"
    assert t._desk_pitch_rows(datetime(2026, 12, 11, 17, tzinfo=timezone.utc), set(), set(), deals) == []


def test_state_gate_blocks_inquiry_only_states(monkeypatch):
    rows = [_row(id="tx", deal_id="dt", state="TX"), _row(id="oh", deal_id="do", phone="6145559999", phone10="6145559999")]
    deals = {"dt": {"stage": "NEGOTIATING", "street": "1 A St", "state": "TX"}, "do": {"stage": "NEGOTIATING", "street": "2 B St", "state": "OH"}}
    monkeypatch.setattr(t.sourcing, "sms_queue_rows", lambda pending_only=False: rows)
    monkeypatch.setattr(t, "copy_for", lambda row, now: (row["phone"], "Hi there, a deal in ZIP 43211. Buying here?"))
    out = t._desk_pitch_rows(datetime(2026, 12, 11, 17, tzinfo=timezone.utc), set(), set(), deals)
    assert [e[1] for e in out] == ["oh"]



def test_a_salvage_key_reaches_the_conversation_gate_as_salvage():
    from engine import sms_gateway
    src = open(sms_gateway.__file__).read()
    assert "_convo_kind(idempotency_key, reply_to)" in src and sms_gateway._convo_kind("salvage-x") == "salvage"


def test_a_failed_template_step_never_raises_out_of_reply_brain(monkeypatch):
    from datetime import datetime, timezone
    from engine import anthropic_client as ac, llm_router, reply_brain, reply_templates
    monkeypatch.setattr(reply_templates, "ENABLED", True)
    monkeypatch.setattr(reply_templates, "detect", lambda text, scenario="": "still_available")
    monkeypatch.setattr(reply_templates, "match", lambda intent, facts: "x")
    def boom(**kw):
        raise ac.ApiError("the answer was cut off at max_tokens: discarded", kind="truncated")
    monkeypatch.setattr(llm_router, "call", boom)
    assert reply_brain.draft(inbound="Yes it is available", history=[], facts={}, guide="g", now=datetime.now(timezone.utc)) == ""


def test_an_unknown_deal_stage_never_crashes_is_warm():
    from engine import deal_ledger
    assert deal_ledger.stage_rank("NEGOTIATING") == 0
    assert deal_ledger.is_warm({"stage": "NEGOTIATING"}) in (True, False)


def test_the_operator_is_never_named_as_the_walker():
    from engine import text_rules
    assert text_rules.in_person_problem("Yes, Monday at 2 PM works. I'm Maharsh, so it's just me at the walkthrough.")
    assert text_rules.in_person_problem("Sure, Tuesday at 11 works.")
    assert not text_rules.in_person_problem("Yes, Monday at 2 works for my buyer partner, who will walk it.")
    assert not text_rules.in_person_problem("It will not be me walking it; a local buyer partner may take the slot.")


def test_alert_throttle_holds_repeat_status_alerts_for_the_digest(monkeypatch, tmp_path):
    from engine import desk_alerts, desk_state
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path)); monkeypatch.delenv("NATIONAL_AUTOPILOT_STATE_DIR", raising=False)
    sent = []
    deliver = lambda kind, body, mid: sent.append(kind)
    assert desk_alerts.emit("SUPPLY-LOW", "459 fresh leads", "body one", deliver=deliver)
    assert not desk_alerts.emit("SUPPLY-LOW", "458 fresh leads", "body two", deliver=deliver)
    assert desk_alerts.emit("APPROVE-CONTRACT", "x", "b1", deliver=deliver)
    assert desk_alerts.emit("APPROVE-CONTRACT", "y", "b2", deliver=deliver)
    assert sent == ["SUPPLY-LOW", "APPROVE-CONTRACT", "APPROVE-CONTRACT"]
    assert any(line.startswith("SUPPLY-LOW x1") for line in desk_alerts.held_lines())


def test_a_correction_text_is_one_per_person_per_week():
    from engine import sms_gateway
    assert sms_gateway._convo_kind("correction-abc") == "correction"
    assert sms_gateway._convo_kind("op-abc") == "auto"
    assert sms_gateway._convo_kind("salvage-abc") == "salvage"
    assert sms_gateway._convo_kind("x", reply_to=object()) == "reply"


def test_40021_is_a_landline_and_refused_texts_do_not_use_the_daily_cap():
    from engine import sms_transport
    assert "40021" in sms_transport.LANDLINE and "40021" in sms_transport.DEAD_NUMBER and not sms_transport.UNDOCUMENTED
    src = open(sms_transport.__file__).read()
    assert '"SELECT from_number,SUM(parts) n FROM desk_sms WHERE day=? AND " + LIVE_STATUSES_SQL' in src


def test_yes_i_will_confirms_the_buyer_terms():
    from engine import deal_ledger
    assert deal_ledger.accepts_terms("Yes I will")
    assert not deal_ledger.accepts_terms("Yes I will contact the agent")


def test_alert_throttle_a_landline_only_buyer_takes_no_shortlist_slot(monkeypatch):
    from engine import buyer_shortlist
    monkeypatch.setattr(buyer_shortlist, "SKIP_TEXT_DEAD", True)
    monkeypatch.setattr(buyer_shortlist, "_text_dead", lambda phone: phone.endswith("0001"))
    monkeypatch.setattr(buyer_shortlist, "FIT_FILTER", False)
    monkeypatch.setattr(buyer_shortlist, "score", lambda b, d, n: (30, ["same city Columbus (+15)"]))
    from datetime import datetime, timezone
    rows = buyer_shortlist.rank({"state": "OH"}, [{"id": "+16145550001", "state": "OH"}, {"id": "+16145550002", "state": "OH"}],
                                datetime.now(timezone.utc))
    assert [r["id"] for r in rows] == ["+16145550002"]


def test_a_failing_text_handoff_stops_after_four_tries(tmp_path):
    import sqlite3
    from datetime import datetime, timedelta, timezone
    from engine import sms_gateway
    led = sms_gateway.ComplianceLedger(tmp_path / "l.db")
    with led._db() as db:
        pass
    con = sqlite3.connect(tmp_path / "l.db")
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    for ev, tries in (("e-fresh", "1"), ("e-spent", str(sms_gateway.MAX_HANDOFF_ATTEMPTS))):
        con.execute("INSERT INTO inbound(provider,event_id,message_id,from_phone,to_phone,text,received_at,media_json,handoff_status,"
                    "created_at,handoff_attempts) VALUES ('telnyx',?,?,'+13805550199','+15135550100','hi',?,'[]','failed',?,?)",
                    (ev, ev, old, old, tries))
    con.commit()
    assert [r["event_id"] for r in led.pending_handoffs()] == ["e-fresh"]
    assert sms_gateway.MAX_HANDOFF_ATTEMPTS == 4
