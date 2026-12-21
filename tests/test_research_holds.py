from datetime import datetime, timezone

from scripts.research_csv_import import convert


def run(**fields):
    return convert([(1, fields)], now=datetime(2026, 12, 20, tzinfo=timezone.utc))


def test_business_email_survives_missing_underwriting():
    for field in ("published_business_email", "business_email"):
        result = run(property_address="1 Main St", listing_agent="Alex",
                     status_source_url="https://broker.com/1", email_source_url="https://broker.com/contact",
                     **{field: "agent@broker.com"})
        row, = result.staging
        assert row.data["agent_email"] == "agent@broker.com"
        assert row.data["agent_name"] == "Alex"
        assert row.data["review_context"]["email_source_url"].endswith("contact")
        assert row.evidence["mailbox_deliverability"] == "unknown"
        assert not result.leads


def test_complete_buyer_stays_held():
    result = run(**{"Operating Brand": "Firm", "Legal Entity": "Firm LLC",
                    "Published Acquisition Email": "office@broker.com", "Gmail address history": "Prior match",
                    "outreach_status": "HOLD"})
    row, = result.staging
    assert row.data["email"] == "office@broker.com" and row.evidence
    assert len(row.reasons) >= 2 and not result.buyers
    assert not run(name="Sam", email="sam@broker.com", outreach_status="HOLD").buyers


def test_portfolios_remain_review_only():
    result = run(property_or_portfolio="3 buildings", contact="Sam / Company", market="Detroit")
    row, = result.staging
    assert row.kind == "deal" and not row.data.get("agent_email")
    assert row.data["review_context"]["contact"] == "Sam / Company"


def test_future_and_conflicting_dates_stay_out():
    for dates in ({"status_checked_utc": "2027-01-01"},
                  {"status_observed_at_utc": "2026-12-19", "observed_at": "2026-12-18"}):
        result = run(address="1 Main St", city="Detroit", state="MI", zip="48201", county="Wayne",
                     ask="80000", arv="110000", rehab="20000", max_offer="45000", **dates)
        assert not result.leads and any("date" in r for r in result.staging[0].reasons)


def test_overlapping_headers_or_conflicts_cannot_promote():
    for extra in ({"listing_status": "Sold"}, {"status_conflict": "MLS differs"},
                  {"business_email": "other@broker.com"}):
        result = run(address="1 Main St", city="Detroit", state="MI", zip="48201", county="Wayne",
                     ask="80000", arv="110000", rehab="20000", max_offer="45000",
                     agent_email="agent@broker.com", **extra)
        assert not result.leads and result.staging
