"""v6.2 step 6: Telnyx 40021 is on no published Telnyx error page. It is no longer a "landline" (that dead-listed the number for good):
no strike, no suppression, no cold text to that number for 7 days, replies still go, and the brake report names it as undocumented."""
from datetime import timedelta
from types import SimpleNamespace

from engine import sms_transport
from test_v52_autonomous_sms import NOW
from test_v56_sms_brake import SENDER, box  # noqa: F401 - fixture

PHONE = "13135550001"


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _pre_landline_40021(monkeypatch):
    """2026-12-12: 40021 turned out to be documented ("Destination is not a mobile phone") and is a landline code now; these tests pin
    the v6.2 undocumented handling (tests/test_v70f_desk_pitch_sms.py runs the new rule)."""
    monkeypatch.setattr(sms_transport, "LANDLINE", sms_transport.LANDLINE - {"40021"})
    monkeypatch.setattr(sms_transport, "DEAD_NUMBER", sms_transport.DEAD_NUMBER - {"40021"})
    monkeypatch.setattr(sms_transport, "UNDOCUMENTED", {"40021"})


def test_40021_is_not_a_dead_number_or_a_strike():
    assert "40021" not in sms_transport.DEAD_NUMBER and "40021" not in sms_transport.CARRIER_REJECT
    assert sms_transport.UNDOCUMENTED == {"40021"}


def test_a_40021_delivery_receipt_suppresses_nothing(box):  # noqa: F811
    suppressed = []
    gateway = SimpleNamespace(ledger=SimpleNamespace(suppress=lambda *a, **k: suppressed.append(a)), config=SimpleNamespace(state_dir=box.path),
                              clock=lambda: NOW)
    box.attempt(1)
    event = {"data": {"event_type": "message.finalized", "payload": {
        "id": "p1", "from": {"phone_number": SENDER}, "to": [{"phone_number": "13135550001", "status": "delivery_failed"}],
        "errors": [{"code": "40021"}]}}}
    sms_transport.delivery(event, gateway)
    assert suppressed == []


def test_the_number_gets_a_seven_day_pause_on_cold_texts_only(box):  # noqa: F811
    box.attempt(1, "40021", "delivery_failed")
    with sms_transport.db(box.path) as con:
        assert sms_transport.undocumented_backoff(con, PHONE, NOW) == ["40021"]
        assert sms_transport.undocumented_backoff(con, PHONE, NOW + timedelta(days=8)) == []
        assert sms_transport.undocumented_backoff(con, "13135550002", NOW) == []
    gate = {"numbers": [SENDER]}
    calls = []
    orig = sms_transport.pool_numbers
    try:
        sms_transport.pool_numbers = lambda g: [SENDER]
        sms_transport.campaign_limits_orig = sms_transport.campaign_limits
        sms_transport.campaign_limits = lambda g: (100, 1.0)
        assert sms_transport.reserve_number(gate, "new-cold", PHONE, "Hi there, quick question.", NOW, state_dir=box.path) is None
        calls.append(sms_transport.reserve_number(gate, "new-reply", PHONE, "Thanks, will do.", NOW, lane="reply", sender=SENDER,
                                                  state_dir=box.path))
    finally:
        sms_transport.pool_numbers = orig
        sms_transport.campaign_limits = sms_transport.campaign_limits_orig
    assert calls == [SENDER]
