"""v5.6 item 25: the cloud watchdog alerts when a mailbox is under 50% of its own cap by 2 PM ET on a weekday while the queue has 50+
eligible items (Dec 8: 108 of ~282 sent with 533 deals queued, and nothing said so)."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
import cloud_watchdog as cw  # noqa: E402

TUE_2PM = datetime(2026, 12, 8, 19, 5, tzinfo=timezone.utc)          # Tuesday 2:05 PM ET


def snap(at, *rows):
    return {"at": at.isoformat(), "rows": [dict(r) for r in rows]}


def row(mid, used, cap, eligible=533, health="ok"):
    return {"id": mid, "sent_cap": f"{used}/{cap}", "queue_eligible": eligible, "health": health}


def test_a_mailbox_under_half_its_cap_at_2_pm_with_a_full_queue_is_an_alert():
    s = snap(TUE_2PM - timedelta(minutes=5), row("primary", 25, 28), row("pool5", 10, 24), row("pool10", 3, 24))
    problems = cw.capacity_problems(s, TUE_2PM)
    assert [p.key for p in problems] == ["under-capacity:pool5", "under-capacity:pool10"]
    assert problems[1].text.startswith("mailbox pool10 has sent 3 of its 24 in 24 hours at 02:05 PM ET with 533 items eligible")
    st: dict = {}
    mails = cw.plan_mail(problems, TUE_2PM, st, cw.Probes(unit=cw.Unit(wanted=True, state="active")))
    assert len(mails) == 1 and "under-capacity:pool5, under-capacity:pool10" in mails[0][0]
    assert cw.plan_mail(problems, TUE_2PM + timedelta(minutes=10), st, cw.Probes()) == []          # once per problem per 3 hours


def test_no_alert_before_2_pm_on_weekends_with_a_short_queue_or_a_stale_snapshot():
    s = snap(TUE_2PM - timedelta(minutes=5), row("pool10", 3, 24))
    assert cw.capacity_problems(s, TUE_2PM - timedelta(minutes=10)) == []                          # 1:55 PM
    sat = TUE_2PM + timedelta(days=4)
    assert cw.capacity_problems(snap(sat - timedelta(minutes=5), row("pool10", 3, 24)), sat) == []
    assert cw.capacity_problems(snap(TUE_2PM, row("pool10", 3, 24, eligible=49)), TUE_2PM) == []
    assert cw.capacity_problems(snap(TUE_2PM - timedelta(hours=1), row("pool10", 3, 24)), TUE_2PM) == []
    assert cw.capacity_problems(snap(TUE_2PM, row("pool10", 12, 24)), TUE_2PM) == []               # exactly half is not under half


def test_decide_reads_the_snapshot_only_while_the_service_runs():
    unit = cw.Unit(wanted=True, state="active", age_seconds=99_999)
    s = snap(TUE_2PM - timedelta(minutes=5), row("pool7", 6, 24, health="ok (confirming a send)"),
             row("pool8", 2, 24, health="PAUSED: bounce brake"))
    p = cw.Probes(unit=unit, last_poll=TUE_2PM - timedelta(minutes=2), capacity=s)
    problems = cw.decide(p, TUE_2PM, {})
    # v6.1 item 1: only a healthy mailbox under half its cap is a problem; a paused one is already reported by its own warning
    assert [x.key for x in problems] == ["under-capacity:pool7"] and "(ok (confirming a send))" in problems[0].text
    assert "under-capacity:pool7" not in cw.RED_KEYS                                               # an e-mail, not a phone push


def test_the_sender_snapshot_carries_the_queue_eligible_count():
    src = (Path(__file__).resolve().parents[1] / "scripts" / "national_autopilot.py").read_text()
    assert '"queue_eligible": len(deals) + len(partners)' in src
