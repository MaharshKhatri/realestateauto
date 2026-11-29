"""Cleveland absentee-entity distress engine (scripts/cleveland_distress_engine.py): owner / mailing classification, violation + condemnation aggregation, the
100-point score, the join, robots.txt handling and the access rules, against small saved fixtures with invented owners and streets
(tests/fixtures/cleveland/). Nothing here touches the network."""
from __future__ import annotations

import csv
import importlib
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures" / "cleveland"


@pytest.fixture()
def ce():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import cleveland_distress_engine as mod
        return importlib.reload(mod)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def load(name):
    return json.loads((FIX / f"{name}.json").read_text())


class FakeFetcher:
    """The three layers from the saved fixtures. Understands the group-by count (ZIP liquidity) and the three plain pulls; records every call."""
    def __init__(self, ce, robots="ok"):
        self.data = {"parcels": load("parcels"), "violations": load("violations"), "condemnations": load("condemnations")}
        self.zip_counts = load("zip_counts")
        self.requests = 0
        self.calls: list[tuple[str, dict]] = []
        self.robots_note = "fake host: robots.txt read, paths allowed"

    def query(self, layer, params, *, max_rows=None, page=1000):
        self.requests += 1
        self.calls.append((layer, dict(params)))
        if "outStatistics" in params:
            assert "last_transfer_date >= DATE" in params["where"] and "BETWEEN 5000 AND 200000" in params["where"]
            return [dict(r) for r in self.zip_counts]
        return [dict(r) for r in self.data[layer]]


# -- owner and mailing classification ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,kind", [
    ("QUAGGA HOLDINGS LLC", "ENTITY"), ("Sample Rentals, L.L.C.", "ENTITY"), ("ZEBRA REAL ESTATE INC", "ENTITY"), ("CONDEMNED ONLY PARTNERS LP", "ENTITY"),
    ("CITY OF CLEVELAND", "GOV"), ("CUYAHOGA COUNTY LAND REUTILIZATION CORP", "GOV"), ("CUYAHOGA LAND BANK", "GOV"), ("CMHA", "GOV"), ("STATE OF OHIO", "GOV"),
    ("SECRETARY OF HOUSING AND URBAN DEVELOPMENT", "GOV"), ("FEDERAL NATIONAL MORTGAGE ASSOCIATION", "LENDER"), ("SAMPLE BANK NA", "LENDER"),
    ("SAMPLE CHURCH INC", "NONPROFIT"), ("SAMPLE COMMUNITY DEVELOPMENT CORP", "NONPROFIT"),
    ("SAMPLE FAMILY REVOCABLE TRUST", "ESTATE"), ("ESTATE OF PAT EXAMPLE", "ESTATE"), ("SAMPLE ZEBRA J", "INDIVIDUAL"), ("", "UNKNOWN"), (None, "UNKNOWN"),
])
def test_owner_kind(ce, name, kind):
    assert ce.owner_kind(name) == kind


def test_a_cuyahoga_or_cleveland_named_company_is_not_government(ce):
    assert ce.owner_kind("CUYAHOGA VALLEY HOMES LLC") == "ENTITY"
    assert ce.owner_kind("CLEVELAND HOUSING SOLUTIONS LLC") == "ENTITY"
    assert ce.owner_kind("ACME LAND BANK HOLDINGS LLC") == "GOV"               # a "land bank" name is never ours to approach, even with LLC on the end


@pytest.mark.parametrize("p,kind", [
    ({"mail_state": "AZ", "mail_city": "Phoenix", "mail_addr_street": "5 A St", "par_addr_all": "100 Test St, CLEVELAND, OH, 44105"}, "OUT_OF_STATE"),
    ({"mail_state": "TN", "mail_city": "CLEVELAND", "mail_addr_street": "5 A St", "par_addr_all": "100 Test St, CLEVELAND, OH"}, "OUT_OF_STATE"),       # Cleveland, TN
    ({"mail_state": "ON", "mail_city": "Toronto", "mail_country": "CANADA", "par_addr_all": "100 Test St, CLEVELAND, OH"}, "OUT_OF_STATE"),
    ({"mail_state": "OH", "mail_city": "Solon", "mail_addr_street": "5 A St", "par_addr_all": "100 Test St, CLEVELAND, OH"}, "OH_ABSENTEE"),
    ({"mail_state": "OH", "mail_city": "Cleveland Heights", "mail_addr_street": "5 A St", "par_addr_all": "100 Test St, CLEVELAND, OH"}, "OH_ABSENTEE"),
    ({"mail_state": "OH", "mail_city": "CLEVELAND ", "mail_addr_street": "5 A St", "par_addr_all": "100 Test St, CLEVELAND, OH"}, "LOCAL"),
    ({"mail_state": "OH", "mail_city": "Cleveland", "mail_addr_street": "100 TEST STREET", "par_addr_all": "100 Test St, CLEVELAND, OH"}, "AT_PROPERTY"),
    ({"mail_state": None, "mail_city": None, "mail_addr_street": None, "par_addr_all": "100 Test St, CLEVELAND, OH"}, "UNKNOWN"),
])
def test_mailing_class(ce, p, kind):
    assert ce.mailing_class(p)[0] == kind


def test_parcel_numbers_and_dates(ce):
    assert ce.pin("6000011") == "06000011" and ce.pin(" 12345678 ") == "12345678" and ce.pin("00000000") == "" and ce.pin(None) == "" and ce.pin("") == ""
    assert ce.epoch_date(1795582800000) == "2026-11-25" and ce.epoch_date(None) == "" and ce.epoch_date(0) == "" and ce.epoch_date("2025-03-14T00:00:00") == "2025-03-14"


# -- violations and condemnations --------------------------------------------------------------------------------------------------
def test_open_violations_are_aggregated_per_parcel_split_admin_from_condition_and_deduped(ce):
    ev = ce.aggregate_violations(load("violations"))
    a = ev["90000001"]
    assert (a.open_total, a.open_condition, a.open_admin) == (4, 4, 0)                  # V1, V2, V3 (once), V4; the closed V5 and the repeated V3 do not count
    assert a.condemned and a.condemn_source == "open violation: Condemnation - Main Structure" and a.oldest_open == "2025-01-09"
    b = ev["90000002"]
    assert (b.open_total, b.open_condition, b.open_admin) == (2, 1, 1) and not b.condemned
    assert ev["90000007"].open_admin == 1 and ev["90000007"].open_condition == 0
    assert "06000011" in ev and "6000011" not in ev                                      # the unpadded number joins to the padded parcelpin
    assert not ev["90000013"].condemned                                                   # a garage condemnation is a violation, not a main-structure condemnation
    assert ev["90000017"].condemned and ev["90000017"].condemn_source.endswith("Vacate")
    assert "" not in ev and None not in ev and len(ev) == 9                               # the all-zero and empty parcel numbers are skipped


def test_active_condemnations_merge_into_the_evidence_and_skip_the_placeholder_parcel(ce):
    ev = ce.aggregate_violations(load("violations"))
    used = ce.merge_condemnations(ev, load("condemnations"))
    assert used == 2                                                                      # the all-zero parcel and the Active_Condemnation = No row are skipped
    assert ev["90000013"].condemned and ev["90000013"].condemn_source == "Current_Condemnations" and ev["90000013"].condemn_date == "2026-08-20"
    assert ev["90000001"].condemn_source == "Current_Condemnations"                       # the layer row is the source of record when both exist


# -- scoring: 20 condemnation + 20 violations + 20 tax + 20 absentee + 10 entity + 10 liquid ZIP = 100 ------------------------------------
def tgt(ce, **over):
    base = dict(parcel_pin="1", address="1 A St", zip_code="44199", owner_kind="INDIVIDUAL", mailing_kind="LOCAL")
    base.update(over)
    return ce.Target(**base)


def test_every_component_scores_its_points_and_the_maximum_is_one_hundred(ce):
    assert sum(ce.POINTS.values()) == 100
    assert ce.score(tgt(ce)).score == 0
    assert ce.score(tgt(ce, condemned=True, condemn_source="x")).score == 20
    assert ce.score(tgt(ce, open_condition=1)).score == 12 and ce.score(tgt(ce, open_condition=2)).score == 12
    assert ce.score(tgt(ce, open_condition=3)).score == 20 and ce.score(tgt(ce, open_condition=40)).score == 20
    assert ce.score(tgt(ce, open_admin=5)).score == 5                                     # paperwork-only violations
    assert ce.score(tgt(ce, open_condition=1, open_admin=5)).score == 12
    assert ce.score(tgt(ce, tax_owed=0.01)).score == 12 and ce.score(tgt(ce, tax_owed=2999.99)).score == 12
    assert ce.score(tgt(ce, tax_owed=3000.0)).score == 20 and ce.score(tgt(ce, tax_owed=0.0, tax_flags="tax foreclosure")).score == 20
    assert ce.score(tgt(ce, mailing_kind="OUT_OF_STATE")).score == 20 and ce.score(tgt(ce, mailing_kind="OH_ABSENTEE")).score == 12
    assert ce.score(tgt(ce, mailing_kind="AT_PROPERTY")).score == 0
    assert ce.score(tgt(ce, owner_kind="ENTITY")).score == 5 and ce.score(tgt(ce, owner_kind="ENTITY", portfolio=2)).score == 5
    assert ce.score(tgt(ce, owner_kind="ENTITY", portfolio=3)).score == 10
    assert ce.score(tgt(ce, zip_code="44105"), ["44105"]).score == 10 and ce.score(tgt(ce, zip_code="44105"), ["44120"]).score == 0
    top = ce.score(tgt(ce, condemned=True, condemn_source="x", open_condition=9, tax_owed=9000.0, mailing_kind="OUT_OF_STATE", owner_kind="ENTITY", portfolio=9, zip_code="44105"), ["44105"])
    assert top.score == 100 and len(top.reasons) == 7


# -- eligibility ---------------------------------------------------------------------------------------------------------------------
def test_only_improved_one_to_three_family_company_parcels_are_eligible(ce):
    rows = {r["parcelpin"]: r for r in load("parcels")}
    assert ce.eligible_parcel(rows["90000001"])[0] is True and ce.eligible_parcel(rows["90000017"])[0] is True
    assert ce.eligible_parcel(rows["90000009"])[0] is False                                # vacant land
    assert ce.eligible_parcel(rows["90000010"]) == (False, "city / land bank flag")
    assert ce.eligible_parcel(rows["90000004"])[1] == "owner is gov" and ce.eligible_parcel(rows["90000011"])[1] == "owner is lender"
    assert ce.eligible_parcel(rows["90000012"])[1] == "owner is nonprofit" and ce.eligible_parcel(rows["90000008"])[1].startswith("owner is estate")
    why = ce.eligible_parcel(rows["90000016"])[1]
    assert why.startswith("owner is individual") and "flagged corporate by the City" in why
    assert ce.eligible_parcel({**rows["90000001"], "property_class": "C"})[0] is False
    assert ce.eligible_parcel({**rows["90000001"], "tax_luc_description": "RESIDENTIAL CONDO"})[0] is False


# -- the whole join ------------------------------------------------------------------------------------------------------------------
def test_the_join_filters_scores_and_ranks(ce):
    res = ce.build(FakeFetcher(ce), ce.Config(liquid_since="2024-11-29"))
    got = [(t.parcel_pin, t.score) for t in res["targets"]]
    assert got == [("90000001", 100), ("90000017", 87), ("90000013", 67), ("90000002", 51), ("06000011", 44), ("90000007", 30)], got
    by = {t.parcel_pin: t for t in res["targets"]}
    assert by["90000001"].condemned and by["90000001"].open_condition == 4 and by["90000001"].tax_owed == 5200.0 and by["90000001"].portfolio == 6
    assert by["90000013"].mailing_kind == "OUT_OF_STATE" and by["90000013"].mailing_label == "Toronto, Canada" and by["90000013"].condemned
    assert by["90000007"].mailing_label == "Cleveland, TN" and by["90000007"].open_condition == 0 and by["90000007"].open_admin == 1
    assert by["90000017"].tax_flags == "tax foreclosure, tax certificate sold" and by["90000017"].tax_owed == 0.0 and by["90000017"].condemned
    assert by["06000011"].mailing_kind == "OH_ABSENTEE" and by["06000011"].open_condition == 1
    assert res["liquid_zips"] == ["44105", "44120", "44128", "44102"]                      # 44110 has 99 purchases: under the 100 floor
    d = res["dropped"]
    assert d["owner is individual"] == 2 and d["owner is gov"] == 1 and d["owner is lender"] == 1 and d["owner is nonprofit"] == 1 and d["owner is estate"] == 1
    assert d["city / land bank flag"] == 1 and d["not 1-3 family residential"] == 1 and "not improved" not in d
    assert d["owner mails from Cleveland / the property / nowhere (LOCAL)"] == 1 and d["owner mails from Cleveland / the property / nowhere (AT_PROPERTY)"] == 1
    assert d["no distress evidence (no violation, condemnation or tax delinquency)"] == 1
    assert res["violation_rows"] == 19 and res["condemnation_rows"] == 4 and res["parcels_pulled"] == 17 and res["outofstate_flag_mismatch"] == 0
    for gone in ("90000003", "90000004", "90000005", "90000006", "90000008", "90000009", "90000010", "90000011", "90000012", "90000014", "90000016"):
        assert gone not in by, gone


def test_a_parcel_with_no_distress_evidence_is_never_ranked_however_absentee_it_is(ce):
    res = ce.build(FakeFetcher(ce), ce.Config(liquid_zips=("44105",)))
    assert "90000006" not in {t.parcel_pin for t in res["targets"]}
    assert all(ce.distress_evidence(t) for t in res["targets"])


def test_the_pipeline_asks_only_for_explicit_fields_and_the_three_documented_layers(ce):
    fx = FakeFetcher(ce)
    ce.build(fx, ce.Config(liquid_since="2024-11-29"))
    layers = [layer for layer, _ in fx.calls]
    assert layers == ["parcels", "parcels", "violations", "condemnations"]
    for layer, params in fx.calls:
        if "outStatistics" in params:
            continue
        assert params["outFields"] != "*" and "*" not in params["outFields"]
    pulled = fx.calls[1][1]["outFields"].split(",")
    for forbidden in ("grantor", "grantee", "second_owner", "legal_description", "mail_geocode_addr_all"):
        assert forbidden not in pulled, forbidden
    assert set(ce.PARCEL_FIELDS.split(",")) == set(pulled) and "parcel_owner" in pulled and "mail_addr_street" in pulled
    assert "ACTIVE_VIOLATION='Yes'" == fx.calls[2][1]["where"] and "Active_Condemnation='Yes'" == fx.calls[3][1]["where"]
    assert fx.calls[1][1]["where"].startswith("property_class='R' AND tax_luc_description IN ('1-FAMILY PLATTED LOT'")


def test_measure_liquid_zips_ranks_by_company_purchases_and_applies_the_floor(ce):
    zips, counts = ce.measure_liquid_zips(FakeFetcher(ce), "2024-11-29")
    assert zips == ["44105", "44120", "44128", "44102"] and counts["44110"] == 99
    zips2, _ = ce.measure_liquid_zips(FakeFetcher(ce), "2024-11-29", n=2)
    assert zips2 == ["44105", "44120"]


# -- output hygiene ------------------------------------------------------------------------------------------------------------------
def test_company_names_print_but_no_individual_name_and_no_mailing_street(ce):
    res = ce.build(FakeFetcher(ce), ce.Config(liquid_since="2024-11-29"))
    text = ce.render_table(res["targets"], 25)
    assert "Quagga Holdings Llc" in text and "Zebra Real Estate Inc" in text and "Phoenix, AZ" in text and "Toronto, Canada" in text
    assert "SAMPLE ZEBRA" not in text.upper() and "55 FAR RD" not in text.upper() and "FAR RD" not in text.upper()
    assert "100 Sample Ave, Cleveland 44105" in text and "CONDEMNED" in text and "tax owed $5,200" in text and "tax foreclosure" in text
    assert text.splitlines()[0].startswith(" 1. 100 pts")
    assert ce.render_table(res["targets"], 2).count("\n") == 5                              # 3 lines a target, 2 targets
    for t in res["targets"]:
        assert t.owner_kind == "ENTITY"                                                       # nothing but companies is ever ranked, so nothing else can be printed


def test_the_local_csv_keeps_the_owner_and_mailing_street_is_owner_only_readable_and_ignores_itself(ce, tmp_path):
    res = ce.build(FakeFetcher(ce), ce.Config(liquid_since="2024-11-29"))
    path = ce.write_csv(res["targets"], tmp_path / "cleveland" / "t.csv")
    rows = list(csv.DictReader(path.open()))
    by = {r["parcel_pin"]: r for r in rows}
    assert by["90000001"]["owner_name"] == "QUAGGA HOLDINGS LLC" and by["90000001"]["mailing_street"] == "55 Far Rd" and by["90000001"]["rank"] == "1"
    assert by["90000001"]["condemned"] == "1" and by["90000001"]["tax_owed"] == "5200.0" and by["90000007"]["mailing_state"] == "TN"
    assert {"parcel_pin", "address", "zip", "owner_name", "mailing_city", "open_violations", "lifetime_violations", "tax_owed", "last_sale_price", "reasons"} <= set(rows[0])
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert (tmp_path / "cleveland" / ".gitignore").read_text().strip().splitlines()[-1] == "*"


def test_a_package_deed_price_is_never_printed_as_the_parcels_own_price(ce):
    assert ce.package_price(4315716.0, 152000.0) and not ce.package_price(35000.0, 86100.0) and not ce.package_price(300000.0, 150000.0)
    assert not ce.package_price(None, 100.0) and not ce.package_price(900000.0, None)
    t = tgt(ce, owner_kind="ENTITY", owner_name="BULK BUYER LLC", mailing_kind="OUT_OF_STATE", mailing_label="Dover, DE", open_total=1, open_condition=1,
            market_value=152000.0, last_sale_price=4315716.0, last_sale_date="2026-04-27")
    text = ce.render_table([ce.score(t)], 5)
    assert "package deed" in text and "4,315,716" not in text and "2026-04-27" in text


def test_the_default_output_folder_is_data_cleveland(ce):
    assert ce.OUT_DIR == ROOT / "data" / "cleveland"


def test_the_fixtures_hold_only_invented_names_and_streets():
    text = " ".join((FIX / f"{n}.json").read_text() for n in ("parcels", "violations", "condemnations", "zip_counts")).upper()
    for streetish in re.findall(r"\b\d{2,4} [A-Z]+ (?:AVE|ST|CT|RD)\b", text):
        assert any(w in streetish for w in ("SAMPLE", "EXAMPLE", "QUINN", "FAR RD")), streetish
    assert "SUPERIOR" not in text and "AMBASSADOR" not in text


# -- robots.txt and the access rules -------------------------------------------------------------------------------------------------
PATHS = ["/dty2kHktVXHrqO8i/arcgis/rest/services/Complaint_Violation_Notices/FeatureServer/0/query"]


def test_robots_verdicts_follow_rfc_9309_and_fail_closed(ce):
    assert ce.robots_verdict(200, "User-agent: *\nCrawl-delay: 60\nDisallow: /sites/\n", PATHS) == (True, "robots.txt read, paths allowed (Crawl-delay 60)")
    ok, note = ce.robots_verdict(200, "User-agent: *\nDisallow: /dty2kHktVXHrqO8i/\n", PATHS)
    assert not ok and "disallows" in note
    ok, note = ce.robots_verdict(403, "Invalid URL", PATHS)
    assert ok and "HTTP 403" in note and "RFC 9309" in note
    ok, note = ce.robots_verdict(403, "Invalid URL", PATHS, strict=True)
    assert not ok and "--strict-robots" in note
    for status in (500, 503, None):
        ok, note = ce.robots_verdict(status, "", PATHS)
        assert not ok and "fail closed" in note


class RobotsSession:
    def __init__(self, status, body=""):
        self.status, self.body, self.urls, self.cache_flags = status, body, [], []
        self.session = type("S", (), {"headers": {"User-Agent": "NJWholesaleResearch/0.1 (operator@example.com)"}})()

    def get(self, url, **kw):
        from core.http import FetchError
        self.urls.append(url)
        self.cache_flags.append(kw.get("cache"))
        if self.status >= 400:
            raise FetchError("x", self.status)
        return type("R", (), {"status_code": self.status, "text": self.body})()


def test_check_robots_reads_the_host_uncached_and_honors_a_disallow(ce):
    sess = RobotsSession(200, "User-agent: *\nDisallow: /dty2kHktVXHrqO8i/arcgis/rest/services/Current_Condemnations/\n")
    with pytest.raises(ce.Refused):
        ce.Fetcher(session=sess).check_robots()
    assert sess.urls == ["https://services3.arcgis.com/robots.txt"] and sess.cache_flags == [False]
    assert "robots.txt" in ce.Fetcher(session=RobotsSession(404)).check_robots()
    with pytest.raises(ce.Refused):
        ce.Fetcher(session=RobotsSession(403), strict_robots=True).check_robots()
    with pytest.raises(ce.Refused):
        ce.Fetcher(session=RobotsSession(503)).check_robots()


def test_requests_use_a_generic_user_agent_and_never_the_portal_host(ce):
    class Sess:
        def __init__(self):
            self.session = type("S", (), {"headers": {"User-Agent": "NJWholesaleResearch/0.1 (public-records research; operator@example.com)"}})()
            self.urls = []

        def post(self, url, data=None, **kw):
            self.urls.append(url)
            return type("R", (), {"json": lambda self_: {"features": [], "exceededTransferLimit": False}})()
    sess = Sess()
    fx = ce.Fetcher(session=sess)
    fx.query("parcels", {"where": "1=1"})
    fx.query("violations", {"where": "1=1"})
    fx.query("condemnations", {"where": "1=1"})
    assert [u.split("/rest/services/")[1] for u in sess.urls] == ["Parcel_Analytics_(PUBLIC_DRAFT_)/FeatureServer/0/query", "Complaint_Violation_Notices/FeatureServer/0/query",
                                                                  "Current_Condemnations/FeatureServer/0/query"]
    assert all(u.startswith("https://services3.arcgis.com/dty2kHktVXHrqO8i/arcgis/rest/services/") for u in sess.urls)
    assert "clevelandohio.gov" not in " ".join(sess.urls) and "@" not in ce.GENERIC_UA
    real = ce.Fetcher(cache_hours=0)
    assert real.session.session.headers["User-Agent"] == ce.GENERIC_UA                       # the engine's own PoliteSession, never the operator's contact details


def test_a_refusal_stops_the_run_and_nothing_is_worked_around(ce, monkeypatch, tmp_path):
    from core.http import FetchError

    class Sess:
        def __init__(self):
            self.posts = 0

        def post(self, url, data=None, **kw):
            self.posts += 1
            raise FetchError("blocked", 403)
    sess = Sess()
    fx = ce.Fetcher(session=sess)
    with pytest.raises(ce.Refused):
        fx.query("parcels", {"where": "1=1"})
    assert sess.posts == 1                                                                    # no retry around it
    fx.check_robots = lambda: "fake: ok"
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: fx)
    assert ce.main(["--run", "--csv", str(tmp_path / "x.csv")]) == 3 and not (tmp_path / "x.csv").exists()


def test_a_robots_refusal_stops_before_any_data_request(ce, monkeypatch, tmp_path, capsys):
    sess = RobotsSession(503)
    real = ce.Fetcher(session=sess)
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: real)
    assert ce.main(["--run", "--csv", str(tmp_path / "x.csv")]) == 3
    assert real.requests == 0 and "fail closed" in capsys.readouterr().err and not (tmp_path / "x.csv").exists()


def test_paging_follows_the_exceeded_transfer_limit_flag(ce):
    pages = [{"features": [{"attributes": {"n": i}} for i in range(1000)], "exceededTransferLimit": True},
             {"features": [{"attributes": {"n": i}} for i in range(1000, 1500)], "exceededTransferLimit": False}]

    class Sess:
        def __init__(self):
            self.offsets = []

        def post(self, url, data=None, **kw):
            self.offsets.append(data["resultOffset"])
            page = pages[len(self.offsets) - 1]
            return type("R", (), {"json": lambda self_: page})()
    sess = Sess()
    rows = ce.Fetcher(session=sess).query("violations", {"where": "1=1"})
    assert len(rows) == 1500 and sess.offsets == [0, 1000]


def test_the_cli_prints_the_ranked_table_and_writes_the_csv(ce, monkeypatch, tmp_path, capsys):
    fx = FakeFetcher(ce)
    fx.check_robots = lambda: "fake host: robots.txt read, paths allowed"
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: fx)
    out_csv = tmp_path / "out" / "t.csv"
    assert ce.main(["--run", "--top", "3", "--csv", str(out_csv)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("NOTES:") and "Quagga Holdings Llc" in out and " 3. " in out and " 4. " not in out and "6 ranked absentee-entity targets" in out and str(out_csv) in out
    assert out_csv.exists() and "title search" in out and "SELLER to pay recorded liens" in out
    assert ce.main([]) == 0
