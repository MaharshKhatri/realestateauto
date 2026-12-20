"""The 15-channel distribution standard (operator directive 2026-12-18, section 7)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import distribution_channels as dc

PID = "oh|39049|14 example ave|"
T0 = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    yield tmp_path


def _ready(channel, **extra):
    dc.update(PID, channel, status="ELIGIBLE", eligibility=True, marketing_authorization=True, account_available=True, now=T0, **extra)
    return dc.update(PID, channel, status="READY", approved_content_version="v1", now=T0)


def test_fifteen_rows_start_not_reviewed_and_the_checklist_is_not_reviewed():
    dc.ensure(PID)
    s = dc.summary(PID)
    assert s["total"] == 15 and len(dc.CHANNELS) == 15 and len(set(dc.CHANNEL_IDS)) == 15
    assert s["reviewed"] == 0 and len(s["not_reviewed"]) == 15 and not s["all_reviewed"]
    row = dc.load(PID)["rows"]["investorlift"]
    assert set(dc.FIELDS) <= set(row)


def test_blocked_and_not_applicable_need_a_reason():
    with pytest.raises(dc.ChecklistError, match="reason"):
        dc.update(PID, "investorlift", status="NOT_APPLICABLE", now=T0)
    with pytest.raises(dc.ChecklistError, match="reason"):
        dc.update(PID, "reia", status="BLOCKED", now=T0)
    row = dc.update(PID, "investorlift", status="NOT_APPLICABLE", reason="no account", now=T0)
    assert row["reason_unavailable"] == "no account"


def test_an_unavailable_channel_is_never_complete_or_published():
    dc.update(PID, "buy_box_cartel", status="ELIGIBLE", eligibility=True, marketing_authorization=True, now=T0)
    dc.update(PID, "buy_box_cartel", status="READY", approved_content_version="v1", now=T0)
    for bad in ({"account_available": False}, {"platform_permission": "forbidden"}, {"marketing_authorization": False}):
        with pytest.raises(dc.ChecklistError, match="unavailable"):
            dc.update(PID, "buy_box_cartel", status="PUBLISHED", url="https://example.test/x", now=T0, **bad)
    # nothing was written by the refused changes
    assert dc.load(PID)["rows"]["buy_box_cartel"]["status"] == "READY"
    with pytest.raises(dc.ChecklistError):
        dc.update(PID, "myhousedeals", status="COMPLETE", url="https://example.test/y", now=T0)   # not reviewed yet


def test_published_needs_a_url_and_complete_needs_evidence():
    _ready("investorlift")
    with pytest.raises(dc.ChecklistError, match="URL"):
        dc.update(PID, "investorlift", status="PUBLISHED", now=T0)
    dc.update(PID, "investorlift", status="PUBLISHED", url="https://example.test/listing", now=T0)
    _ready("buyer_crm")
    dc.update(PID, "buyer_crm", status="CONTACTED", now=T0)
    with pytest.raises(dc.ChecklistError, match="COMPLETE"):
        dc.update(PID, "buyer_crm", status="COMPLETE", now=T0)
    assert dc.update(PID, "buyer_crm", status="COMPLETE", evidence=12, now=T0)["status"] == "COMPLETE"


def test_ready_needs_the_approved_content_version():
    dc.update(PID, "reia", status="ELIGIBLE", eligibility=True, now=T0)
    with pytest.raises(dc.ChecklistError, match="approved content"):
        dc.update(PID, "reia", status="READY", now=T0)


def test_no_repeated_posting_inside_the_cadence():
    _ready("fb_local_cash_buyers")
    dc.update(PID, "fb_local_cash_buyers", status="PUBLISHED", url="https://example.test/p1", now=T0)
    dc.update(PID, "fb_local_cash_buyers", status="ACTIVE", now=T0)
    with pytest.raises(dc.ChecklistError, match="already posted"):
        dc.record_post(PID, "fb_local_cash_buyers", "https://example.test/p2", now=T0 + timedelta(days=2))
    row = dc.record_post(PID, "fb_local_cash_buyers", "https://example.test/p2", now=T0 + timedelta(days=6))
    assert row["url"].endswith("p2")
    # re-reviewing the row does not open a back door to a fresh post
    dc.update(PID, "fb_local_cash_buyers", status="BLOCKED", reason="group paused", now=T0 + timedelta(days=6))
    dc.update(PID, "fb_local_cash_buyers", status="ELIGIBLE", now=T0 + timedelta(days=6))
    dc.update(PID, "fb_local_cash_buyers", status="READY", approved_content_version="v1", now=T0 + timedelta(days=6))
    with pytest.raises(dc.ChecklistError, match="already posted"):
        dc.update(PID, "fb_local_cash_buyers", status="PUBLISHED", url="https://example.test/p3", now=T0 + timedelta(days=7))


def test_one_owner_channel_per_contact_and_per_company():
    assert dc.claim_contact(PID, "buyer_crm", "Pat.Example+deals@gmail.com", now=T0) == ""
    assert dc.claim_contact(PID, "email_campaign", "patexample@gmail.com", now=T0) == "buyer_crm"     # same person, Gmail dots / +tag
    assert dc.claim_contact(PID, "buyer_crm", "patexample@gmail.com", now=T0) == ""                  # same channel may continue
    assert dc.claim_contact(PID, "sms_voice", "+1 (614) 555-0100", now=T0) == ""
    assert dc.claim_contact(PID, "buyer_crm", "614-555-0100", now=T0) == "sms_voice"
    # the Dec 18 collision: two notes to one small buyer company from two mailboxes
    assert dc.claim_contact(PID, "email_campaign", "owner@examplebuyshomes.com", now=T0) == ""
    assert dc.claim_contact(PID, "email_campaign", "info2@examplebuyshomes.com", now=T0) == "email_campaign"
    assert dc.claim_contact(PID, "jv_partners", "partner@examplebuyshomes.com", now=T0) == "email_campaign"


def test_agents_at_a_shared_brokerage_are_separate_people():
    assert dc.claim_contact(PID, "investor_agents", "agent.one@kw.com", now=T0) == ""
    assert dc.claim_contact(PID, "investor_agents", "agent.two@kw.com", now=T0) == ""
    assert dc.claim_contact(PID, "buyer_crm", "buyer.a@exprealty.com", now=T0) == ""
    assert dc.claim_contact(PID, "buyer_crm", "buyer.b@exprealty.com", now=T0) == ""


def test_facebook_and_marketplaces_are_never_automated():
    row = _ready("fb_regional_rei", platform_permission="automated")
    assert dc.can_automate(row, "v1").startswith("not a channel the desk sends on")
    crm = _ready("buyer_crm", platform_permission="automated")
    assert dc.can_automate(crm, "v1") == ""
    assert "approved version" in dc.can_automate(crm, "v2")
    manual = _ready("email_campaign", platform_permission="manual_only")
    assert "does not permit" in dc.can_automate(manual, "v1")


def test_all_reviewed_only_when_every_row_has_an_outcome():
    for cid in dc.CHANNEL_IDS:
        dc.update(PID, cid, status="NOT_APPLICABLE", reason="test", now=T0)
    s = dc.summary(PID)
    assert s["reviewed"] == 15 and s["all_reviewed"] and s["complete"] == 0 and s["unavailable"] == 15
    assert dc.report_line(PID).startswith("distribution: 15/15 reviewed, 0 live, 0 complete")


def test_unknown_fields_and_channels_are_refused():
    with pytest.raises(dc.ChecklistError):
        dc.update(PID, "nope", status="ELIGIBLE", now=T0)
    with pytest.raises(dc.ChecklistError):
        dc.update(PID, "reia", status="ELIGIBLE", price=99500, now=T0)
    with pytest.raises(dc.ChecklistError):
        dc.update(PID, "reia", platform_permission="sometimes", now=T0)
