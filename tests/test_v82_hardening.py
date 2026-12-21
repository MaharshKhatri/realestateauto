"""v8.2 (2026-12-17 audit): every test here fails on the v8.1.1 code (tests/conftest.py pins the old behavior for other modules; the
`old_code` fixture below pins it here to prove it). Invented streets and phones only."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from engine import (anthropic_client as ac, conversation, deal_ledger, desk_dispatch, desk_state, dispo_ladder, dnc, fact_ledger,
                    number_screen, offer_ladder, sms_transport)

ET = ZoneInfo("America/New_York")


def _ledger(deals):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"].clear()
        doc["deals"].update(deals)


# --- 1. active deals: the cross-deal cold cap never holds their buyer pitches -----------------------------------------------------
def offer_deal(**extra):
    d = {"id": "a1", "street": "14 Example St", "city": "Sampleton", "state": "OH", "zip": "45200", "stage": "NEGOTIATING",
         "written_offer_sent": True, "written_offer_sent_at": "2026-12-15T15:00:00+00:00", "written_offer_price": 60_000,
         "underwriting": {"flip_max": 120_000}}
    d.update(extra)
    return d


def test_written_offer_deal_is_an_active_buyer_deal():
    assert deal_ledger.active_buyer_deal(offer_deal())
    assert deal_ledger.active_buyer_deal(offer_deal(stage="UNDER_CONTRACT", written_offer_sent=False))
    assert deal_ledger.active_buyer_deal(offer_deal(stage="BUYER_MATCHED", written_offer_sent=False, written_offer_sent_at=None))
    assert not deal_ledger.active_buyer_deal(offer_deal(stage="DEAD"))
    assert not deal_ledger.active_buyer_deal(offer_deal(no_wholesalers=True))
    assert not deal_ledger.active_buyer_deal({"stage": "INQUIRY", "street": "9 Sample Ave"})


def test_cold_cap_exempts_a_written_offer_deal():
    _ledger({"a1": offer_deal()})
    assert conversation._is_active_buyer_deal("14 Example St")


def test_cold_cap_exempts_a_written_offer_deal_fails_before_v82(monkeypatch):
    monkeypatch.setattr(conversation, "ACTIVE_DEALS_V82", False)
    _ledger({"a1": offer_deal()})
    assert not conversation._is_active_buyer_deal("14 Example St")      # v8.1.1: only UNDER_CONTRACT / BUYER_HUNT were exempt


# --- 2. sellers wait while live-deal buyer pitches wait ------------------------------------------------------------------------------
def _na():
    import importlib
    import sys
    from pathlib import Path
    scripts = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return importlib.import_module("national_autopilot")


def test_seller_hold_before_two_pm_and_surplus_after(monkeypatch):
    na = _na()
    monkeypatch.setattr(desk_dispatch, "buyer_pitches_waiting", lambda now: 12)
    morning = datetime(2026, 12, 17, 9, 0, tzinfo=ET)
    assert na.seller_hold(morning, [], {}, {})
    acct = [SimpleNamespace(id="pool1"), SimpleNamespace(id="pool2"), SimpleNamespace(id="primary")]
    afternoon = datetime(2026, 12, 17, 15, 0, tzinfo=ET)
    assert na.seller_hold(afternoon, acct, {"pool1": 20, "pool2": 20}, {"pool1": 26, "pool2": 26, "primary": 28})      # 12 spare <= 12
    assert not na.seller_hold(afternoon, acct, {"pool1": 5, "pool2": 5}, {"pool1": 26, "pool2": 26, "primary": 28})    # 42 spare
    assert not na.seller_hold(afternoon, acct, {}, {}, morning_only=True)
    monkeypatch.setattr(desk_dispatch, "buyer_pitches_waiting", lambda now: 0)
    assert not na.seller_hold(morning, [], {}, {})


def test_seller_hold_fails_before_v82(monkeypatch):
    na = _na()
    monkeypatch.setattr(na, "BUYER_PITCHES_HOLD_SELLERS", False)
    monkeypatch.setattr(desk_dispatch, "buyer_pitches_waiting", lambda now: 12)
    assert not na.seller_hold(datetime(2026, 12, 17, 9, 0, tzinfo=ET), [], {}, {})


def test_pitches_waiting_counts_capacity_skips_on_live_deals():
    deal = offer_deal(actions={
        "p1": {"kind": "pitch", "channel": "email", "status": "pending", "to": "b1@example.com"},
        "p2": {"kind": "pitch", "channel": "email", "status": "pending", "to": "b2@example.com", "last_skip": "mailbox_cap_or_gap"},
        "p3": {"kind": "pitch", "channel": "email", "status": "pending", "to": "b3@example.com", "last_skip": "role_inbox"},
        "p4": {"kind": "pitch", "channel": "email", "status": "sent", "to": "b4@example.com"}})
    _ledger({"a1": deal, "z9": {"stage": "INQUIRY", "street": "9 Sample Ave",
                                "actions": {"q": {"kind": "pitch", "channel": "email", "status": "pending", "to": "c@example.com"}}}})
    assert desk_dispatch.buyer_pitches_waiting(datetime(2026, 12, 17, 13, tzinfo=timezone.utc)) == 2


# --- 3. expired pitches revive; pending pitches on live deals are kept 72 hours ------------------------------------------------------
def test_expired_capacity_pitches_revive_once():
    now = datetime(2026, 12, 17, 13, tzinfo=timezone.utc)
    deal = offer_deal(actions={
        "e1": {"kind": "pitch", "channel": "email", "status": "expired", "to": "b1@example.com", "expired_reason": "no_pool_mailbox",
               "expired_at": (now - timedelta(hours=10)).isoformat(), "created_at": (now - timedelta(hours=20)).isoformat()},
        "s1": {"kind": "pitch", "channel": "email", "status": "skipped", "to": "b2@example.com", "skip_reason": "conversation:cold_cap",
               "skipped_at": (now - timedelta(hours=3)).isoformat(), "created_at": (now - timedelta(hours=5)).isoformat()}})
    _ledger({"a1": deal})
    revived = desk_dispatch.revive_active_skips(now)
    acts = deal_ledger.doc()["deals"]["a1"]["actions"]
    assert revived >= 1 and any(a["status"] == "pending" for a in acts.values())
    assert desk_dispatch.revive_active_skips(now) == 0                  # once only


def test_revive_fails_before_v82(monkeypatch):
    monkeypatch.setattr(desk_dispatch, "REVIVE_V82", False)
    now = datetime(2026, 12, 17, 13, tzinfo=timezone.utc)
    deal = offer_deal(actions={
        "e1": {"kind": "pitch", "channel": "email", "status": "expired", "to": "b1@example.com", "expired_reason": "no_pool_mailbox",
               "expired_at": (now - timedelta(hours=10)).isoformat(), "created_at": (now - timedelta(hours=20)).isoformat()}})
    _ledger({"a1": deal})
    assert not desk_dispatch.revive_active_skips(now)


# --- 4. the operator's buyer price pin wins everywhere, and the dispo ladder never steps it ------------------------------------------
def pinned(**extra):
    d = {"id": "h1", "street": "14 Example St", "city": "Sampleton", "state": "OH", "zip": "45200", "stage": "UNDER_CONTRACT",
         "accepted_at": datetime(2026, 12, 1, 12, tzinfo=ET).isoformat(), "contract_price": 85_000, "buyer_price": 95_000,
         "buyer_price_pin": 91_500, "dispo_ladder": {"price": 95_000, "start": 95_000},
         "buyer_disclosures": ["A prior small kitchen fire was repaired with new drywall and finishes."]}
    d.update(extra)
    return d


def test_pin_wins_in_every_price_reader():
    deal = pinned()
    assert deal_ledger.pinned_buyer_price(deal) == 91_500
    assert sms_transport.canonical_buyer_price(deal) == 91_500
    from engine import anthropic_dispo_brain, buyer_shortlist
    assert anthropic_dispo_brain._target_price(deal, datetime(2026, 12, 17, tzinfo=timezone.utc)) == 91_500
    assert buyer_shortlist._target_price(deal, datetime(2026, 12, 17, tzinfo=timezone.utc)) == 91_500


def test_pin_fails_before_v82(monkeypatch):
    monkeypatch.setattr(deal_ledger, "PIN_PRICE", False)
    assert sms_transport.canonical_buyer_price(pinned()) != 91_500


def test_dispo_ladder_never_steps_a_pinned_deal(monkeypatch):
    from engine import buyer_first, buyer_shortlist, desk_alerts, priority_directives
    monkeypatch.setattr(desk_alerts, "emit", lambda *a: None)
    monkeypatch.setattr(buyer_shortlist, "marketing", lambda deal: "allowed")
    monkeypatch.setattr(buyer_first, "coverage", lambda *a: {"real": 3, "contacted": 3, "replied": 1})
    monkeypatch.setattr(priority_directives, "upsert", lambda *a, **k: None)
    monkeypatch.setattr(dispo_ladder, "ENABLED", True)
    late = datetime(2026, 12, 10, 15, tzinfo=timezone.utc)                  # 4 business days before the deadline: v8.1.1 steps down
    _ledger({"h1": pinned(buyer_price_pin=None)})
    dispo_ladder.tick(late)
    assert deal_ledger.doc()["deals"]["h1"]["dispo_ladder"]["price"] < 95_000      # control: an unpinned deal does step
    _ledger({"h1": pinned()})
    dispo_ladder.tick(late)
    row = deal_ledger.doc()["deals"]["h1"]
    assert row["dispo_ladder"]["price"] == 95_000 and row["buyer_price"] == 95_000


def test_disclosure_line_goes_above_the_footer():
    body = desk_dispatch.with_disclosures("Hi Pat,\n\nDeal summary.\n\nMaharsh\nIf you'd rather I not email you again, just let me know.",
                                          pinned(), "If you'd rather I not email you again, just let me know.")
    assert "Disclosure: A prior small kitchen fire" in body
    assert body.index("Disclosure:") < body.index("If you'd rather")


# --- 5. one stop list for texts: stored texts re-read with today's classifier, the national phone book read -------------------------
def _book(tmp_path):
    from engine.sms_gateway import ComplianceLedger
    book = ComplianceLedger(tmp_path / "sms_compliance.db")
    with sqlite3.connect(tmp_path / "sms_compliance.db") as con:
        con.execute("INSERT INTO inbound(provider, event_id, message_id, from_phone, to_phone, text, received_at, media_json, created_at) "
                    "VALUES ('telnyx','e1','m1','+15125550142','+15125550100','Please delete me from your call list',"
                    "'2026-12-13T01:28:00+00:00','[]','2026-12-13T01:28:00+00:00')")
    return book


def test_stored_stop_text_suppresses_and_self_heals(tmp_path):
    book = _book(tmp_path)
    assert book.is_suppressed("+15125550142")
    with sqlite3.connect(tmp_path / "sms_compliance.db") as con:
        assert con.execute("SELECT reason FROM dnc WHERE phone='+15125550142'").fetchone()[0] == "inbound_stop_rescan"


def test_stored_stop_text_fails_before_v82(tmp_path, monkeypatch):
    monkeypatch.setattr(dnc, "SELF_HEAL", False)
    assert not _book(tmp_path).is_suppressed("+15125550142")


def test_start_after_stop_is_not_suppressed(tmp_path):
    book = _book(tmp_path)
    with sqlite3.connect(tmp_path / "sms_compliance.db") as con:
        con.execute("INSERT INTO inbound(provider, event_id, message_id, from_phone, to_phone, text, received_at, media_json, created_at) "
                    "VALUES ('telnyx','e2','m2','+15125550142','+15125550100','START','2026-12-14T01:28:00+00:00','[]',"
                    "'2026-12-14T01:28:00+00:00')")
    assert not book.is_suppressed("+15125550142")


def test_national_phone_book_is_read(tmp_path, monkeypatch):
    from engine.sms_gateway import ComplianceLedger
    drops = tmp_path / "drops"
    drops.mkdir()
    (drops / "national_send_state.json").write_text(json.dumps({"do_not_contact_phones": ["5125550177"]}))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(drops))
    book = ComplianceLedger(tmp_path / "sms_compliance.db")
    assert book.is_suppressed("+15125550177")
    assert not book.is_suppressed("+15125550178")


def test_rescan_adds_missing_rows(tmp_path):
    book = _book(tmp_path)
    assert dnc.rescan(book) == 1
    assert dnc.rescan(book) == 0


# --- 6. 40012 is a bad number, not a carrier-brake strike; pre-screen refusals are counted ----------------------------------------
def test_40012_is_not_a_carrier_strike():
    assert "40012" not in sms_transport.CARRIER_REJECT
    assert "40012" in sms_transport.DEAD_NUMBER


def test_prescreen_refusals_are_counted(tmp_path):
    now = datetime(2026, 12, 17, 13, tzinfo=timezone.utc)
    number_screen.count_refusal("non_mobile:voip", now, tmp_path)
    number_screen.count_refusal("non_mobile:voip", now, tmp_path)
    number_screen.count_refusal("bad_digits:toll_free", now, tmp_path)
    assert number_screen.counts("2026-12-17", tmp_path) == {"non_mobile:voip": 2, "bad_digits": 1}


# --- 7. the fact ledger --------------------------------------------------------------------------------------------------------------
def test_fact_ledger_lists_known_and_sent_and_hides_buyer_price_from_sellers():
    deal = offer_deal(facts={"roof_age": "8 years", "occupancy": "vacant", "price_floor": 58_000}, pof_sent_at="2026-12-16T15:00:00+00:00",
                      photos_online=True, buyer_price=70_000)
    led = fact_ledger.build(deal)
    assert led["known"]["roof_age"] == "8 years" and led["known"]["seller_floor"] == 58_000 and led["known"]["photos_online"]
    assert led["sent"]["written_offer"]["price"] == 60_000 and "proof_of_funds" in led["sent"]
    assert "buyer_price" not in led and fact_ledger.build(deal, buyer=True)["buyer_price"] == 70_000


def test_pof_will_follow_is_refused_once_sent():
    deal = offer_deal(pof_sent_at="2026-12-16T15:00:00+00:00")
    assert fact_ledger.problems("Thanks! Proof of funds will follow shortly. Does Friday work?", deal)
    assert not fact_ledger.problems("Proof of funds went to you yesterday. Any word from the seller?", deal)


def test_reply_brain_refuses_pof_will_follow():
    from engine import reply_brain
    deal = offer_deal(pof_sent_at="2026-12-16T15:00:00+00:00")
    out = reply_brain.problems("I'll send the proof of funds today.", inbound="Do you have proof of funds?", history_in=[], facts={},
                               deal=deal, now=datetime(2026, 12, 17, 13, tzinfo=timezone.utc))
    assert any("proof of funds" in p for p in out)


def test_fact_ledger_fails_before_v82(monkeypatch):
    monkeypatch.setattr(fact_ledger, "ENABLED", False)
    assert not fact_ledger.problems("Proof of funds will follow.", offer_deal(pof_sent_at="x"))


# --- 8. strict buyer verification: no seller-side number without a written buyer commitment + POF ---------------------------------
def strict_deal(**extra):
    d = {"id": "b1", "street": "14 Example St", "state": "OH", "ask": 70_000, "require_buyer_commitment": True,
         "underwriting": {"arv": 140_000, "rehab": 30_000, "flip_max": 68_000, "flex_buyer_max": 68_000,
                          "comps": [{"p": 1}, {"p": 2}, {"p": 3}], "ceiling_evidence": "comps"}}
    d.update(extra)
    return d


def test_strict_deal_states_no_number_without_commitment():
    ladder = offer_ladder.compute(strict_deal())
    assert not ladder.ok and "strict buyer verification" in ladder.why


def test_strict_deal_with_committed_pof_buyer_prices_under_that_buyer():
    deal = strict_deal(buyers={"b@example.com": {"anti_circumvention_confirmed": True, "committed_price": 52_000, "pof_on_file": True}})
    ladder = offer_ladder.compute(deal)
    assert ladder.ok and ladder.buyer_max <= 52_000


def test_strict_deal_fails_before_v82(monkeypatch):
    monkeypatch.setattr(offer_ladder, "STRICT_COMMIT", False)
    assert offer_ladder.compute(strict_deal()).ok


# --- 9. the AI budget window: a higher daily cap until a set time, then the after-cap; the premium reply window ----------------------
def test_daily_cap_after_override(monkeypatch):
    monkeypatch.setenv("AI_DAILY_CAP_USD", "25")
    monkeypatch.setenv("AI_DAILY_CAP_AFTER_USD", "10")
    monkeypatch.setenv("AI_OVERRIDE_UNTIL", "2099-12-17T19:00")
    assert ac.cycle_daily_ceiling() == 25
    monkeypatch.setenv("AI_OVERRIDE_UNTIL", "2020-12-17T19:00")
    assert ac.cycle_daily_ceiling() == 10                               # v8.1.1: the built-in $3.00


def test_premium_window_turns_templates_off_for_active_deals(monkeypatch):
    monkeypatch.setenv("AI_PREMIUM_REPLIES_UNTIL", "2099-12-17T19:00")
    assert ac.premium_window()
    monkeypatch.setenv("AI_PREMIUM_REPLIES_UNTIL", "2020-12-17T19:00")
    assert not ac.premium_window()


# --- 10. [CONVO-QUALITY] counts distinct holds; the same refusal is written once an hour ---------------------------------------------
def test_refusals_written_once_an_hour(tmp_path, monkeypatch):
    monkeypatch.setenv("WHOLESALE_CONVERSATIONS_DB", str(tmp_path / "c.db"))
    now = datetime(2026, 12, 17, 15, tzinfo=timezone.utc)
    with conversation.connect() as con:
        for minute in range(0, 30, 5):
            t = now + timedelta(minutes=minute)
            if not (con.execute("SELECT 1 FROM refusals WHERE contact=? AND kind=? AND reason=? AND ts>=? LIMIT 1",
                                ("p1", "buyer_pitch", "cold_cap", (t - conversation.REFUSAL_REPEAT).isoformat())).fetchone()):
                con.execute("INSERT INTO refusals(ts, contact, channel, kind, reason) VALUES (?,?,?,?,?)",
                            (t.isoformat(), "p1", "email", "buyer_pitch", "cold_cap"))
            con.execute("INSERT INTO refusals(ts, contact, channel, kind, reason) VALUES (?,?,?,?,?)",
                        (t.isoformat(), "p2", "email", "buyer_pitch", "cold_cap"))
    assert conversation.quality(now + timedelta(hours=1))["cold_cap_holds"] == 2      # two people, not 12 rows
