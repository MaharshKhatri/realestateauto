"""Record reviewed marketing authority or offer funding evidence for one deal.

This is the supported acquisition path for the fields `engine.deal_controls` reads. Nothing else
writes them: a deal without a current, validated record stays held, and this command refuses
partial, unsourced or stale evidence instead of filling a gate with optimistic defaults.

    python scripts/record_deal_evidence.py --id <deal-key> --kind marketing --evidence review.json --reviewer "Name"
    python scripts/record_deal_evidence.py --street "5 Example St" --state OH --kind offer --evidence funding.json --reviewer "Name"
    python scripts/record_deal_evidence.py ... --dry-run

The evidence file is JSON. `marketing` needs the seven flags, four https sources, a named reviewer,
a future cancel_before, buyer_costs_including_resale and assignment_costs. `offer` needs assignment
authority, cash source, deposit terms when a deposit is required, and at least one funded buyer
commitment with proof-of-funds source and message id. Expiries are stamped by the recorder, never
taken from the caller. Exit 0 on success, 2 on invalid evidence, 3 when the deal is not found.

Legacy records without these fields stay held until an operator records evidence here. That is
intentional: the recorder is the update mechanism, and re-recording replaces the prior review.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine import deal_controls, deal_ledger, desk_state  # noqa: E402


def _load_evidence(path: str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the evidence file must contain one JSON object")
    return data


def _find(deals: dict, *, deal_id: str | None, street: str | None, state: str | None):
    if deal_id:
        return deals.get(deal_id)
    if not street or not state:
        raise ValueError("give --id, or both --street and --state")
    return deals.get(deal_ledger.identifier(street, state))


def record(*, deal_id=None, street=None, state=None, kind="marketing", evidence=None, reviewer="", dry_run=False,
           now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    if not str(reviewer or "").strip():
        raise ValueError("a named --reviewer is required for every evidence record")
    deals = deal_ledger.doc().get("deals") or {}
    deal = _find(deals, deal_id=deal_id, street=street, state=state)
    if not isinstance(deal, dict):
        raise LookupError("deal not found")
    if kind == "marketing":
        review = deal_controls.record_marketing_review(deal, evidence, now=now)
        fields = {"marketing_review": review, "marketing_evidence_reviewer": str(reviewer).strip(),
                  "marketing_evidence_recorded_at": now.isoformat(),
                  # The review's executed_contract flag and source URL are validated above; mirror the
                  # assertion onto the deal so the gate's contract check has a trusted acquisition path.
                  "contract_executed": True}
    elif kind == "offer":
        fields = deal_controls.record_offer_evidence(deal, evidence, now=now)
        fields["offer_evidence_reviewer"] = str(reviewer).strip()
        fields["offer_evidence_recorded_at"] = now.isoformat()
    else:
        raise ValueError("--kind must be marketing or offer")
    if not dry_run:
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            current = (doc.get("deals") or {}).get(deal.get("id"))
            if not isinstance(current, dict):
                raise LookupError("deal disappeared before the write")
            if kind == "marketing":
                current["marketing_review"] = fields.pop("marketing_review")
            else:
                buyers = fields.pop("buyers")
                existing = current.get("buyers") if isinstance(current.get("buyers"), dict) else {}
                existing.update(buyers)
                current["buyers"] = existing
            current.update(fields)
    recorded = set(fields) | ({"marketing_review"} if kind == "marketing" else {"buyers"})
    return {"ok": True, "dry_run": bool(dry_run), "deal_id": deal.get("id"), "kind": kind,
            "fields": sorted(recorded)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Record validated deal evidence for the fail-closed gates.")
    parser.add_argument("--id", dest="deal_id")
    parser.add_argument("--street")
    parser.add_argument("--state")
    parser.add_argument("--kind", choices=("marketing", "offer"), default="marketing")
    parser.add_argument("--evidence", required=True, help="path to one JSON evidence object")
    parser.add_argument("--reviewer", required=True, help="name of the person who checked the evidence")
    parser.add_argument("--dry-run", action="store_true", help="validate only; write nothing")
    args = parser.parse_args(argv)
    try:
        result = record(deal_id=args.deal_id, street=args.street, state=args.state, kind=args.kind,
                        evidence=_load_evidence(args.evidence), reviewer=args.reviewer, dry_run=args.dry_run)
    except LookupError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 3
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
