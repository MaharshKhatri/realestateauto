"""v6.2c-2 item 4 (operator 2026-12-10): fresh-lead supply. Keep 3 sending days of never-e-mailed leads queued; alarm under 1 day.

"Fresh" = a queued deal the sender could still write: `free_lead_sourcing.eligible_depth`, which runs the sender's own refusal() with the
Gmail Sent duplicate check (an address or street already written to is not fresh). A "day" = the fleet's summed cold caps on the next
sending day (a paused mailbox counts zero). The capacity orchestrator refills toward `target()` on every tick (within its existing time
and provider budgets) and calls `alarm()`: under ALARM_DAYS, ONE "[SUPPLY-LOW]" e-mail per half day (morning / afternoon) plus a red line
in /desk and the digest header.

    python -m engine.supply --status      the numbers, read from state/orchestrator_status.json (nothing is computed or sent)
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any

SUPPLY_DAYS = 3.0
ALARM_DAYS = 3.0                # 2026-12-11 (coordinator): alarm under 3 sending days (was 1)
BUYER_ALARM = True              # 2026-12-11: the same alarm names every live-deal metro under 10 contactable buyers
FLOOR = 350                     # the orchestrator's old deal floor stays the minimum
# v8.2.17 (the operator, 2026-12-19: "A 1,200 eligible lead reserve target with automatic low-supply detection"): the refill aims for at
# least RESERVE eligible never-e-mailed leads, and supply under it is "low" (the half-day [SUPPLY-LOW] alarm and the red /desk line).
import os as _os
RESERVE = max(0, int(_os.environ.get("SUPPLY_RESERVE_TARGET", "1200") or 1200))


def _na():
    from engine.auto_negotiator import _na as na
    return na()


def next_send_day(now: datetime) -> datetime:
    na = _na()
    day = now.astimezone(na.ET) + timedelta(days=1 if now.astimezone(na.ET).hour >= 8 else 0)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.replace(hour=12, minute=0, second=0, microsecond=0)


def daily_capacity(st: dict[str, Any], now: datetime) -> int:
    """All mailboxes' cold caps on the next sending day (a paused mailbox counts zero)."""
    na = _na()
    when = next_send_day(now)
    return sum(na.account_cap(a, st, when) for a in na.load_accounts() if not na.pause_active(st, when, a.id))


def target(capacity: int) -> int:
    return max(FLOOR, RESERVE, math.ceil(SUPPLY_DAYS * max(0, capacity)))


def days(fresh: int, capacity: int) -> float:
    return round(fresh / capacity, 2) if capacity > 0 else 0.0


def summary(fresh: int, capacity: int) -> dict[str, Any]:
    d = days(fresh, capacity)
    return {"fresh": fresh, "daily_capacity": capacity, "days": d, "target_days": SUPPLY_DAYS, "target": target(capacity),
            "alarm_days": ALARM_DAYS, "reserve": RESERVE,
            "low": (capacity > 0 and fresh < ALARM_DAYS * capacity) or (RESERVE > 0 and fresh < RESERVE)}


def buyer_shortages(now: datetime) -> list[str]:
    """Live-deal metros under buyer_targets.PRIORITY_FLOOR (10) contactable buyers, fewest first ("Akron: 3 buyers"). Unreadable = []."""
    if not BUYER_ALARM:
        return []
    try:
        from engine import buyer_targets
        rows = buyer_targets.priority_metros(now) or []
    except Exception:                                                     # noqa: BLE001
        return []
    out = []
    for row in rows:
        if isinstance(row, dict):
            out.append(f"{row.get('metro')}: {row.get('have', '?')} buyers")
        else:
            out.append(str(row))
    return out


def alarm(sup: dict[str, Any], now: datetime) -> bool:
    """One [SUPPLY-LOW] per half day (Eastern) while fresh supply is under ALARM_DAYS of capacity, or a live-deal metro is short of
    buyers; the body names exactly what is short."""
    short = buyer_shortages(now)
    if not sup.get("low") and not short:
        return False
    from engine import desk_alerts
    na = _na()
    local = now.astimezone(na.ET)
    slot = f"{local:%Y-%m-%d} {'AM' if local.hour < 12 else 'PM'}"
    parts = []
    if sup.get("low"):
        parts.append(f"Fresh never-e-mailed leads: {sup['fresh']} = {sup['days']} sending days at {sup['daily_capacity']} cold e-mails a day "
                     f"(alarm under {ALARM_DAYS:g} days or the {sup.get('reserve', RESERVE)} reserve, target {sup['target']}). Drop a [ROUTINE-LEADS] mail or "
                     "add rows to the Duet Sellers sheet.")
    if short:
        parts.append("Live-deal metros under 10 buyers: " + "; ".join(short) + ". Add buyers to the Duet Buyers sheet for these cities.")
    body = "\n".join(parts) + f"\nCheck: {slot}"
    title = (f"{sup['fresh']} fresh leads ({sup['days']} days)" if sup.get("low") else "seller supply OK") + (f"; {len(short)} metros short of buyers" if short else "")
    if _already_alerted(slot):                                       # 2026-12-12: one per half day really (the title's counts changed
        return False                                                 # every run, so each run was a "new" alert: 9 in 3 hours)
    sent = bool(desk_alerts.emit("SUPPLY-LOW", title, body))
    if sent:
        _mark_alerted(slot)
    return sent


def _slot_path():
    from engine import desk_state
    return Path(desk_state.directory()) / "supply_alarm_slot.json"


def _already_alerted(slot: str) -> bool:
    from engine import desk_state
    try:
        return (desk_state.read(_slot_path(), {}) or {}).get("slot") == slot
    except Exception:                                                # noqa: BLE001
        return False


def _mark_alerted(slot: str) -> None:
    from engine import desk_state
    try:
        desk_state.atomic(_slot_path(), json.dumps({"slot": slot}) + "\n")
    except Exception:                                                # noqa: BLE001
        pass


def line(orch: dict[str, Any]) -> str:
    sup = orch.get("supply") or {}
    if not sup:
        return "fresh supply: not measured yet"
    flag = "RED: " if sup.get("low") else ""
    return (f"{flag}fresh supply: {sup.get('fresh')} never-e-mailed leads = {sup.get('days')} days of "
            f"{sup.get('daily_capacity')}/day (target {sup.get('target_days')} days, alarm under {sup.get('alarm_days')})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fresh-lead supply: days of never-e-mailed leads queued.")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    from engine import free_lead_sourcing as fls
    orch = fls._orchestrator_status() or {}
    if args.json:
        print(json.dumps(orch.get("supply") or {}, indent=2))
    else:
        print(line(orch))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
