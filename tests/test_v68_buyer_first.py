"""v6.8 buyer-first disposition: the buyer blast starts when a seller deal is READY (floor within reach, our offer in writing, "make an
offer"), not only after a contract; READY deals drain as hunts; skipped pitches say why; a verifier outage never silently blocks a buyer
verified before; buyers follow up twice; a coverage alarm fires at 24 h with automatic sourcing; buyer replies asking for media / the
address are answered. Invented buyers, streets and numbers only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import (
    anthropic_dispo_brain as brain, buyer_first, buyer_shortlist as bs, conversation, deal_ledger, desk_alerts, desk_dispatch,
    desk_state, listing_agents, priority_directives,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 8, 15, tzinfo=UTC)
KEY = "deal-columbus-1"


def _deal(**over):
    deal = {"id": KEY, "street": "12 Example Ave", "city": "Columbus", "state": "OH", "zip": "43205", "market": "Columbus, OH",
            "stage": "CONDITION_KNOWN", "facts": {"price_floor": "120000"}, "underwriting": {"flip_max": 200000}, "beds": 3,
            "ask": 150000, "buyer_price": 135000, "property_type": "single family", "rehab": "medium rehab", "buyers": {},
            "agent_email": "agent@brokerage-example.com", "agent_name": "Pat Agent", "agent_phone": "+16145550199"}
    deal.update(over)
    return deal


def _buyer(n, **over):
    row = {"name": f"Buyer {n} LLC", "email": f"buyer{n}@invest-example.com", "email_verdict": "SAFE_TO_EMAIL", "market": "Columbus, OH",
           "state": "OH", "zips": ["43205"], "price_min": 100000, "max_price": 180000, "box": "single family rehab",
           "last_purchase": (NOW - timedelta(days=30)).date().isoformat()}
    row.update(over)
    return row


@pytest.fixture
def desk(tmp_path, monkeypatch):
    for name, value in {"DESK_STATE_DIR": tmp_path, "SMS_STATE_DIR": tmp_path, "METRO_BLAST_ENABLED": "on",
                        "SMS_TRANSPORT_MODE": "copy_paste_queue"}.items():
        monkeypatch.setenv(name, str(value))
    alerts: list[tuple[str, str, str]] = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: alerts.append((kind, entity, body)) or True)
    registry = [_buyer(i) for i in range(1, 13)]
    monkeypatch.setattr(bs, "_registry", lambda: registry)
    monkeypatch.setattr(bs, "_pof_ids", lambda: set())
    monkeypatch.setattr(bs, "sms_permitted", lambda phone: False)
    monkeypatch.setattr(bs, "_suppressed", lambda buyer, now: False)
    monkeypatch.setattr(bs, "_send_text", lambda gw, deal, phone, body, key, now: "sent")
    monkeypatch.setattr(listing_agents, "contacts", lambda fresh=False: frozenset())
    blitz: list[tuple] = []
    monkeypatch.setattr(priority_directives, "upsert", lambda *a, **k: blitz.append(a) or {})

    class Desk:
        pass
    d = Desk()
    d.alerts, d.registry, d.blitz = alerts, registry, blitz

    def put(**over):
        deals = {KEY: _deal(**over)}
        desk_state.atomic(deal_ledger.path(), json.dumps({"deals": deals}))
        return deals[KEY]

    def get():
        return deal_ledger.doc()["deals"][KEY]

    def edit(fn):
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            fn(doc["deals"][KEY])
    d.put, d.get, d.edit = put, get, edit
    return d


# -- READY -------------------------------------------------------------------------------------------------------------------------------
def test_ready_when_the_seller_floor_is_within_reach_of_our_ceiling(desk):
    assert buyer_first.ready_reason(desk.put()) == "seller_floor_within_reach"
    assert buyer_first.ready_reason(desk.put(facts={"price_floor": "209000"})) == "seller_floor_within_reach"   # within $10K over
    assert buyer_first.ready_reason(desk.put(facts={"price_floor": "215000"})) == ""                            # out of reach


def test_ready_on_a_written_offer_or_make_an_offer_but_not_on_a_bare_inquiry(desk):
    assert buyer_first.ready_reason(desk.put(facts={}, last_cash_offer=110000)) == "offer_in_writing"
    assert buyer_first.ready_reason(desk.put(facts={}, make_an_offer=True)) == "make_an_offer"
    assert buyer_first.ready_reason(desk.put(facts={}, stage="INQUIRY")) == ""
    assert buyer_first.ready_reason(desk.put(facts={}, stage="INQUIRY", last_cash_offer=110000)) == ""


def test_never_ready_where_buyers_may_not_be_marketed_or_the_seller_said_no_wholesalers(desk):
    assert buyer_first.ready_reason(desk.put(state="PA", zip="19104", city="Philadelphia")) == ""
    assert buyer_first.ready_reason(desk.put(no_wholesalers=True)) == ""
    assert buyer_first.ready_reason(desk.put(stage="DEAD")) == ""
    assert buyer_first.ready_reason(desk.put(stage="UNDER_CONTRACT")) == "under_contract"


def test_a_ready_deal_blasts_its_shortlist_in_the_same_tick_without_any_acceptance(desk):
    desk.put()
    counts = bs.tick(NOW)
    deal = desk.get()
    assert deal["buyer_ready_at"] == NOW.isoformat() and deal["buyer_ready_reason"] == "seller_floor_within_reach"
    assert counts["shortlist_blasts"] == 1 and deal.get("shortlist_blast_at")
    staged = [a for a in deal["actions"].values() if a["kind"] == "metro_pitch" and a["status"] == "pending"]
    assert len(staged) >= 5 and all(a["lane"] < 0 for a in staged)
    for a in staged:                                                 # no street, ZIP or exact price before "Confirmed"
        assert "12 Example" not in a["body"] and "43205" not in a["body"] and "$135,000" not in a["body"]
    assert all(b.get("email_verdict") == "SAFE_TO_EMAIL" for b in deal["buyers"].values())


def test_the_ready_blast_never_fires_twice_and_the_old_path_still_needs_a_floor(desk):
    desk.put()
    bs.tick(NOW)
    first = desk.get()["shortlist_blast_at"]
    bs.tick(NOW + timedelta(minutes=5))
    assert desk.get()["shortlist_blast_at"] == first
    deal = _deal(facts={}, last_cash_offer=110000)
    assert brain.metro_blast_block(deal, NOW, accepted=True) == "stage_before_floor_confirmed"
    assert brain.metro_blast_block(deal, NOW, accepted=True, ready=True) == ""
    assert brain.metro_blast_block(_deal(facts={"price_floor": "250000"}), NOW, accepted=True, ready=True) == "seller_floor_above_ceiling"


def test_a_ready_deal_is_a_hunt_for_the_dispatcher(desk):
    assert desk_dispatch.hunting(desk.put())
    assert not desk_dispatch.hunting(desk.put(stage="INQUIRY", facts={}))


# -- follow-ups ----------------------------------------------------------------------------------------------------------------------------
def _sent_pitch(desk, who, at, **buyer):
    def fn(d):
        a = deal_ledger.enqueue(d, "metro_pitch", who, "Hi there,\n\nAs-is lead in Columbus.", "shortlist:x", lane=-1, subject="Cash investor lead")
        a.update(status="sent", updated=at.isoformat())
        d.setdefault("buyers", {})[who] = {"contact": who, "email": who, "name": "Sam Example", **buyer}
    desk.edit(fn)


def test_two_price_free_follow_ups_to_buyers_who_never_answered(desk):
    desk.put(buyer_ready_at=NOW.isoformat())
    _sent_pitch(desk, "buyer1@invest-example.com", NOW - timedelta(hours=49))
    _sent_pitch(desk, "buyer2@invest-example.com", NOW - timedelta(hours=49), replied_at=NOW.isoformat())
    assert buyer_first.followups(NOW) == 1
    pending = [a for a in desk.get()["actions"].values() if a["status"] == "pending"]
    assert len(pending) == 1 and pending[0]["to"] == "buyer1@invest-example.com"
    body = pending[0]["body"]
    assert body.startswith("Hi Sam,") and "Confirmed" in body and "$" not in body and "12 Example" not in body
    assert buyer_first.followups(NOW) == 0                           # one pending at a time
    desk.edit(lambda d: [a.update(status="sent") for a in d["actions"].values()])
    assert buyer_first.followups(NOW + timedelta(days=2)) == 0        # second waits for day 5
    assert buyer_first.followups(NOW + timedelta(days=4)) == 1
    desk.edit(lambda d: [a.update(status="sent") for a in d["actions"].values()])
    assert buyer_first.followups(NOW + timedelta(days=9)) == 0        # never a third


# -- the coverage alarm --------------------------------------------------------------------------------------------------------------------
def test_coverage_alarm_at_24h_starts_sourcing_and_a_blitz_once(desk):
    desk.put(buyer_ready_at=(NOW - timedelta(hours=25)).isoformat(), buyer_ready_reason="seller_floor_within_reach")
    bs.refresh(KEY, NOW - timedelta(hours=25))
    desk.edit(lambda d: [a.update(last_skip="recipient_not_verified:UNVERIFIED_FAIL_CLOSED")
                         for a in (deal_ledger.enqueue(d, "metro_pitch", f"buyer{i}@invest-example.com", "x", "s") for i in (1, 2))])
    assert buyer_first.coverage_alarm(NOW) == 1
    kind, entity, body = desk.alerts[-1]
    assert kind == "BUYER-COVERAGE" and "recipient_not_verified" in body and "0 real cash buyer" in body
    assert desk.get()["metro_discovery_due"] == NOW.isoformat()
    assert desk.blitz and desk.blitz[0][0] == "43205"
    assert buyer_first.coverage_alarm(NOW + timedelta(hours=1)) == 0


def test_no_alarm_when_five_real_buyers_were_reached(desk):
    desk.put(buyer_ready_at=(NOW - timedelta(hours=25)).isoformat())
    bs.refresh(KEY, NOW - timedelta(hours=25))
    for i in range(1, 6):
        _sent_pitch(desk, f"buyer{i}@invest-example.com", NOW - timedelta(hours=20))
    assert buyer_first.coverage_alarm(NOW) == 0


def test_listing_agents_and_untagged_brokerages_are_not_real_buyers(desk, monkeypatch):
    assert buyer_first.real_buyer(_buyer(1))
    assert not buyer_first.real_buyer(_buyer(1, email="pat@kw-realty-example.com", name="Pat Realty Group", last_purchase=None,
                                             box=None))
    monkeypatch.setattr(listing_agents, "contacts", lambda fresh=False: frozenset({"buyer1@invest-example.com"}))
    assert not buyer_first.real_buyer(_buyer(1))


# -- confirmations and the inspection clock ------------------------------------------------------------------------------------------------
def test_a_confirmed_buyer_alerts_the_operator_once(desk):
    desk.put(buyers={"buyer1@invest-example.com": {"email": "buyer1@invest-example.com", "anti_circumvention_confirmed": True}})
    assert buyer_first.confirmed_alerts(NOW) == 1 and desk.alerts[-1][0] == "BUYER-CONFIRMED"
    assert buyer_first.confirmed_alerts(NOW) == 0


def test_accepted_deal_without_an_escrow_gets_the_exact_clock_command_once_a_day(desk, monkeypatch):
    from engine import buyer_targets
    monkeypatch.setattr(buyer_targets, "_inspection_days_left", lambda now: {})
    desk.put(accepted_at=(NOW - timedelta(days=3)).isoformat())
    assert buyer_first.inspection_clock(NOW) == 1
    kind, _entity, body = desk.alerts[-1]
    assert kind == "INSPECTION-CLOCK" and "python -m engine.emd_tracker --open deal-columbus-1 --amount 1000" in body
    assert buyer_first.inspection_clock(NOW + timedelta(hours=2)) == 0
    monkeypatch.setattr(buyer_targets, "_inspection_days_left", lambda now: {KEY: 6})
    assert buyer_first.inspection_clock(NOW + timedelta(days=1)) == 0


# -- the dispatcher ---------------------------------------------------------------------------------------------------------------------
def _gate(monkeypatch, verdict):
    from engine import cold_guard
    na = desk_dispatch._na()
    monkeypatch.setattr(na, "suppression_reason", lambda dest, now: "")
    monkeypatch.setattr(na, "is_suppressed", lambda state, dest: False)
    monkeypatch.setattr(na, "recipient_verdict", lambda item: verdict)
    monkeypatch.setattr(cold_guard, "risky_address", lambda dest: "")
    monkeypatch.setattr(cold_guard, "dead_domain", lambda dest: "")
    monkeypatch.setattr(desk_dispatch, "stored_safe", lambda dest: False)
    return na


def test_a_verifier_outage_does_not_block_a_buyer_verified_before(monkeypatch):
    na = _gate(monkeypatch, "UNVERIFIED_FAIL_CLOSED")
    assert desk_dispatch.cold_send_block("b@x-example.com", {}, NOW, hunt=True, stored_verdict="SAFE_TO_EMAIL") == ""
    assert desk_dispatch.cold_send_block("b@x-example.com", {}, NOW, hunt=True).startswith("recipient_not_verified")
    monkeypatch.setattr(na, "recipient_verdict", lambda item: "INVALID")
    assert desk_dispatch.cold_send_block("b@x-example.com", {}, NOW, hunt=True, stored_verdict="SAFE_TO_EMAIL").startswith(
        "recipient_not_verified")


def test_a_skipped_pitch_records_its_reason_once(desk):
    desk.put()
    desk.edit(lambda d: deal_ledger.enqueue(d, "metro_pitch", "buyer1@invest-example.com", "x", "s"))
    aid = next(iter(desk.get()["actions"]))
    desk_dispatch.note_skip(KEY, aid, "buy_box_mismatch", NOW)
    desk_dispatch.note_skip(KEY, aid, "buy_box_mismatch", NOW + timedelta(minutes=5))
    a = desk.get()["actions"][aid]
    assert a["last_skip"] == "buy_box_mismatch" and a["last_skip_at"] == NOW.isoformat()


# -- conversation rules for buyer pitches --------------------------------------------------------------------------------------------------
def test_a_buyer_who_replied_before_still_hears_about_a_new_deal(tmp_path, monkeypatch):
    monkeypatch.setattr(conversation, "ENABLED", True)
    monkeypatch.setenv("WHOLESALE_CONVERSATIONS_DB", str(tmp_path / "c.db"))
    who = "buyer1@invest-example.com"
    conversation.record(who, channel="email", direction="out", kind="buyer_pitch", text="Deal one.", street="1 First St",
                        message_id="m1", ts=NOW - timedelta(days=3))
    conversation.record(who, channel="email", direction="in", kind="reply", text="Not for me thanks.", street="1 First St",
                        message_id="m2", ts=NOW - timedelta(days=3, hours=-1), automated=False)
    conversation.record(who, channel="email", direction="out", kind="reply", text="Understood.", street="1 First St",
                        message_id="m3", ts=NOW - timedelta(days=2), automated=False)
    assert conversation.may_send(who, "email", "buyer_pitch", "Hi Sam,\n\nA second deal.", "9 Second Ave", NOW)
    assert not conversation.may_send(who, "email", "followup", "Hi Sam,\n\nStill looking?", "9 Second Ave", NOW)


def test_two_buyer_pitches_a_day_then_none(tmp_path, monkeypatch):
    monkeypatch.setattr(conversation, "ENABLED", True)
    monkeypatch.setenv("WHOLESALE_CONVERSATIONS_DB", str(tmp_path / "c.db"))
    who = "buyer2@invest-example.com"
    conversation.record(who, channel="email", direction="out", kind="buyer_pitch", text="Deal one.", street="1 First St",
                        message_id="a1", ts=NOW - timedelta(hours=2))
    assert conversation.may_send(who, "email", "buyer_pitch", "Deal two.", "9 Second Ave", NOW)
    conversation.record(who, channel="email", direction="out", kind="buyer_pitch", text="Deal two.", street="9 Second Ave",
                        message_id="a2", ts=NOW - timedelta(hours=1))
    assert conversation.refused(conversation.may_send(who, "email", "buyer_pitch", "Deal three.", "3 Third Rd", NOW)).endswith("daily_cap")


# -- buyer replies -------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ["Can you send me the media and the property address?", "Interested, send it over",
                                  "What's the address?", "Send me more info", "do you have a video"])
def test_buyer_asks_for_media_or_the_address_are_answered(text):
    assert brain.ASK_PHOTOS.search(text) and not brain.NOT_INTERESTED.search(text)


@pytest.mark.parametrize("text", ["Not interested in this one", "I'll pass, thanks", "no longer interested"])
def test_a_buyer_pass_is_not_read_as_a_media_ask(text):
    assert brain.NOT_INTERESTED.search(text)
