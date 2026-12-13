"""2026-12-13 production fixes (every name, street and figure is invented):

1. The rules path (`ai_negotiator._fallback`, which runs before the model in the live modes) priced a fresh "I could offer $43,000" and then a
   bumped $48,000 onto a thread where our own $80,000 was already in writing (typed in Gmail, so the desk's ladder never saw it), the seller
   side had a floor (FLOOR_CONFIRMED) and the purchase agreement had been sent for e-signature; and a $67,000 bump onto a thread with our
   $65,000 out, in answer to "Are you represented by an agent?". Once any offer is out, the rules path never states a number.
2. The greeting read our own quoted sign-off ("Thanks,\\nMaharsh") as the agent's signature: "Hi Maharsh," to an agent who signed "Mark".
"""
from __future__ import annotations

import random
import re
from datetime import timedelta

import pytest

from test_ai_negotiator import GOOD, D, ITEM, STREET, ai, ctx_for, pending, run, setup       # noqa: F401  (the `ai` fixture is re-exported)
from test_auto_negotiator import MON_10, hub, inb                                              # noqa: F401

PRICED = re.compile(r"(?:could offer|offer is|can do|can pay)\s*\$|\$\s*\d{2,3},\d{3}")


def _thread(ai_, io, operator_texts, *, mailbox="pool3"):
    """Give the fake Gmail a thread: our earlier messages (typed by hand) before the agent's reply."""
    ours = [inb(ai_.hub, text, mailbox=mailbox, folder="sent", uid=100 + i, sender="pool3@example.com", name="Maharsh Khatri",
                subject=f"Re: {STREET}", when=(MON_10 - timedelta(hours=30 - i)), mid=f"<ours{i}@x>", own=True)
            for i, text in enumerate(operator_texts)]
    io.thread_messages = lambda mb, m: [*ours, m]
    return io


def _bodies(ai_):
    return ([p.get("body") or "" for p in pending(ai_).values()] + [i.get("body") or i.get("draft") or "" for i in ai_.hub.an.load_approvals()["items"]])


def _sent_or_scheduled_prices(ai_, io):
    texts = [p.get("body") or "" for p in pending(ai_).values()] + [str(m) for _mb, m in io.sent]
    return [t for t in texts if PRICED.search(t) and "80,000" not in t]


def _priced_live(ai_):
    ai_.hub.an.set_llm_mode("priced_live")


@pytest.fixture(autouse=True)
def _live_listing_media(monkeypatch):
    """Production: an MLS listing shows its photos (v6.7), which is what made the rules path read these threads as ready to price."""
    from engine import listing_media
    monkeypatch.setattr(listing_media, "ENABLED", True)


OFFER_TEXTS = ["Thanks. $80,000 can work for me: cash, as-is, closing in 14 to 21 days. Is the house vacant?",
               "Good, 7 consecutive days for inspection works. Please send the purchase agreement over for e-signature."]


def test_contract_sent_for_signature_never_gets_a_fresh_lower_number(ai):
    _priced_live(ai)
    _api, io = setup(ai, "docs sent by electronic signiture. Confirm receipt", lambda f, q: D("ASK_FACTS", GOOD), item={"photos_online": True})
    _thread(ai, io, OFFER_TEXTS)
    run(ai, io)
    assert not _sent_or_scheduled_prices(ai, io), _bodies(ai)
    assert not any("43,000" in b or "could offer" in b for b in _bodies(ai) if "HOLD" not in b)


def test_their_question_about_our_written_number_never_gets_a_bump(ai):
    _priced_live(ai)
    _api, io = setup(ai, "what? not understanding. So your 80k is not on the table now?", lambda f, q: D("ASK_FACTS", GOOD),
                     item={"photos_online": True})
    _thread(ai, io, OFFER_TEXTS)
    run(ai, io)
    assert not _sent_or_scheduled_prices(ai, io), _bodies(ai)


def test_an_agent_question_after_our_offer_is_answered_without_a_bumped_offer(ai):
    _priced_live(ai)
    _api, io = setup(ai, "Are you represented by an agent?\nMark", lambda f, q: D("ASK_FACTS", GOOD), item={"photos_online": True})
    _thread(ai, io, ["Understood, it's a full gut. My offer is $65,000 cash, as-is. Would the seller accept $65,000?"])
    run(ai, io)
    texts = [p.get("body") or "" for p in pending(ai).values()] + [str(m) for _mb, m in io.sent]
    assert not any(re.search(r"\$\s*6[6-9],\d{3}|could offer", t) for t in texts), texts


def test_the_rules_path_holds_a_price_message_when_the_deal_is_floor_confirmed(ai):
    _priced_live(ai)
    c = ctx_for(ai, text="What's your best?", item={"photos_online": True})
    c.mode = "priced_live"
    c.deal = {"id": "d1", "street": STREET, "state": "MI", "stage": "FLOOR_CONFIRMED", "facts": {"price_floor": 85000}}
    c.history = [{"from": "them", "date": "", "text": c.core}]
    assert ai.mod.offer_already_out(c).startswith("stage FLOOR_CONFIRMED")
    verdict = ai.hub.an.classify(c.inb, track="deal", state="MI")
    out = ai.mod._fallback(c, verdict, random.Random(1), always=False)
    assert out == "ai_queued"
    assert not pending(ai)
    row = ai.hub.an.load_approvals()["items"][-1]
    assert "offer already out" in " ".join(row.get("reasons") or []) + str(row.get("why") or "") + str(row)


def test_written_offers_reads_numbers_typed_in_gmail_and_ignores_the_emd():
    from engine import ai_negotiator as mod
    hist = [{"from": "operator", "text": "EMD: $500 to title. Price: $80,000 cash, as-is."},
            {"from": "them", "text": "Seller wants $90,000 cash."},
            {"from": "operator", "text": "My offer is 72k cash."}]
    assert mod.written_offers(hist) == [80000, 72000]
    assert mod.written_offers([{"from": "operator", "text": "Is it still available? What price does the seller have in mind?"}]) == []


def test_a_clean_thread_still_gets_its_opening_number(ai):
    """No offer out, no stage: the rules path still prices as before (the guard is not a blanket stop)."""
    c = ctx_for(ai, text="Yes it is still available. Make me an offer.")
    c.history = [{"from": "them", "date": "", "text": c.core}]
    assert ai.mod.offer_already_out(c) == ""


# -- greeting --------------------------------------------------------------------------------------------------------------------------------
OUTLOOK_REPLY = """Are you represented by an agent?
Mark

[Mark Example's Photo]
Mark Example, Executive Sales VP
THE EXAMPLE GROUP
Phone: 555-010-0000
________________________________
From: Maharsh Khatri <operator@example.com>
Sent: Saturday, December 12, 2026 4:26 PM
Subject: Re: 14 Example St

Hi Mark,

Would the seller accept $65,000?

Thanks,
Maharsh
Khatri Acquisitions"""


def test_the_greeting_never_uses_our_own_quoted_sign_off():
    from engine import reply_brain
    assert reply_brain.first_name(display="Example, Mark A.", signature_body=OUTLOOK_REPLY) == "Mark"
    assert reply_brain.first_name(display="", signature_body="ok\n\nOn Sat, Dec 12 Maharsh wrote:\n> Thanks,\n> Maharsh") == ""
    assert reply_brain.first_name(display="", signature_body="Sounds good.\n\nThanks,\nMaharsh\nKhatri Acquisitions") == ""


def test_clean_name_never_returns_the_operators_own_name():
    from engine import reply_brain
    assert reply_brain.clean_name("Maharsh Khatri") == ""
    assert reply_brain.clean_name("Khatri, Maharsh") == ""
    assert reply_brain.clean_name("Pat Example") == "Pat"


def test_the_agents_own_signature_still_wins():
    from engine import reply_brain
    assert reply_brain.first_name(display="Agent Inbox", signature_body="Yes, still available.\n\nThanks,\nQuinn\nExample Realty") == "Quinn"
