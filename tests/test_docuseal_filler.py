"""scripts/contract_packet_builder.py, the DocuSeal .docx filler (2026-12-02): our roles' fields filled, every other party's field blank, every signature and
signing-date line blank (nobody is signed for), no tag text left, output only where it is private. Every template, street, name and number here is invented;
the last test reads the operator's real templates (when the folder exists) and writes only into tmp_path."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import zipfile
from datetime import date
from pathlib import Path

import pytest

docx = pytest.importorskip("docx")
from docx.shared import Pt  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import contract_packet_builder as cb  # noqa: E402

HEX = "0123456789abcdef0123456789abcdef"
SIGN = "_" * 24
REAL_TEMPLATES = ROOT / "templates" / "docuseal"


@pytest.fixture(autouse=True)
def _private_dirs(tmp_path, monkeypatch):
    """Default output folders point into tmp_path, and the shared earnest-money cross-check is pinned off (one test turns it on)."""
    monkeypatch.setenv(cb.DOCX_OUT_ENV, str(tmp_path / "default_packets"))
    monkeypatch.setenv("READY_TO_SIGN_DIR", str(tmp_path / "rts"))
    monkeypatch.setattr(cb, "_pilot_emd", lambda price: None)


# -- synthetic templates ------------------------------------------------------------------------------------------------------------------------------------------------
def _tag_run(p, text):
    r = p.add_run(text)
    r.font.size, r.bold, r.font.name = Pt(8.5), False, "Arial"
    return r


def _para(doc, *parts):
    """parts: plain strings are bold labels, ("tag", text) are tag runs."""
    p = doc.add_paragraph()
    for part in parts:
        if isinstance(part, tuple):
            _tag_run(p, part[1])
        else:
            p.add_run(part).bold = True
    return p


def make_template(path: Path, *, header: bool = False) -> Path:
    doc = docx.Document()
    _para(doc, "Property ", ("t", "{{Property Address;role=Buyer}}"))
    _para(doc, "Purchase price ", ("t", "{{Purchase Price;type=number;format=usd;role=Buyer}}"))
    _para(doc, "Fee ", ("t", "{{Assignment Fee;type=number;format=usd;role=Assignor}}"))
    _para(doc, "Closing ", ("t", "{{Closing Date;type=date;role=Buyer}}"))
    _para(doc, "Earnest money ", ("t", "{{EMD 500;type=checkbox;role=Buyer;required=false}}"), " $500 ", ("t", "{{EMD 1000;type=checkbox;role=Buyer;required=false}}"), " $1,000")
    _para(doc, "Escrow file ", ("t", "{{Escrow File Number;role=Buyer;required=false}}"))
    _para(doc, "Loss cap ", ("t", "{{Loss Cap Per Party;type=number;format=usd;role=Venture Partner}}"))
    _para(doc, "Seller email ", ("t", "{{Seller 1 Email;type=text;role=Seller}}"))
    _para(doc, "Assignee ", ("t", "{{Assignee Legal Name;role=Assignee}}"))
    _para(doc, "Seller agrees ", ("t", "{{Seller Agrees;type=checkbox;role=Seller}}"))
    _para(doc, "Seller date ", ("t", "{{Seller Moving Date;type=date;role=Seller}}"))
    _para(doc, "Partner cash ", ("t", "{{Originating Partner Cash;type=number;format=usd;role=Originating Partner}}"))
    _para(doc, "Buyer signature ", ("t", "{{Buyer Signature;type=signature;role=Buyer}}"), " Date ", ("t", "{{Date;type=datenow;role=Buyer}}"))
    _para(doc, "Seller signature ", ("t", "{{Seller 1 Signature;type=signature;role=Seller}}"), " Initials ", ("t", "{{Seller Initials;type=initials;role=Seller}}"))
    p = doc.add_paragraph()                                                    # a tag split across two runs, the first one bold
    p.add_run("Title email ")
    first = p.add_run("{{Title ")
    first.bold, first.font.size = True, Pt(8.5)
    p.add_run("Email;type=text;role=Buyer}}").font.size = Pt(8.5)
    table = doc.add_table(rows=1, cols=2)                                      # a tag inside a table cell
    table.cell(0, 0).paragraphs[0].add_run("Parcel ID")
    _tag_run(table.cell(0, 1).paragraphs[0], "{{Parcel ID;role=Buyer}}")
    if header:
        doc.sections[0].header.paragraphs[0].add_run("{{Property Address Page 2;role=Buyer}}")
    doc.save(str(path))
    return path


PAYLOAD = {"Property Address": "123 Example St, Exampleville, OH 45999", "Purchase Price": 12345, "Assignment Fee": 1234.5, "Closing Date": "2026-12-09",
           "EMD 500": True, "EMD 1000": False, "Loss Cap Per Party": 750, "Title Email": "title@example.com", "Parcel ID": "000-0000-0000-00",
           "Property Address Page 2": "123 Example St",
           # values for fields that are NOT ours, and for a signature: all must be ignored
           "Buyer Signature": "Test Buyer", "Date": "2026-12-02", "Seller 1 Email": "seller@example.com", "Assignee Legal Name": "Test Buyer LLC"}


def texts(path: Path) -> list[str]:
    """Every printed paragraph (body, tables, headers) of a saved .docx, read the same way the filler reads it."""
    doc = docx.Document(str(path))
    return [p.text for p in cb._paragraphs(doc)]


def raw_xml(path: Path) -> str:
    with zipfile.ZipFile(path) as z:
        return "".join(z.read(n).decode("utf-8") for n in z.namelist() if n.startswith("word/") and n.endswith(".xml"))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- tags -------------------------------------------------------------------------------------------------------------------------------------------------------------
def test_tag_syntax_defaults_and_attributes():
    t = cb.parse_tag("{{Purchase Price;type=number;format=usd;role=Buyer}}")
    assert (t.name, t.type, t.format, t.role, t.required) == ("Purchase Price", "number", "usd", "Buyer", True)
    t = cb.parse_tag("{{Legal Description;role=Buyer;required=false}}")
    assert (t.type, t.required, t.format) == ("text", False, None)                   # no type = text, required defaults to true
    t = cb.parse_tag("{{type=signature;name=Seller Sign;role=Seller 2}}")
    assert (t.name, t.type, t.role) == ("Seller Sign", "signature", "Seller 2")
    assert cb.parse_tag("{{Orphan}}").role is None and cb.parse_tag("{{Orphan}}").label == "Orphan (no role)"


def test_docx_tags_lists_every_tag_with_its_place(tmp_path):
    tags = cb.docx_tags(make_template(tmp_path / "t.docx", header=True))
    assert len(tags) == 20
    price = next(t for t in tags if t["name"] == "Purchase Price")
    assert {k: price[k] for k in ("type", "format", "role", "required", "paragraph", "story", "split")} == \
           {"type": "number", "format": "usd", "role": "Buyer", "required": True, "paragraph": 1, "story": "body", "split": False}
    split = next(t for t in tags if t["name"] == "Title Email")
    assert split["split"] is True and split["tag"] == "{{Title Email;type=text;role=Buyer}}"
    assert next(t for t in tags if t["name"] == "Parcel ID")["paragraph"] > split["paragraph"]       # the table cell comes after the body paragraphs
    head = next(t for t in tags if t["name"] == "Property Address Page 2")
    assert head["story"].startswith("word/header") and head["role"] == "Buyer"
    assert [t["required"] for t in tags if t["name"].startswith("EMD")] == [False, False]


# -- filling ----------------------------------------------------------------------------------------------------------------------------------------------------------
def test_our_fields_are_filled_theirs_blank_and_nobody_is_signed_for(tmp_path):
    out = tmp_path / "out" / "filled.docx"
    res = cb.fill_docuseal_docx(make_template(tmp_path / "t.docx", header=True), PAYLOAD, out_path=out)
    lines = texts(out)
    assert res["out_path"] == str(out)
    assert res["filled"] == ["Property Address", "Purchase Price", "Assignment Fee", "Closing Date", "Loss Cap Per Party", "Title Email", "Parcel ID",
                             "Property Address Page 2"]
    assert res["checkboxes"] == {"EMD 500": True, "EMD 1000": False}
    assert res["missing"] == ["Escrow File Number"] and res["missing_required"] == []
    assert res["blanked"] == ["Seller 1 Email (Seller)", "Assignee Legal Name (Assignee)", "Seller Agrees (Seller)", "Seller Moving Date (Seller)",
                              "Originating Partner Cash (Originating Partner)", "Buyer Signature (Buyer)", "Date (Buyer)", "Seller 1 Signature (Seller)",
                              "Seller Initials (Seller)"]
    assert res["tags"] == 20 == len(res["filled"]) + len(res["checkboxes"]) + len(res["missing"]) + len(res["blanked"])
    assert "Purchase price $12,345" in lines and "Fee $1,234.50" in lines and "Closing 12/09/2026" in lines and "Loss cap $750" in lines
    assert "Earnest money [X] $500 [ ] $1,000" in lines and "Seller agrees [ ]" in lines
    assert f"Buyer signature {SIGN} Date {SIGN}" in lines and f"Seller signature {SIGN} Initials {SIGN}" in lines
    assert "Title email title@example.com" in lines and "000-0000-0000-00" in lines and "123 Example St" in lines           # split tag, table cell, header
    seller_line = next(x for x in lines if x.startswith("Seller email "))
    assert set(seller_line.removeprefix("Seller email ")) == {"_"} and len(seller_line) > len("Seller email ") + 9
    joined = "\n".join(lines)
    for never in ("seller@example.com", "Test Buyer", "2026-12-02", "12/02/2026"):
        assert never not in joined, never                                                                            # their fields and our signatures stay blank
    assert any("nobody is signed for" in w for w in res["warnings"])
    assert "{{" not in raw_xml(out) and "}}" not in raw_xml(out) and cb.docx_tags(out) == []
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600 and stat.S_IMODE(os.stat(out.parent).st_mode) == 0o700


def test_values_keep_the_tag_runs_formatting_and_a_split_tag_lands_in_its_first_run(tmp_path):
    out = tmp_path / "out" / "filled.docx"
    cb.fill_docuseal_docx(make_template(tmp_path / "t.docx"), PAYLOAD, out_path=out)
    doc = docx.Document(str(out))
    price_run = next(r for p in doc.paragraphs for r in p.runs if r.text == "$12,345")
    assert price_run.font.size == Pt(8.5) and price_run.bold is False and price_run.font.name == "Arial"
    title_para = next(p for p in doc.paragraphs if p.text.startswith("Title email"))
    assert [r.text for r in title_para.runs] == ["Title email ", "title@example.com", ""]
    assert title_para.runs[1].bold is True and title_para.runs[1].font.size == Pt(8.5)


def test_a_document_without_a_header_gets_none(tmp_path):
    out = tmp_path / "out" / "filled.docx"
    cb.fill_docuseal_docx(make_template(tmp_path / "t.docx"), PAYLOAD, out_path=out)
    with zipfile.ZipFile(out) as z:
        assert not [n for n in z.namelist() if "header" in n or "footer" in n]


def test_two_tags_in_one_run_and_a_tag_without_a_role(tmp_path):
    doc = docx.Document()
    _tag_run(doc.add_paragraph(), "Owners {{Owner One;role=Buyer}} and {{Owner Two;role=Seller}} sign {{Loose Field}} here")
    doc.save(str(tmp_path / "t.docx"))
    res = cb.fill_docuseal_docx(tmp_path / "t.docx", {"Owner One": "Test Seller", "Loose Field": "never"}, out_path=tmp_path / "out" / "o.docx")
    line = texts(tmp_path / "out" / "o.docx")[0]
    assert line.startswith("Owners Test Seller and _") and line.endswith(" here") and "never" not in line
    assert res["blanked"] == ["Owner Two (Seller)", "Loose Field (no role)"] and any("no role" in w for w in res["warnings"])


def test_deliberately_blank_values_and_long_values_are_reported_apart_from_missing(tmp_path):
    doc = docx.Document()
    _tag_run(doc.add_paragraph(), "{{Other Addendum Description;role=Buyer;required=false}}")
    _tag_run(doc.add_paragraph(), "{{County;role=Buyer}}")
    doc.save(str(tmp_path / "t.docx"))
    res = cb.fill_docuseal_docx(tmp_path / "t.docx", {"Other Addendum Description": "", "County": "Example " * 9}, out_path=tmp_path / "out" / "o.docx")
    assert res["blanked"] == ["Other Addendum Description (Buyer)"] and res["missing"] == [] and res["long_values"] == ["County"]


@pytest.mark.parametrize("value", ["Test Seller; Sample Seller", "{{Buyer Signature;type=signature;role=Seller}}", "a }} b", "bell\x07"])
def test_a_value_that_could_form_or_break_a_tag_is_refused_and_nothing_is_written(tmp_path, value):
    out = tmp_path / "out" / "filled.docx"
    with pytest.raises(ValueError):
        cb.fill_docuseal_docx(make_template(tmp_path / "t.docx"), {**PAYLOAD, "Property Address": value}, out_path=out)
    assert not out.exists() and not out.parent.exists()


def test_wrong_value_types_are_refused(tmp_path):
    tpl = make_template(tmp_path / "t.docx")
    for bad in ({"EMD 500": "true"}, {"Purchase Price": "about 12k"}, {"Purchase Price": True}, {"Purchase Price": -5}, {"Closing Date": "next week"},
                {"Property Address": True}):
        with pytest.raises(ValueError):
            cb.fill_docuseal_docx(tpl, {**PAYLOAD, **bad}, out_path=tmp_path / "out" / "o.docx")
    assert not (tmp_path / "out" / "o.docx").exists()


def test_number_and_date_formats():
    assert cb._fmt_number("x", 12345, "usd") == "$12,345" and cb._fmt_number("x", "12,345.00", "usd") == "$12,345"
    assert cb._fmt_number("x", 1234.5, "usd") == "$1,234.50" and cb._fmt_number("x", 1234567, None) == "1,234,567"
    assert cb._fmt_date("x", "2026-12-09", None) == "12/09/2026" and cb._fmt_date("x", "2026-12-09", "DD/MM/YYYY") == "09/12/2026"
    assert cb._fmt_date("x", "12/9/2026", "MMMM D, YYYY") == "December 9, 2026" and cb._fmt_date("x", date(2027, 1, 4), None) == "01/04/2027"


def test_the_filler_never_writes_into_a_templates_folder_or_a_tracked_folder(tmp_path):
    (tmp_path / "templates").mkdir()
    tpl = make_template(tmp_path / "templates" / "t.docx")
    with pytest.raises(ValueError, match="templates folder"):
        cb.fill_docuseal_docx(tpl, PAYLOAD, out_path=tmp_path / "templates" / "filled.docx")
    with pytest.raises(ValueError, match="templates folder"):
        cb.fill_docuseal_docx(tpl, PAYLOAD, out_path=tpl)
    tracked = ROOT / "docs" / "docuseal-filler-should-not-exist.docx"
    with pytest.raises(ValueError, match="git-ignored"):
        cb.fill_docuseal_docx(tpl, PAYLOAD, out_path=tracked)
    assert not tracked.exists() and sorted(p.name for p in (tmp_path / "templates").iterdir()) == ["t.docx"]
    cb._check_output(ROOT / "state" / "packets" / "x.docx")                       # the git-ignored folders are allowed
    cb._check_output(ROOT / "data" / "ready_to_sign" / "x.docx")


def test_internal_jargon_is_scrubbed_from_the_filled_copy_only(tmp_path):
    doc = docx.Document()
    doc.add_paragraph().add_run("Inspection contingency · Day-8 kill switch").bold = True
    _tag_run(doc.add_paragraph(), "{{Inspection Deadline;type=date;role=Buyer}}")
    doc.save(str(tmp_path / "t.docx"))
    before = sha(tmp_path / "t.docx")
    res = cb.fill_docuseal_docx(tmp_path / "t.docx", {"Inspection Deadline": "2026-12-03"}, out_path=tmp_path / "out" / "o.docx")
    assert texts(tmp_path / "out" / "o.docx") == ["Inspection contingency", "12/03/2026"] and res["scrubbed"] == ["Day-8 kill switch"]
    assert docx.Document(str(tmp_path / "out" / "o.docx")).paragraphs[0].runs[0].bold is True and sha(tmp_path / "t.docx") == before
    cb.fill_docuseal_docx(tmp_path / "t.docx", {"Inspection Deadline": "2026-12-03"}, out_path=tmp_path / "out" / "keep.docx", scrub_internal=False)
    assert texts(tmp_path / "out" / "keep.docx")[0].endswith("Day-8 kill switch")


# -- business days ------------------------------------------------------------------------------------------------------------------------------------------------------
def _business_day_checks():
    assert not cb.is_business_day(date(2026, 11, 26)) and cb.is_business_day(date(2026, 11, 27))     # Thanksgiving; the day after is not a federal holiday
    assert cb.business_day_after(date(2026, 11, 18), 8) == date(2026, 12, 1)                       # Day 8 kill switch across Thanksgiving (a plain week would give Nov 30)
    assert cb.business_day_after(date(2026, 11, 18), 10) == date(2026, 12, 3)
    assert cb.business_day_after(date(2026, 12, 21), 8) == date(2027, 1, 4)                        # across Christmas and New Year's Day
    assert cb.business_day_after(date(2026, 12, 21), 10) == date(2027, 1, 6)
    assert not cb.is_business_day(date(2026, 7, 3)) and not cb.is_business_day(date(2027, 12, 31))  # Saturday holidays observed the Friday before (New Year's 2028 too)
    assert cb.business_day_after(date(2026, 12, 5), 0) == date(2026, 12, 5) and cb.business_day_after(date(2026, 12, 5), 1) == date(2026, 12, 7)


def test_business_days_skip_weekends_and_federal_holidays_with_the_senders_calendar():
    cb._calendar.cache_clear()
    _business_day_checks()
    assert cb._calendar()[1] == "national_autopilot.is_business_day"


def test_the_local_calendar_gives_the_same_days_when_the_sender_cannot_be_imported(monkeypatch):
    def broken():
        raise ImportError("sender unavailable")
    monkeypatch.setattr(cb, "_sender_module", broken)
    cb._calendar.cache_clear()
    try:
        assert cb._calendar()[1].startswith("local")
        _business_day_checks()
    finally:
        cb._calendar.cache_clear()
    with pytest.raises(ValueError):
        cb.business_day_after(date(2026, 12, 1), -1)


def test_the_local_federal_holiday_list_matches_the_senders():
    try:
        na = cb._sender_module()
    except Exception:  # noqa: BLE001
        pytest.skip("the sender module does not import here")
    for year in range(2024, 2036):
        assert cb.federal_holidays(year) == set(na.us_federal_holidays(year)), year


def test_the_closing_rule_takes_the_last_business_day_of_the_window_after_the_inspection_period():
    assert cb.closing_by_rule(date(2026, 11, 18), date(2026, 12, 3)) == (date(2026, 12, 9), None)
    assert cb.closing_by_rule(date(2026, 12, 2), date(2026, 12, 16), close_by=date(2026, 12, 20)) == (date(2026, 12, 18), None)   # the cut-off wins inside the window
    day, note = cb.closing_by_rule(date(2026, 12, 21), date(2027, 1, 6))
    assert day == date(2027, 1, 11) and "cut-off" in note                                      # no day in the window is before CLOSE_BY
    day, note = cb.closing_by_rule(date(2026, 11, 2), date(2026, 11, 30))
    assert day == date(2026, 12, 1) and "first business day after" in note                     # nothing in the window falls after the deadline


# -- the payload --------------------------------------------------------------------------------------------------------------------------------------------------------
def oh_deal(**over):
    base = {"id": "TEST-OH-1", "state": "OH", "street": "123 Example St", "city": "Exampleville", "zip": "45999", "county": "Hamilton County",
            "parcel_id": "000-0000-0000-00", "price": 140000, "record_owners": ["Test Seller", "Sample Seller"], "seller_email": "seller@example.com",
            "title_company": "Example Title LLC", "escrow_contact": "Test Agent", "title_email": "title@example-title.com", "effective_date": "2026-11-18",
            "structure": "assignment", "assignment_fee": 6000, "assignee_deposit": 2500, "year_built": 1925, "occupancy": "vacant",
            "oh_disclosure": {"delivered_on": "2026-11-16", "signed_on": "2026-11-17"}}
    base.update(over)
    return base


def in_deal(**over):
    base = {"id": "TEST-IN-1", "state": "IN", "street": "456 Sample Ave", "city": "Exampleton", "zip": "46999", "county_fips": "18097", "price": 150000,
            "record_owners": "Test Seller", "title_company": "Example Title LLC", "title_email": "title@example-title.com", "effective_date": "2026-12-21"}
    base.update(over)
    return base


def test_the_payload_carries_the_policy_and_the_contract_dates():
    p = cb.build_docx_payload(oh_deal())
    assert p["Property Address"] == p["Property Address Page 2"] == "123 Example St, Exampleville, OH 45999"
    assert p["02:Property Address"] == "123 Example St" and p["City County State and ZIP"] == "Exampleville, Hamilton County, OH 45999" and p["County"] == "Hamilton"
    assert p["Record Owners"] == p["Seller Legal Name"] == "Test Seller and Sample Seller" and p["Delivery Seller Email"] == "seller@example.com"
    assert p["Purchase Price"] == 140000 and (p["EMD 250"], p["EMD 500"], p["EMD 1000"], p["Original Deposit"]) == (True, False, False, 250)   # $250 since 2026-12-10
    assert p["Title Company"] == "Example Title LLC" and p["Title Company and Escrow Contact"] == "Example Title LLC, Test Agent"
    assert p["Title Email"] == p["Delivery Title Email"] == "title@example-title.com"
    assert (p["Purchase Agreement Effective Date"], p["Inspection Deadline"], p["Transaction Deadline"], p["Closing Date"]) == \
           ("2026-11-18", "2026-12-03", "2026-12-01", "2026-12-09")
    assert (p["Ohio"], p["Indiana"], p["Ohio Disclosure Delivery Date"], p["Ohio Disclosure Signing Date"]) == (True, False, "2026-11-16", "2026-11-17")
    assert p["Indiana Expected Purchaser Legal Name"] == "" and p["Indiana Solicitation Disclosure Given"] is False                       # the other state's lines: blank on purpose
    assert p["Lead-Based Paint Addendum"] is True and p["Lease and Possession Addendum"] is False and p["Other Addendum"] is False
    assert (p["Assignment Fee"], p["Assignee Deposit"], p["Applicable Disclosures"]) == (6000, 2500, cb.STATE_DISCLOSURES["OH"])
    assert p["_facts"] == {"deal_id": "TEST-OH-1", "state": "OH", "structure": {"purchase": True, "assignment": True, "jv": False}, "effective_date": "2026-11-18",
                           "anticipated_effective_date": "2026-11-18", "inspection_deadline": "2026-12-03", "kill_switch_date": "2026-12-01",
                           "closing_date": "2026-12-09", "closing_date_source": "rule", "emd": 250, "business_day_calendar": cb._calendar()[1]}
    assert [w for w in p["_warnings"]] == []
    assert cb.build_docx_payload(oh_deal(price=150000))["Original Deposit"] == 250 == cb.build_docx_payload(oh_deal(price=149999))["Original Deposit"]
    for key in ("Seller Condition Disclosure Addendum", "Legal Description Exhibit A", "Notice Delivery Date", "Escrow File Number"):
        assert key not in p, key                                                                                # never guessed: left for the operator


def test_without_a_real_effective_date_no_legal_deadline_is_printed():
    p = cb.build_docx_payload(oh_deal(effective_date=None), today=date(2026, 11, 18))
    for key in ("Purchase Agreement Effective Date", "Purchase Agreement Date", "Inspection Deadline", "Transaction Deadline"):
        assert key not in p, key
    assert p["Closing Date"] == "2026-12-09" and p["_facts"]["anticipated_effective_date"] == "2026-11-18" and p["_facts"]["effective_date"] is None
    assert any("no effective_date" in w for w in p["_warnings"])


def test_a_deal_closing_date_wins_and_is_checked():
    p = cb.build_docx_payload(oh_deal(closing_date="2026-11-30"))                                       # 12 days out, before the inspection deadline
    assert p["Closing Date"] == "2026-11-30" and p["_facts"]["closing_date_source"] == "deal"
    assert any("outside the 14-21-day window" in w for w in p["_warnings"]) and any("cuts the inspection period short" in w for w in p["_warnings"])
    assert [w for w in cb.build_docx_payload(oh_deal(closing_date="2026-12-08"))["_warnings"]] == []
    assert any("not a business day" in w for w in cb.build_docx_payload(oh_deal(closing_date="2026-12-05"))["_warnings"])


def test_indiana_answers_come_from_the_deal_and_are_never_guessed():
    p = cb.build_docx_payload(in_deal(in_disclosure={"given": True, "given_on": "2026-12-15", "changed": False, "expected_purchaser": ""}))
    assert (p["Indiana"], p["Ohio"], p["Ohio Disclosure Delivery Date"]) == (True, False, "")
    assert (p["Indiana Solicitation Disclosure Given"], p["Indiana Solicitation Disclosure Date"], p["Indiana No Change"], p["Indiana Change Notice Attached"]) == \
           (True, "2026-12-15", True, False)
    assert p["Indiana Change Notice Date"] == "" and p["Indiana Expected Purchaser Legal Name"] == "" and p["Indiana Reviewed Exemption"] is False
    assert p["County"] == "Marion" and p["EMD 250"] is True and p["Applicable Disclosures"] == cb.STATE_DISCLOSURES["IN"]
    bare = cb.build_docx_payload(in_deal())
    for key in ("Indiana Solicitation Disclosure Given", "Indiana No Change", "Indiana Expected Purchaser Legal Name"):
        assert key not in bare, key
    assert bare["Indiana Reviewed Exemption"] is False
    assert any("NOT given" in w for w in cb.build_docx_payload(in_deal(in_disclosure={"given": False}))["_warnings"])


def test_the_legal_description_owners_and_addenda():
    assert cb.build_docx_payload(oh_deal(legal_description="Lot 1 in Example Addition"))["Legal Description Below"] is True
    long_text = cb.build_docx_payload(oh_deal(legal_description="Lot 1 in Example Addition " * 30))
    assert long_text["Legal Description Exhibit A"] is True and long_text["Legal Description"] == "" and long_text["Legal Description Addendum"] is True
    assert any("Exhibit A" in w for w in long_text["_warnings"])
    assert cb.build_docx_payload(oh_deal(record_owners="Test Seller; Sample Seller; Third Seller"))["Record Owners"] == "Test Seller, Sample Seller and Third Seller"
    p = cb.build_docx_payload(oh_deal(year_built=1990, occupancy="tenant", addenda={"seller_condition_disclosure": True, "other": True}))
    assert (p["Lead-Based Paint Addendum"], p["Lease and Possession Addendum"], p["Seller Condition Disclosure Addendum"], p["Other Addendum"]) == (False, True, True, True)
    assert "Other Addendum Description" not in p                                                       # "Other" checked with no description: left for the operator
    with pytest.raises(ValueError):
        cb.build_docx_payload(oh_deal(legal_description_mode="attached"))


def test_policy_warnings(monkeypatch):
    w = cb.build_docx_payload(oh_deal(assignment_fee=1500, assignee_deposit=1000, emd=2500))["_warnings"]
    assert any("minimum net fee" in x for x in w) and any("outside the" in x for x in w) and any("states earnest money" in x for x in w)
    jv = cb.build_docx_payload({"id": "TEST-JV-1", "state": "OH", "street": "789 Test Rd", "city": "Exampleville", "zip": "43999", "county": "Franklin",
                                "structure": "jv", "effective_date": "2026-12-02", "jv": {"loss_cap_per_party": 2000, "split": "60/40"}})
    assert jv["Loss Cap Per Party"] == 2000 and jv["Transaction Deadline"] == "2026-12-14" and "Closing Date" not in jv
    assert any("liquid capital" in x for x in jv["_warnings"]) and any("50% / 50%" in x for x in jv["_warnings"]) and any("Originating Partner" in x for x in jv["_warnings"])
    monkeypatch.setattr(cb, "_pilot_emd", lambda price: 750)
    assert any("pilot_emd" in x for x in cb.build_docx_payload(oh_deal())["_warnings"])


def test_the_buyer_email_comes_from_the_operators_settings(monkeypatch):
    from core.config import settings
    monkeypatch.setitem(settings()["operator"], "email", "operator@example.com")
    assert cb.build_docx_payload(oh_deal())["Buyer Email"] == "operator@example.com"
    assert cb.build_docx_payload(oh_deal(buyer_email="buyer@example.com"))["Buyer Email"] == "buyer@example.com"


def test_the_shared_earnest_money_policy_agrees_when_it_exists():
    """engine.offer_math.pilot_emd may land after this file; whenever it exists it must give the same split as earnest_money()."""
    import importlib
    om = importlib.import_module("engine.offer_math")
    fn = getattr(om, "pilot_emd", None)
    if fn is None:
        pytest.skip("pilot_emd is not in engine.offer_math yet")
    assert [int(fn(p)) for p in (149_999, 150_000)] == [int(cb.earnest_money(p)) for p in (149_999, 150_000)]


@pytest.mark.parametrize("deal", [
    {**oh_deal(), "state": "MI"}, {**oh_deal(), "state": ""}, {**oh_deal(), "price": None}, {**oh_deal(), "price": 0},
    {**oh_deal(), "effective_date": "2026-13-02"}, {**oh_deal(), "structure": "assignment", "jv": True}, {**oh_deal(), "structure": "lease"},
    {**oh_deal(), "notice_sent_at": "tomorrow"}])
def test_bad_deals_are_refused(deal):
    with pytest.raises(ValueError):
        cb.build_docx_payload(deal)


def test_the_notice_time_is_read_in_eastern_time():
    p = cb.build_docx_payload(oh_deal(notice_sent_at="2026-12-01T21:05:00+00:00"))
    assert (p["Notice Delivery Date"], p["Notice Delivery Time"], p["AM"], p["PM"]) == ("2026-12-01", "4:05", False, True)
    assert cb.build_docx_payload(oh_deal(notice_sent_at="2026-12-01T09:30"))["AM"] is True


# -- the packet ---------------------------------------------------------------------------------------------------------------------------------------------------------
def make_templates(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    spec = {"01-ohio-wholesaler-disclosure": [("Property ", "{{Property Address;role=Buyer}}"), ("County ", "{{County;role=Buyer}}"),
                                              ("Owner ", "{{Record Owner 1 Signature;type=signature;role=Seller}}")],
            "02-as-is-cash-purchase-agreement": [("Property ", "{{Property Address;role=Buyer}}"), ("Price ", "{{Purchase Price;type=number;format=usd;role=Buyer}}"),
                                                 ("Closing ", "{{Closing Date;type=date;role=Buyer}}"), ("EMD ", "{{EMD 500;type=checkbox;role=Buyer;required=false}}"),
                                                 ("EMD ", "{{EMD 1000;type=checkbox;role=Buyer;required=false}}"), ("Email ", "{{Buyer Email;type=text;role=Buyer}}"),
                                                 ("Seller ", "{{Seller 1 Signature;type=signature;role=Seller}}")],
            "03-assignment-of-purchase-contract": [("Fee ", "{{Assignment Fee;type=number;format=usd;role=Assignor}}"), ("Title ", "{{Title Company;role=Assignor}}"),
                                                   ("Assignee ", "{{Assignee Legal Name;role=Assignee}}")],
            "04-cancellation-release-emd-refund": [("", "Inspection contingency · Day-8 kill switch"), ("Deadline ", "{{Inspection Deadline;type=date;role=Buyer}}"),
                                                   ("Sent ", "{{Notice Delivery Date;type=date;role=Buyer}}")],
            "05-co-wholesale-joint-venture": [("Loss cap ", "{{Loss Cap Per Party;type=number;format=usd;role=Venture Partner}}"),
                                              ("Deadline ", "{{Transaction Deadline;type=date;role=Venture Partner}}")]}
    for stem, rows in spec.items():
        doc = docx.Document()
        for label, text in rows:
            p = doc.add_paragraph()
            if label:
                p.add_run(label)
            _tag_run(p, text)
        doc.save(str(folder / f"{stem}-docuseal-{HEX}.docx"))
    return folder


def files_under(folder: Path) -> set[Path]:
    return {p for p in folder.rglob("*") if p.is_file()}


def test_an_ohio_assignment_packet_has_01_to_04_private_and_a_manifest(tmp_path):
    tdir = make_templates(tmp_path / "tpl")
    hashes = {p.name: sha(p) for p in tdir.iterdir()}
    before = files_under(tmp_path)
    res = cb.build_docx_packet(oh_deal(), templates_dir=tdir, out_root=tmp_path / "packets")
    folder = Path(res["folder"])
    assert folder == tmp_path / "packets" / "TEST-OH-1"
    assert res["files"] == ["01-ohio-wholesaler-disclosure.docx", "02-as-is-cash-purchase-agreement.docx", "03-assignment-of-purchase-contract.docx",
                            "04-cancellation-release-emd-refund.docx"]
    assert res["skipped"] == {"05": "not a joint venture"}
    assert {p.name for p in folder.iterdir()} == set(res["files"]) | {"manifest.json"}
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700 and all(stat.S_IMODE(os.stat(p).st_mode) == 0o600 for p in folder.iterdir())
    assert files_under(tmp_path) - before == set(folder.iterdir())                                                   # nothing lands outside the deal folder
    assert {p.name: sha(p) for p in tdir.iterdir()} == hashes                                                          # the templates are only read
    assert texts(folder / "02-as-is-cash-purchase-agreement.docx")[:3] == ["Property 123 Example St", "Price $140,000", "Closing 12/09/2026"]
    assert texts(folder / "01-ohio-wholesaler-disclosure.docx")[:2] == ["Property 123 Example St, Exampleville, OH 45999", "County Hamilton"]
    assert texts(folder / "04-cancellation-release-emd-refund.docx")[:2] == ["Inspection contingency", "Deadline 12/03/2026"]
    assert texts(folder / "03-assignment-of-purchase-contract.docx")[0] == "Fee $6,000"
    for name in res["files"]:
        assert "{{" not in raw_xml(folder / name) and "}}" not in raw_xml(folder / name)
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["facts"]["kill_switch_date"] == "2026-12-01" and manifest["skipped"] == res["skipped"]
    two = manifest["files"]["02-as-is-cash-purchase-agreement.docx"]
    assert two["filled"] == ["Property Address", "Purchase Price", "Closing Date"] and two["checkboxes"] == {"EMD 500": False, "EMD 1000": False}
    assert two["missing"] == ["Buyer Email"] and two["blank"] == ["Seller 1 Signature (Seller)"] and two["template"].endswith(f"-docuseal-{HEX}.docx")
    assert manifest["files"]["04-cancellation-release-emd-refund.docx"]["missing_required"] == ["Notice Delivery Date"]
    text = (folder / "manifest.json").read_text()
    for private in ("Test Seller", "seller@example.com", "title@example-title.com", "123 Example St", "140000"):
        assert private not in text, private                                                                              # field names and dates only


def test_the_plan_follows_the_deal(tmp_path):
    tdir = make_templates(tmp_path / "tpl")
    res = cb.build_docx_packet(in_deal(), templates_dir=tdir, out_root=tmp_path / "p")
    assert [f[:2] for f in res["files"]] == ["02", "04"] and set(res["skipped"]) == {"01", "03", "05"}
    jv = {"id": "TEST-JV-1", "state": "OH", "street": "789 Test Rd", "city": "Exampleville", "zip": "43999", "structure": "jv", "effective_date": "2026-12-02",
          "jv": {"loss_cap_per_party": 750}}
    res = cb.build_docx_packet(jv, templates_dir=tdir, out_root=tmp_path / "p")
    assert res["files"] == ["05-co-wholesale-joint-venture.docx"] and "01" in res["skipped"]
    assert texts(Path(res["folder"]) / res["files"][0]) == ["Loss cap $750", "Deadline 12/14/2026"]
    res = cb.build_docx_packet(oh_deal(id="TEST-OH-2"), templates_dir=tdir, out_root=tmp_path / "p", which="2,04")
    assert [f[:2] for f in res["files"]] == ["02", "04"] and res["skipped"]["01"] == "not requested"
    with pytest.raises(ValueError, match="nothing to fill"):
        cb.build_docx_packet(in_deal(id="TEST-IN-2"), templates_dir=tdir, out_root=tmp_path / "p", which=["03"])
    with pytest.raises(ValueError):
        cb.normalize_which("06")


def test_the_packet_is_all_or_nothing(tmp_path):
    tdir = make_templates(tmp_path / "tpl")
    with pytest.raises(ValueError, match="may not contain"):
        cb.build_docx_packet(oh_deal(title_company="Example; Title"), templates_dir=tdir, out_root=tmp_path / "p")   # 03 refuses after 01 and 02 filled fine
    assert not (tmp_path / "p").exists()


def test_the_deal_id_cannot_escape_and_the_default_folder_is_the_env_override(tmp_path):
    tdir = make_templates(tmp_path / "tpl")
    res = cb.build_docx_packet(oh_deal(id="../../etc/passwd x"), templates_dir=tdir)
    folder = Path(res["folder"])
    assert folder.parent == tmp_path / "default_packets" and ".." not in folder.name and folder.is_dir()


def test_a_file_edited_since_the_last_build_is_kept_not_overwritten(tmp_path):
    tdir = make_templates(tmp_path / "tpl")
    cb.build_docx_packet(oh_deal(), templates_dir=tdir, out_root=tmp_path / "p")
    folder = tmp_path / "p" / "TEST-OH-1"
    two = folder / "02-as-is-cash-purchase-agreement.docx"
    two.write_bytes(b"edited by the operator")
    res = cb.build_docx_packet(oh_deal(price=145000), templates_dir=tdir, out_root=tmp_path / "p")
    kept = [p for p in folder.iterdir() if ".before-" in p.name]                                      # only the edited file is kept; the untouched ones are rebuilt
    assert len(kept) == 1 and kept[0].name.startswith("02-as-is-cash-purchase-agreement.before-") and kept[0].read_bytes() == b"edited by the operator"
    assert stat.S_IMODE(os.stat(kept[0]).st_mode) == 0o600 and sum("had changed since it was built" in w for w in res["warnings"]) == 1
    assert texts(two)[1] == "Price $145,000"
    res = cb.build_docx_packet(oh_deal(id="TEST-OH-1", structure="purchase", assignment_fee=None), templates_dir=tdir, out_root=tmp_path / "p")
    assert any("03-assignment-of-purchase-contract.docx is from an earlier build" in w for w in res["warnings"])


def test_the_packet_refuses_the_templates_folder_and_a_missing_or_doubled_template(tmp_path):
    tdir = make_templates(tmp_path / "tpl")
    with pytest.raises(ValueError, match="templates folder"):
        cb.build_docx_packet(oh_deal(), templates_dir=tdir, out_root=tdir / "out")
    (tdir / f"02-as-is-cash-purchase-agreement-docuseal-{HEX}.docx").rename(tdir / "02-copy.docx")
    (tdir / "02-other.docx").write_bytes((tdir / "02-copy.docx").read_bytes())
    with pytest.raises(ValueError, match="more than one 02"):
        cb.build_docx_packet(oh_deal(), templates_dir=tdir, out_root=tmp_path / "p")
    with pytest.raises(ValueError, match="template 05 not found"):
        cb.build_docx_packet({**oh_deal(), "structure": "jv", "jv": True}, templates_dir=tmp_path / "empty", out_root=tmp_path / "p")
    assert not (tmp_path / "p").exists()


def test_a_template_that_does_not_name_the_settings_principal_is_flagged(tmp_path, monkeypatch):
    tdir = make_templates(tmp_path / "tpl")
    monkeypatch.setattr(cb, "buyer_label", lambda: "Test Principal")
    res = cb.build_docx_packet(in_deal(), templates_dir=tdir, out_root=tmp_path / "p")
    assert sum("principal" in w for w in res["warnings"]) == 2
    monkeypatch.setattr(cb, "buyer_label", lambda: "Operator")                                     # the settings placeholder: nothing to check
    assert not any("principal" in w for w in cb.build_docx_packet(in_deal(id="T2"), templates_dir=tdir, out_root=tmp_path / "p")["warnings"])


def test_the_cli(tmp_path, capsys):
    tdir = make_templates(tmp_path / "tpl")
    deal_file = tmp_path / "deal.json"
    deal_file.write_text(json.dumps(oh_deal()))
    assert cb.main(["--docx", "--deal-json", str(deal_file), "--templates", str(tdir), "--out", str(tmp_path / "out"), "--which", "01,02"]) == 0
    out = capsys.readouterr().out
    assert "DOCX PACKET (drafts only, nothing signed or sent)" in out and "02-as-is-cash-purchase-agreement.docx: 3 filled, 2 boxes, 1 blank, 1 missing" in out
    assert "still to fill (required): Buyer Email" in out
    for private in ("Test Seller", "seller@example.com", "140,000"):
        assert private not in out, private
    assert sorted(p.name for p in (tmp_path / "out" / "TEST-OH-1").iterdir())[:2] == ["01-ohio-wholesaler-disclosure.docx", "02-as-is-cash-purchase-agreement.docx"]
    deal_file.write_text(json.dumps({**oh_deal(), "state": "MI"}))
    assert cb.main(["--docx", "--deal-json", str(deal_file), "--templates", str(tdir), "--out", str(tmp_path / "out")]) == 2
    assert "NOT BUILT" in capsys.readouterr().out
    for argv in (["--docx"], ["--docx", "--deal-json", str(deal_file), "--which", "9"], []):
        with pytest.raises(SystemExit) as exc:
            cb.main(argv)
        assert exc.value.code == 2


# -- the operator's real templates ---------------------------------------------------------------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_TEMPLATES.is_dir() or not list(REAL_TEMPLATES.glob("0[1-5]-*.docx")), reason="templates/docuseal is not on this machine")
def test_the_real_templates_fill_completely_into_tmp(tmp_path):
    hashes = {p.name: sha(p) for p in REAL_TEMPLATES.glob("*.docx")}
    purchase = cb.build_docx_packet(oh_deal(), out_root=tmp_path / "packets", templates_dir=REAL_TEMPLATES)
    jv = cb.build_docx_packet({"id": "TEST-JV-1", "state": "OH", "street": "123 Example St", "city": "Exampleville", "zip": "45999", "county": "Hamilton",
                               "structure": "jv", "effective_date": "2026-11-18", "closing_date": "2026-12-09", "title_company": "Example Title LLC",
                               "jv": {"loss_cap_per_party": 750, "our_contribution": "Buyer outreach"}}, out_root=tmp_path / "packets", templates_dir=REAL_TEMPLATES)
    built = {name[:2]: Path(purchase["folder"]) / name for name in purchase["files"]} | {name[:2]: Path(jv["folder"]) / name for name in jv["files"]}
    assert sorted(built) == ["01", "02", "03", "04", "05"]
    for prefix, path in built.items():
        rep = (purchase if prefix != "05" else jv)["results"][path.name]
        tags = cb.docx_tags(cb.find_template(REAL_TEMPLATES, prefix))
        assert rep["tags"] == len(tags) > 0
        assert rep["tags"] == len(rep["filled"]) + len(rep["checkboxes"]) + len(rep["missing"]) + len(rep["blank"])
        signing = {f"{t['name']} ({t['role']})" for t in tags if t["type"] in cb.SIGN_TIME_TYPES}
        assert signing and signing <= set(rep["blank"])                                                    # every signature and signing date is blank
        assert "{{" not in raw_xml(path) and "}}" not in raw_xml(path) and cb.docx_tags(path) == []
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    joined = "\n".join(texts(built["02"]))
    assert "$140,000" in joined and "12/09/2026" in joined and "Test Seller and Sample Seller" in joined and "Example Title LLC, Test Agent" in joined
    assert "kill switch" not in "\n".join(texts(built["04"])).lower() and "12/03/2026" in "\n".join(texts(built["04"]))
    assert "$750" in "\n".join(texts(built["05"]))
    assert {p.name: sha(p) for p in REAL_TEMPLATES.glob("*.docx")} == hashes
    assert files_under(tmp_path) == files_under(tmp_path / "packets")


def test_the_real_templates_carry_a_250_checkbox():
    """operator 2026-12-10: $250 refundable earnest money on every deal; 02 and 04 print a $250 box beside $500 / $1,000."""
    import glob
    import zipfile
    for pattern in ("02-*.docx", "04-*.docx"):
        (path,) = glob.glob(str(cb.ROOT / "templates" / "docuseal" / pattern))
        xml = zipfile.ZipFile(path).read("word/document.xml").decode()
        assert "{{EMD 250;type=checkbox;role=Buyer;required=false}}" in xml and " $250 " in xml and "{{EMD 500;" in xml
