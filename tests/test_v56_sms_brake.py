"""v5.6 item 12: only spam / policy codes (40002 40300 40008 40012 40003) are carrier-brake strikes; every rejection's Telnyx code is
logged; national_autopilot.py --sms-brake-report shows the window. Dec 8 on the VM: 3 x 40002 tripped it; 4 x 40021, 1 x 10002 and
1 x 40001 (landline / invalid) were rejections that did not count."""
import json
import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest

from engine import sms_transport
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import NOW

SENDER = "+15135550100"


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(sms_transport, "root", lambda: tmp_path)

    def attempt(i, errors="", status="delivered"):
        with sms_transport.db(tmp_path) as con:
            con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,?,?)",
                        (f"k{i}", f"1313555{i:04d}", SENDER, "2026-12-08", (NOW - timedelta(minutes=26 - i)).timestamp(), 1, status, f"p{i}"))
            con.execute("INSERT INTO desk_sms_attempt(id,lane,parent) VALUES (?,?,?)", (f"k{i}", "cold", None))
            con.execute("UPDATE desk_sms_attempt SET errors=? WHERE id=?", (errors, f"k{i}"))
    return SimpleNamespace(path=tmp_path, attempt=attempt)


def fill(box, rejections):
    for i in range(25):
        box.attempt(i, rejections.get(i, ""), "delivery_failed" if i in rejections else "delivered")


def test_landline_and_invalid_codes_are_not_strikes(box):
    fill(box, {1: "40021", 2: "40021", 3: "40021", 4: "40021", 5: "10002", 6: "40001"})
    with sms_transport.db(box.path) as con:
        brake = sms_transport.carrier_brake(con, SENDER, NOW)
    assert brake == {"attempts": 25, "strikes": 0, "throttled": False}


@pytest.mark.parametrize("code", sorted(sms_transport.CARRIER_REJECT))
def test_each_spam_or_policy_code_is_a_strike(box, code):
    fill(box, {22: code, 23: code, 24: code})
    with sms_transport.db(box.path) as con:
        assert sms_transport.carrier_brake(con, SENDER, NOW)["throttled"]


def test_strike_codes_are_exactly_the_five():
    assert sms_transport.CARRIER_REJECT == {"40002", "40300", "40008", "40012", "40003"}


def test_report_splits_strikes_from_other_rejections(box):
    fill(box, {20: "40002", 21: "40002", 22: "40002", 23: "40021", 24: "10002"})
    r = sms_transport.brake_report(NOW, state_dir=box.path)[SENDER]
    assert r["throttled"] and r["strikes"] == 3
    assert r["strike_codes"] == {"40002": 3} and r["not_strikes"] == {"40021": 1, "10002": 1}


def test_every_rejection_code_is_logged(box, caplog):
    gateway = SimpleNamespace(ledger=SimpleNamespace(suppress=lambda *a, **k: None), config=SimpleNamespace(state_dir=box.path),
                              clock=lambda: NOW)
    box.attempt(0)
    for code in ("40021", "40002"):
        event = {"data": {"event_type": "message.finalized", "payload": {
            "id": "p0", "from": {"phone_number": SENDER}, "to": [{"phone_number": "13135550000", "status": "delivery_failed"}],
            "errors": [{"code": code}]}}}
        with caplog.at_level(logging.WARNING):
            sms_transport.delivery(event, gateway)
    assert "codes 40021 (not a strike)" in caplog.text and "codes 40002 (carrier-brake strike)" in caplog.text


def test_cli_report(box, hub, capsys, monkeypatch):  # noqa: F811
    fill(box, {22: "40002", 23: "40002", 24: "40002"})
    args = SimpleNamespace(json=True)
    assert hub.na.cmd_sms_brake_report(args, now=NOW) == 0
    data = json.loads(capsys.readouterr().out)
    assert data[SENDER]["strike_codes"] == {"40002": 3}
    args.json = False
    hub.na.cmd_sms_brake_report(args, now=NOW)
    assert "THROTTLED | strikes 3/25" in capsys.readouterr().out
