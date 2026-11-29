#!/usr/bin/env python3
"""Cleveland, OH absentee-entity distress engine (read-only research; it contacts no one and sends nothing).

Ranks privately owned, improved one-to-three-family parcels in the City of Cleveland that are owned by a company (LLC / INC / CORP / LTD / LP ...) whose
taxpayer mailing address is outside Cleveland (or outside Ohio) and that carry public evidence of distress: an active condemnation, open building-and-housing
code violations, delinquent property tax.

Sources, all free public records on the City of Cleveland open-data ArcGIS organization (services3.arcgis.com/dty2kHktVXHrqO8i), found 2026-11-29 through the
public ArcGIS item search (www.arcgis.com/sharing/rest/search, owner opendataCLE) and verified with live requests the same day:

  parcels       Parcel_Analytics_(PUBLIC_DRAFT_)/FeatureServer/0   item 44bd466d14ce4d90bc0671c524bf16c2, title "Property Insights Dataset" (layer name
                cleveland_parcels; a hosted view, Query only, maxRecordCount 2000, 162,816 parcels). THIS IS THE OPERATOR'S `property-insights` CANDIDATE: it exists,
                and it carries owner AND taxpayer mailing address AND tax-delinquency AND code-violation counts on the same row, so no county join is needed.
                Fields read (explicit list, `PARCEL_FIELDS`): parcelpin, par_addr_all, parcel_zip, ZIPCTA, Neighborhood, parcel_owner, mail_name, mail_addr_street,
                mail_unit_no, mail_city, mail_state, mail_zip, mail_country, property_class, tax_luc_description, res_bldg_count, total_res_liv_area,
                residentialYearBuilt, mostRecentYearBuilt, tax_market_total, tax_assessed_total, last_sales_amount, last_transfer_date, ownersTotalParcels,
                isCorporateOwner, isOutOfStateOwner, isCityOwned, isCityLandBank, isCountyLandBank, isTaxDelinquent, taxDelinquencyAmount, foreclosure_flag,
                cert_sold_flag, cert_pend_flag, numBuildingCodeViolations, numBuildingCodeViolationsLast6Mo. The layer also has grantor / grantee / second_owner
                columns (people's names): never requested.
  violations    Complaint_Violation_Notices/FeatureServer/0        "Issued Building Violations" (62,242 rows, 17,557 with ACTIVE_VIOLATION = Yes). Fields read:
                V_PERMIT_ID, FILE_DATE, RECORD_STATUS, ACTIVE_VIOLATION, PARCEL_NUMBER, TYPE_OF_VIOLATION, OCCUPANCY_OR_USE. PARCEL_NUMBER = parcelpin (8 digits).
  condemnations Current_Condemnations/FeatureServer/0              "Active Condemnations" (2,645 rows, all Active_Condemnation = Yes; no structure type, so a
                garage / shed condemnation can be in it). Fields read: Parcel_Number, Active_Condemnation, Condemnation_Date.

THE JOIN: parcels (entity-owned 1-3 family, one server-side query) <- open violations and active condemnations by parcel number (parcelpin = PARCEL_NUMBER =
Parcel_Number), then the 100-point score below. Limits: "open" is the City's own ACTIVE_VIOLATION flag, not a court record; a violation notice or a tax
delinquency is not a lien search; the owner flag `isCorporateOwner` is the City's, and a company whose name has no entity word is dropped (counted), never guessed;
ownersTotalParcels counts parcels under the same owner name in Cuyahoga County data, not under a common principal; the Cuyahoga County Fiscal Officer parcel
service (gis.cuyahogacounty.us .../Open_Data_Combined_Parcels_WGS84) answered "Service ... not started" on 2026-11-29 and is not used.

Access rules (CLAUDE.md "Data-source access rules"): robots.txt of the host is fetched and honored before any data request (`check_robots`); every request goes
through `core.http.PoliteSession` (per-host interval, retries, disk cache) with a generic User-Agent; a 401 / 403 / 429 on a data request stops the run and nothing
is retried around it. The portal host data.clevelandohio.gov (robots: `Crawl-delay: 60`, Disallow /sites/, /admin/ ...) is never requested by this script. Robots
rule (RFC 9309): 200 = parsed and obeyed; 4xx = "unavailable", no restrictions; 5xx or a network failure = disallowed (fail closed). `--strict-robots` also treats a
4xx as disallowed (services3.arcgis.com answers robots.txt with HTTP 403 "Invalid URL" because it is an API gateway, not a web site, so strict mode refuses to run).

Score (100 points, `POINTS`): active condemnation 20 (a Current_Condemnations row, an open "Condemnation - Main Structure" or an open "Vacate") + open
physical-condition violations 20 (3+ = 20, 1-2 = 12; only administrative ones such as registration / permit / elevator = 5) + tax delinquency 20 (a tax-foreclosure
flag, a sold tax certificate or $3,000+ owed = 20; any balance = 12) + absentee owner 20 (mailing outside Ohio = 20, an Ohio city other than Cleveland = 12) +
entity 10 (owner is a company = 5, plus 5 when it owns 3+ parcels) + liquid ZIP 10 (one of the ZIPs with the most recorded company purchases of 1-3 family
houses in the last 24 months, measured from the same layer by a server-side count, not guessed). A parcel with no distress evidence at all is never ranked.

Output hygiene: this repository is public. Only company names are printed; an individual's name never is (individuals, estates and family trusts are dropped
outright). The mailing STREET of a company stays in the git-ignored CSV (data/cleveland/targets_<date>.csv, chmod 600; the folder holds its own `.gitignore`), the
table prints the mailing city and state only. Not legal advice: order a title search before any contract.

    python scripts/cleveland_distress_engine.py --run [--top 25] [--refresh] [--strict-robots] [--csv PATH]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HOST = "services3.arcgis.com"
BASE = f"https://{HOST}/dty2kHktVXHrqO8i/arcgis/rest/services"
LAYERS = {
    "parcels": "Parcel_Analytics_(PUBLIC_DRAFT_)",
    "violations": "Complaint_Violation_Notices",
    "condemnations": "Current_Condemnations",
}
GENERIC_UA = "cleveland-opendata-research/1.0 (public records research)"
OUT_DIR = ROOT / "data" / "cleveland"

ONE_TO_THREE_FAMILY = ("1-FAMILY PLATTED LOT", "2-FAMILY PLATTED LOT", "3-FAMILY PLATTED LOT", "ONE FAMILY LIHTC", "TWO FAMILY LIHTC", "THREE FAMILY LIHTC")
ENTITY_WHERE = ("(isCorporateOwner=1 OR UPPER(parcel_owner) LIKE '%LLC%' OR UPPER(parcel_owner) LIKE '% INC%' OR UPPER(parcel_owner) LIKE '%CORP%' "
                "OR UPPER(parcel_owner) LIKE '% LTD%')")
PARCEL_WHERE = "property_class='R' AND tax_luc_description IN (" + ",".join(f"'{x}'" for x in ONE_TO_THREE_FAMILY) + ") AND " + ENTITY_WHERE

PARCEL_FIELDS = ("parcelpin,par_addr_all,parcel_zip,ZIPCTA,Neighborhood,parcel_owner,mail_name,mail_addr_street,mail_unit_no,mail_city,mail_state,mail_zip,"
                 "mail_country,property_class,tax_luc_description,res_bldg_count,total_res_liv_area,residentialYearBuilt,mostRecentYearBuilt,tax_market_total,"
                 "tax_assessed_total,last_sales_amount,last_transfer_date,ownersTotalParcels,isCorporateOwner,isOutOfStateOwner,isCityOwned,isCityLandBank,"
                 "isCountyLandBank,isTaxDelinquent,taxDelinquencyAmount,foreclosure_flag,cert_sold_flag,cert_pend_flag,numBuildingCodeViolations,"
                 "numBuildingCodeViolationsLast6Mo")
VIOLATION_FIELDS = "V_PERMIT_ID,FILE_DATE,RECORD_STATUS,ACTIVE_VIOLATION,PARCEL_NUMBER,TYPE_OF_VIOLATION,OCCUPANCY_OR_USE"
CONDEMNATION_FIELDS = "Parcel_Number,Active_Condemnation,Condemnation_Date"

POINTS = {"condemnation": 20, "violations": 20, "tax": 20, "absentee": 20, "entity": 10, "zip": 10}
VIOLATIONS_FULL = 3                 # this many open physical-condition violations earns the full violation points
TAX_FULL_BALANCE = 3000.0
LIQUID_ZIP_COUNT = 8                # how many ZIPs count as liquid
LIQUID_ZIP_MIN_BUYS = 100           # ... and only if they have at least this many recorded company purchases in the window
LIQUID_PRICE_BAND = (5000, 200000)  # a recorded price in this band is a real purchase, not a $1 / $10 family transfer or a bulk deal
LIQUID_WINDOW_DAYS = 730

# Open violation types that are paperwork (registration, permits, certificates, zoning, elevators), not the condition of a 1-3 family house.
ADMIN_TYPES = frozenset({"failure to register", "rental registration", "lead certificate", "no permit", "zoning", "elevator"})

# -- owner classification ------------------------------------------------------------------------------------------------------
_GOV = re.compile(r"\b(CITY OF CLEVELAND|CLEVELAND CITY OF|CUYAHOGA COUNTY (LAND|TREASURER|FISCAL|BOARD|SHERIFF|PORT|AUDITOR|EXECUTIVE|COMMISSIONERS|COMMON)|"
                  r"COUNTY OF CUYAHOGA|CUYAHOGA LAND|CUYAHOGA METROPOLITAN|LAND REUTILIZATION|LAND BANK|CCLRC|CMHA|CLEVELAND METROPOLITAN|METROPOLITAN HOUSING|"
                  r"STATE OF OHIO|OHIO DEPARTMENT|UNITED STATES|U S A|USA|SECRETARY OF HOUSING|HUD|HOUSING AND URBAN|DEPARTMENT OF|DEPT OF|AUTHORITY|MUNICIPAL|"
                  r"BOARD OF EDUCATION|SCHOOL DISTRICT|PORT OF CLEVELAND)\b")
_LENDER = re.compile(r"\b(FEDERAL NATIONAL|FANNIE MAE|FREDDIE MAC|FEDERAL HOME LOAN|BANK|MORTGAGE|MTG|MTGE|SAVINGS|CREDIT UNION|FCU|WELLS FARGO|NATIONSTAR|OCWEN|"
                     r"CITIMORTGAGE|LOANCARE|SERVICING|SERVICER|TRUSTEE FOR|AS TRUSTEE|HOME LOANS?|LOAN TRUST|SECURITIZATION|DEUTSCHE)\b")
_NONPROFIT = re.compile(r"\b(CHURCH|MINISTRIES|MINISTRY|TEMPLE|SYNAGOGUE|MOSQUE|CDC|COMMUNITY DEVELOPMENT|HABITAT FOR HUMANITY|FOUNDATION|ACADEMY|SCHOOL|UNIVERSITY|HOSPITAL)\b")
_ENTITY = re.compile(r"\b(LLC|L\.?L\.?C\.?|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|L\.?P\.?|LLP|CO|COMPANY|PROPERTIES|PROPERTY|HOLDINGS?|"
                     r"INVESTMENTS?|INVESTORS?|REALTY|REAL ESTATE|VENTURES?|ENTERPRISES?|PARTNERS|GROUP|CAPITAL|HOMES|MANAGEMENT|"
                     r"FUND|ASSOCIATES|DEVELOPMENT|ACQUISITIONS?|EQUITY|RENTALS?|HOUSING|REI)\b")
_ESTATE = re.compile(r"\b(TRUST|ESTATE|HEIRS|ET AL|DECEASED|LIVING TRUST|REVOCABLE|TRUSTEE|TR)\b")
_STREET_SUFFIX = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD", "COURT": "CT", "PLACE": "PL", "LANE": "LN"}


def _clean_name(*names: str | None) -> str:
    text = " ".join(n or "" for n in names).upper().replace(",", " ").replace(".", " ")
    return re.sub(r"\s+", " ", text).strip()


def owner_kind(name1: str | None, name2: str | None = None) -> str:
    """GOV / LENDER / NONPROFIT / ENTITY / ESTATE / INDIVIDUAL / UNKNOWN. Only ENTITY is ever ranked."""
    text = _clean_name(name1, name2)
    if not text:
        return "UNKNOWN"
    if _GOV.search(text):
        return "GOV"
    if _LENDER.search(text):
        return "LENDER"
    if _NONPROFIT.search(text):
        return "NONPROFIT"
    if _ENTITY.search(text):
        return "ENTITY"
    if _ESTATE.search(text):
        return "ESTATE"
    return "INDIVIDUAL"


def norm_street(text: str | None) -> str:
    words = re.sub(r"[^A-Z0-9 ]", " ", (text or "").upper()).split()
    return " ".join(_STREET_SUFFIX.get(w, w) for w in words)


def norm_city(text: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", (text or "").upper())).strip()


def epoch_date(value: Any) -> str:
    """ArcGIS dates arrive as epoch milliseconds (an ISO string is accepted too); "" when empty."""
    if isinstance(value, (int, float)) and value > 0:
        return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=value)).date().isoformat()
    if isinstance(value, str) and re.match(r"\d{4}-\d{2}-\d{2}", value):
        return value[:10]
    return ""


def pin(value: Any) -> str:
    """Parcel number as an 8-digit string; "" for empty or the all-zero placeholder the City uses when a record has no parcel."""
    s = re.sub(r"\D", "", str(value or ""))
    if not s or set(s) == {"0"}:
        return ""
    return s.zfill(8)


def mailing_class(p: dict[str, Any]) -> tuple[str, str]:
    """(kind, label): OUT_OF_STATE (any state but OH, or a foreign country) / OH_ABSENTEE (an Ohio city other than Cleveland) / AT_PROPERTY (the mailing street is the
    parcel) / LOCAL (a Cleveland mailing address) / UNKNOWN. "Cleveland, TN" is out of state: the state is read first."""
    state = (p.get("mail_state") or "").strip().upper()
    city = norm_city(p.get("mail_city"))
    country = (p.get("mail_country") or "").strip().upper()
    addr = norm_street(p.get("mail_addr_street"))
    prop = norm_street(str(p.get("par_addr_all") or "").split(",")[0])
    label_city = city.title()
    if addr and prop and (addr == prop or addr.startswith(prop) or prop.startswith(addr)) and city == "CLEVELAND" and state in ("", "OH"):
        return "AT_PROPERTY", "mailing street is the property"
    if country and country not in ("USA", "US", "UNITED STATES", "UNITED STATES OF AMERICA"):
        return "OUT_OF_STATE", f"{label_city or '?'}, {country.title()}"
    if not state and not city:
        return "UNKNOWN", "no mailing address on record"
    if state and state != "OH":
        return "OUT_OF_STATE", f"{label_city or '?'}, {state}"
    if city and city != "CLEVELAND":
        return "OH_ABSENTEE", f"{label_city}, OH"
    return "LOCAL", f"{label_city or 'Cleveland'}, {state or 'OH'}"


PACKAGE_MIN_PRICE = 250000.0
PACKAGE_MARKET_MULTIPLE = 5.0


def package_price(price: float | None, market: float | None) -> bool:
    """A recorded price far above the parcel's own county market value is a portfolio / package deed with the whole price on every parcel in it (one portfolio buyer's
    $4.3M on dozens of houses): it is not this house's price and is never printed as one."""
    return bool(price and market and price >= PACKAGE_MIN_PRICE and price > PACKAGE_MARKET_MULTIPLE * market)


def title_street(text: str | None) -> str:
    from core.text import postal_title
    return postal_title(str(text or "").split(",")[0])


# -- violations and condemnations ------------------------------------------------------------------------------------------------------
@dataclass
class Evidence:
    open_total: int = 0
    open_condition: int = 0
    open_admin: int = 0
    types: Counter = field(default_factory=Counter)
    condemned: bool = False
    condemn_source: str = ""
    condemn_date: str = ""
    oldest_open: str = ""


def is_admin_type(kind: str | None) -> bool:
    return (kind or "").strip().lower() in ADMIN_TYPES


def aggregate_violations(rows: Iterable[dict[str, Any]]) -> dict[str, Evidence]:
    """Open (ACTIVE_VIOLATION = Yes) violation rows -> {pin: Evidence}. One row per V_PERMIT_ID; an open main-structure condemnation or vacate order sets `condemned`."""
    out: dict[str, Evidence] = {}
    seen: set[str] = set()
    for r in rows:
        if str(r.get("ACTIVE_VIOLATION") or "").strip().lower() != "yes":
            continue
        p = pin(r.get("PARCEL_NUMBER"))
        if not p:
            continue
        rid = str(r.get("V_PERMIT_ID") or "")
        if rid:
            if rid in seen:
                continue
            seen.add(rid)
        ev = out.setdefault(p, Evidence())
        kind = (r.get("TYPE_OF_VIOLATION") or "").strip() or "Unspecified"
        ev.open_total += 1
        ev.types[kind] += 1
        if is_admin_type(kind):
            ev.open_admin += 1
        else:
            ev.open_condition += 1
        low = kind.lower()
        if low.startswith("condemnation - main structure") or low.startswith("vacate"):
            ev.condemned = True
            ev.condemn_source = ev.condemn_source or f"open violation: {kind}"
        filed = epoch_date(r.get("FILE_DATE"))
        if filed and (not ev.oldest_open or filed < ev.oldest_open):
            ev.oldest_open = filed
    return out


def merge_condemnations(evidence: dict[str, Evidence], rows: Iterable[dict[str, Any]]) -> int:
    """Active_Condemnation = Yes rows -> `condemned` on the parcel's Evidence (created when the parcel has no open violation). Returns rows used."""
    used = 0
    for r in rows:
        if str(r.get("Active_Condemnation") or "").strip().lower() != "yes":
            continue
        p = pin(r.get("Parcel_Number"))
        if not p:
            continue
        ev = evidence.setdefault(p, Evidence())
        ev.condemned = True
        ev.condemn_source = "Current_Condemnations"
        d = epoch_date(r.get("Condemnation_Date"))
        if d and (not ev.condemn_date or d < ev.condemn_date):
            ev.condemn_date = d
        used += 1
    return used


# -- scoring ---------------------------------------------------------------------------------------------------------------------
@dataclass
class Target:
    parcel_pin: str
    address: str
    zip_code: str
    neighborhood: str = ""
    owner_name: str = ""
    owner_kind: str = "UNKNOWN"
    mailing_kind: str = "UNKNOWN"
    mailing_label: str = ""
    mailing_street: str = ""
    mailing_city: str = ""
    mailing_state: str = ""
    mailing_zip: str = ""
    portfolio: int = 0
    open_total: int = 0
    open_condition: int = 0
    open_admin: int = 0
    violation_types: str = ""
    lifetime_violations: int = 0
    violations_6mo: int = 0
    condemned: bool = False
    condemn_source: str = ""
    condemn_date: str = ""
    tax_owed: float = 0.0
    tax_flags: str = ""
    year_built: int | None = None
    living_area: float | None = None
    market_value: float | None = None
    assessed: float | None = None
    last_sale_price: float | None = None
    last_sale_date: str = ""
    score: int = 0
    reasons: list[str] = field(default_factory=list)


def tax_points(owed: float, flags: str) -> int:
    if flags or owed >= TAX_FULL_BALANCE:
        return POINTS["tax"]
    return 12 if owed > 0 else 0


def violation_points(condition: int, admin: int) -> int:
    if condition >= VIOLATIONS_FULL:
        return POINTS["violations"]
    if condition >= 1:
        return 12
    return 5 if admin >= 1 else 0


def distress_evidence(t: Target) -> bool:
    return bool(t.condemned or t.open_total or t.tax_owed > 0 or t.tax_flags)


def score(t: Target, liquid_zips: Iterable[str] = ()) -> Target:
    """The 100-point score (20 condemnation + 20 open violations + 20 tax delinquency + 20 absentee owner + 10 entity + 10 liquid ZIP)."""
    pts, why = 0, []
    if t.condemned:
        pts += POINTS["condemnation"]
        why.append(f"active condemnation ({t.condemn_source})")
    vp = violation_points(t.open_condition, t.open_admin)
    if vp:
        pts += vp
        why.append(f"{t.open_condition} open condition violation{'s' if t.open_condition != 1 else ''}" + (f" + {t.open_admin} administrative" if t.open_admin else "")
                   + f" ({t.violation_types or 'n/a'})")
    tp = tax_points(t.tax_owed, t.tax_flags)
    if tp:
        pts += tp
        why.append(f"tax delinquent ${t.tax_owed:,.0f}" + (f" [{t.tax_flags}]" if t.tax_flags else ""))
    if t.mailing_kind == "OUT_OF_STATE":
        pts += POINTS["absentee"]
        why.append(f"out-of-state owner mailing ({t.mailing_label})")
    elif t.mailing_kind == "OH_ABSENTEE":
        pts += 12
        why.append(f"Ohio owner mailing outside Cleveland ({t.mailing_label})")
    if t.owner_kind == "ENTITY":
        pts += 5
        why.append("entity owner (free Ohio Secretary of State lookup)")
        if t.portfolio >= 3:
            pts += 5
            why.append(f"owns {t.portfolio} parcels under this name")
    if t.zip_code in set(liquid_zips):
        pts += POINTS["zip"]
        why.append(f"liquid ZIP {t.zip_code}")
    t.score, t.reasons = pts, why
    return t


def eligible_parcel(p: dict[str, Any]) -> tuple[bool, str]:
    """Privately owned, improved one-to-three-family residential parcels owned by a company. A reason string says why not."""
    if str(p.get("property_class") or "") != "R" or str(p.get("tax_luc_description") or "") not in ONE_TO_THREE_FAMILY:
        return False, f"not 1-3 family residential ({p.get('tax_luc_description')})"
    if any(int(p.get(k) or 0) == 1 for k in ("isCityOwned", "isCityLandBank", "isCountyLandBank")):
        return False, "city / land bank flag"
    improved = (p.get("res_bldg_count") or 0) >= 1 or (p.get("total_res_liv_area") or 0) > 0 or (p.get("residentialYearBuilt") or 0) > 0
    if not improved:
        return False, "not improved"
    kind = owner_kind(p.get("parcel_owner"))
    if kind != "ENTITY":
        return False, f"owner is {kind.lower()}" + (" (flagged corporate by the City, no entity word in the name)" if int(p.get("isCorporateOwner") or 0) == 1 and kind in ("INDIVIDUAL", "ESTATE") else "")
    return True, ""


def build_target(p: dict[str, Any], ev: Evidence | None, liquid_zips: Iterable[str]) -> Target:
    ev = ev or Evidence()
    mk, ml = mailing_class(p)
    flags = []
    if int(p.get("foreclosure_flag") or 0):
        flags.append("tax foreclosure")
    if int(p.get("cert_sold_flag") or 0):
        flags.append("tax certificate sold")
    elif int(p.get("cert_pend_flag") or 0):
        flags.append("tax certificate pending")
    owed = float(p.get("taxDelinquencyAmount") or 0.0)
    zip5 = re.sub(r"\D", "", str(p.get("ZIPCTA") or p.get("parcel_zip") or ""))[:5]
    yb = p.get("residentialYearBuilt") or p.get("mostRecentYearBuilt")
    mail_street = ", ".join(x for x in (str(p.get("mail_addr_street") or "").strip(), str(p.get("mail_unit_no") or "").strip()) if x)
    t = Target(parcel_pin=pin(p.get("parcelpin")) or str(p.get("parcelpin") or ""), address=title_street(p.get("par_addr_all")), zip_code=zip5,
               neighborhood=str(p.get("Neighborhood") or "").strip(), owner_name=str(p.get("parcel_owner") or "").strip(), owner_kind=owner_kind(p.get("parcel_owner")),
               mailing_kind=mk, mailing_label=ml, mailing_street=mail_street, mailing_city=norm_city(p.get("mail_city")).title(),
               mailing_state=(p.get("mail_state") or "").strip().upper(), mailing_zip=str(p.get("mail_zip") or "").strip(),
               portfolio=int(p.get("ownersTotalParcels") or 0), open_total=ev.open_total, open_condition=ev.open_condition, open_admin=ev.open_admin,
               violation_types="; ".join(f"{k} x{n}" if n > 1 else k for k, n in ev.types.most_common(4)),
               lifetime_violations=int(p.get("numBuildingCodeViolations") or 0), violations_6mo=int(p.get("numBuildingCodeViolationsLast6Mo") or 0),
               condemned=ev.condemned, condemn_source=ev.condemn_source, condemn_date=ev.condemn_date, tax_owed=owed, tax_flags=", ".join(flags),
               year_built=int(yb) if yb else None, living_area=p.get("total_res_liv_area") or None, market_value=p.get("tax_market_total") or None,
               assessed=p.get("tax_assessed_total") or None, last_sale_price=p.get("last_sales_amount") or None, last_sale_date=epoch_date(p.get("last_transfer_date")))
    return score(t, liquid_zips)


# -- robots.txt and the HTTP layer (polite, cached; a refusal stops the run) -------------------------------------------------------------
class Refused(RuntimeError):
    pass


def robots_verdict(status: int | None, body: str, paths: Iterable[str], *, strict: bool = False, agent: str = GENERIC_UA) -> tuple[bool, str]:
    """(allowed, note). 200: parsed, every path must be fetchable. 4xx: no robots file (RFC 9309: unavailable = no restrictions) unless `strict`. 5xx / None
    (network failure): disallowed, fail closed."""
    if status == 200:
        rp = RobotFileParser()
        rp.parse(body.splitlines())
        blocked = [p for p in paths if not rp.can_fetch(agent, p)]
        if blocked:
            return False, f"robots.txt disallows {', '.join(blocked)}"
        delay = rp.crawl_delay(agent)
        return True, "robots.txt read, paths allowed" + (f" (Crawl-delay {delay})" if delay else "")
    if status is not None and 400 <= status < 500:
        if strict:
            return False, f"robots.txt unavailable (HTTP {status}) and --strict-robots is on"
        return True, f"robots.txt unavailable (HTTP {status}): no restrictions per RFC 9309"
    return False, f"robots.txt unreadable (HTTP {status if status is not None else 'network error'}): fail closed"


def layer_path(layer: str) -> str:
    return urlparse(f"{BASE}/{LAYERS[layer]}/FeatureServer/0/query").path


class Fetcher:
    """`query(layer, params)` -> list of attribute dicts (pages through resultOffset). Tests replace this with a fake."""

    def __init__(self, *, min_interval: float = 1.5, cache_hours: float = 12.0, session=None, strict_robots: bool = False):
        if session is None:
            from core.http import PoliteSession
            session = PoliteSession(min_interval=min_interval, cache_ttl_hours=cache_hours)
            session.session.headers["User-Agent"] = GENERIC_UA          # never the operator's contact details
        self.session = session
        self.strict_robots = strict_robots
        self.requests = 0
        self.robots_note = ""

    def check_robots(self) -> str:
        """Fetch https://<host>/robots.txt (uncached) and obey it for every layer path before the first data request."""
        from core.http import FetchError
        url = f"https://{HOST}/robots.txt"
        status, body = None, ""
        try:
            resp = self.session.get(url, cache=False)
            status, body = resp.status_code, resp.text
        except FetchError as exc:
            status = exc.status
        ok, note = robots_verdict(status, body, [layer_path(k) for k in LAYERS], strict=self.strict_robots)
        self.robots_note = f"{HOST}: {note}"
        if not ok:
            raise Refused(self.robots_note)
        return self.robots_note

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


# -- the pipeline ----------------------------------------------------------------------------------------------------------------
@dataclass
class Config:
    top: int = 25
    liquid_since: str = ""                  # YYYY-MM-DD; default = today - LIQUID_WINDOW_DAYS
    liquid_zips: tuple[str, ...] | None = None    # tests / operator override; None = measure from the layer


def measure_liquid_zips(fx: Fetcher, since: str, n: int = LIQUID_ZIP_COUNT, min_buys: int = LIQUID_ZIP_MIN_BUYS) -> tuple[list[str], dict[str, int]]:
    """The ZIPs with the most recorded company purchases of 1-3 family houses since `since`, from the same layer (server-side group-by count)."""
    lo, hi = LIQUID_PRICE_BAND
    where = f"{PARCEL_WHERE} AND last_transfer_date >= DATE '{since}' AND last_sales_amount BETWEEN {lo} AND {hi}"
    rows = fx.query("parcels", {"where": where, "groupByFieldsForStatistics": "ZIPCTA", "orderByFields": "n DESC",
                                "outStatistics": json.dumps([{"statisticType": "count", "onStatisticField": "OBJECTID", "outStatisticFieldName": "n"}])})
    counts = {str(r.get("ZIPCTA")): int(r.get("n") or 0) for r in rows if r.get("ZIPCTA")}
    ranked = [z for z, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if c >= min_buys][:n]
    return ranked, counts


def build(fx: Fetcher, cfg: Config, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    since = cfg.liquid_since or (date.today() - timedelta(days=LIQUID_WINDOW_DAYS)).isoformat()
    if cfg.liquid_zips is not None:
        liquid, zip_counts = list(cfg.liquid_zips), {}
    else:
        liquid, zip_counts = measure_liquid_zips(fx, since)
    shown = ", ".join(z + (f" ({zip_counts[z]})" if z in zip_counts else "") for z in liquid) or "none"
    log(f"liquid ZIPs (company purchases of 1-3 family houses since {since}): {shown}")
    parcels = fx.query("parcels", {"where": PARCEL_WHERE, "outFields": PARCEL_FIELDS, "orderByFields": "OBJECTID"}, page=2000)
    log(f"entity-named 1-3 family parcels: {len(parcels)}")
    violations = fx.query("violations", {"where": "ACTIVE_VIOLATION='Yes'", "outFields": VIOLATION_FIELDS, "orderByFields": "OBJECTID"})
    evidence = aggregate_violations(violations)
    condemnations = fx.query("condemnations", {"where": "Active_Condemnation='Yes'", "outFields": CONDEMNATION_FIELDS, "orderByFields": "OBJECTID"})
    merge_condemnations(evidence, condemnations)
    log(f"open violation rows: {len(violations)} on {sum(1 for e in evidence.values() if e.open_total)} parcels; active condemnation rows: {len(condemnations)}")
    dropped: dict[str, int] = defaultdict(int)
    flag_mismatch = 0
    ranked: list[Target] = []
    matched_pins = 0
    for p in parcels:
        ok, why = eligible_parcel(p)
        if not ok:
            dropped[why.split(" (")[0]] += 1
            continue
        t = build_target(p, evidence.get(pin(p.get("parcelpin"))), liquid)
        if t.parcel_pin in evidence:
            matched_pins += 1
        if t.mailing_kind not in ("OUT_OF_STATE", "OH_ABSENTEE"):
            dropped[f"owner mails from Cleveland / the property / nowhere ({t.mailing_kind})"] += 1
            continue
        if bool(int(p.get("isOutOfStateOwner") or 0)) != (t.mailing_kind == "OUT_OF_STATE"):
            flag_mismatch += 1
        if not distress_evidence(t):
            dropped["no distress evidence (no violation, condemnation or tax delinquency)"] += 1
            continue
        ranked.append(t)
    ranked.sort(key=lambda t: (-t.score, -int(t.condemned), -t.open_condition, -t.tax_owed, t.parcel_pin))
    return {"targets": ranked, "dropped": dict(dropped), "requests": fx.requests, "parcels_pulled": len(parcels), "violation_rows": len(violations),
            "condemnation_rows": len(condemnations), "liquid_zips": liquid, "liquid_counts": zip_counts, "evidence_matches": matched_pins,
            "outofstate_flag_mismatch": flag_mismatch, "robots": fx.robots_note}


# -- output ----------------------------------------------------------------------------------------------------------------------
def display_owner(t: Target) -> str:
    return t.owner_name.title()[:40] if t.owner_kind == "ENTITY" else f"{t.owner_kind} (name withheld)"


def render_table(targets: list[Target], top: int) -> str:
    lines = []
    for i, t in enumerate(targets[:top], 1):
        sig = []
        if t.condemned:
            sig.append(f"CONDEMNED ({t.condemn_source}" + (f", {t.condemn_date}" if t.condemn_date else "") + ")")
        if t.open_total:
            sig.append(f"{t.open_total} open violations ({t.open_condition} condition, {t.open_admin} admin): {t.violation_types}")
        if t.tax_owed > 0 or t.tax_flags:
            sig.append(f"tax owed ${t.tax_owed:,.0f}" + (f" [{t.tax_flags}]" if t.tax_flags else ""))
        if t.last_sale_price and package_price(t.last_sale_price, t.market_value):
            sale = f"last transfer {t.last_sale_date}, package deed (recorded price is not this parcel's)"
        else:
            sale = f"last sale ${int(t.last_sale_price):,} {t.last_sale_date}" if t.last_sale_price else (f"last transfer {t.last_sale_date}, no price" if t.last_sale_date else "no sale on record")
        facts = (f"{int(t.living_area):,} sqft, " if t.living_area else "") + f"built {t.year_built or '?'}" + (f", county market ${int(t.market_value):,}" if t.market_value else "") + f", {sale}"
        lines += [f"{i:>2}. {t.score:>3} pts | {t.address}, Cleveland {t.zip_code}" + (f" ({t.neighborhood})" if t.neighborhood else "") + f" | parcel {t.parcel_pin}",
                  f"      signal: {'; '.join(sig) or 'none'} | lifetime violations {t.lifetime_violations} ({t.violations_6mo} in 6 mo)",
                  f"      owner: {display_owner(t)} | mail: {t.mailing_label or 'n/a'} [{t.mailing_kind}] | owns {t.portfolio or '?'} parcel(s) | {facts}"]
    return "\n".join(lines)


def write_csv(targets: list[Target], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = path.parent / ".gitignore"
    if not keep.exists():
        keep.write_text("# owner names and mailing addresses: never tracked\n*\n")           # the folder ignores itself, whatever the repository .gitignore says
    cols = ["rank", "score", "parcel_pin", "address", "zip", "neighborhood", "owner_name", "owner_kind", "mailing_kind", "mailing_street", "mailing_city", "mailing_state",
            "mailing_zip", "portfolio_parcels", "open_violations", "open_condition", "open_admin", "violation_types", "lifetime_violations", "violations_6mo", "condemned",
            "condemn_source", "condemn_date", "tax_owed", "tax_flags", "year_built", "living_area", "market_value", "assessed", "last_sale_price", "last_sale_date", "reasons"]
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for i, t in enumerate(targets, 1):
            w.writerow([i, t.score, t.parcel_pin, t.address, t.zip_code, t.neighborhood, t.owner_name, t.owner_kind, t.mailing_kind, t.mailing_street, t.mailing_city,
                        t.mailing_state, t.mailing_zip, t.portfolio, t.open_total, t.open_condition, t.open_admin, t.violation_types, t.lifetime_violations,
                        t.violations_6mo, int(t.condemned), t.condemn_source, t.condemn_date, round(t.tax_owed, 2), t.tax_flags, t.year_built or "", t.living_area or "",
                        t.market_value or "", t.assessed or "", t.last_sale_price or "", t.last_sale_date, "; ".join(t.reasons)])
    path.chmod(0o600)
    return path


NOTE = ("NOTES: 'open' = the City's ACTIVE_VIOLATION flag on Issued Building Violations; condemnations come from Current_Condemnations (no structure type: it can include a "
        "garage or shed). A violation notice or a tax delinquency is not a lien search: order a title search, and every contract must require the SELLER to pay recorded liens "
        "off at closing. Companies are looked up free on the Ohio Secretary of State business search (statutory agent); a company's mailing street is in the local CSV only.")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", action="store_true", help="query the City of Cleveland open-data ArcGIS services (read-only) and rank the targets")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--refresh", action="store_true", help="ignore the 12-hour response cache")
    ap.add_argument("--strict-robots", action="store_true", help="treat a robots.txt that is unavailable (any 4xx) as disallowed")
    ap.add_argument("--csv", default=None, help="where to write the full local CSV (default data/cleveland/targets_<date>.csv, git-ignored)")
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    cfg = Config(top=args.top)
    fx = Fetcher(cache_hours=0.0 if args.refresh else 12.0, strict_robots=args.strict_robots)
    started = time.time()
    try:
        print(f"robots: {fx.check_robots()}", file=sys.stderr, flush=True)
        res = build(fx, cfg, log=lambda s: print(s, file=sys.stderr, flush=True))
    except Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    path = write_csv(res["targets"], Path(args.csv) if args.csv else OUT_DIR / f"targets_{date.today():%Y%m%d}.csv")
    print(NOTE + "\n")
    print(render_table(res["targets"], cfg.top))
    print(f"\n{len(res['targets'])} ranked absentee-entity targets with distress evidence (top {min(cfg.top, len(res['targets']))} shown) from {res['parcels_pulled']} entity-named 1-3 family parcels; "
          f"{res['violation_rows']} open violation rows, {res['condemnation_rows']} condemnation rows; liquid ZIPs {', '.join(res['liquid_zips'])}; {res['requests']} data requests in "
          f"{time.time() - started:.0f}s; robots: {res['robots']}; dropped: {json.dumps(res['dropped'])}; out-of-state flag disagreed with the mailing state on "
          f"{res['outofstate_flag_mismatch']} ranked-candidate parcels; full local CSV (git-ignored): {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
