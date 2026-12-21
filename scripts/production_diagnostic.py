#!/usr/bin/env python3
"""Safe read-only production diagnostic (v8.3.2).

Reports the outcome watchdogs, lead supply, runner-hook registration, final-gate outcomes and provider-versus-ledger
delivery evidence. It never sends, refills, approves, repairs or writes state, and it never prints a credential.
Provider delivery evidence can be supplied as JSON with {"provider": [...], "ledger": [...]}.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import production_diagnostics  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only business-outcome diagnostic")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--evidence", type=Path,
                        help='optional JSON {"provider": [...], "ledger": [...]} to audit provider evidence')
    args = parser.parse_args(argv)
    provider = ledger = None
    if args.evidence:
        try:
            raw = json.loads(args.evidence.read_text(encoding="utf-8"))
            provider, ledger = raw.get("provider"), raw.get("ledger")
        except (OSError, ValueError, AttributeError) as exc:
            print(f"evidence unreadable: {type(exc).__name__}", file=sys.stderr)
            return 2
    report = production_diagnostics.diagnose(provider_records=provider, ledger_records=ledger)
    if args.json:
        print(json.dumps(report, indent=1, default=str))
    else:
        print(f"read-only diagnostic at {report['at']}: {report['status'].upper()}")
        for part in ("watchdogs", "supply", "hooks", "gate", "delivery"):
            print(f"- {part}: {report[part]['status']}")
        for finding in report["watchdogs"].get("findings") or []:
            print(f"  watchdog {finding['severity'].upper()} {finding['key']}: {finding['value']} "
                  f"(threshold {finding['threshold']}) - {finding['evidence']}")
        for issue in report["hooks"].get("issues") or []:
            print(f"  hook {issue['module']}: {issue['issue']}")
        for row in report["delivery"].get("discrepancies") or []:
            print(f"  delivery {row['severity'].upper()} {row['kind']} {row['key']}: "
                  f"provider {row['provider_state'] or 'none'} / ledger {row['ledger_state'] or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
