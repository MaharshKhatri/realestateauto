"""engine/rentcast_supply.py: the RentCast sale-listing top-up (one paid call per pilot market and Eastern day).

Everything is offline: the module's one request seam (`_http`) is replaced by a fake transport, every file lives under tmp_path (the
state folder, both ledgers), the pilot policy is a test dict, and every street, name, phone, e-mail, price and key below is invented.
RentCast bills overage automatically, so most of these tests are about the guards in front of the request and their order.
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import logging
import os
import sqlite3
import stat
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from engine import free_lead_sourcing as fls
from engine import offer_math
from engine import presend_gate as pg
from engine import public_data_enricher as pde
from engine import quant_pricing as qp
from engine import rentcast_supply as rcs

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=ET)            # a Thursday morning, Eastern
DAY = "2026-12-03"
MONTH = "2026-12"
KEY = "rc-test-Q7v2Lm9xP4tB8nW1zK6sD3hJ"                  # invented: it may appear only in the request header
REAL_HTTP = rcs._http

MARKET = {"key": "testville", "label": "testville", "state": "OH", "county": "Testco", "county_fips": "39999",
          "zips": ["45901", "45902", "45903"], "tier": 1, "exclude_zips": ["45903"], "exclude_cities": ["Testburg Heights"]}
OTHER = {"key": "otherville", "label": "Otherville", "state": "OH", "county": "Otherco", "county_fips": "39998", "zips": ["45911"],
         "tier": 2, "exclude_zips": [], "exclude_cities": []}
POLICY = {
    "name": "test_pilot",
    "listing": {"price": {"min": 50000, "max": 230000}, "min_dom": 45, "price_reduced_qualifies": True, "units": {"min": 1, "max": 4}},
    "budgets": {"rentcast_calls_month": 45, "rentcast_listings_month": 8, "rentcast_hot_reply_reserve": 20},
    "markets": {"testville": {"tier": 1, "state": "OH", "county": "Testco", "fips": "39999", "zips": ["45901", "45902", "45903"],
                              "exclude_zips": ["45903"], "exclude_cities": ["Testburg Heights"]},
                "otherville": {"tier": 2, "state": "OH", "county": "Otherco", "fips": "39998", "zips": ["45911"]}},
}
UNEXPECTED: list = []


class FakeResp:
    def __init__(self, status: int = 200, body=None):
        self.status_code = status
        self._body = [] if body is None else body

    def json(self):
        if isinstance(self._body, BaseException):
            raise self._body
        return self._body


class Net:
    """A fake transport: answers in order (the last one repeats), records every call, runs `check` before answering."""

    def __init__(self, *answers, check=None):
        self.answers = list(answers) or [FakeResp(200, [])]
        self.calls: list[dict] = []
        self.check = check

    def __call__(self, method, url, **kw):
        if self.check:
            self.check()
        self.calls.append({"method": method, "url": url, **kw})
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, BaseException):
            raise a
        return a


def _no_network(method, url, **kw):
    UNEXPECTED.append(url)                                   # recorded, not raised: the module would swallow an exception
    raise AssertionError("a request the test did not expect")


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    state = tmp_path / "state"
    for name, sub in (("NATIONAL_AUTOPILOT_DROPS", "drops"), ("NATIONAL_AUTOPILOT_STATE_DIR", "nastate"), ("NATIONAL_AUTOPILOT_OWNER_DIR", "owner"),
                      ("NATIONAL_AUTOPILOT_LOGS", "logs"), ("PUBLIC_DATA_STATE_DIR", "pde"), ("CEO_STATE_DIR", "ceo"),
                      ("BUYER_SOURCING_STATE_DIR", "bs"), ("BUYER_SOURCING_DATA_DIR", "bsdata")):
        monkeypatch.setenv(name, str(tmp_path / sub))
    monkeypatch.setenv("PUBLIC_DATA_CACHE_DB", str(tmp_path / "pde" / "cache.db"))
    monkeypatch.setenv("EMAIL_VERIFY_CACHE", str(tmp_path / "verify.db"))
    monkeypatch.setenv("LEAD_SOURCING_STATE_DIR", str(state))
    monkeypatch.setenv("LEAD_SOURCING_DB", str(state / "lead_sourcing_cache.db"))
    monkeypatch.setenv("RESEARCH_USAGE_DB", str(tmp_path / "research" / "research_usage.db"))
    monkeypatch.setenv(rcs.KEY_ENV, KEY)
    monkeypatch.setattr(rcs, "_load_env", lambda: None)                     # never the laptop's .env
    monkeypatch.setattr(qp, "pilot_policy", lambda: copy.deepcopy(POLICY))
    monkeypatch.setattr(rcs, "_http", _no_network)
    UNEXPECTED.clear()
    rcs.reset_run_state()
    yield SimpleNamespace(tmp=tmp_path, state=state, state_file=state / rcs.STATE_FILE, ledger=state / "lead_sourcing_cache.db",
                          research=tmp_path / "research" / "research_usage.db")
    rcs.reset_run_state()
    assert UNEXPECTED == [], "a request went out that the test did not expect"


def row(n: int = 1, **over):
    """An invented RentCast sale-listing record (the documented field names)."""
    listed = over.pop("listed", "2026-10-01")
    price = over.pop("price", 100000)
    lt = over.pop("listing_type", "Standard")
    zip_code = over.pop("zip_code", "45901")
    city = over.pop("city", "Testville")
    base = {
        "id": f"{100 + n}-Test-St,-Testville,-OH-{zip_code}", "formattedAddress": f"{100 + n} Test St, {city}, OH {zip_code}",
        "addressLine1": f"{100 + n} TEST ST", "addressLine2": None, "city": city, "state": "OH", "stateFips": "39", "zipCode": zip_code,
        "county": "Testco", "countyFips": "999", "latitude": round(39.1 + n / 1000, 6), "longitude": -84.5, "propertyType": "Single Family",
        "bedrooms": 3, "bathrooms": 1.5, "squareFootage": 1200, "lotSize": 4000, "yearBuilt": 1925, "hoa": None, "status": "Active",
        "price": price, "listingType": lt, "listedDate": f"{listed}T00:00:00.000Z", "removedDate": None,
        "createdDate": f"{listed}T00:00:00.000Z", "lastSeenDate": "2026-12-02T12:00:00.000Z", "daysOnMarket": 63, "mlsName": "TestMLS",
        "mlsNumber": f"T{1000 + n}",
        "listingAgent": {"name": "Test Agent", "phone": "5135550142", "email": "Agent@Example.com", "website": "https://example.com"},
        "listingOffice": {"name": "Test Realty", "phone": "5135550100", "email": "office@example.com", "website": "https://example.com"},
        "history": {listed: {"event": "Sale Listing", "price": price, "listingType": lt, "listedDate": f"{listed}T00:00:00.000Z",
                             "removedDate": None, "daysOnMarket": 63}},
    }
    base.update(over)
    return base


def hist(*entries):
    """(listed, price, removed, event, listing type) tuples -> a RentCast history object keyed by the listing date."""
    out = {}
    for e in entries:
        listed, price, removed = e[0], e[1], e[2]
        event = e[3] if len(e) > 3 else "Sale Listing"
        lt = e[4] if len(e) > 4 else "Standard"
        out[listed] = {"event": event, "price": price, "listingType": lt, "listedDate": f"{listed}T00:00:00.000Z",
                       "removedDate": f"{removed}T00:00:00.000Z" if removed else None, "daysOnMarket": 30}
    return out


def shared_calls(month: str = MONTH) -> int:
    p = Path(os.environ["RESEARCH_USAGE_DB"])
    if not p.exists():
        return 0
    con = sqlite3.connect(p)
    try:
        r = con.execute("SELECT calls FROM usage WHERE provider='rentcast' AND month=?", (month,)).fetchone()
    except sqlite3.OperationalError:
        r = None
    finally:
        con.close()
    return int(r[0]) if r else 0


def set_shared(n: int, month: str = MONTH) -> None:
    p = Path(os.environ["RESEARCH_USAGE_DB"])
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE IF NOT EXISTS usage (provider TEXT, month TEXT, calls INTEGER, PRIMARY KEY (provider, month))")
    con.execute("INSERT OR REPLACE INTO usage VALUES ('rentcast', ?, ?)", (month, n))
    con.commit()
    con.close()


def subcap_used(now=NOW) -> int:
    return fls.used("rentcast_listings", now)


def market():
    return rcs.normalize_market(MARKET, POLICY)


def policy_with(**budgets):
    pol = copy.deepcopy(POLICY)
    pol["budgets"].update(budgets)
    return pol


def all_bytes(root: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file())


def key_pieces_in(blob: str | bytes) -> list[str]:
    """Every 10-character window of the key found in `blob`: a partial key is a leak too."""
    text = blob.decode("utf-8", "replace") if isinstance(blob, bytes) else blob
    return [KEY[i:i + 10] for i in range(len(KEY) - 9) if KEY[i:i + 10] in text]


# =============================================================================================================================
# the candidate shape and the field mapping
# =============================================================================================================================
def test_the_candidate_has_exactly_free_lead_sourcings_candidate_shape(monkeypatch):
    stub = SimpleNamespace(strip_photos=lambda raw: raw,
                           agent_of=lambda r: {"name": "Test Agent", "email": "agent@example.com", "phone": "(513) 555-0142",
                                               "office": "Test Realty", "office_email": "office@example.com", "broker": "Test Realty"})
    monkeypatch.setattr(fls, "_sniper", lambda: stub)                        # no script import: the stub stands in for the sniper
    hh = {"address": "101 Test St", "city": "Testville", "state": "OH", "zip": "45901", "list_price": 100000, "days_on_market": 63,
          "property_type": "single_family", "beds": 3, "baths": 1.5, "sqft": 1200, "year_built": 1925, "description": "",
          "raw": {"details": [], "tags": [], "flags": {}}, "property_id": "9000000001", "lat": 39.1, "lon": -84.5}
    theirs = fls._candidate(hh, {"key": "testville", "label": "testville", "county": "Testco", "county_fips": "39999"})
    ours = rcs.to_candidate(row(1), market(), NOW)
    assert list(ours) == list(theirs) == list(rcs.CANDIDATE_KEYS)
    assert set(ours["office"]) == set(theirs["office"]) and set(ours["broker"]) == set(theirs["broker"])
    assert set(theirs["raw"]) <= set(ours["raw"])
    for k, kind in (("details", list), ("tags", list), ("flags", dict), ("description", dict)):
        assert isinstance(ours["raw"][k], kind) and isinstance(theirs["raw"][k], kind), k


def test_field_mapping():
    c = rcs.to_candidate(row(1), market(), NOW)
    assert c["street"] == "101 Test St" and c["city"] == "Testville" and c["state"] == "OH" and c["zip"] == "45901"
    assert c["county_fips"] == "39999" and c["county"] == "Testco"                  # from the market, not the record
    assert c["ask"] == 100000 and c["dom"] == 63 and c["price_cut"] is False
    assert (c["beds"], c["baths"], c["sqft"], c["year_built"]) == (3, 1.5, 1200, 1925)
    assert c["units"] == 1 and c["property_type"] == "single_family"
    assert c["agent_name"] == "Test Agent" and c["agent_email"] == "agent@example.com" and c["agent_phone"] == "(513) 555-0142"
    assert c["office"] == {"name": "Test Realty", "email": "office@example.com"} and c["broker"] == {"name": "Test Realty"}
    assert c["listing_id"] == "T1001" and c["url"] is None and c["property_id"] == "101-Test-St,-Testville,-OH-45901"
    assert c["lat"] == pytest.approx(39.101) and c["lon"] == pytest.approx(-84.5)
    assert c["estimated_value"] is None and c["original_list_price"] == 100000
    assert c["description"] == "" and c["distress"] == [] and c["market"] == "testville" and c["market_label"] == "testville"
    assert c["last_sale_price"] is None and c["last_sale_date"] is None
    raw = c["raw"]
    assert raw["source"] == "rentcast" and raw["listing_type"] == "Standard" and raw["mls_number"] == "T1001"
    assert "Special Listing Conditions: Standard" in raw["details"][0]["text"]
    assert raw["flags"] == {"is_foreclosure": False, "is_short_sale": False, "is_new_construction": False, "is_price_reduced": False}
    assert raw["tags"] == [] and raw["description"] == {"text": None}
    assert not any(w in json.dumps(raw).lower() for w in ("photo", "image", "website", "http"))
    # no MLS number: the RentCast id; a phone that is not ten digits is left out
    c2 = rcs.to_candidate(row(2, mlsNumber=None, listingAgent={"name": " Test Agent ", "phone": "555-01", "email": None}), market(), NOW)
    assert c2["listing_id"] == "102-Test-St,-Testville,-OH-45901" and c2["agent_phone"] == "" and c2["agent_email"] == ""


def test_the_raw_evidence_reads_cleanly_downstream_and_carries_a_refused_type():
    raw = rcs.to_candidate(row(1), market(), NOW)["raw"]
    assert pg.reo_reasons(raw) == [] and pg.complex_sale(raw) == []         # the sender's REO reader: a Standard sale, no crash
    assert offer_math.pilot_block_reason(listing_text="", flags=raw["flags"]) is None
    # a refused type never leaves pull_market, but its words reach every reader if it ever did
    fc = rcs._raw(row(1, listing_type="Foreclosure"), "Single Family", 63, False)
    assert pg.reo_reasons(fc) and offer_math.pilot_block_reason(flags=fc["flags"]) is not None
    ss = rcs._raw(row(1, listing_type="Short Sale"), "Single Family", 63, False)
    assert pg.reo_reasons(ss) and offer_math.pilot_block_reason(flags=ss["flags"]) is not None


def test_units_and_property_type():
    sf = rcs.to_candidate(row(1), market(), NOW)
    assert (sf["units"], sf["property_type"]) == (1, "single_family")
    mf = rcs.to_candidate(row(2, propertyType="Multi-Family"), market(), NOW)
    assert (mf["units"], mf["property_type"]) == (None, "multi_family")    # no count stated: the refill's 2-4 unit rule decides it
    three = rcs.to_candidate(row(3, propertyType="Multi-Family", unitCount=3), market(), NOW)
    assert three["units"] == 3


def test_dom_comes_from_the_listed_date_when_the_record_has_none():
    c = rcs.to_candidate(row(1, daysOnMarket=None), market(), NOW)
    assert c["dom"] == 63                                                    # 2026-10-01 -> 2026-12-03


# =============================================================================================================================
# price history
# =============================================================================================================================
def test_a_relisting_at_a_lower_price_is_a_cut():
    r = row(1, price=110000, history=hist(("2026-08-01", 120000, "2026-09-20"), ("2026-10-01", 110000, None)))
    h = rcs.price_history(r)
    assert h["cut"] is True and h["original"] == 120000 and h["events"] == 2
    c = rcs.to_candidate(r, market(), NOW)
    assert c["price_cut"] is True and c["original_list_price"] == 120000 and c["raw"]["tags"] == ["price_reduced"]
    assert c["raw"]["flags"]["is_price_reduced"] is True
    assert fls.price_cut({"list_price": c["ask"], "original_list_price": c["original_list_price"], "raw": c["raw"]})


def test_todays_ask_under_the_periods_first_price_is_a_cut():
    r = row(1, price=110000, history=hist(("2026-10-01", 120000, None)))
    assert rcs.price_history(r)["cut"] is True and rcs.price_history(r)["original"] == 120000


def test_a_raise_is_never_a_cut():
    r = row(1, price=110000, history=hist(("2026-08-01", 100000, "2026-09-01"), ("2026-10-01", 110000, None)))
    h = rcs.price_history(r)
    assert h["cut"] is False and h["original"] == 100000


def test_an_old_listing_is_another_period():
    r = row(1, price=110000, history=hist(("2024-01-10", 150000, "2024-03-01"), ("2026-10-01", 110000, None)))
    h = rcs.price_history(r)
    assert h["cut"] is False and h["original"] == 110000 and h["events"] == 1
    # an old entry with no recorded end never stretches the period either
    r2 = row(2, price=110000, history=hist(("2025-01-01", 150000, None), ("2026-10-01", 110000, None)))
    assert rcs.price_history(r2)["cut"] is False and rcs.price_history(r2)["events"] == 1


def test_an_implausible_first_price_proves_nothing():
    r = row(1, price=110000, history=hist(("2026-08-01", 300000, "2026-09-20"), ("2026-10-01", 110000, None)))
    h = rcs.price_history(r)
    assert h["cut"] is False and h["original"] is None


def test_steps_down_are_cuts_even_when_the_first_price_is_no_original_of_todays_ask():
    r = row(1, price=140000, history=hist(("2026-06-01", 300000, "2026-07-01"), ("2026-07-15", 200000, "2026-09-01"),
                                          ("2026-09-15", 140000, None)), listed="2026-09-15")
    h = rcs.price_history(r)
    assert h["cut"] is True and h["original"] is None and h["events"] == 3


def test_rental_listings_in_the_history_are_ignored():
    r = row(1, price=110000, history=hist(("2026-08-01", 1500, "2026-08-30", "Rental Listing"), ("2026-10-01", 110000, None)))
    h = rcs.price_history(r)
    assert h["cut"] is False and h["events"] == 1


def test_a_lenders_listing_relisted_as_standard_is_still_refused():
    r = row(1, price=110000, history=hist(("2026-08-01", 120000, "2026-09-20", "Sale Listing", "Foreclosure"),
                                          ("2026-10-01", 110000, None)))
    assert rcs.listing_type_problem(r) == "foreclosure"
    old = row(2, price=110000, history=hist(("2023-01-01", 90000, "2023-03-01", "Sale Listing", "Short Sale"), ("2026-10-01", 110000, None)))
    assert rcs.listing_type_problem(old) is None                            # another period: an old sale's listing


# =============================================================================================================================
# the request
# =============================================================================================================================
def test_the_request_asks_once_for_the_market_with_the_documented_syntax(monkeypatch, env):
    net = Net(FakeResp(200, [row(1)]))
    monkeypatch.setattr(rcs, "_http", net)
    out = rcs.pull_market(MARKET, now=NOW)
    assert [c["street"] for c in out] == ["101 Test St"]
    assert len(net.calls) == 1
    call = net.calls[0]
    assert call["method"] == "GET" and call["url"] == "https://api.rentcast.io/v1/listings/sale"
    assert call["params"] == {"city": "Testville", "state": "OH", "status": "Active", "price": "50000:230000",
                              "propertyType": "Single Family|Multi-Family", "limit": 500}
    assert call["headers"]["X-Api-Key"] == KEY and call["timeout"] == 30
    assert KEY not in call["url"] and KEY not in json.dumps(call["params"])
    rep = rcs.last_report()
    assert rep["reason"] == "ok" and rep["claimed"] and rep["requested"] and rep["rows"] == 1 and rep["kept"] == 1
    assert subcap_used() == 1 and shared_calls() == 1


def test_the_real_transport_never_follows_a_redirect_and_always_times_out(monkeypatch):
    seen = {}
    monkeypatch.setattr(rcs.requests, "request", lambda m, u, **kw: seen.update(kw, method=m, url=u) or "answer")
    assert REAL_HTTP("GET", rcs.URL, params={}, allow_redirects=True) == "answer"
    assert seen["allow_redirects"] is False and seen["timeout"] == 30


def test_a_redirect_is_no_answer(monkeypatch):
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(302, {})))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "http_302"


def test_rows_are_cached_for_today_and_a_dry_run_returns_them_without_asking(monkeypatch, env):
    net = Net(FakeResp(200, [row(1), row(2)]))
    monkeypatch.setattr(rcs, "_http", net)
    live = rcs.pull_market(MARKET, now=NOW)
    assert len(live) == 2
    cached = fls._cached(f"rentcast_sale:testville:{DAY}", NOW, max_age_days=1)
    assert cached == live
    dry = rcs.pull_market(MARKET, now=NOW + timedelta(hours=2), dry=True)
    assert dry == live and len(net.calls) == 1
    rep = rcs.last_report()
    assert rep["from_cache"] and rep["reason"] == "from_cache" and not rep["claimed"] and not rep["requested"]
    assert rep["rows"] == 2 and rep["kept"] == 2 and rep["would_request"] is False
    assert subcap_used() == 1 and shared_calls() == 1
    # the next Eastern day: nothing cached for it, so a dry run returns nothing (and still asks nothing)
    assert rcs.pull_market(MARKET, now=NOW + timedelta(days=1), dry=True) == [] and rcs.last_report()["reason"] == "dry_run"
    assert stat.S_IMODE(os.stat(env.state_file).st_mode) == 0o600


# =============================================================================================================================
# today's paid answer: every refill that day gets it, nothing is bought twice
# =============================================================================================================================
def test_todays_paid_rows_reach_every_live_refill_that_day_and_are_never_bought_twice(monkeypatch, env):
    """A refill keeps only its room and the market's quota of a pull: the rows it did not reach must go to the next refill the same
    Eastern day (they are paid for), never expire unused at midnight and be bought again tomorrow."""
    net = Net(FakeResp(200, [row(1), row(2, daysOnMarket=90), row(3, price=90000)]))
    monkeypatch.setattr(rcs, "_http", net)
    first = rcs.pull_market(MARKET, now=NOW)
    assert len(first) == 3 and rcs.last_report()["reason"] == "ok"
    disk = (env.state_file.read_bytes(), env.ledger.read_bytes(), env.research.read_bytes())
    for hours in (1, 5, 14):                                                 # the hourly watch, the evening refill: all on Dec 3, Eastern
        assert rcs.pull_market(MARKET, now=NOW + timedelta(hours=hours)) == first
        rep = rcs.last_report()
        assert rep["reason"] == "from_cache" and rep["from_cache"] and rep["rows"] == 3 and rep["kept"] == 3
        assert not rep["claimed"] and not rep["requested"] and not rep["dry"] and rep["http_status"] is None
    assert len(net.calls) == 1 and subcap_used() == 1 and shared_calls() == 1
    assert (env.state_file.read_bytes(), env.ledger.read_bytes(), env.research.read_bytes()) == disk   # a cache read writes nothing
    assert rcs.read_state()["pulls"]["testville"]["result"] == "ok"         # the mark keeps the paid call's own outcome


def test_the_longest_eastern_day_keeps_its_answer_to_the_end(monkeypatch, env):
    """Nov 1, 2026 has 25 hours in New York (the clocks go back): a pull at 00:05 still serves the refill at 23:55, and the next
    Eastern day's key never sees it."""
    net = Net(FakeResp(200, [row(1)]))
    monkeypatch.setattr(rcs, "_http", net)
    start, end = datetime(2026, 11, 1, 0, 5, tzinfo=ET), datetime(2026, 11, 1, 23, 55, tzinfo=ET)
    assert end.astimezone(timezone.utc) - start.astimezone(timezone.utc) > timedelta(hours=24)
    first = rcs.pull_market(MARKET, now=start)
    assert len(first) == 1
    assert rcs.pull_market(MARKET, now=end) == first and rcs.last_report()["reason"] == "from_cache" and len(net.calls) == 1
    assert len(rcs.pull_market(MARKET, now=datetime(2026, 11, 2, 0, 10, tzinfo=ET))) == 1
    assert rcs.last_report()["reason"] == "ok" and len(net.calls) == 2


@pytest.mark.parametrize("since", ["hot_replies", "refusal", "subcap", "shared_unreadable", "state_unreadable"])
def test_todays_rows_come_back_whatever_the_spend_guards_say_now(since, monkeypatch, env):
    """The rows are paid for: returning them spends nothing, so the hot replies taking their reserve since, a refusal RentCast gave on
    another market's call, a spent sub-cap or an unreadable counter or state file never throws them away (and still claims nothing)."""
    net = Net(FakeResp(200, [row(1)]), FakeResp(401, {}))
    monkeypatch.setattr(rcs, "_http", net)
    first = rcs.pull_market(MARKET, now=NOW)
    assert len(first) == 1
    if since == "hot_replies":
        set_shared(25)
    elif since == "refusal":
        assert rcs.pull_market(OTHER, now=NOW) == [] and rcs.last_report()["reason"] == "stopped_http_401"
    elif since == "subcap":
        while fls.claim("rentcast_listings", 8, NOW):
            pass
    elif since == "shared_unreadable":
        env.research.write_bytes(b"this is not a sqlite database at all " * 40)
    else:
        env.state_file.write_text("{ not json")
    calls, used = len(net.calls), subcap_used()
    for dry in (False, True):
        assert rcs.pull_market(MARKET, now=NOW + timedelta(hours=2), dry=dry) == first
        rep = rcs.last_report()
        assert rep["reason"] == "from_cache" and rep["kept"] == 1 and not rep["claimed"] and not rep["requested"]
    assert len(net.calls) == calls and subcap_used() == used
    if since == "state_unreadable":                                          # nothing was claimed, so nothing was set aside either
        assert env.state_file.read_text() == "{ not json" and not list(env.state.glob(f"{rcs.STATE_FILE}.corrupt-*"))


@pytest.mark.parametrize("off", ["no_key", "policy_off", "budget_zero"])
def test_a_source_switched_off_returns_nothing_not_even_todays_answer(off, monkeypatch, env):
    """The operator's switch wins over the cache: no key, no active policy (nothing to screen a cached row against) or a zero budget
    returns nothing, live or dry."""
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1
    if off == "no_key":
        monkeypatch.delenv(rcs.KEY_ENV)
    elif off == "policy_off":
        monkeypatch.setattr(qp, "pilot_policy", lambda: {})
    else:
        monkeypatch.setattr(qp, "pilot_policy", lambda: policy_with(rentcast_listings_month=0))
    for dry in (False, True):
        assert rcs.pull_market(MARKET, now=NOW + timedelta(hours=1), dry=dry) == []
        assert rcs.last_report()["reason"] == off and not rcs.last_report()["from_cache"]
    assert len(net.calls) == 1 and subcap_used() == 1


def test_a_cached_row_is_screened_again_with_todays_lists(monkeypatch, env):
    """The operator edits the policy at noon (a ZIP and a city excluded, the price screen lowered): rows bought at 9:00 never come back
    around the new lists."""
    net = Net(FakeResp(200, [row(1), row(2, zip_code="45902"), row(3, price=200000), row(4, city="Sample Ridge")]))
    monkeypatch.setattr(rcs, "_http", net)
    assert len(rcs.pull_market(MARKET, now=NOW)) == 4
    pol = copy.deepcopy(POLICY)
    pol["markets"]["testville"]["exclude_zips"] = ["45903", "45902"]
    pol["markets"]["testville"]["exclude_cities"] = ["Testburg Heights", "Sample Ridge"]
    pol["listing"]["price"]["max"] = 150000
    monkeypatch.setattr(qp, "pilot_policy", lambda: copy.deepcopy(pol))
    later = rcs.pull_market(MARKET, now=NOW + timedelta(hours=3))
    rep = rcs.last_report()
    assert [c["street"] for c in later] == ["101 Test St"]
    assert rep["reason"] == "from_cache" and rep["rows"] == 4 and rep["kept"] == 1
    assert rep["dropped"]["excluded_zip"] == 1 and rep["dropped"]["excluded_city"] == 1 and rep["dropped"]["price"] == 1
    assert len(net.calls) == 1 and subcap_used() == 1 and shared_calls() == 1
    # the policy's own lists (engine.quant_pricing.pilot_market_for) hold for a cached row too, whatever the caller's market dict says:
    # here a ZIP no market lists that another market excludes
    pol["markets"]["otherville"]["exclude_zips"] = ["45912"]
    monkeypatch.setattr(qp, "pilot_policy", lambda: copy.deepcopy(pol))
    stray = {**later[0], "street": "301 Test St", "zip": "45912"}
    fls._store(f"rentcast_sale:testville:{DAY}", later + [stray], NOW)
    assert rcs.pull_market({**MARKET, "zips": ["45901", "45912"]}, now=NOW + timedelta(hours=4)) == later
    assert rcs.last_report()["dropped"]["excluded_policy"] == 1 and rcs.last_report()["reason"] == "from_cache"
    assert len(net.calls) == 1 and subcap_used() == 1


def test_a_cached_cut_stops_qualifying_a_fresh_listing_once_the_policy_says_so(monkeypatch, env):
    cut = row(22, daysOnMarket=10, price=110000, history=hist(("2026-10-01", 120000, None)))
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [cut])))
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1                       # bought while a cut still qualified a fresh listing
    pol = copy.deepcopy(POLICY)
    pol["listing"]["price_reduced_qualifies"] = False
    monkeypatch.setattr(qp, "pilot_policy", lambda: copy.deepcopy(pol))
    assert rcs.pull_market(MARKET, now=NOW + timedelta(hours=2)) == []
    rep = rcs.last_report()
    assert rep["reason"] == "from_cache" and rep["rows"] == 1 and rep["dropped"]["fresh"] == 1 and len(net.calls) == 1


def test_a_cache_an_older_version_wrote_never_brings_back_what_the_screen_keeps_out(monkeypatch, env):
    """Rows cached under today's key are screened again before they leave: an Ohio point-of-sale suburb (by city or ZIP), a refused
    listing type, an institutional seller, new construction, a fresh listing with no cut, a row for another market or state, a broken
    entry and a duplicate stay out, and each is counted."""
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [row(1)])))
    good = rcs.pull_market(MARKET, now=NOW)[0]
    bad = [
        {**good, "street": "201 Test St", "city": "Euclid"},                                  # excluded_city (the Ohio floor)
        {**good, "street": "202 Test St", "zip": "44112"},                                    # excluded_zip (the Ohio floor)
        {**good, "street": "203 Test St", "raw": {**good["raw"], "listing_type": "Short Sale"}},   # listing_type
        {**good, "street": "204 Test St", "raw": {**good["raw"], "listing_type": None}},      # listing_type (unknown)
        {**good, "street": "205 Test St", "office": {"name": "Testco Land Bank Realty", "email": ""}},   # institutional
        {**good, "street": "206 Test St", "broker": {"name": "Testco Land Bank Brokerage"}},  # institutional (the broker's name)
        {**good, "street": "207 Test St", "dom": 10, "price_cut": False},                    # fresh
        {**good, "street": "208 Test St", "year_built": 2026},                                # new_construction
        {**good, "street": "209 Test St", "raw": {**good["raw"], "flags": {**good["raw"]["flags"], "is_new_construction": True}}},
        {**good, "street": "210 Test St", "units": 6},                                        # units
        {**good, "street": "211 Test St", "property_type": "condo"},                         # type
        {**good, "street": "212 Test St", "state": "IN"},                                     # state
        {**good, "street": "213 Test St", "zip": "45999"},                                    # zip_outside
        {**good, "street": "214 Test St", "market": "otherville"},                           # bad_row (another market's row)
        {**good, "street": ""},                                                               # no_street
        "not a record",                                                                       # bad_row
        dict(good),                                                                           # duplicate
    ]
    fls._store(f"rentcast_sale:testville:{DAY}", [good] + bad, NOW)
    for dry in (False, True):
        assert rcs.pull_market(MARKET, now=NOW + timedelta(hours=1), dry=dry) == [good]
        rep = rcs.last_report()
        assert rep["reason"] == "from_cache" and rep["rows"] == len(bad) + 1 and rep["kept"] == 1 and not rep["claimed"]
        assert rep["dropped"] == {"bad_row": 2, "state": 1, "excluded_zip": 1, "excluded_city": 1, "excluded_policy": 0, "zip_outside": 1,
                                  "type": 1, "status": 0, "listing_type": 2, "price": 0, "new_construction": 2, "units": 1, "no_street": 1,
                                  "institutional": 2, "fresh": 1, "duplicate": 1}
        assert rep["listing_type"] == {"foreclosure": 0, "short_sale": 1, "new_construction": 0, "other": 0, "unknown": 1}
    assert subcap_used() == 1 and shared_calls() == 1


def test_one_odd_cached_entry_never_sinks_the_rest(monkeypatch, env):
    """A street that is no text is dropped; an ask or a day count stored as text is read as the number it is: the sort never raises, so
    the rest of today's answer still comes back."""
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [row(1)])))
    good = rcs.pull_market(MARKET, now=NOW)[0]
    odd = [{**good, "street": 216}, {**good, "street": "217 Test St", "ask": "120000"}, {**good, "street": "218 Test St", "dom": "90"}]
    fls._store(f"rentcast_sale:testville:{DAY}", [good] + odd, NOW)
    out = rcs.pull_market(MARKET, now=NOW + timedelta(hours=1))
    rep = rcs.last_report()
    assert rep["reason"] == "from_cache" and [c["street"] for c in out] == ["218 Test St", "101 Test St", "217 Test St"]
    assert rep["dropped"]["no_street"] == 1 and rep["kept"] == 3


def test_a_day_mark_with_nothing_cached_is_never_paid_for_again(monkeypatch, env):
    """Today's call went out but its rows could not be stored (the ledger was locked): the mark alone stops every later call that day,
    live or dry. The rows still reached the caller that paid for them."""
    monkeypatch.setattr(fls, "_store", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    net = Net(FakeResp(200, [row(1)]))
    monkeypatch.setattr(rcs, "_http", net)
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1
    for dry in (False, True):
        assert rcs.pull_market(MARKET, now=NOW + timedelta(hours=1), dry=dry) == []
        rep = rcs.last_report()
        assert rep["reason"] == "already_pulled_today" and not rep["from_cache"] and not rep["claimed"] and not rep["requested"]
    assert len(net.calls) == 1 and subcap_used() == 1 and shared_calls() == 1


@pytest.mark.parametrize("state_file", ["readable", "unreadable"])
def test_a_pull_another_process_finished_while_this_one_waited_is_returned_not_bought(state_file, monkeypatch, env):
    """This process found nothing cached, then waited for the lock while another process's pull finished: under the lock it finds
    that answer and returns it, with no claim and no request. The answer is read there before the state file, as at step 2: a state
    file that has become unreadable meanwhile never costs today's paid answer, and is left exactly as it is (nothing set aside)."""
    theirs = [rcs.to_candidate(row(1), market(), NOW)]
    real_locked = rcs._locked

    @contextlib.contextmanager
    def another_process_finished_first(timeout=None):
        with real_locked(timeout):
            if not fls._cached(f"rentcast_sale:testville:{DAY}", NOW, max_age_days=1):
                doc = rcs.read_state() or rcs._fresh_state()
                doc["pulls"]["testville"] = {"day": DAY, "at": NOW.isoformat(), "asked": "thin", "result": "ok", "http": 200,
                                             "rows": 1, "kept": 1}
                rcs._write_state(doc)
                fls._store(f"rentcast_sale:testville:{DAY}", theirs, NOW)
                if state_file == "unreadable":
                    env.state_file.write_text("{ not json")
            yield
    monkeypatch.setattr(rcs, "_locked", another_process_finished_first)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(2)])))
    assert rcs.pull_market(MARKET, now=NOW) == theirs
    rep = rcs.last_report()
    assert rep["reason"] == "from_cache" and rep["kept"] == 1 and not rep["claimed"] and not rep["requested"]
    assert net.calls == [] and subcap_used() == 0 and shared_calls() == 0
    if state_file == "unreadable":
        assert env.state_file.read_text() == "{ not json" and not list(env.state.glob(f"{rcs.STATE_FILE}.corrupt-*"))


# =============================================================================================================================
# the guards, in order, all before the request
# =============================================================================================================================
def test_no_key_spends_nothing(monkeypatch, env):
    monkeypatch.delenv(rcs.KEY_ENV)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "no_key"
    assert net.calls == [] and not env.ledger.exists() and not env.research.exists() and not env.state.exists()


def test_no_active_policy_spends_nothing(monkeypatch, env):
    monkeypatch.setattr(qp, "pilot_policy", lambda: {})                     # off or broken: never the shipped fallback numbers
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "policy_off"
    assert net.calls == [] and not env.ledger.exists() and not env.research.exists()


def test_a_zero_budget_spends_nothing(monkeypatch, env):
    monkeypatch.setattr(qp, "pilot_policy", lambda: policy_with(rentcast_listings_month=0))
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "budget_zero"
    assert net.calls == [] and not env.ledger.exists() and not env.research.exists()


def test_the_hot_replies_keep_their_reserve(monkeypatch, env):
    set_shared(25)                                                           # 45 - 20: sourcing may not take one more
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "hot_reply_reserve"
    assert net.calls == [] and shared_calls() == 25 and not env.ledger.exists()
    set_shared(24)                                                           # one left before the reserve: this pull takes it
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1 and shared_calls() == 25 and len(net.calls) == 1
    # the shared cap is never read above public_data_enricher's own 45, whatever the policy says
    monkeypatch.setattr(qp, "pilot_policy", lambda: policy_with(rentcast_calls_month=100))
    assert rcs.pull_market(OTHER, now=NOW) == [] and rcs.last_report()["reason"] == "hot_reply_reserve" and len(net.calls) == 1


def test_an_unreadable_shared_counter_fails_closed(monkeypatch, env):
    env.research.parent.mkdir(parents=True)
    env.research.write_bytes(b"this is not a sqlite database at all " * 40)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "shared_usage_unreadable"
    assert net.calls == [] and not env.ledger.exists()


def test_the_shared_counter_read_never_creates_the_file(env):
    assert rcs.shared_used(NOW) == 0 and not env.research.exists()
    env.research.parent.mkdir(parents=True)
    env.research.touch()                                                     # an empty file: no table yet
    assert rcs.shared_used(NOW) == 0
    set_shared(7)
    assert rcs.shared_used(NOW) == 7 and rcs.shared_used(NOW + timedelta(days=40)) == 0   # another UTC month


def test_a_market_is_pulled_at_most_once_an_eastern_day(monkeypatch, env):
    net = Net(FakeResp(200, [row(1)]))
    monkeypatch.setattr(rcs, "_http", net)
    late = datetime(2026, 12, 3, 23, 30, tzinfo=ET)                         # already 04:30 UTC on Dec 4
    first = rcs.pull_market(MARKET, now=late)
    assert len(first) == 1
    assert rcs.pull_market(MARKET, now=datetime(2026, 12, 3, 23, 50, tzinfo=ET)) == first   # today's rows again, never bought again
    assert rcs.last_report()["reason"] == "from_cache" and not rcs.last_report()["claimed"] and len(net.calls) == 1
    assert rcs.pull_market(MARKET, now=datetime(2026, 12, 3, 23, 55)) == first  # a naive time is Eastern
    assert rcs.last_report()["reason"] == "from_cache"
    assert len(net.calls) == 1 and subcap_used(late) == 1 and shared_calls() == 1
    assert len(rcs.pull_market(MARKET, now=datetime(2026, 12, 4, 0, 10, tzinfo=ET))) == 1
    assert rcs.last_report()["reason"] == "ok"                               # Dec 4 is a new Eastern day: a new pull
    assert len(net.calls) == 2 and subcap_used(late) == 2


def test_a_spent_sub_cap_claims_nothing_shared_and_asks_nothing(monkeypatch, env):
    for _ in range(8):
        assert fls.claim("rentcast_listings", 8, NOW)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "subcap_spent"
    assert net.calls == [] and shared_calls() == 0 and subcap_used() == 8
    assert (rcs.read_state() or {}).get("pulls", {}) == {}                  # nothing spent: no day mark


def test_a_refused_shared_claim_asks_nothing_and_marks_nothing(monkeypatch, env):
    monkeypatch.setattr(pde, "claim_rentcast", lambda now=None: False)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "shared_cap_spent"
    assert net.calls == [] and not rcs.last_report()["claimed"]
    assert subcap_used() == 1                                                # the sub-cap slot stays used (documented)
    assert (rcs.read_state() or {}).get("pulls", {}) == {}


def test_a_dry_run_spends_nothing_and_writes_nothing(monkeypatch, env):
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW, dry=True) == []
    rep = rcs.last_report()
    assert rep["reason"] == "dry_run" and not rep["claimed"] and not rep["requested"]
    assert net.calls == [] and not env.state.exists() and not env.ledger.exists() and not env.research.exists()
    # with both ledgers on disk, a dry run changes neither by a byte
    set_shared(3)
    assert fls.claim("hunter", 45, NOW)
    before = (env.research.read_bytes(), env.ledger.read_bytes())
    assert rcs.pull_market(MARKET, now=NOW, dry=True) == []
    assert (env.research.read_bytes(), env.ledger.read_bytes()) == before
    assert subcap_used() == 0 and shared_calls() == 3 and not env.state_file.exists() and net.calls == []
    assert not list(env.state.glob(".rentcast*"))                           # not even the lock file
    assert rcs.last_report()["would_request"] is True                       # a live call would claim and ask now ...
    for _ in range(8):
        assert fls.claim("rentcast_listings", 8, NOW)
    rcs.pull_market(MARKET, now=NOW, dry=True)
    assert rcs.last_report()["would_request"] is False and subcap_used() == 8   # ... not with the sub-cap spent (read, never claimed)


# =============================================================================================================================
# the claims come first
# =============================================================================================================================
def test_both_claims_are_taken_before_the_request(monkeypatch, env):
    order: list = []
    real_claim, real_shared = fls.claim, pde.claim_rentcast
    monkeypatch.setattr(fls, "claim", lambda p, cap, now=None: order.append(("subcap", p, cap)) or real_claim(p, cap, now))
    monkeypatch.setattr(pde, "claim_rentcast", lambda now=None: order.append(("shared",)) or real_shared(now))
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [row(1)]), check=lambda: order.append(("request",))))
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1
    assert order == [("subcap", "rentcast_listings", 8), ("shared",), ("request",)]


def test_the_claims_and_the_days_mark_are_on_disk_when_the_request_goes(monkeypatch, env):
    problems: list = []

    def check():
        if subcap_used() != 1:
            problems.append("sub-cap not claimed")
        if shared_calls() != 1:
            problems.append("shared counter not claimed")
        doc = json.loads(env.state_file.read_text()) if env.state_file.exists() else {}
        if (doc.get("pulls", {}).get("testville") or {}).get("day") != DAY:
            problems.append("no day mark")
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [row(1)]), check=check))
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1 and problems == []


def test_a_request_never_goes_without_a_successful_claim(monkeypatch, env):
    monkeypatch.setattr(fls, "claim", lambda *a, **k: False)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and net.calls == [] and shared_calls() == 0
    monkeypatch.setattr(fls, "claim", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    assert rcs.pull_market(MARKET, now=NOW) == [] and net.calls == []
    assert rcs.last_report()["reason"] == "error_OperationalError"


def test_a_day_mark_that_cannot_be_written_stops_the_request(monkeypatch, env):
    def no_write(doc):
        raise OSError("disk full")
    monkeypatch.setattr(rcs, "_write_state", no_write)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and net.calls == [] and rcs.last_report()["reason"] == "error_OSError"


def test_two_processes_never_both_pay_for_one_market(monkeypatch, env):
    net = Net(FakeResp(200, [row(1)]))
    other_answered = threading.Event()

    def slow(method, url, **kw):
        other_answered.wait(5)                                  # the other one asks while this paid request is still in flight
        return net(method, url, **kw)
    monkeypatch.setattr(rcs, "_http", slow)
    gate = threading.Barrier(2)
    results: list = []

    def worker():
        gate.wait()
        out = rcs.pull_market(MARKET, now=NOW)
        results.append(out)
        if not out:
            other_answered.set()
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(net.calls) == 1 and sorted(len(r) for r in results) == [0, 1]
    assert subcap_used() == 1 and shared_calls() == 1
    # once that request is answered, a later call gets its rows from today's cache: still one request, one claim
    assert rcs.pull_market(MARKET, now=NOW + timedelta(minutes=5)) == max(results, key=len)
    assert rcs.last_report()["reason"] == "from_cache" and len(net.calls) == 1 and subcap_used() == 1 and shared_calls() == 1


@pytest.mark.parametrize("meanwhile", ["refusal", "hot_replies"])
def test_what_changed_while_waiting_for_the_lock_is_honored(meanwhile, monkeypatch, env):
    """The reserve and RentCast's refusal are read again under the lock, right before the claims: another process may have recorded a
    401, or the hot replies may have taken their calls, while this one waited."""
    real_locked = rcs._locked

    @contextlib.contextmanager
    def another_process_went_first(timeout=None):
        with real_locked(timeout):
            if meanwhile == "refusal":
                doc = rcs.read_state() or rcs._fresh_state()
                doc["stop"] = {"code": "http_401", "at": NOW.isoformat(), "until": (NOW + timedelta(hours=24)).isoformat()}
                rcs._write_state(doc)
            else:
                set_shared(25)
            yield
    monkeypatch.setattr(rcs, "_locked", another_process_went_first)
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == []
    assert rcs.last_report()["reason"] == ("stopped_http_401" if meanwhile == "refusal" else "hot_reply_reserve")
    assert net.calls == [] and subcap_used() == 0 and shared_calls() == (0 if meanwhile == "refusal" else 25)


def test_a_busy_lock_claims_nothing(monkeypatch, env):
    env.state.mkdir(parents=True)
    fd = os.open(str(env.state / rcs.LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        monkeypatch.setattr(rcs, "LOCK_TIMEOUT", 0.1)
        monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
        assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "busy"
        assert net.calls == [] and subcap_used() == 0 and shared_calls() == 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_an_unreadable_state_file_claims_nothing_and_is_set_aside(monkeypatch, env):
    env.state.mkdir(parents=True)
    env.state_file.write_text("{ not json")
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(200, [row(1)])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "state_unreadable"
    assert net.calls == [] and subcap_used() == 0 and list(env.state.glob(f"{rcs.STATE_FILE}.corrupt-*"))
    assert len(rcs.pull_market(MARKET, now=NOW)) == 1                       # the next call starts from a fresh file


# =============================================================================================================================
# RentCast's refusals and failures
# =============================================================================================================================
@pytest.mark.parametrize("status", [401, 402, 403, 429])
def test_a_refusal_stops_rentcast_for_the_process_and_later_ones(status, monkeypatch, env):
    net = Net(FakeResp(status, {"status": status, "error": "refused", "message": "refused"}))
    monkeypatch.setattr(rcs, "_http", net)
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == f"stopped_http_{status}"
    assert rcs.pull_market(OTHER, now=NOW) == [] and rcs.last_report()["reason"] == f"stopped_http_{status}"
    assert len(net.calls) == 1 and subcap_used() == 1 and shared_calls() == 1
    assert rcs.budget_status(NOW)["stopped"] == f"http_{status}"
    rcs.reset_run_state()                                                    # a later process: the recorded refusal still holds
    assert rcs.pull_market(OTHER, now=NOW + timedelta(minutes=30)) == [] and len(net.calls) == 1
    net.answers = [FakeResp(200, [])]
    after = NOW + timedelta(hours=rcs.STOP_HOURS[status], minutes=1)
    assert rcs.budget_status(after)["stopped"] is None
    rcs.pull_market(OTHER, now=after)
    assert rcs.last_report()["reason"] == "ok" and len(net.calls) == 2
    assert "stop" not in rcs.read_state()                                    # a refusal that ran out leaves the file


def test_the_process_flag_stops_rentcast_even_when_the_refusal_cannot_be_recorded(monkeypatch, env):
    def disk_fails_from_now_on():
        monkeypatch.setattr(rcs, "_write_state", lambda doc: (_ for _ in ()).throw(OSError("disk full")))
    net = Net(FakeResp(401, {}), check=disk_fails_from_now_on)
    monkeypatch.setattr(rcs, "_http", net)
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "stopped_http_401"
    assert "stop" not in (rcs.read_state() or {})                           # not recorded on disk ...
    assert rcs.pull_market(OTHER, now=NOW) == [] and rcs.last_report()["reason"] == "stopped_http_401"   # ... the flag still holds
    assert len(net.calls) == 1 and subcap_used() == 1 and shared_calls() == 1


def test_clear_stop_lifts_a_recorded_refusal(monkeypatch, env):
    monkeypatch.setattr(rcs, "_http", net := Net(FakeResp(401, {})))
    rcs.pull_market(MARKET, now=NOW)
    assert rcs.clear_stop() is True and rcs.clear_stop() is False
    net.answers = [FakeResp(200, [])]
    rcs.pull_market(OTHER, now=NOW)
    assert rcs.last_report()["reason"] == "ok" and len(net.calls) == 2


def test_a_server_error_does_not_stop_rentcast_and_is_not_paid_for_twice_a_day(monkeypatch, env):
    net = Net(FakeResp(500, {"error": "x"}))
    monkeypatch.setattr(rcs, "_http", net)
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "http_500"
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "already_pulled_today"
    assert len(net.calls) == 1
    assert rcs.read_state()["pulls"]["testville"]["result"] == "http_500"
    net.answers = [FakeResp(200, [])]
    rcs.pull_market(OTHER, now=NOW)                                          # no stop: another market still asks
    assert rcs.last_report()["reason"] == "ok" and len(net.calls) == 2
    rcs.pull_market(MARKET, now=NOW + timedelta(days=1))
    assert len(net.calls) == 3 and subcap_used() == 3 and shared_calls() == 3


@pytest.mark.parametrize("answer", [FakeResp(200, {"listings": []}), FakeResp(200, ValueError("not json")), FakeResp(200, "text")])
def test_a_bad_body_is_no_answer(answer, monkeypatch):
    monkeypatch.setattr(rcs, "_http", Net(answer))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["reason"] == "bad_body"


def test_the_key_never_leaves_the_request_header(monkeypatch, env, caplog):
    caplog.set_level(logging.DEBUG)
    outputs = []
    net = Net(FakeResp(200, [row(1), row(2, price=120000, listing_type="Short Sale")]))
    monkeypatch.setattr(rcs, "_http", net)
    outputs.append(rcs.pull_market(MARKET, now=NOW))
    outputs.append(rcs.last_report())
    net.answers = [RuntimeError(f"connection reset while sending X-Api-Key: {KEY}")]
    outputs.append(rcs.pull_market(OTHER, now=NOW))                         # an exception whose text carries the key
    outputs.append(rcs.last_report())
    assert rcs.last_report()["reason"] == "request_error_RuntimeError"
    net.answers = [FakeResp(401, {"message": f"invalid key {KEY}"})]
    outputs.append(rcs.pull_market(OTHER, now=NOW + timedelta(days=1)))
    outputs.append(rcs.last_report())
    outputs.append(rcs.budget_status(NOW))
    assert all(c["headers"]["X-Api-Key"] == KEY for c in net.calls) and len(net.calls) == 3
    blob = json.dumps(outputs, default=str)
    assert key_pieces_in(blob) == [] and key_pieces_in(caplog.text) == []
    assert key_pieces_in(all_bytes(env.tmp)) == []                          # state file, both ledgers, the cache, the lock
    con = sqlite3.connect(env.ledger)
    keys = [k for (k,) in con.execute("SELECT key FROM cache")]
    con.close()
    assert keys == [f"rentcast_sale:testville:{DAY}"]


def test_pull_market_never_raises(monkeypatch):
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [None, "x", 5, [], {}, row(1)])))
    out = rcs.pull_market(MARKET, now=NOW)
    rep = rcs.last_report()
    assert len(out) == 1 and rep["dropped"]["bad_row"] == 4 and rep["dropped"]["state"] == 1
    monkeypatch.setattr(qp, "pilot_policy", lambda: (_ for _ in ()).throw(RuntimeError("policy file mid-edit")))
    assert rcs.pull_market(OTHER, now=NOW) == [] and rcs.last_report()["reason"] == "error_RuntimeError"
    monkeypatch.setattr(qp, "pilot_policy", lambda: copy.deepcopy(POLICY))
    assert rcs.pull_market(None, now=NOW) == [] and rcs.last_report()["reason"] == "bad_market"
    assert rcs.pull_market({"key": "x", "state": "OH"}, now=NOW) == [] and rcs.last_report()["reason"] == "bad_market"
    monkeypatch.setattr(rcs, "_http", Net(SimpleNamespace()))                # an answer with no status at all
    assert rcs.pull_market(OTHER, now=NOW) == [] and rcs.last_report()["reason"] == "http_0"


# =============================================================================================================================
# the screen
# =============================================================================================================================
def test_every_screen_keeps_out_what_it_should_and_counts_it(monkeypatch):
    rows = [
        row(1),                                                                           # kept
        {**row(2), "state": "IN"},                                                        # state
        row(3, zip_code="45999"),                                                         # zip_outside
        row(4, zip_code="45903"),                                                         # excluded_zip (the market's own list)
        row(5, zip_code="45902", city="TESTBURG  HEIGHTS"),                               # excluded_city (any case)
        row(6, zip_code="45902", city="Shaker Heights"),                                  # excluded_city (the Ohio floor)
        row(7, propertyType="Condo"),                                                     # type
        row(8, status="Inactive"),                                                        # status
        row(9, listing_type="Foreclosure"), row(10, listing_type="Short Sale"),
        row(11, listing_type="New Construction"), row(12, listing_type="Auction"), row(13, listing_type=None),
        row(14, price=40000), row(15, price=250000),                                      # price
        row(16, yearBuilt=2026), row(17, builder={"name": "Test Builder"}),               # new_construction
        row(18, propertyType="Multi-Family", unitCount=6),                                # units
        row(19, addressLine1="", formattedAddress=""),                                    # no_street
        row(20, listingOffice={"name": "Testco Land Bank Realty", "email": "office@example.com"}),   # institutional
        row(21, daysOnMarket=10),                                                         # fresh
        row(22, daysOnMarket=10, price=110000, history=hist(("2026-10-01", 120000, None))),   # fresh but cut: kept
        {**row(1), "id": "dup", "mlsNumber": "T9999"},                                    # duplicate street
        row(23, propertyType="Multi-Family"),                                             # kept, units None
        "not a record",                                                                   # bad_row
    ]
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, rows)))
    out = rcs.pull_market(MARKET, now=NOW)
    rep = rcs.last_report()
    assert [c["street"] for c in out] == ["122 Test St", "101 Test St", "123 Test St"]     # the cut first, then by days / ask
    assert out[0]["price_cut"] and out[2]["units"] is None and out[2]["property_type"] == "multi_family"
    want = {"bad_row": 1, "state": 1, "excluded_zip": 1, "excluded_city": 2, "excluded_policy": 0, "zip_outside": 1, "type": 1, "status": 1,
            "listing_type": 5, "price": 2, "new_construction": 2, "units": 1, "no_street": 1, "institutional": 1, "fresh": 1, "duplicate": 1}
    assert rep["dropped"] == want
    assert rep["listing_type"] == {"foreclosure": 1, "short_sale": 1, "new_construction": 1, "other": 1, "unknown": 1}
    assert rep["rows"] == len(rows) and rep["kept"] == 3 and rep["price_cuts"] == 1


def test_the_ohio_floor_and_the_policys_lists_apply_even_when_the_market_dict_has_none(monkeypatch):
    bare = {k: v for k, v in MARKET.items() if k not in ("exclude_zips", "exclude_cities")} | {"zips": ["45901", "45903", "44112"]}
    m = rcs.normalize_market(bare, POLICY)
    assert {"45903", "44112"} <= m["exclude_zips"] and {"testburg heights", "shaker heights", "east cleveland"} <= m["exclude_cities"]
    rows = [row(1), row(2, zip_code="45903"), row(3, zip_code="44112"), row(4, city="East Cleveland"), row(5, city="Testburg Heights")]
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, rows)))
    out = rcs.pull_market(bare, now=NOW)
    assert [c["street"] for c in out] == ["101 Test St"]
    assert rcs.last_report()["dropped"]["excluded_zip"] == 2 and rcs.last_report()["dropped"]["excluded_city"] == 2
    # a place engine.quant_pricing.pilot_market_for leaves out is out too, even when the caller's market dict lists the ZIP: a city on
    # the exclude_cities of the market the policy puts the ZIP in, or a ZIP no market lists that another market excludes
    pol = copy.deepcopy(POLICY)
    pol["markets"]["otherville"]["exclude_cities"] = ["Sample Heights"]
    pol["markets"]["otherville"]["exclude_zips"] = ["45912"]
    wide = rcs.normalize_market({**MARKET, "zips": ["45901", "45911", "45912"]}, pol)
    lim = rcs.limits(pol)
    assert rcs.screen_row(row(6, zip_code="45911", city="Sample Heights"), wide, lim, NOW, pol=pol) == "excluded_policy"
    assert rcs.screen_row(row(7, zip_code="45912"), wide, lim, NOW, pol=pol) == "excluded_policy"
    assert rcs.screen_row(row(8, zip_code="45911"), wide, lim, NOW, pol=pol) is None


def test_the_institutional_screen_stands_without_the_neighbours_list(monkeypatch):
    lim, m = rcs.limits(POLICY), market()
    for office in ("Testco Land Bank Realty", "HUD Homes Test Office"):
        r = row(1, listingOffice={"name": office, "email": "office@example.com"})
        assert rcs.screen_row(r, m, lim, NOW, pol=POLICY) == "institutional"
        with monkeypatch.context() as mp:
            mp.setattr(fls, "_INSTITUTIONAL_NAME", None, raising=False)      # free_lead_sourcing's private list moved or renamed
            assert rcs.screen_row(r, m, lim, NOW, pol=POLICY) == "institutional"
    assert rcs.screen_row(row(2, listingAgent={"name": "Testco Land Bank"}), m, lim, NOW, pol=POLICY) == "institutional"
    assert rcs.screen_row(row(3), m, lim, NOW, pol=POLICY) is None


def test_a_cut_does_not_qualify_a_fresh_listing_when_the_policy_says_so(monkeypatch):
    pol = copy.deepcopy(POLICY)
    pol["listing"]["price_reduced_qualifies"] = False
    monkeypatch.setattr(qp, "pilot_policy", lambda: pol)
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [row(22, daysOnMarket=10, price=110000, history=hist(("2026-10-01", 120000, None)))])))
    assert rcs.pull_market(MARKET, now=NOW) == [] and rcs.last_report()["dropped"]["fresh"] == 1


def test_the_city_asked_for_is_written_the_way_rentcast_matches_it():
    assert rcs.city_name("cleveland") == "Cleveland" and rcs.city_name("CLEVELAND") == "Cleveland"
    assert rcs.city_name("Fort Wayne") == "Fort Wayne" and rcs.city_name("st_louis") == "St Louis"
    assert rcs.normalize_market({**OTHER, "city": "Otherville"}, POLICY)["city"] == "Otherville"


# =============================================================================================================================
# budget status
# =============================================================================================================================
def test_budget_status_is_counts_and_codes_only(monkeypatch, env):
    st = rcs.budget_status(NOW)
    assert st["key_set"] and st["policy_active"] and st["would_pull"] and st["stopped"] is None and st["pulled_today"] == []
    assert st["listings"] == {"used": 0, "cap": 8}
    assert st["shared"] == {"used": 0, "cap": 45, "reserve": 20, "sourcing_limit": 25, "room": 25}
    assert not env.state.exists() and not env.research.exists()             # a status read writes nothing
    monkeypatch.setattr(rcs, "_http", Net(FakeResp(200, [row(1)])))
    rcs.pull_market(MARKET, now=NOW)
    st = rcs.budget_status(NOW)
    assert st["listings"]["used"] == 1 and st["shared"]["used"] == 1 and st["shared"]["room"] == 24 and st["pulled_today"] == ["testville"]
    assert KEY not in json.dumps(st)
    monkeypatch.delenv(rcs.KEY_ENV)
    assert rcs.budget_status(NOW)["key_set"] is False and rcs.budget_status(NOW)["would_pull"] is False
