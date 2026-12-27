"""Exercise the installed application's models, repository, ledger and release boundaries."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db import repository
from db.models import Base, Lead, LeadStage
from engine import sender_pool, sms_gateway
from outreach import analysis, budget, dispatch, release, telnyx
from outreach import migration as m
from outreach.benchmark import START
from outreach.legacy import digest

from .test_evidence import DEST, OWN, make_ledger


@pytest.fixture
def app(tmp_path, monkeypatch):
    path = tmp_path / "app.db"
    monkeypatch.setenv("WHOLESALING_DATABASE_URL", "sqlite:///" + str(path))
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    raw = create_engine("sqlite:///" + str(path))
    Base.metadata.create_all(raw)
    raw.dispose()
    engine = m.engine_for(path)
    assert m.paths() == (path, tmp_path / "sms_compliance.db")
    return engine


def consent(directory, phones):
    with closing(sqlite3.connect(directory / "sms_compliance.db")) as con, con:
        con.executemany(
            "INSERT INTO consent VALUES (?,1,'written','America/New_York',0,'2030-01-01T00:00:00+00:00','2026-01-01')",
            [(n,) for n in phones],
        )


@pytest.fixture
def area(app, tmp_path, monkeypatch):
    make_ledger(tmp_path)
    consent(tmp_path, [DEST])
    s = {
        "sms": OWN,
        "mailbox": "pool6",
        "email": "pool@example.invalid",
        "email_cap": 26,
    }
    s["roster"] = {
        f"pool{i}": f"s{i}@gmail.com" if i <= 4 else f"s{i}@corp{(i - 5) // 2}.invalid"
        for i in range(1, 11)
    }
    s["roster"]["pool6"] = s["email"]
    m.upgrade(app)
    release.configure(app, s, START)
    with Session(app) as session, session.begin():
        p, _ = repository.upsert_property(
            session,
            {
                "parcel_id": "TEST-8",
                "county": "test",
                "street_address": "123 Example St",
            },
            source="test",
        )
        lead, _ = repository.ensure_lead(session, p, primary_source="test")
        person, _ = repository.upsert_contact(
            session,
            lead=lead,
            contact_type="seller",
            source="test",
            email="test@example.invalid",
            phone=DEST,
            dnc_status="clear",
        )
        session.flush()
        ids = {"property_id": p.id, "contact_id": person.id, "lead_id": lead.id}
    with m.locked(app) as c:
        c.execute(m.release.update().values(stage="ramp"))
        c.exec_driver_sql("UPDATE outreach_mailbox SET enabled=1")
        c.exec_driver_sql(
            "INSERT INTO outreach_quality VALUES(1,'standard',?,NULL,'{}','{}')",
            (START,),
        )
    monkeypatch.setattr(dispatch, "time", SimpleNamespace(time=lambda: START))
    monkeypatch.setattr(
        dispatch, "require_provider", lambda s: {"balance_micro_usd": 25000000}
    )
    return s, ids


def test_file_guards(app, tmp_path):
    with pytest.raises(FileNotFoundError):
        m.engine_for(tmp_path / "missing")
    with pytest.raises(FileNotFoundError):
        m.sms_check(tmp_path / "missing")
    assert not (tmp_path / "missing").exists()
    assert m.upgrade(app) == "installed"
    assert m.upgrade(app) == "existing"
    with app.connect() as c:
        assert c.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
        assert len(inspect(c).get_foreign_keys("outreach_job")) == 4
    m.downgrade(app)
    assert set(inspect(app).get_table_names()) == set(Base.metadata.tables)


def test_drift_refused(app):
    with m.locked(app) as c:
        c.exec_driver_sql("ALTER TABLE contacts RENAME COLUMN phone TO other")
    with pytest.raises(ValueError, match="contacts.phone"):
        m.upgrade(app)
    assert "outreach_release" not in inspect(app).get_table_names()


def test_incomplete_migration_is_never_overwritten(app):
    with m.locked(app) as c:
        m.release.create(c)
    with pytest.raises(ValueError):
        m.upgrade(app)
    assert "outreach_job" not in inspect(app).get_table_names()


def test_real_ledger(app, area, tmp_path):
    assert m.sms_check(tmp_path / "sms_compliance.db")["consent"] == 1
    with pytest.raises(ValueError):
        m.downgrade(app)
    with pytest.raises(IntegrityError), m.locked(app) as c:
        c.execute(
            m.jobs.insert().values(
                job_key="x",
                channel="sms",
                recipient_hash="a",
                purpose="canary",
                checked_at=START,
                state="queued",
            )
        )
    with pytest.raises(IntegrityError), m.locked(app) as c:
        c.execute(m.release.update().values(cap_micro_usd=60000001))


def test_parallel_reservation(app):
    m.upgrade(app)
    budget.reserve(app, "prior", 59990000, START, 60000000)

    def try_one(i):
        try:
            return budget.reserve(app, str(i), 10000, START, 10000)
        except ValueError as e:
            return str(e)

    with ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(try_one, range(8)))
    assert result.count(0) == 1 and result.count("monthly_budget_exhausted") == 7
    with pytest.raises(ValueError, match="balance"):
        budget.reserve(app, "new", 10000, START, 9999)
    assert budget.reserve(app, "next", 10000, START + 31 * 86400, 10000) == 59990000
    with pytest.raises(ValueError, match="already"):
        budget.reserve(app, "next", 10000, START + 31 * 86400, 10000)


@pytest.mark.parametrize(
    "value", ["202-555-0100", "12025550100", DEST, "(202) 555-0100"]
)
def test_e164(value):
    assert telnyx.e164(value) == DEST


@pytest.mark.parametrize(
    "value",
    ["+442079460123", "2029110100", "8005550100", "2025550100 ext 1", "202555010"],
)
def test_bad_number(value):
    with pytest.raises(ValueError):
        telnyx.e164(value)


@pytest.mark.parametrize(
    "kind,expect",
    [
        ("mobile", "queued"),
        ("fixed line", "email_only"),
        ("landline", "email_only"),
        ("voip", "line_type_hold"),
        ("unknown", "line_type_hold"),
        ("fixed line or mobile", "line_type_hold"),
    ],
)
def test_lookup_before_insert(app, area, monkeypatch, kind, expect):
    s, ids = area
    seen = []

    def fetch(path):
        seen.append(path)
        with app.connect() as c:
            assert not c.execute(select(m.jobs)).first()
            assert c.scalar(select(m.charges.c.cost_micro_usd)) == 10000
        return {"data": {"phone_number": DEST, "carrier": {"type": kind}}}

    real = telnyx.lookup
    monkeypatch.setattr(telnyx, "lookup", lambda phone: real(phone, fetch))
    key = digest("one")
    assert dispatch.enqueue(app, s, DEST, key, ids=ids) == expect
    assert seen == ["/number_lookup/%2B12025550100?type=carrier"]
    with app.connect() as c:
        assert c.scalar(select(func.count()).select_from(m.jobs)) == int(
            kind == "mobile"
        )
    with pytest.raises(ValueError):
        dispatch.enqueue(app, s, DEST, key, ids=ids)
    assert len(seen) == 1


def test_stop_during_lookup(app, area, monkeypatch, tmp_path):
    s, ids = area

    def revoke(phone):
        with closing(sqlite3.connect(tmp_path / "sms_compliance.db")) as db, db:
            db.execute(
                "INSERT INTO dnc(phone,reason,source,created_at) VALUES (?,'STOP','inbound','2026')",
                (phone,),
            )
        return "mobile"

    monkeypatch.setattr(telnyx, "lookup", revoke)
    with pytest.raises(ValueError, match="STOP"):
        dispatch.enqueue(app, s, DEST, digest("x"), ids=ids)
    with app.connect() as c:
        assert not c.execute(select(m.jobs)).first()


def test_unavailable_or_wrong_response():
    def slow(path):
        raise httpx.TimeoutException("read")

    assert telnyx.lookup(DEST, slow) == "unknown"
    for data in (
        {"phone_number": OWN, "carrier": {"type": "mobile"}},
        {"phone_number": DEST, "carrier": {"type": "mobile", "error_code": "1"}},
        {"phone_number": DEST, "valid_number": False, "carrier": {"type": "mobile"}},
    ):
        assert telnyx.lookup(DEST, lambda p, data=data: data) == "unknown"


def test_identity_and_stage(app, area):
    s, ids = area
    for bad in (dict(ids, property_id=900), dict(ids, contact_id=900)):
        with pytest.raises(ValueError, match="lead"):
            dispatch.enqueue(app, s, DEST, digest("x"), ids=bad)
    with m.locked(app) as c:
        c.execute(Lead.__table__.update().values(status_stage=LeadStage.DO_NOT_CONTACT))
    with pytest.raises(ValueError, match="lead"):
        dispatch.enqueue(app, s, DEST, digest("x"), ids=ids)
    with app.connect() as c:
        assert not c.execute(select(m.charges)).first()


def test_email_and_primary_hold(app, area, decision, db, tmp_path, monkeypatch):
    s, ids = area
    calls = []
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(tmp_path))
    monkeypatch.setenv("TEST_SMTP", "testonly")
    acct = sender_pool.Account(
        s["mailbox"], s["email"], password_env="TEST_SMTP", daily_cap=26
    )
    monkeypatch.setattr(sender_pool, "load_accounts", lambda: [acct])
    holds = tmp_path / "mailbox_holds.json"
    holds.write_text('{"primary":"hold","pool6":"hold"}')
    with pytest.raises(ValueError, match="hold"):
        release.mailbox(s, True)
    holds.write_text('{"primary":"hold"}')

    class FakeSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ehlo(self):
            calls.append("hello")

        def starttls(self, context):
            calls.append("TLS")

        def login(self, email, password):
            calls.append(email)

        def noop(self):
            return (250, "OK")

    monkeypatch.setattr(release.smtplib, "SMTP", lambda *a, **kw: FakeSMTP())
    assert release.mailbox(s, True) == acct
    assert calls == ["hello", "TLS", "hello", s["email"]]
    decision.update(property_id=str(ids["property_id"]), mailbox=s["mailbox"])
    monkeypatch.setattr(
        dispatch.outbound_authorization,
        "authorize_email",
        lambda **kw: SimpleNamespace(allowed=True),
    )
    key = dispatch.enqueue_email(app, s, ids, decision, db, "Review")
    with app.connect() as c:
        assert (
            c.scalar(select(m.jobs.c.channel).where(m.jobs.c.job_key == key)) == "email"
        )
    paused = release.abort(app, START + 1)
    assert not any(x["live_send_permitted"] for x in paused["senders"].values())
    with pytest.raises(ValueError, match="scope"):
        dispatch.enqueue_email(app, s, ids, decision, db, "Review")


def test_managed_gateway_refuses_no_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("OUTREACH_OPERATOR_CONFIG", str(tmp_path / "absent.json"))
    gateway = sms_gateway.SMSGateway(
        sms_gateway.SMSGatewayConfig(state_dir=tmp_path, default_from_number=OWN)
    )
    with pytest.raises(FileNotFoundError):
        gateway.send_sms(to=DEST, body="Check")
    with pytest.raises(sms_gateway.SMSPermissionError):
        gateway.ledger.queue_outbox(
            contact=None,
            from_number=OWN,
            body="Check",
            outbox_id="x",
            send_after=None,
            now=None,
        )


def test_projection_cases():
    r = analysis.projection(30, 25, 95, 1, 2)
    assert r["remaining_failures"] == 5 and r["projected_failure_pct"] == 5.0
    assert analysis.projection(0, 0, 0)["projected_failure_pct"] is None
    with pytest.raises(ValueError):
        analysis.projection(2, 3, 4)


def test_receipt_and_soak(app, area, tmp_path, monkeypatch):
    s, _ = area
    monkeypatch.setattr(release, "mailbox", lambda s: SimpleNamespace(daily_cap=26))
    with m.locked(app) as c:
        c.execute(m.release.update().values(stage="off", canary_hash="test"))
    assert release.advance(app, s, "seed", START)["stage"] == "seed"
    assert release.advance(app, s, "flip", START)["stage"] == "canary"
    with pytest.raises(ValueError, match="incomplete"):
        release.advance(app, s, "soak", START)
    with (
        m.locked(app) as c,
        closing(sqlite3.connect(tmp_path / "sms_compliance.db")) as db,
        db,
    ):
        for i in range(50):
            n = f"+1202555{100 + i:04d}"
            c.execute(
                m.jobs.insert().values(
                    job_key=digest(i),
                    channel="sms",
                    recipient_hash=digest(n),
                    purpose="canary",
                    line_type="mobile",
                    checked_at=START,
                    state="submitted",
                    provider_id=str(i),
                )
            )
            db.execute(
                "INSERT INTO desk_sms_receipt VALUES (?,?,?,?)",
                (str(i), n[2:], "delivered", "40021" if i == 0 else ""),
            )
    with pytest.raises(ValueError, match="rejected"):
        release.advance(app, s, "soak", START)
    with closing(sqlite3.connect(tmp_path / "sms_compliance.db")) as db, db:
        db.execute("UPDATE desk_sms_receipt SET errors=''")
    assert release.advance(app, s, "soak", START)["stage"] == "soak"
    with pytest.raises(ValueError, match="48 hours"):
        release.advance(app, s, "ramp", START + 48 * 3600 - 1)
    from .test_policy import evidence

    when = START + 48 * 3600
    info = release.advance(app, s, "ramp", when, evidence(when, 450))
    assert info["senders"]["sms"]["daily_cap"] == 50
    assert info["senders"]["email"]["daily_cap"] == 1000
    assert len(info["active_mailboxes"]) == 10
    assert info["promotion"] == "standard"


def test_canary_manifest(tmp_path):
    p = tmp_path / "canary.json"
    data = [
        {"internal": True, "phone": f"+1202555{100 + i:04d}", "approval_ref": "a"}
        for i in range(50)
    ]
    p.write_text(json.dumps(data))
    assert len(dispatch.canary_input(p)[0]) == 50
    data[0] = data[1]
    p.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="unique"):
        dispatch.canary_input(p)


def test_scoped_canary_real_gateway_no_network(
    app, area, tmp_path, params, monkeypatch
):
    """Run the actual gateway, replacing the clock, provider I/O and local release fixtures."""
    from engine import conversation, send_lockdown, sms_approval, sms_handoff

    t = params["telnyx"]
    t.update(live_send_permitted=True, monthly_cap_cents=6000)
    box = params["mailboxes"][6]
    box["live_send_permitted"] = True
    path = tmp_path / "op.json"
    path.write_text(json.dumps(params))
    for k, v in {
        "TELNYX_API_KEY": "test-only",
        "TELNYX_MESSAGING_PROFILE_ID": t["profile_id"],
        "TELNYX_PUBLIC_KEY": t["public_key"],
        "TELNYX_WEBHOOK_URL": t["webhook"],
        "TELNYX_MESSAGING_PROFILE_NAME": t["name"],
        "SMS_FROM_NUMBER": t["number"],
        "OUTREACH_OPERATOR_CONFIG": str(path),
        "OUTREACH_MAILBOX_ID": box["id"],
        "OUTREACH_MAILBOX": box["address"],
        "OUTREACH_SMS_MONTHLY_CAP_CENTS": "6000",
        "SMS_TRANSPORT_MODE": "a2p_live",
        "NATIONAL_AUTOPILOT_STATE_DIR": str(tmp_path),
    }.items():
        monkeypatch.setenv(k, v)
    s = release.scope()
    batch = digest("test")
    with m.locked(app) as c:
        c.execute(
            m.sender.update()
            .where(m.sender.c.channel == "email")
            .values(identity=s["email"])
        )
        c.execute(
            m.release.update().values(
                stage="canary", scope_hash=digest(s), canary_hash=batch
            )
        )
    monkeypatch.setattr(sms_approval, "ENABLED", False)
    monkeypatch.setattr(send_lockdown, "sms_block", lambda *a: "")
    monkeypatch.setattr(sms_handoff, "ENABLED", False)
    monkeypatch.setattr(conversation, "may_send", lambda *a, **kw: None)
    monkeypatch.setattr(conversation, "refused", lambda *a: False)
    monkeypatch.setattr(sms_gateway, "campaign_open", lambda *a: True)
    monkeypatch.setattr(telnyx, "lookup", lambda n: "mobile")
    calls = []

    def provider(self, **kwargs):
        calls.append(kwargs)
        return sms_gateway.ProviderResult("telnyx", "receipt1", "queued")

    monkeypatch.setattr(sms_gateway.TelnyxProvider, "send_sms", provider)
    key = digest("canary", batch, DEST)
    assert dispatch.enqueue(app, s, DEST, key, canary_hash=batch) == "queued"
    dispatch.transmit_canary(app, s, DEST, key, batch)
    assert len(calls) == 1 and calls[0]["from_number"] == OWN and calls[0]["to"] == DEST
    assert "STOP" in calls[0]["body"]
    with app.connect() as c:
        assert c.scalar(select(m.jobs.c.provider_id)) == "receipt1"
        assert c.scalar(select(func.sum(m.charges.c.cost_micro_usd))) == 40000
    with pytest.raises(ValueError):
        dispatch.transmit_canary(app, s, DEST, key, batch)
    assert len(calls) == 1


def test_snapshot_opening_and_projection(app, area, tmp_path):
    from outreach.control import run

    directory = tmp_path / "save"
    assert run("snapshot", directory)["integrity"] == "ok"
    assert (
        run("project", directory / "sms_compliance.db")["projected_failure_pct"] is None
    )
    with pytest.raises(FileExistsError):
        run("snapshot", directory)
    row = {
        "cost_micro_usd": 1000,
        "period": budget.month(START),
        "evidence_ref": "file",
    }
    assert budget.opening(app, row, START)["remaining_micro_usd"] == 59999000
    with pytest.raises(ValueError, match="already"):
        budget.opening(app, row, START)


@pytest.mark.parametrize("hold", [True, False])
def test_scheduled_email_scope_and_recheck(app, area, db, decision, monkeypatch, hold):
    from outreach import scheduled
    from outreach.store import restrict

    s, ids = area
    account = sender_pool.Account(
        s["mailbox"], s["email"], password_env="TEST_SMTP", daily_cap=26
    )
    sent = []
    monkeypatch.setenv("TEST_SMTP", "testonly")
    monkeypatch.setattr(release, "scope", lambda: s)
    monkeypatch.setattr(release, "mailbox", lambda s: account)
    monkeypatch.setattr(dispatch, "mailbox", lambda s: account)
    monkeypatch.setattr(release, "preflight", lambda s, e: {"ready": True})
    monkeypatch.setattr(scheduled.eligibility, "resolve_mx", lambda domain: True)
    monkeypatch.setattr(scheduled, "time", SimpleNamespace(time=lambda: START))
    monkeypatch.setattr(scheduled.conversation, "ENABLED", True)
    monkeypatch.setattr(scheduled.conversation, "may_send", lambda *a, **k: True)
    monkeypatch.setattr(scheduled.conversation, "record", lambda *a, **k: True)
    monkeypatch.setattr(sender_pool, "load_accounts", lambda: [account])
    monkeypatch.setattr(sender_pool, "pick_sender", lambda *a, **k: account)
    monkeypatch.setattr(sender_pool, "record_send", lambda *a, **k: None)
    monkeypatch.setattr(
        dispatch.outbound_authorization,
        "authorize_email",
        lambda *a, **kw: SimpleNamespace(allowed=True),
    )

    class MockSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def ehlo(self):
            pass

        def starttls(self, context):
            pass

        def login(self, user, password):
            if hold:
                restrict(db, "email", decision["endpoint"], "late", "test", now=START)

        def send_message(self, msg, **envelope):
            sent.append(envelope)
            return {}

    monkeypatch.setattr(scheduled.smtplib, "SMTP", lambda *a, **kw: MockSMTP())
    restrict(db, "email", "blocked@example.invalid", "hold", "test", now=START)
    decision.update(
        **ids,
        mailbox=s["mailbox"],
        approval_ref="test",
        due=START,
        subject="Question",
        body="Khatri Acquisitions. Is 123 Example St still available?",
    )
    decision["property_id"] = str(ids["property_id"])
    decision["approved_digest"] = digest(
        ids, "email", decision["endpoint"], decision["subject"], decision["body"]
    )
    if hold:
        with pytest.raises(ValueError, match="decision held"):
            scheduled.deliver_due(app, db, ids, decision)
        assert not sent
    else:
        assert scheduled.deliver_due(app, db, ids, decision) == "submitted"
        assert sent == [{"from_addr": s["email"], "to_addrs": [decision["endpoint"]]}]
    with pytest.raises(ValueError):
        scheduled.deliver_due(app, db, ids, decision)
    assert len(sent) == int(not hold)
    with app.connect() as c:
        checks = c.exec_driver_sql(
            "SELECT kind,detail FROM outreach_audit WHERE kind LIKE 'eligibility_%' ORDER BY seq"
        ).all()
    assert [(r[0], json.loads(r[1])["passed"]) for r in checks] == [
        ("eligibility_enqueue", True),
        ("eligibility_send", not hold),
    ]


def test_line_replay_uses_both_populations(tmp_path):
    from .test_evidence import outgoing

    path = make_ledger(tmp_path)
    with closing(sqlite3.connect(path)) as con, con:
        for i, status in enumerate(("sent", "failed", "failed", "sent", "unknown")):
            outgoing(con, str(i), None, status)
        con.execute(
            "UPDATE outbound SET to_phone='+12025550101' WHERE idempotency_key IN ('2','3')"
        )
    calls = []

    def classify(number):
        calls.append(number)
        return "mobile" if number == DEST else "email_only"

    r = analysis.replay_lines(path, OWN, classify)
    assert r["projected_failure_pct"] == 50 and len(calls) == 2
    assert r["excluded"] == {"email_only/sent": 1, "email_only/failed": 1}
    assert r["matched_and_excluded"]["unresolved"] == 1


def test_multisegment_is_logged_before_cost(app, area):
    from outreach.eligibility import SegmentError, log_segments

    for i, text in enumerate(["a" * 161, "^" * 81]):
        with pytest.raises(SegmentError):
            log_segments(app, digest(i), text, START)
    with app.connect() as c:
        assert c.exec_driver_sql(
            "SELECT segments,accepted FROM outreach_segment"
        ).all() == [(2, 0), (2, 0)]
        assert (
            c.exec_driver_sql(
                "SELECT count(*) FROM outreach_audit WHERE kind='segment_budget_rejected'"
            ).scalar()
            == 2
        )
        assert c.scalar(select(func.count()).select_from(m.charges)) == 0
