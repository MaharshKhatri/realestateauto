"""upsert_lead (a scouted house becomes a lead) and the note runner's per-item status (2026-11-18)."""
from __future__ import annotations

import pytest

from agents.scrapers import njgis_client
from db.models import Lead
from engine import cloud_desk as cd
from engine import deal_locks as dl
from engine import lead_seed
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture

KEY = "k" * 32


class NoParcel:
    """NJGIN finds nothing: the house stays a listing-only property."""
    def resolve_municipality(self, county, town):
        return None

    def find_by_address(self, county, street, mun=None):
        return None


class NoUnderwrite:
    def underwrite(self, session, prop):
        return None


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(njgis_client, "NJGISClient", lambda *a, **k: NoParcel())
    import engine.underwriter as uw
    monkeypatch.setattr(uw, "Underwriter", lambda *a, **k: NoUnderwrite())
    monkeypatch.setattr(uw, "_default_listing_provider", lambda *a, **k: None)


SPEC = {"address": "13 White Oak Dr", "city": "Lodi", "county": "Bergen", "state": "NJ", "zip": "07644", "list_price": 530000,
        "mls_number": "22600001", "arv": 700000, "est_rehab": 90000, "max_seller_offer": 425000,
        "agent_name": "John DeNobile", "agent_email": "jd@brokerage.example", "agent_phone": "(973) 668-1079",
        "human_only": True, "risk_flags": ["1_bath_conversion", "oil_tank_sweep"]}


def test_a_scouted_house_becomes_a_lead_with_the_operators_numbers_and_stays_human_only(live):
    db = live
    lead, created = lead_seed.upsert_lead(db, dict(SPEC), gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    assert created and lead.property.street_address == "13 WHITE OAK DR" and lead.property.county == "Bergen"
    raw = lead.property.raw_json
    assert (raw["operator_arv"], raw["operator_rehab"], raw["operator_max_offer"], raw["mls_number"]) == (
        700000, 90000, 425000, "22600001") and raw["risk_flags"] == ["1_bath_conversion", "oil_tank_sweep"]
    agent = next(c for c in lead.contacts if c.contact_type == "LISTING_AGENT")
    assert agent.email == "jd@brokerage.example" and agent.phone == "9736681079"
    assert dl.human_only(db, lead_id=lead.id) and lead.property.active_signals


def test_an_update_keeps_the_lead_and_skip_direct_offer_forces_human_only(live):
    db = live
    lead, _ = lead_seed.upsert_lead(db, {**SPEC, "human_only": False}, gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    assert not dl.locked(db, lead_id=lead.id)
    same, created = lead_seed.upsert_lead(db, {"address": "13 White Oak Dr", "city": "Lodi", "mls_number": "22632788",
                                               "skip_direct_offer": True, "notes": "bonus disclosure"},
                                          gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    assert not created and same.id == lead.id and same.property.raw_json["mls_number"] == "22632788"
    assert same.property.raw_json["skip_direct_offer"] and dl.locked(db, lead_id=lead.id) and "bonus disclosure" in same.notes
    assert db.query(Lead).count() == 1


def test_a_new_lead_needs_a_county_and_an_address():
    with pytest.raises(ValueError, match="county"):
        lead_seed.upsert_lead(None, {"address": "1 Main St"}, gis=NoParcel())     # type: ignore[arg-type]


def test_the_note_runner_logs_every_item_by_index_and_action_without_a_street(live):
    db = live
    items = [{"upsert_lead": dict(SPEC)},
             {"street": "13 White Oak", "notes": "found now that it exists"},                 # resolves: created above
             {"street": "999 Nowhere Blvd", "notes": "never a lead"},                          # fails
             {"human_only": {"street": "555 Missing Ln"}}]                                     # fails
    out = cd.apply_note(cd.seal_note(items, cd.public_hex(KEY)), KEY)
    assert out["leads_created"] == 1 and out["note_done"] >= 2
    st = out["item_status"]
    assert st[0] == "0:upsert_lead:ok" and st[1] == "1:notes:ok"
    assert st[2].startswith("2:notes:err=ApprovalError/no_lead_match")
    assert st[3].startswith("3:human_only:err=") and "no_lead_match" in st[3]
    text = " ".join(st).lower()
    assert "nowhere" not in text and "white oak" not in text and "missing" not in text and "@" not in text


def test_the_public_run_line_carries_the_per_item_status_and_nothing_else_listy():
    line = cd.public_line({"note_done": 2, "item_status": ["0:upsert_lead:ok", "1:notes:err=ApprovalError/no_lead_match"],
                           "ids": [1, 2, 3], "text": "x", "nested": {"a": 1}})
    assert line == {"note_done": 2, "text": "x", "item_status": ["0:upsert_lead:ok", "1:notes:err=ApprovalError/no_lead_match"]}


# -- state resolution (2026-11-19 review): no house outside the desk's states becomes a lead -------------------------
def _spec(**kw):
    return {"address": "1 Main St", "city": "Chicago", "county": "Cook", "list_price": 250000, **kw}


@pytest.mark.parametrize("kw, words", [
    ({"zip": "60601"}, "Illinois is blocked"),                    # no state, an Illinois ZIP: never defaulted to NJ
    ({"state": "IL"}, "Illinois is blocked"),
    ({"state": "illinois", "zip": "60601"}, "Illinois is blocked"),
    ({"state": "OK", "zip": "74103"}, "Oklahoma is blocked"),
    ({"zip": "29201"}, "South Carolina is blocked"),
    ({"state": "Ill.", "zip": "07102"}, "not a state the desk operates in"),
    ({"state": "CA"}, "not a state the desk operates in"),
    ({"zip": "94103"}, "not in a state the desk operates in"),
    ({"state": "NJ", "zip": "60601"}, "state and ZIP disagree"),
    ({"state": "FL", "zip": "07102"}, "state and ZIP disagree"),
])
def test_upsert_lead_refuses_a_blocked_unknown_or_contradictory_state(live, kw, words):
    db = live
    from db.models import Lead, Property
    with pytest.raises(ValueError, match=words):
        lead_seed.upsert_lead(db, _spec(**kw), gis=NoParcel(), underwriter=NoUnderwrite())
    assert db.query(Lead).count() == 0 and db.query(Property).count() == 0


def test_upsert_lead_takes_the_state_from_the_zip_or_defaults_to_jersey(live):
    db = live
    fl, _ = lead_seed.upsert_lead(db, _spec(address="9 Bay St", city="Tampa", county="Hillsborough", zip="33602"),
                                  gis=NoParcel(), underwriter=NoUnderwrite())
    assert fl.property.state_code == "FL"
    named, _ = lead_seed.upsert_lead(db, _spec(address="2 Elm St", city="Houston", county="Harris", state="Texas", zip="77002"),
                                     gis=NoParcel(), underwriter=NoUnderwrite())
    assert named.property.state_code == "TX"
    nj, _ = lead_seed.upsert_lead(db, _spec(address="3 Oak St", city="Lodi", county="Bergen"),
                                  gis=NoParcel(), underwriter=NoUnderwrite())
    assert nj.property.state_code == "NJ"                          # neither a state nor a ZIP: a New Jersey house, as before
    zip_nj, _ = lead_seed.upsert_lead(db, _spec(address="4 Oak St", city="Lodi", county="Bergen", zip="07644"),
                                      gis=NoParcel(), underwriter=NoUnderwrite())
    assert zip_nj.property.state_code == "NJ"


def test_the_note_runner_reports_a_blocked_state_as_bad_value_without_the_street(live):
    db = live
    out = cd.apply_note(cd.seal_note([{"upsert_lead": _spec(state="IL", zip="60601")}], cd.public_hex(KEY)), KEY)
    assert out["item_status"] == ["0:upsert_lead:err=ValueError/bad_value"]
    assert out.get("leads_created", 0) == 0
    assert "main st" not in " ".join(out["item_status"]).lower()


# -- 2026-11-19 audit: never match across states or ZIPs; a house with no comps pull is priced from the operator's numbers ---
def _spec2(**kw):
    return {"address": "5 Oak St", "list_price": 250000, **kw}


NJ_FRANKLIN = _spec2(city="Franklin Twp", county="Somerset", state="NJ", zip="08873")
OH_FRANKLIN = _spec2(city="Franklin", county="Warren", state="OH", zip="45005", arv=300000, est_rehab=40000, max_seller_offer=190000)


def test_the_same_street_and_town_prefix_in_another_state_is_a_new_house_not_an_overwrite(live):
    db = live
    from db.models import Lead
    nj, _ = lead_seed.upsert_lead(db, dict(NJ_FRANKLIN), gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    oh, created = lead_seed.upsert_lead(db, dict(OH_FRANKLIN), gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    assert created and oh.id != nj.id and db.query(Lead).count() == 2
    assert nj.property.state_code == "NJ" and oh.property.state_code == "OH"
    assert "operator_arv" not in (nj.property.raw_json or {}) and oh.property.raw_json["operator_arv"] == 300000
    assert nj.property.county == "Somerset" and oh.property.county == "Warren"


def test_the_same_street_in_another_zip_of_the_same_state_is_another_house(live):
    db = live
    from db.models import Lead
    a, _ = lead_seed.upsert_lead(db, {**NJ_FRANKLIN, "city": "Lodi", "county": "Bergen", "zip": "07644"},
                                 gis=NoParcel(), underwriter=NoUnderwrite())
    b, created = lead_seed.upsert_lead(db, {**NJ_FRANKLIN, "city": "Lodi", "county": "Bergen", "zip": "07645"},
                                       gis=NoParcel(), underwriter=NoUnderwrite())
    assert created and a.id != b.id and db.query(Lead).count() == 2
    again, created = lead_seed.upsert_lead(db, {**NJ_FRANKLIN, "city": "Lodi", "county": "Bergen", "zip": "07644",
                                                "notes": "same house"}, gis=NoParcel(), underwriter=NoUnderwrite())
    assert not created and again.id == a.id


def test_an_update_in_the_same_state_still_matches_and_a_bare_update_finds_a_non_jersey_lead(live):
    db = live
    oh, _ = lead_seed.upsert_lead(db, dict(OH_FRANKLIN), gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    same, created = lead_seed.upsert_lead(db, {**OH_FRANKLIN, "list_price": 240000}, gis=NoParcel(), underwriter=NoUnderwrite())
    assert not created and same.id == oh.id
    bare, created = lead_seed.upsert_lead(db, {"address": "5 Oak St", "city": "Franklin", "notes": "bare update"},
                                          gis=NoParcel(), underwriter=NoUnderwrite())
    assert not created and bare.id == oh.id and "bare update" in bare.notes


def test_a_house_with_no_comps_pull_is_priced_from_the_operators_arv_and_rehab_with_its_own_state_costs(live):
    db = live
    oh, _ = lead_seed.upsert_lead(db, dict(OH_FRANKLIN), gis=NoParcel(), underwriter=NoUnderwrite())
    v = oh.property.current_valuation
    assert v is not None and v.is_current
    a = v.assumptions_json
    assert a["arv_from_operator"] == 300000 and a["rehab_from_operator"] == 40000 and v.est_repair_cost == 40000
    assert a["listing"]["list_price"] == 250000 and v.verdict
    assert float(v.confidence_score) < 45                    # no comps: pre-flight keeps it on HOLD, only a person prices it
    nj, _ = lead_seed.upsert_lead(db, {**NJ_FRANKLIN, "address": "6 Oak St", "arv": 500000, "est_rehab": 60000},
                                  gis=NoParcel(), underwriter=NoUnderwrite())
    assert nj.property.current_valuation is not None and nj.property.current_valuation.assumptions_json["arv_from_operator"] == 500000
    none, _ = lead_seed.upsert_lead(db, {**NJ_FRANKLIN, "address": "7 Oak St"}, gis=NoParcel(), underwriter=NoUnderwrite())
    assert none.property.current_valuation is None            # no operator numbers: nothing is invented


def test_seeded_operator_comps_count_and_raise_the_confidence(live):
    db = live
    lead, _ = lead_seed.upsert_lead(db, dict(OH_FRANKLIN), gis=NoParcel(), underwriter=NoUnderwrite())
    prop = lead.property
    comps = [{"address": f"{i} Elm St", "sold_price": 290000 + i, "sold_date": "2026-09-01", "bucket": "renovated",
              "source": "operator"} for i in range(3)]
    prop.raw_json = {**prop.raw_json, "operator_comps": comps}
    for old in prop.valuations:
        old.is_current = False
    db.flush()
    v = lead_seed.seed_valuation(db, prop)
    assert v.comp_count == 3 and v.confidence_score == 65 and v.assumptions_json["arv_from_operator"] == 300000


def test_a_state_named_without_a_zip_still_never_matches_a_lead_in_another_state(live):
    db = live
    from db.models import Lead
    nj, _ = lead_seed.upsert_lead(db, dict(NJ_FRANKLIN), gis=NoParcel(), underwriter=NoUnderwrite())
    oh, created = lead_seed.upsert_lead(db, _spec2(city="Franklin", county="Warren", state="OH"), gis=NoParcel(),
                                        underwriter=NoUnderwrite())
    assert created and oh.id != nj.id and oh.property.state_code == "OH" and db.query(Lead).count() == 2


def test_a_no_assignment_spec_locks_the_lead_and_marks_it_no_assignment(live):
    db = live
    lead, _ = lead_seed.upsert_lead(db, {**SPEC, "address": "14 Example Rd", "no_assignment": True, "human_only": True},
                                    gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    assert dl.human_only(db, lead_id=lead.id) and dl.no_assignment(db, lead.id)


def test_a_do_not_contact_item_closes_the_target_the_phone_and_the_agent_card(live):
    from db.models import FirmTarget
    from engine import compliance
    db = live
    lead, _ = lead_seed.upsert_lead(db, {**SPEC, "address": "16 Example Rd", "agent_email": "stopper@example.com",
                                         "agent_phone": "(201) 555-0199"}, gis=NoParcel(), underwriter=NoUnderwrite())
    db.commit()
    out = cd.apply_note(cd.seal_note([{"do_not_contact": {"email": "stopper@example.com", "phone": "(201) 555-0199",
                                                          "name": "Sam Stop", "org": "Example Buyers LLC",
                                                          "reason": "texted stop"}}], cd.public_hex(KEY)), KEY)
    assert out["item_status"] == ["0:do_not_contact:ok"]
    db.expire_all()
    t = db.query(FirmTarget).filter_by(email="stopper@example.com").one()
    assert t.stage == "OPTED_OUT" and t.data_json["do_not_cold_email"] == 1
    assert compliance.dnc_sources(db, "2015550199")
    agent = next(c for c in lead.contacts if c.email == "stopper@example.com")
    assert agent.dnc_status == "dnc"
    bad = cd.apply_note(cd.seal_note([{"do_not_contact": {"name": "Nobody"}}], cd.public_hex(KEY)), KEY)
    assert bad["item_status"][0].startswith("0:do_not_contact:err=ValueError")
