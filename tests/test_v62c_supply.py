"""v6.2c-2 item 4 (operator 2026-12-10): keep 3 sending days of never-e-mailed leads queued; alarm under 1 day."""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import capacity_orchestrator as co  # noqa: E402

from engine import desk_alerts, supply  # noqa: E402
from test_capacity_orchestrator import world  # noqa: E402,F401 - fixture

na = co.na


def at(hour, day=8):
    return datetime(2026, 12, day, hour, 0, tzinfo=co.ET)


def test_the_target_is_three_sending_days_and_the_alarm_one_day():
    s = supply.summary(150, 300)
    assert s["target"] == 900 and s["days"] == 0.5 and s["low"]
    assert not supply.summary(300, 300)["low"] and supply.summary(299, 300)["low"]
    assert supply.target(50) == supply.FLOOR                              # the old floor stays the minimum


def test_the_orchestrator_refills_toward_three_days_day_and_night(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(na, "account_cap", lambda a, st, now: 200 if a.primary else 110)    # 310 a day
    assert co.night_target({}, at(22)) == 930
    assert co.day_target({}, at(10)) == 930
    plan = co.decide(at(10), {}, eligible=900, st={})
    assert plan["action"] == "refill" and plan["target"] >= 930
    assert co.decide(at(10), {}, eligible=930, st={})["action"] == "idle"


def test_one_supply_low_mail_per_half_day(monkeypatch):
    sent = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, body.splitlines()[-1])) or True)
    low = supply.summary(100, 300)
    assert supply.alarm(low, at(7)) and sent[-1] == ("SUPPLY-LOW", "Check: 2026-12-08 AM")
    supply.alarm(low, at(13))
    assert sent[-1][1] == "Check: 2026-12-08 PM"
    assert not supply.alarm(supply.summary(400, 300), at(14)) and len(sent) == 2


def test_supply_low_is_an_immediate_alert():
    assert desk_alerts.IMMEDIATE["SUPPLY-LOW"] == "SUPPLY-LOW"


def test_the_digest_header_has_a_fresh_supply_section():
    from engine import digest_header
    assert "FRESH SUPPLY" in [name for name, _ in digest_header.SECTIONS]


@pytest.mark.parametrize(("orch", "red"), [({"supply": supply.summary(100, 300)}, True), ({"supply": supply.summary(1000, 300)}, False)])
def test_the_desk_and_digest_line_turns_red_under_one_day(orch, red):
    line = supply.line(orch)
    assert line.startswith("RED: ") is red and "fresh supply" in line and "days" in line


def test_the_night_multiple_is_the_supply_days():
    assert co.NIGHT_MULTIPLE == supply.SUPPLY_DAYS == 3.0
