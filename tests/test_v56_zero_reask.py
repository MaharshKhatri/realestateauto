"""v5.6 item 22: zero re-ask. Facts already in the thread (net, occupancy, photos incl. "on Zillow / Realtor", rent, condition) are extracted,
and a draft asking for one of them again is refused."""
import pytest

from engine import ai_negotiator, zero_reask

THREAD = ["Seller needs to net 90k.", "It's vacant.", "Photos are on Zillow.", "Tenant pays 1100 a month.", "Roof is 5 years old and in good shape."]


@pytest.mark.parametrize("told, draft, fact", [
    ("Seller needs to net 90k.", "Thanks. What does the seller need to net on an as-is cash close?", "price_floor"),
    ("It's vacant.", "Is it vacant or occupied?", "occupancy"),
    ("Photos are on Zillow.", "Could you send me some photos?", "photos_available"),
    ("pictures are on realtor.com", "Do you have a video or pictures?", "photos_available"),
    ("Tenant pays 1100 a month.", "What does the unit rent for?", "monthly_rent"),
    ("Roof is 5 years old and in good shape.", "How old is the roof and furnace?", "systems_condition"),
])
def test_a_known_fact_is_never_asked_again(told, draft, fact):
    assert zero_reask.reask(draft, [told]) == fact


def test_unknown_facts_and_statements_are_fine():
    assert zero_reask.reask("Is it vacant or occupied?", ["Photos are on Zillow."]) == ""
    assert zero_reask.reask("Thanks, I see it's vacant and the photos are on Zillow. Would Tuesday at 10 work?", THREAD) == ""
    assert zero_reask.reask("What does the seller need to net?", [], {"price_floor": 90000}) == "price_floor"


def test_the_thread_facts_reach_the_question_filter():
    history = [{"from": "them", "text": "Photos are on Zillow and it's vacant."}, {"from": "operator", "text": "Thanks."}]
    body = "Thanks. Could you send photos? Would Tuesday at 10 work for a walkthrough?"
    reduced = ai_negotiator.distinct_questions(body, history, {})
    assert "photos" not in reduced.lower() and "Tuesday" in reduced


def test_sms_choose_refuses_a_reask(monkeypatch):
    from engine import anthropic_client as ac, sms_negotiator
    monkeypatch.setattr(ac, "api_key", lambda: "")
    history = [{"direction": "in", "body": "It's vacant, photos are on Zillow."}]
    reply = sms_negotiator.Reply(("Is it vacant or occupied so I can plan the walkthrough?", "Would Tuesday at 10 work for a walkthrough?"), "d1")
    chosen = sms_negotiator._choose(reply, history, {}, None, inbound="Any questions?", deal={})
    assert chosen != "Is it vacant or occupied so I can plan the walkthrough?"
