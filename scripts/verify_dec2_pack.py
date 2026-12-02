"""Verify every e-mail in data/dec2_seed_pack.md and write data/dec2_verified_ready.json."""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine import email_verifier as ev  # noqa: E402

PACK = ROOT / "data" / "dec2_seed_pack.md"
OUT = ROOT / "data" / "dec2_verified_ready.json"
SIGNED_ONLY = ("the kind home buyer", "benbuysindyhouses", "investwithben")
EMAIL_RE = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")


def parse_tables(text: str) -> list[list[dict]]:
    tables, cur, header = [], None, None
    for line in text.splitlines():
        if not line.startswith("|"):
            cur = header = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if header is None:
            header, cur = cells, []
            tables.append(cur)
        elif set("".join(cells)) <= set("-: "):
            continue
        else:
            cur.append(dict(zip(header, cells)))
    return tables


def emails_in(cell: str) -> list[str]:
    return [e.lower() for e in EMAIL_RE.findall(cell or "")]


def main() -> int:
    t1, t2, t3 = parse_tables(PACK.read_text())[:3]
    unique = {e for rows, col in ((t1, "Agent_Verified_Email"), (t2, "Verified_Email"), (t3, "Email"))
              for r in rows for e in emails_in(r.get(col, ""))}
    results: dict[str, dict] = {}
    for i, e in enumerate(sorted(unique)):
        res = ev.verify(e)
        results[e] = res
        if not res["cached"]:
            time.sleep(0.25)
        print(f"[{i+1}/{len(unique)}] {e} -> {res['verdict']} ({res['provider']})", file=sys.stderr)

    def verdict(cell: str) -> tuple[str, list[dict]]:
        es = emails_in(cell)
        if not es:
            return ev.CATCH_ALL, []  # UNVERIFIED / missing -> SMS only
        vs = [results[e] for e in es]
        for v in (ev.SAFE, ev.CATCH_ALL, ev.INVALID, ev.FAIL_CLOSED):
            if any(x["verdict"] == v for x in vs):
                return v, vs
        return ev.FAIL_CLOSED, vs

    out = {k: [] for k in ("safe_listings", "sms_only_listings", "invalid_listings", "safe_buyers",
                           "sms_only_buyers", "invalid_buyers", "title_rails")}
    for r in t1:
        v, det = verdict(r["Agent_Verified_Email"])
        state = r["Market"].split(",")[-1].strip()
        flag = {"OH": "OH_ORC_5301_95_12PT_PRECONTRACT", "IN": "IN_IC_32_21_16_5_VERBATIM_LEAD"}.get(state)
        row = {**r, "compliance_flag": flag, "email_verdict": v, "email_checks": det}
        bucket = {ev.SAFE: "safe_listings", ev.INVALID: "invalid_listings"}.get(v, "sms_only_listings")
        out[bucket].append(row)
    for r in t2:
        v, det = verdict(r["Verified_Email"])
        name = r["Contact_or_Company"].lower()
        signed = any(s in name for s in SIGNED_ONLY)
        row = {**r, "email_verdict": v, "email_checks": det,
               "outreach_class": "SIGNED_DEALS_ONLY" if signed else "STANDARD"}
        bucket = {ev.SAFE: "safe_buyers", ev.INVALID: "invalid_buyers"}.get(v, "sms_only_buyers")
        out[bucket].append(row)
    for r in t3:
        v, det = verdict(r["Email"])
        out["title_rails"].append({**r, "email_verdict": v, "email_checks": det})

    out["meta"] = {"unique_emails": len(unique), "fail_closed": sum(x["verdict"] == ev.FAIL_CLOSED for x in results.values())}
    OUT.write_text(json.dumps(out, indent=2))
    OUT.chmod(0o600)
    for k in list(out)[:6]:
        print(f"{k}: {len(out[k])}")
    print(out["meta"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
