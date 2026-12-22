"""v8.3.3: production-data regressions caught during pre-deployment audit of v8.3.2 (763b8ae)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from engine import business_watchdogs as bw
from engine import outbound_authorization as oa
from engine import supply_continuity as sc

NOW = datetime(2026, 12, 22, 6, 0, tzinfo=timezone.utc)


def test_sms_provider_sends_reads_desk_sms_and_outbound_deduped_and_excludes_failed_receipts(tmp_path, monkeypatch):
    from engine import sms_transport
    monkeypatch.setattr(sms_transport, "root", lambda: tmp_path)
    db = tmp_path / "sms_compliance.db"
    con = sqlite3.connect(db)
    con.executescript(
        """
        CREATE TABLE desk_sms(id TEXT, phone TEXT, from_number TEXT, day TEXT, at REAL, parts INTEGER, status TEXT, provider_id TEXT);
        CREATE TABLE outbound(idempotency_key TEXT, to_phone TEXT, from_phone TEXT, body_sha256 TEXT, status TEXT,
                              provider TEXT, provider_message_id TEXT, created_at TEXT, updated_at TEXT, error TEXT);
        CREATE TABLE outbox(id TEXT, to_phone TEXT, from_phone TEXT, body TEXT, contact_json TEXT,
                            send_after_utc TEXT, status TEXT, attempts INTEGER, last_error TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE desk_sms_receipt(provider_id TEXT, phone TEXT, status TEXT, errors TEXT);
        """
    )
    recent_ts = (NOW - timedelta(hours=2)).timestamp()
    old_ts = (NOW - timedelta(hours=30)).timestamp()
    recent_iso = (NOW - timedelta(hours=2)).isoformat()
    con.executemany("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,?,?)", [
        ("k1", "+16145550101", "+15134458899", "2026-12-22", recent_ts, 1, "delivered", "prov-1"),
        ("k2", "+16145550102", "+15134458899", "2026-12-22", recent_ts, 1, "sent", "prov-2"),
        ("k3", "+16145550103", "+15134458899", "2026-12-22", recent_ts, 1, "sent", "prov-failed"),
        ("k4", "+16145550104", "+15134458899", "2026-12-20", old_ts, 1, "delivered", "prov-old"),
        ("k5", "+16145550105", "+15134458899", "2026-12-22", recent_ts, 1, "reserved", ""),
    ])
    con.executemany("INSERT INTO outbound VALUES (?,?,?,?,?,?,?,?,?,?)", [
        ("k1", "+16145550101", "+15134458899", "h1", "sent", "telnyx", "prov-1", recent_iso, recent_iso, None),
        ("k6", "+16145550106", "+15134458899", "h6", "sent", "telnyx", "prov-6", recent_iso, recent_iso, None),
    ])
    con.execute("INSERT INTO desk_sms_receipt VALUES ('prov-failed', '+16145550103', 'delivery_failed', '40002')")
    con.commit()
    con.close()
    assert bw._sms_provider_sends(NOW) == 3  # prov-1 (deduped), prov-2, prov-6


def test_supply_inventory_excludes_held_skipped_stale_and_sent_email_queue_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("FRESHNESS_MAX_AGE_HOURS", "72")
    monkeypatch.setattr(sc, "TARGET", 1200)
    q = tmp_path / "national_send_queue.json"
    st = tmp_path / "national_send_state.json"
    fresh_ts = (NOW - timedelta(hours=12)).isoformat()
    stale_ts = (NOW - timedelta(hours=96)).isoformat()
    q.write_text(json.dumps({
        "freshness_required_on": "2026-12-22",
        "skip": ["skip-me"],
        "hold": ["hold-me"],
        "items": [
            {"id": "ok-1", "to": "fresh@example.com", "status": "queued", "freshness_checked": fresh_ts, "added": fresh_ts},
            {"id": "stale-1", "to": "stale@example.com", "status": "queued", "freshness_checked": stale_ts},
            {"id": "unchecked-1", "to": "unchecked@example.com", "status": "queued"},
            {"id": "flag-1", "to": "flagged@example.com", "status": "queued", "freshness_hold": True},
            {"id": "hold-me", "to": "held@example.com", "status": "queued", "freshness_checked": fresh_ts},
            {"id": "skip-me", "to": "skip@example.com", "status": "queued", "freshness_checked": fresh_ts},
            {"id": "already-sent", "to": "sent@example.com", "status": "queued", "freshness_checked": fresh_ts},
            {"id": "dnc-1", "to": "dnc@example.com", "status": "queued", "freshness_checked": fresh_ts},
            {"id": "sms-hold", "to": "smshold@example.com", "status": "held_v822_restart"},
            {"id": "voip-skip", "to": "voip@example.com", "status": "skipped_voip"},
            {"id": "upgraded-1", "to": "up@example.com", "status": "upgraded"},
        ],
    }), encoding="utf-8")
    st.write_text(json.dumps({
        "sends": [{"item": "already-sent", "to": "sent@example.com"}],
        "do_not_contact": ["dnc@example.com"],
        "bounced": {},
    }), encoding="utf-8")
    inv = sc.inventory(q, now=NOW)
    assert inv["readable"] is True and inv["fresh"] == 1
    assert inv["contacted"] == 1
    assert inv["held"] == 1
    assert inv["freshness_held"] == 3
    assert inv["skipped"] == 5
    assert sc.inventory_status(inv) == "critical" or sc.inventory_status(inv) == "low"


def test_supply_default_stage_path_targets_email_queue_not_sms_copy_paste_queue(monkeypatch):
    monkeypatch.delenv("NATIONAL_AUTOPILOT_QUEUE", raising=False)
    assert sc.stage_path().name == "national_send_queue.json"


def test_authorize_sms_enforces_dnc_even_for_operator_and_fails_closed_on_corrupt_db(tmp_path):
    db = tmp_path / "sms_compliance.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE dnc(phone TEXT PRIMARY KEY, reason TEXT, source TEXT, created_at TEXT)")
    con.execute("INSERT INTO dnc VALUES ('+16145550199', 'stop', 'sms', ?)", (NOW.isoformat(),))
    con.commit()
    con.close()
    denied = oa.authorize_sms("+16145550199", key="op-123", body="Follow up", operator=True, state_dir=tmp_path)
    assert not denied.allowed and denied.code == "suppressed"
    allowed = oa.authorize_sms("+16145550100", key="op-124", body="Follow up", operator=True, state_dir=tmp_path)
    assert allowed.allowed

    bad_dir = tmp_path / "corrupt"
    bad_dir.mkdir()
    (bad_dir / "sms_compliance.db").write_bytes(b"not a sqlite database")
    closed = oa.authorize_sms("+16145550100", key="auto-1", body="Follow up", state_dir=bad_dir)
    assert not closed.allowed and closed.code == "suppressed"


def test_auto_negotiator_street_suffix_normalization_blocks_withdrawn_deal_for_gate(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from engine import auto_negotiator as an, deal_ledger, send_lockdown

    withdrawn = {
        "id": deal_ledger.identifier("17 Oak Ave", "OH"),
        "street": "17 Oak Ave",
        "state": "OH",
        "stage": "UNDER_CONTRACT",
        "withdrawal_event": {
            "kind": "cancellation",
            "at": (NOW - timedelta(days=1)).isoformat(),
            "evidence_url": "https://example.com/cancel.pdf",
        },
    }
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": {withdrawn["id"]: withdrawn}})
    monkeypatch.setattr(an, "check_reply", lambda *a, **k: an.ReplyResult(True))
    monkeypatch.setattr(an, "already_answered", lambda *a, **k: "")
    monkeypatch.setattr(an, "build_reply_message", lambda *a, **k: (SimpleNamespace(get_all=lambda *x: []), "<m1@test>"))
    monkeypatch.setattr(send_lockdown, "operator_active", lambda: False)
    sent = []
    fake_io = SimpleNamespace(
        account=lambda m: SimpleNamespace(primary=False, user="pool5@example.com", password="x"),
        send=lambda *a, **k: sent.append(1),
    )
    inb = SimpleNamespace(
        mailbox="pool5", sender="buyer@example.com", sender_name="", subject="Re: 17 Oak Avenue",
        message_id="<in1@test>", date=NOW, text="Still available?", folder="inbox", uid=1, references=[],
    )
    res = an.send_reply(
        inb, "Checking on this for you.", io=fake_io, st={}, idx=SimpleNamespace(), now=NOW,
        auto=True, rec_override={"street": "17 Oak Avenue", "state": "OH"}, state="OH",
    )
    assert not res.ok and not sent
    assert any("withdrawn" in p.lower() for p in res.problems)
