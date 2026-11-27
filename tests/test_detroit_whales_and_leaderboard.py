"""NJ whale dossiers (scripts/nj_whale_dossiers.py) and the Detroit repeat-buyer leaderboard (scripts/detroit_buyer_leaderboard.py), against an in-memory fake of the
Assessor and blight-ticket layers. Every entity and street is invented; nothing here touches the network."""
from __future__ import annotations

import importlib
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def mods():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import detroit_blight_demo_engine as eng
        import detroit_buyer_leaderboard as lb
        import nj_whale_dossiers as wh
        importlib.reload(eng)
        return importlib.reload(wh), importlib.reload(lb)
    finally:
        sys.path.remove(str(ROOT / "scripts"))


MAIL = {"VFMT": ["400 NEW DOVER"], "UMBERTO": ["400 NEW DOVER"], "RUPA": ["19 WINDING WOODS"], "NEWMILFORD": ["312 LACEY"], "GRAND": ["132 BUCKINGHAM"]}   # invented stand-ins for the local file


def fam_of(wh, key):
    return next(f for f in wh.load_families(MAIL) if f.key == key)


def parcel(pid, **over):
    base = {"parcel_id": pid, "address": f"{pid} Test St", "zip_code": "48227", "taxpayer_1": "ACME HOMES LLC", "taxpayer_2": "", "taxpayer_address": "1 Main St",
            "taxpayer_city": "Newark", "taxpayer_state": "NJ", "taxpayer_zip_code": "07102", "property_class": "401", "property_class_description": "RESIDENTIAL-IMPROVED",
            "tax_status_description": "TAXABLE", "amt_assessed_value": 20000.0, "year_built": 1925.0, "total_floor_area": 1100.0, "sale_date": "2026-05-01", "amt_sale_price": 30000.0}
    base.update(over)
    return base


class FakeFetcher:
    """Answers the three query shapes the scripts use, from lists. Records every where clause."""

    def __init__(self, parcels=(), tickets=()):
        self.parcels, self.tickets, self.requests, self.wheres = list(parcels), list(tickets), 0, []

    def query(self, layer, params, *, max_rows=None, page=1000):
        self.requests += 1
        self.wheres.append((layer, params.get("where")))
        if layer == "tickets":
            import re
            ids = set(re.findall(r"'([^']+)'", params["where"].split("disposition")[0]))
            unpaid_only = "amt_balance_due>0" in params["where"]
            return [t for t in self.tickets if t["parcel_id"] in ids and (not unpaid_only or (t.get("amt_balance_due") or 0) > 0)]
        w = params["where"]
        out = []
        for p in self.parcels:
            names = f"{p.get('taxpayer_1') or ''} {p.get('taxpayer_2') or ''}".upper()
            addr = (p.get("taxpayer_address") or "").upper()
            if "LIKE" in w:
                import re
                needles = re.findall(r"LIKE '%([^%']+)%'", w)
                mails = re.findall(r"taxpayer_address\) LIKE '([^%']+)%'", w)
                if any(n in names for n in needles) or any(addr.startswith(m) for m in mails):
                    out.append(p)
            elif "IN (" in w and "taxpayer_1" in w:
                import re
                vals = set(re.findall(r"'([^']+)'", w))
                if (p.get("taxpayer_1") or "").upper() in vals:
                    out.append(p)
            elif "sale_date" in w:
                import re
                since = re.search(r"DATE '(\d{4}-\d{2}-\d{2})'", w).group(1)
                lo, hi = (int(x) for x in re.findall(r"amt_sale_price (?:>=|<=) (\d+)", w))
                if p.get("sale_date") and p["sale_date"] >= since and lo <= (p.get("amt_sale_price") or 0) <= hi and ("property_class = '401'" not in w or p.get("property_class") == "401"):
                    out.append(p)
        return out


def ticket(pid, bal=300.0):
    return {"parcel_id": pid, "amt_balance_due": bal, "ticket_issued_date": "2024-01-01", "zip_code": "48227"}


# -- whale dossiers ------------------------------------------------------------------------------------------------------------------
def test_family_matches_by_name_and_by_mailing_street_and_labels_the_basis(mods):
    wh, _ = mods
    fam = fam_of(wh, "VFMT")
    by_name = parcel("1", taxpayer_1="VFMT REALTY INVESTMENT GROUP LLC", taxpayer_address="9 Elsewhere", taxpayer_state="MI")
    typo = parcel("2", taxpayer_1="VFTM REALTY INVESTMENT GROUP LLC", taxpayer_address="9 Elsewhere")
    both = parcel("3", taxpayer_1="VFMT REALTY INVESTMENTS GROUP", taxpayer_address="400 NEW DOVER RD")
    mail_only = parcel("4", taxpayer_1="SOMEONE ELSE LLC", taxpayer_address="400 NEW DOVER ROAD")
    stranger = parcel("5", taxpayer_1="UNRELATED LLC", taxpayer_address="7 Other Rd")
    fx = FakeFetcher([by_name, typo, both, mail_only, stranger])
    rows = {r.parcel_id: r for r in wh.fetch_family(fx, fam)}
    assert set(rows) == {"1", "2", "3", "4"}                                 # the stranger is not a match
    assert rows["1"].basis == "NAME" and rows["2"].basis == "NAME" and rows["3"].basis == "BOTH" and rows["4"].basis == "MAIL"


def test_via_umberto_matches_the_company_never_an_individual_named_humberto_or_umberto(mods):
    wh, _ = mods
    fam = fam_of(wh, "UMBERTO")
    company = [parcel("1", taxpayer_1="VIA UMBERTO I LLC", taxpayer_address="9 Elsewhere"), parcel("2", taxpayer_1="VIA UMBERTO 1, LLC", taxpayer_address="9 Elsewhere")]
    people = [parcel("3", taxpayer_1="HUMBERTO, SAMPLE", taxpayer_address="9 Elsewhere"), parcel("4", taxpayer_1="SAMPLE UMBERTO", taxpayer_address="9 Elsewhere"),
              parcel("5", taxpayer_1="UMBERTO PEREZ SAMPLE", taxpayer_address="9 Elsewhere")]
    fx = FakeFetcher(company + people)
    got = {r.parcel_id for r in wh.fetch_family(fx, fam)}
    assert got == {"1", "2"}
    assert "LIKE '%VIA UMBERTO%'" in wh.where_for(fam) and "LIKE '%UMBERTO%'" not in wh.where_for(fam)
    assert wh.classify_basis(fam, people[0]) == "" and wh.classify_basis(fam, company[0]) in ("NAME", "BOTH")


def test_mailing_only_owner_prints_redacted_when_not_an_entity(mods):
    wh, _ = mods
    assert wh.redact("QUINN Q SAMPLE", "") == "[individual]"
    assert wh.redact("SAMPLE FAMILY LIVING TRUST", "") == "[estate / trust]"
    assert wh.redact("ACME HOMES LLC", "") == "ACME HOMES LLC"


def test_tickets_count_only_unpaid_default_judgments_on_the_family_parcels(mods):
    wh, _ = mods
    fx = FakeFetcher(tickets=[ticket("1", 100), ticket("1", 250), ticket("2", 0.0), ticket("9", 999)])
    tix = wh.fetch_tickets(fx, ["1", "2"])
    assert tix == {"1": {"tickets": 2, "balance": 350.0}}
    rows = [wh.Row("X", "1", "a", "48227", "n", "", "NAME", "", "NJ"), wh.Row("X", "2", "b", "48227", "n", "", "NAME", "", "NJ")]
    wh.attach_tickets(rows, tix)
    assert (rows[0].tickets, rows[0].balance, rows[1].tickets) == (2, 350.0, 0)


def test_summary_counts_only_what_the_rows_prove(mods):
    wh, _ = mods
    today = date(2026, 11, 27)
    rows = [wh.Row("X", "1", "a", "48227", "N", "", "NAME", "", "NJ", tickets=3, balance=900.0, assessed=10000, sale_date="2026-06-01", sale_price=30000),
            wh.Row("X", "2", "b", "48227", "N", "", "NAME", "", "NJ", tickets=0, assessed=5000, sale_date="2024-01-01", sale_price=20000),
            wh.Row("X", "3", "c", "48238", "N", "", "MAIL", "", "NJ", assessed=None, sale_date="", sale_price=None),
            wh.Row("X", "4", "d", "48238", "N", "", "BOTH", "", "NJ", assessed=1000, sale_date="2025-03-01", sale_price=10000)]
    s = wh.summarize(rows, today)
    assert (s["parcels"], s["blighted_parcels"], s["unpaid_tickets"], s["unpaid_dollars"]) == (4, 1, 3, 900.0)
    assert (s["last_sale_within_365d"], s["last_sale_within_730d"], s["last_sale_with_price"]) == (1, 2, 3)
    assert (s["name_basis"], s["mail_only"], s["median_last_price"], s["assessed_total"]) == (3, 1, 20000, 16000)
    assert s["zips"] == {"48227": 2, "48238": 2}


def test_clusters_merge_families_that_share_a_mailing_street_once(mods):
    wh, _ = mods
    r1 = wh.Row("VFMT", "1", "a", "48227", "VFMT X LLC", "", "NAME", "", "NJ", tickets=2, balance=100.0)
    r2 = wh.Row("VFMT", "2", "b", "48227", "VIA UMBERTO I LLC", "", "MAIL", "", "NJ", tickets=1, balance=50.0)
    r2b = wh.Row("UMBERTO", "2", "b", "48227", "VIA UMBERTO I LLC", "", "NAME", "", "NJ", tickets=1, balance=50.0)
    res = {"VFMT": {"family": fam_of(wh, "VFMT"), "rows": [r1, r2]},
           "UMBERTO": {"family": fam_of(wh, "UMBERTO"), "rows": [r2b]},
           "RUPA": {"family": fam_of(wh, "RUPA"), "rows": []}}
    cl = wh.clusters(res)
    assert len(cl) == 1 and cl[0]["families"] == ["VFMT", "UMBERTO"]
    assert cl[0]["summary"]["parcels"] == 2 and cl[0]["summary"]["unpaid_dollars"] == 150.0     # parcel 2 counted once


def test_build_end_to_end_and_the_where_clause_is_read_only_and_escaped(mods):
    wh, _ = mods
    fam = fam_of(wh, "RUPA")
    fx = FakeFetcher([parcel("10", taxpayer_1="RUPA INVESTMENTS LLC", taxpayer_address="19 WINDING WOODS WAY")], [ticket("10", 500)])
    res = wh.build(fx, [fam])
    assert res["RUPA"]["summary"]["unpaid_dollars"] == 500.0 and res["RUPA"]["rows"][0].basis == "BOTH"
    assert wh._like("taxpayer_1", "O'BRIEN") == "UPPER(taxpayer_1) LIKE '%O''BRIEN%'"          # a quote in a pattern is doubled, never raw
    assert "LIKE '%VFMT%'" in wh.where_for(fam_of(wh, "VFMT"))


def test_registry_urls_and_every_family_have_a_name_to_search(mods):
    wh, _ = mods
    assert wh.LARA_URL.startswith("https://mibusinessregistry.lara.state.mi.us/") and wh.NJ_DORES_URL.startswith("https://www.njportal.com/")
    assert {f.key for f in wh.FAMILIES} == {"VFMT", "UMBERTO", "RUPA", "NEWMILFORD", "GRAND"}
    assert all(f.registry_names for f in wh.FAMILIES)
    assert all(not f.mail_streets for f in wh.FAMILIES)                                        # no mailing street (possibly a home) is committed
    assert all(f.mail_streets for f in wh.load_families(MAIL))


def test_mail_streets_load_from_the_local_file_and_a_missing_file_means_name_only(mods, tmp_path):
    wh, _ = mods
    f = tmp_path / "m.json"
    f.write_text('{"RUPA": ["1 test lane"]}')
    loaded = {x.key: x.mail_streets for x in wh.load_families(path=f)}
    assert loaded["RUPA"] == ("1 TEST LANE",) and loaded["VFMT"] == ()
    assert all(not x.mail_streets for x in wh.load_families(path=tmp_path / "nope.json"))
    assert "WHERE" not in wh.where_for(wh.load_families(path=tmp_path / "nope.json")[0]) and "taxpayer_address" not in wh.where_for(wh.load_families(path=tmp_path / "nope.json")[0])


def test_no_street_address_of_a_taxpayer_is_in_the_committed_script(mods):
    wh, _ = mods
    src = Path(wh.__file__).read_text()
    for needle in ("NEW DOVER", "WINDING WOODS", "LACEY", "BUCKINGHAM"):
        assert needle not in src.upper()


# -- buyer leaderboard ---------------------------------------------------------------------------------------------------------------
def test_entity_key_merges_spelling_variants_and_typos(mods):
    _, lb = mods
    keys = {lb.norm_entity(n) for n in ("VFMT Realty Investment Group LLC", "VFMT REALTY INVESTMENTS GROUP, LLC.", "VFTM REALTY INVESTMENT GROUP LLC", "vmft realty investment group")}
    assert len(keys) == 1
    assert lb.norm_entity("VIA UMBERTO 1 LLC") == lb.norm_entity("Via Umberto I, LLC")
    assert lb.norm_entity("ACME HOMES LLC") != lb.norm_entity("ACME HOLDINGS LLC")
    assert lb.norm_entity("HOMES ACME LLC") == lb.norm_entity("ACME HOMES, LLC")                 # word order and the legal suffix never split one entity


def test_only_private_entities_count(mods):
    _, lb = mods
    assert lb.private_entity({"taxpayer_1": "ACME HOMES LLC"})
    assert not lb.private_entity({"taxpayer_1": "DETROIT LAND BANK AUTHORITY"})
    assert not lb.private_entity({"taxpayer_1": "SAMPLE ZEBRA J"})
    assert not lb.private_entity({"taxpayer_1": "WAYNE COUNTY TREASURER"})
    assert not lb.private_entity({"taxpayer_1": "REALTOKEN HOLDINGS LLC"})
    assert not lb.private_entity({"taxpayer_1": "BIG BANK MORTGAGE LLC"})


def test_sale_date_accepts_the_iso_string_the_layer_returns(mods):
    _, lb = mods
    assert lb._epoch_date("2026-02-13") == "2026-02-13"
    assert lb._epoch_date(1771200000000).startswith("2026-")
    assert lb._epoch_date(None) == "" and lb._epoch_date("") == ""


def test_group_flags_package_deeds_and_votes_on_mailing(mods):
    _, lb = mods
    recs = [parcel(str(i), taxpayer_1="ACME HOMES LLC", sale_date="2026-06-01", amt_sale_price=50000.0) for i in range(3)]
    recs.append(parcel("9", taxpayer_1="ACME HOMES, LLC", sale_date="2026-07-01", amt_sale_price=42000.0, taxpayer_state="MI", taxpayer_city="Detroit"))
    recs.append(parcel("8", taxpayer_1="SAMPLE ZEBRA J"))
    recs += [parcel("p1", taxpayer_1="DUO LLC", sale_date="2026-06-01", amt_sale_price=40000.0), parcel("p2", taxpayer_1="DUO LLC", sale_date="2026-06-01", amt_sale_price=40000.0)]
    g = lb.group(recs)
    assert [b["bulk"] for b in g[lb.norm_entity("DUO LLC")]["buys"]] == [False, False]           # a pair at one price is two houses, not a package deed
    assert set(g) == {lb.norm_entity("ACME HOMES LLC"), lb.norm_entity("DUO LLC")}
    buys = g[lb.norm_entity("ACME HOMES LLC")]["buys"]
    assert [b["bulk"] for b in buys] == [True, True, True, False]


def test_board_ranks_by_buys_then_recency_and_flags_focus_zips_and_nj(mods):
    _, lb = mods
    recs = []
    for i in range(3):
        recs.append(parcel(f"a{i}", taxpayer_1="ALPHA LLC", zip_code="48205", sale_date=f"2026-0{i + 1}-10", amt_sale_price=20000.0 + i * 1000, taxpayer_state="NJ", taxpayer_city="Edison"))
    for i in range(3):
        recs.append(parcel(f"b{i}", taxpayer_1="BRAVO LLC", zip_code="48219", sale_date=f"2026-0{i + 4}-10", amt_sale_price=60000.0 + i * 1000, taxpayer_state="MI", taxpayer_city="Detroit"))
    recs.append(parcel("c0", taxpayer_1="CHARLIE LLC", zip_code="48227", sale_date="2026-09-01", amt_sale_price=50000.0))
    rows = lb.board(lb.group(recs), top=10, min_buys=2)
    assert [r["entity"] for r in rows] == ["BRAVO LLC", "ALPHA LLC"]                          # equal buys: the more recent buyer first; the one-off is off the list
    alpha = rows[1]
    assert alpha["nj"] and alpha["focus"] == ["48205"] and alpha["median"] == 21000.0 and (alpha["min"], alpha["max"]) == (20000.0, 22000.0)
    assert alpha["latest"] == "2026-03-10" and alpha["zips"] == [("48205", 3)]
    text = lb.render(rows)
    assert "48205*" in text and "NJ BUYER" in text and "BRAVO LLC" in text.splitlines()[1]


def test_dual_side_blight_counts_tickets_on_every_parcel_the_entity_owns(mods):
    _, lb = mods
    bought = [parcel("p1", taxpayer_1="ALPHA LLC"), parcel("p2", taxpayer_1="ALPHA LLC", sale_date="2026-06-01")]
    owns_more = bought + [parcel("p3", taxpayer_1="ALPHA LLC", sale_date="2019-01-01")]
    fx = FakeFetcher(owns_more, [ticket("p3", 700), ticket("p3", 300), ticket("zz", 50)])
    ents = lb.group(bought)
    rows = lb.board(ents, top=5, min_buys=2)
    lb.dual_side(fx, rows, ents)
    assert rows[0]["dual"] and (rows[0]["dual_parcels"], rows[0]["dual_tickets"], rows[0]["dual_dollars"], rows[0]["owned_parcels"]) == (1, 2, 1000.0, 3)
    clean = lb.board(lb.group(bought), top=5, min_buys=2)
    lb.dual_side(FakeFetcher(owns_more, []), clean, ents)
    assert not clean[0]["dual"]


def test_build_filters_price_window_class_and_land_bank_end_to_end(mods):
    _, lb = mods
    today = date(2026, 11, 27)
    ps = [parcel("1", taxpayer_1="ALPHA LLC", sale_date="2026-10-01", amt_sale_price=30000.0), parcel("2", taxpayer_1="ALPHA LLC", sale_date="2026-09-01", amt_sale_price=31000.0),
          parcel("3", taxpayer_1="ALPHA LLC", sale_date="2026-09-01", amt_sale_price=200000.0),                 # too expensive
          parcel("4", taxpayer_1="ALPHA LLC", sale_date="2024-01-01", amt_sale_price=30000.0),                  # too old
          parcel("5", taxpayer_1="ALPHA LLC", sale_date="2026-09-01", amt_sale_price=30000.0, property_class="402"),
          parcel("6", taxpayer_1="DETROIT LAND BANK AUTHORITY", sale_date="2026-09-01", amt_sale_price=30000.0),
          parcel("7", taxpayer_1="DETROIT LAND BANK AUTHORITY", sale_date="2026-08-01", amt_sale_price=30000.0)]
    res = lb.build(FakeFetcher(ps), days=365, today=today, top=5)
    assert [(r["entity"], r["buys"]) for r in res["rows"]] == [("ALPHA LLC", 2)]
    assert res["since"] == "2025-11-27" and res["records"] == 4


def test_the_scripts_send_nothing_and_use_only_the_read_only_fetcher(mods):
    wh, lb = mods
    for mod in (wh, lb):
        src = Path(mod.__file__).read_text()
        for banned in ("smtplib", "send_message", "requests.post(", "os.system", "subprocess"):
            assert banned not in src
        assert "eng.Fetcher" in src
