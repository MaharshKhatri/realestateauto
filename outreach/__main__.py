"""Observe-only command line. All writable database paths must be explicit."""

import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from .benchmark import suite
from .events import archive, ingest
from .legacy import reconcile, restrictions
from .metrics import metrics
from .preflight import config, preflight
from .queue import schedule, simulate_one
from .review import canary_review, closing_review, review_scores, scenario
from .store import backup, import_stops, open_store


def records(path):
    with path.open() as f:
        for line in f:
            try:
                yield json.loads(line)
            except ValueError:
                yield None


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for action in [
        "init",
        "metrics",
        "ingest",
        "import-stops",
        "schedule",
        "simulate-one",
        "archive",
        "backup",
        "reconcile",
        "preflight",
        "benchmark",
        "quality",
        "canary",
        "scenario",
        "closing-review",
    ]:
        p = sub.add_parser(action)
        if action in {
            "init",
            "metrics",
            "ingest",
            "import-stops",
            "schedule",
            "simulate-one",
            "archive",
            "backup",
        }:
            p.add_argument("db", type=Path)
        if action in {
            "ingest",
            "schedule",
            "backup",
            "reconcile",
            "quality",
            "canary",
            "scenario",
            "closing-review",
        }:
            p.add_argument("file", type=Path)
        if action in {"preflight", "simulate-one"}:
            p.add_argument("config", type=Path)
        if action == "preflight":
            p.add_argument("--root", type=Path, default=Path.cwd())
            p.add_argument("--dns", action="store_true")
            p.add_argument("--provider-read", action="store_true")
        if action == "import-stops":
            for source in (
                "sms",
                "commercial",
                "state",
                "dnc",
                "highwater",
                "register",
            ):
                p.add_argument("--" + source, type=Path)
    args = parser.parse_args(argv)
    act = args.action
    if act == "preflight":
        return preflight(
            config(args.config),
            args.root,
            public_dns=args.dns,
            provider=args.provider_read,
        )
    if act == "benchmark":
        return suite()
    if act == "reconcile":
        return reconcile(args.file)
    if act == "quality":
        return review_scores(list(records(args.file)), 450)
    if act == "canary":
        return canary_review(list(records(args.file)))
    if act == "scenario":
        return scenario(**json.loads(args.file.read_text()))
    if act == "closing-review":
        return closing_review(json.loads(args.file.read_text()))
    now = int(time.time())
    with closing(open_store(args.db, create=act == "init")) as db:
        if act == "ingest":
            return ingest(db, records(args.file), now)
        if act == "schedule":
            return schedule(db, json.loads(args.file.read_text()), now)
        if act == "simulate-one":
            return simulate_one(db, config(args.config), now)
        if act == "import-stops":
            sources = {
                k: v for k, v in vars(args).items() if k not in {"db", "action"} and v
            }
            if not sources:
                parser.error("Supply at least one restriction source")
            return {
                "added": import_stops(db, restrictions(**sources)),
                "coverage": "unverified",
            }
        if act == "archive":
            return {"bodies_compressed": archive(db, now)}
        if act == "backup":
            backup(db, args.file)
            return {"backup_integrity": "ok"}
        return metrics(db, now)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(run(), indent=2, sort_keys=True))
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
    ) as error:
        print(
            json.dumps(
                {
                    "error": type(error).__name__,
                    "live_send_permitted": False,
                    "action": "check private inputs, schema and file permissions",
                }
            ),
            file=sys.stderr,
        )
        sys.exit(2)
