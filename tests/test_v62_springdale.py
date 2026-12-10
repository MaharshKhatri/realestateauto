"""v6.2 step 3d, the Springdale regression (anonymized: invented street, same shape of numbers). Dec 9: our $35,000 and $45,000 texts were turned
down, then the next inbound re-solved the buyer max off an inflated rental exit and a text offered $96,500. Now a buyer max never goes up after a
number went out, the counter is the next rung, and the self-audit refuses any number past the next rung, above the ceiling or at / under a rejection
on every path."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from engine import deal_ledger, deal_underwriting, offer_ladder, sms_negotiator

NOW = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)


@pytest.fixture()
def deal(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path))
    d = {"id": "springdale-like", "street": "14 Example Ave", "state": "AR", "ask": 120_000, "stage": "NEGOTIATING",
         "underwriting": {"flip_max": 60_000, "arv": 140_000}, "rehab": 38_000,
         "sms_counters": {"e1": 35_000, "e2": 45_000}, "rejected_offers": {"e3": 45_000}}
    offer_ladder.remember(d["id"], 60_000)                         # the solve the $35K / $45K came from
    return d


def test_the_buyer_max_never_rises_after_a_number_went_out(deal):
    assert offer_ladder.locked(deal["id"], 111_500, deal) == 60_000
    assert offer_ladder.remember(deal["id"], 111_500, deal) == 60_000 and offer_ladder.remembered(deal["id"]) == 60_000
    assert offer_ladder.remember(deal["id"], 58_000, deal) == 58_000          # going down is fine
    fresh = {"id": "new-deal", "ask": 120_000}
    offer_ladder.remember("new-deal", 60_000, fresh)
    assert offer_ladder.remember("new-deal", 111_500, fresh) == 111_500       # nothing sent yet: a new solve stands


def test_the_sms_counter_is_the_next_rung_not_a_jump(deal, monkeypatch):
    monkeypatch.setattr(deal_underwriting, "underwrite", lambda *a, **k: {"rental_max": 111_500, "flex_buyer_max": 111_500})
    value = sms_negotiator._counter(deal, "No. $35-45K doesn't work, way too low.", NOW)
    rung = offer_ladder.next_rung(deal, key=deal["id"])
    assert value is None or (value <= rung and value > 45_000)
    assert value != 96_500


@pytest.mark.parametrize("body,problem", [
    ("Understood. I can do $96,500 cash, as-is.", "past the next rung"),
    ("I can do $40,000 cash, as-is.", "after they turned down"),
    ("I can do $45,000 cash, as-is.", "turned down"),
])
def test_the_self_audit_blocks_the_springdale_text_on_every_path(deal, body, problem):
    problems = offer_ladder.self_audit(body, deal=deal, theirs=["No. $35-45K doesn't work, way too low."], ack_check=False)
    assert any(problem in p for p in problems), problems


def test_the_next_rung_itself_passes(deal):
    rung = offer_ladder.next_rung(deal, key=deal["id"])
    assert rung and 45_000 < rung <= offer_ladder.compute(deal, key=deal["id"]).ceiling
    assert not offer_ladder.self_audit(f"Thanks. I can come up to ${rung:,} cash, as-is. Would the seller consider it?", deal=deal,
                                       theirs=["No. $35-45K doesn't work, way too low."], ack_check=False)
