#!/usr/bin/env python3
"""NJ whale dossiers: every Detroit parcel held by the New Jersey LLC families that own the most blighted Detroit houses, from the City of Detroit's
open data (read-only; the same polite client, generic User-Agent and ArcGIS services as scripts/detroit_blight_demo_engine.py; nothing is sent to anyone).

For each family the script finds every parcel in the Assessor's parcel_file_current layer whose taxpayer name matches the family's name pattern(s) (basis NAME) or
whose taxpayer mailing street is the family's known mailing address (basis MAIL: a shared address can belong to a different owner, so the owner name is always
printed and a MAIL-only row is labeled as such), then adds the unpaid "Responsible by Default" blight tickets (since 2021-01-01, the same rule as the main engine)
on each parcel. One row per parcel: address, ZIP, parcel ID, unpaid ticket count and dollars, assessed value, living area, year built, last recorded sale date and
price (the Assessor's layer keeps only the LAST sale per parcel, so "buys" counted here are parcels whose last sale is recent, never a full purchase history), and the
entity name to type into the two registries. The registry links go to each state's own search page; neither has a stable deep link, so the exact name is printed
beside them.

Printed output redacts anyone who is not an entity (an individual's name is replaced by "[individual]"). Nothing here is legal advice, a title search or proof of
ownership: the Assessor's taxpayer field is the bill-to name, not the deed. Verify a deed with the Wayne County Register of Deeds and the entity with LARA / NJ DORES
before any approach.

    python scripts/nj_whale_dossiers.py --run [--family VFMT ...] [--csv PATH] [--refresh]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import detroit_blight_demo_engine as eng  # noqa: E402  (the same fetcher, filters and field list)

LARA_URL = "https://mibusinessregistry.lara.state.mi.us/search/business"                  # Michigan LARA Business Registry: search by entity name (replaced the retired cofs.lara.state.mi.us on 2026-11-27)
NJ_DORES_URL = "https://www.njportal.com/DOR/BusinessNameSearch/Search/BusinessName"      # NJ Division of Revenue and Enterprise Services business-name search
OUT_DIR = ROOT / "data" / "detroit"
FIELDS = eng.PARCEL_FIELDS
MAIL_FILE = OUT_DIR / "whale_mail_streets.json"          # LOCAL, git-ignored: {"<FAMILY KEY>": ["<street-number street-name prefix>"], ...}. A taxpayer mailing street can be somebody's home, so it never ships in the public repository.


@dataclass(frozen=True)
class Family:
    key: str
    label: str
    name_patterns: tuple[str, ...]            # SQL LIKE fragments on UPPER(taxpayer_1 / taxpayer_2), e.g. "VFMT"
    mail_streets: tuple[str, ...]             # taxpayer_address prefixes (UPPER) that tie a parcel to the family's address
    registry_names: tuple[str, ...]           # what to type into LARA / NJ DORES
    nj_town: str
    nj_zips: tuple[str, ...]
    claim: str                                # what the operator was told, printed beside the verified count, never asserted
    name_regex: str = ""                      # the same patterns as a Python regex, to re-check rows client-side

    def regex(self) -> re.Pattern[str]:
        return re.compile(self.name_regex or "|".join(re.escape(p) for p in self.name_patterns))


FAMILIES: tuple[Family, ...] = (
    Family("VFMT", "VFMT Realty Investment Group LLC", ("VFMT", "VFTM", "VMFT"), (), ("VFMT Realty Investment Group LLC", "VFMT Realty Investments Group LLC"),
           "Woodbridge Twp / Colonia", ("07067", "07095"), "15 blighted parcels, $38,030 unpaid + '109 Detroit buys' (operator's figures)",
           name_regex=r"VFMT|VFTM|VMFT"),
    Family("UMBERTO", "Via Umberto I LLC", ("VIA UMBERTO",), (), ("Via Umberto I LLC",), "Woodbridge Twp / Colonia", ("07067",),
           "8 blighted parcels, $17,422 unpaid + '20 cash buys' (operator's figures)",
           name_regex=r"\bVIA\s+UMBERTO\b"),            # never a bare UMBERTO: "HUMBERTO" / "UMBERTO" are first names of unrelated individual owners
    Family("RUPA", "Rupa Investments LLC", ("RUPA INVEST",), (), ("Rupa Investments LLC",), "Manalapan", ("07726",),
           "8 blighted parcels, $28,808 unpaid (operator's figures)", name_regex=r"\bRUPA\s+INVEST"),
    Family("NEWMILFORD", "Bonjour LLC / Brazi Realty LLC / Venice Realty LLC", ("BONJOUR", "BRAZI REALTY", "VENICE REALTY"), (),
           ("Bonjour LLC", "Brazi Realty LLC", "Venice Realty LLC"), "New Milford", ("07646",), "6 blighted parcels, $9,400 unpaid (operator's figures)",
           name_regex=r"\bBONJOUR\b|\bBRAZI\s+REALTY\b|\bVENICE\s+REALTY\b"),
    Family("GRAND", "Grand Detroit Property / Det Seven Point Two", ("SEVEN POINT TWO", "GRAND DETROIT PROP"), (),
           ("Det Seven Point Two LLC", "SBDC Detroit Seven Point Two LLC", "Grand Detroit Property"), "Tenafly", ("07670",),
           "'Grand Detroit Property / Det Seven Point Two', all parcels (operator's wording; the name 'Grand Detroit Property' is checked, not assumed)",
           name_regex=r"SEVEN\s+POINT\s+TWO|GRAND\s+DETROIT\s+PROP"),
)


@dataclass
class Row:
    family: str
    parcel_id: str
    address: str
    zip_code: str
    owner_name: str
    owner_2: str
    basis: str                       # NAME / MAIL / BOTH
    mailing: str
    mailing_state: str
    tickets: int = 0
    balance: float = 0.0
    assessed: float | None = None
    floor_area: float | None = None
    year_built: int | None = None
    sale_date: str = ""
    sale_price: float | None = None
    prop_class: str = ""
    tax_status: str = ""


def load_families(mail: dict[str, Iterable[str]] | None = None, path: Path | None = None) -> tuple[Family, ...]:
    """FAMILIES with each family's mailing-street prefixes filled in from the local, git-ignored MAIL_FILE (or the `mail` mapping a test passes). Without it a family is
    matched by owner name only: the dossier is still correct, it just cannot add the parcels that only share the mailing address."""
    import dataclasses
    if mail is None:
        try:
            mail = json.loads((path or MAIL_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            mail = {}
    return tuple(dataclasses.replace(f, mail_streets=tuple(str(x).upper() for x in (mail or {}).get(f.key, ()))) for f in FAMILIES)


def _epoch_date(v: Any) -> str:
    if v in (None, ""):
        return ""
    try:
        return datetime.fromtimestamp(float(v) / 1000.0, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return str(v)[:10]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f else None


def _like(field_name: str, pattern: str) -> str:
    return f"UPPER({field_name}) LIKE '%{pattern.replace(chr(39), chr(39) * 2)}%'"


def where_for(fam: Family) -> str:
    """The server-side filter: any name pattern on either taxpayer field, or the family's mailing street."""
    parts = [_like("taxpayer_1", p) for p in fam.name_patterns] + [_like("taxpayer_2", p) for p in fam.name_patterns]
    parts += [f"UPPER(taxpayer_address) LIKE '{m.replace(chr(39), chr(39) * 2)}%'" for m in fam.mail_streets]
    return "(" + " OR ".join(parts) + ")"


def classify_basis(fam: Family, rec: dict[str, Any]) -> str:
    names = f"{rec.get('taxpayer_1') or ''} {rec.get('taxpayer_2') or ''}".upper()
    by_name = bool(fam.regex().search(names))
    addr = (rec.get("taxpayer_address") or "").upper()
    by_mail = any(addr.startswith(m) for m in fam.mail_streets)
    return "BOTH" if by_name and by_mail else "NAME" if by_name else "MAIL" if by_mail else ""


def redact(name: str | None, name_2: str | None = None) -> str:
    """An entity's name prints; anyone else is "[individual]" (estates / trusts print as such)."""
    kind = eng.owner_kind(name, name_2)
    if kind in ("LLC", "GOV", "LENDER"):
        return (name or "").strip()
    if kind == "ESTATE":
        return "[estate / trust]"
    return "[individual]"


def to_row(fam: Family, rec: dict[str, Any]) -> Row | None:
    basis = classify_basis(fam, rec)
    if not basis:
        return None
    mailing = ", ".join(x for x in ((rec.get("taxpayer_address") or "").strip(), (rec.get("taxpayer_city") or "").strip(), (rec.get("taxpayer_state") or "").strip(),
                                    (rec.get("taxpayer_zip_code") or "").strip()) if x)
    return Row(family=fam.key, parcel_id=rec.get("parcel_id") or "", address=(rec.get("address") or "").strip(), zip_code=(rec.get("zip_code") or "").strip(),
               owner_name=(rec.get("taxpayer_1") or "").strip(), owner_2=(rec.get("taxpayer_2") or "").strip(), basis=basis, mailing=mailing,
               mailing_state=(rec.get("taxpayer_state") or "").strip().upper(), assessed=_num(rec.get("amt_assessed_value")),
               floor_area=_num(rec.get("total_floor_area") or rec.get("total_square_footage")), year_built=int(rec["year_built"]) if _num(rec.get("year_built")) else None,
               sale_date=_epoch_date(rec.get("sale_date")), sale_price=_num(rec.get("amt_sale_price")),
               prop_class=(rec.get("property_class_description") or rec.get("property_class") or "").strip(), tax_status=(rec.get("tax_status_description") or "").strip())


def fetch_family(fx: Any, fam: Family) -> list[Row]:
    recs = fx.query("parcels", {"where": where_for(fam), "outFields": FIELDS, "orderByFields": "parcel_id"})
    rows = [r for r in (to_row(fam, rec) for rec in recs) if r]
    seen: set[str] = set()
    out = []
    for r in rows:
        if r.parcel_id in seen:
            continue
        seen.add(r.parcel_id)
        out.append(r)
    return out


def fetch_tickets(fx: Any, parcel_ids: list[str], since: str = "2021-01-01", dispositions: Iterable[str] = eng.DEFAULT_DISPOSITIONS) -> dict[str, dict[str, Any]]:
    """parcel_id -> {tickets, balance} for unpaid default-judgment blight tickets (the main engine's rule), asked only about these parcels."""
    out: dict[str, dict[str, Any]] = {}
    for part in eng.chunks(sorted(set(parcel_ids)), 120):
        where = (f"parcel_id IN ({eng._in_list(part)}) AND disposition IN ({eng._in_list(dispositions)}) AND amt_balance_due>0 "
                 f"AND ticket_issued_date >= DATE '{since}'")
        rows = fx.query("tickets", {"where": where, "outFields": "parcel_id,amt_balance_due,ticket_issued_date,zip_code", "orderByFields": "OBJECTID"})
        for pid, agg in eng.aggregate_tickets(rows, "").items():
            out[pid] = {"tickets": agg["tickets"], "balance": agg["balance"]}
    return out


def attach_tickets(rows: list[Row], tix: dict[str, dict[str, Any]]) -> None:
    for r in rows:
        t = tix.get(r.parcel_id)
        r.tickets, r.balance = (int(t["tickets"]), float(t["balance"])) if t else (0, 0.0)


def summarize(rows: list[Row], today: date | None = None) -> dict[str, Any]:
    """Counts that can be proven from the rows: parcels, parcels with unpaid tickets, ticket dollars, and parcels whose LAST recorded sale falls in each window."""
    today = today or date.today()

    def within(days: int) -> int:
        n = 0
        for r in rows:
            try:
                if r.sale_date and (today - date.fromisoformat(r.sale_date)).days <= days:
                    n += 1
            except ValueError:
                continue
        return n

    blighted = [r for r in rows if r.tickets > 0]
    prices = [r.sale_price for r in rows if r.sale_price]
    zips: dict[str, int] = {}
    for r in rows:
        zips[r.zip_code] = zips.get(r.zip_code, 0) + 1
    owner_names = sorted({r.owner_name.upper() for r in rows if r.owner_name})
    return {"parcels": len(rows), "blighted_parcels": len(blighted), "unpaid_tickets": sum(r.tickets for r in rows), "unpaid_dollars": round(sum(r.balance for r in rows), 2),
            "name_basis": sum(1 for r in rows if r.basis in ("NAME", "BOTH")), "mail_only": sum(1 for r in rows if r.basis == "MAIL"),
            "last_sale_within_365d": within(365), "last_sale_within_730d": within(730), "last_sale_with_price": len(prices),
            "median_last_price": round(statistics.median(prices)) if prices else None, "assessed_total": round(sum(r.assessed or 0 for r in rows)),
            "zips": dict(sorted(zips.items(), key=lambda kv: -kv[1])), "owner_name_variants": owner_names}


def _money(v: float | None) -> str:
    return "" if v in (None, 0) else f"${v:,.0f}"


def render_family(fam: Family, rows: list[Row], summary: dict[str, Any]) -> str:
    lines = [f"\n{'=' * 110}\nFAMILY {fam.key}: {fam.label}   (NJ mailing: {fam.nj_town} {'/'.join(fam.nj_zips)})", f"  What you were told: {fam.claim}",
             f"  What the Assessor + ticket layers show today: {summary['parcels']} parcels on file ({summary['name_basis']} matched by owner name, {summary['mail_only']} by mailing address only); "
             f"{summary['blighted_parcels']} with unpaid default blight tickets since 2021 = {summary['unpaid_tickets']} tickets, ${summary['unpaid_dollars']:,.0f} unpaid; "
             f"last recorded sale inside 365 days: {summary['last_sale_within_365d']}, inside 730 days: {summary['last_sale_within_730d']}; assessed total ${summary['assessed_total']:,.0f} (Michigan assessed = about 50% of market)."]
    lines.append("  Owner-name variants on file (entities only; one row per distinct spelling): " + "; ".join(n for n in summary["owner_name_variants"] if eng.owner_kind(n) != "INDIVIDUAL") or "(none)")
    lines.append(f"  Registry: MI LARA {LARA_URL}   |   NJ DORES {NJ_DORES_URL}   | search each name: " + " / ".join(fam.registry_names))
    hdr = f"  {'Address':<24}{'ZIP':<7}{'Parcel ID':<15}{'Tix':>4} {'Unpaid':>9} {'Assessed':>10} {'SqFt':>6} {'Built':>6}  {'Last sale':<11}{'Price':>10}  {'Basis':<5} Owner on file"
    lines.append(hdr)
    for r in sorted(rows, key=lambda x: (-x.tickets, x.zip_code, x.address)):
        lines.append(f"  {r.address[:23]:<24}{r.zip_code:<7}{r.parcel_id:<15}{r.tickets:>4} {_money(r.balance):>9} {_money(r.assessed):>10} {int(r.floor_area or 0) or '':>6} "
                     f"{r.year_built or '':>6}  {r.sale_date:<11}{_money(r.sale_price):>10}  {r.basis:<5} {redact(r.owner_name, r.owner_2)[:42]}")
    return "\n".join(lines)


def write_csv(rows: list[Row], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["family", "parcel_id", "address", "zip", "basis", "owner_name", "owner_2", "mailing", "tickets", "unpaid", "assessed", "floor_area", "year_built", "sale_date", "sale_price", "class", "tax_status"]
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for r in rows:
            w.writerow([r.family, r.parcel_id, r.address, r.zip_code, r.basis, r.owner_name, r.owner_2, r.mailing, r.tickets, round(r.balance, 2), r.assessed or "", r.floor_area or "",
                        r.year_built or "", r.sale_date, r.sale_price or "", r.prop_class, r.tax_status])
    path.chmod(0o600)
    return path


def build(fx: Any, families: Iterable[Family], log: Callable[[str], None] = lambda s: None, since: str = "2021-01-01") -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for fam in families:
        rows = fetch_family(fx, fam)
        log(f"  {fam.key}: {len(rows)} parcels")
        attach_tickets(rows, fetch_tickets(fx, [r.parcel_id for r in rows], since))
        out[fam.key] = {"family": fam, "rows": rows, "summary": summarize(rows)}
    return out


def clusters(res: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Families that share a mailing street are one cluster (VFMT and Via Umberto I share one mailing street): unique parcels, tickets and dollars once."""
    groups: dict[str, list[str]] = {}
    for key, item in res.items():
        for m in item["family"].mail_streets:
            groups.setdefault(m, []).append(key)
    out = []
    for mail, keys in groups.items():
        if len(keys) < 2:
            continue
        seen: dict[str, Row] = {}
        for k in keys:
            for r in res[k]["rows"]:
                seen.setdefault(r.parcel_id, r)
        rows = list(seen.values())
        out.append({"mail": mail, "families": keys, "summary": summarize(rows), "rows": rows})
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--family", nargs="*", help="only these family keys (" + ", ".join(f.key for f in FAMILIES) + ")")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--csv", default=None)
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    fams = [f for f in load_families() if not args.family or f.key in {k.upper() for k in args.family}]
    fx = eng.Fetcher(cache_hours=0.0 if args.refresh else 12.0)
    started = time.time()
    try:
        res = build(fx, fams, log=lambda s: print(s, file=sys.stderr, flush=True))
    except eng.Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    allrows: list[Row] = []
    print(eng.LIEN_NOTE)
    for key, item in res.items():
        print(render_family(item["family"], item["rows"], item["summary"]))
        allrows.extend(item["rows"])
    for c in clusters(res):
        sm = c["summary"]
        print(f"\nCLUSTER at '{c['mail'].title()}' ({' + '.join(c['families'])} share one mailing address): {sm['parcels']} UNIQUE parcels, {sm['blighted_parcels']} with unpaid default blight tickets, "
              f"{sm['unpaid_tickets']} tickets, ${sm['unpaid_dollars']:,.0f} unpaid; last recorded sale inside 365 days: {sm['last_sale_within_365d']}, inside 730 days: {sm['last_sale_within_730d']}; "
              f"top ZIPs {dict(list(sm['zips'].items())[:5])}")
    path = write_csv(allrows, Path(args.csv) if args.csv else OUT_DIR / f"nj_whales_{date.today():%Y%m%d}.csv")
    print(f"\n{len(allrows)} parcels in {len(res)} families; {fx.requests} requests in {time.time() - started:.0f}s; full local CSV with owner names (git-ignored, chmod 600): {path}")
    print("Not a title search or proof of ownership: the taxpayer field is the bill-to name. Verify with the Wayne County Register of Deeds, MI LARA and NJ DORES before any approach.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
