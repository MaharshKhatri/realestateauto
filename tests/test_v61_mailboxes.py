"""v6.1 items 1 and 5: every healthy mailbox fills; the fragile one pauses above 5% and verifies every address before it sends.

Dec 8: the primary sent 23 of 28 while nine of the other ten sent 2-3 of 24-28 with 1,221 deals and 209 partners queued. Causes found in the
code: the reply pass held every cold send while it ran, pool mailboxes were held for deals while partner notes waited (hold_pools), and a
refused pick (local hours, a domain limit) was picked again every tick with one send a tick."""
from __future__ import annotations

from datetime import timedelta

from test_national_autopilot import SAT, item, make_pool, na  # noqa: F401 - fixtures

WEEKDAY = SAT - timedelta(days=5)                  # Monday 2026-11-16 09:00 ET


def test_the_reply_pass_no_longer_blocks_cold_sends_by_default(na):  # noqa: F811
    assert na.REPLY_PASS_BLOCKS_SEND is False


def test_a_pool_mailbox_sends_a_deal_while_partner_notes_wait(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 2)
    deal = item(na, id="D1", street="14 Example Ave", to="agent@brokerone.example.com")
    first = na.tick_send(SAT.replace(hour=10), queue=[deal], partner_queue=[])
    assert first["action"] == "sent"
    assert first["account"] in {"primary", "pool1", "pool2"}


def test_ranked_senders_prefers_the_mailbox_furthest_behind_and_never_waits_for_the_primary(na):  # noqa: F811
    prim = na.Account("primary", "operator@example.com", "pw", True)
    a = na.Account("pool1", "pool1@example.com", "pw")
    b = na.Account("pool2", "pool2@example.com", "pw")
    now = WEEKDAY.replace(hour=14)
    used, caps = {"primary": 0, "pool1": 2, "pool2": 15}, {"primary": 28, "pool1": 24, "pool2": 24}
    order = na.ranked_senders("deal", [prim, a, b], used, caps, {}, per_account=5, fragile=frozenset(), to="x@agent.example.com",
                              st={}, now=now, fleet=3)
    assert [x.id for x in order][:2] == ["primary", "pool1"]           # the most room against the time left goes first
    assert b in order                                                  # nobody is held back
    full = na.ranked_senders("deal", [prim, a], {"primary": 28, "pool1": 2}, caps, {}, per_account=5, fragile=frozenset(),
                             to="x@agent.example.com", st={}, now=now, fleet=3)
    assert [x.id for x in full] == ["pool1"]                           # a full primary never holds a deal back


def test_a_fragile_mailbox_never_writes_to_a_custom_domain(na):  # noqa: F811
    a = na.Account("pool2", "maharshkhatrirealestate@example.com", "pw")
    order = na.ranked_senders("deal", [a], {}, {"pool2": 24}, {}, per_account=5, fragile=frozenset({"pool2"}),
                              to="x@brokerage.example.com", st={}, now=WEEKDAY.replace(hour=11), fleet=1)
    assert order == []


def _bounces(na, st, account, sent, bounced, now):
    st.setdefault("sends", [])
    st.setdefault("bounce_events", [])
    for i in range(sent):
        st["sends"].append({"id": f"S{account}{i}", "to": f"a{i}@x{i}.example.com", "status": "sent", "account": account,
                            "timestamp": na.utc_iso(now - timedelta(hours=10 + i))})
    for i in range(bounced):
        st["bounce_events"].append({"email": f"a{i}@x{i}.example.com", "kind": "hard", "account": account,
                                    "ts": na.utc_iso(now - timedelta(hours=5))})


def test_the_fragile_mailbox_pauses_above_5_percent_and_not_at_it(na):  # noqa: F811
    now = WEEKDAY.replace(hour=12)
    acct = na.Account("pool2", "pool2@example.com", "pw")
    st: dict = {}
    _bounces(na, st, "pool2", 20, 1, now)                              # 5.0%: not over the line
    assert na.fragile_paused(st, acct, now) == ""
    st2: dict = {}
    _bounces(na, st2, "pool2", 18, 2, now)                             # 11.1%: Dec 9's rate
    assert "cold mail paused" in na.fragile_paused(st2, acct, now)
    assert na.FRAGILE_PAUSE_RATE == 0.05


def test_capacity_lines_report_used_over_cap_and_flag_healthy_mailboxes_under_half(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 2)
    now = WEEKDAY.replace(hour=14)
    st = na.load_state()
    rows = na.mailbox_capacity(st, now)
    assert {r["id"] for r in rows} == {"primary", "pool1", "pool2"}
    assert all(r["used"] == 0 and r["cap"] >= 0 for r in rows)
    lines = na.capacity_lines(st, now)
    assert lines[0].startswith("Mailboxes (sent in 24 h / cap): 0/")
    assert any("<- under 50%" in ln for ln in lines[1:])


def test_a_fragile_mailbox_needs_a_fresh_safe_verdict_before_it_sends(na, monkeypatch):  # noqa: F811
    from engine import email_verifier
    accts = make_pool(na, monkeypatch, 1)
    seen = []

    def verify(email, cache_path=None, *, patient=False):
        seen.append((email, patient))
        return {"verdict": "CATCH_ALL_OR_SMS_ONLY"}
    monkeypatch.setattr(email_verifier, "verify", verify)
    monkeypatch.setattr(na, "fragile_ids", lambda st, accounts, now: frozenset({"pool1"}))
    monkeypatch.setattr(na, "fragile_cap", lambda st, account, now: 3 if account.id == "pool1" else None)
    monkeypatch.setattr(na, "load_accounts", lambda: [accts[1]])
    monkeypatch.setattr(na, "recipient_verdict", lambda row: na.VERDICT_SAFE)      # the ordinary gate passes; the fragile one re-checks
    deal = item(na, id="F1", street="15 Example Ave", to="someone@gmail.com")
    out = na.tick_send(SAT.replace(hour=10), queue=[deal], partner_queue=[])
    assert out["action"] != "sent" and not na.sent_mail
    assert seen and all(p is True for _e, p in seen)
