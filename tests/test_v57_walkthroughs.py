"""v5.7 item 1: walkthrough rescue. Real phrasing from the 2026-12-09 SMS history (streets and names invented)."""
from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from engine import deal_ledger as dl, walkthroughs as wt
from test_v52_autonomous_sms import SELLER, live, seller_deal  # noqa: F401 - fixture

WED = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)            # Wednesday 10 AM ET
THU_2PM = datetime(2026, 12, 10, 19, 0, tzinfo=UTC)       # Thursday 2 PM ET (Detroit)


def _our_text(live, body, at):
    con = sqlite3.connect(live.path / "sms_compliance.db")
    con.execute("INSERT INTO sms_history(id, phone, sender, body, at) VALUES (?,?,?,?,?)",
                (f"out-{at.timestamp()}", SELLER, "+15135550100", body, at.isoformat()))
    con.commit()
    con.close()


def _confirmed(live):
    key = seller_deal()
    live.now[0] = WED
    _our_text(live, "Yes, I'm a principal buyer interested in it. Could we walk it Thursday at 2 PM to firm up an as-is cash number?", WED)
    live.inbound("Yes all set for a walk through at 2pm Thursday")
    assert wt.backfill(live.now[0])["confirmed"] == 1
    return key


def test_backfill_reads_our_offer_and_their_yes(live):
    key = _confirmed(live)
    row = wt.get(key)
    assert row["status"] == "confirmed" and datetime.fromisoformat(row["slot"]) == THU_2PM
    assert dl.doc()["deals"][key]["sms_walkthrough_slot"] == row["slot"]         # the buyer flow books against it
    assert wt.backfill(live.now[0]) == {"proposed": 0, "confirmed": 1, "skipped": 0, "dropped": 0}   # idempotent: one row per deal
    assert len(wt.rows()) == 1


def test_an_offer_with_no_answer_makes_no_row_and_an_alternate_time_is_read(live):
    key = seller_deal()
    live.now[0] = WED
    _our_text(live, "Could we walk it Thursday at 2 PM to confirm the scope?", WED)
    wt.backfill(WED)
    assert wt.get(key) is None                                   # v6.2c-3: our own unanswered offer of a time is never a walkthrough
    live.inbound("I can meet you at 1 or 130")
    wt.backfill(live.now[0])
    row = wt.get(key)
    # v6.2 step 3c: no day in their answer, so their time is read on our day as a PROPOSAL; confirmed needs their day + time and a yes
    assert row["status"] == "proposed" and datetime.fromisoformat(row["slot"]).astimezone(UTC) == THU_2PM - timedelta(hours=1)


def test_no_walker_at_t_minus_20h_sends_one_rescue_text_then_monday(live):
    key = _confirmed(live)
    live.now[0] = THU_2PM - timedelta(hours=19, minutes=30)
    before = len(live.sent)
    assert wt.tick(live.gateway, live.now[0])["rescued"] == 1
    assert live.sent[-1]["text"].startswith("Before Thursday, could the seller send a short recorded phone "
                                            "video")                         # v6.2c-2 recorded video; v6.8: no "Something came up"
    assert "Monday at the same time" in live.sent[-1]["text"] and "FaceTime" not in live.sent[-1]["text"]
    wt.tick(live.gateway, live.now[0] + timedelta(minutes=30))
    assert len(live.sent) == before + 1                                          # one text per slot
    live.inbound("Monday works for me")
    assert "Monday at 2 PM" in live.sent[-1]["text"]
    row = wt.get(key)
    assert row["status"] == "rescheduled" and row["reschedules"] == 1
    assert datetime.fromisoformat(row["slot"]).astimezone(UTC) == THU_2PM + timedelta(days=4)
    assert dl.doc()["deals"][key]["sms_walkthrough_slot"] == row["slot"]


def test_a_second_miss_is_the_video_walk_only(live):
    key = _confirmed(live)
    wt.upsert(key, WED, status="rescheduled", reschedules=1, slot=(THU_2PM + timedelta(days=4)).isoformat())
    live.now[0] = THU_2PM + timedelta(days=4) - timedelta(hours=19)
    live.inbound("Just confirming Monday")
    live.now[0] += timedelta(minutes=15)
    wt.tick(live.gateway, live.now[0])
    assert live.sent[-1]["text"] == wt.VIDEO_ONLY and wt.get(key)["status"] == "video_offered"


def test_video_yes_closes_it(live):
    key = _confirmed(live)
    live.now[0] = THU_2PM - timedelta(hours=19)
    wt.tick(live.gateway, live.now[0])
    live.inbound("Sure, FaceTime is fine")
    assert live.sent[-1]["text"] == wt.VIDEO_THANKS and wt.get(key)["status"] == "video"


def test_buyers_are_asked_to_walk_it_first_and_the_agent_gets_the_walker(live, monkeypatch):
    from engine import anthropic_dispo_brain as brain
    buyer = {"name": "Pat Walker", "email": "pat@buyers.example.com", "email_verdict": "SAFE_TO_EMAIL", "market": "Detroit, MI",
             "state": "MI", "phone": ""}
    monkeypatch.setattr(brain, "registry", lambda: [buyer])
    key = _confirmed(live)
    assert wt.tick(live.gateway, live.now[0])["pitched"] == 1
    pitch = next(a for a in dl.doc()["deals"][key]["actions"].values() if a["kind"] == "pitch" and a["to"] == buyer["email"])
    assert "Could you walk it Thursday at 2 PM with the listing agent?" in pitch["body"] and "Confirmed" in pitch["body"]
    assert "Woodland" not in pitch["body"] and "48201" not in pitch["body"] and "Drew" not in pitch["body"]
    assert wt.tick(live.gateway, live.now[0])["pitched"] == 0                    # each buyer once per slot
    wt.set_walker(key, buyer["email"], buyer["name"], THU_2PM, live.now[0])
    live.now[0] += timedelta(minutes=15)
    assert wt.tick(live.gateway, live.now[0])["agent_told"] == 1
    assert live.sent[-1]["text"] == ("My buying partner Pat will walk it Thursday at 2 PM, arriving between 2:00 PM and 2:15 PM. "
                                     "Thanks for setting it up.")
    live.now[0] = THU_2PM - timedelta(hours=19)
    assert wt.tick(live.gateway, live.now[0])["rescued"] == 0                    # a walker: no rescue text


def test_no_in_person_slot_is_proposed_without_a_walker(live, monkeypatch):
    from engine import anthropic_dispo_brain as brain
    monkeypatch.setattr(brain, "registry", lambda: [])
    seller_deal()
    live.inbound("It is vacant. When do you want to see it?")
    reply = live.sent[-1]["text"]
    assert "2 PM" not in reply and "Thursday" not in reply
    assert wt.walk_ask({"city": "Detroit", "state": "MI"}, WED) == wt.VIDEO_ASK
    monkeypatch.setattr(brain, "registry", lambda: [{"name": "Pat Walker", "market": "Detroit, MI", "state": "MI"}])
    assert wt.walk_ask({"city": "Detroit", "state": "MI"}, WED) == ("Could you send a short recorded phone video of each room plus the roof, "
                                                                    "furnace, water heater and basement, or would it be easier for my local "
                                                                    "investment partner to walk it on the lockbox?")  # 2026-12-12: Michigan wording


def test_a_phone_only_buyer_gets_a_text_confirms_says_yes_and_becomes_the_walker(live, monkeypatch):
    from engine import anthropic_dispo_brain as brain
    from test_v52_autonomous_sms import BUYER
    buyer = {"name": "Lee Walker", "phone": BUYER, "market": "Detroit, MI", "state": "MI", "email": ""}
    monkeypatch.setattr(brain, "registry", lambda: [buyer])
    key = _confirmed(live)
    live.now[0] += timedelta(minutes=15)
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")                                   # as on the VM
    with sqlite3.connect(live.path / "sms_compliance.db") as con:              # v8.3.0: a proactive pitch needs recorded permission
        con.execute("INSERT OR REPLACE INTO consent(phone, sms_permitted, consent_source, timezone, updated_at) VALUES (?,?,?,?,?)",
                    (BUYER, 1, "operator_attested", "America/Detroit", live.now[0].isoformat()))
    assert wt.tick(live.gateway, live.now[0])["pitched"] == 1
    pitch = live.sent[-1]
    assert pitch["to"] == BUYER and "Could you walk it Thursday at 2 PM with the listing agent?" in pitch["text"]
    assert "Woodland" not in pitch["text"] and "48201" not in pitch["text"]
    live.inbound("Confirmed", who=BUYER, number=pitch["from"], step=120)       # answered on the number that texted them
    assert "Woodland" in live.sent[-1]["text"] and "Thursday at 2" in live.sent[-1]["text"]   # the address only after Confirmed
    live.inbound("Yes, I can walk it then", who=BUYER, number=pitch["from"], step=120)
    row = wt.get(key)
    assert row["status"] == "walker_booked" and row["walker_name"] == "Lee"
    live.now[0] += timedelta(minutes=15)
    assert wt.tick(live.gateway, live.now[0])["agent_told"] == 1
    assert live.sent[-1]["to"] == SELLER and live.sent[-1]["text"].startswith("My buying partner Lee will walk it Thursday at 2 PM")


def test_backfill_skips_numeric_and_null_timestamps_without_crashing(live):
    """2026-12-09 on the VM: sms_history.at held epoch numbers / NULL and fromisoformat took the SMS worker down."""
    key = seller_deal()
    live.now[0] = WED
    con = sqlite3.connect(live.path / "sms_compliance.db")
    con.execute("INSERT INTO sms_history(id, phone, sender, body, at) VALUES (?,?,?,?,?)",
                ("out-blank", SELLER, "+15135550100", "Could we walk it Friday at 2 PM?", ""))   # NOT NULL here; NULL is in the unit test below
    con.execute("INSERT INTO sms_history(id, phone, sender, body, at) VALUES (?,?,?,?,?)",
                ("out-epoch", SELLER, "+15135550100", "Could we walk it Thursday at 2 PM to confirm the scope?", WED.timestamp()))
    con.commit()
    con.close()
    counts = wt.backfill(WED)                                    # no TypeError
    assert counts["proposed"] == 0 and wt.get(key) is None        # read, but nobody answered it (v6.2c-3)
    live.now[0] = WED + timedelta(minutes=5)
    live.inbound("Sure, that works")
    counts = wt.backfill(live.now[0])
    assert counts["proposed"] == 1                               # the epoch row (stored as text by the column) was read; the blank one skipped
    assert datetime.fromisoformat(wt.get(key)["slot"]) == THU_2PM


def test_stored_timestamps_parse_defensively():
    assert wt._when_stored(None) is None and wt._when_stored("") is None and wt._when_stored("not a date") is None
    assert wt._when_stored(WED.timestamp()) == WED
    assert wt._when_stored(int(WED.timestamp() * 1000)) == WED                  # milliseconds
    assert wt._when_stored(str(int(WED.timestamp()))) == WED                     # epoch as text
    assert wt._when_stored("2026-12-09T15:00:00Z") == WED
    assert wt._when_stored("2026-12-09T15:00:00") == WED                         # naive = UTC
    assert wt._when_stored(True) is None


def test_rows_an_earlier_backfill_made_from_our_unanswered_text_are_retired(live):
    """v6.2c-3: 2026-12-09 backfill turned our own "could we walk it Thursday at 2 PM?" into rows the rescue text then fired on."""
    key = seller_deal()
    live.now[0] = WED
    _our_text(live, "Could we walk it Thursday at 2 PM to confirm the scope?", WED)
    wt.upsert(key, WED, agent_phone=SELLER, slot=THU_2PM.isoformat(), status="proposed", source="sms_out")   # the old behaviour's row
    counts = wt.backfill(WED)
    assert counts["dropped"] == 1 and wt.get(key)["status"] == "dropped"
    live.now[0] = THU_2PM - timedelta(hours=19, minutes=30)
    before = len(live.sent)
    assert wt.tick(live.gateway, live.now[0])["rescued"] == 0 and len(live.sent) == before     # no rescue text about it
    assert wt.backfill(live.now[0])["dropped"] == 0                                             # and it stays retired
