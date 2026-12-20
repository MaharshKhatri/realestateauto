"""v8.2.19: the offline research CSV converter normalises, stages what it cannot support, and never fabricates or marks eligible."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from scripts import research_csv_import as rci

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def deal(**kw):
    base = {"address": "1234 Palm Ave", "city": "Tampa", "state": "FL", "zip": "33605", "county": "Hillsborough",
            "ask": "215000", "arv": "280000", "rehab": "40000", "max_offer": "150000",
            "agent_email": "pat@brokerage.com", "source_url": "https://brokerage.com/listing/1",
            "observed_at": "2026-12-18"}
    base.update(kw)
    return base


def buyer(**kw):
    base = {"name": "Jordan Example", "org": "Example Home Buyers LLC", "email": "jordan@examplehomebuyers.com",
            "phone": "(732) 555-0111", "state": "NJ", "kind": "flipper", "source_url": "https://examplehomebuyers.com/about",
            "observed_at": "2026-12-18"}
    base.update(kw)
    return base


def run(rows, **kw):
    return rci.convert([(i, r) for i, r in enumerate(rows, start=1)], now=kw.pop("now", NOW), **kw)


def reasons(result):
    return [r for s in result.staging for r in s.reasons]


def test_common_aliases_normalise_into_the_scout_drop_schema_without_adding_claims():
    result = run([{ "Property Address": "1234 Palm Ave", "City": "Tampa", "State": "FL", "ZIP Code": "33605",
                    "County Name": "Hillsborough", "List Price": "$215,000", "After Repair Value": "280,000",
                    "Estimated Rehab": "40,000", "Maximum Offer": "150,000", "Listing URL": "https://brokerage.com/1",
                    "Agent Email": "Pat@Brokerage.com", "Status": "active", "Verified": "true",
                    "As Of": "2026-12-18"}])
    assert result.counts["accepted"] == 1 and not result.staging
    item = result.leads[0]
    assert item["address"] == "1234 Palm Ave" and item["zip"] == "33605" and item["ask"] == 215000
    assert item["max_offer"] == 150000 and item["agent_email"] == "pat@brokerage.com"
    assert "status" not in item and "verified" not in item and "eligible" not in item
    assert any("ignored headers" in w and "Status, Verified" in w for w in result.warnings)
    assert item["source_observed_at"] == "2026-12-18T00:00:00+00:00"


def test_a_missing_arv_or_max_offer_is_staged_and_never_computed():
    missing_arv = run([deal(arv="")])
    assert not missing_arv.leads and "missing required field: arv" in reasons(missing_arv)
    missing_offer = run([deal(max_offer="", offer="")])
    assert not missing_offer.leads and "missing required field: max_offer or offer" in reasons(missing_offer)
    assert all("max_offer" not in s.data for s in missing_offer.staging)


def test_invalid_identifiers_are_staged_with_fixed_reasons():
    result = run([deal(agent_email="pat@@brokerage.com"), deal(address="Palm Ave", zip="123"),
                  deal(state="Florida"), deal(source_url="javascript:alert(1)")])
    assert not result.leads
    text = " | ".join(reasons(result))
    assert "invalid identifier: agent e-mail" in text
    assert "invalid identifier: address is not a street address" in text
    assert "invalid identifier: ZIP has fewer than five digits" in text
    assert "invalid identifier: state is not a two-letter US state code" in text
    assert "invalid identifier: a listing URL is not an http(s) address with a host" in text


def test_conflicting_listing_urls_for_one_property_stage_every_record():
    rows = [deal(source_url="https://brokerage.com/1", agent_email="a@brokerage.com"),
            deal(source_url="https://brokerage.com/2", agent_email="b@brokerage.com")]
    result = run(rows)
    assert not result.leads and len(result.staging) == 2
    assert set(reasons(result)) == {"conflicting listing URLs for the same property"}


def test_the_same_listing_url_claimed_by_two_properties_is_staged():
    rows = [deal(address="1 First St", agent_email="a@brokerage.com", source_url="https://brokerage.com/same"),
            deal(address="2 Second St", agent_email="b@brokerage.com", source_url="https://brokerage.com/same")]
    result = run(rows)
    assert len(result.leads) == 1 and result.leads[0]["address"] == "1 First St"
    assert reasons(result) == ["the same listing URL is claimed by different properties"]


def test_duplicate_recipients_and_properties_keep_the_first_and_stage_the_rest():
    same_person = run([deal(address="1 First St", agent_email="pat@brokerage.com"),
                       deal(address="2 Second St", agent_email="pat@brokerage.com")])
    assert len(same_person.leads) == 1 and reasons(same_person) == ["duplicate recipient"]
    same_house = run([deal(agent_email="a@brokerage.com"), deal(agent_email="b@brokerage.com")])
    assert len(same_house.leads) == 1 and reasons(same_house) == ["duplicate property record"]


def test_a_row_whose_own_source_disagrees_with_the_file_is_staged():
    result = run([deal(source="qwen")], source="gemini")
    assert not result.leads
    assert reasons(result) == ["source mismatch: row says qwen, file is gemini"]


def test_stale_evidence_is_staged_and_missing_evidence_dates_are_only_a_warning():
    stale = run([deal(observed_at="2026-01-01")])
    assert not stale.leads and any(r.startswith("stale evidence") for r in reasons(stale))
    undated = run([deal(observed_at="")])
    assert undated.counts["accepted"] == 1
    assert any("no evidence date" in w for w in undated.warnings)


def test_unsupported_underwriting_is_staged_and_never_guessed_at():
    no_room = run([deal(max_offer="260000", rehab="40000", arv="280000")])
    assert "unsupported underwriting: the maximum offer plus rehab leaves no room under ARV" in reasons(no_room)
    high_arv = run([deal(ask="100000", arv="300000", rehab="40000", max_offer="60000", comps="")])
    assert "unsupported underwriting: ARV is more than 1.6x ask and no comps are on record" in reasons(high_arv)
    over_arv = run([deal(offer="290000", max_offer="", arv="280000")])
    assert "unsupported underwriting: the all-in offer is above ARV" in reasons(over_arv)


def test_a_deal_with_no_agent_email_is_not_given_one():
    result = run([deal(agent_email="")])
    assert result.counts["accepted"] == 1 and "agent_email" not in result.leads[0]


def test_buyer_aliases_map_company_to_org_and_builder_to_flipper():
    result = run([{"Buyer Name": "Jordan Example", "Company Name": "Example Homes", "Email Address": "jordan@examplehomes.com",
                   "Buyer Type": "builder", "As Of": "2026-12-18"}], kind="buyers")
    assert result.counts["accepted"] == 1
    item = result.buyers[0]
    assert item["name"] == "Jordan Example" and item["org"] == "Example Homes" and item["kind"] == "flipper"


def test_a_buyer_needs_a_usable_contact_and_an_org_when_there_is_no_email():
    no_contact = run([buyer(email="", phone="")], kind="buyers")
    assert "missing required field: an e-mail or a phone" in reasons(no_contact)
    no_org = run([buyer(email="", phone="(732) 555-0111", org="")], kind="buyers")
    assert "missing required field: a buyer with no usable e-mail needs an org" in reasons(no_org)
    bad_phone = run([buyer(email="", phone="123", org="Example Homes")], kind="buyers")
    assert "invalid identifier: phone is not a 10-15 digit number" in reasons(bad_phone)
    bad_email = run([buyer(email="jordan@@example.com")], kind="buyers")
    assert any(r.startswith("invalid identifier: e-mail") for r in reasons(bad_email))


def test_duplicate_buyer_recipients_keep_the_first():
    result = run([buyer(name="Jordan Example"), buyer(name="J. Example", email="jordan@examplehomebuyers.com")], kind="buyers")
    assert len(result.buyers) == 1 and reasons(result) == ["duplicate recipient"]


def test_the_two_hundred_record_maximum_moves_the_overflow_to_staging():
    rows = [deal(address=f"{i} Test St", agent_email=f"agent{i}@brokerage.com", source_url=f"https://brokerage.com/{i}")
            for i in range(205)]
    result = run(rows)
    assert len(result.leads) == 200 and result.counts["staged"] == 5
    assert set(reasons(result)) == {"over the 200-record ROUTINE limit"}


def test_conversion_is_deterministic_and_writes_identical_files(tmp_path: Path):
    rows = [(1, deal()), (2, deal(address="9 Oak St", agent_email="sam@brokerage.com", source_url="https://brokerage.com/9"))]
    a = rci.convert(rows, now=NOW)
    b = rci.convert(rows, now=NOW)
    assert a.payloads() == b.payloads()
    first = rci.write_outputs(a, tmp_path / "one")
    second = rci.write_outputs(b, tmp_path / "two")
    assert [p.name for p in first] == [p.name for p in second]
    for x, y in zip(sorted(first), sorted(second)):
        assert x.read_bytes() == y.read_bytes()


def test_the_output_payload_is_the_existing_routine_structure_and_never_claims_eligibility(tmp_path: Path):
    result = run([deal()])
    payload = result.payloads()["ROUTINE-LEADS.json"]
    assert list(payload) == ["deals"] and isinstance(payload["deals"], list)
    text = json.dumps(payload).lower()
    for word in ("eligible", "verified", "gate_status", "email_verdict", "status"):
        assert word not in text
    written = rci.write_outputs(result, tmp_path)
    assert (tmp_path / "evidence_staging.json").exists()
    assert (tmp_path / "import_report.json").exists()
    assert all(p.read_text().endswith("\n") for p in written)


def test_an_unreadable_evidence_date_is_staged_rather_than_treated_as_fresh():
    result = run([deal(observed_at="sometime last week")])
    assert not result.leads and reasons(result) == ["evidence date cannot be parsed"]


def test_evidence_older_than_the_queue_window_is_stale_by_default():
    four_days = run([deal(observed_at="2026-12-15")])
    assert not four_days.leads and reasons(four_days) == ["stale evidence: older than 3 days"]
