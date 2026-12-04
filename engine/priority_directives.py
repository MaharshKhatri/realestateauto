"""Buyer-blitz directives: a warm deal with fewer than five verified cash buyers in its ZIP gets a P1_BUYER_BLITZ in state/priority_directives.json.

While a directive is active the sender's buyer notes for that market go to the front of the partner queue (a lower "priority" sends first) and the
executive brief leads with it. Nothing here sends, buys data or shares a street address. Standard library only.

    python -m engine.priority_directives --add 43206 --market "Columbus, OH" [--reason TEXT] | --status | --close 43206
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
NEEDED = 5
TAG = "P1_BUYER_BLITZ"


def state_dir() -> Path:
    base = os.environ.get("NATIONAL_AUTOPILOT_STATE_DIR")
    return Path(base) if base else ROOT / "state"


def path() -> Path:
    return state_dir() / "priority_directives.json"


def _read(p: Path, default: Any) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def load() -> list[dict[str, Any]]:
    raw = _read(path(), {})
    return list(raw.get("directives") or []) if isinstance(raw, dict) else []


def _save(items: list[dict[str, Any]]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"directives": items}, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def buyer_count(zip_code: str, rows: list[dict[str, Any]] | None = None) -> int:
    """Verified cash buyers whose stated box names the ZIP: a buyer role, a usable e-mail or phone, not signed-deals-only."""
    if rows is None:
        raw = _read(state_dir() / "verified_buyers.json", [])
        rows = raw if isinstance(raw, list) else list(raw.get("buyers") or [])
    return sum(1 for r in rows if zip_code in str(r.get("box") or "") and "buyer" in str(r.get("role") or "").lower()
               and r.get("outreach_class") != "SIGNED_DEALS_ONLY" and (r.get("email_verdict") == "SAFE_TO_EMAIL" or r.get("phone")))


def upsert(zip_code: str, market: str, reason: str = "", *, now: datetime | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Create or refresh the directive for this ZIP: active while it has fewer than five verified buyers."""
    now = now or datetime.now(timezone.utc)
    items = load()
    entry = next((d for d in items if d.get("zip") == zip_code), None)
    if entry is None:
        entry = {"type": TAG, "priority": 1, "zip": zip_code, "market": market, "created": now.isoformat(timespec="seconds")}
        items.append(entry)
    count = buyer_count(zip_code, rows)
    entry.update(buyers=count, needed=NEEDED, active=count < NEEDED, updated=now.isoformat(timespec="seconds"), reason=reason or entry.get("reason", ""))
    _save(items)
    return entry


def close(zip_code: str) -> bool:
    items = load()
    hit = [d for d in items if d.get("zip") == zip_code]
    for d in hit:
        d["active"], d["closed"] = False, True
    _save(items)
    return bool(hit)


def active() -> list[dict[str, Any]]:
    return [d for d in load() if d.get("active") and not d.get("closed")]


def boost_partner_queue(queue_path: Path | None = None) -> int:
    """Move unsent buyer notes for an active directive's city to the front. Returns how many changed."""
    from engine import auto_negotiator as an                                    # noqa: PLC0415
    na = an._na()
    cities = {str(d.get("market") or "").split(",")[0].strip().lower() for d in active()} - {""}
    if not cities:
        return 0
    target = queue_path or na.PARTNER_QUEUE_PATH
    changed = 0
    with na.file_lock("queue"):
        raw = _read(target, None)
        if raw is None:
            return 0
        items = raw if isinstance(raw, list) else raw.get("items") or []
        for it in items:
            where = " ".join(str(it.get(k) or "") for k in ("market", "city", "subject")).lower()
            if any(c in where for c in cities) and float(it.get("priority", 100)) > 1:
                it["priority"] = 1
                changed += 1
        if changed:
            na.atomic_write_json(target, raw)
    return changed


def refresh(now: datetime) -> None:
    for d in load():
        if not d.get("closed"):
            upsert(d["zip"], d.get("market", ""), now=now)
    boost_partner_queue()


def lines() -> list[str]:
    return [f"{d['type']}: {d['market']} {d['zip']} has {d['buyers']} of {d['needed']} verified cash buyers" for d in active()]


RUNNER_HOOKS = {"brain_30m": refresh}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--add")
    ap.add_argument("--market", default="")
    ap.add_argument("--reason", default="")
    ap.add_argument("--close")
    ap.add_argument("--status", action="store_true")
    args = ap.parse_args(argv)
    if args.add:
        upsert(args.add, args.market, args.reason)
        boost_partner_queue()
    if args.close:
        close(args.close)
    print("\n".join(lines()) or "no active directive")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
