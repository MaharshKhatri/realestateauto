"""2026-11-19 multi-inbox sender pool (engine/sender_pool.py, config/sender_accounts.yaml, core/mail.py): round-robin
with per-inbox caps, the per-mailbox circuit breaker (trip at >= 2.0% with >= 20 sends, recover under 1.5%), thread
stickiness, Reply-To = the primary, one mailbox = byte-identical behaviour, a Gmail block code trips one mailbox only,
a refused pool sign-in fails over once, and no password ever reaches a log, an exception sentence or the state.
All invented addresses and numbers; no real mail is sent."""
from __future__ import annotations

import json
import logging
import smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage

import pytest
import yaml

from core import mail as cmail
from core.config import settings
from db.models import FirmOutbox, InboundReply, SwarmState
from engine import agent_outreach as ao
from engine import cold_guard
from engine import firm_outbox as fo
from engine import sender_pool as sp
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY
from tests.test_agent_outreach import listed, postal  # noqa: F401 - pytest fixture
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE_ET
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture

NOW = datetime(2026, 11, 19, 10, 0)
PRIMARY_MAIL = "desk@primary.example"
PASSWORDS = {"SMTP_APP_PASSWORD": "primarysecret1234", "SMTP_APP_PASSWORD_2": "poolsecretaaaa2222",
             "SMTP_APP_PASSWORD_3": "poolsecretbbbb3333", "SMTP_APP_PASSWORD_4": "poolsecretcccc4444"}


def pool_cfg(n_pool: int = 3, *, caps: dict[str, int] | None = None, primary_enabled: bool = True,
             overflow: bool = True) -> dict:
    accounts = [{"id": "primary", "role": "primary", "password_env": "SMTP_APP_PASSWORD", "daily_cap": 1000,
                 "enabled": primary_enabled}]
    for i in range(2, 2 + n_pool):
        accounts.append({"id": f"pool{i}", "role": "pool", "email": f"send{i}@pool{i}.example",
                         "display_name": "Jordan Operator", "password_env": f"SMTP_APP_PASSWORD_{i}",
                         "daily_cap": 1000, "enabled": True})
    for a in accounts:
        a["daily_cap"] = (caps or {}).get(a["id"], a["daily_cap"])
    return {"accounts": accounts, "primary_overflow": overflow}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("SMTP_USER", PRIMARY_MAIL)
    for k, v in PASSWORDS.items():
        monkeypatch.setenv(k, v)

    def configure(**kw):
        path = tmp_path / "sender_accounts.yaml"
        path.write_text(yaml.safe_dump({"breaker": dict(sp.DEFAULT_BREAKER), **pool_cfg(**kw)}))
        monkeypatch.setattr(sp, "SENDER_FILE", path)
        monkeypatch.setitem(settings(), "sender_accounts", {})
    return configure


def send(db, acct, n: int, *, now=NOW, prefix="m", to_prefix="a"):
    for i in range(n):
        sp.record_send(db, acct, f"<{prefix}{acct}{i}@x.example>", to=f"{to_prefix}{acct}{i}@agents.example", now=now)


def sent_state(db) -> dict:
    row = db.get(SwarmState, sp.STATE_KEY)
    return row.value_json if row else {}


# -- config -----------------------------------------------------------------------------------------------------------
def test_shipped_file_has_only_the_primary_and_no_secrets(monkeypatch):
    monkeypatch.setenv("SMTP_USER", PRIMARY_MAIL)
    monkeypatch.setenv("SMTP_APP_PASSWORD", PASSWORDS["SMTP_APP_PASSWORD"])
    monkeypatch.setitem(settings(), "sender_accounts", {})
    text = sp.SENDER_FILE.read_text()
    accts = sp.load_accounts()
    assert [(a.id, a.role, a.email) for a in accts] == [("primary", "primary", PRIMARY_MAIL)]
    assert not sp.pool_active(accts)
    for n in (2, 3, 4, 5):                                   # four commented pool examples
        assert f"#   password_env: SMTP_APP_PASSWORD_{n}" in text
    assert "@example.com" in text and not any(v in text for v in PASSWORDS.values())
    assert "=" not in "".join(line for line in text.splitlines() if "password" in line.lower() and "env" not in line.lower()
                              and not line.lstrip().startswith("#"))
    assert all(not line.lstrip().startswith("- id: pool") for line in text.splitlines())


def test_local_settings_override_the_file_by_id_and_passwords_come_only_from_env(env, monkeypatch):
    env(n_pool=1)
    monkeypatch.setitem(settings(), "sender_accounts", {
        "accounts": [{"id": "pool2", "daily_cap": 7},
                     {"id": "pool9", "email": "Extra@Pool9.example", "password_env": "SMTP_APP_PASSWORD_9", "daily_cap": 5}],
        "breaker": {"min_sends": 30}})
    by_id = {a.id: a for a in sp.load_accounts()}
    assert by_id["pool2"].daily_cap == 7 and by_id["pool2"].email == "send2@pool2.example"      # field-by-field merge
    assert by_id["pool9"].email == "extra@pool9.example" and not by_id["pool9"].usable          # no env value: unusable
    assert sp._raw()[1]["min_sends"] == 30 and sp._raw()[1]["trip_rate"] == 0.02
    monkeypatch.setenv("SMTP_APP_PASSWORD_9", "ninth secret 9999")
    assert by_id["pool9"].password == "ninthsecret9999"                                         # cleaned like app passwords
    assert "ninthsecret9999" not in repr(by_id["pool9"]) and "ninthsecret9999" not in str(sp.status.__doc__)


def test_the_primary_address_always_comes_from_smtp_user(env):
    env()
    p = sp.primary_account()
    assert (p.email, p.password) == (PRIMARY_MAIL, PASSWORDS["SMTP_APP_PASSWORD"]) and not p.is_pool


# -- round-robin and caps ----------------------------------------------------------------------------------------------
def test_round_robin_visits_every_enabled_mailbox_in_order(env, db):
    env()
    order = []
    for i in range(8):
        a = sp.pick_sender(db, "cold", now=NOW)
        order.append(a.id)
        sp.record_send(db, a.id, f"<rr{i}@x.example>", now=NOW)
    assert order == ["primary", "pool2", "pool3", "pool4", "primary", "pool2", "pool3", "pool4"]


def test_a_disabled_primary_leaves_the_cold_rotation_but_still_answers_replies(env, db):
    env(primary_enabled=False)
    assert {sp.pick_sender(db, "cold", now=NOW).id for _ in range(6)} <= {"pool2", "pool3", "pool4"}
    assert sp.pick_sender(db, "reply", now=NOW).id == "primary"


def test_the_per_inbox_daily_cap_skips_a_full_mailbox_and_resets_the_next_eastern_day(env, db):
    env(caps={"pool2": 2})
    send(db, "pool2", 2)
    seen = {sp.pick_sender(db, "cold", now=NOW).id for _ in range(12)}
    assert "pool2" not in seen and seen
    assert any(sp.pick_sender(db, "cold", now=NOW + timedelta(days=1)).id == "pool2" for _ in range(6))
    late = NOW.replace(hour=23, minute=30)
    send(db, "pool3", 3, now=late, prefix="late")                              # the day is the Eastern date
    assert sp.status(db, late)["accounts"][2]["sent_today"] == 3
    assert sp.status(db, late + timedelta(hours=1))["accounts"][2]["sent_today"] == 0


def test_internal_sends_count_for_threads_but_not_for_the_cap_or_the_rate(env, db):
    env(caps={"pool2": 1})
    sp.record_send(db, "pool2", "<self1@x.example>", external=False, now=NOW)
    assert sp.status(db, NOW)["accounts"][1]["sent_today"] == 0
    assert sp.thread_account(db, "<reply@y.example>", ["<self1@x.example>"]) == "pool2"


def test_everyone_capped_falls_back_to_a_healthy_primary_else_none(env, db):
    env(n_pool=2, caps={"primary": 1, "pool2": 1, "pool3": 1})
    for a in ("primary", "pool2", "pool3"):
        send(db, a, 1)
    assert sp.pick_sender(db, "cold", now=NOW).id == "primary"                    # overflow: primary not tripped
    sp.trip(db, "primary", "gmail_block 5.7.1", days=7, now=NOW)
    assert sp.pick_sender(db, "cold", now=NOW) is None                            # primary tripped: no capacity
    assert sp.pick_sender(db, "reply", now=NOW).id == "primary"                   # answers still go from the primary


def test_overflow_can_be_turned_off(env, db):
    env(n_pool=1, caps={"primary": 1, "pool2": 1}, overflow=False)
    send(db, "primary", 1)
    send(db, "pool2", 1)
    assert sp.pick_sender(db, "cold", now=NOW) is None


def test_all_pool_mailboxes_tripped_the_primary_still_takes_cold_mail(env, db):
    env(n_pool=2)
    for a in ("pool2", "pool3"):
        sp.trip(db, a, "sign_in", hours=24, now=NOW)
    assert {sp.pick_sender(db, "cold", now=NOW).id for _ in range(5)} == {"primary"}


# -- circuit breaker --------------------------------------------------------------------------------------------------
def bounce(db, acct, n, *, now=NOW, prefix="m"):
    for i in range(n):
        assert sp.record_bounce(db, f"<{prefix}{acct}{i}@x.example>", now=now) == acct


@pytest.mark.parametrize("sends,hard,tripped", [
    (50, 1, True),        # exactly 2.0%
    (49, 1, True),        # 2.04%
    (51, 1, False),       # 1.96%
    (20, 1, True),        # 5% with the minimum sends
    (19, 1, False),       # 5.3% but under 20 sends: no verdict
    (100, 2, True),       # exactly 2.0%
    (100, 1, False),
])
def test_breaker_trips_at_exactly_two_percent_with_twenty_sends(env, db, sends, hard, tripped):
    env()
    send(db, "pool2", sends)
    bounce(db, "pool2", hard)
    assert (sp.status(db, NOW)["accounts"][1]["tripped"] == "bounce_rate") is tripped
    picked = {sp.pick_sender(db, "cold", now=NOW).id for _ in range(8)}
    assert ("pool2" in picked) is (not tripped)


def test_breaker_recovers_only_below_one_and_a_half_percent(env, db):
    env()
    send(db, "pool2", 50)
    bounce(db, "pool2", 1)
    assert sp.status(db, NOW)["tripped"] == ["pool2"]
    send(db, "pool2", 16, prefix="x")                       # 66 sends: 1.515%, still tripped
    assert sp.status(db, NOW)["tripped"] == ["pool2"]
    send(db, "pool2", 1, prefix="y")                        # 67 sends: 1.493%, back in rotation
    assert sp.status(db, NOW)["tripped"] == []
    send(db, "pool3", 200)
    bounce(db, "pool3", 3)                                  # exactly 1.5% is above the trip floor's recovery line
    assert sp.status(db, NOW)["tripped"] == []              # 1.5% < 2.0%: never tripped


def test_a_tripped_mailbox_at_exactly_one_and_a_half_percent_stays_tripped(env, db):
    env()
    send(db, "pool2", 150)
    bounce(db, "pool2", 3)                                  # 3 / 150 = exactly 2.0%: tripped on the third bounce
    assert sp.status(db, NOW)["tripped"] == ["pool2"]
    send(db, "pool2", 50, prefix="z")                       # 200 sends: exactly 1.5%, recovery needs strictly under it
    st = sp.status(db, NOW)["accounts"][1]
    assert (st["sent_7d"], st["hard_7d"]) == (200, 3) and st["tripped"] == "bounce_rate"
    send(db, "pool2", 1, prefix="y")                        # 201 sends: 1.49%
    assert sp.status(db, NOW)["tripped"] == []


def test_the_window_slides_so_old_bounces_stop_counting(env, db):
    env()
    send(db, "pool2", 25)
    bounce(db, "pool2", 1)
    assert sp.status(db, NOW)["tripped"] == ["pool2"]
    later = NOW + timedelta(days=8)
    assert sp.pick_sender(db, "cold", now=later) is not None
    assert sp.status(db, later)["tripped"] == []


def test_reset_lifts_the_trip_and_zeroes_the_bounce_count_but_keeps_todays_sends(env, db):
    env()
    send(db, "pool2", 30)
    bounce(db, "pool2", 3)
    assert sp.status(db, NOW)["tripped"] == ["pool2"]
    assert sp.reset(db, "pool2", NOW) == ["pool2"]
    row = sp.status(db, NOW)["accounts"][1]
    assert row["tripped"] is None and row["hard_7d"] == 0 and row["sent_today"] == 30
    send(db, "pool2", 1, prefix="after")
    assert sp.status(db, NOW)["tripped"] == []


def test_only_hard_bounces_count_and_each_message_counts_once(env, db):
    env()
    send(db, "pool2", 20)
    assert sp.record_bounce(db, "<mpool20@x.example>", hard=False, now=NOW) is None
    assert sp.status(db, NOW)["accounts"][1]["hard_7d"] == 0                       # a delay / 4.4.x / full inbox
    sp.record_bounce(db, "<mpool20@x.example>", now=NOW)
    sp.record_bounce(db, "<mpool20@x.example>", now=NOW)                           # the same DSN read twice
    assert sp.status(db, NOW)["accounts"][1]["hard_7d"] == 1
    assert sp.record_bounce(db, "<unknown@x.example>", now=NOW) is None
    assert sp.record_bounce(db, "apool21@agents.example", now=NOW) == "pool2"       # by address: the last mailbox that wrote
    assert sp.status(db, NOW)["accounts"][1]["hard_7d"] == 2


@pytest.mark.parametrize("text,hard", [
    ("550 5.1.1 The email account that you tried to reach does not exist", True),
    ("550 5.4.1 Recipient address rejected: Access denied", True),
    ("550 5.1.10 RESOLVER.ADR.RecipNotFound; not found", True),
    ("Delivery Status Notification (Delay) Status: 4.4.1", False),
    ("452 4.2.2 The email account is over quota", False),
    ("552 5.2.2 Mailbox full", False),
    ("550 5.7.1 unsolicited mail", False),
    ("421 4.7.28 unusual rate of unsolicited mail", False),
    ("", False),
])
def test_what_counts_as_a_hard_bounce(text, hard):
    assert cmail.hard_bounce_text(text) is hard


# -- threads ----------------------------------------------------------------------------------------------------------
def test_a_thread_stays_in_the_mailbox_that_started_it(env, db):
    env()
    sp.record_send(db, "pool3", "<open1@x.example>", to="agent@agents.example", now=NOW)
    ts = sp.thread_account(db, "<agentreply@y.example>", ["<open1@x.example>", "<agentreply@y.example>"])
    assert ts == "pool3"
    assert sp.thread_account(db, "<open1@x.example>") == "pool3"
    for _ in range(6):
        assert sp.pick_sender(db, "cold", thread_sender=ts, now=NOW).id == "pool3"
        assert sp.pick_sender(db, "reply", thread_sender=ts, now=NOW).id == "pool3"


def test_a_tripped_thread_mailbox_hands_replies_to_the_primary_and_nudges_to_the_rotation(env, db):
    env()
    sp.trip(db, "pool3", "gmail_block 5.7.1", days=7, now=NOW)
    assert sp.pick_sender(db, "reply", thread_sender="pool3", now=NOW).id == "primary"
    assert sp.pick_sender(db, "cold", thread_sender="pool3", now=NOW).id != "pool3"


def test_a_thread_the_map_does_not_know_belongs_to_the_primary(env, db):
    env()
    assert sp.thread_account(db, None) is None
    assert sp.thread_account(db, "<old@x.example>", ["<older@x.example>"]) == "primary"
    assert sp.pick_sender(db, "cold", thread_sender="primary", now=NOW).id == "primary"


def test_the_agents_stored_reply_leads_back_to_our_original_mailbox(env, db):
    env()
    sp.record_send(db, "pool2", "<ours1@x.example>", to="agent@agents.example", now=NOW)
    db.add(InboundReply(message_id="<theirs1@y.example>", in_reply_to="<ours1@x.example>",
                        references_json=["<ours1@x.example>"], from_email="agent@agents.example"))
    db.flush()
    # the desk answers THEIR message: in_reply_to is their id, which our map never saw
    assert sp.thread_account(db, "<theirs1@y.example>") == "pool2"


def test_thread_lookup_is_off_with_one_mailbox(db, monkeypatch):
    monkeypatch.setenv("SMTP_USER", PRIMARY_MAIL)
    monkeypatch.setenv("SMTP_APP_PASSWORD", PASSWORDS["SMTP_APP_PASSWORD"])
    monkeypatch.setitem(settings(), "sender_accounts", {})
    assert sp.thread_account(db, "<x@y.example>", ["<z@y.example>"]) is None


# -- headers ----------------------------------------------------------------------------------------------------------
def test_pool_mailboxes_send_from_themselves_with_reply_to_the_primary(env):
    env()
    msg = EmailMessage()
    msg["From"], msg["To"] = PRIMARY_MAIL, "agent@agents.example"
    pool2 = {a.id: a for a in sp.load_accounts()}["pool2"]
    sp.apply_headers(msg, pool2)
    assert msg["From"] == "Maharsh Khatri <send2@pool2.example>" and msg["Reply-To"] == PRIMARY_MAIL
    assert msg["From"].count("From") == 0 and len(msg.get_all("From")) == 1
    sp.apply_headers(msg, sp.primary_account())                  # a failed pool attempt is undone on the primary
    assert msg["From"] == f"Maharsh Khatri <{PRIMARY_MAIL}>" and msg["Reply-To"] is None


def test_display_name_is_independent_of_the_internal_operator_label(env, monkeypatch):
    env()
    monkeypatch.setitem(settings()["operator"], "name", "Jordan")
    monkeypatch.setitem(settings()["operator"], "company_name", "Jordan Operator")
    a = sp.Account(id="poolx", email="x@pool.example", role="pool")
    assert a.from_header() == "Maharsh Khatri <x@pool.example>"


def test_deliver_through_a_pool_mailbox_end_to_end(env, db, postal, tmp_path, monkeypatch):  # noqa: F811
    env(primary_enabled=False)
    RecSMTP.reset()
    lead, _ = listed(db)
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    ao.send_smtp(db, lead, p, now=NOW, smtp_factory=RecSMTP)
    (user, msg), = RecSMTP.sent
    assert user in {"send2@pool2.example", "send3@pool3.example", "send4@pool4.example"}
    assert msg["From"] == f"Maharsh Khatri <{user}>" and msg["Reply-To"] == PRIMARY_MAIL
    assert RecSMTP.logins == [(user, PASSWORDS[{"send2@pool2.example": "SMTP_APP_PASSWORD_2",
                                                "send3@pool3.example": "SMTP_APP_PASSWORD_3",
                                                "send4@pool4.example": "SMTP_APP_PASSWORD_4"}[user]])]
    assert sp.status(db, NOW)["accounts"][1:] and sum(r["sent_today"] for r in sp.status(db, NOW)["accounts"]) == 1
    # a nudge in the same thread leaves from the same mailbox, whatever the rotation says
    started = msg["Message-ID"]
    ts = sp.thread_account(db, "<agentreply@y.example>", [started])
    assert ts is not None and ts != "primary" and RecSMTP.sent[0][0].startswith("send" + ts[-1])


def test_deliver_cold_with_no_capacity_waits_instead_of_sending(env, db, postal, tmp_path):  # noqa: F811
    env(n_pool=1, caps={"primary": 0, "pool2": 0}, overflow=False)
    RecSMTP.reset()
    lead, _ = listed(db)
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    with pytest.raises(RuntimeError, match="no sender capacity"):
        ao.send_smtp(db, lead, p, now=NOW, smtp_factory=RecSMTP)
    assert RecSMTP.sent == []


# -- one mailbox = today ----------------------------------------------------------------------------------------------
def test_one_mailbox_is_byte_identical_and_writes_no_state_deliver(db, postal, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SMTP_USER", PRIMARY_MAIL)
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setitem(settings(), "sender_accounts", {})
    monkeypatch.setattr(ao, "new_message_id", lambda: "<fixed1@primary.example>")
    RecSMTP.reset()
    lead, _ = listed(db)
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    mid = ao.deliver(p, session=db, now=NOW, smtp_factory=RecSMTP)
    (user, msg), = RecSMTP.sent
    assert mid == "<fixed1@primary.example>" and user == PRIMARY_MAIL
    assert RecSMTP.logins == [(PRIMARY_MAIL, "abcdefghijklmnop")]                  # the cleaned app password, as before
    assert [k for k, _ in msg.items()][:4] == ["From", "To", "Subject", "Message-ID"]
    assert msg["From"] == f"Maharsh Khatri <{PRIMARY_MAIL}>" and msg["Reply-To"] is None
    assert {k for k, _ in msg.items()} <= {"From", "To", "Subject", "Message-ID", "Content-Type", "MIME-Version"}
    assert db.get(SwarmState, sp.STATE_KEY) is None and db.get(SwarmState, sp.THREADS_KEY) is None


def test_one_mailbox_is_byte_identical_and_writes_no_state_outbox(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "sender_accounts", {})
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    monkeypatch.setattr(ao, "new_message_id", lambda: "<fixed2@primary.example>")
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="buyer@shorebuyers.example")
    row = FirmOutbox(key="partner:one:1", stream="s1", priority=PRIORITY_PITCH, kind="partner_note",
                     to_email=t.email, subject="As-is in Monmouth", body="Hi, a note.", target_id=t.id, status="queued")
    db.add(row)
    db.commit()
    RecSMTP.reset()
    fo.send_due(now=TUE_ET, smtp_factory=RecSMTP, pace=False, limit=1)
    (user, msg), = RecSMTP.sent
    import os
    from engine import human_copy as hc
    expect = fo.compose(row, hc.operator(), "<fixed2@primary.example>", os.environ["SMTP_USER"].strip())
    assert msg.as_bytes() == expect.as_bytes() and msg["Reply-To"] is None
    assert db.get(SwarmState, sp.STATE_KEY) is None and db.get(SwarmState, sp.THREADS_KEY) is None


# -- failures ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["550 5.7.1 [x] Gmail has detected that this message is likely unsolicited mail",
                                  "421 4.7.28 Gmail has detected an unusual rate of unsolicited mail",
                                  "550 5.7.28 Gmail has detected that this message is suspicious"])
def test_a_gmail_block_code_trips_only_the_mailbox_that_got_it(env, db, text):
    env()
    pool3 = {a.id: a for a in sp.load_accounts()}["pool3"]
    code, _, rest = text.partition(" ")
    exc = smtplib.SMTPDataError(int(code), rest.encode())
    fo_ = sp.on_error(db, pool3, exc, kind="cold", now=NOW)
    assert fo_.handled and fo_.next is None
    assert sp.status(db, NOW)["tripped"] == ["pool3"]
    assert {sp.pick_sender(db, "cold", now=NOW).id for _ in range(9)} == {"primary", "pool2", "pool4"}
    assert cold_guard.paused(db, NOW) is None                  # cold_guard's account-wide pause was not touched
    until = datetime.fromisoformat(sent_state(db)["tripped"]["pool3"]["until"])
    assert timedelta(days=6, hours=23) < until - NOW <= timedelta(days=7)


def test_a_block_code_on_the_primary_still_goes_to_the_account_wide_pause(env, db):
    env()
    fo_ = sp.on_error(db, sp.primary_account(), smtplib.SMTPDataError(550, b"5.7.1 unsolicited"), kind="cold", now=NOW)
    assert not fo_.handled                                       # the caller runs cold_guard.note_error as before
    assert sp.status(db, NOW)["tripped"] == ["primary"]


def test_a_refused_pool_sign_in_trips_that_mailbox_and_goes_once_from_the_next(env, db):
    env(primary_enabled=False, n_pool=2)
    RecSMTP.reset()
    RecSMTP.fail_users = {"send2@pool2.example"}
    acct = {a.id: a for a in sp.load_accounts()}["pool2"]
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = acct.from_header(), "agent@agents.example", "Hi"
    msg.set_content("x")
    sp.apply_headers(msg, acct)
    sent_by = sp.smtp_send(msg, acct, RecSMTP, session=db, kind="cold", now=NOW)
    assert sent_by.id == "pool3" and RecSMTP.logins[0][0] == "send2@pool2.example" and RecSMTP.logins[1][0] == "send3@pool3.example"
    assert msg["From"] == "Maharsh Khatri <send3@pool3.example>" and msg["Reply-To"] == PRIMARY_MAIL
    assert sp.status(db, NOW)["tripped"] == ["pool2"] and sent_state(db)["tripped"]["pool2"]["why"] == "sign_in"


def test_every_pool_sign_in_refused_leaves_the_email_queued_not_a_batch_failure(env, db):
    env(primary_enabled=False, n_pool=1)
    RecSMTP.reset()
    RecSMTP.fail_users = {"send2@pool2.example"}
    acct = {a.id: a for a in sp.load_accounts()}["pool2"]
    msg = EmailMessage()
    msg["From"], msg["To"] = acct.from_header(), "agent@agents.example"
    with pytest.raises(sp.NoSenderCapacity):
        sp.smtp_send(msg, acct, RecSMTP, session=db, kind="cold", now=NOW)


def test_a_primary_sign_in_failure_is_still_fatal_and_a_pool_one_is_not(env, db, postal, tmp_path):  # noqa: F811
    env(primary_enabled=True, n_pool=1)
    lead, _ = listed(db)
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    RecSMTP.reset()
    RecSMTP.fail_users = {PRIMARY_MAIL}
    with pytest.raises(cmail.GmailSendError) as bad:           # round-robin starts on the primary
        ao.deliver(p, session=db, now=NOW, smtp_factory=RecSMTP)
    assert bad.value.fatal is True and bad.value.account is None and "My Setup" in str(bad.value)
    RecSMTP.fail_users = {"send2@pool2.example"}
    RecSMTP.reset(keep_fail=True)
    sp.reset(db)
    lead2, _ = listed(db, list_price=330_000)
    p2 = ao.build_packet(lead2, session=db, out_root=tmp_path)
    state = sent_state(db)
    state["rr"] = "primary"                                    # next in the rotation is pool2
    db.get(SwarmState, sp.STATE_KEY).value_json = state
    db.flush()
    # pool2 refuses, there is no other usable cold mailbox but the primary: it goes from the primary instead (failover once)
    RecSMTP.fail_users = {"send2@pool2.example"}
    ao.deliver(p2, session=db, now=NOW, smtp_factory=RecSMTP)
    assert RecSMTP.sent[-1][0] == PRIMARY_MAIL and sp.status(db, NOW)["tripped"] == ["pool2"]
    assert RecSMTP.sent[-1][1]["Reply-To"] is None and RecSMTP.sent[-1][1]["From"] == f"Maharsh Khatri <{PRIMARY_MAIL}>"


def test_a_pool_sign_in_failure_without_a_fallback_raises_a_non_fatal_error(env, db, postal, tmp_path):  # noqa: F811
    env(primary_enabled=False, n_pool=1)
    lead, _ = listed(db)
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    RecSMTP.reset()
    RecSMTP.fail_users = {"send2@pool2.example"}
    with pytest.raises(cmail.GmailSendError) as bad:
        ao.deliver(p, session=db, now=NOW, smtp_factory=RecSMTP)
    assert bad.value.fatal is False and bad.value.account == "pool2" and "extra sending mailbox" in str(bad.value)


def test_send_due_block_code_on_a_pool_mailbox_pauses_that_mailbox_not_all_cold_mail(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    monkeypatch.setenv("SMTP_APP_PASSWORD_2", PASSWORDS["SMTP_APP_PASSWORD_2"])
    cfg = pool_cfg(n_pool=1, primary_enabled=False)
    monkeypatch.setitem(settings(), "sender_accounts", cfg)
    monkeypatch.setattr(sp, "SENDER_FILE", sp.SENDER_FILE.with_name("no-such-sender-file.yaml"))
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="buyer@shorebuyers.example")
    db.add(FirmOutbox(key="partner:blk:1", stream="s1", priority=PRIORITY_PITCH, kind="partner_note", to_email=t.email,
                      subject="As-is in Monmouth", body="Hi, a note.", target_id=t.id, status="queued"))
    db.commit()
    RecSMTP.reset()
    RecSMTP.block_users = {"send2@pool2.example"}
    out = fo.send_due(now=TUE_ET, smtp_factory=RecSMTP, pace=False, limit=1)
    db.expire_all()
    assert out.get("error", "").startswith("SMTPDataError")
    assert sp.status(db, TUE_ET)["tripped"] == ["pool2"] and cold_guard.paused(db, TUE_ET) is None


def test_send_due_routes_cold_to_the_pool_and_replies_to_the_primary(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    monkeypatch.setenv("SMTP_APP_PASSWORD_2", PASSWORDS["SMTP_APP_PASSWORD_2"])
    monkeypatch.setitem(settings(), "sender_accounts", pool_cfg(n_pool=1, primary_enabled=False))
    monkeypatch.setattr(sp, "SENDER_FILE", sp.SENDER_FILE.with_name("no-such-sender-file.yaml"))
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="buyer@shorebuyers.example")
    t2 = fo.upsert_target(db, kind="flipper", stream="s1", email="other@shorebuyers.example")
    db.add(FirmOutbox(key="partner:rt:1", stream="s1", priority=PRIORITY_PITCH, kind="partner_note", to_email=t.email,
                      subject="As-is in Monmouth", body="Hi, a note.", target_id=t.id, status="queued"))
    db.add(FirmOutbox(key="reply:rt:2", stream="s1", priority=PRIORITY_REPLY, kind="reply", to_email=t2.email,
                      subject="Re: x", body="Answer.", target_id=t2.id, status="queued"))
    db.commit()
    RecSMTP.reset()
    fo.send_due(now=TUE_ET, smtp_factory=RecSMTP, pace=False, limit=5)
    by_to = {m["To"]: (u, m) for u, m in RecSMTP.sent}
    import os
    primary = os.environ["SMTP_USER"].strip()                  # the `live` fixture's My Setup address
    assert by_to[t2.email][0] == primary and by_to[t2.email][1]["Reply-To"] is None
    user, msg = by_to[t.email]
    assert user == "send2@pool2.example" and msg["Reply-To"] == primary and "send2@pool2.example" in msg["From"]
    assert f"mailto:{primary}" in (msg["List-Unsubscribe"] or "")     # unsubscribes reach the inbox the desk reads
    db.expire_all()
    assert db.get(SwarmState, sp.THREADS_KEY).value_json["msgs"] and sp.status(db, TUE_ET)["accounts"][1]["sent_today"] == 1


# -- secrets ----------------------------------------------------------------------------------------------------------
def test_no_password_reaches_a_log_an_exception_sentence_or_the_state(env, db, caplog, postal, tmp_path):  # noqa: F811
    env(primary_enabled=False, n_pool=2)
    caplog.set_level(logging.DEBUG)
    RecSMTP.reset()
    RecSMTP.fail_users = {"send2@pool2.example"}
    RecSMTP.echo_password = True                               # a hostile server that repeats the password back
    lead, _ = listed(db)
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    ao.deliver(p, session=db, now=NOW, smtp_factory=RecSMTP)    # pool2 refused, pool3 sends
    secret_blobs = [caplog.text, json.dumps(sent_state(db)), json.dumps(db.get(SwarmState, sp.THREADS_KEY).value_json),
                    json.dumps(sp.status(db, NOW, detail=True)), repr(sp.load_accounts())]
    exc = smtplib.SMTPAuthenticationError(535, ("bad credentials " + PASSWORDS["SMTP_APP_PASSWORD_2"]).encode())
    secret_blobs += [cmail.explain(exc, "send2@pool2.example", pool=True), cmail.explain(exc, PRIMARY_MAIL),
                     cmail.explain(RuntimeError("oops " + PASSWORDS["SMTP_APP_PASSWORD_3"]))]
    for blob in secret_blobs:
        for secret in PASSWORDS.values():
            assert secret not in blob and secret[:8] + secret[8:] not in blob
    assert "***" in secret_blobs[-1]


def test_status_has_no_addresses_unless_asked_and_never_a_password(env, db):
    env()
    st = sp.status(db, NOW)
    assert all("email" not in r for r in st["accounts"]) and st["active"] and st["capacity_left"] == 4000
    detail = sp.status(db, NOW, detail=True)
    assert detail["accounts"][1]["email"] == "send2@pool2.example"
    assert not any(s in json.dumps(detail) for s in PASSWORDS.values())


def test_status_with_one_mailbox_reads_no_state(db, monkeypatch):
    monkeypatch.setenv("SMTP_USER", PRIMARY_MAIL)
    monkeypatch.setenv("SMTP_APP_PASSWORD", PASSWORDS["SMTP_APP_PASSWORD"])
    monkeypatch.setitem(settings(), "sender_accounts", {})
    st = sp.status(db, NOW)
    assert st["active"] is False and st["capacity_left"] is None and [a["id"] for a in st["accounts"]] == ["primary"]


# -- core/mail ---------------------------------------------------------------------------------------------------------
def test_core_mail_helpers_keep_their_old_behaviour():
    assert cmail.is_fatal(smtplib.SMTPAuthenticationError(535, b"x")) is True
    assert cmail.is_fatal(smtplib.SMTPAuthenticationError(535, b"x"), pool=True) is False
    assert cmail.is_fatal(smtplib.SMTPRecipientsRefused({"a@b.example": (550, b"x")})) is False
    assert cmail.is_fatal(smtplib.SMTPServerDisconnected("x"), pool=True) is True
    assert cmail.GmailSendError("x").fatal is False and cmail.GmailSendError("x", fatal=True).account is None
    assert cmail.clean_app_password("abcd efgh-ijkl mnop") == "abcdefghijklmnop"
    assert "My Setup" in cmail.explain(smtplib.SMTPAuthenticationError(535, b"5.7.8 nope"), "me@x.example")
    assert cmail.format_address("", "a@b.example") == "a@b.example"
    assert cmail.format_address("Jörg Ünal", "a@b.example").endswith("<a@b.example>")


# -- helpers -----------------------------------------------------------------------------------------------------------
class RecSMTP:
    """A fake Gmail that records (login user, message) and can refuse sign-ins or answer with a Gmail block code."""
    sent: list = []
    logins: list = []
    fail_users: set = set()
    block_users: set = set()
    echo_password = False

    @classmethod
    def reset(cls, keep_fail: bool = False):
        cls.sent, cls.logins, cls.block_users, cls.echo_password = [], [], set(), False
        if not keep_fail:
            cls.fail_users = set()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        RecSMTP.logins.append((user, pw))
        self.user = user
        if user in RecSMTP.fail_users:
            raise smtplib.SMTPAuthenticationError(535, (b"5.7.8 Username and Password not accepted "
                                                        + (pw.encode() if RecSMTP.echo_password else b"")))

    def send_message(self, msg):
        if self.user in RecSMTP.block_users:
            raise smtplib.SMTPDataError(550, b"5.7.1 Gmail has detected that this message is likely unsolicited mail")
        RecSMTP.sent.append((self.user, msg))
