"""v8.2.19: timing and ingestion invariants the desk's zero-manual-send operation depends on.

Each test pins a behaviour that, if it regressed, would show up in production as a stale lead being mailed, a research record claiming a
status or verification it was never given, an acceptance inferred from a counteroffer, or an alert that fires on every normal cycle.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine import free_lead_sourcing as fls
from engine import reply_negotiator as rn
from engine import routine_ingest as ri


def _na():
    return fls._na()


def test_a_lead_whose_freshness_evidence_is_older_than_the_window_is_held(tmp_path: Path):
    na = _na()
    stale = (datetime.now(timezone.utc) - timedelta(hours=na.FRESHNESS_MAX_AGE_HOURS + 1)).isoformat()
    fresh = datetime.now(timezone.utc).isoformat()
    queue = {"freshness_required_on": datetime.now(timezone.utc).date().isoformat(), "items": [
        {"id": "T-OLD", "to": "a@example.com", "street": "1 First St", "state": "FL", "subject": "1 First St", "body": "hi",
         "freshness_checked": stale},
        {"id": "T-NEW", "to": "b@example.com", "street": "2 Second St", "state": "FL", "subject": "2 Second St", "body": "hi",
         "freshness_checked": fresh}]}
    q = tmp_path / "queue.json"
    q.write_text(json.dumps(queue))
    doc = tmp_path / "doc.json"
    doc.write_text(json.dumps({"deals": []}))
    items = {i["id"]: i for i in na.load_queue(q, doc)}
    assert items["T-OLD"]["freshness_hold"] is True
    assert not items["T-NEW"].get("freshness_hold")


def test_imported_research_cannot_claim_status_verification_or_eligibility():
    item = ri.deal_item({"agent_email": "a@example.com", "address": "1 First St", "city": "Tampa", "state": "FL", "zip": "33605",
                         "list_price": 200000, "status": "active", "verified": True, "eligible": True, "gate_status": "PASS",
                         "email_verdict": "SAFE_TO_EMAIL"}, datetime.now(timezone.utc))
    assert item["status"] == "queued"
    assert item["email_verdict"] == "UNVERIFIED_ROUTINE"
    for claim in ("verified", "eligible", "gate_status"):
        assert claim not in item


def test_another_buyers_accepted_offer_is_never_read_as_our_acceptance():
    parsed = rn.parse_reply("The seller accepted the offer of $481,600 and we are under contract")
    assert "ACCEPT" not in parsed.intents


def test_an_explicit_counter_is_a_counter_not_an_acceptance():
    parsed = rn.parse_reply("We countered at $215,000 on your offer of $203,000")
    assert parsed.counter_amount == 215000.0
    assert parsed.counter_explicit is True
    assert "COUNTER" in parsed.intents and "ACCEPT" not in parsed.intents


def test_a_license_number_in_a_signature_is_not_a_counter():
    parsed = rn.parse_reply("Our license #897000 is on file; call me")
    assert parsed.counter_amount is None


def test_the_mailbox_alert_threshold_is_comfortably_longer_than_one_poll():
    na = _na()
    assert na.READ_STALE_MINUTES * 60 > na.POLL_EVERY.total_seconds() * 3
    assert na.POLL_EVERY >= timedelta(seconds=30)
    assert na.POLL_EVERY_OFF >= na.POLL_EVERY


def test_the_send_pacing_gap_and_near_instant_reply_delay_stay_small_and_explicit():
    na = _na()
    from engine import auto_negotiator as an
    assert na.MANUAL_GAP_SECONDS == 240
    low, high = an.DELAY_MINUTES
    assert 0 <= low <= high < 1
