"""v7.0c (2026-12-11, after v7.0b went live): the refill pulled 356 listings, 329 of them duplicates, added 0 and never reached the 17 spillover
markets; the paid contact searches were used up; the Dec 10 ready deal had 15 shortlisted buyers and 0 pitched. These tests pin the fixes:
a spillover reserve of provider calls and time, a free roster fallback that needs no office e-mail, and buyer pitches that can never go
leaving the pending lane so the shortlist blast stages buyers that can."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from engine import buyer_shortlist as bs
from engine import deal_ledger, desk_dispatch, desk_state
from test_auto_negotiator import hub  # noqa: F401 - fixture
from test_refill_integration_1203 import FIRST, NOON, SPILL, env, row, wire  # noqa: F401 - fixture re-exported
from test_v52_autonomous_sms import NOW, live  # noqa: F401 - fixture
from test_v56_metro_dispatch import desk  # noqa: F401 - fixture

REAL_FITS = deal_ledger.fits_buyer

UTC = timezone.utc


# -- spillover reserve ---------------------------------------------------------------------------------------------------------------
def test_the_spillover_reserve_reads_the_env_and_is_clamped(monkeypatch):
    from engine import free_lead_sourcing as fls
    monkeypatch.delenv("SPILLOVER_RESERVE", raising=False)
    assert fls.spillover_reserve() == fls.SPILLOVER_RESERVE == 0.35
    monkeypatch.setenv("SPILLOVER_RESERVE", "0")
    assert fls.spillover_reserve() == 0.0
    monkeypatch.setenv("SPILLOVER_RESERVE", "5")
    assert fls.spillover_reserve() == 0.8
    monkeypatch.setenv("SPILLOVER_RESERVE", "junk")
    assert fls.spillover_reserve() == 0.35


def test_the_spillover_markets_start_at_a_different_market_each_hour():
    from engine import free_lead_sourcing as fls
    ms = [{"key": k} for k in ("a", "b", "c")]
    t = datetime(2026, 12, 11, 7, tzinfo=UTC)
    first = [m["key"] for m in fls.rotate_spillover(ms, t)]
    second = [m["key"] for m in fls.rotate_spillover(ms, t + timedelta(hours=1))]
    assert sorted(first) == sorted(second) == ["a", "b", "c"] and first != second


def test_tiers_one_and_two_cannot_spend_the_calls_the_spillover_markets_need(env, monkeypatch):
    """Every tier 1-2 listing is one we already have (the morning of 2026-12-11). Without the reserve the first pass used every provider
    call and the spillover markets were never asked; with it the spillover markets are pulled and append their houses."""
    fls = env.fls
    rows_by_zip = {}
    pol = fls.normalize_policy(env.raw)
    for k in FIRST:
        for z in pol["markets"][k]["zips"]:
            rows_by_zip[z] = []                                   # nothing new in tiers 1-2
    for k in SPILL:
        rows_by_zip[pol["markets"][k]["zips"][0]] = [row(k, n, dom=90) for n in (1, 2)]
    w = wire(env, monkeypatch, rows_by_zip)
    real_fetch = fls._fetch_for_sale

    def counted(z, lo, hi, limit):
        fls._CALLS["used"] = int(fls._CALLS["used"]) + 1         # one provider call per ZIP asked, like _provider_scrape
        return real_fetch(z, lo, hi, limit)
    monkeypatch.setattr(fls, "_fetch_for_sale", counted)
    tier12_zips = sum(len(pol["markets"][k]["zips"]) for k in FIRST)
    monkeypatch.setattr(fls, "PROVIDER_CALLS_PER_RUN", tier12_zips)  # exactly enough for every tier 1-2 ZIP and nothing more

    monkeypatch.setattr(fls, "SPILLOVER_RESERVE", 0.0)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert not set(SPILL) & set(w.pulled) and counts.get("spillover_appended", 0) == 0

    w.pulled.clear()
    monkeypatch.setattr(fls, "SPILLOVER_RESERVE", 0.35)
    counts = fls.refill(NOON, target_depth=150, max_new=40, live=False, dry=True)
    assert set(SPILL) & set(w.pulled), w.pulled
    assert counts["spillover_markets"] >= 1 and counts["spillover_appended"] >= 1, counts


# -- free contact fallback -----------------------------------------------------------------------------------------------------------
def test_the_roster_sites_skip_webmail_portals_and_repeats():
    from engine import contact_enrichment as ce
    assert ce.roster_sites("", ["gmail.com", "zillow.com", "samplecrest-realty.com", "samplecrest-realty.com", "other-realty.com",
                                "third-realty.com"]) == ["samplecrest-realty.com", "other-realty.com"]


def _roster(monkeypatch, pages):
    from engine import contact_enrichment as ce, free_lead_sourcing as fls, public_data_enricher as pde
    store: dict = {}
    monkeypatch.setattr(fls, "_cached", lambda k, now=None, **kw: store.get(k))
    monkeypatch.setattr(fls, "_store", lambda k, v, now=None: store.__setitem__(k, v))
    monkeypatch.setattr(pde, "_robots_decision", lambda url: (True, "", False))
    monkeypatch.setattr(pde, "_pace", lambda host, source: None)
    fetched: list[str] = []

    class R:
        status_code = 200

        def __init__(self, text):
            self.text = text

    def transport(method, url, **kw):
        fetched.append(url)
        return R(pages.get(url, ""))
    monkeypatch.setattr(pde, "TRANSPORT", transport)
    paid: list[str] = []
    for name in ("_hunter", "_serper", "_tavily"):
        monkeypatch.setattr(ce, name, lambda *a, _n=name, **k: paid.append(_n))
    monkeypatch.setattr(ce, "_verifier_down", lambda: False)
    monkeypatch.setattr(ce, "_verify", lambda e: "SAFE_TO_EMAIL")
    return ce, fetched, paid, store


def test_a_free_only_lookup_reads_the_learned_office_site_and_buys_nothing(monkeypatch):
    ce, fetched, paid, _ = _roster(monkeypatch, {"https://samplecrest-realty.com/agents": "Quinn Sample quinn.sample@samplecrest-realty.com"})
    got = ce.find_agent_email("Quinn Sample", brokerage="Samplecrest Realty", office_domain=None, state="OH", phone="4195550100",
                              want_phone=False, roster_domains=["samplecrest-realty.com"], free_only=True)
    assert got["email"] == "quinn.sample@samplecrest-realty.com" and got["source"] == "roster"
    assert paid == [] and fetched[0] == "https://samplecrest-realty.com/agents"
    got = ce.find_agent_email("Lee Nobody", brokerage="Samplecrest Realty", state="OH", phone="4195550100", want_phone=False,
                              roster_domains=["samplecrest-realty.com"], free_only=True)
    assert got["email"] is None and paid == [] and "free_only" in got["reasons"]


def test_on_a_catch_all_office_domain_only_the_agents_webmail_on_the_roster_counts(monkeypatch):
    ce, _fetched, paid, _ = _roster(monkeypatch, {"https://samplecrest-realty.com/agents":
                                                  "Quinn Sample quinn.sample@samplecrest-realty.com or quinnsample@gmail.com"})
    got = ce.find_agent_email("Quinn Sample", brokerage="Samplecrest Realty", state="OH", phone="4195550100", want_phone=False,
                              exclude=["samplecrest-realty.com"], roster_domains=["samplecrest-realty.com"], free_only=True)
    assert got["email"] == "quinnsample@gmail.com" and paid == []


def test_the_refill_learns_a_brokerages_domain_from_any_of_its_listings(monkeypatch):
    from engine import free_lead_sourcing as fls
    store: dict = {}
    monkeypatch.setattr(fls, "_cached", lambda k, now=None, **kw: store.get(k))
    monkeypatch.setattr(fls, "_store", lambda k, v, now=None: store.__setitem__(k, v))
    now = datetime(2026, 12, 11, 12, tzinfo=UTC)
    fls.learn_office_domain({"office": {"name": "Samplecrest Realty, LLC", "email": ""}, "agent_email": "lee@samplecrest-realty.com"}, now)
    fls.learn_office_domain({"office": {"name": "Webmail Homes", "email": ""}, "agent_email": "pat@gmail.com"}, now)
    assert fls.roster_domains_for({"office": {"name": "Samplecrest Realty"}, "agent_email": "quinn@gmail.com"}, now) == ["samplecrest-realty.com"]
    assert fls.roster_domains_for({"office": {"name": "Webmail Homes"}, "agent_email": ""}, now) == []
    assert fls.roster_domains_for({"office": {}, "agent_email": "q@own-site-realty.com"}, now) == ["own-site-realty.com"]


# -- buyers: an unsendable pitch leaves the pending lane, the blast runs again -------------------------------------------------------
def test_a_pitch_outside_the_buyers_box_is_retired_not_left_pending(desk, monkeypatch):
    monkeypatch.setattr(deal_ledger, "fits_buyer", REAL_FITS)         # the shared fixture stubs it True
    desk.stage("capped@buyers.test")
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        d = doc["deals"][desk.key]
        d.setdefault("facts", {})["price_floor"] = 150_000
        d["buyers"]["capped@buyers.test"]["max_price"] = 90_000
    accts = [desk.na.Account("pool1", "pool1@example.com", "pw", True)]
    assert desk_dispatch.dispatch(NOW, accts, {"sends": [], "accounts": {}}, {"pool1": 0}, {"pool1": 24}) is None
    a = next(iter(deal_ledger.doc()["deals"][desk.key]["actions"].values()))
    assert a["status"] == "skipped" and a["last_skip"] == "buy_box_mismatch" and desk.sent == []


def test_a_pitch_to_a_buyer_missing_from_the_deal_is_retired_with_its_reason(desk):
    desk.stage("ghost@buyers.test")
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        doc["deals"][desk.key]["buyers"].pop("ghost@buyers.test", None)
    accts = [desk.na.Account("pool1", "pool1@example.com", "pw", True)]
    desk_dispatch.dispatch(NOW, accts, {"sends": [], "accounts": {}}, {"pool1": 0}, {"pool1": 24})
    a = next(iter(deal_ledger.doc()["deals"][desk.key]["actions"].values()))
    assert a["status"] == "skipped" and a["last_skip"] == "not_on_deal_buyer_list"


def test_a_mailbox_cap_skip_stays_pending(desk):
    desk.stage("good@buyers.test")
    accts = [desk.na.Account("pool1", "pool1@example.com", "pw", True)]
    desk_dispatch.dispatch(NOW, accts, {"sends": [], "accounts": {}}, {"pool1": 24}, {"pool1": 24})
    a = next(iter(deal_ledger.doc()["deals"][desk.key]["actions"].values()))
    assert a["status"] == "pending"


def _ready_deal(now, **extra):
    t = now - timedelta(hours=10)
    return {"stage": "OFFER_SENT", "agent_email": "agent@listing.test", "accepted_at": t.isoformat(),
            "shortlist_blast_at": (now - timedelta(hours=3)).isoformat(), "shortlist": {"buyers": [{"id": "b@x.test"}],
                                                                                          "built_at": (now - timedelta(hours=1)).isoformat()},
            "actions": {"a1": {"kind": "metro_pitch", "to": "old@x.test", "status": "skipped"}}, "buyers": {}, **extra}


def test_a_blast_that_reached_nobody_runs_again_on_a_rebuilt_shortlist():
    now = datetime(2026, 12, 11, 14, tzinfo=UTC)
    assert bs.blast_due_for(_ready_deal(now), now)
    assert not bs.blast_due_for(_ready_deal(now, shortlist_reblasts=3), now)                     # at most 3 times
    sent = _ready_deal(now)
    sent["actions"]["a2"] = {"kind": "metro_pitch", "to": "b@x.test", "status": "sent", "updated": now.isoformat()}
    assert not bs.blast_due_for(sent, now)                                                       # someone was reached
    waiting = _ready_deal(now)
    waiting["actions"]["a2"] = {"kind": "metro_pitch", "to": "c@x.test", "status": "pending"}
    assert not bs.blast_due_for(waiting, now)                                                    # the last wave is still draining
    stale = _ready_deal(now)
    stale["shortlist"]["built_at"] = (now - timedelta(hours=5)).isoformat()
    assert not bs.blast_due_for(stale, now)                                                      # no rebuilt list: nothing new to stage
    early = _ready_deal(now, shortlist_blast_at=(now - timedelta(minutes=30)).isoformat())
    early["shortlist"]["built_at"] = (now - timedelta(minutes=10)).isoformat()
    assert not bs.blast_due_for(early, now)                                                      # 2 hours apart


def test_a_shortlist_built_before_the_fit_filter_version_is_rebuilt_now(monkeypatch):
    now = datetime(2026, 12, 11, 14, tzinfo=UTC)
    deal = {"id": "k", "state": "OH", "zip": "45405", "city": "Dayton", "stage": "OFFER_SENT",
            "shortlist": {"buyers": [{"id": "x"}], "built_at": (now - timedelta(hours=1)).isoformat(), "registry_sig": "s"}}
    monkeypatch.setattr(bs.deal_ledger, "doc", lambda: {"deals": {"k": deal}})
    monkeypatch.setattr(bs, "warm", lambda d, n: True)
    monkeypatch.setattr(bs, "registry_signature", lambda r: "s")
    rebuilt = []
    monkeypatch.setattr(bs, "rank", lambda *a, **k: rebuilt.append(1) or [])
    monkeypatch.setattr(bs, "pool", lambda *a, **k: [])
    monkeypatch.setattr(bs, "_target_price", lambda d, n: 0)

    class _Edit:
        def __enter__(self):
            return {"deals": {"k": deal}}

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(bs.desk_state, "edit", lambda *a, **k: _Edit())
    out = bs.refresh("k", now, registry=[])
    assert rebuilt and out["fit_v"] == bs.FIT_VERSION
    rebuilt.clear()
    bs.refresh("k", now, registry=[])
    assert not rebuilt                                                                           # current version: the 12-hour cache holds


def test_staging_skips_a_buyer_the_dispatcher_would_skip():
    from engine import anthropic_dispo_brain as brain
    deal = {"zip": "45405", "stage": "OFFER_SENT", "facts": {"price_floor": 150_000}, "buyers": {}}
    assert not brain._dispatch_fits(deal, "c@x.test", {"max_price": 90_000})
    assert not brain._dispatch_fits(deal, "s@x.test", {"signed_deals_only": True})
    assert brain._dispatch_fits(deal, "ok@x.test", {"max_price": 200_000})
    assert brain._dispatch_fits(deal, "z@x.test", {"allowed_zips": ["45406"]})   # staging copies no ZIP list: dispatch never sees one
