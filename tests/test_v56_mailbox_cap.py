"""v5.6 item 10: every path that sends from a mailbox (cold, Touch-2, priority desk, metro pitches, offer letters, AI and scheduled
replies) counts against ONE rolling 24-hour ledger capped by account_cap. Dec 8: the primary sent 37 against a cap of 28."""
from datetime import timedelta, timezone

import pytest

from engine import deal_ledger, desk_dispatch, desk_state, mailbox_pool, offer_letter, outreach_policy
from test_auto_negotiator import MON_10, FakeIO, check, hub  # noqa: F401 - fixture
from test_v52_autonomous_sms import live  # noqa: F401 - fixture

KINDS = [  # (record fields) one of each path that writes the ledger
    {"kind": "deal", "subject": "Is 1 Main St still available?"},
    {"kind": "touch2", "subject": "Re: 1 Main St"},
    {"kind": "reply", "wave": "reply", "subject": "Re: 2 Main St"},
    {"kind": "dispo", "dispo_kind": "metro_pitch", "subject": "Cash investor lead in Columbus, OH"},
    {"kind": "reply", "item": "loi", "subject": "Non-binding cash offer for 3 Main St"},
    {"kind": "reply", "scenario": "SCHEDULED_MANUAL", "subject": "Re: 4 Main St"},
    {"kind": "dispo", "dispo_kind": "reply", "subject": "Re: buyer thread"},
]


def primary(na):
    return na.Account("primary", "operator@gmail.com", "pw", True)      # an established Gmail primary: cap 28


def record(na, st, i, when):
    st.setdefault("sends", []).append({**KINDS[i % len(KINDS)], "to": f"person{i}@example.org", "status": "sent",
                                       "account": "primary", "timestamp": na.utc_iso(when - timedelta(minutes=60 - i))})


def test_thirty_mixed_sends_from_the_primary_the_29th_is_refused(hub):  # noqa: F811
    na = hub.na
    acct = primary(na)
    st = {"sends": [], "accounts": {}}
    assert na.account_cap(acct, st, MON_10) == 28
    outcomes = []
    for i in range(30):
        refused = na.daily_cap_block(acct, st, MON_10)
        outcomes.append(not refused)
        if not refused:
            record(na, st, i, MON_10)
    assert outcomes[:28] == [True] * 28 and outcomes[28:] == [False, False]
    assert na.mailbox_sends_24h(st, MON_10, "primary") == 28
    assert "24-hour cap reached (28/28" in na.daily_cap_block(acct, st, MON_10)


def test_sends_older_than_24_hours_free_the_cap(hub):  # noqa: F811
    na = hub.na
    st = {"sends": []}
    for i in range(28):
        record(na, st, i, MON_10 - timedelta(hours=25))
    assert not na.daily_cap_block(primary(na), st, MON_10)
    assert na.mailbox_sends_24h(st, MON_10, "pool1") == 0


def test_gmail_sent_external_count_also_fills_the_cap(hub):  # noqa: F811
    na = hub.na
    assert na.daily_cap_block(primary(na), {"sends": []}, MON_10, gmail_external=28)


def full(na):
    st = na.load_state()
    for i in range(28):
        record(na, st, i, MON_10)
    na.save_state(st)
    return st


def test_an_ai_reply_is_refused_at_the_cap_and_retried_later(hub):  # noqa: F811
    na = hub.na
    full(na)
    res, _ = check(hub, auto=True, mailbox="primary", account="primary")
    assert not res.ok and any("24-hour cap reached" in p for p in res.problems)
    assert res.retry                                       # timing: a scheduled / AI reply waits, it is not dropped


def test_offer_letter_finds_no_mailbox_at_the_cap(hub, live, monkeypatch):  # noqa: F811
    na = hub.na
    full(na)
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")
    acct = primary(na)
    monkeypatch.setattr(na, "load_accounts", lambda: [acct])
    monkeypatch.setattr(na, "ownership_block", lambda: None)
    monkeypatch.setattr(na, "reply_window_open", lambda *_: True)
    monkeypatch.setattr(mailbox_pool, "ready", lambda *_: True)
    monkeypatch.setattr(na, "send_smtp", lambda *a, **k: pytest.fail("sent past the cap"))
    key = deal_ledger.upsert("751 Sunbury Rd", "OH", MON_10, city="Columbus", ask=125000, stage="FLOOR_CONFIRMED",
                             agent_email="agent@example.test", underwriting={"flip_max": 160000})
    ident = offer_letter.enqueue(key, "agent@example.test", 100000, MON_10)
    assert offer_letter.dispatch(key, ident, MON_10) == "pending"


def test_desk_dispatch_reply_is_refused_at_the_cap(hub, live, monkeypatch):  # noqa: F811
    na = hub.na
    st = full(na)
    monkeypatch.setattr(na, "send_smtp", lambda *a, **k: pytest.fail("sent past the cap"))
    monkeypatch.setattr(mailbox_pool, "ready", lambda *_: True)
    monkeypatch.setattr(mailbox_pool, "domain_room", lambda *_: True)
    monkeypatch.setattr(outreach_policy, "open_now", lambda *_: True)
    key = deal_ledger.upsert("751 Sunbury Rd", "OH", MON_10, city="Columbus", ask=125000, stage="FLOOR_CONFIRMED",
                             agent_email="agent@example.test")
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal_ledger.enqueue(doc["deals"][key], "reply", "agent@example.test", "Thanks, Friday works.", "evt",
                            thread={"message_id": "<t@x>", "sender": "agent@example.test", "subject": "751 Sunbury Rd", "mailbox": "primary"})
    acct = primary(na)
    assert desk_dispatch.dispatch(MON_10, [acct], st, {"primary": 0}, {"primary": 28}) is None
