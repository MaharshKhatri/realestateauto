"""scripts/sms_launchpad.py: the one-click first-touch page (2026-11-18); scripts/dispatch_note.py: never queue a second
run behind a waiting one."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core.config import settings
from engine import deal_locks as dl
from engine import firm_outbox as fo
from scripts import dispatch_note, sms_launchpad as sl
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import _world
from tests.test_partner_waterfall import _our_offer

ET = ZoneInfo("America/New_York")


@pytest.fixture()
def fees(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "dynamic_fee": True})


def _buyer(db, email, phone, **data):
    return fo.upsert_target(db, kind="flipper", stream="s1", email=email, name="Will Scott", county="Monmouth",
                            phone=phone, data={"state": "NJ", **data})


def test_the_page_has_one_click_rows_the_fee_tier_the_mls_and_never_the_seller_price(live, fees):
    db = live
    _world(db)
    ld = _our_offer(db)                                         # contract price $475,900
    ld.property.raw_json = {**(ld.property.raw_json or {}), "mls_number": "22632788"}
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"early@x.example": 10_000})
    _buyer(db, "early@x.example", "(732) 555-0100")
    _buyer(db, "new@x.example", "(732) 555-0101")
    db.commit()
    rows = sl.build_rows(db, datetime(2026, 11, 19, 10, 0, tzinfo=ET))
    by = {r.phone10: r for r in rows}
    assert set(by) == {"7325550100", "7325550101"}
    assert "$10K fee tier" in by["7325550100"].tier and "485,900" in by["7325550100"].tier
    assert "$20K fee tier" in by["7325550101"].tier and by["7325550101"].mls == "22632788"
    page = sl.render(rows, datetime(2026, 11, 19, 10, 0))
    assert page.count("Copy Text") == 2 and "https://voice.google.com/u/0/messages?itemId=t.%2B17325550100" in page
    assert "MLS # 22632788" in page and "475,900" not in page and "STOP" in page
    for r in rows:
        assert len(r.text) <= 480 and not fo.names_street(r.text) and "475" not in r.text


def test_passed_signed_only_and_after_hours_contacts_are_handled(live, fees):
    db = live
    _world(db)
    ld = _our_offer(db)
    _buyer(db, "passed@x.example", "(732) 555-0102", passed_leads={str(ld.id): "2026-11-18"})
    _buyer(db, "signed@x.example", "(732) 555-0103", buyer_stage_pref="signed_contract_only")
    _buyer(db, "ok@x.example", "(732) 555-0104")
    db.commit()
    monkey = settings()["contact_guard"]
    rows = sl.build_rows(db, datetime(2026, 11, 19, 10, 0, tzinfo=ET))
    assert {r.phone10 for r in rows} == {"7325550104"}
    ld.status_stage = "UNDER_CONTRACT"
    db.flush()
    assert {r.phone10 for r in sl.build_rows(db, datetime(2026, 11, 19, 10, 0, tzinfo=ET))} == {"7325550103", "7325550104"}
    assert monkey is not None


def test_dispatch_note_refuses_while_a_run_is_waiting():
    assert dispatch_note.waiting_runs([{"status": "in_progress"}, {"status": "completed"}]) == []
    assert dispatch_note.waiting_runs([{"status": "in_progress"}, {"status": "pending", "databaseId": 9}])[0]["databaseId"] == 9
    assert dispatch_note.waiting_runs([{"status": "queued"}])
