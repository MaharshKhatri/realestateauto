"""Michigan principal-deal counter: a tracked, rolling-12-month count of deals the operator closes as an UNLICENSED principal in Michigan,
so the sender can never start a new Michigan deal that would take the operator past the limit before the LLC / broker set-up exists.

The statute and the numbers come from the operator's own research (MCL 339.2502b, "a statutory limit of 5 deals in 12 months"); this code has
NOT independently read the section and the operator's own prompts disagree on the figure (4 in one line, 5 in another). Both are therefore in
config/state_profiles.yaml (`send_gate.states.MI.principal_deal_limit`): `statutory_max` is the number the operator was told, `operating_max` is the
number this sender will not let a new deal exceed (default 4: one below, so a miscount or a deal in flight never crosses it). A Michigan attorney
should confirm both, and whether an assignment, a double close and a purchase each count. Until then a deal of ANY kind is counted.

Window: a deal counts from its date through its 12-month anniversary inclusive and frees up the day after (the conservative reading of "12 months").

What counts: every Michigan deal recorded with `record()` (an assignment, a double close or a purchase for resale), counted from its date for
`window_months`. A deal that is signed but not yet closed still counts (record it when you sign, not when it closes).

The statute (MCL 339.2502b(1)) has THREE principal-vocation triggers, not one: volume (more than 5 sales in 12 months), holding yourself out as principally engaged in
selling real estate, and time (over 50% of working time or more than 15 hours a week in any 6-month period); only the first can be counted by software, so status output
prints all three and the Michigan e-mail copy rule refuses holding-out phrases.

The gate (engine.send_state_gate) refuses ALL automated Michigan outreach, listing inquiries and buyer notes alike (a new inquiry is a new potential
deal), once `remaining() == 0`. A missing counter file is an empty counter; a corrupt one fails closed (treated as exhausted).

    python -m engine.mi_deal_counter --status
    python -m engine.mi_deal_counter --record "<short deal label>" [--date 2026-12-10] [--kind assignment|double_close|purchase] [--note "..."]
    python -m engine.mi_deal_counter --remove "<label>"
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
COUNTER_PATH = ROOT / "data" / "overnight_drops" / "mi_principal_deals.json"          # git-ignored (data/overnight_drops/)
KINDS = ("assignment", "double_close", "purchase")
DEFAULT_LIMIT = {"statutory_max": 5, "operating_max": 4, "window_months": 12, "warn_at_remaining": 1,
                 "statute": "MCL 339.2502b(1), 2016 PA 502, eff. 2017-03-29",
                 "statute_text_checked": "2026-11-27, legislature.mi.gov (complete through PA 114 of 2026)",
                 "triggers": [
                     "(a) VOLUME: engaging in more than 5 real estate sales in any 12-month period (counted here; hard stop at the operating limit)",
                     "(b) HOLDING OUT: representing to the public that he or she is principally engaged in the sale of real estate (not countable by software; the Michigan copy rule refuses such phrases)",
                     "(c) TIME: devoting over 50% of working time, or more than 15 hours per week in any 6-month period, to the sale of real estate (not countable by software: track your own hours)",
                     "(d) applies only to a real estate salesperson (not applicable unless the operator becomes a licensee)"],
                 "broker_exception": "None of the triggers applies if the owner engages the services of a licensed real estate broker in connection with those sales.",
                 "attorney_questions": "Whether assigning a contract, a double close, or a sale by an LLC counts as a sale of real estate by an individual owner; whether current activity already meets (c)."}


class CounterCorrupt(RuntimeError):
    pass


def _today() -> date:
    return date.today()


def _shift_months(d: date, months: int) -> date:
    """d moved by `months` (negative = earlier), the day clipped to the target month's length."""
    y, m = divmod(d.year * 12 + (d.month - 1) + months, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def load(path: Path | None = None) -> list[dict[str, Any]]:
    """The recorded deals. A missing file is an empty counter; a file that exists but cannot be read raises CounterCorrupt (the gate then fails closed)."""
    p = path or COUNTER_PATH
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        deals = raw["deals"] if isinstance(raw, dict) else raw
        if not isinstance(deals, list):
            raise ValueError("deals is not a list")
        out = []
        for d in deals:
            out.append({"label": str(d["label"]), "date": date.fromisoformat(str(d["date"])).isoformat(), "kind": str(d.get("kind") or "assignment"), "note": str(d.get("note") or "")})
        return out
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CounterCorrupt(f"{p.name} cannot be read ({type(exc).__name__}): fix or remove it") from exc


def _write(deals: list[dict[str, Any]], path: Path | None = None) -> None:
    p = path or COUNTER_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"deals": deals}, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def limits(cfg: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(DEFAULT_LIMIT)
    out.update({k: v for k, v in (cfg or {}).items() if v is not None})
    out["operating_max"] = min(int(out["operating_max"]), int(out["statutory_max"]))       # the operating limit can never exceed the statutory one
    return out


def in_window(deals: list[dict[str, Any]], cfg: dict[str, Any] | None = None, today: date | None = None) -> list[dict[str, Any]]:
    lim = limits(cfg)
    start = _shift_months(today or _today(), -int(lim["window_months"]))
    return [d for d in deals if date.fromisoformat(d["date"]) >= start]            # conservative: a deal still counts ON its 12-month anniversary


def remaining(cfg: dict[str, Any] | None = None, *, path: Path | None = None, today: date | None = None) -> int:
    lim = limits(cfg)
    return max(0, int(lim["operating_max"]) - len(in_window(load(path), lim, today)))


def status(cfg: dict[str, Any] | None = None, *, path: Path | None = None, today: date | None = None) -> dict[str, Any]:
    lim = limits(cfg)
    try:
        deals = in_window(load(path), lim, today)
    except CounterCorrupt as exc:
        return {"ok": False, "error": str(exc), "remaining": 0}
    left = max(0, int(lim["operating_max"]) - len(deals))
    oldest = min((date.fromisoformat(d["date"]) for d in deals), default=None)
    frees = _shift_months(oldest, int(lim["window_months"])) + timedelta(days=1) if oldest and left == 0 else None
    return {"ok": True, "count": len(deals), "operating_max": lim["operating_max"], "statutory_max": lim["statutory_max"], "window_months": lim["window_months"],
            "remaining": left, "next_slot_frees_on": frees.isoformat() if frees else None, "statute": lim["statute"], "statute_text_checked": lim["statute_text_checked"],
            "triggers": list(lim["triggers"]), "broker_exception": lim["broker_exception"], "attorney_questions": lim["attorney_questions"],
            "state": "STOP: limit reached, no new Michigan outreach" if left == 0 else ("WARN: one deal left before the limit" if left <= int(lim["warn_at_remaining"]) else "ok")}


def limit_problem(cfg: dict[str, Any] | None, *, path: Path | None = None, today: date | None = None) -> str | None:
    """Why Michigan outreach must stop, or None. Fails closed on an unreadable counter."""
    lim = limits(cfg)
    try:
        left = remaining(lim, path=path, today=today)
    except CounterCorrupt as exc:
        return f"the Michigan principal-deal counter is unreadable ({exc}): Michigan outreach is stopped until it is fixed"
    if left <= 0:
        return (f"the Michigan principal-deal limit is reached ({lim['operating_max']} deals in {lim['window_months']} months, statutory figure {lim['statutory_max']}; "
                f"{lim['statute']}): no new Michigan outreach until the LLC / broker set-up is in place or a deal ages out of the window")
    return None


def record(label: str, *, when: str | None = None, kind: str = "assignment", note: str = "", path: Path | None = None) -> dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    label = label.strip()
    if not label:
        raise ValueError("a short deal label is required")
    day = date.fromisoformat(when) if when else _today()
    deals = load(path)
    if any(d["label"].lower() == label.lower() for d in deals):
        raise ValueError(f"{label!r} is already recorded")
    deals.append({"label": label, "date": day.isoformat(), "kind": kind, "note": note})
    _write(deals, path)
    return {"label": label, "date": day.isoformat(), "kind": kind}


def remove(label: str, *, path: Path | None = None) -> bool:
    deals = load(path)
    keep = [d for d in deals if d["label"].lower() != label.strip().lower()]
    if len(keep) == len(deals):
        return False
    _write(keep, path)
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Michigan principal-deal counter (rolling window)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--record", metavar="LABEL", help="count a deal you signed as principal (do it at signing, not at closing)")
    ap.add_argument("--date", help="YYYY-MM-DD (default today)")
    ap.add_argument("--kind", choices=KINDS, default="assignment")
    ap.add_argument("--note", default="")
    ap.add_argument("--remove", metavar="LABEL")
    args = ap.parse_args(argv)
    cfg = None
    try:
        import yaml
        cfg = (((yaml.safe_load((ROOT / "config" / "state_profiles.yaml").read_text(encoding="utf-8")) or {}).get("send_gate") or {}).get("states") or {}).get("MI", {}).get("principal_deal_limit")
    except Exception:                                            # noqa: BLE001
        cfg = None
    if args.record:
        print(json.dumps(record(args.record, when=args.date, kind=args.kind, note=args.note)))
    elif args.remove:
        print("removed" if remove(args.remove) else "no such deal")
    st = status(cfg)
    print(json.dumps({k: v for k, v in st.items() if k not in ("triggers", "broker_exception", "attorney_questions")}, indent=1))
    if st.get("ok"):
        print(f"\nThe three ways an individual owner becomes a principal-vocation seller under {st['statute']} (statute text checked {st['statute_text_checked']}):")
        for t in st["triggers"]:
            print("  " + t)
        print(f"  Exception: {st['broker_exception']}\n  Ask an attorney: {st['attorney_questions']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
