"""The four batch jobs of engine/ai_batch.py: prompt, output schema, which items, and how an answer is written back.

Every answer is data, never an instruction, and every number Claude reads out of a listing is kept only when the
listing text itself contains it (`ai_batch.number_in_text`). Everything written here can only make the desk more
careful or more specific: a comp audit drops comps or caps the ARV lower, never raises it; an opener is used only if it
passes every copy rule again at send time; a partner opener never carries an address or a house price.
"""
from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from core.states import state_for_zip
from core.text import postal_title
from db.models import (CompAIAudit, Contact, ContactType, DistressSignal, FirmTarget, Lead, ListingAIInsight, Listing,
                       PartnerAIProfile, Property, SignalType, utcnow)
from engine import ai_batch as ab

LIVE = ("for_sale", "active")
RED_FLAGS = ["leased_solar", "buried_oil_tank", "uncooperative_tenant", "rent_control_locked", "structural_foundation",
             "mold_water_damage", "hoa_restrictions", "municipal_violations"]
# the ones that make a firm number unsafe until the agent confirms them (offer_math.certainty_issues)
HARD_FLAGS = {"leased_solar", "structural_foundation", "rent_control_locked", "uncooperative_tenant"}
MOTIVATION = ["estate_probate", "relocation", "back_on_market", "bring_all_offers", "vacant", "tired_landlord",
              "below_market_rents", "price_reduced", "cash_only", "as_is"]
SCOPES = ["turnkey", "light_cosmetic", "medium_rehab", "heavy_gut", "structural_teardown", "unknown"]


def _money(x: Any) -> str:
    try:
        return f"${float(x):,.0f}"
    except (TypeError, ValueError):
        return "unknown"


def _live_listing_rows(session: Session) -> list[tuple[int | None, Listing]]:
    """(property id, listing) for every live listing an active listing signal points at, newest first; then listings
    tied to a property directly."""
    q = (select(DistressSignal.property_id, Listing).join(Listing, Listing.source_ref == DistressSignal.source_ref)
         .where(DistressSignal.active.is_(True),
                DistressSignal.signal_type.in_((SignalType.STALE_LISTING, SignalType.ACTIVE_LISTING)),
                or_(Listing.status.is_(None), Listing.status.in_(LIVE)))
         .order_by(Listing.last_seen_at.desc()))
    seen, out = set(), []
    for pid, lst in session.execute(q).all():
        if lst.id not in seen:
            seen.add(lst.id)
            out.append((pid, lst))
    return out


# -- A: listing insights ------------------------------------------------------------------------------------------------
A_SYSTEM = (
    "You read one residential real estate listing from New Jersey, Pennsylvania or New York for a cash investor who "
    "buys houses that need work. Return only what the listing text and facts state or clearly imply. Never invent a "
    "number: use 0 for any number the listing does not state.\n"
    "rehab_scope: turnkey (renovated / move-in ready), light_cosmetic (paint, floors, fixtures), medium_rehab (kitchen "
    "and baths, systems), heavy_gut (full gut), structural_teardown (structural problems, teardown, value in the land), "
    "unknown (the text doesn't say).\n"
    "rehab_psf_factor: how this listing's work compares with a typical medium rehab per square foot (1.0 = typical; "
    "0.5 light; 1.6 heavy gut; 2.0 structural). Use 1.0 when unknown.\n"
    "red_flags: only flags the text supports: leased_solar (solar panels on a lease / PPA), buried_oil_tank (an "
    "underground or oil tank, not 'tank removed'), uncooperative_tenant (tenant won't allow showings, eviction, tenant "
    "in court), rent_control_locked (rent control / rent-stabilized units), structural_foundation (foundation, "
    "structural, sinking, cracked beams), mold_water_damage (mold, water damage, flooding), hoa_restrictions (HOA rental "
    "or investor restrictions), municipal_violations (code violations, open permits, condemned).\n"
    "motivation_signals and ai_motivation_score (0-100): how urgent the seller looks (estate / probate, relocation, back "
    "on market, bring all offers, vacant, tired landlord, below-market rents, price reduced, cash only, as-is). 50 = "
    "ordinary listing.\n"
    "verified_units / verified_sqft / verified_monthly_rent: the number of units, the total living area and the total "
    "monthly rent exactly as the listing states them (0 if not stated). market_rent_estimate: your rough total monthly "
    "market rent for all units (0 if you can't tell). can_deliver_vacant: yes / no / unknown. summary: one plain "
    "sentence of at most 25 words about condition and occupancy.")
A_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "rehab_scope": {"type": "string", "enum": SCOPES},
        "rehab_psf_factor": {"type": "number"},
        "red_flags": {"type": "array", "items": {"type": "string", "enum": RED_FLAGS}},
        "motivation_signals": {"type": "array", "items": {"type": "string", "enum": MOTIVATION}},
        "ai_motivation_score": {"type": "integer"},
        "verified_units": {"type": "integer"},
        "verified_sqft": {"type": "integer"},
        "verified_monthly_rent": {"type": "integer"},
        "market_rent_estimate": {"type": "integer"},
        "can_deliver_vacant": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "summary": {"type": "string"}},
    "required": ["rehab_scope", "rehab_psf_factor", "red_flags", "motivation_signals", "ai_motivation_score",
                 "verified_units", "verified_sqft", "verified_monthly_rent", "market_rent_estimate",
                 "can_deliver_vacant", "summary"]}


def listing_block(lst: Listing) -> str:
    st = state_for_zip(lst.zip_code) or "NJ"
    cut = "yes" if lst.price_reduced else "no"
    return (f"State: {st}  Town: {lst.city or ''}  ZIP: {lst.zip_code or ''}\n"
            f"Type: {lst.property_type or 'unknown'}  Beds: {lst.beds or '?'}  Baths: {lst.baths or '?'}  "
            f"Living area (structured field): {lst.sqft or 'not given'}  Year built: {lst.year_built or '?'}\n"
            f"List price: {_money(lst.list_price)}  Days on market: {lst.days_on_market or '?'}  Price cut: {cut}\n"
            f"Listing description:\n\"\"\"\n{(lst.description or '').strip()}\n\"\"\"")


def a_select(session: Session, limit: int, busy: set[str]) -> list[tuple[str, str]]:
    lo, hi = (float(x) for x in (ab.job_cfg("A").get("price_band") or [180000, 900000]))
    have = set(session.scalars(select(ListingAIInsight.listing_id)))
    out = []
    for _pid, lst in _live_listing_rows(session):
        key = f"L{lst.id}"
        if lst.id in have or key in busy or not (lst.description or "").strip() or not lst.list_price \
                or not lo <= float(lst.list_price) <= hi:
            continue
        out.append((key, listing_block(lst)))
        if len(out) >= limit:
            break
    return out


def _int(x: Any) -> int:
    try:
        return max(int(x or 0), 0)
    except (TypeError, ValueError):
        return 0


def a_apply(session: Session, key: str, data: dict[str, Any]) -> str:
    lst = session.get(Listing, int(key[1:]))
    if lst is None:
        return "rejected: listing gone"
    text = lst.description or ""
    pid = lst.property_id or session.scalar(select(DistressSignal.property_id).where(
        DistressSignal.source_ref == lst.source_ref, DistressSignal.active.is_(True)).limit(1))
    sqft = _int(data.get("verified_sqft"))
    sqft = sqft if 350 <= sqft <= 12000 and ab.number_in_text(sqft, text) else None
    rent = _int(data.get("verified_monthly_rent"))
    rent = rent if 300 <= rent <= 40000 and ab.number_in_text(rent, text) else None
    units = _int(data.get("verified_units"))
    from engine.listing_facts import units_stated
    unit_words = re.search(r"(?i)\b(unit|family|plex|apartment|apt)s?\b", text)
    units = units if 1 <= units <= 12 and (units_stated(text) == units or (unit_words and units >= 2)) else None
    flags = [f for f in (data.get("red_flags") or []) if f in RED_FLAGS]
    signals = [m for m in (data.get("motivation_signals") or []) if m in MOTIVATION]
    scope = data.get("rehab_scope") if data.get("rehab_scope") in SCOPES else "unknown"
    factor = data.get("rehab_psf_factor")
    try:
        factor = min(max(float(factor), 0.3), 2.5)
    except (TypeError, ValueError):
        factor = 1.0
    row = session.scalar(select(ListingAIInsight).where(ListingAIInsight.listing_id == lst.id))
    if row is None:
        row = ListingAIInsight(listing_id=lst.id)
        session.add(row)
    row.property_id, row.desc_hash, row.model = pid, ab.desc_hash(text), ab.model()
    row.rehab_scope, row.rehab_psf_factor = scope, round(factor, 2)
    row.red_flags_json, row.motivation_signals_json = flags, signals
    row.ai_motivation_score = min(_int(data.get("ai_motivation_score")), 100)
    row.verified_units, row.verified_sqft, row.verified_monthly_rent = units, sqft, rent
    row.market_rent_estimate = _int(data.get("market_rent_estimate")) or None
    row.can_deliver_vacant = data.get("can_deliver_vacant") if data.get("can_deliver_vacant") in ("yes", "no",
                                                                                                "unknown") else None
    row.summary = str(data.get("summary") or "")[:300]
    if pid and sqft:
        prop = session.get(Property, pid)
        if prop is not None and not prop.sqft and not lst.sqft:
            # the living area the listing states (checked against its own text): queued for the live re-value
            prop.sqft, prop.sqft_source = sqft, "listing_ai"
            v = prop.current_valuation
            if v is not None:
                v.assumptions_json = {**(v.assumptions_json or {}), "revalue": "AI-read living area"}
    session.flush()
    return "done"


def insight_for(session: Session, lead: Lead) -> ListingAIInsight | None:
    from engine.offer_math import listing_for
    lst = listing_for(session, lead) if lead is not None else None
    if lst is None:
        return None
    return session.scalar(select(ListingAIInsight).where(ListingAIInsight.listing_id == lst.id))


# -- B: comp audit ------------------------------------------------------------------------------------------------------
B_SYSTEM = (
    "You audit the comparable sales behind an after-repair value (ARV) for a cash investor in New Jersey, Pennsylvania "
    "or New York. For each comp decide whether it fairly represents the subject house once fixed up: drop comps from a "
    "different town or market across a border that matters (for example Ocean Grove vs Asbury Park), a different unit "
    "count (1-family vs 2-4 family), a condo or townhouse for a detached house (or the reverse), a much larger or "
    "smaller house, or a sale too far away or too old to compare. Renovated sales are the right comps for an ARV; "
    "distressed sales are not. Then give ai_verified_arv: the ARV the kept comps support for the subject after a "
    "standard renovation (0 if fewer than 3 comps are usable), and ai_comp_confidence (0-100) in that number. Be "
    "conservative: when unsure, keep the lower value. note: at most 30 plain words.")
B_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "comp_checks": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "properties": {"id": {"type": "integer"}, "keep": {"type": "boolean"},
                           "reason": {"type": "string", "enum": [
                               "ok", "different_town_or_market", "different_unit_count", "condo_vs_house",
                               "renovated_vs_distressed_mismatch", "size_mismatch", "too_far", "too_old", "other"]}},
            "required": ["id", "keep", "reason"]}},
        "ai_verified_arv": {"type": "integer"},
        "ai_comp_confidence": {"type": "integer"},
        "note": {"type": "string"}},
    "required": ["comp_checks", "ai_verified_arv", "ai_comp_confidence", "note"]}


HARMFUL = {"different_town_or_market", "different_unit_count", "condo_vs_house", "size_mismatch", "too_far"}


def b_text(session: Session, lead: Lead) -> str | None:
    from engine.underwriter import asking_price
    p = lead.property
    v = p.current_valuation if p is not None else None
    comps = list((v.comps_json or []) if v else [])
    if v is None or len(comps) < 3 or not v.arv_estimate:
        return None
    from engine.offer_math import listing_text
    from core.states import property_state
    desc = listing_text(session, lead)
    lines = [f"Subject: {postal_title(p.street_address)}, {postal_title(p.city or p.municipality)}, "
             f"{property_state(p)} {p.zip_code or ''} ({p.county} County)",
             f"Units: {p.dwellings or 1}  Beds: {p.beds or '?'}  Baths: {p.baths or '?'}  Living area: {p.sqft or '?'} "
             f"sq ft  Built: {p.year_built or '?'}  Ask: {_money(asking_price(p))}",
             f"Current ARV: {_money(v.arv_estimate)}",
             "Listing says: " + (re.sub(r"\s+", " ", desc)[:900] if desc else "(no description)"),
             "Comps (id | address | town | sold price | sold date | sq ft | beds | units | type | year | miles | "
             "bucket):"]
    for i, c in enumerate(comps[:25], 1):
        lines.append(" | ".join(str(x) for x in (
            i, c.get("address") or "?", c.get("municipality") or "?", _money(c.get("sold_price")),
            (c.get("sold_date") or "?")[:7], c.get("sqft") or "?", c.get("beds") or "?", c.get("units") or "?",
            c.get("property_type") or "?", c.get("year_built") or "?", c.get("distance_mi") or "?",
            c.get("bucket") or "?")))
    return "\n".join(lines)


def b_select(session: Session, limit: int, busy: set[str]) -> list[tuple[str, str]]:
    done = set(session.scalars(select(CompAIAudit.property_id)))
    out = []
    for lid in ab.lead_scope(session, "B"):
        lead = session.get(Lead, lid)
        if lead is None or lead.property_id in done or f"P{lead.property_id}" in busy:
            continue
        text = b_text(session, lead)
        if text:
            out.append((f"P{lead.property_id}", text))
        if len(out) >= limit:
            break
    return out


def b_apply(session: Session, key: str, data: dict[str, Any]) -> str:
    prop = session.get(Property, int(key[1:]))
    v = prop.current_valuation if prop is not None else None
    if v is None:
        return "rejected: no valuation"
    n = len(v.comps_json or [])
    checks = [c for c in (data.get("comp_checks") or []) if isinstance(c, dict) and 1 <= _int(c.get("id")) <= n]
    bad = sorted({_int(c["id"]) for c in checks if c.get("keep") is False})
    arv = float(_int(data.get("ai_verified_arv")))
    conf = min(_int(data.get("ai_comp_confidence")), 100)
    row = session.scalar(select(CompAIAudit).where(CompAIAudit.property_id == prop.id))
    if row is None:
        row = CompAIAudit(property_id=prop.id)
        session.add(row)
    row.valuation_id, row.model, row.ai_verified_arv, row.ai_comp_confidence = v.id, ab.model(), arv or None, conf
    row.bad_comp_ids_json, row.checks_json, row.note = bad, checks[:30], str(data.get("note") or "")[:300]
    a = dict(v.assumptions_json or {})
    a["ai_comp_audit"] = {"confidence": conf, "arv": arv or None, "dropped": len(bad), "of": n,
                          "reasons": sorted({str(c.get("reason")) for c in checks if c.get("keep") is False})}
    applied = "kept"
    # never raises the price: a lower ARV the kept comps support (confident) caps the next re-price
    if arv and conf >= int(ab.job_cfg("B").get("cap_confidence", 60)) and arv < 0.95 * float(v.arv_estimate):
        a["ai_arv_cap"] = arv
        applied = "arv_capped"
    # a distressed or old sale only pulls the value down (the safe side); a comp from another town / unit count /
    # product / size / distance can push it up: half of those = re-value live with fresh comps, HOLD meanwhile
    harmful = {_int(c["id"]) for c in checks if c.get("keep") is False and c.get("reason") in HARMFUL}
    if n and (len(harmful) * 2 >= n or n - len(harmful) < 3):
        a["comps_need_refresh"] = max(len(harmful), 1)    # preflight prints it as a count
        applied = "refresh" if applied == "kept" else applied + "+refresh"
    v.assumptions_json = a
    row.applied = applied
    session.flush()
    if "arv_capped" in applied:
        from engine.underwriter import reprice
        reprice(session, prop)
    return "done"


# -- C: pre-written openers ---------------------------------------------------------------------------------------------
C_SYSTEM = (
    "You write the body of a first e-mail from a real estate investor to a listing agent. The code adds the greeting "
    "and the signature: write only the body. Exactly two short sentences, at most 40 words in all, plain and friendly, "
    "the way a person types. One sentence mentions ONE specific, natural detail from the listing (for example both "
    "units' leases, the estate, the as-is sale, the lot, the garage, the time on the market) phrased as genuine "
    "interest or a question, and names the street address exactly as given (number and street, no town needed). The "
    "other sentence asks whether the house is still available, ending with the availability phrase you are given. "
    "Rules: no price or dollar amount, no offer, no flattery, no exclamation marks, "
    "no em dashes, no markdown. Never say 'opportunity', 'excited', 'I hope', 'off-market', 'cash buyer', 'partner', "
    "'investment group', 'proof of funds', and never mention school, class, students or a campus. Don't claim anything "
    "about yourself beyond being an investor. Return the body and the detail you used.")
C_SCHEMA = {"type": "object", "additionalProperties": False,
            "properties": {"opener": {"type": "string"}, "detail_used": {"type": "string"}},
            "required": ["opener", "detail_used"]}
_BANNED = re.compile(r"(?i)\$|\b\d{3},\d{3}\b|\b\d{3}k\b|\boff[- ]market\b|\bcash buyers?\b|\bpartners?\b|"
                     r"investment group|proof of funds|\bschool\b|\bstudents?\b|\bcampus\b|\blecture|!|—|\*\*|"
                     r"\bopportunit|\bexcited\b|\bi hope\b|\bguarantee")


def valid_opener(text: str | None, state: str = "NJ", street: str | None = None) -> str | None:
    """The opener body if it still passes every copy rule (two sentences, <= 45 words, asks if it's available, names
    the house number, no price, no banned words, the state's own wording), else None. Checked when written and again
    at send time."""
    from engine import human_copy as hc
    t = re.sub(r"\s+", " ", (text or "")).strip()
    t = re.sub(r"^(hi|hello|hey)\b[^,]{0,30},\s*", "", t, flags=re.I)
    if not t or len(t.split()) > 45 or not t.endswith("?"):
        return None
    sentences = [s for s in re.split(r"(?<=[.?])\s+(?=[A-Z])", t) if s.strip()]
    if not 1 <= len(sentences) <= 2:
        return None
    if not re.search(r"(?i)\b(available|still on the market)\b", t) or _BANNED.search(t):
        return None
    if state != "NJ" and re.search(r"(?i)attorney review", t):
        return None
    number = re.match(r"\s*(\d+[A-Za-z]?)\b", street or "")
    if number and not re.search(rf"(?<!\d){re.escape(number.group(1))}\b", t):
        return None
    if hc.personal_words(t) or hc.lint(t, max_words=45):
        return None
    return t


def c_text(session: Session, lead: Lead) -> str | None:
    from engine.offer_math import listing_for
    from core.states import lead_state
    lst = listing_for(session, lead)
    if lst is None or not (lst.description or "").strip() or (lst.status and lst.status not in LIVE):
        return None                                   # an opener only for a listing still on the market
    p = lead.property
    ins = insight_for(session, lead)
    st = lead_state(lead)
    phrase = "or is it already in attorney review?" if st == "NJ" else "or is it already under contract?"
    return (f"Street: {postal_title(p.street_address)}  Town: {postal_title(p.city or p.municipality)}  "
            f"State: {st}\nAvailability phrase to end with: \"{phrase}\"\n"
            + listing_block(lst) + (f"\nRead of the listing: {ins.summary}" if ins and ins.summary else ""))


def _agent_email(lead: Lead) -> str | None:
    return next((c.email for c in lead.contacts if c.contact_type == ContactType.LISTING_AGENT and c.email), None)


def c_select(session: Session, limit: int, busy: set[str]) -> list[tuple[str, str]]:
    out = []
    for lid in ab.lead_scope(session, "C"):
        lead = session.get(Lead, lid)
        key = f"D{lid}"
        if lead is None or key in busy or lead.prewritten_opener or lead.last_contact_at or not _agent_email(lead):
            continue
        text = c_text(session, lead)
        if text:
            out.append((key, text))
        if len(out) >= limit:
            break
    return out


def c_apply(session: Session, key: str, data: dict[str, Any]) -> str:
    from core.states import lead_state
    lead = session.get(Lead, int(key[1:]))
    if lead is None:
        return "rejected: lead gone"
    body = valid_opener(data.get("opener"), lead_state(lead), lead.property.street_address if lead.property else None)
    if not body:
        return "rejected: copy rules"
    lead.prewritten_opener, lead.prewritten_opener_at = body, utcnow()
    session.flush()
    return "done"


# -- D: partner buy boxes ----------------------------------------------------------------------------------------------
D_SYSTEM = (
    "You profile one real estate investor-agent or cash buyer from their own public activity (listings they carry or "
    "houses they bought) in one county of New Jersey, Pennsylvania or New York. Return their buy box: preferred towns "
    "(at most 5, from the records), product (sfr_flip, two_to_four_family, mixed, unknown), a price band rounded to "
    "$25,000 (0 if unknown) and rehab level (light, medium, heavy, mixed, unknown). Then write a 2-sentence partner "
    "note opener, at most 40 words, that refers to their activity by town and type or count only (never a street "
    "address, never a house's price, never a dollar amount) and asks whether they would like a first look at as-is "
    "houses in that county that fit their box. Plain and friendly; no flattery, no exclamation marks, no em dashes, "
    "and no claim of a partner, proof of funds or a deal under contract.")
D_SCHEMA = {"type": "object", "additionalProperties": False,
            "properties": {"preferred_towns": {"type": "array", "items": {"type": "string"}},
                           "product": {"type": "string", "enum": ["sfr_flip", "two_to_four_family", "mixed", "unknown"]},
                           "price_band_low": {"type": "integer"}, "price_band_high": {"type": "integer"},
                           "rehab_level": {"type": "string", "enum": ["light", "medium", "heavy", "mixed", "unknown"]},
                           "opener": {"type": "string"}},
            "required": ["preferred_towns", "product", "price_band_low", "price_band_high", "rehab_level", "opener"]}
_D_BANNED = re.compile(r"(?i)\$|\b\d{3},\d{3}\b|\b\d{3}k\b|proof of funds|under contract|\bmy partner|investment group|"
                       r"!|—|\bschool\b|\bstudents?\b|\bcampus\b|\bguarantee|\boff[- ]market\b")


def valid_partner_opener(text: str | None) -> str | None:
    from engine import firm_outbox as fo
    from engine import human_copy as hc
    t = re.sub(r"\s+", " ", (text or "")).strip()
    t = re.sub(r"^(hi|hello|hey)\b[^,]{0,30},\s*", "", t, flags=re.I)
    if not t or len(t.split()) > 45 or _D_BANNED.search(t) or fo.names_street(t) or hc.personal_words(t):
        return None
    if not 1 <= len([s for s in re.split(r"(?<=[.?])\s+(?=[A-Z])", t) if s.strip()]) <= 2 or hc.lint(t, max_words=45):
        return None
    return t


def _agent_records(session: Session, email: str) -> list[str]:
    from engine.offer_math import condition, listing_for
    rows = []
    for c in session.scalars(select(Contact).where(Contact.contact_type == ContactType.LISTING_AGENT,
                                                   Contact.email == email).limit(15)):
        lead = session.get(Lead, c.lead_id) if c.lead_id else None
        if lead is None or lead.property is None:
            continue
        p = lead.property
        lst = listing_for(session, lead)
        try:
            cond = condition(session, lead)
        except Exception:                                 # noqa: BLE001
            cond = "unknown"
        rows.append(f"listing | {(p.city or p.municipality or '').title()} | {getattr(lst, 'property_type', None) or '?'}"
                    f" | units {p.dwellings or 1} | ask {_money(getattr(lst, 'list_price', None))} | {cond}")
    return rows


DCANDS_KEY = "ai_batch_dcands"


def d_candidates(session: Session) -> list[dict[str, Any]]:
    """Roster agents + buyer targets, computed once a day (flipper_agents walks every listing) and kept."""
    from datetime import date
    today = date.today().isoformat()
    cache = ab._get(session, DCANDS_KEY)
    if cache.get("day") == today and isinstance(cache.get("rows"), list):
        return list(cache["rows"])
    rows = _d_candidates(session)
    ab._put(session, DCANDS_KEY, {"day": today, "rows": rows})
    return rows


def _d_candidates(session: Session) -> list[dict[str, Any]]:
    from engine import deal_desk as dd
    out = []
    for a in dd.flipper_agents(session, limit=5000):
        if a.get("score", 0) > 0 and a.get("email"):
            out.append({"email": a["email"], "kind": "agent", "county": (a.get("counties") or [None])[0],
                        "label": f"listing agent at {a.get('company') or 'a brokerage'}"})
    for t in session.scalars(select(FirmTarget).where(FirmTarget.kind.in_(
            ("flipper", "investor_agent", "investor_friendly_broker", "sheriff_bidder")), FirmTarget.email.is_not(None))):
        out.append({"email": t.email.lower(), "kind": "buyer" if t.kind in ("flipper", "sheriff_bidder") else "agent",
                    "county": t.county, "label": t.kind.replace("_", " "), "target": t.id})
    seen, uniq = set(), []
    for c in out:
        if c["email"] not in seen:
            seen.add(c["email"])
            uniq.append(c)
    return uniq


def d_select(session: Session, limit: int, busy: set[str]) -> list[tuple[str, str]]:
    have = set(session.scalars(select(PartnerAIProfile.email)))
    out = []
    for c in d_candidates(session):
        key = f"E{c['email']}"
        if c["email"] in have or key in busy:
            continue
        lines = [f"Who: {c['label']} ({c['kind']})  County: {c.get('county') or 'unknown'}"]
        if c.get("target"):
            t = session.get(FirmTarget, c["target"])
            data = {k: v for k, v in (t.data_json or {}).items() if k in (
                "towns", "counties", "purchases", "buy_box", "listings", "product", "price_band", "flips", "deals")}
            lines.append("Records: " + json.dumps(data, default=str)[:1500] if data else
                         f"Records: {t.org or ''} {t.town or ''}".strip())
        else:
            lines += _agent_records(session, c["email"])
        if len(lines) < 2:
            continue
        out.append((key, "\n".join(lines)))
        if len(out) >= limit:
            break
    return out


def d_apply(session: Session, key: str, data: dict[str, Any]) -> str:
    email = key[1:]
    opener = valid_partner_opener(data.get("opener"))
    lo, hi = _int(data.get("price_band_low")), _int(data.get("price_band_high"))
    box = {"towns": [str(t)[:40] for t in (data.get("preferred_towns") or [])][:5],
           "product": data.get("product") or "unknown", "rehab": data.get("rehab_level") or "unknown",
           "band": [lo, hi] if 0 < lo < hi else None}
    row = session.scalar(select(PartnerAIProfile).where(PartnerAIProfile.email == email))
    if row is None:
        row = PartnerAIProfile(email=email)
        session.add(row)
    cand = next((c for c in d_candidates(session) if c["email"] == email), {}) if not row.county else {}
    row.kind, row.county = row.kind or cand.get("kind"), row.county or cand.get("county")
    row.buy_box_json, row.opener, row.model = box, opener, ab.model()
    session.flush()
    return "done" if opener else "rejected: opener copy rules (buy box kept)"


ab.register(ab.Job("A", A_SYSTEM, A_SCHEMA, a_select, a_apply))
ab.register(ab.Job("B", B_SYSTEM, B_SCHEMA, b_select, b_apply))
ab.register(ab.Job("C", C_SYSTEM, C_SCHEMA, c_select, c_apply))
ab.register(ab.Job("D", D_SYSTEM, D_SCHEMA, d_select, d_apply))
