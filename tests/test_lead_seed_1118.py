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
