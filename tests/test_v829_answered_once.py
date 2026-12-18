"""v8.2.9 (Dec 18): a reply-engine pass that crashed after SMTP (a bare "," read as a seller number) left its scheduled item on disk, and every
later pass sent the same reply again (6 identical replies on one thread, 3 on another). Two fixes: the seller-number reader never raises, and a
source message is answered once per mailbox, checked against the outbox and the send log that are written at SMTP time."""
from __future__ import annotations

import copy
from datetime import timedelta

import pytest

from engine import deal_ledger, send_lockdown
from test_auto_negotiator import MON_10, FakeIO, good_body, hub, inb, seed  # noqa: F401  (the reply-engine fixture)


@pytest.mark.parametrize("text", ["The asking price is, we are open to offers.", "Bottom line is, no.", "Floor is,", "rent is ,.",
                                  "seller wants, honestly, a fair number"])
def test_a_bare_comma_after_a_price_word_is_no_number_and_never_a_crash(text):
    assert deal_ledger.seller_number(text) is None
    deal_ledger.facts(text)                                        # the deal observation that crashed every pass


def test_a_comma_before_the_figure_still_reads_the_figure():
    assert deal_ledger.seller_number("Asking price is, $120,000 firm") == 120_000
    assert deal_ledger.seller_number("Bottom line is 95k") == 95_000


def _crash_after_send(hub, when):
    """One pass sends the scheduled reply; the pass then 'crashes' before saving, so the next pass starts from the stale copy."""
    seed(hub)
    hub.an.schedule_reply(inb(hub, "Yes available."), good_body(hub), MON_10 - timedelta(hours=1))
    stale = copy.deepcopy(hub.an.load_state())
    io = FakeIO(hub)
    na = hub.na
    hub.an.run_scheduled(MON_10, io=io, st=copy.deepcopy(stale), st_main=na.load_state(), idx=hub.an.build_index(na.load_state(), [], []), out={})
    assert len(io.sent) == 1
    io2, out = FakeIO(hub), {}
    hub.an.run_scheduled(when, io=io2, st=stale, st_main=na.load_state(), idx=hub.an.build_index(na.load_state(), [], []), out=out)
    return io2, stale, out


def test_a_scheduled_reply_is_never_sent_twice_after_a_crash_before_saving(hub):
    io2, stale, out = _crash_after_send(hub, MON_10 + timedelta(minutes=30))
    assert io2.sent == [] and stale["scheduled"] == [] and out.get("scheduled_duplicate") == 1


def test_old_rule_sent_it_again(hub, monkeypatch):
    monkeypatch.setattr(hub.an, "ANSWERED_ONCE", False)
    io2, _, _ = _crash_after_send(hub, MON_10 + timedelta(minutes=30))
    assert len(io2.sent) == 1                                      # the Dec 18 duplicate


def test_another_mailbox_a_failed_send_and_an_expired_window_do_not_count(hub):
    seed(hub)
    m = inb(hub, "Yes available.")
    na = hub.na
    entry = {"in_reply_to": m.message_id}
    other = na.outbox_add(message_id="<a@x>", mailbox="pool9", recipient=m.sender, kind="reply", now=MON_10, extra={"log_entry": entry})
    na.outbox_update(other["intent_id"], MON_10, status="CONFIRMED_SENT")
    intent = na.outbox_add(message_id="<b@x>", mailbox=m.mailbox, recipient=m.sender, kind="reply", now=MON_10, extra={"log_entry": entry})
    na.outbox_update(intent["intent_id"], MON_10, status="CONFIRMED_FAILED")
    assert hub.an.already_answered(m, MON_10 + timedelta(minutes=5)) == ""
    sent = na.outbox_add(message_id="<c@x>", mailbox=m.mailbox, recipient=m.sender, kind="reply", now=MON_10, extra={"source_message_id": m.message_id})
    na.outbox_update(sent["intent_id"], MON_10, status="CONFIRMED_SENT")
    assert "already answered" in hub.an.already_answered(m, MON_10 + timedelta(minutes=5))
    assert hub.an.already_answered(m, MON_10 + timedelta(days=4)) == ""           # a check-in days later is a new answer
    assert hub.an.already_answered(m, MON_10, operator_send=True) == ""           # the operator's own reply by hand is never held


def test_a_send_log_row_counts_and_an_operator_scheduled_reply_is_still_held(hub):
    seed(hub)
    m = inb(hub, "Yes available.")
    na = hub.na
    na._append_log({"message_id": "<d@x>", "to": m.sender, "account": m.mailbox, "in_reply_to": m.message_id, "status": "sent",
                    "timestamp": na.utc_iso(MON_10)}, na.LOG_PATH)
    assert "send log" in hub.an.already_answered(m, MON_10 + timedelta(hours=1))
    io = FakeIO(hub)
    with send_lockdown.operator():
        res = hub.an.send_reply(m, good_body(hub), io=io, st=na.load_state(), idx=hub.an.build_index(na.load_state(), [], []),
                                now=MON_10 + timedelta(hours=1), once=True)
    assert res.duplicate and io.sent == []
