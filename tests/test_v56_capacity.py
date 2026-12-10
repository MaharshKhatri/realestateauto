"""v5.6 item 23: Dec 8 sent 108 of ~282 with 533 deals queued. Two causes, both fixed with no cap raised:
(1) the wake clock read every slow cycle (6-16 minutes on the VM) as a sleep and held every mailbox for a 3-10 minute settle (11 times on Dec 8);
(2) one e-mail per cycle. A cycle now keeps sending after a send, waiting out the fleet-wide gap, while every gate still decides."""
from __future__ import annotations

import random
from datetime import timedelta

from test_national_autopilot import SAT, item, make_pool, na  # noqa: F401 - fixtures


def test_a_slow_cycle_is_not_a_sleep_but_a_real_suspend_is(na):  # noqa: F811
    t = {"wall": 0.0, "mono": 0.0}
    clock = na.WakeClock(wall=lambda: t["wall"], mono=lambda: t["mono"])
    clock.tick(20)
    t["wall"], t["mono"] = 900.0, 900.0                                     # a 15-minute cycle on a VM that never slept
    assert clock.tick(20) == 0.0 and clock.slow > 0
    t["wall"], t["mono"] = 4500.0, 920.0                                    # the lid closed: the process clock stood still
    assert clock.tick(20) == 3600.0


def test_the_drain_fills_more_mailboxes_in_one_cycle_through_the_same_gates(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 4)
    q = [item(na, id=f"C{i}", street=f"{100 + i} Cap St", to=f"agent{i}@brokerage{i}.com") for i in range(8)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": q, "skip": [], "use_alternates": []})
    clock = {"now": SAT.replace(hour=10)}
    monkeypatch.setattr(na, "now_et", lambda: clock["now"])
    monkeypatch.setattr(na, "_drain_sleep", lambda s: clock.__setitem__("now", clock["now"] + timedelta(seconds=s)))
    monkeypatch.setattr(na, "poll_due", lambda st, now: False)
    monkeypatch.setattr(na, "SEND_DRAIN_SECONDS", 2000)
    first = na.tick_send(clock["now"], queue=q, st=na.load_state(), rng=random.Random(3))
    assert first["action"] == "sent"
    more = na.drain_sends(q, [], None)
    accounts = {first["account"], *(r["account"] for r in more)}
    assert len(more) == na.SEND_DRAIN_MAX and len(accounts) == len(na.load_accounts())   # every mailbox used (v5.8: then it waits a gap)
    st = na.load_state()
    for box in accounts:                                                     # each mailbox still keeps its 8-12 minute spacing
        own = sorted(r["_ts"] for r in na.all_sends(st) if na.rec_account(r) == box)
        assert all((b - a).total_seconds() >= na.GAP_SECONDS[0] for a, b in zip(own, own[1:]))
    sends = [r["_ts"] for r in na.all_sends(na.load_state())]
    gaps = [(b - a).total_seconds() for a, b in zip(sorted(sends), sorted(sends)[1:])]
    assert min(gaps) >= na.GLOBAL_GAP_SECONDS[0]                             # the fleet-wide gap still holds between any two sends


def test_the_drain_stops_when_a_poll_is_due_or_the_budget_is_spent(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 4)
    q = [item(na, id=f"D{i}", street=f"{200 + i} Cap St", to=f"agent{i}@brokerage{i}.com") for i in range(8)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": q, "skip": [], "use_alternates": []})
    monkeypatch.setattr(na, "now_et", lambda: SAT.replace(hour=10))
    monkeypatch.setattr(na, "SEND_DRAIN_SECONDS", 400)
    monkeypatch.setattr(na, "poll_due", lambda st, now: True)
    assert na.drain_sends(q, [], None) == []
    monkeypatch.setattr(na, "poll_due", lambda st, now: False)
    monkeypatch.setattr(na, "SEND_DRAIN_SECONDS", 1)                         # the fleet gap is 60-150 s in the fixture: over budget
    na.tick_send(SAT.replace(hour=10), queue=q, st=na.load_state(), rng=random.Random(3))
    assert na.drain_sends(q, [], None) == []


def test_no_cap_was_raised(na):  # noqa: F811
    assert na.GLOBAL_GAP_SECONDS == (60, 150) or na.GLOBAL_GAP_SECONDS[0] >= 30     # the fixture's or the real 30-60 s (v6.7)
    assert na.GAP_SECONDS == (480, 720)                                       # each mailbox keeps its 8-12 minute spacing
