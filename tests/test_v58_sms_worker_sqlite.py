"""v5.8 item 8: the SMS service's "Worker cycle failed (OperationalError)".

Root cause: the lead-sourcing ledger (state/lead_sourcing_cache.db) is shared by the sender's hooks, the capacity orchestrator and the SMS
service's refill worker. It was a rollback-journal SQLite file opened with a 10 s lock wait, and `claim()` / the cache write let
"database is locked" escape, so the refill worker's whole cycle died. The ledger (and the verifier cache) now run WAL with a 30 s busy
wait, a lock makes `claim()` fail closed (no paid call) instead of raising, and the worker alerts only on the 3rd failure in a row.
"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime

import pytest

from engine import email_verifier, free_lead_sourcing as fls, sms_gateway
from engine.sms_gateway import InboundMessage, SMSContact, SMSGateway, SMSGatewayConfig

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
FROM = "+16145550100"
TO = "+16145550101"


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "lead_sourcing_cache.db"
    monkeypatch.setenv("LEAD_SOURCING_DB", str(path))
    return path


def _old_style_ledger(path):
    """The ledger as the old code left it: rollback journal."""
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("CREATE TABLE usage (provider TEXT, month TEXT, calls INTEGER, PRIMARY KEY (provider, month))")
    con.execute("CREATE TABLE cache (key TEXT PRIMARY KEY, at TEXT, value TEXT)")
    con.close()


def test_reproduce_lock_claim_fails_closed_instead_of_raising(ledger, monkeypatch):
    _old_style_ledger(ledger)
    monkeypatch.setattr(fls, "LEDGER_TIMEOUT", 0.2)
    holder = sqlite3.connect(ledger, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")                         # another process mid-write on the old rollback-journal file
    try:
        started = time.monotonic()
        assert fls.claim("hunter", 45, NOW) is False          # was: sqlite3.OperationalError: database is locked
        fls._store("k", {"v": 1}, NOW)                         # was: the same exception after a paid answer
        assert time.monotonic() - started < 5
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert fls.claim("hunter", 45, NOW) is True                # the lock gone, the claim is taken
    assert fls.used("hunter", NOW) == 1


def test_the_ledger_is_converted_to_wal_with_a_long_busy_wait(ledger):
    _old_style_ledger(ledger)
    con = fls._ledger()
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000
    finally:
        con.close()


def test_concurrent_claims_from_many_threads_never_raise_and_never_overrun(ledger):
    errors, results = [], []

    def worker():
        for _ in range(10):
            try:
                results.append(fls.claim("serper", 50, NOW))
            except Exception as exc:                           # pragma: no cover - the failure this test guards against
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sum(results) == 50                                  # exactly the cap, never over it


def test_the_verifier_cache_runs_wal_with_a_busy_wait(tmp_path):
    con = email_verifier._db(tmp_path / "verify.db")
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] >= 30000
    finally:
        con.close()


def test_alert_only_on_the_third_failure_in_a_row_and_names_sqlite_words_only():
    exc = sqlite3.OperationalError("database is locked")
    assert sms_gateway.is_lock_error(exc)
    assert not sms_gateway.is_lock_error(ValueError("locked"))
    assert sms_gateway.worker_failure_alert("refill", exc, 1) == ""
    assert sms_gateway.worker_failure_alert("refill", exc, 2) == ""
    text = sms_gateway.worker_failure_alert("refill", exc, 3)
    assert "database is locked" in text and "refill" in text and "3 cycles" in text
    assert sms_gateway.worker_failure_alert("refill", exc, 4) == ""
    assert sms_gateway.worker_failure_alert("refill", exc, 15)
    other = sms_gateway.worker_failure_alert("cold", RuntimeError("agent@example.com 14 Example Ave"), 3)
    assert "RuntimeError" in other and "example" not in other.lower()


def _gateway(tmp_path):
    class Provider:
        name = "fake"

        def send_sms(self, **_):                               # pragma: no cover - nothing is sent in these tests
            raise AssertionError("no send expected")

    gw = SMSGateway(SMSGatewayConfig(state_dir=tmp_path, default_from_number=FROM, recipient_daily_cap=3, sender_daily_cap=500),
                    primary=Provider(), clock=lambda: NOW)
    gw.ledger.upsert_contact(SMSContact(phone=TO, timezone="America/New_York", sms_permitted=True,
                                        consent_source="synthetic_written_opt_in", business_line=True), now=NOW)
    return gw


def test_inbound_stop_still_suppresses_while_every_worker_fails(tmp_path, monkeypatch):
    from engine import desk_alerts, sms_transport
    import scripts.capacity_orchestrator as co
    from engine import walkthroughs

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sms_transport, "mode", lambda: "a2p_live")
    monkeypatch.setattr(sms_transport, "_live_tick", locked)
    monkeypatch.setattr(co, "refill_sms", locked)
    monkeypatch.setattr(walkthroughs, "backfill", locked)
    monkeypatch.setattr(sms_gateway, "LOCK_RETRY_SECONDS", 0.01)
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: alerts.append(a))

    gw = _gateway(tmp_path)

    class Negotiator:
        async def handle_inbound(self, message):
            return None

    app = sms_gateway.create_app(gw, Negotiator(), run_workers=True)

    async def scenario():
        async with app.router.lifespan_context(app):
            await asyncio.sleep(0.3)                           # the workers fail (and retry) several times meanwhile
            result = gw.receive_inbound(InboundMessage(provider="telnyx", event_id="evt-v58-stop", message_id="msg-v58-stop",
                                                       from_phone=TO, to_phone=FROM, text="STOP", received_at=NOW), now=NOW)
            await asyncio.sleep(0.1)
            return result

    result = asyncio.run(scenario())
    assert result.action == "stop" and result.suppressed is True
    assert gw.ledger.is_suppressed(TO)
    assert alerts, "a worker that keeps failing still raises one SYSTEM-CRITICAL alert"
    assert all("database is locked" in a[2] for a in alerts)
