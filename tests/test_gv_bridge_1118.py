"""engine/gv_bridge.py: Google Voice texts through Gmail, one state machine with e-mail (2026-11-18)."""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmReply
from engine import contact_guard as cg
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gv_bridge as gv
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import _world
from tests.test_partner_waterfall import _our_offer

ET = ZoneInfo("America/New_York")
OPEN = datetime(2026, 11, 19, 10, 0, tzinfo=ET)
NIGHT = datetime(2026, 11, 18, 21, 30, tzinfo=ET)
RELAY = "15551112222.17327428783.AbCd123@txt.voice.google.com"
MATTHEW = ("I'm going to pass for now. If you have a signed contract on a property in my area, please email it to me. "
           "Please contact me during the day.")
FOOTER = "\n\nTo respond to this text message, reply to this email or visit Google Voice.\nYOUR ACCOUNT\nhttps://voice.google.com"


class FakeClient:
    def __init__(self, msgs):
        self.msgs, self.asked = msgs, []

    def fetch_voice(self, since, wanted):
        return [m for m in self.msgs if wanted(gv.parse_gv_message(m["sender"], m["subject"], "x").peer10)]


def raw(text, mid="<gv1@voice>", sender=f'"Matthew" <{RELAY}>', subject="SMS from Matthew (732) 742-8783"):
    return {"sender": sender, "subject": subject, "body": text + FOOTER, "date": datetime(2026, 11, 18, 20, 44),
            "message_id": mid, "references": []}


def test_parse_pulls_the_peer_number_the_relay_address_and_cuts_the_footer():
    m = gv.parse_gv_message(f'"Matthew" <{RELAY}>', "SMS from Matthew (732) 742-8783", "Ok great!" + FOOTER)
    assert (m.peer10, m.peer_e164, m.relay_address, m.body, m.kind) == ("7327428783", "+17327428783", RELAY,
                                                                         "Ok great!", "sms")
    assert gv.parse_gv_message("a@b.com", "hello", "x") is None
    vm = gv.parse_gv_message("voice-noreply@google.com", "New voicemail from (732) 742-8783", "Transcript: hi")
    assert vm.peer10 == "7327428783" and vm.kind == "voicemail" and vm.relay_address == ""
    assert gv.gv_link("7327428783") == "https://voice.google.com/u/0/messages?itemId=t.%2B17327428783"


def test_the_preferences_a_text_states():
    p = gv.prefs_in(MATTHEW)
    assert p == {"buyer_stage_pref": "signed_contract_only", "daytime_only": True}
    assert gv.prefs_in("Confirmed, see you Thursday at 2")["walkthrough_confirmed"].startswith("Confirmed")
    assert gv.prefs_in("what's the address?") == {}


def test_a_text_pass_is_per_deal_and_sets_the_stage_and_daytime_preferences(live):
    db = live
    _world(db)
    ld = _our_offer(db)
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="matt@partner.example", phone="(732) 742-8783",
                         data={"nda_signed": 1, "pitched_leads": [ld.id]})
    db.commit()
    out = gv.sync_gv_inbox(db, FakeClient([raw(MATTHEW)]), now=datetime(2026, 11, 18, 21, 0))
    db.commit()
    db.expire_all()
    t = db.get(type(t), t.id)
    assert out["gv_matched"] == 1 and out["gv_prefs"] == 1 and out["gv_handled"] == 1
    assert t.data_json["gv_reply_address"] == RELAY and t.data_json["gv_thread_id"] == "<gv1@voice>"
    assert t.data_json["buyer_stage_pref"] == "signed_contract_only" and t.data_json["daytime_only"] is True
    assert str(ld.id) in t.data_json["passed_leads"] and t.stage == "REPLIED"          # per deal, not LOST
    assert fo.passed(db, t, ld.id) and fo.passed(db, t) is None
    again = gv.sync_gv_inbox(db, FakeClient([raw(MATTHEW)]), now=datetime(2026, 11, 18, 21, 5))
    assert again["gv_matched"] == 0                                                     # the same message isn't read twice
    assert db.query(FirmReply).filter(FirmReply.target_id == t.id).count() == 1


def test_a_stranger_and_a_text_agreeing_not_to_go_around_us(live):
    db = live
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="a@partner.example", phone="(732) 555-0111")
    db.add(FirmOutbox(key="partner:k:a", stream="s1", priority=1, kind="partner_note", to_email=t.email, subject="x",
                      body="y", target_id=t.id, status="sent", message_id="<pn@x>"))              # the note they answer
    db.commit()
    stranger = raw("hello?", "<gv2@voice>", f"<15551112222.19995550000.Zz9@txt.voice.google.com>", "SMS from (999) 555-0000")
    agree = raw("I agree not to contact the listing agent or seller directly without Maharsh", "<gv3@voice>",
                "<15551112222.17325550111.Qq1@txt.voice.google.com>", "SMS from A (732) 555-0111")
    out = gv.sync_gv_inbox(db, FakeClient([stranger, agree]), now=datetime(2026, 11, 18, 21, 0))
    db.commit()
    db.expire_all()
    assert out["gv_matched"] == 1 and fo.nda_signed(db.get(type(t), t.id))             # the e-mail state machine ran


def _contact(db, **data):
    t = fo.upsert_target(db, kind="flipper", stream="s1", email="c@partner.example", phone="(732) 742-8783", data=data)
    db.commit()
    return t


def test_a_reply_needs_a_thread_the_guard_and_the_operators_ok_unless_auto_send_is_on(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "contact_guard", {**settings()["contact_guard"], "quiet_hours": True})
    t = _contact(db)
    assert gv.queue_or_send_gv_reply(db, t, "Thanks!", now=OPEN)["status"] == "blocked"      # they never texted us
    t = _contact(db, gv_reply_address=RELAY, gv_thread_id="<gv1@voice>", gv_subject="SMS from Matthew")
    assert gv.queue_or_send_gv_reply(db, t, "x" * 500, now=OPEN)["status"] == "too_long"
    assert gv.queue_or_send_gv_reply(db, t, "Thanks!", now=NIGHT)["status"] == "blocked"      # quiet hours
    FakeSMTP.sent = []
    r = gv.queue_or_send_gv_reply(db, t, "Thanks, **Will** sends it\nthis afternoon.", now=OPEN, smtp_factory=FakeSMTP)
    assert r["status"] == "draft" and r["text"] == "Thanks, Will sends it this afternoon."   # default: draft to the operator
    assert any("[njw-sms] draft" in str(m["Subject"]) for m in FakeSMTP.sent)
    assert gv.queue_or_send_gv_reply(db, t, "Thanks!", now=OPEN, dry_run=True)["status"] == "dry_run"
    FakeSMTP.sent = []
    s = gv.queue_or_send_gv_reply(db, t, "Thanks!", now=OPEN, smtp_factory=FakeSMTP, auto_send=True)
    assert s["status"] == "sent" and len(FakeSMTP.sent) == 1
    m = FakeSMTP.sent[0]
    assert m["To"] == RELAY and m["In-Reply-To"] == "<gv1@voice>" and str(m["Subject"]).startswith("Re: ")
    assert m.get_content_type() == "text/plain" and m.get_content().strip() == "Thanks!"


def test_a_human_only_deal_gets_a_hold_card_never_a_text(live):
    db = live
    _world(db)
    ld = _our_offer(db)
    dl.lock(db, lead_id=ld.id)
    t = _contact(db, gv_reply_address=RELAY, gv_thread_id="<gv1@voice>")
    FakeSMTP.sent = []
    r = gv.queue_or_send_gv_reply(db, t, "Walkthrough is Thursday at 2.", lead=ld, now=OPEN, smtp_factory=FakeSMTP,
                                  auto_send=True)
    assert r["status"] == "blocked" or r["status"] == "hold"
    assert not any(str(m["To"]) == RELAY for m in FakeSMTP.sent)
