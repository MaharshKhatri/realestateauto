"""v5.8 item 2: buyer-first + the acceptance blasts (instant, 24 h, then list growth under 3 replies)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import acceptance_blast as ab, anthropic_dispo_brain as brain, deal_ledger as dl, desk_alerts, money_safety as ms

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("CEO_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(desk_alerts, "emit", lambda *a, **kw: True)
    calls = []

    def fake(key, now, *, accepted=False):
        calls.append((key, now, accepted))
        return fake.found
    fake.found = 2
    monkeypatch.setattr(brain, "dispatch_metro_buyer_blast", fake)
    return calls, fake


def _evidence_urls(n=4):
    return {k: f"https://example.org/{k}" for k in ("executed_contract_url", "title_evidence_url", "notice_contacts_evidence", "marketing_authority_url")}


def accepted_deal(**extra):
    from engine import deal_controls
    comps = [{"address": f"{i} Comp St", "zip": "45405", "sold_price": 200_000,
              "sale_date": (NOW - timedelta(days=30)).isoformat(), "source_url": f"https://example.org/comp{i}"} for i in range(1, 4)]
    key = dl.upsert("5 Example St", "OH", NOW, city="Dayton", zip="45405", agent_email="agent@example.com", last_cash_offer=80_000,
                    beds=3, contract_price=80_000, buyer_price=100_000,
                    underwriting={"flip_max": 100_000, "arv": 200_000, "rehab": 20_000, "comps": comps}, **extra)
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        deal = doc["deals"][key]
        deal["contract_executed"] = True
        deal["marketing_review"] = deal_controls.record_marketing_review(deal, {
            **{k: True for k in deal_controls.MARKETING_FLAGS}, **_evidence_urls(), "reviewer": "Test Reviewer",
            "cancel_before": (NOW + timedelta(days=14)).isoformat(),
            "buyer_costs_including_resale": 25_000, "assignment_costs": 1_000}, now=NOW)
        dl.apply_message(deal, who="agent@example.com", role="seller", text="We have a deal, the seller accepted your offer.",
                         message_id="<acc>", now=NOW)
    return key


def test_an_acceptance_blasts_at_once_then_at_24h_and_grows_the_list(desk):
    calls, _fake = desk
    key = accepted_deal()
    assert dl.doc()["deals"][key]["stage"] == "FLOOR_CONFIRMED"          # the accepted number is the floor: the metro gate opens
    ms.tick(NOW)
    assert [c[2] for c in calls] == [True]
    ms.tick(NOW + timedelta(hours=3))
    assert len(calls) == 1                                                # nothing new before 24 h
    ms.tick(NOW + timedelta(hours=24, minutes=1))
    assert len(calls) == 2
    deal = dl.doc()["deals"][key]
    assert deal["acceptance_second_blast_at"] and deal["metro_discovery_due"]   # 0 replies < 3: buyer-list growth for Dayton
    ms.tick(NOW + timedelta(hours=30))
    assert len(calls) == 2                                                # two blasts, ever


def test_three_buyer_replies_skip_the_list_growth(desk):
    key = accepted_deal()
    ms.tick(NOW)
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        for i in range(3):
            doc["deals"][key]["buyers"][f"b{i}@example.com"] = {"interested": True}
    ms.tick(NOW + timedelta(hours=25))
    assert "metro_discovery_due" not in dl.doc()["deals"][key]


def test_no_match_retries_hourly(desk):
    calls, fake = desk
    fake.found = 0
    accepted_deal()
    ms.tick(NOW)
    ms.tick(NOW + timedelta(minutes=20))
    assert len(calls) == 1
    fake.found = 1
    ms.tick(NOW + timedelta(minutes=61))
    assert len(calls) == 2


def test_the_accepted_gap_is_24h_and_the_ordinary_gap_stays_72h(monkeypatch):
    monkeypatch.setenv("METRO_BLAST_ENABLED", "1")
    deal = {"id": "d", "street": "5 Example St", "state": "OH", "stage": "FLOOR_CONFIRMED", "facts": {"price_floor": 80_000},
            "underwriting": {"flip_max": 100_000}, "metro_blast_last": NOW.isoformat(), "accepted_at": NOW.isoformat()}
    later = NOW + timedelta(hours=24)
    assert brain.metro_blast_block(deal, later, accepted=True) == ""
    assert brain.metro_blast_block(deal, later) == "blast_within_72h"
    assert brain.metro_blast_block(deal, NOW + timedelta(hours=5), accepted=True) == "blast_within_24h"


def test_the_teaser_never_carries_the_street_zip_agent_or_exact_price():
    deal = {"id": "d", "street": "5 Example St", "city": "Dayton", "state": "OH", "zip": "45405", "beds": 3, "baths": "1",
            "agent_email": "agent@example.com", "facts": {}}
    body = brain._metro_teaser(deal, 92_000, NOW, footer=False)
    assert "Example St" not in body and "45405" not in body and "agent@example.com" not in body and "92,000" not in body
    assert "$75K-$100K" in body


def test_written_seller_numbers_stay_under_the_confirmed_buyer_number_less_5k(monkeypatch):
    monkeypatch.setattr(dl, "BUYER_FIRST", True)
    expiry = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    deal = {"assignment_allowed": True, "assignment_authority_url": "https://example.org/assignment", "authority_expires_at": expiry,
            "assignment_costs": 0, "unrestricted_cash": 10_000, "emd_required": 0,
            "cash_source_url": "https://example.org/cash", "cash_expires_at": expiry,
            "buyers": {"b@example.com": {"anti_circumvention_confirmed": True, "committed_price": 100_000, "pof_verified": True,
                                         "pof_evidence_url": "https://example.org/pof", "commitment_message_id": "<pof>",
                                         "evidence_expires_at": expiry}}}
    assert dl.buyer_first_block(deal, 95_000) == ""
    assert dl.buyer_first_block(deal, 95_001) == "above_buyer_number_less_fee"
    assert dl.buyer_first_block({"buyers": {}}, 50_000) == "no_confirmed_buyer_number"
