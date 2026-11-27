#!/usr/bin/env python3
"""Indianapolis / Marion County distressed absentee-entity engine (read-only research; it contacts no one and sends nothing).

Ranks privately owned, absentee, LLC / corporation-owned, distressed one-to-four-family residential parcels in Indianapolis, IN from the City / County's
free public ArcGIS REST services (no key, no login). Indiana has no state transfer tax and these are direct-to-owner leads: no listing agent.

SOURCES (all verified live on 2026-11-27 by reading each layer's `?f=json`; see "LAYERS" below for ids and fields). Host: https://gis.indy.gov/server/rest/services
  * MapIndy/MapIndyProperty layer 10  "Parcel"  (347,514 parcels, county-wide): STATEPARCELNUMBER, PARCEL_I (integer join key), STNUMBER / PRE_DIR / FULL_STNAME / CITY /
    ZIPCODE (situs), FULLOWNERNAME (the tax-bill name, up to four names separated by ", "), OWNERADDRESS / OWNERADDRESS2 / OWNERCITY / OWNERSTATE / OWNERZIP /
    OWNERFOREIGNSTATE / OWNERFOREIGNCOUNTRY (mailing address), PROPERTY_CLASS, PROPERTY_SUB_CLASS (+ _DESCRIPTION: 510 one-family, 520 two-family, 530 three-family ...),
    ASSESSORYEAR_LANDTOTAL / _IMPTOTAL / _TOTALAV (assessed values).
  * MapIndy/MapIndyProperty layer 16  "Abandoned and Vacant Properties"  (7,116 address-point rows; PARCEL_I, ADDRESS, ZIPCODE, STATUS = Abandoned | Vacant).
    Layer 11 "Abandoned and Vacant" is a byte-for-byte duplicate (same 7,116 rows and statuses); only 16 is queried.
  * MapIndy/MapIndyProperty layer 27  "Registerd Landlord Properties" [sic]  (11,862 rows): PARCEL_C (= str(PARCEL_I)), REGISTRATION_NUMBER. The layer carries NO owner or
    agent name and no out-of-state agent field, so it can only say "this parcel is on the landlord registry, and registration N covers k properties". PROPERTY_NAME is not requested.
  * TaxSaleViewer/TaxSaleParcels_BuildingBlocks layer 0  "PARCELSTAXSALE"  (62,368 rows, tax years 2008-2025): the County's tax-sale history per parcel (TAXYEAR, STATUSNAME,
    STATUSDATE, MINIMUMBID). ACTIVE statuses (On List, Pending, Not Sold, Sold, Sold Lien, Payment Plan, Bankruptcy, County Lien, Court Order) count as tax distress;
    Owner Redeemed / Satisfied / Deed Issued / Surrendered / Removed / Deleted ... do not.
  * RequestIndy/OpenRequestforService layer 0  (192,111 open 311 requests; INCIDENT_ADDRESS, KEYWORD, SUB_CATEGORY, OPENED, STATUS; no requester fields is requested): only
    KEYWORD in {Unsafe Building, Property and Zoning Violations, High Weeds and Grass}, joined by normalized street address. An open "Unsafe Building" REPORT is a code-
    enforcement signal, not an official unsafe-building order or a demolition list; nothing on this server publishes those.
  NOT on this server (checked folder by folder, nothing invented): last sale date / price, deed date, year built, building square feet (ESTSQFT is LOT area), use code beyond
  PROPERTY_SUB_CLASS, tax-delinquency dollar amounts for the current bill, official unsafe-building / demolition lists, an out-of-state registered agent for landlords.
  So the "low basis / long ownership / building age" rubric items cannot be scored here; the low assessed-improvement-value item is the only proxy. Pair the output with the
  Marion County Recorder / Auditor sales-disclosure data for basis.

Access rules (CLAUDE.md "Data-source access rules"): robots.txt of gis.indy.gov is read first (the host returns 404, i.e. no robots.txt: nothing is disallowed; a 200 file is
parsed for the REST path; 401 / 403 / 5xx / unreachable fails CLOSED and the run stops). data.indy.gov (the open-data portal, `Crawl-delay: 60`) is never requested. Every request
goes through `core.http.PoliteSession` (1.5 s per host, retries with backoff, 12-hour disk cache) with a generic User-Agent; one request at a time; a 401 / 403 / 429 that
survives the retries raises `Refused`, stops the run and is never worked around (cached pages make a re-run resume where it stopped). Paging uses resultOffset. Every query lists
its outFields.

FILTERS (applied in this order; every drop is counted): parcel record exists; postal city INDIANAPOLIS; PROPERTY_CLASS RESIDENTIAL with a 1-4 family sub-class (510-515, 520-524,
530-531: lots, condos and "other residential structure" are out); owner is a PRIVATE ENTITY (LLC / INC / CORP / LP / PROPERTIES / HOLDINGS ...): never an individual, estate or trust,
government, land bank, lender / bank / servicer, housing authority, church or nonprofit, nor an institutional single-family-rental vehicle ("... BORROWER LLC", Progress Residential,
Invitation Homes ... or an owner with 50+ Marion parcels); owner mailing address is on record and is NOT the property (absentee). A parcel enters the pool only through a hard
distress list: the Abandoned / Vacant layer or an active tax-sale record.

SCORE (100 points, every component is stored and printed as a why-flag):
  25  Abandoned & Vacant list      Abandoned 25, Vacant 18
  20  tax-sale status              latest active tax year: current cycle 20, one earlier 15, two to three earlier 10, older 5
  12  open 311 code signals        Unsafe Building 8 + Property and Zoning Violations 4 + High Weeds 2, capped at 12 (requests opened in the last 5 years)
  12  absentee mailing             out of state / foreign 12, Indiana city other than Indianapolis 7, Indianapolis but another address 3
  10  portfolio                    entity owns 2-4 Marion parcels 3, 5-9 5, 10-49 7; +3 when the parcel is on the registered-landlord list
   6  low assessed improvements    improvement value <= $30,000 6, <= $70,000 3 (proxy for condition / basis; no sale data exists here)
   5  priority ZIP                 46201 46203 46205 46208 46218 46219 46221 46222 46226 (a boost, not a restriction)
  10  signal stacking              two distinct families among {Abandoned/Vacant, tax sale, 311 code} +4, all three +10

CAVEATS: owner fields are the Assessor's bill-to names and mailing addresses, not deeds; an owner may have sold, and a "Deed Issued" tax sale can mean the name is stale. The
Abandoned / Vacant status is a City list of unknown age and an address-point join, not an inspection. An entity name still needs a free Indiana Secretary of State INBiz lookup for its
registered agent / principals. Individuals' names are never printed or stored by this tool (an entity record that also lists a person keeps only the entity's name; the portfolio count
uses the raw bill-to string in memory only). Nothing here is legal advice. Indiana IC 32-21-16.5 requires a specific disclosure sentence in solicitations to owners; this tool sends
nothing, and any outreach must be reviewed against that statute first. The full CSV (data/indy/targets_<YYYYMMDD>.csv, chmod 600) is git-ignored and holds mailing addresses.

    python scripts/indy_distress_engine.py --run [--top 25] [--refresh] [--csv PATH]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib import robotparser

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import detroit_blight_demo_engine as eng  # noqa: E402  (Fetcher paging pattern, Refused, chunks)

HOST = "https://gis.indy.gov"
BASE = f"{HOST}/server/rest/services"
ROBOTS_URL = f"{HOST}/robots.txt"
GENERIC_UA = "indy-opendata-research/1.0 (public records research)"
OUT_DIR = ROOT / "data" / "indy"

# layer key -> (service path, layer id). Verified live 2026-11-27 (`?f=json`).
LAYERS: dict[str, tuple[str, int]] = {
    "parcels": ("MapIndy/MapIndyProperty", 10),
    "abandoned": ("MapIndy/MapIndyProperty", 16),
    "landlords": ("MapIndy/MapIndyProperty", 27),
    "taxsale": ("TaxSaleViewer/TaxSaleParcels_BuildingBlocks", 0),
    "requests": ("RequestIndy/OpenRequestforService", 0),
}

PRIORITY_ZIPS = frozenset({"46201", "46203", "46205", "46208", "46218", "46219", "46221", "46222", "46226"})
ONE_TO_FOUR_FAMILY = frozenset({510, 511, 512, 513, 514, 515, 520, 521, 522, 523, 524, 530, 531})
ACTIVE_TAX_STATUSES = ("On List", "Pending", "Not Sold", "Sold", "Sold Lien", "Payment Plan", "Bankruptcy", "County Lien", "Court Order")
CODE_KEYWORDS = {"Unsafe Building": "unsafe", "Property and Zoning Violations": "zoning", "High Weeds and Grass": "weeds"}
INSTITUTION_PARCELS = 50
CODE_WINDOW_YEARS = 5

POINTS = {"av": 25, "tax": 20, "code": 12, "absentee": 12, "portfolio": 10, "low_av": 6, "zip": 5, "stack": 10}
assert sum(POINTS.values()) == 100

PARCEL_FIELDS = ("PARCEL_I,PARCEL_C,STATEPARCELNUMBER,STNUMBER,PRE_DIR,FULL_STNAME,CITY,ZIPCODE,FULLOWNERNAME,OWNERADDRESS,OWNERADDRESS2,OWNERCITY,OWNERSTATE,OWNERZIP,"
                 "OWNERFOREIGNSTATE,OWNERFOREIGNCOUNTRY,PROPERTY_CLASS,PROPERTY_SUB_CLASS,PROPERTY_SUB_CLASS_DESCRIPTION,"
                 "ASSESSORYEAR_LANDTOTAL,ASSESSORYEAR_IMPTOTAL,ASSESSORYEAR_TOTALAV")

# -- owner classification -----------------------------------------------------------------------------------------------------
_GOV = re.compile(r"\b(CITY OF|TOWN OF|COUNTY OF|MARION COUNTY|STATE OF|UNITED STATES|U S A|USA|HUD|SECRETARY OF|HOUSING AUTHORITY|METROPOLITAN DEVELOPMENT|"
                  r"DEPARTMENT OF|DEPT OF|REDEVELOPMENT|PUBLIC SCHOOLS?|SCHOOL (CITY|CORP|CORPORATION|DISTRICT|TOWNSHIP)|TOWNSHIP|BOARD OF|COMMISSIONERS?|"
                  r"TREASURER|SHERIFF|LAND BANK|INDY LAND|RENEW INDIANAPOLIS|AUTHORITY|MUNICIPAL|INDIANA HOUSING|INDIANAPOLIS HOUSING|CIVIL CITY)\b")
_LENDER = re.compile(r"\b(BANK|BANC|BANCORP|MORTGAGE|MTG|SAVINGS|CREDIT UNION|TRUST COMPANY|NATIONAL ASSOCIATION|NATL ASSN|FSB|SERVICING|SERVICER|LOAN|LOANS|"
                     r"FANNIE MAE|FREDDIE MAC|FHLMC|FNMA|FEDERAL NATIONAL|FEDERAL HOME LOAN|NATIONSTAR|OCWEN|MR COOPER|WELLS FARGO|CITIMORTGAGE|"
                     r"CERTIFICATEHOLDERS?|AS TRUSTEE|TRUSTEE FOR|SECURITIZ\w*|ASSET BACKED|REO)\b")
_NONPROFIT_STRONG = re.compile(r"\b(CHURCH|CHURCHES|MINISTR(Y|IES)|TEMPLE|MOSQUE|SYNAGOGUE|CATHEDRAL|DIOCESE|ARCHDIOCESE|CONGREGATION|BAPTIST|FOUNDATION|"
                               r"HABITAT FOR HUMANITY|COMMUNITY DEVELOPMENT|NON ?PROFIT|CHARIT\w*|SALVATION ARMY|UNIVERSITY|HOSPITAL)\b")
_NONPROFIT_WEAK = re.compile(r"\b(NEIGHBORHOOD|CDC|COALITION|ASSOCIATION|ASSN|MISSION|COLLEGE|SCHOOL)\b")        # a corporate suffix can make these a business name
_ENTITY = re.compile(r"\b(LLC|L ?L ?C|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|LLP|LLLP|PLLC|CO|COMPANY|PROPERTIES|PROPERTY|HOLDINGS?|INVESTMENTS?|INVESTORS?|"
                     r"REALTY|REAL ESTATE|VENTURES?|ENTERPRISES?|PARTNERS|PARTNERSHIP|GROUP|CAPITAL|HOMES|MANAGEMENT|FUND|ASSOCIATES|DEVELOPMENT|ACQUISITIONS?|"
                     r"EQUITY|RENTALS?|REI|ASSETS?|BORROWER|RESIDENTIAL|BUILDERS?|CONSTRUCTION|REHAB|REHABS|FLIPS?|HOUSING)\b")
_SUFFIX_ONLY = re.compile(r"^(LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|LLP|LLLP|PLLC|CO)\.?$")
_CORP_SUFFIX = re.compile(r"\b(LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|LLP|LLLP|PLLC)\b")
_ESTATE = re.compile(r"(?<!REAL )\bESTATE\b|\bHEIRS\b|\bDECEASED\b|\bDEC D\b|\bLIVING TRUST\b|\bREVOCABLE\b|\bFAMILY TRUST\b|\bTRUST\b|\bTRUSTEE\b|\bET AL\b|\bLIFE ESTATE\b")
_INSTITUTIONAL = re.compile(r"\bBORROWER\b|\bPROGRESS RESIDENTIAL\b|\bINVITATION HOMES\b|\bAMERICAN HOMES 4 RENT\b|\bAMH\b|\bTRICON\b|\bPRETIUM\b|\bFIRSTKEY\b|\bVINEBROOK\b|"
                            r"\bMAIN STREET RENEWAL\b|\bSFR\b|\bOPENDOOR\b|\bOFFERPAD\b|\bHOME PARTNERS\b|\bCERBERUS\b|\bSTARWOOD\b|\bCOLONY AMERICAN\b")

_SUFFIX_WORDS = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "DRIVE": "DR", "BOULEVARD": "BLVD", "COURT": "CT", "PLACE": "PL", "LANE": "LN", "CIRCLE": "CIR",
                 "TERRACE": "TER", "PARKWAY": "PKWY", "HIGHWAY": "HWY", "WAY": "WAY", "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W"}
_UNIT_WORDS = {"APT", "UNIT", "STE", "SUITE", "BLDG", "FL", "FLOOR", "RM", "ROOM", "LOT"}


def _squash(raw: str | None) -> str:
    text = str(raw or "").upper().replace("&", " & ")
    text = re.sub(r"[^A-Z0-9%& ,]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _flat(raw: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", _squash(raw))).strip()


def clean_owner(raw: str | None) -> str:
    """'ACME LLC, , , ' -> 'ACME LLC' (the Assessor pads FULLOWNERNAME with empty owner slots)."""
    return ", ".join(s.strip() for s in str(raw or "").split(",") if s.strip())


def entity_names(raw: str | None) -> list[str]:
    """The entity portion(s) of a bill-to string. Person segments ('SAMPLE, JOHN') are dropped, a bare suffix segment ('LLC') joins the segment before it."""
    segs = [s.strip() for s in str(raw or "").split(",") if s.strip()]
    merged: list[str] = []
    for s in segs:
        if merged and _SUFFIX_ONLY.match(_flat(s)):
            merged[-1] = f"{merged[-1]} {s}"                      # 'ACME PROPERTIES' + 'LLC'
        else:
            merged.append(s)
    out = []
    for s in merged:
        flat = _flat(s)
        if flat and (_ENTITY.search(flat) or _CORP_SUFFIX.search(flat)) and not _GOV.search(flat) and not _LENDER.search(flat):
            out.append(s.lstrip("% ").strip())
    return out


def owner_kind(raw: str | None) -> str:
    """GOV / LENDER / NONPROFIT / ENTITY / ESTATE / INDIVIDUAL / UNKNOWN for a FULLOWNERNAME. Only ENTITY is a target."""
    flat = _flat(raw)
    if not flat:
        return "UNKNOWN"
    if _GOV.search(flat):
        return "GOV"
    if _LENDER.search(flat):
        return "LENDER"
    if _NONPROFIT_STRONG.search(flat) or (_NONPROFIT_WEAK.search(flat) and not _CORP_SUFFIX.search(flat)):
        return "NONPROFIT"
    if _ESTATE.search(flat) and not _CORP_SUFFIX.search(flat):
        return "ESTATE"
    if entity_names(raw):
        return "ENTITY"
    if _NONPROFIT_WEAK.search(flat):
        return "NONPROFIT"
    return "INDIVIDUAL"


def is_institutional(raw: str | None) -> bool:
    """Securitized / institutional single-family-rental vehicles: not one-off sellers."""
    return bool(_INSTITUTIONAL.search(_flat(raw)))


def entity_label(raw: str | None) -> str:
    """The printable owner: the entity name(s) only, never a co-listed person."""
    return " / ".join(entity_names(raw))[:60]


# -- addresses ----------------------------------------------------------------------------------------------------------------
def norm_street(text: str | None) -> str:
    """'3924 North Ridgeview Drive Apt 2' -> '3924 N RIDGEVIEW DR' (units cut, suffix / direction words abbreviated)."""
    words: list[str] = []
    for w in re.sub(r"[^A-Z0-9# ]", " ", str(text or "").upper()).split():
        if w.startswith("#") or w in _UNIT_WORDS:
            break
        words.append(_SUFFIX_WORDS.get(w, w))
    return " ".join(words)


def same_address(a: str | None, b: str | None) -> bool:
    na, nb = norm_street(a), norm_street(b)
    if not na or not nb:
        return False
    return na == nb or na.startswith(nb + " ") or nb.startswith(na + " ")


def property_address(p: dict[str, Any]) -> str:
    return " ".join(x for x in (str(p.get("STNUMBER") or "").strip(), str(p.get("PRE_DIR") or "").strip(), str(p.get("FULL_STNAME") or "").strip()) if x)


def mailing_class(p: dict[str, Any]) -> tuple[str, str]:
    """(kind, label): OWNER_OCCUPIED (mailing address is the property) / OUT_OF_STATE (a US state other than IN, or a foreign address) / IN_OTHER_CITY /
    LOCAL_LANDLORD (Indianapolis, another address) / UNKNOWN (no mailing address on record). A PO box never equals the property."""
    addr = f"{p.get('OWNERADDRESS') or ''} {p.get('OWNERADDRESS2') or ''}".strip()
    city = str(p.get("OWNERCITY") or "").strip().upper()
    state = str(p.get("OWNERSTATE") or "").strip().upper()
    foreign = str(p.get("OWNERFOREIGNSTATE") or p.get("OWNERFOREIGNCOUNTRY") or "").strip().upper()
    if not addr and not city and not state and not foreign:
        return "UNKNOWN", "no mailing address on record"
    if same_address(p.get("OWNERADDRESS"), property_address(p)):
        return "OWNER_OCCUPIED", "mailing address is the property"
    if foreign:
        return "OUT_OF_STATE", f"{city.title() or foreign.title()}, {foreign.title()} (foreign)"
    if state and state != "IN":
        return "OUT_OF_STATE", f"{city.title()}, {state}"
    if city and city != "INDIANAPOLIS":
        return "IN_OTHER_CITY", f"{city.title()}, {state or 'IN'}"
    if not city and not state:
        return "UNKNOWN", "no mailing city on record"
    return "LOCAL_LANDLORD", f"{city.title() or 'Indianapolis'}, {state or 'IN'}"


# -- scoring ------------------------------------------------------------------------------------------------------------------
@dataclass
class Target:
    parcel_id: int
    state_parcel: str
    address: str
    zip_code: str
    owner_raw: str = ""
    owner_name: str = ""
    owner_kind: str = "UNKNOWN"
    mailing_kind: str = "UNKNOWN"
    mailing_label: str = ""
    mailing_address: str = ""
    mailing_city: str = ""
    mailing_state: str = ""
    mailing_zip: str = ""
    av_status: str = ""                       # Abandoned / Vacant / ""
    tax_year: int | None = None               # latest ACTIVE tax-sale year
    tax_status: str = ""
    tax_min_bid: float | None = None
    unsafe: int = 0                           # open 311 requests by kind, in the window
    zoning: int = 0
    weeds: int = 0
    code_latest: str = ""
    owner_parcels: int = 0                    # Marion parcels (all classes) under the same bill-to name
    landlord_reg: str = ""
    landlord_props: int = 0
    sub_class: str = ""
    land_av: float | None = None
    imp_av: float | None = None
    total_av: float | None = None
    last_sale: str = ""                       # not published on this server
    score: int = 0
    families: int = 0
    reasons: list[str] = field(default_factory=list)
    parts: dict[str, int] = field(default_factory=dict)


def tax_points(year: int | None, now_year: int) -> int:
    if year is None:
        return 0
    age = now_year - year
    return 20 if age <= 1 else 15 if age == 2 else 10 if age <= 4 else 5


def score(t: Target, now_year: int | None = None, zips: Iterable[str] = PRIORITY_ZIPS) -> Target:
    """The explainable 100-point rubric (see the module docstring); stores every component in `t.parts` and a why-flag per point source."""
    now_year = now_year or date.today().year
    parts: dict[str, int] = {}
    why: list[str] = []
    if t.av_status:
        parts["av"] = POINTS["av"] if t.av_status.lower().startswith("aband") else 18
        why.append(f"{t.av_status.upper()} list")
    tp = tax_points(t.tax_year, now_year)
    if tp:
        parts["tax"] = tp
        why.append(f"tax sale {t.tax_year}: {t.tax_status}" + (f" (min bid ${t.tax_min_bid:,.0f})" if t.tax_min_bid else ""))
    code = min(POINTS["code"], (8 if t.unsafe else 0) + (4 if t.zoning else 0) + (2 if t.weeds else 0))
    if code:
        parts["code"] = code
        bits = [f"{n} {lab}" for n, lab in ((t.unsafe, "unsafe-bldg"), (t.zoning, "zoning/property"), (t.weeds, "weeds")) if n]
        why.append("open 311: " + ", ".join(bits) + (f" (latest {t.code_latest})" if t.code_latest else ""))
    if t.mailing_kind == "OUT_OF_STATE":
        parts["absentee"] = 12
        why.append(f"out-of-state mailing ({t.mailing_label})")
    elif t.mailing_kind == "IN_OTHER_CITY":
        parts["absentee"] = 7
        why.append(f"Indiana mailing ({t.mailing_label})")
    elif t.mailing_kind == "LOCAL_LANDLORD":
        parts["absentee"] = 3
        why.append("absentee, Indianapolis mailing")
    pf = 0
    if 2 <= t.owner_parcels <= 4:
        pf = 3
    elif 5 <= t.owner_parcels <= 9:
        pf = 5
    elif t.owner_parcels >= 10:
        pf = 7
    if pf:
        why.append(f"entity owns {t.owner_parcels} Marion parcels")
    if t.landlord_reg:
        pf += 3
        why.append(f"registered landlord (reg {t.landlord_reg}: {t.landlord_props} properties)")
    if pf:
        parts["portfolio"] = min(POINTS["portfolio"], pf)
    if t.imp_av is not None and t.imp_av <= 30000:
        parts["low_av"] = 6
        why.append(f"improvements assessed ${t.imp_av:,.0f}")
    elif t.imp_av is not None and t.imp_av <= 70000:
        parts["low_av"] = 3
        why.append(f"improvements assessed ${t.imp_av:,.0f}")
    if t.zip_code in set(zips):
        parts["zip"] = POINTS["zip"]
        why.append(f"priority ZIP {t.zip_code}")
    t.families = sum(1 for k in ("av", "tax", "code") if parts.get(k))
    if t.families >= 3:
        parts["stack"] = 10
        why.append("3 distress families stacked")
    elif t.families == 2:
        parts["stack"] = 4
        why.append("2 distress families stacked")
    t.parts, t.reasons, t.score = parts, why, sum(parts.values())
    return t


def eligible_parcel(p: dict[str, Any], *, owner_total: int | None = None) -> tuple[bool, str]:
    """Indianapolis, residential 1-4 family, private entity, not institutional. (Absentee and the distress lists are checked by the caller.)"""
    if str(p.get("CITY") or "").strip().upper() != "INDIANAPOLIS":
        return False, "outside the Indianapolis postal city"
    if str(p.get("PROPERTY_CLASS") or "").strip().upper() != "RESIDENTIAL":
        return False, f"class {str(p.get('PROPERTY_CLASS') or '').title() or 'blank'}"
    try:
        sub = int(p.get("PROPERTY_SUB_CLASS"))
    except (TypeError, ValueError):
        sub = -1
    if sub not in ONE_TO_FOUR_FAMILY:
        return False, "not a 1-4 family dwelling (lot / condo / other residential structure)"
    kind = owner_kind(p.get("FULLOWNERNAME"))
    if kind != "ENTITY":
        return False, {"GOV": "owner is government / land bank / housing authority", "LENDER": "owner is a lender / servicer", "NONPROFIT": "owner is a church / nonprofit / association",
                       "ESTATE": "owner is an estate / trust", "INDIVIDUAL": "owner is an individual", "UNKNOWN": "no owner on record"}[kind]
    if is_institutional(p.get("FULLOWNERNAME")):
        return False, "institutional single-family-rental vehicle"
    if owner_total is not None and owner_total >= INSTITUTION_PARCELS:
        return False, f"institutional portfolio ({INSTITUTION_PARCELS}+ Marion parcels)"
    return True, ""


# -- access: robots.txt, the HTTP layer ----------------------------------------------------------------------------------------
class RobotsDisallowed(eng.Refused):
    """robots.txt forbids the REST path, or could not be read: the run stops (fail closed)."""


Refused = eng.Refused


def robots_decision(status: int | None, text: str, rest_path: str, user_agent: str = GENERIC_UA) -> tuple[bool, str]:
    """(allowed, note). 404 / 410 = the host publishes no robots.txt, so nothing is disallowed; 200 = parse it; any other status or no answer fails closed."""
    if status in (404, 410):
        return True, f"robots.txt returns {status}: the host publishes none, nothing is disallowed"
    if status == 200:
        rp = robotparser.RobotFileParser()
        rp.parse(text.splitlines())
        if rp.can_fetch(user_agent, f"{HOST}{rest_path}"):
            return True, f"robots.txt allows {rest_path}"
        return False, f"robots.txt disallows {rest_path}"
    return False, f"robots.txt could not be read (status {status}); failing closed"


class Fetcher(eng.Fetcher):
    """`query(layer_key, params)` -> attribute dicts (pages through resultOffset). Same paging / refusal pattern as the Detroit engine; the URL builder differs
    (`<service>/MapServer/<id>/query` on gis.indy.gov instead of a FeatureServer). Tests replace this with a fake."""

    def __init__(self, *, min_interval: float = 1.5, cache_hours: float = 12.0, session=None):
        had_session = session is not None
        super().__init__(min_interval=min_interval, cache_hours=cache_hours, session=session)
        if not had_session:
            self.session.session.headers["User-Agent"] = GENERIC_UA        # never the operator's contact details
        self.robots_note = ""

    def check_robots(self) -> str:
        from core.http import FetchError
        self.requests += 1
        status: int | None
        try:
            resp = self.session.get(ROBOTS_URL)
            status, text = resp.status_code, resp.text
        except FetchError as exc:
            status, text = exc.status, ""
        except Exception as exc:                                           # network down, DNS, TLS: nothing is assumed
            status, text = None, ""
            self.robots_note = f"robots.txt unreachable ({type(exc).__name__})"
        service, layer = LAYERS["parcels"]
        allowed, note = robots_decision(status, text, f"/server/rest/services/{service}/MapServer/{layer}/query")
        self.robots_note = note
        if not allowed:
            raise RobotsDisallowed(f"{note}; stopping, nothing is worked around")
        return note

    def _post(self, layer: str, params: dict[str, Any]) -> dict[str, Any]:
        from core.http import FetchError
        service, lid = LAYERS[layer]
        url = f"{BASE}/{service}/MapServer/{lid}/query"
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


def _in_ints(values: Iterable[int]) -> str:
    return ",".join(str(int(v)) for v in values)


def _in_strs(values: Iterable[str]) -> str:
    return ",".join("'" + str(v).replace("'", "''") + "'" for v in values)


# -- aggregation (pure) -------------------------------------------------------------------------------------------------------
def aggregate_abandoned(rows: Iterable[dict[str, Any]]) -> dict[int, str]:
    """address-point rows -> {PARCEL_I: status}; 'Abandoned' wins over 'Vacant' on a parcel that carries both."""
    out: dict[int, str] = {}
    for r in rows:
        pid, st = r.get("PARCEL_I"), str(r.get("STATUS") or "").strip().title()
        if pid is None or not st:
            continue
        if out.get(int(pid)) != "Abandoned":
            out[int(pid)] = st
    return out


def tax_year_of(label: str | None) -> int | None:
    m = re.match(r"\s*(\d{4})", str(label or ""))
    return int(m.group(1)) if m else None


def aggregate_taxsale(rows: Iterable[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """tax-sale rows -> {PARCEL_I: {year, status, min_bid, rows}} for the most recent tax year whose status is ACTIVE."""
    out: dict[int, dict[str, Any]] = {}
    for r in rows:
        pid, year, status = r.get("PARCEL_I"), tax_year_of(r.get("TAXYEAR")), str(r.get("STATUSNAME") or "").strip()
        if pid is None or year is None or status not in ACTIVE_TAX_STATUSES:
            continue
        cur = out.setdefault(int(pid), {"year": year, "status": status, "min_bid": r.get("MINIMUMBID"), "rows": 0})
        cur["rows"] += 1
        if year > cur["year"]:
            cur.update(year=year, status=status, min_bid=r.get("MINIMUMBID"))
    return out


def aggregate_requests(rows: Iterable[dict[str, Any]], since: date | None = None) -> dict[str, dict[str, Any]]:
    """open 311 rows -> {normalized street: {unsafe, zoning, weeds, latest}} for requests opened on or after `since`."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        kind = CODE_KEYWORDS.get(str(r.get("KEYWORD") or "").strip())
        key = norm_street(r.get("INCIDENT_ADDRESS"))
        if not kind or not key:
            continue
        opened = r.get("OPENED")
        when = datetime.fromtimestamp(opened / 1000, tz=timezone.utc).date() if isinstance(opened, (int, float)) else None
        if since and when and when < since:
            continue
        cur = out.setdefault(key, {"unsafe": 0, "zoning": 0, "weeds": 0, "latest": ""})
        cur[kind] += 1
        if when and when.isoformat() > cur["latest"]:
            cur["latest"] = when.isoformat()
    return out


def aggregate_landlords(rows: Iterable[dict[str, Any]]) -> dict[str, tuple[str, int]]:
    """registry rows -> {parcel (string PARCEL_C): (registration number, properties under that registration)}."""
    by_reg: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        pc, reg = str(r.get("PARCEL_C") or "").strip(), str(r.get("REGISTRATION_NUMBER") or "").strip()
        if pc and reg:
            by_reg[reg].add(pc)
    return {pc: (reg, len(pcs)) for reg, pcs in by_reg.items() for pc in pcs}


def chunks(seq: list[Any], n: int) -> Iterable[list[Any]]:
    return eng.chunks(seq, n)


# -- the pipeline -------------------------------------------------------------------------------------------------------------
@dataclass
class Config:
    top: int = 25
    parcel_chunk: int = 250
    name_chunk: int = 40
    now_year: int = field(default_factory=lambda: date.today().year)
    zips: frozenset[str] = PRIORITY_ZIPS
    tax_since_year: int = 2018


def _sale_text(_p: dict[str, Any]) -> str:
    return ""                                                              # no sale date / price on any gis.indy.gov layer (see the docstring)


def fetch_owner_counts(fx: Any, names: list[str], cfg: Config) -> dict[str, int]:
    """bill-to name -> number of Marion parcels (any class) under exactly that name, via a server-side group-by on the survivors' names; if the server won't page a
    statistics query, the PARCEL_I rows are counted here instead."""
    out: dict[str, int] = {}
    stat = json.dumps([{"statisticType": "count", "onStatisticField": "OBJECTID", "outStatisticFieldName": "n"}])
    for part in chunks(sorted(set(names)), cfg.name_chunk):
        where = f"FULLOWNERNAME IN ({_in_strs(part)})"
        try:
            rows = fx.query("parcels", {"where": where, "groupByFieldsForStatistics": "FULLOWNERNAME", "outStatistics": stat})
            for r in rows:
                out[str(r.get("FULLOWNERNAME") or "")] = int(r.get("n") or 0)
        except RuntimeError:
            for r in fx.query("parcels", {"where": where, "outFields": "PARCEL_I,FULLOWNERNAME", "orderByFields": "OBJECTID"}):
                nm = str(r.get("FULLOWNERNAME") or "")
                out[nm] = out.get(nm, 0) + 1
    return out


def build(fx: Any, cfg: Config, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    pulled: dict[str, int] = {}
    if hasattr(fx, "check_robots"):
        log(f"robots: {fx.check_robots()}")
    # 1. the hard distress lists
    av_rows = fx.query("abandoned", {"where": "1=1", "outFields": "PARCEL_I,ADDRESS,ZIPCODE,STATUS", "orderByFields": "PARCEL_I,ADDRESS"})
    av = aggregate_abandoned(av_rows)
    pulled["abandoned_rows"], pulled["abandoned_parcels"] = len(av_rows), len(av)
    log(f"abandoned & vacant: {len(av_rows)} address rows on {len(av)} parcels")
    years = [f"{y} PAYABLE {y + 1}" for y in range(cfg.tax_since_year, cfg.now_year)]
    tax_rows = fx.query("taxsale", {"where": f"STATUSNAME IN ({_in_strs(ACTIVE_TAX_STATUSES)}) AND TAXYEAR IN ({_in_strs(years)})",
                                    "outFields": "PARCEL_I,TAXYEAR,STATUSNAME,STATUSDATE,MINIMUMBID", "orderByFields": "OBJECTID"})
    tax = aggregate_taxsale(tax_rows)
    pulled["taxsale_rows"], pulled["taxsale_parcels"] = len(tax_rows), len(tax)
    log(f"tax sale: {len(tax_rows)} active rows on {len(tax)} parcels")
    ids = sorted(set(av) | set(tax))
    pulled["candidate_parcels"] = len(ids)
    log(f"candidate parcels (either list): {len(ids)}; joining the Assessor parcel layer")
    # 2. owners, mailing address, class, assessed values
    parcels: dict[int, dict[str, Any]] = {}
    for part in chunks(ids, cfg.parcel_chunk):
        for r in fx.query("parcels", {"where": f"PARCEL_I IN ({_in_ints(part)})", "outFields": PARCEL_FIELDS, "orderByFields": "OBJECTID"}):
            parcels[int(r["PARCEL_I"])] = r
    pulled["parcel_records"] = len(parcels)
    dropped: dict[str, int] = defaultdict(int)
    stage: list[dict[str, Any]] = []
    for pid in ids:
        p = parcels.get(pid)
        if not p:
            dropped["no parcel record"] += 1
            continue
        ok, why = eligible_parcel(p)
        if not ok:
            dropped[why] += 1
            continue
        mk, ml = mailing_class(p)
        if mk == "OWNER_OCCUPIED":
            dropped["not absentee (mailing address is the property)"] += 1
            continue
        if mk == "UNKNOWN":
            dropped["no mailing address on record"] += 1
            continue
        stage.append(p)
    log(f"entity-owned absentee 1-4 family on a distress list: {len(stage)}")
    # 3. portfolio sizes, landlord registry, open 311 signals (all keyed on the survivors)
    counts = fetch_owner_counts(fx, [str(p.get("FULLOWNERNAME") or "") for p in stage], cfg)
    ll_rows = fx.query("landlords", {"where": "1=1", "outFields": "PARCEL_C,REGISTRATION_NUMBER", "orderByFields": "OBJECTID"})
    landlords = aggregate_landlords(ll_rows)
    pulled["landlord_rows"] = len(ll_rows)
    since = date.today() - timedelta(days=365 * CODE_WINDOW_YEARS)
    kw = _in_strs(CODE_KEYWORDS)
    req_rows = fx.query("requests", {"where": f"KEYWORD IN ({kw})", "outFields": "INCIDENT_ADDRESS,KEYWORD,OPENED", "orderByFields": "OBJECTID"})
    reqs = aggregate_requests(req_rows, since)
    pulled["request_rows"] = len(req_rows)
    log(f"landlord registry rows: {len(ll_rows)}; open 311 rows: {len(req_rows)}")
    survivors: list[Target] = []
    for p in stage:
        raw = str(p.get("FULLOWNERNAME") or "")
        total = counts.get(raw, 0)
        if total >= INSTITUTION_PARCELS:
            dropped[f"institutional portfolio ({INSTITUTION_PARCELS}+ Marion parcels)"] += 1
            continue
        pid = int(p["PARCEL_I"])
        mk, ml = mailing_class(p)
        tx, rq = tax.get(pid, {}), reqs.get(norm_street(property_address(p)), {})
        ll = landlords.get(str(p.get("PARCEL_C") or "").strip())
        mail = ", ".join(x for x in (str(p.get("OWNERADDRESS") or "").strip(), str(p.get("OWNERADDRESS2") or "").strip(), str(p.get("OWNERCITY") or "").strip(),
                                     str(p.get("OWNERSTATE") or p.get("OWNERFOREIGNSTATE") or "").strip(), str(p.get("OWNERZIP") or "").strip()) if x)
        t = Target(parcel_id=pid, state_parcel=str(p.get("STATEPARCELNUMBER") or ""), address=_title(property_address(p)), zip_code=str(p.get("ZIPCODE") or "")[:5],
                   owner_raw=raw, owner_name=entity_label(raw), owner_kind="ENTITY", mailing_kind=mk, mailing_label=ml, mailing_address=mail,
                   mailing_city=str(p.get("OWNERCITY") or "").strip().title(), mailing_state=str(p.get("OWNERSTATE") or p.get("OWNERFOREIGNSTATE") or "").strip().upper(),
                   mailing_zip=str(p.get("OWNERZIP") or "").strip(), av_status=av.get(pid, ""), tax_year=tx.get("year"), tax_status=tx.get("status", ""),
                   tax_min_bid=tx.get("min_bid"), unsafe=rq.get("unsafe", 0), zoning=rq.get("zoning", 0), weeds=rq.get("weeds", 0), code_latest=rq.get("latest", ""),
                   owner_parcels=total, landlord_reg=ll[0] if ll else "", landlord_props=ll[1] if ll else 0,
                   sub_class=str(p.get("PROPERTY_SUB_CLASS_DESCRIPTION") or ""), land_av=p.get("ASSESSORYEAR_LANDTOTAL"), imp_av=p.get("ASSESSORYEAR_IMPTOTAL"),
                   total_av=p.get("ASSESSORYEAR_TOTALAV"), last_sale=_sale_text(p))
        survivors.append(score(t, cfg.now_year, cfg.zips))
    survivors.sort(key=rank_key)
    return {"targets": survivors, "dropped": dict(dropped), "pulled": pulled, "requests": fx.requests, "robots": getattr(fx, "robots_note", "")}


def rank_key(t: Target) -> tuple[Any, ...]:
    return (-t.score, -t.families, -(t.tax_year or 0), -t.owner_parcels, t.parcel_id)


def _title(text: str) -> str:
    try:
        from core.text import postal_title
        return postal_title(text)
    except Exception:
        return text.title()


# -- output -------------------------------------------------------------------------------------------------------------------
def _money(v: float | None) -> str:
    return f"${v:,.0f}" if v else "n/a"


def render_table(targets: list[Target], top: int) -> str:
    head = f"{'#':>2} {'pts':>3}  {'address':<26} {'zip':<5}  {'state parcel id':<26} {'owner entity':<34} {'owner mailing':<22} {'assessed':>9}  {'last sale':<9}"
    lines = [head, "-" * len(head)]
    for i, t in enumerate(targets[:top], 1):
        mail = f"{t.mailing_city}, {t.mailing_state}"[:22]
        lines.append(f"{i:>2} {t.score:>3}  {t.address[:26]:<26} {t.zip_code:<5}  {t.state_parcel[:26]:<26} {t.owner_name[:34]:<34} {mail:<22} {_money(t.total_av):>9}  {t.last_sale or 'n/a':<9}")
        lines.append(f"       why: {'; '.join(t.reasons)}")
    return "\n".join(lines)


def csv_safe(v: Any) -> Any:
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


CSV_COLS = ["rank", "score", "parcel_i", "state_parcel", "address", "zip", "owner_entity", "mailing_kind", "mailing_state", "mailing_city", "mailing_zip", "mailing_address",
            "av_status", "tax_year", "tax_status", "tax_min_bid", "open_311_unsafe", "open_311_zoning", "open_311_weeds", "owner_marion_parcels", "landlord_registration",
            "landlord_properties", "land_av", "improvement_av", "total_av", "sub_class", "last_sale", "families", "reasons", "score_parts"]


def write_csv(targets: list[Target], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLS)
        for i, t in enumerate(targets, 1):
            row = [i, t.score, t.parcel_id, t.state_parcel, t.address, t.zip_code, t.owner_name, t.mailing_kind, t.mailing_state, t.mailing_city, t.mailing_zip, t.mailing_address,
                   t.av_status, t.tax_year or "", t.tax_status, t.tax_min_bid or "", t.unsafe, t.zoning, t.weeds, t.owner_parcels, t.landlord_reg, t.landlord_props or "",
                   t.land_av or "", t.imp_av or "", t.total_av or "", t.sub_class, t.last_sale, t.families, "; ".join(t.reasons), json.dumps(t.parts, sort_keys=True)]
            w.writerow([csv_safe(v) for v in row])
    path.chmod(0o600)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--run", action="store_true", help="query gis.indy.gov's public ArcGIS services (read-only) and rank the targets")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--refresh", action="store_true", help="ignore the 12-hour response cache")
    ap.add_argument("--csv", default=None, help="where to write the full local CSV (default data/indy/targets_<date>.csv, git-ignored, chmod 600)")
    args = ap.parse_args(argv)
    if not args.run:
        ap.print_help()
        return 0
    cfg = Config(top=args.top)
    fx = Fetcher(cache_hours=0.0 if args.refresh else 12.0)
    started = time.time()
    try:
        res = build(fx, cfg, log=lambda s: print(s, file=sys.stderr, flush=True))
    except Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    path = write_csv(res["targets"], Path(args.csv) if args.csv else OUT_DIR / f"targets_{date.today():%Y%m%d}.csv")
    print(render_table(res["targets"], cfg.top))
    print(f"\n{len(res['targets'])} ranked targets; pulled: {json.dumps(res['pulled'])}; dropped: {json.dumps(res['dropped'])}; "
          f"{res['requests']} requests in {time.time() - started:.0f}s; full local CSV (git-ignored, chmod 600): {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
