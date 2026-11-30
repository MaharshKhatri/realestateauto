"""Cleveland absentee-entity distress engine (scripts/cleveland_distress_engine.py): owner / mailing classification, violation + condemnation aggregation, the
100-point score, the join, robots.txt handling and the access rules, against small saved fixtures with invented owners and streets
(tests/fixtures/cleveland/). Nothing here touches the network."""
from __future__ import annotations

import csv
import datetime as dt
import importlib
import json
import os
import re
import sys
import time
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


def test_robots_verdicts_are_strict_by_default_and_fail_closed(ce):
    ok, note = ce.robots_verdict(200, "User-agent: *\nCrawl-delay: 60\nDisallow: /sites/\n", PATHS)
    assert ok and "Crawl-delay 60 s honored" in note
    ok, note = ce.robots_verdict(200, "User-agent: *\nDisallow: /dty2kHktVXHrqO8i/\n", PATHS)
    assert not ok and "disallows" in note
    for status in (403, 404, 401, 410):                                                    # strict (the default): no readable robots.txt = nothing is requested
        ok, note = ce.robots_verdict(status, "Invalid URL", PATHS)
        assert not ok and f"HTTP {status}" in note and "strict robots is the default" in note
    for status in (500, 503, None):
        ok, note = ce.robots_verdict(status, "", PATHS)
        assert not ok and ("fail closed" in note) and ("unreadable" in note)


def test_lenient_robots_reads_only_a_4xx_as_no_restrictions(ce):
    ok, note = ce.robots_verdict(403, "Invalid URL", PATHS, strict=False)
    assert ok and "HTTP 403" in note and "RFC 9309" in note
    for status in (500, 503, None):                                                        # a server error or a timeout still refuses, lenient or not
        assert ce.robots_verdict(status, "", PATHS, strict=False)[0] is False
    assert ce.robots_verdict(200, "User-agent: *\nDisallow: /dty2kHktVXHrqO8i/\n", PATHS, strict=False)[0] is False       # and a readable Disallow is obeyed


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
    assert "HTTP 200" in ce.Fetcher(session=RobotsSession(200, "User-agent: *\nDisallow: /sites/\n")).check_robots()


def test_strict_is_the_default_and_refuses_403_404_5xx_and_a_timeout(ce):
    assert ce.Fetcher(session=RobotsSession(200)).strict_robots is True
    for status in (403, 404, 503):
        with pytest.raises(ce.Refused, match="robots.txt"):
            ce.Fetcher(session=RobotsSession(status)).check_robots()

    class Timeout(RobotsSession):
        def get(self, url, **kw):
            raise TimeoutError("read timed out")
    with pytest.raises(ce.Refused, match="timeout / network error"):
        ce.Fetcher(session=Timeout(200)).check_robots()
    with pytest.raises(ce.Refused):                                                        # a timeout refuses even under --lenient-robots
        ce.Fetcher(session=Timeout(200), strict_robots=False).check_robots()
    assert "HTTP 403" in ce.Fetcher(session=RobotsSession(403), strict_robots=False).check_robots()
    assert "HTTP 404" in ce.Fetcher(session=RobotsSession(404), strict_robots=False).check_robots()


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
    fx.check_robots = lambda *a, **k: "fake: ok"
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: fx)
    assert ce.main(["--run", "--source", "arcgis", "--lenient-robots", "--csv", str(tmp_path / "x.csv")]) == 3 and not (tmp_path / "x.csv").exists()


def test_a_robots_refusal_stops_before_any_data_request(ce, monkeypatch, tmp_path, capsys):
    sess = RobotsSession(503)
    real = ce.Fetcher(session=sess)
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: real)
    for argv in (["--run", "--source", "arcgis"], ["--run", "--source", "arcgis", "--lenient-robots"], ["--run"]):       # arcgis strict, arcgis lenient, default bulk
        assert ce.main([*argv, "--csv", str(tmp_path / "x.csv"), "--bulk-dir", str(tmp_path / "empty")]) == 3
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
    fx.check_robots = lambda *a, **k: "fake host: robots.txt read, paths allowed"
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: fx)
    out_csv = tmp_path / "out" / "t.csv"
    assert ce.main(["--run", "--source", "arcgis", "--lenient-robots", "--top", "3", "--csv", str(out_csv)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("NOTES:") and "Quagga Holdings Llc" in out and " 3. " in out and " 4. " not in out and "6 ranked absentee-entity targets" in out and str(out_csv) in out
    assert out_csv.exists() and "title search" in out and "SELLER to pay recorded liens" in out
    assert ce.main([]) == 0


# -- the bulk source (CSV files) ------------------------------------------------------------------------------------------------------
PORTAL_ROBOTS = ("User-agent: *\nCrawl-delay: 60\nDisallow: /sites/\nDisallow: /admin/\nDisallow: /sessions/\nDisallow: /groups/\nDisallow: /people/\n"
                 "Disallow: /workspace/\nSitemap: https://data.example-portal.test/sitemap.xml\n")
FILE_URL = "https://files.example-host.test/org/arcgis/rest/services/Invented_Layer/FeatureServer/0/replicafilescache/Invented_1.csv"


def _csv_text(rows, upper_headers=False):
    """Fixture dicts -> CSV text the way a portal export looks: date columns as 'YYYY/MM/DD HH:MM:SS+00' strings, blanks for None, one unknown extra column."""
    import io
    cols = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)

    def cell(v):
        if v is None:
            return ""
        if isinstance(v, int) and not isinstance(v, bool) and v > 10**11:
            return dt.datetime.fromtimestamp(v / 1000, dt.timezone.utc).strftime("%Y/%m/%d %H:%M:%S+00")
        return str(v)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c.upper() if upper_headers else c for c in cols] + ["Extra_Column_Not_Ours"])
    for r in rows:
        w.writerow([cell(r.get(c)) for c in cols] + ["x"])
    return buf.getvalue()


def write_bulk(directory, ce, *, upper=False):
    directory.mkdir(parents=True, exist_ok=True)
    parcels = load("parcels")
    parcels.append({**parcels[0], "parcelpin": "90000099", "property_class": "E"})            # not class R: never an entity 1-3 family row
    (directory / ce.BULK_FILES["parcels"]).write_text(_csv_text(parcels, upper))
    (directory / ce.BULK_FILES["violations"]).write_text(_csv_text(load("violations"), upper))
    (directory / ce.BULK_FILES["condemnations"]).write_text(_csv_text(load("condemnations"), upper))


class NoNetwork:
    """A session that fails the test on any request: the fresh bulk files must need none."""
    def __init__(self):
        self.session = type("S", (), {"headers": {}})()

    def get(self, *a, **kw):
        raise AssertionError("network used")
    post = get


def test_bulk_csv_files_run_end_to_end_with_no_network_and_match_the_arcgis_result(ce, tmp_path):
    for upper in (False, True):                                                            # header case does not matter
        d = tmp_path / ("up" if upper else "lo")
        write_bulk(d, ce, upper=upper)
        fx = ce.Fetcher(session=NoNetwork())
        src = ce.BulkSource(fx, d)
        src.prepare()
        assert src.used_files == {"parcels": "cached file", "violations": "cached file", "condemnations": "cached file"} and fx.requests == 0
        cfg = ce.Config(liquid_zips=("44105", "44120", "44128", "44102"))
        res = ce.build(src, cfg)
        ref = ce.build(FakeFetcher(ce), cfg)
        assert [(t.parcel_pin, t.score) for t in res["targets"]] == [(t.parcel_pin, t.score) for t in ref["targets"]]
        assert [(t.parcel_pin, t.score) for t in res["targets"]] == [("90000001", 100), ("90000017", 87), ("90000013", 67), ("90000002", 51), ("06000011", 44), ("90000007", 30)]
        by = {t.parcel_pin: t for t in res["targets"]}
        assert by["90000001"].tax_owed == 5200.0 and by["90000001"].portfolio == 6 and by["90000001"].last_sale_date == "2025-03-14" and by["90000001"].year_built == 1920
        assert by["90000013"].mailing_label == "Toronto, Canada" and by["90000017"].tax_flags == "tax foreclosure, tax certificate sold"
        assert res["violation_rows"] == 18 and res["condemnation_rows"] == 3 and res["source"] == "bulk" and res["requests"] == 0
        assert res["parcels_pulled"] == 16                                                 # the class E row and the vacant-land row are filtered out of the parcel list, like the server-side query does


def test_coerce_row_matches_names_case_insensitively_and_types_the_numbers(ce):
    row = ce.coerce_row({"PARCELPIN": "06000011", "Parcel_Owner": "X LLC", "total_res_liv_area": "1,200", "ISCORPORATEOWNER": "1.0", "taxDelinquencyAmount": "",
                         "Last_Transfer_Date": "2025/03/14 00:00:00+00", "nonsense": "drop me", "mail_state": " oh "})
    assert row["parcelpin"] == "06000011" and row["parcel_owner"] == "X LLC" and row["mail_state"] == "oh"
    assert row["total_res_liv_area"] == 1200.0 and row["isCorporateOwner"] == 1 and row["taxDelinquencyAmount"] is None and "nonsense" not in row
    assert row["last_transfer_date"] == "2025/03/14 00:00:00+00"
    assert ce.coerce_row({"PARCEL_NUMBER": "1", "Active_Violation": "Yes"}, "violations") == {"PARCEL_NUMBER": "1", "ACTIVE_VIOLATION": "Yes"}      # per-dataset names: case-only twins stay apart
    assert ce.coerce_row({"PARCEL_NUMBER": "1", "Parcel_Number": "2"}, "condemnations") == {"Parcel_Number": "2"}
    assert ce.epoch_date("2025/03/14 00:00:00+00") == "2025-03-14" and ce.epoch_date("2025-03-14T00:00:00") == "2025-03-14"


def test_bulk_liquid_zips_come_from_the_rows_with_the_same_price_and_window_rules(ce):
    rows = [{"ZIPCTA": "44105", "last_sales_amount": 18000.0, "last_transfer_date": "2025/03/14 00:00:00+00"},
            {"ZIPCTA": "44105", "last_sales_amount": 18000.0, "last_transfer_date": "2023/03/14 00:00:00+00"},       # before the window
            {"ZIPCTA": "44105", "last_sales_amount": 1.0, "last_transfer_date": "2025/03/14 00:00:00+00"},           # a $1 family deed
            {"ZIPCTA": "44105", "last_sales_amount": 900000.0, "last_transfer_date": "2025/03/14 00:00:00+00"},      # above the band
            {"ZIPCTA": "44120", "last_sales_amount": 50000.0, "last_transfer_date": "2025/06/01 00:00:00+00"},
            {"ZIPCTA": "44120", "last_sales_amount": 50000.0, "last_transfer_date": "2025/06/02 00:00:00+00"},
            {"ZIPCTA": "44110", "last_sales_amount": 50000.0, "last_transfer_date": "2025/06/02 00:00:00+00"}]
    counts = ce.liquid_counts_from_rows(rows, "2024-11-29")
    assert counts == {"44105": 1, "44120": 2, "44110": 1}
    assert ce.liquid_from_counts(counts, n=2, min_buys=1) == ["44120", "44105"] and ce.liquid_from_counts(counts, min_buys=2) == ["44120"]


def test_a_fresh_bulk_file_is_used_a_stale_one_is_requested_again(ce, tmp_path):
    write_bulk(tmp_path, ce)
    old = time.time() - 8 * 86400
    os.utime(tmp_path / ce.BULK_FILES["violations"], (old, old))
    src = ce.BulkSource(ce.Fetcher(session=NoNetwork()), tmp_path)
    assert src.fresh("parcels") and src.fresh("condemnations") and not src.fresh("violations")
    assert not ce.BulkSource(ce.Fetcher(session=NoNetwork()), tmp_path, refresh=True).fresh("parcels")
    assert not ce.BulkSource(ce.Fetcher(session=NoNetwork()), tmp_path / "nothing").fresh("parcels")
    with pytest.raises(ce.Refused):                                                        # the stale file triggers a robots.txt request, which the offline session cannot answer
        src.prepare()


class Net:
    """A scripted network: routes url -> (status, body | dict | Exception). Records every request."""
    def __init__(self, routes):
        self.routes, self.log = routes, []
        self.session = type("S", (), {"headers": {"User-Agent": "NJWholesaleResearch/0.1 (operator@example.com)"}})()

    def get(self, url, **kw):
        from core.http import FetchError
        self.log.append(url)
        status, body = self.routes[url]
        if isinstance(body, Exception):
            raise body
        if status >= 400:
            raise FetchError("x", status)
        data = json.dumps(body).encode() if isinstance(body, dict) else body.encode()
        return type("R", (), {"status_code": status, "text": data.decode(), "json": lambda self_: json.loads(data), "iter_content": lambda self_, n: iter([data[:10], data[10:]])})()


def make_fx(ce, net, strict=True):
    clock = [1000.0]
    sleeps: list[float] = []

    def sleep(s):
        sleeps.append(s)
        clock[0] += s
    return ce.Fetcher(session=net, strict_robots=strict, clock=lambda: clock[0], sleep=sleep), sleeps


def portal_routes(ce, name="parcels", file_robots=(403, "Invalid URL")):
    api = f"https://{ce.PORTAL}/api/download/v1/items/{ce.BULK_ITEMS[name]}/csv?layers=0&redirect=false"
    return {f"https://{ce.PORTAL}/robots.txt": (200, PORTAL_ROBOTS),
            api: (200, {"message": "Download is available at the result url.", "status": "Completed", "resultUrl": FILE_URL}),
            "https://files.example-host.test/robots.txt": file_robots, FILE_URL: (200, "parcelpin,parcel_owner\n1,X LLC\n")}, api


def test_crawl_delay_is_honored_one_request_per_delay_robots_included(ce):
    routes, api = portal_routes(ce)
    net = Net(routes)
    fx, sleeps = make_fx(ce, net)
    note = fx.check_robots(ce.PORTAL, ["/api/download/v1/items/x/csv"])
    assert "Crawl-delay 60 s honored" in note and fx.delays[ce.PORTAL] == 60.0 and sleeps == []        # the robots.txt request itself is the first one
    fx.get_json(api)
    fx.get_json(api)
    assert sleeps == [60.0, 60.0]                                                           # 60 s before each later request to the portal host
    assert net.log == [f"https://{ce.PORTAL}/robots.txt", api, api]
    assert ce.crawl_delay(PORTAL_ROBOTS) == 60.0 and ce.crawl_delay("User-agent: *\nDisallow: /x\n") == 0.0


def test_a_host_with_no_crawl_delay_is_not_slowed(ce):
    net = Net({"https://h.example-host.test/robots.txt": (200, "User-agent: *\nDisallow: /private/\n"), "https://h.example-host.test/x": (200, {"ok": 1})})
    fx, sleeps = make_fx(ce, net)
    fx.check_robots("h.example-host.test", ["/x"])
    fx.get_json("https://h.example-host.test/x")
    assert sleeps == [] and fx.delays["h.example-host.test"] == 0.0


def test_bulk_download_in_strict_mode_passes_the_portal_and_is_refused_at_the_file_host(ce, tmp_path):
    routes, api = portal_routes(ce)
    net = Net(routes)
    fx, sleeps = make_fx(ce, net)
    src = ce.BulkSource(fx, tmp_path / "bulk")
    with pytest.raises(ce.Refused) as exc:
        src.prepare()
    msg = str(exc.value)
    assert "files.example-host.test" in msg and "HTTP 403" in msg and "download it by hand" in msg and str(tmp_path / "bulk" / ce.BULK_FILES["parcels"]) in msg
    assert net.log == [f"https://{ce.PORTAL}/robots.txt", api, "https://files.example-host.test/robots.txt"]       # the FILE URL itself is never requested
    assert sleeps == [60.0] and not (tmp_path / "bulk" / ce.BULK_FILES["parcels"]).exists()
    assert fx.requests == 1                                                                  # the one API status call; robots.txt reads are not counted and no file was requested


def test_bulk_download_under_lenient_robots_streams_the_file_and_locks_it_down(ce, tmp_path):
    routes, api = portal_routes(ce)
    net = Net(routes)
    fx, sleeps = make_fx(ce, net, strict=False)
    ce.BulkSource(fx, tmp_path / "bulk").fetch("parcels")
    dest = tmp_path / "bulk" / ce.BULK_FILES["parcels"]
    assert dest.read_text() == "parcelpin,parcel_owner\n1,X LLC\n" and oct(dest.stat().st_mode & 0o777) == "0o600"
    assert (tmp_path / "bulk" / ".gitignore").read_text().strip().splitlines()[-1] == "*" and not list((tmp_path / "bulk").glob("*.part"))
    assert net.log[-1] == FILE_URL


def test_bulk_download_honors_a_disallow_on_the_portal_api_path(ce, tmp_path):
    routes, api = portal_routes(ce)
    routes[f"https://{ce.PORTAL}/robots.txt"] = (200, "User-agent: *\nCrawl-delay: 60\nDisallow: /api/\n")
    net = Net(routes)
    fx, _ = make_fx(ce, net, strict=False)
    with pytest.raises(ce.Refused, match="disallows /api/download/v1/items/"):
        ce.BulkSource(fx, tmp_path / "bulk").fetch("parcels")
    assert net.log == [f"https://{ce.PORTAL}/robots.txt"]


def test_a_hub_file_still_being_prepared_is_not_downloaded(ce, tmp_path):
    routes, api = portal_routes(ce)
    routes[api] = (200, {"status": "InProgress"})
    net = Net(routes)
    fx, sleeps = make_fx(ce, net, strict=False)
    with pytest.raises(ce.Refused, match="not finished"):
        ce.BulkSource(fx, tmp_path / "bulk").fetch("parcels")
    assert net.log.count(api) == ce.DOWNLOAD_POLLS and all(s == 60.0 for s in sleeps)


def test_bulk_item_ids_and_the_download_urls_are_the_documented_ones(ce):
    assert ce.BULK_ITEMS == {"parcels": "44bd466d14ce4d90bc0671c524bf16c2", "violations": "3fbae9a4d11f4af0be19912109c0cbff", "condemnations": "bd47abc2adc242f789313af4191610ae"}
    src = ce.BulkSource(ce.Fetcher(session=NoNetwork()))
    assert src.download_api("condemnations") == "https://data.clevelandohio.gov/api/download/v1/items/bd47abc2adc242f789313af4191610ae/csv?layers=0&redirect=false"
    assert ce.BULK_DIR == ce.OUT_DIR / "bulk" and ce.PORTAL == "data.clevelandohio.gov"


def test_the_cli_runs_strict_by_default_end_to_end_from_bulk_files_with_no_network(ce, tmp_path, capsys, monkeypatch):
    d = tmp_path / "bulk"
    write_bulk(d, ce)
    real, seen = ce.Fetcher, {}

    def factory(**kw):
        seen.update(kw)
        return real(session=NoNetwork(), **kw)
    monkeypatch.setattr(ce, "Fetcher", factory)
    assert ce.main(["--run", "--bulk-dir", str(d), "--top", "2", "--csv", str(tmp_path / "o" / "t.csv")]) == 0
    out = capsys.readouterr()
    assert seen["strict_robots"] is True                                                     # strict is the CLI default
    assert "source bulk" in out.out and "0 network requests" in out.out and "no network (cached bulk files)" in out.err and "Quagga Holdings Llc" in out.out
    assert (tmp_path / "o" / "t.csv").exists() and (tmp_path / "o" / ".gitignore").exists()
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: (seen.update(kw), real(session=NoNetwork(), **kw))[1])
    ce.main(["--run", "--lenient-robots", "--bulk-dir", str(d), "--csv", str(tmp_path / "o" / "u.csv")])
    assert seen["strict_robots"] is False                                                    # only the explicit flag turns it off


def test_parcels_only_mode_needs_just_the_parcel_file_and_uses_the_6_month_count(ce, tmp_path):
    d = tmp_path / "bulk"
    d.mkdir()
    parcels = load("parcels")
    (d / ce.BULK_FILES["parcels"]).write_text(_csv_text(parcels))
    fx = ce.Fetcher(session=NoNetwork())
    src = ce.BulkSource(fx, d, parcels_only=True)
    src.prepare()                                                                          # no violations / condemnations file and no network: nothing is asked for
    assert src.used_files == {"parcels": "cached file"} and src.violations() == [] and src.condemnations() == []
    res = ce.build(src, ce.Config(liquid_zips=("44105", "44120", "44128", "44102")))
    by = {t.parcel_pin: t for t in res["targets"]}
    assert res["parcels_only"] is True and res["violation_rows"] == 0 and res["condemnation_rows"] == 0 and res["requests"] == 0
    assert set(by) == {"90000001", "90000002", "90000017"}                                   # only parcels with a recent violation count or tax evidence rank
    assert by["90000001"].open_condition == 2 and by["90000001"].violation_types == ce.RECENT_LABEL + " x2" and not by["90000001"].condemned
    assert by["90000001"].score == 72 and by["90000017"].score == 55 and by["90000002"].score == 39
    assert max(t.score for t in res["targets"]) <= 80                                        # the condemnation points can never be earned
    assert ce.parcel_layer_evidence([{"parcelpin": "1", "numBuildingCodeViolationsLast6Mo": 0}]) == {}
    text = ce.render_table([by["90000001"]], 5)
    assert "2 code violations in the last 6 months (open status unknown)" in text and "open violations" not in text and any("last 6 months" in r for r in by["90000001"].reasons)


def test_the_cli_marks_a_parcels_only_result_as_partial(ce, tmp_path, capsys, monkeypatch):
    d = tmp_path / "bulk"
    d.mkdir()
    (d / ce.BULK_FILES["parcels"]).write_text(_csv_text(load("parcels")))
    real = ce.Fetcher
    monkeypatch.setattr(ce, "Fetcher", lambda **kw: real(session=NoNetwork(), **kw))
    assert ce.main(["--run", "--parcels-only", "--bulk-dir", str(d), "--csv", str(tmp_path / "o" / "t.csv")]) == 0
    out = capsys.readouterr().out
    assert out.startswith("NOTES:") and "PARTIAL RESULT (--parcels-only)" in out and "best possible 80" in out and "source bulk" in out
