#!/usr/bin/env python3
"""Low-basis Detroit LLC goldmine: private companies that paid very little for a Detroit house years ago, still own it, and now owe the City blight tickets on it.

The idea (operator, 2026-11-27): the one variable that best predicts a seller saying yes at a wholesale price is a LOW COST BASIS. A company that paid $600-$20,000 in 2014-2023
for a house the Assessor now carries at $30,000+ (Michigan assessed value is about 50% of market, so roughly $60,000+) and that has $1,500+ of unpaid blight tickets can sell
well below market and still book a large gain, which leaves room for a wholesale spread. This script finds those parcels. It is read-only and sends nothing.

Data: the ranked-parcel CSV that scripts/detroit_blight_demo_engine.py already wrote (data/detroit/targets_<date>.csv: ZIP, owner, mailing, tickets, unpaid dollars, assessed
value, area, year, last sale DATE), so the 377,940-parcel layer and the 915,000-ticket layer are not queried again. That CSV has no sale PRICE, so the few parcels that survive
the date / equity / ZIP / ticket filters are asked about by parcel ID (a handful of small queries through the same polite, cached, generic-User-Agent client).

Filters (all must hold): owner is a private entity (LLC / corporation / LP; never an individual, estate or trust, the Land Bank, the City, a lender or RealToken / RealT),
not an emergency demolition and not on the demolition pipeline, last recorded sale price $1-$20,000 (`--max-price`) on or before 2023-12-31 (`--sold-by`), assessed value
>= $30,000 (`--min-assessed`), unpaid default blight >= $1,500 or 3+ tickets, in one of the liquid ZIPs 48219 48228 48227 48224 48235 48221 48223 48234 48238 48205 48204.

Grouped by company first (a multi-parcel tired landlord is the best target), then every parcel is ranked by built-in equity = 2 x assessed - last price (an estimate: Michigan assessed
is about half of market, so this is a screen, never a value; Daniel's Law and FRFPA rules still govern any approach, and a title search must show who owns it and what is recorded).

    python scripts/detroit_low_basis_goldmine.py --run [--top 35] [--csv-in PATH] [--max-price 20000] [--sold-by 2023-12-31] [--min-assessed 30000]
"""
from __future__ import annotations

import argparse
import csv
import re
import statistics
import sys
import time
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import detroit_blight_demo_engine as eng  # noqa: E402
import detroit_buyer_leaderboard as lb  # noqa: E402

OUT_DIR = ROOT / "data" / "detroit"
NOMINAL_PRICE = 500.0                      # a recorded price under this ($1, $10, $100, $101) is a nominal-consideration deed (family, affiliate or quitclaim transfer): the real basis is unknown
_LENDERISH = re.compile(r"\b(FINANCE|FINANCIAL|FUNDING|ACCEPTANCE|SERVICING|SPE\d*|CONSUMER FINANCE|CUSTODIAN|FBO)\b")        # lenders, special-purpose vehicles and IRA custodians (a retirement account in an individual's name) the engine's own tests miss
GOLD_ZIPS = frozenset({"48219", "48228", "48227", "48224", "48235", "48221", "48223", "48234", "48238", "48205", "48204"})


def latest_targets(directory: Path = OUT_DIR) -> Path:
    files = sorted(directory.glob("targets_*.csv"))
    if not files:
        raise FileNotFoundError(f"no targets_*.csv in {directory}: run scripts/detroit_blight_demo_engine.py --run first")
    return files[-1]


def _f(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def prefilter(rows: list[dict[str, str]], *, sold_by: str = "2023-12-31", min_assessed: float = 30000.0, min_balance: float = 1500.0, min_tickets: int = 3,
              zips: frozenset[str] = GOLD_ZIPS) -> list[dict[str, str]]:
    """Everything the ranked CSV can decide without a price: entity owner, liquid ZIP, not a demolition, old last sale, enough assessed value, enough blight."""
    out = []
    for r in rows:
        if r.get("track") != "REHAB_OR_RESELL" or r.get("owner_kind") != "LLC":
            continue
        if r.get("emergency_demo") == "1" or r.get("in_pipeline") == "1":
            continue
        if eng.excluded_owner(r.get("owner_name")) or eng.owner_kind(r.get("owner_name")) != "LLC":
            continue
        if not lb.private_entity({"taxpayer_1": r.get("owner_name"), "taxpayer_2": ""}) or _LENDERISH.search((r.get("owner_name") or "").upper().replace(",", " ").replace(".", " ")):
            continue
        if r.get("zip") not in zips:
            continue
        sale = (r.get("last_sale") or "")[:10]
        if not sale or sale > sold_by:
            continue
        if _f(r.get("assessed")) < min_assessed:
            continue
        if not (_f(r.get("balance")) >= min_balance or int(_f(r.get("tickets"))) >= min_tickets):
            continue
        out.append(r)
    return out


def attach_prices(fx: Any, rows: list[dict[str, str]], cfg: eng.Config | None = None) -> list[dict[str, Any]]:
    """Ask the Assessor layer for the last sale price of just these parcels (chunks of 150) and merge it in. A parcel the layer no longer returns, or one whose last sale is
    not the date in the CSV, is dropped (the price would belong to a different sale)."""
    cfg = cfg or eng.Config()
    recs = eng.fetch_parcels(fx, [r["parcel_id"] for r in rows], cfg)
    out = []
    for r in rows:
        rec = recs.get(r["parcel_id"])
        if not rec:
            continue
        sale = lb._epoch_date(rec.get("sale_date"))
        price = _f(rec.get("amt_sale_price"))
        if not sale or sale != (r.get("last_sale") or "")[:10]:
            continue
        out.append({**r, "price": price, "sale_date": sale, "assessed_f": _f(r.get("assessed")), "balance_f": _f(r.get("balance")), "tickets_i": int(_f(r.get("tickets")))})
    return out


def apply_price(rows: list[dict[str, Any]], *, max_price: float = 20000.0, min_price: float = 1.0) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        if not (min_price <= r["price"] <= max_price):
            continue
        r["equity"] = 2 * r["assessed_f"] - r["price"]
        r["basis_kind"] = "REAL" if r["price"] >= NOMINAL_PRICE else "NOMINAL"
        out.append(r)
    return out


def group_owners(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One line per company (spelling variants merged): parcels, unpaid dollars, tickets, median basis, total estimated equity, mailing, ZIPs, oldest sale."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[lb.norm_entity(r["owner_name"])].append(r)
    out = []
    for key, rs in groups.items():
        names: dict[str, int] = defaultdict(int)
        for r in rs:
            names[r["owner_name"]] += 1
        mail = defaultdict(int)
        for r in rs:
            mail[(r.get("mailing_city", "").title(), r.get("mailing_state", ""))] += 1
        zips: dict[str, int] = defaultdict(int)
        for r in rs:
            zips[r["zip"]] += 1
        out.append({"key": key, "owner": max(names, key=names.get), "parcels": len(rs), "unpaid": sum(r["balance_f"] for r in rs), "tickets": sum(r["tickets_i"] for r in rs),
                    "median_basis": statistics.median(r["price"] for r in rs), "equity": sum(r["equity"] for r in rs), "assessed": sum(r["assessed_f"] for r in rs),
                    "mail": max(mail, key=mail.get), "nj": any(s == "NJ" for (_c, s) in mail), "zips": dict(sorted(zips.items(), key=lambda kv: -kv[1])),
                    "oldest": min(r["sale_date"] for r in rs), "spellings": len(names), "real": sum(1 for r in rs if r["basis_kind"] == "REAL")})
    out.sort(key=lambda g: (-g["real"], -g["parcels"], -g["equity"]))                 # companies with real-basis parcels first
    return out


def rank_parcels(rows: list[dict[str, Any]], owners: list[dict[str, Any]], top: int = 35, kind: str = "REAL") -> list[dict[str, Any]]:
    """Best first within one basis kind: REAL (last price >= $500, an actual cost basis) or NOMINAL ($1-$499 deeds, basis unknown): built-in equity, then unpaid blight. A company with
    2+ qualifying parcels is flagged (the multi-parcel tired landlord)."""
    count = {g["key"]: g["parcels"] for g in owners}
    ranked = sorted((r for r in rows if r["basis_kind"] == kind), key=lambda r: (-r["equity"], -r["balance_f"], r["parcel_id"]))
    for r in ranked:
        r["owner_parcels"] = count.get(lb.norm_entity(r["owner_name"]), 1)
    return ranked[:top]


def render_owners(owners: list[dict[str, Any]], top: int = 25) -> str:
    out = [f"{'#':>2} {'LLC':<38}{'Parc':>4}{'Real':>5} {'Unpaid':>9} {'Tix':>4} {'Median basis':>12} {'Est. equity':>12}  {'Mailing':<22}{'Oldest sale':<12}ZIPs"]
    for i, g in enumerate(owners[:top], 1):
        mail = f"{g['mail'][0]}, {g['mail'][1]}".strip(", ") + (" (NJ)" if g["nj"] and g["mail"][1] != "NJ" else "")
        zips = " ".join(f"{z}x{n}" if n > 1 else z for z, n in list(g["zips"].items())[:4])
        out.append(f"{i:>2} {g['owner'][:37]:<38}{g['parcels']:>4}{g['real']:>5} ${g['unpaid']:>8,.0f} {g['tickets']:>4} ${g['median_basis']:>11,.0f} ${g['equity']:>11,.0f}  {mail[:21]:<22}{g['oldest']:<12}{zips}")
    return "\n".join(out)


def render_parcels(rows: list[dict[str, Any]]) -> str:
    out = [f"{'#':>2} {'Address':<21}{'ZIP':<6}{'Parcel':<14}{'LLC':<32}{'Mailing':<20}{'Last sale':<11}{'Price':>8} {'Assessed':>9} {'Tix/Unpaid':<12}{'SqFt/Built':<11}Own"]
    for i, r in enumerate(rows, 1):
        mail = f"{r.get('mailing_city', '').title()}, {r.get('mailing_state', '')}"
        out.append(f"{i:>2} {r['address'][:20]:<21}{r['zip']:<6}{r['parcel_id']:<14}{r['owner_name'][:31]:<32}{mail[:19]:<20}{r['sale_date']:<11}${r['price']:>7,.0f} ${r['assessed_f']:>8,.0f} "
                   f"{str(r['tickets_i']) + 't $' + format(r['balance_f'], ',.0f'):<12}{(r.get('floor_area') or '-') + '/' + (r.get('year_built') or '-'):<11}{r['owner_parcels']}x")
    return "\n".join(out)


def write_csv(rows: list[dict[str, Any]], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["rank", "address", "zip", "parcel_id", "owner_name", "owner_parcels", "mailing_city", "mailing_state", "mailing_address", "sale_date", "price", "assessed", "equity_est",
            "tickets", "unpaid", "floor_area", "year_built", "basis_kind"]
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for i, r in enumerate(rows, 1):
            w.writerow([i, r["address"], r["zip"], r["parcel_id"], r["owner_name"], r["owner_parcels"], r.get("mailing_city", ""), r.get("mailing_state", ""), r.get("mailing_address", ""),
                        r["sale_date"], r["price"], r["assessed_f"], r["equity"], r["tickets_i"], r["balance_f"], r.get("floor_area", ""), r.get("year_built", ""), r["basis_kind"]])
    path.chmod(0o600)
    return path


def build(fx: Any, csv_rows: list[dict[str, str]], *, max_price: float = 20000.0, sold_by: str = "2023-12-31", min_assessed: float = 30000.0, top: int = 35,
          log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    pre = prefilter(csv_rows, sold_by=sold_by, min_assessed=min_assessed)
    log(f"  {len(pre)} of {len(csv_rows)} ranked parcels pass the date / equity / ZIP / blight / entity filters; asking the Assessor for their sale prices")
    priced = attach_prices(fx, pre)
    kept = apply_price(priced, max_price=max_price)
    owners = group_owners(kept)
    return {"candidates": len(pre), "priced": len(priced), "kept": kept, "owners": owners, "top": rank_parcels(kept, owners, top),
            "nominal_top": rank_parcels(kept, owners, 10, "NOMINAL")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--top", type=int, default=35)
    ap.add_argument("--csv-in", default=None, help="the ranked-parcel CSV (default: the newest data/detroit/targets_*.csv)")
    ap.add_argument("--max-price", type=float, default=20000.0)
    ap.add_argument("--sold-by", default="2023-12-31")
    ap.add_argument("--min-assessed", type=float, default=30000.0)
    ap.add_argument("--csv", default=None)
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    src = Path(args.csv_in) if args.csv_in else latest_targets()
    rows = list(csv.DictReader(src.open()))
    fx = eng.Fetcher()
    started = time.time()
    try:
        res = build(fx, rows, max_price=args.max_price, sold_by=args.sold_by, min_assessed=args.min_assessed, top=args.top, log=lambda s: print(s, file=sys.stderr, flush=True))
    except eng.Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    print(f"LOW-BASIS DETROIT LLC GOLDMINE (source {src.name}): {res['candidates']} candidates -> {len(res['kept'])} parcels with a last sale of $1-${args.max_price:,.0f} on or before {args.sold_by}, "
          f"assessed >= ${args.min_assessed:,.0f}, in {len(res['owners'])} companies\n")
    print("== BY COMPANY (multi-parcel first) ==\n" + render_owners(res["owners"]))
    print(f"\n== TOP {len(res['top'])} REAL-BASIS PARCELS (last price $500-${args.max_price:,.0f}) by estimated built-in equity (2 x assessed - last price; a screen, not a value) ==\n" + render_parcels(res["top"]))
    print(f"\n== NOMINAL-DEED PARCELS (last price $1-$499: a family / affiliate / quitclaim transfer, so the real basis is UNKNOWN; top {len(res['nominal_top'])} shown) ==\n" + render_parcels(res["nominal_top"]))
    everyone = sorted(res["kept"], key=lambda r: (r["basis_kind"] != "REAL", -r["equity"]))
    counts = {g["key"]: g["parcels"] for g in res["owners"]}
    for r in everyone:
        r["owner_parcels"] = counts.get(lb.norm_entity(r["owner_name"]), 1)
    path = write_csv(everyone, Path(args.csv) if args.csv else OUT_DIR / f"low_basis_goldmine_{date.today():%Y%m%d}.csv")
    print(f"\n{fx.requests} requests in {time.time() - started:.0f}s; full local CSV (git-ignored, chmod 600): {path}")
    print(f"real-basis parcels: {sum(1 for r in res['kept'] if r['basis_kind'] == 'REAL')}; nominal-deed parcels: {sum(1 for r in res['kept'] if r['basis_kind'] == 'NOMINAL')}")
    print(eng.LIEN_NOTE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
