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


def _existing(session: Session, street: str, town: str | None) -> Any:
    from engine import gmail_autopilot as gm
    try:
        lead_id = gm.resolve_lead(session, street)
    except Exception:                                   # noqa: BLE001 - no / ambiguous match: look for a new house
        return None
    from db.models import Lead
    lead = session.get(Lead, lead_id) if isinstance(lead_id, int) else lead_id
    if lead is None or lead.property is None:
        return None
    here = {(lead.property.city or "").lower(), (lead.property.municipality or "").lower()}
    if town and not any(x.startswith(town.lower()[:6]) for x in here if x):
        return None                                     # the same street in another town is another house
    return lead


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
    lead = _existing(session, street, city)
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
    ref = f"op:{mls or re.sub(r'[^A-Z0-9]+', '-', normalize_street(street)).strip('-')}"[:200]
    from sqlalchemy import select
    lst = session.scalar(select(Listing).where(Listing.property_id == prop.id, Listing.source == SOURCE))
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
    if raw.get("operator_arv") or raw.get("operator_rehab"):
        try:
            from engine.underwriter import reprice
            reprice(session, prop)
        except Exception as exc:                        # noqa: BLE001
            log.warning("upsert_lead reprice failed: %s", type(exc).__name__)
    session.flush()
    return lead, created


def _phone(v: Any) -> str | None:
    from core.text import normalize_phone
    return normalize_phone(str(v)) if v else None
