"""v8.3.3 skeptical release-audit regressions.

These tests reproduce defects found in the frozen v8.3.2 candidate at
763b8ae34c6802d5e61ab8efd6b06ec075217883. Every address, number, message id and
provider is synthetic; no provider is contacted and no real message exists.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from types import SimpleNamespace

import pytest

from core.config import settings
from engine import agent_outreach as ao
from engine import business_watchdogs as bw, contract_state, outbound_authorization, send_lockdown, sender_pool
from engine.sms_gateway import (ProviderError, ProviderResult, SMSContact, SMSGateway, SMSGatewayConfig,
                                SMSSuppressed)
from tests.test_agent_outreach import listed, postal  # noqa: F401 - pytest fixtures


def _message() -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "desk@example.invalid"
    msg["To"] = "agent@example.invalid"
    msg["Subject"] = "Synthetic audit note"
    msg.set_content("Synthetic audit note. No real recipient.")
    return msg


def test_national_smtp_rechecks_stop_after_login_before_sending(monkeypatch):
    import scripts.national_autopilot as na
    sent: list[object] = []
    state = {"stop": False}

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, user, password):
            state["stop"] = True

        def send_message(self, msg):
            sent.append(msg)

        def quit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(na.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(send_lockdown, "stop_reason",
                        lambda addrs: "they asked to stop" if state["stop"] else "")
    account = SimpleNamespace(id="pool1", user="synthetic", password="synthetic", primary=False)
    with pytest.raises(na.DispatchBlocked):
        na.send_smtp(_message(), account)
    assert sent == []


def test_sender_pool_rechecks_stop_after_login_before_sending(monkeypatch):
    sent: list[object] = []
    state = {"stop": False}

    class FakeSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, password):
            state["stop"] = True

        def send_message(self, msg):
            sent.append(msg)

    monkeypatch.setattr(send_lockdown, "stop_reason",
                        lambda addrs: "they asked to stop" if state["stop"] else "")
    account = SimpleNamespace(id="pool1", user="synthetic", password="synthetic", primary=False)
    with pytest.raises(outbound_authorization.OutboundBlocked):
        sender_pool.smtp_send(_message(), account, FakeSMTP, kind="cold")
    assert sent == []


def test_agent_outreach_rechecks_stop_after_login_before_sending(db, postal, tmp_path, monkeypatch):  # noqa: F811
    sent: list[object] = []
    state = {"stop": False}

    class FakeSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, password):
            state["stop"] = True

        def send_message(self, msg):
            sent.append(msg)

    monkeypatch.setenv("SMTP_USER", "desk@example.invalid")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "synthetic-app-password")
    monkeypatch.setitem(settings(), "sender_accounts", {})
    monkeypatch.setattr(send_lockdown, "stop_reason",
                        lambda addrs: "they asked to stop" if state["stop"] else "")
    lead, _ = listed(db)
    packet = ao.build_packet(lead, session=db, out_root=tmp_path)
    with pytest.raises(outbound_authorization.OutboundBlocked, match="stop"):
        ao.deliver(packet, session=db, now=datetime(2026, 12, 22, 15, 0), smtp_factory=FakeSMTP)
    assert sent == []


def test_sms_fallback_is_not_called_after_stop_arrives_during_primary_failure(tmp_path):
    phone = "+16145550101"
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
    primary = Provider("telnyx", fail=True,
                       callback=lambda: gateway.ledger.suppress(
                           phone, reason="inbound STOP", source="synthetic_test_stop", now=now))
    gateway.primary = primary
    gateway.fallback = fallback
    gateway.ledger.upsert_contact(contact, now=now)

    with pytest.raises(SMSSuppressed):
        gateway.send_sms(contact=contact, body="Synthetic audit follow-up",
                         idempotency_key="op-synthetic-provider-stop", now=now)
    assert len(primary.calls) == 1
    assert fallback.calls == []


def test_an_older_reinstatement_review_cannot_clear_a_newer_cancellation():
    now = datetime.now(UTC)
    deal = {
        "id": "synthetic-old-clearance",
        "street": "17 Other Street",
        "stage": "UNDER_CONTRACT",
        "status": "buyer_confirmed",
        "events": [{"kind": "cancellation", "at": (now - timedelta(days=1)).isoformat(),
                    "evidence_url": "https://example.invalid/cancellation.pdf"}],
        "withdrawal_cleared": {"cleared_at": (now - timedelta(days=2)).isoformat(),
                               "evidence_url": "https://example.invalid/reinstated.pdf",
                               "reviewer": "synthetic-operator", "reason": "listing reinstated"},
    }
    assert contract_state.withdrawal_reason(deal) == "cancellation_notice"
    record = contract_state.reconcile_deal(deal, now)
    assert record and record["reason"] == "cancellation_notice"
    assert deal["stage"] == "DEAD" and deal["status"] == "withdrawn_refund_pending"


def test_an_explicitly_unreadable_queue_age_is_an_unknown_finding_not_a_pass():
    findings = bw.evaluate({"provider_sends_24h": 1, "fresh_leads": 5, "unanswered": 0,
                            "queue_age_hours": None, "pending_approvals": 0, "digest_age_min": 5,
                            "reply_mode": "live", "llm_mode": "live"})
    keys = {f["key"]: f for f in findings}
    assert keys["queue_age"]["severity"] == "unknown"
    assert keys["queue_age"]["value"] is None


def test_pending_approvals_with_an_unreadable_age_are_not_reported_healthy():
    findings = bw.evaluate({"provider_sends_24h": 1, "fresh_leads": 5, "unanswered": 0,
                            "queue_age_hours": 1, "pending_approvals": 3, "oldest_approval_hours": None,
                            "digest_age_min": 5, "reply_mode": "live", "llm_mode": "live"})
    keys = {f["key"]: f for f in findings}
    assert keys["approval_age"]["severity"] == "unknown"
    assert keys["approval_age"]["value"] is None


def test_an_unreadable_seller_ledger_fails_closed_instead_of_becoming_empty(monkeypatch):
    """A cold cache plus an unreadable deal ledger must not turn every seller into a stranger."""
    monkeypatch.setenv("SELLER_SIDE_LOCK", "on")
    monkeypatch.setattr(send_lockdown, "_CACHE", {"at": 0.0, "set": frozenset(), "degraded": False})
    monkeypatch.setattr(send_lockdown, "_internal", lambda: set())
    monkeypatch.setattr(send_lockdown, "stop_reason", lambda _addrs: "")
    monkeypatch.setattr("engine.deal_ledger.doc", lambda: (_ for _ in ()).throw(RuntimeError("synthetic unreadable ledger")))
    assert "unreadable" in send_lockdown.email_block(["seller@example.invalid"], primary=False)
    assert "unreadable" in send_lockdown.sms_block("+13135550100")
    assert send_lockdown.is_seller_side("seller@example.invalid") is True
