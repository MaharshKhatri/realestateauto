"""v5.7 item 3: one voice per thread. Real outbound strings from the 2026-12-09 SMS history."""
from __future__ import annotations

import pytest

from datetime import timedelta

from engine import sms_gateway, sms_negotiator as neg, sms_transport, walkthroughs as wt
from test_v52_autonomous_sms import A, NOW, SELLER, live, seller_deal  # noqa: F401 - fixture

LICENSE = "I'll verify my partner's license status before the walkthrough. Would Thursday at 2 PM work for a walkthrough?"


def out(body):
    return {"direction": "out", "body": body, "at": NOW.isoformat()}



@pytest.fixture(autouse=True)
def _refusal_only(monkeypatch):
    """These pin which drafts are refused; v6.2c-4's template text after a refusal has its own tests (test_v62c4_stuck_sms.py)."""
    monkeypatch.setattr(neg, "STUCK_TEMPLATE_SEND", False)

def test_a_burst_waits_90_seconds_for_one_answer(monkeypatch):
    monkeypatch.delenv("SMS_REPLY_DEBOUNCE_MIN_SEC", raising=False)
    monkeypatch.delenv("SMS_REPLY_DEBOUNCE_MAX_SEC", raising=False)
    assert all(90 <= sms_gateway._reply_delay() <= 100 for _ in range(50))


def test_no_sentence_goes_twice_to_one_number():
    history = [out("Understood, thanks for the update. Is it vacant or occupied so I can plan a Thursday 2 PM walkthrough?"),
               out("Thanks for the update. Could we walk it Thursday at 2 PM to confirm the scope?")] * 3
    assert neg.strip_repeats("Thanks for the update. Could the seller send a short recorded phone video of it?", history) == \
        "Could the seller send a short recorded phone video of it?"
    assert neg.strip_repeats("Understood, thanks for the update.", history) == ""
    assert neg._repeated("Thanks for the update.", history)
    assert neg.strip_repeats("Sure.", history) == "Sure."                                    # 1-2 word courtesies are not sentences


def test_the_license_status_line_is_never_sent():
    reply = neg.Reply((LICENSE,), "deal")
    assert neg._choose(reply, [], {}, NOW, inbound="Is your partner a licensed agent?", deal={"city": "Fort Wayne", "state": "IN"}) is None


def test_my_buyer_wording_only_with_a_buyer_on_file(monkeypatch):
    from engine import anthropic_dispo_brain as brain
    monkeypatch.setattr(brain, "registry", lambda: [])
    reply = neg.Reply(("Thanks. My buyer can walk it Mon-Fri; what works for access?",), "deal")
    deal = {"city": "Fort Wayne", "state": "IN"}
    assert neg._choose(reply, [], {}, NOW, inbound="Is it still available?", deal=deal) is None
    monkeypatch.setattr(brain, "registry", lambda: [{"name": "Pat Walker", "market": "Fort Wayne, IN", "state": "IN"}])
    assert neg._choose(reply, [], {}, NOW, inbound="Is it still available?", deal=deal).startswith("Thanks. My buyer can walk it")


def test_one_answer_per_telnyx_message_and_never_our_own_echo(live):
    seller_deal()
    live.inbound("Is it vacant?", event="evt-a")
    first = len(live.sent)
    live.inbound("Is it vacant?", event="evt-b", step=200)                                # Telnyx re-sent the same text with a new event
    assert len(live.sent) == first
    live.inbound("Hello, is this the buyer for the Woodland house?", who=A, number=A, step=200)   # our own pool number
    assert len(live.sent) == first
    echo = live.sent[-1]["text"]
    live.inbound(echo, step=200)                                                          # our words bounced back
    assert len(live.sent) == first


def test_unprompted_texts_wait_ten_minutes_after_any_text_to_that_number(live):
    seller_deal()
    live.inbound("It is vacant.")
    now = live.now[0]
    assert sms_transport.recent_outbound(live.gateway, SELLER, now)
    assert not sms_transport.recent_outbound(live.gateway, SELLER, now + timedelta(minutes=11))
    row = {"deal_id": "x", "agent_phone": SELLER, "slot": (now + timedelta(days=1)).isoformat()}
    assert wt._text_agent(live.gateway, row, "Something came up on my side.", "k1", now) == "busy"
