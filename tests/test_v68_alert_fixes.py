"""v6.8: the 2026-12-10 alert audit (phantom walkthroughs, attendance wording, unanswered questions, "decided nothing", AUTO-LOI on a
comp figure, a malformed SMS database, [SMS-REPLY] noise). Every street, name and number here is invented."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from engine import human_copy as hc
from engine import offer_ladder, text_rules as tr, walkthrough_policy as wp

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)            # Thursday 10 AM ET
STREET = "12 Example Ave"


def _deal(**kw):
    base = {"id": "MI|48201|12 example ave", "street": STREET, "state": "MI", "city": "Detroit", "agent_name": "Pat Example",
            "agent_phone": "+13135550111", "stage": "NEGOTIATING"}
    base.update(kw)
    return base


# -- 1. phantom walkthrough claims ----------------------------------------------------------------------------------------------------
def test_a_bare_confirmed_flag_without_the_agents_own_confirmation_is_not_a_booking():
    slot = (NOW + timedelta(days=1)).isoformat()
    phantom = _deal(sms_walkthrough_confirmed=True, sms_walkthrough_slot=slot)
    assert not tr.walk_booked(phantom, NOW)
    real = _deal(sms_walkthrough_confirmed=True, sms_walkthrough_slot=slot, sms_walkthrough_confirmed_by="evt-1")
    assert tr.walk_booked(real, NOW)
    past = _deal(sms_walkthrough_confirmed=True, sms_walkthrough_slot=(NOW - timedelta(hours=2)).isoformat(),
                 sms_walkthrough_confirmed_by="evt-1")
    assert not tr.walk_booked(past, NOW)                          # a slot behind us is not "on the calendar"


@pytest.mark.parametrize("text", [
    "Thanks, I have the walkthrough on the calendar for Thursday.",
    "Great, the showing is confirmed.",
    "The walkthrough is booked, see you soon.",
])
def test_a_booked_claim_with_no_record_is_refused_everywhere(text):
    phantom = _deal(sms_walkthrough_confirmed=True, sms_walkthrough_slot=(NOW + timedelta(days=1)).isoformat())
    assert tr.booked_claim_problem(text, deal=phantom, now=NOW)
    assert any("no walker or confirmed slot" in p for p in wp.problems(text, deal=phantom, now=NOW))
    assert any("no walker or confirmed slot" in p for p in hc.lint(f"Hi Pat,\n\n{text}", deal=phantom, now=NOW))
    real = dict(phantom, sms_walkthrough_confirmed_by="evt-9")
    assert not tr.booked_claim_problem(text, deal=real, now=NOW)


def test_the_sms_reservation_point_checks_booked_claims_by_phone(monkeypatch):
    monkeypatch.setattr(tr, "deals_for_phone", lambda phone: [_deal()])
    assert wp.problems("The walkthrough is on the calendar for Friday.", phone="+13135550111", now=NOW)
    assert not wp.problems("Could the seller send a short recorded phone video?", phone="+13135550111", now=NOW)


def test_a_turned_down_showing_is_read_as_a_decline_and_a_yes_is_not():
    for no in ("No sorry", "Sorry, no showings until closing", "Seller is not available Thursday", "The seller declined showings"):
        assert tr.WALK_DECLINE.search(no), no
    for yes in ("No problem, that works", "Yes 2pm works", "Sounds good"):
        assert not tr.WALK_DECLINE.search(yes), yes


def test_our_own_proposal_answered_with_a_decline_makes_no_walkthrough(tmp_path, monkeypatch):
    from engine import deal_ledger as dl, walkthroughs as wt
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    key = dl.upsert(STREET, "MI", NOW, city="Detroit", zip="48201", agent_phone="+13135550111", agent_name="Pat Example",
                    ask=90_000, stage="NEGOTIATING")
    con = sqlite3.connect(tmp_path / "sms_compliance.db")
    con.execute("CREATE TABLE IF NOT EXISTS sms_history(id TEXT PRIMARY KEY, phone TEXT, sender TEXT, body TEXT, at TEXT, direction TEXT)")
    con.execute("INSERT INTO sms_history(id, phone, sender, body, at, direction) VALUES (?,?,?,?,?,?)",
                ("o1", "+13135550111", "+15135550100", "Could we walk it Friday at 2 PM?", NOW.isoformat(), "out"))
    con.execute("CREATE TABLE IF NOT EXISTS inbound(from_phone TEXT, text TEXT, received_at TEXT)")
    con.execute("INSERT INTO inbound(from_phone, text, received_at) VALUES (?,?,?)",
                ("+13135550111", "No sorry, not available Friday", (NOW + timedelta(minutes=5)).isoformat()))
    con.commit()
    con.close()
    wt.backfill(NOW + timedelta(minutes=10))
    row = wt.get(key)
    assert row is None or row.get("status") == "dropped"
    assert not tr.walk_booked(dl.doc()["deals"][key], NOW)


# -- 2. never imply the operator attends -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Monday at 2 PM works for me.",
    "I understand an agent will accompany me.",
    "Something came up on my side for Thursday.",
    "My buyer can't make it that time.",
    "See you then!",
    "2:30 pm works for me",
])
def test_attendance_and_invented_excuses_are_refused(text):
    assert tr.in_person_problem(text), text
    assert hc.lint(f"Hi Pat,\n\n{text}")


@pytest.mark.parametrize("text", ["I can't make it work at the seller's number.", "Could the seller send a short recorded phone video?"])
def test_plain_sentences_pass(text):
    assert not tr.in_person_problem(text)


def test_the_rescue_and_video_templates_never_imply_attendance():
    from engine import walkthroughs as wt
    for text in (wt.RESCUE.format(day="Thursday"), wt.VIDEO_ONLY, wt.MONDAY_THANKS.format(time="2 PM")):
        assert not tr.in_person_problem(text), text
        assert not wp.problems(text), text


# -- 3. answer the direct question first; never re-ask the net -------------------------------------------------------------------------
def test_name_email_and_entity_questions_are_answered_first():
    out = tr.suggestion(_deal(), "What's your full name and the LLC on the offer?")
    assert "full name is" in out and tr.ENTITY_LINE in out and "net" not in out


def test_do_you_have_an_agent_is_answered():
    assert tr.DUAL_AGENT_SMS in tr.suggestion(_deal(), "Do you have an agent? Are you represented?")
    assert "dual agent" in tr.dual_agent_email() and "$" not in tr.dual_agent_email()


def test_the_net_question_is_never_asked_twice_or_after_they_said_they_dont_know():
    ours = ["Thanks. What would the seller need to net on an as-is cash close?"]
    out = tr.fallback_texts(_deal(), "I don't know, give me a number", ours=ours)
    assert out and not any(tr.NET_ASK.search(t) for t in out)
    assert tr.suggestion(_deal(), "Give me your number", ours=ours).startswith("Thanks. I'm finishing my numbers")
    first = tr.fallback_texts(_deal(), "Is it a good deal?")                 # nothing asked yet: the net question may go once
    assert any(tr.NET_ASK.search(t) for t in first)


def test_a_dead_deal_gets_no_fallback_text():
    assert tr.fallback_texts(_deal(stage="DEAD"), "ok") == []


def test_the_email_fallback_answers_first_and_drops_the_filler():
    from engine import ai_negotiator
    core = "Hi Pat,\n\nThanks for the note. Let me read it carefully and get back to you."
    out = ai_negotiator.answer_first(core, "Are you working with an agent?", "AMBIGUOUS")
    assert out.startswith("Hi Pat,\n\nI'm an unrepresented principal buyer") and "read it carefully" not in out


# -- 4. [UNANSWERED] never says "decided nothing" ---------------------------------------------------------------------------------------
def _inb(**kw):
    from engine.auto_negotiator import Inbound
    base = dict(mailbox="pool2", folder="inbox", uid=1, message_id="<in-1@example.com>", sender="pat@example.com",
                sender_name="Pat Example", subject="Re: question", date=NOW, text="Any update?",
                references=["<other@example.com>"])
    base.update(kw)
    return Inbound(**base)


def test_the_engine_records_its_decision_and_the_watchdog_reads_it():
    from engine import auto_negotiator as an, unanswered as un
    st: dict = {}
    an.decided(st, "<in-1@example.com>", "ai_queued", NOW)
    rec = {"street": STREET, "state": "MI"}
    an_state = {"processed": ["<in-1@example.com>"], "decisions": st["decisions"]}
    reason, _cmd = un.email_reason(_inb(), rec, approvals=[], an_state=an_state)
    assert reason == "draft queued for approval" and "decided nothing" not in reason
    an.decided(st, "<in-1@example.com>", "dead_or_withdrawn", NOW)
    assert un.email_reason(_inb(), rec, approvals=[], an_state={"processed": ["<in-1@example.com>"], "decisions": st["decisions"]}) is None


def test_a_hand_typed_answer_from_another_mailbox_counts():
    from engine import unanswered as un
    later = NOW + timedelta(minutes=20)
    row = (later, ["pat@example.com"], f"{STREET} next steps", "<ours-9@example.com>", [])
    assert un.email_answered(_inb(), [row], {"me@example.com"}, street=STREET)
    assert not un.email_answered(_inb(), [row], {"me@example.com"}, street="99 Sample Rd")


# -- 5. a comp figure is not an offer ---------------------------------------------------------------------------------------------------
def test_comp_and_arv_figures_are_not_our_number():
    body = "Renovated homes nearby sold around $188,000, so my offer is $96,000."
    assert offer_ladder.stated_prices(body) == {96_000}
    assert offer_ladder.stated_prices("The list price is $150,000 and the ARV is $188,000.") == set()
    assert offer_ladder.stated_prices("I can offer $188,000.") == {188_000}


# -- 6. a malformed SMS database ------------------------------------------------------------------------------------------------------
def _ledger(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE dnc(phone TEXT PRIMARY KEY, reason TEXT)")
    con.execute("CREATE TABLE sms_history(id TEXT PRIMARY KEY, body TEXT)")
    con.executemany("INSERT INTO dnc VALUES (?,?)", [(f"+1313555{n:04d}", "stop") for n in range(50)])
    con.executemany("INSERT INTO sms_history VALUES (?,?)", [(f"m{n}", "x" * 200) for n in range(300)])
    con.commit()
    con.close()


def test_integrity_and_repair_keep_every_stop_row(tmp_path, monkeypatch):
    from engine import sms_transport
    monkeypatch.setattr(sms_transport, "service_running", lambda: False)
    path = tmp_path / "sms_compliance.db"
    _ledger(path)
    assert sms_transport.quick_check(path) == ["ok"]
    out = sms_transport.repair(path, now=NOW)
    assert out["ok"] and out["stop_rows"]["dnc"] == 50
    assert sms_transport.quick_check(path) == ["ok"]
    assert list(tmp_path.glob("sms_compliance.db.corrupt.*"))          # the original is kept aside
    con = sqlite3.connect(path)
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    con.close()


def test_repair_refuses_while_the_service_runs(tmp_path, monkeypatch):
    from engine import sms_transport
    monkeypatch.setattr(sms_transport, "service_running", lambda: True)
    path = tmp_path / "sms_compliance.db"
    _ledger(path)
    assert not sms_transport.repair(path, now=NOW)["ok"]
    monkeypatch.setattr(sms_transport, "service_running", lambda: True)
    assert sms_transport.repair(path, force=True, now=NOW)["ok"]


def test_a_malformed_database_alerts_once_a_day_with_the_repair_command(tmp_path, monkeypatch):
    from engine import sms_gateway
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    exc = sqlite3.DatabaseError("database disk image is malformed")
    first = sms_gateway.worker_failure_alert("cold", exc, 1)
    assert "--repair" in first and "once a day" in first
    assert sms_gateway.worker_failure_alert("retry", exc, 7) == ""              # same day, another worker: silent
    assert sms_gateway.worker_failure_alert("cold", sqlite3.OperationalError("database is locked"), 1) == ""


# -- 7. [SMS-REPLY] digest ------------------------------------------------------------------------------------------------------------
def test_non_urgent_texts_are_batched_and_urgent_ones_go_at_once(tmp_path, monkeypatch):
    from engine import sms_reply_digest as d
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    sent: list[tuple[str, str]] = []
    emit = lambda subject, body: sent.append((subject, body))  # noqa: E731
    assert d.notify("a", "body a", "Thanks, got it", NOW, emit=emit) == "queued"
    assert d.notify("b", "body b", "ok sounds good", NOW + timedelta(minutes=5), emit=emit) == "queued"
    assert sent == []
    for urgent in ("Can you do 85?", "Seller wants $90,000", "Please call me", "STOP"):
        assert d.urgent(urgent), urgent
    assert d.notify("c", "body c", "What's your number?", NOW, emit=emit) == "sent" and len(sent) == 1
    assert d.flush(NOW + timedelta(minutes=10), emit=emit) == 0                   # not 30 minutes yet
    assert d.flush(NOW + timedelta(minutes=31), emit=emit) == 2
    assert sent[-1][0].startswith("digest: 2 texts") and "body a" in sent[-1][1] and "body b" in sent[-1][1]
    assert d.flush(NOW + timedelta(hours=2), emit=emit) == 0                      # cleared after the send
    assert json.loads((tmp_path / "sms_reply_batch.json").read_text())["items"] == []
