import base64
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from outreach import MARKETS
from outreach.benchmark import START, batch
from outreach.events import archive, classify, history, ingest, webhook
from outreach.legacy import digest, point
from outreach.metrics import metrics
from outreach.queue import DAY, schedule, simulate_one
from outreach.store import (
    atomic,
    backup,
    blocked,
    downgrade,
    import_stops,
    open_store,
    restrict,
)


def test_ownership_and_downgrade(tmp_path, db):
    path = tmp_path / "other.db"
    con = sqlite3.connect(path)
    con.execute("create table contacts(id int)")
    con.close()
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(ValueError):
        open_store(path)
    with pytest.raises(FileExistsError):
        open_store(path, create=True)
    assert path.read_bytes() == before
    downgrade(db)
    assert db.execute("pragma user_version").fetchone()[0] == 0
    assert not db.execute("select name from sqlite_master").fetchall()


def test_nonempty_store_rollback_and_restore(tmp_path, db, decision, params):
    assert schedule(db, decision, START) == "queued"
    assert simulate_one(db, params, START) == "simulated"
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("update send_job set live_send_permitted=1")
    with pytest.raises(RuntimeError), atomic(db):
        restrict(db, "email", decision["endpoint"], "stop", "x")
        raise RuntimeError()
    assert not blocked(db, "email", decision["endpoint"])
    with atomic(db):
        restrict(db, "email", decision["endpoint"], "stop", "x")
    with pytest.raises(ValueError):
        downgrade(db)
    dest = tmp_path / "backup.db"
    backup(db, dest)
    with closing(open_store(dest)) as restored:
        assert blocked(restored, "email", decision["endpoint"]) == "stop"
        assert restored.execute("select stage from warmup").fetchone()[0] == 0
        assert restored.execute("select max(used) from rate_budget").fetchone()[0] == 1
        assert simulate_one(restored, params, START + 9 * DAY) == "idle"
        assert metrics(restored, START)["jobs"] == {"simulated": 1, "held": 2}


@pytest.mark.parametrize(
    "word",
    [
        "STOP",
        "quit",
        " stopall!",
        "End",
        "Unsubscribe",
        "cancel",
        "please remove me",
        "do not text me",
        "Don't contact me again",
        "No more emails",
        "stop contacting me",
        "opt-out",
    ],
)
def test_stop_across_mailboxes(db, decision, word):
    assert schedule(db, decision, START) == "queued"
    event = next(batch(0)) | {
        "body": word,
        "endpoint": decision["endpoint"],
        "party": decision["party"],
    }
    assert ingest(db, [event, event]) == {"recorded": 1, "duplicate": 1}
    assert blocked(db, "email", decision["endpoint"])
    assert (
        schedule(db, decision | {"id": "later", "mailbox": "pool2"}, START)
        == "restricted"
    )
    assert (
        schedule(
            db, decision | {"id": "other", "endpoint": "alias@example.invalid"}, START
        )
        == "restricted"
    )
    assert metrics(db, START)["jobs"] == {"held": 3}


def signed(key, doc, ts):
    raw = json.dumps(doc).encode()
    return raw, base64.b64encode(key.sign(ts.encode() + b"|" + raw)).decode()


def test_webhook_replay_wrong_signature_wrong_profile_and_stop(db, params, decision):
    key = Ed25519PrivateKey.generate()
    p = params["telnyx"]
    p["public_key"] = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    phone = "+12025550120"
    d = decision | {
        "channel": "sms",
        "endpoint": phone,
        "affirmative_consent": True,
        "line_type": "mobile",
    }
    assert schedule(db, d, START, line_query=lambda _: "mobile") == "queued"
    data = {
        "data": {
            "id": "e1",
            "event_type": "message.received",
            "occurred_at": datetime.fromtimestamp(START, UTC).isoformat(),
            "payload": {
                "messaging_profile_id": p["profile_id"],
                "id": "m1",
                "from": {"phone_number": phone},
                "to": [{"phone_number": p["number"]}],
                "text": "STOP",
            },
        }
    }
    ts = str(START)
    raw, sig = signed(key, data, ts)
    with pytest.raises(ValueError):
        webhook(db, raw + b" ", sig, ts, p, START)
    with pytest.raises(ValueError):
        webhook(db, raw, sig, ts, p, START + 301)
    assert not blocked(db, "sms", phone)
    assert webhook(db, raw, sig, ts, p | {"profile_id": "other"}, START) == {
        "invalid": 1
    }
    assert webhook(db, raw, sig, ts, p, START) == {"recorded": 1}
    assert blocked(db, "sms", phone) == "opt_out"
    assert metrics(db, START)["jobs"] == {"held": 2}
    assert webhook(db, raw, sig, ts, p, START) == {"duplicate": 1}
    data["data"].update(id="e2", event_type="message.finalized")
    data["data"]["payload"].update(
        {
            "from": {"phone_number": p["number"]},
            "to": [{"phone_number": phone, "status": "delivered"}],
        }
    )
    raw, sig = signed(key, data, ts)
    assert webhook(db, raw, sig, ts, p, START) == {"recorded": 1}
    assert metrics(db, START)["outcomes"] == {"inbound": 1, "delivered": 1}


def test_late_inbound_manual_link_and_mismatch(db):
    feed = batch(0)
    incoming, answer = next(feed), next(feed)
    assert ingest(db, [answer]) == {"recorded": 1}
    assert metrics(db, START)["exceptions"] == {"unlinked_manual": 1}
    ingest(db, [incoming])
    assert not metrics(db, START)["exceptions"]
    assert metrics(db, START)["sla"]["open"] == 0
    bad = answer | {"source_id": "bad", "property_id": "unit-b"}
    ingest(db, [bad])
    assert metrics(db, START)["exceptions"] == {"unlinked_manual": 1}
    assert db.execute("select answered_by from reply_sla").fetchone()[0] == digest(
        "synthetic", answer["source_id"]
    )


def test_changed_input_and_malformed(db):
    e = next(batch(0))
    assert ingest(
        db, [e, e, e | {"body": "STOP"}, None, {}, e | {"endpoint": "unusable"}]
    ) == {"recorded": 1, "duplicate": 1, "conflict": 1, "invalid": 3}
    assert blocked(db, "email", e["endpoint"])
    assert len(list(history(db, e["thread"]))) == 1
    assert archive(db, START + 91 * DAY) == 1
    assert next(iter(history(db, e["thread"])))["body"] == e["body"]
    assert ingest(db, [e]) == {"duplicate": 1}


def test_draft_or_delivery_cannot_satisfy_sla(db):
    feed = batch(0)
    e1, e2 = next(feed), next(feed)
    ingest(
        db,
        [
            e1,
            e2 | {"outcome": "draft"},
            e2 | {"outcome": "delivered", "source_id": "d"},
            e2 | {"source_id": "other", "endpoint": "other@example.invalid"},
        ],
    )
    assert metrics(db, START + 5 * 3600)["sla"]["past_4h"] == 1
    ingest(db, [e2 | {"source_id": "answered", "observed": START + 6 * 3600}])
    result = metrics(db, START + 7 * 3600)["sla"]
    assert result["open"] == 0 and result["answered_late"] == 1


def test_opt_out_quote_help_and_nonresponse(db):
    assert classify("Are you interested?\n> unsubscribe") == ("question", 0.7)
    assert classify("HELP")[0] == "help"
    assert classify("not interested")[0] == "not_now"
    ingest(db, [next(batch(0)) | {"zone": "Unknown/Zone", "body": "maybe"}])
    assert metrics(db, START)["sla"]["unknown_time"] == 1


@pytest.mark.parametrize("market", sorted(MARKETS))
def test_local_time(db, market, decision, params):
    zone = MARKETS[market][1]
    start = int(datetime(2026, 12, 29, 21, 0, tzinfo=ZoneInfo(zone)).timestamp())
    assert schedule(db, decision | {"zone": zone, "market": market}, start) == "queued"
    assert simulate_one(db, params, start) == "deferred"
    due = db.execute("select min(due) from send_job").fetchone()[0]
    assert datetime.fromtimestamp(due, ZoneInfo(zone)).hour == 8
    assert simulate_one(db, params, due) == "simulated"


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"party": "Resource Title"}, "prohibited_party"),
        ({"related_parties": ["Resource-Title LLC"]}, "prohibited_party"),
        ({"transaction": "Hamilton"}, "withdrawn_case_review"),
        ({"expires": START}, "stale_or_unknown"),
        ({"permission_until": START - 1}, "stale_or_unknown"),
        ({"identity_conflict": True}, "identity_review"),
        ({"zone": "???"}, "timezone_review"),
        ({"purpose": "deposit"}, "operator_decision"),
        ({"restrictions": ["withdrawn"]}, "hold"),
        ({"contact_verified": 1}, "missing_clearance"),
        (
            {"channel": "sms", "endpoint": "+12025550111", "line_type": "mobile"},
            "sms_evidence_required",
        ),
    ],
)
def test_holds(db, decision, change, expected):
    assert schedule(db, decision | change, START) == expected
    assert not metrics(db, START)["jobs"]


def test_check_after_enqueue_and_primary_hold(db, decision, params):
    assert schedule(db, decision, START) == "queued"
    assert schedule(db, decision, START) == "duplicate"
    params["mailboxes"][1]["operator_hold"] = True
    assert simulate_one(db, params, START) == "held"
    assert (
        schedule(db, decision | {"revision": 2, "mailbox": "primary"}, START)
        == "queued"
    )
    params["mailboxes"][0]["operator_hold"] = False
    assert simulate_one(db, params, START) == "held"
    assert (
        schedule(db, decision | {"revision": 3, "mailbox": "pool3"}, START) == "queued"
    )
    import_stops(db, [("domain", "example.invalid", "stop", "state", None)])
    assert simulate_one(db, params, START) == "idle"
    assert metrics(db, START)["jobs"] == {"held": 9}


def test_recheck_related_party_and_reply(db, decision, params):
    assert schedule(db, decision | {"related_parties": ["org2"]}, START) == "queued"
    import_stops(db, [("organization", "org2", "internal", "register", None)])
    assert simulate_one(db, params, START) == "held"
    assert schedule(db, decision | {"revision": 2}, START) == "queued"
    ingest(db, [next(batch(0)) | {"thread": decision["thread"]}])
    assert metrics(db, START)["jobs"]["replied"] == 3


def test_out_of_order_and_conflict(db, decision):
    assert schedule(db, decision, START) == "queued"
    assert schedule(db, decision | {"thread": "new"}, START) == "conflict"
    assert (
        schedule(db, decision | {"revision": 3, "approval": "retracted"}, START)
        == "hold"
    )
    assert schedule(db, decision | {"revision": 2}, START) == "stale_revision"
    assert metrics(db, START)["jobs"] == {"held": 3}


def test_unique_parallel_simulation(tmp_path, db, decision, params):
    schedule(db, decision, START)

    def tick(_):
        with closing(open_store(tmp_path / "test.db")) as conn:
            return simulate_one(conn, params, START)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(tick, range(16)))
    assert results.count("simulated") == 1 and results.count("idle") == 15
    assert metrics(db, START)["jobs"] == {"simulated": 1, "queued": 2}


def test_identity():
    assert point("email", "A.B+xyz@GoogleMail.com") == "ab@gmail.com"
    assert point("email", "A.B+tag@foo.com") == "a.b+tag@foo.com"
    assert point("sms", "(202) 555-0123") == "+12025550123"
    with pytest.raises(ValueError):
        point("sms", "555-1212")


def test_no_implicit_release_and_quiet_boundary(db, decision, params):
    from outreach.events import add_window_seconds

    assert classify("Can you stop by tomorrow?")[0] == "question"
    dt = datetime(2026, 10, 31, 20, 59, tzinfo=ZoneInfo("America/New_York"))
    due = add_window_seconds(int(dt.timestamp()), 180, "America/New_York")
    assert datetime.fromtimestamp(due, ZoneInfo("America/New_York")) == datetime(
        2026, 11, 1, 8, 2, tzinfo=ZoneInfo("America/New_York")
    )
    schedule(db, decision, START)
    ingest(
        db, [next(batch(0)) | {"thread": decision["thread"], "outcome": "manual_reply"}]
    )
    assert simulate_one(db, params, START) == "idle"


def test_abrupt_exit_no_partial_effect(tmp_path, db):
    import subprocess
    import sys

    code = """import os,sys
from outreach.store import open_store,atomic,restrict
db=open_store(sys.argv[1])
with atomic(db):
    restrict(db,'email','first@example.invalid','stop','test')
with atomic(db):
    restrict(db,'email','second@example.invalid','stop','test')
    os._exit(27)
"""
    run = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "test.db")], check=False
    )
    assert run.returncode == 27
    assert blocked(db, "email", "first@example.invalid")
    assert not blocked(db, "email", "second@example.invalid")
    assert db.execute("pragma integrity_check").fetchone()[0] == "ok"
