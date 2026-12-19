"""v8.2.9: the disposition pitch stage is separable from buyer research.

The disposition timer was stopped because it staged buyer pitches nobody wanted. DISPO_PITCH_ENABLED=0 keeps
buyer research, comps and shortlists running while staging no pitch, teaser or metro blast, so research does not
have to stop to hold pitching. It is ON unless the value explicitly says off.
"""
from __future__ import annotations

import logging

from engine import anthropic_dispo_brain as brain, deal_ledger

from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture


def _deal():
    return deal_ledger.upsert("2229 Hamilton Ave", "OH", NOW, city="Columbus", zip="43211", ask=125000,
                              facts={"price_floor": 120000}, stage="FLOOR_CONFIRMED", agent_email="agent@example.test",
                              underwriting={"flip_max": 160000})


def _contacts():
    return [{"email": "buyer@example.test", "market": "Columbus OH", "email_verdict": "SAFE_TO_EMAIL",
             "name": "Buyer One", "role": "investor"}]


def test_pitch_stage_is_on_by_default(monkeypatch):
    monkeypatch.delenv("DISPO_PITCH_ENABLED", raising=False)
    assert brain.pitch_stage_enabled() is True
    monkeypatch.setenv("DISPO_PITCH_ENABLED", "1")
    assert brain.pitch_stage_enabled() is True


def test_pitch_stage_off_logs_and_stages_nothing(live, monkeypatch, caplog):  # noqa: F811
    monkeypatch.setenv("DISPO_PITCH_ENABLED", "0")
    key = _deal()
    with caplog.at_level(logging.INFO):
        assert brain.pitch(deal_ledger.doc()["deals"][key], _contacts(), NOW) == 0
        assert brain._stage_metro(key, [("buyer@example.test", {})], "body", NOW) == 0
    assert "DISPO_PITCH_ENABLED is off" in caplog.text
    assert not deal_ledger.doc()["deals"][key].get("actions")


def test_pitch_stage_on_runs_the_staging_body(live, monkeypatch):  # noqa: F811
    monkeypatch.delenv("DISPO_PITCH_ENABLED", raising=False)
    key = _deal()
    brain._stage_metro(key, [], "body", NOW, blast=True)
    assert deal_ledger.doc()["deals"][key].get("metro_blast_at") is not None
