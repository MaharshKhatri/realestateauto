"""v6.7: "not interested in discounting too much" is a negotiating position, never an opt-out, a hard pass or a dead deal (an agent wrote
"my seller will consider your offer ... motivated ... a little flexible ... not interested in discounting too much" and the thread died).
A real opt-out still stops everything. Invented names and streets only."""
from __future__ import annotations

import pytest

from core import opt_out as oo
from engine import conversation, deal_ledger, firm_outbox, hot_reply_alerts, reply_negotiator as rn

NEGOTIATING = ("Hi, my seller will consider your offer. He is motivated and a little flexible, "
               "but he is not interested in discounting too much. Let me know what you can do.")
MORE_NEGOTIATING = (
    "The seller isn't interested in going much lower than list.",
    "We are not interested in a lowball, but send something reasonable.",
    "Seller is not interested in covering repairs.",
    "Not interested in seller financing, cash only please.",
)
REAL_STOPS = (
    "Not interested.",
    "Not interested, thanks.",
    "My seller is not interested in selling to investors.",
    "Not interested in your offers. Please remove me.",
    "Stop emailing me.",
    "Please remove me from your list.",
    "Do not contact me again.",
    "Unsubscribe",
)


def na():
    from core import script_loader
    return script_loader.load("national_autopilot")


def test_the_reported_text_is_a_negotiation_not_an_opt_out():
    assert oo.negotiation_ni(NEGOTIATING) and not oo.real_not_interested(NEGOTIATING)
    assert "not interested" not in oo.scrub(NEGOTIATING).lower()


@pytest.mark.parametrize("text", MORE_NEGOTIATING)
def test_other_negotiating_phrases_are_not_stops(text):
    assert not oo.real_not_interested(text)


@pytest.mark.parametrize("text", ["Not interested.", "not interested in selling to investors", "not interested in your offers",
                                  "Not interested in any offers", "Not interested at this time"])
def test_a_real_not_interested_still_counts(text):
    assert oo.real_not_interested(text)


def test_sender_poller_never_marks_it_a_hard_stop():
    m = na()
    assert not m.is_opt_out(NEGOTIATING) and not m.is_hard_stop(NEGOTIATING)
    assert m.is_hard_stop("Not interested.") and m.is_opt_out("Stop emailing me.")


@pytest.mark.parametrize("text", REAL_STOPS)
def test_true_opt_outs_still_stop_the_sender(text):
    m = na()
    assert m.is_opt_out(text) or m.is_hard_stop(text)


def _inb(text):
    from datetime import datetime, timezone
    from engine import auto_negotiator as an
    return an.Inbound(mailbox="pool3", folder="inbox", uid=1, message_id="<m1@example.com>", sender="agent@brokerage.example.com",
                      sender_name="Pat Example", subject="Re: 14 Example St", date=datetime(2026, 12, 10, 15, tzinfo=timezone.utc), text=text)


def test_reply_engine_classifies_it_as_a_negotiation():
    from engine import auto_negotiator as an
    assert an.classify(_inb(NEGOTIATING), track="deal", state="OH").scenario != "OPT_OUT"
    assert an.classify(_inb("Please remove me from your list."), track="deal", state="OH").scenario == "OPT_OUT"


def test_reply_negotiator_is_not_a_reject_or_hard_pass():
    parsed = rn.parse_reply(NEGOTIATING)
    assert "OPT_OUT" not in parsed.intents and "REJECT" not in parsed.intents
    assert not rn.hard_pass(oo.scrub(NEGOTIATING))
    assert "OPT_OUT" in rn.parse_reply("Please remove me from your list.").intents


def test_thread_status_and_conversation_never_mark_it_dead():
    assert hot_reply_alerts.classify_thread_status(NEGOTIATING) is None
    assert hot_reply_alerts.classify_thread_status("Not interested.") == "dead"
    assert conversation_status(NEGOTIATING) not in ("pass", "dead", "stop")
    assert conversation_status("Not interested, we will pass.") in ("pass", "dead")


def conversation_status(text):
    return conversation.facts(text).get("status")


def test_a_dead_deal_reopens_on_this_message():
    deal = {"stage": "DEAD", "dead_reason": "seller_pass"}
    assert deal_ledger.revivable(deal, NEGOTIATING)
    assert not deal_ledger.revivable(deal, "Not interested, thanks.")


def test_partner_reply_is_not_lost():
    assert firm_outbox.classify("Not interested in discounting the fee much, but send the deal.") != "not_interested"
    assert firm_outbox.classify("Not interested, thanks.") == "not_interested"


def test_a_model_stop_on_a_negotiating_message_goes_to_the_operator_not_the_dnc_list():
    from engine import ai_negotiator
    assert ai_negotiator._negotiating_not_a_stop(NEGOTIATING)
    for text in REAL_STOPS:
        assert not ai_negotiator._negotiating_not_a_stop(text)
