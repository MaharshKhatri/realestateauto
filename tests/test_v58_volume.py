"""v5.8 item 9: fill every mailbox to its OWN cap inside the cold window, with no cap or gap raised.

(1) The fleet picks the ready mailbox furthest behind the pace that fills its cap before the window closes (fill_urgency), so a mailbox that
started late is not left under its cap at 5:30 PM. (2) The in-cycle drain waits out a short per-mailbox 8-12 minute gap when it fits before
the next poll, instead of stopping at the first "inside its gap"."""
from __future__ import annotations

import random
from datetime import timedelta

from test_national_autopilot import SAT, item, make_pool, na  # noqa: F401 - fixtures

WEEKDAY = SAT - timedelta(days=5)                  # Monday 2026-11-16 09:00 ET


def test_urgency_is_room_over_the_sends_the_gap_still_allows(na):  # noqa: F811
    end = WEEKDAY.replace(hour=17, minute=30)
    now = WEEKDAY.replace(hour=16, minute=30)      # 60 minutes left: 7 sends at the average 10-minute gap
    assert na.fill_urgency(0, now, end) == 0.0
    assert na.fill_urgency(7, now, end) == 1.0
    assert na.fill_urgency(14, now, end) == 2.0
    assert na.fill_urgency(5, None, end) == 0.0


def test_the_fleet_window_end_is_5_30_pm_for_ten_or_more_mailboxes(na, monkeypatch):  # noqa: F811
    monkeypatch.setitem(na.COLD_HOURS, 6, None)
    assert na.cold_window_end(WEEKDAY, 11) == min(na.cold_hours(WEEKDAY)[1], WEEKDAY.replace(hour=17, minute=30))
    assert na.cold_window_end(WEEKDAY, 3) == na.cold_hours(WEEKDAY)[1]       # a small fleet keeps the day's own cold hours
    assert na.cold_window_end(WEEKDAY.replace(day=22), 11) is None            # Sunday: closed


def test_the_mailbox_behind_its_pace_goes_first_even_with_a_higher_used_ratio(na):  # noqa: F811
    a = na.Account("pool1", "pool1@example.com", "pw")
    b = na.Account("pool5", "pool5@example.com", "pw")
    now, end = WEEKDAY.replace(hour=16), WEEKDAY.replace(hour=17, minute=30)    # 90 minutes: 10 sends left per mailbox
    used, caps = {"pool1": 2, "pool5": 20}, {"pool1": 10, "pool5": 35}
    assert na.fair_share_mailbox([a, b], used, caps) is a                     # the old ratio rule: 0.2 < 0.57
    assert na.fair_share_mailbox([a, b], used, caps, now=now, end=end) is b   # 15 left in 10 slots beats 8 left in 10
    assert na.fair_share_mailbox([a, b], {"pool1": 10, "pool5": 35}, caps, now=now, end=end) is None   # nobody over a cap


def test_the_drain_waits_out_a_short_mailbox_gap_and_keeps_every_gate(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 1)                  # two mailboxes: after two sends, the next needs a mailbox gap to pass
    q = [item(na, id=f"V{i}", street=f"{300 + i} Fill St", to=f"agent{i}@brokerage{i}.com") for i in range(6)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": q, "skip": [], "use_alternates": []})
    clock = {"now": SAT.replace(hour=10)}
    monkeypatch.setattr(na, "now_et", lambda: clock["now"])
    monkeypatch.setattr(na, "_drain_sleep", lambda s: clock.__setitem__("now", clock["now"] + timedelta(seconds=s)))
    monkeypatch.setattr(na, "poll_due", lambda st, now: False)
    monkeypatch.setattr(na, "SEND_DRAIN_SECONDS", 2000)
    first = na.tick_send(clock["now"], queue=q, st=na.load_state(), rng=random.Random(3))
    assert first["action"] == "sent"
    more = na.drain_sends(q, [], None)
    assert len(more) >= 2                          # the old drain stopped at the first "inside its 8-12 minute gap"
    st = na.load_state()
    by_box: dict[str, list] = {}
    for r in na.all_sends(st):
        by_box.setdefault(na.rec_account(r), []).append(r["_ts"])
    for stamps in by_box.values():
        stamps.sort()
        assert all((b - a).total_seconds() >= na.GAP_SECONDS[0] for a, b in zip(stamps, stamps[1:]))   # 8-12 min per mailbox holds


def test_the_drain_does_not_wait_past_the_next_poll(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 1)
    q = [item(na, id=f"W{i}", street=f"{400 + i} Fill St", to=f"agent{i}@brokerage{i}.com") for i in range(6)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": q, "skip": [], "use_alternates": []})
    clock = {"now": SAT.replace(hour=10)}
    monkeypatch.setattr(na, "now_et", lambda: clock["now"])
    monkeypatch.setattr(na, "_drain_sleep", lambda s: clock.__setitem__("now", clock["now"] + timedelta(seconds=s)))
    start = clock["now"]
    monkeypatch.setattr(na, "poll_due", lambda st, now: now - start >= timedelta(minutes=5))
    monkeypatch.setattr(na, "SEND_DRAIN_SECONDS", 2000)
    na.tick_send(clock["now"], queue=q, st=na.load_state(), rng=random.Random(3))
    na.drain_sends(q, [], None)
    # 2026-12-12: a fleet-gap wait may run past a due poll by at most DRAIN_POLL_GRACE_SECONDS; a per-mailbox gap is never waited past it
    assert clock["now"] - start < timedelta(minutes=5, seconds=5 + na.DRAIN_POLL_GRACE_SECONDS)


def test_no_cap_or_gap_was_raised(na):  # noqa: F811
    assert na.GAP_SECONDS == (480, 720)
    assert na.WORKSPACE_RAMP[-1] == 35 and na.DAILY_CAP <= 25
