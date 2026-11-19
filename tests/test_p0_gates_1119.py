"""2026-11-19 overnight red-team re-check (M-P0-1, M-P0-2, M-P1-10), invented numbers and "Test St" fixtures only:

- an LOI's possession wording matches the price it carries: the delivered-vacant price says "Vacant at closing", a
  tenant-in-place LOI carries the tenant-in-place price;
- nothing is marketed to buyers for a fee where that fee is licensed activity (Pennsylvania, Act 52 of 2024): partner
  picks / blasts / saved summaries / queued notes, and the deal sheet and JV documents;
- "Agreed, the price is a bit high ..." is not the non-circumvention agreement.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmTarget
from engine import agent_outreach as ao
from engine import contracts as c
from engine import firm_outbox as fo
from engine import partner_blast as pb
from engine import reply_negotiator as rn
from tests.factories import add_contact, make_lead
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import SAT, SAT_ET, SPEC, _partner, _world
from tests.test_partner_waterfall import _our_offer

TENANT_TEXT = "Tenant occupied two-family, rents $1,500 a month each, sold as-is."


def _text(g) -> str:
    return " ".join(next(p for p in g.paths if p.suffix == ".md").read_text().split())


def _two_family(db, listing_text=TENANT_TEXT, list_price=480_000, **kw):
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=list_price, dwellings=2,
                     listing_text=listing_text, **kw)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone="9735550100", email="pat@broker.test",
                company="Garden Realty")
    db.commit()
    return lead


@pytest.fixture()
def postal(monkeypatch):
    monkeypatch.setitem(settings()["operator"], "mailing_address", "PO Box 10, Newark, NJ 07101")
    monkeypatch.setitem(settings()["operator"], "name", "Jordan Operator")


# -- M-P0-1: the LOI possession wording matches the price ---------------------------------------------------------------
def test_a_priced_loi_on_a_two_option_house_says_vacant_not_subject_to_tenancy(db, tmp_path):
    lead = _two_family(db)
    assert c.two_option_house(db, lead)
    text = _text(c.generate(db, lead, "loi", price=480_000, out_root=tmp_path))
    assert "Vacant at closing" in text and "Subject to existing tenancy" not in text


def test_a_house_with_no_two_options_keeps_the_old_possession_default(db, tmp_path):
    lead = _two_family(db, listing_text="Solid two-family, needs a new kitchen.")
    assert not c.two_option_house(db, lead)
    assert "Subject to existing tenancy" in _text(c.generate(db, lead, "loi", price=480_000, out_root=tmp_path))


def test_the_tenancy_the_reply_named_counts_as_two_options(db, tmp_path):
    from db.models import InboundReply
    lead = _two_family(db, listing_text="Solid two-family, needs a new kitchen.")
    db.add(InboundReply(message_id="<t@x>", lead_id=lead.id, from_email="pat@broker.test", status="needs_approval",
                        intents_json=["TENANTS"]))
    db.commit()
    assert "Vacant at closing" in _text(c.generate(db, lead, "loi", price=480_000, out_root=tmp_path))


def test_a_tenant_in_place_loi_carries_the_tenant_price_never_the_vacant_one(db, tmp_path, monkeypatch):
    lead = _two_family(db)
    monkeypatch.setattr(c, "default_price", lambda ld: 480_000)       # the delivered-vacant number the e-mail states
    tenant = rn.tenant_in_place_price(480_000)
    assert tenant < 480_000
    with pytest.raises(c.ContractBlocked) as exc:
        c.generate(db, lead, "loi", price=480_000, keep_tenant=True, out_root=tmp_path)
    assert "tenant-in-place price" in " ".join(exc.value.reasons)
    g = c.generate(db, lead, "loi", price=tenant, keep_tenant=True, out_root=tmp_path)
    assert "Subject to existing tenancy" in _text(g) and "Vacant at closing" not in _text(g)
    assert c.generate(db, lead, "loi", keep_tenant=True, out_root=tmp_path).price == tenant   # no price: Option B


def test_build_packet_attaches_a_vacant_loi_to_the_two_options_email(db, tmp_path, postal):
    lead = _two_family(db, listing_text="Sold strictly as-is, needs work. " + TENANT_TEXT, list_price=340_000,
                       assumptions={"sqft_source": "record"})
    p = ao.build_packet(lead, session=db, out_root=tmp_path)
    assert p.kind == "offer" and "Two options:" in p.email_body, p.email_body
    assert "Vacant at closing" in " ".join(open(p.loi_files["md"]).read().split())
    assert "Subject to existing tenancy" not in open(p.loi_files["md"]).read()


# -- M-P0-2: nothing is marketed for a fee in Pennsylvania ----------------------------------------------------------------
def _pa_lead(db):
    return make_lead(db, sheriff_days=None, stale_listing=True, street_address="2320 Test St", city="Bethlehem",
                     municipality="BETHLEHEM", county="Northampton", zip_code="18017", state_code="PA")


def test_no_deal_sheet_or_jv_document_in_pennsylvania(db):
    pa = _pa_lead(db)
    nj = make_lead(db, sheriff_days=None, stale_listing=True)
    for doc in ("deal_sheet", "jv"):
        gate = c.contract_gate(pa, doc, None)
        assert not gate.allowed and any("never assigned for a fee" in r for r in gate.reasons), (doc, gate)
        with pytest.raises(c.ContractBlocked):
            c.generate(db, pa, doc)
    assert c.contract_gate(nj, "deal_sheet", None).allowed                   # New Jersey is untouched
    assert not any("never assigned" in r for r in c.contract_gate(nj, "jv", None).reasons)
    with pytest.raises(c.StateBlocked):
        c.build_deal_sheet(pa)
    with pytest.raises(c.StateBlocked):
        c.build_jv(pa)


def _qualifying(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "economics_gate": True})
    monkeypatch.setattr(pb, "deal_economics", lambda lead, partner_email=None: {
        "profit": 80_000, "roi": 0.19, "basis": 480_000, "all_in": 640_000, "rehab": 95_000, "arv": 817_000,
        "offer": 470_000, "fee": 10_000, "taxes_held": 5000, "carry": 5000, "capital": 5000, "closing": 5000,
        "contingency": 5000, "months": 6, "resale_net": 700_000})


def test_pick_never_marketed_for_a_pennsylvania_deal(live, monkeypatch):
    db = live
    _world(db)
    ld = _our_offer(db)
    db.commit()
    assert pb.pick(db, "Monmouth", 15, now=SAT, key="x", state="NJ", lead_id=ld.id)          # the NJ control picks people
    assert pb.pick(db, "Monmouth", 15, now=SAT, key="x2", state="PA") == []
    ld.property.state_code = "PA"                                    # the deal's own state decides, whatever was passed
    db.flush()
    assert pb.pick(db, "Monmouth", 15, now=SAT, key="x3", state="NJ", lead_id=ld.id) == []


def test_an_operator_blast_about_a_pennsylvania_lead_is_refused_and_a_nj_one_carries_its_lead(live, monkeypatch):
    db = live
    _world(db)
    ld = _our_offer(db)
    _qualifying(monkeypatch)
    db.commit()
    res = pb.queue(db, {**SPEC, "key": "op-nj", "lead_id": ld.id, "state": "PA"}, SAT_ET)       # the lead's NJ wins
    assert res["blast_queued"] >= 1
    info = fo.partner_info(db, "op-nj")
    assert info["lead_id"] == str(ld.id) and info["state"] == "NJ"
    ld.property.state_code = "PA"
    db.flush()
    with pytest.raises(ValueError, match="Pennsylvania|PA"):
        pb.queue(db, {**SPEC, "key": "op-pa", "lead_id": ld.id}, SAT_ET)
    assert db.query(FirmOutbox).filter(FirmOutbox.key.like("partner:op-pa:%")).count() == 0


def test_a_queued_partner_note_for_a_deal_that_became_pennsylvania_is_never_sent(live, monkeypatch):
    from tests.test_agent_outreach import FakeSMTP
    db = live
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "partner_gap_seconds": [0, 0]})
    _world(db)
    ld = _our_offer(db)
    _qualifying(monkeypatch)
    db.commit()
    pb.queue(db, {**SPEC, "key": "op-late", "lead_id": ld.id}, SAT_ET)
    ld.property.state_code = "PA"                                    # the note was queued before the state was known
    db.commit()
    FakeSMTP.sent = []
    r = fo.send_due(now=SAT_ET, smtp_factory=FakeSMTP, pace=False)
    db.expire_all()
    assert r["sent"] == 0 and not FakeSMTP.sent
    rows = db.query(FirmOutbox).filter(FirmOutbox.key.like("partner:op-late:%")).all()
    assert rows and all(x.status == "blocked" and "PA" in (x.reason or "") for x in rows)


def test_a_yes_to_a_pennsylvania_blast_replays_no_saved_summary(live):
    db = live
    t, row = _partner(db)
    ld = _our_offer(_world_db(db))
    ld.property.state_code = "PA"
    fo.save_partner_info(db, "asbury-1114", {"town": "Asbury Park", "summary": "It's an as-is two-family in Asbury Park, "
                                             "in the $425K-$500K range.", "lead_id": ld.id, "state": "PA"})
    db.commit()
    body = fo.nc_ask_text(db, t, "asbury-1114")
    assert "two-family" not in body and "Asbury Park" not in body and "$425K" not in body
    yes = SimpleNamespace(message_id="<yes@shorepartners>", text="Yes, I would be interested.",
                          subject="Re: " + row.subject, from_email=t.email, in_reply_to=row.message_id,
                          references=[row.message_id], received=SAT)
    r = fo.handle_reply(db, yes, t.id, SAT)
    db.commit()
    assert r.status != "nc_asked" and db.query(FirmOutbox).filter(FirmOutbox.key.like("ncask:%")).count() == 0


def test_the_saved_summary_is_still_replayed_for_a_new_jersey_deal(live):
    db = live
    t, _ = _partner(db)
    fo.save_partner_info(db, "asbury-1114", {"town": "Asbury Park", "summary": "Both are in Asbury Park.", "state": "NJ"})
    db.commit()
    assert "Both are in Asbury Park." in fo.nc_ask_text(db, t, "asbury-1114")


def _world_db(db):
    _world(db)
    return db


def test_the_automatic_paths_and_the_memos_skip_a_pennsylvania_deal(live, monkeypatch):
    from db.models import FirmReply, InboundReply
    db = live
    _world(db)
    ld = _our_offer(db)
    _qualifying(monkeypatch)
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "waterfall_memo": True})
    t, row = _partner(db)
    db.get(FirmTarget, t.id).data_json = {"nda_signed": 1}
    db.commit()
    tgt = db.get(FirmTarget, t.id)
    assert pb.auto_spec(ld, "pof") is not None and ld.id in [d.id for d in fo.warm_deals(db, tgt, 10, SAT)]   # NJ control
    assert fo.waterfall_memo(db, tgt, now=SAT)
    ld.property.state_code = "PA"
    db.flush()
    assert pb.auto_spec(ld, "pof") is None and pb.auto_spec(ld, "accepted") is None
    assert fo.warm_deals(db, tgt, 10, SAT) == [] and fo.waterfall_memo(db, tgt, now=SAT) is None
    # the sweep: a live offer with a recent contact queues nothing for a PA house
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "enabled": True, "daily_sweep": True})
    ld.last_contact_at = SAT
    db.flush()
    out = pb.auto_run(db, now=SAT_ET)
    assert out.get("auto_queued", 0) == 0 and db.query(FirmOutbox).filter(FirmOutbox.key.like("partner:sweep-%")).count() == 0
    # watched price and the corridor dispatch go through warm_deals too
    fo.watch_price(db, ld.id, [tgt.email])
    db.add(FirmReply(message_id="<last@x>", target_id=tgt.id, stream="s1", from_email=tgt.email, subject="Re: hi",
                     status="answered", received_at=SAT))
    db.flush()
    assert fo.notify_priced(db, now=SAT) == 0 and fo.dispatch_corridor_memos(db, now=SAT) == 0
    assert InboundReply  # imported for the fixtures above


def test_the_sms_launchpad_texts_no_buyer_about_a_pennsylvania_deal(live, monkeypatch):
    from scripts import sms_launchpad as sl
    db = live
    _world(db)
    ld = _our_offer(db)
    _qualifying(monkeypatch)
    fo.upsert_target(db, kind="flipper", stream="s1", email="buyer@x.example", name="Pat Partner", county="Monmouth",
                     phone="(732) 555-0100", data={"state": "NJ"})
    db.commit()
    when = datetime(2026, 11, 19, 10, 0, tzinfo=SAT_ET.tzinfo)
    assert {r.phone10 for r in sl.build_rows(db, when)} == {"7325550100"}                  # NJ control
    ld.property.state_code = "PA"
    db.flush()
    assert [r for r in sl.build_rows(db, when) if r.section == "buyers"] == []


# -- M-P1-10: the agreement matcher ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", [
    "Agreed, the price is a bit high but send the addresses",
    "Hi Matt,\nAgreed, the price is a bit high.",
    "Agreed, however I need to see the numbers first",
    "Yes I agree, if the fee is lower",
    "Agreed, unless the seller has another buyer",
    "I agree not to contact the listing agent or seller directly without Maharsh, but only if you send the numbers first",
])
def test_a_contradicted_agreement_is_not_the_agreement(text):
    assert not fo._AGREE.search(text)


@pytest.mark.parametrize("text", [
    "Agreed", "Yes I agree", "Ok agreed.", "I will not contact either party", "Agreed. How are you getting paid?",
    "Agreed. The price is high, but send the addresses.",
    "I agree not to contact the listing agent or seller directly without Maharsh.",
    "Hi Matt,\nYes, I agree. Thanks!", "we won't go around you", "I will not contact either party and work with you\nHow?",
])
def test_the_real_agreements_still_count(text):
    assert fo._AGREE.search(text)


def test_a_qualified_agreement_does_not_unlock_the_addresses(live):
    db = live
    t, row = _partner(db)
    db.commit()
    mail = SimpleNamespace(message_id="<q@shorepartners>", subject="Re: " + row.subject, from_email=t.email,
                           text="Agreed, the price is a bit high. How are you getting paid?", in_reply_to=row.message_id,
                           references=[row.message_id], received=SAT)
    fo.handle_reply(db, mail, t.id, SAT)
    db.commit()
    assert not fo.nda_signed(db.get(FirmTarget, t.id))


# -- a seller who will not take an assignment is no deal to market either ---------------------------------------------------
def test_a_no_assignment_deal_is_not_marketed_to_buyers(live, monkeypatch):
    from engine import deal_locks as dl
    from scripts import sms_launchpad as sl
    db = live
    _world(db)
    ld = _our_offer(db)
    _qualifying(monkeypatch)
    fo.upsert_target(db, kind="flipper", stream="s1", email="buyer@x.example", name="Pat Partner", county="Monmouth",
                     phone="(732) 555-0100", data={"state": "NJ"})
    db.commit()
    when = datetime(2026, 11, 19, 10, 0, tzinfo=SAT_ET.tzinfo)
    assert pb.auto_spec(ld, "pof") is not None and sl.build_rows(db, when)                  # the control
    assert pb.blast_refusal(db, f"auto-{ld.id}") is None
    dl.mark_no_assignment(db, ld.id)
    db.flush()
    assert pb.auto_spec(ld, "pof") is None
    assert "no_assignment" in pb.blast_refusal(db, f"auto-{ld.id}")
    assert [r for r in sl.build_rows(db, when) if r.section == "buyers"] == []
    with pytest.raises(ValueError, match="assignment"):
        pb.queue(db, {**SPEC, "key": "op-na", "lead_id": ld.id}, SAT_ET)
