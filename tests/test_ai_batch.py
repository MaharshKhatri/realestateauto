"""2026-11-15, the Claude batch burner (engine/ai_batch.py + engine/ai_jobs.py): the $90 ceiling holds whatever the
batches cost, every answer is checked before it is written, and what is written can only make the desk more careful
(a lower value, a hold, an opener that still passes the copy rules at send time)."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core.config import settings
from db.models import CompAIAudit, Lead, ListingAIInsight, PartnerAIProfile
from engine import ai_batch as ab
from engine import ai_jobs as aj
from tests.factories import add_contact, make_lead
from tests.test_reply_negotiator import listed, operator  # noqa: F401 - pytest fixture

DAY = date(2026, 11, 16)


@pytest.fixture(autouse=True)
def _burner(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setitem(settings(), "ai_batch", {**settings()["ai_batch"], "until": "2099-12-31"})


def answer_for(job: str, text: str) -> dict:
    if job == "A":
        return {"rehab_scope": "heavy_gut", "rehab_psf_factor": 1.6, "red_flags": ["buried_oil_tank"],
                "motivation_signals": ["estate_probate"], "ai_motivation_score": 80, "verified_units": 2,
                "verified_sqft": 2400, "verified_monthly_rent": 1850, "market_rent_estimate": 4200,
                "can_deliver_vacant": "yes", "summary": "Estate two-family sold as-is, needs a full gut."}
    if job == "B":
        return {"comp_checks": [{"id": 1, "keep": True, "reason": "ok"}], "ai_verified_arv": 0,
                "ai_comp_confidence": 70, "note": "fine"}
    if job == "C":
        street = text.split("Street: ")[1].split("  ")[0]
        return {"opener": f"I saw {street} is an estate sale with both units leased. Is it still available, or is it "
                          "already in attorney review?", "detail_used": "estate"}
    return {"preferred_towns": ["Newark"], "product": "two_to_four_family", "price_band_low": 300000,
            "price_band_high": 450000, "rehab_level": "heavy",
            "opener": "I noticed you carry several two-family fixer listings in Newark. Would you like a first look at "
                      "as-is houses in Essex County that fit that?"}


class FakeBatches:
    """The Message Batches surface the burner uses: create / retrieve / results, with a fixed usage per answer."""

    def __init__(self, usage=None, status="ended"):
        self.batches: dict[str, list[dict]] = {}
        self.usage = usage or {"input_tokens": 600, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 900,
                               "output_tokens": 200}
        self.status = status

    def create(self, requests):
        bid = f"msgbatch_{len(self.batches) + 1}"
        self.batches[bid] = list(requests)
        return SimpleNamespace(id=bid)

    def retrieve(self, bid):
        return SimpleNamespace(processing_status=self.status)

    def results(self, bid):
        for r in self.batches[bid]:
            job = r["custom_id"][0]
            text = r["params"]["messages"][0]["content"]
            msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(answer_for(job, text)))],
                                  usage=self.usage, stop_reason="end_turn", model="claude-opus-5-5")
            yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(type="succeeded", message=msg))


def client(**kw):
    return SimpleNamespace(messages=SimpleNamespace(batches=FakeBatches(**kw)))


TEXT = ("Estate sale. Two family, 2,400 sq ft, both units leased ($1,850 total a month). Sold as-is, needs a full gut. "
        "Bring all offers.")


def estate_listings(db, n):
    out = [make_lead(db, sheriff_days=None, upset=None, stale_listing=True, list_price=420000, listing_text=TEXT,
                     dwellings=2) for _ in range(n)]
    db.commit()
    return out


# -- the money -------------------------------------------------------------------------------------------------------
def test_spend_plus_reservations_never_pass_the_budget(db, monkeypatch):
    estate_listings(db, 30)
    monkeypatch.setitem(settings(), "ai_batch", {**settings()["ai_batch"], "budget_usd": 0.25, "max_in_flight": 9,
                                                 "jobs": {"A": {"budget_usd": 50, "max_tokens": 1500, "chunk": 400}}})
    ab.set_key(db, "sk-ant-test-0000")
    # the measured worst case of a job A request: ~2,000 input tokens all written to the cache, every output token used
    c = client(usage={"input_tokens": 500, "cache_creation_input_tokens": 1500, "output_tokens": 1500})
    for _ in range(12):
        out = ab.tick(db, client=c, today=DAY)
        led = ab.ledger(db)
        assert led["spent"] + led["reserved"] <= 0.25 + 1e-9, out
    led = ab.ledger(db)
    assert 0 < led["spent"] <= 0.25 and led["reserved"] == 0 and not led["batches"]
    assert led["jobs"]["A"]["done"] == led["jobs"]["A"]["submitted"] < 30          # it stopped at the ceiling


def test_no_key_no_calls_and_the_key_goes_after_the_last_day(db, monkeypatch):
    assert ab.enabled(db, DAY) == "no_key" and ab.tick(db, client=object(), today=DAY) == {"ai": "no_key"}
    with pytest.raises(ValueError):
        ab.set_key(db, "not-a-key")
    ab.set_key(db, "sk-ant-test-0000")
    assert ab.enabled(db, DAY) is None and ab.api_key(db) == "sk-ant-test-0000"
    monkeypatch.setitem(settings(), "ai_batch", {**settings()["ai_batch"], "until": "2026-11-19"})
    assert ab.enabled(db, date(2026, 11, 20)) == "past_until" and ab.api_key(db) is None
    out = ab.status(db)
    assert "sk-ant" not in json.dumps(out)


def test_the_key_arrives_in_a_sealed_note_and_is_never_echoed(db):
    from engine import cloud_desk as cd
    key = "k" * 32
    note = cd.seal_note([{"anthropic_key": "sk-ant-test-0001"}], cd.public_hex(key))
    assert "sk-ant" not in note
    out = cd.apply_note(note, key)
    assert out.get("note_done") == 1 and "sk-ant" not in json.dumps(out)
    db.expire_all()
    assert ab.api_key(db) == "sk-ant-test-0001"


# -- job A ------------------------------------------------------------------------------------------------------------
def test_listing_insights_keep_only_the_numbers_the_listing_states(db):
    [lead] = estate_listings(db, 1)
    lead.property.sqft = None
    db.commit()
    from engine.offer_math import listing_for
    lst = listing_for(db, lead)
    assert aj.a_apply(db, f"L{lst.id}", answer_for("A", "")) == "done"
    row = db.scalar(select(ListingAIInsight).where(ListingAIInsight.listing_id == lst.id))
    assert (row.verified_sqft, row.verified_monthly_rent, row.verified_units) == (2400, 1850, 2)
    assert row.rehab_scope == "heavy_gut" and row.red_flags_json == ["buried_oil_tank"]
    assert lead.property.sqft == 2400 and lead.property.sqft_source == "listing_ai"
    assert lead.property.current_valuation.assumptions_json["revalue"]                  # queued for the live re-value
    made_up = {**answer_for("A", ""), "verified_sqft": 3100, "verified_monthly_rent": 2900, "red_flags": ["nonsense"]}
    aj.a_apply(db, f"L{lst.id}", made_up)
    db.refresh(row)
    assert row.verified_sqft is None and row.verified_monthly_rent is None and row.red_flags_json == []


def test_an_ai_read_settles_an_unknown_condition_and_adds_its_points(db):
    lead = make_lead(db, sheriff_days=None, upset=None, stale_listing=True, list_price=420000,
                     listing_text="Lovely colonial on a quiet street close to the train.")
    db.commit()
    from engine import lead_scoring as ls
    assert ls.score(db, lead).facts["condition"] == "unknown"
    from engine.offer_math import listing_for
    lst = listing_for(db, lead)
    db.add(ListingAIInsight(listing_id=lst.id, property_id=lead.property_id, rehab_scope="turnkey",
                            ai_motivation_score=90, red_flags_json=["leased_solar"]))
    db.commit()
    s = ls.score(db, lead)
    assert s.facts["condition"] == "retail"
    assert s.parts["seller motivation 90/100 (AI read)"] == 8.0 and s.parts["leased solar (AI read)"] == -8.0
    from engine.offer_math import certainty_issues
    assert any("leased solar" in i for i in certainty_issues(lead, db))


# -- job B ------------------------------------------------------------------------------------------------------------
def test_a_comp_audit_only_lowers_the_value_and_holds_on_mismatched_comps(db):
    lead = make_lead(db, sheriff_days=None, upset=None, stale_listing=True, list_price=420000, listing_text=TEXT)
    db.commit()
    pid = lead.property_id
    higher = {"comp_checks": [{"id": i, "keep": True, "reason": "ok"} for i in (1, 2, 3, 4)],
              "ai_verified_arv": 650000, "ai_comp_confidence": 90, "note": ""}
    assert aj.b_apply(db, f"P{pid}", higher) == "done"
    v = lead.property.current_valuation
    assert v.arv_estimate == 500000 and "ai_arv_cap" not in v.assumptions_json             # never raised
    db.delete(db.scalar(select(CompAIAudit).where(CompAIAudit.property_id == pid)))
    lower = {"comp_checks": [{"id": 1, "keep": False, "reason": "different_unit_count"},
                             {"id": 2, "keep": False, "reason": "different_town_or_market"},
                             {"id": 3, "keep": True, "reason": "ok"}, {"id": 4, "keep": True, "reason": "ok"}],
             "ai_verified_arv": 450000, "ai_comp_confidence": 40, "note": "two comps across the town line"}
    aj.b_apply(db, f"P{pid}", lower)
    db.expire_all()
    v = db.get(Lead, lead.id).property.current_valuation
    a = v.assumptions_json
    assert a.get("comps_need_refresh") == 2 and a["ai_comp_audit"]["confidence"] == 40
    assert "ai_arv_cap" not in a                                    # 40 < the 60 needed to cap: it holds instead
    from engine.offer_math import certainty_issues
    issues = certainty_issues(db.get(Lead, lead.id), db)
    assert any("audit of the comparable sales" in i for i in issues) and any(i.startswith("HOLD") for i in issues)


def test_a_confident_lower_value_caps_the_next_reprice(db):
    lead = make_lead(db, sheriff_days=None, upset=None, stale_listing=True, list_price=420000, listing_text=TEXT)
    db.commit()
    distressed = {"comp_checks": [{"id": 1, "keep": False, "reason": "renovated_vs_distressed_mismatch"},
                                  {"id": 2, "keep": False, "reason": "renovated_vs_distressed_mismatch"},
                                  {"id": 3, "keep": True, "reason": "ok"}, {"id": 4, "keep": True, "reason": "ok"}],
                  "ai_verified_arv": 440000, "ai_comp_confidence": 75, "note": ""}
    aj.b_apply(db, f"P{lead.property_id}", distressed)
    db.expire_all()
    v = db.get(Lead, lead.id).property.current_valuation
    assert v.arv_estimate <= 440000 and v.assumptions_json["ai_arv_capped_from"] == 500000
    assert not v.assumptions_json.get("comps_need_refresh")       # distressed comps only pull the value down


# -- job C ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, state, ok", [
    ("I saw 12 Test St. is an estate sale. Is it still available, or is it already in attorney review?", "NJ", True),
    ("I saw 12 Test St is priced at $420,000. Is it still available?", "NJ", False),          # a price
    ("Is 12 Test St still available? It looks like a great opportunity!", "NJ", False),        # stock phrase
    ("I saw 13 Test St is an estate sale. Is it still available?", "NJ", False),               # wrong house number
    ("I saw 12 Test St is an estate sale. Is it still available, or already in attorney review?", "PA", False),
    ("I have class until 3 but saw 12 Test St. Is it still available?", "NJ", False),          # personal schedule
    ("I saw 12 Test St is an estate sale. Is it still available, or under contract already? Also, are the tenants "
     "staying? And is the roof new?", "NJ", False),                                             # more than 2 sentences
])
def test_opener_copy_rules(text, state, ok):
    assert (aj.valid_opener(text, state, "12 TEST ST") is not None) is ok


def test_build_opener_uses_a_valid_stored_opener_and_falls_back_otherwise(db, operator):
    from engine import agent_outreach as ao
    lead = listed(db, listing_text=TEXT)
    st = lead.property.street_address.title()
    lead.prewritten_opener = f"I saw {st} is an estate sale with both units leased. Is it still available, or is it " \
                             "already in attorney review?"
    db.commit()
    assert "estate sale with both units leased" in ao.build_opener(lead).email_body
    lead.prewritten_opener = f"I saw {st} at $420,000. Is it still available?"
    assert "$420,000" not in ao.build_opener(lead).email_body


def test_the_burner_runs_all_four_jobs_end_to_end(db, operator, monkeypatch):
    leads = estate_listings(db, 3)
    for ld in leads:
        add_contact(db, ld, contact_type="LISTING_AGENT", name="Pat Agent", phone="9735550100",
                    email="pat@broker.test", company="Garden Realty")
    db.commit()
    monkeypatch.setattr(ab, "ranked_leads", lambda s, today=None: [ld.id for ld in leads])
    ab.set_key(db, "sk-ant-test-0000")
    db.commit()
    c = client()
    out = ab.burn(minutes=1, poll_seconds=0, client_factory=lambda s: c, sleep=lambda s: None)
    db.expire_all()
    assert out["ai_submitted_total"] >= 6 and not out.get("ai_in_flight")
    assert db.scalar(select(ListingAIInsight.id).limit(1)) is not None
    assert all(db.get(Lead, ld.id).prewritten_opener for ld in leads)
    led = ab.ledger(db)
    assert 0 < led["spent"] < 1 and led["reserved"] == 0
    assert led["jobs"]["C"]["done"] == 3 and led["jobs"]["A"]["done"] == 3
    # the run log line: counts and dollars per job, nothing else (it is public)
    jobs = out["ai_jobs"]
    assert set(jobs) == {"A", "B", "C", "D"} and jobs["C"]["done"] == 3 and jobs["C"]["left"] == 0
    assert set(jobs["A"]) == {"spent", "share", "done", "rejected", "errors", "left"}


# -- job D ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, ok", [
    ("I noticed you carry several two-family fixer listings in Newark. Would you like a first look at as-is houses "
     "in Essex County?", True),
    ("I noticed your listing at 12 Test St in Newark. Would you like a first look?", False),   # a street
    ("You bought three houses around $400,000 in Newark. Want a first look?", False),         # a price
    ("I have a deal under contract in Newark. Want a first look?", False),                    # a claim we can't make
])
def test_partner_opener_copy_rules(text, ok):
    assert (aj.valid_partner_opener(text) is not None) is ok


def test_an_automatic_partner_note_starts_with_the_recipients_own_activity(db):
    from engine import partner_blast as pb
    db.add(PartnerAIProfile(email="pat@broker.test", kind="agent", county="Essex",
                            opener="I noticed you carry several two-family fixer listings in Newark. Would you like a "
                                   "first look at as-is houses in Essex County that fit that?"))
    db.commit()
    line = pb.ai_line(db, "pat@broker.test")
    assert line == "I noticed you carry several two-family fixer listings in Newark."
    c = pb.Candidate("pat@broker.test", "investor_agent", "agent", name="Pat Agent")
    body = pb.body_for(c, {"agent_body": "I have an as-is 2-family in Essex County."}, "Jordan", line)
    assert body.startswith("Hi Pat,\n\nI noticed you carry several two-family fixer listings in Newark. I have an as-is")
    assert pb.ai_line(db, "nobody@broker.test") == ""


def test_the_night_value_task_skips_a_rotation_harvested_hours_ago(db):
    from agents.scrapers.stale_listing_distress_agent import ROTATION_KEY
    from db.models import SwarmState, utcnow
    from engine import cloud_desk
    from datetime import timedelta
    assert cloud_desk.rotation_fresh() is False
    db.add(SwarmState(key=ROTATION_KEY, value_json={"next": 0, "at": (utcnow() - timedelta(hours=1)).isoformat()}))
    db.commit()
    assert cloud_desk.rotation_fresh(hours=6) is True
    assert cloud_desk.rotation_fresh(hours=0.5) is False


def test_the_ranking_is_made_again_after_many_new_valuations(db, monkeypatch):
    today = date(2026, 11, 15)
    ab._put(db, ab.RANK_KEY, {"day": today.isoformat(), "ids": [999], "valued": 0})
    db.commit()
    assert ab.ranked_leads(db, today) == [999]                       # same day, few new valuations: the kept list
    monkeypatch.setattr(ab, "RANK_REFRESH_VALUED", 0)                # a night run priced enough houses
    assert 999 not in ab.ranked_leads(db, today)
    assert "valued" in ab._get(db, ab.RANK_KEY)


class BadOpeners(FakeBatches):
    """Every opener answer breaks the copy rules (a price in it)."""

    def results(self, bid):
        for r in self.batches[bid]:
            msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(
                {"opener": "It is listed at $420,000. Is it still available?", "detail_used": "price"}))],
                usage=self.usage, stop_reason="end_turn", model="claude-opus-5-5")
            yield SimpleNamespace(custom_id=r["custom_id"], result=SimpleNamespace(type="succeeded", message=msg))


def test_an_item_whose_answer_fails_twice_is_not_sent_again(db, monkeypatch):
    leads = estate_listings(db, 2)
    for ld in leads:
        add_contact(db, ld, contact_type="LISTING_AGENT", name="Pat Agent", email="pat@broker.test")
    db.commit()
    jobs = {k: {**v, "enabled": k == "C"} for k, v in settings()["ai_batch"]["jobs"].items()}
    monkeypatch.setitem(settings(), "ai_batch", {**settings()["ai_batch"], "jobs": jobs})
    monkeypatch.setattr(ab, "ranked_leads", lambda s, today=None: [ld.id for ld in leads])
    ab.set_key(db, "sk-ant-test-0000")
    c = SimpleNamespace(messages=SimpleNamespace(batches=BadOpeners()))
    sent = [ab.tick(db, client=c)["ai_submitted"] for _ in range(4)]
    assert sent == [2, 2, 0, 0]                                       # one retry, then never again
    assert not any(db.get(Lead, ld.id).prewritten_opener for ld in leads)
    assert ab.job_summary(db)["C"]["left"] == 0


def test_the_comp_audit_and_openers_walk_every_valued_lead_after_the_ranked_ones(db, monkeypatch):
    leads = estate_listings(db, 3)
    from db.models import Valuation
    valued = [ld for ld in leads if db.scalar(select(Valuation.id).where(
        Valuation.property_id == ld.property_id, Valuation.is_current.is_(True)))]
    monkeypatch.setattr(ab, "ranked_leads", lambda s, today=None: [leads[-1].id])
    ids = ab.valued_leads(db)
    assert ids[0] == leads[-1].id and len(ids) == len(set(ids))
    assert {ld.id for ld in valued} <= set(ids)
    monkeypatch.setitem(settings(), "ai_batch", {**settings()["ai_batch"], "jobs": {
        **settings()["ai_batch"]["jobs"], "B": {**settings()["ai_batch"]["jobs"]["B"], "scope": "ranked"}}})
    assert ab.lead_scope(db, "B") == [leads[-1].id]
    assert ab.lead_scope(db, "C") == ids


def test_an_old_opener_with_a_title_cased_ordinal_is_fixed_at_send_time(db, operator):
    from engine import agent_outreach as ao
    from tests.factories import make_lead
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=420000, listing_text=TEXT)
    lead.property.street_address = "301 W 22ND ST"
    lead.prewritten_opener = "I saw 301 W 22Nd St has a pool that needs work. Is it still available, or is it " \
                             "already in attorney review?"
    db.commit()
    body = ao.prewritten_body(lead)
    assert body and "22nd" in body and "22Nd" not in body


def test_a_brokerage_client_services_inbox_is_not_a_person():
    from engine.deal_desk import OFFICE_MAILBOX
    assert OFFICE_MAILBOX.match("clientservices@foxroach.example") and OFFICE_MAILBOX.match("customerservice@b.example")
    assert not OFFICE_MAILBOX.match("pat.client@b.example")
