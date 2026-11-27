#!/usr/bin/env python3
"""Detroit blight + demolition + parcel-owner engine (read-only research; it contacts no one and sends nothing).

Joins three City of Detroit Open Data ArcGIS Feature Services (public records, no key):
  * City of Detroit Demolition Pipeline   (city_demolition_pipeline)  -> demolition not yet under contract
  * Blight Tickets                        (blight_tickets)            -> default judgments with an unpaid balance
  * Parcels (Current)                     (parcel_file_current)       -> owner, taxpayer mailing address, class, year built, floor area
then drops city / land-bank / government / lender-owned parcels, parcels already demolished or under a demolition contract, and
anything that is not an improved one-to-four-family residential parcel, and ranks what is left on a 100-point fast-cash distress score.

Access rules (CLAUDE.md "Data-source access rules"): the services live on services2.arcgis.com (the portal host data.detroitmi.gov sets
`Crawl-delay: 60` for its own pages and is never requested here); every request goes through `core.http.PoliteSession` (per-host interval,
retries, disk cache) with a generic User-Agent; a host that refuses (403 / 429 after retries) stops the run; nothing is worked around.

Filters added 2026-11-27: RealToken / RealT entities are excluded outright (an operator-reported court-supervised proceeding over hundreds of their parcels:
nothing closes in December; unverified by this code, so it is a config list, `EXCLUDED_OWNERS`); an EMERGENCY demolition is tagged `LOT_VALUE_ONLY` and kept out of
the ranked rehab list (the City is tearing the structure down on its own schedule and a seller cannot defer it: only the lot has value); every parcel whose taxpayer
mailing state is NJ is printed in its own `NJ_TO_DETROIT` table (the operator is in New Jersey: those owners can be reached by letter or phone from here).

LIENS (statute text read on legislature.mi.gov, current through PA 114 of 2026): MCL 117.4r lets a city obtain a lien on the parcel for an unpaid blight fine (30+ days past
due) by RECORDING the final order with the county register of deeds; it is effective on recording and expires 10 years after recording unless an action to enforce it is
started; it is not automatic, and a principal-residence-exempt parcel can't be foreclosed for blight fines alone. MCL 141.121(3) lets water / sewer charges delinquent 6+
months be certified to the tax roll as a lien (a tenant-notice exception exists); whether DWSD uses it on a given parcel is a title question. NEITHER shows in this data:
order a title search, and every contract must require the seller to pay off recorded liens at closing.

Output hygiene: this repository is public. Individuals' names are never printed or stored in tracked files; the printed table shows LLC /
corporation names (a free Michigan LARA lookup resolves them) and parcel ids, and the git-ignored CSV in data/detroit/ keeps the full owner
and mailing address for the operator's own use. First contact with an individual owner is a letter (FRFPA / Michigan rules; the sender never
e-mails these); a Michigan principal who resells more than the statutory number of properties needs a license, see engine/mi_deal_counter.py.

    python scripts/detroit_blight_demo_engine.py --run [--top 40] [--refresh] [--csv PATH]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BASE = "https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services"
LAYERS = {
    "pipeline": "city_demolition_pipeline",
    "contracted": "city_contracted_demolitions",
    "completed": "city_completed_demolitions",
    "tickets": "blight_tickets",
    "parcels": "parcel_file_current",
}
GENERIC_UA = "detroit-opendata-research/1.0 (public records research)"
OUT_DIR = ROOT / "data" / "detroit"

TARGET_ZIPS = ("48219", "48228", "48227", "48224", "48234", "48235", "48238", "48221", "48223", "48212", "48204", "48205")
LIQUID_ZIPS = frozenset({"48219", "48228", "48227", "48224", "48235", "48221", "48223", "48234", "48238"})
DEFAULT_DISPOSITIONS = ("Responsible by Default", "Responsible - Compl/Adj by Default")

# Owners nothing can be closed with in December. Operator-reported, NOT verified by this code: RealToken / RealT entities are the subject of a Wayne County Circuit Court
# proceeding with a court-appointed special fiduciary over roughly 700 homes and hundreds of lis pendens. Remove an entry only after an attorney says it is closable.
EXCLUDED_OWNERS = (("RealToken / RealT (court-supervised proceeding, operator-reported)", re.compile(r"\bREAL\s*TOKEN\b|\bREALTOKEN\b|\bREAL\s?T\b|\bREALT\b")),)
LIEN_NOTE = ("LIENS: a blight fine becomes a lien only when the City RECORDS the order (MCL 117.4r: after 30+ days unpaid; effective on recording; expires 10 years after "
             "recording unless enforced; a principal-residence-exempt parcel can't be foreclosed for blight fines alone). Water / sewer charges 6+ months late MAY be certified to the "
             "tax roll as a lien (MCL 141.121(3)). Neither shows in this data: order a title search, and every contract must require the SELLER to pay recorded liens off at closing.")
_GROUP_DATE = re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})")

POINTS = {"pipeline": 30, "absentee": 25, "tickets": 20, "zip": 15, "llc": 10}
MIN_TICKETS = 3
MIN_BALANCE = 1500.0

PARCEL_FIELDS = ("parcel_id,address,zip_code,taxpayer_1,taxpayer_2,taxpayer_address,taxpayer_city,taxpayer_state,taxpayer_zip_code,"
                 "property_class,property_class_description,tax_status_description,amt_assessed_value,amt_taxable_value,"
                 "year_built,total_floor_area,total_square_footage,is_improved,num_buildings,use_code_description,sale_date,amt_sale_price,"
                 "street_number,street_name")

# -- owner classification ------------------------------------------------------------------------------------------------------
_GOV = re.compile(r"\b(CITY OF DETROIT|DETROIT LAND BANK|LAND BANK|DLBA|WAYNE COUNTY|COUNTY OF WAYNE|STATE OF MICHIGAN|MICHIGAN STATE|"
                  r"DETROIT PUBLIC SCHOOLS|DETROIT HOUSING|HOUSING COMMISSION|DETROIT BUILDING AUTHORITY|DWSD|WATER AND SEWERAGE|"
                  r"UNITED STATES|U S A|USA|SECRETARY OF HOUSING|HUD|HOUSING AND URBAN|DEPARTMENT OF|DEPT OF|AUTHORITY|MUNICIPAL|"
                  r"BOARD OF EDUCATION|SCHOOL DISTRICT|DETROIT EDC|ECONOMIC DEVELOPMENT)\b")
_LENDER = re.compile(r"\b(FEDERAL NATIONAL|FANNIE MAE|FREDDIE MAC|FEDERAL HOME LOAN|BANK|MORTGAGE|MTG|SAVINGS|CREDIT UNION|"
                     r"WELLS FARGO|NATIONSTAR|OCWEN|CITIMORTGAGE|LOANCARE|SERVICING|TRUSTEE FOR|AS TRUSTEE)\b")
_ENTITY = re.compile(r"\b(LLC|L\.?L\.?C\.?|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|L\.?P\.?|LLP|CO|COMPANY|PROPERTIES|PROPERTY|HOLDINGS?|"
                     r"INVESTMENTS?|INVESTORS?|REALTY|REAL ESTATE|VENTURES?|ENTERPRISES?|PARTNERS|GROUP|CAPITAL|HOMES|MANAGEMENT|"
                     r"FUND|ASSOCIATES|DEVELOPMENT|ACQUISITIONS?|EQUITY|RENTALS?|HOUSING|REI)\b")
_ESTATE = re.compile(r"\b(TRUST|ESTATE|HEIRS|ET AL|DECEASED|LIVING TRUST|REVOCABLE|TRUSTEE|TR)\b")
_STREET_SUFFIX = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD", "COURT": "CT", "PLACE": "PL", "LANE": "LN"}


def owner_kind(name1: str | None, name2: str | None = None) -> str:
    """GOV / LENDER / LLC / ESTATE / INDIVIDUAL / UNKNOWN. Government and lender-owned parcels are not our market."""
    text = f"{name1 or ''} {name2 or ''}".upper().replace(",", " ").replace(".", " ")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "UNKNOWN"
    if _GOV.search(text):
        return "GOV"
    if _LENDER.search(text):
        return "LENDER"
    if _ENTITY.search(text):
        return "LLC"
    if _ESTATE.search(text):
        return "ESTATE"
    return "INDIVIDUAL"


def excluded_owner(name1: str | None, name2: str | None = None) -> str | None:
    """The reason this owner is off the list (a proceeding nothing can close through), or None."""
    text = f"{name1 or ''} {name2 or ''}".upper().replace(",", " ").replace(".", " ")
    for reason, pat in EXCLUDED_OWNERS:
        if pat.search(text):
            return reason
    return None


def group_date(group: str | None) -> str:
    """The date in a contract-group name ("Emergency 10.15.2026 A" -> 2026-10-15), "" when it has none."""
    m = _GROUP_DATE.search(str(group or ""))
    if not m:
        return ""
    try:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
    except ValueError:
        return ""


def norm_street(text: str | None) -> str:
    words = re.sub(r"[^A-Z0-9 ]", " ", (text or "").upper()).split()
    return " ".join(_STREET_SUFFIX.get(w, w) for w in words)


def mailing_class(parcel: dict[str, Any]) -> tuple[str, str]:
    """(kind, label): OUT_OF_STATE / MI_ABSENTEE (a Michigan city other than Detroit) / LOCAL_LANDLORD (Detroit mailing, another address) /
    OWNER_OCCUPIED (taxpayer address is the property) / UNKNOWN."""
    state = (parcel.get("taxpayer_state") or "").strip().upper()
    city = (parcel.get("taxpayer_city") or "").strip().upper()
    addr = norm_street(parcel.get("taxpayer_address"))
    prop = norm_street(parcel.get("address"))
    if addr and prop and (addr == prop or addr.startswith(prop) or prop.startswith(addr)):
        return "OWNER_OCCUPIED", "taxpayer address is the property"
    if not state and not city:
        return "UNKNOWN", "no mailing address on record"
    if state and state != "MI":
        return "OUT_OF_STATE", f"{city.title()}, {state}"
    if city and city != "DETROIT":
        return "MI_ABSENTEE", f"{city.title()}, MI"
    return "LOCAL_LANDLORD", f"{city.title() or 'Detroit'}, {state or 'MI'}"


# -- scoring ---------------------------------------------------------------------------------------------------------------------
@dataclass
class Target:
    parcel_id: str
    address: str
    zip_code: str
    in_pipeline: bool = False
    emergency_demo: bool = False
    commercial_demo: bool = False
    tickets: int = 0
    balance: float = 0.0
    owner_kind: str = "UNKNOWN"
    owner_name: str = ""
    mailing_kind: str = "UNKNOWN"
    mailing_label: str = ""
    mailing_address: str = ""
    mailing_city: str = ""
    mailing_state: str = ""
    mailing_zip: str = ""
    demo_group: str = ""
    track: str = "REHAB_OR_RESELL"                       # LOT_VALUE_ONLY for an emergency demolition (the City tears it down on its own schedule)
    year_built: int | None = None
    floor_area: float | None = None
    assessed: float | None = None
    last_sale: str = ""
    score: int = 0
    reasons: list[str] = field(default_factory=list)


def score(t: Target, liquid_zips: Iterable[str] = LIQUID_ZIPS) -> Target:
    """The 100-point fast-cash distress score (30 pipeline + 25 absentee + 20 tickets + 15 liquid ZIP + 10 entity owner)."""
    pts, why = 0, []
    if t.in_pipeline:
        pts += POINTS["pipeline"]
        why.append("demolition pipeline (not yet contracted)")
    if t.mailing_kind in ("OUT_OF_STATE", "MI_ABSENTEE"):
        pts += POINTS["absentee"]
        why.append(("out-of-state" if t.mailing_kind == "OUT_OF_STATE" else "non-Detroit Michigan") + f" owner mailing ({t.mailing_label})")
    if t.tickets >= MIN_TICKETS or t.balance >= MIN_BALANCE:
        pts += POINTS["tickets"]
        why.append(f"{t.tickets} unpaid default ticket{'s' if t.tickets != 1 else ''}, ${t.balance:,.0f}")
    if t.zip_code in set(liquid_zips):
        pts += POINTS["zip"]
        why.append(f"high-liquidity ZIP {t.zip_code}")
    if t.owner_kind == "LLC":
        pts += POINTS["llc"]
        why.append("entity owner (free LARA lookup)")
    t.score, t.reasons = pts, why
    return t


def eligible_parcel(p: dict[str, Any]) -> tuple[bool, str]:
    """Privately owned, improved one-to-four-family residential parcels only."""
    if str(p.get("property_class") or "") != "401":
        return False, f"class {p.get('property_class')} ({p.get('property_class_description')})"
    if not (p.get("is_improved") or (p.get("num_buildings") or 0) >= 1):
        return False, "not improved"
    why_out = excluded_owner(p.get("taxpayer_1"), p.get("taxpayer_2"))
    if why_out:
        return False, f"owner excluded: {why_out}"
    kind = owner_kind(p.get("taxpayer_1"), p.get("taxpayer_2"))
    if kind in ("GOV", "LENDER"):
        return False, f"owner is {kind.lower()}"
    if kind == "UNKNOWN":
        return False, "no owner on record"
    return True, ""


# -- the HTTP layer (polite, cached; a refusal stops the run) --------------------------------------------------------------------
class Refused(RuntimeError):
    pass


class Fetcher:
    """`query(layer, params)` -> list of attribute dicts (pages through resultOffset). Tests replace this with a fake."""

    def __init__(self, *, min_interval: float = 1.5, cache_hours: float = 12.0, session=None):
        if session is None:
            from core.http import PoliteSession
            session = PoliteSession(min_interval=min_interval, cache_ttl_hours=cache_hours)
            session.session.headers["User-Agent"] = GENERIC_UA          # never the operator's contact details
        self.session = session
        self.requests = 0

    def _post(self, layer: str, params: dict[str, Any]) -> dict[str, Any]:
        from core.http import FetchError
        url = f"{BASE}/{LAYERS[layer]}/FeatureServer/0/query"
        self.requests += 1
        try:
            resp = self.session.post(url, data={**params, "f": "json"})
        except FetchError as exc:
            if exc.status in (401, 403, 429):
                raise Refused(f"{url} refused ({exc.status}); stopping, nothing is worked around") from exc
            raise
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"{layer}: {data['error'].get('message')} {data['error'].get('details')}")
        return data

    def query(self, layer: str, params: dict[str, Any], *, max_rows: int | None = None, page: int = 1000) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        offset = 0
        while True:
            data = self._post(layer, {**params, "returnGeometry": "false", "resultOffset": offset,
                                      "resultRecordCount": min(page, (max_rows - len(rows)) if max_rows else page)})
            got = [f["attributes"] for f in data.get("features", [])]
            rows.extend(got)
            if not got or not data.get("exceededTransferLimit") or (max_rows and len(rows) >= max_rows):
                return rows
            offset += len(got)


def _in_list(values: Iterable[str]) -> str:
    return ",".join("'" + str(v).replace("'", "''") + "'" for v in values)


def chunks(seq: list[Any], n: int) -> Iterable[list[Any]]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


# -- the pipeline ----------------------------------------------------------------------------------------------------------------
@dataclass
class Config:
    zips: tuple[str, ...] = TARGET_ZIPS
    liquid_zips: frozenset[str] = LIQUID_ZIPS
    blight_since: str = "2021-01-01"
    dispositions: tuple[str, ...] = DEFAULT_DISPOSITIONS
    parcel_chunk: int = 150
    top: int = 40


def aggregate_tickets(rows: Iterable[dict[str, Any]], zip_code: str) -> dict[str, dict[str, Any]]:
    """Raw ticket rows -> {parcel_id: {tickets, balance, zip}} (only rows with an unpaid balance count)."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        pid, bal = r.get("parcel_id"), float(r.get("amt_balance_due") or 0.0)
        if not pid or bal <= 0:
            continue
        cur = out.setdefault(pid, {"tickets": 0, "balance": 0.0, "zip": zip_code})
        cur["tickets"] += 1
        cur["balance"] += bal
    return out


def fetch_ticket_stats(fx: Fetcher, cfg: Config, log: Callable[[str], None] = lambda s: None) -> dict[str, dict[str, Any]]:
    """parcel_id -> {tickets, balance, zip} from the unpaid default judgments of each target ZIP. The server-side group-by + sort is too heavy for
    the service (55 s, then a 400), so raw rows are paged (ticket id order, three fields) and summed here; three ZIPs at a time, and the polite
    client still spaces every request to the host."""
    from concurrent.futures import ThreadPoolExecutor

    def one(z: str) -> tuple[str, dict[str, dict[str, Any]]]:
        where = (f"zip_code='{z}' AND disposition IN ({_in_list(cfg.dispositions)}) AND amt_balance_due>0 AND parcel_id IS NOT NULL "
                 f"AND ticket_issued_date >= DATE '{cfg.blight_since}'")
        rows = fx.query("tickets", {"where": where, "outFields": "parcel_id,amt_balance_due,ticket_issued_date,zip_code", "orderByFields": "OBJECTID"})
        agg = aggregate_tickets(rows, z)
        log(f"  tickets {z}: {len(rows)} unpaid default tickets on {len(agg)} parcels")
        return z, agg

    out: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for _z, agg in pool.map(one, cfg.zips):
            out.update(agg)
    return out


def fetch_parcels(fx: Fetcher, ids: list[str], cfg: Config) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for part in chunks(sorted(set(ids)), cfg.parcel_chunk):
        for r in fx.query("parcels", {"where": f"parcel_id IN ({_in_list(part)})", "outFields": PARCEL_FIELDS}):
            out[r["parcel_id"]] = r
    return out


def demolished_ids(fx: Fetcher, ids: list[str], cfg: Config, contracted: Iterable[str] = ()) -> set[str]:
    """Parcels already demolished (the 32,000-row completed layer, asked only about `ids`, in chunks) or under a demolition contract (the whole 6-row
    contracted layer is already in hand)."""
    ids_set = set(ids)
    done = ids_set & set(contracted)
    for part in chunks(sorted(ids_set), cfg.parcel_chunk):
        for r in fx.query("completed", {"where": f"parcel_id IN ({_in_list(part)})", "outFields": "parcel_id"}):
            done.add(r["parcel_id"])
    return done


def build(fx: Fetcher, cfg: Config, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    pipeline = {r["parcel_id"]: r for r in fx.query("pipeline", {"where": "1=1", "outFields": "*"}) if r.get("parcel_id")}
    contracted = {r["parcel_id"] for r in fx.query("contracted", {"where": "1=1", "outFields": "parcel_id"}) if r.get("parcel_id")}
    log(f"demolition pipeline: {len(pipeline)} cases ({len(contracted)} already under contract)")
    stats = fetch_ticket_stats(fx, cfg, log)
    over = {pid for pid, v in stats.items() if v["tickets"] >= MIN_TICKETS or v["balance"] >= MIN_BALANCE}       # under both thresholds a parcel can't earn the ticket points
    log(f"{len(stats)} parcels with an unpaid default balance, {len(over)} over the thresholds ({MIN_TICKETS}+ tickets or ${MIN_BALANCE:,.0f}+)")
    ids = sorted(over | set(pipeline))
    log(f"candidate parcels: {len(ids)}; joining the Assessor layer")
    parcels = fetch_parcels(fx, ids, cfg)
    dropped: dict[str, int] = defaultdict(int)
    survivors: list[Target] = []
    for pid in ids:
        p = parcels.get(pid)
        if not p:
            dropped["no parcel record"] += 1
            continue
        ok, why = eligible_parcel(p)
        if not ok:
            dropped[why.split(" (")[0]] += 1
            continue
        pipe = pipeline.get(pid)
        if pipe and (pid in contracted or pipe.get("is_commercial_demolition") in ("Yes", "Y", "TRUE", "true")):
            dropped["pipeline case contracted / commercial"] += 1
            pipe = None
        st = stats.get(pid, {})
        mk, ml = mailing_class(p)
        mailing = ", ".join(x for x in (p.get("taxpayer_address"), p.get("taxpayer_city"), p.get("taxpayer_state"), p.get("taxpayer_zip_code")) if x)
        sale = p.get("sale_date")
        emergency = bool(pipe and (str(pipe.get("is_emergency_demolition")) in ("Yes", "Y", "TRUE", "true", "True")
                                   or str(pipe.get("demolition_contract_group") or "").strip().lower().startswith("emergency")))
        t = Target(parcel_id=pid, address=str(p.get("address") or "").title(), zip_code=str(p.get("zip_code") or (pipe or {}).get("zip_code") or st.get("zip") or ""),
                   in_pipeline=bool(pipe), emergency_demo=emergency,
                   mailing_city=str(p.get("taxpayer_city") or "").strip().title(), mailing_state=str(p.get("taxpayer_state") or "").strip().upper(),
                   mailing_zip=str(p.get("taxpayer_zip_code") or "").strip(), demo_group=str((pipe or {}).get("demolition_contract_group") or ""),
                   track="LOT_VALUE_ONLY" if emergency else "REHAB_OR_RESELL",
                   tickets=st.get("tickets", 0), balance=st.get("balance", 0.0),
                   owner_kind=owner_kind(p.get("taxpayer_1"), p.get("taxpayer_2")), owner_name=str(p.get("taxpayer_1") or ""),
                   mailing_kind=mk, mailing_label=ml, mailing_address=mailing,
                   year_built=int(p["year_built"]) if p.get("year_built") else None, floor_area=p.get("total_floor_area") or None,
                   assessed=p.get("amt_assessed_value"), last_sale=(date.fromtimestamp(sale / 1000).isoformat() if isinstance(sale, (int, float)) else str(sale or "")))
        score(t, cfg.liquid_zips)
        if not t.in_pipeline and not (t.tickets >= MIN_TICKETS or t.balance >= MIN_BALANCE):
            dropped["below the ticket threshold and not in the pipeline"] += 1
            continue
        survivors.append(t)
    # already demolished or contracted: checked only for the survivors (a few hundred ids, not the 32,000-row completed layer)
    gone = demolished_ids(fx, [t.parcel_id for t in survivors], cfg, contracted)
    dropped["already demolished / under demolition contract"] += sum(1 for t in survivors if t.parcel_id in gone)
    survivors = [t for t in survivors if t.parcel_id not in gone]
    survivors.sort(key=lambda t: (-t.score, -int(t.in_pipeline), -t.balance, -t.tickets, t.parcel_id))
    main_list = [t for t in survivors if t.track != "LOT_VALUE_ONLY"]
    return {"targets": main_list, "lot_value_only": [t for t in survivors if t.track == "LOT_VALUE_ONLY"],
            "nj": sorted((t for t in survivors if t.mailing_state == "NJ"), key=lambda t: (-t.score, -t.balance, t.parcel_id)),
            "dropped": dict(dropped), "requests": fx.requests,
            "pipeline_total": len(pipeline), "pipeline_private_open": sum(1 for t in survivors if t.in_pipeline)}


# -- output ----------------------------------------------------------------------------------------------------------------------
def display_owner(t: Target) -> str:
    if t.owner_kind == "LLC":
        return t.owner_name.title()[:34]
    return {"ESTATE": "ESTATE / TRUST (name withheld)", "INDIVIDUAL": "INDIVIDUAL (name withheld)"}.get(t.owner_kind, t.owner_kind)


def next_step(t: Target) -> str:
    if t.owner_kind == "LLC":
        return "LARA MiBusiness Registry: search the name above, read resident agent + officers (free)"
    if t.mailing_kind in ("OUT_OF_STATE", "MI_ABSENTEE"):
        return f"letter to the taxpayer mailing address ({t.mailing_label}); address is in the local CSV"
    return "letter to the taxpayer mailing address (in the local CSV); verify by parcel id"


def render_table(targets: list[Target], top: int) -> str:
    lines = []
    for i, t in enumerate(targets[:top], 1):
        sig = []
        if t.in_pipeline:
            sig.append("DEMOLITION PIPELINE" + (f" (emergency, group {t.demo_group})" if t.emergency_demo else ""))
        sig.append(f"{t.tickets} unpaid default tickets, ${t.balance:,.0f}" if t.tickets else "no default tickets")
        facts = f"{int(t.floor_area) if t.floor_area else '?'} sqft, built {t.year_built or '?'}" + (f", assessed ${int(t.assessed):,}" if t.assessed else "")
        lines += [f"{i:>2}. {t.score:>3} pts | {t.address}, Detroit {t.zip_code} | parcel {t.parcel_id}",
                  f"      signal: {'; '.join(sig)}",
                  f"      owner: {display_owner(t)} [{t.owner_kind}] | mail: {t.mailing_label or 'n/a'} [{t.mailing_kind}] | {facts}",
                  f"      next: {next_step(t)}"]
    return "\n".join(lines)


def render_lot_table(targets: list[Target]) -> str:
    """Emergency demolitions: LOT_VALUE_ONLY. The City is tearing the structure down on its own schedule; a seller cannot defer it, so only the lot has value."""
    lines = []
    for i, t in enumerate(targets, 1):
        lines += [f"{i:>2}. LOT_VALUE_ONLY | {t.address}, Detroit {t.zip_code} | parcel {t.parcel_id} | City contract group: {t.demo_group or 'n/a'}"
                  + (f" ({group_date(t.demo_group)})" if group_date(t.demo_group) else ""),
                  f"      owner: {display_owner(t)} [{t.owner_kind}] | mail: {t.mailing_label or 'n/a'} | {t.tickets} unpaid default tickets, ${t.balance:,.0f}"]
    return "\n".join(lines)


def render_nj_table(targets: list[Target]) -> str:
    """NJ_TO_DETROIT: every ranked private parcel whose taxpayer mailing state is NJ. Entity names print; an individual's name and street never do (the full mailing
    address is in the local CSV), and an individual with a New Jersey address is flagged for a Daniel's Law / do-not-mail check before any letter."""
    lines = []
    for i, t in enumerate(targets, 1):
        sig = ("EMERGENCY DEMOLITION (LOT_VALUE_ONLY); " if t.track == "LOT_VALUE_ONLY" else ("DEMOLITION PIPELINE; " if t.in_pipeline else "")) + \
              (f"{t.tickets} unpaid default tickets, ${t.balance:,.0f}" if t.tickets else "no default tickets")
        flag = "" if t.owner_kind == "LLC" else "  [individual NJ address: Daniel's Law / do-not-mail check before any letter]"
        lines += [f"{i:>2}. {t.score:>3} pts | {t.address}, Detroit {t.zip_code} | parcel {t.parcel_id}",
                  f"      {sig}",
                  f"      owner: {display_owner(t)} [{t.owner_kind}] | mailing: {t.mailing_city or 'n/a'}, NJ {t.mailing_zip}{flag}",
                  f"      {int(t.floor_area) if t.floor_area else '?'} sqft, built {t.year_built or '?'}"]
    return "\n".join(lines)


def write_csv(targets: list[Target], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = ["rank", "score", "track", "parcel_id", "address", "zip", "in_pipeline", "emergency_demo", "demo_group", "tickets", "balance", "owner_kind", "owner_name",
            "mailing_kind", "mailing_state", "mailing_city", "mailing_zip", "mailing_address", "year_built", "floor_area", "assessed", "last_sale", "reasons"]
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for i, t in enumerate(targets, 1):
            w.writerow([i, t.score, t.track, t.parcel_id, t.address, t.zip_code, int(t.in_pipeline), int(t.emergency_demo), t.demo_group, t.tickets, round(t.balance, 2),
                        t.owner_kind, t.owner_name, t.mailing_kind, t.mailing_state, t.mailing_city, t.mailing_zip, t.mailing_address, t.year_built or "", t.floor_area or "",
                        t.assessed or "", t.last_sale, "; ".join(t.reasons)])
    path.chmod(0o600)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", action="store_true", help="query data.detroitmi.gov's ArcGIS services (read-only) and rank the targets")
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--zips", nargs="*", help="override the target ZIPs")
    ap.add_argument("--refresh", action="store_true", help="ignore the 12-hour response cache")
    ap.add_argument("--blight-since", default=None, help="only tickets issued on or after this date (YYYY-MM-DD, default 2021-01-01)")
    ap.add_argument("--show-nj", action="store_true", help="print the NJ_TO_DETROIT table in full (every ranked parcel whose taxpayer mailing state is NJ)")
    ap.add_argument("--show-lot", action="store_true", help="print the LOT_VALUE_ONLY list (emergency demolitions) in full")
    ap.add_argument("--csv", default=None, help="where to write the full local CSV (default data/detroit/targets_<date>.csv, git-ignored)")
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    cfg = Config(zips=tuple(args.zips) if args.zips else TARGET_ZIPS, top=args.top, **({"blight_since": args.blight_since} if args.blight_since else {}))
    fx = Fetcher(cache_hours=0.0 if args.refresh else 12.0)
    started = time.time()
    try:
        res = build(fx, cfg, log=lambda s: print(s, file=sys.stderr, flush=True))
    except Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    path = write_csv(res["targets"] + res["lot_value_only"], Path(args.csv) if args.csv else OUT_DIR / f"targets_{date.today():%Y%m%d}.csv")
    print(LIEN_NOTE + "\n")
    print(render_table(res["targets"], cfg.top))
    if args.show_lot:
        print(f"\n=== LOT_VALUE_ONLY: {len(res['lot_value_only'])} emergency demolitions (not rehab targets) ===\n" + render_lot_table(res["lot_value_only"]))
    if args.show_nj:
        print(f"\n=== NJ_TO_DETROIT: {len(res['nj'])} ranked private parcels with a New Jersey taxpayer mailing address ===\n" + render_nj_table(res["nj"]))
    print(f"\n{len(res['targets'])} ranked privately owned rehab / resell targets + {len(res['lot_value_only'])} emergency demolitions (LOT_VALUE_ONLY) + {len(res['nj'])} with an NJ mailing address "
          f"({res['pipeline_private_open']} private cases on the demolition pipeline of {res['pipeline_total']}); "
          f"{res['requests']} requests in {time.time() - started:.0f}s; dropped: {json.dumps(res['dropped'])}; full local CSV (git-ignored): {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
