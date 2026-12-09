"""v5.6 item 11: the SMS worker crashed with "Worker cycle failed (AttributeError)" (VM journal, Dec 8 12:31 / 16:03 / 16:44 ET:
"partially initialized module 'national_autopilot' has no attribute 'load_state'" from free_lead_sourcing._stop_lists in the cold
worker). Two worker threads imported the sender at once and the second used the half-run module from sys.modules. The loader now
waits for the import to finish, and a worker failure never stops STOP handling."""
import asyncio
import importlib
import sys
import threading
import time
from datetime import timedelta

from core import script_loader
from engine import deal_ledger, sms_transport
from engine.sms_gateway import CeoNegotiatorHandoff, InboundMessage
from test_v52_autonomous_sms import A, NOW, SELLER, live, seller_deal  # noqa: F401 - fixture


def slow_module(tmp_path, name):
    (tmp_path / f"{name}.py").write_text("import time\ntime.sleep(0.6)\n\ndef load_state():\n    return {'ok': True}\n")
    sys.path.insert(0, str(tmp_path))


def test_a_second_thread_waits_for_the_import_instead_of_using_the_half_run_module(tmp_path):
    name = "v56_slow_sender"
    slow_module(tmp_path, name)
    try:
        first = threading.Thread(target=importlib.import_module, args=(name,))
        first.start()
        deadline = time.time() + 2
        while name not in sys.modules and time.time() < deadline:
            time.sleep(0.01)
        half = sys.modules[name]
        assert not script_loader.initialized(half) and not hasattr(half, "load_state")   # the Dec 8 crash: the old fast path
        assert script_loader.load(name).load_state() == {"ok": True}                    # the new loader waits for it
        first.join()
    finally:
        sys.modules.pop(name, None)
        sys.path.remove(str(tmp_path))


def test_the_engine_loaders_use_the_thread_safe_loader():
    from engine import auto_negotiator, close_probability, free_lead_sourcing
    assert auto_negotiator._na() is script_loader.load("national_autopilot")
    assert free_lead_sourcing._na() is close_probability._na() is auto_negotiator._na()


def stop_row(gateway, event, phone, text="STOP"):
    message = InboundMessage("telnyx", event, event, phone, A, text, NOW + timedelta(seconds=5))
    gateway.receive_inbound(message, now=NOW + timedelta(seconds=5))


def test_a_failing_global_write_never_stops_stop_handling(live, monkeypatch):  # noqa: F811
    gateway = live.gateway
    key = seller_deal()
    other = "+13135550777"
    stop_row(gateway, "stop-1", SELLER)
    stop_row(gateway, "stop-2", other)
    calls = []

    def broken(*_a, **_k):
        calls.append(1)
        raise AttributeError("partially initialized module 'national_autopilot' has no attribute 'load_state'")

    monkeypatch.setattr(sms_transport.deal_ledger, "path", deal_ledger.path)
    from engine.auto_negotiator import _na
    monkeypatch.setattr(_na(), "suppress_global", broken)
    asyncio.run(gateway.retry_pending_handoffs(CeoNegotiatorHandoff(gateway=gateway), limit=12))
    assert len(calls) == 2                                              # both STOP rows were tried, the first failure stopped nothing
    assert gateway.ledger.is_suppressed(SELLER) and gateway.ledger.is_suppressed(other)
    assert deal_ledger.doc()["deals"][key].get("sms_suppressed_at")     # local stop saved before the global write
    assert len(gateway.ledger.pending_handoffs(now=NOW + timedelta(minutes=5))) == 2   # failed: retried next cycle
    monkeypatch.setattr(_na(), "suppress_global", lambda *a, **k: 1)
    asyncio.run(gateway.retry_pending_handoffs(CeoNegotiatorHandoff(gateway=gateway), limit=12))
    assert gateway.ledger.pending_handoffs(now=NOW + timedelta(minutes=5)) == []
