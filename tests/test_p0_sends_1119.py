"""2026-11-19 overnight audit, owner 2: commit-after-send, the in-run cold drain, human-only address locks, the bounce
pause, the desk.yml secrets and unparseable held notes. Everything is invented (addresses, streets, numbers); the SMTP side
is a fake and no mail is sent."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from db.models import FirmOutbox, InboundReply, Interaction, Lead, SwarmState
from engine import agent_outreach as ao
from engine import cloud_desk as cd
from engine import cold_guard
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from engine import throughput as tp
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY, Outbound
from core.config import settings
from tests.factories import add_contact
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE, TUE_ET, pitch, target
from tests.test_gmail_autopilot import T0, FakeIMAP, live, mail, opener  # noqa: F401 - live is a fixture
from tests.test_reply_negotiator import listed
from tests.test_throughput_1119 import _agent_lead, _card, _dsn

ROOT = Path(__file__).resolve().parents[1]
PLAIN = "Hi Pat,\n\nThanks. I can do $290,000 cash, as-is, quick close."


def _boom_after_writing(db, marker="BOGUS"):
    """A record_sent that writes a row and then raises: the savepoint must take the half-written record back."""
    def fake(session, lead, packet, channel, now=None, message_id=None, engaged=False):
        session.add(Interaction(lead_id=lead.id, channel="email_smtp", outcome=marker, notes="half written"))
        session.flush()
        raise RuntimeError("the record failed after the e-mail went out")
    return fake


# -- 1. commit after send ----------------------------------------------------------------------------------------------
def test_send_custom_reply_keeps_the_message_id_when_its_own_record_raises(live, monkeypatch):
    db = live
    lead = listed(db)
    db.commit()
    monkeypatch.setattr(ao, "record_sent", _boom_after_writing(db))
    out = gm.send_custom_reply(db, lead.id, PLAIN, price=290000, now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)
    assert out["lead_id"] == lead.id and len(FakeSMTP.sent) == 1               # it went once and the call did not raise
    mid = FakeSMTP.sent[0]["Message-ID"]
    db.rollback()                                                              # whatever is still pending is gone
    db.expire_all()
    rows = db.query(Interaction).filter_by(lead_id=lead.id).all()
    assert [r.email_message_id for r in rows] == [mid]
    assert rows[0].debrief_json.get("minimal_record") and rows[0].outcome == "AGENT_FOLLOWUP_SENT"
    assert not any(r.outcome == "BOGUS" for r in rows)                         # the half-written row left with its savepoint
    assert ao.sent_since(db, lead.id, datetime(2000, 1, 1))                    # and the ledger says it left


def test_approve_closes_the_reply_and_keeps_the_message_id_when_the_record_raises(live, monkeypatch):
    db = live
    lead = listed(db)
    original = opener(db, lead)
    gm.set_imap_factory(lambda: FakeIMAP({8: mail(8, "Seller would take $285,000 if you can close fast.",
                                                  subject=lead.property.street_address, in_reply_to=original["Message-ID"])}))
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    db.expire_all()
    row = db.query(InboundReply).one()
    assert row.status == "needs_approval"
    before = len(FakeSMTP.sent)
    monkeypatch.setattr(ao, "record_sent", _boom_after_writing(db))
    out = gm.approve(db, row.id, now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)
    assert out["sent"] and len(FakeSMTP.sent) == before + 1
    mid = FakeSMTP.sent[-1]["Message-ID"]
    db.rollback()                                                              # no caller scope exit is needed to keep it
    db.expire_all()
    got = db.get(InboundReply, row.id)
    assert got.status == "approved" and got.sent_message_id == mid             # never answered a second time
    assert db.query(Interaction).filter_by(email_message_id=mid).count() == 1
    assert not db.query(Interaction).filter_by(outcome="BOGUS").count()
    with pytest.raises(gm.ApprovalError, match="already approved"):
        gm.approve(db, row.id, smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == before + 1


def test_a_send_record_survives_the_caller_rolling_back(live):
    """deliver() commits the Message-ID the moment SMTP accepted the message: a failure in the caller's next step (the scope
    rolls back) cannot erase that it went."""
    db = live
    lead = listed(db)
    db.commit()
    packet = ao.build_opener(lead, ao.agent_contact(lead))
    mid = ao.deliver(packet, session=db, now=T0, smtp_factory=FakeSMTP, engaged=True)
    db.rollback()                                                              # the caller's later step raised
    assert ao.sent_since(db, lead.id, datetime(2000, 1, 1)) and FakeSMTP.sent[-1]["Message-ID"] == mid
    assert ao.reconcile_sent_ledger(db) == 1                                   # and the desk gives it its Interaction
    assert db.query(Interaction).filter_by(email_message_id=mid).count() == 1
    assert ao.reconcile_sent_ledger(db) == 0                                   # once


def test_a_note_item_that_fails_after_its_email_went_out_is_done_and_never_retried(live):
    """M-P0-3: the reply goes out, then a LATER step of the same item raises (locked_fee out of range). The item is done
    (counted, not failed), a held copy leaves the queue, and nothing is sent twice."""
    db = live
    lead = listed(db)
    db.commit()
    key = "k" * 32
    item = {"lead": lead.id, "reply": PLAIN, "price": 290000, "locked_fee": 1}      # 1 is out of range: raises after the send
    out = cd.apply_note(cd.seal_note([item], cd.public_hex(key)), key, now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == 1
    assert out["note_done"] == 1 and out["note_post_send_errors"] == 1 and "note_errors" not in out, out
    # the same item held for 8 AM: applied by the first run after it, leaves the queue even though its last step fails
    FakeSMTP.sent = []
    lead2 = listed(db)
    db.commit()
    held = {"lead": lead2.id, "reply": PLAIN, "price": 290000, "locked_fee": 1, "not_before": "2026-11-04T08:00:00"}
    night = datetime(2026, 11, 4, 4, 0, tzinfo=timezone.utc)                         # midnight Eastern
    assert cd.apply_note(cd.seal_note([held], cd.public_hex(key)), key, now=night)["note_scheduled"] == 1
    res = cd.run_scheduled(now=T0 + timedelta(minutes=30), smtp_factory=FakeSMTP)
    assert len(FakeSMTP.sent) == 1
    assert res["scheduled_applied"] == 1 and "scheduled_failed" not in res, res
    db.expire_all()
    assert (db.get(SwarmState, cd.SCHEDULE_KEY).value_json or {}).get("items") == []
    assert cd.run_scheduled(now=T0 + timedelta(minutes=60), smtp_factory=FakeSMTP) == {}
    assert len(FakeSMTP.sent) == 1


def test_a_note_item_whose_email_never_went_out_still_fails_and_is_retried(live):
    db = live
    lead = listed(db)
    db.commit()
    key = "k" * 32
    out = cd.apply_note(cd.seal_note([{"lead": lead.id, "locked_fee": 1}], cd.public_hex(key)), key, now=T0)
    assert out["note_done"] == 0 and out["note_errors"] == "ValueError" and "note_post_send_errors" not in out


# -- 6. an unparseable not_before is rejected --------------------------------------------------------------------------
def test_an_unparseable_not_before_is_rejected_not_applied_now(live):
    db = live
    lead = listed(db)
    db.add(InboundReply(message_id="<held@x.example>", lead_id=lead.id, status="needs_approval", verdict="INFO",
                        from_email="pat@broker.test", subject="Re: x", body_text="x"))
    db.commit()
    key = "k" * 32
    note = cd.seal_note([{"lead": lead.id, "close_replies": "x", "not_before": "tomorrow at 8am"}], cd.public_hex(key))
    out = cd.apply_note(note, key, now=T0)
    assert out["note_done"] == 0 and out["note_errors"] == "ValueError", out
    assert "note_scheduled" not in out
    assert out["item_status"] == ["0:_reject:err=ValueError/bad_value"] or "err=ValueError" in out["item_status"][0]
    db.expire_all()
    assert db.query(InboundReply).one().status == "needs_approval"                  # nothing ran
    # a truthy non-string is rejected too; a missing / empty one is "now" as before
    assert cd.apply_note(cd.seal_note([{"lead": lead.id, "close_replies": "x", "not_before": 12345}], cd.public_hex(key)),
                         key, now=T0)["note_done"] == 0
    assert cd.apply_note(cd.seal_note([{"lead": lead.id, "close_replies": "x", "not_before": ""}], cd.public_hex(key)),
                         key, now=T0)["note_done"] == 1


# -- 2. the drain: cold rows only, and the random spacing --------------------------------------------------------------
def test_send_due_cold_only_never_sends_a_thread_answer(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0],
                                                      "cold_gap_minutes": [0, 0]})
    a = target(db, email="a@firm.example", org="A LLC")
    b = target(db, email="b@firm.example", org="B LLC")
    fo.enqueue(db, Outbound(stream="s6", key="ans1", to=a.email, subject="Re: x", body="Answer.", priority=PRIORITY_REPLY,
                            kind="reply", target_id=a.id, in_reply_to="<m@x>"), TUE)
    fo.enqueue(db, pitch(b, key="cold1"), TUE)
    db.commit()
    FakeSMTP.sent = []
    r = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1, cold_only=True)
    assert r["sent"] == 1 and FakeSMTP.sent[-1]["To"] == "b@firm.example"          # the cold pitch, not the answer
    assert db.query(FirmOutbox).filter_by(key="ans1").one().status == "queued"     # left for Lane 1's replies_only pass
    again = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1, cold_only=True)
    assert again["sent"] == 0 and db.query(FirmOutbox).filter_by(key="ans1").one().status == "queued"
    last = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1)      # the normal pass still answers it
    assert last["sent"] == 1 and FakeSMTP.sent[-1]["To"] == "a@firm.example"


@pytest.mark.live_throughput
def test_the_drain_sends_notes_cold_only(live, monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    monkeypatch.setenv("FIRM", "on")
    seen: list = []
    monkeypatch.setattr(fo, "send_due", lambda **k: seen.append(k) or {"sent": 0})
    tp.cold_drain({}, drip=lambda: None, wait_for=lambda: 0.0, sleep=lambda s: None, clock=iter(range(0, 10_000, 100)).__next__,
                  budget=270)
    assert seen and all(k.get("cold_only") is True and k.get("limit") == 1 for k in seen)


@pytest.mark.live_throughput
def test_the_drain_keeps_the_clocks_random_gap_instead_of_waiting_to_the_floor(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    start = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
    last = cold_guard._utc(start)
    for minutes in (4.2, 5.5, 6.4):                                              # the clock drew a 4.2 / 5.5 / 6.4 minute gap
        cold_guard._save(db, cold_guard.CLOCK_KEY, {"next_ok": (last + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
                                                    "last": last.isoformat(timespec="seconds")})
        assert cold_guard.seconds_until_ok(db, start) == pytest.approx(minutes * 60, abs=1)     # not the 3.5 floor
    cold_guard._save(db, cold_guard.CLOCK_KEY, {"next_ok": (last + timedelta(minutes=2)).isoformat(timespec="seconds"),
                                                "last": last.isoformat(timespec="seconds")})
    assert cold_guard.seconds_until_ok(db, start) == pytest.approx(cold_guard.floor_minutes() * 60, abs=1)   # the floor holds
    assert cold_guard.seconds_until_ok(db, start + timedelta(minutes=10)) == 0.0


# -- 3. human-only addresses ---------------------------------------------------------------------------------------------
def test_a_locked_address_gets_no_cold_card_on_another_house_and_pick_cards_checks_the_email(live, monkeypatch):
    db = live
    from engine import autopilot
    a = _agent_lead(db, "pat@brokerx.example")
    b = _agent_lead(db, "pat@brokerx.example")                                    # the same agent's other listing
    c = _agent_lead(db, "sam@brokery.example")
    dl.lock(db, email="pat@brokerx.example")                                      # an address lock only: lead B itself is open
    db.commit()
    assert not dl.locked(db, lead_id=b.id) and dl.locked(db, email="pat@brokerx.example")

    def card(lead, email):
        return {"lead_id": lead.id, "address": f"{lead.id} Test St", "kind": "mls_fixer", "touch": 1, "label": "fixer",
                "agent": {"name": "Pat", "email": email}, "can_smtp": True, "preflight": {"status": "GO", "issues": []},
                "packet_kind": "opener", "warnings": []}
    monkeypatch.setattr(autopilot, "deck", lambda s, limit=None, now=None: {"cards": [card(b, "pat@brokerx.example"),
                                                                                      card(c, "sam@brokery.example")]})
    picked, _skipped = gm.pick_cards(db, 5, T0)
    assert [p["lead_id"] for p in picked] == [c.id]                                # the locked address is never picked
    assert gm.card_locked(db, card(b, "pat@brokerx.example")) and not gm.card_locked(db, card(c, "sam@brokery.example"))
    assert tp.precheck(db, {"lead_id": b.id, "email": "pat@brokerx.example", "kind": "mls_fixer"}) == "human_only"
    pk = ao.build_opener(b, ao.agent_contact(b))
    with pytest.raises(RuntimeError, match="human-only"):
        ao.deliver(pk, session=db, now=T0, smtp_factory=FakeSMTP)                  # deliver's cold branch (unchanged rule)


def test_an_engaged_send_to_a_locked_address_on_a_different_lead_is_refused(live):
    from dataclasses import replace
    db = live
    a = listed(db)                                                                # the deal the operator holds
    b = listed(db)                                                                # the agent's OTHER listing, same address
    dl.lock(db, lead_id=a.id)                                                     # locks the lead and its agent address
    db.commit()
    assert dl.locked(db, email="pat@broker.test") and not dl.locked(db, lead_id=b.id)
    pk_b = replace(ao.build_opener(b, ao.agent_contact(b)), kind="followup")
    with pytest.raises(RuntimeError, match="human-only address"):
        ao.deliver(pk_b, session=db, now=T0, smtp_factory=FakeSMTP, engaged=True)
    pk_b2 = replace(pk_b)
    with pytest.raises(RuntimeError, match="human-only address"):
        ao.deliver(pk_b2, session=db, now=T0, smtp_factory=FakeSMTP, in_reply_to="<x@y.example>")
    assert FakeSMTP.sent == []
    # the locked deal's own thread is the operator's to answer
    pk_a = replace(ao.build_opener(a, ao.agent_contact(a)), kind="followup")
    assert ao.deliver(pk_a, session=db, now=T0, smtp_factory=FakeSMTP, engaged=True).startswith("<")
    # and so is a house the agent wrote to us about
    db.add(InboundReply(message_id="<rep@broker.test>", lead_id=b.id, status="needs_approval", verdict="INFO",
                        from_email="pat@broker.test", subject="Re: x", body_text="x"))
    db.commit()
    assert ao.deliver(pk_b, session=db, now=T0 + timedelta(minutes=1), smtp_factory=FakeSMTP, engaged=True).startswith("<")


@pytest.mark.live_throughput
def test_the_pick_cache_rechecks_locks_at_pick_time_and_the_batch_rechecks_at_send_time(live, monkeypatch):
    db = live
    a = _agent_lead(db, "a@brokera.example")
    b = _agent_lead(db, "b@brokerb.example")
    db.commit()
    monkeypatch.setattr(gm, "pick_cards", lambda s, limit, now=None: ([_card(a, "a@brokera.example"),
                                                                       _card(b, "b@brokerb.example")], []))
    gm.reset_pick_cache()
    gm._drip_picks(db, 36, None)
    dl.lock(db, email="a@brokera.example")                                        # a note locks the address after the pick
    db.commit()
    again, _ = gm._drip_picks(db, 36, None)
    assert [c["lead_id"] for c in again] == [b.id]                                # the cached card is checked again
    # the batch itself refuses a locked card at send time
    sent: list = []
    from engine import autopilot
    monkeypatch.setattr(autopilot, "send", lambda s, lead_id, *a_, **k: sent.append(lead_id) or {"stage": "x"})
    gm.campaign.__init__()
    gm._stop.clear()                                                                # an earlier test may have pressed Stop
    camp = gm.run_daily_outbound_autopilot(now=T0, picked=[_card(a, "a@brokera.example"), _card(b, "b@brokerb.example")],
                                           sleep=lambda s: False)
    assert sent == [b.id] and camp.sent == 1 and camp.failed == 1
    assert "human-only" in camp.log[0]["reason"]


# -- 4. only Google's own block pauses cold mail -------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["550 5.7.1 Rejected by Mimecast: spam content detected",
                                  "550 5.7.1 Rejected: sender reputation",
                                  "550 5.7.1 [x] This message is likely unsolicited mail and was blocked by our filter",
                                  "550 5.7.1 Message blocked by our corporate filter policy"])
def test_a_recipients_5_7_1_never_pauses_cold_mail_on_either_path(live, text):
    db = live
    assert not cold_guard.google_own_block(text)
    assert cold_guard.note_error(db, text, T0) is None                              # the send-time path
    assert cold_guard.paused(db, T0) is None
    gm.set_imap_factory(lambda: FakeIMAP({1: _dsn("<ours-x@x.example>", status="5.7.1", text=text)}, uidvalidity=61))
    gm.poll_gmail_replies(now=T0, smtp_factory=FakeSMTP)                            # the bounce path (gmail_autopilot.handle)
    assert cold_guard.paused(db, T0) is None


@pytest.mark.parametrize("text, code", [
    ("550 5.7.1 [x] Our system has detected that this message is likely unsolicited mail", "5.7.1"),
    ("550 5.7.1 Gmail has detected an issue with this message", "5.7.1"),             # no spam word next to the code
    ("550 5.7.1 See https://support.google.com/mail/?p=UnsolicitedMessageError", "5.7.1"),
    ("421 4.7.28 unusual rate", "4.7.28"), ("550 5.7.28 suspicious", "5.7.28"), ("550 5.4.5 daily limit", "5.4.5")])
def test_googles_own_account_block_pauses_on_both_paths(live, text, code):
    db = live
    assert cold_guard.google_block_code(text) == code
    assert cold_guard.note_error(db, text, T0) == code
    assert cold_guard.paused(db, T0)
    db.get(SwarmState, cold_guard.PAUSE_KEY).value_json = {}
    db.commit()
    assert cold_guard.paused(db, T0) is None
    gm.set_imap_factory(lambda: FakeIMAP({1: _dsn("<ours-y@x.example>", status=code, text=text)}, uidvalidity=62))
    gm.poll_gmail_replies(now=T0, smtp_factory=FakeSMTP)
    assert cold_guard.paused(db, T0)


# -- 5. desk.yml: the secrets reach only the steps that need them ---------------------------------------------------------
def test_desk_yml_secrets_are_not_job_level_and_never_reach_install_or_actions():
    import yaml
    doc = yaml.safe_load((ROOT / ".github/workflows/desk.yml").read_text())
    secret = re.compile(r"secrets\.(SMTP_APP_PASSWORD|DESK_KEY)")
    guarded = ("SMTP_APP_PASSWORD", "DESK_KEY")
    for name, job in doc["jobs"].items():
        env = job.get("env") or {}
        assert not any(k in env for k in guarded), f"{name}: a secret is in the job-level env"
        assert not any(secret.search(str(v)) for v in env.values()), f"{name}: a secret is in the job-level env"
        carriers = []
        for step in job["steps"]:
            senv = step.get("env") or {}
            has = any(k in senv for k in guarded) or any(secret.search(str(v)) for v in senv.values()) or \
                bool(secret.search(json.dumps(step.get("with") or {})))
            if has:
                carriers.append(step.get("name"))
                assert "uses" not in step, f"{step.get('name')}: a third-party action receives the secret"
                assert "pip install" not in str(step.get("run") or "")
        assert carriers == ["Turned on?", "Run the desk"], carriers             # only the check and the desk itself
        for step in job["steps"]:
            if "pip install" in str(step.get("run") or ""):
                assert not (step.get("env") or {})                              # install runs with no secret at all
    steps = {s.get("name"): s for s in doc["jobs"]["desk"]["steps"]}
    assert "manage.py cloud --run" in steps["Run the desk"]["run"]              # behavior kept: same command, same inputs
    assert set(steps["Run the desk"]["env"]) >= {"SMTP_USER", "SMTP_APP_PASSWORD", "DESK_KEY", "TASK", "REPLY", "LEAD", "NOTE"}
    assert doc["jobs"]["desk"]["env"]["TZ"] == "America/New_York" and doc["jobs"]["desk"]["env"]["DAILY_OPENERS"]


def test_a_big_sealed_note_is_compressed_to_fit_a_workflow_input_and_opens_the_same():
    import json
    from engine import cloud_desk as cd
    key = "k" * 32
    pub = cd.public_hex(key) if hasattr(cd, "public_hex") else None
    if pub is None:
        import pytest
        pytest.skip("no public_hex helper")
    items = [{"firm_target": {"email": f"buyer{i}@example.com", "name": f"Buyer {i}", "org": "Example Homes LLC",
                              "kind": "flipper", "stream": "s1", "data": {"state": "TX", "partner_ok": 1}}} for i in range(400)]
    sealed = cd.seal_note(items, pub)
    assert len(sealed) < 65_000 < len(json.dumps(items)) * 1.4
    assert cd.open_note(sealed, key) == items
    small = [{"street": "1 Example St", "notes": "x"}]
    assert cd.open_note(cd.seal_note(small, pub), key) == small
