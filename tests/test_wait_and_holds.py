"""2026-11-15 wrap-up: "I'll send you a response on Monday" is answered with no e-mail (ack_wait_quietly), the promised
day is kept and followed up the next business morning; and Philadelphia city proper (ZIPs 191xx) gets no cold e-mail."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import agents.scrapers.stale_listing_distress_agent as sl
from db.models import InboundReply
from engine import gcal_sync
from engine import gmail_autopilot as gm
from engine import lead_scoring as ls
from engine import reply_negotiator as rn
from tests.factories import make_lead
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import T0, FakeIMAP, live, mail, opener  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture

SAT_EVENING = datetime(2026, 11, 14, 19, 47)


# -- the wait promise ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, day, follow", [
    ("Hi, I'll send you a response on Monday. Thanks, Joy", "Monday", datetime(2026, 11, 17, 9, 30)),
    ("I'll get back to you on Monday", "Monday", datetime(2026, 11, 17, 9, 30)),
    ("I'll let you know on Monday.", "Monday", datetime(2026, 11, 17, 9, 30)),
    ("Waiting to hear from the seller.", "soon", datetime(2026, 11, 18, 9, 30)),
    ("I'll get back to you tomorrow", "tomorrow", datetime(2026, 11, 16, 9, 30)),
    ("Will get back to you by end of week", "the end of the week", datetime(2026, 11, 23, 9, 30)),
])
def test_a_promise_to_answer_later_keeps_the_day_and_follows_up_the_next_business_morning(text, day, follow):
    w = rn.wait_promise(text, SAT_EVENING)
    assert w is not None and w.day == day and w.followup == follow


@pytest.mark.parametrize("text", [
    "I'll get back to you, what's your offer?",                       # a question to answer
    "Seller countered at $355,000, I'll let you know",                # a number
    "It's under contract, I'll let you know if it falls through",     # contract news
    "It is available. I'll let you know if anything changes",         # available: Touch 2 as before
    "Send me your offer and I'll get back to you",                    # they asked for the offer
    "Call me, I'll be in touch",
    "Not interested, I'll let you know if that changes",
])
def test_anything_else_in_the_reply_is_read_as_before(text):
    assert rn.wait_promise(text, SAT_EVENING) is None


def test_the_reader_drafts_no_answer_for_a_wait_promise(db, operator):
    lead = listed(db)
    a = rn.analyze(db, lead, "Hi, I'll send you a response on Monday. Thanks, Joy", now=SAT_EVENING)
    assert "ACK_WAIT" in a.parsed.intents and a.kind == "ack_wait" and a.reply_text == ""
    assert a.headline.startswith("WAITING: they'll get back to you on Monday")
    assert a.followup_at is not None and a.followup_at.weekday() == 1          # Tuesday morning


def test_a_wait_promise_on_a_live_negotiation_is_closed_quietly_and_followed_up(live):
    db = live
    lead = listed(db)
    first = opener(db, lead)
    lead.offer_amount = 292000                                                 # warm: an offer on record
    db.commit()
    sent_before = len(FakeSMTP.sent)
    reply = mail(81, "Hi, I'll send you a response on Monday.\nThanks,\nJoy", subject=f"Re: {first['Subject']}",
                 in_reply_to=first["Message-ID"])
    gm.set_imap_factory(lambda: FakeIMAP({81: reply}))
    gm.poll_gmail_replies(now=T0 + timedelta(minutes=45), smtp_factory=FakeSMTP)
    db.expire_all()
    row = db.query(InboundReply).filter_by(lead_id=lead.id).one()
    assert row.status == "dismissed" and row.note.startswith("ack_wait_quietly") and "ACK_WAIT" in row.intents_json
    assert len(FakeSMTP.sent) == sent_before                                   # zero e-mail
    assert gm.auto_approve(now=T0 + timedelta(minutes=50), smtp_factory=FakeSMTP)["sent"] == []
    lead = db.get(type(lead), lead.id)
    assert lead.next_followup_at == datetime(2026, 11, 10, 9, 30)    # said Wed Nov 4: Monday the 9th, so Tue 9:30
    rec = gm.waits(db)[str(lead.id)]
    assert rec["day"] == "Monday" and rec["reply"] == row.id
    # before the follow-up morning nothing is due; after it, the ✅ calendar event lists it
    assert gm.overdue_waits(db, lead.next_followup_at - timedelta(hours=1)) == []
    later = lead.next_followup_at + timedelta(minutes=5)
    assert [ld.id for ld, _ in gm.overdue_waits(db, later)] == [lead.id]
    ev = gcal_sync.warm_event(db, later)
    assert ev is not None and "promised an answer on Monday" in ev.body["description"]
    # they write again: the promise is settled
    gm.clear_wait(db, lead.id)
    assert str(lead.id) not in gm.waits(db)


# -- Philadelphia city proper is on hold -------------------------------------------------------------------------------
def test_philadelphia_city_listings_get_no_cold_opener_and_no_harvest():
    names = [g[0] for g in sl.rotation_groups()]
    assert "pa_philadelphia_north" not in names and "pa_philadelphia_west_south" not in names
    assert "pa_lehigh_valley" in names and "pa_suburbs" in names
    pa = [z for g in sl.rotation_groups() if g[1] == "PA" for z in g[2]]
    assert len(pa) == 39 and not any(z.startswith("191") for z in pa)


def test_a_philadelphia_listing_is_never_a_clone_deal_and_cold_mail_is_refused(db, monkeypatch):
    from core.config import settings
    from core.states import cold_hold
    monkeypatch.setitem(settings(), "clone", {**settings()["clone"], "tiers": True})
    philly = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, dwellings=2, zip_code="19134",
                       county="Philadelphia", city="Philadelphia", state_code="PA", mun_code=None,
                       listing_text="Two family, tenants in place, sold as-is.",
                       assumptions={"quant": {"buyer_max": 225000}})
    norristown = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, dwellings=2,
                           zip_code="19401", county="Montgomery", city="Norristown", state_code="PA", mun_code=None,
                           listing_text="Two family, tenants in place, sold as-is.",
                           assumptions={"quant": {"buyer_max": 225000}})
    db.commit()
    assert cold_hold(philly.property).startswith("Philadelphia city (ZIP 19134)") and cold_hold(norristown.property) is None
    s = ls.score(db, philly)
    assert not s.eligible and "Philadelphia" in s.why_not
    assert ls.score(db, norristown).eligible
    assert [x.lead_id for x in ls.eligible(db, [philly, norristown])] == [norristown.id]


def test_deliver_refuses_a_cold_e_mail_into_philadelphia_but_answers_an_agent_who_wrote(live):
    from engine import agent_outreach as ao
    db = live
    lead = listed(db, zip_code="19134", county="Philadelphia", city="Philadelphia", state_code="PA", mun_code=None)
    db.commit()
    packet = ao.build_opener(lead)
    with pytest.raises(RuntimeError, match="Philadelphia city"):
        ao.deliver(packet, session=db, now=T0, smtp_factory=FakeSMTP)
    assert ao.deliver(packet, session=db, now=T0, smtp_factory=FakeSMTP, engaged=True)     # a reply still goes


def test_closing_a_waiting_promise_from_the_chat_keeps_its_follow_up_morning(live):
    """2026-11-15, 31 Fixture Pl: the operator closed Joy's "I'll send you a response on Monday" (it had been drafted an
    answer before the rule): closing it registers the promised day, so Tuesday's ✅ event lists it if nothing came."""
    db = live
    lead = listed(db)
    db.add(InboundReply(message_id="<joy-1@broker.test>", lead_id=lead.id, from_email="pat@broker.test",
                        subject="Re: 1 Test St", received_at=SAT_EVENING, status="needs_approval",
                        body_text="Hi, I'll send you a response on Monday. Thanks, Joy"))
    db.commit()
    assert gm.close_open_replies(db, lead.id, "closed from the chat: Joy answers Monday") == 1
    rec = gm.waits(db)[str(lead.id)]
    assert rec["day"] == "Monday" and rec["followup"] == "2026-11-17T09:30"


def test_traveling_client_standby_is_a_quiet_wait():
    """2026-11-15, 14 Example Ave: "Thank you. My client is traveling so I will do my best to get in touch. Standby." was
    held for a YES with a drafted answer; it only promises an answer later, so it waits quietly like any promise."""
    wp = rn.wait_promise("Thank you. My client is traveling so I will do my best to get in touch. Standby.",
                         now=datetime(2026, 11, 15, 16, 40))
    assert wp is not None and wp.day == "soon"
    assert rn.wait_promise("Standby.") is not None
    assert rn.wait_promise("We have a few offers, standby for highest and best?") is None
    assert rn.wait_promise("I will do my best to get in touch. Price is firm at $400,000.") is None
