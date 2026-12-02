"""engine/telemetry.py: the immutable event ledger, its hooks in the sender / reply engines, the report, the backfill and the brain summary.

Every test points WHOLESALE_TELEMETRY_DB at its own file (conftest points the whole session at a scratch one), so the real ledger is never touched.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from engine import telemetry as tm
from test_national_autopilot import SAT, item, na, write_partners  # noqa: F401  (the shared sender fixture, item builder and partner queue writer)

NOW = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.sqlite"
    monkeypatch.setenv("WHOLESALE_TELEMETRY_DB", str(path))
    monkeypatch.setenv("WHOLESALE_TELEMETRY", "on")
    tm._failures.update({"n": 0, "last": ""})
    return path


def rows(db, sql="SELECT * FROM events ORDER BY id"):
    con = sqlite3.connect(str(db))
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql)]
    finally:
        con.close()


# -- immutability ---------------------------------------------------------------------------------------------------------------------
def test_an_event_can_be_neither_updated_nor_deleted(db):
    assert tm.record("send", event_ts=NOW, deal_id="d1", state="mi", mailbox_id="pool1", channel="email") == 1
    con = sqlite3.connect(str(db))
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        con.execute("UPDATE events SET state='NJ'")
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        con.execute("DELETE FROM events")
    con.close()
    assert rows(db)[0]["state"] == "MI"                                   # upper-cased once, at write time, and untouched since


def test_the_schema_check_constraint_refuses_an_unknown_type_at_the_database_too(db):
    con = tm.connect(db)
    with pytest.raises(sqlite3.IntegrityError):
        con.execute("INSERT INTO events (event_ts, event_type) VALUES ('2026-01-01T00:00:00Z', 'nonsense')")
    con.close()
    assert tm.verify_immutable() == {"update_refused": True, "delete_refused": True}


def test_record_ignores_an_unknown_event_type_without_raising(db):
    assert tm.record("not_a_type", deal_id="x") is None
    assert not db.exists() or rows(db) == []


# -- never blocks a send -----------------------------------------------------------------------------------------------------------------
def test_a_broken_ledger_never_raises_and_is_counted(tmp_path, monkeypatch):
    blocker = tmp_path / "file-not-a-folder"
    blocker.write_text("x")
    monkeypatch.setenv("WHOLESALE_TELEMETRY_DB", str(blocker / "sub" / "t.sqlite"))      # the parent is a file: mkdir fails
    tm._failures.update({"n": 0, "last": ""})
    assert tm.record("send", deal_id="d") is None
    assert tm.failures()["n"] == 1 and tm.failures()["last"]


def test_the_off_switch_writes_nothing(db, monkeypatch):
    monkeypatch.setenv("WHOLESALE_TELEMETRY", "off")
    assert tm.record("send", deal_id="d") is None
    assert not db.exists()


def test_the_same_event_written_twice_is_one_row(db):
    assert tm.record("reply", thread_key="t:1", dedupe="reply:abc") == 1
    assert tm.record("reply", thread_key="t:1", dedupe="reply:abc") is None
    assert len(rows(db)) == 1


# -- privacy -----------------------------------------------------------------------------------------------------------------------------
def test_no_address_or_phone_survives_into_the_ledger(db):
    tm.record("reply", detail="from agent.person@brokerage.example.com or (248) 555-0142", deal_id="deal agent@x.example.org", mailbox_id="pool1")
    r = rows(db)[0]
    blob = json.dumps(r)
    assert "@" not in blob and "555" not in blob and "<email>" in blob and "<phone>" in blob


def test_a_thread_key_is_a_stable_hash_not_the_street():
    a, b = tm.thread_key("14 example st"), tm.thread_key("  14  EXAMPLE st ")
    assert a == b and a.startswith("t:") and "example" not in a and tm.thread_key("") is None and tm.thread_key(None) is None


def test_the_ledger_file_is_private_and_git_ignored(db):
    tm.record("send", deal_id="d")
    assert oct(db.stat().st_mode & 0o777) == "0o600"
    import subprocess
    out = subprocess.run(["git", "check-ignore", "data/telemetry.sqlite"], cwd=str(tm.ROOT), capture_output=True, text=True)
    assert out.returncode == 0


# -- the sender's hooks --------------------------------------------------------------------------------------------------------------------
def test_a_send_writes_one_event_with_the_deal_facts(na, db):
    it = item(na, id="SN-1", state="MI", sniper={"signals": ["BOM", "DROP"]}, exit_track_hint="rental")
    res = na.tick_send(SAT, queue=[it], st=na.load_state())
    assert res["action"] == "sent"
    sends = rows(db, "SELECT * FROM events WHERE event_type='send'")
    assert len(sends) == 1
    e = sends[0]
    assert (e["deal_id"], e["state"], e["mailbox_id"], e["channel"], e["distress_segment"], e["exit_track"], e["script_variant"], e["source"]) == (
        "SN-1", "MI", "primary", "email", "BOM+DROP", "rental", "opener", "live")
    key = tm.thread_key(na.normalize_street("900 Fir Ln"), tm.canonical_property_id(it, na.normalize_street))
    assert e["thread_key"] == key and key.startswith("c:") and e["smtp_code"] is None
    assert e["dedupe_key"].startswith("send:") and e["event_ts"].endswith("Z")


def test_a_partner_note_is_a_buyer_segment(na, db):
    write_partners(na, 1)
    res = na.tick_send(SAT, queue=[], st=na.load_state(), partner_queue=na.load_partner_queue())
    assert res["action"] == "sent", res
    e = rows(db, "SELECT * FROM events WHERE event_type='send'")[0]
    assert (e["distress_segment"], e["script_variant"]) == ("buyer", "partner_note")


def test_a_bounce_records_the_smtp_code_and_the_mailbox_that_sent(na, db):
    st = na.load_state()
    it = item(na, id="B-1", state="MI", to="gone@agentnine.example.com")
    na.tick_send(SAT, queue=[it], st=st)
    st = na.load_state()
    na.record_bounce(st, "gone@agentnine.example.com", "hard", SAT + timedelta(hours=1), "5.1.1")
    na.record_bounce(st, "gone@agentnine.example.com", "hard", SAT + timedelta(hours=2), "5.1.1")       # a second DSN for the same address is the same event
    b = rows(db, "SELECT * FROM events WHERE event_type='bounce'")
    assert len(b) == 1
    assert (b[0]["smtp_code"], b[0]["mailbox_id"], b[0]["state"], b[0]["deal_id"], b[0]["detail"]) == ("5.1.1", "primary", "MI", "B-1", "kind=hard")
    assert b[0]["thread_key"] == tm.thread_key(na.normalize_street("900 Fir Ln"), tm.canonical_property_id(it, na.normalize_street))
    assert b[0]["thread_key"] == rows(db, "SELECT thread_key FROM events WHERE event_type='send'")[0]["thread_key"]      # the send and its bounce join


# -- the reply engines' hooks ---------------------------------------------------------------------------------------------------------------
def _inb(mid="<m1@x>", mailbox="pool2", uid=7):
    return SimpleNamespace(mailbox=mailbox, message_id=mid, uid=uid, sender="agent@example.com", date=NOW, subject="Re: 14 Example St")


def test_the_deterministic_engine_records_reply_net_floor_and_opt_out_once(na, db):
    from engine import auto_negotiator as an
    rec = {"street": "14 Example St", "state": "MI", "track": "deal"}
    an._telemetry_inbound(_inb("<a@x>"), "PRICE_FLOOR", rec, "MI", "14 Example St", NOW)
    an._telemetry_inbound(_inb("<a@x>"), "PRICE_FLOOR", rec, "MI", "14 Example St", NOW)      # the same message read again
    an._telemetry_inbound(_inb("<b@x>"), "OPT_OUT", rec, "MI", "14 Example St", NOW)
    kinds = sorted(r["event_type"] for r in rows(db))
    assert kinds == ["net_floor", "opt_out", "reply", "reply"]
    assert {r["thread_key"] for r in rows(db)} == {tm.thread_key(na.normalize_street("14 Example St"))}
    assert all(r["mailbox_id"] == "pool2" and r["state"] == "MI" for r in rows(db))


def test_a_reply_we_send_is_a_send_event_with_its_scenario(na, db):
    from engine import auto_negotiator as an
    an.log_reply(_inb(), {"street": "14 Example St", "state": "MI", "track": "deal"}, "<out1@x>", "Re: 14 Example St", NOW, auto=True, scenario="AUTO_QUAL")
    e = rows(db, "SELECT * FROM events WHERE event_type='send'")[0]
    assert (e["script_variant"], e["mailbox_id"], e["detail"], e["state"]) == ("reply:AUTO_QUAL", "pool2", "auto", "MI")


def test_the_ai_engine_maps_its_decisions_onto_ledger_types(na, db):
    from engine import ai_negotiator as ai
    rec = {"street": "14 Example St", "state": "OH", "track": "deal"}
    st: dict = {}
    for i, (action, nums) in enumerate([("ready_to_sign", []), ("call_required", []), ("stopped", []), ("sent", [41000]), ("sent", []), ("no_reply", [])]):
        ai.log_event(st, NOW, rec, _inb(f"<ai{i}@x>"), "ACCEPTS", action, numbers=nums, note="SEND_OPENING")
    kinds = [r["event_type"] for r in rows(db, "SELECT * FROM events WHERE event_type != 'reply' ORDER BY id")]
    assert kinds == ["ready_to_sign", "escalation", "opt_out", "offer"]                  # a send with no number and a quiet wait are not offers
    assert len(rows(db, "SELECT * FROM events WHERE event_type='reply'")) == 6          # one reply row per inbound message
    assert "41000" not in json.dumps(rows(db))                                           # the amount itself is never stored


# -- report, summary, backfill ---------------------------------------------------------------------------------------------------------------
def _seed(db):
    def ev(kind, n, **kw):
        tm.record(kind, event_ts=NOW - timedelta(days=1), dedupe=f"{kind}:{n}:{kw.get('mailbox_id')}", thread_key=f"t:{n}", **kw)
    for n in range(10):                                                                    # 10 MI threads on pool1: 4 replied, 1 bounced, 1 opt-out, 1 net floor, 1 offer, 1 ready
        ev("send", n, state="MI", mailbox_id="pool1", channel="email", script_variant="opener", distress_segment="BOM", exit_track="flip", deal_id=f"d{n}")
    for n in range(4):
        ev("reply", n, state="MI", mailbox_id="pool1", channel="email")
    ev("bounce", 8, state="MI", mailbox_id="pool1", smtp_code="5.1.1")
    ev("opt_out", 0, state="MI", mailbox_id="pool1")
    ev("net_floor", 1, state="MI", mailbox_id="pool1")
    ev("offer", 2, state="MI", mailbox_id="pool1")
    ev("ready_to_sign", 3, state="MI", mailbox_id="pool1")
    for n in range(100, 105):                                                              # 5 OH threads on pool3, none replied
        ev("send", n, state="OH", mailbox_id="pool3", channel="email", script_variant="partner_note", distress_segment="buyer", exit_track="rental", deal_id=f"d{n}")


def test_the_report_rates_are_computed_per_first_send(db):
    _seed(db)
    rep = tm.report(30)
    mi = next(r for r in rep["dims"]["state"] if r["dim"] == "MI")
    assert (mi["threads"], mi["replied"], mi["reply_pct"], mi["bounced"], mi["opted_out"], mi["net_floor"], mi["offered"], mi["ready_to_sign"]) == (10, 4, 40.0, 1, 1, 1, 1, 1)
    oh = next(r for r in rep["dims"]["state"] if r["dim"] == "OH")
    assert (oh["threads"], oh["replied"], oh["reply_pct"]) == (5, 0, 0.0)
    assert rep["totals"]["send"] == 15 and rep["sends"] == 15
    assert {r["mailbox"]: (r["sends"], r["bounces"], r["bounce_pct"]) for r in rep["by_mailbox"]} == {"pool1": (10, 1, 10.0), "pool3": (5, 0, 0.0)}
    assert rep["bounce_codes"] == [{"code": "5.1.1", "n": 1}]
    seg = {r["dim"]: r["threads"] for r in rep["dims"]["distress_segment"]}
    assert seg == {"BOM": 10, "buyer": 5}
    text = tm.render_report(rep)
    assert "BY FIRST-SEND STATE" in text and "MI" in text and "40.0" in text and "5.1.1=1" in text


def test_an_empty_ledger_reports_zeros_not_an_error(db):
    rep = tm.report(7)
    assert rep["events_total"] == 0 and rep["totals"] == {} and rep["sends"] == 0
    assert not db.exists()                                                                 # a report never creates the ledger
    assert "TELEMETRY REPORT" in tm.render_report(rep)


def test_the_window_excludes_old_events(db):
    tm.record("send", event_ts=NOW - timedelta(days=40), thread_key="t:old", state="MI", dedupe="old")
    tm.record("send", event_ts=datetime.now(timezone.utc) - timedelta(days=1), thread_key="t:new", state="MI", dedupe="new")
    assert tm.report(7)["totals"] == {"send": 1} and tm.report(None)["totals"] == {"send": 2}


def test_the_brain_summary_is_small_and_carries_no_identifiers(db):
    _seed(db)
    summary = tm.compact_summary(30, max_chars=4500)
    text = json.dumps(summary, separators=(",", ":"))                     # the size the brain sends is the compact form
    assert len(text) <= 4500
    assert "deal_id" not in text and "t:" not in text and "d1" not in text.replace('"n"', "")
    assert summary["by_state"][0]["k"] == "MI" and summary["events"]["send"] == 15
    tiny = json.dumps(tm.compact_summary(30, max_chars=900), separators=(",", ":"))
    assert len(tiny) <= 900 and json.loads(tiny)                                           # shed lists, still valid JSON


def test_backfill_infers_events_from_the_state_files_and_is_idempotent(tmp_path, db):
    drops = tmp_path / "drops"
    drops.mkdir()
    (drops / "national_send_state.json").write_text(json.dumps({
        "sends": [{"timestamp": "2026-11-27T15:00:00Z", "to": "a@x.example.com", "street": "14 Example St", "state": "MI", "item": "SN-9", "message_id": "<s1@x>",
                   "status": "bounced_hard", "track": "deal", "account": "pool1"},
                  {"timestamp": "2026-11-27T15:10:00Z", "to": "b@x.example.com", "street": "15 Example St", "state": "OH", "item": "P-2", "message_id": "<s2@x>",
                   "status": "sent", "track": "partner", "account": "primary", "kind": "touch2"},
                  {"timestamp": "2026-11-27T15:20:00Z", "to": "c@x.example.com", "street": "16 Example St", "state": "TX", "item": "SN-3", "message_id": "<s3@x>", "status": "sending"}],
        "bounce_events": [{"email": "a@x.example.com", "kind": "hard", "ts": "2026-11-27T16:00:00Z", "code": "5.1.1", "account": "pool1"}]}))
    (drops / "national_send_queue.json").write_text(json.dumps({"items": [{"id": "SN-9", "state": "MI", "street": "14 Example St", "sniper": {"signals": ["STALE"]}}]}))
    (drops / "pending_reply_approvals.json").write_text(json.dumps({"items": [
        {"id": 1, "message_id": "<r1@x>", "street": "14 Example St", "mailbox": "pool1", "state": "MI", "scenario": "PRICE_FLOOR", "date": "2026-11-28T10:00:00+00:00"},
        {"id": 2, "message_id": "<r2@x>", "street": "15 Example St", "mailbox": "primary", "state": "OH", "scenario": "OPT_OUT", "date": "2026-11-28T11:00:00+00:00"}]}))
    (drops / "auto_negotiator_state.json").write_text(json.dumps({"ai_events": [
        {"ts": "2026-11-28T12:00:00Z", "street": "14 Example St", "mailbox": "pool1", "intent": "ACCEPTS", "action": "ready_to_sign"},
        {"ts": "2026-11-28T12:05:00Z", "street": "14 Example St", "mailbox": "pool1", "intent": "OPEN", "action": "sent", "numbers": [30000]},
        {"ts": "2026-11-28T12:06:00Z", "street": "14 Example St", "mailbox": "pool1", "intent": "OPEN", "action": "sent", "numbers": []}]}))
    dry = tm.backfill(drops, dry_run=True)
    assert not db.exists() and dry["send"] == 2 and dry["bounce"] == 1
    first = tm.backfill(drops)
    again = tm.backfill(drops)
    assert first == again                                                                  # counts are what it inferred; the ledger itself dedupes
    got = rows(db)
    assert all(r["source"] == "backfill" for r in got)
    by = {}
    for r in got:
        by[r["event_type"]] = by.get(r["event_type"], 0) + 1
    assert by == {"send": 2, "bounce": 1, "reply": 2, "net_floor": 1, "opt_out": 1, "ready_to_sign": 1, "offer": 1}      # the "sending" row is not a send; a quiet 'sent' is not an offer
    b = next(r for r in got if r["event_type"] == "bounce")
    assert (b["smtp_code"], b["mailbox_id"], b["state"], b["distress_segment"]) == ("5.1.1", "pool1", "MI", "STALE")
    p = next(r for r in got if r["deal_id"] == "P-2")
    assert (p["distress_segment"], p["script_variant"]) == ("buyer", "touch2") or p["script_variant"] == "touch2"


def test_the_cli_report_runs(db, capsys):
    _seed(db)
    assert tm.main(["--report", "--days", "30"]) == 0
    assert "TELEMETRY REPORT" in capsys.readouterr().out
    assert tm.main(["--verify"]) == 0


def test_every_timestamp_form_is_stored_in_one_utc_form_so_string_order_is_time_order(db):
    for i, ts in enumerate(["2026-11-28T10:00:00Z", "2026-11-28T11:00:00+00:00", "2026-11-28T07:30:00-05:00", datetime(2026, 11, 28, 13, 0), "2026-11-28T14:00:00"]):
        tm.record("send", event_ts=ts, dedupe=f"ts{i}")
    got = [r["event_ts"] for r in rows(db)]
    assert got == ["2026-11-28T10:00:00Z", "2026-11-28T11:00:00Z", "2026-11-28T12:30:00Z", "2026-11-28T13:00:00Z", "2026-11-28T14:00:00Z"]
    assert got == sorted(got)
