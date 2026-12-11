"""v6.0 items 1-5: buyers per metro against target, BUYER_HUNT, the kill-switch defaults and the digest header."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import buyer_targets, deal_ledger, desk_alerts, desk_state, digest_header, kill_switches, offer_ladder

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)


def _deals(**deals):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        data["deals"].clear()
        for key, d in deals.items():
            data["deals"][key] = {"id": key, "facts": {}, "buyers": {}, **d}


@pytest.fixture(autouse=True)
def _no_mail(monkeypatch):
    sent = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, entity, body)) or True)
    buyer_targets._MEMO.clear()
    kill_switches._path().unlink(missing_ok=True)
    yield sent
    kill_switches._path().unlink(missing_ok=True)


def test_targets_are_ten_before_a_contract_and_fifteen_after():
    assert (buyer_targets.TARGET_PRE_CONTRACT, buyer_targets.TARGET_UNDER_CONTRACT, buyer_targets.HUNT_WITHIN) == (10, 15, 10_000)


def test_metros_count_registry_buyers_by_city_or_zip_and_the_contract_raises_the_target():
    deals = {"a": {"id": "a", "city": "Columbus", "state": "OH", "zip": "43205", "stage": "FLOOR_CONFIRMED", "facts": {}, "buyers": {}},
             "b": {"id": "b", "city": "Dayton", "state": "OH", "zip": "45402", "accepted_at": NOW.isoformat(), "facts": {}, "buyers": {}},
             "c": {"id": "c", "city": "Akron", "state": "OH", "stage": "DEAD", "facts": {}, "buyers": {}}}
    buyers = [{"email": f"b{i}@x.com", "market": "Columbus, OH"} for i in range(4)] + [{"email": "z@x.com", "box": "45402 rentals"}]
    rows = {m["metro"]: m for m in buyer_targets.metros(NOW, deals, buyers)}
    assert set(rows) == {"Columbus", "Dayton"}                      # a dead deal is not an active metro
    assert (rows["Columbus"]["have"], rows["Columbus"]["target"], rows["Columbus"]["short"]) == (4, 10, 6)
    assert (rows["Dayton"]["have"], rows["Dayton"]["target"]) == (1, 15)


def test_a_counter_within_10k_of_the_ceiling_starts_the_buyer_hunt(monkeypatch):
    monkeypatch.setattr(offer_ladder, "compute", lambda deal, *a, **k: offer_ladder.OfferLadder(80_000, 75_000, (60_000, 65_000, 75_000)))
    near = {"facts": {"price_floor": 84_000}, "buyers": {}}
    far = {"facts": {"price_floor": 90_000}, "buyers": {}}
    assert "within $10,000" in buyer_targets.hunt_trigger(near)
    assert buyer_targets.hunt_trigger(far) == ""
    assert buyer_targets.hunt_trigger({"accepted_at": NOW.isoformat(), "buyers": {}}) == "accepted"
    confirmed = {"accepted_at": NOW.isoformat(), "buyers": {"b@x.com": {"anti_circumvention_confirmed": True}}}
    assert buyer_targets.hunt_trigger(confirmed) == ""              # a confirmed buyer ends it


def test_tick_marks_the_hunt_alerts_once_and_blasts(monkeypatch, _no_mail):
    from engine import acceptance_blast
    blasts = []
    monkeypatch.setattr(acceptance_blast, "blasts", lambda key, deal, now: blasts.append((key, deal["accepted_at"])) or {"blasts": 1})
    _deals(d1={"city": "Columbus", "state": "OH", "accepted_at": NOW.isoformat(), "street": "14 Example Ave"})
    out = buyer_targets.tick(NOW)
    assert out["hunts"] == 1 and out["blasts"] == 0                 # an accepted deal blasts through money_safety's own pass
    assert [k for k, *_ in _no_mail] == ["BUYER-HUNT"]
    deal = deal_ledger.doc()["deals"]["d1"]
    assert deal["status"] == "BUYER_HUNT" and deal["buyer_hunt_why"] == "accepted"
    buyer_targets.tick(NOW + timedelta(minutes=10))
    assert [k for k, *_ in _no_mail] == ["BUYER-HUNT"]              # once


def test_a_hunt_on_a_counter_runs_the_blast_every_cycle(monkeypatch, _no_mail):
    from engine import acceptance_blast
    calls = []
    monkeypatch.setattr(acceptance_blast, "blasts", lambda key, deal, now: calls.append(deal["accepted_at"]) or {"blasts": 1})
    monkeypatch.setattr(offer_ladder, "compute", lambda deal, *a, **k: offer_ladder.OfferLadder(80_000, 75_000, (60_000, 65_000, 75_000)))
    _deals(d2={"city": "Dayton", "state": "OH", "facts": {"price_floor": 80_000}, "stage": "FLOOR_CONFIRMED"})
    assert buyer_targets.tick(NOW)["blasts"] == 1
    assert buyer_targets.tick(NOW + timedelta(minutes=10))["blasts"] == 1
    assert len(calls) == 2


def test_hungry_metros_put_buyer_notes_first_and_hunting_metros_step_sellers_back(monkeypatch):
    monkeypatch.setattr(buyer_targets, "under_target", lambda now, fresh=False: [
        {"metro": "Columbus", "short": 3, "hunting": ["d1"]}])
    partners = [{"id": "p1", "market": "Dayton, OH"}, {"id": "p2", "market": "Columbus, OH"}]
    assert [p["id"] for p in buyer_targets.prioritize_partners(partners, NOW)] == ["p2", "p1"]
    sellers = [{"id": "s1", "city": "Columbus"}, {"id": "s2", "city": "Toledo"}]
    assert [s["id"] for s in buyer_targets.step_back_sellers(sellers, NOW)] == ["s2", "s1"]


def test_the_digest_header_names_deals_without_a_buyer_and_metros_against_target(monkeypatch):
    monkeypatch.setattr(buyer_targets, "registry", lambda: [])
    _deals(d1={"city": "Columbus", "state": "OH", "street": "14 Example Ave", "accepted_at": NOW.isoformat()})
    text = buyer_targets.digest_header(NOW)
    assert "Deals without a confirmed buyer: 1 of 1" in text and "14 Example Ave" in text
    assert "Columbus, OH: 0 / 15" in text and "under target" in text


def test_metro_blast_defaults_on_and_an_explicit_off_wins(monkeypatch):
    monkeypatch.delenv("METRO_BLAST_ENABLED", raising=False)
    assert kill_switches.enabled("METRO_BLAST_ENABLED") is True
    for off in ("0", "false", "off", "no"):
        monkeypatch.setenv("METRO_BLAST_ENABLED", off)
        assert kill_switches.enabled("METRO_BLAST_ENABLED") is False


def test_auto_loi_turns_on_after_24_clean_hours_and_a_blocked_number_restarts_the_clock(monkeypatch):
    monkeypatch.delenv("AUTO_LOI_ENABLED", raising=False)
    monkeypatch.setattr(kill_switches, "CLOCK_RESET_ALL", True)     # pre-v7.1 rule (v7.1: only above-ceiling numbers reset the clock)
    t0 = NOW
    assert kill_switches.auto_loi_on(t0) is False                   # the clock starts now
    assert kill_switches.auto_loi_on(t0 + timedelta(hours=23)) is False
    assert kill_switches.auto_loi_on(t0 + timedelta(hours=24, minutes=1)) is True
    kill_switches.note_audit(["re-sends $60,000, a number they already turned down"], t0 + timedelta(hours=25))
    assert kill_switches.auto_loi_on(t0 + timedelta(hours=26)) is False
    kill_switches.note_audit(["asks again: what's the roof age"], t0 + timedelta(hours=27))   # not a number: no reset
    assert kill_switches.auto_loi_on(t0 + timedelta(hours=49, minutes=1)) is True


def test_a_number_above_the_ceiling_trips_auto_loi_off_with_one_alert_even_when_env_says_on(monkeypatch, _no_mail):
    monkeypatch.setattr(kill_switches, "SELF_REARM", False)         # v7.1 self re-arm has its own tests (the clock here is real time)
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")
    assert kill_switches.enabled("AUTO_LOI_ENABLED") is True
    kill_switches.note_audit(["states $90,000 above the ceiling $75,000 (buyer max $80,000)"], NOW)
    kill_switches.note_audit(["states $91,000 above the ceiling $75,000 (buyer max $80,000)"], NOW)
    assert [k for k, *_ in _no_mail] == ["AUTO-LOI"]
    assert kill_switches.enabled("AUTO_LOI_ENABLED") is False
    kill_switches.rearm(NOW)
    assert kill_switches.enabled("AUTO_LOI_ENABLED") is True        # re-armed, and the environment says on


def test_self_audit_reports_to_the_switch(monkeypatch):
    seen = []
    monkeypatch.setattr(kill_switches, "note_audit", lambda problems, now=None: seen.append(list(problems)))
    offer_ladder.self_audit("Thanks, what's the roof age? I'll follow up tomorrow.", deal={})
    assert seen


def test_the_shared_digest_header_has_every_section_and_survives_a_broken_one():
    sections = (("A", lambda now: ["=== A ==="]), ("B", lambda now: 1 / 0), ("C", lambda now: ["=== C ==="]))
    text = digest_header.build(NOW, sections=sections)
    assert text.splitlines() == ["=== A ===", "=== B === unreadable right now", "=== C ==="]
    assert [n for n, _f in digest_header.SECTIONS] == ["BUYERS FIRST", "MAILBOXES", "TEXTS", "CALLS YOU OWE", "AI BUDGET", "AI SPEND", "UNANSWERED", "FRESH SUPPLY", "CONVO QUALITY", "HELD ALERTS"]   # v6.2c-2; v6.4 AI SPEND; v6.6
    assert digest_header.prepend("body", NOW).endswith("\n\nbody")
