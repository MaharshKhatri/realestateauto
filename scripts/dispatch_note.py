"""Dispatch one sealed desk note without losing an earlier one (operator 2026-11-18).

`desk.yml` runs in the concurrency group `deal-desk` with `cancel-in-progress: false`: one run executes, ONE more may wait,
and a newer waiting run REPLACES (cancels) the older waiting one. A second note dispatched while the first still waits is
therefore dropped without a word (2026-11-18: the Prompt 3 note was lost that way). The group can't be changed to fix it: the
runs share one database (the Actions cache), so two at once would overwrite each other's state. The fix is to never queue a
second run behind a waiting one; this script refuses until the queue is clear:

    python scripts/dispatch_note.py note.json --pub <the desk's public key>      # or NJW_DESK_PUB in the environment
    python scripts/dispatch_note.py note.json --dry-run                          # only say whether it could go now
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
WAITING = ("pending", "queued", "waiting")


def waiting_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Runs that are waiting to start (a new note would replace them)."""
    return [r for r in runs if str(r.get("status") or "").lower() in WAITING]


NOTE_TITLE = "(note)"          # desk.yml's run-name is "Deal desk (<task>)"
ALIVE = ("pending", "queued", "waiting", "requested", "in_progress")


def note_outcome(runs: list[dict[str, Any]], known_ids: set[int]) -> str:
    """What happened to the note run we just dispatched. `runs` = recent desk runs (databaseId, status, conclusion,
    displayTitle); `known_ids` = the ids that existed before the dispatch. Returns "running" (our note run is alive or
    finished), "cancelled" (it was replaced in the concurrency group and never ran: dispatch again) or "unknown" (no new
    note run is visible yet)."""
    mine = [r for r in runs if int(r.get("databaseId") or 0) not in known_ids
            and NOTE_TITLE in str(r.get("displayTitle") or "")]
    if not mine:
        return "unknown"
    if any(str(r.get("status") or "").lower() in ALIVE or str(r.get("conclusion") or "").lower() == "success" for r in mine):
        return "running"
    if all(str(r.get("conclusion") or "").lower() == "cancelled" for r in mine):
        return "cancelled"
    return "running"                         # failed after starting: it ran; the log has the reason


def _runs() -> list[dict[str, Any]]:
    return json.loads(_gh("run", "list", "--workflow=desk.yml", "--limit", "15", "--json",
                          "databaseId,status,conclusion,displayTitle"))


def _gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("note", help="the note's JSON file")
    ap.add_argument("--pub", default=os.environ.get("NJW_DESK_PUB", ""), help="the desk's X25519 public key (hex)")
    ap.add_argument("--ref", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify-seconds", type=int, default=60,
                    help="after dispatching, wait up to this long to see the note run start (0 = don't check)")
    args = ap.parse_args(argv)
    runs = json.loads(_gh("run", "list", "--workflow=desk.yml", "--limit", "10", "--json", "databaseId,status"))
    waiting = waiting_runs(runs)
    if waiting:
        print(f"NOT dispatched: run {waiting[0]['databaseId']} is still waiting; a new note would cancel it. Try again "
              "when it has started.")
        return 2
    if args.dry_run:
        print("clear: nothing is waiting, a note can go now")
        return 0
    if not args.pub:
        print("need --pub (or NJW_DESK_PUB)")
        return 1
    sealed = subprocess.run([sys.executable, str(ROOT / "manage.py"), "cloud", "--seal", args.pub],
                            input=Path(args.note).read_text(), capture_output=True, text=True, check=True).stdout.strip()
    ref = args.ref or subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True,
                                     cwd=ROOT).stdout.strip()
    cmd = ["workflow", "run", "desk.yml", "-f", "task=note", "-f", f"note={sealed}"]
    if ref:
        cmd += ["--ref", ref]
    # The desk's own hand-off can create a run in the same second as the note and replace it (2026-11-19 12:07 AM, note12:
    # the note run and the chain's run were created 2 s apart, the note was cancelled and never ran). So after dispatching,
    # look for the note run for up to `--verify-seconds`; a cancelled one is dispatched again (up to 3 tries in all).
    for attempt in range(1, 4):
        known = {int(r["databaseId"]) for r in json.loads(_gh("run", "list", "--workflow=desk.yml", "--limit", "15",
                                                               "--json", "databaseId"))}
        _gh(*cmd)
        if args.verify_seconds <= 0:
            print("dispatched (not verified)")
            return 0
        outcome = "unknown"
        deadline = time.monotonic() + args.verify_seconds
        while time.monotonic() < deadline:
            time.sleep(10)
            outcome = note_outcome(_runs(), known)
            if outcome == "cancelled":
                break
        if outcome == "cancelled":
            print(f"attempt {attempt}: the note run was replaced before it started; dispatching again")
            continue
        print("dispatched" + (" and running" if outcome == "running" else " (the run is not visible yet; check gh run list)"))
        return 0
    print("NOT applied: the note run was replaced three times; try again when the desk is between runs")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
