"""v5.6 item 4: METRO_BLAST_ENABLED and AUTO_LOI_ENABLED are read from the environment on every call and default OFF;
off = a logged skip reason and nothing sent."""
import logging

import pytest

from engine import anthropic_dispo_brain as brain, deal_ledger, kill_switches, offer_letter
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture


@pytest.mark.parametrize("name", kill_switches.SWITCHES)
def test_default_off_and_read_every_call(monkeypatch, name):
    monkeypatch.delenv(name, raising=False)
    assert kill_switches.enabled(name) is False
    monkeypatch.setenv(name, "1")
    assert kill_switches.enabled(name) is True
    monkeypatch.setenv(name, "off")
    assert kill_switches.enabled(name) is False
    monkeypatch.setenv(name, "true")
    assert kill_switches.status()[name] is True


def deal():
    return deal_ledger.upsert("751 Sunbury Rd", "OH", NOW, city="Columbus", zip="43219", ask=125000,
                              facts={"price_floor": 120000}, stage="FLOOR_CONFIRMED", agent_email="agent@example.test",
                              underwriting={"flip_max": 160000})


def test_metro_blast_off_logs_and_stages_nothing(live, monkeypatch, caplog):  # noqa: F811
    monkeypatch.delenv("METRO_BLAST_ENABLED", raising=False)
    monkeypatch.setattr(brain, "registry", lambda: [{"email": "b@example.test", "market": "Columbus OH", "email_verdict": "SAFE_TO_EMAIL"}])
    key = deal()
    with caplog.at_level(logging.INFO):
        assert brain.dispatch_metro_buyer_blast(key, NOW) == 0
    assert "METRO_BLAST_ENABLED is off" in caplog.text
    assert not deal_ledger.doc()["deals"][key].get("actions")


def test_auto_loi_off_logs_and_sends_nothing(live, monkeypatch, caplog):  # noqa: F811
    monkeypatch.delenv("AUTO_LOI_ENABLED", raising=False)
    key = deal()
    with caplog.at_level(logging.INFO):
        assert offer_letter.enqueue(key, "agent@example.test", 100000, NOW) == ""
        assert offer_letter.dispatch(key, "anything", NOW) == "disabled"
        assert offer_letter.send_pending(NOW)["disabled"] is True
    assert "AUTO_LOI_ENABLED is off" in caplog.text
    assert not deal_ledger.doc()["deals"][key].get("offer_letters")


def test_auto_loi_on_enqueues(live, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")
    key = deal()
    assert offer_letter.enqueue(key, "agent@example.test", 100000, NOW)
