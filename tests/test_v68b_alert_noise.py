"""v6.8b: the 2026-12-10 alert audit. Invented names and streets only.

[UNANSWERED] listed closed threads, thank-yous, "I'll get back to you", title-company mail and replies the operator had typed in Gmail;
[APPROVE-CONTRACT] fired on an iMessage reaction quoting our own words and on a dead deal; [AI-BUDGET] fired after the operator answered."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_auto_negotiator import FakeIO, hub, inb, seed  # noqa: F401  (fixture re-exported)
from test_v62_unanswered import NOW, STREET, wd  # noqa: F401

from engine import offer_letter, unanswered


def _scan(hub, *msgs, sent=None):
    io = FakeIO(hub, {("pool3", "inbox"): list(msgs)})
    if sent:
        io.sent_msgs["pool3"] = sent
    rows, errors = unanswered.scan(NOW, io=io)
    assert not errors
    return rows


@pytest.mark.parametrize("text", [
    "The property is currently under contract. Thanks for reaching out.",
    "Received with thanks.",
    "Thank you!",
    "I'll get the info from the seller tomorrow and get back to you.",
])
def test_closed_threads_thanks_and_promises_are_not_unanswered(wd, text):  # noqa: F811
    seed(wd, state="MI")
    assert _scan(wd, inb(wd, text, when=NOW - timedelta(hours=2))) == []


def test_a_real_question_is_still_listed(wd):  # noqa: F811
    seed(wd, state="MI")
    rows = _scan(wd, inb(wd, "Thanks. What would your offer be?", when=NOW - timedelta(hours=2)))
    assert len(rows) == 1


def test_title_company_mail_on_the_deal_is_not_unanswered(wd):  # noqa: F811
    seed(wd, state="MI")
    title = inb(wd, "Please see the attached receipt for the earnest money deposit.", sender="closer@sampletitle.example.com",
                name="Sample Title Agency", subject=f"EMD receipt {STREET}", in_reply_to="", when=NOW - timedelta(hours=2))
    assert _scan(wd, title) == []


def test_a_hand_reply_under_the_same_subject_counts_even_with_other_references(wd):  # noqa: F811
    seed(wd, state="MI")
    m = inb(wd, "Can you send the commission details please", when=NOW - timedelta(hours=2))
    ours = (NOW - timedelta(hours=1), ["agent@brokerage.example.com"], f"Re: {STREET}", "<earlier@x>", ["<earlier@x>"])
    assert _scan(wd, m, sent=[ours]) == []
    later = (NOW - timedelta(hours=3), ["agent@brokerage.example.com"], f"Re: {STREET}", "<earlier@x>", ["<earlier@x>"])
    assert len(_scan(wd, m, sent=[later])) == 1                       # an answer BEFORE their message doesn't count


def test_a_reaction_quoting_our_words_is_never_a_written_offer_request():
    reaction = "Loved “Thanks, I have the seller's number and will come back with a written offer.”"
    assert offer_letter.own_words(reaction) == ""
    assert offer_letter.route_written({"id": "d1", "street": "1 Sample St"}, reaction, None, NOW) == ""
    assert offer_letter.ineligible_reason({}, reaction, 50000) == "not_asked_in_writing"
    assert offer_letter.FORMAL.search(offer_letter.own_words("Please send a written offer"))


def test_a_dead_deal_raises_no_approve_contract(monkeypatch):
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **k: sent.append(a))
    assert offer_letter.route_written({"id": "d1", "street": "1 Sample St", "stage": "DEAD"}, "Please send a written offer", None, NOW) == ""
    assert sent == []


def test_no_budget_alert_once_the_operator_answered_by_hand(monkeypatch):
    from engine import ai_budget_alert, ai_negotiator as ai
    alerts = []
    monkeypatch.setattr(ai_budget_alert, "held", lambda *a, **k: alerts.append(a))
    monkeypatch.setattr(ai, "log_event", lambda *a, **k: None)
    when = NOW - timedelta(hours=1)
    inbound = SimpleNamespace(subject=f"Re: {STREET}", sender="buyer@sample.example.com", mailbox="primary", date=when,
                              message_id="<b1@x>", in_reply_to="", references=[])
    io = SimpleNamespace(own_addresses=lambda: {"me@example.com"},
                         sent_messages=lambda mb: [(when + timedelta(minutes=3), ["buyer@sample.example.com"], f"Re: {STREET}", "", [])])
    c = SimpleNamespace(io=io, inb=inbound, st={}, now=NOW, rec={}, street=STREET)
    assert ai.answered_by_hand(c)
    assert ai.hold_for_budget(c, SimpleNamespace(scenario="AMBIGUOUS"), RuntimeError("x")) == "answered"
    assert alerts == []
