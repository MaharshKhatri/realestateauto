"""v8.2.16 (operator 2026-12-18): no first-come-first-served commitment in a verified-facts-only deal's copy, the weekend watch fails
closed when its configured deal key is the wrong record, and a non-circumvention "Confirmed" alone is never a committed / secured buyer.

Every street, name, address and figure here is invented.
"""
from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

from engine import buyer_targets, contract_blast, deal_ledger as dl, verified_copy

NOW = datetime(2026, 12, 19, 15, tzinfo=timezone.utc)
LINES = ["Prior kitchen stove fire, disclosed.", "Buyers verify every fact independently.",
         "Showings by confirmed appointment only.", "Closing December 30."]
GUARDED = {"street": "4410 Example Ave", "state": "OH", "city": "Exampleton", "zip": "45999", "buyer_price": 88_500,
           "stage": "UNDER_CONTRACT", "contract_executed": True, "verified_copy_only": True, "verified_lines": LINES,
           "contract_urgency": {"walk_start": "2026-12-21", "walk_end": "2026-12-21", "closing_date": "2026-12-30"}}
PLAIN = {**{k: v for k, v in GUARDED.items() if k not in ("verified_copy_only", "verified_lines")}, "street": "12 Other St"}


def _watch():
    spec = importlib.util.spec_from_file_location("deal_watch", Path(__file__).resolve().parents[1] / "scripts" / "deal_watch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(verified_copy, "ENABLED", True)
    monkeypatch.setattr(contract_blast, "ENABLED", True)


@pytest.mark.parametrize("text", [
    "Closing Dec 30, and the first signed assignment takes it.",
    "Right after the walkthroughs I send title the buyer's signed assignment, and the first buyer with a signed assignment takes it.",
    "• First buyer with a signed assignment and non-refundable deposit takes it.",
    "First signed assignment + EMD wins.",
    "It's first come, first served.",
    "Whoever signs first gets it.",
])
def test_first_come_wording_is_refused_on_a_guarded_deal(on, text):
    assert "first_come" in verified_copy.problems(text, GUARDED)


@pytest.mark.parametrize("text", ["Here is my first note on it.", "Reply Confirmed first and I'll send the address.",
                                  "First, buyers verify every fact independently."])
def test_ordinary_uses_of_first_pass(on, text):
    assert "first_come" not in verified_copy.problems(text, GUARDED)


def test_guarded_contract_copy_has_no_urgency_or_first_come_terms(on):
    assert contract_blast.urgency_line(GUARDED, NOW) == "" and contract_blast.urgency_short(GUARDED, NOW) == ""
    body = contract_blast.email_body(GUARDED, 88_500, NOW, footer=False)
    text = contract_blast.sms_body(GUARDED, NOW)
    for copy in (body, text):
        low = copy.lower()
        assert "first signed" not in low and "takes it" not in low and "walkthroughs" not in low
        assert verified_copy.problems(copy, GUARDED) == []
    assert all(line in text for line in LINES)


def test_an_unguarded_signed_deal_keeps_its_urgency_paragraph(on):
    assert "Walkthroughs with the listing agent" in contract_blast.urgency_line(PLAIN, NOW)


def test_watch_key_fails_closed_on_the_wrong_record(monkeypatch):
    watch = _watch()
    deals = {"live": GUARDED, "dead": {"street": "4410 Example Ave", "stage": "DEAD"},
             "title": {"street": "Open title: 4410 Example Ave", "stage": "INQUIRY"},
             "other": {**GUARDED, "street": "77 Sample Rd"}, "unsigned": {"street": "4410 Example Ave", "stage": "FLOOR_CONFIRMED"}}
    monkeypatch.setattr(dl, "doc", lambda: {"deals": deals})
    assert watch._deal_for("4410 Example", "live", True)[0] == "live"
    assert watch._deal_for("4410 Example", "dead", True) == (None, None, "dead")
    assert watch._deal_for("4410 Example", "title", True) == (None, None, "admin_record")
    assert watch._deal_for("4410 Example", "other", True) == (None, None, "street_mismatch")
    assert watch._deal_for("4410 Example", "unsigned", True) == (None, None, "not_a_contract")
    assert watch._deal_for("4410 Example", "nope", True) == (None, None, "key_missing")
    out = watch.check_deals({"deals": [{"match": "4410 Example", "key": "dead", "label": "H", "contract": True}]}, {}, NOW, {})
    assert [c for c, _ in out] == ["deal:H:key_invalid:dead"]                # never falls back to the street match


def test_a_confirmation_alone_is_not_a_secured_buyer(on, monkeypatch):
    watch = _watch()
    conf = {"anti_circumvention_confirmed": True}
    deal = {**GUARDED, "buyers": {"a@example.com": dict(conf)}}
    status = watch.buyer_status(deal)
    assert not status["secured"] and status["confirmed_non_circumvention_only"] == 1 and status["label"].startswith("NO BUYER COMMITTED")
    assert not buyer_targets.confirmed_buyer(deal)
    assert not buyer_targets.confirmed_buyer({**deal, "stage": "BUYER_MATCHED"})
    priced = {**deal, "buyers": {"a@example.com": {**conf, "committed_price": 88_500}}}
    assert buyer_targets.confirmed_buyer(priced) and not watch.buyer_status(priced)["secured"]
    funded = {**deal, "buyers": {"a@example.com": {**conf, "committed_price": 88_500, "pof_on_file": True}}}
    assert watch.buyer_status(funded)["secured"]
    monkeypatch.setattr(dl, "doc", lambda: {"deals": {"live": deal}})
    spec = {"match": "4410 Example", "key": "live", "label": "H", "contract": True, "deadline": "2026-12-21T22:00:00+00:00"}
    codes = [c for c, _ in watch.check_deals({"deals": [spec]}, {}, NOW, {})]
    assert "deal:H:no-committed-buyer" in codes


def test_a_confirmation_does_not_end_the_buyer_hunt():
    deal = {"status": "BUYER_HUNT", "buyer_hunt_at": "2026-12-18T00:00:00+00:00", "buyers": {"a@example.com": {"anti_circumvention_confirmed": True}}}
    buyer_targets.mark_hunt(deal, NOW)
    assert deal["status"] == "BUYER_HUNT"


def test_closed_or_cancelled_keys_fail_closed_and_counts_do_not_overlap(monkeypatch):
    watch = _watch()
    deals = {"c": {**GUARDED, "status": "CANCELLED"}, "s": {**GUARDED, "stage": "CLOSED"}}
    monkeypatch.setattr(dl, "doc", lambda: {"deals": deals})
    assert watch._deal_for("4410 Example", "c", True)[2] == "dead" and watch._deal_for("4410 Example", "s", True)[2] == "dead"
    both = {**GUARDED, "buyers": {"a@example.com": {"anti_circumvention_confirmed": True},
                                  "b@example.com": {"anti_circumvention_confirmed": True, "committed_price": 88_500}}}
    status = watch.buyer_status(both)
    assert status["confirmed_non_circumvention_only"] == 1 and status["committed_price"] == 1 and not status["secured"]
