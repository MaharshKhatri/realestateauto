"""Host timer entry point. Each invocation is a bounded pass and returns to systemd."""

import argparse
import json
import os
import signal
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event

from core.config import load_dotenv

from . import bridge, feed, intake, policy, reconciliation
from .migration import engine_for, paths
from .store import open_store


def cycle(
    engine, path, stop, *, deliver=None, clock=time.time, lookup=reconciliation.lookup
):
    now = int(clock())
    with closing(open_store(path)) as db:
        bridge.restore_restrictions(engine, db)
        intake_counts = intake.pull(engine, db, paths()[1], now)
        exported = bridge.mirror(engine, db, now)
    imported = bridge.collect(engine)
    reconciled = reconciliation.sweep(engine, now, lookup)
    with ThreadPoolExecutor(max_workers=sum(policy.WORKERS.values())) as pool:
        futures = [
            pool.submit(
                feed.once, engine, path, channel, stop, deliver=deliver, clock=clock
            )
            for channel, count in policy.WORKERS.items()
            for _ in range(count)
        ]
        counts = Counter(f.result() for f in futures)
    return {
        "intake": intake_counts,
        "exported": exported,
        "imported": imported,
        "reconciliation": reconciled,
        "workers": dict(counts),
    }


def main():
    os.umask(0o077)
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["publish", "once", "restore", "sync", "status"]
    )
    parser.add_argument("file", type=Path, nargs="?")
    args = parser.parse_args()
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        engine = engine_for(paths()[0])
        path = Path(os.environ["OUTREACH_REVIEW_DB"])
        if args.action == "publish":
            out = {
                "decision": bridge.publish(engine, json.loads(args.file.read_text()))
            }
        elif args.action == "once":
            out = cycle(engine, path, stop)
        elif args.action == "status":
            with engine.connect() as c:
                out = {
                    "inventory": intake.inventory(c, int(time.time())),
                    "feed": dict(
                        c.exec_driver_sql(
                            "SELECT status,count(*) FROM outreach_feed GROUP BY status"
                        ).all()
                    ),
                    "cursors": dict(
                        c.exec_driver_sql(
                            "SELECT stream,position FROM outreach_cursor"
                        ).all()
                    ),
                    "alerts": c.exec_driver_sql(
                        "SELECT COUNT(*) FROM outreach_event WHERE origin='alert'"
                    ).scalar(),
                }
        else:
            with closing(open_store(path)) as db:
                if args.action == "sync":
                    intake.pull(engine, db, paths()[1], int(time.time()))
                method = (
                    bridge.recover_review if args.action == "restore" else bridge.mirror
                )
                out = {"exported": method(engine, db, int(time.time()))}
        print(json.dumps(out, sort_keys=True))
        return 0
    except Exception as exc:  # noqa: BLE001 - keep untrusted endpoint values out of system logs
        print(json.dumps({"blocked": True, "error": type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
