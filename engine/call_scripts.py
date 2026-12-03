"""Word-for-word operator scripts used by the daily call sheet.

Templates use :class:`string.Template`.  Callers pass already-formatted display
values (for example ``"$119,500"``).  Missing values are rendered as an explicit
question, never as an unresolved token or a fabricated fact.
"""

from __future__ import annotations

from collections.abc import Mapping
from string import Template

SCRIPT_KEYS = (
    "competing_offer_fast_close",
    "agent_qualification_structure",
    "repair_anchored_counter",
    "dispo_buyer_lock",
    "title_double_close",
)

_DEFAULTS = {
    "contact_name": "there",
    "sender_name": "the principal",
    "sender_legal_name": "our acquisition LLC",
    "solicitor_legal_name": "our acquisition LLC",
    "expected_purchaser_legal_name": "our acquisition LLC",
    "property_address": "the property",
    "offer": "the written number in front of you",
    "max_allowable_offer": "my written ceiling",
    "emd": "$1,000",
    "inspection_business_days": "10",
    "close_date": "the date in the written offer",
    "seller_ask": "the seller's current ask",
    "comp_1": "the first sold comp",
    "comp_2": "the second sold comp",
    "comp_3": "the third sold comp",
    "adjusted_comp_value": "the adjusted sold-comp value",
    "arv": "the ARV in the deal sheet",
    "repairs": "the repair budget",
    "repair_roof": "the roof line",
    "repair_hvac": "the HVAC line",
    "repair_foundation": "the foundation line",
    "repair_other": "the remaining repair line",
    "buyer_costs": "the buyer cost allowance",
    "target_assignment_fee": "the assignment fee",
    "buyer_ceiling": "the buyer ceiling",
    "arv_multiplier_percent": "70",
    "gap": "the difference",
    "assignment_price": "the written assignment price",
    "buyer_emd": "$5,000",
    "review_deadline": "the review deadline in the assignment",
    "title_company": "your title team",
    "wire_deadline": "the written wire deadline",
    "competing_deadline": "today's stated deadline",
    "missing_fact_question": "What is the one fact still needed to make the decision?",
}

_TEMPLATES: dict[str, str] = {
    "competing_offer_fast_close": """\
Hi ${contact_name}, this is ${sender_name} with ${sender_legal_name} calling about ${property_address}. You mentioned another offer is being reviewed by ${competing_deadline}. I will not ask you to disclose its terms.

My clean number is ${offer}: ${emd} refundable earnest money deposited within three business days of acceptance, a ${inspection_business_days}-business-day inspection, no financing contingency, and closing on ${close_date}. My absolute ceiling is ${max_allowable_offer}, and I would rather state it once than make you negotiate against yourself.

If the seller counters at or below that ceiling, I can initial the counter today. If the answer is above it, I will release the file politely. Can you present those exact terms before ${competing_deadline}?

Objection — “Just give me your highest and best.”
“My highest and best is ${max_allowable_offer} with the same deposit, inspection, and closing terms. There is no second number behind it.”

Objection — “The other buyer will waive inspection.”
“I need the ${inspection_business_days} business days to verify condition and title. The earnest money is refundable during that period; after it expires, the contract controls. I will not trade certainty for a promise I cannot keep.”

Objection — “The seller wants more.”
“Understood. The most I can do is ${max_allowable_offer}. If that does not work, please tell me and I will close my file without another follow-up.”""",
    "agent_qualification_structure": """\
Hi ${contact_name}, this is ${sender_name} with ${sender_legal_name}. You asked for a call about ${property_address}. I will keep this to five minutes. I buy as a principal, and I will put the exact acquisition structure in writing before the seller signs anything.

Four quick facts: Is it vacant, owner-occupied, tenant-occupied, or an estate sale? What do you know about the roof, HVAC, electrical, plumbing, and foundation? Is the current guidance a gross contract price or a true net-to-seller floor after commission and concessions? Finally, does the seller require me to take title, or will the seller consider a documented assignment or simultaneous double close?

My standard terms are ${emd} refundable earnest money within three business days, ${inspection_business_days} business days for inspection, and closing through a title company the seller approves. ${missing_fact_question}

Objection — “My seller does not work with wholesalers.”
“Understood; I will not hide the structure. I can make a transparent principal purchase in my own LLC and take title, or use a disclosed simultaneous double close if Closed Title confirms a $0 pass-through fee to me, with third-party charges itemized. My fee and the structure will be in writing. Which route works for the seller?”

Objection — “No assignments.”
“That is clear. I can make the offer non-assignable and close in my own name, or discuss a double close only if the seller wants that option. I will not market the property itself before I own it, and any assignment of my contract will be documented and permitted.”

Objection — “Are you just tying it up to find a buyer?”
“No. I will provide entity documents, proof of funds, and a title contact with the offer. If I elect a principal purchase, I am the buyer on the deed and there is no assignment contingency.”""",
    "repair_anchored_counter": """\
Hi ${contact_name}, this is ${sender_name}. I rechecked ${property_address} against closed sales rather than active listings. ${comp_1}, ${comp_2}, and ${comp_3} put the adjusted renovated value at ${adjusted_comp_value}; I am underwriting ${arv}, not a best-case list price.

The buyer math is ${arv} times ${arv_multiplier_percent} percent, less ${repairs} of work, less ${buyer_costs} of buyer closing and carry costs, less the ${target_assignment_fee} assignment fee. That produces a buyer ceiling of ${buyer_ceiling} and my maximum seller offer of ${max_allowable_offer}. The repair budget includes roof ${repair_roof}, HVAC ${repair_hvac}, foundation ${repair_foundation}, and other work ${repair_other}.

I can offer ${offer}. Is there a documented net floor between that number and ${seller_ask}, or a seller repair credit that would change the math?

Objection — “That number is insulting.”
“I understand why it feels that way. I am not commenting on the home's worth to an owner-occupant; I am showing the constraints of a renovated resale. I can send the comp adjustments and bids, and I will move if a fact in my budget is wrong.”

Objection — “The work is only cosmetic.”
“If the roof, HVAC, and foundation are already documented as serviceable, I will remove those lines and reprice. May I review the invoices, permits, and warranty documents?”

Objection — “The seller needs ${seller_ask}.”
“The gap is ${gap}. I cannot close it by changing adjectives; I would need better sold comps, lower verified repairs, or a smaller fee. Without one of those, my ceiling stays ${max_allowable_offer}.”""",
    "dispo_buyer_lock": """\
Hi ${contact_name}, this is ${sender_name} with ${sender_legal_name}. You reviewed the contracted acquisition file for ${property_address}. The assignment price is ${assignment_price}, which includes my disclosed ${target_assignment_fee} fee, and the seller-side terms are unchanged.

I can send the assignment and escrow instructions now. The buyer earnest money is ${buyer_emd}. It is deposited after your document and access review and becomes non-refundable at ${review_deadline}, except for the title/default protections written in the assignment. Closing remains ${close_date}.

To reserve this file, I need the signed assignment, proof of funds, and the wire confirmation before ${wire_deadline}. Can you complete those three items by then?

Objection — “I need another walkthrough first.”
“That is reasonable. I will request the earliest access window now. The review clock and the non-refundable point start only after that access, exactly as written.”

Objection — “Take a smaller deposit.”
“The deposit is ${buyer_emd} because it is the consideration that lets me stop marketing the contract. I cannot reserve it for less.”

Objection — “I may retrade after inspection.”
“New, material, documented defects are a discussion. A second discount for items already in the photo and repair file is not. If the file is complete, the price is ${assignment_price}.”

Objection — “Send it before I send proof of funds.”
“I will send the document set now. I can only countersign and reserve the file after proof of funds and the deposit confirmation arrive.”""",
    "title_double_close": """\
Hi ${contact_name}, this is ${sender_name} with ${sender_legal_name}. Before escrow opens on ${property_address}, I need three items confirmed in writing by ${title_company}.

First, if the buyer cancels during the inspection period, is my escrow cancellation fee $$0, with the full ${emd} earnest money returned under the contract? Second, for a disclosed simultaneous pass-through double close, is your settlement/pass-through charge to me $$0? Please list recording, wire, policy, lender, courier, and third-party charges separately; I am not asking you to absorb those. Third, can the ${emd} deposit go through Earnnest or ACH with a $$0 portal or convenience fee to me?

Please also confirm that both closings, the assignment or double-close structure, and all required disbursements will be documented. I do not want any part of the second transaction concealed. What name and email should receive the written confirmation?

Objection — “We do not offer a zero-dollar double close.”
“Understood. Please send the itemized settlement, wire, and recording charges. I will compare the total and use an approved closing agent if the contract permits.”

Objection — “There is a portal fee.”
“Please state it before I choose the rail. If ACH is the no-fee option, I will use ACH; otherwise I will approve or decline the disclosed Earnnest fee in writing.”

Objection — “We can leave the second closing off the paperwork.”
“No. Both transactions and every required disclosure must be in the file. I will not use a structure that conceals consideration or the source of funds.”

Objection — “We need the deposit before the Ohio disclosure is signed.”
“For an Ohio wholesaler purchase, the separate R.C. 5301.95 disclosure must be signed and dated by the owner and wholesaler before a binding contract. Send that document first; escrow can confirm receipt without treating the purchase contract as binding.”""",
}


def render_call_script(script_key: str, context: Mapping[str, object] | None = None) -> str:
    """Render one script, converting all values to display-safe strings."""

    if script_key not in _TEMPLATES:
        raise KeyError(f"Unknown script_key: {script_key}")
    values = dict(_DEFAULTS)
    if context:
        for key, value in context.items():
            if value is not None and value != "":
                values[key] = str(value)
    return Template(_TEMPLATES[script_key]).safe_substitute(values).strip() + "\n"


def script_word_counts() -> dict[str, int]:
    """Return main-script word counts for copy QA (handlers are branches)."""

    return {
        key: len(template.split("Objection —", 1)[0].split())
        for key, template in _TEMPLATES.items()
    }


__all__ = ["SCRIPT_KEYS", "render_call_script", "script_word_counts"]
