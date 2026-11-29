#!/usr/bin/env python3
"""Read-only live re-check of HELD Michigan sniper items that were staged "offline only".

The sniper marks `sniper.verified_live` true only for the first `verify_top` openers of a pull (those got the full pre-send gate with live
DNS); the rest were staged with the cheap, offline gate. This tool asks Realtor.com (through `engine.homeharvest_provider`, the same
throttled, 403-honoring wrapper the harvest uses) whether each of those listings is still genuinely for sale, and re-runs the sender's own
`refusal()` with live DNS / brokerage / REO checks. It changes NOTHING in the queue: no hold, no release, no field. The verdicts go to a
sidecar file (data/sniper/live_verify_<day>.json, chmod 600) and a table; releasing anything stays a separate, human decision.

Rules it keeps:
  * robots.txt is read first and the run stops when the search endpoint is not allowed or robots.txt cannot be read (fail closed);
  * one request per item, 2 s provider throttle plus 3-6 s of jitter, a hard time limit; the first refusal (403 / auth) stops the run and the
    remaining items are reported NOT_CHECKED (the provider's own pause is recorded in that process; nothing is retried around it);
  * a listing is LIVE only when a row for that exact street came back as plainly for sale (not pending / contingent / coming soon) with no
    bank-owned / short-sale evidence, AND the sender's gate (live MX, current-brokerage e-mail, REO, state gate, duplicates) passes;
    no row, a different house, or any error is "can't tell", never LIVE;
  * exclusions (agents or streets the operator keeps out of automated outreach) come from a git-ignored file, never from this code.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import national_autopilot as na  # noqa: E402
import bom_price_drop_sniper as bom  # noqa: E402

OUT_DIR = ROOT / "data" / "sniper"
EXCLUDE_PATH = OUT_DIR / "verify_exclusions.json"          # git-ignored data: {"streets": ["<street key>"...], "agents": ["<e-mail or @domain>"...]}
KILL_STATES = {"demo_kill", "dead_retail", "no_deal", "under_contract", "off_market"}
NOT_FOR_SALE = {"pending", "contingent", "coming_soon", "sold", "off_market", "withdrawn", "canceled", "cancelled"}
BAD_MLS = bom.BAD_MLS                                   # one definition of "the MLS status is not plainly active", shared with the sniper's clean release
JITTER = (3.0, 6.0)
DEFAULT_MINUTES = 25


# -- selection ----------------------------------------------------------------------------------------------------------------------------
def load_exclusions(path: Path | None = None) -> dict[str, list[str]]:
    data = na.read_json(path or EXCLUDE_PATH, {}) or {}
    return {"streets": [str(s).lower() for s in data.get("streets") or []], "agents": [str(a).lower() for a in data.get("agents") or []]}


def excluded(item: dict[str, Any], ex: dict[str, list[str]]) -> str | None:
    key = str(item.get("street_key") or na.normalize_street(item.get("street")) or "").lower()
    to = str(item.get("to") or "").lower()
    if key and any(s and s in key for s in ex["streets"]):
        return "street on the operator's exclusion list"
    if to and any(a and (to == a or (a.startswith("@") and to.endswith(a))) for a in ex["agents"]):
        return "agent on the operator's exclusion list"
    return None


def select(queue: list[dict[str, Any]], held: set[str], ids: set[str] | None = None) -> list[dict[str, Any]]:
    """Michigan listing-sniper items that are HELD, still queued and were never live-checked; operator-marked and hand-only items are left alone.
    With `ids`, exactly those queue items instead (held or not, live-checked before or not), under the same operator-mark / hand-only / queued rules."""
    out = []
    for it in queue:
        s = it.get("sniper") or {}
        if ids is not None:
            if it.get("id") not in ids:
                continue
        elif str(it.get("state") or "").upper() != "MI" or it.get("source") != "listing_sniper" or s.get("verified_live") is True:
            continue
        if str(it.get("status") or "queued") != "queued" or (ids is None and it.get("id") not in held) or it.get("hand_only") or it.get("operator_state"):
            continue
        out.append(it)
    return out


# -- the live look ------------------------------------------------------------------------------------------------------------------------
def find_row(rows: list[dict[str, Any]], item: dict[str, Any]) -> dict[str, Any] | None:
    key = item.get("street_key") or na.normalize_street(item.get("street"))
    hits = [r for r in rows if key and na.normalize_street(r.get("address")) == key]
    return hits[0] if hits else None


def status_of(row: dict[str, Any]) -> str:
    st = str(row.get("status") or "").lower().replace(" ", "_")
    ms = str(row.get("mls_status") or "").lower().replace(" ", "_")
    for s in (st, ms):
        if s in NOT_FOR_SALE:
            return s
    flags = (row.get("raw") or {}).get("flags") or {}
    if flags.get("is_pending"):
        return "pending"
    if flags.get("is_contingent"):
        return "contingent"
    return st or ms or "unknown"


def mls_problem(row: dict[str, Any]) -> str | None:
    """The MLS's own status wording ("Active Under Contract", "Contingent", "Kick Out", "Hold" ...) when it says the house is not plainly available; None for "Active", "Price Change", no wording."""
    ms = str(row.get("mls_status") or "").strip()
    return ms if ms and BAD_MLS.search(ms) else None


def reo_evidence(row: dict[str, Any]) -> list[str]:
    from engine import presend_gate as pg
    try:
        return list(pg.reo_reasons(row.get("raw") or {}))
    except Exception:  # noqa: BLE001 - an unreadable payload is "can't tell", handled by the caller as no evidence + the stored REO verdict in the gate
        return []


def judge(item: dict[str, Any], rows: list[dict[str, Any]], ctx: Any, noon: datetime) -> dict[str, Any]:
    """One verdict from the live rows plus the sender's own gate. LIVE only when everything is plainly fine."""
    base = {"id": item["id"], "address": item.get("address"), "zip": item.get("zip"), "to": item.get("to"), "queued_ask": item.get("ask")}
    row = find_row(rows, item)
    if row is None:
        return {**base, "verdict": "NOT_FOUND", "why": "no live for-sale row for this exact street (sold, off the market, relisted under another address, or not indexed)"}
    st = status_of(row)
    live_ask, dom = row.get("list_price"), row.get("days_on_market")
    agent = bom.agent_of(row)
    out = {**base, "live_status": st, "live_ask": live_ask, "dom": dom, "live_agent_email": agent["email"], "live_office": agent["office"],
           "property_type": row.get("property_type"), "listing_url": row.get("url"), "mls_status": row.get("mls_status"), "price_reduced": row.get("price_reduced")}
    if st in NOT_FOR_SALE:
        return {**out, "verdict": "NOT_FOR_SALE", "why": f"live status is {st}"}
    if st not in ("for_sale", "active", "unknown"):
        return {**out, "verdict": "NOT_FOR_SALE", "why": f"live status is {st}"}
    bad = mls_problem(row)
    if bad:
        return {**out, "verdict": "NOT_FOR_SALE", "why": f"the MLS status reads \"{bad}\""}
    reo = reo_evidence(row)
    if reo:
        return {**out, "verdict": "REO", "why": "; ".join(reo)[:160]}
    if live_ask and item.get("ask") and abs(float(live_ask) - float(item["ask"])) > 0.02 * float(item["ask"]):
        out["price_changed"] = f"{int(item['ask'])} -> {int(live_ask)}"
    if agent["email"] and item.get("to") and agent["email"] != str(item["to"]).lower():
        out["agent_changed"] = True
    why = na.refusal({**item, "held": False}, ctx, noon)          # every item here is held on purpose; the question is whether the GATE would pass it, so the hold flag is cleared on a copy only
    if why:
        return {**out, "verdict": "GATE_REFUSED", "why": f"{why[0]}: {str(why[1])[:150]}"}
    if st == "unknown":
        return {**out, "verdict": "UNCLEAR", "why": "the row carries no usable status"}
    return {**out, "verdict": "LIVE", "why": "for sale now, no REO evidence, sender gate passes (live MX, brokerage, duplicates)"}


def candidate(item: dict[str, Any]) -> bool:
    """A deal worth cherry-picking: the underwriter VERIFIED its ARV (6+ comps, ARV <= 2.5x the ask) and the record is not killed (retail, no deal, pending, off the market)."""
    return bool(item.get("arv") and item.get("arv_verified") and item.get("record_state") not in KILL_STATES)


def rank_key(item: dict[str, Any], res: dict[str, Any]) -> tuple:
    """Candidates first (verified ARV, not killed), then the ones whose opening is not under half the ask, then the smallest shortfall of buyer max to ask."""
    gap = (item.get("buyer_max") or 0) - (res.get("live_ask") or item.get("ask") or 0)
    return (0 if candidate(item) else 1, 1 if item.get("lowball_guard") else 0, -gap)


# -- the run ------------------------------------------------------------------------------------------------------------------------------
def run(items: list[dict[str, Any]], fetch: Callable[[str], list[dict[str, Any]]], ctx: Any, noon: datetime, *, deadline: datetime,
        sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] = print) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    stop: str | None = None
    for n, it in enumerate(items, 1):
        base = {"id": it["id"], "address": it.get("address"), "zip": it.get("zip"), "to": it.get("to"), "queued_ask": it.get("ask")}
        if stop:
            results.append({**base, "verdict": "NOT_CHECKED", "why": stop})
            continue
        if datetime.now(timezone.utc) > deadline:
            stop = "time limit reached before this item"
            results.append({**base, "verdict": "NOT_CHECKED", "why": stop})
            continue
        loc = f"{it.get('street')}, {it.get('city')}, {it.get('state')} {it.get('zip')}"
        try:
            rows = fetch(loc)
        except Exception as exc:                                # noqa: BLE001 - one failure never becomes LIVE; a refusal stops every later request
            kind = type(exc).__name__
            results.append({**base, "verdict": "ERROR", "why": kind})
            if kind == "ProviderBlocked":
                stop = "the listing provider refused a request (403); nothing more was asked"
                say(f"[{n}/{len(items)}] REFUSED by the provider: stopping, no retry")
            continue
        res = judge(it, rows, ctx, noon)
        results.append(res)
        say(f"[{n}/{len(items)}] {res['verdict']:<12} {str(it.get('address'))[:34]:<34} {str(res.get('why'))[:70]}")
        sleep(random.uniform(*JITTER))
    return results


def write_sidecar(results: list[dict[str, Any]], day: str, out_dir: Path | None = None, stamp: str | None = None) -> Path:
    """One file per RUN (live_verify_<day>_<HHMMSS>.json): a second run the same day never overwrites the first (2026-11-29 a one-item check replaced a 32-item result)."""
    d = out_dir or OUT_DIR
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"live_verify_{day}_{stamp or datetime.now(timezone.utc).strftime('%H%M%S')}.json"
    na.atomic_write_json(path, {"day": day, "results": results})
    os.chmod(path, 0o600)
    return path


def table(results: list[dict[str, Any]], by_id: dict[str, dict[str, Any]], top: int) -> str:
    """The top live deals. Only candidates (a verified ARV, not killed) are ranked; the count of live-but-unpriced / killed ones is stated under the table, never mixed in."""
    live = [r for r in results if r["verdict"] == "LIVE" and candidate(by_id[r["id"]])]
    live.sort(key=lambda r: rank_key(by_id[r["id"]], r))
    other = sum(1 for r in results if r["verdict"] == "LIVE") - len(live)
    lines = [f"{'#':>2} {'ID':<46} {'ADDRESS':<24} {'ZIP':<5} {'ASK':>8} {'ARV':>8} {'ARV-ASK':>8} {'MAX-ASK':>8} {'DOM':>4} {'LBG':<3} {'LOWT':<4} AGENT E-MAIL"]
    for n, r in enumerate(live[:top], 1):
        it = by_id[r["id"]]
        ask, arv, bmax = r.get("live_ask") or it.get("ask") or 0, it.get("arv") or 0, it.get("buyer_max") or 0
        lines.append(f"{n:>2} {r['id']:<46} {str(it.get('street'))[:24]:<24} {str(r.get('zip') or ''):<5} {int(ask):>8} {int(arv):>8} {int(arv - ask):>8} "
                     f"{int(bmax - ask):>8} {str(r.get('dom') if r.get('dom') is not None else ''):>4} {'yes' if it.get('lowball_guard') else 'no':<3} {'yes' if it.get('low_tier_caution') else 'no':<4} {r.get('live_agent_email') or it.get('to')}"
                     + (f"  [price {r['price_changed']}]" if r.get("price_changed") else "") + ("  [agent changed]" if r.get("agent_changed") else ""))
    lines.append(f"({len(live)} live candidates with a verified ARV; {other} more are live but unpriced, marked retail / no-deal, or have an unverified ARV, so they are not ranked)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--plan", action="store_true", help="list the items that would be checked; no network at all")
    ap.add_argument("--run", action="store_true", help="the live check (robots.txt first)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--minutes", type=float, default=DEFAULT_MINUTES)
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--ids", metavar="FILE", help="a JSON list of queue item ids to check instead of the never-live-checked set (held or not; same operator-mark rules)")
    ap.add_argument("--exclusions", metavar="FILE", help="default data/sniper/verify_exclusions.json")
    a = ap.parse_args(argv)
    queue = na.load_queue()
    held = {it["id"] for it in queue if it.get("held")}          # load_queue marks held items from the hold list, one item per recipient and street
    ex = load_exclusions(Path(a.exclusions) if a.exclusions else None)
    only = set(json.loads(Path(a.ids).read_text(encoding="utf-8"))) if a.ids else None
    items = select(queue, held, only)
    skipped = [(it, excluded(it, ex)) for it in items]
    kept = [it for it, why in skipped if not why]
    what = "named queue items" if only is not None else "held Michigan sniper items were never live-checked"
    print(f"{len(items)} {what}; {len(items) - len(kept)} excluded by the operator's list; {len(kept)} to check")
    for it, why in skipped:
        if why:
            print(f"  excluded: {it['id']}  ({why})")
    if a.limit:
        kept = kept[: a.limit]
    if a.plan or not a.run:
        for n, it in enumerate(kept, 1):
            print(f"{n:>3} {it['id']:<46} ask {it.get('ask')}  to {it.get('to')}")
        return 0
    try:
        if not bom.robots_allows(bom.fetch_robots()):
            print(f"robots.txt does not allow {bom.SEARCH_PATH} for us (or could not be read): nothing was requested")
            return 3
        fetch = bom.live_fetch()
    except Exception as exc:                                    # noqa: BLE001
        print(f"cannot check: {type(exc).__name__}: {str(exc)[:120]}")
        return 3
    st = na.load_state()
    try:
        sent = na.merge_sent(na.sent_index_for(acct, na.now_et()) for acct in na.load_accounts())
    except Exception as exc:                                    # noqa: BLE001 - without Sent the duplicate check is blind: verify nothing
        print(f"Gmail Sent unreadable ({type(exc).__name__}): nothing checked")
        return 3
    ctx = na.Context.build(st, sent, check_dns=True)
    now = datetime.now(timezone.utc)
    noon = now.astimezone(na.ET).replace(hour=14, minute=0, second=0, microsecond=0)
    results = run(kept, fetch, ctx, noon, deadline=now + timedelta(minutes=a.minutes))
    day = now.astimezone(na.ET).strftime("%Y%m%d")
    path = write_sidecar(results, day)
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print("\nverdicts:", json.dumps(counts, sort_keys=True))
    print(table(results, {it["id"]: it for it in kept}, a.top))
    print(f"\nsidecar: {path} (nothing in the queue or the hold list was changed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
