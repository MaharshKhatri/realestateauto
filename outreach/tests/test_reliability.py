# ruff: noqa: F811
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from threading import Event
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from db.models import InboundReply
from outreach import (
    MARKETS,
    bridge,
    events,
    feed,
    governor,
    intake,
    load,
    policy,
    promotion,
    release,
    scheduled,
)
from outreach.benchmark import START
from outreach.eligibility import Deferred
from outreach.legacy import digest
from outreach.migration import jobs, locked
from outreach.store import blocked

from .test_host import approved
from .test_integration import app, area  # noqa: F401
from .test_policy import evidence


def test_fast_commit_and_deadline(app, area):
    now = START + 86400
    prev = {"canary_hash": "test", "changed_at": START}
    with locked(app) as c:
        assert promotion.promote(c, prev, 49, now, evidence(now)) == "fast"
        due = c.exec_driver_sql("SELECT due FROM outreach_quality").scalar()
        assert promotion.quality_current(c, due - 1)
        assert not promotion.quality_current(c, due)
        assert (
            json.loads(
                c.exec_driver_sql(
                    "SELECT detail FROM outreach_audit WHERE kind='promotion'"
                ).scalar()
            )["path"]
            == "fast"
        )
        changed = evidence(now, 450)["reviews"]
        changed[0]["reviewer"] = "B"
        with pytest.raises(ValueError, match="sample"):
            promotion.complete(c, due - 1, changed)
        assert (
            promotion.complete(c, due - 1, evidence(now, 450)["reviews"])["passed"]
            == 450
        )
        assert promotion.quality_current(c, due + 1)


def test_preflight_funding(app, area, monkeypatch):
    from engine import sms_approval, sms_gateway, sms_transport

    s, _ = area
    s = s | {"telnyx": {}}
    monkeypatch.setattr(release, "mailbox", lambda *a: True)
    monkeypatch.setattr(sms_approval, "held", lambda *a: False)
    monkeypatch.setattr(sms_transport, "mode", lambda: "a2p_live")
    monkeypatch.setattr(
        sms_gateway.SMSGatewayConfig,
        "from_env",
        lambda: SimpleNamespace(state_dir=release.paths()[1].parent),
    )
    for balance, shortfall in [
        (None, None),
        (41999999, 1),
        (40000000, 2000000),
        (42000000, 0),
    ]:
        monkeypatch.setattr(
            release.telnyx,
            "probe",
            lambda p, b=balance: {"balance_micro_usd": b, "provider_ready": True},
        )
        check = release.preflight(s, app)
        assert check["checks"]["runway"] == (shortfall == 0)
        assert check["funding"]["shortfall_micro_usd"] == shortfall
        if shortfall != 0:
            assert not check["ready"]


def test_refused_auth_reuses_key_off_domain(app, area, decision, db, tmp_path):
    s, ids = area
    d = approved(decision, ids)
    d["mailbox"] = "pool6"
    bridge.publish(app, d)
    key = digest("email", d["id"], 1)
    calls = []

    def send(engine, review, linked, decision):
        with locked(app) as c:
            b = governor.reserve(
                c,
                key,
                "email",
                START,
                d["zone"],
                preferred="pool6",
                excluded=governor.exclusion(c, key, "pool6"),
                recipient="example.invalid",
            )
            if not calls:
                c.execute(
                    jobs.insert().values(
                        **ids,
                        job_key=key,
                        state="auth_refused",
                        channel="email",
                        purpose="scheduled",
                        recipient_hash=digest(d["endpoint"]),
                        checked_at=START,
                    )
                )
        calls.append(b)
        if len(calls) == 1:
            raise scheduled.AuthenticationRefused(b)
        return "submitted"

    states = [
        feed.once(
            app,
            tmp_path / "test.db",
            "email",
            Event(),
            deliver=send,
            clock=lambda: START,
        )
        for _ in range(3)
    ]
    assert states == ["pending", "submitted", "idle"]
    assert (
        calls[0] == "pool6"
        and calls[1] != "primary"
        and s["roster"][calls[1]].split("@")[1] != "example.invalid"
    )
    with app.connect() as c:
        assert c.exec_driver_sql("SELECT count(*) FROM outreach_dispatch").scalar() == 1
        assert (
            c.exec_driver_sql(
                "SELECT count(*) FROM outreach_event WHERE kind='mailbox_pause'"
            ).scalar()
            == 1
        )


def test_daily_cap_defers_same_key(app, area, decision, db, tmp_path):
    _, ids = area
    d = approved(decision, ids)
    bridge.publish(app, d)
    with locked(app) as c:
        for i in range(50):
            governor.reserve(c, digest("slot", i), "sms", START + i * 26, d["zone"])
        with pytest.raises(Deferred, match="daily"):
            governor.reserve(c, "51", "sms", START + 51 * 26, d["zone"])
    due = policy.window(START, d["zone"], tomorrow=True)

    def cap(*a):
        raise Deferred("capacity", due)

    def one(now, action):
        return feed.once(
            app,
            tmp_path / "test.db",
            "email",
            Event(),
            deliver=action,
            clock=lambda: now,
        )

    assert one(START, cap) == "pending"
    assert one(due - 1, cap) == "idle"
    assert one(due, lambda *a: "submitted") == "submitted"
    assert one(due, lambda *a: "submitted") == "idle"


@pytest.mark.parametrize("market", MARKETS)
def test_weekend_window(market):
    zone = MARKETS[market][1]
    at = int(datetime(2027, 1, 8, 21, tzinfo=ZoneInfo(zone)).timestamp())
    expected = int(datetime(2027, 1, 11, 8, tzinfo=ZoneInfo(zone)).timestamp())
    assert policy.window(at, zone) == expected
    assert policy.window(expected - 1, zone) == expected
    assert policy.window(expected, zone) == expected


@pytest.mark.parametrize(
    "kind,limit", [("hard_bounce", 4), ("complaint", 1), ("spam_placement", 1)]
)
def test_feedback_window_and_stop(app, area, db, kind, limit):
    _, ids = area
    with locked(app) as c:
        for i in range(100):
            k = digest(i)
            c.exec_driver_sql(
                "INSERT INTO outreach_dispatch VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    k,
                    "email",
                    "pool6",
                    "example.invalid",
                    "example.org",
                    "fixture",
                    START - 20000 + 200 * i,
                    START - 19900 + 200 * i,
                    0,
                ),
            )
            c.execute(
                jobs.insert().values(
                    **ids,
                    job_key=k,
                    state="submitted",
                    provider_id=f"p{i}",
                    channel="email",
                    purpose="scheduled",
                    recipient_hash=digest(f"person{i}@example.org"),
                    checked_at=START,
                )
            )
    for i in range(limit):
        e = {
            "channel": "email",
            "endpoint": f"person{i}@example.org",
            "origin": "desk",
            "source_id": str(i),
            "thread": str(i),
            "evidence": f"p{i}",
            "observed": START,
            "outcome": kind,
        }
        events.ingest(db, [e, e], START)
        bridge.mirror(app, db, START)
        with app.connect() as c:
            row = c.exec_driver_sql(
                "SELECT paused,halved,seeded FROM outreach_mailbox WHERE box='pool6'"
            ).first()
            assert (
                c.exec_driver_sql("SELECT count(*) FROM outreach_feedback").scalar()
                == i + 1
            )
            assert bool(row[0]) == (i == limit - 1 and kind != "spam_placement")
            assert bool(row[1]) == (kind == "spam_placement")
        if kind == "hard_bounce":
            assert blocked(db, "email", e["endpoint"], now=START + 86400 * 900)
    if kind != "spam_placement":
        with locked(app) as c:
            assert governor.resume(c, "pool6", "review", START + 1) == {
                "resumed": "pool6"
            }


def test_host_intake_changes_and_replay(app, area, db, tmp_path):
    _, ids = area
    path = tmp_path / "sms_compliance.db"
    with locked(app) as c:
        c.execute(
            InboundReply.__table__.insert().values(
                message_id="reply",
                from_email="buyer@example.invalid",
                lead_id=ids["lead_id"],
                body_text="UNSUBSCRIBE",
                received_at=datetime(2026, 12, 29, 9),
            )
        )
    with closing(sqlite3.connect(path)) as ledger, ledger:
        ledger.execute("""INSERT INTO inbound(provider,event_id,message_id,from_phone,to_phone,text,received_at,media_json,created_at)
            VALUES('telnyx','x','r','+12025550111','+12025550199','STOP','2026-12-29T15:00:00+00:00','[]','2026-12-29')""")
        ledger.execute(
            "INSERT INTO desk_sms_receipt VALUES('d','2025550111','sent','')"
        )
    assert intake.pull(app, db, path, START) == {
        "email": 1,
        "sms": 1,
        "receipt_changes": 1,
    }
    assert blocked(db, "email", "buyer@example.invalid") and blocked(
        db, "sms", "+12025550111"
    )
    assert sum(intake.pull(app, db, path, START).values()) == 0
    with closing(sqlite3.connect(path)) as ledger, ledger:
        ledger.execute("UPDATE desk_sms_receipt SET status='delivered'")
    assert intake.pull(app, db, path, START)["receipt_changes"] == 1
    assert bridge.mirror(app, db, START) > 0
    assert bridge.mirror(app, db, START) == 0


def test_stacked_day():
    r = load.simulate(days=1)
    assert r["days"][0]["total"] == 1500
    assert r["dispatch"] == r["replay_rejected"] == 1050
    assert r["segments"] == 50
    assert r["lost"] == r["duplicates"] == r["breaches"] == r["primary"] == 0


def test_incomplete_history_cannot_pass(db):
    from outreach import history
    from outreach.store import import_stops

    rows = [
        ("email", f"e{i}@example.invalid", "hard_bounce", f"register/{i}", None)
        for i in range(17)
    ]
    import_stops(db, rows[:-1])
    assert history.coverage(db, rows)["missing"] == 1
    assert not history.coverage(db, rows)["pass"]
    import_stops(db, rows)
    assert history.coverage(db, rows)["pass"]
    assert not history.populations({"rows": []})["pass"]


def test_shutdown_and_restart(app, area, decision, db, tmp_path):
    _, ids = area
    bridge.publish(app, approved(decision, ids))
    stop = Event()
    stop.set()

    def begin():
        return feed.once(
            app,
            tmp_path / "test.db",
            "email",
            stop,
            deliver=complete,
            clock=lambda: START,
        )

    def complete(*args):
        stop.set()
        return "submitted"

    assert begin() == "stopping"
    stop.clear()
    assert begin() == "submitted"
    stop.clear()
    assert begin() == "idle"


def test_slow_login_defers_next_domain_slot(app, area):
    with locked(app) as c:
        key = digest("slow")
        governor.reserve(
            c,
            key,
            "email",
            START,
            load.ZONE,
            recipient="example.invalid",
            required="pool1",
        )
        governor.handoff(c, key, START + 20)
        with pytest.raises(Deferred) as err:
            governor.plan(
                c,
                digest("next"),
                "email",
                START + 60,
                load.ZONE,
                recipient="other.invalid",
                required="pool2",
            )
        assert err.value.due == START + 80
        assert (
            governor.plan(
                c,
                digest("next"),
                "email",
                START + 80,
                load.ZONE,
                recipient="other.invalid",
                required="pool2",
            )[0]
            == "pool2"
        )


def test_host_smtp_refusal_and_reassignment(
    app, area, db, decision, monkeypatch, tmp_path
):
    """Exercise one timer worker, SMTP login exception, roster, host pool accounting and replay."""
    from engine import sender_pool
    from outreach import dispatch

    s, ids = area
    decision = approved(decision, ids)
    decision["mailbox"] = "pool6"
    accounts = [
        sender_pool.Account(
            "primary", "inbox@example.invalid", role="primary", daily_cap=0
        )
    ]
    accounts.extend(
        sender_pool.Account(box, address, password_env="TEST_SMTP_ONLY", daily_cap=125)
        for box, address in s["roster"].items()
    )
    monkeypatch.setenv("TEST_SMTP_ONLY", "offline")
    monkeypatch.setattr(sender_pool, "load_accounts", lambda: accounts)
    monkeypatch.setattr(release, "scope", lambda: s)

    def account(scope):
        return next(a for a in accounts if a.id == scope["mailbox"])

    monkeypatch.setattr(release, "mailbox", account)
    monkeypatch.setattr(dispatch, "mailbox", account)
    monkeypatch.setattr(scheduled.eligibility, "resolve_mx", lambda domain: True)
    monkeypatch.setattr(scheduled, "time", SimpleNamespace(time=lambda: START))
    monkeypatch.setattr(scheduled.conversation, "ENABLED", True)
    monkeypatch.setattr(scheduled.conversation, "may_send", lambda *a, **k: True)
    monkeypatch.setattr(scheduled.conversation, "record", lambda *a, **k: True)
    monkeypatch.setattr(
        dispatch.outbound_authorization,
        "authorize_email",
        lambda *a, **k: SimpleNamespace(allowed=True),
    )
    attempts = []
    messages = []

    class SMTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            return 250

        def starttls(self, context):
            return 220

        def login(self, user, password):
            attempts.append(user)
            if user == s["email"]:
                raise scheduled.smtplib.SMTPAuthenticationError(535, b"fixture refusal")

        def send_message(self, message, from_addr, to_addrs):
            messages.append((from_addr, to_addrs, str(message["Reply-To"])))
            return {}

    monkeypatch.setattr(scheduled.smtplib, "SMTP", lambda *a, **k: SMTP())
    assert bridge.publish(app, decision) == "pending"

    def one():
        return feed.once(
            app, tmp_path / "test.db", "email", Event(), clock=lambda: START
        )

    assert one() == "pending"
    assert one() == "submitted"
    assert one() == "idle"
    assert len(attempts) == 2 and attempts[0] == s["email"]
    assert attempts[1].split("@")[1] != attempts[0].split("@")[1]
    assert accounts[0].email not in attempts
    assert messages == [(attempts[1], [decision["endpoint"]], accounts[0].email)]
    with app.connect() as c:
        assert c.exec_driver_sql("SELECT count(*) FROM outreach_job").scalar() == 1
        assert c.exec_driver_sql("SELECT count(*) FROM outreach_dispatch").scalar() == 1
        assert (
            c.exec_driver_sql(
                "SELECT paused FROM outreach_mailbox WHERE box='pool6'"
            ).scalar()
            == "auth"
        )
        assert (
            c.exec_driver_sql(
                "SELECT count(*) FROM outreach_event WHERE kind='mailbox_pause'"
            ).scalar()
            == 1
        )


@pytest.mark.parametrize(
    "command", ["STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "HELP"]
)
def test_single_cycle_keywords(db, command):
    e = {
        "channel": "sms",
        "origin": "commands",
        "source_id": command,
        "endpoint": "+12025550113",
        "body": command,
        "outcome": "inbound",
        "thread": "thread",
        "evidence": "fixture",
        "observed": START,
    }
    assert events.ingest(db, [e], START)["recorded"] == 1
    assert bool(blocked(db, "sms", e["endpoint"])) == (command != "HELP")
    assert events.classify(command)[0] == ("help" if command == "HELP" else "opt_out")
    assert events.ingest(db, [e], START)["duplicate"] == 1
