#!/usr/bin/env python3
"""Cleveland, OH absentee-entity distress engine (read-only research; it contacts no one and sends nothing).

Ranks privately owned, improved one-to-three-family parcels in the City of Cleveland that are owned by a company (LLC / INC / CORP / LTD / LP ...) whose
taxpayer mailing address is outside Cleveland (or outside Ohio) and that carry public evidence of distress: an active condemnation, open building-and-housing
code violations, delinquent property tax.

Datasets, all free public records on the City of Cleveland open-data ArcGIS organization (services3.arcgis.com/dty2kHktVXHrqO8i), found 2026-11-29 through the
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

Access rules (CLAUDE.md "Data-source access rules"), STRICT BY DEFAULT (operator ruling 2026-11-30): before the first request to ANY host the engine fetches that
host's robots.txt (`Fetcher.check_robots`, uncached) and runs only if it came back HTTP 200 and allows the path; a 4xx (403 / 404), a 5xx, a timeout or a network failure
refuses the run with a one-line reason and exit status 3. `--lenient-robots` is the explicit opt-out: it reads a 4xx as "no restrictions" (RFC 9309) and nothing else
(a 5xx or timeout still refuses). A Crawl-delay in a robots.txt is honored for that host (one request per delay, robots.txt included); every request goes through
`core.http.PoliteSession` (per-host interval, retries, disk cache) with a generic User-Agent; a 401 / 403 / 429 on a data request stops the run, never retried.

TWO SOURCES (`--source`, default `bulk`):
  bulk     the three datasets as CSV files in data/cleveland/bulk/ (git-ignored): property_insights.csv, issued_violations.csv, active_condemnations.csv. A file younger than
           7 days is used with no network at all. A missing one is requested through the City's Hub download API on the portal host (checked 2026-11-30):
             https://data.clevelandohio.gov/api/download/v1/items/<item id>/csv?layers=0&redirect=false   (items 44bd466d14ce4d90bc0671c524bf16c2 Property Insights,
             3fbae9a4d11f4af0be19912109c0cbff Issued Building Violations, bd47abc2adc242f789313af4191610ae Active Condemnations)
           robots.txt of data.clevelandohio.gov: HTTP 200, `User-agent: *`, `Crawl-delay: 60`, Disallow /sites/ /admin/ /sessions/ /groups/ /people/ /workspace/ (so /api/ is
           allowed; the engine waits 60 s between requests to it). The API answers {"status": "Completed", "resultUrl": ...}, and the FILE is served from the resultUrl on
           services3.arcgis.com (.../FeatureServer/<n>/replicafilescache/<name>.csv), the same host whose robots.txt is HTTP 403. hub.arcgis.com returns the identical
           resultUrl. So in strict mode the portal call succeeds and the download is refused at the file host; the refusal message names the item and the folder. To run
           strict end to end the operator downloads the three CSVs by hand in a browser (dataset page, Download, CSV) into data/cleveland/bulk/ under those three names.
           Not verified here: the column headers of a real export (the parser matches names case-insensitively against the layer's field names, parses ArcGIS date
           strings and epoch milliseconds, and has only been tested on invented fixtures).
  arcgis   the FeatureServer query endpoints above on services3.arcgis.com, only with `--lenient-robots` (that host answers robots.txt with HTTP 403).
No other free host carries these datasets: Cuyahoga County publishes parcel layers on gis.cuyahogacounty.gov / .us (robots.txt 404, services "not started" or without
violations), with no code-violation or condemnation data.

Score (100 points, `POINTS`): active condemnation 20 (a Current_Condemnations row, an open "Condemnation - Main Structure" or an open "Vacate") + open
physical-condition violations 20 (3+ = 20, 1-2 = 12; only administrative ones such as registration / permit / elevator = 5) + tax delinquency 20 (a tax-foreclosure
flag, a sold tax certificate or $3,000+ owed = 20; any balance = 12) + absentee owner 20 (mailing outside Ohio = 20, an Ohio city other than Cleveland = 12) +
entity 10 (owner is a company = 5, plus 5 when it owns 3+ parcels) + liquid ZIP 10 (one of the ZIPs with the most recorded company purchases of 1-3 family
houses in the last 24 months, measured from the same layer by a server-side count, not guessed). A parcel with no distress evidence at all is never ranked.

Output hygiene: this repository is public. Only company names are printed; an individual's name never is (individuals, estates and family trusts are dropped
outright). The mailing STREET of a company stays in the git-ignored CSV (data/cleveland/targets_<date>.csv, chmod 600; the folder holds its own `.gitignore`), the
table prints the mailing city and state only. Not legal advice: order a title search before any contract.

    python scripts/cleveland_distress_engine.py --run [--source bulk|arcgis] [--parcels-only] [--lenient-robots] [--bulk-dir DIR] [--refresh-bulk] [--top 25] [--refresh] [--csv PATH]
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
BULK_DIR = OUT_DIR / "bulk"
PORTAL = "data.clevelandohio.gov"
BULK_ITEMS = {"parcels": "44bd466d14ce4d90bc0671c524bf16c2", "violations": "3fbae9a4d11f4af0be19912109c0cbff", "condemnations": "bd47abc2adc242f789313af4191610ae"}
BULK_FILES = {"parcels": "property_insights.csv", "violations": "issued_violations.csv", "condemnations": "active_condemnations.csv"}
BULK_MAX_AGE_DAYS = 7
DOWNLOAD_POLLS = 5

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
    if isinstance(value, str) and re.match(r"\d{4}[-/]\d{2}[-/]\d{2}", value):
        return value[:10].replace("/", "-")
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


def ignore_folder(folder: Path) -> None:
    """The folder ignores itself, whatever the repository .gitignore says (owner names and mailing addresses are never tracked)."""
    keep = folder / ".gitignore"
    if not keep.exists():
        keep.write_text("# owner names, mailing addresses and bulk downloads: never tracked\n*\n")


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
        if RECENT_LABEL in t.violation_types:
            why.append(f"{t.open_condition} {RECENT_LABEL}")
        else:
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


def crawl_delay(body: str, agent: str = GENERIC_UA) -> float:
    rp = RobotFileParser()
    rp.parse(body.splitlines())
    d = rp.crawl_delay(agent)
    return float(d) if d else 0.0


def robots_verdict(status: int | None, body: str, paths: Iterable[str], *, strict: bool = True, agent: str = GENERIC_UA) -> tuple[bool, str]:
    """(allowed, note). STRICT (the default): only HTTP 200 with the paths allowed passes; any 4xx, 5xx, timeout or network failure refuses. LENIENT (`strict=False`):
    a 4xx is read as "no robots file, no restrictions" (RFC 9309); a 5xx or a network failure still refuses."""
    if status == 200:
        rp = RobotFileParser()
        rp.parse(body.splitlines())
        blocked = [p for p in paths if not rp.can_fetch(agent, p)]
        if blocked:
            return False, f"robots.txt disallows {', '.join(blocked)}"
        delay = rp.crawl_delay(agent)
        return True, "robots.txt read (HTTP 200), paths allowed" + (f", Crawl-delay {int(delay)} s honored" if delay else "")
    if status is not None and 400 <= status < 500:
        if strict:
            return False, f"robots.txt is not readable (HTTP {status}); strict robots is the default, so nothing is requested (--lenient-robots reads a 4xx as no restrictions)"
        return True, f"robots.txt unavailable (HTTP {status}): no restrictions per RFC 9309 (--lenient-robots)"
    return False, f"robots.txt unreadable ({'HTTP ' + str(status) if status is not None else 'timeout / network error'}): fail closed"


def layer_path(layer: str) -> str:
    return urlparse(f"{BASE}/{LAYERS[layer]}/FeatureServer/0/query").path


class Fetcher:
    """HTTP for the engine. `check_robots(host, paths)` before the first request to a host; `pace(host)` waits out that host's Crawl-delay; `query(layer, params)` pages
    through the FeatureServer; `get_json` / `download` serve the bulk path. Tests replace the session, `sleep` and `clock`."""

    def __init__(self, *, min_interval: float = 1.5, cache_hours: float = 12.0, session=None, strict_robots: bool = True,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic):
        if session is None:
            from core.http import PoliteSession
            session = PoliteSession(min_interval=min_interval, cache_ttl_hours=cache_hours)
            session.session.headers["User-Agent"] = GENERIC_UA          # never the operator's contact details
        self.session = session
        self.strict_robots = strict_robots
        self.sleep, self.clock = sleep, clock
        self.requests = 0
        self.delays: dict[str, float] = {}
        self._last: dict[str, float] = {}
        self._robots: dict[str, str] = {}
        self.robots_notes: list[str] = []

    @property
    def robots_note(self) -> str:
        return "; ".join(self.robots_notes)

    def pace(self, host: str) -> None:
        """One request per Crawl-delay to `host` (robots.txt counts as a request). Hosts with no Crawl-delay are paced by the session only."""
        delay, last = self.delays.get(host, 0.0), self._last.get(host)
        if delay and last is not None:
            wait = last + delay - self.clock()
            if wait > 0:
                self.sleep(wait)
        self._last[host] = self.clock()

    def check_robots(self, host: str = HOST, paths: Iterable[str] | None = None) -> str:
        """Fetch https://<host>/robots.txt (uncached) and obey it for `paths` (default: the three FeatureServer query paths) before any request to that host."""
        from core.http import FetchError
        paths = list(paths if paths is not None else [layer_path(k) for k in LAYERS])
        status, body = None, ""
        self.pace(host)
        try:
            resp = self.session.get(f"https://{host}/robots.txt", cache=False)
            status, body = resp.status_code, resp.text
        except FetchError as exc:
            status = exc.status
        except Exception:                                                  # timeout / connection failure: unreadable = refuse
            status = None
        self._last[host] = self.clock()
        ok, note = robots_verdict(status, body, paths, strict=self.strict_robots)
        line = f"{host}: {note}"
        self.robots_notes.append(line)
        if not ok:
            raise Refused(line)
        if status == 200:
            self.delays[host] = crawl_delay(body)
        return line

    def _guard(self, url: str, call: Callable[[], Any]) -> Any:
        from core.http import FetchError
        self.requests += 1
        try:
            return call()
        except FetchError as exc:
            if exc.status in (401, 403, 429):
                raise Refused(f"{url} refused ({exc.status}); stopping, nothing is worked around") from exc
            raise

    def _post(self, layer: str, params: dict[str, Any]) -> dict[str, Any]:
        url = f"{BASE}/{LAYERS[layer]}/FeatureServer/0/query"
        self.pace(HOST)
        resp = self._guard(url, lambda: self.session.post(url, data={**params, "f": "json"}))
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

    def get_json(self, url: str) -> dict[str, Any]:
        self.pace(urlparse(url).netloc)
        return self._guard(url, lambda: self.session.get(url, cache=False)).json()

    def download(self, url: str, dest: Path) -> int:
        """Stream `url` to `dest` (written as a temp file, then renamed; chmod 600). Returns the byte count."""
        self.pace(urlparse(url).netloc)
        resp = self._guard(url, lambda: self.session.get(url, cache=False, stream=True))
        dest.parent.mkdir(parents=True, exist_ok=True)
        ignore_folder(dest.parent)
        tmp = dest.with_suffix(dest.suffix + ".part")
        size = 0
        with tmp.open("wb") as fh:
            for chunk in resp.iter_content(1 << 20):
                fh.write(chunk)
                size += len(chunk)
        tmp.chmod(0o600)
        tmp.replace(dest)
        return size


# -- the two sources ------------------------------------------------------------------------------------------------------------------
@dataclass
class Config:
    top: int = 25
    liquid_since: str = ""                  # YYYY-MM-DD; default = today - LIQUID_WINDOW_DAYS
    liquid_zips: tuple[str, ...] | None = None    # tests / operator override; None = measure from the data


def liquid_from_counts(counts: dict[str, int], n: int = LIQUID_ZIP_COUNT, min_buys: int = LIQUID_ZIP_MIN_BUYS) -> list[str]:
    return [z for z, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if c >= min_buys][:n]


def measure_liquid_zips(fx: Fetcher, since: str, n: int = LIQUID_ZIP_COUNT, min_buys: int = LIQUID_ZIP_MIN_BUYS) -> tuple[list[str], dict[str, int]]:
    """The ZIPs with the most recorded company purchases of 1-3 family houses since `since`, from the same layer (server-side group-by count)."""
    lo, hi = LIQUID_PRICE_BAND
    where = f"{PARCEL_WHERE} AND last_transfer_date >= DATE '{since}' AND last_sales_amount BETWEEN {lo} AND {hi}"
    rows = fx.query("parcels", {"where": where, "groupByFieldsForStatistics": "ZIPCTA", "orderByFields": "n DESC",
                                "outStatistics": json.dumps([{"statisticType": "count", "onStatisticField": "OBJECTID", "outStatisticFieldName": "n"}])})
    counts = {str(r.get("ZIPCTA")): int(r.get("n") or 0) for r in rows if r.get("ZIPCTA")}
    return liquid_from_counts(counts, n, min_buys), counts


class ArcGISSource:
    """The FeatureServer query endpoints (needs `--lenient-robots` today: services3.arcgis.com answers robots.txt with HTTP 403)."""
    name = "arcgis"

    def __init__(self, fx: Fetcher):
        self.fx = fx

    def prepare(self) -> None:
        self.fx.check_robots(HOST, [layer_path(k) for k in LAYERS])

    @property
    def requests(self) -> int:
        return self.fx.requests

    @property
    def robots_note(self) -> str:
        return self.fx.robots_note

    def liquid(self, since: str) -> tuple[list[str], dict[str, int]]:
        return measure_liquid_zips(self.fx, since)

    def parcels(self) -> list[dict[str, Any]]:
        return self.fx.query("parcels", {"where": PARCEL_WHERE, "outFields": PARCEL_FIELDS, "orderByFields": "OBJECTID"}, page=2000)

    def violations(self) -> list[dict[str, Any]]:
        return self.fx.query("violations", {"where": "ACTIVE_VIOLATION='Yes'", "outFields": VIOLATION_FIELDS, "orderByFields": "OBJECTID"})

    def condemnations(self) -> list[dict[str, Any]]:
        return self.fx.query("condemnations", {"where": "Active_Condemnation='Yes'", "outFields": CONDEMNATION_FIELDS, "orderByFields": "OBJECTID"})


# one name map per dataset: PARCEL_NUMBER (violations) and Parcel_Number (condemnations) differ only in case, so a shared map would mix them up
_CANON = {"parcels": {f.lower(): f for f in PARCEL_FIELDS.split(",")}, "violations": {f.lower(): f for f in VIOLATION_FIELDS.split(",")},
          "condemnations": {f.lower(): f for f in CONDEMNATION_FIELDS.split(",")}}
_FLOAT_FIELDS = {"total_res_liv_area", "residentialYearBuilt", "mostRecentYearBuilt", "tax_market_total", "tax_assessed_total", "last_sales_amount", "taxDelinquencyAmount",
                 "res_bldg_count"}
_INT_FIELDS = {"ownersTotalParcels", "isCorporateOwner", "isOutOfStateOwner", "isCityOwned", "isCityLandBank", "isCountyLandBank", "isTaxDelinquent", "foreclosure_flag",
               "cert_sold_flag", "cert_pend_flag", "numBuildingCodeViolations", "numBuildingCodeViolationsLast6Mo"}


def _number(text: str | None) -> float | None:
    t = (text or "").strip().replace(",", "")
    if not t:
        return None
    try:
        return float(t)
    except ValueError:
        return None


def coerce_row(raw: dict[str, str | None], dataset: str = "parcels") -> dict[str, Any]:
    """One CSV row -> the attribute dict the FeatureServer would have returned: canonical field names (matched case-insensitively, unknown columns dropped), numbers as
    numbers, empty cells as None. Dates stay strings (`epoch_date` reads both these and epoch milliseconds)."""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        name = _CANON[dataset].get((key or "").strip().lower())
        if not name:
            continue
        if name in _FLOAT_FIELDS:
            out[name] = _number(value)
        elif name in _INT_FIELDS:
            n = _number(value)
            out[name] = int(n) if n is not None else None
        else:
            v = (value or "").strip() if isinstance(value, str) else value
            out[name] = v if v not in ("", None) else None
    return out


def read_csv(path: Path, dataset: str = "parcels") -> Iterable[dict[str, Any]]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for raw in csv.DictReader(fh):
            yield coerce_row(raw, dataset)


def is_entity_parcel_row(p: dict[str, Any]) -> bool:
    """The same selection the FeatureServer `PARCEL_WHERE` makes: class R, a 1-3 family land use, and a company owner (the City's flag or LLC / INC / CORP / LTD in the name)."""
    if p.get("property_class") != "R" or p.get("tax_luc_description") not in ONE_TO_THREE_FAMILY:
        return False
    name = (p.get("parcel_owner") or "").upper()
    return int(p.get("isCorporateOwner") or 0) == 1 or "LLC" in name or " INC" in name or "CORP" in name or " LTD" in name


def liquid_counts_from_rows(rows: Iterable[dict[str, Any]], since: str) -> dict[str, int]:
    lo, hi = LIQUID_PRICE_BAND
    counts: dict[str, int] = defaultdict(int)
    for p in rows:
        price = p.get("last_sales_amount")
        if p.get("ZIPCTA") and price is not None and lo <= price <= hi and epoch_date(p.get("last_transfer_date")) >= since:
            counts[str(p["ZIPCTA"])] += 1
    return dict(counts)


class BulkSource:
    """The three datasets as CSV files in `directory` (git-ignored). Missing or stale files are requested through the Hub download API on the portal host under the
    same strict robots rule; the file itself comes from the API's resultUrl host, which is checked too (and refuses today)."""
    name = "bulk"

    def __init__(self, fx: Fetcher, directory: Path = BULK_DIR, *, max_age_days: float = BULK_MAX_AGE_DAYS, refresh: bool = False,
                 log: Callable[[str], None] = lambda s: None, now: Callable[[], float] = time.time, parcels_only: bool = False):
        self.fx, self.dir, self.max_age, self.refresh, self.log, self.now = fx, directory, max_age_days * 86400, refresh, log, now
        self.parcels_only = parcels_only
        self._parcel_rows: list[dict[str, Any]] | None = None
        self.used_files: dict[str, str] = {}

    def path(self, name: str) -> Path:
        return self.dir / BULK_FILES[name]

    def fresh(self, name: str) -> bool:
        p = self.path(name)
        return p.exists() and p.stat().st_size > 0 and not self.refresh and (self.now() - p.stat().st_mtime) <= self.max_age

    def download_api(self, name: str) -> str:
        return f"https://{PORTAL}/api/download/v1/items/{BULK_ITEMS[name]}/csv?layers=0&redirect=false"

    def fetch(self, name: str) -> None:
        dest, api = self.path(name), self.download_api(name)
        self.fx.check_robots(PORTAL, [urlparse(api).path])
        status: dict[str, Any] = {}
        for _ in range(DOWNLOAD_POLLS):
            status = self.fx.get_json(api)
            if status.get("resultUrl") and str(status.get("status")).lower() == "completed":
                break
        else:
            raise Refused(f"the Hub has not finished preparing the {name} file ({status.get('status')}); try again later")
        url = status["resultUrl"]
        host, path = urlparse(url).netloc, urlparse(url).path
        try:
            self.fx.check_robots(host, [path])
        except Refused as exc:
            raise Refused(f"{exc}. The City serves the {name} file from {host}. To run in strict mode, download it by hand in a browser (the dataset's page on {PORTAL}: "
                          f"Download, CSV) and save it as {dest}") from exc
        size = self.fx.download(url, dest)
        self.log(f"downloaded {name}: {size:,} bytes -> {dest}")

    def prepare(self) -> None:
        for name in (["parcels"] if self.parcels_only else BULK_FILES):
            if self.fresh(name):
                self.used_files[name] = "cached file"
                continue
            self.fetch(name)
            self.used_files[name] = "downloaded"

    @property
    def requests(self) -> int:
        return self.fx.requests

    @property
    def robots_note(self) -> str:
        return self.fx.robots_note or "no network (cached bulk files)"

    def _parcels(self) -> list[dict[str, Any]]:
        if self._parcel_rows is None:
            self._parcel_rows = [p for p in read_csv(self.path("parcels"), "parcels") if is_entity_parcel_row(p)]
        return self._parcel_rows

    def liquid(self, since: str) -> tuple[list[str], dict[str, int]]:
        counts = liquid_counts_from_rows(self._parcels(), since)
        return liquid_from_counts(counts), counts

    def parcels(self) -> list[dict[str, Any]]:
        return self._parcels()

    def violations(self) -> list[dict[str, Any]]:
        if self.parcels_only:
            return []
        return [r for r in read_csv(self.path("violations"), "violations") if str(r.get("ACTIVE_VIOLATION") or "").strip().lower() == "yes"]

    def condemnations(self) -> list[dict[str, Any]]:
        if self.parcels_only:
            return []
        return [r for r in read_csv(self.path("condemnations"), "condemnations") if str(r.get("Active_Condemnation") or "").strip().lower() == "yes"]


RECENT_LABEL = "code violations in the last 6 months (open status not in the parcel file)"


def parcel_layer_evidence(parcels: Iterable[dict[str, Any]]) -> dict[str, Evidence]:
    """PARCELS-ONLY mode: the parcel layer's own `numBuildingCodeViolationsLast6Mo` stands in for open violations (a recent violation may be closed by now); no condemnation
    is known, so the 20 condemnation points are never earned and the best possible score is 80."""
    out: dict[str, Evidence] = {}
    for p in parcels:
        n = int(p.get("numBuildingCodeViolationsLast6Mo") or 0)
        k = pin(p.get("parcelpin"))
        if n > 0 and k:
            out[k] = Evidence(open_total=n, open_condition=n, types=Counter({RECENT_LABEL: n}))
    return out


def build(src: Any, cfg: Config, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """`src` is a source (ArcGISSource / BulkSource); anything with a `query` method is wrapped as the FeatureServer source."""
    if not hasattr(src, "liquid"):
        src = ArcGISSource(src)
    since = cfg.liquid_since or (date.today() - timedelta(days=LIQUID_WINDOW_DAYS)).isoformat()
    if cfg.liquid_zips is not None:
        liquid, zip_counts = list(cfg.liquid_zips), {}
    else:
        liquid, zip_counts = src.liquid(since)
    shown = ", ".join(z + (f" ({zip_counts[z]})" if z in zip_counts else "") for z in liquid) or "none"
    log(f"liquid ZIPs (company purchases of 1-3 family houses since {since}): {shown}")
    parcels = src.parcels()
    log(f"entity-named 1-3 family parcels: {len(parcels)}")
    violations = src.violations()
    evidence = aggregate_violations(violations)
    condemnations = src.condemnations()
    merge_condemnations(evidence, condemnations)
    parcels_only = bool(getattr(src, "parcels_only", False))
    if parcels_only:
        evidence = parcel_layer_evidence(parcels)
    log(f"open violation rows: {len(violations)} on {sum(1 for e in evidence.values() if e.open_total)} parcels; active condemnation rows: {len(condemnations)}"
        + ("  [PARCELS ONLY: no open-violation or condemnation file; the parcel layer's last-6-month violation count stands in]" if parcels_only else ""))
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
    return {"targets": ranked, "dropped": dict(dropped), "requests": src.requests, "parcels_pulled": len(parcels), "violation_rows": len(violations),
            "condemnation_rows": len(condemnations), "liquid_zips": liquid, "liquid_counts": zip_counts, "evidence_matches": matched_pins,
            "outofstate_flag_mismatch": flag_mismatch, "robots": src.robots_note, "source": getattr(src, "name", "arcgis"), "parcels_only": parcels_only}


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
            if RECENT_LABEL in t.violation_types:
                sig.append(f"{t.open_total} code violation{'s' if t.open_total != 1 else ''} in the last 6 months (open status unknown)")
            else:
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
    ignore_folder(path.parent)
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
    ap.add_argument("--run", action="store_true", help="rank the targets (read-only; strict robots.txt rule unless --lenient-robots)")
    ap.add_argument("--source", choices=("bulk", "arcgis"), default="bulk", help="bulk = the three CSV files in data/cleveland/bulk/ (default); arcgis = FeatureServer queries (needs --lenient-robots)")
    ap.add_argument("--lenient-robots", action="store_true", help="explicit opt-out of strict robots.txt: read an unavailable (4xx) robots.txt as 'no restrictions' (a 5xx / timeout still refuses)")
    ap.add_argument("--bulk-dir", default=str(BULK_DIR), help="folder of the three bulk CSV files (default data/cleveland/bulk, git-ignored)")
    ap.add_argument("--parcels-only", action="store_true", help="bulk source with only the Property Insights file (the one file a strict run can download today): the parcel layer's "
                    "last-6-month violation count stands in for open violations and no condemnations are known (best score 80)")
    ap.add_argument("--refresh-bulk", action="store_true", help="ignore the 7-day age of the bulk files and request them again")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--refresh", action="store_true", help="ignore the 12-hour response cache (arcgis source)")
    ap.add_argument("--csv", default=None, help="where to write the full local CSV (default data/cleveland/targets_<date>.csv, git-ignored)")
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    cfg = Config(top=args.top)
    log = lambda s: print(s, file=sys.stderr, flush=True)                       # noqa: E731
    fx = Fetcher(cache_hours=0.0 if args.refresh else 12.0, strict_robots=not args.lenient_robots)
    src = ArcGISSource(fx) if args.source == "arcgis" else BulkSource(fx, Path(args.bulk_dir), refresh=args.refresh_bulk, log=log, parcels_only=args.parcels_only)
    started = time.time()
    try:
        src.prepare()
        log(f"robots: {src.robots_note}")
        res = build(src, cfg, log=log)
    except Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    path = write_csv(res["targets"], Path(args.csv) if args.csv else OUT_DIR / f"targets_{date.today():%Y%m%d}.csv")
    print(NOTE + "\n")
    if res["parcels_only"]:
        print("PARTIAL RESULT (--parcels-only): no open-violation list and no condemnation list were read. 'Violations' below are the parcel layer's count for the last 6 months "
              "(open status unknown) and no parcel can score the condemnation points (best possible 80).\n")
    print(render_table(res["targets"], cfg.top))
    print(f"\n{len(res['targets'])} ranked absentee-entity targets with distress evidence (top {min(cfg.top, len(res['targets']))} shown) from {res['parcels_pulled']} entity-named 1-3 family parcels; "
          f"{res['violation_rows']} open violation rows, {res['condemnation_rows']} condemnation rows; liquid ZIPs {', '.join(res['liquid_zips'])}; source {res['source']}, "
          f"{res['requests']} network requests in {time.time() - started:.0f}s; robots: {res['robots']}; dropped: {json.dumps(res['dropped'])}; out-of-state flag disagreed with the "
          f"mailing state on {res['outofstate_flag_mismatch']} ranked-candidate parcels; full local CSV (git-ignored): {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
