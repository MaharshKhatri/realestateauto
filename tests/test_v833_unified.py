"""Unified v8.3.3/v8.3.4 integration tests combining PR #59, PR #58, and outcome monitoring."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from engine import auto_negotiator as an
from engine import business_watchdogs as bw
from engine import send_lockdown, watchdog_invariants
from engine.sms_gateway import ProviderError, ProviderResult, SMSContact, SMSGateway, SMSGatewayConfig, SMSSuppressed
from scripts import release_health as rh


def test_sms_fallback_checks_config_state_dir_dnc_and_raises_suppressed(tmp_path):
    """Merge check: PR #58's provider-boundary hook must pass state_dir and raise SMSSuppressed for DNC."""
    phone = "+16145550177"
    sender = "+16145550100"
    now = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)

    class Provider:
        def __init__(self, name, *, fail=False, callback=None):
            self.name = name
            self.fail = fail
            self.callback = callback
            self.calls: list[tuple[str, str]] = []

        def send_sms(self, *, to, from_number, body, idempotency_key):
            self.calls.append((to, body))
            if self.callback:
                self.callback()
            if self.fail:
                raise ProviderError(self.name, "synthetic refusal", accepted=False, status_code=400)
            return ProviderResult(provider=self.name, message_id=f"{self.name}-1", status="queued", raw={})

    config = SMSGatewayConfig(state_dir=tmp_path, default_from_number=sender,
                              recipient_daily_cap=3, sender_daily_cap=500)
    contact = SMSContact(phone=phone, timezone="America/New_York", sms_permitted=True,
                         consent_source="synthetic_written_opt_in", business_line=True)
    gateway = SMSGateway(config, primary=None, fallback=None, clock=lambda: now)
    fallback = Provider("twilio")

    def add_raw_dnc():
        # Write directly to sms_compliance.db dnc table (bypassing any in-memory cache) during primary failure.
        con = sqlite3.connect(tmp_path / "sms_compliance.db")
        con.execute("INSERT OR REPLACE INTO dnc(phone, reason, source, created_at) VALUES (?, ?, ?, ?)",
                    (phone, "inbound STOP", "raw_sql_stop", now.isoformat()))
        con.commit()
        con.close()

    primary = Provider("telnyx", fail=True, callback=add_raw_dnc)
    gateway.primary = primary
    gateway.fallback = fallback
    gateway.ledger.upsert_contact(contact, now=now)

    with pytest.raises(SMSSuppressed):
        gateway.send_sms(contact=contact, body="Synthetic unified DNC check",
                         idempotency_key="op-unified-dnc-stop", now=now)
    assert len(primary.calls) == 1
    assert fallback.calls == []


def test_emd_tracker_unreadable_fails_seller_lock_closed(monkeypatch):
    monkeypatch.setenv("SELLER_SIDE_LOCK", "on")
    send_lockdown.reset()
    monkeypatch.setattr(send_lockdown, "_internal", lambda: set())
    monkeypatch.setattr(send_lockdown, "stop_reason", lambda _addrs: "")
    monkeypatch.setattr("engine.deal_ledger.doc", lambda: {"deals": {}})
    monkeypatch.setattr("engine.emd_tracker.load", lambda: (_ for _ in ()).throw(RuntimeError("corrupt emd ledger")))
    assert "unreadable" in send_lockdown.email_block(["title@example.invalid"], primary=False)
    assert send_lockdown.is_seller_side("title@example.invalid") is True
    send_lockdown.reset()


def test_business_watchdogs_always_updates_checked_at_even_without_new_events(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    t1 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    t2 = t1 + timedelta(minutes=20)
    monkeypatch.setattr("engine.desk_alerts.emit", lambda *a, **k: None)
    monkeypatch.setattr(bw, "collect", lambda _now: {
        "provider_sends_24h": 0, "fresh_leads": 0, "queue_age_hours": None,
        "unanswered": 2, "unanswered_age_min": 300.0, "pending_approvals": 9,
        "oldest_approval_hours": 80.0, "digest_age_min": 10.0, "reply_mode": "shadow_approval", "llm_mode": "shadow",
    })
    r1 = bw.run(t1)
    assert r1["alerted"] is True
    r2 = bw.run(t2)
    assert r2["alerted"] is False
    saved = json.loads((tmp_path / "business_watchdogs.json").read_text(encoding="utf-8"))
    assert saved["checked_at"] == t2.isoformat()
    assert saved["status"] == "critical"
    assert saved["active"]["fresh_leads"] == "critical"
    assert saved["last_alert_at"] == t1.isoformat()


def test_release_health_and_watchdog_invariants_reject_stalled_business(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    (tmp_path / "deals_ledger.json").write_text(json.dumps({"deals": {}}), encoding="utf-8")
    now = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(bw, "collect", lambda _now: {
        "provider_sends_24h": 0, "fresh_leads": 0, "queue_age_hours": None,
        "unanswered": 2, "unanswered_age_min": 300.0, "pending_approvals": 9,
        "oldest_approval_hours": 82.0, "digest_age_min": 5.0, "reply_mode": "shadow_approval", "llm_mode": "shadow",
    })
    snap = rh.snapshot(now=now, services=(), timers=(), include_outcomes=True)
    assert snap["status"] != "ok"
    names = {c["name"] for c in snap["checks"]}
    assert {"outcome:provider_sends", "outcome:fresh_leads", "outcome:unanswered", "outcome:approval_age", "outcome_supply"} <= names

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "business_watchdogs.json").write_text(json.dumps({
        "checked_at": (now - timedelta(hours=2)).isoformat(),
        "active": {"fresh_leads": "critical", "provider_sends": "critical"},
        "findings": [{"key": "fresh_leads", "evidence": "zero fresh leads"}],
    }), encoding="utf-8")
    probs = dict(watchdog_invariants.evaluate_hourly_invariants(now, root=tmp_path, spend_summary={}))
    assert "watchdog-stale" in probs
    assert "outcome-fresh_leads" in probs
    assert "outcome-provider_sends" in probs


def test_auto_negotiator_prevents_backup_draft_on_refund_and_buyer_draft_on_jv_pitch(monkeypatch):
    monkeypatch.setattr(an, "TITLE_ADMIN_SPLIT", True)
    # Hamilton-like cancellation/refund thread must classify TITLE_ADMIN (empty draft), never UNDER_CONTRACT backup offer.
    inb_refund = SimpleNamespace(
        text="What we need is a signed termination through the realtor. Once we have that we can work on the release of any EMD. It isn't necessary to send duplicate emails.",
        body="", subject="Re: 2229 Hamilton Ave — receipt and refund status",
        folder="inbox", property_attachments=[],
    )
    v_refund = an.classify(inb_refund, state="OH", track="deal", status="under_contract")
    assert v_refund.scenario == "TITLE_ADMIN" and not v_refund.auto_ok
    assert an.TEMPLATES["TITLE_ADMIN"]("Britney", "2229 Hamilton Ave", "OH") == ""

    # Incoming JV pitch asking for OUR buy box must NOT become Track 1 BUYER_REPLY.
    inb_jv = SimpleNamespace(
        text="Proposed JV terms in plain words: you or your USA entity signs directly as purchaser, and no fee is due if nothing closes. Please share your exact Columbus buy box.",
        body="", subject="Re: Columbus JV deals matched to your buy box",
        folder="inbox", property_attachments=[],
    )
    v_jv = an.classify(inb_jv, state="", track="partner")
    assert v_jv.scenario != "BUYER_REPLY" and not v_jv.auto_ok
