"""Explicit additive migration for realestateauto. Never bootstrap a missing application DB."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    inspect,
    select,
)
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from core import config
from db.models import (
    Contact,
    DncEntry,
    InboundReply,
    Interaction,
    Lead,
    MailSuppression,
    Property,
    Valuation,
)
from engine import desk_state, sqlite_safe

VERSION = 1
LIMIT_MICRO_USD = 60_000_000
BASE = (
    Contact,
    DncEntry,
    InboundReply,
    Interaction,
    Lead,
    MailSuppression,
    Property,
    Valuation,
)
SMS = {
    "dnc": "phone reason source created_at",
    "consent": "phone sms_permitted consent_source timezone business_line session_until updated_at",
    "outbound": "idempotency_key to_phone from_phone provider_message_id status created_at error",
    "desk_sms": "id phone from_number provider_id status parts",
    "desk_sms_receipt": "provider_id phone status errors",
    "inbound": "provider event_id message_id from_phone to_phone received_at text",
    "outbox": "id to_phone from_phone status",
}
metadata = MetaData()
release = Table(
    "outreach_release",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("version", Integer, nullable=False),
    Column("stage", String(16), nullable=False),
    Column("changed_at", Integer, nullable=False),
    Column("cap_micro_usd", Integer, nullable=False),
    Column("scope_hash", String(64)),
    Column("canary_hash", String(64)),
    CheckConstraint("id=1 AND version=1 AND cap_micro_usd BETWEEN 0 AND 60000000"),
    CheckConstraint("stage IN ('off','seed','canary','soak','ramp')"),
)
sender = Table(
    "outreach_sender",
    metadata,
    Column("channel", String(8), primary_key=True),
    Column("identity", String(160), nullable=False),
    Column("daily_cap", Integer, nullable=False),
    Column(
        "live_send_permitted",
        Boolean(create_constraint=True),
        nullable=False,
        server_default="0",
    ),
    CheckConstraint("channel IN ('email','sms') AND daily_cap>0"),
)
charges = Table(
    "outreach_charge",
    metadata,
    Column("operation", String(96), primary_key=True),
    Column("period", String(7), nullable=False, index=True),
    Column("cost_micro_usd", Integer, nullable=False),
    Column("recorded_at", Integer, nullable=False),
    CheckConstraint("cost_micro_usd>0"),
)
jobs = Table(
    "outreach_job",
    metadata,
    Column("job_key", String(64), primary_key=True),
    Column("channel", ForeignKey(sender.c.channel), nullable=False),
    Column("lead_id", ForeignKey(Lead.id)),
    Column("property_id", ForeignKey(Property.id)),
    Column("contact_id", ForeignKey(Contact.id)),
    Column("recipient_hash", String(64), nullable=False),
    Column("purpose", String(16), nullable=False),
    Column("line_type", String(20)),
    Column("checked_at", Integer, nullable=False),
    Column("state", String(24), nullable=False),
    Column("provider_id", String(255), unique=True),
    Column(
        "live_send_permitted",
        Boolean(create_constraint=True),
        nullable=False,
        server_default="0",
    ),
    CheckConstraint("channel IN ('sms','email')"),
    CheckConstraint("channel!='sms' OR (line_type IS NOT NULL AND line_type='mobile')"),
    CheckConstraint(
        "purpose='canary' OR (purpose='scheduled' AND contact_id IS NOT NULL AND lead_id IS NOT NULL AND property_id IS NOT NULL)"
    ),
)
TABLES = [release, sender, charges, jobs]


def paths():
    config.settings()
    url = make_url(config.database_url())
    if (
        url.get_backend_name() != "sqlite"
        or not url.database
        or url.database == ":memory:"
        or url.query
    ):
        raise ValueError("file-backed SQLite required")
    root = Path(os.environ.get("SMS_STATE_DIR") or desk_state.directory())
    return Path(url.database).resolve(), (root / "sms_compliance.db").resolve()


@contextmanager
def source(path):
    """A live WAL reader. No immutable flag, auto-repair, or creation on absence."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path.name)
    db = sqlite3.connect(
        path.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=sqlite_safe.BUSY_MS / 1000,
    )
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def sms_check(path):
    with source(path) as db:
        missing = {}
        for name, columns in SMS.items():
            actual = {r["name"] for r in db.execute(f"PRAGMA table_info({name})")}
            gap = set(columns.split()) - actual
            if gap:
                missing[name] = sorted(gap)
        if missing:
            raise ValueError("SMS schema mismatch " + str(missing))
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("SMS integrity failure")
        return {
            name: db.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
            for name in SMS
        }


def engine_for(path):
    path = Path(path).resolve(strict=True)

    def connect():
        db = sqlite3.connect(
            path.as_uri() + "?mode=rw", uri=True, timeout=sqlite_safe.BUSY_MS / 1000
        )
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA synchronous=FULL")
        return db

    return create_engine("sqlite://", creator=connect, poolclass=NullPool)


@contextmanager
def locked(engine):
    with engine.connect() as con:
        con.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield con
            con.commit()
        except BaseException:
            con.rollback()
            raise


def check(con, installed=False):
    reader = inspect(con)
    names = set(reader.get_table_names())
    for table in [m.__table__ for m in BASE] + (TABLES if installed else []):
        if table.name not in names:
            raise ValueError("missing " + table.name)
        columns = {c["name"]: c["type"] for c in reader.get_columns(table.name)}
        for c in table.c:
            if (
                c.name not in columns
                or c.type._type_affinity is not columns[c.name]._type_affinity
            ):
                raise ValueError("column mismatch " + table.name + "." + c.name)
        if reader.get_pk_constraint(table.name)["constrained_columns"] != [
            c.name for c in table.primary_key
        ]:
            raise ValueError("key mismatch " + table.name)
        if installed and table in TABLES:
            actual = {
                (
                    tuple(f["constrained_columns"]),
                    f["referred_table"],
                    tuple(f["referred_columns"]),
                )
                for f in reader.get_foreign_keys(table.name)
            }
            required = {
                ((fk.parent.name,), fk.column.table.name, (fk.column.name,))
                for fk in table.foreign_keys
            }
            if required != actual:
                raise ValueError("foreign key mismatch " + table.name)
            clean = lambda s: "".join(s.lower().split()).strip("()")
            checks = {
                clean(r["sqltext"]) for r in reader.get_check_constraints(table.name)
            }
            expected = {
                clean(str(c.sqltext))
                for c in table.constraints
                if isinstance(c, CheckConstraint)
                and not getattr(c, "_type_bound", False)
            }
            if not expected.issubset(checks):
                raise ValueError("constraint mismatch " + table.name)
    if (
        installed
        and con.scalar(select(release.c.version).where(release.c.id == 1)) != VERSION
    ):
        raise ValueError("release schema mismatch")


def upgrade(engine):
    with locked(engine) as con:
        check(con)
        present = {t.name for t in TABLES} & set(inspect(con).get_table_names())
        if not present:
            for table in TABLES:
                table.create(con)
            con.execute(
                release.insert().values(
                    id=1,
                    version=VERSION,
                    stage="off",
                    changed_at=0,
                    cap_micro_usd=LIMIT_MICRO_USD,
                )
            )
        check(con, True)
        from .schema import install

        install(con)
        return "existing" if present else "installed"


def downgrade(engine):
    with locked(engine) as con:
        check(con, True)
        if con.scalar(select(release.c.stage)) != "off" or any(
            con.execute(select(t).limit(1)).first() for t in [sender, charges, jobs]
        ):
            raise ValueError("refusing to discard release history")
        from .schema import uninstall

        uninstall(con)
        for table in reversed(TABLES):
            table.drop(con)
