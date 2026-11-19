"""scripts/harvest_nj_civilview.py: the CivilView sheriff-sale harvester, offline (2026-11-19).

Every page comes from tests/fixtures/civilview/harvest/ (hand-built, invented names and numbers: Monmouth with a status
column, Bergen without one, plus the SalesWeb landing page). No test touches the network or the real database: the live
fetcher gets a fake session, the stop list a throwaway SQLite file, and every output goes to tmp_path."""
from __future__ import annotations

import csv
import json
import os
import re
import shutil
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agents.scrapers.nj_tax_assessment_agent import mailing_key
from agents.scrapers.sheriff_sale_agent import BASE
from core.http import FetchError
from scripts import harvest_nj_civilview as hv

FIX = Path(__file__).parent / "fixtures" / "civilview" / "harvest"
TODAY = date(2026, 11, 18)
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)

# every defendant name in the fixtures (invented); none may reach the CSV or the status file
DEFENDANTS = ["ZULU PAPA", "YANKEE WHISKEY", "XRAY VICTOR", "UNIFORM TANGO", "SIERRA ROMEO", "QUEBEC PAPA", "OSCAR NOVEMBER",
              "MIKE LIMA", "KILO JULIET", "INDIA HOTEL", "GOLF FOXTROT", "ECHO DELTA", "CHARLIE BRAVO", "ALPHA ZULU",
              "WHISKEY ECHO", "VICTOR UNIFORM", "TANGO SIERRA", "ROMEO QUEBEC", "Quincy Q Sampleton"]
PERSON_TOKENS = sorted({t.upper() for d in DEFENDANTS for t in d.split() if len(t) >= 4})

MONMOUTH_KEPT = {"F-26000101", "F-26000103", "F-26000111", "F-26000112", "F-26000114"}
BERGEN_KEPT = {"F-26000201", "F-26000203"}


# -- helpers -------------------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _status_file_in_tmp(tmp_path, monkeypatch):
    """The refusal status is one fixed file per host: no test may touch the real one (data/overnight_drops/)."""
    monkeypatch.setattr(hv, "STATUS_PATH", tmp_path / "civilview.status.json")


def run(tmp_path, *extra, fetch=None, name="leads.csv"):
    """main() on the fixture directory (or a given fetcher); returns (exit code, out path, stdout lines)."""
    out = tmp_path / name
    argv = ["--out", str(out), "--no-db", *extra]
    if fetch is None:
        argv += ["--fixture-dir", str(FIX)]
    rc = hv.main(argv, fetcher=fetch, today=TODAY, now=NOW)
    return rc, out


def read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def harvest_fixtures(*counties, **kw):
    pairs = [(n, hv.CIVILVIEW_NJ_COUNTIES[n]) for n in (counties or ("Monmouth", "Bergen"))]
    return hv.harvest(pairs, hv.FixtureFetcher(FIX), today=TODAY, now=NOW, **kw)


def copy_fixtures(tmp_path) -> Path:
    dest = tmp_path / "fx"
    shutil.copytree(FIX, dest)       # ~40 KB
    return dest


class Delegate:
    """A fetcher that wraps the fixture fetcher (not a FixtureFetcher subclass, so main() treats it as live)."""

    def __init__(self, directory=FIX, refuse_list_for=None, refuse_detail_for=None, fail_detail=None, refuse_landing=False):
        self.inner = hv.FixtureFetcher(directory)
        self.refuse_list_for = refuse_list_for
        self.refuse_detail_for = refuse_detail_for
        self.fail_detail = fail_detail
        self.refuse_landing = refuse_landing
        self.detail_calls: list[str] = []
        self.requests_made = 0

    def landing_page(self):
        if self.refuse_landing:
            raise hv.Refused("landing page answered HTTP 403")
        return self.inner.landing_page()

    def list_page(self, county, county_id, fresh=False):
        if county == self.refuse_list_for:
            raise hv.Refused(f"{hv.HOST} answered HTTP 403 for {county}")
        self.requests_made += 1
        return self.inner.list_page(county, county_id, fresh)

    def detail_page(self, county, listing):
        self.detail_calls.append(listing.sheriff_number)
        if listing.sheriff_number == self.refuse_detail_for:
            raise hv.Refused("detail page answered HTTP 403")
        if listing.sheriff_number == self.fail_detail:
            raise FetchError("GET detail -> HTTP 404", 404)
        self.requests_made += 1
        return self.inner.detail_page(county, listing)


# -- county ids ----------------------------------------------------------------------------------------------------
def test_county_ids_unique_and_the_operators_two():
    ids = list(hv.CIVILVIEW_NJ_COUNTIES.values())
    assert len(ids) == len(set(ids)) == 17
    assert hv.CIVILVIEW_NJ_COUNTIES["Monmouth"] == 8 and hv.CIVILVIEW_NJ_COUNTIES["Middlesex"] == 73
    assert hv.DEFAULT_COUNTY_IDS == (8, 73)
    # the landing page's non-NJ decoys (Sussex DE 12, XYZ County 13, Kent DE 4) are not in the table
    assert not {12, 13, 4} & set(ids)


def test_constant_matches_the_saved_landing_page():
    found = hv.parse_landing_nj_counties((FIX / "landing.html").read_text())
    assert found == hv.CIVILVIEW_NJ_COUNTIES
    assert found["Monmouth"] == 8 and found["Middlesex"] == 73
    for decoy in ("Allen", "Kent", "Lehigh", "Philadelphia", "Sussex, DE", "XYZ County"):
        assert decoy not in found


def test_four_counties_not_on_civilview_and_all_21_are_covered():
    assert set(hv.NJ_COUNTIES_NOT_ON_CIVILVIEW) == {"Mercer", "Somerset", "Sussex", "Warren"}
    assert not set(hv.NJ_COUNTIES_NOT_ON_CIVILVIEW) & set(hv.CIVILVIEW_NJ_COUNTIES)
    assert len(hv.NJ_COUNTY_NAMES) == 21
    for why in hv.NJ_COUNTIES_NOT_ON_CIVILVIEW.values():
        assert why


def test_resolve_counties_by_id_and_name_and_refusals():
    assert hv.resolve_counties("8,73", hv.CIVILVIEW_NJ_COUNTIES) == [("Monmouth", 8), ("Middlesex", 73)]
    assert hv.resolve_counties("middlesex county, Monmouth, 73", hv.CIVILVIEW_NJ_COUNTIES) == [("Middlesex", 73),
                                                                                                ("Monmouth", 8)]
    assert hv.resolve_counties("Cape May", hv.CIVILVIEW_NJ_COUNTIES) == [("Cape May", 52)]
    with pytest.raises(ValueError, match="CivilView"):
        hv.resolve_counties("Mercer County", hv.CIVILVIEW_NJ_COUNTIES)
    with pytest.raises(ValueError, match="not an NJ CivilView county"):
        hv.resolve_counties("12", hv.CIVILVIEW_NJ_COUNTIES)
    with pytest.raises(ValueError, match="unknown NJ county"):
        hv.resolve_counties("Atlantis", hv.CIVILVIEW_NJ_COUNTIES)
    with pytest.raises(ValueError, match="no counties"):
        hv.resolve_counties(" , ", hv.CIVILVIEW_NJ_COUNTIES)


# -- status classification -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("status, sale, expected", [
    ("Scheduled", date(2026, 12, 7), "scheduled"),
    ("Scheduled - Foreclosure", date(2026, 12, 7), "scheduled"),
    ("Adjournment Defendant", date(2027, 1, 11), "adjourned"),
    ("Adjourned - Court", date(2027, 1, 11), "adjourned"),
    ("Court Ordered Plaintiff Adjournment", date(2027, 1, 25), "adjourned"),
    ("Adjournment Plaintiff", None, "adjourned_undated"),
    ("Cancelled", date(2026, 12, 7), "cancelled"),
    ("Purchased - 3rd Party", date(2026, 9, 8), "sold"),
    ("Bidder Paid", date(2026, 9, 8), "sold"),
    ("Redeemed", date(2026, 12, 7), "redeemed"),
    ("Bankrupt", date(2026, 12, 21), "stayed"),
    ("Bankruptcy", date(2026, 12, 21), "stayed"),
    ("Bankruptcy Dismissed", date(2026, 12, 21), "scheduled"),
    ("Scheduled", date(2026, 11, 9), "past"),
    ("Adjournment Plaintiff", date(2026, 11, 2), "past"),
    ("", date(2026, 12, 4), "open"),
    (None, None, "open"),
    ("", date(2026, 11, 2), "past"),
    ("Something New", date(2026, 12, 4), "unknown"),
])
def test_classify_status(status, sale, expected):
    assert hv.classify_status(status, sale, TODAY) == expected


def test_a_sale_dated_today_is_still_live():
    assert hv.classify_status("Scheduled", TODAY, TODAY) == "scheduled"


def test_detail_status_header_and_monmouth_history_order():
    # Camden / Middlesex / Bergen style: "(Current Status: X - date)"
    s, d = hv.detail_current_status((FIX / "detail_9100002.html").read_text())
    assert (s, d) == ("Cancelled", date(2026, 11, 16))
    # Monmouth: no header, newest row first -> the latest date wins
    s, d = hv.detail_current_status((FIX / "detail_9000014.html").read_text())
    assert (s, d) == ("Court Ordered Plaintiff Adjournment", date(2027, 1, 25))
    # oldest first with no header: the last row wins
    html = ("<table><tr><th>Status</th><th>Date</th></tr><tr><td>Scheduled</td><td>9/1/2026</td></tr>"
            "<tr><td>Adjourned</td><td>10/1/2026</td></tr></table>")
    assert hv.detail_current_status(html) == ("Adjourned", date(2026, 10, 1))
    assert hv.detail_current_status("<p>nothing here</p>") == (None, None)


# -- property classification ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("address, text, flagged", [
    ("12 MAIN STREET", "single family dwelling, occupied", False),
    ("12 MAIN STREET", "COMMERCIAL PROPERTY - ONE STORY RETAIL BUILDING", True),
    ("12 MAIN STREET", "VACANT LAND, 2.1 ACRES, NO BUILDINGS", True),
    ("12 MAIN STREET", "mixed-use building, store on the first floor", True),
    ("12 MAIN STREET", "MIXED USE: apartment over a salon", True),
    ("12 MAIN STREET", "Unimproved lot", True),
    ("LOT 4 BLOCK 22", "", True),
    ("BLOCK 9 LOT 2", "", True),
    ("NO STREET ADDRESS", "", True),
    ("12 MAIN STREET", "DEFENDANT(S): ACME FARM LAND LLC\nsingle family dwelling", False),
    ("12 MAIN STREET", "PLAINTIFF - Retail Credit Union\nsingle family dwelling", False),
    ("12 MAIN STREET", "at 1:30 P.M. prevailing time at The Sample Restaurant & Hotel, New Brunswick to wit: a dwelling",
     False),
])
def test_non_residential_reason(address, text, flagged):
    assert bool(hv.non_residential_reason(address, text)) is flagged


# -- address splitting ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw, expected", [
    ("17 FICTION AVENUE FREEHOLD NJ 07728", ("17 FICTION AVENUE", "FREEHOLD", "07728")),
    ("5 PARK AVENUE EDISON NJ 08817", ("5 PARK AVENUE", "EDISON", "08817")),
    ("12 MAIN STREET PARK RIDGE NJ 07656", ("12 MAIN STREET", "PARK RIDGE", "07656")),
    ("30 ELM TERRACE ASBURY PARK NJ 07712", ("30 ELM TERRACE", "ASBURY PARK", "07712")),
    ("88 ORCHARD WAY UNIT 4B LONG BRANCH NJ 07740", ("88 ORCHARD WAY UNIT 4B", "LONG BRANCH", "07740")),
    ("12 OAK ST, EDISON, NJ 08817", ("12 OAK ST", "EDISON", "08817")),
    ("3723 VICTORIA ROAD AKA 37-23 VICTORIA ROAD FAIR LAWN NJ 07410", ("3723 VICTORIA ROAD", "FAIR LAWN", "07410")),
    ("17 FICTION AVENUE\nFREEHOLD NJ 07728", ("17 FICTION AVENUE", "FREEHOLD", "07728")),
    ("2 SAMPLE LN EAST BRUNSWICK NJ", ("2 SAMPLE LN", "EAST BRUNSWICK", "")),
    # no street-type word: the whole body stays the street and the city is left blank rather than guessed
    ("100 ROUTE 35 NORTH MIDDLETOWN NJ 07748", ("100 ROUTE 35 NORTH MIDDLETOWN", "", "07748")),
    ("55 BROADWAY JERSEY CITY NJ 07306", ("55 BROADWAY JERSEY CITY", "", "07306")),
    ("", ("", "", "")),
    (None, ("", "", "")),
])
def test_split_address(raw, expected):
    assert hv.split_address(raw) == expected


# -- plaintiff, scrub ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("plaintiff, expected", [
    ("EXAMPLE BANK, N.A.", "EXAMPLE BANK, N.A."),
    ("EXAMPLE MORTGAGE TRUST 2026-A", "EXAMPLE MORTGAGE TRUST 2026-A"),
    ("SAMPLE FEDERAL CREDIT UNION", "SAMPLE FEDERAL CREDIT UNION"),
    ("TESTVILLE HOMEOWNERS ASSOCIATION, INC.", "TESTVILLE HOMEOWNERS ASSOCIATION, INC."),
    ("SAMPLE FUNDING LLC", "SAMPLE FUNDING LLC"),
    ("Quincy Q Sampleton", "[individual]"),
    ("QUINCY SAMPLETON AND PAT SAMPLETON", "[individual]"),
    ("", ""),
    (None, ""),
])
def test_plaintiff_is_an_institution_label_or_individual(plaintiff, expected):
    assert hv.plaintiff_label(plaintiff) == expected


def test_scrub_removes_defendant_fragments_emails_and_phone_shapes():
    frags = hv.defendant_fragments("ZULU PAPA, ET ALS.", "ECHO DELTA AND KILO JULIET")
    assert "ZULU PAPA" in frags and "ECHO DELTA" in frags and "KILO JULIET" in frags
    out = hv.scrub("c/o Zulu Papa 17 FICTION AVENUE", frags)
    assert "papa" not in out.lower() and "[redacted]" in out
    out = hv.scrub("SAMPLE LAW GROUP LLC lawyer@firm.example 201-555-0100", [])
    assert "@" not in out and "555" not in out and out.startswith("SAMPLE LAW GROUP LLC")
    for phone in ("(201) 555-0100", "201.555.0100", "201 555-0100", "1-201-555-0100", "+1 201 555 0100"):
        assert "555" not in hv.scrub(f"Law Office {phone}", []), phone
    # numbers that are not phones stay: dockets, sheriff numbers, ZIPs, street numbers, bare digit runs
    for keep in ("F00100101", "F-26000101", "F-012345-24", "07728", "3723 VICTORIA ROAD", "12000000000"):
        assert hv.scrub(keep, []) == keep


# -- liens ---------------------------------------------------------------------------------------------------------
def test_prior_liens_from_a_monmouth_style_notice():
    text = ("Prior lien(s): Subject to additional 6% penalty for balances over $10,000.00 Sewer lien (cert. no.: 25-00002) "
            "with redemption figures in the approx. amount of $12,000.50. 2026 1st Quarter taxes past due in the approx. "
            "amount of $3,100.25. *Subject to any unpaid taxes.")
    assert hv.prior_liens_from_notice(text) == 15100.75       # the $10,000 penalty threshold is not a lien
    assert hv.prior_liens_from_notice("no liens are mentioned") is None
    assert hv.prior_liens_from_notice("Prior lien(s): none of record.") is None


# -- detail pages --------------------------------------------------------------------------------------------------
def test_detail_with_upset_payoff_and_taxes_is_parsed():
    d = hv.parse_detail((FIX / "detail_9000001.html").read_text())
    assert d.found and d.docket == "F00100101"
    assert d.upset_amount == 412500.00                # the notice's stated upset
    assert d.payoff_estimate == 412500.00             # the highest of upset / judgment
    assert d.prior_liens == 6150.40                   # "subject to approximately $X ... taxes, water"
    assert d.attorney == "SAMPLE LAW GROUP LLC"
    assert d.non_residential is None
    assert (d.status, d.status_date) == ("Scheduled", date(2026, 12, 7))   # Monmouth: no header, history table
    assert d.defendant_text.startswith("ZULU PAPA")         # kept only to scrub and to flag defendant_present


def test_detail_prior_liens_sum_and_judgment_only_payoff():
    d = hv.parse_detail((FIX / "detail_9000011.html").read_text())
    assert d.upset_amount is None and d.payoff_estimate == 310450.00 and d.prior_liens == 15100.75
    d = hv.parse_detail((FIX / "detail_9000003.html").read_text())
    assert d.upset_amount is None and d.payoff_estimate == 9870.00 and d.prior_liens is None


def test_detail_flags_commercial_and_vacant_land_and_bergen_upset_field():
    assert hv.parse_detail((FIX / "detail_9000006.html").read_text()).non_residential
    assert hv.parse_detail((FIX / "detail_9000008.html").read_text()).non_residential
    d = hv.parse_detail((FIX / "detail_9100001.html").read_text())      # Bergen: "Approx. Upset*" and an Address field
    assert d.upset_amount == 301250.00 and d.docket == "F00200201" and d.status == "Scheduled"
    assert hv.parse_detail("<html><body>nothing</body></html>").found is False


# -- the harvest: which rows survive -------------------------------------------------------------------------------
def test_mixed_status_list_exports_only_active_residential_rows():
    res = harvest_fixtures()
    got = {(r.county, r.sheriff_number) for r in res.rows}
    assert got == {("Monmouth", s) for s in MONMOUTH_KEPT} | {("Bergen", s) for s in BERGEN_KEPT}
    assert res.counts["listed"] == 18 and res.counts["exported"] == 7
    assert res.dropped == {"status:cancelled": 2, "status:sold": 1, "status:redeemed": 1, "status:stayed": 1,
                           "status:adjourned_undated": 1, "status:past": 2, "non_residential": 3}
    by = {r.sheriff_number: r for r in res.rows}
    assert by["F-26000101"].status == "scheduled" and by["F-26000103"].status == "adjourned"
    assert by["F-26000203"].status == "adjourned"         # Bergen: the status came from the detail page
    # one reason per kind of drop
    dropped = set()
    for n in ("F-26000102", "F-26000104", "F-26000105", "F-26000109", "F-26000110", "F-26000113",
              "F-26000106", "F-26000107", "F-26000108", "F-26000202", "F-26000204"):
        assert n not in by
        dropped.add(n)
    assert len(dropped) == 11


def test_adjourned_with_a_date_is_kept_and_without_a_date_is_dropped():
    res = harvest_fixtures("Monmouth")
    by = {r.sheriff_number: r for r in res.rows}
    assert by["F-26000103"].sale_date == date(2027, 1, 11)         # adjourned WITH its new date
    assert "F-26000110" not in by                                 # "Adjournment Plaintiff" with no date
    assert res.dropped["status:adjourned_undated"] == 1


def test_status_keep_widens_or_narrows_the_export():
    res = harvest_fixtures("Monmouth", status_keep=("scheduled",))
    assert {r.sheriff_number for r in res.rows} == {"F-26000101", "F-26000111", "F-26000112"}
    res = harvest_fixtures("Monmouth", status_keep=("scheduled", "adjourned", "cancelled"))
    assert "F-26000102" in {r.sheriff_number for r in res.rows}


def test_mixed_use_in_a_notice_is_dropped(tmp_path):
    fx = copy_fixtures(tmp_path)
    p = fx / "detail_9000001.html"
    html = p.read_text()
    assert "All that certain lot" in html
    p.write_text(html.replace("All that certain lot", "MIXED-USE BUILDING, retail store on the first floor. All that certain lot"))
    res = hv.harvest([("Monmouth", 8)], hv.FixtureFetcher(fx), today=TODAY, now=NOW)
    assert "F-26000101" not in {r.sheriff_number for r in res.rows}
    assert res.dropped["non_residential"] == 4


def test_a_defendant_name_inside_other_fields_is_redacted(tmp_path):
    fx = copy_fixtures(tmp_path)
    p = fx / "detail_9000001.html"
    html = p.read_text()
    assert "SAMPLE LAW GROUP LLC" in html
    # attorney line carries the defendant's name, an e-mail and a phone
    p.write_text(html.replace("<div class=\"sale-detail-value\">\nSAMPLE LAW GROUP LLC",
                              "<div class=\"sale-detail-value\">\nZULU PAPA c/o SAMPLE LAW GROUP LLC lawyer@firm.example "
                              "201-555-0100"))
    res = hv.harvest([("Monmouth", 8)], hv.FixtureFetcher(fx), today=TODAY, now=NOW)
    row = next(r for r in res.rows if r.sheriff_number == "F-26000101")
    assert "ZULU" not in row.attorney.upper() and "@" not in row.attorney and "555" not in row.attorney
    assert "[redacted]" in row.attorney


# -- no person's name anywhere -------------------------------------------------------------------------------------
def test_no_defendant_or_person_name_in_the_csv_or_status(tmp_path):
    rc, out = run(tmp_path, "--counties", "8,7", name="leads.csv")
    assert rc == 0
    text = out.read_text(encoding="utf-8")
    low = text.lower()
    for d in DEFENDANTS:
        assert d.lower() not in low, d
    for tok in PERSON_TOKENS:
        assert not re.search(rf"\b{re.escape(tok.lower())}\b", low), tok
    rows = read_csv(out)
    assert rows and all(r["defendant_present"] == "true" for r in rows)
    assert "defendant" not in hv.COLUMNS and "defendant_name" not in hv.COLUMNS
    # the individual plaintiff is a label, never a name
    by = {r["sheriff_number"]: r for r in rows}
    assert by["F-26000111"]["plaintiff"] == "[individual]"
    assert "sampleton" not in low
    # a live-style run also writes a status file: it must be clean too
    run(tmp_path, "--counties", "8", fetch=Delegate(), name="live.csv")
    status = (tmp_path / "civilview.status.json").read_text().lower()
    for tok in PERSON_TOKENS:
        assert not re.search(rf"\b{re.escape(tok.lower())}\b", status), tok


def test_plaintiffs_are_lender_or_association_labels_only():
    res = harvest_fixtures()
    allowed = re.compile(r"\b(?:BANK|TRUST|CREDIT UNION|ASSOCIATION|FUNDING)\b|^\[individual\]$")
    assert res.rows
    for r in res.rows:
        assert allowed.search(r.plaintiff), r.plaintiff


# -- CSV shape -----------------------------------------------------------------------------------------------------
def test_csv_header_equals_columns_and_rows_sort_by_sale_date(tmp_path):
    rc, out = run(tmp_path, "--counties", "8,7")
    assert rc == 0
    with out.open(newline="", encoding="utf-8") as fh:
        reader = csv.reader(fh)
        header = next(reader)
    assert tuple(header) == hv.COLUMNS
    rows = read_csv(out)
    assert len(rows) == 7
    dates = [r["sale_date"] for r in rows]
    assert dates == sorted(dates) and dates[0] == "2026-12-04" and dates[-1] == "2027-01-25"
    # ties on a date: county, then sheriff number
    same = [(r["county"], r["sheriff_number"]) for r in rows if r["sale_date"] == "2026-12-07"]
    assert same == sorted(same)
    first = rows[0]
    assert first["address"] == "10 SAMPLE AVENUE" and first["city"] == "GARFIELD" and first["zip"] == "07026"
    assert first["upset_amount"] == "301250.00" and first["scraped_at"] == "2026-11-18T12:00:00Z"
    assert first["source_url"] == f"{BASE}/Sales/SaleDetails?PropertyId=9100001"
    mon = next(r for r in rows if r["sheriff_number"] == "F-26000101")
    assert (mon["upset_amount"], mon["payoff_estimate"], mon["prior_liens"], mon["docket"]) == (
        "412500.00", "412500.00", "6150.40", "F00100101")
    condo = next(r for r in rows if r["sheriff_number"] == "F-26000112")      # no detail fixture: the list alone
    assert condo["address"] == "88 ORCHARD WAY UNIT 4B" and condo["city"] == "LONG BRANCH" and condo["upset_amount"] == ""
    assert not list(tmp_path.glob("*.tmp"))


def test_write_csv_replaces_atomically_and_leaves_no_temp_file(tmp_path):
    out = tmp_path / "sub" / "x.csv"
    hv.write_csv(out, [])
    assert out.read_text().strip() == ",".join(hv.COLUMNS)
    hv.write_csv(out, harvest_fixtures("Bergen").rows)
    assert len(read_csv(out)) == 2
    assert [p.name for p in out.parent.iterdir()] == ["x.csv"]


# -- dry run, refusals, outages ------------------------------------------------------------------------------------
def test_dry_run_writes_nothing(tmp_path, capsys):
    rc, out = run(tmp_path, "--counties", "8,7", "--dry-run")
    assert rc == 0 and not out.exists()
    assert list(tmp_path.iterdir()) == []
    assert "Dry run: no CSV or status file written." in capsys.readouterr().out
    # a live-style (non-fixture) dry run writes no status file either
    rc, out = run(tmp_path, "--counties", "8", "--dry-run", fetch=Delegate())
    assert rc == 0 and list(tmp_path.iterdir()) == []


def test_a_refusal_stops_cleanly_keeps_rows_read_and_pauses_live_runs(tmp_path, capsys, monkeypatch):
    # Monmouth is read in full, then Bergen answers 403
    rc, out = run(tmp_path, "--counties", "8,7", fetch=Delegate(refuse_list_for="Bergen"))
    assert rc == 0
    said = capsys.readouterr().out
    assert "REFUSED" in said and "no retry, no workaround" in said
    rows = read_csv(out)
    assert {r["sheriff_number"] for r in rows} == MONMOUTH_KEPT          # the rows already read are exported
    st = json.loads((tmp_path / "civilview.status.json").read_text())
    assert st["refused"] and st["refused_at"] == "2026-11-18T12:00:00Z" and st["rows"] == 5
    assert any("STOPPED" in n for n in st["notes"])

    # the next live run inside the pause makes no request at all: a LiveFetcher would be a bug
    def boom(*a, **k):
        raise AssertionError("a paused run must not build a live fetcher")
    monkeypatch.setattr(hv, "LiveFetcher", boom)
    before = out.read_text()
    rc = hv.main(["--out", str(out), "--no-db"], today=TODAY, now=NOW.replace(hour=14))
    assert rc == 0 and "Paused" in capsys.readouterr().out and out.read_text() == before
    # --cooldown-hours 0 lifts the pause (and would then build the live fetcher)
    with pytest.raises(AssertionError, match="paused run"):
        hv.main(["--out", str(out), "--no-db", "--cooldown-hours", "0"], today=TODAY, now=NOW.replace(hour=14))
    # 25 hours later the pause is over
    with pytest.raises(AssertionError, match="paused run"):
        hv.main(["--out", str(out), "--no-db"], today=TODAY, now=datetime(2026, 11, 19, 13, tzinfo=timezone.utc))


def test_a_refusal_with_nothing_collected_leaves_the_earlier_csv_alone(tmp_path, capsys):
    out = tmp_path / "leads.csv"
    out.write_text("earlier,good,export\n")
    rc, _ = run(tmp_path, "--counties", "8,7", fetch=Delegate(refuse_list_for="Monmouth"))
    assert rc == 0 and out.read_text() == "earlier,good,export\n"
    assert "No CSV written" in capsys.readouterr().out
    assert json.loads((tmp_path / "civilview.status.json").read_text())["refused"]


def test_a_refusal_on_a_detail_page_keeps_earlier_rows(tmp_path):
    res = hv.harvest([("Monmouth", 8), ("Bergen", 7)], Delegate(refuse_detail_for="F-26000111"), today=TODAY, now=NOW)
    assert res.refused and "403" in res.refused
    assert {r.sheriff_number for r in res.rows} == {"F-26000101", "F-26000103"}    # read before the refusal
    assert not any(r.county == "Bergen" for r in res.rows)                          # never requested


def test_a_failing_detail_page_does_not_stop_the_run():
    d = Delegate(fail_detail="F-26000101")                  # a stale PropertyId answers 404
    res = hv.harvest([("Monmouth", 8)], d, today=TODAY, now=NOW)
    assert res.counts["detail_errors"] == 1 and not res.refused
    row = next(r for r in res.rows if r.sheriff_number == "F-26000101")
    assert row.upset_amount is None and row.address == "17 FICTION AVENUE"       # judged on the list page alone
    assert {r.sheriff_number for r in res.rows} == MONMOUTH_KEPT


def test_a_county_list_that_keeps_failing_skips_only_that_county():
    class Broken(Delegate):
        def list_page(self, county, county_id, fresh=False):
            if county == "Monmouth":
                raise FetchError("GET list -> HTTP 500", 500)
            return super().list_page(county, county_id, fresh)
    res = hv.harvest([("Monmouth", 8), ("Bergen", 7)], Broken(), today=TODAY, now=NOW)
    assert {r.sheriff_number for r in res.rows} == BERGEN_KEPT
    assert res.counts["county_errors"] == 1 and any("Monmouth" in n and "skipped" in n for n in res.notes)


def test_network_down_keeps_rows_and_exits_zero(tmp_path, capsys):
    class Down(Delegate):
        def list_page(self, county, county_id, fresh=False):
            if county == "Bergen":
                raise hv.NetworkUnavailable("name resolution failed")
            return super().list_page(county, county_id, fresh)
    rc, out = run(tmp_path, "--counties", "8,7", fetch=Down())
    assert rc == 0 and {r["sheriff_number"] for r in read_csv(out)} == MONMOUTH_KEPT
    assert "Network unavailable" in capsys.readouterr().out


def test_a_refused_landing_page_stops_an_all_nj_run(tmp_path, capsys):
    rc, out = run(tmp_path, "--all-nj", fetch=Delegate(refuse_landing=True))
    assert rc == 0 and not out.exists()
    assert "Stopped:" in capsys.readouterr().out
    assert json.loads((tmp_path / "civilview.status.json").read_text())["refused"]


def test_all_nj_uses_the_landing_page_and_notes_counties_without_a_saved_list(tmp_path, capsys):
    rc, out = run(tmp_path, "--all-nj")
    assert rc == 0
    said = capsys.readouterr().out
    assert "Counties: Atlantic (25)" in said and "Camden (1)" in said and "Union (15)" in said
    assert said.count("no list page available") == 15            # 17 counties, two saved lists
    assert "differs from the built-in one" not in said
    assert len(read_csv(out)) == 7


# -- --max-pages ---------------------------------------------------------------------------------------------------
def test_max_pages_exports_the_remaining_rows_from_the_list_page_alone():
    full = harvest_fixtures("Monmouth")
    d = Delegate()
    capped = hv.harvest([("Monmouth", 8)], d, today=TODAY, now=NOW, max_pages=1)
    assert len(d.detail_calls) == 1 and d.detail_calls == ["F-26000101"]
    assert capped.counts["detail_pages"] == 1 and capped.counts["details_skipped_max_pages"] >= 1
    by = {r.sheriff_number: r for r in capped.rows}
    assert by["F-26000101"].upset_amount == 412500.00                 # the one page that was read
    assert by["F-26000103"].upset_amount is None and by["F-26000103"].status == "adjourned"      # list alone
    assert by["F-26000103"].address == "5 SAMPLE COURT" and by["F-26000103"].plaintiff.endswith("INC.")
    assert {r.sheriff_number for r in full.rows} < set(by)            # list-only rows are exported too
    # a status column on the list still drops closed sales without any detail page
    assert not {"F-26000102", "F-26000104", "F-26000109"} & set(by)


def test_max_pages_via_the_cli(tmp_path, capsys):
    rc, out = run(tmp_path, "--counties", "8", "--max-pages", "1")
    assert rc == 0
    assert "detail pages 1 " in capsys.readouterr().out
    assert any(r["upset_amount"] == "" for r in read_csv(out))


# -- stop list -----------------------------------------------------------------------------------------------------
def make_stop_db(path: Path, *addresses: tuple[str, str]) -> str:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE mail_suppressions (address_key TEXT, source TEXT, address TEXT)")
    for street, city_state in addresses:
        conn.execute("INSERT INTO mail_suppressions VALUES (?, 'daniels_law', ?)", (mailing_key(street, city_state), street))
    conn.commit()
    conn.close()
    return f"sqlite:///{path}"


def test_suppressed_addresses_are_never_exported(tmp_path, capsys):
    url = make_stop_db(tmp_path / "stop.db", ("17 Fiction Avenue", "Freehold, NJ 07728"))
    rc, out = run(tmp_path, "--counties", "8", "--db-url", url)       # --no-db is also passed by run(): db-url wins offline
    # run() always passes --no-db; the offline fixture path honours --db-url only without it, so call main() directly
    out2 = tmp_path / "stopped.csv"
    rc = hv.main(["--out", str(out2), "--counties", "8", "--fixture-dir", str(FIX), "--db-url", url], today=TODAY, now=NOW)
    assert rc == 0
    got = {r["sheriff_number"] for r in read_csv(out2)}
    assert "F-26000101" not in got and got == MONMOUTH_KEPT - {"F-26000101"}
    assert "suppressed_address 1" in capsys.readouterr().out


def test_stop_list_checker_without_a_database_is_skipped(tmp_path):
    checker, note = hv.make_suppression_checker(f"sqlite:///{tmp_path / 'missing.db'}")
    assert checker is None and "skipped" in note
    checker, note = hv.make_suppression_checker(make_stop_db(tmp_path / "s.db", ("5 Sample Court", "Howell, NJ 07731")))
    assert checker("5 SAMPLE COURT", "HOWELL, NJ 07731") and not checker("6 SAMPLE COURT", "HOWELL, NJ 07731")
    assert "1 addresses" in note


# -- CLI validation ------------------------------------------------------------------------------------------------
def test_cli_rejects_bad_input(tmp_path, capsys):
    assert hv.main(["--status-keep", "scheduled,bogus", "--out", str(tmp_path / "x.csv"), "--no-db"]) == 2
    assert "unknown status category" in capsys.readouterr().err
    assert hv.main(["--counties", "Mercer", "--fixture-dir", str(FIX), "--out", str(tmp_path / "x.csv"), "--no-db"]) == 2
    assert "CivilView" in capsys.readouterr().err
    assert hv.main(["--fixture-dir", str(tmp_path / "nope"), "--out", str(tmp_path / "x.csv"), "--no-db"]) == 2
    assert not (tmp_path / "x.csv").exists()


# -- live fetcher: robots.txt, refusals, User-Agent (a fake session, no network) -----------------------------------
class FakeSession:
    """Stands in for core.http.PoliteSession: routes maps URL -> text, an int HTTP status, or None (no network)."""

    def __init__(self, routes, log):
        self.routes, self.log = routes, log
        self.session = SimpleNamespace(headers={})

    def get(self, url, *, params=None, cache=True, **kw):
        self.log.append((url, dict(params or {})))
        got = self.routes.get(url, 404)
        if got is None:
            raise FetchError("connection failed", None)
        if isinstance(got, int):
            raise FetchError(f"GET {url} -> HTTP {got}", got)
        return SimpleNamespace(text=got)


def live_fetcher(monkeypatch, routes):
    log: list = []
    monkeypatch.setattr(hv.LiveFetcher, "_new_session",
                        staticmethod(lambda contact, cache_dir, min_interval, ttl, retries: FakeSession(routes, log)))
    return hv.LiveFetcher(), log


ROBOTS = f"{BASE}/robots.txt"
SEARCH = f"{BASE}/Sales/SalesSearch"


def test_robots_disallow_is_honoured_and_nothing_else_is_requested(monkeypatch):
    f, log = live_fetcher(monkeypatch, {ROBOTS: "User-agent: *\nDisallow: /Sales/\n", SEARCH: "<html>list</html>"})
    with pytest.raises(hv.Refused, match="robots.txt disallows"):
        f.list_page("Monmouth", 8)
    assert [u for u, _ in log] == [ROBOTS]               # only robots.txt was fetched, never the list page


def test_robots_disallow_all_blocks_detail_and_landing_too(monkeypatch):
    f, log = live_fetcher(monkeypatch, {ROBOTS: "User-agent: *\nDisallow: /\n"})
    with pytest.raises(hv.Refused):
        f.landing_page()
    listing = SimpleNamespace(detail_url=f"{BASE}/Sales/SaleDetails?PropertyId=1")
    with pytest.raises(hv.Refused):
        f.detail_page("Monmouth", listing)
    assert [u for u, _ in log] == [ROBOTS]


def test_robots_for_our_own_token_is_honoured(monkeypatch):
    f, _ = live_fetcher(monkeypatch, {ROBOTS: f"User-agent: {hv.ROBOTS_TOKEN}\nDisallow: /\n", SEARCH: "x"})
    with pytest.raises(hv.Refused):
        f.list_page("Monmouth", 8)


def test_robots_that_do_not_apply_to_us_allow_the_fetch_and_robots_is_read_once(monkeypatch):
    f, log = live_fetcher(monkeypatch, {ROBOTS: "User-agent: BadBot\nDisallow: /\n", SEARCH: "<html>list</html>",
                                         f"{BASE}/": "<html>landing</html>"})
    assert f.list_page("Monmouth", 8) == "<html>list</html>"
    assert f.landing_page() == "<html>landing</html>"
    urls = [u for u, _ in log]
    assert urls.count(ROBOTS) == 1 and SEARCH in urls
    assert dict(log[1][1]) == {"countyId": 8}


def test_missing_robots_means_no_restrictions(monkeypatch):
    f, _ = live_fetcher(monkeypatch, {ROBOTS: 404, SEARCH: "<html>list</html>"})
    assert f.list_page("Monmouth", 8) == "<html>list</html>"
    f, _ = live_fetcher(monkeypatch, {ROBOTS: 410, SEARCH: "<html>list</html>"})
    assert f.list_page("Monmouth", 8) == "<html>list</html>"


@pytest.mark.parametrize("robots_status, message", [(403, "HTTP 403"), (401, "HTTP 401"), (451, "HTTP 451"),
                                                    (500, "disallow-all"), (429, "disallow-all")])
def test_a_robots_refusal_or_error_stops_the_run(monkeypatch, robots_status, message):
    f, log = live_fetcher(monkeypatch, {ROBOTS: robots_status, SEARCH: "x"})
    with pytest.raises(hv.Refused, match=message):
        f.list_page("Monmouth", 8)
    assert [u for u, _ in log] == [ROBOTS]


def test_no_network_is_not_a_refusal(monkeypatch):
    f, _ = live_fetcher(monkeypatch, {ROBOTS: None})
    with pytest.raises(hv.NetworkUnavailable):
        f.list_page("Monmouth", 8)
    f, _ = live_fetcher(monkeypatch, {ROBOTS: "", SEARCH: None})
    with pytest.raises(hv.NetworkUnavailable):
        f.list_page("Monmouth", 8)


@pytest.mark.parametrize("status", [401, 403, 451, 429])
def test_a_refusing_page_raises_refused(monkeypatch, status):
    f, _ = live_fetcher(monkeypatch, {ROBOTS: 404, SEARCH: status})
    with pytest.raises(hv.Refused, match=f"HTTP {status}|429"):
        f.list_page("Monmouth", 8)


def test_a_live_refusal_end_to_end_exits_zero_with_a_message(monkeypatch, tmp_path, capsys):
    f, log = live_fetcher(monkeypatch, {ROBOTS: 404, SEARCH: 403})
    rc = hv.main(["--out", str(tmp_path / "leads.csv"), "--no-db"], fetcher=f, today=TODAY, now=NOW)
    assert rc == 0
    assert "REFUSED" in capsys.readouterr().out
    assert not (tmp_path / "leads.csv").exists()
    assert json.loads((tmp_path / "civilview.status.json").read_text())["refused"]
    assert len([1 for u, _ in log if u == SEARCH]) == 1            # asked once, never retried by us


def test_each_county_gets_its_own_session_and_one_robots_fetch(monkeypatch):
    f, log = live_fetcher(monkeypatch, {ROBOTS: 404, SEARCH: "x"})
    f.list_page("Monmouth", 8)
    f.list_page("Middlesex", 73)
    assert set(f.sessions) == {"Monmouth", "Middlesex"} and f.sessions["Monmouth"] is not f.sessions["Middlesex"]
    assert [u for u, _ in log].count(ROBOTS) == 1


def test_user_agent_has_no_operator_email_by_default(tmp_path):
    f = hv.LiveFetcher(cache_dir=tmp_path / "cache")                 # a real PoliteSession: no request is made here
    ua = f._base.session.headers["User-Agent"]
    assert ua.startswith(hv.USER_AGENT_BASE) and "contact-via-repo" in ua and "@" not in ua
    assert f._session("Monmouth").session.headers["User-Agent"] == ua
    f2 = hv.LiveFetcher(contact="research@example.org", cache_dir=tmp_path / "cache")
    assert "research@example.org" in f2._base.session.headers["User-Agent"]
    assert not (tmp_path / "cache").exists() or not any((tmp_path / "cache").iterdir())


def test_fixture_fetcher_makes_no_requests_and_live_defaults_are_polite():
    f = hv.FixtureFetcher(FIX)
    assert f.landing_page() and f.list_page("Monmouth", 8) and f.list_page("Nowhere", 8) is None
    assert f.requests_made == 0
    import inspect
    sig = inspect.signature(hv.LiveFetcher.__init__)
    assert sig.parameters["min_interval"].default >= 1.0           # at most one request a second
    assert sig.parameters["max_retries"].default <= 2


# -- review fixes 2026-11-19: every case below failed before the fix -------------------------------------------------
def _harvest_copy(fx, county=("Monmouth", 8), **kw):
    return hv.harvest([county], hv.FixtureFetcher(fx), today=TODAY, now=NOW, **kw)


def test_a_house_on_commercial_avenue_or_in_commercial_township_is_residential(tmp_path):
    fx = copy_fixtures(tmp_path)
    p = fx / "detail_9000001.html"
    html = p.read_text()
    assert html.count("17 FICTION AVENUE") >= 2 and "FREEHOLD, County of Monmouth" in html
    p.write_text(html.replace("17 FICTION AVENUE", "17 COMMERCIAL AVENUE"))
    res = _harvest_copy(fx)
    by = {r.sheriff_number: r for r in res.rows}
    assert "F-26000101" in by and by["F-26000101"].address == "17 COMMERCIAL AVENUE"
    assert res.dropped["non_residential"] == 3                       # the three real ones, not the house on the avenue
    p.write_text(html.replace("FREEHOLD, County of Monmouth", "COMMERCIAL TOWNSHIP, County of Monmouth"))
    assert "F-26000101" in {r.sheriff_number for r in _harvest_copy(fx).rows}
    # both at once, with the city line of the address itself named after it
    p.write_text(html.replace("17 FICTION AVENUE", "17 COMMERCIAL AVENUE").replace("FREEHOLD", "COMMERCIAL TOWNSHIP"))
    assert "F-26000101" in {r.sheriff_number for r in _harvest_copy(fx).rows}


def test_a_commercial_property_on_an_ordinary_street_is_still_dropped(tmp_path):
    fx = copy_fixtures(tmp_path)
    p = fx / "detail_9000001.html"
    html = p.read_text().replace("17 FICTION AVENUE", "17 COMMERCIAL AVENUE")
    p.write_text(html.replace("All that certain lot", "COMMERCIAL PROPERTY, one story retail building. All that certain lot"))
    res = _harvest_copy(fx)
    assert "F-26000101" not in {r.sheriff_number for r in res.rows} and res.dropped["non_residential"] == 4


def test_non_residential_reason_ignores_the_address_strings_and_the_premises_block():
    notice = ("situate, lying and being in COMMERCIAL TOWNSHIP, County of Cumberland and State of New Jersey\n"
              "PREMISES COMMONLY KNOWN AS:\n17 COMMERCIAL AVENUE COMMERCIAL TOWNSHIP, NJ 08349\nsingle family dwelling")
    assert hv.non_residential_reason("17 COMMERCIAL AVENUE", notice, ignore=["17 COMMERCIAL AVENUE", "COMMERCIAL AVENUE"]) is None
    assert hv.non_residential_reason("17 COMMERCIAL AVENUE", notice) is None          # the block + municipality clause alone
    assert hv.non_residential_reason("5 INDUSTRIAL ROAD", "PREMISES COMMONLY KNOWN AS: 5 INDUSTRIAL ROAD EDISON, NJ 08817\n"
                                     "a dwelling", ignore=["INDUSTRIAL ROAD"]) is None
    assert hv.non_residential_reason("5 MAIN STREET", notice + "\nCOMMERCIAL BUILDING on the lot") is not None
    assert hv.non_residential_reason("5 MAIN STREET", "PREMISES COMMONLY KNOWN AS: 5 MAIN STREET EDISON, NJ 08817\n"
                                     "warehouse and office building") is not None
    assert hv.non_residential_reason("5 MAIN STREET", "PREMISES COMMONLY KNOWN AS: 5 MAIN STREET EDISON, NJ 08817\n"
                                     "mixed-use building") is not None


def _stop_rows(*pairs):
    return [(mailing_key(street, city_state), f"{street}, {city_state}") for street, city_state in pairs]


def test_the_stop_list_catches_route_and_highway_addresses_whose_city_cannot_be_split():
    rows = _stop_rows(("100 Route 35 North", "Middletown, NJ 07748"), ("12 Highway 9", "Old Bridge, NJ 08857"),
                      ("88 Orchard Way Unit 4B", "Long Branch, NJ 07740"), ("7 County Road 520", "Marlboro, NJ 07746"))
    check = hv.build_suppression_matcher(rows)
    # the exact shapes the splitter produces for these lines (city blank or wrong)
    assert hv.split_address("100 ROUTE 35 NORTH MIDDLETOWN NJ 07748") == ("100 ROUTE 35 NORTH MIDDLETOWN", "", "07748")
    assert check("100 ROUTE 35 NORTH MIDDLETOWN", ", NJ 07748")
    street, city, z = hv.split_address("12 HIGHWAY 9 OLD BRIDGE NJ 08857")
    assert (street, city) == ("12 HIGHWAY", "9 OLD BRIDGE") and check(street, f"{city}, NJ {z}")
    assert check("88 ORCHARD WAY UNIT 4B LONG BRANCH", ", NJ 07740") and check("88 ORCHARD WAY", "LONG BRANCH, NJ 07740")
    street, city, z = hv.split_address("7 COUNTY ROAD 520 MARLBORO NJ 07746")
    assert check(street, f"{city}, NJ {z}")
    # the correct split still works, and so does a blank city with the ZIP only
    assert check("100 ROUTE 35 N", "MIDDLETOWN, NJ 07748") and check("100 ROUTE 35 NORTH MIDDLETOWN", ", NJ")


def test_the_stop_list_does_not_over_match_other_houses_towns_or_zips():
    check = hv.build_suppression_matcher(_stop_rows(("100 Route 35 North", "Middletown, NJ 07748"),
                                                    ("88 Orchard Way Unit 4B", "Long Branch, NJ 07740")))
    assert not check("101 ROUTE 35 NORTH MIDDLETOWN", ", NJ 07748")          # another house number
    assert check("100 ROUTE 35 NORTH", ", NJ 07748") and not check("100 ROUTE 35 NORTH", ", NJ 07999")   # no city: the ZIP decides
    assert not check("100 ROUTE 35 NORTH SHREWSBURY", ", NJ 07748")          # another town
    assert not check("88 ORCHARD WAY UNIT 5 LONG BRANCH", ", NJ 07740")      # another unit of the building
    assert not check("", ", NJ 07748")


def test_a_suppressed_route_address_is_not_exported_end_to_end(tmp_path, capsys):
    fx = copy_fixtures(tmp_path)
    p = fx / "detail_9000001.html"
    html = p.read_text()
    old = '17 FICTION AVENUE<br/>FREEHOLD NJ 07728</a>'
    assert old in html
    p.write_text(html.replace(old, "17 ROUTE 9 NORTH FREEHOLD NJ 07728</a>"))
    db = tmp_path / "stop.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE mail_suppressions (address_key TEXT, source TEXT, address TEXT)")
    conn.execute("INSERT INTO mail_suppressions VALUES (?, 'daniels_law', ?)",
                 (mailing_key("17 Route 9 North", "Freehold, NJ 07728"), "17 Route 9 North, Freehold, NJ 07728"))
    conn.commit()
    conn.close()
    out = tmp_path / "x.csv"
    assert hv.main(["--out", str(out), "--counties", "8", "--fixture-dir", str(fx), "--db-url", f"sqlite:///{db}"],
                   today=TODAY, now=NOW) == 0
    said = capsys.readouterr().out
    assert "F-26000101" not in {r["sheriff_number"] for r in read_csv(out)} and "suppressed_address 1" in said
    # without the stop-list row the same house is exported with a blank city, and the run note counts such rows
    out2 = tmp_path / "y.csv"
    assert hv.main(["--out", str(out2), "--counties", "8", "--fixture-dir", str(fx), "--no-db"], today=TODAY, now=NOW) == 0
    row = next(r for r in read_csv(out2) if r["sheriff_number"] == "F-26000101")
    assert row["city"] == "" and "no city split out" in capsys.readouterr().out


@pytest.mark.parametrize("plaintiff", ["JANE DOE, TRUSTEE", "MICHAEL J SMITH, AS TRUSTEE", "JANE DOE AS TRUSTEE OF THE ABC MORTGAGE TRUST",
                                       "DOE FAMILY TRUST", "JOHN CITY", "ROBERT STATE", "SMITH GROUP", "PAT CO", "JOHN DOE, ESQ.",
                                       "THE SMITH ESTATE"])
def test_plaintiff_label_hides_trustees_family_trusts_and_weak_words(plaintiff):
    assert hv.plaintiff_label(plaintiff) == "[individual]"


@pytest.mark.parametrize("plaintiff", ["EXAMPLE BANK, N.A.", "THE BANK OF NEW YORK MELLON TRUST COMPANY, N.A.",
                                       "WILMINGTON SAVINGS FUND SOCIETY, FSB, AS TRUSTEE OF STANWICH MORTGAGE LOAN TRUST",
                                       "U.S. BANK TRUST NATIONAL ASSOCIATION, AS TRUSTEE", "SAMPLE LAW GROUP LLC",
                                       "TOWNSHIP OF EDISON", "SAMPLE FEDERAL CREDIT UNION", "ACME CAPITAL, L.P.",
                                       "TESTVILLE HOMEOWNERS ASSOCIATION, INC."])
def test_plaintiff_label_keeps_strong_institution_names(plaintiff):
    assert hv.plaintiff_label(plaintiff) == plaintiff


def test_the_attorney_column_goes_through_the_same_rule(tmp_path):
    fx = copy_fixtures(tmp_path)
    p = fx / "detail_9000001.html"
    html = p.read_text()
    marker = "SAMPLE LAW GROUP LLC                        </div>"          # the Attorney field (not the notice text)
    assert marker in html
    p.write_text(html.replace(marker, "Quincy Q Sampleton, Esq.                        </div>"))
    row = next(r for r in _harvest_copy(fx).rows if r.sheriff_number == "F-26000101")
    assert row.attorney == "[individual]" and "sampleton" not in row.attorney.lower()
    assert next(r for r in harvest_fixtures("Monmouth").rows if r.sheriff_number == "F-26000101").attorney == "SAMPLE LAW GROUP LLC"


def test_a_street_named_after_a_defendant_surname_is_not_corrupted():
    frags = hv.defendant_fragments("WILLIAMS, JOHN")
    assert "WILLIAMS" in frags
    assert hv.scrub("100 WILLIAMS STREET", frags, address_field=True) == "100 WILLIAMS STREET"
    assert hv.scrub("100 WILLIAMSON STREET c/o WILLIAMS", frags) == "100 WILLIAMSON STREET c/o [redacted]"       # whole words only
    two = hv.defendant_fragments("ZULU PAPA, ET ALS.")
    assert hv.scrub("c/o ZULU PAPA 17 FICTION AVENUE", two, address_field=True) == "c/o [redacted] 17 FICTION AVENUE"


# -- refusals: status on a dry run, one pause per host, crawl-delay -----------------------------------------------------
def test_a_refusal_is_recorded_even_on_a_dry_run_and_pauses_the_next_live_run(tmp_path, capsys, monkeypatch):
    f, log = live_fetcher(monkeypatch, {ROBOTS: 403})
    rc = hv.main(["--out", str(tmp_path / "leads.csv"), "--no-db", "--dry-run"], fetcher=f, today=TODAY, now=NOW)
    assert rc == 0
    said = capsys.readouterr().out
    assert "REFUSED" in said and "recorded in" in said
    st = json.loads((tmp_path / "civilview.status.json").read_text())
    assert st["refused"] and st["refused_at"] == "2026-11-18T12:00:00Z"
    assert not (tmp_path / "leads.csv").exists()

    def boom(*a, **k):
        raise AssertionError("a paused run must not build a live fetcher")
    monkeypatch.setattr(hv, "LiveFetcher", boom)
    assert hv.main(["--out", str(tmp_path / "leads.csv"), "--no-db"], today=TODAY, now=NOW.replace(hour=14)) == 0
    assert "Paused" in capsys.readouterr().out


def test_the_pause_belongs_to_the_host_not_to_the_output_file(tmp_path, capsys, monkeypatch):
    f, _ = live_fetcher(monkeypatch, {ROBOTS: 404, SEARCH: 403})
    assert hv.main(["--out", str(tmp_path / "one.csv"), "--no-db"], fetcher=f, today=TODAY, now=NOW) == 0

    def boom(*a, **k):
        raise AssertionError("a paused run must not build a live fetcher")
    monkeypatch.setattr(hv, "LiveFetcher", boom)
    other = tmp_path / "elsewhere" / "other.csv"
    assert hv.main(["--out", str(other), "--no-db"], today=TODAY, now=NOW.replace(hour=15)) == 0
    assert "Paused" in capsys.readouterr().out and not other.exists()
    # a dry run is paused too, and an explicit --status-file with no refusal in it is not
    assert hv.main(["--out", str(other), "--no-db", "--dry-run"], today=TODAY, now=NOW.replace(hour=15)) == 0
    assert "Paused" in capsys.readouterr().out
    with pytest.raises(AssertionError, match="paused run"):
        hv.main(["--out", str(other), "--no-db", "--status-file", str(tmp_path / "clean.json")], today=TODAY, now=NOW)


def test_a_refused_landing_page_is_recorded_on_a_dry_run_too(tmp_path, capsys):
    rc, out = run(tmp_path, "--all-nj", "--dry-run", fetch=Delegate(refuse_landing=True))
    assert rc == 0 and json.loads((tmp_path / "civilview.status.json").read_text())["refused"]


def crawl_fetcher(monkeypatch, robots_text):
    made: list = []

    class Sess(FakeSession):
        def __init__(self, interval):
            super().__init__({ROBOTS: robots_text, SEARCH: "<html>list</html>"}, log)
            self.min_interval = interval
            made.append(self)
    log: list = []
    monkeypatch.setattr(hv.LiveFetcher, "_new_session",
                        staticmethod(lambda contact, cache_dir, min_interval, ttl, retries: Sess(min_interval)))
    return hv.LiveFetcher(), made


def test_robots_crawl_delay_slows_every_session_down(monkeypatch):
    f, made = crawl_fetcher(monkeypatch, "User-agent: *\nCrawl-delay: 5\nDisallow: /Admin\n")
    assert f.list_page("Monmouth", 8) == "<html>list</html>"
    assert f.crawl_delay == 5.0 and f.min_interval == 5.0
    assert [s.min_interval for s in made] == [5.0, 5.0]                  # the robots session and the county's own
    f.list_page("Middlesex", 73)
    assert made[-1].min_interval == 5.0                                  # a county opened later starts at the slower pace


def test_a_crawl_delay_for_our_own_token_and_a_shorter_one_never_speeds_up(monkeypatch):
    f, made = crawl_fetcher(monkeypatch, f"User-agent: {hv.ROBOTS_TOKEN}\nCrawl-delay: 7\n\nUser-agent: *\nCrawl-delay: 1\n")
    f.list_page("Monmouth", 8)
    assert f.min_interval == 7.0
    f, made = crawl_fetcher(monkeypatch, "User-agent: *\nCrawl-delay: 0.5\n")
    f.list_page("Monmouth", 8)
    assert f.min_interval == 1.0                                         # the default of one a second is the floor
    f, made = crawl_fetcher(monkeypatch, "User-agent: *\nDisallow: /Admin\n")
    f.list_page("Monmouth", 8)
    assert f.crawl_delay is None and f.min_interval == 1.0


def test_a_crawl_delay_longer_than_the_run_will_wait_is_a_refusal(monkeypatch):
    f, made = crawl_fetcher(monkeypatch, "User-agent: *\nCrawl-delay: 600\n")
    with pytest.raises(hv.Refused, match="Crawl-delay"):
        f.list_page("Monmouth", 8)


# -- the database age note ---------------------------------------------------------------------------------------------
def test_the_stop_list_note_says_how_old_the_database_file_is(tmp_path):
    url = make_stop_db(tmp_path / "s.db", ("5 Sample Court", "Howell, NJ 07731"))
    _, fresh = hv.make_suppression_checker(url)
    assert "database file s.db modified 20" in fresh and "age 0." in fresh and "WARNING" not in fresh
    old = (datetime.now() - timedelta(days=16)).timestamp()
    os.utime(tmp_path / "s.db", (old, old))
    checker, stale = hv.make_suppression_checker(url)
    assert checker is not None and "age 16." in stale and "WARNING" in stale and "NOT applied" in stale
    _, later = hv.make_suppression_checker(url, datetime.now(timezone.utc) + timedelta(days=5))
    assert "WARNING" in later


def test_the_stale_note_reaches_the_run_output(tmp_path, capsys):
    url = make_stop_db(tmp_path / "s.db", ("5 Sample Court", "Howell, NJ 07731"))
    old = (datetime.now() - timedelta(days=16)).timestamp()
    os.utime(tmp_path / "s.db", (old, old))
    out = tmp_path / "x.csv"
    assert hv.main(["--out", str(out), "--counties", "8", "--fixture-dir", str(FIX), "--db-url", url], today=TODAY,
                   now=datetime.now(timezone.utc)) == 0
    said = capsys.readouterr().out
    assert "WARNING: this copy is more than 2 days old" in said and "age 16." in said
