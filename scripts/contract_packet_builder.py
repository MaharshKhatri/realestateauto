#!/usr/bin/env python3
"""The [READY-TO-SIGN] packet: everything the operator needs to sign in 15 seconds, built the second a seller agrees to a price inside our ceiling.

This module NEVER signs, sends or binds anything. It writes DRAFTS for the operator's own review into data/ready_to_sign/<deal id>/ (git-ignored, private):

  psa_draft.md              a one-page as-is purchase agreement draft (10-business-day inspection, $500 / $1,000 refundable earnest money to the named title company within 3 business days of the Effective Date, seller pays liens and the statutory
                            transfer tax, closing on or before the cut-off date), clearly marked NOT SIGNED
  disclosure_<ST>.md        the state's statutory attachment: Ohio R.C. 5301.95 and Texas verbatim from config/statutory_disclosures.yaml (hash-checked, 12-pt boldface DRAFT);
                            Indiana's exact sentence + solicitor / purchaser lines from the send gate; Wisconsin's 710.13 notices as the repo has them (marked "verify against the
                            statute"); Michigan's assignment disclosure plus Seller Disclosure and pre-1978 lead-paint checklists (checklists, not statute text); Alabama: the text
                            is NOT on file and the packet says so, it invents nothing
  analysis.md               verified comps, rehab tier, assignment vs a no-LLC double close with transactional funding (every rate labeled with its source and whether it is verified),
                            and the top 3 pre-matched buyers (the Detroit leaderboard by ZIP, then the buyer queue by market)
  summary.txt               the short block that goes into the [READY-TO-SIGN] e-mail

Why a human signs: a binding signature is the operator's personal act (no LLC stands between them and the deal), and several states (Ohio R.C. 5301.95 rescission, Wisconsin
710.13) attach penalties to a missing or late disclosure. The software prepares; the operator reads, signs by hand and delivers the statutory attachment BEFORE the agreement.

DOCX contracts (2026-12-02, `--docx --deal-json PATH`): the operator's five DocuSeal-tagged templates in templates/docuseal/ (01 Ohio wholesaler disclosure, 02 as-is cash
purchase agreement, 03 assignment, 04 cancellation + EMD refund, 05 co-wholesale joint venture) are filled into state/packets/<deal id>/ (git-ignored, folder 700, files 600):
our own roles' fields (Buyer, Assignor, Venture Partner) get the deal's values, every other party's field becomes a blank line or an empty box, every signature / initials /
signing-date field of ANY role stays a blank line (nobody is signed for), and no tag text is left in the file. Nothing is uploaded, signed or sent.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import functools
import hashlib
import io
import json
import os
import re
import secrets
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CLOSE_BY = date(2026, 12, 30)                         # the operator's year-end closing cut-off; update it when a later date is wanted
INSPECTION_BUSINESS_DAYS = 10
# Refundable earnest money, the operator's funded Dec 2026 policy: EARNEST_UNDER below a purchase price of EARNEST_BREAK, EARNEST_FROM at or
# above it, due to the named title company within EARNEST_DUE_DAYS business days of the Effective Date (the day the last party signs).
EARNEST_UNDER, EARNEST_FROM, EARNEST_BREAK = 500.0, 1_000.0, 150_000
EARNEST_DUE_DAYS = 3
EARNEST_DUE = f"within {EARNEST_DUE_DAYS} business days of the Effective Date"
FUNDING_PCT = 0.015                                   # transactional funding fee as a share of the funded (first) purchase: the operator's note for the Axelrad Capital product
SECOND_CLOSING_FLAT = 1_200.0                         # an ASSUMPTION for the second settlement's title / escrow fees
# Seller-side transfer tax / conveyance fee on a deed, as a share of the price. APPROXIMATE, from general knowledge, NOT verified against a primary source: title confirms.
TRANSFER_TAX_PCT = {"MI": 0.0086, "OH": 0.0040, "IN": 0.0, "WI": 0.0030, "AL": 0.0010}
TRANSFER_TAX_NOTE = {"MI": "state $3.75 + county $0.55 per $500 (about 0.86%; Wayne County differs)", "OH": "county conveyance fee, up to about 0.40%", "IN": "no state transfer tax (per repo notes)",
                     "WI": "$3 per $1,000 state transfer fee", "AL": "deed tax $0.50 per $500 (about 0.10%)"}
DEFAULT_TRANSFER_TAX_PCT = 0.005
LEADERBOARD_GLOB = "buyer_leaderboard_*.csv"


def out_root() -> Path:
    return Path(os.environ.get("READY_TO_SIGN_DIR") or ROOT / "data" / "ready_to_sign")


def safe_id(text: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", str(text or "deal")).replace("..", "-")
    return name.strip("-.")[:90] or "deal"


def money(n: Any) -> str:
    try:
        return f"${float(n):,.0f}"
    except (TypeError, ValueError):
        return "unknown"


@dataclass
class PacketInputs:
    deal_id: str
    state: str
    street: str
    city: str = ""
    zip_: str = ""
    price: int = 0                                    # the price the seller agreed to
    ask: int | None = None
    arv: int | None = None
    rehab: int | None = None
    buyer_max: int | None = None
    ceiling: int | None = None
    comps: list[dict[str, Any]] = field(default_factory=list)
    rehab_scope: str = ""
    owner_occupied: bool = False
    seller_name: str = ""
    agent_name: str = ""
    agent_email: str = ""
    partners: list[dict[str, Any]] = field(default_factory=list)
    buyer_name: str = ""
    mi_counter: str = ""
    title_company: str = ""                           # holds the earnest money and closes (blank = a fill-in line on the draft)


# -- who is buying / the numbers ---------------------------------------------------------------------------------------------------------
def buyer_label() -> str:
    try:
        from engine import contracts
        return contracts.principal_name()
    except Exception:                                 # noqa: BLE001 - a packet is still useful without the settings module
        return "Buyer"


def earnest_money(price: float) -> float:
    """The refundable earnest money for an agreed purchase price (the operator's funded Dec 2026 policy, constants above). It replaced the
    post-inspection engine.contracts.deposit_for amount here; deposit_for stays the New Jersey LOI deposit."""
    return EARNEST_UNDER if float(price or 0) < EARNEST_BREAK else EARNEST_FROM


def transfer_tax(state: str, amount: float) -> tuple[float, str, bool]:
    """(tax, note, verified). The rates are approximate and NOT verified: the note says so."""
    st = state.upper()
    pct = TRANSFER_TAX_PCT.get(st, DEFAULT_TRANSFER_TAX_PCT)
    note = TRANSFER_TAX_NOTE.get(st, f"assumed {DEFAULT_TRANSFER_TAX_PCT:.1%}; no rate on file for {st}")
    return amount * pct, note, False


def compare_structures(state: str, price: float, buyer_price: float, *, funding_pct: float = FUNDING_PCT, second_closing: float = SECOND_CLOSING_FLAT) -> dict[str, Any]:
    """Assignment vs a no-LLC double close at the SAME buyer price. Assignment: the spread is the fee (title may add an admin fee, not modeled). Double close in the operator's own
    name: we close on the seller's deed, then sell to the end buyer the same day; it costs transactional funding on the first purchase, a second settlement and the transfer tax
    on the second deed. Every figure here is an estimate; the rates carry their source and whether they are verified."""
    gross = float(buyer_price) - float(price)
    funding = funding_pct * float(price)
    tt, tt_note, tt_verified = transfer_tax(state, float(buyer_price))
    dc_net = gross - funding - second_closing - tt
    return {"gross_spread": gross, "assignment_net": gross, "funding": funding, "funding_pct": funding_pct, "second_closing": second_closing, "transfer_tax_leg_b": tt,
            "transfer_tax_note": tt_note, "transfer_tax_verified": tt_verified, "double_close_net": dc_net, "assignment_advantage": gross - dc_net,
            "better": "assignment" if gross >= dc_net else "double close"}


def _fnum(v: Any) -> float | None:
    try:
        return float(str(v).replace("$", "").replace(",", ""))
    except (TypeError, ValueError):
        return None


def comp_rows(comps: list[dict[str, Any]], limit: int = 8) -> list[dict[str, Any]]:
    rows = []
    for c in comps or []:
        street = c.get("address") or c.get("street") or c.get("comp") or ""
        price = _fnum(c.get("sold_price") if c.get("sold_price") is not None else c.get("price"))
        sqft = _fnum(c.get("sqft"))
        rows.append({"street": str(street), "price": price, "sold": str(c.get("sold_date") or c.get("sold") or ""), "sqft": sqft, "dist": c.get("distance_mi") if c.get("distance_mi") is not None else c.get("dist"),
                     "ppsf": round(price / sqft, 1) if price and sqft else None})
    return rows[:limit]


def scope_of(notes: str) -> str:
    m = re.search(r"\b(light|medium|heavy|gut)\s+scope", str(notes or ""), re.I)
    return m.group(1).lower() if m else ""


# -- buyers --------------------------------------------------------------------------------------------------------------------------------
def leaderboard_rows(path: Path | None = None) -> list[dict[str, str]]:
    p = path
    if p is None:
        found = sorted((ROOT / "data" / "detroit").glob(LEADERBOARD_GLOB))
        p = found[-1] if found else None
    if not p or not Path(p).exists():
        return []
    try:
        with open(p, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def match_buyers(state: str, city: str, zip_: str, partners: list[dict[str, Any]] | None, board: list[dict[str, str]] | None = None, n: int = 3) -> list[str]:
    """Up to n buyers: Michigan entities from the Detroit leaderboard that bought in this ZIP (most buys there first), then the buyer queue's named contacts for the state (the
    market that matches the city first). Entity and company names only; the leaderboard holds private entities, never individuals."""
    out: list[tuple[tuple, str]] = []
    if state.upper() == "MI" and zip_:
        for r in board or []:
            hits = {z.strip().split(":")[0]: int(z.strip().split(":")[1]) for z in str(r.get("top_zips") or "").split(";") if ":" in z}
            if zip_ in hits:
                out.append(((0, -hits[zip_]), f"{r.get('entity')} ({hits[zip_]} recorded buys in {zip_}, {r.get('buys')} in all, median {money(r.get('median'))})"))
    for p in partners or []:
        if str(p.get("state") or "").upper() != state.upper() or not str(p.get("contact_name") or "").strip():
            continue
        if p.get("dead_at") or p.get("do_not_contact") or p.get("status") in ("dead", "bounced"):
            continue
        market = str(p.get("market") or "").lower()
        local = 0 if (market and city and (market in city.lower() or city.lower() in market)) else 1
        fit = float(((p.get("evidence") or {}).get("fit_score")) or 0)
        out.append(((1, local, -fit), f"{p['contact_name'].strip()}, {str(p.get('company') or '').strip() or 'no company on file'} ({p.get('market') or state}, buyer queue)"))
    out.sort(key=lambda r: r[0])
    seen, names = set(), []
    for _k, label in out:
        key = label.split(" (")[0].lower()
        if key not in seen:
            seen.add(key)
            names.append(label)
    return names[:n]


# -- state attachments ---------------------------------------------------------------------------------------------------------------------
BANNER = "DRAFT FOR THE OPERATOR'S REVIEW. NOT SIGNED. The software never signs or sends this."


def disclosure_for(inp: PacketInputs) -> tuple[str, str, list[str]]:
    """(filename, markdown, warnings) for the state's statutory attachment. Verbatim only where the repo holds verified text; otherwise the gap is stated, never filled."""
    st = inp.state.upper()
    buyer = inp.buyer_name or buyer_label()
    warn: list[str] = []
    head = f"# {st} statutory attachment: {inp.street}\n\n**{BANNER}**\n\n"
    if st in ("OH", "TX"):
        try:
            from engine import state_rules as sr
            d = sr.statutory_disclosure(st)
        except Exception as exc:                      # noqa: BLE001
            d, warn = None, [f"{st} text could not be loaded: {type(exc).__name__}"]
        if d is None:
            errs = {}
            try:
                from engine import state_rules as sr
                errs = sr.statutory_errors()
            except Exception:                         # noqa: BLE001
                pass
            return f"disclosure_{st}.md", head + f"**TEXT NOT AVAILABLE.** The {st} statutory text failed its integrity check ({errs.get(st, 'not loaded')}). Do not use this file; get the form from your attorney.\n", warn + [f"{st} text unavailable"]
        body = [head, f"**{d.title}**  \n*{d.citation}; {d.enacted_by}; verified by: {d.verified_by}; source {d.source_url}*\n"]
        if st == "OH":
            body.append(f"Print this on its OWN page at {d.min_font_points}-point or larger BOLDFACE type. It must be given to the record owner, and signed and dated by BOTH sides, BEFORE the purchase agreement is "
                        "signed (a missing or late form exposes the buyer to rescission and penalties). An Ohio attorney must confirm the wording against the current code before use.\n")
            body.append("\n\n".join(f"**{para.strip()}**" for para in d.text.split("\n") if para.strip()) + "\n")
            body.append("\n".join(f"{s}" for s in d.signature_lines) + "\n")
        else:
            body.append(d.text + "\n")
        return f"disclosure_{st}.md", "\n".join(body), warn
    if st == "IN":
        try:
            from engine import send_state_gate as sg
            lines = sg.disclosure_lines("IN")
        except Exception as exc:                      # noqa: BLE001
            lines, warn = ["This solicitation is not from a licensed real estate professional.", f"Solicitor: {buyer}. Expected purchaser of any house offered to me: {buyer}."], [f"IN lines from the fallback: {type(exc).__name__}"]
        txt = head + "**Indiana IC 32-21-16.5-4 (HEA 1068, 2024).** Put these two lines, exactly, on every page you send the seller and the seller's agent:\n\n" + "\n\n".join(f"**{x}**" for x in lines)
        txt += "\n\nBuyer disclosure for the agreement: " + _profile("IN", "loi_disclosure") + "\n\n*Attorney to confirm. The statute text was read from the enrolled act 2026-11-26 per the repo; assignment marketing carries its own disclosures.*\n"
        return "disclosure_IN.md", txt, warn
    if st == "WI":
        seller = _profile("WI", "loi_disclosure")
        txt = (head + "**Wis. Stat. 710.13** (the repo's notes of the statute, read 2026-11-27: a PARAPHRASE, verify the exact wording against the statute before use).\n\n"
               "1. **Seller notice, in writing, no later than entering the purchase agreement (710.13(2)(a)):** " + seller + "\n\n"
               "2. **Assignee notice, in writing, at assignment (710.13(2)(b)):** the assignor holds an equitable interest in the property only, under the purchase agreement, and is not the owner.\n\n"
               "The seller or the assignee may rescind any time before closing if the notice is late, and the right cannot be waived. Wisconsin is `outreach_cleared: false`: a price-free inquiry only, until an attorney clears it.\n")
        return "disclosure_WI.md", txt, warn + ["WI wording is a paraphrase: verify"]
    if st == "MI":
        txt = (head + "## Michigan: assignment disclosure (draft wording, not statute text)\n\n"
               f"Buyer, {buyer}, is a private investor acting as a principal and is not a licensed real estate broker or salesperson. Buyer may assign this agreement or designate another purchaser before closing, "
               "may resell the property for a profit, and has told the Seller so in writing before signing. The Seller is encouraged to have an attorney review this agreement.\n\n"
               "## Seller Disclosure Statement checklist (Michigan Seller Disclosure Act, 1993 PA 92: confirm with your attorney whether it applies to this seller and sale)\n\n"
               "- [ ] The seller has completed and delivered the Seller Disclosure Statement, or a statutory exemption is documented\n- [ ] The buyer's receipt of it is dated before the agreement is signed\n"
               "- [ ] Known defects (roof, basement water, mechanicals, lead, mold, tanks) are answered, not left blank\n\n"
               "## Lead-based paint checklist (any home built before 1978: the federal disclosure rule, 42 U.S.C. 4852d; confirm the year built)\n\n"
               "- [ ] Year built confirmed from the county record\n- [ ] The seller gave the EPA / HUD pamphlet \"Protect Your Family From Lead in Your Home\"\n"
               "- [ ] The seller disclosed known lead-based paint and gave any records or reports\n- [ ] The lead warning statement is in the agreement and both sides signed it\n"
               "- [ ] The buyer has the 10-day opportunity to test (or waived it in writing)\n\n"
               + (f"## Principal-deal counter\n\n{inp.mi_counter}\n" if inp.mi_counter else "") + "\n*Michigan has no extra wholesaler statute on file in this repo; the principal-deal limits in MCL 339.2502b still apply to the operator personally. Attorney to confirm.*\n")
        return "disclosure_MI.md", txt, warn
    if st == "AL":
        txt = (head + "## Alabama: Ala. Code section 8-42-2 notices\n\nPer the operator's statutory matrix: marketing intent must be disclosed before marketing, and 3 business days' notice of the assignment date is required.\n\n"
               "**THE STATUTE TEXT IS NOT ON FILE.** This repository holds only that one-line summary and no verified wording. This packet does not invent it: have an Alabama attorney supply the "
               "notices before the agreement is signed.\n")
        return "disclosure_AL.md", txt, warn + ["AL statute text not on file"]
    return f"disclosure_{st}.md", head + f"No extra statutory attachment is on file for {st}. Confirm with your attorney before signing.\n", warn + [f"{st}: no attachment on file"]


def _profile(state: str, key: str) -> str:
    try:
        import yaml
        return str((yaml.safe_load(open(ROOT / "config" / "state_profiles.yaml"))["states"].get(state) or {}).get(key) or "")
    except Exception:                                 # noqa: BLE001
        return ""


# -- the documents -------------------------------------------------------------------------------------------------------------------------
def psa_draft(inp: PacketInputs) -> str:
    buyer = inp.buyer_name or buyer_label()
    em = earnest_money(inp.price)
    addr = ", ".join(x for x in (inp.street, inp.city, f"{inp.state} {inp.zip_}".strip()) if x)
    possession = ("Possession at closing. The Seller lives in the property: closing and move-out timing to be agreed: ____________________." if inp.owner_occupied
                  else "Possession at closing, vacant or subject to existing tenancy as disclosed in writing.")
    return f"""# AS-IS RESIDENTIAL PURCHASE AGREEMENT (one-page draft)

**{BANNER} Have your attorney or the title company review it.**

**Seller (record owner, confirm on the county record):** {inp.seller_name or '____________________________'}
**Buyer:** {buyer}, a private investor acting as a principal, or a purchasing entity or assignee the Buyer names in writing before closing.
**Property:** {addr}   Parcel / tax ID: ______________
**Title Company (holds the earnest money and closes):** {inp.title_company or '____________________________'}
**Effective Date:** the date the last of the Seller and the Buyer signs this agreement.

1. **Price.** {money(inp.price)}, all cash. No financing, appraisal or sale-of-other-property contingency.
2. **Earnest money.** {money(em)}, delivered to the Title Company {EARNEST_DUE} and held in escrow. It is 100% refundable to the Buyer if the Buyer cancels during the inspection period (section 3), and it is credited toward the price at closing.
3. **Inspection.** {INSPECTION_BUSINESS_DAYS} business days from the Effective Date. Buyer, its inspectors, contractors, lenders and assignees may enter. Buyer may cancel for any reason during this period by written notice, and the Title Company returns all of the earnest money to the Buyer.
4. **As-is.** Sold as-is, where-is. No repairs, credits or concessions. The Seller may leave unwanted items.
5. **Title, liens and taxes.** The Seller delivers marketable title through the Title Company named above. The Seller pays, from the proceeds at closing, every lien, judgment, mortgage payoff, delinquent tax, water and municipal charge, and **the statutory transfer tax or conveyance fee** the law places on the seller in {inp.state}.
6. **Closing.** On or before **{CLOSE_BY:%B %d, %Y}**, or sooner by agreement. {possession}
7. **Assignment and designation.** The Buyer may assign this agreement or name another purchaser. The state notice(s) in the attached disclosure (disclosure_{inp.state}.md) must be delivered to the Seller **before** this agreement is signed. Seller received them on: ________ (initials ____).
8. **Whole agreement.** This is the whole agreement and changes must be in writing and signed by both sides.

Seller: _______________________________  Date: __________      Buyer: _______________________________  Date: __________

*Prepared for review only; the agreed price is {money(inp.price)}, at or under our ceiling. Nothing here is binding until the operator signs by hand.*
"""


def analysis_md(inp: PacketInputs, cmp_: dict[str, Any] | None, buyers: list[str]) -> str:
    rows = comp_rows(inp.comps)
    lines = [f"# Analysis: {inp.street}, {inp.city} {inp.state}\n", f"*{BANNER}*\n",
             f"- Agreed price: **{money(inp.price)}**   Ask: {money(inp.ask)}   ARV: {money(inp.arv) if inp.arv else 'unverified'}   Rehab: {money(inp.rehab) if inp.rehab is not None else 'unknown'}"
             f" ({inp.rehab_scope + ' tier' if inp.rehab_scope else 'tier not recorded'})   Buyer max: {money(inp.buyer_max) if inp.buyer_max else 'unknown'}",
             f"- Seller lives there: {'YES: ask about move-out timing' if inp.owner_occupied else 'not indicated'}", "", "## Comparable sales on file", ""]
    if rows:
        lines += ["| Street | Sold price | Sold | Sq ft | $/sq ft | Miles |", "|---|---|---|---|---|---|"]
        lines += [f"| {r['street']} | {money(r['price'])} | {r['sold']} | {int(r['sqft']) if r['sqft'] else ''} | {r['ppsf'] or ''} | {r['dist'] if r['dist'] is not None else ''} |" for r in rows]
    else:
        lines.append("None on file for this deal.")
    lines += ["", "## Assignment vs double close (no LLC, in your own name)", ""]
    if cmp_:
        lines += [f"Same end-buyer price assumed: {money(inp.price + cmp_['gross_spread'])} (the buyer maximum).", "",
                  "| | Assignment | Double close |", "|---|---|---|", f"| Gross spread | {money(cmp_['gross_spread'])} | {money(cmp_['gross_spread'])} |",
                  f"| Transactional funding ({cmp_['funding_pct']:.1%} of the {money(inp.price)} first purchase; Axelrad Capital per the operator's note, UNVERIFIED rate) | none | -{money(cmp_['funding'])} |",
                  f"| Second settlement (assumed flat) | none | -{money(cmp_['second_closing'])} |",
                  f"| Transfer tax on the second deed ({cmp_['transfer_tax_note']}; NOT verified, title confirms) | none | -{money(cmp_['transfer_tax_leg_b'])} |",
                  f"| **Net to you** | **{money(cmp_['assignment_net'])}** | **{money(cmp_['double_close_net'])}** |", "",
                  f"**{cmp_['better'].capitalize()} nets more by {money(abs(cmp_['assignment_advantage']))}.** An assignment needs the seller to accept assignment (some sellers and agents refuse it); a double close does not, "
                  "but it puts the whole price through your name and needs funding for the first closing. Whether an assignment or a double close counts toward a state's principal-deal limit is an open "
                  "attorney question (Michigan, Wisconsin). Not tax or legal advice."]
    else:
        lines.append("Not computed: no verified buyer maximum on file for this deal.")
    lines += ["", "## Top 3 pre-matched buyers", ""] + ([f"{i}. {b}" for i, b in enumerate(buyers, 1)] if buyers else ["None on file for this ZIP or market."])
    return "\n".join(lines) + "\n"


def summary_lines(inp: PacketInputs, cmp_: dict[str, Any] | None, buyers: list[str], folder: Path, disclosure_file: str, warnings: list[str]) -> list[str]:
    out = [f"PACKET BUILT (drafts only, nothing signed or sent): {folder}", f"  psa_draft.md: as-is, {INSPECTION_BUSINESS_DAYS}-business-day inspection, earnest money {money(earnest_money(inp.price))} to the title company {EARNEST_DUE} (refundable during the inspection), "
           f"seller pays liens and transfer tax, close by {CLOSE_BY:%b %d, %Y}", f"  {disclosure_file}: deliver it to the seller BEFORE the agreement is signed"]
    if cmp_:
        out.append(f"  Net if assigned {money(cmp_['assignment_net'])} vs no-LLC double close {money(cmp_['double_close_net'])} (funding {cmp_['funding_pct']:.1%}; rates unverified): {cmp_['better']} nets more")
    out.append("  Top buyers: " + ("; ".join(buyers) if buyers else "none on file for this ZIP"))
    if inp.owner_occupied:
        out.append("  The seller lives there: agree the move-out timing before you sign.")
    if warnings:
        out.append("  CHECK: " + "; ".join(warnings))
    return out


def build_packet(inp: PacketInputs, root: Path | None = None, *, board: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Write the packet and return {"folder", "files", "summary", "warnings"}. Raises only on a disk error; the caller treats any exception as "packet not built" and still sends its alert."""
    if not inp.price or inp.price <= 0:
        raise ValueError("a packet needs the agreed price")
    folder = (root or out_root()) / safe_id(inp.deal_id)
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    cmp_ = compare_structures(inp.state, inp.price, inp.buyer_max) if (inp.buyer_max and inp.buyer_max > inp.price) else None
    buyers = match_buyers(inp.state, inp.city, inp.zip_, inp.partners, board if board is not None else leaderboard_rows())
    dname, dtext, warn = disclosure_for(inp)
    files = {"psa_draft.md": psa_draft(inp), dname: dtext, "analysis.md": analysis_md(inp, cmp_, buyers)}
    summary = summary_lines(inp, cmp_, buyers, folder, dname, warn)
    files["summary.txt"] = "\n".join(summary) + "\n"
    for name, text in files.items():
        path = folder / name
        path.write_text(text, encoding="utf-8")
        os.chmod(path, 0o600)
    return {"folder": str(folder), "files": sorted(files), "summary": summary, "warnings": warn}


def inputs_from_item(item: dict[str, Any], price: int, state: str | None = None) -> PacketInputs:
    st = (state or item.get("state") or "").upper()
    notes = str(item.get("uw_notes") or "")
    return PacketInputs(deal_id=str(item.get("id") or item.get("street_key") or item.get("street") or "deal"), state=st, street=str(item.get("street") or ""), city=str(item.get("city") or ""),
                        zip_=str(item.get("zip") or ""), price=int(price), ask=item.get("ask"), arv=item.get("arv"), rehab=item.get("rehab"), buyer_max=item.get("buyer_max"), ceiling=item.get("ceiling"),
                        comps=list(item.get("comps") or []), rehab_scope=scope_of(notes), owner_occupied=item.get("owner_occupied") is True, agent_name=str(item.get("agent_name") or ""),
                        agent_email=str(item.get("to") or ""))


# -- DocuSeal .docx templates: our fields filled, everyone else's blank (2026-12-02) ----------------------------------------------------------------------------------
# A DocuSeal text tag is "{{Name;type=X;format=usd;role=R;required=false}}" (type defaults to text, required to true). In the operator's five templates every tag is the
# whole text of one run; the matcher below still works on the paragraph's joined text (an offset map back to the w:t nodes), so a tag split across runs, or sitting in a table
# cell, a text box, a header or a footer, is found too. Replacing a tag writes into the first w:t of its span, so the value keeps that run's formatting (8.5-pt Arial in the
# templates). The output is a plain draft with no tag text left: the operator prints it or loads it into any e-sign tool, and the counterparties fill their own lines.
ET_ZONE = ZoneInfo("America/New_York")
DOCX_TEMPLATES_DIR = ROOT / "templates" / "docuseal"
DOCX_OUT_ENV = "DOCX_PACKETS_DIR"                     # tests and other machines point the packet folder elsewhere
OUR_ROLES: tuple[str, ...] = ("Buyer", "Assignor", "Venture Partner")   # 01 / 02 / 04 Buyer, 03 Assignor, 05 Venture Partner: the operator, individually
DOCX_STATES = ("OH", "IN")                            # 02 and 04 print "Ohio or Indiana", 01 is the Ohio statute's form: no other state is drafted from these files
DOCX_TEMPLATES = {"01": "Ohio wholesaler disclosure (R.C. 5301.95): the record owner signs it BEFORE the purchase agreement",
                  "02": "as-is cash purchase agreement (Ohio or Indiana)",
                  "03": "assignment of the purchase contract",
                  "04": "cancellation, mutual release and EMD refund (pre-staged for the inspection period)",
                  "05": "co-wholesale joint venture (the operator joins another investor's contract as Venture Partner)"}
SIGN_LINE = "_" * 24                                  # every signature / initials / signing-date field, any role: never filled
SIGN_TIME_TYPES = frozenset({"signature", "initials", "datenow", "stamp", "image", "file", "payment", "verification", "kba"})
BLANK_PER_TAG_CHAR, BLANK_MIN, BLANK_MAX = 0.8, 10, 60   # a blank line about as wide as the tag it replaces (an underscore is a little wider than the average tag glyph)
LONG_VALUE_SLACK = 20                                 # a value this many characters longer than its tag may wrap the printed line: reported, not refused
CLOSE_MIN_DAYS, CLOSE_MAX_DAYS = 14, 21               # the sprint closes 14-21 calendar days after the Effective Date (02 section "Closing date" says the same)
INSPECTION_DEADLINE_DAY = INSPECTION_BUSINESS_DAYS    # cancel before 5:00 p.m. ET on Business Day 10 (02 section 3, 04)
KILL_SWITCH_DAY = 8                                   # Business Day 8: cancel by then if the deal is not working, two business days before the inspection ends
MIN_NET_FEE = 2_500                                   # the sprint's minimum net wholesale fee: a lower assignment fee is flagged (the fee itself is the operator's call)
LIQUID_CAPITAL = 1_500                                # the sprint's liquid capital: a joint-venture loss cap above it is flagged
ASSIGNEE_DEPOSIT_RANGE = (2_500, 5_000)               # the range template 03 prints beside the assignee deposit
LEGAL_BELOW_MAX_CHARS = 400                           # about four lines of 8.5-pt text, the room page 1 of 02 has under "Below"; a longer description goes on Exhibit A
LEAD_PAINT_BEFORE = 1978                              # 42 U.S.C. 4852d: the federal lead-based paint disclosure covers housing built before 1978
PILOT_COUNTY_FIPS = {"39061": "Hamilton", "39049": "Franklin", "18097": "Marion"}   # the sprint's markets: Cincinnati, Columbus, Indianapolis
STATE_DISCLOSURES = {"OH": "Ohio R.C. 5301.95 wholesaler disclosure", "IN": "Indiana IC 32-21-16.5 solicitation disclosure"}
SAFE_OUTPUT_DIRS = ("state", "data/ready_to_sign", "deals", "output")   # the git-ignored folders inside the repository a filled contract may be written to
TENANT_WORDS = frozenset({"tenant", "tenants", "tenant_occupied", "rented", "leased"})
NO_LEASE_WORDS = frozenset({"vacant", "owner", "owner_occupied", "seller"})

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def _w(name: str) -> str:
    return f"{{{W_NS}}}{name}"


W_P, W_R, W_T, W_TAB, W_PTAB = _w("p"), _w("r"), _w("t"), _w("tab"), _w("ptab")
# Run content that reads as text in the paragraph: w:t is the text itself; a tab, a break, a symbol or an inline object is a separator a tag can never span.
_TEXTLIKE = (W_T, W_TAB, W_PTAB, _w("br"), _w("cr"), _w("sym"), _w("noBreakHyphen"), _w("softHyphen"), _w("drawing"), _w("pict"), _w("object"))
_SKIP_ANCESTORS = frozenset({_w("del"), _w("moveFrom")})                 # tracked deletions are not printed
_TAG_RE = re.compile(r"\{\{([^{}\n\t]*)\}\}")
_PRINTED_PART = re.compile(r"word/(?:document|header\d*|footer\d*|footnotes|endnotes)\.xml")
# Internal strategy words printed on a seller-facing notice (04's subtitle reads "Inspection contingency · Day-8 kill switch"): removed from the filled copy only.
_INTERNAL_JARGON = re.compile(r"(?i)[  ]*[·•|–—-]?[  ]*\b(?:business[  ]+)?day[  -]?8[  ]+kill[  -]?switch\b")
_DATE_TOKEN = re.compile(r"YYYY|YY|MMMM|MMM|MM|M|DD|D")
_US_DATE = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")
_MISSING: Any = object()                              # "the deal / payload says nothing": an absent key, never the same as "" (deliberately blank)


def docx_out_root() -> Path:
    return Path(os.environ.get(DOCX_OUT_ENV) or ROOT / "state" / "packets")


def _python_docx() -> Any:
    """python-docx, imported only when a .docx is touched: the [READY-TO-SIGN] markdown packet above must keep working on a machine without it."""
    try:
        import docx                                   # noqa: PLC0415
    except ImportError as exc:                        # pragma: no cover - the Mac's venv has python-docx 1.2
        raise ValueError("python-docx is not installed (pip install python-docx): the .docx contracts cannot be filled") from exc
    return docx


# -- business days: Monday-Friday except US federal holidays, counted from the first business day after the Effective Date (02 section 1) -----------------------------
def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th `weekday` (Monday = 0) of a month; n = -1 is the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def federal_holidays(year: int) -> set[date]:
    """US federal holidays as observed in `year` (5 U.S.C. 6103: a fixed date on a Saturday is observed the Friday before, on a Sunday the Monday after). The same list as
    scripts/national_autopilot.us_federal_holidays (tests pin the two together); it is used only when the sender module cannot be imported."""
    days: set[date] = set()
    for month, day in ((1, 1), (6, 19), (7, 4), (11, 11), (12, 25)):
        d = date(year, month, day)
        days.add(d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d)
    days |= {_nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3), _nth_weekday(year, 5, 0, -1), _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 10, 0, 2),
             _nth_weekday(year, 11, 3, 4)}
    return days


def _local_business_day(d: date) -> bool:
    """Next year's New Year's Day can be observed on December 31, so next year's list is checked too."""
    return d.weekday() < 5 and d not in federal_holidays(d.year) and d not in federal_holidays(d.year + 1)


def _sender_module() -> Any:
    """The live sender's module, for its federal-holiday calendar (one source of truth with engine/emd_tracker.py's kill switch). Imported lazily; importing it writes nothing."""
    mod = sys.modules.get("national_autopilot")
    if mod is not None:
        return mod
    scripts = str(ROOT / "scripts")
    added = scripts not in sys.path
    if added:
        sys.path.insert(0, scripts)
    try:
        import national_autopilot as mod              # noqa: PLC0415
    finally:
        if added:
            with contextlib.suppress(ValueError):
                sys.path.remove(scripts)
    return mod


@functools.lru_cache(maxsize=1)
def _calendar() -> tuple[Callable[[date], bool], str]:
    """(is_business_day, which calendar). The sender's when it imports and answers, else the local copy: a broken sender import never stops a contract."""
    try:
        fn = _sender_module().is_business_day
        fn(date(2026, 11, 26))
        return fn, "national_autopilot.is_business_day"
    except Exception:                                 # noqa: BLE001 - any failure falls back to the identical local calendar
        return _local_business_day, "local federal-holiday calendar (the sender module did not import)"


def is_business_day(d: date) -> bool:
    return bool(_calendar()[0](d))


def business_day_after(start: date, n: int) -> date:
    """Business Day n of a contract whose Effective Date is `start`: Business Day 1 is the first business day AFTER the Effective Date (02 section 1; the same count as
    engine/emd_tracker.business_day)."""
    if n < 0:
        raise ValueError("a business-day count cannot be negative")
    d, left = start, int(n)
    while left > 0:
        d += timedelta(days=1)
        if is_business_day(d):
            left -= 1
    return d


def closing_by_rule(effective: date, inspection_deadline: date, *, close_by: date | None = CLOSE_BY) -> tuple[date, str | None]:
    """(closing date, note). The LAST business day 14-21 calendar days after the Effective Date that falls after the inspection deadline (02: "a date 14-21 calendar days
    after the anticipated Effective Date that allows the full inspection period"), on or before the operator's CLOSE_BY cut-off when such a day exists. The last day
    leaves the most time for title work and the assignee's funds without leaving the window; the deposit is refundable only until the inspection deadline either way."""
    days = [effective + timedelta(days=k) for k in range(CLOSE_MIN_DAYS, CLOSE_MAX_DAYS + 1)]
    fits = [d for d in days if d > inspection_deadline and is_business_day(d)]
    if not fits:
        d = business_day_after(inspection_deadline, 1)
        return d, f"no business day {CLOSE_MIN_DAYS}-{CLOSE_MAX_DAYS} days out falls after the inspection deadline: closing set to the first business day after it"
    early = [d for d in fits if close_by is None or d <= close_by]
    if early:
        return early[-1], None
    return fits[-1], f"the closing date falls after the operator's closing cut-off ({close_by:%b %d, %Y}): no day in the window is earlier"


# -- tags and the paragraph text map ----------------------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class DocusealTag:
    """One parsed tag. `type` is "text" when none is given (DocuSeal's guide does not state the default; text is the reading the templates were written for)."""
    raw: str
    name: str
    type: str
    role: str | None
    required: bool
    format: str | None
    attrs: tuple[tuple[str, str], ...] = ()

    @property
    def label(self) -> str:
        return f"{self.name or 'unnamed'} ({self.role or 'no role'})"


def parse_tag(text: str) -> DocusealTag:
    """'{{Name;type=X;format=usd;role=R;required=false}}' (or its inside) -> DocusealTag. Bare tokens name the field; key=value tokens are attributes."""
    inner = text[2:-2] if text.startswith("{{") and text.endswith("}}") else text
    name, attrs = "", {}
    for token in inner.split(";"):
        token = token.strip()
        if not token:
            continue
        if "=" in token:
            key, value = token.split("=", 1)
            attrs.setdefault(key.strip().lower(), value.strip())
        elif not name:
            name = token
    name = attrs.get("name") or name
    return DocusealTag(raw="{{" + inner + "}}", name=name, type=(attrs.get("type") or "text").strip().lower(), role=attrs.get("role") or None,
                       required=str(attrs.get("required", "true")).strip().lower() not in ("false", "0", "no"), format=(attrs.get("format") or "").strip() or None,
                       attrs=tuple(sorted(attrs.items())))


@dataclass
class _Para:
    """A paragraph's visible text and where each character lives: segs = [(w:t element, start, end)] into `text`; separators (tabs, breaks, inline objects) take a
    character in `text` (\\t or \\n) but no seg, so a tag can never span them."""
    story: str
    index: int
    segs: list[tuple[Any, int, int]]
    text: str


def _belongs(el: Any, p: Any) -> bool:
    """True when `el` is this paragraph's own content: not inside a nested paragraph (a text box) and not inside a tracked deletion."""
    cur = el.getparent()
    while cur is not None and cur is not p:
        if cur.tag == W_P or cur.tag in _SKIP_ANCESTORS:
            return False
        cur = cur.getparent()
    return cur is p


def _para_map(p: Any, story: str, index: int) -> _Para:
    segs: list[tuple[Any, int, int]] = []
    parts: list[str] = []
    pos = 0
    for el in p.iter(*_TEXTLIKE):
        if not _belongs(el, p):
            continue
        if el.tag in (W_T, W_TAB, W_PTAB) and el.getparent().tag != W_R:     # tab-stop definitions in w:pPr/w:tabs are not text
            continue
        piece = (el.text or "") if el.tag == W_T else ("\t" if el.tag in (W_TAB, W_PTAB) else "\n")
        if el.tag == W_T:
            segs.append((el, pos, pos + len(piece)))
        parts.append(piece)
        pos += len(piece)
    return _Para(story, index, segs, "".join(parts))


def _stories(doc: Any) -> Iterator[tuple[str, Any]]:
    """The printed stories: the body (tables, text boxes and content controls included) and every header / footer part the document already has. Parts are reached
    through the document's relationships, never through section.header, which would CREATE a header part on a file that has none."""
    from docx.opc.constants import RELATIONSHIP_TYPE as RT  # noqa: PLC0415
    yield "body", doc.element.body
    seen: set[str] = set()
    for rel in list(doc.part.rels.values()):
        if rel.is_external or rel.reltype not in (RT.HEADER, RT.FOOTER, RT.FOOTNOTES, RT.ENDNOTES):
            continue
        part = rel.target_part
        name = str(part.partname).lstrip("/")
        element = getattr(part, "element", None)      # python-docx 1.2 loads headers / footers as XML parts; footnotes stay raw bytes (the final scan still covers them)
        if element is None or name in seen:
            continue
        seen.add(name)
        yield name, element


def _paragraphs(doc: Any) -> Iterator[_Para]:
    for story, root in _stories(doc):
        for i, p in enumerate(root.iter(W_P)):
            yield _para_map(p, story, i)


def _set_text(node: Any, text: str) -> None:
    node.text = text
    if text != text.strip() or "  " in text:
        node.set(XML_SPACE, "preserve")


def _replace_span(segs: list[tuple[Any, int, int]], start: int, end: int, new: str) -> None:
    """Replace text[start:end] of a mapped paragraph: the first w:t of the span takes `new` (so it keeps that run's formatting), the rest of the span is removed. Spans of one
    paragraph must be replaced from the last to the first (offsets come from the original text)."""
    first = True
    for node, s, e in segs:
        if e <= start or s >= end:
            continue
        text = node.text or ""
        a, b = max(start, s) - s, min(end, e) - s
        _set_text(node, text[:a] + (new if first else "") + text[b:])
        first = False


def leftover_tag_text(data: bytes) -> list[str]:
    """The printed parts of a saved .docx whose paragraphs still hold "{{" or "}}" (checked on the bytes that would be written, every story included)."""
    from lxml import etree                            # noqa: PLC0415 - python-docx's own dependency
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    found: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for name in z.namelist():
            if not _PRINTED_PART.fullmatch(name):
                continue
            root = etree.fromstring(z.read(name), parser)
            if any("{{" in t or "}}" in t for t in ("".join(x.text or "" for x in p.iter(W_T)) for p in root.iter(W_P))):
                found.append(name)
    return found


def template_prefix(path: str | Path) -> str:
    """'02-as-is-cash-purchase-agreement-docuseal-<32 hex>.docx' -> '02' ('' when the name has no two-digit prefix)."""
    m = re.match(r"(\d{2})-", Path(path).name)
    return m.group(1) if m else ""


def clean_stem(path: str | Path) -> str:
    """The template's stem without DocuSeal's id suffix: '02-as-is-cash-purchase-agreement'."""
    return re.sub(r"(?:-docuseal)?-[0-9a-f]{32}$|-docuseal$", "", Path(path).stem) or Path(path).stem


def docx_tags(path: str | Path) -> list[dict[str, Any]]:
    """Every DocuSeal tag in a .docx, in document order: name, type, format, role, required, the story ("body" or the header / footer part) and the paragraph index in
    it (for the body of a file without tables, the index into python-docx's Document.paragraphs), whether the tag is split across runs, and the raw tag."""
    doc = _python_docx().Document(str(path))
    out: list[dict[str, Any]] = []
    for para in _paragraphs(doc):
        for m in _TAG_RE.finditer(para.text):
            tag = parse_tag(m.group(0))
            nodes = sum(1 for _n, s, e in para.segs if s < m.end() and e > m.start())
            out.append({"name": tag.name, "type": tag.type, "format": tag.format, "role": tag.role, "required": tag.required, "paragraph": para.index,
                        "story": para.story, "split": nodes > 1, "tag": tag.raw})
    return out


# -- values -----------------------------------------------------------------------------------------------------------------------------------------------------------
def _clean_value(field_name: str, value: Any) -> str:
    """One printable line. A value carrying "{{", "}}" or ";" is refused: it could form a new tag or break one if the file is ever tagged again."""
    if isinstance(value, bool):
        raise ValueError(f"{field_name}: true / false belongs to a checkbox, not a text field")
    text = " ".join(str(value).split())
    if "{{" in text or "}}" in text or ";" in text:
        raise ValueError(f"{field_name}: a value may not contain " + "'{{', '}}' or ';'" + " (it could form or break a template tag)")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ValueError(f"{field_name}: the value holds a control character")
    return text


def _as_date(value: Any, field_name: str) -> date:
    """A date from date / datetime / 'YYYY-MM-DD' / 'MM/DD/YYYY' / an ISO date-time (naive = Eastern). Anything else is refused, never guessed."""
    if isinstance(value, datetime):
        return (value.astimezone(ET_ZONE) if value.tzinfo else value).date()
    if isinstance(value, date):
        return value
    s = str(value).strip()
    try:
        m = _US_DATE.fullmatch(s)
        if m:
            return date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        if len(s) == 10:
            return date.fromisoformat(s)
        dt = datetime.fromisoformat(s)
        return (dt.astimezone(ET_ZONE) if dt.tzinfo else dt).date()
    except ValueError:
        pass
    raise ValueError(f"{field_name}: cannot read the date {s[:40]!r} (use YYYY-MM-DD)")


def _as_datetime(value: Any, field_name: str) -> datetime:
    """An Eastern date-time from a datetime or an ISO string (naive = Eastern)."""
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip())
        except ValueError as exc:
            raise ValueError(f"{field_name}: cannot read the date and time {str(value)[:40]!r} (use YYYY-MM-DDTHH:MM, Eastern)") from exc
    return dt.astimezone(ET_ZONE) if dt.tzinfo else dt.replace(tzinfo=ET_ZONE)


def _as_number(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field_name}: expected a number, got true / false")
    try:
        d = Decimal(str(value).replace("$", "").replace(",", "").strip())
    except InvalidOperation as exc:
        raise ValueError(f"{field_name}: not a number: {str(value)[:30]!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{field_name}: not a finite number")
    return d


def _fmt_number(field_name: str, value: Any, fmt: str | None) -> str:
    """12345 -> '12,345'; with format=usd '$12,345' (cents only when there are some). A negative money amount is refused."""
    d = _as_number(value, field_name)
    kind = (fmt or "").lower()
    symbol = {"usd": "$", "eur": "€", "gbp": "£"}.get(kind, "")
    if symbol and d < 0:
        raise ValueError(f"{field_name}: a money amount cannot be negative")
    q = d.quantize(Decimal("0.01"))
    return symbol + (f"{int(q):,}" if q == q.to_integral_value() else f"{q:,.2f}")


def _fmt_date(field_name: str, value: Any, fmt: str | None) -> str:
    """A date in the tag's DocuSeal format (MM/DD/YYYY when none is given)."""
    d = _as_date(value, field_name)
    tokens = {"YYYY": f"{d.year:04d}", "YY": f"{d.year % 100:02d}", "MMMM": d.strftime("%B"), "MMM": d.strftime("%b"), "MM": f"{d.month:02d}", "M": str(d.month),
              "DD": f"{d.day:02d}", "D": str(d.day)}
    return _DATE_TOKEN.sub(lambda m: tokens[m.group(0)], fmt or "MM/DD/YYYY")


def _blank(tag: DocusealTag) -> str:
    return "_" * max(BLANK_MIN, min(BLANK_MAX, int(len(tag.raw) * BLANK_PER_TAG_CHAR)))


def _lookup(payload: dict[str, Any], prefix: str, name: str) -> Any:
    """The payload's value for a field: "<prefix>:<name>" (one template only, e.g. "02:Property Address") first, then "<name>". None counts as missing."""
    if not name or name.startswith("_"):
        return _MISSING
    for key in ((f"{prefix}:{name}",) if prefix else ()) + (name,):
        if key in payload:
            return _MISSING if payload[key] is None else payload[key]
    return _MISSING


def _new_report() -> dict[str, Any]:
    return {"tags": 0, "filled": [], "checkboxes": {}, "blanked": [], "missing": [], "missing_required": [], "long_values": [], "scrubbed": [], "warnings": []}


def _render(tag: DocusealTag, payload: dict[str, Any], prefix: str, ours: set[str], rep: dict[str, Any]) -> str:
    """The text that replaces one tag, and the report entry for it. Categories never overlap: filled / checkboxes (ours, decided), missing (ours, not supplied),
    blanked (everything else)."""
    rep["tags"] += 1
    mine = tag.role is not None and tag.role in ours
    if tag.role is None:
        rep["warnings"].append(f"a tag has no role and was left blank: {tag.name or 'unnamed'}")
    if tag.type in SIGN_TIME_TYPES:
        if mine and _lookup(payload, prefix, tag.name) is not _MISSING:
            rep["warnings"].append(f"ignored a value for the {tag.type} field {tag.name}: nobody is signed for")
        rep["blanked"].append(tag.label)
        return SIGN_LINE
    checkbox = tag.type == "checkbox"
    if not mine:
        rep["blanked"].append(tag.label)
        return "[ ]" if checkbox else _blank(tag)
    value = _lookup(payload, prefix, tag.name)
    if value is _MISSING:
        rep["missing"].append(tag.name)
        if tag.required:
            rep["missing_required"].append(tag.name)
        return "[ ]" if checkbox else _blank(tag)
    if checkbox:
        if not isinstance(value, bool):
            raise ValueError(f"{tag.name}: a checkbox takes true or false")
        rep["checkboxes"][tag.name] = value
        return "[X]" if value else "[ ]"
    if isinstance(value, str) and not value.strip():
        rep["blanked"].append(tag.label)
        return _blank(tag)
    if tag.type == "number":
        text = _fmt_number(tag.name, value, tag.format)
    elif tag.type == "date":
        text = _fmt_date(tag.name, value, tag.format)
    else:
        text = _clean_value(tag.name, value)
    if len(text) > len(tag.raw) + LONG_VALUE_SLACK:
        rep["long_values"].append(tag.name)
    rep["filled"].append(tag.name)
    return text


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _fill(template: Path, payload: dict[str, Any], our_roles: tuple[str, ...] | list[str], *, scrub_internal: bool = True) -> tuple[bytes, dict[str, Any]]:
    """Fill one template in memory: (the .docx bytes, the report). Raises ValueError, and nothing is written anywhere, on a refused value or any tag text left over."""
    doc = _python_docx().Document(str(template))
    prefix, ours, rep = template_prefix(template), {str(r) for r in our_roles}, _new_report()
    for para in list(_paragraphs(doc)):                                   # maps first: paragraphs share no w:t node, so one paragraph's edits never move another's offsets
        found = [(m.start(), m.end(), parse_tag(m.group(0))) for m in _TAG_RE.finditer(para.text)]
        texts = [(s, e, _render(tag, payload, prefix, ours, rep)) for s, e, tag in found]    # decided in document order, so the report reads top to bottom
        for s, e, text in reversed(texts):
            _replace_span(para.segs, s, e, text)
    if scrub_internal:
        for para in list(_paragraphs(doc)):
            hits = list(_INTERNAL_JARGON.finditer(para.text))
            rep["scrubbed"] += [m.group(0).strip("  ·•|–—-") for m in hits]
            for m in reversed(hits):
                _replace_span(para.segs, m.start(), m.end(), "")
    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    left = leftover_tag_text(data)
    if left:
        raise ValueError("tag text is still in " + ", ".join(left) + " after filling: nothing was written")
    for key in ("filled", "blanked", "missing", "missing_required", "long_values", "warnings"):
        rep[key] = _dedupe(rep[key])
    return data, rep


# -- where a filled contract may be written --------------------------------------------------------------------------------------------------------------------------
def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def _check_output(path: Path, *, templates_dir: Path | None = None, template: Path | None = None) -> Path:
    """A filled contract names the seller and the price: never anywhere under the repository's templates/ or a given templates folder, never in the folder of the
    template it was made from (a filled copy beside its blank one is the copy that gets uploaded by mistake), and inside the repository only under a git-ignored
    output folder."""
    target = Path(path).resolve()
    for folder in [ROOT / "templates"] + ([Path(templates_dir)] if templates_dir else []):
        if _inside(target, folder.resolve()):
            raise ValueError(f"refusing to write into the templates folder ({folder}): pick an output folder such as state/packets")
    if template is not None and target.parent == Path(template).resolve().parent:
        raise ValueError(f"refusing to write into the templates folder ({target.parent}, where the template is): pick an output folder such as state/packets")
    if _inside(target, ROOT.resolve()) and not any(_inside(target, (ROOT / d).resolve()) for d in SAFE_OUTPUT_DIRS):
        raise ValueError(f"refusing to write {target}: inside the repository only {', '.join(SAFE_OUTPUT_DIRS)} are git-ignored")
    return target


def _private_dir(folder: Path) -> None:
    """Create a folder (mode 700 when this call creates it) and its parents."""
    if not folder.exists():
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)


def _write_private(path: Path, data: bytes) -> None:
    """Atomic write, mode 600: a temporary file in the same folder, fsync, then os.replace; a failed write leaves the old file untouched."""
    _private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def fill_docuseal_docx(template: str | Path, payload: dict[str, Any], *, out_path: str | Path, our_roles: tuple[str, ...] | list[str] = OUR_ROLES,
                       scrub_internal: bool = True) -> dict[str, Any]:
    """Fill one DocuSeal-tagged .docx into `out_path` (atomic, mode 600) and return {"out_path", "filled", "blanked", "missing", "checkboxes"} plus "missing_required",
    "tags", "long_values", "scrubbed" and "warnings".

    Our roles' text / number / date tags take the payload's value (format=usd prints "$12,345"; dates print the tag's format, MM/DD/YYYY by default), our checkboxes print
    "[X]" / "[ ]", a value of "" leaves our field blank on purpose, and a field the payload does not have is a blank line listed in "missing". Every other role's field is a
    blank line about as wide as its tag (a checkbox "[ ]"); every signature / initials / signing-date field of any role is SIGN_LINE and is never filled. With
    scrub_internal, internal strategy words on a counterparty-facing page (04's "Day-8 kill switch") are removed from the copy. Never writes into a templates folder."""
    tpl, out = Path(template), Path(out_path)
    _check_output(out, template=tpl)                  # also refuses the template's own path
    data, rep = _fill(tpl, payload, our_roles, scrub_internal=scrub_internal)
    _write_private(out, data)
    return {"out_path": str(out), **rep}


# -- the deal -> the payload ------------------------------------------------------------------------------------------------------------------------------------------
def _dig(deal: dict[str, Any], path: str) -> Any:
    cur: Any = deal
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _pick(deal: dict[str, Any], *paths: str, keep_empty: bool = False) -> Any:
    """The first value found at the dotted paths ("title.company", "title_company", ...). Empty strings and lists count as absent unless keep_empty (then "" means
    "deliberately blank")."""
    for path in paths:
        v = _dig(deal, path)
        if v is _MISSING or v is None:
            continue
        if isinstance(v, str) and not v.strip():
            if keep_empty:
                return ""
            continue
        if isinstance(v, (list, tuple)) and not v:
            continue
        return v
    return _MISSING


def _line(v: Any) -> str:
    return "" if v is _MISSING else " ".join(str(v).split())


def _names(v: Any) -> str:
    """Several people or entities on one line: a list, or text split on ';' (never kept in a value), joined "A and B" / "A, B and C"."""
    if v is _MISSING:
        return ""
    items = [" ".join(str(x).split()) for x in (v if isinstance(v, (list, tuple)) else str(v).split(";"))]
    items = [x for x in items if x]
    return " and ".join(items) if len(items) <= 2 else ", ".join(items[:-1]) + " and " + items[-1]


def _flag(v: Any, field_name: str) -> bool | None:
    if v is _MISSING:
        return None
    if isinstance(v, bool):
        return v
    raise ValueError(f"{field_name}: expected true or false")


def _whole(d: Decimal) -> int | float:
    return int(d) if d == d.to_integral_value() else float(d)


def _operator_email() -> str:
    try:
        from core.config import settings              # noqa: PLC0415
        return str((settings().operator or {}).get("email") or "").strip()
    except Exception:                                 # noqa: BLE001 - a missing settings file leaves the field for the operator
        return ""


def _pilot_emd(price: float) -> int | None:
    """engine.offer_math.pilot_emd when it exists (the shared sprint policy), else None. Used only to cross-check earnest_money()."""
    try:
        from engine import offer_math as om           # noqa: PLC0415
        fn = getattr(om, "pilot_emd", None)
        v = fn(float(price)) if callable(fn) else None
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    except Exception:                                 # noqa: BLE001
        return None


def _split_fraction(v: Any) -> float | None:
    """0.5 / 50 / "50%" / "50/50" -> 0.5 (our share)."""
    if v is _MISSING:
        return None
    s = str(v).strip().replace("%", "")
    if "/" in s:
        ours = s.split("/", 1)[0].strip()
        s = ours
    try:
        x = float(s)
    except ValueError as exc:
        raise ValueError(f"jv split: cannot read {str(v)[:20]!r}") from exc
    return x / 100 if x > 1 else x


@dataclass
class DocxFacts:
    """The deal's facts the five contracts need, normalized, with the reasons for every computed date. A legal deadline is computed only from the deal's real Effective
    Date (the day the last party signs), never from a guess; the closing date alone may use the anticipated date, as 02's own instruction says."""
    deal_id: str
    state: str
    street: str
    city: str
    zip_: str
    county: str
    full_address: str
    parcel_id: str
    year_built: int | None
    occupancy: str
    price: Decimal | None
    emd: int | None
    purchase: bool
    assignment: bool
    jv: bool
    effective_date: date | None
    anticipated_effective: date
    inspection_deadline: date | None
    kill_switch: date | None
    closing_date: date | None
    closing_source: str
    calendar: str
    warnings: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        """The facts for the manifest: dates, the earnest money and the structure; no names, e-mails, prices or addresses."""
        iso = lambda d: d.isoformat() if d else None  # noqa: E731
        return {"deal_id": self.deal_id, "state": self.state, "structure": {"purchase": self.purchase, "assignment": self.assignment, "jv": self.jv},
                "effective_date": iso(self.effective_date), "anticipated_effective_date": iso(self.anticipated_effective),
                "inspection_deadline": iso(self.inspection_deadline), "kill_switch_date": iso(self.kill_switch), "closing_date": iso(self.closing_date),
                "closing_date_source": self.closing_source, "emd": self.emd, "business_day_calendar": self.calendar}


def _structure(deal: dict[str, Any]) -> tuple[bool, bool, bool]:
    """(purchase, assignment, jv). Purchase: the operator signs 02 as Buyer (the default). JV: the operator joins another investor's contract as Venture Partner (05),
    so the purchase documents are the other investor's. A deal cannot be both: 05 names the operator as the Venture Partner, not the contract holder."""
    kind = str(deal.get("structure") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if kind and kind not in ("purchase", "assignment", "double_close", "jv"):
        raise ValueError(f"structure must be purchase, assignment, double_close or jv, not {kind!r}")
    jv = kind == "jv" or bool(deal.get("jv"))
    said_purchase = kind in ("purchase", "assignment", "double_close") or deal.get("purchase") is True or deal.get("assignment") is True
    if jv and said_purchase:
        raise ValueError("a deal is either the operator's own purchase (01-04) or a joint venture on another investor's contract (05), not both")
    purchase = said_purchase or not jv
    assignment = not jv and (kind == "assignment" or deal.get("assignment") is True
                             or (not kind and _pick(deal, "assignment_fee", "assignment.fee") is not _MISSING))
    return purchase, assignment, jv


def _county(deal: dict[str, Any]) -> str:
    name = _line(_pick(deal, "county", "property.county"))
    if not name:
        fips = str(_line(_pick(deal, "county_fips", "property.county_fips", "public_data.geo.county_fips")))
        state_fips = str(_line(_pick(deal, "state_fips", "public_data.geo.state_fips")))
        name = PILOT_COUNTY_FIPS.get(fips if len(fips) == 5 else state_fips + fips, "")
    return re.sub(r"(?i)\s+county$", "", name).strip()


def docx_facts(deal: dict[str, Any], *, today: date | None = None) -> DocxFacts:
    """Normalize a deal dict (flat keys or the nested property / seller / title / psa / jv shapes) and compute the dates: inspection deadline = Business Day 10, kill
    switch = Business Day 8, closing = the deal's date or closing_by_rule(). Raises ValueError on a state the templates do not cover, an unreadable date or price, or a
    purchase without a price."""
    if not isinstance(deal, dict):
        raise ValueError("a deal is a JSON object")
    warnings: list[str] = []
    state = _line(_pick(deal, "state", "property.state")).upper()
    if state not in DOCX_STATES:
        raise ValueError(f"the DocuSeal templates are written for Ohio or Indiana; this deal's state is {state or 'not given'}")
    purchase, assignment, jv = _structure(deal)
    street = _line(_pick(deal, "street", "property.street"))
    city = _line(_pick(deal, "city", "property.city"))
    zip_ = _line(_pick(deal, "zip", "zip_code", "property.zip", "property.zip_code"))
    county = _county(deal)
    full = _line(_pick(deal, "full_address", "property.full_address"))
    if not full and street:
        full = ", ".join(x for x in (street, city, f"{state} {zip_}".strip()) if x)
    if not county:
        warnings.append("county not given: 01 and the city line of 02 print without it")
    year = _pick(deal, "year_built", "property.year_built", "public_data.parcel.year_built")
    try:
        year_built = int(year) if year is not _MISSING else None
    except (TypeError, ValueError):
        raise ValueError(f"year_built: not a year: {str(year)[:12]!r}") from None
    raw_price = _pick(deal, "price", "contract_price", "purchase_price", "psa.price")
    price = _as_number(raw_price, "price") if raw_price is not _MISSING else None
    if price is not None and price <= 0:
        raise ValueError("price: the contract price must be above zero")
    if purchase and price is None:
        raise ValueError("a purchase needs the contract price (price): the earnest money and 02's price follow it")
    emd = int(earnest_money(float(price))) if price is not None else None
    if emd is not None:
        shared = _pilot_emd(float(price))
        if shared is not None and shared != emd:
            warnings.append(f"earnest money: engine.offer_math.pilot_emd says {money(shared)} and this file's policy says {money(emd)}; {money(emd)} was used")
        stated = _pick(deal, "emd", "earnest_money")
        if stated is not _MISSING and _as_number(stated, "emd") != emd:
            warnings.append(f"the deal states earnest money of {money(stated)}; the sprint policy for this price is {money(emd)} and the contracts carry {money(emd)}")
    raw_eff = _pick(deal, "effective_date", "psa.effective_date")
    effective = _as_date(raw_eff, "effective_date") if raw_eff is not _MISSING else None
    now = today or datetime.now(ET_ZONE).date()
    anticipated = effective or now
    inspection = business_day_after(effective, INSPECTION_DEADLINE_DAY) if effective else None
    kill = business_day_after(effective, KILL_SWITCH_DAY) if effective else None
    if not effective and purchase:
        warnings.append("no effective_date: the Effective-Date fields and the deadlines that hang on it (03, 04) are left blank and 02's closing date assumes the last "
                        "signature today; rebuild with the real Effective Date once the last party signs")
    elif not effective:
        warnings.append("no effective_date: 05's contract date and deadline are left blank; add the date of the Originating Partner's purchase agreement")
    raw_close = _pick(deal, "closing_date", "psa.closing_date")
    closing, source = None, ""
    if raw_close is not _MISSING:
        closing, source = _as_date(raw_close, "closing_date"), "deal"
        first_day = business_day_after(anticipated, INSPECTION_DEADLINE_DAY)
        days = (closing - anticipated).days
        if not CLOSE_MIN_DAYS <= days <= CLOSE_MAX_DAYS:
            warnings.append(f"the closing date is {days} days after the {'Effective Date' if effective else 'anticipated Effective Date'}, outside the {CLOSE_MIN_DAYS}-{CLOSE_MAX_DAYS}-day window")
        if closing <= first_day:
            warnings.append(f"the closing date does not fall after the inspection deadline ({first_day:%m/%d/%Y}): it cuts the inspection period short")
        if not is_business_day(closing):
            warnings.append("the closing date is not a business day: 02 moves it to the next business day")
    elif purchase:
        closing, note = closing_by_rule(anticipated, business_day_after(anticipated, INSPECTION_DEADLINE_DAY))
        source = "rule"
        if note:
            warnings.append(note)
    occupancy = _line(_pick(deal, "occupancy", "property.occupancy")).lower().replace("-", "_").replace(" ", "_")
    if not occupancy and isinstance(deal.get("owner_occupied"), bool):
        occupancy = "owner" if deal["owner_occupied"] else ""
    deal_id = safe_id(str(_line(_pick(deal, "id", "deal_id")) or f"{street} {zip_}".strip() or "deal"))
    return DocxFacts(deal_id=deal_id, state=state, street=street, city=city, zip_=zip_, county=county, full_address=full,
                     parcel_id=_line(_pick(deal, "parcel_id", "property.parcel_id", "public_data.parcel.parcel_id")), year_built=year_built, occupancy=occupancy,
                     price=price, emd=emd, purchase=purchase, assignment=assignment, jv=jv, effective_date=effective, anticipated_effective=anticipated,
                     inspection_deadline=inspection, kill_switch=kill, closing_date=closing, closing_source=source, calendar=_calendar()[1], warnings=warnings)


def _put_date(p: dict[str, Any], key: str, v: Any, field_name: str) -> None:
    if v is not _MISSING:
        p[key] = _as_date(v, field_name).isoformat()


def build_docx_payload(deal: dict[str, Any], *, today: date | None = None) -> dict[str, Any]:
    """{field name: value} for OUR roles in the five templates, plus "_facts" (dates, earnest money, structure: see DocxFacts.public) and "_warnings".

    A key absent from the payload is a field the deal does not answer (printed blank and reported "missing"); "" is a field left blank on purpose (the other state's
    section, an addendum not used); a "NN:" prefix scopes a value to one template ("02:Property Address" is the street, because 02 prints the city, county, state and ZIP
    on its own line). Fields of legal weight are never defaulted: the Ohio disclosure dates, Indiana's solicitation answers, the seller condition disclosure, the legal
    description and occupancy come from the deal or stay missing for the operator."""
    f = docx_facts(deal, today=today)
    warnings = list(f.warnings)
    p: dict[str, Any] = {}
    if f.full_address:
        p["Property Address"] = f.full_address                           # 01, 03, 04, 05
        p["Property Address Page 2"] = f.full_address                    # 02 page 2 prints the property on its own line
    if f.street:
        p["02:Property Address"] = f.street                              # 02 page 1: the street; the next line holds the rest
    if f.city or f.zip_:
        p["City County State and ZIP"] = ", ".join(x for x in (f.city, f"{f.county} County" if f.county else "", f"{f.state} {f.zip_}".strip()) if x)
    if f.county:
        p["County"] = f.county
    if f.parcel_id:
        p["Parcel ID"] = f.parcel_id
    owners = _names(_pick(deal, "record_owners", "seller.record_owners", "seller_name", "seller.name"))
    if not owners:
        entity = _line(_pick(deal, "public_data.parcel.owner_entity"))
        if entity:
            owners = entity
            warnings.append("record owner taken from the public parcel record (an entity): confirm it on the deed before signing")
    if owners:
        p["Record Owners"] = owners                                      # 01, 02
    legal_names = _names(_pick(deal, "seller_legal_names", "seller.legal_names")) or owners
    if legal_names:
        p["Seller Legal Name"] = legal_names                             # 04
    seller_email = _line(_pick(deal, "seller_email", "seller.email"))
    if seller_email:
        p["Delivery Seller Email"] = seller_email                        # 04
    if f.price is not None:
        p["Purchase Price"] = _whole(f.price)                            # 02
    if f.emd is not None:
        p["EMD 500"], p["EMD 1000"] = f.emd == 500, f.emd == 1000        # 02, 04: the two amounts the templates print
        p["Original Deposit"] = f.emd                                    # 03
        if f.emd not in (500, 1000):
            warnings.append(f"earnest money of {money(f.emd)} has no checkbox on 02 / 04 (they print $500 and $1,000)")
    company = _line(_pick(deal, "title_company", "title.company", "title.name"))
    contact = _line(_pick(deal, "escrow_contact", "title.escrow_contact", "title.contact"))
    if company:
        p["Title Company"] = company                                     # 03, 04, 05
        p["Title Company and Escrow Contact"] = f"{company}, {contact}" if contact else company   # 02
        if not contact and f.purchase:
            warnings.append("no escrow contact: 02 prints the title company alone")
    title_email = _line(_pick(deal, "title_email", "title.email"))
    if title_email:
        p["Title Email"] = p["Delivery Title Email"] = title_email       # 02, 03 / 04
    file_no = _pick(deal, "escrow_file_number", "title.file_number", keep_empty=True)
    if file_no is not _MISSING:
        p["Escrow File Number"] = _line(file_no)                         # 04 (optional)
    buyer_email = _line(_pick(deal, "buyer_email", "operator.email")) or _operator_email()
    if buyer_email:
        p["Buyer Email"] = buyer_email                                   # 02
    if f.closing_date:
        p["Closing Date"] = f.closing_date.isoformat()                   # 02, 03, 05
    if f.effective_date:
        p["Purchase Agreement Effective Date"] = p["Purchase Agreement Date"] = f.effective_date.isoformat()   # 03, 04 / 05
    if f.inspection_deadline:
        p["Inspection Deadline"] = f.inspection_deadline.isoformat()     # 04
    deadline = _pick(deal, "jv.deadline", "jv_deadline", "transaction_deadline")
    if deadline is not _MISSING:
        _put_date(p, "Transaction Deadline", deadline, "jv deadline")    # 05
    elif f.kill_switch:
        p["Transaction Deadline"] = f.kill_switch.isoformat()
        if f.jv:
            warnings.append("05's deadline is Business Day 8 of the contract (the kill switch): confirm it fits the Originating Partner's own inspection period")
    _state_section(deal, f, p, warnings)
    _legal_description(deal, p, warnings)
    _addenda(deal, f, p)
    sent = _pick(deal, "notice_sent_at")
    if sent is not _MISSING:                                             # 04's delivery record: only once the notice is really sent
        at = _as_datetime(sent, "notice_sent_at")
        p["Notice Delivery Date"] = at.date().isoformat()
        p["Notice Delivery Time"] = f"{at.hour % 12 or 12}:{at.minute:02d}"
        p["AM"], p["PM"] = at.hour < 12, at.hour >= 12
    _assignment_fields(deal, f, p, warnings)
    _jv_fields(deal, p, warnings)
    p["_facts"] = f.public()
    p["_warnings"] = _dedupe(warnings)
    return p


def _state_section(deal: dict[str, Any], f: DocxFacts, p: dict[str, Any], warnings: list[str]) -> None:
    """02 section 8 / 04's state boxes: exactly one state checked; the other state's lines are left blank on purpose."""
    p["Ohio"], p["Indiana"] = f.state == "OH", f.state == "IN"
    indiana_blank = ("Indiana Solicitation Disclosure Date", "Indiana Change Notice Date", "Indiana Expected Purchaser Legal Name")
    if f.state == "OH":
        delivered = _pick(deal, "oh_disclosure.delivered_on", "oh_disclosure_delivered_on")
        signed = _pick(deal, "oh_disclosure.signed_on", "oh_disclosure_signed_on")
        _put_date(p, "Ohio Disclosure Delivery Date", delivered, "oh_disclosure.delivered_on")
        _put_date(p, "Ohio Disclosure Signing Date", signed, "oh_disclosure.signed_on")
        if signed is not _MISSING and f.effective_date and _as_date(signed, "oh_disclosure.signed_on") > f.effective_date:
            warnings.append("the Ohio disclosure (01) is dated after the Effective Date: R.C. 5301.95 wants it signed and dated BEFORE the purchase agreement")
        for name in indiana_blank:
            p[name] = ""
        for name in ("Indiana Solicitation Disclosure Given", "Indiana No Change", "Indiana Change Notice Attached", "Indiana Reviewed Exemption"):
            p[name] = False
        return
    p["Ohio Disclosure Delivery Date"] = p["Ohio Disclosure Signing Date"] = ""
    given = _flag(_pick(deal, "in_disclosure.given", "in_solicitation_given"), "in_disclosure.given")
    if given is not None:
        p["Indiana Solicitation Disclosure Given"] = given
    if given is False:
        p["Indiana Solicitation Disclosure Date"] = ""
        warnings.append("Indiana: the solicitation disclosure is marked NOT given")
    else:
        _put_date(p, "Indiana Solicitation Disclosure Date", _pick(deal, "in_disclosure.given_on", "in_solicitation_given_on"), "in_disclosure.given_on")
    changed = _flag(_pick(deal, "in_disclosure.changed", "in_disclosure_changed"), "in_disclosure.changed")
    if changed is not None:
        p["Indiana No Change"], p["Indiana Change Notice Attached"] = not changed, changed
        if changed:
            _put_date(p, "Indiana Change Notice Date", _pick(deal, "in_disclosure.change_notice_date"), "in_disclosure.change_notice_date")
        else:
            p["Indiana Change Notice Date"] = ""
    expected = _pick(deal, "in_disclosure.expected_purchaser", "in_expected_purchaser", keep_empty=True)
    if expected is not _MISSING:
        p["Indiana Expected Purchaser Legal Name"] = _line(expected)     # "" = no other buyer expected
    exemption = _flag(_pick(deal, "in_disclosure.counsel_exemption"), "in_disclosure.counsel_exemption")
    p["Indiana Reviewed Exemption"] = bool(exemption)                    # an exemption is claimed only when counsel confirmed one


def _legal_description(deal: dict[str, Any], p: dict[str, Any], warnings: list[str]) -> None:
    """02: legal description attached as Exhibit A, or printed below. With no description and no choice, both boxes stay missing for the operator: ticking Exhibit A
    would claim an attachment nobody has."""
    mode = _line(_pick(deal, "legal_description_mode", "property.legal_description_mode")).lower().replace("-", "_").replace(" ", "_")
    text = _line(_pick(deal, "legal_description", "property.legal_description"))
    if mode not in ("", "exhibit_a", "below"):
        raise ValueError("legal_description_mode must be exhibit_a or below")
    if not mode and text:
        mode = "below" if len(text) <= LEGAL_BELOW_MAX_CHARS else "exhibit_a"
        if mode == "exhibit_a":
            warnings.append(f"the legal description is longer than {LEGAL_BELOW_MAX_CHARS} characters: attach it as Exhibit A")
    if mode == "below":
        p["Legal Description Exhibit A"], p["Legal Description Below"], p["Legal Description Addendum"] = False, True, False
        if text:
            p["Legal Description"] = text
    elif mode == "exhibit_a":
        p["Legal Description Exhibit A"], p["Legal Description Below"], p["Legal Description Addendum"] = True, False, True
        p["Legal Description"] = ""


def _addenda(deal: dict[str, Any], f: DocxFacts, p: dict[str, Any]) -> None:
    """02's addenda boxes. Lead-based paint follows the year built (before 1978); lease and possession follows the occupancy; the seller condition disclosure is the
    deal's to say. An explicit addenda.<name> true / false always wins."""
    add = deal.get("addenda") if isinstance(deal.get("addenda"), dict) else {}
    if f.year_built:
        p["Lead-Based Paint Addendum"] = f.year_built < LEAD_PAINT_BEFORE
    if f.occupancy in TENANT_WORDS:
        p["Lease and Possession Addendum"] = True
    elif f.occupancy in NO_LEASE_WORDS:
        p["Lease and Possession Addendum"] = False
    p["Other Addendum"], p["Other Addendum Description"] = False, ""
    names = {"legal_description": "Legal Description Addendum", "seller_condition_disclosure": "Seller Condition Disclosure Addendum",
             "lead_based_paint": "Lead-Based Paint Addendum", "lease_and_possession": "Lease and Possession Addendum", "other": "Other Addendum"}
    for key, tag_name in names.items():
        v = _flag(add[key], f"addenda.{key}") if key in add and add[key] is not None else None
        if v is not None:
            p[tag_name] = v
    if p["Other Addendum"]:
        desc = _line(add.get("other_description", ""))
        if desc:
            p["Other Addendum Description"] = desc
        else:
            del p["Other Addendum Description"]                          # checked "Other" with no description: left for the operator


def _assignment_fields(deal: dict[str, Any], f: DocxFacts, p: dict[str, Any], warnings: list[str]) -> None:
    """03: the fee, the assignee's deposit (03 prints a range beside it) and the disclosures the assignee acknowledges."""
    fee = _pick(deal, "assignment_fee", "assignment.fee")
    if fee is not _MISSING:
        amount = _as_number(fee, "assignment_fee")
        p["Assignment Fee"] = _whole(amount)
        if f.assignment and amount < MIN_NET_FEE:
            warnings.append(f"the assignment fee is under the sprint's {money(MIN_NET_FEE)} minimum net fee")
    deposit = _pick(deal, "assignee_deposit", "assignment.assignee_deposit")
    if deposit is not _MISSING:
        amount = _as_number(deposit, "assignee_deposit")
        p["Assignee Deposit"] = _whole(amount)
        low, high = ASSIGNEE_DEPOSIT_RANGE
        if f.assignment and not low <= amount <= high:
            warnings.append(f"the assignee deposit is outside the {money(low)} to {money(high)} range 03 prints beside it")
    disclosures = _pick(deal, "applicable_disclosures", "assignment.applicable_disclosures", keep_empty=True)
    p["Applicable Disclosures"] = _line(disclosures) if disclosures is not _MISSING else STATE_DISCLOSURES[f.state]


def _jv_fields(deal: dict[str, Any], p: dict[str, Any], warnings: list[str]) -> None:
    """05: the loss cap and our work / cash at risk. 05 prints an equal split and no split field, so another split is a warning, never a silent edit."""
    loss = _pick(deal, "jv.loss_cap_per_party", "loss_cap_per_party")
    if loss is not _MISSING:
        amount = _as_number(loss, "loss_cap_per_party")
        p["Loss Cap Per Party"] = _whole(amount)
        if amount > LIQUID_CAPITAL:
            warnings.append(f"the joint-venture loss cap is above the sprint's {money(LIQUID_CAPITAL)} liquid capital")
    ours = _pick(deal, "jv.our_contribution", "jv_our_contribution", "venture_partner_contribution")
    if ours is not _MISSING:
        p["Venture Partner Work and Cash at Risk"] = _line(ours)
    split = _split_fraction(_pick(deal, "jv.split", "jv_split"))
    if split is not None and abs(split - 0.5) > 1e-9:
        warnings.append(f"05 prints a 50% / 50% split; the deal says {split:.0%} for us: edit the agreement before anyone signs it")


# -- the packet ---------------------------------------------------------------------------------------------------------------------------------------------------------
def docx_plan(facts: dict[str, Any], which: list[str] | tuple[str, ...] | str | None = None) -> tuple[list[str], dict[str, str]]:
    """(template prefixes to fill, {prefix: why not}). 01 only for an Ohio purchase, 02 and 04 for a purchase, 03 only with an assignment, 05 only for a joint venture;
    `which` narrows the list (a requested template that does not apply is skipped with its reason)."""
    s = facts["structure"]
    rules = {"01": (s["purchase"] and facts["state"] == "OH", "the R.C. 5301.95 form is for an Ohio purchase by the operator"),
             "02": (s["purchase"], "the operator is not the buyer (a joint venture on another investor's contract)"),
             "03": (s["purchase"] and s["assignment"], "no assignment in this deal"),
             "04": (s["purchase"], "the operator is not the buyer (a joint venture on another investor's contract)"),
             "05": (s["jv"], "not a joint venture")}
    wanted = normalize_which(which)
    plan: list[str] = []
    skipped: dict[str, str] = {}
    for prefix, (applies, why) in rules.items():
        if wanted is not None and prefix not in wanted:
            if applies:
                skipped[prefix] = "not requested"
            continue
        if applies:
            plan.append(prefix)
        else:
            skipped[prefix] = why
    return plan, skipped


def normalize_which(which: list[str] | tuple[str, ...] | str | None) -> set[str] | None:
    """'01,02' / ['1', '2'] / None -> {'01', '02'} / None. Anything but 01-05 is refused."""
    if which is None:
        return None
    items = which.split(",") if isinstance(which, str) else list(which)
    out: set[str] = set()
    for item in items:
        token = str(item).strip()
        if not token:
            continue
        if not token.isdigit() or f"{int(token):02d}" not in DOCX_TEMPLATES:
            raise ValueError(f"--which takes template numbers 01-05, not {token!r}")
        out.add(f"{int(token):02d}")
    return out


def find_template(templates_dir: Path, prefix: str) -> Path:
    """The one '<prefix>-*.docx' in the folder (DocuSeal adds an id suffix to the names, so they are found by prefix). None or several = refused."""
    matches = sorted(p for p in Path(templates_dir).glob(f"{prefix}-*.docx") if not p.name.startswith("~$"))
    if not matches:
        raise ValueError(f"template {prefix} not found in {templates_dir}")
    if len(matches) > 1:
        raise ValueError(f"more than one {prefix} template in {templates_dir}: keep one")
    return matches[0]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _previous_hashes(folder: Path) -> dict[str, str]:
    try:
        files = json.loads((folder / "manifest.json").read_text(encoding="utf-8")).get("files") or {}
        return {name: str(meta.get("sha256") or "") for name, meta in files.items() if isinstance(meta, dict)}
    except (OSError, ValueError, AttributeError):
        return {}


def build_docx_packet(deal: dict[str, Any], *, templates_dir: str | Path | None = None, out_root: str | Path | None = None,
                      which: list[str] | tuple[str, ...] | str | None = None, today: date | None = None) -> dict[str, Any]:
    """Fill the deal's templates into <out_root>/<deal id>/<template stem>.docx (folder 700, files 600) with a manifest.json of fields filled / blank / missing per file.

    All or nothing: every template is filled in memory first, so a refused value or a leftover tag writes no file at all. A file the operator changed since the last build
    is kept as <stem>.before-<time>.docx instead of being overwritten. Templates are only read. Returns {"folder", "files", "manifest", "skipped", "warnings",
    "results"}."""
    payload = build_docx_payload(deal, today=today)
    facts = payload["_facts"]
    plan, skipped = docx_plan(facts, which)
    tdir = Path(templates_dir) if templates_dir else DOCX_TEMPLATES_DIR
    root = Path(out_root) if out_root else docx_out_root()
    _check_output(root, templates_dir=tdir)
    if not plan:
        raise ValueError("nothing to fill: " + ", ".join(f"{k} {v}" for k, v in skipped.items()))
    rendered: list[tuple[str, Path, bytes, dict[str, Any]]] = []
    for prefix in plan:
        tpl = find_template(tdir, prefix)
        data, rep = _fill(tpl, payload, OUR_ROLES)
        rendered.append((f"{clean_stem(tpl)}.docx", tpl, data, rep))
    _private_dir(root)
    folder = root / facts["deal_id"]
    if folder.resolve().parent != root.resolve():
        raise ValueError("the deal id must name one folder inside the packet folder")
    folder.mkdir(exist_ok=True)
    os.chmod(folder, 0o700)
    warnings = list(payload["_warnings"])
    principal = buyer_label()
    if principal not in ("", "Buyer", "Operator"):
        for name, _tpl, data, _rep in rendered:
            if principal.lower() not in _docx_text(data).lower():
                warnings.append(f"{name} does not print the buying principal set in settings (contracts.principal_name): check the template before use")
    previous, stamp = _previous_hashes(folder), datetime.now(ET_ZONE).strftime("%Y%m%d-%H%M%S")
    files: dict[str, Any] = {}
    for name, tpl, data, rep in rendered:
        target = folder / name
        if target.exists():
            old = _sha256(target.read_bytes())
            if old != _sha256(data) and old != previous.get(name):
                kept = folder / f"{Path(name).stem}.before-{stamp}.docx"
                os.replace(target, kept)
                os.chmod(kept, 0o600)
                warnings.append(f"{name} had changed since it was built: the old copy is kept as {kept.name}")
        _write_private(target, data)
        files[name] = {"template": tpl.name, "sha256": _sha256(data), "tags": rep["tags"], "filled": rep["filled"], "checkboxes": rep["checkboxes"],
                       "blank": rep["blanked"], "missing": rep["missing"], "missing_required": rep["missing_required"], "long_values": rep["long_values"],
                       "scrubbed": rep["scrubbed"], "warnings": rep["warnings"]}
    built = set(files)
    for old_file in sorted(folder.glob("[0-9][0-9]-*.docx")):
        if old_file.name not in built and ".before-" not in old_file.name:
            warnings.append(f"{old_file.name} is from an earlier build and was not rebuilt now")
    manifest = {"deal_id": facts["deal_id"], "built_at": datetime.now(ET_ZONE).isoformat(timespec="seconds"),
                "note": "Drafts for the operator: nothing is signed or sent; every signature and signing-date line is blank.", "facts": facts, "files": files,
                "skipped": skipped, "warnings": _dedupe(warnings)}
    _write_private(folder / "manifest.json", (json.dumps(manifest, indent=2, default=str) + "\n").encode("utf-8"))
    return {"folder": str(folder), "files": sorted(files), "manifest": str(folder / "manifest.json"), "skipped": skipped, "warnings": manifest["warnings"],
            "results": files, "facts": facts}


def _docx_text(data: bytes) -> str:
    """Every printed paragraph's text of a saved .docx (body, headers, footers)."""
    doc = _python_docx().Document(io.BytesIO(data))
    return "\n".join(p.text for p in _paragraphs(doc))


def docx_cli(deal_json: str, templates: str | None, out: str | None, which: str | None) -> int:
    """`--docx --deal-json PATH`: build the packet and print counts and field names only (no names, e-mails or prices)."""
    try:
        deal = json.loads(Path(deal_json).read_text(encoding="utf-8"))
        res = build_docx_packet(deal, templates_dir=templates, out_root=out, which=which)
    except (OSError, ValueError) as exc:
        print(f"DOCX PACKET NOT BUILT: {exc}")
        return 2
    print(f"DOCX PACKET (drafts only, nothing signed or sent): {res['folder']}")
    facts = res["facts"]
    print(f"  effective {facts['effective_date'] or 'not given'}, kill switch {facts['kill_switch_date'] or '-'}, inspection deadline {facts['inspection_deadline'] or '-'}, "
          f"closing {facts['closing_date'] or '-'} ({facts['closing_date_source'] or 'none'}), earnest money {money(facts['emd']) if facts['emd'] else '-'}")
    for name in res["files"]:
        r = res["results"][name]
        print(f"  {name}: {len(r['filled'])} filled, {len(r['checkboxes'])} boxes, {len(r['blank'])} blank, {len(r['missing'])} missing")
        if r["missing_required"]:
            print("    still to fill (required): " + ", ".join(r["missing_required"]))
    for prefix, why in res["skipped"].items():
        print(f"  {prefix} skipped: {why}")
    for w in res["warnings"]:
        print(f"  CHECK: {w}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build a [READY-TO-SIGN] packet by hand for a queue item, or (--docx) fill the DocuSeal .docx contracts for a deal "
                                             "(drafts only; nothing is signed or sent).")
    ap.add_argument("--item", help="a queue item id (the markdown packet)")
    ap.add_argument("--price", type=int, help="the agreed price (the markdown packet)")
    ap.add_argument("--out", default=None, help="a different output folder")
    ap.add_argument("--docx", action="store_true", help="fill the DocuSeal .docx templates for the deal in --deal-json into state/packets/<deal id>/")
    ap.add_argument("--deal-json", help="with --docx: the deal as a JSON object (state, street, city, zip, price, effective_date, title_company, ...)")
    ap.add_argument("--templates", default=None, help="with --docx: the templates folder (templates/docuseal when omitted)")
    ap.add_argument("--which", default=None, help="with --docx: only these templates, e.g. 01,02")
    a = ap.parse_args(argv)
    if a.docx:
        if not a.deal_json:
            ap.error("--docx needs --deal-json PATH")
        try:
            normalize_which(a.which)
        except ValueError as exc:
            ap.error(str(exc))
        return docx_cli(a.deal_json, a.templates, a.out, a.which)
    if not a.item or a.price is None:
        ap.error("the markdown packet needs --item and --price (or use --docx --deal-json PATH)")
    sys.path.insert(0, str(ROOT / "scripts"))
    import national_autopilot as na
    item = next((i for i in na.load_queue() if i.get("id") == a.item), None)
    if item is None:
        print(f"no queue item {a.item}")
        return 2
    res = build_packet(inputs_from_item(item, a.price), Path(a.out) if a.out else None)
    print("\n".join(res["summary"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
