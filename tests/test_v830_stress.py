"""v8.3.0 synthetic stress: gate evaluation, inbound classification and durable dedupe scale.

Synthetic records only; no production state, no network. The thresholds are deliberately generous
so a slow CI machine does not fail a correct build, while a quadratic regression still shows.
"""
import time
from datetime import datetime, timedelta, timezone

from engine import deal_controls, fast_inbound as fi

NOW = datetime(2026, 12, 21, 15, tzinfo=timezone.utc)


class MemoryDedupe:
    def __init__(self):
        self.seen_keys = set()

    def seen(self, key):
        return key in self.seen_keys

    def claim(self, key):
        if key in self.seen_keys:
            return False
        self.seen_keys.add(key)
        return True


def test_ten_thousand_legacy_deals_are_gated_quickly_and_fail_closed():
    deals = [{"id": f"d{i}", "street": f"{i} Example St", "state": "OH", "stage": "INQUIRY"} for i in range(10_000)]
    started = time.perf_counter()
    reasons = [deal_controls.marketing_hold(d, now=NOW) for d in deals]
    elapsed = time.perf_counter() - started
    assert all(reasons)
    assert elapsed < 30, f"10k gate evaluations took {elapsed:.2f}s"


def test_one_hundred_thousand_inbound_messages_classify_within_a_generous_bound():
    engine = fi.FastInbound(dedupe=MemoryDedupe(), sent=fi.SentIndex(), suppressed=lambda a: None,
                            human_only=lambda t: None, budget_seconds=10_000, monotonic=lambda: 0.0)
    messages = [fi.InboundMessage("primary", f"<m{i}@example.test>", "T", f"s{i}@example.test",
                                  received_at=NOW - timedelta(minutes=3)) for i in range(100_000)]
    started = time.perf_counter()
    out = engine.process(messages, NOW)
    elapsed = time.perf_counter() - started
    assert len(out) == 100_000 and {d.action for d in out} == {"needs_approval"}
    assert elapsed < 30, f"100k classifications took {elapsed:.2f}s"


def test_durable_dedupe_remains_linear_enough_for_a_burst(tmp_path):
    dedupe = fi.JsonDedupe(tmp_path / "seen.json")
    started = time.perf_counter()
    for i in range(2_000):
        assert dedupe.claim(f"<burst-{i}@example.test>")
    elapsed = time.perf_counter() - started
    assert not dedupe.claim("<burst-0@example.test>")
    assert elapsed < 30, f"2k durable claims took {elapsed:.2f}s"
    assert fi.JsonDedupe(tmp_path / "seen.json").seen("<burst-1999@example.test>")
