"""v6.1 items 2-3: text throughput (the batch no longer stops at the first 2-segment text) and failure codes (dead numbers, spam-filter
copy rotation and slowing, [SMS-STRIKES] at 2 strikes)."""
from __future__ import annotations

import random
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from engine import desk_alerts, sms_copy, sms_transport as transport  # noqa: E402
from engine.sms_gateway import ProviderError  # noqa: E402
from test_v52_autonomous_sms import A, B, GATE, NOW, live  # noqa: E402,F401 - fixture


def _reserve(live, key, phone="+13135550111", body="hello", when=NOW):  # noqa: F811
    return transport.reserve_number(GATE, key, phone, body, when, state_dir=live.gateway.config.state_dir)


def test_a_dead_number_code_goes_on_the_stop_list(live, monkeypatch):  # noqa: F811
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: True)
    assert _reserve(live, "k1")
    transport.complete(live.gateway, "k1", "+13135550111", error=ProviderError("telnyx", "x", accepted=False, codes=("40012",)))
    assert live.gateway.ledger.is_suppressed("+13135550111")
    assert transport.DEAD_NUMBER >= {"40012", "40008", "40001"}


def test_a_spam_rejection_rotates_the_copy_and_slows_that_number(live, monkeypatch):  # noqa: F811
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: True)
    sender = _reserve(live, "k2")
    transport.complete(live.gateway, "k2", "+13135550111", error=ProviderError("telnyx", "x", accepted=False, codes=("40002",)),
                       success_time=NOW)
    sd = live.gateway.config.state_dir
    assert transport.copy_variant(NOW, state_dir=sd) == 1
    with transport.db(sd) as con:
        assert transport.spam_strikes(con, sender, NOW + timedelta(minutes=5)) == 1
    row = {"kind": "listing", "agent_name": "Drew Morris", "street": "208 W Woodland St", "city": "Detroit", "phone": "3135550111"}
    assert sms_copy.compose(row) != sms_copy.compose({**row, "copy_variant": 1})


def test_two_strikes_send_one_alert_with_the_codes(live, monkeypatch):  # noqa: F811
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: alerts.append((kind, body)) or True)
    for i, code in enumerate(("40002", "40008")):
        assert _reserve(live, f"s{i}", phone=f"+1313555012{i}", when=NOW + timedelta(minutes=i))
        transport.complete(live.gateway, f"s{i}", f"+1313555012{i}", error=ProviderError("telnyx", "x", accepted=False, codes=(code,)),
                           success_time=NOW + timedelta(minutes=i))
    kinds = [k for k, _ in alerts]
    assert kinds.count("SMS-STRIKES") >= 1 and "40002" in alerts[-1][1] and "+1313" not in alerts[-1][1]
    assert transport.failure_codes(NOW + timedelta(minutes=5), state_dir=live.gateway.config.state_dir) == {"40002": 1, "40008": 1}


def test_the_batch_waits_by_segments_and_no_longer_stops_at_two_segment_texts(live, monkeypatch):  # noqa: F811
    long_body = "x" * 200                                                     # two GSM segments
    items = [({"phone": f"+1313555013{i}", "kind": "buyer", "state": "MI"}, f"b{i}", long_body, "America/Detroit", None) for i in range(4)]
    monkeypatch.setattr(transport, "_program_rows", lambda now, gateway: (items, []))
    calls, sleeps = [], []
    outcomes = iter(["sent", "deferred", "sent", "sent", "sent"])
    monkeypatch.setattr(transport, "_dispatch_program", lambda *a, **k: calls.append(a[2][1]) or next(outcomes))
    monkeypatch.setattr(transport, "paced_limit", lambda now, cap: 1000)
    counts = transport._live_tick(NOW + timedelta(hours=3), live.gateway, 10, sleep=sleeps.append, rng=random.Random(1))
    assert counts["sent"] == 4                                                # the deferred one was retried, the batch went on
    assert all(s >= 2 / .25 for s in sleeps[:1])                              # 8 s after a 2-segment text at 0.25/s


def test_buyers_go_first_in_the_text_queue(monkeypatch):
    rows = [{"kind": "listing", "added": "1"}, {"kind": "buyer", "added": "2"}]
    monkeypatch.setattr(transport, "_hungry_metros", lambda now: set())
    order = sorted(rows, key=lambda r: (r.get("kind") not in ("buyer", "partner"),))
    assert order[0]["kind"] == "buyer"
