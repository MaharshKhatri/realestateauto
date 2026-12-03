#!/usr/bin/env python3
"""Render the operator script bank from the exact runtime templates."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine.call_scripts import SCRIPT_KEYS, render_call_script, script_word_counts

COMMON = {
    "contact_name": "Jordan",
    "sender_name": "Avery Stone",
    "sender_legal_name": "Northline Residential Partners LLC",
    "solicitor_legal_name": "Northline Residential Partners LLC",
    "expected_purchaser_legal_name": "Northline Residential Partners LLC",
    "property_address": "123 Example St, Columbus, OH 43215",
    "emd": "$1,000",
    "inspection_business_days": "10",
    "close_date": "January 15, 2027",
    "title_company": "Example Title & Escrow",
}

CONTEXTS = {
    "competing_offer_fast_close": {
        "offer": "$119,500",
        "max_allowable_offer": "$119,500",
        "competing_deadline": "today at 4:00 PM ET",
    },
    "agent_qualification_structure": {
        "missing_fact_question": "Is the estate file open, and can you email the fiduciary's letters of authority?",
    },
    "repair_anchored_counter": {
        "comp_1": "118 Example Ct sold for $278,000 on October 12, 2026",
        "comp_2": "214 Sample Dr sold for $289,000 on October 28, 2026",
        "comp_3": "907 Synthetic Ln sold for $292,000 on November 9, 2026",
        "adjusted_comp_value": "$285,000",
        "arv": "$285,000",
        "repairs": "$62,000",
        "repair_roof": "$14,000",
        "repair_hvac": "$11,000",
        "repair_foundation": "$28,000",
        "repair_other": "$9,000",
        "buyer_costs": "$8,000",
        "target_assignment_fee": "$10,000",
        "buyer_ceiling": "$129,500",
        "max_allowable_offer": "$119,500",
        "offer": "$119,500",
        "seller_ask": "$149,900",
        "gap": "$30,400",
    },
    "dispo_buyer_lock": {
        "assignment_price": "$129,500",
        "target_assignment_fee": "$10,000",
        "buyer_emd": "$5,000",
        "review_deadline": "Friday at 5:00 PM ET",
        "wire_deadline": "Business Day 6 at 3:00 PM ET",
    },
    "title_double_close": {},
}

TITLES = {
    "competing_offer_fast_close": "Competing-Offer Fast-Close Call",
    "agent_qualification_structure": "Listing-Agent Qualification & Assignment/Double-Close Discovery",
    "repair_anchored_counter": "Repair-Anchored Price Counter / Floor Discovery",
    "dispo_buyer_lock": "Dispo Surge Cash-Buyer Lock",
    "title_double_close": "Title Company Escrow & Double-Close Confirmation",
}

GOALS = {
    "competing_offer_fast_close": "Deliver a clean number and a decision path before the actual competing-offer deadline; never ask for the other offer's confidential terms.",
    "agent_qualification_structure": "Qualify condition, occupancy, net floor, and acquisition structure without disguising an assignment.",
    "repair_anchored_counter": "Move the conversation from list-price anchoring to verified sold comps and documented repair math.",
    "dispo_buyer_lock": "Convert a vetted buyer's verbal yes into a signed assignment, proof of funds, and the non-refundable buyer EMD before Business Day 6.",
    "title_double_close": "Get the three $0 fee confirmations and the funds-flow requirements in writing before escrow relies on them.",
}


def main() -> None:
    counts = script_word_counts()
    lines = [
        "# Master Script Bank — 9:00 AM–3:00 PM Mandatory Call Block",
        "",
        "All names, properties, and numbers below are synthetic. The call sheet substitutes the live deal values before the operator sees the script.  ",
        "**Timing:** each main path is 99–139 words before the Indiana disclosure. At 150 words per minute, the main path is about 40–56 seconds; one objection branch keeps the call below 90 seconds. Do not read every objection branch.  ",
        "**Indiana covered calls:** prepend the verbatim disclosure in `outreach_copy/legal/indiana_ic_32_21_16_5_block.txt` clearly and audibly.  ",
        "**Discipline:** no invented competing offers, no fake buyer scarcity, no concealed double close, and no number above the call sheet's maximum allowable offer.",
        "",
        "## Repair math used in Script 3",
        "",
        "`$285,000 ARV × 70% − $62,000 repairs − $8,000 buyer costs = $129,500 buyer ceiling`  ",
        "`$129,500 buyer ceiling − $10,000 assignment fee = $119,500 maximum seller offer`  ",
        "`$149,900 seller ask − $119,500 maximum offer = $30,400 gap`",
        "",
    ]
    for number, key in enumerate(SCRIPT_KEYS, start=1):
        context = dict(COMMON)
        context.update(CONTEXTS[key])
        rendered = render_call_script(key, context)
        lines.extend(
            [
                f"## {number}. {TITLES[key]}",
                "",
                f"**Objective:** {GOALS[key]}  ",
                f"**Main-path words:** {counts[key]} · **Runtime key:** `{key}`",
                "",
                "```text",
                rendered.rstrip(),
                "```",
                "",
            ]
        )
    lines.extend(
        [
            "## Operator closeout — every call",
            "",
            "1. Save the actual answer, the next autonomous action, and the completed timestamp before the next 12-minute slot.",
            "2. Call `CallQueueStore.mark_completed(dedupe_key, outcome=...)` so tomorrow's queue does not repeat the call.",
            "3. Never move a routine reply to ntfy. Only `system_down`, `disk_critical`, and Business-Day 7/8 `emd_kill_switch_day7_8` can push.",
            "",
        ]
    )
    (ROOT / "outreach_copy" / "call_scripts.md").write_text("\n".join(lines), encoding="utf-8")
    print("Rendered outreach_copy/call_scripts.md")


if __name__ == "__main__":
    main()
