"""Comparable closed sales and ZIP-level rental exits for a seller's documented floor."""
from datetime import date
from statistics import median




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
    comp_rows = list(comps.values())
    if globals().get("COMPS_CLAMP_V78", True) and len(comp_rows) >= 4:
        prices = sorted(amount(r["sold_price"]) for r in comp_rows)
        med = prices[len(prices) // 2]
        trimmed = [r for r in comp_rows if 0.4 * med <= amount(r["sold_price"]) <= 2.0 * med]
        if len(trimmed) >= 3:
            comp_rows = trimmed
    if globals().get("COMPS_CLAMP_V78", True):
        arv = median(amount(r["sold_price"]) for r in comp_rows) if len(comp_rows) >= 3 else (amount(arv_override) or amount(deal.get("arv")) or None)
    else:
        arv = median(amount(r["sold_price"]) for r in comp_rows) if len(comp_rows) >= 3 else (amount(arv_override) or None)
    units = deal.get("unit_beds") or ([deal["beds"]] if deal.get("beds") else [])
    rents = (hud or {}).get("rents") or {}
    hud_rent = sum(amount(rents.get(str(min(4, int(b))))) for b in units) if (hud or {}).get("level") == "zip" and all(str(min(4, int(b))) in rents for b in units) else 0.
    if globals().get("COMPS_CLAMP_V78", True) and not hud_rent:
        hud_rent = amount((hud or {}).get("fmr") or (hud or {}).get("hud_fmr") or deal.get("hud_fmr"))
    rent_fact = amount(deal.get("facts", {}).get("monthly_rent"))
    rent = rent_fact or hud_rent
    rehab = deal.get("rehab")
    fee = amount(deal.get("assignment_target") or 8000)
    flip = max(0., .70 * arv - amount(rehab)) if arv and rehab is not None else None
    # Underwriting assumptions are saved with each result. Gross rent is not NOI.
    if globals().get("COMPS_CLAMP_V78", True) and hud_rent and rent > 1.5 * hud_rent and not deal.get("facts", {}).get("rent_verified"):
        rent = min(rent, 1.5 * hud_rent)
    rate = .08 / 12
    constant = 12 * rate / (1 - (1 + rate) ** -360)
    annual = rent * 12
    noi = annual * .60
    dscr = noi / (1.25 * constant * .75) if rent else None
    gross = annual / .12 if rent else None
    cap_rate = .08
    cap_max = noi / cap_rate if rent else None
    rental = max(0., min(dscr, gross, cap_max) - amount(rehab)) if rent and rehab is not None else None
    if globals().get("COMPS_CLAMP_V78", True) and arv and arv > 0:
        arv_rental_cap = max(0.0, 0.85 * arv - amount(rehab or 0))
        if rental is not None and rental > arv_rental_cap:
            rental = arv_rental_cap
        if gross is not None and gross > arv:
            gross = arv
        if dscr is not None and dscr > arv:
            dscr = arv
        if cap_max is not None and cap_max > arv:
            cap_max = arv
    bids = [v for v in (flip, rental) if v]
    floor = amount(deal.get("facts", {}).get("price_floor"))
    ask_amt = amount(deal.get("ask"))
    flex_buyer_max = max(bids) if bids else (max(0.0, 0.78 * arv - 0.5 * amount(rehab or 0)) if arv else (0.80 * ask_amt if ask_amt > 0 else None))
    if globals().get("COMPS_CLAMP_V78", True) and arv and arv > 0 and flex_buyer_max and flex_buyer_max > 0.90 * arv and not deal.get("operator_verified"):
        flex_buyer_max = max(0.0, 0.85 * arv - amount(rehab or 0))
    ref_price = ask_amt if ask_amt > 0 else floor
    ceiling_candidate = max([v for v in (flip, rental, flex_buyer_max) if v] or [0.0])
    needs_vision_check = bool(
        globals().get("COMPS_CLAMP_V78", True)
        and ref_price > 0
        and ceiling_candidate > VISION_SANITY_ASK_MULTIPLE * ref_price
        and not deal.get("operator_verified")
        and not (deal.get("underwriting") or {}).get("vision_verified")
    )
    ceiling_best = max([v for v in (flip, rental, flex_buyer_max) if v] or [0.0])
    buyer_price = amount(deal.get("buyer_price") or deal.get("buyer_basis"))
    has_hud_backing = bool(hud_rent or rents or rent_fact)
    rental_covers_bp = bool(has_hud_backing and rental and rental > 0 and (not buyer_price or buyer_price <= rental) and (not floor or floor <= rental))
    neg_spread = bool((floor > 0 and ceiling_best > 0 and floor > ceiling_best and not rental_covers_bp)
                      or (amount(deal.get("expected_spread")) < 0))
    viable_flag = bool((not needs_vision_check) and not neg_spread and (rental_covers_bp or bool(arv or rent or ask_amt > 0)))
    seller_max = max(0, max(bids) - fee) if bids else (max(0, flex_buyer_max - 5000.0) if flex_buyer_max else None)
    if arv and len(comp_rows) >= 3:
        evidence = "comps"
    elif arv:
        evidence = "record_arv"
    else:
        evidence = "ask_guess" if flex_buyer_max else None          # v6.9: no ARV at all = a share of the ask, flagged weak (engine/ceiling_evidence)
    return {"as_of": now.isoformat(), "comps": comp_rows, "arv": arv, "ask": deal.get("ask"), "ceiling_evidence": evidence,
            "dom": deal.get("dom"), "hud": hud, "monthly_rent": rent or None, "gross_yield_at_floor": annual/floor if rent and floor else None,
            "gross_yield_max": gross, "dscr_max": dscr, "cap_rate_max": cap_max, "flip_max": flip, "rental_max": rental, "rehab": rehab,
            "cost_assumptions": {"expenses_share": .4, "minimum_dscr": 1.25, "minimum_gross_yield": .12,
                                 "ltv": .75, "rate": .08, "minimum_cap_rate": cap_rate, "amortization_years": 30, "assignment_target": fee},
            "seller_max": seller_max,
            "flex_buyer_max": flex_buyer_max,
            "fee_target_range": [5000, 15000],
            "viable": viable_flag,
            "rental_viable": rental_covers_bp,
            "buyer_pitch_viable": bool((not needs_vision_check) and (rental_covers_bp or (flex_buyer_max and flex_buyer_max > 0))),
            "ceiling_needs_vision_check": needs_vision_check,
            "net_spread": (max(bids) - floor) if bids and floor else ((flex_buyer_max - floor) if flex_buyer_max and floor else None)}


def is_viable_for_buyer_blast(deal: dict, under: dict | None = None, *, now=None) -> tuple[bool, str]:
    """Allow HUD SAFMR rental-viable deals (buyer_price <= rental_ceiling) while blocking negative-spread (floor > ceil) blasts."""
    if not isinstance(deal, dict):
        return False, "invalid_deal"
    from engine.deal_controls import marketing_hold
    if reason := marketing_hold(deal, now=now, under=under):
        return False, reason
    uw = under if isinstance(under, dict) else (deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {})
    facts = deal.get("facts") if isinstance(deal.get("facts"), dict) else {}
    floor = amount(facts.get("price_floor"))
    bp = amount(deal.get("buyer_price") or deal.get("buyer_basis"))
    flip_max = amount(uw.get("flip_max") or uw.get("flip_buyer_max"))
    rental_max = amount(uw.get("rental_max") or uw.get("rental_buyer_max") or uw.get("brrrr_buyer_max"))
    flex_max = amount(uw.get("flex_buyer_max") or uw.get("buyer_max") or deal.get("buyer_max"))
    seller_max = amount(uw.get("seller_max"))
    fee = amount(deal.get("assignment_target") or (uw.get("cost_assumptions") or {}).get("assignment_target") or 8000)
    ceil_from_seller = (seller_max + fee) if seller_max > 0 else 0.0
    best_ceil = max(flip_max, rental_max, flex_max, ceil_from_seller)
    has_hud = bool(uw.get("hud") or uw.get("hud_fmr") or uw.get("hud_safmr_by_br") or deal.get("hud_fmr") or facts.get("monthly_rent") or uw.get("monthly_rent"))
    if any(amount(x) < 0 for x in (uw.get("net_spread"), deal.get("expected_spread"))):
        return False, "negative_spread"
    if not best_ceil or bp > best_ceil:
        return False, "unsupported_buyer_price"
    if has_hud and rental_max > 0 and (not bp or bp <= rental_max) and (not floor or floor <= rental_max):
        return True, "rental_viable"
    if uw.get("ceiling_needs_vision_check"):
        return False, "vision_sanity_required"
    if (floor > 0 and best_ceil > 0 and floor > best_ceil) or (deal.get("expected_spread") is not None and amount(deal.get("expected_spread")) < 0):
        return False, "negative_spread"
    if uw.get("net_spread") is not None and amount(uw.get("net_spread")) < 0:
        return False, "negative_spread"
    return True, "viable"


def refresh(deal, now):
    from engine import dispo_research, public_data_enricher as public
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


COMPS_CLAMP_V78 = True
VISION_SANITY_ASK_MULTIPLE = 1.6


def verify_ceiling_outlier(deal, ceiling_val: float, *, now=None) -> tuple[bool, str]:
    """Flag & verify any computed ceiling > 1.6x ask/floor using Vision/Gemini before BUYER_HUNT."""
    ref = amount(deal.get("ask") or (deal.get("facts") or {}).get("price_floor"))
    if not COMPS_CLAMP_V78 or ref <= 0 or ceiling_val <= VISION_SANITY_ASK_MULTIPLE * ref:
        return True, "within_1.6x_ask"
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    if uw.get("vision_verified") is True or deal.get("operator_verified") is True:
        return True, "verified"
    if uw.get("vision_verified") is False:
        return False, str(uw.get("vision_reason") or "outlier_rejected")
    try:
        from engine import llm_router
        prompt = (
            f"Verify real-estate underwriting sanity for a single-family deal in {deal.get('city')}, {deal.get('state')} {deal.get('zip')}. "
            f"Ask/floor=${int(ref):,}, ARV=${int(amount(uw.get('arv') or deal.get('arv'))):,}, "
            f"rehab=${int(amount(uw.get('rehab') or deal.get('rehab'))):,}, computed_ceiling=${int(ceiling_val):,}. "
            'Return strict JSON: {"ok": boolean, "reason": "short"}'
        )
        res = llm_router.call(
            job="comp_check", group="underwriting", system="Conservative underwriting reviewer. Reject >1.6x ask outliers unless clearly justified.",
            messages=[{"role": "user", "content": prompt}], max_tokens=180, retries=0, timeout=12, now=now,
            schema={"type": "object", "properties": {"ok": {"type": "boolean"}, "reason": {"type": "string"}}, "required": ["ok", "reason"], "additionalProperties": False},
        )
        ok = bool((res.data or {}).get("ok"))
        return ok, str((res.data or {}).get("reason") or ("vision_ok" if ok else "outlier_rejected"))
    except Exception as exc:  # noqa: BLE001 - fail closed before BUYER_HUNT
        return False, f"vision_pending:{type(exc).__name__}"


def comps_arv_on_record(deal):
    """The comps-math ARV already on the deal (free_lead_sourcing.comps_arv for OH / IN / WI, the Detroit open-data selector for MI), else None."""
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    for value in (uw.get("arv") if uw.get("arv_source") or uw.get("method") or uw.get("uw_source") else None, deal.get("arv"), uw.get("arv")):
        if amount(value) > 0:
            return amount(value)
    return None
