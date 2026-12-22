"""engine/free_lead_sourcing.py: the Dec 2026 sprint's queue refill, Touch-1 copy, contact discovery, Apify guard and mailbox pacing.

Everything is offline: no Gmail, no DNS, no HTTP (the module's one request seam `_http` and the provider fetches are replaced), every
file lives under tmp_path, and every street, name, phone and address below is invented.
"""
from __future__ import annotations

import fcntl
import importlib
import json
import math
import os
import re
import stat
import sys
import time
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from core.config import settings

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=ET)          # a Wednesday, inside every state's morning start
EVENING = datetime(2026, 12, 2, 20, 0, tzinfo=ET)
POSTAL = "100 Test St, Testville, OH 45999"
TODAY = NOON.date()
LAT0, LON0 = 39.1000, -84.5000                           # an invented map point; every sold comp below sits due north of it
MI_PER_DEG = 3958.7613 * math.pi / 180                   # miles per degree of latitude on core.geo's sphere
# config/pilot_policy.yaml queue: knobs (2026-12-04) at their shipped values: what normalize_policy reads when a policy states none
SHIPPED_QUEUE_KNOBS = {"capacity_multiple": 2.0, "target_depth_max": 1000, "overnight_max_new_per_refill": 100, "overnight_pull_multiple": 2.0}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    drops = tmp_path / "drops"
    drops.mkdir()
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(drops))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "nastate"))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("LEAD_SOURCING_DB", str(tmp_path / "state" / "ledger.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    # 2026-12-03: the refill also reads the buyer registry, the repeat-buyer cache, the enrichment ledger and the sender's log folder
    for name, sub in (("CEO_STATE_DIR", "ceo"), ("BUYER_SOURCING_STATE_DIR", "bs_state"), ("BUYER_SOURCING_DATA_DIR", "bs_data"),
                      ("NATIONAL_AUTOPILOT_LOGS", "logs"), ("PUBLIC_DATA_STATE_DIR", "pd_state"), ("RESEARCH_USAGE_DB", "research_usage.db"),
                      ("PUBLIC_DATA_CACHE_DB", "pd_state/cache.db")):
        monkeypatch.setenv(name, str(tmp_path / sub))
    for key in list(os.environ):
        if key.startswith("POOL_SMTP_"):
            monkeypatch.delenv(key)
    for key in ("HUNTER_API_KEY", "SERPER_API_KEY", "APIFY_API_TOKEN", "MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY",
                "TAVILY_API_KEY", "JINA_API_KEY", "FIRECRAWL_API_KEY", "MILLIONVERIFIER_API_KEY", "RENTCAST_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    for n in (1, 2, 3, 4):
        monkeypatch.setenv(f"POOL_SMTP_{n}_USER", f"pool{n}box@example.com")
        monkeypatch.setenv(f"POOL_SMTP_{n}_PASS", "abcdabcdabcdabcd")
    sys.modules.pop("scripts.national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        na = importlib.reload(importlib.import_module("national_autopilot"))
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    from engine import mi_deal_counter
    monkeypatch.setattr(mi_deal_counter, "COUNTER_PATH", tmp_path / "mi_principal_deals.json")
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex())
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (_ for _ in ()).throw(OSError("no IMAP in tests")))
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    monkeypatch.setattr(na, "disk_ok", lambda path=None: True)
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "",
                                                 "mailing_address": POSTAL})
    from engine import free_lead_sourcing as fls
    fls.reset_run_state()
    fls.reset_buyer_density()
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy({}))         # independent of config/pilot_policy.yaml
    monkeypatch.setattr(fls, "_http", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP in tests")))
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))     # no robots.txt request from a test
    # engine/rentcast_supply.py (another module) tops up thin markets: here a stand-in that records the asks and finds nothing
    import engine
    rentcast = SimpleNamespace(calls=[], last_report=lambda: {})
    rentcast.pull_market = lambda market, **kw: rentcast.calls.append((market.get("key"), kw)) or []
    monkeypatch.setitem(sys.modules, "engine.rentcast_supply", rentcast)
    monkeypatch.setattr(engine, "rentcast_supply", rentcast, raising=False)
    # 2026-12-04: every refill cycle starts with engine.priority_directives.run_cycle and engine.research_inbox.process_inbox (other
    # modules, being built elsewhere: they may buy lookups). Here stand-ins that record the call and do nothing; the orchestrator's status
    # file lives in tmp_path (absent = the orchestrator is not running).
    cycle: list = []
    directives = SimpleNamespace(run_cycle=lambda now, **kw: cycle.append(("blitz", now, kw)) or {"directives": 0})
    inbox = SimpleNamespace(process_inbox=lambda now, **kw: cycle.append(("inbox", now, kw)) or {"files": 0})
    for name, fake in (("priority_directives", directives), ("research_inbox", inbox)):
        monkeypatch.setitem(sys.modules, f"engine.{name}", fake)
        monkeypatch.setattr(engine, name, fake, raising=False)
    monkeypatch.setenv("ORCHESTRATOR_STATUS_PATH", str(tmp_path / "orchestrator_status.json"))
    unstubbed: list = []
    real_fetch_sold = fls._fetch_sold

    def no_sold_pull(*a, **k):                                                  # the comps code swallows a failed pull, so record it too
        unstubbed.append(a)
        raise AssertionError("a sold pull the test did not stub")
    monkeypatch.setattr(fls, "_fetch_sold", no_sold_pull)
    yield SimpleNamespace(fls=fls, na=na, tmp=tmp_path, drops=drops, state=tmp_path / "state", real_fetch_sold=real_fetch_sold,
                          cycle=cycle, directives=directives, inbox=inbox)
    fls.reset_run_state()
    fls.reset_buyer_density()
    assert not unstubbed, "a test reached the sold-comps provider without stubbing it"


def _sg():
    from engine import send_state_gate as sg
    return sg


def _hc():
    from engine import human_copy as hc
    return hc


def _legal(env) -> str:
    return env.na.state_rules().required["IN"].legal_name


class Resp:
    def __init__(self, status: int = 200, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


def _calls(env, monkeypatch, handler):
    """Replace the module's request seam; every call is recorded (method, url, kwargs)."""
    calls = []

    def fake(method, url, **kw):
        calls.append((method, url, kw))
        return handler(method, url, kw)
    monkeypatch.setattr(env.fls, "_http", fake)
    return calls


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# =============================================================================================================================
# Touch-1 copy
# =============================================================================================================================
@pytest.mark.parametrize("state,zip_", [("OH", "43205"), ("IN", "46201"), ("TX", "75001"), ("MI", "48201"), ("TN", "37201"), ("AL", "35204"),
                                        ("WI", "53204")])
def test_the_listing_opener_passes_the_copy_rules_the_linter_and_the_state_gate(env, state, zip_):
    na, sg, hc = env.na, _sg(), _hc()
    body = env.fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Testville", "state": state, "zip": zip_})
    final = na.clean_footer(body)
    assert na.copy_problems(final) == []
    assert hc.lint(body) == []
    assert sg.blocked_reason(state, sg.LISTING_INQUIRY, final, na.state_rules(), zip=zip_, city="Testville") is None
    assert na.state_block({"state": state, "zip": zip_, "city": "Testville", "body": body}) is None
    low = body.lower()
    assert "$" not in body and "earnest" not in low and "deposit" not in low and "assign" not in low and "offer of" not in low
    numbered = [ln for ln in body.splitlines() if re.match(r"^\s*\(?\d+[.)]", ln)]
    assert len(numbered) == 3 and all(ln.startswith("(") for ln in numbered)
    above, below = hc.split_signature(body)
    assert below.startswith("Thanks,") and hc.word_count(above) < 110
    assert body.splitlines()[0 if state != "IN" else 3] == "Hi Test,"
    assert POSTAL in body and "rather I not email you again" in body


def test_indiana_opens_with_the_exact_statutory_sentence_and_the_legal_name(env):
    body = env.fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Indianapolis", "state": "IN", "zip": "46201"})
    sentence = env.na.state_rules().required["IN"].sentence
    assert body.startswith(sentence + "\n")
    assert _legal(env) in body[len(sentence):len(sentence) + 400]
    assert body.count(sentence) == 1
    lines = body.splitlines()
    assert lines[2] == "" and lines[3] == "Hi Test,"


def test_ohio_precontract_note_is_reserved_for_the_contract(env):
    fls = env.fls
    body = fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert fls.OHIO_NOTE not in body and "R.C. 5301.95" not in body
    other = fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Nashville", "state": "TN", "zip": "37201"})
    assert "R.C. 5301.95" not in other


def test_a_team_or_office_name_is_greeted_hi_there(env):
    fls = env.fls
    for name in ("The Example Group", "Example Realty Team", "Front Office", "", None, "J."):
        assert fls.greeting_name(name) == "there", name
    assert fls.greeting_name("TEST AGENT") == "Test"
    body = fls.touch1_listing_body({"agent_name": "The Example Group", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert body.startswith("Hi there,")


def test_a_lot_gets_lot_questions_and_still_passes(env):
    na = env.na
    body = env.fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205",
                                        "property_class": "land"})
    assert "furnace" not in body and "survey" in body
    assert na.copy_problems(na.clean_footer(body)) == [] and _hc().lint(body) == []


def test_the_sign_off_never_copies_another_states_disclosure_lines(env):
    """The sniper's sign_off copies the first queue item's tail; an Indiana item's tail carries the statutory lines, which never reach Ohio."""
    na, fls = env.na, env.fls
    sentence = na.state_rules().required["IN"].sentence
    indiana_tail = (f"Hi Sam,\n\nIs it still available?\n\nThanks,\nTest\n\n{sentence}\nSolicitor: {_legal(env)}. Expected purchaser of any house offered "
                    f"to me: {_legal(env)}.\nTest Operator, {POSTAL}\nIf you'd rather I not email you again, just let me know.")
    na.atomic_write_json(na.QUEUE_PATH, {"items": [{"id": "W9-1", "to": "x@agentnine.example.com", "street": "900 Fir Ln", "body": indiana_tail}]})
    body = fls.touch1_listing_body({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert sentence not in body and "Solicitor:" not in body
    assert body.rstrip().endswith("just let me know.") and POSTAL in body


def test_the_partner_note_passes_the_partner_rules_and_the_gate_and_omits_the_band_in_michigan(env):
    na, sg, fls = env.na, _sg(), env.fls
    for state in ("OH", "IN", "MI", "TN", "AL"):
        body = fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Testville", "state": state})
        final = na.clean_footer(body)
        assert na.partner_copy_problems(final, "") == [], state
        assert _hc().lint(body) == [], state
        assert sg.blocked_reason(state, sg.BUYER_MARKETING, final, na.state_rules()) is None, state
        assert "assign" not in body.lower() and "123 Example" not in body
        assert ("$60K-$230K" in body) is (state in ("OH", "IN", "TN")), state      # AL and MI: no property marketing, so no band
    for state in ("TX", "WI"):                                                  # listing inquiries only: buyer notes never go there
        body = fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Testville", "state": state})
        assert sg.blocked_reason(state, sg.BUYER_MARKETING, na.clean_footer(body), na.state_rules()) is not None, state
    assert "$60K-$230K" in fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Columbus", "state": "OH"})
    mi = fls.touch1_partner_body({"company": "Test Holdings LLC", "market": "Detroit", "state": "MI"})
    assert "$" not in mi and mi.startswith("Hi there,")
    ind = fls.touch1_partner_body({"contact_name": "Test Buyer", "market": "Indianapolis", "state": "IN"})
    assert ind.startswith(na.state_rules().required["IN"].sentence)


def test_the_buyer_text_leads_with_indiana_lines_and_carries_the_stop_line(env):
    fls = env.fls
    ind = fls.sms_buyer_text({"contact_name": "Test Buyer", "market": "Indianapolis", "state": "IN"})
    assert ind.startswith(env.na.state_rules().required["IN"].sentence)
    assert "Hi Test, I'm sourcing as-is houses in Indianapolis ($60K-$230K)." in ind
    assert "STOP" not in ind and _legal(env) in ind
    oh = fls.sms_buyer_text({"company": "Test Holdings LLC", "market": "Columbus", "state": "OH"})
    assert oh.startswith("Hi there,") and "$60K-$230K" in oh
    assert "$" not in fls.sms_buyer_text({"contact_name": "Test Buyer", "market": "Detroit", "state": "MI"})
    listing = fls.sms_listing_text({"agent_name": "Test Agent", "street": "123 Example St", "city": "Columbus", "state": "OH", "zip": "43205"})
    assert "123 Example St in Columbus" in listing and "Reply STOP" not in listing


# =============================================================================================================================
# queue items and the sender's own gate
# =============================================================================================================================
def _cand(**over):
    c = {"street": "123 Example St", "city": "Cincinnati", "state": "OH", "zip": "45205", "county_fips": "39061", "county": "Hamilton",
         "ask": 100_000, "dom": 60, "price_cut": False, "beds": 3, "baths": 1, "sqft": 1200, "year_built": 1950, "units": 1,
         "property_type": "single_family", "agent_name": "Test Agent", "agent_email": "Agent@Example-Realty.com", "agent_phone": "(513) 555-0101",
         "office": {"name": "Example Realty", "email": "office@example-realty.com"}, "broker": {"name": "Example Realty"},
         "raw": {"details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": ["basement"], "flags": {"is_pending": None},
                 "description": {"text": "Sold as-is, needs TLC."}},
         "listing_id": "L1", "url": "https://example.com/l1", "estimated_value": 160_000, "description": "Sold as-is, needs TLC.",
         "distress": ["as-is"], "market": "cincinnati", "market_label": "Cincinnati", "lat": LAT0, "lon": LON0}
    c.update(over)
    return c


def test_a_deal_item_follows_the_sender_schema_and_passes_refusal(env):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    item = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="test", id_prefix="FLS", now=NOON,
                               public_data={"parcel": {"owner_kind": "individual"}}, underwriting={"viable": True, "buyer_max": 90_000})
    assert item["id"] == "FLS-20261202-OH-45205-123-example-st"
    assert item["to"] == "agent@example-realty.com" and item["street"] == item["subject"] == "123 Example St"
    assert item["kind"] == "cold_opener" and item["timezone"] == "America/New_York" and item["email_verdict"] == "SAFE_TO_EMAIL"
    assert isinstance(item["ask"], int) and item["county_fips"] == "39061" and item["market"] == "Cincinnati"
    assert set(item["audit"]) == {"office", "broker", "raw"} and "brokerage_check" not in item["audit"] and "reo_check" not in item["audit"]
    assert item["street_key"] == "123 example st" and "public_data" in item and "underwriting" in item
    st = na.load_state()
    ctx = na.Context.build(st, na.SentIndex(), check_dns=False)
    assert na.refusal({**item, "held": False}, ctx, NOON) is None


def test_a_deal_item_carries_the_rankers_inputs_and_its_close_score_as_its_boost(env):
    """2026-12-03: boost = close_score = engine.close_probability.score(item) over the given buyer density and the raw pilot policy; the
    item keeps what the ranker reads (days, the cut, units, living area, type, distress words, market and tier), so a later rerank of the
    queued item scores it the same."""
    na, fls = env.na, env.fls
    from engine import close_probability as cp
    from engine import quant_pricing as qp
    c = {**_cand(dom=75, price_cut=True, original_list_price=125_000, description="Estate sale, sold as-is, needs TLC."), "email_verdict": fls.SAFE}
    uw = {"viable": True, "buyer_max": 90_000, "reach": 0.82, "arv": 180_000, "rehab": 40_000}
    item = fls.build_deal_item(c, source=fls.SOURCE, id_prefix="FLS", now=NOON, underwriting=uw, buyer_density={"45205": 24})
    assert (item["dom"], item["price_cut"], item["original_list_price"], item["units"], item["sqft"]) == (75, True, 125_000, 1, 1200)
    assert item["property_type"] == "single_family" and item["distress"] == ["as-is"] and (item["market_key"], item["market_tier"]) == ("cincinnati", 1)
    want = cp.score(item, buyer_density={"45205": 24}, policy=qp.pilot_policy(), now=NOON)
    assert item["close_score"] == item["boost"] == want["score"] and item["close_reasons"] == want["reasons"]
    assert want["parts"]["buyers"] == 10 and want["parts"]["exit"] == 12 and want["parts"]["contact"] == 6
    empty = fls.build_deal_item({**c, "street": "9 Other St", "agent_email": "other@example-realty.com"}, source=fls.SOURCE, id_prefix="FLS",
                                now=NOON, underwriting=uw, buyer_density={})
    fls.append_items([empty], queue="deals")
    res = cp.rerank_queue(NOON, dry=True)                                       # the same empty registry and partner queue: nothing changes
    assert (res["scored"], res["changed"], res["unchanged"]) == (1, 0, 1)
    assert na.refusal({**item, "held": False}, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON) is None


def test_the_opener_boost_stays_when_the_ranker_fails_and_the_default_density_is_computed_once(env, monkeypatch):
    fls = env.fls
    from engine import buyer_sourcing as bs
    from engine import close_probability as cp
    asked = []
    monkeypatch.setattr(bs, "discover_repeat_buyers", lambda *a, **kw: asked.append(kw) or [
        {"entity": "Test Holdings LLC", "market": "cincinnati", "state": "OH", "zips": ["45205"], "purchases": 4}])
    one = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source=fls.SOURCE, id_prefix="FLS", now=NOON)
    two = fls.build_deal_item({**_cand(street="9 Other St"), "email_verdict": fls.SAFE}, source=fls.SOURCE, id_prefix="FLS", now=NOON)
    assert asked == [{"dry": True}] and one["close_score"] == two["close_score"]                  # once per process, cache only
    assert any("1 verified cash buyer" in r for r in one["close_reasons"])
    fls.reset_buyer_density()
    fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source=fls.SOURCE, id_prefix="FLS", now=NOON)
    assert len(asked) == 2
    monkeypatch.setattr(cp, "score", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("ranker broken")))
    c = _cand(price_cut=True, dom=95)
    item = fls.build_deal_item({**c, "email_verdict": fls.SAFE}, source=fls.SOURCE, id_prefix="FLS", now=NOON, buyer_density={})
    assert item["boost"] == fls.opener_boost(c) == 55 and "close_score" not in item and "close_reasons" not in item


def test_the_refill_takes_the_likeliest_close_first_not_the_first_cut(env, monkeypatch):
    """Inside a market the pulled candidates are pre-scored: with room for one, the estate listing 120 days on the market at an ideal ask is
    taken before a fresh price cut near the top of the band (the old order: a cut first)."""
    na, fls = env.na, env.fls
    def raw(text):
        return {"details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": [], "flags": {}, "description": {"text": text}}
    cut = _cand(street="10 Cut St", agent_email="cut@example-realty.com", price_cut=True, dom=50, ask=225_000, description="Price reduced.",
                raw=raw("Price reduced."), distress=[], listing_id="LC")
    estate = _cand(street="11 Estate St", agent_email="estate@example-realty.com", dom=120, ask=90_000, distress=["estate sale", "as-is"],
                   description="Estate sale, sold as-is, cash only.", raw=raw("Estate sale, sold as-is, cash only."), listing_id="LE")
    assert sorted([estate, cut], key=fls._rank_key)[0]["street"] == "10 Cut St"
    _mock_sources(env, monkeypatch, [cut, estate])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    ranked = fls.rank_candidates([cut, estate], density={})
    assert [c["street"] for c in ranked] == ["11 Estate St", "10 Cut St"]
    counts = fls.refill(NOON, max_new=1, live=False)
    assert counts["appended"] == 1 and [i["street"] for i in na.load_queue()] == ["11 Estate St"]
    from engine import close_probability as cp
    monkeypatch.setattr(cp, "score", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("ranker broken")))
    assert [c["street"] for c in fls.rank_candidates([estate, cut], density={})] == ["11 Estate St", "10 Cut St"]   # the explicit distress cohort survives a ranker outage


def test_no_evidence_means_no_invented_verdict_and_the_gate_refuses(env):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    item = fls.build_deal_item(_cand(office=None, broker=None, raw=None), source="test", id_prefix="FLS", now=NOON)
    assert "audit" not in item and "email_verdict" not in item
    why = na.refusal({**item, "held": False}, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON)
    assert why is not None


def test_a_non_safe_verdict_rides_along_so_the_sender_holds_the_item(env):
    na, fls = env.na, env.fls
    item = fls.build_deal_item({**_cand(), "email_verdict": fls.CATCH_ALL}, source="t", id_prefix="FLS", now=NOON)
    assert item["email_verdict"] == fls.CATCH_ALL
    why = na.refusal({**item, "held": False}, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON)
    assert why is not None and why[0] == "hold" and "not verified safe" in why[1] and not fls.eligible_refusal(why)


def test_indiana_central_time_cities_wait_for_central_time(env):
    item = env.fls.build_deal_item(_cand(state="IN", city="Gary", zip="46402"), source="test", id_prefix="FLS", now=NOON)
    assert item["timezone"] == "America/Chicago"
    assert env.fls.build_deal_item(_cand(state="IN", city="Indianapolis", zip="46201"), source="t", id_prefix="FLS", now=NOON)["timezone"] == "America/New_York"


def test_a_partner_item_has_a_numeric_priority_and_passes_check_items(env):
    fls = env.fls
    item = fls.build_partner_item({"to": "Test@Example.com", "contact_name": "Test Buyer", "company": "Test Holdings LLC", "market": "Columbus",
                                   "state": "OH", "email_verdict": "SAFE_TO_EMAIL"}, source="test", now=NOON)
    assert item["id"] == "P-test-example-com" and item["to"] == "test@example.com" and item["subject"] == "Your buy box in Columbus?"
    assert item["kind"] == "cash_buyer" and item["track"] == "partner" and isinstance(item["priority"], (int, float))
    [(shaped, why)] = fls.check_items([item], track="partner", live=False)
    assert shaped["street_key"] == "partner-p-test-example-com" and fls.eligible_refusal(why)


def test_check_items_shapes_holds_and_skips_like_the_loader(env):
    na, fls = env.na, env.fls
    a = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    b = fls.build_deal_item({**_cand(street="456 Sample Ave", agent_email="two@example-realty.com"), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    na.atomic_write_json(na.QUEUE_PATH, {"items": [], "hold": [a["id"]], "skip": ["456 sample"]})
    res = dict((it["id"], why) for it, why in fls.check_items([a, b], track="deals", live=False))
    assert res[a["id"]][0] == "hold" and "held by the operator" in res[a["id"]][1]
    assert res[b["id"]] == ("permanent", "on the queue's skip list (the loader drops it)")
    assert fls.eligible_refusal(None) and fls.eligible_refusal(("hold", "OH recipients wait until 8:30 AM ET"))
    assert fls.eligible_refusal(("hold", "pre-send gate [mx_unavailable]: DNS lookup unavailable")) and not fls.eligible_refusal(("hold", "held by the operator"))
    assert not fls.eligible_refusal(("hold", "hand-only, the operator sends it: OH recipients wait until 8:30 AM ET"))   # only the sender's own wording
    assert not fls.eligible_refusal(("permanent", "pre-send gate [mx_unavailable]: DNS lookup unavailable"))


def test_append_items_dedupes_and_keeps_the_object_form(env):
    na, fls = env.na, env.fls
    old = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    na.atomic_write_json(na.QUEUE_PATH, {"generated_at": "x", "items": [old], "hold": ["H1"], "skip": [], "merges": [{"at": "y", "added": 1}]})
    same_id = {**old, "to": "other@example-realty.com", "street": "1 Other St"}
    same_to = {**old, "id": "FLS-2", "street": "2 Other St"}
    same_street = {**old, "id": "FLS-3", "to": "third@example-realty.com", "street": "123 EXAMPLE STREET"}
    fresh = fls.build_deal_item({**_cand(street="456 Sample Ave", agent_email="fresh@example-realty.com"), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    twin = {**fresh, "id": "FLS-4"}
    res = fls.append_items([same_id, same_to, same_street, fresh, twin], queue="deals")
    assert (res["added"], res["skipped_dupes"]) == (1, 4) and res["added_ids"] == [fresh["id"]]
    doc = json.loads(na.QUEUE_PATH.read_text())
    assert isinstance(doc, dict) and doc["generated_at"] == "x" and doc["merges"] == [{"at": "y", "added": 1}] and doc["hold"] == ["H1"]
    assert [i["id"] for i in doc["items"]] == [old["id"], fresh["id"]] and "held" not in doc["items"][1]
    held = fls.build_deal_item({**_cand(street="789 Test Rd", agent_email="held@example-realty.com"), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    assert fls.append_items([held], queue="deals", hold=True)["added"] == 1
    assert json.loads(na.QUEUE_PATH.read_text())["hold"] == ["H1", held["id"]]
    assert {i["id"]: i["held"] for i in na.load_queue()}[held["id"]] is True


def test_a_bare_list_deal_queue_is_never_written(env):
    na, fls = env.na, env.fls
    na.atomic_write_json(na.QUEUE_PATH, [{"id": "X"}])
    before = na.QUEUE_PATH.read_text()
    item = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    with pytest.raises(fls.QueueShapeError):
        fls.append_items([item], queue="deals")
    assert na.QUEUE_PATH.read_text() == before
    with pytest.raises(ValueError):
        fls.append_items([{"id": "Z", "to": "z@example.com"}], queue="deals")           # a deal needs street / subject / body / state


def test_partner_append_turns_a_bare_list_into_the_object_form_and_dedupes_company(env):
    na, fls = env.na, env.fls
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, [{"id": "P-1", "to": "a@test-holdings.example.com", "company": "Test Holdings LLC"}])
    one = fls.build_partner_item({"to": "b@test-holdings.example.com", "company": "Test Holdings, LLC", "market": "Columbus", "state": "OH"}, source="t", now=NOON)
    two = fls.build_partner_item({"to": "c@sample-capital.example.com", "company": "Sample Capital", "market": "Columbus", "state": "OH"}, source="t", now=NOON)
    res = fls.append_items([one, two], queue="partners", hold=True)
    assert (res["added"], res["skipped_dupes"]) == (1, 1)
    doc = json.loads(na.PARTNER_QUEUE_PATH.read_text())
    assert isinstance(doc, dict) and [i["id"] for i in doc["items"]] == ["P-1", two["id"]] and doc["hold"] == [two["id"]]


@pytest.mark.parametrize("shape", [{"items": {"P-x": {"to": "x@example.com"}}, "hold": ["H"], "note": "keep"}, "a string, not a queue"])
def test_a_damaged_partner_queue_is_never_overwritten(env, shape):
    """na.partner_file() reads a non-list "items" as [], so the raw file is judged first: a wrong shape writes nothing, not even the
    checksummed backup, and the old items survive for the operator to repair."""
    na, fls = env.na, env.fls
    na.atomic_write_json(na.PARTNER_QUEUE_PATH, shape)
    files = {p.name: p.read_bytes() for p in na.PARTNER_QUEUE_PATH.parent.iterdir() if p.is_file() and p.name != ".queue.lock"}
    item = fls.build_partner_item({"to": "test@example.com", "company": "Test Holdings LLC", "market": "Columbus", "state": "OH"}, source="t", now=NOON)
    with pytest.raises(fls.QueueShapeError):
        fls.append_items([item], queue="partners")
    assert {p.name: p.read_bytes() for p in na.PARTNER_QUEUE_PATH.parent.iterdir() if p.is_file() and p.name != ".queue.lock"} == files


# =============================================================================================================================
# contacts
# =============================================================================================================================
def test_hunter_found_on_a_page_is_accepted_and_a_pattern_guess_never(env):
    fls = env.fls
    assert fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "found", "sources": [{"uri": "https://x.example.com/team"}], "score": 85})
    assert not fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "inferred", "sources": [{"uri": "u"}], "score": 99})
    assert not fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "found", "sources": [], "score": 99})
    assert not fls.hunter_acceptable({"email": "a@x.example.com", "provenance": "found", "sources": [{"uri": "u"}], "score": 60})
    assert not fls.hunter_acceptable({"value": "a@x.example.com", "provenance": "previously_found", "sources": [{"uri": "u"}], "confidence": 90})


def test_discover_rejects_inferred_and_uses_found(env, monkeypatch):
    """The direct path (engine.contact_enrichment unavailable: discover_email delegates to it otherwise, tested below)."""
    fls = env.fls
    monkeypatch.setattr(fls, "_ce", lambda: None)
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    checked = []
    monkeypatch.setattr(fls, "verify_email", lambda e: checked.append(e) or fls.SAFE)
    inferred = {"data": {"email": "test.agent@example-realty.com", "score": 95, "provenance": "inferred", "sources": []}}
    domain_guess = {"data": {"emails": [{"value": "tagent@example-realty.com", "first_name": "Test", "last_name": "Agent", "type": "personal",
                                         "provenance": "inferred", "confidence": 92, "sources": []}]}}
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, inferred if url.endswith("email-finder") else domain_guess))
    out = fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    assert out["email"] is None and checked == [] and len(calls) == 2
    assert all(kw["headers"]["X-API-KEY"] == "test-key" and "@" not in kw["headers"]["User-Agent"] for _m, _u, kw in calls)
    fls.reset_run_state()
    found = {"data": {"email": "tagent@sample-homes.com", "score": 88, "provenance": "found",
                      "sources": [{"domain": "sample-homes.com", "uri": "https://sample-homes.com/agents"}]}}
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, found))
    out = fls.discover_email("Test Agent", brokerage="Sample Homes", domain="sample-homes.com")
    assert out == {"email": "tagent@sample-homes.com", "verdict": fls.SAFE, "provenance": "found", "source": "hunter", "checked": 1}
    assert len(calls) == 1 and calls[0][2]["params"]["domain"] == "sample-homes.com"
    again = fls.discover_email("Test Agent", brokerage="Sample Homes", domain="sample-homes.com")          # cached 30 days: no second request
    assert again["email"] == "tagent@sample-homes.com" and len(calls) == 1 and fls.used("hunter") == 3     # 2 above + this one


def test_serper_snippets_yield_only_this_agents_address(env):
    data = {"organic": [
        {"title": "Test Agent - Example Realty", "snippet": "Reach Test Agent at tagent@example-realty.com or info@example-realty.com."},
        {"title": "Office", "snippet": "frontdesk@other-example.com handles all inquiries."},
        {"title": "Team page", "snippet": "listings@example-realty.com, agent@example.net. Phone 555-0101."},
        "not a dict"]}
    got = env.fls.extract_serper_emails(data, first="test", last="agent", domain="example-realty.com", brokerage="Example Realty")
    assert got == ["tagent@example-realty.com"]              # "agent@" is a surname alone and "listings@" a shared inbox: neither is hers
    assert env.fls.extract_serper_emails({"organic": []}, first="test", last="agent") == []
    no_domain = {"organic": [{"title": "x", "snippet": "listings@examplerealty.com and frontdesk@other-example.com and desk@kw.com"}]}
    assert env.fls.extract_serper_emails(no_domain, first="sam", last="tester", brokerage="Example Realty") == []
    assert env.fls.extract_serper_emails(no_domain, first="sam", last="tester", brokerage="Keller Williams Metro") == []


def test_serper_never_takes_a_colleagues_or_a_strangers_address_for_the_agents(env, monkeypatch):
    """Only the agent's FULL name in the local part, on free webmail or the listing office's own domain: never a domain-only match, a
    franchise-wide brand domain, a shared inbox, or a first name / surname alone (the opener would greet the agent in someone else's
    mailbox)."""
    fls = env.fls
    ex = fls.extract_serper_emails
    page = {"organic": [{"title": "Agents", "snippet": "sam.tester@gmail.com, stester@example-realty.com, tester.sam@kw.com, pat.tester@example-realty.com, "
                                                       "samtester2@yahoo.com, sam.tester.team@gmail.com, desk@example-realty.com, sam@example-realty.com"}]}
    assert ex(page, first="sam", last="tester", domain="example-realty.com") == ["sam.tester@gmail.com", "stester@example-realty.com", "samtester2@yahoo.com"]
    assert ex(page, first="sam", last="tester") == ["sam.tester@gmail.com", "samtester2@yahoo.com"]          # no office domain: webmail only
    assert ex({"organic": [{"snippet": "reach zack.sample@gmail.com"}]}, first="pat", last="sample") == []    # the surname alone
    assert ex({"organic": [{"snippet": "joanne.q@yahoo.com"}]}, first="ann", last="sample") == []              # a first name inside a longer one
    assert [fls.name_local_match(x, "Sam", "Tester") for x in ("sam.tester", "s.tester", "tester.sam", "sam_tester", "samtester", "stester")] == [True] * 6
    assert not any(fls.name_local_match(x, "Sam", "Tester") for x in ("sam", "tester", "pat.tester", "listings", "desk", "frontdesk", "team.sam.tester"))
    assert not fls.office_domain_match("kw.com", "") and not fls.office_domain_match("gmail.com", "gmail.com")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setattr(fls, "_ce", lambda: None)                                    # the direct path (contact_enrichment unavailable)
    checked = []
    monkeypatch.setattr(fls, "verify_email", lambda e: checked.append(e) or fls.SAFE)
    _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"organic": [{"title": "Office", "snippet": "Contact pat.other@kw.com or front desk desk@kw.com"}]}))
    out = fls.discover_email("Sam Tester", brokerage="Keller Williams Metro")
    assert out["email"] is None and checked == []                                     # nothing verified, nothing returned
    assert fls.route_contact(out["email"], out["verdict"], "(513) 555-0101") == "sms" and fls.route_contact(out["email"], out["verdict"], None) == "skip"


def test_discover_falls_back_to_one_serper_search(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_ce", lambda: None)                                    # the direct path (contact_enrichment unavailable)
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE if e == "tagent@example-realty.com" else fls.CATCH_ALL)
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"organic": [{"title": "Test Agent", "snippet": "tagent@example-realty.com"}]}))
    out = fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    assert out["email"] == "tagent@example-realty.com" and out["source"] == "serper" and out["provenance"] == "found"
    [(method, url, kw)] = calls
    assert method == "POST" and url == fls.SERPER_URL and json.loads(kw["data"]) == {"q": '"Test Agent" Example Realty email'}
    assert fls.discover_email("Test", brokerage="Example Realty")["email"] is None             # a first name alone: nothing is guessed


def test_budgets_stop_spending(env, monkeypatch):
    fls = env.fls
    assert fls.claim("serper", 2) and fls.claim("serper", 2) and not fls.claim("serper", 2) and fls.used("serper") == 2
    monkeypatch.setattr(fls, "_ce", lambda: None)                                    # the direct path (contact_enrichment unavailable)
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    monkeypatch.setattr(fls, "HUNTER_MONTHLY_CAP", 1)
    monkeypatch.setattr(fls, "SERPER_MONTHLY_CAP", 0)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"data": {"email": None}}))
    fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    fls.discover_email("Other Agent", brokerage="Example Realty", domain="example-realty.com")
    assert len(calls) == 1 and fls.used("hunter") == 1 and fls.used("serper") == 2       # the cap held: no domain search, no Serper call
    assert _mode(fls.ledger_path()) == 0o600
    assert fls.budget_status()["hunter"] == {"used": 1, "cap": 1}


def test_a_refusing_provider_is_not_asked_again_this_run(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_ce", lambda: None)                                    # the direct path (contact_enrichment unavailable)
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(429, {}))
    fls.discover_email("Test Agent", domain="example-realty.com")
    fls.discover_email("Other Agent", domain="example-realty.com")
    assert len(calls) == 1 and fls._STOPPED.get("hunter") == "http_429"


def test_a_hunter_source_on_a_denied_site_proves_nothing_and_a_denied_search_result_is_never_read(env, monkeypatch):
    """2026-12-03: Hunter's "found" needs at least one source page on a domain that is no people-search site, data broker, portal or
    social network; a Serper result on such a site is skipped whole (its snippet too). Both hold on the direct path's own copy of the
    deny list as well."""
    fls = env.fls
    base = {"email": "tagent@example-realty.com", "provenance": "found", "score": 90}
    for ce_on in (True, False):
        if not ce_on:
            monkeypatch.setattr(fls, "_ce", lambda: None)
        assert not fls.hunter_acceptable({**base, "sources": [{"domain": "zillow.com", "uri": "https://www.zillow.com/profile/x"}]})
        assert not fls.hunter_acceptable({**base, "sources": [{"uri": "https://www.linkedin.com/in/x"}, {"domain": "truepeoplesearch.com"}]})
        assert not fls.hunter_acceptable({**base, "sources": [{"uri": "u"}]})                            # no domain at all: nothing proven
        assert fls.hunter_acceptable({**base, "sources": [{"domain": "zillow.com"}, {"uri": "https://example-realty.com/team"}]})
        assert fls.hunter_acceptable({**base, "sources": [{"domain": "example-realty.com"}]})
        data = {"organic": [{"link": "https://www.zillow.com/profile/test-agent", "title": "Test Agent", "snippet": "tagent@gmail.com"},
                            {"link": "fastpeoplesearch.com/name/test-agent", "snippet": "test.agent@yahoo.com"},
                            {"link": "https://example-realty.com/agents/test-agent", "snippet": "Reach test.agent@gmail.com"},
                            {"title": "no link", "snippet": "t.agent@outlook.com"}]}
        got = fls.extract_serper_emails(data, first="test", last="agent", domain="example-realty.com")
        assert got == ["test.agent@gmail.com", "t.agent@outlook.com"], (ce_on, got)
        assert fls.denied_host("www.Zillow.com") and fls.denied_host("agent@facebook.com") and not fls.denied_host("example-realty.com")


def test_discover_email_delegates_to_contact_enrichment_and_keeps_its_five_keys(env, monkeypatch):
    fls = env.fls
    from engine import contact_enrichment as ce
    asked = []
    answer = {"email": "Test.Agent@Gmail.com", "verdict": fls.SAFE, "phone": "5135550101", "provenance": "found", "source": "serper",
              "evidence_url": "https://example-realty.com/agents/test", "checked": 2, "spent": {"serper": 1}, "reasons": [],
              "phone_source": None, "phone_evidence_url": None}
    monkeypatch.setattr(ce, "find_agent_email", lambda name, **kw: asked.append((name, kw)) or dict(answer))
    out = fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")
    assert out == {"email": "test.agent@gmail.com", "verdict": fls.SAFE, "provenance": "found", "source": "serper", "checked": 2}
    assert asked == [("Test Agent", {"brokerage": "Example Realty", "office_domain": "example-realty.com", "want_phone": False})]
    monkeypatch.setattr(ce, "find_agent_email", lambda name, **kw: {"email": None, "verdict": None, "checked": 1, "reasons": ["no_candidates"]})
    assert fls.discover_email("Test Agent") == {"email": None, "verdict": None, "provenance": None, "source": None, "checked": 1}
    monkeypatch.setattr(ce, "find_agent_email", lambda name, **kw: (_ for _ in ()).throw(RuntimeError("never raises, but if it did")))
    assert fls.discover_email("Test Agent")["email"] is None


def test_the_delegated_discovery_never_uses_an_inferred_guess_or_a_denied_page(env, monkeypatch):
    """End to end through engine.contact_enrichment with the module's request seam faked: Hunter's pattern guesses and an address seen
    only on a portal are never verified or returned; one seen on the office's own page is."""
    fls = env.fls
    monkeypatch.setenv("HUNTER_API_KEY", "test-key")
    checked: list[str] = []
    monkeypatch.setattr(fls, "verify_email", lambda e: checked.append(e) or fls.SAFE)
    finder: dict = {}

    def handler(method, url, kw):
        if url.endswith("/account"):
            return Resp(200, {"data": {"requests": {"credits": {"remaining": 40}}}})
        if url.endswith("email-finder"):
            return Resp(200, finder)
        return Resp(200, {"data": {"emails": []}})
    calls = _calls(env, monkeypatch, handler)
    finder.update({"data": {"email": "tagent@example-realty.com", "score": 95, "provenance": "inferred", "sources": []}})
    assert fls.discover_email("Test Agent", brokerage="Example Realty", domain="example-realty.com")["email"] is None and checked == []
    finder.update({"data": {"email": "tagent@example-homes.com", "score": 95, "provenance": "found",
                            "sources": [{"domain": "zillow.com", "uri": "https://www.zillow.com/profile/tagent"}]}})
    assert fls.discover_email("Test Agent", brokerage="Example Homes", domain="example-homes.com")["email"] is None and checked == []
    finder.update({"data": {"email": "tagent@sample-homes.com", "score": 88, "provenance": "found",
                            "sources": [{"domain": "sample-homes.com", "uri": "https://sample-homes.com/agents"}]}})
    out = fls.discover_email("Test Agent", brokerage="Sample Homes", domain="sample-homes.com")
    assert out == {"email": "tagent@sample-homes.com", "verdict": fls.SAFE, "provenance": "found", "source": "hunter", "checked": 1}
    assert checked == ["tagent@sample-homes.com"] and all("@" not in kw["headers"]["User-Agent"] for _m, _u, kw in calls)


def test_verify_email_asks_the_verifier_patiently_and_falls_back_for_an_older_one(env, monkeypatch):
    """The refill never runs in the send path, so it asks engine.email_verifier to wait out a slow provider (patient=True). A verifier
    without the keyword gets the plain call (once); any other TypeError inside the verifier is a failure (fail closed), never a retry."""
    fls = env.fls
    from engine import email_verifier as ev
    seen: list = []
    monkeypatch.setattr(ev, "verify", lambda email, cache_path=None, *, patient=False: seen.append(patient) or {"verdict": fls.SAFE})
    assert fls.verify_email("quinn.sample@example-realty.com") == fls.SAFE and seen == [True]
    plain: list = []
    monkeypatch.setattr(ev, "verify", lambda email, cache_path=None: plain.append(email) or {"verdict": fls.CATCH_ALL})
    assert fls.verify_email("quinn.sample@example-realty.com") == fls.CATCH_ALL and plain == ["quinn.sample@example-realty.com"]
    broken: list = []

    def inner_error(email, cache_path=None, *, patient=False):
        broken.append(email)
        raise TypeError("unsupported operand type(s)")
    monkeypatch.setattr(ev, "verify", inner_error)
    assert fls.verify_email("quinn.sample@example-realty.com") == fls.FAIL_CLOSED and len(broken) == 1


def test_routing_safe_to_queue_catch_all_to_texts_invalid_to_quarantine(env):
    fls = env.fls
    assert fls.route_contact("a@x.example.com", fls.SAFE, "(513) 555-0101") == "queue"
    assert fls.route_contact("a@x.example.com", fls.CATCH_ALL, "(513) 555-0101") == "sms"
    assert fls.route_contact("a@x.example.com", fls.CATCH_ALL, None) == "skip"
    assert fls.route_contact("a@x.example.com", fls.FAIL_CLOSED, "(513) 555-0101") == "sms"
    assert fls.route_contact("a@x.example.com", fls.INVALID, "(513) 555-0101") == "quarantine"
    assert fls.route_contact(None, None, "(513) 555-0101") == "sms" and fls.route_contact(None, None, None) == "skip"


def test_the_sms_queue_skips_stopped_phones_and_dedupes(env):
    na, fls = env.na, env.fls
    st = na.load_state()
    st["do_not_contact_phones"] = ["5135550199"]
    st["do_not_contact"] = ["stopped@example-realty.com"]
    na.atomic_write_json(na.STATE_PATH, st)
    rows = [{"phone": "(513) 555-0199", "street": "123 Example St", "text": "t"},
            {"phone": "(513) 555-0101", "street": "456 Sample Ave", "text": "t"},
            {"phone": "(513) 555-0102", "street": "789 Test Rd", "email": "stopped@example-realty.com", "text": "t"},
            {"phone": "not a phone", "street": "1 Other St"}]
    assert fls.sms_queue_add(rows) == {"added": 1, "skipped_stop": 2, "skipped_dupes": 0, "skipped_invalid": 1}
    assert fls.sms_queue_add([{"phone": "513.555.0101", "street": "456 SAMPLE AVENUE"}])["skipped_dupes"] == 1
    doc = json.loads(fls.sms_queue_path().read_text())
    assert [r["phone10"] for r in doc["rows"]] == ["5135550101"] and _mode(fls.sms_queue_path()) == 0o600
    assert fls.quarantine_add([{"to": "bad@example-group.com", "street": "789 Test Rd", "reason": "invalid_email"}])["added"] == 1
    assert fls.quarantine_add([{"to": "BAD@example-group.com", "street": "789 test road", "reason": "again"}])["skipped_dupes"] == 1
    assert _mode(fls.quarantine_path()) == 0o600


# =============================================================================================================================
# Apify
# =============================================================================================================================
def test_allowed_actors_ships_empty():
    from engine import free_lead_sourcing as fls
    assert fls.ALLOWED_ACTORS == frozenset({"apify/website-content-crawler"})


def test_apify_refuses_actors_off_the_list_and_runs_over_the_ceiling(env, monkeypatch):
    fls = env.fls
    calls = _calls(env, monkeypatch, lambda m, url, kw: Resp(200, {"data": {"current": {"monthlyUsageUsd": 4.40}}}))
    assert fls.apify_run("someone/zillow-scraper", {}, max_charge_usd=0.10, timeout_s=60, memory_mb=256)["reason"] == "actor_not_allowed"
    assert calls == []
    monkeypatch.setattr(fls, "ALLOWED_ACTORS", frozenset({"tester/test-actor"}))
    monkeypatch.setenv("APIFY_API_TOKEN", "apify-token")
    assert fls.apify_run("tester/test-actor", {}, max_charge_usd=0.10, timeout_s=60, memory_mb=300)["reason"] == "bad_memory"
    res = fls.apify_run("tester/test-actor", {}, max_charge_usd=0.20, timeout_s=60, memory_mb=256)
    assert res["ok"] is False and res["reason"] == "over_budget"
    assert [c[0] for c in calls] == ["GET"]                                             # the limits were read; no run was started


def test_apify_passes_the_caps_and_books_the_usage(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "ALLOWED_ACTORS", frozenset({"tester/test-actor"}))
    monkeypatch.setenv("APIFY_API_TOKEN", "apify-token")

    def handler(method, url, kw):
        if method == "GET":
            return Resp(200, {"data": {"current": {"monthlyUsageUsd": 1.0}}})
        return Resp(201, {"data": {"id": "run1", "status": "SUCCEEDED", "defaultDatasetId": "ds1", "usageTotalUsd": 0.12}})
    calls = _calls(env, monkeypatch, handler)
    res = fls.apify_run("tester/test-actor", {"q": 1}, max_charge_usd=0.5, timeout_s=120, memory_mb=512)
    assert res["ok"] is True and res["run"]["usageTotalUsd"] == 0.12
    method, url, kw = calls[1]
    assert url.endswith("/acts/tester~test-actor/runs") and kw["params"]["maxTotalChargeUsd"] == 0.5
    assert kw["params"]["timeout"] == 120 and kw["params"]["memory"] == 512 and kw["params"]["waitForFinish"] == 60
    assert fls.budget_status()["apify_usd"]["booked"] == 0.12


# =============================================================================================================================
# listings
# =============================================================================================================================
def hrow(street="123 Example St", *, zip_="45205", state="OH", price=120_000, dom=60, ptype="single_family", status="for_sale", desc="Sold as-is.",
         office="Example Realty", email="agent@example-realty.com", **over):
    raw = {"advertisers": [{"type": "seller", "name": "Test Agent", "email": email, "phones": [{"number": "5135550101", "primary": True}],
                            "office": {"name": office, "email": "office@example-realty.com"}, "broker": {"name": office},
                            "photo": {"href": "https://ap.rdcpix.com/a.jpg"}}],
           "photos": ["https://ap.rdcpix.com/x.jpg"], "details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": [], "flags": {},
           "location": {"county": {"name": "Hamilton", "fips_code": "39061"}}}
    row = {"address": street, "city": "Cincinnati", "state": state, "zip": zip_, "property_type": ptype, "list_price": price, "days_on_market": dom,
           "status": status, "mls_status": "Active", "description": desc, "raw": raw, "price_reduced": None, "original_list_price": None, "year_built": 1950,
           "sqft": 1200, "beds": 3, "baths": 1.0, "property_id": f"P-{street}", "url": "https://example.com/x", "estimated_value": 170_000,
           "distress_keywords": ["as-is"], "last_sale_price": None, "last_sale_date": None}
    row.update(over)
    return row


def test_pull_listings_keeps_only_pilot_candidates_best_first(env, monkeypatch):
    fls = env.fls
    new_build = hrow("13 New Ct")
    new_build["raw"]["flags"] = {"is_new_construction": True}
    rows = [hrow("10 Good St"),
            hrow("11 Pending St", status="pending"),
            hrow("12 Condo St", ptype="condos"),
            hrow("14 Bank St", desc="Bank owned property, sold as-is."),
            hrow("15 Fresh St", dom=10),
            hrow("16 Cut St", dom=10, price_reduced=True),
            hrow("17 Ibuyer St", office="Opendoor Brokerage LLC"),
            hrow("18 Six St", ptype="multi_family", desc="6 units, all rented."),
            hrow("19 Pricey St", price=300_000),
            hrow("20 Border St", state="KY", zip_="41011"),
            new_build,
            hrow("21 Duplex St", ptype="multi_family", desc="Up and down duplex, needs work.", lat=LAT0, lon=LON0)]
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked = []
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda z, lo, hi, limit: asked.append((z, lo, hi)) or (rows if z == "45205" else []))
    got = fls.pull_listings("cincinnati", limit=10)
    assert [c["street"] for c in got] == ["16 Cut St", "10 Good St", "21 Duplex St"]
    assert asked[0][1:] == (60_000, 230_000) and len(asked) == len(fls.FALLBACK_MARKETS["cincinnati"]["zips"])
    dup = got[2]
    assert dup["units"] == 2 and dup["county_fips"] == "39061" and dup["agent_email"] == "agent@example-realty.com"
    assert (dup["lat"], dup["lon"], dup["property_id"]) == (LAT0, LON0, "P-21 Duplex St")        # the map point the comps are held to
    assert set(dup["raw"]) == {"details", "tags", "flags", "description"} and "rdcpix" not in json.dumps(got)
    assert json.loads(fls.run_state_path().read_text())["zip_cursor"]["cincinnati"] == 0      # a full lap of the ZIP list
    assert fls.units_of({"property_type": "single_family", "description": "Two family rooms and a 1950 family kitchen."}) == 1


def test_a_provider_refusal_stops_every_later_pull(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked = []

    def refuse(z, lo, hi, limit):
        asked.append(z)
        raise hh.ProviderBlocked("403 refused")
    monkeypatch.setattr(fls, "_fetch_for_sale", refuse)
    assert fls.pull_listings("cincinnati") == [] and len(asked) == 1 and fls.provider_blocked()
    assert fls.pull_listings("columbus") == [] and len(asked) == 1


def test_a_refusal_is_remembered_so_the_next_process_asks_nothing_until_the_pause_ends(env, monkeypatch):
    """The refill hook and the research-pack importer each run in a fresh process: a refusal is written to the run state for
    homeharvest_provider.pause_hours(), and the next process asks Realtor.com nothing (pulls, address lookups, sold flips) until it ends."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})          # this test's own copy of the provider's in-process pause
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked = []

    def refuse(*a, **k):
        asked.append(a)
        raise hh.ProviderBlocked("403 refused")
    for name in ("_fetch_for_sale", "_fetch_sold", "_fetch_address"):
        monkeypatch.setattr(fls, name, refuse)
    assert fls.pull_listings("cincinnati") == [] and len(asked) == 1
    rec = json.loads(fls.run_state_path().read_text())["provider_block"]
    until = datetime.fromisoformat(rec["until"].replace("Z", "+00:00"))
    assert rec["reason"] == "refused:ProviderBlocked" and _mode(fls.run_state_path()) == 0o600
    assert abs((until - datetime.now(timezone.utc)) - timedelta(hours=hh.pause_hours())) < timedelta(minutes=5)
    fls.reset_run_state()                                                       # the next process: only the state file remembers
    assert fls.provider_blocked().startswith("provider refused earlier") and hh.blocked()
    assert fls.pull_listings("columbus") == [] and fls.listing_audit("123 Example St", "Cincinnati", "OH", "45205") is None
    assert fls.pull_recent_flips("cincinnati") == {"flips": 0, "agents": 0} and len(asked) == 1     # nothing asked inside the pause
    monkeypatch.setattr(hh, "pause_hours", lambda: 1.0)
    fls._remember_refusal("refused:ProviderBlocked")                            # a shorter pause never shortens the one in force
    assert json.loads(fls.run_state_path().read_text())["provider_block"]["until"] == rec["until"]
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    fls._update_run_state(lambda doc: doc.update(provider_block={"until": "2026-01-01T00:00:00Z", "reason": "refused:ProviderBlocked"}))
    fls.reset_run_state()                                                       # an expired pause is no refusal
    assert fls.provider_blocked() is None


def test_robots_refusal_means_no_request(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (False, "robots.txt does not allow the search path"))
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda *a: (_ for _ in ()).throw(AssertionError("no request after a robots refusal")))
    assert fls.pull_listings("cincinnati") == [] and fls.provider_blocked().startswith("robots")


def test_listing_audit_returns_the_sniper_shaped_evidence(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [hrow("1 Other St"), hrow("123 EXAMPLE STREET")])
    got = fls.listing_audit("123 Example St", "Cincinnati", "OH", "45205")
    assert got["office"] == {"name": "Example Realty", "email": "office@example-realty.com"} and got["broker"] == {"name": "Example Realty"}
    assert set(got["raw"]) == {"details", "tags", "flags", "description"} and "advertisers" not in json.dumps(got["raw"])
    assert fls.listing_audit("999 Missing St", "Cincinnati", "OH", "45205") is None


def test_listing_lookup_retries_once_without_the_city_and_reports_the_listings_own_place(env, monkeypatch):
    """The 2026-12-03 "no_listing_record" bug: "street, city, ST zip" with a suburb's postal city answered with the whole city's rows. The
    one retry asks "street zip"; the row is matched by street line AND ZIP, and "matched" carries the listing's own city."""
    fls = env.fls
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    asked: list[str] = []
    suburb = hrow("123 Example Street", city="Sampleton")

    def fetch(loc):
        asked.append(loc)
        return [hrow("9 Unrelated Ave"), hrow("123 Example St", zip_="45211")] if len(asked) == 1 else [hrow("1 Other St"), suburb]
    monkeypatch.setattr(fls, "_fetch_address", fetch)
    res = fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205")
    assert asked == ["123 Example St, Cincinnati, OH 45205", "123 Example St 45205"]
    assert res["status"] == "ok" and res["error"] is None and res["matched"] == {"city": "Sampleton", "state": "OH", "zip": "45205"}
    assert res["audit"]["office"] == {"name": "Example Realty", "email": "office@example-realty.com"} and set(res["audit"]["raw"]) == {
        "details", "tags", "flags", "description"}
    asked.clear()
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: asked.append(loc) or [hrow("123 Example St")])
    assert fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205")["status"] == "ok" and len(asked) == 1     # a hit: no retry


def test_listing_lookup_matches_ordinals_and_never_another_unit_or_zip(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    rows = [hrow("123 1st Street"), hrow("45 Example Ave Unit 3"), hrow("67 Sample Rd #2B", zip_="45211")]
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [dict(r) for r in rows])
    assert fls.listing_lookup("123 First St", "Cincinnati", "OH", "45205")["status"] == "ok"            # spelled vs numeric ordinal
    assert fls.listing_lookup("45 Example Ave Apt 2", "Cincinnati", "OH", "45205")["status"] == "no_record"     # unit 2 is not unit 3
    # 2026-12-04 review (changed on purpose): a unit only one side names may be another unit of the building, so it is no match (it was)
    assert fls.listing_lookup("45 Example Ave", "Cincinnati", "OH", "45205")["status"] == "no_record"
    assert fls.listing_lookup("67 Sample Rd # 2b", "Cincinnati", "OH", "45211")["status"] == "ok"
    assert fls.listing_lookup("67 Sample Rd #2B", "Cincinnati", "OH", "45205")["status"] == "no_record"  # the same street in another ZIP
    assert fls.same_listing_street("12 Lot Ave", "12 Lot Avenue") and not fls.same_listing_street("12 Oak St", "13 Oak St")
    assert fls._unit_token("5 Oak St Apt B") == "b" and fls._unit_token("5 Lot Ave") == "" and fls._unit_token("5 Oak St, Unit 9") == ""


def test_a_loose_street_match_needs_the_whole_number_the_directions_and_the_unit_and_an_exact_row_wins(env, monkeypatch):
    """2026-12-04 review: public_data_enricher.same_street keeps only the leading digits, drops a "1/2", ignores the post-direction and
    lets one side state a direction or a unit, and listing_lookup took the FIRST such row. The rear house's lookup then read the front
    house's listing (its office, REO / short-sale flags, status): the wrong evidence for the gate. A loose match now needs the whole house
    number, the same directions and the same unit, and in each answer an exact match beats a loose one whatever the provider's order."""
    fls = env.fls
    for ours, theirs in (("123 1/2 Oak St", "123 Oak St"), ("123A Oak St", "123B Oak St"), ("123A Oak St", "123 Oak St"),
                         ("123 Oak St NW", "123 Oak St SW"), ("123 Oak St NW", "123 Oak St"), ("123-125 Oak St", "123 Oak St"),
                         ("123 Oak St", "123 N Oak St"), ("123 N Oak St", "123 S Oak St"), ("123 Oak St", "123 Oak St Unit 2"),
                         ("123 Oak St Apt 1", "123 Oak St")):
        assert not fls.same_listing_street(ours, theirs) and not fls.same_listing_street(theirs, ours), (ours, theirs)
    for ours, theirs, level in (("123 First St", "123 1st Street", fls.STREET_LOOSE), ("123 Oak", "123 Oak St", fls.STREET_LOOSE),
                                ("123 North Oak Street NW", "123 N Oak St Northwest", fls.STREET_EXACT),
                                ("123 1/2 Oak St", "123 1/2 OAK STREET", fls.STREET_EXACT), ("123A Oak St", "123a Oak St.", fls.STREET_EXACT),
                                ("123 Oak St #2", "123 Oak St Unit 2", fls.STREET_LOOSE)):
        assert fls.street_match_level(ours, theirs) == level, (ours, theirs)
    assert (fls._house_number("123 1/2 Oak St"), fls._house_number("123A Oak"), fls._house_number("123 - 125 Oak"),
            fls._house_number("1st Ave")) == ("123 1/2", "123a", "123-125", "")
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    front, rear = hrow("123 Example St", office="Front Realty"), hrow("123 1/2 Example St", office="Rear Realty")
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [dict(front), dict(rear)])
    assert fls.listing_lookup("123 1/2 Example St", "Cincinnati", "OH", "45205")["audit"]["office"]["name"] == "Rear Realty"
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [dict(front)])
    assert fls.listing_lookup("123 1/2 Example St", "Cincinnati", "OH", "45205")["status"] == "no_record"        # never the front house
    loose, exact = hrow("123 1st Street", office="Loose Realty"), hrow("123 First St", office="Exact Realty")
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [dict(loose), dict(exact)])
    assert fls.listing_lookup("123 First St", "Cincinnati", "OH", "45205")["audit"]["office"]["name"] == "Exact Realty"
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: [dict(loose)])
    assert fls.listing_lookup("123 First St", "Cincinnati", "OH", "45205")["audit"]["office"]["name"] == "Loose Realty"   # loose still counts


def test_listing_lookup_reports_a_provider_failure_as_a_retryable_error_never_no_record(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    asked: list[str] = []
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (False, "robots.txt does not allow the search path"))
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: asked.append(loc) or [])
    assert fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205") == {"status": "error", "audit": None, "error": "robots",
                                                                                 "matched": None} and asked == []
    fls.reset_run_state()
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: asked.append(loc) or (_ for _ in ()).throw(hh.ProviderError("NetworkError: down")))
    res = fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205")
    assert res == {"status": "error", "audit": None, "error": "NetworkError", "matched": None} and len(asked) == 1    # no retry after a failure
    fls.reset_run_state()
    assert fls.listing_audit("123 Example St", "Cincinnati", "OH", "45205") is None                  # the wrapper: no evidence, no exception
    fls.reset_run_state()
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: asked.append(loc) or (_ for _ in ()).throw(hh.ProviderBlocked("403 refused")))
    assert fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205")["error"] == "ProviderBlocked"
    n = len(asked)
    res = fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205")                          # paused after the refusal: nothing asked
    assert res["status"] == "error" and res["error"] == "provider_paused" and len(asked) == n


def test_recent_flips_build_the_agent_registry_and_queue_nothing(env, monkeypatch):
    fls, na = env.fls, env.na
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    flip = hrow("30 Flip St", desc="Fully renovated with a new kitchen.", sold_price=180_000, sold_date="2026-10-01")
    plain = hrow("31 Plain St", desc="Original condition.", sold_price=90_000, sold_date="2026-10-02")
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: [flip, plain] if z == "45205" else [])
    res = fls.pull_recent_flips("cincinnati", days=180)
    assert res == {"flips": 1, "agents": 1}
    doc = json.loads(fls.flip_agents_path().read_text())
    [entry] = doc["agents"].values()
    assert entry["count"] == 1 and entry["email"] == "agent@example-realty.com" and _mode(fls.flip_agents_path()) == 0o600
    assert not na.QUEUE_PATH.exists()


def test_rehab_reads_the_condition_words_with_a_medium_floor(env):
    fls = env.fls
    assert fls.estimate_rehab(1200, "Sold as-is, needs TLC.")["scope"] == "medium"
    assert fls.estimate_rehab(1200, "Fire damage, gutted shell.")["scope"] == "gut"
    assert fls.estimate_rehab(1200, "Charming brick home.")["scope"] == "medium"
    assert fls.estimate_rehab(1200, "Newly renovated kitchen.")["scope"] == "medium"
    none = fls.estimate_rehab(None, "", units=2)
    assert none["sqft_assumed"] and none["sqft_used"] == 2 * fls.DEFAULT_SQFT_PER_UNIT and none["rehab"] >= 8_000


# =============================================================================================================================
# policy
# =============================================================================================================================
def test_the_policy_normalizes_any_shape_and_falls_back(env):
    fls = env.fls
    base = fls.normalize_policy({})
    assert (base["price_min"], base["price_max"], base["min_dom"]) == (60_000, 230_000, 45)
    assert set(base["markets"]) == {"cincinnati", "columbus", "indianapolis"} and base["markets"]["indianapolis"]["county_fips"] == "18097"
    pol = fls.normalize_policy({"listing_price_band": {"min": 70_000, "max": 210_000}, "min_days_on_market": 30,
                                "markets": [{"city": "Columbus", "state": "OH", "zips": ["43205"]}], "budgets": {"hunter": 100, "serper": 50}})
    assert (pol["price_min"], pol["price_max"], pol["min_dom"]) == (70_000, 210_000, 30)
    # 2026-12-03: every market also carries its tier (1 for the three original markets when the file names none) and its exclude lists
    assert pol["markets"] == {"columbus": {"key": "columbus", "label": "Columbus", "state": "OH", "county": "Franklin", "county_fips": "39049", "zips": ["43205"],
                                           "tier": 1, "exclude_zips": [], "exclude_cities": []}}
    assert {k: m["tier"] for k, m in base["markets"].items()} == {"cincinnati": 1, "columbus": 1, "indianapolis": 1}
    assert pol["budgets"]["hunter"] == 45 and pol["budgets"]["serper"] == 50
    assert fls.normalize_policy({"price_band": [500, 400]})["price_min"] == 60_000


def test_the_policy_reads_the_pilot_policy_yaml_shape(env):
    """config/pilot_policy.yaml's own keys: listing.price / min_dom / units, markets with fips, budgets *_month, queue, pacing."""
    fls = env.fls
    yaml_like = {"name": "dec_2026_funded_sprint",
                 "listing": {"price": {"min": 70_000, "max": 200_000}, "min_dom": 30, "units": {"min": 1, "max": 2}},
                 "markets": {"columbus": {"state": "OH", "county": "Franklin", "fips": "39049", "zips": ["43205", "43206"]}},
                 "budgets": {"apify_usd_month": 2.0, "hunter_searches_month": 20, "serper_queries_month": 100, "rentcast_calls_month": 45},
                 "queue": {"target_depth": 30, "max_new_per_refill": 10},
                 "pacing": {"primary": "reserved", "pool1": 15, "pool4": "not a number",
                            "pool2": {"reply_only_until_bounce_below": 0.03, "then": 10, "ramp_to": 16},
                            "pool3": {"reply_only_until_bounce_below": 0.02, "then": 12, "ramp_to": 18},
                            "pool5_plus_ramp": [2, 4, 8], "pool5_plus_ramp_days": 6}}
    pol = fls.normalize_policy(yaml_like)
    assert (pol["price_min"], pol["price_max"], pol["min_dom"], pol["units_min"], pol["units_max"]) == (70_000, 200_000, 30, 1, 2)
    assert pol["markets"]["columbus"]["county_fips"] == "39049" and pol["markets"]["columbus"]["zips"] == ["43205", "43206"]
    assert pol["budgets"] == {"hunter": 20, "serper": 100, "apify_usd": 2.0}
    assert pol["queue"] == {"target_depth": 30, "max_new": 10, **SHIPPED_QUEUE_KNOBS}           # the capacity knobs: shipped values
    plan = pol["pacing"]
    assert plan["reserved"] == ["primary"] and plan["steady"] == {"pool1": 15, "pool4": 18}     # an unreadable entry keeps its built-in rule
    assert plan["recovery"]["pool2"] == {"rate": 0.03, "then": 10, "ramp_to": 16} and plan["warmup"] == [2, 4, 8] and plan["warmup_days"] == 6
    bad = fls.normalize_policy({"listing": {"units": {"min": 2, "max": 9}}, "queue": {"target_depth": -1, "max_new_per_refill": 10_000},
                                "budgets": {"hunter_searches_month": 500, "apify_usd_month": 40}})
    assert (bad["units_min"], bad["units_max"]) == (1, 4) and bad["queue"] == {"target_depth": 40, "max_new": 15, **SHIPPED_QUEUE_KNOBS}
    assert bad["budgets"]["hunter"] == 45 and bad["budgets"]["apify_usd"] == 4.50                 # never above the module's hard caps
    assert fls.normalize_policy({})["pacing"] == fls.FALLBACK_PACING


def test_markets_keep_their_tier_and_the_point_of_sale_exclusions_in_file_order(env):
    """A market the file gives no tier: 1 for the three original markets, else 2; a tier that is not 1, 2 or 3 (or a bool / a string) is
    read the same way (2026-12-04: tier 3 is the spillover tier, engine.quant_pricing.MARKET_TIERS (1, 2, 3); an unreadable tier is never
    promoted to it). exclude_zips keeps 5-digit ZIPs only, exclude_cities the city names (one string counts as a list of one)."""
    fls = env.fls
    pol = fls.normalize_policy({"markets": {
        "cleveland": {"tier": 2, "state": "OH", "county": "Cuyahoga", "fips": "39035", "zips": ["44102", "44105"],
                      "exclude_zips": ["44112", "bad", 44120], "exclude_cities": ["Shaker  Heights", "", 7, "Euclid"]},
        "columbus": {"state": "OH", "zips": ["43205"]},
        "akron": {"tier": "1", "state": "OH", "zips": ["44301"], "exclude_cities": "Fairlawn"},
        "cincinnati": {"tier": True, "state": "OH", "zips": ["45205"]},
        "fort_wayne": {"tier": 3, "state": "IN", "zips": ["46802"]},
        "gary": {"tier": 4, "state": "IN", "zips": ["46402"]},
        "memphis": {"tier": "3", "state": "TN", "zips": ["38106"]}}})
    assert list(pol["markets"]) == ["cleveland", "columbus", "akron", "cincinnati", "fort_wayne", "gary", "memphis"]
    assert {k: m["tier"] for k, m in pol["markets"].items()} == {"cleveland": 2, "columbus": 1, "akron": 2, "cincinnati": 1, "fort_wayne": 3,
                                                                  "gary": 2, "memphis": 2}
    assert [fls.spillover(m) for m in pol["markets"].values()] == [False, False, False, False, True, False, False]
    cle = pol["markets"]["cleveland"]
    assert cle["exclude_zips"] == ["44112", "44120"] and cle["exclude_cities"] == ["Shaker Heights", "Euclid"] and cle["label"] == "Cleveland"
    assert pol["markets"]["akron"]["exclude_cities"] == ["Fairlawn"] and pol["markets"]["fort_wayne"]["label"] == "Fort Wayne"
    assert pol["markets"]["columbus"]["exclude_zips"] == [] and pol["markets"]["columbus"]["exclude_cities"] == []


def test_refill_quotas_follow_the_tiers_and_fall_back_to_the_even_split(env, monkeypatch):
    from engine import quant_pricing as qp
    fls = env.fls
    raw = {"queue": {"tier1_share": 0.6}, "markets": {"cincinnati": {"tier": 1}, "columbus": {"tier": 1}, "indianapolis": {"tier": 1},
                                                      "cleveland": {"tier": 2}, "akron": {"tier": 2}}}
    monkeypatch.setattr(qp, "pilot_policy", lambda: raw)
    keys = ["cincinnati", "columbus", "indianapolis", "cleveland", "akron"]
    assert fls.refill_quotas(40, keys) == {"cincinnati": 8, "columbus": 8, "indianapolis": 8, "cleveland": 8, "akron": 8}
    assert fls.refill_quotas(10, keys) == {"cincinnati": 2, "columbus": 2, "indianapolis": 2, "cleveland": 2, "akron": 2}
    assert fls.refill_quotas(15, keys) == {"cincinnati": 3, "columbus": 3, "indianapolis": 3, "cleveland": 3, "akron": 3}
    assert fls.refill_quotas(20, keys[:3] + ["cleveland"]) == {"cincinnati": 4, "columbus": 4, "indianapolis": 4, "cleveland": 8}
    monkeypatch.setattr(qp, "pilot_refill_quota", lambda room, keys, **kw: (_ for _ in ()).throw(RuntimeError("broken")))
    assert fls.refill_quotas(10, keys[:3]) == {"cincinnati": 4, "columbus": 4, "indianapolis": 4}         # the even split, rounded up
    monkeypatch.setattr(qp, "pilot_refill_quota", lambda room, keys, **kw: {})
    assert fls.refill_quotas(7, ["cincinnati", "cleveland"]) == {"cincinnati": 4, "cleveland": 4}
    monkeypatch.setattr(qp, "pilot_refill_quota", lambda room, keys, **kw: {"cincinnati": 5, "cleveland": "x"})
    assert fls.refill_quotas(7, ["cincinnati", "cleveland"]) == {"cincinnati": 5, "cleveland": 4}


def test_the_refill_works_tier_one_markets_first_whatever_the_files_order(env, monkeypatch):
    from engine import quant_pricing as qp
    fls = env.fls
    raw = {"queue": {"tier1_share": 0.6}, "markets": {
        "akron": {"tier": 2, "state": "OH", "county": "Summit", "fips": "39153", "zips": ["44301"]},
        "columbus": {"tier": 1, "state": "OH", "county": "Franklin", "fips": "39049", "zips": ["43205"]},
        "cleveland": {"tier": 2, "state": "OH", "county": "Cuyahoga", "fips": "39035", "zips": ["44102"]},
        "cincinnati": {"tier": 1, "state": "OH", "county": "Hamilton", "fips": "39061", "zips": ["45205"]}}}
    monkeypatch.setattr(qp, "pilot_policy", lambda: raw)
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    pulled: list[tuple[str, int]] = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append((key, kw["limit"])) or [])
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert [k for k, _limit in pulled] == ["columbus", "cincinnati", "akron", "cleveland"] and counts["markets_gated"] == 0
    assert dict(pulled) == {"columbus": 48, "cincinnati": 48, "akron": 32, "cleveland": 32}          # 4 x each market's own quota (12 / 8)


def test_the_fallbacks_are_the_sprint_policy_numbers():
    from engine import free_lead_sourcing as fls
    base = fls.normalize_policy({})
    assert (base["price_min"], base["price_max"], base["min_dom"], base["units_min"], base["units_max"]) == (60_000, 230_000, 45, 1, 4)
    assert base["budgets"] == {"hunter": 45, "serper": 1200, "apify_usd": 4.50}
    assert base["queue"] == {"target_depth": 40, "max_new": 15, **SHIPPED_QUEUE_KNOBS}
    assert {k: m["county_fips"] for k, m in base["markets"].items()} == {"cincinnati": "39061", "columbus": "39049", "indianapolis": "18097"}
    plan = base["pacing"]
    assert plan["reserved"] == ["primary"] and plan["steady"] == {"pool1": 18, "pool4": 18}
    assert plan["recovery"] == {a: {"rate": 0.02, "then": 12, "ramp_to": 18} for a in ("pool2", "pool3")}
    assert plan["warmup"] == [3, 5, 10, 15, 20, 30] and plan["warmup_days"] == 14


def test_the_live_pilot_policy_file_is_read_by_its_own_keys():
    """When config/pilot_policy.yaml is active, every number the sourcing reads comes from it (whatever the numbers are)."""
    from engine import free_lead_sourcing as fls
    from engine import quant_pricing as qp
    raw = qp.pilot_policy()
    if not raw:
        pytest.skip("the pilot policy is off (config/pilot_policy.yaml missing, unnamed or invalid)")
    pol = fls.normalize_policy(raw)
    listing = raw["listing"]
    assert (pol["price_min"], pol["price_max"]) == (listing["price"]["min"], listing["price"]["max"]) and pol["min_dom"] == listing["min_dom"]
    assert (pol["units_min"], pol["units_max"]) == (listing["units"]["min"], listing["units"]["max"])
    assert set(pol["markets"]) == set(raw["markets"])
    assert all(pol["markets"][k]["zips"] == m["zips"] and pol["markets"][k]["county_fips"] == m["fips"] for k, m in raw["markets"].items())
    assert pol["queue"] == {"target_depth": raw["queue"]["target_depth"], "max_new": raw["queue"]["max_new_per_refill"],
                            **{k: raw["queue"][k] for k in SHIPPED_QUEUE_KNOBS}}
    assert pol["budgets"]["hunter"] == min(raw["budgets"]["hunter_searches_month"], fls.HUNTER_MONTHLY_CAP)
    assert pol["budgets"]["serper"] == min(raw["budgets"]["serper_queries_month"], fls.SERPER_MONTHLY_CAP)
    assert pol["pacing"]["reserved"] == [k for k, v in raw["pacing"].items() if v == "reserved"]


# =============================================================================================================================
# pacing
# =============================================================================================================================
def _seed_sends(na, now):
    st = na.load_state()
    t = lambda h: (now - timedelta(hours=h)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")     # noqa: E731
    st["sends"] = ([{"to": f"p2-{i}@example-realty.com", "timestamp": t(10 + i), "status": "sent", "account": "pool2", "subject": f"{i} Test St"} for i in range(20)]
                   + [{"to": f"p3-{i}@example-realty.com", "timestamp": t(10 + i), "status": "sent", "account": "pool3", "subject": f"{i} Sample St"} for i in range(10)])
    st["bounce_events"] = [{"email": "p2-0@example-realty.com", "kind": "hard", "ts": t(5), "code": "550", "account": "pool2"}]
    st["accounts"] = {a: {"first_send": "2026-11-22"} for a in ("pool1", "pool2", "pool3", "pool4")}
    na.atomic_write_json(na.STATE_PATH, st)


def test_apply_pacing_holds_pool2_frees_its_own_pool3_hold_and_reserves_the_primary(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    na.atomic_write_json(na.MAILBOX_HOLDS_PATH, {"pool3": "auto-pacing reply-only: earlier", "pool1": "operator hold: vacation"})
    res = fls.apply_pacing(EVENING)
    assert res["holds_added"] == ["pool2"] and res["holds_removed"] == ["pool3"]
    holds = json.loads(na.MAILBOX_HOLDS_PATH.read_text())
    assert holds["pool1"] == "operator hold: vacation" and "pool3" not in holds
    assert holds["pool2"].startswith("auto-pacing") and "hard bounce" in holds["pool2"]
    assert "hard bounce" in na.pause_active(na.load_state(), EVENING, "pool2")["why"]      # the reply engine still answers known threads
    reserve = json.loads(na.PRIMARY_RESERVE_PATH.read_text())
    assert reserve["slots"] == na.DAILY_CAP and set(reserve) == {"slots", "until", "set"}
    assert abs(na.parse_when(reserve["until"]) - (EVENING + timedelta(days=7))) < timedelta(minutes=1)
    assert na.account_cap(na.load_accounts()[0], na.load_state(), EVENING) == 0
    again = fls.apply_pacing(EVENING + timedelta(hours=4))
    assert again["holds_added"] == [] and again["reserve"] is None and again["reserve_kept"] == "fresh"


def test_an_operator_hold_and_a_longer_operator_reserve_are_never_touched(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    na.atomic_write_json(na.MAILBOX_HOLDS_PATH, {"pool2": "operator: hand replies only"})
    longer = {"slots": 5, "until": (EVENING + timedelta(days=10)).isoformat(), "set": "2026-12-01T00:00:00Z"}
    na.atomic_write_json(na.PRIMARY_RESERVE_PATH, longer)
    res = fls.apply_pacing(EVENING)
    assert res["holds_added"] == [] and res["reserve"] is None and res["reserve_kept"]
    assert json.loads(na.MAILBOX_HOLDS_PATH.read_text()) == {"pool2": "operator: hand replies only"}
    assert json.loads(na.PRIMARY_RESERVE_PATH.read_text()) == longer


def test_a_dry_pacing_run_writes_nothing(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    res = fls.apply_pacing(EVENING, dry=True)
    assert res["holds_added"] == ["pool2"] and res["reserve"]["slots"] == na.DAILY_CAP
    assert not na.MAILBOX_HOLDS_PATH.exists() and not na.PRIMARY_RESERVE_PATH.exists() and not fls.run_state_path().exists()


def test_pacing_status_reports_every_mailbox_by_local_part_with_the_enforcement_gap(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    rows = {r["account"]: r for r in fls.pacing_status(EVENING)}
    assert set(rows) == {"primary", "pool1", "pool2", "pool3", "pool4"}
    assert all("@" not in str(r["mailbox"]) for r in rows.values())
    assert rows["pool2"]["mode"] == "reply_only" and rows["pool2"]["hard_bounces_7d"] == 1 and rows["pool2"]["hard_bounce_rate_7d"] == 0.05
    assert rows["pool2"]["enforced"] is False
    assert rows["pool4"]["desired_cap"] == 18 and rows["pool4"]["sender_cap"] == 26 and rows["pool4"]["enforced"] is False
    assert "na.account_cap" in rows["pool4"]["note"]
    assert rows["pool3"]["mode"] == "cold" and rows["pool3"]["desired_cap"] == 12
    assert rows["primary"]["mode"] == "reserved" and rows["primary"]["enforced"] is False
    fls.apply_pacing(EVENING)
    after = {r["account"]: r for r in fls.pacing_status(EVENING)}
    assert after["primary"]["enforced"] is True and after["pool2"]["enforced"] is True
    assert fls.desired_policy("pool5", rate=0.0, life_day=1, clean_day=None)["daily"] == 3
    assert fls.desired_policy("pool5", rate=0.0, life_day=14, clean_day=None)["daily"] == 30
    assert fls.desired_policy("pool3", rate=0.0, life_day=30, clean_day=7)["daily"] == 18


def test_the_ramps_and_the_plan_drive_the_desired_caps(env):
    fls = env.fls
    assert [fls.recovery_cap(d, 12, 18) for d in range(1, 9)] == [12, 12, 12, 15, 15, 15, 18, 18]
    assert [fls.warmup_cap(d, [3, 5, 10, 15, 20, 30], 14) for d in range(1, 16)] == [3, 3, 3, 5, 5, 10, 10, 15, 15, 15, 20, 20, 30, 30, 30]
    plan = fls.normalize_policy({"pacing": {"primary": 25, "pool1": "reserved", "pool2": {"reply_only_until_bounce_below": 0.05, "then": 6, "ramp_to": 10},
                                            "pool5_plus_ramp": [1, 2], "pool5_plus_ramp_days": 4}})["pacing"]
    want = {aid: fls.desired_policy(aid, rate=0.04, life_day=3, clean_day=1, plan=plan) for aid in ("primary", "pool1", "pool2", "pool3", "pool7")}
    assert want["primary"]["mode"] == "cold" and want["primary"]["daily"] == 25
    assert want["pool1"]["mode"] == "reserved" and want["pool1"]["daily"] == 0
    assert want["pool2"]["mode"] == "cold" and want["pool2"]["daily"] == 6                      # 4% is under this plan's 5% line
    assert fls.desired_policy("pool2", rate=0.05, life_day=3, clean_day=None, plan=plan)["mode"] == "reply_only"
    assert want["pool3"]["daily"] is None                                                       # a mailbox the plan does not name: no rule
    assert want["pool7"]["daily"] == 2


def test_a_dry_pacing_run_takes_no_lock(env):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    before = sorted(p.name for p in env.drops.iterdir())
    fls.apply_pacing(EVENING, dry=True)
    assert sorted(p.name for p in env.drops.iterdir()) == before and not fls.state_dir().exists()


def test_apply_pacing_lifts_only_its_own_hold_when_the_plan_no_longer_makes_a_mailbox_reply_only(env, monkeypatch):
    na, fls = env.na, env.fls
    _seed_sends(na, EVENING)
    plan_policy = fls.normalize_policy({"pacing": {"pool1": 18, "pool2": 12, "pool3": 12, "pool4": 18}})          # the primary not reserved
    monkeypatch.setattr(fls, "policy", lambda: plan_policy)
    na.atomic_write_json(na.MAILBOX_HOLDS_PATH, {"pool2": "auto-pacing reply-only: earlier", "pool3": "operator: hand replies only"})
    res = fls.apply_pacing(EVENING)
    assert res["holds_removed"] == ["pool2"] and res["holds_added"] == []
    assert json.loads(na.MAILBOX_HOLDS_PATH.read_text()) == {"pool3": "operator: hand replies only"}
    assert res["reserve"] is None and "does not reserve" in res["reserve_kept"] and not na.PRIMARY_RESERVE_PATH.exists()


# =============================================================================================================================
# after-repair value from sold comps
# =============================================================================================================================
RENO = "Fully renovated with a new kitchen and baths."
PLAIN = "Three bedroom brick home with a detached garage."


def sold_row(n, ppsf=150.0, *, sqft=1200, miles=0.2, desc=RENO, sold=None, ptype="single_family", mls="TESTMLS", zip_="45205",
             state="OH", year=1950, price=None, **over):
    """A normalized homeharvest sold row on an invented street, `miles` due north of LAT0 / LON0, sold `n` days after Oct 1 (one price
    and date on two addresses is a package deed, so every row gets its own date)."""
    day = sold or (TODAY.replace(month=10, day=1) + timedelta(days=n)).isoformat()
    row = {"address": f"{n} Comp Ave", "city": "Cincinnati", "state": state, "zip": zip_, "lat": LAT0 + miles / MI_PER_DEG, "lon": LON0,
           "property_type": ptype, "sqft": sqft, "year_built": year, "sold_price": price if price is not None else round(ppsf * (sqft or 1)),
           "sold_date": day, "description": desc, "mls": mls, "property_id": f"S-{n}", "raw": {}}
    row.update(over)
    return row


def reno3(ppsf=150.0, *, start=1, **kw):
    """Three renovated resales at `ppsf` (1,200 sq ft each by default: $180,000 at $150)."""
    return [sold_row(start + i, ppsf, **kw) for i in range(3)]


def subject(**over):
    s = {"sqft": 1200, "units": 1, "lat": LAT0, "lon": LON0, "ask": 100_000, "street": "123 Example St", "zip": "45205", "state": "OH",
         "year_built": 1950, "property_id": "P-123"}
    s.update(over)
    return s


def _sold_stub(monkeypatch, fls, by_zip, calls):
    """Replace the sold pull: each call is recorded (zip, days, limit) and answered from `by_zip`."""
    def fetch(z, days, limit):
        calls.append((z, days, limit))
        return [dict(r) for r in by_zip.get(z, [])]
    monkeypatch.setattr(fls, "_fetch_sold", fetch)


class FakeSold:
    """Stands in for SoldComps in _underwrite: value() is comps_arv over fixed rows, and every call is recorded."""

    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def value(self, subj, market, *, today):
        from engine import free_lead_sourcing as fls
        self.calls.append(dict(subj))
        return fls.comps_arv(subj, self.rows, today=today)


def _markets(fls):
    return fls.normalize_policy({})["markets"]


def test_finished_wording_reads_only_work_already_done(env):
    fls = env.fls
    assert fls.finished_wording("Fully renovated with a new kitchen.") == "renovation words"
    assert fls.finished_wording("Move-in ready three bedroom.") == "retail wording"
    for text in ("Ready for a total renovation.",                       # work still to do
                 "This home is not move-in ready.",                     # negated
                 "It hasn't been fully updated in years.",
                 "Could be move-in ready with some paint.",             # hypothetical
                 "Almost turnkey.",
                 "Fully renovated kitchen. Sold as-is.",                # a distress word anywhere cancels it
                 "Fully renovated, perfect for investors.",
                 "Recently updated after fire damage.",
                 "Fully renovated after a fire.", "Smoke-damaged; recently updated.",
                 "", None):
        assert fls.finished_wording(text) is None, text
    assert fls.finished_wording("Fully renovated, with a fire pit out back.") == "renovation words"            # a bare "fire" is no damage
    assert fls.finished_wording("Not only is it fully renovated, it has a garage.") == "renovation words"
    assert fls.finished_wording("Needs nothing, fully renovated top to bottom.") == "renovation words"           # never read across a break
    assert fls.finished_wording("Must be seen to be believed. Move-in ready!") == "retail wording"


def test_renovated_evidence_needs_finished_work_and_no_distress_word(env):
    fls = env.fls
    assert fls.renovated_evidence({"description": RENO}) == "renovation words"
    assert fls.renovated_evidence({"description": "Needs a full rehab."}) is None
    assert fls.renovated_evidence({"description": "Fully renovated, sold as-is."}) is None
    assert fls.renovated_evidence({"description": PLAIN}) is None
    flip = {"description": "", "sold_price": 200_000, "sold_date": "2026-10-01",
            "raw": {"property_history": [{"event_name": "Sold", "date": "2026-04-01", "price": 120_000}]}}
    assert fls.renovated_evidence(flip) == "prior sale within 18 months at 80% or less"
    assert fls.renovated_evidence({**flip, "description": "Handyman special."}) is None        # a distress word beats the history


def test_a_listing_reads_retail_only_when_finished_and_free_of_distress_words(env):
    fls = env.fls
    assert fls.subject_reads_retail("Move-in ready, new roof and furnace.")
    assert fls.subject_reads_retail("Beautifully renovated three bedroom.")
    for text in ("This house is not move-in ready.", "Could be turnkey with paint and carpet.", "Fully renovated kitchen, sold as-is.",
                 "Charming brick home.", "", None):
        assert not fls.subject_reads_retail(text), text


def test_screen_comps_keeps_only_clean_nearby_sales_of_the_same_kind(env):
    fls = env.fls
    subj = subject(sqft=2000)
    kw = {"sqft": 2000}
    rows = [sold_row(1, **kw), sold_row(2, miles=0.7, **kw),                                    # the two that stay
            sold_row(3, ptype="condos", **kw),
            sold_row(4, ptype="multi_family", desc="Renovated duplex.", **kw),                 # 2 units: another class
            sold_row(5, state="KY", zip_="41011", **kw),
            sold_row(6, address="123 Example Street", **kw),                                   # the subject's own address, spelled out
            sold_row(7, property_id="P-123", **kw),                                            # the subject's own record
            sold_row(8, price=35_000, **kw), sold_row(9, price=2_600_000, **kw),               # outside $40K-$2.5M
            sold_row(10, sold="2026-05-01", **kw), sold_row(11, sold="2026-12-20", **kw),      # 215 days ago; a future date
            sold_row(12, sqft=None, price=300_000), sold_row(13, sqft=350),                    # no living area / not a house's
            sold_row(14, 900.0, **kw), sold_row(15, 20.0, sqft=2400),                          # over $850 / under $25 per sq ft
            sold_row(16, sqft=2600),                                                            # outside 25% of 2,000 sq ft
            sold_row(17, price=301_000, sold="2026-09-15", **kw),                               # one bulk deed's price on two parcels,
            sold_row(18, price=301_000, sold="2026-09-15", miles=1.5, **kw),                    # one of them outside the mile
            sold_row(19, desc="Vacant lot, the old house was removed.", **kw), sold_row(20, desc="Tear down, value is in the land.", **kw),
            sold_row(21, desc="New construction, never lived in.", **kw), sold_row(22, raw={"flags": {"is_new_construction": True}}, **kw),
            sold_row(23, year=2012, **kw),                                                     # a 2012 build for a 1950 house
            sold_row(24, lat=None, **kw), sold_row(25, miles=1.2, **kw),
            {**sold_row(1, **kw), "property_id": "S-1-dup"}]                                    # the same sale listed twice
    kept, drops = fls.screen_comps(subj, rows, today=TODAY)
    assert [c["address"] for c in kept] == ["1 Comp Ave", "2 Comp Ave"]
    assert drops == {"type": 1, "unit_class": 1, "state": 1, "subject": 2, "price": 2, "sold_date": 2, "no_sqft": 2, "ppsf": 2,
                     "sqft_band": 1, "package_deed": 2, "lot": 2, "new_construction": 3, "no_location": 1, "radius": 1, "duplicate": 1}
    assert kept[0]["renovated"] is True and abs(kept[1]["distance_mi"] - 0.7) < 0.01 and kept[0]["ppsf"] == 150.0


def test_comps_keep_the_unit_class_and_never_value_a_house_off_itself(env):
    fls = env.fls
    singles = [sold_row(1, 140), sold_row(2, 150), sold_row(3, 160)]
    duplexes = [sold_row(10 + i, 300, ptype="multi_family", desc="Fully renovated duplex.") for i in range(4)]
    assert fls.comps_arv(subject(), singles + duplexes, today=TODAY)["arv"] == 180_000.0
    two = fls.comps_arv(subject(units=2, ask=200_000), singles + duplexes, today=TODAY)
    assert two["arv"] == 360_000.0 and two["method"] == "renovated_comps"                        # a 2-unit house: 2-4 unit comps only
    own = [sold_row(4, 170, address="123 Example Street"), sold_row(5, 175, property_id="P-123")]
    assert fls.comps_arv(subject(), singles + own, today=TODAY)["arv"] == 180_000.0               # neither of its own sales counts


def test_renovated_resales_set_the_arv_at_their_median_half_a_mile_first(env):
    fls = env.fls
    near = [sold_row(1, 140, miles=0.2), sold_row(2, 150, miles=0.3), sold_row(3, 160, miles=0.4)]
    far = [sold_row(4, 155, miles=0.8), sold_row(5, 300, miles=0.9), sold_row(6, 310, miles=0.95)]
    plain = [sold_row(20 + i, 100, desc=PLAIN) for i in range(6)]
    res = fls.comps_arv(subject(), near + far + plain, today=TODAY)
    assert (res["arv"], res["method"], res["radius"], res["caps"], res["rate"]) == (180_000.0, "renovated_comps", 0.5, [], 150.0)
    assert [c["address"] for c in res["comps_used"]] == ["1 Comp Ave", "2 Comp Ave", "3 Comp Ave"]
    assert set(res["comps_used"][0]) >= set(fls.NEAREST_COMP_KEYS)
    wide = fls.comps_arv(subject(), near[:2] + far[:1], today=TODAY)                              # two within half a mile: the mile answers
    assert (wide["arv"], wide["radius"]) == (180_000.0, 1.0)
    out = fls.comps_arv(subject(), [sold_row(i + 1, 150, miles=1.2) for i in range(6)], today=TODAY)
    assert out["arv"] is None and out["notes"][0].startswith("no comps value")                   # nothing beyond a mile


def test_needs_work_or_distressed_resales_are_not_renovated_comps(env):
    fls = env.fls
    good = reno3(150)                                                   # the others sell at $120: inside the trim band, so any of them
    not_done = [sold_row(10 + i, 120, desc=d) for i, d in enumerate(("Ready for a total renovation.", "Not move-in ready.",   # taken for
                                                                     "Could be move-in ready with work."))]                  # renovated
    distressed = [sold_row(20 + i, 120, desc="Fully renovated, sold as-is.") for i in range(3)]                             # would move
    investor = [sold_row(30 + i, 120, desc="Fully renovated, great for investors.") for i in range(3)]                      # the median
    for extra in (not_done, distressed, investor):
        res = fls.comps_arv(subject(), good + extra, today=TODAY)
        assert (res["method"], res["arv"]) == ("renovated_comps", 180_000.0), extra[0]["description"]


def test_without_three_renovated_resales_the_70th_percentile_of_five_sales_answers(env):
    fls = env.fls
    rows = [sold_row(i + 1, p, desc=PLAIN) for i, p in enumerate((100, 110, 120, 130, 140))] + [sold_row(8, 150), sold_row(9, 150)]
    res = fls.comps_arv(subject(), rows, today=TODAY)
    assert (res["method"], res["arv"], res["radius"]) == ("sold_comps_p70", 170_000.0, 0.5)       # 142 per sq ft x 1,200, to the $500
    mls5 = [sold_row(i + 1, p, desc=PLAIN) for i, p in enumerate((100, 105, 110, 115, 120))]
    records = [sold_row(i + 10, p, desc=None, mls=None) for i, p in enumerate((130, 135, 140))]
    assert fls.comps_arv(subject(), mls5 + records, today=TODAY)["arv"] == 136_500.0               # five MLS closings: those alone
    assert fls.comps_arv(subject(), mls5[:4] + records, today=TODAY)["arv"] == 157_000.0           # four: every valid sale


def test_too_few_comps_or_no_living_area_is_no_value(env):
    fls = env.fls
    thin = fls.comps_arv(subject(), reno3()[:2] + [sold_row(10, 120, desc=PLAIN), sold_row(11, 125, desc=PLAIN)], today=TODAY)
    assert thin["arv"] is None and thin["method"] is None and "need 3" in thin["notes"][0] and "need 5" in thin["notes"][0]
    for over, why in (({"sqft": None}, "no living area"), ({"sqft": 350}, "under 400 sq ft"), ({"lat": None}, "no map point"),
                      ({"ask": None}, "no ask"), ({"units": 7}, "not a 1-4 unit house")):
        res = fls.comps_arv(subject(**over), reno3(), today=TODAY)
        assert res["arv"] is None and res["notes"][0].startswith("no comps value") and why in res["notes"][0], over


def test_an_outlier_comp_is_trimmed_before_the_median(env):
    fls = env.fls
    rows = [sold_row(1, 150), sold_row(2, 155), sold_row(3, 160), sold_row(4, 400)]
    res = fls.comps_arv(subject(ask=200_000), rows, today=TODAY)
    assert res["arv"] == 186_000.0 and len(res["comps_used"]) == 3                                # $155 x 1,200; the $400 sale is out


def test_the_arv_is_held_to_the_comps_living_area_the_highest_comp_and_two_and_a_half_asks(env):
    fls = env.fls
    big = subject(sqft=1500, ask=200_000)
    area = fls.comps_arv(big, [sold_row(i + 1, 150, sqft=s) for i, s in enumerate((1200, 1210, 1480))], today=TODAY)
    assert area["arv"] == 217_500.0 and area["caps"] == ["living_area"]                            # $150 x 1.2 x 1,210 sq ft, to the $500
    top = fls.comps_arv(big, [sold_row(i + 1, 150, sqft=s) for i, s in enumerate((1200, 1210, 1250))], today=TODAY)
    assert top["arv"] == 187_500.0 and top["caps"] == ["living_area", "highest_comp_price"]
    ask = fls.comps_arv(subject(ask=60_000), reno3(), today=TODAY)
    assert ask["arv"] == 150_000.0 and ask["caps"] == ["ask_multiple"]


def test_a_retail_listing_is_not_viable_retail_and_nothing_is_pulled_for_it(env):
    fls = env.fls
    sold = FakeSold(reno3())
    verdict, uw = fls._underwrite(_cand(description="Move-in ready! New roof, kitchen and baths."), None, sold=sold, today=TODAY)
    assert verdict == "not_viable" and uw["reason"] == "retail" and uw["viable"] is False and uw["arv"] is None
    assert uw["avm_as_is"] == 160_000 and sold.calls == []


def test_a_two_to_four_unit_house_needs_comps_and_nothing_is_pulled_for_it(env):
    fls = env.fls
    sold = FakeSold(reno3(ptype="multi_family", desc="Fully renovated duplex."))
    assert fls._underwrite(_cand(units=2, property_type="multi_family"), None, sold=sold, today=TODAY) == ("needs_comps", None)
    assert sold.calls == []


def test_no_comps_value_needs_comps_even_when_the_listing_estimate_looks_like_a_deal(env):
    fls = env.fls
    sold = FakeSold([])
    assert fls._underwrite(_cand(estimated_value=400_000), {"parcel": {"market_value": 400_000}}, sold=sold, today=TODAY) == ("needs_comps", None)
    assert len(sold.calls) == 1
    for over in ({"sqft": None}, {"sqft": 350}, {"lat": None, "lon": None}):       # no living area / no house's area / no map point: nothing asked
        sold = FakeSold(reno3())
        assert fls._underwrite(_cand(**over), {"parcel": {}}, sold=sold, today=TODAY) == ("needs_comps", None) and sold.calls == []
    assert fls._underwrite(_cand(), None, sold=None, today=TODAY) == ("needs_comps", None)


def test_a_fixer_the_estimate_calls_dead_is_viable_on_its_renovated_comps(env):
    fls = env.fls
    from engine import offer_math as om
    c = _cand(ask=100_000, estimated_value=150_000)
    rows = [sold_row(1, 183.0), sold_row(2, 190.0), sold_row(3, 200.0)]                           # $190 x 1,200 sq ft = $228,000
    rehab = fls.estimate_rehab(1200, c["description"])["rehab"]
    assert om.dec2026_dual_exit(arv=150_000.0, rehab=float(rehab), ask=100_000.0, state="OH", county="Hamilton", units=1,
                                beds=3)["viable"] is False                                         # the old as-is basis: no deal
    verdict, uw = fls._underwrite(c, {"parcel": {}, "flood": {"status": "clear"}}, sold=FakeSold(rows), today=TODAY)
    assert verdict == "ok" and uw["viable"] is True and uw["arv"] == 228_000.0 and uw["arv_source"] == "renovated_comps"
    assert uw["avm_as_is"] == 150_000 and uw["arv_comps_count"] == 3 and uw["arv_radius_mi"] == 0.5 and uw["rehab"] == rehab
    assert [tuple(x) for x in uw["arv_nearest_comps"]] == [fls.NEAREST_COMP_KEYS] * 3
    assert [x["address"] for x in uw["arv_nearest_comps"]] == ["1 Comp Ave", "2 Comp Ave", "3 Comp Ave"]


def test_the_county_record_and_the_census_point_stand_in_for_what_the_listing_lacks(env):
    fls = env.fls
    sold = FakeSold(reno3())
    pdata = {"parcel": {"sqft": 1200}, "geo": {"lat": LAT0, "lon": LON0}, "flood": {"status": "clear"}}
    verdict, uw = fls._underwrite(_cand(lat=None, lon=None, sqft=None), pdata, sold=sold, today=TODAY)
    assert verdict in ("ok", "not_viable") and uw["arv"] == 180_000.0 and uw["arv_source"] == "renovated_comps"
    assert (sold.calls[0]["lat"], sold.calls[0]["lon"], sold.calls[0]["sqft"]) == (LAT0, LON0, 1200)


def test_one_sold_pull_per_zip_serves_every_house_there_and_the_cache_spares_the_next_runs(env, monkeypatch):
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    run1 = fls.SoldComps(NOON, markets=_markets(fls))
    a = run1.value(subject(), "cincinnati", today=TODAY)
    b = run1.value(subject(street="456 Sample Ave", property_id="P-456"), "cincinnati", today=TODAY)
    assert a["arv"] == b["arv"] == 180_000.0 and calls == [("45205", 180, fls.SOLD_PULL_LIMIT)] and run1.pulls == 1
    assert fls.SOLD_PULL_LIMIT > fls.PER_ZIP_LIMIT                                              # sold pulls are no longer cut at 200 rows
    run2 = fls.SoldComps(NOON + timedelta(days=2), markets=_markets(fls))
    assert run2.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0
    assert (len(calls), run2.pulls, run2.cache_hits) == (1, 0, 1)
    run3 = fls.SoldComps(NOON + timedelta(days=3, hours=1), markets=_markets(fls))
    run3.value(subject(), "cincinnati", today=TODAY)
    assert (len(calls), run3.pulls) == (2, 1)                                                   # past the 3-day window: pulled again
    cached = fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON + timedelta(days=4))
    assert len(cached) == 3 and all({"evidence", "lot", "new_build"} <= set(r) for r in cached)
    assert "description" not in json.dumps(cached) and RENO not in json.dumps(cached) and _mode(fls.ledger_path()) == 0o600


def test_a_failed_sold_pull_is_not_asked_again_in_the_same_run(env, monkeypatch):
    fls = env.fls
    asked = []

    def down(z, days, limit):
        asked.append(z)
        raise RuntimeError("network down")
    monkeypatch.setattr(fls, "_fetch_sold", down)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None
    assert sc.value(subject(street="456 Sample Ave", property_id="P-456"), "cincinnati", today=TODAY)["arv"] is None
    assert asked == ["45205"] and sc.pulls == 1 and not fls.provider_blocked()


def test_a_neighbouring_zip_is_pulled_only_for_a_thin_house_nearest_first_and_never_past_the_caps(env, monkeypatch):
    fls = env.fls
    nb = {"45211": [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)],      # three renovated sales 0.6 mi off
          "45214": [sold_row(30, 150, zip_="45214", miles=0.5)], "45216": [sold_row(31, 150, zip_="45216", miles=0.5)],
          "45217": [sold_row(32, 150, zip_="45217", miles=0.5)], "45223": reno3(zip_="45223", miles=0.4)}

    def points(sc, *pairs):
        sc.note_points([{"zip": z, "lat": LAT0 + mi / MI_PER_DEG, "lon": LON0} for z, mi in pairs])

    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3(), **nb}, calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    points(sc, ("45211", 0.8))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0
    assert [c[0] for c in calls] == ["45205"] and sc.neighbor_pulls == 0                         # its own ZIP answered: no neighbour

    calls.clear()
    _sold_stub(monkeypatch, fls, {"45205": [], **nb}, calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    points(sc, ("45211", 0.8), ("45223", 5.0))
    res = sc.value(subject(), "cincinnati", today=TODAY)
    assert res["arv"] == 180_000.0 and res["radius"] == 1.0 and [c[0] for c in calls] == ["45205", "45211"]
    assert (sc.pulls, sc.neighbor_pulls) == (2, 1) and "45211" in res["notes"][-1]

    calls.clear()                                                                               # the only other listing is 5 mi off: that
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))                                    # ZIP holds no comp within the mile
    points(sc, ("45223", 5.0))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None and [c[0] for c in calls] == ["45205"]

    calls.clear()                                                                               # thin everywhere near: 2 neighbours a house,
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))                                    # nearest first; 5 mi off: never
    points(sc, ("45214", 0.9), ("45216", 0.7), ("45217", 1.1), ("45223", 5.0))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None
    assert [c[0] for c in calls] == ["45205", "45216", "45214"] and sc.neighbor_pulls == 2

    calls.clear()
    monkeypatch.setattr(fls, "NEIGHBOR_PULLS_PER_RUN", 1)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    points(sc, ("45214", 0.9), ("45216", 0.7))
    sc.value(subject(), "cincinnati", today=TODAY)
    assert [c[0] for c in calls] == ["45205", "45216"] and sc.skipped == {"neighbor_cap": 1}

    calls.clear()
    monkeypatch.setattr(fls, "SOLD_PULLS_PER_RUN", 1)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    sc.value(subject(), "cincinnati", today=TODAY)
    assert sc.value(subject(zip="45211", street="456 Sample Ave"), "cincinnati", today=TODAY)["arv"] is None
    assert [c[0] for c in calls] == ["45205"] and sc.skipped == {"cap": 1}


def test_robots_a_paused_provider_and_the_deadline_mean_no_sold_pull(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    late = fls.SoldComps(NOON, dry=True, deadline=time.monotonic() - 1, markets=_markets(fls))
    assert late.value(subject(), "cincinnati", today=TODAY)["arv"] is None and late.skipped == {"deadline": 1}
    fls._update_run_state(lambda doc: doc.update(provider_block={"until": "2099-01-01T00:00:00Z", "reason": "refused:ProviderBlocked"}))
    paused = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert paused.value(subject(), "cincinnati", today=TODAY)["arv"] is None and paused.skipped == {"provider": 1}
    fls._update_run_state(lambda doc: doc.pop("provider_block"))
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    fls.reset_run_state()
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (False, "robots.txt does not allow the search path"))
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None and sc.skipped == {"robots": 1}
    assert calls == [] and fls.provider_blocked().startswith("robots")


def test_a_refusal_on_a_sold_pull_is_remembered_and_stops_every_later_pull(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    asked = []

    def refuse(z, days, limit):
        asked.append(z)
        raise hh.ProviderBlocked("403 refused")
    monkeypatch.setattr(fls, "_fetch_sold", refuse)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None
    assert sc.value(subject(zip="45211", street="456 Sample Ave"), "cincinnati", today=TODAY)["arv"] is None
    assert asked == ["45205"] and fls.provider_blocked() and sc.skipped == {"provider": 1}
    assert json.loads(fls.run_state_path().read_text())["provider_block"]["reason"] == "refused:ProviderBlocked"   # even in a dry run


def test_a_dry_run_reads_the_sold_cache_but_never_writes_it(env, monkeypatch):
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    dry = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert dry.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0 and dry.pulls == 1 and not fls.ledger_path().exists()
    fls.SoldComps(NOON, markets=_markets(fls)).value(subject(), "cincinnati", today=TODAY)       # a live run keeps its pull
    again = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert again.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0
    assert (len(calls), again.pulls, again.cache_hits) == (2, 0, 1)


def _hh_raw(n, price=180_000, sqft=1200):
    """A raw Realtor.com sold result, only the fields homeharvest_provider._normalize reads, on an invented street."""
    return {"property_id": f"R-{n}", "location": {"address": {"line": f"{n} Comp Ave", "city": "Cincinnati", "state_code": "OH",
                                                              "postal_code": "45205", "coordinate": {"lat": LAT0, "lon": LON0}}},
            "description": {"type": "single_family", "sqft": sqft, "beds": 3, "baths_full": 1, "year_built": 1950, "text": RENO},
            "last_sold_price": price, "last_sold_date": "2026-10-01", "source": {"id": "TESTMLS"}, "flags": {}}


def test_a_refusal_inside_a_page_warning_is_a_refusal_and_a_cut_short_pull_is_never_cached(env, monkeypatch):
    """homeharvest keeps the pages it has and only warns when a later page fails (a 403 included): the sold pull reads those warnings."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)              # the real pull, over a fake homeharvest
    err: dict = {"kind": "AuthenticationError"}
    asked: list = []

    def scrape(**kw):
        asked.append(kw)
        if err["kind"]:
            warnings.warn(f"HomeHarvest stopped early: 1 of 2 result pages could not be fetched ({err['kind']}: boom). "
                          "Returning the 1 properties fetched so far.")
        return [_hh_raw(1), _hh_raw(2, price=186_000), _hh_raw(3, price=192_000)]
    monkeypatch.setattr(hh, "_scrape", scrape)
    with pytest.raises(hh.ProviderBlocked):
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert hh.blocked() and asked[0]["listing_type"] == "sold" and asked[0]["past_days"] == 180
    assert asked[0]["limit"] == fls.SOLD_PAGE and "offset" not in asked[0]          # the first page: the call this module always made
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    err["kind"] = "NetworkError"
    with pytest.raises(fls.SoldPullIncomplete) as cut:
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert [r["address"] for r in cut.value.rows] == ["1 Comp Ave", "2 Comp Ave", "3 Comp Ave"] and not hh.blocked()
    assert (cut.value.kind, cut.value.rate_limited) == ("StoppedEarly", False)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] == 186_000.0 and sc.incomplete == 1    # used this run ...
    assert fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON) is None                                  # ... never kept as the ZIP's pull
    err["kind"] = None
    whole = fls.SoldComps(NOON, markets=_markets(fls))
    assert whole.value(subject(), "cincinnati", today=TODAY)["arv"] == 186_000.0
    assert len(fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON)) == 3 and not fls.provider_blocked()
    err["kind"] = "RateLimitError"                      # a 429 named in the warning: the rows serve this run, then nothing more is asked
    with pytest.raises(fls.SoldPullIncomplete) as limited:
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert (limited.value.kind, limited.value.rate_limited) == ("RateLimitError", True) and not hh.blocked()
    late = fls.SoldComps(NOON + timedelta(days=4), markets=_markets(fls))                          # past the 3-day cache: pulled again
    assert late.value(subject(), "cincinnati", today=TODAY)["arv"] == 186_000.0 and late.incomplete_kinds == {"RateLimitError": 1}
    assert fls.provider_stop_code(fls.provider_blocked()) == "rate_limited" and "provider_block" not in fls._run_state()


def test_a_sold_pull_asks_one_throttled_page_per_call_up_to_the_lifted_limit(env, monkeypatch):
    """One 200-row page per homeharvest_provider._scrape call (its throttle and 403 check on every request), never past the limit."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)
    asked: list = []
    total = {"n": 250}

    def scrape(**kw):
        start = kw.get("offset", 0)
        asked.append((kw.get("offset"), kw["limit"]))
        return [_hh_raw(i, price=100_000 + i) for i in range(start, min(start + kw["limit"], total["n"]))]
    monkeypatch.setattr(hh, "_scrape", scrape)
    assert len(fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)) == 250 and asked == [(None, 200), (200, 200)]   # a short page ends it
    asked.clear()
    total["n"] = 1000
    assert len(fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)) == 600 and asked == [(None, 200), (200, 200), (400, 200)]
    asked.clear()
    assert len(fls._fetch_sold("45205", 180, fls.PER_ZIP_LIMIT)) == 200 and asked == [(None, 200)]     # the flips registry: one page

    def later(exc):
        def fail(**kw):
            if kw.get("offset") == 200:
                raise exc
            return scrape(**kw)
        return fail
    monkeypatch.setattr(hh, "_scrape", later(hh.ProviderError("NetworkError: connection reset")))
    with pytest.raises(fls.SoldPullIncomplete) as cut:                                                  # what arrived, never cached
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    assert len(cut.value.rows) == 200
    monkeypatch.setattr(hh, "_scrape", later(hh.ProviderBlocked("403 refused")))
    with pytest.raises(hh.ProviderBlocked):                                                             # a refusal on any page
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)
    monkeypatch.setattr(hh, "_scrape", lambda **kw: (_ for _ in ()).throw(hh.ProviderError("NetworkError: down")))
    with pytest.raises(hh.ProviderError):                                                               # nothing arrived: a failed pull
        fls._fetch_sold("45205", 180, fls.SOLD_PULL_LIMIT)


def test_a_refill_prices_from_renovated_comps_appends_the_fixer_and_spends_nothing_on_a_retail_house(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    fixer = _cand(ask=100_000, estimated_value=150_000)                                            # the estimate alone: no deal
    retail = _cand(street="456 Sample Ave", agent_email="two@example-realty.com", listing_id="L2", description="Move-in ready, new everything.")
    duplex = _cand(street="789 Test Rd", agent_email="three@example-realty.com", listing_id="L3", units=2, property_type="multi_family",
                   description="Up and down duplex, needs work.")
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(c) for c in (fixer, retail, duplex)] if key == "cincinnati" else [])
    enriched: list = []
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: enriched.append(record["street"]) or {
        "parcel": {"owner_kind": "individual"}, "block_reason": None, "flood": {"status": "clear"}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [sold_row(1, 183.0), sold_row(2, 190.0), sold_row(3, 200.0)]}, calls)
    counts = fls.refill(NOON, live=False)
    assert (counts["appended"], counts["retail"], counts["needs_comps"], counts["not_viable"], counts["arv_comps"]) == (1, 1, 1, 0, 1), counts
    assert (counts["sold_pulls"], counts["sold_neighbor_pulls"], counts["sold_cache_hits"]) == (1, 0, 0) and len(calls) == 1
    assert enriched == ["123 Example St", "789 Test Rd"]                                         # the retail house cost no lookup
    [item] = na.load_queue()
    assert item["street"] == "123 Example St" and not {"arv_verified", "comps", "operator_verified", "arv"} & set(item)
    uw = item["underwriting"]
    assert uw["arv_source"] == "renovated_comps" and uw["arv"] == 228_000.0 and uw["avm_as_is"] == 150_000 and len(uw["arv_nearest_comps"]) == 3
    assert na.refusal(item, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON) is None
    line = fls._flat(counts, None)
    assert "retail=1" in line and "sold_pulls=1" in line and "arv_comps=1" in line and "@" not in line


def test_the_refill_tells_the_comps_where_its_listings_sit(env, monkeypatch):
    """A house its own ZIP leaves thin borrows a neighbouring ZIP only because the refill reported where its listings sit."""
    fls = env.fls
    thin = _cand()                                                                                 # 45205: no sold rows at all
    other = _cand(street="456 Sample Ave", agent_email="two@example-realty.com", listing_id="L2", zip="45211", lat=LAT0 + 0.8 / MI_PER_DEG)
    _mock_sources(env, monkeypatch, [thin, other])
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [], "45211": [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)]}, calls)
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["needs_comps"], counts["arv_comps"], counts["sold_neighbor_pulls"], counts["sold_pulls"]) == (0, 2, 1, 2), counts
    assert [c[0] for c in calls] == ["45205", "45211"]


# the 2026-12-02 review of the comps ARV: each test below failed on the code it was written against
MULTI_WORDS = ["Side-by-side double, each side 2 bed 1 bath, both sides rented.", "Multi-family up/down, each unit has its own furnace. Sold as-is.",
               "Up and down units with separate entrances, needs work.", "Two separate living units, live in one and rent the other, needs TLC.",
               "2 flat, upper unit vacant, sold as-is.", "Great double near campus, both sides leased."]
ONE_UNIT_WORDS = ["Three bedroom brick home with a double garage and two family rooms.", "New AC unit and both AC units serviced.",
                  "Double vanity in the primary bath, double oven.", "Storage unit in the basement.", "Half double in a quiet block, 2 bed 1 bath.",
                  "Double-hung windows, a double corner lot and a double-sized yard.", "Hardwoods up and down, original trim.",
                  "A single-family home on a lot zoned multi-family.", "Side-by-side refrigerator; two flat screen TVs convey."]


def test_a_double_or_a_two_flat_typed_single_family_is_two_units_and_never_priced_off_houses(env):
    fls = env.fls
    for text in MULTI_WORDS:
        assert fls.units_of({"property_type": "single_family", "description": text}) == 2, text
    for text in ONE_UNIT_WORDS:
        assert fls.units_of({"property_type": "single_family", "description": text}) == 1, text
    houses = [sold_row(i + 1, 150, sqft=2400) for i in range(3)]                                  # three 2,400 sq ft houses: $360,000
    for text in MULTI_WORDS:
        sold = FakeSold(houses)
        c = _cand(description=text, units=fls.units_of({"property_type": "single_family", "description": text}), sqft=2400, ask=200_000)
        assert fls._underwrite(c, {"parcel": {}, "flood": {"status": "clear"}}, sold=sold, today=TODAY) == ("needs_comps", None), text
        assert fls._underwrite({**c, "units": 1}, {"parcel": {}}, sold=sold, today=TODAY) == ("needs_comps", None), text   # the words win
        assert sold.calls == [], text
    for parcel in ({"class_code": "520"}, {"class_code": "530"}, {"class_code": 521}, {"class_code": "401"},
                   {"land_use": "TWO-FAMILY DWLG"}, {"land_use": "Res 2 fam dwelling platted lot"}):           # the county's own record
        sold = FakeSold(houses)
        assert fls._underwrite(_cand(sqft=2400, ask=200_000), {"parcel": parcel}, sold=sold, today=TODAY) == ("needs_comps", None), parcel
        assert sold.calls == []
    verdict, uw = fls._underwrite(_cand(sqft=2400, ask=200_000), {"parcel": {"class_code": "510", "land_use": "ONE-FAMILY DWLG"},
                                                                  "flood": {"status": "clear"}}, sold=FakeSold(houses), today=TODAY)
    assert verdict in ("ok", "not_viable") and uw["arv"] == 360_000.0                           # a one-family record is priced as before
    double = sold_row(9, 150, sqft=2400, desc="Side-by-side double, both sides rented, fully renovated.")
    assert fls._slim_sold(double)["units"] == 2                                                  # nor is a double sale a house's comp
    kept, drops = fls.screen_comps(subject(sqft=2400), houses + [double], today=TODAY)
    assert len(kept) == 3 and drops == {"unit_class": 1}


def test_a_mislabelled_duplex_in_a_refill_needs_comps_and_is_never_appended(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    desc = "Up and down units with separate entrances and separate furnaces, sold as-is, needs work."
    duplex = _cand(street="789 Test Rd", listing_id="L3", sqft=2400, ask=120_000, description=desc,
                   units=fls.units_of({"property_type": "single_family", "description": desc}))
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(duplex)] if key == "cincinnati" else [])
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {"owner_kind": "individual"}, "block_reason": None,
                                                                "flood": {"status": "clear"}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [sold_row(i + 1, 150.0, sqft=2400) for i in range(3)]}, calls)
    counts = fls.refill(NOON, live=False)
    assert (counts["appended"], counts["needs_comps"], counts["arv_comps"]) == (0, 1, 0) and calls == [] and na.load_queue() == []


def test_rows_cached_under_the_old_reading_are_never_reused(env, monkeypatch):
    """The cache key carries the reader's version: rows a pre-review run cached (a double read as one house, a fixer read as renovated) are
    never served to a later run, which pulls the ZIP again."""
    fls = env.fls
    stale = [dict(fls._slim_sold(sold_row(i + 1, 300, desc="Side-by-side double, both sides rented, fully renovated.")), units=1)
             for i in range(3)]
    fls._store("sold:v2:45205", stale, NOON)
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, calls)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] == 180_000.0 and (len(calls), sc.cache_hits) == (1, 0)


def test_renovated_resales_a_mile_off_never_value_a_pocket_that_sold_lower(env):
    fls = env.fls
    day = lambda i: (TODAY - timedelta(days=10 + i)).isoformat()                                 # noqa: E731
    local = [sold_row(i + 1, p, desc=PLAIN, miles=0.1 + 0.015 * i, sold=day(i)) for i, p in enumerate(range(50, 100, 2))]   # 25 sales,
    far = [sold_row(100 + i, 220, miles=0.9, sold=day(40 + i)) for i in range(3)]               # $50-98; 3 renovated at $220, 0.9 mi off
    res = fls.comps_arv(subject(ask=70_000), local + far, today=TODAY)
    assert (res["method"], res["radius"], res["arv"], res["caps"]) == ("renovated_comps", 1.0, 117_500.0, ["local_market"])
    verdict, uw = fls._underwrite(_cand(ask=70_000), {"parcel": {}, "flood": {"status": "clear"}}, sold=FakeSold(local + far), today=TODAY)
    assert verdict == "not_viable" and uw["arv"] == 117_500.0 and uw["arv_caps"] == ["local_market"]      # it was "ok" at $175,000
    pocket = [sold_row(200 + i, p, desc=PLAIN, miles=0.3, sold=day(60 + i)) for i, p in enumerate((60, 62, 64, 66, 68, 70))]
    reno_near = [sold_row(210, 150, miles=0.3, sold=day(70)), sold_row(211, 150, miles=0.35, sold=day(71))]
    held = fls.comps_arv(subject(), pocket + reno_near + [sold_row(212, 155, miles=0.8, sold=day(72))], today=TODAY)
    assert (held["radius"], held["arv"], held["caps"]) == (1.0, 180_000.0, [])     # never under the pocket's own renovated resales
    assert fls.comps_arv(subject(), reno3()[:2] + [sold_row(4, 155, miles=0.8)], today=TODAY)["arv"] == 180_000.0   # few local sales: no cap


def test_a_value_the_comps_put_at_two_and_a_half_asks_is_left_to_the_operator(env):
    fls = env.fls
    assert fls.comps_arv(subject(ask=60_000), reno3(), today=TODAY)["caps"] == ["ask_multiple"]      # $180,000 of comps, a $60,000 ask
    sold = FakeSold(reno3())
    assert fls._underwrite(_cand(ask=60_000), {"parcel": {}, "flood": {"status": "clear"}}, sold=sold, today=TODAY) == ("needs_comps", None)
    assert len(sold.calls) == 1


def test_new_builds_stay_out_of_the_renovated_pool_when_a_year_is_missing(env):
    fls = env.fls
    brand_new = "Brand new home! Open floor plan, quartz counters, 2 car garage."
    builds = [sold_row(i + 1, 230, desc=brand_new, year=2025) for i in range(3)]
    olds = [sold_row(10 + i, 150, year=1925) for i in range(3)]
    for subj, rows in ((subject(year_built=1950), builds + olds), (subject(year_built=None), builds + olds),
                       (subject(year_built=1950), [dict(r, year_built=None) for r in builds] + olds)):
        res = fls.comps_arv(subj, rows, today=TODAY)
        assert (res["arv"], res["drops"].get("new_construction")) == (180_000.0, 3), (subj["year_built"], rows[0]["year_built"])
    unworded = [sold_row(20 + i, 230, year=2024) for i in range(3)]                             # no new-build words: the year alone tells
    res = fls.comps_arv(subject(year_built=None), unworded + olds, today=TODAY)
    assert (res["arv"], res["drops"]["new_construction"]) == (180_000.0, 3)
    assert not fls._slim_sold(sold_row(30, desc="Fully renovated, brand new home warranty included."))["new_build"]


def test_failed_cut_short_and_skipped_sold_pulls_are_counted_never_read_as_a_thin_market(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    _mock_sources(env, monkeypatch, CANDS)
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: (_ for _ in ()).throw(TypeError("'NoneType' object is not subscriptable")))
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["needs_comps"], counts["sold_pulls"], counts["sold_failed"], counts["sold_fail_kinds"]) == (3, 1, 1, "TypeError"), counts
    line = fls._flat(counts, None)
    assert "sold_failed=1" in line and "sold_fail_kinds=TypeError" in line and "subscriptable" not in line and "@" not in line
    fls.reset_run_state()
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: (_ for _ in ()).throw(
        hh.ProviderError("HTTPStatusError: HTTP 503 from https://www.realtor.com/frontdoor/graphql")))
    assert sc.rows("45205") == [] and sc.failed == {"HTTPStatusError": 1}                         # the kind homeharvest_provider wrapped

    def cut(z, days, limit):
        raise fls.SoldPullIncomplete([dict(r) for r in reno3()], "page 2 of the sold search failed (NetworkError)", kind="NetworkError")
    monkeypatch.setattr(fls, "_fetch_sold", cut)
    assert len(sc.rows("45211")) == 3 and (sc.incomplete, sc.incomplete_kinds) == (1, {"NetworkError": 1})
    fls.reset_run_state()                                       # a homeharvest without `offset`: every page 2 fails before it is asked
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)

    def no_offset(**kw):
        if "offset" in kw:
            raise hh.ProviderError("TypeError: scrape_property() got an unexpected keyword argument 'offset'")
        return [_hh_raw(i, price=150_000 + i) for i in range(kw["limit"])]
    monkeypatch.setattr(hh, "_scrape", no_offset)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    assert [len(sc.rows(z)) for z in ("45205", "45211", "45214")] == [200, 200, 200]           # page 1 serves each run, visibly cut
    assert (sc.pulls, sc.incomplete, sc.incomplete_kinds) == (3, 3, {"TypeError": 3}) and not fls.provider_blocked()   # never a stop
    fls.reset_run_state()
    monkeypatch.setattr(fls, "SOLD_PULLS_PER_RUN", 1)
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, [])
    far_zip = [_cand(), _cand(street="456 Sample Ave", zip="45211", agent_email="two@example-realty.com", listing_id="L2")]
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(c) for c in far_zip] if key == "cincinnati" else [])
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["sold_pulls"], counts["sold_skipped"], counts["sold_skip_kinds"], counts["sold_failed"]) == (1, 1, "cap", 0), counts
    assert "sold_fail_kinds" not in counts


NOT_DONE = ["Far from move-in ready, but the brick and the roof are solid.", "Nowhere near turnkey. Three bedrooms, full basement.",
            "Anything but move-in ready; priced accordingly.", "This one won't be move-in ready without a new furnace.",
            "It doesn't qualify as turnkey, but the bones are good.", "Could easily be move-in ready with paint and carpet.",
            "This house must be fully renovated.", "Has to be completely remodeled.", "Should be fully updated by the next owner.",
            "Calls for a full renovation.", "Will be move-in ready once the furnace is replaced.",
            "Move-in ready once the new furnace goes in.", "Will be fully renovated by the seller before closing.",
            "Recently updated roof and furnace. The interior is original.", "The roof is new and the furnace was recently updated.",
            "Not move-in ready, but the kitchen was fully renovated in 2010.",
            "Needs paint, carpet and a furnace to be move-in ready.", "Full rehab.", "Full rehab needed.", "Full rehab opportunity!",
            "With a full remodel you could double the value."]
DONE = ["Full rehab completed! New kitchen, baths, roof and furnace.", "Gorgeous full rehab, move-in ready!",
        "Total rehab 2026: new everything, move-in ready.", "Complete rehab with new everything.", "Gut renovated three bedroom, turnkey.",
        "Charming bungalow with a fully renovated kitchen and new baths.", "Spacious colonial with a completely remodeled interior.",
        "Brick home after a full renovation in 2025.", "Don't miss this fully renovated home!", "You will be impressed by this fully renovated home.",
        "This is sure to be your favorite fully renovated home.", "This must be the most move-in ready home on the block.",
        "Won't last long! Fully renovated.", "Needs nothing - fully renovated top to bottom.",      # a dash ends the clause
        "Anything but ordinary - fully renovated top to bottom."]


def test_needs_work_wording_never_reads_finished_and_finished_flip_wording_always_does(env):
    fls = env.fls
    for text in NOT_DONE:
        assert fls.finished_wording(text) is None and not fls.subject_reads_retail(text), text
    for text in DONE:
        assert fls.finished_wording(text) is not None and fls.subject_reads_retail(text), text
    must = [sold_row(10 + i, 90, desc="This house must be fully renovated.") for i in range(4)]
    assert fls.comps_arv(subject(), reno3(175) + must, today=TODAY)["arv"] == 210_000.0          # the fixers no longer drag it to $108,000
    flips = [sold_row(i + 1, 175, desc="Full rehab completed! New kitchen, baths, roof, move-in ready.") for i in range(3)]
    plain = [sold_row(10 + i, p, desc=PLAIN) for i, p in enumerate((60, 70, 80, 90, 100))]
    assert (fls.comps_arv(subject(), flips + plain, today=TODAY)["method"], fls.comps_arv(subject(), flips + plain, today=TODAY)["arv"]) \
        == ("renovated_comps", 210_000.0)                                                          # it was the 70th percentile, $105,500
    resold = {"sold_price": 200_000, "sold_date": "2026-10-01",
              "raw": {"property_history": [{"event_name": "Sold", "date": "2026-04-01", "price": 120_000}]}}
    assert fls.renovated_evidence({**resold, "description": "Needs a full rehab."}) is None     # a wholesale resale's history is no flip
    assert fls.renovated_evidence({**resold, "description": "Ready for a total renovation."}) is None
    assert fls.renovated_evidence({**resold, "description": "Full rehab completed in 2026."}) == "renovation words"


def test_the_mls_closings_alone_answer_only_when_five_survive_the_trim(env):
    fls = env.fls
    day = lambda i: (TODAY - timedelta(days=5 + i)).isoformat()                                  # noqa: E731
    mls = [sold_row(i + 1, p, desc=PLAIN, sold=day(i)) for i, p in enumerate((100, 105, 110, 115, 400))]
    public = [sold_row(20 + i, p, desc=None, mls=None, sold=day(20 + i)) for i, p in enumerate((100, 104, 108, 112, 116, 120))]
    four = fls.comps_arv(subject(), mls[:4] + public, today=TODAY)
    five = fls.comps_arv(subject(), mls + public, today=TODAY)                                     # one more closing, an outlier: it was None
    assert (five["method"], five["arv"], len(five["comps_used"])) == ("sold_comps_p70", 135_000.0, 10) and five["arv"] == four["arv"]


def test_one_houses_round_price_on_the_same_day_miles_away_is_no_package_deed(env):
    fls = env.fls
    day = (TODAY - timedelta(days=20)).isoformat()
    reno = [sold_row(1, 150, sold=(TODAY - timedelta(days=30)).isoformat()), sold_row(2, 155, sold=(TODAY - timedelta(days=31)).isoformat()),
            sold_row(3, price=180_000, sold=day)]
    elsewhere = sold_row(50, price=180_000, sold=day, miles=6.0, zip_="45211", desc=PLAIN)     # an MLS closing 6 mi off: same price, same day
    res = fls.comps_arv(subject(), reno + [elsewhere], today=TODAY)
    assert res["arv"] == 180_000.0 and "package_deed" not in res["drops"]                         # it was None: both read as one deed
    other_day = (TODAY - timedelta(days=21)).isoformat()                                         # a public-record deed's total on two parcels
    deed = [sold_row(60, price=120_000, sold=other_day, mls=None, desc=PLAIN), sold_row(61, price=120_000, sold=other_day, miles=6.0,
                                                                                      zip_="45211", mls=None, desc=PLAIN)]
    assert fls.comps_arv(subject(), reno + deed, today=TODAY)["drops"]["package_deed"] == 2       # is marked wherever its parcels sit


def test_a_429_stops_every_later_request_and_two_failures_in_a_row_stop_them_too(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    monkeypatch.setattr(hh, "_block", {"until": 0.0, "reason": None})
    houses = [("45205", "1 Test A St"), ("45211", "1 Test B St"), ("45214", "1 Test C St"), ("45216", "1 Test D St")]
    asked: list = []

    def failing(message):
        def fetch(z, days, limit):
            asked.append(z)
            raise hh.ProviderError(message)
        return fetch
    monkeypatch.setattr(fls, "_fetch_sold", failing("RateLimitError: Rate limited (429 Too Many Requests) after 5 retries."))
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    for z, street in houses:
        assert sc.value(subject(zip=z, street=street), "cincinnati", today=TODAY)["arv"] is None
    assert asked == ["45205"] and sc.failed == {"RateLimitError": 1} and sc.skipped == {"provider": 3}
    assert fls.provider_stop_code(fls.provider_blocked()) == "rate_limited" and not hh.blocked() and "provider_block" not in fls._run_state()
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda *a: (_ for _ in ()).throw(AssertionError("no listing pull after a 429")))
    assert fls.pull_listings("columbus") == []
    fls.reset_run_state()                                                                       # 5xx after homeharvest's retries: two, then stop
    asked.clear()
    monkeypatch.setattr(fls, "_fetch_sold", failing("HTTPStatusError: HTTP 503 from https://www.realtor.com/frontdoor/graphql"))
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    for z, street in houses:
        sc.value(subject(zip=z, street=street), "cincinnati", today=TODAY)
    assert asked == ["45205", "45211"] and sc.failed == {"HTTPStatusError": 2} and fls.provider_stop_code(fls.provider_blocked()) == "failing"
    fls.reset_run_state()                                                                       # an answer in between starts the count over
    answers = iter([RuntimeError("reset"), [], RuntimeError("reset"), []])

    def flaky(z, days, limit):
        got = next(answers)
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(fls, "_fetch_sold", flaky)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    for z, _street in houses:
        sc.rows(z)
    assert sc.pulls == 4 and not fls.provider_blocked()
    fls.reset_run_state()                                                                       # a 429 on page 2: page 1 serves this run only
    monkeypatch.setattr(fls, "_fetch_sold", env.real_fetch_sold)
    pages: list = []

    def scrape(**kw):
        pages.append((kw["location"], kw.get("offset")))
        if kw.get("offset") == 200:
            raise hh.ProviderError("RateLimitError: Rate limited (429 Too Many Requests) after 5 retries.")
        return [_hh_raw(i, price=180_000 + i) for i in range(kw["limit"])]
    monkeypatch.setattr(hh, "_scrape", scrape)
    sc = fls.SoldComps(NOON, markets=_markets(fls))
    assert len(sc.rows("45205")) == 200 and sc.rows("45211") == [] and pages == [("45205", None), ("45205", 200)]
    assert sc.incomplete_kinds == {"RateLimitError": 1} and fls.provider_stop_code(fls.provider_blocked()) == "rate_limited"
    assert fls._cached(fls.SOLD_CACHE_KEY + "45205", NOON) is None
    fls.reset_run_state()                                                                       # a 429 on a listing pull stops every later market
    listed: list = []
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda z, lo, hi, limit: listed.append(z) or (_ for _ in ()).throw(
        hh.ProviderError("RateLimitError: Rate limited (429 Too Many Requests) after 5 retries.")))
    assert fls.pull_listings("cincinnati") == [] and fls.pull_listings("columbus") == [] and len(listed) == 1


def test_a_refill_against_a_failing_provider_stops_after_two_sold_pulls_and_says_so(env, monkeypatch):
    fls = env.fls
    from engine import homeharvest_provider as hh
    cands = [_cand(street=f"{i} Test St", zip=z, agent_email=f"agent{i}@example-realty.com", listing_id=f"L{i}")
             for i, z in enumerate(("45205", "45211", "45214", "45216"), start=1)]
    _mock_sources(env, monkeypatch, cands)
    asked: list = []
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: asked.append(z) or (_ for _ in ()).throw(
        hh.ProviderError("HTTPStatusError: HTTP 503 from https://www.realtor.com/frontdoor/graphql")))
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["sold_pulls"], counts["sold_failed"], counts["sold_neighbor_pulls"], counts["provider"]) == (2, 2, 0, "failing"), counts
    assert (counts["sold_skipped"], counts["sold_skip_kinds"], counts["sold_fail_kinds"], counts["needs_comps"]) == (2, "provider", "HTTPStatusError", 4)
    assert asked == ["45205", "45211"] and "provider=failing" in fls._flat(counts, None)


def test_a_failed_own_zip_pull_asks_no_neighbour(env, monkeypatch):
    """A failed pull says nothing about the ZIP: the neighbours are pulled only for a house its own ZIP was READ for and left thin."""
    fls = env.fls
    asked: list = []

    def fetch(z, days, limit):
        asked.append(z)
        if z == "45205":
            raise RuntimeError("connection reset")
        return [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)]
    monkeypatch.setattr(fls, "_fetch_sold", fetch)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    sc.note_points([{"zip": "45211", "lat": LAT0 + 0.8 / MI_PER_DEG, "lon": LON0}])
    assert sc.value(subject(), "cincinnati", today=TODAY)["arv"] is None and asked == ["45205"] and sc.neighbor_pulls == 0


def test_rows_already_on_hand_for_another_market_zip_are_used_without_a_pull(env, monkeypatch):
    """A house whose own ZIP sold nothing near it is valued from the market's other ZIPs already on hand (pulled this run for another
    house, or cached): no neighbour pull and no request at all for them."""
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [], "45211": [sold_row(20 + i, 150, zip_="45211", miles=0.6) for i in range(3)]}, calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))                       # no note_points: a neighbour pull is impossible
    first = sc.value(subject(zip="45211", street="456 Sample Ave", property_id="P-456", lat=LAT0 + 0.7 / MI_PER_DEG), "cincinnati",
                     today=TODAY)
    assert first["arv"] == 180_000.0 and [c[0] for c in calls] == ["45211"]
    res = sc.value(subject(), "cincinnati", today=TODAY)                              # its own ZIP: pulled, empty; 45211's rows are on hand
    assert res["arv"] == 180_000.0 and [c[0] for c in calls] == ["45211", "45205"] and sc.neighbor_pulls == 0


def test_an_empty_nearest_neighbour_does_not_end_the_search(env, monkeypatch):
    """The nearest neighbouring ZIP answering nothing is no reason to stop: the next one (still inside the per-house cap) is asked."""
    fls = env.fls
    calls: list = []
    _sold_stub(monkeypatch, fls, {"45205": [], "45216": [], "45214": [sold_row(30 + i, 150, zip_="45214", miles=0.6) for i in range(3)]},
               calls)
    sc = fls.SoldComps(NOON, dry=True, markets=_markets(fls))
    sc.note_points([{"zip": z, "lat": LAT0 + mi / MI_PER_DEG, "lon": LON0} for z, mi in (("45216", 0.7), ("45214", 0.9))])
    res = sc.value(subject(), "cincinnati", today=TODAY)
    assert res["arv"] == 180_000.0 and [c[0] for c in calls] == ["45205", "45216", "45214"] and sc.neighbor_pulls == 2


# =============================================================================================================================
# refill
# =============================================================================================================================
def _mock_sources(env, monkeypatch, cands):
    """Listings, enrichment, gate inputs and three renovated sold comps in 45205 ($150 per sq ft: a $180,000 ARV for 1,200 sq ft)."""
    fls = env.fls
    _sold_stub(monkeypatch, fls, {"45205": reno3()}, [])
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: [dict(c) for c in cands] if key == "cincinnati" else [])
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {"owner_kind": "individual", "market_value": 150_000}, "block_reason": None,
                                                                "fmr": {"rents": {"3": 1500}}, "flood": {"status": "clear"}, "velocity": {"haircut_pct": 0.0}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    seen_uw = []
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    monkeypatch.setattr(fls, "_dual_exit", lambda **kw: seen_uw.append(kw) or {"viable": True, "buyer_max": 120_000, "exit": "flip"})
    verdicts = {"agent@example-realty.com": fls.SAFE, "two@example-homes.com": fls.CATCH_ALL, "three@example-group.com": fls.INVALID}
    monkeypatch.setattr(fls, "verify_email", lambda e: verdicts.get(e, fls.FAIL_CLOSED))
    monkeypatch.setattr(fls, "listing_audit", lambda *a: (_ for _ in ()).throw(AssertionError("the listing already carries its evidence")))
    monkeypatch.setattr(fls, "listing_lookup", lambda *a: (_ for _ in ()).throw(AssertionError("the listing already carries its evidence")))
    monkeypatch.setattr(fls, "discover_email", lambda *a, **k: (_ for _ in ()).throw(AssertionError("every candidate has a listing e-mail")))
    # the contact lookup a catch-all / invalid listing address starts (2026-12-03): recorded, and it finds nothing unless a test says so
    env.lookups = []
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append((c["street"], kw)) or {
        "email": None, "verdict": None, "source": None, "evidence_url": None, "spent": {}, "checked": 0, "reasons": []})
    return seen_uw


CANDS = [_cand(agent_email="agent@example-realty.com"),
         _cand(street="456 Sample Ave", agent_email="two@example-homes.com", agent_phone="(513) 555-0102", listing_id="L2"),
         _cand(street="789 Test Rd", agent_email="three@example-group.com", agent_phone="(513) 555-0103", listing_id="L3")]


def test_a_dry_refill_counts_with_mocked_sources_and_writes_nothing(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    seen_uw = _mock_sources(env, monkeypatch, CANDS)
    counts = fls.refill(NOON, target_depth=40, max_new=15, live=False, dry=True)
    for k, v in {"eligible_before": 0, "sourced": 3, "enriched": 3, "blocked": 0, "not_viable": 0, "needs_comps": 0, "appended": 1, "sms_only": 1,
                 "quarantined": 1, "eligible_after": 1}.items():
        assert counts[k] == v, (k, counts)
    assert set(counts["budget"]) == {"hunter", "serper", "apify_usd"}
    assert seen_uw[0]["arv"] == 180_000 and seen_uw[0]["ask"] == 100_000 and seen_uw[0]["state"] == "OH" and seen_uw[0]["county"] == "Hamilton"
    assert all(kw["arv"] == 180_000 for kw in seen_uw)                         # the comps' after-repair value, never the 160,000 estimate
    assert seen_uw[0]["rehab"] >= 8_000 and seen_uw[0]["fmr_rents"] == {"3": 1500}
    assert (counts["arv_comps"], counts["sold_pulls"], counts["sold_cache_hits"], counts["retail"]) == (3, 1, 0, 0)
    assert not na.QUEUE_PATH.exists() and not fls.sms_queue_path().exists() and not fls.quarantine_path().exists()
    assert not fls.ledger_path().exists()                                       # the sold pull was used, never cached, by a dry run


def test_a_refill_appends_unheld_routes_texts_and_quarantine_and_never_twice(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, CANDS)
    counts = fls.refill(NOON, live=False)
    assert (counts["appended"], counts["sms_only"], counts["quarantined"], counts["eligible_after"]) == (1, 1, 1, 1)
    [item] = na.load_queue()
    assert item["street"] == "123 Example St" and item["held"] is False and item["email_verdict"] == "SAFE_TO_EMAIL"
    assert na.refusal(item, na.Context.build(na.load_state(), na.SentIndex(), check_dns=False), NOON) is None
    sms = json.loads(fls.sms_queue_path().read_text())["rows"]
    assert [r["street"] for r in sms] == ["456 Sample Ave"] and sms[0]["reason"] == "catch_all" and "456 Sample Ave" in sms[0]["text"]
    quarantine = json.loads(fls.quarantine_path().read_text())["rows"]
    assert [(r["to"], r["reason"]) for r in quarantine] == [("three@example-group.com", "invalid_email")]
    again = fls.refill(NOON, live=False)
    assert again["eligible_before"] == 1 and again["appended"] == 0 and again["duplicates"] == 3


def _found(email, verdict=None, **over):
    """A contact_enrichment answer (find_agent_contact's shape)."""
    from engine import free_lead_sourcing as fls
    res = {"email": email, "verdict": verdict or fls.SAFE, "source": "serper", "evidence_url": "https://example-homes.com/agents/test-agent",
           "spent": {"serper": 1, "hunter": 1}, "checked": 1, "reasons": []}
    res.update(over)
    return res


def test_a_catch_all_listing_address_gets_one_lookup_and_only_a_safe_answer_is_queued(env, monkeypatch):
    """The catch-all lever (2026-12-03): the listing's own address verifies catch-all, so the same agent's address is looked up OFF that
    domain (never the domain itself, never a bounced or stopped address); the SAFE webmail answer is queued with where it was found."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    st = na.load_state()
    st["do_not_contact"] = ["stopped@example-realty.com", "@example-stopco.com"]
    st["bounced"] = {"dead@example-realty.com": "2026-12-01"}
    na.atomic_write_json(na.STATE_PATH, st)
    _mock_sources(env, monkeypatch, CANDS[1:2])                                 # 456 Sample Ave: two@example-homes.com verifies catch-all
    dry = fls.refill(NOON, live=False, dry=True)
    assert env.lookups == [] and dry["contact_lookup_skipped_dry"] == 1 and dry["contact_lookups"] == 0 and dry["sms_only"] == 1
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append((c["street"], kw)) or _found("Test.Agent@gmail.com"))
    counts = fls.refill(NOON, live=False)
    assert (counts["contact_lookups"], counts["contact_found"], counts["contact_spent_serper"], counts["contact_spent_hunter"]) == (1, 1, 1, 1)
    assert (counts["appended"], counts["sms_only"], counts["quarantined"]) == (1, 0, 0), counts
    [(street, kw)] = env.lookups
    assert street == "456 Sample Ave" and kw["now"] == NOON
    assert {"example-homes.com", "stopped@example-realty.com", "example-stopco.com", "dead@example-realty.com"} <= set(kw["exclude"])
    assert "two@example-homes.com" not in kw["exclude"]                         # the domain covers it: catch-all is the domain's
    [item] = na.load_queue()
    assert item["to"] == "test.agent@gmail.com" and item["email_verdict"] == fls.SAFE and item["held"] is False
    assert (item["email_source"], item["email_evidence_url"], item["email_found_at"]) == (
        "serper", "https://example-homes.com/agents/test-agent", "2026-12-02T17:00:00Z")
    assert not fls.sms_queue_path().exists() and "@" not in fls._flat(counts, None)


def test_a_lookup_answer_that_is_not_safe_never_replaces_the_listings_own_routing(env, monkeypatch):
    """Catch-all, unverifiable, invalid or role answers are never used: the listing routes exactly as before (its own invalid address is
    quarantined, a catch-all one goes to texts). An invalid own address is excluded by itself (its domain may still hold the agent)."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, CANDS[1:])
    answers = {"456 Sample Ave": _found("test.agent@example-homes.com", fls.CATCH_ALL), "789 Test Rd": _found("info@example-group.com")}
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append((c["street"], kw)) or answers[c["street"]])
    counts = fls.refill(NOON, live=False)
    assert (counts["contact_lookups"], counts["contact_found"], counts["appended"], counts["sms_only"], counts["quarantined"]) == (2, 0, 0, 1, 1)
    ex = dict((s, kw["exclude"]) for s, kw in env.lookups)
    assert "example-homes.com" in ex["456 Sample Ave"] and "three@example-group.com" in ex["789 Test Rd"] and "example-group.com" not in ex["789 Test Rd"]
    [row] = json.loads(fls.quarantine_path().read_text())["rows"]
    assert row["to"] == "three@example-group.com" and row["reason"] == "invalid_email"
    [sms] = json.loads(fls.sms_queue_path().read_text())["rows"]
    assert sms["street"] == "456 Sample Ave" and sms["reason"] == "catch_all" and sms["email"] == "two@example-homes.com"


def test_a_found_address_already_queued_routes_as_before_and_a_stopped_spelling_stops_the_listing(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    st = na.load_state()
    st["do_not_contact"] = ["t.e.s.t.agent@gmail.com"]                         # Gmail ignores dots: the same person as testagent@gmail.com
    na.atomic_write_json(na.STATE_PATH, st)
    _mock_sources(env, monkeypatch, CANDS[1:2])
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("testagent@gmail.com"))
    counts = fls.refill(NOON, live=False, dry=False)
    assert (counts["stopped"], counts["sms_only"], counts["appended"], counts["contact_found"]) == (1, 0, 0, 0) and not fls.sms_queue_path().exists()
    queued = fls.build_deal_item({**_cand(street="9 Other St", agent_email="sam.tester@gmail.com"), "email_verdict": fls.SAFE}, source="t",
                                 id_prefix="FLS", now=NOON)
    fls.append_items([queued], queue="deals")
    # 2026-12-04 review (changed on purpose): the found address is already queued for another house, so this agent is being e-mailed; the
    # listing is a duplicate and gets NO hand-sent text on top of the e-mail (it used to fall back to its catch-all route: a text). Another
    # listing of the same agent is used: 456 Sample Ave's lookup stands for 14 days (lookup_memo), so it is not looked up again.
    _mock_sources(env, monkeypatch, [_cand(street="457 Sample Ave", agent_email="two@example-homes.com", agent_phone="(513) 555-0102",
                                           listing_id="L2b")])
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("sam.tester@gmail.com"))
    counts = fls.refill(NOON, live=False)
    assert (counts["contact_found"], counts["sms_only"], counts["appended"], counts["duplicates"]) == (0, 0, 0, 1)
    assert env.lookups == ["457 Sample Ave"] and not fls.sms_queue_path().exists()


def test_lookups_stop_at_the_per_refill_cap_the_deadline_and_never_run_for_a_team_name(env, monkeypatch):
    na, fls = env.na, env.fls
    cands = [_cand(street=f"{n} Sample Ave", agent_email=f"agent{n}@example-homes.com", agent_phone=f"(513) 555-01{n:02d}", listing_id=f"L{n}")
             for n in (11, 12, 13)]
    cands.append(_cand(street="14 Sample Ave", agent_email="team@example-homes.com", agent_name="The Sample Team", listing_id="L14",
                       agent_phone="(513) 555-0114"))
    cands.append(_cand(street="15 Sample Ave", agent_email="solo@example-homes.com", agent_name="Quinn", listing_id="L15",
                       agent_phone="(513) 555-0115"))
    _mock_sources(env, monkeypatch, cands)
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.CATCH_ALL)
    monkeypatch.setattr(fls, "contact_lookup_cap", lambda: 2)
    counts = fls.refill(NOON, live=False)
    assert counts["contact_lookups"] == 2 and counts["contact_lookup_skipped_cap"] == 1 and len(env.lookups) == 2
    assert {s for s, _kw in env.lookups} <= {"11 Sample Ave", "12 Sample Ave", "13 Sample Ave"}            # never the team, never "Quinn"
    # 2026-12-04: the listing past the cap is DEFERRED (held_back), never texted: a street in the text queue is never looked up again.
    # The two looked up (no SAFE answer) and the team / first-name-only agents (nobody to look up) are texted as before.
    assert counts["sms_only"] == 4 and counts["held_back"] == 1
    texted = {r["street"] for r in json.loads(fls.sms_queue_path().read_text())["rows"]}
    deferred = ({"11 Sample Ave", "12 Sample Ave", "13 Sample Ave"} - {s for s, _kw in env.lookups}).pop()
    assert deferred not in texted and {"14 Sample Ave", "15 Sample Ave"} <= texted
    env.lookups.clear()
    monkeypatch.setattr(fls, "contact_lookup_cap", lambda: 12)
    counts = fls.refill(NOON, live=False)                                                    # the next run looks the deferred one up
    assert [s for s, _kw in env.lookups] == [deferred] and counts["contact_lookups"] == 1 and counts["sms_only"] == 1
    env.lookups.clear()
    fls.sms_queue_path().unlink()
    counts = fls.refill(NOON, live=False, budget_seconds=90)                                 # under 120 s left: no lookup, none of the three texted
    assert env.lookups == [] and counts["contact_lookups"] == 0 and counts.get("contact_lookup_skipped_time") == 3
    assert counts["held_back"] == 3 and counts["sms_only"] == 2                              # only the team and the first-name-only agent
    assert fls._personal_name("Quinn Sample, REALTOR") and fls._personal_name("Quinn Sample - Example Realty")
    assert not fls._personal_name("The Sample Team") and not fls._personal_name("Quinn") and not fls._personal_name("Sample Realty Group")


def test_the_lookup_cap_is_the_policys_queue_knob(env, monkeypatch):
    from engine import quant_pricing as qp
    fls = env.fls
    monkeypatch.setattr(qp, "pilot_knob", lambda key, policy=None: {"queue.contact_lookups_per_refill": 7.0}[key])
    assert fls.contact_lookup_cap() == 7
    monkeypatch.setattr(qp, "pilot_knob", lambda key, policy=None: (_ for _ in ()).throw(KeyError(key)))
    assert fls.contact_lookup_cap() == fls.DEFAULT_CONTACT_LOOKUPS == 12


def test_an_agent_whose_phone_asked_us_to_stop_is_never_looked_up_e_mailed_or_texted(env, monkeypatch):
    """2026-12-04 review: a listing whose agent texted STOP (do_not_contact_phones) only had its phone blanked: the contact lookup still ran
    and its SAFE answer was cold-mailed at a newly found address. A stopped phone now stops the listing before any lookup, e-mail or text,
    whatever its own address verifies as (export_sms_pack.listing_check's SKIP_STOP: the importer's and enrich_buyers' rule)."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    na.suppress_global(na.load_state(), phones=["513.555.0101", "(513) 555-0102"], reason="stop_text", now=NOON)
    _mock_sources(env, monkeypatch, CANDS)      # 123 Example St: SAFE, 555-0101; 456 Sample Ave: catch-all, 555-0102; 789 Test Rd: 555-0103
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("test.agent@gmail.com"))
    counts = fls.refill(NOON, live=False)
    assert (counts["stopped"], counts["appended"], counts["sms_only"], counts["contact_lookups"]) == (2, 1, 0, 1), counts
    assert env.lookups == ["789 Test Rd"] and not fls.sms_queue_path().exists()                  # only the agent who never asked to stop
    assert [(i["street"], i["to"]) for i in na.load_queue()] == [("789 Test Rd", "test.agent@gmail.com")]


def test_an_address_the_verifier_cannot_answer_for_is_held_and_no_more_lookups_are_bought_that_run(env, monkeypatch):
    """2026-12-04 review: UNVERIFIED_FAIL_CLOSED means no verifier provider answered (out of credit, unfunded, unreachable). A listing whose
    own address got it bought a lookup whose finds could not be verified either, then went to texts for good. Now that listing is held for
    a later run (no lookup, text or quarantine, nothing written), and once the verifier failed in a run (on a listing's address or on what
    a lookup found) no further lookup of that run is bought; the lookup that met the failure is tried again the next day, not in 14."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    real_verify = fls.verify_email
    held = _cand(street="1 Down St", agent_email="agent1@example-down.com", agent_phone="(513) 555-0121", listing_id="D1")
    _mock_sources(env, monkeypatch, [held, CANDS[1]])         # agent1@example-down.com: no verdict from the stand-in -> FAIL_CLOSED
    monkeypatch.setattr(fls, "rank_candidates", lambda cs, **kw: list(cs))
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("test.agent@gmail.com"))
    counts = fls.refill(NOON, live=False)
    # 2026-12-04: the catch-all listing whose lookup the down verifier skipped is held for a later run too (no text): a street in the text
    # queue is never looked up again, so texting it now would cost the agent their e-mail lookup for good.
    assert (counts["verifier_unavailable"], counts["contact_lookups"], counts.get("contact_lookup_skipped_verifier"), counts["sms_only"],
            counts["quarantined"], counts["appended"]) == (2, 0, 1, 0, 0, 0), counts
    assert env.lookups == [] and fls.lookup_memo(held, NOON) is None and not fls.quarantine_path().exists()
    assert not fls.sms_queue_path().exists()
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)                                # the verifier is back: both held houses go
    assert fls.refill(NOON, live=False)["appended"] == 2 and [i["street"] for i in na.load_queue()] == ["1 Down St", "456 Sample Ave"]
    # the verifier fails on what a lookup found: that lookup stands a day, and the run's next listing is not looked up at all
    nophone = _cand(street="3 Nophone St", agent_email="three@example-homes.com", agent_phone=None, listing_id="N3")
    _mock_sources(env, monkeypatch, [nophone, _cand(street="4 Phone St", agent_email="four@example-homes.com", agent_phone="(513) 555-0124",
                                                    listing_id="N4")])
    monkeypatch.setattr(fls, "_verify_patiently", lambda ev, email, cache: {"verdict": fls.FAIL_CLOSED})   # no provider answers
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.CATCH_ALL if e.endswith("@example-homes.com") else real_verify(e))

    def lookup(c, **kw):
        env.lookups.append(c["street"])
        return _found("found.agent@example-mail.com", fls.verify_email("found.agent@example-mail.com"), spent={"serper": 1})
    monkeypatch.setattr(fls, "find_agent_contact", lookup)
    before = fls.verifier_fail_count()
    counts = fls.refill(NOON, live=False)
    assert fls.verifier_fail_count() == before + 1 and env.lookups == ["3 Nophone St"]
    assert (counts["contact_lookups"], counts["contact_lookup_skipped_verifier"], counts["unverified"], counts["sms_only"]) == (1, 1, 1, 0)
    assert counts["verifier_unavailable"] == 1                                                   # 4 Phone St: held, not texted
    assert fls.lookup_memo(nophone, NOON) == {"outcome": "none", "retry_days": 1}
    assert fls.lookup_memo(nophone, NOON + timedelta(days=1, minutes=1)) is None                 # asked again the next day


def test_a_lookup_is_remembered_so_later_refills_neither_repeat_it_nor_pay_for_it_again(env, monkeypatch):
    """2026-12-04 review: a listing whose lookup routed nowhere that lasts (no phone, a text the state gate refused, held back) came back on
    every refill and was looked up again, its failed pages paid for again. Each lookup is now remembered in the ledger: one that found no
    SAFE address stands 14 days (a day when it could not fully ask), and a SAFE address it found is used again, verified again, with no new
    lookup and its first finding's provenance. A dry run reads the record and writes none."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    nophone = _cand(street="456 Sample Ave", agent_email="two@example-homes.com", agent_phone=None, listing_id="L2")
    _mock_sources(env, monkeypatch, [nophone])
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found(
        None, fls.CATCH_ALL, spent={"serper": 1, "jina": 1, "firecrawl": 1}, reasons=["page_unavailable"]))
    assert fls.refill(NOON, live=False, dry=True)["contact_lookup_skipped_dry"] == 1 and fls.lookup_memo(nophone, NOON) is None
    first = fls.refill(NOON, live=False)
    assert (first["contact_lookups"], first["unverified"], first["contact_spent_jina"], first["contact_spent_firecrawl"]) == (1, 1, 1, 1)
    assert fls.lookup_memo(nophone, NOON) == {"outcome": "none", "retry_days": 14}
    again = fls.refill(NOON + timedelta(hours=3), live=False)
    assert env.lookups == ["456 Sample Ave"] and (again["contact_lookup_skipped_recent"], again["contact_lookups"]) == (1, 0)
    assert not any(k.startswith("contact_spent_") for k in again) and again["unverified"] == 1
    assert fls.refill(NOON + timedelta(days=15), live=False)["contact_lookups"] == 1 and len(env.lookups) == 2   # 14 days on: asked again
    assert fls.lookup_retry_days({"spent": {"serper": 1}, "reasons": ["page_unavailable", "robots_refused", "page_cap", "page_error"]}) == 14
    assert fls.lookup_retry_days({"spent": {}, "reasons": ["no_candidates"]}) == 14
    for r in ("serper_cap", "hunter_no_credits", "jina_stopped", "tavily_no_key", "firecrawl_error", "out_of_time", "jina_token_cap",
              "error:TypeError"):
        assert fls.lookup_retry_days({"spent": {"serper": 1}, "reasons": [r]}) == 1, r
    assert fls.lookup_retry_days({"spent": {"serper": 1}, "reasons": []}, verifier_failed=True) == 1
    # a SAFE address found for a house that was then held back (its listing record could not be read): used again, not looked up again
    thin = _cand(street="789 Test Rd", agent_email="three@example-group.com", agent_phone="(513) 555-0103", listing_id="L3", raw=None,
                 office=None, broker=None)
    _mock_sources(env, monkeypatch, [thin])
    monkeypatch.setattr(fls, "verify_email", lambda e: {"three@example-group.com": fls.INVALID, "test.agent@gmail.com": fls.SAFE}.get(e, fls.FAIL_CLOSED))
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("test.agent@gmail.com"))
    answer = {"status": "error", "audit": None, "error": "NetworkError", "matched": None}
    monkeypatch.setattr(fls, "listing_lookup", lambda *a: dict(answer))
    counts = fls.refill(NOON, live=False)
    assert (counts["held_back"], counts["contact_lookups"], counts["contact_found"]) == (1, 1, 1) and env.lookups == ["789 Test Rd"]
    assert fls.lookup_memo(thin, NOON)["email"] == "test.agent@gmail.com"
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.INVALID if e == "three@example-group.com" else fls.FAIL_CLOSED)   # verifier out
    counts = fls.refill(NOON + timedelta(hours=1), live=False)
    assert (counts["verifier_unavailable"], counts["quarantined"], counts["contact_lookups"]) == (1, 0, 0)   # held: never quarantined on
    assert not fls.quarantine_path().exists()                                                  # its own invalid address for a non-answer
    monkeypatch.setattr(fls, "verify_email", lambda e: {"three@example-group.com": fls.INVALID, "test.agent@gmail.com": fls.SAFE}.get(e, fls.FAIL_CLOSED))
    answer.update(status="ok", audit={"office": {"name": "Example Realty", "email": "office@example-realty.com"}, "broker": {"name": "Example Realty"},
                                      "raw": _cand()["raw"], "listing": {}}, matched={"city": "Cincinnati", "state": "OH", "zip": "45205"})
    counts = fls.refill(NOON + timedelta(hours=3), live=False)
    assert (counts["appended"], counts["contact_lookups"], counts["contact_lookup_reused"], counts["contact_found"]) == (1, 0, 1, 0)
    [item] = na.load_queue()
    assert (item["to"], item["email_source"], item["email_found_at"]) == ("test.agent@gmail.com", "serper", "2026-12-02T17:00:00Z")
    assert env.lookups == ["789 Test Rd"] and "@" not in fls._flat(counts, None)


def test_the_refills_lookups_spend_a_daily_share_of_each_search_budget_and_leave_a_reserve(env, monkeypatch):
    """2026-12-04 review: the hourly watch could spend a month's Hunter / Serper / Tavily / Jina / Firecrawl calls in the first days, leaving
    the importer's waterfall and the weekly buyer enrichment nothing. Inside the refill's lookups (refill_pacing) each of those providers
    gets what is left of 70% of its monthly cap, spread over the days left (30% stays for the others); outside it only the month's cap
    holds, and other providers (the verifiers) are never paced."""
    fls = env.fls
    assert fls.days_left_in_month(NOON) == 30 and fls.days_left_in_month(datetime(2026, 12, 31, 18, 0, tzinfo=ET)) == 1
    assert fls.refill_allows(0, 0, 6, 300, 30) and not fls.refill_allows(0, 0, 7, 300, 30)        # 210 / 30 = 7 a day
    assert not fls.refill_allows(210, 0, 0, 300, 30) and not fls.refill_allows(210, 10, 0, 300, 30)   # never into the 30% reserve
    assert fls.refill_allows(50, 10, 16, 300, 10) and not fls.refill_allows(50, 10, 17, 300, 10)  # (210 - 40 before today) / 10 days
    with fls.refill_pacing() as refused:
        got = [fls.claim("serper", 300, NOON) for _ in range(9)]
        assert all(fls.claim("millionverifier", 300, NOON) for _ in range(20))
    assert got == [True] * 7 + [False] * 2 and refused == {"serper": 2} and fls.used("serper", NOON) == 7
    assert all(fls.claim("serper", 300, NOON) for _ in range(5)) and fls.used("serper", NOON) == 12   # the importer: the month's cap only
    with fls.refill_pacing():
        assert not fls.claim("serper", 300, NOON)                                                 # the others' calls count for today too
        assert fls.claim("serper", 300, NOON + timedelta(days=1))                                 # a new day, a new share
    assert all(fls.claim("tavily", 300, NOON) for _ in range(60))                                 # the importer spends first today ...
    with fls.refill_pacing():
        assert [fls.claim("tavily", 300, NOON) for _ in range(8)] == [True] * 7 + [False]          # ... today's refill share is unchanged
    # the refill's own lookups run inside it
    na = env.na
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, CANDS[1:2])
    claimed: list[bool] = []
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: claimed.extend(fls.claim("hunter", 45, NOON) for _ in range(3)) or _found(
        None, fls.CATCH_ALL, spent={"hunter": 2}, reasons=["hunter_cap"]))
    counts = fls.refill(NOON, live=False)
    assert claimed == [True, True, False] and counts["contact_paced_hunter"] == 1 and counts["contact_spent_hunter"] == 2   # 31.5 / 30 -> 2
    assert fls.lookup_memo(CANDS[1], NOON) == {"outcome": "none", "retry_days": 1}               # a paced step: asked again tomorrow
    assert fls.claim("hunter", 45, NOON) and fls.used("hunter", NOON) == 3                       # outside the refill: the month's cap only


def test_a_refill_starts_no_lookup_while_the_verifier_breaker_is_open_and_texts_nobody(env, monkeypatch):
    """2026-12-04: fls.verifier_down() (VERIFIER_DOWN_AFTER live verifications in a row failed closed in this process) holds a catch-all
    listing for a later run before any lookup is bought, and it is not texted either (a texted street is never looked up again)."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, [CANDS[1]])                    # 456 Sample Ave: a catch-all own address and a phone
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("test.agent@gmail.com"))
    monkeypatch.setattr(fls, "_VERIFY_STREAK", fls.VERIFIER_DOWN_AFTER)
    counts = fls.refill(NOON, live=False)
    assert env.lookups == [] and (counts["verifier_unavailable"], counts["contact_lookup_skipped_verifier"], counts["sms_only"]) == (1, 1, 0)
    assert not fls.sms_queue_path().exists() and fls.lookup_memo(CANDS[1], NOON) is None
    monkeypatch.setattr(fls, "_VERIFY_STREAK", 0)                    # the verifier answers again: the next run looks it up
    counts = fls.refill(NOON, live=False)
    assert env.lookups == ["456 Sample Ave"] and counts["contact_lookups"] == 1


def test_nobody_is_texted_while_the_same_agent_is_being_e_mailed(env, monkeypatch):
    """2026-12-04 review: two catch-all listings of one agent in one refill. The first got the found SAFE address and was queued; the
    second's lookup found the same address (a duplicate), fell back to its catch-all route and became a hand-sent text to the agent who
    had just been cold-e-mailed. Now a found address already queued or sent ends the listing as a duplicate (no text, no second e-mail);
    a listing whose lookup is skipped never texts an agent that this run, or a queued found address, moved to e-mail; and that agent's
    pending texts are marked upgraded."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    fls.sms_queue_add([{"kind": "listing", "phone": "(513) 555-0102", "email": "two@example-homes.com", "street": "1 Earlier St",
                        "city": "Cincinnati", "state": "OH", "zip": "45205", "agent_name": "Test Agent",
                        "text": "Hi Test, is 1 Earlier St still available?", "added": "2026-12-01T15:00:00Z"}])
    same = {"agent_email": "two@example-homes.com", "agent_phone": "(513) 555-0102"}
    cands = [_cand(street=f"45{n} Sample Ave", listing_id=f"S{n}", **same) for n in (6, 7)]
    cands.append(_cand(street="458 Sample Ave", listing_id="S8", agent_email="two@example-homes.com", agent_phone="(513) 555-0108"))  # 2nd phone
    cands.append(_cand(street="459 Sample Ave", listing_id="S9", **same))                      # its lookup: past the per-run cap
    _mock_sources(env, monkeypatch, cands)
    monkeypatch.setattr(fls, "rank_candidates", lambda cs, **kw: list(cs))
    monkeypatch.setattr(fls, "contact_lookup_cap", lambda: 3)
    monkeypatch.setattr(fls, "find_agent_contact", lambda c, **kw: env.lookups.append(c["street"]) or _found("test.agent@gmail.com"))
    counts = fls.refill(NOON, live=False)
    # 2026-12-04: once 456's lookup moved the agent (phone 555-0102) to e-mail, 457 and 459 are duplicates before any lookup is bought;
    # 458 (another phone, same catch-all address) is looked up and finds the address already queued: a duplicate too.
    assert (counts["appended"], counts["sms_only"], counts["duplicates"], counts["contact_lookups"], counts["sms_upgraded"]) == (1, 0, 3, 2, 1)
    assert sorted(s for s in env.lookups) == ["456 Sample Ave", "458 Sample Ave"]
    assert not counts.get("contact_lookup_skipped_cap") and [(i["street"], i["to"]) for i in na.load_queue()] == [("456 Sample Ave", "test.agent@gmail.com")]
    assert [(r["street"], r.get("status")) for r in json.loads(fls.sms_queue_path().read_text())["rows"]] == [("1 Earlier St", "upgraded")]
    # a later refill: another listing of that agent: a duplicate before any lookup, whatever the cap, and still no text
    _mock_sources(env, monkeypatch, [_cand(street="460 Sample Ave", listing_id="S10", **same)])
    monkeypatch.setattr(fls, "contact_lookup_cap", lambda: 0)
    env.lookups.clear()
    counts = fls.refill(NOON, live=False)
    assert (counts["duplicates"], counts["sms_only"], counts.get("contact_lookup_skipped_cap")) == (1, 0, None) and env.lookups == []
    assert len(json.loads(fls.sms_queue_path().read_text())["rows"]) == 1


def test_the_sms_queue_takes_no_text_for_an_agent_a_found_address_moved_to_e_mail(env):
    """2026-12-04 review (the importer's side of it): the research-pack import queued a found address for one listing of an agent, then its
    texts step queued a hand-sent text for that agent's other listing. sms_queue_add itself now refuses a phone whose agent a found address
    moved to e-mail (a deal-queue item with email_source), whoever calls it; an agent e-mailed at a listing's own address is as before."""
    fls = env.fls
    found = fls.build_deal_item({**_cand(street="9 Other St", agent_email="sam.tester@gmail.com", agent_phone="(513) 555-0131"),
                                 "email_verdict": fls.SAFE, "email_source": "serper"}, source="t", id_prefix="FLS", now=NOON)
    plain = fls.build_deal_item({**_cand(street="10 Other St", agent_email="pat.tester@example-mail.com", agent_phone="(513) 555-0132"),
                                 "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=NOON)
    fls.append_items([found, plain], queue="deals")
    assert fls.found_address_phones() == {"5135550131"}
    res = fls.sms_queue_add([{"phone": "513.555.0131", "street": "11 Other St", "text": "t"}, {"phone": "(513) 555-0132", "street": "12 Other St", "text": "t"}])
    assert res == {"added": 1, "skipped_stop": 0, "skipped_dupes": 0, "skipped_invalid": 0, "skipped_emailed": 1}
    assert [r["phone10"] for r in fls.sms_queue_rows()] == ["5135550132"]


def test_an_upgrade_by_street_never_marks_another_citys_text_for_the_same_street(env):
    """2026-12-04 review: sms_queue_mark_upgraded matched the normalized street alone, so the importer's waterfall upgrade of "1234 Sample St"
    in Columbus marked a different agent's pending text for "1234 Sample St" in Cleveland: gone from every digest and, its street seen, never
    sourced again. A street now names a house only at its place: the place given, else the place of the contact's own rows there."""
    fls = env.fls
    base = {"kind": "listing", "state": "OH", "text": "Hi, is it still available?", "added": "2026-12-01T15:00:00Z"}
    fls.sms_queue_add([{**base, "phone": "(614) 555-0110", "email": "old@example-cbus.com", "street": "1234 Sample St", "city": "Columbus",
                        "zip": "43206"},
                       {**base, "phone": "(216) 555-0111", "email": "other@example-cle.com", "street": "1234 Sample St", "city": "Cleveland",
                        "zip": "44102"},
                       {**base, "phone": "(614) 555-0112", "street": "1234 Sample Street", "city": "Columbus", "zip": "43206"}])

    def status() -> dict:
        return {r["phone10"]: r.get("status") for r in json.loads(fls.sms_queue_path().read_text())["rows"]}
    kw = {"phone": "614.555.0110", "email": "old@example-cbus.com", "street": "1234 Sample St"}     # scripts/import_research_pack.py's call
    assert fls.sms_queue_mark_upgraded(**kw, dry=True) == 2
    assert fls.sms_queue_mark_upgraded(**kw, now=NOON) == 2 and status() == {"6145550110": "upgraded", "6145550112": "upgraded",
                                                                             "2165550111": None}
    assert fls.sms_queue_mark_upgraded(phone="(513) 555-0199", street="1234 Sample St") == 0       # no row of that contact there: no place
    assert fls.sms_queue_mark_upgraded(street="1234 Sample St", zip_code="45205") == 0              # the refill's call: another ZIP, never
    assert fls.sms_queue_mark_upgraded(street="1234 Sample St", city="Cleveland", state="OH", dry=True) == 1
    assert fls.sms_queue_mark_upgraded(street="1234 Sample St", zip_code="44102") == 1 and status()["2165550111"] == "upgraded"
    assert fls.same_place(("43206", "columbus", "OH"), ("", "columbus", "")) and not fls.same_place(("", "columbus", "OH"), ("", "cleveland", "OH"))
    assert not fls.same_place(("43206", "", ""), ("44102", "columbus", "OH")) and fls.same_place(("", "", ""), ("44102", "cleveland", "OH"))


EARLY = datetime(2026, 12, 2, 6, 0, tzinfo=ET)          # before the 8:30 AM window: refusal() stops at the time of day, before its gate


def _stale(**over):
    """A listing whose agent writes from a custom domain that matches neither the office's domain nor its name: the gate's stale brokerage."""
    return _cand(street="456 Sample Ave", agent_email="agent@example-agentsite.com", listing_id="L2",
                 office={"name": "Other Brokerage Group", "email": "office@example-other.com"}, broker={"name": "Other Brokerage Group"}, **over)


def test_before_the_window_the_refill_still_runs_the_pre_send_gate(env, monkeypatch):
    """refusal() returns the time-of-day hold BEFORE its pre-send gate, and the refill hook runs at night: a listing the gate refuses
    (stale brokerage) is never appended as eligible at 6 AM; a listing the gate passes still is (it waits for the window)."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    _mock_sources(env, monkeypatch, [_cand(), _stale()])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    ctx = na.Context.build(na.load_state(), na.SentIndex(), check_dns=False)
    stale_item = fls.build_deal_item({**_stale(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=EARLY)
    shaped = fls.check_items([stale_item], track="deals")[0][0]
    assert na.refusal(shaped, ctx, EARLY)[1].startswith("OH recipients wait until")         # the hold the sender gives first
    assert fls.gated_refusal(shaped, ctx, EARLY)[0] == "permanent" and "[stale_brokerage]" in fls.gated_refusal(shaped, ctx, EARLY)[1]
    counts = fls.refill(EARLY, live=False)
    assert (counts["appended"], counts["quarantined"]) == (1, 1), counts
    assert [i["street"] for i in na.load_queue()] == ["123 Example St"]
    [row] = json.loads(fls.quarantine_path().read_text())["rows"]
    assert row["street"] == "456 Sample Ave" and "[stale_brokerage]" in row["reason"] and row["scope"] == "address"


def test_a_brokerage_site_that_could_not_be_read_is_retried_never_quarantined(env, monkeypatch):
    """presend_gate.verify_site answers "site unreadable (<error>)" when the agent's site can't be fetched: the stale-brokerage refusal that
    follows is a network blip, not a verdict about the address, so the refill holds the listing back (asked again next run) instead of
    closing the agent's address for good. A site that was read and names another brokerage is still an address quarantine."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    from engine import presend_gate as pg
    monkeypatch.setattr(pg, "fetch_page", lambda dom, timeout=30: (_ for _ in ()).throw(TimeoutError("timed out")))
    _mock_sources(env, monkeypatch, [_stale()])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    counts = fls.refill(NOON, live=True)
    assert (counts["held_back"], counts["quarantined"], counts["appended"]) == (1, 0, 0) and not fls.quarantine_path().exists()
    reason = "pre-send gate [stale_brokerage]: e-mail domain x doesn't match current brokerage 'y'; site unreadable (TimeoutError)"
    assert fls.site_unverified(reason) and fls.refusal_scope(reason) == "listing"
    assert fls.site_unverified(reason.replace("site unreadable (TimeoutError)", "site empty / unreadable"))
    assert fls.refusal_scope(reason.replace("site unreadable (TimeoutError)", "site doesn't name the current brokerage")) == "address"
    monkeypatch.setattr(pg, "fetch_page", lambda dom, timeout=30: "<p>" + "about our team " * 30 + "</p>")      # read, and no brokerage named
    counts = fls.refill(NOON, live=True)
    [row] = json.loads(fls.quarantine_path().read_text())["rows"]
    assert counts["quarantined"] == 1 and row["scope"] == "address" and "[stale_brokerage]" in row["reason"]


def test_a_listing_whose_record_could_not_be_read_is_held_back_and_one_with_no_record_is_quarantined(env, monkeypatch):
    """A candidate with no listing evidence (a thin record) asks listing_lookup. "error" (a paused or failing provider) is retryable: the
    gate's "unverified" refusal is ours, so nothing is written and the next run asks again. "no_record" is an answer: the listing-level
    quarantine as before. "ok" brings the evidence and the item is appended."""
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    thin = _cand(raw=None, office=None, broker=None)
    _mock_sources(env, monkeypatch, [thin])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    answers = {"status": "error", "audit": None, "error": "NetworkError", "matched": None}
    looked: list = []
    monkeypatch.setattr(fls, "listing_lookup", lambda *a: looked.append(a) or dict(answers))
    counts = fls.refill(NOON, live=False)
    assert (counts["held_back"], counts["quarantined"], counts["appended"]) == (1, 0, 0) and not fls.quarantine_path().exists()
    assert looked == [("123 Example St", "Cincinnati", "OH", "45205")]
    answers.update(status="no_record", error=None)
    counts = fls.refill(NOON, live=False)
    [row] = json.loads(fls.quarantine_path().read_text())["rows"]
    assert counts["quarantined"] == 1 and row["scope"] == "listing" and "[unverified_brokerage]" in row["reason"]
    fls.quarantine_path().unlink()
    answers.update(status="ok", audit={"office": {"name": "Example Realty", "email": "office@example-realty.com"},
                                       "broker": {"name": "Example Realty"}, "raw": _cand()["raw"], "listing": {}},
                   matched={"city": "Cincinnati", "state": "OH", "zip": "45205"})
    counts = fls.refill(NOON, live=False)
    assert counts["appended"] == 1 and na.load_queue()[0]["audit"]["office"]["name"] == "Example Realty"


def test_before_the_window_a_queued_item_the_gate_refuses_is_not_counted_eligible(env, monkeypatch):
    na, fls = env.na, env.fls
    na.GATE_REQUIRE_VERIFIED = True
    good = fls.build_deal_item({**_cand(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=EARLY)
    bad = fls.build_deal_item({**_stale(), "email_verdict": fls.SAFE}, source="t", id_prefix="FLS", now=EARLY)
    fls.append_items([good, bad], queue="deals")
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: [])
    assert fls.refill(EARLY, target_depth=40, live=False, dry=True)["eligible_before"] == 1
    assert fls.refill(NOON, target_depth=40, live=False, dry=True)["eligible_before"] == 1     # the same count inside the window


def test_refill_skips_blocked_needs_comps_and_not_viable(env, monkeypatch):
    fls = env.fls
    _mock_sources(env, monkeypatch, [_cand(street="1 Blocked St", agent_email="b1@example-realty.com"),
                                     _cand(street="2 Nocomps St", agent_email="b2@example-realty.com", sqft=None, estimated_value=900_000),
                                     _cand(street="3 Thin St", agent_email="b3@example-realty.com", ask=999_000)])
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {}, "block_reason": "institutional owner" if record["street"].startswith("1 ") else None})
    monkeypatch.setattr(fls, "_dual_exit", lambda **kw: {"viable": kw["ask"] < 500_000})
    counts = fls.refill(NOON, live=False, dry=True)
    assert (counts["blocked"], counts["needs_comps"], counts["not_viable"], counts["appended"]) == (1, 1, 1, 0)


def test_a_role_inbox_on_the_listing_is_never_verified_and_the_agent_goes_to_texts(env, monkeypatch):
    fls = env.fls
    _mock_sources(env, monkeypatch, [_cand(agent_email="info@example-realty.com", agent_phone="(513) 555-0104")])
    asked = []
    monkeypatch.setattr(fls, "verify_email", lambda e: asked.append(e) or fls.SAFE)
    counts = fls.refill(NOON, live=False, dry=True)
    assert asked == [] and (counts["appended"], counts["sms_only"]) == (0, 1)


def test_no_listing_is_pulled_while_the_underwriter_is_missing(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: False)
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing can be viable: no pull")))
    counts = fls.refill(NOON, live=False, dry=True)
    assert counts["error"] == "underwriter_unavailable" and counts["sourced"] == 0


def test_a_full_queue_sources_nothing(env, monkeypatch):
    fls = env.fls
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("nothing to source")))
    counts = fls.refill(NOON, target_depth=0, live=False, dry=True)
    assert counts["sourced"] == 0 and counts["appended"] == 0


def test_an_unreadable_sent_folder_appends_nothing(env, monkeypatch):
    na, fls = env.na, env.fls
    monkeypatch.setattr(na, "sent_index_for", lambda account, now: (_ for _ in ()).throw(OSError("Gmail down")))
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no sourcing without Sent")))
    counts = fls.refill(NOON, live=True)
    assert counts["error"] == "sent_unreadable" and counts["appended"] == 0


def test_a_sign_off_without_the_postal_line_stops_the_refill_before_any_listing(env, monkeypatch):
    """Our own broken footer would fail the sender's copy rules for every candidate: nothing is pulled, nothing is quarantined."""
    fls = env.fls
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "", "mailing_address": ""})
    _mock_sources(env, monkeypatch, CANDS)
    monkeypatch.setattr(fls, "pull_listings", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no listing for a broken footer")))
    counts = fls.refill(NOON, live=False)
    assert counts["error"] == "copy_check_failed:sign_off" and counts["sourced"] == 0 and not fls.quarantine_path().exists()


def test_a_market_the_state_gate_refuses_today_is_skipped_not_quarantined(env, monkeypatch):
    na, fls = env.na, env.fls
    _mock_sources(env, monkeypatch, CANDS)
    pulled = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append(key) or [])
    real = na.state_block
    monkeypatch.setattr(na, "state_block", lambda item, body=None: "state gate: test refusal" if item.get("state") == "IN" else real(item, body))
    counts = fls.refill(NOON, live=False, dry=True)
    assert counts["markets_gated"] == 1 and "indianapolis" not in pulled and set(pulled) == {"cincinnati", "columbus"}
    assert counts["quarantined"] == 0


def test_a_listing_already_written_about_is_skipped_before_any_lookup(env, monkeypatch):
    """Gmail Sent names the street (a reply thread): no enrichment, no verification, no paid search, no quarantine row."""
    na, fls = env.na, env.fls
    _mock_sources(env, monkeypatch, [_cand()])
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex(subjects=["re 123 example st is it still available"]))
    monkeypatch.setattr(fls, "_enrich", lambda *a: (_ for _ in ()).throw(AssertionError("no enrichment for a house already written about")))
    counts = fls.refill(NOON, live=True, dry=True)
    assert counts["duplicates"] == 1 and counts["enriched"] == 0 and counts["appended"] == 0 and counts["quarantined"] == 0


def test_a_listing_level_refusal_keeps_the_agents_other_listings_open(env):
    fls = env.fls
    assert fls.refusal_scope("already written to (address or street found in sent mail)") == "address"
    assert fls.refusal_scope("pre-send gate [dead_mx]: DNS: no mail server") == "address"
    assert fls.refusal_scope("pre-send gate [stale_brokerage]: the domain does not match") == "address"
    assert fls.refusal_scope("pre-send gate [unverified_brokerage]: no brokerage on record") == "listing"
    assert fls.refusal_scope("state gate: OH is not cleared") == "listing" and fls.refusal_scope("copy: a price") == "listing"
    fls.quarantine_add([{"to": "one@example-realty.com", "street": "123 Example St", "reason": "refusal: copy: x", "scope": "listing"},
                        {"to": "two@example-realty.com", "street": "456 Sample Ave", "reason": "invalid_email", "scope": "address"},
                        {"to": "three@example-realty.com", "street": "789 Test Rd", "reason": "from an older run"}])
    seen = fls._seen_sets(fls._context(False))
    assert {"123 example st", "456 sample ave", "789 test rd"} <= seen["streets"]
    assert "one@example-realty.com" not in seen["emails"] and {"two@example-realty.com", "three@example-realty.com"} <= seen["emails"]


def test_reads_never_write_and_a_rewrite_keeps_a_damaged_file(env):
    fls = env.fls
    assert fls.budget_status()["hunter"]["used"] == 0 and fls.used("serper") == 0 and not fls.ledger_path().exists()
    fls.state_dir().mkdir(parents=True, exist_ok=True)
    fls.sms_queue_path().write_text("{not json", encoding="utf-8")
    assert fls._read_private_json(fls.sms_queue_path(), {"rows": []}) == {"rows": []} and fls.sms_queue_path().exists()
    assert fls.sms_queue_add([{"phone": "(513) 555-0101", "street": "456 Sample Ave", "text": "t"}])["added"] == 1
    assert [p.name for p in fls.state_dir().iterdir() if ".corrupt-" in p.name]
    assert [r["phone10"] for r in json.loads(fls.sms_queue_path().read_text())["rows"]] == ["5135550101"]


def test_a_national_buyer_note_carries_no_price_band(env):
    na, sg, fls = env.na, _sg(), env.fls
    assert fls.band_allowed("US") is False and fls.band_allowed("OH") is True and fls.band_allowed("MI") is False
    body = fls.touch1_partner_body({"company": "Test Holdings LLC", "market": "the Midwest", "state": "US"})
    assert "$" not in body and body.startswith("Hi there,")
    assert na.partner_copy_problems(na.clean_footer(body), "") == [] and sg.blocked_reason("US", sg.BUYER_MARKETING, body, na.state_rules()) is None


# =============================================================================================================================
# the runner hook
# =============================================================================================================================
def test_the_hook_is_registered_and_the_sender_finds_it(env):
    fls, na = env.fls, env.na
    # 2026-12-03: the business-hours depth watch rides the brain_30m slot (no change to scripts/national_autopilot.py)
    assert fls.RUNNER_HOOKS == {"queue_refill": fls.run_queue_refill_hook, "brain_30m": fls.run_queue_watch_hook}
    assert "engine/free_lead_sourcing.py" in na.hook_modules()
    assert na.HOOKS["brain_30m"] == {"regime": "business", "every": 30} and na.HOOKS["queue_refill"]["regime"] == "off"
    assert fls.REFILL_BUDGET_SECONDS == 40 * 60


ORCH_TARGET = {"target": 320, "floor": 300, "next_day_cap": 160, "multiple": 2.0, "source": "orchestrator"}


def test_the_hook_prints_one_line_of_counts_and_holds_its_own_lock(env, monkeypatch, capsys):
    """2026-12-04: the refill is sized by refill_target (the orchestrator's own number here) and, at 8 PM, by the overnight limits (100 new
    items inside 60 minutes). A second copy of the hook (its own lock held) does nothing at all; another refill holding the refill lock
    (the orchestrator's refill_once, the watch child) skips only the refill: the cycle start, pacing, ranker and digest still run."""
    fls = env.fls
    monkeypatch.setattr(fls, "apply_pacing", lambda now: {"holds_added": ["pool2"], "holds_removed": [], "reserve": {"slots": 25}})
    monkeypatch.setattr(fls, "refill_target", lambda now: dict(ORCH_TARGET))
    got = {}
    monkeypatch.setattr(fls, "refill", lambda now, **kw: got.update(kw) or {"eligible_before": 3, "appended": 2, "budget": {"hunter": {"used": 1, "cap": 45}}})
    fls.run_queue_refill_hook(EVENING)
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("queue_refill ") and "appended=2" in out[0] and "hunter=1/45" in out[0] and "@" not in out[0]
    for part in ("target=320", "target_source=orchestrator", "next_day_cap=160", "overnight=1", "blitz_directives=0", "inbox_files=0"):
        assert part in out[0].split(), part
    assert got == {"live": True, "budget_seconds": 60 * 60, "target_depth": 320, "max_new": 100}      # 8 PM: the overnight refill
    assert fls.refill_budget_seconds(EVENING) == fls.REFILL_BUDGET_SECONDS_OVERNIGHT == 60 * 60
    fls.state_dir().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(fls, "refill", lambda *a, **k: (_ for _ in ()).throw(AssertionError("a second refill must not run")))
    env.cycle.clear()
    with open(fls.state_dir() / ".queue_refill_hook.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fls.run_queue_refill_hook(EVENING)
    assert capsys.readouterr().out.strip() == "queue_refill skipped=another_run_holds_the_lock" and env.cycle == []
    with open(fls.state_dir() / ".queue_refill.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert "refill_skipped=another_run_holds_the_lock" in line and "reranked=" in line and "holds_added=1" in line
    assert [c[0] for c in env.cycle] == ["blitz", "inbox"]
    monkeypatch.setattr(fls, "apply_pacing", lambda now: (_ for _ in ()).throw(TimeoutError("a lock held by test@example.com")))
    monkeypatch.setattr(fls, "refill", lambda now, **kw: (_ for _ in ()).throw(RuntimeError("detail with agent@example-realty.com")))
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert "error=RuntimeError" in line and "pacing_error=TimeoutError" in line and "@" not in line


def test_the_hook_reranks_after_the_refill_and_names_a_ranker_failure(env, monkeypatch, capsys):
    fls = env.fls
    from engine import close_probability as cp
    monkeypatch.setattr(fls, "apply_pacing", lambda now: {})
    order: list[str] = []
    monkeypatch.setattr(fls, "refill", lambda now, **kw: order.append("refill") or {"appended": 1})
    monkeypatch.setattr(cp, "rerank_queue", lambda now, **kw: order.append("rerank") or {"changed": 4, "scored": 9})
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert order == ["refill", "rerank"] and "reranked=4" in line and "buyer_enrich=waiting_for_manual_apply" in line
    monkeypatch.setattr(cp, "rerank_queue", lambda now, **kw: (_ for _ in ()).throw(ValueError("queue shape at 123 Example St")))
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert "rerank_error=ValueError" in line and "Example" not in line and "appended=1" in line


# =============================================================================================================================
# the SMS copy-paste queue: helpers other modules call, and the daily digest to the operator's own inbox
# =============================================================================================================================
def _sms_rows(env):
    fls = env.fls
    fls.sms_queue_add([
        {"kind": "listing", "phone": "(513) 555-0101", "email": "agent@example-homes.com", "street": "123 Example St", "city": "Cincinnati",
         "agent_name": "Quinn Sample", "text": "Hi Quinn, is 123 Example St still available?", "added": "2026-12-01T15:00:00Z"},
        {"kind": "listing", "phone": "(513) 555-0101", "street": "456 Sample Ave", "city": "Cincinnati", "agent_name": "Quinn Sample",
         "text": "Hi Quinn, is 456 Sample Ave still available?", "added": "2026-11-30T15:00:00Z"},
        {"kind": "buyer", "phone": "(614) 555-0102", "street": "", "name": "Test Holdings, LLC", "market": "Columbus", "text": "Buy box?",
         "added": "2026-12-02T15:00:00Z"},
        {"phone": "(317) 555-0103", "street": "789 Test Rd", "city": "Indianapolis", "agent_name": "Pat Tester", "name": "Pat Tester",
         "text": "Hi Pat", "added": "2026-11-10T15:00:00Z"}])
    return json.loads(fls.sms_queue_path().read_text())["rows"]


def test_sms_queue_rows_filters_by_kind_and_pending_and_returns_copies(env):
    fls = env.fls
    _sms_rows(env)
    assert [r["street"] for r in fls.sms_queue_rows(kind="listing")] == ["123 Example St", "456 Sample Ave", "789 Test Rd"]   # no kind + a street
    assert [r["name"] for r in fls.sms_queue_rows(kind="buyer")] == ["Test Holdings, LLC"] and len(fls.sms_queue_rows()) == 4
    rows = fls.sms_queue_rows()
    rows[0]["text"] = "changed"
    assert fls.sms_queue_rows()[0]["text"] != "changed"                          # copies: the file is never changed through them
    fls.sms_queue_mark_upgraded(street="789 Test Rd")
    assert len(fls.sms_queue_rows()) == 3 and len(fls.sms_queue_rows(pending_only=False)) == 4


def test_sms_queue_mark_upgraded_marks_every_match_never_deletes_and_keeps_deduping(env):
    na, fls = env.na, env.fls
    _sms_rows(env)
    assert fls.sms_queue_mark_upgraded() == 0 and fls.sms_queue_mark_upgraded(name="ab", phone="12") == 0      # no usable key: nothing
    assert fls.sms_queue_mark_upgraded(phone="513.555.0101", dry=True) == 2 and len(fls.sms_queue_rows()) == 4   # dry: counted, not written
    assert fls.sms_queue_mark_upgraded(phone="513.555.0101", now=NOON, reason="Found SAFE e-mail!") == 2       # both of that agent's texts
    rows = json.loads(fls.sms_queue_path().read_text())["rows"]
    up = [r for r in rows if r.get("status") == "upgraded"]
    assert len(rows) == 4 and [r["street"] for r in up] == ["123 Example St", "456 Sample Ave"]
    assert up[0]["upgraded_at"] == "2026-12-02T17:00:00Z" and up[0]["upgrade_reason"] == "found_safe_e-mail_"
    assert fls.sms_queue_mark_upgraded(phone="5135550101") == 0                   # already upgraded: not marked again
    assert fls.sms_queue_mark_upgraded(name="TEST HOLDINGS") == 1                 # a buyer row by its company, entity suffix and case aside
    assert fls.sms_queue_mark_upgraded(name="Pat Tester") == 0                    # names match buyer rows only
    assert fls.sms_queue_mark_upgraded(email="AGENT@example-homes.com") == 0      # its row was upgraded already
    assert fls.sms_queue_mark_upgraded(street="789 test road") == 1 and fls.sms_queue_rows() == []
    assert fls.sms_queue_add([{"phone": "(513) 555-0101", "street": "123 EXAMPLE STREET", "text": "again"}])["skipped_dupes"] == 1
    assert _mode(fls.sms_queue_path()) == 0o600 and na.QUEUE_PATH.exists() is False


def test_the_sms_digest_mails_due_texts_oldest_first_at_most_three_times_to_the_operator_only(env, monkeypatch):
    na, fls = env.na, env.fls
    _sms_rows(env)
    mailed: list[tuple[str, str]] = []
    monkeypatch.setattr(na, "mail_self", lambda subject, body: mailed.append((subject, body)))
    assert fls.sms_digest(NOON, dry=True) == {"sms_digest_rows": 3, "sms_digest_waiting": 3, "sms_digest": "dry"} and mailed == []
    before = fls.sms_queue_path().read_text()
    res = fls.sms_digest(NOON)
    assert res == {"sms_digest_rows": 3, "sms_digest_waiting": 3, "sms_digest": "mailed"}
    [(subject, body)] = mailed
    lines = [ln for ln in body.splitlines() if re.match(r"^\d+\. ", ln)]
    assert subject == "[SMS-QUEUE] 3 texts to send by hand" and len(lines) == 3                   # 789 Test Rd: queued over 14 days ago
    assert lines[0] == "1. Quinn | (513) 555-0101 | 456 Sample Ave, Cincinnati | Hi Quinn, is 456 Sample Ave still available?"
    assert lines[2].startswith("3. - | (614) 555-0102 | Columbus | Buy box?")                       # a company: no first name
    assert fls.sms_queue_path().read_text() != before
    rows = {r["street"] or r["name"]: r for r in json.loads(fls.sms_queue_path().read_text())["rows"]}
    assert rows["456 Sample Ave"]["digests"] == 1 and "digests" not in rows["789 Test Rd"]
    fls.sms_digest(NOON)
    fls.sms_digest(NOON)
    assert fls.sms_digest(NOON) == {"sms_digest_rows": 0, "sms_digest_waiting": 0, "sms_digest": "nothing_due"} and len(mailed) == 3
    for text in (s + b for s, b in mailed):
        assert "operator@example.com" not in text


def test_the_digest_never_lists_a_text_to_a_phone_or_address_stopped_after_it_was_queued(env, monkeypatch, capsys):
    """2026-12-04 review: sms_queue_add reads the stop list once, when a row is added. A STOP that comes in later (a text STOP on the phone,
    a "remove me" on the address or its domain) is read again by every digest: the row is never offered again and is marked "stopped"
    (never deleted, so it still dedupes). A stop list that can't be read lists nothing at all."""
    na, fls = env.na, env.fls
    _sms_rows(env)
    fls.sms_queue_add([{"kind": "listing", "phone": "(614) 555-0105", "email": "quinn@example-stopco.com", "street": "12 Probe Ln",
                        "city": "Columbus", "agent_name": "Quinn Sample", "text": "Hi Quinn, is 12 Probe Ln still available?",
                        "added": "2026-12-02T14:00:00Z"}])
    mailed: list[tuple[str, str]] = []
    monkeypatch.setattr(na, "mail_self", lambda subject, body: mailed.append((subject, body)))
    st = na.load_state()
    na.suppress_global(st, phones=["513.555.0101"], reason="stop_text", now=NOON)            # the Voice path: the agent texted STOP
    na.atomic_write_json(na.DNC_PATH, ["@example-stopco.com"])                              # the hand-kept list: that whole domain
    before = fls.sms_queue_path().read_text()
    assert fls.sms_digest(NOON, dry=True) == {"sms_digest_rows": 1, "sms_digest_waiting": 1, "sms_digest_stopped": 3, "sms_digest": "dry"}
    assert mailed == [] and fls.sms_queue_path().read_text() == before                      # dry: nothing mailed, nothing marked
    assert fls.sms_digest(NOON) == {"sms_digest_rows": 1, "sms_digest_waiting": 1, "sms_digest_stopped": 3, "sms_digest": "mailed"}
    [(subject, body)] = mailed
    assert subject == "[SMS-QUEUE] 1 texts to send by hand" and "555-0101" not in body and "555-0105" not in body and "Buy box?" in body
    rows = {r["street"] or r["name"]: r for r in json.loads(fls.sms_queue_path().read_text())["rows"]}
    assert {k for k, r in rows.items() if r.get("status") == "stopped"} == {"123 Example St", "456 Sample Ave", "12 Probe Ln"}
    assert rows["456 Sample Ave"]["stopped_at"] == "2026-12-02T17:00:00Z" and "digests" not in rows["456 Sample Ave"]
    assert rows["Test Holdings, LLC"]["digests"] == 1 and "status" not in rows["789 Test Rd"]
    assert len(fls.sms_queue_rows()) == 2 and len(fls.sms_queue_rows(pending_only=False)) == 5      # stopped: not pending, never deleted
    assert fls.sms_queue_mark_upgraded(phone="5135550101") == 0                                      # a stopped row is never re-marked
    assert fls.sms_queue_add([{"phone": "(614) 555-0105", "street": "12 Probe Lane", "text": "again"}])["skipped_dupes"] == 1
    assert fls.sms_digest(NOON)["sms_digest"] == "mailed" and "sms_digest_stopped" not in fls.sms_digest(NOON, dry=True)
    monkeypatch.setattr(fls, "_stop_lists", lambda: (_ for _ in ()).throw(OSError("state unreadable")))
    mailed.clear()
    assert fls.sms_digest(NOON) == {"sms_digest_rows": 0, "sms_digest_waiting": 0, "sms_digest": "stop_list_unreadable"} and mailed == []
    monkeypatch.setattr(fls, "apply_pacing", lambda now: {})
    monkeypatch.setattr(fls, "refill", lambda now, **kw: {"appended": 0})
    fls.run_queue_refill_hook(EVENING)                                                          # the hook: fail closed, tried again next run
    assert "sms_digest=stop_list_unreadable" in capsys.readouterr().out and mailed == [] and "sms_digest_at" not in fls._run_state()


def test_the_hook_mails_the_digest_once_a_day_and_never_on_a_mail_failure(env, monkeypatch, capsys):
    na, fls = env.na, env.fls
    _sms_rows(env)
    monkeypatch.setattr(fls, "apply_pacing", lambda now: {})
    monkeypatch.setattr(fls, "refill", lambda now, **kw: {"appended": 0})
    mailed: list[str] = []
    monkeypatch.setattr(na, "mail_self", lambda subject, body: (_ for _ in ()).throw(OSError("smtp down")))
    fls.run_queue_refill_hook(EVENING)
    line = capsys.readouterr().out
    assert "sms_digest_error=OSError" in line and "sms_digest_at" not in fls._run_state()
    monkeypatch.setattr(na, "mail_self", lambda subject, body: mailed.append(subject))
    fls.run_queue_refill_hook(EVENING)
    assert "sms_digest=mailed" in capsys.readouterr().out and len(mailed) == 1
    fls.run_queue_refill_hook(EVENING + timedelta(hours=4))                                         # the next off-hours run: not again today
    assert "sms_digest" not in capsys.readouterr().out and len(mailed) == 1
    fls.run_queue_refill_hook(EVENING + timedelta(hours=21))
    assert "sms_digest=mailed" in capsys.readouterr().out and len(mailed) == 2


def _fake_enrich_buyers(env, monkeypatch, *, ledger=None, with_source=True):
    """A stand-in for scripts/enrich_buyers.py (the real one is being edited elsewhere): its ledger under CEO_STATE_DIR, Options, a recorder."""
    from dataclasses import dataclass, field

    ledger_file = env.tmp / "ceo" / "enrich_buyers_ledger.json"
    if ledger is not None:
        ledger_file.parent.mkdir(parents=True, exist_ok=True)
        ledger_file.write_text(json.dumps(ledger))
    runs: list = []

    @dataclass
    class Options:
        registry: bool = False
        discover: bool = False
        partners: bool = False
        apply: bool = False
        limit: int = 25
        extra: dict = field(default_factory=dict)

    if with_source:
        @dataclass
        class Options(Options):                                                 # noqa: F811 - the same fields plus "source"
            source: str = ""

    def run_enrichment(opts):
        runs.append(opts)
        return {"registry": {"filled_email": 2, "filled_phone": 1}, "discover": {"new_rows": 3}, "partners": {"appended": 1}}
    fake = SimpleNamespace(Options=Options, run_enrichment=run_enrichment, ledger_path=lambda: ledger_file)
    monkeypatch.setitem(sys.modules, "enrich_buyers", fake)
    return runs


def test_the_weekly_buyer_enrichment_waits_for_the_operators_own_apply_then_runs_once_a_week(env, monkeypatch):
    fls = env.fls
    runs = _fake_enrich_buyers(env, monkeypatch, ledger={"rows": {}, "updated_at": "2026-12-01T00:00:00Z"})
    assert fls.weekly_buyer_enrichment(EVENING) == {"buyer_enrich": "waiting_for_manual_apply"} and runs == []
    runs = _fake_enrich_buyers(env, monkeypatch, ledger={"rows": {}, "manual_apply_at": "2026-12-02T15:00:00Z"})
    assert fls.weekly_buyer_enrichment(EVENING) == {"buyers_filled": 3, "buyers_discovered": 3, "partners_appended": 1}
    [opts] = runs
    assert (opts.registry, opts.discover, opts.partners, opts.apply, opts.limit, opts.source) == (True, True, True, True, 6, "hook")
    assert fls.weekly_buyer_enrichment(EVENING + timedelta(days=6)) == {} and len(runs) == 1          # once every 7 days
    runs = _fake_enrich_buyers(env, monkeypatch, ledger={"manual_apply_at": "2026-12-02T15:00:00Z"}, with_source=False)
    assert fls.weekly_buyer_enrichment(EVENING + timedelta(days=7, minutes=1))["buyers_filled"] == 3
    assert not hasattr(runs[0], "source")                                                         # an Options without "source"


def test_a_failing_buyer_enrichment_is_named_and_still_waits_a_week(env, monkeypatch):
    fls = env.fls
    runs = _fake_enrich_buyers(env, monkeypatch, ledger={"manual_apply_at": "2026-12-02T15:00:00Z"})
    sys.modules["enrich_buyers"].run_enrichment = lambda opts: (_ for _ in ()).throw(TimeoutError("registry lock held by x@example.com"))
    assert fls.weekly_buyer_enrichment(EVENING) == {"enrich_buyers_error": "TimeoutError"}
    assert fls.weekly_buyer_enrichment(EVENING + timedelta(days=1)) == {} and runs == []


# =============================================================================================================================
# the business-hours depth watch (brain_30m)
# =============================================================================================================================
BUSINESS = datetime(2026, 12, 2, 11, 0, tzinfo=ET)


def test_the_watch_hook_returns_at_once_and_starts_one_detached_child_an_hour(env, monkeypatch):
    fls = env.fls
    started: list = []

    class FakePopen:
        def __init__(self, argv, **kw):
            started.append((argv, kw))
    monkeypatch.setattr(fls.subprocess, "Popen", FakePopen)
    t0 = time.monotonic()
    fls.run_queue_watch_hook(BUSINESS)
    assert time.monotonic() - t0 < 2.0
    [(argv, kw)] = started
    assert argv[1:] == ["-m", "engine.free_lead_sourcing", "--queue-watch"] and kw["start_new_session"] is True
    assert kw["cwd"] == str(fls.ROOT) and kw["stdout"].name == str(env.tmp / "logs" / "hooks.log") and kw["stdout"] is kw["stderr"]
    for minutes in (30, 59):                                                    # the next brain_30m slots inside the hour: nothing
        fls.run_queue_watch_hook(BUSINESS + timedelta(minutes=minutes))
    assert len(started) == 1
    fls.run_queue_watch_hook(BUSINESS + timedelta(minutes=61))
    assert len(started) == 2


def test_the_watch_hook_never_waits_on_a_busy_lock_and_never_raises(env, monkeypatch, capsys):
    fls = env.fls
    started: list = []
    monkeypatch.setattr(fls.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    fls.state_dir().mkdir(parents=True, exist_ok=True)
    with open(fls.state_dir() / ".lead_sourcing.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        t0 = time.monotonic()
        fls.run_queue_watch_hook(BUSINESS)
        assert time.monotonic() - t0 < 2.5 and started == []
    monkeypatch.setattr(fls.subprocess, "Popen", lambda argv, **kw: (_ for _ in ()).throw(OSError("no fork")))
    fls.run_queue_watch_hook(BUSINESS)
    assert "queue_watch error=OSError" in capsys.readouterr().out


def test_the_watch_child_refills_only_under_the_target_and_shares_the_refill_lock(env, monkeypatch):
    """The child starts with the cycle start (directives, then the research inbox), counts the eligible depth up to refill_target and
    refills only under it, with the day's limits (11 AM: the policy's max_new inside 40 minutes)."""
    fls = env.fls
    from engine import close_probability as cp
    monkeypatch.setattr(fls, "_context", lambda live: SimpleNamespace(st={}, live=live))
    monkeypatch.setattr(cp, "rerank_queue", lambda now, **kw: {"changed": 0})
    monkeypatch.setattr(fls, "refill_target", lambda now: {**ORCH_TARGET, "target": 40})
    depth = {"n": 40}
    monkeypatch.setattr(fls, "eligible_depth", lambda ctx, now, target: min(depth["n"], target))
    calls: list = []
    monkeypatch.setattr(fls, "refill", lambda now, **kw: calls.append(kw) or {"appended": 2})
    res = fls.queue_watch(BUSINESS)
    assert {k: res[k] for k in ("eligible", "target", "refill", "reranked")} == {"eligible": 40, "target": 40, "refill": "skipped_deep_enough",
                                                                                "reranked": 0} and calls == []
    assert (res["target_source"], res["next_day_cap"], res["overnight"], res["blitz_directives"], res["inbox_files"]) == ("orchestrator", 160, 0, 0, 0)
    assert [(c[0], c[2]) for c in env.cycle] == [("blitz", {"budget_seconds": 600}), ("inbox", {"budget_seconds": 900})]
    depth["n"] = 12
    res = fls.queue_watch(BUSINESS)
    [kw] = calls
    assert res["appended"] == 2 and res["eligible"] == 12 and kw["live"] is True and kw["target_depth"] == 40 and kw["max_new"] == 15
    assert kw["budget_seconds"] == fls.REFILL_BUDGET_SECONDS and kw["ctx"].live is True                    # the depth's own Gmail read reused
    with open(fls.state_dir() / ".queue_refill.lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = fls.queue_watch(BUSINESS)
        assert res["skipped"] == "another_run_holds_the_lock" and "eligible" not in res and len(calls) == 1
        assert res["blitz_directives"] == 0 and len(env.cycle) == 6                                       # the cycle start still ran
    monkeypatch.setattr(fls, "_context", lambda live: (_ for _ in ()).throw(fls.SentUnreadable("ConnectionError")))
    assert fls.queue_watch(BUSINESS)["error"] == "sent_unreadable"


def test_the_cli_runs_the_watch_and_the_digest_and_prints_counts_only(env, monkeypatch, capsys):
    fls = env.fls
    monkeypatch.setattr(fls, "queue_watch", lambda now: {"eligible": 3, "target": 40, "appended": 1})
    assert fls.main(["--queue-watch"]) == 0
    assert capsys.readouterr().out.strip() == "queue_watch eligible=3 target=40 appended=1"
    _sms_rows(env)
    real_digest = fls.sms_digest
    monkeypatch.setattr(fls, "sms_digest", lambda now, dry=False: real_digest(NOON, dry=dry))           # the test's clock, not today's
    assert fls.main(["--sms-digest", "--dry-run"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == "sms_digest sms_digest_rows=3 sms_digest_waiting=3 sms_digest=dry" and "555" not in out
    with pytest.raises(SystemExit):
        fls.main([])


def test_the_module_never_sends():
    text = (ROOT / "engine" / "free_lead_sourcing.py").read_text(encoding="utf-8")
    for word in ("smtplib", "send_smtp", "sendmail", "send_message", "send_item", "commit_sent", "tick_send", "save_state("):
        assert word not in text, word


# =============================================================================================================================
# the capacity loop (2026-12-04): refill_target, the overnight limits, the provider-call ceiling, tier 3 spillover, the cycle start and
# the orchestrator's deferral. The pipeline must not run dry as the daily cold capacity grows past 300 a day.
# =============================================================================================================================
NIGHT = datetime(2026, 12, 2, 21, 0, tzinfo=ET)          # 9 PM: overnight (the orchestrator's NIGHT shift)


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ET)


def _co():
    """scripts/capacity_orchestrator.py, loaded the way the module loads it (the national sender is the env's own reloaded copy)."""
    from engine import free_lead_sourcing as fls
    return fls._orchestrator()


def _fake_sender(caps: dict[str, int], *, held: tuple = (), paused: tuple = (), fail: str | None = None):
    """A stand-in for scripts/national_autopilot.py's capacity helpers: accounts by id, their caps, operator holds and pauses."""
    asked: list = []
    when = _at(3, 8, 30)

    def account_cap(account, st, t):
        asked.append((account.id, t))
        if fail == "cap":
            raise ValueError("cap unreadable")
        return caps[account.id]

    def load_state():
        if fail == "state":
            raise OSError("state unreadable")
        return {"sends": []}
    fake = SimpleNamespace(load_state=load_state, load_accounts=lambda: [SimpleNamespace(id=k) for k in caps],
                           held_mailboxes=lambda: {k: "auto-pacing reply-only" for k in held},
                           pause_active=lambda st, t, acct="primary": {"why": "bounce brake"} if acct in paused else None,
                           account_cap=account_cap, next_window_start=lambda now: when)
    return fake, asked, when


def _orchestrator_ran(env, at: datetime) -> None:
    """scripts/capacity_orchestrator.py's status file, as its tick writes it (updated_at in UTC)."""
    stamp = at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (env.tmp / "orchestrator_status.json").write_text(json.dumps({"updated_at": stamp, "mode": "NIGHT_RESEARCH", "eligible": 12}))


def test_is_overnight_is_8_pm_to_8_am_eastern_the_orchestrators_night_shift(env):
    fls, co = env.fls, _co()
    for hour, minute, want in ((19, 59, False), (20, 0, True), (23, 59, True), (0, 0, True), (7, 59, True), (8, 0, False), (12, 0, False)):
        t = _at(2, hour, minute)
        assert fls.is_overnight(t) is want, (hour, minute)
        assert (co.shift(t) == "NIGHT") is (hour >= 21 or hour < 8), (hour, minute)
    assert fls.is_overnight(datetime(2026, 12, 3, 1, 30, tzinfo=timezone.utc))                  # 8:30 PM Eastern
    assert not fls.is_overnight(datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc))              # noon Eastern


def test_refill_limits_by_day_and_overnight(env, monkeypatch):
    fls = env.fls
    assert fls.refill_limits(NOON) == {"overnight": False, "max_new": 15, "pull_multiple": 1.0, "sold_pulls": fls.SOLD_PULLS_PER_RUN,
                                       "provider_calls": fls.PROVIDER_CALLS_PER_RUN, "budget_seconds": 40 * 60}
    assert fls.refill_limits(NIGHT) == {"overnight": True, "max_new": 100, "pull_multiple": 2.0, "sold_pulls": 2 * fls.SOLD_PULLS_PER_RUN,
                                        "provider_calls": fls.PROVIDER_CALLS_PER_RUN_OVERNIGHT, "budget_seconds": 60 * 60}
    assert fls.MAX_NEW_CAP == 150 and (fls.PROVIDER_CALLS_PER_RUN, fls.PROVIDER_CALLS_PER_RUN_OVERNIGHT) == (120, 240)
    raw = {"queue": {"target_depth": 150, "max_new_per_refill": 40, "overnight_max_new_per_refill": 30, "overnight_pull_multiple": 3}}
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    night = fls.refill_limits(NIGHT)
    assert (night["max_new"], night["pull_multiple"]) == (40, 3.0)                              # never under the day's number
    raw["queue"].update(overnight_max_new_per_refill=400, overnight_pull_multiple=9)            # out of range: the shipped numbers
    night = fls.refill_limits(NIGHT)
    assert (night["max_new"], night["pull_multiple"]) == (100, 2.0) and fls.refill_limits(NOON)["max_new"] == 40
    assert fls.refill_budget_seconds(NOON) == fls.REFILL_BUDGET_SECONDS and fls.refill_budget_seconds(NIGHT) == fls.REFILL_BUDGET_SECONDS_OVERNIGHT
    monkeypatch.setattr(fls, "SOLD_PULLS_PER_RUN", 5)
    assert fls.refill_limits(NIGHT)["sold_pulls"] == 10 and fls.refill_limits(NOON)["sold_pulls"] == 5          # read at call time
    assert [fls.pull_limit(q) for q in (0, 4, 8)] == [20, 20, 32] and fls.pull_limit(8, 2.0) == 64 and fls.pull_limit(3, 1.5) == 30


def test_refill_target_is_the_orchestrators_own_number_when_it_imports(env, monkeypatch):
    """refill_target follows scripts/capacity_orchestrator.py's night_target (the two never hold the queue to different numbers), reads the
    sender's state and never writes it or the orchestrator's status file."""
    fls, na, co = env.fls, env.na, _co()
    accounts = [na.Account("primary", "o@example.com", "pw", True), na.Account("pool5", "seat@seats.example.test", "pw")]
    monkeypatch.setattr(na, "load_accounts", lambda: accounts)
    monkeypatch.setattr(na, "account_cap", lambda a, st, now: 200 if a.primary else 110)
    monkeypatch.setattr(na, "pause_active", lambda st, now, acct="primary": None)
    status_before = co.STATUS_PATH.stat().st_mtime_ns if co.STATUS_PATH.exists() else None
    got = fls.refill_target(NIGHT)
    # the orchestrator's own rule (shipped: max(300, 2 x 310) = 620), read from its constants so a tuning there never breaks this test
    assert got == {"target": max(co.NIGHT_FLOOR, co.NIGHT_MULTIPLE * 310), "floor": co.NIGHT_FLOOR, "next_day_cap": 310,
                   "multiple": float(co.NIGHT_MULTIPLE), "source": "orchestrator"}
    assert got["target"] == co.night_target(na.load_state(), NIGHT)
    monkeypatch.setattr(na, "account_cap", lambda a, st, now: 20 if a.primary else 9)
    assert fls.refill_target(NOON) == {"target": max(co.NIGHT_FLOOR, co.NIGHT_MULTIPLE * 29), "floor": co.NIGHT_FLOOR,     # the floor holds
                                       "next_day_cap": 29, "multiple": float(co.NIGHT_MULTIPLE), "source": "orchestrator"}
    assert not na.STATE_PATH.exists()                                                           # read, never written
    assert (co.STATUS_PATH.stat().st_mtime_ns if co.STATUS_PATH.exists() else None) == status_before
    monkeypatch.setattr(co, "night_target", lambda st, now: (_ for _ in ()).throw(RuntimeError("broken")))
    assert fls.refill_target(NOON)["source"] == "capacity"                                     # a broken orchestrator: this module's math


def test_refill_target_without_the_orchestrator_is_the_capacity_math_with_its_floor_and_its_max(env, monkeypatch):
    """Without the orchestrator: min(target_depth_max, max(target_depth, ceil(capacity_multiple x next_day_cap))), next_day_cap = every
    mailbox's account_cap at the next cold-window opening, held and paused mailboxes left out; any failure = the floor."""
    fls = env.fls
    monkeypatch.setattr(fls, "_orchestrator", lambda: (_ for _ in ()).throw(ImportError("not installed")))
    fake, asked, when = _fake_sender({"primary": 20, "pool1": 20, "pool2": 20, "pool5": 30}, held=("pool2",), paused=("pool5",))
    monkeypatch.setattr(fls, "_na", lambda: fake)
    assert fls.refill_target(EVENING) == {"target": 80, "floor": 40, "next_day_cap": 40, "multiple": 2.0, "source": "capacity"}
    assert asked == [("primary", when), ("pool1", when)]                                        # caps at the next opening; held / paused out
    raw = {"queue": {"target_depth": 150, "max_new_per_refill": 40, "capacity_multiple": 2.5, "target_depth_max": 1000}}
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    assert fls.refill_target(EVENING) == {"target": 150, "floor": 150, "next_day_cap": 40, "multiple": 2.5, "source": "capacity"}   # the floor
    fake, _asked, _when = _fake_sender({f"pool{n}": 35 for n in range(1, 12)})                 # 11 mailboxes x 35 = 385 a day
    monkeypatch.setattr(fls, "_na", lambda: fake)
    assert fls.refill_target(EVENING) == {"target": 963, "floor": 150, "next_day_cap": 385, "multiple": 2.5, "source": "capacity"}
    fake, _asked, _when = _fake_sender({f"pool{n}": 400 for n in range(1, 4)})                 # 1,200 a day: held to target_depth_max
    monkeypatch.setattr(fls, "_na", lambda: fake)
    assert fls.refill_target(EVENING)["target"] == 1000
    for fail in ("state", "cap"):
        fake, _asked, _when = _fake_sender({"primary": 20}, fail=fail)
        monkeypatch.setattr(fls, "_na", lambda: fake)
        assert fls.refill_target(EVENING) == {"target": 150, "floor": 150, "next_day_cap": None, "multiple": 2.5, "source": "floor"}


def test_the_next_cold_opening_is_the_next_send_days_start(env, monkeypatch):
    """The sender's own next_window_start, moved past today's window while it is open (today's capacity is already being spent); Sunday
    never sends. A sender without that helper: the next weekday 9:00 AM ET."""
    fls = env.fls
    for now, want in ((_at(2, 6), _at(2, 8, 0)), (_at(2, 8, 0), _at(3, 8, 0)), (_at(2, 12), _at(3, 8, 0)), (_at(2, 21, 5), _at(3, 8, 0)),
                      (_at(4, 12), _at(5, 8, 0)), (_at(5, 10), _at(7, 8, 0)), (_at(5, 21, 5), _at(7, 8, 0)), (_at(6, 10), _at(7, 8, 0))):
        assert fls.next_cold_opening(now) == want, now
    monkeypatch.setattr(fls, "_na", lambda: SimpleNamespace())
    assert fls.next_cold_opening(_at(4, 10)) == _at(7, 9) and fls.next_cold_opening(_at(2, 6)) == _at(2, 9)


def test_a_night_refill_adds_more_pulls_deeper_and_makes_twice_the_sold_pulls(env, monkeypatch):
    """The orchestrator calls refill(now, ...) itself, so the overnight limits live inside refill, keyed on its own `now`: max_new is raised
    to the overnight number (a bigger ask stays, MAX_NEW_CAP holds), each market's pull limit doubles, the sold-pull cap doubles and the
    provider-call ceiling is the overnight one."""
    fls = env.fls
    from engine import quant_pricing as qp
    monkeypatch.setattr(qp, "pilot_policy", lambda: {})                                       # the even split over the three fallback markets
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    limits: list = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: limits.append((key, kw["limit"])) or [])
    caps: list = []

    class SpyComps(fls.SoldComps):
        def __init__(self, *a, **kw):
            caps.append(kw.get("pull_cap"))
            super().__init__(*a, **kw)
    monkeypatch.setattr(fls, "SoldComps", SpyComps)
    keys = list(fls.policy()["markets"])
    day = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    night = fls.refill(NIGHT, target_depth=150, max_new=40, live=False, dry=True)
    assert (day["overnight"], day["max_new"], night["overnight"], night["max_new"]) == (0, 40, 1, 100)
    assert limits == [(k, 56) for k in keys] + [(k, 272) for k in keys]                         # 4 x ceil(40 / 3); 2 x 4 x ceil(100 / 3)
    assert caps == [fls.SOLD_PULLS_PER_RUN, 2 * fls.SOLD_PULLS_PER_RUN]
    assert (day["provider_call_limit"], night["provider_call_limit"]) == (fls.PROVIDER_CALLS_PER_RUN, fls.PROVIDER_CALLS_PER_RUN_OVERNIGHT)
    assert fls.refill(NIGHT, target_depth=150, max_new=130, live=False, dry=True)["max_new"] == 130
    assert fls.refill(NIGHT, target_depth=150, max_new=500, live=False, dry=True)["max_new"] == fls.MAX_NEW_CAP
    assert fls.refill(NOON, target_depth=150, max_new=500, live=False, dry=True)["max_new"] == fls.MAX_NEW_CAP


def test_the_provider_call_ceiling_stops_a_run_before_a_request_past_it(env, monkeypatch):
    """Every homeharvest call of a refill counts against PROVIDER_CALLS_PER_RUN (overnight PROVIDER_CALLS_PER_RUN_OVERNIGHT): past it nothing
    is asked (the provider's own throttle and refusal handling are unchanged), a sold pull starts only when all its pages fit, and the
    ceiling is our own limit, never a provider failure or refusal."""
    fls = env.fls
    from engine import homeharvest_provider as hh
    asked: list = []
    monkeypatch.setattr(hh, "_scrape", lambda **kw: asked.append(kw.get("location")) or [])
    with fls.provider_call_ceiling(3) as calls:
        assert fls.pull_listings("cincinnati") == [] and len(asked) == 3
        assert calls == {"limit": 3, "used": 3, "hit": True} and fls.provider_calls_left() == 0
        sold = fls.SoldComps(NOON, dry=True)
        assert sold.rows("45205") == [] and sold.skipped == {"ceiling": 1} and sold.pulls == 0
        assert fls.listing_lookup("123 Example St", "Cincinnati", "OH", "45205")["error"] == "call_ceiling"
    assert fls.provider_calls_left() == math.inf and fls.provider_blocked() is None and fls._PROVIDER_FAILS == 0
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    zips = sum(len(m["zips"]) for m in fls.policy()["markets"].values())
    for now, name, limit in ((NOON, "PROVIDER_CALLS_PER_RUN", 5), (NIGHT, "PROVIDER_CALLS_PER_RUN_OVERNIGHT", 7)):
        asked.clear()
        monkeypatch.setattr(fls, name, limit)
        counts = fls.refill(now, target_depth=150, max_new=40, live=False, dry=True)
        assert len(asked) == limit and (counts["provider_calls"], counts["provider_call_limit"], counts["provider_ceiling_hit"]) == (limit, limit, 1)
    asked.clear()
    monkeypatch.setattr(fls, "PROVIDER_CALLS_PER_RUN", 500)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert counts["provider_calls"] == len(asked) == zips and "provider_ceiling_hit" not in counts   # one call per ZIP, nothing found
    # The backstop under every caller's own pre-check: each fetcher, called directly, asks nothing past the ceiling (a sold pull keeps the
    # pages that fit and is cut short as our own limit, never a provider failure).
    monkeypatch.setattr(hh, "_normalize", lambda r, kind: dict(r))
    monkeypatch.setattr(hh, "_scrape", lambda **kw: asked.append(kw.get("location")) or [{"n": i} for i in range(int(kw.get("limit") or 1))])
    asked.clear()
    with fls.provider_call_ceiling(0):
        for fetch in (lambda: fls._fetch_for_sale("45205", 50_000, 230_000, 200), lambda: fls._fetch_address("123 Example St 45205")):
            with pytest.raises(fls.ProviderCallCeiling):
                fetch()
    with fls.provider_call_ceiling(2):
        with pytest.raises(fls.SoldPullIncomplete) as cut:
            env.real_fetch_sold("45205", 180, 3 * fls.SOLD_PAGE)                # three pages wanted, two fit: the third is never asked
    assert asked == ["45205", "45205"] and len(cut.value.rows) == 2 * fls.SOLD_PAGE and cut.value.kind == "ProviderCallCeiling"
    assert fls.provider_blocked() is None and fls._PROVIDER_FAILS == 0


def _tiered_raw() -> dict:
    """A hand-made policy: one market per tier; the tier 3 market states its own band and days on the market."""
    return {"queue": {"tier1_share": 0.6, "target_depth": 150, "max_new_per_refill": 40},
            "markets": {"cincinnati": {"tier": 1, "state": "OH", "county": "Hamilton", "fips": "39061", "zips": ["45205"]},
                        "cleveland": {"tier": 2, "state": "OH", "county": "Cuyahoga", "fips": "39035", "zips": ["44102"]},
                        "memphis": {"tier": 3, "state": "TN", "county": "Shelby", "fips": "47157", "zips": ["38106"],
                                    "price": {"min": 50_000, "max": 195_000}, "min_dom": 60}}}


def test_a_spillover_market_gets_no_first_pass_room_and_only_what_tiers_one_and_two_leave(env, monkeypatch):
    """The first pass works tiers 1-2 (RentCast tops up those that come back thin); the tier 3 market is pulled only afterwards, with the room
    left (pilot_refill_quota(spillover=True)), never with a RentCast top-up, and not at all once the provider is paused, the run is out
    of time or the provider-call ceiling is spent. A tier 1-2 market the first pass gave no room (a tiny room) goes before it."""
    fls = env.fls
    from engine import quant_pricing as qp
    raw = _tiered_raw()
    monkeypatch.setattr(qp, "pilot_policy", lambda: raw)
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    rentcast = sys.modules["engine.rentcast_supply"]
    pulled: list = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append((key, kw["limit"])) or [])
    assert fls.refill_quotas(40, ["cincinnati", "cleveland", "memphis"]) == {"cincinnati": 24, "cleveland": 16, "memphis": 0}
    assert fls.refill_quotas(40, ["memphis"], spillover=True) == {"memphis": 40}
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert pulled == [("cincinnati", 96), ("cleveland", 64), ("memphis", 160)]                 # 24 / 16 first, then all 40 left to memphis
    assert [k for k, _kw in rentcast.calls] == ["cincinnati", "cleveland"]                      # no RentCast top-up for a spillover market
    assert (counts["spillover_markets"], counts["spillover_appended"], counts["markets_worked"]) == (1, 0, 3)
    pulled.clear()
    real_depth = fls.eligible_depth
    monkeypatch.setattr(fls, "eligible_depth", lambda ctx, now, target: target - 1)              # room 1: tier 2's first-pass quota is 0
    fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert pulled == [("cincinnati", 20), ("cleveland", 20), ("memphis", 20)]                   # tier 2 still goes before tier 3
    monkeypatch.setattr(fls, "eligible_depth", real_depth)
    monkeypatch.setattr(fls, "PROVIDER_CALLS_PER_RUN", 0)                                         # the call ceiling is spent
    pulled.clear()
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert [k for k, _limit in pulled] == ["cincinnati", "cleveland"] and "spillover_markets" not in counts
    monkeypatch.setattr(fls, "PROVIDER_CALLS_PER_RUN", 120)
    clock = [1000.0]
    monkeypatch.setattr(fls, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: None))

    def slow(key, **kw):
        pulled.append((key, kw["limit"]))
        clock[0] += 400 if key == "cleveland" else 0                                           # tier 2 used up the run's time
        return []
    monkeypatch.setattr(fls, "pull_listings", slow)
    pulled.clear()
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True, budget_seconds=300)
    assert [k for k, _limit in pulled] == ["cincinnati", "cleveland"] and "spillover_markets" not in counts
    monkeypatch.setattr(fls, "time", time)
    monkeypatch.setattr(fls, "provider_blocked", lambda: "provider refused earlier (refused:ProviderBlocked): paused until tomorrow")
    pulled.clear()
    rentcast.calls.clear()
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert pulled == [] and [k for k, _kw in rentcast.calls] == ["cincinnati", "cleveland"] and "spillover_markets" not in counts


def test_a_spillover_market_stays_out_of_the_first_pass_even_when_the_quota_reader_is_broken(env, monkeypatch):
    """engine.quant_pricing.pilot_refill_quota raising leaves refill_quotas' even split; the first pass still never hands a spillover market
    a share (refill passes it only the tier 1-2 markets), and the spillover pass splits what is left among the spillover markets."""
    fls = env.fls
    from engine import quant_pricing as qp
    raw = _tiered_raw()
    monkeypatch.setattr(qp, "pilot_policy", lambda: raw)
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    monkeypatch.setattr(qp, "pilot_refill_quota", lambda room, keys, **kw: (_ for _ in ()).throw(RuntimeError("broken")))
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    pulled: list = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append((key, kw["limit"])) or [])
    fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert pulled == [("cincinnati", 80), ("cleveland", 80), ("memphis", 160)]                 # ceil(40 / 2) each first, then all 40 left


def test_a_market_with_no_room_in_a_pass_is_never_pulled(env, monkeypatch):
    """A room of 2 gives the tier 2 market no first-pass share: when the tier 1 markets and their leftover backfill fill the room, it is never
    asked at all (no Realtor.com request is spent on a market with nothing to fill)."""
    fls = env.fls
    from engine import quant_pricing as qp
    raw = {"queue": {"tier1_share": 0.6, "target_depth": 150, "max_new_per_refill": 40},
           "markets": {"cincinnati": {"tier": 1, "state": "OH", "county": "Hamilton", "fips": "39061", "zips": ["45205"]},
                       "columbus": {"tier": 1, "state": "OH", "county": "Franklin", "fips": "39049", "zips": ["43205"]},
                       "cleveland": {"tier": 2, "state": "OH", "county": "Cuyahoga", "fips": "39035", "zips": ["44102"]}}}
    monkeypatch.setattr(qp, "pilot_policy", lambda: raw)
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    _mock_sources(env, monkeypatch, [])
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    cands = [_cand(street=f"{n} Example St", agent_email=f"agent{n}@example-realty.com", listing_id=f"L{n}") for n in (1, 2, 3)]
    pulled: list = []
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append(key) or ([dict(c) for c in cands] if key == "cincinnati" else []))
    assert fls.refill_quotas(2, ["cincinnati", "columbus", "cleveland"]) == {"cincinnati": 1, "columbus": 1, "cleveland": 0}
    counts = fls.refill(NOON, target_depth=150, max_new=2, live=False, dry=True)
    assert counts["appended"] == 2 and pulled == ["cincinnati", "columbus"]                     # the backfill filled the room: no cleveland


def test_the_screen_uses_a_markets_own_band_and_days_where_it_states_them(env):
    fls = env.fls
    pol = fls.normalize_policy(_tiered_raw())
    mem, cin = pol["markets"]["memphis"], pol["markets"]["cincinnati"]
    assert (mem["price_min"], mem["price_max"], mem["min_dom"]) == (50_000, 195_000, 60) and "price_min" not in cin and "min_dom" not in cin
    assert fls.screen_numbers(pol, mem) == (50_000, 195_000, 60) and fls.screen_numbers(pol, cin) == (60_000, 230_000, 45)
    assert fls.spillover(mem) and not fls.spillover(cin) and fls.market_tier(pol["markets"]["cleveland"]) == 2
    tn = {"zip_": "38106", "state": "TN"}
    assert fls.screen_listing(hrow(price=200_000, dom=90, **tn), pol) == "price"
    assert fls.screen_listing(hrow(price=120_000, dom=50, **tn), pol) == "fresh"
    assert fls.screen_listing(hrow(price=120_000, dom=50, price_reduced=True, **tn), pol) is None        # a cut still qualifies
    assert fls.screen_listing(hrow(price=120_000, dom=60, **tn), pol) is None
    assert fls.screen_listing(hrow(price=200_000, dom=50), pol) is None                                  # Cincinnati: the policy's screen
    assert fls.screen_listing(hrow(price=200_000, dom=90, **tn), pol, market=cin) is None                # an explicit market wins
    c = {"property_type": "single_family", "ask": 200_000, "dom": 90, "units": 1, "zip": "38106", "state": "TN", "description": "", "raw": {}}
    assert fls.screen_candidate(c, pol, now=NOON) == "price" and fls.screen_candidate({**c, "ask": 120_000}, pol, now=NOON) is None
    assert fls.screen_candidate({**c, "ask": 120_000, "dom": 50}, pol, now=NOON) == "fresh"
    assert fls.screen_candidate({**c, "ask": 120_000, "dom": 50, "price_cut": True}, pol, now=NOON) is None
    assert fls.screen_candidate({**c, "zip": "45205", "state": "OH"}, pol, now=NOON) is None                  # Cincinnati's own ZIP
    bad = fls.normalize_policy({"markets": {"memphis": {"tier": 3, "state": "TN", "zips": ["38106"], "price": {"min": 300_000, "max": 100_000},
                                                        "min_dom": 999}}})
    assert not {"price_min", "price_max", "min_dom"} & set(bad["markets"]["memphis"])                 # not sane: the policy's screen
    assert fls._verified_comp_arv({"arv": 180_000, "arv_source": fls.RENOVATED_METHOD})
    assert not fls._verified_comp_arv({"arv": 180_000, "arv_source": "listing_estimate"}) and not fls._verified_comp_arv(None)


def test_the_tier_constants_are_the_policy_modules_own(env):
    """The module keeps its own copy of the tiers (it runs on fallbacks when engine.quant_pricing can't be read): the same numbers that
    decide each market's quota (pilot_refill_quota) and each item's tier (pilot_market_for)."""
    from engine import quant_pricing as qp
    assert (env.fls.MARKET_TIERS, env.fls.SPILLOVER_TIER) == (qp.MARKET_TIERS, qp.SPILLOVER_TIER)


def test_the_cycle_starts_with_the_directives_then_the_research_inbox_and_never_stops_the_refill(env, monkeypatch, capsys):
    fls = env.fls
    import engine
    assert fls.cycle_start(EVENING) == {"blitz_directives": 0, "inbox_files": 0}
    assert env.cycle == [("blitz", EVENING, {"budget_seconds": 600}), ("inbox", EVENING, {"budget_seconds": 900})]
    env.directives.run_cycle = lambda now, **kw: {"deals": 3, "ok": True, "status": "done", "ratio": 1 / 3, "note": "wrote to agent@example.com",
                                                   "zips": ["43206"], "progress": {"found": 2}, "Bad Key": 1, "where": "123 Example St"}
    got = fls.cycle_start(EVENING)
    assert {k: v for k, v in got.items() if k.startswith("blitz_")} == {"blitz_deals": 3, "blitz_ok": 1, "blitz_status": "done", "blitz_ratio": 0.33}
    env.directives.run_cycle = lambda now, **kw: (_ for _ in ()).throw(RuntimeError("lock held by agent@example.com"))
    monkeypatch.setitem(sys.modules, "engine.research_inbox", None)                              # not installed: ImportError
    monkeypatch.delattr(engine, "research_inbox", raising=False)
    assert fls.cycle_start(EVENING) == {"blitz_error": "RuntimeError", "inbox_error": "ModuleNotFoundError"}
    del env.directives.run_cycle
    assert fls.cycle_start(EVENING)["blitz_error"] == "AttributeError"
    env.directives.run_cycle = lambda now, **kw: sys.exit(2)
    assert fls.cycle_start(EVENING)["blitz_error"] == "SystemExit"
    monkeypatch.setattr(fls, "apply_pacing", lambda now: {})
    monkeypatch.setattr(fls, "refill_target", lambda now: dict(ORCH_TARGET))
    monkeypatch.setattr(fls, "refill", lambda now, **kw: {"appended": 5})
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert "blitz_error=SystemExit" in line and "inbox_error=ModuleNotFoundError" in line and "appended=5" in line and "@" not in line


def test_the_cycle_starts_line_surfaces_the_other_modules_error_codes_and_never_a_contact(env):
    """The other modules count their own failures in two shapes, both read for the line: research_inbox's "<name>:<Code>": n keys (it never
    raises, so an inbox crash is only such a key) as inbox_<name>=<Code>, and priority_directives' "errors": {code: n} as blitz_errors=<total>.
    Error keys go first, so the 24-key limit never drops one; a domain, an address, a 10-digit number or a bad code never reaches the line."""
    fls = env.fls
    env.inbox.process_inbox = lambda now, **kw: {
        "at": "2026-12-04T05:00:00-05:00", "dry_run": False, "live": True, "files_seen": 2, "processed": 1, "error:ValueError": 0,
        "error:RuntimeError": 1,
        "ledger_save_error:OSError": 1, "error:not a code": 1, "error:OSError": 1, "dropped:agent@example.com": 1, "skipped:Smith": 1,
        "skipped_codes": {"x": 1},
        "phone": 5551230100, "domain": "example-realty.com", "note": "see 123 Oak St", "ratio": float("nan")}
    env.directives.run_cycle = lambda now, **kw: {**{f"k{i}": 0 for i in range(30)},
                                                  "errors": {"directive_write:OSError": 1, "enrich_buyers:Timeout": 2}, "worked": [{"zip": "43206"}]}
    got = fls.cycle_start(EVENING)
    inbox = {k: v for k, v in got.items() if k.startswith("inbox_")}
    assert inbox == {"inbox_error": "RuntimeError", "inbox_ledger_save_error": "OSError", "inbox_dry_run": 0, "inbox_live": 1,
                     "inbox_files_seen": 2, "inbox_processed": 1}
    blitz = {k: v for k, v in got.items() if k.startswith("blitz_")}
    assert len(blitz) == 24 and blitz["blitz_errors"] == 3 and "blitz_worked" not in blitz      # the limit kept the error total
    assert list(blitz)[0] == "blitz_errors"
    for errors in ({}, {"x": "OSError"}, {"x": True}, {"x": 1.5}, {"x": -1}):
        env.directives.run_cycle = lambda now, errs=errors, **kw: {"rounds": 1, "errors": errs}
        assert {k: v for k, v in fls.cycle_start(EVENING).items() if k.startswith("blitz_")} == {"blitz_rounds": 1}, errors
    line = fls._flat(got, None)
    assert "@" not in line and "example-realty" not in line and "555" not in line and "Oak" not in line and "Smith" not in line


def test_the_hook_runs_the_directives_then_the_inbox_then_pacing_refill_ranker_digest_and_enrichment(env, monkeypatch, capsys):
    fls = env.fls
    from engine import close_probability as cp
    order: list[str] = []
    env.directives.run_cycle = lambda now, **kw: order.append("directives") or {"rounds": 1}
    env.inbox.process_inbox = lambda now, **kw: order.append("inbox") or {"files": 2, "deals_added": 1}
    monkeypatch.setattr(fls, "apply_pacing", lambda now: order.append("pacing") or {})
    monkeypatch.setattr(fls, "refill_target", lambda now: order.append("target") or dict(ORCH_TARGET))
    monkeypatch.setattr(fls, "refill", lambda now, **kw: order.append("refill") or {"appended": 4})
    monkeypatch.setattr(cp, "rerank_queue", lambda now, **kw: order.append("rerank") or {"changed": 1})
    monkeypatch.setattr(fls, "_daily_sms_digest", lambda now: order.append("digest") or {})
    monkeypatch.setattr(fls, "weekly_buyer_enrichment", lambda now: order.append("enrichment") or {})
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert order == ["directives", "inbox", "pacing", "target", "refill", "rerank", "digest", "enrichment"]
    parts = line.split()
    for part in ("blitz_rounds=1", "inbox_files=2", "inbox_deals_added=1", "target=320", "target_source=orchestrator", "next_day_cap=160",
                 "overnight=1", "appended=4", "reranked=1"):
        assert part in parts, part
    monkeypatch.setattr(fls, "refill_target", lambda now: {"target": 150, "floor": 150, "next_day_cap": None, "multiple": 2.0, "source": "floor"})
    fls.run_queue_refill_hook(NOON + timedelta(days=4))                                         # Sunday noon: off-hours, by day
    parts = capsys.readouterr().out.split()
    assert {"target=150", "target_source=floor", "next_day_cap=-", "overnight=0"} <= set(parts)


def test_orchestrator_active_reads_its_status_files_age(env, monkeypatch):
    fls = env.fls
    assert not fls.orchestrator_active(EVENING)                                                 # no status file
    for minutes, want in ((0, True), (10, True), (29, True), (31, False), (-3, True), (-10, False)):
        _orchestrator_ran(env, EVENING - timedelta(minutes=minutes))
        assert fls.orchestrator_active(EVENING) is want, minutes
    (env.tmp / "orchestrator_status.json").write_text("{broken")
    assert not fls.orchestrator_active(EVENING)
    (env.tmp / "orchestrator_status.json").write_text(json.dumps({"updated_at": "yesterday"}))
    assert not fls.orchestrator_active(EVENING)
    monkeypatch.delenv("ORCHESTRATOR_STATUS_PATH")
    assert fls.orchestrator_status_path() == fls.ROOT / "state" / "orchestrator_status.json"   # the file the orchestrator writes
    assert _co().STATUS_PATH.name == "orchestrator_status.json"                                # (tests point the orchestrator at scratch)


def test_while_the_orchestrator_runs_the_hooks_defer_their_refill_and_run_everything_else(env, monkeypatch, capsys):
    """scripts/capacity_orchestrator.py refills by capacity itself (its status file is under 30 minutes old): the hook and the watch child
    count refill_deferred=orchestrator and never refill or read Gmail for it, but still run the directives cycle, the research inbox,
    pacing, the ranker, the SMS digest and the weekly enrichment. Once its status goes stale (the timer stopped) they refill again."""
    fls = env.fls
    from engine import close_probability as cp
    order: list[str] = []
    monkeypatch.setattr(fls, "apply_pacing", lambda now: order.append("pacing") or {})
    monkeypatch.setattr(fls, "refill_target", lambda now: dict(ORCH_TARGET))
    monkeypatch.setattr(fls, "refill", lambda *a, **k: (_ for _ in ()).throw(AssertionError("the orchestrator refills")))
    monkeypatch.setattr(fls, "_context", lambda live: (_ for _ in ()).throw(AssertionError("no Gmail read for a deferred refill")))
    monkeypatch.setattr(cp, "rerank_queue", lambda now, **kw: order.append("rerank") or {"changed": 0})
    monkeypatch.setattr(fls, "_daily_sms_digest", lambda now: order.append("digest") or {})
    monkeypatch.setattr(fls, "weekly_buyer_enrichment", lambda now: order.append("enrichment") or {})
    _orchestrator_ran(env, EVENING - timedelta(minutes=5))
    fls.run_queue_refill_hook(EVENING)
    [line] = capsys.readouterr().out.strip().splitlines()
    assert "refill_deferred=orchestrator" in line.split() and {"target=320", "next_day_cap=160", "overnight=1"} <= set(line.split())
    assert order == ["pacing", "rerank", "digest", "enrichment"] and [c[0] for c in env.cycle] == ["blitz", "inbox"]
    order.clear()
    _orchestrator_ran(env, BUSINESS - timedelta(minutes=2))
    res = fls.queue_watch(BUSINESS)
    assert res["refill_deferred"] == "orchestrator" and "eligible" not in res and order == ["rerank"] and len(env.cycle) == 4
    _orchestrator_ran(env, EVENING - timedelta(minutes=45))                                     # stale: the timer stopped
    monkeypatch.setattr(fls, "refill", lambda now, **kw: {"appended": 2})
    fls.run_queue_refill_hook(EVENING)
    line = capsys.readouterr().out
    assert "appended=2" in line and "refill_deferred" not in line


def test_the_orchestrators_entry_points_keep_their_names_parameters_and_shapes(env, monkeypatch):
    """scripts/capacity_orchestrator.py calls _refill_lock(), _context(True), refill(now, target_depth=, max_new=, live=True,
    budget_seconds=, ctx=), rerank(now) and eligible_depth(ctx, now, target) directly: their names, parameters and return shapes are pinned,
    and its own refill_once / eligible_now run against this module."""
    import inspect
    fls, co = env.fls, _co()
    empty = inspect.Parameter.empty

    def sig(fn):
        return [(p.name, p.kind.name, p.default) for p in inspect.signature(fn).parameters.values()]
    assert sig(fls.refill) == [("now", "POSITIONAL_OR_KEYWORD", empty), ("target_depth", "KEYWORD_ONLY", 40), ("max_new", "KEYWORD_ONLY", 15),
                               ("live", "KEYWORD_ONLY", False), ("dry", "KEYWORD_ONLY", False), ("budget_seconds", "KEYWORD_ONLY", None),
                               ("ctx", "KEYWORD_ONLY", None)]
    assert sig(fls._refill_lock) == [] and sig(fls._context) == [("live", "POSITIONAL_OR_KEYWORD", empty)]
    assert sig(fls.rerank) == [("now", "POSITIONAL_OR_KEYWORD", empty)]
    assert sig(fls.eligible_depth) == [(n, "POSITIONAL_OR_KEYWORD", empty) for n in ("ctx", "now", "target")]
    assert sig(fls.refill_target) == sig(fls.is_overnight) == [("now", "POSITIONAL_OR_KEYWORD", empty)]
    assert set(fls.refill_target(NOON)) == {"target", "floor", "next_day_cap", "multiple", "source"}
    with fls._refill_lock() as mine:
        assert mine is True
    monkeypatch.setattr(fls, "_context", lambda live: SimpleNamespace(st={}, live=live))
    got: dict = {}
    monkeypatch.setattr(fls, "refill", lambda now, **kw: got.update(kw) or {"appended": 3, "eligible_after": 9})
    monkeypatch.setattr(fls, "rerank", lambda now: {"reranked": 2})
    from engine import anthropic_dispo_brain, research_inbox
    monkeypatch.setattr(anthropic_dispo_brain,"refill_market",lambda now:{"staged":3})
    monkeypatch.setattr(research_inbox,"process_inbox",lambda now,**kwargs:{"imported":2})
    assert co.refill_once(NIGHT, 300, 100, 35 * 60) == {"appended":3,"appended_deals":3,"appended_partners":0,"eligible_after":9,"reranked":2,"deep_research":{"staged":3},"inbox":{"imported":2}}
    assert {k: got[k] for k in ("target_depth", "max_new", "live", "budget_seconds")} == {"target_depth": 300, "max_new": 100, "live": True,
                                                                                         "budget_seconds": 35 * 60} and got["ctx"].live is True
    monkeypatch.setattr(fls, "eligible_depth", lambda ctx, now, target: 7)
    assert co.eligible_now(NIGHT, 300) == 7
    with fls._refill_lock():
        assert co.refill_once(NIGHT, 300, 100, 60) == {"skipped": "another refill is running"}


# =============================================================================================================================
# 2026-12-04 review fixes: the pages a sold pull needs, the policy's depth knobs over the orchestrator's number, the orchestrator's cooldowns
# and long ticks, a remembered rate limit, the day's listing-provider budget, the for-sale cache, and the blitz / inbox share of the budgets
# =============================================================================================================================
def test_a_sold_pull_starts_only_when_all_its_pages_fit_under_the_ceiling(env, monkeypatch):
    """A full sold pull asks sold_pages_per_pull() pages (600 rows at 200 a page: 3). With 2 calls left under the refill's ceiling it is
    never started (skipped "ceiling", nothing asked, no pull counted), so no house is valued off a pull the ceiling would cut short at
    page 3; with room for all its pages it goes, and a 2-page pull fits under the same 2 calls."""
    fls = env.fls
    asked: list = []
    monkeypatch.setattr(fls, "_fetch_sold", lambda z, days, limit: asked.append(z) or [])
    assert fls.sold_pages_per_pull() == 3
    with fls.provider_call_ceiling(2) as calls:
        sold = fls.SoldComps(NOON, dry=True)
        assert sold.rows("45205") == [] and asked == []
        assert (sold.skipped, sold.pulls, sold.neighbor_pulls, calls["used"], calls["hit"]) == ({"ceiling": 1}, 0, 0, 0, True)
    with fls.provider_call_ceiling(3):
        sold = fls.SoldComps(NOON, dry=True)
        sold.rows("45205")
        assert asked == ["45205"] and (sold.pulls, sold.skipped) == (1, {})
    monkeypatch.setattr(fls, "SOLD_PULL_LIMIT", 2 * fls.SOLD_PAGE)
    asked.clear()
    with fls.provider_call_ceiling(2):
        sold = fls.SoldComps(NOON, dry=True)
        sold.rows("45211")
        assert asked == ["45211"] and sold.pulls == 1


def test_the_policys_floor_and_max_hold_the_orchestrators_number_too(env, monkeypatch):
    """refill_target follows scripts/capacity_orchestrator.py's night_target only inside the policy's own knobs: queue.target_depth_max
    caps it (an operator who lowers the max to save verifier and contact credit is obeyed by every hook and watch refill) and
    queue.target_depth floors it; inside them the number is the orchestrator's own."""
    fls, na, co = env.fls, env.na, _co()
    accounts = [na.Account("primary", "o@example.com", "pw", True), na.Account("pool5", "seat@seats.example.test", "pw")]
    monkeypatch.setattr(na, "load_accounts", lambda: accounts)
    monkeypatch.setattr(na, "account_cap", lambda a, st, now: 200 if a.primary else 110)        # next send day: 310
    monkeypatch.setattr(na, "pause_active", lambda st, now, acct="primary": None)
    night = max(co.NIGHT_FLOOR, co.NIGHT_MULTIPLE * 310)
    assert co.night_target(na.load_state(), NIGHT) == night > 200
    raw = {"queue": {"target_depth": 150, "max_new_per_refill": 40, "target_depth_max": 200}}
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(raw))
    assert fls.refill_target(NIGHT) == {"target": 200, "floor": 200, "next_day_cap": 310, "multiple": float(co.NIGHT_MULTIPLE),
                                        "source": "orchestrator"}
    assert fls.refill_target(NOON)["target"] == 200                                             # by day too: never above the max
    raw["queue"].update(target_depth_max=1000, target_depth=night + 30)          # v6.2c-2: night is 3 x 310 = 930 now (was 775 + 80)
    assert fls.refill_target(NIGHT) == {"target": night + 30, "floor": night + 30, "next_day_cap": 310,
                                        "multiple": float(co.NIGHT_MULTIPLE), "source": "orchestrator"}
    raw["queue"].update(target_depth=150)
    assert fls.refill_target(NIGHT) == {"target": night, "floor": max(150, co.NIGHT_FLOOR), "next_day_cap": 310,
                                        "multiple": float(co.NIGHT_MULTIPLE), "source": "orchestrator"}
    assert co.night_target(na.load_state(), NIGHT) == night                                     # the orchestrator's own rule is untouched



def test_refill_depth_counts_only_verified_supply_and_honors_sender_skips(env, monkeypatch):
    from engine import contact_enrichment
    na, fls = env.na, env.fls
    rows = [{"id":str(i),"to":str(i)+"@example.test"} for i in range(5)]
    rows[2]["email_verdict"] = rows[3]["email_verdict"] = rows[4]["email_verdict"] = fls.SAFE
    monkeypatch.setattr(na,"load_queue",lambda:rows)
    monkeypatch.setattr(contact_enrichment,"cached_verdict",lambda to:{"1":fls.SAFE,"2":fls.CATCH_ALL}.get(to.split("@")[0]))
    ctx=SimpleNamespace(st={"skipped":{"4":"recipient verdict CATCH_ALL_OR_SMS_ONLY"}})
    monkeypatch.setattr(fls,"gated_refusal",lambda item,ctx,now:("permanent","recipient verdict") if na.recipient_skip(ctx.st,item["id"]) else None)
    assert fls.eligible_depth(ctx,NOON,440)==2
