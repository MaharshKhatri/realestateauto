"""2026-11-18 (Prompt 4): the partner disposition engine.

- 4.1 one e-mail per partner thread: an answer to a reply whose memo is still queued goes inside that memo; the cold
  teaser asks for the full breakdown with 100% of the upside (no "profit split");
- 4.2 the buyout fee scales with the pre-fee profit ($10K / $15K / $20K / $25K, a step down to keep 18% ROI, a locked
  fee stays); the memo never shows our contract price or an itemized fee;
- 4.3 nothing goes to a partner under $45,000 / 15%, on a tabled deal; "Agreed" / "Yes I agree" is the agreement;
- 4.4 deals rank by the partner's county, then corridor; comps are title-cased with distance, no distressed outlier;
- 4.5 a signed partner who wants to walk / fund gets a held JV agreement the operator releases;
- 4.6 a thread answer goes only to someone in that thread.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest

from core.config import settings
from db.models import FirmOutbox, FirmReply, FirmTarget, InboundReply, Interaction
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import offer_math as om
from engine import partner_blast as pb
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import SAT, _partner, _world
from tests.test_partner_waterfall import _agree, _our_offer


@pytest.fixture()
def live_rules(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "economics_gate": True,
                                                     "dynamic_fee": True, "teaser_economics": True})
    monkeypatch.setitem(settings(), "research_firm", {**settings()["research_firm"], "waterfall_memo": True})


# -- 4.2 ------------------------------------------------------------------------------------------------------------
def test_the_buyout_fee_scales_with_the_pre_fee_profit():
    assert [om.buyout_fee(x) for x in (80_000, 90_000, 130_000, 130_001, 175_000, 175_001)] == \
        [10_000, 15_000, 15_000, 20_000, 20_000, 25_000]
    assert om.buyout_fee(200_000, lambda f: 0.17 if f > 15_000 else 0.20) == 15_000     # stepped down for 18% ROI
    assert om.buyout_fee(200_000, lambda f: 0.10) == 5_000                               # never under $5K (waterfall 2026-11-19)
    assert om.buyout_fee(200_000, locked=10_000) == 10_000


def test_a_locked_fee_stays_and_the_memo_hides_our_contract_price(live, live_rules, monkeypatch):
    db = live
    _world(db)
    ld = _our_offer(db)
    dl.set_locked_fee(db, ld.id, 10_000)
    db.add(Interaction(lead_id=ld.id, channel="email", outcome="OFFER_SENT_TO_AGENT", occurred_at=SAT - timedelta(days=2)))
    t, row = _partner(db)
    db.commit()
    e = pb.deal_economics(ld)
    assert e["fee"] == 10_000 and e["basis"] == 480_000
    monkeypatch.setattr(pb, "qualifies", lambda econ: True)     # the fixture house is under $45K; the shield is tested
    fo.handle_reply(db, _agree(t, row), t.id, SAT)
    db.commit()
    body = db.query(FirmOutbox).filter(FirmOutbox.key.like("memo:%")).one().body
    assert "$470,000" not in body and "Assignment fee" not in body and "Purchase price" not in body
    assert "Target All-In Buyer Acquisition Price: $480,000 cash, as-is" in body
    assert "Status: our cash offer is in with the listing agent." in body


# -- 4.3 ------------------------------------------------------------------------------------------------------------
def test_nothing_goes_to_a_partner_under_45k_or_15_percent_or_on_a_tabled_deal(live, live_rules, monkeypatch):
    db = live
    _world(db)
    ld = _our_offer(db)
    monkeypatch.setattr(pb, "deal_economics", lambda lead: {"profit": 60_000, "roi": 0.134, "basis": 380_000,
                                                            "all_in": 450_000, "rehab": 50_000, "arv": 645_000})
    assert not pb.qualifies(pb.deal_economics(ld)) and pb.auto_spec(ld, "pof") is None and pb.teaser_line(ld) == ""
    monkeypatch.setattr(pb, "deal_economics", lambda lead: {"profit": 80_000, "roi": 0.19, "basis": 480_000,
                                                            "all_in": 640_000, "rehab": 95_000, "arv": 817_000})
    assert pb.auto_spec(ld, "pof") is not None
    dl.mark_tabled(db, ld, seller_floor=800_000, reason="seller floor")
    db.flush()
    assert pb.auto_spec(ld, "pof") is None


def test_the_teaser_never_says_profit_split(live, live_rules, monkeypatch):
    db = live
    _world(db)
    ld = _our_offer(db)
    monkeypatch.setattr(pb, "deal_economics", lambda lead: {"profit": 125_000, "roi": 0.19, "basis": 480_000,
                                                            "all_in": 640_000, "rehab": 95_000, "arv": 817_000})
    spec = pb.auto_spec(ld, "pof")
    for k in ("buyer_body", "agent_body"):
        assert "profit split" not in spec[k] and "100% of the renovation and resale upside" in spec[k]


@pytest.mark.parametrize("text", ["Agreed", "Yes I agree", "Ok agreed.", "I will not contact either party"])
def test_a_standalone_agreement_counts(text):
    assert fo._AGREE.search(text)


def test_not_an_agreement():
    assert not fo._AGREE.search("I agree the price is high") and not fo._AGREE.search("Do you agree?")


# -- 4.4 ------------------------------------------------------------------------------------------------------------
def test_corridors():
    assert fo.corridor("Bergen") == fo.corridor("Union County") == "north_nj"
    assert fo.corridor("Monmouth") == "central_shore_nj" and fo.corridor("Rockland") == "lower_hudson_ny"
    assert fo.corridor("Nowhere") is None


def test_top_comps_title_case_distance_and_no_distressed_outlier(live):
    v = SimpleNamespace(comps_json=[
        {"address": "699-701 E 31ST ST, Paterson", "sold_price": 700000, "sqft": 1400, "distance_mi": 0.35,
         "bucket": "renovated", "sold_date": "2024-05-01"},
        {"address": "12 LOW ST", "sold_price": 200000, "sqft": 1400, "distance_mi": 0.2, "bucket": "distressed"}])
    out = fo._top_comps(live, v)
    assert out == ["699-701 E 31st St ($700,000, 0.35 mi)"]


# -- 4.1 merged answer ------------------------------------------------------------------------------------------------
def test_an_answer_to_a_reply_whose_memo_waits_goes_inside_the_memo(live, live_rules, monkeypatch):
    db = live
    _world(db)
    ld = _our_offer(db)
    t, row = _partner(db)
    db.commit()
    monkeypatch.setattr(fo, "waterfall_memo", lambda *a, **k: "Hello, thank you. The numbers.")
    mail = SimpleNamespace(**{**_agree(t, row).__dict__, "text": "Agreed. How are you getting paid?"})
    r = fo.handle_reply(db, mail, t.id, SAT)
    db.commit()
    assert r.status == "memo_sent"
    out = fo.answer_reply(db, r.id, "Through my JV release at closing, as below.")
    db.commit()
    rows = db.query(FirmOutbox).filter(FirmOutbox.target_id == t.id, FirmOutbox.status == "queued").all()
    assert len(rows) == 1 and out.id == rows[0].id and rows[0].body.startswith("Through my JV release")


# -- 4.5 --------------------------------------------------------------------------------------------------------------
def test_a_signed_partner_who_wants_to_walk_gets_a_held_jv_agreement(live, live_rules, monkeypatch, tmp_path):
    db = live
    _world(db)
    ld = _our_offer(db)
    t, row = _partner(db)
    t.data_json = {**(t.data_json or {}), "nda_signed": 1, "pitched_leads": [ld.id]}
    db.commit()
    from engine import contracts
    pdf = tmp_path / "jv.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    monkeypatch.setattr(contracts, "generate_partner_buyout_agreement_pdf", lambda *a, **k: pdf)
    mail = SimpleNamespace(message_id="<walk@p>", subject="Re: deals", from_email=t.email,
                           text="I'd like to walk it Thursday, POF attached.", in_reply_to=row.message_id,
                           references=[row.message_id], received=SAT)
    r = fo.handle_reply(db, mail, t.id, SAT)
    db.commit()
    assert (r.intent, r.status) == ("partner_deal_match", "jv_held")
    held = db.query(FirmOutbox).filter(FirmOutbox.key.like("jvdoc:%")).one()
    assert held.status == "held" and held.attachments_json and held.lead_id == ld.id
    fo.release_held(db, held.id)
    assert held.status == "queued"


# -- 4.6 --------------------------------------------------------------------------------------------------------------
def test_a_thread_answer_goes_only_to_someone_in_that_thread(live):
    db = live
    _world(db)
    assert fo.thread_recipient_ok(db, "<s1@listbroker.example>", "matt@shorepartners.example")   # agent's thread
    assert fo.thread_recipient_ok(db, "<s1@listbroker.example>", "stacy@listbroker.example") is None
    t = fo.upsert_target(db, kind="investor_agent", stream="s1", email="p@partner.example")
    db.add(FirmReply(message_id="<p1@x>", target_id=t.id, from_email="p@partner.example", body_text="yes"))
    db.flush()
    assert fo.thread_recipient_ok(db, "<p1@x>", "p@partner.example") is None
    assert fo.thread_recipient_ok(db, "<p1@x>", "someone@else.example")
    assert fo.thread_recipient_ok(db, None, "anyone@x") is None


# -- buyer-price ladder (2026-11-18: locked / default / stretch, replacing a paid chat tool's spread math) ---------------
def test_the_stretch_fee_is_the_highest_step_that_keeps_the_buyer_whole():
    # 14 Example Ave: $20K default ($490,000) -> $25K stretch ($495,000); 63 Fixture Ave: $15K default ($405,000) -> $25K ($415,000)
    ok = lambda fee: (0.17, 90_000)                                          # noqa: E731 - every step passes
    assert om.stretch_fee(20_000, ok) == 25_000 and om.stretch_fee(15_000, ok) == 25_000
    assert om.stretch_fee(25_000, ok) == 25_000                              # nothing above the top tier
    assert om.stretch_fee(15_000, lambda f: (0.17 if f <= 20_000 else 0.14, 90_000)) == 20_000     # ROI floor
    assert om.stretch_fee(20_000, lambda f: (0.17, 60_000 if f <= 20_000 else 44_000)) == 20_000    # profit floor
    assert om.stretch_fee(20_000, lambda f: (0.12, 50_000)) == 20_000                                 # already under: stays


def test_buyer_tiers_show_locked_default_and_stretch_with_the_buyers_profit(live, live_rules):
    db = live
    _world(db)
    ld = _our_offer(db)                                   # offer $470,000, ARV $700K, rehab $60K
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"early@buyer.example": 10_000})
    db.flush()
    t = pb.buyer_tiers(ld, "early@buyer.example")
    assert t["locked"]["price"] == 480_000 and t["default"]["price"] == 490_000
    assert t["stretch"]["price"] in (490_000, 495_000) and t["stretch"]["price"] >= t["default"]["price"]
    assert t["default"]["profit"] < pb.buyer_tiers(ld, None)["default"]["profit"] + 1
    assert pb.buyer_tiers(ld, "new@buyer.example")["locked"] is None


def test_a_note_can_quote_the_stretch_to_named_partners_only_when_it_clears_the_floor(live, live_rules, monkeypatch):
    from engine import cloud_desk as cd
    db = live
    _world(db)
    ld = _our_offer(db)
    db.commit()
    monkeypatch.setattr(pb, "buyer_tiers", lambda lead, email=None: {
        "stretch": {"fee": 25_000}, "default": {"fee": 20_000}, "stretch_available": True})
    key = "k" * 32
    out = cd.apply_note(cd.seal_note([{"lead": ld.id, "partner_fees": {"default": 20_000, "stretch_for": ["Bidder@Buyer.example"]}}],
                                     cd.public_hex(key)), key)
    assert out["note_done"] == 1
    db.expire_all()
    assert dl.locked_fee(db, ld.id, "bidder@buyer.example") == 25_000 and dl.locked_fee(db, ld.id, "new@x.example") == 20_000
    monkeypatch.setattr(pb, "buyer_tiers", lambda lead, email=None: {"stretch": {"fee": 20_000}, "stretch_available": False})
    bad = cd.apply_note(cd.seal_note([{"lead": ld.id, "partner_fees": {"stretch_for": ["x@y.example"]}}],
                                     cd.public_hex(key)), key)
    assert bad.get("note_errors")


def test_client_service_inboxes_are_role_inboxes():
    from engine import cold_guard
    for a in ("clientservices@foxroach.com", "customerservice@x.com", "clientcare@x.com", "marketing@x.com"):
        assert cold_guard.risky_address(a), a
