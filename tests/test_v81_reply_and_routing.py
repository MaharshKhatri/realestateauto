"""v8.1 (operator 2026-12-16): polite passes get no reply and never [SMS-STUCK] / [UNANSWERED]; a draft every gate refused is rewritten into a
clean short reply; the seller ladder never raises our number without a seller counter; one buyer price per contracted deal; one pitch per
(buyer identity, property); a buyer who passes on one deal is routed to the metro's contracted deal unless they passed on it. Invented
buyers, streets and numbers only."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from engine import (
    anthropic_dispo_brain as brain, buyer_shortlist as bs, contract_blast as cb, deal_ledger, deal_routing, desk_alerts, desk_dispatch,
    desk_state, listing_agents, offer_ladder, sms_negotiator as sn, sms_transport, text_rules, unanswered,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 16, 17, 0, tzinfo=UTC)
KEY = "deal-columbus-81"
OTHER = "deal-columbus-81b"


@pytest.mark.parametrize("text", ["No thank you", "No thank you.", "Not interested", "Pass", "pass", "I'll pass on this one, thanks",
                                  "Ill pass", "We will pass", "No thanks!", "Seller is not interested. Sorry!", "Not for me thanks",
                                  "I'm good, thanks", "Liked \"see the deal\"\nNo thank you"])
def test_polite_passes(text):
    assert text_rules.polite_pass(text)


@pytest.mark.parametrize("text", ["not interested in going lower", "Pass, what else do you have?", "Can you do 90?", "Not interested at 90k",
                                  "Is it still available", "No thank you, but send me others", "Not now maybe later", "Interested",
                                  "STOP", "Yes", "No, it sold last week and the buyer is closing soon"])
def test_not_polite_passes(text):
    assert not text_rules.polite_pass(text)


def test_a_polite_pass_is_never_stuck_or_unanswered(monkeypatch):
    sent = []
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: sent.append(a) or True)
    assert text_rules.sms_stuck({"id": "d", "street": "1 Example St"}, "No thank you", ["repeats an earlier outbound"], NOW) is False
    assert not sent
    inb = SimpleNamespace(text="Not interested, thanks", sender="agent@brokerage-example.com", sender_name="", subject="1 Example St")
    assert "passed" in unanswered.no_answer_due(inb, {"to": "agent@brokerage-example.com"})


def test_the_rewrite_pass_strips_repeats_and_repeated_numbers_then_offers_fresh_lines():
    history = [{"direction": "out", "body": "Would the seller take $85,000 cash as-is? I can close in 14 days."}]
    out = sn.rewrite_candidates(["I can close in 14 days. My number is still $85,000 cash."], history)
    assert out and all("$85,000" not in x and "close in 14 days" not in x for x in out)
    assert all(len(x) < 120 and "$" not in x for x in out)
    buyer = sn.rewrite_candidates([], history, buyer=True)
    assert buyer[0].startswith("Thanks. Which ZIP")
    # a fresh line this number already got is never offered again
    again = sn.rewrite_candidates([], [{"direction": "out", "body": sn.FRESH_SELLER[0]}])
    assert sn.FRESH_SELLER[0] not in again


def test_the_ladder_restates_our_number_until_the_seller_moves(monkeypatch):
    ladder = offer_ladder.OfferLadder(buyer_max=130000, ceiling=125000, rungs=(110000, 115000, 125000))
    monkeypatch.setattr(offer_ladder, "compute", lambda deal, rec=None, key="": ladder)
    deal = {"id": "x", "stage": "OFFER_SUBMITTED", "sms_counters": {"e1": 110000}, "facts": {}}
    assert offer_ladder.next_rung(deal) == 110000                      # no seller counter: never $115K on our own
    deal["rejected_offers"] = {"m2": 110000}
    assert offer_ladder.next_rung(deal) == 115000                      # they said no: the next rung
    deal2 = {"id": "y", "stage": "OFFER_SUBMITTED", "sms_counters": {"e1": 110000}, "facts": {"price_floor": "140000"}}
    assert offer_ladder.next_rung(deal2) == 115000                     # their own number above ours is a counter


def test_a_contracted_deal_keeps_one_buyer_price():
    deal = {"id": "x", "street": "12 Example Ave", "state": "OH", "stage": "UNDER_CONTRACT", "buyer_price": 98000,
            "sms_counters": {"a": 95000}, "underwriting": {"flip_max": 150000}}
    assert brain._target_price(deal, NOW) == 98000
    assert brain._target_price({**deal, "stage": "OFFER_SUBMITTED"}, NOW) != 98000   # before a contract the price still follows the offer


def test_one_pitch_per_buyer_identity_and_property_whatever_the_trigger():
    deal = {"id": KEY, "actions": {}, "buyers": {}}
    first = deal_ledger.enqueue(deal, "metro_pitch", "Josh.Buyer+deals@gmail.com", "hi", "metro_blast")
    second = deal_ledger.enqueue(deal, "pitch", "joshbuyer@gmail.com", "hi", "contract_blast")
    assert second is first and len(deal["actions"]) == 1
    deal["buyers"] = {"+16145550111": {"contact": "+16145550111", "company": "Example Restoration LLC"},
                      "+16145550112": {"contact": "+16145550112", "company": "Example Restoration, L.L.C."}}
    deal_ledger.enqueue(deal, "pitch", "+16145550111", "hi", "shortlist")
    assert deal_ledger.enqueue(deal, "pitch", "+16145550112", "hi", "contract_blast")["to"] == "+16145550111"
    assert len(deal["actions"]) == 2                                   # the e-mail pitch + one text pitch


def test_registry_rows_for_one_company_merge():
    rows = [{"id": "a", "name": "Example Home Buyers LLC", "email": "a@buyers-example.com"},
            {"id": "b", "name": "Example HomeBuyers, L.L.C.", "phone": "+16145550133", "suppressed": True},
            {"id": "c", "name": "Pat Person", "email": "pat@x-example.com"}]
    out = deal_routing.dedupe(rows)
    assert len(out) == 2 and out[0]["suppressed"] is True and out[0]["phones"] == ["6145550133"]


# -- cross-deal routing ---------------------------------------------------------------------------------------------------------------
def _deal(key, **over):
    deal = {"id": key, "street": "12 Example Ave", "city": "Columbus", "state": "OH", "zip": "43205", "market": "Columbus, OH",
            "stage": "UNDER_CONTRACT", "contract_executed": True, "facts": {"price_floor": "95000"}, "underwriting": {"flip_max": 140000},
            "beds": 3, "ask": 127000, "buyer_price": 103000, "property_type": "single family", "rehab": "medium rehab", "buyers": {},
            "agent_email": "agent@brokerage-example.com", "agent_phone": "+16145550199"}
    deal.update(over)
    return deal


@pytest.fixture
def desk(tmp_path, monkeypatch):
    for name, value in {"DESK_STATE_DIR": tmp_path, "SMS_STATE_DIR": tmp_path, "METRO_BLAST_ENABLED": "on",
                        "SMS_TRANSPORT_MODE": "copy_paste_queue"}.items():
        monkeypatch.setenv(name, str(value))
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: True)
    monkeypatch.setattr(bs, "_registry", lambda: [])
    monkeypatch.setattr(bs, "_pof_ids", lambda: set())
    monkeypatch.setattr(bs, "_text_dead", lambda phone: False)
    monkeypatch.setattr(listing_agents, "is_listing_agent", lambda contact: False)
    monkeypatch.setattr(cb, "_matched", lambda *a, **k: [])
    monkeypatch.setattr(cb, "started", lambda now: True)
    monkeypatch.setattr(cb, "ENABLED", True)
    monkeypatch.setattr(sms_transport, "enqueue_action", lambda deal, a, now: True)
    monkeypatch.setattr(sms_transport, "queued", lambda aid: False)
    monkeypatch.setattr(desk_dispatch, "finish", lambda *a, **k: None)
    deals = {KEY: _deal(KEY), OTHER: _deal(OTHER, street="40 Sample Rd", stage="FLOOR_CONFIRMED", contract_executed=False)}
    desk_state.atomic(deal_ledger.path(), json.dumps({"deals": deals}))
    return SimpleNamespace(get=lambda k=KEY: deal_ledger.doc()["deals"][k])


BUYER = {"name": "Sample Capital LLC", "email": "deals@sample-capital-example.com", "email_verdict": "SAFE_TO_EMAIL", "market": "Columbus, OH",
         "zips": ["43205"], "max_price": 180000, "box": "single family rehab"}


def test_a_pass_on_another_deal_routes_the_metros_contracted_deal(desk):
    staged = deal_routing.cross_pitch(BUYER["email"], BUYER, "Columbus", NOW, exclude=OTHER, reason="buyer_pass")
    assert staged == [KEY]
    pitches = [a for a in desk.get()["actions"].values() if a["to"] == BUYER["email"]]
    assert len(pitches) == 1 and "12 Example" not in pitches[0]["body"]          # no street before "Confirmed"
    assert deal_routing.cross_pitch(BUYER["email"], BUYER, "Columbus", NOW, exclude=OTHER) == []   # never twice


def test_a_buyer_who_passed_on_the_contracted_deal_is_never_routed_to_it(desk):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][KEY]["buyers"][BUYER["email"]] = {"contact": BUYER["email"], "passed": True, "pass_reason": "passed_this_deal"}
    assert deal_routing.cross_pitch(BUYER["email"], BUYER, "Columbus", NOW, exclude=OTHER) == []
    assert deal_routing.on_buyer_reply(BUYER["email"], BUYER, "We're buying in Columbus, send everything", desk.get(OTHER), NOW) == []


def test_an_active_buyer_reply_routes_the_contracted_deal(desk):
    assert deal_routing.on_buyer_reply(BUYER["email"], BUYER, "We're buying in Columbus right now, send everything", desk.get(OTHER), NOW) == [KEY]
    assert deal_routing.on_buyer_reply("x@sample-example.com", {}, "Thanks for the info", desk.get(OTHER), NOW) == []


def test_a_buyer_text_pass_marks_only_the_deal_last_pitched(desk, monkeypatch):
    phone = "+16145550144"
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][OTHER]["buyers"][phone] = {"contact": phone, "pitched_at": "2026-12-16T15:00:00+00:00"}
        doc["deals"][KEY]["buyers"][phone] = {"contact": phone, "pitched_at": "2026-12-15T15:00:00+00:00"}
    routed = []
    monkeypatch.setattr(deal_routing, "cross_pitch", lambda *a, **k: routed.append(k.get("exclude")) or [])
    msg = SimpleNamespace(received_at=NOW, from_phone=phone, text="No thank you", event_id="ev1")
    assert sn.record_polite_pass(msg, {}, [], [], [], True, SimpleNamespace()) == OTHER
    assert desk.get(OTHER)["buyers"][phone]["pass_reason"] == "passed_this_deal"
    assert not desk.get(KEY)["buyers"][phone].get("passed")
    assert routed == [OTHER]


def test_a_seller_polite_pass_closes_the_deal_with_no_reply(desk):
    suppressed = []
    gw = SimpleNamespace(ledger=SimpleNamespace(suppress=lambda phone, **k: suppressed.append((phone, k["reason"]))), clock=lambda: NOW)
    msg = SimpleNamespace(received_at=NOW, from_phone="+16145550199", text="Not interested", event_id="ev2")
    assert sn.record_polite_pass(msg, None, [], [desk.get(OTHER)], [], False, gw) == OTHER
    deal = desk.get(OTHER)
    assert deal["stage"] == "DEAD" and deal["dead_reason"] == "passed_this_deal"
    assert suppressed == [("+16145550199", "not_interested")]
    msg2 = SimpleNamespace(received_at=NOW, from_phone="+16145550199", text="No thank you", event_id="ev3")
    sn.record_polite_pass(msg2, None, [], [desk.get(KEY)], [], False, gw)
    assert desk.get(KEY)["stage"] == "UNDER_CONTRACT" and len(suppressed) == 1   # a signed deal is never closed by a pass
