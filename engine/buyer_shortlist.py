"""v6.5 Part B: a matched, contacted buyer shortlist exists BEFORE a seller accepts.

    score           score(buyer, deal, now) -> (points, reasons): a pure function of the two records. ZIP 25 / city 15 / metro 8, price band
                    20 (partial 10), product 10, rehab 10, recency in this metro 15 / 8 / 4, replied to us before 10, proof of funds on file
                    10, a reachable channel 5, a verified cash buyer (recorded purchases, a stated buy box or a reply) 15; a brokerage / agent
                    contact (realty / realtygroup / realtors domain or name, agent / broker role) not tagged as a buyer -20; minus 100 for a pass on this deal, a stop (DNC / bounced / opted out), do_not_cold_email, or
                    SIGNED_DEALS_ONLY before the deal is under contract. Every number in a reason comes from the record.
    refresh         a WARM deal (a seller number, a counter, "make an offer", or our offer in writing: buyer_targets.active without its
                    "any reply in 21 days" clause) keeps its top 15 local buyers in the deal ledger (deal["shortlist"]); rebuilt when the
                    buyer registry changes or after 12 hours. Nothing is sent here.
    prewarm         once per buyer per deal, only once our offer is in writing: the top 5 get a price-free buy-box confirm ("I may have a
                    <product> in <city> in the $X-$Y range soon. Still buying there, and at what all-in?"; buy-box only in MI / AL; nothing
                    in PA or a blocked state). E-mail through the deal-action dispatcher (desk_dispatch: stop list, risky / dead domain,
                    verifier, CAN-SPAM footer, anti-circumvention guard, the mailbox caps); a text only to an SMS-permitted buyer, through
                    sms_transport (consent, sticky sender, quiet hours, brakes, the brand cap).
    blast           on acceptance (accepted_at) or BUYER_HUNT (buyer_hunt_at) newer than shortlist_blast_at: the stored shortlist's top 10
                    get the metro teaser at once, ahead of every other action, in the same runner cycle (tick_priority_desk calls
                    blast_due before its metro dispatch). The metro blast follows for everyone else (acceptance_blast). METRO_BLAST_ENABLED
                    off stops it, like every metro blast.
    sla             [BUYER-SLA] once at 24 h after acceptance with zero buyer replies, once at 48 h with no confirmed buyer (the top 3
                    shortlist buyers with their channels so the operator can call); inspection days left in the subject.
    telemetry       buyer_match rows (shortlist size, minutes from acceptance to the first buyer contacted and to the first buyer reply):
                    counts and minutes only.

No street, ZIP, agent or exact price ever goes to a buyer before "Confirmed"; a passed buyer never hears about that deal again; no cap or gap is
raised (every send goes through the existing paths).

CLI (dry by default; nothing is sent without --send):
    python -m engine.buyer_shortlist --deal <key or street> [--json]
    python -m engine.buyer_shortlist --refresh-all [--json] [--send]
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from engine import deal_ledger, desk_state  # noqa: E402

LOGGER = logging.getLogger(__name__)
SHORTLIST_SIZE = 25         # v7.5 (operator 2026-12-13): a BUYER_HUNT deal's shortlist holds 25 (was 15); a signed deal's is uncapped
PREWARM_TOP = 5
BLAST_TOP = 10
CLEAR_SHORTLISTS_24H = True  # v7.8: clear 100% of UNDER_CONTRACT / BUYER_HUNT shortlists within 24h instead of stopping at BLAST_TOP=10
REBUILD_AFTER = timedelta(hours=12)
SLA_NO_REPLY = timedelta(hours=24)
SLA_NO_CONFIRM = timedelta(hours=48)
BUY_BOX_ONLY_STATES = {"MI", "AL"}            # the operator's rule on top of the state gate's no_property_marketing
CLOSED = {"DEAD", "ASSIGNED_CLOSED"}
_ZIP = re.compile(r"\b\d{5}\b")
_EXACT_PRICE = re.compile(r"\$\s*\d{1,3}(?:,\d{3})+(?!\s*[kK])|\$\s*\d{4,}")
_MULTI = re.compile(r"\b(?:duplex|triplex|fourplex|quadplex|2-4|two[- ]family|multi[- ]?family|multi[- ]?unit|units?\b)", re.I)
_SFH = re.compile(r"\b(?:single[- ]family|sfh|sfr|houses?|homes?)\b", re.I)
_HEAVY = re.compile(r"\b(?:heavy|full gut|gut|major rehab|full rehab|fixer|distress(?:ed)?|any condition|as[- ]is|teardown)\b", re.I)
_LIGHT = re.compile(r"\b(?:light|cosmetic|turn[- ]?key|move[- ]in)\b", re.I)
_MEDIUM = re.compile(r"\b(?:medium|moderate|mid)\b", re.I)
# v6.6 buyer quality: a brokerage-looking contact (realty / realtygroup / realtors domain, or an agent / broker role) that only matches
# on ZIP ranks below every verified cash buyer, unless the record is tagged as a buyer.
_BROKERAGE_DOMAIN = re.compile(r"(?:realty|realtygroup|realtors?|brokerage)", re.I)
_AGENT_ROLE = re.compile(r"\b(?:agent|realtor|broker(?:age)?|listing|team lead|salesperson)\b", re.I)
_BUYER_TAG = re.compile(r"\b(?:cash[ _-]?buyer|buyer|investor[ _-]?buyer|flipper|landlord)\b", re.I)
VERIFIED_BONUS = 15
BROKERAGE_PENALTY = 20


# -- record reading (pure) ------------------------------------------------------------------------------------------------------------
def _amount(value: Any) -> float:
    try:
        return float(deal_ledger._amount(value))
    except Exception:                                                # noqa: BLE001
        return 0.0


def _when(value: Any) -> datetime | None:
    try:
        out = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    if out and out.tzinfo is None:
        out = out.replace(tzinfo=timezone.utc)
    return out


def buyer_id(buyer: dict[str, Any]) -> str:
    email = str(buyer.get("email") or "").strip().lower()
    return email if "@" in email else deal_ledger.digits(buyer.get("phone"))


def _text(buyer: dict[str, Any]) -> str:
    box = buyer.get("box")
    if isinstance(box, dict):
        box = " ".join(str(v) for v in box.values())
    return f"{buyer.get('market') or ''} {box or ''} {buyer.get('buy_box') or ''}"


def buyer_zips(buyer: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for field in ("zips", "allowed_zips"):
        value = buyer.get(field)
        if isinstance(value, (list, tuple, set)):
            out |= {str(z)[:5] for z in value if re.fullmatch(r"\d{5}", str(z)[:5])}
    return out | set(_ZIP.findall(_text(buyer)))


def deal_city(deal: dict[str, Any]) -> str:
    return str(deal.get("city") or str(deal.get("market") or "").split(",")[0]).strip()


def deal_metro(deal: dict[str, Any]) -> str:
    return str(deal.get("market") or "").split(",")[0].strip()


def deal_product(deal: dict[str, Any]) -> str:
    units = deal.get("unit_beds") or []
    try:
        count = int(deal.get("units") or 0)
    except (TypeError, ValueError):
        count = 0
    text = " ".join(str(deal.get(k) or "") for k in ("property_type", "description", "teaser"))
    if len(units) >= 2 or 2 <= count <= 4 or re.search(r"\b(?:duplex|triplex|fourplex|multi[- ]?family|2-4 unit)\b", text, re.I):
        return "multi"
    if count == 1 or re.search(r"\bsingle[- ]family\b", text, re.I):
        return "sfh"
    return ""


def buyer_products(buyer: dict[str, Any]) -> set[str]:
    if buyer.get("multifamily_only"):
        return {"multi"}
    text = _text(buyer)
    out = set()
    if _MULTI.search(text):
        out.add("multi")
    if _SFH.search(text):
        out.add("sfh")
    return out


def deal_rehab(deal: dict[str, Any]) -> str:
    under = deal.get("underwriting") or {}
    text = " ".join(str(v or "") for v in (deal.get("rehab"), deal.get("rehab_level"), under.get("rehab_scope"), under.get("rehab_tier"),
                                            under.get("scope")))
    if _HEAVY.search(text) or re.search(r"\b(?:structural)\b", text, re.I):
        return "heavy"
    if _MEDIUM.search(text):
        return "medium"
    if _LIGHT.search(text):
        return "light"
    return ""


def buyer_rehab(buyer: dict[str, Any]) -> set[str]:
    text = _text(buyer)
    if re.search(r"\b(?:any condition|fixer|distress(?:ed)?|full gut|gut|heavy)\b", text, re.I):
        return {"light", "medium", "heavy"}
    out = set()
    if _MEDIUM.search(text) or re.search(r"\brehab\b", text, re.I):
        out |= {"light", "medium"}
    if _LIGHT.search(text):
        out.add("light")
    return out


def buyer_band(buyer: dict[str, Any]) -> tuple[float, float]:
    lo = _amount(buyer.get("price_min") or buyer.get("min_price"))
    hi = _amount(buyer.get("max_price") or buyer.get("all_in") or buyer.get("price_max"))
    return lo, hi


def deal_basis(deal: dict[str, Any]) -> float:
    """The buyer basis: what the end buyer pays (our contract + fee), as stored by the metro blast / shortlist refresh."""
    return _amount(deal.get("buyer_price") or deal.get("buyer_basis"))


def under_contract(deal: dict[str, Any]) -> bool:
    return deal.get("stage") in {"UNDER_CONTRACT", "ASSIGNED_CLOSED"} or bool(deal.get("signed_assignable_agreement_id"))


def signed_only(buyer: dict[str, Any]) -> bool:
    return bool(buyer.get("signed_deals_only") or buyer.get("signed_only")
                or str(buyer.get("outreach_class") or "").upper() == "SIGNED_DEALS_ONLY")


def passed(buyer: dict[str, Any], deal: dict[str, Any]) -> bool:
    row = (deal.get("buyers") or {}).get(buyer_id(buyer)) or {}
    return bool(row.get("withdrawn") or str(deal.get("id") or "") in {str(x) for x in buyer.get("passed_deals") or ()})


def tagged_buyer(buyer: dict[str, Any]) -> bool:
    """An explicit buyer tag: tags / tagged_buyer / cash_buyer, or a buyer role that is not also an agent role."""
    tags = buyer.get("tags") or ()
    tags = [tags] if isinstance(tags, str) else list(tags)
    if buyer.get("tagged_buyer") or buyer.get("cash_buyer") or any(_BUYER_TAG.search(str(t)) for t in tags):
        return True
    role = str(buyer.get("role") or "")
    return bool(_BUYER_TAG.search(role) and not _AGENT_ROLE.search(role))


def buyer_evidence(buyer: dict[str, Any]) -> list[str]:
    """Why this contact is a verified cash buyer: recorded closings, a buy box they stated, or a reply to us (empty = none)."""
    out = []
    try:
        closings = int(float(buyer.get("purchases") or buyer.get("closings") or 0))
    except (TypeError, ValueError):
        closings = 0
    if closings > 0:
        out.append(f"{closings} recorded purchase{'s' if closings != 1 else ''}")
    elif _when(buyer.get("last_purchase")):
        out.append("a recorded purchase")
    # their own words only (a buy box read from their reply, or an all-in they gave); a scout's researched box is not a statement
    if buyer.get("buy_box_received_at") or buyer.get("all_in") or str(buyer.get("box_source") or "").lower() == "buyer":
        out.append("a stated buy box")
    if buyer.get("replied_before"):
        out.append("replied to us before")
    return out


def brokerage_like(buyer: dict[str, Any]) -> bool:
    """A brokerage / agent contact: a realty-style e-mail domain, a Realty / Realtors name, or an agent / broker role."""
    email = str(buyer.get("email") or "").lower()
    domain = email.rsplit("@", 1)[-1] if "@" in email else ""
    return bool(domain and _BROKERAGE_DOMAIN.search(domain.split(".")[0])
                or re.search(r"\b(?:realty|realtors?|realty group|brokerage)\b", str(buyer.get("name") or ""), re.I)
                or _AGENT_ROLE.search(str(buyer.get("role") or "")) and not tagged_buyer(buyer))


def money(value: float) -> str:
    return f"${value:,.0f}"


def score(buyer: dict[str, Any], deal: dict[str, Any], now: datetime | None = None) -> tuple[int, list[str]]:
    """Points and the reasons behind them (pure: reads only the two records and `now`)."""
    now = now or datetime.now(timezone.utc)
    points, reasons = 0, []
    zip_code = str(deal.get("zip") or "")[:5]
    city, metro = deal_city(deal), deal_metro(deal)
    text = _text(buyer).lower()
    local = 0
    if zip_code and zip_code in buyer_zips(buyer):
        local = 25
        reasons.append(f"same ZIP {zip_code} (+25)")
    elif city and re.search(r"\b" + re.escape(city.lower()) + r"\b", text):
        local = 15
        reasons.append(f"same city {city} (+15)")
    elif metro and metro.lower() != city.lower() and re.search(r"\b" + re.escape(metro.lower()) + r"\b", text):
        local = 8
        reasons.append(f"same metro {metro} (+8)")
    points += local
    basis = deal_basis(deal)
    lo, hi = buyer_band(buyer)
    if basis and hi:
        if lo <= basis <= hi:
            points += 20
            reasons.append(f"buyer basis {money(basis)} inside their band {money(lo)}-{money(hi)} (+20)")
        elif lo * 0.85 <= basis <= hi * 1.15:
            points += 10
            reasons.append(f"buyer basis {money(basis)} near their band {money(lo)}-{money(hi)} (partial +10)")
    product = deal_product(deal)
    if product and product in buyer_products(buyer):
        points += 10
        reasons.append(f"product fit: {'2-4 unit' if product == 'multi' else 'single-family'} (+10)")
    rehab = deal_rehab(deal)
    if rehab and rehab in buyer_rehab(buyer):
        points += 10
        reasons.append(f"rehab fit: {rehab} (+10)")
    last = _when(buyer.get("last_purchase"))
    if local and last:
        days = (now - last).days
        bonus = 15 if days <= 90 else 8 if days <= 180 else 4 if days <= 365 else 0
        if bonus:
            points += bonus
            reasons.append(f"bought in this metro {days} days ago (last purchase {str(buyer['last_purchase'])[:10]}) (+{bonus})")
    if buyer.get("replied_before"):
        points += 10
        reasons.append("replied to us before (+10)")
    if buyer.get("pof_on_file"):
        points += 10
        reasons.append("proof of funds on file (+10)")
    if evidence := buyer_evidence(buyer):
        points += VERIFIED_BONUS
        reasons.append(f"verified cash buyer: {', '.join(evidence)} (+{VERIFIED_BONUS})")
    if brokerage_like(buyer) and not tagged_buyer(buyer):
        points -= BROKERAGE_PENALTY
        reasons.append(f"brokerage / agent contact, not tagged as a buyer (-{BROKERAGE_PENALTY})")
    email_ok = "@" in str(buyer.get("email") or "") and str(buyer.get("email_verdict") or "SAFE_TO_EMAIL").upper().startswith("SAFE")
    if email_ok or buyer.get("sms_permitted"):
        points += 5
        reasons.append("reachable: " + ("verified e-mail" if email_ok else "SMS-permitted phone") + " (+5)")
    if passed(buyer, deal):
        points -= 100
        reasons.append("passed on this deal (-100)")
    if buyer.get("do_not_contact") or buyer.get("suppressed"):
        points -= 100
        reasons.append("on a stop list: DNC / bounced / opted out (-100)")
    if buyer.get("do_not_cold_email"):
        points -= 100
        reasons.append("do_not_cold_email (-100)")
    if signed_only(buyer) and not under_contract(deal):
        points -= 100
        reasons.append("SIGNED_DEALS_ONLY and the deal is not under contract (-100)")
    return points, reasons


# -- deal state ----------------------------------------------------------------------------------------------------------------------
def written_offer(deal: dict[str, Any]) -> bool:
    return bool(deal_ledger.offers_made(deal))


def warm(deal: dict[str, Any], now: datetime) -> bool:
    """A seller number / counter / "make an offer", or our offer in writing (buyer_targets.active without the plain-reply clause)."""
    from engine import buyer_first, buyer_targets
    if deal.get("stage") in CLOSED:
        return False
    if buyer_first.ready(deal):
        return True
    facts = deal.get("facts") or {}
    return bool(buyer_targets.under_contract(deal) or deal.get("stage") in buyer_targets.LIVE_STAGES or deal.get("offer_engaged")
                or written_offer(deal) or _amount(facts.get("price_floor")) or deal.get("make_an_offer"))


def marketing(deal: dict[str, Any]) -> str:
    """"allowed", "buy_box_only" or "none" (the state gate; MI / AL always buy-box only; PA and blocked states none)."""
    state = str(deal.get("state") or "").upper()
    if not state:
        return "none"
    try:
        from engine import ai_negotiator
        value = ai_negotiator.state_info(state, deal)["buyer_marketing"]
    except Exception:                                                # noqa: BLE001 - an unreadable gate markets nothing
        return "none"
    if state == "PA" or value == "none":
        return "none"
    return "buy_box_only" if state in BUY_BOX_ONLY_STATES else value


def label(key: str, deal: dict[str, Any]) -> str:
    return ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or key


# -- the candidate pool (impure: registry, POF index, SMS ledger, stop lists) --------------------------------------------------------
def _registry() -> list[dict[str, Any]]:
    try:
        from engine import anthropic_dispo_brain
        return [dict(r) for r in anthropic_dispo_brain.registry()]
    except Exception:                                                # noqa: BLE001
        try:
            from engine import ceo_negotiator
            return [dict(r) for r in ceo_negotiator.load_buyers()]
        except Exception:                                            # noqa: BLE001
            return []


def registry_signature(buyers: list[dict[str, Any]]) -> str:
    blob = json.dumps(sorted((buyer_id(b), json.dumps(b, sort_keys=True, default=str)) for b in buyers), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _pof_ids() -> set[str]:
    try:
        from engine import pof
        return set((pof.index().get("files") or {}).keys())
    except Exception:                                                # noqa: BLE001
        return set()


def sms_permitted(phone: str) -> bool:
    if not phone:
        return False
    try:
        from engine import sms_transport
        book = sms_transport.ledger()
        contact = book.get_contact(phone)
        return bool(contact and contact.sms_permitted and contact.consent_source and not book.is_suppressed(phone))
    except Exception:                                                # noqa: BLE001
        return False


def _suppressed(buyer: dict[str, Any], now: datetime) -> bool:
    email = str(buyer.get("email") or "").strip().lower()
    try:
        from engine.auto_negotiator import _na
        na = _na()
        if email and na.suppression_reason(email, now):
            return True
        phone = deal_ledger.digits(buyer.get("phone"))
        if phone and getattr(na, "is_suppressed", None) and na.is_suppressed(na.load_state(), phone):
            return True
    except Exception:                                                # noqa: BLE001 - can't read the stop list: treat as stopped
        return True
    return False


def pool(deals: dict[str, Any], registry: list[dict[str, Any]] | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
    """Every buyer we could shortlist: the registry plus every deal's own buyers, merged by e-mail / phone, with the flags score() reads."""
    now = now or datetime.now(timezone.utc)
    registry = _registry() if registry is None else registry
    merged: dict[str, dict[str, Any]] = {}
    for row in registry:
        if bid := buyer_id(row):
            merged[bid] = {**merged.get(bid, {}), **row}
    replied: set[str] = set()
    for deal in deals.values():
        for who, b in (deal.get("buyers") or {}).items():
            if not isinstance(b, dict):
                continue
            if b.get("interested") or b.get("replied_at") or b.get("anti_circumvention_confirmed"):
                replied.add(who.lower())
            if b.get("qualified") and not b.get("withdrawn"):
                row = {"email": who if "@" in who else "", "phone": b.get("phone") or ("" if "@" in who else who),
                       "name": b.get("name"), "market": deal.get("market") or deal.get("city"), "box": b.get("box") or "",
                       "signed_deals_only": b.get("signed_deals_only"), "max_price": b.get("max_price")}
                if bid := buyer_id(row):
                    merged[bid] = {**row, **merged.get(bid, {})}
    pofs = _pof_ids()
    try:
        from engine import pof
        who_hash = pof._who
    except Exception:                                                # noqa: BLE001
        who_hash = None
    out = []
    for bid, row in merged.items():
        email = str(row.get("email") or "").lower()
        row = {**row, "id": bid,
               "replied_before": bool(row.get("replied_before") or row.get("buy_box_received_at") or row.get("replied_at")
                                      or bid in replied or email in replied),
               "pof_on_file": bool(row.get("pof_on_file") or (who_hash and email and who_hash(email) in pofs)),
               "sms_permitted": bool(row.get("sms_permitted") or sms_permitted(deal_ledger.digits(row.get("phone")))),
               "suppressed": bool(row.get("suppressed") or _suppressed(row, now))}
        out.append(row)
    from engine import deal_routing
    if deal_routing.ENABLED:                                         # v8.1 item 3: one row per buyer identity (one LLC, two spellings)
        out = deal_routing.dedupe(out)
    return out


# v7.0b (2026-12-11: three warm deals had 15-buyer shortlists and 0 pitches, every one skipped "buy_box_mismatch"): the shortlist keeps
# only buyers deal_ledger.fits_buyer accepts (with the deal's own record of that buyer laid over the registry row), so the slots go to
# buyers the dispatcher will really pitch.
FIT_FILTER = True
FIT_VERSION = 3             # v7.0c: a shortlist built before this version of the fit filter is rebuilt at once (not after 12 hours)


# 2026-12-12 (a Columbus deal: 7 of 15 shortlisted buyers were phone-only landlines, every text refused with Telnyx 40021): a phone-only
# buyer whose number is on the SMS dead-number list takes no shortlist slot.
SKIP_TEXT_DEAD = True


def _text_dead(phone: str) -> bool:
    try:
        from engine import sms_transport
        return bool(sms_transport.ledger().is_suppressed(deal_ledger.digits(phone) or phone))
    except Exception:                                                # noqa: BLE001 - an unreadable ledger never drops a buyer
        return False


def _fits(deal: dict[str, Any], buyer: dict[str, Any], hunt: bool = False) -> bool:
    own = (deal.get("buyers") or {})
    rec = own.get(str(buyer.get("email") or "").lower()) or own.get(buyer.get("id") or "") or {}
    try:
        return bool(deal_ledger.fits_buyer(deal, {**buyer, **(rec if isinstance(rec, dict) else {})}, hunt=hunt))
    except Exception:                                                # noqa: BLE001 - an odd record is no reason to drop a buyer
        return True


def rank(deal: dict[str, Any], buyers: list[dict[str, Any]], now: datetime, size: int | None = 0, *,
         hunt: bool = False) -> list[dict[str, Any]]:
    """The top `size` LOCAL buyers (ZIP / city / metro) with positive points: verified cash buyers first, untagged brokerages last.
    size 0 = SHORTLIST_SIZE, None = every one (v7.5: a signed deal). hunt: the looser contract-price buy-box fit."""
    size = SHORTLIST_SIZE if size == 0 else size
    rows = []
    state = str(deal.get("state") or "").upper()
    for b in buyers:
        if state and str(b.get("state") or state).upper() != state:
            continue
        points, reasons = score(b, deal, now)
        if points <= 0 or not reasons or not reasons[0].startswith(("same ZIP", "same city", "same metro")):
            continue
        if FIT_FILTER and not _fits(deal, b, hunt):
            continue                                                 # v7.0b: a buyer the dispatcher would skip as buy_box_mismatch
        if SKIP_TEXT_DEAD and "@" not in str(b["id"]) and _text_dead(b["id"]):
            continue                                                 # 2026-12-12: a landline-only buyer (Telnyx 40021) can't be reached
        rows.append({"id": b["id"], "points": points, "reasons": reasons, "verified": bool(buyer_evidence(b)),
                     "brokerage": bool(brokerage_like(b) and not tagged_buyer(b)),
                     "channel": "email" if "@" in b["id"] else "sms",
                     "email": b.get("email") or "", "phone": deal_ledger.digits(b.get("phone")), "name": b.get("name") or "",
                     "email_verdict": b.get("email_verdict") or "", "sms_permitted": bool(b.get("sms_permitted")),
                     "signed_deals_only": signed_only(b), "max_price": b.get("max_price"),
                     "multifamily_only": b.get("multifamily_only"), "allowed_zips": b.get("allowed_zips"),
                     "excluded_zips": b.get("excluded_zips")})
    # verified cash buyers first, then everyone else, untagged brokerages last; points decide inside each tier
    rows.sort(key=lambda r: (0 if r["verified"] else 2 if r["brokerage"] else 1, -r["points"], r["id"]))
    return rows[:size]


# -- refresh -------------------------------------------------------------------------------------------------------------------------
def _signed(deal: dict[str, Any]) -> bool:
    """v7.5: a signed seller contract we may market (engine/contract_blast): its shortlist has no cap."""
    try:
        from engine import contract_blast
        return contract_blast.contract_deal(deal)
    except Exception:                                                # noqa: BLE001
        return False


BLAST_WHOLE_SHORTLIST = True   # v7.5: an accepted / BUYER_HUNT / signed deal's first wave is its whole shortlist (was the top 10)


def _target_price(deal: dict[str, Any], now: datetime) -> float:
    deal = deal_ledger.apply_canonical_deal_facts(dict(deal or {}))
    if pin := deal_ledger.pinned_buyer_price(deal):
        return float(pin)                                            # v8.2: the operator's exact pin
    if spec := deal_ledger.canonical_lock_spec(deal.get("street"), deal.get("state")):
        return float(spec["buyer_price"])
    try:
        from engine import anthropic_dispo_brain
        return _amount(anthropic_dispo_brain._target_price(deal, now))
    except Exception:                                                # noqa: BLE001
        return deal_basis(deal)


def refresh(deal_key: str, now: datetime, *, force: bool = False, registry: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """Build (or keep) the deal's stored shortlist. None = not a warm deal. Sends nothing."""
    deals = deal_ledger.doc()["deals"]
    deal = deals.get(deal_key)
    if not deal or not warm(deal, now):
        return None
    registry = _registry() if registry is None else registry
    sig = registry_signature(registry)
    current = deal.get("shortlist") or {}
    built = _when(current.get("built_at"))
    if (not force and current.get("buyers") is not None and current.get("registry_sig") == sig and built
            and now - built < REBUILD_AFTER and (not FIT_FILTER or int(current.get("fit_v") or 0) >= FIT_VERSION)):
        return current
    basis = _target_price(deal, now) or deal_basis(deal)
    scored = {**deal, "buyer_price": basis} if basis else deal
    signed = _signed(deal)
    hunt_flag = signed or (CLEAR_SHORTLISTS_24H and deal.get("status") == "BUYER_HUNT")
    rows = rank(scored, pool(deals, registry, now), now, size=None if signed else 0, hunt=hunt_flag)
    shortlist = {"buyers": [{"id": r["id"], "points": r["points"], "reasons": r["reasons"], "channel": r["channel"]} for r in rows],
                 "built_at": now.isoformat(), "registry_sig": sig, "basis": basis or None, "fit_v": FIT_VERSION if FIT_FILTER else 0}
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        row = doc["deals"].get(deal_key)
        if not row:
            return None
        keep = {k: v for k, v in (row.get("shortlist") or {}).items() if k in ("prewarmed", "texted", "blast_attempted")}
        row["shortlist"] = {**shortlist, **keep}
        if basis and not row.get("buyer_price"):
            row["buyer_price"] = int(basis)
    from engine import telemetry
    telemetry.record_buyer_match("shortlist_built", deal_id=deal_key, shortlist_size=len(rows), event_ts=now,
                                 dedupe=f"built:{deal_key}:{now.isoformat()}")
    return {**shortlist, **keep}


# -- messages ------------------------------------------------------------------------------------------------------------------------
def price_band(price: float) -> str:
    try:
        from engine import anthropic_dispo_brain
        return anthropic_dispo_brain.price_band(price)
    except Exception:                                                # noqa: BLE001
        return ""


def _hi(name: Any) -> str:
    try:
        from engine import walkthroughs
        return walkthroughs._hi(name)
    except Exception:                                                # noqa: BLE001
        return "Hi there,"


def prewarm_body(deal: dict[str, Any], name: Any = "") -> str:
    """The price-free buy-box confirm: product, city and a $25K band (buy-box only in MI / AL). No street, ZIP, agent or exact price."""
    city = deal_city(deal) or deal_metro(deal)
    if marketing(deal) == "buy_box_only":
        return f"{_hi(name)} are you still buying in {city}? What's your buy box right now (areas, price, rehab level), and at what all-in?"
    product = {"multi": "2-4 unit", "sfh": "single-family"}.get(deal_product(deal), "house")
    band = price_band(deal_basis(deal))
    return (f"{_hi(name)} I may have a {product} in {city}" + (f" in the {band} range" if band else "")
            + " soon. Still buying there, and at what all-in?")


def safe_for_buyer(body: str, deal: dict[str, Any], buyer: dict[str, Any] | None = None) -> bool:
    """No street, ZIP, agent or uncontracted exact price before "Confirmed"."""
    from engine import outreach_policy
    try:
        outreach_policy.anti_circumvention_guard(body, deal, buyer or {})
    except ValueError:
        return False
    confirmed = bool((buyer or {}).get("anti_circumvention_confirmed"))
    if confirmed:
        return True
    if CLEAR_SHORTLISTS_24H and (deal.get("stage") == "UNDER_CONTRACT" or deal.get("contract_executed")):
        return not _ZIP.search(body)
    return not (_ZIP.search(body) or _EXACT_PRICE.search(body))


# -- sending (through the existing paths only) ---------------------------------------------------------------------------------------
def _gateway():
    from dataclasses import replace

    from engine import sms_transport
    from engine.sms_gateway import SMSGateway, SMSGatewayConfig
    if sms_transport.mode() != "a2p_live":
        return None
    cfg = replace(SMSGatewayConfig.from_env(), state_dir=sms_transport.root())
    return SMSGateway(cfg, primary=SMSGateway.from_env().primary)


def _send_text(gateway, deal: dict[str, Any], phone: str, body: str, key: str, now: datetime) -> str:
    from engine import outreach_policy, sms_transport
    zone = outreach_policy.zone_for(deal)
    if gateway is None or not zone or not sms_permitted(phone):
        return "no_text"
    status, number = sms_transport.send_program_text(gateway, phone, body, key, now, zone, kind="buyer", market=deal)
    if status in {"sent", "queued", "accepted", "delivered"}:
        sms_transport.bind(phone, deal["id"], "buyer", phone)
    return status


def _buyers_by_id(deal_key: str, now: datetime) -> dict[str, dict[str, Any]]:
    return {b["id"]: b for b in pool(deal_ledger.doc()["deals"], None, now)}


TEASER_NOT_DELIVERED = {"superseded", "failed", "skipped", "cancelled", "dropped"}


def teased(deal: dict[str, Any]) -> set[str]:
    """E-mails that got (or will get) this deal's reply teaser (v6.2c-2): a staged / sent metro_pitch with trigger "reply_teaser"."""
    return {str(a.get("to") or "").lower() for a in (deal.get("actions") or {}).values()
            if a.get("kind") == "metro_pitch" and a.get("trigger") == "reply_teaser"
            and a.get("status") not in TEASER_NOT_DELIVERED}


def prewarm(deal_key: str, now: datetime, *, gateway=None, send: bool = True) -> int:
    """Once per buyer per deal, top 5, only for a deal with our offer in writing. -> buyers asked (staged e-mails + texts sent)."""
    from engine import kill_switches
    deal = deal_ledger.doc()["deals"].get(deal_key)
    if not deal or not written_offer(deal) or deal.get("stage") in CLOSED or not (deal.get("shortlist") or {}).get("buyers"):
        return 0
    if marketing(deal) == "none" or not kill_switches.enabled("METRO_BLAST_ENABLED"):
        return 0
    if not send:
        return 0
    everyone = _buyers_by_id(deal_key, now)
    texts: list[tuple[str, str, str, str]] = []
    asked = 0
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"].get(deal_key)
        if not current:
            return 0
        sl = current.setdefault("shortlist", {})
        done = sl.setdefault("prewarmed", {})
        already = teased(current)                                     # one first touch per buyer per deal: the teaser counts
        for entry in (sl.get("buyers") or [])[:PREWARM_TOP]:
            bid = entry["id"]
            buyer = everyone.get(bid)
            if bid in done or not buyer or score(buyer, {**current, "id": deal_key}, now)[0] <= 0:
                continue
            if str(buyer.get("email") or "").lower() in already - {""}:
                continue                                              # the reply teaser already reached them (e-mail or text path)
            row = current.setdefault("buyers", {}).get(bid) or {}
            if row.get("withdrawn") or row.get("terms_sent_id") or row.get("anti_circumvention_confirmed"):
                continue
            body = prewarm_body(current, buyer.get("name"))
            if not safe_for_buyer(body, current, row):
                continue
            email = str(buyer.get("email") or "").lower()
            phone = deal_ledger.digits(buyer.get("phone"))
            if "@" in email and str(buyer.get("email_verdict") or "SAFE_TO_EMAIL").upper().startswith("SAFE"):
                b = current["buyers"].setdefault(email, {"contact": email})
                b.update(email=email, name=buyer.get("name") or b.get("name"))
                for field in ("email_verdict", "signed_deals_only", "max_price", "excluded_zips", "allowed_zips", "multifamily_only"):
                    if buyer.get(field) is not None:
                        b[field] = buyer[field]
                deal_ledger.enqueue(current, "pitch", email, body, "shortlist-prewarm", lane=1,
                                    subject=f"Still buying in {deal_city(current) or deal_metro(current)}?")
                done[bid] = {"at": now.isoformat(), "channel": "email"}
                asked += 1
            elif phone and buyer.get("sms_permitted"):
                texts.append((bid, phone, body, f"shortlist-prewarm-{deal_key}-{phone[-10:]}"))
    for bid, phone, body, key in texts:
        status = _send_text(gateway, deal, phone, body, key, now)
        if status in {"sent", "queued", "accepted", "delivered"}:
            asked += 1
            _mark_prewarm(deal_key, bid, now, "sms")
    return asked


def _mark_prewarm(deal_key: str, bid: str, now: datetime, channel: str, field: str = "prewarmed") -> None:
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        if row := doc["deals"].get(deal_key):
            row.setdefault("shortlist", {}).setdefault(field, {})[bid] = {"at": now.isoformat(), "channel": channel}


def trigger_at(deal: dict[str, Any]) -> datetime | None:
    from engine import buyer_first
    ready_at = _when(deal.get("buyer_ready_at")) if buyer_first.ready(deal) else None    # v6.8: buyer-first, not only after acceptance
    times = [t for t in (_when(deal.get("accepted_at")), _when(deal.get("buyer_hunt_at")), ready_at) if t]
    return max(times) if times else None


REBLAST = True              # v7.0c: a blast that reached nobody runs again on a rebuilt shortlist (off: one blast per trigger)
REBLAST_AFTER = timedelta(hours=2)
REBLAST_MAX = 3


def _unpitched_shortlist_ids(deal: dict[str, Any]) -> list[str]:
    """Shortlist buyer IDs not yet pitched/attempted on this deal."""
    sl = deal.get("shortlist") or {}
    entries = sl.get("buyers") or []
    actions = deal.get("actions") or {}
    pitched = {str(a.get("to") or "").lower() for a in actions.values()
               if a.get("kind") in {"metro_pitch", "pitch"} and a.get("status") not in {"superseded", "expired"}}
    texted = set((sl.get("texted") or {}).keys()) | set((sl.get("prewarmed") or {}).keys())
    attempted = set(sl.get("blast_attempted") or ())
    out = []
    for entry in entries:
        bid = str(entry.get("id") or "")
        if not bid or bid.lower() in pitched or bid in texted or bid in attempted:
            continue
        out.append(bid)
    return out


def _action_age_time(action: dict[str, Any], deal: dict[str, Any]) -> datetime | None:
    for key in ("reserved_at", "revived_v82", "at", "added", "created_at", "updated"):
        if dt := _when(action.get(key)):
            return dt
    trig = str(action.get("trigger") or "")
    for prefix in ("shortlist:", "metro:", "blast:", "reblast:"):
        if trig.startswith(prefix):
            if dt := _when(trig[len(prefix):]):
                return dt
    return _when(deal.get("shortlist_blast_at"))


def _reap_stale_pitches(deal: dict[str, Any], now_dt: datetime, *, max_age: timedelta = timedelta(hours=2), persist: bool = True) -> int:
    """Expire pending/reserved pitch or metro_pitch actions stuck past `max_age` so blasts never starve forever."""
    actions = deal.get("actions") or {}
    try:
        active = bool(KEEP_PENDING_V82 and deal_ledger.active_buyer_deal(deal))
    except Exception:                                                # noqa: BLE001
        active = False
    reaped_ids: list[str] = []
    reaped_tos: set[str] = set()
    for aid, a in actions.items():
        if not isinstance(a, dict) or a.get("kind") not in {"pitch", "metro_pitch"}:
            continue
        if a.get("status") not in {"pending", "reserved"}:
            continue
        ts = _action_age_time(a, deal)
        limit = max_age
        if KEEP_PENDING_V82 and a.get("status") == "pending" and active:
            limit = max(max_age, PENDING_KEEP)       # v8.2: a live deal's waiting pitch retries next send window, it doesn't expire
        if ts is None or now_dt - ts <= limit:
            continue
        a["status"] = "expired"
        a["expired_at"] = now_dt.isoformat()
        a["expired_reason"] = "stale_gt_2h"
        reaped_ids.append(str(aid))
        if to := str(a.get("to") or "").lower():
            reaped_tos.add(to)
    if not reaped_ids:
        return 0
    sl = deal.get("shortlist")
    if isinstance(sl, dict) and isinstance(sl.get("blast_attempted"), list):
        live_tos = {str(a.get("to") or "").lower() for a in actions.values()
                    if isinstance(a, dict) and a.get("status") not in {"superseded", "expired"}}
        stale_tos = reaped_tos - live_tos
        sl["blast_attempted"] = [bid for bid in sl["blast_attempted"] if str(bid).lower() not in stale_tos]
    deal_id = str(deal.get("id") or "")
    if persist and deal_id and deal_ledger.path().exists():
        with contextlib.suppress(Exception):
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                cur = (doc.get("deals") or {}).get(deal_id)
                if isinstance(cur, dict):
                    cur_actions = cur.get("actions") or {}
                    for aid in reaped_ids:
                        if isinstance(cur_actions.get(aid), dict) and cur_actions[aid].get("status") in {"pending", "reserved"}:
                            cur_actions[aid].update(status="expired", expired_at=now_dt.isoformat(), expired_reason="stale_gt_2h")
                    csl = cur.get("shortlist")
                    if isinstance(csl, dict) and isinstance(csl.get("blast_attempted"), list):
                        live_c = {str(a.get("to") or "").lower() for a in cur_actions.values()
                                  if isinstance(a, dict) and a.get("status") not in {"superseded", "expired"}}
                        csl["blast_attempted"] = [bid for bid in csl["blast_attempted"] if str(bid).lower() not in (reaped_tos - live_c)]
    return len(reaped_ids)


REAP_STALE_PITCHES_V80 = True
# v8.2 (Dec 16: 303 pitches expired "stale_gt_2h" and 133 "mailbox_cap_or_gap" on live deals when the afternoon window closed): a PENDING
# pitch on a live deal (deal_ledger.active_buyer_deal) stays pending for PENDING_KEEP and goes out in the next send window; a reserved row
# (a claim that never settled) still expires after 2 hours. Off = v8.0 (every pending pitch expires after 2 hours).
KEEP_PENDING_V82 = True
PENDING_KEEP = timedelta(hours=72)


def blast_due_for(deal: dict[str, Any], now: datetime | None = None) -> bool:
    now_dt = now or datetime.now(timezone.utc)
    if REAP_STALE_PITCHES_V80:
        _reap_stale_pitches(deal, now_dt, persist=True)
    at = trigger_at(deal)
    last = _when(deal.get("shortlist_blast_at"))
    if at and (not last or at > last):
        return True
    if CLEAR_SHORTLISTS_24H and (deal.get("stage") == "UNDER_CONTRACT" or deal.get("status") == "BUYER_HUNT"):
        if _unpitched_shortlist_ids(deal) and not _live_buyer_pitch(deal):
            if not last or now_dt - last >= timedelta(minutes=30):
                return True
    # v7.0c (2026-12-11: the Dec 10 ready deal: 15 shortlisted, 0 contacted): when the last blast reached nobody (no pitch sent, no buyer
    # replied) and the shortlist was rebuilt since, the blast runs again on the new list, at most REBLAST_MAX times, REBLAST_AFTER apart.
    if not (REBLAST and at and last):
        return False
    built = _when((deal.get("shortlist") or {}).get("built_at"))
    if not built or built <= last or int(deal.get("shortlist_reblasts") or 0) >= REBLAST_MAX:
        return False
    if now_dt - last < REBLAST_AFTER:
        return False
    prog = progress(deal)
    return not prog["contacted"] and not prog["replied"] and not _live_buyer_pitch(deal)


def _live_buyer_pitch(deal: dict[str, Any]) -> bool:
    """A buyer pitch on this deal that is still waiting to go (pending / reserved): the last wave is still draining."""
    return any(a.get("kind") in {"pitch", "metro_pitch"} and a.get("status") in {"pending", "reserved"}
               and str(a.get("to") or "").lower() != str(deal.get("agent_email") or "").lower()
               for a in (deal.get("actions") or {}).values())


def blast(deal_key: str, now: datetime, *, gateway=None) -> int:
    """The acceptance / BUYER_HUNT first wave: the stored shortlist's top 10, ordered by points, staged ahead of every other action
    (desk_dispatch sends them under every cold-mail gate). -> buyers staged / texted. 0 = no shortlist (acceptance_blast keeps its
    hourly retry for that case) or a gate said no."""
    from engine import anthropic_dispo_brain as brain
    from engine import kill_switches
    deal = deal_ledger.doc()["deals"].get(deal_key)
    if not deal or deal.get("stage") in CLOSED or not blast_due_for(deal, now):
        return 0
    from engine import deal_underwriting
    viable_blast, why_nv = deal_underwriting.is_viable_for_buyer_blast(deal)
    if not viable_blast:
        LOGGER.info("shortlist blast skipped for deal %s: %s", deal_key, why_nv)
        return 0
    if not (deal.get("shortlist") or {}).get("buyers"):
        refresh(deal_key, now)
        deal = deal_ledger.doc()["deals"].get(deal_key) or deal
    entries = (deal.get("shortlist") or {}).get("buyers") or []
    if not entries or not kill_switches.enabled("METRO_BLAST_ENABLED"):
        return 0
    kind = marketing(deal)
    if kind == "none":
        return 0
    from engine import buyer_first
    if (why := brain.metro_blast_block(deal, now, accepted=True, ready=buyer_first.ready(deal))) and not why.startswith("blast_within"):
        LOGGER.info("shortlist blast skipped for deal %s: %s", deal_key, why)
        return 0
    price = _target_price(deal, now)
    if kind == "allowed":
        body = brain._metro_teaser(deal, price, now)
        guard_text = brain._metro_teaser(deal, price, now, footer=False)
        action_kind = "metro_pitch"
        from engine.photo_packer import market_label
        subject = f"Cash investor lead in {market_label(deal)}"
    else:
        body = guard_text = prewarm_body(deal)
        action_kind, subject = "pitch", f"Still buying in {deal_city(deal) or deal_metro(deal)}?"
    if not safe_for_buyer(guard_text, deal):
        return 0
    everyone = _buyers_by_id(deal_key, now)
    texts: list[tuple[str, str, str]] = []
    staged = 0
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"].get(deal_key)
        if not current or current.get("stage") in CLOSED:
            return 0
        actions = current.setdefault("actions", {})
        # a buyer already pitched on this deal (sent, waiting, or retired as never sendable) is not staged again; a superseded or
        # expired action does not count
        pitched = {a["to"].lower() for a in actions.values() if a.get("kind") in {"metro_pitch", "pitch"}
                   and a.get("status") not in {"superseded", "expired"}}
        reblast = bool(current.get("shortlist_blast_at"))
        from engine import buyer_targets
        is_hunt_or_uc = buyer_targets.under_contract(current) or current.get("status") == "BUYER_HUNT"
        top = None if ((BLAST_WHOLE_SHORTLIST and buyer_targets.under_contract(current)) or (CLEAR_SHORTLISTS_24H and is_hunt_or_uc)) else BLAST_TOP
        attempted = current.setdefault("shortlist", {}).setdefault("blast_attempted", [])
        for entry in entries[:top]:
            bid = entry["id"]
            if CLEAR_SHORTLISTS_24H and is_hunt_or_uc and bid not in attempted:
                attempted.append(bid)
            buyer = everyone.get(bid)
            if not buyer or score(buyer, {**current, "id": deal_key}, now)[0] <= 0 or bid in pitched:
                continue
            row = current.setdefault("buyers", {}).get(bid) or {}
            if row.get("withdrawn") or row.get("terms_sent_id") or row.get("anti_circumvention_confirmed"):
                continue
            email = str(buyer.get("email") or "").lower()
            phone = deal_ledger.digits(buyer.get("phone"))
            if "@" in email and str(buyer.get("email_verdict") or "SAFE_TO_EMAIL").upper().startswith("SAFE"):
                b = current["buyers"].setdefault(email, {"contact": email})
                b.update(qualified=True, email=email, name=buyer.get("name") or b.get("name"))
                for field in ("email_verdict", "signed_deals_only", "max_price", "excluded_zips", "allowed_zips", "multifamily_only"):
                    if buyer.get(field) is not None:
                        b[field] = buyer[field]
                if not deal_ledger.fits_buyer(current, b):
                    continue
                for a in actions.values():
                    if a.get("kind") == "pitch" and a.get("to") == email and a.get("status") == "pending":
                        a["status"] = "superseded"
                # lane below 0: ahead of every other pending action, best points first
                deal_ledger.enqueue(current, action_kind, email, body, f"shortlist:{now.isoformat()}",
                                    lane=-1 - entry["points"] / 1000, subject=subject)
                staged += 1
            elif phone and buyer.get("sms_permitted"):
                texts.append((bid, phone, f"shortlist-blast-{deal_key}-{phone[-10:]}-{now:%Y%m%d%H%M}"))
        current["shortlist_blast_at"] = now.isoformat()
        current["shortlist_blast_count"] = staged
        if reblast:
            current["shortlist_reblasts"] = int(current.get("shortlist_reblasts") or 0) + 1
        current["priority"] = 0
        if price:
            current["buyer_price"] = int(price)
    if texts:
        from engine import sms_negotiator
        if kind != "allowed":
            sms_body = prewarm_body(deal)
        elif getattr(sms_negotiator, "CONTRACT_COPY_V78", False) and deal.get("stage") == "UNDER_CONTRACT":
            sms_body = sms_negotiator.under_contract_buyer_pitch(deal, terms=True)
        else:
            sms_body = f"Hi there, I have an early as-is lead in {sms_negotiator._teaser(deal)}. {sms_negotiator.SMS_TERMS}"
        if safe_for_buyer(sms_body, deal):
            for bid, phone, key in texts:
                if _send_text(gateway, deal, phone, sms_body, key, now) in {"sent", "queued", "accepted", "delivered"}:
                    staged += 1
                    _mark_prewarm(deal_key, bid, now, "sms", field="texted")
    return staged


def blast_due(now: datetime, *, gateway=None) -> dict[str, int]:
    """The fast part, called in-process by the runner's priority desk right before its metro dispatch (same cycle)."""
    out = {"shortlist_blasts": 0, "shortlist_staged": 0}
    for key, deal in deal_ledger.doc()["deals"].items():
        if deal.get("stage") in CLOSED or not blast_due_for(deal, now):
            continue
        n = blast(key, now, gateway=gateway)
        if n:
            out["shortlist_blasts"] += 1
            out["shortlist_staged"] += n
    return out


# -- progress, SLA and telemetry -----------------------------------------------------------------------------------------------------
def progress(deal: dict[str, Any]) -> dict[str, Any]:
    """Shortlist size, how many were contacted (a sent e-mail or text on this deal) and how many replied."""
    sl = deal.get("shortlist") or {}
    ids = [e["id"] for e in sl.get("buyers") or []]
    sent_at: dict[str, datetime] = {}
    for a in (deal.get("actions") or {}).values():
        if a.get("kind") in {"pitch", "metro_pitch"} and a.get("status") == "sent" and (when := _when(a.get("updated"))):
            who = str(a.get("to") or "").lower()
            sent_at[who] = min(when, sent_at.get(who, when))
    for field in ("prewarmed", "texted"):
        for bid, row in (sl.get(field) or {}).items():
            if row.get("channel") == "sms" and (when := _when(row.get("at"))):
                sent_at[bid] = min(when, sent_at.get(bid, when))
    buyers = deal.get("buyers") or {}
    replied_at: dict[str, datetime] = {}
    for who, b in buyers.items():
        if isinstance(b, dict) and (b.get("replied_at") or b.get("interested") or b.get("anti_circumvention_confirmed")):
            replied_at[who.lower()] = _when(b.get("replied_at")) or datetime.max.replace(tzinfo=timezone.utc)
    contacted = [i for i in ids if i in sent_at]
    replied = [i for i in ids if i in replied_at]
    return {"size": len(ids), "contacted": len(contacted), "replied": len(replied),
            "first_contact": min((sent_at[i] for i in contacted), default=None),
            "first_reply": min((replied_at[i] for i in replied if replied_at[i].year < 9999), default=None),
            "any_reply": any(b.get("replied_at") or b.get("interested") for b in buyers.values() if isinstance(b, dict))}


def _channels(deal: dict[str, Any], entry: dict[str, Any], everyone: dict[str, dict[str, Any]]) -> str:
    b = everyone.get(entry["id"]) or {}
    parts = [str(b.get("name") or "").strip() or "(no name)"]
    if b.get("email"):
        parts.append(f"e-mail {b['email']}")
    if phone := deal_ledger.digits(b.get("phone")):
        parts.append(f"phone {phone[2:5]}-{phone[5:8]}-{phone[8:]}" + ("" if b.get("sms_permitted") else " (call; no text consent)"))
    return ", ".join(parts) + f" [{entry['points']} pts]"


def sla(now: datetime) -> dict[str, int]:
    """[BUYER-SLA] at 24 h (accepted, zero buyer replies) and at 48 h (no confirmed buyer, with the top 3 to call). Once per deal each."""
    from engine import buyer_targets, desk_alerts
    out = {"sla_24": 0, "sla_48": 0}
    days_left = buyer_targets._inspection_days_left(now)
    for key, deal in deal_ledger.doc()["deals"].items():
        accepted = _when(deal.get("accepted_at"))
        if not accepted or deal.get("stage") in CLOSED or buyer_targets.confirmed_buyer(deal):
            continue
        left = days_left.get(key)
        tail = f" ({left} inspection business day(s) left)" if left is not None else " (inspection clock not on file)"
        name = label(key, deal)
        prog = progress(deal)
        if now - accepted >= SLA_NO_REPLY and not prog["any_reply"] and not deal.get("buyer_sla_24_at"):
            body = (f"{name}: accepted {accepted:%a %b %d %I:%M %p} UTC, 24 hours and no buyer has replied.\n"
                    f"Shortlist {prog['size']}, contacted {prog['contacted']}, replied 0.\n"
                    "Every buyer blast, text and follow-up keeps running under its gates. Calls move buyers faster than e-mail.\n"
                    "Shortlist: python -m engine.buyer_shortlist --deal " + key)
            if desk_alerts.emit("BUYER-SLA", f"{name}: no buyer reply in 24 h{tail}"[:140], body):
                out["sla_24"] += 1
            _set(key, buyer_sla_24_at=now.isoformat())
        if now - accepted >= SLA_NO_CONFIRM and not deal.get("buyer_sla_48_at"):
            everyone = _buyers_by_id(key, now)
            top = [_channels(deal, e, everyone) for e in ((deal.get("shortlist") or {}).get("buyers") or [])[:3]]
            body = (f"{name}: accepted {accepted:%a %b %d %I:%M %p} UTC, 48 hours and no buyer has confirmed.\n"
                    f"Shortlist {prog['size']}, contacted {prog['contacted']}, replied {prog['replied']}.\n\nCall these three now:\n"
                    + ("\n".join(f"  {i}. {t}" for i, t in enumerate(top, 1)) if top else "  (no shortlist: python -m engine.buyer_shortlist "
                                                                                          f"--deal {key} --refresh-all)")
                    + "\n\nNever give the street, ZIP, agent or exact price before they reply \"Confirmed\".")
            if desk_alerts.emit("BUYER-SLA", f"{name}: no confirmed buyer in 48 h{tail}"[:140], body):
                out["sla_48"] += 1
            _set(key, buyer_sla_48_at=now.isoformat())
    return out


def _set(key: str, **fields: Any) -> None:
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        if row := doc["deals"].get(key):
            row.update(fields)


def track(now: datetime) -> int:
    """buyer_match telemetry: minutes from acceptance to the first buyer contacted and to the first buyer reply (once each per deal)."""
    from engine import telemetry
    n = 0
    for key, deal in deal_ledger.doc()["deals"].items():
        accepted = trigger_at(deal)
        if not accepted:
            continue
        prog = progress(deal)
        if prog["first_contact"] and telemetry.record_buyer_match(
                "first_contacted", deal_id=key, shortlist_size=prog["size"], contacted=prog["contacted"], replied=prog["replied"],
                minutes_to_first_contact=max(0.0, (prog["first_contact"] - accepted).total_seconds() / 60), event_ts=now,
                dedupe=f"contact:{key}:{accepted.isoformat()}"):
            n += 1
        if prog["first_reply"] and telemetry.record_buyer_match(
                "first_reply", deal_id=key, shortlist_size=prog["size"], contacted=prog["contacted"], replied=prog["replied"],
                minutes_to_first_reply=max(0.0, (prog["first_reply"] - accepted).total_seconds() / 60), event_ts=now,
                dedupe=f"reply:{key}:{accepted.isoformat()}"):
            n += 1
    return n


def digest_lines(now: datetime) -> list[str]:
    """For each active deal with a shortlist: size, contacted, replied, hours since acceptance (operator self-mail only)."""
    out = []
    for key, deal in deal_ledger.doc()["deals"].items():
        if deal.get("stage") in CLOSED or not (deal.get("shortlist") or trigger_at(deal)):
            continue
        prog = progress(deal)
        at = trigger_at(deal)
        hours = f"{(now - at).total_seconds() / 3600:.0f} h since acceptance" if at else "not accepted yet"
        out.append(f"  - {label(key, deal)}: shortlist {prog['size']}, contacted {prog['contacted']}, replied {prog['replied']}, {hours}")
    return (["Buyer shortlists (size / contacted / replied):"] + out[:12]) if out else []


def tick(now: datetime, *, send: bool = True) -> dict[str, int]:
    """Runner hook (every cycle in business hours): refresh warm deals' shortlists, pre-warm, the acceptance blast, SLA alerts and
    telemetry. One deal's failure never stops the rest."""
    counts = {"refreshed": 0, "prewarmed": 0, "shortlist_blasts": 0, "sla_24": 0, "sla_48": 0, "telemetry": 0}
    gateway = None
    if send:
        try:
            gateway = _gateway()
        except Exception:                                            # noqa: BLE001
            gateway = None
    registry = _registry()
    try:                                                              # v6.8: stamp READY first so this same cycle blasts it
        from engine import buyer_first
        if buyer_first.ENABLED:
            buyer_first.mark_ready(now)
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("buyer_first mark_ready failed", exc_info=True)
    for key in list(deal_ledger.doc()["deals"]):
        try:
            if refresh(key, now, registry=registry) is not None:
                counts["refreshed"] += 1
            if send:
                counts["prewarmed"] += prewarm(key, now, gateway=gateway)
                deal = deal_ledger.doc()["deals"].get(key) or {}
                if blast_due_for(deal, now) and blast(key, now, gateway=gateway):
                    counts["shortlist_blasts"] += 1
        except Exception:                                            # noqa: BLE001
            LOGGER.warning("buyer shortlist failed for deal %s", key, exc_info=True)
    if send:
        try:
            for name, value in sla(now).items():
                counts[name] += value
        except Exception:                                            # noqa: BLE001
            LOGGER.warning("buyer SLA failed", exc_info=True)
    counts["telemetry"] = track(now)
    try:                                                              # v6.8: buyer-first follow-ups, coverage alarm, confirmations
        from engine import buyer_first
        counts.update(buyer_first.tick(now, send=send))
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("buyer_first failed", exc_info=True)
    return counts


def _hook(now: datetime) -> None:
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo("America/New_York"))
    if local.weekday() >= 6 or not 8 <= local.hour < 20:
        return
    print(json.dumps(tick(now)))


RUNNER_HOOKS = {"buyer_shortlist": _hook}


# -- CLI -----------------------------------------------------------------------------------------------------------------------------
def find_deal(text: str) -> str | None:
    deals = deal_ledger.doc()["deals"]
    if text in deals:
        return text
    hits = [k for k, d in deals.items() if text.lower() in label(k, d).lower()]
    return hits[0] if len(hits) == 1 else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m engine.buyer_shortlist")
    parser.add_argument("--deal", help="deal key or a unique part of its street")
    parser.add_argument("--refresh-all", action="store_true", help="rebuild every warm deal's shortlist (stores it; sends nothing)")
    parser.add_argument("--send", action="store_true", help="also pre-warm and run any due shortlist blast (every gate applies)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()
    now = datetime.now(timezone.utc)
    out: dict[str, Any] = {}
    if args.refresh_all:
        registry = _registry()
        for key, deal in deal_ledger.doc()["deals"].items():
            if warm(deal, now):
                sl = refresh(key, now, force=True, registry=registry)
                out[key] = {"deal": label(key, deal), "shortlist": (sl or {}).get("buyers") or []}
        if args.send:
            out["_sent"] = tick(now, send=True)
    if args.deal:
        key = find_deal(args.deal)
        if not key:
            print("no unique deal matches", file=sys.stderr)
            return 2
        deal = deal_ledger.doc()["deals"][key]
        basis = _target_price(deal, now) or deal_basis(deal)
        rows = rank({**deal, "buyer_price": basis} if basis else deal, pool(deal_ledger.doc()["deals"], None, now), now)
        out[key] = {"deal": label(key, deal), "warm": warm(deal, now), "basis": basis or None,
                    "stored": deal.get("shortlist") or {}, "shortlist": rows}
        if args.send and warm(deal, now):
            refresh(key, now)
            out["_sent"] = {"prewarmed": prewarm(key, now, gateway=_gateway()), "blast": blast(key, now, gateway=_gateway())}
    if not (args.deal or args.refresh_all):
        parser.print_help(sys.stderr)
        return 2
    if args.json:
        print(json.dumps(out, indent=2, default=str))
        return 0
    for key, row in out.items():
        if key.startswith("_"):
            print(f"{key[1:]}: {row}")
            continue
        print(f"{row['deal']} ({key})")
        for i, b in enumerate(row.get("shortlist") or [], 1):
            print(f"  {i:2}. {b['id']}  {b['points']} pts  " + "; ".join(b["reasons"]))
        if not row.get("shortlist"):
            print("  (no local buyer scores above 0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
