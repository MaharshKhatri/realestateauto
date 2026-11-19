"""2026-11-18: verified builders / developers hear about a heavy-rehab / high-ARV deal in their county or corridor (priced
at the deal's default fee) and nothing else; the stale 2017-source contractors never get cold mail; and the 14 Example Ave
JV agreement prints exact, complete figures at all three tiers ($480,000 locked, $490,000 default, $495,000 stretch)."""
from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from core.config import settings
from db.models import FirmOutbox
from engine import deal_locks as dl
from engine import firm_outbox as fo
from engine import partner_blast as pb
from engine.gmail_autopilot import now_eastern
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_gmail_autopilot import live  # noqa: F401 - pytest fixture
from tests.test_partner_blast import SAT, SAT_ET, _world
from tests.test_partner_waterfall import _our_offer


@pytest.fixture()
def rules(monkeypatch):
    monkeypatch.setitem(settings(), "partner_auto", {**settings()["partner_auto"], "teaser_economics": True,
                                                     "dynamic_fee": True, "economics_gate": False})


def _builder(db, email, county="Monmouth", **data):
    return fo.upsert_target(db, kind="builder_developer", stream="s13", email=email, org=f"{email.split('@')[0]} Builders",
                            name="Bob Builder", county=county, data={"partner_ok": 1, "state": "NJ", **data})


def _cosmetic(db, ld):
    v = ld.property.current_valuation
    v.arv_estimate = 500000
    v.assumptions_json = {**(v.assumptions_json or {}), "quant": {"arv": 500000, "repairs": 20000,
                                                                 "annual_taxes_used": 9000, "buyer_max": 495000}}
    db.flush()


# -- 1. builders on a heavy-rehab / high-ARV deal ------------------------------------------------------------------------
def test_a_verified_builder_in_the_county_or_corridor_gets_the_high_arv_deal(live, rules):
    db = live
    _world(db)
    ld = _our_offer(db)                                         # ARV $700,000
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"will@early.example": 10_000})
    here = _builder(db, "bob@monmouthbuilds.example", "Monmouth")
    near = _builder(db, "ocean@oceanbuilds.example", "Ocean")                     # same Central / Shore corridor
    far = _builder(db, "bergen@bergenbuilds.example", "Bergen")                   # North NJ: another corridor
    unverified = fo.upsert_target(db, kind="builder_developer", stream="s13", email="plain@x.example", county="Monmouth")
    stale = _builder(db, "old@stale.example", "Monmouth", do_not_cold_email=1, stale_2017_source=1)
    passed = _builder(db, "pass@x.example", "Monmouth", passed_leads={str(ld.id): "2026-11-18"})
    db.flush()
    assert pb.builder_deal(ld)
    picked = {c.email for c in pb.pick(db, "Monmouth", 50, lead_id=ld.id, builders=True)}
    assert {here.email, near.email} <= picked
    assert not ({far.email, unverified.email, stale.email, passed.email} & picked)
    assert here.email not in {c.email for c in pb.pick(db, "Monmouth", 50, lead_id=ld.id, builders=False)}


def test_the_teaser_a_builder_gets_is_priced_at_the_new_buyer_default(live, rules):
    db = live
    _world(db)
    ld = _our_offer(db)
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"will@early.example": 10_000})
    _builder(db, "bob@monmouthbuilds.example", "Monmouth")
    db.flush()
    e = pb.deal_economics(ld)
    assert e["fee"] == 20_000 and e["basis"] == 490_000                         # the default, not the locked $480,000
    assert pb.deal_economics(ld, "will@early.example")["basis"] == 480_000      # an early buyer keeps theirs
    spec = pb.auto_spec(ld, "pof")
    res = pb.queue(db, spec, SAT_ET)
    db.commit()
    rows = db.query(FirmOutbox).filter(FirmOutbox.to_email == "bob@monmouthbuilds.example").all()
    assert res["blast_queued"] >= 1 and rows and "Target purchase ~$490,000" in rows[0].body
    assert "470" not in rows[0].body and not fo.names_street(rows[0].body)


def test_a_cosmetic_deal_under_600k_is_not_shown_to_builders(live, rules):
    db = live
    _world(db)
    ld = _our_offer(db)
    _cosmetic(db, ld)
    _builder(db, "bob@monmouthbuilds.example", "Monmouth")
    db.flush()
    assert not pb.builder_deal(ld)
    res = pb.queue(db, {**pb.auto_spec(ld, "pof"), "key": "cosmetic"}, SAT_ET)
    db.commit()
    assert db.query(FirmOutbox).filter(FirmOutbox.to_email == "bob@monmouthbuilds.example").count() == 0
    assert res["blast_picked"] >= 0


def test_a_stale_2017_source_contractor_never_gets_a_cold_note(live):
    db = live
    t = _builder(db, "p.partika@yahoo.example", "Mercer", do_not_cold_email=1, stale_2017_source=1)
    db.flush()
    assert fo.stop_reason(db, t.email, t) and "do not cold" in fo.stop_reason(db, t.email, t)
    assert fo.stop_reason(db, t.email, t, human=True) is None                  # the operator's own answer still goes


# -- 4. the 14 Example Ave JV agreement at all three tiers ---------------------------------------------------------------------
def _held_text(row: FirmOutbox) -> str:
    path = Path("/tmp") / f"jv-tier-{row.id}.pdf"
    path.write_bytes(base64.b64decode(row.attachments_json[0]["b64"]))
    return " ".join(" ".join((p.extract_text() or "") for p in PdfReader(str(path)).pages).split())


def test_the_example_jv_agreement_is_exact_and_complete_at_every_tier(live, rules):
    db = live
    _world(db)
    ld = _our_offer(db)                                           # contract price $470,000
    dl.set_partner_fees(db, ld.id, default=20_000, locked={"will@early.example": 10_000, "tie@break.example": 25_000})
    targets = {}
    for email, name in (("will@early.example", "Wes Sample"), ("new@builder.example", "Nora Builder"),
                        ("tie@break.example", "Tia Breaker")):
        targets[email] = fo.upsert_target(db, kind="flipper", stream="s1", email=email, name=name,
                                          data={"nda_signed": 1, "pitched_leads": [ld.id]})
    db.commit()
    want = {"will@early.example": ("$480,000", "$10,000"), "new@builder.example": ("$490,000", "$20,000"),
            "tie@break.example": ("$495,000", "$25,000")}
    for email, t in targets.items():
        mail = SimpleNamespace(message_id=f"<w-{t.id}@p>", subject="Re: deals", from_email=email,
                               text="I'd like to walk it Thursday.", in_reply_to=None, references=[], received=SAT)
        assert fo.handle_reply(db, mail, t.id, SAT).intent == "partner_deal_match"
    db.commit()
    for email, (price, fee) in want.items():
        t = targets[email]
        row = db.query(FirmOutbox).filter(FirmOutbox.key == f"jvdoc:<w-{t.id}@p>").one()
        text = _held_text(row)
        others = {p for e, (p, _f) in want.items() if e != email}
        assert price in text and fee in text and "$470,000" in text, (email, text[:400])
        assert not any(o in text for o in others), email
        assert price in row.body
        for bad in ("None", "TODO", "undefined", "{", "}", "%s", "$0 ", "$nan"):
            assert bad not in text, (email, bad)
        assert t.name in text and "Asbury Park" in text and "Monmouth" in text


def test_the_principal_signs_with_the_full_name(monkeypatch):
    from engine import contracts
    op = settings().operator
    monkeypatch.setitem(op, "name", "Maharsh")
    monkeypatch.setitem(op, "company_name", "Maharsh Khatri")
    assert contracts.principal_name() == "Maharsh Khatri"
    monkeypatch.setitem(op, "name", "Jordan Operator")
    monkeypatch.setitem(op, "company_name", "Garden State Home Buyers LLC")
    assert contracts.principal_name() == "Jordan Operator"                      # a different company: the person
    text = contracts.build_partner_buyout_agreement("14 Example Ave, Asbury Park", "Monmouth", "NJ", "Wes Sample", None,
                                                    470000, 10000, 480000)
    assert "Jordan Operator" in str(text.blocks)
