"""2026-11-19 operator decisions: the descending fee waterfall, the ARV-scaled end-buyer profit floor, the cash-spec tier, the
North Carolina profile, the ingest policy (every deal human only) and the operator's contract price as a hard ceiling.

Offline. Every number is invented ("Test St" fixtures); nothing here is a live deal."""
from __future__ import annotations

import pytest

from core import states as cs
from engine import offer_math as om
from engine import quant_pricing as qp
from engine import state_rules as sr
from scripts import ingest_scout_batch as ing
from tests.factories import make_lead

LADDER = [25000, 20000, 15000, 10000, 5000]
BASE = {"state": "FL", "address": "1 Test St", "city": "Tampa", "county": "Hillsborough", "zip": "33602", "ask": 230000,
        "arv": 320000, "rehab": 40000, "sqft": 1500, "taxes": 3200, "units": 1, "comps": 4}


def _clears(deal, price):
    """Independent check (not verify_deal): does the end buyer clear 18% and the ARV-scaled profit floor at this price?"""
    cfg = sr.costs_for_state(deal["state"], city=deal.get("city"), county=deal.get("county"))
    e = qp.buyer_economics(price, arv=deal["arv"], repairs=deal["rehab"], annual_taxes=deal.get("taxes"), cfg=cfg)
    return e.profit / e.total_investment >= 0.18 - 1e-9 and e.profit >= sr.profit_floor(deal["arv"])


# -- (1) the descending fee waterfall -----------------------------------------------------------------------------
@pytest.mark.parametrize("arv, rehab", [(150000, 20000), (190000, 30000), (250000, 35000), (320000, 40000), (450000, 60000),
                                         (650000, 80000)])
def test_the_waterfall_keeps_the_highest_fee_the_end_buyer_can_pay(arv, rehab):
    deal = {**BASE, "arv": arv, "rehab": rehab, "ask": int(arv * 0.9)}
    bm = sr.verify_deal({**deal, "max_offer": 50000}).numbers["buyer_max"]
    checked = 0
    for room in (3000, 6000, 9000, 12000, 17000, 22000, 31000):              # buyer_max minus our contract price
        contract = bm - room
        v = sr.verify_deal({**deal, "max_offer": contract})
        expect = next((f for f in LADDER if _clears(deal, contract + f)), None)
        assert (v.numbers["fee_tier"] if v.ok else None) == expect, (arv, room, v.reasons)
        if expect is None:
            assert not v.ok and any(r.startswith("fee_below_floor") for r in v.reasons)
        else:
            assert v.numbers["offer"] == contract + expect and v.numbers["fee"] == v.numbers["spread"] == expect
            checked += 1
            higher = [f for f in LADDER if f > expect]
            assert not any(_clears(deal, contract + f) for f in higher)       # nothing higher clears: it is the HIGHEST
    assert checked >= 3


def test_the_deals_own_fee_is_the_ceiling_of_the_ladder():
    bm = sr.verify_deal({**BASE, "max_offer": 50000}).numbers["buyer_max"]
    roomy = {**BASE, "max_offer": bm - 40000}                                 # the buyer could pay a $25,000 fee here
    assert sr.verify_deal(roomy).numbers["fee_tier"] == 25000
    for ceiling, tier in ((20000, 20000), (17500, 15000), (12000, 10000), (5000, 5000), (30000, 25000)):
        assert sr.verify_deal({**roomy, "fee": ceiling}).numbers["fee_tier"] == tier, ceiling
    # the gap between the all-in offer and the contract price is a ceiling too
    both = sr.verify_deal({**roomy, "offer": roomy["max_offer"] + 15000})
    assert both.numbers["fee_tier"] == 15000 and both.numbers["offer"] == roomy["max_offer"] + 15000
    # and the smaller of the two wins when they disagree
    assert sr.verify_deal({**roomy, "fee": 20000, "offer": roomy["max_offer"] + 10000}).numbers["fee_tier"] == 10000


def test_fee_below_floor_only_when_even_the_last_step_fails_and_min_spread_can_be_raised():
    bm = sr.verify_deal({**BASE, "max_offer": 50000}).numbers["buyer_max"]
    just = sr.verify_deal({**BASE, "max_offer": bm - 5000})
    assert just.ok and just.numbers["fee_tier"] == 5000                      # $5,000 of room is enough
    short = sr.verify_deal({**BASE, "max_offer": bm - 3000})
    assert not short.ok and short.tier == ""
    assert [r for r in short.reasons if r.startswith("fee_below_floor")] and "5,000 fee" in short.reasons[0]
    # an operator-raised floor removes the low steps
    mid = {**BASE, "max_offer": bm - 12000}
    assert sr.verify_deal(mid).numbers["fee_tier"] == 10000
    raised = sr.verify_deal(mid, min_spread=15000)
    assert not raised.ok and raised.reasons[0].startswith("fee_below_floor")
    assert sr.fee_ladder(15000) == [25000, 20000, 15000]


def test_the_ingester_default_floor_is_five_thousand_and_the_option_stays(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(ing, "MIN_SPREAD", None)
    bm = sr.verify_deal({**BASE, "max_offer": 50000}).numbers["buyer_max"]
    deal = _good(max_offer=bm - 5000, fee=5000)
    (tmp_path / "deals_batch1.json").write_text(json.dumps({"deals": [deal]}))
    assert ing.main(["--dir", str(tmp_path), "--no-dns", "--no-db"]) == 0           # default: a $5,000 fee is accepted
    assert ing.MIN_SPREAD == 5000
    assert len(json.loads((tmp_path / "note_overnight.json").read_text())) == 1
    assert ing.main(["--dir", str(tmp_path), "--no-dns", "--no-db", "--min-spread", "10000"]) == 0   # the option stays
    assert ing.MIN_SPREAD == 10000 and json.loads((tmp_path / "note_overnight.json").read_text()) == []
    assert "fee_below_floor" in (tmp_path / "ingest_report.md").read_text()


def test_the_buyout_fee_goes_down_to_five_thousand_and_honors_the_arv_scaled_profit_floor():
    assert om.MIN_BUYOUT_FEE == 5000
    assert om.buyout_fee(200_000, lambda f: 0.10) == 5_000
    assert om.buyout_fee(200_000, lambda f: 0.17 if f > 10_000 else 0.20) == 10_000

    class Econ:                                                              # the shape of quant_pricing.BuyerEconomics
        def __init__(self, roi, profit):
            self.roi, self.profit = roi, profit

    # ROI is fine at every fee; the profit falls $1 per dollar of fee. At ARV 400,000 the floor is $35,000
    at = lambda f: Econ(0.30, 62_000 - f)                                    # noqa: E731
    assert om.buyout_fee(200_000, at, arv=400_000) == 25_000                 # $37,000 profit at $25K clears $35K
    assert om.buyout_fee(200_000, at, arv=600_000) == 15_000                 # a $45K floor steps down to $17K room -> $15K
    assert om.buyout_fee(200_000, at, arv=150_000) == 25_000                 # a $20K floor leaves room
    # a bare ROI (no profit) cannot fail the profit half; without arv the profit is ignored
    assert om.buyout_fee(200_000, lambda f: 0.30, arv=600_000) == 25_000
    assert om.buyout_fee(200_000, at) == 25_000
    assert om.buyout_fee(200_000, at, arv=600_000, locked=12_000) == 12_000


# -- (2) the ARV-scaled profit floor ------------------------------------------------------------------------------
def test_the_four_profit_tiers_live_in_the_yaml_and_the_live_nj_floors_are_untouched():
    assert sr.profit_tiers() == [(200000.0, 20000.0), (300000.0, 25000.0), (500000.0, 35000.0), (None, 45000.0)]
    assert [sr.profit_floor(a) for a in (199999, 200000, 299999, 300000, 499999, 500000)] == \
        [20000, 25000, 25000, 35000, 35000, 45000]
    # quant_pricing keeps its own live floors (changing them would reprice every live NJ offer): $45,000 and 15%
    eb = qp.costs()["end_buyer"]
    assert float(eb["min_profit"]) == 45000 and float(eb["min_roi"]) == 0.15


def test_a_low_arv_deal_clears_at_the_low_profit_floor_that_the_old_45k_rule_rejected():
    deal = {**BASE, "arv": 190000, "ask": 120000, "rehab": 20000}
    bm = sr.verify_deal({**deal, "max_offer": 40000}).numbers["buyer_max"]
    v = sr.verify_deal({**deal, "max_offer": bm - 12000})
    assert v.ok and v.numbers["profit_floor"] == 20000 and v.numbers["profit_at_offer"] < 45000


# -- (3) the cash-spec tier ----------------------------------------------------------------------------------------
def _good(**kw):
    d = {**BASE, "max_offer": 150000, "fee": 15000, "agent_email": "pat@brokerage.example", "mls_number": "T1",
         "source_url": "https://example.com/1", "notes": "as-is", "beds": 3, "baths": 2}
    d.update(kw)
    return {k: v for k, v in d.items() if v is not None}


def _ingest(*deals):
    raws = [ing.Raw("deal", "deals_batch1.json", d) for d in deals]
    return ing.ingest(raws, dns_check=lambda e: None, ask_cap=900000)


def test_thin_evidence_makes_a_deal_pass_cash_spec_and_never_a_plain_pass():
    for thin, why in (({"comps": 2}, "fewer than 3 comps"), ({"sqft": None}, "no sqft"), ({"comps": None}, "fewer than 3 comps")):
        v = sr.verify_deal({k: x for k, x in {**BASE, "max_offer": 150000, "fee": 15000, **thin}.items() if x is not None})
        assert v.ok and v.tier == "PASS_CASH_SPEC" and why in v.numbers["cash_spec_reasons"], thin
    full = sr.verify_deal({**BASE, "max_offer": 150000, "fee": 15000})
    assert full.ok and full.tier == "PASS" and "cash_spec_reasons" not in full.numbers


def test_an_arv_far_above_the_ask_on_thin_comps_is_cash_spec_not_a_reject(monkeypatch):
    deal = {**BASE, "ask": 150000, "arv": 320000, "max_offer": 150000, "fee": 15000}      # ARV 2.1 x the ask
    assert sr.floors()["thin_arv_as_cash_spec"]
    thin = sr.verify_deal({**deal, "comps": 2})
    assert thin.ok and thin.tier == "PASS_CASH_SPEC" and any("1.6 x the ask" in r for r in thin.numbers["cash_spec_reasons"])
    assert sr.verify_deal({**deal, "comps": 3}).tier == "PASS"                              # 3 comps back the ARV
    # it still has to clear every buyer floor: the tier never lets a failing deal in
    bad = sr.verify_deal({**deal, "comps": 2, "max_offer": 250000})
    assert not bad.ok and bad.reasons[0].startswith("fee_below_floor")
    # the switch restores the old hard reject
    monkeypatch.setitem(sr._raw()["deal_floors"], "thin_arv_as_cash_spec", False)
    old = sr.verify_deal({**deal, "comps": 2})
    assert not old.ok and any("1.6 x the ask" in r for r in old.reasons)


def test_a_cash_spec_item_is_human_only_flagged_and_closed_to_the_offer_path():
    out = _ingest(_good(comps=2))
    r = out.results[0]
    assert r.ok and r.tier == "PASS_CASH_SPEC"
    spec = out.items[0]["upsert_lead"]
    assert spec["human_only"] is True and spec["skip_direct_offer"] is True and "cash_buyer_only" in spec["risk_flags"]
    assert "CASH BUYER ONLY" in spec["notes"] and "fee tier $15,000" in spec["notes"]
    assert any("PASS_CASH_SPEC" in w for w in r.warnings)
    plain = _ingest(_good()).items[0]["upsert_lead"]
    assert "cash_buyer_only" not in plain.get("risk_flags", []) and "skip_direct_offer" not in plain
    # the scout's own label counts as well, even with strong evidence
    labelled = _ingest(_good(gate_status="PASS_CASH_SPEC")).items[0]["upsert_lead"]
    assert "cash_buyer_only" in labelled["risk_flags"] and labelled["human_only"] is True
    assert "PASS_CASH_SPEC" in ing.build_report(_ingest(_good(comps=2)))


def test_the_offer_path_refuses_a_cash_buyer_only_lead(db):
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=340000, assumptions={"quant": {"buyer_max": 300000}})
    open_ = om.firm_offer(lead, db)
    assert open_.offer and open_.tier != "skip"
    lead.property.raw_json = {**(lead.property.raw_json or {}), "risk_flags": ["septic", "Cash_Buyer_Only"]}
    shut = om.firm_offer(lead, db)
    assert shut.tier == "skip" and shut.offer is None and shut.final is None and "cash-buyer-only" in shut.reasons[0]


# -- (4) North Carolina --------------------------------------------------------------------------------------------
def test_nc_is_a_supported_attorney_closing_state_with_the_matrix_rules():
    assert sr.supported_states() == ["NJ", "NY", "PA", "FL", "TX", "GA", "OH", "IN", "NC", "WI", "MS"]
    assert sr.blocked_states() == ["IL", "OK", "SC"]                          # still blocked
    p = sr.profile("NC")
    assert (p.code, p.name, p.attorney_review, p.review_days) == ("NC", "North Carolina", False, 0)
    assert (p.close_days_min, p.close_days_max) == (14, 21) and p.assignable and p.live
    assert p.market_contract_only is True and p.outreach_cleared is False
    assert "attorney" in p.contract_type.lower() and p.sources and all(u.startswith("https://") for u in p.sources)
    text = " ".join(p.compliance_notes + p.verify_notes)
    assert "105-228.30" in text and "93A-2" in text and "UNVERIFIED" in text and "H797" in text
    assert cs.state_for_zip("27601") == cs.state_for_zip("28202") == sr.state_for_zip("28909") == "NC"
    assert cs.state_for_zip("27006") == "NC" and cs.state_for_zip("26999") is None and cs.state_for_zip("29401") == "SC"
    assert cs.normalize("north carolina") == "NC" and cs.assignable("NC") and "North Carolina closing attorney" in \
        " ".join(cs.follow_terms("NC"))
    assert sr.check_state("NC") == (True, "") and not sr.is_blocked("NC")


def test_outreach_cleared_is_true_only_for_nj_and_ny_and_market_contract_only_only_for_nc():
    cleared = {c: sr.profile(c).outreach_cleared for c in sr.supported_states()}
    assert cleared == {"NJ": True, "NY": True, "PA": False, "FL": False, "TX": False, "GA": False, "OH": False, "IN": False,
                       "NC": False, "WI": False, "MS": False}
    assert {c for c in sr.supported_states() if sr.profile(c).market_contract_only} == {"NC"}
    assert not any(sr.profile(c).outreach_cleared for c in sr.blocked_states())


def test_nc_is_priced_with_the_excise_tax_as_a_seller_cost():
    cfg = sr.costs_for_state("NC", county="Wake")
    assert cfg["state_code"] == "NC"
    tt = qp.transfer_tax(400000, cfg)
    assert tt.seller == pytest.approx(800.0) and tt.buyer == 0.0               # $1 per $500 = 0.2%, the seller pays it
    assert qp.resale_costs(400000, cfg).total == pytest.approx(400000 * 0.057, abs=1.0)   # 5% + 0.5% + 0.2%
    assert qp.costs_for("NC")["state_code"] == "NC"                            # never the NJ Realty Transfer Fee table
    nj = qp.resale_costs(400000, qp.costs_for("NJ")).total
    assert qp.resale_costs(400000, cfg).total != nj
    v = sr.verify_deal({**BASE, "state": "NC", "zip": "27601", "city": "Raleigh", "county": "Wake", "max_offer": 150000,
                        "fee": 15000})
    assert v.numbers["state"] == "NC" and v.numbers["resale_cost_pct"] == pytest.approx(0.057, abs=0.001) and v.ok
    with pytest.raises(ValueError):
        sr.costs_for_state("SC")


# -- (5) the ingest policy -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("state, zip_code, city, county", [("TX", "75201", "Dallas", "Dallas"), ("OH", "43215", "Columbus", "Franklin"),
                                                           ("NC", "27601", "Raleigh", "Wake"), ("GA", "30301", "Atlanta", "Fulton"),
                                                           ("IN", "46204", "Indianapolis", "Marion"),
                                                           ("FL", "33602", "Tampa", "Hillsborough")])
def test_an_out_of_state_deal_is_always_human_only_and_says_outreach_is_not_cleared(state, zip_code, city, county):
    out = _ingest(_good(state=state, zip=zip_code, city=city, county=county, human_only=False, gate_status="PASS"))
    assert out.results[0].ok, out.results[0].reasons
    spec = out.items[0]["upsert_lead"]
    assert spec["human_only"] is True and "outreach_cleared false" in spec["notes"]
    assert any("human_only forced on" in w for w in out.results[0].warnings)


def test_the_report_counts_states_tiers_reason_codes_and_the_fee_histogram():
    bm = sr.verify_deal({**BASE, "max_offer": 50000}).numbers["buyer_max"]
    out = _ingest(_good(max_offer=bm - 40000, fee=25000, address="1 Test St"),
                  _good(max_offer=bm - 12000, fee=25000, address="2 Test St", comps=2),
                  _good(max_offer=bm - 3000, fee=25000, address="3 Test St"),
                  _good(address="4 Test St", agent_email=None),
                  _good(state="NC", zip="27601", city="Raleigh", county="Wake", address="5 Test St"))
    report = ing.build_report(out)
    assert "- Deals: 5 read, 3 accepted, 2 rejected" in report
    assert "- fee_below_floor (even the minimum fee does not clear; every other check passed): 1" in report
    assert "- PASS_CASH_SPEC (accepted as cash-buyer-only, human only): 1" in report
    assert "FL 2/2" in report and "NC 1/0" in report
    assert "Accepted deals by tier: PASS 2, PASS_CASH_SPEC 1" in report
    assert "$25,000 x 1" in report and "$10,000 x 1" in report
    assert "fee_below_floor 1" in report and "no_agent_contact 1" in report
    assert ing.reason_code("fee_below_floor: x") == "fee_below_floor" and ing.reason_code("something new") == "other"


# -- (6) the operator's contract price is a hard ceiling -----------------------------------------------------------
def test_the_operators_max_offer_caps_the_offer_and_the_final(db):
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=340000, assumptions={"quant": {"buyer_max": 300000}})
    free = om.firm_offer(lead, db)
    assert free.final == 295000 and free.offer == 290000
    lead.property.raw_json = {**(lead.property.raw_json or {}), "operator_max_offer": 262000}
    capped = om.firm_offer(lead, db)
    assert capped.final == 262000 and capped.offer == 262000 and capped.opening == 262000 and capped.tier == "firm"
    lead.property.raw_json = {**lead.property.raw_json, "operator_max_offer": 250000}      # a cap this low is out of reach
    far = om.firm_offer(lead, db)
    assert far.final == 250000 and far.opening == 250000 and far.offer is None and far.tier != "firm"
    lead.property.raw_json = {**lead.property.raw_json, "operator_max_offer": 280000}
    mid = om.firm_offer(lead, db)
    assert mid.final == 280000 and mid.offer == 280000
    lead.property.raw_json = {**lead.property.raw_json, "operator_max_offer": 400000}       # above the desk's own numbers: no effect
    assert om.firm_offer(lead, db).final == free.final and om.firm_offer(lead, db).offer == free.offer
    assert om.operator_max_offer(lead.property) == 400000


@pytest.mark.parametrize("raw", [None, {}, {"operator_max_offer": 0}, {"operator_max_offer": -5}, {"operator_max_offer": "abc"},
                                 {"operator_max_offer": float("nan")}, {"operator_max_offer": float("inf")}])
def test_a_missing_or_unreadable_operator_max_offer_is_no_ceiling(raw):
    class P:
        raw_json = raw

    assert om.operator_max_offer(P()) is None
