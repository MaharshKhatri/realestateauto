"""The verbatim statutory wholesaler disclosures (config/statutory_disclosures.yaml): Ohio R.C. 5301.95 as a separate
one-page 12-point boldface document, Texas Occ. Code 1101.0045 / Prop. Code 5.0205 as a second document, the Ohio gate,
the e-mail guard, and the NJ / NY / PA / FL / IN LOIs staying byte-identical.

Streets, names and prices are invented. The statute wording is public law (the YAML is committed)."""
from __future__ import annotations

import hashlib
import re
from datetime import date

import pytest
import yaml

from core.config import CONFIG_DIR
from db.models import GeneratedDocument
from engine import contracts
from engine import human_copy as hc
from engine import state_rules as sr
from tests.factories import add_contact, make_lead
from tests.test_command_center import setup_paths  # noqa: F401 - pytest fixture
from tests.test_reply_negotiator import operator  # noqa: F401 - pytest fixture

TODAY = date(2026, 11, 19)
# The Ohio form text as pinned here AND in the YAML: an edit has to change both (the YAML's own hash check catches one).
OH_FORM_SHA256 = "b75ab6858a02cf8b0a42e55b04aa14769f687b568949a384cbbae041d4403be6"
OH_START = "Ohio law requires a wholesaler acting as a grantee, before entering into a contract or agreement"
OH_END = "_______________ (Wholesaler signature) _____ (date)"

OHIO = dict(county="Franklin", municipality="COLUMBUS", city="Columbus", zip_code="43215", mun_code=None, state_code="OH",
            property_class=None, assessed_total=None)
TEXAS = dict(county="Harris", municipality="HOUSTON", city="Houston", zip_code="77002", mun_code=None, state_code="TX",
             property_class=None, assessed_total=None)
FLORIDA = dict(county="Hillsborough", municipality="TAMPA", city="Tampa", zip_code="33602", mun_code=None, state_code="FL",
               property_class=None, assessed_total=None)
INDIANA = dict(county="Marion", municipality="INDIANAPOLIS", city="Indianapolis", zip_code="46204", mun_code=None,
               state_code="IN", property_class=None, assessed_total=None)
NEWYORK = dict(county="Westchester", municipality="YONKERS", city="Yonkers", zip_code="10701", mun_code=None,
               state_code="NY", property_class=None, assessed_total=None)
PENN = dict(county="Philadelphia", municipality="PHILADELPHIA", city="Philadelphia", zip_code="19134", mun_code=None,
            state_code="PA", property_class=None, assessed_total=None)
GEORGIA = dict(county="Fulton", municipality="ATLANTA", city="Atlanta", zip_code="30301", mun_code=None, state_code="GA",
               property_class=None, assessed_total=None)


def _lead(db, **where):
    lead = make_lead(db, sheriff_days=None, stale_listing=True, list_price=250000, **where)
    add_contact(db, lead, contact_type="LISTING_AGENT", name="Pat Agent", phone="8135550100", email="pat@broker.test",
                company="Bay Realty")
    return lead


def _text(doc) -> str:
    out = []
    for _kind, val in doc.blocks:
        out += [" ".join(map(str, x)) if isinstance(x, list) else str(x) for x in (val if isinstance(val, list) else [val])]
    return "\n".join(out)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _pdf_text_and_fonts(path):
    pypdf = pytest.importorskip("pypdf")
    reader = pypdf.PdfReader(str(path))
    chars: list[tuple[str, float, str]] = []

    def visit(text, cm, tm, font_dict, font_size):
        if text.strip():
            chars.append((text, round(float(font_size) * abs(float(tm[3])) if tm else float(font_size), 2),
                          str((font_dict or {}).get("/BaseFont", ""))))
    page_text = [p.extract_text(visitor_text=visit) for p in reader.pages]
    return len(reader.pages), "\n".join(page_text), chars


@pytest.fixture
def real_yaml():
    sr.reload()
    yield
    sr.reload()


@pytest.fixture
def broken_yaml(monkeypatch, tmp_path, real_yaml):
    """Point the loader at an edited copy of the statutory file; returns a setter taking a mutation function."""
    def make(mutate):
        data = yaml.safe_load((CONFIG_DIR / "statutory_disclosures.yaml").read_text(encoding="utf-8"))
        mutate(data)
        f = tmp_path / "statutory_disclosures.yaml"
        f.write_text(yaml.safe_dump(data, width=10_000), encoding="utf-8")
        monkeypatch.setattr(sr, "STATUTORY_FILE", f)
        sr.reload()
    return make


# -- the YAML and its accessor -----------------------------------------------------------------------------------------
def test_ohio_text_is_the_verbatim_form_with_the_statutes_own_signature_lines(real_yaml):
    text = sr.disclosure_text("OH")
    assert text.startswith(OH_START) and text.endswith(OH_END)
    assert hashlib.sha256(text.encode()).hexdigest() == OH_FORM_SHA256
    d = sr.statutory_disclosure("OH")
    assert d.min_font_points == 12 and d.boldface and d.separate_document
    assert d.signature_lines == ("_______________ (Property owner signature) ______ (date)", OH_END)
    assert "third-party buyer" in text and "third- party" not in text                     # the wrapped hyphen was rejoined
    assert "signed and dated by the record owner of the property" in text
    assert d.verified_by.startswith("transcribed from the research file") and "Ohio attorney must confirm" in d.verified_by
    assert d.source_url.startswith("https://search-prod.lis.state.oh.us/") and d.retrieved == "2026-11-19"
    # the statute's own words for each requirement are inside the whole section
    assert any("not less than twelve points" in t for _, t in d.requirements)
    assert any(t.startswith("(C)(1) If a wholesaler") for _, t in d.requirements)


def test_texas_text_is_the_two_statute_sections_as_enacted(real_yaml):
    d = sr.statutory_disclosure("TX")
    assert [c for c, _ in d.sections] == ["Texas Occupations Code section 1101.0045", "Texas Property Code section 5.0205"]
    assert d.sections[0][1].startswith("Sec. 1101.0045. EQUITABLE INTERESTS IN REAL PROPERTY. (a) A person may acquire")
    assert "discloses in writing the nature of the equitable interest to any seller or potential buyer" in d.sections[0][1]
    assert d.sections[1][1].startswith("Sec. 5.0205. EQUITABLE INTEREST DISCLOSURE. Before entering into a contract")
    assert "(2) the owner of the real property that the person intends to sell an option or assign an interest in a " \
           "contract." in d.sections[1][1]
    assert sr.disclosure_text("TX") == d.sections[0][1] + "\n\n" + d.sections[1][1]
    assert "Texas attorney must confirm" in d.verified_by and d.source_url.startswith("https://capitol.texas.gov/")
    assert not d.boldface and d.min_font_points == 0                                     # no form or type size is invented
    assert sr.disclosure_text("NJ") == "" and sr.disclosure_text("GA") == "" and sr.statutory_disclosure("FL") is None


def test_the_yaml_matches_the_research_file_when_it_is_present(real_yaml):
    research = CONFIG_DIR.parent / "data" / "overnight_drops" / "statutory_disclosures_verified.md"
    if not research.exists():
        pytest.skip("the git-ignored research file is not on this machine")
    src = re.sub(r"\s+", "", research.read_text(encoding="utf-8"))
    assert re.sub(r"\s+", "", sr.disclosure_text("OH")) in src
    for _, t in sr.statutory_disclosure("TX").sections:
        assert re.sub(r"\s+", "", t) in src


@pytest.mark.parametrize("name, mutate", [
    ("edited_form_text", lambda d: d["states"]["OH"].update(
        form_text=d["states"]["OH"]["form_text"].replace("twelve points", "eleven points", 1))),
    ("edited_statute_text", lambda d: d["states"]["OH"].update(
        statute_text=d["states"]["OH"]["statute_text"].replace("shall not enter", "may enter", 1))),
    ("no_attorney_line", lambda d: d["states"]["OH"].update(verified_by="transcribed from the research file")),
    ("small_type", lambda d: d["states"]["OH"].update(min_font_points=11)),
    ("not_boldface", lambda d: d["states"]["OH"].update(boldface=False)),
    ("bad_source", lambda d: d["states"]["OH"].update(source_url="http://example.test/x")),
    ("bad_date", lambda d: d["states"]["OH"].update(retrieved="19/11/2026")),
    ("signature_lines", lambda d: d["states"]["OH"].update(signature_lines=["x", "y"])),
])
def test_ohio_load_validation_fails_closed(broken_yaml, name, mutate):
    broken_yaml(mutate)
    assert sr.disclosure_text("OH") == "" and "OH" in sr.statutory_errors(), name
    ok, why = sr.check_disclosure("OH")
    assert not ok and "statutory_disclosures.yaml" in why
    assert sr.disclosure_text("TX") != ""                                                # one state's failure is its own


def test_a_consistent_edit_of_the_wording_is_still_caught_by_the_hash(broken_yaml):
    """Change the same harmless words in the form AND the whole section (every cross-check agrees): only the sha256 objects."""
    def edit(d):
        oh = d["states"]["OH"]
        oh["form_text"] = oh["form_text"].replace("The agreed purchase price", "The agreed sale price", 1)
        oh["statute_text"] = oh["statute_text"].replace("The agreed purchase price", "The agreed sale price", 1)
    broken_yaml(edit)
    assert "does not match the text" in sr.statutory_errors()["OH"] and sr.disclosure_text("OH") == ""

    def edit_tx(d):
        sec = d["states"]["TX"]["sections"][1]
        sec["text"] = sec["text"].replace("EQUITABLE INTEREST DISCLOSURE.", "EQUITABLE DISCLOSURE.", 1)
    broken_yaml(edit_tx)
    assert "does not match the text" in sr.statutory_errors()["TX"] and sr.disclosure_text("TX") == ""


def test_texas_load_validation_fails_closed(broken_yaml):
    broken_yaml(lambda d: d["states"]["TX"]["sections"][1].update(
        text=d["states"]["TX"]["sections"][1]["text"].replace("a person must disclose", "a person may disclose", 1)))
    assert sr.disclosure_text("TX") == "" and "TX" in sr.statutory_errors()
    assert not sr.check_disclosure("TX")[0] and sr.disclosure_text("OH") != ""


def test_an_unreadable_statutory_file_blocks_ohio_and_texas_but_not_the_others(monkeypatch, tmp_path, real_yaml):
    monkeypatch.setattr(sr, "STATUTORY_FILE", tmp_path / "nowhere.yaml")
    sr.reload()
    assert sr.disclosure_text("OH") == "" and sr.disclosure_text("TX") == ""
    for st in ("OH", "TX"):
        assert not sr.check_disclosure(st)[0]
    for st in ("NJ", "NY", "PA", "FL", "IN"):
        assert sr.check_disclosure(st) == (True, ""), st


# -- Ohio: the separate document, the gate, the LOI -----------------------------------------------------------------
def test_ohio_loi_generation_writes_the_separate_one_page_12pt_bold_disclosure(db, operator, tmp_path):
    lead = _lead(db, **OHIO)
    made = contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    assert [c.doc_type for c in made.companions] == ["oh_disclosure"]
    folder = tmp_path / str(lead.property_id)
    for ext in ("md", "html", "pdf"):
        assert (folder / f"loi.{ext}").exists() and (folder / f"oh_disclosure.{ext}").exists()
    pages, text, chars = _pdf_text_and_fonts(folder / "oh_disclosure.pdf")
    assert pages == 1
    assert chars and all(size >= 12 for _, size, _ in chars), sorted({s for _, s, _ in chars})
    assert all("Bold" in font for _, _, font in chars), {f for _, _, f in chars}
    form = sr.disclosure_text("OH")
    body = _norm(text.replace("DRAFT - ATTORNEY REVIEW", ""))
    assert _norm(form) in body                                                           # verbatim, nothing dropped or reworded
    assert "(Property owner signature)" in body and body.endswith("(date)")
    # only what the statute needs: the identification blocks are the whole difference
    extra = body.replace(_norm(form), "")
    for needed in ("Ohio Wholesaler Disclosure Statement", "Property:", "Record owner:", "Wholesaler:", "Date presented: "):
        assert needed in extra
    assert len(extra.split()) < 45, extra
    assert contracts.principal_name() in extra and "November 19, 2026" in extra
    assert contracts.property_legal(lead)["address"] in extra
    doc = contracts.build_oh_disclosure(lead, TODAY)                                     # the signature lines stay two lines
    disc = sr.statutory_disclosure("OH")
    assert doc.blocks[-1] == ("bold12", list(disc.signature_lines)) and doc.footer is False
    assert doc.blocks[-2] == ("bold12", [form[: len(form) - len(" ".join(disc.signature_lines))].rstrip()])
    html_text = (folder / "oh_disclosure.html").read_text()
    assert html_text.count("font-size:12pt;font-weight:bold") >= 3
    md = (folder / "oh_disclosure.md").read_text()
    assert "**" + form.split(" below:")[0] in md and "(Property owner signature)" in md


def test_ohio_offer_is_gated_on_the_disclosure_and_the_loi_references_it(db, operator, tmp_path):
    lead = _lead(db, **OHIO)
    gate = contracts.contract_gate(lead, "loi", 180000)
    assert not gate.allowed and any("R.C. 5301.95" in r and "has not been generated" in r for r in gate.reasons)
    # the disclosure's own gate is the LOI's gate: it opens (a price, an underwritten lead) without the on-file check
    assert contracts.contract_gate(lead, "oh_disclosure", 180000).allowed
    assert not contracts.contract_gate(lead, "oh_disclosure", None).allowed            # the LOI's "no price" gate
    assert not contracts.ohio_disclosure_on_file(lead)
    made = contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    assert contracts.ohio_disclosure_on_file(lead)
    assert contracts.contract_gate(lead, "loi", 180000).allowed
    loi = (tmp_path / str(lead.property_id) / "loi.md").read_text()
    assert "separate written Ohio wholesaler disclosure required by R.C. 5301.95 accompanies this letter" in loi
    assert "until Buyer and the record owner have both signed and dated it" in loi
    pages, _, _ = _pdf_text_and_fonts(tmp_path / str(lead.property_id) / "loi.pdf")
    assert pages == 1
    assert made.price == 180000


def test_a_second_ohio_loi_never_overwrites_the_presented_disclosure(db, operator, tmp_path):
    lead = _lead(db, **OHIO)
    contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    path = tmp_path / str(lead.property_id) / "oh_disclosure.md"
    path.write_text("SIGNED COPY MARKER")
    again = contracts.generate(db, lead, "loi", price=185000, out_root=tmp_path, today=date(2026, 11, 25))
    assert again.companions == [] and path.read_text() == "SIGNED COPY MARKER"
    rows = db.query(GeneratedDocument).filter_by(lead_id=lead.id, doc_type="oh_disclosure").count()
    assert rows == 1


def test_a_blocked_ohio_offer_writes_no_disclosure_either(db, operator, tmp_path):
    lead = _lead(db, **OHIO)
    lead.property.current_valuation.verdict = "FRFPA_BLOCKED"
    db.flush()
    with pytest.raises(contracts.ContractBlocked):
        contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    assert not (tmp_path / str(lead.property_id)).exists() or not list((tmp_path / str(lead.property_id)).glob("oh_*"))
    assert not contracts.ohio_disclosure_on_file(lead)


def test_ohio_offers_are_refused_when_the_statutory_text_fails_validation(db, operator, tmp_path, broken_yaml):
    lead = _lead(db, **OHIO)
    broken_yaml(lambda d: d["states"]["OH"].update(
        form_text=d["states"]["OH"]["form_text"].replace("boldface", "plain", 1)))
    gate = contracts.contract_gate(lead, "loi", 180000)
    assert not gate.allowed and "statutory_disclosures.yaml" in gate.reasons[0]
    with pytest.raises(ValueError, match="statutory_disclosures.yaml"):
        contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    with pytest.raises(ValueError):
        contracts.build_oh_disclosure(lead, TODAY)


def test_the_disclosure_documents_belong_to_their_own_state(db, operator, tmp_path):
    nj = _lead(db)
    for doc_type in ("oh_disclosure", "tx_disclosure"):
        gate = contracts.contract_gate(nj, doc_type, 300000)
        assert not gate.allowed and "house only" in gate.reasons[0]
        with pytest.raises(contracts.ContractBlocked):
            contracts.generate(db, nj, doc_type, price=300000, out_root=tmp_path)
    assert "oh_disclosure" not in contracts.DOC_TYPES                                    # the NJ package is unchanged
    done, blocked = contracts.generate_package(db, nj, out_root=tmp_path)
    assert not any(g.doc_type.endswith("_disclosure") for g in done) and not any(k.endswith("_disclosure") for k in blocked)


def test_ohio_package_lists_the_disclosure_beside_the_loi(db, operator, tmp_path):
    lead = _lead(db, **OHIO)
    done, _blocked = contracts.generate_package(db, lead, out_root=tmp_path)
    kinds = [g.doc_type for g in done]
    assert "loi" in kinds and "oh_disclosure" in kinds


def test_georgia_stays_refused_for_every_document(db, operator):
    lead = _lead(db, **GEORGIA)
    assert sr.profile("GA").loi_disclosure_verify
    for doc_type in contracts.DOC_TYPES + contracts.STATE_DOC_TYPES:
        gate = contracts.contract_gate(lead, doc_type, 180000)
        assert not gate.allowed and "Georgia attorney" in gate.reasons[0], doc_type
    with pytest.raises(ValueError, match="Georgia attorney"):
        contracts.generate(db, lead, "loi", price=180000)


def test_nothing_here_makes_ohio_or_texas_auto_send():
    for st in ("OH", "TX"):
        assert sr.profile(st).outreach_cleared is False


# -- Texas ---------------------------------------------------------------------------------------------------------------
def test_texas_loi_references_a_second_document_with_the_verbatim_statutes(db, operator, tmp_path):
    lead = _lead(db, **TEXAS)
    made = contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    assert [c.doc_type for c in made.companions] == ["tx_disclosure"]
    folder = tmp_path / str(lead.property_id)
    loi = (folder / "loi.md").read_text()
    assert "Texas equitable-interest disclosure (Occupations Code 1101.0045; Property Code 5.0205) accompanies this " \
           "letter as a separate document." in loi
    assert sr.TX_PRECONTRACT_LINE in loi and sr.TX_EQUITABLE_LINE not in loi              # no contract yet: the LOI never says an interest is already held (P0 2026-12-01)
    pages, _, _ = _pdf_text_and_fonts(folder / "loi.pdf")
    assert pages == 1
    pages, text, _ = _pdf_text_and_fonts(folder / "tx_disclosure.pdf")
    assert pages == 1
    body = _norm(text)
    for _, section in sr.statutory_disclosure("TX").sections:
        assert _norm(section) in body
    assert _norm(sr.TX_PRECONTRACT_LINE) in body and _norm(sr.TX_EQUITABLE_LINE) not in body
    assert "Texas Occupations Code section 1101.0045" in body and "Texas Property Code section 5.0205" in body
    assert "Date: __________" not in body and "acknowledging" not in body                # no signature line is invented


def test_a_florida_loi_writes_no_companion_and_a_texas_one_follows_the_same_gates(db, operator, tmp_path):
    fl = _lead(db, **FLORIDA)
    assert contracts.generate(db, fl, "loi", price=180000, out_root=tmp_path, today=TODAY).companions == []
    tx = _lead(db, **TEXAS)
    tx.property.current_valuation.verdict = "FRFPA_BLOCKED"
    db.flush()
    with pytest.raises(contracts.ContractBlocked):
        contracts.generate(db, tx, "loi", price=180000, out_root=tmp_path, today=TODAY)
    assert not list(tmp_path.glob(f"{tx.property_id}/tx_*"))


# -- the e-mail guard never rewrites statute text ----------------------------------------------------------------------
def test_seller_guard_leaves_the_verbatim_ohio_and_texas_text_untouched(real_yaml):
    ohio = sr.disclosure_text("OH")
    wrapped = re.sub(r"(\S) (\S)", r"\1\n\2", ohio, count=40)                            # a different line wrap, same words
    texas = sr.disclosure_text("TX")
    body = f"Hi Pat,\n\nThe wholesaler may assign the contract.\n\n{wrapped}\n\n{texas}\n\nThanks, Sam"
    out = hc.seller_guard(body)
    assert wrapped in out and texas in out
    assert "may assign the wholesaler's interest in the purchase contract" in _norm(out)
    assert "assigning or offering to assign an interest" in _norm(out)
    assert out.startswith("Hi Pat,\n\nThe wholesaler may designate")                     # ordinary prose is still rewritten
    assert "may assign the contract." not in out


def test_seller_guard_protects_an_excerpt_that_starts_at_a_statute_opening(real_yaml):
    first = "Ohio law requires a wholesaler acting as a grantee, before entering into a contract. It may assign the interest."
    out = hc.seller_guard(f"Intro that may assign.\n\n{first}\n\nAfter: it will assign it.")
    assert first in out
    assert out.startswith("Intro that may designate") and "After: it will designate it." in out
    tx = "Sec. 5.0205. EQUITABLE INTEREST DISCLOSURE. A person must disclose that the person will assign."
    assert tx in hc.seller_guard(tx)


def test_without_the_statutory_file_the_lead_in_still_protects_the_text(monkeypatch, tmp_path, real_yaml):
    monkeypatch.setattr(sr, "STATUTORY_FILE", tmp_path / "missing.yaml")
    sr.reload()
    line = "Sec. 1101.0045. EQUITABLE INTERESTS IN REAL PROPERTY. (a) A person may assign the contract."
    assert hc.seller_guard(line) == line


# -- NJ / NY / PA / FL / IN LOIs are byte-identical and one page ---------------------------------------------------------
UNCHANGED = {   # sha256 of to_markdown + "\n#HTML\n" + to_html of the LOI (street fixed) as built by the pre-change engine/contracts.py (git HEAD)
    "NJ": ({}, "cc07b49dc5ada4eaeebcff9c48cf5dd96e7705bcfbef4b604324f5f759b80c0b"),
    "NY": (NEWYORK, "347381d80aaeb1200f45541506192f83c4febf80142a87761687bda279fa44f4"),
    "PA": (PENN, "8f9ebee2a4d7d054898f257b5ebdaab3a969f1598eedf00a9d14ac6ed9384f67"),
    "FL": (FLORIDA, "ae2a351fb345ae84f6458af2cff64fcf1e4f0e163046615bc7af46f9ea497b39"),
    "IN": (INDIANA, "7c0109b898aeb07bc0492c255a41c663962f5799d9fe636e5bb01363ca7223a4"),
}


@pytest.mark.parametrize("state", sorted(UNCHANGED))
def test_other_states_lois_are_byte_identical_and_one_page(db, operator, tmp_path, state):
    where, digest = UNCHANGED[state]
    lead = _lead(db, **where)
    lead.property.street_address = "14 EXAMPLE AVE"          # the factory numbers streets by a process-wide counter
    db.flush()
    doc = contracts.build_loi(lead, 180000, TODAY)
    assert hashlib.sha256((contracts.to_markdown(doc) + "\n#HTML\n" + contracts.to_html(doc)).encode()).hexdigest() == digest
    assert "accompanies this letter" not in contracts.to_markdown(doc)
    out = tmp_path / f"{state}.pdf"
    contracts.to_pdf(doc, out)
    assert _pdf_text_and_fonts(out)[0] == 1
    made = contracts.generate(db, lead, "loi", price=180000, out_root=tmp_path, today=TODAY)
    assert made.companions == []


# -- the profile notes say the text is wired and still needs an attorney ---------------------------------------------------
def test_profile_verify_notes_say_wired_and_still_need_an_attorney():
    for st, key in (("OH", "5301.95"), ("TX", "1101.0045")):
        notes = " ".join(sr.profile(st).verify_notes)
        assert "WIRED 2026-11-19" in notes and "statutory_disclosures.yaml" in notes and "attorney must still confirm" in notes
        assert key in notes
    assert "NOT retrieved" not in " ".join(sr.profile("TX").verify_notes)
    assert not any("WIRED" in n for n in sr.profile("GA").verify_notes)
