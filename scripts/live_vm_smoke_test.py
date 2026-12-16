#!/usr/bin/env python3
"""Read-only v8.0 live-VM invariant smoke test. Exits non-zero if any critical invariant fails."""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

ET = ZoneInfo("America/New_York")
_JUNK_GREET_RE = re.compile(
    r"^\s*(?:hi|hello|hey|dear)\s+(?:image|sent|maharsh|khatri|unverified|associate|broker|realtor|agent|team|office|llc|inc)\b",
    re.I,
)


def _check_sms_batch(now: datetime) -> tuple[bool, dict[str, Any]]:
    from engine import carrier_lookup, sms_transport
    from engine.sms_gateway import SMSGateway, SMSGatewayConfig

    cfg = SMSGatewayConfig.from_env()
    gw = SMSGateway(cfg)
    t0 = time.monotonic()
    fresh, bumps = sms_transport._program_rows(now, gw, desk_limit=30)
    build_s = round(time.monotonic() - t0, 3)

    now_et = now.astimezone(ET)
    day_probe = False
    probe_now = now
    if not (9 <= now_et.hour < 20):
        day_probe = True
        probe_now = now_et.replace(hour=12, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        t1 = time.monotonic()
        fresh_day, _ = sms_transport._program_rows(probe_now, gw, desk_limit=30)
        build_day_s = round(time.monotonic() - t1, 3)
    else:
        fresh_day, build_day_s = fresh, build_s

    mobile_rows = 0
    for entry in fresh_day:
        row = entry[0]
        p = re.sub(r"\D", "", str(row.get("phone") or row.get("phone10") or ""))[-10:]
        if not p:
            continue
        kind = str(carrier_lookup.cached(p, probe_now, gw.config.state_dir) or "").strip().lower()
        if kind and kind not in carrier_lookup.MOBILE_TYPES and carrier_lookup.is_landline(kind):
            continue
        mobile_rows += 1

    hamilton_mobile = sum(
        1 for entry in fresh_day
        if "hamilton" in str((entry[0] or {}).get("street") or "").lower()
        or "290edd3f" in str((entry[0] or {}).get("deal_id") or "")
    )
    ok = (build_s <= 5.0) and (build_day_s <= 5.0) and (mobile_rows >= 1)
    return ok, {
        "ok": ok,
        "live_fresh_count": len(fresh),
        "live_bumps_count": len(bumps),
        "live_build_seconds": build_s,
        "daytime_probe_used": day_probe,
        "daytime_mobile_rows": mobile_rows,
        "daytime_hamilton_mobile": hamilton_mobile,
        "daytime_build_seconds": build_day_s,
    }


def _check_under_contract_stale_pitches(now: datetime) -> tuple[bool, dict[str, Any]]:
    from engine import buyer_shortlist, deal_ledger

    deals = deal_ledger.doc().get("deals") or {}
    uc_deals = {k: d for k, d in deals.items() if isinstance(d, dict) and (d.get("stage") == "UNDER_CONTRACT" or d.get("contract_executed"))}
    stale_blocking: dict[str, int] = {}
    for k, d in uc_deals.items():
        snap = copy.deepcopy(d)
        actions = snap.get("actions") or {}
        stale_n = 0
        for a in actions.values():
            if not isinstance(a, dict) or a.get("kind") not in {"pitch", "metro_pitch"}:
                continue
            if a.get("status") not in {"pending", "reserved"}:
                continue
            ts = buyer_shortlist._action_age_time(a, snap)
            if ts is not None and (now - ts).total_seconds() > 7200:
                stale_n += 1
        if stale_n > 0:
            stale_blocking[k] = stale_n
    ok = len(stale_blocking) == 0
    return ok, {"ok": ok, "uc_deals_checked": len(uc_deals), "stale_blocking": stale_blocking}


def _check_salvage_dry_run(now: datetime) -> tuple[bool, dict[str, Any]]:
    from engine import salvage

    t0 = time.monotonic()
    rows = salvage.scan(now, backfill=False)
    rep = salvage.send(rows, now, dry_run=True)
    elapsed_s = round(time.monotonic() - t0, 3)
    bad_greetings = [t.street for t in rows if t.text and _JUNK_GREET_RE.match(t.text)]
    ok = (elapsed_s <= 30.0) and not bad_greetings
    return ok, {
        "ok": ok,
        "threads": len(rows),
        "dry_sent": len(rep.get("sent") or []),
        "elapsed_seconds": elapsed_s,
        "bad_greetings": bad_greetings,
    }


def _check_ai_attribution() -> tuple[bool, dict[str, Any]]:
    import inspect
    from engine import ai_negotiator, ai_spend, reply_brain

    has_opus = "opus" in ai_spend.SOURCES
    rb_src = inspect.getsource(reply_brain.write)
    neg_src = inspect.getsource(ai_negotiator._fallback)
    propagates = ("return_source=True" in rb_src) and ("c.source = _src" in neg_src)
    ok = has_opus and propagates
    return ok, {"ok": ok, "opus_in_sources": has_opus, "reply_brain_propagates_src": propagates}


def _check_hamilton_canonical() -> tuple[bool, dict[str, Any]]:
    from engine import deal_ledger

    deals = deal_ledger.doc().get("deals") or {}
    hits = [
        d for d in deals.values()
        if isinstance(d, dict) and "2229 hamilton" in str(d.get("street") or "").lower()
    ]
    if not hits:
        sample = deal_ledger.apply_canonical_deal_facts({"street": "2229 Hamilton Ave", "state": "OH"})
        ok = (int(sample.get("buyer_price") or 0) == 103000) and (int(sample.get("beds") or 0) == 2)
        return ok, {"ok": ok, "source": "canonical_lock_spec", "buyer_price": sample.get("buyer_price"), "beds": sample.get("beds")}
    bad = []
    for d in hits:
        bp = int(float(d.get("buyer_price") or 0))
        beds = int(float(d.get("beds") or 0))
        if bp != 103000 or beds != 2:
            bad.append({"id": d.get("id"), "buyer_price": bp, "beds": beds})
    ok = len(bad) == 0
    return ok, {"ok": ok, "matched_deals": len(hits), "mismatches": bad,
                "buyer_price": hits[0].get("buyer_price"), "beds": hits[0].get("beds")}


def run_all(now: datetime | None = None) -> dict[str, Any]:
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    from core.config import load_dotenv
    load_dotenv()

    c1_ok, c1 = _check_sms_batch(now)
    c2_ok, c2 = _check_under_contract_stale_pitches(now)
    c3_ok, c3 = _check_salvage_dry_run(now)
    c4_ok, c4 = _check_ai_attribution()
    c5_ok, c5 = _check_hamilton_canonical()
    all_ok = c1_ok and c2_ok and c3_ok and c4_ok and c5_ok
    return {
        "ok": all_ok,
        "checked_at": now.isoformat(),
        "checks": {
            "sms_fresh_batch": c1,
            "uc_stale_pitches": c2,
            "salvage_dry_run": c3,
            "ai_attribution": c4,
            "hamilton_canonical": c5,
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--json", action="store_true", help="print compact JSON only")
    args = ap.parse_args(argv)
    rep = run_all()
    print(json.dumps(rep, indent=None if args.json else 2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
