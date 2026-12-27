"""Private sidecar. Schema version 1, with transactional, empty-only downgrade."""

import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from . import VERSION
from .legacy import digest

APP_ID = 0x4F425331
SCHEMA = {
    "restriction": """id TEXT PRIMARY KEY, kind TEXT NOT NULL, target TEXT NOT NULL,
 reason TEXT NOT NULL, source TEXT NOT NULL, expires INTEGER, recorded INTEGER NOT NULL""",
    "observation": """id TEXT PRIMARY KEY, origin TEXT NOT NULL, source_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
 observed INTEGER NOT NULL, channel TEXT CHECK(channel IN ('email','sms')), outcome TEXT NOT NULL,
 endpoint TEXT NOT NULL, thread TEXT NOT NULL, party TEXT, property_id TEXT, prior TEXT, evidence TEXT NOT NULL,
 category TEXT NOT NULL, confidence REAL NOT NULL, body TEXT, compressed BLOB, UNIQUE(origin,source_id)""",
    "exception": """id TEXT PRIMARY KEY, kind TEXT NOT NULL, ref TEXT, details TEXT, recorded INTEGER NOT NULL, resolved INTEGER""",
    "reply_sla": """inbound TEXT PRIMARY KEY REFERENCES observation(id), due INTEGER, hard_due INTEGER,
 business_due INTEGER, answered_by TEXT REFERENCES observation(id), answered INTEGER""",
    "decision": """id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, revision INTEGER NOT NULL, fingerprint TEXT NOT NULL,
 details TEXT NOT NULL, thread TEXT NOT NULL, party TEXT NOT NULL, property_id TEXT NOT NULL,
 channel TEXT NOT NULL, endpoint TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER NOT NULL""",
    "send_job": """id TEXT PRIMARY KEY, decision_id TEXT NOT NULL REFERENCES decision(id),
 revision INTEGER NOT NULL, step INTEGER NOT NULL, due INTEGER NOT NULL, status TEXT NOT NULL,
 reason TEXT, sender TEXT, completed INTEGER, live_send_permitted INTEGER NOT NULL DEFAULT 0 CHECK(live_send_permitted=0)""",
    "rate_budget": """scope TEXT NOT NULL, day TEXT NOT NULL, used INTEGER NOT NULL CHECK(used>=0),
 last_at INTEGER NOT NULL, PRIMARY KEY(scope,day)""",
    "warmup": """scope TEXT PRIMARY KEY, stage INTEGER NOT NULL CHECK(stage>=0), last_day TEXT NOT NULL,
 paused INTEGER NOT NULL DEFAULT 0""",
}
INDEXES = [
    "CREATE INDEX pending_links ON exception(kind,ref) WHERE resolved IS NULL",
    "CREATE INDEX by_target ON restriction(kind,target)",
    "CREATE INDEX by_thread ON observation(thread,observed)",
    "CREATE INDEX by_endpoint ON observation(channel,endpoint,observed)",
    "CREATE INDEX by_prior ON observation(prior)",
    "CREATE UNIQUE INDEX revisions ON decision(logical_id,revision)",
    "CREATE INDEX by_party ON decision(party,property_id)",
    "CREATE INDEX work ON send_job(status,due)",
    "CREATE INDEX jobs_by_decision ON send_job(decision_id)",
    "CREATE INDEX by_route ON decision(channel,endpoint)",
    "CREATE INDEX open_sla ON reply_sla(answered,due)",
]


@contextmanager
def atomic(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise


def open_store(path, *, create=False):
    path = Path(path)
    if create:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError("Expected private mode 0600 sidecar")
    db = sqlite3.connect(
        path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=30
    )
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA foreign_keys=ON")
        if create:
            with atomic(db):
                if db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                    raise ValueError("Nonempty store")
                for name, columns in SCHEMA.items():
                    db.execute(f"CREATE TABLE {name} ({columns})")
                for statement in INDEXES:
                    db.execute(statement)
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.execute(f"PRAGMA user_version={VERSION}")
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or db.execute("PRAGMA user_version").fetchone()[0] != VERSION
        ):
            raise ValueError("Unknown store or version")
        if {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        } != set(SCHEMA):
            raise ValueError("Unexpected schema")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db
    except BaseException:
        db.close()
        raise


def downgrade(db):
    with atomic(db):
        if (
            db.execute("PRAGMA application_id").fetchone()[0] != APP_ID
            or db.execute("PRAGMA user_version").fetchone()[0] != VERSION
        ):
            raise ValueError("Unknown database")
        if any(
            db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone() for name in SCHEMA
        ):
            raise ValueError(
                "Preserve evidence. Only unused sidecars may be downgraded."
            )
        for name in reversed(SCHEMA):
            db.execute(f"DROP TABLE {name}")
        db.execute("PRAGMA user_version=0")
        db.execute("PRAGMA application_id=0")


def flag(db, kind, ref, details, now):
    db.execute(
        "INSERT OR IGNORE INTO exception VALUES (?,?,?,?,?,NULL)",
        (digest(kind, ref, details), kind, ref, details, now),
    )


def blocked(db, channel, endpoint, party="", organization="", transaction="", now=0):
    targets = [
        (channel, endpoint),
        ("party", party),
        ("organization", organization),
        ("transaction", transaction),
    ]
    if channel == "email":
        targets.append(("domain", endpoint.split("@")[-1]))
    for kind, value in targets:
        if not value:
            continue
        row = db.execute(
            "SELECT reason FROM restriction WHERE kind=? AND target=? AND (expires IS NULL OR expires>?) ORDER BY expires LIMIT 1",
            (kind, value.strip().casefold(), now),
        ).fetchone()
        if row:
            return row[0]
    return None


def restrict(db, kind, target, reason, source, expires=None, *, now=None):
    now = int(time.time()) if now is None else now
    args = (kind, target.strip().casefold(), reason, source, expires)
    if not args[1] or not source or not reason:
        raise ValueError("Incomplete restriction")
    changed = db.execute(
        "INSERT INTO restriction VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (digest(*args), *args, now),
    ).rowcount
    if changed and (expires is None or expires > now):
        if kind in {"email", "sms"}:
            predicate, params = "channel=? AND endpoint=?", (kind, args[1])
        elif kind == "domain":
            predicate, params = (
                "channel='email' AND substr(endpoint,instr(endpoint,'@')+1)=?",
                (args[1],),
            )
        elif kind in {"party", "transaction", "organization"}:
            predicate, params = f"lower(json_extract(details,'$.{kind}'))=?", (args[1],)
        else:
            raise ValueError("Unknown restriction scope")
        db.execute(
            f"""UPDATE send_job SET status='held',reason='restricted' WHERE status='queued'
                        AND decision_id IN (SELECT id FROM decision WHERE {predicate})""",
            params,
        )
    return changed


def import_stops(db, records):
    with atomic(db):
        return sum(restrict(db, *record) for record in records)


def backup(db, dest):
    path = Path(dest)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    copy = sqlite3.connect(path)
    try:
        db.backup(copy)
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Backup failed validation")
    finally:
        copy.close()
