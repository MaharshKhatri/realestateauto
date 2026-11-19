"""2026-11-18 scan & harden: a buyer or agent who passed (a flag, LOST, or their own reply) is excluded from the outbox, memos
and blasts; a dead address (550 5.1.1) is kept off every list; a listing the operator flagged pending / removed is not
pitched to partners, mailed cold or re-valued until it is confirmed live."""
from __future__ import annotations

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmReply
from engine import agent_outreach as ao
from engine import cloud_desk as cd
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import partner_blast as pb
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY
from tests.test_agent_outreach import FakeSMTP
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_firm import TUE_ET
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import _world
from tests.test_partner_waterfall import _our_offer

KEY = "k" * 32
PASS_TEXT = "I have already been in it. I am going to pass."


def _note(items):
    return cd.apply_note(cd.seal_note(items, cd.public_hex(KEY)), KEY)


# -- passed partners: per deal, never the whole contact ------------------------------------------------------------------
def _two_deals(db):
    _world(db)
    a = _our_offer(db)                                    # the 1102-like deal (offer $475,900)
    from db.models import Lead
    b = [x for x in db.query(Lead).all() if x.id != a.id and x.property is not None][0]
    b.offer_amount = 400000
    db.flush()
    return a, b


def test_a_pass_on_one_deal_leaves_the_partner_open_for_the_next(live):
    db = live
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example",
                         data={"passed_leads": {str(a.id): "2026-11-18"}})
    db.flush()
    assert fo.passed(db, t, a.id) and fo.passed(db, t, b.id) is None and fo.passed(db, t) is None
    street_no = (a.property.street_address or "").split()[0].lower()
    u = fo.upsert_target(db, kind="investor_agent", stream="s1", email="flag@x.example", data={f"passed_{street_no}": "x"})
    db.flush()
    assert fo.passed(db, u, a.id) and fo.passed(db, u, b.id) is None                    # `passed_1102` style flag
    allp = fo.upsert_target(db, kind="investor_agent", stream="s1", email="all@x.example", data={"passed": 1})
    assert fo.passed(db, allp, b.id) and fo.passed(db, allp)                            # blanket: every deal


def test_a_partners_reply_that_passes_is_per_deal_and_the_contact_stays_open(live):
    db = live
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", data={"pitched_leads": [a.id]})
    db.add(FirmOutbox(key="partner:x:josh", stream="s1", priority=PRIORITY_PITCH, kind="partner_note", to_email=t.email,
                      subject="x", body="y", target_id=t.id, status="sent", message_id="<pn@x>"))
    db.commit()
    from types import SimpleNamespace
    mail = SimpleNamespace(message_id="<r1@x>", subject="Re: x", from_email=t.email, in_reply_to="<pn@x>",
                           references=["<pn@x>"], received=None, text=PASS_TEXT)
    r = fo.handle_reply(db, mail, t.id)
    db.commit()
    db.expire_all()
    t = db.get(type(t), t.id)
    assert t.stage == "REPLIED" and str(a.id) in t.data_json["passed_leads"]            # not LOST
    assert fo.passed(db, t, a.id) and fo.passed(db, t, b.id) is None and r.intent == "not_interested"


def test_the_text_of_a_pass_only_covers_the_houses_pitched_before_it(live):
    db = live
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", data={"pitched_leads": [a.id]})
    db.add(FirmReply(message_id="<j1@x>", target_id=t.id, from_email=t.email, body_text=PASS_TEXT))
    db.flush()
    assert fo.passed(db, t, a.id) and fo.passed(db, t, b.id) is None
    assert fo.passed(db, t, a.id, flags_only=True) is None                              # the operator's answers still go


def test_the_outbox_skips_the_deal_they_passed_on_not_the_next_one(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "pace_seconds": [0, 0]})
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", data={"nda_signed": 1})
    t.data_json = {**t.data_json, "passed_leads": {str(a.id): "2026-11-18"}}
    for key, lid in (("memo:<m@x>:a", a.id), ("memo:<m@x>:b", b.id)):
        db.add(FirmOutbox(key=key, stream="s1", priority=PRIORITY_REPLY, kind="reply", to_email=t.email, subject="Re: x",
                          body="the numbers", target_id=t.id, lead_id=lid, status="queued"))
    db.commit()
    FakeSMTP.sent = []
    fo.send_due(now=TUE_ET, smtp_factory=FakeSMTP, pace=False, limit=5)
    db.expire_all()
    rows = {r.key: r for r in db.query(FirmOutbox).filter(FirmOutbox.key.like("memo:<m@x>:%"))}
    assert rows["memo:<m@x>:a"].status == "skipped" and "pass" in rows["memo:<m@x>:a"].reason
    assert rows["memo:<m@x>:b"].status == "sent"


def test_a_memo_leaves_out_the_deal_they_passed_on_and_records_what_it_carried(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "economics_gate": False})
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", county="Monmouth",
                         data={"nda_signed": 1, "passed_leads": {str(a.id): "2026-11-18"}})
    db.flush()
    monkeypatch.setattr(fo, "warm_deals", fo.warm_deals)           # the real filter, run against these two leads
    from engine.streams import s1_acquisitions as s1
    monkeypatch.setattr(s1, "live_offers", lambda s, ref, days=21: [a, b])
    deals = fo.warm_deals(db, t, 10)
    assert a.id not in {d.id for d in deals}


def test_a_blast_for_a_deal_skips_who_passed_on_it_only(live):
    db = live
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", county="Monmouth",
                         data={"passed_leads": {str(a.id): "2026-11-18"}})
    allp = fo.upsert_target(db, kind="flipper", stream="s1", email="all@x.example", county="Monmouth", data={"passed": 1})
    db.flush()
    from engine.gmail_autopilot import now_eastern
    assert pb.lead_of_key(f"auto-{a.id}") == a.id and pb.lead_of_key("monmouth-1102-1118") is None
    on_a, _d, _o = pb.blocked(db, "Monmouth", now_eastern(), 3, f"auto-{a.id}")
    on_b, _d, _o = pb.blocked(db, "Monmouth", now_eastern(), 3, f"auto-{b.id}")
    assert "josh@sack.example" in on_a and "josh@sack.example" not in on_b
    assert "all@x.example" in on_a and "all@x.example" in on_b                        # passed on everything


def test_the_operators_own_answer_to_a_text_pass_still_goes(live):
    db = live
    a, b = _two_deals(db)
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="josh@sack.example", data={"pitched_leads": [a.id]})
    db.add(FirmReply(message_id="<j2@x>", target_id=t.id, from_email=t.email, body_text=PASS_TEXT))
    db.flush()
    assert fo.stop_reason(db, t.email, t, human=True, lead_id=a.id) is None
    assert fo.stop_reason(db, t.email, t, lead_id=a.id) and fo.stop_reason(db, t.email, t, lead_id=b.id) is None


def test_i_will_pass_it_along_is_not_a_no():
    assert fo.classify("I'll pass this along to my partner") != "not_interested"
    assert fo.classify("I am going to pass.") == "not_interested" and fo.classify("I'll pass, thanks") == "not_interested"


# -- dead addresses ---------------------------------------------------------------------------------------------------------
def test_a_dead_address_is_recorded_and_never_re_queued(live):
    db = live
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="margaret.panaro@foxroach.com")
    db.add(FirmOutbox(key="partner:k:margaret", stream="s1", priority=PRIORITY_PITCH, kind="partner_note",
                      to_email=t.email, subject="x", body="y", target_id=t.id, status="queued"))
    db.commit()
    assert _note([{"dead_email": ["Margaret.Panaro@foxroach.com"]}])["note_done"] == 1
    db.expire_all()
    assert "margaret.panaro@foxroach.com" in ao.bounced_emails(db)
    assert fo.stop_reason(db, "margaret.panaro@foxroach.com") == "bounced before"
    assert db.query(FirmOutbox).filter_by(key="partner:k:margaret").one().status == "skipped"


# -- listing status flags ------------------------------------------------------------------------------------------------------
def test_a_flagged_listing_is_not_pitched_mailed_cold_or_re_valued(live, monkeypatch):
    db = live
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "economics_gate": True})
    _world(db)
    ld = _our_offer(db)
    db.commit()
    monkeypatch.setattr(pb, "deal_economics", lambda lead, email=None: {"profit": 80_000, "roi": 0.19, "basis": 485_900,
                                                                        "all_in": 640_000, "rehab": 95_000, "arv": 817_000})
    assert pb.auto_spec(ld, "pof") is not None
    out = _note([{"lead": ld.id, "status_check": {"status": "pending", "since": "2026-11-14"}}])
    assert out["note_done"] == 1
    db.expire_all()
    flag = dl.status_check(db, ld.id)
    assert flag["status"] == "pending" and flag["since"] == "2026-11-14"
    assert pb.auto_spec(db.get(type(ld), ld.id), "pof") is None
    packet = type("P", (), {"lead_id": ld.id, "agent_email": "agent@broker.example"})()
    monkeypatch.setattr(ao, "smtp_ready", lambda: (True, ""))
    with pytest.raises(RuntimeError, match="flagged pending"):
        ao.deliver(packet, session=db)
    assert _note([{"lead": ld.id, "status_check": False}])["note_done"] == 1
    db.expire_all()
    assert dl.status_check(db, ld.id) is None


# -- human-only deals and the confirmed walkthrough ---------------------------------------------------------------------------
def test_a_human_only_deal_gets_nothing_automatic_and_keeps_its_walkthrough(live, monkeypatch):
    from engine import autopilot, gmail_autopilot as gm
    from engine.streams.base import Outbound
    db = live
    _world(db)
    ld = _our_offer(db)
    db.commit()
    assert _note([{"lead": ld.id, "walkthrough": {"when": "Thu 2026-11-19 14:00", "with": "Stacy Stefani",
                                                 "confirmed": "2026-11-18 16:22 (her e-mail)"}},
                  ]) ["note_done"] == 1
    assert _note([{"human_only": {"lead": ld.id}}])["note_done"] == 1
    db.expire_all()
    w = dl.walkthrough(db, ld.id)
    assert w["when"] == "Thu 2026-11-19 14:00" and w["with"] == "Stacy Stefani" and "16:22" in w["confirmed"]
    assert dl.human_only(db, lead_id=ld.id)
    # 1. the deck never hands this deal to the batch / drip (follow-ups, Day-3 / Day-7 nudges)
    monkeypatch.setattr(autopilot, "deck", lambda s, limit=20, now=None: {"cards": [
        {"lead_id": ld.id, "address": "1102 4th Ave", "kind": "followup", "touch": 2, "agent": {"email": "stacy@x.example"}}]})
    picked, skipped = gm.pick_cards(db, 5)
    assert picked == [] and gm.last_pick_stats["locked"] == 1
    # 2. the outbox refuses anything proposed about it (a fallout note, a partner pitch tied to it)
    t = fo.upsert_target(db, kind="investor_agent", stream="s8", email="stacy@x.example")
    row = fo.enqueue(db, Outbound(stream="s8", key="fallout:x", to="stacy@x.example", subject="Re: 1102", body="still stands",
                                  priority=PRIORITY_PITCH, kind="followup", lead_id=ld.id, commercial=False,
                                  target_id=t.id), None)
    assert row is not None and row.status == "blocked" and "human-only" in row.reason
    # 3. the brief carries the walkthrough
    from engine import ceo_audit
    text = ceo_audit.brief(db, ld)
    assert "Walkthrough: Thu 2026-11-19 14:00 with Stacy Stefani" in text and "Human-only" in text
