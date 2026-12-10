"""v6.6 capacity: the conversation gate never lowers total sends. With 11 mailboxes and enough fresh agents a simulated day still fills
every mailbox's cap; an agent with 4 listings gets ONE first touch and the other three are held (counted out of the sendable depth, so
the refill tops up), never dropped."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta

from test_national_autopilot import BODY, SAT, make_pool, na, run_pool_day, write_deals  # noqa: F401 - fixtures

from engine import conversation as cv

WEEKDAY = (SAT - timedelta(days=5)).replace(hour=8, minute=30)     # Monday 2026-11-16 08:30 ET


def _day(na, monkeypatch, enabled):  # noqa: F811
    monkeypatch.setattr(cv, "ENABLED", enabled)
    make_pool(na, monkeypatch, 10)
    write_deals(na, 400)
    run_pool_day(na, start=WEEKDAY, step=2, ticks=290)
    return Counter(box for box, _to in na.sent_by)


def test_every_mailbox_reaches_its_cap_with_the_gate_on(na, monkeypatch):  # noqa: F811
    by_box = _day(na, monkeypatch, True)
    st = na.load_state()
    caps = {a.id: na.account_cap(a, st, WEEKDAY) for a in na.load_accounts()}
    assert len(caps) == 11
    for acct, cap in caps.items():
        assert by_box[acct] == cap, (acct, by_box[acct], cap)


def test_four_listings_of_one_agent_get_one_first_touch_and_three_holds(na, monkeypatch):  # noqa: F811
    make_pool(na, monkeypatch, 1)
    agent = "pat.example@brokerage.example.com"
    items = [na.finish_item({"id": f"P{i}", "street": f"{10 + i} Example St", "state": "OH", "to": agent if i < 4 else f"a{i}@b{i}.example.com",
                             "subject": f"{10 + i} Example St", "body": BODY.format(first="Pat", street=f"{10 + i} Example St"),
                             "ask": 80_000, "cash_buyer_max": 120_000, "check70": 90_000}) for i in range(8)]
    na.atomic_write_json(na.QUEUE_PATH, {"items": items, "skip": [], "use_alternates": []})
    (na.DROPS / "SEND_WAVE4_AUDITED.md").write_text("# empty wave\n", encoding="utf-8")
    run_pool_day(na, start=WEEKDAY, step=2, ticks=200)
    to_agent = [to for _box, to in na.sent_by if agent in str(to)]
    assert len(to_agent) == 1
    assert len(na.sent_by) == 5                                        # the 4 other agents + one listing of Pat's: nothing else lost
    held = [i for i in items if i["to"] == agent and i["id"] not in {r.get("item") for r in na.load_state()["sends"]}]
    ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
    reasons = [na.refusal(i, ctx, WEEKDAY + timedelta(hours=2)) for i in held]
    assert all(r and r[0] in ("hold", "permanent") for r in reasons)
