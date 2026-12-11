"""Repeat cash-buyer discovery from free public sales records (contract D of the 2026-12-03 sprint). It reads, it never sends.

`discover_repeat_buyers(markets, since_days=365, min_purchases=2, limit=200, dry=False, now=None)` returns one row per COMPANY that bought
1-3 family houses at least `min_purchases` times in a market inside the window:

    {"entity", "market", "state", "zips", "purchases", "price_min", "price_max", "last_purchase", "source", "evidence"}

`last_report()` tells, per market, which source answered and, when one did not, why (a short reason code: counts and codes only, never a name),
so a refused or failing source is skipped and reported, never a crash.

SOURCES (checked 2026-12-03 under the strict robots policy of engine.public_data_enricher.robots_ok; every request goes through its _fetch:
robots.txt first, generic User-Agent, one request per host per second or the host's Crawl-delay, a 401 / 403 / 429 stops the source):

  indianapolis  Indiana Sales Disclosure Forms, STATS Indiana bulk file https://www.stats.indiana.edu/sdfdata/SDF_<year>.zip (robots.txt HTTP
                200 allows /sdfdata/; cumulative per filing year, refreshed Fridays). Marion = County_ID 49. Only SDF_ID, County_ID, the
                residential / arm's-length flags, the conveyance date, the price (integer cents), the parcel class and ZIP and the buyer's Name and
                Contact_Type are read. The published zip is never kept: right after the download it is reduced to those columns, with only the
                buyer rows that name a company (sdf_extract), and that extract is what the state folder holds (mode 600), reused for 7 days, then a
                HEAD asks whether the published file changed. The file's contact rows also carry every buyer's and seller's street, phone and
                e-mail address (although the publisher says e-mails are excluded): they are never read or stored. A whole copy saved by an
                older version is reduced the same way on the next run that may write.
                A filing year is read when the window starts before November 1 of that year (an earlier file only adds conveyances that
                were filed before the window had begun).
  cincinnati    Hamilton County CAGIS Cadastral layer 0, and
  columbus      Franklin County Auditor Parcel_Features layer 0 (both answer robots.txt with HTTP 404 and are on the policy's
                public-records allowlist). One GROUPED query (owner, sale date, price [, ZIP] with a count): never a parcel pull.
                A window the server cuts at its record cap (Hamilton: 1,000 groups) is split in half until each part fits.
                These layers keep ONE sale per parcel (the last) and the CURRENT owner: a house an entity bought and already resold is
                not counted, so the counts are a floor.
  akron         Summit County Fiscal Office "non-exempt residential sales" file SC750_NXMPSALES_<n>.zip, found on
                https://fiscaloffice.summitoh.net/data-downloads (robots.txt HTTP 200 allows it): a true transfer ledger with the grantee.
  detroit       scripts/detroit_buyer_leaderboard.py's own functions (fetch_sales, group) through a robots-checked fetcher. The City's
                services2.arcgis.com answers robots.txt with HTTP 403 and the opengis.detroitmi.gov mirror with 404, so today that path is
                refused and the leaderboard's newest local CSV (data/detroit/buyer_leaderboard_<date>.csv, 45 days at most) is read instead.
  milwaukee     the MPROP snapshot scripts/milwaukee_distress_engine.py downloads under its own robots rules (data/milwaukee/cache/mprop.csv,
                45 days at most): current owner and last conveyance, the price implied by Wisconsin's 0.3% transfer fee. Local file only.
  cleveland     the City of Cleveland "Property Insights" CSV the operator downloads by hand (data/cleveland/bulk/property_insights.csv,
                45 days at most; its host answers robots.txt with 403, so it is never fetched). Local file only.
  dayton        nothing the strict policy allows (the Montgomery County hosts answer robots.txt with 404 or 403, the GIS download sits
                behind a click-through): always skipped, reason "no_allowed_source".
  memphis       Tier 3 (Shelby County, TN) and
  birmingham    Tier 3 (Jefferson County, AL), the spillover markets config/pilot_policy.yaml adds for listings: no free public sales source
                has been checked under the strict policy there yet, so both are always skipped, reason "no_allowed_source" (their buyers come
                from research packs until one is verified live).

ZIP FILTER (`zips=[...]`, what a P1_BUYER_BLITZ directive asks for: engine/priority_directives.py through scripts/enrich_buyers.py): only a
company whose RECORDED purchases include a house in one of those ZIPs is kept. The ZIP is the property's own, as the source records it, and
every purchase in the window is looked at (not only the ZIPS_PER_ROW a row lists); the matching ZIPs lead the row's "zips". A source that
records no property ZIP (ZIPLESS_SOURCES: Hamilton's CAGIS layer keeps one sale per parcel and no ZIP field) can't place a purchase in a
ZIP, and a ZIP is never guessed (not from the owner's mailing address, the market or a neighbouring parcel): under a ZIP filter such a
market is skipped before any request, reason "no_property_zips", so its companies come only from a market-wide discovery (zips=None: the
capacity orchestrator's nightly buyer round, scripts/enrich_buyers.py without --zips); a ZIP blitz there works the registry rows already
placed in its ZIPs (a research pack's buy box, an operator's entry). rows_in_zips() applies the same rule to rows already returned.
zips=None (the default) is no ZIP filter; a filter that holds no valid 5-digit ZIP keeps nothing.

WHO COUNTS: a purchase of a 1-3 family house at $15,000-$250,000 inside the window, not a quitclaim, partition, court order, charity, partial
interest or relationship-discounted sale (Indiana: a sheriff-sale, auction or short-sale buyer does count, it paid cash), only warranty /
limited warranty / fiduciary / survivorship deeds (Hamilton), WD / SW / PR / TD / SD conveyances (Milwaukee). The buyer must be a COMPANY: engine.public_data_enricher.classify_owner must give it a printable organization
name (a person, a personal trust or an estate never is one; "Smith John & Sample Holdings LLC" keeps only the company). Then a company is
dropped when ANY spelling of it is: a bank / REO trustee, land bank, government body, receiver, iBuyer or institutional rental operator
(the owner kind, then engine.offer_math.pilot_block_reason with config/pilot_policy.yaml's blocks.owner_patterns), a church / nonprofit /
association, a relocation company, an institutional structure (PROPCO, OPCO, REIT, SPV, a securitization series), a sole proprietor
("DBA") or an excluded owner (RealToken / RealT, scripts/detroit_blight_demo_engine.EXCLUDED_OWNERS). Spellings merge under entity_key()
(the leaderboard's norm_entity, plus "&" = "AND" and a leading "THE" dropped). A purchase is one deed: a bulk deed's parcels count once.

ROWS: per market, most purchases first, then the most recent; markets interleave by tier (Tier 1 takes two rows per round, Tiers 2 and 3
one) up to `limit`. `evidence` is the dataset URL with the latest purchase's public record id (SDF_ID, CONVEYANCE_NO, TAXKEY, parcel id) or, for a
grouped layer, the owner field queried: never an address.

CACHE (state/buyer_sourcing/, mode 700; files mode 600; BUYER_SOURCING_STATE_DIR, else LEAD_SOURCING_STATE_DIR or PUBLIC_DATA_STATE_DIR +
/buyer_sourcing, points tests elsewhere): each source's company purchases (never a person's name) live 30 days in cache.db; the local
files above are read from BUYER_SOURCING_DATA_DIR (default data/). `dry=True` sends nothing and writes nothing: only the cache and files
already on disk are read, and a source with neither is skipped ("dry_no_cache"). `refresh=True` ignores the cache.

    python -m engine.buyer_sourcing [--markets indianapolis,akron] [--zips 46201,46203] [--days 365] [--min 2] [--limit 200] [--dry]
        [--refresh] [--rows]
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import csv
import hashlib
import importlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from zoneinfo import ZoneInfo

from engine import public_data_enricher as pde

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")

# -- the sources -----------------------------------------------------------------------------------------------------------------------
SRC_SDF = "indiana_sdf"
SRC_HAMILTON = "hamilton_cagis_sales"
SRC_FRANKLIN = "franklin_auditor_sales"
SRC_SUMMIT = "summit_fiscal_sales"
SRC_DETROIT = "detroit_assessor_sales"
SRC_MILWAUKEE = "milwaukee_mprop"
SRC_CLEVELAND = "cleveland_property_insights"
SOURCES = (SRC_SDF, SRC_HAMILTON, SRC_FRANKLIN, SRC_SUMMIT, SRC_DETROIT, SRC_MILWAUKEE, SRC_CLEVELAND)

SDF_URL = "https://www.stats.indiana.edu/sdfdata/SDF_{year}.zip"
SDF_COUNTY = "49"                                  # Marion County's County_ID in the SDF files
SDF_RES_CLASSES = frozenset({"510", "511", "512", "513", "520", "521", "530", "531"})   # improved 1-3 family (Code List 1)
SDF_NOT_PURCHASE = ("B6_Partial_Interest", "B8_Court_Order", "B9_Partition", "B10_Charity", "C3_Quitclaim")
SDF_DISC_FIELDS = ("SDF_ID", "County_ID", "B1_Valuable_Consider", "B3_Vacant_Land", *SDF_NOT_PURCHASE, "C7_Conveyance_Date",
                   "C10_Residential_Property", "E1_Sales_Price", "E4_Relationship_Discount", "Unique_Sales_ID")
SDF_PARCEL_FIELDS = ("SDF_ID", "P2_6_Prop_Class_Code", "A5_ZipCode")
SDF_CONTACT_FIELDS = ("SDF_ID", "Contact_Type", "Name")          # never EmailAddress, Phone or a street
SDF_EXTRACT_VERSION = 1                            # bump when sdf_extract keeps other columns or rows: an older copy is dropped and fetched again
SDF_REUSE_DAYS = 7                                 # the file is refreshed weekly: a younger copy is reused with no request at all
SDF_MAX_BYTES = 160 * 1024 * 1024                  # SDF_2025.zip was 50.8 MB on 2026-12-03
SDF_NEXT_FILE_FROM = (11, 1)                       # a filing year's file is read when the window starts before this month / day of it

HAMILTON_LAYER = pde.CAGIS_PARCELS.rsplit("/query", 1)[0]
FRANKLIN_LAYER = pde.FRANKLIN_PARCELS.rsplit("/query", 1)[0]
ENTITY_LIKES = ("%LLC%", "%L L C%", "% INC%", "% CORP%", "% LTD%", "% LP", "%LLP%", "%PROPERTIES%", "%HOLDINGS%", "%INVESTMENT%",
                "%REALTY%", "%HOMES%", "%VENTURES%", "%CAPITAL%", "%GROUP%", "%ENTERPRISES%", "%COMPANY%")
COUNT_ALIAS = "n"                                  # the count statistic's alias (Hamilton's server answers it upper case)
MAX_SPLITS = 4                                     # a capped window is halved at most this deep (16 parts)

SUMMIT_PAGE = "https://fiscaloffice.summitoh.net/data-downloads"
SUMMIT_ORIGIN = "https://fiscaloffice.summitoh.net"
_SUMMIT_LINK = re.compile(r"/sites/default/files/assets/forms/SC750_NXMPSALES_([A-Za-z0-9]+)\.zip", re.I)
SUMMIT_LUC = frozenset({"510", "520", "530"})
SUMMIT_MAX_BYTES = 25 * 1024 * 1024
SUMMIT_MAX_FILES = 2

DETROIT_LAYER = "https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services/parcel_file_current/FeatureServer/0"
DETROIT_PAGES = 12
_DETROIT_CSV = re.compile(r"^buyer_leaderboard_(\d{8})\.csv$")

MILWAUKEE_DATASET = "https://data.milwaukee.gov/dataset/mprop"
MILWAUKEE_DEEDS = frozenset({"WD", "SW", "PR", "TD", "SD"})
MILWAUKEE_FIELDS = ("TAXKEY", "OWNER_NAME_1", "CONVEY_DATE", "CONVEY_TYPE", "CONVEY_FEE", "LAND_USE", "NR_UNITS", "GEO_ZIP_CODE")
CLEVELAND_LAYER = ("https://services3.arcgis.com/dty2kHktVXHrqO8i/arcgis/rest/services/Parcel_Analytics_(PUBLIC_DRAFT_)/FeatureServer/0")
CLEVELAND_LUC = frozenset({"5100", "5200", "5300"})
CLEVELAND_FIELDS = ("parcelpin", "parcel_owner", "last_transfer_date", "last_sales_amount", "tax_luc", "property_class", "ZIPCTA", "parcel_zip")

# -- the rules -------------------------------------------------------------------------------------------------------------------------
PRICE_BAND = (15_000.0, 250_000.0)                 # what an investor pays for a 1-3 family house in these markets (the research band)
CACHE_DAYS = 30
CACHE_VERSION = 1                                  # bump when a source's purchase shape or filters change
LOCAL_MAX_AGE_DAYS = 45                            # a local snapshot older than this is skipped ("stale_local_file")
ZIPS_PER_ROW = 10
MAX_SINCE_DAYS = 1825
TIER_WEIGHT = {1: 2, 2: 1, 3: 1}                   # rows a market adds per round of the interleave
# Sources that record no property ZIP (the Hamilton layer: GroupedLayer.zip is None): under a ZIP filter their markets are skipped,
# because a purchase they report can't be placed in a ZIP and a ZIP is never guessed.
ZIPLESS_SOURCES = frozenset({SRC_HAMILTON})
NO_ZIPS = "no_property_zips"                       # the report's reason for such a market under a ZIP filter
SOURCE_SECONDS = {SRC_SDF: 900.0, SRC_HAMILTON: 180.0, SRC_FRANKLIN: 180.0, SRC_SUMMIT: 180.0, SRC_DETROIT: 300.0}
BLOCKED_KINDS = frozenset({"bank", "land_bank", "government", "receiver", "ibuyer", "institutional"})
ROW_KEYS = ("entity", "market", "state", "zips", "purchases", "price_min", "price_max", "last_purchase", "source", "evidence")

# Owners that are not cash investors, or are out of reach. A company name matching one is dropped, whatever spelling carried it.
_LLC_LIKE = re.compile(r"\b(?:LLC|L L C|LP|L P|LLP|L L P|LLLP|PLLC|LTD)\b")
_NONPROFIT = re.compile(r"\b(?:CHURCH(?:ES)?|MINISTR(?:Y|IES)|MOSQUE|SYNAGOGUE|CONGREGATION|DIOCESE|ARCHDIOCESE|PARISH|HABITAT FOR HUMANITY|"
                        r"YMCA|YWCA|URBAN LEAGUE|NON ?PROFIT)\b")
_NONPROFIT_WEAK = re.compile(r"\b(?:FOUNDATION|UNIVERSITY|COLLEGE|SCHOOL|ACADEMY|HOSPITAL|COOPERATIVE|CO OP|CONDOMINIUMS?|HOMEOWNERS?|"
                             r"ASSOCIATION|ASSN|COMMUNITY DEVELOPMENT|NEIGHBORHOOD HOUSING|TEMPLE|CDC)\b")   # only without an LLC / LP suffix
_RELOCATION = re.compile(r"\bRELOCATION\b|\bCARTUS\b|\bSIRVA\b|\bGLOBAL MOBILITY\b")
_STRUCTURE = re.compile(r"\b(?:PROPCO|OPCO|REIT|SPV|SECURITIZATION|ISSUER)\b|\b(?:19|20)\d\d (?:SFR|[A-Z]{0,4}\d{1,2})\b")
_SOLE_PROPRIETOR = re.compile(r"\bD ?B ?A\b")
_EXCLUDED_OWNER = re.compile(r"\bREAL\s*TOKEN\b|\bREALTOKEN\b|\bREAL\s?T\b|\bREALT\b")   # scripts/detroit_blight_demo_engine.EXCLUDED_OWNERS

# -- entity keys (scripts/detroit_buyer_leaderboard.norm_entity, plus "&" = "AND" and a leading "THE" dropped) -----------------------
_SUFFIX = re.compile(r"\b(L\s?L\s?C|L\.L\.C|INC|INCORPORATED|CORP|CORPORATION|LTD|L\s?P|LLP|CO|COMPANY)\b")
# The spelling aliases are the leaderboard's own table (its _TYPO), read from the script: one table, so the two keys never drift, and no
# second copy of a recorded buyer's name in this file. Only the generic alias stands in when the script can't be loaded.
_TYPO_FALLBACK = {"1": "I"}
_TYPO_UNAVAILABLE = False

LAST_REPORT: dict[str, Any] = {}


class Skip(Exception):
    """A planned skip (no file, dry with no cache, not published ...): `code` is the reason reported."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Market:
    key: str
    label: str
    state: str
    county: str
    fips: str
    tier: int
    source: str | None


MARKETS: dict[str, Market] = {
    "cincinnati": Market("cincinnati", "Cincinnati", "OH", "Hamilton", "39061", 1, SRC_HAMILTON),
    "columbus": Market("columbus", "Columbus", "OH", "Franklin", "39049", 1, SRC_FRANKLIN),
    "indianapolis": Market("indianapolis", "Indianapolis", "IN", "Marion", "18097", 1, SRC_SDF),
    "cleveland": Market("cleveland", "Cleveland", "OH", "Cuyahoga", "39035", 2, SRC_CLEVELAND),
    "akron": Market("akron", "Akron", "OH", "Summit", "39153", 2, SRC_SUMMIT),
    "dayton": Market("dayton", "Dayton", "OH", "Montgomery", "39113", 2, None),
    "milwaukee": Market("milwaukee", "Milwaukee", "WI", "Milwaukee", "55079", 2, SRC_MILWAUKEE),
    "detroit": Market("detroit", "Detroit", "MI", "Wayne", "26163", 2, SRC_DETROIT),
    "memphis": Market("memphis", "Memphis", "TN", "Shelby", "47157", 3, None),             # Tier 3 spillover: no source checked yet
    "birmingham": Market("birmingham", "Birmingham", "AL", "Jefferson", "01073", 3, None),
}


@dataclass(frozen=True)
class Window:
    since: date                                    # first day inside
    until: date                                    # first day after (today + 1)
    lo: float = PRICE_BAND[0]
    hi: float = PRICE_BAND[1]

    def holds(self, day: date | None, price: float | None) -> bool:
        return day is not None and price is not None and self.since <= day < self.until and self.lo <= price <= self.hi


@dataclass(frozen=True)
class Purchase:
    """One company purchase as recorded (a person's name never gets this far)."""
    name: str                                      # the organization's own name (classify_owner's label)
    kind: str                                      # classify_owner's owner kind
    day: date
    price: float
    zip: str                                       # the property's ZIP, "" when the source has none
    deal: str                                      # one key per deed: a bulk deed's parcels share it
    parcels: int
    evidence: str                                  # the dataset URL and the public record id


@dataclass
class Tally:
    """Everything one company key did in one market."""
    names: Counter = field(default_factory=Counter)
    kinds: set[str] = field(default_factory=set)
    deals: dict[str, tuple[date, float, str]] = field(default_factory=dict)
    zips: Counter = field(default_factory=Counter)
    fixed: dict[str, Any] | None = None            # a source that only publishes totals (the leaderboard CSV)

    def add(self, p: Purchase) -> None:
        self.names[p.name] += 1
        self.kinds.add(p.kind)
        old = self.deals.get(p.deal)
        if old is None or (p.day, p.evidence) > (old[0], old[2]):
            self.deals[p.deal] = (p.day, p.price, p.evidence)
        if p.zip:
            self.zips[p.zip] += max(1, p.parcels)

    def numbers(self) -> tuple[int, float, float, date, str]:
        """(purchases, lowest price, highest price, last purchase, its evidence)."""
        if self.fixed is not None:
            f = self.fixed
            return int(f["purchases"]), float(f["price_min"]), float(f["price_max"]), f["last"], str(f["evidence"])
        deals = list(self.deals.values())
        last = max(deals, key=lambda d: (d[0], d[2]))
        return len(deals), min(d[1] for d in deals), max(d[1] for d in deals), last[0], last[2]


# ======================================================================================================================================
# small pure helpers
# ======================================================================================================================================
def _typo_aliases() -> dict[str, str]:
    """scripts/detroit_buyer_leaderboard._TYPO, else _TYPO_FALLBACK when that script can't be loaded (tried once per process)."""
    global _TYPO_UNAVAILABLE
    mod = sys.modules.get("detroit_buyer_leaderboard")
    if mod is None and not _TYPO_UNAVAILABLE:
        try:
            mod = _script_module("detroit_buyer_leaderboard")
        except Exception:                                          # noqa: BLE001 - the generic alias still merges spellings
            _TYPO_UNAVAILABLE = True
    table = getattr(mod, "_TYPO", None)
    return table if isinstance(table, dict) else _TYPO_FALLBACK


def entity_key(name: Any) -> str:
    """One key per company across spellings: upper case, no punctuation, no legal suffix (LLC, INC, CORP, LTD, LP, LLP, CO, COMPANY), a
    trailing plural S dropped, "&" and "AND" the same, a leading "THE" dropped, typo aliases, the words sorted. "Acme Homes, L.L.C." and
    "THE ACME HOME LLC" are one company."""
    t = re.sub(r"[^A-Z0-9& ]", " ", str(name or "").upper())
    t = re.sub(r"\bAND\b", "&", t)
    t = re.sub(r"^\s*THE\s+", " ", t)
    t = _SUFFIX.sub(" ", t)
    typo = _typo_aliases()
    words = []
    for w in t.split():
        w = typo.get(w, w)
        if len(w) > 3 and w.endswith("S") and not w.endswith("SS"):
            w = w[:-1]
        words.append(w)
    return " ".join(sorted(words))


def display_name(label: str) -> str:
    """The recorded company name, tidied: one space between words and "L L C" / "L L P" / "L P" written LLC / LLP / LP."""
    t = " ".join(str(label or "").split())
    t = re.sub(r"\bL L C\b", "LLC", t)
    t = re.sub(r"\bL L P\b", "LLP", t)
    return re.sub(r"\bL P\b", "LP", t).strip()


def company(name: Any) -> pde.OwnerClass | None:
    """classify_owner's answer when it names an ORGANIZATION (a printable entity name), else None (a person, a personal trust, an estate)."""
    text = str(name or "").strip()
    if not text:
        return None
    oc = pde.classify_owner([text])
    if oc.kind in ("individual", "unknown") or not oc.entity:
        return None
    return oc


def exclusion(name: str, kind: str) -> str | None:
    """Why this company is not a buyer to pursue (a category code), or None. The pilot policy first, then the non-investor patterns."""
    if kind in BLOCKED_KINDS:
        return "policy"
    try:
        from engine.offer_math import pilot_block_reason
        if pilot_block_reason(owner_name=name, owner_kind=kind):
            return "policy"
    except Exception:                                              # noqa: BLE001 - a broken screen fails closed, never open
        return "policy_error"
    t = pde._squash(name)
    if _EXCLUDED_OWNER.search(t):
        return "excluded_owner"
    if _NONPROFIT.search(t) or (not _LLC_LIKE.search(t) and _NONPROFIT_WEAK.search(t)):
        return "nonprofit"
    if _RELOCATION.search(t):
        return "relocation"
    if _STRUCTURE.search(t):
        return "institutional_structure"
    if _SOLE_PROPRIETOR.search(t):
        return "sole_proprietor"
    return None


def as_date(value: Any) -> date | None:
    """A recorded date: epoch milliseconds (ArcGIS), ISO or Y/M/D (with any time after it), M/D/Y, or "Jan  2 2026"; None otherwise."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        out: date | None = value.date()
    elif isinstance(value, date):
        out = value
    elif isinstance(value, (int, float)) or re.fullmatch(r"-?\d{10,14}", str(value).strip()):
        try:
            out = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=float(value))).date()
        except (OverflowError, ValueError):
            return None
    else:
        text = " ".join(str(value).split())
        out = None
        try:
            if m := re.match(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", text):
                out = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            elif m := re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", text):
                out = date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
            elif m := re.match(r"([A-Za-z]{3})[A-Za-z]*\.? (\d{1,2}),? (\d{4})", text):
                out = datetime.strptime(f"{m.group(1).title()} {m.group(2)} {m.group(3)}", "%b %d %Y").date()
        except ValueError:
            return None
    return out if out is not None and date(1900, 1, 1) <= out <= date(2100, 12, 31) else None


def money(value: Any) -> float | None:
    n = pde._num(value)
    return n if n is not None and n >= 0 else None


def zip5(value: Any) -> str:
    """The first 5-digit ZIP in a value ("44305", "44305-1234", "AKRON OH 44305"), else ""."""
    m = re.search(r"(?<!\d)(\d{5})(?:-\d{4})?(?!\d)", str(value or ""))
    return m.group(1) if m else ""


def zip_filter(zips: Any) -> frozenset[str] | None:
    """The ZIPs a ZIP filter asks for: None when `zips` is None (no filter), else every valid 5-digit ZIP it names ("43206", "43206-1234";
    a list, or one string with commas or spaces between them). Anything else is dropped, so a filter that names no valid ZIP keeps
    nothing: it is never widened to the whole market."""
    if zips is None:
        return None
    items = re.split(r"[\s,;]+", zips) if isinstance(zips, str) else list(zips) if isinstance(zips, (list, tuple, set, frozenset)) else []
    return frozenset(m.group(1) for m in (re.fullmatch(r"(\d{5})(?:-\d{4})?", str(z).strip()) for z in items) if m)


def rows_in_zips(rows: Iterable[Any], zips: Any) -> list[dict[str, Any]]:
    """The rows (discover_repeat_buyers' shape) whose recorded "zips" name one of `zips`, in their order. A row with no ZIPs (a market whose
    source records none: ZIPLESS_SOURCES) never matches, because its purchases can't be placed in a ZIP and one is never guessed; such a
    company comes only from a market-wide discovery (zips=None). zips=None keeps every row; a filter with no valid ZIP keeps none."""
    wanted = zip_filter(zips)
    out: list[dict[str, Any]] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        recorded = r.get("zips") if isinstance(r.get("zips"), (list, tuple)) else []
        if wanted is None or {zip5(z) for z in recorded} & wanted:
            out.append(r)
    return out


def records_zips(market: Any) -> bool:
    """Does this market's source record each purchase's property ZIP (so a ZIP filter can place its companies)? False for an unknown
    market, a market with no allowed source and a ZIPLESS_SOURCES one (Hamilton / Cincinnati)."""
    key = re.sub(r"[^a-z0-9]+", "_", str(market or "").strip().lower()).strip("_")
    m = MARKETS.get(key)
    return bool(m is not None and m.source and m.source not in ZIPLESS_SOURCES)


def window_for(today: date, since_days: int, band: tuple[float, float] = PRICE_BAND) -> Window:
    days = max(1, min(int(since_days), MAX_SINCE_DAYS))
    return Window(today - timedelta(days=days), today + timedelta(days=1), float(band[0]), float(band[1]))


def sdf_years(window: Window, today: date) -> list[int]:
    """The SDF filing years to read, newest first: this year, and each earlier year whose own months the window still reaches (it starts
    before November 1 of that year)."""
    month, day = SDF_NEXT_FILE_FROM
    return [y for y in range(today.year, window.since.year - 1, -1) if y == today.year or window.since < date(y, month, day)]


def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(ET)
    return now if now.tzinfo else now.replace(tzinfo=ET)


# ======================================================================================================================================
# folders and the cache
# ======================================================================================================================================
def state_dir() -> Path:
    """BUYER_SOURCING_STATE_DIR itself, else <LEAD_SOURCING_STATE_DIR | PUBLIC_DATA_STATE_DIR | state>/buyer_sourcing (git-ignored)."""
    own = os.environ.get("BUYER_SOURCING_STATE_DIR", "").strip()
    if own:
        return Path(own)
    base = (os.environ.get("LEAD_SOURCING_STATE_DIR") or os.environ.get("PUBLIC_DATA_STATE_DIR") or "").strip()
    return (Path(base) if base else ROOT / "state") / "buyer_sourcing"


def data_dir() -> Path:
    """Where the engines' local snapshots live (BUYER_SOURCING_DATA_DIR, default data/)."""
    env = os.environ.get("BUYER_SOURCING_DATA_DIR", "").strip()
    return Path(env) if env else ROOT / "data"


def cache_path() -> Path:
    return state_dir() / "cache.db"


def _private_dir() -> Path:
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(d, 0o700)
    return d


def _write_private(path: Path, data: bytes) -> None:
    """temp file in the same folder, fsync, mode 600, os.replace: a crash never leaves half a file."""
    _private_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def cache_get(key: str, now: datetime) -> Any:
    """The value stored under `key` less than CACHE_DAYS old, else None. Read-only: a read never creates or changes the file."""
    path = cache_path()
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute("SELECT at, value FROM cache WHERE key=?", (key,)).fetchone()
        finally:
            con.close()
        if not row:
            return None
        at = datetime.fromisoformat(row[0])
        if now.astimezone(timezone.utc) - at.astimezone(timezone.utc) >= timedelta(days=CACHE_DAYS):
            return None
        return json.loads(row[1])
    except (sqlite3.Error, ValueError, TypeError):                 # a damaged cache is a miss, never an answer
        return None


def cache_put(key: str, value: Any, now: datetime) -> None:
    _private_dir()
    path = cache_path()
    con = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, at TEXT, value TEXT)")
        con.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, now.astimezone(timezone.utc).isoformat(), json.dumps(value)))
    finally:
        con.close()
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)


def _pack(purchases: Iterable[Purchase]) -> list[list[Any]]:
    return [[p.name, p.kind, p.day.isoformat(), p.price, p.zip, p.deal, p.parcels, p.evidence] for p in purchases]


def _unpack(rows: Any) -> list[Purchase]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        try:
            out.append(Purchase(str(r[0]), str(r[1]), date.fromisoformat(r[2]), float(r[3]), str(r[4]), str(r[5]), int(r[6]), str(r[7])))
        except (IndexError, TypeError, ValueError):
            continue
    return out


# ======================================================================================================================================
# HTTP (always engine.public_data_enricher._fetch: robots first, pacing, stop on 401 / 403 / 429, a deadline)
# ======================================================================================================================================
def _header(resp: Any, name: str) -> str:
    headers = getattr(resp, "headers", None) or {}
    for k, v in headers.items():
        if str(k).lower() == name.lower():
            return str(v)
    return ""


def _arcgis(source: str, url: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
    """One ArcGIS REST query (GET, f=json, no geometry) -> (attribute dicts, the server cut the answer at its record cap)."""
    resp = pde._fetch(source, "GET", url, params={"returnGeometry": "false", "f": "json", **params})
    data = pde._json(resp, source)
    if not isinstance(data, dict):
        raise pde.SourceError(source, "parse")
    err = data.get("error")
    if err:
        if isinstance(err, dict) and err.get("code") in (401, 403, 498, 499):
            pde._STOPPED[source] = "auth"                          # the same rule as engine.public_data_enricher._arcgis: stop, never retry
            raise pde.SourceError(source, "auth")
        raise pde.SourceError(source, "arcgis_error")
    feats = [f.get("attributes") or {} for f in data.get("features") or [] if isinstance(f, dict)]
    return feats, bool(data.get("exceededTransferLimit"))


def _download(source: str, url: str, max_bytes: int, timeout: float = 120.0) -> bytes:
    resp = pde._fetch(source, "GET", url, timeout=timeout)
    body = getattr(resp, "content", b"") or b""
    if len(body) > max_bytes:
        raise pde.SourceError(source, "too_large")
    return bytes(body)


# ======================================================================================================================================
# Indiana Sales Disclosure Forms (Marion)
# ======================================================================================================================================
def _encoding(start: bytes) -> str:
    if start[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return "utf-16"
    if start[:3] == b"\xef\xbb\xbf":
        return "utf-8-sig"
    if len(start) >= 2 and start[1] == 0:
        return "utf-16-le"
    if len(start) >= 2 and start[0] == 0:
        return "utf-16-be"
    return "utf-8"


def _member(z: zipfile.ZipFile, base: str) -> str:
    for name in z.namelist():
        if Path(name).name.upper() == base.upper():
            return name
    raise Skip("parse_missing_file")


def _tab_rows(z: zipfile.ZipFile, base: str, fields: tuple[str, ...]) -> Iterator[dict[str, str]]:
    """The named columns only of one tab-delimited, double-quoted SDF text file (UTF-16 or UTF-8, BOM or not)."""
    member = _member(z, base)
    with z.open(member) as raw:
        enc = _encoding(raw.read(4))
    csv.field_size_limit(max(csv.field_size_limit(), 10_000_000))
    with z.open(member) as raw:
        reader = csv.reader(io.TextIOWrapper(raw, encoding=enc, errors="replace", newline=""), delimiter="\t", quotechar='"')
        head = [h.strip().lstrip("﻿") for h in next(reader, [])]
        idx = {f: head.index(f) for f in fields if f in head}
        if "SDF_ID" not in idx:
            raise Skip("parse_columns")
        for row in reader:
            if row:
                yield {f: (row[i].strip() if i < len(row) else "") for f, i in idx.items()}


def _yes(r: dict[str, str], f: str) -> bool:
    return r.get(f, "").strip().upper() == "Y"


def _sdf_sale(r: dict[str, str], window: Window) -> tuple[date, float, str] | None:
    """(conveyance day, price in dollars, transaction id) for a residential purchase for value inside the window, else None."""
    if not _yes(r, "C10_Residential_Property") or _yes(r, "B3_Vacant_Land") or not _yes(r, "B1_Valuable_Consider"):
        return None
    if any(_yes(r, f) for f in SDF_NOT_PURCHASE) or (money(r.get("E4_Relationship_Discount")) or 0) > 0:
        return None
    cents = money(r.get("E1_Sales_Price"))
    day = as_date(r.get("C7_Conveyance_Date"))
    price = cents / 100.0 if cents is not None else None
    if not window.holds(day, price):
        return None
    return day, price, (r.get("Unique_Sales_ID") or r.get("SDF_ID") or "").strip()     # type: ignore[return-value]


def parse_sdf(path: Path | str | bytes, window: Window, *, county: str = SDF_COUNTY, url: str = "") -> list[Purchase]:
    """Company purchases in one SDF zip: the county's residential, for-value, arm's-length sales inside the window whose every parcel is
    an improved 1-3 family class, one purchase per company buyer. A revised form (a repeated SDF_ID) keeps its last row."""
    z = zipfile.ZipFile(io.BytesIO(path) if isinstance(path, bytes) else path)
    with z:
        latest: dict[str, tuple[date, float, str] | None] = {}
        for r in _tab_rows(z, "SALEDISC.txt", SDF_DISC_FIELDS):
            sid = r.get("SDF_ID", "")
            if sid and r.get("County_ID", "").zfill(2) == county:
                latest[sid] = _sdf_sale(r, window)
        sales = {sid: v for sid, v in latest.items() if v is not None}
        parcels: dict[str, list[tuple[str, str]]] = {}
        for r in _tab_rows(z, "SALEPARCEL.txt", SDF_PARCEL_FIELDS):
            sid = r.get("SDF_ID", "")
            if sid in sales:
                parcels.setdefault(sid, []).append((r.get("P2_6_Prop_Class_Code", "").split(".")[0], zip5(r.get("A5_ZipCode"))))
        kept = {sid: rows for sid, rows in parcels.items() if rows and all(c in SDF_RES_CLASSES for c, _ in rows)}
        out: list[Purchase] = []
        for r in _tab_rows(z, "SALECONTAC.txt", SDF_CONTACT_FIELDS):
            sid = r.get("SDF_ID", "")
            if sid not in kept or r.get("Contact_Type", "").upper() != "B":
                continue
            oc = company(r.get("Name"))
            if oc is None:
                continue
            day, price, txn = sales[sid]
            zips = [zc for _c, zc in kept[sid] if zc]
            out.append(Purchase(oc.entity or "", oc.kind, day, price, zips[0] if zips else "", f"sdf:{txn or sid}", len(kept[sid]),
                                f"{url or 'STATS Indiana SDF'} (SDF_ID {sid})"))
    return out


def _company_buyer(r: dict[str, str]) -> dict[str, str] | None:
    """A SALECONTAC row as the extract keeps it: a buyer (Contact_Type B) that names an organization, with that organization's own name
    only (classify_owner's label: "DOE JANE & SAMPLE HOLDINGS LLC" keeps "SAMPLE HOLDINGS LLC"); None for everyone else."""
    if r.get("Contact_Type", "").strip().upper() != "B":
        return None
    oc = company(r.get("Name"))
    return {"SDF_ID": r.get("SDF_ID", ""), "Contact_Type": "B", "Name": oc.entity or ""} if oc is not None and oc.entity else None


def sdf_extract(data: bytes) -> bytes:
    """The part of a published SDF zip parse_sdf reads, as a new zip: SALEDISC.txt and SALEPARCEL.txt with only SDF_DISC_FIELDS /
    SDF_PARCEL_FIELDS, and SALECONTAC.txt with only the company buyers (_company_buyer: SDF_ID, Contact_Type, the organization's name).
    The published contact file also names every buyer and seller with their street, phone and e-mail address (though the publisher says
    e-mails are excluded): none of that is ever written to disk. parse_sdf gives the same purchases from the extract as from the file."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for base, fields, keep in (("SALEDISC.txt", SDF_DISC_FIELDS, None), ("SALEPARCEL.txt", SDF_PARCEL_FIELDS, None),
                                   ("SALECONTAC.txt", SDF_CONTACT_FIELDS, _company_buyer)):
            buf = io.StringIO()
            w = csv.writer(buf, delimiter="\t", quotechar='"', quoting=csv.QUOTE_ALL, lineterminator="\r\n")
            w.writerow(fields)
            for r in _tab_rows(src, base, fields):
                row = keep(r) if keep is not None else r
                if row is not None:
                    w.writerow([row.get(f, "") for f in fields])
            dst.writestr(base, buf.getvalue().encode("utf-8"))
    return out.getvalue()


def as_aware(text: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(text or ""))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _reduce_saved_copy(path: Path, meta_path: Path, meta: dict[str, Any]) -> dict[str, Any]:
    """A copy saved before the extract existed (the whole published file) is reduced to sdf_extract in place; an older extract, or a file
    that can't be read, is deleted (the next download replaces it). Returns the copy's metadata ({} when it is gone)."""
    if meta.get("extract") is None:
        try:
            reduced = sdf_extract(path.read_bytes())
        except (OSError, Skip, zipfile.BadZipFile, csv.Error, UnicodeError, ValueError):
            reduced = None
        if reduced is not None:
            meta = {**meta, "extract": SDF_EXTRACT_VERSION, "extract_bytes": len(reduced)}
            _write_private(path, reduced)
            _write_private(meta_path, json.dumps(meta).encode())
            return meta
    for p in (path, meta_path):
        with contextlib.suppress(OSError):
            p.unlink()
    return {}


def _sdf_file(year: int, *, dry: bool, now: datetime) -> Path:
    """This filing year's extract (sdf_extract) in the state folder: reused for SDF_REUSE_DAYS, then kept when a HEAD shows the published
    file unchanged, else downloaded again. When the server can't answer (or refuses), a copy checked less than CACHE_DAYS ago still stands.
    A dry run reads whatever copy is there and changes nothing."""
    url = SDF_URL.format(year=year)
    path = state_dir() / f"SDF_{year}.zip"
    meta_path = state_dir() / f"SDF_{year}.zip.json"
    meta = _read_json(meta_path) if path.exists() else {}
    if path.exists() and not dry and meta.get("extract") != SDF_EXTRACT_VERSION:
        meta = _reduce_saved_copy(path, meta_path, meta)
    seen = as_aware(meta.get("checked_at") or meta.get("fetched_at"))
    age = (now - seen).total_seconds() / 86400 if seen else None
    usable = age is not None and age < CACHE_DAYS
    if dry:
        if usable:
            return path
        raise Skip("dry_no_cache")
    if age is not None and age < SDF_REUSE_DAYS:
        return path
    try:
        return _sdf_refresh(url, path, meta_path, meta, now)
    except (Skip, pde.SourceError):
        if usable:
            return path
        raise


def _sdf_refresh(url: str, path: Path, meta_path: Path, meta: dict[str, Any], now: datetime) -> Path:
    """HEAD first (size cap, unchanged = keep the copy), then the download, written atomically with its metadata."""
    size, modified = 0, ""
    try:
        head = pde._fetch(SRC_SDF, "HEAD", url)
        size, modified = int(money(_header(head, "Content-Length")) or 0), _header(head, "Last-Modified")
    except pde.SourceError as exc:
        if exc.code == "http_404":
            raise Skip("not_published") from None
        if exc.code in ("robots", "stopped", "timeout", "http_401", "http_403", "http_429"):
            raise                                                  # anything else (405, 5xx, network): the download itself is tried
    if size > SDF_MAX_BYTES:
        raise pde.SourceError(SRC_SDF, "too_large")
    if meta and modified and meta.get("last_modified") == modified and (not size or int(meta.get("size") or 0) == size):
        _write_private(meta_path, json.dumps({**meta, "checked_at": now.astimezone(timezone.utc).isoformat()}).encode())
        return path
    try:
        body = _download(SRC_SDF, url, SDF_MAX_BYTES, timeout=300.0)
    except pde.SourceError as exc:
        if exc.code == "http_404":
            raise Skip("not_published") from None
        raise
    if not zipfile.is_zipfile(io.BytesIO(body)):
        raise pde.SourceError(SRC_SDF, "parse")
    try:
        reduced = sdf_extract(body)                                # the published file itself is never written: only what is read
    except (zipfile.BadZipFile, csv.Error, UnicodeError, ValueError, EOFError) as exc:
        raise pde.SourceError(SRC_SDF, "parse") from exc
    stamp = now.astimezone(timezone.utc).isoformat()
    _write_private(path, reduced)
    # size / sha256 / last_modified describe the PUBLISHED file (the next HEAD is compared with them), extract_bytes the copy kept here
    _write_private(meta_path, json.dumps({"url": url, "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                                          "last_modified": modified, "fetched_at": stamp, "checked_at": stamp,
                                          "extract": SDF_EXTRACT_VERSION, "extract_bytes": len(reduced)}).encode())
    return path


def _collect_sdf(window: Window, *, dry: bool, now: datetime) -> list[Purchase]:
    out: list[Purchase] = []
    read, skips = 0, []
    for year in sdf_years(window, now.date()):
        try:
            path = _sdf_file(year, dry=dry, now=now)
        except Skip as s:
            skips.append(s.code)
            continue
        out += parse_sdf(path, window, url=SDF_URL.format(year=year))
        read += 1
    if not read:
        raise Skip("dry_no_cache" if "dry_no_cache" in skips else (skips[0] if skips else "not_published"))
    return out


# ======================================================================================================================================
# Hamilton / Franklin: grouped ArcGIS queries
# ======================================================================================================================================
@dataclass(frozen=True)
class GroupedLayer:
    source: str
    query_url: str
    layer_url: str
    owner: str
    date: str
    price: str
    zip: str | None
    filters: str


HAMILTON = GroupedLayer(SRC_HAMILTON, pde.CAGIS_PARCELS, HAMILTON_LAYER, "OWNNM1", "SALDAT", "SALAMT", None,
                        "CLASS IN (510,520,530) AND INSTTY IN ('WD','LW','FD','SD')")
FRANKLIN = GroupedLayer(SRC_FRANKLIN, pde.FRANKLIN_PARCELS, FRANKLIN_LAYER, "OWNERNME1", "SALEDATE", "SALEPRICE", "ZIPCD",
                        "CLASSCD IN ('510','520','530')")


def grouped_params(layer: GroupedLayer, since: date, until: date, lo: float, hi: float) -> dict[str, Any]:
    likes = " OR ".join(f"{layer.owner} LIKE '{p}'" for p in ENTITY_LIKES)
    where = (f"{layer.date} >= DATE '{since.isoformat()}' AND {layer.date} < DATE '{until.isoformat()}' AND "
             f"{layer.price} BETWEEN {int(lo)} AND {int(hi)} AND {layer.filters} AND ({likes})")
    groups = ",".join(f for f in (layer.owner, layer.date, layer.price, layer.zip) if f)
    stats = [{"statisticType": "count", "onStatisticField": "OBJECTID", "outStatisticFieldName": COUNT_ALIAS}]
    return {"where": where, "groupByFieldsForStatistics": groups, "outStatistics": json.dumps(stats)}


def grouped_rows(layer: GroupedLayer, since: date, until: date, lo: float, hi: float, depth: int = 0) -> list[dict[str, Any]]:
    """Every group in [since, until): a window the server cuts at its record cap is halved and asked again (MAX_SPLITS deep at most)."""
    rows, capped = _arcgis(layer.source, layer.query_url, grouped_params(layer, since, until, lo, hi))
    if not capped:
        return rows
    if depth >= MAX_SPLITS or (until - since).days < 2:
        raise pde.SourceError(layer.source, "truncated")
    mid = since + timedelta(days=(until - since).days // 2)
    return grouped_rows(layer, since, mid, lo, hi, depth + 1) + grouped_rows(layer, mid, until, lo, hi, depth + 1)


def _count(attrs: dict[str, Any]) -> int:
    for k, v in attrs.items():
        if str(k).lower() == COUNT_ALIAS:
            n = money(v)
            return int(n) if n else 1
    return 1


def grouped_purchases(layer: GroupedLayer, rows: Iterable[dict[str, Any]]) -> list[Purchase]:
    out = []
    for a in rows:
        oc = company(a.get(layer.owner))
        day, price = as_date(a.get(layer.date)), money(a.get(layer.price))
        if oc is None or day is None or price is None:
            continue
        out.append(Purchase(oc.entity or "", oc.kind, day, price, zip5(a.get(layer.zip)) if layer.zip else "", f"{day.isoformat()}|{price:.0f}",
                            _count(a), f"{layer.layer_url} ({layer.owner} group)"))
    return out


def _collect_grouped(layer: GroupedLayer, window: Window) -> list[Purchase]:
    return grouped_purchases(layer, grouped_rows(layer, window.since, window.until, window.lo, window.hi))


# ======================================================================================================================================
# Summit County (Akron): the non-exempt sales ledger
# ======================================================================================================================================
def summit_links(html: str, window: Window) -> list[str]:
    """The current SC750 file (a version-numbered name) and the year-named files the window reaches, newest first (SUMMIT_MAX_FILES)."""
    found = list(dict.fromkeys(m.group(1) for m in _SUMMIT_LINK.finditer(html or "")))
    years = sorted((s for s in found if re.fullmatch(r"(?:19|20)\d\d", s) and int(s) >= window.since.year), reverse=True)
    versions = sorted((s for s in found if s not in years and not re.fullmatch(r"(?:19|20)\d\d", s)),
                      key=lambda s: (int(s) if s.isdigit() else -1, s), reverse=True)
    picks = versions[:1] + years
    return [f"{SUMMIT_ORIGIN}/sites/default/files/assets/forms/SC750_NXMPSALES_{s}.zip" for s in picks[:SUMMIT_MAX_FILES]]


def parse_summit(data: bytes, window: Window, *, url: str = "") -> list[Purchase]:
    """Company purchases in one SC750 zip (its first CSV): 1-3 family land use, the grantee is the buyer."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = [n for n in z.namelist() if n.lower().endswith((".csv", ".txt"))]
        if not names:
            raise pde.SourceError(SRC_SUMMIT, "parse")
        raw = z.read(names[0])
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    first = text.split("\n", 1)[0]
    reader = csv.reader(io.StringIO(text), delimiter=max([",", "|", "\t", ";"], key=first.count))
    head = [h.strip().upper() for h in next(reader, [])]
    idx = {h: i for i, h in enumerate(head)}
    if not {"LUC", "PRICE", "SALE_DATE", "GRANTEE_1"} <= set(idx):
        raise pde.SourceError(SRC_SUMMIT, "parse")

    def get(row: list[str], name: str) -> str:
        i = idx.get(name)
        return row[i].strip() if i is not None and i < len(row) else ""

    out = []
    for row in reader:
        if not row or get(row, "LUC").split(".")[0] not in SUMMIT_LUC:
            continue
        day, price = as_date(get(row, "SALE_DATE")), money(get(row, "PRICE"))
        if not window.holds(day, price):
            continue
        conv = get(row, "CONVEYANCE_NO")
        for buyer in (get(row, "GRANTEE_1"), get(row, "GRANTEE_2")):
            oc = company(buyer)
            if oc is None:
                continue
            out.append(Purchase(oc.entity or "", oc.kind, day, price, zip5(get(row, "CITYZIPST")),       # type: ignore[arg-type]
                                f"summit:{conv}" if conv else f"{day.isoformat()}|{price:.0f}", 1,     # type: ignore[union-attr]
                                f"{url or SUMMIT_PAGE} (CONVEYANCE_NO {conv})" if conv else f"{url or SUMMIT_PAGE} (GRANTEE_1)"))
    return out


def _collect_summit(window: Window, *, dry: bool) -> list[Purchase]:
    if dry:
        raise Skip("dry_no_cache")
    page = pde._fetch(SRC_SUMMIT, "GET", SUMMIT_PAGE)
    links = summit_links(str(getattr(page, "text", "") or ""), window)
    if not links:
        raise Skip("no_link")
    out: list[Purchase] = []
    for url in links:
        out += parse_summit(_download(SRC_SUMMIT, url, SUMMIT_MAX_BYTES), window, url=url)
    return out


# ======================================================================================================================================
# Detroit: the leaderboard's own functions through a robots-checked fetcher, else its newest local CSV
# ======================================================================================================================================
def _script_module(name: str) -> Any:
    """A scripts/ module, imported with sys.path put back exactly as it was (the leaderboard adds scripts/ to it when imported)."""
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    saved = list(sys.path)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        return importlib.import_module(name)
    finally:
        sys.path[:] = saved


class GatedFetcher:
    """`query(layer, params)` -> attribute dicts, paged, every page through engine.public_data_enricher._fetch (robots first)."""

    def __init__(self, source: str, layers: dict[str, str]):
        self.source, self.layers = source, layers
        self.requests = 0

    def query(self, layer: str, params: dict[str, Any], *, page: int = 1000) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for _ in range(DETROIT_PAGES):
            self.requests += 1
            got, more = _arcgis(self.source, f"{self.layers[layer]}/query", {**params, "resultOffset": len(rows), "resultRecordCount": page})
            rows += got
            if not got or not more:
                return rows
        raise pde.SourceError(self.source, "truncated")


def detroit_live(window: Window) -> list[Purchase]:
    lb = _script_module("detroit_buyer_leaderboard")
    fx = GatedFetcher(SRC_DETROIT, {"parcels": DETROIT_LAYER})
    entities = lb.group(lb.fetch_sales(fx, window.since, window.lo, window.hi))
    out = []
    for e in entities.values():
        name = e["names"].most_common(1)[0][0]
        oc = company(name)
        if oc is None:
            continue
        for b in e["buys"]:
            day, price = as_date(b.get("date")), money(b.get("price"))
            if day is None or price is None:
                continue
            pid = str(b.get("parcel_id") or "").strip()
            out.append(Purchase(oc.entity or "", oc.kind, day, price, zip5(b.get("zip")), f"{day.isoformat()}|{price:.0f}", 1,
                                f"{DETROIT_LAYER} (parcel_id {pid})" if pid else f"{DETROIT_LAYER} (taxpayer_1)"))
    return out


def detroit_csv(window: Window, now: datetime) -> dict[str, Tally]:
    """The newest data/detroit/buyer_leaderboard_<YYYYMMDD>.csv (LOCAL_MAX_AGE_DAYS at most) as totals per company."""
    folder = data_dir() / "detroit"
    found = sorted((m.group(1), p) for p in (folder.iterdir() if folder.is_dir() else ()) if (m := _DETROIT_CSV.match(p.name)))
    if not found:
        raise Skip("no_local_file")
    stamp, path = found[-1]
    made = datetime.strptime(stamp, "%Y%m%d").date()
    if (now.date() - made).days > LOCAL_MAX_AGE_DAYS:
        raise Skip("stale_local_file")
    tallies: dict[str, Tally] = {}
    with path.open(newline="", encoding="utf-8-sig") as fh:
        for r in csv.DictReader(fh):
            oc = company(r.get("entity"))
            last = as_date(r.get("latest_buy"))
            buys, lo, hi = money(r.get("buys")), money(r.get("min")), money(r.get("max"))
            if oc is None or last is None or not buys or lo is None or hi is None or not window.since <= last < window.until:
                continue
            zips = Counter()
            for part in str(r.get("top_zips") or "").split(";"):
                z, _, n = part.strip().partition(":")
                if zip5(z):
                    zips[zip5(z)] += int(money(n) or 1)
            key = entity_key(oc.entity)
            if not key:
                continue
            t = tallies.setdefault(key, Tally(fixed={"purchases": 0, "price_min": lo, "price_max": hi, "last": last,
                                                     "evidence": f"{DETROIT_LAYER} (leaderboard {made.isoformat()})"}))
            f = t.fixed or {}
            f.update(purchases=f["purchases"] + int(buys), price_min=min(f["price_min"], lo), price_max=max(f["price_max"], hi),
                     last=max(f["last"], last))
            t.names[oc.entity or ""] += 1
            t.kinds.add(oc.kind)
            t.zips.update(zips)
    return tallies


# ======================================================================================================================================
# local snapshots: Milwaukee MPROP, Cleveland Property Insights
# ======================================================================================================================================
def _fresh_local(path: Path, now: datetime) -> Path:
    if not path.is_file():
        raise Skip("no_local_file")
    age = now.timestamp() - path.stat().st_mtime
    if age > LOCAL_MAX_AGE_DAYS * 86400:
        raise Skip("stale_local_file")
    return path


def _csv_columns(path: Path, fields: tuple[str, ...]) -> Iterator[dict[str, str]]:
    """Only the named columns of a local CSV (matched case-insensitively), row by row."""
    csv.field_size_limit(max(csv.field_size_limit(), 10_000_000))
    with path.open(newline="", encoding="utf-8-sig", errors="replace") as fh:
        reader = csv.reader(fh)
        head = [h.strip().lower() for h in next(reader, [])]
        idx = {f: head.index(f.lower()) for f in fields if f.lower() in head}
        for row in reader:
            if row:
                yield {f: (row[i].strip() if i < len(row) else "") for f, i in idx.items()}


def milwaukee_purchases(path: Path, window: Window) -> list[Purchase]:
    """Entity-owned 1-4 unit parcels whose last conveyance (a WD / SW / PR / TD / SD deed with a transfer fee) is in the window."""
    mke = _script_module("milwaukee_distress_engine")
    out = []
    for r in _csv_columns(path, MILWAUKEE_FIELDS):
        if r.get("CONVEY_TYPE", "").upper() not in MILWAUKEE_DEEDS or not mke.residential_ok(r)[0]:
            continue
        day, price = as_date(r.get("CONVEY_DATE")), mke.implied_price(r.get("CONVEY_FEE"))
        if not price or not window.holds(day, price):
            continue
        oc = company(r.get("OWNER_NAME_1"))
        if oc is None:
            continue
        out.append(Purchase(oc.entity or "", oc.kind, day, float(price), zip5(r.get("GEO_ZIP_CODE")),           # type: ignore[arg-type]
                            f"{day.isoformat()}|{r.get('CONVEY_FEE', '')}", 1,                                    # type: ignore[union-attr]
                            f"{MILWAUKEE_DATASET} (TAXKEY {r.get('TAXKEY', '')})"))
    return out


def cleveland_purchases(path: Path, window: Window) -> list[Purchase]:
    """Company-owned 1-3 family parcels (class R, land use 5100 / 5200 / 5300) whose last recorded sale is in the window."""
    out = []
    for r in _csv_columns(path, CLEVELAND_FIELDS):
        if r.get("property_class", "").upper() != "R" or r.get("tax_luc", "").split(".")[0] not in CLEVELAND_LUC:
            continue
        day, price = as_date(r.get("last_transfer_date")), money(r.get("last_sales_amount"))
        if not window.holds(day, price):
            continue
        oc = company(r.get("parcel_owner"))
        if oc is None:
            continue
        out.append(Purchase(oc.entity or "", oc.kind, day, float(price), zip5(r.get("ZIPCTA") or r.get("parcel_zip")),  # type: ignore[arg-type]
                            f"{day.isoformat()}|{price:.0f}", 1, f"{CLEVELAND_LAYER} (parcelpin {r.get('parcelpin', '')})"))  # type: ignore[union-attr]
    return out


# ======================================================================================================================================
# tally -> rows
# ======================================================================================================================================
def tally(purchases: Iterable[Purchase], window: Window) -> dict[str, Tally]:
    """Purchases inside the window, grouped by entity_key (every spelling and owner kind a key used is kept for the screen)."""
    out: dict[str, Tally] = {}
    for p in purchases:
        if not window.holds(p.day, p.price):
            continue
        key = entity_key(p.name)
        if key:
            out.setdefault(key, Tally()).add(p)
    return out


def finish(tallies: dict[str, Tally], market: Market, source: str, *, min_purchases: int,
           zips: frozenset[str] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The rows of one market (most purchases first, then the most recent) and its counts. A key is dropped when ANY of its spellings or
    owner kinds is screened out (exclusion()). `zips` (a ZIP filter, zip_filter()): only a company with a recorded purchase in one of them
    is kept, judged on every ZIP its purchases carry (not only the ZIPS_PER_ROW the row lists), and those ZIPs lead its row's "zips";
    the repeat buyers it leaves out are counted under "outside_zips"."""
    rows, excluded, outside = [], Counter(), 0
    screened: dict[tuple[str, str], str | None] = {}
    for key, t in tallies.items():
        why = None
        for name in sorted(t.names):
            for kind in sorted(t.kinds):
                if (name, kind) not in screened:
                    screened[(name, kind)] = exclusion(name, kind)
                why = why or screened[(name, kind)]
        if why:
            excluded[why] += 1
            continue
        n, lo, hi, last, evidence = t.numbers()
        if n < max(1, int(min_purchases)):
            continue
        ranked = [z for z, _ in sorted(t.zips.items(), key=lambda kv: (-kv[1], kv[0]))]
        if zips is not None:
            hits = [z for z in ranked if z in zips]
            if not hits:                                           # no recorded purchase in those ZIPs (or none placed in any ZIP)
                outside += 1
                continue
            ranked = hits + [z for z in ranked if z not in zips]
        entity = display_name(max(t.names.items(), key=lambda kv: (kv[1], len(kv[0]), kv[0]))[0])
        rows.append({"entity": entity, "market": market.key, "state": market.state, "zips": ranked[:ZIPS_PER_ROW], "purchases": n,
                     "price_min": float(lo), "price_max": float(hi), "last_purchase": last.isoformat(), "source": source,
                     "evidence": evidence})
    rows.sort(key=lambda r: (-r["purchases"], -date.fromisoformat(r["last_purchase"]).toordinal(), r["entity"]))
    counts: dict[str, Any] = {"entities": len(tallies), "excluded": dict(excluded), "repeat": len(rows)}
    if zips is not None:
        counts["outside_zips"] = outside
    return rows, counts


def interleave(per_market: list[tuple[int, list[dict[str, Any]]]], limit: int) -> list[dict[str, Any]]:
    """Round by round, each market adds TIER_WEIGHT[tier] of its next rows (Tier 1 first), until `limit` rows or none are left."""
    out: list[dict[str, Any]] = []
    pos = [0] * len(per_market)
    order = sorted(range(len(per_market)), key=lambda i: (per_market[i][0], i))
    while len(out) < limit:
        added = False
        for i in order:
            tier, rows = per_market[i]
            take = rows[pos[i]:pos[i] + TIER_WEIGHT.get(tier, 1)]
            pos[i] += len(take)
            for r in take:
                if len(out) < limit:
                    out.append(r)
                    added = True
        if not added:
            break
    return out


# ======================================================================================================================================
# discovery
# ======================================================================================================================================
def _cache_key(source: str, window: Window, today: date, extra: str = "") -> str:
    days = (today - window.since).days
    return f"{source}|v{CACHE_VERSION}|{days}|{window.lo:.0f}-{window.hi:.0f}{('|' + extra) if extra else ''}"


def _cached_or(source: str, key: str, fetch: Callable[[], list[Purchase]], *, dry: bool, refresh: bool, now: datetime,
               via: str) -> tuple[list[Purchase], str]:
    if not refresh:
        hit = cache_get(key, now)
        if isinstance(hit, dict) and isinstance(hit.get("purchases"), list):
            return _unpack(hit["purchases"]), "cache"
    got = fetch()
    if not dry:
        cache_put(key, {"source": source, "purchases": _pack(got)}, now)
    return got, via


def _local_key(path: Path) -> str:
    st = path.stat()
    return f"{st.st_mtime_ns}:{st.st_size}"


def collect(market: Market, window: Window, *, dry: bool, refresh: bool, now: datetime) -> tuple[dict[str, Tally], str, str | None]:
    """(tallies, via, note) for one market's source. Raises Skip (a planned skip) or pde.SourceError (the source failed)."""
    src, today = market.source, now.date()
    if src == SRC_SDF:
        got, via = _cached_or(src, _cache_key(src, window, today), lambda: _collect_sdf(window, dry=dry, now=now), dry=dry, refresh=refresh,
                              now=now, via="file")
        return tally(got, window), via, None
    if src in (SRC_HAMILTON, SRC_FRANKLIN):
        layer = HAMILTON if src == SRC_HAMILTON else FRANKLIN

        def grouped() -> list[Purchase]:
            if dry:
                raise Skip("dry_no_cache")
            return _collect_grouped(layer, window)
        got, via = _cached_or(src, _cache_key(src, window, today), grouped, dry=dry, refresh=refresh, now=now, via="live")
        return tally(got, window), via, None
    if src == SRC_SUMMIT:
        got, via = _cached_or(src, _cache_key(src, window, today), lambda: _collect_summit(window, dry=dry), dry=dry, refresh=refresh,
                              now=now, via="live")
        return tally(got, window), via, None
    if src == SRC_DETROIT:
        note = None
        try:
            def live() -> list[Purchase]:
                if dry:
                    raise Skip("dry_no_cache")
                return detroit_live(window)
            got, via = _cached_or(src, _cache_key(src, window, today), live, dry=dry, refresh=refresh, now=now, via="live")
            return tally(got, window), via, None
        except (Skip, pde.SourceError) as exc:
            note = exc.code
        except Exception as exc:                                   # noqa: BLE001 - a broken live path still leaves the local CSV
            note = f"error:{type(exc).__name__}"
        try:
            return detroit_csv(window, now), "csv", note
        except Skip as s:
            raise Skip(f"{note}:{s.code}") from None
    if src == SRC_MILWAUKEE:
        path = _fresh_local(data_dir() / "milwaukee" / "cache" / "mprop.csv", now)
        got, via = _cached_or(src, _cache_key(src, window, today, _local_key(path)), lambda: milwaukee_purchases(path, window), dry=dry,
                              refresh=refresh, now=now, via="file")
        return tally(got, window), via, None
    if src == SRC_CLEVELAND:
        path = _fresh_local(data_dir() / "cleveland" / "bulk" / "property_insights.csv", now)
        got, via = _cached_or(src, _cache_key(src, window, today, _local_key(path)), lambda: cleveland_purchases(path, window), dry=dry,
                              refresh=refresh, now=now, via="file")
        return tally(got, window), via, None
    raise Skip("no_allowed_source")


def market_keys(markets: Iterable[str] | str | None) -> list[str]:
    """Market keys in the order asked (lower case, no duplicates); None = every market here, Tier 1 first."""
    if markets is None:
        return [m.key for m in sorted(MARKETS.values(), key=lambda m: m.tier)]
    items = [markets] if isinstance(markets, str) else list(markets)
    keys = [re.sub(r"[^a-z0-9]+", "_", str(m).strip().lower()).strip("_") for m in items]
    return list(dict.fromkeys(k for k in keys if k))


def active_search_markets(*, deals_only=False):
    """Resolve active acquisition and disposition metros from their recorded city, state and ZIPs."""
    from engine import deal_ledger, priority_directives
    targets = {}
    directives = [] if deals_only else priority_directives.read_file()[0]
    rows = [r for r in directives if r.get("active", True) and not priority_directives._closed(r)]
    rows += [d for d in deal_ledger.doc()["deals"].values() if d.get("stage") not in ("DEAD", "ASSIGNED_CLOSED")]
    for row in rows:
        city, state = priority_directives.market_parts(row.get("market"))
        city = str(row.get("city") or city).strip()
        state = str(row.get("state") or state).strip().upper()
        if not city or not re.fullmatch(r"[A-Z]{2}", state):
            continue
        slug = market_keys([city])[0]
        key = (slug, state)
        target = targets.setdefault(key, {"city":city, "state":state, "zips":[]})
        target["zips"] = sorted(set(target["zips"]) | set(priority_directives.entry_zips(row)))
    return targets


def search_targets():
    from engine import free_lead_sourcing
    targets = {("san_antonio","TX"): {"city":"San Antonio", "state":"TX", "zips":["78210"]}}
    for key, spec in free_lead_sourcing.policy()["markets"].items():
        city = spec.get("city") or str(spec.get("label") or key).split(",")[0].replace("_"," ").strip()
        targets[(key, spec["state"])] = {"city":city, "state":spec["state"], "zips":spec.get("zips") or []}
    targets.update(active_search_markets())
    return targets


def search_market_keys(markets, targets):
    # argparse accepts --markets san antonio detroit as well as quoted city names.
    if markets is None:
        keys = market_keys(None)
        counts = Counter(slug for slug, _ in targets)
        for slug, state in targets:
            key = f"{slug}_{state.lower()}" if counts[slug] > 1 else slug
            if key not in keys:
                keys.append(key)
        return keys
    parts = list(markets) if not isinstance(markets, str) else [markets]
    aliases = {key for key,_ in targets} | {f"{key}_{st.lower()}" for key,st in targets} | set(MARKETS)
    keys = []
    while parts:
        for size in range(min(6, len(parts)), 0, -1):
            candidate = market_keys([" ".join(parts[:size])])
            if candidate and (candidate[0] in aliases or size == 1):
                keys.append(candidate[0])
                break
        del parts[:size]
    return list(dict.fromkeys(keys))


def web_candidates(target, wanted, now, limit):
    from engine import dispo_research
    requested = sorted(wanted) if wanted is not None else target["zips"]
    context = {**target, "zips": requested}
    rows, _, _ = dispo_research.search("buyers", context, now, limit=min(8, limit))
    return [{"entity":r["company"] or r["name"], "market":target["city"], "state":target["state"],
             "zips":[r["zip"]] if r["zip"] else [], "source":"public_business_search",
             "role":r["role"], "evidence":r["source_url"]}
            for r in rows if r["state"].upper() == target["state"] and r["city"].casefold() == target["city"].casefold()
            and r["source_url"] and (wanted is None or r["zip"] in wanted)]


def priority_names(now: datetime) -> set[str]:
    """v7.0d: lower-case cities of the metros with a live deal and fewer than 10 contactable buyers (engine.buyer_targets); empty when
    that can't be read."""
    try:
        from engine import buyer_targets
        return buyer_targets.priority_metro_names(now)
    except Exception:                                              # noqa: BLE001
        return set()


def discover_repeat_buyers(markets: list[str] | None = None, *, since_days: int = 365, min_purchases: int = 2, limit: int = 200,
                           dry: bool = False, now: datetime | None = None, refresh: bool = False,
                           zips: Iterable[str] | str | None = None, web_fallback: bool = False) -> list[dict[str, Any]]:
    """Repeat company buyers per market (see the module docstring). Never raises for a source problem: last_report() names each skip.
    `zips` is the ZIP FILTER (module docstring): None = none; a market whose source records no property ZIP is then skipped unasked."""
    stamp = _aware(now)
    window = window_for(stamp.date(), since_days)
    wanted = zip_filter(zips)
    with pde._LOCK:
        for s in SOURCES:
            pde._STOPPED.pop(s, None)                              # a stop belongs to one discovery run, not to the process
    report: dict[str, Any] = {"since": window.since.isoformat(), "dry": bool(dry), "sources": [], "rows": 0}
    if wanted is not None:
        report["zips"] = sorted(wanted)
    per_market: list[tuple[int, list[dict[str, Any]]]] = []
    targets = search_targets() if web_fallback else {}
    prio = priority_names(stamp) if web_fallback else set()

    def web_search(entry: dict[str, Any], key: str, target: dict[str, Any], market: Market | None) -> None:
        entry.update(source="public_business_search", market=key, reason="dry_run" if dry else None)
        if dry or limit <= 0:
            return
        hot = str(target.get("city") or "").strip().lower() in prio
        try:
            # v7.0d: a metro with a live deal and fewer than 10 buyers is searched even when today's [ROUTINE-BUYERS] file arrived
            from engine import routine_coverage
            with (routine_coverage.exempt("buyer") if hot else contextlib.nullcontext()):
                rows = web_candidates(target, wanted, stamp, limit)
        except Exception as exc:
            entry.update(status="error", reason=getattr(exc,"kind",type(exc).__name__))
        else:
            entry.update(status="ok", via="city_state_search", entities=len(rows), priority=bool(hot))
            per_market.append((market.tier if market else 2, rows))

    for key in (search_market_keys(markets, targets) if web_fallback else market_keys(markets)):
        market = MARKETS.get(key)
        entry: dict[str, Any] = {"market": key, "source": market.source if market else None, "status": "skipped", "reason": None,
                                 "via": None, "entities": 0, "repeat": 0, "excluded": {}, "returned": 0}
        report["sources"].append(entry)
        matches = [t for (slug, st), t in targets.items() if key in (slug, f"{slug}_{st.lower()}")]
        if web_fallback and len(matches) == 1 and (not market or not market.source or wanted and market.source in ZIPLESS_SOURCES):
            web_search(entry, key, matches[0], market)
            continue
        if market is None:
            entry["reason"] = "ambiguous_market" if len(matches)>1 else "unknown_market"
            continue
        if market.source is None:
            entry["reason"] = "no_allowed_source"
            continue
        if wanted is not None and market.source in ZIPLESS_SOURCES:
            entry["reason"] = NO_ZIPS                              # never guessed: its companies come from a market-wide discovery
            continue
        try:
            with pde._scope(SOURCE_SECONDS.get(market.source, 300.0)):
                tallies, via, note = collect(market, window, dry=dry, refresh=refresh, now=stamp)
        except Skip as s:
            entry["reason"] = s.code
            continue
        except (pde.SourceError, Exception) as exc:                # noqa: BLE001 - one source failing never stops the others
            entry.update(status="error", reason=exc.code if isinstance(exc, pde.SourceError) else f"error:{type(exc).__name__}")
            if web_fallback and len(matches) == 1 and market.label.strip().lower() in prio:
                fb = {"market": key, "source": None, "status": "skipped", "reason": None, "via": None, "entities": 0, "repeat": 0,
                      "excluded": {}, "returned": 0, "after": "source_error"}
                report["sources"].append(fb)
                web_search(fb, key, matches[0], market)
            continue
        rows, counts = finish(tallies, market, market.source, min_purchases=min_purchases, zips=wanted)
        entry.update(status="ok", reason=note, via=via, **counts)
        per_market.append((market.tier, rows))
        if not rows and web_fallback and len(matches) == 1 and market.label.strip().lower() in prio:
            # v7.0d: the deed source answered but named no company for a metro with a live deal and too few buyers (Akron: 0)
            fb: dict[str, Any] = {"market": key, "source": None, "status": "skipped", "reason": None, "via": None, "entities": 0,
                                  "repeat": 0, "excluded": {}, "returned": 0, "after": "empty_source"}
            report["sources"].append(fb)
            web_search(fb, key, matches[0], market)
    out = interleave(per_market, max(0, int(limit)))
    returned = Counter(r["market"] for r in out)
    for entry in report["sources"]:
        entry["returned"] = sum(market_keys([r["market"]])[0] == entry["market"].removesuffix("_"+r["state"].lower()) for r in out) if entry["source"]=="public_business_search" else returned.get(entry["market"], 0)
    report["rows"] = len(out)
    LAST_REPORT.clear()
    LAST_REPORT.update(report)
    return out


def last_report() -> dict[str, Any]:
    """The last discovery's per-market status, reason codes and counts (no names)."""
    return copy.deepcopy(LAST_REPORT)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Repeat company buyers from free public sales records (reads only; sends nothing).")
    ap.add_argument("--markets", default="", help="comma-separated market keys (default: all)")
    ap.add_argument("--zips", default="", help="comma-separated 5-digit ZIPs: only companies with a recorded purchase there (default: no filter)")
    ap.add_argument("--days", type=int, default=365)
    ap.add_argument("--min", type=int, default=2, dest="min_purchases")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--dry", action="store_true", help="no request and no write: the cache and local files only")
    ap.add_argument("--refresh", action="store_true", help="ignore the 30-day cache")
    ap.add_argument("--rows", action="store_true", help="also print the rows (company names and public record ids)")
    ap.add_argument("--now", default="", help="the date (or ISO date-time, Eastern when it has no zone) the run is as of; default: now")
    args = ap.parse_args(argv)
    try:
        stamp = _aware(datetime.fromisoformat(args.now.strip())) if args.now.strip() else None
    except ValueError:
        ap.error("--now must be an ISO date or date-time, e.g. 2026-12-03 or 2026-12-03T10:00")
    markets = [m for m in args.markets.split(",") if m.strip()] or None
    zips = [z for z in args.zips.split(",") if z.strip()] or None
    if zips is not None and any(not zip_filter([z]) for z in zips):
        ap.error("--zips takes 5-digit ZIP codes, e.g. 43206,43205")
    rows = discover_repeat_buyers(markets, since_days=args.days, min_purchases=args.min_purchases, limit=args.limit, dry=args.dry,
                                  refresh=args.refresh, now=stamp, zips=zips)
    print(json.dumps(last_report(), indent=1))
    if args.rows:
        print(json.dumps(rows, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
