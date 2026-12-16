#!/usr/bin/env python3
"""Preview or apply the v8.0 deal repairs. No outreach, deletes or stage promotions."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import buyer_shortlist, deal_ledger, desk_state

HAMILTON = "290edd3f33d8cd53"
DUPLICATE = "085ce37b670d390a"


def _retire(key, deal):
    street = str(deal.get("street") or "").strip()
    if key == DUPLICATE:
        return re.match(r"(?i)^open title:\s*2229 Hamilton Ave(?:nue)?\b", street)
    # A later listing or our own signed contract must survive a re-run.
    return (re.match(r"(?i)^1043 Seymour Ave(?:nue)?\b", street)
            and str(deal.get("state") or "OH").upper() == "OH"
            and not deal_ledger.contracted(deal)
            and re.search(r"(?i)\bit is currently in contract\b", str(deal.get("last_said") or "")))


def repair(doc, now):
    changes = {}
    for key, deal in doc["deals"].items():
        if not isinstance(deal, dict) or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            continue
        row = {}
        if _retire(key, deal):
            deal.update(stage="DEAD", priority=9, status="DEAD")
            row["stage"] = "DEAD"
        else:
            if key == HAMILTON:
                spec = deal_ledger.canonical_lock_spec(deal.get("street"), deal.get("state"))
                if not spec:
                    raise ValueError("Hamilton key does not match canonical address")
                for field in ("beds", "buyer_price"):
                    if deal.get(field) != spec[field]:
                        row[field] = deal[field] = spec[field]
            if key == HAMILTON or deal_ledger.active_pitch_deal(deal):
                n = buyer_shortlist._reap_stale_pitches(deal, now, persist=False)
                if n:
                    row["expired"] = n
        if row:
            changes[key] = row
    return changes


def cleanup(*, apply=False, now=None):
    now = now or datetime.now(timezone.utc)
    path = deal_ledger.path()
    if not apply:
        return repair(deal_ledger.doc(), now)
    with desk_state.lock(path.with_name("." + path.name + ".lock")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        changes = repair(doc, now)
        if changes:
            desk_state.atomic(path, json.dumps(doc, ensure_ascii=False, indent=1, allow_nan=False) + "\n")
        return changes


def main(argv=None):
    from core.config import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    print(json.dumps({"apply": args.apply, "changes": cleanup(apply=args.apply)}, indent=2))


if __name__ == "__main__":
    main()
