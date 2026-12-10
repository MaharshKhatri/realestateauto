"""v6.0 items 8-16: reply quality."""
from __future__ import annotations

from engine import human_copy as hc, reply_brain


# -- item 11: greetings -------------------------------------------------------------------------------------------------------------------
def test_a_display_name_with_symbols_never_reaches_the_greeting():
    assert hc.sanitize_greeting("Hi <<<,\n\nThanks for the note.") == "Hi there,\n\nThanks for the note."
    assert hc.sanitize_greeting("Hi <<< Pat Example >>>,\n\nok") == "Hi Pat,\n\nok"
    assert hc.sanitize_greeting("Hi \"Pat\",\nok") == "Hi Pat,\nok"
    assert hc.sanitize_greeting("Hello 123,\nok") == "Hello there,\nok"
    assert hc.sanitize_greeting("Hi Pat,\nok") == "Hi Pat,\nok"
    assert hc.sanitize_greeting("Hi there,\nok") == "Hi there,\nok"
    assert hc.sanitize_greeting("Thanks, Pat") == "Thanks, Pat"
    assert hc.sanitize_greeting("Hi Mary-Kate,\nok") == "Hi Mary-Kate,\nok"


def test_first_name_strips_non_letters():
    assert hc.first_name("<<< Pat Example >>>") == "Pat"
    assert hc.first_name("<<<") == "there"
    assert reply_brain.greeting(reply_brain.first_name(display="<<<")) == "Hi there,"


# -- item 8: SMS text rules --------------------------------------------------------------------------------------------------------------
from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402

from engine import deal_ledger as dl, desk_alerts, desk_state, offer_ladder, offer_letter, pof, seller_net, text_rules  # noqa: E402

NOW = datetime(2026, 12, 9, 16, tzinfo=timezone.utc)


@pytest.mark.parametrize("body", ["I can meet you at the property Thursday.", "I'll swing by around 3.", "Happy to meet in person.",
                                  "I'll be there at 2 for the showing.", "See you at the house tomorrow.", "I'll attend the walkthrough myself? no",
                                  "Let's grab coffee and talk numbers."])
def test_in_person_is_never_proposed(body):
    assert text_rules.IN_PERSON.search(body), body


@pytest.mark.parametrize("body", ["My buyer can walk it Thursday.", "A quick video walkthrough works too.", "Is the house vacant?"])
def test_virtual_wording_is_fine(body):
    assert not text_rules.IN_PERSON.search(body), body


def test_a_booked_walkthrough_claim_needs_state():
    claim = "The walkthrough is confirmed for Thursday at 2."
    assert text_rules.BOOKED_CLAIM.search(claim)
    assert not text_rules.walk_booked({}, NOW)
    assert text_rules.walk_booked({"sms_walkthrough_confirmed": True, "sms_walkthrough_slot": "2026-12-10T14:00"}, NOW)
    assert text_rules.walk_booked({"buyers": {"b@x.test": {"booked_slot": "2026-12-10T14:00"}}}, NOW)
    assert not text_rules.BOOKED_CLAIM.search("Could we set a walkthrough for Thursday?")


@pytest.mark.parametrize("text,yes", [("No", 1), ("no.", 1), ("Nope!", 1), ("No thanks", 1), ("No, it's occupied", 0),
                                      ("No we can't do that but 60k works", 0), ("Not now", 0)])
def test_bare_no(text, yes):
    assert text_rules.bare_no(text) == bool(yes)


# -- item 10: [SMS-STUCK] ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: alerts.append((kind, entity, body)) or True)
    return alerts


def test_sms_stuck_names_the_reasons_and_a_safe_suggestion(desk):
    deal = {"id": "d1", "street": "14 Example Ave", "city": "Dayton", "state": "OH", "agent_phone": "5555550100"}
    assert text_rules.sms_stuck(deal, "What's your best offer?", ["claims a booked walkthrough", "self-audit: x"], NOW)
    kind, entity, body = desk[0]
    assert kind == "SMS-STUCK" and "14 Example Ave" in entity
    assert "claims a booked walkthrough" in body and "scripts/sms_send.py --to 5555550100" in body and "$" not in text_rules.suggestion(deal, "x")


def test_choose_alerts_when_every_draft_is_refused(desk, monkeypatch):
    from engine import anthropic_client as ac, sms_negotiator as sn
    monkeypatch.setattr(ac, "api_key", lambda: "")
    monkeypatch.setattr(sn, "STUCK_TEMPLATE_SEND", False)       # the alert path (v6.2c-4's template send: test_v62c4_stuck_sms.py)
    reply = sn.Reply(("I'll swing by the house Thursday to see it.",), "d1")
    assert sn._choose(reply, [], {}, NOW, inbound="Can you see it this week?", deal={"id": "d1"}) is None
    assert [a[0] for a in desk] == ["SMS-STUCK"] and "in-person" in desk[0][2]


# -- item 4 (v6.1): a dead thread reopens on a positive message ----------------------------------------------------------------------
def _dead_deal(**extra):
    key = dl.upsert("8 Example Ave S", "OH", NOW, city="Dayton", agent_phone="5555550101")
    with desk_state.edit(dl.path(), {"deals": {}}) as data:
        data["deals"][key].update({"stage": "DEAD", "priority": 9, "dead_reason": "no reply", **extra})
    return key


@pytest.mark.parametrize("text,yes", [("See if we can get the $54k", 1), ("Would the seller take 50?", 1), ("It's back on the market", 1),
                                      ("Deal fell through, still interested?", 1), ("Not interested", 0), ("STOP", 0),
                                      ("It sold last week", 0), ("ok thanks", 0)])
def test_revivable(desk, text, yes):
    assert dl.revivable({"stage": "DEAD"}, text) == bool(yes)


def test_a_dead_deal_reopens_and_goes_back_to_the_negotiator(desk):
    key = _dead_deal()
    with desk_state.edit(dl.path(), {"deals": {}}) as data:
        dl.apply_message(data["deals"][key], who="5555550101", role="seller", text="See if we can get the $54k", message_id="m1", now=NOW)
    deal = dl.doc()["deals"][key]
    assert deal["stage"] != "DEAD" and deal["revived_at"] and deal["status"] == "revived"


def test_no_wholesalers_and_our_cancellation_stay_dead(desk):
    for extra in ({"no_wholesalers": True}, {"cancelled_at": "x"}, {"dead_reason": "opt_out:email"}):
        key = _dead_deal(**extra)
        with desk_state.edit(dl.path(), {"deals": {}}) as data:
            dl.apply_message(data["deals"][key], who="5555550101", role="seller", text="See if we can get the $54k",
                             message_id="m-" + str(extra), now=NOW)
        assert dl.doc()["deals"][key]["stage"] == "DEAD"


# -- item 9: a written / formal offer request ----------------------------------------------------------------------------------------
def test_a_formal_offer_request_alerts_the_operator_when_no_letter_goes(desk, monkeypatch):
    monkeypatch.delenv("AUTO_LOI_ENABLED", raising=False)
    monkeypatch.setattr(offer_letter, "UNDERWRITE_ON_REQUEST", False)   # the alert path (v6.2c-3's underwrite-first path: test_v62c3_written_offer.py)
    deal = {"id": "d9", "street": "9 Example Rd", "state": "OH"}
    assert offer_letter.route_written(deal, "Please send a formal offer so I can present it.", None, NOW) == "AUTO_LOI_ENABLED is off"
    assert desk[0][0] == "APPROVE-CONTRACT" and "formal / written offer" in desk[0][2]
    assert offer_letter.route_written(deal, "Thanks, is it vacant?", None, NOW) == ""
    assert offer_letter.route_written(deal, "Can you put it in writing?", 50_000, NOW, enqueued="abc") == "letter"
    for t in ("Send me an LOI", "We need an offer in writing", "a written offer please", "letter of intent?"):
        assert offer_letter.FORMAL.search(t), t
    assert not offer_letter.FORMAL.search("Please send your best offer")


# -- item 14: a counter above the ceiling ------------------------------------------------------------------------------------------
def test_a_counter_above_the_ceiling_gets_one_hold_naming_our_number(desk):
    deal = {"id": "d14", "underwriting": {"flip_max": 60_000}, "last_cash_offer": 48_000, "facts": {"price_floor": 90_000}}
    out = seller_net.decide(deal, NOW)
    assert out["kind"] == "polite_pass" and "$48,000" in out["text"] and "as high as I can go" in out["text"]
    assert seller_net.decide(deal, NOW)["kind"] == ""                    # once
    nothing = {"id": "d15", "underwriting": {"flip_max": 60_000}, "facts": {"price_floor": 90_000}}
    assert seller_net.decide(nothing, NOW)["text"] == seller_net.POLITE_PASS   # no number on record -> no number named


def test_the_hold_never_names_more_than_the_ceiling(desk):
    deal = {"id": "d16", "underwriting": {"flip_max": 40_000}, "last_cash_offer": 70_000, "facts": {"price_floor": 90_000}}
    assert seller_net.hold_number(deal) <= 40_000


def test_the_hold_may_restate_a_number_they_turned_down_but_nothing_else_may(desk):
    deal = {"id": "d17", "buyer_max": 60_000, "underwriting": {"flip_max": 60_000}, "last_cash_offer": 48_000,
            "rejected_offers": {"m": 48_000}}
    hold = "Thank you. My offer stays at $48,000 cash, as-is, and that's as high as I can go on this one."
    assert not any("turned down" in p for p in offer_ladder.self_audit(hold, deal=deal, ack_check=False))
    assert any("turned down" in p for p in offer_ladder.self_audit("How about $48,000 cash?", deal=deal, ack_check=False))


# -- item 16: proof of funds -----------------------------------------------------------------------------------------------------------
def test_a_pof_ask_asks_buyers_requests_a_lender_letter_and_alerts(desk, monkeypatch):
    monkeypatch.setenv("POF_LENDER_EMAIL", "letters@lender.example.com")
    deal = {"id": "d20", "street": "20 Example St", "state": "IN",
            "buyers": {"b@fund.example.com": {"interested": True, "thread": {}}}}
    out = pof.on_agent_request(deal, "m1", "Can you send proof of funds?")
    assert out["buyers_asked"] == ["b@fund.example.com"] and out["lender"] == "queued"
    kinds = sorted(a["kind"] for a in deal["actions"].values())
    assert kinds == ["lender_letter_request", "pof_request"]
    assert desk[0][0] == "POF-REQUEST" and "no claim" not in desk[0][2].lower()


def test_without_a_lender_the_operator_is_told(desk, monkeypatch):
    monkeypatch.delenv("POF_LENDER_EMAIL", raising=False)
    deal = {"id": "d21", "street": "21 Example St"}
    assert pof.on_agent_request(deal, "m1")["lender"] == "operator"
    assert "by hand" in desk[0][2]


@pytest.mark.parametrize("body", ["Attached is our proof of funds.", "I'll send the proof of funds tonight.", "Here is my lender letter.",
                                  "I'm sending the POF now."])
def test_no_draft_claims_a_letter_we_dont_have(body):
    assert offer_ladder.FUNDS_CLAIM.search(body), body
    assert not offer_ladder.FUNDS_CLAIM.search(pof.AGENT_REPLY)


# -- item 15: scripts/sms_send.py -----------------------------------------------------------------------------------------------------
def test_sms_send_applies_every_copy_gate(monkeypatch):
    import scripts.sms_send as cli
    from engine import free_lead_sourcing as sourcing
    monkeypatch.setattr(sourcing, "_stop_lists", lambda: (set(), {"5555550199"}))
    assert cli.check("555-555-0199", "Hello") == "on the global stop list"
    assert cli.check("8005550100", "Hello") == "toll-free number"
    assert cli.check("123", "Hello") == "not a 10-digit US number"
    assert "in-person" in cli.check("5555550123", "Can I meet you in person Friday?")
    assert "walkthrough is booked" in cli.check("5555550123", "The walkthrough is confirmed for Friday at 2.")
    assert "letter" in cli.check("5555550123", "Attached is our proof of funds.")
    assert "--deal" in cli.check("5555550123", "We can do $50,000.")
    assert cli.check("5555550123", "Correction: inspection ends Friday, not Thursday.") == ""
    assert cli.main(["--to", "5555550123", "--body", "Correction: inspection ends Friday.", "--dry-run"]) == 0


def test_sms_send_checks_the_ceiling_with_a_deal(monkeypatch):
    import scripts.sms_send as cli
    from engine import free_lead_sourcing as sourcing
    monkeypatch.setattr(sourcing, "_stop_lists", lambda: (set(), set()))
    deal = {"id": "x", "state": "OH", "buyer_max": 60_000, "underwriting": {"flip_max": 60_000}}
    assert "self-audit" in cli.check("5555550123", "We can do $80,000 cash.", deal=deal)
