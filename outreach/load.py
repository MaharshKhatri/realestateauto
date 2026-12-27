"""Offline operating-load acceptance. Real feed, SQLite, health and accounting, simulated handoff."""

import itertools
import json
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Barrier, Event

from sqlalchemy import create_engine

from db.models import Base

from . import (
    bridge,
    budget,
    dispatch,
    eligibility,
    events,
    feed,
    governor,
    migration,
    policy,
    reconciliation,
)
from .legacy import digest
from .store import open_store

ZONE = "America/New_York"
START = int(datetime(2027, 1, 4, 9, tzinfo=budget.ET).timestamp())
MESSAGE = (
    "Khatri Acquisitions, is 123 Example St still available? Reply STOP to opt out"
)


def prepare(engine):
    Base.metadata.create_all(engine)
    migration.upgrade(engine)
    with migration.locked(engine) as c:
        c.execute(migration.release.update().values(stage="ramp"))
        for i in range(10):
            domain = "gmail.com" if i < 4 else f"example{i // 2}.invalid"
            c.exec_driver_sql(
                "INSERT INTO outreach_mailbox(box,address,domain,enabled,seeded,initial) VALUES(?,?,?,1,?,60)",
                (f"pool{i + 1}", f"fixture{i}@{domain}", domain, START - 10 * 86400),
            )
        c.execute(
            migration.sender.insert().values(
                channel="email", identity="fixture@example.invalid", daily_cap=1000
            )
        )


def workload(engine, day, start):
    rows = []
    for channel, count in policy.DISPATCH.items():
        for i in range(count):
            ident = f"load/{day}/{channel}/{i:04d}"
            key = digest(channel, ident, 1)
            d = {
                "channel": channel,
                "id": ident,
                "revision": 1,
                "contact_id": None,
                "lead_id": None,
                "property_id": "1",
                "due": start,
                "zone": ZONE,
                "endpoint": f"buyer{i}@example.invalid"
                if channel == "email"
                else f"+1202555{100 + i:04d}",
                "body": MESSAGE if channel == "sms" else MESSAGE.split(" Reply")[0],
                "mailbox": f"pool{i % 10 + 1}",
            }
            rows.append((key, channel, start, json.dumps(d), digest(d), start))
    with migration.locked(engine) as c:
        c.exec_driver_sql(
            "INSERT INTO outreach_feed(job_key,channel,due,payload,fingerprint,changed) VALUES(?,?,?,?,?,?)",
            rows,
        )
    return {row[0] for row in rows}


def background(engine, path, start, barrier):
    records = []
    for i in range(300):
        key = f"{start}/{i}"
        records.append(
            {
                "origin": "load",
                "source_id": key,
                "observed": start,
                "channel": "email",
                "outcome": "inbound" if i < 150 else "delivered",
                "body": "Is the inspection scheduled?" if i < 150 else "",
                "thread": key,
                "party": key,
                "property_id": "1",
                "zone": ZONE,
                "endpoint": f"reply{i}@example.invalid",
                "evidence": key,
            }
        )
    barrier.wait(timeout=60)
    with closing(open_store(path)) as db:
        if events.ingest(db, records, start).get("recorded") != 300:
            raise RuntimeError("lost observation")
        retried = events.ingest(db, records[:75], start).get("duplicate", 0)
        bridge.mirror(engine, db, start)
    with migration.locked(engine) as c:
        c.execute(
            migration.jobs.insert(),
            [
                {
                    "job_key": digest("reconcile", start, n),
                    "purpose": "canary",
                    "channel": "email",
                    "recipient_hash": digest(n),
                    "state": "uncertain",
                    "checked_at": start,
                }
                for n in range(75)
            ],
        )
    checked = reconciliation.sweep(engine, start + 30, lambda r: "submitted")[
        "resolved"
    ]
    with engine.connect() as c:
        counts = dict(
            c.exec_driver_sql(
                "SELECT kind,count(*) FROM outreach_event WHERE origin='observation/load' AND at=? GROUP BY kind",
                (start,),
            ).all()
        )
    return {
        "inbound": counts["inbound"],
        "status": counts["delivered"],
        "retry": retried,
        "reconciliation": checked,
    }


def run_day(engine, path, day, start, stacked):
    keys = workload(engine, day, start)
    stop = Event()
    barrier = Barrier(sum(policy.WORKERS.values()) + int(stacked))
    order = {k: itertools.count() for k in policy.WORKERS}
    sink = []

    def deliver(e, db, ids, d):
        channel = d["channel"]
        key = digest(channel, d["id"], 1)
        sms = channel == "sms"
        if sms:
            eligibility.log_segments(e, key, d["body"], start)
            if dispatch.mobile_only(d["endpoint"], lambda number: "mobile") != "mobile":
                raise RuntimeError("mobile gate")
            for label, cost in [("lookup", budget.LOOKUP), ("sms", budget.SMS_PART)]:
                budget.reserve(e, label + "/" + key, cost, start, 51480000)
        with migration.locked(e) as c:
            i = next(order[channel])
            at = start + i * (720 if sms else 36)
            eligibility.check_recipient(
                db, d, "123 Example St", at, mx=lambda domain: True
            )
            if not sms and day == 2 and i == 500:
                governor.pause(c, "pool6", "auth", at)
            excluded = governor.exclusion(c, key, d["mailbox"]) if not sms else None
            governor.reserve(
                c,
                key,
                channel,
                at,
                ZONE,
                recipient="" if sms else "example.invalid",
                preferred=d["mailbox"],
                excluded=excluded,
            )
            if not sms:
                governor.handoff(c, key, at)
        eligibility.check_recipient(db, d, "123 Example St", at, mx=lambda domain: True)
        sink.append(key)
        return "submitted"

    def worker(channel):
        barrier.wait(timeout=60)
        results = Counter()
        for _ in range(policy.DISPATCH[channel] // policy.WORKERS[channel]):
            results[
                feed.once(
                    engine, path, channel, stop, deliver=deliver, clock=lambda: start
                )
            ] += 1
        return results

    with ThreadPoolExecutor(max_workers=barrier.parties) as pool:
        extra = (
            pool.submit(background, engine, path, start, barrier) if stacked else None
        )
        workers = [
            pool.submit(worker, k) for k, n in policy.WORKERS.items() for _ in range(n)
        ]
        statuses = sum((w.result() for w in workers), Counter())
        other = extra.result() if extra else {}
    if statuses != {"submitted": 1050} or set(sink) != keys or len(sink) != len(keys):
        raise RuntimeError(f"dispatch mismatch {statuses}")
    if stacked and other != {
        "inbound": 150,
        "status": 150,
        "retry": 75,
        "reconciliation": 75,
    }:
        raise RuntimeError(f"stacked mismatch {other}")
    with engine.connect() as c:
        counts = dict(
            c.exec_driver_sql(
                "SELECT channel,count(*) FROM outreach_dispatch WHERE day=? GROUP BY channel",
                (str(policy.local_day(start)),),
            ).all()
        )
    if counts != policy.DISPATCH:
        raise RuntimeError(f"daily quotas {counts}")
    return {
        "date": str(policy.local_day(start)),
        **counts,
        **other,
        "total": sum(counts.values()) + sum(other.values()),
    }


def validate(engine, days):
    with engine.connect() as c:
        rows = (
            c.exec_driver_sql("""SELECT d.*,json_extract(f.payload,'$.mailbox') preferred FROM outreach_dispatch d
            JOIN outreach_feed f USING(job_key) WHERE f.status='submitted' ORDER BY at""")
            .mappings()
            .all()
        )
        parts = c.exec_driver_sql(
            "SELECT count(*) FROM outreach_segment WHERE accepted=1 AND segments=1 AND characters<=160"
        ).scalar()
        charges = c.exec_driver_sql(
            "SELECT sum(cost_micro_usd) FROM outreach_charge"
        ).scalar()
        queued = c.exec_driver_sql(
            "SELECT count(*) FROM outreach_feed WHERE status!='submitted'"
        ).scalar()
        replay = 0
        for r in rows:
            try:
                governor.plan(c, r["job_key"], r["channel"], r["at"], ZONE)
            except ValueError as exc:
                if str(exc) != "duplicate dispatch":
                    raise
                replay += 1
    box = Counter()
    domain = Counter()
    next_slot = {}
    rerouted = 0
    faults = Counter()
    for r in rows:
        b, d, t, day = r["box"], r["domain"], r["at"], r["day"]
        box[day, b] += 1
        domain[day, d] += 1
        if (
            t < next_slot.get(b, 0)
            or not policy.JITTER[r["channel"]][0]
            <= r["next_at"] - t
            <= policy.JITTER[r["channel"]][1]
        ):
            faults["jitter"] += 1
        next_slot[b] = r["next_at"]
        if b == "sms":
            if box[day, b] > 50 or r["segments"] != 1:
                faults["number"] += 1
            continue
        if b == "primary" or box[day, b] > policy.ceiling(d):
            faults["mailbox"] += 1
        if domain[day, d] > policy.domain_limit(d) or t < next_slot.get(d, 0):
            faults["domain"] += 1
        next_slot[d] = t + 60
        if t >= START + 2 * 86400 + 500 * 36:
            if b == "pool6":
                faults["paused"] += 1
            if r["preferred"] == "pool6":
                rerouted += 1
                if d == "example2.invalid":
                    faults["failover"] += 1
    if (
        faults
        or queued
        or replay != days * 1050
        or parts != days * 50
        or charges != days * 2000000
        or (days >= 3 and not rerouted)
    ):
        raise RuntimeError(
            f"scope violation {faults} pending {queued} replay {replay} segments {parts} charges {charges}"
        )
    return {
        "dispatch": len(rows),
        "success_pct": 100 * len(rows) / (days * 1050),
        "replay_rejected": replay,
        "lost": queued,
        "duplicates": len(rows) - len({r["job_key"] for r in rows}),
        "breaches": sum(faults.values()),
        "primary": sum(n for (_, b), n in box.items() if b == "primary"),
        "redistributed": rerouted,
        "segments": parts,
        "reserved_micro_usd": charges,
        "max_mailbox": max(v for (_, b), v in box.items() if b != "sms"),
        "max_custom_domain": max(
            v for (_, d), v in domain.items() if d.endswith(".invalid")
        ),
        "max_gmail": max(v for (_, d), v in domain.items() if d == "gmail.com"),
        "max_number": max(v for (_, b), v in box.items() if b == "sms"),
    }


def simulate(days=7, stacked=True):
    begin = time.monotonic()
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "review.db"
        open_store(path, create=True).close()
        engine = create_engine(
            "sqlite:///" + str(Path(folder) / "host.db"), connect_args={"timeout": 60}
        )
        with engine.connect() as c:
            c.exec_driver_sql("PRAGMA journal_mode=WAL")
        prepare(engine)
        try:
            daily = [
                run_day(engine, path, i, START + (i + 2 * (i // 5)) * 86400, stacked)
                for i in range(days)
            ]
            engine.dispose()
            return {
                "scope": "synthetic due feed and simulated transport, mature accounts",
                "live_send_permitted": False,
                "provider_calls": 0,
                "workers": policy.WORKERS,
                "days": daily,
                **validate(engine, days),
                "seconds": round(time.monotonic() - begin, 3),
            }
        finally:
            engine.dispose()


if __name__ == "__main__":
    for stacked in (False, True):
        print(json.dumps(simulate(stacked=stacked), indent=2), flush=True)
