"""Read-only runtime health snapshot for a v8.3.0 release candidate.

Unknown is never reported as zero. A missing state file, an unreadable ledger, an absent systemctl
or a stopped service is `unknown` / `attention`, with the reason, so a green snapshot cannot be
manufactured by pointing the tool at an empty directory.

    python scripts/release_health.py [--json] [--service NAME ...] [--timer NAME ...]

Exit 0 = no problem found, 1 = attention needed, 2 = the snapshot itself could not be completed.
The command never writes state, never contacts a mailbox and never changes a service.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import deal_controls, deal_ledger, desk_state  # noqa: E402

DEFAULT_SERVICES = ("wholesale-autopilot.service", "autonomous-sms.service")
DEFAULT_TIMERS = ("wholesale-watchdog.timer", "wholesale-inbound.timer")


def _unit_state(name: str, kind: str) -> dict:
    exe = shutil.which("systemctl")
    if not exe:
        return {"name": name, "status": "unknown", "detail": "systemctl is not available in this environment"}
    try:
        proc = subprocess.run([exe, kind, name], capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"name": name, "status": "unknown", "detail": type(exc).__name__}
    value = (proc.stdout or proc.stderr or "").strip().splitlines()
    text = value[0] if value else ""
    status = {"active": "ok", "inactive": "attention", "failed": "attention", "unknown": "unknown"}.get(text, "unknown")
    return {"name": name, "status": status, "detail": text or f"exit {proc.returncode}"}


def _file(path: Path, now: datetime) -> dict:
    if not path.exists():
        return {"path": str(path), "status": "unknown", "detail": "missing"}
    try:
        age = max(0.0, now.timestamp() - path.stat().st_mtime)
    except OSError as exc:
        return {"path": str(path), "status": "unknown", "detail": type(exc).__name__}
    return {"path": str(path), "status": "ok", "age_seconds": round(age, 1),
            "stale": age > 6 * 3600, "detail": "present"}


def snapshot(*, now=None, services=DEFAULT_SERVICES, timers=DEFAULT_TIMERS,
             include_outcomes: bool | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    state_dir = desk_state.directory()
    out: dict = {"generated_at": now.isoformat(), "state_dir": str(state_dir), "checks": [], "counts": {}}
    checks = out["checks"]

    checks.append({"name": "state_dir", **_dir(state_dir)})
    ledger = deal_ledger.path()
    checks.append({"name": "deal_ledger", **_file(ledger, now)})
    deals = {}
    ledger_readable = False
    if ledger.exists():
        try:
            payload = json.loads(ledger.read_text(encoding="utf-8"))
            deals = payload.get("deals") if isinstance(payload, dict) else None
            if not isinstance(deals, dict):
                checks.append({"name": "deal_ledger_shape", "status": "attention", "detail": "deals is not an object"})
                deals = {}
            else:
                ledger_readable = True
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            checks.append({"name": "deal_ledger_shape", "status": "attention", "detail": type(exc).__name__})
    else:
        checks.append({"name": "deal_ledger_shape", "status": "unknown", "detail": "ledger missing: counts unknown, not zero"})
    for name in services:
        checks.append({"name": name, **_unit_state(name, "is-active")})
    for name in timers:
        checks.append({"name": name, **_unit_state(name, "is-active")})

    held: dict[str, int] = {}
    unknown_gate = 0
    for deal in deals.values():
        if not isinstance(deal, dict):
            unknown_gate += 1
            continue
        try:
            reason = deal_controls.marketing_hold(deal, now=now)
        except Exception:                                             # noqa: BLE001 - a gate crash is reported, never counted healthy
            unknown_gate += 1
            continue
        if reason:
            held[reason] = held.get(reason, 0) + 1
    out["counts"] = {"deals": len(deals) if ledger_readable else None,
                     "marketing_held": sum(held.values()) if ledger_readable else None,
                     "marketing_held_reasons": dict(sorted(held.items())),
                     "gate_errors": unknown_gate}
    if unknown_gate:
        checks.append({"name": "deal_gates", "status": "unknown", "detail": f"{unknown_gate} records could not be evaluated"})
    # Persistent outcome monitoring: a running daemon is NOT healthy while leads, delivery or urgent replies are stalled.
    want_outcomes = bool(services or timers) if include_outcomes is None else bool(include_outcomes)
    if want_outcomes:
        bw_path = state_dir / "business_watchdogs.json"
        if not bw_path.exists():
            checks.append({"name": "watchdog_heartbeat", "status": "unknown", "detail": "business_watchdogs.json missing"})
        else:
            try:
                bw_doc = json.loads(bw_path.read_text(encoding="utf-8"))
                if not isinstance(bw_doc, dict):
                    raise ValueError("not a dict")
                raw_ts = bw_doc.get("checked_at") or bw_doc.get("updated_at")
                checked = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00")) if raw_ts else None
                if checked and checked.tzinfo is None:
                    checked = checked.replace(tzinfo=timezone.utc)
                if checked is None:
                    checks.append({"name": "watchdog_heartbeat", "status": "unknown", "detail": "checked_at missing or invalid"})
                else:
                    age_s = (now - checked).total_seconds()
                    if age_s > 45 * 60:
                        checks.append({"name": "watchdog_heartbeat", "status": "attention",
                                       "detail": f"stale ({int(age_s // 60)}m old > 45m limit)"})
                    else:
                        checks.append({"name": "watchdog_heartbeat", "status": "ok",
                                       "detail": f"checked {max(0, int(age_s // 60))}m ago"})
            except (OSError, ValueError, UnicodeDecodeError) as exc:
                checks.append({"name": "watchdog_heartbeat", "status": "unknown",
                               "detail": f"business_watchdogs.json unreadable ({type(exc).__name__})"})
        try:
            from engine import business_watchdogs, supply_continuity
            bw_snap = business_watchdogs.collect(now)
            findings = business_watchdogs.evaluate(bw_snap, now)
            inv = supply_continuity.inventory(now=now)
            out["outcomes"] = {"snapshot": bw_snap, "findings": findings,
                               "supply": {"status": supply_continuity.inventory_status(inv),
                                          "fresh": inv.get("fresh"), "target": inv.get("target"),
                                          "known": supply_continuity.inventory_known(inv)}}
            if not supply_continuity.inventory_is_healthy(inv):
                st = "unknown" if not supply_continuity.inventory_known(inv) else "attention"
                checks.append({"name": "outcome_supply", "status": st,
                               "detail": f"fresh={inv.get('fresh')}/{inv.get('target')} ({supply_continuity.inventory_status(inv)})"})
            else:
                checks.append({"name": "outcome_supply", "status": "ok",
                               "detail": f"fresh={inv.get('fresh')}/{inv.get('target')}"})
            for item in findings:
                sev = str(item.get("severity") or "unknown")
                st = "unknown" if sev == "unknown" else "attention"
                checks.append({"name": f"outcome:{item.get('key')}", "status": st,
                               "detail": f"{sev}: {item.get('evidence')}"})
        except Exception as exc:                                      # noqa: BLE001 - unreadable outcomes stay unknown
            checks.append({"name": "outcomes", "status": "unknown", "detail": type(exc).__name__})
    bad = [c for c in checks if c["status"] in {"attention", "unknown"}]
    out["status"] = "attention" if any(c["status"] == "attention" for c in bad) else "unknown" if bad else "ok"
    out["problems"] = [f"{c['name']}: {c['status']} ({c.get('detail', '')})" for c in bad]
    return out


def _dir(path: Path) -> dict:
    if not path.exists():
        return {"status": "unknown", "detail": "missing"}
    if not path.is_dir():
        return {"status": "attention", "detail": "not a directory"}
    return {"status": "ok", "detail": "present"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only v8.3.0 runtime health snapshot.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--service", action="append", dest="services")
    args = parser.parse_args(argv)
    snap = snapshot(services=tuple(args.services or DEFAULT_SERVICES), include_outcomes=True)
    if args.json:
        print(json.dumps(snap, indent=1, sort_keys=True))
    else:
        print(f"v8.3.0 health: {snap['status']}  state={snap['state_dir']}")
        for c in snap["checks"]:
            print(f"  {c['status']:9} {c['name']}: {c.get('detail', '')}")
        counts = snap["counts"]
        print(f"  deals={counts.get('deals')} marketing_held={counts.get('marketing_held')} gate_errors={counts.get('gate_errors')}")
        for problem in snap["problems"]:
            print(f"  ! {problem}")
    return {"ok": 0, "attention": 1}.get(snap["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
