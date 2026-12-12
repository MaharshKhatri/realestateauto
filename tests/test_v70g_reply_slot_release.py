"""2026-12-12: a reply whose first try a local gate refused (desk_sms 'rejected') was never freed, so every retry waited out the
reply slot and failed with "SMS reply budget slot temporarily busy" (Pearson, Speckert stuck overnight)."""
from __future__ import annotations

import json
import time
import types
from datetime import datetime, timezone

import pytest


@pytest.mark.parametrize("status", ["rejected", "failed", "reserved"])
def test_a_locally_refused_reply_key_is_freed_and_the_reply_goes(tmp_path, monkeypatch, status):
    from engine import sms_gateway as g, sms_transport as t
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", "+15135550100")
    (tmp_path / "telnyx_campaign.json").write_text(json.dumps(
        {"provisioned": True, "assigned_numbers": ["+15135550100"], "mps": 1, "daily_cap": 250}))
    ledger = g.ComplianceLedger(tmp_path / "sms_compliance.db")
    key = "sms-reply-test"
    with t.db(tmp_path) as con:
        con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,?,'')",
                    (key, "+13805550199", "+15135550100", "2026-12-11", time.time() - 3600, 1, status))
    sent = []
    gw = types.SimpleNamespace(config=types.SimpleNamespace(state_dir=tmp_path), ledger=ledger, primary=True,
                               clock=lambda: datetime.now(timezone.utc),
                               send_sms=lambda **k: sent.append(k) or types.SimpleNamespace(status="sent", message_id="m1"))
    monkeypatch.setattr(t, "REPLY_SLOT_WAIT_SECONDS", 3)
    monkeypatch.setattr(t, "complete", lambda *a, **k: None, raising=False)
    msg = types.SimpleNamespace(from_phone="+13805550199", to_phone="+15135550100")
    t.send_reply(gw, msg, "Thanks, noted.", key=key, sleep=lambda s: None)
    assert sent and sent[0]["idempotency_key"] == key


def test_a_slow_poll_no_longer_stops_the_drain_before_it_starts(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.script_loader import load
    na = load("national_autopilot")
    now = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
    late = {"poll": {"last_poll": (now - na.POLL_EVERY - timedelta(minutes=2)).isoformat()}}       # the poll took 7 of the 5 minutes
    monkeypatch.setattr(na, "regime", lambda t: "business")
    assert na.poll_due(late, now) and not na._poll_blocks_drain(late, now)
    stale = {"poll": {"last_poll": (now - na.POLL_EVERY - timedelta(seconds=na.DRAIN_POLL_GRACE_SECONDS + 60)).isoformat()}}
    assert na._poll_blocks_drain(stale, now)
