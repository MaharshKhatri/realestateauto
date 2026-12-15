"""Comparable closed sales and ZIP-level rental exits for a seller's documented floor."""
from datetime import date
from statistics import median

from engine import dispo_research, public_data_enricher as public


def amount(value):
    try:
        return float(str(value or 0).replace(",", "").replace("$", ""))
    except (ValueError, TypeError):
        return 0.


def underwrite(deal, rows, hud, now, *, arv_override=None):
    sqft = amount(deal.get("sqft"))
    comps = {}
    for row in rows:
        try:
            age = (now.date() - date.fromisoformat(row["sale_date"])).days
        except (KeyError, ValueError):
            continue
        size, price = amount(row.get("sqft")), amount(row.get("sold_price"))
        address = str(row.get("address", "")).lower().strip()
        if (address and address != deal["street"].lower() and row.get("source_url", "").startswith(("http://", "https://"))
                and str(row.get("zip")) == str(deal.get("zip")) and 0 <= age <= 185 and price > 5000
                and (not sqft or size and .7 <= size/sqft <= 1.3)):
            comps[address] = row
    arv = median(amount(r["sold_price"]) for r in comps.values()) if len(comps) >= 3 else (amount(arv_override) or None)
    units = deal.get("unit_beds") or ([deal["beds"]] if deal.get("beds") else [])
    rents = (hud or {}).get("rents") or {}
    rent = sum(amount(rents.get(str(min(4, int(b))))) for b in units) if (hud or {}).get("level") == "zip" and all(str(min(4, int(b))) in rents for b in units) else 0.
    rent = amount(deal.get("facts", {}).get("monthly_rent")) or rent
    rehab = deal.get("rehab")
    fee = amount(deal.get("assignment_target") or 8000)
    flip = max(0., .70 * arv - amount(rehab)) if arv and rehab is not None else None
    # Underwriting assumptions are saved with each result. Gross rent is not NOI.
    rate = .08 / 12
    constant = 12 * rate / (1 - (1 + rate) ** -360)
    annual = rent * 12
    noi = annual * .60
    dscr = noi / (1.25 * constant * .75) if rent else None
    gross = annual / .12 if rent else None
    cap_rate = .08
    cap_max = noi / cap_rate if rent else None
    rental = max(0., min(dscr, gross, cap_max) - amount(rehab)) if rent and rehab is not None else None
    bids = [v for v in (flip, rental) if v]
    floor = amount(deal.get("facts", {}).get("price_floor"))
    ask_amt = amount(deal.get("ask"))
    flex_buyer_max = max(bids) if bids else (max(0.0, 0.78 * arv - 0.5 * amount(rehab or 0)) if arv else (0.80 * ask_amt if ask_amt > 0 else None))
    seller_max = max(0, max(bids) - fee) if bids else (max(0, flex_buyer_max - 5000.0) if flex_buyer_max else None)
    if arv and len(comps) >= 3:
        evidence = "comps"
    elif arv:
        evidence = "record_arv"
    else:
        evidence = "ask_guess" if flex_buyer_max else None          # v6.9: no ARV at all = a share of the ask, flagged weak (engine/ceiling_evidence)
    return {"as_of": now.isoformat(), "comps": list(comps.values()), "arv": arv, "ask": deal.get("ask"), "ceiling_evidence": evidence,
            "dom": deal.get("dom"), "hud": hud, "monthly_rent": rent or None, "gross_yield_at_floor": annual/floor if rent and floor else None,
            "gross_yield_max": gross, "dscr_max": dscr, "cap_rate_max": cap_max, "flip_max": flip, "rental_max": rental, "rehab": rehab,
            "cost_assumptions": {"expenses_share": .4, "minimum_dscr": 1.25, "minimum_gross_yield": .12,
                                 "ltv": .75, "rate": .08, "minimum_cap_rate": cap_rate, "amortization_years": 30, "assignment_target": fee},
            "seller_max": seller_max,
            "flex_buyer_max": flex_buyer_max,
            "fee_target_range": [5000, 15000],
            "buyer_pitch_viable": bool(arv or rent or ask_amt > 0),
            "net_spread": (max(bids) - floor) if bids and floor else ((flex_buyer_max - floor) if flex_buyer_max and floor else None)}


def refresh(deal, now):
    fips = deal.get("county_fips") or public.county_for(deal) or public.market_county_for(deal)
    zip_code = str(deal.get("zip") or "")
    hud = public.hud_fmr(fips, zip_code) if (fips or zip_code) else None
    lat, lon = deal.get("lat"), deal.get("lon")
    if (lat is None or lon is None) and deal.get("street"):
        with __import__("contextlib").suppress(Exception):
            geo = public._geocode(public.one_line(deal.get("street"), deal.get("city"), deal.get("state"), zip_code))
            if geo:
                lat, lon = geo.get("lat"), geo.get("lon")
    flood = public.flood_zone(lat, lon) if (lat is not None and lon is not None) else dict(public.UNKNOWN_FLOOD)
    rows, _, model = dispo_research.search("comps", {k:deal.get(k) for k in ("street","city","state","zip","sqft","unit_beds")}, now)
    if model == "comps_only":                                        # v6.4 lean: the ARV the deterministic comps math already put on the record
        out = underwrite(deal, [], hud, now, arv_override=comps_arv_on_record(deal))
        out["uw_source"] = "comps_only"
        out["flood"] = flood
        return out
    out = underwrite(deal, rows, hud, now)
    out["flood"] = flood
    return out


def comps_arv_on_record(deal):
    """The comps-math ARV already on the deal (free_lead_sourcing.comps_arv for OH / IN / WI, the Detroit open-data selector for MI), else None."""
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    for value in (uw.get("arv") if uw.get("arv_source") or uw.get("method") or uw.get("uw_source") else None, deal.get("arv"), uw.get("arv")):
        if amount(value) > 0:
            return amount(value)
    return None
