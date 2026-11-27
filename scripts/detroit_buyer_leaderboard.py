#!/usr/bin/env python3
"""Detroit repeat-buyer leaderboard: which private entities (LLCs, corporations) have been buying Detroit houses at $15K-$140K, from the Assessor's open data
(read-only; the polite client and generic User-Agent of scripts/detroit_blight_demo_engine.py; nothing is sent to anyone).

The Assessor's parcel_file_current layer keeps ONE sale per parcel (the last recorded one) and ONE taxpayer (the current bill-to name). So a "buy" here is a parcel
whose last recorded sale falls in the window and whose current taxpayer is the entity: if the entity has since resold the house, or the taxpayer field was never
updated after the deed, that parcel is not counted or is counted under the wrong name. Treat the counts as a floor for activity, never a purchase ledger; the
Wayne County Register of Deeds is the source of record.

Filters: improved class-401 residential parcels, last sale price $15,000-$140,000 inside the window (default 365 days), taxpayer is a private entity (owner_kind
LLC: not the Land Bank, the City, a lender, an estate / trust or an individual), excluded owners (RealToken / RealT) removed, and rows where one entity shows 3+ parcels with
the identical price on the identical day are kept but flagged BULK (a package deed prices every house at the same figure, so a median there is not a per-house price).

Per entity: total buys, median / min / max price, the top two ZIPs (48205 and 48227 are flagged, the operator's focus ZIPs), most recent buy date, the taxpayer mailing
city / state (a New Jersey mailing is flagged NJ), and a dual-side blight flag (the entity also owns parcels with unpaid default blight tickets since 2021, i.e. it is
both a buyer in the market and a debtor to the City).

    python scripts/detroit_buyer_leaderboard.py --run [--days 365] [--top 30] [--min 15000] [--max 140000] [--refresh] [--csv PATH]
"""
from __future__ import annotations

import argparse
import csv
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import detroit_blight_demo_engine as eng  # noqa: E402

FOCUS_ZIPS = ("48205", "48227")
OUT_DIR = ROOT / "data" / "detroit"
SALE_FIELDS = ("parcel_id,address,zip_code,taxpayer_1,taxpayer_2,taxpayer_address,taxpayer_city,taxpayer_state,taxpayer_zip_code,property_class,"
               "is_improved,sale_date,amt_sale_price,amt_assessed_value")
_SUFFIX = re.compile(r"\b(L\s?L\s?C|L\.L\.C|INC|INCORPORATED|CORP|CORPORATION|LTD|L\s?P|LLP|CO|COMPANY)\b")


_TYPO = {"VFTM": "VFMT", "VMFT": "VFMT", "VFMTG": "VFMT", "1": "I"}


def norm_entity(name: str | None) -> str:
    """One key per entity across spelling variants: upper case, no punctuation, no legal suffix, typo aliases (VFTM / VMFT -> VFMT, "1" -> "I"), a trailing plural S dropped
    and the words sorted, so "VFMT Realty Investments Group, LLC" and "VFTM REALTY INVESTMENT GROUP LLC." are one entity ("Acme Homes, LLC" == "ACME HOMES LLC.")."""
    t = re.sub(r"[^A-Z0-9& ]", " ", (name or "").upper())
    t = _SUFFIX.sub(" ", t)
    words = []
    for w in t.split():
        w = _TYPO.get(w, w)
        if len(w) > 3 and w.endswith("S") and not w.endswith("SS"):
            w = w[:-1]
        words.append(w)
    return " ".join(sorted(words))


def _epoch_date(v: Any) -> str:
    """The Assessor layer returns sale_date as an ISO string ("2026-02-13"); an epoch-millisecond number is accepted too."""
    if v in (None, ""):
        return ""
    if isinstance(v, str) and re.match(r"\d{4}-\d{2}-\d{2}", v):
        return v[:10]
    try:
        return datetime.fromtimestamp(float(v) / 1000.0, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return ""


def private_entity(rec: dict[str, Any]) -> bool:
    """A private company: owner_kind LLC (not government, lender, estate or individual), not on the excluded list."""
    n1, n2 = rec.get("taxpayer_1"), rec.get("taxpayer_2")
    return eng.owner_kind(n1, n2) == "LLC" and not eng.excluded_owner(n1, n2) and not re.search(r"LAND BANK|DLBA|TREASURER|FORECLOS|TAX SALE", f"{n1} {n2}".upper())


def fetch_sales(fx: Any, since: date, lo: float, hi: float) -> list[dict[str, Any]]:
    where = (f"sale_date >= DATE '{since.isoformat()}' AND amt_sale_price >= {int(lo)} AND amt_sale_price <= {int(hi)} AND property_class = '401' "
             f"AND taxpayer_1 IS NOT NULL")
    return fx.query("parcels", {"where": where, "outFields": SALE_FIELDS, "orderByFields": "OBJECTID"})


def group(recs: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """entity key -> {names, buys: [{parcel_id, zip, price, date, bulk}], mailing votes}. Only private entities."""
    out: dict[str, dict[str, Any]] = {}
    for r in recs:
        if not private_entity(r):
            continue
        price = float(r.get("amt_sale_price") or 0)
        day = _epoch_date(r.get("sale_date"))
        key = norm_entity(r.get("taxpayer_1"))
        if not key or not day or price <= 0:
            continue
        e = out.setdefault(key, {"names": Counter(), "buys": [], "mail": Counter()})
        e["names"][(r.get("taxpayer_1") or "").strip()] += 1
        e["buys"].append({"parcel_id": r.get("parcel_id") or "", "address": (r.get("address") or "").strip(), "zip": (r.get("zip_code") or "").strip(), "price": price, "date": day})
        city, state = (r.get("taxpayer_city") or "").strip().title(), (r.get("taxpayer_state") or "").strip().upper()
        e["mail"][(city, state)] += 1
    for e in out.values():
        same = Counter((b["price"], b["date"]) for b in e["buys"])
        for b in e["buys"]:
            b["bulk"] = same[(b["price"], b["date"])] >= 3
    return out


def board(entities: dict[str, dict[str, Any]], top: int = 30, min_buys: int = 2) -> list[dict[str, Any]]:
    """Rank by total buys, then most recent buy, then median price. `min_buys` keeps one-off buyers off the repeat-buyer list."""
    rows = []
    for key, e in entities.items():
        buys = e["buys"]
        if len(buys) < min_buys:
            continue
        prices = [b["price"] for b in buys]
        zips = Counter(b["zip"] for b in buys).most_common(2)
        mail_city, mail_state = e["mail"].most_common(1)[0][0] if e["mail"] else ("", "")
        nj = any(state == "NJ" for (_c, state) in e["mail"])
        rows.append({"key": key, "entity": e["names"].most_common(1)[0][0], "buys": len(buys), "median": statistics.median(prices), "min": min(prices), "max": max(prices),
                     "zips": zips, "focus": sorted({b["zip"] for b in buys if b["zip"] in FOCUS_ZIPS}), "latest": max(b["date"] for b in buys),
                     "mail": (mail_city, mail_state), "nj": nj, "bulk_buys": sum(1 for b in buys if b["bulk"]), "dual": False, "dual_tickets": 0, "dual_dollars": 0.0,
                     "dual_parcels": 0, "name_variants": len(e["names"])})
    rows.sort(key=lambda r: (-r["buys"], -int(r["latest"].replace("-", "")), -r["median"]))
    return rows[:top]


def _like_names(names: Iterable[str]) -> str:
    vals = ",".join("'" + n.replace("'", "''").upper() + "'" for n in names)
    return f"UPPER(taxpayer_1) IN ({vals})"


def dual_side(fx: Any, rows: list[dict[str, Any]], entities: dict[str, dict[str, Any]], since: str = "2021-01-01") -> None:
    """Fill dual / dual_tickets / dual_dollars: every parcel each leaderboard entity owns (any spelling it used) with unpaid default blight tickets."""
    for r in rows:
        names = list(entities[r["key"]]["names"].keys())
        owned = fx.query("parcels", {"where": _like_names(names), "outFields": "parcel_id", "orderByFields": "OBJECTID"})
        ids = sorted({o["parcel_id"] for o in owned if o.get("parcel_id")})
        tix: dict[str, dict[str, Any]] = {}
        for part in eng.chunks(ids, 120):
            where = (f"parcel_id IN ({eng._in_list(part)}) AND disposition IN ({eng._in_list(eng.DEFAULT_DISPOSITIONS)}) AND amt_balance_due>0 "
                     f"AND ticket_issued_date >= DATE '{since}'")
            for pid, agg in eng.aggregate_tickets(fx.query("tickets", {"where": where, "outFields": "parcel_id,amt_balance_due,ticket_issued_date,zip_code",
                                                                      "orderByFields": "OBJECTID"}), "").items():
                tix[pid] = agg
        r["dual_parcels"] = len(tix)
        r["dual_tickets"] = sum(t["tickets"] for t in tix.values())
        r["dual_dollars"] = round(sum(t["balance"] for t in tix.values()), 2)
        r["dual"] = bool(tix)
        r["owned_parcels"] = len(ids)


def render(rows: list[dict[str, Any]]) -> str:
    hdr = (f"{'#':>2} {'Entity':<38}{'Buys':>5} {'Median':>9} {'Min':>8} {'Max':>8}  {'Top ZIPs (focus *)':<26}{'Latest buy':<11} {'Mailing':<24}{'Dual-side blight':<24}Notes")
    out = [hdr]
    for i, r in enumerate(rows, 1):
        zips = ", ".join(f"{z}{'*' if z in FOCUS_ZIPS else ''} ({n})" for z, n in r["zips"])
        mail = f"{r['mail'][0]}, {r['mail'][1]}".strip(", ")
        mail = ("NJ " + mail) if r["nj"] and not mail.endswith("NJ") else mail
        dual = f"YES {r['dual_parcels']}p/{r['dual_tickets']}t/${r['dual_dollars']:,.0f}" if r["dual"] else "no"
        notes = []
        if r["nj"]:
            notes.append("NJ BUYER")
        if r["bulk_buys"]:
            notes.append(f"{r['bulk_buys']} bulk-priced")
        if r["name_variants"] > 1:
            notes.append(f"{r['name_variants']} spellings")
        out.append(f"{i:>2} {r['entity'][:37]:<38}{r['buys']:>5} {'$' + format(r['median'], ',.0f'):>9} {'$' + format(r['min'], ',.0f'):>8} {'$' + format(r['max'], ',.0f'):>8}  {zips:<26}{r['latest']:<11} {mail[:23]:<24}{dual:<24}{'; '.join(notes)}")
    return "\n".join(out)


def write_csv(rows: list[dict[str, Any]], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["rank", "entity", "buys", "median", "min", "max", "top_zips", "focus_zips", "latest_buy", "mail_city", "mail_state", "nj_buyer", "bulk_priced_buys",
                    "dual_side", "dual_parcels", "dual_tickets", "dual_dollars", "owned_parcels"])
        for i, r in enumerate(rows, 1):
            w.writerow([i, r["entity"], r["buys"], r["median"], r["min"], r["max"], "; ".join(f"{z}:{n}" for z, n in r["zips"]), "; ".join(r["focus"]), r["latest"], r["mail"][0], r["mail"][1],
                        int(r["nj"]), r["bulk_buys"], int(r["dual"]), r["dual_parcels"], r["dual_tickets"], r["dual_dollars"], r.get("owned_parcels", "")])
    path.chmod(0o600)
    return path


def build(fx: Any, *, days: int = 365, lo: float = 15000, hi: float = 140000, top: int = 30, today: date | None = None,
          log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    since = (today or date.today()) - timedelta(days=days)
    recs = fetch_sales(fx, since, lo, hi)
    log(f"  {len(recs)} class-401 parcels with a recorded sale ${lo:,.0f}-${hi:,.0f} since {since}")
    entities = group(recs)
    rows = board(entities, top=top)
    dual_side(fx, rows, entities)
    return {"rows": rows, "records": len(recs), "entities": len(entities), "repeat": sum(1 for e in entities.values() if len(e["buys"]) >= 2), "since": since.isoformat()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--days", type=int, default=365, help="sale window in days (default 365; 180 for a hotter list)")
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--min", type=float, default=15000)
    ap.add_argument("--max", type=float, default=140000)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--csv", default=None)
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    fx = eng.Fetcher(cache_hours=0.0 if args.refresh else 12.0)
    started = time.time()
    try:
        res = build(fx, days=args.days, lo=args.min, hi=args.max, top=args.top, log=lambda s: print(s, file=sys.stderr, flush=True))
    except eng.Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    print(f"TOP {len(res['rows'])} REPEAT DETROIT ENTITY BUYERS (last sale ${args.min:,.0f}-${args.max:,.0f}, since {res['since']}; {res['records']} parcels, {res['entities']} private entities, "
          f"{res['repeat']} with 2+ buys)\n")
    print(render(res["rows"]))
    path = write_csv(res["rows"], Path(args.csv) if args.csv else OUT_DIR / f"buyer_leaderboard_{date.today():%Y%m%d}.csv")
    print(f"\n{fx.requests} requests in {time.time() - started:.0f}s; local CSV (git-ignored, chmod 600): {path}")
    print("Caveat: the Assessor keeps one sale and one taxpayer per parcel, so counts are a floor on activity and a resold house is not counted; the Wayne County Register of Deeds is the record.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
