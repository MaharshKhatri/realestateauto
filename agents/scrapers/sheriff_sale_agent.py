"""Sheriff Sale agent — every upcoming NJ foreclosure auction on CivilView SalesWeb.

Source: https://salesweb.civilview.com/Sales/SalesSearch?countyId=N (verified live 2026-10-26).
List pages give sheriff #, sale date, plaintiff, defendant, address (+ status in Middlesex).
Detail pages (need the list page's session cookie) give the court docket, upset/judgment amount,
block/lot, occupancy and the status history (adjournments).

Each listing is matched to its NJGIN MOD-IV parcel (municipality + block/lot, falling back to
street address) so the lead carries assessed value, taxes, year built, last sale and absentee
status. Run standalone:  python -m agents.scrapers.sheriff_sale_agent [--county Essex] [--limit 50]
"""
from __future__ import annotations

import argparse
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from bs4 import BeautifulSoup
from sqlalchemy import select

from agents.base import AgentContext, BaseAgent
from agents.scrapers.njgis_client import NJGISClient, feature_to_property
from core.config import settings
from core.dates import parse_us_date
from core.http import FetchError, PoliteSession
from core.text import clean, muni_base, normalize_street, parse_one_line_address
from db.models import DistressSignal, SignalType, utcnow
from db.repository import ensure_lead, upsert_property, upsert_signal

log = logging.getLogger(__name__)

BASE = "https://salesweb.civilview.com"
SOURCE = "civilview"

# CivilView county ids for NJ (verified from the SalesWeb index page).
NJ_COUNTY_IDS: dict[str, int] = {
    "Middlesex": 73, "Union": 15, "Essex": 2, "Hudson": 10, "Passaic": 17, "Bergen": 7,
    "Camden": 1, "Atlantic": 25, "Burlington": 3, "Cape May": 52, "Cumberland": 6,
    "Gloucester": 19, "Hunterdon": 32, "Monmouth": 8, "Morris": 9, "Ocean": 85, "Salem": 20,
}

# Counties whose sheriff does not use CivilView (checked 2026-10-28).
NOT_ON_CIVILVIEW = {
    "Somerset": "not on CivilView's NJ county list (checked 2026-11-10: Morris is, Somerset isn't), so Somerset sheriff "
                "sales are a manual check; its pre-foreclosures still arrive through lis pendens imports.",
    "Mercer": "sheriff sales aren't on CivilView and mercercounty.org refuses automated access (Akamai 403), so they are "
              "manual: the list is linked from the Sheriff's Foreclosure Sale page (updated Mon/Wed/Thu; sales every "
              "other Wednesday at the Civil Courthouse, 175 S Broad St, Trenton). Mercer pre-foreclosures still arrive "
              "through lis pendens imports and the NJGIN / listing harvests.",
}

CLOSED_STATUS = re.compile(
    r"PURCHASED|SOLD|CANCEL|REDEEMED|BIDDER PAID|SATISFIED|WITHDRAW|VACATED|DISMISSED BY PLAINTIFF|"
    r"PAID IN FULL|REINSTATED|DEED", re.I)
ON_HOLD_STATUS = re.compile(r"BANKRUPTCY(?! DISMISSED)|STAY", re.I)

LOT_BLOCK_PATTERNS = [
    re.compile(r"LOT(?:\(S\))?S?\s*:?\s*(?P<lot>[\dA-Z][\dA-Z.\-]*)\s*(?:FKA\s*[\dA-Z.\-]+\s*)?,?\s*(?:IN\s+)?"
               r"(?:TAX\s+)?BLOCK\s*:?\s*(?P<block>[\dA-Z][\dA-Z.\-]*)", re.I),
    re.compile(r"BLOCK\s*:?\s*(?P<block>[\dA-Z][\dA-Z.\-]*)\s*(?:FKA\s*[\dA-Z.\-]+\s*)?,?\s*(?:AND\s+)?"
               r"(?:TAX\s+)?LOT(?:\(S\))?S?\s*:?\s*(?P<lot>[\dA-Z][\dA-Z.\-]*)", re.I),
]
UPSET_IN_TEXT = re.compile(
    r"UPSET[^$]{0,90}\$\s*(?P<amt>\d{1,3}(?:[,\s]\d{3})*(?:\.\d{2})?)", re.I)
DUE_IN_TEXT = re.compile(r"AMOUNT DUE[^$]{0,60}\$\s*(?P<amt>\d{1,3}(?:[,\s]\d{3})*(?:\.\d{2})?)", re.I)
# "Property sold subject to approximately $9,239.33 plus interest and penalties due for taxes, water, etc."
LIENS_IN_TEXT = re.compile(r"SUBJECT TO (?:APPROXIMATELY\s+)?\$\s*(?P<amt>\d{1,3}(?:[,\s]\d{3})*(?:\.\d{2})?)"
                           r"[^.]{0,80}?\b(?:TAXES|WATER|SEWER)", re.I)
MUNI_IN_TEXT = re.compile(
    r"(?:LYING AND BEING IN|SITUATE (?:IN|AT))\s+(?:THE\s+)?(?:(?:TOWNSHIP|CITY|BOROUGH|TOWN|VILLAGE)\s+)?(?:OF\s+)?"
    r"(?P<muni>[A-Z][A-Z .'\-]+?)\s*,\s*(?:IN THE\s+)?COUNTY", re.I)


@dataclass
class SaleListing:
    county: str
    sheriff_number: str
    sale_date: date | None
    plaintiff: str
    defendant: str
    address: str
    status: str | None
    property_id: str | None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def detail_url(self) -> str | None:
        return f"{BASE}/Sales/SaleDetails?PropertyId={self.property_id}" if self.property_id else None


# -- parsing (pure functions; tested against saved real pages) -------------------------------------
def parse_list_page(html: str, county: str) -> list[SaleListing]:
    soup = BeautifulSoup(html, "html.parser")
    tables = soup.find_all("table")
    if not tables:
        return []
    table = tables[-1]
    rows = table.find_all("tr")
    if not rows:
        return []
    header = [clean(c.get_text(" ")).lower() for c in rows[0].find_all(["th", "td"])]

    def col(name: str) -> int | None:
        for i, h in enumerate(header):
            if h.startswith(name):
                return i
        return None

    idx = {k: col(k) for k in ("sheriff", "status", "sales date", "plaintiff", "defendant", "address")}
    out: list[SaleListing] = []
    for row in rows[1:]:
        cells = row.find_all("td")
        if len(cells) < 4:
            continue

        def cell(key: str) -> str:
            i = idx.get(key)
            return clean(cells[i].get_text(" ")) if i is not None and i < len(cells) else ""

        link = row.find("a", href=re.compile(r"SaleDetails\?PropertyId=", re.I))
        pid = re.search(r"PropertyId=(\d+)", link["href"]).group(1) if link else None
        out.append(SaleListing(
            county=county, sheriff_number=cell("sheriff"), sale_date=parse_us_date(cell("sales date")),
            plaintiff=cell("plaintiff"), defendant=cell("defendant"), address=cell("address"),
            status=cell("status") or None, property_id=pid))
    return [s for s in out if s.sheriff_number]


def parse_money(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"\$?\s*(\d{1,3}(?:[,\s]\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)", text)
    if not m:
        return None
    try:
        return float(re.sub(r"[,\s]", "", m.group(1)))
    except ValueError:
        return None


def extract_block_lot(*texts: str | None) -> tuple[str, str] | None:
    for text in texts:
        if not text:
            continue
        flat = clean(text.replace("\n", " "))
        for pat in LOT_BLOCK_PATTERNS:
            m = pat.search(flat)
            if m:
                return m.group("block").rstrip(".,-"), m.group("lot").rstrip(".,-")
    return None


def parse_detail_page(html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "html.parser")
    fields: dict[str, str] = {}
    for item in soup.select(".sale-detail-item"):
        label = item.select_one(".sale-detail-label")
        value = item.select_one(".sale-detail-value")
        if label is None:
            continue
        key = clean(label.get_text()).rstrip(":").rstrip("*").strip().lower()
        fields[key] = value.get_text("\n", strip=True) if value else ""
    if not fields:
        return {}

    history: list[tuple[str, str]] = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows or "status" not in clean(rows[0].get_text(" ")).lower():
            continue
        for r in rows[1:]:
            cells = [clean(c.get_text(" ")) for c in r.find_all(["td", "th"])]
            if len(cells) >= 2 and cells[0]:
                history.append((cells[0], cells[1]))

    description = fields.get("description", "")
    note = fields.get("property note", "")
    all_text = "\n".join([description, note, fields.get("parcel #", "")])

    field_upset = None
    for key in ("approx. upset", "good faith upset", "upset", "minimum bid"):
        field_upset = field_upset or parse_money(fields.get(key))
    # The notice's own upset wins over CivilView's "Approx. Upset" field: Bergen's sheriff prints "the approximate upset
    # price listed below is not accurate", and notices state the figure with interest and costs ("the upset price ...
    # is $530,000.00", "ESTIMATED UPSET ... BID AMOUNT: $2,071,000.00", "estimated upset price is $585,004.93").
    m = UPSET_IN_TEXT.search(" ".join([note, description]).replace("\n", " "))
    stated_upset = parse_money(m.group("amt")) if m else None
    upset = stated_upset or field_upset
    judgment = parse_money(fields.get("judgment")) or parse_money(fields.get("approx. judgment"))
    if judgment is None:
        m = DUE_IN_TEXT.search(all_text.replace("\n", " "))
        if m:
            judgment = parse_money(m.group("amt"))
    # What a sale before the auction has to pay off: the highest figure the notice gives (the upset includes interest
    # and costs; a plaintiff can also set its opening bid below the debt), plus liens the sale is "subject to".
    payoff = max([x for x in (field_upset, stated_upset, judgment) if x] or [0]) or None
    m = LIENS_IN_TEXT.search(all_text.replace("\n", " "))
    prior_liens = parse_money(m.group("amt")) if m else None

    occ_text = all_text.upper()
    occupancy = None
    m = re.search(r"OCCUP(?:ANCY|IED)[^A-Z]{0,12}(?:STATUS)?\s*:?\s*(?:BY\s+)?(OCCUPIED|VACANT|UNKNOWN|UNKOWN|TENANT|OWNER)", occ_text)
    if m:
        occupancy = {"UNKOWN": "UNKNOWN"}.get(m.group(1), m.group(1))
    elif "VACANT" in occ_text:
        occupancy = "VACANT"

    muni = None
    m = MUNI_IN_TEXT.search(clean(description.replace("\n", " ")))
    if m:
        muni = clean(m.group("muni")).upper()

    adjournments = [h for h in history if re.search(r"ADJ", h[0], re.I)]
    return {
        "fields": fields,
        "court_case": fields.get("court case #"),
        "sale_date": parse_us_date(fields.get("sales date") or fields.get("sale date") or ""),
        "address": clean((fields.get("address") or fields.get("property address") or "").replace("\n", " ")),
        "upset_amount": upset,
        "judgment_amount": judgment,
        "stated_upset": stated_upset,
        "payoff_estimate": payoff,
        "prior_liens": prior_liens,
        "block_lot": extract_block_lot(fields.get("parcel #"), description, note),
        "occupancy": occupancy,
        "municipality_hint": muni,
        "attorney": fields.get("attorney"),
        "attorney_phone": fields.get("attorney phone"),
        "status_history": history,
        "current_status": history[-1][0] if history else None,
        "adjournments_total": len(adjournments),
        "defendant_adjournments": len([h for h in adjournments if re.search(r"DEF", h[0], re.I)]),
        "plaintiff_adjournments": len([h for h in adjournments if re.search(r"PLAINT|PLTF", h[0], re.I)]),
    }


ESTATE_DEFENDANT = re.compile(
    r"\b(HEIRS|DEVISEES|ESTATE OF|EXECUTOR|EXECUTRIX|ADMINISTRAT(?:OR|RIX)|DECEASED|PERSONAL REPRESENTATIVE)\b", re.I)


def is_estate_defendant(defendant: str | None) -> bool:
    return bool(defendant and ESTATE_DEFENDANT.search(defendant))


def first_defendant(defendant: str) -> str:
    """'ALPHA TESTER; ET. AL.' -> 'ALPHA TESTER'; 'BRAVO EXAMPLE A/K/A ...; NANCY' -> 'BRAVO EXAMPLE';
    'CHARLIE SAMPLEY, HER HEIRS, BENEFICIARIES' -> 'CHARLIE SAMPLEY'."""
    s = re.sub(r"^(?:THE\s+)?(?:UNKNOWN\s+)?(?:HEIRS|DEVISEES)[^,;]*?\bOF\s+", "", defendant.strip(), flags=re.I)
    s = re.sub(r"^(?:THE\s+)?ESTATE OF\s+", "", s, flags=re.I)
    # 'X, HIS UNKNOWN HEIRS, DEVISEES' / 'X HIS/HER HEIRS' / 'X DECEASEDM HIS HEIRS' / 'X, EXECUTRIX ...'
    s = re.split(r"[,\s]+(?:HIS|HER|THEIR)(?:\s*/\s*HER|\s+OR\s+HER)?\s+(?:UNKNOWN\s+)?(?:HEIRS|DEVISEES)\b"
                 r"|,?\s*\b(?:DECEASED\w*|DEC'D)(?=\W|$)|,\s*(?:EXECUTOR|EXECUTRIX|ADMINISTRAT)", s, flags=re.I)[0]
    s = re.sub(r"\s+ESTATE OF$", "", s.strip(), flags=re.I)
    s = re.split(r";|\bA/K/A\b|\bAKA\b|\bF/K/A\b|\bAND\b|&", s, flags=re.I)[0]
    # Comma-separated party lists ("DELTA FIXTURE, CAVALRY SPV I LLC, ..."): keep the first party. A lone
    # surname before the first comma means "LAST, FIRST" order, so keep two segments.
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if len(parts) > 1:
        first_is_full_name = len(parts[0].split()) >= 2
        s = parts[0] if first_is_full_name else f"{parts[0]}, {parts[1]}"
    s = re.sub(r",?\s*(ET\.?\s*ALS?\.?|EL\.?\s*AL\.?|ET UX|ETC\.?)$", "", s, flags=re.I)
    s = re.sub(r",?\s*(JR|SR|II|III|IV)\.?$", r" \1", s, flags=re.I)
    return clean(s.strip(" ,."))


# -- equity tiering (2026-11-19, off_market_scraper_blueprints.md section 1, items 1-5) ---------------------------------
# Public-record screening only: it ranks sheriff sales for the operator's own internal digest (engine/sheriff_digest.py).
# Nothing here is an appraisal or an opinion of value (N.J.S.A. 45:14F), and no tier ever goes to an owner or an agent.
STATUTORY_ADJOURNMENTS = 5          # N.J.S.A. 2A:17-36 as amended by P.L.2019, c.71: 2 debtor, 2 lender, 1 agreed
TIER_A_EQUITY = 150_000.0           # equity estimate >= this: tier A
TIER_B_EQUITY = 75_000.0            # >= this: tier B; below it tier C
PARTIAL_PAYOFF_SHARE = 0.25         # payoff under 25% of equalized value: not the first mortgage (see assess_sale)
URGENT_DAYS = 7                     # a sale this close, or <= 1 adjournment left, sorts first
URGENT_ADJOURNMENTS_LEFT = 1

# Condo / townhouse community units. MOD-IV's BLDG_DESC carries a builder's model name for many planned-community
# units ("PAPILLON", "SCH-II TH", "BDR W/DEN"), where a single-family house reads "2.5STY FRAME" or "SPLIT LEVEL".
# These are HOA units outside the single-family / 2-4 family gate, so they are tier C. Each pattern is deliberately
# narrow: a false positive only moves a sale to tier C (it is still in the database and still a lead).
STANDARD_STYLE = re.compile(
    r"\b(?:\d(?:\.\d)?\s*-?\s*STY|STORY|STORIES|FRAME|BRICK|STONE|STUCCO|RANCH|SPLIT|CAPE|COLONIAL|BI-?LEVEL|TUDOR|"
    r"VICTORIAN|BUNGALOW|CONTEMP\w*|DUPLEX|2-?FAM\w*|TWO\s*FAM\w*|MULTI\w*)\b", re.I)
COMMUNITY_MODEL_NAMES = ("PAPILLON", "LA MARGUERITE", "STRATFORD", "WELLINGTON", "EDGEBROOK", "CHESAPEAK")
BLDG_UNIT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # a townhouse marker standing alone: "SCH-II TH", "2 STY TH". \b keeps "5TH" and "SOUTH" out.
    (re.compile(r"\bTH\b", re.I), "TH (townhouse) in BLDG_DESC"),
    (re.compile(r"\bTOWN\s?-?HO(?:ME|USE)S?\b|\bTWNHS\w*\b|\bTOWNHSE\b", re.I), "townhouse in BLDG_DESC"),
    # "BDR W/DEN": a bedroom-count floor plan, how condo unit types are described (a house is never "2 BDR W/DEN").
    (re.compile(r"\bBDRS?\b", re.I), "BDR floor-plan descriptor"),
    (re.compile(r"\bW\s*/\s*DEN\b", re.I), "W/DEN floor-plan descriptor"),
    (re.compile(r"\bCONDO(?:MINIUM)?S?\b", re.I), "condominium in BLDG_DESC"),
    (re.compile(r"\bGARDEN\s+APT\w*\b", re.I), "garden apartment in BLDG_DESC"),
    (re.compile(r"\bUNIT\b", re.I), "UNIT in BLDG_DESC"),
]
# In the sheriff's address line a unit is written "UNIT 4B", "APT 12", "#3": the sale is one unit of a larger parcel.
ADDRESS_UNIT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bUNIT\b", re.I), "'Unit' in the address"),
    (re.compile(r"\bAPT\b\.?", re.I), "'Apt' in the address"),
    (re.compile(r"#\s*\d", re.I), "'#<number>' in the address"),
]


def unit_markers(bldg_desc: str | None, address: str | None) -> list[str]:
    """Reasons this sale is a condo / townhouse community unit (empty list = no marker found)."""
    out: list[str] = []
    desc = clean(bldg_desc or "")
    if desc:
        for pat, reason in BLDG_UNIT_PATTERNS:
            if pat.search(desc):
                out.append(reason)
        # a builder's model name counts only when the descriptor has no ordinary construction word
        if not STANDARD_STYLE.search(desc):
            upper = desc.upper()
            for name in COMMUNITY_MODEL_NAMES:
                if name in upper:
                    out.append(f"community model name {name} in BLDG_DESC")
                    break
    addr = clean(address or "")
    for pat, reason in ADDRESS_UNIT_PATTERNS:
        if addr and pat.search(addr):
            out.append(reason)
    return out


def ch123_row(mun_code: str | None, table: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The town's row of the Division of Taxation's Chapter 123 table (config/streams/nj_chapter123_ratios.yaml)."""
    if not mun_code:
        return None
    if table is None:
        from engine.streams.s6_tax_appeals import load_ratio_table
        table = load_ratio_table()
    row = (table.get("ratios") or {}).get(str(mun_code).zfill(4))
    return row if row and row.get("avg") else None


def adjournments_left(used: int | None) -> int:
    """N.J.S.A. 2A:17-36 as amended by P.L.2019, c.71: five adjournments in all (2 debtor, 2 lender, 1 agreed); more only
    by court order, so the count never goes below zero."""
    return max(STATUTORY_ADJOURNMENTS - int(used or 0), 0)


def frfpa_queue(occupancy: str | None, absentee: bool | None) -> str:
    """Which outreach list a sale belongs on (FRFPA, N.J.S.A. 46:10B-53 to -68, applies to an owner-occupied 1-4 family).

    presumed_exempt   the sheriff's notice says VACANT, or the tax-bill mailing address is elsewhere (absentee): confirm
                      occupancy before pricing below 82% (crm.confirm_occupancy), the listing agent when it is listed,
                      letters otherwise.
    frfpa_letters_only  OWNER / OCCUPIED / unknown occupancy with a non-absentee (or unknown) mailing address: treated
                      as covered, so letters only, with the HUD / LSNJ help lines, 82% of fair market value and never a
                      promise to stop or postpone the sale (engine/direct_mail.py wording)."""
    if (occupancy or "").upper() == "VACANT" or absentee is True:
        return "presumed_exempt"
    return "frfpa_letters_only"


def assess_sale(*, net_value: float | None, mun_code: str | None, payoff: float | None, prior_liens: float | None,
                bldg_desc: str | None, address: str | None, occupancy: str | None, absentee: bool | None,
                adjournments_used: int | None, table: dict[str, Any] | None = None) -> dict[str, Any]:
    """The equity tier and queue of one sheriff sale; the keys are added to the SHERIFF_SALE signal's metadata.

    Equalized value = MOD-IV NET_VALUE / (Chapter 123 average ratio / 100) for the town. The ratio is used as printed
    (a town printed above 100% makes the value lower than the assessment: the conservative direction). Equity estimate
    = equalized value - payoff - the prior liens the notice says the sale is subject to. Tier A >= $150,000, B >=
    $75,000, else C.
      * Unit guard: a condo / townhouse community unit (BLDG_DESC model name / TH / W/DEN, 'Unit' in the address) is C.
      * Partial-payoff guard: a payoff under 25% of equalized value is an association, municipal or second-lien
        foreclosure; the first mortgage is not in the figure, so it is C and no equity is stated.
      * A missing ratio, assessment or payoff = no tier (tier None) and a note, never a guess.
    """
    used = int(adjournments_used or 0)
    out: dict[str, Any] = {
        "net_value": net_value, "bldg_desc": clean(bldg_desc or "") or None, "tier": None, "tier_flags": [],
        "tier_note": None, "ch123_ratio_pct": None, "equalized_value": None, "equity_estimate": None,
        "frfpa_queue": frfpa_queue(occupancy, absentee),
        "absentee_owner": ("yes" if absentee else "no") if absentee is not None else None,
        "adjournments_used": used, "adjournments_left": adjournments_left(used),
    }
    flags: list[str] = out["tier_flags"]
    units = unit_markers(bldg_desc, address)
    row = ch123_row(mun_code, table)
    if row:
        out["ch123_ratio_pct"] = float(row["avg"])
    if net_value and row:
        out["equalized_value"] = round(float(net_value) / (float(row["avg"]) / 100.0))
    liens = float(prior_liens or 0)
    if units:
        flags.append("condo_townhouse_unit")
        out["tier"] = "C"
        out["tier_note"] = "condo / townhouse community unit: " + "; ".join(units)
        if out["equalized_value"] and payoff:       # shown for the record; the tier stays C
            out["equity_estimate"] = round(out["equalized_value"] - float(payoff) - liens)
        return out
    if not net_value:
        flags.append("no_assessment")
        out["tier_note"] = "no tier: no MOD-IV assessment (parcel not matched)"
        return out
    if not row:
        flags.append("no_ratio")
        out["tier_note"] = f"no tier: no Chapter 123 ratio for municipality code {mun_code or '?'}"
        return out
    if not payoff:
        flags.append("no_payoff")
        out["tier_note"] = "no tier: the notice gives no upset, judgment or amount due"
        return out
    equalized = out["equalized_value"]
    if float(payoff) < PARTIAL_PAYOFF_SHARE * equalized:
        flags.append("partial_payoff")
        out["tier"] = "C"
        out["tier_note"] = ("payoff under 25% of the equalized value: an association, municipal or second-lien "
                            "foreclosure; the first mortgage is not in the figure, so no equity is stated")
        return out
    equity = round(equalized - float(payoff) - liens)
    out["equity_estimate"] = equity
    out["tier"] = "A" if equity >= TIER_A_EQUITY else "B" if equity >= TIER_B_EQUITY else "C"
    return out


def sale_sort_key(sale_date: date | None, left: int | None, tier: str | None, today: date) -> tuple:
    """Urgent first (sale within 7 days, or <= 1 adjournment left), then tier A before B before C before none, then the
    sale date. Past sales sort last."""
    days = (sale_date - today).days if sale_date else None
    urgent = days is not None and days >= 0 and (days <= URGENT_DAYS or (left is not None
                                                                         and left <= URGENT_ADJOURNMENTS_LEFT))
    rank = {"A": 0, "B": 1, "C": 2}.get(tier or "", 3)
    return (0 if urgent else 1, rank, sale_date or date.max)


def severity_for(sale_date: date | None, today: date | None = None) -> float:
    today = today or date.today()
    if sale_date is None:
        return 0.6
    days = (sale_date - today).days
    if days < 0:
        return 0.5
    if days <= 21:
        return 1.0
    if days <= 45:
        return 0.9
    if days <= 90:
        return 0.75
    return 0.6


# -- the agent ---------------------------------------------------------------------------------------
class SheriffSaleAgent(BaseAgent):
    name = "sheriff_sales"
    description = "Scrape every upcoming NJ sheriff sale on CivilView, match to MOD-IV parcels, create leads."

    def run(self, ctx: AgentContext) -> None:
        counties: list[str] = self.options.get("counties") or ctx.options.get("counties") or list(
            settings().markets.get("counties", []))
        if not (self.options.get("counties") or ctx.options.get("counties")):
            # counties whose sheriff sales we read (and tier) without making them a full market (Chapter 123 ratios on file)
            for extra in (settings().get("sheriff_sales") or {}).get("extra_counties", []) or []:
                if extra not in counties:
                    counties.append(str(extra))
        limit = self.options.get("limit")
        horizon_days = int(self.options.get("horizon_days", 180))
        workers = int(self.options.get("workers", 4))
        run_started = utcnow()
        # CivilView sessions are county-scoped (the server remembers the last county list opened), so
        # each county gets its own cookie jar; the per-host throttle is shared, so politeness holds.
        sessions: dict[str, PoliteSession] = {}
        gis = NJGISClient()
        today = date.today()

        # CivilView regenerates PropertyIds when its data refreshes (every ~30 min in business hours),
        # so each county is processed end to end — list, then that county's details immediately —
        # and an expired id is re-resolved from a fresh list by sheriff number.
        candidates: list[SaleListing] = []
        processed = 0
        for county in counties:
            cid = NJ_COUNTY_IDS.get(county)
            if cid is None:
                if county in NOT_ON_CIVILVIEW:
                    ctx.note(f"{county}: {NOT_ON_CIVILVIEW[county]}")
                else:
                    ctx.error(f"No CivilView id for county {county}")
                continue
            sessions[county] = PoliteSession(min_interval=1.0, cache_ttl_hours=10)
            listings = self._list_county(ctx, sessions[county], county)
            if listings is None:
                continue
            ctx.bump(f"listed_{county.lower()}", len(listings))
            self._close_signals(ctx, [l for l in listings if l.status and CLOSED_STATUS.search(l.status)])
            todo = [l for l in listings if not (l.status and CLOSED_STATUS.search(l.status))
                    and not (l.sale_date and (l.sale_date < today - timedelta(days=2)
                                              or l.sale_date > today + timedelta(days=horizon_days)))]
            todo.sort(key=lambda l: l.sale_date or date.max)
            if limit:
                todo = todo[: max(int(limit) - len(candidates), 0)]
            candidates.extend(todo)

            def fetch(listing: SaleListing) -> tuple[SaleListing, dict | None, str | None]:
                try:
                    listing.detail = self._fetch_detail(ctx, sessions[listing.county], listing)
                    return listing, self._match_parcel(gis, listing), None
                except Exception as exc:  # noqa: BLE001
                    return listing, None, f"{listing.county} {listing.sheriff_number}: {type(exc).__name__}: {exc}"

            # Detail pages + parcel matching overlap in a small pool (CivilView and ArcGIS are
            # different hosts; each is throttled separately). DB writes stay on this thread.
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for fut in as_completed([pool.submit(fetch, l) for l in todo]):
                    listing, feature, err = fut.result()
                    if err:
                        ctx.error(err)
                        continue
                    self._store(ctx, listing, feature)
                    ctx.checkpoint()  # short transactions: other agents write to the same DB in parallel
                    processed += 1
                    if processed % 25 == 0:
                        log.info("sheriff_sales: stored %d (%s)", processed, county)
            if limit and len(candidates) >= int(limit):
                break
        ctx.note(f"{len(candidates)} open sheriff sales within {horizon_days} days across {len(counties)} counties")
        if ctx.metrics.get("sheriff_no_ratio"):
            ctx.note(f"{ctx.metrics['sheriff_no_ratio']} sale(s) have no Chapter 123 ratio on file (no tier): "
                     "refresh config/streams/nj_chapter123_ratios.yaml")

        # Anything from these counties we didn't see this run and whose sale date passed is stale.
        stale = ctx.session.scalars(select(DistressSignal).where(
            DistressSignal.source == SOURCE, DistressSignal.active.is_(True),
            DistressSignal.last_seen_at < run_started,
            DistressSignal.scheduled_auction_date < today)).all()
        for sig in stale:
            if sig.raw_metadata_json.get("county") in counties:
                sig.active = False
                sig.status = sig.status or "no longer listed"
        ctx.metrics["stale_deactivated"] = len(stale)
        ctx.metrics["civilview_http"] = {c: h.stats_summary() for c, h in sessions.items()}
        ctx.metrics["njgis_http"] = gis.http.stats_summary()

    # -- helpers --------------------------------------------------------------------------------
    @staticmethod
    def _list_county(ctx: AgentContext, http: PoliteSession, county: str) -> list[SaleListing] | None:
        try:
            resp = http.get(f"{BASE}/Sales/SalesSearch", params={"countyId": NJ_COUNTY_IDS[county]}, cache=False)
        except FetchError as exc:
            ctx.error(f"{county}: list page failed: {exc}")
            return None
        return parse_list_page(resp.text, county)

    def _fetch_detail(self, ctx: AgentContext, http: PoliteSession, listing: SaleListing) -> dict:
        if not listing.detail_url:
            return {}
        detail = parse_detail_page(http.get(listing.detail_url).text)
        if not detail:   # a cached error page or a brief session hiccup: fetch fresh
            detail = parse_detail_page(http.get(listing.detail_url, cache=False).text)
        if not detail:   # PropertyId expired (site data refresh): re-list the county, find our sheriff #
            fresh = {l.sheriff_number: l.property_id for l in (self._list_county(ctx, http, listing.county) or [])}
            if fresh.get(listing.sheriff_number):
                listing.property_id = fresh[listing.sheriff_number]
                detail = parse_detail_page(http.get(listing.detail_url, cache=False).text)
                ctx.bump("detail_ids_refreshed")
        if not detail:
            ctx.bump("details_missing")
        return detail

    def _match_parcel(self, gis: NJGISClient, listing: SaleListing) -> dict | None:
        d = listing.detail or {}
        address = d.get("address") or listing.address
        munis = list(gis.municipalities(listing.county).keys())
        city_names = sorted({w for m in munis for w in [m, re.sub(r"\s+(TWP|CITY|BORO|TOWN|VILLAGE)$", "", m)]},
                            key=len, reverse=True)
        parsed = parse_one_line_address(address, known_cities=city_names)
        if parsed:
            d["parsed_city"] = parsed.city
        mun = None
        for hint in (d.get("municipality_hint"), parsed.city if parsed else None):
            if hint:
                mun = gis.resolve_municipality(listing.county, hint)
                if mun:
                    break
        block_lot = d.get("block_lot")
        if mun and block_lot:
            feature = gis.find_parcel(mun[1], block_lot[0], block_lot[1])
            if feature:
                return feature
        street = parsed.street if parsed else address
        if street:
            feature = gis.find_by_address(listing.county, street, mun[1] if mun else None)
            if feature:
                return feature
        return None

    def _close_signals(self, ctx: AgentContext, closed: list[SaleListing]) -> None:
        for l in closed:
            sig = ctx.session.scalar(select(DistressSignal).where(
                DistressSignal.signal_type == SignalType.SHERIFF_SALE, DistressSignal.source == SOURCE,
                DistressSignal.source_ref == f"{l.county}:{l.sheriff_number}"))
            if sig and sig.active:
                sig.active = False
                sig.status = l.status
                ctx.records_updated += 1

    def _store(self, ctx: AgentContext, listing: SaleListing, feature: dict | None) -> None:
        d = listing.detail or {}
        address = d.get("address") or listing.address
        parsed = parse_one_line_address(address)
        if feature:
            data = feature_to_property(feature)
        else:
            street = parsed.street if parsed else address
            data = {
                "parcel_id": f"{listing.county.upper()}-UNMATCHED-{re.sub(r'[^A-Z0-9]+', '-', normalize_street(street))}",
                "county": listing.county,
                "street_address": street,
            }
            ctx.bump("parcel_unmatched")
        data["county"] = listing.county
        if parsed:
            data["city"] = (d.get("parsed_city") or parsed.city).title()
            if feature and data.get("municipality") and not data["city"].upper().endswith(muni_base(data["municipality"])):
                # Without the town list the street/city boundary is ambiguous; trust the matched parcel's town.
                data["city"] = data["city"] if d.get("parsed_city") else muni_base(data["municipality"]).title()
            data["zip_code"] = parsed.zip
        if not data.get("street_address") and parsed:
            data["street_address"] = parsed.street
        owner = first_defendant(listing.defendant)
        prop, created = upsert_property(ctx.session, data, source=SOURCE)
        if owner and (not prop.owner_name or prop.owner_name_source == "sheriff_defendant"):
            prop.owner_name = owner
            prop.owner_name_source = "sheriff_defendant"
        ctx.records_processed += 1
        if created:
            ctx.bump("properties_created")

        sale_date = d.get("sale_date") or listing.sale_date
        status = d.get("current_status") or listing.status or "Scheduled"
        on_hold = bool(ON_HOLD_STATUS.search(status or ""))
        meta = {
            "county": listing.county, "sheriff_number": listing.sheriff_number, "address": address,
            "upset_amount": d.get("upset_amount"), "judgment_amount": d.get("judgment_amount"),
            "payoff_estimate": d.get("payoff_estimate"), "prior_liens": d.get("prior_liens"),
            "occupancy": d.get("occupancy"), "status_history": d.get("status_history"),
            "adjournments_total": d.get("adjournments_total", 0),
            "defendant_adjournments": d.get("defendant_adjournments", 0),
            "plaintiff_adjournments": d.get("plaintiff_adjournments", 0),
            "attorney": d.get("attorney"), "attorney_phone": d.get("attorney_phone"),
            "block_lot": d.get("block_lot"), "on_hold": on_hold,
            "parcel_matched": feature is not None,
            "detail_url_at_scrape": listing.detail_url,
        }
        # equity tier + FRFPA queue + adjournments left (new keys only: the other streams read the keys above)
        tier = assess_sale(
            net_value=prop.assessed_total, mun_code=prop.mun_code, payoff=d.get("payoff_estimate"),
            prior_liens=d.get("prior_liens"), bldg_desc=prop.building_desc, address=address,
            occupancy=d.get("occupancy"), absentee=prop.is_absentee,
            adjournments_used=d.get("adjournments_total", 0))
        meta.update(tier)
        ctx.bump(f"sheriff_tier_{(tier['tier'] or 'none').lower()}")
        if "no_ratio" in tier["tier_flags"]:
            ctx.bump("sheriff_no_ratio")
        _, sig_created = upsert_signal(
            ctx.session, prop, signal_type=SignalType.SHERIFF_SALE, source=SOURCE,
            source_ref=f"{listing.county}:{listing.sheriff_number}",
            severity_weight=severity_for(sale_date), scheduled_auction_date=sale_date,
            amount_owed=d.get("payoff_estimate") or d.get("upset_amount") or d.get("judgment_amount"),
            plaintiff_or_lienholder=listing.plaintiff[:300], defendant=listing.defendant[:300],
            case_number=d.get("court_case"), status=status,
            source_url=f"{BASE}/Sales/SalesSearch?countyId={NJ_COUNTY_IDS[listing.county]}",
            raw_metadata_json=meta, active=True)
        if sig_created:
            ctx.bump("signals_created")
        if d.get("occupancy") == "VACANT":
            upsert_signal(ctx.session, prop, signal_type=SignalType.VACANT, source=SOURCE,
                          source_ref=f"{listing.county}:{listing.sheriff_number}:vacant",
                          severity_weight=0.7, source_url=listing.detail_url,
                          raw_metadata_json={"evidence": "sheriff sale occupancy: VACANT"}, active=True)
        if is_estate_defendant(listing.defendant):
            prop.is_estate_owned = True
            upsert_signal(ctx.session, prop, signal_type=SignalType.ESTATE_OWNER, source=SOURCE,
                          source_ref=f"{listing.county}:{listing.sheriff_number}:estate",
                          severity_weight=0.8, source_url=listing.detail_url, defendant=listing.defendant[:300],
                          raw_metadata_json={"evidence": f"sheriff sale defendant: {listing.defendant}"},
                          active=True)
            ctx.bump("estate_foreclosures")
        _, lead_created = ensure_lead(ctx.session, prop, primary_source="sheriff_sale", contact_name=owner)
        if lead_created:
            ctx.new_leads_found += 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--county", action="append", help="County name (repeatable). Default: the 7 priority counties.")
    parser.add_argument("--limit", type=int, help="Max listings to process (nearest sale dates first)")
    parser.add_argument("--horizon-days", type=int, default=180)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run = SheriffSaleAgent(counties=args.county, limit=args.limit, horizon_days=args.horizon_days).execute()
    print(f"{run.agent_name}: {run.status} processed={run.records_processed} new_leads={run.new_leads_found} "
          f"errors={run.error_count} metrics={ {k: v for k, v in run.metrics_json.items() if 'http' not in k} }")
    for e in (run.errors or [])[:10]:
        print("  error:", e)


if __name__ == "__main__":
    main()
