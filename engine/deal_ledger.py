"""Deal facts, participant-scoped permissions and a durable queue for coordinated replies."""
from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone

from engine import desk_state
from engine.outreach_policy import anti_circumvention_guard, buyer_release, clean, zone_for

LOGGER = logging.getLogger(__name__)

TERMS = ("Please confirm in writing that you won't contact the seller or listing agent directly "
         "and that you'll work through Khatri Acquisitions on an assignment or a 50/50 JV. "
         "Once confirmed, I can share the address and the comp summary.")
STAGES = ("INQUIRY", "CONDITION_KNOWN", "FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "BUYER_MATCHED",
          "WALKTHROUGH_BOOKED", "UNDER_CONTRACT", "ASSIGNED_CLOSED", "DEAD")


def stage_rank(stage: object) -> int:
    """Position of a stage in STAGES; an unknown stage (a hand-set "NEGOTIATING", 2026-12-11) ranks as INQUIRY instead of raising
    ValueError, which had crashed every buyer text reply in sms_negotiator._matches."""
    try:
        return STAGES.index(stage or "INQUIRY")
    except ValueError:
        return 0
_DEAD_WORDS = re.compile(r"\b(?:already sold|has sold|is sold|no longer available|withdrawn|deal is dead|"
                         # v7.2 (Dec 11, a sold house: "I sold it yesterday" kept [UNANSWERED] nagging)
                         r"(?:i|we|seller|owner|they)(?: just| already)? sold (?:it|the (?:house|property|home))|"
                         r"(?:it|the (?:house|property|home))(?:'s| has| was| is)? (?:just |already )?sold(?: (?:yesterday|today|this morning|last (?:night|week)))?(?! for)(?=[\s.!,]|$))\b", re.I)
_OFF_MARKET = re.compile(r"\boff the market\b", re.I)
_BACK_ON = re.compile(r"\bback on\b", re.I)


class _DeadPattern:
    """v5.6: the dead-deal words, plus "off the market" unless the message says "back on" ("it's back on the market after
    being off the market" is live; so is "it was off the market but it's back on now": a false DEAD stops a live deal for
    good, so "back on" after the phrase counts too). Only .search() is used on it."""

    def search(self, text):
        text = str(text or "")
        if found := _DEAD_WORDS.search(text):
            return found
        found = _OFF_MARKET.search(text)
        return found if found and not _BACK_ON.search(text) else None


DEAD = _DeadPattern()
HOSTILE = re.compile(
    r"\b(?:remove me|unsubscribe|leave me alone|cease and desist)\b|^\s*stop[.!\s]*$|"
    r"\b(?:sue (?:you|your (?:company|firm))|(?:take|see) you (?:in|to) court|"
    r"(?:fil(?:e|ing)|bring(?:ing)|pursu(?:e|ing)) (?:a |an )?(?:lawsuit|legal action) (?:against you|for (?:breach|performance))|"
    r"(?:my|our) (?:lawyer|attorney) will (?:be in touch|contact you|file))\b", re.I)
BINDING_REQUEST = re.compile(
    r"\b(?:(?:please |must |need you to |ready to )?(?:sign|execute|countersign) (?:and return )?(?:the |this |our )?(?:attached )?(?:psa|purchase (?:and sale )?agreement|contract)\b|"
    r"(?:wire|send|transfer) (?:the |your |us the )?(?:emd|earnest money|deposit|wire instructions)\b|"
    r"(?:psa|purchase agreement|contract) (?:is |has been )?(?:attached for (?:your )?signature|ready for (?:your )?signature))", re.I)

_ADMIN = re.compile(r"(?i)\b(?:open title|title (?:order|commitment|company)|template review|emd receipt|earnest money receipt|dotloop|"
                    r"docusign|disclosure form|settlement statement|closing (?:docs|statement)|wire (?:confirmation|instructions))\b")


def admin_thread(deal: dict) -> bool:
    """v7.2 (Dec 11 [MONEY-SHEET] #54 "Quick template review for TX, MI", #88 "Open title: a Columbus deal"): a title / escrow / paperwork
    thread is filed under a subject line instead of a house; it is not a seller to call for a net. A real deal's street starts with a number."""
    street = str(deal.get("street") or "").strip()
    if _ADMIN.search(street) or _ADMIN.search(str(deal.get("label") or "")):
        return True
    return bool(street) and not re.match(r"^\d+[A-Za-z]?\s+\S", street) and not re.match(r"^\d", street)


def active_pitch_deal(deal: dict) -> bool:
    return (deal.get("stage") not in ("DEAD", "ASSIGNED_CLOSED")
            and bool(deal.get("stage") in ("UNDER_CONTRACT", "BUYER_HUNT")
                     or deal.get("status") == "BUYER_HUNT" or deal.get("contract_executed")))


def contracted(deal: dict) -> bool:
    """Signed / accepted deals are past the seller call: the call sheet asks for a net, so they stay off it (Dec 11 #1: "Can we lock it
    in today?" to the agent on a Columbus deal, already signed and funded)."""
    return bool(deal.get("accepted_at") or deal.get("stage") in ("UNDER_CONTRACT", "ASSIGNED_CLOSED") or deal.get("contract_executed"))


def alert_quiet(deal: dict) -> str:
    """v7.2: why no seller-side approval alert ([APPROVE-CONTRACT] written-offer requests, the money sheet) is due on this deal, or ""."""
    deal = deal or {}
    if str(deal.get("stage") or "").upper() in ("DEAD", "ASSIGNED_CLOSED"):
        return "dead"
    if deal.get("no_wholesalers"):
        return "no_wholesalers"
    if admin_thread(deal):
        return "admin_thread"
    if deal.get("stage") in ("UNDER_CONTRACT",) or deal.get("contract_executed"):
        return "under_contract"     # signed only: a seller acceptance still needs the written agreement, so its [APPROVE-CONTRACT] stays
    return ""


def binding_request(text):
    # Quoted, conditional and negated signatures are ordinary discussion.
    from engine import text_rules                                     # v7.2: a reaction quotes our own words back ("Loved “... contract ...”")
    text = text_rules.strip_reactions(text)
    return any(BINDING_REQUEST.search(part) and not re.search(
        r"\b(?:if|unless|do not|don.t|not ready|can.t|cannot|before|would you be willing|typically|usually)\b|^\s*(?:when|how|what)\b", part, re.I)
        for part in re.split(r"[.!?\n]", text))

CALL = re.compile(r"\b(?:call me|give me a call|please call|must (?:call|speak)|phone call|by phone only|won't (?:email|text))\b", re.I)
REFUSES = re.compile(r"\b(?:no|won't|cannot|can't|refuse to|don't|do not) (?:use )?(?:email|text)|\b(?:phone|call|voice) only\b", re.I)
RENT = re.compile(r"\$?\s*[\d,]+(?:\.\d+)?\s*(?:/\s*(?:mo(?:nth)?|mth)|(?:per |a )?month(?:ly)?(?:[ -]to[ -]month)?)|(?:rent(?:ed)?(?: for| is| of)?|monthly)\s*\$\s*[\d,]+", re.I)
FLOOR = re.compile(r"(?:bottom (?:line|like)|seller (?:is firm at|will take|needs|wants|would sell[^.\n]{0,45}?for)|won'?t take less tha[nt]|floor(?: is)?|lowest(?: is)?|will accept|asking(?: price)?(?: is)?)\s*(?:is|of|at|:)?\s*,?\s*\$?\s*(\d[\d,]*(?:\.\d+)?)\s*([kK]?)\b", re.I)
PROTECT = re.compile(r"^(?:yes[, .-]*)?(?:confirmed|agreed|i agree|we agree|i confirm|we confirm|(?:i |we )?won't go around you)\b|"
                     # 2026-12-11 (a buyer on a Columbus deal): "Yes I will" answering "Reply Confirmed if you'll work through ..."
                     r"^\W*(?:yes|yep|yeah)[,.!\s-]*(?:i|we) (?:will|do)[.!\s]*$", re.I)
DECLINE = re.compile(r"\b(?:not agree|don't agree|cannot agree|unless|except|subject to|not confirmed|do not confirm|disagree)\b", re.I)
MONEY = re.compile(r"\b(?:sign (?:the|this|our|a) (?:agreement|contract|offer)|wire|earnest money|proof of funds|pof|emd|waive inspection)\b", re.I)
TITLE = re.compile(r"\b(?:title defect|pending litigation|cloud(?:ed)? (?:on )?title|active lien|quiet title|land contract|unreleased lien)\b", re.I)
NOON = timezone.utc


def path():
    folder = desk_state.directory()
    current = folder / "deals_ledger.json"
    singular = folder / "deal_ledger.json"
    return singular if singular.exists() and not current.exists() else current


def doc():
    return desk_state.read(path(), {"deals": {}})


def _amount(value):
    try:
        return float(str(value or 0).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return 0.


COMPS_CLAMP_V78 = True


def ceiling(deal):
    """Our most for the house (the best end-buyer exit on our own underwriting: flip, rental or flex); 0 when unknown."""
    under = deal.get("underwriting") or {}
    arv = _amount(under.get("arv") or deal.get("arv"))
    rehab = _amount(under.get("rehab") if under.get("rehab") is not None else deal.get("rehab"))
    flip = _amount(under.get("flip_max"))
    vals = []
    for k in ("flip_max", "rental_max", "flex_buyer_max"):
        v = _amount(under.get(k))
        if v <= 0:
            continue
        if COMPS_CLAMP_V78 and k in ("rental_max", "flex_buyer_max") and arv > 0 and not under.get("flex_note") and not deal.get("operator_verified"):
            # Rental or flex ceiling can never exceed a reasonable ARV-backed value when a repair bill/ARV is known
            cap = max(flip, max(0.0, 0.85 * arv - rehab) if rehab > 0 else 0.90 * arv)
            if v > cap:
                v = min(v, cap)
        vals.append(v)
    return max(vals, default=0.)


def offers_made(deal):
    """Every cash number we already put to the seller side (SMS counters, written offers, priced e-mails)."""
    out = [_amount(v) for v in (deal.get("sms_counters") or {}).values()]
    out += [_amount(r.get("price")) for r in (deal.get("offer_letters_sent") or {}).values()]
    out.append(_amount(deal.get("last_cash_offer")))
    return [int(v) for v in out if v]


# v8.2 (2026-12-17): the one test for "a live deal whose buyer pitches must never be held by the cross-deal cold cap": UNDER_CONTRACT /
# contract executed / accepted, BUYER_HUNT, BUYER_MATCHED or a later buyer stage, a written offer on record (a desk letter, a priced counter,
# or the operator's written_offer_sent flag from Gmail) or a seller floor / walkthrough stage. Dead, closed, no-wholesaler and no-assignment
# deals never count, nor a deal the underwriting calls negative-spread. Dec 16: a deal with a written offer typed in Gmail sat at
# CONDITION_KNOWN, so its 25 shortlisted buyers fell to the cold cap and were retired.
ACTIVE_BUYER_STAGES = {"UNDER_CONTRACT", "BUYER_MATCHED", "FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "WALKTHROUGH_BOOKED", "BUYER_HUNT",
                       "OFFER_IN_WRITING", "ACCEPTED"}


def active_buyer_deal(deal) -> bool:
    if not isinstance(deal, dict) or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
        return False
    if deal.get("no_wholesalers") or deal.get("no_assignment"):
        return False
    if deal.get("stage") == "UNDER_CONTRACT" or deal.get("contract_executed"):
        return True
    live = (deal.get("stage") in ACTIVE_BUYER_STAGES or deal.get("status") in {"BUYER_HUNT", "ACCEPTED"}
            or deal.get("accepted") or deal.get("seller_accepted_at") or deal.get("buyer_ready_at")
            or deal.get("written_offer_sent") or deal.get("written_offer_sent_at") or bool(offers_made(deal)))
    if not live:
        return False
    try:
        from engine import deal_underwriting
        ok, why = deal_underwriting.is_viable_for_buyer_blast(deal)
    except Exception:                                                     # noqa: BLE001 - an unreadable underwriting is not a veto
        return True
    return bool(ok) or why == "vision_sanity_required"


def rejected_prices(deal):
    """Numbers the seller side already turned down: never offered again."""
    return {int(_amount(v)) for v in (deal.get("rejected_offers") or {}).values() if _amount(v)}


# v5.6 buyer-first pricing: no written seller offer above the best CONFIRMED buyer number less our fee floor. A confirmed number = a buyer who agreed
# not to go around us (anti_circumvention_confirmed) and committed a price in writing (committed_price), not withdrawn.
FEE_FLOOR = 1_000                      # v7.1 (operator 2026-12-11): any profit of $1K or more is a deal (was $5,000)
BUYER_FIRST = True                     # live everywhere; tests/conftest.py pins it off only for fixtures written before v5.6
BUYER_FIRST_NET_ASK = "Before I put a number in writing, what does the seller need to net on an as-is cash close?"
BUYER_FIRST_HOLD = "Thanks, I have the seller's number. I need to verify the numbers before making an offer."


def best_buyer_number(deal):
    from engine.deal_controls import money
    return max((int(v) for b in (deal.get("buyers") or {}).values()
                if isinstance(b, dict) and b.get("anti_circumvention_confirmed") is True and not b.get("withdrawn")
                and (v := money(b.get("committed_price"))) and v > 0), default=0)


def buyer_cap(deal):
    best = best_buyer_number(deal)
    return best - FEE_FLOOR if best else 0


# v6.9 (2026-12-11 audit): strict buyer-first turned almost every automatic offer into "what does the seller need to net?" because hardly any
# deal has a buyer's committed number before the seller's yes, while the operator's standing order is that offers at or under the ceiling go out
# by themselves. "evidence" mode: with no committed buyer number, a written number may still go when the ceiling stands on real evidence
# (comps, an ARV on record, the operator's own ceiling) AND the metro already has BUYER_FIRST_MIN_BUYERS real cash buyers on file. An ask-only
# guess (engine/ceiling_evidence) or a thin metro keeps the strict rule. A committed buyer number still caps every offer (offer_ladder).
# BUYER_FIRST_MODE=strict restores v5.6 exactly.
BUYER_FIRST_MODE = "evidence"
BUYER_FIRST_MIN_BUYERS = 5


def buyer_first_mode():
    import os
    mode = (os.environ.get("BUYER_FIRST_MODE") or BUYER_FIRST_MODE).strip().lower()
    return mode if mode in {"strict", "evidence"} else BUYER_FIRST_MODE


def evidence_allows(deal):
    """True when evidence mode lets a written number go without a committed buyer number (see above)."""
    if buyer_first_mode() != "evidence":
        return False
    from engine import ceiling_evidence
    if not ceiling_evidence.evidenced(deal):
        return False
    try:
        from engine import buyer_first
        return buyer_first.metro_real_buyers(deal) >= BUYER_FIRST_MIN_BUYERS
    except Exception:                                                   # noqa: BLE001 - an unreadable buyer list keeps the strict rule
        LOGGER.warning("buyer-first: metro buyer count unreadable; keeping the strict rule")
        return False


def buyer_first_block(deal, price):
    """"" when a written seller number at `price` is allowed; else "no_confirmed_buyer_number" / "above_buyer_number_less_fee"."""
    if not BUYER_FIRST:                                                 # documented feature switch; production ships True
        return ""
    best = best_buyer_number(deal)
    if not best:
        return "no_confirmed_buyer_number"
    if int(_amount(price)) > best - FEE_FLOOR:
        return "above_buyer_number_less_fee"
    from engine.deal_controls import offer_hold                     # the funded-exit gate runs on every number that clears the ceiling
    if reason := offer_hold(deal, price):
        return reason
    return ""


def buyer_first_reply(deal):
    """The seller reply while no buyer number backs a written offer: ask the net, or (net known) say the numbers are being finalized."""
    return BUYER_FIRST_HOLD if (deal.get("facts") or {}).get("price_floor") else BUYER_FIRST_NET_ASK


WARM_DAYS = 21


def is_warm(deal, now=None):
    """v5.6: the seller side is talking: a reply in the last WARM_DAYS, or the deal is past the seller's floor."""
    if deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
        return False
    if stage_rank(deal.get("stage")) >= STAGES.index("FLOOR_CONFIRMED"):
        return True
    try:
        last = datetime.fromisoformat(str(deal.get("last_seller_at")))
    except ValueError:
        return False
    last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - last <= timedelta(days=WARM_DAYS)


def property_record(deal):
    street = str(deal.get("street") or "").strip()
    return bool(re.match(r"^\d{1,7}[A-Za-z]?(?:[-/]\d+)?\s+\S+", street)
                and re.fullmatch(r"[A-Z]{2}", str(deal.get("state") or "")))


def record_human_action(key, event, kind, contact, now):
    if key not in doc()["deals"]:
        return
    with desk_state.edit(path(), {"deals": {}}) as data:
        if deal := data["deals"].get(key):
            deal.setdefault("human_actions", {}).setdefault(event, {
                "kind": kind, "contact": contact, "at": now.isoformat(),
            })


def identifier(street, state):
    normalized = re.sub(r"[^a-z0-9]", "", (street + "|" + state).lower())
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def digits(phone):
    n = re.sub(r"\D", "", str(phone or ""))
    return "+1" + n[-10:] if (len(n) == 10 or len(n) == 11 and n.startswith("1")) else ""


def accepts_terms(text):
    first = clean(text).strip().splitlines()[0] if str(text or "").strip() else ""
    explicit = re.match(r"^(?:NC|non[- ]?circumvention) (?:confirmed|agreed)\b", first, re.I)
    return bool((PROTECT.search(first) or explicit) and not DECLINE.search(text) and "?" not in first
                and not re.search(r"\b(?:if|maybe|later|when you|only after|assuming)\b", first, re.I))


LISTING_QUOTE = True
_ADDRESS_LINE = re.compile(r"^\s*\d{1,6}\s+[A-Za-z0-9 .'-]{2,40}\b(?:st|street|ave|avenue|rd|road|dr|drive|ct|court|cir|circle|ln|lane|blvd|"
                           r"way|pl|place|ter|terrace|pkwy|hwy|trl|trail|pike|cv|cove)\.?\s*,?\s*$", re.I)


def _figure(raw) -> float | None:
    """v8.2.9: a captured figure with no digit (a bare "," after "asking price is,") is no number, never a crash."""
    digits_only = str(raw or "").replace(",", "")
    try:
        return float(digits_only) if re.search(r"\d", digits_only) else None
    except ValueError:
        return None


def seller_number(text):
    """Read a seller floor without mistaking rent, a combination or a clock for a bid."""
    text = clean(text)
    if LISTING_QUOTE and "\n" in text.strip() and any(_ADDRESS_LINE.match(ln) for ln in text.splitlines()):
        return None                    # v6.8 (Dec 10, "701 Seminole Circle / Fairfield, AL / $84,900"): another listing's ask, never a floor
    if "\n" in text.strip():
        for part in reversed(text.splitlines()):
            if (value := seller_number(part)) is not None:
                return value
    explicit = FLOOR.search(RENT.sub("", text))
    if explicit and not re.match(r"\s*(?:less|more) than|\s*(?:off|below|above) (?:ask|list)", text[explicit.end():], re.I):
        value = (_figure(explicit[1]) or 0) * (1000 if explicit[2] else 1)
        return int(value) if 5_000 <= value <= 20_000_000 else None
    band = re.match(r"^\s*(low|mid|high)[ -]+(\d{2,3})\s*(?:'s|s|k)\b", text, re.I)
    if band:
        base = int(band[2])
        value = base + {"low": 1, "mid": 5, "high": 8}[band[1].lower()] if base % 10 == 0 else base
        return value * 1000
    price_range = re.match(
        r"^\s*(?:between |around |about )?\$?([\d,]+)\s*(k)?\s*(?:-|to|and)\s*\$?([\d,]+)\s*(k)?(?=\s*[,!.\n]|\s*$)",
        text, re.I)
    if price_range:
        low, high = (int(_figure(price_range[i]) or 0) for i in (1, 3))
        if price_range[2] or price_range[4]:
            low *= 1000 if low < 1000 and (price_range[2] or price_range[4]) else 1
            high *= 1000 if high < 1000 and (price_range[2] or price_range[4]) else 1
        if 5_000 <= low <= high <= 20_000_000:
            return low
    price = re.match(r"^\s*(?:price[: ]+|around |about |firm at )?(\$)?\s*([\d,]+(?:\.\d+)?)\s*(k|grand|thousand)?(?=\s*(?:[,.!?\n]|$))", text, re.I)
    if price and (price[1] or price[3] or "," in price[2]) and not RENT.match(text.strip()):
        value = (_figure(price[2]) or 0) * (1000 if price[3] else 1)
        return int(value) if 5_000 <= value <= 20_000_000 else None
    price = re.search(r"\b(?:netting|net|needs? to net|bottom line|breaks? even (?:at|around)|at least|(?:would|will) (?:take|accept))\s*"
                      r"(?:of |is |at )?\$?([\d,]+(?:\.\d+)?)\s*(k)?\b", text, re.I)        # v5.6/v7.7: "netting $350k", "at least 165k"
    if price:
        value = (_figure(price[1]) or 0) * (1000 if price[2] else 1)
        return int(value) if 5_000 <= value <= 20_000_000 else None
    return None


# v8.1 (2026-12-16): an agent's counter in their own shorthand was never read, so the desk asked the seller's number again: "countering
# 54, may get him to 49k"  and "anything under $130k was rejected" . The counter is the seller's floor, the
# "may get him to" number a softer floor, and "under $X rejected" puts every number below $X on the rejected list.
COUNTER_PARSE = True
_NUM = r"\$?\s?(\d{2,3}(?:,\d{3})+|\d{1,7}(?:\.\d+)?)\s?(k|grand|thousand)?\b"
_COUNTER = re.compile(r"\bcounter(?:ing|ed|s)?\s*(?:offer\s*)?(?:at|with|of|to|is|was)?\s*" + _NUM, re.I)
_SOFT = re.compile(r"\b(?:get (?:him|her|them|the sellers?|my (?:client|seller)s?)|(?:he|she|they|the sellers?) (?:might|may|could|would) "
                   r"(?:come|go|drop|move)(?: down)?|come down|go down)\s*(?:down\s*)?to\s*" + _NUM, re.I)
_UNDER_REJECTED = re.compile(r"\b(?:anything |offers? |everything )?(?:under|below|less than)\s*" + _NUM +
                             r"[^.!?\n]{0,30}?\b(?:(?:was|were|got|has been|have been|is|are|been)\s+)?(?:rejected|declined|turned down|"
                             r"refused|a no|not accepted)|\b(?:won'?t|will not|wouldn'?t|not) (?:take|accept|consider) (?:anything )?"
                             r"(?:under|below|less than)\s*" + _NUM, re.I)


def _thousands(digits, unit):
    try:
        value = float(str(digits).replace(",", ""))
    except ValueError:
        return 0
    if unit or 10 <= value < 1000:
        value *= 1000
    return int(value) if 5_000 <= value <= 20_000_000 else 0


def counter_facts(text):
    """{"price_floor", "soft_floor", "reject_below"} read from an agent's counter shorthand (only what the text says)."""
    text = clean(text)
    out = {}
    if m := _COUNTER.search(text):
        if value := _thousands(m[1], m[2]):
            out["price_floor"] = value
            out["seller_counter"] = value
    if m := _SOFT.search(text):
        if value := _thousands(m[1], m[2]):
            out["soft_floor"] = value
            out.setdefault("price_floor", value)
    if m := _UNDER_REJECTED.search(text):
        digits, unit = (m[1], m[2]) if m[1] else (m[3], m[4])
        if value := _thousands(digits, unit):
            out["reject_below"] = value
            out.setdefault("price_floor", value)
    return out


# v8.1 (2026-12-16): threads that were over kept getting follow-ups and [UNANSWERED] rows: a retail flip whose agent said "fully renovated,
# $115K is not gonna work, don't waste your time" , under-contract-elsewhere replies (four threads)
#. close_reason() names why such a thread is over; the deal goes DEAD with that reason (an under-contract DEAD still
# allows the one backup note). Never on a deal WE have under contract or just had accepted.
AUTO_CLOSE = True
_RETAIL = re.compile(r"\b(?:(?:fully|completely|newly|totally|recently|beautifully) (?:renovated|remodeled|rehabbed|updated|redone)|"
                     r"move[- ]in ready|turn[- ]?key|(?:it'?s|this is) a (?:flip|full rehab)|brand new (?:kitchen|everything))\b", re.I)
_REJECT_HARD = re.compile(r"\b(?:not (?:gonna|going to) work|won'?t work|not even close|no(?:t)? lowball|way (?:too )?low|"
                          r"don'?t waste (?:my|your|our) time|stop wasting|not a fixer|not a (?:wholesale|investor) (?:deal|property))\b", re.I)
_WASTE = re.compile(r"\b(?:don'?t|do not|stop) wast(?:e|ing) (?:my|your|our) time\b", re.I)


def close_reason(deal, text):
    """Why a seller-side message ends this thread ("retail_flip", "under_contract_elsewhere", "do_not_waste_time"), or ""."""
    from engine import hot_reply_alerts, money_safety
    if not AUTO_CLOSE:
        return ""
    if deal.get("stage") in ("UNDER_CONTRACT", "ASSIGNED_CLOSED") or deal.get("contract_executed") or deal.get("accepted_at"):
        return ""
    body = hot_reply_alerts.strip_conditional_accept(hot_reply_alerts.strip_boilerplate(text)) \
        if hasattr(hot_reply_alerts, "strip_conditional_accept") else hot_reply_alerts.strip_boilerplate(text)
    if _RETAIL.search(body) and _REJECT_HARD.search(body):
        return "retail_flip"
    if _WASTE.search(body):
        return "do_not_waste_time"
    if (hot_reply_alerts._UNDER_CONTRACT.search(body) and not hot_reply_alerts._NOT_UNDER_CONTRACT.search(body)
            and not money_safety.accepts(body) and not re.search(r"\b(?:your|our) offer\b", body, re.I)):
        return "under_contract_elsewhere"
    return ""


# v8.2.11 (2026-12-18): a buyer was told a Hamilton house was "Vacant" because the word sat in a message with no statement behind
# it. Occupancy is now read only from a plain statement about the house: never a question, a quoted line, a negation ("not vacant",
# "no longer occupied"), a future delivery term ("will be vacant", "vacant at closing") or vacant land. The sentence is kept as
# occupancy_evidence, and buyer copy prints occupancy only when it has evidence (engine/property_record.buyer_occupancy).
OCCUPANCY_STRICT = True
_OCC_WORD = re.compile(r"\b(vacant|tenant[- ]occupied|owner[- ]occupied|rented|occupied)\b", re.I)
_OCC_NEGATED = re.compile(r"\b(?:not|isn'?t|is ?n[o']t|aren'?t|wasn'?t|no longer|never|neither|nor)\b(?:\s+\w+){0,2}\s*$", re.I)
_OCC_FUTURE = re.compile(r"\b(?:will be|would be|to be|can be|could be|should be|be delivered|delivered|deliver|at closing|by closing|"
                         r"before closing|upon closing|after closing|once|until|if|when|unless)\b", re.I)
_OCC_LAND = re.compile(r"\bvacant (?:land|lot|parcel|acre)", re.I)
_OCC_NORMAL = {"vacant": "vacant", "rented": "tenant-occupied", "occupied": "occupied"}


def occupancy_statement(text):
    """(value, sentence) for the first plain statement of occupancy in text, else None."""
    for line in str(text or "").splitlines():
        if line.lstrip().startswith(">"):
            continue
        for sentence in re.split(r"(?<=[.!?])\s+|;", line):
            m = _OCC_WORD.search(sentence)
            if not m or "?" in sentence or _OCC_LAND.search(sentence):
                continue
            if _OCC_NEGATED.search(sentence[:m.start()]) or _OCC_FUTURE.search(sentence):
                continue
            word = m.group(1).lower().replace(" ", "-")
            return _OCC_NORMAL.get(word, word), sentence.strip()[:160]
    return None


def facts(text):
    from engine.media_analyzer import LISTING_PHOTOS
    text = clean(text)
    out = {}
    if LISTING_PHOTOS.search(text):
        out.update(photos_available=True, photos_external=True)
    if OCCUPANCY_STRICT and (stated := occupancy_statement(text)):
        out.update(occupancy=stated[0], occupancy_evidence=stated[1])
    for name, pattern in (("occupancy", r"\b(vacant|tenant[- ]occupied|owner[- ]occupied|rented|occupied)\b"),
                          ("photos_available", r"(?:photos?|pictures?) (?:are |were )?(?:already )?(?:on ?line|attached|on (?:the )?listing|sent|current)"),
                          ("systems_condition", r"(?:roof|furnace|electrical|foundation|plumbing|HVAC|mechanicals)[^\n.!?]{0,130}\b(?:good|work|new|repair|leak|original|updated|bad)\w*[^\n.!?]{0,60}"),
                          ("walkthrough_access", r"(?:go check it out|walkthrough (?:is )?(?:open|available)|(?:any[ ]?time|monday|tuesday|wednesday|thursday|friday|saturday|sunday) (?:just needs|is (?:cool|good|fine)|after|works)|\b(?:lockbox|lock box)\b)"),
                          ("title_issues", TITLE.pattern),
                          # 2026-12-12 (a Fort Wayne deal: "$130k price point, buyer to pay title fees"): closing costs moved onto us
                          ("buyer_pays_closing", r"\bbuyer (?:to |would |will |must |needs to |has to )?pays? (?:all |the |for )?(?:title|closing|escrow)"
                                                 r"(?: and (?:closing|escrow|recording))?(?: fees| costs)?\b")):
        if name == "occupancy" and OCCUPANCY_STRICT:
            continue
        m = re.search(pattern, text, re.I)
        if m and not (name == "title_issues" and re.search(r"\b(?:no|without)\s*$", text[:m.start()], re.I)):
            out[name] = m.group(0)
    if lease := re.search(
        r"\b(?:lease (?:end(?:s| date)?|expir(?:es|ation)|runs|is (?:up|through))|leased)"
        r"\s*(?:at|on|is|through|until|to|:)?\s*([A-Za-z]{3,9}\s+\d{1,4}(?:,?\s+\d{4})?|"
        r"\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,4})?|the end of [A-Za-z]+|month[- ]to[- ]month)\b", text, re.I
    ):
        out["lease_end"] = lease[1]
    elif re.search(r"\bmonth[- ]to[- ]month\b", text, re.I):
        out["lease_end"] = "month-to-month"
    if floor := seller_number(text):
        out["price_floor"] = floor
    if COUNTER_PARSE:
        for k, v in counter_facts(text).items():
            out[k] = v if k != "price_floor" or "price_floor" not in out else out[k]
    rent = re.search(r"\b(?:rent(?:ed|s)?(?: (?:is|at|for|of))?|tenant pays)\s*[: ]*\$?([\d,]+)(?=\s*(?:/\s*mo|per month|a month|monthly|[.,!\n]|$))", text, re.I)
    if rent and 100 <= (monthly := int(_figure(rent[1]) or 0)) <= 50_000:
        out["monthly_rent"] = monthly
    if "\n" in text.strip():
        for part in text.splitlines():
            out.update(facts(part))
    return out


def repeated_question(body, known):
    topics = {"occupancy": r"vacant|occup(?:ied|ancy)|tenant|live there", "photos_available": r"photos?|pictures?",
              "systems_condition": r"roof|hvac|electri|foundation|mechanicals?|plumbing", "title_issues": r"title|liens?|litigation",
              "price_floor": r"bottom line|lowest price|seller.*(?:take|net)", "walkthrough_access": r"is .*access (?:possible|available)"}
    return any(known.get(key) and re.search(pattern, q, re.I) for q in re.findall(r"[^.!?\n]*\?", body)
               for key, pattern in topics.items())


_WEEKDAY_NAMES = "monday tuesday wednesday thursday friday saturday sunday".split()
_WEEKDAY_ABBR = {"mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3, "fri": 4, "sat": 5, "sun": 6}
_MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_DAY_WORD = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tues?|wed|thu(?:rs?)?|fri|sat|sun|tomorrow|today)\b\.?", re.I)
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTH_DAY = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", re.I)
_SLASH_DATE = re.compile(r"\b(1[0-2]|0?[1-9])/([12]\d|3[01]|0?[1-9])(?:/\d{2,4})?\b")
_ORDINAL = re.compile(r"\b(?:the\s+)?([12]\d|3[01]|0?[1-9])(st|nd|rd|th)\b", re.I)
_CLOCK = re.compile(r"\b(noon)\b|\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*([ap])\.?m\.?\b|\b(1[0-2]|0?[1-9]):([0-5]\d)\b", re.I)
AGREED = re.compile(r"^\W*(?:yes|yep|yeah|yup|sure|ok(?:ay)?|perfect|great|confirmed|sounds good|that works|works)\b|"
                    r"\b(?:works for (?:me|us|the seller)|that works|sounds good|see you (?:then|there)|confirmed|go ahead|all set|we'?re set|"
                    r"good for (?:me|us)|(?:is|are) (?:fine|good|great|perfect)|will work|works great|works)\b", re.I)


def parse_day_time(text, ref, zone):
    """v6.2 step 3c: (local datetime | None, flag) from a written day and time ("Monday the 14th at 2:30", "Dec 14 at 2:30pm",
    "Thursday at 1pm", "tomorrow at 10am"). A day of month wins over a weekday that disagrees with it (flag "weekday_mismatch");
    a bare "2:30" is afternoon from 1 to 6 (business hours); a day or time missing, or a result in the past, gives None."""
    if not zone or not text:
        return None, ""
    local = ref.astimezone(zone)
    today = local.date()
    date, flag = None, ""
    weekday = None
    if m := _DAY_WORD.search(text):
        w = m[1].lower()
        if w in ("today", "tomorrow"):
            date = today + timedelta(days=int(w == "tomorrow"))
        else:
            weekday = _WEEKDAY_NAMES.index(w) if w in _WEEKDAY_NAMES else _WEEKDAY_ABBR.get(w.rstrip("."))
    dom = None
    if m := _ISO_DATE.search(text):
        try:
            dom = datetime(int(m[1]), int(m[2]), int(m[3])).date()
        except ValueError:
            return None, "bad_date"
    elif m := _MONTH_DAY.search(text):
        month, day = _MONTHS[m[1][:3].lower()], int(m[2])
        for year in (today.year, today.year + 1):
            try:
                cand = datetime(year, month, day).date()
            except ValueError:
                continue
            if cand >= today:
                dom = cand
                break
    elif m := _SLASH_DATE.search(text):
        month, day = int(m[1]), int(m[2])
        for year in (today.year, today.year + 1):
            try:
                cand = datetime(year, month, day).date()
            except ValueError:
                continue
            if cand >= today:
                dom = cand
                break
    elif m := _ORDINAL.search(text):
        day = int(m[1])
        year, month = today.year, today.month
        for _ in range(3):
            try:
                cand = datetime(year, month, day).date()
            except ValueError:
                cand = None
            if cand and cand >= today:
                dom = cand
                break
            month += 1
            if month == 13:
                year, month = year + 1, 1
    if dom is not None:
        date = dom
        if weekday is not None and dom.weekday() != weekday:
            flag = "weekday_mismatch"                                  # keep the date they wrote, flag the disagreement
    elif weekday is not None and date is None:
        date = today + timedelta(days=(weekday - today.weekday()) % 7)
    if date is None:
        return None, ""
    c = _CLOCK.search(text)
    if not c:
        return None, "no_time"
    if c[1]:
        hour, minute = 12, 0
    elif c[2]:
        hour, minute = int(c[2]) % 12 + (12 if c[4].lower() == "p" else 0), int(c[3] or 0)
    else:
        hour, minute = int(c[5]), int(c[6])
        if 1 <= hour <= 6:
            hour += 12
        elif hour == 12:
            hour = 12
    when = datetime.combine(date, datetime.min.time(), zone).replace(hour=hour, minute=minute)
    if when <= local:
        return None, "past"                                            # never store a past day
    return when, flag


def confirmed_slot(text, sent_at, zone):
    """v6.2 step 3c: a walkthrough is confirmed only when THEY wrote a day and a time AND said yes (no question, no decline)."""
    when = slot(text, sent_at, zone)
    if not when or "?" in text or not AGREED.search(text) or re.search(r"\b(?:can'?t|cannot|won'?t work|doesn'?t work|not available)\b", text, re.I):
        return None
    return when


def slot(text, sent_at, zone):
    if not zone:
        return None
    # Require a day and a clock time; vague availability stays in the conversation.
    if re.search(r"\bor\b|between|after|before|around", text, re.I):
        return None
    when, _flag = parse_day_time(text, sent_at, zone)
    return when


def enqueue(deal, kind, who, text, trigger, *, lane=0, thread=None, subject=None):
    if not who:
        return
    actions = deal.setdefault("actions", {})
    key = hashlib.sha256("|".join([deal["id"], kind, who.lower(), trigger]).encode()).hexdigest()[:28]
    if key not in actions and kind in ("pitch", "metro_pitch"):
        from engine import deal_routing                       # v8.1 item 3: one pitch per (buyer identity, property), any trigger / kind
        if deal_routing.already_pitched(deal, who):
            ids = {c for c in deal_routing._identity(deal, who) if ("@" in c) == ("@" in who)}
            return next((a for a in actions.values() if a.get("kind") in deal_routing.PITCH_KINDS and a.get("status") in deal_routing.LIVE
                         and (deal_routing._email(a.get("to")) or deal_routing._digits(a.get("to"))) in ids), None)
    if key not in actions:
        actions[key] = {"id": key, "kind": kind, "to": who, "body": clean(text), "lane": lane,
                        "thread": thread or {}, "subject": subject or "", "status": "pending", "trigger": trigger}
    return actions[key]


def score(deal, now):
    f = deal.get("facts", {})
    value = deal.get("underwriting", {})
    spread = max(0, float(value.get("net_spread") or deal.get("expected_spread") or 0))
    n = sum(bool(b.get("anti_circumvention_confirmed")) for b in deal.get("buyers", {}).values())
    p = min(.9, .08 + .17 * bool(f.get("price_floor")) + .22 * bool(f.get("walkthrough_access"))
            + .06 * bool(f.get("systems_condition")) + min(n, 3) * .09)
    at = datetime.fromisoformat(deal.get("last_seller_at") or now.isoformat())
    age = max(0., (now - at).total_seconds() / 86400)
    return round(p * spread * (0.5 ** (age / 14)), 2)


# v6.1 item 4: a thread marked DEAD that gets a new positive message reopens and goes back to the negotiator
# (2026-12-09: "See if we can get the $54k" sat on a dead deal).
REVIVE = re.compile(
    r"\b(?:see if (?:we|they|the seller|i) (?:can|could)|can (?:we|you) (?:do|get|make|meet)|let'?s (?:do|talk|make|try)|"
    r"(?:would|will|could) (?:they|the seller|seller|my client|the owner) (?:take|do|accept|consider|go)|"
    r"(?:seller|client|owner|they|he|she) (?:will|would|may|might) consider|(?:a (?:little|bit) |somewhat |very )?flexible|"   # v6.7
    r"(?:still|very|definitely) interested|is still (?:available|for sale|on the market)|back on (?:the )?market|"
    r"\bcounter(?:ed|ing)?\b|(?:we|they|seller|the seller) (?:can|could|will) (?:do|accept|take)|open to|willing to|"
    r"how about|what about|price (?:drop|reduc)|reduced|came down|fell through|deal (?:fell|died|is off)|"
    r"(?:send|make|submit) (?:me |us )?(?:an |your )?offer|what(?:'s| is| would be) your (?:offer|number|best))\b"
    r"|\$\s*\d", re.I)
_NOT_REVIVE = re.compile(r"\b(?:not interested|no thanks?|no thank you|stop|remove|unsubscribe|don'?t (?:text|e-?mail|contact)|"
                         r"leave (?:me|us) alone|sold|closed|under contract|accepted (?:an|another) offer)\b", re.I)


PORTFOLIO_GOLD_ENABLED = True


def is_portfolio_gold(text):
    """v7.7: True when a seller/agent thread mentions portfolio/multiple properties/package/bulk/divest/liquidating."""
    s = str(text or "")
    if not s:
        return False
    if re.search(r"\b(?:portfolio|multiple\s+(?:properties|homes|houses|listings|deals)|bulk\s+(?:sale|deal|buy|sell|properties|portfolio)|divest\w*|liquidat\w*)\b", s, re.I):
        return True
    if re.search(r"\bpackage\b", s, re.I) and not re.search(r"\b(?:welcome|compensation|benefits|delivery|ups|fedex|tracking|closing|title)\s+package\b", s, re.I):
        return True
    return False


def revivable(deal: dict, text: str) -> bool:
    """A positive new message on a DEAD deal reopens it, unless the deal died for a reason no message can undo (no wholesalers, an opt-out
    or suppression, our own inspection cancellation, an operator mark) or the message itself is a stop, hostile or another dead word."""
    if deal.get("stage") != "DEAD" or deal.get("no_wholesalers") or deal.get("sms_suppressed_at") or deal.get("cancelled_at"):
        return False
    if str(deal.get("dead_reason") or "").startswith(("opt_out", "hard_stop", "operator")):
        return False
    from core import opt_out as _oo
    t = _oo.scrub(clean(text))                                           # v6.7: "not interested in discounting" is no stop
    return bool(REVIVE.search(t)) and not HOSTILE.search(t) and not DEAD.search(t) and not _NOT_REVIVE.search(t)


def revive(deal: dict, text: str, now) -> bool:
    """Reopen a revivable DEAD deal in place (stage back to where its facts put it, priority 0). -> True when it reopened."""
    if not revivable(deal, text):
        return False
    f = deal.get("facts") or {}
    stage = "WALKTHROUGH_OPEN" if f.get("walkthrough_access") else "FLOOR_CONFIRMED" if f.get("price_floor") else \
        "CONDITION_KNOWN" if f else "INQUIRY"
    deal.update(stage=stage, priority=0, revived_at=now.isoformat(), revived_from=deal.get("dead_reason") or deal.get("status") or "dead",
                status="revived", offer_engaged=True)
    deal.pop("dead_reason", None)
    return True


def canonical_lock_spec(street: Any, state: Any = "") -> dict[str, Any] | None:
    """Locked canonical facts for active contracted deals that must never drift across channels."""
    st_norm = re.sub(r"[^a-z0-9]+", " ", str(street or "").lower()).strip()
    st_code = str(state or "").strip().upper()
    if st_norm.startswith("2229 hamilton") and (not st_code or st_code == "OH"):
        return {
            "beds": 2,
            "baths": 1,
            "sqft": 990,
            "buyer_price": 103000,
            "contract_price": 95000,
            "rehab": 12500,
            "rehab_tier": "light-cosmetic",
            "rehab_estimate_band": [10000, 15000],
            "arv": 157500,
            "arv_band": [155000, 160000],
            "hud_fmr": 1340,
            "hud_safmr_by_br": {"2br": 1340, "3br": 1600},
            "annual_taxes": 1283,
            "teaser": (
                "2 bed / 1 bath ranch (990 sq ft + full basement + family room addition), "
                "prior contained stove fire remodeled, ~$10K-$15K cosmetic prep, ARV ~$155K-$160K+, "
                "taxes ~$1,283/yr, FY27 HUD SAFMR $1,340/mo 2BR / $1,600/mo 3BR conversion."
            ),
        }
    return None


# v8.1 (2026-12-16): A contracted deal showed four buyer prices in one day: the v8.0 lock wrote $103,000 into every pitch while the dispo
# ladder had stepped the ledger to $100,500 and the price-update notes and [DEAL-AT-RISK] said $100,500. The ladder's current step now
# wins, so every pitch, text, packet and alert reads one number.
LADDER_IS_CANONICAL = True


# v8.2 (2026-12-17, operator: one exact buyer price on a contracted deal "everywhere", no step-down unless he says so): a deal's
# `buyer_price_pin` (set with `python -m engine.deal_ledger --pin-price KEY PRICE`) wins over the canonical spec and the dispo ladder in
# every pitch, text, packet and follow-up, and the dispo ladder never steps a pinned deal. `buyer_disclosures` (a list of sentences) rides
# in every buyer pitch, text and packet for that deal. PIN_PRICE off = v8.1 (the ladder's step wins).
PIN_PRICE = True


def pinned_buyer_price(deal: Any) -> int:
    if not PIN_PRICE or not isinstance(deal, dict):
        return 0
    try:
        value = _amount(deal.get("buyer_price_pin"))
    except Exception:                                                     # noqa: BLE001
        return 0
    return int(value) if value and value > 0 else 0


def buyer_disclosures(deal: Any) -> list[str]:
    if not PIN_PRICE or not isinstance(deal, dict):
        return []
    rows = deal.get("buyer_disclosures") or []
    if isinstance(rows, str):
        rows = [rows]
    return [str(r).strip() for r in rows if str(r or "").strip()]


def apply_canonical_deal_facts(deal: dict[str, Any]) -> dict[str, Any]:
    """Enforce locked canonical deal numbers/specs on a deal dict without mutating caller expectations on unrelated deals."""
    if not isinstance(deal, dict):
        return deal
    spec = canonical_lock_spec(deal.get("street"), deal.get("state"))
    if not spec:
        if pin := pinned_buyer_price(deal):
            out = dict(deal)
            out["buyer_price"] = pin
            out["underwriting"] = {**(out.get("underwriting") or {}), "buyer_price": pin}
            return out
        return deal
    out = dict(deal)
    out["beds"] = spec["beds"]
    out["baths"] = spec["baths"]
    out["sqft"] = spec["sqft"]
    price = spec["buyer_price"]
    if LADDER_IS_CANONICAL and (step := _amount((deal.get("dispo_ladder") or {}).get("price"))):
        price = int(step)                                           # v8.1: the dispo ladder's current step is the one buyer price
    if pin := pinned_buyer_price(deal):
        price = pin                                                 # v8.2: the operator's pin wins over the spec and the ladder
    out["buyer_price"] = price
    if not out.get("contract_price"):
        out["contract_price"] = spec["contract_price"]
    out["rehab"] = spec["rehab"]
    out["arv"] = spec["arv"]
    out["hud_fmr"] = spec["hud_fmr"]
    out["annual_taxes"] = spec["annual_taxes"]
    facts = dict(out.get("facts") or {})
    facts.setdefault("price_floor", spec["contract_price"])
    facts["monthly_rent"] = spec["hud_fmr"]
    facts["rehab_estimate_band"] = spec["rehab_estimate_band"]
    facts["arv_band"] = spec["arv_band"]
    facts["rehab_tier"] = spec["rehab_tier"]
    out["facts"] = facts
    uw = dict(out.get("underwriting") or {})
    uw["buyer_price"] = price
    uw["arv"] = spec["arv"]
    uw["rehab"] = spec["rehab"]
    uw["rehab_tier"] = spec["rehab_tier"]
    uw["hud_fmr"] = spec["hud_fmr"]
    uw["hud_safmr_by_br"] = dict(spec["hud_safmr_by_br"])
    uw["hud"] = {"year": "2027", "rents": {"2": 1340, "3": 1600}, "level": "zip"}
    uw["annual_taxes"] = spec["annual_taxes"]
    out["underwriting"] = uw
    out["teaser"] = spec["teaser"]
    if CANONICAL_FIGURES_OUT:
        _scrub_unverified_figures(out)
    if VERIFIED_FACTS_OUT:
        _scrub_unverified_facts(out)
    return out


# v8.2.13 (2026-12-18, operator directive: no ARV or repair-cost claim without evidence): the locked spec above carries an ARV and a rehab
# figure typed into the code, with no comps or inspection behind them, and every contract text, packet and teaser for that deal repeated
# them ("ARV $157k, light-cosmetic ($12k)"). Now apply_canonical_deal_facts hands buyer copy no ARV / rehab figure, band or tier for a
# locked-spec deal: the copy of the deal it returns has them removed (stored ones too) and `figures_unverified` set, so every builder
# falls back to wording with no number. Price, beds / baths / sqft, HUD rent and taxes stay. CANONICAL_FIGURES_OUT off = v8.2.12.
CANONICAL_FIGURES_OUT = True
_UNVERIFIED_KEYS = ("arv", "rehab", "rehab_tier", "arv_band", "rehab_estimate_band", "media_arv", "media_rehab")


def _scrub_unverified_figures(out: dict[str, Any]) -> None:
    for key in _UNVERIFIED_KEYS:
        out.pop(key, None)
    for part in ("facts", "underwriting"):
        if isinstance(out.get(part), dict):
            out[part] = {k: v for k, v in out[part].items() if k not in _UNVERIFIED_KEYS}
    out.pop("teaser", None)
    out["figures_unverified"] = True


def figures_unverified(deal: Any) -> bool:
    return bool(isinstance(deal, dict) and deal.get("figures_unverified"))


# v8.2.14 (operator 2026-12-18: "Remove unsupported ARV, rehab, occupancy, rental income, yield, Section 8, bedroom, access and deposit
# assumptions from future generation"): beds / baths / sq ft, HUD / SAFMR rents, a monthly rent and occupancy written into the locked spec
# were never verified either. The copy apply_canonical_deal_facts returns now has them removed (stored ones too) and `verified_copy_only`
# set: builders fall back to the price, "as-is" and the deal's own `verified_lines`, and engine/verified_copy.py refuses any outgoing text
# about that deal that still names one of those claims. VERIFIED_FACTS_OUT off = v8.2.13.
VERIFIED_FACTS_OUT = True
_UNVERIFIED_FACT_KEYS = ("beds", "baths", "sqft", "hud_fmr", "hud_safmr_by_br", "hud", "monthly_rent", "rent", "occupancy", "occupied",
                         "vacant", "tenant", "section8", "yield", "cap_rate", "access", "lockbox", "emd", "deposit")


def _scrub_unverified_facts(out: dict[str, Any]) -> None:
    for key in _UNVERIFIED_FACT_KEYS:
        out.pop(key, None)
    for part in ("facts", "underwriting"):
        if isinstance(out.get(part), dict):
            out[part] = {k: v for k, v in out[part].items() if k not in _UNVERIFIED_FACT_KEYS}
    out.pop("teaser", None)
    out["verified_copy_only"] = True


def verified_copy_only(deal: Any) -> bool:
    return bool(isinstance(deal, dict) and (deal.get("verified_copy_only") or (VERIFIED_FACTS_OUT and deal.get("figures_unverified"))))


# v8.2.13 (2026-12-18): a seller message moves a deal one documented step at a time. Dec 18: "the seller will accept $71,000 ... not in the
# $50,000s" set accepted_at with accepted_price = our $53,000 offer, and the deal started buyer hunting. Now a number they name that isn't ours is
# a counter, "willing to accept ... subject to proof of funds" is a conditional (seller_willing_at, never accepted_at), an unconditional yes to
# our own number is accepted, and "fully executed / signed by all parties" is only a claim (execution_claimed_at): contract_executed is set
# only by the operator or the escrow record. Each reading keeps its evidence sentence and message id.
STATUS_EVIDENCE_LIMIT = 20


def _record_acceptance(deal, f, text, message_id, now):
    from engine import money_safety
    if HOSTILE.search(text) or DEAD.search(text):
        return
    reading = money_safety.acceptance(text, offers_made(deal))
    kind, price = reading.get("kind"), reading.get("price")
    if kind == "none":
        return
    log = deal.setdefault("status_evidence", [])
    log.append({"message_id": message_id, "at": now.isoformat(), "kind": kind, "price": price,
                "evidence": str(reading.get("evidence") or "")[:240]})
    del log[:-STATUS_EVIDENCE_LIMIT]
    ask_val = _amount(deal.get("ask"))
    if price and ask_val > 0 and float(price) > 2.5 * ask_val:            # a whole-package number is never this house's floor
        f.setdefault("portfolio_price_floor", int(price))
        return
    if kind == "counter" and price:
        f["seller_counter"] = int(price)
        deal["last_counter_amount"] = int(price)
        f.setdefault("price_floor", int(price))
    elif kind == "conditional":
        deal.update(seller_willing_at=now.isoformat(), seller_willing_message_id=message_id)
        if price:
            deal["seller_willing_price"] = int(price)
            f.setdefault("price_floor", int(price))
    elif kind == "accepted" and price and not deal.get("accepted_at"):
        deal.update(accepted_at=now.isoformat(), accepted_price=int(price), accepted_message_id=message_id)
        f.setdefault("price_floor", int(price))
    elif kind == "executed_claim":
        deal.setdefault("execution_claimed_at", now.isoformat())
        deal.setdefault("execution_claim_message_id", message_id)


def apply_message(deal, *, who, role, text, message_id, now, thread=None, authorized_funding=False, queue_buyer_reply=True):
    """Apply each inbound once. Money, signatures and counterparty identities never come from model instructions."""
    if not message_id or message_id in deal.setdefault("observed", {}):
        return
    deal["observed"][message_id] = now.isoformat()
    from engine import hot_reply_alerts                              # v6.2 step 3f: a broker's legal footer never sets a stage
    text = clean(hot_reply_alerts.strip_boilerplate(text))
    who = who.strip().lower()
    participants = deal.setdefault("buyers", {})
    f = deal.setdefault("facts", {})
    if role == "seller" and deal.get("stage") == "DEAD":
        revive(deal, text, now)
    if deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
        return
    if role == "seller":
        from engine import channel                                        # v5.8: answer on the channel they last used
        channel.note(deal, thread, now, sender=who)
        deal["seller_thread"] = thread or deal.get("seller_thread", {})
        deal["agent_email"] = who if "@" in who else deal.get("agent_email", "")
        deal["last_seller_at"] = now.isoformat()
        deal["last_said"] = re.sub(r"\s+", " ", text).strip()[:160]          # v5.6: for the money call sheet
        new_facts = facts(text)
        ask_val = _amount(deal.get("ask"))
        if new_facts.get("price_floor") and ask_val > 0 and float(new_facts["price_floor"]) > 2.5 * ask_val:
            f["portfolio_price_floor"] = new_facts.pop("price_floor")
            deal["portfolio_gold"] = True
            deal["priority"] = 0
            deal.setdefault("portfolio_gold_at", now.isoformat())
            tags = deal.setdefault("tags", [])
            if "PORTFOLIO_GOLD" not in tags:
                tags.append("PORTFOLIO_GOLD")
        f.update(new_facts)
        if PORTFOLIO_GOLD_ENABLED and is_portfolio_gold(text):
            deal["portfolio_gold"] = True
            deal.setdefault("portfolio_gold_at", now.isoformat())
            tags = deal.setdefault("tags", [])
            if "PORTFOLIO_GOLD" not in tags:
                tags.append("PORTFOLIO_GOLD")
        from engine import money_safety                                   # v5.8: assignment refusals and acceptances
        if money_safety.forbids_assignment(text):
            deal.update(no_assignment=True, no_assignment_words=text[:300])
        if money_safety.ACCEPTANCE_STRICT:                                # v8.2.13: counter / willing / accepted / executed claim, with evidence
            _record_acceptance(deal, f, text, message_id, now)
        elif (not deal.get("accepted_at") and money_safety.accepts(text) and (made := offers_made(deal))
                and not HOSTILE.search(text) and not DEAD.search(text)):
            price = int(_amount(deal.get("last_cash_offer")) or max(made))
            deal.update(accepted_at=now.isoformat(), accepted_price=price)
            f.setdefault("price_floor", price)
        from engine import pof                                            # v5.8: an agent's POF ask -> the top 3 buyers' own POF
        if pof.ASKS_POF.search(text) and not deal.get("pof_requested_at"):
            deal["pof_requested_at"] = now.isoformat()
            pof.on_agent_request(deal, message_id, text)                  # v6.0 item 16: buyers + lender letter + [POF-REQUEST]
        try:                                                              # v6.1 item 7: a call request stays in the digest until logged
            from engine import calls_owed
            calls_owed.note(deal, text, now, who=str(deal.get("agent_name") or ""))
        except Exception:                                                 # noqa: BLE001 - never stops reading a reply
            LOGGER.warning("calls_owed note failed", exc_info=True)
        from engine import offer_ladder                                   # v5.9: a no to our number is never re-sent; "no wholesalers" is dead
        offer_ladder.record_rejection(deal, text, message_id)
        if COUNTER_PARSE and (below := new_facts.get("reject_below")):    # v8.1: "anything under $130k was rejected"
            deal.setdefault("rejected_offers", {})[f"{message_id or 'msg'}-under"] = int(below) - 1
        if COUNTER_PARSE and new_facts.get("seller_counter"):
            deal["last_counter_amount"] = int(new_facts["seller_counter"])
        if offer_ladder.NO_WHOLESALER.search(text):
            deal.update(stage="DEAD", priority=9, no_wholesalers=True, status="no_wholesalers")
            return
        prior = deal.get("stage", "INQUIRY")
        if reason := close_reason(deal, text):                            # v8.1: the thread is over; nothing more is sent on it
            deal.update(stage="DEAD", priority=9, dead_reason=reason, closed_at=now.isoformat())
            return
        if HOSTILE.search(text) or DEAD.search(text):
            deal.update(stage="DEAD", priority=9)
            if not HOSTILE.search(text):
                from engine import agent_network
                agent_network.tag_agent(deal, reason="dead_or_overpriced", now=now)
            return
        booked = [b for b in participants.values() if b.get("pending_slot") and b.get("booking_requested_id")
                  and thread and b["booking_requested_id"] in (thread.get("references") or []) + [thread.get("in_reply_to")]]
        if (len(booked) == 1 and re.fullmatch(r"(?:yes[, .!]*)?(?:confirmed|yes|that works|works|booked|see you then)[.!,\s]*", text.strip(), re.I)
                and datetime.fromisoformat(booked[0]["pending_slot"]) > now):
            b = booked[0]
            b["booked_slot"] = b.pop("pending_slot")
            deal["stage"] = "WALKTHROUGH_BOOKED"
            enqueue(deal, "booking_confirmed", b["contact"], "Your walkthrough is confirmed for " + b["booked_slot"] + " local time.", message_id, thread=b.get("thread"))
        else:
            stage = ("WALKTHROUGH_OPEN" if f.get("walkthrough_access") else "FLOOR_CONFIRMED" if f.get("price_floor") else "CONDITION_KNOWN" if f else "INQUIRY")
            deal["stage"] = max((prior, stage), key=STAGES.index)
        deal["priority"] = 0 if (f.get("walkthrough_access") or f.get("price_floor") or deal.get("portfolio_gold")) else 1
        if deal.get("stage") == "UNDER_CONTRACT" or deal.get("contract_executed"):
            try:
                from engine import dispo_launch
                dispo_launch.ensure_launch_pack(deal.get("id", ""), deal, now=now)
            except Exception:  # noqa: BLE001
                LOGGER.warning("dispo_launch pack failed on apply_message", exc_info=True)
    else:
        b = participants.setdefault(who, {"contact": who})
        b["thread"] = thread or b.get("thread", {})
        b.setdefault("replied_at", now.isoformat())                       # v6.5: the first buyer reply (buyer_shortlist SLA / telemetry)
        from core import opt_out as _oo
        if HOSTILE.search(text) or re.search(r"\b(?:pass on this|not interested|can't make it|backing out)\b", _oo.scrub(text), re.I):
            b["withdrawn"] = True
            return
        b["interested"] = True
        from engine import pof                                            # v5.8: written consent to share this buyer's POF on this deal
        if pof.gives_consent(text):
            b["pof_share_consent"] = message_id
            pof.record_consent(who, deal["id"], message_id, now)
        if b.get("qualified") and b.get("anti_circumvention_confirmed") and deal.get("stage") in STAGES[:4]:
            deal["stage"] = "BUYER_MATCHED"
        if re.search(r"\bsigned (?:deals|contracts) only\b", text, re.I):
            b["signed_deals_only"] = True
        b["box"] = {"zips": re.findall(r"\b\d{5}\b", text), "text": text[:500]} if re.search(r"\b(?:buy box|rehab|up to|max|ZIP)\b", text, re.I) else b.get("box", {})
        if (b.get("terms_sent_id") and thread and b["terms_sent_id"] in [thread.get("in_reply_to"), *thread.get("references", [])]
                and (not b.get("terms_mailbox") or b["terms_mailbox"] == thread.get("mailbox")) and accepts_terms(text)):
            b.update(anti_circumvention_confirmed=True, confirmation_message_id=message_id)
            if b.get("qualified") and deal.get("stage") in STAGES[:4]:
                deal["stage"]="BUYER_MATCHED"
        if b.get("anti_circumvention_confirmed"):
            for action in deal.get("actions",{}).values():
                if action["to"]==who and action["kind"] in ("terms", "pitch", "metro_pitch") and action["status"]=="pending":
                    action["status"]="superseded"
        if not b.get("anti_circumvention_confirmed"):
            if queue_buyer_reply:
                enqueue(deal, "terms", who, TERMS, message_id, thread=b["thread"])
        else:
            proposed = slot(text, now, zone_for(deal))
            timely = proposed and proposed >= now + timedelta(hours=float(deal.get("notice_hours", 0)))
            if timely and deal.get("seller_thread") and deal.get("agent_email"):
                if queue_buyer_reply and b.get("confirmation_message_id") == message_id:
                    release = buyer_release(deal, booking=True)
                    anti_circumvention_guard(release,deal,b)
                    enqueue(deal,"address_and_window",who,release,message_id,thread=b["thread"])
                b["pending_slot"] = proposed.isoformat()
                a = enqueue(deal, "request_booking", deal["agent_email"], "Could you confirm a local partner walkthrough on " + proposed.strftime("%A %B %d at %I:%M %p %Z") + "?", message_id, thread=deal["seller_thread"])
                a["buyer"] = who
            elif queue_buyer_reply:
                body = buyer_release(deal, booking=False)
                anti_circumvention_guard(body, deal, b)
                enqueue(deal, "address_and_window", who, body, message_id, thread=b["thread"])
        if authorized_funding:
            b["funding_evidence_id"] = message_id
    deal["ev"] = score(deal, now)


def _deal_year_built(deal):
    """Best-known integer year built on a deal record, or None when unknown."""
    facts = deal.get("facts") or {}
    for cand in (deal.get("year_built"), facts.get("year_built")):
        if cand is not None:
            m = re.search(r"\b(1[789]\d\d|20[0-2]\d)\b", str(cand))
            if m:
                return int(m.group(1))
    details = ((deal.get("audit") or {}).get("raw") or {}).get("details") or ()
    for item in details if isinstance(details, (list, tuple)) else ():
        if isinstance(item, dict) and "year" in str(item.get("category") or "").lower():
            for line in item.get("text") or ():
                if m := re.search(r"\b(1[789]\d\d|20[0-2]\d)\b", str(line)):
                    return int(m.group(1))
    return None


def fits_buyer(deal, buyer, *, hunt=False):
    """The buyer's stated limits allow this deal. v7.3 (Dec 12, a Detroit deal: 3 of 14 shortlisted buyers skipped buy_box_mismatch): an
    unknown fact never counts as a mismatch (no unit beds on record = not "too few beds"); on a hunting deal (under contract / buyer hunt)
    the price test uses the buyer's real price (our contract price + the fee floor) instead of the seller's opening floor."""
    if buyer.get("signed_deals_only") and (deal.get("stage") != "UNDER_CONTRACT" or not deal.get("signed_assignable_agreement_id")):
        return False
    zip_code = str(deal.get("zip") or "")
    allowed = [str(z) for z in buyer.get("allowed_zips") or ()]
    excluded_z = {str(z) for z in buyer.get("excluded_zips") or ()}
    near = hunt and bool(zip_code) and any(z[:3] == zip_code[:3] for z in allowed)   # v7.3: on a hunt the ZIP list is a preference in its area
    if zip_code in excluded_z or allowed and zip_code not in allowed and not near:
        return False
    if min_year := buyer.get("min_year_built"):
        yr = _deal_year_built(deal)
        if yr and yr < int(min_year):
            return False
    description = " ".join(str(deal.get(k) or "") for k in ("neighborhood","property_type","teaser","description")).casefold()
    if any(str(n).casefold() in description for n in buyer.get("excluded_neighborhoods", ())):
        return False
    units = deal.get("unit_beds") or []
    if buyer.get("multifamily_only") and len(units) < 2 and not re.search(r"duplex|triplex|fourplex|multi[- ]?family", description):
        return False
    if buyer.get("min_unit_beds") and units and any(str(n).isdigit() and int(n) < buyer["min_unit_beds"] for n in units):
        return False
    ceiling = buyer.get("max_price")
    if not ceiling:
        return True
    price = float(deal.get("facts", {}).get("price_floor") or 0)
    if hunt:
        from engine import dispo_ladder
        contract = dispo_ladder.contract_price(deal)
        price = contract + 1000 if contract else price
    return price <= float(ceiling)



def fits_buyer_hunt(deal, buyer):
    """v7.3b: the looser buy-box fit a verified buyer gets on a contracted / hunting deal (same 3-digit ZIP area,
    price against contract + $1,000, unknown unit beds pass)."""
    return fits_buyer(deal, buyer, hunt=True)

def upsert(street, state, now, **fields):
    key = identifier(street, state)
    with desk_state.edit(path(), {"deals": {}}) as data:
        d = data["deals"].setdefault(key, {"id": key, "street": street, "state": state, "stage": "INQUIRY", "facts": {}, "buyers": {}})
        for name, value in fields.items():
            if name == "facts":
                for k, v in value.items():
                    d["facts"].setdefault(k, v)
            elif name in ("stage", "priority") and d.get("observed"):
                continue
            elif name not in d or name in ("stage", "priority") and not d.get("seeded"):
                d[name] = value
        d["seeded"] = True
        locked = apply_canonical_deal_facts(d)
        if locked is not d:
            d.update(locked)
        d["ev"] = score(d, now)
        snapshot = dict(d) if (d.get("stage") == "UNDER_CONTRACT" or d.get("contract_executed")) else None
    if snapshot:
        try:
            from engine import dispo_launch
            dispo_launch.ensure_launch_pack(key, snapshot, now=now)
        except Exception:  # noqa: BLE001
            LOGGER.warning("dispo_launch pack failed on upsert", exc_info=True)
    return key
