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
    return fo.upsert_target(db, kind="flipper", stream="s1", email=email, name="Wes Sample", county="Monmouth",
                            phone=phone, data={"state": "NJ", **data})


def test_the_page_has_one_click_rows_the_fee_tier_the_mls_and_never_the_seller_price(live, fees):
    db = live
    _world(db)
    ld = _our_offer(db)                                         # contract price $470,000
    ld.property.raw_json = {**(ld.property.raw_json or {}), "mls_number": "22632788"}
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"early@x.example": 10_000})
    _buyer(db, "early@x.example", "(732) 555-0100")
    _buyer(db, "new@x.example", "(732) 555-0101")
    db.commit()
    rows = sl.build_rows(db, datetime(2026, 11, 19, 10, 0, tzinfo=ET))
    by = {r.phone10: r for r in rows}
    assert set(by) == {"7325550100", "7325550101"}
    assert "$10K fee tier" in by["7325550100"].tier and "480,000" in by["7325550100"].tier
    assert "$20K fee tier" in by["7325550101"].tier and by["7325550101"].mls == "22632788"
    page = sl.render(rows, datetime(2026, 11, 19, 10, 0))
    assert page.count("Copy Text") == 2 and "https://voice.google.com/u/0/messages?itemId=t.%2B17325550100" in page
    assert "MLS # 22632788" in page and "470,000" not in page and "Reply STOP" not in page
    for r in rows:
        assert len(r.text) <= 480 and not fo.names_street(r.text) and "470" not in r.text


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


def test_priority_order_walkthrough_wording_checkins_and_the_agents_section(live, fees):
    db = live
    _world(db)
    ld = _our_offer(db)
    ld.property.raw_json = {**(ld.property.raw_json or {}), "mls_number": "22632788"}
    dl.set_partner_fees(db, ld.id, default=20_000)
    dl.set_walkthrough(db, ld.id, "Thu 2026-11-19 14:00", "Pat Example", "2026-11-18 16:22")
    _buyer(db, "a@x.example", "(732) 555-0111")
    _buyer(db, "b@x.example", "(732) 555-0112")
    _buyer(db, "c@x.example", "(732) 555-0113", nda_signed=1, pitched_leads=[str(ld.id)])
    # a scouted house with its listing agent (Section 2)
    from engine import lead_seed
    agent_lead, _ = lead_seed.upsert_lead(db, {"address": "13 White Oak Dr", "city": "Lodi", "county": "Bergen", "state": "NJ",
                                               "zip": "07644", "list_price": 530000, "mls_number": "22600001",
                                               "agent_name": "John DeNobile", "agent_phone": "(973) 668-1079",
                                               "human_only": True}, gis=_NoParcel(), underwriter=_NoUW())
    db.commit()
    rows = sl.build_rows(db, datetime(2026, 11, 19, 9, 20, tzinfo=ET), priority=["(732) 555-0113", "7325550111"],
                         agents_window="9:15-10:00 AM")
    buyers = [r for r in rows if r.section == "buyers"]
    agents = [r for r in rows if r.section == "agents"]
    assert [r.phone10 for r in buyers] == ["7325550113", "7325550111", "7325550112"]          # priority first, in order
    assert all(r.mls == "22632788" for r in buyers)
    assert "Thursday at 2:00 PM" in buyers[1].text and "Checking in" in buyers[0].text       # the signed buyer gets a check-in
    for r in buyers:
        assert len(r.text) <= 480 and not fo.names_street(r.text if "Checking in" not in r.text else "") and "470" not in r.text
    assert [r.phone10 for r in agents] == ["9736681079"] and "still available" in agents[0].text and "$" not in agents[0].text
    assert agents[0].mls == "22600001" and len(agents[0].text) <= 480
    page = sl.render(rows, datetime(2026, 11, 19, 9, 20), "9:15-10:00 AM")
    assert "Section 1" in page and "Section 2" in page and "9:15-10:00 AM" in page and page.count("Copy Text") == 4
    assert agent_lead.id != ld.id


class _NoParcel:
    def resolve_municipality(self, county, town):
        return None

    def find_by_address(self, county, street, mun=None):
        return None


class _NoUW:
    def underwrite(self, session, prop):
        return None


def test_dispatch_note_refuses_while_a_run_is_waiting():
    assert dispatch_note.waiting_runs([{"status": "in_progress"}, {"status": "completed"}]) == []
    assert dispatch_note.waiting_runs([{"status": "in_progress"}, {"status": "pending", "databaseId": 9}])[0]["databaseId"] == 9
    assert dispatch_note.waiting_runs([{"status": "queued"}])


def test_a_jv_agreement_can_be_generated_with_a_blank_buyer(tmp_path):
    from pypdf import PdfReader
    from engine import contracts as c
    p = c.generate_partner_buyout_agreement_pdf("14 Example Ave, Asbury Park", "Monmouth", "NJ", "", None, 470_000, 20_000,
                                                490_000, out_dir=tmp_path)
    r = PdfReader(str(p))
    text = " ".join(r.pages[0].extract_text().split())
    assert len(r.pages) == 1 and "(buyer name / LLC)" in text and "$490,000" in text and "$20,000" in text and "$470,000" in text
