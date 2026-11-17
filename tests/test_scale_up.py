"""The 2026-11-14 scale-up: 110 cold e-mails a day (80 listing-agent openers + 30 partner / buyer notes) on one shared
4.5-6.5 minute clock, the three clone tiers, the listing-facts backfill, a wider morning harvest and the Day-3 /
Day-7 nudge cadence."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from core.config import settings
from db.models import Interaction
from engine import cold_guard
from engine import gmail_autopilot as gm
from engine import lead_scoring as ls
from engine import listing_facts as lf
from engine.crm import TZ
from engine.offer_math import fees
from tests.factories import make_lead
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture

MON = {"county": "Monmouth", "municipality": "ASBURY PARK CITY", "city": "Asbury Park", "zip_code": "07712"}


@pytest.fixture()
def tiers(monkeypatch):
    monkeypatch.setitem(settings(), "clone", {**settings()["clone"], "tiers": True})


def _listed(db, *, ask, offer_ratio, units=1, text="Sold as-is, needs work.", **kw):
    buyer_max = ask * offer_ratio + fees()[0]
    ld = make_lead(db, sheriff_days=None, stale_listing=True, list_price=ask, dwellings=units, listing_text=text,
                   assumptions={"quant": {"buyer_max": buyer_max}}, **{**MON, **kw})
    db.commit()
    return ld


# -- the three tiers ----------------------------------------------------------------------------------------------------
def test_the_three_tiers_fill_in_order_and_nothing_retail_or_lowball_gets_in(db, tiers):
    t1 = _listed(db, ask=500000, offer_ratio=0.80, units=2, text="Two family, tenants in place.")
    t2a = _listed(db, ask=500000, offer_ratio=0.73, text="Sold as-is. Cash only.")
    t2b = _listed(db, ask=500000, offer_ratio=0.76, text="Nice colonial on a quiet street.")
    t3 = _listed(db, ask=500000, offer_ratio=0.66, text="Needs work. Estate sale.", sqft=None)
    low = _listed(db, ask=500000, offer_ratio=0.60, text="Needs work. Estate sale.", sqft=None)
    sized = _listed(db, ask=500000, offer_ratio=0.66, text="Needs work. Estate sale.", sqft=1500)
    retail = _listed(db, ask=500000, offer_ratio=0.85, text="Fully renovated, move-in ready, new kitchen.")
    high = _listed(db, ask=500000, offer_ratio=0.97, text="Needs work.")
    got = {ld.id: ls.score(db, ld) for ld in (t1, t2a, t2b, t3, low, sized, retail, high)}
    assert got[t1.id].tier == 1 and got[t2a.id].tier == 2 and got[t2b.id].tier == 2 and got[t3.id].tier == 3
    assert not got[low.id].eligible and not got[sized.id].eligible
    assert got[retail.id].why_not == "retail / renovated listing" and "check the comps" in got[high.id].why_not
    order = [s.lead_id for s in ls.eligible(db, [t3, t2b, t1, t2a, low])]
    assert order[0] == t1.id and order[-1] == t3.id and set(order[1:3]) == {t2a.id, t2b.id}
    counts = ls.tier_counts(db)
    assert (counts["tier1"], counts["tier2"], counts["tier3"]) == (1, 2, 1) and counts["tier1_new"] == 1


def test_a_two_family_the_listing_names_counts_as_multi_family(db, tiers):
    ld = _listed(db, ask=500000, offer_ratio=0.80, units=1, text="Legal 2-family, each unit 1,000 sq ft. Tenants.")
    lf.enrich(db, limit=None)
    db.commit()
    s = ls.score(db, ld)
    assert "2 units" in s.parts and s.tier == 1 and ld.property.dwellings == 1      # the record itself isn't changed


# -- listing facts and the harvest --------------------------------------------------------------------------------------
def test_units_are_read_from_the_listing_words():
    assert lf.units_stated("Legal 2-family home") == 2 and lf.units_stated("Triplex, great income") == 3
    assert lf.units_stated("3 unit building, rents $1,800") == 3 and lf.units_stated("Two family colonial") == 2
    assert lf.units_stated("4 bedrooms, 2 car garage") is None and lf.units_stated(None) is None


def test_the_harvest_keeps_every_price_cut_and_every_two_to_four_family():
    from agents.scrapers.stale_listing_distress_agent import qualifies
    base = {"status": "for_sale", "property_type": "single_family", "list_price": 400000, "days_on_market": 10,
            "description": "Lovely home."}
    assert qualifies(base, 60, 900000)[0] is False
    assert qualifies({**base, "price_reduced": True}, 60, 900000)[0] is True        # a fresh cut (was 45+ days only)
    assert qualifies({**base, "property_type": "multi_family"}, 60, 900000)[0] is True
    assert qualifies({**base, "status": "pending", "price_reduced": True}, 60, 900000)[0] is False


# -- one clock, even pace -----------------------------------------------------------------------------------------------
def test_the_shared_clock_spaces_cold_mail_and_the_day_is_paced(db):
    now = datetime(2026, 11, 14, 10, 0, tzinfo=TZ)
    assert cold_guard.cold_gap_ok(db, now)
    nxt = cold_guard.note_cold_send(db, now)
    gap = (nxt - cold_guard._utc(now)).total_seconds() / 60
    assert 4.5 <= gap <= 6.5
    assert not cold_guard.cold_gap_ok(db, now + timedelta(minutes=3.4))   # the 3.5-minute floor
    assert cold_guard.cold_gap_ok(db, now + timedelta(minutes=6.6))
    nine = datetime(2026, 11, 14, 9, 0)
    assert cold_guard.on_pace(7, 80, nine) and not cold_guard.on_pace(10, 80, nine)   # 1 hour in: 7 + 1 slack
    assert cold_guard.on_pace(79, 80, datetime(2026, 11, 14, 19, 59)) and not cold_guard.on_pace(80, 80, nine)


def test_the_drip_sends_one_opener_per_run_on_the_clock_and_nudges_ride_along(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    cards = [{"lead_id": 1, "address": "1 A St", "kind": "followup", "touch": 2, "agent": "A"},
             {"lead_id": 2, "address": "2 B St", "kind": "mls_fixer", "touch": 1, "agent": "B"},
             {"lead_id": 3, "address": "3 C St", "kind": "mls_fixer", "touch": 1, "agent": "C"}]
    sent: list[int] = []
    monkeypatch.setattr(gm, "pick_cards", lambda s, limit, now=None: ([c for c in cards if c["lead_id"] not in sent],
                                                                      []))

    def fake_run(now=None, smtp_factory=None, sleep=None, picked=None, **k):
        for item in picked:
            sent.append(item["lead_id"])
            gm.campaign.log.append({**item, "status": "sent"})
        return gm.campaign
    monkeypatch.setattr(gm, "run_daily_outbound_autopilot", fake_run)
    t = datetime(2026, 11, 14, 11, 0, tzinfo=TZ)                         # a Saturday: openers go every day now
    monkeypatch.setenv("OPENER_DAYS", "0-6")
    first = gm.drip_openers(80, now=t)
    assert first["openers"] == 1 and first["followups"] == 1 and sent == [1, 2]
    assert gm.drip_openers(80, now=t + timedelta(minutes=2)) is None      # the clock: no second opener 2 min later
    later = gm.drip_openers(80, now=t + timedelta(minutes=7))
    assert later["openers"] == 1 and sent == [1, 2, 3] and later["openers_today"] == 2
    assert later["openers_ai_today"] == 0                                 # no Claude-written opener on these cards
    assert gm.drip_openers(80, now=datetime(2026, 11, 14, 21, 0, tzinfo=TZ)) is None   # after 8 PM


# -- Day 3 and Day 7, then nothing --------------------------------------------------------------------------------------
def test_an_unanswered_agent_gets_a_nudge_on_day_3_and_day_7_then_none(db, monkeypatch):
    from engine import agent_outreach as ao
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "nudge_days": [3, 7]})
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    mon = datetime(2026, 11, 9, 10, 0, tzinfo=TZ)
    assert ao.first_followup(mon) == datetime(2026, 11, 12, 10, 0)                    # Day 3 (Thursday)
    assert ao.first_followup(mon, engaged=True) == ao.followup_time(mon)             # a live thread: 48 hours
    db.add(Interaction(lead_id=lead.id, channel="email_smtp", outcome=ao.OPENER_OUTCOME, notes="opener",
                       occurred_at=datetime(2026, 11, 9, 10, 0)))
    db.flush()
    assert ao.next_nudge(db, lead, mon + timedelta(days=3)) == datetime(2026, 11, 16, 10, 0)   # Day 7 (Monday)
    db.add(Interaction(lead_id=lead.id, channel="email_smtp", outcome="AGENT_FOLLOWUP_SENT", notes="nudge 1",
                       occurred_at=datetime(2026, 11, 12, 10, 0)))
    db.flush()
    assert ao.next_nudge(db, lead, mon + timedelta(days=7)) is None                  # the cadence is done
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "nudge_days": []})
    assert ao.next_nudge(db, lead, mon) == ao.followup_time(mon)                     # the old 48-hour cadence


# -- partner notes in every county with a live offer --------------------------------------------------------------------
def test_every_county_with_a_live_offer_gets_its_co_buyer_note_daily(live, monkeypatch):
    from engine import offer_math as om
    from engine import partner_blast as pb
    from tests.test_partner_blast import SAT, SAT_ET, _world
    db = live
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "enabled": True, "daily_sweep": True,
                                                     "county_gap_days": 2, "max_per_day": 6})
    monkeypatch.setattr(om, "firm_offer", lambda lead, session=None, **k: om.FirmOffer(tier="ask_first", final=470000,
                                                                                      ask=520000))
    _world(db)
    from db.models import Lead
    live_lead = db.query(Lead).filter(Lead.offer_amount.is_not(None)).first()
    live_lead.last_contact_at = SAT - timedelta(days=2)
    db.commit()
    out = pb.auto_run(db, SAT_ET)
    db.commit()
    assert out["auto_blasts"] == 1 and out["auto_queued"] >= 1
    assert pb.auto_run(db, SAT_ET)["auto_blasts"] == 0                    # the county heard from us today


def test_enrich_finds_a_harvested_listing_through_its_signal_not_a_property_id(db):
    """2026-11-14: the cloud's backfill read 0 listings: harvested listings carry no property_id (the house is the one
    whose live listing signal names the listing), and enrich only looked at property_id."""
    from db.models import Listing
    ld = make_lead(db, sheriff_days=None, stale_listing=True, list_price=420000, dwellings=1, sqft=None,
                   listing_text="Legal 2-family, approx 2,100 sq ft. Rents $1,900/mo and $2,000/mo.")
    lst = db.query(Listing).filter_by(property_id=ld.property_id).one()
    lst.property_id = None                                   # as the harvest stores it
    db.commit()
    out = lf.enrich(db, limit=None)
    db.commit()
    assert out["listings_read"] == 1 and out["sqft_found"] == 1 and out["units_found"] == 1
    assert ld.property.sqft == 2100 and lf.parsed(lst)["units"] == 2


def test_the_desk_run_closest_to_the_clock_target_sends_but_never_before_the_floor(db):
    """2026-11-15: a 6.2-minute target missed the desk run at 5.9 minutes, so cold mail went every 12 minutes. The run
    within 1.5 minutes of the target sends; nothing goes sooner than the 3.5-minute floor after the last cold e-mail."""
    import random
    now = datetime(2026, 11, 15, 10, 0, tzinfo=TZ)
    cold_guard.note_cold_send(db, now, rng=random.Random(1), who="opener")
    st = cold_guard._state(db, cold_guard.CLOCK_KEY)
    target = (datetime.fromisoformat(st["next_ok"]) - cold_guard._utc(now)).total_seconds() / 60
    assert st["last_opener"] and 4.5 <= target <= 6.5
    assert not cold_guard.cold_gap_ok(db, now + timedelta(minutes=2.9))             # nothing inside 3 minutes
    assert cold_guard.cold_gap_ok(db, now + timedelta(minutes=max(3.5, target - 1.4)))
    cold_guard._save(db, cold_guard.CLOCK_KEY, {**st, "next_ok": (cold_guard._utc(now) + timedelta(minutes=4.5))
                                                 .isoformat(timespec="seconds")})
    assert not cold_guard.cold_gap_ok(db, now + timedelta(minutes=3.4))             # the floor always holds
    assert cold_guard.cold_gap_ok(db, now + timedelta(minutes=3.6))                 # a run 3.6 minutes later sends
    cold_guard._save(db, cold_guard.CLOCK_KEY, {**st, "next_ok": (cold_guard._utc(now) + timedelta(minutes=6.2))
                                                 .isoformat(timespec="seconds")})
    assert cold_guard.cold_gap_ok(db, now + timedelta(minutes=5.9))                 # the next desk run sends


def test_the_drip_gives_its_slot_to_a_partner_note_that_is_further_behind(db):
    now = datetime(2026, 11, 15, 11, 0, tzinfo=TZ)
    # notes ahead (or none waiting): the opener keeps the slot
    assert not cold_guard.yield_to_notes(db, now, opener_share=0.1, note_share=0.2, notes_waiting=True)
    assert not cold_guard.yield_to_notes(db, now, opener_share=0.1, note_share=0.0, notes_waiting=False)
    # notes behind: the slot goes to the note, once; if no note used it, not again for 30 minutes
    assert cold_guard.yield_to_notes(db, now, opener_share=0.1, note_share=0.0, notes_waiting=True)
    assert not cold_guard.yield_to_notes(db, now + timedelta(minutes=6), opener_share=0.1, note_share=0.0,
                                         notes_waiting=True)
    assert cold_guard.yield_to_notes(db, now + timedelta(minutes=31), opener_share=0.1, note_share=0.0,
                                     notes_waiting=True)
    # a note used the slot: the next yield may come at once
    cold_guard.note_cold_send(db, now + timedelta(minutes=32), who="note")
    assert cold_guard.yield_to_notes(db, now + timedelta(minutes=38), opener_share=0.2, note_share=0.03,
                                     notes_waiting=True)


def test_the_drip_skips_its_opener_while_a_waiting_partner_note_is_behind(live, monkeypatch):
    from db.database import session_scope
    from db.models import FirmOutbox
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "shared_cold_clock": True})
    monkeypatch.setenv("OPENER_DAYS", "0-6")
    from db.models import SwarmState
    with session_scope() as s:
        s.add(FirmOutbox(key="pn:1", stream="s1", kind="partner_note", priority=2, to_email="buyer@flip.test",
                         subject="co-buy", body="Hi", status="queued"))
        s.add(SwarmState(key=gm.DAILY_KEY, value_json={"date": "2026-11-15", "sent_total": 2, "nudges": 0}))
    cards = [{"lead_id": 2, "address": "2 B St", "kind": "mls_fixer", "touch": 1, "agent": "B"}]
    sent: list[int] = []
    monkeypatch.setattr(gm, "pick_cards", lambda s, limit, now=None: ([c for c in cards if c["lead_id"] not in sent],
                                                                      []))

    def fake_run(now=None, smtp_factory=None, sleep=None, picked=None, **k):
        for item in picked:
            sent.append(item["lead_id"])
            gm.campaign.log.append({**item, "status": "sent"})
        return gm.campaign
    monkeypatch.setattr(gm, "run_daily_outbound_autopilot", fake_run)
    t = datetime(2026, 11, 15, 11, 0, tzinfo=TZ)
    assert gm.drip_openers(80, now=t) is None and sent == []                        # the note's turn
    later = gm.drip_openers(80, now=t + timedelta(minutes=6))                       # no note went: the opener goes
    assert later["openers"] == 1 and sent == [2]


def test_the_partner_note_report_counts_statuses_and_reasons_without_addresses(db):
    from db.models import FirmOutbox
    from engine import firm_outbox as fo
    rows = [("queued", None), ("sent", None), ("blocked", "street address before the partner's non-circumvention"),
            ("skipped", "the domain doesn't exist"), ("skipped", "street before agreement: 12 Elm St")]
    for i, (status, reason) in enumerate(rows):
        db.add(FirmOutbox(key=f"pn:{i}", stream="s1", kind="partner_note", priority=2, to_email=f"b{i}@flip.test",
                          subject="co-buy", body="Hi", status=status, reason=reason))
    db.commit()
    r = fo.notes_report(db)
    assert r["notes_queued"] == 1 and r["notes_sent"] == 1 and r["notes_skipped"] == 2
    assert r["notes_block_street_address_before"] == 1 and r["notes_skipp_the_domain_doesn"] == 1
    assert not any("elm" in k or "flip" in k or any(c.isdigit() for c in k) for k in r)


def test_drip_skip_reason_after_hours():
    """A drip that sends nothing says why (run log `drip_skip`)."""
    assert gm.drip_openers(80, now=datetime(2026, 11, 14, 21, 0, tzinfo=TZ)) is None
    assert gm.last_drip_skip == "off_hours"


def test_pof_priority_notes_alternate_with_openers(db):
    """POF partner notes jump the share rule but take every other cold slot, never all of them."""
    now = datetime(2026, 11, 17, 10, 0, tzinfo=TZ)
    kw = dict(opener_share=0.0, note_share=0.1, notes_waiting=True, priority=True)
    assert cold_guard.yield_to_notes(db, now, **kw)                       # no note yet: the POF note goes first
    cold_guard.note_cold_send(db, now + timedelta(minutes=1), who="note")
    assert not cold_guard.yield_to_notes(db, now + timedelta(minutes=7), **kw)    # last was a note: the opener's turn
    cold_guard.note_cold_send(db, now + timedelta(minutes=8), who="opener")
    assert cold_guard.yield_to_notes(db, now + timedelta(minutes=14), **kw)       # then the note again
