"""v8.2.19: the zero-cost contact evidence layer classifies evidence and never claims a verified mailbox."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from engine import contact_evidence as ce

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def source(kind="listing", **kw):
    kw.setdefault("observed_at", NOW - timedelta(days=10))
    return ce.EvidenceSource(kind=kind, **kw)


def test_a_malformed_address_is_invalid_syntax_before_anything_else():
    out = ce.classify("pat@@brokerage.example", now=NOW)
    assert out.category == ce.INVALID_SYNTAX
    assert ce.classify("Pat Example", now=NOW).category == ce.INVALID_SYNTAX
    assert ce.classify("pat@brokerage", now=NOW).category == ce.INVALID_DOMAIN
    assert ce.classify("pat@brokerage.example", now=NOW).category == ce.INVALID_DOMAIN      # reserved TLD
    assert ce.classify("pat@127.0.0.1", now=NOW).category == ce.INVALID_DOMAIN
    assert ce.classify("pat@-bad-.com", now=NOW).category == ce.INVALID_DOMAIN


def test_a_suppressed_contact_is_suppressed_even_with_a_verified_address():
    out = ce.classify("pat@brokerage.com", suppressed=True, suppression_reason="asked not to be contacted",
                     verification=ce.VerificationEvidence(verdict=ce.SAFE_TO_EMAIL, checked_at=NOW), now=NOW)
    assert out.category == ce.SUPPRESSED and out.reasons == ("asked not to be contacted",)


def test_a_valid_mx_record_is_never_a_verified_mailbox():
    out = ce.classify("pat@brokerage.com", verification=ce.VerificationEvidence(mx_present=True), now=NOW)
    assert out.category == ce.UNKNOWN_DELIVERABILITY
    assert out.domain_route == "mx_present"
    assert out.mailbox_deliverability == "unknown"
    assert any("never that this mailbox exists" in r for r in out.reasons)


def test_a_fresh_safe_to_email_verdict_is_valid_existing_evidence_but_still_not_a_mailbox_claim():
    out = ce.classify("pat@brokerage.com", now=NOW,
                     verification=ce.VerificationEvidence(verdict=ce.SAFE_TO_EMAIL, provider="example-provider",
                                                          checked_at=NOW - timedelta(days=5)))
    assert out.category == ce.VALID_EXISTING_VERIFICATION
    assert out.mailbox_deliverability == "unknown"


def test_an_expired_or_catch_all_verdict_is_not_valid_existing_evidence():
    old = ce.classify("pat@brokerage.com", now=NOW,
                     verification=ce.VerificationEvidence(verdict=ce.SAFE_TO_EMAIL, checked_at=NOW - timedelta(days=400)))
    assert old.category == ce.UNKNOWN_DELIVERABILITY
    catch_all = ce.classify("pat@brokerage.com", now=NOW,
                           verification=ce.VerificationEvidence(verdict="CATCH_ALL_OR_SMS_ONLY", checked_at=NOW))
    assert catch_all.category == ce.UNKNOWN_DELIVERABILITY
    assert any("not a safe-to-email verdict" in r for r in catch_all.reasons)


def test_history_outranks_a_newer_verdict_because_it_is_delivery_evidence():
    out = ce.classify("pat@brokerage.com", now=NOW,
                     correspondence=ce.Correspondence(last_success_at=NOW - timedelta(days=1), messages=3),
                     verification=ce.VerificationEvidence(verdict=ce.SAFE_TO_EMAIL, checked_at=NOW))
    assert out.category == ce.HISTORICAL_SUCCESSFUL_CORRESPONDENCE
    assert out.mailbox_deliverability == "past_delivery_observed"


def test_one_published_source_on_the_addresss_own_domain_is_a_published_business_contact():
    out = ce.classify("pat@brokerage.com", now=NOW,
                     sources=[source(kind="brokerage_site", url="https://www.brokerage.com/team", name="Pat Example",
                                     email="pat@brokerage.com", published_contact=True)])
    assert out.category == ce.PUBLISHED_BUSINESS_CONTACT


def test_a_published_source_on_a_different_domain_does_not_count():
    out = ce.classify("pat@brokerage.com", now=NOW,
                     sources=[source(kind="directory", url="https://other.example/pat", name="Pat Example",
                                     email="pat@brokerage.com", published_contact=True)])
    assert out.category == ce.UNKNOWN_DELIVERABILITY


def test_two_independent_sources_on_the_same_domain_corroborate_an_identity():
    sources = [source(kind="brokerage_site", url="https://brokerage.com/team", name="Pat Example"),
               source(kind="directory", url="https://directory.example/pat", name="Pat Example", email="pat@brokerage.com")]
    assert ce.classify("pat@brokerage.com", now=NOW, sources=sources).category == ce.CORROBORATED_PROFESSIONAL_IDENTITY


def test_one_source_twice_never_corroborates_an_identity():
    sources = [source(kind="brokerage_site", url="https://brokerage.com/team", name="Pat Example"),
               source(kind="brokerage_site", url="https://brokerage.com/team", name="Pat Example")]
    assert ce.classify("pat@brokerage.com", now=NOW, sources=sources).category == ce.UNKNOWN_DELIVERABILITY


def test_stale_evidence_is_named_and_does_not_count():
    out = ce.classify("pat@brokerage.com", now=NOW,
                     sources=[source(kind="brokerage_site", url="https://brokerage.com/team", name="Pat Example",
                                     observed_at=NOW - timedelta(days=1000), published_contact=True)])
    assert out.category == ce.UNKNOWN_DELIVERABILITY
    assert any("older than" in r for r in out.reasons)


def test_no_evidence_is_unknown_deliverability_and_nothing_more():
    out = ce.classify("pat@brokerage.com", now=NOW)
    assert out.category == ce.UNKNOWN_DELIVERABILITY
    assert out.mailbox_deliverability == "unknown" and out.evidence_count == 0
    assert out.as_dict()["category"] == ce.UNKNOWN_DELIVERABILITY


def test_the_classifier_has_no_clock_dependency_when_now_is_given():
    a = ce.classify("pat@brokerage.com", now=NOW,
                    verification=ce.VerificationEvidence(verdict=ce.SAFE_TO_EMAIL, checked_at=NOW - timedelta(days=5)))
    b = ce.classify("pat@brokerage.com", now=NOW,
                    verification=ce.VerificationEvidence(verdict=ce.SAFE_TO_EMAIL, checked_at=NOW - timedelta(days=5)))
    assert a == b
