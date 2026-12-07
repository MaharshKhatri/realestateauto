"""Build unsigned documents from confirmed parties, economics and evidence of buyer funding."""
import json
import os
import re
import tempfile
from pathlib import Path

from engine import desk_alerts, desk_state, outreach_policy
from scripts import contract_packet_builder as packets


PREFERRED_TITLE = ("CLOSED Title", "orders@closedtitle.com")
EXCLUDED_TITLE = "myclosing@blueprinttitle.com"


def title_route(deal):
    name = str(deal.get("title_company") or "").strip()
    email = str(deal.get("title_email") or "").strip()
    if (not name and not email) or "blueprint title" in name.casefold() or email.casefold() == EXCLUDED_TITLE:
        return PREFERRED_TITLE
    if (not name or name.casefold() == PREFERRED_TITLE[0].casefold()) and (not email or email.casefold() == PREFERRED_TITLE[1]):
        return PREFERRED_TITLE
    return name, email


def eligible(deal, buyer):
    price = deal.get("facts", {}).get("price_floor")
    return bool(deal.get("stage") not in ("DEAD", "ASSIGNED_CLOSED") and outreach_policy.seller_allowed(deal.get("state"))
                and price and buyer.get("committed_price", 0) > price + float(deal.get("closing_costs") or 0)
                and buyer.get("qualified") and buyer.get("confirmation_message_id") and buyer.get("funding_evidence_id")
                and not buyer.get("withdrawn") and not deal.get("facts", {}).get("title_issues")
                and deal.get("seller_name") and all(title_route(deal))
                and buyer.get("legal_name") and 0 <= float(deal.get("operator_emd", 0)) <= 1000)


def generate(deal, buyer, now):
    if not eligible(deal, buyer):
        return None
    title, email = title_route(deal)
    if deal.get("state") == "LA" and str(deal.get("title_email") or "").lower() != email.lower():
        return None  # The escrow evidence belongs to the named institution.
    deal = {**deal, "title_company":title, "title_email":email}
    key = deal["id"]
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        raise ValueError("invalid deal identifier")
    root = desk_state.directory() / "ready_to_sign"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = root / key
    with desk_state.lock(root / ("." + key + ".lock")):
        if destination.exists():
            # Earlier unsigned opening drafts may still point to the excluded closing desk.
            draft = destination / "escrow_email.txt"
            if draft.exists():
                original = draft.read_text()
                if EXCLUDED_TITLE in original.lower() or "blueprint title" in original.lower():
                    corrected = re.sub(re.escape(EXCLUDED_TITLE), email, original, flags=re.I)
                    corrected = re.sub(r"Blueprint Title", title, corrected, flags=re.I)
                    desk_state.atomic(draft, corrected)
        else:
            price = int(deal["facts"]["price_floor"])
            inp = packets.PacketInputs(deal_id=key, state=deal["state"], street=deal["street"],
                        city=deal.get("city",""), zip_=deal.get("zip",""), price=price,
                        seller_name=deal["seller_name"], title_company=deal["title_company"], buyer_max=int(buyer["committed_price"]))
            filename, disclosure, warnings = packets.disclosure_for(inp)
            reviewed = desk_state.directory() / "reviewed_forms" / deal["state"] / "disclosure.md"
            controls = outreach_policy.matrix()["transaction_controls"].get(deal["state"],[])
            la = "minimum_one_percent_deposit" in controls
            forms = reviewed.parent
            if la and not (all((forms/f).is_file() for f in ("psa.md","cancellation_notice.pdf","disclosure.md"))
                and deal.get("escrow_state")=="LA" and deal.get("federally_insured_escrow") is True
                and float(buyer.get("confirmed_deposit_usd") or 0) >= price*.01):
                return None
            commission_form = forms / "commission_wholesale_disclosure.pdf"
            if "commission_wholesale_disclosure" in controls and (not commission_form.is_file() or not reviewed.is_file()):
                return None
            if reviewed.is_file():
                disclosure = reviewed.read_text()
            elif deal["state"] in ("AZ","ND"):
                disclosure=outreach_policy.matrix()["written_disclosures"][deal["state"]]
            elif warnings or deal["state"] not in ("OH","TX","IN"):
                # A research placeholder is never a signable statutory attachment.
                return None
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                folder = Path(tmp) / key
                folder.mkdir(mode=0o700)
                terms = ("Earnest money is funded by the end buyer, held by " + deal["title_company"] +
                         ". Any operator earnest money requires separate signed approval, is fully refundable during "
                         "a ten-business-day inspection period and may never exceed $1,000.")
                docs = {"psa_draft.md": packets.psa_draft(inp) + "\n\n" + terms,
                        filename: disclosure, "assignment_draft.md": (
                            "UNSIGNED ASSIGNMENT FOR REVIEW\n\nKhatri Acquisitions proposes assigning its executed purchase agreement for "
                            + deal["street"] + " to " + buyer["legal_name"] + ". Seller price $" + str(price) +
                            ". Assignee total $" + str(buyer["committed_price"]) + ". Subject to assignability, clear title and "
                            "both parties' signatures. No transfer is effective until executed.\n\n" + terms +
                            "\n\nAssignor __________________  Date ______\nAssignee __________________  Date ______\n"),
                        "escrow_email.txt": f"To: {deal['title_email']}\nSubject: Open escrow for {deal['street']}\n\nHello {deal['title_company']},\nAfter execution, please open escrow for the attached agreement. Please confirm title, the inspection deadline, and instructions through your verified closing channel.\n",
                        "evidence.json": json.dumps({"written_confirmation":buyer["confirmation_message_id"],"funding":buyer["funding_evidence_id"],"generated":now.isoformat()})}
                if email.lower() == PREFERRED_TITLE[1]:
                    docs["escrow_email.txt"] += ("Please confirm assignment handling, buyer-funded earnest money, and whether "
                                                  "a zero-fee pass-through double close is available for this transaction.\n")
                if "commission_wholesale_disclosure" in controls:
                    docs[commission_form.name] = commission_form.read_bytes()
                if la:
                    from datetime import timedelta
                    import string
                    effective = now.astimezone(outreach_policy.zone_for(deal)).date()
                    deadline = effective + timedelta(days=5)
                    docs["psa_draft.md"] = string.Template((forms/"psa.md").read_text()).substitute(
                        seller=deal["seller_name"],buyer=packets.buyer_label(),property=deal["street"],
                        price=price,deposit=buyer["confirmed_deposit_usd"],effective_date=effective.isoformat(),
                        cancel_through=deadline.isoformat(),title_company=deal["title_company"])
                    docs["cancellation_notice.pdf"] = (forms/"cancellation_notice.pdf").read_bytes()
                for name, body in docs.items():
                    desk_state.atomic(folder / name, body)
                if deal["state"] in packets.DOCX_STATES:
                    packets.build_docx_packet({**deal, "deal_id":key,"price":price,"structure":"assignment",
                         "assignment_fee":buyer["committed_price"]-price,"assignee_name":buyer["legal_name"]},
                         out_root=tmp, today=now.date())
                os.rename(folder, destination)
    desk_alerts.emit("MONEY_OR_CONTRACT_REQUIRED", key, f"Review the unsigned closing documents in state/ready_to_sign/{key}/. Signature and any transfer of funds require your approval.")
    return str(destination)
