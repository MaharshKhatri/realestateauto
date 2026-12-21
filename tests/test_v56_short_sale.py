"""v5.6 item 18: short sales. "short sale", "lender approval", "last approval was X" -> tagged SHORT_SALE, the approval kept, no written
number under it (none before one is known), and one [CALL-NOW] asking for the lowest approved number."""
from datetime import datetime, timezone

import pytest

from engine import deal_ledger, deal_signals, desk_state, offer_letter
from test_v52_autonomous_sms import live, seller_deal  # noqa: F401 - fixture

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
BUYER = {"b@fundco.example.test": {"anti_circumvention_confirmed": True, "committed_price": 200000,
                                    "pof_verified": True, "commitment_message_id": "msg-1",
                                    "pof_evidence_url": "https://example.org/pof",
                                    "evidence_expires_at": "2030-01-01T00:00:00+00:00"}}
EVIDENCE = {"assignment_allowed": True, "assignment_costs": 0, "unrestricted_cash": 0, "emd_required": 0,
            "assignment_authority_url": "https://example.org/assignment", "authority_expires_at": "2030-01-01T00:00:00+00:00",
            "cash_source_url": "https://example.org/cash", "cash_expires_at": "2030-01-01T00:00:00+00:00"}


@pytest.mark.parametrize("text, short, approval", [
    ("It's a short sale, the lender approval is still pending.", True, 0),
    ("Short sale. Last approval was 185k.", True, 185000),
    ("The bank approved $150,000 last month.", True, 150000),
    ("Lender approval needed by 12/15.", True, 0),
    ("This is not a short sale, the seller owns it free and clear.", False, 0),
    ("Short Sale: No", False, 0),
])
def test_detection(text, short, approval):
    assert deal_signals.is_short_sale(text) is short
    if short:
        assert deal_signals.approval_amount(text) == approval


def test_tagged_and_never_under_the_approval():
    deal = {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "underwriting": {"flip_max": 220000}, "buyers": BUYER, **EVIDENCE}
    out = deal_signals.observe(deal, "Short sale. Last approval was 185k.", NOW)
    assert out["short_sale"] and out["approval"] == 185000 and "SHORT_SALE" in deal["tags"]
    ask = "Please send your written offer."
    assert offer_letter.ineligible_reason(deal, ask, 180000) == "below_short_sale_approval"
    assert offer_letter.eligible(deal, ask, 190000)
    early = {"id": "d2", "underwriting": {"flip_max": 220000}, "buyers": BUYER, **EVIDENCE}
    deal_signals.observe(early, "It's a short sale.", NOW)
    assert offer_letter.ineligible_reason(early, ask, 190000) == "short_sale_no_approval"


def test_the_call_alert_asks_for_the_lowest_approved_number(monkeypatch):
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, body)) or True)
    deal = {"id": "d1", "street": "751 Sunbury Rd", "state": "OH", "agent_phone": "6145550142"}
    deal_signals.observe(deal, "Short sale. Last approval was 185k.", NOW)
    deal_signals.short_sale_alert(deal)
    kind, body = sent[0]
    assert kind == "SHORT-SALE-CALL" and desk_alerts.IMMEDIATE[kind] == "CALL-NOW"
    assert "what is the lowest number the lender has approved" in body and "$185,000. Never offer under it." in body


def test_sms_short_sale_gets_the_approval_question_and_one_alert(live, monkeypatch):  # noqa: F811
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append(kind) or True)
    key = seller_deal()
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][key]["buyers"] = BUYER
    live.inbound("It's a short sale, the seller needs 45k. What's your offer?")
    assert "lowest number the lender has approved" in live.sent[-1]["text"] and "$" not in live.sent[-1]["text"]
    assert sent.count("SHORT-SALE-CALL") == 1 and "SHORT_SALE" in deal_ledger.doc()["deals"][key]["tags"]
