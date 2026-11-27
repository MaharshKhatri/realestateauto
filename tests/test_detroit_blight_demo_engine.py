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
          + tickets("F.", 3, 500.0) + tickets("G.", 3, 400.0) + tickets("H.", 4, 500.0, "48212")
          + tickets("N.", 3, 400.0) + tickets("M.", 4, 300.0) + tickets("RT.", 5, 900.0) + tickets("RT2.", 5, 900.0))
    parcels = [
        parcel("A.", taxpayer_1="QUAGGA HOLDINGS LLC", address="1 Alpha St"),                                   # entity, out of state, 4 tickets, liquid ZIP: 25+20+15+10 = 70
        parcel("B.", address="2 Beta St", taxpayer_state="MI", taxpayer_city="Southfield"),                      # one ticket but $2,500, Michigan absentee: 25+20+15 = 60
        parcel("C.", address="3 Gamma St"),                                                                       # 2 tickets, $200: below both thresholds: dropped
        parcel("D.", address="4 Delta St", taxpayer_1="CITY OF DETROIT"),                                         # government: dropped
        parcel("E.", address="5 Epsilon St", property_class="402", property_class_description="RESIDENTIAL-VACANT"),   # vacant lot: dropped
        parcel("F.", address="6 Zeta St"),                                                                        # completed demolition: dropped
        parcel("G.", address="7 Eta St", taxpayer_address="7 Eta St", taxpayer_city="Detroit", taxpayer_state="MI"),   # owner-occupied: 20 + 15 only
        parcel("H.", address="8 Theta St", zip_code="48212", taxpayer_1="SAMPLE HOLDINGS LLC"),                  # not a liquid ZIP: 25+20+10 = 55
        parcel("P.", address="9 Iota St", taxpayer_state="OH"),                                                   # EMERGENCY pipeline case: LOT_VALUE_ONLY, out of the ranked list
        parcel("Q.", address="10 Kappa St", taxpayer_1="DETROIT LAND BANK AUTHORITY"),                            # pipeline but land bank: dropped
        parcel("R.", address="11 Lambda St"),                                                                     # pipeline case already under contract: dropped
        parcel("S.", address="12 Mu St", taxpayer_state="OH"),                                                    # ordinary (non-emergency) pipeline case: 30+25+15 = 70, ranked
        parcel("N.", address="13 Nu St", taxpayer_1="VIA SAMPLE LLC", taxpayer_address="40 Sample Way", taxpayer_city="WOODBRIDGE", taxpayer_state="NJ", taxpayer_zip_code="07095"),
        parcel("M.", address="14 Xi St", taxpayer_1="QUINN M SAMPLE", taxpayer_address="9 Hidden Ln", taxpayer_city="EDISON", taxpayer_state="NJ", taxpayer_zip_code="08817"),
        parcel("V.", address="15 Omicron St", taxpayer_1="PAT Q EXAMPLE", taxpayer_address="3 Nowhere Rd", taxpayer_city="TRENTON", taxpayer_state="NJ", taxpayer_zip_code="08608"),
        parcel("RT.", address="16 Pi St", taxpayer_1="REALTOKEN LLC", taxpayer_state="OH"),                      # a court-supervised proceeding: excluded outright
        parcel("RT2.", address="17 Rho St", taxpayer_1="REAL TOKEN SERIES 12 LLC", taxpayer_state="OH"),
    ]
    pipeline = [{"parcel_id": "P.", "zip_code": "48219", "is_emergency_demolition": "Yes", "is_commercial_demolition": "False", "demolition_contract_group": "Emergency 10.15.2026"},
                {"parcel_id": "Q.", "zip_code": "48219"}, {"parcel_id": "R.", "zip_code": "48219"},
                {"parcel_id": "S.", "zip_code": "48219", "is_emergency_demolition": "No", "is_commercial_demolition": "False", "demolition_contract_group": "Residential Group 2.11.2026 C"},
                {"parcel_id": "V.", "zip_code": "48219", "is_emergency_demolition": "No", "is_commercial_demolition": "False", "demolition_contract_group": "Emergency 9.1.2026"}]
    return FakeFetcher(pipeline=pipeline, contracted=[{"parcel_id": "R."}], completed=[{"parcel_id": "F."}], tickets=tk, parcels=parcels)


def test_the_join_filters_scores_and_ranks(de):
    cfg = de.Config(zips=("48219", "48212"))
    res = de.build(world(de), cfg)
    got = [(t.parcel_id, t.score) for t in res["targets"]]
    assert got == [("S.", 70), ("A.", 70), ("N.", 70), ("B.", 60), ("M.", 60), ("H.", 55), ("G.", 35)], got      # a tie goes to the open pipeline case, then the bigger balance
    by = {t.parcel_id: t for t in res["targets"]}
    assert by["S."].in_pipeline and not by["S."].emergency_demo and by["S."].track == "REHAB_OR_RESELL" and not by["A."].in_pipeline
    assert by["A."].owner_kind == "LLC" and by["G."].mailing_kind == "OWNER_OCCUPIED"
    for gone in ("C.", "D.", "E.", "F.", "Q.", "R.", "RT.", "RT2.", "P.", "V."):
        assert gone not in by, gone
    d = res["dropped"]
    assert d["already demolished / under demolition contract"] == 1 and d["owner is gov"] == 2 and d["class 402"] == 1
    assert d["owner excluded: RealToken / RealT"] == 2
    assert res["pipeline_total"] == 5 and res["pipeline_private_open"] == 3                                      # S, P and V (R is contracted, Q is the land bank)


def test_realtoken_and_realt_entities_are_excluded_but_lookalikes_are_not(de):
    for name in ("REALTOKEN LLC", "REAL TOKEN SERIES 12 LLC", "RealToken Series 4 LLC", "REALT LLC", "REAL T LLC", "REALTOKEN"):
        assert de.excluded_owner(name), name
        assert de.eligible_parcel(parcel("1.", taxpayer_1=name))[0] is False
    for name in ("SURREAL TOKENS INC", "REAL TIME INVESTMENTS LLC", "REAL ESTATE HOLDINGS LLC", "REALTY ONE LLC", "QUAGGA HOLDINGS LLC", ""):
        assert de.excluded_owner(name) is None, name
    assert de.excluded_owner("SAMPLE LLC", "C/O REALTOKEN MANAGEMENT")                                          # a second owner line counts too


def test_every_emergency_demolition_is_lot_value_only_and_never_a_ranked_rehab_target(de):
    res = de.build(world(de), de.Config(zips=("48219", "48212")))
    lot = {t.parcel_id: t for t in res["lot_value_only"]}
    assert set(lot) == {"P.", "V."}                                                                              # P by the flag, V by an "Emergency ..." contract group with the flag "No"
    assert all(t.track == "LOT_VALUE_ONLY" and t.emergency_demo for t in lot.values())
    assert lot["P."].demo_group == "Emergency 10.15.2026" and de.group_date(lot["P."].demo_group) == "2026-10-15"
    assert not {"P.", "V."} & {t.parcel_id for t in res["targets"]}
    text = de.render_lot_table(res["lot_value_only"])
    assert "LOT_VALUE_ONLY" in text and "Emergency 10.15.2026 (2026-10-15)" in text and "PAT Q EXAMPLE" not in text.upper() and "INDIVIDUAL (name withheld)" in text


@pytest.mark.parametrize("group,iso", [("Emergency 10.15.2026 A", "2026-10-15"), ("Residential Group 2.11.2026 C", "2026-02-11"), ("259", ""), (None, ""), ("Emergency 13.40.2026", ""),
                                       ("Emergency Make Safe 1.7.2026", "2026-01-07")])
def test_group_date(de, group, iso):
    assert de.group_date(group) == iso


def test_the_nj_to_detroit_table_has_every_nj_mailing_parcel_names_entities_and_withholds_individuals(de):
    res = de.build(world(de), de.Config(zips=("48219", "48212")))
    assert [(t.parcel_id, t.mailing_state) for t in res["nj"]] == [("N.", "NJ"), ("V.", "NJ"), ("M.", "NJ")]    # by score, then balance; the emergency parcel is in it, tagged
    text = de.render_nj_table(res["nj"])
    assert "Via Sample Llc" in text and "Woodbridge, NJ 07095" in text and "EMERGENCY DEMOLITION (LOT_VALUE_ONLY)" in text
    assert text.count("Daniel's Law / do-not-mail check") == 2                                                   # the two individuals, not the LLC
    for secret in ("QUINN", "PAT Q", "EXAMPLE", "9 Hidden Ln", "3 Nowhere Rd", "40 Sample Way", "Hidden"):
        assert secret.upper() not in text.upper(), secret                                                         # no individual name, no street from a mailing address
    assert "Edison, NJ 08817" in text and "Trenton, NJ 08608" in text


def test_the_lien_note_states_only_what_the_statutes_say(de):
    n = de.LIEN_NOTE
    assert "MCL 117.4r" in n and "RECORDS the order" in n and "30+ days" in n and "10 years" in n and "MCL 141.121(3)" in n and "6+ months" in n
    assert "SELLER to pay recorded liens off at closing" in n and "owner's debt" not in n.lower() and "automatic" not in n.lower().replace("neither shows", "")


def test_the_csv_carries_the_track_and_the_mailing_state_and_every_survivor(de, tmp_path):
    res = de.build(world(de), de.Config(zips=("48219", "48212")))
    path = de.write_csv(res["targets"] + res["lot_value_only"], tmp_path / "out" / "t.csv")
    rows = list(csv.DictReader(path.open()))
    assert {"track", "mailing_state", "mailing_city", "mailing_zip", "demo_group"} <= set(rows[0])
    assert [r["parcel_id"] for r in rows][:2] == ["S.", "A."] and {r["parcel_id"] for r in rows if r["track"] == "LOT_VALUE_ONLY"} == {"P.", "V."}
    assert {r["parcel_id"]: r["mailing_state"] for r in rows}["N."] == "NJ" and oct(path.stat().st_mode & 0o777) == "0o600"


def test_the_cli_prints_the_lien_note_and_the_requested_sections(de, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(de, "Fetcher", lambda **kw: world(de))
    assert de.main(["--run", "--zips", "48219", "48212", "--show-nj", "--show-lot", "--csv", str(tmp_path / "x.csv")]) == 0
    out = capsys.readouterr().out
    assert out.startswith("LIENS:") and "=== NJ_TO_DETROIT: 3 ranked" in out and "=== LOT_VALUE_ONLY: 2 emergency" in out and "owner excluded" in out
    assert de.main(["--run", "--zips", "48219", "48212", "--csv", str(tmp_path / "y.csv")]) == 0
    assert "NJ_TO_DETROIT" not in capsys.readouterr().out.replace("with an NJ mailing address", "")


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
    by = {r["parcel_id"]: r for r in rows}
    assert by["A."]["owner_name"] == "QUAGGA HOLDINGS LLC" and by["A."]["rank"] == "2" and by["M."]["owner_name"] == "QUINN M SAMPLE"      # the file keeps what the printout withholds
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
