"""Shared fail-closed policy for the automated channels. Review fields are internal only."""
import math
import re
from datetime import datetime, timezone
from statistics import median

MARKETING = {"pitch", "metro_pitch", "price_update", "address_and_window", "buyer_followup", "teaser"}
WITHDRAWN = re.compile(r"\b2229[\W_]+hamilton\b|\bbc[\W_]*26[\W_]*70204\b", re.I)
CLAIM = re.compile(r"\b(?:arv|after[ -]repair value|guaranteed profit|guaranteed return|safmr)\b|"
                   r"\b(?:drywall|finishes|wiring|roof)\b.{0,35}\b(?:replaced|remediated|new)\b|"
                   r"\b(?:new|replaced|redone|installed|repaired)\b.{0,24}\b(?:drywall|finishes|wiring|roof)\b|"
                   r"\b(?:updated|renovated) kitchen\b|\bfirst .{0,65}\b(?:locks|wins|takes) it\b|"
                   r"\d+(?:\.\d+)?\s*%\s*(?:projected |cash |all-cash )*(?:yield|roi|return|cap rate)", re.I | re.S)


def money(v):
    try:
        x = float(str(v).replace("$", "").replace(",", ""))
        return x if math.isfinite(x) else None
    except (ValueError, TypeError):
        return None


def stopped(d):
    return (not isinstance(d, dict) or bool(WITHDRAWN.search(str(d.get("street") or d.get("address"))))
            or str(d.get("stage")).upper() in {"DEAD", "ASSIGNED_CLOSED", "CANCELLED", "CANCELED", "TERMINATED"}
            or str(d.get("status")).lower() in {"cancelled", "canceled", "terminated", "refund_pending", "withdrawn"}
            or any(d.get(k) for k in ("cancellation_sent_at", "notice_sent_at", "terminated_at", "human_only",
                                        "cancelled_at", "marketing_hold", "no_assignment")))


def text_hold(text):
    if WITHDRAWN.search(text):
        return "withdrawn property: no automated contact"
    if re.search(r"(?i)\b(?:walkthrough|showing|appointment) (?:is |has been )?(?:set|booked|confirmed|tomorrow)\b|"
                 r"\b(?:i|we)(?: will|['’]ll) (?:be there|attend|meet you)\b", text):
        return "verify both sides of appointment before confirming"
    if CLAIM.search(text):
        return "valuation, condition or commitment requires human review"
    return ""


def timely(value, now, hours):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.tzinfo is not None and 0 <= (now - stamp).total_seconds() < hours * 3600
    except (ValueError, TypeError, OverflowError):
        return False


def marketing_hold(d, now=None, under=None):
    if stopped(d):
        return "inactive_or_restricted"
    now = now or datetime.now(timezone.utc)
    review = d.get("marketing_review")
    if d.get("stage") != "UNDER_CONTRACT" and d.get("contract_executed") is not True:
        return "no_active_contract"
    if not isinstance(review, dict) or not d.get("id") or review.get("deal_id") != d["id"]:
        return "missing_deal_review"
    if not timely(review.get("reviewed_at"), now, 72):
        return "stale_deal_review"
    for k in ("executed_contract", "assignment_allowed", "marketing_authorized", "disclosures_complete",
              "notice_contacts_verified", "condition_documented", "title_verified"):
        if review.get(k) is not True:
            return "review_" + k
    try:
        cutoff = datetime.fromisoformat(str(review.get("cancel_before")).replace("Z", "+00:00"))
        if cutoff.tzinfo is None or cutoff <= now:
            return "deadline_review"
    except (TypeError, ValueError):
        return "deadline_review"
    uw = d.get("underwriting") if under is None else under
    if not isinstance(uw, dict) or uw.get("ceiling_needs_vision_check"):
        return "missing_underwriting"
    comps = uw.get("comps")
    if not isinstance(comps, list):
        return "missing_comps"
    sales, urls = {}, set()
    norm = lambda s: re.sub("[^a-z0-9]", "", str(s or "").lower())
    for c in comps:
        if not isinstance(c, dict):
            continue
        addr, url = norm(c.get("address")), str(c.get("source_url") or "").split("?")[0]
        price = money(c.get("sold_price"))
        if (not addr or not url.startswith("https://") or url in urls or addr in sales
                or addr == norm(d.get("street")) or not d.get("zip") or str(c.get("zip")) != str(d["zip"])
                or not price or price <= 5000 or not timely(str(c.get("sale_date"))+"T00:00:00+00:00", now, 186*24)):
            continue
        sales[addr] = price
        urls.add(url)
    arv = money(uw.get("arv"))
    if len(sales) < 3 or not arv or arv <= 0 or arv > median(sales.values()):
        return "unsupported_arv"
    bp, cost = money(d.get("buyer_price")), money(d.get("contract_price"))
    rehab, fees = money(uw.get("rehab")), money(review.get("assignment_costs"))
    soft = money(review.get("buyer_costs_including_resale"))
    if any(x is None or x <= 0 for x in (bp, cost, rehab, soft)) or fees is None or fees < 0:
        return "incomplete_costs"
    for k, val in (("buyer_price", bp), ("contract_price", cost), ("rehab", rehab), ("arv", arv)):
        if money(review.get(k)) != val:
            return "changed_since_review"
    for name in ("net_spread", "expected_spread"):
        value = uw.get(name, d.get(name))
        if value is not None and (money(value) is None or money(value) < 0):
            return "negative_spread"
    if bp - cost - fees < 5000 or arv < 1.18 * (bp + rehab + soft):
        return "insufficient_margin"
    return ""


def acknowledgment(item):
    if item.get("attachments") or item.get("scenario") != "AMBIGUOUS":
        return False
    subject = str(item.get("subject") or "")
    if not re.search(r"\bcancel(?:led|ed)?\b.*\b(?:walkthrough|showing|appointment)\b", subject, re.I):
        return False
    body = str(item.get("their") or "").strip()
    return bool(re.fullmatch(r"(?:received|understood|ok)[,.! ]+i (?:will not|won['’]t) be there(?: tomorrow)?[.! ]*", body, re.I))


def offer_hold(deal, price):
    """Only a reviewed, funded exit can support an automated seller number."""
    if stopped(deal) or deal.get("assignment_allowed") is not True:
        return "assignment_or_review_hold"
    cost = money(price)
    fees = money(deal.get("assignment_costs"))
    cash = money(deal.get("unrestricted_cash"))
    emd = money(deal.get("emd_required"))
    if not cost or cost < 0 or fees is None or fees < 0:
        return "missing_costs"
    if cash is None or emd is None or emd < 0 or cash < emd:
        return "deposit_not_covered"
    if emd and deal.get("emd_refundable") is not True:
        return "refund_not_verified"
    buyers = deal.get("buyers")
    if not isinstance(buyers, dict):
        return "no_confirmed_buyer_number"
    for b in buyers.values():
        if (not isinstance(b, dict) or b.get("withdrawn") or b.get("anti_circumvention_confirmed") is not True
                or b.get("pof_verified") is not True or not b.get("commitment_message_id")):
            continue
        if (money(b.get("committed_price")) or 0) - cost - fees >= 5000:
            return ""
    return "no_funded_buyer_at_required_spread"


def sms_permission(record, *, program, reply, active):
    """A recent inbound can support a direct answer, never a new campaign."""
    if record and str(record["consent_source"] or "").lower() in {"inbound_stop", "revoked", "opt_out"}:
        return False
    documented = bool(record and record["sms_permitted"] and str(record["consent_source"] or "").strip()
                      and str(record["consent_source"]).strip().lower() not in {"unknown", "inbound_session", "public", "scraped"})
    return documented or (reply and active and not program)


def prospect_hold(subject, body):
    text = f"{subject} {body}"
    return text_hold(text) or ("quoted terms require a reviewed deal" if re.search(
        r"(?i)\$\s*\d|\b\d+(?:\.\d+)?\s*k\b|\b(?:earnest money|emd|proof of funds|funds in hand)\b", text) else "")
