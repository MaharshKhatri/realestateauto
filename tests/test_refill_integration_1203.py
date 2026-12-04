"""engine/free_lead_sourcing.py under the 2026-12-03 rules, end to end over the eight pilot markets of config/pilot_policy.yaml.

A fully faked refill: the Realtor.com rows (homeharvest), the sold comps, the enrichment, the underwriter and the e-mail verifier are
replaced, and nothing leaves the machine (no HTTP, no DNS, no Gmail, no SMTP). The pilot policy is the real file read directly, so the
tiers, the Ohio point-of-sale exclusions and the queue numbers are the ones the VM runs; the state gate is the real config/state_profiles
gate (the Michigan / Wisconsin principal-deal counters read scratch files). Every street, name, phone and address below is invented.
"""
from __future__ import annotations

import copy
import importlib
import math
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
import yaml

from core.config import settings

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
NOON = datetime(2026, 12, 2, 12, 0, tzinfo=ET)          # a Wednesday: inside every state's morning start
POSTAL = "100 Test St, Testville, OH 45999"
MI_PER_DEG = 3958.7613 * math.pi / 180
MARKETS = ("cincinnati", "columbus", "indianapolis", "cleveland", "akron", "dayton", "milwaukee", "detroit")
CITY = {"cincinnati": "Cincinnati", "columbus": "Columbus", "indianapolis": "Indianapolis", "cleveland": "Cleveland", "akron": "Akron",
        "dayton": "Dayton", "milwaukee": "Milwaukee", "detroit": "Detroit"}
# an invented map point per market: every listing of the market sits on it, its renovated sold comps 0.2 mile north
POINT = {k: (39.0 + i * 0.5, -84.0 - i * 0.5) for i, k in enumerate(MARKETS)}


def raw_policy() -> dict:
    """config/pilot_policy.yaml as written (the file the VM reads; quant_pricing adds only the selector's name check)."""
    return yaml.safe_load((ROOT / "config" / "pilot_policy.yaml").read_text(encoding="utf-8"))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    drops = tmp_path / "drops"
    drops.mkdir()
    for name, value in (("NATIONAL_AUTOPILOT_DROPS", drops), ("NATIONAL_AUTOPILOT_STATE_DIR", tmp_path / "nastate"),
                        ("NATIONAL_AUTOPILOT_LOGS", tmp_path / "logs"), ("LEAD_SOURCING_STATE_DIR", tmp_path / "state"),
                        ("LEAD_SOURCING_DB", tmp_path / "state" / "ledger.db"), ("EMAIL_VERIFY_CACHE", tmp_path / "verify.db"),
                        ("CEO_STATE_DIR", tmp_path / "ceo"), ("BUYER_SOURCING_STATE_DIR", tmp_path / "bs_state"),
                        ("BUYER_SOURCING_DATA_DIR", tmp_path / "bs_data"), ("PUBLIC_DATA_STATE_DIR", tmp_path / "pd_state"),
                        ("PUBLIC_DATA_CACHE_DB", tmp_path / "pd_state" / "cache.db"), ("RESEARCH_USAGE_DB", tmp_path / "research_usage.db")):
        monkeypatch.setenv(name, str(value))
    for key in list(os.environ):
        if key.startswith("POOL_SMTP_"):
            monkeypatch.delenv(key)
    for key in ("HUNTER_API_KEY", "SERPER_API_KEY", "APIFY_API_TOKEN", "MEV_API_KEY", "EMAILABLE_API_KEY", "CAMPAIGNKIT_API_KEY", "TAVILY_API_KEY",
                "JINA_API_KEY", "FIRECRAWL_API_KEY", "MILLIONVERIFIER_API_KEY", "RENTCAST_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SMTP_USER", "operator@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcdabcdabcdabcd")
    sys.modules.pop("scripts.national_autopilot", None)
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        na = importlib.reload(importlib.import_module("national_autopilot"))
    finally:
        sys.path.remove(str(ROOT / "scripts"))
    from engine import mi_deal_counter, wi_deal_counter
    monkeypatch.setattr(mi_deal_counter, "COUNTER_PATH", tmp_path / "mi_principal_deals.json")
    monkeypatch.setattr(wi_deal_counter, "COUNTER_PATH", tmp_path / "wi_principal_deals.json")
    monkeypatch.setattr(na, "read_sent_index", lambda days=45, now=None, account=None: na.SentIndex())
    monkeypatch.setattr(na, "imap_connect", lambda account=None: (_ for _ in ()).throw(OSError("no IMAP in tests")))
    monkeypatch.setattr(na, "mail_self", lambda subject, body: (_ for _ in ()).throw(AssertionError("no mail in these tests")))
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)
    monkeypatch.setattr(na, "disk_ok", lambda path=None: True)
    monkeypatch.setitem(settings(), "operator", {"name": "Test Operator", "company_name": "", "phone": "", "email": "", "mailing_address": POSTAL})
    from engine import free_lead_sourcing as fls
    from engine import quant_pricing as qp
    raw = raw_policy()
    monkeypatch.setattr(qp, "pilot_policy", lambda: copy.deepcopy(raw))
    fls.reset_run_state()
    fls.reset_buyer_density()
    monkeypatch.setattr(fls, "policy", lambda: fls.normalize_policy(copy.deepcopy(raw)))
    monkeypatch.setattr(fls, "_http", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no HTTP in tests")))
    monkeypatch.setattr(fls, "_realtor_robots", lambda: (True, "allowed"))
    monkeypatch.setattr(fls, "_fetch_address", lambda loc: (_ for _ in ()).throw(AssertionError("every listing carries its own evidence")))
    rentcast_calls: list = []
    fake_rc = SimpleNamespace(pull_market=lambda market, **kw: rentcast_calls.append((market["key"], kw)) or [], last_report=lambda: {})
    import engine
    monkeypatch.setitem(sys.modules, "engine.rentcast_supply", fake_rc)
    monkeypatch.setattr(engine, "rentcast_supply", fake_rc, raising=False)
    yield SimpleNamespace(fls=fls, na=na, qp=qp, raw=raw, tmp=tmp_path, rc=rentcast_calls, rc_module=fake_rc)
    fls.reset_run_state()
    fls.reset_buyer_density()


# -- fake sources --------------------------------------------------------------------------------------------------------------------------
def row(market: str, n: int, *, zip_: str | None = None, city: str | None = None, desc: str = "Sold as-is, needs updating.", dom: int = 60,
        price: int = 100_000, cut: bool = False, email: str | None = None) -> dict:
    """A normalized homeharvest for-sale row in the market's first ZIP, one agent per listing (the queue keeps one item per recipient)."""
    from engine import free_lead_sourcing as fls
    m = fls.normalize_policy(raw_policy())["markets"][market]
    lat, lon = POINT[market]
    agent = email or f"agent.{market}{n}@example-realty.com"
    raw = {"advertisers": [{"type": "seller", "name": f"Test Agent{chr(65 + n % 26)}", "email": agent,
                            "phones": [{"number": f"5135550{100 + n:03d}", "primary": True}],
                            "office": {"name": "Example Realty", "email": "office@example-realty.com"},
                            "broker": {"name": "Example Realty"}}],
           "details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": [], "flags": {},
           "location": {"county": {"name": m["county"], "fips_code": m["county_fips"]}}}
    return {"address": f"{100 + n} {market.title()} Test St", "city": city or CITY[market], "state": m["state"], "zip": zip_ or m["zips"][0],
            "property_type": "single_family", "list_price": price, "days_on_market": dom, "status": "for_sale", "mls_status": "Active",
            "description": desc, "raw": raw, "price_reduced": cut or None, "original_list_price": None, "year_built": 1950, "sqft": 1200, "beds": 3,
            "baths": 1.0, "property_id": f"P-{market}-{n}", "url": "https://example.com/x", "estimated_value": 150_000,
            "distress_keywords": ["as-is"], "last_sale_price": None, "last_sale_date": None, "lat": lat + n * 1e-5, "lon": lon}


def sold_rows(market: str, zip_: str) -> list[dict]:
    """Three renovated resales 0.2 mile from the market's point, $150 per sq ft (a $180,000 after-repair value for 1,200 sq ft)."""
    from engine import free_lead_sourcing as fls
    state = fls.normalize_policy(raw_policy())["markets"][market]["state"]
    lat, lon = POINT[market]
    return [{"address": f"{n} Comp Ave", "city": CITY[market], "state": state, "zip": zip_, "lat": lat + 0.2 / MI_PER_DEG, "lon": lon,
             "property_type": "single_family", "sqft": 1200, "year_built": 1950, "sold_price": 180_000,
             "sold_date": (date(2026, 10, 1) + timedelta(days=n)).isoformat(), "description": "Fully renovated with a new kitchen and baths.",
             "mls": "TESTMLS", "property_id": f"S-{market}-{n}", "raw": {}} for n in (1, 2, 3)]


def wire(env, monkeypatch, rows_by_zip: dict[str, list[dict]]):
    """The listing pull, sold pull, enrichment, block check, underwriter and verifier, all local. Records the pull order and every built item."""
    fls = env.fls
    pulled: list[str] = []
    real_pull = fls.pull_listings
    monkeypatch.setattr(fls, "pull_listings", lambda key, **kw: pulled.append(key) or real_pull(key, **kw))
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda z, lo, hi, limit: [dict(r) for r in rows_by_zip.get(z, [])])
    zip_market = {z: k for k, m in fls.normalize_policy(raw_policy())["markets"].items() for z in m["zips"]}
    sold_asked: list[str] = []

    def fetch_sold(z, days, limit):
        sold_asked.append(z)
        return sold_rows(zip_market[z], z) if z in rows_by_zip else []
    monkeypatch.setattr(fls, "_fetch_sold", fetch_sold)
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: {"parcel": {"owner_kind": "individual"}, "block_reason": None,
                                                                "fmr": {"rents": {"3": 1200}}, "flood": {"status": "clear"}, "velocity": {"haircut_pct": 0.0}})
    monkeypatch.setattr(fls, "_pilot_block", lambda **kw: None)
    monkeypatch.setattr(fls, "_underwriter_ready", lambda: True)
    monkeypatch.setattr(fls, "_dual_exit", lambda **kw: {"viable": True, "buyer_max": 120_000, "exit": "flip", "reach": 0.8})
    monkeypatch.setattr(fls, "verify_email", lambda e: fls.SAFE)
    built: list[dict] = []
    real_build = fls.build_deal_item
    monkeypatch.setattr(fls, "build_deal_item", lambda c, **kw: built.append(real_build(c, **kw)) or built[-1])
    return SimpleNamespace(pulled=pulled, built=built, sold_asked=sold_asked)


def wisconsin_at_its_limit(env):
    """Four Wisconsin principal deals in the last 12 months: the state gate stops all automated Wisconsin outreach (a REAL refusal)."""
    from engine import wi_deal_counter
    for i in range(4):
        wi_deal_counter.record(f"Test deal {i}", when=(date.today() - timedelta(days=10 + i)).isoformat())


# =============================================================================================================================
# the Ohio point-of-sale suburbs
# =============================================================================================================================
def test_the_policys_cleveland_exclude_cities_are_the_snipers_point_of_sale_list(env):
    bpd = env.fls._sniper()
    listed = {c.strip().lower() for c in env.raw["markets"]["cleveland"]["exclude_cities"]}
    assert listed == {c.lower() for c in bpd.OH_POS_SUBURB_BLOCK["cities"]}
    assert set(bpd.OH_POS_SUBURB_BLOCK["zips"]) <= set(env.raw["markets"]["cleveland"]["exclude_zips"])
    pol = env.fls.normalize_policy(env.raw)["markets"]["cleveland"]
    assert pol["tier"] == 2 and {c.lower() for c in pol["exclude_cities"]} == listed and pol["exclude_zips"] == env.raw["markets"]["cleveland"]["exclude_zips"]


@pytest.mark.parametrize("city,zip_,why", [("Garfield Heights", "44105", "policy"), ("garfield heights", "44128", "policy"),
                                           ("East Cleveland", "44112", "policy"), ("Shaker Heights", "44120", "policy"),
                                           ("Cleveland", "44105", None), ("Columbus", "43205", None)])
def test_excluded_area_reads_the_policy_before_anything_else(env, city, zip_, why):
    state = "OH"
    assert env.fls.excluded_area({"city": city, "zip": zip_, "state": state, "market": "cleveland" if zip_.startswith("441") else "columbus"}) == why


def test_the_snipers_list_still_holds_while_the_policy_is_off(env, monkeypatch):
    monkeypatch.setattr(env.qp, "pilot_policy", lambda: {})
    assert env.fls.excluded_area({"city": "Euclid", "zip": "44117", "state": "OH", "market": "cleveland"}) == "oh_pos_suburb"
    assert env.fls.excluded_area({"city": "Cleveland", "zip": "44105", "state": "OH"}) is None
    monkeypatch.setattr(env.fls, "_sniper", lambda: (_ for _ in ()).throw(ImportError("no sniper")))
    assert env.fls.excluded_area({"city": "Cleveland", "zip": "44105", "state": "OH"}) == "check_failed"      # can't tell in Ohio: out
    assert env.fls.excluded_area({"city": "Detroit", "zip": "48204", "state": "MI"}) is None


def test_a_point_of_sale_suburb_listing_is_never_appended_texted_or_quarantined(env, monkeypatch):
    """Three Garfield Heights listings inside Cleveland's 44105 (the city shares the ZIP), one per route the refill has (a safe address, a
    catch-all with a phone, an invalid address): none is enriched, verified, queued, texted or quarantined. A Cleveland listing in the same
    ZIP is appended."""
    na, fls = env.na, env.fls
    rows = [row("cleveland", 1, city="Garfield Heights", email="safe.agent@example-realty.com", desc="Estate sale, as-is.", dom=150, cut=True),
            row("cleveland", 2, city="Garfield Heights", email="catchall@example-homes.com"),
            row("cleveland", 3, city="Garfield Heights", email="invalid@example-group.com"),
            row("cleveland", 4)]
    w = wire(env, monkeypatch, {"44102": rows})
    verdicts = {"catchall@example-homes.com": fls.CATCH_ALL, "invalid@example-group.com": fls.INVALID}
    asked: list[str] = []
    monkeypatch.setattr(fls, "verify_email", lambda e: asked.append(e) or verdicts.get(e, fls.SAFE))
    enriched: list[str] = []
    real_enrich = fls._enrich
    monkeypatch.setattr(fls, "_enrich", lambda record, budget: enriched.append(record["city"]) or real_enrich(record, budget))
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False)
    assert counts["excluded_area"] == 3 and counts["appended"] == 1 and counts["sms_only"] == 0 and counts["quarantined"] == 0, counts
    assert enriched == ["Cleveland"] and asked == [rows[3]["raw"]["advertisers"][0]["email"]]
    [item] = na.load_queue()
    assert item["city"] == "Cleveland" and item["market_key"] == "cleveland" and item["market_tier"] == 2
    assert not fls.sms_queue_path().exists() and not fls.quarantine_path().exists()
    assert all(r["city"] != "Garfield Heights" for r in (i for i in w.built))


# =============================================================================================================================
# the eight-market dry run: tiers, quotas, a gated market, the point-of-sale row
# =============================================================================================================================
def test_a_dry_refill_over_the_eight_markets_fills_tier_one_first_and_skips_a_gated_market(env, monkeypatch):
    na, fls = env.na, env.fls
    assert tuple(env.raw["markets"]) == MARKETS
    wisconsin_at_its_limit(env)                                                 # Milwaukee: the real state gate refuses Wisconsin today
    pol = fls.normalize_policy(env.raw)
    rows_by_zip = {pol["markets"][k]["zips"][0]: [row(k, n) for n in range(1, 11)] for k in MARKETS}
    rows_by_zip["44102"].insert(0, row("cleveland", 20, zip_="44102", city="Garfield Heights", desc="Estate sale, sold as-is, cash only.",
                                       dom=150, cut=True))
    w = wire(env, monkeypatch, rows_by_zip)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert counts["markets_gated"] == 1 and "milwaukee" not in w.pulled
    assert w.pulled == ["cincinnati", "columbus", "indianapolis", "cleveland", "akron", "dayton", "detroit"]          # tier 1 first, file order
    assert fls.refill_quotas(40, w.pulled) == {"cincinnati": 8, "columbus": 8, "indianapolis": 8, "cleveland": 4, "akron": 4, "dayton": 4,
                                               "detroit": 4}
    assert (counts["appended"], counts["eligible_after"], counts["excluded_area"], counts["errors"]) == (40, 40, 1, 0), counts
    per_market = [i["market_key"] for i in w.built]
    assert per_market == ["cincinnati"] * 8 + ["columbus"] * 8 + ["indianapolis"] * 8 + ["cleveland"] * 4 + ["akron"] * 4 + ["dayton"] * 4 + \
        ["detroit"] * 4
    assert all(i["market_tier"] == (1 if i["market_key"] in ("cincinnati", "columbus", "indianapolis") else 2) for i in w.built)
    assert all(i["boost"] == i["close_score"] and i["close_reasons"] for i in w.built)
    assert all(i["city"] != "Garfield Heights" for i in w.built)
    assert sorted(set(w.sold_asked)) == sorted(pol["markets"][k]["zips"][0] for k in w.pulled)                     # one sold pull per ZIP
    assert counts["contact_lookups"] == 0 and env.rc == []                                                    # every market had 10 rows
    assert not na.QUEUE_PATH.exists() and not fls.sms_queue_path().exists() and not fls.quarantine_path().exists()
    assert not fls.ledger_path().exists() and not fls.run_state_path().exists()                              # a dry run writes nothing
    line = fls._flat(counts, None)
    assert "@" not in line and "Test St" not in line and "markets_gated=1" in line


@pytest.mark.parametrize("market", ["detroit", "milwaukee", "cleveland", "indianapolis"])
def test_the_real_touch1_body_passes_the_real_state_gate_in_the_new_markets(env, market):
    """The opener a refill writes for a house in each new market's state clears engine.send_state_gate as a price-free listing inquiry
    (real config/state_profiles.yaml; the Michigan / Wisconsin principal-deal counters read an empty scratch file), carries no money, and
    passes the sender's own copy rules and the linter. Indiana's carries its statutory sentence and the legal name."""
    from engine import send_state_gate as sg
    na, fls = env.na, env.fls
    m = fls.normalize_policy(env.raw)["markets"][market]
    c = {"agent_name": "Quinn Sample", "street": "123 Example St", "city": CITY[market], "state": m["state"], "zip": m["zips"][0]}
    body = fls.touch1_listing_body(c)
    rules = na.state_rules()
    scratch = env.tmp / "empty_principal_deals.json"
    for z in m["zips"]:
        why = sg.blocked_reason(m["state"], sg.LISTING_INQUIRY, na.clean_footer(body), rules, zip=z, city=CITY[market], counter_path=scratch)
        assert why is None, (market, z, why)
    assert "$" not in body and na.copy_problems(na.clean_footer(body)) == [] and not fls._hc().lint(body)
    if m["state"] == "IN":
        assert body.startswith(sg.disclosure_lines("IN", rules)[0]) and fls.legal_name() in body
    item = fls.build_deal_item({**c, "agent_email": "quinn.sample@example-realty.com", "email_verdict": fls.SAFE, "ask": 100_000,
                                "office": {"name": "Example Realty", "email": "office@example-realty.com"}, "broker": {"name": "Example Realty"},
                                "raw": {"details": [{"category": "Interior", "text": ["Bedrooms: 3"]}], "tags": [], "flags": {},
                                        "description": {"text": "Sold as-is."}}, "market": market},
                               source=fls.SOURCE, id_prefix="FLS", now=NOON, buyer_density={})
    assert na.state_block({**item, "held": False}) is None and item["market_tier"] == 2 - (market == "indianapolis")


# =============================================================================================================================
# the RentCast top-up
# =============================================================================================================================
def _rc_cand(market: str, n: int, **over) -> dict:
    """A candidate in free_lead_sourcing._candidate's shape, as engine.rentcast_supply returns them."""
    from engine import free_lead_sourcing as fls
    m = fls.normalize_policy(raw_policy())["markets"][market]
    return fls._candidate({**row(market, n), **over}, m)


def test_a_thin_market_is_topped_up_from_rentcast_deduped_and_counted(env, monkeypatch):
    na, fls = env.na, env.fls
    pol = fls.normalize_policy(env.raw)
    cin = pol["markets"]["cincinnati"]["zips"][0]
    w = wire(env, monkeypatch, {cin: [row("cincinnati", n) for n in (1, 2)]})                  # 2 listings: thin
    extra = {"cincinnati": [_rc_cand("cincinnati", 1), _rc_cand("cincinnati", 30), _rc_cand("cincinnati", 31, zip="99999"),
                            _rc_cand("cincinnati", 32, state="IN")]}
    env.rc_module.pull_market = lambda market, **kw: env.rc.append((market["key"], kw)) or [dict(c) for c in extra.get(market["key"], [])]
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert [k for k, _kw in env.rc] == list(w.pulled) and all(kw == {"now": NOON, "dry": True, "reason": "thin"} for _k, kw in env.rc)
    assert counts["rentcast_candidates"] == 1 and counts["appended"] == 3, counts                         # the duplicate street and the
    assert sorted(i["street"] for i in w.built) == ["101 Cincinnati Test St", "102 Cincinnati Test St", "130 Cincinnati Test St"]  # off-market rows: no


def test_no_rentcast_pull_is_bought_once_the_refill_is_out_of_time(env, monkeypatch):
    """2026-12-04 review: rentcast_topup ran right after pull_listings with no deadline check: when the run's time ran out during the Realtor
    pull, the market looked thin and a paid RentCast pull was claimed that the run could no longer work. Now a market past the deadline
    asks RentCast nothing (the next run's pull, or today's cached rows, serve it)."""
    fls = env.fls
    pol = fls.normalize_policy(env.raw)
    cin = pol["markets"]["cincinnati"]["zips"][0]
    clock = [1000.0]
    monkeypatch.setattr(fls, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda s: None))
    w = wire(env, monkeypatch, {cin: [row("cincinnati", 1)]})                                    # one listing: a thin market
    real_pull = fls.pull_listings

    def slow_pull(key, **kw):
        out = real_pull(key, **kw)
        clock[0] += 10_000                                                                     # the pull used up the run's whole budget
        return out
    monkeypatch.setattr(fls, "pull_listings", slow_pull)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True, budget_seconds=600)
    assert env.rc == [] and not counts.get("rentcast_candidates")
    assert w.pulled == ["cincinnati"]                                                          # the first market only, then out of time


def test_while_realtor_is_paused_every_market_still_asks_rentcast(env, monkeypatch):
    """A paused provider no longer ends the market loop: no Realtor.com pull is made, and every market asks RentCast (reason "paused")."""
    fls = env.fls
    w = wire(env, monkeypatch, {})
    monkeypatch.setattr(fls, "provider_blocked", lambda: "provider refused earlier (refused:ProviderBlocked): paused until tomorrow")
    monkeypatch.setattr(fls, "_fetch_for_sale", lambda *a: (_ for _ in ()).throw(AssertionError("no Realtor.com request while paused")))
    det = _rc_cand("detroit", 7)
    fls._store(fls.SOLD_CACHE_KEY + det["zip"], fls._slimmed(sold_rows("detroit", det["zip"])), NOON)       # comps from the cache only
    env.rc_module.pull_market = lambda market, **kw: env.rc.append((market["key"], kw["reason"])) or ([dict(det)] if market["key"] == "detroit" else [])
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert [k for k, _r in env.rc] == ["cincinnati", "columbus", "indianapolis", "cleveland", "akron", "dayton", "milwaukee", "detroit"]
    assert {r for _k, r in env.rc} == {"paused"} and counts["rentcast_candidates"] == 1 and counts["appended"] == 1, counts
    assert counts["provider"] == "refused" and w.pulled == [] and w.sold_asked == [] and counts["sold_cache_hits"] == 1
    assert [i["street"] for i in w.built] == ["107 Detroit Test St"] and w.built[0]["market_tier"] == 2


def test_rentcast_supply_meets_the_same_listing_screen_as_a_realtor_row(env, monkeypatch):
    """A RentCast candidate arrives already shaped (it never meets screen_listing): screen_candidate holds it to the same exclusions (REO /
    bank-owned, an institutional seller or iBuyer, a new build, a fresh listing with no cut, the ask band, the unit range, the type)."""
    fls = env.fls
    pol = fls.normalize_policy(env.raw)
    good = _rc_cand("columbus", 40)
    assert fls.screen_candidate(good, pol, now=NOON) is None
    bad = {"reo": _rc_cand("columbus", 41, description="Bank owned. Sold as-is, no seller disclosures."),
           "institutional": _rc_cand("columbus", 42, raw={**row("columbus", 42)["raw"], "advertisers": [{
               "type": "seller", "name": "Test Agent", "email": "agent@example-realty.com", "office": {"name": "Opendoor Brokerage LLC"},
               "broker": {"name": "Opendoor Brokerage LLC"}}]}),
           "new_construction": _rc_cand("columbus", 43, description="New construction, builder's warranty."),
           "fresh": _rc_cand("columbus", 44, days_on_market=10),
           "price": _rc_cand("columbus", 45, list_price=400_000),
           "units": {**_rc_cand("columbus", 46), "units": 6},
           "type": {**_rc_cand("columbus", 47), "property_type": "condos"}}
    for why, c in bad.items():
        assert fls.screen_candidate(c, pol, now=NOON) == why, why
    pol_zip = pol["markets"]["columbus"]["zips"][0]
    w = wire(env, monkeypatch, {pol_zip: []})
    env.rc_module.pull_market = lambda market, **kw: [dict(c) for c in [good, *bad.values()]] if market["key"] == "columbus" else []
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert counts["rentcast_candidates"] == 1 and counts["rentcast_screened_out"] == len(bad) and counts["appended"] == 1, counts
    assert [i["street"] for i in w.built] == ["140 Columbus Test St"]


def test_a_rentcast_multi_family_with_no_unit_count_is_two_units_and_never_priced_as_a_house(env, monkeypatch):
    """engine.rentcast_supply leaves a Multi-Family with no stated count at units None ("the refill's 2-4-unit rule decides it"): read as
    units_of reads a Realtor.com row (2), it passes the screen and lands in needs_comps; it is never valued off single-family sales."""
    fls = env.fls
    pol = fls.normalize_policy(env.raw)
    multi = {**_rc_cand("dayton", 50), "units": None, "property_type": "multi_family"}
    single = {**_rc_cand("dayton", 51), "units": None, "property_type": "single_family"}
    assert (fls.candidate_units(multi), fls.candidate_units(single), fls.candidate_units({"property_type": "condos"})) == (2, 1, None)
    assert fls.screen_candidate(multi, pol, now=NOON) is None and fls.screen_candidate({**multi, "units": 2.5}, pol, now=NOON) == "units"
    w = wire(env, monkeypatch, {pol["markets"]["dayton"]["zips"][0]: []})          # no Realtor.com rows there; its sold comps are
    env.rc_module.pull_market = lambda market, **kw: [dict(multi), dict(single)] if market["key"] == "dayton" else []
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert (counts["rentcast_candidates"], counts["needs_comps"], counts["appended"]) == (2, 1, 1), counts
    assert [(i["street"], i["units"]) for i in w.built] == [("151 Dayton Test St", 1)]


@pytest.mark.parametrize("broken", ["missing", "no_function", "raises"])
def test_rentcast_trouble_is_never_a_refill_problem(env, monkeypatch, broken):
    fls = env.fls
    import engine
    if broken == "missing":
        monkeypatch.setitem(sys.modules, "engine.rentcast_supply", None)                               # import fails: ImportError
        monkeypatch.delattr(engine, "rentcast_supply", raising=False)
    elif broken == "no_function":
        monkeypatch.delattr(env.rc_module, "pull_market")
    else:
        env.rc_module.pull_market = lambda market, **kw: (_ for _ in ()).throw(RuntimeError("rentcast down"))
    assert fls.rentcast_topup({"key": "cincinnati", "state": "OH", "zips": ["45205"]}, now=NOON, dry=True, reason="thin") == []
