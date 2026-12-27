"""Independent local evidence checks for gates 4 and 12. Reports counts, never endpoints."""

import argparse
import json
from collections import Counter
from contextlib import closing
from pathlib import Path

from .legacy import reconcile, restrictions
from .store import open_store


def populations(report):
    rows = report["rows"]
    counts = Counter(row["state"] for row in rows)
    complete = all(r["disposition"] and not r["retry_permitted"] for r in rows)
    unique = len({r["outbound_ref"] for r in rows})
    return {
        "outbound": dict(counts),
        "unique": unique,
        "dispositions": sum(bool(r["disposition"]) for r in rows),
        "in_1207": sum(counts[s] for s in ("sent", "failed", "reserved")),
        "additional_unknown": counts["unknown"],
        "pass": complete
        and unique == len(rows)
        and counts == {"sent": 900, "failed": 305, "reserved": 2, "unknown": 12},
    }


def coverage(db, records):
    expected = set(records)
    observed = {
        tuple(r)
        for r in db.execute("SELECT kind,target,reason,source,expires FROM restriction")
    }
    emails = {
        r[1]
        for r in expected
        if r[0] == "email" and r[3].startswith("register/") and r[4] is None
    }
    return {
        "source_rows": len(expected),
        "missing": len(expected - observed),
        "register_email_identities": len(emails),
        "pass": len(emails) >= 17 and expected <= observed,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ["snapshot", "registers", "review"]:
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    sms = args.snapshot / "sms_compliance.db"
    sources = {
        "sms": sms,
        "commercial": args.snapshot / "wholesaling.db",
        "state": args.registers / "national_send_state.json",
        "dnc": args.registers / "do_not_contact.json",
        "highwater": args.registers / "highwater.json",
        "register": args.registers / "restrictions.jsonl",
    }
    result = {
        "missing": [
            k for k, p in (sources | {"review": args.review}).items() if not p.is_file()
        ]
    }
    if not result["missing"]:
        with closing(open_store(args.review)) as db:
            result["suppressions"] = coverage(db, restrictions(**sources))
        result["legacy"] = populations(reconcile(sms))
    result["passed"] = (
        not result["missing"]
        and result["legacy"]["pass"]
        and result["suppressions"]["pass"]
    )
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
