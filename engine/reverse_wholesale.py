"""v7.1 reverse wholesaling, part 3: start from the buyer's locked buy box, then find the house.

    demand          every LOCKED buy box (engine/buy_box.locked: stated or confirmed by the buyer or the operator within 60 days, with a
                    place, a price and a product) grouped by metro and state: buyers, the ZIPs they named, their price band, products,
                    tiers (engine/buyer_relationships).
    markets         a metro where 2+ buyers hold a locked box, in a state with 2026 deed costs on file (config/pilot_policy.yaml
                    `closing:`) and not one the policy already covers, becomes a refill market (tier 2, the buyers' own ZIPs, top 12).
                    engine/free_lead_sourcing.policy() merges them like EXPANDED_MARKETS; the sender's state gate still decides every
                    e-mail (a blocked or inquiry-only state is skipped by the refill's _market_gated before any pull).
    priority ZIPs   the ZIPs named in locked boxes are pulled first in every market (free_lead_sourcing._zip_order) and a candidate that
                    fits a locked box ranks higher (engine/close_probability "locked_buyer" component).
    match           match(record) -> the buyers whose locked box fits a deal or queue item: state, place (ZIP or city), price (their stated
                    max, or their % of ARV less rehab when we have an ARV), product, beds, tenants, rehab level, exclusions.
    offer trigger   offer_trigger(deal) -> {"lined_up", "buyers", "buyer_price", "offer_cap", "fee"}: lined up = a tier A / B buyer
                    (locked box, a reply, a closing) fits it. buyer_price = the best such buyer's stated number; offer_cap = buyer_price
                    less our fee (MIN_FEE $1,000 is enough: any profit of $1K or more is a deal). It only CAPS what the seller can be
                    offered (engine/offer_ladder.compute "stated_buyer_box"): it never invents a buyer max where underwriting has none,
                    and it never pitches the house: buyer pitching keeps its own rules (confirm-first, no street / agent / exact price
                    before "Confirmed", buy-box only in MI and AL).
    tick            runner hook (every 15 minutes): syncs structured boxes into the buyer registry (so the existing matcher, shortlist and
                    blast use them), refreshes the demand cache and the reverse markets, and writes deal["reverse"] on live ledger deals.

CLI:  python -m engine.reverse_wholesale --demand [--json]        locked demand by metro
      python -m engine.reverse_wholesale --markets                the refill markets locked boxes add
      python -m engine.reverse_wholesale --matches [--json]       live deals and unsent queue items with a buyer lined up
      python -m engine.reverse_wholesale --tick [--dry-run]       one hook pass now
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from engine import buy_box, buyer_relationships as rel, desk_state

LOGGER = logging.getLogger(__name__)

ENABLED = True                  # conftest turns it off for older fixtures
MIN_FEE = 1_000                 # operator 2026-12-11: never reject a deal for a small fee; $1K or more is acceptable
TARGET_FEE = 10_000             # what we aim to keep when the buyer's number leaves room
MIN_BUYERS_FOR_MARKET = 2
MARKET_ZIPS = 12
LINED_UP_TIERS = frozenset({"A", "B"})
CACHE_SECONDS = 300
PRICE_SLACK = 1.20              # a listing asked up to 20% over the buyer's number still fits (the seller negotiates; our offer never passes it)
CLOSED_STAGES = frozenset({"DEAD", "ASSIGNED_CLOSED", "CLOSED"})

_MEMO: dict[str, Any] = {}


def cache_path() -> Path:
    env = os.environ.get("WHOLESALE_REVERSE_CACHE")
    return Path(env) if env else desk_state.directory() / "reverse_wholesale.json"


def _amount(v: Any) -> float:
    try:
        return float(str(v).replace("$", "").replace(",", "")) if v not in (None, "") else 0.0
    except ValueError:
        return 0.0


def _zip5(v: Any) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return d[:5] if len(d) >= 5 else ""


def _city(v: Any) -> str:
    return " ".join(str(v or "").split(",")[0].split()).lower()


def _market_key(label: str, state: str) -> str:
    return "rw_" + re.sub(r"[^a-z0-9]+", "_", f"{label} {state}".lower()).strip("_")


# -- the locked boxes --------------------------------------------------------------------------------------------------------------
def locked_boxes(now: datetime, *, rows: list[dict[str, Any]] | None = None, boxes: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """[{email, box, row, tier, state, metro}] for every buyer whose box is locked and who is not stopped."""
    rows = rel.registry() if rows is None else rows
    boxes = buy_box.load() if boxes is None else boxes
    rels = rel.load()["buyers"]
    out = []
    for row in rows:
        email = rel.buyer_key(row)
        box = boxes.get(email) if email else None
        if not box or not buy_box.locked(box, now) or rel.stopped(row):
            continue
        tier, _ = rel.tier(row, box, rels.get(email) or {}, now)
        if tier == "D":
            continue
        out.append({"email": email, "box": box, "row": row, "tier": tier, "state": rel._state(row, box), "metro": rel._metro(row, box)})
    return out


def locked_cached() -> list[dict[str, Any]]:
    """locked_boxes(now), memoized CACHE_SECONDS (the ranker scores hundreds of items in one pass)."""
    mono = time.monotonic()
    if _MEMO.get("locked_at") and mono - _MEMO["locked_at"] < CACHE_SECONDS:
        return _MEMO["locked"]
    out = locked_boxes(datetime.now(UTC)) if ENABLED else []
    _MEMO.update(locked_at=mono, locked=out)
    return out


def demand(now: datetime, *, locked: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Locked demand grouped by (metro, state), most buyers first."""
    locked = locked_boxes(now) if locked is None else locked
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for b in locked:
        if not b["metro"] or not b["state"]:
            continue
        g = groups.setdefault((b["metro"], b["state"]), {"metro": b["metro"], "state": b["state"], "buyers": 0, "zips": Counter(),
                                                         "price_max": [], "products": Counter(), "tiers": Counter()})
        g["buyers"] += 1
        g["zips"].update(b["box"].get("zips") or [])
        if b["box"].get("price_max"):
            g["price_max"].append(int(b["box"]["price_max"]))
        g["products"].update(b["box"].get("products") or [])
        g["tiers"][b["tier"]] += 1
    out = []
    for g in groups.values():
        out.append({"metro": g["metro"], "state": g["state"], "buyers": g["buyers"],
                    "zips": [z for z, _ in g["zips"].most_common()], "median_max": int(statistics.median(g["price_max"])) if g["price_max"] else 0,
                    "products": [p for p, _ in g["products"].most_common()], "tiers": dict(g["tiers"])})
    out.sort(key=lambda g: (-g["buyers"], g["metro"]))
    return out


def _closing_states() -> set[str]:
    try:
        from engine import quant_pricing as qp
        table = qp.pilot_policy().get("closing")
        return {str(k).upper() for k in table} if isinstance(table, dict) else set()
    except Exception:                                                # noqa: BLE001
        return set()


def _never_sourced() -> set[str]:
    try:
        from engine import quant_pricing as qp
        return {str(s).upper() for s in getattr(qp, "NEVER_SOURCED_STATES", ())}
    except Exception:                                                # noqa: BLE001
        return {"NJ"}


def markets_from(groups: list[dict[str, Any]], existing: dict[str, dict[str, Any]], *, closing_states: set[str] | None = None,
                 never: set[str] | None = None) -> dict[str, dict[str, Any]]:
    """Refill markets for metros 2+ locked buyers want that the policy doesn't already cover (raw config shape for _markets)."""
    closing_states = _closing_states() if closing_states is None else closing_states
    never = _never_sourced() if never is None else never
    covered_zips = {z for m in existing.values() for z in (m.get("zips") or [])}
    covered_labels = {(_city(m.get("label")), str(m.get("state") or "").upper()) for m in existing.values()}
    out: dict[str, dict[str, Any]] = {}
    for g in groups:
        st = g["state"]
        if g["buyers"] < MIN_BUYERS_FOR_MARKET or st in never or st not in closing_states:
            continue
        zips = [z for z in g["zips"] if z not in covered_zips][:MARKET_ZIPS]
        if not zips or (_city(g["metro"]), st) in covered_labels and len(zips) < 3:
            continue
        out[_market_key(g["metro"], st)] = {"label": g["metro"], "state": st, "county": "", "tier": 2, "zips": zips,
                                             "reverse": True, "locked_buyers": g["buyers"]}
    return out


def cached() -> dict[str, Any]:
    now = time.monotonic()
    if _MEMO.get("at") and now - _MEMO["at"] < CACHE_SECONDS:
        return _MEMO["doc"]
    try:
        doc = json.loads(cache_path().read_text(encoding="utf-8"))
        doc = doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        doc = {}
    _MEMO.update(at=now, doc=doc)
    return doc


def reverse_markets() -> dict[str, dict[str, Any]]:
    """The cached refill markets (written by tick); {} when disabled or never computed."""
    if not ENABLED:
        return {}
    m = cached().get("markets")
    return m if isinstance(m, dict) else {}


def priority_zips() -> set[str]:
    if not ENABLED:
        return set()
    return {z for z in (cached().get("zips") or []) if _zip5(z)}


# -- matching ----------------------------------------------------------------------------------------------------------------------
def _record_facts(r: dict[str, Any]) -> dict[str, Any]:
    uw = r.get("underwriting") if isinstance(r.get("underwriting"), dict) else {}
    facts = r.get("facts") if isinstance(r.get("facts"), dict) else {}
    text = " ".join(str(r.get(k) or "") for k in ("property_type", "description", "teaser", "notes", "remarks")).lower()
    units = r.get("units") or (len(r["unit_beds"]) if isinstance(r.get("unit_beds"), list) and r["unit_beds"] else 0)
    multi = bool(units and int(_amount(units)) >= 2) or bool(re.search(r"duplex|triplex|fourplex|quad|multi[- ]?family|2[- ]family|two[- ]family", text))
    occupancy = str(facts.get("occupancy") or r.get("occupancy") or "").lower()
    rehab_tier = str(uw.get("rehab_tier") or r.get("rehab_tier") or r.get("rehab_scope") or "").lower()
    return {"state": str(r.get("state") or "").upper()[:2], "zip": _zip5(r.get("zip")), "city": _city(r.get("city")),
            "price": _amount(facts.get("price_floor")) or _amount(r.get("ask")) or _amount(r.get("list_price")) or _amount(r.get("price")),
            "arv": _amount(uw.get("arv")) or _amount(r.get("arv")),
            "rehab": _amount(uw.get("rehab")) or _amount(r.get("rehab")) or _amount(r.get("est_rehab")),
            "beds": int(_amount(r.get("beds") or facts.get("beds"))), "multi": multi, "condo": "condo" in text,
            "land": bool(re.search(r"\b(?:vacant land|lot only)\b", text)),
            "tenant": bool(re.search(r"tenant|leased|occupied", occupancy)) and "vacant" not in occupancy,
            "rehab_tier": "heavy" if re.search(r"heavy|gut|structural", rehab_tier) else rehab_tier if rehab_tier in ("light", "medium") else "",
            "text": text}


def buyer_price(box: dict[str, Any], f: dict[str, Any]) -> int:
    """What this buyer said they would pay for this house (0 = can't tell)."""
    cap = int(box.get("price_max") or 0)
    if box.get("max_pct_arv") and f["arv"]:
        by_arv = int(float(box["max_pct_arv"]) * f["arv"] - (f["rehab"] or 0))
        cap = min(cap, by_arv) if cap else by_arv
    return max(0, cap)


def fit(box: dict[str, Any], f: dict[str, Any], state: str = "") -> tuple[bool, str]:
    """Does a house fit a locked box? (ok, the first reason it doesn't)."""
    st = (state or box.get("state") or "").upper()
    if st and f["state"] and st != f["state"]:
        return False, "state"
    zips = set(box.get("zips") or [])
    metros = {_city(m) for m in box.get("metros") or []}
    if zips and f["zip"]:
        if f["zip"] not in zips and (box.get("only_zips") or not (f["city"] and f["city"] in metros)):
            return False, "zip"
    elif metros and f["city"] and f["city"] not in metros:
        return False, "city"
    elif not zips and not metros:
        return False, "no_place"
    products = set(box.get("products") or [])
    kind = "land" if f["land"] else "condo" if f["condo"] else "multi" if f["multi"] else "sfh"
    if products and kind not in products:
        return False, "product"
    if box.get("price_min") and f["price"] and f["price"] < int(box["price_min"]) * 0.8:
        return False, "below_price_min"
    if box.get("beds_min") and f["beds"] and f["beds"] < int(box["beds_min"]):
        return False, "beds"
    if box.get("tenant_ok") is False and f["tenant"]:
        return False, "tenant"
    if f["rehab_tier"] and box.get("condition") and f["rehab_tier"] not in box["condition"]:
        return False, "rehab"
    for word in box.get("exclusions") or []:
        if word and word in f["text"]:
            return False, "exclusion:" + word
    bp = buyer_price(box, f)
    if bp and f["price"] and f["price"] > bp * PRICE_SLACK:
        return False, "price"
    return True, ""


def match(record: dict[str, Any], now: datetime, *, locked: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Buyers whose locked box fits this deal / queue item, best tier first, then the highest price."""
    if not ENABLED:
        return []
    f = _record_facts(record)
    out = []
    for b in locked_boxes(now) if locked is None else locked:
        ok, _ = fit(b["box"], f, b["state"])
        if ok:
            out.append({"email": b["email"], "tier": b["tier"], "buyer_price": buyer_price(b["box"], f), "metro": b["metro"]})
    out.sort(key=lambda m: (rel.TIER_ORDER[m["tier"]], -m["buyer_price"]))
    return out


def fee_for(price: int) -> int:
    """Our fee inside a buyer's number: the target when there is room, never below MIN_FEE."""
    return max(MIN_FEE, min(TARGET_FEE, int(price * 0.08) // 500 * 500))


def offer_trigger(record: dict[str, Any], now: datetime, *, locked: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    matched = match(record, now, locked=locked)
    strong = [m for m in matched if m["tier"] in LINED_UP_TIERS and m["buyer_price"]]
    out: dict[str, Any] = {"lined_up": bool(strong), "buyers": len(matched), "strong": len(strong),
                           "tiers": dict(Counter(m["tier"] for m in matched))}
    if strong:
        price = max(m["buyer_price"] for m in strong)
        fee = fee_for(price)
        out.update(buyer_price=price, fee=fee, offer_cap=price - fee, offer_cap_min_fee=price - MIN_FEE)
    return out


# -- the hook ----------------------------------------------------------------------------------------------------------------------
def tick(now: datetime, *, dry_run: bool = False) -> dict[str, Any]:
    if not ENABLED:
        return {}
    counts: dict[str, Any] = {}
    if not dry_run:
        try:
            counts["seeded"] = buy_box.seed_from_registry(rel.registry(), now)
            counts["registry"] = buy_box.sync_registry(now)
        except Exception as exc:                                     # noqa: BLE001 - one step failing never stops the rest
            counts["registry_error"] = type(exc).__name__
    locked = locked_boxes(now)
    groups = demand(now, locked=locked)
    try:
        from engine import free_lead_sourcing as fls
        existing = {k: m for k, m in fls.policy()["markets"].items() if not str(k).startswith("rw_")}
    except Exception:                                                # noqa: BLE001
        existing = {}
    markets = markets_from(groups, existing)
    zips = sorted({z for b in locked for z in (b["box"].get("zips") or [])})
    counts.update(locked=len(locked), metros=len(groups), markets=len(markets), zips=len(zips))
    lined = 0
    try:
        from engine import deal_ledger
        if deal_ledger.path().exists():
            deals = deal_ledger.doc()["deals"]
            updates = {}
            for key, deal in deals.items():
                if deal.get("stage") in CLOSED_STAGES:
                    continue
                trig = offer_trigger(deal, now, locked=locked)
                if trig.get("lined_up"):
                    lined += 1
                if (deal.get("reverse") or {}).get("lined_up") != trig.get("lined_up") or \
                        (deal.get("reverse") or {}).get("buyer_price") != trig.get("buyer_price"):
                    updates[key] = trig
            if updates and not dry_run:
                with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                    for key, trig in updates.items():
                        if key in doc["deals"]:
                            doc["deals"][key]["reverse"] = {**trig, "at": now.astimezone(UTC).isoformat(timespec="seconds")}
            counts["deals_updated"] = len(updates)
    except Exception as exc:                                         # noqa: BLE001
        counts["ledger_error"] = type(exc).__name__
    counts["lined_up"] = lined
    if not dry_run:
        _write(cache_path(), {"at": now.astimezone(UTC).isoformat(timespec="seconds"), "markets": markets, "zips": zips,
                              "demand": [{**g, "zips": g["zips"][:20]} for g in groups]})
        _MEMO.clear()
    LOGGER.info("reverse wholesale tick: %s", counts)
    return counts


def _write(p: Path, doc: dict[str, Any]) -> None:
    with desk_state.edit(p, {}) as d:
        d.clear()
        d.update(doc)


def _hook(now: datetime) -> None:
    out = tick(now)
    print("reverse_wholesale " + json.dumps(out, sort_keys=True))


RUNNER_HOOKS = {"reverse_wholesale": _hook}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--demand", action="store_true")
    ap.add_argument("--markets", action="store_true")
    ap.add_argument("--matches", action="store_true")
    ap.add_argument("--tick", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    now = datetime.now(UTC)
    if args.tick:
        print(json.dumps(tick(now, dry_run=args.dry_run), sort_keys=True))
    if args.demand:
        groups = demand(now)
        print(json.dumps(groups, indent=1) if args.json else "\n".join(
            f"{g['metro']:<18} {g['state']}  locked buyers {g['buyers']:>3}  median max ${g['median_max']:,}  ZIPs {' '.join(g['zips'][:8])}"
            for g in groups) or "no locked buy boxes yet")
    if args.markets:
        print(json.dumps(reverse_markets(), indent=1))
    if args.matches:
        from engine import deal_ledger
        locked = locked_boxes(now)
        rows = []
        for key, deal in (deal_ledger.doc()["deals"].items() if deal_ledger.path().exists() else []):
            if deal.get("stage") in CLOSED_STAGES:
                continue
            t = offer_trigger(deal, now, locked=locked)
            if t["buyers"]:
                rows.append({"deal": key, **t})
        print(json.dumps(rows, indent=1) if args.json else "\n".join(
            f"{r['deal']:<40} buyers {r['buyers']} strong {r['strong']} cap ${r.get('offer_cap', 0):,}" for r in rows) or "no matches")
    if not (args.tick or args.demand or args.markets or args.matches):
        ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
