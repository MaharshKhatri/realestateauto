"""v6.6 Part E: the salvage job. Invented threads modeled on the 2026-12-09 audit."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import conversation as cv
from engine import salvage as sv

T0 = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
NOW = T0 + timedelta(days=5)
ROOT = Path(__file__).resolve().parents[1]


def out(to, body, *, kind="touch1", at=T0, street="14 Example St", mailbox="pool3"):
    cv.record(to, channel="email", direction="out", kind=kind, text=body, mailbox=mailbox, street=street, ts=at,
              message_id=f"<o-{to}-{at.isoformat()}-{kind}@x>")


def inn(frm, text, *, at, street="14 Example St", mailbox="pool3"):
    cv.record(frm, channel="email", direction="in", text=text, mailbox=mailbox, street=street, ts=at, message_id=f"<i-{frm}-{at.isoformat()}@y>")


import pytest


@pytest.fixture(autouse=True)
def _ohio(monkeypatch):
    monkeypatch.setattr(sv, "_send_states", lambda: {"__any__": "OH"})
    real = sv.threads

    def threads(now, **kw):
        rows = real(now, **kw)
        for t in rows:
            t.state = t.state or "OH"
        return rows
    monkeypatch.setattr(sv, "threads", threads)


def scan():
    return sv.scan(NOW, backfill=False)


def by(rows, street):
    return next(t for t in rows if t.street == street)


def build_world():
    # A: the $55K thread: facts and a number, then we re-asked the net and sent the backup line
    out("pat.example@gmail.com", "Hi Pat,\n\nIs 14 Example St still available?")
    inn("pat.example@gmail.com", "Seller would sell for 55,000. Tenant in place, roof furnace and water heater recent.", at=T0 + timedelta(hours=3))
    out("pat.example@gmail.com", "Hi Pat,\n\nWhat would the seller need to net on an as-is cash close?", kind="reply", at=T0 + timedelta(hours=4))
    # B: answered well, ball with them
    out("lee.sample@example.com", "Hi Lee,\n\nIs 9 Demo Ct still available?", street="9 Demo Ct")
    inn("lee.sample@example.com", "Yes it is, vacant.", at=T0 + timedelta(hours=2), street="9 Demo Ct")
    out("lee.sample@example.com", "Hi Lee,\n\nThanks. Do you know the rough ages of the roof, furnace and water heater?", kind="reply",
        at=T0 + timedelta(hours=3), street="9 Demo Ct")
    # C: annoyed
    out("kim.test@example.com", "Hi Kim,\n\nIs 5 Sample Rd still available?", street="5 Sample Rd")
    out("kim.test@example.com", "Hi Kim,\n\nJust floating this back to the top.", kind="touch2", at=T0 + timedelta(days=2), street="5 Sample Rd")
    inn("kim.test@example.com", "I've been receiving so many of these. Stop.", at=T0 + timedelta(days=3), street="5 Sample Rd")
    # D: sold
    out("dana.demo@example.com", "Hi Dana,\n\nIs 7 Mock Ave still available?", street="7 Mock Ave")
    inn("dana.demo@example.com", "It sold last week.", at=T0 + timedelta(hours=5), street="7 Mock Ave")
    # E: a question we never answered, ball with us
    out("sam.fake@example.com", "Hi Sam,\n\nIs 3 Test Ln still available?", street="3 Test Ln")
    inn("sam.fake@example.com", "It's vacant. Google the address for pictures. Are you a buyer or a realtor?", at=T0 + timedelta(hours=6), street="3 Test Ln")


def test_every_thread_gets_exactly_one_verdict_with_its_score_parts():
    build_world()
    rows = scan()
    assert len(rows) == 5
    assert all(t.verdict in sv.VERDICTS for t in rows) and all(t.reason for t in rows)
    assert {t.verdict for t in rows} >= {"ALREADY_FINE", "HOPELESS", "SALVAGE"}
    plan = sv.plan_text(rows)
    for t in rows:
        assert f"[{t.verdict}] {t.street}" in plan
    assert "pat.example@gmail.com" not in plan and "p***@gmail.com" in plan


def test_the_scores_follow_the_components():
    build_world()
    rows = scan()
    a = by(rows, "14 Example St")
    assert "+30 they gave a fact or a number" in a.parts and "-30 we re-asked a slot they had answered" in a.parts
    fine = by(rows, "9 Demo Ct")
    assert fine.verdict == "ALREADY_FINE"
    kim = by(rows, "5 Sample Rd")
    assert kim.verdict == "HOPELESS" and "-40 annoyed" in kim.parts
    assert by(rows, "7 Mock Ave").verdict == "HOPELESS" and "sold" in by(rows, "7 Mock Ave").reason


def test_the_reply_apologises_restates_their_facts_and_never_names_a_price():
    build_world()
    sam = by(scan(), "3 Test Ln")
    assert sam.verdict == "SALVAGE"
    assert sam.text.startswith("Hi there,\n\nSorry for the extra emails on 3 Test Ln, that's on me.")
    assert "the occupancy" in sam.text and "vacant or tenant-occupied" not in sam.text
    assert "$" not in sam.text and "work for a walkthrough" not in sam.text and "backup" not in sam.text.lower()


def test_a_reask_of_an_answered_slot_costs_30():
    out("ari.example@example.com", "Hi Ari,\n\nIs 2 Probe St still available?", street="2 Probe St")
    inn("ari.example@example.com", "Yes, it's vacant.", at=T0 + timedelta(hours=1), street="2 Probe St")
    out("ari.example@example.com", "Hi Ari,\n\nIs it vacant or tenant-occupied right now?", kind="reply", at=T0 + timedelta(hours=2), street="2 Probe St")
    out("ari.example@example.com", "Hi Ari,\n\nIs it vacant or tenant-occupied right now?", kind="warm_followup", at=T0 + timedelta(days=3), street="2 Probe St")
    t = by(scan(), "2 Probe St")
    assert "-30 we re-asked a slot they had answered" in t.parts


def test_send_is_one_per_person_25_a_day_rolls_the_rest_and_marks_hopeless_quiet():
    build_world()
    for i in range(30):
        who = f"agent{i}@example{i}.com"
        out(who, f"Hi Agent,\n\nIs {i + 10} Grid St still available?", street=f"{i + 10} Grid St", mailbox="pool1")
        inn(who, "It's vacant. Is this a cash offer?", at=T0 + timedelta(hours=2), street=f"{i + 10} Grid St", mailbox="pool1")
    rows = scan()
    salvage = [t for t in rows if t.verdict == "SALVAGE"]
    assert len(salvage) >= 26
    sent = []
    rep = sv.send(rows, NOW, deliver=lambda t, now: sent.append(t.prop) or "", sleep=lambda s: None)
    assert len(rep["sent"]) == 25 and rep["rolled"] + len(rep["refused"]) == len(salvage) - 25 and len(set(sent)) == 25 and rep["rolled"]
    assert rep["quiet"] >= 2
    # one per person, ever: the same threads the next day go nowhere
    rep2 = sv.send(sv.scan(NOW + timedelta(days=1), backfill=False), NOW + timedelta(days=1), deliver=lambda t, now: "", sleep=lambda s: None)
    assert not any(street in {s for s, *_ in rep2["sent"]} for street in [t.street for t in salvage if t.prop in sent])
    # a hopeless person is quiet for 60 days: no unprompted touch, an answer still allowed
    d = cv.may_send("dana.demo@example.com", "email", "warm_followup", "Hi Dana, any other listings?", "7 Mock Ave", NOW + timedelta(days=2))
    assert not d and d.reason == "salvage_quiet_60d"


def test_the_send_report_counts_per_mailbox():
    build_world()
    rows = scan()
    rep = sv.send(rows, NOW, deliver=lambda t, now: "", sleep=lambda s: None)
    text = sv.report_text(rep)
    assert "Salvage sent" in text and "Per mailbox:" in text


def test_a_refused_delivery_is_reported_not_marked():
    build_world()
    rows = scan()
    rep = sv.send(rows, NOW, deliver=lambda t, now: "conversation: duplicate_body", sleep=lambda s: None)
    assert rep["sent"] == [] and rep["refused"]
    rep2 = sv.send(sv.scan(NOW, backfill=False), NOW, deliver=lambda t, now: "", sleep=lambda s: None)
    assert rep2["sent"]


def test_needs_you_for_a_number_question_with_one_alert(monkeypatch):
    out("ivy.example@example.com", "Hi Ivy,\n\nIs 8 Case St still available?", street="8 Case St")
    inn("ivy.example@example.com", "Vacant, roof is new. What's your offer?", at=T0 + timedelta(hours=1), street="8 Case St")
    from engine import desk_alerts
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, key, body: alerts.append(kind) or True)
    rows = scan()
    t = by(rows, "8 Case St")
    assert t.verdict == "NEEDS_YOU" and "offer" in t.reason
    sv.send(rows, NOW, deliver=lambda t, now: "", sleep=lambda s: None)
    assert alerts == ["APPROVE-REPLY"]


def test_disabled_does_nothing(monkeypatch):
    monkeypatch.setattr(sv, "ENABLED", False)
    assert sv.run_once(NOW, backfill=False) == {"skipped": "SALVAGE_ENABLED off"}


def test_the_one_shot_timer_and_the_daily_hook_are_wired():
    timer = (ROOT / "deploy/systemd/wholesale-salvage-once.timer").read_text()
    service = (ROOT / "deploy/systemd/wholesale-salvage-once.service").read_text()
    assert "OnCalendar=*-*-* 08:30:00 America/New_York" in timer and "# install_units: enable" in timer
    assert "engine.salvage --once" in service and "ConditionPathExists=!@HOME@/realestateauto/state/salvage_once.done" in service
    import sys
    sys.path.insert(0, str(ROOT / "scripts"))
    import national_autopilot as na
    assert na.HOOKS["salvage"] == {"at": ((9, 30),)} and "engine/salvage.py" in na.HOOK_MODULES
    assert "salvage" in sv.RUNNER_HOOKS


def test_the_convo_quality_line_counts_only(monkeypatch):
    build_world()
    sv.scan(NOW, backfill=False)
    cv.may_send("pat.example@gmail.com", "email", "reply", "Hi Pat,\n\nThanks again. What would the seller need to net, all cash?",
                "14 Example St", NOW)
    q = cv.quality(NOW, hours=24 * 10)
    assert q["reask_blocked"] >= 1 and q["annoyed"] >= 1 and q["plan_hopeless"] >= 1
    line = cv.quality_line(NOW)
    assert line.startswith("[CONVO-QUALITY] answered within 45 min") and "@" not in line and "Example" not in line
    from engine import digest_header
    assert "CONVO QUALITY" in [n for n, _f in digest_header.SECTIONS]
