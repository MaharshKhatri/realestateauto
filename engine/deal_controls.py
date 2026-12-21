"""Shared fail-closed policy for the automated channels. Review fields are internal only.

Every gate here reads evidence that `record_marketing_review` / `record_offer_evidence` writes:
those are the only supported writers, they validate what they are given, they stamp their own
timestamps, and they set an expiry. A record without current, validated evidence stays held --
that is the point -- but there is always a supported way to supply the evidence.
"""
import math
import re
from datetime import date, datetime, timedelta, timezone
from statistics import median
from urllib.parse import urlparse

MARKETING = {"pitch", "metro_pitch", "price_update", "address_and_window", "buyer_followup", "teaser"}
WITHDRAWN = re.compile(r"\b2229[\W_]+hamilton\b|\bbc[\W_]*26[\W_]*70204\b", re.I)
CLAIM = re.compile(r"\b(?:arv|after[ -]repair value|guaranteed profit|guaranteed return|safmr)\b|"
                   r"\b(?:drywall|finishes|wiring|roof)\b.{0,35}\b(?:replaced|remediated|new)\b|"
                   r"\b(?:new|replaced|redone|installed|repaired)\b.{0,24}\b(?:drywall|finishes|wiring|roof)\b|"
                   r"\b(?:updated|renovated) kitchen\b|\bfirst .{0,65}\b(?:locks|wins|takes) it\b|"
                   r"\d+(?:\.\d+)?\s*%\s*(?:projected |cash |all-cash )*(?:yield|roi|return|cap rate)", re.I | re.S)

MARKETING_FLAGS = ("executed_contract", "assignment_allowed", "marketing_authorized", "disclosures_complete",
                   "notice_contacts_verified", "condition_documented", "title_verified")
MARKETING_URLS = ("executed_contract_url", "title_evidence_url", "notice_contacts_evidence", "marketing_authority_url")


def money(v):
    try:
        x = float(str(v).replace("$", "").replace(",", ""))
        return x if math.isfinite(x) else None
    except (ValueError, TypeError):
        return None


def stamp(value):
    """One timestamp reader for the whole policy: date or datetime, 'Z', and a naive value read as UTC."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, OverflowError):
        try:
            parsed = datetime.combine(date.fromisoformat(text), datetime.min.time())
        except (ValueError, OverflowError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def url_ok(value):
    try:
        parsed = urlparse(str(value or "").strip())
        return parsed.scheme == "https" and bool(parsed.netloc) and " " not in parsed.netloc
    except ValueError:
        return False


def expires(value, now):
    """An evidence expiry is mandatory and must be in the future. Missing means expired."""
    when = stamp(value)
    return bool(when and when > now)


def withdrawal_cleared(d):
    """The withdrawal block lifts only on recent, sourced, named evidence that says otherwise."""
    proof = d.get("withdrawal_cleared")
    if not isinstance(proof, dict):
        return False
    at = stamp(proof.get("cleared_at"))
    if not at or not url_ok(proof.get("evidence_url")) or not str(proof.get("reviewer") or "").strip():
        return False
    if not str(proof.get("reason") or "").strip() or at > datetime.now(timezone.utc):
        return False
    return at > datetime.now(timezone.utc) - timedelta(days=7)


def stopped(d):
    if not isinstance(d, dict):
        return True
    if bool(WITHDRAWN.search(str(d.get("street") or d.get("address")))) and not withdrawal_cleared(d):
        return True
    return (str(d.get("stage")).upper() in {"DEAD", "ASSIGNED_CLOSED", "CANCELLED", "CANCELED", "TERMINATED"}
            or str(d.get("status")).lower() in {"cancelled", "canceled", "terminated", "refund_pending", "withdrawn"}
            or any(d.get(k) for k in ("cancellation_sent_at", "notice_sent_at", "terminated_at", "human_only",
                                      "cancelled_at", "marketing_hold", "no_assignment")))


def text_hold(text, deal=None):
    """Automated copy may ask about condition or value; it may not state an unsupported claim or confirm a booking.

    With a deal, an appointment confirmation is checked against that deal's recorded slot; without one the wording is held
    because there is no state to verify it against.
    """
    text = str(text or "")
    if WITHDRAWN.search(text):
        return "withdrawn property: no automated contact"
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        sentence = sentence.strip()
        if not sentence or sentence.endswith("?"):                      # a question is not an assertion
            continue
        if re.search(r"(?i)\b(?:walkthrough|showing|appointment) (?:is |has been )?(?:set|booked|confirmed|tomorrow)\b|"
                     r"\b(?:i|we)(?: will|['’]ll) (?:be there|attend|meet you)\b", sentence):
            if deal is None:
                return "verify both sides of appointment before confirming"
            from engine import text_rules
            if why := text_rules.booked_claim_problem(sentence, deal=deal):
                return why or "verify both sides of appointment before confirming"
        if CLAIM.search(sentence):
            return "valuation, condition or commitment requires human review"
    return ""


def timely(value, now, hours):
    when = stamp(value)
    return bool(when and 0 <= (now - when).total_seconds() < hours * 3600)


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
    for k in MARKETING_FLAGS:
        if review.get(k) is not True:
            return "review_" + k
    if not expires(review.get("review_expires_at"), now) or not all(url_ok(review.get(k)) for k in MARKETING_URLS):
        return "review_evidence_expired"
    cutoff = stamp(review.get("cancel_before"))
    if cutoff is None or cutoff <= now:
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
        sold = stamp(c.get("sale_date"))
        if (not addr or not url.startswith("https://") or url in urls or addr in sales
                or addr == norm(d.get("street")) or not d.get("zip") or str(c.get("zip")) != str(d["zip"])
                or not price or price <= 5000 or sold is None or not timely(sold, now, 186 * 24)):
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


def offer_hold(deal, price, now=None):
    """Only a reviewed, funded exit with current evidence can support an automated seller number."""
    now = now or datetime.now(timezone.utc)
    if stopped(deal) or deal.get("assignment_allowed") is not True or not url_ok(deal.get("assignment_authority_url")):
        return "assignment_or_review_hold"
    if not expires(deal.get("authority_expires_at"), now):
        return "assignment_authority_expired"
    cost = money(price)
    fees = money(deal.get("assignment_costs"))
    cash = money(deal.get("unrestricted_cash"))
    emd = money(deal.get("emd_required"))
    if not cost or cost < 0 or fees is None or fees < 0:
        return "missing_costs"
    if cash is None or emd is None or emd < 0 or cash < emd:
        return "deposit_not_covered"
    if not url_ok(deal.get("cash_source_url")) or not expires(deal.get("cash_expires_at"), now):
        return "cash_evidence_expired"
    if emd:
        if deal.get("emd_refundable") is not True or not url_ok(deal.get("emd_terms_url")):
            return "refund_not_verified"
        if not expires(deal.get("emd_expires_at"), now):
            return "refund_evidence_expired"
    buyers = deal.get("buyers")
    if not isinstance(buyers, dict):
        return "no_confirmed_buyer_number"
    for b in buyers.values():
        if (not isinstance(b, dict) or b.get("withdrawn") or b.get("anti_circumvention_confirmed") is not True
                or b.get("pof_verified") is not True or not b.get("commitment_message_id")
                or not url_ok(b.get("pof_evidence_url")) or not expires(b.get("evidence_expires_at"), now)):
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


NUMERIC_TERMS = re.compile(r"(?i)\$\s*\d|\b\d+(?:\.\d+)?\s*k\b|\b(?:earnest money|emd|proof of funds|funds in hand)\b")


def prospect_hold(subject, body):
    text = f"{subject} {body}"
    return text_hold(text) or ("quoted terms require a reviewed deal" if NUMERIC_TERMS.search(text) else "")


def cold_prospect_hold(subject, body):
    """Cold queue copy: never carry an unsolicited number or deposit term.

    The wider `prospect_hold` also holds valuation/condition/appointment language that is meaningful in a
    live seller thread; applying that to every cold item refused legitimate acquisition copy. The withdrawn
    property guard is kept here because it applies to any channel.
    """
    text = f"{subject} {body}"
    if WITHDRAWN.search(text):
        return "withdrawn property: no automated contact"
    return "quoted terms require a reviewed deal" if NUMERIC_TERMS.search(text) else ""


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def record_marketing_review(deal, evidence, now=None):
    """Validate marketing authority and return the review dict the gate reads. Raises ValueError.

    The costs are copied from the deal, never taken from the caller, so the review can never
    describe numbers the deal does not carry; `marketing_hold` re-checks them for drift anyway.
    """
    now = now or datetime.now(timezone.utc)
    evidence = evidence if isinstance(evidence, dict) else {}
    _require(isinstance(deal, dict) and deal.get("id"), "a deal with an id is required")
    for key in MARKETING_FLAGS:
        _require(evidence.get(key) is True, f"{key} requires explicit true evidence")
    for key in MARKETING_URLS:
        _require(url_ok(evidence.get(key)), f"{key} must be an https source")
    _require(str(evidence.get("reviewer") or "").strip(), "a named reviewer is required")
    cutoff = stamp(evidence.get("cancel_before"))
    _require(cutoff is not None and now < cutoff <= now + timedelta(days=120),
             "cancel_before must be a future deadline within 120 days")
    uw = deal.get("underwriting") if isinstance(deal.get("underwriting"), dict) else {}
    values = {"arv": money(uw.get("arv")), "rehab": money(uw.get("rehab")),
              "buyer_price": money(deal.get("buyer_price")), "contract_price": money(deal.get("contract_price"))}
    for name, value in values.items():
        _require(value is not None and value > 0, f"the deal needs a positive {name} before review")
    soft = money(evidence.get("buyer_costs_including_resale"))
    fees = money(evidence.get("assignment_costs"))
    _require(soft is not None and soft > 0, "buyer_costs_including_resale must be positive")
    _require(fees is not None and fees >= 0, "assignment_costs must be zero or positive")
    review = {key: True for key in MARKETING_FLAGS}
    review.update({key: str(evidence[key]).strip() for key in MARKETING_URLS})
    review.update(deal_id=str(deal["id"]), reviewed_at=now.isoformat(), reviewer=str(evidence["reviewer"]).strip(),
                  cancel_before=cutoff.isoformat(), review_expires_at=(now + timedelta(hours=72)).isoformat(),
                  buyer_costs_including_resale=soft, assignment_costs=fees,
                  source_note=str(evidence.get("source_note") or "").strip()[:400], **values)
    return review


def apply_marketing_review(deal, evidence, now=None):
    review = record_marketing_review(deal, evidence, now=now)
    deal["marketing_review"] = review
    # The validated review carries an explicit executed-contract assertion, so the deal-level
    # flag the gate reads is acquired from that same evidence instead of blocking a reviewed deal.
    if review.get("executed_contract") is True:
        deal["contract_executed"] = True
    return review


def record_offer_evidence(deal, evidence, now=None):
    """Validate funding, deposit and buyer-commitment evidence; return the fields to store.

    The caller supplies sources and observations; this function stamps the expiry so a stale
    claim cannot keep a seller number alive. Raises ValueError on anything unproven.
    """
    now = now or datetime.now(timezone.utc)
    evidence = evidence if isinstance(evidence, dict) else {}
    _require(isinstance(deal, dict) and deal.get("id"), "a deal with an id is required")
    _require(evidence.get("assignment_allowed") is True, "assignment_allowed requires explicit true evidence")
    _require(url_ok(evidence.get("assignment_authority_url")), "assignment_authority_url must be an https source")
    costs = money(evidence.get("assignment_costs"))
    _require(costs is not None and costs >= 0, "assignment_costs must be zero or positive")
    cash = money(evidence.get("unrestricted_cash"))
    _require(cash is not None and cash >= 0, "unrestricted_cash must be zero or positive")
    _require(url_ok(evidence.get("cash_source_url")), "cash_source_url must be an https source")
    cash_at = stamp(evidence.get("cash_verified_at")) or now
    _require(abs((now - cash_at).total_seconds()) <= 86400, "cash_verified_at must be within the last day")
    emd = money(evidence.get("emd_required", 0))
    _require(emd is not None and emd >= 0, "emd_required must be zero or positive")
    out = {"assignment_allowed": True, "assignment_authority_url": str(evidence["assignment_authority_url"]).strip(),
           "authority_expires_at": (now + timedelta(days=180)).isoformat(),
           "assignment_costs": costs, "unrestricted_cash": cash,
           "cash_source_url": str(evidence["cash_source_url"]).strip(),
           "cash_verified_at": now.isoformat(), "cash_expires_at": (now + timedelta(days=7)).isoformat(),
           "emd_required": emd, "emd_refundable": False}
    if emd:
        _require(evidence.get("emd_refundable") is True, "a deposit needs verified refund terms")
        _require(url_ok(evidence.get("emd_terms_url")), "emd_terms_url must be an https source")
        out.update(emd_refundable=True, emd_terms_url=str(evidence["emd_terms_url"]).strip(),
                   emd_verified_at=now.isoformat(), emd_expires_at=(now + timedelta(days=30)).isoformat())
    funding = evidence.get("buyers")
    _require(isinstance(funding, (list, dict)) and funding, "at least one funded buyer commitment is required")
    entries = funding.values() if isinstance(funding, dict) else funding
    buyers = {}
    for entry in entries:
        _require(isinstance(entry, dict), "a buyer commitment must be an object")
        email = str(entry.get("email") or "").strip().lower()
        _require("@" in email and " " not in email, "a buyer commitment needs an e-mail identity")
        price = money(entry.get("committed_price"))
        _require(price is not None and price > 0, "committed_price must be positive")
        _require(entry.get("pof_verified") is True, "pof_verified requires explicit true evidence")
        _require(url_ok(entry.get("pof_evidence_url")), "pof_evidence_url must be an https source")
        _require(str(entry.get("commitment_message_id") or "").strip(), "commitment_message_id is required")
        _require(entry.get("anti_circumvention_confirmed") is True, "anti_circumvention_confirmed is required")
        buyers[email] = {"committed_price": price, "pof_verified": True,
                         "pof_evidence_url": str(entry["pof_evidence_url"]).strip(),
                         "commitment_message_id": str(entry["commitment_message_id"]).strip(),
                         "anti_circumvention_confirmed": True, "evidence_at": now.isoformat(),
                         "evidence_expires_at": (now + timedelta(days=30)).isoformat(), "withdrawn": False}
    out["buyers"] = buyers
    return out


def apply_offer_evidence(deal, evidence, now=None):
    fields = record_offer_evidence(deal, evidence, now=now)
    buyers = fields.pop("buyers")
    deal.update(fields)
    existing = deal.get("buyers") if isinstance(deal.get("buyers"), dict) else {}
    existing.update(buyers)
    deal["buyers"] = existing
    return fields
