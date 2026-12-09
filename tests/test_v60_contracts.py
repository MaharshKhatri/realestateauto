"""v6.0 items 6-7: each contract's own inspection length drives the alert and the written cancellation, and the deposit at risk across
every open contract stays at or under EMD_CAP_USD."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from engine import deal_ledger as dl, desk_alerts, emd_tracker, money_safety as ms, push_notify


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("EMD_CAP_USD", raising=False)
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: alerts.append((kind, entity, body)) or True)
    monkeypatch.setattr(push_notify, "emd_kill_switch", lambda *a, **kw: True)
    return alerts


def at(day: int, hour_et: int = 12, minute: int = 5) -> datetime:
    return datetime(2026, 12, day, hour_et + 5, minute, tzinfo=timezone.utc)


def test_a_seven_day_inspection_alerts_two_days_and_cancels_one_day_before_the_deadline(desk, monkeypatch):
    sent = []
    monkeypatch.setattr(ms, "SEND", lambda to, cc, subject, body, now: sent.append(subject) or True)
    emd_tracker.open_escrow("pk1", 500, "2026-12-01", agent_email="agent@example.com", title_email="t@example.com", inspection_days=7)
    due = emd_tracker.deadlines("2026-12-01", 7)
    assert due[7].date().isoformat() == "2026-12-08" and due[8].date().isoformat() == "2026-12-09"
    assert due["end"].date().isoformat() == "2026-12-10"
    emd_tracker.check(at(7))                                         # Mon: 3 business days out, quiet
    assert not desk and not sent
    emd_tracker.check(at(8))                                         # Tue: deadline - 2
    assert [a[0] for a in desk] == ["INSPECTION-DEADLINE"] and "7-business-day" in desk[0][2]
    assert not sent
    emd_tracker.check(at(9))                                         # Wed: deadline - 1, the cancellation goes out
    assert len(sent) == 1
    assert (emd_tracker.state_dir() / "emd" / "pk1_cancellation_notice.md").exists()


def test_the_ten_day_default_keeps_day_seven_and_eight():
    assert emd_tracker.milestone_days(10) == (7, 8)
    assert emd_tracker.milestone_days(7) == (5, 6)
    assert emd_tracker.milestone_days(1) == (1, 1)


def test_the_inspection_length_can_live_on_the_deal(desk):
    key = dl.upsert("4 Example St", "OH", at(1), city="Dayton")
    from engine import desk_state
    with desk_state.edit(dl.path(), {"deals": {}}) as data:
        data["deals"][key]["inspection_days"] = 7
    assert emd_tracker.inspection_days({"id": "x", "deal": key}) == 7
    assert emd_tracker.inspection_days({"id": "x"}) == 10


def test_days_left_counts_business_days(desk):
    esc = {"id": "a", "effective_date": "2026-12-01", "inspection_days": 7}
    assert emd_tracker.days_left(esc, at(8)) == 2
    assert emd_tracker.days_left(esc, at(10)) == 0


def test_open_escrows_count_toward_the_deposit_cap(desk):
    emd_tracker.open_escrow("w1", 1000, "2026-12-01")
    assert ms.emd_owed() == 1000
    assert ms.would_exceed(100_000)
    row = ms.record_acceptance("deal-2", 100_000, at(9), label="9 Example Rd")
    assert row["deferred"] and "end of the 10-business-day inspection" in row["reply_line"]
    assert any(a[0] == "EMD-CAP" for a in desk)


def test_a_cancelled_escrow_no_longer_counts(desk):
    emd_tracker.open_escrow("w2", 500, "2026-12-01")
    data = emd_tracker.load()
    data["active_escrows"][0]["cancellation_sent_at"] = "x"
    emd_tracker._save(data)
    assert ms.emd_owed() == 0


def test_an_unreadable_escrow_ledger_fails_closed(desk, monkeypatch):
    monkeypatch.setattr(emd_tracker, "load", lambda: (_ for _ in ()).throw(RuntimeError("damaged")))
    assert ms.would_exceed(50_000)


def test_inspection_length_is_bounded(desk):
    with pytest.raises(ValueError):
        emd_tracker.open_escrow("b1", 500, "2026-12-01", inspection_days=0)
