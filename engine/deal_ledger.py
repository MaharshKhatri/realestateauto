"""Deal facts, participant-scoped permissions and a durable queue for coordinated replies."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

from engine import desk_state
from engine.outreach_policy import anti_circumvention_guard, buyer_release, clean, zone_for

TERMS = ("Please confirm in writing that you won't contact the seller or listing agent directly "
         "and that you'll work through Khatri Acquisitions on an assignment or a 50/50 JV. "
         "Once confirmed, I can share the address and the comp summary.")
STAGES = ("INQUIRY", "CONDITION_KNOWN", "FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "BUYER_MATCHED",
          "WALKTHROUGH_BOOKED", "UNDER_CONTRACT", "ASSIGNED_CLOSED", "DEAD")
DEAD = re.compile(r"\b(?:already sold|has sold|is sold|no longer available|withdrawn|off the market|deal is dead)\b", re.I)
HOSTILE = re.compile(r"\b(?:don'?t|do not|won'?t|will not) (?:work|deal) with wholesalers|tired of (?:this|the) (?:bs|bullshit)|\b(?:remove me|unsubscribe|leave me alone)\b|^\s*stop[.!\s]*$", re.I)
CALL = re.compile(r"\b(?:call me|give me a call|please call|must (?:call|speak)|phone call|by phone only|won't (?:email|text))\b", re.I)
REFUSES = re.compile(r"\b(?:no|won't|cannot|can't|refuse to|don't|do not) (?:use )?(?:email|text)|\b(?:phone|call|voice) only\b", re.I)
RENT = re.compile(r"\$?\s*[\d,]+(?:\.\d+)?\s*(?:/\s*(?:mo(?:nth)?|mth)|(?:per |a )?month(?:ly)?(?:[ -]to[ -]month)?)|(?:rent(?:ed)?(?: for| is| of)?|monthly)\s*\$\s*[\d,]+", re.I)
FLOOR = re.compile(r"(?:bottom (?:line|like)|seller (?:will take|wants|would sell[^.\n]{0,45}?for)|won'?t take less tha[nt]|floor(?: is)?|lowest(?: is)?|will accept|asking(?: price)?(?: is)?)\s*(?:is|of|at|:)?\s*\$?\s*([\d,]+(?:\.\d+)?)\s*([kK]?)\b", re.I)
PROTECT = re.compile(r"^(?:yes[, .-]*)?(?:confirmed|agreed|i agree|we agree|i confirm|we confirm|(?:i |we )?won't go around you)\b", re.I)
DECLINE = re.compile(r"\b(?:not agree|don't agree|cannot agree|unless|except|subject to|not confirmed|do not confirm|disagree)\b", re.I)
MONEY = re.compile(r"\b(?:sign (?:the|this|our|a) (?:agreement|contract|offer)|wire|earnest money|proof of funds|pof|emd|waive inspection)\b", re.I)
TITLE = re.compile(r"\b(?:title defect|pending litigation|cloud(?:ed)? (?:on )?title|active lien|quiet title|land contract|unreleased lien)\b", re.I)
NOON = timezone.utc


def path():
    return desk_state.directory() / "deals_ledger.json"


def doc():
    return desk_state.read(path(), {"deals": {}})


def identifier(street, state):
    normalized = re.sub(r"[^a-z0-9]", "", (street + "|" + state).lower())
    return hashlib.sha256(normalized.encode()).hexdigest()[:16]


def digits(phone):
    n = re.sub(r"\D", "", str(phone or ""))
    return "+1" + n[-10:] if (len(n) == 10 or len(n) == 11 and n.startswith("1")) else ""


def facts(text):
    text = clean(text)
    out = {}
    for name, pattern in (("occupancy", r"\b(vacant|tenant[- ]occupied|owner[- ]occupied|rented|occupied)\b"),
                          ("photos_available", r"(?:photos?|pictures?) (?:are |were )?(?:already )?(?:on ?line|attached|on (?:the )?listing|sent|current)"),
                          ("systems_condition", r"(?:roof|furnace|electrical|foundation|plumbing|HVAC|mechanicals)[^\n.!?]{0,130}\b(?:good|work|new|repair|leak|original|updated|bad)\w*[^\n.!?]{0,60}"),
                          ("walkthrough_access", r"(?:go check it out|walkthrough (?:is )?(?:open|available)|(?:any[ ]?time|monday|tuesday|wednesday|thursday|friday|saturday|sunday) (?:just needs|is (?:cool|good|fine)|after|works)|\b(?:lockbox|lock box)\b)"),
                          ("title_issues", TITLE.pattern)):
        m = re.search(pattern, text, re.I)
        if m and not (name == "title_issues" and re.search(r"\b(?:no|without)\s*$", text[:m.start()], re.I)):
            out[name] = m.group(0)
    floor = FLOOR.search(RENT.sub("", text))
    if floor:
        amount = float(floor[1].replace(",", "")) * (1000 if floor[2] else 1)
        if 5000 <= amount <= 20_000_000:
            out["price_floor"] = amount
    return out


def repeated_question(body, known):
    topics = {"occupancy": r"vacant|occup(?:ied|ancy)|tenant|live there", "photos_available": r"photos?|pictures?",
              "systems_condition": r"roof|hvac|electri|foundation|mechanicals?|plumbing", "title_issues": r"title|liens?|litigation",
              "price_floor": r"bottom line|lowest price|seller.*(?:take|net)", "walkthrough_access": r"is .*access (?:possible|available)"}
    return any(known.get(key) and re.search(pattern, q, re.I) for q in re.findall(r"[^.!?\n]*\?", body)
               for key, pattern in topics.items())


def slot(text, sent_at, zone):
    if not zone:
        return None
    # Require a day and a clock time; vague availability stays in the conversation.
    day = re.search(r"\b(\d{4}-\d{2}-\d{2}|monday|tuesday|wednesday|thursday|friday|saturday|sunday|tomorrow|today)\b", text, re.I)
    clock = re.search(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(am|pm)\b", text, re.I)
    if not day or not clock or re.search(r"\bor\b|between|after|before|around", text, re.I):
        return None
    local = sent_at.astimezone(zone)
    word = day[1].lower()
    if word in ("today", "tomorrow"):
        date = local.date() + timedelta(days=int(word == "tomorrow"))
    elif "-" in word:
        try:
            date = datetime.fromisoformat(word).date()
        except ValueError:
            return None
    else:
        delta = ("monday tuesday wednesday thursday friday saturday sunday".split().index(word) - local.weekday()) % 7
        date = local.date() + timedelta(days=delta)
    hour = int(clock[1]) % 12 + (12 if clock[3].lower() == "pm" else 0)
    when = datetime.combine(date, datetime.min.time(), zone).replace(hour=hour, minute=int(clock[2] or 0))
    return when if when > local else None


def enqueue(deal, kind, who, text, trigger, *, lane=0, thread=None, subject=None):
    if not who:
        return
    actions = deal.setdefault("actions", {})
    key = hashlib.sha256("|".join([deal["id"], kind, who.lower(), trigger]).encode()).hexdigest()[:28]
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


def apply_message(deal, *, who, role, text, message_id, now, thread=None, authorized_funding=False):
    """Apply each inbound once. Money, signatures and counterparty identities never come from model instructions."""
    if not message_id or message_id in deal.setdefault("observed", {}):
        return
    deal["observed"][message_id] = now.isoformat()
    text = clean(text)
    who = who.strip().lower()
    participants = deal.setdefault("buyers", {})
    f = deal.setdefault("facts", {})
    if deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
        return
    if role == "seller":
        deal["seller_thread"] = thread or deal.get("seller_thread", {})
        deal["agent_email"] = who if "@" in who else deal.get("agent_email", "")
        deal["last_seller_at"] = now.isoformat()
        f.update(facts(text))
        prior = deal.get("stage", "INQUIRY")
        if HOSTILE.search(text) or DEAD.search(text):
            deal.update(stage="DEAD", priority=9)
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
        deal["priority"] = 0 if f.get("walkthrough_access") or f.get("price_floor") else 1
    else:
        b = participants.setdefault(who, {"contact": who})
        b["thread"] = thread or b.get("thread", {})
        if HOSTILE.search(text) or re.search(r"\b(?:pass on this|not interested|can't make it|backing out)\b", text, re.I):
            b["withdrawn"] = True
            return
        b["interested"] = True
        if b.get("qualified") and b.get("anti_circumvention_confirmed") and deal.get("stage") in STAGES[:4]:
            deal["stage"] = "BUYER_MATCHED"
        if re.search(r"\bsigned (?:deals|contracts) only\b", text, re.I):
            b["signed_deals_only"] = True
        b["box"] = {"zips": re.findall(r"\b\d{5}\b", text), "text": text[:500]} if re.search(r"\b(?:buy box|rehab|up to|max|ZIP)\b", text, re.I) else b.get("box", {})
        if (b.get("terms_sent_id") and thread and b["terms_sent_id"] in [thread.get("in_reply_to"), *thread.get("references", [])]
                and PROTECT.search(text.strip()) and not DECLINE.search(text) and "?" not in text.splitlines()[0]):
            b.update(anti_circumvention_confirmed=True, confirmation_message_id=message_id)
            if b.get("qualified") and deal.get("stage") in STAGES[:4]:
                deal["stage"]="BUYER_MATCHED"
        if b.get("anti_circumvention_confirmed"):
            for action in deal.get("actions",{}).values():
                if action["to"]==who and action["kind"] in ("terms","pitch") and action["status"]=="pending":
                    action["status"]="superseded"
        if not b.get("anti_circumvention_confirmed"):
            enqueue(deal, "terms", who, TERMS, message_id, thread=b["thread"])
        else:
            proposed = slot(text, now, zone_for(deal))
            timely = proposed and proposed >= now + timedelta(hours=float(deal.get("notice_hours", 0)))
            if timely and deal.get("seller_thread") and deal.get("agent_email"):
                if b.get("confirmation_message_id") == message_id:
                    release = buyer_release(deal, booking=True)
                    anti_circumvention_guard(release,deal,b)
                    enqueue(deal,"address_and_window",who,release,message_id,thread=b["thread"])
                b["pending_slot"] = proposed.isoformat()
                a = enqueue(deal, "request_booking", deal["agent_email"], "Could you confirm a local partner walkthrough on " + proposed.strftime("%A %B %d at %I:%M %p %Z") + "?", message_id, thread=deal["seller_thread"])
                a["buyer"] = who
            else:
                body = buyer_release(deal, booking=False)
                anti_circumvention_guard(body, deal, b)
                enqueue(deal, "address_and_window", who, body, message_id, thread=b["thread"])
        if authorized_funding:
            b["funding_evidence_id"] = message_id
    deal["ev"] = score(deal, now)


def fits_buyer(deal, buyer):
    if buyer.get("signed_deals_only") and (deal.get("stage") != "UNDER_CONTRACT" or not deal.get("signed_assignable_agreement_id")):
        return False
    zip_code = str(deal.get("zip") or "")
    if zip_code in buyer.get("excluded_zips", ()) or buyer.get("allowed_zips") and zip_code not in buyer["allowed_zips"]:
        return False
    description = " ".join(str(deal.get(k) or "") for k in ("neighborhood","property_type","teaser","description")).casefold()
    if any(str(n).casefold() in description for n in buyer.get("excluded_neighborhoods", ())):
        return False
    units = deal.get("unit_beds") or []
    if buyer.get("multifamily_only") and len(units) < 2 and not re.search(r"duplex|triplex|fourplex|multi[- ]?family", description):
        return False
    if buyer.get("min_unit_beds") and (not units or any(not str(n).isdigit() or int(n)<buyer["min_unit_beds"] for n in units)):
        return False
    ceiling = buyer.get("max_price")
    return not ceiling or float(deal.get("facts", {}).get("price_floor") or 0) <= float(ceiling)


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
        d["ev"] = score(d, now)
    return key
