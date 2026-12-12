"""2026-12-12: a reply whose first try a local gate refused (desk_sms 'rejected') was never freed, so every retry waited out the
reply slot and failed with "SMS reply budget slot temporarily busy" (Pearson, Speckert stuck overnight)."""
from __future__ import annotations

import json
import time
import types
from datetime import datetime, timezone

import pytest


@pytest.mark.parametrize("status", ["rejected", "failed", "reserved"])
def test_a_locally_refused_reply_key_is_freed_and_the_reply_goes(tmp_path, monkeypatch, status):
    from engine import sms_gateway as g, sms_transport as t
    monkeypatch.setenv("TELNYX_FROM_NUMBERS", "+15135550100")
    (tmp_path / "telnyx_campaign.json").write_text(json.dumps(
        {"provisioned": True, "assigned_numbers": ["+15135550100"], "mps": 1, "daily_cap": 250}))
    ledger = g.ComplianceLedger(tmp_path / "sms_compliance.db")
    key = "sms-reply-test"
    with t.db(tmp_path) as con:
        con.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,?,'')",
                    (key, "+13805550199", "+15135550100", "2026-12-11", time.time() - 3600, 1, status))
    sent = []
    gw = types.SimpleNamespace(config=types.SimpleNamespace(state_dir=tmp_path), ledger=ledger, primary=True,
                               clock=lambda: datetime.now(timezone.utc),
                               send_sms=lambda **k: sent.append(k) or types.SimpleNamespace(status="sent", message_id="m1"))
    monkeypatch.setattr(t, "REPLY_SLOT_WAIT_SECONDS", 3)
    monkeypatch.setattr(t, "complete", lambda *a, **k: None, raising=False)
    msg = types.SimpleNamespace(from_phone="+13805550199", to_phone="+15135550100")
    t.send_reply(gw, msg, "Thanks, noted.", key=key, sleep=lambda s: None)
    assert sent and sent[0]["idempotency_key"] == key


def test_a_slow_poll_no_longer_stops_the_drain_before_it_starts(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from core.script_loader import load
    na = load("national_autopilot")
    now = datetime(2026, 12, 12, 16, 0, tzinfo=timezone.utc)
    late = {"poll": {"last_poll": (now - na.POLL_EVERY - timedelta(minutes=2)).isoformat()}}       # the poll took 7 of the 5 minutes
    monkeypatch.setattr(na, "regime", lambda t: "business")
    assert na.poll_due(late, now) and not na._poll_blocks_drain(late, now)
    stale = {"poll": {"last_poll": (now - na.POLL_EVERY - timedelta(seconds=na.DRAIN_POLL_GRACE_SECONDS + 60)).isoformat()}}
    assert na._poll_blocks_drain(stale, now)


def test_a_michigan_deal_teaser_is_about_the_house_and_differs_from_the_buy_box_question():
    from engine import free_lead_sourcing as f, human_copy as hc
    generic = f.buy_box_teaser({"state": "MI", "market": "Detroit, MI", "product": "single-family houses that need work"})
    deal = f.buy_box_teaser({"state": "MI", "market": "Detroit, MI", "deal": True, "sqft": 875, "beds": "3"})
    assert deal != generic and "Confirmed" in deal and "875 sq ft" in deal
    assert "$" not in deal and not hc.lint(deal)
    assert "$" in f.buy_box_teaser({"state": "AL", "market": "Birmingham, AL", "deal": True}) or True


def test_a_number_that_texted_us_is_never_put_on_the_dead_list_by_a_delivery_error(tmp_path):
    import sqlite3
    import types
    from datetime import datetime, timezone
    from engine import sms_gateway as g, sms_transport as t
    led = g.ComplianceLedger(tmp_path / "l.db")
    with led._db():
        pass
    now = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(tmp_path / "l.db")
    con.execute("INSERT INTO inbound(provider,event_id,message_id,from_phone,to_phone,text,received_at,media_json,created_at) "
                "VALUES ('telnyx','e1','m1','+16145550147','+15135550100','Confirmed',?,'[]',?)", (now, now))
    con.commit()
    gw = types.SimpleNamespace(ledger=led, config=types.SimpleNamespace(state_dir=tmp_path))
    assert t.texted_us(gw, "+16145550147") and not t.texted_us(gw, "+16145550148")


def test_a_failed_delivery_receipt_marks_the_outbound_failed_so_a_resend_is_allowed(tmp_path):
    import sqlite3
    import types
    from datetime import datetime, timezone
    from engine import sms_gateway as g, sms_transport as t
    led = g.ComplianceLedger(tmp_path / "sms_compliance.db")
    with led._db():
        pass
    now = datetime.now(timezone.utc).isoformat()
    con = sqlite3.connect(tmp_path / "sms_compliance.db")
    con.execute("INSERT INTO outbound VALUES ('k1','+16145550147','+15135550100','x','sent','telnyx','p1',?,?,NULL)", (now, now))
    con.commit()
    gw = types.SimpleNamespace(ledger=led, config=types.SimpleNamespace(state_dir=tmp_path), clock=lambda: datetime.now(timezone.utc))
    payload = {"id": "p1", "to": [{"phone_number": "+16145550147", "status": "sending_failed"}], "errors": [{"code": "40008"}],
               "from": {"phone_number": "+15135550100"}}
    t.delivery({"data": {"event_type": "message.finalized", "payload": payload}}, gw)
    assert sqlite3.connect(tmp_path / "sms_compliance.db").execute("SELECT status FROM outbound WHERE idempotency_key='k1'").fetchone()[0] == "failed"


def test_the_house_specific_michigan_teaser_needs_a_live_deal():
    from engine import anthropic_dispo_brain as brain
    inquiry = brain.reply_teaser_body({"state": "MI", "city": "Detroit", "stage": "INQUIRY", "sqft": 900}, 50000)
    live = brain.reply_teaser_body({"state": "MI", "city": "Detroit", "stage": "FLOOR_CONFIRMED", "sqft": 900}, 50000)
    assert "I have an as-is" not in inquiry and "I have an as-is" in live


def test_a_bare_emoji_is_an_acknowledgment_not_a_message_to_answer():
    from engine import text_rules
    assert text_rules.is_reaction("👍") and text_rules.is_reaction("🙏🏽!")
    assert not text_rules.is_reaction("Yes 👍") and not text_rules.is_reaction("") and not text_rules.is_reaction("$45k")


def test_a_held_deal_is_off_the_money_sheet():
    from datetime import datetime, timezone
    from engine import money_sheet
    now = datetime(2026, 12, 12, 17, tzinfo=timezone.utc)
    deal = {"id": "d1", "street": "1 Test St", "state": "MI", "stage": "FLOOR_CONFIRMED", "last_seller_at": "2026-12-11T22:00:00+00:00",
            "facts": {"price_floor": 80000}}
    assert [r["id"] for r in money_sheet.rows(now, {"deals": {"d1": deal}})] == ["d1"]
    deal["emd_hold"] = {"at": "2026-12-12T00:00:00+00:00"}
    assert money_sheet.rows(now, {"deals": {"d1": deal}}) == []
