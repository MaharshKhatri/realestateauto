"""v7.3c (live VM, 2026-12-12): the unanswered scan's primary INBOX read fetched 86 bodies one round trip each (204 s against a 60 s
box), and buyer pitches retired before the v7.3b hunt unlock never reached the buyers it was written for."""
from __future__ import annotations

import pytest

from engine import auto_negotiator, deal_ledger, desk_dispatch, desk_state
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture
from test_v56_metro_dispatch import desk  # noqa: F401 - fixture


class Conn:
    def __init__(self, drop=()):
        self.calls, self.drop = [], set(drop)

    def uid(self, cmd, uidset, what):
        self.calls.append(uidset)
        data = []
        for u in uidset.split(b","):
            if u in self.drop:
                continue
            data += [(b"%d (UID %s BODY[] {5}" % (len(data) + 1, u), b"raw-" + u), b")"]
        return "OK", data


def test_bodies_come_in_batches_not_one_round_trip_each():
    conn = Conn()
    uids = [str(n).encode() for n in range(100, 186)]                     # the 86 kept messages of the live read
    got = auto_negotiator.fetch_bodies(conn, uids)
    assert [u for u, _ in got] == uids and got[0][1] == b"raw-100"
    assert len(conn.calls) == 4                                           # 25 per round trip, never 86


def test_a_uid_after_the_literal_is_read_too():
    class Late(Conn):
        def uid(self, cmd, uidset, what):
            return "OK", [(b"1 (BODY[] {5}", b"raw-7"), b" UID 7)", (b"2 (BODY[] {5}", b"raw-9"), b" UID 9)"]
    assert auto_negotiator.fetch_bodies(Late(), [b"7", b"9"]) == [(b"7", b"raw-7"), (b"9", b"raw-9")]


def test_a_missing_body_still_fails_the_read():
    with pytest.raises(OSError):
        auto_negotiator.fetch_bodies(Conn(drop={b"101"}), [b"100", b"101"])


def hunt(desk):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][desk.key].update(stage="UNDER_CONTRACT", status="BUYER_HUNT")


def retire_all(desk, code):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        for row in doc["deals"][desk.key]["actions"].values():
            row.update(status="skipped", last_skip=code)


def statuses(desk):
    return [r["status"] for r in deal_ledger.doc()["deals"][desk.key]["actions"].values()]


def test_a_cold_cap_skip_on_a_hunting_deal_is_revived_once(desk):
    desk.stage("good@buyers.test")
    hunt(desk)
    retire_all(desk, "conversation:cold_cap")
    assert desk_dispatch.revive_hunt_skips(NOW) == 1 and statuses(desk) == ["pending"]
    retire_all(desk, "conversation:cold_cap")                             # still can't go: retired again ...
    assert desk_dispatch.revive_hunt_skips(NOW) == 0 and statuses(desk) == ["skipped"]   # ... and it stays retired


def test_a_dead_address_or_a_non_hunting_deal_is_never_revived(desk):
    desk.stage("good@buyers.test")
    retire_all(desk, "conversation:cold_cap")
    assert desk_dispatch.revive_hunt_skips(NOW) == 0                      # not a hunting deal
    hunt(desk)
    retire_all(desk, "dead_domain")
    assert desk_dispatch.revive_hunt_skips(NOW) == 0 and statuses(desk) == ["skipped"]
