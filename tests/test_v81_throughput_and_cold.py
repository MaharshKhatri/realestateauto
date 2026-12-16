"""v8.1 (operator 2026-12-16) items 4-6: strict SMS tiers, warm-deal buyer pitches past the cross-deal cold cap, Indiana disclosure on
buyer texts, one buyer price at send time, a real deal snapshot for a buyer who asks by e-mail, no automated sends from the primary, the
4-metro cold whitelist, the duplicate-LOI guard, lender / title / vendor senders outside the seller state machine, counter shorthand,
listing-aware zero-reask, auto-close of dead threads and one urgent answer to a competing offer. Invented streets, people and numbers only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import (
    ai_negotiator, auto_negotiator, conversation, deal_ledger, desk_state, offer_letter, outreach_policy, sms_negotiator as sn,
    sms_transport, zero_reask,
)
from engine.human_copy import lint
from scripts import national_autopilot as na

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)


# ---------- item 4: SMS priority tiers ----------

@pytest.mark.parametrize("deal,tier", [
    ({"stage": "UNDER_CONTRACT"}, 1),
    ({"stage": "INQUIRY", "contract_executed": True}, 1),
    ({"stage": "FLOOR_CONFIRMED"}, 2),
    ({"stage": "INQUIRY", "last_cash_offer": 61000}, 2),
    ({"stage": "BUYER_MATCHED"}, 3),
    ({"stage": "INQUIRY"}, 4),
    ({}, 4),
])
def test_sms_tiers(deal, tier):
    assert sms_transport.sms_tier(deal) == tier


def test_tiers_order_contract_before_offer_before_matched():
    deals = [{"stage": "BUYER_MATCHED"}, {"stage": "INQUIRY"}, {"stage": "UNDER_CONTRACT"}, {"stage": "FLOOR_CONFIRMED"}]
    assert [sms_transport.sms_tier(d) for d in sorted(deals, key=sms_transport.sms_tier)] == [1, 2, 3, 4]


# ---------- item 4: warm-deal buyer pitches ----------

@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))

    def write(deals):
        desk_state.atomic(deal_ledger.path(), json.dumps({"deals": deals}))
    return write


def test_a_live_negotiation_is_a_warm_pitch_deal_and_a_cold_inquiry_is_not(ledger, monkeypatch):
    from engine import deal_underwriting
    monkeypatch.setattr(deal_underwriting, "is_viable_for_buyer_blast", lambda d: (True, ""))
    ledger({"a": {"street": "12 Sample Ave", "state": "OH", "stage": "FLOOR_CONFIRMED"},
            "b": {"street": "14 Sample Ave", "state": "OH", "stage": "INQUIRY"},
            "c": {"street": "16 Sample Ave", "state": "OH", "stage": "BUYER_MATCHED", "no_wholesalers": True}})
    assert conversation._is_warm_buyer_deal("12 Sample Ave")
    assert not conversation._is_warm_buyer_deal("14 Sample Ave")
    assert not conversation._is_warm_buyer_deal("16 Sample Ave")


# ---------- item 2 / 4: one buyer price at send time ----------

def test_a_stale_staged_price_is_replaced_by_the_deals_buyer_price():
    deal = {"street": "9 Sample Ln", "state": "OH", "buyer_price": 95000}
    out = sms_transport.canonical_price_text("Price is $115,000 cash, ARV around $150K, rehab $20k.", deal)
    assert out == "Price is $95,000 cash, ARV around $150K, rehab $20k."


def test_the_dispo_ladder_step_wins_and_spacing_is_kept():
    deal = {"street": "9 Sample Ln", "state": "OH", "buyer_price": 103000, "dispo_ladder": {"price": 100500}}
    assert sms_transport.canonical_price_text("At $103,000 it pencils.", deal) == "At $100,500 it pencils."


def test_no_price_on_record_leaves_the_text_alone():
    assert sms_transport.canonical_price_text("At $103,000 it pencils.", {"street": "9 Sample Ln"}) == "At $103,000 it pencils."


# ---------- item 2: the buyer's e-mailed snapshot ----------

def test_the_snapshot_carries_real_numbers_but_no_street_before_confirmed():
    deal = {"street": "9 Sample Ln", "city": "Columbus", "state": "OH", "stage": "FLOOR_CONFIRMED", "beds": 3, "baths": 1, "sqft": 1100,
            "buyer_price": 95000, "facts": {"rehab_estimate_band": [15000, 20000], "arv_band": [150000, 160000]}}
    locked = sn.packet_snapshot(deal, unlocked=False)
    text = "\n".join(locked)
    assert "9 Sample" not in text and "Location: Columbus, OH" in text
    assert "Estimated rehab: $15,000-$20,000" in text and "ARV: $150,000-$160,000" in text
    assert "1,100 sq ft" not in text
    unlocked = "\n".join(sn.packet_snapshot(deal, unlocked=True))
    assert "Property: 9 Sample Ln" in unlocked and "$95,000" in unlocked and "1,100 sq ft" in unlocked


# ---------- item 5: nothing automated from the primary ----------

def test_the_primary_takes_no_automated_cold_send(monkeypatch):
    acct = na.Account(id="primary", user="primary@example.com", password="x", primary=True)
    st = {"accounts": {}}
    monkeypatch.setattr(na, "PRIMARY_DESK_CAP", None)
    before = na.account_cap(acct, st, NOW)
    monkeypatch.setattr(na, "PRIMARY_DESK_CAP", 0)
    assert before > 0 and na.account_cap(acct, st, NOW) == 0


def test_primary_desk_cap_env(monkeypatch):
    monkeypatch.delenv("PRIMARY_DESK_CAP", raising=False)
    assert na._primary_desk_cap() == 0
    monkeypatch.setenv("PRIMARY_DESK_CAP", "off")
    assert na._primary_desk_cap() is None
    monkeypatch.setenv("PRIMARY_DESK_CAP", "5")
    assert na._primary_desk_cap() == 5


# ---------- item 5: the 4-metro cold whitelist ----------

@pytest.mark.parametrize("item,blocked", [
    ({"zip": "43206", "city": "Columbus", "state": "OH"}, False),
    ({"zip": "48205", "state": "MI"}, False),
    ({"city": "Memphis", "state": "TN"}, False),
    ({"zip": "35208", "state": "AL"}, False),
    ({"zip": "45211", "city": "Cincinnati", "state": "OH"}, True),
    ({"city": "Indianapolis", "state": "IN"}, True),
    ({"state": "OH"}, True),
])
def test_cold_metro_whitelist(monkeypatch, item, blocked):
    monkeypatch.setattr(na, "COLD_METRO_WHITELIST", ("columbus", "detroit", "memphis", "birmingham"))
    assert bool(na.cold_metro_block(item)) is blocked


def test_whitelist_env_default_and_off(monkeypatch):
    monkeypatch.delenv("COLD_METRO_WHITELIST", raising=False)
    assert na._cold_whitelist() == ("columbus", "detroit", "memphis", "birmingham")
    monkeypatch.setenv("COLD_METRO_WHITELIST", "off")
    assert na._cold_whitelist() == ()


# ---------- item 5: duplicate LOI guard ----------

def test_a_second_letter_within_24_hours_is_a_duplicate(monkeypatch):
    deal = {"offer_letters": {"a": {"status": "sent", "sent_at": (NOW - timedelta(hours=2)).isoformat()}}}
    assert offer_letter.duplicate_letter(deal, "b", {}, NOW) == "a"
    old = {"offer_letters": {"a": {"status": "sent", "sent_at": (NOW - timedelta(hours=30)).isoformat()}}}
    assert offer_letter.duplicate_letter(old, "b", {}, NOW) == ""
    failed = {"offer_letters": {"a": {"status": "failed", "sent_at": (NOW - timedelta(hours=2)).isoformat()}}}
    assert offer_letter.duplicate_letter(failed, "b", {}, NOW) == ""


# ---------- item 6: lender / title / vendor senders ----------

@pytest.mark.parametrize("sender,vendor", [
    ("closer@axelradcapital.com", True), ("ops@holtonwise.com", True), ("escrow@sampletitleco.com", True),
    ("a@exampletitleagency.com", True), ("agent@kw.com", False), ("pat@gmail.com", False), ("agent@entitled-homes-example.com", False),
])
def test_vendor_senders_are_notices(monkeypatch, sender, vendor):
    monkeypatch.setattr(auto_negotiator, "VENDOR_NOTICES", True)
    assert auto_negotiator.is_notice_sender(sender) is vendor


def test_vendors_were_answered_before(monkeypatch):
    monkeypatch.setattr(auto_negotiator, "VENDOR_NOTICES", False)
    assert not auto_negotiator.is_notice_sender("closer@axelradcapital.com")


# ---------- item 6: counter shorthand ----------

def test_counter_shorthand_is_read(monkeypatch):
    monkeypatch.setattr(deal_ledger, "COUNTER_PARSE", True)
    out = deal_ledger.counter_facts("Seller is countering 54, may get him to 49k")
    assert out.get("price_floor") == 54000 and out.get("soft_floor") == 49000
    assert deal_ledger.counter_facts("Anything under $130k was rejected").get("reject_below") == 130000


@pytest.mark.parametrize("text", ["The roof is 54 years old", "Rent is 1200 a month", "Call me at 3"])
def test_ordinary_numbers_are_not_counters(monkeypatch, text):
    monkeypatch.setattr(deal_ledger, "COUNTER_PARSE", True)
    assert not deal_ledger.counter_facts(text)


# ---------- item 6: the listing answers questions ----------

def test_the_listing_description_counts_as_answered(monkeypatch):
    monkeypatch.setattr(zero_reask, "LISTING_AWARE", True)
    deal = {"description": "Vacant 3 bed, tenant moved out, sold as-is."}
    listing = zero_reask.listing_text(deal)
    assert zero_reask.reask("Is the house vacant or occupied?", [], {}, listing) == "occupancy"
    monkeypatch.setattr(zero_reask, "LISTING_AWARE", False)
    assert zero_reask.reask("Is the house vacant or occupied?", [], {}, listing) == ""


# ---------- item 6: auto-close ----------

@pytest.mark.parametrize("text,reason", [
    ("It's fully renovated, $115K is not gonna work", "retail_flip"),
    ("Please don't waste my time with lowballs", "do_not_waste_time"),
    ("Property is under contract", "under_contract_elsewhere"),
    ("It's pending, sorry", "under_contract_elsewhere"),
    ("Seller accepted your offer!", ""),
    ("Not under contract yet", ""),
    ("Write it up after we have an accepted offer", ""),
])
def test_close_reasons(monkeypatch, text, reason):
    from engine import hot_reply_alerts
    monkeypatch.setattr(hot_reply_alerts, "CONDITIONAL_ACCEPT", True)     # v7.4's rule, pinned off for test modules by conftest
    monkeypatch.setattr(deal_ledger, "AUTO_CLOSE", True)
    got = deal_ledger.close_reason({"stage": "FLOOR_CONFIRMED"}, text)
    assert (got == reason) if reason else not got


def test_our_own_contract_is_never_auto_closed(monkeypatch):
    monkeypatch.setattr(deal_ledger, "AUTO_CLOSE", True)
    assert not deal_ledger.close_reason({"stage": "UNDER_CONTRACT"}, "Property is under contract")


def test_apply_message_marks_the_deal_dead(monkeypatch):
    monkeypatch.setattr(deal_ledger, "AUTO_CLOSE", True)
    deal = {"id": "d81", "stage": "FLOOR_CONFIRMED", "street": "9 Sample Ln", "state": "OH"}
    deal_ledger.apply_message(deal, who="agent@brokerage-example.com", role="seller", text="Property is under contract",
                              message_id="m1", now=NOW)
    assert deal["stage"] == "DEAD" and deal["dead_reason"] == "under_contract_elsewhere"


# ---------- item 6: competing offers ----------

def test_the_competing_offer_answer_is_truthful_and_clean():
    body = ai_negotiator.competing_reply_body("Pat", "9 Sample Ln")
    assert "What price and terms would win it today?" in body and "14-21 days" in body
    assert outreach_policy.APPROVED_POF_LINE in body
    assert not lint(body)
    assert not outreach_policy.copy_error(body)
    assert not outreach_policy.FINANCIAL.search(body.replace(outreach_policy.APPROVED_POF_LINE, " "))


def test_the_competing_offer_text_makes_no_funds_claim():
    assert "Proof of funds comes with the signed purchase agreement" in sn.COMPETING_SMS
    assert not outreach_policy.FINANCIAL.search(sn.COMPETING_SMS)
    assert "$" not in sn.COMPETING_SMS


def test_a_reply_in_the_primarys_own_thread_is_outside_the_desk_cap(monkeypatch):
    acct = na.Account(id="primary", user="primary@example.com", password="x", primary=True)
    monkeypatch.setattr(na, "PRIMARY_DESK_CAP", 0)
    monkeypatch.setattr(na, "mailbox_sends_24h", lambda *a, **k: 3)
    assert na.daily_cap_block(acct, {"accounts": {}}, NOW)                       # a cold / new send from the primary: refused
    assert not na.daily_cap_block(acct, {"accounts": {}}, NOW, thread_reply=True)  # an answer in its thread: allowed
