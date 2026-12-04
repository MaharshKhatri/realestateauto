"""engine/public_data_enricher.py: geocode, parcel owner class, distress, flood, HUD rents, FRED velocity, the RentCast guard, the cache,
the robots policy and the runner hook.

Everything is offline: every HTTP request goes through a fake transport (pde.TRANSPORT; an unexpected request fails the test), every file
lives in tmp_path, and every street, name, e-mail, parcel id and figure below is invented.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests

from engine import public_data_enricher as pde
from engine import rental_yield as ry

ROOT = Path(__file__).resolve().parent.parent
ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 2, 20, 0, tzinfo=ET)
LAT, LON = 39.1001, -84.5101
STREET = "123 Example St"
ADDRESS = "123 Example St, Cincinnati, OH 45202"
REAL_VELOCITY_PARAMS = pde.velocity_params                 # the autouse fixture replaces these three; a few tests need the originals
REAL_PILOT_BLOCK_FN = pde._pilot_block_fn
REAL_POLICY_MARKETS = pde._policy_markets
UNSUPPORTED = "unsupported_county"

# The pilot policy's markets as the hook reads them (engine.quant_pricing.pilot_policy()["markets"]): the shipped tiers, states, counties
# and FIPS with a few of each market's ZIPs. The autouse fixture serves this copy, so no test depends on config/pilot_policy.yaml (one
# test reads the real file).
MARKETS = {
    "cincinnati": {"tier": 1, "state": "OH", "county": "Hamilton", "fips": "39061", "zips": ["45205", "45211"]},
    "columbus": {"tier": 1, "state": "OH", "county": "Franklin", "fips": "39049", "zips": ["43201", "43205"]},
    "indianapolis": {"tier": 1, "state": "IN", "county": "Marion", "fips": "18097", "zips": ["46201", "46203"]},
    "cleveland": {"tier": 2, "state": "OH", "county": "Cuyahoga", "fips": "39035", "zips": ["44102", "44105"],
                  "exclude_zips": ["44112", "44119", "44120"], "exclude_cities": ["East Cleveland", "Shaker Heights", "Garfield Heights"]},
    "akron": {"tier": 2, "state": "OH", "county": "Summit", "fips": "39153", "zips": ["44301", "44307"]},
    "dayton": {"tier": 2, "state": "OH", "county": "Montgomery", "fips": "39113", "zips": ["45402", "45405"]},
    "milwaukee": {"tier": 2, "state": "WI", "county": "Milwaukee", "fips": "55079", "zips": ["53206", "53208"]},
    "detroit": {"tier": 2, "state": "MI", "county": "Wayne", "fips": "26163", "zips": ["48204", "48205"]},
}
PARCEL_HOSTS = ("cagisonline", "franklincountyohio", "gis.indy.gov", "data.cincinnati-oh.gov", "maps2.columbus.gov")


# -- the fake network --------------------------------------------------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status: int = 200, payload=None, text: str | None = None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else (json.dumps(payload) if payload is not None else "")
        self.headers = {}

    def json(self):
        return self._payload if self._payload is not None else json.loads(self.text)


class Net:
    """(url substring, response | callable | exception) routes, first match wins; every request is recorded; no match = 404."""

    def __init__(self, *routes):
        self.routes = list(routes)
        self.calls: list[dict] = []

    def __call__(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        for needle, answer in self.routes:
            if needle in url:
                out = answer(method, url, kw) if callable(answer) else answer
                if isinstance(out, BaseException):
                    raise out
                return out
        return FakeResp(404, text="not found")

    def urls(self, needle: str = "") -> list[str]:
        return [c["url"] for c in self.calls if needle in c["url"]]

    def data_calls(self, needle: str = "") -> list[dict]:
        return [c for c in self.calls if needle in c["url"] and not c["url"].endswith("/robots.txt")]


CINCY_ROBOTS = "User-agent: *\nDisallow: /api/odata/\nDisallow: /login\nCrawl-delay: 1\n"


def robots(overrides: dict | None = None):
    """Today's robots answers: the five allowlisted hosts 404, Cincinnati's open-data portal a real file, the Living Atlas host 403."""
    table = {"data.cincinnati-oh.gov": FakeResp(200, text=CINCY_ROBOTS), "services.arcgis.com": FakeResp(403, text="Invalid URL")}
    table.update(overrides or {})

    def answer(method, url, kw):
        return table.get(url.split("/")[2], FakeResp(404, text="not found"))
    return answer


def arcgis(*attrs) -> FakeResp:
    return FakeResp(200, {"features": [{"attributes": dict(a)} for a in attrs]})


def ms(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


def years_ago(n: int) -> date:
    t = date.today()
    return t.replace(year=t.year - n)


def census(geoid: str = "390619999001001", key: str = "2020 Census Blocks", lat: float = LAT, lon: float = LON) -> dict:
    return {"result": {"input": {"benchmark": {"id": "4"}}, "addressMatches": [{
        "matchedAddress": "123 EXAMPLE ST, CINCINNATI, OH, 45202", "coordinates": {"x": lon, "y": lat},
        "geographies": {key: [{"GEOID": geoid, "STATE": geoid[:2], "COUNTY": geoid[2:5], "TRACT": geoid[5:11], "BLOCK": geoid[11:]}],
                        "Counties": [{"GEOID": geoid[:5]}], "States": [{"GEOID": geoid[:2]}]}}]}}


def cagis(**over) -> dict:
    a = {"PARCELID": "001200340056", "ADDRNO": "123", "ADDRST": "EXAMPLE", "ADDRSF": "ST", "LOC_ST_DIR": None,
         "OWNNM1": "SAMPLE ZEBRA J", "OWNNM2": None, "OWNAD1": "123 EXAMPLE ST", "OWNAD2": "CINCINNATI OH 45202", "OWNADCITY": "CINCINNATI",
         "OWNADSTATE": "OH", "OWNADZIP": "45202", "CLASS": 510, "EXLUCODE": "SF", "SALDAT": ms(years_ago(3)), "SALAMT": 85000.0, "NUMPCL": 1,
         "DELQ_TAXES": 0.0, "FORECL_FLAG": "N", "HMSD_FLAG": "N", "RED_25_FLAG": "Y", "RENT_REG_FLAG": None, "MKT_TOTAL_VAL": 90000.0,
         "ANNUAL_TAXES": 2100.5, "PAR_DELETED": None}
    a.update(over)
    return a


def franklin(**over) -> dict:
    a = {"PARCELID": "010-099991", "SITEADDRESS": "456 SAMPLE AVE", "ZIPCD": "43215", "OWNERNME1": "TEST HOLDINGS LLC", "OWNERNME2": None,
         "OWNERNME3": None, "MAILNME1": "PO BOX 12", "MAILNME2": "COLUMBUS OH 43215", "CLASSCD": "510", "CLASSDSCRP": "ONE-FAMILY DWLG",
         "SALEDATE": ms(years_ago(12)), "SALEPRICE": 64000.0, "OWNEROCCUPIED": "N", "HOMSTD": "N", "RENTAL": "Y", "FLOOD": "Y",
         "RESFLRAREA": 1200, "RESYRBLT": 1925, "BEDRMS": 3, "BATHS": 1, "HBATHS": 1, "TOTVALUEBASE": 99000.0, "TOTCNTTXOD": 3200.0}
    a.update(over)
    return a


def indy(**over) -> dict:
    a = {"PARCEL_I": 7654321, "STATEPARCELNUMBER": "49-00-00-000-000.000-101", "STNUMBER": "789", "PRE_DIR": None, "FULL_STNAME": "TEST RD",
         "CITY": "INDIANAPOLIS", "ZIPCODE": "46201", "FULLOWNERNAME": "EXAMPLE RENTALS, LLC", "OWNERADDRESS": "1 SAMPLE WAY",
         "OWNERCITY": "AUSTIN", "OWNERSTATE": "TX", "OWNERZIP": "73301", "OWNERFOREIGNSTATE": None, "OWNERFOREIGNCOUNTRY": None,
         "PROPERTY_CLASS": "RESIDENTIAL", "PROPERTY_SUB_CLASS": 510, "PROPERTY_SUB_CLASS_DESCRIPTION": "Res 1 fam dwelling platted lot",
         "ASSESSORYEAR_TOTALAV": 71000.0}
    a.update(over)
    return a


HUD = {"data": {"county_name": "Example County", "area_name": "Example, OH HUD Metro FMR Area", "smallarea_status": "1", "year": "2027",
                "basicdata": [
                    {"zip_code": "MSA level", "Efficiency": 1000, "One-Bedroom": 1100, "Two-Bedroom": 1400, "Three-Bedroom": 1800, "Four-Bedroom": 2100},
                    {"zip_code": "45202", "Efficiency": 1200, "One-Bedroom": 1300, "Two-Bedroom": 1600, "Three-Bedroom": 2000, "Four-Bedroom": 2300},
                    {"zip_code": "45299", "Efficiency": 900, "One-Bedroom": 950, "Two-Bedroom": 1200, "Three-Bedroom": 1500, "Four-Bedroom": 1700},
                    {"zip_code": "41099", "Efficiency": 250, "One-Bedroom": 260, "Two-Bedroom": 270, "Three-Bedroom": 280, "Four-Bedroom": 290}]}}


def fred_obs(values: list[str], start: str = "2026-10-01") -> dict:
    """13 monthly observations, newest first, the way FRED returns them with sort_order=desc."""
    y, m = int(start[:4]), int(start[5:7])
    obs = []
    for v in values:
        obs.append({"realtime_start": "2026-12-02", "realtime_end": "2026-12-02", "date": f"{y:04d}-{m:02d}-01", "value": v})
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return {"count": len(obs), "observations": obs}


FRED = {"MEDDAYONMAR": fred_obs(["66", "60", ".", "55", "52", "50", "49", "48", "47", "46", "45", "44", "50"]),
        "PRIREDCOU": fred_obs(["300", "290", "280", "270", "260", "250", "240", "230", "220", "210", "205", "202", "200"]),
        "ACTLISCOU": fred_obs(["1000"] * 13)}


def fred_route(method, url, kw):
    sid = (kw.get("params") or {}).get("series_id", "")
    for prefix, payload in FRED.items():
        if sid.startswith(prefix):
            return FakeResp(200, payload)
    return FakeResp(400, {"error_message": "Bad Request. The series does not exist."})


def cincy_route(rows):
    return lambda method, url, kw: FakeResp(200, rows)


def full_net(*extra, owner=("EXAMPLE BANK NATIONAL ASSOCIATION", "AS TRUSTEE"), cincy_rows=None, **cagis_over) -> Net:
    """A whole Hamilton County house: Census, CAGIS, Cincinnati code cases, HUD and FRED."""
    rows = cincy_rows if cincy_rows is not None else [
        {"number_key": "CASE0001", "work_subtype": "Building Enforcement", "comp_type_desc": "Building Code - Exterior", "entered_date": "2026-09-14T00:00:00.000",
         "data_status": "NEW", "data_status_display": "Intake - New Case", "status_class": "OPEN", "full_address": "123 EXAMPLE ST"}]
    attrs = cagis(OWNNM1=owner[0], OWNNM2=owner[1] if len(owner) > 1 else None, **cagis_over)
    return Net(*extra, ("/robots.txt", robots()), ("geocoding.geo.census.gov", FakeResp(200, census())), ("cagisonline", arcgis(attrs)),
               ("data.cincinnati-oh.gov", cincy_route(rows)), ("huduser.gov", FakeResp(200, HUD)), ("stlouisfed.org", fred_route))


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PUBLIC_DATA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PUBLIC_DATA_CACHE_DB", str(tmp_path / "state" / "public_data_cache.db"))
    monkeypatch.setenv("RESEARCH_USAGE_DB", str(tmp_path / "state" / "research_usage.db"))
    for name in ("HUD_FMR_TOKEN", "FRED_API_KEY", "RENTCAST_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(pde, "SLEEP", lambda seconds: None)
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: None)          # the owner-kind rule; the policy function has its own test
    monkeypatch.setattr(pde, "velocity_params", lambda: dict(pde.VELOCITY_DEFAULTS))
    monkeypatch.setattr(pde, "_policy_markets", lambda: json.loads(json.dumps(MARKETS)))    # a fresh copy each call

    def no_network(method, url, **kw):
        raise AssertionError(f"unexpected request: {method} {url}")
    monkeypatch.setattr(pde, "TRANSPORT", no_network)
    pde.reset_run(robots=True)
    pde._SITE.clear()
    yield
    pde.reset_run(robots=True)
    pde._SITE.clear()


def use(monkeypatch, net: Net) -> Net:
    monkeypatch.setattr(pde, "TRANSPORT", net)
    return net


def keys_on(monkeypatch):
    monkeypatch.setenv("HUD_FMR_TOKEN", "test-hud-token")
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")


# == Census ==================================================================================================================================
@pytest.mark.parametrize("key", ["2020 Census Blocks", "2030 Census Blocks"])
def test_the_census_block_geoid_is_read_from_whichever_vintage_key_ends_in_census_blocks(key):
    geo = pde.parse_census(census(key=key))
    assert geo == {"matched_address": "123 EXAMPLE ST, CINCINNATI, OH, 45202", "lat": LAT, "lon": LON, "state_fips": "39",
                   "county_fips": "39061", "tract": "999900", "block": "1001", "geoid": "390619999001001"}


def test_no_match_is_none_and_a_bad_answer_is_a_parse_error(monkeypatch):
    assert pde.parse_census({"result": {"addressMatches": []}}) is None
    with pytest.raises(ValueError):
        pde.parse_census({"unexpected": True})
    use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", FakeResp(200, {"result": {"addressMatches": []}}))))
    assert pde.geocode(ADDRESS) is None and pde.last_errors() == {pde.SRC_CENSUS: "not_found"}
    # the "not found" answer is cached (3 days): no second request
    assert pde.geocode(ADDRESS) is None and len(pde.TRANSPORT.data_calls("geocoding")) == 1


def test_geocode_sends_the_documented_parameters_with_a_generic_user_agent(monkeypatch):
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", FakeResp(200, census()))))
    geo = pde.geocode(ADDRESS)
    assert geo["geoid"] == "390619999001001" and geo["county_fips"] == "39061"
    call = net.data_calls("geocoding")[0]
    assert call["params"]["benchmark"] == "Public_AR_Current" and call["params"]["vintage"] == "Current_Current"
    assert "@" not in pde.GENERIC_UA and all(c["headers"]["User-Agent"] == pde.GENERIC_UA for c in net.calls)


def test_the_batch_geocoder_parses_its_csv_defensively_and_caches_each_answer(monkeypatch):
    out = ('"1","123 EXAMPLE ST, CINCINNATI, OH, 45202","Match","Exact","123 EXAMPLE ST, CINCINNATI, OH, 45202","-84.5101,39.1001","1","L","39","061","999900","1001"\n'
           '"2","456 SAMPLE AVE, COLUMBUS, OH, 43215","No_Match"\n'
           '"3","garbled row"\n')
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("addressbatch", FakeResp(200, text=out))))
    got = pde.geocode_batch([{"id": "1", "street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202"},
                             ("2", "456 Sample Ave", "Columbus", "OH", "43215"), ("3", "789 Test Rd", "Indianapolis", "IN", "46201")])
    assert got["1"]["geoid"] == "390619999001001" and got["1"]["lat"] == LAT and got["1"]["lon"] == LON
    assert got["2"] is None and got["3"] is None
    upload = net.data_calls("addressbatch")[0]
    assert upload["method"] == "POST" and "addressFile" in upload["files"] and upload["data"]["benchmark"] == "Public_AR_Current"
    # the matched address is now in the single-address cache: geocode() costs nothing
    assert pde.geocode("123 Example St, Cincinnati, OH 45202")["geoid"] == "390619999001001"
    assert len(net.data_calls()) == 1


# == owner classification and the parcel layers ==============================================================================================
@pytest.mark.parametrize("owner,kind,blocked", [
    (("TEST HOLDINGS LLC",), "entity", None),
    (("EXAMPLE BANK NATIONAL ASSOCIATION", "AS TRUSTEE"), "bank", "bank_reo_owner"),
    (("EXAMPLEBANK N A",), "bank", "bank_reo_owner"),                   # "N.A." after a bank word with no space before BANK
    (("HAMILTON COUNTY LAND REUTILIZATION CORPORATION",), "land_bank", "land_bank_owner"),
    (("INVITATION HOMES EXAMPLE LP",), "institutional", "institutional_owner"),
    (("AMH 2099-1 BORROWER LLC",), "institutional", "institutional_owner"),
    (("CINCINNATI CITY OF",), "government", "government_owner"),
    (("OPENDOOR PROPERTY Z LLC",), "ibuyer", "ibuyer_owner"),
    (("EXAMPLE RECEIVERSHIP LLC",), "receiver", "receiver_owner"),
])
def test_cagis_owner_kinds_and_their_block_reasons(monkeypatch, owner, kind, blocked):
    use(monkeypatch, Net(("/robots.txt", robots()), ("cagisonline", arcgis(cagis(OWNNM1=owner[0], OWNNM2=owner[1] if len(owner) > 1 else None)))))
    rec = pde.parcel_lookup("OH", "39061", address=ADDRESS, lat=LAT, lon=LON)
    assert rec["source"] == pde.SRC_CAGIS and rec["parcel_id"] == "001200340056"
    assert rec["owner_kind"] == kind in pde.OWNER_KINDS and rec["owner_entity"] == " ".join(owner[0].replace("-", " ").split())
    assert pde.block_reason_for(rec) == blocked
    assert set(rec) == set(pde.PARCEL_KEYS)                            # the contract keys, nothing internal


def test_an_individual_owner_is_never_named_anywhere_not_even_in_the_cache(monkeypatch, tmp_path):
    keys_on(monkeypatch)
    use(monkeypatch, full_net(owner=("SAMPLE ZEBRA J", "SAMPLE QUINN")))
    pd = pde.enrich({"street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202"})
    assert pd["parcel"]["owner_kind"] == "individual" and pd["parcel"]["owner_entity"] is None and pd["block_reason"] is None
    text = json.dumps(pd)
    assert "ZEBRA" not in text and "QUINN" not in text
    assert b"ZEBRA" not in (tmp_path / "state" / "public_data_cache.db").read_bytes()


def test_personal_trusts_estates_and_care_of_lines():
    assert pde.classify_owner(["SAMPLE ZEBRA J TR"]) == pde.OwnerClass("entity", None, False)          # a trust, but a person's: not named
    assert pde.classify_owner(["SAMPLE ZEBRA CO TRUSTEE"]).entity is None
    assert pde.classify_owner(["ESTATE OF SAMPLE ZEBRA"]) == pde.OwnerClass("individual", None, True)
    assert pde.classify_owner(["SAMPLE ZEBRA LIFE ESTATE"]).estate is False
    assert pde.classify_owner(["SAMPLE ZEBRA", "C/O EXAMPLE BANK"]).kind == "individual"             # the mail drop is not the owner
    assert pde.classify_owner(["SAMPLE, ZEBRA J"]).kind == "individual"                               # Indianapolis "LAST, FIRST"
    assert pde.classify_owner(["TEST HOLDINGS, LLC"]) == pde.OwnerClass("entity", "TEST HOLDINGS LLC", False)
    assert pde.classify_owner(["SAMPLE ZEBRA & TEST HOLDINGS LLC"]).entity == "TEST HOLDINGS LLC"      # never the co-listed person
    assert pde.classify_owner([None, " "]).kind == "unknown"


def test_a_person_named_as_trustee_or_carrying_a_short_bank_token_is_never_a_named_bank():
    # "AS TRUSTEE" / "TRUSTEE FOR" mark an ORGANIZATION as a bank / REO trustee; a person as trustee holds a family trust: unnamed, not blocked
    assert pde.classify_owner(["SAMPLE ZEBRA AS TRUSTEE"]) == pde.OwnerClass("entity", None, False)
    assert pde.classify_owner(["SAMPLE ZEBRA TRUSTEE FOR THE ZEBRA FAMILY TRUST"]) == pde.OwnerClass("entity", None, False)
    assert pde.classify_owner(["TEST HOLDINGS LLC AS TRUSTEE"]) == pde.OwnerClass("bank", "TEST HOLDINGS LLC AS TRUSTEE", False)
    assert pde.block_reason_for({"owner_kind": pde.classify_owner(["SAMPLE ZEBRA AS TRUSTEE"]).kind}) is None
    # a short token a person's name can hold (HUD, REO ...) never makes the name printable, whatever kind it suggests
    assert pde.classify_owner(["SAMPLE HUD"]).entity is None and pde.classify_owner(["REO SAMPLE ZEBRA"]).entity is None
    # two trailing initials are not "N.A."
    assert pde.classify_owner(["SAMPLE ZEBRA N A"]) == pde.OwnerClass("individual", None, False)
    assert pde.classify_owner(["EXAMPLEBANK, N.A."]) == pde.OwnerClass("bank", "EXAMPLEBANK N A", False)


def test_long_held_absentee_out_of_state_and_delinquent_boosts(monkeypatch):
    use(monkeypatch, Net(("/robots.txt", robots()), ("cagisonline", arcgis(cagis(
        OWNNM1="TEST HOLDINGS LLC", SALDAT=ms(years_ago(15)), OWNAD1="900 OTHER RD", OWNAD2="TAMPA FL 33601", OWNADSTATE="FL",
        RED_25_FLAG="N", DELQ_TAXES=1234.5, FORECL_FLAG="Y")))))
    rec = pde._parcel_internal("OH", "39061", address=ADDRESS, lat=LAT, lon=LON)
    assert rec["owner_years"] >= 14.9 and rec["absentee"] is True and rec["out_of_state"] is True and rec["delinquent"] is True
    assert pde.boosts_for(rec, []) == ["long_held", "absentee", "out_of_state", "tax_delinquent", "foreclosure"]


def test_an_owner_occupant_is_not_absentee_and_a_recent_buyer_is_not_long_held(monkeypatch):
    use(monkeypatch, Net(("/robots.txt", robots()), ("cagisonline", arcgis(cagis(OWNAD1="PO BOX 77", RED_25_FLAG="Y")))))
    rec = pde._parcel_internal("OH", "39061", address=ADDRESS, lat=LAT, lon=LON)
    assert rec["absentee"] is False and rec["out_of_state"] is False and rec["owner_years"] < 10 and rec["delinquent"] is False
    assert pde.boosts_for(rec, []) == []


def test_a_mailing_line_that_runs_on_into_its_city_is_still_the_property():
    site = pde.parse_street("456 W SAMPLE AVE")
    assert pde.mail_is_property(site, pde.parse_street("456 W SAMPLE AVE COLUMBUS OH 43215"))
    assert not pde.mail_is_property(site, pde.parse_street("456 W SAMPLEX AVE"))
    assert not pde.mail_is_property(site, pde.parse_street("457 W SAMPLE AVE"))


def test_franklin_flood_flag_building_facts_and_the_absentee_po_box(monkeypatch):
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("franklincountyohio", arcgis(franklin()))))
    rec = pde.parcel_lookup("OH", "39049", address="456 Sample Ave, Columbus, OH 43215", lat=39.96, lon=-83.0)
    assert rec["source"] == pde.SRC_FRANKLIN and rec["parcel_id"] == "010-099991" and rec["owner_kind"] == "entity"
    assert (rec["flood_flag"], rec["beds"], rec["baths"], rec["sqft"], rec["year_built"]) == (True, 3, 1.5, 1200, 1925)
    assert (rec["rental"], rec["homestead"], rec["absentee"], rec["out_of_state"]) == (True, False, True, False)
    assert rec["owner_years"] >= 11.9
    assert pde.flood_zone(None, None, parcel=rec) == {"status": "flagged", "zone": None, "sfha": True, "source": pde.SRC_FRANKLIN}
    where = net.data_calls("franklincountyohio")[0]["params"]["where"]
    assert where == "SITEADDRESS LIKE '456 %'"                                     # with a point: the house number inside a small envelope


def test_two_equally_good_parcels_are_ambiguous_never_a_guess(monkeypatch):
    use(monkeypatch, Net(("/robots.txt", robots()), ("cagisonline", arcgis(cagis(PARCELID="001200340056"), cagis(PARCELID="001200340099")))))
    assert pde.parcel_lookup("OH", "39061", address=ADDRESS) is None
    assert pde.last_errors() == {pde.SRC_CAGIS: "ambiguous"}


def test_marion_parcel_owner_out_of_state_and_the_landlord_registry(monkeypatch):
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("MapServer/27", arcgis({"PARCEL_C": "7654321"})), ("MapServer/10", arcgis(indy()))))
    rec = pde.parcel_lookup("IN", "18097", address="789 Test Rd, Indianapolis, IN 46201")
    assert rec["source"] == pde.SRC_INDY and rec["parcel_id"] == "7654321" and rec["owner_entity"] == "EXAMPLE RENTALS LLC"
    assert (rec["out_of_state"], rec["absentee"], rec["rental"], rec["class_code"], rec["market_value"]) == (True, True, True, "510", 71000)
    landlord = net.data_calls("MapServer/27")[0]["params"]
    assert landlord["where"] == "PARCEL_C='7654321'" and landlord["outFields"] == "PARCEL_C"


def test_an_operator_listed_parcel_is_blocked_from_the_ignored_state_file(monkeypatch, tmp_path):
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "blocked_parcels.json").write_text(json.dumps({"parcels": ["0012-0034-0056"]}))
    use(monkeypatch, Net(("/robots.txt", robots()), ("cagisonline", arcgis(cagis(OWNNM1="TEST HOLDINGS LLC")))))
    rec = pde.parcel_lookup("OH", "39061", address=ADDRESS, lat=LAT, lon=LON)
    assert pde.block_reason_for(rec) == "blocked_parcel"


def test_the_never_pursue_list_is_the_file_the_policy_reads(monkeypatch, tmp_path):
    """PILOT_BLOCKED_PARCELS (engine/offer_math.BLOCKED_PARCELS_ENV) moves the list for the policy AND this module: an unreadable list there
    makes the policy block every parcel, so the hook must see that same file as unreadable and skip its run."""
    elsewhere = tmp_path / "elsewhere" / "never_pursue.json"
    elsewhere.parent.mkdir(parents=True)
    monkeypatch.setenv("PILOT_BLOCKED_PARCELS", str(elsewhere))
    assert pde.blocked_parcels_path() == elsewhere and pde.blocked_parcels_problem() is None        # missing: nothing blocked
    elsewhere.write_text('{"parcels": ["0012-0034-0056"]}', encoding="utf-8")
    assert pde.block_reason_for({"parcel_id": "001200340056", "owner_kind": "individual"}) == "blocked_parcel"
    elsewhere.write_text('{"parcels": ["0012-0034', encoding="utf-8")                                  # cut off mid-edit
    assert pde.blocked_parcels_problem() == "unreadable"
    monkeypatch.delenv("PILOT_BLOCKED_PARCELS")
    assert pde.blocked_parcels_path() == tmp_path / "state" / "blocked_parcels.json" and pde.blocked_parcels_problem() is None


def test_the_pilot_policy_function_decides_and_never_sees_an_individuals_name(monkeypatch):
    seen = []

    def policy(**kw):
        seen.append(kw)
        return "pilot: entity owner on a watch list" if kw["owner_kind"] == "entity" else None
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: policy)
    assert pde.block_reason_for({"parcel_id": "1", "owner_kind": "entity", "owner_entity": "TEST HOLDINGS LLC"},
                                listing_text="sold as-is") == "pilot: entity owner on a watch list"
    assert pde.block_reason_for({"parcel_id": "2", "owner_kind": "individual", "owner_entity": None, "_estate": True}) is None
    assert seen[0]["owner_name"] == "TEST HOLDINGS LLC" and seen[0]["listing_text"] == "sold as-is" and seen[0]["parcel_id"] == "1"
    assert seen[1]["owner_name"] is None and seen[1]["flags"]["estate"] is True and seen[1]["owner_kind"] == "individual"

    def broken(**kw):
        raise RuntimeError("policy file missing")
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: broken)
    assert pde.block_reason_for({"owner_kind": "bank", "owner_entity": "EXAMPLE BANK"}) == "bank_reo_owner"      # the rule stands in


def test_the_real_pilot_block_function_accepts_what_the_enricher_passes(monkeypatch, tmp_path):
    fn = REAL_PILOT_BLOCK_FN()
    if fn is None:
        pytest.skip("engine.offer_math.pilot_block_reason is not available")
    monkeypatch.setenv("PILOT_BLOCKED_PARCELS", str(tmp_path / "state" / "no_blocked_parcels.json"))     # never the real state/ list
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: fn)
    bank = pde.block_reason_for({"parcel_id": "1", "owner_kind": "bank", "owner_entity": "EXAMPLE BANK NATIONAL ASSOCIATION"})
    assert bank and "EXAMPLE" not in bank                                    # the category, never the owner
    assert pde.block_reason_for({"parcel_id": "2", "owner_kind": "entity", "owner_entity": "TEST HOLDINGS LLC"}) is None
    assert pde.block_reason_for({"parcel_id": "3", "owner_kind": "individual", "owner_entity": None}) is None
    assert pde.block_reason_for({"parcel_id": "4", "owner_kind": "individual"}, listing_text="Sold through an online auction.")


# == distress ===============================================================================================================================
def test_cincinnati_cases_open_closed_skipped_and_condemned(monkeypatch):
    rows = [{"number_key": "C1", "work_subtype": "Building Enforcement", "comp_type_desc": "Building Code - Roof", "entered_date": "2026-08-01T00:00:00.000",
             "data_status_display": "Orders Issued", "status_class": "OPEN", "full_address": "123 EXAMPLE ST"},
            {"number_key": "C2", "work_subtype": "Property Enforcement", "comp_type_desc": "Litter", "entered_date": "2025-03-01T00:00:00.000",
             "data_status_display": "Closed", "status_class": "CLOS", "full_address": "123 EXAMPLE ST"},
            {"number_key": "C3", "work_subtype": "Abandoned Vehicles", "entered_date": "2026-01-01T00:00:00.000", "status_class": "OPEN",
             "full_address": "123 EXAMPLE ST"},
            {"number_key": "C4", "work_subtype": "Vacated and Condemned Buildings", "entered_date": "2026-02-01T00:00:00.000",
             "data_status_display": "Condemned", "status_class": "OPEN", "full_address": "123 EXAMPLE ST"}]
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("data.cincinnati-oh.gov", cincy_route(rows))))
    out = pde.distress_signals("OH", "39061", address=ADDRESS)
    assert [(d["kind"], d["open"], d["case"]) for d in out] == [("code_violation", True, "C1"), ("condemnation", True, "C4"),
                                                                 ("code_violation", False, "C2")]
    assert pde.boosts_for({}, out) == ["code_violation_open", "condemned"]
    where = net.data_calls("data.cincinnati-oh.gov")[0]["params"]["$where"]
    assert "full_address in (" in where and "'123 EXAMPLE ST'" in where and "entered_date >= '" in where
    assert pde.host_interval("data.cincinnati-oh.gov") == 1.0                   # its robots.txt Crawl-delay


def test_columbus_cases_join_on_the_parcel_number_without_the_dash(monkeypatch):
    rows = [{"B1_ALT_ID": "26440-1", "B1_PER_TYPE": "Housing Code Inspection", "B1_PER_SUB_TYPE": "Structure", "B1_PARCEL_NBR": "010099991",
             "SITE_ADDRESS": "456 SAMPLE AVE", "B1_FILE_DD": ms(date(2026, 11, 1)), "B1_APPL_STATUS": "Active"},
            {"B1_ALT_ID": "26440-2", "B1_PER_TYPE": "Emergency Order", "B1_PARCEL_NBR": "010099991", "SITE_ADDRESS": "456 SAMPLE AVE",
             "B1_FILE_DD": ms(date(2026, 5, 1)), "B1_APPL_STATUS": "Court Closed"},
            {"B1_ALT_ID": "26440-3", "B1_PER_TYPE": "Community Noise", "B1_PARCEL_NBR": "010099991", "SITE_ADDRESS": "456 SAMPLE AVE",
             "B1_FILE_DD": ms(date(2026, 6, 1)), "B1_APPL_STATUS": "Active"}]
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("maps2.columbus.gov", arcgis(*rows))))
    out = pde.distress_signals("OH", "39049", address="456 Sample Ave, Columbus, OH 43215", parcel_id="010-099991")
    assert [(d["kind"], d["open"], d["date"]) for d in out] == [("code_violation", True, "2026-11-01"), ("condemnation", False, "2026-05-01")]
    assert net.data_calls("maps2")[0]["params"]["where"].startswith("B1_PARCEL_NBR='010099991' AND B1_FILE_DD >= DATE '")
    assert all(pde.columbus_open(s) for s in ("Active", "Civil Injunction", "Court", "PACE - Active"))
    assert not any(pde.columbus_open(s) for s in ("Closed", "Court Closed", "PACE - Closed", "Void", None, ""))


def test_indianapolis_tax_sale_and_vacant_list_by_parcel(monkeypatch):
    year = date.today().year
    tax = [{"PARCEL_I": 7654321, "TAXYEAR": f"{year - 2} PAYABLE {year - 1}", "STATUSNAME": "On List", "STATUSDATE": ms(date(2026, 10, 1)), "MINIMUMBID": 741.0},
           {"PARCEL_I": 7654321, "TAXYEAR": f"{year - 3} PAYABLE {year - 2}", "STATUSNAME": "Owner Redeemed", "STATUSDATE": ms(date(2025, 10, 1)), "MINIMUMBID": 500.0},
           {"PARCEL_I": 7654321, "TAXYEAR": f"{year - 9} PAYABLE {year - 8}", "STATUSNAME": "Sold", "STATUSDATE": ms(date(2018, 10, 1)), "MINIMUMBID": 300.0}]
    use(monkeypatch, Net(("/robots.txt", robots()), ("TaxSaleViewer", arcgis(*tax)), ("MapServer/16", arcgis({"PARCEL_I": 7654321, "STATUS": "VACANT"}))))
    out = pde.distress_signals("IN", "18097", address="789 Test Rd, Indianapolis, IN 46201", parcel_id="7654321")
    assert [(d["kind"], d["open"], d.get("amount")) for d in out] == [("tax_sale", True, 741), ("vacant", True, None), ("tax_sale", False, 500)]
    assert pde.boosts_for({}, out) == ["tax_sale", "vacant"]


# == flood ==================================================================================================================================
def test_hazards_fema_gov_is_refused_without_a_single_request():
    ok, why = pde.robots_ok("https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28/query?geometry=-84.5,39.1")
    assert ok is False and "never automated" in why
    assert pde.robots_ok("https://hazards.fema.gov/robots.txt")[0] is False
    # and no flood lookup ever goes there (the transport would fail this test on any request)
    assert pde.flood_zone(LAT, LON) == {"status": "unknown", "zone": None, "sfha": None, "source": None}


def test_the_living_atlas_copy_is_refused_by_default_and_flood_stays_unknown(monkeypatch):
    net = use(monkeypatch, Net(("/robots.txt", robots())))
    assert pde.flood_zone(LAT, LON) == pde.UNKNOWN_FLOOD and net.calls == []
    assert pde.robots_ok(pde.LIVING_ATLAS_FLOOD)[0] is False                    # robots.txt answers 403 there
    assert net.urls() == ["https://services.arcgis.com/robots.txt"]


@pytest.mark.parametrize("attrs,status,sfha", [({"FLD_ZONE": "AE", "SFHA_TF": "T"}, "flagged", True),
                                                ({"FLD_ZONE": "X", "SFHA_TF": "F"}, "clear", False),
                                                (None, "unknown", None)])
def test_the_living_atlas_copy_only_with_an_operator_opt_in(monkeypatch, attrs, status, sfha):
    monkeypatch.setattr(pde, "LENIENT_403_OPT_IN", frozenset({"services.arcgis.com"}))
    use(monkeypatch, Net(("/robots.txt", robots()), ("services.arcgis.com", arcgis(attrs) if attrs else arcgis())))
    out = pde.flood_zone(LAT, LON)
    assert out["status"] == status and out["sfha"] == sfha


# == robots policy ===========================================================================================================================
def test_robots_is_strict_200_parsed_404_only_for_the_allowlist_403_and_5xx_refuse(monkeypatch):
    table = {"gis.indy.gov": FakeResp(403), "cagisonline.hamilton-co.org": FakeResp(404), "data.cincinnati-oh.gov": FakeResp(404),
             "example.org": FakeResp(500), "example.net": FakeResp(200, text="User-agent: *\nDisallow: /private/\nCrawl-delay: 3\n")}
    net = use(monkeypatch, Net(("/robots.txt", robots(table)), ("down.example.com", requests.ConnectionError("no route"))))
    assert pde.robots_ok("https://gis.indy.gov/server/rest/services/x/MapServer/0/query")[0] is False          # 403 even on an allowlisted host
    assert pde.robots_ok("https://cagisonline.hamilton-co.org/arcgis/rest/services/HCE/Cadastral/MapServer/0/query")[0] is True
    assert pde.robots_ok("https://data.cincinnati-oh.gov/resource/x.json")[0] is False                         # 404 off the allowlist
    assert pde.robots_ok("https://example.org/data")[0] is False
    assert pde.robots_ok("https://down.example.com/data")[0] is False                                         # no answer: fail closed
    assert pde.robots_ok("https://example.net/private/x")[0] is False and pde.robots_ok("https://example.net/public/x")[0] is True
    assert pde.host_interval("example.net") == 3.0
    assert pde.robots_ok("https://api.stlouisfed.org/fred/series/observations")[0] is True                    # keyed API: no robots read
    assert len(net.urls("example.net/robots.txt")) == 1                                                        # read once per process
    # the policy itself: exactly the five hosts the operator named may run without a robots.txt; the 403 opt-in ships empty
    assert pde.LENIENT_404_HOSTS == {"geocoding.geo.census.gov", "cagisonline.hamilton-co.org", "gis.franklincountyohio.gov",
                                     "maps2.columbus.gov", "gis.indy.gov"}
    assert pde.LENIENT_403_OPT_IN == frozenset() and "hazards.fema.gov" in pde.REFUSED_HOSTS


def test_robots_groups_wildcards_and_longest_match():
    text = ("User-agent: *\nDisallow: /\n\nUser-agent: acq-opendata-research\nAllow: /resource/\nDisallow: /resource/secret\n"
            "Disallow: /*?*facet=\nAllow: /resource/secret/ok$\n")
    rules = pde.parse_robots(text)
    assert rules.allows("/resource/x.json?$where=1") and not rules.allows("/resource/secret/x")
    assert rules.allows("/resource/secret/ok") and not rules.allows("/resource/secret/ok/more")
    assert not rules.allows("/browse?q=1&facet=2") and rules.allows("/other")                 # our group replaces the '*' group
    assert pde.parse_robots("User-agent: *\nDisallow:\n").allows("/anything")                  # an empty Disallow is no rule


def test_the_robots_check_matches_the_query_string_a_request_carries(monkeypatch):
    rules = "User-agent: *\nCrawl-delay: 1\nDisallow: /*?*where\n"                             # the bare path is fine, a $where query is not
    net = use(monkeypatch, Net(("/robots.txt", robots({"data.cincinnati-oh.gov": FakeResp(200, text=rules)})),
                               ("data.cincinnati-oh.gov", cincy_route([]))))
    assert pde.robots_ok(pde.CINCY_CODE)[0] is True
    assert pde.distress_signals("OH", "39061", address=ADDRESS) == []
    assert pde.last_errors() == {pde.SRC_CINCY: "robots"} and not net.data_calls("data.cincinnati-oh.gov")


# == HTTP: one retry, stop-the-source, deadlines, per-source time limits =====================================================================
def test_one_retry_on_a_5xx_or_a_timeout_and_never_a_third_try(monkeypatch):
    answers = iter([FakeResp(503), FakeResp(200, census())])
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", lambda m, u, kw: next(answers))))
    assert pde.geocode(ADDRESS)["geoid"] == "390619999001001" and len(net.data_calls("geocoding")) == 2
    pde.reset_run(robots=True)
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", requests.Timeout("slow"))))
    assert pde.geocode("456 Sample Ave, Columbus, OH 43215") is None
    assert pde.last_errors() == {pde.SRC_CENSUS: "timeout"} and len(net.data_calls("geocoding")) == 2


def test_errors_are_never_cached(monkeypatch):
    use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", FakeResp(502))))
    assert pde.geocode(ADDRESS) is None and pde.last_errors() == {pde.SRC_CENSUS: "http_5xx"}
    assert pde.cache_get(pde.SRC_CENSUS, pde._addr_key(ADDRESS)) is None
    use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", FakeResp(200, census()))))
    assert pde.geocode(ADDRESS)["geoid"] == "390619999001001"


def test_a_403_stops_that_source_for_the_run_with_no_retry(monkeypatch):
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("cagisonline", FakeResp(403))))
    assert pde.parcel_lookup("OH", "39061", address=ADDRESS) is None and pde.last_errors() == {pde.SRC_CAGIS: "http_403"}
    assert pde.parcel_lookup("OH", "39061", address="456 Sample Ave, Cincinnati, OH 45202") is None
    assert pde.last_errors() == {pde.SRC_CAGIS: "stopped"} and len(net.data_calls("cagisonline")) == 1


def test_a_slow_source_is_cut_off_at_its_own_time_limit(monkeypatch):
    """A source that runs past its own time limit records "timeout": never a robots refusal, never a hang, and a worker abandoned at its
    limit can't change the result after enrich() returned it."""
    release, entered = threading.Event(), threading.Event()

    def stuck(method, url, kw):
        entered.set()
        release.wait(5)
        return FakeResp(503)                                     # answers late, and badly: the abandoned worker then fails on its own
    monkeypatch.setattr(pde, "JOIN_GRACE", 0.05)
    net = use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", stuck)))
    house = {"street": "456 Sample Ave", "city": "Columbus", "state": "OH", "zip": "43215"}
    # 1. the step's own limit is too short even to read robots.txt: a timeout, no robots refusal, no data request
    monkeypatch.setitem(pde.STEP_SECONDS, "geo", 0.3)
    pd = pde.enrich(house, budget_seconds=5)
    assert pd["errors"][pde.SRC_CENSUS] == "timeout" and pd["geo"] is None and not net.data_calls("geocoding")
    # 2. robots.txt already read (a new run: the verdict stays, the pacing starts over): the request goes out, hangs and is cut off
    assert pde.robots_ok(pde.CENSUS_ONELINE)[0] is True
    pde.reset_run()
    monkeypatch.setitem(pde.STEP_SECONDS, "geo", 1.2)
    started = time.monotonic()
    try:
        pd = pde.enrich(house, budget_seconds=5)
        took = time.monotonic() - started
    finally:
        release.set()
        for worker in [t for t in threading.enumerate() if t.name.startswith("public-data-")]:
            worker.join(5)
    assert entered.is_set() and took < 3.0
    assert pd["errors"][pde.SRC_CENSUS] == "timeout" and pd["geo"] is None     # the late http_5xx stayed in the abandoned worker


def test_an_exhausted_budget_makes_no_request():
    pd = pde.enrich({"street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202", "county_fips": "39061"}, budget_seconds=0)
    assert pd["errors"][pde.SRC_CENSUS] == "budget" and pd["geo"] is None and pd["parcel"] is None


# == HUD ====================================================================================================================================
def test_hud_zip_row_then_the_metro_row_from_one_cached_call(monkeypatch):
    monkeypatch.setenv("HUD_FMR_TOKEN", "test-hud-token")
    net = use(monkeypatch, Net(("huduser.gov", FakeResp(200, HUD))))
    assert pde.hud_fmr("39061", "45202") == {"year": "2027", "level": "zip", "area": "Example, OH HUD Metro FMR Area",
                                             "rents": {"0": 1200, "1": 1300, "2": 1600, "3": 2000, "4": 2300}}
    assert pde.hud_fmr("39061", "45277")["level"] == "msa" and pde.hud_fmr("39061")["rents"]["2"] == 1400
    assert len(net.calls) == 1 and net.calls[0]["url"].endswith("/fmr/data/3906199999")
    assert net.calls[0]["headers"]["Authorization"] == "Bearer test-hud-token"


def test_hud_without_a_token_is_none_with_a_code_and_no_request():
    assert pde.hud_fmr("39061", "45202") is None and pde.last_errors() == {pde.SRC_HUD: "no_key"}


def test_the_safmr_csv_is_the_layout_rental_yield_reads(monkeypatch, tmp_path):
    monkeypatch.setenv("HUD_FMR_TOKEN", "test-hud-token")
    use(monkeypatch, Net(("huduser.gov", FakeResp(200, HUD))))
    target = tmp_path / "state" / "hud" / "safmr.csv"
    res = pde.write_safmr_csv("39061", target)
    assert res["rows"] == 2 and res["dropped"] == 1 and res["year"] == "2027"
    assert target.read_text().splitlines()[0] == "zip_code,0BR,1BR,2BR,3BR,4BR" and "MSA" not in target.read_text()
    assert target.stat().st_mode & 0o777 == 0o600
    problems: list[str] = []
    table = ry.load_safmr(target, problems)
    assert problems == [] and table == {"45202": {0: 1200, 1: 1300, 2: 1600, 3: 2000, 4: 2300}, "45299": {0: 900, 1: 950, 2: 1200, 3: 1500, 4: 1700}}


def test_the_safmr_csv_is_never_written_into_a_tracked_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("HUD_FMR_TOKEN", "test-hud-token")
    net = use(monkeypatch, Net(("huduser.gov", FakeResp(200, HUD))))            # HUD would answer: only the path check stops the write
    for bad in (ROOT / "data" / "hud" / "safmr_test.csv", ROOT / "safmr_test.csv", ROOT / "config" / "safmr_test.csv",
                Path.home() / "safmr_test.csv"):
        with pytest.raises(ValueError):
            pde.write_safmr_csv("39061", bad)
        assert not bad.exists()
    assert net.calls == []                                                       # refused before any request
    assert pde.safmr_path_allowed(ROOT / "state" / "hud" / "safmr.csv") and not pde.safmr_path_allowed(ROOT / "state")
    assert pde.safmr_path_allowed(tmp_path / "state" / "hud" / "x.csv")          # the state folder a test points PUBLIC_DATA_STATE_DIR at
    if Path(tempfile.gettempdir()).resolve() in tmp_path.resolve().parents:       # and the system temp folder
        res = pde.write_safmr_csv("39061", tmp_path / "scratch" / "safmr.csv")
        assert res["rows"] == 2 and len(net.calls) == 1


# == FRED ===================================================================================================================================
def test_fred_velocity_math_skips_missing_values():
    obs = pde.parse_fred(FRED["MEDDAYONMAR"])
    assert "2026-08-01" not in obs and obs["2026-10-01"] == 66.0 and obs["2025-10-01"] == 50.0
    v = pde.velocity_from_series(obs, pde.parse_fred(FRED["PRIREDCOU"]), pde.parse_fred(FRED["ACTLISCOU"]))
    # DOM +32% a year on (66 vs 50): 0.22 x 0.10 = 0.022; price-cut share 30% vs 20%: +10 points, (10 - 5) x 0.002 = 0.010
    assert v == {"as_of": "2026-10-01", "median_dom": 66, "dom_yoy_pct": 0.32, "reduced_share": 0.3, "reduced_share_yoy_pts": 10.0,
                 "haircut_pct": 0.032}
    assert pde.velocity_haircut(1.5, 40) == 0.05 and pde.velocity_haircut(0.05, 4) == 0.0 and pde.velocity_haircut(None, None) == 0.0
    # an override takes effect (DOM slope 0.15: 0.22 x 0.15 = 0.033, plus 0.010) and the caps still bind (slope 0.20: 0.044 is capped at
    # 0.04, and 0.04 + 0.01 at the 0.05 total; the spec formula never gives 0.054)
    assert pde.velocity_haircut(0.32, 10, {"dom_slope": 0.15}) == 0.043
    assert pde.velocity_haircut(0.32, 10, {"dom_slope": 0.2}) == 0.05


def test_velocity_overrides_read_the_pilot_policy_key_names(monkeypatch):
    from engine import quant_pricing as qp
    monkeypatch.setattr(qp, "pilot_policy", lambda: {"velocity": {"dom_free_yoy": 0.2, "dom_slope": 0.1, "reduced_free_pts": 8,
                                                                  "total_cap": 0.03, "dom_cap": "not a number"}})
    params = REAL_VELOCITY_PARAMS()
    assert (params["dom_threshold"], params["reduced_threshold_pts"], params["max_haircut"]) == (0.2, 8.0, 0.03)
    assert params["dom_cap"] == pde.VELOCITY_DEFAULTS["dom_cap"]                  # an unreadable value keeps the default
    # DOM +32%: (0.32 - 0.20) x 0.10 = 0.012; price cuts +10 points: (10 - 8) x 0.002 = 0.004; 0.016 is under the 0.03 cap
    assert pde.velocity_haircut(0.32, 10, params) == 0.016
    monkeypatch.setattr(qp, "pilot_policy", lambda: {})
    assert REAL_VELOCITY_PARAMS() == pde.VELOCITY_DEFAULTS


def test_a_missing_latest_month_moves_as_of_back_and_leaves_the_year_change_unknown():
    dom = pde.parse_fred(fred_obs([".", "60", "58", "57", "56", "55", "54", "53", "52", "51", "50", "49", "48"]))
    v = pde.velocity_from_series(dom, {}, {})
    assert v["as_of"] == "2026-09-01" and v["dom_yoy_pct"] is None and v["reduced_share"] is None and v["haircut_pct"] == 0.0


def test_fred_velocity_end_to_end_three_series_cached_and_the_key_never_in_an_error(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "test-fred-key")
    net = use(monkeypatch, Net(("stlouisfed.org", fred_route)))
    v = pde.fred_velocity("39061")
    assert v["haircut_pct"] == 0.032 and len(net.calls) == 3
    assert {c["params"]["series_id"] for c in net.calls} == {"MEDDAYONMAR39061", "PRIREDCOU39061", "ACTLISCOU39061"}
    assert all(c["params"]["limit"] == "13" and c["params"]["sort_order"] == "desc" for c in net.calls)
    assert pde.fred_velocity("39061") == v and len(net.calls) == 3                 # 7-day cache
    assert pde.host_interval("api.stlouisfed.org") == 2.0


# == RentCast ===============================================================================================================================
AVM = {"price": 98000, "priceRangeLow": 90000, "priceRangeHigh": 106000,
       "comparables": [{"formattedAddress": "900 Sample Ave, Cincinnati, OH 45202", "price": 97000, "squareFootage": 1100, "bedrooms": 3,
                        "bathrooms": 1, "distance": 0.4, "daysOnMarket": 30, "status": "Inactive", "correlation": 0.97}]}


def _rentcast_calls(month: str) -> int:
    con = sqlite3.connect(os.environ["RESEARCH_USAGE_DB"])
    try:
        row = con.execute("SELECT calls FROM usage WHERE provider='rentcast' AND month=?", (month,)).fetchone()
        return int(row[0]) if row else 0
    finally:
        con.close()


def test_rentcast_refuses_anything_but_a_hot_reply():
    for stage in ("cold", "", "enrich", "HOT_REPLY"):
        with pytest.raises(ValueError):
            pde.enrich_hot_reply_avm(ADDRESS, stage=stage)


def test_the_shared_45_a_month_cap_is_claimed_before_the_call_and_the_46th_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("RENTCAST_API_KEY", "test-rentcast-key")
    when = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
    db = Path(os.environ["RESEARCH_USAGE_DB"])
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE usage (provider TEXT, month TEXT, calls INTEGER, PRIMARY KEY (provider, month))")
    con.execute("INSERT INTO usage VALUES ('rentcast', '2026-12', 44)")
    con.commit()
    con.close()
    net = use(monkeypatch, Net(("api.rentcast.io", FakeResp(200, AVM))))
    got = pde.enrich_hot_reply_avm(ADDRESS, stage="hot_reply", now=when)
    assert got["price"] == 98000 and got["low"] == 90000 and got["high"] == 106000 and got["source"] == "rentcast"
    assert got["comps"][0]["sqft"] == 1100 and _rentcast_calls("2026-12") == 45
    assert net.calls[0]["headers"]["X-Api-Key"] == "test-rentcast-key" and net.calls[0]["params"]["compCount"] == 8
    # the 46th call this month is refused before any request
    assert pde.enrich_hot_reply_avm("456 Sample Ave, Cincinnati, OH 45202", stage="hot_reply", now=when) is None
    assert pde.last_errors() == {pde.SRC_RENTCAST: "cap"} and len(net.calls) == 1 and _rentcast_calls("2026-12") == 45
    # the same address again is the 30-day cache: no claim, no request
    assert pde.enrich_hot_reply_avm(ADDRESS, stage="hot_reply", now=when)["price"] == 98000 and len(net.calls) == 1
    assert pde.claim_rentcast(datetime(2027, 1, 1, tzinfo=timezone.utc)) is True             # a new UTC month starts at zero


def test_rentcast_without_a_key_claims_nothing():
    assert pde.enrich_hot_reply_avm(ADDRESS, stage="hot_reply") is None and pde.last_errors() == {pde.SRC_RENTCAST: "no_key"}
    assert not Path(os.environ["RESEARCH_USAGE_DB"]).exists() or _rentcast_calls(datetime.now(timezone.utc).strftime("%Y-%m")) == 0


def test_enrich_never_calls_rentcast(monkeypatch):
    keys_on(monkeypatch)
    monkeypatch.setenv("RENTCAST_API_KEY", "test-rentcast-key")

    def forbidden(*a, **k):
        raise AssertionError("enrich() must never spend RentCast")
    monkeypatch.setattr(pde, "_rentcast_avm", forbidden)
    monkeypatch.setattr(pde, "enrich_hot_reply_avm", forbidden)
    monkeypatch.setattr(pde, "claim_rentcast", forbidden)
    net = use(monkeypatch, full_net())
    pd = pde.enrich({"street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202"})
    assert pd["parcel"] is not None and not net.urls("rentcast") and not net.urls("fema")


# == the cache ==============================================================================================================================
def test_cache_lifetimes_found_14_days_not_found_3_days_hud_30_fred_7(tmp_path):
    now = 1_900_000_000.0
    day = 86400
    pde.cache_put(pde.SRC_CENSUS, "fresh", {"a": 1}, at=now - 13 * day)
    pde.cache_put(pde.SRC_CENSUS, "stale", {"a": 1}, at=now - 15 * day)
    pde.cache_put(pde.SRC_CENSUS, "none-fresh", found=False, code="not_found", at=now - 2 * day)
    pde.cache_put(pde.SRC_CENSUS, "none-stale", found=False, code="not_found", at=now - 4 * day)
    pde.cache_put(pde.SRC_HUD, "39061", {"x": 1}, at=now - 20 * day)
    pde.cache_put(pde.SRC_FRED, "S", {"x": 1}, at=now - 8 * day)
    assert pde.cache_get(pde.SRC_CENSUS, "fresh", now_ts=now) == pde.CacheHit(True, {"a": 1}, None)
    assert pde.cache_get(pde.SRC_CENSUS, "stale", now_ts=now) is None
    assert pde.cache_get(pde.SRC_CENSUS, "none-fresh", now_ts=now) == pde.CacheHit(False, None, "not_found")
    assert pde.cache_get(pde.SRC_CENSUS, "none-stale", now_ts=now) is None
    assert pde.cache_get(pde.SRC_HUD, "39061", now_ts=now) is not None and pde.cache_get(pde.SRC_FRED, "S", now_ts=now) is None
    assert pde.cache_get(pde.SRC_CENSUS, "never-written", now_ts=now) is None
    assert (tmp_path / "state" / "public_data_cache.db").stat().st_mode & 0o777 == 0o600


# == enrich() end to end =====================================================================================================================
def test_enrich_a_bank_owned_cincinnati_house_end_to_end_then_from_the_cache(monkeypatch):
    keys_on(monkeypatch)
    net = use(monkeypatch, full_net(DELQ_TAXES=640.25))
    pd = pde.enrich({"street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202", "beds": 3})
    assert set(pd) == {"enriched_at", "geo", "parcel", "block_reason", "boosts", "distress", "flood", "fmr", "velocity", "errors"}
    assert pd["errors"] == {} and pd["geo"]["geoid"] == "390619999001001"
    assert pd["parcel"]["owner_kind"] == "bank" and pd["block_reason"] == "bank_reo_owner"
    assert pd["boosts"] == ["tax_delinquent", "code_violation_open"]
    assert pd["distress"][0]["source"] == pde.SRC_CINCY and pd["distress"][0]["open"] is True
    assert pd["flood"] == pde.UNKNOWN_FLOOD                                       # no evidence: unknown, never clear
    assert pd["fmr"]["level"] == "zip" and pd["fmr"]["rents"]["3"] == 2000 and pd["velocity"]["haircut_pct"] == 0.032
    # the Socrata join used the parcel's own CAGIS site address
    assert "'123 EXAMPLE ST'" in net.data_calls("data.cincinnati-oh.gov")[0]["params"]["$where"]
    assert all(c["headers"]["User-Agent"] == pde.GENERIC_UA for c in net.calls) and not net.urls("fema")
    before = len(net.data_calls())
    again = pde.enrich({"street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202"})
    assert again["parcel"] == pd["parcel"] and again["distress"] == pd["distress"] and len(net.data_calls()) == before


def tier2_net(geo) -> Net:
    """Census answers `geo`; HUD and FRED answer; every parcel and code-case host would answer too, so a request to one of them (its
    robots.txt included) is visible in the calls."""
    return Net(("/robots.txt", robots()), ("geocoding", geo), ("huduser.gov", FakeResp(200, HUD)), ("stlouisfed.org", fred_route),
               ("cagisonline", arcgis(cagis())), ("franklincountyohio", arcgis(franklin())), ("gis.indy.gov", arcgis(indy())),
               ("data.cincinnati-oh.gov", cincy_route([])), ("maps2.columbus.gov", arcgis()))


@pytest.mark.parametrize("geoid,city,state,zip_code", [("390359999001001", "Cleveland", "OH", "44102"),
                                                       ("391539999001001", "Akron", "OH", "44301"),
                                                       ("391139999001001", "Dayton", "OH", "45402"),
                                                       ("550799999001001", "Milwaukee", "WI", "53206"),
                                                       ("261639999001001", "Detroit", "MI", "48204")])
def test_a_tier2_house_gets_geo_hud_and_fred_and_never_a_parcel_request(monkeypatch, geoid, city, state, zip_code):
    keys_on(monkeypatch)
    net = use(monkeypatch, tier2_net(FakeResp(200, census(geoid=geoid))))
    pd = pde.enrich({"street": "321 Example Ln", "city": city, "state": state, "zip": zip_code, "listing_text": "Sold as-is."})
    fips = geoid[:5]
    assert pd["geo"]["county_fips"] == fips and pd["parcel"] is None and pd["distress"] == [] and pd["boosts"] == []
    # owner, distress and boosts stay unsupported there, and say so; nothing failed
    assert pd["errors"] == {"parcel": UNSUPPORTED, "distress": UNSUPPORTED} and pde.failures(pd["errors"]) == {}
    assert pd["fmr"] == {"year": "2027", "level": "msa", "area": "Example, OH HUD Metro FMR Area",
                         "rents": {"0": 1000, "1": 1100, "2": 1400, "3": 1800, "4": 2100}}
    assert pd["velocity"]["haircut_pct"] == 0.032 and pd["flood"] == pde.UNKNOWN_FLOOD and pd["block_reason"] is None
    assert net.urls("huduser.gov") == [f"https://www.huduser.gov/hudapi/public/fmr/data/{fips}99999"]
    assert {c["params"]["series_id"] for c in net.data_calls("stlouisfed.org")} == {f"MEDDAYONMAR{fips}", f"PRIREDCOU{fips}", f"ACTLISCOU{fips}"}
    assert not [u for host in PARCEL_HOSTS for u in net.urls(host)]          # no parcel layer, no code cases, not even their robots.txt


def test_a_tier2_house_the_geocoder_cannot_place_takes_its_county_from_the_record(monkeypatch):
    """The hook passes the county county_for found; when the Census has no match, HUD and FRED still come from it (and still no parcel)."""
    keys_on(monkeypatch)
    net = use(monkeypatch, tier2_net(FakeResp(200, {"result": {"addressMatches": []}})))
    pd = pde.enrich({"street": "12 Example Blvd", "city": "Detroit", "state": "MI", "zip": "48204", "county_fips": "26163"})
    assert pd["geo"] is None and pd["errors"] == {pde.SRC_CENSUS: "not_found", "parcel": UNSUPPORTED, "distress": UNSUPPORTED}
    assert pde.failures(pd["errors"]) == {pde.SRC_CENSUS: "not_found"}
    assert pd["fmr"]["level"] == "msa" and pd["velocity"]["haircut_pct"] == 0.032
    assert net.urls("huduser.gov") == ["https://www.huduser.gov/hudapi/public/fmr/data/2616399999"]
    assert not [u for host in PARCEL_HOSTS for u in net.urls(host)]


def test_a_tier2_listing_that_reads_bank_owned_is_still_blocked(monkeypatch):
    """No parcel record there, so the owner can't be read, but the listing-text rule (REO, short sale ...) still decides."""
    keys_on(monkeypatch)
    use(monkeypatch, tier2_net(FakeResp(200, census(geoid="391139999001001"))))
    seen = {}

    def policy(**kw):
        seen.update(kw)
        return "REO: the listing says bank owned" if "bank owned" in (kw.get("listing_text") or "").lower() else None
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: policy)
    pd = pde.enrich({"street": "321 Example Ln", "city": "Dayton", "state": "OH", "zip": "45402", "listing_text": "Bank owned, sold as-is."})
    assert pd["block_reason"] == "REO: the listing says bank owned" and pde.hard_block(pd["block_reason"])
    assert seen["owner_kind"] is None and seen["owner_name"] is None and seen["parcel_id"] is None


def test_without_a_county_there_is_no_hud_fred_or_coverage_code(monkeypatch):
    use(monkeypatch, tier2_net(FakeResp(200, {"result": {"addressMatches": []}})))
    pd = pde.enrich({"street": "321 Example Ln", "city": "Dayton", "state": "OH", "zip": "45402"})
    assert pd["errors"] == {pde.SRC_CENSUS: "not_found", "county": "unknown"} and pd["fmr"] is None and pd["velocity"] is None


def test_a_geocoder_match_in_another_state_is_discarded(monkeypatch):
    use(monkeypatch, Net(("/robots.txt", robots()), ("geocoding", FakeResp(200, census(geoid="181639999001001")))))
    pd = pde.enrich({"street": STREET, "city": "Cincinnati", "state": "OH", "zip": "45202"})
    assert pd["geo"] is None and pd["errors"][pde.SRC_CENSUS] == "state_mismatch"


# == the runner hook =========================================================================================================================
@pytest.fixture()
def drops(tmp_path, monkeypatch):
    """The live sender module, pointed at a scratch drops folder (its queue lock, queue file and state file)."""
    folder = tmp_path / "drops"
    folder.mkdir()
    monkeypatch.setenv("NATIONAL_AUTOPILOT_DROPS", str(folder))
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(folder / "state"))
    na = pde._na()
    monkeypatch.setattr(na, "DROPS", folder)
    monkeypatch.setattr(na, "QUEUE_PATH", folder / "national_send_queue.json")
    monkeypatch.setattr(na, "STATE_PATH", folder / "national_send_state.json")
    return na


def _item(iid: str, street: str, city: str, state: str, zip_code: str, **over) -> dict:
    it = {"id": iid, "tier": "S", "state": state, "city": city, "zip": zip_code, "street": street, "address": f"{street}, {city}, {state} {zip_code}",
          "to": f"agent-{iid.lower()}@example-realty.com", "agent_name": "Test Agent", "subject": street, "status": "queued",
          "body": "Hi Test,\n\nIs it still available?\n\nThanks,\nTest Buyer\n\nTest Buyer, 1 Example Way, Testville, OH 45999\nIf you'd rather not hear from me, reply \"no more\".",
          "ask": 99000, "boost": 30, "source": "listing_sniper", "audit": {"raw": {"description": {"text": "Sold as-is."}}}}
    it.update(over)
    return it


def _queue_doc() -> dict:
    fresh = {"enriched_at": "2026-12-01T12:00:00Z", "errors": {}, "block_reason": None}
    return {"generated_at": "2026-11-21T04:11:45Z", "source": "test", "skip": ["999 Nowhere Rd"], "use_alternates": [],
            "hold": ["T-OH-9", "Example Ct"], "holds_log": [{"at": "2026-11-21T00:00:00Z", "held": ["T-OH-9"], "why": "test hold"}],
            "merged": {"at": "x"}, "merges": [{"at": "x", "added": 1, "by": "test"}],
            "items": [_item("T-OH-1", "123 Example St", "Cincinnati", "OH", "45202"),
                      _item("T-OH-2", "456 Sample Ave", "Columbus", "OH", "43215"),
                      _item("T-IN-3", "789 Test Rd", "Indianapolis", "IN", "46201", public_data=fresh),
                      _item("T-MI-4", "12 Example Blvd", "Detroit", "MI", "48201"),
                      _item("T-OH-5", "321 Example Ln", "Dayton", "OH", "45402"),
                      _item("T-OH-6", "654 Sample Dr", "Cincinnati", "OH", "45202", status="sent"),
                      _item("T-OH-9", "987 Example Ct", "Cincinnati", "OH", "45202")]}


def test_the_hook_writes_only_public_data_and_holds_a_blocked_item(monkeypatch, drops, capsys):
    na = drops
    doc = _queue_doc()
    na.atomic_write_json(na.QUEUE_PATH, doc)
    seen = []

    def fake_enrich(record, *, budget_seconds=60.0):
        seen.append((record["street"], record["county_fips"], record["listing_text"]))
        blocked = record["street"] == "123 Example St"
        return {"enriched_at": "2026-12-02T20:00:00Z", "geo": None, "parcel": None, "block_reason": "bank_reo_owner" if blocked else None,
                "boosts": [], "distress": [], "flood": dict(pde.UNKNOWN_FLOOD), "fmr": None, "velocity": None, "errors": {}}
    monkeypatch.setattr(pde, "enrich", fake_enrich)
    pde.run_enrich_hook(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    # enriched: the two queued Ohio deals in Hamilton / Franklin and the held one, then the Detroit and Dayton deals (Tier 2: HUD and FRED);
    # never the fresh or the sent item
    assert sorted(s for s, _, _ in seen) == ["12 Example Blvd", "123 Example St", "321 Example Ln", "456 Sample Ave", "987 Example Ct"]
    assert {(s, f) for s, f, _ in seen} == {("123 Example St", "39061"), ("456 Sample Ave", "39049"), ("987 Example Ct", "39061"),
                                            ("12 Example Blvd", "26163"), ("321 Example Ln", "39113")}
    assert [f in pde.COUNTIES for _, f, _ in seen] == [True, True, True, False, False]       # the parcel counties first
    assert seen[0][2] == "Sold as-is."
    by_id = {i["id"]: i for i in after["items"]}
    before = {i["id"]: i for i in doc["items"]}
    for iid, item in by_id.items():
        changed = {k for k in set(item) | set(before[iid]) if item.get(k) != before[iid].get(k)}
        assert changed <= {"public_data"}, (iid, changed)
    assert {iid for iid, i in by_id.items() if i.get("public_data") != before[iid].get("public_data")} == \
           {"T-OH-1", "T-OH-2", "T-OH-9", "T-MI-4", "T-OH-5"}
    # the blocked deal is held by its id; existing holds, the skip list and every other key are untouched
    assert after["hold"] == ["T-OH-9", "Example Ct", "T-OH-1"] and after["skip"] == doc["skip"]
    assert after["holds_log"][0] == doc["holds_log"][0] and after["holds_log"][1]["held"] == ["T-OH-1"]
    assert "bank_reo_owner" in after["holds_log"][1]["why"] and after["holds_log"][1]["by"] == "public_data_enricher"
    assert {k: after[k] for k in ("generated_at", "source", "use_alternates", "merged", "merges")} == \
           {k: doc[k] for k in ("generated_at", "source", "use_alternates", "merged", "merges")}
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 1 and out[0].startswith("enrich: ") and "newly_held=1" in out[0] and "written=5" in out[0] and "tier2=2" in out[0]
    assert "Example" not in out[0] and "@" not in out[0]                          # counts only
    # the sender still loads the file, and the blocked deal is held
    loaded = {i["id"]: i for i in na.load_queue(na.QUEUE_PATH, na.DROPS / "missing.md")}
    assert loaded["T-OH-1"]["held"] is True and loaded["T-OH-2"]["held"] is False


def test_a_second_hook_run_while_the_first_holds_the_lock_does_nothing(monkeypatch, drops, capsys, tmp_path):
    na = drops
    na.atomic_write_json(na.QUEUE_PATH, _queue_doc())
    stamp = na.QUEUE_PATH.read_bytes()
    monkeypatch.setattr(pde, "enrich", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")))
    lock_path = tmp_path / "state" / ".enrich_hook.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pde.run_enrich_hook(NOW)
    assert "skipped" in capsys.readouterr().out and na.QUEUE_PATH.read_bytes() == stamp


def test_an_unreadable_blocked_parcel_list_skips_the_run_instead_of_holding_every_deal(monkeypatch, drops, capsys, tmp_path):
    na = drops
    na.atomic_write_json(na.QUEUE_PATH, _queue_doc())
    stamp = na.QUEUE_PATH.read_bytes()
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "blocked_parcels.json").write_text('{"parcels": ["0012-0034-0056"', encoding="utf-8")       # cut off mid-edit
    monkeypatch.setattr(pde, "enrich", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")))
    pde.run_enrich_hook(NOW)
    assert "skipped=blocked_parcels_unreadable" in capsys.readouterr().out and na.QUEUE_PATH.read_bytes() == stamp
    (tmp_path / "state" / "blocked_parcels.json").write_text('{"parcels": []}', encoding="utf-8")
    assert pde.blocked_parcels_problem() is None


def test_a_list_that_breaks_mid_run_adds_no_hold_and_the_house_is_read_again(monkeypatch, drops, capsys, tmp_path):
    """The list is checked before the run, but it can break while the hook runs; offer_math then blocks EVERY parcel ("the blocked-parcel
    list is unreadable"). That answer never becomes a hold (the hook never lifts one): public_data is still written, marked so the next run
    reads the house again. A real owner block in the same batch is still held."""
    na = drops
    na.atomic_write_json(na.QUEUE_PATH, _queue_doc())
    listfile = tmp_path / "state" / "blocked_parcels.json"
    artifact = "the blocked-parcel list is unreadable (JSONDecodeError): no parcel is pursued until it is fixed"
    seen: list[str] = []

    def breaking_enrich(record, *, budget_seconds=60.0):
        listfile.parent.mkdir(parents=True, exist_ok=True)
        listfile.write_text('{"parcels": ["0012-0034', encoding="utf-8")                       # saved half-way while the hook runs
        seen.append(record["street"])
        reason = "bank_reo_owner" if record["street"] == "456 Sample Ave" else artifact
        return {"enriched_at": "2026-12-02T20:00:00Z", "geo": None, "parcel": None, "block_reason": reason, "boosts": [], "distress": [],
                "flood": dict(pde.UNKNOWN_FLOOD), "fmr": None, "velocity": None, "errors": {}}
    monkeypatch.setattr(pde, "enrich", breaking_enrich)
    pde.run_enrich_hook(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    by_id = {i["id"]: i for i in after["items"]}
    assert after["hold"] == ["T-OH-9", "Example Ct", "T-OH-2"] and after["holds_log"][-1]["held"] == ["T-OH-2"]
    assert by_id["T-OH-1"]["public_data"]["errors"] == {pde.LIST_RECHECK: "unreadable"} and by_id["T-OH-1"]["public_data"]["block_reason"] == artifact
    assert pde.needs_enrichment(by_id["T-OH-1"]["public_data"], NOW) and not pde.needs_enrichment(by_id["T-OH-2"]["public_data"], NOW)
    assert "newly_held=1" in capsys.readouterr().out
    assert not pde.hard_block(artifact) and pde.hard_block("bank_reo_owner") and pde.hard_block("blocked_parcel")
    assert pde._list_suspect("the parcel is on the operator's blocked-parcel list", True) and not pde._list_suspect("bank_reo_owner", True)
    listfile.write_text('{"parcels": []}', encoding="utf-8")                                   # fixed: the next run reads the house again
    seen.clear()
    monkeypatch.setattr(pde, "enrich", lambda record, *, budget_seconds=60.0: seen.append(record["street"]) or {
        "enriched_at": "2026-12-02T21:00:00Z", "geo": None, "parcel": None, "block_reason": None, "boosts": [], "distress": [],
        "flood": dict(pde.UNKNOWN_FLOOD), "fmr": None, "velocity": None, "errors": {}})
    pde.run_enrich_hook(NOW)
    again = {i["id"]: i for i in na.read_json(na.QUEUE_PATH, {})["items"]}
    assert "123 Example St" in seen and "456 Sample Ave" not in seen and again["T-OH-1"]["public_data"]["errors"] == {}
    assert "T-OH-1" not in na.read_json(na.QUEUE_PATH, {})["hold"]


def test_the_hook_runs_the_real_enrich_and_still_never_spends_rentcast(monkeypatch, drops):
    na = drops
    doc = _queue_doc()
    doc["items"] = [doc["items"][0]]
    na.atomic_write_json(na.QUEUE_PATH, doc)
    keys_on(monkeypatch)
    monkeypatch.setenv("RENTCAST_API_KEY", "test-rentcast-key")
    monkeypatch.setattr(pde, "_rentcast_avm", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no RentCast from the hook")))
    net = use(monkeypatch, full_net())
    pde.run_enrich_hook(NOW)
    item = na.read_json(na.QUEUE_PATH, {})["items"][0]
    assert item["public_data"]["parcel"]["owner_kind"] == "bank" and item["public_data"]["block_reason"] == "bank_reo_owner"
    assert "T-OH-1" in na.read_json(na.QUEUE_PATH, {})["hold"] and not net.urls("rentcast")


def test_hook_candidates_order_and_staleness():
    now = datetime(2026, 12, 2, 20, 0, tzinfo=ET)
    old = {"enriched_at": "2026-11-01T00:00:00Z", "errors": {}}
    flaky = {"enriched_at": "2026-11-30T00:00:00Z", "errors": {"census_geocoder": "timeout"}}
    fresh = {"enriched_at": "2026-12-02T00:00:00Z", "errors": {"census_geocoder": "timeout"}}
    items = [_item("A", "1 Example St", "Cincinnati", "OH", "45202", public_data=old),
             _item("B", "2 Example St", "Cincinnati", "OH", "45202"),
             _item("C", "3 Example St", "Columbus", "OH", "43215", public_data=flaky),
             _item("D", "4 Example St", "Indianapolis", "IN", "46201", public_data=fresh),
             _item("E", "5 Example St", "Speedway", "IN", "46224"),
             _item("F", "6 Example St", "Cincinnati", "OH", "45202")]
    order = [it["id"] for it, _ in pde.hook_candidates(items, ["F"], now, written=({"agent-b@example-realty.com"}, set()))]
    # never enriched first (unsent, then held, then sent), then the one older than 14 days; C (3 days) and D (25 hours) are younger than
    # 14 days, so they wait, errors or not
    assert order == ["E", "F", "B", "A"]
    assert pde.needs_enrichment(None, now) and pde.needs_enrichment({"enriched_at": "garbled"}, now)
    assert pde.needs_enrichment({"enriched_at": "2026-11-18T00:00:00Z", "errors": {}}, now)                          # 15 days old
    assert not pde.needs_enrichment({"enriched_at": "2026-11-20T00:00:00Z", "errors": {"census_geocoder": "timeout"}}, now)   # 13 days
    assert pde.county_for({"state": "OH", "city": "Hamilton", "zip": "45011"}) is None              # the city of Hamilton is Butler County
    assert pde.county_for({"state": "IN", "county": "Marion County", "zip": ""}) == "18097"
    assert pde.county_for({"state": "OH", "county_fips": "39049", "zip": "43002"}) == "39049"


# -- Tier 2: HUD rents and FRED velocity for the policy's other market counties ------------------------------------------------------------
TIER1_CASES = [({"state": "OH", "zip": "45202", "city": "Cincinnati"}, "39061"), ({"state": "OH", "zip": "43215", "city": "Columbus"}, "39049"),
               ({"state": "IN", "zip": "46201", "city": "Indianapolis"}, "18097"), ({"state": "IN", "zip": "46224", "city": "Speedway"}, "18097"),
               ({"state": "OH", "county": "Hamilton County", "zip": ""}, "39061"), ({"state": "OH", "county_fips": "39049", "zip": "43002"}, "39049"),
               ({"state": "OH", "city": "Montgomery", "zip": "45249"}, "39061"),     # the city of Montgomery is in Hamilton County
               ({"state": "OH", "county_fips": "39113", "city": "Norwood"}, "39061"),  # Tier 1 reads its city list first, as it always did
               ({"state": "OH", "city": "Hamilton", "zip": "45011"}, None)]            # the city of Hamilton is Butler County: no market


def test_tier1_items_map_exactly_as_before_with_or_without_the_policy(monkeypatch):
    assert [pde.county_for(item) for item, _ in TIER1_CASES] == [fips for _, fips in TIER1_CASES]
    monkeypatch.setattr(pde, "_policy_markets", lambda: {})                          # no active policy: the three parcel counties only
    assert [pde.county_for(item) for item, _ in TIER1_CASES] == [fips for _, fips in TIER1_CASES]
    assert pde.county_for({"state": "OH", "zip": "45402", "city": "Dayton"}) is None
    assert pde.hook_candidates([_item("T-OH-5", "321 Example Ln", "Dayton", "OH", "45402")], [], NOW) == []


@pytest.mark.parametrize("item,fips", [
    ({"state": "OH", "zip": "44102", "city": "Cleveland"}, "39035"),                       # the market's ZIP
    ({"state": "OH", "county": "Summit County", "zip": "44999"}, "39153"),                 # the county name
    ({"state": "OH", "county_fips": "39113"}, "39113"),                                    # the county FIPS
    ({"state": "WI", "city": "Milwaukee", "zip": "53204"}, "55079"),                       # a city that names its market, its ZIP not listed
    ({"state": "MI", "county": "Wayne Co., MI"}, "26163"),
    ({"state": "MI", "city": "Detroit", "zip": "48201"}, "26163"),
    ({"state": "OH", "zip": "44105", "city": "Cleveland"}, "39035")])
def test_county_for_places_the_five_tier2_counties_by_fips_county_zip_or_city(item, fips):
    assert pde.county_for(item) == fips and pde.market_county_for(item) == fips
    assert fips not in pde.COUNTIES                                                        # HUD and FRED only: no parcel layer there


@pytest.mark.parametrize("item,why", [
    ({"state": "MI", "city": "Pontiac", "zip": "48342"}, "Michigan, but not Wayne County: a state alone picks nothing"),
    ({"state": "MI", "county": "Oakland", "city": "Detroit"}, "a stated county decides; a city never overrules it"),
    ({"state": "MI", "county_fips": "26125", "zip": "48204"}, "a stated FIPS decides; a ZIP never overrules it"),
    ({"state": "IN", "county": "Wayne"}, "Wayne County, Indiana is not Wayne County, Michigan"),
    ({"state": "OH", "county_fips": "26163"}, "a market's FIPS stated with another state"),
    ({"city": "Detroit", "zip": "48204"}, "no state"),
    ({"state": "OH", "zip": "44120", "city": "Cleveland"}, "a ZIP the market leaves out"),
    ({"state": "OH", "county": "Cuyahoga", "zip": "44112"}, "a ZIP the market leaves out, whatever county the item names"),
    ({"state": "OH", "zip": "44105", "city": "Garfield Heights"}, "a point-of-sale suburb inside a market ZIP"),
    ({"state": "OH", "county_fips": "39035", "city": "Shaker Heights"}, "a point-of-sale suburb with the market's own FIPS")])
def test_county_for_never_guesses_a_tier2_county(item, why):
    assert pde.county_for(item) is None, why


def test_a_policy_that_cannot_be_read_means_tier1_only_never_a_crash(monkeypatch):
    from engine import quant_pricing as qp
    monkeypatch.setattr(qp, "pilot_policy", lambda: (_ for _ in ()).throw(RuntimeError("broken policy")))
    assert REAL_POLICY_MARKETS() == {}
    monkeypatch.setattr(qp, "pilot_policy", lambda: {"markets": ["not", "a", "mapping"]})
    assert REAL_POLICY_MARKETS() == {}
    assert pde.market_county_for({"state": "OH", "county": "Summit"}, {"bad": "entry", "akron": {"state": "OH", "county": "Summit"}}) is None


def test_the_shipped_policy_places_the_five_tier2_counties():
    markets = REAL_POLICY_MARKETS()
    if not markets:
        from engine import quant_pricing as qp
        pytest.skip("no active pilot policy right now: " + "; ".join(qp.pilot_policy_problems()[:2]))
    for state, county, fips in (("OH", "Cuyahoga", "39035"), ("OH", "Summit", "39153"), ("OH", "Montgomery", "39113"),
                                ("WI", "Milwaukee", "55079"), ("MI", "Wayne", "26163")):
        assert pde.market_county_for({"state": state, "county": county}, markets) == fips
        zips = next(m["zips"] for m in markets.values() if m.get("fips") == fips)
        assert all(pde.market_county_for({"state": state, "zip": z}, markets) == fips for z in zips)
    assert not set(pde.COUNTIES) & {"39035", "39153", "39113", "55079", "26163"}
    assert pde.market_county_for({"state": "OH", "zip": "44120", "city": "Shaker Heights"}, markets) is None


def test_hook_candidates_put_the_parcel_counties_first_inside_each_freshness_group():
    old = {"enriched_at": "2026-11-01T00:00:00Z", "errors": {}}
    older = {"enriched_at": "2026-10-01T00:00:00Z", "errors": {"parcel": UNSUPPORTED, "distress": UNSUPPORTED}}
    items = [_item("T2-NEW", "1 Example St", "Dayton", "OH", "45402"),
             _item("T1-OLD", "2 Example St", "Cincinnati", "OH", "45202", public_data=old),
             _item("T2-OLDER", "3 Example St", "Detroit", "MI", "48204", public_data=older),
             _item("T1-NEW", "4 Example St", "Columbus", "OH", "43215"),
             _item("NO-MARKET", "5 Example St", "Pontiac", "MI", "48342")]
    picks = pde.hook_candidates(items, [], NOW)
    assert [(it["id"], fips) for it, fips in picks] == [("T1-NEW", "39049"), ("T2-NEW", "39113"), ("T1-OLD", "39061"), ("T2-OLDER", "26163")]


def test_the_hook_gives_tier2_deals_hud_and_fred_holds_a_bank_owned_one_and_never_asks_a_parcel_layer(monkeypatch, drops, capsys):
    na = drops
    reo = {"raw": {"description": {"text": "Bank owned. Sold as-is."}}}
    doc = {"items": [_item("T-OH-5", "321 Sample Ln", "Dayton", "OH", "45402"),
                     _item("T-WI-6", "654 Test Dr", "Milwaukee", "WI", "53206"),
                     _item("T-MI-7", "12 Sample Blvd", "Detroit", "MI", "48204", audit=reo),
                     _item("T-OH-8", "55 Test Ave", "Shaker Heights", "OH", "44120"),           # a point-of-sale suburb: no market
                     _item("T-MI-9", "77 Sample Way", "Pontiac", "MI", "48342")],               # Michigan outside Wayne County: no market
           "hold": [], "skip": []}
    na.atomic_write_json(na.QUEUE_PATH, doc)
    keys_on(monkeypatch)
    monkeypatch.setattr(pde, "_pilot_block_fn",
                        lambda: lambda **kw: "REO: the listing says bank owned" if "bank owned" in (kw.get("listing_text") or "").lower() else None)
    geoids = {"DAYTON": "391139999001001", "MILWAUKEE": "550799999001001", "DETROIT": "261639999001001"}

    def geo(method, url, kw):
        address = str((kw.get("params") or {}).get("address", "")).upper()
        return FakeResp(200, census(geoid=next(g for city, g in geoids.items() if city in address)))
    net = use(monkeypatch, tier2_net(geo))
    pde.run_enrich_hook(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    by_id = {i["id"]: i for i in after["items"]}
    for iid, fips in (("T-OH-5", "39113"), ("T-WI-6", "55079"), ("T-MI-7", "26163")):
        pd = by_id[iid]["public_data"]
        assert pd["geo"]["county_fips"] == fips and pd["parcel"] is None and pd["distress"] == [] and pd["boosts"] == []
        assert pd["errors"] == {"parcel": UNSUPPORTED, "distress": UNSUPPORTED}
        assert pd["fmr"]["level"] == "msa" and pd["fmr"]["rents"]["3"] == 1800 and pd["velocity"]["haircut_pct"] == 0.032
    assert "public_data" not in by_id["T-OH-8"] and "public_data" not in by_id["T-MI-9"]
    assert after["hold"] == ["T-MI-7"] and after["holds_log"][-1]["held"] == ["T-MI-7"]          # the listing-text rule still holds
    assert not [u for host in PARCEL_HOSTS for u in net.urls(host)]
    assert sorted(u.rsplit("/", 1)[1] for u in net.urls("huduser.gov")) == ["2616399999", "3911399999", "5507999999"]
    line = capsys.readouterr().out.strip()
    for part in ("eligible=3", "picked=3", "tier2=3", "with_errors=0", "newly_held=1", "written=3"):
        assert part in line, (part, line)


# -- the operator's allow_reo_double_close (engine/presend_gate.deal_gate's per-item REO decision) ------------------------------------------
def real_screen(monkeypatch, tmp_path):
    """The real offer_math.pilot_block_reason (its built-in rules plus config/pilot_policy.yaml blocks), the never-pursue list in tmp_path."""
    fn = REAL_PILOT_BLOCK_FN()
    if fn is None:
        pytest.skip("engine.offer_math.pilot_block_reason is not available")
    monkeypatch.setenv("PILOT_BLOCKED_PARCELS", str(tmp_path / "state" / "no_blocked_parcels.json"))     # never the real state/ list
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: fn)
    return fn


@pytest.mark.parametrize("text,kinds", [
    ("Bank owned. Sold as-is.", {"reo"}),
    ("Short sale, subject to lender approval.", {"short_sale"}),
    ("Not a short sale. REO property, cash only.", {"reo"}),
    ("Example County Land Bank owned home, rehab agreement required.", {"reo", "land_bank_covenant"}),   # the screen names only REO
    ("Bank-owned, sold through an online auction.", {"reo", "auction"}),
    ("Sold by the court-appointed receiver.", {"receivership"}),
    ("Sold as-is. Special Listing Conditions: Standard.", set()),
    (None, set())])
def test_listing_block_kinds_finds_every_category_the_screen_would(monkeypatch, tmp_path, text, kinds):
    real_screen(monkeypatch, tmp_path)
    assert pde.listing_block_kinds(text) == kinds


def test_the_reo_override_waives_only_listing_reo_or_short_sale_wording(monkeypatch, tmp_path):
    fn = real_screen(monkeypatch, tmp_path)
    person = {"parcel_id": "001200340056", "owner_kind": "individual"}
    assert pde.reo_override_waives(None, "Bank owned. Sold as-is.") and pde.reo_override_waives(person, "Short sale. Sold as-is.")
    assert pde.reo_override_waives({"parcel_id": "9", "owner_kind": "entity", "owner_entity": "TEST HOLDINGS LLC"}, "REO, cash only.")
    for text in ("Example County Land Bank owned home.", "Bank-owned, sold through an online auction.", "Receivership sale, REO.",
                 "Sold as-is.", "", None):
        assert not pde.reo_override_waives(None, text), text
    # an owner, a flag or the never-pursue list is never the override's to waive (the pre-send gate's decision is about listing evidence)
    assert not pde.reo_override_waives({"parcel_id": "1", "owner_kind": "bank", "owner_entity": "EXAMPLE BANK NATIONAL ASSOCIATION"},
                                       "Bank owned.")
    assert not pde.reo_override_waives({"parcel_id": "2", "owner_kind": "entity", "owner_entity": "EXAMPLE LAND BANK CORPORATION"},
                                       "Bank owned.")
    listfile = tmp_path / "state" / "no_blocked_parcels.json"
    listfile.parent.mkdir(parents=True, exist_ok=True)
    listfile.write_text('{"parcels": ["0012-0034-0056"]}', encoding="utf-8")
    assert not pde.reo_override_waives(person, "Bank owned.") and pde.reo_override_waives(None, "Bank owned.")
    listfile.write_text('{"parcels": ["0012-0034', encoding="utf-8")                  # unreadable: every parcel is blocked, nothing waived
    assert not pde.reo_override_waives(person, "Bank owned.")
    listfile.write_text('{"parcels": []}', encoding="utf-8")
    assert pde.reo_override_waives(person, "Bank owned.")
    # a screen that is not offer_math's own (its rules can't be re-read), or none at all: no waiver
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: (lambda **kw: "REO: the listing says bank owned"))
    assert not pde.reo_override_waives(None, "Bank owned.")
    # ... even one that blocks on the listing text alone (nothing else blocks, and offer_math's own rules read the text as REO): what
    # blocked is that other screen's call, never offer_math's categories
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: (lambda **kw: "another screen's listing block" if kw.get("listing_text") else None))
    assert pde.listing_block_kinds("Bank owned.") == {"reo"} and not pde.reo_override_waives(None, "Bank owned.")
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: None)
    assert not pde.reo_override_waives(None, "Bank owned.")
    # rules that can't be read (a changed offer_math): no waiver, never an exception
    from engine import offer_math
    monkeypatch.setattr(pde, "_pilot_block_fn", lambda: fn)
    monkeypatch.setattr(offer_math, "_block_rules", lambda policy: (_ for _ in ()).throw(RuntimeError("changed")))
    assert pde.listing_block_kinds("Bank owned.") is None and not pde.reo_override_waives(None, "Bank owned.")


def test_enrich_marks_the_waiver_only_when_the_record_carries_the_boolean_decision(monkeypatch, tmp_path):
    real_screen(monkeypatch, tmp_path)
    keys_on(monkeypatch)
    use(monkeypatch, tier2_net(FakeResp(200, census(geoid="261639999001001"))))
    base = {"street": "11 Example Ave", "city": "Detroit", "state": "MI", "zip": "48204", "listing_text": "Bank owned. Sold as-is."}
    plain = pde.enrich(base)
    assert pde.hard_block(plain["block_reason"]) and "block_waived" not in plain           # free_lead_sourcing / imports: never waived
    for flag in ("true", 1, "yes", None, False):
        assert "block_waived" not in pde.enrich({**base, "allow_reo_double_close": flag}), flag        # the boolean true only
    marked = pde.enrich({**base, "allow_reo_double_close": True})
    assert marked["block_reason"] == plain["block_reason"] and marked["block_waived"] == "allow_reo_double_close"
    land_bank = pde.enrich({**base, "allow_reo_double_close": True, "listing_text": "Example County Land Bank owned home."})
    assert pde.hard_block(land_bank["block_reason"]) and "block_waived" not in land_bank


def test_the_hook_never_undoes_an_operators_reo_double_close_release(monkeypatch, drops, capsys, tmp_path):
    """The reviewer's case: the operator released a Detroit REO and set allow_reo_double_close: true (the pre-send gate lets that REO
    through). The hook still records what the screen found but adds no hold; every other block, and the same wording without the
    boolean decision, still holds."""
    na = drops
    real_screen(monkeypatch, tmp_path)

    def listed(text: str) -> dict:
        return {"raw": {"description": {"text": text}}}
    reo, short = listed("Bank owned. Sold as-is."), listed("Short sale, subject to lender approval.")
    items = [_item("T-MI-1", "11 Example Ave", "Detroit", "MI", "48204", audit=reo, allow_reo_double_close=True),
             _item("T-MI-2", "12 Example Ave", "Detroit", "MI", "48204", audit=short, allow_reo_double_close=True),
             _item("T-MI-3", "13 Example Ave", "Detroit", "MI", "48204", audit=reo),
             _item("T-MI-4", "14 Example Ave", "Detroit", "MI", "48204", audit=reo, allow_reo_double_close="true"),
             _item("T-MI-5", "15 Example Ave", "Detroit", "MI", "48204", audit=listed("Example County Land Bank owned home."),
                   allow_reo_double_close=True),
             _item("T-MI-6", "16 Example Ave", "Detroit", "MI", "48204", audit=listed("Bank-owned, sold through an online auction."),
                   allow_reo_double_close=True),
             _item("T-MI-7", "17 Example Ave", "Detroit", "MI", "48204", audit=listed("Sold as-is."), allow_reo_double_close=True)]
    doc = {"items": items, "hold": [], "skip": []}
    na.atomic_write_json(na.QUEUE_PATH, doc)
    keys_on(monkeypatch)
    use(monkeypatch, tier2_net(FakeResp(200, census(geoid="261639999001001"))))
    pde.run_enrich_hook(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    by_id = {i["id"]: i for i in after["items"]}
    assert after["hold"] == ["T-MI-3", "T-MI-4", "T-MI-5", "T-MI-6"]
    assert sorted(h for entry in after["holds_log"] for h in entry["held"]) == ["T-MI-3", "T-MI-4", "T-MI-5", "T-MI-6"]
    for iid in ("T-MI-1", "T-MI-2"):
        pd = by_id[iid]["public_data"]
        assert pde.hard_block(pd["block_reason"]) and pd["block_waived"] == "allow_reo_double_close"    # recorded, never hidden
    assert all("block_waived" not in by_id[i]["public_data"] for i in ("T-MI-3", "T-MI-4", "T-MI-5", "T-MI-6", "T-MI-7"))
    assert by_id["T-MI-7"]["public_data"]["block_reason"] is None
    before = {i["id"]: i for i in items}
    for iid, item in by_id.items():                                   # the decision itself, and every other key, untouched
        assert {k for k in set(item) | set(before[iid]) if item.get(k) != before[iid].get(k)} == {"public_data"}, iid
    line = capsys.readouterr().out.strip()
    for part in ("picked=7", "blocked=6", "newly_held=4", "reo_override=2", "written=7"):
        assert part in line, (part, line)
    loaded = {i["id"]: i for i in na.load_queue(na.QUEUE_PATH, na.DROPS / "missing.md")}
    assert [iid for iid in sorted(loaded) if not loaded[iid]["held"]] == ["T-MI-1", "T-MI-2", "T-MI-7"]


def test_a_waiver_counts_only_if_the_decision_still_stands_when_the_hook_writes(monkeypatch, drops, capsys, tmp_path):
    """enrich() saw the boolean; the hook re-reads the queue under its lock before writing. A decision the operator took back meanwhile, or
    a never-pursue list that broke meanwhile, means the hold is added (and the record carries no waiver)."""
    na = drops
    na.atomic_write_json(na.QUEUE_PATH, {"items": [_item("T-MI-1", "11 Example Ave", "Detroit", "MI", "48204", allow_reo_double_close=True),
                                                   _item("T-MI-2", "12 Example Ave", "Detroit", "MI", "48204", allow_reo_double_close=True),
                                                   _item("T-MI-3", "13 Example Ave", "Detroit", "MI", "48204", allow_reo_double_close=True)],
                                         "hold": [], "skip": []})
    reason = 'the listing says "bank owned": a bank-owned (REO) sale'
    listfile = tmp_path / "state" / "blocked_parcels.json"

    def fake_enrich(record, *, budget_seconds=60.0):
        assert record["allow_reo_double_close"] is True
        if record["street"] == "12 Example Ave":                     # the operator takes the decision back while the hook runs
            doc = na.read_json(na.QUEUE_PATH, {})
            doc["items"][1]["allow_reo_double_close"] = False
            na.atomic_write_json(na.QUEUE_PATH, doc)
        return {"enriched_at": "2026-12-02T20:00:00Z", "geo": None, "parcel": None, "block_reason": reason, "block_waived": pde.REO_OVERRIDE,
                "boosts": [], "distress": [], "flood": dict(pde.UNKNOWN_FLOOD), "fmr": None, "velocity": None, "errors": {}}
    monkeypatch.setattr(pde, "enrich", fake_enrich)
    monkeypatch.setattr(pde, "HOOK_WRITE_EVERY", 2)                  # T-MI-1 and T-MI-2 are written, then T-MI-3 alone
    real_write_back = pde._write_back

    def write_back(na_, results, now):
        if "T-MI-3" in results:                                       # the list breaks before the last write
            listfile.parent.mkdir(parents=True, exist_ok=True)
            listfile.write_text('{"parcels": ["0012-0034', encoding="utf-8")
        return real_write_back(na_, results, now)
    monkeypatch.setattr(pde, "_write_back", write_back)
    pde.run_enrich_hook(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    by_id = {i["id"]: i for i in after["items"]}
    assert after["hold"] == ["T-MI-2", "T-MI-3"]
    assert by_id["T-MI-1"]["public_data"]["block_waived"] == pde.REO_OVERRIDE
    assert "block_waived" not in by_id["T-MI-2"]["public_data"] and "block_waived" not in by_id["T-MI-3"]["public_data"]
    assert by_id["T-MI-2"]["allow_reo_double_close"] is False                     # the operator's own edit survives the write-back
    line = capsys.readouterr().out.strip()
    assert "reo_override=1" in line and "newly_held=2" in line


def test_the_hook_enriches_at_most_40_houses_a_run(monkeypatch, drops, capsys):
    na = drops
    na.atomic_write_json(na.QUEUE_PATH, {"items": [_item(f"T-OH-{n:02d}", f"{100 + n} Example St", "Cincinnati", "OH", "45202")
                                                   for n in range(45)], "hold": [], "skip": []})
    seen: list[str] = []

    def fake_enrich(record, *, budget_seconds=60.0):
        seen.append(record["street"])
        return {"enriched_at": "2026-12-02T20:00:00Z", "geo": None, "parcel": None, "block_reason": None, "boosts": [], "distress": [],
                "flood": dict(pde.UNKNOWN_FLOOD), "fmr": None, "velocity": None, "errors": {}}
    monkeypatch.setattr(pde, "enrich", fake_enrich)
    pde.run_enrich_hook(NOW)
    after = na.read_json(na.QUEUE_PATH, {})
    assert len(seen) == pde.HOOK_MAX_ITEMS == 40 and sum("public_data" in i for i in after["items"]) == 40 and after["hold"] == []
    line = capsys.readouterr().out.strip()
    assert "eligible=45" in line and "picked=40" in line and "written=40" in line


def test_runner_hooks_registered_for_the_sender():
    assert pde.RUNNER_HOOKS == {"enrich": pde.run_enrich_hook}
    assert "RUNNER_HOOKS" in (ROOT / "engine" / "public_data_enricher.py").read_text()
    na = pde._na()
    assert "engine/public_data_enricher.py" in na.hook_modules() and "enrich" in na.HOOKS


def test_the_command_line_with_no_flags_prints_help_and_touches_no_network(capsys):
    assert pde.main([]) == 0 and "usage" in capsys.readouterr().out.lower()
