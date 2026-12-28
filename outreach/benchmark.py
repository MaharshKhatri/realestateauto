"""Measured offline workload. Generates no deliverable contacts and never calls a transport."""

import concurrent.futures
import platform
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

from . import MARKETS, TARGETS
from .events import ingest
from .legacy import digest
from .metrics import metrics
from .store import open_store

START = 1798556400


def batch(day, scale=1):
    for channel, amount in TARGETS.items():
        for n in range(amount * scale):
            i = n // 2
            sid = f"{day}/{channel}/{i}"
            market = list(MARKETS)[i % len(MARKETS)]
            participant = f"synthetic-{day}-{i}"
            at = START + 86400 * day + 2 * i
            event = {
                "origin": "synthetic",
                "source_id": sid + "/in",
                "thread": sid,
                "party": participant,
                "property_id": f"p-{i}",
                "zone": MARKETS[market][1],
                "evidence": sid + "/fixture",
                "channel": channel,
                "endpoint": participant + "@example.invalid"
                if channel == "email"
                else f"+1202555{100 + i % 100:04d}",
                "outcome": "inbound",
                "body": "Can you send the repair estimate?",
                "observed": at,
            }
            if n % 2:
                event.update(
                    source_id=sid + "/out",
                    prior=digest("synthetic", sid + "/in"),
                    outcome="manual_reply",
                    body="Recorded fixture answer.",
                    observed=at + 60,
                )
            yield event


def replay(days, multiplier=1, workers=4):
    with tempfile.TemporaryDirectory(prefix="outreach-") as directory:
        path = Path(directory) / "synthetic.db"
        with closing(open_store(path, create=True)) as db:
            expected = days * multiplier * sum(TARGETS.values())

            def work(part):
                with closing(open_store(path)) as writer:
                    return ingest(writer, part, START + days * 86400)

            timings = []
            for mode in ("recorded", "duplicate"):
                start = time.monotonic()
                totals = []
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                    for day in range(days):
                        events = list(batch(day, multiplier))
                        # Distribute the two sides of each conversation to different writers.
                        pieces = [events[k::workers] for k in range(workers)]
                        totals.append(
                            sum(x.get(mode, 0) for x in pool.map(work, pieces))
                        )
                elapsed = time.monotonic() - start
                if sum(totals) != expected or len(set(totals)) != 1:
                    raise RuntimeError("Wrong intake count")
                timings.append(
                    {
                        "result": mode,
                        "days": days,
                        "per_day": totals[0],
                        "total": sum(totals),
                        "seconds": round(elapsed, 4),
                    }
                )
            report = metrics(db, START + days * 86400 + 86400)
            if report["events"] != {
                k: v * multiplier * days for k, v in TARGETS.items()
            } or any(report["sla"].values()):
                raise RuntimeError("Incomplete or late fixture replay")
            if report["exceptions"]:
                raise RuntimeError("Unresolved synthetic evidence")
            if db.execute("pragma integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("SQLite integrity")
            return {
                "workers": workers,
                "multiplier": multiplier,
                "passes": timings,
                "events": report["events"],
                "sla": report["sla"],
                "answers_supplied_by_fixture": expected // 2,
                "database_bytes": report["database_bytes"],
                "exceptions": report["exceptions"],
                "live_send_permitted": False,
                "provider_attempts": 0,
            }


def suite():
    return {
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "platform": platform.machine(),
        "scope": "Synthetic event processing, supplied answers and duplicate replay only",
        "week": replay(7),
        "stress": replay(1, 10),
        "month": replay(30),
    }
