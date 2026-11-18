"""2026-11-18 LOI and partner-agreement fixes (engine/contracts.py):

- every LOI (NJ / NY / PA) fits on one page, even with two-line To / Re and the seller's-net row;
- no literal "&nbsp;" in the PDF;
- the principal wording ("or designated purchasing entity", "Principal"), PA kept direct / no assignment, and a short
  sale names the buyer and promises disclosure to the lender;
- tiered deposits; vacant vs tenant-occupied possession;
- the one-page Stage-5 joint-venture buyout agreement (NJ / NY; Pennsylvania refused).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pypdf import PdfReader

from core.config import settings
from engine import contracts as c
from tests.factories import add_contact, make_lead

LONG_AGENT = "Alexandria Montgomery-Vanderbilt"
LONG_OFFICE = "Coldwell Banker Realty Residential Brokerage of the Greater Shore Area"


@pytest.fixture(autouse=True)
def _net_rows_on(monkeypatch):
    monkeypatch.setitem(settings(), "outreach", {**settings()["outreach"], "net_to_seller": True})


def _lead(db, state: str):
    kw = {"NJ": dict(street_address="1102-1104 FOURTH AVENUE AND SECOND STREET CORNER UNIT", city="Asbury Park",
                     municipality="ASBURY PARK CITY", county="Monmouth", zip_code="07712"),
          "NY": dict(street_address="187-189 WOODLAND AVENUE NORTH EXTENSION REAR BUILDING", city="Yonkers",
                     municipality="YONKERS", county="Westchester", zip_code="10701", state_code="NY"),
          "PA": dict(street_address="2320-2322 MADISON AVENUE WEST SIDE CORNER LOT PARCEL", city="Bethlehem",
                     municipality="BETHLEHEM", county="Northampton", zip_code="18017", state_code="PA")}[state]
    lead = make_lead(db, sheriff_days=None, stale_listing=True, **kw)
    add_contact(db, lead, contact_type="LISTING_AGENT", name=LONG_AGENT, email="agent@brokerage.example",
                company=LONG_OFFICE)
    db.commit()
    return lead


def _pdf(doc, tmp_path: Path) -> tuple[int, str]:
    path = tmp_path / f"{doc.doc_type}.pdf"
    c.to_pdf(doc, path)
    r = PdfReader(str(path))
    return len(r.pages), " ".join(" ".join(p.extract_text() or "" for p in r.pages).split())


@pytest.mark.parametrize("state", ["NJ", "NY", "PA"])
def test_every_loi_fits_one_page_with_wrapped_headers_and_no_nbsp(db, tmp_path, state):
    lead = _lead(db, state)
    doc = c.build_loi(lead, 480000)
    assert any(r[0] == "Seller's net" for k, v in doc.blocks if k == "table" for r in v)
    pages, text = _pdf(doc, tmp_path)
    assert pages == 1, f"{state} LOI ran to {pages} pages"
    assert "&nbsp;" not in text and "nbsp" not in text
    if state == "PA":
        assert "no assignment" in text and "designated purchasing entity" not in text
    else:
        assert "or designated purchasing entity" in text and "and/or assigns" not in text
        assert "Principal" in text and "assignment fee" not in text


def test_a_short_sale_names_the_buyer_and_promises_disclosure_to_the_lender(db, tmp_path):
    lead = _lead(db, "NJ")
    pages, text = _pdf(c.build_loi(lead, 300000, short_sale=True), tmp_path)
    flat = " ".join(text.split())
    assert pages == 1 and "designated purchasing entity" not in flat and "joint-venture" not in flat
    assert "disclosed to the Seller's lender" in flat


def test_deposit_tiers_and_an_override():
    assert c.deposit_for(249_999) == 2500 and c.deposit_for(250_000) == 5000
    assert c.deposit_for(600_000) == 5000 and c.deposit_for(600_001) == 10_000
    assert c.deposit_for(480_000, override=47_590) == 47_590


def test_possession_says_vacant_without_broom_clean_or_subject_to_tenancy(db):
    lead = _lead(db, "NJ")
    f = c.lead_facts(lead)
    assert c.possession_line(lead, f, keep_tenant=False).startswith("Vacant at closing (as-is; Seller may leave")
    assert "security deposit plus prorated rent" in c.possession_line(lead, f, keep_tenant=True)
    flat = str(c.build_loi(lead, 480000, keep_tenant=False).blocks)
    assert "broom-clean" not in flat and "$5,000" in flat


@pytest.mark.parametrize("state", ["NJ", "NY"])
def test_the_jv_buyout_agreement_is_one_page_with_all_five_protections(tmp_path, state):
    path = c.generate_partner_buyout_agreement_pdf(
        "1102 4th Ave, Asbury Park", "Monmouth", state, "Matthew Sample", "Sample Capital LLC", 475900, 15000, 490900,
        keep_tenant=state == "NY", out_dir=tmp_path)
    r = PdfReader(str(path))
    text = " ".join(" ".join((p.extract_text() or "") for p in r.pages).split())
    assert len(r.pages) == 1
    for words in ("Co-principal joint venture", "Irrevocable title and escrow instruction",
                  "No deposit or purchase liability", "Walkthrough and review exit", "Non-circumvention",
                  "$490,900", "$475,900", "$15,000", "liquidated damages", "Sample Capital LLC"):
        assert words in text, words
    assert "&nbsp;" not in text


def test_the_jv_buyout_agreement_refuses_pennsylvania_and_bad_math():
    with pytest.raises(ValueError, match="Pennsylvania"):
        c.build_partner_buyout_agreement("2320 Madison Ave", "Northampton", "PA", "A", None, 300000, 10000, 310000)
    with pytest.raises(ValueError, match="all-in"):
        c.build_partner_buyout_agreement("1 Main St", "Union", "NJ", "A", None, 300000, 10000, 315000)
