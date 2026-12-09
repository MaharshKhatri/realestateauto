"""v5.6 item 19: "another cash offer", "multiple offers", "negotiating with a buyer" -> a priority-1 [CALL-NOW] plus a phone push, and the
message is never answered by e-mail or text alone."""
from datetime import datetime, timezone

import pytest

from engine import deal_ledger, deal_signals, push_notify
from test_v52_autonomous_sms import live, seller_deal  # noqa: F401 - fixture

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


@pytest.mark.parametrize("text, yes", [
    ("We have another cash offer at 60k.", True),
    ("There are multiple offers, highest and best by Friday.", True),
    ("The seller is negotiating with a buyer right now.", True),
    ("No other offers yet, still available.", False),
    ("Can you make an offer?", False),
])
def test_detection(text, yes):
    assert deal_signals.is_competing(text) is yes


def test_priority_1_call_and_a_push(monkeypatch):
    sent, pushes = [], []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, body)) or True)
    monkeypatch.setattr(push_notify, "send_push", lambda *a, **k: pushes.append((a, k)) or True)
    deal = {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "agent_phone": "6145550142"}
    assert deal_signals.observe(deal, "We have another cash offer.", NOW, "<m1>")["competing"] and deal["priority"] == 0
    deal_signals.competing_alert(deal)
    kind, body = sent[0]
    assert kind == "COMPETING-OFFER" and desk_alerts.IMMEDIATE[kind] == "CALL-NOW" and body.startswith("PRIORITY 1.")
    assert "Do not answer by e-mail or text alone" in body
    assert pushes and pushes[0][1]["priority"] == "high" and pushes[0][1]["category"] == "call_required"


def test_sms_competing_offer_is_held_for_the_call(live, monkeypatch):  # noqa: F811
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append(kind) or True)
    monkeypatch.setattr(push_notify, "send_push", lambda *a, **k: True)
    key = seller_deal()
    before = len(live.sent)
    live.inbound("Heads up, we have multiple offers. Highest and best by Friday.")
    assert len(live.sent) == before                                          # nothing answered by text alone
    assert "COMPETING-OFFER" in sent and deal_ledger.doc()["deals"][key].get("competing_offer_at")
