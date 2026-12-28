import json
import sqlite3
from contextlib import closing

import pytest

from outreach.benchmark import START
from outreach.legacy import reconcile, restrictions, snapshot
from outreach.metrics import metrics, router
from outreach.preflight import config, dns, preflight, provider_check
from outreach.queue import DAY, schedule, simulate_one
from outreach.review import canary_review, closing_review, review_scores, scenario
from outreach.store import blocked, import_stops

DEST = "+12025550100"
OWN = "+12025550199"


def make_ledger(tmp_path):
    from engine.sms_gateway import ComplianceLedger
    from engine.sms_transport import SCHEMA

    path = tmp_path / "sms_compliance.db"
    ComplianceLedger(path)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(SCHEMA)
    return path


def outgoing(db, ident, pid, state, error=None):
    db.execute(
        """INSERT INTO outbound(idempotency_key,to_phone,from_phone,body_sha256,status,provider,provider_message_id,created_at,updated_at,error)
    VALUES(?,?,?,'fixture',?,'fixture',?,'2026-12-10','2026-12-10',?)""",
        (ident, DEST, OWN, state, pid, error),
    )


def desk(db, ident, pid, status, phone=DEST):
    db.execute(
        "INSERT INTO desk_sms VALUES(?,?,?,'2026-12-10',1,1,?,?)",
        (ident, phone[2:], OWN[2:], status, pid),
    )


def receipt(db, pid, status, phone=DEST):
    db.execute(
        "INSERT INTO desk_sms_receipt VALUES(?,?,?,'')", (pid, phone[2:], status)
    )


def test_pinned_schemas_synthetic_populations(tmp_path):
    path = make_ledger(tmp_path)
    with closing(sqlite3.connect(path)) as con, con:
        for i in range(140):
            ident = "x" + str(i)
            pid = "m" + str(i) if i < 100 else None
            state = (
                "sent"
                if i < 100
                else "failed"
                if i < 131
                else "unknown"
                if i < 138
                else "reserved"
            )
            error = None
            if state == "failed":
                error = (
                    "40021"
                    if i < 124
                    else "backfill"
                    if i < 126
                    else "40002"
                    if i < 129
                    else "40012"
                    if i == 129
                    else "ssl timeout"
                )
            outgoing(con, ident, pid, state, error)
            if i < 96:
                receipt(con, pid, "delivered")
            if i < 91:
                desk(con, ident, pid, "delivered")
    original = path.read_bytes()
    audit = reconcile(path)
    assert audit["outbound"] == {
        "sent": 100,
        "failed": 31,
        "reserved": 2,
        "unknown": 7,
    }
    assert audit["receipts"] == {"delivered": 96} and audit["desk"] == {"delivered": 91}
    assert audit["dispositions"] == {
        "receipt_delivered": 96,
        "delivery_unconfirmed": 4,
        "reported_failed": 31,
        "reservation_review": 2,
        "unknown_no_id": 7,
    }
    assert len(audit["rows"]) == len({r["outbound_ref"] for r in audit["rows"]}) == 140
    assert not any(r["retry_permitted"] for r in audit["rows"])
    assert (
        sum(r["count"] for r in audit["failure_groups"] if r["code"] == "40021") == 24
    )
    assert DEST not in json.dumps(audit) and path.read_bytes() == original


def test_ambiguous_and_unlinked(tmp_path):
    path = make_ledger(tmp_path)
    with closing(sqlite3.connect(path)) as con, con:
        outgoing(con, "1", "one", "unknown")
        outgoing(con, "2", "two", "sent")
        desk(con, "2", "two", "delivered", "+12025550144")
        outgoing(con, "3", "three", "failed")
        receipt(con, "three", "delivered")
        receipt(con, "other", "delivered")
        outgoing(con, "4", "four", "sent")
        outgoing(con, "5", "four", "sent")
        receipt(con, "four", "delivered")
        outgoing(con, "6", None, "unknown")
        desk(con, "6", "six", "sent")
        receipt(con, "six", "delivered")
    audit = reconcile(path)
    assert audit["dispositions"] == {
        "lookup_required": 1,
        "receipt_delivered": 1,
        "conflict_review": 4,
    }
    assert len(audit["unlinked_receipts"]) == 3 and len(audit["unlinked_desk"]) == 1
    with snapshot(path) as read, pytest.raises(sqlite3.OperationalError):
        read.execute("delete from outbound")
    (tmp_path / "sms_compliance.db-wal").write_bytes(b"")
    with pytest.raises(ValueError):
        reconcile(path)


def test_stop_import_transaction(tmp_path, db):
    sms = make_ledger(tmp_path)
    with closing(sqlite3.connect(sms)) as con, con:
        con.execute(
            "INSERT INTO dnc VALUES(?,?,?,?)", (DEST, "Stop", "manual", "2026-12-20")
        )
    commercial = tmp_path / "commercial.db"
    with closing(sqlite3.connect(commercial)) as con, con:
        con.executescript("""create table dnc_entries(phone text);insert into dnc_entries values('2025550198');
                             create table mail_suppressions(address text);insert into mail_suppressions values('1 Test St');""")
    state = tmp_path / "sender.json"
    state.write_text(
        json.dumps(
            {
                "do_not_contact": ["Ab+c@gmail.com"],
                "bounced": {"bounce@example.invalid": 1},
                "backoff": {"delay@example.invalid": "2027-01-02T12:30:00+00:00"},
            }
        )
    )
    other = tmp_path / "dnc.json"
    other.write_text('["@blocked.invalid","bad address"]')
    with pytest.raises(ValueError):
        import_stops(
            db, restrictions(sms=sms, commercial=commercial, state=state, dnc=other)
        )
    assert not metrics(db, START)["restrictions"]
    other.write_text('["@blocked.invalid"]')
    for expected in (6, 0):
        assert (
            import_stops(
                db, restrictions(sms=sms, commercial=commercial, state=state, dnc=other)
            )
            == expected
        )
    assert blocked(db, "sms", DEST) and blocked(db, "sms", "+12025550198")
    assert blocked(db, "email", "ab@gmail.com") and blocked(
        db, "email", "other@blocked.invalid"
    )
    assert blocked(db, "email", "delay@example.invalid", now=START)
    assert not blocked(db, "email", "delay@example.invalid", now=START + 30 * DAY)


def test_simulation_caps(db, decision, params):
    for day, cap in enumerate([60, 85]):
        at = START + DAY * day
        for i in range(cap + 1):
            addr = f"d{day}i{i}"
            m = decision | {
                "id": addr,
                "party": addr,
                "endpoint": addr + "@example.invalid",
                "thread": addr,
                "created": at,
            }
            assert schedule(db, m, at) == "queued"
            # A previous day's deferred work consumes quota too.
            result = simulate_one(db, params, at + i * 181)
            assert result == ("simulated" if i < cap else "deferred")
    used = [
        r[0]
        for r in db.execute(
            "select used from rate_budget where scope='pool1' order by day"
        )
    ]
    assert used == [60, 85]
    assert not db.execute(
        "select id from send_job where live_send_permitted!=0"
    ).fetchone()


def test_spacing_and_cadence(db, decision, params):
    schedule(db, decision, START)
    assert simulate_one(db, params, START) == "simulated"
    other = decision | {
        "id": "alt",
        "party": "b",
        "endpoint": "b@example.invalid",
        "mailbox": "pool2",
    }
    schedule(db, other, START)
    assert simulate_one(db, params, START + 59) == "deferred"
    assert simulate_one(db, params, START + 60) == "simulated"
    assert simulate_one(db, params, START + 2 * DAY) == "idle"
    assert simulate_one(db, params, START + 3 * DAY) == "simulated"


def test_profile_verify_and_missing_key(tmp_path, params, monkeypatch):
    monkeypatch.delenv("TELNYX_API_KEY", raising=False)
    file = tmp_path / "pr.json"
    file.write_text(json.dumps(params))
    report = preflight(config(file), tmp_path, provider=True)
    assert (
        not report["live_send_permitted"]
        and report["telnyx"]["current"]["reason"] == "missing_or_mismatched_environment"
    )
    assert not any(r["live_cap"] for r in report["mailboxes"])
    t = params["telnyx"]
    responses = [
        {
            "data": {
                "id": t["profile_id"],
                "name": t["name"],
                "enabled": True,
                "webhook_url": t["webhook"],
            }
        },
        {
            "data": [
                {"messaging_profile_id": t["profile_id"], "phone_number": t["number"]}
            ],
            "meta": {"total_pages": 1},
        },
        {
            "campaignId": "c",
            "brandId": "b",
            "assignmentStatus": "ASSIGNED",
            "phoneNumber": t["number"],
        },
        {"campaignId": "c", "brandId": "b", "campaignStatus": "MNO_PROVISIONED"},
        {"brandId": "b", "identityStatus": "VERIFIED"},
    ]

    responses = (
        responses[2:]
        + responses[:2]
        + [{"data": {"currency": "USD", "balance": "1.00"}}]
    )

    def get(path):
        assert not path.startswith("/messages")
        return responses.pop(0)

    result = provider_check(t, get)
    assert (
        result["checked"] and result["number_profile_match"] and result["profile_match"]
    )
    assert not result["live_send_permitted"] and not responses
    assert not provider_check(t, lambda _: {})["checked"]
    assert "dns_errors" in dns("example.invalid", lambda *_: None)
    params["mailboxes"][0]["operator_hold"] = False
    file.write_text(json.dumps(params))
    with pytest.raises(ValueError):
        config(file)


def test_optional_health_adapter(tmp_path, db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    token = "test" * 10
    app = FastAPI()
    app.include_router(router(tmp_path / "test.db", token))
    with TestClient(app) as client:
        assert client.get("/outreach/health").status_code == 401
        result = client.get(
            "/outreach/metrics", headers={"Authorization": "Bearer " + token}
        ).json()
        assert not result["live_send_permitted"]
        assert result["simulated_depth"]["email"]["band"] == "page"


def test_pricing_real_binding_and_unsupported_markets():
    args = {
        "market": "Columbus",
        "arv": 20000000,
        "repairs": 2500000,
        "taxes": 200000,
        "seller_net": 8000000,
        "seller_costs": 75000,
        "other_costs": 100000,
        "fee_floor": 500000,
        "fee_target": 1000000,
    }
    result = scenario(**args)
    assert result["state"] == "operator_review"
    assert (
        result["required_gross_cents"] + result["fee_cents"] + args["other_costs"]
        <= result["ceiling_cents"]
    )
    assert result["cleared_proceeds_cents"] is None
    for change in [
        {"market": "Detroit"},
        {"market": "Memphis"},
        {"arv": 0},
        {"seller_net": 30000000},
        {"round_number": 5},
        {"party_conflict": True},
    ]:
        assert scenario(**(args | change))["state"] == "review"
    assert closing_review({"withdrawn": True})["open"] == ["refund_reconciliation"]
    assert closing_review({})["recognized_revenue_cents"] is None


def test_no_shortcut_to_acceptance():
    rows = [
        {
            "message_id": str(i),
            "status": "delivered" if i < 45 else "failed",
            "internal": True,
            "carrier_rejection": False,
        }
        for i in range(50)
    ]
    assert canary_review(rows)["pass"]
    rows[45]["carrier_rejection"] = True
    assert not canary_review(rows)["pass"]
    scores = [
        {
            "thread_id": str(i),
            "grounded": True,
            "tone": True,
            "one_ask": True,
            "no_invention": True,
            "next_step": i < 405,
            "reviewer": "fixture",
        }
        for i in range(450)
    ]
    assert review_scores(scores, 450)["pass"]
    assert not review_scores(scores[:-1], 450)["pass"]
    scores[0]["tone"] = False
    assert not review_scores(scores, 450)["pass"]


def test_session_expiry_is_evidence_only(tmp_path):
    path = make_ledger(tmp_path)
    with closing(sqlite3.connect(path)) as con, con:
        for i, until in enumerate(
            [None, "2026-12-01T00:00:00Z", "2027-01-01T12:00:00Z", "2026-12-10"]
        ):
            con.execute(
                "INSERT INTO consent(phone,sms_permitted,session_until,updated_at) VALUES (?,1,?,'2026-12-01')",
                (f"+1202555010{i}", until),
            )
    audit = reconcile(path, as_of=START)["consent"]
    assert audit["counts"] == {
        "total": 4,
        "flagged": 4,
        "flagged_not_business": 4,
        "expired": 1,
        "missing_expiry": 1,
        "unexpired": 1,
        "ambiguous_expiry": 1,
    }
    assert audit["live_send_permitted"] is False


def test_local_mailbox_check(tmp_path, params):
    path = tmp_path / "data/overnight_drops/mailbox_holds.json"
    path.parent.mkdir(parents=True)
    for payload, expected in [
        ("{}", "not_confirmed"),
        ('{"primary":"operator hold"}', "present"),
        ("{", "invalid"),
    ]:
        path.write_text(payload)
        r = preflight(params, tmp_path)
        assert r["checkout_primary_hold_file_entry"] == expected
        assert r["mailboxes"][0]["state"] == "operator_hold"
