"""`upsert_lead` (operator 2026-11-18): a deal the operator scouted by hand becomes a lead in the desk database, or an
existing lead is updated, from a sealed-note item. Before this the desk could only learn about a house from the listing
harvest or an agent's e-mail, so notes about a scouted house failed with `ApprovalError` (no lead matched the street).

    {"upsert_lead": {"address": "13 White Oak Dr", "city": "Lodi", "county": "Bergen", "state": "NJ", "zip": "07644",
                     "list_price": 530000, "mls_number": "22600000", "arv": 700000, "est_rehab": 90000,
                     "max_seller_offer": 425000, "agent_name": "...", "agent_email": "...", "agent_phone": "...",
                     "human_only": true, "skip_direct_offer": false, "risk_flags": ["septic", "oil_tank_sweep"],
                     "notes": "..."}}

A new NJ house is matched to its MOD-IV parcel (NJGIN) when it can be, else kept as a listing-only property; either way it
gets an ACTIVE_LISTING signal, the listing agent's contact and a lead. `arv` / `est_rehab` become the operator's working
numbers (`Property.raw_json["operator_arv"]` / `["operator_rehab"]`, used by every re-price); `max_seller_offer` is stored
for the brief and never sent anywhere; `human_only` (forced on by `skip_direct_offer`) keeps every automatic send off it.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.orm import Session

log = logging.getLogger(__name__)
SOURCE = "operator"
RISK_FLAGS = {"hud_reo", "septic", "oil_tank_sweep", "wetlands", "zoning_check", "no_heat"}      # the named ones; others kept as typed


def _num(v: Any) -> float | None:
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace("$", "").replace(",", ""))
    except ValueError:
        raise ValueError(f"not a number: {v!r}") from None


def _zip_of(spec: dict[str, Any]) -> str | None:
    z = str(spec.get("zip") or spec.get("zip_code") or "").strip()
    if not z:
        m = re.search(r"\b(\d{5})\b", str(spec.get("address") or ""))
        z = m.group(1) if m else ""
    return z or None


def _resolve_state(spec: dict[str, Any], zip5: str | None) -> str:
    """The seeded house's state: the spec's own (code or name), else the ZIP's, else New Jersey (a spec with neither is a NJ
    house, as before). A state and a ZIP that name different states are refused, and so is a blocked (IL OK SC) or unknown
    state, so a house outside the desk's states can never become a lead (ValueError -> the note runner's `bad_value`)."""
    from core.states import normalize, state_for_zip
    from engine import state_rules
    raw = str(spec.get("state") or "").strip()
    named = normalize(raw) if raw else None
    if raw and named is None:
        raise ValueError(state_rules.check_state(raw)[1])
    by_zip = state_for_zip(zip5)
    if named and by_zip and named != by_zip:
        raise ValueError("state and ZIP disagree")
    if not named and zip5 and by_zip is None and re.fullmatch(r"\d{5}", zip5):
        raise ValueError(f"ZIP {zip5} is not in a state the desk operates in")
    state = named or by_zip or "NJ"
    ok, why = state_rules.check_state(state)
    if not ok:
        raise ValueError(why)
    return state


def _existing(session: Session, street: str, town: str | None, state: str | None = None, zip5: str | None = None) -> Any:
    """The lead already on this house, or None. Never across states or ZIPs (audit M-P1-4, 2026-11-19: the same street and the
    same 6-letter town prefix in another state, "Franklin" OH vs "Franklin Twp" NJ, overwrote the wrong lead): a candidate must
    be on the same normalized street, in the stated state (`state` None = the spec named neither a state nor a ZIP, so the
    one street + town match decides) and, when both ZIPs are known, in the same 5-digit ZIP. More than one candidate = no
    match (a new house), as before."""
    from sqlalchemy import select

    from core.states import property_state
    from core.text import normalize_street
    from db.models import Lead, Property
    want = normalize_street(street)
    if not want or session is None:
        return None
    rows = session.scalars(select(Lead).join(Property, Lead.property_id == Property.id)
                           .where(Property.street_address.ilike(f"%{street.strip()}%")).limit(50)).all()
    found = []
    for lead in rows:
        prop = lead.property
        if prop is None:
            continue
        have = normalize_street(prop.street_address)
        if have != want and not have.startswith(want + " "):         # "1 MAIN ST" is not "11 MAIN ST"
            continue
        if state and property_state(prop) != state:
            continue
        pz = str(prop.zip_code or "")[:5]
        if zip5 and pz and re.fullmatch(r"\d{5}", pz) and pz != zip5[:5]:
            continue
        here = {(prop.city or "").lower(), (prop.municipality or "").lower()}
        if town and not any(x.startswith(town.lower()[:6]) for x in here if x):
            continue                                    # the same street in another town is another house
        found.append(lead)
    return found[0] if len(found) == 1 else None


def upsert_lead(session: Session, spec: dict[str, Any], *, gis: Any = None, underwriter: Any = None,
                underwrite: bool = True) -> tuple[Any, bool]:
    """(lead, created). Raises ValueError for an unusable spec; never sends anything."""
    from core.text import normalize_street
    from db.models import ContactType, Listing, SignalType
    from db.repository import ensure_lead, upsert_contact, upsert_property, upsert_signal
    from engine import deal_locks as dl
    street = " ".join(str(spec.get("address") or spec.get("street") or "").split())
    if not street:
        raise ValueError("upsert_lead needs an address")
    street = re.sub(r",.*$", "", street).strip()
    city = (str(spec.get("city") or "").strip() or None)
    county = (str(spec.get("county") or "").strip().title() or None)
    zip5 = _zip_of(spec)
    state = _resolve_state(spec, zip5)
    stated = bool(str(spec.get("state") or "").strip() or zip5)        # a bare update ("13 White Oak", no state / ZIP) matches by street + town
    lead = _existing(session, street, city, state if stated else None, zip5)
    if lead is not None and not stated:
        from core.states import property_state
        state = property_state(lead.property)
    created = lead is None
    if created:
        if not county:
            raise ValueError("a new lead needs a county")
        prop = None
        if state == "NJ":
            try:
                if gis is None:
                    from agents.scrapers.njgis_client import NJGISClient
                    gis = NJGISClient()
                from agents.scrapers.njgis_client import feature_to_property
                mun = gis.resolve_municipality(county, city) if city else None
                feature = gis.find_by_address(county, street.upper(), mun[1] if mun else None)
                if feature is not None:
                    pdata = feature_to_property(feature)
                    if str(pdata.get("property_class") or "") == "2":
                        pdata.update(city=city or pdata.get("city"), zip_code=zip5 or pdata.get("zip_code"))
                        prop, _ = upsert_property(session, pdata, source=SOURCE, overwrite=False)
            except Exception as exc:                    # noqa: BLE001 - NJGIN down / no match: a listing-only property
                log.warning("upsert_lead parcel lookup failed: %s", type(exc).__name__)
        if prop is None:
            key = re.sub(r"[^A-Z0-9]+", "-", normalize_street(street)).strip("-")
            data = {"parcel_id": f"{state}-{county.upper().replace(' ', '')}-LISTING-{key}-{zip5}"[:64], "county": county,
                    "street_address": street.upper(), "city": city, "municipality": (city or "").upper() or None,
                    "zip_code": zip5, "state_code": state}
            prop, _ = upsert_property(session, data, source=SOURCE, overwrite=False)
        lead, _ = ensure_lead(session, prop, primary_source=SOURCE)
    prop = lead.property
    raw = dict(prop.raw_json or {})
    ask = _num(spec.get("list_price"))
    mls = str(spec.get("mls_number") or "").strip() or None
    from sqlalchemy import select
    lst = session.scalar(select(Listing).where(Listing.property_id == prop.id, Listing.source == SOURCE))
    # (source, source_ref) is unique: the same street in another state / ZIP is another house (M-P1-4), so a NEW listing's ref
    # carries the state and ZIP; an existing listing keeps the ref it was stored under
    ref = (lst.source_ref if lst is not None else
           f"op:{mls or re.sub(r'[^A-Z0-9]+', '-', normalize_street(street)).strip('-')}-{state}-{zip5 or prop.zip_code or ''}"[:200])
    if lst is None and (ask or created):
        lst = Listing(property_id=prop.id, source=SOURCE, source_ref=ref, status="for_sale", address=street,
                      city=city or prop.city, zip_code=zip5 or prop.zip_code, list_price=ask, days_on_market=0,
                      description=str(spec.get("notes") or "")[:1500], raw_json={"operator_seed": True})
        session.add(lst)
    if lst is not None:
        if ask:
            lst.list_price = ask
        if mls:
            lst.raw_json = {**(lst.raw_json or {}), "mls": mls}
    if created or ask:
        upsert_signal(session, prop, signal_type=SignalType.ACTIVE_LISTING, source=SOURCE, source_ref=ref,
                      severity_weight=1.0, active=True,
                      raw_metadata_json={"list_price": ask, "mls": mls, "operator_seed": True,
                                         "listing_agent": spec.get("agent_name") or ""})
    if mls:
        raw["mls_number"] = mls
    if (sf := _num(spec.get("sqft"))) and not prop.sqft and 300 <= sf <= 15000:
        prop.sqft, prop.sqft_source = int(sf), "listing"
    if (arv := _num(spec.get("arv"))):
        raw["operator_arv"] = arv
    if (rehab := _num(spec.get("est_rehab"))):
        raw["operator_rehab"] = rehab
    if (mo := _num(spec.get("max_seller_offer"))):
        raw["operator_max_offer"] = mo                  # for the brief only; never in an e-mail, a log or a public file
    flags = [str(f).strip().lower() for f in (spec.get("risk_flags") or []) if str(f).strip()]
    if flags:
        raw["risk_flags"] = sorted({*(raw.get("risk_flags") or []), *flags})
    if spec.get("skip_direct_offer"):
        raw["skip_direct_offer"] = True
    prop.raw_json = raw
    if spec.get("agent_email") or spec.get("agent_phone") or spec.get("agent_name"):
        c, _ = upsert_contact(session, lead=lead, contact_type=ContactType.LISTING_AGENT, source="chat_note",
                              name=str(spec.get("agent_name") or "") or None, phone=_phone(spec.get("agent_phone")),
                              email=str(spec.get("agent_email") or "") or None, confidence_score=0.95,
                              notes="listing agent given by the operator")
    if spec.get("human_only") or spec.get("skip_direct_offer"):
        dl.lock(session, lead_id=lead.id)
    if spec.get("no_assignment"):
        dl.lock(session, lead_id=lead.id)
        dl.mark_no_assignment(session, lead.id)      # the listing says no wholesalers: direct purchase / double close only
    if (note := str(spec.get("notes") or "").strip()):
        lead.notes = f"{lead.notes or ''}\n{note[:600]}".strip()[-4000:]
    session.flush()
    session.refresh(prop)
    if underwrite and created:
        try:
            if underwriter is None:
                from engine.underwriter import Underwriter, _default_listing_provider
                underwriter = Underwriter(gis=gis, listing_provider=_default_listing_provider())
            underwriter.underwrite(session, prop)
            session.flush()
        except Exception as exc:                        # noqa: BLE001 - priced by the daily valuation pass instead
            log.warning("upsert_lead underwrite failed: %s", type(exc).__name__)
    raw = prop.raw_json or {}
    if raw.get("operator_arv") or raw.get("operator_rehab"):
        try:
            from engine.underwriter import reprice
            if prop.current_valuation is None:
                seed_valuation(session, prop)           # a national / unmatched house has no comps pull: the operator's numbers price it
            a = (prop.current_valuation.assumptions_json or {}) if prop.current_valuation is not None else {}
            applied = (not raw.get("operator_arv") or a.get("arv_from_operator") == float(raw["operator_arv"])) and (
                not raw.get("operator_rehab") or a.get("rehab_from_operator") == float(raw["operator_rehab"]))
            if prop.current_valuation is not None and not applied:
                reprice(session, prop)
        except Exception as exc:                        # noqa: BLE001
            log.warning("upsert_lead reprice failed: %s", type(exc).__name__)
    session.flush()
    return lead, created


def seed_valuation(session: Session, prop: Any) -> Any:
    """A house the valuation pass could not price (a national / unmatched listing has no parcel, no coordinates and no comps
    pull) gets its Valuation from the operator's own ARV and rehab (audit M-P1-3, 2026-11-19). A minimal current valuation is
    written from `operator_arv` / `operator_rehab` / `operator_comps` and run through `underwriter.reprice`, which prices it
    with the house's own state costs (`property_state`, quant pricing, the state's transfer tax). Confidence reflects how few
    comps there are, so pre-flight keeps an uncompared house on HOLD. None when the operator gave no ARV."""
    from datetime import date

    from db.models import Valuation, utcnow
    from engine import rehab as rehab_model
    from engine.underwriter import reprice
    raw = prop.raw_json or {}
    arv = float(raw.get("operator_arv") or 0)
    if not arv or prop.current_valuation is not None:
        return prop.current_valuation
    rehab = float(raw.get("operator_rehab") or 0)
    if not rehab:
        if not prop.sqft:
            return None                                 # no scope, no living area: nothing to price a rehab from
        rehab = float(rehab_model.estimate(prop.sqft, prop.year_built, units=prop.dwellings).cost)
    comps = [c for c in (raw.get("operator_comps") or []) if isinstance(c, dict)]
    for old in prop.valuations:
        old.is_current = False
    val = Valuation(property=prop, arv_estimate=arv, as_is_value=None, est_repair_cost=rehab, rehab_tier=None,
                    confidence_score=float(min(70, 35 + 10 * len(comps))), comps_json=comps, comp_count=len(comps),
                    comp_source="operator", sqft_used=prop.sqft, is_current=True, calculated_at=utcnow(),
                    assumptions_json={"arv_before_tax_drag": arv, "repairs_confirmed": True, "operator_seed": True,
                                      "sqft_source": prop.sqft_source or "none", "flags": [],
                                      "comp_notes": ["seeded from the operator's ARV and rehab: no comps were pulled"],
                                      "valued_on": date.today().isoformat(), "outlier_guard": {}})
    session.add(val)
    session.flush()
    return reprice(session, prop) or val


def _phone(v: Any) -> str | None:
    from core.text import normalize_phone
    return normalize_phone(str(v)) if v else None
