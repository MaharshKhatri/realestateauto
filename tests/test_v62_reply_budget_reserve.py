"""v6.2: e-mail replies keep a share of the day's AI budget, and deal-research underwriting has its own daily cap (2026-12-09: underwriting spent $7.00 of $8.50)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from engine import anthropic_client as ac

ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 9, 12, 0, tzinfo=ET)


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("ANTHROPIC_DAILY_USD_CAP", "8.50")
    monkeypatch.setenv("AI_PRIOR_SPEND_USD", "0")
    monkeypatch.delenv("ANTHROPIC_RESEARCH_DAILY_USD", raising=False)


def book(group, job, cost):
    ac.settle(ac.reserve(ac.HAIKU, group, job, cost, NOON), cost)


def test_research_underwriting_stops_at_its_own_cap():
    book("disposition", "comps", 2.40)
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.HAIKU, "disposition", "comps", 0.20, NOON)
    assert e.value.kind == "research_cap"


def test_sms_replies_and_media_are_not_counted_as_research():
    book("disposition", "comps", 2.40)
    ac.settle(ac.reserve(ac.HAIKU, "disposition", ac.SMS_REPLY_JOB, 0.20, NOON), 0.20)
    ac.settle(ac.reserve(ac.HAIKU, "disposition", "inbound_media", 0.20, NOON), 0.20)


def test_brain_cannot_eat_the_reply_reserve_but_the_negotiator_can_use_it():
    book("brain", "x", 2.20)
    book("disposition", "comps", 2.40)
    book("disposition", ac.SMS_REPLY_JOB, 1.30)
    # 5.90 spent of 8.50: brain would leave less than the 2.50 reply reserve
    with pytest.raises(ac.BudgetExceeded) as e:
        ac.reserve(ac.HAIKU, "other", "x", 0.30, NOON)
    assert e.value.kind == "daily_cap"
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "reply", 2.00, NOON), 2.00)


def test_reserve_shrinks_once_the_negotiator_has_used_it():
    book("negotiator", "reply", 2.50)
    ac.settle(ac.reserve(ac.HAIKU, "brain", "x", 2.00, NOON), 2.00)
