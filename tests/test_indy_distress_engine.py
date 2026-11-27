"""Indianapolis distressed absentee-entity engine (scripts/indy_distress_engine.py): owner classification, absentee detection, scoring order, top-N, CSV permissions,
access rules (a 403 raises Refused and stops, robots disallow / unreadable fails closed) and "nothing here can send mail". Invented entities and an in-memory fake
fetcher; nothing touches the network."""
from __future__ import annotations

import ast
import importlib
import json
import stat
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NOW = 2026


@pytest.fixture()
def ix():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import detroit_blight_demo_engine as eng
        importlib.reload(eng)
        import indy_distress_engine as mod
        return importlib.reload(mod)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def parcel(pid, owner="ACME HOLDINGS LLC, , , ", **over):
    base = {"PARCEL_I": pid, "PARCEL_C": str(pid), "STATEPARCELNUMBER": f"49-00-00-000-{pid:03d}.000-101", "STNUMBER": str(1000 + pid), "PRE_DIR": "N", "FULL_STNAME": "SAMPLE ST",
            "CITY": "INDIANAPOLIS", "ZIPCODE": "46218", "FULLOWNERNAME": owner, "OWNERADDRESS": "500 TEST BLVD", "OWNERADDRESS2": "", "OWNERCITY": "SCOTTSDALE", "OWNERSTATE": "AZ",
            "OWNERZIP": "85254", "OWNERFOREIGNSTATE": "", "OWNERFOREIGNCOUNTRY": "", "PROPERTY_CLASS": "RESIDENTIAL", "PROPERTY_SUB_CLASS": 510,
            "PROPERTY_SUB_CLASS_DESCRIPTION": "RES ONE FAMILY PLATTED LOT-510", "ASSESSORYEAR_LANDTOTAL": 8000.0, "ASSESSORYEAR_IMPTOTAL": 50000.0, "ASSESSORYEAR_TOTALAV": 58000.0}
    base.update(over)
    return base


class FakeFx:
    """Answers the engine's queries from in-memory rows, like the real fetcher's `query(layer_key, params)`."""

    def __init__(self, av=(), tax=(), parcels=(), landlords=(), requests_=(), extra_owner_counts=None):
        self.av, self.tax, self.parcels = list(av), list(tax), {p["PARCEL_I"]: p for p in parcels}
        self.landlords, self.reqs, self.requests = list(landlords), list(requests_), 0
        self.extra = extra_owner_counts or {}
        self.layers_asked: list[str] = []
        self.robots_checked = False

    def check_robots(self):
        self.robots_checked = True
        return "fake robots ok"

    def query(self, layer, params, **kw):
        import re
        self.requests += 1
        self.layers_asked.append(layer)
        if layer == "abandoned":
            return self.av
        if layer == "taxsale":
            return self.tax
        if layer == "landlords":
            return self.landlords
        if layer == "requests":
            return self.reqs
        where = params["where"]
        if "groupByFieldsForStatistics" in params:
            names = [n.replace("''", "'") for n in re.findall(r"'((?:[^']|'')*)'", where)]
            return [{"FULLOWNERNAME": n, "n": self.extra.get(n, sum(1 for p in self.parcels.values() if p["FULLOWNERNAME"] == n))} for n in names]
        ids = {int(x) for x in re.findall(r"\d+", where.split("IN", 1)[1])}
        return [p for pid, p in self.parcels.items() if pid in ids]


# -- owner classification ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,kind", [
    ("ACME HOLDINGS LLC, , , ", "ENTITY"),
    ("BRAVO PROPERTIES, LLC, , ", "ENTITY"),
    ("QUINN REAL ESTATE INC, , , ", "ENTITY"),
    ("HOLD LLC, SAMPLE, JOHN, ", "ENTITY"),
    ("SAMPLE, JANE Q, , , ", "INDIVIDUAL"),
    ("SAMPLE FAMILY REVOCABLE TRUST, , , ", "ESTATE"),
    ("SAMPLE, JOHN ESTATE, , , ", "ESTATE"),
    ("CITY OF INDIANAPOLIS, , , ", "GOV"),
    ("INDY LAND BANK, , , ", "GOV"),
    ("SECRETARY OF HOUSING & URBAN DEVELOPMENT, , , ", "GOV"),
    ("HOUSING AUTHORITY OF TESTVILLE, , , ", "GOV"),
    ("US BANK NATIONAL ASSOCIATION AS TRUSTEE, , , ", "LENDER"),
    ("NATIONSTAR MORTGAGE LLC, , , ", "LENDER"),
    ("FIRST SAMPLE SAVINGS BANK, , , ", "LENDER"),
    ("GREATER TEST BAPTIST CHURCH, , , ", "NONPROFIT"),
    ("HABITAT FOR HUMANITY OF SAMPLE COUNTY INC, , , ", "NONPROFIT"),
    ("SAMPLE NEIGHBORHOOD HOUSING PARTNERSHIP, , , ", "NONPROFIT"),
    ("", "UNKNOWN"),
])
def test_owner_kind(ix, raw, kind):
    assert ix.owner_kind(raw) == kind


def test_entity_label_never_prints_a_co_listed_person(ix):
    assert ix.entity_label("HOLD LLC, SAMPLE, JOHN, ") == "HOLD LLC"
    assert ix.entity_label("BRAVO PROPERTIES, LLC, , ") == "BRAVO PROPERTIES LLC"
    assert "SAMPLE" not in ix.entity_label("%QUINN HOMES LLC, SAMPLE, JANE, ")


def test_institutional_single_family_rental_vehicles_are_recognised(ix):
    assert ix.is_institutional("SFR JV-2 2023-1 BORROWER LLC, %RYAN LLC, , ")
    assert ix.is_institutional("PROGRESS RESIDENTIAL BORROWER 12 LLC, , , ")
    assert not ix.is_institutional("ACME HOLDINGS LLC, , , ")


def test_eligibility_reasons_and_one_to_four_family_only(ix):
    assert ix.eligible_parcel(parcel(1)) == (True, "")
    assert ix.eligible_parcel(parcel(2, PROPERTY_SUB_CLASS=520)) == (True, "")
    assert ix.eligible_parcel(parcel(3, PROPERTY_SUB_CLASS=550))[0] is False                       # condo
    assert ix.eligible_parcel(parcel(4, PROPERTY_SUB_CLASS=500))[0] is False                       # vacant lot
    assert ix.eligible_parcel(parcel(5, PROPERTY_CLASS="COMMERCIAL"))[0] is False
    assert ix.eligible_parcel(parcel(6, CITY="LAWRENCE"))[0] is False
    assert "individual" in ix.eligible_parcel(parcel(7, owner="SAMPLE, JANE, , , "))[1]
    assert "government" in ix.eligible_parcel(parcel(8, owner="CITY OF INDIANAPOLIS, , , "))[1]
    assert "lender" in ix.eligible_parcel(parcel(9, owner="BIG BANK NA, , , "))[1]
    assert "church" in ix.eligible_parcel(parcel(10, owner="TEST CHURCH, , , "))[1]
    assert "estate" in ix.eligible_parcel(parcel(11, owner="SAMPLE LIVING TRUST, , , "))[1]
    assert "institutional" in ix.eligible_parcel(parcel(12, owner="PROGRESS RESIDENTIAL BORROWER 4 LLC, , , "))[1]
    assert "institutional portfolio" in ix.eligible_parcel(parcel(13), owner_total=50)[1]
    assert ix.eligible_parcel(parcel(14), owner_total=49)[0] is True


# -- absentee detection -----------------------------------------------------------------------------------------------------
def test_mailing_class_detects_absentee_owner_occupied_and_unknown(ix):
    assert ix.mailing_class(parcel(1))[0] == "OUT_OF_STATE"
    assert ix.mailing_class(parcel(1))[1] == "Scottsdale, AZ"
    p = parcel(2, OWNERADDRESS="1002 NORTH SAMPLE STREET APT 2")                                  # same house, spelled out, with a unit
    assert ix.mailing_class(p)[0] == "OWNER_OCCUPIED"
    assert ix.mailing_class(parcel(3, OWNERADDRESS="9 OTHER RD", OWNERCITY="INDIANAPOLIS", OWNERSTATE="IN"))[0] == "LOCAL_LANDLORD"
    assert ix.mailing_class(parcel(4, OWNERADDRESS="9 OTHER RD", OWNERCITY="CARMEL", OWNERSTATE="IN"))[0] == "IN_OTHER_CITY"
    assert ix.mailing_class(parcel(5, OWNERSTATE="", OWNERFOREIGNSTATE="ONTARIO", OWNERFOREIGNCOUNTRY="CANADA", OWNERCITY="TORONTO"))[0] == "OUT_OF_STATE"
    assert ix.mailing_class(parcel(6, OWNERADDRESS="", OWNERCITY="", OWNERSTATE=""))[0] == "UNKNOWN"
    assert ix.mailing_class(parcel(7, OWNERADDRESS="PO BOX 12", OWNERCITY="INDIANAPOLIS", OWNERSTATE="IN"))[0] == "LOCAL_LANDLORD"      # a PO box is not the house


def test_same_address_tolerates_units_suffix_words_and_directions(ix):
    assert ix.same_address("3924 North Ridgeview Drive Unit B", "3924 N RIDGEVIEW DR")
    assert not ix.same_address("3924 N RIDGEVIEW DR", "3926 N RIDGEVIEW DR")
    assert not ix.same_address("", "3924 N RIDGEVIEW DR")


# -- aggregation ------------------------------------------------------------------------------------------------------------
def test_aggregates(ix):
    av = ix.aggregate_abandoned([{"PARCEL_I": 1, "STATUS": "Vacant"}, {"PARCEL_I": 1, "STATUS": "Abandoned"}, {"PARCEL_I": 1, "STATUS": "Vacant"}, {"PARCEL_I": 2, "STATUS": "vacant"}])
    assert av == {1: "Abandoned", 2: "Vacant"}
    tax = ix.aggregate_taxsale([
        {"PARCEL_I": 1, "TAXYEAR": "2021 PAYABLE 2022", "STATUSNAME": "Not Sold", "MINIMUMBID": 900},
        {"PARCEL_I": 1, "TAXYEAR": "2025 PAYABLE 2026", "STATUSNAME": "Sold", "MINIMUMBID": 5400},
        {"PARCEL_I": 2, "TAXYEAR": "2025 PAYABLE 2026", "STATUSNAME": "Owner Redeemed"},       # resolved: no signal
        {"PARCEL_I": 3, "TAXYEAR": "2008 PAYABLE 2009", "STATUSNAME": "Payment Plan"}])
    assert set(tax) == {1, 3} and tax[1]["year"] == 2025 and tax[1]["status"] == "Sold" and tax[1]["rows"] == 2
    ms = 1780272000000                                                                           # 2026-06-01
    old = 1420070400000                                                                          # 2015-01-01
    reqs = ix.aggregate_requests([
        {"INCIDENT_ADDRESS": "1001   N SAMPLE ST", "KEYWORD": "Unsafe Building", "OPENED": ms},
        {"INCIDENT_ADDRESS": "1001 N Sample Street", "KEYWORD": "High Weeds and Grass", "OPENED": ms},
        {"INCIDENT_ADDRESS": "1001 N SAMPLE ST", "KEYWORD": "Unsafe Building", "OPENED": old},
        {"INCIDENT_ADDRESS": "7 OTHER RD", "KEYWORD": "Chuckhole", "OPENED": ms}], since=date(2021, 1, 1))
    assert reqs == {"1001 N SAMPLE ST": {"unsafe": 1, "zoning": 0, "weeds": 1, "latest": "2026-06-01"}}
    ll = ix.aggregate_landlords([{"PARCEL_C": "1", "REGISTRATION_NUMBER": "R9"}, {"PARCEL_C": "2", "REGISTRATION_NUMBER": "R9"}, {"PARCEL_C": "3", "REGISTRATION_NUMBER": "R1"}])
    assert ll == {"1": ("R9", 2), "2": ("R9", 2), "3": ("R1", 1)}


# -- scoring ----------------------------------------------------------------------------------------------------------------
def tgt(ix, **over):
    base = dict(parcel_id=1, state_parcel="49-x", address="1 Test St", zip_code="46000", owner_name="X LLC", owner_kind="ENTITY", mailing_kind="LOCAL_LANDLORD", mailing_label="Indianapolis, IN",
                imp_av=200000.0)
    base.update(over)
    return ix.Target(**base)


def test_rubric_adds_to_100_and_a_full_stack_hits_it(ix):
    assert sum(ix.POINTS.values()) == 100
    t = ix.score(tgt(ix, av_status="Abandoned", tax_year=2025, tax_status="Sold", unsafe=1, zoning=1, mailing_kind="OUT_OF_STATE", mailing_label="Miami, FL", owner_parcels=12,
                     landlord_reg="R1", landlord_props=12, imp_av=10000.0, zip_code="46218"), NOW)
    assert t.score == 100 and t.parts == {"av": 25, "tax": 20, "code": 12, "absentee": 12, "portfolio": 10, "low_av": 6, "zip": 5, "stack": 10}
    assert t.families == 3 and any("abandoned" in r.lower() for r in t.reasons)


def test_component_values(ix):
    assert ix.score(tgt(ix, av_status="Vacant"), NOW).parts["av"] == 18
    assert [ix.tax_points(y, NOW) for y in (2026, 2025, 2024, 2023, 2022, 2021, None)] == [20, 20, 15, 10, 10, 5, 0]
    assert ix.score(tgt(ix, mailing_kind="IN_OTHER_CITY", mailing_label="Carmel, IN"), NOW).parts == {"absentee": 7}
    assert ix.score(tgt(ix), NOW).parts == {"absentee": 3}
    assert ix.score(tgt(ix, weeds=3), NOW).parts["code"] == 2
    assert ix.score(tgt(ix, owner_parcels=3), NOW).parts["portfolio"] == 3
    assert ix.score(tgt(ix, owner_parcels=6), NOW).parts["portfolio"] == 5
    assert ix.score(tgt(ix, owner_parcels=1), NOW).parts.get("portfolio") is None
    assert ix.score(tgt(ix, imp_av=30000.0), NOW).parts["low_av"] == 6
    assert ix.score(tgt(ix, imp_av=70000.0), NOW).parts["low_av"] == 3
    assert "low_av" not in ix.score(tgt(ix, imp_av=70001.0), NOW).parts
    assert ix.score(tgt(ix, zip_code="46208"), NOW).parts["zip"] == 5


def test_stacking_bonus_needs_two_distress_families(ix):
    assert "stack" not in ix.score(tgt(ix, av_status="Abandoned"), NOW).parts
    assert ix.score(tgt(ix, av_status="Abandoned", unsafe=1), NOW).parts["stack"] == 4


# -- the whole pipeline on the fake -----------------------------------------------------------------------------------------
def scenario(ix):
    ms = 1780272000000
    parcels = [
        parcel(1, owner="ALPHA HOLDINGS LLC, , , "),                                                              # abandoned + tax + unsafe, out of state, 3 parcels
        parcel(2, owner="BRAVO PROPERTIES LLC, , , ", ASSESSORYEAR_IMPTOTAL=90000.0),                                                            # vacant only
        parcel(3, owner="CHARLIE HOMES LLC, , , ", OWNERADDRESS="1003 N SAMPLE ST", OWNERCITY="INDIANAPOLIS", OWNERSTATE="IN"),   # owner-occupied address: dropped
        parcel(4, owner="SAMPLE, JANE, , , "),                                                                    # individual
        parcel(5, owner="CITY OF INDIANAPOLIS, , , "),                                                            # government
        parcel(6, owner="DELTA HOLDINGS LLC, , , ", PROPERTY_SUB_CLASS=500),                                      # vacant lot
        parcel(7, owner="BIG RENTALS LLC, , , "),                                                                 # 60 parcels: institutional
        parcel(8, owner="ECHO LLC, , , ", CITY="LAWRENCE"),
        parcel(9, owner="FOXTROT LLC, , , ", OWNERADDRESS="", OWNERCITY="", OWNERSTATE=""),                       # no mailing address
        parcel(10, owner="GOLF INVESTMENTS LLC, , , ", ZIPCODE="46201", OWNERCITY="CARMEL", OWNERSTATE="IN", ASSESSORYEAR_IMPTOTAL=20000.0),   # tax only, Indiana mailing
        parcel(11, owner="ALPHA HOLDINGS LLC, , , "),
        parcel(12, owner="ALPHA HOLDINGS LLC, , , "),
    ]
    av = [{"PARCEL_I": 1, "STATUS": "Abandoned"}, {"PARCEL_I": 2, "STATUS": "Vacant"}, {"PARCEL_I": 3, "STATUS": "Abandoned"}, {"PARCEL_I": 4, "STATUS": "Abandoned"},
          {"PARCEL_I": 5, "STATUS": "Abandoned"}, {"PARCEL_I": 6, "STATUS": "Vacant"}, {"PARCEL_I": 7, "STATUS": "Abandoned"}, {"PARCEL_I": 8, "STATUS": "Abandoned"},
          {"PARCEL_I": 9, "STATUS": "Abandoned"}, {"PARCEL_I": 99, "STATUS": "Abandoned"}]                                  # 99 has no parcel record
    tax = [{"PARCEL_I": 1, "TAXYEAR": "2025 PAYABLE 2026", "STATUSNAME": "Sold", "MINIMUMBID": 5000}, {"PARCEL_I": 10, "TAXYEAR": "2025 PAYABLE 2026", "STATUSNAME": "On List"}]
    reqs = [{"INCIDENT_ADDRESS": "1001 N SAMPLE ST", "KEYWORD": "Unsafe Building", "OPENED": ms}]
    return FakeFx(av=av, tax=tax, parcels=parcels, landlords=[{"PARCEL_C": "1", "REGISTRATION_NUMBER": "R7"}], requests_=reqs, extra_owner_counts={"BIG RENTALS LLC, , , ": 60})


def test_pipeline_counts_drop_reasons_and_ranking(ix):
    fx = scenario(ix)
    res = ix.build(fx, ix.Config(now_year=NOW))
    assert fx.robots_checked
    assert [t.parcel_id for t in res["targets"]] == [1, 10, 2]
    d = res["dropped"]
    assert d["no parcel record"] == 1
    assert d["not absentee (mailing address is the property)"] == 1
    assert d["owner is an individual"] == 1 and d["owner is government / land bank / housing authority"] == 1
    assert d["outside the Indianapolis postal city"] == 1 and d["no mailing address on record"] == 1
    assert d["not a 1-4 family dwelling (lot / condo / other residential structure)"] == 1
    assert d["institutional portfolio (50+ Marion parcels)"] == 1
    top = res["targets"][0]
    assert top.owner_parcels == 3 and top.landlord_reg == "R7" and top.unsafe == 1 and top.tax_status == "Sold" and top.families == 3
    assert res["pulled"]["abandoned_parcels"] == 10 and res["pulled"]["taxsale_parcels"] == 2
    scores = [t.score for t in res["targets"]]
    assert scores == sorted(scores, reverse=True) and scores[0] > scores[1] > scores[2]


def test_top_n_and_render_print_entity_names_not_individuals(ix):
    res = ix.build(scenario(ix), ix.Config(now_year=NOW))
    text = ix.render_table(res["targets"], 2)
    assert "ALPHA HOLDINGS LLC" in text and "GOLF INVESTMENTS LLC" in text and "BRAVO" not in text
    assert "SAMPLE, JANE" not in text and "JANE" not in text
    assert text.count("why:") == 2


def test_csv_is_chmod_600_and_neutralises_formulas(ix, tmp_path):
    res = ix.build(scenario(ix), ix.Config(now_year=NOW))
    res["targets"][0].owner_name = "=HYPERLINK(\"x\") LLC"
    path = ix.write_csv(res["targets"], tmp_path / "data" / "indy" / "targets_20261127.csv")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    body = path.read_text()
    assert body.splitlines()[0].startswith("rank,score,parcel_i,state_parcel") and "'=HYPERLINK" in body
    assert "GOLF INVESTMENTS LLC" in body
    assert len(body.splitlines()) == 4                                                          # header + 3 targets
    assert "SAMPLE, JANE" not in body                                                           # no individual ever reaches the CSV


def test_csv_overwrite_keeps_600(ix, tmp_path):
    p = tmp_path / "t.csv"
    p.write_text("old")
    p.chmod(0o644)
    ix.write_csv([], p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


# -- access rules -----------------------------------------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status=200, text="", payload=None):
        self.status_code, self.text, self._payload = status, text, payload or {}

    def json(self):
        return self._payload


class FakeSession:
    """Stands in for core.http.PoliteSession: scripted robots answer, scripted POST behaviour, a log of every call."""

    def __init__(self, robots=(404, ""), post=None):
        self.robots, self.post_impl, self.calls = robots, post, []

    def get(self, url, **kw):
        from core.http import FetchError
        self.calls.append(("GET", url))
        status, text = self.robots
        if status is None:
            raise OSError("network down")
        if status >= 400:
            raise FetchError(f"GET {url} -> HTTP {status}", status)
        return FakeResp(status, text)

    def post(self, url, data=None, **kw):
        self.calls.append(("POST", url))
        return self.post_impl(url, data)


def test_robots_decision_is_fail_closed(ix):
    path = "/server/rest/services/MapIndy/MapIndyProperty/MapServer/10/query"
    assert ix.robots_decision(404, "<html>nope</html>", path)[0] is True
    assert ix.robots_decision(200, "User-agent: *\nDisallow: /sites/\n", path)[0] is True
    assert ix.robots_decision(200, "User-agent: *\nDisallow: /server/\n", path)[0] is False
    assert ix.robots_decision(200, "User-agent: *\nDisallow: /\n", path)[0] is False
    for status in (401, 403, 429, 500, 503, None):
        assert ix.robots_decision(status, "", path)[0] is False


def test_robots_disallow_stops_before_any_data_query(ix):
    sess = FakeSession(robots=(200, "User-agent: *\nDisallow: /server/rest/\n"), post=lambda u, d: pytest.fail("a data query was sent after robots disallowed"))
    fx = ix.Fetcher(session=sess)
    with pytest.raises(ix.RobotsDisallowed):
        ix.build(fx, ix.Config())
    assert [c[0] for c in sess.calls] == ["GET"]


@pytest.mark.parametrize("robots", [(403, ""), (500, ""), (None, "")])
def test_unreadable_robots_fails_closed(ix, robots):
    sess = FakeSession(robots=robots, post=lambda u, d: pytest.fail("queried despite an unreadable robots.txt"))
    with pytest.raises(ix.Refused):
        ix.build(ix.Fetcher(session=sess), ix.Config())


def test_a_missing_robots_file_allows_and_is_noted(ix):
    sess = FakeSession(robots=(404, "<html>404</html>"))
    fx = ix.Fetcher(session=sess)
    assert "publishes none" in fx.check_robots()


def test_a_403_raises_refused_and_stops_everything(ix):
    from core.http import FetchError

    def post(url, data):
        raise FetchError(f"POST {url} -> HTTP 403", 403)

    sess = FakeSession(post=post)
    fx = ix.Fetcher(session=sess)
    with pytest.raises(ix.Refused):
        ix.build(fx, ix.Config())
    posts = [c for c in sess.calls if c[0] == "POST"]
    assert len(posts) == 1                                                                       # stopped at the first refusal, no other layer tried
    assert "/MapIndyProperty/MapServer/16/query" in posts[0][1]


def test_429_after_retries_is_also_a_refusal_and_a_500_is_not(ix):
    from core.http import FetchError
    for status, exc in ((429, ix.Refused), (401, ix.Refused), (500, FetchError)):
        def post(url, data, s=status):
            raise FetchError(f"POST {url} -> HTTP {s}", s)
        with pytest.raises(exc):
            ix.Fetcher(session=FakeSession(post=post)).query("abandoned", {"where": "1=1"})


def test_query_pages_with_resultoffset_and_uses_the_right_urls(ix):
    seen = []

    def post(url, data):
        seen.append((url, dict(data)))
        off = int(data["resultOffset"])
        feats = [{"attributes": {"PARCEL_I": off + i}} for i in range(2)]
        return FakeResp(200, payload={"features": feats, "exceededTransferLimit": off < 4})

    fx = ix.Fetcher(session=FakeSession(post=post))
    rows = fx.query("parcels", {"where": "1=1", "outFields": "PARCEL_I"}, page=2)
    assert [r["PARCEL_I"] for r in rows] == [0, 1, 2, 3, 4, 5]
    assert [s[1]["resultOffset"] for s in seen] == [0, 2, 4]
    assert all(s[0] == "https://gis.indy.gov/server/rest/services/MapIndy/MapIndyProperty/MapServer/10/query" for s in seen)
    assert all(s[1]["returnGeometry"] == "false" and s[1]["f"] == "json" for s in seen)
    fx.query("taxsale", {"where": "1=1"}, max_rows=1)
    assert seen[-1][0].endswith("/TaxSaleViewer/TaxSaleParcels_BuildingBlocks/MapServer/0/query")


def test_the_server_error_object_raises(ix):
    fx = ix.Fetcher(session=FakeSession(post=lambda u, d: FakeResp(200, payload={"error": {"message": "bad", "details": ["x"]}})))
    with pytest.raises(RuntimeError):
        fx.query("parcels", {"where": "1=1"})


def test_every_query_in_build_names_its_fields(ix):
    fx = scenario(ix)
    asked = []
    orig = fx.query

    def spy(layer, params, **kw):
        asked.append((layer, params))
        return orig(layer, params, **kw)

    fx.query = spy
    ix.build(fx, ix.Config(now_year=NOW))
    for layer, params in asked:
        assert "outFields" in params or "outStatistics" in params, layer
        assert params.get("outFields") != "*"
    assert {l for l, _ in asked} == {"abandoned", "taxsale", "parcels", "landlords", "requests"}


# -- it can send nothing ----------------------------------------------------------------------------------------------------
def test_the_module_cannot_send_mail_or_touch_the_other_senders(ix):
    path = Path(ix.__file__)
    src = path.read_text()
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    for banned in ("smtplib", "imaplib", "poplib", "email", "ssl", "socket", "subprocess", "national_autopilot", "mail_hub", "auto_negotiator", "gv_bridge"):
        assert banned not in imported, banned
    for banned in ("sendmail", "send_message", "SMTP(", "SMTP_SSL", "os.system", "mail_hub", "national_autopilot", "auto_negotiator", "requests.post("):
        assert banned not in src, banned
    assert "data/indy" in src or '"indy"' in src
    assert 'GENERIC_UA = "indy-opendata-research/1.0 (public records research)"' in src


def test_user_agent_is_generic_and_output_dir_is_git_ignored(ix):
    assert "@" not in ix.GENERIC_UA and "maharsh" not in ix.GENERIC_UA.lower()
    assert ix.OUT_DIR == ROOT / "data" / "indy"
    assert "data/indy/" in (ROOT / ".gitignore").read_text()


def test_layer_table_matches_the_verified_ids(ix):
    assert ix.LAYERS["parcels"] == ("MapIndy/MapIndyProperty", 10)
    assert ix.LAYERS["abandoned"] == ("MapIndy/MapIndyProperty", 16)
    assert ix.LAYERS["landlords"] == ("MapIndy/MapIndyProperty", 27)
    assert json.dumps(ix.PARCEL_FIELDS).count("FULLOWNERNAME") == 1 and "SHAPE" not in ix.PARCEL_FIELDS
