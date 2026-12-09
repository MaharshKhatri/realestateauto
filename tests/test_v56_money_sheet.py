"""v5.6 item 20: the 8:15 AM money call sheet: every warm thread ranked by (ceiling - seller floor) x stage odds, with name, phone, house,
last said and one spoken line; phones in full only in the self-mail, last four digits on /desk."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from engine import deal_ledger, money_sheet

NOW = datetime(2026, 12, 9, 13, 15, tzinfo=timezone.utc)        # 8:15 AM ET


def deal(i, *, stage, floor, ceiling, days=1, **extra):
    return {"id": f"d{i}", "street": f"{i}00 Elm St", "state": "OH", "stage": stage, "agent_name": f"Agent{i} Smith", "agent_phone": f"614555010{i}",
            "underwriting": {"flip_max": ceiling}, "facts": {"price_floor": floor} if floor else {}, "last_said": f"words {i}",
            "last_seller_at": (NOW - timedelta(days=days)).isoformat(), **extra}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    deals = {d["id"]: d for d in (
        deal(1, stage="FLOOR_CONFIRMED", floor=60000, ceiling=100000),            # 40,000 x .25 = 10,000
        deal(2, stage="WALKTHROUGH_BOOKED", floor=90000, ceiling=110000),         # 20,000 x .60 = 12,000
        deal(3, stage="CONDITION_KNOWN", floor=0, ceiling=100000),                # no floor: after the priced ones
        deal(4, stage="FLOOR_CONFIRMED", floor=150000, ceiling=100000),           # over our ceiling
        deal(5, stage="DEAD", floor=50000, ceiling=100000),                       # dead: never on the sheet
        deal(6, stage="FLOOR_CONFIRMED", floor=50000, ceiling=100000, days=30),   # cold: older than 21 days
    )}
    file = tmp_path / "deals_ledger.json"
    file.write_text(json.dumps({"deals": deals}))
    monkeypatch.setattr(deal_ledger, "path", lambda: file)
    return file


def test_ranked_by_spread_times_stage_odds(ledger):
    sheet = money_sheet.rows(NOW)
    assert [r["id"] for r in sheet[:2]] == ["d2", "d1"] and {r["id"] for r in sheet} == {"d1", "d2", "d3", "d4"}
    assert sheet[0]["score"] == 12000 and sheet[1]["score"] == 10000


def test_each_row_has_the_call_facts_and_a_spoken_line(ledger):
    by = {r["id"]: r for r in money_sheet.rows(NOW)}
    assert by["d1"]["script"] == '"Hi Agent1, Maharsh Khatri about 100 Elm St. I can do $60,000 cash as-is with a 14-21 day close. Can we lock it in today?"'
    assert by["d3"]["script"].endswith('What does the seller need to net on an as-is cash close?"')
    assert by["d4"]["script"].endswith('Is the seller still at $150,000, or is there any room for an as-is cash close?"')
    text = money_sheet.body(money_sheet.rows(NOW), NOW)
    assert "(614) 555-0102" in text and "Last said: words 2" in text and "nothing on this sheet was sent to anyone" in text


def test_the_hook_mails_the_operator_at_8_15(ledger, monkeypatch):
    sent = []
    from engine import desk_alerts
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **k: sent.append((kind, entity, body)) or True)
    assert money_sheet.run(NOW) == 4
    assert sent[0][0] == "MONEY-SHEET" and sent[0][1] == "Wed Dec 9: 4 call(s)" and desk_alerts.IMMEDIATE["MONEY-SHEET"] == "MONEY-SHEET"
    import sys
    sys.path.insert(0, "scripts")
    import national_autopilot as na
    assert na.HOOKS["money_sheet"] == {"at": ((8, 15),)} and "engine/money_sheet.py" in na.HOOK_MODULES
    assert na.hook_slot("money_sheet", NOW, None) == "2026-12-09T08:15" and na.hook_slot("money_sheet", NOW - timedelta(hours=1), None) is None


def test_desk_shows_the_same_list_with_four_digit_phones(ledger):
    from engine import desk
    rows = desk._money_rows(NOW)
    assert [r["id"] for r in rows[:2]] == ["d2", "d1"]
    page = desk._table(["phone"], [[desk._last4(r["phone"])] for r in rows])
    assert "…0102" in page and "6145550102" not in page


def test_last_said_is_recorded_on_a_seller_message():
    d = {"id": "x", "stage": "INQUIRY"}
    deal_ledger.apply_message(d, who="agent@x.test", role="seller", text="Seller needs to net\n 90k.", message_id="m1", now=NOW)
    assert d["last_said"] == "Seller needs to net 90k."
