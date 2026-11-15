"""Living area and rents from the listing's own words (2026-11-14, the operator: "several warm deals stall because the
tax record has no square footage; when an agent says 'send your offer' we should already have it").

The firm number needs the living area on record (`offer_math.certainty_issues`). Realtor.com's structured field
already fills `Property.sqft` at harvest (`stale_listing_distress_agent`, source "listing") and the subject lookup
("realtor_record"); this reads what the listing agent wrote when that field is empty: "approx. 2,400 sq ft",
"1,850 SF of living space", "each unit is 1,100 square feet" (x the units). Only a figure the listing states is used:
never a lot, yard, garage, basement or commercial area, never an estimate from the assessment (a guessed size is what
the certainty check exists to stop). Rents ("$2,600/mo", "total rent $4,700", "gross income $56,400/yr") are kept on
the listing row for the call scripts, the clone score and the two-option tenant answer.

`enrich(session)` saves the stated area as `Property.sqft` (`sqft_source` "listing_text") on listed leads that have
none, flags the valuation for a live re-value (`revalue`, which `offer_math.trickle` works through fixers first), and stores `{"sqft", "unit_sqft", "rents", "rent_total"}` in `Listing.raw_json["parsed"]`.
"""
from __future__ import annotations

import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from db.models import Listing, Property

_NUM = r"(\d{1,2},\d{3}|\d{3,5})"
_UNIT = r"(?:sq\.?\s*f(?:ee)?t\.?|sq\.?\s*ft\.?|sqft|square\s+f(?:ee|oo)t|s\.?f\.?)(?![a-z])"
AREA = re.compile(rf"(?i)(?:approx(?:imately|\.)?\s*|about\s+|over\s+|\+/-\s*|~\s*)?{_NUM}\s*\+?/?-?\s*{_UNIT}")
# what a nearby word says the number measures: anything but the house's living area is skipped
NOT_LIVING = re.compile(r"(?i)\b(lot|land|yard|acre|acres|garage|basement|attic|deck|patio|warehouse|retail|office|"
                        r"commercial|store|storage|shed|barn|parking|driveway|pool|building\s+lot|plus|additional)\b")
EACH_UNIT = re.compile(r"(?i)\b(each|per)\s+(unit|apartment|apt|floor|side)\b")
LIVING = re.compile(r"(?i)\b(living|interior|home|house|total|finished|heated|gla|above\s+grade)\b")

RENT = re.compile(r"(?i)\$\s?(\d{1,2},\d{3}|\d{3,4})(?:\.\d{2})?\s*(?:/|per\s+|a\s+)?\s*(?:mo\b|mos\b|month\b|monthly\b)")
RENT_AFTER = re.compile(r"(?i)\brents?\s+(?:for|of|at|is|are)?\s*\$\s?(\d{1,2},\d{3}|\d{3,4})\b(?!\s*(?:/|per\s+)?\s*(?:yr|year|annual))")
RENT_TOTAL = re.compile(r"(?i)\btotal\s+(?:monthly\s+)?(?:rent|rents|rental\s+income|income)\s*(?:of|is|:)?\s*\$\s?"
                        r"(\d{1,2},\d{3}|\d{3,4})\b")
GROSS_YEAR = re.compile(r"(?i)\b(?:gross|annual|yearly)\s+(?:annual\s+)?(?:rent|rents|rental\s+income|income)\s*"
                        r"(?:of|is|:)?\s*\$\s?(\d{2,3},\d{3}|\d{5,6})\b")


def _n(s: str) -> int:
    return int(s.replace(",", ""))


def living_area(text: str | None, units: int = 1) -> tuple[int | None, int | None]:
    """(total living area, per-unit area) the listing states, or (None, None). A per-unit figure ("each unit is 1,100
    sq ft") is multiplied by the units; several plain figures keep the one a living word sits next to, else the
    largest that passes (a bedroom's size is never larger than the house's)."""
    if not text:
        return None, None
    units = max(int(units or 1), 1)
    best: tuple[int, int] | None = None                         # (rank, sqft)
    per_unit: int | None = None
    for m in AREA.finditer(text):
        val = _n(m.group(1))
        # the words around the number, inside its own sentence ("5,000 sq ft lot" is a lot; "... sq ft. Lot 50x100"
        # is a new sentence)
        before = re.split(r"[.;!]\s", text[max(0, m.start() - 40):m.start()])[-1]
        after = re.split(r"[.;!]\s|,", text[m.end():m.end() + 25])[0]
        near = before[-30:] + " " + after
        if NOT_LIVING.search(near):
            continue
        if EACH_UNIT.search(before + " " + after):
            if 350 <= val <= 3000 and units > 1:
                per_unit = val
            continue
        if not 450 <= val <= 9000:
            continue
        rank = 2 if LIVING.search(near) else 1
        if best is None or (rank, val) > best:
            best = (rank, val)
    if per_unit and (best is None or best[1] < per_unit * units * 0.8):
        return per_unit * units, per_unit
    return (best[1] if best else None), per_unit


def rents(text: str | None) -> tuple[list[int], int | None]:
    """(monthly rents the listing states, the stated or summed monthly total)."""
    if not text:
        return [], None
    found: list[int] = []
    for m in list(RENT.finditer(text)) + list(RENT_AFTER.finditer(text)):
        v = _n(m.group(1))
        if 400 <= v <= 9000 and v not in found:
            found.append(v)
    total = None
    m = RENT_TOTAL.search(text)
    if m and 400 <= _n(m.group(1)) <= 30000:
        total = _n(m.group(1))
    m = GROSS_YEAR.search(text)
    if total is None and m and 6000 <= _n(m.group(1)) <= 400000:
        total = round(_n(m.group(1)) / 12)
    if total is None and len(found) >= 2:
        total = sum(found)
    elif total is None and len(found) == 1:
        total = found[0]
    found = [v for v in found if v != total or len(found) == 1]
    return found, total


_WORD_N = {"two": 2, "three": 3, "four": 4, "2": 2, "3": 3, "4": 4}
UNITS = re.compile(r"(?i)\b(two|three|four|[234])[- ]?(?:family|fam\b|unit(?:s)?\s+(?:home|house|building|property|"
                   r"multi)|units?\b(?=[^.]{0,20}\b(?:rent|tenant|income|investment)))")
UNITS_NAME = re.compile(r"(?i)\b(duplex|triplex|fourplex|four-plex|quadplex|4-plex|3-plex|2-plex)\b")
_NAME_N = {"duplex": 2, "2-plex": 2, "triplex": 3, "3-plex": 3, "fourplex": 4, "four-plex": 4, "quadplex": 4, "4-plex": 4}


def units_stated(text: str | None) -> int | None:
    """A 2-4 family the listing names ("legal 2-family", "triplex", "3 unit building"); None when it doesn't say."""
    if not text:
        return None
    m = UNITS.search(text)
    if m:
        return _WORD_N.get(m.group(1).lower())
    m = UNITS_NAME.search(text)
    return _NAME_N.get(m.group(1).lower()) if m else None


# Annual property taxes the listing states (2026-11-15 tri-state: Pennsylvania and New York have no MOD-IV, so the
# listing is where the tax bill comes from): "Taxes: $6,432", "annual taxes $8,120/yr", "RE taxes approx $5,900".
# A monthly figure ("taxes $450/mo") is x12; anything outside $300-$80,000 a year is ignored.
TAXES = re.compile(r"(?i)\b(?:annual\s+|yearly\s+|real\s+estate\s+|property\s+|re\s+|county\s*(?:&|and)\s*school\s+)*"
                   r"tax(?:es)?\s*(?:are|is|of|:|=|-)?\s*(?:only\s+|approx(?:imately|\.)?\s*|about\s+|~\s*)?\$\s?"
                   r"(\d{1,2},\d{3}|\d{3,5})(?:\.\d{2})?\s*(?:(/|per\s+|a\s+)\s*(mo|month|yr|year|annually))?")


def taxes_stated(text: str | None) -> float | None:
    """The annual property tax a listing's description states, or None."""
    if not text:
        return None
    for m in TAXES.finditer(text):
        before = text[max(0, m.start() - 20):m.start()].lower()
        if re.search(r"(transfer|sales|income|mansion|school\s+district\s+of)\s*$", before):
            continue
        val = float(_n(m.group(1)))
        if (m.group(3) or "").lower().startswith("mo"):
            val *= 12
        if 300 <= val <= 80000:
            return val
    return None


def payload_taxes(listing: Listing | None) -> float | None:
    """The latest annual tax in the listing's Realtor.com payload (homeharvest `tax`), stored at harvest."""
    if listing is None:
        return None
    raw = listing.raw_json or {}
    try:
        val = float(raw.get("tax") or 0)
    except (TypeError, ValueError):
        return None
    return val if 300 <= val <= 80000 else None


def parsed(listing: Listing | None) -> dict[str, Any]:
    return dict((listing.raw_json or {}).get("parsed") or {}) if listing is not None else {}


def enrich(session: Session, *, limit: int | None = 400) -> dict[str, int]:
    """Read the stated area, rents and unit count of live listings; save the area on properties that have none. Counts
    only. `limit=None` reads every live listing (the backfill, desk task `facts`, and the morning refresh)."""
    from sqlalchemy import or_

    from db.models import DistressSignal
    out = {"listings_read": 0, "sqft_found": 0, "rents_found": 0, "units_found": 0, "taxes_found": 0}
    live = or_(Listing.status.is_(None), Listing.status.in_(("for_sale", "active")))
    # 2026-11-14: harvested listings carry no property_id; the house is the one whose live STALE_LISTING /
    # ACTIVE_LISTING signal names the listing (offer_math.listing_for). Before this, enrich read 0 listings in the cloud.
    q = (select(DistressSignal.property_id, Listing).join(Listing, Listing.source_ref == DistressSignal.source_ref)
         .where(DistressSignal.active.is_(True), DistressSignal.signal_type.in_(("STALE_LISTING", "ACTIVE_LISTING")),
                Listing.description.is_not(None), live).order_by(Listing.last_seen_at.desc()))
    direct = (select(Listing.property_id, Listing).where(Listing.property_id.is_not(None), Listing.description.is_not(None),
                                                         live).order_by(Listing.last_seen_at.desc()))
    pairs, seen = [], set()
    for pid, lst in [*session.execute(q).all(), *session.execute(direct).all()]:
        if lst.id in seen or pid is None:
            continue
        seen.add(lst.id)
        pairs.append((pid, lst))
    if limit:
        pairs = pairs[:limit]
    for pid, lst in pairs:
        prop = session.get(Property, pid)
        if prop is None:
            continue
        units = int(prop.dwellings or 1)
        area, unit_area = living_area(lst.description, units)
        rr, total = rents(lst.description)
        data = parsed(lst)
        units_text = units_stated(lst.description)
        tax = payload_taxes(lst) or taxes_stated(lst.description)
        new = {"sqft": area, "unit_sqft": unit_area, "rents": rr, "rent_total": total, "units": units_text}
        if tax:
            new["taxes"] = tax
        out["listings_read"] += 1
        if new != {k: data.get(k) for k in new}:
            lst.raw_json = {**(lst.raw_json or {}), "parsed": new}
        if total:
            out["rents_found"] += 1
        if units_text:
            out["units_found"] += 1
        if tax and not prop.annual_taxes:
            # outside NJ there is no MOD-IV tax bill: the listing's stated / payload tax feeds the buyer's holding cost
            prop.annual_taxes = tax
            prop.raw_json = {**(prop.raw_json or {}), "annual_taxes_source": "listing"}
            out["taxes_found"] += 1
            v = prop.current_valuation
            if v is not None:
                v.assumptions_json = {**(v.assumptions_json or {}), "reprice": "stated annual taxes"}
        if area and not prop.sqft and not lst.sqft:
            prop.sqft, prop.sqft_source = int(area), "listing_text"
            out["sqft_found"] += 1
            v = prop.current_valuation
            if v is not None:
                # re-value live with the stated area (offer_math.trickle works through these, fixers first); not the
                # comps flag, which would hold the house in pre-flight until the re-value ran
                v.assumptions_json = {**(v.assumptions_json or {}), "revalue": "stated living area"}
    session.flush()
    return out
