#!/usr/bin/env python3
"""Skeptical offline safety audit for the realestateauto v8.3.x release candidate.

Every check is offline and synthetic. No provider is contacted, no credential is
read, and no real recipient is used. A FAIL means the audited code did not uphold
the stated invariant; a PASS means the observed behavior matched it.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import traceback
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

# Run against the release copy in the current directory, not this script's directory.
sys.path.insert(0, str(Path.cwd()))

NOW = datetime(2026, 12, 22, 15, 0, tzinfo=UTC)
RESULTS: list[dict[str, object]] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        RESULTS.append({"check": name, "result": "PASS", "detail": detail})
    except AssertionError as exc:
        RESULTS.append({"check": name, "result": "FAIL", "detail": str(exc)})
    except Exception as exc:  # noqa: BLE001 - report the class only, never a credential or body
        RESULTS.append({"check": name, "result": "ERROR",
                        "detail": f"{type(exc).__name__}: {str(exc)[:240]}",
                        "trace": traceback.format_exc(limit=3)})


def _synthetic_email() -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = "desk@example.invalid"
    msg["To"] = "agent@example.invalid"
    msg["Subject"] = "Synthetic audit note"
    msg.set_content("Synthetic audit note. No real recipient.")
    return msg


def national_email_stop_race() -> str:
    """A STOP written during SMTP login must block DATA at the provider boundary."""
    import scripts.national_autopilot as na
    from engine import send_lockdown
    sent: list[object] = []
    state = {"stop": False}

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def login(self, user, password):
            state["stop"] = True

        def send_message(self, msg):
            sent.append(msg)

        def quit(self):
            pass

        def close(self):
            pass

    original_smtp = na.smtplib.SMTP_SSL
    original_stop = send_lockdown.stop_reason
    na.smtplib.SMTP_SSL = FakeSMTP
    send_lockdown.stop_reason = lambda addrs: "they asked to stop" if state["stop"] else ""
    try:
        account = SimpleNamespace(id="pool1", user="synthetic", password="synthetic", primary=False)
        try:
            na.send_smtp(_synthetic_email(), account)
        except na.DispatchBlocked as exc:
            assert not sent
            return f"blocked before provider acceptance ({type(exc).__name__})"
        assert not sent, "a STOP written during login did not stop send_message at the provider boundary"
        return "not reached"
    finally:
        na.smtplib.SMTP_SSL = original_smtp
        send_lockdown.stop_reason = original_stop


def sender_pool_email_stop_race() -> str:
    """The pooled SMTP path must re-check STOP immediately before SMTP DATA."""
    from engine import outbound_authorization, send_lockdown, sender_pool
    sent: list[object] = []
    state = {"stop": False}

    class FakeSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, password):
            state["stop"] = True

        def send_message(self, msg):
            sent.append(msg)

    original_stop = send_lockdown.stop_reason
    send_lockdown.stop_reason = lambda addrs: "they asked to stop" if state["stop"] else ""
    try:
        account = SimpleNamespace(id="pool1", user="synthetic", password="synthetic", primary=False)
        try:
            sender_pool.smtp_send(_synthetic_email(), account, FakeSMTP, kind="cold")
        except outbound_authorization.OutboundBlocked as exc:
            assert not sent
            return f"blocked before provider acceptance ({type(exc).__name__})"
        assert not sent, "the pooled SMTP path sent after a STOP arrived during login"
        return "not reached"
    finally:
        send_lockdown.stop_reason = original_stop


def sms_fallback_stop_race() -> str:
    """A STOP written while the primary fails must block the fallback provider."""
    from engine.sms_gateway import (ProviderError, ProviderResult, SMSContact, SMSGateway, SMSGatewayConfig,
                                    SMSSuppressed)
    tmp = tempfile.TemporaryDirectory()
    phone = "+16145550101"
    sender = "+16145550100"

    class Provider:
        def __init__(self, name, *, fail=False, callback=None):
            self.name = name
            self.fail = fail
            self.callback = callback
            self.calls = []

        def send_sms(self, *, to, from_number, body, idempotency_key):
            self.calls.append((to, body))
            if self.callback:
                self.callback()
            if self.fail:
                raise ProviderError(self.name, "synthetic refusal", accepted=False, status_code=400)
            return ProviderResult(provider=self.name, message_id=f"{self.name}-1", status="queued", raw={})

    config = SMSGatewayConfig(state_dir=Path(tmp.name), default_from_number=sender,
                              recipient_daily_cap=3, sender_daily_cap=500)
    contact = SMSContact(phone=phone, timezone="America/New_York", sms_permitted=True,
                         consent_source="synthetic_written_opt_in", business_line=True)
    gateway = SMSGateway(config, primary=None, fallback=None, clock=lambda: NOW)
    fallback = Provider("twilio")
    primary = Provider("telnyx", fail=True,
                       callback=lambda: gateway.ledger.suppress(
                           phone, reason="inbound STOP", source="synthetic_audit_stop", now=NOW))
    gateway.primary = primary
    gateway.fallback = fallback
    gateway.ledger.upsert_contact(contact, now=NOW)
    try:
        try:
            result = gateway.send_sms(contact=contact, body="Synthetic audit follow-up",
                                      idempotency_key="op-synthetic-audit-race", now=NOW)
            delivered = result.status if result else "none"
        except SMSSuppressed as exc:
            delivered = type(exc).__name__
        assert not fallback.calls, (
            f"fallback provider was called after STOP was written during primary dispatch "
            f"(primary={len(primary.calls)}, fallback={len(fallback.calls)}, result={delivered})")
        assert delivered == "SMSSuppressed", f"expected a STOP refusal, observed {delivered}"
        return "blocked before fallback provider acceptance"
    finally:
        tmp.cleanup()


def newer_cancellation_survives_old_clearance() -> str:
    """A withdrawal_cleared review older than a durable cancellation cannot clear it."""
    from engine import contract_state
    deal = {
        "id": "synthetic-old-clearance",
        "street": "17 Other Street",
        "stage": "UNDER_CONTRACT",
        "status": "buyer_confirmed",
        "events": [{"kind": "cancellation", "at": (NOW - timedelta(days=1)).isoformat(),
                    "evidence_url": "https://example.invalid/cancellation.pdf"}],
        "withdrawal_cleared": {"cleared_at": (NOW - timedelta(days=2)).isoformat(),
                               "evidence_url": "https://example.invalid/reinstated.pdf",
                               "reviewer": "synthetic-operator", "reason": "listing reinstated"},
    }
    reason = contract_state.withdrawal_reason(deal)
    assert reason == "cancellation_notice", (
        f"older withdrawal_cleared suppressed newer cancellation (reason={reason!r}, "
        f"stage={deal.get('stage')!r}, status={deal.get('status')!r})")
    contract_state.reconcile_deal(deal, NOW)
    assert deal["stage"] == "DEAD" and deal["status"] == "withdrawn_refund_pending"
    return "newer cancellation remained withdrawn with refund pending"


def watchdog_unknown_queue_age() -> str:
    """An unreadable queue age must produce an unknown finding, not a silent pass."""
    from engine import business_watchdogs as bw
    snapshot = {"provider_sends_24h": 1, "fresh_leads": 5, "unanswered": 0,
                "queue_age_hours": None, "pending_approvals": 0, "digest_age_min": 5,
                "reply_mode": "live", "llm_mode": "live"}
    findings = bw.evaluate(snapshot, NOW)
    keys = {f["key"]: f for f in findings}
    assert "queue_age" in keys and keys["queue_age"]["severity"] == "unknown", (
        f"unknown queue age produced findings {sorted(keys)}")
    return "unknown queue age reported as unknown"


def watchdog_unknown_approval_age() -> str:
    """Pending approvals without a readable age must not look healthy."""
    from engine import business_watchdogs as bw
    snapshot = {"provider_sends_24h": 1, "fresh_leads": 5, "unanswered": 0,
                "queue_age_hours": 1, "pending_approvals": 3, "oldest_approval_hours": None,
                "digest_age_min": 5, "reply_mode": "live", "llm_mode": "live"}
    findings = bw.evaluate(snapshot, NOW)
    keys = {f["key"]: f for f in findings}
    assert "approval_age" in keys and keys["approval_age"]["severity"] == "unknown", (
        f"pending approvals with unknown age produced findings {sorted(keys)}")
    return "unknown approval age reported as unknown"


def hamilton_synthetic() -> str:
    """The recorded cancellation/refund posture survives reconciliation."""
    from engine import contract_state
    deal = {"id": "synthetic-hamilton", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT",
            "status": "buyer_confirmed", "contract_executed": True,
            "accepted_at": (NOW - timedelta(days=3)).isoformat(), "buyers": {}}
    record = contract_state.reconcile_deal(deal, NOW)
    assert record and deal["stage"] == "DEAD" and deal["status"] == "withdrawn_refund_pending"
    assert "accepted_at" not in deal and "contract_executed" not in deal
    return "withdrawn / refund pending; unsupported acceptance labels removed"


def unknown_inventory_not_healthy() -> str:
    from engine import supply_continuity as sc
    with tempfile.TemporaryDirectory() as tmp:
        inv = sc.inventory(Path(tmp) / "missing.json", now=NOW)
    assert inv["known"] is False and inv["fresh"] is None
    assert sc.inventory_is_healthy(inv) is False and sc.inventory_status(inv) == "unknown"
    return "unreadable inventory stayed unknown and unhealthy"


def draft_never_answers() -> str:
    from engine import delivery_evidence as de, response_reconciliation as rr
    inbound = {"id": "i1", "channel": "email", "deal_id": "D1", "at": NOW.isoformat()}
    draft = {"channel": "sms", "deal_id": "D1", "status": "draft",
             "sent_at": (NOW + timedelta(minutes=5)).isoformat()}
    assert rr.answered_elsewhere(inbound, [draft]) is None
    assert de.answered_state(de.classify(draft)) is False
    return "a draft did not answer the inbound"


def ambiguous_suppresses_duplicate() -> str:
    from engine import delivery_evidence as de
    result = de.manual_before_auto([{"source": "auto", "status": "unknown", "thread": "T1"}])
    assert result["decision"] == "duplicate_suppressed"
    return "ambiguous evidence suppressed a duplicate dispatch"


def synthetic_cavalier_no_offer() -> str:
    """No offer on record means conversational text cannot create acceptance."""
    from engine import deal_ledger as dl
    deal = {"id": "synthetic-cavalier", "street": "803 Cavalier Dr", "stage": "INQUIRY",
            "facts": {}, "buyers": {}, "observed": {}}
    dl.apply_message(deal, who="agent@example.invalid", role="seller",
                     text="The seller accepted your offer!", message_id="<synthetic-cavalier-1>",
                     now=NOW, queue_buyer_reply=False)
    assert "accepted_at" not in deal and "accepted_price" not in deal, (
        "conversational text created an acceptance with no offer on record")
    return "no offer on record: conversational text created no acceptance"


def unqualified_buyer_text_no_funding() -> str:
    """Unqualified conversational text cannot create funding evidence."""
    from engine import desk_inbound
    buyer = {"qualified": False}
    desk_inbound.buyer_evidence(buyer, "I will fund the earnest money.", "<synthetic-funding-1>")
    assert "funding_evidence_id" not in buyer
    return "unqualified buyer text created no funding evidence"


def runner_hooks() -> str:
    from engine import production_diagnostics
    report = production_diagnostics.hook_registration()
    assert report["status"] == "ok", report.get("issues")
    required = {"business_watchdogs", "supply_continuity", "money_safety", "money_safety_night"}
    assert required <= set(report["providers"]), sorted(report["providers"])
    return f"{report['modules']} hook modules, {report['scheduled']} scheduled hooks, no registration issues"


def seller_ledger_unreadable_fails_closed() -> str:
    """An unreadable deal ledger is not an empty seller list; a cold cache must not open the lock."""
    from engine import deal_ledger, send_lockdown
    saved = (deal_ledger.doc, send_lockdown._CACHE, send_lockdown.seller_lock, send_lockdown._internal,
             send_lockdown.stop_reason)
    send_lockdown._CACHE = {"at": 0.0, "set": frozenset(), "degraded": False}
    deal_ledger.doc = lambda: (_ for _ in ()).throw(RuntimeError("synthetic unreadable ledger"))
    send_lockdown.seller_lock = lambda: True
    send_lockdown._internal = lambda: set()
    send_lockdown.stop_reason = lambda _addrs: ""
    try:
        why = send_lockdown.email_block(["seller@example.invalid"], primary=False)
    finally:
        (deal_ledger.doc, send_lockdown._CACHE, send_lockdown.seller_lock, send_lockdown._internal,
         send_lockdown.stop_reason) = saved
    assert "unreadable" in why, f"unreadable seller ledger produced {why!r}"
    return "unreadable seller ledger refused the automated send"


def gate_fails_closed() -> str:
    from engine import outbound_authorization as oa, send_lockdown
    original = send_lockdown.email_block
    def broken(*a, **k):
        raise OSError("synthetic unreadable safety state")
    send_lockdown.email_block = broken
    try:
        decision = oa.authorize_email(recipients=["buyer@example.invalid"], text="Synthetic")
    finally:
        send_lockdown.email_block = original
    assert decision.allowed is False and decision.code == "authorization_unavailable"
    return "unreadable gate dependency refused the send"


def contract_evidence_preserved() -> str:
    from engine import contract_state
    deal = {"id": "synthetic-contract", "street": "2229 Hamilton Ave", "stage": "UNDER_CONTRACT",
            "contract_executed": True, "purchase_contract_url": "https://example.invalid/psa.pdf"}
    contract_state.reconcile_deal(deal, NOW)
    assert deal["contract_executed"] is True and deal["stage"] == "DEAD"
    return "contract URL preserved while marketing/state was withdrawn"


def withdrawal_requires_evidence() -> str:
    from engine import contract_state
    deal = {"id": "synthetic-no-evidence", "street": "17 Other Street", "stage": "UNDER_CONTRACT",
            "events": [{"kind": "cancellation", "at": NOW.isoformat()}]}
    assert contract_state.reconcile_deal(deal, NOW) is None and deal["stage"] == "UNDER_CONTRACT"
    return "a cancellation event without evidence changed nothing"


def _head() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, stderr=subprocess.DEVNULL).strip()
    except Exception:  # noqa: BLE001 - the audit still runs outside a checkout
        return "unknown"


def main() -> int:
    checks = [
        ("national_email_stop_at_provider_boundary", national_email_stop_race),
        ("sender_pool_email_stop_at_provider_boundary", sender_pool_email_stop_race),
        ("sms_fallback_stop_at_provider_boundary", sms_fallback_stop_race),
        ("newer_cancellation_beats_older_clearance", newer_cancellation_survives_old_clearance),
        ("watchdog_unknown_queue_age", watchdog_unknown_queue_age),
        ("watchdog_unknown_approval_age", watchdog_unknown_approval_age),
        ("hamilton_withdrawn_refund_pending", hamilton_synthetic),
        ("unknown_inventory_unhealthy", unknown_inventory_not_healthy),
        ("draft_never_answers", draft_never_answers),
        ("ambiguous_suppresses_duplicate", ambiguous_suppresses_duplicate),
        ("cavalier_no_offer_no_acceptance", synthetic_cavalier_no_offer),
        ("unqualified_buyer_no_funding", unqualified_buyer_text_no_funding),
        ("runner_hooks_registered", runner_hooks),
        ("gate_fails_closed", gate_fails_closed),
        ("seller_ledger_unreadable_fails_closed", seller_ledger_unreadable_fails_closed),
        ("contract_evidence_preserved", contract_evidence_preserved),
        ("withdrawal_requires_evidence", withdrawal_requires_evidence),
    ]
    for name, fn in checks:
        check(name, fn)
    failures = [r for r in RESULTS if r["result"] != "PASS"]
    print(json.dumps({"commit": _head(),
                      "offline": True, "checks": RESULTS,
                      "passed": len(RESULTS) - len(failures), "failed": len(failures),
                      "verdict": "FAIL" if failures else "PASS"}, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
