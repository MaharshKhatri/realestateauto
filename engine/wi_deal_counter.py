"""Wisconsin principal-deal counter: a tracked, rolling count of the sales / exchanges the operator makes in Wisconsin, so the sender can never start a new
Wisconsin deal that would push the operator toward the statutory "pattern of sales" presumption before an attorney and a license / broker structure exist.
Mirror of engine/mi_deal_counter.py (same CLI, file layout and fail-closed behavior); the data file is data/overnight_drops/wi_principal_deals.json.

Citation (VERIFIED 2026-11-28 on docs.legis.wisconsin.gov): Wis. Stat. 452.01(2)(b). A "broker" includes a person engaged wholly or in part in the business of
selling interests in real estate "to the extent that a pattern of sales or exchanges is established, whether or not the person owns the real estate", and
"Five sales or exchanges in one year or 10 sales or exchanges in 5 years is presumptive evidence of a pattern". The operator's prompt cited s. 452.01(1m) for
this; that subsection is only the "agency agreement" definition. The presumption lives in (2)(b), so (2)(b) is the citation used everywhere in this repo.

Two rolling limits, both enforced (the second is an addition beyond the operator's request, because the statute has two presumptions and a counter that watched
only the one-year number could be walked past the five-year one without ever tripping):
    * 12 months: statutory 5, operating hard stop 4 (one below the statute, so a miscount or a deal in flight never crosses it);
    * 60 months: statutory 10, operating hard stop 8 (two below, the same proportion of headroom).
Both live in config/state_profiles.yaml (`send_gate.states.WI.principal_deal_limit`: `statutory_max` / `operating_max` / `window_months` for the one-year
window and `statutory_max_long` / `operating_max_long` / `window_months_long` for the five-year window). An operating limit can never exceed its statutory one.

What counts: every Wisconsin deal recorded with `record()` (an assignment, a double close or a purchase for resale; the statute says "sales or exchanges", and whether
an assignment of a contract or an LLC's sale counts is an open question for a Wisconsin attorney, so a deal of ANY kind is counted until one answers). A deal that is
signed but not yet closed still counts: record it when you sign. A deal counts from its date through its anniversary (12 / 60 months) inclusive and frees up the
day after (the conservative reading).

This is a PRESUMPTION, not a safe harbor: "presumptive evidence" is rebuttable only by evidence, and staying under the numbers does not mean no pattern can be found
(a pattern may be established on fewer sales). Wis. Stat. 710.13 (the wholesaler written-notice and rescission regime) applies on top of this whatever the count.

The gate (engine.send_state_gate) refuses ALL automated Wisconsin outreach, listing inquiries and buyer notes alike (a new inquiry is a new potential deal), once
EITHER window has no deals left. A missing counter file is an empty counter; a corrupt one fails closed (treated as exhausted).

    python -m engine.wi_deal_counter --status
    python -m engine.wi_deal_counter --record "<short deal label>" [--date 2026-12-10] [--kind assignment|double_close|purchase] [--note "..."]
    python -m engine.wi_deal_counter --remove "<label>"
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
COUNTER_PATH = ROOT / "data" / "overnight_drops" / "wi_principal_deals.json"          # git-ignored (data/overnight_drops/)
KINDS = ("assignment", "double_close", "purchase")
DEFAULT_LIMIT = {"statutory_max": 5, "operating_max": 4, "window_months": 12,
                 "statutory_max_long": 10, "operating_max_long": 8, "window_months_long": 60,
                 "warn_at_remaining": 1,
                 "statute": "Wis. Stat. 452.01(2)(b)",
                 "statute_text_checked": "2026-11-28, docs.legis.wisconsin.gov",
                 "triggers": [
                     "(a) ONE YEAR: five sales or exchanges in one year is presumptive evidence of a pattern of sales (counted here; hard stop at the operating limit of 4)",
                     "(b) FIVE YEARS: ten sales or exchanges in five years is presumptive evidence of a pattern (counted here; hard stop at the operating limit of 8)",
                     "(c) OWNERSHIP IS NO DEFENSE: a person engaged wholly or in part in the business of selling interests in real estate is a broker to the extent a pattern is established, whether or not the person owns the real estate",
                     "(d) Wis. Stat. 710.13 (written wholesaler notice to the seller, equitable-interest notice to the assignee, rescission rights) applies whatever the count"],
                 "presumption_note": "Presumptive evidence is rebuttable only by evidence, and staying under these numbers is NOT a safe harbor: a pattern can be found on fewer sales.",
                 "attorney_questions": "A Wisconsin attorney must confirm what counts as a 'sale or exchange' (an assignment of a contract, a double close, a sale by an LLC), whether the operator's activity already establishes a pattern, and how the Wis. Stat. 710.13 notices interact with a license."}

_WINDOWS = (("12m", "statutory_max", "operating_max", "window_months"), ("60m", "statutory_max_long", "operating_max_long", "window_months_long"))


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
    for _, stat, oper, _w in _WINDOWS:
        out[oper] = min(int(out[oper]), int(out[stat]))                  # an operating limit can never exceed its statutory one
    return out


def in_window(deals: list[dict[str, Any]], cfg: dict[str, Any] | None = None, today: date | None = None, *, window: str = "12m") -> list[dict[str, Any]]:
    """The deals still counting in one window ("12m" or "60m")."""
    lim = limits(cfg)
    months = int(lim[next(w for key, _s, _o, w in _WINDOWS if key == window)])
    start = _shift_months(today or _today(), -months)
    return [d for d in deals if date.fromisoformat(d["date"]) >= start]            # conservative: a deal still counts ON its anniversary


def _windows(deals: list[dict[str, Any]], lim: dict[str, Any], today: date | None) -> list[dict[str, Any]]:
    out = []
    for key, stat, oper, mon in _WINDOWS:
        inside = in_window(deals, lim, today, window=key)
        count, op = len(inside), int(lim[oper])
        left = max(0, op - count)
        frees = None
        if left == 0:                                                       # the (count - op + 1)th oldest deal must age out before one slot is free
            ages = sorted(date.fromisoformat(d["date"]) for d in inside)
            frees = _shift_months(ages[count - op], int(lim[mon])) + timedelta(days=1)
        out.append({"window": key, "months": int(lim[mon]), "count": count, "operating_max": op, "statutory_max": int(lim[stat]), "remaining": left,
                    "next_slot_frees_on": frees.isoformat() if frees else None})
    return out


def remaining(cfg: dict[str, Any] | None = None, *, path: Path | None = None, today: date | None = None) -> int:
    """Deals left before the FIRST operating limit (the smaller of the two windows' headroom)."""
    lim = limits(cfg)
    return min(w["remaining"] for w in _windows(load(path), lim, today))


def status(cfg: dict[str, Any] | None = None, *, path: Path | None = None, today: date | None = None) -> dict[str, Any]:
    lim = limits(cfg)
    try:
        wins = _windows(load(path), lim, today)
    except CounterCorrupt as exc:
        return {"ok": False, "error": str(exc), "remaining": 0}
    left = min(w["remaining"] for w in wins)
    blocking = [w for w in wins if w["remaining"] == 0]
    frees = max(w["next_slot_frees_on"] for w in blocking) if blocking else None       # every window at its limit must free a slot
    return {"ok": True, "windows": wins, "count": wins[0]["count"], "operating_max": lim["operating_max"], "statutory_max": lim["statutory_max"],
            "window_months": lim["window_months"], "remaining": left, "next_slot_frees_on": frees, "statute": lim["statute"], "statute_text_checked": lim["statute_text_checked"],
            "triggers": list(lim["triggers"]), "presumption_note": lim["presumption_note"], "attorney_questions": lim["attorney_questions"],
            "state": "STOP: limit reached, no new Wisconsin outreach" if left == 0 else ("WARN: one deal left before a limit" if left <= int(lim["warn_at_remaining"]) else "ok")}


def limit_problem(cfg: dict[str, Any] | None, *, path: Path | None = None, today: date | None = None) -> str | None:
    """Why Wisconsin outreach must stop, or None. Fails closed on an unreadable counter."""
    lim = limits(cfg)
    try:
        wins = _windows(load(path), lim, today)
    except CounterCorrupt as exc:
        return f"the Wisconsin principal-deal counter is unreadable ({exc}): Wisconsin outreach is stopped until it is fixed"
    hit = [w for w in wins if w["remaining"] <= 0]
    if hit:
        w = hit[0]
        return (f"the Wisconsin principal-deal limit is reached ({w['operating_max']} deals in {w['months']} months, statutory presumption at {w['statutory_max']}; "
                f"{lim['statute']}): no new Wisconsin outreach until an attorney-reviewed license / broker structure is in place or a deal ages out of the window")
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
    ap = argparse.ArgumentParser(description="Wisconsin principal-deal counter (two rolling windows: 12 and 60 months)")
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
        cfg = (((yaml.safe_load((ROOT / "config" / "state_profiles.yaml").read_text(encoding="utf-8")) or {}).get("send_gate") or {}).get("states") or {}).get("WI", {}).get("principal_deal_limit")
    except Exception:                                            # noqa: BLE001
        cfg = None
    try:
        if args.record:
            print(json.dumps(record(args.record, when=args.date, kind=args.kind, note=args.note)))
        elif args.remove:
            print("removed" if remove(args.remove) else "no such deal")
    except (ValueError, CounterCorrupt) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    st = status(cfg)
    print(json.dumps({k: v for k, v in st.items() if k not in ("triggers", "presumption_note", "attorney_questions")}, indent=1))
    if st.get("ok"):
        print(f"\nWhat {st['statute']} says (statute text checked {st['statute_text_checked']}); both windows are counted and either one stops all new Wisconsin outreach:")
        for t in st["triggers"]:
            print("  " + t)
        print(f"  Not a safe harbor: {st['presumption_note']}\n  An attorney must confirm what counts as a sale: {st['attorney_questions']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
