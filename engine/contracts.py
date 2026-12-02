"""Deal documents: LOI, NJ purchase-agreement draft, assignment, JV agreement and the 1-page deal sheet.

Every document is built once as structured blocks and rendered three ways into deals/<property_id>/:
Markdown (edit), HTML (print/e-mail) and PDF (reportlab). Each generation is recorded in
generated_documents. deals/ is git-ignored: the documents name the seller.

These are drafts for a New Jersey real estate attorney to review — not legal advice. The generator
enforces the compliance gates from CLAUDE.md before it writes anything:

  * FRFPA (N.J.S.A. 46:10B-53 to -68): a covered owner-occupied foreclosure gets no generated purchase
    contract at all (the statute dictates its form: 14-pt bold notices, 10-business-day cancellation,
    notarized and recorded — the attorney drafts it). Its LOI must be at or above 82% of fair market value.
  * A *presumed* exemption (vacant / absentee / estate) only unlocks a below-82% offer once the operator has
    confirmed occupancy on the lead (cockpit or `manage.py occupancy`).
  * No investor offer on EQUITY_RESCUE_REFERRAL / FRFPA_BLOCKED verdicts.
  * Attorney review (3 NJ business days) is written into every purchase and assignment draft.
  * Deal sheets carry an INTERNAL watermark until the seller contract is signed and attorney review has
    ended; assignment and JV drafts need a recorded seller contract.
"""
from __future__ import annotations

import html
import os
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from core.config import ROOT, settings
from core.dates import nj_business_days_after
from db.models import CashBuyer, ContactType, GeneratedDocument, Lead, SignalType
from engine.scripts import buyer_display_name, lead_facts, marketable, money, speaking_name

DEALS_DIR = Path(os.environ.get("WHOLESALING_DEALS_DIR") or ROOT / "deals")
DOC_TYPES = ("loi", "psa", "assignment", "jv", "deal_sheet", "rider")
# The verbatim statutory disclosure documents (config/statutory_disclosures.yaml): written beside the LOI by `generate(...,
# "loi")` in Ohio (R.C. 5301.95: required before a binding contract) and Texas (Occ. Code 1101.0045 / Prop. Code 5.0205).
# Kept out of DOC_TYPES so the NJ-shaped package, the cockpit gate table and `manage.py docs --type all` are unchanged.
STATE_DOC_TYPES = ("oh_disclosure", "tx_disclosure")
_DISCLOSURE_STATE = {"oh_disclosure": "OH", "tx_disclosure": "TX"}
NO_OFFER_VERDICTS = {"FRFPA_BLOCKED", "EQUITY_RESCUE_REFERRAL"}
DEAL_VERDICTS = {"STRONG", "WORKABLE", "WORKABLE_82_PCT_FLOOR", "TIGHT"}
LEAD_PAINT_YEAR = 1978
INTERNAL_MARK = "INTERNAL - NOT FOR DISTRIBUTION"
DRAFT_MARK = "DRAFT - ATTORNEY REVIEW"


class ContractBlocked(Exception):
    def __init__(self, doc_type: str, reasons: list[str]):
        self.doc_type, self.reasons = doc_type, reasons
        super().__init__(f"{doc_type}: " + "; ".join(reasons))


class StateBlocked(ContractBlocked, ValueError):
    """A blocked (IL / OK / SC) or unknown state: no offer document is generated (engine/state_rules.py, 2026-11-19).
    A ValueError carrying the reason, and still a ContractBlocked so callers that catch the latter keep working."""


def require_state(lead: Lead, doc_type: str = "loi") -> str:
    """The lead's state code, or StateBlocked (ValueError with the reason) when the desk may not deal there."""
    from core.states import lead_state
    from engine import state_rules
    st = lead_state(lead)
    ok, reason = state_rules.check_state(st)
    if not ok:
        raise StateBlocked(doc_type, [reason])
    ok, reason = state_rules.check_disclosure(st)
    if not ok:
        raise StateBlocked(doc_type, [reason])      # the state's required seller disclosure is unconfirmed: no paper
    return st


def assignment_refusal(state: str) -> str | None:
    """Why no assignment document may be drafted in this state, or None. Pennsylvania (and any profile with assignable
    false) never assigns a contract for a fee (Act 52 of 2024): the route is a direct purchase or a disclosed joint venture.
    A state whose profile makes the same-day double close the default (Texas) never gets an assignment either."""
    from core.states import assignable, name as state_name
    from engine import state_rules
    if not assignable(state):
        return (f"A {state_name(state)} contract is never assigned for a fee (the profile says assignable: false): buy "
                "directly in the operator's own name or a disclosed joint-venture entity (the JV agreement), one deed.")
    try:
        double = state_rules.profile(state).double_close_default
    except ValueError:
        double = False
    if double:
        return (f"{state_name(state)}: the safe structure is a same-day double close (profile double_close_default), so no "
                "assignment document is drafted. Take title for one closing and resell (manage.py structure <id>).")
    return None


@dataclass
class Gate:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    floor: float | None = None
    track: str | None = None


@dataclass
class Doc:
    doc_type: str
    title: str
    blocks: list[tuple[str, Any]]
    price: float | None = None
    watermark: str | None = DRAFT_MARK
    warnings: list[str] = field(default_factory=list)
    footer: bool = True                      # the small "<title> · page N" line (the Ohio statutory form has none: 12-pt bold only)


# -- facts ------------------------------------------------------------------------------------------
def _cfg() -> dict[str, Any]:
    return settings().get("contracts", {})


def buyer_entity() -> str:
    return f"{settings().operator.get('company_name')} and/or assigns"


def principal_name() -> str:
    """The operator as the buying principal (LOIs, 2026-11-18): their own name, else the company name."""
    op = settings().operator
    name, company = str(op.get("name") or "").strip(), str(op.get("company_name") or "").strip()
    # A sole investor whose "name" is a first name and whose company is the full name ("Maharsh" / "Maharsh Khatri")
    # signs with the fuller one: the LOIs and the JV agreement had printed just "Maharsh" (2026-11-18 dry run)
    if name and company and (name.lower() in company.lower() or company.lower() in name.lower()):
        return max((name, company), key=len)
    return name or company or "Buyer"


def deposit_for(price: float | None, override: float | None = None) -> float:
    """Tiered earnest money (operator 2026-11-18): $2,500 under $250,000, $5,000 up to $600,000, $10,000 above; an
    explicit override (or `contracts.earnest_money_override`) wins."""
    if override:
        return float(override)
    fixed = _cfg().get("earnest_money_override")
    if fixed:
        return float(fixed)
    v = float(price or 0)
    return 2500.0 if v < 250_000 else 5000.0 if v <= 600_000 else 10_000.0


def keeps_tenant(lead: Lead, f: dict[str, Any], keep_tenant: bool | None = None) -> bool:
    """Subject to the existing tenancy: said so explicitly, else a multi-unit house that isn't known to be vacant."""
    if keep_tenant is not None:
        return bool(keep_tenant)
    if str(lead.occupancy_status or "") in ("VACANT",):
        return False
    if (lead.property.raw_json or {}).get("delivered_vacant"):
        return False
    return int(f.get("units") or 1) > 1 or str(lead.occupancy_status or "") == "TENANT_OCCUPIED"


def possession_line(lead: Lead, f: dict[str, Any], keep_tenant: bool | None = None) -> str:
    if keeps_tenant(lead, f, keep_tenant):
        return ("Subject to existing tenancy (rent current and full tenant security deposit plus prorated rent "
                "transferred/credited to Buyer at closing)")
    return "Vacant at closing (as-is; Seller may leave unwanted personal items behind with no cleanout required)"


def two_option_house(session: Session | None, lead: Lead, intents: Any = ()) -> bool:
    """The priced e-mail on this house carries the "Two options" line (vacant at the offer, or the lease(s) in place for
    less: `reply_negotiator.tenant_option_line`), so the offer it states is the DELIVERED-VACANT price. The listing says
    tenants / rents, the agent said so (`intents`), or the reply being answered did. Never raises."""
    try:
        from sqlalchemy import select

        from db.models import InboundReply
        from engine import reply_negotiator as rn
        if session is None:
            from sqlalchemy.orm import object_session
            session = object_session(lead)
        if session is None:
            return False
        if rn.tenants_in_place(session, lead, set(intents or ())):
            return True
        rep = session.scalar(select(InboundReply).where(
            InboundReply.lead_id == lead.id, InboundReply.status.notin_(("bounce", "auto_reply")))
            .order_by(InboundReply.id.desc()).limit(1))
        return bool(rep is not None and "TENANTS" in (rep.intents_json or []))
    except Exception:                                    # noqa: BLE001 - nothing known about tenants: the old default
        return False


def is_short_sale(lead: Lead) -> bool:
    """A lender short sale (the payoff is above what the house brings, or the listing says so)."""
    p = lead.property
    v = p.current_valuation
    if v is not None and str(v.verdict or "").upper().startswith("SHORT_SALE"):
        return True
    try:
        from sqlalchemy.orm import object_session

        from engine.offer_math import listing_text
        text = listing_text(object_session(lead), lead) or ""
    except Exception:                                    # noqa: BLE001 - no listing text: not flagged
        text = ""
    return bool(re.search(r"\bshort[- ]sale\b", text, re.I))


def principal_disclosure(state: str, short_sale: bool, direct: str | None) -> str:
    """Who is buying (operator 2026-11-18). NJ / NY: a principal taking title directly or through a designated
    purchasing or joint-venture entity. A short sale: title in the name shown, and any transfer or payment disclosed
    to the lender (an arm's-length affidavit must be true; nothing is kept from the lender)."""
    if direct:
        return f"Buyer is {direct}, purchasing directly as a principal; this offer is not assignable."
    if short_sale:
        return ("Buyer is a real estate investor acting as a principal, not a licensed real estate broker or agent, and "
                "will take title in the name shown above. Any transfer of this offer or the contract, and any payment "
                "to anyone connected with this sale, will be disclosed to the Seller's lender as its short-sale approval "
                "requires.")
    when = "before attorney review ends" if state == "NJ" else "upon formal contract execution"
    return ("Buyer is a real estate investor acting as a principal — not a licensed real estate broker or agent — and "
            "takes title either directly or through a designated purchasing or joint-venture entity named "
            f"{when}. The price and terms to the Seller do not change.")


def seller_parties(lead: Lead) -> tuple[str, list[str], bool]:
    """(seller line, signature names, is_estate). Blank lines are fill-ins the attorney completes from the deed."""
    p = lead.property
    execs = [c for c in lead.contacts if c.contact_type == ContactType.HEIR_EXECUTOR and c.name]
    if execs:
        ex = execs[0]
        m = re.search(r"deceased:\s*([^;]+)", ex.notes or "")
        decedent = m.group(1).strip() if m else "________________"
        role = "Administrator" if "administrat" in (ex.notes or "").lower() else "Executor"
        return (f"{ex.name}, as {role} of the Estate of {decedent}", [f"{ex.name}, {role}"], True)
    owners = [c.name for c in lead.contacts if c.contact_type == ContactType.OWNER and c.name]
    names = owners or ([speaking_name(p.owner_name)] if p.owner_name else [])
    estate_signal = bool(p.is_estate_owned) or any(s.signal_type in (SignalType.ESTATE_OWNER, SignalType.PROBATE)
                                                    for s in p.active_signals)
    if estate_signal and names and not owners:
        return (f"The Estate of {names[0]}, by its court-appointed personal representative ________________",
                ["Personal representative of the Estate"], True)
    if not names:
        return ("________________________ (every owner on the deed)", ["Seller", "Seller"], bool(p.is_estate_owned))
    return (" and ".join(dict.fromkeys(names)), list(dict.fromkeys(names)), bool(p.is_estate_owned))


def property_legal(lead: Lead) -> dict[str, str]:
    p = lead.property
    from core.states import property_state
    return {"address": f"{(p.street_address or '').title()}, {(p.city or '').title() or (p.municipality or '').title()}, "
                       f"{property_state(p)} {p.zip_code or ''}".strip(),
            "municipality": (p.municipality or "").title(), "county": f"{p.county} County",
            "block": p.block or "____", "lot": p.lot or "____", "qual": p.qual or ""}


def default_price(lead: Lead) -> float | None:
    """The one firm number (engine/offer_math.py): the same figure the e-mail, the call script and the negotiator
    state. None when the numbers aren't certain enough to put in writing."""
    from sqlalchemy.orm import object_session

    from engine.offer_math import firm_offer, locked
    f = locked(lead, firm_offer(lead, object_session(lead)))
    return f.offer if f.priced else None


def end_buyer_price(lead: Lead) -> float | None:
    v = lead.property.current_valuation
    if v is None:
        return None
    a = v.assumptions_json or {}
    if v.verdict == "WORKABLE_82_PCT_FLOOR":
        return a.get("track_buyer_price")
    from engine.offer_math import fees
    # quant: the end buyer's max; else the walk-away plus our minimum fee (the same buyer max engine/offer_math.py uses)
    return (a.get("quant") or {}).get("buyer_max") or ((v.mao_aggressive + fees()[0]) if v.mao_aggressive else None)


def in_foreclosure(lead: Lead) -> bool:
    return any(s.signal_type in (SignalType.SHERIFF_SALE, SignalType.LIS_PENDENS) for s in lead.property.active_signals)


# -- compliance gate ---------------------------------------------------------------------------------
def contract_gate(lead: Lead, doc_type: str, price: float | None, explicit_price: bool = False, *,
                  disclosure_pending: bool = False) -> Gate:
    from engine.underwriter import frfpa_decision

    v = lead.property.current_valuation
    gate = Gate(True)
    from core.states import lead_state, name as state_name
    from engine import state_rules
    state_ok, state_why = state_rules.check_state(lead_state(lead))
    if not state_ok:
        return Gate(False, [state_why])          # 2026-11-19: blocked / unknown state: no document of any kind
    disc_ok, disc_why = state_rules.check_disclosure(lead_state(lead))
    if not disc_ok:
        return Gate(False, [disc_why])           # the state's seller disclosure is unconfirmed: no offer paper of any kind
    if doc_type in ("assignment", "jv", "deal_sheet"):
        # 2026-11-19 (M-P0-2 / M-P1-15): a document that markets the contract to a buyer for a fee is never drafted where
        # a fee for an equitable interest is licensed activity (Pennsylvania, Act 52 of 2024) or the profile makes the
        # double close the default
        refusal = assignment_refusal(lead_state(lead))
        if refusal:
            return Gate(False, [refusal])
    if doc_type in ("psa", "rider") and lead_state(lead) != "NJ":
        # the PSA draft and the Item 14 / Section 37 rider are New Jersey forms; a Pennsylvania agreement of sale and a
        # New York contract (drafted by the seller's attorney) come from the parties' attorneys
        return Gate(False, [f"The {doc_type.upper()} draft is a New Jersey form: in {state_name(lead_state(lead))} the "
                            "contract comes from the parties' attorneys (send the LOI)."])
    if doc_type in _DISCLOSURE_STATE and lead_state(lead) != _DISCLOSURE_STATE[doc_type]:
        return Gate(False, [f"The {doc_type} document is for a {state_name(_DISCLOSURE_STATE[doc_type])} house only."])
    if doc_type in ("loi", "psa", *STATE_DOC_TYPES):
        if v is None:
            return Gate(False, ["Underwrite the lead first (manage.py underwrite --lead <id>)."])
        decision = frfpa_decision(lead.property)
        gate.track = decision.track
        a = v.assumptions_json or {}
        fmv = a.get("frfpa_fmv") or v.as_is_value          # engine/underwriter.py frfpa_fmv(): the conservative FMV
        pct = float(settings().get("compliance", {}).get("frfpa_min_pct_fmv", 0.82))
        gate.floor = round(fmv * pct, -2) if fmv else None
        if v.verdict in NO_OFFER_VERDICTS:
            gate.allowed = False
            gate.reasons.append(f"Verdict {v.verdict}: no investor offer. Refer the owner to a listing agent / HUD "
                                "counselor (free referral only while unlicensed — N.J.S.A. 45:15-3).")
        if v.verdict == "PASS" and not explicit_price:
            gate.allowed = False
            gate.reasons.append("Verdict PASS: the numbers don't support an offer. Pass an explicit --price to override.")
        if price is None:
            gate.allowed = False
            gate.reasons.append("No offer price available.")
        if decision.applies:
            if price is not None and gate.floor and price < gate.floor:
                gate.allowed = False
                gate.reasons.append(f"{money(price)} is below the FRFPA floor of {money(gate.floor)} (82% of "
                                    f"{money(fmv)} fair market value). {decision.basis}")
            if doc_type == "psa":
                gate.allowed = False
                gate.reasons.append("FRFPA-covered (owner-occupied foreclosure): the purchase contract must be drafted "
                                    "by a NJ attorney with the statutory form — 14-pt bold notices, notarized, "
                                    "10-business-day cancellation, recorded within 10 business days. Send the LOI and "
                                    "the deal facts to the attorney instead.")
            gate.warnings.append("FRFPA applies: owner must receive at least 82% of FMV; closing at an attorney/title office.")
        elif decision.confidence == "presumed" and in_foreclosure(lead) and price is not None and gate.floor \
                and price < gate.floor and not lead.occupancy_confirmed_at:
            gate.allowed = False
            gate.reasons.append(f"Exemption is only presumed ({decision.basis}). Confirm who lives there on the call and "
                                f"record it on the lead before an offer below {money(gate.floor)} (82% of FMV).")
        for item in decision.verify_before_contract:
            gate.warnings.append(f"Verify: {item}")
        if doc_type in ("loi", "psa") and lead_state(lead) == "OH" and not disclosure_pending \
                and not ohio_disclosure_on_file(lead):
            # R.C. 5301.95(B): the separate written wholesaler disclosure comes before any binding contract; no Ohio
            # offer paper without it (2026-11-19). `generate(..., "loi")` writes it together with the LOI.
            gate.allowed = False
            gate.reasons.append("Ohio (R.C. 5301.95): the separate statutory wholesaler disclosure has not been generated for "
                                "this house. Generate it (generate 'loi' writes it with the offer; or 'oh_disclosure') "
                                "before any Ohio offer or contract.")
    if doc_type == "deal_sheet" and (v is None or v.verdict not in DEAL_VERDICTS):
        return Gate(False, [f"Verdict {v.verdict if v else 'none'}: no deal to show buyers."])
    if doc_type in ("assignment", "jv"):
        if not lead.contract_date:
            gate.allowed = False
            gate.reasons.append("Record the signed seller contract first (contract date + price on the lead).")
        elif not marketable(lead):
            gate.warnings.append(f"Seller attorney review ends {lead.attorney_review_ends or 'unknown'}: do not sign or "
                                 "market until it ends with no disapproval.")
    return gate


# -- document builders ------------------------------------------------------------------------------
ATTORNEY_REVIEW = [
    "**Study by Attorney.** The Buyer or the Seller may choose to have an attorney study this Agreement. If an attorney "
    "is consulted, the attorney must complete his or her review of the Agreement within a three-day period. This "
    "Agreement will be legally binding at the end of this three-day period unless an attorney for the Buyer or the "
    "Seller reviews and disapproves of the Agreement.",
    "**Counting the Time.** You count the three days from the date of delivery of the fully signed Agreement to the "
    "Buyer and the Seller. You do not count Saturdays, Sundays or legal holidays. The Buyer and the Seller may agree in "
    "writing to extend the three-day period for attorney review.",
    "**Notice of Disapproval.** If an attorney for the Buyer or the Seller reviews and disapproves of this Agreement, the "
    "attorney must notify the other party within the three-day period, by e-mail, fax, personal delivery or overnight "
    "mail with proof of delivery. Otherwise this Agreement will be legally binding as written.",
    "No deposit is due, no inspection or title charges are incurred and the Buyer will not market or assign this "
    "Agreement until the attorney-review period has ended without disapproval.",
]


def _facts_table(f: dict[str, Any]) -> list[list[str]]:
    return [["Address", f.get("address") or ""], ["Units", str(f.get("units") or "—")],
            ["Year built", str(f.get("year_built") or "—")], ["Living area", f"{f['sqft']:,} sq ft" if f.get("sqft") else "—"],
            ["Annual taxes", money(f.get("annual_taxes"))]]


def _net_on() -> bool:
    from engine.human_copy import net_to_seller_on
    return net_to_seller_on()


def _net_close(after: str) -> str:
    """'Within 21-30 days <after>, or on the Seller's preferred date': the same window as every priced e-mail."""
    from engine.human_copy import close_window
    return f"Within {close_window()} {after}, or on the Seller's preferred date"


def _net_rows() -> list[list[str]]:
    """The three reasons the offer nets the Seller more (operator 2026-11-17), on every LOI (NJ, PA, NY)."""
    if not _net_on():
        return []
    return [["Seller's net", "Buyer is an unrepresented principal, so no buyer-agent commission is requested from "
                             "Seller; truly as-is, with $0 inspection or repair credits, and Seller may leave unwanted "
                             "items behind; all cash, no mortgage or appraisal contingency"]]


def build_loi(lead: Lead, price: float, today: date | None = None, *, keep_tenant: bool | None = None,
              short_sale: bool | None = None, deposit: float | None = None) -> Doc:
    today = today or date.today()
    cfg = _cfg()
    f = lead_facts(lead)
    legal = property_legal(lead)
    seller, _, estate = seller_parties(lead)
    agent = next((c for c in lead.contacts if c.contact_type == ContactType.LISTING_AGENT and c.name), None)
    valid = today + timedelta(days=int(cfg.get("loi_valid_days", 5)))
    review_end = nj_business_days_after(today, 3)
    from sqlalchemy.orm import object_session

    from core.states import NEW_STATES
    from engine import deal_locks as dl
    state = require_state(lead)
    if state in NEW_STATES:
        return _build_loi_profile(lead, price, today, state, keep_tenant=keep_tenant, short_sale=short_sale,
                                  deposit=deposit)
    if state != "NJ":
        return _build_loi_state(lead, price, today, state, keep_tenant=keep_tenant, short_sale=short_sale,
                                deposit=deposit)
    direct = dl.direct_buyer(object_session(lead), lead.id)          # the money partner buys directly (no assignment)
    ss = is_short_sale(lead) if short_sale is None else short_sale
    buyer = direct or principal_name()
    from_line = (f"From: {direct} (\"Buyer\")" if direct else
                 f"From: {principal_name()} (\"Buyer\")" if ss else
                 f"From: {principal_name()} (or designated purchasing entity, \"Buyer\")")
    signer = direct or f"{principal_name()}, Principal"
    assign_line = principal_disclosure("NJ", ss, direct)
    blocks: list[tuple[str, Any]] = [
        ("h1", "Letter of Intent to Purchase Real Estate"),
        ("p", f"Date: {today:%B %d, %Y}"),
        ("p", f"To: {seller}" + (f", c/o {agent.name}{' — ' + agent.company if agent.company else ''} (listing agent)"
                                 if agent else "")),
        ("p", from_line),
        ("p", f"Re: {legal['address']} — Block {legal['block']}, Lot {legal['lot']}"
              f"{', Qual. ' + legal['qual'] if legal['qual'] else ''}, {legal['municipality']}, {legal['county']}"),
        ("p", "This letter states the main terms on which Buyer proposes to purchase the property. It is **not a binding "
              "contract**: neither party is bound until a written purchase agreement is signed by everyone on title and "
              "the three-business-day attorney-review period has ended without disapproval."),
        ("table", [["Term", "Proposal"],
                   ["Purchase price", money(price)],
                   ["Payment", "All cash at closing; no mortgage or appraisal contingency"],
                   ["Condition", "As-is, where-is; Seller makes no repairs; Buyer may remove left-behind items"],
                   ["Deposit", f"{money(deposit_for(price, deposit))}, held in escrow by the closing title company/"
                               "attorney, paid after attorney review ends"],
                   ["Inspection", f"{cfg.get('inspection_business_days', 10)} business days after attorney review; "
                                  "Buyer may cancel during that time and the deposit is returned"],
                   ["Closing", (f"{_net_close('after attorney review')}, at a New Jersey "
                                if _net_on() else f"On or before {cfg.get('closing_days', 30)} days after attorney "
                                                  "review, at a New Jersey ")
                               + "title company or attorney's office; Seller's liens paid from the proceeds"],
                   ["Possession", possession_line(lead, f, keep_tenant)],
                   ["Title", "Marketable and insurable title by bargain-and-sale deed with covenants"],
                   ["Closing costs", "Each party pays its customary costs; Seller pays the NJ Realty Transfer Fee"],
                   *_net_rows()]),
        ("h2", "Disclosures"),
        ("ul", [assign_line + " Buyer does not represent the Seller.",
                "The Seller is encouraged to have a New Jersey attorney review the purchase agreement before it becomes "
                "binding. There is no obligation and no pressure to accept.",
                f"If delivered and signed today, attorney review would end on {review_end:%A, %B %d}."]),
    ]
    if estate:
        blocks.append(("p", "Estate sale: the purchase agreement is signed by the court-appointed executor/administrator "
                            "(Letters from the County Surrogate). Any NJ inheritance-tax waiver needed to release the "
                            "State's lien is delivered at closing; Buyer will work to the estate attorney's timeline."))
    if in_foreclosure(lead):
        blocks.append(("p", "The property is the subject of a foreclosure action. The mortgage and any other liens are paid "
                            "from the sale proceeds at closing. Buyer is not offering to stop, delay or negotiate the "
                            "foreclosure and is not acting as the Seller's advisor; free counseling is available from "
                            "HUD-approved counselors (1-800-569-4287) and Legal Services of New Jersey (1-888-576-5529)."))
    from engine.underwriter import frfpa_decision
    if frfpa_decision(lead.property).applies:
        blocks.append(("p", "**If this is your home (your principal residence):** New Jersey's Foreclosure Rescue Fraud "
                            "Prevention Act applies. The purchase contract will be prepared by an attorney in the form the "
                            "Act requires, you will have 10 business days after signing to cancel it, the price will be at "
                            "least 82% of the property's fair market value, and closing takes place at an attorney's or "
                            "title company's office."))
    blocks += [("p", f"This proposal expires at 5:00 p.m. on {valid:%B %d, %Y} unless accepted in writing."),
               ("sig", [signer, "Seller (acknowledging receipt; not binding)"])]
    return Doc("loi", "Letter of Intent", blocks, price=price)


def _build_loi_profile(lead: Lead, price: float, today: date, state: str, *, keep_tenant: bool | None = None,
                       short_sale: bool | None = None, deposit: float | None = None) -> Doc:
    """The LOI for FL / TX / GA / OH / IN (2026-11-19 national fast-close engine; config/state_profiles.yaml).

    No attorney-review language (the profile says none exists); a short inspection (7-10 days) with the deposit fully
    refunded if the Buyer cancels inside it; a fast close at a title company (a closing attorney in Georgia); the Buyer is
    the operator or its designated purchasing entity (the 2026-11-18 principal wording, so no "and/or assigns"); Texas adds
    the equitable-interest disclosure sentence. One page like every LOI."""
    from sqlalchemy.orm import object_session

    from engine import deal_locks as dl
    from engine import state_rules
    prof = state_rules.profile(state)
    cfg = _cfg()
    f = lead_facts(lead)
    legal = property_legal(lead)
    seller, _, estate = seller_parties(lead)
    agent = next((c for c in lead.contacts if c.contact_type == ContactType.LISTING_AGENT and c.name), None)
    valid = today + timedelta(days=int(cfg.get("loi_valid_days", 5)))
    direct = dl.direct_buyer(object_session(lead), lead.id)
    em = money(deposit_for(price, deposit))
    ss = is_short_sale(lead) if short_sale is None else short_sale
    days = prof.inspection_days
    closer = "a Georgia closing attorney" if state == "GA" else f"a {prof.name} title company"
    window = f"{prof.close_days_min}-{prof.close_days_max} days"
    from_line = (f"From: {direct} (\"Buyer\")" if direct else
                 f"From: {principal_name()} (\"Buyer\")" if ss else
                 f"From: {principal_name()} (or designated purchasing entity, \"Buyer\")")
    assign_line = principal_disclosure(state, ss, direct)
    disclosures = ["Buyer is a real estate investor acting as a principal — **not a licensed real estate broker or agent** "
                   "— and does not represent the Seller.", assign_line]
    state_line = state_rules.disclosure_line(state, executed=state_rules.acquisition_executed(lead))   # TX: pre-contract wording unless a contract is executed
    if state_line:
        disclosures.append(state_line)
    if state in STATUTORY_REFERENCE:
        disclosures.append(STATUTORY_REFERENCE[state])
    disclosures.append("The Seller is free to consult an attorney or other advisor of its choice before signing. There is "
                       "no obligation and no pressure to accept.")
    rows = [["Deposit", f"{em}, held in escrow by {closer}, fully refundable if Buyer cancels during the inspection period"],
            ["Inspection", f"{days} days from the effective date of the contract. Buyer may inspect and terminate for any "
                           "reason in that time with a full refund of the deposit"],
            ["Contract", f"Written on the {prof.contract_type}"],
            ["Closing", (_net_close("after the effective date of the contract") if _net_on() else
                         f"Within {window} after the effective date of the contract, or on the Seller's preferred date")
                        + f", at {closer}; Seller's liens paid from the proceeds"],
            ["Closing costs", f"Each party pays its customary {prof.name} closing costs; Seller pays the transfer taxes and "
                              "fees the state imposes on the seller"]]
    blocks: list[tuple[str, Any]] = [
        ("h1", "Letter of Intent to Purchase Real Estate"),
        ("p", f"Date: {today:%B %d, %Y}"),
        ("p", f"To: {seller}" + (f", c/o {agent.name}{' — ' + agent.company if agent.company else ''} (listing agent)"
                                 if agent else "")),
        ("p", from_line),
        ("p", f"Re: {legal['address']}" + (f", {legal['county']}" if legal.get("county") else "")),
        ("p", "This letter states the main terms on which Buyer proposes to purchase the property. It is **not a binding "
              "contract**: neither party is bound until a written contract is signed by everyone on title."),
        ("table", [["Term", "Proposal"],
                   ["Purchase price", money(price)],
                   ["Payment", "All cash at closing; no mortgage or appraisal contingency"],
                   ["Condition", "As-is, where-is; Seller makes no repairs; Buyer may remove left-behind items"],
                   *rows,
                   ["Possession", possession_line(lead, f, keep_tenant)],
                   ["Title", f"Marketable and insurable title, insured by a {prof.name} title insurer"],
                   *_net_rows()]),
        ("h2", "Disclosures"),
        ("ul", disclosures),
    ]
    if estate:
        blocks.append(("p", "Estate sale: the agreement is signed by the court-appointed personal representative (Letters "
                            "Testamentary or of Administration); any estate clearance is delivered at closing, and Buyer "
                            "will work to the estate's timeline."))
    if in_foreclosure(lead):
        blocks.append(("p", "The property is the subject of a foreclosure action. The mortgage and any other liens are paid "
                            "from the sale proceeds at closing. Buyer is not offering to stop, delay or negotiate the "
                            "foreclosure and is not acting as the Seller's advisor; free counseling is available from "
                            "HUD-approved housing counselors (1-800-569-4287)."))
    blocks += [("p", f"This proposal expires at 5:00 p.m. on {valid:%B %d, %Y} unless accepted in writing."),
               ("sig", [direct or f"{principal_name()}, Principal", "Seller (acknowledging receipt; not binding)"])]
    return Doc("loi", "Letter of Intent", blocks, price=price)


def _build_loi_state(lead: Lead, price: float, today: date, state: str, *, keep_tenant: bool | None = None,
                     short_sale: bool | None = None, deposit: float | None = None) -> Doc:
    """The LOI for a Pennsylvania or New York house (2026-11-15 tri-state expansion; core/states.py).

    PA: a 10-business-day inspection and due-diligence contingency with full termination and deposit refund; the buyer
    purchases directly (its own name or a disclosed joint-venture entity it is a member of): never assigned, since Act
    52 of 2024 makes wholesaling an equitable interest a licensed activity; transfer tax split as customary.
    NY: subject to a formal contract drafted by the Seller's attorney and reviewed / approved by the Buyer's attorney,
    and a 10-business-day physical inspection before contract execution; the seller pays the NY transfer tax."""
    from sqlalchemy.orm import object_session

    from core.states import name as state_name
    from engine import deal_locks as dl
    cfg = _cfg()
    f = lead_facts(lead)
    legal = property_legal(lead)
    seller, _, estate = seller_parties(lead)
    agent = next((c for c in lead.contacts if c.contact_type == ContactType.LISTING_AGENT and c.name), None)
    valid = today + timedelta(days=int(cfg.get("loi_valid_days", 5)))
    session = object_session(lead)
    direct = dl.direct_buyer(session, lead.id)
    company = str(settings().operator.get("company_name") or "Buyer")
    em = money(deposit_for(price, deposit))
    ss = is_short_sale(lead) if short_sale is None else short_sale
    days = int(cfg.get("inspection_business_days", 10))
    closing_days = int(cfg.get("closing_days", 30))
    place = state_name(state)
    if state == "PA":
        buyer = direct or principal_name()
        opening = ("This letter states the main terms on which Buyer proposes to purchase the property. It is **not a "
                   "binding contract**: neither party is bound until a written agreement of sale is signed by everyone on "
                   "title.")
        rows = [["Deposit", f"{em}, held in escrow by the settlement/title company, fully refundable during the "
                            "due-diligence period"],
                ["Inspection & due diligence", f"{days} business days after the agreement of sale is signed. Buyer may "
                                               "inspect, review title and terminate for any reason in that time with a "
                                               "full refund of the deposit"],
                ["Closing", (_net_close("after the due-diligence period") if _net_on() else
                             f"On or before {closing_days} days after the due-diligence period")
                            + ", at a Pennsylvania title / settlement company; Seller's liens paid from the proceeds"],
                ["Closing costs", "Realty transfer tax (state and local) split equally between Buyer and Seller as "
                                  "customary; each party pays its other customary costs"],
                ["Structure", "Direct purchase as principal: one deed and one transfer tax, no assignment"]]
        assign_line = (f"Buyer is {direct}, purchasing directly; this offer and the agreement of sale are not assignable."
                       if direct else
                       f"Buyer ({principal_name()}) purchases directly as a principal and takes title at closing, in its own name "
                       "or through a single-purpose joint-venture entity in which Buyer is a member, named before the "
                       "agreement of sale is signed. This offer and the agreement of sale are not assigned or sold to "
                       "anyone for a fee.")
        attorney = ("The Seller is encouraged to have a Pennsylvania attorney review the agreement of sale before signing. "
                    "There is no obligation and no pressure to accept.")
    else:                                                       # NY
        buyer = direct or principal_name()
        opening = ("This letter states the main terms on which Buyer proposes to purchase the property. It is **not a "
                   "binding contract**. This offer is subject to a formal contract of sale drafted by the Seller's "
                   "attorney and reviewed and approved by the Buyer's attorney, and to a "
                   f"{days}-business-day physical inspection of the property prior to contract execution.")
        rows = [["Deposit", f"{em} on signing the formal contract of sale following the inspection period, held in "
                            "escrow by the Seller's attorney"],
                ["Inspection", f"{days} business days of physical inspection before the contract of sale is signed; "
                               "Buyer may withdraw this offer during that time"],
                ["Contract", "Drafted by the Seller's attorney; reviewed and approved by the Buyer's attorney"],
                ["Closing", (_net_close("after the contract of sale is signed") if _net_on() else
                             f"On or before {closing_days} days after the contract of sale is signed")
                            + ", at a New York title closing; Seller's liens paid from the proceeds"],
                ["Closing costs", "Seller pays the New York State real estate transfer tax and any city transfer tax; "
                                  "each party pays its own attorney and other customary costs"]]
        assign_line = principal_disclosure("NY", ss, direct)
        attorney = ("The Seller's attorney drafts the contract of sale and represents the Seller; there is no obligation "
                    "and no pressure to accept.")
    blocks: list[tuple[str, Any]] = [
        ("h1", "Letter of Intent to Purchase Real Estate"),
        ("p", f"Date: {today:%B %d, %Y}"),
        ("p", f"To: {seller}" + (f", c/o {agent.name}{' — ' + agent.company if agent.company else ''} (listing agent)"
                                 if agent else "")),
        ("p", f"From: {buyer} (\"Buyer\")" if (direct or state == "PA" or ss) else
              f"From: {principal_name()} (or designated purchasing entity, \"Buyer\")"),
        ("p", f"Re: {legal['address']}" + (f", {legal['county']}" if legal.get("county") else "")),
        ("p", opening),
        ("table", [["Term", "Proposal"],
                   ["Purchase price", money(price)],
                   ["Payment", "All cash at closing; no mortgage or appraisal contingency"],
                   ["Condition", "As-is, where-is; Seller makes no repairs; Buyer may remove left-behind items"],
                   *rows,
                   ["Possession", possession_line(lead, f, keep_tenant)],
                   ["Title", f"Marketable and insurable title, insured by a {place} title insurer"],
                   *_net_rows()]),
        ("h2", "Disclosures"),
        ("ul", (["Buyer is a real estate investor acting as a principal — **not a licensed real estate broker or "
                 "agent** — and does not represent the Seller.", assign_line] if state == "PA" else
                [assign_line + " Buyer does not represent the Seller."]) + [attorney]),
    ]
    if estate:
        blocks.append(("p", "Estate sale: the agreement is signed by the court-appointed personal representative (Letters "
                            "Testamentary or of Administration); any estate or inheritance-tax clearance is delivered at "
                            "closing, and Buyer will work to the estate attorney's timeline."))
    if in_foreclosure(lead):
        rule = ("New York's Home Equity Theft Prevention Act (Real Property Law 265-a) protects owner-occupants: the "
                "contract will be prepared by an attorney in the form the Act requires, with its notice and cancellation "
                "rights. " if state == "NY" else "")
        blocks.append(("p", "The property is the subject of a foreclosure action. The mortgage and any other liens are paid "
                            "from the sale proceeds at closing. " + rule + "Buyer is not offering to stop, delay or "
                            "negotiate the foreclosure and is not acting as the Seller's advisor; free counseling is "
                            "available from HUD-approved housing counselors (1-800-569-4287)."))
    blocks += [("p", f"This proposal expires at 5:00 p.m. on {valid:%B %d, %Y} unless accepted in writing."),
               ("sig", [direct or f"{principal_name()}, Principal", "Seller (acknowledging receipt; not binding)"])]
    return Doc("loi", "Letter of Intent", blocks, price=price)


# -- verbatim statutory disclosures (Ohio R.C. 5301.95; Texas Occ. Code 1101.0045 / Prop. Code 5.0205) ----------------
# One sentence in the LOI that the separate document goes with it. Ohio's second sentence is R.C. 5301.95(B)(2) restated.
STATUTORY_REFERENCE = {
    "OH": "The separate written Ohio wholesaler disclosure required by R.C. 5301.95 accompanies this letter. No binding "
          "contract will be entered into until Buyer and the record owner have both signed and dated it.",
    "TX": "The Texas equitable-interest disclosure (Occupations Code 1101.0045; Property Code 5.0205) accompanies this "
          "letter as a separate document.",
}


def ohio_disclosure_on_file(lead: Lead) -> bool:
    """The separate Ohio statutory disclosure was generated for this lead (a generated_documents row)."""
    from sqlalchemy import select
    from sqlalchemy.orm import object_session
    session = object_session(lead)
    if session is None or lead.id is None:
        return False
    return session.scalar(select(GeneratedDocument.id).where(GeneratedDocument.lead_id == lead.id,
                                                             GeneratedDocument.doc_type == "oh_disclosure").limit(1)) is not None


def build_oh_disclosure(lead: Lead, today: date | None = None) -> Doc:
    """The standalone one-page Ohio wholesaler disclosure (R.C. 5301.95(B)(1)): a separate document, everything in 12-point
    boldface, the statute's verbatim form text, and the statute's own two signature / date lines (record owner, then
    wholesaler). Only identification blocks (title, property, record owner, wholesaler, date) are ours; nothing else is added.
    A draft until an Ohio attorney confirms the text (the watermark stays)."""
    from engine import state_rules
    require_state(lead, "oh_disclosure")
    disc = state_rules.statutory_disclosure("OH")
    if disc is None:                                    # require_state refused already; belt and braces
        raise StateBlocked("oh_disclosure", [state_rules.check_disclosure("OH")[1]])
    today = today or date.today()
    legal = property_legal(lead)
    seller, _, _ = seller_parties(lead)
    form = disc.text
    sig = list(disc.signature_lines)
    body = form[: len(form) - len(" ".join(sig))].rstrip()          # the form up to "signing and dating below:"
    blocks: list[tuple[str, Any]] = [
        ("h1", disc.title),
        ("bold12", [f"Property: {legal['address']}", f"Record owner: {seller}",
                    f"Wholesaler: {principal_name()}", f"Date presented: {today:%B %d, %Y}"]),
        ("bold12", [body]),
        ("bold12", sig),
    ]
    return Doc("oh_disclosure", disc.title, blocks, price=None, footer=False)


def build_tx_disclosure(lead: Lead, today: date | None = None) -> Doc:
    """The Texas equitable-interest disclosure document: the operator's written statement of the nature of its interest
    (the same sentence the LOI carries) and, verbatim, Occupations Code 1101.0045 and Property Code 5.0205 as enacted by
    S.B. 1577. The statutes prescribe no form, type size or signature, so none is invented. A draft until a Texas attorney
    confirms it."""
    from engine import state_rules
    require_state(lead, "tx_disclosure")
    disc = state_rules.statutory_disclosure("TX")
    if disc is None:
        raise StateBlocked("tx_disclosure", [state_rules.check_disclosure("TX")[1]])
    today = today or date.today()
    legal = property_legal(lead)
    seller, _, _ = seller_parties(lead)
    blocks: list[tuple[str, Any]] = [
        ("h1", disc.title),
        ("p", f"Date: {today:%B %d, %Y}"),
        ("p", f"Property: {legal['address']}"),
        ("p", f"Owner: {seller}"),
        ("p", f"Buyer: {principal_name()}"),
        ("h2", "Buyer's written disclosure"),
        ("p", state_rules.tx_equitable_line(state_rules.acquisition_executed(lead))),
        ("h2", "The statutes, verbatim"),
    ]
    for citation, text in disc.sections:
        blocks += [("p", f"**{citation}**"), ("p", text)]
    blocks.append(("p", f"Statute text as enacted by {disc.enacted_by}, effective {disc.effective}."))
    return Doc("tx_disclosure", disc.title, blocks, price=None)


def build_state_disclosure(lead: Lead, doc_type: str, today: date | None = None) -> Doc:
    if doc_type == "oh_disclosure":
        return build_oh_disclosure(lead, today)
    if doc_type == "tx_disclosure":
        return build_tx_disclosure(lead, today)
    raise ValueError(f"not a statutory disclosure document: {doc_type!r}")


def build_psa(lead: Lead, price: float, today: date | None = None) -> Doc:
    require_state(lead, "psa")
    today = today or date.today()
    cfg = _cfg()
    f = lead_facts(lead)
    legal = property_legal(lead)
    seller, signers, estate = seller_parties(lead)
    occ = lead.occupancy_status or "UNKNOWN"
    tenants = occ == "TENANT_OCCUPIED" or (f.get("units") or 1) > 1
    em = deposit_for(price)
    clauses: list[tuple[str, str]] = [
        ("Parties", f"**Seller:** {seller}. **Buyer:** {buyer_entity()}."),
        ("Property", f"{legal['address']}, known as Block {legal['block']}, Lot {legal['lot']}"
                     f"{', Qualifier ' + legal['qual'] if legal['qual'] else ''} on the tax map of {legal['municipality']}, "
                     f"{legal['county']}, New Jersey, with all buildings, fixtures and improvements (the \"Property\")."),
        ("Purchase Price", f"**{money(price)}**, payable: (a) deposit of {money(em)} within 3 business days after the "
                           "attorney-review period ends, held in escrow by the closing title company or Buyer's attorney; "
                           "(b) the balance at closing by wire transfer or certified funds, subject to adjustments."),
        ("Attorney Review", " ".join(ATTORNEY_REVIEW)),
        ("Investor Disclosure and Assignment",
         "Seller acknowledges that Buyer is a real estate investor acting as a principal, is not a licensed real estate "
         "broker or salesperson, and does not represent Seller. Buyer may assign this Agreement, in whole or in part, "
         "without Seller's consent, and may be paid by the assignee for doing so. An assignment does not change the price "
         "or terms to Seller, and Buyer remains liable until closing. Seller has had the opportunity to consult an "
         "attorney of Seller's choosing and is not relying on any statement by Buyer that is not in this Agreement."),
        ("Inspection", f"For {cfg.get('inspection_business_days', 10)} business days after attorney review ends, Buyer and its "
                       "contractors, lenders and assignees may inspect the Property on reasonable notice. Buyer may cancel "
                       "this Agreement by written notice within that period for any reason, and the deposit is returned."),
        ("Condition", "Buyer is purchasing the Property AS-IS, WHERE-IS, with no repairs by Seller. Seller will disclose in "
                      "writing any known material defects, including underground storage tanks, water intrusion, open "
                      "permits and code violations, and will not remove fixtures."),
        ("Title", "Seller will convey marketable title, insurable at regular rates by a reputable title insurer licensed in "
                  "New Jersey, by a Bargain and Sale Deed with Covenants as to Grantor's Acts, free of all mortgages, "
                  "judgments, liens, tax sale certificates and municipal charges, which are paid from the proceeds at "
                  "closing. If Seller cannot deliver such title, Buyer may accept title as it is or cancel and receive the "
                  "deposit back."),
        ("Possession", ("Seller delivers possession at closing subject only to the existing tenancies listed on a rent "
                        "roll Seller certifies; Seller assigns the leases and transfers tenant security deposits with "
                        "interest under the Rent Security Deposit Act (N.J.S.A. 46:8-19 et seq.), with notice to tenants. "
                        "Buyer acknowledges the NJ Anti-Eviction Act (N.J.S.A. 2A:18-61.1).") if tenants else
                       ("Seller delivers vacant possession, broom-clean, with all keys at closing. Personal property left "
                        "after closing is deemed abandoned to Buyer.")),
        ("Closing", f"On or before {cfg.get('closing_days', 30)} days after attorney review ends, at the offices of the title "
                    f"company or attorney Buyer designates{(' (' + cfg['title_company'] + ')') if cfg.get('title_company') else ''}"
                    ". Taxes, water/sewer and rents are adjusted as of the closing date."),
        ("Transfer Fees and Taxes", "Seller pays the New Jersey Realty Transfer Fee (N.J.S.A. 46:15-7 et seq.), including any "
                                    "additional fee on consideration over $1,000,000 as currently allocated by statute. A "
                                    "non-resident Seller's estimated NJ Gross Income Tax payment (GIT/REP forms) is "
                                    "collected at closing unless an exemption applies."),
        ("Certificates", "Any municipal certificate of occupancy/resale inspection and the smoke detector, carbon monoxide "
                         "alarm and portable fire extinguisher certificate (N.J.A.C. 5:70-2.3) required for the transfer are "
                         "obtained by Buyer at Buyer's cost where the municipality permits a buyer to assume them; otherwise "
                         "by Seller."),
        ("Flood Disclosure", "Before this Agreement becomes binding Seller will deliver the flood-risk disclosure required "
                             "of New Jersey sellers (P.L.2023, c.93): whether the Property is in a FEMA special flood hazard "
                             "or moderate-risk area and any known flood damage, insurance claims or federal flood "
                             "assistance."),
        ("Risk of Loss", "Risk of loss by fire or casualty stays with Seller until closing. If the Property is materially "
                         "damaged, Buyer may cancel and receive the deposit back or close and receive the insurance "
                         "proceeds."),
        ("Default", "If Buyer defaults after attorney review and inspection, Seller's sole remedy is to keep the deposit as "
                    "liquidated damages. If Seller defaults, Buyer may seek specific performance or the return of the "
                    "deposit and its title and inspection costs."),
        ("Occupancy Representation", {
            "VACANT": "Seller represents that the Property is vacant and is not Seller's principal residence.",
            "TENANT_OCCUPIED": "Seller represents that the Property is occupied only by tenants and is not Seller's "
                               "principal residence.",
        }.get(occ, "Seller represents that the Property is not the principal residence of Seller or any heir or family "
                   "member of Seller. (If it is, this form must not be used — see the attorney's note below.)")),
        ("Entire Agreement; Notices", "This Agreement is the entire agreement and may be changed only in a writing signed "
                                      "by both parties. Notices go to the addresses below by e-mail with confirmation, "
                                      "overnight courier or personal delivery. New Jersey law governs."),
    ]
    if f.get("year_built") is None or f["year_built"] < LEAD_PAINT_YEAR:
        clauses.insert(7, ("Lead-Based Paint", "The Property was or may have been built before 1978. Seller will deliver the "
                                               "federal Lead Warning Statement and Disclosure (42 U.S.C. 4852d; 40 CFR 745), "
                                               "any known reports, and the EPA pamphlet \"Protect Your Family From Lead in "
                                               "Your Home\". Buyer has the 10-day opportunity to inspect for lead-based "
                                               "paint, which Buyer may waive in writing."))
    if estate:
        clauses.insert(2, ("Estate", "Seller signs as the personal representative appointed by the County Surrogate and "
                                     "will deliver the Letters, any required consent of heirs, and any New Jersey "
                                     "inheritance-tax waiver (Form 0-1 / L-9) needed to release the State's lien."))
    if in_foreclosure(lead):
        clauses.insert(4, ("Foreclosure", f"The Property is the subject of a foreclosure action"
                                          f"{' (Docket ' + f['docket'] + ')' if f.get('docket') else ''}. The mortgage and "
                                          "all related charges are paid in full from the proceeds at closing. Buyer is not "
                                          "providing any service to stop, delay or settle the foreclosure, is not "
                                          "negotiating with any lender for Seller, and is not Seller's advisor."))
    blocks: list[tuple[str, Any]] = [
        ("h1", "Agreement of Sale — Residential Real Estate (New Jersey)"),
        ("note", "DRAFT for review by a New Jersey real estate attorney before use. Do not use this form for an "
                 "owner-occupied home in foreclosure (FRFPA) — that contract must be attorney-drafted."),
        ("p", f"Prepared {today:%B %d, %Y}."),
        ("clauses", clauses),
        ("sig", [*signers, buyer_entity()]),
        ("p", "Date the fully signed Agreement was delivered to both parties (day 0 of attorney review): ____________"),
    ]
    return Doc("psa", "Agreement of Sale (Draft)", blocks, price=price)


def build_assignment(lead: Lead, buyer: CashBuyer | None, assignee_price: float | None,
                     today: date | None = None) -> Doc:
    st = require_state(lead, "assignment")
    refusal = assignment_refusal(st)
    if refusal:
        raise StateBlocked("assignment", [refusal])
    from engine.deal_structure import correa_acknowledgment
    today = today or date.today()
    cfg = _cfg()
    legal = property_legal(lead)
    seller, _, _ = seller_parties(lead)
    contract_price = lead.offer_amount or default_price(lead) or 0
    total = assignee_price or end_buyer_price(lead) or contract_price
    fee = max(0.0, total - contract_price)
    assignee = (buyer_display_name(buyer) or buyer.entity_name) if buyer else "________________________"
    blocks: list[tuple[str, Any]] = [
        ("h1", "Assignment of Agreement of Sale"),
        ("note", "DRAFT for attorney review. Sign only after the seller contract's attorney-review period has ended "
                 "without disapproval."),
        ("clauses", [
            ("Parties", f"**Assignor:** {settings().operator.get('company_name')}. **Assignee:** {assignee}."),
            ("Underlying Agreement", f"Agreement of Sale dated {lead.contract_date or '__________'} between {seller} "
                                     f"(Seller) and Assignor (Buyer) for {legal['address']} (Block {legal['block']}, "
                                     f"Lot {legal['lot']}, {legal['municipality']}) at a price of {money(contract_price)}."),
            ("Assignment", "Assignor assigns all of its rights under the Underlying Agreement to Assignee, and Assignee "
                           "assumes and agrees to perform all of Buyer's obligations, including paying the purchase "
                           "price and closing on time."),
            ("Assignment Fee", f"Assignee pays Assignor an assignment fee of **{money(fee)}** at closing, shown on the "
                               "closing disclosure / settlement statement. Assignee's total cost is "
                               f"{money(contract_price + fee)} plus Assignee's closing costs."),
            ("Deposit", f"Assignee deposits {money(cfg.get('assignee_deposit', 5000))} with the closing title company within "
                        "1 business day after attorney review ends. It is credited to Assignee at closing and is "
                        "non-refundable except for Seller default or Assignor's inability to assign."),
            ("As-Is; Own Diligence", "Assignee relies on its own inspection, valuation and title review. Assignor makes no "
                                     "representation about value, after-repair value, rents or condition; any figures "
                                     "provided are estimates."),
            ("Disclosure", "Assignor is a real estate investor acting as a principal, not a licensed real estate broker, and "
                           "is assigning its contractual interest — not brokering the Property."),
            correa_acknowledgment(lead),
            ("Attorney Review", " ".join(ATTORNEY_REVIEW[:3])),
        ]),
        ("sig", [settings().operator.get("company_name"), assignee]),
    ]
    return Doc("assignment", "Assignment of Contract", blocks, price=total)


def build_jv(lead: Lead, partner: str | None = None, split_pct: float | None = None) -> Doc:
    st = require_state(lead, "jv")
    refusal = assignment_refusal(st)
    if refusal:
        raise StateBlocked("jv", [refusal])      # a marketing-for-a-fee JV: never where that fee is licensed activity
    split = float(split_pct if split_pct is not None else _cfg().get("jv_split_pct", 50))
    legal = property_legal(lead)
    partner = partner or "________________________"
    blocks: list[tuple[str, Any]] = [
        ("h1", "Joint Venture Agreement — Single Property"),
        ("note", "DRAFT for attorney review. Both parties are principals in the contract interest; neither is paid for "
                 "referring a buyer or seller (unlicensed referral fees are prohibited, N.J.S.A. 45:15-3)."),
        ("clauses", [
            ("Parties", f"{settings().operator.get('company_name')} (\"Contract Holder\") and {partner} (\"Partner\")."),
            ("Purpose", f"To jointly market and assign, or purchase and resell, the Contract Holder's equitable interest "
                        f"under its Agreement of Sale for {legal['address']} (Block {legal['block']}, Lot {legal['lot']}), "
                        "and for no other purpose."),
            ("Contributions", "Contract Holder contributes the Agreement of Sale and seller relationship; Partner contributes "
                              "marketing to its buyers and transaction coordination. Each pays its own expenses unless "
                              "agreed in writing."),
            ("Profit Split", f"Net profit (assignment fee or resale profit less agreed shared costs) is split "
                             f"{100 - split:.0f}% to Contract Holder and {split:.0f}% to Partner, paid directly by the "
                             "closing title company on the settlement statement."),
            ("Marketing Rules", "Neither party markets the Property before the seller contract's attorney review has ended. "
                                "All marketing describes an assignment of contract by investors acting as principals, is "
                                "truthful, and never states the parties own the Property."),
            ("Non-Circumvention", "Neither party will contact the other's seller or buyer to close this Property without "
                                  "the other, for 12 months."),
            ("Term", "Ends at closing and distribution, or if the Agreement of Sale is cancelled."),
            ("No Partnership Beyond This Deal", "This is a single-purpose venture; neither party may bind the other except "
                                                "as stated here. New Jersey law governs."),
        ]),
        ("sig", [settings().operator.get("company_name"), partner]),
    ]
    return Doc("jv", "JV Agreement", blocks)


def build_deal_sheet(lead: Lead, today: date | None = None) -> Doc:
    st = require_state(lead, "deal_sheet")
    refusal = assignment_refusal(st)
    if refusal:
        raise StateBlocked("deal_sheet", [refusal])      # no buyer-marketing sheet where an assignment fee is licensed activity
    today = today or date.today()
    f = lead_facts(lead)
    v = lead.property.current_valuation
    a = (v.assumptions_json or {}) if v else {}
    price = end_buyer_price(lead)
    arv, repairs = f.get("arv"), f.get("repairs")
    profit = (arv - price - repairs - 0.10 * arv) if arv and price and repairs is not None else None
    comps = sorted((v.comps_json or []) if v else [], key=lambda c: c.get("distance_mi") or 9)[:5]
    blocks: list[tuple[str, Any]] = [
        ("h1", f"{(lead.property.street_address or '').title()}, {f.get('town')} — Off-Market Assignment"),
        ("table", [["", ""], ["Price (assignment)", money(price)], ["ARV (est.)", money(arv)],
                   [f"Repairs (est., {(f.get('rehab_tier') or '').lower()})", money(repairs)],
                   ["Est. buyer profit after 10% costs", money(profit)],
                   *_facts_table(f)[1:]]),
        ("h2", "Comparable sales"),
        ("table", [["Address", "Sold", "Date", "Sq ft", "Dist."]] +
         [[c.get("address", "")[:42], money(c.get("sold_price")), str(c.get("sold_date") or ""),
           f"{c['sqft']:,}" if c.get("sqft") else "—", f"{c.get('distance_mi') or 0:.2f} mi"] for c in comps]),
        ("ul", (a.get("comp_notes") or [])[:3] + (a.get("rehab_reasons") and
                [f"Rehab drivers: {', '.join(a['rehab_reasons'])}"] or [])),
        ("h2", "Terms"),
        ("ul", ["Assignment of contract; cash or hard money; close at a New Jersey title company.",
                f"Non-refundable deposit {money(_cfg().get('assignee_deposit', 5000))} on signing the assignment.",
                "Buyer does its own due diligence; all figures are estimates.",
                "We are investors assigning a contract interest, not licensed real estate agents."]),
    ]
    mark = None if marketable(lead) else INTERNAL_MARK
    if mark:
        blocks.insert(1, ("note", "INTERNAL: do not send to buyers until the seller contract is signed and attorney "
                                  "review has ended with no disapproval."))
    return Doc("deal_sheet", "Deal Sheet", blocks, price=price, watermark=mark)


# -- renderers --------------------------------------------------------------------------------------
def _inline_html(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text))


def to_markdown(doc: Doc) -> str:
    out: list[str] = []
    if doc.watermark:
        out += [f"> **{doc.watermark}**", ""]
    for kind, val in doc.blocks:
        if kind == "h1":
            out += [f"# {val}", ""]
        elif kind == "h2":
            out += [f"## {val}", ""]
        elif kind in ("p", "note"):
            out += [(f"> {val}" if kind == "note" else val), ""]
        elif kind == "ul":
            out += [f"- {x}" for x in val] + [""]
        elif kind == "bold12":                        # the statutory form: boldface (12 pt in the PDF / HTML)
            out += [f"**{x}**" + "  " if i < len(val) - 1 else f"**{x}**" for i, x in enumerate(val)] + [""]
        elif kind == "table":
            head, *rows = val
            out += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
            out += ["| " + " | ".join(r) + " |" for r in rows] + [""]
        elif kind == "clauses":
            out += [f"{i}. **{t}.** {body}" for i, (t, body) in enumerate(val, 1)] + [""]
        elif kind == "sig":
            for name in val:
                out += ["", "______________________________  Date: __________", name, ""]
    return "\n".join(out).rstrip() + "\n"


HTML_CSS = """
body{font-family:Georgia,'Times New Roman',serif;max-width:760px;margin:32px auto;padding:0 20px;color:#111;
background:#fff;line-height:1.45;font-size:15px}
h1{font-size:22px;margin:0 0 12px}h2{font-size:17px;margin:22px 0 8px}
table{border-collapse:collapse;width:100%;margin:10px 0}td,th{border:1px solid #bbb;padding:5px 8px;text-align:left;
vertical-align:top}th{background:#f2f2f2}.note{border-left:4px solid #b45309;background:#fff7ed;padding:8px 12px}
.mark{color:#b91c1c;font-weight:bold;letter-spacing:.08em;text-align:center;border:2px solid #b91c1c;padding:4px}
ol li{margin-bottom:8px}.sig{margin-top:34px}.sig div{border-top:1px solid #111;width:340px;padding-top:4px;margin-top:38px}
@media print{body{margin:0}.mark{position:fixed;top:0;left:0;right:0}}
"""


def to_html(doc: Doc) -> str:
    parts = [f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(doc.title)}</title>"
             f"<style>{HTML_CSS}</style></head><body>"]
    if doc.watermark:
        parts.append(f"<div class='mark'>{html.escape(doc.watermark)}</div>")
    for kind, val in doc.blocks:
        if kind in ("h1", "h2"):
            parts.append(f"<{kind}>{html.escape(val)}</{kind}>")
        elif kind == "p":
            parts.append(f"<p>{_inline_html(val)}</p>")
        elif kind == "note":
            parts.append(f"<p class='note'>{_inline_html(val)}</p>")
        elif kind == "bold12":
            parts.append("".join(f"<p class='stat' style='font-size:12pt;font-weight:bold'>{html.escape(x)}</p>" for x in val))
        elif kind == "ul":
            parts.append("<ul>" + "".join(f"<li>{_inline_html(x)}</li>" for x in val) + "</ul>")
        elif kind == "table":
            head, *rows = val
            th = "".join(f"<th>{html.escape(h)}</th>" for h in head) if any(head) else ""
            parts.append("<table>" + (f"<tr>{th}</tr>" if th else "") +
                         "".join("<tr>" + "".join(f"<td>{_inline_html(c)}</td>" for c in r) + "</tr>" for r in rows)
                         + "</table>")
        elif kind == "clauses":
            parts.append("<ol>" + "".join(f"<li><b>{html.escape(t)}.</b> {_inline_html(b)}</li>" for t, b in val) + "</ol>")
        elif kind == "sig":
            parts.append("<div class='sig'>" + "".join(f"<div>{html.escape(n)} &nbsp;&nbsp; Date: ________</div>"
                                                        for n in val) + "</div>")
    parts.append("</body></html>")
    return "".join(parts)


def _pdf_safe(text: str) -> str:
    """Helvetica is WinAnsi-encoded; map the few characters outside it."""
    return text.replace("≥", ">=").replace("≤", "<=").replace("→", "->").replace("✓", "x")


def to_pdf(doc: Doc, path: Path) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import LETTER
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import inch
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ss = getSampleStyleSheet()
    # 2026-11-18: one page for every LOI (NJ / NY / PA, two-line To / Re, the seller's-net row): tight leading and no
    # inherited paragraph spacing
    body = ParagraphStyle("body", parent=ss["BodyText"], fontName="Times-Roman", fontSize=9.5, leading=11,
                          spaceBefore=0, spaceAfter=0)
    note = ParagraphStyle("note", parent=body, backColor=colors.HexColor("#fff7ed"), borderPadding=3,
                          borderColor=colors.HexColor("#b45309"), borderWidth=0.6, spaceBefore=2, spaceAfter=3)
    h1 = ParagraphStyle("h1", parent=ss["Heading1"], fontName="Times-Bold", fontSize=16, leading=18, spaceBefore=0,
                        spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontName="Times-Bold", fontSize=12, leading=14, spaceBefore=4,
                        spaceAfter=2)
    cell = ParagraphStyle("cell", parent=body, fontSize=9, leading=10, spaceBefore=0, spaceAfter=0)
    # the Ohio statutory form (R.C. 5301.95(B)(1)): boldface, not less than twelve points
    stat = ParagraphStyle("stat", parent=body, fontName="Times-Bold", fontSize=12, leading=15, spaceBefore=0, spaceAfter=0)

    def para(text: str, style: ParagraphStyle = body) -> Paragraph:
        return Paragraph(_pdf_safe(_inline_html(text)), style)

    story: list[Any] = []
    for kind, val in doc.blocks:
        if kind == "h1":
            story.append(para(val, h1))
        elif kind == "h2":
            story.append(para(val, h2))
        elif kind == "p":
            story += [para(val), Spacer(1, 2)]
        elif kind == "note":
            story.append(para(val, note))
        elif kind == "ul":
            story.append(ListFlowable([ListItem(para(x), leftIndent=12) for x in val], bulletType="bullet",
                                      start="•", leftIndent=12))
        elif kind == "bold12":
            for i, x in enumerate(val):
                story += [Paragraph(_pdf_safe(html.escape(x)), stat), Spacer(1, 9 if i == len(val) - 1 else 4)]
        elif kind == "table":
            head, *rows = val
            data = ([[para(h, cell) for h in head]] if any(head) else []) + [[para(c, cell) for c in r] for r in rows]
            if not data:
                continue
            t = Table(data, hAlign="LEFT", colWidths=None)
            style = [("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#999999")), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                     ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                     ("LEFTPADDING", (0, 0), (-1, -1), 4), ("RIGHTPADDING", (0, 0), (-1, -1), 4)]
            if any(head):
                style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")))
            t.setStyle(TableStyle(style))
            story += [t, Spacer(1, 3)]
        elif kind == "clauses":
            story.append(ListFlowable([ListItem(para(f"**{t}.** {b}"), leftIndent=14) for t, b in val],
                                      bulletType="1", leftIndent=14))
        elif kind == "sig":
            for name in val:
                story += [Spacer(1, 10), para("______________________________ \u00a0\u00a0 Date: __________"),
                          para(name)]

    def decorate(canvas, _doc) -> None:
        canvas.saveState()
        if doc.footer:
            canvas.setFont("Helvetica", 8)
            canvas.setFillColor(colors.HexColor("#666666"))
            canvas.drawString(0.65 * inch, 0.5 * inch, f"{doc.title} · page {canvas.getPageNumber()}")
        if doc.watermark:
            canvas.setFont("Helvetica-Bold", 38)
            canvas.setFillColor(colors.Color(0.8, 0.1, 0.1, alpha=0.12))
            canvas.translate(4.25 * inch, 5.5 * inch)
            canvas.rotate(35)
            canvas.drawCentredString(0, 0, doc.watermark)
        canvas.restoreState()

    SimpleDocTemplate(str(path), pagesize=LETTER, title=doc.title, leftMargin=0.65 * inch, rightMargin=0.65 * inch,
                      topMargin=0.50 * inch, bottomMargin=0.65 * inch).build(story, onFirstPage=decorate,
                                                                             onLaterPages=decorate)


# -- Stage 5: the partner's JV buyout agreement (operator 2026-11-18) --------------------------------------
JV_LAW = {"NJ": "N.J.S.A. 45:15-3", "NY": "NY Real Property Law § 442-d"}


def build_partner_buyout_agreement(property_address: str, county: str, state: str, partner_name: str,
                                   partner_entity: str | None, seller_contract_price: float, buyout_fee: float,
                                   all_in_buyer_price: float, keep_tenant: bool = False,
                                   today: date | None = None) -> Doc:
    """One page between the operator (Originating Principal) and the money partner (Funding Principal): a property-
    specific co-principal joint venture, the closing-table buyout of the operator's JV / equitable interest for a fixed
    fee on the settlement statement, zero deposit or closing liability for the operator, the walkthrough /
    attorney-review exit, and 12 months of non-circumvention with liquidated damages. Pennsylvania is refused: Act 52 of
    2024 makes selling an equitable interest for a fee a licensed activity there (CLAUDE.md: PA is never assigned or
    sold for a fee). A draft until a New Jersey / New York attorney reviews it (the watermark stays)."""
    st = (state or "").upper()
    if st == "PA":
        raise ValueError("Pennsylvania: a fee for the JV / equitable interest is a licensed activity (Act 52 of 2024); "
                         "use a profit-split JV where both principals take title")
    if st not in JV_LAW:
        raise ValueError("state must be NJ or NY")
    if abs(float(seller_contract_price) + float(buyout_fee) - float(all_in_buyer_price)) > 1:
        raise ValueError("all-in buyer price must equal the seller contract price plus the buyout fee")
    today = today or date.today()
    me = principal_name()
    # an empty buyer leaves a blank to fill in by hand (a pre-generated agreement for the next buyer to say yes)
    funder = (partner_entity or partner_name or "").strip() or "______________________________ (buyer name / LLC)"
    fee, contract, all_in = money(buyout_fee), money(seller_contract_price), money(all_in_buyer_price)
    review = ("the New Jersey three-business-day attorney review" if st == "NJ" else
              "the pre-contract physical inspection and the Buyer's attorney's review of the formal contract of sale")
    tenancy = (" The Property is purchased subject to the existing tenancy; rent and the tenant security deposit are "
               "credited to the Funding Principal at closing." if keep_tenant else "")
    blocks: list[tuple[str, Any]] = [
        ("h1", "Joint Venture Buyout Agreement"),
        ("p", f"Date: {today:%B %d, %Y}. Property: {property_address}, {county} County, {st} (the \"Property\")."),
        ("p", f"Between {me} (\"Originating Principal\") and {funder}"
              + (f", by {partner_name}" if partner_entity and partner_name and partner_name != partner_entity else "")
              + " (\"Funding Principal\")." + tenancy),
        ("clauses", [
            ("Co-principal joint venture and closing-table buyout",
             f"The parties act strictly as co-principals, not as brokers or agents for anyone, in a joint venture limited "
             f"to acquiring the Property ({JV_LAW[st]}). At the purchase closing, at an all-in price of {all_in} "
             f"({contract} seller contract price plus a {fee} joint-venture buyout), Funding Principal buys out and "
             f"Originating Principal releases 100% of Originating Principal's joint-venture and equitable contract "
             f"interest for a fixed buyout payment of {fee}. Funding Principal takes 100% of title, ownership and "
             f"renovation upside from the closing day."),
            ("Irrevocable title and escrow instruction",
             f"The parties irrevocably direct the closing attorney / title company to show the {fee} joint-venture "
             f"buyout / release payment as a line item on the final settlement statement (ALTA / HUD-1) at the purchase "
             f"closing and to wire it to {me} from the closing proceeds."),
            ("No deposit or purchase liability for Originating Principal",
             "Funding Principal provides proof of funds, wires 100% of the earnest money deposit after the walkthrough "
             "and the review period, and funds 100% of the purchase and closing costs. Originating Principal has no "
             "personal liability for any deposit, purchase price or closing cost."),
            ("Walkthrough and review exit",
             f"This Agreement is subject to Funding Principal approving a walkthrough of the Property (by Funding Principal or "
             f"its contractor) and to {review}; if "
             "either party disapproves within that period, this Agreement ends with no penalty to either party."),
            ("Non-circumvention",
             f"For 12 months from the date above, Funding Principal and its affiliates will not contact the seller or "
             f"the listing agent about the Property, or acquire it in any way, without paying the full {fee} at "
             f"closing. A breach makes Funding Principal liable for liquidated damages of {fee} plus all reasonable "
             f"attorney's fees and court costs."),
        ]),
        ("p", f"Each party should have its own {('New Jersey' if st == 'NJ' else 'New York')} attorney review this "
              "Agreement before signing. Nothing here changes the seller's price or terms."),
        ("sig", [f"{me}, Originating Principal", f"{funder}, Funding Principal"]),
    ]
    return Doc("jv_buyout", "Joint Venture Buyout Agreement", blocks, price=float(all_in_buyer_price))


def generate_partner_buyout_agreement_pdf(property_address: str, county: str, state: str, partner_name: str,
                                          partner_entity: str | None, seller_contract_price: float, buyout_fee: float,
                                          all_in_buyer_price: float, keep_tenant: bool = False,
                                          out_dir: Path | None = None) -> Path:
    """Write the one-page JV buyout agreement PDF to deals/partners/ (git-ignored) and return its path."""
    doc = build_partner_buyout_agreement(property_address, county, state, partner_name, partner_entity,
                                         seller_contract_price, buyout_fee, all_in_buyer_price, keep_tenant)
    folder = out_dir or (Path(__file__).resolve().parents[1] / "deals" / "partners")
    folder.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", f"{property_address}-{partner_entity or partner_name or 'new-buyer'}").strip("-")[:90]
    path = folder / f"jv-buyout-{slug}.pdf"
    to_pdf(doc, path)
    return path


# -- orchestration ----------------------------------------------------------------------------------
@dataclass
class Generated:
    doc_type: str
    paths: list[Path]
    price: float | None
    warnings: list[str]
    companions: list["Generated"] = field(default_factory=list)   # the statutory disclosure written with an OH / TX LOI


def write_doc(session: Session, lead: Lead, doc: Doc, out_root: Path | None = None) -> Generated:
    folder = (out_root or DEALS_DIR) / str(lead.property_id)
    folder.mkdir(parents=True, exist_ok=True)
    md, htm, pdf = (folder / f"{doc.doc_type}.{ext}" for ext in ("md", "html", "pdf"))
    md.write_text(to_markdown(doc), encoding="utf-8")
    htm.write_text(to_html(doc), encoding="utf-8")
    to_pdf(doc, pdf)
    session.add(GeneratedDocument(lead_id=lead.id, doc_type=doc.doc_type, path=str(pdf.relative_to(ROOT))
                                  if pdf.is_relative_to(ROOT) else str(pdf), price=doc.price))
    session.flush()
    return Generated(doc.doc_type, [md, htm, pdf], doc.price, doc.warnings)


def loi_tenancy(session: Session, lead: Lead, price: float, keep_tenant: bool | None,
                tenant_options: bool | None = None) -> bool | None:
    """The possession wording must match the price the LOI carries (2026-11-19, M-P0-1). On a house whose e-mail offers two
    structures, the written offer is the delivered-vacant price, so its LOI says "Vacant at closing"; a tenant-in-place
    LOI (`keep_tenant=True`) must carry the tenant-in-place price (`reply_negotiator.tenant_in_place_price`), never the
    vacant one. Any other house keeps the old default (`keeps_tenant`)."""
    # `tenant_options`: the caller knows whether its e-mail carried the two-options line (build_packet); None = decide
    # from the listing and the reply being answered
    if not (two_option_house(session, lead) if tenant_options is None else tenant_options):
        return keep_tenant
    if keep_tenant is None or keep_tenant is False:
        return False
    from engine.reply_negotiator import tenant_in_place_price
    vacant = default_price(lead)
    if vacant and float(price) > tenant_in_place_price(float(vacant)) + 0.5:
        raise ContractBlocked("loi", [
            f"A tenant-in-place offer carries the tenant-in-place price ({money(tenant_in_place_price(float(vacant)))}), "
            f"not {money(price)}, the price for delivery vacant: \"Subject to existing tenancy\" never goes with the "
            "vacant price."])
    return True


def generate(session: Session, lead: Lead, doc_type: str, *, price: float | None = None,
             buyer: CashBuyer | None = None, partner: str | None = None, split_pct: float | None = None,
             out_root: Path | None = None, today: date | None = None, keep_tenant: bool | None = None,
             tenant_options: bool | None = None) -> Generated:
    if doc_type not in DOC_TYPES + STATE_DOC_TYPES:
        raise ValueError(f"unknown document type {doc_type!r}; choose from {', '.join(DOC_TYPES + STATE_DOC_TYPES)}")
    require_state(lead, doc_type)          # 2026-11-19: a blocked / unknown state raises StateBlocked (a ValueError)
    explicit = price is not None
    if doc_type in ("loi", "psa", "rider", *STATE_DOC_TYPES):
        price = price if explicit else default_price(lead)
        if doc_type == "loi" and keep_tenant is True and not explicit and price and (
                two_option_house(session, lead) if tenant_options is None else tenant_options):
            from engine.reply_negotiator import tenant_in_place_price
            price = tenant_in_place_price(float(price))      # a tenant-in-place LOI without a price: Option B
    # The rider travels with the offer, so it is gated exactly like the LOI (FRFPA floor, verdicts, occupancy).
    from core.states import lead_state
    state = lead_state(lead)
    # Ohio's disclosure must exist before the LOI does (contract_gate), so an Ohio LOI is gated with the disclosure still
    # pending, built first (any refusal happens before a file is written), then both are written and the strict gate is
    # re-checked. A Texas LOI writes its disclosure beside it.
    pending = doc_type == "loi" and state == "OH" and not ohio_disclosure_on_file(lead)
    gate = contract_gate(lead, "loi" if doc_type == "rider" else doc_type, price, explicit_price=explicit,
                         disclosure_pending=pending)
    if not gate.allowed:
        raise ContractBlocked(doc_type, gate.reasons)
    if doc_type in STATE_DOC_TYPES:
        doc = build_state_disclosure(lead, doc_type, today)
        doc.warnings = gate.warnings
        return write_doc(session, lead, doc, out_root)
    if doc_type == "rider":
        from engine.deal_structure import build_rider
        doc = build_rider(lead, buyer=buyer, today=today, price=float(price) if price else None)
        doc.warnings = doc.warnings + gate.warnings
        return write_doc(session, lead, doc, out_root)
    if doc_type == "loi":
        keep_tenant = loi_tenancy(session, lead, float(price), keep_tenant, tenant_options)
        doc = build_loi(lead, float(price), today, keep_tenant=keep_tenant)
        companion_type = {"OH": "oh_disclosure", "TX": "tx_disclosure"}.get(state)
        if state == "OH" and not pending:
            companion_type = None          # already generated: a presented / signed Ohio form is never overwritten by a new LOI
        if companion_type:
            comp_doc = build_state_disclosure(lead, companion_type, today)      # built before anything is written
            comp = write_doc(session, lead, comp_doc, out_root)
            if pending:                                                         # the strict gate, now the disclosure exists
                strict = contract_gate(lead, "loi", price, explicit_price=explicit)
                if not strict.allowed:
                    raise ContractBlocked(doc_type, strict.reasons)
            doc.warnings = gate.warnings
            made = write_doc(session, lead, doc, out_root)
            made.companions.append(comp)
            return made
    elif doc_type == "psa":
        doc = build_psa(lead, float(price), today)
    elif doc_type == "assignment":
        doc = build_assignment(lead, buyer, price, today)
    elif doc_type == "jv":
        doc = build_jv(lead, partner, split_pct)
    else:
        doc = build_deal_sheet(lead, today)
    doc.warnings = gate.warnings
    return write_doc(session, lead, doc, out_root)


def generate_package(session: Session, lead: Lead, out_root: Path | None = None) -> tuple[list[Generated], dict[str, list[str]]]:
    """Everything the lead's stage allows: LOI + PSA draft + deal sheet now; assignment/JV once under contract."""
    done: list[Generated] = []
    blocked: dict[str, list[str]] = {}
    for doc_type in DOC_TYPES:
        try:
            made = generate(session, lead, doc_type, out_root=out_root)
        except ContractBlocked as exc:
            blocked[doc_type] = exc.reasons
            continue
        done.append(made)
        done.extend(made.companions)                  # an Ohio / Texas LOI's statutory disclosure
    return done, blocked
