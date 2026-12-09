"""v5.6 item 8: SMS_REPLY_RESERVE_USD is $3.00; other jobs leave that much of the paced daily cap for SMS replies (never more than
15% of the day's cap, so a small day is not starved), and SMS replies may use it."""
from datetime import datetime

import pytest

from engine import anthropic_client as ac

NOW = datetime(2026, 12, 9, 15, tzinfo=ac.ET)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("AI_PRIOR_SPEND_USD", "0")
    monkeypatch.setattr(ac, "paced_cap", lambda now, tot: 25.0)
    monkeypatch.setattr(ac, "REPLY_RESERVE_USD", 0.0)                 # v6.2 e-mail reply reserve: tested in test_v62_reply_budget_reserve


def test_constant():
    assert ac.SMS_REPLY_RESERVE_USD == 3.00


def test_other_jobs_leave_three_dollars_for_sms_replies(ledger):
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve(ac.HAIKU, "other", "job", 22.01, now=NOW)            # 25 - 3.00 = 22.00 left for everything else
    assert ac.reserve(ac.HAIKU, "other", "job", 21.99, now=NOW)


def test_sms_replies_may_use_the_reserve(ledger):
    assert ac.reserve(ac.HAIKU, ac.SMS_REPLY_GROUP, ac.SMS_REPLY_JOB, 24.99, now=NOW)


def test_reserve_never_exceeds_fifteen_percent_of_a_small_day(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("AI_PRIOR_SPEND_USD", "0")
    monkeypatch.setattr(ac, "paced_cap", lambda now, tot: 5.0)          # 15% = $0.75 held back, not $3
    monkeypatch.setattr(ac, "REPLY_RESERVE_USD", 0.0)
    assert ac.reserve(ac.HAIKU, "other", "job", 4.24, now=NOW)
