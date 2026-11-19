#!/usr/bin/env python3
"""Export active residential pre-auction leads from NJ CivilView SalesWeb to one CSV.

    python scripts/harvest_nj_civilview.py --counties 8,73 --out data/overnight_drops/nj_civilview_leads.csv
    python scripts/harvest_nj_civilview.py --all-nj --dry-run
    python scripts/harvest_nj_civilview.py --counties 8 --fixture-dir tests/fixtures/civilview/harvest   # offline

Source: https://salesweb.civilview.com/Sales/SalesSearch?countyId=N (the sheriffs' public foreclosure-sale lists).
What it does:
  * one list page per county, then one detail page per row that survived the list-level filters;
  * keeps sales that are still live: Scheduled, Adjourned WITH a new (future) sale date, or an open-list row whose
    status the county does not print; drops cancelled / sold / redeemed / bankrupt-stayed / adjourned with no date /
    sale date already past, and any property the notice itself calls commercial, vacant land or otherwise
    non-residential;
  * writes sheriff #, sale date, address, plaintiff, upset / payoff / prior liens, docket and attorney, sorted by
    sale date. It NEVER writes a defendant (or any person) name: only `defendant_present` true / false. A plaintiff or
    attorney whose name has no strong institution word (bank, mortgage, association, LLC, INC, N.A., trust company ...;
    "TRUSTEE" counts only after an institution) is written as "[individual]" (Daniel's Law / privacy);
  * skips addresses on the internal stop list (mail_suppressions) when a database is reachable; runs fine without one.

Politeness (core/http.PoliteSession): at most one request per second to salesweb.civilview.com, an on-disk cache,
retries only for 429 / 5xx, robots.txt read first (404 = no restrictions) and obeyed, and a generic User-Agent unless
--contact is given (nothing personal is sent). The first 401 / 403 / 451 / robots disallow / persistent 429 stops the
run, is recorded in ONE status file per host (data/overnight_drops/salesweb.civilview.com.status.json, also on --dry-run,
whatever --out is) and pauses live runs for --cooldown-hours (delete that file to lift it). It is never retried, never
worked around, and the exit code stays 0 with a clear message. robots.txt Crawl-delay is honored (the slower of it and one
request a second; more than 30 s counts as a refusal). With no network the run says so and leaves an earlier CSV alone.
The stop-list database is a COPY (the Mac's is stale after the cloud handoff): the run note prints its age and warns when it
is older than 2 days.

The CivilView county ids below were read from the SalesWeb landing page on 2026-11-18. Seventeen NJ counties publish
there; Mercer, Somerset, Sussex and Warren do not (their sales are a manual check).
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import re
import sqlite3
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol
from urllib import robotparser

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bs4 import BeautifulSoup  # noqa: E402

from agents.scrapers.sheriff_sale_agent import (  # noqa: E402
    BASE, SaleListing, parse_detail_page, parse_list_page, parse_money,
)
from core.config import CACHE_DIR  # noqa: E402
from core.dates import parse_us_date  # noqa: E402
from core.http import FetchError, PoliteSession  # noqa: E402
from core.text import SUFFIX_WORDS, clean, parse_one_line_address  # noqa: E402

log = logging.getLogger("harvest_nj_civilview")

HOST = "salesweb.civilview.com"
COUNTY_IDS_VERIFIED_ON = "2026-11-18"   # read from https://salesweb.civilview.com/ (one GET) on this date

# NJ counties that publish on CivilView, as the landing page lists them ("<Name> County, NJ" -> countyId).
# Landing-page decoys that are NOT NJ: "Sussex, DE" (id 12), "XYZ County" (id 13), "Kent County, DE" (4).
CIVILVIEW_NJ_COUNTIES: dict[str, int] = {
    "Atlantic": 25, "Bergen": 7, "Burlington": 3, "Camden": 1, "Cape May": 52, "Cumberland": 6, "Essex": 2,
    "Gloucester": 19, "Hudson": 10, "Hunterdon": 32, "Middlesex": 73, "Monmouth": 8, "Morris": 9, "Ocean": 85,
    "Passaic": 17, "Salem": 20, "Union": 15,
}
# The other four NJ counties have no CivilView list (checked on the landing page 2026-11-18). Mercer and Somerset
# are documented in agents.scrapers.sheriff_sale_agent.NOT_ON_CIVILVIEW; Sussex and Warren were only absent from the
# landing page (nothing else about their sheriffs was investigated).
NJ_COUNTIES_NOT_ON_CIVILVIEW: dict[str, str] = {
    "Mercer": "sheriff sales are not on CivilView; mercercounty.org refuses automated access (manual check)",
    "Somerset": "not on CivilView's NJ county list (manual check)",
    "Sussex": "not on the CivilView landing page as of 2026-11-18 (not otherwise investigated)",
    "Warren": "not on the CivilView landing page as of 2026-11-18 (not otherwise investigated)",
}
NJ_COUNTY_NAMES: tuple[str, ...] = tuple(sorted({*CIVILVIEW_NJ_COUNTIES, *NJ_COUNTIES_NOT_ON_CIVILVIEW}))
DEFAULT_COUNTY_IDS = (8, 73)   # Monmouth, Middlesex (the operator's first two)

COLUMNS = ("county", "county_id", "sheriff_number", "sale_date", "status", "address", "city", "zip", "plaintiff",
           "defendant_present", "docket", "upset_amount", "payoff_estimate", "prior_liens", "attorney", "source_url",
           "scraped_at")
DEFAULT_OUT = ROOT / "data" / "overnight_drops" / "nj_civilview_leads.csv"
# The pause after a refusal belongs to the HOST, not to one output file: a run with another --out, or a dry run, must see it
# too. One fixed status file per host (git-ignored with the rest of data/); --status-file points tests and demos elsewhere.
STATUS_PATH = ROOT / "data" / "overnight_drops" / "salesweb.civilview.com.status.json"
MAX_CRAWL_DELAY = 30.0     # seconds: a longer robots.txt Crawl-delay than this is treated as a refusal (the run would take hours)
STATUS_CATEGORIES = ("scheduled", "adjourned", "open", "adjourned_undated", "stayed", "cancelled", "sold",
                     "redeemed", "past", "unknown")
DEFAULT_STATUS_KEEP = ("scheduled", "adjourned", "open")
USER_AGENT_BASE = "NJWholesaleResearch/0.1 (public-records research"
ROBOTS_TOKEN = "NJWholesaleResearch"
REFUSAL_STATUSES = {401, 403, 451}


# -- errors ---------------------------------------------------------------------------------------------------------
class Refused(RuntimeError):
    """The site (or its robots.txt) said no. The run stops here and says so."""


class NetworkUnavailable(RuntimeError):
    """No answer at all (DNS, offline, timeouts)."""


# -- status and property classification (pure) ---------------------------------------------------------------------
_SOLD = re.compile(r"PURCHASED|\bSOLD\b|BIDDER PAID|\bDEED\b|SALE COMPLETED", re.I)
_REDEEMED = re.compile(r"REDEEM", re.I)
_CANCELLED = re.compile(r"CANCEL|WITHDRAW|VACATED|DISMISSED BY PLAINTIFF|SATISFIED|PAID IN FULL|REINSTATED|SETTLED|"
                        r"DISCONTINU", re.I)
_BANKRUPT_LIFTED = re.compile(r"BANKRUPT\w*\s+(?:DISMISSED|LIFTED|DISCHARGED)", re.I)
_STAYED = re.compile(r"BANKRUPT|\bSTAY", re.I)
_ADJOURNED = re.compile(r"ADJOURN|\bADJ\b|POSTPONE|CONTINUED|\bHOLD\b", re.I)
_SCHEDULED = re.compile(r"SCHEDULED|\bACTIVE\b|\bOPEN\b|\bLISTED\b|FORECLOSURE SALE", re.I)


def classify_status(status: str | None, sale_date: date | None, today: date) -> str:
    """Map a CivilView status string to one of STATUS_CATEGORIES.

    Real values seen 2026-11-18: Monmouth "Scheduled", "Adjournment Defendant / Plaintiff", "Court Ordered Plaintiff
    Adjournment", "Bankrupt"; Middlesex "Scheduled - Foreclosure", "Adjourned - Defendant / Plaintiff / Court",
    "Purchased - 3rd Party", "Cancelled", "Redeemed", "Bidder Paid", "Bankruptcy", "Bankruptcy Dismissed".
    An adjourned sale's list date is the NEW sale date, so adjourned + future date is still a live sale.
    """
    text = clean(status).upper()
    if not text:
        cat = "open"                  # counties without a Status column list open sales only
    elif _REDEEMED.search(text):
        return "redeemed"
    elif _SOLD.search(text):
        return "sold"
    elif _CANCELLED.search(text):
        return "cancelled"
    elif _BANKRUPT_LIFTED.search(text):
        cat = "scheduled"
    elif _STAYED.search(text):
        return "stayed"
    elif _ADJOURNED.search(text):
        if sale_date is None:
            return "adjourned_undated"
        cat = "adjourned"
    elif _SCHEDULED.search(text):
        cat = "scheduled"
    else:
        return "unknown"
    if sale_date is not None and sale_date < today:
        return "past"                 # a "live" status on a sale that already happened is a stale row
    return cat


_STATUS_HEADER = re.compile(r"Current\s+Status\s*:\s*(?P<s>[^)<]+?)\s*(?:-\s*(?P<d>\d{1,2}/\d{1,2}/\d{2,4}))?\s*\)",
                            re.I)


def detail_current_status(html: str) -> tuple[str | None, date | None]:
    """The sale's current status from a detail page.

    Camden / Middlesex print "(Current Status: X - date)" and list the history oldest first; Monmouth prints no
    header and lists the history newest first, so without the header the row with the latest date wins (ties: the
    last row when the list ascends, the first when it descends).
    """
    m = _STATUS_HEADER.search(html or "")
    if m:
        return clean(m.group("s")), parse_us_date(m.group("d") or "")
    soup = BeautifulSoup(html or "", "html.parser")
    rows: list[tuple[str, date | None]] = []
    for table in soup.find_all("table"):
        trs = table.find_all("tr")
        if not trs or "status" not in clean(trs[0].get_text(" ")).lower():
            continue
        for tr in trs[1:]:
            cells = [clean(c.get_text(" ")) for c in tr.find_all(["td", "th"])]
            if len(cells) >= 2 and cells[0]:
                rows.append((cells[0], parse_us_date(cells[1])))
    if not rows:
        return None, None
    dated = [(i, d) for i, (_, d) in enumerate(rows) if d]
    if not dated:
        return rows[-1][0], None
    ascending = dated[0][1] <= dated[-1][1]
    top = max(d for _, d in dated)
    tied = [i for i, d in dated if d == top]
    i = tied[-1] if ascending else tied[0]
    return rows[i][0], rows[i][1]


_NON_RES = re.compile(
    r"\b(?:COMMERCIAL|INDUSTRIAL|WAREHOUSE|OFFICE\s+(?:BUILDING|SPACE|CONDO\w*|UNIT)|RETAIL|STORE\s?FRONT|"
    r"MIXED[\s-]?USE|GAS\s+STATION|SHOPPING\s+(?:CENTER|PLAZA|MALL)|SELF[\s-]?STORAGE|"
    r"PARKING\s+(?:LOT|SPACE|GARAGE)|CELL\s+TOWER|BILLBOARD|FARM\s?LAND|AGRICULTURAL|"
    r"VACANT\s+(?:LAND|LOT|PARCEL)|UNIMPROVED|LAND\s+ONLY|NO\s+STREET\s+ADDRESS|NURSING\s+HOME|RESTAURANT)\b", re.I)
# party lines of a notice ("DEFENDANT(S): ACME FARM LLC") must not decide what the property is
# Middlesex sales are held at "The Heldrich Hotel": the venue clause of the notice says nothing about the property
_VENUE_CLAUSE = re.compile(r"(?is)\bprevailing\s+time\s+at\b.{0,250}?\bto\s+wit\b")
_PARTY_LINE = re.compile(r"(?im)^\s*(?:PLAINTIFFS?|DEFENDANTS?(?:\(S\))?|ATTORNEYS?)\s*[-–:].*$")
_NO_STREET = re.compile(r"^\s*(?:LOTS?\b|BLOCK\b|N/?A\b|NONE\b|UNKNOWN\b|TBD\b|NO\s+(?:STREET\s+)?ADDRESS\b|VACANT\b)", re.I)


# The property's own address is not evidence of how it is used: "PREMISES COMMONLY KNOWN AS: 17 COMMERCIAL AVENUE FREEHOLD,
# NJ 07728" and "situate, lying and being in COMMERCIAL TOWNSHIP, County of Cumberland" describe a house on Commercial Avenue
# or in Commercial Township, so the test runs after those strings are taken out (2026-11-19 review).
_KNOWN_AS = re.compile(r"(?:PREMISES\s+)?COMMONLY\s+KNOWN\s+AS\s*:?", re.I)
_STATE_ZIP = re.compile(r"(?:,|\s)\s*(?:NJ|N\.J\.|NEW\s+JERSEY)\b\.?[\s,]*(?:\d{5}(?:-\d{4})?)?", re.I)
_MUNI_CLAUSE = re.compile(r"\b(?:being|situate|situated)\s+(?:and\s+being\s+)?in\s+(?:the\s+)?[A-Z][A-Z .'-]{1,60}?,\s*"
                          r"(?:in\s+the\s+)?County\s+of\b", re.I)
_STREET_TYPE_NAME = re.compile(
    r"\bCOMMERCIAL\s+(?:AVE(?:NUE)?|ST(?:REET)?|RD|ROAD|BLVD|BOULEVARD|DR(?:IVE)?|LN|LANE|CT|COURT|TER(?:RACE)?|HWY|HIGHWAY|"
    r"PKWY|PARKWAY|TOWNSHIP|TWP|BOROUGH)\b\.?", re.I)


def _strip_known_as(text: str) -> str:
    """Remove every "PREMISES COMMONLY KNOWN AS: <street, city, NJ zip>" block (to the state + ZIP, else to the end of the
    next line)."""
    out, pos = [], 0
    for m in _KNOWN_AS.finditer(text):
        if m.start() < pos:
            continue
        out.append(text[pos:m.start()])
        tail = text[m.end(): m.end() + 260]
        end = _STATE_ZIP.search(tail)
        if end:
            pos = m.end() + end.end()
        else:
            lines = tail.split("\n")
            first = lines[0] + ("\n" + lines[1] if not lines[0].strip() and len(lines) > 1 else "")
            pos = m.end() + len(first)
    out.append(text[pos:])
    return " ".join(out)


def _forget(text: str, strings) -> str:
    for frag in sorted({clean(x) for x in strings if x and len(clean(x)) >= 4}, key=len, reverse=True):
        text = re.sub(r"\s+".join(re.escape(w) for w in frag.split()), " ", text, flags=re.I)
    return text


def non_residential_reason(address: str | None, *texts: str | None, ignore: tuple[str, ...] | list[str] = ()) -> str | None:
    """A reason when the listing itself says the property is commercial, vacant land or otherwise not a home. `ignore`
    holds the address / municipality strings of the property itself (street, street name, city), which are taken out of
    the text first together with the "PREMISES COMMONLY KNOWN AS" block."""
    if address and _NO_STREET.match(address):
        return "no street address (lot / block only)"
    body = _VENUE_CLAUSE.sub(" ", _PARTY_LINE.sub(" ", "\n".join(t for t in texts if t)))
    body = _MUNI_CLAUSE.sub(" ", _strip_known_as(body))
    body = _STREET_TYPE_NAME.sub(" ", _forget(body, ignore))
    m = _NON_RES.search(body)
    return f"listing says '{clean(m.group(0)).lower()}'" if m else None


# A party is printed only when its name carries a STRONG institution word. Weak words that private individuals' names,
# family trusts and estates also carry (TRUST, TRUSTEE, CO, TOWN, CITY, STATE, GROUP, ESTATE, TITLE, ...) do not count.
_ENTITY = re.compile(
    r"\bLLC\b|\bL\.L\.C\b|\bLLP\b|\bL\.?P\b\.?|\b(?:INC|INCORPORATED|CORP|CORPORATION|LTD|LIMITED)\b|"
    r"\b(?:BANK|BANKS|BANCORP|MORTGAGE|MORTGAGES|MTG|ASSOCIATION|ASSOCIATES|ASSN|ASSOC|SERVICING|SERVICER|FUNDING|LENDING|"
    r"LOANS?|FSB|FCU|SAVINGS|HOLDINGS|SECURITIES|CERTIFICATEHOLDERS?|CONDOMINIUMS?|HOMEOWNERS|HOUSING\s+AUTHORITY|"
    r"CREDIT\s+UNION|TRUST\s+COMPANY|FINANCIAL|FINANCE|CAPITAL|SECRETARY\s+OF|DEPARTMENT\s+OF)\b|"
    r"\b(?:TOWNSHIP|TOWN|BOROUGH|CITY|COUNTY|STATE|VILLAGE|UNITED\s+STATES)\s+OF\b|\bN\.?A\.?(?=\W|$)|,\s*P\.?[CA]\.?\s*$",
    re.I)
# "JANE DOE, TRUSTEE", "MICHAEL SMITH AS TRUSTEE OF THE ...": a person acting as trustee; the institution word must come
# BEFORE the "as trustee" for the party to read as an institution ("WILMINGTON SAVINGS FUND SOCIETY, FSB, AS TRUSTEE OF ...")
_TRUSTEE_MARK = re.compile(r"\bAS\s+(?:\w+\s+)?TRUSTEES?\b|,\s*TRUSTEES?\b|\bTRUSTEES?\s+(?:OF|FOR|U/?T/?A)\b", re.I)


def plaintiff_label(plaintiff: str | None) -> str:
    """The party when its name carries a strong institution word (bank, mortgage, association, LLC, INC, N.A., trust company,
    ...); "[individual]" otherwise. "TRUSTEE" counts only after "AS" with an institution word before it. Used for the
    plaintiff and the attorney column alike: a private person's name is never printed."""
    p = clean(plaintiff)
    if not p:
        return ""
    mark = _TRUSTEE_MARK.search(p)
    head = p[:mark.start()] if mark else p
    return p if _ENTITY.search(head) else "[individual]"


def defendant_fragments(*defendants: str | None) -> list[str]:
    """Name fragments of the defendant text, used only to scrub them out of other fields."""
    out: list[str] = []
    for text in defendants:
        for part in re.split(r"[;,]|\bET\.?\s*ALS?\.?\b|\bA/K/A\b|\bAND\b|&", clean(text), flags=re.I):
            part = clean(part).strip(" .")
            if len(part) >= 6 and not _ENTITY.fullmatch(part):
                out.append(part)
    return sorted(set(out), key=len, reverse=True)


_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# phone shapes with separators ("201-555-0100", "(201) 555-0100", "1 201.555.0100"); a bare run of digits is left alone
# so a docket or sheriff number can never be mistaken for a phone
_PHONE = re.compile(r"(?<![\w-])(?:\+?1[\s.-])?(?:\(\d{3}\)\s*|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?![\w-])")


def scrub(text: str, fragments: list[str], *, address_field: bool = False) -> str:
    """Defendant name fragments become "[redacted]" (whole words only); e-mail addresses and separated phone numbers are
    removed. In an address field (street, city) a one-word fragment that is itself a word of the address is kept: a street
    named after a surname ("100 WILLIAMS STREET" with a defendant "WILLIAMS, JOHN") is the property's public address."""
    for frag in fragments:
        pat = r"(?<!\w)" + re.escape(frag) + r"(?!\w)"
        if address_field and len(frag.split()) == 1 and re.search(pat, text, re.I):
            continue
        text = re.sub(pat, "[redacted]", text, flags=re.I)
    text = _EMAIL.sub("", text)
    text = _PHONE.sub("", text)
    return clean(text)


# -- address, money, liens ------------------------------------------------------------------------------------------
_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_STATE_TAIL = re.compile(r"^(?P<body>.*?)[\s,]+(?:NJ|N\.J\.|NEW JERSEY)\.?[\s,]*(?P<zip>\d{5})?(?:-\d{4})?\s*$", re.I)
_ALIAS = re.compile(r"\s+(?:A/K/A|AKA|F/K/A|FKA|MAILING\s+ADDRESS\s*:)\s+", re.I)
_UNIT_WORDS = {"UNIT", "APT", "APARTMENT", "STE", "SUITE", "FLOOR", "FL", "BLDG", "BUILDING", "LOT", "#"}
_SUFFIXES = {w.upper() for w in SUFFIX_WORDS} | {
    "WAY", "PATH", "TRAIL", "TRL", "LOOP", "RUN", "ROW", "WALK", "PIKE", "XING", "CROSSING", "CRESCENT", "CRES",
    "KNOLL", "MEWS", "OVAL", "CLOSE", "COMMONS", "PARK", "BRANCH", "RIDGE", "GREEN", "GROVE", "HOLLOW", "BEND", "COVE", "LANDING"}
# words that often end a street name but are only counted when nothing better ends the street
_WEAK_SUFFIXES = {"PARK", "BRANCH", "RIDGE", "GREEN", "GROVE", "HOLLOW", "BEND", "COVE", "LANDING", "HEIGHTS", "HTS"}


def _split_street_city(body: str) -> tuple[str, str]:
    """"88 ORCHARD WAY UNIT 4B LONG BRANCH" -> ("88 ORCHARD WAY UNIT 4B", "LONG BRANCH"). The county lists print
    street and city with no separator, so the street is cut after a street-type word whose remainder looks like a
    city (non-empty, not just more street-type words); "5 PARK AVENUE EDISON" picks AVENUE, "12 MAIN STREET PARK
    RIDGE" picks STREET."""
    if "," in body:
        street, _, city = body.rpartition(",")
        return clean(street), clean(city)
    toks = body.split()
    valid: list[tuple[int, int]] = []          # (index where the street ends, index where the city starts)
    for i, t in enumerate(toks):
        if i == 0 or t.upper().strip(".,") not in _SUFFIXES:
            continue
        end = i + 1
        if end < len(toks) and toks[end].upper().strip(".,") in _UNIT_WORDS:
            end += 2 if toks[end] != "#" else 1
        elif end < len(toks) and toks[end].startswith("#"):
            end += 1
        rest = toks[end:]
        if not rest or all(w.upper().strip(".,") in _SUFFIXES - _WEAK_SUFFIXES for w in rest):
            continue
        valid.append((i, end))
    if not valid:
        return clean(body), ""                  # "100 ROUTE 35 NORTH MIDDLETOWN": no street type, leave the city blank
    def weak(i: int) -> bool:
        return toks[i].upper().strip(".,") in _WEAK_SUFFIXES
    strong = [(i, e) for i, e in valid if not weak(i) and toks[e].upper().strip(".,") not in _SUFFIXES]
    firm = [(i, e) for i, e in valid if not weak(i)]
    i, end = (strong or firm or valid[-1:])[0]
    return " ".join(toks[:end]), " ".join(toks[end:])


def split_address(raw: str | None) -> tuple[str, str, str]:
    """(street, city, zip) from a list cell ("12 MAIN ST EDISON NJ 08817") or a detail field (street, newline, city)."""
    text = (raw or "").replace("\xa0", " ").strip()
    if not text:
        return "", "", ""
    lines = [clean(x) for x in re.split(r"[\r\n]+", text) if clean(x)]
    if len(lines) >= 2:
        m = re.match(r"^(?P<city>.+?)\s*,?\s+(?P<st>[A-Za-z]{2})\.?\s*(?P<zip>\d{5})?(?:-\d{4})?$", " ".join(lines[1:]))
        if m:
            return lines[0], clean(m.group("city")).strip(" ,"), m.group("zip") or ""
    flat = clean(text)
    m = _STATE_TAIL.match(flat)
    if not m:
        z = _ZIP.findall(flat)
        return flat, "", z[-1] if z else ""
    body, zip_ = clean(m.group("body")), m.group("zip") or ""
    alias = _ALIAS.search(body)
    if alias:                                   # "3723 VICTORIA ROAD AKA 37-23 VICTORIA ROAD FAIR LAWN"
        street = clean(body[:alias.start()])
        _, city = _split_street_city(clean(body[alias.end():]))
        return street, city, zip_
    street, city = _split_street_city(body)
    return street, city, zip_


_PRIOR_LIEN_SEGMENT = re.compile(r"PRIOR\s+LIEN\(?S?\)?\s*:(?P<seg>.{0,500}?)(?:\*|\n\n|$)", re.I | re.S)
_APPROX_AMOUNT = re.compile(r"(?:APPROX\.?|APPROXIMATE)\s+AMOUNT\s+OF\s+\$\s*(?P<amt>\d{1,3}(?:,\d{3})*(?:\.\d{2})?)",
                            re.I)
_DOCKET = re.compile(r"DOCKET\s+(?:NO\.?|NUMBER|#)\s*:?\s*(?P<d>[A-Z]{0,3}[-\s]?\d[\d-]{4,})", re.I)


def prior_liens_from_notice(text: str) -> float | None:
    """Sum of "approx. amount of $X" figures inside a Monmouth-style "Prior lien(s): ..." sentence (the base parser
    only knows the Bergen-style "subject to approximately $X ... taxes"). "6% penalty for balances over $10,000" and
    other bare dollar figures are not liens and are ignored."""
    m = _PRIOR_LIEN_SEGMENT.search(text or "")
    if not m:
        return None
    amounts = [parse_money(a.group("amt")) for a in _APPROX_AMOUNT.finditer(m.group("seg"))]
    amounts = [a for a in amounts if a]
    return round(sum(amounts), 2) if amounts else None


@dataclass
class Detail:
    status: str | None = None
    status_date: date | None = None
    docket: str = ""
    upset_amount: float | None = None
    payoff_estimate: float | None = None
    prior_liens: float | None = None
    attorney: str = ""
    address_raw: str = ""
    defendant_text: str = ""
    non_residential: str | None = None
    found: bool = False


def _address_strings(*raw_addresses: str | None) -> list[str]:
    """The property's own address strings (street, street name without its house number, city, the whole line): what the
    non-residential test must not read as a description of the property's use."""
    out: list[str] = []
    for raw in raw_addresses:
        if not raw:
            continue
        street, city, _ = split_address(raw)
        flat = clean(re.sub(r"[\r\n]+", " ", raw))
        name = re.sub(r"^\s*[\d-]+[A-Z]?\s+", "", street)
        name = re.sub(r"\s+(?:UNIT|APT|APARTMENT|STE|SUITE|FLOOR|FL|BLDG|BUILDING|LOT|#)\s*[\w-]*$", "", name, flags=re.I)
        out += [flat, street, name, city]
    return [x for x in out if x]


def parse_detail(html: str, listing_address: str | None = None) -> Detail:
    """Detail page -> the fields the CSV needs (defendant kept only as text for scrubbing and the true / false flag)."""
    parsed = parse_detail_page(html or "")
    if not parsed:
        return Detail()
    fields = parsed["fields"]
    description = fields.get("description", "")
    note = fields.get("property note", "")
    docket = clean(parsed.get("court_case") or "")
    if not docket:
        m = _DOCKET.search(description)
        docket = clean(m.group("d")) if m else ""
    status, status_date = detail_current_status(html)
    address_raw = fields.get("address") or fields.get("property address") or ""
    liens = parsed.get("prior_liens") or prior_liens_from_notice("\n".join([description, note]))
    return Detail(
        status=status, status_date=status_date, docket=docket,
        upset_amount=parsed.get("stated_upset") or parsed.get("upset_amount"),
        payoff_estimate=parsed.get("payoff_estimate"), prior_liens=liens,
        attorney=clean(parsed.get("attorney") or ""), address_raw=address_raw,
        defendant_text=clean(fields.get("defendant") or ""),
        non_residential=non_residential_reason(clean(address_raw.replace("\n", " ")), description, note,
                                               fields.get("parcel #"),
                                               ignore=_address_strings(address_raw, listing_address)),
        found=True)


# -- landing page: county discovery --------------------------------------------------------------------------------
_COUNTY_LINK = re.compile(r"countyId=(\d+)", re.I)


def parse_landing_nj_counties(html: str) -> dict[str, int]:
    """{"Middlesex": 73, ...} for every "<Name> County, NJ" link on the SalesWeb landing page."""
    soup = BeautifulSoup(html or "", "html.parser")
    out: dict[str, int] = {}
    for a in soup.find_all("a", href=_COUNTY_LINK):
        label = clean(a.get_text(" "))
        m = re.match(r"^(?P<name>.+?)\s+County,\s*NJ$", label, re.I)
        if m:
            out[m.group("name").strip()] = int(_COUNTY_LINK.search(a["href"]).group(1))
    return out


# -- fetchers (live and offline) -----------------------------------------------------------------------------------
class Fetcher(Protocol):
    requests_made: int

    def landing_page(self) -> str | None: ...
    def list_page(self, county: str, county_id: int, fresh: bool = False) -> str | None: ...
    def detail_page(self, county: str, listing: SaleListing) -> str | None: ...


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)


class FixtureFetcher:
    """Offline mode: saved CivilView HTML in a directory (landing.html, list_<county>.html or list_<id>.html,
    detail_<PropertyId>.html or detail_<sheriff #>.html). Never touches the network."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.requests_made = 0

    def _read(self, *names: str) -> str | None:
        for n in names:
            p = self.dir / n
            if p.exists():
                return p.read_text(encoding="utf-8", errors="replace")
        return None

    def landing_page(self) -> str | None:
        return self._read("landing.html")

    def list_page(self, county: str, county_id: int, fresh: bool = False) -> str | None:
        return self._read(f"list_{_safe(county.lower().replace(' ', '_'))}.html", f"list_{county_id}.html")

    def detail_page(self, county: str, listing: SaleListing) -> str | None:
        names = []
        if listing.property_id:
            names.append(f"detail_{_safe(listing.property_id)}.html")
        names.append(f"detail_{_safe(listing.sheriff_number)}.html")
        return self._read(*names)


class LiveFetcher:
    """salesweb.civilview.com through the project's polite client; robots.txt first; stops at the first refusal."""

    def __init__(self, *, contact: str | None = None, cache_dir: Path | None = None, min_interval: float = 1.0,
                 cache_ttl_hours: float = 10, max_retries: int = 2):
        self.min_interval = min_interval            # raised to robots.txt's Crawl-delay once that is read
        self.crawl_delay: float | None = None
        self._factory = lambda: self._new_session(contact, cache_dir, self.min_interval, cache_ttl_hours, max_retries)
        self.sessions: dict[str, PoliteSession] = {}
        self._base = self._factory()
        self._robots: robotparser.RobotFileParser | None = None
        self.requests_made = 0

    @staticmethod
    def _new_session(contact, cache_dir, min_interval, ttl, retries) -> PoliteSession:
        kw = {"cache_dir": cache_dir} if cache_dir else {}
        s = PoliteSession(min_interval=min_interval, cache_ttl_hours=ttl, max_retries=retries, **kw)
        s.session.headers["User-Agent"] = f"{USER_AGENT_BASE}; {contact or 'contact-via-repo'})"
        return s

    def _session(self, county: str) -> PoliteSession:
        # CivilView remembers the last county opened per cookie jar, so each county gets its own
        if county not in self.sessions:
            self.sessions[county] = self._factory()
        return self.sessions[county]

    # -- robots.txt
    def _check_robots(self, url: str) -> None:
        if self._robots is None:
            rp = robotparser.RobotFileParser()
            try:
                self.requests_made += 1
                resp = self._base.get(f"{BASE}/robots.txt")
                rp.parse(resp.text.splitlines())
            except FetchError as exc:
                if exc.status in (404, 410):
                    rp.parse([])                       # no robots.txt = no restrictions
                elif exc.status in REFUSAL_STATUSES:
                    raise Refused(f"robots.txt answered HTTP {exc.status}") from exc
                elif exc.status is None:
                    raise NetworkUnavailable(str(exc)) from exc
                else:
                    raise Refused(f"robots.txt unavailable (HTTP {exc.status}); treated as disallow-all") from exc
            self._apply_crawl_delay(rp)
            self._robots = rp
        if not self._robots.can_fetch(ROBOTS_TOKEN, url):
            raise Refused(f"robots.txt disallows {url}")

    def _apply_crawl_delay(self, rp: robotparser.RobotFileParser) -> None:
        """Honor robots.txt's Crawl-delay for our token (else the "*" group): never faster than one request per that many
        seconds, and a delay longer than MAX_CRAWL_DELAY is a refusal (the run would take hours)."""
        try:
            delay = rp.crawl_delay(ROBOTS_TOKEN)
        except (AttributeError, ValueError):
            delay = None
        if not delay:
            return
        delay = float(delay)
        if delay > MAX_CRAWL_DELAY:
            raise Refused(f"robots.txt asks for a Crawl-delay of {delay:g} s (more than the {MAX_CRAWL_DELAY:g} s this run waits)")
        self.crawl_delay = delay
        self.min_interval = max(self.min_interval, delay)
        for sess in [self._base, *self.sessions.values()]:
            sess.min_interval = self.min_interval

    def _get(self, session: PoliteSession, url: str, *, params: dict | None = None, cache: bool = True) -> str:
        full = url if not params else f"{url}?" + "&".join(f"{k}={v}" for k, v in params.items())
        self._check_robots(full)
        self.requests_made += 1
        try:
            return session.get(url, params=params, cache=cache).text
        except FetchError as exc:
            if exc.status in REFUSAL_STATUSES:
                raise Refused(f"{url} answered HTTP {exc.status}") from exc
            if exc.status == 429:
                raise Refused(f"{url} kept answering HTTP 429 (rate limited)") from exc
            if exc.status is None:
                raise NetworkUnavailable(str(exc)) from exc
            raise

    def landing_page(self) -> str | None:
        return self._get(self._base, f"{BASE}/")

    def list_page(self, county: str, county_id: int, fresh: bool = False) -> str | None:
        return self._get(self._session(county), f"{BASE}/Sales/SalesSearch", params={"countyId": county_id},
                         cache=False)

    def detail_page(self, county: str, listing: SaleListing) -> str | None:
        if not listing.detail_url:
            return None
        return self._get(self._session(county), listing.detail_url, cache=True)


# -- harvest -------------------------------------------------------------------------------------------------------
@dataclass
class Row:
    county: str
    county_id: int
    sheriff_number: str
    sale_date: date | None
    status: str
    address: str
    city: str
    zip: str
    plaintiff: str
    defendant_present: bool
    docket: str
    upset_amount: float | None
    payoff_estimate: float | None
    prior_liens: float | None
    attorney: str
    source_url: str
    scraped_at: str

    def as_csv(self) -> dict[str, str]:
        def money(v: float | None) -> str:
            return "" if v is None else f"{v:.2f}"
        return {
            "county": self.county, "county_id": str(self.county_id), "sheriff_number": self.sheriff_number,
            "sale_date": self.sale_date.isoformat() if self.sale_date else "", "status": self.status,
            "address": self.address, "city": self.city, "zip": self.zip, "plaintiff": self.plaintiff,
            "defendant_present": "true" if self.defendant_present else "false", "docket": self.docket,
            "upset_amount": money(self.upset_amount), "payoff_estimate": money(self.payoff_estimate),
            "prior_liens": money(self.prior_liens), "attorney": self.attorney, "source_url": self.source_url,
            "scraped_at": self.scraped_at,
        }


@dataclass
class HarvestResult:
    rows: list[Row] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    refused: str | None = None
    network_down: str | None = None
    per_county: dict[str, dict[str, int]] = field(default_factory=dict)

    def bump(self, key: str, n: int = 1) -> None:
        self.counts[key] = self.counts.get(key, 0) + n

    def drop(self, reason: str, county: str | None = None) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1
        if county:
            c = self.per_county.setdefault(county, {})
            c["dropped"] = c.get("dropped", 0) + 1


def harvest(counties: list[tuple[str, int]], fetcher: Fetcher, *, today: date | None = None,
            status_keep: tuple[str, ...] = DEFAULT_STATUS_KEEP, max_pages: int = 0,
            suppressed: Callable[[str, str], bool] | None = None, now: datetime | None = None) -> HarvestResult:
    """Walk the counties; list page first, then detail pages for rows that survive the list-level filters."""
    today = today or date.today()
    scraped_at = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    res = HarvestResult()
    try:
        for name, cid in counties:
            try:
                _harvest_county(name, cid, fetcher, res, today, status_keep, max_pages, suppressed, scraped_at)
            except FetchError as exc:          # a county page that keeps failing (HTTP 5xx / 404) skips that county only
                res.bump("county_errors")
                res.notes.append(f"{name}: list page failed ({exc}); county skipped")
    except Refused as exc:
        res.refused = str(exc)
        res.notes.append(f"STOPPED: {exc}. Nothing was retried; remaining counties and pages were not requested.")
    except NetworkUnavailable as exc:
        res.network_down = str(exc)[:200]
        res.notes.append("The network is unavailable; nothing more was requested.")
    res.rows.sort(key=lambda r: (r.sale_date or date.max, r.county, r.sheriff_number))
    return res


def _detail_html(fetcher: Fetcher, name: str, listing: SaleListing, res: HarvestResult) -> str | None:
    """A detail page, or None when it fails (a stale PropertyId answers 404): the row is then judged on the list alone."""
    try:
        return fetcher.detail_page(name, listing)
    except FetchError:
        res.bump("detail_errors")
        return None


def _harvest_county(name: str, cid: int, fetcher: Fetcher, res: HarvestResult, today: date,
                    status_keep: tuple[str, ...], max_pages: int,
                    suppressed: Callable[[str, str], bool] | None, scraped_at: str) -> None:
    html = fetcher.list_page(name, cid)
    if html is None:
        res.notes.append(f"{name}: no list page available (offline directory has no list for this county)")
        return
    listings = parse_list_page(html, name)
    res.bump("listed", len(listings))
    res.per_county.setdefault(name, {})["listed"] = len(listings)
    if not listings:
        res.notes.append(f"{name}: the list page parsed to 0 rows (empty county, or the page layout changed)")
        return

    relisted = False
    fetched = 0
    for listing in listings:
        cat = classify_status(listing.status, listing.sale_date, today)
        list_has_status = bool(listing.status)
        # list-level drops: closed / stayed / stale never need a detail page
        if list_has_status and cat not in status_keep:
            res.drop(f"status:{cat}", name)
            continue
        if not list_has_status and cat == "past":
            res.drop("status:past", name)
            continue
        street_l, _, _ = split_address(listing.address)
        why = non_residential_reason(street_l)
        if why:
            res.drop("non_residential", name)
            continue

        detail = Detail()
        if listing.property_id and (max_pages <= 0 or fetched < max_pages):
            dhtml = _detail_html(fetcher, name, listing, res)
            fetched += 1
            res.bump("detail_pages")
            detail = parse_detail(dhtml, listing.address) if dhtml else Detail()
            if not detail.found and dhtml is not None and not relisted:
                # PropertyIds are regenerated when CivilView refreshes: re-list once and retry by sheriff number
                relisted = True
                fresh = parse_list_page(fetcher.list_page(name, cid, fresh=True) or "", name)
                new_id = {l.sheriff_number: l.property_id for l in fresh}.get(listing.sheriff_number)
                if new_id and new_id != listing.property_id:
                    listing.property_id = new_id
                    dhtml = _detail_html(fetcher, name, listing, res)
                    res.bump("detail_ids_refreshed")
                    detail = parse_detail(dhtml, listing.address) if dhtml else Detail()
            if not detail.found:
                res.bump("details_missing")
        elif listing.property_id:
            res.bump("details_skipped_max_pages")

        # status: the list's own column when the county prints one; else the detail page's
        status_text, status_date = (listing.status, None) if list_has_status else (detail.status, detail.status_date)
        sale_date = listing.sale_date or status_date
        cat = classify_status(status_text, sale_date, today)
        if cat not in status_keep:
            res.drop(f"status:{cat}", name)
            continue
        if detail.non_residential:
            res.drop("non_residential", name)
            continue

        street, city, zip_ = split_address(detail.address_raw) if detail.address_raw else split_address(listing.address)
        if not street:
            street, city, zip_ = split_address(listing.address)
        frags = defendant_fragments(listing.defendant, detail.defendant_text)
        street, city = scrub(street, frags, address_field=True), scrub(city, frags, address_field=True)
        if not city:
            res.bump("blank_city_rows")        # route / highway addresses: the stop list is tested by words + ZIP instead
        if suppressed is not None and suppressed(street, f"{city}, NJ {zip_}".strip()):
            res.drop("suppressed_address", name)
            continue
        defendant_present = bool(clean(listing.defendant) or detail.defendant_text)
        row = Row(
            county=name, county_id=cid, sheriff_number=listing.sheriff_number, sale_date=sale_date, status=cat,
            address=street, city=city, zip=zip_,
            plaintiff=scrub(plaintiff_label(listing.plaintiff), frags),
            defendant_present=defendant_present, docket=scrub(detail.docket, frags),
            upset_amount=detail.upset_amount, payoff_estimate=detail.payoff_estimate, prior_liens=detail.prior_liens,
            attorney=scrub(plaintiff_label(detail.attorney), frags),
            source_url=listing.detail_url or f"{BASE}/Sales/SalesSearch?countyId={cid}", scraped_at=scraped_at)
        res.rows.append(row)
        res.bump("exported")
        c = res.per_county.setdefault(name, {})
        c["exported"] = c.get("exported", 0) + 1


# -- CSV, status file, cooldown ------------------------------------------------------------------------------------
def write_csv(path: Path, rows: list[Row]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8", dir=path.parent, delete=False,
                                      prefix=path.name + ".", suffix=".tmp")
    try:
        with tmp as fh:
            w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n")
            w.writeheader()
            for r in rows:
                w.writerow(r.as_csv())
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def status_path(override: Path | None = None) -> Path:
    """The host's status file (fixed; the output CSV's name and place do not matter)."""
    return Path(override) if override else STATUS_PATH


def write_status(status_file: Path | None, res: HarvestResult, *, now: datetime, offline: bool) -> None:
    payload = {
        "ran_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "offline_fixtures": offline,
        "rows": len(res.rows), "counts": res.counts, "dropped": res.dropped, "per_county": res.per_county,
        "notes": res.notes, "refused": res.refused, "refused_at": now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if res.refused else None, "network_unavailable": res.network_down,
        "county_ids_verified_on": COUNTY_IDS_VERIFIED_ON,
    }
    p = status_path(status_file)      # a clean live run rewrites it with refused_at null, which lifts any pause
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")


def read_status(status_file: Path | None = None) -> dict | None:
    try:
        return json.loads(status_path(status_file).read_text())
    except (OSError, ValueError):
        return None


def cooldown_remaining(status_file: Path | None, hours: float, now: datetime) -> timedelta | None:
    """Time left of the pause after a refusal (None when live runs are allowed)."""
    st = read_status(status_file)
    if not st or not st.get("refused_at") or hours <= 0:
        return None
    try:
        at = datetime.strptime(st["refused_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    left = at + timedelta(hours=hours) - now
    return left if left > timedelta(0) else None


# -- suppression list (optional database) --------------------------------------------------------------------------
STALE_DB_DAYS = 2.0
_SUPPRESSION_UNIT_WORDS = {"UNIT", "APT", "APARTMENT", "STE", "SUITE", "FL", "FLOOR", "BLDG", "BUILDING", "#"}


def _letters(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z ]", " ", (text or "").upper())).strip()


def build_suppression_matcher(rows: list[tuple[str | None, str | None]]) -> Callable[[str, str], bool]:
    """checker(street, "CITY, NJ ZIP") -> bool over mail_suppressions rows (address_key "STREET|UNIT|CITY", address text).

    The county lists print street and city with no separator, so the split can be wrong or blank ("100 ROUTE 35 NORTH
    MIDDLETOWN", "12 HIGHWAY 9 OLD BRIDGE"). A stored key can then never equal the key built from the split, and a suppressed
    address would be exported. So an address is also tested (1) at EVERY split point of its words, and (2) by house number +
    the stored street's words as a prefix of the whole line, with the rest of the line ending in the stored city (or empty)
    and the ZIP agreeing wherever both sides know it. Over-suppressing is the safe side."""
    from agents.scrapers.nj_tax_assessment_agent import mailing_key
    from core.text import normalize_street
    keys = {str(k) for k, _ in rows if k}
    index: dict[tuple[str, ...], list[tuple[list[str], str, str, str]]] = {}
    for key, addr in rows:
        parts = str(key or "").split("|")
        if len(parts) != 3 or not parts[0].strip():
            continue
        toks = parts[0].split()
        zips = re.findall(r"\b(\d{5})(?:-\d{4})?\b", str(addr or ""))
        index.setdefault(tuple(toks[:2]), []).append((toks, parts[1].strip(), _letters(parts[2]), zips[-1] if zips else ""))

    def check(street: str, city_state: str) -> bool:
        if not street:
            return False
        if mailing_key(street, city_state) in keys:
            return True
        zips = re.findall(r"\b(\d{5})(?:-\d{4})?\b", city_state or "")
        our_zip = zips[-1] if zips else ""
        city_part = re.sub(r"[\s,]*(?:\bN\.?\s?J\b\.?|NEW JERSEY)?[\s,]*\d{0,5}(?:-\d{4})?\s*$", "", city_state or "", flags=re.I)
        flat = normalize_street(f"{street} {city_part}")
        toks = flat.split()
        for i in range(1, len(toks)):                       # every split point, through the same key the stop list uses
            if mailing_key(" ".join(toks[:i]), " ".join(toks[i:])) in keys:
                return True
        for skt, unit_k, city_k, zip_k in index.get(tuple(toks[:2]), []):
            if toks[:len(skt)] != skt:
                continue
            if zip_k and our_zip and zip_k != our_zip:
                continue
            rest = toks[len(skt):]
            our_unit = ""
            if rest and rest[0] in _SUPPRESSION_UNIT_WORDS:
                our_unit = rest[1] if len(rest) > 1 else ""
                rest = rest[2:]
            elif rest and rest[0].startswith("#"):
                our_unit, rest = rest[0][1:], rest[1:]
            if unit_k and our_unit and unit_k.upper() != our_unit.upper():
                continue
            rest_city = _letters(" ".join(rest))
            if not city_k or not rest_city or rest_city == city_k or rest_city.endswith(" " + city_k):
                return True
        return False
    return check


def db_file_age(path: Path, now: datetime | None = None) -> tuple[str, float]:
    mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    days = max(0.0, ((now or datetime.now(timezone.utc)) - mtime).total_seconds() / 86400)
    return f"modified {mtime.strftime('%Y-%m-%d %H:%M')} UTC, age {days:.1f} days", days


def make_suppression_checker(db_url: str | None = None, now: datetime | None = None
                             ) -> tuple[Callable[[str, str], bool] | None, str]:
    """(checker(street, "CITY, NJ ZIP") -> bool, note). The stop list is mail_suppressions (Daniel's Law, stop-mail).
    No database, no table or any error = no checker (the script still runs); the database is opened read-only. The note
    says how old the database file is, and warns when it is older than STALE_DB_DAYS: the Mac's copy is not updated after
    the handoff to the cloud desk, so requests recorded since then are missing from it."""
    from core.config import database_url
    url = db_url or database_url()
    age = ""
    try:
        if url.startswith("sqlite:///"):
            path = Path(url[len("sqlite:///"):])
            if not path.exists():
                return None, "no database file: stop-list check skipped"
            age_text, days = db_file_age(path, now)
            age = f"; database file {path.name} {age_text}"
            if days > STALE_DB_DAYS:
                age += (f". WARNING: this copy is more than {STALE_DB_DAYS:g} days old, so Daniel's Law and stop-mail requests "
                        "recorded since are NOT applied to this export. Unpack a fresh snapshot and pass --db-url")
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            try:
                try:
                    rows = [(r[0], r[1]) for r in conn.execute("SELECT address_key, address FROM mail_suppressions")]
                except sqlite3.OperationalError:          # an older table without the address column
                    rows = [(r[0], None) for r in conn.execute("SELECT address_key FROM mail_suppressions")]
            finally:
                conn.close()
        else:
            from sqlalchemy import create_engine, text
            age = "; database file age unknown (not a SQLite file)"
            with create_engine(url).connect() as conn:
                rows = [(r[0], r[1]) for r in conn.execute(text("SELECT address_key, address FROM mail_suppressions"))]
        check = build_suppression_matcher(rows)
    except Exception as exc:  # noqa: BLE001
        return None, f"database not reachable ({type(exc).__name__}): stop-list check skipped"
    return check, f"stop list loaded ({len(rows)} addresses){age}"


# -- CLI -----------------------------------------------------------------------------------------------------------
def resolve_counties(spec: str, available: dict[str, int]) -> list[tuple[str, int]]:
    """"8,73" / "Monmouth,Middlesex" -> [("Monmouth", 8), ("Middlesex", 73)] in the order given."""
    by_id = {v: k for k, v in available.items()}
    by_name = {k.lower(): (k, v) for k, v in available.items()}
    out: list[tuple[str, int]] = []
    for part in [p.strip() for p in spec.split(",") if p.strip()]:
        if part.isdigit():
            if int(part) not in by_id:
                raise ValueError(f"county id {part} is not an NJ CivilView county")
            pair = (by_id[int(part)], int(part))
        else:
            key = re.sub(r"\s+county$", "", part, flags=re.I).lower()
            if key in {k.lower() for k in NJ_COUNTIES_NOT_ON_CIVILVIEW}:
                raise ValueError(f"{part}: {NJ_COUNTIES_NOT_ON_CIVILVIEW[key.title()]}")
            if key not in by_name:
                raise ValueError(f"unknown NJ county {part!r}")
            pair = by_name[key]
        if pair not in out:
            out.append(pair)
    if not out:
        raise ValueError("no counties given")
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Export active residential pre-auction leads from NJ CivilView to CSV.")
    p.add_argument("--counties", default=",".join(str(i) for i in DEFAULT_COUNTY_IDS),
                   help="comma-separated CivilView county ids or names (default 8,73 = Monmouth, Middlesex)")
    p.add_argument("--all-nj", action="store_true",
                   help="every NJ county on the CivilView landing page (one extra GET; falls back to the built-in list)")
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help=f"CSV path (default {DEFAULT_OUT.relative_to(ROOT)})")
    p.add_argument("--fixture-dir", type=Path, help="offline: parse saved CivilView HTML from this directory")
    p.add_argument("--max-pages", type=int, default=0,
                   help="cap detail pages fetched per county (0 = no cap); rows past the cap are exported "
                        "from the list page alone")
    p.add_argument("--status-keep", default=",".join(DEFAULT_STATUS_KEEP),
                   help=f"statuses to export, any of {', '.join(STATUS_CATEGORIES)} (default {','.join(DEFAULT_STATUS_KEEP)})")
    p.add_argument("--dry-run", action="store_true",
                   help="fetch and report, write no CSV and no status file (a refusal is still recorded: the pause applies)")
    p.add_argument("--no-db", action="store_true", help="do not look for the stop-list database")
    p.add_argument("--db-url", help="database URL for the stop list (default: the project's database)")
    p.add_argument("--contact", help="contact e-mail for the User-Agent (default: none is sent)")
    p.add_argument("--cooldown-hours", type=float, default=24.0,
                   help="after a refusal, make no live requests for this long (default 24)")
    p.add_argument("--status-file", type=Path,
                   help="refusal / run status file, one per host (default data/overnight_drops/salesweb.civilview.com.status.json); the pause after a "
                        "refusal is read from it by every live run, whatever --out is")
    p.add_argument("--cache-dir", type=Path, help="HTTP cache directory (default data/cache/http)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def main(argv: list[str] | None = None, *, fetcher: Fetcher | None = None, today: date | None = None,
         now: datetime | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(message)s")
    now = now or datetime.now(timezone.utc)
    keep = tuple(x.strip().lower() for x in args.status_keep.split(",") if x.strip())
    bad = [k for k in keep if k not in STATUS_CATEGORIES]
    if bad or not keep:
        print(f"error: unknown status category {bad or '(none given)'}; choose from {', '.join(STATUS_CATEGORIES)}",
              file=sys.stderr)
        return 2
    out: Path = args.out if args.out.is_absolute() else Path.cwd() / args.out

    offline = bool(args.fixture_dir) or isinstance(fetcher, FixtureFetcher)
    if fetcher is None:
        if args.fixture_dir:
            if not args.fixture_dir.is_dir():
                print(f"error: --fixture-dir {args.fixture_dir} is not a directory", file=sys.stderr)
                return 2
            fetcher = FixtureFetcher(args.fixture_dir)
        else:
            left = cooldown_remaining(args.status_file, args.cooldown_hours, now)
            if left is not None:
                st = read_status(args.status_file) or {}
                print(f"Paused: CivilView refused an earlier run ({st.get('refused')}). No requests were made; "
                      f"{left.seconds // 3600 + left.days * 24} hour(s) of the {args.cooldown_hours:g}-hour pause "
                      f"remain. Delete {status_path(args.status_file)} only if the refusal is understood.")
                return 0
            fetcher = LiveFetcher(contact=args.contact, cache_dir=args.cache_dir)

    # counties
    available = dict(CIVILVIEW_NJ_COUNTIES)
    notes: list[str] = []
    if args.all_nj:
        try:
            discovered = parse_landing_nj_counties(fetcher.landing_page() or "")
        except (Refused, NetworkUnavailable) as exc:
            discovered = {}
            notes.append(f"landing page unavailable ({exc}); using the built-in county list")
            if isinstance(exc, Refused):
                return _stop_early(str(exc), notes, now, args)
        except FetchError as exc:
            discovered = {}
            notes.append(f"landing page failed ({exc}); using the built-in county list")
        if discovered:
            if discovered != CIVILVIEW_NJ_COUNTIES:
                notes.append(f"county list differs from the built-in one (verified {COUNTY_IDS_VERIFIED_ON}): "
                             f"{sorted(set(discovered.items()) ^ set(CIVILVIEW_NJ_COUNTIES.items()))}")
            available = discovered
        counties = sorted(available.items())
    else:
        try:
            counties = resolve_counties(args.counties, available)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    checker, db_note = ((None, "stop-list check off (--no-db)") if args.no_db
                        else make_suppression_checker(args.db_url, now))
    if offline and not args.db_url:
        checker, db_note = None, "offline fixtures: stop-list check off (pass --db-url to test it)"

    res = harvest(counties, fetcher, today=today, status_keep=keep, max_pages=args.max_pages,
                  suppressed=checker, now=now)
    res.notes = notes + [db_note] + res.notes
    if res.counts.get("blank_city_rows"):
        res.notes.append(f"{res.counts['blank_city_rows']} exported row(s) have no city split out of the address (route / "
                         "highway style); their stop-list check used house number + street words + ZIP")

    wrote = None
    if not args.dry_run:
        # a refusal / outage with nothing collected must not replace an earlier good export with an empty one
        if res.rows or not (res.refused or res.network_down):
            write_csv(out, res.rows)
            wrote = out
    # a refusal is recorded even on a dry run (the site said no; a later live run must not ask again inside the pause)
    if not offline and (not args.dry_run or res.refused):
        write_status(args.status_file, res, now=now, offline=offline)
    _report(res, counties, wrote, args.dry_run, fetcher, args.status_file)
    return 0


def _stop_early(reason: str, notes: list[str], now: datetime, args: argparse.Namespace) -> int:
    res = HarvestResult(refused=reason, notes=notes + [f"STOPPED: {reason}"])
    write_status(args.status_file, res, now=now, offline=False)       # recorded on a dry run too
    print(f"Stopped: {reason}. Nothing was retried and no CSV was written.")
    return 0


def _report(res: HarvestResult, counties: list[tuple[str, int]], wrote: Path | None, dry: bool, fetcher: Fetcher,
            status_file: Path | None = None) -> None:
    print(f"Counties: {', '.join(f'{n} ({i})' for n, i in counties)}")
    print(f"Listed {res.counts.get('listed', 0)} | detail pages {res.counts.get('detail_pages', 0)} | "
          f"exported {len(res.rows)} | requests {fetcher.requests_made}")
    if res.dropped:
        print("Dropped: " + ", ".join(f"{k} {v}" for k, v in sorted(res.dropped.items())))
    for n in res.notes:
        print(f"Note: {n}")
    if res.refused:
        print(f"REFUSED: {res.refused}. Recorded; no retry, no workaround.")
    if res.network_down:
        print("Network unavailable: nothing more was requested; an earlier CSV was left as it was.")
    if dry and res.refused:
        print(f"Dry run: no CSV written; the refusal was recorded in {status_path(status_file)}.")
    elif dry:
        print("Dry run: no CSV or status file written.")
    elif wrote:
        print(f"Wrote {len(res.rows)} rows to {wrote}")
    else:
        print("No CSV written (nothing collected and the run was cut short).")


if __name__ == "__main__":
    raise SystemExit(main())
