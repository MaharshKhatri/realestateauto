"""v7.1 reverse wholesaling: stated buy boxes, the buyer relationship cadence, seller matching to locked boxes, the
buyer-first offer cap / READY trigger and the $1,000 fee floor. Invented buyers, streets and figures only."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from engine import (buy_box, buyer_first, buyer_relationships as rel, close_probability, conversation, deal_ledger,
                    offer_ladder, offer_math, reverse_wholesale as rw, state_rules)

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
TEXT = ("We buy in 43211, 43219, Columbus OH. SFH and duplexes, 3+ bed, under $120,000 or 65% of ARV, heavy rehab fine, "
        "tenants OK, close in 10 days cash, POF attached")


@pytest.fixture(autouse=True)
def _stores(tmp_path, monkeypatch):
    monkeypatch.setenv("WHOLESALE_BUY_BOXES", str(tmp_path / "boxes.json"))
    monkeypatch.setenv("WHOLESALE_BUYER_RELATIONSHIPS", str(tmp_path / "rel.json"))
    monkeypatch.setenv("WHOLESALE_REVERSE_CACHE", str(tmp_path / "rw.json"))
    rw._MEMO.clear()
    yield tmp_path


def _row(email="pat@exampleinvest.com", **kw):
    row = {"name": "Pat Example", "email": email, "market": "Columbus", "state": "OH", "email_verdict": "SAFE_TO_EMAIL"}
    row.update(kw)
    return row


def _locked(email="pat@exampleinvest.com", tier="B", text=TEXT, when=NOW):
    box = buy_box.record_reply(email, text, when, market="Columbus", state="OH")
    return {"email": email, "box": box, "row": _row(email), "tier": tier, "state": "OH", "metro": "Columbus"}


# -- buy box capture ---------------------------------------------------------------------------------------------------------
def test_parse_reads_every_buy_box_field():
    f = buy_box.parse(TEXT)
    assert f["zips"] == ["43211", "43219"]
    assert f["price_max"] == 120000 and abs(f["max_pct_arv"] - 0.65) < 1e-9
    assert f["beds_min"] == 3 and set(f["products"]) >= {"sfh", "multi"}
    assert "heavy" in f["condition"] and f["tenant_ok"] is True
    assert f["close_days"] == 10 and f["pof"] == "on_file"


def test_zip_followed_by_a_comma_is_kept_and_a_price_is_never_a_zip():
    assert buy_box.parse("43211, 43219, 43224")["zips"] == ["43211", "43219", "43224"]
    assert "12000" not in buy_box.parse("budget $12000 to $95000").get("zips", [])


def test_a_stated_box_locks_research_never_does_and_it_goes_stale():
    box = buy_box.record_reply("pat@exampleinvest.com", TEXT, NOW, market="Columbus", state="OH")
    assert buy_box.locked(box, NOW) and buy_box.missing(box) == []
    research = buy_box.merge({}, buy_box.parse(TEXT), "research", NOW)
    assert not buy_box.locked(research, NOW)
    assert buy_box.stale(box, NOW + timedelta(days=buy_box.STALE_DAYS + 1))
    assert not buy_box.locked(box, NOW + timedelta(days=buy_box.LOCK_DAYS + 1))


def test_a_lower_source_never_overwrites_what_the_buyer_said():
    box = buy_box.merge({}, {"price_max": 120000}, "buyer", NOW)
    box = buy_box.merge(box, {"price_max": 300000}, "research", NOW)
    assert box["price_max"] == 120000


def test_summary_hides_prices_for_buy_box_only_states():
    box = buy_box.record_reply("pat@exampleinvest.com", TEXT, NOW)
    assert "$" in buy_box.summary(box) and "$" not in buy_box.summary(box, prices=False)


def test_next_question_asks_only_what_is_missing_with_no_price():
    box = buy_box.record_reply("pat@exampleinvest.com", "We buy in 43211", NOW)
    q = buy_box.next_question(box)
    assert "price" in q and "$" not in q and "43211" not in q


def test_registry_seed_is_research_unless_the_buyer_stated_it():
    _, src = buy_box.seed_fields({"box": "SFH under $100k", "market": "Dayton"})
    assert src == "research"
    _, src = buy_box.seed_fields({"box": "SFH under $100k", "buy_box_received_at": NOW.isoformat()})
    assert src == "buyer"
    _, src = buy_box.seed_fields({"box": "SFH", "purchases": 4})
    assert src == "deed"


# -- relationship cadence ----------------------------------------------------------------------------------------------------
def test_tiers_follow_closings_proof_and_replies():
    box = buy_box.record_reply("pat@exampleinvest.com", TEXT, NOW)
    replied = {"replied_at": (NOW - timedelta(days=5)).isoformat()}
    assert rel.tier(_row(), box, {"closed": 1}, NOW)[0] == "A"
    assert rel.tier(_row(), box, replied, NOW)[0] == "A"                      # locked + POF attached + recent reply
    assert rel.tier(_row(), {}, replied, NOW)[0] == "B"
    assert rel.tier(_row(), {}, {}, NOW)[0] == "C"
    assert rel.tier(_row(), box, {"unanswered": 3}, NOW)[0] == "D"
    assert rel.tier(_row(opted_out=True), box, {}, NOW)[0] == "D"


def test_due_respects_the_cadence_the_rest_and_pennsylvania():
    box = {}
    assert rel.due(_row(), box, {}, NOW)[0]
    recent = {"last_out": (NOW - timedelta(days=10)).isoformat()}
    assert not rel.due(_row(), box, recent, NOW)[0]                          # C = 21 days
    assert rel.due(_row(), box, {"last_out": (NOW - timedelta(days=22)).isoformat()}, NOW)[0]
    resting = {"unanswered": 3, "last_out": (NOW - timedelta(days=30)).isoformat()}
    assert not rel.due(_row(), box, resting, NOW)[0]
    assert not rel.due(_row(state="PA"), {"state": "PA"}, {}, NOW)[0]
    assert not rel.due(_row(opted_out=True), box, {}, NOW)[0]


def test_messages_are_price_free_and_never_name_a_property():
    kind, subject, body = rel.message(_row(), {}, NOW)
    assert kind == "question" and "$" not in body
    box = buy_box.record_reply("pat@exampleinvest.com", TEXT, NOW)
    kind, _, body = rel.message(_row(), box, NOW, live_metros={"Columbus"})
    assert kind == "buying_now" and "working on a few as-is houses in Columbus" in body
    from engine import send_state_gate
    assert not send_state_gate.names_a_property(body)
    kind, _, body = rel.message(_row(), box, NOW + timedelta(days=50))
    assert kind == "reconfirm"


def test_michigan_and_alabama_check_ins_show_no_price():
    box = buy_box.record_reply("lee@exampleinvest.com", TEXT.replace("Columbus OH", "Detroit MI"), NOW, market="Detroit", state="MI")
    _, _, body = rel.message(_row("lee@exampleinvest.com", market="Detroit", state="MI"), box, NOW)
    assert "$" not in body


def test_record_reply_resets_the_unanswered_count(tmp_path):
    rel.record_out("pat@exampleinvest.com", "question", NOW, "<m1@x>", "pool1")
    rel.record_out("pat@exampleinvest.com", "question", NOW, "<m2@x>", "pool1")
    assert rel.load()["buyers"]["pat@exampleinvest.com"]["unanswered"] == 2
    rel.record_reply("pat@exampleinvest.com", NOW)
    assert rel.load()["buyers"]["pat@exampleinvest.com"]["unanswered"] == 0


def test_conversation_gate_limits_buyer_checkins(monkeypatch):
    assert "buyer_checkin" in conversation.UNPROMPTED_KINDS
    assert conversation.BUYER_CHECKIN_GAP == timedelta(days=6) and conversation.BUYER_CHECKIN_UNANSWERED == 3


def test_send_problem_refuses_a_street_and_a_missing_opt_out():
    item = {"email": "pat@exampleinvest.com", "state": "OH"}
    assert rel.send_problem(item, "Your buy box", "Hi Pat,\n\nWhat about 14 Example Ave?")
    assert rel.send_problem(item, "Your buy box", "Hi Pat,\n\nWhat are you buying?")              # no opt-out line


# -- seller matching to locked boxes -------------------------------------------------------------------------------------------
def _house(**kw):
    rec = {"state": "OH", "zip": "43211", "city": "Columbus", "ask": 100000, "beds": 3, "underwriting": {"arv": 200000, "rehab": 40000}}
    rec.update(kw)
    return rec


def test_buyer_price_is_the_lower_of_the_cap_and_the_arv_rule():
    box = buy_box.record_reply("pat@exampleinvest.com", TEXT, NOW)
    assert rw.buyer_price(box, rw._record_facts(_house())) == 90000            # 0.65 x 200K - 40K < 120K


def test_fit_checks_place_product_beds_tenant_and_price():
    b = _locked()
    ok = lambda **kw: rw.fit(b["box"], rw._record_facts(_house(**kw)), "OH")
    assert ok() == (True, "")
    assert ok(zip="44105", city="Cleveland")[1] in ("zip", "city")
    assert ok(state="IN")[1] == "state"
    assert ok(beds=2)[1] == "beds"
    assert ok(ask=150000)[1] == "price"                                      # beyond the 20% negotiation slack
    assert ok(property_type="condo")[1] == "product"


def test_offer_trigger_lines_up_only_strong_tiers_and_keeps_a_fee():
    strong = [_locked(tier="A")]
    out = rw.offer_trigger(_house(), NOW, locked=strong)
    assert out["lined_up"] and out["buyer_price"] == 90000
    assert out["offer_cap"] == 90000 - out["fee"] and out["fee"] >= rw.MIN_FEE
    assert out["offer_cap_min_fee"] == 90000 - 1000
    weak = [_locked(tier="C")]
    assert not rw.offer_trigger(_house(), NOW, locked=weak)["lined_up"]


def test_fee_for_never_drops_under_one_thousand():
    assert rw.fee_for(5000) == 1000 and rw.fee_for(1_000_000) == rw.TARGET_FEE


def test_markets_from_needs_two_locked_buyers_and_a_closing_table():
    groups = [{"metro": "Toledo", "state": "OH", "buyers": 2, "zips": ["43605", "43607"], "median_max": 90000},
              {"metro": "Lone", "state": "OH", "buyers": 1, "zips": ["43001"]},
              {"metro": "Erie", "state": "PA", "buyers": 3, "zips": ["16501"]}]
    out = rw.markets_from(groups, {}, closing_states={"OH", "PA"}, never={"PA"})
    assert list(out) == ["rw_toledo_oh"] and out["rw_toledo_oh"]["zips"][:2] == ["43605", "43607"]


def test_disabled_reverse_returns_nothing(monkeypatch):
    monkeypatch.setattr(rw, "ENABLED", False)
    assert rw.match(_house(), NOW, locked=[_locked(tier="A")]) == []
    assert rw.reverse_markets() == {} and rw.priority_zips() == set()


# -- buyer-first offers and the $1,000 floor -----------------------------------------------------------------------------------
def test_offer_ladder_caps_buyer_max_at_the_lined_up_buyers_number(monkeypatch):
    monkeypatch.setattr(offer_ladder, "EVIDENCE_CAP", False)
    deal = {"ask": 150000, "buyer_max": 120000,
            "reverse": {"lined_up": True, "buyer_price": 100000}}
    out = offer_ladder.compute(deal)
    assert offer_ladder.compute({**deal, "reverse": {}}).buyer_max == 120000
    assert out.buyer_max <= 100000 and out.sources.get("stated_buyer_box") == 100000


def test_buyer_first_ready_when_a_buyer_is_lined_up():
    assert buyer_first.REVERSE_READY
    import inspect
    assert "buyer_lined_up" in inspect.getsource(buyer_first.ready_reason)


def test_one_thousand_dollar_fee_floor_everywhere():
    assert deal_ledger.FEE_FLOOR == 1000 and offer_ladder.FEE_FLOOR == 1000
    assert state_rules.floors()["min_spread"] == 1000
    assert state_rules.fee_ladder()[-2:] == [2500, 1000]
    assert offer_math.MIN_BUYOUT_FEE == 1000


def test_buyout_fee_steps_down_to_one_thousand_not_zero():
    assert offer_math.buyout_fee(200000, lambda fee: 0.10) == 1000            # never clears: floor, not below
    roi = lambda fee: 0.20 if fee <= 2500 else 0.10
    assert offer_math.buyout_fee(200000, roi) == 2500


def test_close_probability_gives_locked_buyer_points(monkeypatch):
    monkeypatch.setattr(rw, "locked_cached", lambda: [_locked(tier="A")])
    with_box = close_probability.score(_house(), now=NOW) if "now" in close_probability.score.__code__.co_varnames else close_probability.score(_house())
    monkeypatch.setattr(close_probability, "LOCKED_BUYER_POINTS", 0)
    without = close_probability.score(_house(), now=NOW) if "now" in close_probability.score.__code__.co_varnames else close_probability.score(_house())
    num = lambda s: s["score"] if isinstance(s, dict) else getattr(s, "score", s)
    assert num(with_box) > num(without)


# -- the dispatcher refuses bad copy before any SMTP ---------------------------------------------------------------------------
def test_dispatch_one_sends_nothing_when_disabled_or_no_accounts(monkeypatch):
    assert rel.dispatch_one(NOW, [], {}, {}, {}) is None
    monkeypatch.setattr(rel, "ENABLED", False)
    assert rel.dispatch_one(NOW, [SimpleNamespace(id="pool1")], {}, {}, {}) is None


def test_duet_importer_carries_the_buy_box_column():
    import importlib
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    duet = importlib.import_module("import_duet_buyers")
    assert duet.HEADERS["buy box"] == "buy_box" and duet.HEADERS["criteria"] == "buy_box"
