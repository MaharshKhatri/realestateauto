"""2026-11-19 sheriff-sale pipeline upgrade: equalized-value equity tiers, the partial-payoff and unit guards, the FRFPA
queue split, adjournments left and urgent sorting, and the internal "[njw-sheriff]" digest.

The pages and parcels in tests/fixtures/sheriff/ are hand-built: invented parties, streets and figures (Test Lane,
Sample Court ...). Dates are fixed: "today" is 2026-11-19 in every digest test."""
from __future__ import annotations

import json
from datetime import date, datetime

import pytest
from pypdf import PdfReader

from agents.base import AgentContext
from agents.scrapers import sheriff_sale_agent as ssa
from agents.scrapers.njgis_client import feature_to_property
from agents.scrapers.sheriff_sale_agent import (SaleListing, SheriffSaleAgent, adjournments_left, assess_sale,
                                                frfpa_queue, parse_detail_page, sale_sort_key, unit_markers)
from conftest import FIXTURES
from db.models import DistressSignal, SignalType, SwarmState
from engine import sheriff_digest as sd

SH = FIXTURES / "sheriff"
TODAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 19, 10, 0)
FLAT = {"ratios": {"1332": {"name": "TEST TWP", "avg": 100.0}, "0211": {"name": "ELMWOOD PARK BORO", "avg": 108.46}}}


def _assess(**kw):
    base = dict(net_value=400_000, mun_code="1332", payoff=250_000, prior_liens=None, bldg_desc="2STY FRAME",
                address="10 Test Lane", occupancy="OCCUPIED", absentee=False, adjournments_used=0, table=FLAT)
    base.update(kw)
    return assess_sale(**base)


# -- (1) equalized-value equity tiers -----------------------------------------------------------------------------
@pytest.mark.parametrize("payoff,tier,equity", [
    (250_000, "A", 150_000),       # exactly $150,000 is tier A
    (250_001, "B", 149_999),
    (325_000, "B", 75_000),        # exactly $75,000 is tier B
    (325_001, "C", 74_999),
])
def test_tier_thresholds_use_equalized_value_minus_payoff(payoff, tier, equity):
    r = _assess(payoff=payoff)
    assert r["equalized_value"] == 400_000 and r["equity_estimate"] == equity and r["tier"] == tier


def test_equalized_value_divides_net_value_by_the_chapter_123_ratio():
    r = _assess(net_value=150_000, mun_code="1205", payoff=200_000, table=None)    # the real table: Edison, 28.74%
    assert r["ch123_ratio_pct"] == 28.74
    assert r["equalized_value"] == round(150_000 / 0.2874)
    assert r["tier"] == "A"                                  # ~$522K value, $200K payoff


def test_a_ratio_printed_above_100_percent_is_used_as_printed():
    """The conservative direction: value comes out lower than the assessment (not capped to 100%)."""
    r = _assess(mun_code="0211")
    assert r["equalized_value"] == round(400_000 / 1.0846)


def test_prior_liens_come_off_the_equity():
    assert _assess(payoff=250_000, prior_liens=1)["tier"] == "B"
    assert _assess(payoff=240_000, prior_liens=10_000)["tier"] == "A"
    assert _assess(payoff=240_000, prior_liens=10_000)["equity_estimate"] == 150_000


def test_missing_ratio_means_no_tier_and_a_note():
    r = _assess(mun_code="9999")
    assert r["tier"] is None and "no_ratio" in r["tier_flags"] and "Chapter 123" in r["tier_note"]
    assert r["equity_estimate"] is None and r["equalized_value"] is None


def test_missing_assessment_or_payoff_means_no_tier():
    assert _assess(net_value=None)["tier"] is None and "no_assessment" in _assess(net_value=None)["tier_flags"]
    assert _assess(payoff=None)["tier"] is None and "no_payoff" in _assess(payoff=None)["tier_flags"]


# -- (2) partial-payoff guard -------------------------------------------------------------------------------------
def test_payoff_under_a_quarter_of_equalized_value_is_tier_c_and_never_equity():
    r = _assess(payoff=99_999)
    assert r["tier"] == "C" and "partial_payoff" in r["tier_flags"]
    assert r["equity_estimate"] is None                       # never called equity
    assert "first mortgage" in r["tier_note"]


def test_payoff_at_exactly_a_quarter_is_not_partial():
    r = _assess(payoff=100_000)
    assert "partial_payoff" not in r["tier_flags"] and r["tier"] == "A"


# -- (3) unit guard -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bldg,address", [
    ("PAPILLON", "5 Test Ct"), ("LA MARGUERITE", None), ("STRATFORD", ""), ("WELLINGTON", None), ("EDGEBROOK", None),
    ("CHESAPEAK", None), ("SCH-II TH", None), ("2 BDR W/DEN", None), ("W/DEN", None), ("2STY TH", None),
    ("TOWNHOUSE", None), ("GARDEN APT", None), ("CONDO", None),
    (None, "5 TEST COURT UNIT 4B"), (None, "12 Sample St Apt 3"), (None, "12 Sample St #3"),
])
def test_condo_and_townhouse_markers_are_found(bldg, address):
    assert unit_markers(bldg, address), (bldg, address)


@pytest.mark.parametrize("bldg,address", [
    ("2.5STY FRAME", "10 Test Lane"), ("SPLIT LEVEL", "5th Ave"), ("2STY FRAME", "7 SOUTH ST"),
    ("STRATFORD COLONIAL 2STY FRAME", "9 Test Rd"),           # a model name next to ordinary construction words
    ("2 FAMILY", "3 Test Pl"), (None, "United Way"), ("", ""), ("1.5STY BRICK", "5TH STREET"),
])
def test_ordinary_houses_are_not_units(bldg, address):
    assert unit_markers(bldg, address) == []


def test_unit_is_tier_c_even_with_big_equity():
    r = _assess(bldg_desc="PAPILLON", payoff=50_000)
    assert r["tier"] == "C" and "condo_townhouse_unit" in r["tier_flags"] and "PAPILLON" in r["tier_note"]
    r = _assess(address="5 TEST COURT UNIT 4B", payoff=50_000)
    assert r["tier"] == "C"


def test_unit_guard_works_without_a_ratio():
    assert _assess(bldg_desc="SCH-II TH", mun_code="9999")["tier"] == "C"


# -- (4) FRFPA queue split ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("occupancy,absentee,queue", [
    ("VACANT", False, "presumed_exempt"), ("VACANT", None, "presumed_exempt"), ("OCCUPIED", True, "presumed_exempt"),
    ("UNKNOWN", True, "presumed_exempt"), (None, True, "presumed_exempt"),
    ("OCCUPIED", False, "frfpa_letters_only"), ("OWNER", False, "frfpa_letters_only"),
    ("UNKNOWN", False, "frfpa_letters_only"), (None, False, "frfpa_letters_only"),
    (None, None, "frfpa_letters_only"),                       # unknown mailing: treated as covered
    ("TENANT", False, "frfpa_letters_only"),                  # only the operator's confirmation makes it exempt
])
def test_frfpa_queue_split(occupancy, absentee, queue):
    assert frfpa_queue(occupancy, absentee) == queue


def test_absentee_is_stored_as_yes_no_only():
    assert _assess(absentee=True)["absentee_owner"] == "yes"
    assert _assess(absentee=False)["absentee_owner"] == "no"
    assert _assess(absentee=None)["absentee_owner"] is None


# -- (5) adjournments left and the urgent sort --------------------------------------------------------------------
def test_adjournments_left_is_five_minus_used_never_negative():
    assert [adjournments_left(n) for n in (0, 1, 4, 5, 6, None)] == [5, 4, 1, 0, 0, 5]
    from engine.streams.s3_surplus_overages import STATUTORY_ADJOURNMENTS
    assert ssa.STATUTORY_ADJOURNMENTS == STATUTORY_ADJOURNMENTS


def test_sort_urgent_first_then_tier_then_date():
    rows = [
        ("far B", date(2027, 1, 20), 4, "B"), ("far A later", date(2027, 2, 20), 4, "A"),
        ("far A sooner", date(2027, 1, 25), 4, "A"),
        ("soon C", date(2026, 11, 24), 4, "C"),               # within 7 days: urgent whatever the tier
        ("last adjournment", date(2027, 3, 1), 1, "B"),       # <= 1 left: urgent
        ("exhausted", date(2027, 3, 5), 0, "A"),
    ]
    ordered = sorted(rows, key=lambda r: sale_sort_key(r[1], r[2], r[3], TODAY))
    assert [r[0] for r in ordered] == ["exhausted", "last adjournment", "soon C", "far A sooner", "far A later", "far B"]
    # inside the urgent group: tier A before B before C, then the sale date
    urgent = [("b", date(2026, 11, 21), 4, "B"), ("a", date(2026, 11, 25), 4, "A")]
    assert [r[0] for r in sorted(urgent, key=lambda r: sale_sort_key(r[1], r[2], r[3], TODAY))] == ["a", "b"]


def test_seven_days_is_urgent_eight_is_not():
    assert sale_sort_key(date(2026, 11, 26), 4, "C", TODAY)[0] == 0
    assert sale_sort_key(date(2026, 11, 27), 4, "C", TODAY)[0] == 1


# -- the stored signal (fixture pages -> real parsers -> _store) ---------------------------------------------------
FEATURES = json.loads((SH / "features.json").read_text())
PAGES = {"91000001": "detail_vacant_urgent", "91000002": "detail_occupied_equity",
         "91000003": "detail_partial_association", "91000004": "detail_unit", "91000005": "detail_no_ratio",
         "91000006": "detail_thin_equity"}
COUNTIES = {"91000001": "Monmouth", "91000002": "Middlesex"}


def _store_all(db):
    ctx = AgentContext(session=db, http=None)
    agent = SheriffSaleAgent()
    for number, name in PAGES.items():
        d = parse_detail_page((SH / f"{name}.html").read_text())
        county = COUNTIES.get(number, "Monmouth")
        d["parsed_city"] = "TESTVILLE"                       # what _match_parcel sets from the county's town list
        listing = SaleListing(county=county, sheriff_number=number, sale_date=d["sale_date"],
                              plaintiff=d["fields"]["plaintiff"], defendant=d["fields"]["defendant"],
                              address=d["address"], status="Scheduled", property_id=number, detail=d)
        agent._store(ctx, listing, FEATURES[number])
    db.flush()
    return ctx


def _meta(db, number):
    sig = db.query(DistressSignal).filter(DistressSignal.signal_type == SignalType.SHERIFF_SALE,
                                          DistressSignal.source_ref.like(f"%:{number}")).one()
    return sig, sig.raw_metadata_json


def test_store_writes_the_tier_queue_and_adjournments_on_the_signal(db):
    ctx = _store_all(db)
    sig, m = _meta(db, "91000001")
    assert m["tier"] == "A" and m["frfpa_queue"] == "presumed_exempt" and m["absentee_owner"] == "yes"
    assert m["adjournments_used"] == 4 and m["adjournments_left"] == 1
    assert m["equalized_value"] == round(400_000 / 0.9805) and m["ch123_ratio_pct"] == 98.05
    assert m["equity_estimate"] == m["equalized_value"] - 180_000 - 6_000
    # the keys the other streams read are untouched
    assert m["payoff_estimate"] == 180_000 and m["prior_liens"] == 6_000 and m["occupancy"] == "VACANT"
    assert m["adjournments_total"] == 4 and m["county"] == "Monmouth" and sig.amount_owed == 180_000
    _, m2 = _meta(db, "91000002")
    assert m2["tier"] == "B" and m2["frfpa_queue"] == "frfpa_letters_only" and m2["adjournments_left"] == 4
    assert _meta(db, "91000003")[1]["tier"] == "C" and "partial_payoff" in _meta(db, "91000003")[1]["tier_flags"]
    assert _meta(db, "91000004")[1]["tier"] == "C" and "condo_townhouse_unit" in _meta(db, "91000004")[1]["tier_flags"]
    m5 = _meta(db, "91000005")[1]
    assert m5["tier"] is None and "no_ratio" in m5["tier_flags"]
    assert _meta(db, "91000006")[1]["tier"] == "C"
    assert ctx.metrics["sheriff_tier_a"] == 1 and ctx.metrics["sheriff_tier_b"] == 1
    assert ctx.metrics["sheriff_tier_c"] == 3 and ctx.metrics["sheriff_tier_none"] == 1
    assert ctx.metrics["sheriff_no_ratio"] == 1


# -- (6) the digest -----------------------------------------------------------------------------------------------
def _pdf_text(path):
    pages = PdfReader(str(path)).pages
    assert len(pages) == 1
    return pages[0].extract_text().replace("\n", " ")


def test_digest_lists_tier_a_and_b_only_urgent_first(db):
    _store_all(db)
    dg = sd.build_digest(db, NOW)
    assert [r.tier for r in dg.rows] == ["A", "B"]
    first, second = dg.rows
    assert first.urgent and first.sale_date == date(2026, 11, 23) and first.adjournments_left == 1
    assert first.queue == "presumed_exempt" and first.county == "Monmouth" and first.town == "Middletown"
    assert first.street == "10 Test Lane" and first.payoff == 180_000
    assert not second.urgent and second.queue == "frfpa_letters_only" and second.adjournments_left == 4
    assert dg.counts["tier_a"] == 1 and dg.counts["tier_b"] == 1 and dg.counts["tier_c"] == 3
    assert dg.counts["no_tier"] == 1 and dg.counts["urgent"] == 1
    assert dg.counts["presumed_exempt"] == 1 and dg.counts["frfpa_letters_only"] == 1
    # tier C (association, unit, thin equity) and the un-tiered sale are not rows
    assert "Harbor" not in dg.text and "Nowhere" not in dg.text and "Thin Test" not in dg.text


def test_digest_retiers_sales_stored_before_the_tiering_existed(db):
    _store_all(db)
    for sig in db.query(DistressSignal).all():           # an old signal: none of the new keys
        meta = {k: v for k, v in sig.raw_metadata_json.items()
                if k not in ("tier", "tier_flags", "tier_note", "equity_estimate", "equalized_value", "frfpa_queue",
                             "adjournments_left", "adjournments_used", "ch123_ratio_pct", "absentee_owner",
                             "net_value", "bldg_desc")}
        sig.raw_metadata_json = meta
    db.flush()
    assert [r.tier for r in sd.build_digest(db, NOW).rows] == ["A", "B"]


def test_digest_never_shows_a_defendant_or_a_person_plaintiff(db):
    _store_all(db)
    sig, _ = _meta(db, "91000001")
    sig.plaintiff_or_lienholder = "JOHN Q SAMPLE"          # a private plaintiff: never named
    db.flush()
    dg = sd.build_digest(db, NOW)
    assert dg.rows[0].plaintiff == "(individual)" and dg.rows[1].plaintiff == "SPECIMEN MORTGAGE TRUST 2020-1"
    body = dg.text.upper()
    assert "ALPHA TESTER" not in body and "BRAVO EXAMPLE" not in body and "JOHN Q" not in body
    assert "SAMPLE LAW GROUP" not in body                     # no attorney firm either


def test_a_suppressed_address_is_shown_only_as_lead_number(db):
    from engine import compliance
    _store_all(db)
    lead_id = db.query(DistressSignal).filter(DistressSignal.source_ref.like("%:91000001")).one().property.lead.id
    assert compliance.suppress_address(db, "10 Test Lane, Testville NJ 07001", source="daniels_law")
    dg = sd.build_digest(db, NOW)
    row = dg.rows[0]
    assert row.suppressed and row.street == f"lead #{lead_id}" and row.town == ""
    assert "Test Lane" not in dg.text and "TEST LANE" not in dg.text.upper()
    assert f"lead #{lead_id}" in dg.text
    assert "22 Sample Court" in dg.text                       # the other row is unaffected


def test_pdf_is_one_page_with_the_rows_and_no_names(db, tmp_path):
    _store_all(db)
    dg = sd.build_digest(db, NOW)
    path = sd.render_pdf(tmp_path / "q.pdf", dg, {"name": "Sam Operator"})
    text = _pdf_text(path)
    assert "10 Test Lane" in text and "22 Sample Court" in text and "presumed_exempt" in text
    assert "frfpa_letters_only" in text and "URGENT" in text and "N.J.S.A. 2A:17-36" in text
    for secret in ("ALPHA TESTER", "BRAVO EXAMPLE", "Alpha", "Bravo"):
        assert secret not in text
    assert "never a promise to stop or postpone" in text


def test_pdf_stays_on_one_page_with_many_rows(db, tmp_path):
    _store_all(db)
    dg = sd.build_digest(db, NOW)
    dg.rows = dg.rows * 60
    sd.render_pdf(tmp_path / "big.pdf", dg, {})
    assert len(PdfReader(str(tmp_path / "big.pdf")).pages) == 1


def test_closed_on_hold_and_past_sales_are_left_out(db):
    _store_all(db)
    sig1, _ = _meta(db, "91000001")
    sig1.status = "Purchased - 3rd Party"
    sig2, m = _meta(db, "91000002")
    sig2.raw_metadata_json = {**m, "on_hold": True}
    db.flush()
    assert sd.build_digest(db, NOW).rows == []
    sig1.status = "Scheduled"
    sig1.scheduled_auction_date = date(2026, 11, 18)         # yesterday
    db.flush()
    assert sd.build_digest(db, NOW).rows == []


# -- the daily hook in the firm tick ------------------------------------------------------------------------------
def _capture(monkeypatch):
    from engine import cloud_desk as cd
    sent: list[dict] = []

    def fake(user, pw, subject, body, files, factory=None):
        sent.append({"subject": subject, "body": body, "files": [f.name for f in files],
                     "text": [_pdf_text(f) for f in files]})
    monkeypatch.setattr(cd, "_send_self_files", fake)
    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "app-password-for-tests")
    return sent


def test_daily_tick_mails_once_a_day_with_counts_only(db, monkeypatch):
    _store_all(db)
    db.commit()
    sent = _capture(monkeypatch)
    out = sd.daily_tick(NOW)
    assert out == {"sheriff_tier_a": 1, "sheriff_tier_b": 1, "sheriff_digest_mailed": 1}
    assert len(sent) == 1 and sent[0]["subject"].startswith("[njw-sheriff] 2026-11-19")
    assert sent[0]["files"] == ["sheriff_equity_queue_2026-11-19.pdf"] and "10 Test Lane" in sent[0]["text"][0]
    assert sd.daily_tick(NOW.replace(hour=14)) == {} and len(sent) == 1           # once a day
    out = sd.daily_tick(datetime(2026, 11, 20, 10, 0))
    assert out["sheriff_digest_mailed"] == 1 and len(sent) == 2                   # the next day mails again


def test_daily_tick_without_gmail_is_not_marked_done(db, monkeypatch):
    _store_all(db)
    db.commit()
    sent = _capture(monkeypatch)
    monkeypatch.delenv("SMTP_USER")
    out = sd.daily_tick(NOW)
    assert out["sheriff_digest_mailed"] == 0 and sent == []
    assert db.get(SwarmState, sd.STATE_KEY) is None                                # it tries again on the next run
    monkeypatch.setenv("SMTP_USER", "me@example.com")
    assert sd.daily_tick(NOW)["sheriff_digest_mailed"] == 1


def test_a_day_with_no_tier_a_or_b_mails_nothing_and_is_recorded(db, monkeypatch):
    sent = _capture(monkeypatch)
    out = sd.daily_tick(NOW)
    assert out == {"sheriff_tier_a": 0, "sheriff_tier_b": 0, "sheriff_digest_mailed": 0} and sent == []
    db.expire_all()
    assert db.get(SwarmState, sd.STATE_KEY).value_json["day"] == "2026-11-19"
    assert sd.daily_tick(NOW) == {}


def test_dry_run_sends_and_records_nothing(db, monkeypatch):
    _store_all(db)
    db.commit()
    sent = _capture(monkeypatch)
    assert sd.daily_tick(NOW, send=False)["sheriff_digest_mailed"] == 0 and sent == []
    assert db.get(SwarmState, sd.STATE_KEY) is None


def test_the_firm_tick_runs_the_digest_hook(db, monkeypatch):
    from engine import swarm_firm
    monkeypatch.setattr(swarm_firm, "run_streams", lambda **kw: {})
    _store_all(db)
    db.commit()
    now = datetime(2026, 11, 19, 10, 0)
    out = swarm_firm.tick(now=now, send=False)
    assert out["sheriff_tier_a"] == 1 and out["sheriff_tier_b"] == 1 and out["sheriff_digest_mailed"] == 0
    assert "sheriff_tier_a" not in swarm_firm.tick(now=now, send=False, only=["s10"])


def test_the_desk_run_log_gets_the_sheriff_counts_only():
    import inspect
    from engine import cloud_desk
    src = inspect.getsource(cloud_desk._work)
    assert 'startswith("sheriff_")' in src


def test_digest_module_has_no_person_name_fields():
    """The row type has no defendant / owner field at all."""
    fields = set(sd.DigestRow.__dataclass_fields__)
    assert not {"defendant", "owner", "owner_name", "contact_name"} & fields


def test_burlington_has_chapter123_ratios_and_is_an_extra_sheriff_county():
    import yaml
    from core.config import settings
    from agents.scrapers.sheriff_sale_agent import NJ_COUNTY_IDS
    ratios = yaml.safe_load(open("config/streams/nj_chapter123_ratios.yaml"))["ratios"]
    burl = {k: v for k, v in ratios.items() if v["county"] == "Burlington"}
    assert len(burl) == 40 and all(k.startswith("03") for k in burl)
    assert all(v["lower"] < v["avg"] < v["upper"] for v in burl.values())
    assert "Burlington" in NJ_COUNTY_IDS and "Burlington" in (settings().get("sheriff_sales") or {}).get("extra_counties", [])
