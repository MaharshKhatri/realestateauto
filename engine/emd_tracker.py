"""Earnest-money ledger and the Business Day 8 kill switch (state/emd_ledger.json, git-ignored). It never sends, signs or wires anything.

Day 0 is the contract's Effective Date; business days skip weekends and US federal holidays. Unless BOTH the buyer's assignment is signed AND the buyer's non-refundable
deposit has been wired, the operator is pushed at 12:00 PM ET on Business Day 7 (decide) and Day 8 (terminate in writing today), and a one-page notice is pre-staged for
the operator to sign. The inspection period in our draft is 10 business days; confirm the contract's own wording (and its delivery method) before relying on Day 8.

    python -m engine.emd_tracker --status
    python -m engine.emd_tracker --open D1 --amount 500 --effective 2026-12-03 --title "Example Title"
    python -m engine.emd_tracker --confirm D1 buyer_assignment_signed | buyer_nonrefundable_emd_wired
    python -m engine.emd_tracker --close D1 --outcome refunded | applied | forfeited
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from engine import push_notify, safe_state                          # noqa: E402

ET = ZoneInfo("America/New_York")
STARTING_CAPITAL = 1500
EMD_POOL_CAP = 1250
FLAGS = ("buyer_assignment_signed", "buyer_nonrefundable_emd_wired")


def state_dir() -> Path:
    return Path(os.environ.get("CEO_STATE_DIR") or ROOT / "state")


def ledger_path() -> Path:
    return state_dir() / "emd_ledger.json"


@contextlib.contextmanager
def _locked():
    state_dir().mkdir(parents=True, exist_ok=True)
    with open(state_dir() / "emd_ledger.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def load() -> dict[str, Any]:
    """A damaged ledger with no verified backup raises (safe_state): money state is never replaced by an empty default."""
    data = safe_state.load_json(ledger_path(), None, restore_missing=True)
    data = data or {"starting_capital": STARTING_CAPITAL, "emd_pool_cap": EMD_POOL_CAP, "active_escrows": [], "closed_escrows": [], "forfeited": 0}
    data["available_emd_cash"] = available(data)
    return data


def available(data: dict[str, Any]) -> float:
    out = sum(float(e["amount"]) for e in data.get("active_escrows", []))
    lost = float(data.get("forfeited") or 0)
    return max(0.0, min(float(data["emd_pool_cap"]) - out - lost, float(data["starting_capital"]) - out - lost))


def _save(data: dict[str, Any]) -> None:
    data["available_emd_cash"] = available(data)
    safe_state.write_json(ledger_path(), data)
    os.chmod(ledger_path(), 0o600)


def open_escrow(deal_id: str, amount: float, effective: str, *, title: str = "", agent_email: str = "", title_email: str = "",
                street: str = "") -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,24}", deal_id):
        raise ValueError("deal id: letters, digits, - and _ only (never an address)")
    date.fromisoformat(effective)
    with _locked():
        data = load()
        if any(e["id"] == deal_id for e in data["active_escrows"]):
            raise ValueError(f"{deal_id} already has an open escrow")
        if amount <= 0 or amount > available(data):
            raise ValueError(f"deposit ${amount:,.0f} exceeds the ${available(data):,.0f} available")
        escrow = {"id": deal_id, "amount": amount, "effective_date": effective, "title_company": title, "agent_email": agent_email,
                  "title_email": title_email, "street": street, **{f: False for f in FLAGS}}
        data["active_escrows"].append(escrow)
        _save(data)
        return escrow


def confirm(deal_id: str, flag: str) -> None:
    if flag not in FLAGS:
        raise ValueError(f"flag must be one of {FLAGS}")
    with _locked():
        data = load()
        next(e for e in data["active_escrows"] if e["id"] == deal_id)[flag] = True
        _save(data)


def close_escrow(deal_id: str, outcome: str) -> None:
    if outcome not in ("refunded", "applied", "forfeited"):
        raise ValueError("outcome must be refunded, applied or forfeited")
    with _locked():
        data = load()
        e = next(e for e in data["active_escrows"] if e["id"] == deal_id)
        data["active_escrows"].remove(e)
        data.setdefault("closed_escrows", []).append({**e, "outcome": outcome})
        if outcome == "forfeited":
            data["forfeited"] = float(data.get("forfeited") or 0) + float(e["amount"])
        _save(data)


def is_business_day(d: date) -> bool:
    from engine.auto_negotiator import _na                          # the sender's federal-holiday calendar, one source of truth
    return _na().is_business_day(d)


def business_day(effective: date, n: int) -> date:
    d = effective
    while n > 0:
        d += timedelta(days=1)
        n -= is_business_day(d)
    return d


def deadlines(effective: str) -> dict[int, datetime]:
    start = date.fromisoformat(effective)
    return {n: datetime.combine(business_day(start, n), datetime.min.time(), ET).replace(hour=12) for n in (7, 8)}


def protected(escrow: dict[str, Any]) -> bool:
    return all(escrow.get(f) is True for f in FLAGS)


def notice_text(escrow: dict[str, Any], day8: datetime) -> str:
    return f"""NOTICE OF TERMINATION, MUTUAL CANCELLATION AND EARNEST MONEY REFUND
(Draft pre-staged by software. NOT SIGNED, NOT SENT. Check the contract's notice method and deadline; have an attorney review.)

Deal reference: {escrow['id']}          Property: ______________________________
Purchase agreement Effective Date: {escrow['effective_date']}
Escrow holder: {escrow.get('title_company') or '______________________________'}
Earnest money on deposit: ${float(escrow['amount']):,.2f}

1. TERMINATION. Buyer terminates the purchase agreement under its inspection contingency, effective on delivery of this notice, no later than {day8:%A %B %-d, %Y}.
2. REFUND. The escrow holder is directed to return the full earnest money to Buyer.
3. MUTUAL CANCELLATION. If Seller signs below, both parties release each other from the agreement. Buyer's termination in item 1 does not depend on Seller's signature.

Buyer: ______________________________   Date: ____________
Seller: _____________________________   Date: ____________
"""


def check(now: datetime) -> list[tuple[str, int]]:
    """Push and pre-stage for every unprotected escrow that has reached Day 7 / Day 8 noon. Safe to repeat: push_notify sends each (deal, day) once."""
    fired: list[tuple[str, int]] = []
    now_et = now.astimezone(ET)
    for escrow in load()["active_escrows"]:
        if protected(escrow):
            continue
        due = deadlines(escrow["effective_date"])
        day = 8 if now_et >= due[8] else 7 if now_et >= due[7] else 0
        if not day:
            continue
        path = state_dir() / "emd" / f"{escrow['id']}_cancellation_notice.md"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(notice_text(escrow, due[8]), encoding="utf-8")
            path.chmod(0o600)
        push_notify.emd_kill_switch(escrow["id"], day)
        fired.append((escrow["id"], day))
        if day == 8 and not escrow.get("cancellation_sent_at"):
            auto_cancel(escrow, now)
    return fired


def auto_cancel(escrow: dict[str, Any], now: datetime) -> str:
    """v5.8 item 1c: Business Day 8 with no buyer commitment + non-refundable deposit: the written cancellation and refund request goes to the
    listing agent and the title company, [CANCEL-SENT] is pushed, and the deal is marked DEAD. Not sent = the operator is told to send it by hand."""
    from engine import desk_alerts, money_safety
    status = money_safety.send_cancellation(escrow, now)
    if status == "sent":
        with _locked():
            data = load()
            for e in data["active_escrows"]:
                if e["id"] == escrow["id"]:
                    e["cancellation_sent_at"] = now.isoformat()
            _save(data)
        push_notify.send_push("CANCEL-SENT", f"Deal {push_notify.scrub(escrow['id'], 24)}: the written cancellation and refund request went out.",
                              priority="high", dedup_key=f"cancel:{escrow['id']}", tags=["warning"], category="ready_to_sign")
        _mark_dead(escrow, now)
        money_safety.close(escrow.get("deal") or escrow["id"], "cancelled")
    subject, body = money_safety.cancellation_text(escrow)
    try:
        desk_alerts.emit("CANCEL-SENT" if status == "sent" else "APPROVE-CONTRACT", f"{escrow['id']}: cancellation " + status,
                         (f"Sent to the agent and the title company ({status}):" if status == "sent" else
                          f"NOT SENT ({status}): send this cancellation by hand TODAY, before the inspection period ends.") +
                         f"\n\nSubject: {subject}\n\n{body}")
    except Exception:                                                # noqa: BLE001 - an alert never stops the check
        pass
    return status


def _mark_dead(escrow: dict[str, Any], now: datetime) -> None:
    from engine import deal_ledger, desk_state
    key = escrow.get("deal") or escrow["id"]
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        if deal := data["deals"].get(key):
            deal.update(stage="DEAD", priority=9, dead_reason="inspection cancellation sent", cancelled_at=now.isoformat())


def open_slots(amount: int = 500) -> int:
    """How many more deposits of `amount` the pool can fund right now."""
    return int(load()["available_emd_cash"] // amount)


RUNNER_HOOKS = {"emd_check": check}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Earnest-money ledger")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--open", metavar="ID")
    ap.add_argument("--amount", type=float, default=500)
    ap.add_argument("--effective")
    ap.add_argument("--title", default="")
    ap.add_argument("--agent-email", default="")
    ap.add_argument("--title-email", default="")
    ap.add_argument("--street", default="")
    ap.add_argument("--confirm", nargs=2, metavar=("ID", "FLAG"))
    ap.add_argument("--close", metavar="ID")
    ap.add_argument("--outcome")
    a = ap.parse_args(argv)
    if a.open:
        open_escrow(a.open, a.amount, a.effective or "", title=a.title, agent_email=a.agent_email, title_email=a.title_email,
                    street=a.street)
    if a.confirm:
        confirm(*a.confirm)
    if a.close:
        close_escrow(a.close, a.outcome or "")
    data = load()
    rows = [{**e, "day7": f"{deadlines(e['effective_date'])[7]:%a %m/%d %H:%M}", "day8": f"{deadlines(e['effective_date'])[8]:%a %m/%d %H:%M}"} for e in data["active_escrows"]]
    print(json.dumps({**data, "active_escrows": rows}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
