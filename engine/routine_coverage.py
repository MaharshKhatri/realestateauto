"""v6.2c-3: research a [ROUTINE-*] file already covered today costs no API money.

A Claude routine (outside the spend ledger) mails the desk its research as "[ROUTINE-LEADS]" (deals: lead sourcing and their
underwriting) or "[ROUTINE-BUYERS]" (buyer sourcing). Once such a file was read today (Eastern day), the API jobs that do the same
research refuse before any spend (`anthropic_client.reserve` raises BudgetExceeded(kind="routine_covered")), so the day's API budget goes
only to replies and negotiation. Kept tiny on purpose: anthropic_client imports it on every reservation.

File: $ROUTINE_COVERAGE_PATH, else <NATIONAL_AUTOPILOT_DROPS or data/overnight_drops>/routine_coverage.json = {"deal": "YYYY-MM-DD", ...}.
An unreadable file means "not covered" (the job runs under the normal caps; nothing is ever blocked by a broken file).
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
KINDS = ("deal", "buyer")

# (group, job) -> the routine kind that covers it; None = never covered (replies, negotiation, media, the batch refund / true-up)
RESEARCH_DEAL_JOBS = frozenset({"comps", "listings"})
RESEARCH_BUYER_JOBS = frozenset({"buyers"})


def path() -> Path:
    if os.getenv("ROUTINE_COVERAGE_PATH"):
        return Path(os.environ["ROUTINE_COVERAGE_PATH"])
    drops = os.getenv("NATIONAL_AUTOPILOT_DROPS")
    return (Path(drops) if drops else ROOT / "data" / "overnight_drops") / "routine_coverage.json"


def et_day(now: datetime) -> str:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(ET).date().isoformat()


def load() -> dict[str, str]:
    try:
        data = json.loads(path().read_text())
    except (OSError, ValueError):
        return {}
    return {k: str(v) for k, v in data.items() if k in KINDS} if isinstance(data, dict) else {}


def mark(kind: str, now: datetime) -> None:
    if kind not in KINDS:
        return
    data = load()
    data[kind] = et_day(now)
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(p)


def covered_today(kind: str, now: datetime) -> bool:
    return bool(kind) and load().get(kind) == et_day(now)


def kind_for(group: str, job: str) -> str | None:
    """Which routine kind would make this API job redundant today."""
    job = str(job or "")
    if group == "disposition":
        if job in RESEARCH_DEAL_JOBS:
            return "deal"
        if job in RESEARCH_BUYER_JOBS:
            return "buyer"
        return None
    if group == "underwrite" and not job.endswith(("_refund", "_trueup")):
        return "deal"
    return None


# v7.0d: a [ROUTINE-BUYERS] file names no metro we can check, so it must not stop the buyer search for a metro with a live deal and fewer
# than 10 contactable buyers (Dayton had 4, Akron 0 while both had live deals). buyer_sourcing sets this around that one search.
_EXEMPT: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("routine_coverage_exempt", default=frozenset())


@contextlib.contextmanager
def exempt(*kinds: str):
    """Inside the block today's routine file does not cover these kinds (the normal budget caps still apply)."""
    token = _EXEMPT.set(_EXEMPT.get() | frozenset(k for k in kinds if k in KINDS))
    try:
        yield
    finally:
        _EXEMPT.reset(token)


def blocks(group: str, job: str, now: datetime) -> str | None:
    kind = kind_for(group, job)
    if kind and kind in _EXEMPT.get():
        return None
    return kind if kind and covered_today(kind, now) else None
