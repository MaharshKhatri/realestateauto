"""v7.4 root causes from the 2026-12-12 deal desk: a warm bump on a dead / stepped-back deal, "after we have an accepted offer" read as a
contract, and a buyer price under the seller's floor. Invented streets only."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

ET = ZoneInfo("America/New_York")


def test_conditional_accepted_offer_is_not_a_contract():
    from engine import hot_reply_alerts as h
    assert h.classify_thread_status("We can schedule a showing after we have an accepted offer.") is None
    assert h.classify_thread_status("Once we have an accepted offer you can inspect.") is None
    assert h.classify_thread_status("We have an accepted offer.") == "under_contract"
    assert h.classify_thread_status("The seller accepted an offer yesterday.") == "under_contract"
    h.CONDITIONAL_ACCEPT = False
    try:
        assert h.classify_thread_status("We can schedule a showing after we have an accepted offer.") == "under_contract"
    finally:
        h.CONDITIONAL_ACCEPT = True


def test_step_back_wording_is_recognised():
    from engine import auto_negotiator as an
    assert an.STEP_BACK.search("I can't get to $60,000 on this one, so I'll step back for now.")
    assert an.STEP_BACK.search("I'm going to pass on this one.")
    assert not an.STEP_BACK.search("Happy to step in if the seller wants a quick close.")


def _warm_setup(monkeypatch, tmp_path):
    import national_autopilot as na
    now = datetime(2026, 12, 7, 14, 0, tzinfo=ET)
    acct = na.Account("pool1", "p1@example.com", "pw", False)
    monkeypatch.setattr(na, "load_accounts", lambda: [acct])
    monkeypatch.setattr(na, "pause_active", lambda st, now, account="primary": None)
    monkeypatch.setattr(na, "suppression_reason", lambda to, now: None)
    monkeypatch.setattr(na, "backoff_until", lambda st, to, now: None)
    monkeypatch.setattr(na, "load_thread_status", lambda: {})
    monkeypatch.setattr(na, "LOG_PATH", tmp_path / "chat3.json")
    rec = {"timestamp": (now - timedelta(hours=54)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "to": "agent@example.com",
           "subject": "Re: 14 Example Ave", "street": "14 Example Ave", "state": "OH", "account": "pool1", "kind": "reply", "wave": "reply",
           "status": "sent", "message_id": "<m1@example.com>", "track": "deal"}
    st = {"sends": [rec], "bounced": {}, "do_not_contact": []}
    return na, now, acct, st, rec


def test_warm_followup_skips_a_dead_ledger_deal(monkeypatch, tmp_path):
    na, now, acct, st, _ = _warm_setup(monkeypatch, tmp_path)
    assert na.pick_warm_followup(st, [], [], now, accounts=[acct], inbound_by_acct={"pool1": []}, log_path=tmp_path / "chat3.json")
    monkeypatch.setattr(na, "_ledger_dead_streets", lambda: {na.normalize_street("14 Example Ave")})
    assert na.pick_warm_followup(st, [], [], now, accounts=[acct], inbound_by_acct={"pool1": []}, log_path=tmp_path / "chat3.json") is None
    monkeypatch.setattr(na, "WARM_LEDGER_CHECK", False)
    assert na.pick_warm_followup(st, [], [], now, accounts=[acct], inbound_by_acct={"pool1": []}, log_path=tmp_path / "chat3.json")


def test_warm_followup_skips_after_we_stepped_back(monkeypatch, tmp_path):
    na, now, acct, st, rec = _warm_setup(monkeypatch, tmp_path)
    monkeypatch.setattr(na, "_ledger_dead_streets", lambda: set())
    rec["stepped_back"] = True
    assert na.pick_warm_followup(st, [], [], now, accounts=[acct], inbound_by_acct={"pool1": []}, log_path=tmp_path / "chat3.json") is None


def test_ledger_dead_streets_reads_the_ledger(monkeypatch):
    import national_autopilot as na
    from engine import deal_ledger
    monkeypatch.setattr(deal_ledger, "doc", lambda: {"deals": {"a": {"street": "14 Example Ave", "stage": "DEAD"},
                                                                "b": {"street": "15 Example Ave", "stage": "NEGOTIATING"}}})
    assert na._ledger_dead_streets() == {na.normalize_street("14 Example Ave")}
    monkeypatch.setattr(deal_ledger, "doc", lambda: (_ for _ in ()).throw(OSError("unreadable")))
    assert na._ledger_dead_streets() == set()


def test_target_price_never_below_seller_floor(monkeypatch):
    from engine import anthropic_dispo_brain as b
    import engine.sms_negotiator as sn
    monkeypatch.setattr(sn, "_counter", lambda deal, text, now: 17_500)
    deal = {"facts": {"price_floor": 41_000}, "underwriting": {"flex_buyer_max": 32_800}, "assignment_target": 8000}
    now = datetime(2026, 12, 12, 12, 0, tzinfo=ET)
    assert b._target_price(deal, now) == 49_000
    monkeypatch.setattr(b, "TARGET_FLOOR_GUARD", False)
    assert b._target_price(deal, now) == 25_500
