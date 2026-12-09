"""v5.6 item 1: a metro buyer blast fires only at FLOOR_CONFIRMED or later, with the seller floor at or under our ceiling,
at most once per deal per 72 hours, and never from an SMS reply, a portal e-mail or an offer letter."""
import inspect
from datetime import timedelta

import pytest

from engine import anthropic_dispo_brain as brain, deal_ledger, desk_inbound, offer_letter, sms_negotiator
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW, live, seller_deal  # noqa: F401 - fixtures


@pytest.fixture
def buyers(hub, live, monkeypatch):  # noqa: F811
    monkeypatch.setenv("METRO_BLAST_ENABLED", "1")
    monkeypatch.setattr(hub.na, "load_partner_queue", lambda: [])
    monkeypatch.setattr(hub.na, "suppression_reason", lambda *_: "")
    people = [{"email": f"buyer{i}@example.test", "name": f"Cash Buyer {i}", "market": "Columbus OH",
               "max_price": 175000, "email_verdict": "SAFE_TO_EMAIL"} for i in range(3)]
    monkeypatch.setattr(brain, "registry", lambda: people)
    return people


def deal(stage="FLOOR_CONFIRMED", floor=120000, ceiling=160000):
    facts = {"occupancy": "vacant"}
    if floor:
        facts["price_floor"] = floor
    return deal_ledger.upsert("751 Sunbury Rd", "OH", NOW, city="Columbus", zip="43219", ask=125000, facts=facts,
                              stage=stage, agent_email="agent@example.test", underwriting={"flip_max": ceiling})


@pytest.mark.parametrize("stage", ["INQUIRY", "CONDITION_KNOWN"])
def test_no_blast_before_the_floor_is_confirmed(buyers, stage):
    key = deal(stage=stage)
    assert brain.metro_blast_block(deal_ledger.doc()["deals"][key], NOW) == "stage_before_floor_confirmed"
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 0


def test_no_blast_without_a_floor_or_with_a_floor_above_our_ceiling(buyers):
    key = deal(floor=None)
    assert brain.metro_blast_block(deal_ledger.doc()["deals"][key], NOW) == "no_seller_floor"
    key = deal(floor=170000, ceiling=160000)
    assert brain.metro_blast_block(deal_ledger.doc()["deals"][key], NOW) == "seller_floor_above_ceiling"
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 0


@pytest.mark.parametrize("stage", ["FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "BUYER_MATCHED", "WALKTHROUGH_BOOKED", "UNDER_CONTRACT"])
def test_blast_at_floor_confirmed_or_later(buyers, stage):
    key = deal(stage=stage)
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 3


@pytest.mark.parametrize("stage", ["DEAD", "ASSIGNED_CLOSED"])
def test_never_on_a_dead_or_closed_deal(buyers, stage):
    key = deal(stage=stage)
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 0


def test_one_blast_per_deal_per_72_hours(buyers, monkeypatch):
    key = deal()
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 3
    buyers.append({"email": "late@example.test", "market": "Columbus OH", "max_price": 175000, "email_verdict": "SAFE_TO_EMAIL"})
    assert brain.metro_blast_block(deal_ledger.doc()["deals"][key], NOW + timedelta(hours=71)) == "blast_within_72h"
    assert brain.dispatch_metro_buyer_blast(key, NOW + timedelta(hours=71)) == 0
    assert brain.dispatch_metro_buyer_blast(key, NOW + timedelta(hours=73)) == 1


def test_sms_portal_and_offer_letter_paths_never_start_a_blast():
    for module in (sms_negotiator, desk_inbound, offer_letter):
        assert "dispatch_metro_buyer_blast" not in inspect.getsource(module), module.__name__


def test_seller_sms_on_a_floor_confirmed_deal_stages_no_metro_pitch(buyers, live, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(brain, "dispatch_metro_buyer_blast", lambda *a: calls.append(a) or 0)
    key = seller_deal(facts={"price_floor": 50000})
    live.inbound("Seller needs $50,000 and it is vacant.")
    assert calls == []
    assert not any(a.get("kind") == "metro_pitch" for a in deal_ledger.doc()["deals"][key].get("actions", {}).values())
