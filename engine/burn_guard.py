"""v8.2.5: a hard wall around a one-off AI "burn" job (an expiring credit spent on a replay or a staging sweep).

`check(job, allot, worst)` returns "" when the next call may go, else the reason it may not:
  - the job's own spend so far + this call's worst case would pass its allotment. A job's spend is the ledger rows booked under its job
    name, or, for a job that runs the live paths (they book under the live job names), the growth of today's total since `start()`
    (conservative: live replies made meanwhile count against the job too);
  - today's total + this call's worst case would pass AI_DAILY_CAP_USD as written in the repo .env (then /etc/autonomous-acquisitions.env),
    never the process environment (a process that inflated its own cap to dodge the share math is still held to the real one);
  - it is BURN_STOP_ET (default 18:20 Eastern) or later: the billing cycle rolls over at 6:30 PM and nothing may reach the next credit.
Reads the ledger only; never writes it. Fails closed: an unreadable ledger or cap = refused."""
from __future__ import annotations

import json
import os
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any

from engine import anthropic_client as ac

ENV_FILES = (ac.ROOT / ".env", Path("/etc/autonomous-acquisitions.env"))
STOP_DEFAULT = "18:20"


def _ledger() -> dict[str, Any]:
    raw = json.loads(ac.ledger_path().read_text())
    return {"events": list(raw.get("events") or []), "open": dict(raw.get("open") or {})}


def day_rows(now: datetime) -> list[dict[str, Any]]:
    raw = _ledger()
    day = ac.et_day(now)
    return [r for r in [*raw["events"], *raw["open"].values()] if r.get("day") == day]


def _amount(row: dict[str, Any]) -> float:
    return float(row.get("cost") if row.get("cost") is not None else row.get("reserve") or 0)


def day_total(now: datetime) -> float:
    return round(sum(_amount(r) for r in day_rows(now)), 4)


def job_total(now: datetime, job: str) -> float:
    return round(sum(_amount(r) for r in day_rows(now) if r.get("job") == job), 4)


def file_cap() -> float:
    """AI_DAILY_CAP_USD as written in the env FILES (the repo .env wins), never os.environ."""
    for path in ENV_FILES:
        try:
            for line in path.read_text().splitlines():
                key, _, value = line.strip().partition("=")
                if key.strip().removeprefix("export ").strip() == "AI_DAILY_CAP_USD" and value.strip():
                    return float(value.strip().strip("'\""))
        except (OSError, ValueError):
            continue
    raise ValueError("AI_DAILY_CAP_USD not found in any env file")


def stop_time() -> time:
    hh, _, mm = (os.environ.get("BURN_STOP_ET") or STOP_DEFAULT).partition(":")
    return time(int(hh), int(mm or 0))


def start(now: datetime | None = None) -> float:
    """The day's total when a live-path burn job starts (pass it back to check as `baseline`)."""
    return day_total((now or datetime.now(timezone.utc)))


def check(job: str, allot: float, worst: float, now: datetime | None = None, *, baseline: float | None = None) -> str:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if now.astimezone(ac.ET).time() >= stop_time():
        return f"stop time {stop_time():%H:%M} ET reached"
    try:
        total = day_total(now)
        used = total - baseline if baseline is not None else job_total(now, job)
        cap = file_cap()
    except (OSError, ValueError, TypeError) as exc:
        return f"ledger or cap unreadable ({type(exc).__name__})"
    if used + worst > allot:
        return f"{job} allotment ${allot:.2f} reached (${used:.2f} used)"
    if total + worst > cap:
        return f"daily cap ${cap:.2f} from .env reached (${total:.2f} today)"
    return ""


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="burn guard status (read-only)")
    p.add_argument("--job", default="")
    p.add_argument("--allot", type=float, default=0.0)
    a = p.parse_args(argv)
    now = datetime.now(timezone.utc)
    print(json.dumps({"day_total": day_total(now), "job_total": job_total(now, a.job) if a.job else None, "file_cap": file_cap(),
                      "stop_et": f"{stop_time():%H:%M}", "refusal": check(a.job, a.allot, 0.0, now) if a.job else None}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
