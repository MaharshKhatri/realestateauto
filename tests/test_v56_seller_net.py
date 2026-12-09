"""v5.6 item 17: the seller's net ("needs to net 110k", "breaks even at 35k", "at least 165k") is stored once as seller_floor and never asked
again; floor <= ceiling -> [CALL-NOW] with the exact offer script; floor > ceiling -> one polite pass with a 21-day check-in."""
from datetime import datetime, timedelta, timezone

import pytest

from engine import deal_ledger, desk_state, seller_net
from test_v52_autonomous_sms import live, seller_deal  # noqa: F401 - fixture

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


@pytest.mark.parametrize("text, floor", [("Seller needs to net 110k", 110000), ("He breaks even at 35k", 35000),
                                         ("She wants at least 165k", 165000), ("We need at least 3 days notice", None)])
def test_the_net_phrases(text, floor):
    assert deal_ledger.facts(text).get("price_floor") == floor


def deal(floor, ceiling=120000):
    return {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "stage": "FLOOR_CONFIRMED", "agent_name": "Dana Rivers",
            "agent_phone": "6145550142", "underwriting": {"flip_max": ceiling}, "facts": {"price_floor": floor}}


def test_inside_the_ceiling_is_a_call_with_the_exact_script():
    d = deal(110000)
    out = seller_net.decide(d, NOW)
    assert out["kind"] == "call_now" and d["seller_floor"] == 110000
    assert out["script"].startswith('Say: "Hi Dana, this is Maharsh Khatri about 751 Sunbury Rd. Thanks for the seller\'s number. '
                                    "I can do $110,000 cash, as-is, a refundable deposit with a 10-business-day inspection, and close in 14-21 days.")
    assert "do not go above it" in out["script"]
    assert seller_net.decide(d, NOW)["kind"] == ""                      # once per floor


def test_above_the_ceiling_is_one_polite_pass_with_a_21_day_checkin():
    d = deal(165000)
    out = seller_net.decide(d, NOW)
    assert out == {"kind": "polite_pass", "text": seller_net.POLITE_PASS}
    assert "$" not in seller_net.POLITE_PASS and not any(ch.isdigit() for ch in seller_net.POLITE_PASS)
    assert d["checkin_at"] == (NOW + timedelta(days=21)).isoformat()
    assert seller_net.decide(d, NOW)["kind"] == ""


def test_the_call_alert_is_mailed_once(monkeypatch):
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, entity, body)) or True)
    d = deal(110000)
    seller_net.alert(d, seller_net.decide(d, NOW))
    assert sent[0][0] == "SELLER-NET-CALL" and desk_alerts.IMMEDIATE["SELLER-NET-CALL"] == "CALL-NOW"
    assert "6145550142" in sent[0][2] and "$110,000" in sent[0][2]


def test_sms_above_the_ceiling_gets_one_pass_and_never_the_net_question_again(live):  # noqa: F811
    key = seller_deal(facts={})
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][key]["underwriting"] = {"flip_max": 57000}
    live.inbound("Seller needs to net 90k.")
    assert live.sent[-1]["text"] == seller_net.POLITE_PASS
    row = deal_ledger.doc()["deals"][key]
    assert row["seller_floor"] == 90000 and row["checkin_at"]
    live.inbound("Any update? Seller is firm.")
    assert [r["text"] for r in live.sent].count(seller_net.POLITE_PASS) == 1  # one polite pass, ever
    assert all("net" not in r["text"] for r in live.sent)                   # never asks for the net again


def test_sms_inside_the_ceiling_raises_the_call(live, monkeypatch):  # noqa: F811
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append(kind) or True)
    key = seller_deal(facts={})
    live.inbound("He breaks even at 45k.")
    assert [k for k in sent if k != "SMS-REPLY"] == ["SELLER-NET-CALL"]          # v5.7: the text itself also reaches the operator
    assert "seller_net_alert_pending" not in deal_ledger.doc()["deals"][key]
