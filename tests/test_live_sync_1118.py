"""2026-11-18 (live state sync, enrichment, throughput, deliverability):

- sealed-note lead items carry verified unit count / lot / year / 55+ / HOA facts;
- {"clear_pof": street} and {"notify_on_price": {...}} items;
- a held note item that fails stays queued (up to 3 tries), one that went through leaves;
- the live re-value trickle does 25 a run and skips houses under contract;
- comps: a 1995-or-older house is never comped off a 2005+ build; 55+ communities get no final number;
- the deliverability shield: relay / strict-filter / role / numeric addresses get no cold e-mail, a Delay notice
  stops cold follow-ups to that address for 14 days.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from db.models import FirmOutbox, FirmTarget, SwarmState
from engine import cloud_desk as cd
from engine import cold_guard
from engine import firm_outbox as fo
from engine import offer_math
from engine.comps import SubjectKind, kind_mismatch
from tests.factories import add_contact, make_lead

KEY = "k" * 32


class _Firm:
    tier = "ask_first"


def _note(items):
    return cd.seal_note(items, cd.public_hex(KEY))


def test_a_note_saves_verified_units_lot_year_and_a_55_plus_hoa(db, monkeypatch):
    monkeypatch.setattr(offer_math, "firm_up", lambda s, l, **kw: _Firm())
    lead = make_lead(db, sheriff_days=None, stale_listing=True, dwellings=2)
    db.commit()
    out = cd.apply_note(_note([{"lead": lead.id, "sqft": 1774, "dwellings": 1, "lot_size": 0.1148,
                                "year_built": 1948, "taxes": 10738, "age_restricted": True, "hoa_monthly": 308}]), KEY)
    assert out["note_done"] == 1 and out["facts_saved"] == 1
    db.expire_all()
    p = db.get(type(lead.property), lead.property.id)
    assert (p.dwellings, p.sqft, p.lot_size, p.year_built, p.annual_taxes) == (1, 1774, 0.1148, 1948, 10738)
    assert p.raw_json["age_restricted_55_plus"] == 1 and p.raw_json["hoa_monthly"] == 308
    assert "age-restricted (55+) community: the comps must be 55+ sales" in offer_math.certainty_issues(p.lead, db)
    bad = cd.apply_note(_note([{"lead": lead.id, "dwellings": 9}]), KEY)
    assert bad.get("note_errors")                                           # 1-4 units only


def test_the_listing_words_flag_a_55_plus_community():
    from engine.comps import AGE_RESTRICTED
    for t in ("Four Seasons at Lakewood", "55+ active adult community", "a senior community", "age-restricted"):
        assert AGE_RESTRICTED.search(t), t
    assert not AGE_RESTRICTED.search("built in 1955, 4 seasons room")


def test_clear_pof_drops_the_tag_and_the_queued_partner_notes(db):
    from engine import partner_blast as pb
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="p@partner.example")
    db.add(SwarmState(key=pb.POF_KEY, value_json={str(lead.id): {"since": "2026-11-17", "county": "Essex"}}))
    db.add(FirmOutbox(key=f"partner:pof-{lead.id}:p@partner.example", stream="s1", priority=fo.PRIORITY_PITCH,
                      kind="partner_note", to_email="p@partner.example", subject="x", body="y", target_id=t.id,
                      status="queued"))
    db.commit()
    out = cd.apply_note(_note([{"clear_pof": lead.property.street_address}]), KEY)
    assert out["note_done"] == 1
    db.expire_all()
    assert str(lead.id) not in (db.get(SwarmState, pb.POF_KEY).value_json or {})
    row = db.query(FirmOutbox).one()
    assert (row.status, row.reason) == ("skipped", "cleared from the chat")


def test_notify_on_price_tells_each_agreed_partner_once_when_the_house_is_priced(db, monkeypatch):
    from db.models import FirmReply
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="julia@partner.example",
                         data={"nda_signed": 1})
    db.add(FirmReply(target_id=t.id, message_id="<j@p>", from_email="julia@partner.example", subject="Re: x",
                     body_text="Yes, I agree.", status="memo_sent"))
    db.commit()
    assert cd.apply_note(_note([{"notify_on_price": {"lead": lead.id, "emails": ["Julia@partner.example"]}}]),
                         KEY)["note_done"] == 1
    db.expire_all()
    monkeypatch.setattr(fo, "warm_deals", lambda s, tgt, limit=3, now=None: [s.get(type(lead), lead.id)])
    monkeypatch.setattr(fo, "waterfall_memo", lambda s, tgt, limit=3, now=None, lead_ids=None:
                        "Hi Julia, the numbers" if lead_ids else None)
    assert fo.notify_priced(db) == 0                                       # no number in writing yet
    ld = db.get(type(lead), lead.id)
    ld.offer_amount = 400000
    db.commit()
    assert fo.notify_priced(db) == 1
    db.commit()
    assert fo.notify_priced(db) == 0                                       # once per partner
    memo = db.query(FirmOutbox).one()
    assert memo.priority == fo.PRIORITY_REPLY and memo.in_reply_to == "<j@p>" and memo.key.endswith(f":{lead.id}")


def test_a_manual_memo_means_no_second_memo_by_itself(db, monkeypatch):
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="deep@partner.example",
                         data={"nda_signed": 1, "memo_sent": "2026-11-17T18:54"})
    db.commit()
    monkeypatch.setattr(fo, "waterfall_memo", lambda *a, **k: "numbers")
    assert fo.queue_memo(db, t, "<d@p>", "deep@partner.example", "Re: x") is False


def test_a_held_note_item_that_fails_stays_queued_and_one_that_works_leaves(db, monkeypatch):
    calls = []

    def fake(items, now=None, smtp_factory=None):
        calls.append(items[0])
        return {"note_done": 1} if items[0].get("ok") else {"note_done": 0, "note_errors": "ValueError"}

    monkeypatch.setattr(cd, "apply_items", fake)
    night = datetime(2026, 11, 18, 7, 0, tzinfo=timezone.utc)
    cd.hold_scheduled([{"ok": True, "not_before": "2026-11-18T08:00:00"},
                       {"ok": False, "not_before": "2026-11-18T08:00:00"}], night)
    db.commit()
    out = cd.run_scheduled(now=datetime(2026, 11, 18, 13, 5, tzinfo=timezone.utc))
    assert out["scheduled_applied"] == 1 and out["scheduled_failed"] == 1 and out["scheduled_waiting"] == 1
    db.expire_all()
    left = db.get(SwarmState, cd.SCHEDULE_KEY).value_json["items"]
    assert [e["item"].get("ok") for e in left] == [False] and left[0]["tries"] == 1
    cd.run_scheduled(now=datetime(2026, 11, 18, 13, 15, tzinfo=timezone.utc))
    cd.run_scheduled(now=datetime(2026, 11, 18, 13, 25, tzinfo=timezone.utc))
    db.expire_all()
    assert db.get(SwarmState, cd.SCHEDULE_KEY).value_json["items"] == []    # gave up after 3 tries


def test_the_trickle_does_25_a_run_and_skips_houses_under_contract(db, monkeypatch):
    import inspect
    sig = inspect.signature(offer_math.trickle)
    assert (sig.parameters["limit"].default, sig.parameters["budget_seconds"].default,
            sig.parameters["daily_cap"].default) == (25, 90, 500)
    a = make_lead(db, sheriff_days=None, stale_listing=True, assumptions={"comps_need_refresh": True})
    b = make_lead(db, sheriff_days=None, stale_listing=True, assumptions={"comps_need_refresh": True})
    b.status_stage = "UNDER_CONTRACT"
    db.commit()
    seen = []
    monkeypatch.setattr(offer_math, "firm_up", lambda s, l, **kw: seen.append(l.id) or _Firm())
    offer_math.trickle(db)
    assert a.id in seen and b.id not in seen


def test_an_old_house_is_never_comped_off_a_2005_or_newer_build():
    old = SubjectKind(year_built=1990)
    assert kind_mismatch(old, "single_family", 2015) == "new construction"
    assert kind_mismatch(old, "single_family", 2004) is None
    assert kind_mismatch(SubjectKind(year_built=2001), "single_family", 2015) is None


def test_relay_strict_filter_role_and_numeric_addresses_get_no_cold_mail():
    for addr in ("agent.x@abc.leadrouter.com", "x@cendant.com", "joe@nyc.rr.com", "joe@hvc.rr.com",
                 "sam@optonline.net", "pat@earthlink.net", "info@brokerage.com", "office@b.com", "leads@b.com",
                 "noreply@b.com", "48213377@b.com"):
        assert cold_guard.risky_address(addr), addr
    for addr in ("jane.doe@brokerage.com", "sellwithjane@gmail.com", "j123@b.com"):
        assert cold_guard.risky_address(addr) is None, addr


def test_a_delay_notice_stops_cold_follow_ups_to_that_address_for_14_days(db):
    now = datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc)
    cold_guard.record_delayed(db, ["Slow@Server.example"], now)
    db.commit()
    assert cold_guard.delayed(db, "slow@server.example", now + timedelta(days=3))
    assert not cold_guard.delayed(db, "slow@server.example", now + timedelta(days=15))
    assert not cold_guard.delayed(db, "other@server.example", now)


def test_a_cold_send_to_a_risky_address_is_refused(db, monkeypatch):
    from engine import agent_outreach as ao
    lead = make_lead(db, sheriff_days=None, stale_listing=True)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Ann", email="ann@optonline.net")
    db.commit()
    monkeypatch.setattr(ao, "smtp_ready", lambda: (True, ""))
    monkeypatch.setattr(cold_guard, "paused", lambda s, now=None: None)
    from types import SimpleNamespace
    packet = SimpleNamespace(lead_id=lead.id, agent_email="ann@optonline.net")
    try:
        ao.deliver(packet, session=db)
    except RuntimeError as exc:
        assert "blocked" in str(exc) and "optonline.net" in str(exc)
    else:
        raise AssertionError("a cold e-mail to a strict-filter mailbox went out")


def test_a_short_deck_lets_an_agent_hear_about_another_house_after_48_hours(db, monkeypatch):
    """Fewer than `short_deck_cards` (80) cards: the same-agent gap drops from 72 to 48 hours."""
    from core.config import settings
    from engine import autopilot
    from engine import gmail_autopilot as gm
    monkeypatch.setitem(settings(), "gmail_autopilot", {**dict(settings().get("gmail_autopilot") or {}),
                                                         "agent_cold_gap_hours": 72, "short_deck_cards": 80})
    seen = {}
    monkeypatch.setattr(autopilot, "deck", lambda s, limit=20, now=None: {"cards": []})
    monkeypatch.setattr(gm, "agents_written_recently", lambda s, now=None, hours=72: seen.setdefault("h", hours) and set())
    gm.pick_cards(db, 5)
    assert seen["h"] == 48
