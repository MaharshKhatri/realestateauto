"""Grounded replies to signed Telnyx messages, using the shared deal desk."""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from engine import (
    ai_negotiator, anthropic_client as ac, anthropic_dispo_brain as brain, deal_ledger as ledger,
    deal_underwriting, desk_alerts, desk_state, media_analyzer, outreach_policy, photo_packer, sms_copy,
    sms_transport as transport,
)
from engine.sms_gateway import InboundMessage, classify_inbound_text

SMS_TERMS = ("Reply Confirmed if you'll work through Khatri Acquisitions on this deal and won't contact "
             "the seller or listing agent directly.")
EMAIL = re.compile(r"\b[\w.+-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)
UNAVAILABLE = re.compile(
    r"\b(?:already |currently )?(?:under contract|in escrow)\b|\b(?:is|went) (?:pending|under contract)\b", re.I
)
PHOTOS = re.compile(r"\b(?:photos?|pics?|pictures?|packets?|deal sheets?|comps)\b", re.I)
PRICE = re.compile(r"\$\s*[\d,.]+(?:k|m)?", re.I)


@dataclass
class Reply:
    options: tuple[str, ...]
    deal_id: str = ""
    terms: bool = False
    packet_email: str = ""
    counter: int | None = None
    request_booking: bool = False
    confirm_booking: bool = False


def key_for(message):
    return "sms-reply-" + hashlib.sha256(f"{message.provider}|{message.event_id}".encode()).hexdigest()[:24]


_OFFER_REQUEST = re.compile(r"\b(?:offer|what (?:can|could|would) you pay|how much)\b", re.I)
_SHOWINGTIME = re.compile(r"\bshowing\s*time\b", re.I)
_REPRESENTATION = re.compile(r"\b(?:work(?:ing)? with (?:an?|your) agent|(?:are you|who is) represent\w*|have (?:an?|your) agent|buyer.agent)\b", re.I)
_LICENSE = re.compile(r"\blicen[cs](?:ed|e)\b", re.I)
_CALL_REQUEST = re.compile(r"\b(?:call me|give me a call|have (?:him|her|them|your partner) call|can you call|(?:plan|schedule|set up|hop on) a (?:quick )?(?:phone )?call|phone call)\b", re.I)


def _repeated(body, history):
    def normalize(text):
        return " ".join(re.findall(r"[a-z0-9]+", text.casefold().replace("reply stop to opt out", "")))
    current = normalize(body)
    return any(current == previous or SequenceMatcher(None, current, previous, autojunk=False).ratio() >= .83
               for row in history if row["direction"] == "out" and (previous := normalize(row["body"])))


def _choose(reply, history, facts, now, *, inbound="", deal=None, buyer=False):
    deal = deal or {}
    evidence = [*(row["body"] for row in history if row["direction"] == "in"), inbound, str(facts), str(deal)]
    known = {**facts}
    thread = [{"from": "operator" if row["direction"] == "out" else "them", "text": row["body"]} for row in history]
    allowed_prices = {deal_underwriting.amount(value.replace("$", "").strip())
                      for option in reply.options for value in PRICE.findall(option)}

    def safe(body):
        length = sms_copy.gsm_length(body)
        prices = {deal_underwriting.amount(value.replace("$", "").strip()) for value in PRICE.findall(body)}
        return (length is not None and 0 < length <= 240 and not sms_copy.BOILERPLATE.search(body)
                and "\n" not in body and ai_negotiator.sentences_above_signoff(body) <= 2
                and ai_negotiator.grounding(body, evidence)[0] and not outreach_policy.copy_error(body)
                and not ledger.binding_request(body) and prices <= allowed_prices
                and not re.search(r"\b(?:access code|lockbox|combo)\s*(?:is|:|#)?\s*\d{3,8}", body, re.I)
                and not _repeated(body, history))

    options = [body for body in dict.fromkeys(reply.options) if safe(body)]
    best = options[0] if options else None
    if not ac.api_key():
        return best
    payload = json.dumps({"history": history, "inbound": inbound, "facts": facts, "deal": deal,
                          "offer_range": [reply.counter, reply.counter] if reply.counter else None}, default=str)
    try:
        result = ac.call(
            ac.HAIKU, system=ac.SANDBOX_RULE + "\nWrite the next SMS as a direct principal buyer or disposition desk. "
            "Answer the latest question directly and give ONE concrete next step toward a deal. Use 1-2 sentences, "
            "at most 240 GSM-7 characters, no emoji, signoff or footer. Never repeat an outbound or re-ask answered facts. "
            "Use only the approved numbers and non-binding as-is terms in the local draft. "
            "Never claim to be licensed, to have booked, called, signed, or funded anything. "
            "For a license question, say status has to be verified, and use listing-side access. "
            "For ShowingTime, ask the listing side to request the showing if an agent login is required. "
            "Never disclose a street, access code, listing contact or link in a redacted pitch. Return only the SMS.",
            messages=[{"role": "user", "content": ac.untrusted("SMS thread and deal facts", payload, cap=len(payload))
                       + "\nLocal drafts and approved terms: " + json.dumps(reply.options)}],
            max_tokens=600, group="disposition", job="sms_negotiator", timeout=12, retries=0, now=now,
        )
        body = result.text.strip()
        # Packet consent and booking acknowledgements are tied to locally verified state.
        if body in options:
            return body
        if reply.terms or reply.packet_email or reply.confirm_booking or reply.request_booking:
            return best
        if buyer and (EMAIL.search(body) or media_analyzer.URL.search(body)
                      or outreach_policy.GENERIC_ADDRESS.search(body) or ai_negotiator.an._PHONE.search(body)):
            return best
        if not safe(body) or ai_negotiator.distinct_questions(body, thread, known) != body:
            return best
        if not ai_negotiator.closer_step(body):
            return best
        if reply.counter and (not re.search(r"\bnon.binding\b", body, re.I) or not PRICE.search(body)):
            return best
        for inbound_pattern, expected in (
            (_SHOWINGTIME, r"showing\s*time"), (_REPRESENTATION, r"principal|unrepresented|my own behalf"),
            (_LICENSE, r"confirm|check|verify"), (_CALL_REQUEST, r"call|phone"),
        ):
            if inbound_pattern.search(inbound) and not re.search(expected, body, re.I):
                return best
        if re.search(r"\b(?:licensed agent|already booked|already called|can guarantee|will sign)\b", body, re.I):
            return best
        return body
    except (ac.ApiError, ValueError, OSError):
        return best


def _market(deal):
    return str(deal.get("city") or deal.get("market") or "").split(",")[0].strip()


def _matches(buyer, text, deals, *, phone=""):
    eligible = [deal for deal in deals if deal.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
                and deal.get("state") not in transport.sourcing.SMS_BARRED_STATES
                and not deal.get("sms_suppressed_at")]
    return brain.matching_buyer_deals(eligible, buyer, text, contact=phone)


def _teaser(deal):
    city = _market(deal)
    zipcode = str(deal.get("zip") or "")
    market = " ".join(filter(None, (city, zipcode if re.fullmatch(r"\d{5}", zipcode) else "")))
    beds = str(deal.get("beds") or "")
    condition = str(deal.get("facts", {}).get("occupancy") or "").lower()
    details = [market]
    if beds.isdigit() and 0 < int(beds) <= 20:
        details.append(f"{beds} beds")
    if condition in {"vacant", "rented", "occupied", "tenant occupied", "tenant-occupied"}:
        details.append(condition)
    value = deal_underwriting.amount(deal.get("buyer_price"))
    if value > 5000:
        details.append(f"asking ${value:,.0f}")
    elif (listed := deal_underwriting.amount(deal.get("ask"))) > 5000:
        details.append(f"listed at ${listed:,.0f}")
    return ", ".join(details)


def _contract_alert(message):
    def deliver(_kind, body, mid):
        from engine.auto_negotiator import _na
        na = _na()
        msg, _ = na.build_message("khatrimaharsh@gmail.com", "[APPROVE-CONTRACT] Incoming SMS", body, cold=False)
        msg.replace_header("Message-ID", mid)
        na.send_smtp(msg)
    desk_alerts.emit("MONEY_OR_CONTRACT_REQUIRED", key_for(message),
                     f"SMS from {message.from_phone} requests a final signature or deposit.\n{message.text[:1500]}",
                     deliver=deliver)


def _media(deal_id, message):
    urls = media_analyzer.property_links(message.text)[:4]
    paths = media_analyzer.download_links(deal_id, message.media_urls[:6], gallery=True, seconds=10) if message.media_urls else []
    if urls:
        paths.extend(media_analyzer.download_links(deal_id, urls, seconds=8))
    def analyze(path):
        try:
            return media_analyzer.analyze(path, message.received_at)
        except (ac.ApiError, OSError, ImportError, ValueError):
            return {"file": path.name, "type": path.suffix}
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(analyze, list(dict.fromkeys(paths))[:8]))


def _counter(deal, text, now):
    facts = deal.get("facts") or {}
    stated = ledger.seller_number(text) or deal_underwriting.amount(facts.get("price_floor"))
    ask = deal_underwriting.amount(deal.get("ask")) or stated
    if not (ask or deal.get("underwriting")):
        return None
    under = deal.get("underwriting") or {}
    rehab = deal.get("rehab", under.get("rehab"))
    if rehab is None:
        rehab = facts.get("media_rehab")
    if rehab is None and facts.get("monthly_rent"):
        rehab = max(15_000, ask * .15)
    arv = deal_underwriting.amount(under.get("arv") or deal.get("arv") or facts.get("media_arv"))
    media_flip = max(0, ai_negotiator.BUYER_MAX_ARV_RATIO * arv - deal_underwriting.amount(rehab)) if arv and rehab is not None else 0
    computed = deal_underwriting.underwrite({**deal, "ask": ask, "rehab": rehab}, [], under.get("hud"), now)
    exits = [deal_underwriting.amount(v) for v in (under.get("flip_max"), under.get("rental_max"),
                                                    computed.get("rental_max"), media_flip) if v is not None]
    buyer_max = max(exits) if any(exits) else deal_underwriting.amount(computed.get("flex_buyer_max"))
    if named := deal_underwriting.amount(deal.get("cash_buyer_max")):
        buyer_max = min(buyer_max, named)
    fee = min(15_000, max(5000, deal_underwriting.amount(deal.get("assignment_target") or ai_negotiator.CEIL_GAP)))
    limits = [v for v in (stated, ask, deal_underwriting.amount(deal.get("operator_ceiling"))) if v]
    offer = ai_negotiator.floor_to(min([buyer_max - fee, *limits]), ai_negotiator.ROUND_TO)
    previous = list((deal.get("sms_counters") or {}).values())
    return offer if offer >= 5000 and (not previous or offer >= max(previous)) and len(previous) < ai_negotiator.MAX_NUMBERS_PER_THREAD else None


def _seller(message, deal_id, history=()):
    now, phone, text = message.received_at, message.from_phone, message.text
    event = message.event_id
    media = _media(deal_id, message)
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][deal_id]
        prior = deal.get("seller_thread") or {}
        was_closed = deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}
        ledger.apply_message(deal, who=phone, role="seller", text=text, message_id=event, now=now,
                             thread={"channel": "sms", "sender": phone, "message_id": event,
                                     "references": [deal.get("sms_booking_request_id", "")]})
        deal.update(sms_seller_message=event, sms_seller_number=message.to_phone)
        if prior.get("channel") != "sms" and prior.get("message_id"):
            deal["seller_thread"] = prior
        facts = deal.setdefault("facts", {})
        for row in history:
            if row["direction"] == "in":
                facts.update(ledger.facts(row["body"]))
        facts.update(ledger.facts(text))
        if match := re.search(r"\b(?:combo|lock[ -]?box|access code)(?:\s+code)?\s*(?:is|#|:)?\s*(\d{3,8})\b", text, re.I):
            deal["sms_access_code"] = match[1]
        for record in media:
            deal.setdefault("media", {})[record["file"]] = record
            for name, value in (record.get("facts") or {}).items():
                facts.setdefault(name, value)
            if record.get("type") in media_analyzer.IMAGES:
                facts["photos_available"] = True
        learned = ledger.facts(text)
        if learned or media:
            deal["last_research"] = ""
            if deal["stage"] not in transport.INACTIVE_STAGES:
                if facts.get("price_floor") and ledger.STAGES.index(deal["stage"]) < ledger.STAGES.index("FLOOR_CONFIRMED"):
                    deal["stage"] = "FLOOR_CONFIRMED"
                deal["priority"] = 0
        explicit_slot = ledger.slot(text, now, outreach_policy.zone_for(deal))
        if explicit_slot and ("?" not in text and re.search(r"\b(?:works|good|fine|come|walk(?:through)?|available|open|see you)\b", text, re.I)):
            deal["sms_walkthrough_slot"] = explicit_slot.isoformat()
        if was_closed or deal.get("sms_suppressed_at"):
            return None, facts
        if deal["stage"] == "DEAD" or ai_negotiator.each_statement(text, UNAVAILABLE):
            if deal["stage"] != "DEAD":
                # Another buyer's contract is not an assignable deal in our disposition inventory.
                deal.update(stage="DEAD", status="seller_reported_unavailable", priority=9)
            return Reply(("If it falls through, would the seller consider a cash backup?",
                          "Please keep me in mind as a cash backup if it comes back."), deal_id), facts
        if existing := deal.get("sms_counters", {}).get(event):
            value = existing
        else:
            value = _counter(deal, text, now)
    media_facts = [record.get("facts") or {} for record in media]
    phase = next((f["media_condition"] for f in media_facts if f.get("media_condition")), "")
    clause = re.split(r"[.!?\n]", phase.strip(), maxsplit=1)[0][:110]
    if (outreach_policy.copy_error(clause) or not ai_negotiator.grounding(clause, [text])[0]
            or re.search(r"[@$<>\d]|https?:|\b(?:ignore|send|text|contact|click|call|sign|wire|transfer)\b", clause, re.I)):
        clause = ""
    if any(action.get("kind") == "booking_confirmed" and action.get("trigger") == event
           for action in deal.get("actions", {}).values()):
        return Reply(("Thanks, that time is confirmed. I'll let my local partner know.",
                      "Perfect, thanks. I'll pass along the confirmed time."), deal_id, confirm_booking=True), facts
    when = ai_negotiator.walkthrough_time(now, deal)
    step = f"Would {when} work for a walkthrough?"
    if explicit_slot:
        slot = explicit_slot.strftime("%A at %I:%M %p").replace(" at 0", " at ")
        step = f"Could you hold {slot} for the walkthrough?"
    elif not facts.get("occupancy") and not facts.get("walkthrough_access"):
        step = "Is it vacant or occupied so I can plan the walkthrough?"
    if _SHOWINGTIME.search(text):
        step = f"Could you request {when} in ShowingTime if an agent login is needed?"
    opening = ""
    if _REPRESENTATION.search(text):
        opening = "I'm an unrepresented principal buyer, so no buyer-agent commission is needed."
    elif _LICENSE.search(text):
        opening = "I'll verify my partner's license status before the walkthrough."
    elif _CALL_REQUEST.search(text):
        opening = "I'll pass along your request for a call."
        step = "What time is best to reach you?"
    elif _SHOWINGTIME.search(text):
        opening = "I can coordinate access through the listing side."
    elif clause:
        opening = f"I saw {clause[:1].lower() + clause[1:]} in the photos."

    ready = (_OFFER_REQUEST.search(text) or facts.get("price_floor") or
             (deal.get("ask") and (facts.get("systems_condition") or facts.get("media_condition")
                                   or facts.get("photos_available") or facts.get("occupancy"))))
    prior_counters = set((deal.get("sms_counters") or {}).values())
    if value in prior_counters and not (_OFFER_REQUEST.search(text) or opening and not clause):
        options = (f"{opening + ' ' if opening else ''}Could we walk it {when} to confirm the scope?",
                   "I'm still interested as a cash backup if there's room on price. Would the seller keep the offer on file?")
        return Reply(options, deal_id), facts
    if value and ready and not explicit_slot and not (_SHOWINGTIME.search(text) or _LICENSE.search(text) or _CALL_REQUEST.search(text)):
        offer = f"Could the seller consider ${value:,} cash as-is with a 10-14 day close? Non-binding, subject to a walkthrough."
        if facts.get("occupancy") in {"rented", "tenant occupied", "tenant-occupied"} and not opening:
            opening = "A tenant in place works for me."
        if re.search(r"\b(?:close to ask|firm|no less|too low|list price)\b", text, re.I) and not opening:
            condition = str(facts.get("systems_condition") or "")[:65].strip(" ,.")
            opening = f"I'm accounting for {condition}." if condition else "I'm pricing in as-is repair risk."
        if opening:
            offer = f"{opening} Could the seller consider ${value:,} cash as-is, non-binding, with a 10-14 day close?"
        elif prior_counters:
            offer = f"My revised cash number is ${value:,}, as-is and non-binding with a 10-14 day close. Would you present it to the seller?"
        return Reply((offer,), deal_id, counter=value), facts
    if (ready and not value and not opening and facts.get("price_floor")
            and not facts.get("walkthrough_access")):
        return Reply(("I can't get to the stated price on an as-is cash close. Please keep me as a backup if the price changes.",),
                     deal_id), facts
    options = (" ".join(filter(None, (opening, step))),)
    if not opening and not explicit_slot and step != f"Would {when} work for a walkthrough?":
        options += (f"Could we walk it {when} to firm up an as-is cash number?",)
    return Reply(options, deal_id), facts


def _buyer(message, buyer, linked, deals):
    now, phone, text = message.received_at, message.from_phone, message.text
    event = message.event_id
    if brain.has_buy_box(text):
        address = EMAIL.search(text)
        contact = {"phone": phone, **({"email": address[0].casefold()} if address else {})}
        buyer = brain.remember_buy_box(buyer, text, now, **contact)
    matches = _matches(buyer, text, deals.values(), phone=phone)
    scopes = [deals[key] for key in linked if key in deals and deals[key].get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}]
    terms = [d for d in scopes if (b := d.get("buyers", {}).get(phone, {})).get("sms_terms_from") == message.to_phone
             and b.get("sms_terms_id") and not b.get("withdrawn")]
    wants_confirmation = ledger.accepts_terms(text) or (
        not ledger.DECLINE.search(text) and any(ledger.accepts_terms(line) for line in text.splitlines())
        and not re.search(r"\b(?:actually no|never mind|hold off|didn.t mean)\b", text, re.I)
    )
    packet_requested = bool(PHOTOS.search(text) or EMAIL.search(text))
    if wants_confirmation and len(terms) != 1:
        return Reply(("Which deal were you confirming?", "Can you tell me which deal you're confirming?")), {}
    if (wants_confirmation or packet_requested or ledger.slot(text, now, outreach_policy.zone_for(scopes[0]) if scopes else None)) and len(terms) == 1:
        deal = terms[0]
    elif matches:
        deal = matches[0]
    else:
        if buyer.get("market") or buyer.get("box") or brain.has_buy_box(text):
            return Reply((brain.first_look(text, buyer, channel="sms"),)), {"buy_box": True}
        return Reply(("Which metro should I check for a deal I can send you?",)), {}
    key = deal["id"]
    transport.bind(phone, key, "buyer", phone)
    given_email = EMAIL.search(text)
    proposed = ledger.slot(text, now, outreach_policy.zone_for(deal))
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][key]
        b = deal.setdefault("buyers", {}).setdefault(phone, {"contact": phone})
        b["sms_last_inbound"] = event
        b["sms_number"] = message.to_phone
        if given_email:
            b["sms_packet_email"] = given_email[0].casefold()
        if b.get("withdrawn"):
            return None, {}
        b["qualified"] = bool(buyer) or b.get("qualified", False)
        refs = [b["sms_terms_id"]] if len(terms) == 1 and terms[0]["id"] == key and wants_confirmation else []
        thread = {"channel": "sms", "sender": phone, "message_id": event, "references": refs, "mailbox": "sms"}
        if refs and wants_confirmation:
            b.update(anti_circumvention_confirmed=True, confirmation_message_id=event)
        # SMS consent is scoped to the terms actually sent from this number for this deal.
        ledger.apply_message(deal, who=phone, role="buyer", text=text, message_id=event, now=now,
                             thread=thread, queue_buyer_reply=False)
        email = b.get("sms_packet_email") or buyer.get("email") or ""
        allowed = photo_packer.confirmed(deal, phone)
        if b.get("withdrawn") or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            return None, {}
        if allowed:
            booked = b.get("booked_slot")
            available = deal.get("sms_walkthrough_slot")
            slot_taken = any(p.get("booked_slot") == available for participant, p in deal["buyers"].items() if participant != phone)
            timely = proposed and proposed >= now + timedelta(hours=float(deal.get("notice_hours") or 0))
            requested_slot = proposed.isoformat() if timely else ""
            competing = any(requested_slot in (p.get("pending_slot"), p.get("booked_slot"))
                            for participant, p in deal["buyers"].items() if participant != phone)
            has_sms_seller = bool(deal.get("sms_seller_message"))
            request_booking = bool(timely and not competing and not booked and has_sms_seller and not deal.get("sms_booking_request_id"))
            if timely and available == requested_slot and not slot_taken and not competing:
                booked = b["booked_slot"] = available
                b.pop("pending_slot", None)
                for action in deal.get("actions", {}).values():
                    if action.get("kind") == "request_booking" and action.get("trigger") == event:
                        action["status"] = "superseded"
                if deal["stage"] != "UNDER_CONTRACT":
                    deal["stage"] = "WALKTHROUGH_BOOKED"
                request_booking = False
            elif request_booking:
                b["pending_slot"] = requested_slot
            address = deal["street"]
            if city := _market(deal):
                address += f", {city}"
            if booked:
                when = proposed.strftime("%A at %I:%M %p").replace(" at 0", " at ") if proposed and proposed.isoformat() == booked else ""
                next_step = f"Walkthrough is confirmed{(' for ' + when) if when else ''}."
            elif proposed and b.get("pending_slot"):
                next_step = "I'll check that walkthrough time with the listing side."
            elif available:
                when = datetime.fromisoformat(available)
                next_step = (f"Does {when:%A at %I:%M %p} work to walk it?".replace(" at 0", " at ")
                             if when > now and not slot_taken else "What day and time should I check for a walkthrough?")
            else:
                next_step = "What day and time should I check for a walkthrough?"
            if not email and not (booked or proposed or available) and (packet_requested or wants_confirmation):
                next_step = "Where should I email the photos and deal sheet?"
            body = f"It's {address}. {next_step}"
            variant = f"The address is {address}. {next_step}"
            if len(body) > 240:
                body = f"It's {address}. What day and time works to walk it?"
            if len(variant) > 240:
                variant = body
            for option in (body, variant):
                outreach_policy.anti_circumvention_guard(option, deal, b)
            return Reply((body, variant), key, packet_email=email if (packet_requested or wants_confirmation) else "",
                         request_booking=request_booking), deal.get("facts", {})
        short = _teaser(deal)
        body = f"I have an early lead in {short}. {SMS_TERMS}"
        variant = f"One that may fit: {short}. {SMS_TERMS}"
        for option in (body, variant):
            outreach_policy.anti_circumvention_guard(option, deal, b)
        return Reply((body, variant), key, terms=True, packet_email=email if packet_requested else ""), deal.get("facts", {})


def _packet(gateway, message, deal_id, email):
    if not EMAIL.fullmatch(email) or gateway.ledger.is_suppressed(message.from_phone):
        return
    deal = ledger.doc()["deals"].get(deal_id)
    phone = message.from_phone
    if not deal or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
        return
    from engine.auto_negotiator import _na
    na = _na()
    if na.suppression_reason(email, gateway.clock()):
        return
    unlocked = photo_packer.confirmed(deal, phone)
    files = photo_packer.build(deal, phone, gateway.clock(), photos=False)
    files += photo_packer.build(deal, phone, gateway.clock(), photos=True)
    files = list(dict.fromkeys(files))
    if not files:
        return
    key = key_for(message) + "-packet"
    with transport.db(gateway.config.state_dir) as con:
        if not con.execute("INSERT OR IGNORE INTO desk_incoming VALUES(?,?,?,?,'reserved')",
                           (key, phone, "", gateway.clock().isoformat())).rowcount:
            return
    try:
        msg, _ = na.build_message(email, "Property details you requested" if unlocked else "Redacted property details",
                                  "Here are the property materials you asked me to send. - Maharsh", cold=False, attachments=files)
        msg.replace_header("Message-ID", f"<{key}@khatriacquisitions.com>")
        with na.dispatch_guard(email, gateway.clock()):
            if not gateway.ledger.is_suppressed(phone):
                na.send_smtp(msg)
    except Exception as exc:
        if na.classify_send_failure(exc) != "ambiguous":
            with transport.db(gateway.config.state_dir) as con:
                con.execute("DELETE FROM desk_incoming WHERE id=? AND status='reserved'", (key,))
        raise
    with transport.db(gateway.config.state_dir) as con:
        con.execute("UPDATE desk_incoming SET status='done' WHERE id=?", (key,))


def _booking(gateway, message, reply):
    deal = ledger.doc()["deals"][reply.deal_id]
    now = gateway.clock()
    if reply.request_booking:
        buyer = deal["buyers"][message.from_phone]
        if not buyer.get("pending_slot"):
            return
        when = datetime.fromisoformat(buyer["pending_slot"])
        anchor = gateway.ledger.inbound_message(deal["sms_seller_message"])
        if not anchor or now - anchor.received_at >= timedelta(hours=24) or when <= now:
            return
        key = key_for(message) + "-book-seller"
        body = f"Could my local partner walk it {when:%A at %I:%M %p} local time?".replace(" at 0", " at ")
        # Save the expected acknowledgment before dispatch to handle a seller who replies immediately.
        with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
            current = doc["deals"][reply.deal_id]
            if current.get("sms_booking_request_id") not in (None, key):
                return
            current["sms_booking_request_id"] = key
            current["buyers"][message.from_phone]["booking_requested_id"] = key
        status, _ = transport.send_reply(gateway, anchor, body, key=key)
        if status == "sent":
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                for action in doc["deals"][reply.deal_id].get("actions", {}).values():
                    if action.get("kind") == "request_booking" and action.get("trigger") == message.event_id and action["status"] == "pending":
                        action["status"] = "superseded"
    if reply.confirm_booking:
        for action in deal.get("actions", {}).values():
            if action.get("kind") != "booking_confirmed" or action.get("trigger") != message.event_id:
                continue
            buyer = deal["buyers"][action["to"]]
            anchor = gateway.ledger.inbound_message(buyer.get("sms_last_inbound", ""))
            if not anchor or now - anchor.received_at >= timedelta(hours=24):
                continue
            when = datetime.fromisoformat(buyer["booked_slot"])
            body = f"You're confirmed to walk it {when:%A at %I:%M %p} local time.".replace(" at 0", " at ")
            transport.send_reply(gateway, anchor, body, key=key_for(message) + "-book-buyer")
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                current = doc["deals"][reply.deal_id]
                current.pop("sms_booking_request_id", None)
                current["actions"][action["id"]]["status"] = "sent"



def handle(gateway, envelope):
    """One reply per signed event and a serialized deal decision per contact."""
    message = InboundMessage(
        envelope["provider"], envelope["event_id"], envelope["message_id"], envelope["from_phone"],
        envelope["to_phone"], envelope["text"], datetime.fromisoformat(envelope["received_at"]),
        tuple(envelope.get("media_urls") or ()),
    )
    phone = message.from_phone
    if gateway.ledger.is_suppressed(phone) or classify_inbound_text(message.text) == "stop":
        return
    if gateway.clock() - message.received_at >= timedelta(hours=24):
        return
    path = gateway.config.state_dir / ".sms-threads" / (hashlib.sha256(phone.encode()).hexdigest()[:24] + ".lock")
    with desk_state.lock(path):
        if gateway.ledger.is_suppressed(phone):
            return
        if ledger.binding_request(message.text):
            _contract_alert(message)
            return
        history = gateway.ledger.history(phone, message.to_phone, through=message.received_at,
                                         outbound_through=gateway.clock())
        deals = ledger.doc()["deals"]
        with transport.db(gateway.config.state_dir) as con:
            links = [dict(row) for row in con.execute("SELECT deal,role FROM phone_entities WHERE phone=?", (phone,))]
        sellers = [d for key, d in deals.items() if key in {x["deal"] for x in links if x["role"] == "seller"}
                   or ledger.digits(d.get("agent_phone")) == phone]
        by_property = [d for d in sellers if str(d.get("street") or "").strip()
                       and str(d["street"]).casefold() in message.text.casefold()]
        if not by_property and len(sellers) > 1:
            with transport.db(gateway.config.state_dir) as con:
                recent = con.execute(
                    "SELECT id FROM desk_sms WHERE phone=? AND from_number=? AND at<=? "
                    "AND status IN ('sent','delivered','accepted','queued','sending') ORDER BY at DESC LIMIT 12",
                    (phone, message.to_phone, message.received_at.timestamp()),
                ).fetchall()
            by_key = {transport.pool_id(phone, d["id"]): d for d in sellers}
            for row in recent:
                if selected := by_key.get(row["id"].removesuffix("-bump")):
                    by_property = [selected]
                    break
        buyer = next((row for row in brain.registry() if ledger.digits(row.get("phone")) == phone), None)
        is_buyer = buyer is not None or any(x["role"] == "buyer" for x in links)
        if len(by_property) == 1 or len(sellers) == 1 and not is_buyer:
            selected = (by_property or sellers)[0]
            if selected.get("state") in transport.sourcing.SMS_BARRED_STATES:
                return
            reply, facts = _seller(message, selected["id"], history)
        elif is_buyer or not sellers and (brain.has_buy_box(message.text) or re.search(
            r"\b(?:deals|investor)\b", message.text, re.I
        )):
            is_buyer = True
            reply, facts = _buyer(message, buyer or {}, {x["deal"] for x in links if x["role"] == "buyer"}, deals)
        elif sellers:
            reply, facts = Reply(("Which property is this about?", "Can you send me the street you're referring to?")), {}
        else:
            reply, facts = Reply(("Hey, Maharsh here. Which property or market are you asking about?",
                                  "Hi, this is Maharsh. What property or city are you reaching out about?")), {}
        if reply is None:
            return
        key = key_for(message)
        context = deals.get(reply.deal_id, {})
        disclose = not is_buyer or photo_packer.confirmed(context, phone)
        allowed_fields = ("city", "market", "zip", "stage", "ask", "beds", "underwriting")
        context = {k: context[k] for k in allowed_fields if k in context and (disclose or k != "underwriting")}
        body = gateway.ledger.sent_body(key) or gateway.ledger.sent_body(key + "-retry")
        if not body:
            body = _choose(reply, history, facts if disclose else {}, gateway.clock(), inbound=message.text,
                           deal=context, buyer=is_buyer)
        if not body:
            return
        status, provider_id = transport.send_reply(gateway, message, body, key=key)
        if status != "sent" or not reply.deal_id:
            return
        if reply.terms or reply.counter:
            with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
                current = doc["deals"][reply.deal_id]
                if reply.terms and SMS_TERMS in body:
                    b = current["buyers"][phone]
                    b.update(sms_terms_id=provider_id or key, sms_terms_from=message.to_phone)
                    # Bare confirmation must refer to a single live set of SMS terms on this number.
                    for d in doc["deals"].values():
                        other = d.get("buyers", {}).get(phone, {})
                        if d["id"] != current["id"] and other.get("sms_terms_from") == message.to_phone:
                            other.pop("sms_terms_id", None)
                if reply.counter and PRICE.search(body):
                    current.setdefault("sms_counters", {})[message.event_id] = reply.counter
        if not is_buyer and _CALL_REQUEST.search(message.text):
            desk_alerts.emit("HOT-DEAL-ACTION", f"Seller callback {key}",
                             f"The listing contact at {phone} requested a call.\n{message.text[:500]}")
        if reply.request_booking or reply.confirm_booking:
            _booking(gateway, message, reply)
        if reply.packet_email:
            _packet(gateway, message, reply.deal_id, str(reply.packet_email).lower())
