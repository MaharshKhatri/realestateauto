"""v6.6 Part D: every human reply ends in a decision: a scheduled answer, the operator's approval queue, an escalation, or a deliberate
silence (an opt-out, a thank-you). Never "decided nothing" (the old silent `ai_blocked`). 30 invented replies x AI on / over budget / failing.
The engine runs for real on scratch files with the fake Gmail and the scripted transport of tests/test_ai_negotiator.py."""
from __future__ import annotations

import json

import pytest

from test_ai_negotiator import GOOD, D, ac, ai, pending, resp, run, setup       # noqa: F401  (the `ai` fixture is re-exported on purpose)
from test_auto_negotiator import MON_10, hub                                      # noqa: F401

REPLIES = [
    "Yes it is still available. Make me an offer.",
    "Still available.",
    "It's vacant.",
    "Tenant occupied, lease ends in March.",
    "Roof is 5 years old, furnace is original.",
    "Seller wants 95,000.",
    "What's your offer?",
    "Can you send proof of funds?",
    "Are you a wholesaler?",
    "We have multiple offers, highest and best by Friday.",
    "It's under contract.",
    "Pending, but feel free to send a backup.",
    "Please call me.",
    "Photos are on Zillow.",
    "I'll send photos later this week.",
    "Is this for you or a client?",
    "Seller won't do assignments.",
    "Lockbox on the door, show anytime.",
    "Not interested.",
    "Thanks!",
    "Who are you?",
    "The seller is flexible on price.",
    "Needs a new roof and the basement takes water.",
    "Are you licensed?",
    "Seller is firm at asking.",
    "Can you close in 2 weeks?",
    "Price was just reduced to 89,900.",
    "Send me your offer in writing please.",
    "Hi, which property is this about?",
    "What's your buy box?",
]
DONE = {"ai_scheduled", "ai_queued", "ai_escalated", "ai_courtesy", "ai_stopped", "ai_fallback", "ai_budget_held", "ai_budget_auto",
        "queued_iron", "queued_shadow", "auto_scheduled", "ai_shadow", "hard_stops", "already_stopped"}


def _mode(ai_, monkeypatch, mode):
    if mode == "budget":
        ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)
        return lambda f, q: D("ASK_FACTS", GOOD)
    if mode == "failing":
        monkeypatch.setattr(ac.time, "sleep", lambda s: None)
        return lambda f, q: (529, {}, json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}).encode())
    return lambda f, q: D("ASK_FACTS", GOOD)


@pytest.mark.parametrize("mode", ["ok", "budget", "failing"])
@pytest.mark.parametrize("text", REPLIES)
def test_every_reply_ends_in_a_decision(ai, monkeypatch, text, mode):
    script = _mode(ai, monkeypatch, mode)
    _api, io = setup(ai, text, script)
    out = run(ai, io)
    ended = {k: v for k, v in out.items() if k in DONE and v}
    assert "ai_blocked" not in out, out
    assert sum(ended.values()) == 1, (text, mode, {k: v for k, v in out.items() if v})
    if ended.keys() <= {"ai_scheduled", "auto_scheduled"}:
        assert pending(ai) or ai.hub.an.load_state().get("pending"), "scheduled but nothing waiting to send"


def test_a_priced_draft_in_price_free_live_goes_to_the_operator_not_silence(ai):
    _api, io = setup(ai, "Seller wants 95,000. What's your best?",
                     lambda f, q: D("SEND_OPENING", "Hi Pat,\n\nMy non-binding as-is cash offer is {OPENING}. Would the seller consider it?",
                                    intent="COUNTER_OR_PRICE"))
    out = run(ai, io)
    assert "ai_blocked" not in out and (out.get("ai_queued") or out.get("ai_scheduled") or out.get("ai_escalated")), out
    if out.get("ai_queued"):
        assert ai.hub.an.load_approvals()["items"], "queued for approval with no approval row"


def test_the_generic_walkthrough_and_backup_lines_are_gone_from_the_fallback(ai, monkeypatch):
    monkeypatch.setattr(ac.time, "sleep", lambda s: None)
    _api, io = setup(ai, "Thanks for reaching out, the seller is thinking it over.",
                     lambda f, q: (529, {}, json.dumps({"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}).encode()))
    run(ai, io)
    bodies = [p.get("body") or "" for p in pending(ai).values()] + [i.get("body") or "" for i in ai.hub.an.load_approvals()["items"]]
    assert bodies
    for body in bodies:
        assert "work for a walkthrough" not in body and "keep me in mind as a backup" not in body.lower(), body


def test_a_dotloop_signing_request_is_a_push_never_an_answer(ai, monkeypatch):
    from engine import push_notify
    sent = []
    monkeypatch.setattr(push_notify, "send_push", lambda *a, **k: sent.append((a, k)) or True)
    from test_auto_negotiator import FakeIO, inb
    from test_auto_negotiator import seed
    seed(ai.hub, state="MI", street="14 Example St", account="pool3")
    msg = inb(ai.hub, "Pat Example has sent you a loop. Please review and sign.", mailbox="pool3", subject="Please review and sign: 14 Example St",
              sender="notifications@mail.dotloop.com", name="dotloop")
    io = FakeIO(ai.hub, {("pool3", "inbox"): [msg]})
    io.item = {"street": "14 Example St", "state": "MI", "to": "agent@brokerage.example.com"}
    out = ai.hub.an.run_once(MON_10, io=io, st_main=ai.hub.na.load_state(), queue=[io.item], partners=[])
    assert out.get("notices") == 1 and out.get("sign_now") == 1 and not io.sent
    assert sent and "[SIGN-NOW]" in sent[0][0][0] and "14 Example" not in sent[0][0][1]
