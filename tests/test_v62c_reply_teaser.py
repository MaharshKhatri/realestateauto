"""v6.2c-2 item 3 (operator 2026-12-10): when a listing agent replies, the top 10 matched buyers get a no-address teaser (city, beds / baths,
a $25K band) once per deal; Michigan / Alabama get the buy-box question only. Buyers never see a street, ZIP, agent or exact price."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest

from engine import anthropic_dispo_brain as brain
from engine import deal_ledger, desk_state, reply_teasers
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture


@pytest.fixture
def people(hub, live, monkeypatch):  # noqa: F811
    monkeypatch.setenv("METRO_BLAST_ENABLED", "1")
    monkeypatch.setattr(hub.na, "load_partner_queue", lambda: [])
    monkeypatch.setattr(hub.na, "suppression_reason", lambda *_: "")
    rows = [{"email": f"buyer{i}@example.test", "name": f"Cash Buyer {i}", "market": "Columbus OH", "max_price": 400000,
             "email_verdict": "SAFE_TO_EMAIL"} for i in range(14)]
    monkeypatch.setattr(brain, "registry", lambda: rows)
    return rows


def make(state="OH", city="Columbus", zip_code="43219", replied=True, **extra):
    key = deal_ledger.upsert("14 Example Rd", state, NOW, city=city, zip=zip_code, ask=125000, beds=3, baths=1.5,
                             facts={"occupancy": "vacant"}, stage="INQUIRY", agent_email="agent@brokerage.example.com",
                             underwriting={"flip_max": 160000}, **extra)
    if replied:
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            doc["deals"][key]["last_seller_at"] = NOW.isoformat()
    return key


def pitches(key):
    return [a for a in deal_ledger.doc()["deals"][key].get("actions", {}).values() if a["kind"] == "metro_pitch"]


def test_an_agent_reply_stages_the_teaser_to_the_top_ten_buyers_once(people):
    key = make()
    assert reply_teasers.tick(NOW) == 10
    rows = pitches(key)
    assert len(rows) == 10 and {r["to"] for r in rows} <= {p["email"] for p in people}
    body = rows[0]["body"]
    assert "Columbus, OH" in body and "3 beds" in body and "1.5 baths" in body and re.search(r"\$\d+K-\$\d+K range", body)
    for secret in ("14 Example", "43219", "agent@brokerage", "brokerage.example.com"):
        assert secret not in body and secret not in rows[0]["subject"]
    assert not re.search(r"\$\d{1,3},\d{3}", body)                     # never an exact price
    assert reply_teasers.tick(NOW + timedelta(hours=1)) == 0 and len(pitches(key)) == 10    # once per deal


def test_no_reply_no_teaser_and_dead_or_no_assignment_deals_get_none(people):
    make(replied=False)
    assert reply_teasers.tick(NOW) == 0
    key = make()
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][key]["no_assignment"] = True
    assert reply_teasers.tick(NOW) == 0


@pytest.mark.parametrize(("state", "city", "zip_code"), [("MI", "Detroit", "48205"), ("AL", "Birmingham", "35206")])
def test_michigan_and_alabama_get_the_buy_box_question_only(people, monkeypatch, state, city, zip_code):
    for p in people:
        p["market"] = f"{city} {state}"
    key = make(state=state, city=city, zip_code=zip_code)
    reply_teasers.tick(NOW)
    rows = pitches(key)
    assert rows
    body = rows[0]["body"]
    assert "buy box" in body and "beds" not in body and zip_code not in body and "14 Example" not in body
    if state == "MI":
        assert "$" not in body                                          # Michigan: no price in buyer marketing


def test_a_blocked_state_gets_nothing(people):
    for p in people:
        p["market"] = "Philadelphia PA"
    make(state="PA", city="Philadelphia", zip_code="19104")
    assert reply_teasers.tick(NOW) == 0


def test_the_on_reply_pitch_never_carries_the_zip():
    import inspect
    src = inspect.getsource(brain.pitch)
    assert "ZIP {deal.get('zip')}" not in src and "{deal.get('zip')}" not in src
