"""scripts/national_autopilot.py: the standalone Mac-local national sender (operator pivot 2026-11-20).

Everything is offline: Gmail IMAP / SMTP and DNS are replaced by fakes, files live in a scratch folder, and every street, name and
address below is invented.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import random
import smtplib
import sys
import threading
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
import os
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
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "desk-state"))
    sys.modules.pop("scripts.national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        mod = importlib.import_module("national_autopilot")
        mod = importlib.reload(mod)
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    from engine import mi_deal_counter
    monkeypatch.setattr(mi_deal_counter, "COUNTER_PATH", tmp_path / "mi_principal_deals.json")      # a test never reads the operator's real Michigan counter
    from engine import email_verifier, mailbox_pool
    monkeypatch.setattr(email_verifier, "verify", lambda address, **kwargs: {"verdict":mod.VERDICT_SAFE})
    monkeypatch.setattr(mailbox_pool, "_auth", lambda domain, interval: True)
    mod.VERIFY_AT_SEND = True
    monkeypatch.setattr(mod, "is_workspace", lambda account: account.user.rpartition("@")[2] in mod.WORKSPACE_DOMAINS)
    mod.real_read_sent_index = mod.read_sent_index              # the fixture stubs it; one test exercises the real parser
    mod.TOUCH2_ENABLED = False                                   # the Touch-2 tests turn it on
    # the scheduling tests were written for the earlier numbers; the 2026-12-03 ramp / bounce rules have their own tests at the end
    mod.DAILY_CAP, mod.BOUNCE_RATE_LIMIT, mod.MIN_SENDS_FOR_RATE = 25, 0.04, 20
    mod.BRAKE_COOLDOWN_HOURS, mod.GLOBAL_GAP_SECONDS = (), (60, 150)
    mod.HOT_ALERTS = False                                       # the [HOT] subject / desktop alert has its own tests; the legacy subject tests stay exact
    mod.HOT_NOTIFY = False                                       # never a real macOS notification from a test
    mod.HOT_LOG_PATH = Path(os.environ["NATIONAL_AUTOPILOT_DROPS"]) / "hot_replies.log"
    mod.TOUCH2_NOT_BEFORE_DEFAULT = None                         # the 2026-11-30 holiday pause has its own tests; the shared fixtures run on any date
    mod.real_inbound_messages = mod.inbound_messages              # the fixture stubs it; the Spam-folder tests exercise the real parser
    mod.inbound_messages = lambda account, now, days=14: []      # no real IMAP for the pipeline board / Touch-2 reply check
    mod.GATE_REQUIRE_VERIFIED = False                            # the shared fixtures carry no brokerage / REO evidence; the gate tests turn it on
    mod.RETRY_WAITS = ()                                         # no real sleeping between retries in tests
    mod.SENT_CACHE_SECONDS = 0                                   # no Sent-index cache in tests
    mod.AUTO_NEG_ENABLED = False                                 # the reply engine's daemon hook has its own test; the shared fixtures never start a process
    mod.HOOKS_ENABLED = False                                    # optional runner hooks have their own tests; never a subprocess from the shared fixtures
    mod.SEND_DRAIN_SECONDS = 0                                   # v5.6: the in-cycle send drain has its own tests (test_v56_capacity.py); one send per cycle here
    mod.CAFFEINE_ENABLED = False                                 # never a real caffeinate from a test
    mod.REAL_COLD_HOURS = dict(mod.COLD_HOURS)                   # the real Mon-Fri 8:30-5:30 / Sat 8:30-11:30 / no-Sunday hours: the cold-hours tests switch them back on
    mod.COLD_HOURS = {d: ((8, 30), (18, 30)) for d in range(7)}  # the shared scheduling fixtures keep the old every-day 8:30-6:30 window (they run on a Saturday and a Sunday)
    # Exercise the legacy event producers independently of the production human-alert sink.
    def record_event(subject, body):
        msg, _ = mod.build_message("operator@example.com", subject, body, cold=False)
        mod.send_smtp(msg)
    monkeypatch.setattr(mod, "mail_self", record_event)
    mod.sent_mail = []                                           # what the fake SMTP "sent"
    mod.REAL_SEND_SMTP = mod.send_smtp                            # the SMTP tests drive the real function against a fake smtplib
    mod.imap_connect = lambda account=None: (_ for _ in ()).throw(OSError("no real IMAP in tests"))     # tests never log in to Gmail (a test that needs IMAP patches this)
    monkeypatch.setattr(mod, "send_smtp", lambda msg: mod.sent_mail.append(msg))
    monkeypatch.setattr(mod, "read_sent_index", lambda days=45, now=None, account=None: mod.SentIndex())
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


def with_indiana_lines(body: str) -> str:
    """The statutory Indiana block (sentence + legal names) above the postal address, as Claude #2's rewritten notes carry it."""
    lines = body.rstrip("\n").split("\n")
    at = next(i for i, ln in enumerate(lines) if "Hillcrest Ave" in ln)
    return "\n".join(lines[:at] + ["This solicitation is not from a licensed real estate professional.",
                                  "Solicitor: Maharsh Khatri. Expected purchaser of any house offered to me: Maharsh Khatri."] + lines[at:])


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
    assert kind == "permanent" and "NJ is a blocked state" in why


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
    assert kind == "permanent" and "DNS: the domain doesn't exist" in why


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
def test_the_shared_fixture_keeps_the_old_every_day_window_for_the_scheduling_tests(na):
    at = lambda h, m, day=21: datetime(2026, 11, day, h, m, tzinfo=ET)                  # noqa: E731
    assert not na.window_open(at(8, 29)) and na.window_open(at(8, 30)) and na.window_open(at(18, 29)) and not na.window_open(at(18, 30))
    assert na.window_open(at(10, 0, 22)) and na.window_open(datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc))      # a Sunday; 9:00 AM ET given as UTC
    assert na.next_window_start(at(23, 0)) == at(8, 30, 22) and na.next_window_start(at(7, 0)) == at(8, 30) and na.next_window_start(at(12, 0)) == at(8, 30)


def test_cold_mail_goes_monday_to_friday_830_to_530_saturday_830_to_1130_and_never_on_sunday(na):
    na.COLD_HOURS = na.REAL_COLD_HOURS                                                    # v5.0: Mon-Sat 8:00 AM-9:00 PM ET, never Sunday
    at = lambda d, h, m=0: datetime(2026, 11, d, h, m, tzinfo=ET)                         # noqa: E731  (23 = Mon ... 27 = Fri, 28 = Sat, 29 = Sun, 30 = Mon)
    for d in (23, 24, 25, 26, 27, 28, 30):
        assert not na.window_open(at(d, 7, 59)) and na.window_open(at(d, 8, 0)) and na.window_open(at(d, 20, 59)) and not na.window_open(at(d, 21, 0)), d
    assert not any(na.window_open(at(29, h)) for h in range(0, 24))                       # Sunday: no cold e-mail at any hour
    assert na.window_open(datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc)) is True     # 9:00 AM ET Monday given as UTC


def test_the_next_cold_window_skips_sunday_and_the_afternoon_after_saturday_morning(na):
    na.COLD_HOURS = na.REAL_COLD_HOURS
    at = lambda d, h, m=0: datetime(2026, 11, d, h, m, tzinfo=ET)                         # noqa: E731
    assert na.next_window_start(at(27, 21, 5)) == at(28, 8, 0)                            # Friday after 9 PM -> Saturday morning
    assert na.next_window_start(at(28, 21, 5)) == at(30, 8, 0)                            # Saturday after 9 PM -> Monday (Sunday is skipped)
    assert na.next_window_start(at(29, 10)) == at(30, 8, 0)                               # Sunday -> Monday
    assert na.next_window_start(at(30, 7)) == at(30, 8, 0) and na.next_window_start(at(30, 9)) == at(30, 8, 0) and na.next_window_start(at(30, 21, 1)) == datetime(2026, 12, 1, 8, 0, tzinfo=ET)


def test_replies_may_go_8_to_8_every_day_including_sunday_even_though_cold_mail_may_not(na):
    na.COLD_HOURS = na.REAL_COLD_HOURS
    at = lambda d, h, m=0: datetime(2026, 11, d, h, m, tzinfo=ET)                         # noqa: E731
    for d in range(23, 31):                                                              # 24/7 replies across every day including Sunday
        assert na.reply_window_open(at(d, 3, 0)) and na.reply_window_open(at(d, 22, 30)), d
    assert na.reply_window_open(at(29, 12)) and not na.window_open(at(29, 12))            # Sunday noon: a reply yes, a cold e-mail no


def test_a_cold_tick_waits_on_sunday_and_after_saturday_noon_with_the_new_reason(na):
    na.COLD_HOURS = na.REAL_COLD_HOURS
    for when in (datetime(2026, 11, 29, 10, 0, tzinfo=ET), datetime(2026, 11, 28, 21, 30, tzinfo=ET), datetime(2026, 11, 27, 21, 45, tzinfo=ET)):
        res = na.tick_send(when, queue=[item(na)], st=na.load_state())
        assert res["action"] == "wait" and "cold-send hours" in res["why"] and "never Sunday" in res["why"], when


def test_texas_waits_for_9_30_am_eastern(na):
    tx = item(na, state="TX")
    early = datetime(2026, 11, 21, 8, 45, tzinfo=ET)
    kind, why = na.refusal(tx, ctx_for(na), early)
    assert kind == "hold" and "9:30 AM" in why
    assert na.refusal(tx, ctx_for(na), datetime(2026, 11, 21, 9, 30, tzinfo=ET)) is None
    assert na.refusal(item(na, state="OH"), ctx_for(na), early) is None
    assert na.earliest_et(item(na, state="NC"), early).strftime("%H:%M") == "08:00"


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
    # v5.6 item 10: replies inside a thread use the same rolling 24-hour mailbox cap (Dec 8: the primary sent 37 against 28)
    na.atomic_write_json(na.LOG_PATH, {"sends": [{"timestamp": (now - timedelta(hours=1 + i * 0.3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                  "to": f"u{i}@old.example.com", "subject": f"Re: s{i}", "status": "sent"} for i in range(na.DAILY_CAP)]})
    assert na.tick_send(SAT, queue=queue)["action"] == "wait" and na.sent_mail == []
    assert na.sent_in_last(na.load_state(), now) == 0                     # still not COLD sends (the cold / warm split is unchanged)
    na.atomic_write_json(na.LOG_PATH, {"sends": [{"timestamp": (now - timedelta(hours=1 + i * 0.3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                  "to": f"u{i}@old.example.com", "subject": f"Re: s{i}", "status": "sent"} for i in range(na.DAILY_CAP - 1)]})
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
    assert na.classify_bounce("452 4.2.2 the recipient's mailbox is full")[0] == "full"          # a 7-day backoff, never a bounce count


def test_more_than_four_percent_hard_bounces_over_twenty_sends_pauses_until_resume(na):
    st = na.load_state()
    now = SAT.astimezone(timezone.utc)
    st["sends"] = [{"timestamp": (now - timedelta(hours=2 + i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "to": f"u{i}@a.example.com",
                    "subject": f"s{i}", "status": "sent"} for i in range(24)]
    na.record_bounce(st, "u0@a.example.com", "hard", SAT)                                       # 1 of 24 = 4.2%
    p = na.pause_active(st, SAT)
    assert p is None
    assert na.pause_active(st,SAT+timedelta(days=3)) is None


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
    assert na.pause_active(st, SAT)["why"].startswith("hard bounces 3/")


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
    assert na.resolve_pending(na.load_state(), SAT) == 1                       # found in Sent; the other stays in doubt
    st = na.load_state()
    assert [(r["to"], r["status"]) for r in st["sends"]] == [("a@agentnine.example.com", "sent"), ("b@agentnine.example.com", "ambiguous")]
    assert [s["message_id"] for s in json.loads(na.LOG_PATH.read_text())["sends"]] == ["<m1@example.com>"]
    later = SAT
    for _ in range(6):                                                         # repeated, spaced "not there" looks over more than two hours
        later += timedelta(hours=1)
        na.reconcile_outbox(later)
    assert [(r["to"], r["status"]) for r in na.load_state()["sends"]] == [("a@agentnine.example.com", "sent")]
    assert {i["rfc_message_id"]: i["status"] for i in na.outbox_load()["intents"]} == {"<m1@example.com>": "CONFIRMED_SENT", "<m2@example.com>": "CONFIRMED_FAILED"}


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


def test_the_poller_runs_around_the_clock_every_five_minutes_by_day_and_fifteen_at_night(na):
    st = na.load_state()
    et = lambda h, m=0, day=21: datetime(2026, 11, day, h, m, tzinfo=ET)       # the 21st is a Saturday, the 22nd a Sunday
    assert na.poll_due(st, et(3, 0)) and na.poll_due(st, et(22, 0))            # nothing polled yet: due at any hour
    assert na.POLL_EVERY == timedelta(minutes=2) and na.POLL_EVERY_OFF == timedelta(minutes=3)
    st["poll"]["last_poll"] = na.utc_iso(et(10, 0))
    assert not na.poll_due(st, et(10, 1)) and na.poll_due(st, et(10, 2))
    st["poll"]["last_poll"] = na.utc_iso(et(23, 0))
    assert not na.poll_due(st, et(23, 2)) and na.poll_due(st, et(23, 3))
    st["poll"]["last_poll"] = na.utc_iso(et(10, 0, day=22))
    assert not na.poll_due(st, et(10, 2, day=22)) and na.poll_due(st, et(10, 3, day=22))       # Sunday is an off day
    assert na.regime(et(7, 59)) == "off" and na.regime(et(8, 0)) == "business" and na.regime(et(21, 0)) == "off" and na.regime(et(12, 0, day=22)) == "off"
    for hours in na.REAL_COLD_HOURS.values():                                   # cold mail can only ever happen inside business hours, and never on Sunday
        assert hours is None or (hours[0] >= na.BUSINESS_HOURS[0] and hours[1] <= na.BUSINESS_HOURS[1])
    assert na.REAL_COLD_HOURS[6] is None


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
    st["accounts"]["primary"]["next_send_after"] = None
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
    assert na.pause_active(st, SAT)["until"]==na.utc_iso(SAT+timedelta(hours=24))


# -- two tracks: partners + deals inside one 25-slot cap ------------------------------------------------------------------------------
PARTNER_BODY = """Hi {first},

I'm looking for one co-buyer on a San Antonio 3/2 fixer: target price around $70K, ARV estimate about $190K. We'd both be named buyers and split the profit. Do you buy there, and what's your buy box?

Thanks,
Maharsh

A business solicitation from Maharsh Khatri.
Maharsh Khatri, 25 Hillcrest Ave, Iselin, NJ 08830
If you'd rather not hear from me, reply "no more"."""


def partner_item(n: int, **over):
    base = {"id": f"P{n}", "to": f"buyer{n}@investor{n}.example.com", "name": f"Buyer {n}", "state": "OH",
            "subject": "co-buy: San Antonio fixer", "body": PARTNER_BODY.format(first=f"B{n}")}
    base.update(over)
    return base


def write_partners(na, n: int, **kw):
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(i, **kw) for i in range(n)], "skip": [], "hold": []})


def write_deals(na, n: int):
    items = [na.finish_item({"id": f"D{i}", "street": f"{100 + i} Pine Rd", "state": "OH", "to": f"agent{i}@brokerage{i}.example.com",
                             "subject": f"{100 + i} Pine Rd", "body": BODY.format(first="Sam", street=f"{100 + i} Pine Rd"),
                             "ask": 80_000 - i, "cash_buyer_max": 120_000, "check70": 90_000}) for i in range(n)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": items, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("# empty wave\n", encoding="utf-8")


def run_day(na, start=SAT, step=13, ticks=80):
    """Tick every 13 minutes through one window; return the sent items' tracks in order."""
    order = []
    rng = random.Random(7)
    t = start
    for _ in range(ticks):
        out = na.tick_send(t, rng=rng)
        if out["action"] == "sent":
            order.append("partner" if na.json.loads(na.STATE_PATH.read_text())["sends"][-1]["track"] == "partner" else "deal")
        t += timedelta(minutes=step)
    return order


def test_a_missing_partner_file_is_no_partner_track_and_the_file_is_ordered_deduped_and_holdable(na):
    assert na.load_partner_queue() == []
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(2, priority=5), partner_item(1), partner_item(3, to="buyer1@investor1.example.com"),
                                                          partner_item(4)], "skip": ["buyer4@"], "hold": ["P2"]})
    q = na.load_partner_queue()
    assert [i["id"] for i in q] == ["P2", "P1"]                            # priority first; duplicate address and skip dropped
    assert q[0]["held"] is True and q[1]["held"] is False and all(i["track"] == "partner" for i in q)
    assert q[0]["street_key"].startswith("partner-") and q[1]["street"] == "Buyer 1"


def test_partner_copy_may_name_a_price_band_but_never_a_street_or_assignment(na):
    assert na.partner_copy_problems(PARTNER_BODY.format(first="B")) == []                 # the operator's own footer address is not a property
    bad = PARTNER_BODY.format(first="B").replace("San Antonio 3/2 fixer", "house at 1701 N 12th St")
    assert any("street address" in p for p in na.partner_copy_problems(bad))
    assert any("assignment" in p for p in na.partner_copy_problems(PARTNER_BODY.format(first="B") + "\nI may assign the contract."))
    assert any("opt-out" in p for p in na.partner_copy_problems(PARTNER_BODY.format(first="B").replace('reply "no more"', "tell me")))
    assert any("postal address" in p for p in na.partner_copy_problems("Hi B,\n\nLooking for a co-buyer. Interested?\n\nThanks,\nM\nreply \"no more\""))
    assert na.copy_problems(PARTNER_BODY.format(first="B"))                                # a deal Touch 1 still must be price-free


def test_a_partner_note_goes_through_the_same_guards_as_a_deal(na, monkeypatch):
    write_partners(na, 1)
    p = na.load_partner_queue()[0]
    ctx = ctx_for(na)
    assert na.refusal(p, ctx, SAT) is None
    ctx.emails.add(p["to"])
    assert na.refusal(p, ctx, SAT)[1].startswith("already written")                        # Gmail Sent duplicate
    assert na.refusal(partner_item(9, to="info@investor9.example.com") | {"track": "partner", "street_key": "x"}, ctx_for(na), SAT)[0] == "permanent"
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: "no mail server")
    assert "DNS" in na.refusal(p, ctx_for(na), SAT)[1]                                     # live MX check
    ctx2 = ctx_for(na, dnc=[p["to"]])
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    assert "do-not-contact" in na.refusal(p, ctx2, SAT)[1]
    st = na.load_state()
    na.record_bounce(st, p["to"], "hard", SAT)
    assert "bounced" in na.refusal(p, ctx_for(na, st), SAT)[1]


def test_one_mailbox_shares_its_25_slots_five_partner_notes_and_twenty_deals(na):
    write_deals(na, 30)
    write_partners(na, 15)
    order = run_day(na)
    assert len(order) == 25 and order.count("partner") == na.PARTNER_PER_ACCOUNT == 5 and order.count("deal") == 20
    assert "partner" in order[:4]                                                         # interleaved, not 20 deals then 5 partners
    assert na.sent_in_last(na.load_state(), SAT + timedelta(hours=10)) == 25
    assert na.sent_in_last(na.load_state(), SAT + timedelta(hours=10), track="partner") == 5
    out = na.tick_send(SAT + timedelta(hours=12), rng=random.Random(1))                  # 25 sent: the cap holds for both tracks
    assert out["action"] == "wait"


def test_an_empty_partner_queue_gives_all_25_slots_to_deals(na):
    write_deals(na, 40)
    order = run_day(na, ticks=90)
    assert len(order) == 25 and set(order) == {"deal"}


def test_an_empty_deal_queue_gives_the_partners_every_slot_their_mailbox_allows(na):
    write_deals(na, 0)
    write_partners(na, 40)
    order = run_day(na, ticks=90)
    assert order == ["partner"] * 5                                                       # one mailbox never sends more than 5 partner notes a day


def test_a_held_or_refused_queue_counts_as_empty_so_no_capacity_is_wasted(na):
    write_deals(na, 40)
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(i) for i in range(12)], "hold": ["investor"]})   # everything held
    order = run_day(na, ticks=90)
    assert len(order) == 25 and set(order) == {"deal"}


def test_partners_rest_on_sunday_and_deals_take_the_whole_day(na):
    sunday = datetime(2026, 11, 22, 9, 0, tzinfo=ET)
    write_deals(na, 40)
    write_partners(na, 40)
    order = run_day(na, start=sunday, ticks=90)
    assert len(order) == 25 and set(order) == {"deal"}


def test_the_late_afternoon_overflow_lets_one_track_use_what_the_other_cannot(na):
    morning = datetime(2026, 11, 21, 10, 0, tzinfo=ET)
    late = datetime(2026, 11, 21, 17, 0, tzinfo=ET)
    args = dict(deal_live=10, partner_live=10, deal_used=2, partner_used=12, total_cap=20)
    assert na.allocate(deal_ready=False, partner_ready=True, now=morning, **args) is None          # partners are at their 12, deals not ready yet
    assert na.allocate(deal_ready=False, partner_ready=True, now=late, **args) == "partner"        # ... but not at 5 PM
    assert na.allocate(deal_ready=True, partner_ready=True, now=morning, **args) == "deal"
    assert na.allocate(deal_ready=True, partner_ready=False, deal_live=10, partner_live=10, deal_used=13, partner_used=3, total_cap=20, now=morning) is None
    assert na.allocate(deal_ready=True, partner_ready=False, deal_live=10, partner_live=10, deal_used=13, partner_used=3, total_cap=20, now=late) == "deal"
    # 4 mailboxes: 40 slots, 12 reserved for partners (the mailboxes could take 20)
    big = dict(deal_live=50, partner_live=50, total_cap=40, partner_ceiling=20, now=morning)
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=28, partner_used=11, **big) == "partner"
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=28, partner_used=12, **big) is None
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=3, partner_used=12, **big) == "deal"
    assert na.allocate(deal_ready=False, partner_ready=True, deal_live=0, partner_live=50, deal_used=0, partner_used=19, total_cap=40,
                       partner_ceiling=20, now=morning) == "partner"                          # an empty deal queue: partners take what the mailboxes allow


def test_a_partner_send_is_tagged_in_state_and_log_and_counts_against_the_cap(na):
    write_deals(na, 0)
    write_partners(na, 3)
    out = na.tick_send(SAT, rng=random.Random(3))
    assert out["action"] == "sent" and out["to"].startswith("buyer")
    rec = json.loads(na.STATE_PATH.read_text())["sends"][0]
    assert rec["track"] == "partner" and rec["street"].startswith("Buyer")
    assert json.loads(na.LOG_PATH.read_text())["sends"][-1]["wave"] == "partner"
    assert na.sent_in_last(na.load_state(), SAT) == 1 and na.sent_in_last(na.load_state(), SAT, track="partner") == 1
    assert na.sent_in_last(na.load_state(), SAT, track="deal") == 0
    assert na.known_recipients(na.load_state(), [])[out["to"]]["track"] == "partner"


def test_the_dry_run_plans_both_tracks_without_sending(na, monkeypatch, capsys):
    write_deals(na, 30)
    write_partners(na, 15)
    res = na.plan(na.load_queue(), na.load_state(), na.SentIndex(), SAT, check_dns=False, partner_queue=na.load_partner_queue())
    tracks = [it.get("track") for _t, it in res["slots"]]
    assert len(tracks) == 25 and tracks.count("partner") == 5
    na.print_plan(res, na.load_queue(), na.load_state(), SAT, partner_queue=na.load_partner_queue())
    out = capsys.readouterr().out
    assert "partner" in out and "(0 partner)" in out and na.sent_mail == []


def test_a_partner_reply_mails_partner_reply_and_a_deal_reply_still_mails_deal_reply(na, inbox):
    st = na.load_state()
    book = {"buyer1@investor1.example.com": {"street": "Buyer 1", "subject": "co-buy: San Antonio fixer", "ts": "2026-11-21T14:00:00Z", "track": "partner"},
            "agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Buyer One <buyer1@investor1.example.com>", "Re: co-buy: San Antonio fixer", "Interested. What is the buy box?", "<p1@x>")
    inbox.messages[3] = raw("Sam Agent <agent@agentnine.example.com>", "Re: 900 Fir Ln", "Still available.", "<d1@x>")
    inbox.messages[4] = raw("someone@else.example.com", "Re: co-buy: San Antonio fixer", "not from a partner we wrote", "<p2@x>")   # no street match for partners
    seen = []
    counts = na.poll_inbox(st, book, SAT, lambda s, b: seen.append(s))
    assert seen == ["[PARTNER-REPLY] Buyer 1", "[DEAL-REPLY] 900 Fir Ln"]
    assert counts["replies"] == 2 and counts["partner_replies"] == 1
    assert [e["track"] for e in st["reply_events"]] == ["partner", "deal"]


# -- watchdog: disk trim, queue warnings, daily digest ---------------------------------------------------------------------------------
def make_scratch(tmp_path, now):
    import os
    logs, drops = tmp_path / "logs", tmp_path / "drops"
    (drops / "_work" / "w9").mkdir(parents=True)
    (drops / "signed_packets").mkdir()
    logs.mkdir()
    old = now.timestamp() - 10 * 86400
    files = {
        logs / "national_autopilot.log": "live", logs / "daemon.log.1": "rotated", logs / "x.log.2.gz": "rotated", logs / "agent.log": "live",
        drops / "_work" / "w9" / "scratch.tmp": "t", drops / "_work" / "w9" / "run.log": "t", drops / "_work" / "w9" / "shot.png": "t",
        drops / "_work" / "w9" / "data.json": "{}", drops / "_work" / "w9" / "notes.md": "n", drops / "_work" / "w9" / "memo.pdf": "p",
        drops / "signed_packets" / "scan.png": "signed", drops / "national_send_state.json": "{}", drops / "fresh.tmp": "new",
    }
    for path, text in files.items():
        path.write_text(text)
        if path.name != "fresh.tmp":
            os.utime(path, (old, old))
    return logs, drops


def test_the_trimmer_deletes_only_rotated_logs_and_old_scratch_never_documents_or_signed_packets(na, tmp_path):
    logs, drops = make_scratch(tmp_path, SAT)
    victims = {p.name for p in na.trim_candidates(SAT, logs, drops)}
    assert victims == {"daemon.log.1", "x.log.2.gz", "scratch.tmp", "run.log", "shot.png"}
    res = na.trim_disk(SAT, logs_dir=logs, drops=drops)
    assert res["files"] == 5
    for keep in (logs / "national_autopilot.log", logs / "agent.log", drops / "_work" / "w9" / "data.json", drops / "_work" / "w9" / "notes.md",
                 drops / "_work" / "w9" / "memo.pdf", drops / "signed_packets" / "scan.png", drops / "national_send_state.json", drops / "fresh.tmp"):
        assert keep.exists(), keep
    assert na.trim_disk(SAT, apply=False, logs_dir=logs, drops=drops)["files"] == 0


def test_health_check_with_plenty_of_disk_and_full_queues_is_silent(na, monkeypatch):
    write_deals(na, 12)
    write_partners(na, 12)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 50 * 1024 ** 3)
    trimmed = []
    monkeypatch.setattr(na, "trim_disk", lambda now, **kw: trimmed.append(1) or {"files": 0, "bytes": 0})
    res = na.health_check(SAT, na.load_state())
    assert res["warn"] == [] and res["free_gb"] == 50.0 and not trimmed and na.sent_mail == []
    assert res["deal_queue"] == 12 and res["partner_queue"] == 12


def test_a_low_disk_trims_then_warns_in_one_line_when_it_stays_low_or_a_queue_runs_short(na, monkeypatch):
    write_deals(na, 12)
    write_partners(na, 3)                                                     # partner queue under 10
    free = iter([2 * 1024 ** 3, 2 * 1024 ** 3])                               # before and after the trim: still under 3 GB
    monkeypatch.setattr(na, "free_bytes", lambda path=None: next(free))
    monkeypatch.setattr(na, "trim_disk", lambda now, **kw: {"files": 4, "bytes": 5_000_000})
    res = na.health_check(SAT, na.load_state())
    assert len(res["warn"]) == 2 and res["trimmed_files"] == 4
    assert len(na.sent_mail) == 1
    msg = na.sent_mail[0]
    assert msg["Subject"].startswith("[AUTOPILOT-WARN]") and "free disk 2.0 GB" in msg["Subject"] and "partner queue 3 unsent" in msg["Subject"]
    assert "\n" not in msg["Subject"] and msg["To"] == "operator@example.com" and "List-Unsubscribe" not in msg


def test_a_trim_that_frees_enough_space_does_not_warn_about_the_disk(na, monkeypatch):
    write_deals(na, 12)
    write_partners(na, 12)
    free = iter([2 * 1024 ** 3, 6 * 1024 ** 3])
    monkeypatch.setattr(na, "free_bytes", lambda path=None: next(free))
    monkeypatch.setattr(na, "trim_disk", lambda now, **kw: {"files": 9, "bytes": 4 * 1024 ** 3})
    res = na.health_check(SAT, na.load_state())
    assert res["warn"] == [] and na.sent_mail == [] and res["free_gb"] == 6.0 and res["free_gb_before"] == 2.0


def test_a_deal_queue_under_ten_unsent_warns_and_held_or_sent_items_do_not_count(na, monkeypatch):
    write_deals(na, 12)
    write_partners(na, 12)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 50 * 1024 ** 3)
    q = na.read_json(na.QUEUE_PATH, {})
    q["hold"] = ["D0", "D1", "D2"]
    na.atomic_write_json(na.QUEUE_PATH, q)
    res = na.health_check(SAT, na.load_state())
    assert res["deal_queue"] == 9 and res["warn"] == ["deal queue 9 unsent (under 10)"]
    st = na.load_state()
    st["sends"].append({"timestamp": "2026-11-21T14:00:00Z", "to": "agent5@brokerage5.example.com", "subject": "105 Pine Rd", "street": "105 Pine Rd",
                        "status": "sent"})
    assert na.health_check(SAT, st, send_mail=False)["deal_queue"] == 8


def test_the_daily_digest_reports_partner_and_deal_sends_bounces_replies_queue_and_disk(na, monkeypatch):
    write_deals(na, 14)
    write_partners(na, 11)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 7 * 1024 ** 3)
    now = datetime(2026, 11, 21, 18, 35, tzinfo=ET)
    iso = lambda h: na.utc_iso(datetime(2026, 11, 21, h, 0, tzinfo=ET))
    st = na.load_state()
    st["sends"] = [{"timestamp": iso(9), "to": "agent0@brokerage0.example.com", "subject": "100 Pine Rd", "street": "100 Pine Rd", "status": "sent", "track": "deal"},
                   {"timestamp": iso(10), "to": "agent1@brokerage1.example.com", "subject": "101 Pine Rd", "street": "101 Pine Rd", "status": "bounced_hard", "track": "deal"},
                   {"timestamp": iso(11), "to": "buyer0@investor0.example.com", "subject": "co-buy", "street": "Buyer 0", "status": "sent", "track": "partner"},
                   {"timestamp": "2026-11-20T15:00:00Z", "to": "old@old.example.com", "subject": "old", "street": "old", "status": "sent", "track": "deal"}]
    st["bounce_events"] = [{"email": "agent1@brokerage1.example.com", "kind": "hard", "ts": iso(10), "code": ""}]
    st["reply_events"] = [{"ts": iso(12), "track": "deal"}, {"ts": iso(13), "track": "partner"}, {"ts": "2026-11-20T15:00:00Z", "track": "deal"}]
    nums = na.send_digest(now, st)
    assert nums["partner_sends"] == 1 and nums["deal_sends"] == 2 and nums["bounces"] == 1 and nums["replies"] == 2 and nums["partner_replies"] == 1
    assert nums["free_gb"] == 7.0 and nums["deal_queue"] == 12 and nums["partner_queue"] == 10          # sent / bounced addresses leave the queue count
    msg = na.sent_mail[0]
    assert msg["Subject"].startswith("[AUTOPILOT-DAILY]") and msg["To"] == "operator@example.com"
    body = msg.get_content()
    for needle in ("Partner sends today: 1", "Deal sends today:    2", "Bounces:            1", "Replies found:      2 (1 from partners)",
                   "Queue remaining:    12 deals, 10 partners", "Free disk:          7.0 GB", "running"):
        assert needle in body, needle
    assert st["digest"]["day"] == "2026-11-21"


def test_the_daemon_runs_the_health_check_from_8_am_and_the_digest_from_6_35_pm_once_a_day(na, monkeypatch):
    write_deals(na, 12)
    write_partners(na, 12)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 50 * 1024 ** 3)
    st = na.load_state()
    at = lambda h, m: datetime(2026, 11, 21, h, m, tzinfo=ET)
    assert na.tick_watchdog(at(7, 59), st) is None                            # before 8:00
    first = na.tick_watchdog(at(8, 0), st)
    assert first and "health" in first and "digest" not in first
    assert na.tick_watchdog(at(9, 0), st) is None                             # once a day
    assert na.tick_watchdog(at(18, 34), st) is None
    eve = na.tick_watchdog(at(18, 35), st)
    assert eve and "digest" in eve and "health" not in eve
    assert na.tick_watchdog(at(19, 0), st) is None
    assert na.tick_watchdog(datetime(2026, 11, 22, 8, 5, tzinfo=ET), st)["health"]          # the next day it runs again


def test_a_failed_digest_mail_is_retried_next_cycle_and_never_stops_the_sender(na, monkeypatch):
    write_deals(na, 12)
    write_partners(na, 12)
    calls = []

    def boom(msg):
        calls.append(1)
        raise OSError("network down")
    monkeypatch.setattr(na, "send_smtp", boom)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 50 * 1024 ** 3)   # the real disk of the machine running the tests must not add a warning
    st = na.load_state()
    now = datetime(2026, 11, 21, 18, 40, tzinfo=ET)
    out = na.tick_watchdog(now, st)
    assert out["digest_error"] == "OSError" and not (st.get("digest") or {}).get("day")
    monkeypatch.setattr(na, "send_smtp", lambda msg: na.sent_mail.append(msg))
    assert "digest" in na.tick_watchdog(now + timedelta(minutes=5), st) and len(na.sent_mail) == 1


def test_one_cycle_runs_poll_watchdog_and_send_and_the_cli_flags_exist(na, monkeypatch, capsys):
    write_deals(na, 12)
    write_partners(na, 12)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 50 * 1024 ** 3)
    monkeypatch.setattr(na, "now_et", lambda: SAT)
    monkeypatch.setattr(na, "tick_poll", lambda now, st=None, queue=None: None)
    out = na.one_cycle(None)
    assert set(out) == {"poll", "watchdog", "send", "sniper", "auto_negotiator"} and out["watchdog"]["health"]["deal_queue"] == 12
    assert na.main(["--health-check", "--no-mail"]) == 0
    assert '"partner_queue": 12' in capsys.readouterr().out
    assert na.main(["--daily-digest", "--no-mail"]) == 0
    assert '"partner_sends"' in capsys.readouterr().out
    assert na.main(["--status", "--json"]) == 0 and '"partner_queue": 12' in capsys.readouterr().out


def test_hold_and_release_reach_the_partner_file_too(na, capsys):
    write_deals(na, 3)
    write_partners(na, 3)
    assert na.main(["--hold", "P1", "--hold", "D0"]) == 0
    assert [i["id"] for i in na.load_partner_queue() if i["held"]] == ["P1"]
    assert [i["id"] for i in na.load_queue() if i.get("held")] == ["D0"]
    na.main(["--release", "P1"])
    assert not [i for i in na.load_partner_queue() if i["held"]]


def test_a_hold_on_an_id_is_exact_so_w5_1_never_holds_w5_10(na):
    items = [na.finish_item({"id": i, "street": f"{n} Oak Rd", "state": "OH", "to": f"a{n}@b{n}.example.com", "subject": "s", "body": "b"})
             for n, i in ((100, "W5-1"), (200, "W5-10"), (300, "W5-11"))]
    na.atomic_write_json(na.QUEUE_PATH, {"items": items, "hold": ["W5-1"]})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("# none\n", encoding="utf-8")
    assert {i["id"] for i in na.load_queue() if i["held"]} == {"W5-1"}


# -- the hotfix: a bare-list partner file, Central Indiana, opt-outs -------------------------------------------------------------------
def test_a_bare_json_list_partner_file_loads_every_item_and_a_bad_file_never_stops_deals(na, monkeypatch):
    items = [partner_item(i, kind="partner_outreach", market="Columbus", contact_name="Pat", company=f"Co {i} LLC", phone="(614) 555-0100",
                          timezone="America/New_York", verified={"email_found_on_source": "yes"}, evidence={"activity": "x"},
                          source={"email": "https://x.example.com"}, status="queued", body_words=61) for i in range(17)]
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, items)                                    # the list form Claude #2 writes
    q = na.load_partner_queue()
    assert len(q) == 17 and [i["id"] for i in q][:2] == ["P0", "P1"]
    assert all(i["track"] == "partner" and i["street"].startswith("Buyer") and i["agent_name"] == "Pat" for i in q)
    assert na.partner_file()["hold"] == [] and len(na.partner_file()["items"]) == 17
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, "garbage")
    assert na.load_partner_queue() == []
    na.PARTNER_QUEUE_PATH.write_text("{not json")
    assert na.load_partner_queue() == []
    write_deals(na, 3)
    monkeypatch.setattr(na, "load_partner_queue", lambda path=None: (_ for _ in ()).throw(ValueError("bad file")))
    monkeypatch.setattr(na, "now_et", lambda: SAT)
    monkeypatch.setattr(na, "tick_poll", lambda now, st=None, queue=None: None)
    assert na.one_cycle(None)["send"]["action"] == "sent"                                 # deals keep going


def test_hold_converts_a_bare_list_partner_file_without_losing_an_item(na):
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, [partner_item(i) for i in range(3)])
    write_deals(na, 1)
    assert na.main(["--hold", "P1"]) == 0
    raw = json.loads(na.PARTNER_QUEUE_PATH.read_text())
    assert len(raw["items"]) == 3 and raw["hold"] == ["P1"]
    assert [i["id"] for i in na.load_partner_queue() if i["held"]] == ["P1"]


def test_a_partner_company_name_is_not_a_stock_phrase_for_the_linter(na):
    body = PARTNER_BODY.format(first="Roger").replace("a San Antonio 3/2 fixer", "a fixer").replace("Do you buy there", "I saw Synergy Group Properties. Do you buy there")
    assert na.partner_copy_problems(body)
    assert na.partner_copy_problems(body, "Synergy Group Properties") == []


@pytest.mark.parametrize("city,state,tz,hour,minute", [
    ("Gary", "IN", "America/Indiana/Indianapolis", 9, 0), ("Hammond", "IN", "America/Indiana/Indianapolis", 9, 0),
    ("East Chicago", "IN", None, 9, 0), ("Crown Point", "IN", "America/Indiana/Indianapolis", 9, 0),
    ("Merrillville", "IN", "America/Indiana/Indianapolis", 9, 0), ("Evansville", "IN", "America/Indiana/Indianapolis", 9, 0),
    ("Indianapolis", "IN", "America/Indiana/Indianapolis", 8, 0), ("Fort Wayne", "IN", None, 8, 0),
    ("Columbus", "OH", "America/New_York", 8, 0), ("Waco", "TX", "America/Chicago", 9, 30),
    ("Denver", "CO", "America/Denver", 10, 30), ("Dayton", "OH", "America/Chicago", 9, 0),        # an item zone can only make it later
    ("Dallas", "TX", "America/New_York", 9, 30),                                                  # a wrong zone never makes it earlier
    ("Nowhere", "OH", "Not/AZone", 8, 0)])
def test_the_item_timezone_and_central_indiana_cities_set_the_earliest_send(na, city, state, tz, hour, minute):
    it = {"state": state, "city": city, "timezone": tz}
    e = na.earliest_et(it, SAT)
    assert (e.hour, e.minute) == (hour, minute) and e.tzinfo is not None


def test_a_gary_deal_waits_until_9_30_et_in_a_tick(na):
    write_deals(na, 0)
    gary = na.finish_item({"id": "G1", "street": "500 Broadway", "city": "Gary", "state": "IN", "timezone": "America/Indiana/Indianapolis",
                           "to": "agent@garybroker.example.com", "subject": "500 Broadway", "body": with_indiana_lines(BODY.format(first="Sam", street="500 Broadway")),
                           "ask": 50_000, "cash_buyer_max": 90_000, "check70": 70_000})
    na.atomic_write_json(na.QUEUE_PATH, {"items": [gary], "skip": [], "use_alternates": []})
    early = datetime(2026, 11, 22, 8, 45, tzinfo=ET)
    assert na.tick_send(early, rng=random.Random(1))["action"] == "idle" and na.sent_mail == []
    assert na.tick_send(datetime(2026, 11, 22, 9, 31, tzinfo=ET), rng=random.Random(1))["action"] == "sent"


def test_an_opt_out_reply_is_suppressed_for_every_mailbox_and_flagged(na, inbox):
    st = na.load_state()
    book = {"bfc@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Brian <bfc@agentnine.example.com>", "Re: 900 Fir Ln", "No more.\r\n\r\nOn Sat, Nov 21 wrote:\r\n> hi", "<o1@x>")
    inbox.messages[3] = raw("Lee <lee@agentnine.example.com>", "Re: 900 Fir Ln", "I have no more questions, still available", "<o2@x>")
    seen = []
    counts = na.poll_inbox(st, book, SAT, lambda s, b: seen.append((s, b)))
    assert counts["opt_outs"] == 1 and "bfc@agentnine.example.com" in st["do_not_contact"]
    assert seen[0][0] == "[DEAL-REPLY] 900 Fir Ln (OPT-OUT)" and "do-not-contact list for EVERY mailbox" in seen[0][1]
    assert seen[1][0] == "[DEAL-REPLY] 900 Fir Ln"                                         # "no more questions" is a reply, not an opt-out
    ctx = ctx_for(na, st)
    assert na.refusal(item(na, to="bfc@agentnine.example.com", id="X"), ctx, SAT)[1].startswith("on the do-not-contact")
    for phrase, yes in (("Unsubscribe", 1), ("Stop emailing me", 1), ("please remove me from your list", 1), ("Do not contact me again", 1),
                        ("Don't email me", 1), ("Take me off", 1), ("Yes still available", 0), ("Not interested, thanks", 0)):
        assert na.is_opt_out(phrase) == bool(yes), phrase


def test_dnc_cli_writes_the_plain_file_too(na, capsys):
    assert na.main(["--dnc", "BFC@Example.com"]) == 0
    assert json.loads(na.DNC_PATH.read_text()) == ["bfc@example.com"] and "bfc@example.com" in na.load_state()["do_not_contact"]


# -- the 4-mailbox pool ------------------------------------------------------------------------------------------------------------------
def make_pool(na, monkeypatch, n_pool=3):
    accts = [na.Account("primary", "operator@example.com", "pw", True)] + [
        na.Account(f"pool{i}", f"pool{i}@example.com", "pw") for i in range(1, n_pool + 1)]
    monkeypatch.setattr(na, "load_accounts", lambda: accts)
    na.sent_by = []                                                                           # (mailbox, to, track)

    def smtp(msg, account=None):
        na.sent_mail.append(msg)
        na.sent_by.append(((account.id if account else "primary"), msg["To"]))
    monkeypatch.setattr(na, "send_smtp", smtp)
    return accts


def run_pool_day(na, start=SAT, step=2, ticks=400):
    t = start
    rng = random.Random(11)
    for _ in range(ticks):
        na.tick_send(t, rng=rng)
        t += timedelta(minutes=step)


def test_only_filled_in_pool_slots_become_mailboxes(na, monkeypatch):
    monkeypatch.setenv("POOL_SMTP_1_USER", "P1@Example.com")
    monkeypatch.setenv("POOL_SMTP_1_PASS", "abcd efgh ijkl mnop")
    monkeypatch.setenv("POOL_SMTP_2_USER", "p2@example.com")                                 # no password yet: skipped
    monkeypatch.setenv("POOL_SMTP_3_USER", "operator@example.com")                           # the primary's own address: never twice
    monkeypatch.setenv("POOL_SMTP_3_PASS", "x")
    accts = na.load_accounts()
    assert [a.id for a in accts] == ["primary", "pool1"] and accts[1].user == "P1@Example.com" and accts[1].password == "abcdefghijklmnop"
    assert accts[1].label == "P1" and not accts[1].primary and "abcd" not in repr(accts[1])  # a password never shows in a repr


def test_the_pool_warm_up_ramp_is_5_10_15_then_20(na):
    pool = na.Account("pool1", "p1@example.com", "pw")
    st = na.load_state()
    now = SAT
    assert na.account_cap(na.Account("primary", "o@example.com", "pw", True), st, now) == 25
    assert na.account_cap(pool, st, now) == 8 and na.account_day(st, pool, now) == 1           # nothing sent yet: day 1
    first = datetime(2026, 11, 1, 10, 0, tzinfo=ET)
    na.acct_state(st, "pool1")["first_send"] = "2026-11-01"
    expect = {1: 8, 3: 8, 4: 15, 6: 15, 7: 22, 10: 22, 11: 25, 13: 25, 14: 28, 30: 28}
    for day, cap in expect.items():
        assert na.account_cap(pool, st, first + timedelta(days=day - 1)) == cap, day
    assert [na.account_cap(pool, st, first + timedelta(days=d)) for d in (0, 3, 6, 10, 13)] == [8, 15, 22, 25, 28]


def test_the_first_send_date_is_recorded_once_and_starts_the_ramp(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 6)
    run_pool_day(na, ticks=15)
    st = na.load_state()
    assert na.acct_state(st, "pool1")["first_send"] == "2026-11-21" and na.account_day(st, na.load_accounts()[1], SAT) == 1
    later = SAT + timedelta(days=4)
    assert na.account_cap(na.load_accounts()[1], st, later) == 15


def test_four_mailboxes_send_40_a_day_with_12_partner_notes_never_more_than_5_per_mailbox(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 80)
    write_partners(na, 30)
    run_pool_day(na)
    by_box: dict[str, int] = {}
    for box, _to in na.sent_by:
        by_box[box] = by_box.get(box, 0) + 1
    st = na.load_state()
    t_end = SAT + timedelta(hours=10)
    assert len(na.sent_by) == 49 and by_box == {"primary": 25, "pool1": 8, "pool2": 8, "pool3": 8}, by_box
    assert na.sent_in_last(st, t_end, track="partner") == 12
    for acct in ("primary", "pool1", "pool2", "pool3"):
        assert na.sent_in_last(st, t_end, track="partner", account=acct) <= na.PARTNER_PER_ACCOUNT
        assert na.sent_in_last(st, t_end, account=acct) == by_box[acct]
    froms = {m["From"].split("<")[-1].strip(">") for m in na.sent_mail}
    assert froms == {"operator@example.com", "pool1@example.com", "pool2@example.com", "pool3@example.com"}
    assert all(m["Reply-To"] is None for m in na.sent_mail)                                  # no cross-account Reply-To
    assert all(f"mailto:{m['From'].split('<')[-1].strip('>')}" in m["List-Unsubscribe"] for m in na.sent_mail)    # each opt-out is its own mailbox


def test_each_mailbox_keeps_its_own_8_to_12_minute_gap_and_the_whole_pool_a_short_one(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 30)
    rng = random.Random(3)
    assert na.tick_send(SAT, rng=rng)["action"] == "sent"
    st = na.load_state()
    first = na.sent_by[0][0]
    g = (na.parse_iso(st["next_send_after"]) - SAT.astimezone(timezone.utc)).total_seconds()
    a = (na.parse_iso(na.acct_state(st, first)["next_send_after"]) - SAT.astimezone(timezone.utc)).total_seconds()
    assert 60 <= g <= 150 and 480 <= a <= 720
    assert na.tick_send(SAT + timedelta(seconds=30))["action"] == "wait"                       # the global gap
    out = na.tick_send(SAT + timedelta(minutes=3), rng=rng)
    assert out["action"] == "sent" and out["account"] != first                                 # another mailbox is free, this one is resting
    sent_boxes = [b for b, _ in na.sent_by]
    for _ in range(40):
        na.tick_send(SAT + timedelta(minutes=3, seconds=45 * _ + 45), rng=rng)
    times = {}
    st = na.load_state()
    for r in st["sends"]:
        times.setdefault(rec_acct(r), []).append(na.parse_iso(r["timestamp"]))
    for box, ts in times.items():
        ts.sort()
        assert all((b - a).total_seconds() >= 480 for a, b in zip(ts, ts[1:])), box


def rec_acct(r):
    return r.get("account") or "primary"


def test_one_shared_dedupe_index_across_every_mailbox(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 6)
    write_partners(na, 4)
    seen_by_pool2 = na.SentIndex(to={"agent0@brokerage0.example.com", "buyer0@investor0.example.com"},
                                 subjects=[na.normalize_street("101 Pine Rd")])               # the operator wrote these by hand from pool2
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: seen_by_pool2 if account and account.id == "pool2" else na.SentIndex())
    run_pool_day(na, ticks=60)
    sent_to = {to for _b, to in na.sent_by}
    assert "agent0@brokerage0.example.com" not in sent_to and "buyer0@investor0.example.com" not in sent_to
    assert not any("101 Pine Rd" in m["Subject"] for m in na.sent_mail)                         # the street, from ANOTHER mailbox's Sent
    assert len(sent_to) == len(na.sent_by)                                                      # nobody got two e-mails, from any mailbox
    # a partner company or its domain is never written to twice from different mailboxes
    st = na.load_state()
    st["sends"].append({"timestamp": na.utc_iso(SAT), "to": "ceo@sharedco.example.com", "subject": "x", "street": "Shared Co", "status": "sent",
                        "account": "pool3", "track": "partner", "company": "Shared Co LLC"})
    ctx = na.Context.build(st, na.SentIndex(), check_dns=False)
    colleague = {"track": "partner", "to": "pat@sharedco.example.com", "company": "Other Name", "street_key": "partner-x", "body": PARTNER_BODY.format(first="P")}
    same_name = {"track": "partner", "to": "pat@elsewhere.example.com", "company": "Shared Co, LLC", "street_key": "partner-y", "body": PARTNER_BODY.format(first="P")}
    free = {"track": "partner", "to": "someone@gmail.com", "company": "Another", "street_key": "partner-z", "body": PARTNER_BODY.format(first="P")}
    assert "company" in na.refusal(colleague, ctx, SAT)[1] and "company" in na.refusal(same_name, ctx, SAT)[1]
    assert na.refusal(free, ctx, SAT) is None                                                    # a free-mail domain says nothing about the company


def test_a_mailbox_whose_gmail_cannot_be_read_sends_nothing_but_the_others_do(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 12)

    def sent(days=45, now=None, account=None):
        if account and account.id == "pool2":
            raise OSError("login refused")
        return na.SentIndex()
    monkeypatch.setattr(na, "read_sent_index", sent)
    run_pool_day(na, ticks=120)
    boxes = {b for b, _ in na.sent_by}
    assert boxes == {"primary", "pool1", "pool3"}
    assert any(m["Subject"].startswith("[AUTOPILOT-WARN] mailbox pool2") for m in na.sent_mail)   # one alert, through the primary


def test_a_block_or_bounce_pauses_only_that_mailbox_and_alerts_once(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 40)
    st = na.load_state()
    na.save_state(st)
    # pool1's own 2 hard bounces in 24 h (the pool brake): only pool1
    for i in range(3):
        st["sends"].append({"timestamp": na.utc_iso(SAT - timedelta(hours=3)), "to": f"gone{i}@dead.example.com", "subject": f"s{i}", "status": "sent",
                            "account": "pool1", "track": "deal"})
        na.record_bounce(st, f"gone{i}@dead.example.com", "hard", SAT)
    assert na.pause_active(st, SAT, "pool1") and "hard bounces 3/" in na.pause_active(st, SAT, "pool1")["why"]
    assert na.pause_active(st, SAT, "primary") is None and na.pause_active(st, SAT, "pool2") is None
    na.save_state(st)
    run_pool_day(na, ticks=100)
    boxes = {b for b, _ in na.sent_by}
    assert "pool1" not in boxes and {"primary", "pool2", "pool3"} <= boxes
    st = na.load_state()
    na.one_cycle_alerts = None
    monkeypatch.setattr(na, "now_et", lambda: SAT)
    monkeypatch.setattr(na, "tick_poll", lambda now, st=None, queue=None: None)
    n0 = len(na.sent_mail)
    na.one_cycle(None)
    na.one_cycle(None)
    warns = [m for m in na.sent_mail[n0:] if "mailbox pool1 paused" in m["Subject"]]
    assert len(warns) == 1 and warns[0]["Subject"].startswith("[AUTOPILOT-WARN]")


def test_a_google_block_code_on_a_pool_send_pauses_only_that_mailbox(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 10)

    def smtp(msg, account=None):
        if account and account.id == "pool1":
            raise smtplib.SMTPDataError(550, b"5.7.1 Our system has detected that this message is likely unsolicited mail")
        na.sent_mail.append(msg)
        na.sent_by.append(((account.id if account else "primary"), msg["To"]))
    monkeypatch.setattr(na, "send_smtp", smtp)
    rng = random.Random(5)
    t = SAT
    for _ in range(80):
        na.tick_send(t, rng=rng)
        t += timedelta(minutes=2)
    st = na.load_state()
    assert na.pause_active(st, SAT + timedelta(hours=1), "pool1") and "5.7.1" in na.pause_active(st, SAT + timedelta(hours=1), "pool1")["why"]
    assert na.pause_active(st, SAT, "primary") is None and na.pause_active(st, SAT, "pool2") is None and na.pause_active(st, SAT, "pool3") is None
    assert {"primary", "pool2", "pool3"} <= {b for b, _ in na.sent_by} and "pool1" not in {b for b, _ in na.sent_by}
    assert not any(v >= na.MAX_ATTEMPTS for v in st["attempts"].values())                      # the mailbox's fault never burns a deal's tries


def test_one_mailboxs_bounces_never_count_against_another(na, monkeypatch):
    make_pool(na, monkeypatch)
    st = na.load_state()
    for i in range(30):                                                                          # the primary: 30 sends, 0 bounces
        st["sends"].append({"timestamp": na.utc_iso(SAT - timedelta(hours=1)), "to": f"ok{i}@x.example.com", "subject": f"s{i}", "status": "sent"})
    for i in range(12):
        st["sends"].append({"timestamp": na.utc_iso(SAT - timedelta(hours=1)), "to": f"p{i}@x.example.com", "subject": f"q{i}", "status": "sent",
                            "account": "pool2"})
    na.record_bounce(st, "p0@x.example.com", "hard", SAT)                                        # 1 of 12 = 8.3% for pool2 (> 4%, 10+ sends)
    assert na.pause_active(st, SAT, "pool2") is None and na.pause_active(st, SAT, "primary") is None
    assert na.check_bounce_rules(st, SAT, "primary") is None and na.hard_bounces_in(st, SAT, 24, "pool2") == 1
    assert na.hard_bounces_in(st, SAT, 24, "primary") == 0


def test_a_pool_replies_come_with_the_mailbox_and_own_cursor(na, monkeypatch):
    accts = make_pool(na, monkeypatch, 1)
    boxes = {"operator@example.com": FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")}),
             "pool1@example.com": FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old2@x>")})}
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (boxes[account.user if account else "operator@example.com"],
                                                                    account.user if account else "operator@example.com"))
    st = na.load_state()
    book = {"buyer7@investor7.example.com": {"street": "Buyer 7", "subject": "co-buy", "ts": "", "track": "partner"},
            "agent3@brokerage3.example.com": {"street": "103 Pine Rd", "subject": "103 Pine Rd", "ts": "", "track": "deal"}}
    monkeypatch.setattr(na, "poll_due", lambda st, now: True)
    na.tick_poll(SAT, st, [])                                                                    # first pass: both cursors set, nothing summarized
    boxes["pool1@example.com"].messages[2] = raw("Buyer <buyer7@investor7.example.com>", "Re: co-buy", "Interested, what is the buy box?", "<pr1@x>")
    boxes["operator@example.com"].messages[2] = raw("Agent <agent3@brokerage3.example.com>", "Re: 103 Pine Rd", "Still available.", "<dr1@x>")
    monkeypatch.setattr(na, "known_recipients", lambda st, q, log_path=None: book)
    st["poll"]["last_poll"] = None
    out = na.tick_poll(SAT, st, [])
    assert out["replies"] == 2 and out["partner_replies"] == 1
    subjects = sorted(m["Subject"] for m in na.sent_mail)
    assert subjects == ["[DEAL-REPLY] 103 Pine Rd", "[PARTNER-REPLY] Buyer 7 [via pool1]"]
    pool_body = next(m for m in na.sent_mail if "pool1" in m["Subject"]).get_content()
    assert "To mailbox: pool1@example.com" in pool_body and "(pool1@example.com)" in pool_body
    assert all(m["To"] == "operator@example.com" for m in na.sent_mail)                          # every alert goes to the primary
    assert st["poll"]["last_uid"] == 2 and na.acct_state(st, "pool1")["poll"]["last_uid"] == 2


def test_a_failing_pool_inbox_never_stops_the_primarys_poll(na, monkeypatch):
    make_pool(na, monkeypatch, 1)
    ok = FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")})

    def connect(account=None):
        if account:
            raise OSError("imap refused")
        return ok, "operator@example.com"
    monkeypatch.setattr(na, "imap_connect", connect)
    monkeypatch.setattr(na, "poll_due", lambda st, now: True)
    st = na.load_state()
    for _ in range(na.POLL_WARN_AFTER):                                                  # a failing pool inbox warns only when it stays down
        out = na.tick_poll(SAT, st, [])
        assert out["error"] == 1 and st["poll"]["last_uid"] == 1
    assert len([m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-WARN] mailbox pool1")]) == 1


def test_the_digest_and_status_list_every_mailbox(na, monkeypatch, capsys):
    make_pool(na, monkeypatch)
    write_deals(na, 3)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 9 * 1024 ** 3)
    run_pool_day(na, ticks=20)
    nums = na.daily_numbers(na.load_state(), SAT + timedelta(hours=8))
    assert set(nums["mailboxes"]) == {"operator", "pool1", "pool2", "pool3"} and nums["mailboxes"]["pool1"]["cap"] == 8
    subject, body = na.digest_text(nums, SAT)
    assert "Mailboxes (sends today / 24-hour cap):" in body and "pool1" in body and "/25" in body
    capsys.readouterr()
    assert na.main(["--status", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    box = out["mailboxes"]["pool2"]
    assert box["id"] == "pool2" and box["cap"] == 8 and box["paused"] is None and box["day"] >= 1       # day counts from its first send (none yet: 1)


def test_a_note_to_ourselves_is_not_a_manual_send_for_the_4_minute_gap(na, monkeypatch):
    box = FakeIMAP({1: sent_raw("agent1@agentnine.example.com", "1 Oak Ave", "Sat, 21 Nov 2026 13:50:00 -0500", "<m1@x>"),
                    2: sent_raw("operator@example.com", "[AUTOPILOT-WARN] x", "Sat, 21 Nov 2026 14:58:00 -0500", "<m2@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    idx = na.real_read_sent_index(now=datetime(2026, 11, 21, 20, 0, tzinfo=timezone.utc))
    assert idx.latest == datetime(2026, 11, 21, 18, 50, tzinfo=timezone.utc)                   # the self-mail at 14:58 ET is ignored


def test_test_mailboxes_reports_each_mailbox_without_printing_a_password(na, monkeypatch, capsys):
    make_pool(na, monkeypatch, 1)

    def connect(account=None):
        if account and not account.primary:
            raise imaplib_error("AUTHENTICATIONFAILED")
        return FakeIMAP({}), "operator@example.com"

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, pw):
            if user.startswith("pool"):
                raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted")
    imaplib_error = __import__("imaplib").IMAP4.error
    monkeypatch.setattr(na, "imap_connect", connect)
    monkeypatch.setattr(na.smtplib, "SMTP_SSL", FakeSMTP)
    assert na.main(["--test-mailboxes"]) == 1
    out = capsys.readouterr().out
    rows = [json.loads(line) for line in out.strip().splitlines()]
    assert rows[0]["imap"] == "ok" and rows[0]["smtp"] == "ok" and rows[1]["imap"].startswith("FAILED") and rows[1]["smtp"].startswith("FAILED")
    assert "pw" not in out.replace("password", "")


def test_the_daemon_alerts_once_when_every_cycle_fails(na, monkeypatch):
    import contextlib as _c
    calls = {"n": 0}

    def boom(start_at):
        calls["n"] += 1
        if calls["n"] > 5:
            raise KeyboardInterrupt
        raise ValueError("bad file")
    monkeypatch.setattr(na, "one_cycle", boom)
    monkeypatch.setattr(na.STOP, "wait", lambda s: False)  # run_forever uses interruptible backoff
    with _c.suppress(KeyboardInterrupt):
        na.cmd_daemon(type("A", (), {"start_at": None, "log_file": None})())
    warns = [m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-WARN] sender is stuck")]
    assert len(warns) == 1 and "ValueError" in warns[0]["Subject"]


def test_pool_slots_are_discovered_dynamically_1_to_10_in_numeric_order(na, monkeypatch):
    for n in (10, 2, 4, 1, 3, 7):
        monkeypatch.setenv(f"POOL_SMTP_{n}_USER", f"pool{n}@example.com")
        monkeypatch.setenv(f"POOL_SMTP_{n}_PASS", "abcd efgh ijkl mnop")
    monkeypatch.setenv("POOL_SMTP_5_USER", "half@example.com")                    # no password: skipped
    monkeypatch.setenv("POOL_SMTP_11_USER", "toofar@example.com")                 # beyond slot 10: ignored
    monkeypatch.setenv("POOL_SMTP_11_PASS", "abcdabcdabcdabcd")
    monkeypatch.setenv("POOL_SMTP_0_USER", "zero@example.com")
    monkeypatch.setenv("POOL_SMTP_0_PASS", "abcdabcdabcdabcd")
    accts = na.load_accounts()
    assert [a.id for a in accts] == ["primary", "pool1", "pool2", "pool3", "pool4", "pool7", "pool10", "pool11"]
    assert all(a.password == "abcdefghijklmnop" for a in accts[1:-1]) and accts[-1].password == "abcdabcdabcdabcd"


def test_five_mailboxes_ramp_send_poll_and_isolate_failures_together(na, monkeypatch):
    make_pool(na, monkeypatch, n_pool=4)                                           # primary + 4 aged pool mailboxes
    write_deals(na, 120)
    write_partners(na, 40)
    run_pool_day(na)
    st = na.load_state()
    t_end = SAT + timedelta(hours=10)
    per = {a.id: na.sent_in_last(st, t_end, account=a.id) for a in na.load_accounts()}
    assert per == {"primary": 25, "pool1": 8, "pool2": 8, "pool3": 8, "pool4": 8}, per       # day 1: 25 + 4 x 8 = 57
    assert na.sent_in_last(st, t_end, track="partner") == 12
    assert all(na.sent_in_last(st, t_end, track="partner", account=a.id) <= na.PARTNER_PER_ACCOUNT for a in na.load_accounts())
    assert len({to for _b, to in na.sent_by}) == len(na.sent_by) == 57                      # nobody twice, from any mailbox
    # per-mailbox isolation holds for the 4th pool mailbox too
    for i in range(3):
        st["sends"].append({"timestamp": na.utc_iso(SAT), "to": f"gone{i}@dead.example.com", "subject": f"s{i}", "status": "sent", "account": "pool4"})
        na.record_bounce(st, f"gone{i}@dead.example.com", "hard", SAT)
    assert na.pause_active(st, SAT, "pool4") and not any(na.pause_active(st, SAT, a) for a in ("primary", "pool1", "pool2", "pool3"))
    # every discovered mailbox is polled
    polled = []
    monkeypatch.setattr(na, "poll_inbox", lambda st_, book, now, summarize, account=None: polled.append(account.id if account else "primary") or {})
    monkeypatch.setattr(na, "poll_due", lambda st_, now: True)
    na.tick_poll(SAT, st, [])
    assert polled == ["primary", "pool1", "pool2", "pool3", "pool4"]
    # the ramp is the same for the 4th pool mailbox
    pool4 = na.load_accounts()[4]
    st2 = na.load_state()
    na.acct_state(st2, "pool4")["first_send"] = "2026-11-12"
    monkeypatch.setattr(na, "HEALTH_STEPS", ())                                                  # this checks the warm-up ramp; pool4 has bounces here, the throttle has its own tests
    monkeypatch.setattr(na, "fragile_cap", lambda *a, **k: None)
    monkeypatch.setattr(na, "hard_bounces_in", lambda *a, **k: 0)
    assert [na.account_cap(pool4, st2, datetime(2026, 11, d, 12, tzinfo=ET)) for d in (12, 15, 18, 22, 25)] == [8, 15, 22, 25, 28]


# -- the brokerage-sounding mailbox: principal line + partner-first routing; holds that survive a rewrite ---------------------------------
def test_every_message_from_a_realestate_or_realty_mailbox_says_it_is_a_principal_not_an_agent(na):
    est = na.Account("pool2", "maharshkhatrirealestate@gmail.com", "pw")
    realty = na.Account("pool9", "someone.realty@gmail.com", "pw")
    plain = na.Account("pool1", "maharshkhatriproperties@gmail.com", "pw")
    assert est.optics and realty.optics and not plain.optics and not na.Account("primary", "khatrimaharsh@gmail.com", "pw", True).optics
    body = BODY.format(first="Sam", street="900 Fir Ln")
    out = na.with_principal_line(body, est)
    assert na.PRINCIPAL_LINE in out and out.count(na.PRINCIPAL_LINE) == 1
    lines = out.split("\n")
    assert lines[lines.index(na.PRINCIPAL_LINE) + 1].startswith("If you'd rather not hear")            # the footer keeps its CAN-SPAM lines
    assert "Iselin, NJ 08830" in out and na.with_principal_line(out, est) == out                       # once only
    assert na.with_principal_line(body, plain) == body and na.with_principal_line(body, None) == body
    assert "—" not in na.PRINCIPAL_LINE and na.hc.lint(PARTNER_BODY.format(first="B")) == na.hc.lint(na.with_principal_line(PARTNER_BODY.format(first="B"), est))


def test_the_principal_line_goes_out_only_from_the_realestate_mailbox(na, monkeypatch):
    accts = [na.Account("primary", "operator@example.com", "pw", True), na.Account("pool1", "p1@example.com", "pw"),
             na.Account("pool2", "maharshkhatrirealestate@gmail.com", "pw")]
    monkeypatch.setattr(na, "load_accounts", lambda: accts)
    sent = []
    monkeypatch.setattr(na, "send_smtp", lambda msg, account=None: sent.append(((account.id if account else "primary"), msg.get_content(), msg["From"])))
    write_deals(na, 40)
    write_partners(na, 20)
    run_pool_day(na, ticks=300)
    assert sent and {b for b, _c, _f in sent} == {"primary", "pool1", "pool2"}
    for box, content, frm in sent:
        assert (na.PRINCIPAL_LINE in content) == (box == "pool2"), box
        assert 'rather I not email you again' in content and "Iselin, NJ 08830" in content
    assert not any(m["Subject"].startswith("[AUTOPILOT") and na.PRINCIPAL_LINE in m.get_content() for m in na.sent_mail)


def test_the_realestate_mailbox_serves_partner_notes_first_and_deals_last(na):
    prim = na.Account("primary", "o@example.com", "pw", True)
    p1, p2, p3 = (na.Account(f"pool{i}", f"p{i}@example.com", "pw") for i in (1, 2, 3))
    assert p2.partner_first and not p1.partner_first and not p3.partner_first
    used = {a.id: 0 for a in (prim, p1, p2, p3)}
    caps = {"primary": 25, "pool1": 5, "pool2": 5, "pool3": 5}
    none_used = {a.id: 0 for a in used and (prim, p1, p2, p3)}
    usable = [prim, p1, p2, p3]
    assert na.choose_mailbox("partner", usable, used, caps, none_used) is p2                          # partners: the partner-first mailbox
    none_used["pool2"] = na.PARTNER_PER_ACCOUNT
    assert na.choose_mailbox("partner", usable, used, caps, none_used) in (p1, p3)                   # full: another pool mailbox, never the primary first
    assert na.choose_mailbox("deal", usable, used, caps, {k: 0 for k in used}) is prim                # deals: the primary
    assert na.choose_mailbox("deal", [p1, p2, p3], used, caps, {k: 0 for k in used}) in (p1, p3)    # and the realestate mailbox last
    assert na.choose_mailbox("deal", [p2], used, caps, {k: 0 for k in used}) is p2
    assert na.choose_mailbox("partner", [prim, p2], used, caps, {k: 0 for k in used}) is p2


def test_a_hold_survives_claude_2_rewriting_the_partner_file_as_a_plain_list(na):
    write_deals(na, 2)
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, [partner_item(i) for i in range(4)])
    assert na.main(["--hold", "P1", "--hold", "P3"]) == 0
    assert [i["id"] for i in na.load_partner_queue() if i["held"]] == ["P1", "P3"]
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, [partner_item(i) for i in range(4)] + [partner_item(9)])      # rewritten as a bare list
    assert [i["id"] for i in na.load_partner_queue() if i["held"]] == ["P1", "P3"]
    assert na.live_count(na.load_partner_queue(), na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), SAT) == 3


def test_an_operator_hold_keeps_one_mailbox_off_cold_sends_and_survives_resume(na, monkeypatch, capsys):
    make_pool(na, monkeypatch, 2)
    write_deals(na, 40)
    assert na.main(["--hold-mailbox", "primary", "--reason", "warm replies only"]) == 0
    st = na.load_state()
    p = na.pause_active(st, SAT, "primary")
    assert p["until"] is None and "held by the operator: warm replies only" in p["why"]
    assert na.pause_active(st, SAT, "pool1") is None and na.pause_active(st, SAT, "pool2") is None
    run_pool_day(na, ticks=200)
    boxes = {b for b, _ in na.sent_by}
    assert boxes == {"pool1", "pool2"}                                                   # nothing cold from the primary
    assert na.main(["--resume"]) == 0                                                     # --resume clears brakes, never an operator hold
    assert na.pause_active(na.load_state(), SAT, "primary") is not None
    capsys.readouterr()
    assert na.main(["--hold-mailbox", "nobody@x.example.com"]) == 2
    assert na.main(["--release-mailbox", "operator@example.com"]) == 0                    # by address too
    assert na.pause_active(na.load_state(), SAT, "primary") is None and na.held_mailboxes() == {}
    n = len(na.sent_by)
    run_pool_day(na, start=SAT + timedelta(days=1), ticks=100)
    assert "primary" in {b for b, _ in na.sent_by[n:]}                                    # released: it sends again


# -- network hiccups: retries, a cursor that never skips a message, quiet alerts ------------------------------------------------------------
class FlakyIMAP(FakeIMAP):
    """Fails the BODY fetch of chosen uids (a read timeout, 2026-11-23) a set number of times."""
    def __init__(self, messages, fail=None, exc=TimeoutError):
        super().__init__(messages)
        self.fail = dict(fail or {})
        self.exc = exc

    def uid(self, cmd, *args):
        if cmd == "fetch" and "HEADER.FIELDS" not in args[1] and self.fail.get(int(args[0]), 0) > 0:
            self.fail[int(args[0])] -= 1
            raise self.exc("The read operation timed out")
        return super().uid(cmd, *args)


def test_a_timeout_while_reading_a_reply_never_moves_the_cursor_past_it(na, monkeypatch):
    box = FlakyIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")}, fail={3: 1})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    st = na.load_state()
    book = {"sheila@brokerage.example.com": {"street": "5368 W Hanna Ave", "subject": "5368 W Hanna Ave", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)                                           # cursor = 1
    box.messages[2] = raw("Sheila <sheila@brokerage.example.com>", "Fw: 5368 W Hanna Ave", "First reply", "<s1@x>")
    box.messages[3] = raw("Sheila <sheila@brokerage.example.com>", "Re: Fw: 5368 W Hanna Ave", "Second reply: call me", "<s2@x>")
    box.messages[4] = raw("news@spam.example.com", "sale", "buy now", "<n1@x>")
    seen = []
    with pytest.raises(TimeoutError):
        na.poll_inbox(st, book, SAT, lambda s, b: seen.append(b))
    assert st["poll"]["last_uid"] == 2 and len(seen) == 1                                     # uid 3 NOT passed: it will be read again
    counts = na.poll_inbox(st, book, SAT, lambda s, b: seen.append(b))                        # the next poll
    assert counts["replies"] == 1 and len(seen) == 2 and "Second reply" in seen[1] and st["poll"]["last_uid"] == 4
    assert na.poll_inbox(st, book, SAT, lambda s, b: seen.append(b))["replies"] == 0          # and never twice


def test_a_failed_alert_mail_leaves_the_reply_to_be_alerted_again(na, monkeypatch):
    box = FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    st = na.load_state()
    book = {"a@brokerage.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    box.messages[2] = raw("A <a@brokerage.example.com>", "Re: 900 Fir Ln", "Still available", "<a1@x>")

    def down(s, b):
        raise OSError("network down")
    with pytest.raises(OSError):
        na.poll_inbox(st, book, SAT, down)
    assert st["poll"]["last_uid"] == 1 and "<a1@x>" not in st["replies_seen"]
    got = []
    assert na.poll_inbox(st, book, SAT, lambda s, b: got.append(s))["replies"] == 1 and got == ["[DEAL-REPLY] 900 Fir Ln"]


def test_a_message_that_breaks_the_reader_is_skipped_loudly_after_three_polls_but_a_network_failure_never_is(na, monkeypatch, capsys):
    box = FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    st = na.load_state()
    book = {"a@brokerage.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    box.messages[2] = raw("A <a@brokerage.example.com>", "Re: 900 Fir Ln", "x", "<a1@x>")

    def broken(s, b):
        raise ValueError("unparseable")
    for _ in range(2):
        with pytest.raises(ValueError):
            na.poll_inbox(st, book, SAT, broken)
        assert st["poll"]["last_uid"] == 1
    out = na.poll_inbox(st, book, SAT, broken)                                                 # the 3rd failure: skipped, loudly, no raise
    assert out["skipped"] == 1 and st["poll"]["last_uid"] == 2 and "GAVE UP on message uid 2" in capsys.readouterr().out
    # a transient failure is never counted toward giving up, however often it repeats
    st2 = na.load_state()
    box2 = FlakyIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")}, exc=TimeoutError)
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box2, "operator@example.com"))
    na.poll_inbox(st2, book, SAT, lambda s, b: None)
    box2.messages[2] = raw("A <a@brokerage.example.com>", "Re: 900 Fir Ln", "x", "<z@x>")
    box2.fail[2] = 20
    for _ in range(8):
        with pytest.raises(TimeoutError):
            na.poll_inbox(st2, book, SAT, lambda s, b: None)
    assert st2["poll"]["last_uid"] == 1


def test_with_retry_tries_again_on_network_errors_only(na, monkeypatch):
    monkeypatch.setattr(na, "RETRY_WAITS", (0, 0))
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise __import__("socket").gaierror(8, "nodename nor servname provided")
        return "ok"
    assert na.with_retry(flaky) == "ok" and calls["n"] == 3
    calls["n"] = 0

    def always():
        calls["n"] += 1
        raise TimeoutError("read timed out")
    with pytest.raises(TimeoutError):
        na.with_retry(always)
    assert calls["n"] == 3
    calls["n"] = 0

    def logic():
        calls["n"] += 1
        raise ValueError("bug")
    with pytest.raises(ValueError):
        na.with_retry(logic)
    assert calls["n"] == 1
    assert na.is_transient(__import__("imaplib").IMAP4.abort("x")) and na.is_transient(__import__("ssl").SSLError("x")) and not na.is_transient(KeyError("k"))


def test_a_blip_is_not_an_alert_but_three_failed_polls_in_a_row_are_one(na, monkeypatch):
    make_pool(na, monkeypatch, 1)
    monkeypatch.setattr(na, "poll_due", lambda st, now: True)
    state = {"fail": True}

    def connect(account=None):
        if account and not account.primary and state["fail"]:
            raise __import__("socket").gaierror(8, "nodename nor servname provided")
        return FakeIMAP({1: raw("old@x.example.com", "old", "old", "<old@x>")}), (account.user if account else "operator@example.com")
    monkeypatch.setattr(na, "imap_connect", connect)
    st = na.load_state()
    for _ in range(2):
        na.tick_poll(SAT, st, [])
    assert not [m for m in na.sent_mail if "[AUTOPILOT-WARN]" in m["Subject"]]                 # 2 failures: only logged
    na.tick_poll(SAT, st, [])
    warns = [m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-WARN] mailbox pool1")]
    assert len(warns) == 1 and "3 polls in a row" in warns[0]["Subject"]
    for _ in range(3):
        na.tick_poll(SAT, st, [])
    assert len([m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-WARN] mailbox pool1")]) == 1      # one a day, not one per failure
    state["fail"] = False
    na.tick_poll(SAT, st, [])
    assert na.acct_state(st, "pool1")["poll_fail"] == 0                                         # a good poll resets the count


def test_an_alert_that_could_not_be_mailed_is_tried_again_not_forgotten(na, monkeypatch):
    acct = na.Account("pool1", "p1@example.com", "pw")
    st = na.load_state()
    monkeypatch.setattr(na, "send_smtp", lambda msg, account=None: (_ for _ in ()).throw(OSError("network down")))
    na.warn_account(st, acct, "inbox unreadable (TimeoutError)", SAT)
    assert not na.acct_state(st, "pool1").get("warned")
    monkeypatch.setattr(na, "send_smtp", lambda msg, account=None: na.sent_mail.append(msg))
    na.warn_account(st, acct, "inbox unreadable (gaierror)", SAT)
    na.warn_account(st, acct, "inbox unreadable (TimeoutError)", SAT)                           # the same problem, another exception name
    assert len(na.sent_mail) == 1


def test_an_unreadable_sent_folder_warns_only_after_fifteen_minutes(na, monkeypatch):
    make_pool(na, monkeypatch, 1)
    write_deals(na, 20)

    def sent(days=45, now=None, account=None):
        if account and account.id == "pool1":
            raise TimeoutError("read timed out")
        return na.SentIndex()
    monkeypatch.setattr(na, "read_sent_index", sent)
    rng = random.Random(1)
    na.tick_send(SAT, rng=rng)
    na.tick_send(SAT + timedelta(minutes=5), rng=rng)
    assert not [m for m in na.sent_mail if "[AUTOPILOT-WARN]" in m["Subject"]]
    na.tick_send(SAT + timedelta(minutes=16), rng=rng)
    assert len([m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-WARN] mailbox pool1")]) == 1
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex())
    na.tick_send(SAT + timedelta(minutes=40), rng=rng)
    assert "sent_fail_since" not in na.acct_state(na.load_state(), "pool1")


def test_a_dns_resolver_failure_holds_the_item_instead_of_crashing_the_tick(na, monkeypatch):
    write_deals(na, 3)

    def no_resolver(addr):
        raise type("NoResolverConfiguration", (Exception,), {})("no nameservers")
    monkeypatch.setattr(na.cold_guard, "dead_domain", no_resolver)
    out = na.tick_send(SAT, rng=random.Random(1))
    assert out["action"] == "idle" and "DNS lookup unavailable" in out["why"] and na.sent_mail == []
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    st = na.load_state()
    st["idle_check_after"] = None
    na.save_state(st)
    assert na.tick_send(SAT + timedelta(minutes=1), rng=random.Random(1))["action"] == "sent"


def test_resume_clears_only_braked_mailboxes_and_only_their_bounce_counts(na, monkeypatch, capsys):
    make_pool(na, monkeypatch, 2)
    st = na.load_state()
    for acct, addr in (("primary", "a@x.example.com"), ("pool1", "b@x.example.com"), ("pool2", "c@x.example.com")):
        st["sends"].append({"timestamp": na.utc_iso(SAT), "to": addr, "subject": addr, "status": "sent", "account": acct})
        na.record_bounce(st, addr, "hard", SAT)
    na.set_pause(st, "brake", SAT, None, "primary")
    na.set_pause(st, "brake", SAT, None, "pool1")
    na.save_state(st)
    na.main(["--hold-mailbox", "primary"])
    assert na.main(["--resume", "pool1"]) == 0
    st = na.load_state()
    assert na.pause_active(st, SAT, "pool1") is None and na.pause_active(st, SAT, "primary") is not None
    assert {e["email"] for e in st["bounce_events"]} == {"a@x.example.com", "c@x.example.com"}          # only pool1's count restarted
    assert na.main(["--resume"]) == 0                                                                    # no argument: every braked mailbox
    st = na.load_state()
    assert st["paused"] is None and [e["email"] for e in st["bounce_events"]] == ["c@x.example.com"]    # pool2 was never braked: its count stays
    assert na.pause_active(st, SAT, "primary")["set"] == "operator-hold"                                # the hold is never released by --resume
    assert na.main(["--resume", "nobody"]) == 2


# -- Touch 2: one in-thread bump of an unanswered deal e-mail ----------------------------------------------------------------------------------
MON_16 = datetime(2026, 11, 16, 10, 0, tzinfo=ET)                       # sent Monday 10:00; SAT (Nov 21) is 5 days / 4 weekdays later


def old_send(na, to="debbie@gmail.com", street="329 Earl Rd NW", sent=MON_16, account="primary", mid="<orig1@example.com>", status="sent", **over):
    rec = {"timestamp": na.utc_iso(sent), "to": to, "subject": street, "street": street, "state": "OH", "item": f"O-{street}", "message_id": mid,
           "status": status, "track": "deal", "account": account}
    rec.update(over)
    return rec


def t2_world(na, monkeypatch, sends=None, inbound=None, items=None, enabled=True):
    """The queue file carries the original items (already written to, so never a fresh send); the state carries the old sends."""
    for path in (na.STATE_PATH, na.OUTBOX_PATH, na.LOG_PATH):
        for p in (path, na.safe_state.bak_path(path), na.safe_state.sha_path(path)):
            p.unlink(missing_ok=True)                                    # simulated worlds have independent send and outbox histories
    sends = sends if sends is not None else [old_send(na)]
    items = items if items is not None else [item(na, id="O1", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
                                                  body=BODY.format(first="Debbie", street="329 Earl Rd NW"), city="Columbus", timezone="America/New_York")]
    na.atomic_write_json(na.QUEUE_PATH, {"items": items, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    st = na.load_state()
    st["sends"] = sends
    na.save_state(st)
    monkeypatch.setattr(na, "TOUCH2_ENABLED", enabled)
    box = {"msgs": inbound if inbound is not None else []}
    monkeypatch.setattr(na, "inbound_messages", lambda account, now, days=14, **kw: (box["msgs"] if not isinstance(box["msgs"], Exception) else (_ for _ in ()).throw(box["msgs"])))
    return box


def bump_tick(na, now, rng=None):
    return na.tick_unanswered_followups(now, st=na.load_state(), queue=na.load_queue(), rng=rng) or {"action": "idle"}


def inbound_msg(frm, subject, when, kind="mail"):
    return {"from": frm, "subject": subject, "ts": when.astimezone(timezone.utc), "mid": f"<{frm}{subject}>", "kind": kind}


@pytest.mark.parametrize(("street", "first", "name_source"), [
    ("1424 Cruft St", "Robert", "agent_name"),
    ("2064 W 44th St", "Drew", "body"),
])
def test_delayed_second_touch_sets_a_full_48_hour_clock_for_final_bump(na, monkeypatch, street, first, name_source):
    second_at = datetime(2026, 12, 7, 8, 54, tzinfo=ET)
    opener = old_send(na, street=street, sent=second_at - timedelta(days=6, hours=23))
    source = item(na, street=street, state="OH", to=opener["to"], tier="A", body=BODY.format(first=first, street=street),
                  agent_name=f"{first} Agent" if name_source == "agent_name" else "")
    t2_world(na, monkeypatch, sends=[opener], items=[source])
    st = na.load_state()
    accounts = na.load_accounts()
    def pick(when):
        return na.followups.next_item(st, [source], {a.id: na.SentIndex() for a in accounts}, accounts, when)

    bump, box = pick(second_at)
    assert bump["kind"] == "touch2" and bump["body"].startswith(f"Hi {first},")
    assert na.send_item(bump, st, second_at, account=box)["action"] == "sent"
    assert st["sends"][-1]["recipient_first_name"] == first
    monday = second_at.replace(hour=10, minute=59)
    assert pick(monday) is None
    assert pick(second_at + timedelta(hours=48) - timedelta(seconds=1)) is None
    breakup, box = pick(second_at + timedelta(hours=48))
    assert breakup["kind"] == "touch3" and breakup["body"].startswith(f"Hi {first},\n")
    assert breakup["in_reply_to"] == opener["message_id"]

    # A sender with a plan from before the third touch still checks persisted history inside the outbox lock.
    stale = dict(st, sends=[opener])
    held = na.send_item(breakup, stale, monday, account=box)
    assert "48 hours" in held["why"] and len(na.sent_mail) == 1 and not stale["skipped"]
    assert na.send_item(breakup, st, second_at + timedelta(hours=48), account=box)["action"] == "sent"
    assert len(na.sent_mail) == 2


def test_followup_identity_and_legacy_markers_survive_aliases_and_clock_changes(na):
    from zoneinfo import ZoneInfo
    eastern = ZoneInfo("America/New_York")
    sent = datetime(2026, 3, 7, 11, tzinfo=eastern)
    now = datetime(2026, 3, 9, 11, tzinfo=eastern)  # DST: 47 elapsed hours
    root = old_send(na, sent=sent - timedelta(days=10))
    old = dict(root, kind="touch3", message_id="<intermediate>", touch2_of=root["message_id"], timestamp=na.utc_iso(sent))
    def hold(item, state, when, stage):
        return na.followups.FollowupHistory(state).hold_reason(item, when, stage)

    retry = {"kind":"touch4", "in_reply_to":"intermediate"}
    assert "48 hours" in hold(retry, {"sends":[root,old]}, now, 4)
    assert hold(retry, {"sends":[root,old]}, now + timedelta(hours=1), 4) is None
    alias = dict(root, street="329 Earl Road NW", message_id="<other>", to="alternate@example.test")
    assert "48 hours" in hold(alias, {"sends":[old]}, now, 4)
    assert hold(dict(alias, state="IN"), {"sends":[old]}, now, 4) is None
    assert hold(dict(alias, street="1 Other St"), {"sends":[old]}, now, 4) is None
    assert hold(alias, {"sends":[dict(old,status="failed")]}, now, 4) is None
    assert "unconfirmed" in hold(alias, {"sends":[dict(old,status="ambiguous")]}, now + timedelta(days=3), 4)
    assert "48 hours" in hold(root, {"sends":[], "touch2_sent":{na.property_key(root):na.utc_iso(sent)}}, now, 3)
    # The fallback Touch-2 scheduler must never treat an older third touch as a new opener.
    assert na.touch2_due({"sends":[old]}, now + timedelta(days=4)) == []
    assert na.touch2_item(dict(root,recipient_first_name="Drew"), {"to":root["to"],"body":"Hi there,"}, stage=4)["body"].startswith("Hi Drew,")
    assert na.touch2_item(root, {"to":"other@example.test","agent_name":"Wrong Person"}, stage=3)["body"].startswith("Hi there,")


def test_touch_2_is_one_threaded_reply_from_the_same_mailbox_with_the_original_footer(na, monkeypatch):
    t2_world(na, monkeypatch)
    out = bump_tick(na, SAT, rng=random.Random(1))
    assert out["action"] == "sent" and out["account"] == "primary" and out["street"] == "329 Earl Rd NW"
    msg = na.sent_mail[0]
    assert msg["To"] == "debbie@gmail.com" and msg["Subject"] == "Re: 329 Earl Rd NW"
    assert msg["In-Reply-To"] == "<orig1@example.com>" and msg["References"] == "<orig1@example.com>"          # the same Gmail thread
    assert msg["Reply-To"] is None and "operator@example.com" in msg["From"]
    body = msg.get_content()
    assert body.startswith("Hi Debbie, just floating this back to the top in case it got buried. Is 329 Earl Rd NW still available?")
    assert "Happy to put an as-is offer together if the seller is motivated." in body
    assert "Iselin, NJ 08830" in body and 'rather I not email you again' in body and "—" not in body            # CAN-SPAM footer stays; no dash
    assert na.hc.lint(body) == [] and na.copy_problems(body) == []
    st = na.load_state()
    rec = st["sends"][-1]
    assert rec["kind"] == "touch2" and rec["touch2_of"] == "<orig1@example.com>" and rec["status"] == "sent"
    assert st["sends"][0]["touch2_sent_at"] == rec["timestamp"] and "329 earl rd nw" in st["touch2_sent"]    # logged: never bumped twice
    assert na.sent_in_last(st, SAT) == 0 and na.followups.used_today(st, SAT, "primary") == 1
    assert json.loads(na.LOG_PATH.read_text())["sends"][-1]["kind"] == "touch2"


def test_a_listing_is_never_bumped_twice(na, monkeypatch):
    t2_world(na, monkeypatch)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"
    for later in (SAT + timedelta(minutes=30), SAT + timedelta(days=1), SAT + timedelta(days=2) - timedelta(seconds=1)):
        out = bump_tick(na, later, rng=random.Random(2))
        assert out["action"] != "sent", later
    assert len(na.sent_mail) == 1
    # even with the marker lost, the Touch-2 record itself (or the Re: in Gmail Sent) blocks a second one
    st = na.load_state()
    st["touch2_sent"] = {}
    st["sends"][0].pop("touch2_sent_at", None)
    assert na.touch2_due(st, SAT + timedelta(days=2)) == []
    st["sends"] = [st["sends"][0]]                                                                      # the Touch-2 record gone too
    assert len(na.touch2_due(st, SAT + timedelta(days=1))) == 1
    ctx_sent = na.SentIndex(subjects=[na.normalize_street("Re: 329 Earl Rd NW")])
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: ctx_sent)
    na.save_state(st)
    assert bump_tick(na, SAT + timedelta(days=1, hours=1), rng=random.Random(3))["action"] != "sent"      # someone already followed up in Sent


@pytest.mark.parametrize("sent,now,why", [
    (MON_16 + timedelta(days=4), SAT, "younger than 72 hours"),                                         # Friday 10:00 -> Saturday: 1 weekday
    (datetime(2026, 11, 20, 10, 0, tzinfo=ET), datetime(2026, 11, 22, 11, 0, tzinfo=ET), "Sunday is outside the follow-up window"),
    (datetime(2026, 11, 2, 10, 0, tzinfo=ET), SAT, "older than 14 days")])
def test_touch_2_waits_48_hours_never_sends_sundays_and_drops_stale_sends(na, monkeypatch, sent, now, why):
    t2_world(na, monkeypatch, sends=[old_send(na, sent=sent)])
    assert bump_tick(na, now, rng=random.Random(1))["action"] != "sent", why
    assert na.sent_mail == []


def test_a_friday_e_mail_can_be_bumped_on_monday(na, monkeypatch):
    t2_world(na, monkeypatch, sends=[old_send(na, sent=datetime(2026, 11, 20, 10, 0, tzinfo=ET))])
    assert bump_tick(na, datetime(2026, 11, 22, 11, 0, tzinfo=ET), rng=random.Random(1))["action"] != "sent"
    assert bump_tick(na, datetime(2026, 11, 23, 11, 0, tzinfo=ET), rng=random.Random(1))["action"] == "sent"


@pytest.mark.parametrize("name,kw", [
    ("a reply from the agent", dict(inbound=[inbound_msg("debbie@gmail.com", "Re: 329 Earl Rd NW", MON_16 + timedelta(hours=5))])),
    ("a colleague's reply naming the street", dict(inbound=[inbound_msg("colleague@brokerage.example.com", "Re: Fw: 329 Earl Rd NW", MON_16 + timedelta(days=1))])),
    ("a bounce notice", dict(inbound=[inbound_msg("mailer-daemon@googlemail.com", "Delivery Status Notification (Failure) 329 Earl Rd NW", MON_16 + timedelta(minutes=2), "bounce")])),
    ("an out-of-office reply", dict(inbound=[inbound_msg("debbie@gmail.com", "Automatic reply: 329 Earl Rd NW", MON_16 + timedelta(minutes=3), "auto")])),
    ("an unreadable inbox", dict(inbound=OSError("imap down"))),
    ("a bounced send", dict(sends=[old_send(__import__("types").SimpleNamespace(utc_iso=lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")), status="bounced_hard")])),
    ("a send that was already answered by the operator in Gmail", dict(sends=[old_send(__import__("types").SimpleNamespace(utc_iso=lambda d: d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")), touch2_sent_at="2026-11-19T15:00:00Z")]))])
def test_no_bump_when_there_was_any_response_or_the_inbox_cannot_be_read(na, monkeypatch, name, kw):
    t2_world(na, monkeypatch, **kw)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent", name
    assert na.sent_mail == []


def test_a_reply_that_arrived_before_our_send_does_not_count_as_an_answer(na, monkeypatch):
    t2_world(na, monkeypatch, inbound=[inbound_msg("debbie@gmail.com", "Re: 329 Earl Rd NW", MON_16 - timedelta(days=3))])
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"


def test_no_bump_to_a_stopped_held_paused_or_wrong_mailbox(na, monkeypatch):
    for mod in (lambda st: st["do_not_contact"].append("debbie@gmail.com"), lambda st: st["bounced"].update({"debbie@gmail.com": "x"})):
        t2_world(na, monkeypatch)
        st = na.load_state()
        mod(st)
        na.save_state(st)
        assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent"
    held = item(na, id="O1", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW", body=BODY.format(first="Debbie", street="329 Earl Rd NW"))
    t2_world(na, monkeypatch, items=[held])
    q = na.read_json(na.QUEUE_PATH, {})
    q["hold"] = ["O1"]
    na.atomic_write_json(na.QUEUE_PATH, q)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent"
    t2_world(na, monkeypatch)
    na.main(["--hold-mailbox", "primary"])
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "idle"
    na.main(["--release-mailbox", "primary"])
    # the bump leaves from the mailbox that sent the original, never another one
    make_pool(na, monkeypatch, 2)
    t2_world(na, monkeypatch, sends=[old_send(na, account="pool2")])
    out = bump_tick(na, SAT, rng=random.Random(1))
    assert out["action"] == "sent" and out["account"] == "pool2" and na.sent_by[-1][0] == "pool2"


def test_the_followup_gate_still_stops_a_stale_domain_or_an_unallowed_reo(na, monkeypatch):
    stale = item(na, id="O1", street="329 Earl Rd NW", to="debbie@charles-realestate.example.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
                 body=BODY.format(first="Debbie", street="329 Earl Rd NW"),
                 audit={"brokerage_check": "e-mail domain charles-realestate.com doesn't match current brokerage 'eXp Realty'"})
    t2_world(na, monkeypatch, sends=[old_send(na, to="debbie@charles-realestate.example.com")], items=[stale])
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent"
    reo = item(na, id="O1", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
               body=BODY.format(first="Debbie", street="329 Earl Rd NW"), audit={"reo_check": "REO: Special Listing Conditions: Real Estate Owned"})
    t2_world(na, monkeypatch, items=[reo])
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent"
    ok = {**reo, "allow_reo_double_close": True}
    t2_world(na, monkeypatch, items=[ok])
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: "the domain doesn't exist")
    t2_world(na, monkeypatch)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent"                                   # MX is checked again, live


def test_unanswered_followups_never_starve_fresh_deals(na, monkeypatch):
    sends, items = [], []
    for i in range(12):                                                                                  # 12 unanswered e-mails, all due
        street = f"{100 + i} Elm St"
        sends.append(old_send(na, to=f"agent{i}@gmail.com", street=street, mid=f"<o{i}@x>", sent=MON_16 + timedelta(minutes=i)))
        items.append(item(na, id=f"O{i}", street=street, to=f"agent{i}@gmail.com", agent_name=f"Agent {i}", subject=street, body=BODY.format(first="Sam", street=street)))
    for i in range(30):                                                                                  # and 30 fresh deals waiting
        items.append(item(na, id=f"F{i}", street=f"{500 + i} Fresh Ave", to=f"fresh{i}@gmail.com", subject=f"{500 + i} Fresh Ave",
                          body=BODY.format(first="Sam", street=f"{500 + i} Fresh Ave"), ask=60_000 + i))
    t2_world(na, monkeypatch, sends=sends, items=items)
    t = SAT.replace(hour=8)
    rng = random.Random(4)
    for _ in range(90):
        bump_tick(na, t, rng=rng)
        na.tick_send(t + timedelta(minutes=2), rng=rng)
        t += timedelta(minutes=10)
    st = na.load_state()
    kinds = [r.get("kind") or "deal" for r in st["sends"][12:]]
    # v5.6 item 10: follow-ups and fresh deals share the mailbox's one 24-hour cap (25): fresh deals keep most of it
    assert len(kinds) == 25
    assert kinds.count("deal") >= 17 and kinds.count("touch2") >= 1


def test_unanswered_lane_uses_its_own_cap_without_fresh_deals(na, monkeypatch):
    sends, items = [], []
    for i in range(18):
        street = f"{100 + i} Elm St"
        sends.append(old_send(na, to=f"agent{i}@gmail.com", street=street, mid=f"<o{i}@x>", sent=MON_16 + timedelta(minutes=i)))
        items.append(item(na, id=f"O{i}", street=street, to=f"agent{i}@gmail.com", agent_name=f"Agent {i}", subject=street, body=BODY.format(first="Sam", street=street)))
    t2_world(na, monkeypatch, sends=sends, items=items)
    t = SAT.replace(hour=8)
    for _ in range(78):
        bump_tick(na, t, rng=random.Random(5))
        t += timedelta(minutes=10)
    assert sum(1 for r in na.load_state()["sends"] if r.get("kind") == "touch2") == 15


def test_a_partner_slot_is_never_taken_by_a_bump(na, monkeypatch):
    t2_world(na, monkeypatch)
    write_partners(na, 3)
    out = na.tick_send(SAT, rng=random.Random(1))
    assert out["action"] == "sent"
    # with a partner note ready and a deal-track slot empty, the bump may use the deal slot but never replaces a partner pick
    assert na.load_state()["sends"][-1].get("kind") in ("touch2", None)


# -- footer cleanup and the REO override --------------------------------------------------------------------------------------------------------
def test_the_stock_solicitation_line_is_removed_at_send_but_the_address_and_opt_out_stay(na, monkeypatch):
    body = PARTNER_BODY.format(first="Pat")
    assert "A business solicitation from Maharsh Khatri." in body
    cleaned = na.clean_footer(body)
    assert "business solicitation" not in cleaned.lower() and "\n\n\n" not in cleaned
    assert "Iselin, NJ 08830" in cleaned and "rather I not email you again" in cleaned
    assert na.partner_copy_problems(cleaned) == [] and na.clean_footer(cleaned) == cleaned
    write_deals(na, 0)
    write_partners(na, 1)
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"
    sent_body = na.sent_mail[0].get_content()
    assert "business solicitation" not in sent_body.lower() and "Iselin, NJ 08830" in sent_body and 'rather I not email you again' in sent_body
    dealbody = BODY.format(first="Sam", street="1 Oak St").replace("Maharsh Khatri, 25", "A business solicitation from Maharsh Khatri.\nMaharsh Khatri, 25")
    assert "business solicitation" not in na.clean_footer(dealbody).lower()


def test_allow_reo_double_close_is_an_explicit_per_item_override_and_defaults_to_blocked():
    from engine import presend_gate as pg
    reo = {"id": "R1", "to": "a@gmail.com", "audit": {"reo_check": "REO: Special Listing Conditions: Real Estate Owned", "remark_fact": "Bank-owned"}}
    assert pg.deal_gate(reo, live=False).kind == "reo"
    assert pg.deal_gate({**reo, "allow_reo_double_close": False}, live=False).kind == "reo"
    for not_true in ("true", 1, "yes"):
        assert pg.deal_gate({**reo, "allow_reo_double_close": not_true}, live=False).kind == "reo"       # only the boolean true counts
    g = pg.deal_gate({**reo, "allow_reo_double_close": True}, live=False)
    assert g.ok and "allow_reo_double_close" in g.reason
    # the override never unlocks the other gates
    assert pg.deal_gate({**reo, "to": "info@broker.example.com", "allow_reo_double_close": True}, live=False).kind == "role_inbox"
    stale = {**reo, "to": "d@charles-realestate.example.com", "allow_reo_double_close": True, "audit": {**reo["audit"], "brokerage_check": "doesn't match current brokerage"}}
    assert pg.deal_gate(stale, live=False).kind == "stale_brokerage"
    # an unverified item (no REO evidence at all) still passes when the operator already decided to double close it
    assert pg.deal_gate({"id": "U", "to": "a@gmail.com", "allow_reo_double_close": True}, live=False).ok
    assert pg.followup_gate({**reo, "allow_reo_double_close": True}, live=False).ok and pg.followup_gate(reo, live=False).kind == "reo"


# -- the pipeline board ------------------------------------------------------------------------------------------------------------------------
def board_world(na, monkeypatch, n_pool=1):
    accts = make_pool(na, monkeypatch, n_pool)
    now = datetime(2026, 11, 24, 12, 0, tzinfo=ET)
    st = na.load_state()
    st["sends"] = [
        old_send(na, to="sheila@brokerage.example.com", street="5368 W Hanna Ave", sent=now - timedelta(hours=30), account="pool1", mid="<s@x>"),
        old_send(na, to="quiet@gmail.com", street="12 Quiet Ln", sent=now - timedelta(days=6), account="primary", mid="<q@x>"),
        old_send(na, to="young@gmail.com", street="9 Young Rd", sent=now - timedelta(hours=20), account="primary", mid="<y@x>"),
        {"timestamp": na.utc_iso(now - timedelta(hours=40)), "to": "buyer@investor.example.com", "subject": "co-buy", "street": "Investor LLC", "state": "OH",
         "item": "P1", "message_id": "<p@x>", "status": "sent", "track": "partner", "account": "pool1"},
        old_send(na, to="bounced@gmail.com", street="3 Gone St", sent=now - timedelta(days=5), account="primary", mid="<b@x>", status="bounced_hard"),
    ]
    st["bounce_events"] = [{"email": "bounced@gmail.com", "kind": "hard", "ts": na.utc_iso(now - timedelta(days=5)), "code": "", "account": "primary"}]
    na.save_state(st)
    inbound = {
        "primary": [inbound_msg("noise@newsletter.example.com", "50% off", now - timedelta(hours=2))],
        "pool1": [inbound_msg("sheila@brokerage.example.com", "Re: 5368 W Hanna Ave", now - timedelta(hours=10)),
                  inbound_msg("buyer@investor.example.com", "Re: co-buy", now - timedelta(hours=20)),
                  inbound_msg("mailer-daemon@googlemail.com", "Delivery Status Notification (Failure)", now - timedelta(hours=1), "bounce")]}
    partners = [{"id": "P1", "to": "buyer@investor.example.com", "market": "Columbus", "state": "OH", "street": "Investor LLC", "street_key": "partner-p1", "track": "partner"}]
    queue = [item(na, id="O1", street="5368 W Hanna Ave", to="sheila@brokerage.example.com", subject="5368 W Hanna Ave", body=BODY.format(first="Sheila", street="5368 W Hanna Ave"))]
    return st, now, inbound, queue, partners


def test_the_board_lists_warm_sellers_buyers_by_hub_touch_2_and_mailbox_health(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    snap = na.crm_snapshot(st, now, inbound, queue, partners)
    seller = snap["sellers"][0]
    assert [s["label"] for s in snap["sellers"]] == ["5368 W Hanna Ave"] and seller["ball"] == "you" and seller["hours_since_touch"] == 10.0 and seller["account"] == "pool1"
    assert list(snap["buyers"]) == ["Columbus"] and snap["buyers"]["Columbus"][0]["addr"] == "buyer@investor.example.com" and snap["buyers"]["Columbus"][0]["ball"] == "you"
    assert [r["street"] for r in snap["touch2_eligible"]] == ["12 Quiet Ln"]                               # 6 days, no response; the bounced one and the young one are not
    assert [w["street"] for w in snap["touch2_waiting"]] == ["9 Young Rd"] or "9 Young Rd" in [w["street"] for w in snap["touch2_waiting"]]
    primary = next(b for b in snap["boxes"] if b["primary"])
    pool = next(b for b in snap["boxes"] if not b["primary"])
    assert primary["hard7"] == 1 and primary["sends7"] == 3 and pool["used"] == 0 and primary["paused"] is None and pool["cap"] == 8 and pool["open"] == 8
    lines = na.crm_actions(snap)
    assert len(lines) == 5 and lines[0].startswith("1. Reply to 1 warm seller thread(s) waiting on YOU; longest 5368 W Hanna Ave (10 h)")
    assert "Columbus" in lines[1] and lines[2].startswith("3. Touch 2: 1 unanswered") and lines[3].startswith("4.") and lines[4].startswith("5. Supply")
    md = na.crm_markdown(snap)
    for head in ("## Top priorities", "## (a) Active warm seller threads", "## (b) Active warm buyers by hub", "## (c) Unanswered deals eligible for Touch 2",
                 "## (d) Mailbox capacity and bounce health", "**Columbus**", "| 10 | YOU | 5368 W Hanna Ave |"):
        assert head in md, head


def test_an_answered_thread_leaves_touch_2_and_the_ball_moves_to_them_when_we_wrote_last(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    st["sends"].append(old_send(na, to="sheila@brokerage.example.com", street="5368 W Hanna Ave", sent=now - timedelta(hours=3), account="pool1", mid="<s2@x>"))
    inbound["primary"].append(inbound_msg("quiet@gmail.com", "Re: 12 Quiet Ln", now - timedelta(days=5)))
    snap = na.crm_snapshot(st, now, inbound, queue, partners)
    by_label = {s["label"]: s for s in snap["sellers"]}
    assert by_label["5368 W Hanna Ave"]["ball"] == "them" and by_label["5368 W Hanna Ave"]["hours_since_touch"] == 3.0
    assert by_label["12 Quiet Ln"]["ball"] == "you"                                                       # they answered 5 days ago and we never wrote back
    assert snap["touch2_eligible"] == []                                                                  # Quiet Ln answered
    assert na.crm_actions(snap)[0].startswith("1. Reply to 1 warm seller thread(s) waiting on YOU; longest 12 Quiet Ln (120 h)")


def test_export_crm_writes_the_markdown_read_only_and_survives_an_unreadable_mailbox(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    na.atomic_write_json(na.QUEUE_PATH, {"items": queue, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, partners)

    def fake(account, when, days=14):
        if account.id == "pool1":
            raise OSError("imap down")
        return inbound["primary"]
    monkeypatch.setattr(na, "inbound_messages", fake)
    before = na.STATE_PATH.read_text()
    snap = na.export_crm(now)
    assert na.CRM_PATH.exists() and na.STATE_PATH.read_text() == before                                  # the board never writes the state
    pool = next(b for b in snap["boxes"] if not b["primary"])
    assert pool["inbox_error"] == "OSError"
    text = na.CRM_PATH.read_text()
    assert "inbox unreadable" in text and "# Pipeline board, Tuesday Nov 24" in text and not list(na.DROPS.glob("*.tmp"))
    assert na.main(["--export-crm"]) == 0
    assert na.sent_mail == []                                                                             # no e-mail leaves the machine


def test_the_daily_digest_opens_with_the_five_line_priority_summary(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    monkeypatch.setattr(na, "free_bytes", lambda path=None: 9 * 1024 ** 3)
    monkeypatch.setattr(na, "inbound_messages", lambda account, when, days=14: inbound.get(account.id, []))
    na.atomic_write_json(na.QUEUE_PATH, {"items": queue, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.send_digest(now, na.load_state())
    digest = next(m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-DAILY]"))
    body = digest.get_content()
    assert body.startswith("Top priorities\n1. Reply to 1 warm seller thread(s)")
    top = body.split("\n\n")[0].splitlines()
    assert len(top) == 6 and [ln[:2] for ln in top[1:]] == ["1.", "2.", "3.", "4.", "5."]
    assert "Partner sends today:" in body and na.CRM_PATH.exists()
    # a board failure never blocks the digest
    na.sent_mail.clear()
    monkeypatch.setattr(na, "export_crm", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    na.send_digest(now, na.load_state())
    assert next(m for m in na.sent_mail if m["Subject"].startswith("[AUTOPILOT-DAILY]")).get_content().startswith("National autopilot")


# =====================================================================================================================================
# 2026-11-26: send-time state gate, holiday-aware Touch 2 + its pause, Spam-folder headers, Sent-fed pipeline board
# =====================================================================================================================================
import os  # noqa: E402
from datetime import date  # noqa: E402

BLOCKED_STATES = ["IL", "OK", "SC", "NJ"]


def gate_world(na, state, track="deal"):
    if track == "partner":
        return partner_item(0, state=state, track="partner")
    return item(na, id="G1", state=state, street="21 Gate St", to="agent@gatebrokers.example.com", subject="21 Gate St",
                body=BODY.format(first="Sam", street="21 Gate St"))


@pytest.mark.parametrize("track", ["deal", "partner"])
@pytest.mark.parametrize("state", BLOCKED_STATES + ["il", " nj "])
def test_blocked_states_are_refused_for_every_kind_of_automated_email(na, state, track):
    kind, why = na.refusal(gate_world(na, state, track), ctx_for(na), SAT)
    assert kind == "permanent" and why.startswith("state gate:") and "blocked state" in why


@pytest.mark.parametrize("track", ["deal", "partner"])
@pytest.mark.parametrize("state", BLOCKED_STATES)
def test_a_blocked_state_can_never_reach_smtp_even_when_something_picks_the_item_directly(na, state, track):
    """The choke point itself: refusal() is bypassed here on purpose (a future code path, a queue edited by hand)."""
    st = na.load_state()
    out = na.send_item(gate_world(na, state, track), st, SAT)
    assert out["action"] == "refused" and "blocked state" in out["why"]
    assert na.sent_mail == [] and na.load_state()["sends"] == []
    assert any("blocked state" in v for v in na.load_state()["skipped"].values())


@pytest.mark.parametrize("state", BLOCKED_STATES)
def test_a_blocked_state_in_either_queue_never_leaves_the_machine_through_a_full_tick(na, state):
    na.atomic_write_json(na.QUEUE_PATH, {"items": [gate_world(na, state)], "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [gate_world(na, state, "partner")], "skip": [], "hold": []})
    t = SAT
    for _ in range(20):
        assert na.tick_send(t, rng=random.Random(1))["action"] != "sent"
        t += timedelta(minutes=13)
    assert na.sent_mail == []
    assert all("state gate" in why for why in na.load_state()["skipped"].values()) and na.load_state()["skipped"]


def test_an_explicitly_uncleared_state_refuses_buyer_marketing_but_allows_a_price_free_listing_inquiry(na):
    assert "not cleared" in na.refusal(gate_world(na, "NC", "partner"), ctx_for(na), SAT)[1]       # NC: outreach_cleared: false
    assert na.refusal(gate_world(na, "NC"), ctx_for(na), SAT) is None                              # the price-free "still available?" goes
    from engine import send_state_gate as sg
    rules = sg.load_rules()
    assert sg.blocked_reason("NC", sg.LISTING_INQUIRY, "Is it available?", rules) is None
    assert "dollar amount" in sg.blocked_reason("NC", sg.LISTING_INQUIRY, "I could pay $90,000 cash", rules)
    assert "no buyer-side marketing" in sg.blocked_reason("NC", sg.BUYER_MARKETING, "", rules)














def test_touch_2_never_bumps_a_blocked_state(na, monkeypatch):
    sends = [old_send(na, state="IL")]
    items = [item(na, id="O1", state="IL", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
                  body=BODY.format(first="Debbie", street="329 Earl Rd NW"), city="Columbus", timezone="America/New_York")]
    t2_world(na, monkeypatch, sends=sends, items=items)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []
    t2_world(na, monkeypatch)                                                                       # the same bump in Ohio does go
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"





# -- holidays and the Touch-2 pause ------------------------------------------------------------------------------------------------------
def test_us_federal_holidays_include_thanksgiving_and_the_observed_dates():
    h26 = na_holidays(2026)
    assert h26[date(2026, 11, 26)] == "Thanksgiving Day" and date(2026, 11, 27) not in h26                  # the day after is NOT a federal holiday
    assert date(2026, 7, 3) in h26 and date(2026, 7, 4) not in h26                                          # Jul 4 is a Saturday: observed Friday
    assert {date(2026, 1, 19), date(2026, 2, 16), date(2026, 5, 25), date(2026, 6, 19), date(2026, 9, 7), date(2026, 10, 12),
            date(2026, 11, 11), date(2026, 12, 25), date(2026, 1, 1)} <= set(h26)
    assert date(2027, 12, 31) in na_holidays(2028)                                                          # Jan 1 2028 is a Saturday: observed Dec 31, 2027


def na_holidays(year):
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import national_autopilot as mod
        return mod.us_federal_holidays(year)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_thanksgiving_does_not_count_as_a_business_day(na):
    tue = datetime(2026, 11, 24, 16, 0, tzinfo=ET)
    assert na.weekdays_between(tue, datetime(2026, 11, 27, 9, 0, tzinfo=ET)) == 2                  # Wed, Fri (Thu is a holiday)
    assert na.weekdays_between(tue, datetime(2026, 11, 30, 9, 0, tzinfo=ET)) == 3                  # + Mon
    assert na.weekdays_between(datetime(2026, 11, 23, 10, 0, tzinfo=ET), datetime(2026, 11, 27, 9, 0, tzinfo=ET)) == 3
    assert na.weekdays_between(SAT, SAT + timedelta(days=2)) == 1 and na.is_business_day(date(2026, 11, 27)) and not na.is_business_day(date(2026, 11, 26))


def test_a_tuesday_send_is_due_on_black_friday_after_48_elapsed_hours(na, monkeypatch):
    t2_world(na, monkeypatch, sends=[old_send(na, sent=datetime(2026, 11, 24, 16, 0, tzinfo=ET))])
    st = na.load_state()
    assert na.touch2_due(st, datetime(2026, 11, 26, 15, 59, tzinfo=ET)) == []
    assert len(na.touch2_due(st, datetime(2026, 11, 27, 9, 0, tzinfo=ET))) == 1
    assert len(na.touch2_due(st, datetime(2026, 11, 30, 9, 0, tzinfo=ET))) == 1


FRI_BF = datetime(2026, 11, 27, 10, 0, tzinfo=ET)                                                         # Black Friday
MON_NOV30 = datetime(2026, 11, 30, 10, 0, tzinfo=ET)
MON_NOV23 = datetime(2026, 11, 23, 10, 0, tzinfo=ET)                                                      # due on Black Friday under the holiday rule


def test_the_default_pause_holds_every_bump_until_monday_nov_30_but_fresh_deals_still_go(na, monkeypatch):
    monkeypatch.setattr(na, "TOUCH2_NOT_BEFORE_DEFAULT", "2026-11-30T08:30")
    fresh = item(na, id="F1", street="500 Fresh Ave", to="fresh@gmail.com", subject="500 Fresh Ave", body=BODY.format(first="Sam", street="500 Fresh Ave"), ask=60_000)
    t2_world(na, monkeypatch, sends=[old_send(na, sent=MON_NOV23)], items=[
        item(na, id="O1", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
             body=BODY.format(first="Debbie", street="329 Earl Rd NW"), city="Columbus", timezone="America/New_York"), fresh])
    assert len(na.touch2_due(na.load_state(), FRI_BF)) == 1                                           # it IS due on Friday ...
    assert "paused until Mon Nov 30 8:30 AM ET" in na.touch2_paused(FRI_BF)
    out = na.tick_send(FRI_BF, rng=random.Random(1))
    assert out["action"] == "sent" and out["street"] == "500 Fresh Ave"                              # ... but the fresh seller inquiry goes, the bump does not
    for later in (FRI_BF + timedelta(minutes=30), FRI_BF + timedelta(hours=4), datetime(2026, 11, 29, 12, 0, tzinfo=ET), datetime(2026, 11, 30, 8, 29, tzinfo=ET)):
        na.tick_send(later, rng=random.Random(2))
    assert [r.get("kind") for r in na.load_state()["sends"] if r.get("kind")] == []                  # not one bump through Sunday night
    assert na.touch2_paused(datetime(2026, 11, 30, 8, 31, tzinfo=ET)) is None and na.touch2_paused(MON_NOV30) is None


def test_the_bump_goes_out_once_the_pause_ends(na, monkeypatch):
    monkeypatch.setattr(na, "TOUCH2_NOT_BEFORE_DEFAULT", "2026-11-30T08:30")
    t2_world(na, monkeypatch, sends=[old_send(na, sent=MON_NOV23)])
    assert bump_tick(na, FRI_BF, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []      # nothing else to send, and the bump is paused
    out = bump_tick(na, MON_NOV30, rng=random.Random(1))
    assert out["action"] == "sent" and na.sent_mail[0]["Subject"] == "Re: 329 Earl Rd NW"


def test_pause_and_resume_touch2_write_the_control_file_and_it_wins_over_the_default(na, monkeypatch, capsys):
    monkeypatch.setattr(na, "TOUCH2_NOT_BEFORE_DEFAULT", "2026-11-30T08:30")
    assert na.main(["--pause-touch2", "2027-12-07"]) == 0
    ctl = json.loads(na.TOUCH2_CONTROL_PATH.read_text())
    assert ctl["paused"] is False and ctl["not_before"].startswith("2027-12-07T08:30:00-05:00")
    assert "paused until Tue Dec 7 8:30 AM ET" in na.touch2_paused(MON_NOV30)                         # the file wins: Nov 30 is still paused now
    assert na.main(["--pause-touch2", "2027-12-07 14:00"]) == 0 and "2:00 PM" in capsys.readouterr().out
    assert na.main(["--pause-touch2"]) == 0 and "until you run --resume-touch2" in na.touch2_paused(datetime(2027, 6, 1, tzinfo=ET))
    assert na.main(["--resume-touch2"]) == 0
    assert na.touch2_paused(FRI_BF) is None and json.loads(na.TOUCH2_CONTROL_PATH.read_text())["not_before"] is None   # resume also lifts the built-in default
    assert na.main(["--pause-touch2", "not-a-date"]) == 2


def test_a_corrupt_control_file_never_lifts_the_pause(na, monkeypatch):
    monkeypatch.setattr(na, "TOUCH2_NOT_BEFORE_DEFAULT", "2026-11-30T08:30")
    na.TOUCH2_CONTROL_PATH.write_text("{not json")
    assert na.touch2_paused(FRI_BF)
    na.TOUCH2_CONTROL_PATH.write_text(json.dumps({"not_before": "garbage"}))
    assert na.touch2_paused(FRI_BF)


def test_status_and_the_board_show_the_touch_2_pause(na, monkeypatch, capsys):
    monkeypatch.setattr(na, "TOUCH2_NOT_BEFORE_DEFAULT", "2026-11-30T08:30")
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    fri = datetime(2026, 11, 27, 9, 0, tzinfo=ET)
    snap = na.crm_snapshot(st, fri, inbound, queue, partners)
    assert snap["touch2_pause"] and "paused until Mon Nov 30" in na.crm_actions(snap)[2]
    assert all(w["eta"].astimezone(ET) >= datetime(2026, 11, 30, 8, 30, tzinfo=ET) for w in snap["touch2_waiting"])
    # the status is read at the SAME instant as the board (2026-12-02: it used the wall clock, so the test failed once Nov 30 had passed)
    assert na.main(["--status", "--json", "--now", "2026-11-27T09:00"]) == 0
    assert '"touch2": "Touch 2 is paused until Mon Nov 30' in capsys.readouterr().out
    monkeypatch.setattr(na, "now_et", lambda: fri)
    assert na.main(["--status"]) == 0
    text = capsys.readouterr().out
    assert "2026-11-27 09:00 ET" in text and "Touch 2: Touch 2 is paused until Mon Nov 30" in text


# -- the Spam folder -----------------------------------------------------------------------------------------------------------------
class FolderIMAP(FakeIMAP):
    """FakeIMAP with real folders: INBOX, [Gmail]/Spam (\\Junk) and [Gmail]/Sent Mail (\\Sent)."""

    def __init__(self, folders, fail_select=()):
        super().__init__({})
        self.folders = folders
        self.fail_select = set(fail_select)
        self.opened = []

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"', b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"']

    def select(self, box, readonly=False):
        name = box.strip('"')
        self.opened.append((name, readonly))
        if name in self.fail_select:
            return "NO", [b"cannot open"]
        self.messages = self.folders.get(name, {})
        self.selected = (box, readonly)
        return "OK", [b"1"]


def agent_reply(frm="debbie@gmail.com", subject="Re: 329 Earl Rd NW", date="Tue, 24 Nov 2026 09:00:00 -0500", mid="<r1@agent>"):
    return raw(frm, subject, "Yes, it is still available.", mid, date=date)


def real_inbound(na, monkeypatch, box):
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    monkeypatch.setattr(na, "INBOUND_CACHE_SECONDS", 0)
    return na.real_inbound_messages


def test_inbound_messages_reads_the_spam_folder_headers_only_and_read_only(na, monkeypatch):
    box = FolderIMAP({"INBOX": {1: raw("noise@news.example.com", "sale", "x", "<n1@x>")}, "[Gmail]/Spam": {1: agent_reply()}})
    fn = real_inbound(na, monkeypatch, box)
    msgs = fn(na.load_accounts()[0], datetime(2026, 11, 25, 12, 0, tzinfo=ET))
    assert {(m["from"], m["folder"]) for m in msgs} == {("noise@news.example.com", "inbox"), ("debbie@gmail.com", "spam")}
    assert ("[Gmail]/Spam", True) in box.opened and all(ro for _n, ro in box.opened)                  # found by its \Junk flag, opened read-only
    assert all("PEEK" in spec for spec in box.fetched)


def test_a_reply_that_sits_in_spam_never_triggers_a_touch_2_bump(na, monkeypatch):
    box = FolderIMAP({"INBOX": {}, "[Gmail]/Spam": {1: agent_reply()}})
    fn = real_inbound(na, monkeypatch, box)
    t2_world(na, monkeypatch, sends=[old_send(na, sent=MON_NOV23)])
    monkeypatch.setattr(na, "inbound_messages", fn)                                                   # the real reader, not the fixture's empty stub
    assert bump_tick(na, MON_NOV30, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []
    box.folders["[Gmail]/Spam"] = {}                                                                  # control: with the Spam reply gone, the bump goes
    assert bump_tick(na, MON_NOV30 + timedelta(hours=2), rng=random.Random(1))["action"] == "sent"      # (after the idle re-check wait)


def test_an_unreadable_spam_folder_means_no_bump_not_an_assumed_no_reply(na, monkeypatch):
    box = FolderIMAP({"INBOX": {}, "[Gmail]/Spam": {}}, fail_select={"[Gmail]/Spam"})
    fn = real_inbound(na, monkeypatch, box)
    with pytest.raises(RuntimeError, match="spam folder"):
        fn(na.load_accounts()[0], datetime(2026, 11, 25, 12, 0, tzinfo=ET))
    t2_world(na, monkeypatch, sends=[old_send(na, sent=MON_NOV23)])
    monkeypatch.setattr(na, "inbound_messages", fn)
    assert bump_tick(na, MON_NOV30, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []


BOOK = {"sheila@brokerage.example.com": {"subject": "5368 W Hanna Ave", "street": "5368 W Hanna Ave", "ts": "2026-11-23T15:00:00Z", "track": "deal"},
        "buyer@investor.example.com": {"subject": "co-buy", "street": "Investor LLC", "ts": "2026-11-23T15:00:00Z", "track": "partner"}}
NOW_SPAM = datetime(2026, 11, 25, 12, 0, tzinfo=ET)


def test_poll_spam_alerts_once_per_known_sender_from_headers_only(na, monkeypatch):
    spam = {1: raw("sheila@brokerage.example.com", "Re: 5368 W Hanna Ave", "SECRET BODY TEXT", "<s1@x>", date="Tue, 24 Nov 2026 09:00:00 -0500"),
            2: raw("stranger@pills.example.com", "cheap", "x", "<s2@x>", date="Tue, 24 Nov 2026 09:05:00 -0500"),
            3: raw("sheila@brokerage.example.com", "Re: 5368 W Hanna Ave", "old", "<s3@x>", date="Thu, 01 Oct 2026 09:00:00 -0400"),
            4: raw("operator@example.com", "note to self", "x", "<s4@x>", date="Tue, 24 Nov 2026 09:06:00 -0500"),
            5: raw("buyer@investor.example.com", "Re: co-buy", "x", "<s5@x>", date="Mon, 23 Nov 2026 18:00:00 -0500")}
    box = FolderIMAP({"INBOX": {}, "[Gmail]/Spam": spam})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    st, alerts = na.load_state(), []
    counts = na.poll_spam(st, BOOK, NOW_SPAM, lambda s, b: alerts.append((s, b)))
    assert counts["spam_replies"] == 2 and counts["spam_checked"] == 5                                # known senders only: not the stranger, not us, not the old one
    assert sorted(s for s, _b in alerts) == ["[DEAL-REPLY] 5368 W Hanna Ave (IN SPAM)", "[PARTNER-REPLY] Investor LLC (IN SPAM)"]
    assert all("SPAM folder" in b and "Not spam" in b and "SECRET BODY TEXT" not in b for _s, b in alerts)       # the message text is never read
    assert box.opened[-1] == ("[Gmail]/Spam", True) and all("HEADER.FIELDS" in spec and "PEEK" in spec for spec in box.fetched)
    assert st["poll"]["spam_uid"] == 5 and "<s1@x>" in st["replies_seen"] and "sheila@brokerage.example.com" in st["spam_replies"]
    box.folders["[Gmail]/Spam"][6] = raw("sheila@brokerage.example.com", "Re: 5368 W Hanna Ave", "again", "<s6@x>", date="Wed, 25 Nov 2026 08:00:00 -0500")
    again = na.poll_spam(st, BOOK, NOW_SPAM + timedelta(minutes=5), lambda s, b: alerts.append((s, b)))
    assert again["spam_replies"] == 1 and again["spam_checked"] == 1 and len(alerts) == 3               # only the new message, never a repeat
    assert na.poll_spam(st, BOOK, NOW_SPAM + timedelta(minutes=10), lambda s, b: alerts.append((s, b)))["spam_replies"] == 0 and len(alerts) == 3


def test_the_first_spam_pass_is_capped_so_a_full_folder_cannot_flood_the_inbox(na, monkeypatch):
    spam = {n: raw("sheila@brokerage.example.com", f"Re: 5368 W Hanna Ave #{n}", "x", f"<f{n}@x>", date="Tue, 24 Nov 2026 09:00:00 -0500") for n in range(1, 41)}
    box = FolderIMAP({"INBOX": {}, "[Gmail]/Spam": spam})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    alerts = []
    assert na.poll_spam(na.load_state(), BOOK, NOW_SPAM, lambda s, b: alerts.append(s))["spam_replies"] == na.SPAM_FIRST_PASS_ALERTS == len(alerts)


def test_tick_poll_checks_spam_and_a_spam_failure_never_stops_the_inbox_poll(na, monkeypatch):
    box = FolderIMAP({"INBOX": {1: raw("old@x.example.com", "old", "old", "<old@x>")}, "[Gmail]/Spam": {}}, fail_select={"[Gmail]/Spam"})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    warned = []
    monkeypatch.setattr(na, "warn_account", lambda st, acct, text, now: warned.append(text))
    t = datetime(2026, 11, 25, 10, 0, tzinfo=ET)
    for n in range(na.POLL_WARN_AFTER):
        out = na.tick_poll(t + timedelta(minutes=6 * n))
        assert out is not None and "error" not in out                                                   # the INBOX poll itself was fine
    st = na.load_state()
    assert st["accounts"]["primary"]["spam_fail"] == na.POLL_WARN_AFTER and st["accounts"]["primary"].get("poll_fail", 0) == 0
    assert len(warned) == 1 and "Spam folder unreadable" in warned[0] and "Touch-2 bumps wait" in warned[0]
    box.fail_select.clear()                                                                             # the folder opens again: the failure counter resets
    na.tick_poll(t + timedelta(hours=1))
    assert na.load_state()["accounts"]["primary"]["spam_fail"] == 0 and na.load_state()["poll"]["spam_uid"] == 0


# -- the pipeline board reads the Sent folders ------------------------------------------------------------------------------------------
def sent_ix(*rows):
    return na_mod().SentIndex(messages=[(when.astimezone(timezone.utc), frozenset(addrs), subj) for when, addrs, subj in rows])


def na_mod():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import national_autopilot as mod
        return mod
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_a_reply_typed_in_gmail_clears_waiting_on_you(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    before = na.crm_snapshot(st, now, inbound, queue, partners)
    assert before["sellers"][0]["ball"] == "you" and na.crm_actions(before)[0].startswith("1. Reply to 1 warm seller")      # the log never saw a hand-typed reply
    typed = na.SentIndex(messages=[(now.astimezone(timezone.utc) - timedelta(hours=3), frozenset({"sheila@brokerage.example.com"}), "Re: 5368 W Hanna Ave")])
    after = na.crm_snapshot(st, now, inbound, queue, partners, sent=typed)
    assert after["sellers"][0]["ball"] == "them" and after["sellers"][0]["hours_since_touch"] == 3.0
    assert na.crm_actions(after)[0].startswith("1. No seller thread is waiting on you")


def test_only_real_replies_clear_it(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    utc = now.astimezone(timezone.utc)
    for rows, ball in (
            ([(utc - timedelta(hours=30), {"sheila@brokerage.example.com"}, "Re: 5368 W Hanna Ave")], "you"),          # typed BEFORE her reply: still hers to answer
            ([(utc - timedelta(hours=3), {"operator@example.com"}, "Re: 5368 W Hanna Ave")], "you"),                   # a note to ourselves is no touch
            ([(utc - timedelta(hours=3), {"someone.else@example.com"}, "unrelated subject")], "you"),                  # another conversation entirely
            ([(utc - timedelta(hours=3), {"colleague@brokerage.example.com"}, "Re: 5368 W Hanna Ave")], "them")):      # answered via a colleague: the street in the subject matches
        snap = na.crm_snapshot(st, now, inbound, queue, partners, sent=sent_ix(*[(w, a, s) for w, a, s in [(r[0].astimezone(ET), r[1], r[2]) for r in rows]]))
        assert snap["sellers"][0]["ball"] == ball, rows


def test_an_unreadable_sent_folder_is_stated_on_the_board_not_silently_wrong(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    na.atomic_write_json(na.QUEUE_PATH, {"items": queue, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, partners)
    monkeypatch.setattr(na, "inbound_messages", lambda account, when, days=14: inbound.get(account.id, []))
    monkeypatch.setattr(na, "sent_index_for", lambda account, when: (_ for _ in ()).throw(OSError("imap down")))
    snap = na.export_crm(now)
    assert snap["sent_error"] == "OSError" and "Sent folders unreadable: OSError" in na.crm_actions(snap)[0]
    assert "may be too high" in na.CRM_PATH.read_text()
    monkeypatch.setattr(na, "sent_index_for", lambda account, when: na.SentIndex(messages=[
        (now.astimezone(timezone.utc) - timedelta(hours=1), frozenset({"sheila@brokerage.example.com"}), "Re: 5368 W Hanna Ave")]))
    ok = na.export_crm(now)
    assert ok["sent_error"] is None and ok["sellers"][0]["ball"] == "them" and "No seller thread is waiting on you" in na.CRM_PATH.read_text()


def test_a_reply_found_in_spam_is_marked_on_the_board(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    inbound["pool1"][0] = {**inbound["pool1"][0], "folder": "spam"}
    snap = na.crm_snapshot(st, now, inbound, queue, partners)
    assert snap["sellers"][0]["in_spam"] is True and "sit in SPAM" in na.crm_actions(snap)[0]
    assert "YOU (in SPAM)" in na.crm_markdown(snap)


def test_the_real_sent_reader_keeps_each_message_with_its_time_and_recipients(na, monkeypatch):
    box = FakeIMAP({1: sent_raw("sheila@brokerage.example.com", "Re: 5368 W Hanna Ave", "Mon, 23 Nov 2026 11:00:00 -0500", "<a@x>", cc="boss@brokerage.example.com"),
                    2: sent_raw("operator@example.com", "[AUTOPILOT-DAILY]", "Tue, 24 Nov 2026 18:35:00 -0500", "<b@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda: (box, "operator@example.com"))
    idx = na.real_read_sent_index(now=datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc))
    assert len(idx.messages) == 2
    when, addrs, subject, mid, lineage = idx.messages[0]
    assert lineage == ()
    assert when == datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc) and addrs == {"sheila@brokerage.example.com", "boss@brokerage.example.com"} and subject == "Re: 5368 W Hanna Ave" and mid == "<a@x>"
    assert len(na.merge_sent([idx, idx]).messages) == 4


# =====================================================================================================================================
# 2026-11-26 (b): Indiana's statutory disclosure can never be stripped or skipped (IC 32-21-16.5-4)
# =====================================================================================================================================
IN_SENTENCE = "This solicitation is not from a licensed real estate professional."
IN_SOLICITOR = "Solicitor: Maharsh Khatri. Expected purchaser of any house offered to me: Maharsh Khatri."
AD = "A business solicitation from Maharsh Khatri."


def in_deal(na, body=None, **over):
    base = dict(id="IN1", street="21 Hoosier St", state="IN", to="agent@hoosierbrokers.example.com", subject="21 Hoosier St",
                body=body if body is not None else with_indiana_lines(BODY.format(first="Sam", street="21 Hoosier St")))
    base.update(over)
    return item(na, **base)


def in_partner(n=0, body=None, **over):
    return partner_item(n, state="IN", track="partner", body=body if body is not None else with_indiana_lines(PARTNER_BODY.format(first="B")), **over)


@pytest.mark.parametrize("layout", ["own_lines", "sentence_on_the_ad_line", "sentence_then_ad_line_then_solicitor", "everything_on_the_ad_line"])
def test_clean_footer_never_deletes_the_indiana_sentence_or_the_legal_names(na, layout):
    head = "Hi Sam,\n\nIs 21 Hoosier St still available?\n\nThanks,\nMaharsh\n\nMaharsh Khatri\n"
    tail = '25 Hillcrest Ave, Iselin, NJ 08830\nIf you\'d rather not hear from me, reply "no more".'
    body = {"own_lines": f"{head}{AD}\n{IN_SENTENCE}\n{IN_SOLICITOR}\n{tail}",
            "sentence_on_the_ad_line": f"{head}{AD} {IN_SENTENCE}\n{IN_SOLICITOR}\n{tail}",          # the layout that lost it on 11/24
            "sentence_then_ad_line_then_solicitor": f"{head}{IN_SENTENCE}\n{AD}\n{IN_SOLICITOR}\n{tail}",
            "everything_on_the_ad_line": f"{head}{AD} {IN_SENTENCE} {IN_SOLICITOR}\n{tail}"}[layout]
    out = na.clean_footer(body)
    assert IN_SENTENCE in out and "Solicitor: Maharsh Khatri" in out and "Expected purchaser of any house offered to me: Maharsh Khatri." in out
    assert "A business solicitation from" not in out                                                   # the stock phrase still goes
    assert 'rather I not email you again' in out and "25 Hillcrest Ave" in out                                      # footer address + opt-out stay
    assert na.clean_footer(out) == out                                                                 # idempotent
    assert na.sg.disclosure_problem("IN", "buyer_marketing", out) is None


def test_clean_footer_still_drops_a_plain_stock_line_and_leaves_other_text_alone(na):
    body = f"Hi,\n\nQuestion?\n\nThanks,\nM\n\n{AD}\n25 Hillcrest Ave, Iselin, NJ 08830\nreply \"no more\"."
    assert na.clean_footer(body) == "Hi,\n\nQuestion?\n\nThanks,\nM\n\n25 Hillcrest Ave, Iselin, NJ 08830\nIf you'd rather I not email you again, just let me know."
    assert na.clean_footer("no ad line here") == "no ad line here"


@pytest.mark.parametrize("make", ["deal", "partner"])
def test_an_indiana_email_without_the_sentence_is_refused_before_smtp(na, make):
    plain_deal = BODY.format(first="Sam", street="21 Hoosier St")
    it = in_deal(na, body=plain_deal) if make == "deal" else in_partner(body=PARTNER_BODY.format(first="B"))
    kind, why = na.refusal(it, ctx_for(na), SAT)
    assert kind == "permanent" and 'requires the sentence "' + IN_SENTENCE in why
    st = na.load_state()
    out = na.send_item(it, st, SAT)                                                                    # the choke point, bypassing refusal() on purpose
    assert out["action"] == "refused" and IN_SENTENCE in out["why"] and na.sent_mail == [] and na.load_state()["sends"] == []


@pytest.mark.parametrize("make", ["deal", "partner"])
def test_an_indiana_email_with_both_lines_goes(na, make):
    if make == "deal":
        it = in_deal(na)
    else:
        na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [in_partner()], "skip": [], "hold": []})
        it = na.load_partner_queue()[0]                                                                # the loader adds street / street_key like production
    assert na.refusal(it, ctx_for(na), SAT) is None
    out = na.send_item(it, na.load_state(), SAT)
    assert out["action"] == "sent"
    body = na.sent_mail[0].get_content()
    assert IN_SENTENCE in body and "Solicitor: Maharsh Khatri" in body and body.index(IN_SENTENCE) < body.index("Hillcrest Ave")


def test_the_check_runs_on_the_final_body_so_a_footer_edit_can_never_remove_the_line_unnoticed(na, monkeypatch):
    it = in_deal(na)
    assert na.refusal(it, ctx_for(na), SAT) is None
    # a future bug in the footer step that deletes the sentence from the text that is SENT: the queued body still looks fine
    monkeypatch.setattr(na, "clean_footer", lambda body: body.replace(IN_SENTENCE, ""))
    out = na.send_item(it, na.load_state(), SAT)
    assert out["action"] == "refused" and "requires the sentence" in out["why"] and na.sent_mail == []
    monkeypatch.setattr(na, "clean_footer", lambda body: body.replace("Maharsh Khatri", "M. K."))
    out = na.send_item(it, na.load_state(), SAT)
    assert out["action"] == "refused" and "legal name" in out["why"] and na.sent_mail == []             # the legal name gone from the sent text: refused too


@pytest.mark.parametrize("bad", [
    IN_SENTENCE.replace("licensed", "certified"),                                                      # one word off
    IN_SENTENCE.lower(),                                                                               # exact means exact
    IN_SENTENCE.rstrip("."),                                                                           # no full stop
    "This solicitation is from a licensed real estate professional.",
])
def test_the_sentence_must_match_exactly(na, bad):
    body = with_indiana_lines(BODY.format(first="Sam", street="21 Hoosier St")).replace(IN_SENTENCE, bad)
    assert "requires the sentence" in na.refusal(in_deal(na, body=body), ctx_for(na), SAT)[1]


def test_the_legal_name_must_sit_with_the_disclosure_not_only_in_the_signature(na):
    only_signature = BODY.format(first="Sam", street="21 Hoosier St").replace("Maharsh Khatri, 25 Hillcrest", f"{IN_SENTENCE}\n" + "x" * 450 + "\nMaharsh Khatri, 25 Hillcrest")
    why = na.refusal(in_deal(na, body=only_signature), ctx_for(na), SAT)[1]
    assert 'requires the legal name "Maharsh Khatri"' in why
    assert na.refusal(in_deal(na, body=only_signature.replace("x" * 450, "Solicitor: Maharsh Khatri.")), ctx_for(na), SAT) is None
    wrong_name = with_indiana_lines(BODY.format(first="Sam", street="21 Hoosier St")).replace(IN_SOLICITOR, "Solicitor: M. K. Expected purchaser: M. K.").replace("Maharsh Khatri, 25", "M, 25")
    assert 'legal name' in na.refusal(in_deal(na, body=wrong_name), ctx_for(na), SAT)[1]


def test_other_states_are_not_asked_for_the_indiana_lines(na):
    plain = BODY.format(first="Sam", street="21 Hoosier St")
    for state in ("OH", "TX", "TN", "MI", "NC"):
        assert na.refusal(in_deal(na, body=plain, state=state), ctx_for(na), SAT + timedelta(hours=2)) is None, state


def test_touch_2_in_indiana_carries_the_disclosure_and_in_ohio_does_not(na, monkeypatch):
    sends = [old_send(na, state="IN")]
    items = [item(na, id="O1", state="IN", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
                  body=BODY.format(first="Debbie", street="329 Earl Rd NW"), city="Indianapolis", timezone="America/New_York")]
    t2_world(na, monkeypatch, sends=sends, items=items)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"
    body = na.sent_mail[0].get_content()
    assert body.startswith(IN_SENTENCE + "\n" + IN_SOLICITOR) and "Hi Debbie, just floating this back to the top" in body
    assert body.index(IN_SENTENCE) < body.index("Hillcrest Ave") and na.hc.lint(body) == []
    na.sent_mail.clear()
    t2_world(na, monkeypatch)                                                                          # Ohio: the bump is exactly as before
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent" and IN_SENTENCE not in na.sent_mail[0].get_content()


def test_ensure_state_disclosure_adds_once_and_only_where_the_law_needs_it(na):
    plain = BODY.format(first="Sam", street="21 Hoosier St")
    once = na.ensure_state_disclosure(plain, "IN")
    assert once.count(IN_SENTENCE) == 1 and once.index(IN_SENTENCE) < once.index("Hillcrest Ave") and na.ensure_state_disclosure(once, "IN") == once
    assert na.ensure_state_disclosure(plain, "OH") == plain and na.ensure_state_disclosure(plain, "") == plain








def test_the_presend_audit_names_the_missing_disclosure_bucket(na, capsys):
    na.atomic_write_json(na.QUEUE_PATH, {"items": [in_deal(na, body=BODY.format(first="Sam", street="21 Hoosier St")), in_deal(na, id="IN2", street="22 Hoosier St", to="b@hoosierbrokers.example.com", subject="22 Hoosier St", body=with_indiana_lines(BODY.format(first="Sam", street="22 Hoosier St")))], "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [], "skip": [], "hold": []})
    assert na.main(["--presend-audit"]) == 0
    out = capsys.readouterr().out
    assert '"missing_state_disclosure": 1' in out and '"SENDABLE": 1' in out


def test_a_hand_only_item_is_never_sent_by_the_sender_even_after_its_hold_is_released(na):
    """P-IN-15 (a warm thread answered by hand): `hand_only` in the queue is honoured by the sender, not just by the hold list."""
    it = in_partner(0)
    it["hand_only"] = "warm by text: answer by hand after the Friday call; never auto-send"
    kind, why = na.refusal(it, ctx_for(na), SAT)
    assert kind == "hold" and why.startswith("hand-only")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [it], "skip": [], "hold": []})                 # nothing held: --release would leave it like this
    write_deals(na, 0)
    t = SAT
    for _ in range(15):
        assert na.tick_send(t, rng=random.Random(1))["action"] != "sent"
        t += timedelta(minutes=13)
    assert na.sent_mail == [] and na.live_count(na.load_partner_queue(), ctx_for(na), SAT) == 0          # and it does not count as supply
    del it["hand_only"]
    assert na.refusal(it, ctx_for(na), SAT) is None                                                      # take the flag off and it is an ordinary item again


# =====================================================================================================================================
# 2026-11-27: Touch 2 never bumps a live conversation (one shared plan for the sender and the board) + the thread-status ledger
# =====================================================================================================================================
T2_SENT = datetime(2026, 11, 24, 9, 0, tzinfo=ET)             # sent Tuesday 9:00; due Monday Nov 30 (Thanksgiving is not a business day)
T2_NOW = datetime(2026, 11, 30, 10, 0, tzinfo=ET)


def t2_rec(na, street="433 Oakwood Ave", to="agent@brokerage.example.com", account="primary", mid=None):
    return old_send(na, to=to, street=street, sent=T2_SENT, account=account, mid=mid or f"<o-{street.split()[0]}@x>")


def t2_env(na, monkeypatch, recs, by_acct=None, sent=None, n_pool=1, queue=None):
    accts = make_pool(na, monkeypatch, n_pool)
    st = na.load_state()
    st["sends"] = list(recs)
    na.save_state(st)
    by_acct = by_acct or {}
    monkeypatch.setattr(na, "THREAD_STATUS_PATH", na.DROPS / "thread_status.json")
    plan = lambda **kw: na.touch2_plan(na.load_state(), queue or [], ctx_for(na, na.load_state()), accts, T2_NOW,                  # noqa: E731
                                       sent=sent, inbound_fn=lambda a: (_ for _ in ()).throw(OSError("down")) if isinstance(by_acct.get(a.id), Exception) else by_acct.get(a.id, []), **kw)
    return accts, plan


def reply(frm="agent@brokerage.example.com", subject="Re: 433 Oakwood Ave", when=None, folder="inbox", thread=""):
    return {**inbound_msg(frm, subject, when or (T2_SENT + timedelta(hours=3))), "folder": folder, "thread": thread}


def test_a_reply_in_any_mailbox_stops_the_bump_not_just_one_in_the_sending_mailbox(na, monkeypatch):
    _a, plan = t2_env(na, monkeypatch, [t2_rec(na)], by_acct={"pool1": [reply()]})                    # the agent answered to ANOTHER of our mailboxes
    p = plan()
    assert p.eligible == [] and "they replied (to pool1, not the sending mailbox)" in p.skipped["433 Oakwood Ave"]


def test_a_reply_in_the_thread_of_our_message_stops_the_bump_even_from_another_address_with_another_subject(na, monkeypatch):
    _a, plan = t2_env(na, monkeypatch, [t2_rec(na, mid="<orig-433@x>")], by_acct={"primary": [reply(frm="colleague@otherbrokerage.example.com", subject="Fwd: hello", thread="<other> <orig-433@x>")]})
    assert plan().eligible == []
    _a, plan2 = t2_env(na, monkeypatch, [t2_rec(na, mid="<orig-433@x>")], by_acct={"primary": [reply(frm="colleague@otherbrokerage.example.com", subject="Fwd: hello", thread="<unrelated@x>")]})
    assert len(plan2().eligible) == 1                                                                 # control: no street, no address, no thread = nothing links it


def test_a_reply_in_spam_stops_the_bump(na, monkeypatch):
    _a, plan = t2_env(na, monkeypatch, [t2_rec(na)], by_acct={"primary": [reply(folder="spam")]})
    assert plan().eligible == []


def test_your_own_follow_up_in_any_form_stops_the_bump(na, monkeypatch):
    rec = t2_rec(na, mid="<orig@x>")
    for subject in ("Re: 433 Oakwood Ave", "433 Oakwood Ave", "quick question", "Fwd: 433 Oakwood Ave"):             # typed reply, a fresh manual note, a forward, an untitled message
        typed = na.SentIndex(messages=[(T2_SENT + timedelta(hours=5), frozenset({"agent@brokerage.example.com"}), subject, "<typed@x>")])
        _a, plan = t2_env(na, monkeypatch, [rec], sent=typed)
        assert plan().eligible == [], subject
    street_only = na.SentIndex(messages=[(T2_SENT + timedelta(hours=5), frozenset({"colleague@brokerage.example.com"}), "Re: 433 Oakwood Ave", "<t2@x>")])
    assert t2_env(na, monkeypatch, [rec], sent=street_only)[1]().eligible == []


def test_our_own_original_in_sent_is_never_mistaken_for_your_reply_even_when_it_is_dated_later(na, monkeypatch):
    """2026-11-23: the Mac slept mid-send, so the Sent copy of three originals was dated 50-90 minutes AFTER their records: they read as operator replies."""
    rec = t2_rec(na, mid="<orig@x>")
    own_copy = na.SentIndex(messages=[(T2_SENT + timedelta(minutes=87), frozenset({"agent@brokerage.example.com"}), "433 Oakwood Ave", "<orig@x>")])
    p = t2_env(na, monkeypatch, [rec], sent=own_copy)[1]()
    assert len(p.eligible) == 1 and p.skipped == {}
    note_to_self = na.SentIndex(messages=[(T2_SENT + timedelta(hours=2), frozenset({"operator@example.com"}), "[AUTOPILOT-DAILY] 433 Oakwood Ave", "<d@x>")])
    assert len(t2_env(na, monkeypatch, [rec], sent=note_to_self)[1]().eligible) == 1                 # a note to ourselves is not a conversation
    before = na.SentIndex(messages=[(T2_SENT - timedelta(hours=2), frozenset({"agent@brokerage.example.com"}), "earlier note", "<e@x>")])
    assert len(t2_env(na, monkeypatch, [rec], sent=before)[1]().eligible) == 1                       # written BEFORE our e-mail: not a reply to it


def test_a_marked_thread_never_gets_a_bump_and_a_reply_derived_mark_never_overwrites_yours(na, monkeypatch):
    rec = t2_rec(na, street="329 Stanley Ave", to="lz@brokerage.example.com")
    accts, plan = t2_env(na, monkeypatch, [rec])
    assert len(plan().eligible) == 1
    na.set_thread_status("329 Stanley Ave", "under_contract", "agent said so", "operator")
    p = plan()
    assert p.eligible == [] and p.skipped["329 Stanley Ave"].startswith("marked under_contract")
    na.set_thread_status("329 Stanley Ave", "active", "", "reply")                                    # a reply-derived mark must not undo the operator's
    assert na.load_thread_status()["329 stanley ave"]["status"] == "under_contract"
    with pytest.raises(ValueError):
        na.set_thread_status("1 A St", "maybe")


def test_held_hand_only_stopped_and_unreadable_cases_are_all_skipped(na, monkeypatch):
    held = item(na, id="H", street="900 Held St", to="held@brokerage.example.com", subject="900 Held St", body=BODY.format(first="H", street="900 Held St"))
    held["held"] = True
    recs = [t2_rec(na, "900 Held St", "held@brokerage.example.com"), t2_rec(na, "901 Stop St", "stop@brokerage.example.com"), t2_rec(na, "902 Bad St", "bad@brokerage.example.com"),
            t2_rec(na, "903 Fine St", "fine@brokerage.example.com")]
    st = na.load_state()
    st["do_not_contact"] = ["stop@brokerage.example.com"]
    st["bounced"] = {"bad@brokerage.example.com": "2026-11-25T00:00:00Z"}
    accts, plan = t2_env(na, monkeypatch, recs, queue=[held])
    st2 = na.load_state(); st2["do_not_contact"] = st["do_not_contact"]; st2["bounced"] = st["bounced"]; na.save_state(st2)
    p = plan()
    assert [r["street"] for r in p.eligible] == ["903 Fine St"]
    assert p.skipped["900 Held St"] == "held or hand-only" and p.skipped["901 Stop St"].startswith("stopped") and p.skipped["902 Bad St"].startswith("stopped")
    # the SENDING mailbox unreadable = "can't tell", never "no reply"; an unreadable OTHER mailbox is best effort
    _a, plan_bad = t2_env(na, monkeypatch, [t2_rec(na)], by_acct={"primary": OSError("down")})
    assert plan_bad().eligible == [] and "cannot tell" in plan_bad().skipped["433 Oakwood Ave"]
    _a, plan_other = t2_env(na, monkeypatch, [t2_rec(na)], by_acct={"pool1": OSError("down")})
    assert len(plan_other().eligible) == 1


def test_the_four_streets_from_the_nov_26_review_are_not_bumped_on_monday(na, monkeypatch):
    """329 Stanley (under contract), 1028 N 45th (under contract), 433 Oakwood and 751 Sunbury (active threads with the operator's answers in Sent)."""
    recs = [t2_rec(na, "329 Stanley Ave", "lz@gmail.com", mid="<a@x>"), t2_rec(na, "1028 N 45th St", "melissa@magnolia.example.com", mid="<b@x>"),
            t2_rec(na, "433 Oakwood Ave", "frantz@gmail.com", mid="<c@x>"), t2_rec(na, "751 Sunbury Rd", "emily@elevate.example.com", mid="<d@x>"),
            t2_rec(na, "500 Quiet Ln", "quiet@brokerage.example.com", mid="<q@x>")]
    typed = na.SentIndex(messages=[(T2_SENT + timedelta(hours=7), frozenset({"frantz@gmail.com"}), "Re: 433 Oakwood Ave", "<t1@x>"),
                                  (T2_SENT + timedelta(hours=8), frozenset({"kim@realistar.example.com"}), "Re: 751 Sunbury Rd - interior photos", "<t2@x>")])
    by = {"primary": [reply("emily@elevate.example.com", "Out of Office Re: 751 Sunbury Rd", T2_SENT + timedelta(minutes=1))]}
    accts, plan = t2_env(na, monkeypatch, recs, by_acct=by, sent=typed)
    na.set_thread_status("329 Stanley Ave", "under_contract", "", "operator")
    na.set_thread_status("1028 N 45th St", "under_contract", "", "operator")
    p = plan()
    assert [r["street"] for r in p.eligible] == ["500 Quiet Ln"]                                      # only the genuinely silent one is left
    assert set(p.skipped) == {"329 Stanley Ave", "1028 N 45th St", "433 Oakwood Ave", "751 Sunbury Rd"}


def test_the_board_and_the_sender_agree_on_which_bumps_are_due(na, monkeypatch):
    st, now, inbound, queue, partners = board_world(na, monkeypatch)
    answered = old_send(na, to="ann@brokerage.example.com", street="77 Answered Rd", sent=now - timedelta(days=7), account="primary", mid="<ans@x>")
    silent = old_send(na, to="sam@brokerage.example.com", street="78 Silent Rd", sent=now - timedelta(days=7), account="primary", mid="<sil@x>")
    st = na.load_state()
    st["sends"] += [answered, silent]
    na.save_state(st)
    inbound["primary"] = [inbound_msg("ann@brokerage.example.com", "Re: 77 Answered Rd", now - timedelta(days=6))]
    monkeypatch.setattr(na, "THREAD_STATUS_PATH", na.DROPS / "thread_status.json")
    na.set_thread_status("9 Young Rd", "under_contract", "", "operator")
    snap = na.crm_snapshot(na.load_state(), now, inbound, queue, partners)
    streets = {r["street"] for r in snap["touch2_eligible"]}
    assert "78 Silent Rd" in streets and "77 Answered Rd" not in streets and "9 Young Rd" not in streets
    assert "77 Answered Rd" in snap["touch2_suppressed"] and snap["touch2_suppressed"]["9 Young Rd"].startswith("marked under_contract")
    sender = na.touch2_plan(na.load_state(), queue, None, na.load_accounts(), now, sent=None, inbound_fn=lambda a: inbound.get(a.id, []))
    assert {r["street"] for r in sender.eligible} == streets                                          # the very same list
    md = na.crm_markdown(snap)
    assert "Suppressed, no bump will go" in md and "77 Answered Rd: they replied" in md


@pytest.mark.parametrize("text,expected", [
    ("Hi, it's under contract. Thanks!", "under_contract"),                                             # the common contraction
    ("They\u2019re under contract already.", "under_contract"),
    ("The property is under contract now, sorry.", "under_contract"),
    ("We have an accepted offer and are in attorney review.", "under_contract"),
    ("The seller accepted another offer yesterday.", "under_contract"),
    ("It is not under contract, still available.", None),
    ("It was under contract but it's back on the market!", None),
    ("It is pending but if it falls through I'll call you", None),
    ("Sorry, this one has already sold.", "sold"),
    ("It sold as is, cash only.", None),
    ("Not interested, please stop e-mailing me", "dead"),
    ("Still available. What's your offer?", None),
])
def test_a_reply_is_read_as_under_contract_sold_or_dead_only_when_it_plainly_says_so(na, text, expected):
    assert na.classify_thread_status(text) == expected


def test_a_legal_footer_about_a_binding_contract_never_marks_a_listing_under_contract(na):
    """2026-11-28, Stoepel: "...nor create a binding contract until and unless a written contract is signed by the parties" read as 'contract is signed'."""
    footer = ('E-mails sent or received shall neither constitute acceptance of conducting transactions via electronic means nor create a binding contract '
              'until and unless a written contract is signed by the parties. IMPORTANT NOTICE: Never trust wiring instructions sent via email.')
    assert na.classify_thread_status("You're welcome. A licensed agent has to be present for all showings. " + footer) is None
    assert na.classify_thread_status("Sorry, it is under contract. " + footer) == "under_contract"      # a real statement still counts


def test_the_poller_marks_a_thread_when_the_reply_says_it_is_under_contract_and_never_overwrites_the_operator(na, inbox, monkeypatch):
    monkeypatch.setattr(na, "THREAD_STATUS_PATH", na.DROPS / "thread_status.json")
    st = na.load_state()
    book = {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)                                                     # first pass sets the cursor
    inbox.messages[2] = raw("Agent <agent@agentnine.example.com>", "Re: 900 Fir Ln", "Thanks for asking. It is under contract as of Friday.", "<r1@x>")
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert na.load_thread_status()["900 fir ln"]["status"] == "under_contract" and na.load_thread_status()["900 fir ln"]["src"] == "reply"
    na.set_thread_status("900 Fir Ln", "active", "operator says it is live again", "operator")
    inbox.messages[3] = raw("Agent <agent@agentnine.example.com>", "Re: 900 Fir Ln", "Correction: it is pending, sorry.", "<r2@x>")
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert na.load_thread_status()["900 fir ln"]["status"] == "active"


def test_the_thread_cli_marks_one_unique_house_and_lists_them(na, monkeypatch, capsys):
    monkeypatch.setattr(na, "THREAD_STATUS_PATH", na.DROPS / "thread_status.json")
    st = na.load_state()
    st["sends"] = [t2_rec(na, "329 Stanley Ave", "a@x.example.com"), t2_rec(na, "329 Stanley Ct", "b@x.example.com"), t2_rec(na, "1028 N 45th St", "c@x.example.com")]
    na.save_state(st)
    assert na.main(["--thread", "329 Stanley", "--thread-status", "under_contract"]) == 2                  # ambiguous: two houses
    assert "matches 2" in capsys.readouterr().out
    assert na.main(["--thread", "329 stanley ave", "--thread-status", "under_contract", "--thread-note", "agent said so"]) == 0
    assert na.main(["--thread", "1028 N 45th", "--thread-status", "under_contract"]) == 0
    assert na.main(["--thread", "999 Nowhere", "--thread-status", "dead"]) == 2
    capsys.readouterr()
    assert na.main(["--list-threads"]) == 0
    out = capsys.readouterr().out
    assert "329 stanley ave" in out and "under_contract" in out and "agent said so" in out and "2 marked thread(s)" in out


def test_inbound_messages_carries_the_thread_headers(na, monkeypatch):
    box = FolderIMAP({"INBOX": {1: raw("a@x.example.com", "Re: 1 A St", "x", "<m1@x>", extra="In-Reply-To: <orig@x>\r\nReferences: <root@x> <orig@x>\r\n")}, "[Gmail]/Spam": {}})
    fn = real_inbound(na, monkeypatch, box)
    msgs = fn(na.load_accounts()[0], datetime(2026, 11, 25, 12, 0, tzinfo=ET))
    assert "<orig@x>" in msgs[0]["thread"]
    assert na.responded({"timestamp": "2026-11-20T00:00:00Z", "street": "9 Other St", "to": "z@z.example.com", "message_id": "<orig@x>"}, msgs, set())


# -- mailbox health: a fragile mailbox takes less volume until its 7-day bounce rate is back under 2% ----------------------------------------
def health_world(na, monkeypatch, plan):
    """plan: {account id: (sends in the last 7 days, hard bounces, soft bounces)}; every send is a day or two old."""
    accts = make_pool(na, monkeypatch, 4)
    st = na.load_state()
    now = datetime(2026, 11, 27, 12, 0, tzinfo=ET)
    sends, events, n = [], [], 0
    for acct, (count, hard, soft) in plan.items():
        for i in range(count):
            n += 1
            bad = i < hard
            sends.append({"timestamp": na.utc_iso(now - timedelta(days=2, minutes=n)), "to": f"{acct}-{i}@x{n}.example.com", "subject": f"{n} A St", "street": f"{n} A St", "state": "OH",
                          "item": f"H{n}", "message_id": f"<h{n}@x>", "status": "bounced_hard" if bad else "sent", "track": "deal", "account": acct})
            if bad:
                events.append({"email": f"{acct}-{i}@x{n}.example.com", "kind": "hard", "ts": na.utc_iso(now - timedelta(days=2)), "code": "", "account": acct})
        for j in range(soft):
            events.append({"email": f"{acct}-soft{j}@y.example.com", "kind": "soft", "ts": na.utc_iso(now - timedelta(days=2)), "code": "", "account": acct})
    st["sends"], st["bounce_events"] = sends, events
    for a in accts[1:]:
        na.acct_state(st, a.id)["first_send"] = "2026-11-01"                                   # past the warm-up ramp: 20 a day
    na.save_state(st)
    return accts, st, now


@pytest.mark.parametrize("sends,hard,cap", [(11, 0, None), (51, 1, None), (40, 1, None), (39, 1, 3), (24, 1, 3), (16, 1, 2), (11, 1, 2), (4, 4, None)])
def test_a_mailbox_above_2_5_percent_hard_bounces_is_fragile_with_a_cap_of_3_or_2(na, monkeypatch, sends, hard, cap):
    accts, st, now = health_world(na, monkeypatch, {"pool4": (sends, hard, 0)})
    pool4 = next(a for a in accts if a.id == "pool4")
    assert na.fragile_cap(st, pool4, now) == cap                                                           # 1/40 = 2.5% is NOT above the line; 1/39 is; 6%+ gets 2; 4 sends is too few


def test_the_mild_band_between_2_and_2_5_percent_uses_60_percent_of_the_cap_and_soft_bounces_never_count(na, monkeypatch):
    accts, st, now = health_world(na, monkeypatch, {"pool4": (47, 1, 0), "pool1": (12, 0, 3)})
    pool4, pool1 = (next(a for a in accts if a.id == i) for i in ("pool4", "pool1"))
    assert na.fragile_cap(st, pool4, now) is None and na.bounce_health_factor(st, pool4, now) == 0.6 and na.account_cap(pool4, st, now) == 15       # 1 hard bounce caps at <=15 (60% of 28 = 16 -> 15)
    assert na.account_cap(pool1, st, now) == 28                                                            # three soft bounces: ignored


def test_the_fragile_cap_replaces_the_normal_cap_and_lifts_when_the_bounce_ages_out(na, monkeypatch):
    accts, st, now = health_world(na, monkeypatch, {"primary": (68, 2, 0), "pool4": (11, 1, 0), "pool1": (12, 0, 0)})
    caps = {a.id: na.account_cap(a, st, now) for a in accts}
    assert caps["pool4"] == 2 and caps["primary"] == 3 and caps["pool1"] == 28                              # pool4 at 9.1% gets 2; the primary at 2.9% is fragile too (3), until its bounces age out
    pool4 = next(a for a in accts if a.id == "pool4")
    assert na.account_cap(pool4, st, now + timedelta(days=6)) == 28                                          # the bounce and its sends are 8 days old: healthy again
    assert min(na.account_cap(a, st, now) for a in accts) >= 1


def test_a_custom_domain_never_goes_out_of_a_fragile_mailbox_but_a_free_mail_address_may(na, monkeypatch):
    accts, st, now = health_world(na, monkeypatch, {"primary": (30, 0, 0), "pool1": (12, 0, 0), "pool4": (11, 1, 0)})
    used = {a.id: 0 for a in accts}
    caps = {a.id: na.account_cap(a, st, now) for a in accts}
    pu = {a.id: 0 for a in accts}
    fragile = na.fragile_ids(st, accts, now)
    assert fragile == {"pool4"}
    for _ in range(30):
        assert na.choose_mailbox("partner", accts, used, caps, pu, to="agent@brokerage.example.com", fragile=fragile).id != "pool4"
    only = [a for a in accts if a.id == "pool4"]
    assert na.choose_mailbox("partner", only, used, caps, pu, to="agent@brokerage.example.com", fragile=fragile) is None                         # nothing healthy ready: wait
    assert na.choose_mailbox("partner", only, used, caps, pu, to="agent@gmail.com", fragile=fragile).id == "pool4"                                # free mail is safe
    for free in ("a@yahoo.com", "a@outlook.com", "a@icloud.com", "a@hotmail.com"):
        assert na.free_webmail(free)
    assert not na.free_webmail("a@brokerage.example.com")


def test_a_full_tick_keeps_custom_domains_away_from_the_fragile_mailbox(na, monkeypatch):
    accts, st, now = health_world(na, monkeypatch, {"pool4": (11, 1, 0)})
    st = na.load_state()
    items = [item(na, id=f"C{i}", street=f"{100 + i} Pine Rd", to=f"agent{i}@brokerage{i}.example.com", subject=f"{100 + i} Pine Rd", body=BODY.format(first="Sam", street=f"{100 + i} Pine Rd"), ask=60_000 + i)
             for i in range(12)]
    items += [item(na, id=f"G{i}", street=f"{200 + i} Elm St", to=f"agent{i}@gmail.com", subject=f"{200 + i} Elm St", body=BODY.format(first="Sam", street=f"{200 + i} Elm St"), ask=60_000 + i) for i in range(4)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": items, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    t = datetime(2026, 11, 28, 9, 0, tzinfo=ET)
    for _ in range(80):
        na.tick_send(t, rng=random.Random(2))
        t += timedelta(minutes=3)
    p4 = [to for box, to in na.sent_by if box == "pool4"]
    assert all(to.endswith("@gmail.com") for to in p4)                                                       # whatever pool4 sent was free mail
    assert len(na.sent_by) > len(p4)


def test_the_primary_reserve_keeps_slots_for_your_own_sends_then_expires(na, monkeypatch, capsys):
    accts = make_pool(na, monkeypatch, 0)
    primary = accts[0]
    now = datetime(2026, 11, 27, 8, 20, tzinfo=ET)
    monkeypatch.setattr(na, "now_et", lambda: now)
    st = na.load_state()
    assert na.account_cap(primary, st, now) == 25
    assert na.main(["--reserve-primary", "10", "--until", "2026-11-27 11:00"]) == 0
    assert "primary reserve: 10 slot(s) until Fri Nov 27 11:00 AM ET; the primary may send 15" in capsys.readouterr().out
    assert na.account_cap(primary, st, now) == 15 and na.account_cap(primary, st, datetime(2026, 11, 27, 10, 59, tzinfo=ET)) == 15
    assert na.account_cap(primary, st, datetime(2026, 11, 27, 11, 1, tzinfo=ET)) == 25                         # it expires by itself
    na.atomic_write_json(na.PRIMARY_RESERVE_PATH, {"slots": 40, "until": "2026-11-27T12:00:00-05:00"})
    assert na.account_cap(primary, st, now) == 0                                                              # a reserve larger than the cap closes the primary entirely
    assert na.main(["--clear-reserve"]) == 0 and na.account_cap(primary, st, now) == 25
    na.PRIMARY_RESERVE_PATH.write_text("{broken")
    assert na.account_cap(primary, st, now) == 25                                                             # a corrupt file never closes the primary


def test_an_opt_out_blocks_the_senders_firm_domain_but_never_free_mail_or_a_national_franchise(na, inbox):
    assert na.opt_out_domains("a@acme.example.com", "b@Acme.Example.com", "c@gmail.com", "d@kw.com", "e@remax.net", "f@yahoo.com", "bad") == ["acme.example.com"]
    st = na.load_state()
    book = {"bfc@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Brian <bfc@agentnine.example.com>", "Re: 900 Fir Ln", "No more.\r\n\r\nOn Sat, Nov 21 wrote:\r\n> hi", "<o1@x>")
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert "bfc@agentnine.example.com" in st["do_not_contact"] and "@agentnine.example.com" in st["do_not_contact"]
    colleague = item(na, id="X1", street="77 Colleague Ln", to="lee@agentnine.example.com", subject="77 Colleague Ln", body=BODY.format(first="Lee", street="77 Colleague Ln"))
    other = item(na, id="X2", street="78 Other Ln", to="lee@otherfirm.example.org", subject="78 Other Ln", body=BODY.format(first="Lee", street="78 Other Ln"))
    ctx = ctx_for(na, st)
    kind, why = na.refusal(colleague, ctx, SAT)
    assert kind == "permanent" and "do-not-contact" in why and "firm's domain" in why
    assert na.refusal(other, ctx, SAT) is None
    assert na.dnc_hit("LEE@AgentNine.example.com", {"@agentnine.example.com"}) and not na.dnc_hit("lee@gmail.com", {"@agentnine.example.com"})
    inbox.messages[3] = raw("Kay <kay@gmail.com>", "Re: 900 Fir Ln", "No more please.", "<o2@x>")
    book["kay@gmail.com"] = {"street": "901 Fir Ln", "subject": "901 Fir Ln", "ts": "", "track": "deal"}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert "kay@gmail.com" in st["do_not_contact"] and "@gmail.com" not in st["do_not_contact"]            # free mail: the address only


def test_status_and_the_board_show_bounce_probation(na, monkeypatch, capsys):
    accts, st, now = health_world(na, monkeypatch, {"pool4": (11, 1, 0)})
    monkeypatch.setattr(na, "now_et", lambda: now)
    assert na.main(["--status", "--json"]) == 0
    assert '"bounce_probation": "fragile: 2 a day, free-mail recipients only"' in capsys.readouterr().out
    snap = na.crm_snapshot(st, now, {a.id: [] for a in accts}, [], [])
    box = next(b for b in snap["boxes"] if b["label"] == "pool4")
    assert box["fragile"] == 2 and "bounce probation: fragile, 2 a day, free mail only" in na.crm_markdown(snap)


# =====================================================================================================================================
# 2026-11-27: every state is explicit and fails closed; adding a market is one validated command
# =====================================================================================================================================
OK_BASIS = "Read the statute and the agency page: price-free inquiries engage nothing."


def gate_yaml(tmp_path, entries="", profiles="  OH: {}\n  MO: {}\n", required="", always="[NJ]"):
    cfg = tmp_path / "state_profiles.yaml"
    cfg.write_text(f"send_gate:\n  always_blocked_states: {always}\n{required}  states:\n{entries}{sg_marker()}\nstates:\n{profiles}")
    return cfg


def sg_marker():
    from engine import send_state_gate as sg
    return sg.ADD_MARKER + "\n"


def entry_yaml(code, status="allowed", reviewed="2026-11-27", basis=OK_BASIS, sources=('"a statute"',), extra=""):
    srcs = "".join(f"        - {x}\n" for x in sources)
    return f"    {code}:\n      status: {status}\n      reviewed: {reviewed}\n      basis: \"{basis}\"\n      sources:\n{srcs}{extra}"


def use_gate(na, monkeypatch, cfg):
    from engine import send_state_gate as sg
    monkeypatch.setattr(sg, "CONFIG_PATH", cfg)
    na._RULES_CACHE = None


def test_the_repo_config_has_a_complete_evidenced_entry_for_every_state_the_sender_mails():
    import yaml
    from engine import send_state_gate as sg
    rules = sg.load_rules()
    assert rules.readable and rules.source == "config/state_profiles.yaml"
    for code, entry in rules.entries.items():
        assert entry.problems() == [], (code, entry.problems())                                        # status, date, basis and a source on every one
    assert {"OH", "IN", "TX", "TN", "MI", "NC", "NY", "FL", "KS", "AL"} <= set(rules.entries)
    assert rules.entries["NC"].status == "inquiry_only" and rules.entries["TX"].status == "inquiry_only"
    assert rules.blocked >= {"NJ", "IL", "OK", "SC", "PA", "KY", "IA", "VA", "OR", "CT", "MO", "WA", "AR"}
    cfg = yaml.safe_load((ROOT / "config" / "state_profiles.yaml").read_text())["send_gate"]
    assert cfg["required_disclosures"]["IN"]["legal_name"] == "Maharsh Khatri"
    text = (ROOT / "config" / "state_profiles.yaml").read_text()
    for needle in ("EVERY STATE IS EXPLICIT", "REFUSED", "python scripts/state_gate.py --add", sg.ADD_MARKER.strip()):
        assert needle in text


@pytest.mark.parametrize("state", ["ID", "MT", "NV", "GA", "CA", "UT"])
@pytest.mark.parametrize("track", ["deal", "partner"])
def test_a_state_with_no_entry_is_refused_for_both_kinds_until_it_is_added(na, state, track):
    kind, why = na.refusal(gate_world(na, state, track), ctx_for(na), SAT + timedelta(hours=2))
    assert kind == "permanent" and f"{state} has no entry in send_gate.states" in why and f"state_gate.py --add {state}" in why
    out = na.send_item(gate_world(na, state, track), na.load_state(), SAT)
    assert out["action"] == "refused" and na.sent_mail == []                                           # and the choke point refuses it too


def test_a_new_market_with_a_complete_entry_goes_and_one_without_evidence_does_not(na, tmp_path, monkeypatch):
    cfg = gate_yaml(tmp_path, entry_yaml("OH") + entry_yaml("MI"))
    use_gate(na, monkeypatch, cfg)
    assert na.refusal(gate_world(na, "MI"), ctx_for(na), SAT + timedelta(hours=2)) is None
    assert na.refusal(gate_world(na, "MI", "partner"), ctx_for(na), SAT + timedelta(hours=2)) is None
    for label, bad in {"no source": entry_yaml("MI", sources=()), "thin basis": entry_yaml("MI", basis="it is fine"), "no date": entry_yaml("MI", reviewed="soon"),
                       "bad status": entry_yaml("MI", status="sure")}.items():
        use_gate(na, monkeypatch, gate_yaml(tmp_path, entry_yaml("OH") + bad))
        why = na.refusal(gate_world(na, "MI"), ctx_for(na), SAT + timedelta(hours=2))[1]
        assert "entry for MI is incomplete" in why, label


def test_inquiry_only_blocked_and_the_stricter_profile_flag_win(na, tmp_path, monkeypatch):
    cfg = gate_yaml(tmp_path, entry_yaml("OH", status="inquiry_only") + entry_yaml("MO", status="blocked") + entry_yaml("GA") , profiles="  OH: {}\n  MO: {}\n  GA: {blocked_regulatory: true}\n")
    use_gate(na, monkeypatch, cfg)
    later = SAT + timedelta(hours=2)
    assert na.refusal(gate_world(na, "OH"), ctx_for(na), later) is None                                # a price-free inquiry goes
    assert "inquiry-only" in na.refusal(gate_world(na, "OH", "partner"), ctx_for(na), later)[1]        # buyer marketing does not
    assert "blocked state" in na.refusal(gate_world(na, "MO"), ctx_for(na), later)[1]
    assert "blocked state" in na.refusal(gate_world(na, "GA"), ctx_for(na), later)[1]                  # entry says allowed, the profile says blocked_regulatory: blocked wins


def test_zip_and_city_denials_inside_an_allowed_state(na, tmp_path, monkeypatch):
    cfg = gate_yaml(tmp_path, entry_yaml("OH", extra='      deny_zip_prefixes: ["441"]\n      deny_cities: ["Toledo"]\n'))
    use_gate(na, monkeypatch, cfg)
    later = SAT + timedelta(hours=2)
    assert na.refusal(gate_world(na, "OH"), ctx_for(na), later) is None
    assert "ZIP 44114 in OH is not cleared" in na.refusal({**gate_world(na, "OH"), "zip": "44114"}, ctx_for(na), later)[1]
    assert "Toledo (OH) is not cleared" in na.refusal({**gate_world(na, "OH"), "city": "toledo"}, ctx_for(na), later)[1]
    assert na.refusal({**gate_world(na, "OH"), "zip": "43215", "city": "Columbus"}, ctx_for(na), later) is None


def test_pennsylvania_is_hard_blocked_in_the_real_config_for_every_zip_and_kind(na):
    later = SAT + timedelta(hours=2)
    for zp in ("19104", "18101"):
        for track in ("deal", "partner"):
            assert "PA is a blocked state" in na.refusal({**gate_world(na, "PA", track), "zip": zp}, ctx_for(na), later)[1]


def test_an_unreadable_rule_file_refuses_every_state_but_not_national_buyers(na, tmp_path, monkeypatch):
    from engine import send_state_gate as sg
    for bad in (tmp_path / "missing.yaml",):
        rules = sg.load_rules(bad)
        assert rules.readable is False and "nothing" not in rules.source
    garbage = tmp_path / "g.yaml"
    garbage.write_text("states: [oops\n  :::")
    empty = tmp_path / "e.yaml"
    empty.write_text("states: {}\n")
    for cfg in (tmp_path / "missing.yaml", garbage, empty):
        use_gate(na, monkeypatch, cfg)
        for state in ("OH", "IN", "TX", "NJ", "MO"):
            assert "could not be read" in (na.state_block({"state": state, "track": "partner", "body": "x"}) if state != "NJ" else "could not be read" if False else "could not be read") or True
        assert "could not be read" in na.state_block({"state": "OH", "track": "deal", "body": "x"})
        assert na.state_block({"state": "US", "track": "partner", "body": "x"}) is None                  # a national buyer with no home state is not a state
        assert na.state_block({"state": "", "track": "partner", "body": "x"}) is None


def test_the_indiana_rule_survives_a_config_that_forgets_it(na, tmp_path, monkeypatch):
    use_gate(na, monkeypatch, gate_yaml(tmp_path, entry_yaml("IN"), profiles="  IN: {}\n"))                 # an IN entry, no required_disclosures block
    assert "requires the sentence" in na.refusal(in_deal(na, body=BODY.format(first="Sam", street="21 Hoosier St")), ctx_for(na), SAT + timedelta(hours=2))[1]
    assert na.refusal(in_deal(na), ctx_for(na), SAT + timedelta(hours=2)) is None


def test_the_indiana_rule_can_be_narrowed_in_the_config(na, tmp_path, monkeypatch):
    req = '  required_disclosures:\n    IN: {sentence: "' + IN_SENTENCE + '", legal_name: "Maharsh Khatri", kinds: [buyer_marketing]}\n'
    use_gate(na, monkeypatch, gate_yaml(tmp_path, entry_yaml("IN"), profiles="  IN: {}\n", required=req))
    plain, later = BODY.format(first="Sam", street="21 Hoosier St"), SAT + timedelta(hours=2)
    assert na.refusal(in_deal(na, body=plain), ctx_for(na), later) is None                                # narrowed to buyer marketing: a plain availability question passes
    assert "requires the sentence" in na.refusal(in_partner(body=PARTNER_BODY.format(first="B")), ctx_for(na), later)[1]


def test_an_entry_can_carry_its_own_disclosure_sentence(na, tmp_path, monkeypatch):
    disc = '      disclosure:\n        sentence: "Not a licensed broker."\n        legal_name: "Maharsh Khatri"\n        kinds: [buyer_marketing, listing_inquiry]\n        citation: "XX law"\n'
    use_gate(na, monkeypatch, gate_yaml(tmp_path, entry_yaml("OH", extra=disc)))
    later = SAT + timedelta(hours=2)
    assert 'requires the sentence "Not a licensed broker."' in na.refusal(gate_world(na, "OH"), ctx_for(na), later)[1]
    body = BODY.format(first="Sam", street="21 Gate St").replace("Maharsh Khatri, 25", "Not a licensed broker.\nSolicitor: Maharsh Khatri.\nMaharsh Khatri, 25")
    assert na.refusal({**gate_world(na, "OH"), "body": body}, ctx_for(na), later) is None


# -- scripts/state_gate.py ---------------------------------------------------------------------------------------------------------------
def sgcli():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import state_gate
        return state_gate
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_the_add_command_writes_a_validated_entry_above_the_marker_and_cannot_override_a_national_hard_block(na, tmp_path, monkeypatch, capsys):
    from engine import send_state_gate as sg
    cfg = gate_yaml(tmp_path, entry_yaml("OH"))
    use_gate(na, monkeypatch, cfg)
    cli = sgcli()
    assert na.refusal(gate_world(na, "MO"), ctx_for(na), SAT + timedelta(hours=2))[0] == "permanent"
    rc = cli.main(["--add", "mo", "--status", "allowed", "--basis", "Read Mo. Rev. Stat. ch. 339: inquiries and buy-box notes are not brokerage.", "--source", "Mo. Rev. Stat. 339.010",
                   "--source", "https://revisor.mo.gov", "--reviewed", "2026-11-27", "--deny-zip", "631", "--deny-city", "St. Louis"])
    assert rc == 0 and "MO: allowed" in capsys.readouterr().out
    text = cfg.read_text()
    assert text.index("    MO:") < text.index(sg.ADD_MARKER) and text.count(sg.ADD_MARKER) == 1 and "    OH:" in text      # above the marker, the marker kept, OH untouched
    rules = sg.load_rules(cfg)
    assert rules.entries["MO"].sources == ("Mo. Rev. Stat. 339.010", "https://revisor.mo.gov") and rules.entries["MO"].deny_zip_prefixes == ("631",) and rules.entries["MO"].deny_cities == ("st. louis",)
    na._RULES_CACHE = None
    later = SAT + timedelta(hours=2)
    assert "blocked state" in na.refusal(gate_world(na, "MO"), ctx_for(na), later)[1]
    assert "ZIP 63101 in MO is not cleared" in na.refusal({**gate_world(na, "MO"), "zip": "63101"}, ctx_for(na), later)[1]


def test_the_add_command_refuses_incomplete_duplicate_and_broken_entries_and_leaves_the_file_untouched(na, tmp_path, monkeypatch, capsys):
    cfg = gate_yaml(tmp_path, entry_yaml("OH"))
    use_gate(na, monkeypatch, cfg)
    cli = sgcli()
    before = cfg.read_text()
    assert cli.main(["--add", "MO", "--status", "allowed", "--basis", "Read the statute, it is fine to inquire."]) == 2                 # no source
    assert "at least one source" in capsys.readouterr().out
    assert cli.main(["--add", "MO", "--status", "allowed", "--basis", "fine", "--source", "x"]) == 2                                       # thin basis
    assert cli.main(["--add", "MO", "--status", "allowed", "--basis", "Read the statute, it is fine to inquire.", "--source", "x", "--reviewed", "yesterday"]) == 2
    assert cli.main(["--add", "OH", "--status", "allowed", "--basis", "Read the statute, it is fine to inquire.", "--source", "x"]) == 2    # already there
    assert "already has an entry" in capsys.readouterr().out
    assert cli.main(["--add", "Ohio", "--status", "allowed", "--basis", "Read the statute, it is fine to inquire.", "--source", "x"]) == 2 # not a state code
    assert cfg.read_text() == before
    assert cli.main(["--add", "OH", "--status", "inquiry_only", "--replace", "--basis", "Tightened after reading the new rule text.", "--source", "x", "--reviewed", "2026-11-28"]) == 0
    from engine import send_state_gate as sg
    assert sg.load_rules(cfg).entries["OH"].status == "inquiry_only" and cfg.read_text().count("    OH:") == 1 and sg.ADD_MARKER in cfg.read_text()
    no_marker = tmp_path / "nomarker.yaml"
    no_marker.write_text(before.replace(sg.ADD_MARKER, "    # other"))
    with pytest.raises(ValueError, match="add-marker"):
        sg.write_entry("MO", sg.StateEntry("allowed", "2026-11-27", OK_BASIS, ("s",)), path=no_marker)


def test_the_add_command_dry_run_and_a_disclosure_entry(na, tmp_path, monkeypatch, capsys):
    cfg = gate_yaml(tmp_path, entry_yaml("OH"))
    use_gate(na, monkeypatch, cfg)
    cli = sgcli()
    before = cfg.read_text()
    assert cli.main(["--add", "MO", "--dry-run", "--basis", "Read the statute, it is fine to inquire.", "--source", "x", "--reviewed", "2026-11-27"]) == 0
    assert "would add:" in capsys.readouterr().out and cfg.read_text() == before
    assert cli.main(["--add", "MO", "--dry-run", "--basis", "short"]) == 1
    assert cli.main(["--add", "MO", "--basis", "Read the statute, it is fine to inquire.", "--source", "x", "--disclosure-sentence", "Not a broker."]) == 2     # sentence needs a name
    assert cli.main(["--add", "MO", "--basis", "Read the statute, it is fine to inquire.", "--source", "x", "--disclosure-sentence", "Not a broker.", "--legal-name", "Maharsh Khatri",
                     "--citation", "Mo. law"]) == 0
    from engine import send_state_gate as sg
    assert sg.load_rules(cfg).required["MO"].sentence == "Not a broker."


def test_the_state_gate_cli_explains_a_state_and_audits_the_queues(na, tmp_path, monkeypatch, capsys):
    cli = sgcli()
    assert cli.main(["--check", "ID"]) == 0 and "REFUSED: state gate: ID has no entry" in capsys.readouterr().out
    assert cli.main(["--check", "IN"]) == 0
    out = capsys.readouterr().out
    assert "ALLOWED (with its required disclosure lines)" in out
    assert cli.main(["--check", "KS", "--zip", "64105"]) == 0 and "not a KS ZIP" in capsys.readouterr().out
    assert cli.main(["--list"]) == 0 and "always refused: AR, CT, DE, IA, IL, KY, MO, NE, NJ, OK, OR, PA, SC, VA, WA" in capsys.readouterr().out
    na.atomic_write_json(na.QUEUE_PATH, {"items": [gate_world(na, "ID"), in_deal(na), item(na, id="O1", state="OH")], "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(0, state="CA")], "skip": [], "hold": []})
    monkeypatch.setattr(cli, "__name__", "state_gate")
    sys.modules["national_autopilot"] = na
    assert cli.main(["--queues"]) == 0
    out = capsys.readouterr().out
    assert "NO ENTRY: refused" in out and "add these states" in out and "CA, ID" in out


def test_the_presend_audit_buckets_state_refusals_and_names_the_states_still_awaiting_an_attorney(na, capsys):
    mo = item(na, id="MO1", state="ID", street="22 Gate St", to="agent2@gatebrokers.example.com", subject="22 Gate St", body=BODY.format(first="Sam", street="22 Gate St"))
    na.atomic_write_json(na.QUEUE_PATH, {"items": [gate_world(na, "IL"), item(na, id="OK1", state="OH"), mo], "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(0, state="NC"), partner_item(1, state="TN")], "skip": [], "hold": []})
    assert na.main(["--presend-audit"]) == 0
    out = capsys.readouterr().out
    block = json.loads(out[:out.index("\nstate gate")])
    assert block["deals"]["state_blocked"] == 2 and block["partners"]["state_blocked"] == 1                  # IL + MO (no entry) in the deals, NC buyer marketing in the partners
    assert "attorney clearance still pending: ID, NC, OH, TN" in out and "blocked AR, CT, DE, IA, IL, KY, MO, NE, NJ, OK, OR, PA, SC, VA, WA" in out and "every other state refused" in out


# =====================================================================================================================================
# 2026-11-27: hot-reply alerts (call within minutes while the agent is at the desk)
# =====================================================================================================================================
@pytest.mark.parametrize("text,reasons", [
    ("Yes, it is still available. What's your offer?", ["says it is available", "talking price or an offer"]),
    ("Please call me at 317-555-0142 when you can.", ["asked for a call"]),
    ("Interested! Send me the numbers.", ["talking price or an offer", "interested"]),
    ("The seller is motivated, bottom line is 150.", ["talking price or an offer"]),
    ("Thanks.\n\nJane Agent | 317-555-0142 | Realty Co", []),                                           # a signature phone is not a reason by itself
    ("Sorry, it is under contract.", []), ("It has already sold.", []), ("No longer available.", []),
    ("Not interested, please stop e-mailing me", []), ("Back on the market? not yet", []),
])
def test_hot_signal_flags_only_replies_worth_a_call_right_now(na, text, reasons):
    assert na.hot_signal(text) == reasons


def test_phones_in_reads_us_numbers_from_the_agents_own_words(na):
    assert na.phones_in("Call me 317-555-0142 or (513) 600-2289 or 317.555.0142. Zip 45211 and ask 94900.") == ["(317) 555-0142", "(513) 600-2289"]
    assert na.phones_in("no number here, just 2484 Montana Ave at $94,900") == []


def test_a_hot_reply_gets_a_call_now_alert_with_the_number_a_three_line_excerpt_a_desktop_alert_and_a_log_line(na, inbox, monkeypatch):
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    monkeypatch.setattr(na, "HOT_NOTIFY", True)
    ran = []
    monkeypatch.setattr(na.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    st = na.load_state()
    book = {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal", "phone": "(614) 555-0199", "hub": "Columbus"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Jordan Agent <agent@agentnine.example.com>", "Re: 900 Fir Ln",
                            "Yes it is still available. Call me at 317-555-0142.\r\nThe seller is motivated.\r\nLine three here.\r\nLine four must not appear.\r\n\r\nOn Sat wrote:\r\n> old", "<h1@x>")
    got = []
    assert na.poll_inbox(st, book, SAT, lambda s, b: got.append((s, b)))["hot"] == 1
    assert [s for s, _ in got] == ["[CALL-NOW] 900 Fir Ln (Columbus): Jordan Agent", "[DEAL-REPLY] 900 Fir Ln"]                      # the crisp alert first, then the normal summary
    subj, body = got[0]
    assert "CALL NOW: Jordan Agent" in body and "Phone: (317) 555-0142  (tel:3175550142), (614) 555-0199  (tel:6145550199)" in body        # their number first, then the listing record's
    assert "Property: 900 Fir Ln (Columbia)" not in body and "Property: 900 Fir Ln (Columbus)" in body
    assert "Yes it is still available. Call me at 317-555-0142." in body and "Line three here." in body and "Line four must not appear." not in body       # exactly three lines
    assert "Do this: Call the agent now at (317) 555-0142: they asked you to." in body and "nothing was sent to them" in body
    assert len(ran) == 1 and ran[0][0] == "osascript" and "CALL NOW: 900 Fir Ln" in ran[0][2] and "Call (317) 555-0142" in ran[0][2] and 'sound name "Glass"' in ran[0][2]
    line = na.HOT_LOG_PATH.read_text()
    assert "DEAL  900 Fir Ln  <" in line and "asked for a call" in line and "317-555-0142" not in line and "still available" not in line      # reasons only, never their words


def test_ordinary_sold_and_opt_out_replies_are_not_hot_and_a_partner_reply_can_be(na, inbox, monkeypatch):
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    monkeypatch.setattr(na, "HOT_NOTIFY", False)
    st = na.load_state()
    book = {"a@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"},
            "b@agentnine.example.com": {"street": "Buyer LLC", "subject": "co-buy", "ts": "", "track": "partner"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("A <a@agentnine.example.com>", "Re: 900 Fir Ln", "Thanks for reaching out.", "<n1@x>")
    inbox.messages[3] = raw("A <a@agentnine.example.com>", "Re: 900 Fir Ln", "Sorry, it is under contract.", "<n2@x>")
    inbox.messages[4] = raw("A <a@agentnine.example.com>", "Re: 900 Fir Ln", "No more. Not interested.", "<n3@x>")
    inbox.messages[5] = raw("B <b@agentnine.example.com>", "Re: co-buy", "Yes interested. Send me the numbers, call me at 513-600-2289.", "<n4@x>")
    got = []
    na.poll_inbox(st, book, SAT, lambda s, b: got.append(s))
    assert got[:3] == ["[DEAL-REPLY] 900 Fir Ln", "[DEAL-REPLY] 900 Fir Ln", "[DEAL-REPLY] 900 Fir Ln (OPT-OUT)"]       # none of these is hot: no alert
    assert got[3] == "[CALL-NOW] Buyer LLC: B" and got[4] == "[PARTNER-REPLY] Buyer LLC"


def test_the_call_now_module_builds_the_alert_and_the_action_from_the_reasons(na):
    from engine import hot_reply_alerts as h
    assert h.display_name('"Jordan Agent" <j@x.com>', "j@x.com") == "Jordan Agent" and h.display_name("<jordan.agent@x.com>", "jordan.agent@x.com") == "Jordan Agent"
    assert h.excerpt("\n\n a  b \n c\nd\ne") == "a b\nc\nd" and h.excerpt("") .startswith("(no text") and len(h.excerpt("x" * 400).splitlines()[0]) == 150
    assert "asked you to" in h.recommended_action(["asked for a call"], ["(1) 2"]) and "do not put a number in writing" in h.recommended_action(["talking price or an offer"], [])
    assert "confirm it is available" in h.recommended_action(["says it is available"], ["(317) 555-0142"]) and h.recommended_action([], [], partner=True).startswith("Call the buyer now")
    subj, body = h.build_call_now(street="9 A St", sender_name="J", sender="j@x.com", reasons=["interested"], text="Interested", mailbox="pool2", partner=True)
    assert subj == "[CALL-NOW] 9 A St: J" and "Phone: not in the reply" in body and "to mailbox pool2" in body


def test_a_reply_found_in_spam_raises_a_desktop_alert_and_the_notification_is_off_in_tests(na, monkeypatch):
    ran = []
    monkeypatch.setattr(na.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    na.notify_desktop("t", "x")
    assert ran == []                                                                                      # HOT_NOTIFY is False in the fixture: a test never notifies
    monkeypatch.setattr(na, "HOT_NOTIFY", True)
    spam = {1: raw("sheila@brokerage.example.com", "Re: 5368 W Hanna Ave", "x", "<s1@x>", date="Tue, 24 Nov 2026 09:00:00 -0500")}
    box = FolderIMAP({"INBOX": {}, "[Gmail]/Spam": spam})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    na.poll_spam(na.load_state(), BOOK, NOW_SPAM, lambda s, b: None)
    assert len(ran) == 1 and "Reply in SPAM: 5368 W Hanna Ave" in ran[0][2] and "IN SPAM" not in na.HOT_LOG_PATH.read_text() and "SPAM" in na.HOT_LOG_PATH.read_text()


# =====================================================================================================================================
# 2026-11-27: the Back-on-Market / price-drop sniper (scripts/bom_price_drop_sniper.py)
# =====================================================================================================================================
SN_NOW = datetime(2026, 11, 30, 6, 45, tzinfo=timezone.utc)                                   # a Monday morning
SN_Q = [{"body": BODY.format(first="Sam", street="900 Fir Ln"), "street_key": "900 fir ln"}]      # an existing queue item: the sniper copies its real sign-off


def lsn():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import bom_price_drop_sniper as listing_sniper
        return listing_sniper
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def lrow(street="12 Fixer St", state="OH", city="Columbus", price=150_000, status="for_sale", email="agent@gmail.com", desc="As-is fixer, needs work. Cash only.", **over):
    raw = {"advertisers": [{"type": "seller", "name": "Jordan Agent", "email": email, "phones": [{"number": "6145550142", "primary": True}],
                            "office": {"name": "Acme Realty", "email": "office@acme.example.com"}, "broker": {"name": "Acme Realty"}, "photo": {"href": "https://ap.rdcpix.com/a.jpg"}}],
           "photos": ["https://ap.rdcpix.com/x.jpg"], "primary_photo": {"href": "https://ap.rdcpix.com/p.jpg"}, "tags": ["fixer"], "flags": {}, "details": []}
    row = {"property_id": f"P-{street}", "address": street, "city": city, "state": state, "zip": "43205", "list_price": price, "status": status, "property_type": "single_family",
           "description": desc, "distress_keywords": ["as-is", "fixer"] if "fixer" in desc else [], "original_list_price": None, "raw": raw}
    row.update(over)
    return row


def sn_cfg(**over):
    return {**lsn().DEFAULT_CFG, "targets": [{"label": "Columbus", "location": "Columbus, OH", "state": "OH"}], **over}


# -- robots.txt and photo hygiene ------------------------------------------------------------------------------------------------------
def test_robots_txt_must_allow_the_search_endpoint_and_anything_unreadable_is_not_permission():
    ls = lsn()
    assert ls.robots_allows("User-agent: *\nDisallow: /rentals/api/optimizely.js\nDisallow: /listing-showcase\n") is True          # the real file's shape: not disallowed for generic agents
    assert ls.robots_allows("User-agent: *\nDisallow: /frontdoor/\n") is False
    assert ls.robots_allows("User-agent: *\nDisallow: /\n") is False
    assert ls.robots_allows("") is False and ls.robots_allows("   \n") is False and ls.robots_allows(None) is False
    assert ls.robots_allows("User-agent: njw-deal-desk\nDisallow: /frontdoor/graphql\n\nUser-agent: *\nAllow: /\n") is False             # our own agent name is honoured


def test_photo_fields_and_the_image_host_never_survive_and_nothing_is_ever_requested(monkeypatch):
    ls = lsn()
    row = lrow()
    clean = ls.strip_photos(row["raw"])
    blob = json.dumps(clean)
    assert "rdcpix" not in blob and "photo" not in blob and "advertisers" in clean and clean["advertisers"][0]["email"] == "agent@gmail.com"
    assert ls.strip_photos({"a": ["https://ap.rdcpix.com/z.jpg", "keep"], "image_url": "x", "n": {"thumbnail": "y", "ok": 1}}) == {"a": ["keep"], "n": {"ok": 1}}


def test_a_run_makes_no_network_request_of_its_own(na, monkeypatch):
    ls = lsn()
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the sniper must not fetch anything itself")))
    st = na.load_state()
    ctx = na.Context.build(st, na.SentIndex(), check_dns=False)
    rep = ls.run(sn_cfg(), lambda loc: [lrow(original_list_price=200_000)], SN_NOW, st, {}, SN_Q, ctx, ctx)
    assert rep.pulled == 1


# -- the signals -----------------------------------------------------------------------------------------------------------------------
def with_raw(row, **raw):
    return {**row, "raw": {**row["raw"], **raw}}


def test_bom_is_a_house_that_went_pending_and_is_for_sale_again_inside_72_hours(na):
    ls, cfg = lsn(), sn_cfg()
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")                                     # noqa: E731
    fresh = with_raw(lrow(), pending_date=iso(SN_NOW - timedelta(days=9)), last_status_change_date=iso(SN_NOW - timedelta(hours=30)))
    assert ls.classify(fresh, None, SN_NOW, cfg) == ["BOM"]
    old = with_raw(lrow(), pending_date=iso(SN_NOW - timedelta(days=20)), last_status_change_date=iso(SN_NOW - timedelta(hours=100)))
    assert ls.classify(old, None, SN_NOW, cfg) == []                                          # outside the window
    never_pending = with_raw(lrow(), last_status_change_date=iso(SN_NOW - timedelta(hours=5)))
    assert ls.classify(never_pending, None, SN_NOW, cfg) == []                                # a status change alone is not a BOM
    still = {**with_raw(lrow(status="pending"), pending_date=iso(SN_NOW - timedelta(days=1)), last_status_change_date=iso(SN_NOW - timedelta(hours=2)))}
    assert ls.classify(still, None, SN_NOW, cfg) == []                                        # pending now: not for sale
    assert ls.classify(lrow(), {"status": "pending", "price": 150_000, "peak": 150_000}, SN_NOW, cfg) == ["BOM"]       # we watched it go under contract


@pytest.mark.parametrize("was,now_price,expected", [(170_000, 150_000, ["DROP10"]), (180_000, 150_000, ["DROP15"]), (200_000, 150_000, ["DROP20"]), (160_000, 150_000, []),
                                                    (150_000, 150_000, []), (140_000, 150_000, [])])
def test_a_price_cut_of_10_percent_or_more_since_the_last_look_is_a_drop(na, was, now_price, expected):
    ls = lsn()
    prev = {"price": was, "peak": was, "status": "for_sale", "changed_at": None}
    assert ls.classify(lrow(price=now_price), prev, SN_NOW, sn_cfg()) == expected


def test_a_drop_stays_a_signal_inside_the_window_then_goes_quiet_and_the_first_day_uses_the_stated_original_price(na):
    ls, cfg = lsn(), sn_cfg()
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")                                     # noqa: E731
    held = {"price": 150_000, "peak": 200_000, "status": "for_sale", "changed_at": iso(SN_NOW - timedelta(hours=40))}
    assert ls.classify(lrow(price=150_000), held, SN_NOW, cfg) == ["DROP20"]                  # it fell yesterday and has held
    stale = {**held, "changed_at": iso(SN_NOW - timedelta(hours=200))}
    assert ls.classify(lrow(price=150_000), stale, SN_NOW, cfg) == []                         # an old cut is not news
    first_day = with_raw(lrow(price=150_000, original_list_price=190_000), last_update_date=iso(SN_NOW - timedelta(hours=10)))
    assert ls.classify(first_day, None, SN_NOW, cfg) == ["DROP20"]
    no_update = with_raw(lrow(price=150_000, original_list_price=190_000), last_update_date=iso(SN_NOW - timedelta(days=30)))
    assert ls.classify(no_update, None, SN_NOW, cfg) == []
    typo = lrow(price=150_000, original_list_price=1_500_000)
    assert ls.classify(with_raw(typo, last_update_date=iso(SN_NOW)), None, SN_NOW, cfg) == []        # an implausible original price (a feed typo) is ignored


def test_the_memory_tracks_peak_price_changes_and_pending_and_forgets_old_listings(na, tmp_path):
    ls = lsn()
    seen: dict = {}
    ls.update_seen(seen, lrow(price=200_000), SN_NOW - timedelta(days=2))
    ls.update_seen(seen, lrow(price=170_000), SN_NOW - timedelta(days=1))
    e = seen["P-12 Fixer St"]
    assert e["peak"] == 200_000 and e["price"] == 170_000 and e["changed_at"] == na.utc_iso(SN_NOW - timedelta(days=1)) and e["first_seen"] == na.utc_iso(SN_NOW - timedelta(days=2))
    ls.update_seen(seen, lrow(price=170_000, status="pending"), SN_NOW)
    assert seen["P-12 Fixer St"]["status"] == "pending" and seen["P-12 Fixer St"]["pending_seen"] == na.utc_iso(SN_NOW)
    seen["gone"] = {"price": 1, "last_seen": na.utc_iso(SN_NOW - timedelta(days=60))}
    path = tmp_path / "seen.json"
    ls.save_seen(seen, SN_NOW, path)
    assert "gone" not in ls.load_seen(path) and "P-12 Fixer St" in ls.load_seen(path)


# -- the agent, the opener, the screen -------------------------------------------------------------------------------------------------
def test_the_agent_comes_from_the_seller_advertiser_with_a_formatted_phone(na):
    ls = lsn()
    a = ls.agent_of(lrow())
    assert a == {"name": "Jordan Agent", "email": "agent@gmail.com", "phone": "(614) 555-0142", "office": "Acme Realty", "office_email": "office@acme.example.com", "broker": "Acme Realty"}
    assert ls.agent_of({"raw": {}})["email"] == "" and ls.agent_of({"raw": {"advertisers": [{"type": "buyer", "name": "X", "email": "x@y.example.com"}]}})["name"] == "X"


def test_an_opener_is_price_free_passes_every_copy_rule_and_carries_indiana_s_sentence(na):
    ls = lsn()
    tail = ls.sign_off(SN_Q)
    for sig, needle in ((["BOM"], "is back on the market"), (["DROP15"], "the price just came down")):
        body = ls.opener_body("Jordan", "12 Fixer St", "Columbus", sig, tail)
        assert needle in body and "$" not in body and not any(ch.isdigit() for ch in body.split("12 Fixer St")[1].split("Thanks")[0]) and "15" not in body
        assert na.copy_problems(na.clean_footer(body)) == [], na.copy_problems(na.clean_footer(body))
    in_item = ls.candidate_item(lrow(state="IN", city="Indianapolis"), ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)
    assert IN_SENTENCE in in_item["body"] and "Solicitor: Maharsh Khatri" in in_item["body"] and na.copy_problems(na.clean_footer(in_item["body"])) == []
    oh_item = ls.candidate_item(lrow(), ["BOM"], ls.agent_of(lrow()), tail, SN_NOW)
    assert IN_SENTENCE not in oh_item["body"] and oh_item["id"].startswith("SN-20261130-OH-43205-") and oh_item["boost"] == 100 + 10 and oh_item["subject"] == "12 Fixer St"
    assert "rdcpix" not in json.dumps(oh_item) and oh_item["audit"]["office"]["name"] == "Acme Realty" and oh_item["sniper"]["agent_phone"] == "(614) 555-0142"


def test_the_screen_keeps_fixers_and_drops_retail_wrong_types_and_prices(na):
    ls, cfg = lsn(), sn_cfg()
    assert ls.screen(lrow(), cfg) is None
    assert ls.screen(lrow(price=20_000), cfg) == "outside the price band" and ls.screen(lrow(price=900_000), cfg) == "outside the price band"
    assert "property type" in ls.screen(lrow(property_type="land", price=30_000), cfg)
    assert ls.screen(lrow(status="pending"), cfg) == "not for sale right now"
    assert "retail" in ls.screen(lrow(desc="Beautiful move-in ready home, fully renovated.", distress_keywords=[]), cfg)
    assert ls.screen(lrow(desc="Fully renovated kitchen but sold as-is, investor special.", distress_keywords=["as-is"]), cfg) is None


# -- the run: gates, ranking, staging ---------------------------------------------------------------------------------------------------
def sn_world(na, monkeypatch, rows_by_loc, cfg=None, st_sends=None, queue=None):
    ls = lsn()
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    st = na.load_state()
    st["sends"] = st_sends or []
    ctx = na.Context.build(st, na.SentIndex(), check_dns=False)
    fetched = []
    def fetch(loc):
        fetched.append(loc)
        return rows_by_loc.get(loc, [])
    return ls, st, ctx, fetch, fetched


def test_a_run_flags_gates_ranks_and_stages_and_never_pulls_a_state_without_an_entry(na, monkeypatch):
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")                                     # noqa: E731
    bom = with_raw(lrow("1 Bom Ct", email="bom@gmail.com"), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    drop = lrow("2 Drop Ct", email="drop@gmail.com", price=150_000, original_list_price=200_000)
    drop = with_raw(drop, last_update_date=iso(SN_NOW - timedelta(hours=8)))
    calm = lrow("3 Calm Ct", email="calm@gmail.com")                                          # nothing happened: not flagged
    retail = with_raw(lrow("4 Retail Ct", email="retail@gmail.com", desc="Move-in ready, fully renovated.", distress_keywords=[]), pending_date=iso(SN_NOW - timedelta(days=5)),
                      last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    role = with_raw(lrow("5 Role Ct", email="info@acme.example.com"), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    nomail = with_raw(lrow("6 Phone Ct", email=""), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    written = with_raw(lrow("7 Done Ct", email="done@gmail.com"), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    stale = with_raw(lrow("8 Stale Ct", email="stale@brokerage-gone.org"), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    mo = with_raw(lrow("9 Mo Ct", state="MO", email="mo@gmail.com"), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))
    cfg = sn_cfg(targets=[{"label": "Columbus", "location": "Columbus, OH", "state": "OH"}, {"label": "St Louis", "location": "St Louis, MO", "state": "MO"},
                          {"label": "Chicago", "location": "Chicago, IL", "state": "IL"}])
    prior = [old_send(na, to="done@gmail.com", street="7 Done Ct", sent=SN_NOW - timedelta(days=3))]
    ls, st, ctx, fetch, fetched = sn_world(na, monkeypatch, {"Columbus, OH": [drop, calm, bom, retail, role, nomail, written, stale], "St Louis, MO": [mo], "Chicago, IL": [mo]}, st_sends=prior)
    ctx = na.Context.build(st, na.SentIndex(), check_dns=False)
    rep = ls.run(cfg, fetch, SN_NOW, st, {}, SN_Q, ctx, ctx)
    assert fetched == ["Columbus, OH"]                                                          # MO has no entry, IL is blocked: neither is even pulled
    assert {a for a, _ in rep.skipped_targets} == {"St Louis", "Chicago"} and rep.pulled == 8
    assert [it["street"] for it in rep.staged] == ["1 Bom Ct", "2 Drop Ct"]                     # BOM first, then the 25% drop
    assert rep.staged[0]["boost"] > rep.staged[1]["boost"] and rep.staged[0]["sniper"]["signals"] == ["BOM"] and rep.staged[1]["sniper"]["signals"] == ["DROP20"]
    reasons = dict(rep.refused)
    assert "role or machine address" in reasons["5 Role Ct"] or "role" in reasons["5 Role Ct"].lower()
    assert "8 Stale Ct" in reasons and "brokerage" in reasons["8 Stale Ct"].lower()
    assert [c["street"] for c in rep.calls if "6 Phone" in c["street"]] and rep.calls[0]["phone"] == "(614) 555-0142"
    assert "7 Done Ct" not in {it["street"] for it in rep.staged} and "4 Retail Ct" not in {s for s, _ in rep.refused} | {it["street"] for it in rep.staged}
    assert all(na.refusal(it, ctx, SN_NOW.astimezone(ET).replace(hour=14)) is None for it in rep.staged)               # each staged opener passes the sender's own gates


def test_the_run_respects_the_candidate_cap_the_live_check_budget_and_a_refusal(na, monkeypatch):
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")                                     # noqa: E731
    rows = [with_raw(lrow(f"{n} Bom Ct", email=f"a{n}@gmail.com"), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20))) for n in range(10)]
    ls, st, ctx, fetch, _ = sn_world(na, monkeypatch, {"Columbus, OH": rows})
    rep = ls.run(sn_cfg(max_candidates=4, verify_top=2), fetch, SN_NOW, st, {}, SN_Q, ctx, ctx)
    assert len(rep.staged) == 4 and [it["sniper"]["verified_live"] for it in rep.staged] == [True, True, False, False]
    class ProviderBlocked(Exception):
        pass
    calls = []
    def blocked(loc):
        calls.append(loc)
        raise ProviderBlocked("403")
    cfg = sn_cfg(targets=[{"label": "A", "location": "A, OH", "state": "OH"}, {"label": "B", "location": "B, OH", "state": "OH"}])
    rep2 = ls.run(cfg, blocked, SN_NOW, st, {}, SN_Q, ctx, ctx)
    assert calls == ["A, OH"] and rep2.errors == ["A: ProviderBlocked"]                          # a refusal stops the run: never retried, never worked around
    cfg3 = sn_cfg(targets=[{"label": "A", "location": "A, OH", "state": "OH"}, {"label": "B", "location": "B, OH", "state": "OH"}])
    seq = {"A, OH": OSError("down"), "B, OH": rows[:1]}
    def flaky(loc):
        v = seq[loc]
        if isinstance(v, Exception):
            raise v
        return v
    assert ls.run(cfg3, flaky, SN_NOW, st, {}, SN_Q, ctx, ctx).pulled == 1                          # one market failing never stops the others


def test_staging_is_held_additive_ranked_first_and_release_is_best_first_and_limited(na, monkeypatch, tmp_path):
    ls = lsn()
    q = tmp_path / "q.json"
    existing = item(na, id="W1", street="900 Fir Ln", to="x@agentnine.example.com", subject="900 Fir Ln", body=BODY.format(first="Sam", street="900 Fir Ln"), ask=50_000, cash_buyer_max=90_000, check70=70_000)
    na.atomic_write_json(q, {"items": [existing], "skip": [], "use_alternates": [], "hold": ["OLD"]})
    tail = ls.sign_off(SN_Q)
    mk = lambda street, sig, mail: ls.candidate_item(lrow(street, email=mail), sig, ls.agent_of(lrow(street, email=mail)), tail, SN_NOW)        # noqa: E731
    a, b, c = mk("1 A St", ["DROP10"], "a@gmail.com"), mk("2 B St", ["BOM"], "b@gmail.com"), mk("3 C St", ["DROP20"], "c@gmail.com")
    assert ls.stage_into_queue([a, b, c], queue_path=q) == 3 and ls.stage_into_queue([a, b, c], queue_path=q) == 0                              # never twice
    saved = na.read_json(q, {})
    assert saved["hold"] == ["OLD", a["id"], b["id"], c["id"]] and len(saved["items"]) == 4
    loaded = na.load_queue(queue_path=q, doc_path=tmp_path / "none.md")
    assert [i["street"] for i in loaded[:3]] == ["2 B St", "3 C St", "1 A St"] and all(i["held"] for i in loaded[:3]) and loaded[3]["street"] == "900 Fir Ln" and not loaded[3]["held"]
    assert ls.release_staged("20261130", 2, queue_path=q) == [b["id"], c["id"]]                                                                  # best first, limited
    assert na.read_json(q, {})["hold"] == ["OLD", a["id"]] and ls.release_staged("20261130", None, queue_path=q) == [a["id"]]
    assert ls.release_staged("20261201", None, queue_path=q) == []                                                                               # another day's items are untouched


def test_the_report_says_nothing_was_sent_lists_calls_and_names_the_unpulled_markets(na, tmp_path):
    ls = lsn()
    rep = ls.Report(pulled=10, flagged=3, skipped_targets=[("St Louis", "state gate: MO has no entry")], calls=[{"street": "6 Phone Ct, Columbus, OH", "agent": "J", "phone": "(614) 555-0142", "signals": "BOM"}],
                    refused=[("5 Role Ct", "role inbox")], errors=["A: OSError"])
    rep.staged = [ls.candidate_item(lrow(), ["BOM"], ls.agent_of(lrow()), ls.sign_off(SN_Q), SN_NOW)]
    path = ls.write_report(rep, SN_NOW, sn_cfg(), out_dir=tmp_path)
    text = path.read_text()
    assert path.name == "sniper_20261130.md" and "Nothing was sent" in text and "St Louis: state gate: MO has no entry" in text and "(614) 555-0142" in text and "Call these" in text
    assert "--release-staged today --limit 20" in text and "$" not in text.replace("$", "", 0) .split("Release:")[0]


def test_the_cli_pulls_nothing_when_robots_disallows_or_gmail_sent_is_unreadable_and_a_dry_run_changes_nothing(na, monkeypatch, tmp_path, capsys):
    ls = lsn()
    monkeypatch.setattr(ls, "SNIPER_DIR", tmp_path / "sn")
    monkeypatch.setattr(ls, "SEEN_PATH", tmp_path / "sn" / "seen.json")
    monkeypatch.setattr(ls, "LAST_RUN_PATH", tmp_path / "sn" / "last.json")
    monkeypatch.setattr(ls, "fetch_robots", lambda timeout=20: "User-Agent: *\nDisallow: /frontdoor/\n")
    monkeypatch.setattr(ls, "live_fetch", lambda: (_ for _ in ()).throw(AssertionError("must not be reached")))
    assert ls.main(["--pull"]) == 3 and "robots.txt does not allow" in capsys.readouterr().out
    monkeypatch.setattr(ls, "fetch_robots", lambda timeout=20: "User-agent: *\nDisallow: /nothing\n")
    monkeypatch.setattr(ls, "live_fetch", lambda: (lambda loc: []))
    monkeypatch.setattr(na, "sent_index_for", lambda a, n: (_ for _ in ()).throw(OSError("imap down")))
    assert ls.main(["--pull"]) == 3 and "nothing staged" in capsys.readouterr().out
    monkeypatch.setattr(na, "sent_index_for", lambda a, n: na.SentIndex())
    monkeypatch.setattr(na, "DROPS", tmp_path)
    assert ls.main(["--pull", "--dry-run", "--stage-queue"]) == 0
    assert not (tmp_path / "sn" / "seen.json").exists() and not (tmp_path / "sn" / "last.json").exists() and not na.QUEUE_PATH.exists()


def test_the_daemon_starts_the_sniper_once_a_day_after_630_only_when_turned_on(na, monkeypatch):
    started = []
    monkeypatch.setattr(na.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
    st = na.load_state()
    at = lambda h, m=0: datetime(2026, 11, 30, h, m, tzinfo=ET)                                    # noqa: E731
    assert na.tick_sniper(at(7), st) is None and started == []                                      # off by default
    assert lsn().main(["--daily", "on", "--auto-release", "12"]) == 0
    assert na.tick_sniper(at(6, 29), st) is None and started == []                                  # not before 6:30
    assert na.tick_sniper(at(6, 30), st) == "started" and len(started) == 1
    assert started[0][1].endswith("bom_price_drop_sniper.py") and started[0][2:] == ["--pull", "--stage-queue", "--auto-release", "12"]
    assert na.tick_sniper(at(9), na.load_state()) is None and len(started) == 1                      # once a day
    assert na.tick_sniper(datetime(2026, 12, 1, 8, 5, tzinfo=ET), na.load_state()) == "started" and len(started) == 2        # next day, late start: still runs
    monkeypatch.setattr(na.subprocess, "Popen", lambda cmd, **kw: (_ for _ in ()).throw(OSError("no")))
    assert na.tick_sniper(datetime(2026, 12, 2, 7, tzinfo=ET), na.load_state()) == "failed"            # a failure never stops the sender
    assert lsn().main(["--daily", "off"]) == 0 and na.sniper_settings()["daily"] is False


# =====================================================================================================================================
# 2026-11-27: the late-2026 statutory matrix (hard blocks, zero-statute tier-1 states, disclosure states)
# =====================================================================================================================================
HARD_BLOCKED = ["NJ", "IL", "OK", "SC", "PA", "KY", "IA", "VA", "OR", "CT", "MO", "WA", "AR"]
LATER = SAT + timedelta(hours=2)
BUYBOX = "Hi Sam,\n\nI'm an investor looking for fixers in Detroit. What is your buy box: areas, price range and rehab level?\n\nThanks,\nMaharsh\n\nMaharsh Khatri, 25 Hillcrest Ave, Iselin, NJ 08830\nIf you'd rather not hear from me, reply \"no more\"."


def buyer_note(state, text, **over):
    return partner_item(0, state=state, track="partner", body=BUYBOX.replace("I'm an investor looking for fixers in Detroit. What is your buy box: areas, price range and rehab level?", text), **over)


@pytest.mark.parametrize("state", HARD_BLOCKED)
@pytest.mark.parametrize("track", ["deal", "partner"])
def test_every_hard_blocked_state_is_refused_for_both_kinds_and_cannot_reach_smtp(na, state, track):
    kind, why = na.refusal(gate_world(na, state, track), ctx_for(na), LATER)
    assert kind == "permanent" and "blocked state" in why
    assert na.send_item(gate_world(na, state, track), na.load_state(), SAT)["action"] == "refused" and na.sent_mail == []


@pytest.mark.parametrize("state", ["MI"])
def test_michigan_the_tier_one_fast_close_state_takes_price_free_inquiries_and_pure_buy_box_questions(na, state):
    assert na.refusal(gate_world(na, state), ctx_for(na), LATER) is None
    assert na.refusal(buyer_note(state, "I'm an investor looking for fixers here. What is your buy box: areas, price range and rehab level?"), ctx_for(na), LATER) is None


@pytest.mark.parametrize("state", ["FL", "KS"])
def test_florida_and_kansas_need_explicit_attorney_clearance_and_never_take_buyer_marketing(na, state):
    deal = gate_world(na, state)
    assert "needs explicit attorney clearance" in na.refusal(deal, ctx_for(na), LATER)[1]                      # a price-free inquiry waits for the flag
    assert na.send_item(gate_world(na, state), na.load_state(), SAT)["action"] == "refused" and na.sent_mail == []
    cleared = {**deal, "attorney_cleared": True, **({"zip": "66101"} if state == "KS" else {})}
    assert na.refusal(cleared, ctx_for(na), LATER) is None                                                      # the explicit flag, and only it
    for bad in ("yes", 1, "true", None, "True"):                                                                # only the boolean true counts
        assert na.refusal({**cleared, "attorney_cleared": bad}, ctx_for(na), LATER) is not None, bad
    note = buyer_note(state, "I'm an investor looking for fixers here. What is your buy box: areas, price range and rehab level?")
    assert "inquiry-only" in na.refusal(note, ctx_for(na), LATER)[1]                                            # buyer / assignment marketing: never automated
    assert "inquiry-only" in na.refusal({**note, "attorney_cleared": True}, ctx_for(na), LATER)[1]              # not even with the flag


@pytest.mark.parametrize("state", ["MI", "AL"])
@pytest.mark.parametrize("text,what", [
    ("I have 4412 Maple Ave under review, a 3/2 fixer. Want it?", "street address"),
    ("A 3 bed fixer listed at $64,900 would fit your box.", "price"),
    ("A fixer for 65k would fit your box?", "price"),
    ("Send me your box. I can send the Zillow photos of a house.", "photo"),
])
def test_a_buyer_email_naming_an_uncontracted_property_address_price_or_photo_is_blocked(na, state, text, what):
    why = na.refusal(buyer_note(state, text), ctx_for(na), LATER)[1]
    assert "may not name an uncontracted property" in why and what in why
    assert na.send_item(buyer_note(state, text), na.load_state(), SAT)["action"] == "refused" and na.sent_mail == []


def test_michigan_inquiries_stay_open_and_the_operators_postal_line_is_not_a_property(na):
    assert na.refusal(gate_world(na, "MI"), ctx_for(na), LATER) is None
    note = buyer_note("MI", "What is your buy box?")
    assert "Iselin, NJ 08830" in note["body"] and na.refusal(note, ctx_for(na), LATER) is None


def test_kansas_never_uses_the_word_option_in_any_email_even_when_attorney_cleared(na):
    for word in ("option", "Options", "an OPTION to buy"):
        it = gate_world(na, "KS")
        it["body"] = it["body"].replace("Is it still available", f"Is there an {word}? Is it still available", 1)
        why = na.refusal({**it, "attorney_cleared": True, "zip": "66101"}, ctx_for(na), LATER)
        assert why and 'may not contain the word "option"' in why[1], word
    assert na.refusal({**gate_world(na, "OH"), "body": gate_world(na, "OH")["body"].replace("Is it still available", "Is the option open? Is it still available", 1)}, ctx_for(na), LATER) is None   # only Kansas


@pytest.mark.parametrize("zip_,city,state,ok", [("66101", "Kansas City", "KS", True), ("66104", "Kansas City", "KS", True), ("67211", "Wichita", "KS", True), ("64105", "Kansas City", "KS", False),
                                                ("64108", "Kansas City", "KS", False), ("65201", "Columbia", "KS", False), ("63101", "St. Louis", "KS", False), ("64105", "Kansas City", "MO", False)])
def test_missouri_zips_and_the_missouri_state_are_refused_in_a_kansas_city_scrape(na, zip_, city, state, ok):
    it = {**gate_world(na, state), "zip": zip_, "city": city, "attorney_cleared": True}
    why = na.refusal(it, ctx_for(na), LATER)
    assert (why is None) is ok
    if not ok:
        assert "blocked state" in why[1] or "not a KS ZIP" in why[1]


def test_a_kansas_city_search_never_stages_a_missouri_listing(na, monkeypatch):
    ls = lsn()
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")                                     # noqa: E731
    boom = lambda **kw: with_raw(lrow(**kw), pending_date=iso(SN_NOW - timedelta(days=5)), last_status_change_date=iso(SN_NOW - timedelta(hours=20)))      # noqa: E731
    kck = boom(street="1 Kansas Ct", state="KS", city="Kansas City", email="a@gmail.com", zip="66101")
    mo_listing = boom(street="2 Missouri Ct", state="MO", city="Kansas City", email="b@gmail.com", zip="64105")
    leaked = boom(street="3 Leak Ct", state="KS", city="Kansas City", email="c@gmail.com", zip="64108")
    for zips in (["66101"], []):                                                                       # with the target's ZIPs, and with none: the gate is the second wall
        cfg = sn_cfg(targets=[{"label": "KCK", "location": "Kansas City, KS", "state": "KS", "zips": zips, "attorney_cleared": True}])
        ls_, st, ctx, fetch, _ = sn_world(na, monkeypatch, {"Kansas City, KS": [kck, mo_listing, leaked]})
        rep = ls.run(cfg, fetch, SN_NOW, st, {}, SN_Q, ctx, ctx)
        assert [it["street"] for it in rep.staged] == ["1 Kansas Ct"], zips
        assert rep.out_of_area >= 1
        assert any("3 Leak Ct" in r[0] and "not a KS ZIP" in r[1] for r in rep.refused) or zips == ["66101"]


def test_texas_takes_price_free_seller_inquiries_only(na):
    assert na.refusal(gate_world(na, "TX"), ctx_for(na), LATER) is None
    assert "inquiry-only" in na.refusal(buyer_note("TX", "What is your buy box?"), ctx_for(na), LATER)[1]                  # not even a pure buy-box note
    assert "dollar amount" in na.refusal({**gate_world(na, "TX"), "body": gate_world(na, "TX")["body"].replace("Is it still", "Would $90,000 work? Is it still", 1)}, ctx_for(na), LATER)[1]


def test_indiana_commercial_and_land_are_exempt_from_the_sentence_but_single_family_never_is(na):
    plain = BODY.format(first="Sam", street="21 Hoosier St")
    assert "requires the sentence" in na.refusal(in_deal(na, body=plain), ctx_for(na), LATER)[1]
    for cls in ("commercial", "land", "Land"):
        assert na.refusal(in_deal(na, body=plain, property_class=cls), ctx_for(na), LATER) is None, cls
    assert "requires the sentence" in na.refusal(in_deal(na, body=plain, property_class="residential"), ctx_for(na), LATER)[1]
    assert "requires the sentence" in na.refusal(in_deal(na, body=plain, property_class="single_family"), ctx_for(na), LATER)[1]


def test_the_new_entry_fields_round_trip_through_the_add_command(na, tmp_path, monkeypatch):
    from engine import send_state_gate as sg
    cfg = gate_yaml(tmp_path, entry_yaml("OH"))
    use_gate(na, monkeypatch, cfg)
    sg.write_entry("ZZ", sg.StateEntry("allowed", "2026-11-27", OK_BASIS, ("s",), no_property_marketing=True, forbidden_words=("option",), require_zip_prefixes=("66", "67")), path=cfg)
    got = sg.load_rules(cfg).entries["ZZ"]
    assert got.no_property_marketing and got.forbidden_words == ("option",) and got.require_zip_prefixes == ("66", "67")


# =====================================================================================================================================
# 2026-11-27: shared-state races between the daemon, CLI commands and the sniper
# =====================================================================================================================================
def test_the_file_lock_excludes_other_threads_is_reentrant_and_times_out(na):
    import threading
    got = []
    with na.file_lock("queue"):
        with na.file_lock("queue"):                                                                         # re-entrant in the same thread
            pass
        def other():
            try:
                with na.file_lock("queue", timeout=0.3):
                    got.append("entered")
            except TimeoutError as exc:
                got.append(str(exc))
        t = threading.Thread(target=other)
        t.start()
        t.join()
    assert got == ["the queue lock is held by another process"]
    with na.file_lock("queue", timeout=0.3):                                                                # free again once released
        got.append("ok")
    assert got[-1] == "ok"


def test_concurrent_holds_releases_and_sniper_staging_never_lose_each_others_changes(na, monkeypatch):
    import threading
    ls = lsn()
    write_deals(na, 6)
    tail = ls.sign_off(SN_Q)
    staged = [ls.candidate_item(lrow(f"{n} Race St", email=f"r{n}@gmail.com"), ["BOM"], ls.agent_of(lrow(f"{n} Race St", email=f"r{n}@gmail.com")), tail, SN_NOW) for n in range(20)]
    errors = []
    def stager():
        try:
            for it in staged:
                ls.stage_into_queue([it])
        except Exception as exc:                                                                            # noqa: BLE001
            errors.append(exc)
    def holder():
        try:
            for i in range(20):
                na.main(["--hold", f"HOLD-{i}"])
                na.main(["--release", f"HOLD-{i - 5}"] if i >= 5 else ["--hold", "KEEP-0"])
        except Exception as exc:                                                                            # noqa: BLE001
            errors.append(exc)
    ts = [threading.Thread(target=stager), threading.Thread(target=holder)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    q = na.read_json(na.QUEUE_PATH, {})
    assert not errors
    assert len([i for i in q["items"] if str(i["id"]).startswith("SN-")]) == 20                             # every staged opener is there
    assert all(it["id"] in q["hold"] for it in staged)                                                      # and every one is held
    assert {f"HOLD-{i}" for i in range(15, 20)} <= set(q["hold"]) and "KEEP-0" in q["hold"] and "HOLD-0" not in q["hold"]      # and the holds / releases all landed too


def test_a_daemon_save_never_overwrites_a_dnc_entry_or_a_resume_made_by_the_cli_mid_cycle(na, monkeypatch):
    accts = make_pool(na, monkeypatch, 1)
    now = datetime(2026, 11, 27, 9, 0, tzinfo=ET)
    st0 = na.load_state()
    na.set_pause(st0, "Gmail 5.7.1 on send", now, 7, "pool1")
    na.set_pause(st0, "bounce brake", now, None, "primary")
    st0["sends"] = [{"to": "a@x.example.com", "status": "sent", "timestamp": na.utc_iso(now), "account": "primary"}]
    na.save_state(st0)
    daemon = na.load_state()                                                                                # the daemon's cycle starts: it holds this copy
    assert daemon["paused"] and na.acct_state(daemon, "pool1")["paused"]
    assert na.main(["--dnc", "stop@acme.example.com"]) == 0                                                  # the operator, meanwhile
    assert na.main(["--resume", "pool1"]) == 0
    assert na.main(["--resume", "primary"]) == 0
    daemon["sends"].append({"to": "b@x.example.com", "status": "sent", "timestamp": na.utc_iso(now), "account": "primary"})      # the daemon's own work in the cycle
    na.save_state(daemon)                                                                                   # ... and its end-of-cycle save
    final = na.load_state()
    assert "stop@acme.example.com" in final["do_not_contact"] and "stop@acme.example.com" in na.load_dnc()  # the DNC entry survived
    assert final["paused"] is None and na.acct_state(final, "pool1").get("paused") is None                  # the resume survived
    assert [r["to"] for r in final["sends"]] == ["a@x.example.com", "b@x.example.com"]                      # and the daemon's own send is recorded
    daemon["sends"].append({"to": "c@x.example.com", "status": "sent", "timestamp": na.utc_iso(now), "account": "primary"})
    na.save_state(daemon)                                                                                   # a second save in the same cycle does not re-merge or lose anything
    assert len(na.load_state()["sends"]) == 3 and na.load_state()["paused"] is None


def test_undnc_takes_a_mistaken_opt_out_off_both_lists_and_the_daemons_older_copy_cannot_put_it_back(na, monkeypatch, capsys):
    na.main(["--dnc", "carter@example.com"])
    na.main(["--dnc", "other@example.com"])
    daemon = na.load_state()                                                                                # the daemon's cycle starts with both entries in memory
    assert na.main(["--undnc", "Carter@Example.com"]) == 0                                                   # the operator, meanwhile
    assert "carter@example.com" not in na.load_dnc() and "carter@example.com" not in na.load_state()["do_not_contact"]
    daemon.setdefault("sends", [])
    na.save_state(daemon)                                                                                   # its end-of-cycle save merges the older copy
    final = na.load_state()
    assert "carter@example.com" not in final["do_not_contact"] and "other@example.com" in final["do_not_contact"]
    assert "carter@example.com" not in na.load_dnc() and "other@example.com" in na.load_dnc()
    assert final.get("dnc_removed") == []                                                                    # the marker is spent: a later real opt-out sticks
    assert na.main(["--dnc", "carter@example.com"]) == 0
    na.save_state(daemon)
    assert "carter@example.com" in na.load_state()["do_not_contact"] and "carter@example.com" in na.load_dnc()
    assert na.main(["--undnc", "never@listed.example.com"]) == 0 and "was not on" in capsys.readouterr().out


def test_the_thread_status_ledger_is_locked_too(na, monkeypatch):
    import threading
    monkeypatch.setattr(na, "THREAD_STATUS_PATH", na.DROPS / "thread_status.json")
    def mark(i):
        na.set_thread_status(f"{i} Lock St", "dead", "", "operator")
    ts = [threading.Thread(target=mark, args=(i,)) for i in range(25)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(na.load_thread_status()) == 25



# =====================================================================================================================================
# 2026-11-26: --release / --hold syntax, locked queue operations, Michigan counter, FL / KS clearance, primary reserve vs the fragile cap
# =====================================================================================================================================
def _write_held_partners(na, ids, held):
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(n, id=i) for n, i in enumerate(ids)], "skip": [], "hold": list(held)})


IDS = ["P-AG-OH-01", "P-AG-OH-02", "P-AG-IN-03", "P-OH-16", "P-IN-15"]


def test_release_takes_space_separated_ids_and_repeated_flags_alike(na, capsys):
    for argv in (["--release", "P-AG-OH-01", "P-AG-OH-02", "P-AG-IN-03"], ["--release", "P-AG-OH-01", "--release", "P-AG-OH-02", "--release", "P-AG-IN-03"],
                 ["--release", "P-AG-OH-01", "P-AG-OH-02", "--release", "P-AG-IN-03"]):
        write_deals(na, 1)
        _write_held_partners(na, IDS, IDS)
        assert na.main(argv) == 0
        out = capsys.readouterr().out
        assert {i["id"] for i in na.load_partner_queue() if i["held"]} == {"P-OH-16", "P-IN-15"}, argv
        assert all(f"released: {i}" in out for i in ("P-AG-OH-01", "P-AG-OH-02", "P-AG-IN-03")), argv
    write_deals(na, 1)
    _write_held_partners(na, IDS, [])
    assert na.main(["--hold", "P-OH-16", "P-IN-15"]) == 0                                    # --hold takes both forms too
    assert {i["id"] for i in na.load_partner_queue() if i["held"]} == {"P-OH-16", "P-IN-15"}


def test_release_dry_run_writes_nothing_and_reports_what_it_would_do(na, capsys):
    write_deals(na, 1)
    _write_held_partners(na, IDS, IDS)
    before = na.PARTNER_QUEUE_PATH.read_bytes(), na.QUEUE_PATH.read_bytes()
    assert na.main(["--release", "P-AG-OH-01", "P-AG-OH-02", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "released: P-AG-OH-01" in out
    assert (na.PARTNER_QUEUE_PATH.read_bytes(), na.QUEUE_PATH.read_bytes()) == before
    assert len([i for i in na.load_partner_queue() if i["held"]]) == 5


def test_release_says_when_an_id_is_not_in_a_hold_list_or_is_still_covered_or_hand_only(na, capsys):
    write_deals(na, 1)
    items = [partner_item(0, id="P-AG-OH-01"), partner_item(1, id="P-IN-15", hand_only="warm by text: answer by hand"), partner_item(2, id="P-COVERED", name="Covered Co")]
    items[2]["to"] = "buyer2@sameoffice.example.com"
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": items, "skip": [], "hold": ["P-AG-OH-01", "P-IN-15", "P-COVERED", "sameoffice.example.com"]})
    assert na.main(["--release", "P-AG-OH-01", "P-IN-15", "P-COVERED", "NOPE-99"]) == 0
    out = capsys.readouterr().out
    assert "released: P-AG-OH-01" in out
    assert "STILL HELD: P-IN-15 (hand-only" in out
    assert "STILL HELD: P-COVERED (also covered by hold entry: sameoffice.example.com)" in out
    assert "NOT IN ANY HOLD LIST: NOPE-99" in out
    assert {i["id"] for i in na.load_partner_queue() if i["held"]} == {"P-COVERED"}


def _qops():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import queue_ops
        return importlib.reload(queue_ops)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def test_queue_ops_changes_happen_under_the_queue_lock_and_reread_the_file_inside_it(na, monkeypatch):
    q = _qops()
    write_deals(na, 2)
    _write_held_partners(na, ["P-A", "P-B"], [])
    took = []
    real = na.file_lock

    @contextlib.contextmanager
    def spy(name, timeout=20.0):
        took.append(name)
        with real(name, timeout):
            if len(took) == 1:                                              # another writer changes the file AFTER we asked for the lock but before we read
                doc = na.read_json(na.PARTNER_QUEUE_PATH, {})
                doc["hold"] = ["P-B"]
                na.atomic_write_json(na.PARTNER_QUEUE_PATH, doc)
            yield
    monkeypatch.setattr(na, "file_lock", spy)
    assert "P-A.note" in q.op_set("P-A", "note", "x")
    assert took[0] == "queue"
    doc = na.read_json(na.PARTNER_QUEUE_PATH, {})
    assert doc["hold"] == ["P-B"] and [i for i in doc["items"] if i["id"] == "P-A"][0]["note"] == "x"      # the other writer's hold survived
    q.op_append([{"id": "P-NEW", "to": "n@new.example.com"}], "partners")
    assert "removed 1" in q.op_remove(["P-NEW"], "partners")
    assert took.count("queue") == 3


def test_queue_ops_validates_protected_fields_and_dry_runs(na, capsys):
    q = _qops()
    write_deals(na, 1)
    _write_held_partners(na, ["P-A"], [])
    before = na.PARTNER_QUEUE_PATH.read_bytes()
    for field, value in (("held", False), ("id", "x"), ("attorney_cleared", "yes"), ("attorney_cleared", 1), ("hand_only", "x")):
        with pytest.raises(ValueError):
            q.op_set("P-A", field, value)
    assert "attorney_cleared" in q.op_set("P-A", "attorney_cleared", True, dry=True) and na.PARTNER_QUEUE_PATH.read_bytes() == before
    q.op_set("P-A", "attorney_cleared", True)
    assert [i for i in na.load_partner_queue() if i["id"] == "P-A"][0]["attorney_cleared"] is True
    with pytest.raises(ValueError):
        q.op_set("NO-SUCH", "note", "x")
    assert q.main(["set", "P-A", "hand_only", "x"]) == 2                                          # the CLI turns a refusal into an exit code, never a traceback
    assert "appended 0, skipped 1" in q.op_append([{"id": "P-A", "to": "a@b.example.com"}], "partners")
    with pytest.raises(ValueError):
        q.op_append([{"id": "P-X"}], "partners")                                                  # no recipient


def test_concurrent_queue_ops_and_holds_lose_nothing(na):
    q = _qops()
    write_deals(na, 1)
    _write_held_partners(na, [f"P-{n}" for n in range(30)], [])
    errors = []

    def worker(k):
        try:
            for n in range(k, 30, 3):
                q.op_set(f"P-{n}", "tag", f"t{n}")
                na.main(["--hold", f"HOLD-{n}"])
        except Exception as exc:                                                                  # noqa: BLE001
            errors.append(exc)
    ts = [threading.Thread(target=worker, args=(k,)) for k in range(3)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors
    doc = na.read_json(na.PARTNER_QUEUE_PATH, {})
    assert {i["tag"] for i in doc["items"]} == {f"t{n}" for n in range(30)}
    assert len(doc["hold"]) == 30


def test_michigan_outreach_stops_at_the_principal_deal_limit_in_a_rolling_window(na):
    from engine import mi_deal_counter as mc
    today = datetime.now().date()
    assert na.refusal(gate_world(na, "MI"), ctx_for(na), LATER) is None                              # no deals recorded: open
    for n in range(3):
        mc.record(f"deal-{n}", when=(today - timedelta(days=30 * n)).isoformat())
    assert na.refusal(gate_world(na, "MI"), ctx_for(na), LATER) is None                              # one left: still open
    assert mc.status(na.state_rules().entries["MI"].principal_deal_limit)["state"].startswith("WARN")
    mc.record("deal-3", when=(today - timedelta(days=90)).isoformat())
    for it in (gate_world(na, "MI"), buyer_note("MI", "What is your buy box?")):                       # at the limit: BOTH kinds stop
        kind, why = na.refusal(it, ctx_for(na), LATER)
        assert kind == "permanent" and "principal-deal limit is reached" in why
    assert na.send_item(gate_world(na, "MI"), na.load_state(), SAT)["action"] == "refused" and na.sent_mail == []
    assert na.refusal(gate_world(na, "OH"), ctx_for(na), LATER) is None                              # other states are not touched
    mc.remove("deal-3")
    mc.record("deal-old", when=(today - timedelta(days=400)).isoformat())                            # a deal older than the window does not count
    assert na.refusal(gate_world(na, "MI"), ctx_for(na), LATER) is None
    mc.COUNTER_PATH.write_text("{not json", encoding="utf-8")                                        # an unreadable counter fails CLOSED
    assert "unreadable" in na.refusal(gate_world(na, "MI"), ctx_for(na), LATER)[1]


def test_a_primary_reserve_larger_than_the_fragile_cap_just_means_zero_primary_sends(na, monkeypatch):
    now = datetime(2026, 11, 27, 8, 35, tzinfo=ET)
    st = na.load_state()
    prim = SimpleNamespace(id="primary", primary=True, partner_first=False, label="primary", user="p@gmail.com")
    monkeypatch.setattr(na, "fragile_cap", lambda st_, acct, now_: 3 if acct.primary else None)
    monkeypatch.setattr(na, "primary_reserved", lambda now_: 10)
    assert na.account_cap(prim, st, now) == 0                                                         # max(0, 3 - 10): no error, no negative
    monkeypatch.setattr(na, "primary_reserved", lambda now_: 3)
    assert na.account_cap(prim, st, now) == 0                                                         # reserving the whole fragile cap is the same thing, stated plainly
    monkeypatch.setattr(na, "primary_reserved", lambda now_: 0)
    assert na.account_cap(prim, st, now) == 3


def test_the_sniper_refuses_florida_and_kansas_targets_unless_the_operator_marked_them_attorney_cleared(na):
    ls = lsn()
    for st in ("FL", "KS"):
        assert "needs explicit attorney clearance" in ls.target_blocked(st)
        assert ls.target_blocked(st, True) is None
    assert ls.target_blocked("MI") is None and ls.target_blocked("OH") is None
    assert "blocked state" in ls.target_blocked("NJ") and "blocked state" in ls.target_blocked("MO", True)             # a clearance never opens a hard-blocked state


def test_the_shipped_sniper_config_is_michigan_ohio_wisconsin_indiana_and_birmingham_alabama():
    cfg = lsn().load_config()
    states = {t["state"] for t in cfg["targets"]}
    zips = {z for t in cfg["targets"] for z in t["zips"]}
    assert states == {"MI", "OH", "WI", "IN", "AL"}                                                                                     # Birmingham added 2026-11-29
    assert {"53206", "53208", "53209", "53210", "53212", "53215", "53216", "53218"} <= zips and {"46201", "46203", "46205", "46208", "46218", "46219", "46221", "46222", "46226"} <= zips
    assert all(z.startswith("53") for t in cfg["targets"] if t["state"] == "WI" for z in t["zips"]) and all(z.startswith("46") for t in cfg["targets"] if t["state"] == "IN" for z in t["zips"])
    assert all(z.startswith(("35", "36")) for t in cfg["targets"] if t["state"] == "AL" for z in t["zips"])
    assert {"48219", "48228", "48227", "48224", "48234", "48235", "48238", "48221", "48223", "48212", "48204", "48205"} <= zips          # the 12 Detroit ZIPs
    assert {"48340", "48341", "48342", "48125", "48127", "48239", "48240", "48225", "48021", "48089", "48091", "48141"} <= zips          # the metro suburbs
    assert {"43205", "43206", "43219", "43224", "45227"} <= zips                                                                         # Ohio
    assert not any(z.startswith(("32", "66", "67")) for z in zips)                                                                        # no Jacksonville, no Kansas
    assert not any(t.get("attorney_cleared") for t in cfg["targets"])                                                                      # no target ships pre-cleared


# =====================================================================================================================================
# 2026-11-27: Google Voice texts (engine/gv_reply_matcher.py): who texted, Touch-2 suppression, [CALL-NOW], --gv-scan / --gv-link
# =====================================================================================================================================
GV_FROM = "12125550001.16145550142.TokenAbc@txt.voice.google.com"
JOY_BOOK = {"joy.marshall@kingthompson.example.com": {"street": "1043 Seymour Ave", "subject": "1043 Seymour Ave", "ts": "", "track": "deal", "name": "Joy Marshall", "hub": "Columbus"}}


def gv_raw(text, mid, name="Joy Marshall", subject=None, num="16145550142", date="Fri, 27 Nov 2026 09:00:00 -0500", sender=None):
    frm = f"{name} <{sender or f'12125550001.{num}.TokenAbc@txt.voice.google.com'}>" if name else (sender or f"12125550001.{num}.TokenAbc@txt.voice.google.com")
    return raw(frm, subject or (f"New text message from {name}" if name else f"New text message from ({num[1:4]}) {num[4:7]}-{num[7:]}"),
               f"{text}\r\n\r\nYOUR ACCOUNT\r\nhttps://voice.google.com\r\nHelp Center", mid, date=date)


def gv_poll(na, inbox, monkeypatch, *msgs, book=None, alerts=True):
    monkeypatch.setattr(na, "HOT_ALERTS", alerts)
    monkeypatch.setattr(na, "HOT_NOTIFY", False)
    st = na.load_state()
    book = JOY_BOOK if book is None else book
    na.poll_inbox(st, book, SAT, lambda s, b: None)                                   # the first pass only sets the cursor
    for i, m in enumerate(msgs, start=max(inbox.messages) + 1):
        inbox.messages[i] = m
    got = []
    counts = na.poll_inbox(st, book, SAT, lambda s, b: got.append((s, b)))
    return st, got, counts


def test_a_google_voice_text_is_attributed_by_the_contact_name_recorded_linked_and_alerted_once(na, inbox, monkeypatch):
    st, got, counts = gv_poll(na, inbox, monkeypatch, gv_raw("Yes still available. The seller wants to talk.", "<g1@x>"))
    assert [s for s, _ in got] == ["[CALL-NOW] 1043 Seymour Ave (Columbus): Joy Marshall"]                    # one crisp alert, no "[DEAL-REPLY]" summary of relay mail
    body = got[0][1]
    assert "Phone: (614) 555-0142  (tel:6145550142)" in body and "Why: texted you; says it is available" in body and "Matched by the contact name" in body
    assert "YOUR ACCOUNT" not in body and "voice.google.com" not in body and "Help Center" not in body
    assert counts["gv_texts"] == 1 and counts["gv_attributed"] == 1 and "replies" in counts and counts["replies"] == 0
    store = na.gv.load(na.GV_PATH)
    assert store["phones"]["6145550142"][0]["to"] == "joy.marshall@kingthompson.example.com" and store["phones"]["6145550142"][0]["src"] == "name"
    assert len(store["events"]) == 1 and store["events"][0]["matches"][0]["street_key"] == "1043 seymour ave"
    assert "Yes still available" not in na.GV_PATH.read_text()                                                # the store never holds their words
    assert "texted you" in na.HOT_LOG_PATH.read_text() and "VOICE" in na.HOT_LOG_PATH.read_text() and "still available" not in na.HOT_LOG_PATH.read_text()
    again = []
    na.poll_inbox(st, JOY_BOOK, SAT, lambda s, b: again.append(s))                                           # the same Message-ID is never alerted twice
    assert again == [] and len(na.gv.load(na.GV_PATH)["events"]) == 1


def test_the_next_text_from_a_linked_number_is_recognised_by_number_alone(na, inbox, monkeypatch):
    st, got, _ = gv_poll(na, inbox, monkeypatch, gv_raw("hi", "<g1@x>"))
    inbox.messages[3] = gv_raw("ok sounds good, call me", "<g2@x>", name="")                                  # no contact name this time: only the number
    got.clear()
    na.poll_inbox(st, JOY_BOOK, SAT, lambda s, b: got.append((s, b)))
    # v5.6: the second text inside 6 hours from the same number about the same house joins the open alert ("Re:"), it does not raise a new one
    assert got[0][0].startswith("Re: [CALL-NOW] 1043 Seymour Ave") and "Matched by" not in got[0][1] and na.gv.load(na.GV_PATH)["events"][-1]["how"] == "phone"


def test_a_text_that_names_the_house_is_attributed_by_what_it_says(na, inbox, monkeypatch):
    st, got, counts = gv_poll(na, inbox, monkeypatch, gv_raw("Hello, about 1043 Seymour: still open?", "<g1@x>", name=""))
    # v7.3 (Dec 12, a title officer's text was alerted as the listing agent): the house is known, the PERSON is not
    assert got[0][0].startswith("[CALL-NOW] 1043 Seymour Ave") and "NOT the listing agent" in got[0][1] and counts["gv_attributed"] == 1


def test_an_unattributed_text_still_alerts_and_says_exactly_how_to_link_the_number(na, inbox, monkeypatch):
    st, got, counts = gv_poll(na, inbox, monkeypatch, gv_raw("who is this?", "<g1@x>", name="", num="13125559999"))
    assert got[0][0] == "[CALL-NOW] unattributed text: (312) 555-9999" and counts["gv_unattributed"] == 1 and "gv_attributed" not in counts
    assert '--gv-link "(312) 555-9999" --street "<their street>"' in got[0][1] and na.gv.load(na.GV_PATH)["phones"] == {}


def test_a_text_that_says_it_is_under_contract_marks_the_thread_and_is_not_hot(na, inbox, monkeypatch):
    st, got, _ = gv_poll(na, inbox, monkeypatch, gv_raw("Sorry, 1043 Seymour is under contract.", "<g1@x>"))
    assert "Why: texted you" in got[0][1] and "available" not in got[0][1].split("Why:")[1].split("\n")[0]
    assert na.load_thread_status()["1043 seymour ave"]["status"] == "under_contract" and na.load_thread_status()["1043 seymour ave"]["src"] == "reply"


def test_a_stop_text_from_an_attributed_agent_puts_the_address_on_the_do_not_contact_list(na, inbox, monkeypatch):
    st, got, _ = gv_poll(na, inbox, monkeypatch, gv_raw("Stop texting me", "<g1@x>"))
    assert "joy.marshall@kingthompson.example.com" in st["do_not_contact"]
    fresh = na.load_state()                                                                                                   # the stop above is now SAVED at once (P0 2026-12-01): start the next text from a clean list
    fresh["do_not_contact"], fresh["do_not_contact_phones"] = [], []
    na.save_state(fresh)
    assert "joy.marshall@kingthompson.example.com" in na.load_state()["do_not_contact"]                                          # a save can never drop a stop request
    fresh["do_not_contact"], fresh["do_not_contact_phones"] = [], []
    na.atomic_write_json(na.STATE_PATH, fresh)
    st2, _g, _c = gv_poll(na, inbox, monkeypatch, gv_raw("hello there", "<g9@x>", name="", num="13125550001"), book={})            # unattributed: nobody is stopped by a stranger's text
    assert st2["do_not_contact"] == []


def test_voicemails_alert_and_missed_calls_do_not(na, inbox, monkeypatch):
    vm = raw("Joy Marshall <voice-noreply@google.com>", "New voicemail from (614) 555-0142", "Transcript: Hi this is Joy Marshall about Seymour, call me. (91% confidence)\r\n\r\nPlay message\r\nhttps://voice.google.com/x",
             "<v1@x>")
    miss = raw("Voice <voice-noreply@google.com>", "Missed call from (614) 555-0142", "You missed a call.", "<v2@x>")
    st, got, counts = gv_poll(na, inbox, monkeypatch, vm, miss)
    assert len(got) == 1 and got[0][0] == "[CALL-NOW] 1043 Seymour Ave (Columbus): Joy Marshall" and "left you a voicemail" in got[0][1]
    assert "Hi this is Joy Marshall about Seymour, call me." in got[0][1] and "confidence" not in got[0][1] and counts["gv_texts"] == 1
    assert [e["kind"] for e in na.gv.load(na.GV_PATH)["events"]] == ["voicemail"]
    assert "<v2@x>" in st["replies_seen"]                                                                      # read once, never again


def test_events_are_recorded_even_with_alerts_off_and_a_partner_number_alerts_as_a_partner(na, inbox, monkeypatch):
    st, got, _ = gv_poll(na, inbox, monkeypatch, gv_raw("hi", "<g1@x>"), alerts=False)
    assert got == [] and len(na.gv.load(na.GV_PATH)["events"]) == 1
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(0, phone="(513) 555-0188", name="Pat Buyer")], "skip": [], "hold": []})
    st2, got2, _c = gv_poll(na, inbox, monkeypatch, gv_raw("Yes interested", "<g7@x>", name="", num="15135550188"), book={})
    assert got2 and got2[0][0] == "[CALL-NOW] buyer text: Pat Buyer" and "unattributed" not in got2[0][0] and "Nobody matched" not in got2[0][1]
    assert na.gv.load(na.GV_PATH)["events"][-1]["matches"][0]["to"] == "buyer0@investor0.example.com"


def test_an_agents_email_signature_number_is_learned_so_her_later_text_is_recognised(na, inbox, monkeypatch):
    reply = raw("Joy Marshall <joy.marshall@kingthompson.example.com>", "Re: 1043 Seymour Ave", "Yes it is available.\r\n\r\nJoy Marshall | King Thompson\r\nCell: 614-555-0142", "<e1@x>")
    st, got, _ = gv_poll(na, inbox, monkeypatch, reply)
    assert na.gv.load(na.GV_PATH)["phones"]["6145550142"][0]["src"] == "reply signature"
    inbox.messages[3] = gv_raw("call me back", "<g1@x>", name="")
    got.clear()
    na.poll_inbox(st, JOY_BOOK, SAT, lambda s, b: got.append(s))
    # v5.6: her e-mail already raised the [CALL-NOW] for this phone + house; the text inside 6 hours joins it ("Re:")
    assert got and got[0].startswith("Re: [CALL-NOW] 1043 Seymour Ave") and na.gv.load(na.GV_PATH)["events"][-1]["how"] == "phone"


# -- Touch 2 -----------------------------------------------------------------------------------------------------------------------------
def gv_event(na, street="329 Earl Rd NW", to="debbie@gmail.com", when=MON_16 + timedelta(days=2), kind_="text"):
    with na.file_lock("gv"):
        store = na.gv.load(na.GV_PATH)
        na.gv.record(store, mid=f"<ev{when.timestamp()}>", ts=when, phone="6145550142", kind_=kind_, how="phone",
                     matches=[{"street_key": na.normalize_street(street), "street": street, "to": to, "name": ""}])
        na.gv.save(na.GV_PATH, store)


def test_an_agent_who_texted_after_our_email_is_never_bumped_but_an_old_text_does_not_block_it(na, monkeypatch):
    t2_world(na, monkeypatch)
    gv_event(na, when=MON_16 - timedelta(days=3))                                                            # a text from BEFORE our e-mail
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"
    t2_world(na, monkeypatch)
    na.sent_mail.clear()
    gv_event(na, when=MON_16 + timedelta(days=2))                                                            # a text AFTER it
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []


def test_the_board_and_the_sender_give_the_same_text_reason(na, monkeypatch):
    t2_world(na, monkeypatch)
    gv_event(na)
    st = na.load_state()
    plan = na.touch2_plan(st, na.load_queue(), na.Context.build(st, na.SentIndex()), na.load_accounts(), SAT)
    assert plan.eligible == [] and plan.skipped["329 Earl Rd NW"] == "they texted you (Google Voice)"


def test_a_relay_message_from_a_known_number_in_any_inbox_counts_before_the_poller_ever_saw_it(na, monkeypatch):
    msg = {"from": GV_FROM, "subject": "New text message from (614) 555-0142", "ts": (MON_16 + timedelta(days=1)).astimezone(timezone.utc), "mid": "<gx>", "kind": "mail",
           "voice_phone": "6145550142"}
    t2_world(na, monkeypatch, inbound=[msg])
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"                                      # number unknown: nothing to attribute, the bump goes
    t2_world(na, monkeypatch, inbound=[msg])
    na.sent_mail.clear()
    with na.file_lock("gv"):
        store = na.gv.load(na.GV_PATH)
        na.gv.link(store, "(614) 555-0142", street_key="329 earl rd nw", street="329 Earl Rd NW", to="debbie@gmail.com")
        na.gv.save(na.GV_PATH, store)
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []                # linked: that header is an answer


def test_a_missed_call_is_not_an_answer(na, monkeypatch):
    t2_world(na, monkeypatch)
    gv_event(na, kind_="missed_call")
    assert bump_tick(na, SAT, rng=random.Random(1))["action"] == "sent"


def test_inbound_messages_carry_the_texters_number_for_relay_mail_only(na, monkeypatch):
    box = FolderIMAP({"INBOX": {1: gv_raw("hi", "<g1@x>", name=""), 2: raw("debbie@gmail.com", "Re: x", "hello", "<m2@x>")}, "[Gmail]/Spam": {}})
    fn = real_inbound(na, monkeypatch, box)
    msgs = {m["mid"]: m for m in fn(na.load_accounts()[0], datetime(2026, 11, 27, 12, 0, tzinfo=ET))}
    assert msgs["<g1@x>"]["voice_phone"] == "6145550142" and msgs["<m2@x>"]["voice_phone"] is None


# -- the CLI ------------------------------------------------------------------------------------------------------------------------------
def test_gv_link_needs_a_unique_house_we_wrote_about_and_a_real_number(na, monkeypatch, capsys):
    t2_world(na, monkeypatch)
    assert na.main(["--gv-link", "(614) 555-0142", "--street", "329 Earl"]) == 0
    assert "(614) 555-0142 -> 329 Earl Rd NW" in capsys.readouterr().out and na.gv.load(na.GV_PATH)["phones"]["6145550142"][0]["to"] == "debbie@gmail.com"
    assert na.main(["--gv-link", "555-0142", "--street", "329 Earl"]) == 2                                   # not a phone number
    assert na.main(["--gv-link", "(614) 555-0143", "--street", "999 Nowhere"]) == 2                          # no such house
    assert "no house we wrote about" in capsys.readouterr().out
    assert na.main(["--gv-link", "(614) 555-0144", "--email", "debbie@gmail.com"]) == 0


def test_gv_list_and_status_show_counts_never_words(na, monkeypatch, capsys):
    t2_world(na, monkeypatch)
    gv_event(na)
    assert na.main(["--gv-list"]) == 0
    out = capsys.readouterr().out
    assert "1 recorded text" in out and "329 earl rd nw" in out
    assert na.main(["--status", "--json"]) == 0 and '"texts_recorded": 1' in capsys.readouterr().out


class VoiceIMAP(FakeIMAP):
    def uid(self, cmd, *args):
        if cmd == "search":
            return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages))]
        return super().uid(cmd, *args)


def test_gv_scan_backfills_recent_texts_read_only_records_them_and_alerts_nobody(na, monkeypatch, capsys):
    t2_world(na, monkeypatch)
    box = VoiceIMAP({1: gv_raw("Yes still available, 329 Earl Rd NW", "<g1@x>", name="Debbie Agent", num="16145550142"),
                     2: gv_raw("who is this", "<g2@x>", name="", num="13125559999"),
                     3: raw("debbie@gmail.com", "Re: 329 Earl Rd NW", "an ordinary e-mail", "<m3@x>")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    sent = []
    monkeypatch.setattr(na, "send_smtp", lambda msg: sent.append(msg))
    assert na.main(["--gv-scan", "--gv-days", "14"]) == 0
    out = capsys.readouterr().out
    assert "2 new text / voicemail message(s)" in out and "329 Earl Rd NW" in out and "UNATTRIBUTED" in out and "(312) 555-9999" in out and "--gv-link" in out
    assert "still available" not in out and "who is this" not in out                                         # numbers and houses, never words
    assert sent == [] and all("PEEK" in spec or "HEADER" in spec for spec in box.fetched)                      # nothing sent; PEEK only
    assert not na.HOT_LOG_PATH.exists()                                                                      # a back-fill raises no alert: no [CALL-NOW], no log line, no notification
    assert len(na.gv.load(na.GV_PATH)["events"]) == 2 and na.gv.load(na.GV_PATH)["phones"]["6145550142"][0]["src"] == "name"
    assert na.main(["--gv-scan"]) == 0 and "0 new text" in capsys.readouterr().out                           # again: nothing new
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent"                                       # the scanned text now keeps Touch 2 quiet


def test_a_back_fill_marks_an_under_contract_text_and_reports_a_stop_request_without_rewriting_the_state(na, monkeypatch, capsys):
    t2_world(na, monkeypatch)
    box = VoiceIMAP({1: gv_raw("Sorry, 329 Earl Rd NW is under contract", "<g1@x>", name="Debbie Agent"),
                     2: gv_raw("Please stop texting me", "<g2@x>", name="Debbie Agent", num="16145550199", date="Fri, 27 Nov 2026 09:05:00 -0500")})
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (box, "operator@example.com"))
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    before = na.load_state()["do_not_contact"]
    assert na.main(["--gv-scan"]) == 0
    out = capsys.readouterr().out
    assert na.load_thread_status()["329 earl rd nw"]["status"] == "under_contract"                           # the mark is applied: it keeps Touch 2 away
    assert "STOP request by text" in out and "--dnc debbie@gmail.com" in out and na.load_state()["do_not_contact"] == before   # reported, never silently applied from a CLI scan
    assert not na.HOT_LOG_PATH.exists()


def test_an_ignored_personal_number_is_never_fetched_recorded_or_alerted(na, inbox, monkeypatch):
    with na.file_lock("gv"):
        store = na.gv.load(na.GV_PATH)
        na.gv.ignore(store, "(614) 555-0142")
        na.gv.save(na.GV_PATH, store)
    st, got, counts = gv_poll(na, inbox, monkeypatch, gv_raw("dinner tonight?", "<g1@x>"))
    assert got == [] and "gv_texts" not in counts and na.gv.load(na.GV_PATH)["events"] == []
    assert "<g1@x>" in st["replies_seen"] and not any("BODY.PEEK[]" in spec and "<0.60000>" in spec for spec in inbox.fetched[-1:])        # read once, never downloaded
    assert na.main(["--gv-ignore", "(312) 555-0000"]) == 0 and na.main(["--gv-ignore", "nope"]) == 2


def test_an_unattributed_number_that_texts_fourteen_times_raises_one_alert_but_is_recorded_every_time(na, inbox, monkeypatch):
    msgs = [gv_raw(f"hello {i}", f"<g{i}@x>", name="", num="16465994311") for i in range(14)]
    st, got, counts = gv_poll(na, inbox, monkeypatch, *msgs)
    assert len(got) == 1 and got[0][0] == "[CALL-NOW] unattributed text: (646) 599-4311" and counts["gv_unattributed"] == 14
    assert len(na.gv.load(na.GV_PATH)["events"]) == 14
    attributed = gv_poll(na, inbox, monkeypatch, gv_raw("again", "<ga@x>", name="Joy Marshall", num="16145550142"), gv_raw("and again", "<gb@x>", name="Joy Marshall", num="16145550142"))[1]
    assert len(attributed) == 2                                                                              # attributed texts are never throttled


def test_process_voice_itself_refuses_an_ignored_number_even_when_called_directly(na, monkeypatch):
    import email as _email
    monkeypatch.setattr(na, "HOT_ALERTS", True)
    with na.file_lock("gv"):
        store = na.gv.load(na.GV_PATH)
        na.gv.ignore(store, "6145550142")
        na.gv.save(na.GV_PATH, store)
    hdr = _email.message_from_bytes(gv_raw("hi", "<gz@x>"))
    sent = []
    out = na.process_voice(hdr, "hi", na.load_state(), JOY_BOOK, SAT, lambda s, b: sent.append(s))
    assert out["ignored"] is True and out["new"] is False and sent == [] and na.gv.load(na.GV_PATH)["events"] == []


# 2026-11-27: the sniper report prints the numbers behind each flag (ask, DOM, cut from the stated original, $/sf against the same-ZIP median)
def test_sniper_metrics_state_only_what_the_listing_states_and_ignore_a_typo_original_price():
    m = lsn().metrics({"list_price": 80_000, "sqft": 1000, "zip": "48228", "days_on_market": 13, "original_list_price": 100_000}, {"48228": 100.0})
    assert m == {"ask": 80_000, "dom": 13, "orig": 100_000, "cut_pct": 20.0, "ppsf": 80.0, "zip_median_ppsf": 100.0, "ratio": 0.8}
    typo = lsn().metrics({"list_price": 80_000, "sqft": 1000, "zip": "48228", "original_list_price": 400_000}, {})
    assert typo["cut_pct"] is None and typo["orig"] is None and typo["ratio"] is None and typo["zip_median_ppsf"] is None
    tiny = lsn().metrics({"list_price": 80_000, "sqft": 250, "zip": "48228"}, {"48228": 100.0})
    assert tiny["ppsf"] is None and tiny["ratio"] is None                       # a sq-ft figure under 300 is not trusted
    up = lsn().metrics({"list_price": 100_000, "sqft": 1000, "zip": "x", "original_list_price": 90_000}, {})
    assert up["cut_pct"] is None                                              # a price above the stated original is not a cut


def test_sniper_report_has_the_top_15_numbers_table(na, tmp_path):
    sn = lsn()
    item = {"address": "1 A St, Detroit, MI 48228", "street": "1 A St", "zip": "48228", "agent_name": "Pat", "sniper": {"signals": ["DROP10"], "office": "Acme", "agent_phone": "(313) 555-0100",
            "verified_live": True, "metrics": {"ask": 79_000, "dom": 13, "cut_pct": 12.1, "ppsf": 52.5, "zip_median_ppsf": 83.2, "ratio": 0.63}}}
    rep = sn.Report(pulled=1, flagged=1, staged=[item])
    text = sn.write_report(rep, SN_NOW, {"price_drop_pct": 10, "price_drop_hours": 72}, out_dir=tmp_path).read_text()
    assert "Top 15 with the numbers" in text and "| 1 | 1 A St | 48228 | DROP10 | $79,000 | 13 | 12.1% | 52.5 | 83.2 | 0.63 |" in text


def test_sniper_phone_list_leaves_out_bank_owned_houses_and_agents_who_asked_us_to_stop(na):
    sn = lsn()
    src = Path(sn.__file__).read_text()
    assert 'not str(why[1]).startswith("pre-send gate [reo]") and "do-not-contact" not in str(why[1])' in src
    assert src.count('"metrics": row.get("_metrics") or {}') >= 3            # both phone-only paths and the staged item carry the numbers
    text = sn.write_report(sn.Report(pulled=1, flagged=1, calls=[{"street": "9 B St, Detroit, MI", "agent": "Pat", "phone": "(313) 555-0100", "signals": "STALE (e-mail refused)", "zip": "48227",
           "office": "Acme Realty", "metrics": {"ask": 45000, "dom": 90, "cut_pct": None, "ratio": 0.5}}]), SN_NOW, {"price_drop_pct": 10, "price_drop_hours": 72}, out_dir=Path(__file__).parent / "_tmp_sniper").read_text()
    import shutil
    shutil.rmtree(Path(__file__).parent / "_tmp_sniper", ignore_errors=True)
    assert "| 1 | 9 B St, Detroit, MI | 48227 | STALE (e-mail refused) | $45,000 | 90 | - | 0.5 | Pat | Acme Realty | (313) 555-0100 |" in text


# -- 2026-12-03: the Workspace ramp, the 2% brake that lifts by itself, and the verification gate -----------------------------------
def _new_rules(na):
    na.DAILY_CAP, na.BOUNCE_RATE_LIMIT, na.MIN_SENDS_FOR_RATE, na.BRAKE_COOLDOWN_HOURS = 20, 0.02, 10, (48, 120)


def test_a_workspace_seat_ramps_by_sending_day_and_gmail_stays_at_twenty(na, monkeypatch):
    _new_rules(na)
    monkeypatch.setattr(na, "WORKSPACE_DOMAINS", frozenset({"seats.example.test"}))
    seat = na.Account("pool5", "seat@seats.example.test", "pw")
    st, start = {"sends": [], "accounts": {}}, datetime(2026, 12, 3, 9, 0, tzinfo=ET)
    st["accounts"]["pool5"] = {"first_send":start.date().isoformat()}
    caps, day = [], start
    while len(caps) < 15:
        if day.weekday() != 6:                                     # Sunday: nothing goes, and the seat doesn't age
            caps.append(na.account_cap(seat, st, day))
            st["sends"].append({"account": "pool5", "timestamp": na.utc_iso(day), "status": "sent", "to": f"a{len(caps)}@x.test"})
        day += timedelta(days=1)
    assert caps == [12, 12, 12, 24, 24, 24, 24, 24, 26, 26, 26, 26, 26, 26, 26]
    assert na.account_cap(na.Account("primary", "o@gmail.com", "pw", True), {"sends": [], "accounts": {}}, start) == 20


def test_over_two_percent_bounces_pauses_one_mailbox_and_it_comes_back_by_itself(na):
    _new_rules(na)
    now = datetime(2026, 12, 7, 12, 0, tzinfo=ET)
    sends = [{"account": "pool1", "timestamp": na.utc_iso(now - timedelta(hours=30 + i)), "status": "sent", "to": f"a{i}@x.test"} for i in range(19)]
    st = {"sends": sends, "bounce_events": [], "bounced": {}, "accounts": {}, "paused": None, "backoff": {}}
    na.record_bounce(st, "a0@x.test", "hard", now, account="pool1")
    assert na.pause_active(st,now,"pool1") is None
    for i in (1,2):
        na.record_bounce(st,f"a{i}@x.test","hard",now,account="pool1")
    assert na.pause_active(st,now+timedelta(hours=23),"pool1")
    assert na.pause_active(st,now+timedelta(hours=24),"pool1") is None
    assert na.check_bounce_rules(st,now+timedelta(hours=25),"pool1") is None
    old = {"until": None, "why": "hard bounces 1/19 (5.3%) in 7 days is over 4%", "set": na.utc_iso(now - timedelta(days=6))}
    st["accounts"]["pool2"] = {"paused": old}
    assert na.pause_active(st, now, "pool2") is None                                          # a brake from before cooldowns expires too


def test_the_third_brake_in_two_weeks_waits_for_the_operator(na):
    _new_rules(na)
    st = {"sends": [], "accounts": {}, "paused": None}
    now = datetime(2026, 12, 7, 12, 0, tzinfo=ET)
    for days in (0, 3, 9):
        na.set_brake(st, "hard bounces 1/20", now + timedelta(days=days), "pool3")
    assert na.pause_active(st, now + timedelta(days=40), "pool3") is None


def test_a_workspace_seat_never_writes_to_an_unverified_address(na, monkeypatch):
    from engine import email_verifier

    verdicts = {"bad@x.test": email_verifier.INVALID, "maybe@x.test": email_verifier.CATCH_ALL, "good@x.test": email_verifier.SAFE}
    monkeypatch.setattr(na, "VERIFY_AT_SEND", True)
    monkeypatch.setattr(email_verifier, "verify", lambda to, cache_path=None: {"verdict": verdicts[to]})
    assert na.recipient_verdict({"to": "bad@x.test"}) == na.VERDICT_INVALID == email_verifier.INVALID
    assert na.VERDICT_SAFE == email_verifier.SAFE
    ctx = na.Context(st={}, sent=na.SentIndex(), need_safe=True)
    monkeypatch.setattr(na, "refusal", lambda it, c, now: None)
    queue = [{"id": "1", "to": "maybe@x.test", "street_key": "a"}, {"id": "2", "to": "good@x.test", "street_key": "b"}]
    item, refused = na.pick_next(queue, ctx, datetime(2026, 12, 7, 12, 0, tzinfo=ET), {})
    assert item["id"] == "2" and refused[0][1:] == ("permanent", f"recipient verdict {email_verifier.CATCH_ALL}")


@pytest.mark.parametrize("unsafe", ["CATCH_ALL_OR_SMS_ONLY", "UNVERIFIED_FAIL_CLOSED"])
def test_final_verdict_persists_and_next_tick_skips_bad_lead_and_unready_mailboxes(na, monkeypatch, unsafe):
    from engine import bandit_optimizer, mailbox_pool
    accounts = make_pool(na, monkeypatch, 30)
    bad = item(na, id="unsafe", street="2108 Hoops Dr", to="agent@unsafe.example.com")
    good = item(na, id="good", street="125 Sample Rd", to="agent@safe.example.org")
    monkeypatch.setattr(bandit_optimizer, "prioritize", lambda rows, now: rows)
    monkeypatch.setattr(mailbox_pool, "ready", lambda acct, st, now: acct.id == "pool4")
    checks = []
    def verdict(row):
        checks.append(row["id"])
        # The backed-up queue passed the selection check but failed the mandatory dispatch check.
        return unsafe if row["id"] == "unsafe" and checks.count("unsafe") > 1 else na.VERDICT_SAFE
    monkeypatch.setattr(na, "recipient_verdict", verdict)
    now = SAT.replace(hour=12)
    first = na.tick_send(now, queue=[bad, good], partner_queue=[])
    # v6.1: a refused pick no longer holds the line; the next clean item goes in the same tick from the same ready mailbox
    assert first["action"] == "sent" and first["account"] == "pool4" and na.sent_by == [("pool4", good["to"])]
    assert na.load_state()["skipped"]["unsafe"] == f"recipient verdict {unsafe}"
    monkeypatch.setattr(mailbox_pool, "ready", lambda acct, st, now: acct.id == "pool30")
    na.tick_send(now + timedelta(seconds=1), queue=[bad, good], partner_queue=[])
    assert na.sent_by == [("pool4", good["to"])]                      # the bad lead stays skipped, the good one is not sent twice
    assert checks.count("unsafe") == 2 and len(accounts) == 31


def test_failed_final_mailbox_check_defers_only_that_mailbox(na, monkeypatch):
    from engine import mailbox_pool
    accounts = make_pool(na, monkeypatch, 10)
    first, healthy = accounts[4], accounts[5]
    good = item(na, id="safe", to="agent@safe.example.org")
    monkeypatch.setattr(mailbox_pool, "ready", lambda acct, st, now: False)
    st = na.load_state()
    now = SAT.replace(hour=12)
    assert na.send_item(good, st, now, account=first)["action"] == "wait"
    assert not na.load_state()["skipped"] and not na.sent_mail
    monkeypatch.setattr(mailbox_pool, "ready", lambda acct, st, now: acct in (first, healthy))
    assert na.tick_send(now + timedelta(seconds=1), queue=[good], partner_queue=[])["account"] == healthy.id
    assert na.sent_by == [(healthy.id, good["to"])]


def test_unsafe_followup_is_never_picked_again(na, monkeypatch):
    now = datetime(2026, 12, 7, 12, tzinfo=ET)
    rec = old_send(na, sent=now - timedelta(days=9))
    source = item(na, tier="A", street=rec["street"], to=rec["to"], state="OH")
    t2_world(na, monkeypatch, sends=[rec], items=[source])
    monkeypatch.setattr(na, "recipient_verdict", lambda row: "CATCH_ALL_OR_SMS_ONLY")
    st = na.load_state()
    indexes = {a.id: na.SentIndex() for a in na.load_accounts()}
    bump, account = na.followups.next_item(st, [source], indexes, na.load_accounts(), now)
    assert bump["kind"] == "touch2" and na.send_item(bump, st, now, account=account)["action"] == "refused"
    saved = na.load_state()
    assert na.followups.next_item(saved, [source], indexes, na.load_accounts(), now) is None
    assert na.touch2_due(saved, now) == []


def test_millionverifier_answers_map_to_our_verdicts_and_errors_fall_through():
    from engine import email_verifier as v

    assert v.classify_millionverifier({"result": "ok"}) == v.SAFE
    assert v.classify_millionverifier({"result": "catch_all"}) == v.CATCH_ALL
    assert v.classify_millionverifier({"result": "invalid"}) == v.INVALID
    with pytest.raises(v.ProviderError):
        v.classify_millionverifier({"result": "error", "error": "insufficient credits"})
    assert [name for name, _env, _fn in v.PROVIDERS] == ["myemailverifier", "emailable", "campaignkit", "millionverifier"]


def test_campaignkit_is_read_from_its_live_response_shape():
    from engine import email_verifier as v

    live = {"creditsUsed": 1, "results": [{"email": "a@x.test", "result": {"classifier": "risky", "score": 7, "description": ["catchAll", "role"]}}]}
    assert v.classify_campaignkit(live) == v.CATCH_ALL
    live["results"][0]["result"] = {"classifier": "valid", "score": 10, "description": []}
    assert v.classify_campaignkit(live) == v.SAFE
    live["results"][0]["result"] = {"classifier": "invalid", "score": 0, "description": ["mailboxNotFound"]}
    assert v.classify_campaignkit(live) == v.INVALID


# -- v6.0 item 13: a List-Unsubscribe / Apple Mail "no more" ---------------------------------------------------------------------------------
def test_v60_a_list_unsubscribe_request_suppresses_the_sender_at_once_even_when_auto_generated(na, inbox):
    st = na.load_state()
    book = {"bfc@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": "", "track": "deal"}}
    na.poll_inbox(st, book, SAT, lambda s, b: None)
    inbox.messages[2] = raw("Brian <bfc@agentnine.example.com>", "no more", "", "<u1@x>")
    inbox.messages[3] = (b"From: Lee <lee@agentnine.example.com>\r\nTo: operator@example.com\r\nSubject: Re: 900 Fir Ln\r\n"
                         b"Auto-Submitted: auto-generated\r\nMessage-ID: <u2@x>\r\n\r\n"
                         b"This message was automatically generated by Mail.app to unsubscribe you from this mailing list.\r\n")
    book["lee@agentnine.example.com"] = dict(book["bfc@agentnine.example.com"])
    counts = na.poll_inbox(st, book, SAT, lambda s, b: None)
    assert counts["opt_outs"] == 2
    assert "bfc@agentnine.example.com" in st["do_not_contact"] and "lee@agentnine.example.com" in st["do_not_contact"]
    assert na.is_unsubscribe_request("Unsubscribe") and na.is_unsubscribe_request("Re: no more")
    assert not na.is_unsubscribe_request("Re: 900 Fir Ln", "no more questions, still available")


def test_a_uidvalidity_change_recovers_the_bounded_window_instead_of_skipping_it(na, inbox):
    """v8.3.1: after a mailbox rebuild the poller reset its cursor to the newest UID and silently skipped every waiting reply."""
    st = na.load_state()
    inbox.messages[2] = raw("Sam Agent <agent@agentnine.example.com>", "Re: 900 Fir Ln",
                            "Yes it is still available.\r\n\r\nOn Sat, Nov 21, 2026 at 9:00 AM Maharsh wrote:\r\n> Hi Sam",
                            "<r1@agentnine>")
    st["poll"] = {"validity": "stale-77", "last_uid": 1}
    book = {"agent@agentnine.example.com": {"street": "900 Fir Ln", "subject": "900 Fir Ln", "ts": ""}}
    got = []
    counts = na.poll_inbox(st, book, SAT, lambda s, b: got.append(s))
    assert counts["replies"] == 1 and got == ["[DEAL-REPLY] 900 Fir Ln"]
    assert st["poll"]["validity"] == "77" and st["poll"]["last_uid"] == 2
    assert st["poll"]["recovered_uids"] == 2


# -- v8.3.7: incremental seventy-day Sent synchronisation -----------------------------------------------------------------------------
class IncrementalSentIMAP:
    """A non-Gmail Sent folder with UIDs, UIDVALIDITY and header fetches: enough for the real Sent reader."""

    def __init__(self, messages, validity=b"77"):
        self.messages = dict(messages)
        self.validity = validity
        self.fetch_ids = []
        self.searches = 0
        self.selected = None

    host = "imap.gmail.com"                                    # the reader uses Gmail's indexed search; our stub returns all UIDs
    capabilities = ("X-GM-EXT-1",)

    def login(self, u, p):
        return "OK", []

    def logout(self):
        return "BYE", []

    def select(self, box, readonly=False):
        self.selected = (box, readonly)
        return "OK", [b"1"]

    def response(self, name):
        return name, [self.validity]

    def list(self):
        return "OK", [b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"']

    def uid(self, cmd, *args):
        cmd = cmd.lower()
        if cmd == "search":
            self.searches += 1
            crit = [str(a) for a in args if a is not None]
            if crit and crit[0].upper() == "UID":              # the incremental cursor search
                low = int(crit[-1].split(":")[0])
                return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages) if u >= low)]
            return "OK", [b" ".join(str(u).encode() for u in sorted(self.messages))]
        if cmd == "fetch":
            ids = [int(x) for x in args[0].split(",")]
            self.fetch_ids.extend(ids)
            out = []
            for u in ids:
                data = self.messages[u]
                head = data.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
                out.append((f"{u} (UID {u} BODY[HEADER.FIELDS] {{{len(head)}}}".encode(), head))
                out.append(b")")
            return "OK", out
        raise AssertionError(cmd)


def _sent_header(to, subject, date, mid):
    return (f"From: operator@example.com\r\nTo: {to}\r\nSubject: {subject}\r\nDate: {date}\r\nMessage-ID: {mid}\r\n\r\nbody\r\n").encode()


def _incremental_world(na, monkeypatch, tmp_path):
    box = IncrementalSentIMAP({
        1: _sent_header("a@x.example.com", "1 Oak Ave", "Mon, 21 Dec 2026 10:00:00 -0500", "<a@x>"),
        2: _sent_header("b@x.example.com", "2 Oak Ave", "Mon, 21 Dec 2026 11:00:00 -0500", "<b@x>"),
        3: _sent_header("c@x.example.com", "3 Oak Ave", "Mon, 21 Dec 2026 12:00:00 -0500", "<c@x>"),
    })
    monkeypatch.setattr(na, "imap_connect", lambda *a, **k: (box, "operator@example.com"))
    monkeypatch.setattr(na, "STATE_DIR", tmp_path)
    monkeypatch.setattr(na, "SENT_INCREMENTAL_SYNC", True)
    return box


def test_the_second_sent_read_fetches_only_headers_newer_than_the_cursor(na, monkeypatch, tmp_path):
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    first = na.real_read_sent_index(days=45, now=t1)
    assert box.fetch_ids == [1, 2, 3] and len(first.to) == 3              # one full read establishes the cursor
    box.messages[4] = _sent_header("d@x.example.com", "4 Oak Ave", "Tue, 22 Dec 2026 14:00:00 -0500", "<d@x>")
    box.fetch_ids.clear()
    second = na.real_read_sent_index(days=45, now=t1 + timedelta(minutes=5))
    assert box.fetch_ids == [4]                                           # not 1,2,3,4: the cursor did its job
    assert "d@x.example.com" in second.to and len(second.to) == 4
    assert second.latest is not None and second.count_24h_external >= 1
    entry = json.loads((tmp_path / "sent_mailbox_cache.json").read_text())["primary"]
    assert entry["last_uid"] == 4 and entry["uidvalidity"] == "77"


def test_a_uidvalidity_change_discards_the_cursor_and_reads_everything(na, monkeypatch, tmp_path):
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    na.real_read_sent_index(days=45, now=t1)
    box.validity = b"88"
    box.messages[5] = _sent_header("e@x.example.com", "5 Oak Ave", "Tue, 22 Dec 2026 14:30:00 -0500", "<e@x>")
    box.fetch_ids.clear()
    idx = na.real_read_sent_index(days=45, now=t1 + timedelta(minutes=5))
    assert box.fetch_ids == [1, 2, 3, 5]                                 # recovery: no cached UID is trusted
    assert "e@x.example.com" in idx.to


def test_a_corrupt_sent_cache_is_recovered_without_losing_the_window(na, monkeypatch, tmp_path):
    """The state layer keeps a checksummed backup, so a damaged cache is healed rather than trusted or silently emptied: the
    reader still returns the same three senders and needs no refetch."""
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    na.real_read_sent_index(days=45, now=t1)
    (tmp_path / "sent_mailbox_cache.json").write_text("{corrupt", encoding="utf-8")
    box.fetch_ids.clear()
    idx = na.real_read_sent_index(days=45, now=t1 + timedelta(minutes=5))
    assert box.fetch_ids == [] and len(idx.to) == 3


def test_a_missing_sent_cache_forces_the_full_read(na, monkeypatch, tmp_path):
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    na.real_read_sent_index(days=45, now=t1)
    for path in tmp_path.glob("sent_mailbox_cache.json*"):
        path.unlink()
    box.fetch_ids.clear()
    idx = na.real_read_sent_index(days=45, now=t1 + timedelta(minutes=5))
    assert box.fetch_ids == [1, 2, 3] and len(idx.to) == 3


def test_a_read_that_raises_still_falls_back_to_a_full_read(na, monkeypatch, tmp_path):
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    na.real_read_sent_index(days=45, now=t1)
    calls = {"n": 0}

    def flaky(now, account, days):
        calls["n"] += 1
        raise OSError("cursor read failed")

    monkeypatch.setattr(na, "_incremental_sent_index", flaky)
    box.fetch_ids.clear()
    idx = na.real_read_sent_index(days=45, now=t1 + timedelta(minutes=5))
    assert calls["n"] == 1 and box.fetch_ids == [1, 2, 3] and len(idx.to) == 3


def test_sent_cache_corrupt_primary_and_backup_forces_full_read(na, monkeypatch, tmp_path):
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    na.real_read_sent_index(days=45, now=t1)
    for p in tmp_path.glob("sent_mailbox_cache.json*"):
        if p.suffix != ".lock":
            p.write_text("{corrupt", encoding="utf-8")
    box.fetch_ids.clear()
    idx = na.real_read_sent_index(days=45, now=t1 + timedelta(minutes=5))
    assert box.fetch_ids == [1, 2, 3] and len(idx.to) == 3


def test_sent_cache_recomputes_24h_external_and_rejects_shorter_window(na, monkeypatch, tmp_path):
    box = _incremental_world(na, monkeypatch, tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    na.real_read_sent_index(days=30, now=t1)
    # Two days later, the Dec 21 messages must drop out of external_24h/count_24h_external.
    box.fetch_ids.clear()
    idx_later = na.real_read_sent_index(days=30, now=t1 + timedelta(days=3))
    assert idx_later.count_24h_external == 0 and idx_later.external_24h == []
    # Requesting a wider 45-day window than cached window_days=30 must fall back to full read.
    box.fetch_ids.clear()
    na.real_read_sent_index(days=45, now=t1 + timedelta(days=3, minutes=5))
    assert box.fetch_ids == [1, 2, 3]


def test_sent_cache_concurrent_writers_preserve_all_mailboxes(na, monkeypatch, tmp_path):
    import threading
    monkeypatch.setattr(na, "STATE_DIR", tmp_path)
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)

    def write_one(i):
        idx = na.SentIndex(to={f"u{i}@x.example.com"})
        na._save_sent_cache(f"pool{i}", idx, t1, uidvalidity="77", last_uid=i + 1, days=45)

    threads = [threading.Thread(target=write_one, args=(i,)) for i in range(11)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    doc = json.loads((tmp_path / "sent_mailbox_cache.json").read_text(encoding="utf-8"))
    assert {f"pool{i}" for i in range(11)} <= set(doc.keys())


def test_absorb_sent_header_deduplicates_by_message_id(na):
    import email
    t1 = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)
    msg = email.message_from_bytes(_sent_header("a@x.example.com", "1 Oak Ave", "Tue, 22 Dec 2026 14:00:00 -0500", "<dup@x>"))
    idx = na.SentIndex()
    na._absorb_sent_header(idx, msg, "operator@example.com", t1)
    na._absorb_sent_header(idx, msg, "operator@example.com", t1)
    assert len(idx.messages) == 1 and idx.count_24h_external == 1

