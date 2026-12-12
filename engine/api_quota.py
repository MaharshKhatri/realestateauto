"""v7.4: one counter for every free / trial data API, kept at 85% of each plan so a provider is never run to zero.

Counts live under the "free_quota" key of data/brain/api_ledger.json (the same file, lock and atomic write as the Anthropic spend
ledger; other keys are left untouched). Each provider has a plan limit and a period: "month" (resets on the 1st, Eastern) or "total"
(a one-time allowance such as a trial). The cap is floor(0.85 x limit) unless API_QUOTA_<PROVIDER> names another number (0 = off).

claim() books one call BEFORE the request and returns False at the cap, so a crash can never spend past it; refund() gives a claim back
when the request never reached the provider (no key, network error before sending). An unreadable ledger is fail closed: no call.

    python -m engine.api_quota --status [--json]
"""
from __future__ import annotations

import argparse
import json
import math
import os
from datetime import datetime, timezone
from typing import Any

SHARE = 0.85

# provider -> (plan limit, period). Plans as the operator saved them on 2026-12-12; Emailable and Hunter are what was LEFT then.
PLANS: dict[str, tuple[int, str]] = {
    "zerobounce": (100, "month"),
    "millionverifier": (100, "month"),
    "emailable": (83, "total"),          # floor(0.85 x 83) = 70, the operator's cap ("~80 left, cap 70")
    "hunter": (28, "total"),             # 28 credits left: Domain Search / Email Finder on Columbus + Detroit buyer domains only
    "realtyapi": (250, "month"),
    "zillapi": (100, "month"),
    "rentcast": (50, "month"),
    "attom": (100, "total"),             # 30-day trial: treated as a one-time allowance
    "telnyx_cnam": (60, "month"),        # caller-name lookups are billed per call: kept small on purpose
    "hud_fmr": (10_000, "month"),        # free and unmetered; counted so a loop can never hammer it
}


def _env_cap(provider: str) -> int | None:
    raw = os.environ.get(f"API_QUOTA_{provider.upper()}", "").strip()
    if not raw:
        return None
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return None


def cap(provider: str) -> int:
    over = _env_cap(provider)
    if over is not None:
        return over
    limit, _period = PLANS.get(provider, (0, "month"))
    return int(math.floor(limit * SHARE))


def period_key(provider: str, now: datetime | None = None) -> str:
    _limit, period = PLANS.get(provider, (0, "month"))
    if period == "total":
        return "total"
    from engine import anthropic_client as ac
    return ac.et_day(now or datetime.now(timezone.utc))[:7]


def _cell(raw: dict[str, Any], provider: str) -> dict[str, Any]:
    book = raw.setdefault("free_quota", {})
    if not isinstance(book, dict):
        book = raw["free_quota"] = {}
    cell = book.setdefault(provider, {})
    if not isinstance(cell, dict):
        cell = book[provider] = {}
    return cell


def used(provider: str, now: datetime | None = None) -> int:
    from engine import anthropic_client as ac
    try:
        with ac._locked(ac.ledger_path()):
            raw = ac._read()
    except Exception:                                                   # noqa: BLE001 - unreadable: treat as full (fail closed)
        return cap(provider)
    return int(((raw.get("free_quota") or {}).get(provider) or {}).get(period_key(provider, now)) or 0)


def left(provider: str, now: datetime | None = None) -> int:
    return max(0, cap(provider) - used(provider, now))


def claim(provider: str, now: datetime | None = None, *, n: int = 1) -> bool:
    """Book n calls for this period if they fit under the cap. False = do not call (cap reached, unknown provider or unreadable ledger)."""
    if provider not in PLANS or n <= 0:
        return False
    from engine import anthropic_client as ac
    try:
        with ac._locked(ac.ledger_path()):
            raw = ac._read()
            cell = _cell(raw, provider)
            key = period_key(provider, now)
            have = int(cell.get(key) or 0)
            if have + n > cap(provider):
                return False
            cell[key] = have + n
            ac._write(raw)
            return True
    except Exception:                                                   # noqa: BLE001 - fail closed
        return False


def refund(provider: str, now: datetime | None = None, *, n: int = 1) -> None:
    """Give back a claim whose request never reached the provider."""
    from engine import anthropic_client as ac
    try:
        with ac._locked(ac.ledger_path()):
            raw = ac._read()
            cell = _cell(raw, provider)
            key = period_key(provider, now)
            cell[key] = max(0, int(cell.get(key) or 0) - n)
            ac._write(raw)
    except Exception:                                                   # noqa: BLE001
        pass


def status(now: datetime | None = None) -> dict[str, dict[str, Any]]:
    out = {}
    for provider, (limit, period) in PLANS.items():
        u = used(provider, now)
        out[provider] = {"plan": limit, "period": period, "cap": cap(provider), "used": u, "left": max(0, cap(provider) - u)}
    return out


def lines(now: datetime | None = None) -> list[str]:
    st = status(now)
    return ["FREE DATA APIs (used / 85% cap): " + ", ".join(f"{p} {v['used']}/{v['cap']}" for p, v in st.items() if p != "hud_fmr")]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Free / trial data API counters (85% of each plan)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    st = status()
    if args.json:
        print(json.dumps(st, indent=1))
    else:
        for p, v in st.items():
            print(f"{p:16} {v['used']:>5} / {v['cap']:<5} ({v['period']}, plan {v['plan']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
