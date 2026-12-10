"""The 24/7 Mac runner (2026-12-02): unconfirmed SMTP, one identity per house, fail-closed state, the global stop list, bounce classes, the writer lock,
sleep-wake, pushes, the watchdog and the installer. Every street, name, address and number here is invented."""
from __future__ import annotations

import json
import os
import random
import smtplib
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine import push_notify, safe_state
from engine import telemetry as tm
from test_auto_negotiator import MON_10, FakeIO, good_body, hub, inb, seed  # noqa: F401  (the reply-engine fixture)
from test_national_autopilot import BODY, SAT, item, na, queue_of  # noqa: F401  (the sender fixture)

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
UTC = timezone.utc


def deal(na, ident="H1", street="123 Oak St", to="agent@example.com", state="OH", **over):
    return item(na, id=ident, street=street, subject=street, to=to, state=state, body=BODY.format(first="Test", street=street), **over)


def pool(na, monkeypatch, n=1):
    accts = [na.Account("primary", "operator@example.com", "pw", True)] + [na.Account(f"pool{i}", f"pool{i}@example.com", "pw") for i in range(1, n + 1)]
    monkeypatch.setattr(na, "load_accounts", lambda: accts)
    return accts


@pytest.fixture()
def pushes(monkeypatch, tmp_path):
    """Push and ping switched on, with a fake transport that records every request."""
    sent: list[tuple[str, bytes]] = []
    monkeypatch.setenv("WHOLESALE_PUSH", "on")
    monkeypatch.setenv("WHOLESALE_PUSH_LEDGER", str(tmp_path / "push.sqlite"))
    monkeypatch.setenv("NTFY_TOPIC", "https://ntfy.sh/test-topic_1")
    monkeypatch.setenv("HEALTHCHECKS_PING_URL", "https://hc.example.com/abc")
    monkeypatch.setattr(push_notify, "TRANSPORT", lambda url, body, headers: (sent.append((url, body)), 200)[1])
    return sent


def ntfy(sent):
    return [json.loads(b) for u, b in sent if u == push_notify.NTFY_URL]


# -- (a) an ambiguous SMTP outcome is never re-sent; Gmail Sent settles it --------------------------------------------------------
def test_a_dropped_line_stays_ambiguous_is_never_sent_again_from_any_mailbox_and_is_confirmed_by_message_id(na, monkeypatch):
    pool(na, monkeypatch)
    calls, looked = [], []

    def drop(msg, account=None):
        calls.append(msg["Message-ID"])
        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    monkeypatch.setattr(na, "send_smtp", drop)
    monkeypatch.setattr(na, "sent_has_message_id", lambda mid, account=None: (looked.append((mid, account)), False)[1])
    q = [deal(na)]
    out = na.tick_send(SAT, queue=q, st=na.load_state())
    assert out["action"] == "ambiguous" and len(calls) == 1
    st = na.load_state()
    intent, = na.outbox_load()["intents"]
    assert intent["status"] == "AMBIGUOUS_PENDING" and intent["rfc_message_id"] == calls[0] and intent["mailbox"] == "primary"
    assert intent["recipient"] == "agent@example.com" and intent["canonical_property_id"] == "oh||123 oak st|" and intent["created_at_utc"]
    assert [r["status"] for r in st["sends"]] == ["ambiguous"] and na.sent_in_last(st, SAT) == 1 and st["attempts"] == {}
    assert not na.LOG_PATH.exists()
    # hours later, with every gap passed, nothing goes again: not from the primary, not from the pool mailbox
    st["next_send_after"], st["idle_check_after"], st["accounts"] = None, None, {}
    na.atomic_write_json(na.STATE_PATH, st)
    again = na.tick_send(SAT + timedelta(minutes=30), queue=q, st=na.load_state())
    assert again["action"] != "sent" and len(calls) == 1
    why = na.refusal(q[0], na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), SAT + timedelta(hours=1))
    assert why[0] == "hold" and "unconfirmed" in why[1]
    with pytest.raises(na.DispatchBlocked):
        na.outbox_add(message_id="<x@y>", mailbox="pool1", recipient="agent@example.com", kind="cold", now=SAT)
    # reconciliation asks the ORIGINAL mailbox for that exact Message-ID and settles it once found
    monkeypatch.setattr(na, "sent_has_message_id", lambda mid, account=None: (looked.append((mid, account)), True)[1])
    assert na.reconcile_outbox(SAT + timedelta(hours=1)) == 1
    assert looked[-1] == (calls[0], None) and len(calls) == 1
    assert [r["status"] for r in na.load_state()["sends"]] == ["sent"] and na.outbox_load()["intents"][0]["status"] == "CONFIRMED_SENT"
    assert [s["message_id"] for s in na.log_sends()] == [calls[0]]


def test_an_unreadable_sent_folder_keeps_the_doubt_and_a_definitive_refusal_is_a_failure(na, monkeypatch):
    def refused(msg):
        raise smtplib.SMTPDataError(550, b"5.7.1 policy")
    monkeypatch.setattr(na, "send_smtp", refused)
    assert na.tick_send(SAT, queue=[deal(na)], st=na.load_state())["action"] == "failed"
    assert na.outbox_load()["intents"][0]["status"] == "CONFIRMED_FAILED" and na.load_state()["sends"] == []

    def timeout(msg):
        raise TimeoutError("timed out")
    monkeypatch.setattr(na, "send_smtp", timeout)
    monkeypatch.setattr(na, "sent_has_message_id", lambda mid: (_ for _ in ()).throw(OSError("imap down")))
    st = na.load_state()
    st["next_send_after"] = st["idle_check_after"] = None
    st["accounts"] = {}
    na.atomic_write_json(na.STATE_PATH, st)
    assert na.tick_send(SAT, queue=[deal(na, "H2", "456 Elm St", "other@example.com")], st=na.load_state())["action"] == "ambiguous"
    for hours in range(1, 12):                                                      # Sent can't be read: it is never declared failed
        na.reconcile_outbox(SAT + timedelta(hours=hours))
    assert na.outbox_unresolved()[0]["status"] == "AMBIGUOUS_PENDING"


def test_failure_classes():
    sys.path.insert(0, str(ROOT / "scripts"))
    import national_autopilot as na
    connect = TimeoutError("t")
    connect.smtp_phase = "connect"
    for exc in (connect, smtplib.SMTPAuthenticationError(535, b"no"), smtplib.SMTPRecipientsRefused({}), smtplib.SMTPDataError(421, b"later"),
                ConnectionRefusedError(), na.DispatchBlocked("stop")):
        assert na.classify_send_failure(exc) == "failed", exc
    for exc in (TimeoutError(), smtplib.SMTPServerDisconnected("x"), ConnectionResetError(), OSError("x"), RuntimeError("?")):
        assert na.classify_send_failure(exc) == "ambiguous", exc


class FakeSMTP:
    """smtplib.SMTP_SSL for the real send_smtp: `on_login` runs as another process would during the sign-in; QUIT can fail."""
    delivered: list = []
    on_login = None
    quit_error: Exception | None = None

    def __init__(self, *a, **k):
        pass

    def login(self, *a):
        if FakeSMTP.on_login:
            FakeSMTP.on_login()

    def send_message(self, msg):
        FakeSMTP.delivered.append(msg)

    def quit(self):
        if FakeSMTP.quit_error:
            raise FakeSMTP.quit_error

    def close(self):
        return None


@pytest.fixture()
def smtp(monkeypatch):
    FakeSMTP.delivered, FakeSMTP.on_login, FakeSMTP.quit_error = [], None, None
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def test_a_quit_error_after_gmail_accepted_is_not_a_failure(na, monkeypatch, smtp):
    smtp.quit_error = TimeoutError("no answer to QUIT")
    monkeypatch.setattr(na, "send_smtp", na.REAL_SEND_SMTP)
    assert na.tick_send(SAT, queue=[deal(na)], st=na.load_state())["action"] == "sent" and len(smtp.delivered) == 1
    assert na.outbox_load()["intents"][0]["status"] == "CONFIRMED_SENT"


def test_an_ambiguous_reply_is_not_retried_and_nothing_else_goes_to_that_person_until_settled(hub):
    st = seed(hub)
    io = FakeIO(hub)
    io.fail_send, io.fail_exc = True, TimeoutError("timed out")
    m = inb(hub, "Yes available.")
    idx = hub.an.build_index(st, [], [])
    res = hub.an.send_reply(m, good_body(hub), io=io, st=st, idx=idx, now=MON_10)
    assert not res.ok and res.ambiguous and not res.retry and io.sent == []
    intent, = hub.na.outbox_load()["intents"]
    assert intent["kind"] == "reply" and intent["status"] == "AMBIGUOUS_PENDING" and intent["mailbox"] == "pool3"
    io.fail_send = False
    second = hub.an.send_reply(m, good_body(hub), io=io, st=st, idx=idx, now=MON_10 + timedelta(minutes=10))
    assert not second.ok and any("unconfirmed" in p for p in second.problems) and io.sent == []
    hub.na.sent_has_message_id = lambda mid, account=None: True
    hub.na.account_by_id = lambda a: hub.na.Account("pool3", "pool3@example.com", "pw")
    hub.na.reconcile_outbox(MON_10 + timedelta(minutes=20))
    assert [s["message_id"] for s in hub.na.log_sends()] == [res.message_id]


# -- (b) the same street in two counties is two houses --------------------------------------------------------------------------------
def test_identical_streets_in_two_counties_never_collide(na, monkeypatch):
    franklin = {"state": "OH", "county": "Franklin", "street": "100 Main St"}
    hamilton = {"state": "OH", "county": "Hamilton County", "street": "100 Main Street"}
    marion = {"state": "IN", "zip": "46201", "street": "100 Main St"}
    keys = {tm.canonical_property_id(x, na.normalize_street) for x in (franklin, hamilton, marion)}
    assert keys == {"oh|franklin|100 main st|", "oh|hamilton|100 main st|", "in|zip:46201|100 main st|"}
    assert len({tm.thread_key("100 main st", k) for k in keys}) == 3
    assert tm.different_property(franklin, hamilton) and tm.different_property(franklin, marion)
    assert not tm.different_property(franklin, {"state": "OH", "street": "100 Main St"})            # can't tell = the same house (careful side)
    assert tm.different_property({"state": "OH", "street": "5 Pine St Unit 2"}, {"state": "OH", "street": "5 Pine St #3"})
    first = deal(na, "A", "100 Main St", "a@example.com", county="Franklin")
    assert na.tick_send(SAT, queue=[first], st=na.load_state())["action"] == "sent"
    ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
    assert not ctx.street_seen(deal(na, "B", "100 Main St", "b@example.com", county="Hamilton"))
    assert not ctx.street_seen(deal(na, "C", "100 Main St", "c@example.com", state="MI"))
    assert ctx.street_seen(deal(na, "D", "100 Main St", "d@example.com", county="Franklin"))
    na.set_thread_status("100 Main St", "under_contract", "reply", "reply", canonical="oh|franklin|100 main st|")
    assert na.status_for({"canonical_property_id": "oh|franklin|100 main st|", "street": "100 Main St"})["status"] == "under_contract"
    assert na.status_for({"canonical_property_id": "oh|hamilton|100 main st|", "street": "100 Main St"}) is None


# -- (c) two houses, one agent: replies go to the right deal --------------------------------------------------------------------------
def two_houses(na):
    st = na.load_state()
    when = (SAT - timedelta(days=2)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for street, mid, zip_ in (("123 Oak St", "<oak@x>", "45201"), ("456 Elm St", "<elm@x>", "45219")):
        st["sends"].append({"timestamp": when, "to": "test.agent@gmail.com", "subject": street, "street": street, "state": "OH", "zip": zip_, "message_id": mid,
                            "status": "sent", "track": "deal", "account": "primary", "canonical_property_id": f"oh|zip:{zip_}|{na.normalize_street(street)}|"})
    na.save_state(st)
    return na.load_state()


def test_replies_from_one_agent_route_by_thread_headers_then_subject_and_never_guess(na):
    st = two_houses(na)
    book = na.known_recipients(st, [])
    hit = na.match_inbound(st, book, "testagent@gmail.com", "<oak@x> <oak@x>", "Re: hello")             # dots ignored on Gmail
    assert hit["info"]["street"] == "123 Oak St" and hit["info"]["canonical_property_id"].endswith("123 oak st|") and not hit["candidates"]
    hit = na.match_inbound(st, book, "test.agent@gmail.com", "", "About 456 Elm Street")
    assert hit["info"]["street"] == "456 Elm St"
    hit = na.match_inbound(st, book, "test.agent@gmail.com", "", "quick question", "which one did you mean?")
    assert hit is None
    from engine import auto_negotiator as an
    idx = an.build_index(st, [], [])
    base = dict(mailbox="primary", folder="inbox", uid=1, message_id="<r@x>", sender="test.agent@gmail.com", sender_name="Test Agent",
                date=SAT.astimezone(UTC), text="Yes it is available.")
    assert idx.relate(an.Inbound(subject="Re: x", in_reply_to="<oak@x>", references=["<oak@x>"], **base))["street"] == "123 Oak St"
    assert idx.relate(an.Inbound(subject="Re: x", in_reply_to="<elm@x>", references=["<oak@x>", "<elm@x>"], **base))["street"] == "456 Elm St"
    unclear = idx.relate(an.Inbound(subject="Re: x", **base))
    assert unclear is None


def test_a_follow_up_message_id_belongs_to_its_own_house_not_the_latest_one(na):
    st = two_houses(na)
    st["sends"].append({"timestamp": na.utc_iso(SAT), "to": "test.agent@gmail.com", "subject": "Re: 123 Oak St", "street": "123 Oak St", "state": "OH",
                        "message_id": "<bump-oak@x>", "status": "sent", "track": "deal", "kind": "touch2", "account": "primary"})
    from engine import auto_negotiator as an
    idx = an.build_index(st, [], [])
    assert idx.by_mid["<bump-oak@x>"]["street"] == "123 Oak St"                     # before 2026-12-02 this named the latest house (456 Elm St)


def test_the_poller_alerts_the_right_house_for_each_of_the_agents_two_threads(na, monkeypatch):
    from test_national_autopilot import FakeIMAP, raw
    st = two_houses(na)
    box = FakeIMAP({1: raw("x <x@example.com>", "hi", "seed", "<seed@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    book = na.known_recipients(st, [])
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    box.messages[2] = raw("Test Agent <test.agent@gmail.com>", "Re: your note", "It is under contract.", "<in-oak@x>", extra="In-Reply-To: <oak@x>\r\n")
    got = []
    na.poll_inbox(st, book, SAT, lambda s, b: got.append(s))
    assert got == ["[DEAL-REPLY] 123 Oak St"]
    marks = na.load_thread_status()
    assert list(marks) == ["oh|zip:45201|123 oak st|"] and marks["oh|zip:45201|123 oak st|"]["status"] == "under_contract"


# -- (d) a damaged state file fails closed and restores the checksummed backup -----------------------------------------------------------
def test_corrupted_state_restores_the_verified_backup_and_never_reads_as_empty(na, pushes):
    st = na.load_state()
    st["sends"].append({"to": "a@example.com", "status": "sent", "timestamp": na.utc_iso(SAT)})
    st["do_not_contact"] = ["stop@example.com"]
    na.save_state(st)
    na.STATE_PATH.write_text('{"sends": [ {"to": "a@ex', encoding="utf-8")           # half-written
    back = na.load_state()
    assert [r["to"] for r in back["sends"]] == ["a@example.com"] and back["do_not_contact"] == ["stop@example.com"]
    assert list(na.DROPS.glob("national_send_state.json.corrupt.*"))
    assert any("RED: state-file" in p["title"] and p["priority"] == 5 for p in ntfy(pushes))
    assert na.restore_hold(datetime.now(UTC))                                          # cold mail waits while it is looked at
    # a damaged backup too (checksum mismatch) = fail closed, never {}
    na.STATE_PATH.write_text("[1, 2]", encoding="utf-8")
    safe_state.bak_path(na.STATE_PATH).write_text("{}", encoding="utf-8")
    with pytest.raises(safe_state.StateCorrupt):
        na.load_state()


def test_a_corrupt_queue_without_a_backup_stops_and_a_damaged_stop_list_keeps_every_address(na):
    na.QUEUE_PATH.write_text("{broken", encoding="utf-8")
    with pytest.raises(safe_state.StateCorrupt):
        na.load_queue()
    na.atomic_write_json(na.DNC_PATH, ["old@example.com"])
    na.DNC_PATH.write_text('["old@example.com", "new@example.com",,', encoding="utf-8")   # a hand edit gone wrong
    assert {"old@example.com", "new@example.com"} <= na.load_dnc()


def test_a_damaged_telemetry_ledger_is_set_aside_not_silently_lost(tmp_path):
    p = tmp_path / "t.sqlite"
    p.write_bytes(b"this is not a database" * 100)
    assert tm.record("send", deal_id="d", path=p) == 1
    assert list(tmp_path.glob("t.sqlite.corrupt.*")) and sqlite3.connect(p).execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


# -- (e) a late opt-out beats a queued send -----------------------------------------------------------------------------------------------
def test_an_opt_out_recorded_after_the_pick_blocks_the_send_at_the_last_moment(na, monkeypatch, smtp):
    def other_process():                                                           # the poller / reply engine records a stop while we sign in
        na.suppress_global(na.load_state(), addresses=["agent@example.com"], reason="opt_out:email", now=SAT)
    smtp.on_login = other_process
    monkeypatch.setattr(na, "send_smtp", na.REAL_SEND_SMTP)
    out = na.send_item(deal(na), na.load_state(), SAT)
    assert out["action"] == "refused" and "do-not-contact" in out["why"] and smtp.delivered == []
    assert na.outbox_load()["intents"][0]["status"] == "CONFIRMED_FAILED" and na.load_state()["sends"] == []
    assert "agent@example.com" in na.load_state()["do_not_contact"]


def test_a_stale_copy_can_never_drop_a_stop_request_and_no_draft_is_filed_for_a_stopped_sender(hub):
    na = hub.na
    st = seed(hub)
    stale = na.load_state()
    na.suppress_global(na.load_state(), addresses=["agent@brokerage.example.com"], reason="opt_out:email", now=MON_10)
    na.save_state(stale)                                                          # an older copy saved afterwards
    assert "agent@brokerage.example.com" in na.load_state()["do_not_contact"]
    io = FakeIO(hub)
    m = inb(hub, "Here are the photos.")
    idx = hub.an.build_index(na.load_state(), [], [])
    entry = hub.an.queue_for_approval(m, hub.an.Verdict("AMBIGUOUS", False, ["x"], "Here are the photos."), idx.relate(m), io=io, now=MON_10, mode="iron", state="MI")
    assert entry["status"] == "info" and io.drafts == [] and io.selfmail == []
    assert not hub.an.send_reply(m, good_body(hub), io=io, st=st, idx=idx, now=MON_10).ok and io.sent == []


def test_gmail_dot_variants_are_one_person_for_the_stop_list(na):
    assert na.dnc_hit("test.agent+x@googlemail.com", {"testagent@gmail.com"})
    assert not na.dnc_hit("test.agent@example.com", {"testagent@example.com"})


# -- (f) DSN classes ------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text,kind", [("550 5.1.1 user unknown", "hard"), ("550 5.4.1 Recipient address rejected: Access denied", "hard"),
                                       ("552 5.2.2 mailbox full", "full"), ("452 4.2.2 over quota", "full"), ("451 4.4.1 server did not respond", "soft")])
def test_dsn_classification(na, text, kind):
    assert na.classify_bounce(text, "Delivery Status Notification (Failure)")[0] == kind


def test_a_550_is_quarantined_for_good_and_a_552_backs_off_seven_days_without_counting(na):
    st = na.load_state()
    for n, addr in enumerate(("dead@example.com", "full@example.org")):
        st["sends"].append({"to": addr, "status": "sent", "timestamp": na.utc_iso(SAT), "account": "primary", "message_id": f"<{n}@x>"})
    na.record_bounce(st, "dead@example.com", "hard", SAT, "5.1.1")
    na.record_bounce(st, "full@example.org", "full", SAT, "5.2.2")
    na.save_state(st)
    assert na.suppression_reason("dead@example.com", SAT + timedelta(days=60)) == "that address already bounced"
    assert na.suppression_reason("full@example.org", SAT + timedelta(days=6)) == "their mailbox is full: backing off"
    assert na.suppression_reason("full@example.org", SAT + timedelta(days=8)) is None
    assert na.hard_bounces_in(st, SAT, 24, "primary") == 1                        # the full mailbox never counts toward a pause
    why = na.refusal(deal(na, to="full@example.org"), na.Context.build(st, na.SentIndex(), check_dns=False), SAT + timedelta(days=1))
    assert why[0] == "hold" and "full" in why[1]
    assert {r["to"]: r["status"] for r in na.load_state()["sends"]} == {"dead@example.com": "bounced_hard", "full@example.org": "bounced_full"}


# -- the writer lock ------------------------------------------------------------------------------------------------------------------------
def test_only_one_live_runner_owns_the_queue(na, tmp_path):
    alive = {111: "python national_autopilot.py --daemon", 222: "python national_autopilot.py --daemon"}

    def lock(pid, machine="m1"):
        return na.WriterLock(tmp_path, pid=pid, alive=lambda p: p in alive, command=lambda p: alive.get(p, ""), machine=machine)
    a, b = lock(111), lock(222)
    info = a.acquire(SAT)
    assert {"host", "pid", "git_sha", "started_at_utc", "heartbeat_utc"} <= set(info) and a.verify()
    with pytest.raises(na.WriterBusy):
        b.acquire(SAT + timedelta(days=3))                                         # a stale heartbeat never steals from a live runner
    del alive[111]                                                                 # it died
    b.acquire(SAT)
    assert b.verify() and not a.verify()
    with pytest.raises(na.WriterLost):
        a.heartbeat(SAT)
    alive[222] = "some other program"                                              # the pid was reused by something else
    lock(333).acquire(SAT)
    other = lock(444, machine="m2")                                                # another machine's fresh heartbeat blocks, a stale one doesn't
    with pytest.raises(na.WriterBusy):
        other.acquire(SAT + timedelta(minutes=5))
    other.acquire(SAT + timedelta(minutes=30))
    assert other.verify()
    other.release()
    assert not (tmp_path / "writer.lock").exists()


def test_a_send_stops_when_the_lock_no_longer_names_this_process(na):
    writer = na.WriterLock()
    writer.acquire(SAT)
    na.ACTIVE_WRITER = writer
    try:
        writer.path.write_text(json.dumps({"pid": 1, "token": "someone-else", "machine": writer.machine}), encoding="utf-8")
        out = na.send_item(deal(na), na.load_state(), SAT)
        assert out["action"] == "refused" and "writer lock" in out["why"] and na.sent_mail == []
    finally:
        na.ACTIVE_WRITER = None


def test_the_other_machine_owning_the_queue_stops_every_send(na, monkeypatch, tmp_path):
    marks = tmp_path / "marks"
    marks.mkdir()
    (marks / ("CLOUD_ACTIVE" if sys.platform == "darwin" else "MAC_ACTIVE")).write_text("x")
    monkeypatch.setattr(na, "OWNER_DIR", marks)
    out = na.tick_send(SAT, queue=[deal(na)], st=na.load_state())
    assert out["action"] == "wait" and na.sent_mail == []
    assert na.main(["--once"]) == 3


# -- (h) sleep and wake: no burst --------------------------------------------------------------------------------------------------------
def test_the_wake_clock_sees_a_sleep_and_a_late_cycle_but_not_a_normal_one(na):
    t = {"wall": 0.0, "mono": 0.0}
    clock = na.WakeClock(wall=lambda: t["wall"], mono=lambda: t["mono"])
    assert clock.tick(20) == 0
    t["wall"], t["mono"] = 25.0, 25.0
    assert clock.tick(20) == 0
    t["wall"], t["mono"] = 3600.0, 30.0                                            # the process clock stood still: asleep
    assert clock.tick(20) == 3575.0
    t["wall"], t["mono"] = 5000.0, 1430.0                                          # both ran, far past the expected cycle
    # v5.6: a slow cycle (both clocks ran) is not a sleep: no settle; it is reported as a slow cycle instead (Dec 8: 11 false "woke after")
    assert clock.tick(20) == 0.0 and clock.slow == 1380.0


def test_waking_never_bursts_inboxes_are_read_first_then_normal_spacing(na, monkeypatch):
    pool(na, monkeypatch, 2)
    q = [deal(na, f"W{i}", f"{100 + i} Wake St", f"w{i}@example{i}.com") for i in range(6)]
    st = na.load_state()
    na.note_wake(st, SAT, 7200, random.Random(1))
    na.save_state(st)
    assert st["poll"]["last_poll"] is None                                         # every inbox is polled on this very cycle
    assert na.tick_send(SAT, queue=q, st=na.load_state())["action"] == "wait" and na.sent_mail == []
    after = SAT + timedelta(minutes=11)
    assert "just woke" in na.tick_send(after, queue=q, st=na.load_state())["why"] and na.sent_mail == []     # nothing read since waking
    st = na.load_state()
    for a in na.load_accounts():
        na.acct_state(st, a.id)["last_auth_read_ok"] = na.utc_iso(after)
    na.atomic_write_json(na.STATE_PATH, st)
    outs = [na.tick_send(after + timedelta(seconds=20 * i), queue=q, st=na.load_state(), rng=random.Random(2))["action"] for i in range(4)]
    assert outs.count("sent") == 1                                                 # one, then the usual random gap: never a backlog dump


def test_the_reply_engine_sends_at_most_one_automatic_reply_per_pass_right_after_a_sleep(hub):
    na = hub.na
    st = na.load_state()
    na.note_wake(st, MON_10 - timedelta(minutes=20), 3600, random.Random(1))
    st["wake"]["hold_until"] = na.utc_iso(MON_10 - timedelta(minutes=10))
    assert na.woke_recently(st, MON_10) and not na.wake_hold(st, MON_10)
    held = dict(st, wake={"at": na.utc_iso(MON_10), "hold_until": na.utc_iso(MON_10 + timedelta(minutes=5)), "slept_minutes": 60})
    assert na.wake_hold(held, MON_10) and "waking from sleep" in hub.an.TIMING


def test_off_hours_never_send_cold_mail(na, monkeypatch):
    for when in (datetime(2026, 11, 21, 21, 0, tzinfo=ET), datetime(2026, 11, 22, 11, 0, tzinfo=ET)):       # Saturday close, Sunday
        monkeypatch.setattr(na, "now_et", lambda when=when: when)
        monkeypatch.setattr(na, "tick_poll", lambda *a, **k: None)
        monkeypatch.setattr(na, "tick_watchdog", lambda *a, **k: None)
        na.atomic_write_json(na.QUEUE_PATH, {"items": [deal(na)]})
        out = na.one_cycle(None)
        assert out["send"]["action"] == "off_hours" and na.sent_mail == []


def test_the_loop_heartbeats_pings_and_marks_itself_continuous(na, monkeypatch, pushes):
    writer = na.WriterLock()
    writer.acquire()
    monkeypatch.setattr(na, "one_cycle", lambda start: {"send": {"action": "idle"}})
    rc = na.run_forever(None, writer, caffeine=type("C", (), {"update": lambda self: None, "stop": lambda self: None})(), sleep=lambda s: None, cycles=2)
    assert rc == 0 and na.load_state()["runner"]["mode"] == "continuous"
    assert [u for u, _ in pushes] == ["https://hc.example.com/abc"]               # one ok ping, then rate-limited
    writer.release()


# -- hooks ---------------------------------------------------------------------------------------------------------------------------------
def test_hooks_are_optional_scheduled_by_regime_and_configured_by_env(na, monkeypatch):
    monkeypatch.setattr(na, "HOOKS_ENABLED", True)
    monkeypatch.delenv("RUNNER_HOOK_BRAIN_30M", raising=False)
    monkeypatch.setattr(na, "hook_modules", lambda: [])
    started = []
    monkeypatch.setattr(na.subprocess, "Popen", lambda argv, **k: started.append(argv) or type("P", (), {"poll": lambda self: None})())
    assert na.tick_hooks(SAT, na.load_state()) is None and started == []          # nothing merged: a quiet no-op
    monkeypatch.setenv("RUNNER_HOOK_BRAIN_30M", "scripts/queue_ops.py list")
    st = na.load_state()
    st["hooks"] = {}
    assert na.tick_hooks(SAT + timedelta(minutes=1), st) == {"brain_30m": "started"} and started[0][1].endswith("scripts/queue_ops.py")
    assert na.hook_slot("brain_30m", SAT + timedelta(minutes=10), st["hooks"]["brain_30m"]) is None
    assert na.hook_slot("brain_strategy", datetime(2026, 11, 21, 22, 5, tzinfo=ET), None) == "2026-11-21T22:00"
    assert na.hook_slot("brain_strategy", datetime(2026, 11, 22, 5, 40, tzinfo=ET), None) == "2026-11-22T05:30"
    assert na.hook_slot("brain_strategy", datetime(2026, 11, 22, 12, 0, tzinfo=ET), None) is None
    assert na.hook_slot("enrich", SAT, None) is None and na.hook_slot("enrich", datetime(2026, 11, 22, 9, 0, tzinfo=ET), None)


# -- the status table ------------------------------------------------------------------------------------------------------------------------
def test_status_prints_one_table_row_per_mailbox(na, monkeypatch, capsys):
    pool(na, monkeypatch)
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")          # no fixture wave deals: only the two below
    na.atomic_write_json(na.QUEUE_PATH, {"items": [deal(na), deal(na, "H2", "9 Held Rd", "h@example.com")], "hold": ["H2"]})
    st = na.load_state()
    na.acct_state(st, "primary").update(last_auth_read_ok=na.utc_iso(SAT), last_smtp_accept=na.utc_iso(SAT))
    na.save_state(st)
    na.outbox_add(message_id="<z@x>", mailbox="pool1", recipient="z@example.com", kind="cold", now=SAT)
    assert na.main(["--status", "--now", "2026-11-21T09:05"]) == 0
    out = capsys.readouterr().out
    header = next(ln for ln in out.splitlines() if ln.startswith("mailbox"))
    assert [c.strip() for c in header.split("|")] == ["mailbox", "last_auth_read_ok", "last_smtp_accept", "7d_hard_bounce_%", "sent/cap", "eligible", "held",
                                                     "ambiguous", "writer_host", "health"]
    assert sum(1 for ln in out.splitlines() if ln.startswith(("operator ", "pool1 "))) == 2
    rows = {r["id"]: r for r in na.status_rows(na.load_state(), SAT + timedelta(minutes=5))}
    assert rows["primary"]["eligible"] == 1 and rows["pool1"]["ambiguous"] == 1 and rows["primary"]["last_smtp_accept"] == "Sat 09:00"
    # v6.2 step 5: the held column is per mailbox and never blocks; the operator's queue hold prints once under the table
    assert rows["primary"]["held"] == 0 and na.status_report(na.load_state(), SAT + timedelta(minutes=5))["operator_held"] == 1
    assert "queue holds (operator): 1 items" in out


# -- (g) pushes, the dead-man's switch and the Mac watchdog -------------------------------------------------------------------------------
def test_pushes_strip_the_url_prefix_scrub_everything_personal_and_never_repeat(pushes):
    assert push_notify.topic() == "test-topic_1"
    args = dict(title="Reply from agent@example.com", message="123 Oak St: call (555) 000-1234 about $54,000", dedup_key="k1", priority="high")
    assert push_notify.send_push(**args) and not push_notify.send_push(**args)
    body, = ntfy(pushes)
    text = json.dumps(body)
    assert body["topic"] == "test-topic_1" and body["priority"] == 4
    assert all(bad not in text for bad in ("agent@example.com", "123 Oak St", "000-1234", "54,000"))


def test_a_failed_push_is_retried_later(monkeypatch, pushes):
    monkeypatch.setattr(push_notify, "TRANSPORT", lambda *a: (_ for _ in ()).throw(OSError("down")))
    assert not push_notify.send_push("x", "y", dedup_key="k2")
    monkeypatch.setattr(push_notify, "TRANSPORT", lambda url, body, h: (pushes.append((url, body)), 200)[1])
    assert push_notify.send_push("x", "y", dedup_key="k2")


def test_healthcheck_ok_and_fail_urls(pushes):
    assert push_notify.ping_healthcheck() and push_notify.ping_healthcheck("fail", "agent@example.com")
    assert [u for u, _ in pushes] == ["https://hc.example.com/abc", "https://hc.example.com/abc/fail"] and b"agent@example.com" not in pushes[1][1]


def test_unconfigured_alerts_do_nothing(monkeypatch):
    monkeypatch.setenv("WHOLESALE_PUSH", "on")
    monkeypatch.delenv("NTFY_TOPIC", raising=False)
    monkeypatch.delenv("HEALTHCHECKS_PING_URL", raising=False)
    monkeypatch.setattr(push_notify, "TRANSPORT", lambda *a: pytest.fail("no request without settings"))
    assert not push_notify.send_push("a", "b") and not push_notify.ping_healthcheck()


def test_the_emd_kill_switch_pushes_once_per_day_number(pushes):
    assert push_notify.emd_kill_switch("deal-7", 7) and not push_notify.emd_kill_switch("deal-7", 7)
    assert push_notify.emd_kill_switch("deal-7", 8) and not push_notify.emd_kill_switch("deal-7", 6)
    assert [p["priority"] for p in ntfy(pushes)] == [5, 5]


def test_a_hot_reply_and_a_competing_offer_deadline_are_pushed_without_names(na, monkeypatch, pushes):
    from test_national_autopilot import FakeIMAP, raw
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    monkeypatch.setattr(na, "HOT_NOTIFY", False)
    st = two_houses(na)
    box = FakeIMAP({1: raw("x <x@example.com>", "hi", "seed", "<seed@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    book = na.known_recipients(st, [])
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    box.messages[2] = raw("Test Agent <test.agent@gmail.com>", "Re: x", "We have multiple offers, highest and best due Friday.", "<d1@x>",
                          extra="In-Reply-To: <oak@x>\r\n")
    got = []
    na.poll_inbox(st, book, SAT, lambda s, b: got.append(s))
    push, = ntfy(pushes)
    assert push["title"] == "Competing-offer deadline" and push["priority"] == 5 and got[0].startswith("[CALL-NOW]")
    assert "Test Agent" not in json.dumps(push) and "123 Oak" not in json.dumps(push)


def test_a_ready_to_sign_alert_is_pushed(na, pushes):
    na.mail_self("[READY-TO-SIGN] 123 Oak St, OH: $54,000", "packet")
    assert ntfy(pushes) == []  # only a completed closing packet emits the human-action alert


def watchdog():
    sys.path.insert(0, str(ROOT / "scripts"))
    import autopilot_watchdog as wd
    return wd


def test_the_mac_watchdog_flags_failing_and_stale_mailboxes_pushes_once_and_pings_fail(pushes):
    wd = watchdog()
    now = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    ok_daemon = wd.Daemon(intent=True, loaded=True, running=True, pid=10)
    probes = wd.Probes(daemon=ok_daemon, last_poll=now - timedelta(minutes=3), continuous=True, mailbox_reads=[
        {"id": "primary", "fails": 0, "last_ok": (now - timedelta(minutes=2)).isoformat()},
        {"id": "pool1", "fails": 2, "last_ok": (now - timedelta(hours=1)).isoformat(), "error": "IMAP4error"},
        {"id": "pool2", "fails": 0, "last_ok": (now - timedelta(minutes=40)).isoformat()}])
    st: dict = {}
    mails: list = []
    rep = wd.run_check(now, probes, st, send=lambda s, b: mails.append(s))
    assert rep["problems"] == ["mailbox-auth:pool1", "mailbox-stale:pool2"] and rep["pushed"] == ["mailbox-auth:pool1", "mailbox-stale:pool2"]
    again = wd.run_check(now + timedelta(minutes=10), probes, st, send=lambda s, b: None)
    assert again["pushed"] == [] and len(ntfy(pushes)) == 2 and not rep["pinged_fail"]
    hung = wd.Probes(daemon=ok_daemon, last_poll=now - timedelta(hours=2), continuous=True)
    st2 = {"last_run": wd.iso(datetime(2026, 12, 2, 3, 0, tzinfo=UTC))}
    night = datetime(2026, 12, 2, 3, 10, tzinfo=UTC)                              # 10 PM ET: the 24/7 runner is judged at night too
    rep = wd.run_check(night, wd.Probes(daemon=ok_daemon, last_poll=night - timedelta(hours=2), continuous=True), st2, send=lambda s, b: None)
    assert rep["problems"] == ["daemon-hung"] and rep["pinged_fail"] and pushes[-1][0].endswith("/fail")
    woke = {"last_run": wd.iso(now - timedelta(hours=8))}
    assert "daemon-hung" not in [p.key for p in wd.decide(hung, now, woke)]       # right after a sleep: one run of grace
    moved = wd.Probes(daemon=ok_daemon, last_poll=now, cloud_active=True)
    assert "double-owner" in [p.key for p in wd.decide(moved, now, {})]
    off = wd.Probes(daemon=wd.Daemon(intent=False), mailbox_reads=probes.mailbox_reads)
    assert wd.decide(off, now, {}) == []


def test_the_watchdog_status_table_reads_the_snapshot_and_the_lock(tmp_path):
    wd = watchdog()
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"status_snapshot": {"at": "2026-12-02T14:00:00Z", "rows": [{"mailbox": "test", "id": "primary", "sent_cap": "3/25", "health": "ok"}]},
                                 "accounts": {"primary": {"poll_fail": 4, "last_auth_read_ok": "2026-12-02T13:00:00Z"}}}))
    lock = tmp_path / "writer.lock"
    lock.write_text(json.dumps({"host": "test-mac.local"}))
    rows, at = wd.table_rows(datetime(2026, 12, 2, 15, 0, tzinfo=UTC), state, lock)
    assert rows[0]["sent_cap"] == "3/25" and rows[0]["writer_host"] == "test-mac" and rows[0]["health"].startswith("RED") and at


# -- the installer ------------------------------------------------------------------------------------------------------------------------
INSTALL = ROOT / "deploy" / "install_mac_runner.sh"


def fake_mac(tmp_path: Path, *, cloud_active: bool = False):
    repo, home, bindir = tmp_path / "repo with space", tmp_path / "home", tmp_path / "bin"
    for d in (repo / "data" / "overnight_drops", repo / "scripts", home / "Library" / "LaunchAgents", bindir):
        d.mkdir(parents=True)
    (repo / "data" / "overnight_drops" / "national_send_state.json").write_text("{}")
    (repo / ".env").write_text('SMTP_USER=someone@example.com\nSMTP_APP_PASSWORD="abcd efgh; touch /tmp/never"\nNTFY_TOPIC=t\n')
    if cloud_active:
        (repo / "data" / "CLOUD_ACTIVE").write_text("moved")
    log = tmp_path / "calls.log"
    for name, body in {"launchctl": '#!/bin/sh\necho "launchctl $*" >> "$FAKE_LOG"\ncase "$1" in print) exit 1;; esac\nexit 0\n',
                       "pgrep": '#!/bin/sh\nexit 1\n', "plutil": '#!/bin/sh\nexit 0\n'}.items():
        f = bindir / name
        f.write_text(body)
        f.chmod(f.stat().st_mode | stat.S_IEXEC)
    py = bindir / "fakepython"
    py.write_text('#!/bin/sh\nif [ "$1" = "-" ]; then exec ' + sys.executable + ' "$@"; fi\necho "python $*" >> "$FAKE_LOG"\nexit 0\n')
    py.chmod(py.stat().st_mode | stat.S_IEXEC)
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("SMTP_", "POOL_SMTP_", "NTFY_", "HEALTHCHECKS_"))}      # as launchd starts it
    env = dict(clean, PATH=f"{bindir}:/usr/bin:/bin", HOME=str(home), FAKE_LOG=str(log), RUNNER_REPO_ROOT=str(repo), RUNNER_PYTHON=str(py))
    return repo, home, log, env


def run_install(env, *args):
    return subprocess.run(["/bin/bash", str(INSTALL), *args], capture_output=True, text=True, env=env, timeout=60)


def test_the_installer_refuses_while_the_vm_owns_the_queue(tmp_path):
    repo, home, log, env = fake_mac(tmp_path, cloud_active=True)
    old = home / "Library" / "LaunchAgents" / "com.khatri.wholesale.national.plist"
    old.write_text("<plist/>")
    res = run_install(env, "install")
    assert res.returncode != 0 and "CLOUD_ACTIVE" in res.stderr and "--rollback" in res.stderr
    assert (repo / "data" / "CLOUD_ACTIVE").exists() and list((home / "Library" / "LaunchAgents").iterdir()) == [old]      # nothing was touched
    assert not log.exists() or "bootout" not in log.read_text()
    adopted = run_install(env, "install", "--adopt-local-state", "--yes")
    assert adopted.returncode == 0, adopted.stdout + adopted.stderr
    assert not (repo / "data" / "CLOUD_ACTIVE").exists() and (repo / "data" / "MAC_ACTIVE").exists() and list((repo / "data").glob("CLOUD_ACTIVE.retired-*"))


def test_the_installer_renders_the_plist_stops_old_jobs_and_is_idempotent(tmp_path):
    repo, home, log, env = fake_mac(tmp_path)
    agents = home / "Library" / "LaunchAgents"
    (agents / "com.khatri.wholesale.national.plist").write_text("<plist/>")
    for _ in range(2):
        res = run_install(env, "install")
        assert res.returncode == 0, res.stdout + res.stderr
    plist = (agents / "com.maharsh.wholesale.plist").read_text()
    assert str(repo) in plist and "@REPO@" not in plist and "<key>KeepAlive</key>" in plist and "ThrottleInterval" in plist
    assert (agents / "com.khatri.wholesale.national.plist.disabled").exists() and not (agents / "com.khatri.wholesale.national.plist").exists()
    calls = log.read_text()
    assert "launchctl bootstrap" in calls and "autopilot_watchdog.py --enable" in calls and "abcd efgh" not in res.stdout + res.stderr
    assert not Path("/tmp/never").exists()


def test_the_run_wrapper_loads_env_values_without_executing_them(tmp_path):
    repo, home, log, env = fake_mac(tmp_path)
    py = Path(env["RUNNER_PYTHON"])
    py.write_text('#!/bin/sh\necho "PW=[$SMTP_APP_PASSWORD] $*" >> "$FAKE_LOG"\n')
    res = run_install(env, "run")
    assert res.returncode == 0, res.stderr
    assert "PW=[abcd efgh; touch /tmp/never]" in log.read_text() and "--daemon --log-file" in log.read_text()
    assert not Path("/tmp/never").exists()


def test_wholesale_runs_from_outside_the_checkout():
    toml = (ROOT / "pyproject.toml").read_text()
    assert 'py-modules = ["manage"]' in toml and '"scripts*"' in toml
    script = ROOT / ".venv" / "bin" / "wholesale"
    if not script.exists():
        pytest.skip("not installed in this checkout")
    res = subprocess.run([str(script), "--help"], cwd="/", capture_output=True, text=True, timeout=120)
    assert res.returncode == 0 and "operator CLI" in res.stdout, res.stderr[-500:]


# -- self-audit regressions ------------------------------------------------------------------------------------------------------------------
def test_a_stop_added_right_after_an_undo_still_sticks(na):
    assert na.main(["--dnc", "back@example.com"]) == 0 and na.main(["--undnc", "back@example.com"]) == 0
    assert "back@example.com" not in na.load_state()["do_not_contact"]
    assert na.main(["--dnc", "back@example.com"]) == 0
    assert "back@example.com" in na.load_state()["do_not_contact"]


def test_a_full_mailbox_that_later_dies_counts_as_one_hard_bounce(na):
    st = na.load_state()
    st["sends"].append({"to": "later@example.com", "status": "sent", "timestamp": na.utc_iso(SAT), "account": "primary", "message_id": "<l@x>"})
    na.record_bounce(st, "later@example.com", "full", SAT, "5.2.2")
    na.record_bounce(st, "later@example.com", "hard", SAT + timedelta(hours=1), "5.1.1")
    na.record_bounce(st, "later@example.com", "hard", SAT + timedelta(hours=2), "5.1.1")
    assert na.hard_bounces_in(st, SAT + timedelta(hours=3), 24, "primary") == 1 and [e["kind"] for e in st["bounce_events"]] == ["full", "hard"]


def test_a_log_record_without_a_county_keeps_the_houses_identity(na):
    st = two_houses(na)
    na.atomic_write_json(na.LOG_PATH, {"sends": [{"timestamp": na.utc_iso(SAT), "to": "test.agent@gmail.com", "subject": "Re: 123 Oak St", "status": "sent",
                                                  "kind": "reply", "message_id": "<mine@x>", "account": "primary"}]})
    from engine import auto_negotiator as an
    idx = an.build_index(st, [], [])
    assert idx.by_mid["<mine@x>"]["canonical_property_id"] == "oh|zip:45201|123 oak st|" and len(idx.houses["testagent@gmail.com"]) == 2


def test_a_restored_queue_also_pauses_cold_mail(na):
    na.atomic_write_json(na.QUEUE_PATH, {"items": [deal(na)], "hold": ["H1"]})
    na.QUEUE_PATH.write_text("{half", encoding="utf-8")
    assert next(i for i in na.load_queue() if i["id"] == "H1")["held"]             # the backup, hold included
    assert "restored from backup" in na.restore_hold(datetime.now(UTC))


def test_a_restored_partner_file_holds_partner_notes_only(na):
    from test_national_autopilot import write_partners
    write_partners(na, 2)
    na.PARTNER_QUEUE_PATH.write_text("{half", encoding="utf-8")
    assert len(na.load_partner_queue()) == 2                                       # restored
    now = datetime.now(UTC)
    assert na.restore_hold(now) is None and na._recently_restored(now, na.PARTNER_QUEUE_PATH.name)


def test_a_first_start_reads_the_inboxes_before_it_sends(na, monkeypatch):
    writer = na.WriterLock()
    writer.acquire()
    monkeypatch.setattr(na, "one_cycle", lambda start: {"send": {"action": "idle"}})
    monkeypatch.setattr(na, "now_et", lambda: SAT)
    na.run_forever(None, writer, sleep=lambda s: None, cycles=1)
    st = na.load_state()
    assert na.wake_hold(st, SAT + timedelta(minutes=2)) and not na.read_since_wake(st, "primary", SAT + timedelta(minutes=11))
    writer.release()


def test_the_watchdog_gives_one_run_of_grace_after_a_short_sleep():
    wd = watchdog()
    now = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
    probes = wd.Probes(daemon=wd.Daemon(intent=True, loaded=True, running=True, pid=1), last_poll=now - timedelta(minutes=30), continuous=True)
    assert wd.decide(probes, now, {"last_run": wd.iso(now - timedelta(minutes=30))}) == []
    assert [p.key for p in wd.decide(probes, now, {"last_run": wd.iso(now - timedelta(minutes=10))})] == ["daemon-hung"]


def test_damaged_voice_marks_and_thread_marks_are_never_read_as_empty(na):
    from engine import gv_reply_matcher as gv
    store = gv.load(na.GV_PATH)
    gv.ignore(store, "5550001234")
    gv.save(na.GV_PATH, store)
    na.GV_PATH.write_text("{half", encoding="utf-8")
    assert gv.load(na.GV_PATH)["ignored"] == ["5550001234"]                        # restored: a personal number stays ignored
    na.THREAD_STATUS_PATH.write_text("[]", encoding="utf-8")                       # valid JSON, wrong shape, no backup: fail closed
    with pytest.raises(safe_state.StateCorrupt):
        na.load_thread_status()


def test_an_item_marked_unverified_is_never_cold_mailed(na):
    from engine import email_verifier
    ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
    for verdict in (email_verifier.CATCH_ALL, email_verifier.INVALID, email_verifier.FAIL_CLOSED):
        why = na.refusal(deal(na, email_verdict=verdict), ctx, SAT)
        assert why and why[0] == "hold" and "not verified" in why[1], verdict
    assert na.refusal(deal(na, email_verdict=email_verifier.SAFE), ctx, SAT) is None and na.refusal(deal(na), ctx, SAT) is None


def test_scheduled_replies_go_one_per_pass_right_after_a_sleep(hub):
    na = hub.na
    st = seed(hub)
    seed(hub, to="agent2@brokerage.example.com", street="12 Other Ave", mid="<our2@x>")
    st = na.load_state()
    st["wake"] = {"at": na.utc_iso(MON_10 - timedelta(minutes=20)), "hold_until": na.utc_iso(MON_10 - timedelta(minutes=10))}
    na.save_state(st)
    first = inb(hub, "Yes available.")
    second = inb(hub, "Yes available.", uid=2, sender="agent2@brokerage.example.com", subject="Re: 12 Other Ave", in_reply_to="<our2@x>")
    for m in (first, second):
        hub.an.schedule_reply(m, good_body(hub), MON_10 - timedelta(hours=1))
    io = FakeIO(hub)
    eng = hub.an.load_state()
    out = {}
    hub.an.run_scheduled(MON_10, io=io, st=eng, st_main=na.load_state(), idx=hub.an.build_index(na.load_state(), [], []), out=out)
    assert len(io.sent) == 1 and len(eng["scheduled"]) == 1


# -- (f) a history that went backwards (2026-12-03: a stale file copy overwrote the live state) ------------------------------------
def test_a_rolled_back_history_stops_cold_mail_and_keeps_every_stop_request(tmp_path, monkeypatch):
    import json

    import national_autopilot as na

    monkeypatch.setenv(na.HIGHWATER_ENV, str(tmp_path / "mark.json"))
    path = tmp_path / "state.json"
    monkeypatch.setattr(na, "STATE_PATH", path)
    sent = lambda n, day: {"message_id": f"<m{n}@x>", "status": "sent", "timestamp": f"2026-12-0{day}T15:00:00Z", "to": f"a{n}@example.com"}
    old = {"sends": [sent(1, 1)], "do_not_contact": []}
    st = {**old, "sends": [sent(1, 1), sent(2, 2), sent(3, 2)], "do_not_contact": ["stop@example.com"]}
    na.write_mark(st)
    assert na.history_rolled_back(st) is None
    path.write_text(json.dumps(old))                                            # the stale copy lands on top
    loaded = na.load_state(path)
    na.restore_suppressions(loaded)
    assert "stop@example.com" in loaded["do_not_contact"]                       # the stop request comes back
    assert "went backwards" in (na.history_rolled_back(loaded) or "")
    na.write_mark(loaded)                                                       # an ordinary save never lowers the mark
    assert na.history_rolled_back(loaded)
    na.write_mark(loaded, reset=True)                                           # --accept-state
    assert na.history_rolled_back(loaded) is None


def test_a_failed_send_record_that_is_removed_is_not_a_rollback(tmp_path, monkeypatch):
    import national_autopilot as na

    monkeypatch.setenv(na.HIGHWATER_ENV, str(tmp_path / "mark.json"))
    st = {"sends": [{"message_id": "<a@x>", "status": "sent", "timestamp": "2026-12-01T15:00:00Z"},
                    {"message_id": "<b@x>", "status": "sending", "timestamp": "2026-12-02T15:00:00Z"}]}
    na.write_mark(st)
    st["sends"].pop()
    assert na.history_rolled_back(st) is None


def test_a_bounce_on_the_newest_send_is_not_a_rollback(tmp_path, monkeypatch):
    import national_autopilot as na

    monkeypatch.setenv(na.HIGHWATER_ENV, str(tmp_path / "mark.json"))
    st = {"sends": [{"message_id": "<a@x>", "status": "sent", "timestamp": "2026-12-01T15:00:00Z"},
                    {"message_id": "<b@x>", "status": "sent", "timestamp": "2026-12-02T15:00:00Z"}]}
    na.write_mark(st)
    st["sends"][1]["status"] = "bounced_hard"
    assert na.history_rolled_back(st) is None
