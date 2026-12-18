"""v8.2.10 (2026-12-18): a manual takeover (ai_human_only) holds in every engine mode. Before it, the check ran only outside the live modes,
so in priced_live a taken-over thread was still answered by itself. Invented names and streets only."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from test_ai_negotiator import ai, pending, run, setup  # noqa: F401  (fixtures re-exported)
from test_auto_negotiator import MON_10, hub  # noqa: F401

from engine import ai_negotiator, routine_replies

STREET = "9 Demo Ct"


def _hold(ai_, street=STREET):
    st = ai_.hub.an.load_state()
    st["ai_human_only"] = {ai_.hub.na.normalize_street(street): "x"}
    ai_.hub.an.save_state(st)


def test_the_helper_matches_the_thread_key_the_street_or_the_canonical_id():
    st = {"ai_human_only": {"9 demo ct": "x", "oh|39049|1 sample st|": "x", "pool1|a@b.example|re x|": "x"}}
    assert ai_negotiator.human_only_hit(st, "pool1|a@b.example|re x|") == "pool1|a@b.example|re x|"
    assert ai_negotiator.human_only_hit(st, "other", {"street": "9 Demo Ct"})
    assert ai_negotiator.human_only_hit(st, "other", {"canonical_property_id": "oh|39049|1 sample st|"})
    assert ai_negotiator.human_only_hit(st, "other", {"street": "4 Other Rd"}) == ""
    assert ai_negotiator.human_only_hit({}, "9 demo ct") == ""


def test_priced_live_never_answers_a_taken_over_thread(ai):  # noqa: F811
    ai.hub.an.set_llm_mode("priced_live")
    _hold(ai)
    api, io = setup(ai, "Yes it is still available. Make me an offer.", street=STREET)
    out = run(ai, io)
    assert out.get("ai_queued") == 1 and out.get("ai_scheduled") is None
    assert api.calls == [] and pending(ai) == {} and io.sent == []
    (item,) = ai.hub.an.load_approvals()["items"]
    assert item["status"] == "pending"


def test_without_the_fix_priced_live_answered_it(ai, monkeypatch):  # noqa: F811
    monkeypatch.setattr(ai_negotiator, "HUMAN_ONLY_ALL_MODES", False)
    ai.hub.an.set_llm_mode("priced_live")
    _hold(ai)
    _, io = setup(ai, "Yes it is still available. Make me an offer.", street=STREET)
    out = run(ai, io)
    assert out.get("ai_scheduled") == 1 and pending(ai)


def test_a_reply_scheduled_before_the_takeover_is_cancelled_into_the_approval_queue(ai):  # noqa: F811
    ai.hub.an.set_llm_mode("price_free_live")
    _, io = setup(ai, "Yes it is still available. Make me an offer.", street=STREET)
    assert run(ai, io).get("ai_scheduled") == 1 and pending(ai)
    _hold(ai)
    out = run(ai, io, now=MON_10 + timedelta(minutes=30))
    assert io.sent == [] and pending(ai) == {} and out.get("human_only_held") == 1
    assert any(i["status"] == "pending" for i in ai.hub.an.load_approvals()["items"])


def test_a_routine_draft_on_a_taken_over_thread_is_never_auto_sent(monkeypatch):
    from engine import auto_negotiator as an
    item = {"id": "a1", "status": "pending", "created": "2026-11-30T15:00:00+00:00", "street": STREET, "body": "Thanks!"}
    sent = []
    inb = SimpleNamespace(sender="agent@brokerage.example.com", mailbox="pool3", date=MON_10, subject=f"Re: {STREET}", thread_root="<r>", references="")
    monkeypatch.setattr(routine_replies, "routine_problem", lambda it: None)
    monkeypatch.setattr(an, "load_approvals", lambda: {"items": [item]})
    monkeypatch.setattr(an, "inbound_from_approval", lambda it: inb)
    monkeypatch.setattr(an, "send_reply", lambda *a, **k: sent.append(1) or SimpleNamespace(ok=True, ambiguous=False, message_id="<x>"))
    monkeypatch.setattr(an, "update_approval", lambda *a, **k: None)
    monkeypatch.setattr(routine_replies, "_sent_log", lambda na: [])
    idx = SimpleNamespace(relate=lambda i: {"street": STREET})
    io = SimpleNamespace(fetch=lambda *a, **k: [])
    out: dict = {}
    st = {"ai_human_only": {an._na().normalize_street(STREET): "x"}}
    routine_replies.release(MON_10 + timedelta(hours=1), io=io, st=st, idx=idx, out=out)
    assert sent == [] and out.get("routine_human_only") == 1
    routine_replies.release(MON_10 + timedelta(hours=1), io=io, st={}, idx=idx, out=out)
    assert sent == [1]
