#!/usr/bin/env python3
"""Add, check and audit the send-time state gate (config/state_profiles.yaml `send_gate:`; engine/send_state_gate.py).

    python scripts/state_gate.py --list                         every state with an entry: status, attorney, reviewed, basis
    python scripts/state_gate.py --check MO [--zip 63101]       what the sender will do with an e-mail to that state, for both kinds
    python scripts/state_gate.py --queues                       every state in the two queue files, what the gate says, and how many items it blocks
    python scripts/state_gate.py --add MO --status allowed --basis "..." --source "<statute or page>" [--source ...]
                                 [--attorney cleared] [--reviewed 2026-11-27] [--deny-zip 631 --deny-city "St. Louis"] [--replace] [--dry-run]

A state may be mailed only with a complete entry (status, reviewed date, basis, at least one source): `--add` refuses anything less, validates the YAML
after writing and puts the file back unchanged if the result does not load. Every other state is refused by the sender. It sends nothing and reads no mail.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from engine import send_state_gate as sg  # noqa: E402


def cmd_list(rules: sg.Rules) -> int:
    print(f"rules: {rules.source}; readable={rules.readable}")
    print(f"{'state':<6}{'status':<14}{'attorney':<10}{'reviewed':<12}basis")
    for code, e in sorted(rules.entries.items()):
        eff = "blocked" if code in rules.blocked else e.status
        deny = (f" | deny zip {','.join(e.deny_zip_prefixes)}" if e.deny_zip_prefixes else "") + (f" | deny city {','.join(e.deny_cities)}" if e.deny_cities else "")
        print(f"{code:<6}{eff:<14}{e.attorney:<10}{e.reviewed:<12}{e.basis[:90]}{deny}" + ("   [INCOMPLETE: " + "; ".join(e.problems()) + "]" if e.problems() else ""))
    print("always refused:", ", ".join(sorted(rules.blocked)), "| a state with no entry is refused")
    need = {c: d.sentence for c, d in rules.required.items()}
    if need:
        print("required sentence:", "; ".join(f"{c}: {t}" for c, t in need.items()))
    return 0


def cmd_check(rules: sg.Rules, state: str, zip_: str, city: str) -> int:
    for kind in (sg.LISTING_INQUIRY, sg.BUYER_MARKETING):
        body = "\n".join(sg.disclosure_lines(state, rules)) if state.upper() in rules.required else ""
        why = sg.blocked_reason(state, kind, body, rules, zip=zip_, city=city)
        print(f"{state.upper()} {kind:<17} -> {'ALLOWED' + (' (with its required disclosure lines)' if body else '') if why is None else 'REFUSED: ' + why}")
    return 0


def cmd_queues(rules: sg.Rules) -> int:
    import national_autopilot as na
    rows: dict[str, Counter] = {}
    for label, items in (("deal", na.load_queue()), ("partner", na.load_partner_queue())):
        for it in items:
            st = sg.norm_state(it.get("state")) or "(none)"
            kind = sg.kind_of(it)
            body = na.clean_footer(str(it.get("body") or ""))
            why = sg.blocked_reason(it.get("state"), kind, body, rules, zip=str(it.get("zip") or ""), city=str(it.get("city") or ""))
            c = rows.setdefault(st, Counter())
            c[f"{label}_total"] += 1
            if it.get("held"):
                c[f"{label}_held"] += 1
            if why:
                c["gate_refused"] += 1
                if "no entry" in why:
                    c["NO_ENTRY"] += 1
    print(f"{'state':<8}{'gate':<26}{'deals':>6}{'partners':>9}{'held':>6}{'gate-refused':>14}")
    for st, c in sorted(rows.items()):
        e = rules.entries.get(st)
        verdict = "blocked" if st in rules.blocked else (e.status if e else ("n/a (not a state)" if st in ("(none)", "US") else "NO ENTRY: refused"))
        print(f"{st:<8}{verdict:<26}{c['deal_total']:>6}{c['partner_total']:>9}{c['deal_held'] + c['partner_held']:>6}{c['gate_refused']:>14}")
    missing = sorted(st for st, c in rows.items() if c["NO_ENTRY"])
    if missing:
        print("\nadd these states (or hold / remove their items) before they can send: " + ", ".join(missing))
    return 0


def cmd_add(rules: sg.Rules, a: argparse.Namespace) -> int:
    entry = sg.StateEntry(status=a.status, reviewed=a.reviewed or date.today().isoformat(), basis=(a.basis or "").strip(), sources=tuple(a.source or ()), attorney=a.attorney,
                          deny_zip_prefixes=tuple(a.deny_zip or ()), deny_cities=tuple(c.lower() for c in (a.deny_city or ())))
    disclosure = None
    if a.disclosure_sentence or a.legal_name:
        if not (a.disclosure_sentence and a.legal_name):
            print("a disclosure needs both --disclosure-sentence and --legal-name")
            return 2
        disclosure = sg.Disclosure(a.disclosure_sentence.strip(), a.legal_name.strip(), (sg.LISTING_INQUIRY, sg.BUYER_MARKETING), a.citation or "")
    if a.dry_run:
        bad = entry.problems()
        print(("would refuse: " + "; ".join(bad)) if bad else "would add:\n" + sg.render_entry(sg.norm_state(a.add), entry, disclosure))
        return 1 if bad else 0
    try:
        print(sg.write_entry(a.add, entry, replace=a.replace, disclosure=disclosure))
    except ValueError as exc:
        print(f"not added: {exc}")
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--check", metavar="STATE")
    ap.add_argument("--queues", action="store_true")
    ap.add_argument("--add", metavar="STATE")
    ap.add_argument("--status", choices=sg.STATUSES, default="allowed")
    ap.add_argument("--basis")
    ap.add_argument("--source", action="append")
    ap.add_argument("--attorney", choices=("pending", "cleared"), default="pending")
    ap.add_argument("--reviewed")
    ap.add_argument("--deny-zip", action="append")
    ap.add_argument("--deny-city", action="append")
    ap.add_argument("--disclosure-sentence")
    ap.add_argument("--legal-name")
    ap.add_argument("--citation")
    ap.add_argument("--replace", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--zip", default="")
    ap.add_argument("--city", default="")
    a = ap.parse_args(argv)
    rules = sg.load_rules()
    if a.add:
        return cmd_add(rules, a)
    if a.check:
        return cmd_check(rules, a.check, a.zip, a.city)
    if a.queues:
        return cmd_queues(rules)
    return cmd_list(rules)


if __name__ == "__main__":
    raise SystemExit(main())
