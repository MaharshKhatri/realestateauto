"""Evidence-backed property-to-buyer matcher for the JSON buyer registry (v8.3.6).

Matches candidate properties against `state/verified_buyers.json` and `state/buy_boxes.json`,
preserving legacy `engine/buyer_matcher.py` (SQLAlchemy deed matcher) intact.

Hard guarantees:
  * Never matches retired, do-not-contact, or non-buyer (e.g. JV wholesaler) rows.
  * Honors `excluded_zips` (e.g. "no 43211"), `excluded_metros` (e.g. "No Cleveland"),
    `min_year_built`, property type / unit count (`duplex` / `2` units), and `max_all_in_usd`
    (purchase + rehab).
  * For buyers requiring post-refinance DSCR (e.g. BJ Everson: Columbus-area duplex,
    purchase + rehab < $300,000, HML refinance payoff, >= 1.20 DSCR post-refi), calculates
    monthly P&I from explicit inputs only. Whenever rent, rehab, ARV, tax, insurance, LTV,
    or rate are missing, returns `status="unknown"` with `missing_inputs` — NEVER fabricating
    numbers.
  * Always surfaces `funding_verified: false` unless verified POF evidence exists on the record.

CLI (read-only):
    python -m engine.property_buyer_matcher --match-live [--json]
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, Mapping

from engine import desk_state

DEFAULT_AMORT_YEARS = 30
_DUPLEX_TYPES = {"duplex", "two-family", "two_family", "2-family", "multi_family_2", "2-unit"}
_MULTI_TYPES = _DUPLEX_TYPES | {"triplex", "fourplex", "quadplex", "multi", "multi_family", "multifamily", "2-4"}


def _num(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        v = float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return v if v == v else None  # guard NaN


def _zip5(value: Any) -> str:
    m = re.search(r"\b(\d{5})\b", str(value or ""))
    return m.group(1) if m else ""


def _monthly_pi(principal: float, annual_rate: float, years: int = DEFAULT_AMORT_YEARS) -> float:
    """Standard amortizing monthly principal + interest payment."""
    if principal <= 0:
        return 0.0
    n = years * 12
    r = annual_rate / 12.0
    if r <= 0:
        return principal / n
    return principal * (r * (1.0 + r) ** n) / ((1.0 + r) ** n - 1.0)


def _is_duplex(prop: Mapping[str, Any]) -> bool | None:
    units = _num(prop.get("units"))
    if units is not None:
        return int(units) == 2
    ptype = str(prop.get("property_type") or "").strip().lower()
    if not ptype:
        return None
    if ptype in _DUPLEX_TYPES or "duplex" in ptype or "two family" in ptype or "two-family" in ptype:
        return True
    if any(k in ptype for k in ("single", "sfh", "sfr", "condo", "townho", "land", "lot", "triplex", "fourplex")):
        return False
    return None


def _is_multi(prop: Mapping[str, Any]) -> bool | None:
    units = _num(prop.get("units"))
    if units is not None:
        return int(units) >= 2
    ptype = str(prop.get("property_type") or "").strip().lower()
    if not ptype:
        return None
    if ptype in _MULTI_TYPES or any(k in ptype for k in ("duplex", "triplex", "fourplex", "quadplex", "multi")):
        return True
    if any(k in ptype for k in ("single", "sfh", "sfr", "condo", "land", "lot")):
        return False
    return None


_COST_FIELDS = {
    "assignment_fee": ("assignment_fee", "assignment_fee_usd", "wholesale_fee"),
    "acquisition_costs": ("acquisition_costs", "acquisition_cost_usd", "purchase_closing_costs", "closing_costs"),
    "hard_money_costs": ("hard_money_costs", "hard_money_costs_usd"),
    "refi_closing_costs": ("refi_closing_costs", "refi_closing_costs_usd", "refinance_costs"),
}


def _capital_costs(prop: Mapping[str, Any]) -> tuple[dict[str, float], list[str]]:
    """The buyer's cash costs beyond purchase price and rehab, from explicit evidence only.

    Assignment fee, acquisition closing costs, hard-money points/interest/fees and refinance closing costs are real cash the
    buyer must bring or finance; a refinance shortfall is understated when they are ignored. Each is read only when the deal
    states it (a dollar figure or the explicit component fields), is never defaulted to zero, and every category the deal does
    not state is reported in `unmodeled_costs` so a `match` is never mistaken for a fully costed capital stack.
    """
    out: dict[str, float] = {}
    for name, fields in _COST_FIELDS.items():
        total = 0.0
        seen = False
        if name == "hard_money_costs":                          # explicit components are allowed as well as one total
            components = ("hard_money_points_usd", "hard_money_interest_usd", "hard_money_fees_usd")
        else:
            components = ()
        for field in fields + components:
            value = _num(prop.get(field))
            if value is not None:
                total += value
                seen = True
        if seen:
            out[name] = round(total, 2)
    missing = [name for name in _COST_FIELDS if name not in out]
    return out, missing


def _evaluate_dscr_refi(prop: Mapping[str, Any], req: Mapping[str, Any], all_in: float | None, *,
                        hml_payoff_basis: float | None = None, refi_costs: float = 0.0) -> dict[str, Any]:
    """Compute post-refinance DSCR and HML payoff clearance from explicit inputs only.

    `refi_closing_costs` are deducted from gross `refi_loan` to obtain `net_refi_proceeds`. They are NOT added a second
    time into `hml_payoff_basis`: the refinance must repay purchase + rehab + assignment + acquisition + HML costs.
    """
    min_dscr = _num(req.get("min_dscr_post_refi"))
    if min_dscr is None:
        return {"required": False}

    arv = _num(prop.get("arv"))
    monthly_rent = _num(prop.get("monthly_rent") or prop.get("gross_monthly_rent"))
    monthly_tax = _num(prop.get("monthly_taxes"))
    if monthly_tax is None:
        annual_tax = _num(prop.get("annual_taxes"))
        monthly_tax = (annual_tax / 12.0) if annual_tax is not None else None
    monthly_ins = _num(prop.get("monthly_insurance"))
    if monthly_ins is None:
        annual_ins = _num(prop.get("annual_insurance"))
        monthly_ins = (annual_ins / 12.0) if annual_ins is not None else None
    ltv = _num(prop.get("refi_ltv") if prop.get("refi_ltv") is not None else req.get("refi_ltv"))
    rate = _num(prop.get("refi_rate") if prop.get("refi_rate") is not None else req.get("refi_rate"))
    monthly_hoa = _num(prop.get("monthly_hoa")) or 0.0
    amort_years = int(_num(prop.get("refi_amort_years") or req.get("refi_amort_years")) or DEFAULT_AMORT_YEARS)

    missing: list[str] = []
    if all_in is None:
        missing.append("all_in_cost(purchase+rehab)")
    if arv is None:
        missing.append("arv")
    if monthly_rent is None:
        missing.append("monthly_rent")
    if monthly_tax is None:
        missing.append("taxes")
    if monthly_ins is None:
        missing.append("insurance")
    if ltv is None:
        missing.append("refi_ltv")
    if rate is None:
        missing.append("refi_rate")

    if missing:
        return {
            "required": True,
            "min_dscr": min_dscr,
            "status": "unknown",
            "missing_inputs": missing,
        }

    assert all_in is not None and arv is not None and monthly_rent is not None
    assert monthly_tax is not None and monthly_ins is not None and ltv is not None and rate is not None

    refi_loan = round(arv * ltv, 2)
    payoff_target = hml_payoff_basis if hml_payoff_basis is not None else all_in
    net_refi_proceeds = round(refi_loan - max(0.0, float(refi_costs or 0.0)), 2)    # the cash the refinance actually returns
    hml_payoff_ratio = round(net_refi_proceeds / payoff_target, 4) if payoff_target > 0 else None
    clears_hml = bool(net_refi_proceeds >= payoff_target)
    remaining_exposure = round(max(0.0, payoff_target - net_refi_proceeds), 2)
    p_and_i = round(_monthly_pi(refi_loan, rate, amort_years), 2)
    pitia = round(p_and_i + monthly_tax + monthly_ins + monthly_hoa, 2)
    dscr = round(monthly_rent / pitia, 3) if pitia > 0 else None
    passes_dscr = bool(dscr is not None and dscr >= min_dscr)
    return {
        "required": True,
        "min_dscr": min_dscr,
        "status": "pass" if (clears_hml and passes_dscr) else "fail",
        "arv": arv,
        "refi_ltv": ltv,
        "refi_rate": rate,
        "refi_loan": refi_loan,
        "refi_closing_costs": round(float(refi_costs or 0.0), 2),
        "net_refi_proceeds": net_refi_proceeds,
        "hml_payoff_basis": payoff_target,
        "all_in": all_in,
        "hml_payoff_gap": round(net_refi_proceeds - payoff_target, 2),
        "hml_payoff_ratio": hml_payoff_ratio,
        "clears_hml": clears_hml,
        "remaining_capital_exposure": remaining_exposure,
        "monthly_rent": monthly_rent,
        "monthly_pi": p_and_i,
        "monthly_pitia": pitia,
        "dscr": dscr,
        "passes_dscr": passes_dscr,
        "missing_inputs": [],
    }


def _active_req(buyer: Mapping[str, Any]) -> dict[str, Any]:
    reqs = buyer.get("requirements")
    if isinstance(reqs, list) and reqs:
        for r in reqs:
            if isinstance(r, Mapping) and r.get("status", "active") == "active":
                return dict(r)
    if isinstance(reqs, Mapping):
        return dict(reqs)
    return {}


def _buyer_funding_verified(buyer: Mapping[str, Any]) -> bool:
    if buyer.get("pof_verified") is True:
        return True
    pof_status = str(buyer.get("pof_status") or "").strip().lower()
    return pof_status in {"verified", "verified_on_file"}


def evaluate_match(prop: Mapping[str, Any], buyer: Mapping[str, Any], box: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Evaluate one property against one buyer row (+ optional buy_box entry).

    Returns a dict with:
      status: "match" | "unknown" | "no_match"
      reasons: list[str]
      disqualifiers: list[str]
      missing_inputs: list[str]
      funding_verified: bool
      dscr_check: dict
    """
    box = dict(box or {})
    buyer_id = str(buyer.get("email") or buyer.get("phone") or buyer.get("name") or "").strip().lower()
    funding_verified = _buyer_funding_verified(buyer)

    req = _active_req(buyer)
    costs: dict[str, float] = {}
    cost_total = 0.0
    unmodeled_costs: list[str] = list(_COST_FIELDS)
    all_in_explicit: float | None = None

    def result(status: str, *, reasons: list[str] | None = None, disqualifiers: list[str] | None = None,
               missing: list[str] | None = None, dscr: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "buyer_id": buyer_id,
            "buyer_name": buyer.get("name") or "",
            "market": buyer.get("market") or box.get("market") or "",
            "status": status,
            "funding_verified": funding_verified,
            "operator_only": bool(buyer.get("operator_only") or buyer.get("human_thread")),
            "reasons": reasons or [],
            "disqualifiers": disqualifiers or [],
            "missing_inputs": missing or [],
            "dscr_check": dscr or {"required": False},
            "capital_stack": {
                "explicit_costs": costs,
                "cost_total": cost_total,
                "all_in_explicit": all_in_explicit is not None,
                "unmodeled_costs": unmodeled_costs,
                "complete": not unmodeled_costs,
            },
        }

    # Hard exclusions: retired, DNC, JV wholesaler, auto-responder, non-buyer.
    if buyer.get("retired") or box.get("retired"):
        return result("no_match", disqualifiers=["retired"])
    if buyer.get("do_not_contact") or buyer.get("dnc") or buyer.get("suppressed"):
        return result("no_match", disqualifiers=["do_not_contact"])
    role = str(buyer.get("role") or buyer.get("contact_type") or "").strip().lower()
    if role in {"jv_wholesaler", "wholesaler_inbound", "auto_responder", "not_a_buyer"}:
        return result("no_match", disqualifiers=[f"non_buyer:{role}"])
    if buyer.get("not_buying_in_market"):
        return result("no_match", disqualifiers=["explicitly_not_buying_in_market"])

    reasons: list[str] = []
    disqualifiers: list[str] = []
    missing: list[str] = []

    p_zip = _zip5(prop.get("zip") or prop.get("postal_code"))
    p_city = str(prop.get("city") or prop.get("market") or "").strip().lower()
    p_state = str(prop.get("state") or "").strip().upper()
    p_year = _num(prop.get("year_built"))
    purchase = _num(prop.get("purchase_price") or prop.get("price") or prop.get("ask") or prop.get("list_price"))
    rehab = _num(prop.get("rehab") or prop.get("rehab_estimate") or prop.get("repair_estimate"))
    costs, unmodeled_costs = _capital_costs(prop)
    cost_total = round(sum(costs.values()), 2)
    hml_costs_total = round(sum(v for k, v in costs.items() if k != "refi_closing_costs"), 2)
    all_in_explicit = _num(prop.get("all_in"))
    all_in = all_in_explicit if all_in_explicit is not None else (
        round(purchase + rehab + cost_total, 2) if (purchase is not None and rehab is not None) else None
    )
    hml_payoff_basis = all_in_explicit if all_in_explicit is not None else (
        round(purchase + rehab + hml_costs_total, 2) if (purchase is not None and rehab is not None) else None
    )

    # 1. Geography & exclusions.
    excluded_zips = {str(z) for z in (buyer.get("excluded_zips") or ()) if z} | {
        str(z) for z in (box.get("excluded_zips") or ()) if z
    } | {str(z) for z in (req.get("excluded_zips") or ()) if z}
    if p_zip and p_zip in excluded_zips:
        disqualifiers.append(f"excluded_zip:{p_zip}")

    excluded_metros = {str(m).strip().lower().split(",")[0] for m in (
        list(buyer.get("excluded_metros") or ()) + list(box.get("excluded_metros") or ())
        + list(req.get("excluded_metros") or ())
    ) if str(m).strip()}
    if p_city and any(em == p_city.split(",")[0].strip() or em in p_city for em in excluded_metros):
        disqualifiers.append(f"excluded_metro:{p_city}")

    allowed_zips = {str(z) for z in (buyer.get("allowed_zips") or req.get("allowed_zips") or ()) if z}
    if allowed_zips:
        if not p_zip:
            missing.append("zip")
        elif p_zip not in allowed_zips:
            disqualifiers.append(f"zip_not_allowed:{p_zip}")
        else:
            reasons.append(f"allowed_zip:{p_zip}")
    else:
        b_market = str(req.get("market") or buyer.get("market") or box.get("market") or "").strip().lower()
        b_city = b_market.split(",")[0].strip() if b_market else ""
        b_state = str(req.get("state") or buyer.get("state") or box.get("state") or "").strip().upper()
        if not b_state and "," in b_market:
            tail = b_market.rpartition(",")[2].strip().upper()
            if len(tail) == 2:
                b_state = tail
        b_metros = [str(m).strip().lower().split(",")[0] for m in (req.get("metros") or box.get("metros") or ()) if m]
        b_zips = {str(z) for z in (buyer.get("zips") or box.get("zips") or ()) if z}

        geo_hit = False
        if p_zip and p_zip in b_zips:
            geo_hit = True
            reasons.append(f"zip_match:{p_zip}")
        elif p_city and b_city and (b_city in p_city or p_city.split(",")[0].strip() == b_city):
            geo_hit = True
            reasons.append(f"market_match:{b_city.title()}")
        elif p_city and any(m in p_city for m in b_metros if m):
            geo_hit = True
            reasons.append(f"metro_match:{p_city.title()}")
        elif req.get("metro_scope") and b_state and p_state == b_state and p_city in {
            str(c).strip().lower() for c in (req.get("included_cities") or ())
        }:
            geo_hit = True
            reasons.append(f"submarket_match:{p_city.title()}")

        if not geo_hit:
            if not (p_city or p_zip):
                missing.append("location")
            else:
                disqualifiers.append(f"market_mismatch:{p_city or p_zip} vs {b_market or sorted(b_zips)}")

    # 2. Year built floor (e.g. Benjamin Alesi: 1941+).
    min_year = _num(req.get("min_year_built") or buyer.get("min_year_built") or box.get("min_year_built"))
    if min_year is not None:
        if p_year is None:
            missing.append("year_built")
        elif int(p_year) < int(min_year):
            disqualifiers.append(f"year_built:{int(p_year)}<{int(min_year)}")
        else:
            reasons.append(f"year_built:{int(p_year)}>={int(min_year)}")

    # 3. Property type / unit count.
    req_ptype = str(req.get("property_type") or buyer.get("property_type") or "").strip().lower()
    req_units = _num(req.get("units") or buyer.get("units"))
    if req_ptype == "duplex" or req_units == 2:
        dup = _is_duplex(prop)
        if dup is None:
            missing.append("property_type/units")
        elif not dup:
            disqualifiers.append(f"not_duplex:{prop.get('property_type') or prop.get('units')}")
        else:
            reasons.append("property_type:duplex")
    elif buyer.get("multifamily_only") or (box.get("products") == ["multi"]):
        multi = _is_multi(prop)
        if multi is None:
            missing.append("property_type/units")
        elif not multi:
            disqualifiers.append(f"not_multifamily:{prop.get('property_type') or prop.get('units')}")
        else:
            reasons.append("property_type:multifamily")

    # 4. Budget: all-in (purchase + rehab) vs purchase price ceiling.
    max_all_in = _num(req.get("max_all_in_usd") or req.get("price_max")) if (
        req.get("all_in") or buyer.get("all_in") or req.get("max_all_in_usd") is not None
    ) else None
    max_price = _num(req.get("price_max") or buyer.get("max_price") or buyer.get("price_max") or box.get("price_max"))
    if max_all_in is not None:
        if all_in is not None:
            if all_in > max_all_in:
                disqualifiers.append(f"all_in:{all_in:,.0f}>{max_all_in:,.0f}")
            else:
                reasons.append(f"all_in:{all_in:,.0f}<={max_all_in:,.0f}")
        elif purchase is not None and purchase > max_all_in:
            # Purchase alone already busts the all-in ceiling (rehab >= 0).
            disqualifiers.append(f"purchase_alone_exceeds_all_in:{purchase:,.0f}>{max_all_in:,.0f}")
        else:
            missing.append("rehab_estimate" if purchase is not None else "purchase_and_rehab")
    elif max_price is not None:
        if purchase is None:
            missing.append("purchase_price")
        elif purchase > max_price:
            disqualifiers.append(f"price:{purchase:,.0f}>{max_price:,.0f}")
        else:
            reasons.append(f"price:{purchase:,.0f}<={max_price:,.0f}")

    # 5. Post-refi DSCR & HML payoff hurdle (BJ Everson).
    dscr_check = _evaluate_dscr_refi(prop, {**req, **({"min_dscr_post_refi": buyer["min_dscr_post_refi"]} if buyer.get("min_dscr_post_refi") and not req.get("min_dscr_post_refi") else {})}, all_in,
                                     hml_payoff_basis=hml_payoff_basis,
                                     refi_costs=costs.get("refi_closing_costs", 0.0))
    if dscr_check.get("required"):
        if dscr_check["status"] == "fail":
            if not dscr_check["clears_hml"]:
                disqualifiers.append(f"hml_not_cleared:net_refi={dscr_check['net_refi_proceeds']:,.0f}<hml_payoff={dscr_check['hml_payoff_basis']:,.0f}")
            if not dscr_check["passes_dscr"]:
                disqualifiers.append(f"dscr_below_min:{dscr_check['dscr']}<{dscr_check['min_dscr']}")
        elif dscr_check["status"] == "unknown":
            missing.extend(dscr_check["missing_inputs"])
        else:
            reasons.append(f"dscr:{dscr_check['dscr']}>={dscr_check['min_dscr']}")
            reasons.append(f"hml_cleared:net_refi={dscr_check['net_refi_proceeds']:,.0f}>=hml_payoff={dscr_check['hml_payoff_basis']:,.0f}")

    if disqualifiers:
        return result("no_match", reasons=reasons, disqualifiers=disqualifiers,
                      missing=sorted(set(missing)), dscr=dscr_check)
    if missing:
        return result("unknown", reasons=reasons, missing=sorted(set(missing)), dscr=dscr_check)
    return result("match", reasons=reasons, dscr=dscr_check)


def _load_buyers_and_boxes(base: Path) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    vb_path = base / "state" / "verified_buyers.json"
    bb_path = base / "state" / "buy_boxes.json"
    buyers = []
    if vb_path.exists():
        doc = json.loads(vb_path.read_text(encoding="utf-8"))
        buyers = doc.get("buyers", []) if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
    boxes = {}
    if bb_path.exists():
        doc = json.loads(bb_path.read_text(encoding="utf-8"))
        raw = doc.get("boxes", {}) if isinstance(doc, dict) else {}
        if isinstance(raw, dict):
            boxes = raw
    return buyers, boxes


def _load_live_properties(base: Path) -> list[dict[str, Any]]:
    props: list[dict[str, Any]] = []
    ledger_p = desk_state.directory() / "deals_ledger.json"
    if not ledger_p.exists():
        ledger_p = base / "state" / "deals_ledger.json"
    if ledger_p.exists():
        try:
            doc = json.loads(ledger_p.read_text(encoding="utf-8"))
            for did, d in (doc.get("deals") or {}).items():
                if not isinstance(d, dict):
                    continue
                if str(d.get("stage") or "").upper() == "DEAD":
                    continue
                props.append({"source": "deals_ledger", "id": did, **d})
        except (OSError, ValueError):
            pass

    q_p = base / "data" / "overnight_drops" / "national_send_queue.json"
    if q_p.exists():
        try:
            doc = json.loads(q_p.read_text(encoding="utf-8"))
            rows = doc if isinstance(doc, list) else (doc.get("items") or doc.get("queue") or [])
            for r in rows:
                if isinstance(r, dict):
                    props.append({"source": "send_queue", **r})
        except (OSError, ValueError):
            pass

    for staged in sorted((base / "data" / "overnight_drops").glob("staged_free_refill_*.json"))[-2:]:
        try:
            doc = json.loads(staged.read_text(encoding="utf-8"))
            rows = doc if isinstance(doc, list) else (doc.get("candidates") or doc.get("items") or [])
            for r in rows:
                if isinstance(r, dict):
                    props.append({"source": staged.name, **r})
        except (OSError, ValueError):
            pass
    return props


def match_live(base: Path | None = None, *, confirmed_only: bool = True) -> dict[str, Any]:
    root = base or Path(__file__).resolve().parents[1]
    buyers, boxes = _load_buyers_and_boxes(root)
    selected = []
    for b in buyers:
        if not isinstance(b, dict):
            continue
        if confirmed_only and not (
            b.get("active_requirement")
            or b.get("email_verdict") == "LIVE_REPLY"
            or b.get("buy_box_received_at")
        ):
            continue
        selected.append(b)
    props = _load_live_properties(root)
    report: dict[str, Any] = {
        "buyers_evaluated": len(selected),
        "properties_evaluated": len(props),
        "matches": [],
        "unknown_candidates": [],
        "by_buyer": {},
    }
    for b in selected:
        bid = str(b.get("email") or b.get("phone") or b.get("name") or "").strip().lower()
        box = boxes.get(bid) or {}
        b_match = b_unk = b_no = 0
        for p in props:
            res = evaluate_match(p, b, box)
            label = str(p.get("street") or p.get("address") or p.get("id") or "")
            if res["status"] == "match":
                b_match += 1
                report["matches"].append({"property": label, "source": p.get("source"), "zip": _zip5(p.get("zip")), **res})
            elif res["status"] == "unknown":
                b_unk += 1
                if len(report["unknown_candidates"]) < 50:
                    report["unknown_candidates"].append({"property": label, "source": p.get("source"), "zip": _zip5(p.get("zip")), **res})
            else:
                b_no += 1
        report["by_buyer"][bid] = {
            "name": b.get("name") or "",
            "match": b_match,
            "unknown": b_unk,
            "no_match": b_no,
            "funding_verified": _buyer_funding_verified(b),
            "operator_only": bool(b.get("operator_only") or b.get("human_thread")),
        }
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Evidence-backed JSON-registry property-to-buyer matcher.")
    ap.add_argument("--match-live", action="store_true", help="Read-only match against live ledger, queue, and staged refills.")
    ap.add_argument("--all-buyers", action="store_true", help="Include unconfirmed buyers (default: confirmed/active only).")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.match_live:
        rep = match_live(confirmed_only=not args.all_buyers)
        if args.json:
            print(json.dumps(rep, indent=2, sort_keys=True))
        else:
            print(f"Evaluated {rep['buyers_evaluated']} buyers x {rep['properties_evaluated']} properties: "
                  f"{len(rep['matches'])} confirmed matches, {len(rep['unknown_candidates'])} unknown (missing inputs)")
            for bid, stats in rep["by_buyer"].items():
                print(f"  {bid:36s} match={stats['match']} unknown={stats['unknown']} no_match={stats['no_match']} funding_verified={stats['funding_verified']}")
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
