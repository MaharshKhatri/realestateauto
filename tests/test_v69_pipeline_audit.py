"""v6.9 (2026-12-11 audit): evidence-graded ceilings, buyer-first by evidence, comps backfill, EMD budget, deadline-aware dispo ladder."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from engine import buyer_first, ceiling_evidence, deal_ledger, desk_state, dispo_ladder, emd_tracker, offer_ladder, written_offer

ET = ZoneInfo("America/New_York")


def guess_deal(**extra):
    deal = {"id": "d1", "street": "14 Example St", "city": "Sampleton", "state": "OH", "zip": "45200", "ask": 100_000,
            "underwriting": {"flex_buyer_max": 80_000, "arv": None}}
    deal.update(extra)
    return deal


def comps_deal(**extra):
    deal = guess_deal(underwriting={"arv": 150_000, "rehab": 30_000, "flip_max": 75_000, "flex_buyer_max": 75_000,
                                    "comps": [{"p": 1}, {"p": 2}, {"p": 3}], "ceiling_evidence": "comps"})
    deal.update(extra)
    return deal


# --- ceiling evidence ------------------------------------------------------------------------------------------------------------
def test_levels_strongest_first():
    assert ceiling_evidence.level(guess_deal()) == "ask_guess"
    assert ceiling_evidence.level(comps_deal()) == "comps"
    assert ceiling_evidence.level(guess_deal(operator_ceiling=70_000)) == "operator"
    assert ceiling_evidence.level(guess_deal(buyers={"b@x.com": {"committed_price": 90_000}})) == "buyer_bid"
    rec = guess_deal(underwriting={"arv": 150_000, "flip_max": 70_000})
    assert ceiling_evidence.level(rec) == "record_arv"
    assert ceiling_evidence.level({}) == "none"
    assert ceiling_evidence.weak(guess_deal()) and not ceiling_evidence.weak(comps_deal())


def test_cap_only_touches_ask_guesses(monkeypatch):
    assert ceiling_evidence.cap(guess_deal(), 80_000) == 75_000
    assert ceiling_evidence.cap(comps_deal(), 80_000) == 80_000
    monkeypatch.setenv("ASK_GUESS_BUYER_MAX_PCT", "0.99")              # clamped to 0.85
    assert ceiling_evidence.cap(guess_deal(), 90_000) == 85_000


def test_offer_ladder_caps_an_ask_guess():
    ladder = offer_ladder.compute(guess_deal(), key="d1")
    assert ladder.buyer_max == 75_000 and ladder.sources.get("ask_guess_cap") == 75_000
    assert ladder.ceiling == 70_000
    full = offer_ladder.compute(comps_deal(), key="d2")
    assert "ask_guess_cap" not in full.sources


def test_offer_ladder_cap_off_restores_v68(monkeypatch):
    monkeypatch.setattr(offer_ladder, "EVIDENCE_CAP", False)
    assert offer_ladder.compute(guess_deal(), key="d3").buyer_max == 80_000


# --- buyer-first by evidence ---------------------------------------------------------------------------------------------------
def test_buyer_first_evidence_mode(monkeypatch):
    # v8.3.0: comps and a deep metro no longer substitute for a funded, committed buyer.
    monkeypatch.setattr(deal_ledger, "BUYER_FIRST", True)
    monkeypatch.setattr(buyer_first, "metro_real_buyers", lambda deal: 6)
    assert deal_ledger.buyer_first_block(comps_deal(), 60_000) == "no_confirmed_buyer_number"
    assert deal_ledger.buyer_first_block(guess_deal(), 60_000) == "no_confirmed_buyer_number"
    monkeypatch.setattr(buyer_first, "metro_real_buyers", lambda deal: 4)
    assert deal_ledger.buyer_first_block(comps_deal(), 60_000) == "no_confirmed_buyer_number"
    monkeypatch.setattr(buyer_first, "metro_real_buyers", lambda deal: 9)
    monkeypatch.setenv("BUYER_FIRST_MODE", "strict")
    assert deal_ledger.buyer_first_block(comps_deal(), 60_000) == "no_confirmed_buyer_number"


def test_buyer_first_evidence_fails_closed(monkeypatch):
    monkeypatch.setattr(deal_ledger, "BUYER_FIRST", True)

    def boom(deal):
        raise RuntimeError("registry")
    monkeypatch.setattr(buyer_first, "metro_real_buyers", boom)
    assert deal_ledger.buyer_first_block(comps_deal(), 60_000) == "no_confirmed_buyer_number"


def test_committed_buyer_still_governs(monkeypatch):
    monkeypatch.setattr(deal_ledger, "BUYER_FIRST", True)
    monkeypatch.setattr(buyer_first, "metro_real_buyers", lambda deal: 9)
    deal = comps_deal(buyers={"b@x.com": {"anti_circumvention_confirmed": True, "committed_price": 70_000}})
    assert deal_ledger.buyer_first_block(deal, 66_000) == "above_buyer_number_less_fee"


def test_metro_real_buyers_counts_registry_and_deal(monkeypatch):
    from engine import buyer_targets
    buyer_first._METRO_MEMO.clear()
    reg = [{"email": "a@x.com", "market": "Sampleton, OH", "buy_box": "1-4 family"},
           {"email": "b@x.com", "market": "Sampleton OH", "last_purchase": "2026-10-01"},
           {"email": "c@x.com", "market": "Elsewhere", "buy_box": "x"},
           {"email": "d@x.com", "market": "Sampleton"}]                 # no evidence: not real
    monkeypatch.setattr(buyer_targets, "registry", lambda: reg)
    monkeypatch.setattr(buyer_first, "real_buyer", lambda b: bool(b.get("buy_box") or b.get("last_purchase")))
    deal = guess_deal(buyers={"e@x.com": {"qualified": True}, "a@x.com": {"qualified": True}})
    assert buyer_first.metro_real_buyers(deal) == 3


# --- underwriting stamp + comps backfill -------------------------------------------------------------------------------------
def test_underwriting_stamps_the_evidence():
    from engine import deal_underwriting
    out = deal_underwriting.underwrite({"ask": 100_000, "state": "OH"}, [], None, datetime(2026, 12, 11, tzinfo=timezone.utc))
    assert out.get("ceiling_evidence") == "ask_guess"


def test_written_offer_starts_on_a_guess_but_not_on_comps(monkeypatch):
    launched = []
    monkeypatch.setattr(written_offer, "LAUNCH", launched.append)
    now = datetime(2026, 12, 11, 14, tzinfo=timezone.utc)
    assert written_offer.start(guess_deal(id="g1"), now, reason="backfill") is True
    assert written_offer.start(comps_deal(id="c1"), now) is False
    assert launched == ["g1"]
    assert written_offer._jobs()["g1"]["reason"] == "backfill"


def test_backfill_pass_limits_and_skips_cold(monkeypatch):
    now = datetime(2026, 12, 11, 15, tzinfo=timezone.utc)
    deals = {f"w{i}": guess_deal(id=f"w{i}", last_seller_at=(now - timedelta(days=1)).isoformat()) for i in range(5)}
    deals["cold"] = guess_deal(id="cold", last_seller_at=(now - timedelta(days=30)).isoformat())
    deals["dead"] = guess_deal(id="dead", stage="DEAD", last_seller_at=now.isoformat())
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": deals})
    started = []
    monkeypatch.setattr(written_offer, "start", lambda deal, now, reason="request": started.append((deal["id"], reason)) or True)
    assert dispo_ladder.backfill_pass(now) == dispo_ladder.BACKFILL_PER_RUN
    assert all(r == "backfill" for _, r in started) and not {"cold", "dead"} & {d for d, _ in started}


# --- EMD -----------------------------------------------------------------------------------------------------------------------
def test_emd_pool_respects_the_cap_env(monkeypatch):
    monkeypatch.setenv("EMD_CAP_USD", "883")
    data = {"active_escrows": [{"amount": 500}], "emd_pool_cap": 1250, "starting_capital": 1500}
    assert emd_tracker.available(data) == 383


def test_inspection_clock_prints_the_real_emd():
    import inspect
    src = inspect.getsource(buyer_first.inspection_clock)
    assert "--amount 1000" not in src and "--amount {emd}" in src


# --- dispo ladder --------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("days,expected", [(None, 105_000), (9, 105_000), (7, 105_000), (6, 101_500), (5, 101_500),
                                           (4, 98_000), (3, 98_000), (2, 95_000), (0, 95_000)])
def test_price_for_steps_down_to_the_floor(days, expected):
    assert dispo_ladder.price_for(105_000, 95_000, days) == expected


def test_price_for_never_below_floor():
    assert dispo_ladder.price_for(90_000, 95_000, 9) == 95_000


def _ledger(deals):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"].clear()
        doc["deals"].update(deals)


def contract_deal(accepted_at, **extra):
    d = {"id": "h1", "street": "14 Example St", "city": "Sampleton", "state": "OH", "zip": "45200", "stage": "UNDER_CONTRACT",
         "accepted_at": accepted_at, "contract_price": 95_000,
         "buyers": {"conf@x.com": {"name": "Pat Buyer", "anti_circumvention_confirmed": True},
                    "cold@x.com": {"name": "Lee Cold"}}}
    d.update(extra)
    return d


def test_ladder_steps_monotonically_and_alerts_once(monkeypatch):
    from engine import buyer_shortlist, desk_alerts, priority_directives
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body: alerts.append((kind, entity, body)))
    monkeypatch.setattr(buyer_shortlist, "marketing", lambda deal: "allowed")
    monkeypatch.setattr(buyer_first, "coverage", lambda *a: {"real": 3, "contacted": 3, "replied": 1})
    monkeypatch.setattr(priority_directives, "upsert", lambda *a, **k: None)
    accepted = datetime(2026, 12, 1, 12, tzinfo=ET)
    _ledger({"h1": contract_deal(accepted.isoformat())})
    early = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
    dispo_ladder.tick(early)
    row = deal_ledger.doc()["deals"]["h1"]
    assert row["dispo_ladder"]["price"] == 105_000 and not alerts
    late = datetime(2026, 12, 10, 15, tzinfo=timezone.utc)           # 4 business days before the Dec 15 5 PM deadline
    out = dispo_ladder.tick(late)
    row = deal_ledger.doc()["deals"]["h1"]
    assert out["stepped"] == 1 and row["dispo_ladder"]["price"] < 105_000 and row["buyer_price"] == row["dispo_ladder"]["price"]
    updates = [a for a in row["actions"].values() if a["kind"] == "price_update"]
    assert [a["to"] for a in updates] == ["conf@x.com"]               # only a buyer who confirmed sees the number
    assert "Hi Pat," in updates[0]["body"]
    assert [a[0] for a in alerts] == ["DEAL-AT-RISK"]
    dispo_ladder.tick(late)                                           # same step: no second alert, no second note
    assert len(alerts) == 1
    assert len([a for a in deal_ledger.doc()["deals"]["h1"]["actions"].values() if a["kind"] == "price_update"]) == 1
    earlier = datetime(2026, 12, 3, 15, tzinfo=timezone.utc)          # the clock never moves the price back up
    dispo_ladder.tick(earlier)
    assert deal_ledger.doc()["deals"]["h1"]["dispo_ladder"]["price"] == row["dispo_ladder"]["price"]


def test_no_price_note_in_buy_box_only_states(monkeypatch):
    from engine import buyer_shortlist, desk_alerts, priority_directives
    monkeypatch.setattr(desk_alerts, "emit", lambda *a: None)
    monkeypatch.setattr(buyer_shortlist, "marketing", lambda deal: "buy_box_only")
    monkeypatch.setattr(buyer_first, "coverage", lambda *a: {})
    monkeypatch.setattr(priority_directives, "upsert", lambda *a, **k: None)
    _ledger({"h1": contract_deal(datetime(2026, 12, 1, 12, tzinfo=ET).isoformat(), state="MI")})
    dispo_ladder.tick(datetime(2026, 12, 2, 15, tzinfo=timezone.utc))
    dispo_ladder.tick(datetime(2026, 12, 11, 15, tzinfo=timezone.utc))
    assert not [a for a in (deal_ledger.doc()["deals"]["h1"].get("actions") or {}).values() if a["kind"] == "price_update"]


def test_committed_deal_is_left_alone(monkeypatch):
    from engine import desk_alerts
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda *a: alerts.append(a))
    deal = contract_deal(datetime(2026, 12, 1, 12, tzinfo=ET).isoformat())
    deal["buyers"]["conf@x.com"]["committed_price"] = 104_000
    _ledger({"h1": deal})
    assert dispo_ladder.tick(datetime(2026, 12, 11, 15, tzinfo=timezone.utc)).get("under_contract") == 0 and not alerts


def test_ladder_switch(monkeypatch):
    monkeypatch.setenv("DISPO_LADDER", "off")
    assert dispo_ladder.tick(datetime(2026, 12, 11, tzinfo=timezone.utc)) == {}


def test_hook_registered():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("na", Path(__file__).resolve().parent.parent / "scripts" / "national_autopilot.py")
    text = Path(spec.origin).read_text()
    assert "engine/dispo_ladder.py" in text and '"dispo_ladder": {"regime": "any"' in text
    from engine import desk_alerts
    assert "DEAL-AT-RISK" in desk_alerts.IMMEDIATE
