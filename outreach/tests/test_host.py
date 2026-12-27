# ruff: noqa: F811
from threading import Event

import pytest
from sqlalchemy import select

from db.models import Interaction, Lead, Property, Valuation
from outreach import bridge, events, host, reconciliation
from outreach.benchmark import START
from outreach.legacy import digest
from outreach.migration import jobs, locked
from outreach.store import blocked, open_store

from .test_integration import app, area  # noqa: F401


def approved(d, ids):
    d.update(ids)
    d.update(
        property_id=str(ids["property_id"]),
        approval_ref="ref",
        subject="Question",
        body="Khatri Acquisitions. Is 123 Example St available?",
        due=START,
    )
    d["approved_digest"] = digest(ids, "email", d["endpoint"], d["subject"], d["body"])
    return d


def test_timer_to_single_host_decision(app, area, decision, db, tmp_path):
    _, ids = area
    d = approved(decision, ids)
    assert bridge.publish(app, d) == "pending"
    assert bridge.publish(app, d) == "duplicate"
    records = []

    def deliver(e, review, keys, decision):
        records.append((keys, decision["id"]))
        return "submitted"

    for _ in range(2):
        host.cycle(
            app, tmp_path / "test.db", Event(), clock=lambda: START, deliver=deliver
        )
    assert records == [(ids, d["id"])]
    with app.connect() as c:
        assert c.execute(
            select(Interaction.outcome).order_by(Interaction.id)
        ).scalars().all() == ["outreach_due", "submitted"]
        assert bridge.position(c, "interactions") == 1


def test_mirror_restore_and_question(app, area, db, tmp_path):
    e = {
        "origin": "inbox",
        "source_id": "first",
        "channel": "email",
        "observed": START,
        "thread": "t",
        "property_id": "1",
        "party": "agent",
        "outcome": "inbound",
        "body": "Is it pending?",
        "endpoint": "t@example.invalid",
        "zone": "America/New_York",
        "evidence": "ref",
    }
    events.ingest(db, [e, e | {"body": "UNSUBSCRIBE", "source_id": "second"}], START)
    assert bridge.mirror(app, db, START) >= 4
    assert not bridge.mirror(app, db, START)
    with app.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT COUNT(*) FROM outreach_event WHERE kind='question'"
            ).scalar()
            == 1
        )
    other = open_store(tmp_path / "restored.db", create=True)
    try:
        bridge.recover_review(app, other, START + 120)
        assert blocked(other, "email", e["endpoint"])
    finally:
        other.close()


def test_escalation_and_lookup_only(app, area):
    _, ids = area
    with locked(app) as c:
        c.execute(
            jobs.insert().values(
                job_key=digest("u"),
                channel="email",
                state="uncertain",
                purpose="scheduled",
                recipient_hash=digest("r"),
                checked_at=START,
                **ids,
            )
        )
    calls = []

    def lookup(row):
        calls.append(row["job_key"])
        return "unknown"

    reconciliation.sweep(app, START + 599, lookup)
    with app.connect() as c:
        assert not c.exec_driver_sql("SELECT * FROM outreach_event").first()
    reconciliation.sweep(app, START + 600, lookup)
    assert len(calls) == 2
    assert (
        reconciliation.sweep(app, START + 660, lambda r: "submitted")["resolved"] == 1
    )
    assert reconciliation.sweep(app, START + 720, lookup)["checked"] == 0
    with app.connect() as c:
        assert (
            c.exec_driver_sql(
                "SELECT count(*) FROM outreach_event WHERE kind='uncertain_10m'"
            ).scalar()
            == 1
        )


def test_offer_ceiling_refresh(app, area):
    _, ids = area
    with locked(app) as c:
        c.execute(
            Property.__table__.update().values(city="Columbus", annual_taxes=2000)
        )
        c.execute(Lead.__table__.update().values(offer_amount=50000))
        d = {"offer_cents": 5000000, "market": "Columbus", "valuation_id": 1}
        with pytest.raises(ValueError):
            bridge.ceiling(c, ids, d)
        c.execute(
            Valuation.__table__.insert().values(
                property_id=ids["property_id"],
                arv_estimate=200000,
                est_repair_cost=25000,
                mao_conservative=70000,
            )
        )
        assert 5000000 <= bridge.ceiling(c, ids, d) <= 7000000
        c.execute(Valuation.__table__.update().values(mao_conservative=49999))
        with pytest.raises(ValueError):
            bridge.ceiling(c, ids, d)
