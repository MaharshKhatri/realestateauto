"""v8.2.2 (Dec 17, an invented Memphis-style thread): the agent asked for our offer in writing after we had texted it. The written letter
may restate the number on the table (the conversation gate's repeat_number blocked it, and the ladder blocks anything higher), but never
an older number, and never one they turned down."""
from __future__ import annotations

from datetime import timedelta

import pytest

from engine import conversation as cv, offer_letter
from test_v66_may_send import AGENT, ST, T0, TOUCH1, inn, out


@pytest.fixture(autouse=True)
def gate_on(monkeypatch):
    monkeypatch.setattr(cv, "ENABLED", True)


def thread():
    out(TOUCH1)
    inn("Seller is around $72,000.", at=T0 + timedelta(hours=2))
    out("Hi Pat,\n\nI could do $61,000 cash as-is.", kind="reply", at=T0 + timedelta(hours=3))
    inn("Can you do better?", at=T0 + timedelta(hours=4))
    out("Hi Pat,\n\nI can come up to $68,000 cash as-is.", kind="reply", at=T0 + timedelta(hours=5))
    inn("Please send the offer in writing by email so I can present it.", at=T0 + timedelta(hours=6))


LOI = "Hi Pat,\n\nMy non-binding offer for 14 Example St is $68,000 cash, as-is.\nWould you present the attached letter to the seller?"


def test_the_written_letter_restates_the_number_on_the_table():
    thread()
    at = T0 + timedelta(hours=7)
    assert cv.may_send(AGENT, "email", "reply", LOI, ST, at, mailbox="pool7", restate_written=True)
    d = cv.may_send(AGENT, "email", "reply", LOI, ST, at, mailbox="pool7")
    assert not d and d.reason == "repeat_number:68000"          # an ordinary reply still never repeats it


def test_an_older_number_is_never_restated():
    thread()
    d = cv.may_send(AGENT, "email", "reply", LOI.replace("68,000", "61,000"), ST, T0 + timedelta(hours=7), mailbox="pool7",
                    restate_written=True)
    assert not d and d.reason == "repeat_number:61000"


def test_a_number_they_turned_down_is_not_restatable():
    assert offer_letter._restatable({"rejected_offers": {}}, 68000)
    assert not offer_letter._restatable({"rejected_offers": {"m1": 68000}}, 68000)
    assert not offer_letter._restatable({"rejected_offers": {"m1": 70000}}, 68000)
