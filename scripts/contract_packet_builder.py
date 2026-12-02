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
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build a [READY-TO-SIGN] packet by hand for a queue item (drafts only; nothing is signed or sent).")
    ap.add_argument("--item", required=True, help="a queue item id")
    ap.add_argument("--price", type=int, required=True, help="the agreed price")
    ap.add_argument("--out", default=None, help="a different output folder")
    a = ap.parse_args(argv)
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
