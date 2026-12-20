"""v8.2.19: synthetic research datasets through the combined converter, and contact evidence on the staging and diagnostic paths.

Dataset shapes only -- no production record is represented here. Every figure is generated in the test, so the expectations are exact.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import contact_evidence as ce
from scripts import explain_eligibility as ee
from scripts import research_csv_import as rci

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def deal_row(i: int, email: str, *, state: str = "FL", **over):
    row = {"address": f"{i} Test St", "city": "Tampa" if state == "FL" else ("Columbus" if state == "OH" else "Detroit"),
           "state": state, "zip": "33605" if state == "FL" else ("43215" if state == "OH" else "48201"),
           "county": "Hillsborough" if state == "FL" else ("Franklin" if state == "OH" else "Wayne"),
           "ask": "215000", "arv": "280000", "rehab": "40000", "max_offer": "150000", "agent_email": email,
           "source_url": f"https://brokerage.com/listing/{i}", "observed_at": "2026-12-18"}
    row.update(over)
    return row


def buyer_row(i: int, email: str, **over):
    row = {"name": f"Hamilton Buyer {i}", "org": f"Hamilton Homes {i} LLC", "email": email,
           "kind": "flipper", "source_url": f"https://hamiltonbuyers.com/profile/{i}", "observed_at": "2026-12-18"}
    row.update(over)
    return row


def run(rows, *, kind="auto", source=""):
    return rci.convert([(i, r) for i, r in enumerate(rows, start=1)], kind=kind, source=source, now=NOW)


def test_64_qwen_records_with_34_unique_emails_keep_one_record_per_recipient():
    emails = [f"agent{i}@qwenrealty.com" for i in range(34)]
    rows = [deal_row(i, emails[i % 34]) for i in range(64)]
    result = run(rows, source="qwen")
    assert result.counts["leads"] == 34 and result.counts["staged"] == 30
    assert len({lead["agent_email"] for lead in result.leads}) == 34
    assert {r for s in result.staging for r in s.reasons} == {"duplicate recipient"}


def test_15_ohio_records_stage_incomplete_and_stale_underwriting_without_inventing_anything():
    rows = []
    for i in range(5):                                    # missing ARV: never filled in
        rows.append(deal_row(100 + i, f"ohmissing{i}@ohbroker.com", state="OH", arv=""))
    for i in range(5):                                    # stale evidence: held, not refreshed
        rows.append(deal_row(200 + i, f"ohstale{i}@ohbroker.com", state="OH", observed_at="2026-11-01"))
    for i in range(5):
        rows.append(deal_row(300 + i, f"ohfresh{i}@ohbroker.com", state="OH"))
    result = run(rows, source="qwen")
    assert result.counts["leads"] == 5 and result.counts["staged"] == 10
    missing = [s for s in result.staging if s.reasons == ["missing required field: arv"]]
    assert len(missing) == 5
    for staged in missing:
        assert "arv" not in staged.data and "max_offer" in staged.data   # nothing was computed to fill the gap
    assert {s.reasons[0] for s in result.staging if s.reasons != ["missing required field: arv"]} == {"stale evidence: older than 3 days"}
    assert all(lead["state"] == "OH" for lead in result.leads)


def test_53_michigan_records_are_accepted_with_their_own_numbers_and_dates():
    rows = [deal_row(400 + i, f"miagent{i}@mibroker.com", state="MI") for i in range(53)]
    result = run(rows, source="qwen")
    assert result.counts["leads"] == 53 and not result.staging
    for lead in result.leads:
        assert lead["state"] == "MI"
        assert (lead["ask"], lead["arv"], lead["rehab"], lead["max_offer"]) == (215000, 280000, 40000, 150000)
        assert lead["source_observed_at"] == "2026-12-18T00:00:00+00:00"


def test_26_hamilton_buyers_split_by_prior_correspondence_evidence_only():
    rows = [buyer_row(500 + i, f"buyer{i}@hamiltonbuyers.com") for i in range(26)]
    result = run(rows, kind="buyers", source="manus")
    assert result.counts["buyers"] == 26 and not result.staging
    # A CSV cannot assert prior contact: with no evidence supplied, every imported buyer is unknown deliverability.
    assert result.evidence_counts == {"UNKNOWN_DELIVERABILITY": 26}
    prior = {lead["email"] for lead in result.buyers[:13]}
    categories = {"HISTORICAL_SUCCESSFUL_CORRESPONDENCE": 0, "UNKNOWN_DELIVERABILITY": 0}
    for lead in result.buyers:
        correspondence = ce.Correspondence(messages=2, last_success_at=NOW - timedelta(days=30)) if lead["email"] in prior else None
        assessment = ce.classify(lead["email"], correspondence=correspondence, now=NOW)
        categories[assessment.category] += 1
        if lead["email"] in prior:
            assert assessment.mailbox_deliverability == "past_delivery_observed"
        else:
            assert assessment.mailbox_deliverability == "unknown"
    assert categories == {"HISTORICAL_SUCCESSFUL_CORRESPONDENCE": 13, "UNKNOWN_DELIVERABILITY": 13}


def test_invalid_contacts_are_staged_with_their_evidence_category():
    result = run([deal_row(600, "pat@@broker.com"), buyer_row(601, "jordan@mail.invalid")], kind="auto")
    assert result.counts["accepted"] == 0 and result.counts["staged"] == 2
    by_row = {s.row: s for s in result.staging}
    assert by_row[1].evidence["category"] == ce.INVALID_SYNTAX
    assert by_row[2].evidence["category"] == ce.INVALID_DOMAIN
    assert by_row[1].evidence["mailbox_deliverability"] == "unknown"
    assert result.evidence_counts.get(ce.INVALID_SYNTAX) == 1 and result.evidence_counts.get(ce.INVALID_DOMAIN) == 1
    report = json.loads(json.dumps(result.report()))
    assert report["contact_evidence"][ce.INVALID_SYNTAX] == 1


def _evidence_file(tmp_path: Path) -> Path:
    payload = {
        "pat@brokerage.com": {"sources": [{"kind": "brokerage_site", "url": "https://brokerage.com/agents/pat",
                                           "name": "Pat Agent", "published_contact": True,
                                           "observed_at": "2026-12-01T00:00:00+00:00"}]},
        "past@brokerage.com": {"correspondence": {"messages": 3, "last_success_at": "2026-11-01T00:00:00+00:00"}},
        "verified@brokerage.com": {"verification": {"verdict": "SAFE_TO_EMAIL", "provider": "provider_x",
                                                    "checked_at": "2026-11-01T00:00:00+00:00"}},
        "mxonly@brokerage.com": {"verification": {"mx_present": True}},
        "suppressed@brokerage.com": {"suppressed": True},
    }
    path = tmp_path / "contact_evidence.json"
    path.write_text(json.dumps(payload))
    return path


def test_the_diagnostic_distinguishes_every_evidence_kind_without_inferring_deliverability(tmp_path: Path):
    contacts = ee.load_contact_evidence(_evidence_file(tmp_path), now=NOW)
    assert contacts["pat@brokerage.com"]["category"] == ce.PUBLISHED_BUSINESS_CONTACT
    assert contacts["past@brokerage.com"]["category"] == ce.HISTORICAL_SUCCESSFUL_CORRESPONDENCE
    assert contacts["past@brokerage.com"]["mailbox_deliverability"] == "past_delivery_observed"
    assert contacts["verified@brokerage.com"]["category"] == ce.VALID_EXISTING_VERIFICATION
    assert contacts["verified@brokerage.com"]["mailbox_deliverability"] == "unknown"
    assert contacts["mxonly@brokerage.com"]["category"] == ce.UNKNOWN_DELIVERABILITY
    assert contacts["mxonly@brokerage.com"]["domain_route"] == "mx_present"
    assert contacts["mxonly@brokerage.com"]["mailbox_deliverability"] == "unknown"
    assert contacts["suppressed@brokerage.com"]["category"] == ce.SUPPRESSED

    items = [{"id": f"T-{i}", "street": f"{i} Test St", "to": address}
             for i, address in enumerate(sorted(contacts), start=1)]

    def checker(rows):
        return [(row, ("hold", "the address is not verified safe to e-mail (UNVERIFIED_ROUTINE)")) for row in rows]

    report = ee.explain(items, checker=checker, contacts=contacts)
    annotated = {row["contact_evidence"]["email"]: row["contact_evidence"] for row in report["non_freshness_ineligible"]}
    assert set(annotated) == set(contacts)
    assert all("verified" not in str(a.get("mailbox_deliverability")) for a in annotated.values())
    assert annotated["mxonly@brokerage.com"]["domain_route"] == "mx_present"


def test_the_diagnostic_without_supplied_evidence_annotates_nothing():
    items = [{"id": "T-1", "street": "1 Test St", "to": "someone@brokerage.com"}]

    def checker(rows):
        return [(row, ("permanent", "that address already bounced")) for row in rows]

    report = ee.explain(items, checker=checker)
    assert "contact_evidence" not in report["non_freshness_ineligible"][0]
