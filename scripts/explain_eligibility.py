#!/usr/bin/env python3
"""v8.2.19: read-only explanation of why queued leads are not eligible for a cold send.

The sender's own ``national_autopilot.refusal()`` decides eligibility, and ``free_lead_sourcing.check_items()`` runs it against an
offline context (no Gmail read, no DNS query, no send). This script only groups the answers so an operator can see, for one queue
file, how many items pass, how many are held purely for listing freshness, and what every remaining refusal says.

It never writes, sends, verifies or fetches anything, and it never changes an item's state:

    python scripts/explain_eligibility.py --queue state/national_queue.json --track deals
    python scripts/explain_eligibility.py --queue state/national_queue.json --track deals --json

The queue file is read as-is: an object with an ``items`` list (the sender's shape) or a bare list. Anything else is refused rather
than guessed at. Without a queue file this script cannot name live leads -- the repository does not contain production state, so a
diagnosis of specific properties has to run where the queue lives.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Callable, Sequence

from engine import contact_evidence as ce

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FRESHNESS_REASON = "listing availability requires a fresh active record"
_TIME_HOLD = r"^(?:[A-Z]{2}|this state) recipients wait until \d"

# Buckets in the order they are tested. Each is a statement about the refusal text the sender itself wrote, not a second opinion
# about the lead: "permanent_other" and "hold_other" exist so an unrecognised reason is reported verbatim instead of being forced
# into a category it may not belong to.
_PATTERNS: tuple[tuple[str, str], ...] = (
    ("held", r"^held by the operator"),
    ("hand_only", r"^hand-only, the operator sends it"),
    ("suppressed", r"do-not-contact|already bounced|already written to|listing agent on an active deal"),
    ("unverified_address", r"^the address is not verified safe to e-mail"),
    ("state_block", r"^New Jersey cold sends are off|^copy: |blocked state for seller acquisition|statutory disclosure"),
    ("mailbox_full", r"^their mailbox is full"),
    ("unconfirmed_send", r"^an earlier send to them or about this house is unconfirmed"),
    ("metro_block", r"^cold metro|metro"),
)


def _fls():
    from engine import free_lead_sourcing as fls
    return fls


def classify(why: tuple[str, str] | None) -> str:
    """The bucket for one ``refusal()`` answer. ``eligible`` and ``eligible_soft_hold`` are the only two that mean "can send"."""
    if why is None:
        return "eligible"
    if _fls().eligible_refusal(why):
        return "eligible_soft_hold"
    kind, reason = why[0], str(why[1] or "")
    if kind == "hold" and reason == FRESHNESS_REASON:
        return "freshness_hold"
    if re.search(_TIME_HOLD, reason):
        return "eligible_soft_hold"
    for bucket, pattern in _PATTERNS:
        if re.search(pattern, reason):
            return bucket
    return "permanent_other" if kind == "permanent" else "hold_other"


def _when(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def load_contact_evidence(path: Path, *, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """address -> contact_evidence classification, from evidence the desk already holds. Nothing is fetched or verified here."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("contact evidence file must be an object of address -> evidence")
    when = now or datetime.now(timezone.utc)
    out: dict[str, dict[str, Any]] = {}
    for address, row in data.items():
        if not isinstance(row, dict):
            raise ValueError("each contact evidence entry must be an object")
        sources = [ce.EvidenceSource(kind=str(s.get("kind") or "other"), url=str(s.get("url") or ""),
                                     name=str(s.get("name") or ""), email=str(s.get("email") or ""),
                                     observed_at=_when(s.get("observed_at")), published_contact=bool(s.get("published_contact")))
                   for s in (row.get("sources") or []) if isinstance(s, dict)]
        v = row.get("verification") if isinstance(row.get("verification"), dict) else None
        verification = (ce.VerificationEvidence(verdict=str(v.get("verdict") or ""), provider=str(v.get("provider") or ""),
                                                checked_at=_when(v.get("checked_at")), raw=str(v.get("raw") or ""),
                                                mx_present=v.get("mx_present")) if v else None)
        c = row.get("correspondence") if isinstance(row.get("correspondence"), dict) else None
        correspondence = (ce.Correspondence(last_success_at=_when(c.get("last_success_at")), messages=int(c.get("messages") or 0),
                                            mailbox=str(c.get("mailbox") or "")) if c else None)
        out[str(address).strip().lower()] = ce.classify(address, sources=sources, verification=verification,
                                                        correspondence=correspondence, suppressed=bool(row.get("suppressed")),
                                                        now=when).as_dict()
    return out


def load_items(path: Path) -> list[dict[str, Any]]:
    """The queue's items, read-only. A file of any other shape raises ValueError instead of being interpreted."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        items = data.get("items")
        if not isinstance(items, list):
            raise ValueError("queue object has no items list")
        return [i for i in items if isinstance(i, dict)]
    if isinstance(data, list):
        return [i for i in data if isinstance(i, dict)]
    raise ValueError("queue file is neither an object with items nor a list")


def explain(items: list[dict[str, Any]], *, track: str = "deals",
            checker: Callable[[list[dict[str, Any]]], list[tuple[dict[str, Any], tuple[str, str] | None]]] | None = None,
            contacts: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Group the sender's own refusals for these items. Read-only: ``check_items(..., live=False)`` uses no mailbox and no DNS.
    ``checker`` exists for tests: it returns the same (item, refusal) pairs without touching the sender at all."""
    checked = (checker or (lambda its: _fls().check_items(its, track=track, live=False)))(items)
    buckets: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    blocked: list[dict[str, Any]] = []
    for item, why in checked:
        bucket = classify(why)
        buckets[bucket] += 1
        if bucket in ("eligible", "eligible_soft_hold"):
            continue
        reason = "" if why is None else str(why[1])
        reasons[reason] += 1
        if bucket != "freshness_hold":
            entry = {"id": item.get("id") or "", "street": item.get("street") or item.get("address") or "",
                     "state": item.get("state") or "", "bucket": bucket,
                     "kind": "" if why is None else why[0], "reason": reason}
            address = str(item.get("to") or "").strip().lower()
            if contacts and address in contacts:
                entry["contact_evidence"] = contacts[address]
            blocked.append(entry)
    return {"track": track, "total": len(checked), "buckets": dict(sorted(buckets.items())),
            "reasons": dict(sorted(reasons.items())), "non_freshness_ineligible": blocked,
            "eligible": buckets["eligible"] + buckets["eligible_soft_hold"]}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only: why each queued lead is or is not eligible for a cold send.")
    ap.add_argument("--queue", required=True, help="queue JSON file (read only)")
    ap.add_argument("--track", choices=("deals", "partners"), default="deals")
    ap.add_argument("--evidence", default="", help="optional JSON of address -> contact evidence (read only; no network)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    args = ap.parse_args(argv)
    try:
        items = load_items(Path(args.queue))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"cannot read queue {args.queue}: {exc}", file=sys.stderr)
        return 2
    contacts = None
    if args.evidence:
        try:
            contacts = load_contact_evidence(Path(args.evidence))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"cannot read contact evidence {args.evidence}: {exc}", file=sys.stderr)
            return 2
    report = explain(items, track=args.track, contacts=contacts)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    print(f"{report['total']} item(s) on {args.queue} ({args.track}); {report['eligible']} eligible")
    for bucket, count in report["buckets"].items():
        print(f"  {bucket}: {count}")
    if report["non_freshness_ineligible"]:
        print("\nnot eligible for a reason other than listing freshness:")
        for row in report["non_freshness_ineligible"]:
            evidence = row.get("contact_evidence") or {}
            extra = f" | contact: {evidence.get('category')} ({evidence.get('mailbox_deliverability')})" if evidence else ""
            print(f"  {row['id'] or row['street']} [{row['bucket']}] {row['reason']}{extra}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
