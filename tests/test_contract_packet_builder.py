"""scripts/contract_packet_builder.py (2026-11-29): the drafts that ride with a [READY-TO-SIGN] alert. Offline; every street, name and number is invented.
The module never signs or sends: these tests also pin that."""
from __future__ import annotations

import csv
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import contract_packet_builder as cb  # noqa: E402

COMPS = [{"address": "21 Sample Rd", "sold_price": 148000, "sold_date": "2026-09", "sqft": 1100, "distance_mi": 0.4}]
PARTNERS = [{"state": "MI", "contact_name": "Sam Buyer", "company": "Sam Buyer LLC", "market": "Exampleville", "evidence": {"fit_score": 9}},
            {"state": "MI", "contact_name": "Dead Buyer", "company": "Gone LLC", "market": "Exampleville", "status": "dead"},
            {"state": "OH", "contact_name": "Ohio Buyer", "company": "OH LLC", "market": "Exampleville"}]
BOARD = [{"entity": "ALPHA HOLDINGS LLC", "buys": "30", "median": "40000", "top_zips": "48227:12; 48238:4", "nj_buyer": "0"},
         {"entity": "BETA HOMES LLC", "buys": "9", "median": "35000", "top_zips": "48227:3", "nj_buyer": "1"},
         {"entity": "GAMMA LLC", "buys": "50", "median": "20000", "top_zips": "48205:20", "nj_buyer": "0"}]


@pytest.fixture(autouse=True)
def _out(tmp_path, monkeypatch):
    monkeypatch.setenv("READY_TO_SIGN_DIR", str(tmp_path / "rts"))
    return tmp_path / "rts"


def inputs(state="MI", **over):
    base = dict(deal_id="SN-TEST-1", state=state, street="14 Example St", city="Exampleville", zip_="48227", price=70_000, ask=100_000, arv=200_000, rehab=40_000, buyer_max=100_000, ceiling=92_000,
                comps=COMPS, rehab_scope="medium", partners=PARTNERS)
    base.update(over)
    return cb.PacketInputs(**base)


def test_the_packet_has_the_four_files_private_and_unsigned(_out):
    res = cb.build_packet(inputs(), board=BOARD)
    folder = Path(res["folder"])
    assert {f.name for f in folder.iterdir()} == {"psa_draft.md", "disclosure_MI.md", "analysis.md", "summary.txt"}
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700 and all(stat.S_IMODE(os.stat(f).st_mode) == 0o600 for f in folder.iterdir())
    psa = (folder / "psa_draft.md").read_text()
    assert "NOT SIGNED" in psa and "never signs" in psa and "Seller: ____" in psa and "Buyer: ____" in psa                          # signature lines are blank


def test_the_agreement_draft_carries_the_operators_terms():
    psa = cb.psa_draft(inputs(price=70_000))
    for needle in ("$70,000, all cash", "**Earnest money.** $500,", "within 3 business days of the Effective Date", "100% refundable", "10 business days from the Effective Date",
                   "As-is", "statutory transfer tax or conveyance fee", "December 30, 2026", "must be delivered to the Seller **before**"):
        assert needle in psa, needle
    assert "were delivered" not in psa                                                                                           # never claims a delivery that has not happened
    assert "AFTER the inspection" not in psa and "by the assignee at assignment" not in psa                                      # the old post-inspection / assignee deposit is gone
    assert [cb.earnest_money(p) for p in (149_999, 150_000, 700_000)] == [500, 1_000, 1_000]                                    # Dec 2026 policy, split at a $150,000 price
    assert "**Earnest money.** $1,000," in cb.psa_draft(inputs(price=150_000))
    assert "**Title Company (holds the earnest money and closes):** Example Title LLC" in cb.psa_draft(inputs(title_company="Example Title LLC"))
    assert "move-out timing" in cb.psa_draft(inputs(owner_occupied=True)) and "move-out timing" not in psa


def test_ohio_and_texas_are_the_verbatim_hash_checked_text_and_ohio_says_boldface_12_point():
    name, text, warn = cb.disclosure_for(inputs("OH"))
    from engine import state_rules as sr
    assert name == "disclosure_OH.md" and warn == [] and "12-point or larger BOLDFACE" in text and "BEFORE the purchase agreement" in text and "Property owner signature" in text
    assert sr.statutory_disclosure("OH").text.split("\n")[0].strip() in text.replace("**", "")
    _, tx, warn_tx = cb.disclosure_for(inputs("TX"))
    assert warn_tx == [] and "Texas" in tx or "1101" in tx


def test_indiana_uses_the_send_gates_exact_sentence_and_both_name_lines():
    from engine import send_state_gate as sg
    _, text, _ = cb.disclosure_for(inputs("IN"))
    for line in sg.disclosure_lines("IN"):
        assert f"**{line}**" in text
    assert "This solicitation is not from a licensed real estate professional." in text


def test_michigan_has_the_assignment_disclosure_and_both_checklists_and_says_they_are_not_statute_text():
    _, text, _ = cb.disclosure_for(inputs("MI", mi_counter="MI counter: 1 of 4 principal deals used"))
    for needle in ("assignment disclosure", "Seller Disclosure Statement checklist", "Lead-based paint checklist", "1978", "Protect Your Family From Lead in Your Home", "10-day", "MI counter: 1 of 4", "not statute text"):
        assert needle in text, needle
    assert "450.844" not in text                                                                                                 # a citation nobody verified is never printed


def test_wisconsin_is_a_labeled_paraphrase_and_alabama_admits_the_text_is_not_on_file():
    _, wi, warn_wi = cb.disclosure_for(inputs("WI"))
    assert "710.13(2)(a)" in wi and "710.13(2)(b)" in wi and "PARAPHRASE" in wi and any("paraphrase" in w for w in warn_wi)
    _, al, warn_al = cb.disclosure_for(inputs("AL"))
    assert "NOT ON FILE" in al and "does not invent it" in al and any("not on file" in w for w in warn_al)
    assert "business days' notice" in al                                                                                         # only the repo's own one-line summary
    _, other, warn_o = cb.disclosure_for(inputs("NV"))
    assert "No extra statutory attachment is on file" in other and warn_o


def test_a_missing_ohio_text_fails_closed_and_says_so(monkeypatch):
    from engine import state_rules as sr
    monkeypatch.setattr(sr, "statutory_disclosure", lambda st: None)
    _, text, warn = cb.disclosure_for(inputs("OH"))
    assert "TEXT NOT AVAILABLE" in text and "Do not use this file" in text and warn == ["OH text unavailable"]


def test_the_double_close_math_is_transparent_and_the_rates_are_marked_unverified():
    c = cb.compare_structures("MI", 70_000, 100_000)
    assert c["gross_spread"] == c["assignment_net"] == 30_000 and c["funding"] == pytest.approx(1_050) and c["second_closing"] == 1_200
    assert c["transfer_tax_leg_b"] == pytest.approx(860) and c["transfer_tax_verified"] is False
    assert c["double_close_net"] == pytest.approx(30_000 - 1_050 - 1_200 - 860) and c["better"] == "assignment" and c["assignment_advantage"] == pytest.approx(3_110)
    assert cb.compare_structures("IN", 70_000, 100_000)["transfer_tax_leg_b"] == 0                                               # no transfer tax in Indiana
    text = cb.analysis_md(inputs(), c, [])
    assert "UNVERIFIED rate" in text and "NOT verified, title confirms" in text and "Axelrad Capital" in text and "no LLC" in text.lower() or "no LLC" in text


def test_a_deal_without_a_verified_buyer_max_gets_no_comparison_not_a_made_up_one():
    res = cb.build_packet(inputs(buyer_max=None))
    assert "Not computed: no verified buyer maximum" in (Path(res["folder"]) / "analysis.md").read_text()
    assert "Net if assigned" not in "\n".join(res["summary"])
    assert "Not computed" in cb.analysis_md(inputs(buyer_max=60_000), None, [])


def test_buyers_are_matched_by_zip_from_the_leaderboard_then_the_queue_by_market_and_dead_ones_are_never_listed():
    names = cb.match_buyers("MI", "Exampleville", "48227", PARTNERS, BOARD)
    assert names[0].startswith("ALPHA HOLDINGS LLC (12 recorded buys in 48227") and names[1].startswith("BETA HOMES LLC (3 recorded buys in 48227") and names[2].startswith("Sam Buyer, Sam Buyer LLC")
    assert not any("GAMMA" in n or "Dead Buyer" in n or "Ohio Buyer" in n for n in names) and len(names) == 3
    assert cb.match_buyers("OH", "Exampleville", "44102", PARTNERS, BOARD) == ["Ohio Buyer, OH LLC (Exampleville, buyer queue)"]       # the Detroit board is Michigan only
    assert cb.match_buyers("MI", "X", "99999", [], BOARD) == []


def test_the_leaderboard_is_read_from_the_newest_csv(tmp_path, monkeypatch):
    d = tmp_path / "data" / "detroit"
    d.mkdir(parents=True)
    for day, ent in (("20261101", "OLD LLC"), ("20261127", "NEW LLC")):
        with open(d / f"buyer_leaderboard_{day}.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["rank", "entity", "buys", "median", "top_zips", "nj_buyer"])
            w.writerow([1, ent, 5, 30000, "48227:5", 0])
    monkeypatch.setattr(cb, "ROOT", tmp_path)
    assert [r["entity"] for r in cb.leaderboard_rows()] == ["NEW LLC"]
    monkeypatch.setattr(cb, "ROOT", tmp_path / "nowhere")
    assert cb.leaderboard_rows() == []


def test_a_packet_needs_a_price_and_the_deal_id_cannot_escape_the_folder(_out):
    with pytest.raises(ValueError):
        cb.build_packet(inputs(price=0))
    res = cb.build_packet(inputs(deal_id="../../etc/passwd x"), board=[])
    assert Path(res["folder"]).parent == _out and ".." not in Path(res["folder"]).name


def test_the_module_has_no_send_or_sign_path():
    src = (ROOT / "scripts" / "contract_packet_builder.py").read_text().lower()
    for forbidden in ("smtplib", "send_smtp", "sendmail", "docusign", "import requests", "urllib.request", "subprocess", "deliver("):
        assert forbidden not in src, forbidden
    assert "never signs, sends or binds" in src
