"""scripts/national_autopilot.py: the standalone Mac-local national sender (operator pivot 2026-11-20).

Everything is offline: Gmail IMAP / SMTP and DNS are replaced by fakes, files live in a scratch folder, and every street, name and
address below is invented.
"""
from __future__ import annotations

import importlib
import json
import random
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
SAT = datetime(2026, 11, 21, 9, 0, tzinfo=ET)                 # a Saturday: the window is open every day

BODY = """Hi {first},

I'm an investor looking at {street}, the brick ranch that's ready for updates. Has the roof been replaced, or the basement taken on water? Is it still available, or already under contract?

Thanks,
Maharsh

Maharsh Khatri, 25 Hillcrest Ave, Iselin, NJ 08830
If you'd rather not hear from me, reply "no more"."""


def doc_block(n: str, street: str, city: str, st: str, zip_: str, to: str, ask: int, cbm: int, chk: int) -> str:
    return (f"### {n}. {street}, {city}, {st} {zip_}\n\n"
            f"- **Audit (not for the e-mail):** ask ${ask:,} · ARV $200,000 · cash-buyer max ${cbm:,} (ask = 80% of it) · "
            f"70%-rule check ${chk:,} · our max contract: $1 at a $5K fee\n"
            f"- **To:** {to} (MLS feed (live advertiser record))\n\n"
            f"**Subject:** {street}\n\n```\n{BODY.format(first='Sam', street=street)}\n```\n\n")


DOC = ("# Wave\n\nintro\n\n## Friday wave\n\n"
       + doc_block("1", "100 Alder Way", "Dayton", "OH", "45402", "sam@agentone.example.com", 80_000, 100_000, 85_000)      # clears 70
       + doc_block("2", "200 Birch Rd", "Columbus", "OH", "43204", "pat@agenttwo.example.com", 90_000, 120_000, 80_000)     # bigger spread, no
       + doc_block("3", "300 Cedar St", "Waco", "TX", "76707", "lee@agentthree.example.com", 50_000, 90_000, 60_000)         # clears 70, TX
       + doc_block("4", "400 Dune Ave", "Fayetteville", "NC", "28303", "kim@agentfour.example.com", 70_000, 75_000, 60_000)  # small spread
       + "## Alternates\n\n"
       + doc_block("A1", "500 Elm Ct", "Columbus", "OH", "43206", "alt@agentalt.example.com", 60_000, 90_000, 70_000)
       + "## Pushback\n\nnothing here\n")


@pytest.fixture()
def na(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(tmp_path))
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    sys.modules.pop("scripts.national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.import_module("national_autopilot")
        mod = importlib.reload(mod)
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    mod.real_read_sent_index = mod.read_sent_index              # the fixture stubs it; one test exercises the real parser
    mod.sent_mail = []                                           # what the fake SMTP "sent"
    monkeypatch.setattr(mod, "send_smtp", lambda msg: mod.sent_mail.append(msg))
    monkeypatch.setattr(mod, "read_sent_index", lambda days=45, now=None: mod.SentIndex())
    monkeypatch.setattr(mod.cold_guard, "dead_domain", lambda addr: None)
    monkeypatch.setattr(mod, "disk_ok", lambda path=None: True)
    (tmp_path / "SEND_WAVE4_AUDITED.md").write_text(DOC, encoding="utf-8")
    return mod


def queue_of(na, **kw):
    na.atomic_write_json(na.QUEUE_PATH, na.build_queue(DOC, **kw))
    return na.load_queue()


def item(na, **over):
    base = {"id": "9", "street": "900 Fir Ln", "state": "OH", "to": "x@agentnine.example.com", "subject": "900 Fir Ln",
            "body": BODY.format(first="Sam", street="900 Fir Ln"), "ask": 50_000, "cash_buyer_max": 60_000, "check70": 51_000}
    base.update(over)
    return na.finish_item(base)


# -- parsing and ranking ---------------------------------------------------------------------------------------------------------
def test_the_wave_document_parses_into_queue_items(na):
    items = na.parse_wave_doc(DOC)
    assert [i["id"] for i in items] == ["1", "2", "3", "4", "A1"]
    one = items[0]
    assert (one["street"], one["city"], one["state"], one["zip"]) == ("100 Alder Way", "Dayton", "OH", "45402")
    assert one["to"] == "sam@agentone.example.com" and one["subject"] == "100 Alder Way"
    assert one["ask"] == 80_000 and one["cash_buyer_max"] == 100_000 and one["check70"] == 85_000
    assert one["body"].startswith("Hi Sam,") and one["body"].rstrip().endswith('reply "no more".')
    assert items[-1]["alternate"] is True and items[0]["alternate"] is False


def test_the_queue_is_ranked_by_the_70_rule_then_the_spread(na):
    q = queue_of(na, skip=[], alternates=["A1"])
    assert [i["id"] for i in q] == ["3", "A1", "1", "2", "4"]
    clears = [i["clears_70_rule"] for i in q]
    assert clears == [True, True, True, False, False]
    assert q[0]["fee_at_ask"] == 40_000
    # inside each group the larger spread comes first
    assert q[0]["fee_at_ask"] >= q[1]["fee_at_ask"] >= q[2]["fee_at_ask"] and q[3]["fee_at_ask"] >= q[4]["fee_at_ask"]


def test_skip_and_alternates_and_the_auto_import(na):
    q = queue_of(na, skip=["200 Birch"], alternates=[])
    assert {i["id"] for i in q} == {"1", "3", "4"}               # #2 skipped, the alternate not asked for
    q = queue_of(na, skip=["200 Birch"], alternates=["500 Elm"])
    assert {i["id"] for i in q} == {"1", "3", "4", "A1"}
    # a deal that is in the document but not in the queue file is imported at load time
    na.atomic_write_json(na.QUEUE_PATH, {"skip": [], "use_alternates": [], "items": [na.finish_item(na.parse_wave_doc(DOC)[0])]})
    assert {i["id"] for i in na.load_queue()} == {"1", "2", "3", "4"}


def test_one_item_per_recipient_and_per_street(na):
    dup = DOC + doc_block("5", "100 Alder Way", "Dayton", "OH", "45402", "other@agentfive.example.com", 80_000, 100_000, 85_000)
    dup += doc_block("6", "600 Gum St", "Dayton", "OH", "45402", "sam@agentone.example.com", 80_000, 100_000, 85_000)
    na.atomic_write_json(na.QUEUE_PATH, na.build_queue(dup))
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text(dup, encoding="utf-8")
    ids = [i["id"] for i in na.load_queue()]
    assert "5" not in ids and "6" not in ids


def test_street_normalization(na):
    assert na.normalize_street("7603 Cabot Street") == na.normalize_street("7603 CABOT ST.") == "7603 cabot st"
    assert na.normalize_street("214 North Palmetto") == "214 n palmetto"
    assert na.street_in("Re: 100 Alder Way ($1 offer)", "100 alder way")
    assert not na.street_in("Re: 1100 Alder Way", "100 alder way")
    assert na.street_of_subject("Re: 1701 N 12th St ($54,000 offer)") == "1701 N 12th St"


# -- the per-item guards ---------------------------------------------------------------------------------------------------------
def ctx_for(na, st=None, sent=None, dnc=()):
    st = st or na.load_state()
    c = na.Context.build(st, sent or na.SentIndex(), check_dns=True)
    c.dnc |= set(dnc)
    return c


def test_a_clean_item_passes_every_guard(na):
    assert na.refusal(item(na), ctx_for(na), SAT) is None


@pytest.mark.parametrize("to", ["info@agentnine.example.com", "office@agentnine.example.com", "sales@agentnine.example.com",
                                "someone@aol.com", "agent@coldwellbankermoves.com", "a@b.leadrouter.com", "1234567@agentnine.example.com"])
def test_role_inboxes_aol_and_retired_domains_are_refused(na, to):
    kind, why = na.refusal(item(na, to=to), ctx_for(na), SAT)
    assert kind == "permanent"


def test_new_jersey_is_never_cold_mailed(na):
    kind, why = na.refusal(item(na, state="NJ"), ctx_for(na), SAT)
    assert kind == "permanent" and "New Jersey" in why


def test_bounced_and_do_not_contact_addresses_are_refused(na):
    st = na.load_state()
    st["bounced"]["x@agentnine.example.com"] = "2026-11-20T10:00:00Z"
    assert "bounced" in na.refusal(item(na), ctx_for(na, st), SAT)[1]
    c = ctx_for(na, dnc=["x@agentnine.example.com"])
    assert "do-not-contact" in na.refusal(item(na), c, SAT)[1]
    st2 = na.load_state()
    st2["do_not_contact"].append("x@agentnine.example.com")
    assert "do-not-contact" in na.refusal(item(na), ctx_for(na, st2), SAT)[1]


def test_an_address_or_street_already_in_sent_mail_is_a_duplicate(na):
    sent = na.SentIndex(to={"x@agentnine.example.com"})
    assert "already written" in na.refusal(item(na), ctx_for(na, sent=sent), SAT)[1]
    sent = na.SentIndex(subjects=[na.normalize_street("Re: 900 Fir Lane, Dayton")])        # same street, another recipient
    assert "already written" in na.refusal(item(na, to="new@agentnine.example.com"), ctx_for(na, sent=sent), SAT)[1]
    # the operator's own log counts too
    na.atomic_write_json(na.LOG_PATH, {"sends": [{"timestamp": "2026-11-19T15:00:00Z", "to": "x@agentnine.example.com",
                                                  "subject": "other", "status": "sent"}]})
    assert "already written" in na.refusal(item(na), ctx_for(na), SAT)[1]


def test_a_dead_domain_is_refused_after_a_live_dns_check(na, monkeypatch):
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: "the domain doesn't exist")
    kind, why = na.refusal(item(na), ctx_for(na), SAT)
    assert kind == "permanent" and why.startswith("DNS:")


@pytest.mark.parametrize("body, needle", [
    (BODY.format(first="Sam", street="900 Fir Ln") + "\nMy offer is $50,000.", "price"),
    (BODY.format(first="Sam", street="900 Fir Ln").replace("Is it still", "I can pay 120k. Is it still"), "price"),
    (BODY.format(first="Sam", street="900 Fir Ln").replace("Is it still", "I may assign the contract. Is it still"), "contract"),
    (BODY.format(first="Sam", street="900 Fir Ln").replace("25 Hillcrest Ave, Iselin, NJ 08830", "my address"), "postal address"),
    (BODY.format(first="Sam", street="900 Fir Ln").replace('reply "no more"', "ignore this"), "no more"),
    (BODY.format(first="Sam", street="900 Fir Ln").replace("Thanks,", "I'll drive by the house.\n\nThanks,"), "walk|attendance|drive"),
    ("", "empty"),
])
def test_touch_one_must_be_price_free_with_a_footer(na, body, needle):
    kind, why = na.refusal(item(na, body=body), ctx_for(na), SAT)
    assert kind == "permanent" and why.startswith("copy:")


def test_the_sample_opener_is_clean(na):
    assert na.copy_problems(BODY.format(first="Sam", street="900 Fir Ln")) == []


# -- window, time zones -----------------------------------------------------------------------------------------------------------
def test_the_window_is_8_30_am_to_6_30_pm_eastern_every_day(na):
    def at(h, m, day=21):
        return datetime(2026, 11, day, h, m, tzinfo=ET)
    assert not na.window_open(at(8, 29)) and na.window_open(at(8, 30)) and na.window_open(at(18, 29)) and not na.window_open(at(18, 30))
    assert na.window_open(at(10, 0, 22))                                           # a Sunday
    assert na.window_open(datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc))      # 9:00 AM ET given as UTC
    assert na.next_window_start(at(23, 0)) == at(8, 30, 22)
    assert na.next_window_start(at(7, 0)) == at(8, 30)
    assert na.next_window_start(at(12, 0)) == at(8, 30)


def test_texas_waits_for_9_30_am_eastern(na):
    tx = item(na, state="TX")
    early = datetime(2026, 11, 21, 8, 45, tzinfo=ET)
    kind, why = na.refusal(tx, ctx_for(na), early)
    assert kind == "hold" and "9:30 AM" in why
    assert na.refusal(tx, ctx_for(na), datetime(2026, 11, 21, 9, 30, tzinfo=ET)) is None
    assert na.refusal(item(na, state="OH"), ctx_for(na), early) is None
    assert na.earliest_et(item(na, state="NC"), early).strftime("%H:%M") == "08:30"


# -- the send tick ---------------------------------------------------------------------------------------------------------------------
def test_a_tick_sends_one_email_and_persists_it_atomically(na):
    queue_of(na, skip=["200 Birch"], alternates=["500 Elm"])
    na.atomic_write_json(na.LOG_PATH, {"logged_at": "x", "sends": [{"timestamp": "2026-11-19T15:00:00Z", "to": "old@old.example.com",
                                                                      "subject": "old", "status": "sent"}], "audit": {"k": 1}})
    out = na.tick_send(SAT, queue=na.load_queue(), rng=random.Random(1))
    assert out["action"] == "sent" and out["street"] == "500 Elm Ct"                  # 300 Cedar (TX) is better ranked but waits for 9:30; SAT is 9:00
    assert len(na.sent_mail) == 1
    msg = na.sent_mail[0]
    assert msg["To"] == out["to"] and msg["Message-ID"] == out["message_id"] and "List-Unsubscribe" in msg
    assert "$" not in msg.get_content()
    st = json.loads(na.STATE_PATH.read_text())
    assert [r["status"] for r in st["sends"]] == ["sent"] and st["sends"][0]["message_id"] == out["message_id"]
    log = json.loads(na.LOG_PATH.read_text())
    assert log["audit"] == {"k": 1} and log["logged_at"] == "x"                       # the other keys survive
    assert log["sends"][-1]["wave"] == "national" and log["sends"][-1]["to"] == out["to"] and log["sends"][-1]["status"] == "sent"
    assert not list(na.DROPS.glob("*.tmp"))                                           # the temp files were renamed away
    gap = (na.parse_iso(st["next_send_after"]) - SAT.astimezone(timezone.utc)).total_seconds()
    assert 480 <= gap <= 720                                                          # 8-12 minutes


def test_the_gap_blocks_the_next_send_then_releases(na):
    queue = queue_of(na, skip=[], alternates=[])
    assert na.tick_send(SAT, queue=queue, rng=random.Random(2))["action"] == "sent"
    again = na.tick_send(SAT + timedelta(minutes=3), queue=queue)
    assert again["action"] == "wait" and "gap" in again["why"] and len(na.sent_mail) == 1
    later = na.tick_send(SAT + timedelta(minutes=13), queue=queue)
    assert later["action"] == "sent" and len(na.sent_mail) == 2


def test_nothing_goes_outside_the_window_or_before_the_arming_time(na):
    queue = queue_of(na, skip=[], alternates=[])
    night = datetime(2026, 11, 21, 21, 0, tzinfo=ET)
    assert na.tick_send(night, queue=queue)["action"] == "wait"
    assert na.tick_send(SAT, queue=queue, start_at=SAT + timedelta(hours=1))["action"] == "wait"
    assert na.sent_mail == []


def test_the_daily_cap_is_25_in_a_rolling_24_hours(na):
    queue = queue_of(na, skip=[], alternates=[])
    now = SAT.astimezone(timezone.utc)
    na.atomic_write_json(na.LOG_PATH, {"sends": [{"timestamp": (now - timedelta(hours=1 + i * 0.3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                  "to": f"u{i}@old.example.com", "subject": f"s{i}", "status": "sent"} for i in range(na.DAILY_CAP)]})
    out = na.tick_send(SAT, queue=queue)
    assert na.DAILY_CAP == 25 and out["action"] == "wait" and "25 cold sends" in out["why"] and na.sent_mail == []
    # replies inside a thread are not cold sends
    na.atomic_write_json(na.LOG_PATH, {"sends": [{"timestamp": (now - timedelta(hours=1 + i * 0.3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                  "to": f"u{i}@old.example.com", "subject": f"Re: s{i}", "status": "sent"} for i in range(na.DAILY_CAP)]})
    assert na.tick_send(SAT, queue=queue)["action"] == "sent"


def test_a_manual_send_in_gmail_within_four_minutes_holds_the_tick(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])
    now = SAT.astimezone(timezone.utc)
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None: na.SentIndex(latest=now - timedelta(minutes=2)))
    out = na.tick_send(SAT, queue=queue)
    assert out["action"] == "wait" and "4-minute gap" in out["why"] and na.sent_mail == []
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None: na.SentIndex(latest=now - timedelta(minutes=5)))
    assert na.tick_send(SAT + timedelta(minutes=1), queue=queue)["action"] == "sent"


def test_if_gmail_sent_cannot_be_read_nothing_is_sent(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])

    def boom(days=45, now=None):
        raise OSError("no network")
    monkeypatch.setattr(na, "read_sent_index", boom)
    out = na.tick_send(SAT, queue=queue)
    assert out["action"] == "wait" and "unreadable" in out["why"] and na.sent_mail == []


def test_gmail_sent_blocks_a_duplicate_street_even_with_another_recipient(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])
    sent = na.SentIndex(to={"sam@agentone.example.com"}, subjects=[na.normalize_street("300 Cedar Street")])
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None: sent)
    out = na.tick_send(SAT, queue=queue)
    assert out["action"] == "sent" and out["to"] not in {"sam@agentone.example.com", "lee@agentthree.example.com"}


def test_texas_goes_after_9_30_and_not_before(na):
    queue = queue_of(na, skip=[], alternates=[])
    tx_only = [i for i in queue if i["state"] == "TX"]
    early = datetime(2026, 11, 21, 8, 40, tzinfo=ET)
    out = na.tick_send(early, queue=tx_only)
    assert out["action"] == "idle" and "9:30 AM" in out["why"] and na.sent_mail == []
    assert na.tick_send(datetime(2026, 11, 21, 9, 31, tzinfo=ET), queue=tx_only, st=na.load_state())["action"] == "sent"


def test_a_failed_send_is_not_recorded_as_sent_and_is_retried_three_times(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])
    one = [next(i for i in queue if i["state"] == "OH")]          # not Texas: 9:00 AM ET is before Texas's 9:30

    def refuse(msg):
        raise smtplib.SMTPDataError(450, b"4.2.1 try later")
    monkeypatch.setattr(na, "send_smtp", refuse)
    t = SAT
    for _ in range(3):
        out = na.tick_send(t, queue=one, st=na.load_state())
        assert out["action"] == "failed"
        st = na.load_state()
        st["idle_check_after"] = None
        na.save_state(st)
        t += timedelta(minutes=1)
    st = na.load_state()
    assert st["sends"] == [] and st["attempts"][one[0]["id"]] == 3 and not na.LOG_PATH.exists()
    assert na.tick_send(t, queue=one, st=na.load_state())["action"] == "idle"                   # gave up on that deal


# -- pauses -------------------------------------------------------------------------------------------------------------------------
def test_googles_own_block_on_send_pauses_for_seven_days(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])

    def blocked(msg):
        raise smtplib.SMTPDataError(550, b"5.7.1 Our system has detected that this message is likely unsolicited mail. support.google.com/mail")
    monkeypatch.setattr(na, "send_smtp", blocked)
    assert na.tick_send(SAT, queue=queue)["action"] == "failed"
    st = na.load_state()
    assert st["paused"]["why"].startswith("Gmail 5.7.1")
    until = na.parse_iso(st["paused"]["until"])
    assert timedelta(days=6.9) < until - SAT.astimezone(timezone.utc) < timedelta(days=7.1)
    monkeypatch.setattr(na, "send_smtp", lambda msg: na.sent_mail.append(msg))
    assert na.tick_send(SAT + timedelta(days=2), queue=queue)["action"] == "paused"
    assert na.tick_send(SAT + timedelta(days=8), queue=queue)["action"] == "sent"             # the pause ended by itself


@pytest.mark.parametrize("code", ["4.7.28", "5.7.28", "5.4.5"])
def test_the_other_google_codes_pause_too(na, code):
    st = na.load_state()
    na.record_bounce(st, "a@agentnine.example.com", "block", SAT, code)
    assert na.pause_active(st, SAT)["why"] == f"Google block {code}"


def test_a_recipients_own_5_7_1_filter_is_not_a_google_pause(na):
    kind, code = na.classify_bounce("550 5.7.1 Rejected by Mimecast: spam content detected")
    assert kind == "hard" and code == ""                                                       # a bad address for us, no account pause
    assert na.classify_bounce("550 5.7.1 Our system has detected that this message is likely unsolicited. support.google.com/mail")[0] == "block"
    assert na.classify_bounce("Delivery incomplete: Gmail will retry", "Delivery Status Notification (Delay)")[0] == "delay"
    assert na.classify_bounce("452 4.2.2 the recipient's mailbox is full")[0] == "soft"


def test_more_than_four_percent_hard_bounces_over_twenty_sends_pauses_until_resume(na):
    st = na.load_state()
    now = SAT.astimezone(timezone.utc)
    st["sends"] = [{"timestamp": (now - timedelta(hours=2 + i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "to": f"u{i}@a.example.com",
                    "subject": f"s{i}", "status": "sent"} for i in range(24)]
    na.record_bounce(st, "u0@a.example.com", "hard", SAT)                                       # 1 of 24 = 4.2%
    p = na.pause_active(st, SAT)
    assert p and "4.2%" in p["why"] and p["until"] is None                                      # stays until --resume
    assert na.tick_send(SAT + timedelta(days=3), queue=[], st=st)["action"] == "paused"


def test_four_percent_or_less_does_not_pause_and_soft_bounces_never_count(na):
    st = na.load_state()
    now = SAT.astimezone(timezone.utc)
    st["sends"] = [{"timestamp": (now - timedelta(hours=2 + i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "to": f"u{i}@a.example.com",
                    "subject": f"s{i}", "status": "sent"} for i in range(30)]
    na.record_bounce(st, "u0@a.example.com", "hard", SAT)                                       # 1 of 30 = 3.3%
    na.record_bounce(st, "u1@a.example.com", "soft", SAT)
    na.record_bounce(st, "u2@a.example.com", "soft", SAT)
    assert na.pause_active(st, SAT) is None
    assert {"u0@a.example.com", "u1@a.example.com", "u2@a.example.com"} <= set(st["bounced"])    # all three stay off the list


def test_three_hard_bounces_in_a_day_is_an_early_brake(na):
    st = na.load_state()
    for n in range(3):
        na.record_bounce(st, f"b{n}@a.example.com", "hard", SAT)
    assert na.pause_active(st, SAT)["why"].startswith("3 hard bounces in 24 hours")


def test_resume_clears_the_pause(na, capsys):
    st = na.load_state()
    na.set_pause(st, "test", SAT, None)
    na.save_state(st)
    na.cmd_resume(None)
    assert na.pause_active(na.load_state(), SAT) is None


# -- crash safety ---------------------------------------------------------------------------------------------------------------------
def test_the_intent_is_on_disk_before_smtp_is_called(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])
    seen = {}

    def peek(msg):
        seen["state"] = json.loads(na.STATE_PATH.read_text())
        na.sent_mail.append(msg)
    monkeypatch.setattr(na, "send_smtp", peek)
    na.tick_send(SAT, queue=queue)
    assert [r["status"] for r in seen["state"]["sends"]] == ["sending"]


def test_a_crash_after_smtp_is_settled_against_gmail_sent(na, monkeypatch):
    st = na.load_state()
    st["sends"] = [{"timestamp": "2026-11-21T14:00:00Z", "to": "a@agentnine.example.com", "subject": "900 Fir Ln", "street": "900 Fir Ln",
                    "message_id": "<m1@example.com>", "status": "sending"},
                   {"timestamp": "2026-11-21T14:10:00Z", "to": "b@agentnine.example.com", "subject": "901 Fir Ln", "street": "901 Fir Ln",
                    "message_id": "<m2@example.com>", "status": "sending"}]
    na.save_state(st)
    monkeypatch.setattr(na, "sent_has_message_id", lambda mid: mid == "<m1@example.com>")
    assert na.resolve_pending(na.load_state(), SAT) == 2
    st = na.load_state()
    assert [(r["to"], r["status"]) for r in st["sends"]] == [("a@agentnine.example.com", "sent")]
    assert [s["message_id"] for s in json.loads(na.LOG_PATH.read_text())["sends"]] == ["<m1@example.com>"]


def test_a_dropped_line_after_gmail_took_the_message_counts_as_sent(na, monkeypatch):
    queue = queue_of(na, skip=[], alternates=[])

    def drop(msg):
        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
    monkeypatch.setattr(na, "send_smtp", drop)
    monkeypatch.setattr(na, "sent_has_message_id", lambda mid: True)
    assert na.tick_send(SAT, queue=queue)["action"] == "sent"
    assert len(json.loads(na.STATE_PATH.read_text())["sends"]) == 1


def test_a_low_disk_stops_sending(na, monkeypatch):
    monkeypatch.setattr(na, "disk_ok", lambda path=None: False)
    assert "ENOSPC" in na.tick_send(SAT, queue=queue_of(na, skip=[], alternates=[]))["why"]


# -- the dry run ------------------------------------------------------------------------------------------------------------------------
def test_the_plan_is_the_ranked_queue_with_texas_after_9_30_and_sends_nothing(na, monkeypatch, capsys):
    def never(msg):
        raise AssertionError("a dry run must not send")
    monkeypatch.setattr(na, "send_smtp", never)
    queue = queue_of(na, skip=["200 Birch"], alternates=["500 Elm"])
    start = na.next_window_start(datetime(2026, 11, 20, 23, 0, tzinfo=ET))
    res = na.plan(queue, na.load_state(), na.SentIndex(), start)
    order = [(t.strftime("%H:%M"), i["id"], i["state"]) for t, i in res["slots"]]
    assert order[0][0] == "08:30" and start.strftime("%a %H:%M") == "Sat 08:30"
    tx = [t for t, _id, st in order if st == "TX"]
    assert tx and all(t >= "09:30" for t in tx)
    assert [i for _t, i, _s in order][:2] == ["A1", "1"]               # the non-TX 70%-rule deal goes first, TX can't until 9:30
    na.print_plan(res, queue, na.load_state(), start)
    assert "DRY RUN" in capsys.readouterr().out and na.sent_mail == []


# -- the reply / bounce poller ----------------------------------------------------------------------------------------------------------
def raw(from_, subject, body, mid, date="Sat, 21 Nov 2026 10:00:00 -0500", extra=""):
    return (f"From: {from_}\r\nTo: operator@example.com\r\nSubject: {subject}\r\nDate: {date}\r\nMessage-ID: {mid}\r\n{extra}"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}\r\n").encode()


class FakeIMAP:
    def __init__(self, messages):
        self.messages = messages                    # uid -> bytes
        self.selected = None
        self.fetched = []

    def login(self, u, p):
        return "OK", []

    def logout(self):
        return "BYE", []

    def select(self, box, readonly=False):
        self.selected = (box, readonly)
        return "OK", [b"1"]

    def response(self, name):
        return name, [b"77"]

    def list(self):
        return "OK", [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"']

    def search(self, charset, *crit):
        return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages))]

    def fetch(self, ids, spec):
        self.fetched.append(spec)
        out = []
        for u in [int(x) for x in ids.split(",")]:
            head = self.messages[u].split(b"\r\n\r\n")[0] + b"\r\n\r\n"
            out.append((f"{u} (BODY[HEADER.FIELDS] {{{len(head)}}}".encode(), head))
            out.append(b")")
        return "OK", out

    def uid(self, cmd, *args):
        if cmd == "search":
            crit = args[-1]
            if crit == "ALL":
                return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages))]
            lo = int(crit.split()[1].split(":")[0])
            return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages) if u >= lo)]
        if cmd == "fetch":
            ids = [int(x) for x in args[0].split(",")]
            spec = args[1]
            self.fetched.append(spec)
            out = []
            for u in ids:
                data = self.messages[u]
                if "HEADER.FIELDS" in spec:
                    head = data.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                    out.append((f"{u} (UID {u} BODY[HEADER.FIELDS] {{{len(head)}}}".encode(), head))
                else:
                    out.append((f"{u} (UID {u} BODY[] {{{len(data)}}}".encode(), data))
                out.append(b")")
            return "OK", out
        raise AssertionError(cmd)


@pytest.fixture()
def inbox(na, monkeypatch):
    box = FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda: (box, "operator@example.com"))
    return box


def sent_raw(to, subject, date, mid, cc=None):
    extra = f"Cc: {cc}\r\n" if cc else ""
    return (f"From: operator@example.com\r\nTo: {to}\r\n{extra}Subject: {subject}\r\nDate: {date}\r\nMessage-ID: {mid}\r\n\r\nbody\r\n").encode()


def test_the_sent_index_reads_every_recipient_even_without_cc_and_bcc(na, monkeypatch):
    """2026-11-20: getaddresses() on ['a@x', '', ''] returns nothing on Python 3.12+, so the duplicate guard saw 6 of 509 recipients."""
    box = FakeIMAP({n: sent_raw(f"agent{n}@agentnine.example.com", f"{n} Oak Ave", "Fri, 20 Nov 2026 11:21:30 -0600", f"<m{n}@x>",
                                cc="boss@agentnine.example.com" if n == 3 else None) for n in range(1, 251)})
    monkeypatch.setattr(na, "imap_connect", lambda: (box, "operator@example.com"))
    idx = na.real_read_sent_index(now=datetime(2026, 11, 21, 9, 0, tzinfo=timezone.utc))
    assert len(idx.to) == 251 and "agent250@agentnine.example.com" in idx.to and "boss@agentnine.example.com" in idx.to
    assert len(idx.subjects) == 250 and "3 oak ave" in idx.subjects
    assert idx.latest is not None and idx.count_24h_external == 250
    assert box.selected[1] is True and all("PEEK" in spec for spec in box.fetched)          # read-only, BODY.PEEK


def test_the_poller_is_read_only_and_the_first_pass_only_sets_the_cursor(na, inbox):
    st = na.load_state()
    summaries = []
    counts = na.poll_inbox(st, {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": ""}}, SAT,
                           lambda s, b: summaries.append((s, b)))
    assert counts["replies"] == 0 and summaries == [] and st["poll"]["last_uid"] == 1
    assert inbox.selected == ("INBOX", True)                                   # read-only
    assert all("PEEK" in spec for spec in inbox.fetched)                       # and BODY.PEEK only


def test_a_reply_from_a_sent_deal_makes_one_deal_reply_summary(na, inbox):
    st = na.load_state()
    book = {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "2026-11-21T14:00:00Z"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)                           # sets the cursor at uid 1
    inbox.messages[2] = raw("Sam Agent <agent@agentnine.example.com>", "Re: 900 Fir Ln",
                            "Yes it is still available. Seller wants to see an offer by Monday.\r\n\r\nOn Sat, Nov 21, 2026 at 9:00 AM Maharsh "
                            "wrote:\r\n> Hi Sam, I'm an investor", "<r1@agentnine>")
    inbox.messages[3] = raw("operator@example.com", "[DEAL-REPLY] 900 Fir Ln", "our own summary", "<self@x>")           # ignored: from us
    inbox.messages[4] = raw("stranger@elsewhere.example.com", "hello", "spam", "<s@x>")                                # unknown: not downloaded
    summaries = []
    counts = na.poll_inbox(st, book, SAT, lambda s, b: summaries.append((s, b)))
    assert counts["replies"] == 1 and len(summaries) == 1
    subj, body = summaries[0]
    assert subj == "[DEAL-REPLY] 900 Fir Ln"
    assert "Yes it is still available" in body and "investor" not in body and "agent@agentnine.example.com" in body
    assert len(inbox.fetched) and not any("[]" in spec and "PEEK" not in spec for spec in inbox.fetched)
    assert na.poll_inbox(st, book, SAT, lambda s, b: summaries.append((s, b)))["replies"] == 0                    # never twice
    assert len(summaries) == 1


def test_a_reply_is_matched_by_street_when_it_comes_from_a_colleague(na, inbox):
    st = na.load_state()
    book = {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": ""}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Colleague <someone@agentnine.example.com>", "Re: 900 Fir Lane", "I'm covering this listing.", "<c1@x>")
    out = []
    assert na.poll_inbox(st, book, SAT, lambda s, b: out.append(s))["replies"] == 1 and out == ["[DEAL-REPLY] 900 Fir Ln"]


def test_out_of_office_replies_are_not_summarised(na, inbox):
    st = na.load_state()
    book = {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": ""}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("agent@agentnine.example.com", "Automatic reply: Re: 900 Fir Ln", "I am out of the office.", "<o@x>")
    out = []
    counts = na.poll_inbox(st, book, SAT, lambda s, b: out.append(s))
    assert counts["replies"] == 0 and counts["auto"] == 1 and out == []


def test_a_bounce_notice_is_recorded_and_the_address_kept_off_the_list(na, inbox):
    st = na.load_state()
    st["sends"] = [{"timestamp": "2026-11-21T14:00:00Z", "to": "gone@agentnine.example.com", "subject": "900 Fir Ln",
                    "message_id": "<m1@x>", "status": "sent"}]
    book = {"gone@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": ""}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Mail Delivery Subsystem <mailer-daemon@googlemail.com>", "Delivery Status Notification (Failure)",
                            "Your message wasn't delivered to gone@agentnine.example.com because the address couldn't be found.\r\n"
                            "Final-Recipient: rfc822; gone@agentnine.example.com\r\nAction: failed\r\nStatus: 5.1.1", "<b1@x>")
    counts = na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert counts["bounces"] == 1 and counts["hard"] == 1
    assert "gone@agentnine.example.com" in st["bounced"] and st["sends"][0]["status"] == "bounced_hard"
    assert st["bounce_events"][0]["kind"] == "hard"


def test_a_google_block_in_a_bounce_pauses_cold_mail(na, inbox):
    st = na.load_state()
    book = {"a@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": ""}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("mailer-daemon@googlemail.com", "Delivery Status Notification (Failure)",
                            "Final-Recipient: rfc822; a@agentnine.example.com\r\nAction: failed\r\nStatus: 5.7.28\r\n"
                            "550 5.7.28 Gmail has detected that this message is likely unsolicited mail", "<b2@x>")
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert na.pause_active(st, SAT)["why"] == "Google block 5.7.28"


def test_the_poller_runs_only_between_8_am_and_9_pm_every_five_minutes(na):
    st = na.load_state()
    et = lambda h, m=0: datetime(2026, 11, 21, h, m, tzinfo=ET)
    assert not na.poll_due(st, et(7, 59)) and na.poll_due(st, et(8, 0)) and na.poll_due(st, et(20, 59)) and not na.poll_due(st, et(21, 0))
    st["poll"]["last_poll"] = na.utc_iso(et(10, 0))
    assert not na.poll_due(st, et(10, 4)) and na.poll_due(st, et(10, 5))


def test_the_address_book_covers_every_sent_deal_including_the_live_ones(na):
    na.atomic_write_json(na.LOG_PATH, {"sends": [
        {"timestamp": "2026-11-19T23:19:06Z", "to": "Live@live.example.com", "subject": "1701 N 12th St", "status": "sent"},
        {"timestamp": "2026-11-20T16:25:06Z", "to": "bad@live.example.com", "subject": "915 Dawson St", "status": "bounced_5.1.6"},
        {"timestamp": "2026-11-20T16:25:06Z", "to": "no@live.example.com", "subject": "x", "status": "failed"}]})
    book = na.known_recipients(na.load_state(), [])
    assert set(book) == {"live@live.example.com", "bad@live.example.com"}
    assert book["live@live.example.com"]["street"] == "1701 N 12th St"
    assert na.strip_quoted("Thanks!\n\n> quoted\nmore") == "Thanks!"


# -- independence ---------------------------------------------------------------------------------------------------------------------
def test_the_script_is_independent_of_the_cloud_desk_and_the_nj_database():
    src = (ROOT / "scripts" / "national_autopilot.py").read_text(encoding="utf-8")
    assert "runtime_cloud" not in src.replace("`data/runtime_cloud.json`", "")
    for forbidden in ("from db", "import db", "wholesaling.db", "cloud_desk", "gmail_autopilot", "SessionLocal", "get_session"):
        assert forbidden not in src, forbidden
    assert "readonly=True" in src and "BODY.PEEK" in src


def test_desk_yml_keeps_nj_cold_openers_off_for_good():
    import yaml
    desk = yaml.safe_load((ROOT / ".github" / "workflows" / "desk.yml").read_text(encoding="utf-8"))
    env = desk["jobs"]["desk"]["env"]
    assert str(env["DAILY_OPENERS"]) == "0"
    text = (ROOT / ".github" / "workflows" / "desk.yml").read_text(encoding="utf-8")
    assert 'CYCLE_SECONDS: "900"' in text


def test_new_deals_appended_to_the_queue_file_are_picked_up_without_a_restart(na, monkeypatch):
    """The daemon re-reads national_send_queue.json every cycle (`one_cycle` -> `load_queue`), so a merge by another chat needs no reload."""
    monkeypatch.setattr(na, "now_et", lambda: SAT)
    monkeypatch.setattr(na, "tick_poll", lambda now, st=None, queue=None: None)
    first = item(na, id="N1", street="910 Pine Ct", to="a@agentnew.example.com", subject="910 Pine Ct", body=BODY.format(first="Sam", street="910 Pine Ct"))
    na.atomic_write_json(na.QUEUE_PATH, {"skip": [], "use_alternates": [], "items": [first]})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    assert na.one_cycle(None)["send"]["street"] == "910 Pine Ct"
    st = na.load_state()
    st["next_send_after"] = None
    na.save_state(st)
    late = item(na, id="N2", street="920 Oak Ct", to="b@agentnew.example.com", subject="920 Oak Ct", body=BODY.format(first="Sam", street="920 Oak Ct"))
    na.atomic_write_json(na.QUEUE_PATH, {"skip": [], "use_alternates": [], "items": [first, late]})       # appended while the daemon runs
    out = na.one_cycle(None)["send"]
    assert out["action"] == "sent" and out["street"] == "920 Oak Ct"


def test_a_held_deal_stays_in_the_queue_but_is_never_sent_until_released(na, monkeypatch, capsys):
    queue_of(na, skip=[], alternates=[])
    na.cmd_hold(type("A", (), {"hold": ["100 Alder", "pat@agenttwo"], "release": None})())
    q = na.load_queue()
    assert {i["id"] for i in q if i["held"]} == {"1", "2"} and len(q) == 4
    assert na.refusal(next(i for i in q if i["id"] == "1"), ctx_for(na), SAT)[0] == "hold"
    out = na.tick_send(SAT, queue=q, rng=random.Random(3))
    assert out["action"] == "sent" and out["street"] not in ("100 Alder Way", "200 Birch Rd")
    na.cmd_build_queue(type("A", (), {"skip": [], "alt": []})())               # a rebuild keeps the holds
    assert {i["id"] for i in na.load_queue() if i["held"]} == {"1", "2"}
    na.cmd_hold(type("A", (), {"hold": None, "release": ["100 Alder"]})())
    assert {i["id"] for i in na.load_queue() if i["held"]} == {"2"}


def test_warm_replies_never_use_a_cold_slot(na):
    now = SAT.astimezone(timezone.utc)
    stamp = lambda h: (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
    na.atomic_write_json(na.LOG_PATH, {"sends": [
        {"timestamp": stamp(1), "to": "a@x.example.com", "subject": "Re: 100 Alder Way", "status": "sent"},
        {"timestamp": stamp(2), "to": "b@x.example.com", "subject": "300 Cedar St backup offer", "wave": "warm", "status": "sent"},
        {"timestamp": stamp(3), "to": "c@x.example.com", "subject": "400 Dune Ave", "kind": "followup", "status": "sent"},
        {"timestamp": stamp(4), "to": "d@x.example.com", "subject": "Fwd: 500 Elm Ct", "status": "sent"},
        {"timestamp": stamp(5), "to": "e@x.example.com", "subject": "600 Fir Ln", "wave": 4, "status": "sent"}]})        # the one cold send
    assert na.sent_in_last(na.load_state(), SAT) == 1


def test_a_soft_bounce_never_trips_the_brake_but_the_next_hard_one_does(na):
    st = na.load_state()
    now = SAT.astimezone(timezone.utc)
    st["sends"] = [{"timestamp": (now - timedelta(hours=2 + i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "to": f"u{i}@a.example.com",
                    "subject": f"s{i}", "status": "sent"} for i in range(25)]
    st["bounce_events"] = [{"email": "h1@a.example.com", "kind": "hard", "ts": na.utc_iso(now), "code": ""},
                           {"email": "h2@a.example.com", "kind": "hard", "ts": na.utc_iso(now), "code": ""}]      # 2 of 25 = 8%
    na.record_bounce(st, "full@a.example.com", "soft", SAT)
    assert na.pause_active(st, SAT) is None
    na.record_bounce(st, "u1@a.example.com", "hard", SAT)
    assert na.pause_active(st, SAT)["until"] is None
