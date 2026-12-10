"""v6.6 Part A: the expanded fact reader (a UNION with deal_ledger.facts), question topics, asked slots and the annoyance detector.
Invented agents, streets and numbers, modeled on the 2026-12-09 audit."""
from __future__ import annotations

import pytest

from engine import conversation as cv


def test_tenant_roof_furnace_water_heater_reply_gives_occupancy_and_systems():
    got = cv.facts("It does have a tenant in place. the roof, furnace, water heater, are recent.")
    assert {"occupancy", "systems"} <= set(got)


def test_google_the_address_is_photos_available():
    assert "photos" in cv.facts("You can Google the address and see the interior and exterior pictures")
    assert "photos" in cv.facts("The photos are on Zillow if you'd like to take a look.")


def test_would_sell_for_55000_is_a_price_floor():
    assert cv.facts("The seller would sell the property for 55,000")["price_floor"] == 55000


def test_unknown_still_answers_the_slot_so_we_never_ask_it_again():
    got = cv.facts("The ages of the roof, furnace and water heater are unknown.")
    assert "systems" in got
    assert "condition" in cv.facts("I don't know the condition")


def test_their_question_is_not_a_fact():
    assert "occupancy" not in cv.facts("Is it vacant?")


def test_quoted_history_and_signature_are_cut():
    text = "Ok sounds good\n\nOn Mon, Dec 7, 2026 at 2:24 PM Maharsh wrote:\n> Is it vacant or occupied?\n> It is vacant"
    assert cv.facts(text) == {}


def test_contract_and_no_wholesaler_status():
    assert cv.facts("We are under contract, thanks.")["status"] == "under_contract"
    assert cv.facts("At the moment I have a cash offer on the table that I'm just waiting for signatures on.")["status"] in ("competing_offer", "under_contract")
    assert cv.facts("We are not open to assignments or wholesalers.")["status"] == "no_wholesalers"


@pytest.mark.parametrize("text, topic", [
    ("Do you have a phone number I can reach you at?", "phone"),
    ("We have not received any formal offer from you. Does that mean you don't need to see interior any more.", "offer"),
    ("Are you asking for BAC?", None),
    ("Please provide your full name, proof of funds (POF), and investment buy box.", "pof"),
    ("Are you purchasing for your own investment portfolio or with the intention of assigning?", "assignment"),
    ("Whats a good email?", "email"),
])
def test_question_topics(text, topic):
    topics = cv.question_topics(text)
    assert (topic in topics) if topic else topics == []


def test_unanswered_topics_reads_the_draft():
    assert cv.unanswered_topics("Hi Pat,\n\nThanks for the update.", ["phone"]) == ["phone"]
    assert cv.unanswered_topics("Hi Pat,\n\nE-mail or text is fastest for me.", ["phone"]) == []


def test_asked_slots_only_reads_questions():
    assert cv.asked_slots("Thanks, I see it's vacant. What would the seller need to net?") == ["price_floor"]
    assert set(cv.asked_slots("Is it vacant or occupied? Ages of the roof, furnace and water heater?")) == {"occupancy", "systems"}
    assert "offer_open" in cv.asked_slots("Is the seller still considering an as-is sale?")


@pytest.mark.parametrize("text", [
    "I've been receiving so many of these type emails.",
    "You are clearly wasting my time by asking the same questions multiple times",
    "Please read the emails carefully. There is no current contract.",
    "Trust me, it won't fit your buy box. You are just like all the others.",
])
def test_annoyed(text):
    assert cv.annoyed(text)


def test_not_annoyed():
    assert not cv.annoyed("Yes, still available. Seller is motivated.")
