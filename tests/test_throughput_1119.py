"""2026-11-19 outbound throughput (engine/throughput.py): self-mails never count, a skipped card or row costs no slot and is
counted by code, the cold window and clock fit the 110-a-day plan, the safety rules are exactly as strict as before, the
report is counts and codes only, and a delivery failure reaches the sender pool's breaker.
All addresses, streets and numbers are invented; no real mail is sent."""
from __future__ import annotations

import itertools
import json
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmReply, Interaction, SwarmState, utcnow
from engine import agent_outreach as ao
from engine import cloud_desk as cd
from engine import cold_guard
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import gmail_autopilot as gm
from engine import sender_pool as sp
from engine import throughput as tp
from engine.crm import TZ
from engine.streams.base import PRIORITY_PITCH
from tests.factories import add_contact, make_lead
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE_ET
from tests.test_gmail_autopilot import FakeIMAP, T0, live  # noqa: F401 - pytest fixture
from tests.test_sender_pool_1119 import env  # noqa: F401 - pytest fixture

SAT = datetime(2026, 11, 14, 11, 0, tzinfo=TZ)            # a Saturday, inside the cold window


def _street(lead) -> str:
    return lead.property.street_address


def _eastern_now() -> datetime:
    return ao._eastern(None)


def _interaction(db, lead, email, notes, *, engaged=False):
    contact = add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone=None, email=email)
    db.add(Interaction(lead_id=lead.id, contact_id=contact.id, channel="email_smtp", outcome=ao.OPENER_OUTCOME,
                       notes=notes, debrief_json={"packet": {"kind": "opener"}, "engaged": engaged},
                       occurred_at=_eastern_now()))
    db.flush()


def _sent_row(db, key, to, subject, kind="partner_note", priority=PRIORITY_PITCH, minutes_ago=1):
    db.add(FirmOutbox(key=key, stream="s1", priority=priority, kind=kind, to_email=to, subject=subject, body="Hi.",
                      status="sent", sent_at=utcnow() - timedelta(minutes=minutes_ago)))
    db.flush()


def _queue(db, key, to, kind="partner_note", subject="As-is houses in Monmouth"):
    t = fo.upsert_target(db, kind="flipper", stream="s1", email=to)
    row = FirmOutbox(key=key, stream="s1", priority=PRIORITY_PITCH, kind=kind, to_email=to, subject=subject,
                     body="Hello, a short buy-box note.", target_id=t.id, status="queued")
    db.add(row)
    db.flush()
    return row


def _agent_lead(db, email):
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone=None, email=email)
    db.flush()
    return lead


def _card(lead, email):
    return {"lead_id": lead.id, "address": f"{lead.id} Test St", "kind": "mls_fixer", "touch": 1, "agent": "Pat",
            "email": email}


@pytest.fixture()
def quiet_on(monkeypatch):
    """The live contact_guard quiet window (conftest pins it off for the older fixtures)."""
    monkeypatch.setitem(settings(), "contact_guard", {**settings()["contact_guard"], "quiet_hours": True})


@pytest.fixture()
def drip(live, monkeypatch):
    """A drip run with a scripted deck and a scripted sender: only what the run decides is real."""
    db = live
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    monkeypatch.setenv("OPENER_DAYS", "0-6")
    state = {"cards": [], "sent": [], "calls": [], "refuse": {}, "message": ""}
    monkeypatch.setattr(gm, "pick_cards", lambda s, limit, now=None: (list(state["cards"]), []))

    def fake_run(now=None, smtp_factory=None, sleep=None, picked=None, **k):
        state["calls"].append([x["lead_id"] for x in picked])
        for item in picked:
            if item["lead_id"] in state["refuse"]:
                gm.campaign.log.append({**item, "status": "skipped", "reason": state["refuse"][item["lead_id"]]})
            elif state["message"]:
                gm.campaign.message = state["message"]          # a stop before this card was tried
                break
            else:
                state["sent"].append(item["lead_id"])
                gm.campaign.log.append({**item, "status": "sent"})
        return gm.campaign
    monkeypatch.setattr(gm, "run_daily_outbound_autopilot", fake_run)
    return db, state


# -- 1. self-mails never count ------------------------------------------------------------------------------------------
def test_a_self_mail_is_not_an_external_send(live, monkeypatch):
    monkeypatch.setitem(settings(), "throughput", {**(settings().get("throughput") or {}),
                                                   "internal_addresses": ["ops-alias@ops.example"]})
    own = sorted(tp.operator_addresses() - {"ops-alias@ops.example"})[0]
    assert tp.is_external_send({"to": "pat@broker.test", "subject": "Quick question on 12 Oak Ave"})
    assert not tp.is_external_send({"to": own.upper(), "subject": "Quick question"})            # the operator's address
    assert not tp.is_external_send(("ops-alias@ops.example", "x"))                                # a configured alias
    assert not tp.is_external_send(("pat@broker.test", "[njw-brief] 12 Oak Ave"))                 # a report subject
    assert not tp.is_external_send(("pat@broker.test", "  Re: [NJW-hold] 12 Oak Ave: reply waiting"))
    assert tp.is_external_send(("pat@broker.test", "Re: 12 Oak Ave"))
    assert not tp.is_external_send((None, "[njw-bundle] db 1/3"))


def test_self_mails_do_not_move_the_counters_the_pace_or_the_cold_clock(live):
    db = live
    own = sorted(tp.operator_addresses())[0]
    a, b, c = (make_lead(db, sheriff_days=None, stale_listing=True) for _ in range(3))
    _interaction(db, a, "pat@broker.test", "Quick question on 12 Oak Ave")
    _interaction(db, b, own, "Quick question on 14 Oak Ave")                  # addressed to the operator's own address
    _interaction(db, c, "lee@broker2.test", "[njw-brief] 16 Oak Ave")        # an internal subject
    _sent_row(db, "p:ext", "buyer@shorebuyers.example", "As-is houses in Monmouth")
    _sent_row(db, "p:self", own, "As-is houses in Monmouth")                    # to the operator's address
    _sent_row(db, "p:brief", "other@shorebuyers.example", "[njw-brief] 18 Oak Ave")
    _sent_row(db, "p:re", "other2@shorebuyers.example", "Re: [njw-hold] 20 Oak Ave")
    _sent_row(db, "p:upper", own.upper(), "As-is houses in Monmouth")                # the address in capitals
    db.commit()
    now = datetime.now(TZ)
    assert ao.sent_last_24h(db, now) == 1 and ao.sent_last_24h(db, now, cold_only=True) == 1
    assert cold_guard.cold_sent_since(db, utcnow() - timedelta(hours=2)) == 2           # 1 opener + 1 partner note
    assert fo.sent_24h(db) == 1 and fo.pitches_24h(db, PRIORITY_PITCH) == 1
    n_sent, _cap, _waiting = fo.note_share(db, now)
    assert n_sent == 1
    rep = tp.throughput_report(db, now)
    assert rep["external_sent_today"] == 2
    assert rep["breakdown"]["agent_openers"] == 1 and rep["breakdown"]["partner_teasers"] == 1
    # the cold clock is only set by a real cold send
    assert cold_guard.cold_gap_ok(db, now) and db.get(SwarmState, cold_guard.CLOCK_KEY) is None


def test_a_hand_sent_mailto_is_still_no_cap_send_but_the_funnel_report_still_counts_it(live):
    from engine import outreach_stats
    db = live
    lead = _agent_lead(db, "pat@broker.test")
    db.add(Interaction(lead_id=lead.id, channel="email", outcome=ao.OPENER_OUTCOME, notes="mailto opener",
                       debrief_json={"engaged": False}, occurred_at=_eastern_now()))
    db.commit()
    assert ao.sent_last_24h(db, datetime.now(TZ)) == 0                                  # the caps never counted these
    assert len(tp.external_interaction_rows(db, _eastern_now() - timedelta(hours=1))) == 0
    assert len(tp.external_interaction_rows(db, _eastern_now() - timedelta(hours=1), tp.EMAIL_CHANNELS)) == 1
    assert outreach_stats.funnel(db)["sent_7d"] == 1


def test_a_self_mail_sent_a_minute_ago_does_not_hold_back_the_next_cold_note(live):
    db = live
    own = sorted(tp.operator_addresses())[0]
    _sent_row(db, "p:self", own, "As-is houses in Monmouth", minutes_ago=0)
    _queue(db, "partner:clean:1", "ken@cleanbuyers.example")
    db.commit()
    FakeSMTP.sent = []
    out = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1)
    assert out["sent"] == 1 and [m["To"] for m in FakeSMTP.sent] == ["ken@cleanbuyers.example"]


# -- 2. a skip costs nothing ---------------------------------------------------------------------------------------------
def test_the_first_cards_the_checks_refuse_never_block_the_next_clean_one(drip):
    db, state = drip
    bounced = _agent_lead(db, "gone@brokery.example")
    ao.record_bounce(db, "gone@brokery.example", sent=False)
    role = _agent_lead(db, "info@brokerx.example")
    flagged = _agent_lead(db, "pat@flagged.example")
    dl.set_status_check(db, flagged.id, "pending", "2026-11-14")
    passed = _agent_lead(db, "pat@passed.example")
    dl.mark_dead(db, passed, "hard pass")
    delayed = _agent_lead(db, "slow@brokerz.example")
    cold_guard.record_delayed(db, ["slow@brokerz.example"], SAT)
    clean = _agent_lead(db, "ok@brokerok.example")
    later = _agent_lead(db, "later@brokerlater.example")
    state["cards"] = [_card(x, x.contacts[0].email) for x in (bounced, role, flagged, passed, delayed, clean, later)]
    db.commit()
    got = gm.drip_openers(80, now=SAT)
    assert got["openers"] == 1 and state["sent"] == [clean.id] and state["calls"] == [[clean.id]]
    assert tp.skip_counts(db, SAT) == {"bounced": 1, "role_inbox": 1, "unconfirmed": 1, "dead_lead": 1, "delayed": 1}
    assert tp.skipped_leads(db, SAT) == {bounced.id, role.id, flagged.id, passed.id, delayed.id}
    assert tp._state(db, tp.CLEAN_KEY)["openers"] == 2                          # `clean` and `later` passed every check
    blob = json.dumps([tp._state(db, tp.SKIP_KEY), tp._state(db, tp.SKIP_LEADS_KEY), tp._state(db, tp.CLEAN_KEY)])
    assert "@" not in blob and "broker" not in blob                              # codes and ids only


def test_a_refusal_at_send_time_goes_on_to_the_next_clean_card_in_the_same_run(drip):
    db, state = drip
    first = _agent_lead(db, "first@brokera.example")
    second = _agent_lead(db, "second@brokerb.example")
    third = _agent_lead(db, "third@brokerc.example")
    state["cards"] = [_card(x, x.contacts[0].email) for x in (first, second, third)]
    state["refuse"] = {first.id: "blocked: first@brokera.example: a role or machine address: no cold e-mail",
                       second.id: "blocked: listing flagged pending since 2026-11-14; confirm it is live first"}
    db.commit()
    got = gm.drip_openers(80, now=SAT)
    assert got["openers"] == 1 and got["refused"] == 2 and state["sent"] == [third.id]
    assert state["calls"] == [[first.id], [second.id], [third.id]]
    assert tp.skip_counts(db, SAT) == {"role_inbox": 1, "unconfirmed": 1}
    assert tp.skipped_leads(db, SAT) == {first.id, second.id}                      # tomorrow's deck is clean again


def test_a_daily_limit_refusal_stops_the_backfill_and_remembers_no_card(drip):
    db, state = drip
    a = _agent_lead(db, "a@brokera.example")
    b = _agent_lead(db, "b@brokerb.example")
    state["cards"] = [_card(a, a.contacts[0].email), _card(b, b.contacts[0].email)]
    state["refuse"] = {a.id: "daily limit reached (140 cold e-mails in 24 hours); replies to agents still go out"}
    db.commit()
    assert gm.drip_openers(80, now=SAT) == {"started": True, "sent": 0, "openers": 0, "followups": 0, "openers_today": 0,
                                             "openers_ai_today": 0, "yielded": 0, "refused": 1,
                                             "message": gm.campaign.message}
    assert state["calls"] == [[a.id]] and tp.skip_counts(db, SAT) == {"cap_24h": 1}
    assert tp.skipped_leads(db, SAT) == set()                                       # not the card's fault
    assert gm.last_drip_skip == "all_refused"


def test_a_card_never_tried_because_a_stop_came_first_is_not_counted_as_a_skip(drip):
    db, state = drip
    a = _agent_lead(db, "a@brokera.example")
    b = _agent_lead(db, "b@brokerb.example")
    state["cards"] = [_card(a, a.contacts[0].email), _card(b, b.contacts[0].email)]
    state["message"] = "Stopped: Gmail refused the sign-in."
    db.commit()
    got = gm.drip_openers(80, now=SAT)
    assert got["openers"] == 0 and state["sent"] == [] and state["calls"] == [[a.id]]
    assert tp.skip_counts(db, SAT) == {} and tp.skipped_leads(db, SAT) == set()


def test_pick_cards_leaves_out_a_card_the_drip_refused_today(live, monkeypatch):
    from engine import autopilot
    db = live
    lead = _agent_lead(db, "pat@broker.test")
    other = _agent_lead(db, "lee@broker2.test")
    db.commit()
    cards = [{"lead_id": x.id, "address": f"{x.id} Test St", "kind": "mls_fixer", "touch": 1,
              "agent": {"name": "A", "email": x.contacts[0].email}} for x in (lead, other)]
    monkeypatch.setattr(autopilot, "deck", lambda s, limit=20, now=None: {"cards": cards})
    monkeypatch.setattr(gm, "auto_sendable", lambda c: None)
    picked, skipped = gm.pick_cards(db, 5, SAT)
    assert [p["lead_id"] for p in picked] == [lead.id, other.id]
    tp.remember_skip(db, lead.id, SAT, "role_inbox")
    picked, skipped = gm.pick_cards(db, 5, SAT)
    assert [p["lead_id"] for p in picked] == [other.id]
    assert "refused earlier today" in skipped[0]["reason"] and skipped[0]["lead_id"] == lead.id
    assert tp.skipped_leads(db, SAT + timedelta(days=1)) == set()                  # a new Eastern day starts clean


def test_skipped_outbox_rows_cost_no_per_run_slot_and_are_counted_by_code(live):
    db = live
    for i, to in enumerate(("info@brokerx.example", "sales@brokery.example", "contact@brokerz.example")):
        _queue(db, f"partner:pre:{i}", to)
    _queue(db, "partner:ok:1", "ken@cleanbuyers.example")
    _queue(db, "partner:ok:2", "amy@cleanbuyers2.example")
    db.commit()
    FakeSMTP.sent = []
    out = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1)
    db.expire_all()
    assert out["sent"] == 1 and [m["To"] for m in FakeSMTP.sent] == ["ken@cleanbuyers.example"]
    rows = {r.key: r for r in db.query(FirmOutbox)}
    assert all(rows[f"partner:pre:{i}"].status == "skipped" for i in range(3))
    assert rows["partner:ok:1"].status == "sent" and rows["partner:ok:2"].status == "queued"
    assert tp.skip_counts(db) == {"role_inbox": 3}


def test_a_passed_partner_and_a_hand_thread_are_skipped_before_the_next_clean_row_sends(live):
    db = live
    _queue(db, "partner:passed", "josh@passedbuyers.example")
    fo.upsert_target(db, kind="flipper", stream="s1", email="josh@passedbuyers.example", data={"passed": 1})
    _queue(db, "partner:bounced", "gone@oldbuyers.example")
    ao.record_bounce(db, "gone@oldbuyers.example", sent=False)
    _queue(db, "partner:ok", "ken@cleanbuyers.example")
    db.commit()
    FakeSMTP.sent = []
    out = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1)
    db.expire_all()
    assert out["sent"] == 1 and [m["To"] for m in FakeSMTP.sent] == ["ken@cleanbuyers.example"]
    rows = {r.key: r for r in db.query(FirmOutbox)}
    assert rows["partner:passed"].status == "skipped" and rows["partner:bounced"].status == "skipped"
    assert tp.skip_counts(db) == {"passed": 1, "bounced": 1}


def test_the_skip_scan_has_a_safety_stop(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "throughput", {**(settings().get("throughput") or {}), "max_skips_per_run": 2})
    for i in range(6):
        _queue(db, f"partner:pre:{i}", f"info@broker{i}.example")
    db.commit()
    FakeSMTP.sent = []
    out = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=1)
    assert out["sent"] == 0 and out.get("skip_scan_capped") == 1


def test_quiet_hours_leave_a_queued_row_alone_and_do_not_count_as_a_skip(live):
    db = live
    row = _queue(db, "partner:quiet", "ken@cleanbuyers.example", kind="pitch", subject="Week of Nov 16")
    row.priority = PRIORITY_PITCH
    db.commit()
    night = datetime(2026, 11, 17, 7, 0, tzinfo=TZ)           # before 8:30 AM: cold mail waits
    out = fo.send_due(now=night, smtp_factory=FakeSMTP, pace=False, limit=3)
    db.expire_all()
    assert out["sent"] == 0 and db.query(FirmOutbox).filter_by(key="partner:quiet").one().status == "queued"
    assert tp.skip_counts(db) == {}


def test_skip_counts_are_codes_per_eastern_day_and_hold_no_address(db):
    tp.count_skip(db, "role_inbox", now=SAT)
    tp.count_skip(db, "role_inbox", 2, now=SAT)
    tp.count_skip(db, "bounced", now=SAT)
    tp.count_skip(db, "Bad Code@x.example!!", now=SAT)                            # forced to letters, digits, underscore
    tp.count_skip(db, "role_inbox", now=SAT + timedelta(days=1))
    assert tp.skip_counts(db, SAT) == {"role_inbox": 3, "bounced": 1, "badcodexexample": 1}
    assert tp.skip_counts(db, SAT + timedelta(days=1)) == {"role_inbox": 1}
    for d in range(10):
        tp.count_skip(db, "other", now=SAT + timedelta(days=2 + d))
    assert len(tp._state(db, tp.SKIP_KEY)) == tp.KEEP_DAYS                         # a week is kept
    assert "@" not in json.dumps(tp._state(db, tp.SKIP_KEY))


@pytest.mark.parametrize("text, code", [
    (cold_guard.risky_address("info@brokerx.example"), "role_inbox"),
    (cold_guard.risky_address("jane@mail.leadrouter.com"), "risky_domain"),
    (cold_guard.risky_address("jane@coldwellbankermoves.com"), "retired_domain"),
    ("blocked: Gmail reported delivery to x@y.example delayed; no cold follow-up for 14 days", "delayed"),
    ("blocked: listing flagged pending since 2026-11-14; confirm it is live first", "unconfirmed"),
    ("blocked: quiet hours (cold e-mail goes 8:30 AM - 6:30 PM Eastern)", "quiet"),
    ("daily limit reached (140 cold e-mails in 24 hours)", "cap_24h"),
    ("Gmail safety ceiling reached (250 e-mails in 24 hours)", "gmail_block"),
    ("cold e-mail paused until 2026-11-20 (Gmail 5.7.1)", "paused"),
    ("bounced before", "bounced"), ("human-only deal", "human_only"), ("target lost", "closed_target"),
    ("something nobody wrote a code for", "other"), (None, "other")])
def test_refusal_sentences_become_short_codes(text, code):
    assert tp.reason_code(text) == code
    assert re.fullmatch(r"[a-z0-9_]+", tp.reason_code(text))


def test_an_address_with_a_dead_domain_is_refused_before_the_slot_and_is_not_a_bounce(live, monkeypatch):
    db = live
    lead = _agent_lead(db, "pat@nodomain.example")
    monkeypatch.setattr(cold_guard, "dead_domain", lambda addr: "the domain doesn't exist")
    assert tp.precheck(db, _card(lead, "pat@nodomain.example"), SAT) == "dead_domain"
    assert "pat@nodomain.example" in ao.bounced_emails(db)                               # off every list from now on
    assert cold_guard.bounces_since(db, utcnow() - timedelta(days=1)) == []              # but never a counted bounce
    assert tp.precheck(db, {"lead_id": lead.id}, SAT) is None                            # a card with no e-mail key: untouched


def test_enqueue_counts_a_refused_row_by_code(live):
    from engine.streams.base import Outbound
    db = live
    ao.record_bounce(db, "gone@oldbuyers.example", sent=False)
    row = fo.enqueue(db, Outbound(stream="s1", key="s1:x:1", to="gone@oldbuyers.example", subject="As-is houses",
                                  body="Hello,\n\nA note.\n\nJordan", kind="buyer_note"), SAT)
    assert row is not None and row.status == "skipped"
    assert tp.skip_counts(db) == {"bounced": 1}


@pytest.mark.live_throughput
def test_the_drip_reuses_its_deck_picks_but_never_a_card_sent_or_refused_since(live, monkeypatch):
    db = live
    a = _agent_lead(db, "a@brokera.example")
    b = _agent_lead(db, "b@brokerb.example")
    db.commit()
    calls = []
    monkeypatch.setattr(gm, "pick_cards", lambda s, limit, now=None: (calls.append(1) or
                                                                       [_card(a, "a@brokera.example"),
                                                                        _card(b, "b@brokerb.example")], []))
    gm.reset_pick_cache()
    first, _ = gm._drip_picks(db, 36, None)
    again, _ = gm._drip_picks(db, 36, None)
    assert len(calls) == 1 and [c["lead_id"] for c in again] == [a.id, b.id]
    tp.remember_skip(db, a.id, None, "role_inbox")                                         # refused: leaves the cache
    third, _ = gm._drip_picks(db, 36, None)
    assert len(calls) == 1 and [c["lead_id"] for c in third] == [b.id]
    db.add(Interaction(lead_id=b.id, channel="email_smtp", outcome=ao.OPENER_OUTCOME, notes="x",
                       occurred_at=_eastern_now() + timedelta(seconds=1)))
    db.flush()
    gm._drip_picks(db, 36, None)                                                             # nothing left: the deck is built again
    assert len(calls) == 2
    gm._drip_picks(db, 36, SAT)                                                              # a replay (explicit now) never uses it
    assert len(calls) == 3


# -- 3. the limits, the window, the clock ------------------------------------------------------------------------------
@pytest.mark.live_throughput
def test_the_pace_allows_the_whole_day_by_6_30_pm_and_not_a_send_more(monkeypatch, quiet_on):
    monkeypatch.setenv("DAILY_OPENERS", "80")
    assert tp.pace_window() == (8.5, 18.5)                                            # the cold window, not 8-8
    day = datetime(2026, 11, 19, 0, 0)
    at = lambda h, m: day.replace(hour=h, minute=m)                                  # noqa: E731
    assert cold_guard.on_pace(109, 110, at(18, 30)) and not cold_guard.on_pace(110, 110, at(18, 30))
    assert cold_guard.on_pace(0, 110, at(8, 30)) and not cold_guard.on_pace(2, 110, at(8, 30))   # no morning burst
    assert cold_guard.on_pace(44, 110, at(12, 30)) and not cold_guard.on_pace(45, 110, at(12, 30))  # 40% in: 44 + 1
    assert not cold_guard.on_pace(0, 0, at(12, 0))


def test_the_old_window_and_pace_hold_when_throughput_is_off():
    assert not tp.enabled() and tp.pace_window() == (8.0, 20.0)
    day = datetime(2026, 11, 19, 0, 0)
    assert not cold_guard.on_pace(109, 110, day.replace(hour=18, minute=30))         # 8-8 pacing: 98 allowed by 6:30 PM
    assert cold_guard.on_pace(97, 110, day.replace(hour=18, minute=30))
    assert tp.gap_scale() == 1.0 and cold_guard.gap_minutes() == (4.5, 6.5)
    assert cold_guard.floor_minutes() == float(settings()["outreach"]["cold_gap_floor_minutes"])
    assert tp.cold_limit() == int(settings()["outreach"]["daily_email_limit"])
    assert tp.gmail_ceiling() == int(settings()["outreach"]["reply_daily_limit"])
    assert tp.followups_per_run() == int(settings()["outreach"]["drip_followups_per_run"])
    out: dict = {}
    assert tp.cold_drain(out, drip=lambda: pytest.fail("the drain is off"), wait_for=lambda: 0.0) == {
        "openers": 0, "notes": 0, "nudges": 0, "waits": 0} and "drain" not in out


@pytest.mark.live_throughput
def test_the_raised_limits_when_throughput_is_on(monkeypatch, quiet_on):
    monkeypatch.setenv("DAILY_OPENERS", "80")
    assert tp.enabled() and tp.cold_limit() >= 80 + 100
    assert tp.gmail_ceiling() == min(450, max(int(settings()["outreach"]["reply_daily_limit"]),
                                              tp.cold_limit() + tp.partner_cap() + 60)) <= 450
    assert tp.followups_per_run() == 6
    k = tp.gap_scale()
    assert tp.MIN_GAP_SCALE == 0.75 <= k < 1.0
    lo, hi = cold_guard.gap_minutes()
    assert (lo, hi) == pytest.approx((4.5 * k, 6.5 * k))
    start, end = tp.pace_window()
    assert 110 * (lo + hi) / 2 <= (end - start) * 60                                   # the mean gap fits the window
    # the floor is the configured 3.5 minutes, NOT scaled with the gap (2026-11-19 review: scaled, it was 2.8)
    assert cold_guard.floor_minutes() == float(settings()["outreach"]["cold_gap_floor_minutes"]) == 3.5


@pytest.mark.live_throughput
@pytest.mark.parametrize("which", ["shortest", "mean", "longest"])
def test_110_clean_cold_sends_fit_the_window_on_the_configured_clock(db, monkeypatch, quiet_on, which):
    """Plain arithmetic made executable: a desk that checks the clock every 10 seconds (the cold drain) sends exactly the
    day's 110 inside 8:30 AM - 6:30 PM whatever gap the clock draws, and never one more."""
    monkeypatch.setenv("DAILY_OPENERS", "80")
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    cap = tp.daily_cap()["total"]
    assert cap == 80 + tp.partner_cap()
    class Rng:
        @staticmethod
        def uniform(a, b):
            return {"shortest": a, "mean": (a + b) / 2, "longest": b}[which]
    t_et = datetime(2026, 11, 19, 8, 30)                                           # a Thursday, window opens
    end_et = datetime(2026, 11, 19, 18, 30)
    sent, times = 0, []
    while t_et <= end_et:
        now = t_et.replace(tzinfo=TZ)
        if cold_guard.on_pace(sent, cap, t_et) and cold_guard.cold_gap_ok(db, now):
            cold_guard.note_cold_send(db, now, rng=Rng)
            sent += 1
            times.append(t_et)
        t_et += timedelta(seconds=10)
    assert sent == cap == 110 and times[-1] <= end_et
    gaps = [(b - a).total_seconds() / 60 for a, b in zip(times, times[1:])]
    assert min(gaps) >= float(settings()["outreach"]["cold_gap_floor_minutes"]) - 0.01   # never under the configured 3.5
    assert times[0] == datetime(2026, 11, 19, 8, 30)                                  # the window opens with a send


# -- the in-run cold drain ------------------------------------------------------------------------------------------------
@pytest.mark.live_throughput
def test_the_drain_sends_each_time_the_clock_opens_and_stops_at_the_budget(live, monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    clock = {"t": 0.0}
    waits = itertools.cycle([0.0, 200.0])                        # the clock is open, then opens in 200 s, ...
    slept: list[float] = []
    sent: list[int] = []

    def drip():
        sent.append(1)
        return {"openers": 1, "followups": 2}

    def sleep(s):
        slept.append(s)
        clock["t"] += s
    out: dict = {}
    got = tp.cold_drain(out, drip=drip, send_notes=lambda: {"sent": 0}, wait_for=lambda: next(waits), sleep=sleep,
                        clock=lambda: clock["t"], budget=720)
    # sends at t = 0, 201, 402, 603; at 603 the next opening (200 s) is past the 720-second budget: stop
    assert got["openers"] == 4 and got["nudges"] == 8 and got["waits"] == 3 and len(sent) == 4
    assert out["drain"] == "o4 n0 f8 w3 stop=clock" and slept == [201.0, 201.0, 201.0] and clock["t"] < 720
    # the clock's next opening is past the budget: stop, never sleep beyond it
    clock["t"] = 0.0
    out = {}
    got = tp.cold_drain(out, drip=drip, send_notes=lambda: {"sent": 0}, wait_for=lambda: 800.0, sleep=sleep,
                        clock=lambda: clock["t"], budget=720)
    assert got["openers"] == 0 and out["drain"].endswith("stop=clock")


@pytest.mark.live_throughput
def test_the_drain_hands_the_slot_to_a_note_when_the_drip_sends_no_opener_and_stops_when_idle(live, monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    notes = iter([{"sent": 1}, {"sent": 0}])
    out: dict = {}
    got = tp.cold_drain(out, drip=lambda: None, send_notes=lambda: next(notes), wait_for=lambda: 0.0,
                        sleep=lambda s: None, clock=lambda: 0.0, budget=720)
    assert got == {"openers": 0, "notes": 1, "nudges": 0, "waits": 0}
    assert out["drain"].startswith("o0 n1 f0 w0 stop=")


@pytest.mark.live_throughput
def test_the_drain_never_runs_without_the_shared_clock(live, monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": False})
    got = tp.cold_drain({}, drip=lambda: pytest.fail("no clock, no gap between sends"), wait_for=lambda: 0.0)
    assert got == {"openers": 0, "notes": 0, "nudges": 0, "waits": 0}


# -- the safety rules are exactly as strict as before ----------------------------------------------------------------------
def test_the_bounce_pause_is_still_five_bounces_and_more_than_eight_percent(live):
    db = live
    def sends(n, kind="partner_note"):
        for i in range(n):
            _sent_row(db, f"s:{kind}:{i}:{len(db.new)}", f"x{i}@sent.example", "As-is houses", kind=kind)

    def bounces(n):
        for i in range(n):
            cold_guard.log_bounce(db, f"b{i}@dead.example")
    sends(40, "pitch")
    bounces(4)
    assert cold_guard.paused(db) is None                                      # 4 of 40 = 10%, but under 5 bounces
    cold_guard.log_bounce(db, "b4@dead.example")
    assert cold_guard.paused(db) and "5 bounces to 40" in cold_guard.paused(db)      # 5 and 12.5%
    sends(60, "partner_note")                                                  # partner notes are sends too: 5 of 100
    assert cold_guard.paused(db) is None
    bounces(0)
    for i in range(3):
        cold_guard.log_bounce(db, f"c{i}@dead.example")                        # 8 of 100 = exactly 8%: not above it
    assert cold_guard.paused(db) is None
    cold_guard.log_bounce(db, "c3@dead.example")                               # 9 of 100
    assert cold_guard.paused(db)
    # a self-mail is no cold send, so it cannot dilute the rate
    own = sorted(tp.operator_addresses())[0]
    for i in range(50):
        _sent_row(db, f"self:{i}", own, "[njw-brief] x", kind="pitch")
    assert cold_guard.paused(db)


def test_cold_sent_since_counts_partner_notes_and_nothing_internal(live):
    db = live
    own = sorted(tp.operator_addresses())[0]
    since = utcnow() - timedelta(hours=1)
    _sent_row(db, "a", "a@x.example", "As-is", kind="partner_note")
    _sent_row(db, "b", "b@x.example", "As-is", kind="buyer_note")
    _sent_row(db, "c", "c@x.example", "Week of Nov 16", kind="pitch")
    _sent_row(db, "d", "d@x.example", "Re: as-is", kind="reply")                    # an answer: not cold
    _sent_row(db, "e", own, "As-is", kind="partner_note")                            # a self-mail
    _sent_row(db, "f", "f@x.example", "[njw-launchpad] 2026-11-19", kind="partner_note")
    assert cold_guard.cold_sent_since(db, since) == 3
    assert cold_guard.bounce_split(db)["partners"] == "0/3"                          # partner / buyer notes and pitches, no self


# -- 4. the report -----------------------------------------------------------------------------------------------------
def test_the_report_has_every_field_and_is_counts_and_codes_only(live, monkeypatch):
    db = live
    monkeypatch.setenv("DAILY_OPENERS", "80")
    own = sorted(tp.operator_addresses())[0]
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    _interaction(db, lead, "pat@broker.test", "Quick question on 12 Oak Ave")
    _interaction(db, make_lead(db, sheriff_days=None, stale_listing=True), "lee@broker2.test", "Re: nudge", engaged=True)
    _sent_row(db, "p:1", "buyer@shorebuyers.example", "As-is houses")
    _sent_row(db, "p:2", "sms@txt.voice.google.com", "(text)", kind="reply")
    _sent_row(db, "p:3", "pat@broker.test", "Re: 12 Oak Ave", kind="reply")
    _sent_row(db, "p:self", own, "[njw-brief] 12 Oak Ave")
    _queue(db, "partner:clean", "ken@cleanbuyers.example")
    _queue(db, "partner:role", "info@brokerx.example")                                # not a clean candidate
    tp.note_clean(db, 7)
    tp.count_skip(db, "role_inbox", 3)
    tp.count_skip(db, "bounced")
    for i in range(2):
        cold_guard.log_bounce(db, f"b{i}@dead.example")
    db.commit()
    rep = tp.throughput_report(db)
    assert rep["external_sent_today"] == sum(rep["breakdown"].values()) == 5
    assert rep["first_touch_sent"] == 2 and rep["other_sent"] == 3          # the cap covers first touches only
    assert rep["breakdown"] == {"agent_openers": 1, "partner_teasers": 1, "followups": 2, "sms_replies": 1, "other": 0}
    assert rep["daily_cap"] == rep["opener_cap"] + rep["partner_cap"] and rep["opener_cap"] == 80
    assert rep["partner_cap"] == tp.partner_cap(db) and rep["partner_cap"] > 0
    assert rep["skipped_counts_by_reason"] == {"role_inbox": 3, "bounced": 1}
    assert rep["remaining_clean_openers"] == 7 and rep["remaining_clean_firm_rows"] == 1
    assert rep["remaining_clean_queue"] == 8
    assert rep["bounced_7d"] == 2 and rep["cold_sent_7d"] >= 2 and rep["cold_paused"] is None
    assert rep["hard_bounce_rate_7d"] == round(2 / rep["cold_sent_7d"], 4)
    assert rep["sender_pool"] is None                                                  # one mailbox: no pool block
    text = json.dumps(rep) + "\n".join(tp.render_lines(rep)) + json.dumps(tp.flat(rep))
    assert "@" not in text and _street(lead).split()[1] not in text and "Oak" not in text
    lines = tp.render_lines(rep)
    assert lines[0] == "Daily throughput and deliverability"
    assert "First touches sent today: 2 of " in lines[1] and "(80 openers + " in lines[1]
    assert any(l.startswith("Follow-ups, replies and texts (on top of the cap): 3") for l in lines)
    assert any(l.startswith("Skipped today") and "role_inbox=3" in l and "bounced=1" in l for l in lines)
    assert any(l.startswith("Clean candidates left (a lower bound; deck snapshot ") and "8 (7 openers, 1 queued notes)" in l
               for l in lines)
    assert not any("sender" in l.lower() for l in lines)
    flat = tp.flat(rep)
    assert flat["thr_sent"] == 2 and flat["thr_all"] == 5 and flat["thr_cap"] == rep["daily_cap"] and flat["thr_openers"] == 1
    assert flat["thr_clean"] == 8 and flat["thr_skip_role_inbox"] == 3 and flat["thr_skip_bounced"] == 1
    assert all(isinstance(v, (int, float, str)) for v in flat.values())


def test_the_report_names_a_pause_by_kind_only(db):
    cold_guard.pause(db, 7, "Gmail 5.7.1")
    rep = tp.throughput_report(db)
    assert rep["cold_paused"] == "gmail_block" and tp.flat(rep)["thr_paused"] == "gmail_block"
    assert "Cold e-mail paused: gmail_block" in tp.render_lines(rep)


def test_a_clean_snapshot_from_another_day_is_not_counted(db):
    tp.note_clean(db, 9, now=SAT - timedelta(days=1))
    assert tp.throughput_report(db, SAT)["remaining_clean_openers"] == 0


def test_the_report_block_is_text_and_never_raises(db, monkeypatch):
    assert tp.report_block(db).startswith("Daily throughput and deliverability")
    monkeypatch.setattr(tp, "throughput_report", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert tp.report_block(db) == ""


def _capture_bodies(monkeypatch, tmp_path):
    """Replace the two ways a note mails the operator; return what each would have sent."""
    from engine import ceo_audit
    import tempfile
    from scripts import sms_launchpad as sl
    sent: dict[str, str] = {}
    monkeypatch.setattr(ceo_audit, "brief", lambda s, lead, prices=None: f"BRIEF FOR LEAD {lead.id}")
    monkeypatch.setattr(ceo_audit, "mail", lambda text, when, smtp_factory, subject="": sent.update(
        {subject.split(" ")[0]: text}) or True)
    monkeypatch.setattr(sl, "build_rows", lambda *a, **k: [])
    monkeypatch.setattr(sl, "render", lambda *a, **k: "<html>launchpad</html>")
    monkeypatch.setattr(tempfile, "mkdtemp", lambda prefix="": str(tmp_path))
    monkeypatch.setattr(cd, "_send_self_files", lambda user, pw, subject, body, files, factory=None: sent.update(
        {subject.split(" ")[0]: body}))
    return sent


def test_the_brief_and_launchpad_mails_carry_the_throughput_block(live, monkeypatch, tmp_path):
    db = live
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    tp.count_skip(db, "role_inbox", 4)
    db.commit()
    sent = _capture_bodies(monkeypatch, tmp_path)
    monkeypatch.setattr(gm, "resolve_lead", lambda s, text: lead.id)
    out = cd.apply_items([{"brief": "12 Oak"}, {"launchpad": {"limit": 5}}], smtp_factory=FakeSMTP)
    assert "note_errors" not in out and out["note_done"] == 2, out
    for subject, head in (("[njw-brief]", f"BRIEF FOR LEAD {lead.id}"),
                          ("[njw-launchpad]", "Open the attached page in a browser")):
        body = sent[subject]
        assert body.startswith(head) and "\n\nDaily throughput and deliverability\n" in body
        assert "Skipped today (never counted against the day's quota): role_inbox=4" in body
        assert "@" not in body.split("Daily throughput")[1]
    # a failing report never costs the mail
    monkeypatch.setattr(tp, "throughput_report", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    sent.clear()
    cd.apply_items([{"launchpad": {"limit": 5}}], smtp_factory=FakeSMTP)
    assert sent["[njw-launchpad]"] == "Open the attached page in a browser: one click per text (Copy Text, then Open Google Voice)."


# -- 5. the sender pool sees the bounces -----------------------------------------------------------------------------------
def _dsn(mid, *, status="5.1.1", text="Address not found", message_id="<dsn-1@google.test>", delay=False):
    m = EmailMessage()
    m["From"], m["Subject"] = "Mail Delivery Subsystem <mailer-daemon@googlemail.com>", \
        "Delivery Status Notification (Delay)" if delay else "Delivery Status Notification (Failure)"
    m["Message-ID"], m["Date"] = message_id, format_datetime(T0 + timedelta(minutes=46))
    m.set_content(f"{text}\n\nFinal-Recipient: rfc822; gone@nobody.test\nAction: {'delayed' if delay else 'failed'}\n"
                  f"Status: {status}\n\nMessage-ID: {mid}")
    return m.as_bytes(policy=policy.SMTP)


def _pool_sends(db):
    sp.record_send(db, "pool2", "<ours-hard@x.example>", to="a@agents.example")
    sp.record_send(db, "pool3", "<ours-soft@x.example>", to="b@agents.example")
    sp.record_send(db, "pool4", "<ours-block@x.example>", to="c@agents.example")
    sp.record_send(db, "primary", "<ours-primary@x.example>", to="d@agents.example")


def _row(status, who):
    return next(r for r in status["accounts"] if r["id"] == who)


def test_a_dsn_for_a_pool_message_counts_that_mailbox_and_a_soft_one_counts_nothing(live, env):
    db = live
    env()
    _pool_sends(db)
    db.commit()
    gm.set_imap_factory(lambda: FakeIMAP({
        1: _dsn("<ours-hard@x.example>", message_id="<dsn-1@g.test>"),
        2: _dsn("<ours-soft@x.example>", status="4.4.1", message_id="<dsn-2@g.test>",
                text="The recipient server did not accept our requests to connect."),
    }, uidvalidity=51))
    r = gm.poll_gmail_replies(smtp_factory=FakeSMTP)
    assert r["ok"] and r.get("failed") == 0
    st = sp.status(db)
    assert _row(st, "pool2")["hard_7d"] == 1 and _row(st, "pool3")["hard_7d"] == 0
    assert _row(st, "pool4")["hard_7d"] == 0 and _row(st, "primary")["hard_7d"] == 0
    # the same notice read again (a second poller) counts once
    gm.set_imap_factory(lambda: FakeIMAP({3: _dsn("<ours-hard@x.example>", message_id="<dsn-3@g.test>")}, uidvalidity=52))
    gm.poll_gmail_replies(smtp_factory=FakeSMTP)
    assert _row(sp.status(db), "pool2")["hard_7d"] == 1


def test_a_gmail_block_notice_trips_the_pool_mailbox_that_sent_it_and_a_delay_counts_nothing(live, env):
    db = live
    env()
    _pool_sends(db)
    db.commit()
    block = _dsn("<ours-block@x.example>", status="5.7.1", message_id="<dsn-b@g.test>",
                 text="550 5.7.1 Gmail has detected that this message is likely unsolicited mail")
    delayed = _dsn("<ours-hard@x.example>", status="4.4.1", message_id="<dsn-d@g.test>", delay=True,
                   text="Delivery incomplete. Gmail will retry for 47 more hours.")
    gm.set_imap_factory(lambda: FakeIMAP({1: block, 2: delayed}, uidvalidity=53))
    gm.poll_gmail_replies(smtp_factory=FakeSMTP)
    st = sp.status(db)
    assert st["tripped"] == ["pool4"] and _row(st, "pool2")["hard_7d"] == 0
    assert cold_guard.paused(db)                                                  # cold_guard's own pause still fires


def test_the_pool_wiring_is_a_no_op_with_one_mailbox_and_never_breaks_the_inbox_check(live, monkeypatch):
    db = live
    mail = gm.parse_message(_dsn("<ours-x@x.example>"), 1)
    assert mail.bounced_ids == ["<ours-x@x.example>"]
    gm._charge_pool_mailbox(db, mail, None)
    assert db.get(SwarmState, sp.STATE_KEY) is None and db.get(SwarmState, sp.THREADS_KEY) is None
    monkeypatch.setattr(sp, "pool_active", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    gm._charge_pool_mailbox(db, mail, None)                                      # logged, not raised


def test_a_dsn_without_the_message_id_falls_back_to_the_address_the_mailbox_wrote_to(live, env):
    db = live
    env()
    sp.record_send(db, "pool2", "<ours-hard@x.example>", to="gone@nobody.test")
    db.commit()
    mail = gm.parse_message(_dsn("<ours-unknown@x.example>"), 1)
    mail.bounced_ids = []
    gm._charge_pool_mailbox(db, mail, None)
    assert _row(sp.status(db), "pool2")["hard_7d"] == 1


def test_the_report_has_the_pool_block_only_when_the_pool_is_active(live, env):
    db = live
    env()
    _pool_sends(db)
    sp.record_send(db, "pool2", "<ours-more@x.example>", to="e@agents.example")
    sp.record_bounce(db, "<ours-hard@x.example>")
    sp.record_bounce(db, "<ours-block@x.example>", hard=False, block_code="5.7.1")
    db.commit()
    rep = tp.throughput_report(db)
    pool = rep["sender_pool"]
    assert pool and {m["id"] for m in pool["mailboxes"]} == {"primary", "pool2", "pool3", "pool4"}
    by = {m["id"]: m for m in pool["mailboxes"]}
    assert by["pool2"]["sent_today"] == 2 and by["pool2"]["hard_7d"] == 1 and not by["pool2"]["tripped"]
    assert by["pool4"]["tripped"] is True and pool["tripped"] == ["pool4"]
    text = json.dumps(rep) + "\n".join(tp.render_lines(rep)) + json.dumps(tp.flat(rep))
    assert "@" not in text and "secret" not in text and "5.7.1" not in text            # ids and counts: no address, no reason
    assert any(l.startswith("Sending mailboxes") and "pool4 " in l and "TRIPPED" in l for l in tp.render_lines(rep))
    assert tp.flat(rep)["thr_pool_sent"] == 5 and tp.flat(rep)["thr_pool_tripped"] == 1


# -- 6. the 2026-11-19 review: floor, drain, reply headroom, attendance wording, report semantics ------------------------
@pytest.mark.live_throughput
def test_the_gap_scale_never_shrinks_below_three_quarters(monkeypatch, quiet_on):
    monkeypatch.setenv("DAILY_OPENERS", "400")                      # a plan far over the window: the clamp must hold
    assert tp.gap_scale() == tp.MIN_GAP_SCALE == 0.75
    lo, hi = cold_guard.gap_minutes()
    assert (lo, hi) == pytest.approx((4.5 * 0.75, 6.5 * 0.75))
    assert cold_guard.floor_minutes() == 3.5                         # and the floor is the configured one, not 0.75 x it


@pytest.mark.live_throughput
def test_the_clock_opens_no_sooner_than_the_configured_floor_whatever_the_gap(db, monkeypatch, quiet_on):
    monkeypatch.setenv("DAILY_OPENERS", "80")
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    start = datetime(2026, 11, 19, 10, 0, tzinfo=TZ)

    class Shortest:
        @staticmethod
        def uniform(a, b):
            return a
    cold_guard.note_cold_send(db, start, rng=Shortest)
    assert not cold_guard.cold_gap_ok(db, start + timedelta(minutes=3.4))
    assert cold_guard.cold_gap_ok(db, start + timedelta(minutes=3.5))
    # the wait is the clock's own random target (here the shortest draw, 4.5 x the gap scale = ~3.56 min), never under the
    # floor; it no longer drops the 1.5-minute desk-run slack (a drain that did sent every e-mail at the floor)
    next_ok = datetime.fromisoformat(cold_guard._state(db, cold_guard.CLOCK_KEY)["next_ok"])
    assert cold_guard.seconds_until_ok(db, start) == pytest.approx(
        max(3.5 * 60, (next_ok - cold_guard._utc(start)).total_seconds()), abs=1)


def _ticks():
    """A fake monotonic clock that advances 100 s per read, so a mutated drain stops at its budget instead of hanging."""
    c = itertools.count(0, 100)
    return lambda: float(next(c))


@pytest.mark.live_throughput
def test_the_drain_sends_nothing_from_the_firm_outbox_when_firm_is_off(live, monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    monkeypatch.setenv("FIRM", "off")
    called: list[str] = []
    sent_once = iter([{"sent": 1}])                                   # one note, then nothing (the drain stops when idle)
    monkeypatch.setattr(fo, "send_due", lambda **k: called.append("send_due") or next(sent_once, {"sent": 0}))
    out: dict = {}
    got = tp.cold_drain(out, drip=lambda: None, send_notes=lambda: called.append("notes") or {"sent": 1},
                        wait_for=lambda: 0.0, sleep=lambda s: None, clock=_ticks(), budget=270)
    assert got == {"openers": 0, "notes": 0, "nudges": 0, "waits": 0} and called == []
    # the same drain with the default sender (no injected callable) never reaches the outbox either
    got = tp.cold_drain({}, drip=lambda: None, wait_for=lambda: 0.0, sleep=lambda s: None, clock=_ticks(), budget=270)
    assert got["notes"] == 0 and called == []
    monkeypatch.setenv("FIRM", "on")
    got = tp.cold_drain({}, drip=lambda: None, wait_for=lambda: 0.0, sleep=lambda s: None, clock=_ticks(), budget=270)
    assert called == ["send_due", "send_due"] and got["notes"] == 1


@pytest.mark.live_throughput
def test_the_drain_asks_the_drip_for_openers_only_and_lasts_about_one_cycle(live, monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    seen: list = []
    monkeypatch.setattr(gm, "drip_openers", lambda limit, **k: seen.append(k) or None)
    tp.cold_drain({}, wait_for=lambda: 0.0, send_notes=lambda: {"sent": 0}, sleep=lambda s: None, clock=lambda: 0.0)
    assert seen and all(k.get("follow_cap") == 0 for k in seen)      # no Day-3 / Day-7 nudges or Touch 2 from the drain
    assert tp.cfg()["drain_seconds"] <= 300


def test_drip_openers_follow_cap_zero_sends_no_nudges_and_none_means_the_old_cap(drip):
    db, state = drip
    nudge, fresh = _agent_lead(db, "n@brokern.example"), _agent_lead(db, "f@brokerf.example")
    state["cards"] = [{**_card(nudge, "n@brokern.example"), "kind": "followup"}, _card(fresh, "f@brokerf.example")]
    db.commit()
    got = gm.drip_openers(80, now=SAT, follow_cap=0)
    assert got["openers"] == 1 and got["followups"] == 0 and state["sent"] == [fresh.id]
    state["sent"].clear()
    gm.campaign.__init__()
    got = gm.drip_openers(80, now=SAT + timedelta(hours=1))           # the default: nudges ride along
    assert got["followups"] == 1 and nudge.id in state["sent"]


@pytest.mark.live_throughput
def test_cold_mail_never_eats_the_reply_headroom_but_replies_still_go(live, monkeypatch):
    db = live
    assert tp.reply_reserve() == 70
    ceiling = tp.gmail_ceiling()
    assert not tp.cold_ceiling_reached(ceiling - 71) and tp.cold_ceiling_reached(ceiling - 70)
    lead = _agent_lead(db, "ok@brokerok.example")
    db.commit()
    monkeypatch.setattr(ao, "sent_last_24h", lambda session, now=None, cold_only=False: 0 if cold_only else ceiling - 70)
    packet = ao.build_opener(lead)
    with pytest.raises(RuntimeError, match="kept for replies"):
        ao.deliver(packet, session=db, now=SAT, smtp_factory=FakeSMTP)
    assert FakeSMTP.sent == []
    # an answer to an agent who wrote back is under the hard ceiling only
    ao.deliver(packet, session=db, now=SAT, smtp_factory=FakeSMTP, engaged=True)
    assert len(FakeSMTP.sent) == 1


@pytest.mark.live_throughput
def test_the_outbox_keeps_the_reply_headroom_too(live, monkeypatch):
    db = live
    ceiling = tp.gmail_ceiling()
    monkeypatch.setattr(ao, "sent_last_24h", lambda session, now=None, cold_only=False: ceiling - 70)
    _queue(db, "partner:cold", "ken@cleanbuyers.example")
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="pat@shore.example", name="Pat Partner")
    from engine.streams.base import Outbound
    fo.enqueue(db, Outbound(stream="s1", key="r:ok", to=t.email, subject="Re: x", body="Thanks, here it is.", kind="reply",
                            target_id=t.id, commercial=False, priority=fo.PRIORITY_REPLY), TUE_ET)
    db.commit()
    FakeSMTP.sent = []
    out = fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=5)
    db.expire_all()
    assert [m["To"] for m in FakeSMTP.sent] == ["pat@shore.example"] and out["sent"] == 1     # the reply, not the cold note
    assert db.query(FirmOutbox).filter_by(key="partner:cold").one().status == "queued"
    # one more e-mail and Gmail's own ceiling stops everything
    monkeypatch.setattr(ao, "sent_last_24h", lambda session, now=None, cold_only=False: ceiling)
    assert fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=5)["blocked"] == "gmail ceiling"


def test_the_report_counts_first_touches_against_the_cap_and_lists_the_rest_apart(live):
    db = live
    for i in range(2):
        _interaction(db, make_lead(db, sheriff_days=None, stale_listing=True), f"a{i}@broker.test", "Re: nudge", engaged=True)
    _interaction(db, make_lead(db, sheriff_days=None, stale_listing=True), "o@broker.test", "Quick question")
    _sent_row(db, "p:sms", "sms@txt.voice.google.com", "(text)", kind="reply")
    db.commit()
    rep = tp.throughput_report(db)
    assert rep["first_touch_sent"] == 1 and rep["other_sent"] == 3 and rep["external_sent_today"] == 4
    lines = tp.render_lines(rep)
    assert lines[1].startswith("First touches sent today: 1 of ") and "External" not in "\n".join(lines)
    assert any(l.startswith("Follow-ups, replies and texts (on top of the cap): 3") for l in lines)
    assert tp.flat(rep)["thr_sent"] == 1 and tp.flat(rep)["thr_all"] == 4


def test_a_queued_row_on_a_human_only_deal_is_not_a_clean_candidate(live):
    db = live
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    row = _queue(db, "partner:locked", "ken@cleanbuyers.example")
    _queue(db, "partner:open", "amy@cleanbuyers2.example")
    row.lead_id = lead.id
    dl.lock(db, lead_id=lead.id)
    db.commit()
    assert dl.human_only(db, lead_id=lead.id)
    assert tp.throughput_report(db)["remaining_clean_firm_rows"] == 1


# -- attendance wording is a hard block at every send choke point -----------------------------------------------------------
def _attend_packet(lead, body):
    packet = ao.build_opener(lead)
    packet.email_body = body
    packet.subject = "Question on the house"
    return packet


def test_attendance_wording_blocks_deliver_for_cold_and_engaged_sends(live):
    db = live
    lead = _agent_lead(db, "ok@brokerok.example")
    db.commit()
    body = ("Hi Pat,\n\nI'll meet you at the house Thursday.\n\nJordan\n\n" + ao.build_opener(lead).email_body)
    for engaged in (False, True):
        with pytest.raises(RuntimeError, match="says the operator attends the property"):
            ao.deliver(_attend_packet(lead, body), session=db, now=SAT, smtp_factory=FakeSMTP, engaged=engaged)
    assert FakeSMTP.sent == []


def test_attendance_wording_blocks_a_queued_outbox_row_and_a_typed_answer(live):
    from engine.streams.base import Outbound
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="pat@shore.example", name="Pat Partner")
    db.add(FirmReply(message_id="<a1@shore>", target_id=t.id, stream="s1", from_email=t.email,
                     subject="Re: Two as-is houses", status="new", intent="question"))
    db.commit()
    rid = db.query(FirmReply).one().id
    with pytest.raises(fo.AddressBlocked, match="physical-attendance"):
        fo.answer_reply(db, rid, "Yes, I can swing by Thursday and walk it.", now=TUE_ET)
    row = fo.enqueue(db, Outbound(stream="s1", key="x:att", to=t.email, subject="Re: x", body="I'll be there at 2 PM.",
                                  kind="reply", target_id=t.id, commercial=False, priority=fo.PRIORITY_REPLY), TUE_ET)
    ok = fo.enqueue(db, Outbound(stream="s1", key="x:ok", to=t.email, subject="Re: y", body="I'll be in touch Friday.",
                                 kind="reply", target_id=t.id, commercial=False, priority=fo.PRIORITY_REPLY), TUE_ET)
    db.commit()
    fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=5)
    db.expire_all()
    assert db.get(type(row), row.id).status == "blocked" and "physical-attendance" in db.get(type(row), row.id).reason
    assert db.get(type(ok), ok.id).status == "sent"


def test_pause_stats_are_counts_only_and_say_how_far_the_pause_is_from_its_rule(live):
    from engine import cold_guard
    db = live
    for i in range(6):
        cold_guard.log_bounce(db, f"gone{i}@example.com")
    db.commit()
    st = cold_guard.pause_stats(db)
    assert st["pause_bounced"] == 6 and st["pause_cold_sent"] == 0 and st["pause_rate_pct"] == 600.0
    assert st["pause_rule"] == "5+ and >8%" and st["pause_window_days"] == 7
    assert "example.com" not in str(st)
