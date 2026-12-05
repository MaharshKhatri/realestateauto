"""engine/buyer_sourcing.py: repeat company buyers from free public sales records (Indiana SDF, Hamilton / Franklin grouped ArcGIS queries,
the Summit ledger, the Detroit leaderboard, the Milwaukee and Cleveland snapshots).

Everything is offline: every HTTP request goes through a fake transport (pde.TRANSPORT; an unexpected request fails the test), every file
lives in tmp_path, and every company, person, e-mail, parcel id and figure below is invented.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from engine import buyer_sourcing as bs
from engine import public_data_enricher as pde

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=ET)


# -- the fake network --------------------------------------------------------------------------------------------------------------------
class FakeResp:
    def __init__(self, status: int = 200, payload=None, *, text: str | None = None, content: bytes = b"", headers=None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else (json.dumps(payload) if payload is not None else "")
        self.content = content or self.text.encode()
        self.headers = dict(headers or {})

    def json(self):
        return self._payload if self._payload is not None else json.loads(self.text)


ROBOTS = {"www.stats.indiana.edu": FakeResp(200, text="User-agent: *\nDisallow: /_mm/\nDisallow: /dashboard\n"),
          "fiscaloffice.summitoh.net": FakeResp(200, text="User-agent: *\nDisallow: /admin/\nDisallow: /search/\n"),
          "services2.arcgis.com": FakeResp(403, text="Forbidden")}           # cagisonline / Franklin: no robots.txt (404, allowlisted)


class Net:
    """(url substring, response | callable) routes, first match wins; robots.txt answered per host; every request recorded."""

    def __init__(self, *routes, robots: dict | None = None):
        self.routes = list(routes)
        self.robots = {**ROBOTS, **(robots or {})}
        self.calls: list[dict] = []

    def __call__(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        if url.endswith("/robots.txt"):
            return self.robots.get(url.split("/")[2], FakeResp(404, text="not found"))
        for needle, answer in self.routes:
            if needle in url:
                return answer(method, url, kw) if callable(answer) else answer
        return FakeResp(404, text="not found")

    def data(self, needle: str = "", method: str | None = None) -> list[dict]:
        return [c for c in self.calls if needle in c["url"] and not c["url"].endswith("/robots.txt")
                and (method is None or c["method"] == method)]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BUYER_SOURCING_STATE_DIR", str(tmp_path / "state" / "buyer_sourcing"))
    monkeypatch.setenv("BUYER_SOURCING_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PUBLIC_DATA_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PUBLIC_DATA_CACHE_DB", str(tmp_path / "state" / "public_data_cache.db"))
    monkeypatch.setenv("RESEARCH_USAGE_DB", str(tmp_path / "state" / "research_usage.db"))
    monkeypatch.setenv("PILOT_BLOCKED_PARCELS", str(tmp_path / "state" / "no_blocked_parcels.json"))
    monkeypatch.setattr(pde, "SLEEP", lambda seconds: None)

    def no_network(method, url, **kw):
        raise AssertionError(f"unexpected request: {method} {url}")
    monkeypatch.setattr(pde, "TRANSPORT", no_network)
    pde.reset_run(robots=True)
    bs.LAST_REPORT.clear()
    yield
    pde.reset_run(robots=True)
    bs.LAST_REPORT.clear()


def use(monkeypatch, net: Net) -> Net:
    monkeypatch.setattr(pde, "TRANSPORT", net)
    return net


def reason(market: str) -> str | None:
    return next(e["reason"] for e in bs.last_report()["sources"] if e["market"] == market)


def entry(market: str) -> dict:
    return next(e for e in bs.last_report()["sources"] if e["market"] == market)


def purchase(name="SAMPLE HOLDINGS LLC", kind="entity", day=date(2026, 5, 1), price=90000.0, zip_code="46201", deal="d1", parcels=1,
             evidence="https://example.test/data (id 1)") -> bs.Purchase:
    return bs.Purchase(name, kind, day, price, zip_code, deal, parcels, evidence)


def window() -> bs.Window:
    return bs.window_for(NOW.date(), 365)


# -- Indiana SDF fixtures ------------------------------------------------------------------------------------------------------------------
DISC_HEAD = ["SDF_ID", "County_ID", "B1_Valuable_Consider", "B2_Extra", "B3_Vacant_Land", "B6_Partial_Interest", "B8_Court_Order",
             "B9_Partition", "B10_Charity", "C1_Sheriff_Sale", "C3_Quitclaim", "C7_Conveyance_Date", "C10_Residential_Property", "E1_Sales_Price",
             "E4_Relationship_Discount", "Unique_Sales_ID"]
PARCEL_HEAD = ["SDF_ID", "Parcel_Instance_No", "A1_Parcel_Number", "A5_Street1", "A5_ZipCode", "P2_6_Prop_Class_Code"]
CONTACT_HEAD = ["SDF_ID", "Contact_Instance_No", "Contact_Type", "Name", "Company", "Street1", "City", "State", "zipCode", "Phone", "EmailAddress"]


def disc(sid, *, county="49", day="2026-05-01", dollars=95000, uid=None, **flags) -> dict:
    row = {h: "N" for h in DISC_HEAD}
    row.update({"SDF_ID": sid, "County_ID": county, "B1_Valuable_Consider": "Y", "B2_Extra": "x", "C7_Conveyance_Date": day,
                "C10_Residential_Property": "Y", "E1_Sales_Price": str(int(dollars * 100)), "E4_Relationship_Discount": "0",
                "Unique_Sales_ID": uid or f"U-{sid}"})
    row.update(flags)
    return row


def parcel(sid, cls="510", zip_code="46201", n=1) -> dict:
    return {"SDF_ID": sid, "Parcel_Instance_No": str(n), "A1_Parcel_Number": f"49-00-00-000-00{n}.000-101", "A5_Street1": "123 EXAMPLE ST",
            "A5_ZipCode": zip_code, "P2_6_Prop_Class_Code": cls}


def contact(sid, name, kind="B") -> dict:
    return {"SDF_ID": sid, "Contact_Instance_No": "1", "Contact_Type": kind, "Name": name, "Company": "", "Street1": "1 SAMPLE WAY",
            "City": "INDIANAPOLIS", "State": "IN", "zipCode": "46201", "Phone": "", "EmailAddress": "buyer@example.com"}


def tab_file(head, rows, encoding) -> bytes:
    lines = ["\t".join(f'"{h}"' for h in head)] + ["\t".join(f'"{r.get(h, "")}"' for h in head) for r in rows]
    return ("\r\n".join(lines) + "\r\n").encode(encoding)


def zip_text(data: bytes) -> str:
    """Every member of a zip, decoded (whatever its encoding), for looking for what must not be in it."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return "\n".join(raw.decode(bs._encoding(raw[:4]), errors="replace") for raw in (z.read(n) for n in z.namelist()))


def sdf_zip(discs, parcels, contacts) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("SALEDISC.txt", tab_file(DISC_HEAD, discs, "utf-16"))              # UTF-16 with a BOM, like the real file
        z.writestr("SALECONTAC.txt", tab_file(CONTACT_HEAD, contacts, "utf-16"))
        z.writestr("SALEPARCEL.txt", tab_file(PARCEL_HEAD, parcels, "utf-8-sig"))
    return buf.getvalue()


def standard_sdf() -> bytes:
    discs = [disc("S1", day="2026-03-02", dollars=95000), disc("S2", day="2026-08-15", dollars=120000),
             disc("S3", C3_Quitclaim="Y"), disc("S4", county="41"), disc("S5"), disc("S6"), disc("S6", E4_Relationship_Discount="500000"),
             disc("S7", day="2026-04-01"), disc("S8", day="2026-06-01"), disc("S9", dollars=5000), disc("S10", day="2025-06-01"),
             disc("S11", day="2026-02-01", dollars=150000), disc("S12", B3_Vacant_Land="Y"), disc("S13", day="2026-07-01")]
    parcels = [parcel("S1", zip_code="46201"), parcel("S2", zip_code="46203"), parcel("S3"), parcel("S4"), parcel("S5", cls="500"),
               parcel("S6"), parcel("S7", zip_code="46218"), parcel("S8", zip_code="46218"), parcel("S9"), parcel("S10"),
               parcel("S11", cls="510", zip_code="46222", n=1), parcel("S11", cls="520", zip_code="46222", n=2), parcel("S12"),
               parcel("S13", cls="510", n=1), parcel("S13", cls="500", n=2)]                # a house sold with a vacant lot: not counted
    contacts = [contact("S1", "SAMPLE HOLDINGS LLC"), contact("S2", "SAMPLE HOLDINGS, L.L.C."), contact("S3", "SAMPLE HOLDINGS LLC"),
                contact("S4", "SAMPLE HOLDINGS LLC"), contact("S5", "SAMPLE HOLDINGS LLC"), contact("S6", "SAMPLE HOLDINGS LLC"),
                contact("S7", "DOE JANE"), contact("S7", "QUIET CREEK PROPERTIES INC"), contact("S8", "QUIET CREEK PROPERTIES INC"),
                contact("S8", "SAMPLE HOLDINGS LLC", kind="S"), contact("S9", "SAMPLE HOLDINGS LLC"), contact("S10", "SAMPLE HOLDINGS LLC"),
                contact("S11", "TEST HOMES GROUP LLC"), contact("S12", "TEST HOMES GROUP LLC"), contact("S13", "TEST HOMES GROUP LLC")]
    return sdf_zip(discs, parcels, contacts)


# == names and keys ============================================================================================================================
def test_entity_key_merges_spellings_and_agrees_with_the_detroit_leaderboard(monkeypatch):
    assert bs.entity_key("Acme Homes, L.L.C.") == bs.entity_key("THE ACME HOME LLC") == bs.entity_key("acme homes llc")
    assert bs.entity_key("SMITH & JONES PROPERTIES LLC") == bs.entity_key("SMITH AND JONES PROPERTIES LLC")
    assert bs.entity_key("SAMPLE HOLDINGS LLC") != bs.entity_key("SAMPLE HOLDING GROUP LLC")
    lb = bs._script_module("detroit_buyer_leaderboard")
    monkeypatch.setitem(lb._TYPO, "SAMPEL", "SAMPLE")                  # an invented alias: the leaderboard's own table is the one read
    assert bs.entity_key("Sampel Rentals Group, LLC") == bs.entity_key("SAMPLE RENTAL GROUP LLC")
    assert bs.entity_key("Sample Rentals 1 LLC") == bs.entity_key("SAMPLE RENTAL I LLC")
    for name in ("Sampel Rentals Group, LLC", "Sample Rentals 1 LLC", "QUIET CREEK PROPERTIES INC", "Example Homes Co."):
        assert bs.entity_key(name) == lb.norm_entity(name)


def test_entity_key_keeps_the_generic_alias_when_the_leaderboard_script_cannot_be_loaded(monkeypatch):
    import sys
    monkeypatch.delitem(sys.modules, "detroit_buyer_leaderboard", raising=False)
    monkeypatch.setattr(bs, "_TYPO_UNAVAILABLE", False)
    tries = []
    monkeypatch.setattr(bs, "_script_module", lambda name: tries.append(name) or (_ for _ in ()).throw(ImportError("gone")))
    assert bs.entity_key("Sample Rentals 1 LLC") == bs.entity_key("SAMPLE RENTAL I LLC") == "I RENTAL SAMPLE"
    assert bs.entity_key("Example Homes Co.") == "EXAMPLE HOME" and tries == ["detroit_buyer_leaderboard"]   # tried once, not per name


def test_importing_a_script_module_leaves_sys_path_as_it_was(monkeypatch):
    import sys
    monkeypatch.delitem(sys.modules, "detroit_buyer_leaderboard", raising=False)
    before = list(sys.path)
    assert bs._script_module("detroit_buyer_leaderboard").norm_entity("A B LLC") == "A B"
    assert sys.path == before


def test_only_an_organization_name_is_ever_kept():
    assert bs.company("DOE JANE") is None and bs.company("SAMPLE FAMILY TRUST") is None and bs.company("") is None
    assert bs.company("DOE JANE & SAMPLE HOLDINGS LLC").entity == "SAMPLE HOLDINGS LLC"
    assert bs.display_name("SAMPLE  HOLDINGS L L C") == "SAMPLE HOLDINGS LLC"


@pytest.mark.parametrize("name,code", [
    ("EXAMPLE BANK NATIONAL ASSOCIATION", "policy"), ("VINEBROOK HOMES OPERATING LLC", "policy"), ("SAMPLE LAND BANK CORP", "policy"),
    ("SAMPLE NATIONAL TRUST LLC", "policy"),                               # only engine.offer_math.pilot_block_reason names this one
    ("OPENDOOR PROPERTY Q LLC", "policy"), ("INVITATION HOMES 9 LP", "policy"), ("CITY OF EXAMPLE", "policy"),
    ("FIRST SAMPLE CHURCH INC", "nonprofit"), ("SAMPLE NEIGHBORHOOD HOUSING SERVICES INC", "nonprofit"),
    ("SAMPLE RELOCATION SERVICES INC", "relocation"), ("SAMPLE PROPCO LLC", "institutional_structure"),
    ("SAMPLE HOMES 2025-1 LLC", "institutional_structure"), ("DOE JANE DBA SAMPLE PROPERTIES", "sole_proprietor"),
    ("REALTOKEN SAMPLE LLC", "policy"),                                    # config/pilot_policy.yaml names RealToken: the policy answers first
    ("REAL TOKEN SAMPLE LLC", "excluded_owner"), ("REALT SAMPLE LLC", "excluded_owner"),   # spellings only this module's own pattern catches
    ("SAMPLE REALTY LLC", None), ("COLLEGE SAMPLE HOLDINGS LLC", None),       # "college" counts as a nonprofit word only without an LLC
    ("SAMPLE HOLDINGS LLC", None)])
def test_the_buyer_screen(name, code):
    oc = bs.company(name)
    assert oc is not None and bs.exclusion(oc.entity, oc.kind) == code


def test_the_owner_kind_blocks_on_its_own_and_a_broken_policy_screen_fails_closed(monkeypatch):
    from engine import offer_math
    monkeypatch.setattr(offer_math, "pilot_block_reason", lambda **kw: None)     # a policy screen that names nothing
    for kind in sorted(bs.BLOCKED_KINDS):
        assert bs.exclusion("SAMPLE HOLDINGS LLC", kind) == "policy"
    assert bs.exclusion("SAMPLE HOLDINGS LLC", "entity") is None
    assert bs.exclusion("REALTOKEN SAMPLE LLC", "entity") == "excluded_owner"     # excluded even if the policy stops naming RealToken

    def broken(**kw):
        raise RuntimeError("policy file unreadable")
    monkeypatch.setattr(offer_math, "pilot_block_reason", broken)
    assert bs.exclusion("SAMPLE HOLDINGS LLC", "entity") == "policy_error"


def test_a_company_is_dropped_when_any_of_its_spellings_or_owner_kinds_is_screened_out():
    m = bs.MARKETS["indianapolis"]
    clean = [purchase(name="SAMPLE HOLDINGS L L C", deal="a"), purchase(name="SAMPLE HOLDINGS LLC", deal="b")]
    rows, counts = bs.finish(bs.tally(clean + [purchase(name="SAMPLE HOLDINGS LLC", kind="bank", deal="c")], window()), m, "x",
                             min_purchases=2)
    assert rows == [] and counts["excluded"] == {"policy": 1}
    rows, _ = bs.finish(bs.tally(clean, window()), m, "x", min_purchases=2)
    assert [r["entity"] for r in rows] == ["SAMPLE HOLDINGS LLC"]


# == counting ===================================================================================================================================
def test_a_purchase_is_one_deed_inside_the_window_and_the_band():
    ps = [purchase(deal="bulk", day=date(2026, 3, 1), price=60000, zip_code="46222", parcels=3, evidence="u (id 7)"),
          purchase(deal="bulk", day=date(2026, 3, 1), price=60000, zip_code="46222", evidence="u (id 8)"),
          purchase(deal="single", day=date(2026, 9, 9), price=110000, zip_code="46201", evidence="u (id 9)"),
          purchase(deal="old", day=date(2025, 11, 1), price=80000),
          purchase(deal="cheap", day=date(2026, 6, 1), price=9000)]
    rows, counts = bs.finish(bs.tally(ps, window()), bs.MARKETS["indianapolis"], bs.SRC_SDF, min_purchases=2)
    assert rows == [{"entity": "SAMPLE HOLDINGS LLC", "market": "indianapolis", "state": "IN", "zips": ["46222", "46201"], "purchases": 2,
                     "price_min": 60000.0, "price_max": 110000.0, "last_purchase": "2026-09-09", "source": bs.SRC_SDF, "evidence": "u (id 9)"}]
    assert counts == {"entities": 1, "excluded": {}, "repeat": 1}
    assert bs.finish(bs.tally(ps, window()), bs.MARKETS["indianapolis"], bs.SRC_SDF, min_purchases=3)[0] == []


def test_markets_interleave_tier_one_two_rows_a_round_up_to_the_limit():
    rows = lambda tag, n: [{"id": f"{tag}{i}"} for i in range(1, n + 1)]          # noqa: E731
    per = [(2, rows("b", 3)), (1, rows("a", 5)), (1, rows("c", 1))]
    assert [r["id"] for r in bs.interleave(per, 50)] == ["a1", "a2", "c1", "b1", "a3", "a4", "b2", "a5", "b3"]
    assert [r["id"] for r in bs.interleave(per, 5)] == ["a1", "a2", "c1", "b1", "a3"]
    assert bs.interleave(per, 0) == []


@pytest.mark.parametrize("value,expected", [
    (1767225600000, date(2026, 1, 1)), ("1767225600000", date(2026, 1, 1)), ("2026-05-01", date(2026, 5, 1)),
    ("2025/09/11 15:40:00+00", date(2025, 9, 11)), ("Jan  2 2026", date(2026, 1, 2)), ("Jan 12 2026 12:00AM", date(2026, 1, 12)),
    ("05/01/2026", date(2026, 5, 1)), ("not a date", None), ("", None), (None, None), ("1850-01-01", None)])
def test_recorded_dates_in_every_source_format(value, expected):
    assert bs.as_date(value) == expected


def test_sdf_filing_years_follow_the_window():
    assert bs.sdf_years(bs.window_for(date(2026, 12, 3), 365), date(2026, 12, 3)) == [2026]
    assert bs.sdf_years(bs.window_for(date(2027, 1, 15), 365), date(2027, 1, 15)) == [2027, 2026]
    assert bs.sdf_years(bs.window_for(date(2026, 12, 3), 450), date(2026, 12, 3)) == [2026, 2025]


# == Indiana SDF ================================================================================================================================
def test_sdf_reads_marion_arms_length_one_to_three_family_company_purchases_only():
    ps = bs.parse_sdf(standard_sdf(), window(), url="https://www.stats.indiana.edu/sdfdata/SDF_2026.zip")
    got = Counter((p.name, p.deal) for p in ps)
    assert got == Counter({("SAMPLE HOLDINGS LLC", "sdf:U-S1"): 1, ("SAMPLE HOLDINGS L L C", "sdf:U-S2"): 1,
                           ("QUIET CREEK PROPERTIES INC", "sdf:U-S7"): 1, ("QUIET CREEK PROPERTIES INC", "sdf:U-S8"): 1,
                           ("TEST HOMES GROUP LLC", "sdf:U-S11"): 1})
    s11 = next(p for p in ps if p.deal == "sdf:U-S11")
    assert s11.parcels == 2 and s11.price == 150000.0 and s11.zip == "46222"
    assert all("@" not in p.name and "@" not in p.evidence for p in ps)          # the file's e-mail column is never read
    rows, _ = bs.finish(bs.tally(ps, window()), bs.MARKETS["indianapolis"], bs.SRC_SDF, min_purchases=2)
    assert [(r["entity"], r["purchases"], r["zips"], r["price_min"], r["price_max"], r["last_purchase"]) for r in rows] == [
        ("SAMPLE HOLDINGS LLC", 2, ["46201", "46203"], 95000.0, 120000.0, "2026-08-15"),
        ("QUIET CREEK PROPERTIES INC", 2, ["46218"], 95000.0, 95000.0, "2026-06-01")]
    assert rows[0]["evidence"] == "https://www.stats.indiana.edu/sdfdata/SDF_2026.zip (SDF_ID S2)"


def _sdf_net(body: bytes, *, modified="Fri, 27 Nov 2026 13:47:11 GMT", size: int | None = None) -> Net:
    def answer(method, url, kw):
        if method == "HEAD":
            return FakeResp(200, headers={"Content-Length": str(len(body) if size is None else size), "Last-Modified": modified})
        return FakeResp(200, content=body)
    return Net(("sdfdata/SDF_2026.zip", answer))


def test_sdf_downloads_once_after_robots_keeps_the_file_private_and_reuses_it(monkeypatch, tmp_path):
    body = standard_sdf()
    net = use(monkeypatch, _sdf_net(body))
    rows = bs.discover_repeat_buyers(["indianapolis"], now=NOW)
    assert [r["entity"] for r in rows] == ["SAMPLE HOLDINGS LLC", "QUIET CREEK PROPERTIES INC"]
    assert net.calls[0]["url"] == "https://www.stats.indiana.edu/robots.txt"
    assert [c["method"] for c in net.data()] == ["HEAD", "GET"]
    assert all(c["headers"]["User-Agent"] == pde.GENERIC_UA for c in net.data())
    saved = tmp_path / "state" / "buyer_sourcing" / "SDF_2026.zip"
    assert saved.stat().st_mode & 0o777 == 0o600 and saved.read_bytes() != body          # never the published file itself ...
    kept, published = zip_text(saved.read_bytes()), zip_text(body)
    for private in ("buyer@example.com", "EmailAddress", "Phone", "Street1", "1 SAMPLE WAY", "123 EXAMPLE ST", "DOE JANE", '"S"'):
        assert private in published and private not in kept, private             # ... no contact column, person, seller row or street
    assert Counter((p.name, p.deal, p.zip, p.parcels) for p in bs.parse_sdf(saved, window())) \
        == Counter((p.name, p.deal, p.zip, p.parcels) for p in bs.parse_sdf(body, window()))   # the same purchases from the extract
    meta = json.loads((saved.parent / "SDF_2026.zip.json").read_text())
    assert meta["size"] == len(body) and meta["extract"] == bs.SDF_EXTRACT_VERSION    # the published size: what the next HEAD is compared with
    bs.discover_repeat_buyers(["indianapolis"], now=NOW + timedelta(days=3), refresh=True)
    assert len(net.data()) == 2                                                   # a copy under 7 days old: no request at all
    bs.discover_repeat_buyers(["indianapolis"], now=NOW + timedelta(days=8), refresh=True)
    assert [c["method"] for c in net.data()] == ["HEAD", "GET", "HEAD"]           # unchanged on the server: kept
    net.routes = _sdf_net(body, modified="Fri, 04 Dec 2026 13:47:11 GMT").routes
    bs.discover_repeat_buyers(["indianapolis"], now=NOW + timedelta(days=16), refresh=True)
    assert [c["method"] for c in net.data()] == ["HEAD", "GET", "HEAD", "HEAD", "GET"]


def test_sdf_disallowed_by_robots_makes_no_data_request(monkeypatch):
    net = use(monkeypatch, Net(robots={"www.stats.indiana.edu": FakeResp(200, text="User-agent: *\nDisallow: /sdfdata/\n")}))
    assert bs.discover_repeat_buyers(["indianapolis"], now=NOW) == []
    assert reason("indianapolis") == "robots" and entry("indianapolis")["status"] == "error" and net.data() == []


def test_sdf_too_large_is_refused_before_it_is_downloaded(monkeypatch):
    net = use(monkeypatch, _sdf_net(b"PK", size=bs.SDF_MAX_BYTES + 1))
    assert bs.discover_repeat_buyers(["indianapolis"], now=NOW) == []
    assert reason("indianapolis") == "too_large" and [c["method"] for c in net.data()] == ["HEAD"]


def test_a_recent_copy_stands_when_the_server_fails_and_an_old_one_does_not(monkeypatch, tmp_path):
    state = tmp_path / "state" / "buyer_sourcing"
    state.mkdir(parents=True)
    (state / "SDF_2026.zip").write_bytes(standard_sdf())
    meta = state / "SDF_2026.zip.json"
    meta.write_text(json.dumps({"checked_at": (NOW - timedelta(days=10)).isoformat(), "last_modified": "x"}))
    net = use(monkeypatch, Net(("SDF_2026.zip", FakeResp(500, text="unavailable"))))
    rows = bs.discover_repeat_buyers(["indianapolis"], now=NOW)
    assert [r["entity"] for r in rows] == ["SAMPLE HOLDINGS LLC", "QUIET CREEK PROPERTIES INC"]
    assert [c["method"] for c in net.data()] == ["HEAD", "HEAD", "GET", "GET"]        # one retry each on a 5xx, then the copy on disk
    kept = zip_text((state / "SDF_2026.zip").read_bytes())                           # a whole copy an older version saved: reduced now
    assert "buyer@example.com" not in kept and "DOE JANE" not in kept and json.loads(meta.read_text())["extract"] == bs.SDF_EXTRACT_VERSION
    meta.write_text(json.dumps({"checked_at": (NOW - timedelta(days=bs.CACHE_DAYS + 1)).isoformat()}))
    assert bs.discover_repeat_buyers(["indianapolis"], now=NOW, refresh=True) == [] and reason("indianapolis") == "http_5xx"


def test_an_unpublished_filing_year_is_skipped_and_the_other_is_read(monkeypatch):
    body = standard_sdf()
    later = datetime(2027, 1, 15, 10, 0, tzinfo=ET)
    net = use(monkeypatch, Net(("SDF_2027.zip", FakeResp(404, text="missing")), ("SDF_2026.zip", lambda m, u, kw: FakeResp(
        200, headers={"Content-Length": str(len(body))}) if m == "HEAD" else FakeResp(200, content=body))))
    rows = bs.discover_repeat_buyers(["indianapolis"], now=later, since_days=365)
    assert {r["entity"] for r in rows} == {"SAMPLE HOLDINGS LLC", "QUIET CREEK PROPERTIES INC"}
    assert [c["url"].rsplit("/", 1)[-1] for c in net.data()] == ["SDF_2027.zip", "SDF_2026.zip", "SDF_2026.zip"]


# == Hamilton / Franklin =========================================================================================================================
def _group(owner_field, date_field, price_field, owner, day, price, n=1, zip_field=None, zip_code=None, alias="n"):
    noon_utc = datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo("UTC"))         # epoch milliseconds, the way ArcGIS sends dates
    attrs = {owner_field: owner, date_field: int(noon_utc.timestamp() * 1000), price_field: float(price), alias: n}
    if zip_field:
        attrs[zip_field] = zip_code
    return {"attributes": attrs}


def _where_dates(kw) -> tuple[str, str]:
    where = kw["params"]["where"]
    found = [part.split("'")[1] for part in where.split("DATE ")[1:3]]
    return found[0], found[1]


def test_hamilton_asks_one_grouped_query_and_halves_a_capped_window(monkeypatch):
    g = lambda owner, day, price: _group("OWNNM1", "SALDAT", "SALAMT", owner, day, price, alias="N")   # noqa: E731

    def answer(method, url, kw):
        since, until = _where_dates(kw)
        if (date.fromisoformat(until) - date.fromisoformat(since)).days > 200:
            return FakeResp(200, {"features": [g("SAMPLE HOLDINGS LLC", date(2026, 1, 5), 70000)], "exceededTransferLimit": True})
        if since == "2025-12-03":
            return FakeResp(200, {"features": [g("SAMPLE HOLDINGS LLC", date(2026, 1, 5), 70000), g("DOE JANE", date(2026, 2, 1), 50000)]})
        return FakeResp(200, {"features": [g("SAMPLE HOLDINGS, LLC", date(2026, 9, 1), 85000), g("EXAMPLE BANK NA", date(2026, 9, 2), 40000)]})
    net = use(monkeypatch, Net(("cagisonline", answer)))
    rows = bs.discover_repeat_buyers(["cincinnati"], now=NOW)
    assert [(r["entity"], r["purchases"], r["zips"], r["last_purchase"]) for r in rows] == [("SAMPLE HOLDINGS LLC", 2, [], "2026-09-01")]
    calls = net.data("cagisonline")
    assert [_where_dates(c) for c in calls] == [("2025-12-03", "2026-12-04"), ("2025-12-03", "2026-06-04"), ("2026-06-04", "2026-12-04")]
    p = calls[0]["params"]
    assert p["groupByFieldsForStatistics"] == "OWNNM1,SALDAT,SALAMT" and "outFields" not in p and p["returnGeometry"] == "false"
    assert "SALAMT BETWEEN 15000 AND 250000" in p["where"] and "CLASS IN (510,520,530)" in p["where"]
    assert "INSTTY IN ('WD','LW','FD','SD')" in p["where"] and "OWNNM1 LIKE '%LLC%'" in p["where"]
    assert json.loads(p["outStatistics"]) == [{"statisticType": "count", "onStatisticField": "OBJECTID", "outStatisticFieldName": "n"}]
    assert rows[0]["evidence"] == f"{bs.HAMILTON_LAYER} (OWNNM1 group)"


def test_a_window_still_capped_after_the_last_split_is_reported_truncated(monkeypatch):
    monkeypatch.setattr(bs, "MAX_SPLITS", 1)
    net = use(monkeypatch, Net(("cagisonline", FakeResp(200, {"features": [], "exceededTransferLimit": True}))))
    assert bs.discover_repeat_buyers(["cincinnati"], now=NOW) == []
    assert reason("cincinnati") == "truncated" and len(net.data("cagisonline")) == 2      # the whole window, then its capped first half


def test_an_arcgis_auth_error_in_the_body_stops_the_source(monkeypatch):
    use(monkeypatch, Net(("cagisonline", FakeResp(200, {"error": {"code": 498, "message": "Invalid token"}}))))
    assert bs.discover_repeat_buyers(["cincinnati"], now=NOW) == []
    assert reason("cincinnati") == "auth" and pde._STOPPED.get(bs.SRC_HAMILTON) == "auth"
    use(monkeypatch, Net(("cagisonline", FakeResp(200, {"error": {"code": 400, "message": "Invalid query"}}))))
    assert bs.discover_repeat_buyers(["cincinnati"], now=NOW) == [] and reason("cincinnati") == "arcgis_error"


def test_franklin_groups_by_zip_counts_a_split_deed_once_and_weights_zips_by_parcels(monkeypatch):
    g = lambda owner, day, price, n, z: _group("OWNERNME1", "SALEDATE", "SALEPRICE", owner, day, price, n, "ZIPCD", z, alias="N")  # noqa: E731
    feats = [g("EXAMPLE RENTALS LLC", date(2026, 4, 1), 200000, 3, "43211"), g("EXAMPLE RENTALS LLC", date(2026, 4, 1), 200000, 1, "43205"),
             g("EXAMPLE RENTALS LLC", date(2026, 7, 1), 60000, 1, "43205")]
    net = use(monkeypatch, Net(("franklincountyohio", FakeResp(200, {"features": feats}))))
    rows = bs.discover_repeat_buyers(["columbus"], now=NOW)
    assert [(r["purchases"], r["zips"], r["price_min"], r["price_max"]) for r in rows] == [(2, ["43211", "43205"], 60000.0, 200000.0)]
    p = net.data("franklincountyohio")[0]["params"]
    assert p["groupByFieldsForStatistics"] == "OWNERNME1,SALEDATE,SALEPRICE,ZIPCD" and "CLASSCD IN ('510','520','530')" in p["where"]


def test_a_refusing_source_stops_alone_and_the_other_markets_still_answer(monkeypatch):
    g = lambda owner, day: _group("OWNNM1", "SALDAT", "SALAMT", owner, day, 70000)   # noqa: E731
    use(monkeypatch, Net(("franklincountyohio", FakeResp(403, text="Forbidden")),
                         ("cagisonline", FakeResp(200, {"features": [g("SAMPLE HOLDINGS LLC", date(2026, 1, 5)),
                                                                     g("SAMPLE HOLDINGS LLC", date(2026, 3, 5))]}))))
    rows = bs.discover_repeat_buyers(["columbus", "cincinnati"], now=NOW)
    assert [r["market"] for r in rows] == ["cincinnati"]
    assert entry("columbus")["status"] == "error" and reason("columbus") == "http_403"
    assert pde._STOPPED.get(bs.SRC_FRANKLIN) == "http_403"
    rows = bs.discover_repeat_buyers(["cincinnati"], now=NOW, refresh=True)    # the stop belongs to its own run only
    assert bs.SRC_FRANKLIN not in pde._STOPPED and rows


# == Summit (Akron) ===============================================================================================================================
SUMMIT_HTML = ('<a href="/sites/default/files/assets/forms/SC706_SALES_8.zip">x</a>'
               '<a href="/sites/default/files/assets/forms/SC750_NXMPSALES_2024.zip">2024</a>'
               '<a href="/sites/default/files/assets/forms/SC750_NXMPSALES_9.zip">current</a>'
               '<a href="/sites/default/files/assets/forms/SC750_NXMPSALES_2025.zip">2025</a>')
SUMMIT_HEAD = ["CONVEYANCE_NO", "PARCEL", "CLASS", "LUC", "SALE_DATE", "PRICE", "STATUS", "GRANTOR_1", "GRANTOR_2", "GRANTEE_1", "GRANTEE_2",
               "LOCATION", "CITYZIPST"]


def summit_zip(rows) -> bytes:
    text = io.StringIO()
    w = csv.writer(text)
    w.writerow(SUMMIT_HEAD)
    for r in rows:
        w.writerow([r.get(h, "") for h in SUMMIT_HEAD])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("SC750_NXMPSALES.csv", text.getvalue().encode("utf-8-sig"))
    return buf.getvalue()


def sale(conv, buyer, *, luc="510", day="Jan  2 2026", price="80000", city="AKRON OH 44305") -> dict:
    return {"CONVEYANCE_NO": conv, "PARCEL": f"68{conv}", "CLASS": "R", "LUC": luc, "SALE_DATE": day, "PRICE": price, "STATUS": "C",
            "GRANTOR_1": "DOE JOHN", "GRANTEE_1": buyer, "LOCATION": "1 EXAMPLE AVE", "CITYZIPST": city}


def test_summit_links_pick_the_current_file_and_the_years_the_window_reaches():
    links = bs.summit_links(SUMMIT_HTML, window())
    assert links == [f"{bs.SUMMIT_ORIGIN}/sites/default/files/assets/forms/SC750_NXMPSALES_9.zip",
                     f"{bs.SUMMIT_ORIGIN}/sites/default/files/assets/forms/SC750_NXMPSALES_2025.zip"]
    assert bs.summit_links("<html>nothing</html>", window()) == []


def test_summit_ledger_counts_grantee_companies_on_one_to_three_family_sales(monkeypatch):
    rows = [sale("1001", "EXAMPLE RENTALS LLC"), sale("1002", "EXAMPLE RENTALS, LLC", day="Aug 14 2026", price="120000", city="AKRON OH 44306"),
            sale("1003", "EXAMPLE RENTALS LLC", luc="550"), sale("1004", "DOE MARY"), sale("1005", "EXAMPLE RENTALS LLC", price="900000"),
            sale("1006", "SAMPLE ACQUISITIONS LLC", day="Mar 3 2026"), sale("1007", "SAMPLE ACQUISITIONS LLC", day="Apr 3 2026")]
    data = summit_zip(rows)
    net = use(monkeypatch, Net(("data-downloads", FakeResp(200, text=SUMMIT_HTML)), ("SC750_NXMPSALES_9.zip", FakeResp(200, content=data)),
                               ("SC750_NXMPSALES_2025.zip", FakeResp(200, content=summit_zip([])))))
    got = bs.discover_repeat_buyers(["akron"], now=NOW)
    assert [(r["entity"], r["purchases"], r["zips"], r["last_purchase"]) for r in got] == [
        ("EXAMPLE RENTALS LLC", 2, ["44305", "44306"], "2026-08-14"), ("SAMPLE ACQUISITIONS LLC", 2, ["44305"], "2026-04-03")]
    assert got[0]["evidence"].endswith("SC750_NXMPSALES_9.zip (CONVEYANCE_NO 1002)")
    assert [c["url"].rsplit("/", 1)[-1] for c in net.data()] == ["data-downloads", "SC750_NXMPSALES_9.zip", "SC750_NXMPSALES_2025.zip"]


# == Detroit ====================================================================================================================================
BOARD_HEAD = ["rank", "entity", "buys", "median", "min", "max", "top_zips", "focus_zips", "latest_buy", "mail_city", "mail_state", "nj_buyer",
              "bulk_priced_buys", "dual_side", "dual_parcels", "dual_tickets", "dual_dollars", "owned_parcels"]


def write_board(tmp_path, stamp: str, rows) -> Path:
    folder = tmp_path / "data" / "detroit"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"buyer_leaderboard_{stamp}.csv"
    with path.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(BOARD_HEAD)
        for r in rows:
            w.writerow([r.get(h, "") for h in BOARD_HEAD])
    return path


def board_row(entity, buys, latest="2026-10-01", zips="48205:3; 48227:2", lo=20000, hi=60000) -> dict:
    return {"rank": 1, "entity": entity, "buys": buys, "median": 35000, "min": lo, "max": hi, "top_zips": zips, "latest_buy": latest,
            "mail_city": "Example", "mail_state": "MI"}


def test_detroit_falls_back_to_the_leaderboard_csv_when_robots_refuses_the_live_layer(monkeypatch, tmp_path):
    write_board(tmp_path, "20261001", [board_row("OLDER SAMPLE LLC", 9)])
    write_board(tmp_path, "20261127", [board_row("SAMPLE DETROIT HOMES LLC", 7), board_row("SAMPLE DETROIT HOME, LLC", 2, latest="2026-11-20",
                                                                                          zips="48219:2", lo=15000, hi=90000),
                                       board_row("EXAMPLE BANK NATIONAL ASSOCIATION", 12), board_row("STALE BUYS LLC", 5, latest="2025-06-01")])
    net = use(monkeypatch, Net())
    rows = bs.discover_repeat_buyers(["detroit"], now=NOW)
    assert [(r["entity"], r["purchases"], r["zips"], r["price_min"], r["price_max"], r["last_purchase"]) for r in rows] == [
        ("SAMPLE DETROIT HOMES LLC", 9, ["48205", "48219", "48227"], 15000.0, 90000.0, "2026-11-20")]
    assert entry("detroit")["via"] == "csv" and reason("detroit") == "robots"
    assert net.data() == [] and rows[0]["evidence"] == f"{bs.DETROIT_LAYER} (leaderboard 2026-11-27)"


@pytest.mark.parametrize("stamp,code", [(None, "robots:no_local_file"), ("20260901", "robots:stale_local_file")])
def test_detroit_without_a_fresh_csv_is_skipped_with_both_reasons(monkeypatch, tmp_path, stamp, code):
    if stamp:
        write_board(tmp_path, stamp, [board_row("SAMPLE DETROIT HOMES LLC", 7)])
    use(monkeypatch, Net())
    assert bs.discover_repeat_buyers(["detroit"], now=NOW) == [] and reason("detroit") == code
    assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_:.-]{1,59}", code)            # the code shape scripts/enrich_buyers.py prints (never free text)


def test_a_crashing_detroit_live_path_still_falls_back_to_the_csv(monkeypatch, tmp_path):
    write_board(tmp_path, "20261127", [board_row("SAMPLE DETROIT HOMES LLC", 4)])
    monkeypatch.setattr(bs, "detroit_live", lambda window: {}["missing"])
    assert [r["entity"] for r in bs.discover_repeat_buyers(["detroit"], now=NOW)] == ["SAMPLE DETROIT HOMES LLC"]
    assert entry("detroit")["via"] == "csv" and reason("detroit") == "error:KeyError"


def test_detroit_live_reuses_the_leaderboard_functions_when_robots_allows(monkeypatch):
    def rec(owner, day, price, pid, zip_code="48205"):
        return {"attributes": {"parcel_id": pid, "address": "1 EXAMPLE ST", "zip_code": zip_code, "taxpayer_1": owner, "taxpayer_2": None,
                               "taxpayer_city": "EXAMPLE", "taxpayer_state": "MI", "property_class": "401", "sale_date": day,
                               "amt_sale_price": price}}
    feats = [rec("SAMPLE MOTOR CITY LLC", "2026-02-01", 30000, "01000001."), rec("SAMPLE MOTOR CITY LLC", "2026-05-01", 45000, "01000002."),
             rec("SAMPLE LAND BANK AUTHORITY", "2026-03-01", 20000, "01000003."), rec("REALTOKEN SAMPLE LLC", "2026-03-01", 20000, "01000004."),
             rec("REALTOKEN SAMPLE LLC", "2026-04-01", 25000, "01000005.")]
    net = use(monkeypatch, Net(("parcel_file_current/FeatureServer/0/query", FakeResp(200, {"features": feats})),
                               robots={"services2.arcgis.com": FakeResp(200, text="User-agent: *\nAllow: /\n")}))
    rows = bs.discover_repeat_buyers(["detroit"], now=NOW)
    assert [(r["entity"], r["purchases"], r["evidence"]) for r in rows] == [
        ("SAMPLE MOTOR CITY LLC", 2, f"{bs.DETROIT_LAYER} (parcel_id 01000002.)")]
    assert entry("detroit")["via"] == "live"
    p = net.data("parcel_file_current")[0]["params"]
    assert "sale_date >= DATE '2025-12-03'" in p["where"] and "property_class = '401'" in p["where"] and p["resultOffset"] == 0


# == Milwaukee / Cleveland snapshots ================================================================================================================
def write_csv(path: Path, head, rows, age_days: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(head)
        for r in rows:
            w.writerow([r.get(h, "") for h in head])
    stamp = (NOW - timedelta(days=age_days)).timestamp()
    os.utime(path, (stamp, stamp))
    return path


MPROP_HEAD = ["TAXKEY", "HOUSE_NR_LO", "STREET", "OWNER_NAME_1", "OWNER_MAIL_ADDR", "CONVEY_DATE", "CONVEY_TYPE", "CONVEY_FEE", "LAND_USE",
              "NR_UNITS", "GEO_ZIP_CODE"]


def mprop(key, owner, *, day="2026-04-01 00:00:00", deed="WD", fee="240.00", use_code="8810", units="1", zip_code="53206") -> dict:
    return {"TAXKEY": key, "HOUSE_NR_LO": "1", "STREET": "EXAMPLE", "OWNER_NAME_1": owner, "OWNER_MAIL_ADDR": "1 SAMPLE WAY",
            "CONVEY_DATE": day, "CONVEY_TYPE": deed, "CONVEY_FEE": fee, "LAND_USE": use_code, "NR_UNITS": units, "GEO_ZIP_CODE": zip_code}


def test_milwaukee_reads_entity_conveyances_from_the_local_mprop_snapshot(monkeypatch, tmp_path):
    path = tmp_path / "data" / "milwaukee" / "cache" / "mprop.csv"
    write_csv(path, MPROP_HEAD, [mprop("1", "SAMPLE CREAM CITY LLC"), mprop("2", "SAMPLE CREAM CITY LLC", day="2026-09-01 00:00:00", fee="300.00",
                                                                            zip_code="53208"),
                                 # each excluded conveyance has its own date, fee and ZIP, so counting it would show
                                 mprop("3", "SAMPLE CREAM CITY LLC", deed="QC", day="2026-05-01 00:00:00", fee="270.00", zip_code="53210"),
                                 mprop("4", "SAMPLE CREAM CITY LLC", use_code="8811", day="2026-06-01 00:00:00", fee="210.00",
                                       zip_code="53212"),
                                 mprop("5", "SAMPLE CREAM CITY LLC", fee="0.00", day="2026-07-01 00:00:00", zip_code="53215"),
                                 mprop("6", "DOE JANE", day="2026-08-01 00:00:00", fee="150.00")])
    rows = bs.discover_repeat_buyers(["milwaukee"], now=NOW)
    assert [(r["entity"], r["purchases"], r["zips"], r["price_min"], r["price_max"]) for r in rows] == [
        ("SAMPLE CREAM CITY LLC", 2, ["53206", "53208"], 80000.0, 100000.0)]
    assert rows[0]["evidence"] == f"{bs.MILWAUKEE_DATASET} (TAXKEY 2)" and entry("milwaukee")["via"] == "file"
    write_csv(path, MPROP_HEAD, [mprop("1", "SAMPLE CREAM CITY LLC")], age_days=bs.LOCAL_MAX_AGE_DAYS + 1)
    assert bs.discover_repeat_buyers(["milwaukee"], now=NOW) == [] and reason("milwaukee") == "stale_local_file"


CLE_HEAD = ["OBJECTID", "parcelpin", "parcel_owner", "grantee", "last_transfer_date", "last_sales_amount", "tax_luc", "property_class", "ZIPCTA"]


def test_cleveland_reads_company_sales_from_the_local_property_insights_file(monkeypatch, tmp_path):
    row = lambda pin, owner, day, amount, luc="5100", cls="R": {"OBJECTID": pin, "parcelpin": pin, "parcel_owner": owner,  # noqa: E731
                                                               "grantee": owner, "last_transfer_date": day, "last_sales_amount": amount,
                                                               "tax_luc": luc, "property_class": cls, "ZIPCTA": "44105"}
    write_csv(tmp_path / "data" / "cleveland" / "bulk" / "property_insights.csv", CLE_HEAD, [
        row("10000001", "SAMPLE LAKE ERIE LLC", "2026/01/05 15:40:00+00", "45000"),
        row("10000002", "SAMPLE LAKE ERIE LLC", "2026/07/05 10:00:00+00", "65000", luc="5200"),
        row("10000003", "SAMPLE LAKE ERIE LLC", "2026/03/05 10:00:00+00", "70000", luc="5500"),
        row("10000004", "SAMPLE LAKE ERIE LLC", "2026/03/05 10:00:00+00", "70000", cls="C"),
        row("10000005", "SAMPLE LAKE ERIE LLC", "2024/03/05 10:00:00+00", "70000")])
    rows = bs.discover_repeat_buyers(["cleveland"], now=NOW)
    assert [(r["entity"], r["purchases"], r["price_min"], r["price_max"], r["evidence"]) for r in rows] == [
        ("SAMPLE LAKE ERIE LLC", 2, 45000.0, 65000.0, f"{bs.CLEVELAND_LAYER} (parcelpin 10000002)")]


# == discovery: reasons, cache, dry, crashes, the row contract ===========================================================================================
def test_dayton_and_an_unknown_market_are_reported_never_raised():
    assert bs.discover_repeat_buyers(["Dayton", "atlantis"], now=NOW) == []
    assert reason("dayton") == "no_allowed_source" and reason("atlantis") == "unknown_market"
    assert entry("dayton")["status"] == "skipped"


def test_the_cache_answers_for_30_days_and_dry_never_requests_or_writes(monkeypatch, tmp_path):
    feats = [_group("OWNERNME1", "SALEDATE", "SALEPRICE", "EXAMPLE RENTALS LLC", date(2026, m, 1), 70000 + m, 1, "ZIPCD", "43205") for m in (3, 6)]
    state = tmp_path / "state" / "buyer_sourcing"
    assert bs.discover_repeat_buyers(["columbus"], now=NOW, dry=True) == []
    assert reason("columbus") == "dry_no_cache" and not state.exists()
    net = use(monkeypatch, Net(("franklincountyohio", FakeResp(200, {"features": feats}))))
    live = bs.discover_repeat_buyers(["columbus"], now=NOW)
    assert len(net.data()) == 1 and (state / "cache.db").stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(pde, "TRANSPORT", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no request expected")))
    assert bs.discover_repeat_buyers(["columbus"], now=NOW + timedelta(days=29), dry=True) == live
    assert entry("columbus")["via"] == "cache"
    assert bs.discover_repeat_buyers(["columbus"], now=NOW + timedelta(days=31), dry=True) == []
    assert reason("columbus") == "dry_no_cache"
    use(monkeypatch, net)
    bs.discover_repeat_buyers(["columbus"], now=NOW, refresh=True)
    assert len(net.data()) == 2


def test_dry_reads_a_downloaded_sdf_file_but_never_asks_for_one(monkeypatch, tmp_path):
    assert bs.discover_repeat_buyers(["indianapolis"], now=NOW, dry=True) == [] and reason("indianapolis") == "dry_no_cache"
    state = tmp_path / "state" / "buyer_sourcing"
    state.mkdir(parents=True)
    (state / "SDF_2026.zip").write_bytes(standard_sdf())
    (state / "SDF_2026.zip.json").write_text(json.dumps({"fetched_at": (NOW - timedelta(days=20)).isoformat()}))
    rows = bs.discover_repeat_buyers(["indianapolis"], now=NOW, dry=True)
    assert [r["entity"] for r in rows] == ["SAMPLE HOLDINGS LLC", "QUIET CREEK PROPERTIES INC"]
    assert not (state / "cache.db").exists() and (state / "SDF_2026.zip").read_bytes() == standard_sdf()   # dry: not even reduced


def test_an_extract_of_another_version_is_dropped_and_fetched_again(monkeypatch, tmp_path):
    state = tmp_path / "state" / "buyer_sourcing"
    state.mkdir(parents=True)
    (state / "SDF_2026.zip").write_bytes(b"an older extract")
    (state / "SDF_2026.zip.json").write_text(json.dumps({"checked_at": (NOW - timedelta(days=1)).isoformat(), "extract": 0}))
    body = standard_sdf()
    net = use(monkeypatch, _sdf_net(body))
    rows = bs.discover_repeat_buyers(["indianapolis"], now=NOW)
    assert [r["entity"] for r in rows] == ["SAMPLE HOLDINGS LLC", "QUIET CREEK PROPERTIES INC"]
    assert [c["method"] for c in net.data()] == ["HEAD", "GET"]                     # a day-old copy, but not one this version wrote
    assert json.loads((state / "SDF_2026.zip.json").read_text())["extract"] == bs.SDF_EXTRACT_VERSION


def test_a_crashing_source_is_reported_and_the_others_still_answer(monkeypatch):
    feats = [_group("OWNERNME1", "SALEDATE", "SALEPRICE", "EXAMPLE RENTALS LLC", date(2026, m, 1), 70000, 1, "ZIPCD", "43205") for m in (3, 6)]
    use(monkeypatch, Net(("franklincountyohio", FakeResp(200, {"features": feats})), ("data-downloads", FakeResp(200, text=SUMMIT_HTML)),
                         ("SC750_NXMPSALES", FakeResp(200, content=summit_zip([])))))
    monkeypatch.setattr(bs, "parse_summit", lambda *a, **k: (_ for _ in ()).throw(ValueError("boom")))
    rows = bs.discover_repeat_buyers(["akron", "columbus"], now=NOW)
    assert [r["entity"] for r in rows] == ["EXAMPLE RENTALS LLC"]
    assert entry("akron")["status"] == "error" and reason("akron") == "error:ValueError"


def test_every_row_has_exactly_the_contract_keys_and_never_names_a_person(monkeypatch, tmp_path):
    write_board(tmp_path, "20261127", [board_row("SAMPLE DETROIT HOMES LLC", 3)])
    feats = [_group("OWNERNME1", "SALEDATE", "SALEPRICE", owner, date(2026, m, 1), 70000, 1, "ZIPCD", "43205")
             for owner in ("EXAMPLE RENTALS LLC", "DOE JANE", "DOE JANE & ROE RICHARD") for m in (3, 6)]
    use(monkeypatch, Net(("franklincountyohio", FakeResp(200, {"features": feats}))))
    rows = bs.discover_repeat_buyers(["columbus", "detroit"], now=NOW)
    assert [r["market"] for r in rows] == ["columbus", "detroit"]
    for r in rows:
        assert tuple(r) == bs.ROW_KEYS and isinstance(r["zips"], list) and isinstance(r["purchases"], int)
        assert isinstance(r["price_min"], float) and date.fromisoformat(r["last_purchase"]) <= NOW.date()
    assert "DOE" not in json.dumps(rows) and bs.last_report()["rows"] == 2
    assert {e["market"]: e["returned"] for e in bs.last_report()["sources"]} == {"columbus": 1, "detroit": 1}


def test_the_cli_prints_counts_and_codes_without_names_unless_asked(capsys, tmp_path):
    write_board(tmp_path, "20261127", [board_row("SAMPLE DETROIT HOMES LLC", 3)])
    as_of = ["--now", NOW.isoformat()]                                   # pinned: the board's date and window never age with the real clock
    assert bs.main(["--markets", "detroit,dayton", "--dry", *as_of]) == 0
    out = capsys.readouterr().out
    assert '"no_allowed_source"' in out and "SAMPLE" not in out
    bs.main(["--markets", "detroit", "--dry", "--rows", *as_of])
    assert "SAMPLE DETROIT HOMES LLC" in capsys.readouterr().out
    bs.main(["--markets", "detroit", "--dry", "--rows", "--now", "2027-03-08"])     # 101 days after the board was written: stale
    out = capsys.readouterr().out
    assert "SAMPLE DETROIT HOMES LLC" not in out and '"dry_no_cache:stale_local_file"' in out
    with pytest.raises(SystemExit):
        bs.main(["--markets", "detroit", "--dry", "--now", "yesterday"])


# == the ZIP filter (what a P1_BUYER_BLITZ directive asks for) =====================================================================================
def test_a_zip_filter_keeps_companies_with_a_recorded_purchase_there_and_lists_that_zip_first(monkeypatch):
    g = lambda owner, m, z: _group("OWNERNME1", "SALEDATE", "SALEPRICE", owner, date(2026, m, 1), 70000 + m, 1, "ZIPCD", z, alias="N")  # noqa: E731
    feats = [g("EXAMPLE RENTALS LLC", 3, "43211"), g("EXAMPLE RENTALS LLC", 4, "43211"), g("EXAMPLE RENTALS LLC", 6, "43206"),
             g("SAMPLE HOLDINGS LLC", 3, "43205"), g("SAMPLE HOLDINGS LLC", 6, "43205")]
    net = use(monkeypatch, Net(("franklincountyohio", FakeResp(200, {"features": feats}))))
    rows = bs.discover_repeat_buyers(["columbus"], now=NOW, zips=["43206"])
    assert [(r["entity"], r["purchases"], r["zips"]) for r in rows] == [("EXAMPLE RENTALS LLC", 3, ["43206", "43211"])]
    assert (entry("columbus")["repeat"], entry("columbus")["outside_zips"], bs.last_report()["zips"]) == (1, 1, ["43206"])
    rows = bs.discover_repeat_buyers(["columbus"], now=NOW)                     # the same cached purchases, no filter: both companies
    assert [(r["entity"], r["zips"]) for r in rows] == [("EXAMPLE RENTALS LLC", ["43211", "43206"]), ("SAMPLE HOLDINGS LLC", ["43205"])]
    assert len(net.data()) == 1 and entry("columbus")["via"] == "cache" and "outside_zips" not in entry("columbus")
    assert "zips" not in bs.last_report()


def test_a_zip_filter_never_guesses_a_zip_for_a_source_that_records_none():
    """Hamilton's layer keeps no property ZIP: under a ZIP filter Cincinnati is skipped before any request (the autouse transport fails on
    one); its companies come only from a market-wide discovery (zips=None)."""
    assert bs.discover_repeat_buyers(["cincinnati", "dayton"], now=NOW, zips=["45205"]) == []
    assert reason("cincinnati") == "no_property_zips" and entry("cincinnati")["status"] == "skipped" and reason("dayton") == "no_allowed_source"
    assert not bs.records_zips("cincinnati") and bs.records_zips("Columbus") and not bs.records_zips("dayton")
    assert not bs.records_zips("atlantis") and bs.ZIPLESS_SOURCES == {bs.SRC_HAMILTON} and bs.HAMILTON.zip is None
    rows = [{"entity": "SAMPLE HOLDINGS LLC", "zips": []}, {"entity": "EXAMPLE RENTALS LLC", "zips": ["45205", "45211"]}, "not a row"]
    assert bs.rows_in_zips(rows, ["45211"]) == rows[1:2] and bs.rows_in_zips(rows, None) == rows[:2]
    assert bs.rows_in_zips(rows, "45205, 45999") == rows[1:2] and bs.rows_in_zips(rows, ["4521", "abcde"]) == []
    assert bs.zip_filter(None) is None and bs.zip_filter(["45205-1234", " 45211 ", "4521", 45999]) == {"45205", "45211", "45999"}


def test_a_zip_filter_looks_at_every_recorded_zip_not_only_the_ten_a_row_lists():
    ps = [purchase(zip_code=f"462{i:02d}", deal=f"d{i}-{k}", day=date(2026, 5, 1 + k)) for i in range(1, 12) for k in range(2)]
    ps.append(purchase(zip_code="46299", deal="d-last", day=date(2026, 7, 1)))
    m = bs.MARKETS["indianapolis"]
    [plain], _ = bs.finish(bs.tally(ps, window()), m, bs.SRC_SDF, min_purchases=2)
    assert len(plain["zips"]) == bs.ZIPS_PER_ROW and "46299" not in plain["zips"]
    [kept], counts = bs.finish(bs.tally(ps, window()), m, bs.SRC_SDF, min_purchases=2, zips=bs.zip_filter(["46299"]))
    assert kept["zips"][0] == "46299" and len(kept["zips"]) == bs.ZIPS_PER_ROW and counts["outside_zips"] == 0
    assert kept["purchases"] == plain["purchases"] == 23                          # the count stays the company's whole record
    assert bs.finish(bs.tally(ps, window()), m, bs.SRC_SDF, min_purchases=2, zips=frozenset())[0] == []    # no valid ZIP: nothing kept


def test_tier_three_markets_are_known_and_skipped_until_a_source_is_checked():
    assert bs.discover_repeat_buyers(["memphis", "birmingham"], now=NOW, zips=["38106"]) == []
    assert reason("memphis") == reason("birmingham") == "no_allowed_source"
    assert (bs.MARKETS["memphis"].tier, bs.MARKETS["memphis"].state, bs.MARKETS["birmingham"].state, bs.TIER_WEIGHT[3]) == (3, "TN", "AL", 1)
    assert bs.market_keys(None)[-2:] == ["memphis", "birmingham"]                 # Tier 3 last


def test_the_cli_takes_a_zip_filter(capsys, tmp_path):
    write_board(tmp_path, "20261127", [board_row("SAMPLE DETROIT HOMES LLC", 3), board_row("EXAMPLE MOTOR HOMES LLC", 2, zips="48219:2")])
    as_of = ["--now", NOW.isoformat()]
    assert bs.main(["--markets", "detroit", "--zips", "48227", "--dry", "--rows", *as_of]) == 0
    out = capsys.readouterr().out
    assert "SAMPLE DETROIT HOMES LLC" in out and "EXAMPLE MOTOR HOMES LLC" not in out and '"outside_zips": 1' in out
    with pytest.raises(SystemExit):
        bs.main(["--markets", "detroit", "--zips", "48227,4822", "--dry", *as_of])
