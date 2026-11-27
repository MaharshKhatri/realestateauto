"""Milwaukee distress engine (scripts/milwaukee_distress_engine.py): owner classes, absentee test, residential / raze filters, the 100-point score, the loaders, robots.txt and
access rules, the CSV, and the read-only guarantee, all against invented entities and in-memory fakes. Nothing touches the network."""
from __future__ import annotations

import csv
import importlib
import re
import stat
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TODAY = date(2026, 11, 27)

ROBOTS = """Sitemap: https://data.milwaukee.gov/sitemap_index.xml

User-agent: *
Disallow: /contact
Disallow: /datastore/*
Disallow: /dataset/activity/*
Disallow: /api/
Disallow: /*.php$

User-agent: *
Crawl-delay: 10

User-agent: AhrefsBot
Disallow: /
"""


@pytest.fixture()
def mod():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import detroit_blight_demo_engine as eng
        importlib.reload(eng)
        import milwaukee_distress_engine as m
        return importlib.reload(m)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def mrow(key="0000000001", **over):
    base = {"TAXKEY": key, "HOUSE_NR_LO": "2234", "HOUSE_NR_HI": "2234", "HOUSE_NR_SFX": "", "SDIR": "N", "STREET": "44TH", "STTYPE": "ST", "GEO_ZIP_CODE": "53208",
            "LAND_USE": "8820", "NR_UNITS": "2", "YR_BUILT": "1925", "BLDG_AREA": "2100.0", "C_A_TOTAL": "90000", "C_A_IMPRV": "60000", "CONVEY_DATE": "2016-03-01 00:00:00",
            "CONVEY_TYPE": "WD", "CONVEY_FEE": "150.00", "OWNER_NAME_1": "ZEBRA HOMES LLC", "OWNER_NAME_2": "", "OWNER_MAIL_ADDR": "9 SAMPLE RD",
            "OWNER_CITY_STATE": "AUSTIN, TX", "OWNER_ZIP": "787010000"}
    base.update(over)
    return base


class FakeFx:
    """Same surface as Fetcher: rows(key), requests, downloaded."""

    def __init__(self, mprop, vacant=(), delinquent=(), absentee=()):
        self.data = {"mprop": list(mprop), "vacant": list(vacant), "delinquent": list(delinquent), "absentee": list(absentee)}
        self.requests, self.downloaded, self.asked = 0, {}, []

    def rows(self, key):
        self.asked.append(key)
        self.requests += 1
        yield from self.data[key]


def vrow(key, opened="2023-01-15 00:00:00"):
    return {"PARCELNBR": key, "DATEOPENED": opened, "ADDRFULLLINE": "x", "LANDUSE": "8820"}


def drow(key, year, amount):
    return {"Levy Year": year, "Tax Key #": key, "Total Tax Principal": amount}


# -- owner classes ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,name2,kind", [
    ("ZEBRA HOMES LLC", "", "ENTITY"),
    ("ACME HOLDINGS", "", "ENTITY"),
    ("OLD SCHOOL PROPERTIES LLC", "", "ENTITY"),
    ("XYZ FINANCIAL LLC", "", "ENTITY"),
    ("QUAIL RIDGE PROPERTIES, L.L.C.", "", "ENTITY"),
    ("SAMPLE ZEBRA J", "", "INDIVIDUAL"),
    ("ADA B BANKS", "", "INDIVIDUAL"),
    ("SAMPLE ZEBRA J", "C/O QUAIL HOMES LLC", "INDIVIDUAL"),
    ("ZEBRA FAMILY REVOCABLE TRUST", "", "ESTATE"),
    ("ESTATE OF SAMPLE ZEBRA", "", "ESTATE"),
    ("CITY OF MILWAUKEE", "", "GOV"),
    ("CITY OF MILW HOUSING AUTH", "", "GOV"),
    ("REDEVELOPMENT AUTHORITY OF THE", "", "GOV"),
    ("US BANK NATIONAL ASSC. AS OW", "", "LENDER"),
    ("EQUITY TRUST CO CUSTODIAN FBO SAMPLE", "", "LENDER"),
    ("QUAIL MORTGAGE SERVICES", "", "LENDER"),
    ("ABC FINANCIAL SERVICES", "", "LENDER"),
    ("PRAISE TEMPLE INC", "", "NONPROFIT"),
    ("NORTHSIDE HOMEOWNERS INITIATIVE II LLC", "", "NONPROFIT"),
    ("THE CHURCH IN MILWAUKEE INC", "", "NONPROFIT"),
    ("", "", "UNKNOWN"),
])
def test_owner_classification(mod, name, name2, kind):
    assert mod.owner_kind(name, name2) == kind


def test_owner_key_merges_spellings(mod):
    assert mod.owner_key("Alpha Homes, LLC") == mod.owner_key("ALPHA HOMES L.L.C.") == mod.owner_key("THE ALPHA HOMES INC")


# -- absentee test ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("addr,city_state,kind", [
    ("2234 N 44TH ST", "MILWAUKEE, WI", "SITE"),
    ("2234 N. 44th Street UNIT 2", "MILWAUKEE, WI", "SITE"),
    ("2234 N 44TH ST #3", "", "SITE"),
    ("PO BOX 241191", "MILWAUKEE, WI", "MKE_OTHER"),
    ("1345 N JEFFERSON ST PMB 423", "MILWAUKEE, WI", "MKE_OTHER"),
    ("2234 N 44TH ST", "MADISON, WI", "WI_OTHER"),               # same street text in another city is not the property
    ("10 MAIN ST", "BROOKFIELD, WI", "WI_OTHER"),
    ("9 SAMPLE RD", "AUSTIN, TX", "OUT_OF_STATE"),
    ("", "AUSTIN, TX", "UNKNOWN"),
])
def test_mailing_class(mod, addr, city_state, kind):
    assert mod.mailing_class(mrow(OWNER_MAIL_ADDR=addr, OWNER_CITY_STATE=city_state))[0] == kind


def test_mailing_matches_either_end_of_a_house_number_range(mod):
    row = mrow(HOUSE_NR_LO="2729", HOUSE_NR_HI="2731", STREET="20TH")
    assert mod.mailing_class(dict(row, OWNER_MAIL_ADDR="2731 N 20TH ST", OWNER_CITY_STATE="MILWAUKEE, WI"))[0] == "SITE"
    assert mod.mailing_class(dict(row, OWNER_MAIL_ADDR="2733 N 20TH ST", OWNER_CITY_STATE="MILWAUKEE, WI"))[0] == "MKE_OTHER"
    assert mod.property_address(row) == "2729-2731 N 20TH ST"


# -- residential / raze filters ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("use,units,ok", [
    ("8810", "1", True), ("8820", "2", True), ("8830", "3", True), ("8830", "4", True), ("8830", "5", False), ("8830", "2", False), ("8810", "6", False),
    ("8811", "1", False), ("8880", "0", False), ("8899", "3", False), ("5812", "0", False)])
def test_residential_filter(mod, use, units, ok):
    assert mod.residential_ok(mrow(LAND_USE=use, NR_UNITS=units))[0] is ok


def test_structure_missing_is_the_lot_only_test_not_the_placeholder_raze_column(mod):
    assert mod.structure_missing(mrow(BLDG_AREA="0", C_A_IMPRV="0"))
    assert not mod.structure_missing(mrow(BLDG_AREA="0", C_A_IMPRV="5000"))
    assert not mod.structure_missing(mrow(BLDG_AREA="1200", C_A_IMPRV="0"))
    assert not mod.structure_missing(mrow(RAZE_STATUS="1"))                            # the public RAZE_STATUS column is a placeholder: never read


# -- price, score ------------------------------------------------------------------------------------------------------------------
def test_implied_price_from_the_transfer_fee(mod):
    assert mod.implied_price("150.00") == 50000.0
    assert mod.implied_price("0.00") == 0.0 and mod.implied_price("") == 0.0


def full_target(mod, **over):
    t = mod.Target(taxkey="1", address="1 Test St", zip_code="53206", vbr_opened="2020-01-01", vbr_months=60, delq_years=3, delq_amount=12000.0, mailing_kind="OUT_OF_STATE",
                   mailing_label="Austin, TX", portfolio=12, tenure_years=16.0, implied_price=10000.0, assessed=90000.0, year_built=1900)
    for k, v in over.items():
        setattr(t, k, v)
    return t


def test_score_components_sum_to_exactly_100_when_everything_hits(mod):
    t = mod.score(full_target(mod))
    assert t.score == 25 + 25 + 15 + 10 + 15 + 5 + 5 == 100


@pytest.mark.parametrize("over,expected", [
    ({"vbr_opened": "", "delq_years": 0, "delq_amount": 0, "mailing_kind": "MKE_OTHER", "portfolio": 1, "tenure_years": 0, "implied_price": 0, "year_built": None, "zip_code": "53219"}, 4),
    ({"vbr_months": 12}, 100 - 5),
    ({"delq_years": 1, "delq_amount": 300.0}, 100 - 25 + 8),
    ({"delq_years": 2, "delq_amount": 3000.0}, 100 - 25 + 17),
    ({"mailing_kind": "WI_OTHER"}, 100 - 6),
    ({"portfolio": 3}, 100 - 5),
    ({"portfolio": 7}, 100 - 2),
    ({"tenure_years": 6.0, "implied_price": 60000.0}, 100 - 15 + 3 + 4),
    ({"year_built": 1950}, 100 - 2),
    ({"zip_code": "53219"}, 95),
])
def test_score_points(mod, over, expected):
    assert mod.score(full_target(mod, **over)).score == expected


def test_score_reasons_explain_the_points(mod):
    why = " | ".join(mod.score(full_target(mod)).reasons)
    for needle in ("vacant building registered", "delinquent tax 3 yrs", "Austin, TX", "12 Milwaukee parcels", "owned 16 yrs", "low basis", "built 1900", "priority ZIP 53206"):
        assert needle in why


def test_ranking_prefers_the_more_distressed_parcel(mod):
    strong = mod.score(full_target(mod, taxkey="A"))
    weak = mod.score(full_target(mod, taxkey="B", vbr_opened="", delq_years=1, delq_amount=500.0, mailing_kind="MKE_OTHER", portfolio=1))
    assert strong.score > weak.score


# -- loaders ---------------------------------------------------------------------------------------------------------------------
def test_vacant_loader_pads_keys_and_keeps_the_earliest_registration(mod):
    v = mod.load_vacant([vrow("320143100", "2024-05-01 00:00:00"), vrow("0320143100", "2019-06-10 00:00:00"), {"PARCELNBR": "", "DATEOPENED": "2020-01-01"}], TODAY)
    assert list(v) == ["0320143100"] and v["0320143100"]["opened"] == "2019-06-10" and v["0320143100"]["months"] == 89


def test_delinquent_loader_sums_levy_years_and_drops_stray_balances(mod):
    rows = [drow("0000000001", 2023, 100.0), drow("0000000001", 2024, 1500.0), drow("0000000001", 2024, 500.0), drow("0000000002", 2025, 40.0), drow("0000000003", 2025, 0.0),
            {"Levy Year": "x", "Tax Key #": "0000000004", "Total Tax Principal": 999}]
    d = mod.load_delinquent(rows, 250.0)
    assert d == {"0000000001": {"years": (2023, 2024), "amount": 2100.0}}


def test_absentee_list_keys(mod):
    keys = mod.load_absentee_keys([{"PROPERTY ADDRESS": "2234 N 44TH ST", "ZIP": "53208"}, {"PROPERTY ADDRESS": "", "ZIP": "53208"}])
    assert keys == {("53208", "2234 N 44TH ST")}
    assert ("53208", mod.address_key(mrow())) in keys


# -- end to end ------------------------------------------------------------------------------------------------------------------
def pipeline_fixture():
    rows = [
        mrow("0000000001"),                                                                                          # kept: VBR
        mrow("0000000002", OWNER_NAME_1="QUAIL HOLDINGS INC", OWNER_MAIL_ADDR="1 MAIN ST", OWNER_CITY_STATE="MADISON, WI"),   # kept: tax
        mrow("0000000003", OWNER_NAME_1="SAMPLE ZEBRA J"),                                                            # individual
        mrow("0000000004", OWNER_NAME_1="ZEBRA FAMILY REVOCABLE TRUST"),                                              # estate / trust
        mrow("0000000005", OWNER_NAME_1="CITY OF MILWAUKEE"),                                                         # government
        mrow("0000000006", OWNER_NAME_1="US BANK NATIONAL ASSC. AS OW"),                                              # lender
        mrow("0000000007", OWNER_NAME_1="PRAISE TEMPLE INC"),                                                         # church
        mrow("0000000008", OWNER_MAIL_ADDR="2234 N 44TH ST", OWNER_CITY_STATE="MILWAUKEE, WI"),                       # mailing = property
        mrow("0000000009", OWNER_MAIL_ADDR="", OWNER_CITY_STATE=""),                                                  # no mailing address
        mrow("0000000010", LAND_USE="8811"),                                                                         # condo
        mrow("0000000011", LAND_USE="8830", NR_UNITS="8"),                                                           # 8 units
        mrow("0000000012", LAND_USE="8880", NR_UNITS="0"),                                                           # vacant lot land use
        mrow("0000000013"),                                                                                          # entity, absentee, but no distress signal
        mrow("0000000014", BLDG_AREA="0", C_A_IMPRV="0", YR_BUILT="0"),                                              # kept: lot-only
        mrow("0000000015", OWNER_NAME_1="SAMPLE ZEBRA J", OWNER_NAME_2="C/O QUAIL HOMES LLC"),                       # individual with a c/o company
    ]
    vacant = [vrow("0000000001"), vrow("0000000003"), vrow("0000000005"), vrow("0000000014")]
    delq = [drow("0000000002", 2025, 4000.0), drow("0000000002", 2024, 3000.0), drow("0000000014", 2025, 900.0), drow("0000000006", 2025, 900.0), drow("0000000008", 2025, 900.0)]
    absentee = [{"PROPERTY ADDRESS": "2234 N 44TH ST", "ZIP": "53208"}]
    return FakeFx(rows, vacant, delq, absentee)


def test_build_end_to_end_filters_counts_and_split(mod):
    fx = pipeline_fixture()
    res = mod.build(fx, mod.Config(today=TODAY))
    assert res["rows_read"] == 15 and res["kept"] == 3
    assert {t.taxkey for t in res["targets"]} == {"0000000001", "0000000002"}
    assert [t.taxkey for t in res["lot_value_only"]] == ["0000000014"]
    d = res["dropped"]
    assert d["owner is individual"] == 2 and d["owner is estate"] == 1 and d["owner is gov"] == 1 and d["owner is lender"] == 1 and d["owner is nonprofit"] == 1
    assert d["not absentee (mailing address is the property)"] == 1 and d["no mailing address on record"] == 1
    assert d["condo unit"] == 1 and d["more than 4 units"] == 1 and d["not 1-4 unit residential land use"] == 1
    assert d["no distress signal (no vacant registration, no delinquent tax)"] == 1
    assert sum(d.values()) + res["kept"] == res["rows_read"]
    assert fx.asked.count("mprop") == 1


def test_build_ranks_by_score_and_flags_the_city_list(mod):
    res = mod.build(pipeline_fixture(), mod.Config(today=TODAY))
    first, second = res["targets"]
    assert first.taxkey == "0000000001" and first.score > second.score and first.city_absentee_list
    assert second.mailing_kind == "WI_OTHER" and second.delq_years == 2 and second.delq_amount == 7000.0
    assert first.address == "2234 N 44TH ST" and first.zip_code == "53208" and first.assessed == 90000.0


def test_a_missing_absentee_list_never_stops_the_run_but_a_refusal_does(mod):
    class NoList(FakeFx):
        def rows(self, key):
            if key == "absentee":
                raise RuntimeError("network down")
            yield from super().rows(key)

    base = pipeline_fixture()
    res = mod.build(NoList(base.data["mprop"], base.data["vacant"], base.data["delinquent"]), mod.Config(today=TODAY))
    assert res["kept"] == 3 and not any(t.city_absentee_list for t in res["targets"])

    class Blocked(FakeFx):
        def rows(self, key):
            if key == "absentee":
                raise mod.Refused("403")
            yield from super().rows(key)

    with pytest.raises(mod.Refused):
        mod.build(Blocked(base.data["mprop"], base.data["vacant"], base.data["delinquent"]), mod.Config(today=TODAY))


def test_portfolio_counts_every_parcel_the_entity_owns_and_package_deeds_lose_their_price(mod):
    rows = [mrow("0000000001", OWNER_NAME_1="ALPHA HOMES LLC", CONVEY_FEE="900.00", CONVEY_DATE="2021-07-21 00:00:00"),
            mrow("0000000002", OWNER_NAME_1="ALPHA HOMES, LLC", CONVEY_FEE="900.00", CONVEY_DATE="2021-07-21 00:00:00", LAND_USE="8880", NR_UNITS="0"),      # a lot: counted, not a target
            mrow("0000000003", OWNER_NAME_1="ALPHA HOMES LLC", CONVEY_FEE="45.00", CONVEY_DATE="2019-01-02 00:00:00"),
            mrow("0000000004", OWNER_NAME_1="BRAVO LLC", CONVEY_FEE="60.00", CONVEY_DATE="2019-01-02 00:00:00")]
    fx = FakeFx(rows, [vrow(r["TAXKEY"]) for r in rows])
    res = {t.taxkey: t for t in mod.build(fx, mod.Config(today=TODAY))["targets"]}
    assert res["0000000001"].portfolio == 3 and res["0000000004"].portfolio == 1
    assert res["0000000001"].bulk_deed == 2 and res["0000000001"].implied_price == 0
    assert res["0000000003"].implied_price == 15000.0 and res["0000000003"].bulk_deed == 0
    assert "package deed" in mod.sale_text(res["0000000001"]) and "~$15,000" in mod.sale_text(res["0000000003"])


def many_rows(n):
    rows = [mrow(f"{i:010d}", OWNER_NAME_1=f"QUAIL {i} HOLDINGS LLC", HOUSE_NR_LO=str(100 + i), HOUSE_NR_HI=str(100 + i), OWNER_NAME_2="C/O SAMPLE ZEBRA J") for i in range(1, n + 1)]
    return FakeFx(rows, [vrow(r["TAXKEY"]) for r in rows])


def test_top_n_table_prints_entities_never_individuals_or_street_mailing_addresses(mod):
    res = mod.build(many_rows(30), mod.Config(today=TODAY))
    out = mod.render_table(res["targets"], 25)
    assert len([ln for ln in out.splitlines() if re.match(r"^ ?\d{1,2} +\d+  ", ln)]) == 25
    assert "Quail 1 Holdings LLC" in out and "Austin, TX" in out
    assert "ZEBRA J" not in out.upper() and "9 SAMPLE RD" not in out.upper() and "C/O" not in out.upper()
    assert out.splitlines()[0].split()[:2] == ["#", "PTS"]


def test_lot_table_and_display_owner_withhold_non_entities(mod):
    t = mod.Target(taxkey="1", address="1 A St", zip_code="53206", owner_name="SAMPLE ZEBRA J", owner_kind="INDIVIDUAL")
    assert mod.display_owner(t) == "INDIVIDUAL" and "ZEBRA" not in mod.render_lot_table([t])
    assert mod.display_owner(mod.Target(taxkey="2", address="", zip_code="", owner_name="QUAIL HOMES LLC", owner_kind="ENTITY")) == "Quail Homes LLC"


def test_csv_is_chmod_600_and_holds_the_full_local_fields(mod, tmp_path):
    res = mod.build(many_rows(3), mod.Config(today=TODAY))
    path = mod.write_csv(res["targets"] + res["lot_value_only"], tmp_path / "sub" / "targets.csv")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    rows = list(csv.DictReader(path.open()))
    assert [r["rank"] for r in rows] == ["1", "2", "3"] and list(rows[0]) == mod.CSV_COLUMNS
    assert rows[0]["mailing_address"].startswith("9 SAMPLE RD") and rows[0]["owner_name_2"] == "C/O SAMPLE ZEBRA J" and rows[0]["taxkey"] == "0000000001"
    assert rows[0]["track"] == "REHAB_OR_RESELL" and "vacant building" in rows[0]["reasons"]


# -- robots.txt and access rules ---------------------------------------------------------------------------------------------------
def test_robots_rules_match_the_real_file_shape(mod):
    rules = mod.parse_robots(ROBOTS)
    assert rules.crawl_delay == 10.0                                            # the Crawl-delay sits in the second `*` group
    assert not rules.allowed("/api/3/action/datastore_search") and not rules.allowed("/api/3/action/datastore_search_sql")
    assert not rules.allowed("/datastore/dump/abc") and not rules.allowed("/dataset/activity/mprop") and not rules.allowed("/x.php")
    assert rules.allowed("/dataset/mprop/resource/0a2c7f31-cd15-4151-8222-09dd57d5f16d/download") and rules.allowed("/robots.txt")
    assert not mod.parse_robots("User-agent: *\nDisallow: /\n").allowed("/anything")
    assert mod.parse_robots("User-agent: *\nDisallow: /dataset/\nAllow: /dataset/mprop/\n").allowed("/dataset/mprop/x")
    assert mod.parse_robots("User-agent: Other\nDisallow: /\n").allowed("/anything")


class Resp:
    def __init__(self, status=200, text="", headers=None, chunks=()):
        self.status_code, self.text, self.headers, self._chunks = status, text, headers or {}, chunks

    def iter_content(self, n):
        yield from self._chunks

    def close(self):
        pass


class FakeSession:
    """Stands in for core.http.PoliteSession: .get for the small requests, .session.get for the streamed file."""

    def __init__(self, mod, routes, stream=None):
        self.mod, self.routes, self.stream, self.calls, self.min_interval = mod, routes, stream, [], 1.5
        self.session = self
        self.timeout = 5

    def _throttle(self, host):
        pass

    def get(self, url, cache=True, allow_redirects=True, **kw):
        from core.http import FetchError
        self.calls.append(url)
        resp = self.routes.get(url.replace(self.mod.BASE, "")) or Resp(404)
        if resp.status_code >= 400:
            raise FetchError(f"GET {url} -> HTTP {resp.status_code}", resp.status_code)
        return resp

    def stream_get(self, url, **kw):
        self.calls.append(url)
        return self.stream


S3 = "https://s3.amazonaws.com:443/bucket/resources/x/mprop.csv?sig=1"
MPROP_ROUTE = "/dataset/mprop/resource/0a2c7f31-cd15-4151-8222-09dd57d5f16d/download"


def fetcher(mod, tmp_path, routes, stream=None):
    sess = FakeSession(mod, routes, stream)
    sess.session = type("S", (), {"get": staticmethod(lambda url, **kw: sess.stream_get(url, **kw))})()
    return mod.Fetcher(session=sess, cache_dir=tmp_path), sess


def test_robots_disallow_stops_before_any_data_request(mod, tmp_path):
    fx, sess = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS)})
    with pytest.raises(mod.Disallowed):
        fx.guard("/api/3/action/datastore_search")
    with pytest.raises(mod.Disallowed):
        fx.guard("/datastore/dump/abc")
    assert sess.min_interval == 10.0 and sess.calls == [mod.BASE + "/robots.txt"]
    rep = fx.access_report()
    assert rep["datastore_api_allowed"] is False and all(rep["downloads"].values())
    # a site that closes the download route to us is never fetched
    closed = ROBOTS.replace("Disallow: /contact", "Disallow: /dataset/mprop/")
    fx2, sess2 = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, closed)})
    with pytest.raises(mod.Disallowed):
        fx2.download("mprop")
    assert sess2.calls == [mod.BASE + "/robots.txt"]


@pytest.mark.parametrize("routes", [{}, {"/robots.txt": Resp(500)}, {"/robots.txt": Resp(200, "   ")}])
def test_unreadable_robots_fails_closed(mod, tmp_path, routes):
    fx, sess = fetcher(mod, tmp_path, routes)
    with pytest.raises(mod.Refused):
        fx.download("mprop")
    assert sess.calls == [mod.BASE + "/robots.txt"]


def test_a_403_on_the_download_route_raises_refused_and_stops(mod, tmp_path):
    fx, sess = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS), MPROP_ROUTE: Resp(403)})
    with pytest.raises(mod.Refused):
        fx.download("mprop")
    with pytest.raises(mod.Refused):
        list(mod.Fetcher.rows(fx, "mprop"))
    # a Refused out of build() is the same exception the CLI turns into exit code 3
    fx.session.routes["/dataset/accelavacantbuilding/resource/46dca88b-fec0-48f1-bda6-7296249ea61f/download"] = Resp(403)
    with pytest.raises(mod.eng.Refused):
        mod.build(fx, mod.Config(today=TODAY))


def test_a_429_or_401_on_the_file_itself_stops_the_run(mod, tmp_path):
    for code in (401, 403, 429):
        fx, _ = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS), MPROP_ROUTE: Resp(302, headers={"Location": S3})}, Resp(code))
        with pytest.raises(mod.Refused):
            fx.download("mprop")
        assert not (tmp_path / "mprop.csv").exists()


def test_a_challenge_page_or_a_foreign_redirect_is_refused_never_worked_around(mod, tmp_path):
    fx, _ = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS), MPROP_ROUTE: Resp(302, headers={"Location": S3})}, Resp(200, chunks=[b"<html>Turnstile verification required"]))
    with pytest.raises(mod.Refused):
        fx.download("mprop")
    assert not (tmp_path / "mprop.csv").exists() and not list(tmp_path.glob("*.part"))
    fx2, sess2 = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS), MPROP_ROUTE: Resp(302, headers={"Location": "https://evil.example.com/x.csv"})})
    with pytest.raises(mod.Refused):
        fx2.download("mprop")
    assert sess2.calls == [mod.BASE + "/robots.txt", mod.BASE + MPROP_ROUTE]
    fx3, _ = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS), MPROP_ROUTE: Resp(200, "<html>")})        # a 200 page instead of a redirect
    with pytest.raises(mod.Refused):
        fx3.download("mprop")


def test_download_writes_a_private_cached_file_and_reads_it_back(mod, tmp_path):
    body = [b'"TAXKEY","OWNER_NAME_1"\r\n', b'"0000000001","QUAIL HOMES LLC"\r\n']
    fx, sess = fetcher(mod, tmp_path, {"/robots.txt": Resp(200, ROBOTS), MPROP_ROUTE: Resp(302, headers={"Location": S3})}, Resp(200, chunks=body))
    rows = list(fx.rows("mprop"))
    assert rows == [{"TAXKEY": "0000000001", "OWNER_NAME_1": "QUAIL HOMES LLC"}]
    assert stat.S_IMODE((tmp_path / "mprop.csv").stat().st_mode) == 0o600
    assert fx.requests == 3 and fx.downloaded["mprop"] > 0                                  # robots + redirect + file
    n = len(sess.calls)
    assert list(fx.rows("mprop")) == rows and len(sess.calls) == n                          # second read: 12-hour file cache, no request


def test_xlsx_reader_maps_headers_and_skips_blank_columns(mod, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Levy Year", "Tax Key #", "Owner's Name", None, "Total Tax Principal"])
    ws.append([2025, "0030131000", "QUAIL HOMES LLC", None, 25909.88])
    wb.save(tmp_path / "d.xlsx")
    assert list(mod.read_xlsx(tmp_path / "d.xlsx")) == [{"Levy Year": 2025, "Tax Key #": "0030131000", "Owner's Name": "QUAIL HOMES LLC", "Total Tax Principal": 25909.88}]


# -- the CLI ---------------------------------------------------------------------------------------------------------------------
def test_cli_run_writes_the_csv_and_prints_the_table(mod, tmp_path, monkeypatch, capsys):
    class CliFx(FakeFx):
        def __init__(self, cache_hours=12.0):
            base = many_rows(4)
            super().__init__(base.data["mprop"], base.data["vacant"])

        def access_report(self):
            return {"crawl_delay": 10.0, "datastore_api_allowed": False, "datastore_dump_allowed": False, "downloads": {"mprop": True}}

    monkeypatch.setattr(mod, "Fetcher", CliFx)
    out_csv = tmp_path / "t.csv"
    assert mod.main(["--run", "--top", "3", "--csv", str(out_csv)]) == 0
    out = capsys.readouterr().out
    assert "Quail 1 Holdings LLC" in out and "Wis. Stat. 710.13" in out and "dropped:" in out
    assert stat.S_IMODE(out_csv.stat().st_mode) == 0o600
    assert len([ln for ln in out.splitlines() if re.match(r"^ ?\d{1,2} +\d+  ", ln)]) == 3


def test_cli_exits_3_on_a_refusal(mod, tmp_path, monkeypatch, capsys):
    class Refusing:
        def __init__(self, cache_hours=12.0):
            pass

        def access_report(self):
            raise mod.Refused("robots.txt unreadable; failing closed")

    monkeypatch.setattr(mod, "Fetcher", Refusing)
    assert mod.main(["--run", "--csv", str(tmp_path / "t.csv")]) == 3
    assert "STOPPED" in capsys.readouterr().err and not (tmp_path / "t.csv").exists()


# -- read-only guarantee ---------------------------------------------------------------------------------------------------------
def test_module_is_read_only_and_sends_nothing(mod):
    src = Path(mod.__file__).read_text()
    for banned in ("smtplib", "send_message", "sendmail", "imaplib", ".post(", ".put(", ".delete(", ".patch(", "requests.post", "os.system", "subprocess", "webbrowser"):
        assert banned not in src, banned
    code = src.split('"""', 2)[2]                                                     # everything after the module docstring
    assert "datastore_search_sql" not in code and code.count("/api/") == 1             # the one /api/ path in code is the robots probe constant
    for placeholder in ('get("RAZE_STATUS")', 'get("TAX_DELQ")', 'get("BI_VIOL")'):    # the public file's placeholder columns are never read
        assert placeholder not in code
    assert mod.API_PROBE_PATH == "/api/3/action/datastore_search"
    assert "turnstile" in src.lower()                                                  # the challenge page is detected, never solved
    assert mod.GENERIC_UA == "milwaukee-opendata-research/1.0 (public records research)"


def test_every_download_route_is_allowed_by_the_published_robots_and_the_api_is_not(mod):
    rules = mod.parse_robots(ROBOTS)
    for key, (slug, rid, ext) in mod.RESOURCES.items():
        assert rules.allowed(f"/dataset/{slug}/resource/{rid}/download"), key
    assert not rules.allowed(mod.API_PROBE_PATH)
