"""v8.2.13: a deal on the locked canonical spec states no ARV or rehab figure in buyer copy (the spec's figures were typed into the code with
no comps or inspection behind them). The price, layout and HUD rent stay. The deal below uses the street the spec is keyed on; every other
value is invented."""
from __future__ import annotations

import re
from datetime import datetime, timezone

import pytest

NOW = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _pin_on(monkeypatch):
    from engine import deal_ledger
    monkeypatch.setattr(deal_ledger, "PIN_PRICE", True)                # conftest turns the v8.2 pin off for modules not named test_v82_*


def _deal(**extra):
    return {"id": "d-spec", "street": "2229 Hamilton Ave", "city": "Columbus", "state": "OH", "zip": "43211",
            "stage": "UNDER_CONTRACT", "buyer_price_pin": 99500,
            "underwriting": {"arv": 157000, "rehab": 12000, "rehab_tier": "light-cosmetic"}, **extra}


def _figures(text: str) -> list[str]:
    return re.findall(r"ARV|\$157|\$155|\$160|\$12k|\$12,|\$10K|\$15K|light-cosmetic|cosmetic prep", text, re.I)


def test_the_canonical_copy_carries_no_arv_or_rehab():
    from engine import deal_ledger
    out = deal_ledger.apply_canonical_deal_facts(_deal())
    assert out["figures_unverified"] and out["buyer_price"] == 99500
    for part in (out, out["facts"], out["underwriting"]):
        assert not {"arv", "rehab", "rehab_tier", "arv_band", "rehab_estimate_band"} & set(part)
    assert "teaser" not in out


def test_the_contract_text_states_the_price_and_no_unverified_figure():
    from engine import sms_negotiator
    body = sms_negotiator.under_contract_buyer_pitch(_deal(), terms=True)
    assert "$99,500" in body and not _figures(body), body


def test_the_buyer_packet_states_no_arv_or_rehab():
    from engine import sms_negotiator
    snap = sms_negotiator.packet_snapshot(_deal(), unlocked=True) if "unlocked" in sms_negotiator.packet_snapshot.__code__.co_varnames \
        else sms_negotiator.packet_snapshot(_deal())
    text = snap if isinstance(snap, str) else "\n".join(snap)
    assert not _figures(text), text


def test_a_deal_off_the_spec_keeps_its_own_figures():
    from engine import deal_ledger
    deal = _deal(street="14 Example Ave")
    assert deal_ledger.apply_canonical_deal_facts(deal)["underwriting"]["arv"] == 157000
    assert not deal_ledger.figures_unverified(deal_ledger.apply_canonical_deal_facts(deal))


def test_switch_off_restores_the_spec_figures(monkeypatch):
    from engine import deal_ledger, sms_negotiator
    monkeypatch.setattr(deal_ledger, "CANONICAL_FIGURES_OUT", False)
    assert "ARV" in sms_negotiator.under_contract_buyer_pitch(_deal(), terms=True)
