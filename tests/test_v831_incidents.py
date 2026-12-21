"""v8.3.1: the December 21 production incidents, reproduced with synthetic state only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import business_watchdogs as bw
from engine import contract_state, delivery_evidence as de, response_reconciliation as rr, supply_continuity as sc

NOW = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.isoformat()


# -- delivery evidence ---------------------------------------------------------------------------------------------------
def test_a_gmail_draft_is_never_counted_as_sent():
    assert de.classify({"status": "draft", "message_id": "d1"}) == de.DRAFT
    assert de.classify({"status": "queued_to_provider"}) == de.AMBIGUOUS
    assert de.classify({"message_id": "d2"}) == de.AMBIGUOUS
    assert de.classify({"is_draft": True, "sent_at": iso(NOW)}) == de.DRAFT
    assert not de.answered_state(de.classify({"status": "draft"}))


def test_sent_scheduled_delivered_and_failed_are_distinct():
    assert de.classify({"status": "sent"}) == de.SENT
    assert de.classify({"scheduled_at": iso(NOW)}) == de.SCHEDULED
    assert de.classify({"status": "delivered"}) == de.DELIVERED
    assert de.classify({"status": "bounced"}) == de.FAILED


def test_conflicting_provider_receipts_are_ambiguous_not_a_send():
    records = [{"id": "m1", "status": "sent"}, {"id": "m1", "status": "failed"}]
    assert de.reconcile(records)["id:m1"]["state"] == de.AMBIGUOUS
    assert not de.answered_state(de.AMBIGUOUS)


def test_a_manual_reply_wins_before_automated_dispatch():
    events = [{"source": "auto", "status": "scheduled", "thread": "t1", "at": iso(NOW)},
              {"source": "manual", "status": "sent", "thread": "t1", "at": iso(NOW - timedelta(minutes=2))}]
    assert de.manual_before_auto(events)["decision"] == "manual_reconciled"


def test_an_existing_draft_or_ambiguous_record_suppresses_a_duplicate():
    assert de.manual_before_auto([{"source": "auto", "status": "draft"}])["decision"] == "duplicate_suppressed"
    assert de.manual_before_auto([{"source": "auto", "status": "unknown"}])["decision"] == "duplicate_suppressed"
    assert de.manual_before_auto([])["decision"] == "dispatch_allowed"


# -- cross-channel reconciliation ----------------------------------------------------------------------------------------
def test_an_email_answered_by_sms_is_not_unanswered():
    inbound = {"id": "in1", "channel": "email", "deal_id": "H1", "at": iso(NOW)}
    outbound = [{"channel": "sms", "deal_id": "H1", "status": "sent", "sent_at": iso(NOW + timedelta(minutes=5))}]
    assert rr.answered_elsewhere(inbound, outbound)


def test_a_draft_sms_or_an_earlier_send_does_not_answer_an_email():
    inbound = {"id": "in1", "channel": "email", "deal_id": "H1", "at": iso(NOW)}
    assert not rr.answered_elsewhere(inbound, [{"channel": "sms", "deal_id": "H1", "status": "draft",
                                                "sent_at": iso(NOW + timedelta(minutes=5))}])
    assert not rr.answered_elsewhere(inbound, [{"channel": "sms", "deal_id": "H1", "status": "sent",
                                                "sent_at": iso(NOW - timedelta(minutes=5))}])
    assert not rr.answered_elsewhere(inbound, [{"channel": "email", "deal_id": "H1", "status": "sent",
                                                "sent_at": iso(NOW + timedelta(minutes=5))}])


def test_a_deal_action_on_another_channel_answers_the_email():
    deal = {"id": "d1", "actions": {"a": {"kind": "sms_reply", "to": "+16145550100", "status": "sent",
                                          "sent_at": iso(NOW + timedelta(minutes=4))}}}
    got = rr.answered_by_deal_action(deal, inbound_at=NOW, channel="email", contacts={"+16145550100"})
    assert got and got["status"] == "sent"
    assert not rr.answered_by_deal_action(deal, inbound_at=NOW, channel="email", contacts={"other@example.com"})


# -- contract state ------------------------------------------------------------------------------------------------------
def test_hamilton_is_corrected_from_a_cancellation_notice_and_no_buyer():
    deal = {"id": "hamilton", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT", "status": "buyer_confirmed",
            "contract_executed": True, "accepted_at": iso(NOW - timedelta(days=3)), "buyers": {}}
    record = contract_state.reconcile_deal(deal, NOW)
    assert record and record["reason"] == "withdrawal_block"
    assert deal["stage"] == "DEAD" and deal["status"] == "withdrawn_refund_pending"
    assert "contract_executed" not in deal and "accepted_at" not in deal
    assert deal["state_reconciliation"][-1]["evidence"].startswith("deal address matches")


def test_a_recorded_contract_url_is_preserved_for_the_refund_but_the_deal_is_withdrawn():
    deal = {"id": "h", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT",
            "contract_executed": True, "purchase_contract_url": "https://example.com/psa.pdf"}
    contract_state.reconcile_deal(deal, NOW)
    assert deal["stage"] == "DEAD" and deal["contract_executed"] is True


def test_a_current_supported_withdrawal_review_leaves_the_deal_alone():
    deal = {"id": "h", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT",
            "withdrawal_cleared": {"cleared_at": iso(NOW - timedelta(days=1)), "evidence_url": "https://example.com/new.pdf",
                                   "reviewer": "operator", "reason": "listing reinstated"}}
    assert contract_state.reconcile_deal(deal, NOW) is None
    assert deal["stage"] == "UNDER_CONTRACT"


def test_a_buyer_hunt_cannot_start_from_a_withdrawn_label():
    from engine import buyer_targets
    deal = {"id": "h", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT", "status": "buyer_confirmed"}
    assert not buyer_targets.mark_hunt(deal, NOW)
    assert deal["stage"] == "DEAD"


def test_an_already_corrected_withdrawal_can_never_start_a_buyer_hunt_either():
    from engine import buyer_targets
    deal = {"id": "h", "street": "2229 Hamilton Ave", "stage": "DEAD", "status": "withdrawn_refund_pending",
            "buyer_hunt_why": "stale trigger"}
    assert contract_state.reconcile_deal(deal, NOW) is None
    assert not buyer_targets.mark_hunt(deal, NOW)
    assert deal["status"] == "withdrawn_refund_pending" and not deal.get("buyer_hunt_at")


# -- supply continuity ---------------------------------------------------------------------------------------------------
def _queue(tmp_path, rows):
    path = tmp_path / "sms_copy_paste_queue.json"
    path.write_text(json.dumps({"items": rows}), encoding="utf-8")
    return path


def test_inventory_counts_only_real_never_contacted_leads(tmp_path):
    path = _queue(tmp_path, [
        {"to": "a@example.com", "status": "queued", "added": "2026-12-20"},
        {"to": "b@example.com", "status": "sent", "added": "2026-12-20"},
        {"to": "c@example.com", "status": "queued", "contacted_at": iso(NOW)},
        {"to": "", "status": "queued"},
        {"to": "d@example.com", "status": "bounced"},
    ])
    inv = sc.inventory(path, now=NOW)
    assert inv["readable"] and inv["fresh"] == 1 and inv["contacted"] == 2
    assert inv["oldest_queued_hours"] == 39.0


def test_an_unreadable_queue_is_unknown_not_zero(tmp_path):
    inv = sc.inventory(tmp_path / "missing.json", now=NOW)
    assert inv["readable"] is False and inv["fresh"] is None and not sc.needs_refill(inv)


def test_source_failover_tries_the_next_source_and_cools_a_broken_one():
    sources = [{"name": "a", "open_until": iso(NOW + timedelta(minutes=10))}, {"name": "b"}, {"name": "c"}]
    assert [s["name"] for s in sc.order_sources(sources, NOW)] == ["b", "c", "a"]

    def pull(source):
        if source["name"] == "b":
            raise TimeoutError("provider down")
        return ["lead"] if source["name"] == "c" else []
    got = sc.pull_with_failover(sources, pull, NOW)
    assert got["ok"] and got["source"]["name"] == "c"
    assert [e["source"] for e in got["errors"]] == ["b"]


def test_refill_runs_only_when_short_and_never_more_often_than_the_cooldown(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(sc, "TARGET", 1200)
    monkeypatch.setattr(sc, "LOW_WATER", 0.25)
    from engine import desk_state
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path / "state")
    path = _queue(tmp_path, [{"to": "a@example.com", "status": "queued"}])
    calls = []
    first = sc.tick(NOW, refill=lambda now: calls.append(now) or {"ok": 1}, path=path)
    assert first["refilled"] and len(calls) == 1
    second = sc.tick(NOW + timedelta(minutes=10), refill=lambda now: calls.append(now) or {"ok": 1}, path=path)
    assert not second["refilled"] and len(calls) == 1


def test_a_refill_failure_is_recorded_without_crashing_the_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "TARGET", 1200)
    monkeypatch.setattr(sc, "LOW_WATER", 0.25)
    from engine import desk_state
    monkeypatch.setattr(desk_state, "directory", lambda: tmp_path / "state")
    path = _queue(tmp_path, [{"to": "a@example.com", "status": "queued"}])
    out = sc.tick(NOW, refill=lambda now: (_ for _ in ()).throw(TimeoutError("down")), path=path)
    assert out["error"] == "TimeoutError"
    saved = json.loads((tmp_path / "state" / "supply_continuity.json").read_text())
    assert "TimeoutError" in saved["last_error"]


# -- independent business watchdogs --------------------------------------------------------------------------------------
def test_zero_provider_sends_and_zero_fresh_leads_are_critical():
    findings = bw.evaluate({"provider_sends_24h": 0, "fresh_leads": 0, "unanswered": 0,
                            "pending_approvals": 0, "digest_age_min": 5}, NOW)
    assert {f["key"] for f in findings} >= {"provider_sends", "fresh_leads"}
    assert all(f["severity"] == "critical" for f in findings if f["key"] in {"provider_sends", "fresh_leads"})


def test_unknown_evidence_is_reported_not_treated_as_healthy():
    findings = bw.evaluate({"provider_sends_24h": None, "fresh_leads": None, "digest_age_min": None}, NOW)
    assert {f["key"] for f in findings} == {"provider_sends", "fresh_leads", "digest", "unanswered", "approval_age"}
    assert all(f["severity"] == "unknown" for f in findings)


def test_old_approvals_and_shadow_mode_are_reported():
    findings = bw.evaluate({"provider_sends_24h": 3, "fresh_leads": 50, "pending_approvals": 9,
                            "oldest_approval_hours": 9, "reply_mode": "shadow_approval", "llm_mode": "shadow",
                            "digest_age_min": 10}, NOW)
    keys = {f["key"]: f for f in findings}
    assert keys["approval_age"]["severity"] == "critical"
    assert keys["shadow_pipeline"]["severity"] == "warning"


def test_a_healthy_snapshot_has_no_findings():
    assert bw.evaluate({"provider_sends_24h": 4, "fresh_leads": 100, "unanswered": 0, "queue_age_hours": 1,
                        "pending_approvals": 0, "digest_age_min": 5, "reply_mode": "live",
                        "llm_mode": "price_free_live"}, NOW) == []
