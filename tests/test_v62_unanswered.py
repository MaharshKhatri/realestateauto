"""v6.2 step 2: the unanswered-reply watchdog. Fake Gmail (FakeIO from test_auto_negotiator), invented names and streets only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from test_auto_negotiator import MON_10, FakeIO, hub, inb, seed  # noqa: F401  (fixture re-exported)

from engine import unanswered

UTC = timezone.utc
NOW = MON_10.astimezone(UTC)
STREET = "4357 W Philadelphia St"


@pytest.fixture()
def wd(hub, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path / "desk"))
    monkeypatch.setattr(unanswered, "_sms_rows", lambda now, errors: [])
    monkeypatch.setattr(unanswered, "_voice_rows", lambda now, io, errors, **_k: [])
    monkeypatch.setattr(unanswered.desk_state, "directory", lambda: tmp_path / "desk")
    return hub


def _io(hub, *msgs):
    return FakeIO(hub, {("pool3", "inbox"): list(msgs)})


def test_a_known_reply_with_no_answer_after_45_minutes_is_listed_with_a_reason(wd):
    seed(wd, state="MI")
    io = _io(wd, inb(wd, "Is your offer still good?", when=NOW - timedelta(minutes=50)))
    rows, errors = unanswered.scan(NOW, io=io)
    assert not errors and len(rows) == 1
    r = rows[0]
    assert r.street == STREET and r.channel == "email" and r.age_min == 50 and "agent@brokerage.example.com" in r.sender
    assert r.reason.startswith("not read yet") and "mail_hub.py" in r.command


def test_under_45_minutes_an_answer_in_the_thread_or_a_stranger_is_not_listed(wd):
    seed(wd, state="MI")
    fresh = inb(wd, "Any update?", uid=2, when=NOW - timedelta(minutes=20))
    stranger = inb(wd, "Hello", uid=3, sender="someone@elsewhere.example.com", subject="Lunch", in_reply_to="", when=NOW - timedelta(hours=2))
    answered = inb(wd, "Still there?", uid=4, when=NOW - timedelta(hours=2))
    io = _io(wd, fresh, stranger, answered)
    io.sent_msgs["pool3"] = [(NOW - timedelta(hours=1), ["agent@brokerage.example.com"], f"Re: {STREET}", "<ours9@x>", [answered.message_id])]
    rows, _ = unanswered.scan(NOW, io=io)
    assert rows == []


def test_reasons_state_unknown_human_only_budget_and_escalation(wd):
    seed(wd, state="")
    m = inb(wd, "Make an offer", when=NOW - timedelta(hours=1))
    rows, _ = unanswered.scan(NOW, io=_io(wd, m))
    assert rows[0].reason.startswith("state unknown")
    # an escalation waits on the operator; an AI-budget hold names the budget; a plain pending draft is [UNSENT-DRAFT]'s
    for item, want in ((dict(status="pending", kind="escalation", scenario="READY-TO-SIGN"), "waiting on the operator"),
                       (dict(status="pending", body="Hi Pat, thanks.", llm={"ai_budget": "daily_cap"}), "AI budget"),
                       (dict(status="pending", body="Hi Pat, thanks."), None)):
        approvals = [{"id": 7, "message_id": m.message_id, **item}]
        got = unanswered.email_reason(m, {"street": STREET, "state": "MI"}, approvals=approvals, an_state={})
        assert (got is None) if want is None else got[0].startswith(want)
    got = unanswered.email_reason(m, {"street": STREET, "state": "MI"}, approvals=[], an_state={"ai_human_only": {"k1": "x"}}, thread_key="k1")
    assert got[0] == "human-only / warm hold"
    ev = {"ai_events": [{"ts": (NOW - timedelta(minutes=55)).isoformat(), "street": STREET, "mailbox": "pool3", "action": "reply_blocked",
                         "note": "state gate: IN sentence missing"}]}
    got = unanswered.email_reason(m, {"street": STREET, "state": "MI"}, approvals=[], an_state=ev)
    assert got[0] == "gate refused: state gate: IN sentence missing"
    assert unanswered.email_reason(m, None, approvals=[], an_state={})[0].startswith("thread unmatched")


def test_one_alert_per_new_batch_and_each_message_once(wd):
    seed(wd, state="MI")
    io = _io(wd, inb(wd, "Is it still available?", when=NOW - timedelta(hours=1)))
    sent = []
    rows, _ = unanswered.scan(NOW, io=io)
    assert unanswered.alert(rows, NOW, emit=lambda k, e, b: sent.append((k, e, b))) == 1
    assert sent[0][0] == "UNANSWERED" and sent[0][1] == "1 replies waiting" and "NEW" in sent[0][2] and "--approvals" in sent[0][2] or "mail_hub" in sent[0][2]
    assert unanswered.alert(rows, NOW + timedelta(minutes=10), emit=lambda k, e, b: sent.append((k, e, b))) == 0 and len(sent) == 1
    io.mail[("pool3", "inbox")].append(inb(wd, "Hello again?", uid=9, when=NOW - timedelta(minutes=46)))
    rows, _ = unanswered.scan(NOW, io=io)
    assert unanswered.alert(rows, NOW, emit=lambda k, e, b: sent.append((k, e, b))) == 1 and sent[-1][1] == "2 replies waiting"


def test_spam_folder_replies_count_and_say_so(wd):
    seed(wd, state="MI")
    io = FakeIO(wd, {("pool3", "spam"): [inb(wd, "Following up", folder="spam", when=NOW - timedelta(hours=1))]})
    rows, _ = unanswered.scan(NOW, io=io)
    assert len(rows) == 1 and rows[0].reason.endswith("(in Spam)")


def test_sms_and_voice_rows():
    hist = {"5550001111": [(NOW - timedelta(hours=2), "out"), (NOW - timedelta(hours=1), "in")],
            "5550002222": [(NOW - timedelta(hours=2), "in"), (NOW - timedelta(hours=1), "out")],
            "5550003333": [(NOW - timedelta(hours=1), "in")]}
    rows = unanswered.sms_unanswered(hist, lambda p: {"street": "14 Example Ave"} if p != "5550003333" else None, NOW)
    assert [r.sender for r in rows] == ["...1111"] and rows[0].street == "14 Example Ave"
    assert unanswered.sms_unanswered(hist, lambda p: {"street": "x"}, NOW, stopped=lambda p: True) == []
    events = [{"mid": "<v1>", "ts": (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "phone": "5550004444", "kind": "text",
               "matches": [{"street_key": "14 example ave", "to": "pat@brokerage.example.com"}]},
              {"mid": "<v2>", "ts": (NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"), "phone": "5550005555", "kind": "text", "matches": []}]
    rows = unanswered.voice_unanswered(events, lambda phone, when, e: False, NOW)
    assert len(rows) == 1 and rows[0].channel == "voice" and rows[0].street == "14 example ave"
    assert unanswered.voice_unanswered(events, lambda phone, when, e: True, NOW) == []


def test_the_hook_runs_in_reply_hours_every_day_and_is_registered(wd, monkeypatch):
    na = wd.na
    assert na.HOOKS["unanswered"]["regime"] == "any" and "engine/unanswered.py" in na.HOOK_MODULES
    sunday_noon = datetime(2026, 12, 6, 12, 0, tzinfo=MON_10.tzinfo)
    assert na.hook_slot("unanswered", sunday_noon, None) is not None
    monkeypatch.setattr(unanswered, "scan", lambda now: ([], []))
    late = datetime(2026, 12, 7, 21, 30, tzinfo=MON_10.tzinfo)
    assert unanswered.tick(late) == {"unanswered": 0, "alerted": 0}
    assert unanswered.tick(MON_10)["unanswered"] == 0 and unanswered.last_count()["count"] == 0
    assert unanswered.digest_lines(MON_10)[0].startswith("UNANSWERED: 0")


def test_mail_hub_has_the_unanswered_flag(wd, monkeypatch, capsys):
    monkeypatch.setattr(unanswered, "scan", lambda days=3: ([], []))
    assert wd.mh.main(["--unanswered"]) == 0
    assert "0 replies waiting" in capsys.readouterr().out
