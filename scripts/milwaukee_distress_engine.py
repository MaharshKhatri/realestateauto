#!/usr/bin/env python3
"""Milwaukee absentee-entity distress engine (read-only research; it contacts no one and sends nothing).

Goal: the TOP 25 privately owned, absentee (owner mailing address is not the property), LLC / corporation-owned, DISTRESSED one-to-four-unit residential parcels in the City
of Milwaukee, Wisconsin, from the City's free open data. These are direct-to-owner leads (Wisconsin's state real estate transfer fee is 0.30%, $3 per $1,000).

SOURCES (data.milwaukee.gov, verified live 2026-11-27; the dataset slugs come from the site's own sitemap, the resource ids and file names from the download redirect):
  * mprop       dataset `mprop`, resource 0a2c7f31-cd15-4151-8222-09dd57d5f16d, mprop.csv (Master Property Record, 159,950 parcels, 90 MB, refreshed daily):
                TAXKEY, HOUSE_NR_LO/HI, SDIR, STREET, STTYPE, GEO_ZIP_CODE, LAND_USE, NR_UNITS, YR_BUILT, BLDG_AREA, C_A_LAND / C_A_IMPRV / C_A_TOTAL (current assessment),
                CONVEY_DATE / CONVEY_TYPE / CONVEY_FEE, OWNER_NAME_1/2/3, OWNER_MAIL_ADDR, OWNER_CITY_STATE, OWNER_ZIP, OWN_OCPD.
  * vacant      dataset `accelavacantbuilding`, resource 46dca88b-fec0-48f1-bda6-7296249ea61f, accelavacantbuilding.csv (Vacant Building Registration, 1,791 rows):
                PARCELNBR (= TAXKEY), DATEOPENED, ADDRFULLLINE, LANDUSE, VALUEIMPROVED, ZipCode.
  * delinquent  dataset `delinquent-real-estate-tax-accounts`, resource 8f1367e1-6f8f-44cc-8ed6-2eecd8267ec7, delqreweb.xlsx ("Balance as of 11-05-26", one row per tax key and levy
                year): Levy Year, Tax Key #, Property Address, Owner's Name, Owner's Mailing Address, City, State, Zip, Total Tax Principal (principal only: no interest or penalties).
  * absentee    dataset `citypropertymailinglistownerabsentee`, resource 5dc7f968-d7ee-47e8-ba6f-f8562f3fc619, citypropertymailinglistownerabsentee.csv (the City's own absentee-owner
                mailing list, 202,306 rows, no tax key): used only to CORROBORATE the absentee test (property address + ZIP match), never to rank.

WHAT DOES NOT EXIST / DOES NOT WORK (read this before trusting any "raze" or "tax" claim):
  * MPROP's TAX_DELQ, BI_VIOL and RAZE_STATUS columns are PLACEHOLDERS in the published file: in all 159,950 rows TAX_DELQ = "99999", BI_VIOL = "XXXX", RAZE_STATUS = "9". They carry
    no information, so this engine does NOT use them. Delinquency comes from the delinquent-tax workbook, vacancy from the Vacant Building Registration, and "raze / no structure"
    is inferred ONLY from a residential land-use parcel with no building area and no assessed improvements (reported separately as LOT_VALUE_ONLY). There is no open raze-order or
    condemnation dataset on the portal.
  * There is no sale PRICE column. CONVEY_FEE is the transfer fee paid on the last conveyance, so the price printed is IMPLIED = fee / 0.003 (marked "~"); exempt transfers pay $0
    (no price shown), and the fee is rounded up per $500 of value.
  * The CKAN Datastore API (`/api/3/action/datastore_search[_sql]`) is DISALLOWED by data.milwaukee.gov's robots.txt (`Disallow: /api/` and `/datastore/*`), the dataset / resource HTML
    pages answer 403 "Turnstile verification required" (a CAPTCHA; never solved or bypassed), and `Crawl-delay: 10` applies. So this tool uses neither. It uses the one route robots.txt
    allows and the site publishes for exactly this purpose: `/dataset/<slug>/resource/<id>/download` (a 302 to the file on the site's public S3 bucket). Four small files, one
    request each plus the redirect, 10 seconds apart, cached 12 hours. robots.txt is read first on every run and the run FAILS CLOSED if it cannot be read or disallows a path.

FILTERS (all must hold): LAND_USE 8810 (single family), 8820 (two family) or 8830 with 3-4 units; never a condo (8811), vacant lot, mixed-use, or a building with more than 4 units;
owner is a private entity (LLC / INC / CORP / LTD / LP / LLP or a "PROPERTIES / HOLDINGS / INVESTMENTS / REALTY ..." style name) and never an individual, an estate / trust, the
City / a government body / a housing authority, a lender / bank / servicer, or a church / nonprofit / association; the owner's mailing address is NOT the property; and at least one
distress signal is on record (an open Vacant Building Registration, or delinquent real estate tax principal of at least $250). Parcels with no structure on record are listed
separately as LOT_VALUE_ONLY and are not ranked as rehab / resell targets.

SCORE (100 points, every point is explained in the row's reasons):
  25  Vacant Building Registration open (20) + registered 24+ months ago (5)
  25  Delinquent tax: 1 / 2 / 3+ levy years = 8 / 14 / 18, plus $2,500+ / $5,000+ / $10,000+ unpaid principal = +3 / +5 / +7
  15  Owner mailing: out of state 15, another Wisconsin city 9, Milwaukee (a different address) 4
  10  Portfolio: the entity owns 2-4 / 5-9 / 10+ Milwaukee parcels = 5 / 8 / 10
  15  Tenure + basis: owned 5+ / 10+ / 15+ years = 3 / 6 / 8; implied last price under 75% / 50% of the current assessment = +4 / +7
   5  Building age: built <= 1920 / 1940 / 1960 / 1980 = 5 / 4 / 3 / 1
   5  ZIP in 53206 53208 53209 53210 53212 53215 53216 53218 (a boost, never a restriction)

CAVEATS: owner and taxpayer fields are BILL-TO names and mailing addresses, not deeds: confirm ownership with a title search / the Register of Deeds and the Wisconsin DFI entity
record (free) before any approach. The tax workbook is a 11-05-26 snapshot of principal only; payments since are not reflected. An entity's mailing address can be a person's home, so
it is never printed (the git-ignored local CSV keeps it). Wisconsin Stat. 710.13 requires a wholesaler to give the seller written notice of its wholesaler status before a purchase
agreement is made; Milwaukee also runs its own vacant-building, nuisance and code-enforcement rules. Nothing here is legal advice, nothing is marketed, and no outreach is sent by this tool.

Output hygiene: this repository is public. Individuals' names are never printed or stored in tracked files; the table shows entity names, parcel ids and addresses only; the full CSV
(data/milwaukee/targets_<date>.csv, chmod 600, git-ignored) is the operator's own working file.

    python scripts/milwaukee_distress_engine.py --run [--top 25] [--refresh] [--csv PATH] [--show-lot] [--check-access]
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
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import detroit_blight_demo_engine as eng  # noqa: E402

BASE = "https://data.milwaukee.gov"
GENERIC_UA = "milwaukee-opendata-research/1.0 (public records research)"
OUT_DIR = ROOT / "data" / "milwaukee"
CACHE_SUBDIR = "cache"

# key -> (dataset slug, resource id, file extension). Ids verified 2026-11-27 (sitemap + download redirect).
RESOURCES: dict[str, tuple[str, str, str]] = {
    "mprop": ("mprop", "0a2c7f31-cd15-4151-8222-09dd57d5f16d", "csv"),
    "vacant": ("accelavacantbuilding", "46dca88b-fec0-48f1-bda6-7296249ea61f", "csv"),
    "delinquent": ("delinquent-real-estate-tax-accounts", "8f1367e1-6f8f-44cc-8ed6-2eecd8267ec7", "xlsx"),
    "absentee": ("citypropertymailinglistownerabsentee", "5dc7f968-d7ee-47e8-ba6f-f8562f3fc619", "csv"),
}
API_PROBE_PATH = "/api/3/action/datastore_search"      # only ever passed to the robots check, never requested

PRIORITY_ZIPS = frozenset({"53206", "53208", "53209", "53210", "53212", "53215", "53216", "53218"})
SALE_FEE_RATE = 0.003                                  # Wisconsin real estate transfer fee: $3 per $1,000
MIN_DELINQUENT = 250.0                                 # unpaid principal below this is a stray balance, not distress
POINTS = {"vbr": 25, "tax": 25, "mailing": 15, "portfolio": 10, "tenure": 15, "age": 5, "zip": 5}

# -- owner classification ------------------------------------------------------------------------------------------------------
_GOV = re.compile(r"\b(CITY OF|COUNTY OF|MILWAUKEE COUNTY|STATE OF|WISCONSIN DEPT|DEPT OF|DEPARTMENT OF|REDEVELOPMENT AUTHORITY|HOUSING AUTHORITY|HOUSING AUTH|"
                  r"MILWAUKEE PUBLIC SCHOOLS|PUBLIC SCHOOL|SCHOOL DISTRICT|BOARD OF SCHOOL|UNITED STATES|SECRETARY OF|HUD|VETERANS ADMIN|"
                  r"METROPOLITAN SEWERAGE|SEWERAGE DISTRICT|MMSD|MILWAUKEE WATER|TRANSIT|TOWN OF|VILLAGE OF|MUNICIPAL|WE ENERGIES|WISCONSIN ELECTRIC|"
                  r"AMERICAN TRANSMISSION|UNIVERSITY OF|WIS DOT)\b")
_NONPROFIT = re.compile(r"\b(CHURCH|CHURCHES|MINISTRY|MINISTRIES|TEMPLE|CONGREGATION|MOSQUE|SYNAGOGUE|DIOCESE|ARCHDIOCESE|PARISH|CATHOLIC|BAPTIST|LUTHERAN|METHODIST|ANGLICAN|"
                        r"ISLAMIC|HABITAT FOR HUMANITY|LAND TRUST|COMMUNITY LAND|CHARITIES|CHARITY|UNITED WAY|NON PROFIT|NONPROFIT|NEIGHBORHOOD ASSOCIATION|"
                        r"HOMEOWNERS?|HOME OWNERS?|CONDOMINIUM|CONDO ASSOCIATION|ASSOCIATION|ASSN|CHAPEL|CATHEDRAL|YMCA|YWCA|COMMUNITY ACTION|BOYS (&|AND) GIRLS|"
                        r"COMMUNITY DEVELOPMENT CORP|CDC|COLLEGE|UNIVERSITY|HOSPITAL)\b")
# words that mark a nonprofit only when the name has no LLC / LP / LTD (an "Old School Properties LLC" is a company)
_NONPROFIT_WEAK = re.compile(r"\b(FOUNDATION|SCHOOL|ACADEMY|CHILDREN|CLINIC|SOCIETY|CENTER)\b")
_LLC_LIKE = re.compile(r"\b(LLC|L L C|LTD|LP|L P|LLP|LLLP|PLLC)\b")
_LENDER = re.compile(r"\b(BANK|BANCORP|MORTGAGE|MTG|SAVINGS|CREDIT UNION|FEDERAL NATIONAL|FANNIE MAE|FREDDIE MAC|FNMA|FHLMC|NATIONAL ASSOCIATION|NATL ASSN|"
                      r"WELLS FARGO|U S BANK|US BANK|JPMORGAN|CITIBANK|CITIMORTGAGE|DEUTSCHE|NATIONSTAR|MR COOPER|OCWEN|PHH|SELECT PORTFOLIO|LOANCARE|"
                      r"SERVICING|LOAN|LOANS|LENDING|CUSTODIAN|FBO|TRUSTEE FOR|AS TRUSTEE|TRUST COMPANY|TRUST CO|MORTGAGE ELECTRONIC|MERS|SPE\d*|"
                      r"EQUITY TRUST|ASSC)\b")
# lender-sounding words that mark a lender only when the name has no LLC / LP / LTD suffix
_LENDER_WEAK = re.compile(r"\b(FINANCE|FINANCIAL|FUNDING|ACCEPTANCE|CAPITAL ONE|TITLE|INSURANCE)\b")
_HARD_ENTITY = re.compile(r"\b(LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|LTD|LIMITED|LP|L P|LLP|LLLP|PLLC|PC|COMPANY|CO)\b")
_SOFT_ENTITY = re.compile(r"\b(PROPERTIES|PROPERTY|HOLDINGS?|INVESTMENTS?|INVESTORS?|REALTY|REAL ESTATE|VENTURES?|ENTERPRISES?|PARTNERS|PARTNERSHIP|GROUP|CAPITAL|HOMES|"
                          r"MANAGEMENT|MGMT|FUND|ASSOCIATES|DEVELOPMENT|DEVELOPERS?|ACQUISITIONS?|EQUITY|RENTALS?|REI|APARTMENTS|HOUSING|BUILDERS?|RESTORATION|REHAB|"
                          r"PROPERTY MANAGEMENT|REALTORS?)\b")
_ESTATE = re.compile(r"\b(TRUST|ESTATE|ESTATE OF|HEIRS|ET AL|DECEASED|LIVING TRUST|REVOCABLE|IRREVOCABLE|TRUSTEE|TRUSTEES|TR|LIFE ESTATE|LE|UNKNOWN HEIRS|TESTAMENTARY)\b")


def _clean_name(text: str | None) -> str:
    up = (text or "").upper().replace("&", " & ").replace(",", " ").replace(".", " ")
    up = re.sub(r"[^A-Z0-9&/ ]", " ", up)
    return re.sub(r"\s+", " ", up).strip()


def owner_kind(name1: str | None, name2: str | None = None) -> str:
    """GOV / NONPROFIT / LENDER / ENTITY / ESTATE / INDIVIDUAL / UNKNOWN for the owner of a parcel. Only ENTITY is our market.

    Order matters: government, church / nonprofit and lender names are removed first (a bank's "NATIONAL ASSOCIATION", a housing authority, a church), then a hard corporate
    suffix (LLC / INC / CORP / LTD / LP) makes it an ENTITY even if it also says "trust" or "realty", then trusts / estates, then soft entity words ("PROPERTIES",
    "HOLDINGS"). Anything else is a person.
    """
    first = _clean_name(name1)
    both = _clean_name(f"{name1 or ''} {name2 or ''}")
    if not first:
        return "UNKNOWN"
    if _GOV.search(first):
        return "GOV"
    llc_like = bool(_LLC_LIKE.search(first))
    if _NONPROFIT.search(first) or (not llc_like and _NONPROFIT_WEAK.search(first)):
        return "NONPROFIT"
    if _LENDER.search(first) or (not llc_like and _LENDER_WEAK.search(first)):
        return "LENDER"
    if _HARD_ENTITY.search(first):
        return "ENTITY"
    if _ESTATE.search(first):
        return "ESTATE"
    if _SOFT_ENTITY.search(first):
        return "ENTITY"
    # a person on line 1 with "C/O <company>" on line 2 is still an individual's name on the bill
    if _GOV.search(both) and "C/O" not in both:
        return "GOV"
    return "INDIVIDUAL"


def bulk_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (str(row.get("CONVEY_DATE") or "")[:10], str(row.get("CONVEY_FEE") or "").strip(), owner_key(row.get("OWNER_NAME_1")))


def owner_key(name: str | None) -> str:
    """The grouping key of an entity name (spelling / punctuation / LLC-suffix variants merge)."""
    text = _clean_name(name)
    text = re.sub(r"\b(THE|LLC|L L C|INC|CORP|CORPORATION|LTD|LP|LLP|CO|COMPANY)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# -- addresses -------------------------------------------------------------------------------------------------------------------
_UNIT_TAIL = re.compile(r"\b(UNIT|APT|APARTMENT|STE|SUITE|FL|FLOOR|RM|ROOM|LOWER|UPPER|REAR|BSMT)\b.*$|#.*$")
_PO_BOX = re.compile(r"^(P\s?O\s?BOX|POB|PMB|BOX)\b|\bP\s?O\s?BOX\b")


def norm_addr(text: str | None) -> str:
    up = re.sub(r"[^A-Z0-9# ]", " ", (text or "").upper())
    up = re.sub(r"\s+", " ", up).strip()
    return _UNIT_TAIL.sub("", up).strip()


def property_address(row: dict[str, str]) -> str:
    """"2234 N 44TH ST" from MPROP's pieces (a house-number range prints lo-hi; a suffix is kept)."""
    lo = (row.get("HOUSE_NR_LO") or "").strip().lstrip("0") or (row.get("HOUSE_NR_LO") or "").strip()
    hi = (row.get("HOUSE_NR_HI") or "").strip().lstrip("0")
    num = lo if not hi or hi == lo else f"{lo}-{hi}"
    parts = [num + (row.get("HOUSE_NR_SFX") or "").strip(), (row.get("SDIR") or "").strip(), (row.get("STREET") or "").strip(), (row.get("STTYPE") or "").strip()]
    return " ".join(p for p in parts if p)


def address_key(row: dict[str, str]) -> str:
    """"<num> <dir> <street> <type>" with the low house number, normalized: the join key against the City's absentee list."""
    lo = (row.get("HOUSE_NR_LO") or "").strip().lstrip("0")
    return norm_addr(" ".join(p for p in (lo, row.get("SDIR"), row.get("STREET"), row.get("STTYPE")) if p))


def split_city_state(value: str | None) -> tuple[str, str]:
    text = (value or "").strip().upper()
    if "," in text:
        city, _, state = text.rpartition(",")
        return city.strip(), state.strip()[:2]
    m = re.match(r"^(.*?)[ ]+([A-Z]{2})$", text)
    return (m.group(1).strip(), m.group(2)) if m else (text, "")


def mailing_class(row: dict[str, str]) -> tuple[str, str, str, str]:
    """(kind, label, city, state). kind: SITE (the mailing address IS the property: not absentee) / OUT_OF_STATE / WI_OTHER (another Wisconsin city) / MKE_OTHER (Milwaukee,
    a different address) / UNKNOWN (no usable mailing address)."""
    mail = norm_addr(row.get("OWNER_MAIL_ADDR"))
    city, state = split_city_state(row.get("OWNER_CITY_STATE"))
    if not mail:
        return "UNKNOWN", "no mailing address on record", city, state
    if not _PO_BOX.search(mail) and (not city or city == "MILWAUKEE") and state in ("", "WI"):
        lo = (row.get("HOUSE_NR_LO") or "").strip().lstrip("0")
        hi = (row.get("HOUSE_NR_HI") or "").strip().lstrip("0")
        stem = norm_addr(" ".join(p for p in ((row.get("SDIR") or ""), (row.get("STREET") or "")) if p))
        for num in {n for n in (lo, hi) if n}:
            prefix = f"{num} {stem}".strip()
            if mail == prefix or mail.startswith(prefix + " "):
                return "SITE", "mailing address is the property", city, state
    label = f"{city.title()}, {state}".strip(", ") or "unknown"
    if state and state != "WI":
        return "OUT_OF_STATE", label, city, state
    if city and city != "MILWAUKEE":
        return "WI_OTHER", label, city, state
    return "MKE_OTHER", label, city, state


# -- scoring ---------------------------------------------------------------------------------------------------------------------
@dataclass
class Target:
    taxkey: str
    address: str
    zip_code: str
    land_use: str = ""
    units: int = 0
    owner_name: str = ""
    owner_name_2: str = ""
    owner_kind: str = "UNKNOWN"
    mailing_kind: str = "UNKNOWN"
    mailing_label: str = ""
    mailing_address: str = ""
    mailing_city: str = ""
    mailing_state: str = ""
    mailing_zip: str = ""
    vbr_opened: str = ""
    vbr_months: int = 0
    delq_years: int = 0
    delq_levy_years: tuple[int, ...] = ()
    delq_amount: float = 0.0
    portfolio: int = 1
    convey_date: str = ""
    convey_type: str = ""
    implied_price: float = 0.0
    tenure_years: float = 0.0
    assessed: float = 0.0
    assessed_imprv: float = 0.0
    year_built: int | None = None
    bldg_area: float = 0.0
    city_absentee_list: bool = False
    bulk_deed: int = 0                                 # parcels sharing this owner + date + fee (a package deed: the fee is not this parcel's price)
    track: str = "REHAB_OR_RESELL"                     # LOT_VALUE_ONLY when no structure is on record
    score: int = 0
    reasons: list[str] = field(default_factory=list)


def _num(v: Any) -> float:
    try:
        return float(str(v).replace(",", "").replace("$", "").strip() or 0)
    except ValueError:
        return 0.0


def parse_date(v: Any) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    text = str(v or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def months_between(start: date | None, today: date) -> int:
    return 0 if not start else max(0, (today.year - start.year) * 12 + today.month - start.month)


def implied_price(fee: Any, ctype: str = "") -> float:
    """Price implied by the Wisconsin transfer fee ($3 per $1,000); 0 when the transfer was exempt (fee $0)."""
    f = _num(fee)
    return round(f / SALE_FEE_RATE, -2) if f > 0 else 0.0


def tax_points(years: int, amount: float) -> int:
    base = 0 if years <= 0 else 8 if years == 1 else 14 if years == 2 else 18
    extra = 7 if amount >= 10000 else 5 if amount >= 5000 else 3 if amount >= 2500 else 0
    return min(POINTS["tax"], base + (extra if years > 0 else 0))


def score(t: Target, priority_zips: Iterable[str] = PRIORITY_ZIPS) -> Target:
    """The explainable 100-point score (see the module docstring)."""
    pts, why = 0, []
    if t.vbr_opened:
        p = 20 + (5 if t.vbr_months >= 24 else 0)
        pts += p
        why.append(f"vacant building registered {t.vbr_opened} ({t.vbr_months} mo)")
    if t.delq_years:
        p = tax_points(t.delq_years, t.delq_amount)
        pts += p
        why.append(f"delinquent tax {t.delq_years} yr{'s' if t.delq_years != 1 else ''} ${t.delq_amount:,.0f}")
    mp = {"OUT_OF_STATE": 15, "WI_OTHER": 9, "MKE_OTHER": 4}.get(t.mailing_kind, 0)
    if mp:
        pts += mp
        why.append(f"absentee: mail to {t.mailing_label}")
    if t.portfolio >= 2:
        p = 10 if t.portfolio >= 10 else 8 if t.portfolio >= 5 else 5
        pts += p
        why.append(f"{t.portfolio} Milwaukee parcels (portfolio)")
    tp = 0
    if t.tenure_years >= 15:
        tp += 8
    elif t.tenure_years >= 10:
        tp += 6
    elif t.tenure_years >= 5:
        tp += 3
    if t.tenure_years >= 5:
        why.append(f"owned {t.tenure_years:.0f} yrs")
    if t.implied_price and t.assessed:
        ratio = t.implied_price / t.assessed
        if ratio < 0.5:
            tp += 7
            why.append(f"low basis ~${t.implied_price:,.0f} vs assessed ${t.assessed:,.0f}")
        elif ratio < 0.75:
            tp += 4
            why.append(f"basis ~${t.implied_price:,.0f} under 75% of assessed")
    pts += min(POINTS["tenure"], tp)
    if t.year_built:
        ap = 5 if t.year_built <= 1920 else 4 if t.year_built <= 1940 else 3 if t.year_built <= 1960 else 1 if t.year_built <= 1980 else 0
        if ap:
            pts += ap
            why.append(f"built {t.year_built}")
    if t.zip_code in set(priority_zips):
        pts += POINTS["zip"]
        why.append(f"priority ZIP {t.zip_code}")
    if t.city_absentee_list:
        why.append("on the City's absentee list")
    t.score, t.reasons = min(100, pts), why
    return t


# -- eligibility -----------------------------------------------------------------------------------------------------------------
RESIDENTIAL_USES = {"8810": "single family", "8820": "two family", "8830": "multi-family"}


def residential_ok(row: dict[str, str]) -> tuple[bool, str]:
    """Residential one-to-four-unit parcels only (never a condo, lot, mixed-use or 5+ unit building)."""
    use = (row.get("LAND_USE") or "").strip()
    units = int(_num(row.get("NR_UNITS")))
    if use == "8811":
        return False, "condo unit"
    if use not in RESIDENTIAL_USES:
        return False, "not 1-4 unit residential land use"
    if units > 4:
        return False, "more than 4 units"
    if use == "8830" and units < 3:
        return False, "multi-family with fewer than 3 units on record"
    return True, ""


def structure_missing(row: dict[str, str]) -> bool:
    """A residential parcel with no building area and no assessed improvements: the structure is gone (razed). RAZE_STATUS is a placeholder in the public file."""
    return _num(row.get("BLDG_AREA")) <= 0 and _num(row.get("C_A_IMPRV")) <= 0


# -- the HTTP layer (robots first, polite, cached; a refusal stops the run) ---------------------------------------------------------
class Refused(eng.Refused):
    """A refusal (401 / 403 / 429, a challenge page, a robots.txt disallow or an unreadable robots.txt). The run stops; nothing is worked around."""


class Disallowed(Refused):
    pass


@dataclass
class Rules:
    """The robots.txt rules that apply to us (every `*` group and any group naming our User-Agent token)."""
    disallow: list[str] = field(default_factory=list)
    allow: list[str] = field(default_factory=list)
    crawl_delay: float = 0.0

    def allowed(self, path: str) -> bool:
        best_len, verdict = -1, True
        for pat, ok in [(p, False) for p in self.disallow] + [(p, True) for p in self.allow]:
            if not pat:
                continue
            if _robots_match(pat, path) and (len(pat) > best_len or (len(pat) == best_len and ok)):
                best_len, verdict = len(pat), ok
        return verdict


def _robots_match(pattern: str, path: str) -> bool:
    regex = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\$", "$")
    return re.search(regex, path) is not None


def parse_robots(text: str, agent: str = GENERIC_UA) -> Rules:
    token = agent.split("/")[0].lower()
    rules, applies, in_group = Rules(), False, False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if not in_group:
                applies = False
            in_group = True
            if value == "*" or value.lower() == token:
                applies = True
            continue
        in_group = False
        if not applies:
            continue
        if key == "disallow":
            rules.disallow.append(value)
        elif key == "allow":
            rules.allow.append(value)
        elif key == "crawl-delay":
            try:
                rules.crawl_delay = max(rules.crawl_delay, float(value))
            except ValueError:
                pass
    return rules


class Fetcher:
    """`rows(key)` -> iterator of dict rows of one published file. Tests replace this with a fake that has the same `rows` / `requests` surface."""

    def __init__(self, *, min_interval: float = 1.5, cache_hours: float = 12.0, session=None, cache_dir: Path | None = None):
        if session is None:
            from core.http import PoliteSession
            session = PoliteSession(min_interval=min_interval, cache_ttl_hours=0.0)
            session.session.headers["User-Agent"] = GENERIC_UA          # never the operator's contact details
        self.session = session
        self.cache_hours = cache_hours
        self.cache_dir = cache_dir or (OUT_DIR / CACHE_SUBDIR)
        self.requests = 0
        self.downloaded: dict[str, int] = {}
        self.rules: Rules | None = None

    # robots.txt: read once per run; unreadable = closed
    def load_robots(self) -> Rules:
        if self.rules is not None:
            return self.rules
        from core.http import FetchError
        self.requests += 1
        try:
            resp = self.session.get(f"{BASE}/robots.txt", cache=False)
        except FetchError as exc:
            raise Refused(f"robots.txt unreadable ({exc}); failing closed, nothing is requested") from exc
        if getattr(resp, "status_code", 200) != 200 or not (resp.text or "").strip():
            raise Refused(f"robots.txt answered {getattr(resp, 'status_code', '?')} or was empty; failing closed, nothing is requested")
        self.rules = parse_robots(resp.text)
        delay = max(self.rules.crawl_delay, 0.0)
        if delay and hasattr(self.session, "min_interval"):
            self.session.min_interval = max(self.session.min_interval, delay)       # honor Crawl-delay (10 s on this host)
        return self.rules

    def guard(self, path: str) -> None:
        rules = self.load_robots()
        if not rules.allowed(path):
            raise Disallowed(f"{path} is disallowed by {BASE}/robots.txt; not requested, nothing is worked around")

    def access_report(self) -> dict[str, Any]:
        rules = self.load_robots()
        paths = {key: f"/dataset/{slug}/resource/{rid}/download" for key, (slug, rid, _ext) in RESOURCES.items()}
        return {"crawl_delay": rules.crawl_delay, "datastore_api_allowed": rules.allowed(API_PROBE_PATH), "datastore_dump_allowed": rules.allowed("/datastore/dump/x"),
                "downloads": {k: rules.allowed(p) for k, p in paths.items()}}

    def _fresh(self, path: Path) -> bool:
        return self.cache_hours > 0 and path.exists() and time.time() - path.stat().st_mtime < self.cache_hours * 3600

    def download(self, key: str) -> Path:
        slug, rid, ext = RESOURCES[key]
        dest = self.cache_dir / f"{key}.{ext}"
        if self._fresh(dest):
            return dest
        from core.http import FetchError
        route = f"/dataset/{slug}/resource/{rid}/download"
        self.guard(route)
        self.requests += 1
        try:
            hop = self.session.get(BASE + route, cache=False, allow_redirects=False)
        except FetchError as exc:
            if exc.status in (401, 403, 429):
                raise Refused(f"{route} refused ({exc.status}); stopping, nothing is worked around") from exc
            raise
        location = hop.headers.get("Location") if hasattr(hop, "headers") else None
        if hop.status_code not in (301, 302, 303, 307, 308) or not location:
            raise Refused(f"{route} gave HTTP {hop.status_code} and no file redirect; stopping")
        host = (urlparse(location).hostname or "").lower()
        if not (host.endswith(".amazonaws.com") or host == urlparse(BASE).hostname):
            raise Refused(f"{route} redirected to an unexpected host ({host}); stopping")
        self._stream(location, dest)
        self.downloaded[key] = dest.stat().st_size
        return dest

    def _stream(self, url: str, dest: Path) -> None:
        import requests as _requests
        host = urlparse(url).netloc
        throttle = getattr(self.session, "_throttle", None)
        if throttle:
            throttle(host)
        self.requests += 1
        try:
            resp = self.session.session.get(url, stream=True, timeout=getattr(self.session, "timeout", 60) * 4)
        except _requests.RequestException as exc:
            raise RuntimeError(f"download failed: {exc}") from exc
        try:
            if resp.status_code in (401, 403, 429):
                raise Refused(f"{host} refused the file download ({resp.status_code}); stopping, nothing is worked around")
            if resp.status_code != 200:
                raise RuntimeError(f"{host} answered HTTP {resp.status_code} for the file download")
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            first = True
            with tmp.open("wb") as fh:
                for chunk in resp.iter_content(1 << 20):
                    if first:
                        first = False
                        if chunk[:200].lstrip().lower().startswith((b"<!doctype", b"<html", b"turnstile")):
                            raise Refused("the file download returned an HTML / challenge page; stopping, nothing is worked around")
                    fh.write(chunk)
            tmp.chmod(0o600)
            tmp.replace(dest)
        finally:
            resp.close()
            try:
                dest.with_suffix(dest.suffix + ".part").unlink()
            except FileNotFoundError:
                pass

    def rows(self, key: str) -> Iterator[dict[str, Any]]:
        path = self.download(key)
        if path.suffix == ".xlsx":
            yield from read_xlsx(path)
        else:
            yield from read_csv(path)


def read_csv(path: Path) -> Iterator[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as fh:
        yield from csv.DictReader(fh)


def read_xlsx(path: Path) -> Iterator[dict[str, Any]]:
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        head: list[str] | None = None
        for values in ws.iter_rows(values_only=True):
            if head is None:
                head = [str(v).strip() if v is not None else "" for v in values]
                continue
            yield {head[i]: v for i, v in enumerate(values) if i < len(head) and head[i]}
    finally:
        wb.close()


# -- the pipeline ----------------------------------------------------------------------------------------------------------------
@dataclass
class Config:
    top: int = 25
    min_delinquent: float = MIN_DELINQUENT
    priority_zips: frozenset[str] = PRIORITY_ZIPS
    today: date = field(default_factory=date.today)


def load_vacant(rows: Iterable[dict[str, Any]], today: date) -> dict[str, dict[str, Any]]:
    """TAXKEY -> {opened (ISO), months} for the earliest open registration."""
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = str(r.get("PARCELNBR") or "").strip().zfill(10) if r.get("PARCELNBR") else ""
        d = parse_date(r.get("DATEOPENED"))
        if not key:
            continue
        cur = out.get(key)
        if cur is None or (d and d.isoformat() < cur["opened"]):
            out[key] = {"opened": d.isoformat() if d else "", "months": months_between(d, today)}
    return out


def load_delinquent(rows: Iterable[dict[str, Any]], min_amount: float = 0.0) -> dict[str, dict[str, Any]]:
    """Tax Key # -> {years: sorted levy years with principal > 0, amount: total principal}. Principal only; the workbook has no interest."""
    agg: dict[str, dict[int, float]] = defaultdict(lambda: defaultdict(float))
    for r in rows:
        key = str(r.get("Tax Key #") or "").strip()
        amt = _num(r.get("Total Tax Principal"))
        try:
            yr = int(r.get("Levy Year"))
        except (TypeError, ValueError):
            continue
        if key and amt > 0:
            agg[key.zfill(10)][yr] += amt
    out = {}
    for key, by_year in agg.items():
        total = sum(by_year.values())
        if total >= min_amount:
            out[key] = {"years": tuple(sorted(by_year)), "amount": round(total, 2)}
    return out


def load_absentee_keys(rows: Iterable[dict[str, Any]]) -> set[tuple[str, str]]:
    """(ZIP, normalized property address) of the City's own absentee-owner list."""
    out = set()
    for r in rows:
        addr, z = norm_addr(r.get("PROPERTY ADDRESS")), str(r.get("ZIP") or "").strip()[:5]
        if addr and z:
            out.add((z, addr))
    return out


def build_target(row: dict[str, str], cfg: Config, vbr: dict[str, dict[str, Any]], delq: dict[str, dict[str, Any]], absentee: set[tuple[str, str]],
                 portfolio: Counter, kind: str, mk: tuple[str, str, str, str], bulk: Counter | None = None) -> Target:
    key = str(row.get("TAXKEY") or "").strip()
    zip_code = str(row.get("GEO_ZIP_CODE") or "").strip()[:5]
    cdate = parse_date(row.get("CONVEY_DATE"))
    ctype = (row.get("CONVEY_TYPE") or "").strip()
    price = implied_price(row.get("CONVEY_FEE"), ctype)
    package = (bulk or Counter()).get(bulk_key(row), 0)
    if package >= 2:
        price = 0.0                                                        # a package deed's fee covers several parcels: no price for this one
    v, d = vbr.get(key), delq.get(key)
    yb = int(_num(row.get("YR_BUILT"))) or None
    t = Target(taxkey=key, address=property_address(row), zip_code=zip_code, land_use=(row.get("LAND_USE") or "").strip(), units=int(_num(row.get("NR_UNITS"))),
               owner_name=(row.get("OWNER_NAME_1") or "").strip(), owner_name_2=(row.get("OWNER_NAME_2") or "").strip(), owner_kind=kind,
               mailing_kind=mk[0], mailing_label=mk[1], mailing_city=mk[2].title(), mailing_state=mk[3],
               mailing_address=", ".join(x for x in ((row.get("OWNER_MAIL_ADDR") or "").replace("\r", " ").replace("\n", " ").strip(), (row.get("OWNER_CITY_STATE") or "").strip(),
                                                      (row.get("OWNER_ZIP") or "").strip()) if x),
               mailing_zip=(row.get("OWNER_ZIP") or "").strip()[:5],
               vbr_opened=v["opened"] if v else "", vbr_months=v["months"] if v else 0,
               delq_years=len(d["years"]) if d else 0, delq_levy_years=d["years"] if d else (), delq_amount=d["amount"] if d else 0.0,
               portfolio=portfolio.get(owner_key(row.get("OWNER_NAME_1")), 1), convey_date=cdate.isoformat() if cdate else "", convey_type=ctype, implied_price=price, bulk_deed=package if package >= 2 else 0,
               tenure_years=round((cfg.today - cdate).days / 365.25, 1) if cdate else 0.0, assessed=_num(row.get("C_A_TOTAL")), assessed_imprv=_num(row.get("C_A_IMPRV")),
               year_built=yb, bldg_area=_num(row.get("BLDG_AREA")), city_absentee_list=(zip_code, address_key(row)) in absentee,
               track="LOT_VALUE_ONLY" if structure_missing(row) else "REHAB_OR_RESELL")
    return score(t, cfg.priority_zips)


def build(fx, cfg: Config, log: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    vbr = load_vacant(fx.rows("vacant"), cfg.today)
    log(f"vacant building registrations: {len(vbr)} parcels")
    delq = load_delinquent(fx.rows("delinquent"), cfg.min_delinquent)
    log(f"delinquent real estate tax: {len(delq)} tax keys with ${cfg.min_delinquent:,.0f}+ unpaid principal")
    try:
        absentee = load_absentee_keys(fx.rows("absentee"))
        log(f"City absentee-owner list: {len(absentee)} property addresses (corroboration only)")
    except eng.Refused:
        raise
    except Exception as exc:                         # a missing corroboration list never stops the run
        absentee = set()
        log(f"City absentee-owner list unavailable ({type(exc).__name__}); corroboration skipped")
    dropped: Counter = Counter()
    seen = 0
    portfolio: Counter = Counter()
    bulk: Counter = Counter()
    candidates: list[dict[str, str]] = []
    for row in fx.rows("mprop"):
        seen += 1
        kind = owner_kind(row.get("OWNER_NAME_1"), row.get("OWNER_NAME_2"))
        if kind == "ENTITY":
            portfolio[owner_key(row.get("OWNER_NAME_1"))] += 1
            if _num(row.get("CONVEY_FEE")) > 0:
                bulk[bulk_key(row)] += 1
        ok, why = residential_ok(row)
        if not ok:
            dropped[why] += 1
            continue
        if kind != "ENTITY":
            dropped[f"owner is {kind.lower()}"] += 1
            continue
        mk = mailing_class(row)
        if mk[0] == "SITE":
            dropped["not absentee (mailing address is the property)"] += 1
            continue
        if mk[0] == "UNKNOWN":
            dropped["no mailing address on record"] += 1
            continue
        key = str(row.get("TAXKEY") or "").strip()
        if key not in vbr and key not in delq:
            dropped["no distress signal (no vacant registration, no delinquent tax)"] += 1
            continue
        slim = {k: row.get(k) for k in ("TAXKEY", "HOUSE_NR_LO", "HOUSE_NR_HI", "HOUSE_NR_SFX", "SDIR", "STREET", "STTYPE", "GEO_ZIP_CODE", "LAND_USE", "NR_UNITS", "YR_BUILT",
                                        "BLDG_AREA", "C_A_TOTAL", "C_A_IMPRV", "CONVEY_DATE", "CONVEY_TYPE", "CONVEY_FEE", "OWNER_NAME_1", "OWNER_NAME_2", "OWNER_MAIL_ADDR",
                                        "OWNER_CITY_STATE", "OWNER_ZIP")}
        candidates.append({**slim, "_kind": kind, "_mk": mk})                    # type: ignore[dict-item]
    log(f"MPROP: {seen} parcels read, {len(candidates)} pass every filter")
    targets = [build_target(c, cfg, vbr, delq, absentee, portfolio, c["_kind"], c["_mk"], bulk) for c in candidates]    # type: ignore[arg-type]
    order = lambda t: (-t.score, -int(bool(t.vbr_opened)), -t.delq_amount, t.taxkey)       # noqa: E731
    targets.sort(key=order)
    return {"targets": [t for t in targets if t.track != "LOT_VALUE_ONLY"], "lot_value_only": [t for t in targets if t.track == "LOT_VALUE_ONLY"],
            "dropped": dict(dropped), "rows_read": seen, "kept": len(targets), "requests": fx.requests, "vbr": len(vbr), "delinquent": len(delq),
            "absentee_list": len(absentee), "downloaded": dict(getattr(fx, "downloaded", {}))}


# -- output ----------------------------------------------------------------------------------------------------------------------
_UPPER_TOKENS = {"LLC", "INC", "LP", "LLP", "LTD", "II", "III", "IV", "VI", "MKE", "REI", "USA", "WI", "NW", "NE", "SW", "SE", "LLLP", "PLLC", "RE", "HQ", "DBA"}


def display_owner(t: Target) -> str:
    """The entity name in tidy case (LLC / INC stay upper-case); anything that is not an entity prints only its class."""
    if t.owner_kind != "ENTITY":
        return t.owner_kind
    words = [w if w.strip(",.&").upper() in _UPPER_TOKENS or "&" in w else w.title() for w in t.owner_name.split()]
    return " ".join(w.replace("Llc", "LLC") for w in words)[:40]


def sale_text(t: Target) -> str:
    if not t.convey_date:
        return "no sale date"
    if t.bulk_deed:
        return f"{t.convey_date} (package deed, {t.bulk_deed} parcels: price n/a)"
    return f"{t.convey_date}" + (f" ~${t.implied_price:,.0f}" if t.implied_price else " (price n/a)")


def render_table(targets: list[Target], top: int) -> str:
    head = f"{'#':>2} {'PTS':>3}  {'ADDRESS':<24} {'ZIP':<5} {'TAXKEY':<10}  {'OWNER (entity)':<40} {'MAIL TO':<20} {'ASSESSED':>9}  LAST SALE"
    lines = [head, "-" * len(head)]
    for i, t in enumerate(targets[:top], 1):
        lines.append(f"{i:>2} {t.score:>3}  {t.address[:24]:<24} {t.zip_code:<5} {t.taxkey:<10}  {display_owner(t):<40} {t.mailing_label[:20]:<20} "
                     f"{('$' + format(int(t.assessed), ',')) if t.assessed else 'n/a':>9}  {sale_text(t)}")
        lines.append(f"{'':>7}why: {'; '.join(t.reasons)}")
    return "\n".join(lines)


def render_lot_table(targets: list[Target], top: int = 15) -> str:
    lines = []
    for i, t in enumerate(targets[:top], 1):
        lines.append(f"{i:>2}. LOT_VALUE_ONLY {t.score:>3} pts | {t.address} {t.zip_code} | taxkey {t.taxkey} | {display_owner(t)} | mail {t.mailing_label} | "
                     f"{'; '.join(t.reasons)}")
    return "\n".join(lines)


CSV_COLUMNS = ["rank", "score", "track", "taxkey", "address", "zip", "land_use", "units", "owner_kind", "owner_name", "owner_name_2", "mailing_kind", "mailing_address",
               "mailing_city", "mailing_state", "mailing_zip", "vbr_opened", "delinquent_years", "delinquent_levy_years", "delinquent_principal", "portfolio_parcels",
               "convey_date", "convey_type", "implied_price", "package_deed_parcels", "tenure_years", "assessed_total", "assessed_improvements", "year_built", "bldg_area", "city_absentee_list", "reasons"]


def write_csv(targets: list[Target], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(CSV_COLUMNS)
        for i, t in enumerate(targets, 1):
            w.writerow([i, t.score, t.track, t.taxkey, t.address, t.zip_code, t.land_use, t.units, t.owner_kind, t.owner_name, t.owner_name_2, t.mailing_kind, t.mailing_address,
                        t.mailing_city, t.mailing_state, t.mailing_zip, t.vbr_opened, t.delq_years, " ".join(map(str, t.delq_levy_years)), round(t.delq_amount, 2), t.portfolio,
                        t.convey_date, t.convey_type, t.implied_price or "", t.bulk_deed or "", t.tenure_years or "", t.assessed or "", t.assessed_imprv or "", t.year_built or "", t.bldg_area or "",
                        int(t.city_absentee_list), "; ".join(t.reasons)])
    path.chmod(0o600)
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--run", action="store_true", help="download the City's published files (robots.txt first, read-only) and rank the targets")
    ap.add_argument("--check-access", action="store_true", help="only read robots.txt and say which routes are allowed")
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--refresh", action="store_true", help="ignore the 12-hour file cache")
    ap.add_argument("--min-delinquent", type=float, default=MIN_DELINQUENT, help="unpaid tax principal that counts as a distress signal (default 250)")
    ap.add_argument("--show-lot", action="store_true", help="print the LOT_VALUE_ONLY list (no structure on record)")
    ap.add_argument("--csv", default=None, help="where to write the full local CSV (default data/milwaukee/targets_<date>.csv, git-ignored)")
    args = ap.parse_args(argv)
    if not (args.run or args.check_access):
        ap.print_help()
        return 0
    fx = Fetcher(cache_hours=0.0 if args.refresh else 12.0)
    started = time.time()
    try:
        rep = fx.access_report()
        print(f"robots.txt: Crawl-delay {rep['crawl_delay']:.0f}s honored; CKAN datastore API {'allowed' if rep['datastore_api_allowed'] else 'DISALLOWED (not used)'}; "
              f"file downloads allowed: {json.dumps(rep['downloads'])}", file=sys.stderr, flush=True)
        if args.check_access and not args.run:
            return 0
        res = build(fx, Config(top=args.top, min_delinquent=args.min_delinquent), log=lambda s: print(s, file=sys.stderr, flush=True))
    except Refused as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 3
    path = write_csv(res["targets"] + res["lot_value_only"], Path(args.csv) if args.csv else OUT_DIR / f"targets_{date.today():%Y%m%d}.csv")
    print("Owner / taxpayer fields are bill-to names, not deeds: confirm with a title search and the Wisconsin DFI record. Wis. Stat. 710.13: written wholesaler notice to the seller "
          "before a purchase agreement. No outreach is sent by this tool.\n")
    print(render_table(res["targets"], args.top))
    if args.show_lot:
        print(f"\n=== LOT_VALUE_ONLY: {len(res['lot_value_only'])} parcels with no structure on record ===\n" + render_lot_table(res["lot_value_only"]))
    print(f"\n{res['rows_read']} MPROP parcels read, {res['kept']} kept ({len(res['targets'])} ranked + {len(res['lot_value_only'])} LOT_VALUE_ONLY); "
          f"{res['requests']} requests in {time.time() - started:.0f}s; dropped: {json.dumps(res['dropped'])}; full local CSV (git-ignored): {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
