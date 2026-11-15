"""`python3 -m engine.desk_agent --task burn_credits`: the Claude batch burner (engine/ai_batch.py) on this machine's
database, with a live spend line after every poll. The cloud desk runs the same code as its task `burn`.

    python3 -m engine.desk_agent --task burn_credits [--minutes 60] [--poll 60]
    python3 -m engine.desk_agent --task status

The key comes from ANTHROPIC_API_KEY (or one a sealed note stored in the database); spend never passes
`ai_batch.budget_usd` (90). Prints dollars and counts only.
"""
from __future__ import annotations

import argparse
import json
import sys
import time


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="engine.desk_agent")
    ap.add_argument("--task", required=True, choices=["burn_credits", "status"])
    ap.add_argument("--minutes", type=float, default=60.0)
    ap.add_argument("--poll", type=float, default=60.0)
    args = ap.parse_args(argv)
    from db.database import init_db, session_scope
    from engine import ai_batch
    init_db()
    if args.task == "status":
        with session_scope() as s:
            print(json.dumps(ai_batch.status(s), indent=2, default=str))
        return 0

    def sleep(seconds: float) -> None:
        with session_scope() as s:
            st = ai_batch.status(s)
        print(f"spent ${st['spent']:.2f} + reserved ${st['reserved']:.2f} of ${st['budget']:.2f}; "
              f"{st['in_flight']} batch(es) running", file=sys.stderr, flush=True)
        time.sleep(seconds)

    out = ai_batch.burn(minutes=args.minutes, poll_seconds=args.poll, sleep=sleep)
    print(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
