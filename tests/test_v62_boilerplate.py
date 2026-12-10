"""v6.2 step 3f: a broker's legal footer never sets a thread to under_contract, on the e-mail path (core_text, the deal ledger) and the SMS path."""
from __future__ import annotations

from datetime import datetime, timezone

from engine import deal_ledger, hot_reply_alerts

FOOTER = ("Thanks, how do showings work for you?\n\nThis e-mail does not constitute acceptance of any offer, nor create a binding contract "
          "until and unless a written contract is signed by the parties. Never trust wiring instructions sent by e-mail.")


def test_the_stripper_drops_the_footer_and_keeps_the_message():
    out = hot_reply_alerts.strip_boilerplate(FOOTER)
    assert "how do showings work" in out and "binding contract" not in out and "wiring" not in out
    assert hot_reply_alerts.classify_thread_status(FOOTER) is None
    assert hot_reply_alerts.classify_thread_status("It's under contract, sorry.") == "under_contract"


def test_the_reply_engine_core_text_never_carries_the_footer():
    from engine import auto_negotiator
    assert "binding contract" not in auto_negotiator.core_text(FOOTER)


def test_the_deal_ledger_never_reads_the_footer_as_a_contract():
    deal = {"id": "d1", "stage": "FLOOR_CONFIRMED", "street": "14 Example Ave"}
    deal_ledger.apply_message(deal, who="agent@brokerage.example.com", role="seller", text=FOOTER, message_id="<m1>",
                              now=datetime(2026, 12, 9, 15, tzinfo=timezone.utc))
    assert deal["stage"] != "UNDER_CONTRACT"


def test_the_sms_path_uses_the_same_stripper():
    import inspect

    from engine import sms_negotiator
    assert "hot_reply_alerts.strip_boilerplate(message.text)" in inspect.getsource(sms_negotiator._seller)
