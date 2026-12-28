"""Staged cutover. Redacted stdout and nonzero exit codes on blocked operations."""

import argparse
import json
import os
import time
from pathlib import Path

from core.config import load_dotenv

from . import budget, dispatch, governor, migration, promotion, release, telnyx
from .analysis import detail_records, projection, replay_lines
from .legacy import digest, reconcile


def run(action, file=None):
    now = int(time.time())
    if action == "project":
        if file and file.suffix == ".json":
            return {
                "input": "operator historical aggregate",
                **projection(**json.loads(file.read_text())),
            }
        if file:
            data = reconcile(file)
            c = data["outbound"]
            return projection(
                c.get("failed", 0),
                sum(
                    r["state"] == "failed" and "40021" in r["cluster"].split(",")
                    for r in data["rows"]
                ),
                c.get("sent", 0),
                c.get("unknown", 0),
                c.get("reserved", 0),
            )
        raise ValueError("SQLite snapshot or aggregate JSON required")
    load_dotenv()
    app, sms = migration.paths()
    if action == "schema":
        report = {"app_exists": app.is_file(), "sms_exists": sms.is_file()}
        if app.is_file():
            with migration.engine_for(app).connect() as con:
                migration.check(con)
            report["models"] = "matched"
        if sms.is_file():
            report["sms_counts"] = migration.sms_check(sms)
        report["ready"] = bool(report.get("models") and report.get("sms_counts"))
        return report
    if action == "snapshot":
        from .store import backup

        if file is None:
            raise ValueError("fresh private directory required")
        file.mkdir(mode=0o700, exist_ok=False)
        for path, target in [(app, "wholesaling.db"), (sms, "sms_compliance.db")]:
            with migration.source(path) as reader:
                backup(reader, file / target)
        return {"snapshots": 2, "integrity": "ok"}
    if action == "provider":
        return telnyx.probe(telnyx.profile())
    if action == "history":
        return detail_records(telnyx.profile(), "2026-12-01", "2026-12-27")
    engine = migration.engine_for(app)
    if action == "migrate":
        return {"migration": migration.upgrade(engine)}
    if action == "opening":
        if not file:
            raise ValueError("signed-off statement required")
        return budget.opening(engine, json.loads(file.read_text()), now)
    if action == "status":
        with engine.connect() as con:
            migration.check(con, True)
            return release.state_info(con)
    if action == "pause":
        return release.abort(engine, now)
    s = release.scope()
    if action == "email-check":
        release.mailbox(s, True)
        return {"smtp_authenticated": True, "mailbox": s["mailbox"], "messages": 0}
    if action == "configure":
        release.require_provider(s)
        return release.configure(engine, s, now)
    if action == "reclassify":
        if not file or not file.is_file():
            raise ValueError("standalone ledger snapshot required")
        live = release.require_provider(s)
        remaining = live["balance_micro_usd"]

        def classify(phone):
            nonlocal remaining
            at = int(time.time())
            result = dispatch.line_check(
                engine,
                phone,
                digest("reclassify", s["sms"], phone, budget.month(at)),
                remaining,
                at,
            )
            remaining -= budget.LOOKUP
            return result

        return replay_lines(file, s["sms"], classify)
    if action == "lookup-own":
        live = release.require_provider(s)
        result = dispatch.line_check(
            engine,
            s["sms"],
            digest("diagnostic", s["sms"], budget.month(now)),
            live["balance_micro_usd"],
            now,
        )
        return {
            "own_number_ending": s["sms"][-4:],
            "lookup_route": result,
            "reserved_micro_usd": budget.LOOKUP,
            "jobs_created": 0,
        }
    checks = release.preflight(s, engine)
    if action == "preflight" or not checks["ready"]:
        return checks
    if action == "canary":
        if file is None:
            raise ValueError("manifest required")
        return dispatch.run_canary(engine, s, file)
    if action == "resume-mailbox":
        request = json.loads(file.read_text())
        box = request["box"]
        release.mailbox(release.routed(s, box), True)
        with migration.locked(engine) as con:
            release.assert_scope(con, s, "ramp")
            return governor.resume(con, box, request["evidence_ref"], now)
    if action == "quality-close":
        rows = [json.loads(line) for line in file.read_text().splitlines()]
        with migration.locked(engine) as con:
            release.assert_scope(con, s, "ramp")
            return promotion.complete(con, now, rows)
    if action == "ramp":
        if len(s["roster"]) != 10:
            raise ValueError("full roster required")
        for box in s["roster"]:
            release.mailbox(release.routed(s, box), True)
    evidence = json.loads(file.read_text()) if action == "ramp" and file else None
    return release.advance(engine, s, action, int(time.time()), evidence)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "schema",
            "snapshot",
            "opening",
            "migrate",
            "configure",
            "email-check",
            "preflight",
            "provider",
            "history",
            "project",
            "reclassify",
            "lookup-own",
            "seed",
            "flip",
            "canary",
            "soak",
            "ramp",
            "quality-close",
            "resume-mailbox",
            "pause",
            "status",
        ),
    )
    parser.add_argument("file", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        result = run(args.action, args.file)
        print(json.dumps(result, indent=2, sort_keys=True))
        return (
            0
            if (
                result.get("ready", True)
                and result.get("provider_ready", True)
                and result.get("complete_for_query", True)
                and result.get("lookup_route") != "line_type_hold"
            )
            else 2
        )
    except Exception as exc:  # noqa: BLE001 - provider and SQL exceptions can include account data
        print(
            json.dumps(
                {
                    "action": args.action,
                    "blocked": True,
                    "error_type": type(exc).__name__,
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
