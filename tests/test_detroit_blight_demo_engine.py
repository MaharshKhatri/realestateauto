"""Detroit blight + demolition + parcel-owner engine (scripts/detroit_blight_demo_engine.py): scoring, owner / mailing classification, exclusion filters,
the join and the access rules, against an in-memory fake of the three ArcGIS layers. Owners are invented; nothing here touches the network."""
from __future__ import annotations

import csv
import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def de():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import detroit_blight_demo_engine as mod
        return importlib.reload(mod)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def parcel(pid, **over):
    base = {"parcel_id": pid, "address": "100 Test St", "zip_code": "48219", "taxpayer_1": "SAMPLE ZEBRA J", "taxpayer_2": None, "taxpayer_address": "55 Far Rd",
            "taxpayer_city": "Columbus", "taxpayer_state": "OH", "taxpayer_zip_code": "43215", "property_class": "401", "property_class_description": "RESIDENTIAL-IMPROVED",
            "amt_assessed_value": 18000.0, "year_built": 1925.0, "total_floor_area": 1100.0, "is_improved": 1.0, "num_buildings": 1.0, "sale_date": None, "amt_sale_price": None}
    base.update(over)
    return base


class FakeFetcher:
    """The five layers as lists; understands only the where-clauses the engine builds (parcel_id IN (...), zip_code='..' ticket pulls, 1=1)."""
    def __init__(self, pipeline=(), contracted=(), completed=(), tickets=(), parcels=()):
        self.data = {"pipeline": list(pipeline), "contracted": list(contracted), "completed": list(completed), "tickets": list(tickets), "parcels": list(parcels)}
        self.requests = 0
        self.calls: list[tuple[str, str]] = []

    def query(self, layer, params, *, max_rows=None, page=1000):
        import re
        self.requests += 1
        where = params.get("where", "")
        self.calls.append((layer, where))
        rows = self.data[layer]
        m = re.search(r"parcel_id IN \((.*)\)", where)
        if m:
            ids = set(re.findall(r"'([^']*)'", m.group(1)))
            rows = [r for r in rows if r.get("parcel_id") in ids]
        z = re.search(r"zip_code='(\d+)'", where)
        if layer == "tickets" and z:
            rows = [r for r in rows if r.get("zip_code") == z.group(1)]
        return [dict(r) for r in rows]


def tickets(pid, n, bal_each, zip_="48219"):
    return [{"parcel_id": pid, "amt_balance_due": bal_each, "ticket_issued_date": "2023-05-01", "zip_code": zip_} for _ in range(n)]


# -- owner and mailing classification ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,kind", [
    ("CITY OF DETROIT", "GOV"), ("DETROIT LAND BANK AUTHORITY", "GOV"), ("WAYNE COUNTY TREASURER", "GOV"), ("STATE OF MICHIGAN", "GOV"), ("DLBA", "GOV"),
    ("SECRETARY OF HOUSING AND URBAN DEVELOPMENT", "GOV"), ("FEDERAL NATIONAL MORTGAGE ASSOCIATION", "LENDER"), ("U S BANK NATIONAL ASSOCIATION", "LENDER"),
    ("QUAGGA HOLDINGS LLC", "LLC"), ("Sample Rentals, L.L.C.", "LLC"), ("MOTOR CITY INVESTMENTS INC", "LLC"), ("OAKWOOD PROPERTIES", "LLC"),
    ("SAMPLE ZEBRA REVOCABLE TRUST", "ESTATE"), ("ESTATE OF PAT EXAMPLE", "ESTATE"), ("EXAMPLE QUINN ET AL", "ESTATE"),
    ("SAMPLE ZEBRA J", "INDIVIDUAL"), ("", "UNKNOWN"), (None, "UNKNOWN"),
])
def test_owner_kind(de, name, kind):
    assert de.owner_kind(name) == kind


def test_government_wins_over_an_entity_word_and_a_lender_is_not_an_llc(de):
    assert de.owner_kind("DETROIT HOUSING COMMISSION") == "GOV"
    assert de.owner_kind("WELLS FARGO BANK NA") == "LENDER"
    assert de.owner_kind("ACME LAND BANK HOLDINGS LLC") == "GOV"                    # a "land bank" name is never ours to approach, even with LLC on the end


@pytest.mark.parametrize("p,kind", [
    ({"taxpayer_state": "OH", "taxpayer_city": "Columbus", "taxpayer_address": "5 A St", "address": "100 Test St"}, "OUT_OF_STATE"),
    ({"taxpayer_state": "MI", "taxpayer_city": "Southfield", "taxpayer_address": "5 A St", "address": "100 Test St"}, "MI_ABSENTEE"),
    ({"taxpayer_state": "MI", "taxpayer_city": "Detroit", "taxpayer_address": "5 A St", "address": "100 Test St"}, "LOCAL_LANDLORD"),
    ({"taxpayer_state": "MI", "taxpayer_city": "Detroit", "taxpayer_address": "100 TEST STREET", "address": "100 Test St"}, "OWNER_OCCUPIED"),
    ({"taxpayer_state": "OH", "taxpayer_city": "Columbus", "taxpayer_address": "100 Test St", "address": "100 Test St"}, "OWNER_OCCUPIED"),
    ({"taxpayer_state": None, "taxpayer_city": None, "taxpayer_address": None, "address": "100 Test St"}, "UNKNOWN"),
])
def test_mailing_class(de, p, kind):
    assert de.mailing_class(p)[0] == kind


# -- scoring: 30 pipeline + 25 absentee + 20 tickets + 15 liquid ZIP + 10 entity = 100 -------------------------------------------
def tgt(de, **over):
    base = dict(parcel_id="1.", address="1 A St", zip_code="48219", owner_kind="INDIVIDUAL", mailing_kind="LOCAL_LANDLORD")
    base.update(over)
    return de.Target(**base)


def test_every_component_scores_its_points_and_the_maximum_is_one_hundred(de):
    assert de.score(tgt(de, zip_code="48201")).score == 0
    assert de.score(tgt(de, in_pipeline=True, zip_code="48201")).score == 30
    assert de.score(tgt(de, mailing_kind="OUT_OF_STATE", zip_code="48201")).score == 25
    assert de.score(tgt(de, mailing_kind="MI_ABSENTEE", zip_code="48201")).score == 25
    assert de.score(tgt(de, mailing_kind="OWNER_OCCUPIED", zip_code="48201")).score == 0
    assert de.score(tgt(de, tickets=3, balance=100.0, zip_code="48201")).score == 20            # 3+ tickets ...
    assert de.score(tgt(de, tickets=1, balance=1500.0, zip_code="48201")).score == 20           # ... or $1,500+
    assert de.score(tgt(de, tickets=2, balance=1499.99, zip_code="48201")).score == 0
    assert de.score(tgt(de, zip_code="48219")).score == 15
    assert de.score(tgt(de, zip_code="48212")).score == 0                                       # a target ZIP that is not a high-liquidity ZIP
    assert de.score(tgt(de, owner_kind="LLC", zip_code="48201")).score == 10
    assert de.score(tgt(de, owner_kind="ESTATE", zip_code="48201")).score == 0
    top = de.score(tgt(de, in_pipeline=True, mailing_kind="OUT_OF_STATE", tickets=5, balance=9000.0, zip_code="48219", owner_kind="LLC"))
    assert top.score == 100 and len(top.reasons) == 5


# -- eligibility -----------------------------------------------------------------------------------------------------------------
def test_only_improved_residential_privately_owned_parcels_are_eligible(de):
    assert de.eligible_parcel(parcel("1."))[0] is True
    assert de.eligible_parcel(parcel("1.", property_class="402", property_class_description="RESIDENTIAL-VACANT"))[0] is False
    assert de.eligible_parcel(parcel("1.", property_class="201", property_class_description="COMMERCIAL-IMPROVED"))[0] is False
    assert de.eligible_parcel(parcel("1.", property_class="407", property_class_description="RESIDENTIAL CONDOMINIUMS"))[0] is False
    assert de.eligible_parcel(parcel("1.", is_improved=0.0, num_buildings=0.0))[0] is False
    for gov in ("CITY OF DETROIT", "DETROIT LAND BANK AUTHORITY", "WAYNE COUNTY TREASURER", "FEDERAL HOME LOAN MORTGAGE CORP"):
        assert de.eligible_parcel(parcel("1.", taxpayer_1=gov))[0] is False, gov
    assert de.eligible_parcel(parcel("1.", taxpayer_1=None))[0] is False


# -- the whole join -----------------------------------------------------------------------------------------------------------------
def world(de):
    tk = (tickets("A.", 4, 600.0) + tickets("B.", 1, 2500.0) + tickets("C.", 2, 100.0) + tickets("D.", 5, 900.0) + tickets("E.", 3, 700.0)
          + tickets("F.", 3, 500.0) + tickets("G.", 3, 400.0) + tickets("H.", 4, 500.0, "48212"))
    parcels = [
        parcel("A.", taxpayer_1="QUAGGA HOLDINGS LLC", address="1 Alpha St"),                                   # entity, out of state, 4 tickets, liquid ZIP: 25+20+15+10 = 70
        parcel("B.", address="2 Beta St", taxpayer_state="MI", taxpayer_city="Southfield"),                      # one ticket but $2,500, Michigan absentee: 25+20+15 = 60
        parcel("C.", address="3 Gamma St"),                                                                       # 2 tickets, $200: below both thresholds: dropped
        parcel("D.", address="4 Delta St", taxpayer_1="CITY OF DETROIT"),                                         # government: dropped
        parcel("E.", address="5 Epsilon St", property_class="402", property_class_description="RESIDENTIAL-VACANT"),   # vacant lot: dropped
        parcel("F.", address="6 Zeta St"),                                                                        # completed demolition: dropped
        parcel("G.", address="7 Eta St", taxpayer_address="7 Eta St", taxpayer_city="Detroit", taxpayer_state="MI"),   # owner-occupied: 20 + 15 only
        parcel("H.", address="8 Theta St", zip_code="48212", taxpayer_1="SAMPLE HOLDINGS LLC"),                  # not a liquid ZIP: 25+20+10 = 55
        parcel("P.", address="9 Iota St", taxpayer_state="OH"),                                                   # on the pipeline, no tickets: 30+25+15 = 70
        parcel("Q.", address="10 Kappa St", taxpayer_1="DETROIT LAND BANK AUTHORITY"),                            # pipeline but land bank: dropped
        parcel("R.", address="11 Lambda St"),                                                                     # pipeline case already under contract: not a pipeline signal, no tickets: dropped
    ]
    pipeline = [{"parcel_id": "P.", "zip_code": "48219", "is_emergency_demolition": "Yes", "is_commercial_demolition": "No"},
                {"parcel_id": "Q.", "zip_code": "48219"}, {"parcel_id": "R.", "zip_code": "48219"}]
    return FakeFetcher(pipeline=pipeline, contracted=[{"parcel_id": "R."}], completed=[{"parcel_id": "F."}], tickets=tk, parcels=parcels)


def test_the_join_filters_scores_and_ranks(de):
    cfg = de.Config(zips=("48219", "48212"))
    res = de.build(world(de), cfg)
    got = [(t.parcel_id, t.score) for t in res["targets"]]
    assert got == [("P.", 70), ("A.", 70), ("B.", 60), ("H.", 55), ("G.", 35)], got                          # a tie goes to the open demolition-pipeline case first
    by = {t.parcel_id: t for t in res["targets"]}
    assert by["P."].in_pipeline and by["P."].emergency_demo and not by["A."].in_pipeline
    assert by["A."].owner_kind == "LLC" and by["G."].mailing_kind == "OWNER_OCCUPIED"
    for gone in ("C.", "D.", "E.", "F.", "Q.", "R."):
        assert gone not in by, gone
    d = res["dropped"]
    assert d["already demolished / under demolition contract"] == 1 and d["owner is gov"] == 2 and d["class 402"] == 1
    assert res["pipeline_total"] == 3 and res["pipeline_private_open"] == 1


def test_a_parcel_under_both_ticket_thresholds_is_never_even_joined(de):
    fx = world(de)
    de.build(fx, de.Config(zips=("48219", "48212")))
    joined = " ".join(w for layer, w in fx.calls if layer == "parcels")
    assert "'C.'" not in joined and "'A.'" in joined                                                          # C has 2 tickets, $200: no parcel request for it


def test_the_demolished_check_runs_only_on_survivors_not_the_32000_row_layer(de):
    fx = world(de)
    de.build(fx, de.Config(zips=("48219", "48212")))
    for layer, where in fx.calls:
        if layer in ("completed", "contracted") and "parcel_id IN" in where:
            assert "'C.'" not in where and "'D.'" not in where                                                # filtered-out parcels were never asked about
    assert not any(layer == "completed" and where == "1=1" for layer, where in fx.calls)                      # the whole completed layer is never pulled


def test_ticket_aggregation_counts_only_unpaid_rows(de):
    agg = de.aggregate_tickets([{"parcel_id": "A.", "amt_balance_due": 100}, {"parcel_id": "A.", "amt_balance_due": 0}, {"parcel_id": "A.", "amt_balance_due": 50.5},
                                {"parcel_id": None, "amt_balance_due": 99}, {"parcel_id": "B.", "amt_balance_due": None}], "48219")
    assert agg == {"A.": {"tickets": 2, "balance": 150.5, "zip": "48219"}}


# -- output hygiene -------------------------------------------------------------------------------------------------------------------
def test_individual_and_estate_names_are_never_printed_but_entity_names_are(de):
    res = de.build(world(de), de.Config(zips=("48219", "48212")))
    text = de.render_table(res["targets"], 40)
    assert "Quagga Holdings Llc" in text and "LARA MiBusiness Registry" in text
    assert "SAMPLE ZEBRA" not in text.upper() and "INDIVIDUAL (name withheld)" in text
    for t in res["targets"]:
        if t.owner_kind in ("INDIVIDUAL", "ESTATE"):
            assert t.owner_name.upper() not in text.upper()


def test_the_local_csv_keeps_the_full_owner_and_is_owner_only_readable(de, tmp_path):
    res = de.build(world(de), de.Config(zips=("48219", "48212")))
    path = de.write_csv(res["targets"], tmp_path / "out" / "t.csv")
    rows = list(csv.DictReader(path.open()))
    assert rows[0]["parcel_id"] == "P." and rows[1]["parcel_id"] == "A." and rows[1]["owner_name"] == "QUAGGA HOLDINGS LLC" and rows[1]["rank"] == "2"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_the_csv_and_cache_folders_are_git_ignored():
    ignore = (ROOT / ".gitignore").read_text()
    assert "data/detroit/" in ignore and "data/sniper/" in ignore


# -- access rules ---------------------------------------------------------------------------------------------------------------------
def test_requests_use_a_generic_user_agent_and_never_the_portal_host(de):
    class Sess:
        def __init__(self):
            self.session = type("S", (), {"headers": {"User-Agent": "NJWholesaleResearch/0.1 (public-records research; operator@example.com)"}})()
            self.urls = []

        def post(self, url, data=None, **kw):
            self.urls.append(url)
            return type("R", (), {"json": lambda self_: {"features": [], "exceededTransferLimit": False}})()
    sess = Sess()
    fx = de.Fetcher(session=sess)
    fx.query("parcels", {"where": "1=1"})
    assert sess.urls == ["https://services2.arcgis.com/qvkbeam7Wirps6zC/arcgis/rest/services/parcel_file_current/FeatureServer/0/query"]
    assert "data.detroitmi.gov" not in sess.urls[0]
    assert "operator@example.com" not in de.GENERIC_UA and "@" not in de.GENERIC_UA
    # a real PoliteSession built by the engine gets the generic agent, not the operator's contact details
    real = de.Fetcher(cache_hours=0)
    assert real.session.session.headers["User-Agent"] == de.GENERIC_UA


def test_a_refusal_stops_the_run_and_nothing_is_worked_around(de, monkeypatch, tmp_path):
    from core.http import FetchError

    class Sess:
        def post(self, url, data=None, **kw):
            raise FetchError("blocked", 403)
    fx = de.Fetcher(session=Sess())
    with pytest.raises(de.Refused):
        fx.query("tickets", {"where": "1=1"})
    monkeypatch.setattr(de, "Fetcher", lambda **kw: fx)                                                       # the CLI stops with exit 3 and writes no file
    assert de.main(["--run", "--zips", "48219", "--csv", str(tmp_path / "x.csv")]) == 3 and not (tmp_path / "x.csv").exists()


def test_paging_follows_the_exceeded_transfer_limit_flag(de):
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
    rows = de.Fetcher(session=sess).query("tickets", {"where": "1=1"})
    assert len(rows) == 1500 and sess.offsets == [0, 1000]
