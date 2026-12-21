"""v8.3.2: independent review regressions for watchdog, reconciliation, contract, dispatch, supply and diagnostics."""
from __future__ import annotations

import ast
import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import (business_watchdogs as bw, contract_state, delivery_evidence as de, outbound_authorization as oa,
                    production_diagnostics, response_reconciliation as rr, supply_continuity as sc)

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat()


# -- 1. watchdog state compares canonical findings, not JSON list/tuple identity -----------------------------------------
def test_watchdog_state_survives_a_json_round_trip_and_does_not_realert():
    findings = [bw.finding("provider_sends", "critical", 0, 1, "no provider sends")]
    active, events = bw.reconcile_state({}, findings)
    assert active == {"provider_sends": "critical"}
    assert [e["event"] for e in events] == ["new"]
    previous = json.loads(json.dumps({"active": active}))
    again, events = bw.reconcile_state(previous, findings)
    assert again == active and events == []


def test_watchdog_escalation_and_deescalation_are_reported_once_then_quiet():
    active, events = bw.reconcile_state({}, [bw.finding("digest", "warning", 100, 90, "late digest")])
    assert [e["event"] for e in events] == ["new"]
    escalated, events = bw.reconcile_state({"active": active}, [bw.finding("digest", "critical", 300, 90, "late digest")])
    assert escalated == {"digest": "critical"} and [e["event"] for e in events] == ["escalated"]
    quiet, events = bw.reconcile_state({"active": escalated}, [bw.finding("digest", "warning", 100, 90, "late digest")])
    assert quiet == {"digest": "warning"} and events == []


def test_watchdog_recovery_is_emitted_once_and_legacy_signatures_migrate():
    recovered, events = bw.reconcile_state({"active": {"provider_sends": "critical"}}, [])
    assert recovered == {} and [e["event"] for e in events] == ["recovered"]
    assert bw.reconcile_state({"active": {}}, [])[1] == []
    legacy = {"signature": [["fresh_leads", "critical"]]}
    _active, events = bw.reconcile_state(legacy, [bw.finding("fresh_leads", "critical", 0, 1, "empty queue")])
    assert events == []                                      # the same finding is not "new" after an upgrade


def test_watchdog_run_alerts_only_on_changes_and_keeps_recovery_quiet_afterward(tmp_path, monkeypatch):
    from engine import desk_state, desk_alerts
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path)
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: alerts.append(a))
    snap = {"provider_sends_24h": 0, "fresh_leads": 5, "unanswered": 0, "digest_age_min": 5,
            "pending_approvals": 0, "queue_age_hours": 1, "reply_mode": "live", "llm_mode": "price_free_live"}
    monkeypatch.setattr(bw, "collect", lambda now: dict(snap))
    first = bw.run(NOW)
    assert first["alerted"] and len(alerts) == 1
    second = bw.run(NOW + timedelta(minutes=15))
    assert not second["alerted"] and len(alerts) == 1
    snap["provider_sends_24h"] = 3
    third = bw.run(NOW + timedelta(minutes=30))
    assert third["alerted"] and len(alerts) == 2
    assert any(e["event"] == "recovered" for e in third["events"])
    fourth = bw.run(NOW + timedelta(minutes=45))
    assert not fourth["alerted"] and len(alerts) == 2


# -- 2. provider send timing, never a local ledger edit ------------------------------------------------------------------
def test_a_later_updated_timestamp_cannot_make_an_old_send_answer_a_new_inbound():
    inbound = {"id": "i1", "channel": "email", "deal_id": "D1", "at": iso(NOW)}
    old = {"channel": "sms", "deal_id": "D1", "status": "sent",
           "sent_at": iso(NOW - timedelta(minutes=90)), "updated": iso(NOW + timedelta(minutes=5))}
    assert rr.answered_elsewhere(inbound, [old]) is None
    deal = {"actions": {"a": {"kind": "sms_reply", "to": "+16145550100", "status": "sent",
                              "sent_at": iso(NOW - timedelta(minutes=90)), "updated": iso(NOW + timedelta(minutes=5))}}}
    assert rr.answered_by_deal_action(deal, inbound_at=NOW, channel="email", contacts={"+16145550100"}) is None


def test_only_provider_send_timing_answers_and_a_later_updated_alone_does_not():
    inbound = {"id": "i1", "channel": "email", "deal_id": "D1", "at": iso(NOW)}
    updated_only = {"channel": "sms", "deal_id": "D1", "status": "sent", "updated": iso(NOW + timedelta(minutes=5))}
    assert rr.answered_elsewhere(inbound, [updated_only]) is None
    delivered_later = {"channel": "sms", "deal_id": "D1", "status": "delivered",
                       "sent_at": iso(NOW - timedelta(minutes=1)), "delivered_at": iso(NOW + timedelta(minutes=5))}
    assert rr.answered_elsewhere(inbound, [delivered_later]) is None
    accepted = {"channel": "sms", "deal_id": "D1", "status": "sent", "accepted_at": iso(NOW + timedelta(minutes=1))}
    assert rr.answered_elsewhere(inbound, [accepted])


# -- 3. durable cancellation / withdrawal events, not just the Hamilton address ------------------------------------------
def _withdrawal_deal(**event):
    return {"id": "d", "street": "17 Other Street", "stage": "UNDER_CONTRACT", "status": "buyer_confirmed",
            "events": [{"kind": "cancellation", "at": iso(NOW - timedelta(days=1)), **event}]}


def test_a_durable_cancellation_event_withdraws_a_deal_at_any_address():
    deal = _withdrawal_deal(evidence_url="https://example.com/cancellation.pdf")
    record = contract_state.reconcile_deal(deal, NOW)
    assert record and record["reason"] == "cancellation_notice"
    assert deal["stage"] == "DEAD" and deal["status"] == "withdrawn_refund_pending"
    assert "durable cancellation_notice event" in record["evidence"]


def test_a_withdrawal_event_requires_both_a_real_time_and_evidence():
    no_evidence = _withdrawal_deal()
    assert contract_state.reconcile_deal(no_evidence, NOW) is None and no_evidence["stage"] == "UNDER_CONTRACT"
    no_time = {"id": "d", "street": "17 Other Street", "stage": "UNDER_CONTRACT",
               "withdrawal_event": {"kind": "withdrawal", "evidence_url": "https://example.com/w.pdf"}}
    assert contract_state.reconcile_deal(no_time, NOW) is None


def test_an_unrecognised_event_kind_or_a_bare_label_is_not_a_withdrawal():
    wrong = {"id": "d", "street": "17 Other Street", "stage": "UNDER_CONTRACT", "status": "withdrawn",
             "events": [{"kind": "note", "at": iso(NOW), "evidence_url": "https://example.com/x"}]}
    assert contract_state.reconcile_deal(wrong, NOW) is None


def test_the_latest_durable_event_wins_and_a_current_review_still_clears_it():
    deal = {"id": "d", "street": "17 Other Street", "stage": "UNDER_CONTRACT",
            "deal_events": {"1": {"kind": "withdrawal", "at": iso(NOW - timedelta(days=3)),
                                  "evidence_url": "https://example.com/w"},
                            "2": {"kind": "cancellation", "at": iso(NOW - timedelta(days=1)),
                                  "evidence_url": "https://example.com/c"}}}
    record = contract_state.reconcile_deal(deal, NOW)
    assert record["reason"] == "cancellation_notice"
    cleared = {"id": "d", "street": "17 Other Street", "stage": "UNDER_CONTRACT",
               "events": [{"kind": "cancellation", "at": iso(NOW - timedelta(days=1)),
                           "evidence_url": "https://example.com/c"}],
               "withdrawal_cleared": {"cleared_at": iso(NOW), "evidence_url": "https://example.com/reinstated",
                                      "reviewer": "operator", "reason": "listing reinstated"}}
    assert contract_state.reconcile_deal(cleared, NOW) is None and cleared["stage"] == "UNDER_CONTRACT"


def test_the_recorded_hamilton_address_remains_a_protection_of_last_resort():
    deal = {"id": "h", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT"}
    record = contract_state.reconcile_deal(deal, NOW)
    assert record["reason"] == "withdrawal_block" and "withdrawal block" in record["evidence"]


# -- 4. one final gate, used by every production dispatch family ---------------------------------------------------------
def test_gate_blocks_withdrawn_marketing_but_not_an_authorised_notice():
    deal = {"id": "d", "street": "17 Other Street",
            "cancellation_event": {"kind": "cancellation", "at": iso(NOW - timedelta(days=1)),
                                   "evidence_url": "https://example.com/c"}}
    marketing = oa.authorize_email(recipients=["buyer@example.com"], text="Still available", deal=deal,
                                   purpose="marketing")
    assert not marketing.allowed and marketing.code == "deal_withdrawn_or_stopped"
    notice = oa.authorize_email(recipients=["buyer@example.com"], text="Cancellation", deal=deal, purpose="notice",
                                operator=True)
    assert notice.code != "deal_withdrawn_or_stopped"


def test_gate_keeps_stop_and_fails_closed(monkeypatch):
    from engine import send_lockdown
    monkeypatch.setattr(send_lockdown, "sms_block", lambda phone, key: "they asked to stop")
    denied = oa.authorize_sms("+16145550100", body="hello")
    assert not denied.allowed and denied.code == "transport_locked"
    def broken(*_a, **_k):
        raise OSError("state unreadable")
    monkeypatch.setattr(send_lockdown, "email_block", broken)
    failed = oa.authorize_email(recipients=["buyer@example.com"], text="hello")
    assert not failed.allowed and failed.code == "authorization_unavailable"


def test_direct_transport_use_cannot_bypass_the_gate(monkeypatch):
    from engine import sender_pool
    called = []
    monkeypatch.setattr(oa, "authorize_email", lambda *a, **k: called.append(1) or oa.Decision(False, "denied", "test"))
    with pytest.raises(oa.OutboundBlocked):
        sender_pool.smtp_send(object(), type("A", (), {"primary": False})(), lambda: None, kind="cold")
    assert called == [1]


@pytest.mark.parametrize("rel,function", [
    ("engine/desk_dispatch.py", "dispatch"),
    ("engine/auto_negotiator.py", "send_reply"),
    ("engine/agent_outreach.py", "send_smtp"),
    ("engine/sender_pool.py", "smtp_send"),
    ("engine/sms_gateway.py", "send_sms"),
    ("scripts/national_autopilot.py", "send_smtp"),
])
def test_every_production_dispatch_family_reaches_final_authorization(rel, function):
    tree = ast.parse((Path(__file__).resolve().parent.parent / rel).read_text(encoding="utf-8"))
    names = {getattr(node.func, "attr", "") for node in ast.walk(tree) if isinstance(node, ast.Call)}
    assert {"authorize_email", "authorize_sms"} & names


# -- 5. runner hook registration and real dispatch -----------------------------------------------------------------------
def test_every_runner_hook_is_registered_and_has_a_real_launch_path():
    report = production_diagnostics.hook_registration()
    assert report["status"] == "ok", report["issues"]
    assert "business_watchdogs" in report["providers"] and "supply_continuity" in report["providers"]
    assert "money_safety" in report["providers"] and "money_safety_night" in report["providers"]
    assert report["outside_hook_modules"] == [{"module": "scripts/autonomous_brain.py", "dispatch": "systemd"}]
    import scripts.national_autopilot as na
    source = inspect.getsource(na.run_hook)
    assert "hook_modules()" in source and "RUNNER_HOOKS" in source
    assert "--run-hook" in na.hook_argv("business_watchdogs")
    assert "engine/ceo_research_tools.py" in na.HOOK_MODULES and "engine/ceo_research_tools.py" not in na.hook_modules()


def test_the_brain_is_dispatched_by_its_own_systemd_unit():
    service = (Path(__file__).resolve().parent.parent / "deploy/systemd/wholesale-brain.service").read_text(encoding="utf-8")
    assert "scripts/autonomous_brain.py --tick" in service and "RUNNER_HOOKS" not in service


# -- 6. unknown inventory is never healthy --------------------------------------------------------------------------------
def test_an_unavailable_inventory_measurement_is_unknown_not_healthy(tmp_path):
    for path in (tmp_path / "missing.json",):
        report = sc.inventory(path, now=NOW)
        assert report["readable"] is False and report["fresh"] is None
        assert not sc.inventory_known(report) and sc.inventory_status(report) == "unknown"
        assert not sc.inventory_is_healthy(report) and not sc.needs_refill(report)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert sc.inventory_status(sc.inventory(broken, now=NOW)) == "unknown"


def test_a_known_short_inventory_is_not_reported_as_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "TARGET", 100)
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"items": [{"to": "a@example.com", "status": "queued"}]}), encoding="utf-8")
    report = sc.inventory(path, now=NOW)
    assert sc.inventory_known(report) and not sc.inventory_is_healthy(report)


# -- 7. repeated successful empty refills back off without giving up -------------------------------------------------------
def test_repeated_empty_refills_back_off_but_stay_actionable(tmp_path, monkeypatch):
    from engine import desk_state
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path / "state")
    monkeypatch.setattr(sc, "TARGET", 100)
    monkeypatch.setattr(sc, "LOW_WATER", 0.25)
    monkeypatch.setattr(sc, "MIN_REFILL_MINUTES", 60)
    monkeypatch.setattr(sc, "MAX_REFILL_MINUTES", 360)
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"items": [{"to": "a@example.com", "status": "queued"}]}), encoding="utf-8")
    calls = []

    def empty(now):
        calls.append(now)
        return {"ok": True, "added": 0}

    first = sc.tick(NOW, refill=empty, path=path)
    assert first["refilled"] and first["refill_effective"] is False
    assert first["next_attempt_minutes"] == 120
    assert not sc.tick(NOW + timedelta(minutes=30), refill=empty, path=path)["attempted"]
    second = sc.tick(NOW + timedelta(minutes=121), refill=empty, path=path)
    assert second["attempted"] and second["next_attempt_minutes"] == 240
    assert not sc.tick(NOW + timedelta(minutes=300), refill=empty, path=path)["attempted"]
    third = sc.tick(NOW + timedelta(minutes=362), refill=empty, path=path)
    assert third["attempted"] and third["next_attempt_minutes"] == 360
    assert len(calls) == 3


# -- 8. a refill is measured by genuinely new eligible contacts ------------------------------------------------------------
def test_a_refill_is_effective_only_for_genuinely_new_eligible_contacts(tmp_path, monkeypatch):
    from engine import desk_state
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path / "state")
    monkeypatch.setattr(sc, "TARGET", 100)
    monkeypatch.setattr(sc, "LOW_WATER", 0.25)
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"items": [{"to": "a@example.com", "status": "queued"}]}), encoding="utf-8")

    def refill(now):
        path.write_text(json.dumps({"items": [{"to": "a@example.com", "status": "sent"},
                                              {"to": "b@example.com", "status": "queued"}]}), encoding="utf-8")
        return {"ok": True}

    out = sc.tick(NOW, refill=refill, path=path)
    assert out["new_contacts"] == 1 and out["refill_effective"] is True
    saved = json.loads((tmp_path / "state" / "supply_continuity.json").read_text())
    assert saved["empty_streak"] == 0


def test_a_refill_that_adds_no_new_identity_is_not_effective(tmp_path, monkeypatch):
    from engine import desk_state
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path / "state")
    monkeypatch.setattr(sc, "TARGET", 100)
    monkeypatch.setattr(sc, "LOW_WATER", 0.25)
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"items": [{"to": "a@example.com", "status": "queued"}]}), encoding="utf-8")

    def refill(now):
        path.write_text(json.dumps({"items": [{"to": "a@example.com", "status": "queued"}]}), encoding="utf-8")
        return {"ok": True}

    out = sc.tick(NOW, refill=refill, path=path)
    assert out["new_contacts"] == 0 and out["refill_effective"] is False
    assert json.loads((tmp_path / "state" / "supply_continuity.json").read_text())["empty_streak"] == 1


# -- 9. provider delivery evidence versus the internal ledger -------------------------------------------------------------
def test_provider_and_ledger_disagreements_are_named_not_resolved_as_sent():
    audit = de.audit_discrepancies(
        [{"message_id": "ok", "status": "delivered"}, {"message_id": "draft", "status": "sent"},
         {"message_id": "bad", "status": "failed"}, {"message_id": "gone", "status": "sent"}],
        [{"message_id": "ok", "status": "CONFIRMED_SENT"}, {"message_id": "draft", "status": "draft"},
         {"message_id": "bad", "status": "CONFIRMED_SENT"}])
    kinds = {row["key"]: (row["kind"], row["severity"]) for row in audit["discrepancies"]}
    assert "message_id:ok" not in kinds                                # DELIVERED and CONFIRMED_SENT agree
    assert kinds["message_id:draft"] == ("provider_confirmed_ledger_not_sent", "warning")
    assert kinds["message_id:bad"] == ("provider_failed_ledger_sent", "critical")
    assert kinds["message_id:gone"] == ("provider_confirmed_ledger_missing", "warning")
    assert audit["healthy"] is False


def test_an_unknown_or_one_sided_ledger_is_a_discrepancy_and_output_has_no_pii():
    audit = de.audit_discrepancies(
        [{"message_id": "m1", "status": "sent", "to": "private@example.com"}],
        [{"message_id": "m1", "status": "reserved", "to": "private@example.com"}])
    assert audit["discrepancies"][0]["kind"] == "provider_confirmed_ledger_not_sent"
    assert "private@example.com" not in json.dumps(audit)
    assert de.audit_discrepancies([], [])["healthy"] is False


# -- 10. safe read-only diagnostic -----------------------------------------------------------------------------------------
def test_the_diagnostic_reports_every_outcome_without_credentials(monkeypatch):
    monkeypatch.setattr(bw, "collect", lambda now: {"provider_sends_24h": 0, "fresh_leads": None,
                                                    "unanswered": 0, "digest_age_min": 5,
                                                    "pending_approvals": 0})
    monkeypatch.setattr(sc, "inventory", lambda *a, **k: {"readable": False, "known": False, "fresh": None,
                                                          "target": 1200})
    report = production_diagnostics.diagnose(NOW,
                                             provider_records=[{"message_id": "x", "status": "failed"}],
                                             ledger_records=[{"message_id": "x", "status": "CONFIRMED_SENT"}])
    assert report["read_only"] is True and report["status"] == "critical"
    assert report["supply"]["healthy"] is False and report["supply"]["status"] == "unknown"
    assert report["gate"]["withdrawn_marketing_denied"] is True
    assert report["delivery"]["discrepancies"][0]["kind"] == "provider_failed_ledger_sent"
    text = json.dumps(report)
    assert "password" not in text.lower() and "token" not in text.lower()


def test_the_diagnostic_command_reads_evidence_and_never_claims_unknown_as_healthy(tmp_path, capsys, monkeypatch):
    from scripts import production_diagnostic
    monkeypatch.setattr(bw, "collect", lambda now: {"provider_sends_24h": 2, "fresh_leads": 100, "unanswered": 0,
                                                    "queue_age_hours": 1, "pending_approvals": 0,
                                                    "digest_age_min": 5, "reply_mode": "live",
                                                    "llm_mode": "price_free_live"})
    monkeypatch.setattr(sc, "inventory", lambda *a, **k: {"readable": True, "known": True, "fresh": 100,
                                                          "target": 100})
    evidence = tmp_path / "evidence.json"
    evidence.write_text(json.dumps({"provider": [{"message_id": "m", "status": "sent"}],
                                    "ledger": [{"message_id": "m", "status": "CONFIRMED_SENT"}]}), encoding="utf-8")
    assert production_diagnostic.main(["--json", "--evidence", str(evidence)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["delivery"]["status"] == "ok" and report["delivery"]["checked"] == 1
    assert report["hooks"]["status"] == "ok"
