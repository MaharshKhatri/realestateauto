"""v8.2.19: importing a CSV today never refreshes the listing evidence inside it.

`routine_ingest.deal_item` now takes freshness from the record's `source_observed_at`, so a six-day-old listing imported today is held,
missing or unreadable observations are held, future-dated and post-observation source updates are held, and a bad source mapping is
held. Verification fields are carried verbatim and never invented.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from engine import import_evidence as ie
from engine import routine_ingest as ri

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def spec(**kw):
    base = {"address": "1234 Palm Ave", "city": "Tampa", "state": "FL", "zip": "33605", "county": "Hillsborough",
            "list_price": 215000, "arv": 280000, "est_rehab": 40000, "max_seller_offer": 150000,
            "agent_email": "pat@brokerage.com", "source_url": "https://brokerage.com/listing/1",
            "source_observed_at": "2026-12-18T12:00:00+00:00", "source_type": "qwen",
            "verification_method": "published_listing", "verification_status": "observed"}
    base.update(kw)
    return base


def item(**kw):
    return ri.deal_item(spec(**kw), NOW)


def test_a_six_day_old_listing_imported_today_stays_held():
    it = item(source_observed_at=(NOW - timedelta(days=6)).isoformat())
    assert it["freshness_hold"] is True
    assert it["freshness_checked"] == (NOW - timedelta(days=6)).isoformat()
    assert "older than 72 hours" in it["freshness_reason"]
    assert it["freshness_checked"] != it["imported_at"]


def test_a_recent_observation_is_fresh_and_dated_from_the_observation_not_the_import():
    observed = (NOW - timedelta(hours=2)).isoformat()
    it = item(source_observed_at=observed)
    assert it["freshness_hold"] is False
    assert it["freshness_checked"] == observed
    assert it["imported_at"] == NOW.isoformat()


def test_a_missing_observation_timestamp_is_held_and_leaves_no_freshness_claim():
    it = item(source_observed_at="")
    assert it["freshness_hold"] is True
    assert it["freshness_checked"] == ""
    assert it["freshness_reason"] == "no source observation timestamp: freshness cannot be established"
    assert "source_observed_at" not in it


def test_an_unreadable_observation_timestamp_is_held():
    it = item(source_observed_at="last Tuesday")
    assert it["freshness_hold"] is True
    assert it["freshness_reason"] == "the source observation timestamp cannot be read"


def test_an_incorrect_source_mapping_is_held():
    it = item(source_url="javascript:alert(1)")
    assert it["freshness_hold"] is True
    assert it["freshness_reason"] == "the source mapping is not an http(s) URL with a host"
    assert "source_url" not in it


def test_two_different_urls_for_one_record_are_a_conflict_not_a_choice():
    it = item(source_url="https://brokerage.com/1", listing_url="https://brokerage.com/2")
    assert it["freshness_hold"] is True
    assert it["freshness_reason"].startswith("conflicting source mappings")


def test_a_duplicated_identical_source_is_collapsed_not_treated_as_a_conflict():
    it = item(source_url="https://brokerage.com/1", listing_url="https://brokerage.com/1/")
    assert it["freshness_hold"] is False
    assert it["source_url"] == "https://brokerage.com/1"


def test_a_source_updated_after_the_observation_is_held():
    it = item(source_observed_at="2026-12-18T12:00:00+00:00", source_updated_at="2026-12-19T12:00:00+00:00")
    assert it["freshness_hold"] is True
    assert it["freshness_reason"] == "the source was updated after the listing was observed"


def test_a_future_observation_is_held():
    it = item(source_observed_at=(NOW + timedelta(days=1)).isoformat())
    assert it["freshness_hold"] is True
    assert it["freshness_reason"] == "the source observation is in the future"


def test_evidence_fields_are_preserved_verbatim_and_never_invented():
    it = item()
    assert it["source_observed_at"] == "2026-12-18T12:00:00+00:00"
    assert it["source_type"] == "qwen"
    assert it["verification_method"] == "published_listing"
    assert it["verification_status"] == "observed"
    bare = item(source_type="", verification_method="", verification_status="")
    for key in ("source_type", "verification_method", "verification_status"):
        assert key not in bare


def test_the_import_time_is_the_real_one_even_when_the_record_claims_another():
    it = item(imported_at="2020-01-01T00:00:00+00:00")
    assert it["imported_at"] == NOW.isoformat()


def test_a_converter_record_that_could_not_date_itself_stays_held_through_ingestion():
    from scripts import research_csv_import as rci
    result = rci.convert([(1, {"address": "1234 Palm Ave", "city": "Tampa", "state": "FL", "zip": "33605",
                               "county": "Hillsborough", "ask": "215000", "arv": "280000", "rehab": "40000",
                               "max_offer": "150000", "agent_email": "pat@brokerage.com",
                               "source_url": "https://brokerage.com/1"})], now=NOW)
    assert result.counts["accepted"] == 1 and result.leads[0].get("source_observed_at") is None
    lead = dict(result.leads[0])
    lead["list_price"], lead["est_rehab"], lead["max_seller_offer"] = lead.pop("ask"), lead.pop("rehab"), lead.pop("max_offer")
    it = ri.deal_item(lead, NOW)
    assert it["freshness_hold"] is True
    assert it["freshness_reason"] == "no source observation timestamp: freshness cannot be established"


def test_the_evidence_helper_rejects_a_zero_age_rule_only_when_asked_to():
    old = spec(source_observed_at=(NOW - timedelta(days=30)).isoformat())
    assert ie.assess(old, now=NOW).hold_reason
    assert ie.assess(old, now=NOW, max_age_hours=0).hold_reason == ""
