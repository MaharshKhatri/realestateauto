"""v6.7 (operator 2026-12-10, "send the maximum"): up to PITCHES_PER_CYCLE buyer pitches a cycle, each from a different mailbox under its own
cap and 8-12 minute gap; a pitch no longer takes the cycle's cold send; the fleet-wide gap is 30-60 s (env FLEET_GAP_SECONDS)."""
from __future__ import annotations

import inspect
from datetime import timedelta

from engine import deal_ledger, desk_dispatch, desk_state
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture
from test_v56_metro_dispatch import cold, desk  # noqa: F401 - fixture
from test_v62c_buyer_pitch_drain import hunt, pool


def _patch(desk, monkeypatch, accts):
    na = desk.na
    monkeypatch.setattr(na, "ownership_block", lambda *a, **k: None)
    for name in ("wake_hold", "restore_hold", "history_rolled_back"):
        monkeypatch.setattr(na, name, lambda *a, **k: None)
    monkeypatch.setattr(na, "disk_ok", lambda *a, **k: True)
    monkeypatch.setattr(na, "load_accounts", lambda: accts)
    monkeypatch.setattr(na, "mailbox_read_health", lambda st, now, a: {x.id: {"healthy": True} for x in a})
    monkeypatch.setattr(na, "read_since_wake", lambda *a, **k: True)
    monkeypatch.setattr(na, "sent_index_for", lambda a, now: type("S", (), {"latest": None, "count_24h_external": 0})())
    monkeypatch.setattr(na, "account_cap", lambda a, st, now: 24)


def _weekday_noon():
    from zoneinfo import ZoneInfo
    et = NOW.astimezone(ZoneInfo("America/New_York"))
    day = et + timedelta(days=(0 - et.weekday()) % 7)            # a Monday
    return day.replace(hour=12, minute=5)


def test_several_pitches_go_in_one_cycle_each_from_its_own_mailbox(desk, monkeypatch):
    calls = []

    def fake(now, accounts, st, used, caps, **k):
        acct = accounts[0]
        calls.append((acct.id, [a.id for a in accounts]))
        return {"action": "sent", "kind": "metro_pitch", "account": acct.id}
    desk.stage("good@buyers.test")
    hunt(desk)
    accts = pool(desk, 4)
    _patch(desk, monkeypatch, accts)
    monkeypatch.setattr(desk_dispatch, "dispatch", fake)
    monkeypatch.setattr(desk.na, "PITCHES_PER_CYCLE", 3)
    out = desk.na.tick_priority_desk(_weekday_noon(), desk.na.load_state())
    assert out["metro_sent"] == 3
    used = [c[0] for c in calls]
    assert len(set(used)) == 3                                     # never the same mailbox twice in a cycle
    assert all(c[0] not in prev for i, c in enumerate(calls) for prev in [used[:i]])


def test_the_pitch_loop_stops_at_the_first_non_send(desk, monkeypatch):
    calls = []
    desk.stage("good@buyers.test")
    hunt(desk)
    accts = pool(desk, 4)
    _patch(desk, monkeypatch, accts)
    monkeypatch.setattr(desk_dispatch, "dispatch", lambda *a, **k: calls.append(1) or None)
    out = desk.na.tick_priority_desk(_weekday_noon(), desk.na.load_state())
    assert calls == [1] and "metro_sent" not in out


def test_a_real_dispatch_respects_each_mailbox_cap(desk, monkeypatch):
    emails = [f"b{i}@buyers.test" for i in range(5)]
    desk.stage(*emails)
    hunt(desk)
    accts = pool(desk, 2)
    _patch(desk, monkeypatch, accts)
    monkeypatch.setattr(desk.na, "PITCHES_PER_CYCLE", 5)
    desk.na.tick_priority_desk(_weekday_noon(), desk.na.load_state())
    assert len(desk.sent) <= 2                                       # two mailboxes: at most one pitch each this cycle


def test_a_pitch_no_longer_replaces_the_cold_send():
    from scripts import national_autopilot as na
    src = inspect.getsource(na.one_cycle)
    assert 'out["send"] = tick_send(now' in src and 'out["send"] = out["priority_desk"]["metro"]' not in src


def test_the_fleet_gap_is_tunable_and_floored(monkeypatch):
    from scripts import national_autopilot as na
    monkeypatch.setenv("FLEET_GAP_SECONDS", "20,40")
    assert na._env_gap("FLEET_GAP_SECONDS", (30, 60)) == (20, 40)
    monkeypatch.setenv("FLEET_GAP_SECONDS", "5,10")
    assert na._env_gap("FLEET_GAP_SECONDS", (30, 60)) == (30, 60)  # under 15 s is refused
    monkeypatch.setenv("FLEET_GAP_SECONDS", "junk")
    assert na._env_gap("FLEET_GAP_SECONDS", (30, 60)) == (30, 60)
    assert na.GAP_SECONDS == (480, 720)                              # each mailbox keeps 8-12 minutes
