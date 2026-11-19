"""The 2026-11-15 tri-state expansion: New Jersey, Eastern Pennsylvania and Downstate New York.

State detection; state-aware buyer pricing (NJ Realty Transfer Fee unchanged; PA state + local transfer tax split 50/50,
Philadelphia 4.578%; NY 0.4% + city taxes seller-paid, attorney costs, a longer hold); the state's LOI and offer words
(PA: 10-business-day due diligence, direct purchase, never assigned; NY: attorney-drafted contract + inspection before
execution); the listing's own tax bill; the harvest rotation with listing-only properties outside NJ; the investor-agent
roster per county; the global clone ranking with a county / agent diversity cap."""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

import agents.scrapers.stale_listing_distress_agent as sl
from core.config import settings
from core.states import assignable, follow_terms, property_state, state_for_zip
from db.models import Listing, Property, SignalType, SwarmState
from engine import contracts
from engine import deal_locks as dl
from engine import homeharvest_provider as hh
from engine import lead_scoring as ls
from engine import listing_facts as lf
from engine import quant_pricing as qp
from tests.factories import add_contact, make_lead
from tests.test_listing_supply import FakeGIS, FakeListings
from tests.test_reply_negotiator import operator  # noqa: F401 - pytest fixture

PHILLY = {"county": "Philadelphia", "municipality": "PHILADELPHIA", "city": "Philadelphia", "zip_code": "19134",
          "mun_code": None, "state_code": "PA", "property_class": None, "assessed_total": None}
YONKERS = {"county": "Westchester", "municipality": "YONKERS", "city": "Yonkers", "zip_code": "10701",
           "mun_code": None, "state_code": "NY", "property_class": None, "assessed_total": None}


# -- which state ----------------------------------------------------------------------------------------------------
def test_state_comes_from_the_stored_code_then_the_zip_then_new_jersey():
    assert (state_for_zip("07106"), state_for_zip("08401"), state_for_zip("19134"), state_for_zip("18101"),
            state_for_zip("10701"), state_for_zip("11550"), state_for_zip("12550")) == \
        ("NJ", "NJ", "PA", "PA", "NY", "NY", "NY")
    assert state_for_zip(None) is None and state_for_zip("94103") is None
    assert property_state(SimpleNamespace(state_code=None, zip_code="19120")) == "PA"
    assert property_state(SimpleNamespace(state_code="NY", zip_code=None)) == "NY"
    assert property_state(SimpleNamespace(state_code=None, zip_code=None)) == "NJ"
    assert assignable("NJ") and assignable("NY") and not assignable("PA")


def test_every_rotation_zip_sits_in_the_state_its_group_says():
    groups = sl.rotation_groups()
    assert {g[1] for g in groups} == {"NJ", "PA", "NY"} and len(groups) >= 10      # Philadelphia city on hold
    core = {str(z) for z in sl.stale_cfg()["zips"]}
    for name, state, zips in groups:
        assert all(state_for_zip(z) == state for z in zips), name
        assert not set(zips) & core, name


# -- pricing --------------------------------------------------------------------------------------------------------
def test_new_jersey_pricing_is_unchanged():
    assert qp.costs_for("NJ") is qp.costs() and qp.costs_for(None) is qp.costs()
    a = qp.quant_offer(arv=400000, repairs=50000, ask=330000, county="Union")
    b = qp.quant_offer(arv=400000, repairs=50000, ask=330000, county="Union", state="NJ")
    assert a.to_json() == b.to_json() and a.resale.rtf == qp.realty_transfer_fee(400000)
    assert qp.realty_transfer_fee(350000) == 2105.0 and qp.transfer_tax(350000).buyer == 0.0


def test_pennsylvania_transfer_tax_is_state_plus_local_split_with_philadelphia_at_4578():
    philly = qp.costs_for("PA", city="Philadelphia", county="Philadelphia")
    t = qp.transfer_tax(500000, philly)
    assert (t.seller, t.buyer) == (11445.0, 11445.0)                          # 4.578% split 50/50
    allentown = qp.transfer_tax(500000, qp.costs_for("PA", city="Allentown", county="Lehigh"))
    assert (allentown.seller, allentown.buyer) == (6250.0, 6250.0)            # 1% state + 1.5% local
    norristown = qp.transfer_tax(500000, qp.costs_for("PA", city="Norristown", county="Montgomery"))
    assert norristown.seller == 5000.0                                         # the usual 2%
    assert philly["end_buyer"]["default_effective_tax_rate"] == 0.014           # Philadelphia's 1.3998%
    # the end buyer pays half the tax buying and half reselling, so Philadelphia's solve is the lowest
    solve = {c: qp.solve_buyer_max(arv=400000, repairs=50000, cfg=qp.costs_for("PA", city=c))[0]
             for c in ("Philadelphia", "Allentown", "Norristown")}
    assert solve["Philadelphia"] < solve["Allentown"] < solve["Norristown"]


def test_new_york_seller_pays_state_and_city_tax_buyer_pays_mansion_tax_and_attorneys_cost_more():
    yonkers = qp.costs_for("NY", city="Yonkers", county="Westchester")
    t = qp.transfer_tax(500000, yonkers)
    assert (t.seller, t.buyer) == (9500.0, 0.0)                                 # 0.4% + 1.5% Yonkers, seller pays
    assert qp.transfer_tax(1_100_000, qp.costs_for("NY")).buyer == 11000.0     # the 1% mansion tax at $1M+
    q = qp.quant_offer(arv=400000, repairs=50000, ask=330000, county="Westchester", state="NY", city="Yonkers")
    assert q.resale.state == "NY" and q.resale.transfer_tax == 7600.0 and q.resale.seller_closing == 3700.0
    assert q.buyer.holding_months == 7 and q.buyer.buyer_closing > 3000           # the buyer's attorney is in
    assert q.alpha.level == "default" and "no recorded-purchase calibration in NY" in q.alpha.notes[0]
    assert any("NY costs" in n for n in q.notes)


def test_the_underwriter_prices_a_pennsylvania_house_with_pennsylvania_costs(db):
    from engine.underwriter import price_deal
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, **PHILLY)
    om, extra = price_deal(lead.property, arv=300000, repairs=40000, debt=None, cfg=dict(settings().deal), frfpa=False,
                           fmv=None)
    q = extra["quant"]
    assert q["state"] == "PA" and q["resale"]["transfer_tax"] == round(300000 * 0.04578 / 2, 2)
    assert any("PA costs" in n for n in q["notes"])


# -- the LOI and the offer words -------------------------------------------------------------------------------------
def _with_agent(db, lead):
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone="2155550100", email="pat@broker.test",
                company="Liberty Realty")
    return lead


def _text(doc) -> str:
    out = []
    for kind, val in doc.blocks:
        if isinstance(val, list):
            out += [" ".join(map(str, x)) if isinstance(x, list) else str(x) for x in val]
        else:
            out.append(str(val))
    return "\n".join(out)


def test_pennsylvania_loi_has_due_diligence_and_a_direct_purchase_never_assigned(db, operator):
    lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, **PHILLY))
    text = _text(contracts.build_loi(lead, 200000, date(2026, 11, 16)))
    assert "10 business days after the agreement of sale is signed" in text and "full refund of the deposit" in text
    assert "not assigned or sold to anyone for a fee" in text and "joint-venture entity" in text
    assert "and/or assigns" not in text and "attorney-review period" not in text and "Block" not in text
    assert "split equally between Buyer and Seller" in text and ", PA 19134" in text
    assert not contracts.contract_gate(lead, "psa", 200000).allowed          # the NJ PSA form is never drafted here
    who = dl.disclosure(db, lead.id, "Garden State Home Buyers LLC")
    assert "not assigned" in who and "may assign" not in who
    assert dl.buyer_name(db, lead.id) == "Garden State Home Buyers LLC"
    assert any("not assigned" in t for t in follow_terms("PA"))


def test_new_york_loi_is_subject_to_the_attorney_contract_and_inspection_before_execution(db, operator):
    lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=520000, **YONKERS))
    text = _text(contracts.build_loi(lead, 410000, date(2026, 11, 16)))
    assert ("subject to a formal contract of sale drafted by the Seller's attorney and reviewed and approved by the "
            "Buyer's attorney") in text
    assert "10-business-day physical inspection of the property prior to contract execution" in text
    assert "Seller pays the New York State real estate transfer tax" in text and "attorney-review period" not in text


def test_new_jersey_loi_keeps_attorney_review(db, operator):
    lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=380000))
    text = _text(contracts.build_loi(lead, 300000, date(2026, 11, 16)))
    assert "three-business-day attorney-review period" in text and "NJ Realty Transfer Fee" in text


def test_openers_outside_new_jersey_ask_about_a_contract_not_attorney_review(db, operator):
    from engine import agent_outreach as ao
    lead = _with_agent(db, make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, **PHILLY))
    p = ao.build_opener(lead)
    assert "attorney review" not in p.email_body and "under contract" in p.email_body
    assert "attorney review" not in p.sms_text and "under contract" in p.phone_script[1]
    assert "Pennsylvania rules" in ao.agent_terms_line("PA") and "NJ rules" in ao.agent_terms_line()


# -- the listing's own tax bill ----------------------------------------------------------------------------------------
def test_stated_and_payload_taxes_fill_a_house_with_no_tax_record(db):
    assert lf.taxes_stated("Taxes: $6,432. Sold as-is.") == 6432 and lf.taxes_stated("taxes $450/mo") == 5400
    assert lf.taxes_stated("Transfer tax $4,000 paid by buyer") is None and lf.taxes_stated("Low taxes!") is None
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, annual_taxes=None,
                     listing_text="Philly rowhome, sold as-is. RE taxes approx $2,950.", **PHILLY)
    lst = db.query(Listing).filter_by(property_id=lead.property_id).one()
    lst.raw_json = {"tax": 3120}                                   # the Realtor.com payload's latest tax wins
    db.commit()
    out = lf.enrich(db, limit=None)
    db.commit()
    assert out["taxes_found"] == 1 and lead.property.annual_taxes == 3120 and lf.parsed(lst)["taxes"] == 3120


# -- the harvest: rotation and listing-only properties ---------------------------------------------------------------
@pytest.fixture()
def harvest(monkeypatch):
    hh.clear_block()
    fake = FakeListings()
    monkeypatch.setattr(hh, "active_listings", fake)
    monkeypatch.setattr(sl, "NJGISClient", FakeGIS)
    cfg = {**settings()["stale_listings"], "zips": ["07106"], "include_auto_expansion": False,
           "rotation": {"groups_per_run": 1, "max_minutes": 15,
                        "groups": {"pa_test": {"state": "PA", "zips": ["19134"]},
                                   "ny_test": {"state": "NY", "zips": ["10701"]}}}}
    monkeypatch.setitem(settings(), "stale_listings", cfg)
    yield fake
    hh.clear_block()


def _row(ref, zip_code, city, county, state, *, ptype="multi_family", text="Legal 2-family, sold as-is. Tenants."):
    n = int("".join(ch for ch in ref if ch.isdigit()) or 1)
    return {"property_id": ref, "url": f"https://listing.test/{ref}", "status": "for_sale", "address": f"{n} Sample St",
            "city": city, "state": state, "zip": zip_code, "property_type": ptype, "beds": 4, "baths": 2,
            "sqft": 1800, "year_built": 1920, "list_price": 260000, "days_on_market": 20, "price_reduced": None,
            "description": text, "lat": 40.0, "lon": -75.1, "mls": "TREND",
            "last_sale_price": 120000, "last_sale_date": (date.today() - timedelta(days=200)).isoformat(),
            "raw": {"location": {"county": {"name": county}}, "tax": 2400,
                    "advertisers": [{"name": "Lee Broker", "email": "lee@liberty.test",
                                     "phones": [{"number": "215-555-0111", "type": "Mobile"}],
                                     "broker": {"name": "Liberty Realty"}}]}}


def test_rotation_harvests_one_group_a_run_and_pa_listings_become_listing_only_properties(db, harvest):
    harvest.pages = {"19134": [_row("P101", "19134", "Philadelphia", "Philadelphia", "PA")],
                     "10701": [_row("Y201", "10701", "Yonkers", "Westchester", "NY")]}
    run = sl.StaleListingDistressAgent().execute()
    assert run.status == "success" and harvest.calls == ["07106", "19134"]
    assert run.metrics_json["rotation_groups"] == ["pa_test"] and run.metrics_json["rotation_groups_done"] == 1
    db.expire_all()
    prop = db.query(Property).filter(Property.zip_code == "19134").one()
    assert prop.state_code == "PA" and prop.county == "Philadelphia" and "-LISTING-" in prop.parcel_id
    assert prop.parcel_id.startswith("PA-PHILADELPHIA-") and prop.annual_taxes == 2400 and prop.sqft == 1800
    assert prop.dwellings == 2 and prop.lead is not None
    assert any(s.signal_type == SignalType.STALE_LISTING and s.active for s in prop.signals)
    assert db.get(SwarmState, sl.ROTATION_KEY).value_json["next"] == 1
    sl.StaleListingDistressAgent().execute()                         # the next morning: the New York group
    db.expire_all()
    assert harvest.calls[-1] == "10701"
    ny = db.query(Property).filter(Property.zip_code == "10701").one()
    assert ny.state_code == "NY" and ny.county == "Westchester"


def test_the_night_run_harvests_only_the_next_expansion_group(db, harvest):
    harvest.pages = {"10701": [_row("Y301", "10701", "Yonkers", "Westchester", "NY")]}
    db.add(SwarmState(key=sl.ROTATION_KEY, value_json={"next": 1}))
    db.commit()
    run = sl.StaleListingDistressAgent(rotation_only=True, rotation_groups=1, rotation_minutes=15).execute()
    assert harvest.calls == ["10701"] and run.metrics_json["rotation_groups_done"] == 1    # no core ZIPs at night
    db.expire_all()
    assert db.get(SwarmState, sl.ROTATION_KEY).value_json["next"] == 0


def test_a_cut_off_group_is_tried_again_the_next_run(db, harvest, monkeypatch):
    harvest.pages = {"19134": RuntimeError("boom")}
    sl.StaleListingDistressAgent().execute()
    db.expire_all()
    st = db.get(SwarmState, sl.ROTATION_KEY)
    assert st is None or st.value_json.get("next", 0) == 0          # not harvested in full: the cursor stays


# -- the roster and the ranking ---------------------------------------------------------------------------------------
def test_pennsylvania_agents_get_a_county_roster_without_any_deed_records(db):
    from engine import deal_desk as dd
    for i in range(3):
        lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=240000, dwellings=2,
                         listing_text="Legal 2-family, sold as-is, needs work.", **{**PHILLY, "zip_code": "19134"})
        add_contact(db, lead, contact_type="LISTING_AGENT", name=f"Agent {i}", phone=None,
                    email=f"agent{i}@liberty.test", company="Liberty Realty")
    db.commit()
    roster = dd.county_roster(db, "Philadelphia")
    assert len(roster) == 3 and all(a["score"] > 0 and a["multis"] == 1 for a in roster)
    assert dd.county_rosters(db, minimum=3)["roster_ready"] >= 1


def _cs(lead_id, county, state="NJ", tier=1, score=50.0):
    return ls.CloneScore(lead_id=lead_id, score=score, ratio=0.8, eligible=True, tier=tier,
                         facts={"county": county, "state": state})


def test_the_global_ranking_caps_one_county_and_one_agent_in_the_day_s_openers():
    ranked = [_cs(i, "Essex") for i in range(1, 6)] + [_cs(10, "Philadelphia", "PA"), _cs(11, "Westchester", "NY")]
    c = {"cap_slots": 4, "county_cap_share": 0.5, "agent_cap": 1}
    order = [s.lead_id for s in ls.diversify(ranked, c, {})]
    assert order[:4] == [1, 2, 10, 11] and order[4:] == [3, 4, 5]     # Essex held to 2 of the 4 slots
    agents = {1: "pat@x.test", 2: "pat@x.test", 10: "lee@y.test"}
    order = [s.lead_id for s in ls.diversify(ranked, {**c, "county_cap_share": 1.0}, agents)]
    assert order[:4] == [1, 3, 4, 5] and 2 in order[4:]               # one listing per agent up front
    assert [s.lead_id for s in ls.diversify(ranked, {"cap_slots": 0}, {})] == [s.lead_id for s in ranked]


def test_the_flipper_profit_spread_lifts_a_deal_inside_its_tier(db, monkeypatch):
    monkeypatch.setitem(settings(), "clone", {**settings()["clone"], "tiers": True, "spread_weight": 1.0,
                                              "spread_max": 8})
    fees = __import__("engine.offer_math", fromlist=["fees"]).fees()[0]
    thin = make_lead(db, sheriff_days=None, stale_listing=True, list_price=500000, dwellings=2,
                     listing_text="Two family, tenants in place.", county="Monmouth", city="Asbury Park",
                     assumptions={"quant": {"buyer_max": 400000 + fees, "buyer": {"profit": 46000}}})
    rich = make_lead(db, sheriff_days=None, stale_listing=True, list_price=500000, dwellings=2,
                     listing_text="Two family, tenants in place.", county="Monmouth", city="Asbury Park",
                     assumptions={"quant": {"buyer_max": 400000 + fees, "buyer": {"profit": 95000}}})
    db.commit()
    a, b = ls.score(db, thin), ls.score(db, rich)
    assert a.tier == b.tier == 1 and b.score - a.score == pytest.approx(5.0, abs=0.1)
    assert "flipper profit $95K" in b.parts
    assert [s.lead_id for s in ls.eligible(db, [thin, rich])] == [rich.id, thin.id]


def test_the_harvest_task_asks_for_every_rotation_group(db):
    """2026-11-15: desk task `harvest` asked for 10 groups but the plan only ever shrank, so it harvested one."""
    every = sl.rotation_plan(db, per_run=99)
    assert len(every) == len(sl.rotation_groups()) == 10
    assert len(sl.rotation_plan(db)) == 1                                        # the daily rotation is unchanged


@pytest.mark.parametrize("text", ["Everything is pretty much old, contracts went out", "Contracts are out",
                                  "We are out for signature", "contracts signed, sorry"])
def test_new_york_contract_wording_reads_as_under_contract(text):
    """2026-11-15, 91 Fixture Ave: "contracts went out" (the seller's attorney sent the contract for signing) waited for a
    person; it is under contract, so the desk answers it with the backup / first-call note by itself."""
    from engine import reply_negotiator as rn
    assert "UNDER_CONTRACT" in rn.parse_reply(text).intents


def test_asking_for_a_contract_is_not_under_contract():
    from engine import reply_negotiator as rn
    assert "UNDER_CONTRACT" not in rn.parse_reply("Please send a contract out to my attorney").intents
