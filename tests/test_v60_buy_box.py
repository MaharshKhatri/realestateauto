"""v6.0 item 12: a buy box written in any inbox goes into the buyer registry and gets the fixed, price-free first-look answer inside the
reply window (Dec 8, Clifton: one sat a day unanswered)."""
from __future__ import annotations

import json

import pytest

from engine import anthropic_dispo_brain as brain, routine_replies as rr
from test_auto_negotiator import MON_10, FakeIO, hub, inb, seed  # noqa: F401  (the reply-engine fixtures)


@pytest.mark.parametrize("text", ["My buy box is Clifton and Passaic, SFH under $300k, light rehab.",
                                  "We buy in 07011 and 07013, up to 250k all-in.",
                                  "I'm a cash buyer looking for flips in Paterson under 200k",
                                  "Add me to your buyers list: Newark rentals under $180k"])
def test_a_first_person_buy_box_is_recognized(text):
    assert brain.buyer_box(text)


@pytest.mark.parametrize("text", ["I have cash buyers looking in this area, the seller wants 300k.",
                                  "The house is in 07011, still available.",
                                  "Seller is looking for a quick close, under contract by Friday?"])
def test_a_listing_agent_talking_about_others_is_not(text):
    assert not brain.buyer_box(text)


def test_a_buy_box_on_any_thread_is_saved_and_answered_by_the_routine_pass(hub, monkeypatch, tmp_path):
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    an = hub.an
    seed(hub)
    io = FakeIO(hub)
    rec = {"street": "14 Example Ave", "state": "NJ", "track": "deal"}
    m = inb(hub, "Not this one, but my buy box is Clifton SFH under $300k with light rehab. Send me deals.", uid=7)
    entry = an.queue_for_approval(m, an.classify(m, track="deal", state="NJ"), rec, io=io, now=MON_10, mode="iron", state="NJ")
    assert entry.get("buy_box_reply") is True
    assert "I've saved your buy box" in entry["body"] and "$" not in entry["body"].split("I've saved")[1].split("\n\n")[0]
    rows = json.loads((tmp_path / "verified_buyers.json").read_text())
    rows = rows["buyers"] if isinstance(rows, dict) else rows
    assert any(r.get("email") == m.sender and "Clifton" in r.get("box", "") for r in rows)
    assert rr.routine_problem({**entry, "status": "pending"}) is None
    edited = {**entry, "status": "pending", "body": entry["body"].replace("this week.", "this week. I'll call you today.")}
    assert rr.routine_problem(edited) == "buy-box answer was edited"
