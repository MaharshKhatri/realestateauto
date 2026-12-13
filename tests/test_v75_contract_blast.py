"""v7.5 (operator 2026-12-13): a deal we hold a signed seller contract on goes to EVERY reachable buyer (no shortlist cap, no cross-deal
cold cap), contract pitches go before every other buyer pitch, a BUYER_HUNT shortlist holds 25, and only signed deals carry the truthful
walkthrough window / closing date / first-signed-assignment urgency (never cancel or inspection wording). Invented buyers, streets and
numbers only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from engine import (
    buyer_first, buyer_shortlist as bs, contract_blast as cb, deal_ledger, desk_alerts, desk_dispatch, desk_state, listing_agents,
    sms_gateway, sms_transport,
)

UTC = timezone.utc
MON = datetime(2026, 12, 14, 13, 31, tzinfo=UTC)          # Monday 8:31 AM ET
SUN = datetime(2026, 12, 13, 23, 0, tzinfo=UTC)           # Sunday 6:00 PM ET
KEY = "deal-columbus-75"
URGENCY = {"walk_start": "2026-12-14", "walk_end": "2026-12-16", "closing_date": "2026-12-30"}


def _deal(**over):
    deal = {"id": KEY, "street": "12 Example Ave", "city": "Columbus", "state": "OH", "zip": "43205", "market": "Columbus, OH",
            "stage": "UNDER_CONTRACT", "contract_executed": True, "facts": {"price_floor": "95000"}, "underwriting": {"flip_max": 140000},
            "beds": 3, "ask": 127000, "buyer_price": 103000, "property_type": "single family", "rehab": "medium rehab", "buyers": {},
            "agent_email": "agent@brokerage-example.com", "agent_name": "Pat Agent", "agent_phone": "+16145550199",
            "contract_urgency": dict(URGENCY)}
    deal.update(over)
    return deal


def _buyer(n, **over):
    row = {"name": f"Buyer {n} LLC", "email": f"buyer{n}@invest-example.com", "email_verdict": "SAFE_TO_EMAIL", "market": "Columbus, OH",
           "state": "OH", "zips": ["43205"], "price_min": 60000, "max_price": 180000, "box": "single family rehab",
           "last_purchase": (MON - timedelta(days=30)).date().isoformat()}
    row.update(over)
    return row


def _texter(n):
    return {"name": f"Texter {n} LLC", "phone": f"+1614555{n:04d}", "market": "Columbus, OH", "state": "OH", "zips": ["43205"],
            "price_min": 60000, "max_price": 180000, "box": "single family rehab"}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    for name, value in {"DESK_STATE_DIR": tmp_path, "SMS_STATE_DIR": tmp_path, "METRO_BLAST_ENABLED": "on",
                        "SMS_TRANSPORT_MODE": "copy_paste_queue"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: True)
    registry = [_buyer(i) for i in range(1, 41)] + [_texter(i) for i in range(1, 11)]
    monkeypatch.setattr(bs, "_registry", lambda: registry)
    monkeypatch.setattr(bs, "_pof_ids", lambda: set())
    monkeypatch.setattr(bs, "sms_permitted", lambda phone: False)
    monkeypatch.setattr(bs, "_suppressed", lambda buyer, now: False)
    monkeypatch.setattr(bs, "_text_dead", lambda phone: False)
    monkeypatch.setattr(listing_agents, "is_listing_agent", lambda contact: False)
    monkeypatch.setattr(cb, "_matched", lambda *a, **k: [])
    routed: list[str] = []
    monkeypatch.setattr(sms_transport, "enqueue_action", lambda deal, a, now: routed.append(a["id"]) or True)
    monkeypatch.setattr(sms_transport, "queued", lambda aid: aid in routed)
    monkeypatch.setattr(desk_dispatch, "finish", lambda key, aid, status, *a, **k: None)

    def put(**over):
        deals = {KEY: _deal(**over)}
        desk_state.atomic(deal_ledger.path(), json.dumps({"deals": deals}))
        return deals[KEY]
    return SimpleNamespace(put=put, get=lambda: deal_ledger.doc()["deals"][KEY], routed=routed, registry=registry)


def _pitches(deal, channel):
    return [a for a in (deal.get("actions") or {}).values() if a.get("kind") in cb.PITCH_KINDS
            and (("@" in str(a.get("to"))) == (channel == "email"))]


# -- who counts as a signed deal -------------------------------------------------------------------------------------------------------
def test_only_a_signed_deal_is_a_contract_deal():
    assert cb.contract_deal(_deal())
    assert not cb.contract_deal(_deal(stage="BUYER_HUNT", contract_executed=False))
    assert not cb.contract_deal(_deal(stage="FLOOR_CONFIRMED", contract_executed=False, accepted_at="2026-12-12T15:00:00+00:00"))
    assert not cb.contract_deal(_deal(no_assignment=True))
    assert not cb.contract_deal(_deal(stage="DEAD"))


# -- the sweep: uncapped, e-mail first, texts keyed as contract pitches ------------------------------------------------------------------
def test_a_signed_deal_stages_every_reachable_buyer_by_email_and_text(desk):
    desk.put()
    out = cb.sweep(MON)
    deal = desk.get()
    emails, texts = _pitches(deal, "email"), _pitches(deal, "sms")
    assert out["email_staged"] == len(emails) == 40                     # no 15 / 25 cap on a signed deal
    assert out["sms_staged"] == len(texts) == 10 == out["sms_routed"]
    assert all(a["id"].startswith(cb.KEY_PREFIX) for a in texts)
    assert all(a["lane"] <= cb.LANE for a in emails + texts)
    assert deal["contract_blast_at"] and deal["priority"] == 0
    assert "agent@brokerage-example.com" not in {a["to"] for a in emails}


def test_the_sweep_waits_for_monday_830_and_a_dry_run_writes_nothing(desk):
    desk.put()
    assert cb.sweep(SUN).get("waiting_until", "").startswith("2026-12-14T08:30")
    assert not _pitches(desk.get(), "email")
    counts = cb.report(SUN)[KEY]["would_add"]
    assert counts["email_staged"] == 40 and counts["sms_staged"] == 10
    assert not desk.get().get("actions") and not desk.routed


def test_a_buyer_hunt_deal_is_never_swept(desk):
    desk.put(stage="BUYER_HUNT", contract_executed=False)
    assert cb.sweep(MON)["contract_deals"] == 0 and not desk.get().get("actions")


def test_cold_capped_pitches_are_revived_once_and_passed_buyers_are_left_alone(desk):
    deal = _deal()
    held = deal_ledger.enqueue(deal, "metro_pitch", "buyer1@invest-example.com", "old", "metro_blast", lane=-1)
    held.update(status="skipped", last_skip="conversation:cold_cap")
    deal["buyers"]["buyer2@invest-example.com"] = {"contact": "buyer2@invest-example.com", "withdrawn": True, "passed": True}
    desk_state.atomic(deal_ledger.path(), json.dumps({"deals": {KEY: deal}}))
    out = cb.sweep(MON)
    after = desk.get()
    assert out["revived"] == 1 and after["actions"][held["id"]]["status"] == "pending"
    assert "buyer2@invest-example.com" not in {a["to"] for a in _pitches(after, "email")}
    cb.sweep(MON + timedelta(hours=1), force=True)
    assert desk.get()["actions"][held["id"]].get("revived_contract")          # revived once, not again


def test_a_text_goes_only_after_24_hours_of_email_silence(desk):
    desk.registry[:] = [_buyer(1, phone="+16145559001")]
    desk.put()
    cb.sweep(MON)
    deal = desk.get()
    assert len(_pitches(deal, "email")) == 1 and not _pitches(deal, "sms")
    mail = _pitches(deal, "email")[0]
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][KEY]["actions"][mail["id"]].update(status="sent", updated=MON.isoformat())
    cb.sweep(MON + timedelta(hours=2), force=True)
    assert not _pitches(desk.get(), "sms")
    cb.sweep(MON + timedelta(hours=25), force=True)
    assert len(_pitches(desk.get(), "sms")) == 1


# -- priority, caps and conversation kind ---------------------------------------------------------------------------------------------
def test_contract_pitches_sort_before_buyer_hunt_pitches_and_take_the_whole_cap():
    contract = _deal()
    hunt = _deal(id="other", stage="BUYER_HUNT", contract_executed=False)
    assert desk_dispatch._contract(contract) and not desk_dispatch._contract(hunt)
    assert desk_dispatch.hunting(contract)
    caps = {"pool1": 24}
    assert desk_dispatch._cold_cap("pool1", caps, MON, True) == 24
    assert desk_dispatch._cold_cap("pool1", caps, MON, False) == 24 - cb.REPLY_RESERVE
    assert desk_dispatch._cold_cap("pool1", caps, MON.replace(hour=21), False) == 24        # 4 PM ET: the reserve is released


def test_the_reply_reserve_keeps_two_slots_per_mailbox_until_4pm():
    boxes = [SimpleNamespace(id="a"), SimpleNamespace(id="b")]
    caps, used = {"a": 24, "b": 24}, {"a": 22, "b": 10}
    assert [x.id for x in cb.reserve_filter(boxes, used, caps, MON)] == ["b"]
    assert [x.id for x in cb.reserve_filter(boxes, used, caps, MON.replace(hour=21))] == ["a", "b"]


def test_a_contract_text_is_a_per_property_hunt_pitch_not_a_cold_touch():
    assert sms_gateway._convo_kind("contract-abc") == "buyer_hunt_pitch"
    assert sms_gateway._convo_kind("abc") == "auto"
    assert sms_gateway._convo_kind("contract-abc", reply_to="m1") == "reply"


def test_a_buyer_hunt_shortlist_holds_25_and_a_signed_one_is_uncapped(desk):
    assert bs.SHORTLIST_SIZE == 25
    pool = bs.pool({}, None, MON)
    assert len(bs.rank(_deal(stage="BUYER_HUNT", contract_executed=False), pool, MON)) == 25
    assert len(bs.rank(_deal(), pool, MON, size=None, hunt=True)) >= 40


# -- urgency copy ---------------------------------------------------------------------------------------------------------------------
def test_urgency_is_on_signed_deals_only_and_never_mentions_cancelling():
    line = cb.urgency_line(_deal(), MON)
    assert "Monday Dec 14 through Wednesday Dec 16" in line and "Wednesday Dec 30" in line
    assert "first buyer with a signed assignment and deposit takes it" in line
    assert not cb.FORBIDDEN.search(line) and "inspection" not in line.lower()
    assert "Dec 30" in cb.urgency_short(_deal(), MON)
    hunt = _deal(stage="BUYER_HUNT", contract_executed=False)
    assert cb.urgency_line(hunt, MON) == "" and cb.urgency_short(hunt, MON) == ""


def test_past_dates_are_dropped_and_the_window_starts_today():
    tue = datetime(2026, 12, 15, 14, tzinfo=UTC)
    assert "Tuesday Dec 15 through Wednesday Dec 16" in cb.urgency_line(_deal(), tue)
    after = datetime(2026, 12, 18, 14, tzinfo=UTC)
    line = cb.urgency_line(_deal(), after)
    assert "Walkthroughs" not in line and "Wednesday Dec 30" in line
    assert cb.urgency_line(_deal(), datetime(2026, 12, 31, 14, tzinfo=UTC)) == ""


def test_the_forbidden_words_refuse_cancel_and_inspection_wording():
    for bad in ("I may cancel the contract", "the inspection deadline is close", "before the inspection period ends", "we could back out"):
        assert cb.FORBIDDEN.search(bad)
        assert not cb.copy_ok(bad, _deal())


def test_the_contract_email_and_text_hide_the_street_and_carry_the_confirmed_gate(desk):
    deal = _deal()
    body, text = cb.email_body(deal, 103000, MON, footer=False), cb.sms_body(deal, MON)
    for copy in (body, text):
        assert "12 Example" not in copy and "43205" not in copy
        assert cb.copy_ok(copy, deal)
    assert '"Confirmed"' in body and "under contract" in body


def test_buyer_followups_carry_urgency_on_signed_deals_only():
    assert "Dec 30" in buyer_first.followup_body(_deal(), "Sam", 1, MON)
    assert "Dec 30" not in buyer_first.followup_body(_deal(stage="BUYER_HUNT", contract_executed=False), "Sam", 1, MON)


# -- the SMS worker: our own "under contract" mark does not close our signed deal ---------------------------------------------------------
def test_our_own_under_contract_mark_does_not_block_our_contract_texts(monkeypatch):
    signed, other = _deal(), _deal(id="d2", street="9 Sample Rd", stage="BUYER_HUNT", contract_executed=False)
    deals = {KEY: signed, "d2": other}
    rows = [{"deal_id": KEY, "kind": "pitch", "phone": "+16145550001", "status": "pending", "street": "12 Example Ave"},
            {"deal_id": "d2", "kind": "pitch", "phone": "+16145550002", "status": "pending", "street": "9 Sample Rd"}]
    monkeypatch.setattr(sms_transport.sourcing, "sms_queue_rows", lambda pending_only=False: rows)
    monkeypatch.setattr(sms_transport, "_thread_statuses", lambda: {"12 example ave": "under_contract", "9 sample rd": "under_contract"})
    monkeypatch.setattr(sms_transport, "copy_for", lambda row, now: (row, "Hi there, an as-is deal."))
    monkeypatch.setattr(sms_transport, "row_id", lambda row: row["phone"])
    from engine import buyer_targets, send_state_gate
    monkeypatch.setattr(buyer_targets, "active", lambda d, now: True)
    monkeypatch.setattr(send_state_gate, "blocked_reason", lambda *a, **k: "")
    out = sms_transport._desk_pitch_rows(MON, set(), set(), deals)
    assert [r[0]["deal_id"] for r in out] == [KEY]
