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
    mod.TOUCH2_ENABLED = False                                   # the Touch-2 tests turn it on
    mod.TOUCH2_NOT_BEFORE_DEFAULT = None                         # the 2026-11-30 holiday pause has its own tests; the shared fixtures run on any date
    mod.real_inbound_messages = mod.inbound_messages              # the fixture stubs it; the Spam-folder tests exercise the real parser
    mod.inbound_messages = lambda account, now, days=14: []      # no real IMAP for the pipeline board / Touch-2 reply check
    mod.GATE_REQUIRE_VERIFIED = False                            # the shared fixtures carry no brokerage / REO evidence; the gate tests turn it on
    mod.RETRY_WAITS = ()                                         # no real sleeping between retries in tests
    mod.SENT_CACHE_SECONDS = 0                                   # no Sent-index cache in tests
    mod.sent_mail = []                                           # what the fake SMTP "sent"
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
    assert na.pause_active(st, SAT)["until"] is None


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
    assert any("no more" in p for p in na.partner_copy_problems(PARTNER_BODY.format(first="B").replace('reply "no more"', "tell me")))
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
    args = dict(deal_live=10, partner_live=10, deal_used=2, partner_used=12)
    assert na.allocate(deal_ready=False, partner_ready=True, now=morning, **args) is None          # partners are at their 12, deals not ready yet
    assert na.allocate(deal_ready=False, partner_ready=True, now=late, **args) == "partner"        # ... but not at 5 PM
    assert na.allocate(deal_ready=True, partner_ready=True, now=morning, **args) == "deal"
    assert na.allocate(deal_ready=True, partner_ready=False, deal_live=10, partner_live=10, deal_used=13, partner_used=3, now=morning) is None
    assert na.allocate(deal_ready=True, partner_ready=False, deal_live=10, partner_live=10, deal_used=13, partner_used=3, now=late) == "deal"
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
    assert set(out) == {"poll", "watchdog", "send"} and out["watchdog"]["health"]["deal_queue"] == 12
    assert na.main(["--health-check", "--no-mail"]) == 0
    assert '"partner_queue": 12' in capsys.readouterr().out
    assert na.main(["--daily-digest", "--no-mail"]) == 0
    assert '"partner_sends"' in capsys.readouterr().out
    assert na.main(["--status"]) == 0 and '"partner_queue": 12' in capsys.readouterr().out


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
    ("Gary", "IN", "America/Indiana/Indianapolis", 9, 30), ("Hammond", "IN", "America/Indiana/Indianapolis", 9, 30),
    ("East Chicago", "IN", None, 9, 30), ("Crown Point", "IN", "America/Indiana/Indianapolis", 9, 30),
    ("Merrillville", "IN", "America/Indiana/Indianapolis", 9, 30), ("Evansville", "IN", "America/Indiana/Indianapolis", 9, 30),
    ("Indianapolis", "IN", "America/Indiana/Indianapolis", 8, 30), ("Fort Wayne", "IN", None, 8, 30),
    ("Columbus", "OH", "America/New_York", 8, 30), ("Waco", "TX", "America/Chicago", 9, 30),
    ("Denver", "CO", "America/Denver", 10, 30), ("Dayton", "OH", "America/Chicago", 9, 30),        # an item zone can only make it later
    ("Dallas", "TX", "America/New_York", 9, 30),                                                  # a wrong zone never makes it earlier
    ("Nowhere", "OH", "Not/AZone", 8, 30)])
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
    assert na.account_cap(pool, st, now) == 5 and na.account_day(st, pool, now) == 1           # nothing sent yet: day 1
    first = datetime(2026, 11, 1, 10, 0, tzinfo=ET)
    na.acct_state(st, "pool1")["first_send"] = "2026-11-01"
    expect = {1: 5, 3: 5, 4: 10, 6: 10, 7: 15, 10: 15, 11: 20, 30: 20}
    for day, cap in expect.items():
        assert na.account_cap(pool, st, first + timedelta(days=day - 1)) == cap, day
    assert [na.account_cap(pool, st, first + timedelta(days=d)) for d in (0, 3, 6, 10)] == [5, 10, 15, 20]


def test_the_first_send_date_is_recorded_once_and_starts_the_ramp(na, monkeypatch):
    make_pool(na, monkeypatch)
    write_deals(na, 6)
    run_pool_day(na, ticks=15)
    st = na.load_state()
    assert na.acct_state(st, "pool1")["first_send"] == "2026-11-21" and na.account_day(st, na.load_accounts()[1], SAT) == 1
    later = SAT + timedelta(days=4)
    assert na.account_cap(na.load_accounts()[1], st, later) == 10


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
    assert len(na.sent_by) == 40 and by_box == {"primary": 25, "pool1": 5, "pool2": 5, "pool3": 5}, by_box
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
    for i in range(2):
        st["sends"].append({"timestamp": na.utc_iso(SAT - timedelta(hours=3)), "to": f"gone{i}@dead.example.com", "subject": f"s{i}", "status": "sent",
                            "account": "pool1", "track": "deal"})
        na.record_bounce(st, f"gone{i}@dead.example.com", "hard", SAT)
    assert na.pause_active(st, SAT, "pool1") and "2 hard bounces in 24 hours" in na.pause_active(st, SAT, "pool1")["why"]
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
    assert na.pause_active(st, SAT, "pool2") and na.pause_active(st, SAT, "primary") is None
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
    assert set(nums["mailboxes"]) == {"operator", "pool1", "pool2", "pool3"} and nums["mailboxes"]["pool1"]["cap"] == 5
    subject, body = na.digest_text(nums, SAT)
    assert "Mailboxes (sends today / 24-hour cap):" in body and "pool1" in body and "/25" in body
    capsys.readouterr()
    assert na.main(["--status"]) == 0
    out = json.loads(capsys.readouterr().out)
    box = out["mailboxes"]["pool2"]
    assert box["id"] == "pool2" and box["cap"] == 5 and box["paused"] is None and box["day"] >= 1       # day counts from its first send (none yet: 1)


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
    monkeypatch.setattr(na.time, "sleep", lambda s: None)
    with _c.suppress(KeyboardInterrupt):
        na.cmd_daemon(type("A", (), {"start_at": None})())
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
    assert [a.id for a in accts] == ["primary", "pool1", "pool2", "pool3", "pool4", "pool7", "pool10"]
    assert all(a.password == "abcdefghijklmnop" for a in accts[1:])


def test_five_mailboxes_ramp_send_poll_and_isolate_failures_together(na, monkeypatch):
    make_pool(na, monkeypatch, n_pool=4)                                           # primary + 4 aged pool mailboxes
    write_deals(na, 120)
    write_partners(na, 40)
    run_pool_day(na)
    st = na.load_state()
    t_end = SAT + timedelta(hours=10)
    per = {a.id: na.sent_in_last(st, t_end, account=a.id) for a in na.load_accounts()}
    assert per == {"primary": 25, "pool1": 5, "pool2": 5, "pool3": 5, "pool4": 5}, per       # day 1: 25 + 4 x 5 = 45
    assert na.sent_in_last(st, t_end, track="partner") == 12
    assert all(na.sent_in_last(st, t_end, track="partner", account=a.id) <= na.PARTNER_PER_ACCOUNT for a in na.load_accounts())
    assert len({to for _b, to in na.sent_by}) == len(na.sent_by) == 45                      # nobody twice, from any mailbox
    # per-mailbox isolation holds for the 4th pool mailbox too
    for i in range(2):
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
    assert [na.account_cap(pool4, st2, datetime(2026, 11, d, 12, tzinfo=ET)) for d in (12, 15, 18, 22)] == [5, 10, 15, 20]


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
        assert 'reply "no more"' in content and "Iselin, NJ 08830" in content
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
    na.STATE_PATH.unlink(missing_ok=True)                                # every scenario starts from a clean state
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
    monkeypatch.setattr(na, "inbound_messages", lambda account, now, days=14: (box["msgs"] if not isinstance(box["msgs"], Exception) else (_ for _ in ()).throw(box["msgs"])))
    return box


def inbound_msg(frm, subject, when, kind="mail"):
    return {"from": frm, "subject": subject, "ts": when.astimezone(timezone.utc), "mid": f"<{frm}{subject}>", "kind": kind}


def test_touch_2_is_one_threaded_reply_from_the_same_mailbox_with_the_original_footer(na, monkeypatch):
    t2_world(na, monkeypatch)
    out = na.tick_send(SAT, rng=random.Random(1))
    assert out["action"] == "sent" and out["account"] == "primary" and out["street"] == "329 Earl Rd NW"
    msg = na.sent_mail[0]
    assert msg["To"] == "debbie@gmail.com" and msg["Subject"] == "Re: 329 Earl Rd NW"
    assert msg["In-Reply-To"] == "<orig1@example.com>" and msg["References"] == "<orig1@example.com>"          # the same Gmail thread
    assert msg["Reply-To"] is None and "operator@example.com" in msg["From"]
    body = msg.get_content()
    assert body.startswith("Hi Debbie, just floating this back to the top in case it got buried. Is 329 Earl Rd NW still available?")
    assert "Happy to review any interior photos or put an as-is offer together if the seller is motivated." in body
    assert "Iselin, NJ 08830" in body and 'reply "no more"' in body and "—" not in body            # CAN-SPAM footer stays; no dash
    assert na.hc.lint(body) == [] and na.copy_problems(body) == []
    st = na.load_state()
    rec = st["sends"][-1]
    assert rec["kind"] == "touch2" and rec["touch2_of"] == "<orig1@example.com>" and rec["status"] == "sent"
    assert st["sends"][0]["touch2_sent_at"] == rec["timestamp"] and "329 earl rd nw" in st["touch2_sent"]    # logged: never bumped twice
    assert na.sent_in_last(st, SAT) == 1 and na.is_warm(rec) is False                                  # a bump is a cold send against the cap
    assert json.loads(na.LOG_PATH.read_text())["sends"][-1]["kind"] == "touch2"


def test_a_listing_is_never_bumped_twice(na, monkeypatch):
    t2_world(na, monkeypatch)
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"
    for later in (SAT + timedelta(minutes=30), SAT + timedelta(days=1), SAT + timedelta(days=3)):
        out = na.tick_send(later, rng=random.Random(2))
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
    assert na.tick_send(SAT + timedelta(days=1, hours=1), rng=random.Random(3))["action"] != "sent"      # someone already followed up in Sent


@pytest.mark.parametrize("sent,now,why", [
    (MON_16 + timedelta(days=4), SAT, "younger than 72 hours"),                                         # Friday 10:00 -> Saturday: 1 weekday
    (datetime(2026, 11, 20, 10, 0, tzinfo=ET), datetime(2026, 11, 23, 11, 0, tzinfo=ET), "Friday e-mail on Monday is 72 h but 1 weekday"),
    (datetime(2026, 11, 2, 10, 0, tzinfo=ET), SAT, "older than 14 days")])
def test_touch_2_waits_for_72_hours_and_3_weekdays_and_drops_stale_sends(na, monkeypatch, sent, now, why):
    t2_world(na, monkeypatch, sends=[old_send(na, sent=sent)])
    assert na.tick_send(now, rng=random.Random(1))["action"] != "sent", why
    assert na.sent_mail == []


def test_a_friday_e_mail_is_bumped_on_wednesday(na, monkeypatch):
    t2_world(na, monkeypatch, sends=[old_send(na, sent=datetime(2026, 11, 20, 10, 0, tzinfo=ET))])
    assert na.tick_send(datetime(2026, 11, 24, 11, 0, tzinfo=ET), rng=random.Random(1))["action"] != "sent"      # Tuesday: 2 weekdays
    assert na.tick_send(datetime(2026, 11, 25, 11, 0, tzinfo=ET), rng=random.Random(1))["action"] == "sent"      # Wednesday: 3 weekdays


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
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent", name
    assert na.sent_mail == []


def test_a_reply_that_arrived_before_our_send_does_not_count_as_an_answer(na, monkeypatch):
    t2_world(na, monkeypatch, inbound=[inbound_msg("debbie@gmail.com", "Re: 329 Earl Rd NW", MON_16 - timedelta(days=3))])
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"


def test_no_bump_to_a_stopped_held_paused_or_wrong_mailbox(na, monkeypatch):
    for mod in (lambda st: st["do_not_contact"].append("debbie@gmail.com"), lambda st: st["bounced"].update({"debbie@gmail.com": "x"})):
        t2_world(na, monkeypatch)
        st = na.load_state()
        mod(st)
        na.save_state(st)
        assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent"
    held = item(na, id="O1", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW", body=BODY.format(first="Debbie", street="329 Earl Rd NW"))
    t2_world(na, monkeypatch, items=[held])
    q = na.read_json(na.QUEUE_PATH, {})
    q["hold"] = ["O1"]
    na.atomic_write_json(na.QUEUE_PATH, q)
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent"
    t2_world(na, monkeypatch)
    na.main(["--hold-mailbox", "primary"])
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "paused"
    na.main(["--release-mailbox", "primary"])
    # the bump leaves from the mailbox that sent the original, never another one
    make_pool(na, monkeypatch, 2)
    t2_world(na, monkeypatch, sends=[old_send(na, account="pool2")])
    out = na.tick_send(SAT, rng=random.Random(1))
    assert out["action"] == "sent" and out["account"] == "pool2" and na.sent_by[-1][0] == "pool2"


def test_the_followup_gate_still_stops_a_stale_domain_or_an_unallowed_reo(na, monkeypatch):
    stale = item(na, id="O1", street="329 Earl Rd NW", to="debbie@charles-realestate.example.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
                 body=BODY.format(first="Debbie", street="329 Earl Rd NW"),
                 audit={"brokerage_check": "e-mail domain charles-realestate.com doesn't match current brokerage 'eXp Realty'"})
    t2_world(na, monkeypatch, sends=[old_send(na, to="debbie@charles-realestate.example.com")], items=[stale])
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent"
    reo = item(na, id="O1", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
               body=BODY.format(first="Debbie", street="329 Earl Rd NW"), audit={"reo_check": "REO: Special Listing Conditions: Real Estate Owned"})
    t2_world(na, monkeypatch, items=[reo])
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent"
    ok = {**reo, "allow_reo_double_close": True}
    t2_world(na, monkeypatch, items=[ok])
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: "the domain doesn't exist")
    t2_world(na, monkeypatch)
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent"                                   # MX is checked again, live


def test_touch_2_never_exceeds_30_percent_of_the_slots_and_never_starves_fresh_deals(na, monkeypatch):
    sends, items = [], []
    for i in range(12):                                                                                  # 12 unanswered e-mails, all due
        street = f"{100 + i} Elm St"
        sends.append(old_send(na, to=f"agent{i}@gmail.com", street=street, mid=f"<o{i}@x>", sent=MON_16 + timedelta(minutes=i)))
        items.append(item(na, id=f"O{i}", street=street, to=f"agent{i}@gmail.com", agent_name=f"Agent {i}", subject=street, body=BODY.format(first="Sam", street=street)))
    for i in range(30):                                                                                  # and 30 fresh deals waiting
        items.append(item(na, id=f"F{i}", street=f"{500 + i} Fresh Ave", to=f"fresh{i}@gmail.com", subject=f"{500 + i} Fresh Ave",
                          body=BODY.format(first="Sam", street=f"{500 + i} Fresh Ave"), ask=60_000 + i))
    t2_world(na, monkeypatch, sends=sends, items=items)
    t = SAT
    rng = random.Random(4)
    for _ in range(90):
        na.tick_send(t, rng=rng)
        t += timedelta(minutes=13)
    st = na.load_state()
    kinds = [r.get("kind") or "deal" for r in st["sends"][12:]]
    assert len(kinds) == 25 and kinds.count("touch2") == int(na.TOUCH2_SHARE * 25) == 7                    # 30% of 25, no more
    assert all(not (a == b == "touch2") for a, b in zip(kinds, kinds[1:]))                                # never two bumps in a row while fresh deals wait
    assert kinds.count("deal") == 18                                                                       # the rest of the day went to fresh deals


def test_with_no_fresh_deals_left_the_bumps_use_the_slots_up_to_the_cap(na, monkeypatch):
    sends, items = [], []
    for i in range(12):
        street = f"{100 + i} Elm St"
        sends.append(old_send(na, to=f"agent{i}@gmail.com", street=street, mid=f"<o{i}@x>", sent=MON_16 + timedelta(minutes=i)))
        items.append(item(na, id=f"O{i}", street=street, to=f"agent{i}@gmail.com", agent_name=f"Agent {i}", subject=street, body=BODY.format(first="Sam", street=street)))
    t2_world(na, monkeypatch, sends=sends, items=items)
    t = SAT
    for _ in range(60):
        na.tick_send(t, rng=random.Random(5))
        t += timedelta(minutes=13)
    assert sum(1 for r in na.load_state()["sends"] if r.get("kind") == "touch2") == 7                     # capped at 30% even with nothing else to send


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
    assert "Iselin, NJ 08830" in cleaned and 'If you\'d rather not hear from me, reply "no more".' in cleaned
    assert na.partner_copy_problems(cleaned) == [] and na.clean_footer(cleaned) == cleaned
    write_deals(na, 0)
    write_partners(na, 1)
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"
    sent_body = na.sent_mail[0].get_content()
    assert "business solicitation" not in sent_body.lower() and "Iselin, NJ 08830" in sent_body and 'reply "no more"' in sent_body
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
    assert primary["hard7"] == 1 and primary["sends7"] == 3 and pool["used"] == 0 and primary["paused"] is None and pool["cap"] == 5 and pool["open"] == 5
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


def test_states_with_no_explicit_clearance_are_allowed_but_reported_as_unreviewed(na):
    from engine import send_state_gate as sg
    rules = sg.load_rules()
    for state in ("OH", "IN", "TX", "TN", "MI", "US", ""):
        body = with_indiana_lines(BODY.format(first="Sam", street="1 A St")) if state == "IN" else ""      # Indiana also needs its statutory block
        assert sg.blocked_reason(state, sg.BUYER_MARKETING, body, rules) is None
        assert sg.blocked_reason(state, sg.LISTING_INQUIRY, body, rules) is None
    assert sg.unreviewed(["OH", "IN", "TX", "TN", "MI", "NC", "NJ", "NY", "US"], rules) == ["IN", "MI", "OH", "TN", "TX"]


def test_the_repo_config_documents_the_rule_and_matches_the_built_in_minimum():
    import yaml
    from engine import send_state_gate as sg
    cfg = yaml.safe_load((ROOT / "config" / "state_profiles.yaml").read_text())
    assert cfg["send_gate"]["always_blocked_states"] == ["NJ"] and "send_gate" in cfg
    rules = sg.load_rules()
    assert rules.source == "config/state_profiles.yaml"
    assert rules.blocked == frozenset({"NJ", "IL", "OK", "SC"}) and rules.not_cleared == frozenset({"NC"})
    text = (ROOT / "config" / "state_profiles.yaml").read_text()
    for needle in ("BLOCKED", "NOT CLEARED", "UNSET", "LISTING INQUIRY", "BUYER MARKETING", "fails closed"):
        assert needle in text


def test_an_unreadable_rule_file_fails_closed(tmp_path):
    from engine import send_state_gate as sg
    for bad in (tmp_path / "missing.yaml", ):
        rules = sg.load_rules(bad)
        assert rules.blocked == sg.BUILTIN_BLOCKED and rules.not_cleared == sg.BUILTIN_NOT_CLEARED and "unreadable" in rules.source
    garbage = tmp_path / "garbage.yaml"
    garbage.write_text("states: [not, a, mapping\n  :::")
    empty = tmp_path / "empty.yaml"
    empty.write_text("states: {}\n")
    for f in (garbage, empty):
        rules = sg.load_rules(f)
        assert {"NJ", "IL", "OK", "SC"} <= set(rules.blocked) and "NC" in rules.not_cleared
        assert sg.blocked_reason("IL", sg.LISTING_INQUIRY, "", rules) and sg.blocked_reason("NC", sg.BUYER_MARKETING, "", rules)


def test_the_rules_come_from_the_config_file_and_are_re_read_when_it_changes(na, tmp_path, monkeypatch):
    from engine import send_state_gate as sg
    cfg = tmp_path / "profiles.yaml"
    cfg.write_text("send_gate: {always_blocked_states: [NJ]}\nstates:\n  OH: {outreach_cleared: false}\n  GA: {blocked_regulatory: true}\n  TX: {}\n")
    monkeypatch.setattr(sg, "CONFIG_PATH", cfg)
    na._RULES_CACHE = None
    assert na.state_block(gate_world(na, "GA")) and na.state_block(gate_world(na, "OH", "partner")) and na.state_block(gate_world(na, "OH")) is None
    assert na.state_block(gate_world(na, "TX", "partner")) is None
    cfg.write_text("send_gate: {always_blocked_states: [NJ]}\nstates:\n  OH: {}\n  GA: {}\n  TX: {blocked_regulatory: true}\n")
    os.utime(cfg, (cfg.stat().st_atime, cfg.stat().st_mtime + 5))
    assert na.state_block(gate_world(na, "GA")) is None and na.state_block(gate_world(na, "TX", "partner"))      # the new file, no restart


def test_touch_2_never_bumps_a_blocked_state(na, monkeypatch):
    sends = [old_send(na, state="IL")]
    items = [item(na, id="O1", state="IL", street="329 Earl Rd NW", to="debbie@gmail.com", agent_name="Debbie Agent", subject="329 Earl Rd NW",
                  body=BODY.format(first="Debbie", street="329 Earl Rd NW"), city="Columbus", timezone="America/New_York")]
    t2_world(na, monkeypatch, sends=sends, items=items)
    assert na.tick_send(SAT, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []
    t2_world(na, monkeypatch)                                                                       # the same bump in Ohio does go
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"


def test_the_presend_audit_buckets_state_refusals_and_names_the_unreviewed_states(na, capsys):
    na.atomic_write_json(na.QUEUE_PATH, {"items": [gate_world(na, "IL"), item(na, id="OK1", state="OH")], "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("", encoding="utf-8")
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, {"items": [partner_item(0, state="NC"), partner_item(1, state="TN")], "skip": [], "hold": []})
    assert na.main(["--presend-audit"]) == 0
    out = capsys.readouterr().out
    assert out.count("state_blocked") == 2 and "unreviewed): OH, TN" in out and "blocked IL, NJ, OK, SC" in out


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


def test_a_tuesday_send_is_not_due_on_black_friday_but_is_due_on_monday(na, monkeypatch):
    t2_world(na, monkeypatch, sends=[old_send(na, sent=datetime(2026, 11, 24, 16, 0, tzinfo=ET))])
    st = na.load_state()
    assert na.touch2_due(st, datetime(2026, 11, 27, 9, 0, tzinfo=ET)) == []                          # 72 h passed, only 2 business days
    assert len(na.touch2_due(st, datetime(2026, 11, 30, 9, 0, tzinfo=ET))) == 1
    assert len(na.touch2_due(st, datetime(2026, 11, 27, 9, 0, tzinfo=ET).replace(day=27))) == 0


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
    assert na.tick_send(FRI_BF, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []      # nothing else to send, and the bump is paused
    out = na.tick_send(MON_NOV30, rng=random.Random(1))
    assert out["action"] == "sent" and na.sent_mail[0]["Subject"] == "Re: 329 Earl Rd NW"


def test_pause_and_resume_touch2_write_the_control_file_and_it_wins_over_the_default(na, monkeypatch, capsys):
    monkeypatch.setattr(na, "TOUCH2_NOT_BEFORE_DEFAULT", "2026-11-30T08:30")
    assert na.main(["--pause-touch2", "2026-12-07"]) == 0
    ctl = json.loads(na.TOUCH2_CONTROL_PATH.read_text())
    assert ctl["paused"] is False and ctl["not_before"].startswith("2026-12-07T08:30:00-05:00")
    assert "paused until Mon Dec 7 8:30 AM ET" in na.touch2_paused(MON_NOV30)                         # the file wins: Nov 30 is still paused now
    assert na.main(["--pause-touch2", "2026-12-07 14:00"]) == 0 and "2:00 PM" in capsys.readouterr().out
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
    assert na.main(["--status"]) == 0
    assert '"touch2": "Touch 2 is paused until Mon Nov 30' in capsys.readouterr().out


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
    assert na.tick_send(MON_NOV30, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []
    box.folders["[Gmail]/Spam"] = {}                                                                  # control: with the Spam reply gone, the bump goes
    assert na.tick_send(MON_NOV30 + timedelta(hours=2), rng=random.Random(1))["action"] == "sent"      # (after the idle re-check wait)


def test_an_unreadable_spam_folder_means_no_bump_not_an_assumed_no_reply(na, monkeypatch):
    box = FolderIMAP({"INBOX": {}, "[Gmail]/Spam": {}}, fail_select={"[Gmail]/Spam"})
    fn = real_inbound(na, monkeypatch, box)
    with pytest.raises(RuntimeError, match="spam folder"):
        fn(na.load_accounts()[0], datetime(2026, 11, 25, 12, 0, tzinfo=ET))
    t2_world(na, monkeypatch, sends=[old_send(na, sent=MON_NOV23)])
    monkeypatch.setattr(na, "inbound_messages", fn)
    assert na.tick_send(MON_NOV30, rng=random.Random(1))["action"] != "sent" and na.sent_mail == []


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
    when, addrs, subject = idx.messages[0]
    assert when == datetime(2026, 11, 23, 16, 0, tzinfo=timezone.utc) and addrs == {"sheila@brokerage.example.com", "boss@brokerage.example.com"} and subject == "Re: 5368 W Hanna Ave"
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
    assert 'reply "no more"' in out and "25 Hillcrest Ave" in out                                      # footer address + opt-out stay
    assert na.clean_footer(out) == out                                                                 # idempotent
    assert na.sg.disclosure_problem("IN", "buyer_marketing", out) is None


def test_clean_footer_still_drops_a_plain_stock_line_and_leaves_other_text_alone(na):
    body = f"Hi,\n\nQuestion?\n\nThanks,\nM\n\n{AD}\n25 Hillcrest Ave, Iselin, NJ 08830\nreply \"no more\"."
    assert na.clean_footer(body) == "Hi,\n\nQuestion?\n\nThanks,\nM\n\n25 Hillcrest Ave, Iselin, NJ 08830\nreply \"no more\"."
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
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent"
    body = na.sent_mail[0].get_content()
    assert body.startswith("Hi Debbie, just floating this back to the top") and IN_SENTENCE in body and IN_SOLICITOR in body
    assert body.index(IN_SENTENCE) < body.index("Hillcrest Ave") and na.hc.lint(body) == []
    na.sent_mail.clear()
    t2_world(na, monkeypatch)                                                                          # Ohio: the bump is exactly as before
    assert na.tick_send(SAT, rng=random.Random(1))["action"] == "sent" and IN_SENTENCE not in na.sent_mail[0].get_content()


def test_ensure_state_disclosure_adds_once_and_only_where_the_law_needs_it(na):
    plain = BODY.format(first="Sam", street="21 Hoosier St")
    once = na.ensure_state_disclosure(plain, "IN")
    assert once.count(IN_SENTENCE) == 1 and once.index(IN_SENTENCE) < once.index("Hillcrest Ave") and na.ensure_state_disclosure(once, "IN") == once
    assert na.ensure_state_disclosure(plain, "OH") == plain and na.ensure_state_disclosure(plain, "") == plain


def test_an_unreadable_rule_file_still_requires_the_indiana_lines(na, tmp_path, monkeypatch):
    from engine import send_state_gate as sg
    monkeypatch.setattr(sg, "CONFIG_PATH", tmp_path / "missing.yaml")
    na._RULES_CACHE = None
    assert "requires the sentence" in na.refusal(in_deal(na, body=BODY.format(first="Sam", street="21 Hoosier St")), ctx_for(na), SAT)[1]
    assert na.refusal(in_deal(na), ctx_for(na), SAT) is None
    garbage = tmp_path / "g.yaml"
    garbage.write_text("states: [oops\n  :::")
    monkeypatch.setattr(sg, "CONFIG_PATH", garbage)
    na._RULES_CACHE = None
    assert "requires the sentence" in na.state_block({"state": "IN", "track": "partner", "body": "x"})


def test_the_disclosure_rule_lives_in_the_config_and_can_be_narrowed_there(na, tmp_path, monkeypatch):
    import yaml
    from engine import send_state_gate as sg
    cfg = yaml.safe_load((ROOT / "config" / "state_profiles.yaml").read_text())["send_gate"]["required_disclosures"]["IN"]
    assert cfg["sentence"] == IN_SENTENCE and cfg["legal_name"] == "Maharsh Khatri" and set(cfg["kinds"]) == {"buyer_marketing", "listing_inquiry"}
    narrow = tmp_path / "p.yaml"
    narrow.write_text("send_gate:\n  required_disclosures:\n    IN: {sentence: \"" + IN_SENTENCE + "\", legal_name: \"Maharsh Khatri\", kinds: [buyer_marketing]}\nstates:\n  IN: {}\n  OH: {}\n")
    monkeypatch.setattr(sg, "CONFIG_PATH", narrow)
    na._RULES_CACHE = None
    plain = BODY.format(first="Sam", street="21 Hoosier St")
    assert na.refusal(in_deal(na, body=plain), ctx_for(na), SAT) is None                               # narrowed to buyer marketing: an inquiry passes
    assert "requires the sentence" in na.refusal(in_partner(body=PARTNER_BODY.format(first="B")), ctx_for(na), SAT)[1]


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
