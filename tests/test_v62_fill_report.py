"""v6.2 step 5: the status and the sender use one cold-window rule; the held column is per mailbox; --fill-report."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from test_national_autopilot import na  # noqa: F401  (the sender fixture)
from test_runner_hardening import deal, pool

ET = ZoneInfo("America/New_York")
TUE_1801 = datetime(2026, 12, 8, 18, 1, tzinfo=ET)
TUE_1000 = datetime(2026, 12, 8, 10, 0, tzinfo=ET)


def fleet(na, monkeypatch, n=11):
    return pool(na, monkeypatch, n - 1)


def test_the_fleet_window_closes_at_530_for_the_status_and_the_sender_alike(na, monkeypatch):
    fleet(na, monkeypatch)
    is_open, rule = na.cold_window(TUE_1801)
    assert not is_open and "fleet window" in rule and "5:30 PM" in rule
    assert na.window_open(TUE_1801)                                       # COLD_HOURS alone would say open: the old status bug
    report = na.status_report(na.load_state(), TUE_1801)
    assert report["window_open"] is False and report["window_rule"] == rule
    assert "cold window closed: fleet window" in na.status_text(na.load_state(), TUE_1801)
    monkeypatch.setattr(na, "wake_hold", lambda *a, **k: None)
    monkeypatch.setattr(na, "restore_hold", lambda *a, **k: None)
    monkeypatch.setattr(na, "ownership_block", lambda *a, **k: None)
    decision = na.tick_send(TUE_1801, st=na.load_state())
    assert decision["action"] == "wait" and rule in decision["why"]


def test_a_small_pool_follows_cold_hours_and_sunday_is_closed(na, monkeypatch):
    pool(na, monkeypatch, 1)
    monkeypatch.setitem(na.COLD_HOURS, 1, ((8, 0), (21, 0)))
    assert na.cold_window(TUE_1801) == (True, "open: COLD_HOURS 8 AM-9 PM ET Mon-Sat")
    monkeypatch.setitem(na.COLD_HOURS, 6, None)
    sun = datetime(2026, 12, 6, 10, 0, tzinfo=ET)
    assert na.cold_window(sun)[0] is False and "Sunday" in na.cold_window(sun)[1]


def test_operator_holds_never_count_against_a_mailbox(na, monkeypatch):
    pool(na, monkeypatch, 1)
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.QUEUE_PATH, {"items": [deal(na), deal(na, "H2", "9 Held Rd", "h@example.com")], "hold": ["H2"]})
    rows = {r["id"]: r for r in na.status_rows(na.load_state(), TUE_1000)}
    assert rows["primary"]["held"] == 0 and rows["pool1"]["held"] == 0
    assert na.status_report(na.load_state(), TUE_1000)["operator_held"] == 1
    assert "queue holds (operator): 1 items (they never block a mailbox" in na.status_text(na.load_state(), TUE_1000)


def test_fill_report_names_cap_sends_eligible_and_why(na, monkeypatch, capsys):
    pool(na, monkeypatch, 1)
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.QUEUE_PATH, {"items": [deal(na), deal(na, "H2", "9 Held Rd", "h@example.com")], "hold": ["H2"]})
    rows = na.fill_report(na.load_state(), TUE_1000)
    assert {r["id"] for r in rows} == {"primary", "pool1"}
    r = next(r for r in rows if r["id"] == "pool1")
    assert r["cap"] > 0 and r["sent_24h"] == 0 and r["eligible"] >= 1 and len(r["skips"]) <= 3
    assert any(s.startswith("held by the operator") for s in r["skips"])
    assert na.main(["--fill-report", "--now", "2026-12-08T18:01"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("FILL REPORT") and "top reasons" in out and "cold window" in out


def test_the_watchdog_capacity_alert_carries_the_skip_reasons():
    from test_deploy_package import load_watchdog
    cw = load_watchdog()
    at = datetime(2026, 12, 8, 14, 30, tzinfo=ET)
    snap = {"at": at.isoformat(), "rows": [{"id": "pool3", "sent_cap": "2/24", "health": "ok", "queue_eligible": 300,
                                            "skips": ["gap until 2:41 PM ET", "already written to this address (40)"]}]}
    probs = cw.capacity_problems(snap, at)
    assert len(probs) == 1 and "gap until 2:41 PM ET" in probs[0].text and "--fill-report" in probs[0].text
