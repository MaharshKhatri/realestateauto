"""v6.2c-2 item 2 (operator 2026-12-10): an UNDER_CONTRACT / BUYER_HUNT deal's buyer pitches skip the 1-in-3 metro share and drain from
the pool mailboxes 8 AM-8 PM every day until every matched buyer is reached. Caps and gaps are unchanged."""
from __future__ import annotations

from datetime import timedelta

import pytest

from engine import deal_ledger, desk_dispatch, desk_state
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture
from test_v56_metro_dispatch import cold, desk  # noqa: F401 - fixture


def hunt(desk):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][desk.key].update(stage="UNDER_CONTRACT", status="BUYER_HUNT")


def pool(desk, n=1):
    return [desk.na.Account(f"pool{i}", f"pool{i}@example.com", "pw", True) for i in range(1, n + 1)]


def test_a_hunting_deal_skips_the_one_in_three_metro_share(desk):
    st = {"sends": [cold(1, True), cold(2)], "accounts": {}}
    desk.stage("good@buyers.test")
    assert desk_dispatch.metro_share_block(st, NOW)                                  # a normal deal would wait for its slot
    hunt(desk)
    accts = pool(desk)
    out = desk_dispatch.dispatch(NOW, accts, st, {"pool1": 0}, {"pool1": 24}, metro_only=True)
    assert out and out["action"] == "sent" and out["account"] == "pool1" and desk.sent == ["good@buyers.test"]


def test_hunting_pitches_leave_from_the_pool_never_the_primary(desk):
    desk.stage("good@buyers.test")
    hunt(desk)
    st = {"sends": [], "accounts": {}}
    assert desk_dispatch.dispatch(NOW, [desk.acct], st, {"primary": 0}, {"primary": 28}, metro_only=True) is None and desk.sent == []


def test_the_caps_still_hold_for_a_hunting_deal(desk):
    desk.stage("good@buyers.test")
    hunt(desk)
    st = {"sends": [], "accounts": {}}
    assert desk_dispatch.dispatch(NOW, pool(desk), st, {"pool1": 24}, {"pool1": 24}, metro_only=True) is None and desk.sent == []


def test_every_matched_buyer_is_reached_not_just_three_and_hunting_goes_first(desk):
    emails = [f"b{i}@buyers.test" for i in range(6)]
    desk.stage(*emails)
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        d = doc["deals"][desk.key]
        for e in emails[:3]:
            d["buyers"][e].update(anti_circumvention_confirmed=True)
        for a in d["actions"].values():
            a["kind"] = "pitch"
        d.update(stage="UNDER_CONTRACT", status="BUYER_HUNT")
    deals = deal_ledger.doc()["deals"]
    assert desk_dispatch.engaged(deals[desk.key]) == 3
    rows = desk_dispatch.candidates(deals)
    assert len(rows) == 6 and all(r[0] == -1 for r in rows)
    assert desk_dispatch.pending_hunt_pitches(deals) == 6


@pytest.mark.parametrize(("hour", "weekday_offset", "runs"), [(19, 0, True), (7, 0, False), (21, 0, False)])
def test_the_priority_desk_drains_hunting_pitches_outside_the_cold_window(desk, monkeypatch, hour, weekday_offset, runs):
    from zoneinfo import ZoneInfo
    na = desk.na
    desk.stage("good@buyers.test")
    hunt(desk)
    called = []
    monkeypatch.setattr(desk_dispatch, "dispatch", lambda *a, **k: called.append(k) or None)
    monkeypatch.setattr(na, "ownership_block", lambda *a, **k: None)
    for name in ("wake_hold", "restore_hold", "history_rolled_back"):
        monkeypatch.setattr(na, name, lambda *a, **k: None)
    monkeypatch.setattr(na, "disk_ok", lambda *a, **k: True)
    acct = pool(desk)[0]
    monkeypatch.setattr(na, "load_accounts", lambda: [acct])
    monkeypatch.setattr(na, "mailbox_read_health", lambda st, now, accts: {a.id: {"healthy": True} for a in accts})
    monkeypatch.setattr(na, "read_since_wake", lambda *a, **k: True)
    monkeypatch.setattr(na, "sent_index_for", lambda a, now: type("S", (), {"latest": None, "count_24h_external": 0})())
    sunday = (NOW.astimezone(ZoneInfo("America/New_York")) + timedelta(days=(6 - NOW.astimezone(ZoneInfo("America/New_York")).weekday()) % 7))
    when = sunday.replace(hour=hour, minute=5)
    na.tick_priority_desk(when, na.load_state())
    assert bool(called) is runs
    if runs:
        assert called[0]["hunting_only"] is True
