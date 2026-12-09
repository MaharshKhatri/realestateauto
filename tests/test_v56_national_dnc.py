"""v5.6 item 24: every automated text to a listing agent's cell is scrubbed against National DNC data at most 31 days old; an unscrubbed
number goes to the hand-send list, a registered one is stopped."""
from __future__ import annotations

import json
from datetime import date, timedelta

from engine import free_lead_sourcing, national_dnc, sms_negotiator, sms_transport
from engine.sms_gateway import SMSContact
from test_v52_autonomous_sms import NOW, SELLER, live  # noqa: F401 - fixture


def test_the_registry_answers_clear_registered_or_unscrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_DNC_DB", str(tmp_path / "dnc.sqlite"))
    assert national_dnc.status("(313) 555-0100", date(2026, 12, 8)) == "unscrubbed"          # no data at all
    national_dnc.load(["3135550199", "313,5550142"], date(2026, 12, 1))
    assert national_dnc.status("(313) 555-0100", date(2026, 12, 8)) == "clear"
    assert national_dnc.status("+1 313-555-0142", date(2026, 12, 8)) == "registered"
    assert national_dnc.status("(248) 555-0100", date(2026, 12, 8)) == "unscrubbed"          # area code not downloaded
    assert national_dnc.status("(313) 555-0100", date(2027, 1, 1)) == "clear"                 # 31 days old: still fresh
    assert national_dnc.status("(313) 555-0100", date(2027, 1, 2)) == "unscrubbed"            # 32 days old
    national_dnc.load([], date(2026, 12, 5), area_codes=["248"])                             # a download with nobody registered
    assert national_dnc.status("(248) 555-0100", date(2026, 12, 8)) == "clear"
    national_dnc.load(["3135550100"], date(2026, 12, 6))                                     # a reload replaces that area's numbers
    assert national_dnc.status("3135550142", date(2026, 12, 8)) == "clear"
    assert national_dnc.status("3135550100", date(2026, 12, 8)) == "registered"


def _seed(live, monkeypatch):
    monkeypatch.setattr(sms_negotiator.brain, "registry", lambda: [])
    listing = {"street": "117 Orange Ave", "city": "Cleveland", "state": "OH", "zip": "44106",
               "agent_name": "Pat Agent", "agent_phone": SELLER, "price_cut": True}
    free_lead_sourcing.refill_sms_pool(NOW, listings=[listing])
    live.gateway.ledger.upsert_contact(SMSContact(SELLER, "America/New_York", True, "documented business call"))


def _rows():
    return json.loads(free_lead_sourcing.sms_queue_path().read_text())["rows"]


def test_an_unscrubbed_agent_cell_is_never_texted_by_software_and_goes_to_the_hand_send_list(live, monkeypatch, tmp_path):
    monkeypatch.setenv("NATIONAL_DNC_DB", str(tmp_path / "dnc.sqlite"))
    _seed(live, monkeypatch)
    assert sms_transport._live_tick(NOW, live.gateway, 25)["sent"] == 0 and live.sent == []
    row = next(r for r in _rows() if r.get("street") == "117 Orange Ave")
    assert row["pool"] is False and row["hand_send"] == "national_dnc_unscrubbed" and row.get("text")
    assert "status" not in row                                                               # pending: offered in the [SMS-QUEUE] digest
    line = free_lead_sourcing._digest_line(1, row)
    assert line.startswith("1. [NOT DNC-SCRUBBED: check the National DNC registry first] ")
    assert free_lead_sourcing.sms_digest(NOW, dry=True)["sms_digest_rows"] == 1
    free_lead_sourcing.refill_sms_pool(NOW, listings=[{"street": "117 Orange Ave", "city": "Cleveland", "state": "OH", "zip": "44106",
                                                       "agent_name": "Pat Agent", "agent_phone": SELLER, "price_cut": True}])
    assert not any(r.get("pool") and r.get("street") == "117 Orange Ave" for r in _rows())   # never put back into the automated pool


def test_a_fresh_clear_number_is_texted_and_a_registered_one_is_stopped(live, monkeypatch, tmp_path):
    monkeypatch.setenv("NATIONAL_DNC_DB", str(tmp_path / "dnc.sqlite"))
    area = national_dnc.digits10(SELLER)[:3]
    national_dnc.load([], (NOW - timedelta(days=3)).date(), area_codes=[area])
    _seed(live, monkeypatch)
    assert sms_transport._live_tick(NOW, live.gateway, 25)["sent"] == 1
    national_dnc.load([national_dnc.digits10(SELLER)], NOW.date())
    assert sms_transport.dnc_hold({"kind": "listing", "phone": SELLER}, NOW)


def test_registered_rows_are_stopped_not_offered_by_hand(live, monkeypatch, tmp_path):
    monkeypatch.setenv("NATIONAL_DNC_DB", str(tmp_path / "dnc.sqlite"))
    national_dnc.load([national_dnc.digits10(SELLER)], NOW.date())
    _seed(live, monkeypatch)
    assert sms_transport._live_tick(NOW, live.gateway, 25)["sent"] == 0 and live.sent == []
    row = next(r for r in _rows() if r.get("street") == "117 Orange Ave")
    assert row["pool"] is False and row["hand_send"] == "national_dnc_registered" and row["status"] == "stopped"
    assert free_lead_sourcing.sms_digest(NOW, dry=True)["sms_digest_rows"] == 0


def test_buyer_texts_are_not_part_of_the_listing_agent_scrub(monkeypatch, tmp_path):
    monkeypatch.setenv("NATIONAL_DNC_DB", str(tmp_path / "dnc.sqlite"))
    assert not sms_transport.dnc_hold({"kind": "buyer", "phone": "3135550100"}, NOW)
    assert sms_transport.dnc_hold({"kind": "listing", "phone": "3135550100"}, NOW)
