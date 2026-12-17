"""v8.1.1 (2026-12-17 overnight): the Dec 16 buyer-text failures and the 54 Telnyx 40021 refusals.

1. A buyer who texts "Confirmed" to our note that asked for it stays on that deal: the address goes, later questions are answered about
   that deal (never "Which deal were you confirming?" / "no deal matched").
2. Buyer texts carry our real target price: no spread from the ask, no "under contract" on an unsigned deal, never "I don't know what
   I'm asking".
3. "Transfer me to a human" / "are you AI" / "train your AI" halts every automated text to that number and sends one [CEO-ACTION].
4. Every text is screened before Telnyx: toll-free / invalid digits and non-mobile line types never reach it (operator texts included)
   and the number is marked e-mail-only.
5. Hunt pitches whose buyer thread sits in the held primary go from a pool mailbox; the digest status line is the fleet's.
Every phone, street and name here is invented.
"""
from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from engine import carrier_lookup, deal_ledger as dl, desk_alerts, desk_dispatch, desk_state, number_screen, sms_handoff
from engine import sms_negotiator as negotiator, sms_transport as transport
from engine.sms_gateway import SMSContact, SMSHumanHandoff, SMSNonMobile
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import BUYER, NOW, B, live, seller_deal  # noqa: F401 - fixture
from test_v56_metro_dispatch import desk  # noqa: F401 - fixture

ET = ZoneInfo("America/New_York")
OPENER = "Hi, Maharsh here. I have 2 Detroit single-family fixers coming up. Reply Confirmed and I'll text the addresses."


@pytest.fixture
def mobile(monkeypatch):
    """Every invented number reads as mobile unless a test says otherwise."""
    kinds: dict[str, str] = {}
    calls: list[str] = []

    def fetch(number):
        calls.append(number)
        kind = kinds.get(number[-10:], "mobile")
        if kind == "error":
            raise OSError("lookup down")
        return kind, "Example Carrier"

    monkeypatch.setattr(carrier_lookup, "FETCH", fetch)
    monkeypatch.setenv("SMS_CARRIER_LOOKUP", "on")
    return type("Lines", (), {"kinds": kinds, "calls": calls})


@pytest.fixture
def opened(live, mobile, monkeypatch):
    """A Detroit deal pitched to a buyer by an operator text that asks for "Confirmed" (the Dec 16 shape)."""
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")
    monkeypatch.setattr(negotiator.brain, "registry", lambda: [])
    monkeypatch.setattr(negotiator.ac, "api_key", lambda: "")      # vetted options only: the test reads what the desk decided
    key = seller_deal()
    with desk_state.edit(dl.path(), {"deals": {}}) as doc:
        d = doc["deals"][key]
        d.update(stage="BUYER_MATCHED", buyer_price=50_000, arv=100_000, rehab=30_000)
        d.setdefault("buyers", {})[BUYER] = {"contact": BUYER, "qualified": True}
    transport.bind(BUYER, key, "buyer", BUYER)
    live.gateway.ledger.upsert_contact(SMSContact(BUYER, "America/New_York", True, "documented-verbal"))
    live.now[0] = NOW + timedelta(hours=1)
    status, _ = transport.send_operator_text(live.gateway, BUYER, OPENER, "op-test-opener", live.now[0], ET)
    assert status not in {"duplicate", "no_consent"} and not status.startswith(("email_only", "held")), status
    assert live.sent and live.sent[-1]["text"].startswith("Hi, Maharsh here")
    return type("Opened", (), {"key": key, "live": live})


def test_confirmed_after_our_note_unlocks_that_deal_not_which_deal(opened):
    live = opened.live
    live.inbound("Confirmed", who=BUYER, number=live.sent[-1]["from"] if "from" in live.sent[-1] else B, step=120)
    reply = live.sent[-1]["text"]
    assert "Which deal" not in reply
    assert "208 W Woodland St" in reply
    assert dl.doc()["deals"][opened.key]["buyers"][BUYER].get("anti_circumvention_confirmed")


def test_a_price_question_after_confirmed_stays_on_the_deal_with_our_real_price(opened):
    live = opened.live
    number = B
    live.inbound("Confirmed", who=BUYER, number=number, step=120)
    count = len(live.sent)
    live.inbound("Is it asking more than 60k?", who=BUYER, number=number, step=300)
    assert len(live.sent) == count + 1
    reply = live.sent[-1]["text"]
    assert "$50k-$55k" in reply
    assert "don't know" not in reply.lower() and "under contract" not in reply.lower()


def test_human_handoff_halts_every_automated_text_and_alerts_once(opened, monkeypatch):
    live = opened.live
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **_k: alerts.append((kind, entity, body)) or True)
    count = len(live.sent)
    live.inbound("Confirmed + Transfer me to a human", who=BUYER, number=B, step=120)
    assert len(live.sent) == count
    assert sms_handoff.halted(BUYER)
    assert [a[0] for a in alerts] == ["HUMAN-HANDOFF"] and desk_alerts.IMMEDIATE["HUMAN-HANDOFF"] == "CEO-ACTION"
    live.inbound("Train your AI better bro", who=BUYER, number=B, step=120)
    live.inbound("What's the price?", who=BUYER, number=B, step=120)
    handoffs = [a for a in alerts if a[0] == "HUMAN-HANDOFF"]
    assert len(live.sent) == count and len(handoffs) == 1             # later texts still reach the operator as [SMS-REPLY]
    with pytest.raises(SMSHumanHandoff):
        live.gateway.send_sms(contact=live.gateway.ledger.get_contact(BUYER), body="New deal for you", from_number=B,
                              idempotency_key="pitch-x", now=live.now[0], timezone_name="America/New_York",
                              queue_if_unavailable=False, program=True)
    sms_handoff.release(BUYER)
    assert not sms_handoff.halted(BUYER)


@pytest.mark.parametrize("text", ["Transfer me to a human", "can I talk to a real person", "are you AI?", "Is this a bot",
                                  "Train your AI better bro", "r u a robot", "connect me with a live person please",
                                  "your ai is broken"])
def test_handoff_trigger_reads_the_live_phrasings(text):
    assert sms_handoff.trigger(text)


@pytest.mark.parametrize("text", ["Are you a real estate investor?", "Confirmed", "Is it still available?", "Send the address",
                                  "I'm a real buyer with cash", "What's the human cost of the rehab lol"])
def test_handoff_trigger_ignores_ordinary_buyer_texts(text):
    assert not sms_handoff.trigger(text)


def test_teaser_spread_is_after_rehab_from_our_price_never_from_the_ask(monkeypatch):
    monkeypatch.setattr(negotiator, "MLS_ANTI_CIRC_V78", True)          # the live teaser path (Dec 16: "$50,000 spread")
    deal = {"city": "Detroit", "stage": "BUYER_MATCHED", "buyer_price": 50_000, "arv": 100_000, "rehab": 30_000, "ask": 60_000}
    teaser = negotiator._teaser(deal)
    assert "$20,000 spread after rehab" in teaser and "$50,000" not in teaser
    no_price = {"city": "Detroit", "stage": "BUYER_MATCHED", "arv": 100_000, "ask": 40_000}
    assert "spread" not in negotiator._teaser(no_price)


def test_honest_price_gate_refuses_a_fake_contract_and_a_shrug():
    unsigned = {"stage": "BUYER_MATCHED", "buyer_price": 50_000}
    signed = {"stage": "UNDER_CONTRACT", "buyer_price": 50_000}
    assert negotiator.honest_buyer_problem("It's under contract at a great number.", unsigned)
    assert not negotiator.honest_buyer_problem("It's under contract at a great number.", signed)
    assert not negotiator.honest_buyer_problem("It's not under contract yet; still negotiating.", unsigned)
    assert negotiator.honest_buyer_problem("Honestly I don't know what I'm asking yet.", unsigned)
    assert negotiator.honest_buyer_problem("Nice ~$40k spread here.", {"stage": "BUYER_MATCHED"})
    line = negotiator.buyer_price_context(unsigned)["line"]
    assert line.startswith("Still negotiating with the seller") and "$50k-$55k" in line


def test_operator_texts_to_a_voip_line_never_reach_telnyx_and_go_email_only(live, mobile, monkeypatch):
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")
    voip = "+12485550147"
    mobile.kinds[voip[-10:]] = "voip"
    key = seller_deal()
    with desk_state.edit(dl.path(), {"deals": {}}) as doc:
        doc["deals"][key].setdefault("buyers", {})[voip] = {"contact": voip, "qualified": True}
    before = len(live.sent)
    status, number = transport.send_operator_text(live.gateway, voip, "Two Detroit fixers, want them?", "op-voip", live.now[0], ET)
    assert status == "email_only:non_mobile:voip" and number == ""
    assert len(live.sent) == before
    assert dl.doc()["deals"][key]["buyers"][voip]["sms_email_only"] == "non_mobile:voip"
    assert live.gateway.ledger.is_suppressed(voip)


def test_toll_free_and_invalid_digits_are_refused_without_a_paid_lookup(live, mobile, monkeypatch):
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")
    before = len(live.sent)
    for phone, why in (("+18005550100", "toll_free"), ("+13131550100", "invalid_number"), ("+1555010", "invalid_length")):
        status, _ = transport.send_operator_text(live.gateway, phone, "Deal for you", f"op-{why}", live.now[0], ET)
        assert status == f"email_only:{why}", (phone, status)
    assert len(live.sent) == before and mobile.calls == []


def test_an_unknown_line_type_holds_an_operator_text_but_a_mobile_goes(live, mobile, monkeypatch):
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")
    down = "+12485550148"
    mobile.kinds[down[-10:]] = "error"
    status, _ = transport.send_operator_text(live.gateway, down, "Deal for you", "op-down", live.now[0], ET)
    assert status == "held:line_type_unknown" and not live.gateway.ledger.is_suppressed(down)
    ok = "+12485550149"
    status, number = transport.send_operator_text(live.gateway, ok, "Deal for you", "op-ok", live.now[0], ET)
    assert status not in {"held:line_type_unknown"} and not status.startswith("email_only") and number


def test_the_gateway_itself_refuses_a_cached_non_mobile_line_for_any_key(live, mobile):
    voip = "+12485550150"
    carrier_lookup.record(voip, "voip", now=live.now[0], state_dir=live.gateway.config.state_dir)
    live.gateway.ledger.upsert_contact(SMSContact(voip, "America/New_York", True, "documented-verbal"))
    with pytest.raises(SMSNonMobile):
        live.gateway.send_sms(contact=live.gateway.ledger.get_contact(voip), body="Deal for you", from_number=B,
                              idempotency_key="anything-1", now=live.now[0], timezone_name="America/New_York",
                              queue_if_unavailable=False, program=True)


def test_number_screen_structure_rules():
    assert number_screen.structural_problem("+18885550100") == "toll_free"
    assert number_screen.structural_problem("+19005550100") == "premium_900"
    assert number_screen.structural_problem("+14115550100") == "invalid_number"
    assert number_screen.structural_problem("+13135550189") == ""
    assert not number_screen.permanent("line_type_unknown") and number_screen.permanent("non_mobile:voip")


def test_a_hunt_pitch_whose_thread_sits_in_the_held_primary_goes_from_a_pool_mailbox(desk, monkeypatch):
    monkeypatch.setattr(desk.na, "daily_cap_block", lambda *_a, **_k: None)     # no live mailbox caps in the test environment
    desk.stage("good@buyers.test")
    with desk_state.edit(dl.path(), {"deals": {}}) as doc:
        d = doc["deals"][desk.key]
        d.update(stage="UNDER_CONTRACT", status="BUYER_HUNT")
        for a in d["actions"].values():
            a["thread"] = {"mailbox": "primary"}
    pool1 = desk.na.Account("pool1", "pool1@example.com", "pw", True)
    st = {"sends": [], "accounts": {}}
    out = desk_dispatch.dispatch(NOW, [desk.acct, pool1], st, {"primary": 0, "pool1": 0}, {"primary": 28, "pool1": 24},
                                 metro_only=True)
    assert out and out["account"] == "pool1" and desk.sent == ["good@buyers.test"]


def test_digest_status_is_the_fleets_not_the_primarys_hold():
    from scripts import national_autopilot as na
    n = {"paused": "held by the operator", "mailboxes": {
        "primary": {"id": "primary", "paused": "held by the operator"},
        **{f"pool{i}": {"id": f"pool{i}", "paused": None} for i in range(1, 11)}}}
    line = na.fleet_status(n)
    assert line.startswith("running: 10 of 11 mailboxes sending") and "primary held by the operator" in line
    assert na.fleet_status({"paused": "x", "mailboxes": {"primary": {"id": "primary", "paused": "x"}}}) == "PAUSED: x"


def test_confirmed_with_a_pitch_action_on_record_unlocks_the_deal(opened):
    """2026-12-17 12:17 PM ET: `_anchor_deals` read pitch actions with a name only sms_transport defines (DESK_PITCH_KINDS), so a
    "Confirmed" from a buyer with a pitch action on record raised NameError and got nothing back."""
    with desk_state.edit(dl.path(), {"deals": {}}) as doc:
        doc["deals"][opened.key].setdefault("actions", {})["a-pitch-1"] = {
            "kind": "pitch", "to": BUYER, "channel": "sms", "status": "sent", "sent_at": opened.live.now[0].isoformat()}
    live = opened.live
    count = len(live.sent)
    live.inbound("Confirmed", who=BUYER, number=live.sent[-1].get("from", B), step=120)
    assert len(live.sent) == count + 1
    reply = live.sent[-1]["text"]
    assert "Which deal" not in reply
    assert "208 W Woodland St" in reply
    assert dl.doc()["deals"][opened.key]["buyers"][BUYER].get("anti_circumvention_confirmed")
