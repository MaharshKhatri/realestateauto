"""Read-only review aids. Calculations never confer approval or change the ledger."""

from decimal import ROUND_DOWN, Decimal

from . import MARKETS


def scenario(
    *,
    market,
    arv,
    repairs,
    taxes,
    seller_net,
    seller_costs,
    other_costs,
    fee_floor,
    fee_target,
    round_number=1,
    party_conflict=False,
):
    """Inputs in USD cents. Pass known fixed deductions only. No offer is generated."""
    if (
        market not in MARKETS
        or type(round_number) is not int
        or not 1 <= round_number <= 4
        or party_conflict is not False
    ):
        return {"state": "review", "reason": "scope_or_conflict"}
    if (
        any(
            type(n) is not int or n < 0 or n > 10**13
            for n in (
                arv,
                repairs,
                taxes,
                seller_net,
                seller_costs,
                other_costs,
                fee_floor,
                fee_target,
            )
        )
        or not arv
        or fee_floor > fee_target
    ):
        return {"state": "review", "reason": "input_evidence"}
    try:
        from engine.quant_pricing import costs_for, solve_buyer_max

        state = MARKETS[market][0]
        cfg = costs_for(state, city=market)
        if cfg.get("state_code") != state:
            return {"state": "review", "reason": "no_verified_cost_profile"}
        amount, binding = solve_buyer_max(
            arv=arv / 100, repairs=repairs / 100, annual_taxes=taxes / 100, cfg=cfg
        )
        value = Decimal(str(amount))
        if not value.is_finite() or value <= 0:
            return {"state": "review", "reason": "no_supported_ceiling"}
        ceiling = int((value * 100).to_integral_value(rounding=ROUND_DOWN))
    except (ImportError, OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return {"state": "review", "reason": "pricing_unavailable"}
    gross = seller_net + seller_costs
    room = ceiling - gross - other_costs
    if room < fee_floor:
        return {
            "state": "review",
            "reason": "ceiling_or_fee_floor",
            "ceiling_cents": ceiling,
            "shortfall_cents": fee_floor - room,
        }
    return {
        "state": "operator_review",
        "basis": binding,
        "ceiling_cents": ceiling,
        "required_gross_cents": gross,
        "fee_cents": min(room, fee_target),
        "target_supported": room >= fee_target,
        "binding_authority": False,
        "cleared_proceeds_cents": None,
    }


def closing_review(evidence):
    """Identify missing evidence, never promote proposed terms to execution."""
    if evidence.get("withdrawn") is True:
        return {
            "state": "withdrawn",
            "open": ["refund_reconciliation"]
            if not evidence.get("refund_receipt_ref")
            else [],
            "contact_permitted": False,
            "recognized_revenue_cents": None,
        }
    stages = [
        (
            "agreement_review",
            (
                "property_ref",
                "parties_ref",
                "terms_ref",
                "operator_approval_ref",
                "jurisdiction_review_ref",
            ),
        ),
        (
            "execution_review",
            ("signed_contract_ref", "assignment_rights_ref", "milestones_ref"),
        ),
        ("buyer_review", ("buyer_bid_ref", "funds_evidence_ref")),
        (
            "assignment_review",
            ("signed_assignment_ref", "deposit_receipt_ref", "title_ack_ref"),
        ),
        ("settlement_review", ("settlement_statement_ref", "cost_reconciliation_ref")),
        ("clearing_review", ("bank_receipt_ref", "unrestricted_cash_ref")),
    ]
    for stage, keys in stages:
        absent = [
            k
            for k in keys
            if not isinstance(evidence.get(k), str) or not evidence[k].strip()
        ]
        if absent:
            return {
                "state": stage,
                "missing": absent,
                "contact_permitted": False,
                "recognized_revenue_cents": None,
            }
    return {
        "state": "ledger_owner_review",
        "contact_permitted": False,
        "recognized_revenue_cents": None,
    }


def review_scores(rows, expected):
    ids = {r["thread_id"] for r in rows}
    if len(rows) != expected or len(ids) != expected or not all(ids) or expected < 1:
        return {"complete": False, "pass": False}
    dimensions = ("grounded", "tone", "one_ask", "no_invention", "next_step")
    passed = sum(
        all(r.get(k) is True for k in dimensions) and bool(r.get("reviewer"))
        for r in rows
    )
    return {
        "complete": True,
        "passed": passed,
        "total": expected,
        "pass": passed * 10 >= expected * 9,
    }


def canary_review(rows):
    ids = {r["message_id"] for r in rows}
    complete = (
        len(rows) == len(ids) == 50
        and all(ids)
        and all(
            r.get("internal") is True
            and r.get("carrier_rejection") is False
            and r.get("status") in {"delivered", "failed"}
            for r in rows
        )
    )
    delivered = sum(r.get("status") == "delivered" for r in rows)
    return {
        "delivered": delivered,
        "pass": bool(complete and delivered >= 45),
        "live_send_permitted": False,
    }
