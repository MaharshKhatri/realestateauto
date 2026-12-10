"""v6.2c-3 (c): research a [ROUTINE-*] file covered today spends no API money; replies and negotiation keep the budget."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from engine import ai_budget_alert, anthropic_client as ac, routine_coverage as rc
from test_refill_integration_1203 import env  # noqa: F401
from test_v62_routine_ingest import BUYER, DEAL, ME, msg

ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 10, 12, 0, tzinfo=ET)


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_LEDGER_PATH", str(tmp_path / "ledger.json"))
    monkeypatch.setenv("ANTHROPIC_DAILY_USD_CAP", "8.50")
    monkeypatch.setenv("AI_PRIOR_SPEND_USD", "0")


def test_the_job_map():
    assert rc.kind_for("disposition", "comps") == "deal" and rc.kind_for("disposition", "listings") == "deal"
    assert rc.kind_for("disposition", "buyers") == "buyer"
    assert rc.kind_for("underwrite", "mi_auto_underwrite") == "deal"
    assert rc.kind_for("underwrite", "x_batch_refund") is None and rc.kind_for("underwrite", "x_batch_trueup") is None
    for group, job in (("negotiator", "negotiate"), ("negotiator", "reply_brain"), ("disposition", ac.SMS_REPLY_JOB),
                       ("disposition", "inbound_media"), ("brain", "nightly-dream")):
        assert rc.kind_for(group, job) is None


def test_covered_research_refuses_before_any_spend_and_replies_still_reserve(ledger):
    rc.mark("deal", NOON)
    for group, job in (("disposition", "comps"), ("disposition", "listings"), ("underwrite", "mi_auto_underwrite")):
        with pytest.raises(ac.BudgetExceeded) as e:
            ac.reserve(ac.HAIKU, group, job, 0.10, NOON)
        assert e.value.kind == "routine_covered"
        assert ac.headroom(group, job, NOON) == 0.0
    assert not ac._read()["open"]                                            # nothing reserved
    ac.settle(ac.reserve(ac.HAIKU, "disposition", "buyers", 0.10, NOON), 0.10)   # buyers not covered yet
    ac.settle(ac.reserve(ac.HAIKU, "negotiator", "negotiate", 0.10, NOON), 0.10)
    ac.settle(ac.reserve(ac.HAIKU, "disposition", ac.SMS_REPLY_JOB, 0.10, NOON), 0.10)
    ac.settle(ac.reserve(ac.HAIKU, "underwrite", "mi_auto_underwrite_batch_refund", 0.0001, NOON), 0.0)
    rc.mark("buyer", NOON)
    with pytest.raises(ac.BudgetExceeded):
        ac.reserve(ac.HAIKU, "disposition", "buyers", 0.10, NOON)
    assert ai_budget_alert.reason_of(ac.BudgetExceeded("x", kind="routine_covered")) == "AI budget (routine_covered)"


def test_coverage_lasts_only_for_the_eastern_day(ledger):
    rc.mark("deal", NOON)
    tomorrow = NOON + timedelta(days=1)
    assert not rc.covered_today("deal", tomorrow)
    ac.settle(ac.reserve(ac.HAIKU, "disposition", "comps", 0.10, tomorrow), 0.10)


def test_a_broken_coverage_file_blocks_nothing(ledger):
    rc.path().parent.mkdir(parents=True, exist_ok=True)
    rc.path().write_text("{not json")
    assert not rc.covered_today("deal", NOON)
    ac.settle(ac.reserve(ac.HAIKU, "disposition", "comps", 0.10, NOON), 0.10)


def test_a_routine_ingest_marks_its_kind_covered(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SMTP_USER", ME)
    from engine import routine_ingest
    routine_ingest.process([msg("[ROUTINE-BUYERS] Dec 10", json.dumps([BUYER]), mid="<b1@x>")], NOON, dns_check=lambda a: None, ours=lambda m: True)
    assert rc.covered_today("buyer", NOON) and not rc.covered_today("deal", NOON)
    routine_ingest.process([msg("[ROUTINE-LEADS] Dec 10", json.dumps([DEAL]), mid="<l1@x>")], NOON, dns_check=lambda a: None,
                           ours=lambda m: True, dry=True)
    assert not rc.covered_today("deal", NOON)                                 # a dry run marks nothing
    routine_ingest.process([msg("[ROUTINE-LEADS] Dec 10", "not json at all", mid="<l2@x>")], NOON, dns_check=lambda a: None, ours=lambda m: True)
    assert not rc.covered_today("deal", NOON)                                 # unreadable research covers nothing
    routine_ingest.process([msg("[ROUTINE-LEADS] Dec 10", json.dumps([DEAL]), mid="<l3@x>")], NOON, dns_check=lambda a: None, ours=lambda m: True)
    assert rc.covered_today("deal", NOON)
