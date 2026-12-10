"""v6.2 step 1: a reply the AI budget could not write gets a price-free template draft in the approval queue and ONE [AI-BUDGET]
alert, and nothing is sent. Invented names and streets only."""
from __future__ import annotations

from datetime import timedelta, timezone

import pytest

from test_ai_negotiator import STREET, ai, run, setup  # noqa: F401  (fixtures re-exported)
from test_auto_negotiator import MON_10, hub, inb  # noqa: F401

from engine import anthropic_client as ac
from engine import desk_alerts

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _hold_path(monkeypatch):
    """These pin the v6.2 hold path (shadow / human scenarios still use it). v6.2c-3's automatic template send has its own tests in
    tests/test_v62c3_budget_auto_send.py."""
    from engine import ai_negotiator
    monkeypatch.setattr(ai_negotiator, "AUTO_SEND_ON_BUDGET", False)


@pytest.fixture()
def alerts(monkeypatch):
    seen: list[tuple[str, str, str]] = []
    real = desk_alerts.emit

    def fake(kind, entity, body, *, deliver=None):
        if kind == "AI-BUDGET":
            if any(b == body for k, _e, b in seen if k == kind):
                return False
            seen.append((kind, entity, body))
            return True
        return real(kind, entity, body, deliver=deliver)
    monkeypatch.setattr(desk_alerts, "emit", fake)
    return seen


def test_a_budget_stop_queues_a_price_free_draft_and_one_alert_and_sends_nothing(ai, alerts):  # noqa: F811
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)       # the negotiator's daily share is spent
    api, io = setup(ai)
    out = run(ai, io)
    assert out.get("ai_budget_held") == 1
    items = ai.hub.an.load_approvals()["items"]
    assert len(items) == 1 and "$" not in (items[0].get("body") or items[0].get("draft") or "")
    assert io.sent == [] and api.calls == []
    assert len(alerts) == 1 and alerts[0][1] == f"reply held: {STREET}" and "approval queue" in alerts[0][2]
    # the same message read again: no second draft, no second alert
    run(ai, io, now=MON_10 + timedelta(minutes=3))
    assert len(ai.hub.an.load_approvals()["items"]) == 1 and len(alerts) == 1


def test_a_second_held_message_gets_its_own_alert(ai, alerts):  # noqa: F811
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "seed", 0.01, MON_10), 3.24)
    api, io = setup(ai)
    run(ai, io)
    io.mail[("pool3", "inbox")].append(inb(ai.hub, "Any news on this one?", uid=2, subject=f"Re: {STREET}",
                                          when=(MON_10 + timedelta(minutes=1)).astimezone(UTC)))
    run(ai, io, now=MON_10 + timedelta(minutes=2))
    assert len(alerts) == 2 and io.sent == []


def test_budget_report_shows_spend_by_group_and_reply_headroom(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    ac.settle(ac.reserve(ac.SONNET, "negotiator", "x", 0.01, MON_10), 0.40)
    ac.settle(ac.reserve(ac.SONNET, ac.SMS_REPLY_GROUP, "deal_research", 0.01, MON_10), 0.70)
    ac.settle(ac.reserve(ac.HAIKU, ac.SMS_REPLY_GROUP, ac.SMS_REPLY_JOB, 0.01, MON_10), 0.10)
    r = ac.budget_report(MON_10)
    by = r["spend_by_group"]
    assert set(by) >= {"negotiator", "brain", "disposition_research", "sms_replies"}
    assert by["negotiator"] == pytest.approx(0.40) and by["disposition_research"] == pytest.approx(0.70) and by["sms_replies"] == pytest.approx(0.10)
    assert r["reply_headroom_usd"] == pytest.approx(min(r["daily_cap_usd"] - r["today_usd"], ac.GROUP_DAILY_CAPS["negotiator"] - 0.40))
    lines = ac.budget_lines(MON_10)
    assert "reply headroom" in lines[0] and "disposition research" in lines[1]


def test_the_desk_digest_header_carries_the_ai_budget():
    from engine import digest_header
    assert any(name == "AI BUDGET" for name, _ in digest_header.SECTIONS)


def test_the_sms_path_alerts_once_when_the_budget_stops_every_model(monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    from engine import ai_budget_alert, sms_negotiator, text_rules
    calls, stuck = [], []
    monkeypatch.setattr(sms_negotiator.ac, "api_key", lambda: "test")
    monkeypatch.setattr(sms_negotiator, "STUCK_TEMPLATE_SEND", False)   # the alert path (v6.2c-4's template send: test_v62c4_stuck_sms.py)

    def budget(*_a, **_k):
        calls.append(1)
        raise ac.BudgetExceeded("daily cap reached", kind="daily_cap")
    monkeypatch.setattr(sms_negotiator.ac, "call", budget)
    monkeypatch.setattr(text_rules, "sms_stuck", lambda *a, **k: stuck.append(a))
    sent: list[tuple] = []
    monkeypatch.setattr(ai_budget_alert, "held", lambda street, **kw: sent.append((street, kw)) or True)
    reply = SimpleNamespace(options=[], counter=None, offer_price=None, terms=False, packet_email=False, confirm_booking=False,
                            request_booking=False, walkthrough_confirmed=False, emailed=False)
    out = sms_negotiator._choose(reply, [], {}, datetime(2026, 12, 9, 15, 0, tzinfo=UTC), inbound="Is the offer still good?",
                                 deal={"street": "14 Example Ave"})
    assert out is None and calls == [1]                          # budget: no second model, nothing to send
    assert len(sent) == 1 and sent[0][0] == "14 Example Ave" and sent[0][1]["channel"] == "text"
    assert stuck and "AI budget (daily_cap)" in stuck[0][2]


def test_headroom_matches_what_reserve_allows(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    room = ac.headroom("underwrite", now=MON_10)
    assert 0 < room < ac.DAILY_CAP_USD                                # the reply reserves are held back from other work
    ac.settle(ac.reserve(ac.SONNET, "underwrite", "x", room - 0.01, MON_10), room - 0.01)
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve(ac.SONNET, "underwrite", "x", 0.05, MON_10)
    assert ac.reserve(ac.SONNET, "negotiator", "x", 0.05, MON_10)   # replies still have their share
