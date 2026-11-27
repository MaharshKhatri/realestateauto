"""Low-basis Detroit LLC goldmine (scripts/detroit_low_basis_goldmine.py): the CSV pre-filter, the price join, nominal-deed vs real-basis split, grouping and ranking, against
invented rows and an in-memory fake of the Assessor layer. Nothing touches the network."""
from __future__ import annotations

import importlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def gm():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import detroit_blight_demo_engine as eng
        import detroit_buyer_leaderboard as lb
        importlib.reload(eng)
        importlib.reload(lb)
        import detroit_low_basis_goldmine as mod
        return importlib.reload(mod)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


def row(pid, **over):
    base = {"track": "REHAB_OR_RESELL", "parcel_id": pid, "address": f"{pid} Test St", "zip": "48219", "in_pipeline": "0", "emergency_demo": "0", "tickets": "4", "balance": "2000",
            "owner_kind": "LLC", "owner_name": "ACME HOMES LLC", "mailing_state": "MI", "mailing_city": "Detroit", "mailing_address": "1 Main", "year_built": "1930", "floor_area": "1200",
            "assessed": "40000", "last_sale": "2016-05-01"}
    base.update(over)
    return base


class FakeFx:
    def __init__(self, prices):
        self.prices, self.requests = prices, 0

    def query(self, layer, params, **kw):
        self.requests += 1
        ids = set(re.findall(r"'([^']+)'", params["where"]))
        return [{"parcel_id": p, "sale_date": d, "amt_sale_price": pr} for p, (d, pr) in self.prices.items() if p in ids]


def test_prefilter_applies_every_rule(gm):
    rows = [row("ok"),
            row("indiv", owner_kind="INDIVIDUAL", owner_name="SAMPLE ZEBRA J"),
            row("realt", owner_name="REALT DETROIT 1 LLC"),
            row("bank", owner_name="BIG FINANCIAL SERVICES LLC"),
            row("ira", owner_name="EQUITY TRUST CO CUSTODIAN FBO SAMPLE LLC"),
            row("zip", zip="48206"),
            row("recent", last_sale="2024-02-01"),
            row("nodate", last_sale=""),
            row("lowassess", assessed="29999"),
            row("fewtix", tickets="2", balance="1499"),
            row("bytix", tickets="3", balance="100"),
            row("bybal", tickets="1", balance="1500"),
            row("demo", emergency_demo="1"),
            row("pipe", in_pipeline="1"),
            row("lot", track="LOT_VALUE_ONLY"),
            row("land", owner_name="DETROIT LAND BANK AUTHORITY")]
    assert [r["parcel_id"] for r in gm.prefilter(rows)] == ["ok", "bytix", "bybal"]


def test_prefilter_boundaries_are_inclusive(gm):
    keep = gm.prefilter([row("a", assessed="30000", last_sale="2023-12-31", balance="1500", tickets="0")])
    assert len(keep) == 1
    assert gm.prefilter([row("b", last_sale="2024-01-01")]) == []


def test_price_join_drops_a_parcel_whose_last_sale_is_not_the_csv_sale(gm):
    fx = FakeFx({"a": ("2016-05-01", 9000.0), "b": ("2022-01-01", 9000.0)})
    got = gm.attach_prices(fx, [row("a"), row("b"), row("c")])
    assert [r["parcel_id"] for r in got] == ["a"] and got[0]["price"] == 9000.0           # b resold since the CSV; c is gone from the layer


def test_price_window_and_the_nominal_deed_split(gm):
    priced = [dict(row(str(i)), price=p, assessed_f=40000.0, balance_f=2000.0, tickets_i=4, sale_date="2016-05-01") for i, p in enumerate([0, 1, 499, 500, 20000, 20001])]
    kept = gm.apply_price(priced)
    assert [r["price"] for r in kept] == [1, 499, 500, 20000]
    assert [r["basis_kind"] for r in kept] == ["NOMINAL", "NOMINAL", "REAL", "REAL"]
    assert kept[2]["equity"] == 2 * 40000 - 500
    assert [r["price"] for r in gm.apply_price(priced, max_price=25000)] == [1, 499, 500, 20000, 20001]


def test_grouping_merges_spellings_counts_real_parcels_and_ranks_companies_with_real_basis_first(gm):
    def pr(pid, name, price, assessed, state="MI"):
        return dict(row(pid, owner_name=name, mailing_state=state), price=price, assessed_f=assessed, balance_f=2000.0, tickets_i=4, sale_date="2016-05-01", equity=2 * assessed - price,
                    basis_kind="REAL" if price >= 500 else "NOMINAL")
    rows = [pr("1", "ALPHA HOMES LLC", 5000, 50000), pr("2", "ALPHA HOMES, LLC", 8000, 60000), pr("3", "BRAVO LLC", 1, 90000), pr("4", "BRAVO LLC", 1, 90000), pr("5", "BRAVO LLC", 1, 90000),
            pr("6", "CHARLIE LLC", 3000, 80000, state="NJ")]
    owners = gm.group_owners(rows)
    assert [(g["owner"][:5], g["parcels"], g["real"]) for g in owners] == [("ALPHA", 2, 2), ("CHARL", 1, 1), ("BRAVO", 3, 0)]
    assert owners[0]["spellings"] == 2 and owners[1]["nj"] and not owners[0]["nj"]
    top = gm.rank_parcels(rows, owners, 10)
    assert [r["parcel_id"] for r in top] == ["6", "2", "1"]                              # REAL basis only, best equity first
    assert top[0]["owner_parcels"] == 1 and top[1]["owner_parcels"] == 2
    assert [r["parcel_id"] for r in gm.rank_parcels(rows, owners, 10, "NOMINAL")] == ["3", "4", "5"]


def test_build_end_to_end_and_render(gm):
    rows = [row("1", owner_name="ALPHA LLC"), row("2", owner_name="ALPHA LLC", zip="48227"), row("3", owner_name="BRAVO LLC", assessed="20000")]
    fx = FakeFx({"1": ("2016-05-01", 7000.0), "2": ("2016-05-01", 21000.0)})
    res = gm.build(fx, rows, top=5)
    assert res["candidates"] == 2 and [r["parcel_id"] for r in res["kept"]] == ["1"]
    assert "ALPHA LLC" in gm.render_owners(res["owners"]) and "7,000" in gm.render_parcels(res["top"])


def test_it_sends_nothing_and_is_read_only(gm):
    src = Path(gm.__file__).read_text()
    for banned in ("smtplib", "send_message", "requests.post(", "os.system", "subprocess"):
        assert banned not in src
    assert "eng.Fetcher" in src
