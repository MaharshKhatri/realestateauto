"""v7.1 (2026-12-11, close two deals by Dec 31): seller Touch 1s keep a share when buyer notes go first, and automatic offer letters
re-arm themselves after a clean stretch (the operator does not act on alerts)."""
from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine import desk_alerts, kill_switches

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)


@pytest.fixture()
def na(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(tmp_path))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "desk-state"))
    sys.modules.pop("national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        yield importlib.import_module("national_autopilot")
    finally:
        sys.path.remove(str(ROOT / "scripts"))
        sys.modules.pop("national_autopilot", None)


MORNING = datetime(2026, 12, 11, 10, 0, tzinfo=ET)     # a Friday
BIG = dict(deal_live=200, partner_live=200, total_cap=258, partner_ceiling=132, now=MORNING, buyers_first=True)


def test_buyer_notes_go_first_only_up_to_half_of_what_was_sent(na):
    assert na.BUYERS_FIRST_SHARE == 0.5
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=0, partner_used=5, **BIG) == "partner"     # under the 12 reserve
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=40, partner_used=39, **BIG) == "partner"   # under half of sends
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=40, partner_used=40, **BIG) == "deal"      # at half: sellers' turn
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=1, partner_used=128, **BIG) == "deal"      # the Dec 10 day


def test_with_no_seller_ready_buyer_notes_still_take_the_capacity(na):
    assert na.allocate(deal_ready=False, partner_ready=True, deal_used=1, partner_used=128, **BIG) == "partner"


def test_share_one_restores_the_unlimited_first_claim(na, monkeypatch):
    monkeypatch.setattr(na, "BUYERS_FIRST_SHARE", 1.0)
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=1, partner_used=128, **BIG) == "partner"


def test_share_zero_gives_buyers_only_the_reserve(na, monkeypatch):
    monkeypatch.setattr(na, "BUYERS_FIRST_SHARE", 0.0)
    assert na.buyers_first_ok(11, 0) is True and na.buyers_first_ok(12, 500) is False


def test_without_buyers_first_nothing_changes(na):
    args = dict(BIG, buyers_first=False)
    assert na.allocate(deal_ready=True, partner_ready=True, deal_used=1, partner_used=128, **args) == "deal"


# --- AUTO_LOI self re-arm -------------------------------------------------------------------------------------------------------------

@pytest.fixture()
def switch(monkeypatch):
    sent = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, entity)) or True)
    monkeypatch.setattr(kill_switches, "TRACK", True)
    monkeypatch.setattr(kill_switches, "SELF_REARM", True)
    monkeypatch.setattr(kill_switches, "CLOCK_RESET_ALL", False)
    monkeypatch.delenv("AUTO_LOI_ENABLED", raising=False)
    kill_switches._path().unlink(missing_ok=True)
    yield sent
    kill_switches._path().unlink(missing_ok=True)


OVER = ["states $188,000 above the ceiling $96,500 (buyer max $101,500)"]


def test_a_first_trip_rearms_itself_after_48_clean_hours_with_one_alert(switch):
    kill_switches.note_audit(OVER, NOW)
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(hours=47)) is False
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(hours=48, minutes=1)) is True
    assert switch == [("AUTO-LOI", "turned OFF: a draft stated a number above the ceiling"), ("AUTO-LOI", "re-armed by itself")]


def test_another_above_ceiling_draft_while_tripped_moves_the_rearm_out(switch):
    kill_switches.note_audit(OVER, NOW)
    kill_switches.note_audit(OVER, NOW + timedelta(hours=40))
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(hours=50)) is False
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(hours=88, minutes=1)) is True


def test_a_second_trip_within_seven_days_of_a_self_rearm_sticks_until_the_operator(switch):
    kill_switches.note_audit(OVER, NOW)
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(hours=49)) is True
    kill_switches.note_audit(OVER, NOW + timedelta(days=3))
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(days=30)) is False
    kill_switches.rearm(NOW + timedelta(days=30))
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(days=31, hours=1)) is True


def test_self_rearm_off_keeps_the_v60_rule(switch, monkeypatch):
    monkeypatch.setattr(kill_switches, "SELF_REARM", False)
    kill_switches.note_audit(OVER, NOW)
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(days=30)) is False


def test_an_explicit_off_always_wins(switch, monkeypatch):
    monkeypatch.setenv("AUTO_LOI_ENABLED", "0")
    assert kill_switches.enabled("AUTO_LOI_ENABLED", NOW + timedelta(days=3)) is False


def test_only_a_number_above_the_ceiling_restarts_the_24_hour_clock(switch):
    assert kill_switches.auto_loi_on(NOW) is False
    kill_switches.note_audit(["re-sends $60,000, a number they already turned down"], NOW + timedelta(hours=12))
    assert kill_switches.auto_loi_on(NOW + timedelta(hours=24, minutes=1)) is True
