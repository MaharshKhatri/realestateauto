"""v7.0e (2026-12-11): live seller negotiations in two metros showed no buyer priority because only hunting / contract / recent deals counted
and hand-seeded ledger rows had no city (or a suburb's). Every metro with an open offer, counter or negotiation now gets the priority buyer
round, and the metros we pull sellers in that are short of buyers get a lower-priority round. Invented streets only."""
from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from engine import buyer_targets as bt

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 15, tzinfo=UTC)


def deal(**kw):
    base = {"street": "14 Example Ave", "state": "OH", "city": "Dayton", "zip": "45404", "stage": "INQUIRY", "facts": {}, "buyers": {}}
    base.update(kw)
    return base


def ago(days):
    return (NOW - timedelta(days=days)).isoformat()


def test_open_offers_counters_and_conversations_are_negotiations():
    assert bt.negotiating(deal(last_cash_offer=74500), NOW)
    assert bt.negotiating(deal(facts={"price_floor": 90000}), NOW)
    assert bt.negotiating(deal(rejected_offers={"m1": 60000}), NOW)
    assert bt.negotiating(deal(stage="CONDITION_KNOWN", last_seller_at=ago(30)), NOW)
    assert not bt.negotiating(deal(stage="CONDITION_KNOWN", last_seller_at=ago(60)), NOW)
    assert not bt.negotiating(deal(last_seller_at=ago(2)), NOW)                      # a bare INQUIRY reply is not a negotiation
    assert not bt.negotiating(deal(stage="DEAD", last_cash_offer=74500), NOW)


def test_a_30_day_old_conversation_now_counts_as_active():
    d = deal(stage="CONDITION_KNOWN", last_seller_at=ago(30))
    assert bt.active(d, NOW)
    bt.NEGOTIATION_SIGNALS = False
    try:
        assert not bt.active(d, NOW)
    finally:
        bt.NEGOTIATION_SIGNALS = True


def test_suburb_and_cityless_deals_group_under_the_pilot_market(monkeypatch):
    deals = {"a": deal(city="Sampletown", last_cash_offer=70000), "b": deal(street="9 Sample Rd", city="", zip="", facts={"price_floor": 1})}
    monkeypatch.setattr(bt, "queue_places", lambda now=None: {("9 sample rd", "OH"): {"city": "Akron", "zip": "44305", "market": ""}})
    rows = bt.metros(NOW, {k: bt.with_place(v, bt.queue_places()) for k, v in deals.items()}, [])
    names = {r["metro"]: r for r in rows}
    assert set(names) == {"Dayton", "Akron"}
    assert names["Dayton"]["negotiating"] == ["a"] and names["Akron"]["negotiating"] == ["b"]
    monkeypatch.setattr(bt, "METRO_BY_MARKET", False)
    assert {r["metro"] for r in bt.metros(NOW, {"a": deals["a"]}, [])} == {"Sampletown"}


def test_priority_includes_open_negotiations_not_only_hunts(monkeypatch):
    from engine import deal_ledger
    ledger = {"d1": deal(last_cash_offer=74500),
              "d2": deal(street="22 Sample Pike", zip="45404", stage="CONDITION_KNOWN", last_seller_at=ago(25)),
              "k1": deal(street="3 Example Ct", city="Akron", zip="44305", facts={"price_floor": 80000}),
              "c1": deal(street="5 Example Way", city="Columbus", zip="43206", status="BUYER_HUNT", accepted_at=ago(1))}
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": ledger})
    buyers = [{"email": f"b{i}@example.com", "market": "Columbus, OH"} for i in range(3)]
    buyers += [{"email": f"d{i}@example.com", "market": "Dayton, OH"} for i in range(4)]
    monkeypatch.setattr(bt, "registry", lambda: buyers)
    monkeypatch.setattr(bt, "queue_places", lambda now=None: {})
    monkeypatch.setattr(bt, "approval_deals", lambda now, places=None, items=None: {})
    bt._MEMO.clear()
    rows = bt.priority_metros(NOW, fresh=True)
    assert [r["metro"] for r in rows] == ["Columbus", "Akron", "Dayton"]          # hunting first, then fewest buyers
    assert sorted(rows[2]["negotiating"]) == ["d1", "d2"] and rows[1]["have"] == 0
    assert bt.priority_metro_names(NOW) == {"columbus", "akron", "dayton"}


def test_pending_seller_replies_in_the_approval_queue_count():
    items = [{"status": "pending", "track": "deal", "scenario": "PRICE_FLOOR", "street": "14 Example Ave", "state": "OH", "date": ago(1)},
             {"status": "pending", "track": "partner", "scenario": "BUYER_REPLY", "street": "1 X St", "state": "OH", "date": ago(1)},
             {"status": "pending", "track": "deal", "scenario": "OPT_OUT", "street": "2 X St", "state": "OH", "date": ago(1)},
             {"status": "sent", "track": "deal", "scenario": "AMBIGUOUS", "street": "3 X St", "state": "OH", "date": ago(1)},
             {"status": "pending", "track": "deal", "scenario": "AMBIGUOUS", "street": "4 X St", "state": "OH", "date": ago(20)}]
    places = {("14 example ave", "OH"): {"city": "Dayton", "zip": "45404", "market": ""}}
    out = bt.approval_deals(NOW, places, items)
    assert list(out.values())[0]["city"] == "Dayton" and len(out) == 1
    rows = bt.metros(NOW, out, [])
    assert rows[0]["metro"] == "Dayton" and rows[0]["negotiating"]


def test_seller_sourcing_metros_are_the_short_ones_we_pull_sellers_in():
    queue = [{"street": f"{i} Example Ave", "state": "OH", "city": "Akron", "zip": "44305", "status": "queued"} for i in range(3)]
    queue += [{"street": "1 Example Blvd", "state": "OH", "city": "Toledo", "zip": "43605", "status": "queued"},
              {"street": "7 Example Dr", "state": "OH", "city": "Columbus", "zip": "43206", "status": "sent"},
              {"street": "8 Example Dr", "state": "OH", "city": "Cincinnati", "zip": "45205", "status": "queued", "track": "partner"}]
    sends = [{"street": "7 Example Dr", "state": "OH", "status": "sent", "timestamp": ago(2)},
             {"street": "7 Example Dr", "state": "OH", "status": "sent", "timestamp": ago(40)}]
    buyers = [{"email": f"t{i}@example.com", "market": "Toledo, OH"} for i in range(10)]
    rows = bt.seller_sourcing_metros(NOW, buyers=buyers, queue=queue, sends=sends)
    assert [r["metro"] for r in rows] == ["Akron", "Columbus"]                    # Toledo has 10 buyers; partner items never count
    assert rows[0]["queued"] == 3 and rows[1]["sent"] == 1
    assert [r["metro"] for r in bt.seller_sourcing_metros(NOW, buyers=buyers, queue=queue, sends=sends, exclude={"akron"})] == ["Columbus"]


@pytest.fixture
def co(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    mod = importlib.import_module("capacity_orchestrator")
    monkeypatch.setattr(mod, "SOURCING_ROUND", True)
    return mod


def test_sourcing_pick_rotates_the_rest(co, monkeypatch):
    rows = [{"metro": m} for m in ("Akron", "Toledo", "Canton", "Flint", "Gary")]
    monkeypatch.setattr(co, "SOURCING_METROS", 3)
    picks = {tuple(co.sourcing_pick(rows, NOW.replace(hour=h))) for h in range(4)}
    assert all(p[0] == "akron" and len(p) == 3 for p in picks) and len(picks) == 4


def test_the_orchestrator_runs_priority_then_a_lower_sourcing_round_hourly(co, monkeypatch, tmp_path):
    runs: list[list[str]] = []
    monkeypatch.setattr(co, "_run", lambda args, seconds: runs.append(args) or {"exit": 0})
    monkeypatch.setattr(co, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(co, "metro_shortfall", lambda now: [])
    monkeypatch.setattr(co, "priority_shortfall", lambda now: [{"metro": "Dayton", "state": "OH", "have": 4, "deals": ["d1"],
                                                                 "negotiating": ["d1"], "hunting": []}])
    seen: list[set[str]] = []
    monkeypatch.setattr(co, "sourcing_shortfall", lambda now, exclude: seen.append(set(exclude)) or [
        {"metro": "Akron", "state": "OH", "have": 0, "queued": 3, "sent": 0}])
    monkeypatch.setattr(co, "eligible_now", lambda now, target: 10_000)
    monkeypatch.setattr(co, "partners_now", lambda now, target=None: 10_000)
    monkeypatch.setattr(co, "verifier_credits", lambda: {})
    from engine import sms_transport, supply
    monkeypatch.setattr(sms_transport, "mode", lambda: "off")
    monkeypatch.setattr(supply, "alarm", lambda *a, **k: None)
    # The daily Detroit leaderboard sync fetches ArcGIS parcel sales. Stub that boundary (no real request, no backoff
    # sleep) and keep the assertion that the orchestrator records its result and only runs it once a day.
    eb = importlib.import_module("enrich_buyers")
    leaderboard_calls: list[datetime] = []
    monkeypatch.setattr(eb, "sync_detroit_leaderboard_buyers",
                        lambda now, limit=30: leaderboard_calls.append(now) or {"added": 0, "source": "stub"})
    now = datetime(2026, 12, 11, 11, tzinfo=co.ET)
    out = co.tick(now)
    markets = [r[r.index("--markets") + 1:r.index("--json")] for r in runs if "--markets" in r]
    assert markets == [["dayton"], ["akron"]]                                     # priority even with no other shortfall, then sourcing
    assert seen == [{"dayton"}] and out["priority_metros"][0]["negotiating"] == ["d1"]
    assert out["detroit_leaderboard"] == {"added": 0, "source": "stub"}             # stubbed boundary, recorded, no network
    runs.clear()
    co.tick(now + timedelta(minutes=10))                                          # sourcing waits an hour; priority runs every cycle
    assert [r[r.index("--markets") + 1:r.index("--json")] for r in runs if "--markets" in r] == [["dayton"]]
    runs.clear()
    co.tick(now + timedelta(minutes=70))
    assert [r[r.index("--markets") + 1:r.index("--json")] for r in runs if "--markets" in r] == [["dayton"], ["akron"]]
    assert len(leaderboard_calls) == 1                                            # the daily leaderboard sync is once a day
