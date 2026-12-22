"""Run one bounded EV/disposition pass, an emergency refill, or a listing freshness pass."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine import anthropic_client as ac, bandit_optimizer as bandit, closing_packet, deal_ledger as ledger
from engine import deal_underwriting, desk_alerts, desk_dispatch, desk_state, dispo_research, outreach_policy, priority_directives as pd
from engine.auto_negotiator import _na
from scripts import import_research_pack as packs

LOGGER = logging.getLogger(__name__)
TIER1_AUTO_CONFIDENCE = 0.85
ACCEPTED_BLAST_GAP = timedelta(hours=23, minutes=50)  # v5.8: the second blast for an accepted deal comes at 24 h
METRO_BLAST_GAP = timedelta(hours=72)          # v5.6: one metro buyer blast per deal per 72 hours

_TIER1_DISCOVERY_RE = re.compile(
    r"(?i)\b(?:vacant|occupied|occupancy|rent(?:al|ed|s)?|tenant|lease|roof|hvac|furnace|ac\b|a/c|plumbing|electrical|"
    r"water heater|foundation|seller(?:'s)?\s+(?:net|floor|lowest|bottom|price|asking|number|timeline)|"
    r"cash\s+offer|counter[- ]?offer|workable\s+cash|lowest\s+cash|non-?binding|buy[- ]?box|cash[- ]?buyer|criteria|"
    r"proof\s+of\s+funds|\bpof\b|14[- ]?21\s+day|close\s+through\s+title|short\s+sale|specs?|sqft|beds?|arv|"
    r"interior\s+photos?|photos?|pictures?|walkthrough|walk-?through|video|lockbox|lock\s*box|access|combo|"
    r"principal|double[- ]?clos\w*|direct\s+(?:purchase|buyer)|assign|comp\s+summary|probate|court\s+approval)\b"
)
_TIER1_BINDING_DRAFT_RE = re.compile(
    r"(?i)(?:\b(?:i\s+accept|we\s+accept|sign(?:ed|ing)?\s+(?:the\s+)?(?:psa|contract|agreement)|"
    r"wir(?:e|ing)\s+(?:the\s+)?(?:emd|earnest|deposit)|non-?refundable\s+(?:emd|deposit)|"
    r"attach(?:ed|ing)\s+(?:the\s+)?(?:psa|contract|offer))\b)"
)
_TIER1_ESCALATE_INBOUND_RE = re.compile(
    r"(?i)\b(?:lien|title\s+(?:issue|defect|problem|cloud)|quiet\s+title|probate|foreclos\w*|"
    r"bankruptcy|judgment|lawsuit|litigation|attorney\s+general|cease\s+and\s+desist|sue\s+you|"
    r"wire\s+(?:instructions?|emd)|sign(?:ed)?\s+(?:psa|contract|agreement)|"
    r"stop\b|unsubscribe|remove\s+me|do\s+not\s+contact|take\s+me\s+off|leave\s+me\s+alone)\b"
)
_TIER1_ESCALATE_DRAFT_RE = re.compile(
    r"(?i)\b(?:wire\s+(?:instructions?|emd)|sign(?:ed|ing)?\s+(?:the\s+)?(?:psa|contract|agreement)|"
    r"cease\s+and\s+desist|lawsuit|litigation|attorney\s+general|"
    r"stop\b|unsubscribe|remove\s+me|do\s+not\s+contact|take\s+me\s+off|leave\s+me\s+alone)\b"
)


def is_tier1_autonomous_reply(
    their_text: str,
    draft_body: str,
    *,
    confidence: float | None = None,
    state: str = "",
    track: str = "deal",
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return (True, 'tier1_ok') if a reply may auto-send without human approval.

    Requires confidence >= 0.85 and strictly non-binding discovery, lockbox/walkthrough
    acknowledgment, or direct-principal / double-close reframing of 'no wholesalers / no assignments'.
    Never allows binding offer prices, PSA signing, EMD wiring, legal/title defects, or STOP/hostile threads.
    """
    if confidence is None or float(confidence) < TIER1_AUTO_CONFIDENCE:
        return False, "confidence_below_0.85"
    body = (draft_body or "").strip()
    if not body:
        return False, "empty_draft"
    from engine.ai_negotiator import grounding
    if not grounding(body, [their_text])[0]:
        return False, "ungrounded_draft"
    theirs = (their_text or "").strip()
    if _TIER1_ESCALATE_INBOUND_RE.search(theirs) or ledger.HOSTILE.search(theirs) or ledger.DEAD.search(theirs):
        return False, "inbound_requires_escalation_or_stop"
    if _na().is_opt_out(theirs):
        return False, "inbound_opt_out"
    if _TIER1_BINDING_DRAFT_RE.search(body):
        return False, "draft_contains_binding_price_psa_or_emd"
    if _TIER1_ESCALATE_DRAFT_RE.search(body):
        return False, "draft_touches_legal_or_stop"
    if not _TIER1_DISCOVERY_RE.search(body):
        return False, "draft_not_tier1_discovery_or_reframe"
    st = (state or "").strip().upper()
    if track != "partner" and st and not outreach_policy.seller_allowed(st, now or datetime.now(timezone.utc)):
        return False, "state_blocked"
    return True, "tier1_ok"


def tier1_reframe_draft(first: str, street: str, *, their_text: str = "") -> str:
    """Concise non-binding Tier-1 draft for discovery, lockbox access, or 'no wholesalers/assignments' reframing."""
    who = (first or "there").strip()
    where = f" on {street}" if street else ""
    if re.search(r"(?i)\bno\s+(?:assign\w*|wholesal\w*)\b|\bnot\s+assignable\b", their_text or ""):
        return (
            f"Hi {who},\n\n"
            f"Understood, thank you for being direct. I'm buying directly as a principal via a standard closing or double close, "
            f"not asking to assign or market your contract{where}. Is the property vacant or tenant-occupied, and what is the seller's bottom-line net?"
        )
    if re.search(r"(?i)\b(?:lockbox|combo|walk[- ]?through|access|showing)\b", their_text or ""):
        from engine import listing_media                           # v6.7: the listing already shows photos: no photo / video ask
        if listing_media.for_street(street, "") if street else False:
            return (
                f"Hi {who},\n\n"
                f"Thank you for the access details{where}. I've gone through the listing photos; what they don't show: the ages of the roof, "
                "HVAC and water heater, any foundation, plumbing or electrical issues, and whether it is vacant or occupied?"
            )
        return (
            f"Hi {who},\n\n"
            f"Thank you for the access details{where}. Before I coordinate an inspector walkthrough, could you share interior photos or a short video, "
            "the ages of the roof and HVAC, and whether it is vacant or occupied?"
        )
    return (
        f"Hi {who},\n\n"
        f"Thanks for getting back to me{where}. To review it carefully, is it vacant or tenant-occupied (and what is the rent if leased), "
        "what condition are the roof, HVAC, plumbing and electrical in, and what does the seller need to net as-is?"
    )


def triage_and_release_tier1_approvals(
    now: datetime,
    *,
    io: Any = None,
    st_main: dict[str, Any] | None = None,
    idx: Any = None,
    dry: bool = False,
) -> dict[str, int]:
    """Auto-send qualifying Tier-1 pending drafts (confidence >= 0.85, non-binding discovery/access/reframe)."""
    from engine import auto_negotiator as an
    na = _na()
    ctl = an.control()
    if not ctl.get("enabled") or ctl.get("mode") not in ("live", "full_autonomous"):
        return {"checked": 0, "sent": 0}
    if not na.reply_window_open(now):
        return {"checked": 0, "sent": 0}
    st_main = st_main if st_main is not None else na.load_state()
    if io is None:
        io = an.GmailIO()
    if idx is None:
        idx = an.build_index(st_main, na.load_queue(), [])
    out = {"checked": 0, "sent": 0, "superseded": 0}
    own = set(io.own_addresses())
    sent_cache: dict[str, list[tuple]] = {}
    inbox_cache: dict[str, list[Any]] = {}
    ceo_path = Path(__file__).resolve().parent.parent / "state" / "ceo_conversations.json"
    ceo_conv: dict[str, Any] = {}
    if ceo_path.exists():
        try:
            ceo_conv = json.loads(ceo_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ceo_conv = {}
    for item in an.load_approvals().get("items") or []:
        if item.get("status") != "pending" or item.get("kind") == "escalation":
            continue
        reasons_txt = " ".join(str(r) for r in (item.get("reasons") or []))
        if re.search(r"\b(V\d+|validator|fallback|error|manual|legal|stop)\b", reasons_txt, re.I):
            continue
        out["checked"] += 1
        inb = an.inbound_from_approval(item)
        mb = inb.mailbox
        if mb not in sent_cache:
            try:
                sent_cache[mb] = [m for m in io.sent_messages(mb) if (set(m[1]) - own)]
            except Exception:  # noqa: BLE001
                sent_cache[mb] = []
        if mb not in inbox_cache and hasattr(io, "fetch"):
            try:
                inbox_cache[mb] = list(io.fetch(mb, "inbox", 3))
            except Exception:  # noqa: BLE001
                inbox_cache[mb] = []
        why_sup = an.recent_manual_or_outbound_guard(
            inb, external=sent_cache[mb], inbox_msgs=inbox_cache.get(mb), now=now,
        )
        if not why_sup and item.get("conv") and item["conv"] in ceo_conv:
            c_last = na.parse_iso(ceo_conv[item["conv"]].get("last_date"))
            if c_last is not None and getattr(inb, "date", None) and c_last > inb.date:
                why_sup = "superseded: conversation moved forward after this draft"
        if why_sup:
            if not dry:
                an.update_approval(item["id"], status="superseded", note=why_sup)
            out["superseded"] += 1
            continue
        llm = item.get("llm") if isinstance(item.get("llm"), dict) else {}
        conf = None
        dec_str = str(llm.get("decision") or "")
        if m := re.search(r"confidence\s+([0-9]+(?:\.[0-9]+)?)", dec_str):
            conf = float(m.group(1))
        elif isinstance(llm.get("confidence"), (int, float)):
            conf = float(llm["confidence"])
        elif str(item.get("scenario") or "").startswith(
            ("AUTO_QUAL", "NO_ASSIGNMENTS", "CEO_ASK_MEDIA", "CEO_ASK_FACTS", "PRICE_FLOOR", "PRICE_REQUEST", "POF_REQUEST", "BUYER_REPLY", "SEND_OPENING", "SEND_BEST_AND_FINAL", "RESTATE_LAST_NUMBER", "REVIEW")
        ):
            conf = 0.85
        ok, _why = is_tier1_autonomous_reply(
            str(item.get("their") or ""),
            str(item.get("body") or ""),
            confidence=conf,
            state=str(item.get("state") or ""),
            track=str(item.get("track") or "deal"),
            now=now,
        )
        if not ok:
            continue
        if dry:
            out["sent"] += 1
            continue
        body_txt = str(item.get("body") or "")
        priced_reply = bool(re.search(r"\$\s?\d|\b\d{1,3},\d{3}\b|\b\d{2,3}\s?[kK]\b", body_txt))
        op_phone_digits = re.sub(r"\D", "", str((na.hc.operator() or {}).get("phone") or ""))[-10:]
        found_phones = [re.sub(r"\D", "", m)[-10:] for m in an._PHONE.findall(body_txt)]
        phone_ok = bool(found_phones) and bool(op_phone_digits) and all(p == op_phone_digits for p in found_phones)
        res = an.send_reply(
            inb,
            body_txt,
            io=io,
            st=st_main,
            idx=idx,
            now=now,
            auto=True,
            scenario=f"TIER1_{item.get('scenario') or 'DISCOVERY'}",
            state=str(item.get("state") or ""),
            price_ok=priced_reply,
            phone_ok=phone_ok,
        )
        if res.ok:
            an.update_approval(item["id"], status="sent", note="auto-sent by Tier-1 discovery triage")
            out["sent"] += 1
        elif any(p.startswith(("already answered", "superseded", "recent outbound")) for p in res.problems):
            an.update_approval(item["id"], status="superseded", note="; ".join(res.problems)[:160])
            out["superseded"] += 1
    return out


SHOW_DEALS = re.compile(r"\b(?:too many questions|just (?:show|send)(?: me| us)?|(?:show|send) (?:me|us) (?:any|some|the|your) deals|what (?:deals|properties) (?:do you|you) have|what you have)\b", re.I)
ASK_PHOTOS = re.compile(r"\b(?:photos?|pictures?|pics|photo pack|video(?: tour)?|media|address|location|where is it|"
                        r"(?:more )?(?:info|information|details)|send (?:it|me|over|the)|interested|numbers|deal sheet)\b", re.I)


NOT_INTERESTED = re.compile(r"\b(?:not|no longer|isn'?t|aren'?t|wasn'?t|never)\s+(?:\w+\s+){0,2}interested\b|\bpass\b|\bno thanks\b", re.I)


def confirm_packet_terms(inb, text, history=()):
    """Bind assent to a named live deal and actual terms sent to this buyer."""
    if not ledger.accepts_terms(text) or not ledger.path().exists():
        return []
    from engine.auto_negotiator import _na, core_text, same_thread
    refs = {inb.in_reply_to, *inb.references} - {"", None}
    terms = [m for m in history if (m.own or m.folder == "sent") and m.date < inb.date
             and inb.sender in m.recipients and same_thread(inb, m)
             and re.search(r"\b(?:non[- ]?circumvention|(?:won.t|will not|do not|don.t) (?:go around|contact) "
                           r"(?:me|us|(?:the )?(?:seller|agent|listing agent))|work (?:with|through) (?:me|us))\b",
                           core_text(m.text), re.I)]
    na = _na()
    confirmed = []
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        candidates = []
        for deal in doc["deals"].values():
            if deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
                continue
            buyer = deal.get("buyers", {}).get(inb.sender, {})
            if buyer.get("withdrawn"):
                continue
            if buyer.get("terms_sent_id") in refs and buyer.get("terms_mailbox") in (None, "", inb.mailbox):
                candidates.append((deal, None))
                continue
            street = na.normalize_street(deal.get("street"))
            if not street:
                continue
            # A manual pitch with an exact property and written NC language is sufficient.
            hit = next((m for m in reversed(terms) if na.street_in(m.subject + "\n" + core_text(m.text), street)), None)
            if hit:
                candidates.append((deal, hit))
        if (registered := [row for row in candidates if row[1] is None]):
            candidates = registered
        elif len(candidates) > 1:
            return []
        for deal, message in candidates:
            buyer = deal.setdefault("buyers", {}).setdefault(inb.sender, {"contact": inb.sender})
            if message:
                buyer.update(terms_sent_id=message.message_id, terms_mailbox=inb.mailbox)
            buyer.update(anti_circumvention_confirmed=True, confirmation_message_id=inb.message_id)
            if deal.get("stage") in ledger.STAGES[:4]:
                deal["stage"] = "BUYER_MATCHED"
            for action in deal.get("actions", {}).values():
                if action["to"] == inb.sender and action["kind"] in ("terms", "pitch", "metro_pitch") and action["status"] == "pending":
                    action["status"] = "superseded"
            confirmed.append(deal["id"])
    return confirmed


def remember_packet_terms(deals, recipient, mid, mailbox):
    if not deals:
        return
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        for deal_id in deals:
            deal = doc["deals"].get(deal_id)
            if deal:
                buyer = deal.setdefault("buyers", {}).setdefault(recipient, {"contact": recipient})
                if not buyer.get("withdrawn") and not buyer.get("anti_circumvention_confirmed"):
                    buyer.update(terms_sent_id=mid, terms_mailbox=mailbox)


_BUDGET = re.compile(r"\b(?P<allin>all[- ]in\s+)?(?:under|up to|max(?:imum)?(?: of)?|below|budget(?: is| of)?)\s*\$?\s*([\d,.]+)\s*(k|m)?", re.I)
_ARV_MIN = re.compile(r"\bARV\s*(?:of|at least|above|over|:)?\s*\$?\s*([\d,.]+)\s*(k|m)?|\$\s*([\d,.]+)\s*(k|m)?\s*\+?\s*(?:ARV|after[- ]repair value)\b", re.I)


def _number(value, suffix):
    return deal_underwriting.amount(value) * {"k": 1000, "m": 1_000_000}.get((suffix or "").lower(), 1)


def _markets(deal):
    vals = (deal.get(k) for k in ("city", "market", "metro", "county", "county_name"))
    return {re.sub(r"\b(?:county|metro)\b", "", str(value).split(",")[0], flags=re.I).strip().casefold()
            for value in vals if value} - {""}


def matching_buyer_deals(deals, profile, clues, *, contact="", state="", refs=()):
    """Match exact ZIPs and their metros, then rank by verified fit and deal readiness."""
    deals = list(deals)
    text = " ".join((clues, str(profile.get("market") or ""), str(profile.get("metro") or ""),
                     str(profile.get("county") or ""), str(profile.get("box") or "")))
    from engine import buy_box as _bb                                  # v7.3: "No Cleveland" never matches Cleveland
    parsed_clues = _bb.parse(clues)
    excluded_zips = {str(z) for z in (profile.get("excluded_zips") or ())} | set(parsed_clues.get("excluded_zips") or ())
    zips = ({z for z in re.findall(r"\b\d{5}\b", text) if z not in excluded_zips}
            | {str(z) for z in (profile.get("allowed_zips") or profile.get("zips") or ()) if re.fullmatch(r"\d{5}", str(z)) and str(z) not in excluded_zips})
    if not zips:
        preferred = profile.get("allowed_zips") or profile.get("zips") or ()
        zips.update(z for z in re.findall(r"\b\d{5}\b", str(preferred)) if z not in excluded_zips)
    names = set().union(*(_markets(deal) for deal in deals))
    markets = {name for name in names if re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.I)}
    markets.update(name for deal in deals if str(deal.get("zip") or "") in zips for name in _markets(deal))
    excluded = {n.lower() for n in _bb.excluded_places(text, names)} | {str(n).lower() for n in profile.get("excluded_metros") or ()}
    markets = {name for name in markets if name.lower() not in excluded}
    cap = deal_underwriting.amount(profile.get("max_price"))
    all_in = bool(profile.get("all_in") or re.search(r"\ball[- ]in\b", text, re.I))
    arv_min = deal_underwriting.amount(profile.get("min_arv"))
    if match := _BUDGET.search(text):
        cap = _number(match[2], match[3])
    if match := _ARV_MIN.search(text):
        arv_min = _number(match[1] or match[3], match[2] if match[1] else match[4])

    ranked = []
    for deal in deals:
        zip_code = str(deal.get("zip") or "")
        exact = zip_code in zips
        referred = any(a.get("message_id") in refs and a.get("to") == contact
                       for a in deal.get("actions", {}).values())
        if excluded and {m.lower() for m in _markets(deal)} & excluded:
            continue
        if not referred and (state and deal.get("state") != state or not (exact or _markets(deal) & markets)):
            continue
        if zips and not exact and re.search(r"\b(?:only|exclusively)\b[^.!?]{0,30}\b(?:zip|\d{5})", text, re.I):
            continue
        b = {**profile, **deal.get("buyers", {}).get(contact, {})}
        b["signed_deals_only"] = bool(b.get("signed_deals_only") or b.get("signed_assignable_only"))
        b["excluded_zips"] = sorted({str(z) for z in (b.get("excluded_zips") or ())} | excluded_zips)
        if parsed_clues.get("min_year_built"):
            b["min_year_built"] = max(int(b.get("min_year_built") or 0), int(parsed_clues["min_year_built"]))
        b.pop("allowed_zips", None)
        if b.get("withdrawn") or not ledger.fits_buyer(deal, b):
            continue
        facts = deal.get("facts") or {}
        under = deal.get("underwriting") or {}
        price = deal_underwriting.amount(deal.get("buyer_price") or facts.get("price_floor") or deal.get("ask"))
        rehab = deal_underwriting.amount(deal.get("rehab") or under.get("rehab") or facts.get("media_rehab"))
        arv = deal_underwriting.amount(under.get("arv") or deal.get("arv") or facts.get("media_arv"))
        if (cap and price and price + (rehab if all_in else 0) > cap) or (arv_min and arv and arv < arv_min):
            continue
        completeness = int(bool(price)) + int(not arv_min or bool(arv)) + int(not all_in or bool(rehab))
        ranked.append((not referred, -completeness, not exact, deal.get("priority", 9),
                       -float(deal.get("ev") or 0), deal["id"], deal))
    ordered = [row[-1] for row in sorted(ranked)]
    return sorted(ordered, key=lambda d: not ledger.is_warm(d))          # v5.6: warm deals (the seller is talking) first; stable otherwise


def has_buy_box(text):
    return bool(_BUDGET.search(text) or _ARV_MIN.search(text) or re.search(
        r"\b(?:buy[- ]?box|buy(?:ing)? in|cash buyer|looking for|built\s+(?:after|since)|newer\s+than|nothing\s+before)\b|\b\d{5}\b",
        text, re.I,
    ))


# v6.0 item 12: a first-person buyer statement (Dec 8, Clifton: a buy box sat a day unanswered because it came in on a seller thread). A listing
# agent saying "I have buyers" or "the seller is looking for" is not one: the statement must be about what the WRITER buys.
BUYER_SIGNAL = re.compile(
    r"\b(?:my|our) (?:buy[- ]?box|criteria)\b|\b(?:i|we)(?:'m|’m| am|'re|’re| are) (?:an? )?(?:active )?(?:cash )?(?:buyer|investor)s?\b"
    r"|\b(?:i|we) (?:buy|purchase|am buying|are buying)\b(?! (?:it|this|that) )|\b(?:i'?m|we'?re|i am|we are) (?:looking|searching) (?:for|to buy) "
    r"(?:more )?(?:properties|deals|houses|homes|flips|rentals|duplexes|multi|sfh|single)|\b(?:send|e-?mail|text) (?:me|us) (?:any |your )?"
    r"(?:deals|properties|off[- ]market)|\badd (?:me|us) to your (?:buyers?'? )?list\b", re.I)


def buyer_box(text):
    """A buy box written by the person who buys (first person) -> True."""
    text = str(text or "")
    return bool(BUYER_SIGNAL.search(text)) and has_buy_box(text)


def remember_buy_box(profile, text, now, **contact):
    """Persist buyer-supplied criteria so subsequent messages and sourcing use them."""
    from engine import buy_box
    parsed = buy_box.parse(text)
    if not (has_buy_box(text) or parsed):
        return profile
    row = {**contact, "box": " ".join(text.split())[:700], "buy_box_received_at": now.isoformat()}
    if ex_z := parsed.get("excluded_zips"):
        prev_ex = [str(z) for z in (profile.get("excluded_zips") or ())]
        row["excluded_zips"] = sorted(set(prev_ex) | set(ex_z))
    if ex_m := parsed.get("excluded_metros"):
        prev_m = [str(m) for m in (profile.get("excluded_metros") or ())]
        row["excluded_metros"] = sorted(set(prev_m) | set(ex_m))
    if min_yr := parsed.get("min_year_built"):
        row["min_year_built"] = max(int(profile.get("min_year_built") or 0), int(min_yr))
    if match := _BUDGET.search(text):
        row["max_price"] = _number(match[2], match[3])
        row["all_in"] = bool(re.search(r"\ball[- ]in\b", text, re.I))
    if match := _ARV_MIN.search(text):
        row["min_arv"] = _number(match[1] or match[3], match[2] if match[1] else match[4])
    if re.search(r"\bsigned (?:deals|contracts) only\b", text, re.I):
        row["signed_deals_only"] = True
    merge_contacts([row])
    who = str(contact.get("email") or profile.get("email") or "").strip().lower()
    if "@" not in who:
        d = re.sub(r"\D", "", str(contact.get("phone") or profile.get("phone") or ""))
        if len(d) >= 10:
            who = d[-10:]
    if who:                                       # v7.1: the structured box (engine/buy_box, source "buyer") + the relationship clock
        try:
            from engine import buyer_relationships
            buy_box.record_reply(who, text, now, market=str(contact.get("market") or profile.get("market") or ""),
                                 state=str(contact.get("state") or profile.get("state") or ""))
            if "@" in who:
                buyer_relationships.record_reply(who, now)
        except Exception:                                # noqa: BLE001 - the registry row above is already saved
            LOGGER.warning("structured buy box not saved")
    return {**profile, **row}


def _lookup_registry_contact(profile: dict | None, text: str, email: str = "") -> dict:
    """Fill missing email/phone from the buyer registry so first_look never re-asks contact info already on file."""
    prof = dict(profile or {})
    if prof.get("email") and prof.get("phone"):
        return prof
    email_key = str(email or prof.get("email") or "").strip().casefold()
    if not email_key:
        m = re.search(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", str(text or ""))
        email_key = m.group(0).casefold() if m else ""
    phone_digits = re.sub(r"\D", "", str(prof.get("phone") or ""))
    if len(phone_digits) < 10:
        m_ph = re.search(r"\b(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b", str(text or ""))
        phone_digits = re.sub(r"\D", "", m_ph.group(0)) if m_ph else ""
    phone_key = phone_digits[-10:] if len(phone_digits) >= 10 else ""
    if not email_key and not phone_key:
        return prof
    try:
        rows = registry()
    except Exception:  # noqa: BLE001
        return prof
    for row in rows:
        r_email = str(row.get("email") or "").strip().casefold()
        r_digits = re.sub(r"\D", "", str(row.get("phone") or ""))
        r_phone = r_digits[-10:] if len(r_digits) >= 10 else ""
        if (email_key and r_email == email_key) or (phone_key and r_phone == phone_key):
            if not prof.get("email") and row.get("email"):
                prof["email"] = row["email"]
            if not prof.get("phone") and row.get("phone"):
                prof["phone"] = row["phone"]
            break
    return prof


def first_look(text, profile, *, channel, email=""):
    prof = _lookup_registry_contact(profile, text, email=email)
    known_email = prof.get("email") or re.search(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", text)
    known_cell = prof.get("phone") or "<phone>" in text or re.search(r"\b(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}\b", text)
    if channel == "email" and not known_cell:
        step = "What cell should I use for instant deal sheets?"
    elif channel == "sms" and not known_email:
        step = "What email should I use for instant deal sheets?"
    else:
        step = "Reply with your preferred channel for deal sheets."
    return f"I've saved your buy box and will give you first look at any match this week. {step}"


CONFIRMED_NO_GENERIC = True


def confirmed_on_live_deal(recipient):
    """True when this buyer confirmed non-circumvention on a deal that is still live."""
    from engine import photo_packer
    who = str(recipient or "").strip().lower()
    return any(photo_packer.confirmed(d, who) for d in ledger.doc()["deals"].values()
               if d.get("stage") not in ("DEAD", "ASSIGNED_CLOSED")
               and not d.get("buyers", {}).get(who, {}).get("withdrawn"))


def buyer_packet_reply(inb, rec, item, text, now, first, *, fallback=False, history=()):
    """Select local deals and produce the redacted or recipient-unlocked attachments."""
    from engine import ai_negotiator, photo_packer

    recipient = inb.sender
    deals = [d for d in ledger.doc()["deals"].values() if d.get("stage") not in ("DEAD", "ASSIGNED_CLOSED")
             and ai_negotiator.state_info(d.get("state") or "", d)["buyer_marketing"] == "allowed"
             and not d.get("buyers", {}).get(recipient, {}).get("withdrawn")]
    released = [d for d in deals if photo_packer.confirmed(d, recipient)
                and d["buyers"][recipient].get("confirmation_message_id") == inb.message_id]
    already = [d for d in deals if photo_packer.confirmed(d, recipient)]
    photos, show = ASK_PHOTOS.search(text) and not NOT_INTERESTED.search(text), SHOW_DEALS.search(text)
    past = " ".join(row["text"] for row in history if row["from"] == "them")
    clues = " ".join(str(x or "") for x in (text, past, inb.subject, rec.get("city"), rec.get("market"),
                                           item.get("city"), item.get("market")))
    profile = next((row for row in registry() if str(row.get("email") or "").casefold() == recipient), {})
    profile = {**profile, **{k: item[k] for k in ("market", "zip", "county", "phone", "allowed_zips", "box") if item.get(k)}}
    buy_box = has_buy_box(text)
    if not (released or photos or show or fallback or buy_box):
        return None
    if CONFIRMED_NO_GENERIC and already and not released:
        # v8.2.13: a buyer who already confirmed a live deal is talking about THAT deal. A generic "closest matches ...
        # Reply Confirmed" pitch is wrong (Dec 18: sent twice after the address went out); only an explicit ask for
        # other deals gets a pitch, and never for the deals they already hold.
        if not show:
            return None
        deals = [d for d in deals if d not in already]
    if buy_box:
        profile = remember_buy_box(profile, text, now, email=recipient, name=inb.sender_name)
    refs = {inb.in_reply_to, *inb.references} - {"", None}
    scope = str(rec.get("state") or item.get("state") or "").upper()
    chosen = (released or matching_buyer_deals(deals, profile, clues, contact=recipient, state=scope, refs=refs))[:2]
    if not chosen and not (photos or show or fallback):
        return None
    first = first if re.fullmatch(r"[A-Za-z][A-Za-z'-]{0,29}", first) else "there"
    attachments, terms, unlocked = [], [], []
    if chosen:
        lines = []
        for deal in chosen:
            allowed = photo_packer.confirmed(deal, recipient)
            if allowed:
                unlocked.append(deal["id"])
            else:
                terms.append(deal["id"])
            detail = (deal["street"] + (", " + deal["city"] if deal.get("city") else "")) if released and allowed else photo_packer.summary(deal)
            # v5.6: no ZIP (or street, agent or exact price) before "Confirmed": the city / state line and the public facts only
            try:
                outreach_policy.anti_circumvention_guard(detail, deal, deal["buyers"][recipient] if released and allowed else {})
            except ValueError:
                detail = str(deal.get("state") or "Local market")
            lines.append(detail)
            try:
                attachments.extend(photo_packer.build(deal, recipient, now, photos=False) if not allowed else [])
                if allowed or photos or show:
                    attachments.extend(photo_packer.build(deal, recipient, now, photos=True))
            except (ImportError, OSError, ValueError):
                pass
        opts = " | ".join(dict.fromkeys(lines))
        has_photos = any("photo-pack.pdf" in name for name in attachments)
        body = "Thanks for confirming. Here are the available details for " if released else "Here are the closest matches I have in "
        body += opts.rstrip(".") + "."
        if attachments:
            body += " I've attached the available " + ("deal sheets and photo packs." if has_photos else "deal sheets.")
        if released:
            slot = chosen[0].get("walkthrough_slot") or chosen[0].get("sms_walkthrough_slot")
            when = _na().parse_iso(slot)
            if when and when > now:
                when = when.astimezone(outreach_policy.zone_for(chosen[0]) or when.tzinfo)
                body += f" Would {when:%A at %I:%M %p %Z} work for your walkthrough?"
            else:
                body += " What day and time work for a walkthrough?"
        if terms:
            body += (' Reply "Confirmed" to work through me and avoid contacting the seller or listing agent directly. '
                     'That unlocks the available address and photos.')
    elif buy_box or profile.get("market") or profile.get("zip"):
        body = first_look(clues, profile, channel="email")
    else:
        body = "Which metro should I check for a deal I can send you?"
    return f"Hi {first},\n\n{body}", attachments, terms, unlocked


def registry():
    return packs.load_registry(pd.registry_path())["buyers"]


def merge_contacts(rows, *, operator_seed=False):
    with packs.registry_file_lock():
        data = packs.load_registry(pd.registry_path())
        existing = data["buyers"]
        for row in rows:
            email = str(row.get("email") or "").lower().strip()
            phone = ledger.digits(row.get("phone"))
            prior = next((b for b in existing if email and str(b.get("email") or "").lower()==email or
                          phone and ledger.digits(b.get("phone"))==phone), None)
            if prior is None:
                existing.append(row)
            else:
                if operator_seed:
                    for field in ("zips", "excluded_zips", "excluded_neighborhoods"):
                        if row.get(field):
                            prior[field] = list(dict.fromkeys([*(prior.get(field) or []), *row[field]]))
                    if row.get("box") and row["box"] not in str(prior.get("box") or ""):
                        prior["box"] = " ".join(filter(None, (str(prior.get("box") or ""), row["box"])))
                    for field in ("allowed_zips", "multifamily_only", "min_unit_beds"):
                        if field in row:
                            prior[field] = row[field]
                if row.get("buy_box_received_at") and row["buy_box_received_at"] >= str(prior.get("buy_box_received_at") or ""):
                    for field in ("box", "buy_box_received_at", "all_in", "max_price", "min_arv", "signed_deals_only"):
                        if field in row:
                            prior[field] = row[field]
                for k, v in row.items():
                    if v and (not prior.get(k) or k in ("email_verdict", "signed_assignable_only")
                              or k == "max_price" and float(v) < float(prior[k])):
                        prior[k] = v
        packs.write_private_json(pd.registry_path(),data)


def local(row,d):
    text = str(row.get("market") or "") + " " + str(row.get("box") or "")
    city = str(d.get("city") or d.get("market") or "").split(",")[0].strip()
    return bool(d.get("zip") and re.search(r"\b"+re.escape(str(d["zip"]))+r"\b",text) or city and re.search(r"\b"+re.escape(city)+r"\b",text,re.I))


def discover(deal,now):
    from engine.email_verifier import verify
    rows,cost,model = dispo_research.search("buyers",{k:deal.get(k) for k in ("city","state","market","zip")},now)
    contacts = []
    for row in rows:
        address = row["email"].lower().strip()
        phone = ledger.digits(row["phone"])
        if not local({"market":row["city"],"box":row["zip"]},deal) or row["state"].upper()!=deal["state"]:
            continue
        if address and _na().suppression_reason(address,now):
            continue
        verified = verify(address)["verdict"] if address else ""
        if verified=="SAFE_TO_EMAIL" or phone:
            contacts.append({"name":row["name"] or row["company"],"email":address,"phone":phone,
                             "market":f"{row['city']}, {row['state']}","box":row["zip"],"role":row["role"],
                             "channel":"email" if verified=="SAFE_TO_EMAIL" else "sms","outreach_class":"disposition",
                             "email_verdict":verified,"source":row["source_url"],"added_at":now.isoformat()})
    if contacts:
        merge_contacts(contacts)
    return {"verified":sum(c["email_verdict"]=="SAFE_TO_EMAIL" for c in contacts),"cost":cost,"model":model}


TARGET_FLOOR_GUARD = True


CANONICAL_BUYER_PRICE = True   # v8.1 (four different buyer prices on one contracted deal): the stored buyer_price is the only one


def canonical_locked(deal):
    """Once the seller signed / accepted (or the operator locked it), the deal's stored buyer_price is the one price every pitch, text,
    packet and teaser band uses; only engine.dispo_ladder steps it (down) as the inspection deadline nears."""
    if deal.get("buyer_price_locked"):
        return True
    try:
        from engine import buyer_targets
        if buyer_targets.signed(deal):
            return True
    except Exception:                                                  # noqa: BLE001 - fall back to the stage
        pass
    return str(deal.get("stage") or "").upper() in {"UNDER_CONTRACT", "ASSIGNED", "ACCEPTED"}


def _target_price(deal, now):
    deal = ledger.apply_canonical_deal_facts(dict(deal or {}))
    if pin := ledger.pinned_buyer_price(deal):
        return pin                                                     # v8.2: the operator's exact pin
    if spec := ledger.canonical_lock_spec(deal.get("street"), deal.get("state")):
        return int(spec["buyer_price"])
    if CANONICAL_BUYER_PRICE and canonical_locked(deal) and deal_underwriting.amount(deal.get("buyer_price")):
        return int(deal_underwriting.amount(deal["buyer_price"]))     # v8.1: one buyer price per contracted deal (the dispo ladder moves it)
    facts = deal.get("facts") or {}
    under = deal.get("underwriting") or {}
    fee = min(15_000, max(5000, deal_underwriting.amount(deal.get("assignment_target") or 8000)))
    floor = deal_underwriting.amount(facts.get("price_floor"))
    ceiling = max(deal_underwriting.amount(under.get(k)) for k in ("flip_max", "rental_max", "flex_buyer_max"))
    offers = [r["price"] for r in (deal.get("offer_letters_sent") or {}).values()]
    offers.extend((deal.get("sms_counters") or {}).values())
    if deal.get("last_cash_offer"):
        offers.append(deal["last_cash_offer"])
    if offers:
        return int(max(deal_underwriting.amount(v) for v in offers) + fee)
    if floor and ceiling >= floor + fee:
        return int(floor + fee)
    from engine.sms_negotiator import _counter
    offer = _counter(deal, "", now)
    if TARGET_FLOOR_GUARD and floor:                                       # v7.4: a buyer price under the seller's floor + fee can't close
        return int(max(offer or 0, floor) + fee)
    return int(offer + fee) if offer else None


def price_band(price, step=25_000):
    """An exact price never goes to a buyer before "Confirmed": $137,000 -> "$125K-$150K"."""
    price = int(deal_underwriting.amount(price))
    if price <= 0:
        return ""
    low = price // step * step
    return f"${low // 1000:,}K-${(low + step) // 1000:,}K"


def teaser_footer():
    """CAN-SPAM on a cold teaser: the sender's legal name + postal line and the one-sentence opt-out."""
    from engine import human_copy as hc
    op = hc.operator()
    return f"{op.get('name') or 'Maharsh Khatri'}, {op.get('postal') or ''}".rstrip(", ") + "\n" + hc.OPT_OUT_LINE


def without_own_footer(body):
    """The text the property guard should read: the body with OUR postal footer taken out. The guard reads any street address as the
    property, so the operator's own postal line (teaser_footer, or the "<name>, <postal>" line of a buy-box note's sign-off) must go first.
    Only lines that carry the operator's exact postal address are removed; everything else is guarded as written."""
    from engine import human_copy as hc
    text = str(body or "").replace(teaser_footer(), "")
    postal = str(hc.operator().get("postal") or "").strip().casefold()
    if not postal:
        return text
    return "\n".join(line for line in text.split("\n") if postal not in line.casefold())


def _metro_teaser(deal, price, now, *, footer=True):
    """A cold buyer teaser: market, size, occupancy, condition words and a rounded price band only. No street, ZIP, agent
    contact, exact price or walkthrough time before the buyer replies "Confirmed"."""
    return (f"Hi there,\n\nI'm looking for the right buyer for a potential as-is deal in {teaser_details(deal, price)}. "
            'Reply "Confirmed" if you will work through Khatri Acquisitions and will not contact the seller or listing agent directly. '
            "I can then share the address, photos and walkthrough details." + ("\n\n" + teaser_footer() if footer else ""))


def teaser_details(deal, price):
    """The address-free description a buyer teaser carries: market, size, occupancy, condition words and a rounded price band."""
    from engine import photo_packer
    deal = ledger.apply_canonical_deal_facts(dict(deal or {}))
    from engine import verified_copy
    if verified_copy.guarded(deal):                     # v8.2.14: a verified-facts-only deal states its verified lines and nothing else
        return " ".join([photo_packer.market_label(deal) + ":", *verified_copy.marketing_lines(deal)])
    facts = deal.get("facts") or {}
    is_uc = deal.get("stage") == "UNDER_CONTRACT" or bool(deal.get("contract_executed"))
    if photo_packer.HIDE_UNCONTRACTED_SPECS_V78 and not is_uc:
        details = [photo_packer.market_label(deal)]
        if occ := photo_packer.buyer_occupancy(deal):
            details.append(occ)
        arv = deal_underwriting.amount((deal.get("underwriting") or {}).get("arv") or deal.get("arv") or facts.get("media_arv"))
        rehab = deal_underwriting.amount(deal.get("rehab") or (deal.get("underwriting") or {}).get("rehab"))
        strategy = "rental / value-add" if facts.get("monthly_rent") else ("heavy value-add" if rehab >= 35_000 else "value-add flip")
        details.append(strategy)
        if arv and price and arv > price:
            details.append(f"spread around ${int((arv - price) // 5000 * 5000):,}")
        if band := price_band(price):
            details.append(f"target price in the {band} range")
        return ", ".join(details)
    details = [photo_packer.summary(deal).replace(" · ", ", ")]
    if re.fullmatch(r"\d(?:\.\d)?", str(deal.get("baths") or "")):
        details.append(f"{deal['baths']} baths")
    if rent := deal_underwriting.amount(facts.get("monthly_rent")):
        details.append(f"rent about ${int(rent) // 100 * 100:,}/mo")
    condition = str(facts.get("systems_condition") or "")
    for system in ("roof", "HVAC", "furnace", "plumbing", "electrical", "foundation"):
        if re.search(r"\b" + system + r"\b", condition, re.I):
            status = "updated" if re.search(r"\b(?:new|updated|replaced)\b", condition, re.I) else "details available"
            details.append(f"{system} {status}")
    if band := price_band(price):
        details.append(f"target price in the {band} range")
    return ", ".join(details)


def our_ceiling(deal):
    """The most an end buyer pays for the house on our own underwriting (flip, rental or flex exit); 0 when unknown."""
    return ledger.ceiling(deal)


def metro_blast_block(deal, now, *, accepted=False, ready=False):
    """Why a metro buyer blast may NOT fire for this deal right now ("" = it may).

    v5.6: only once the seller's floor is confirmed (stage FLOOR_CONFIRMED or later, never DEAD / closed), that floor is at or
    under our ceiling, and no blast went out for the deal in the last 72 hours. Nothing else (an offer letter, an SMS reply,
    a portal e-mail) can start one."""
    from engine import kill_switches
    if not kill_switches.enabled("METRO_BLAST_ENABLED"):
        return "METRO_BLAST_ENABLED is off"
    if not deal or not ledger.property_record(deal):
        return "no_property_record"
    stage = deal.get("stage")
    if stage in {"DEAD", "ASSIGNED_CLOSED"}:
        return "closed_or_dead"
    floor = deal_underwriting.amount((deal.get("facts") or {}).get("price_floor"))
    ceiling = our_ceiling(deal)
    hunting = deal.get("status") == "BUYER_HUNT"                    # v6.0 item 3: a counter within $10K of the ceiling hunts buyers too
    from engine.buyer_targets import HUNT_WITHIN
    if ready:                                                       # v6.8 buyer-first: buyer_first.ready_reason() already decided
        from engine.buyer_first import READY_WITHIN
        if floor and ceiling and floor > ceiling + READY_WITHIN:
            return "seller_floor_above_ceiling"
    else:
        if stage not in ledger.STAGES[ledger.STAGES.index("FLOOR_CONFIRMED"):ledger.STAGES.index("ASSIGNED_CLOSED")]:
            return "stage_before_floor_confirmed"
        if not floor:
            return "no_seller_floor"
        if not ceiling or floor > ceiling + (HUNT_WITHIN if hunting else 0):
            return "seller_floor_above_ceiling"
    last = _na().parse_iso(deal.get("metro_blast_last"))
    gap = ACCEPTED_BLAST_GAP if accepted and (deal.get("accepted_at") or hunting or ready) else METRO_BLAST_GAP     # v5.8: an accepted deal re-blasts at 24 h
    if last and now - last < gap:
        return "blast_within_72h" if gap == METRO_BLAST_GAP else "blast_within_24h"
    return ""


def dispatch_metro_buyer_blast(deal_id, now, *, accepted=False):
    """Stage every verified match for the paced shared dispatcher, behind metro_blast_block()."""
    from engine import ai_negotiator
    na = _na()
    deal = ledger.doc()["deals"].get(deal_id)
    if reason := metro_blast_block(deal, now, accepted=accepted):
        LOGGER.info("metro blast skipped for deal %s: %s", deal_id, reason)
        return 0
    if ai_negotiator.state_info(str(deal.get("state") or ""), deal)["buyer_marketing"] != "allowed":
        LOGGER.info("metro blast skipped for deal %s: buyer_marketing_not_allowed", deal_id)
        return 0
    price = _target_price(deal, now)
    found = _matched_buyers(deal, deal_id, price, now)
    body = _metro_teaser(deal, price, now)
    try:                                                    # the guard reads what we wrote, not our own postal footer
        outreach_policy.anti_circumvention_guard(_metro_teaser(deal, price, now, footer=False), deal)
    except ValueError:
        return 0
    return _stage_metro(deal_id, found, body, now, price=price, blast=True)


def _matched_buyers(deal, deal_id, price, now):
    """Every verified buyer whose buy box fits the deal (partner queue, buyers warm on other deals, the registry), in rank order: buyers
    already qualified on another deal first, then those with a stated buy box, then the rest. Never the listing agent of any live deal,
    never a stopped address, never an unverified one."""
    na = _na()
    registry_rows = registry()
    partners = [{**row, "email": row.get("email") or row.get("to")} for row in na.load_partner_queue()
                if not row.get("held") and not row.get("hand_only")]
    fleet_deals = ledger.doc()["deals"]
    warm = [{"email": who, "market": row.get("city") or row.get("market"), **buyer}
            for row in fleet_deals.values() if row.get("stage") not in {"DEAD", "ASSIGNED_CLOSED"}
            for who, buyer in row.get("buyers", {}).items()
            if "@" in who and buyer.get("qualified") and not buyer.get("withdrawn")]
    contacts = {}
    for buyer in [*partners, *warm, *registry_rows]:
        email = str(buyer.get("email") or "").strip().casefold()
        if email:
            contacts[email] = {**contacts.get(email, {}), **buyer,
                               "do_not_contact": bool(buyer.get("do_not_contact") or contacts.get(email, {}).get("do_not_contact"))}
    scored = {**deal, "buyer_price": price or deal.get("ask")}
    reference_deals = [scored if row["id"] == deal_id else row for row in fleet_deals.values()
                       if row.get("state") == deal.get("state")]
    found = []
    for email, buyer in contacts.items():
        from engine import listing_agents                  # v6.2 step 3e: no listing agent of any active deal gets a buyer blast
        if (buyer.get("do_not_contact") or email == str(deal.get("agent_email") or "").casefold()
                or listing_agents.is_listing_agent(email) or listing_agents.is_listing_agent(buyer.get("phone"))
                or na.suppression_reason(email, now)):
            continue
        if not any(row["id"] == deal_id for row in matching_buyer_deals(reference_deals, buyer, "", contact=email)):
            from engine.public_data_enricher import county_for
            county = str(deal.get("county_fips") or county_for(deal) or "")
            zips = re.findall(r"\b\d{5}\b", str(buyer.get("allowed_zips") or buyer.get("zips") or buyer.get("box") or ""))
            if not county or not any(county_for({"zip": zipcode, "state": deal.get("state")}) == county for zipcode in zips):
                continue
            if not matching_buyer_deals([scored], buyer, str(deal.get("city") or deal.get("market") or ""),
                                        contact=email):
                continue
        if price and buyer.get("max_price") and deal_underwriting.amount(buyer["max_price"]) < price:
            continue
        if STAGE_FIT_CHECK and not _dispatch_fits(deal, email, buyer):
            continue                                    # v7.0c: the dispatcher would skip it as buy_box_mismatch: never staged
        if buyer.get("email_verdict") != "SAFE_TO_EMAIL" and na.recipient_verdict({"to": email}) != na.VERDICT_SAFE:
            continue
        found.append((email, buyer))
    warm_set = {str(w["email"]).casefold() for w in warm}

    def rank(row):
        email, buyer = row
        box = bool(buyer.get("max_price") or buyer.get("allowed_zips") or buyer.get("zips") or buyer.get("box") or buyer.get("market"))
        return (email not in warm_set, not box)
    return sorted(found, key=rank)


# v7.0c (2026-12-11: the Dec 10 ready deal's 15 shortlisted buyers had 0 pitches; its staged teasers all sat pending as buy_box_mismatch):
# a teaser is staged only for a buyer the dispatcher's own check (deal_ledger.fits_buyer on the deal's record of that buyer, with the fields
# staging copies onto it) accepts, so nothing is staged that can never go. Off: v7.0b.
STAGE_FIT_CHECK = True
_STAGED_FIELDS = ("signed_deals_only", "signed_assignable_only", "max_price", "excluded_zips", "excluded_neighborhoods", "multifamily_only",
                  "min_unit_beds")


def _dispatch_fits(deal, email, buyer):
    rec = dict((deal.get("buyers") or {}).get(email) or {})
    for field in _STAGED_FIELDS:
        if field in buyer:
            rec[field] = buyer[field]
    try:
        return bool(ledger.fits_buyer(deal, rec))
    except Exception:                                   # noqa: BLE001 - an odd record: let the dispatcher decide
        return True


def _stage_metro(deal_id, found, body, now, *, price=None, blast=False, subject=None, mark=None):
    if not pitch_staging_on():          # v8.2.17: the staging hold covers teasers and metro blasts too
        return 0
    count = 0
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"][deal_id]
        if current.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            return 0
        deal = current
        if blast:
            current["priority"] = 0
        if price:
            current["buyer_price"] = price
        actions = current.setdefault("actions", {})
        if blast and "metro_blast_at" not in current:
            current["metro_blast_at"] = now.isoformat()
        if mark:
            current[mark] = now.isoformat()
        pitched = {a["to"] for a in actions.values()
                   if a.get("kind") == "metro_pitch" or a.get("kind") == "pitch" and a.get("status") != "pending"}
        for email, buyer in found:
            b = current.setdefault("buyers", {}).setdefault(email, {"contact": email})
            if email in pitched or b.get("withdrawn") or b.get("terms_sent_id") or b.get("anti_circumvention_confirmed"):
                continue
            if STAGE_FIT_CHECK and not _dispatch_fits(current, email, buyer):
                continue
            for a in actions.values():
                if a.get("kind") == "pitch" and a.get("to") == email and a.get("status") == "pending":
                    a["status"] = "superseded"
            b.update(qualified=True, name=buyer.get("name") or buyer.get("first_name"), email=email)
            if buyer.get("phone"):
                b["phone"] = buyer["phone"]
            for field in ("signed_deals_only", "signed_assignable_only", "max_price", "excluded_zips",
                          "excluded_neighborhoods", "multifamily_only", "min_unit_beds"):
                if field in buyer:
                    b[field] = buyer[field]
            from engine.photo_packer import market_label
            ledger.enqueue(current, "metro_pitch", email, body, "metro" if blast else "reply_teaser", lane=0,
                           subject=subject or f"Cash investor lead in {market_label(deal)}")
            count += 1
        if count and blast:
            current["metro_blast_last"] = now.isoformat()
        if len(found) < 5 and (deal.get("city") or deal.get("market")):
            current.setdefault("metro_discovery_due", now.isoformat())
    return count


REPLY_TEASER_TOP = 10


def _product(deal):
    units = deal_underwriting.amount(deal.get("units"))
    return "2-4 unit" if units and units >= 2 else "single-family"


FMR_IN_TEASER = True


def fmr_line(deal):
    """v7.4: one public rent fact for rental buyers: HUD's Fair Market Rent for the deal's ZIP and bedroom count (listing_intel stores it
    as deal["hud_fmr"]). Empty when unknown. Only on the full teaser: buy-box-only states never get a figure."""
    fmr = deal.get("hud_fmr") if FMR_IN_TEASER and isinstance(deal.get("hud_fmr"), dict) else None
    try:
        rent, beds = int(float(fmr["rent"])), int(fmr["beds"])
    except (TypeError, KeyError, ValueError):
        return ""
    if rent <= 0 or beds <= 0:
        return ""
    return f"HUD Fair Market Rent there is about ${rent:,} a month for a {beds}-bedroom. "


def reply_teaser_body(deal, price):
    """v6.2c-2 item 3: the no-address teaser that goes to the top matched buyers when a listing agent replies: city, beds / baths and a
    $25K band. A buy-box-only state (Michigan, Alabama: no street, price or photo in buyer marketing) gets the buy-box question instead."""
    from engine import free_lead_sourcing as fls
    from engine import photo_packer
    state = str(deal.get("state") or "").upper()
    from engine import ai_negotiator
    marketing = ai_negotiator.state_info(state, deal)["buyer_marketing"]
    if marketing == "none":
        return ""
    if marketing == "buy_box_only":
        product = ("2-4 unit houses that need work" if _product(deal) == "2-4 unit" else "single-family houses that need work")
        live = bool(deal.get("buyer_ready_at") or deal.get("stage") in ("UNDER_CONTRACT", "FLOOR_CONFIRMED", "WALKTHROUGH_BOOKED"))
        return fls.buy_box_teaser({"state": state, "market": photo_packer.market_label(deal), "product": product, "deal": live,
                                   "unit": "2-4 unit building" if _product(deal) == "2-4 unit" else "single-family house",
                                   "beds": deal.get("beds"), "baths": deal.get("baths"), "sqft": deal.get("sqft")})
    from engine import verified_copy
    if verified_copy.guarded(deal):                     # v8.2.14: verified lines only, no size, rent or HUD figure
        return (f"Hi there,\n\nI'm looking for the right buyer for an as-is deal in {photo_packer.market_label(deal)}. "
                + " ".join(verified_copy.marketing_lines(deal)) + " "
                'Reply "Confirmed" if you will work through Khatri Acquisitions and will not contact the seller or listing agent directly. '
                "I can then share the address and details.\n\n" + teaser_footer())
    size = []
    if re.fullmatch(r"\d(?:\.\d)?", str(deal.get("beds") or "")):
        size.append(f"{deal['beds']} beds")
    if re.fullmatch(r"\d(?:\.\d)?", str(deal.get("baths") or "")):
        size.append(f"{deal['baths']} baths")
    what = f"a {_product(deal)} as-is deal in {photo_packer.market_label(deal)}" + (f" ({', '.join(size)})" if size else "")
    band = price_band(price) if price else ""
    return (f"Hi there,\n\nI'm looking for the right buyer for {what}" + (f", target price in the {band} range" if band else "") + ". "
            + fmr_line(deal) +
            'Reply "Confirmed" if you will work through Khatri Acquisitions and will not contact the seller or listing agent directly. '
            "I can then share the address, photos and details.\n\n" + teaser_footer())


def reply_teaser(deal_id, now):
    """Stage the teaser to the top REPLY_TEASER_TOP matched buyers once per deal, the first time its listing agent writes back. Nothing is
    sent here: desk_dispatch sends the metro_pitch actions under every cold gate (verifier, stop list, caps, gaps, share)."""
    deal = ledger.doc()["deals"].get(deal_id)
    if (not deal or deal.get("reply_teaser_at") or not deal.get("last_seller_at") or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}
            or deal.get("no_wholesalers") or deal.get("no_assignment") or not ledger.property_record(deal)):
        return 0
    price = _target_price(deal, now)
    body = reply_teaser_body(deal, price)
    if not body:
        return 0
    try:
        outreach_policy.anti_circumvention_guard(without_own_footer(body), deal)
    except ValueError:
        return 0
    found = _matched_buyers(deal, deal_id, price, now)[:REPLY_TEASER_TOP]
    from engine.photo_packer import market_label
    return _stage_metro(deal_id, found, body, now, subject=f"Cash investor lead in {market_label(deal)}", mark="reply_teaser_at")


def tick_reply_teasers(now):
    """Runner hook: every deal whose listing agent has written back (deal_ledger records it as last_seller_at, e-mail or text) gets its
    buyer teaser once. Runs on every channel, AI or not."""
    staged = 0
    for key, deal in list(ledger.doc()["deals"].items()):
        if deal.get("last_seller_at") and not deal.get("reply_teaser_at"):
            try:
                staged += reply_teaser(key, now)
            except (ValueError, KeyError, OSError) as exc:
                LOGGER.warning("reply teaser for %s failed: %s", key, type(exc).__name__)
    return staged


def handoff_contract(deal_id, contact, now):
    deal = ledger.doc()["deals"].get(deal_id, {})
    buyer = deal.get("buyers", {}).get(contact, {})
    floor = deal_underwriting.amount(deal.get("facts", {}).get("price_floor"))
    bid = deal_underwriting.amount(buyer.get("committed_price"))
    spread = max(5000, min(15000, deal_underwriting.amount(deal.get("assignment_target") or 8000)))
    if (not floor or bid < floor + spread or buyer.get("withdrawn") or not buyer.get("confirmation_message_id")
            or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}):
        return False
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        row = doc["deals"][deal_id].setdefault("human_actions", {})
        row.setdefault("contract-approval", {"kind": "APPROVE-CONTRACT", "contact": contact,
                                              "at": now.isoformat(), "seller_price": floor, "buyer_price": bid})
    try:
        if closing_packet.generate(deal, buyer, now):
            return True
        return desk_alerts.emit("MONEY_OR_CONTRACT_REQUIRED", deal_id,
                                f"{deal['street']}: confirmed buyer at ${bid:,.0f}, seller floor ${floor:,.0f}. "
                                "Review the deal and verify outstanding signature or funding evidence before approving a PSA.")
    except (OSError, RuntimeError, ValueError):
        return False


def refill_metro_buyers(now, *, limit=2):
    """Run the deduped market search outside the inbound SMS transaction."""
    from engine import ceo_research_tools as tools
    from engine.email_verifier import verify
    from engine.offer_letter import EMAIL
    if not tools._key("firecrawl"):
        return 0
    seen = set()
    added = 0
    for deal in ledger.doc()["deals"].values():
        due = _na().parse_iso(deal.get("metro_discovery_due"))
        city = str(deal.get("city") or deal.get("market") or "").split(",")[0]
        market = (city, deal.get("state") or "")
        if not due or due > now or market in seen or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            continue
        seen.add(market)
        rows = tools.search_buyer_businesses(*market, now)
        verified = {}
        for row in rows or []:
            for address in EMAIL.findall(str(row.get("description") or "")):
                address = address.casefold()
                if address not in verified and verify(address)["verdict"] == "SAFE_TO_EMAIL":
                    verified[address] = {
                        "email": address, "name": str(row.get("title") or "")[:100],
                        "market": ", ".join(market), "email_verdict": "SAFE_TO_EMAIL", "source": row["url"],
                    }
        if verified:
            merge_contacts(verified.values())
            added += len(verified)
        with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
            current = doc["deals"][deal["id"]]
            current["metro_discovery_due"] = (now + timedelta(hours=24 if rows is not None else 2)).isoformat()
        if verified:
            dispatch_metro_buyer_blast(deal["id"], now)
        if len(seen) >= limit:
            break
    return added


# v8.2.17 (2026-12-19 8:41 AM: the disposition tick staged 6 new buyer pitches while every buyer action was on an operator hold): no switch
# stopped this path. BUYER_PITCH_STAGING=off (env) stages no buyer pitch, teaser or metro blast here; research, shortlists and replies are
# unchanged. DISPO_PITCH_ENABLED=0 (the name open PR #48 uses) means the same, so either switch holds it.
def pitch_staging_on() -> bool:
    return all(str(os.environ.get(k, "on")).strip().lower() not in ("0", "off", "false", "no")
               for k in ("BUYER_PITCH_STAGING", "DISPO_PITCH_ENABLED"))


def pitch(deal, contacts, now):
    if not pitch_staging_on():
        return 0
    if deal.get("priority") not in (0, 1) or desk_dispatch.engaged(deal) >= 3 or deal.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
        return 0
    offers = 0
    for c in contacts:
        if not local(c, deal) or dispo_research.FRANCHISE.search(str(c.get("name", ""))) or c.get("do_not_contact"):
            continue
        phone = ledger.digits(c.get("phone"))
        address = str(c.get("email") or "").strip().lower()
        safe = c.get("email_verdict") == "SAFE_TO_EMAIL"
        if address and _na().suppression_reason(address, now):
            continue
        dest = address if address and safe else phone
        if not dest or dest == deal.get("agent_email") or phone and phone == ledger.digits(deal.get("agent_phone")):
            continue
        if any(a.get("to") == dest and a.get("kind") == "metro_pitch" for a in deal.get("actions", {}).values()):
            continue
        b = deal.setdefault("buyers", {}).setdefault(dest, {"contact": dest, "qualified": bool(safe), "name": c.get("name")})
        if c.get("signed_assignable_only"):
            b["signed_deals_only"] = True
        for field in ("allowed_zips", "excluded_zips", "excluded_neighborhoods", "multifamily_only", "min_unit_beds"):
            if c.get(field):
                b[field] = c[field]
        if c.get("max_price"):
            b["max_price"] = c["max_price"]
        if b.get("withdrawn"):
            continue
        # Fee-first buyer matching: ignore only hard criteria (signed-only, geo, units), never suppress purely for tight max_price
        if not ledger.fits_buyer(deal, {k: v for k, v in b.items() if k != "max_price"}):
            continue
        role = str(c.get("role") or "").lower()
        request = ("Do you represent a rehab buyer looking here?" if "agent" in role else
                   "Would this fit a local borrower's project?" if "lend" in role or "hml" in role else
                   "Do you have a buyer for a potential 50/50 JV?" if "jv" in role else "Are you buying in this area?")
        market_label = str(deal.get("market") or deal.get("city") or "your market").strip()
        state_label = str(deal.get("state") or "").strip().upper()
        loc = f"{market_label}, {state_label}".strip(", ") if market_label else state_label
        custom = str(deal.get("teaser") or "").strip()
        if custom and not re.search(r"(?i)possible local investment opportunity", custom):
            body = f"Hi there,\n\n{custom} The market is {market_label}. {request} I can share a comp summary after we confirm terms."   # v6.2c-2: never the ZIP
        else:
            q_tail = request.rstrip("?")
            body = f"Hi there,\n\nQuick question on {loc or 'your market'}: {q_tail[0].lower() + q_tail[1:] if q_tail else 'are you buying there'}? I can share full comps and numbers once confirmed."
        outreach_policy.anti_circumvention_guard(body,deal,b)
        before = len(deal.get("actions",{}))
        a = ledger.enqueue(deal,"pitch",dest,body,"initial",lane=1, subject=f"Investor project in {deal.get('market') or deal.get('city') or deal.get('state')}")
        offers += len(deal["actions"]) - before
        if phone:
            from engine import sms_transport
            sms_transport.bind(phone,deal["id"],"buyer",dest)
            if dest == phone:
                sms_transport.enqueue_action(deal,a,now)
    return offers


def auto_enrich_and_pitch_on_seller_reply(inb: Any, rec: dict[str, Any] | None, core: str, now: datetime) -> dict[str, Any]:
    """Automatically enrich comps/rental math and pitch matching email buyers when a seller replies with availability, vacancy, or price floor."""
    r = rec or {}
    street = str(r.get("street") or "").strip()
    state = str(r.get("state") or "").strip().upper()
    if not street or not state or ledger.HOSTILE.search(core or "") or ledger.DEAD.search(core or ""):
        return {"skipped": "invalid_or_dead"}
    na = _na()
    key = ledger.identifier(street, state)
    deals = ledger.doc().get("deals") or {}
    if key not in deals:
        q_item = next((q for q in na.load_queue() if na.normalize_street(q.get("street")) == na.normalize_street(street)), {})
        merged = {**q_item, **r}
        fields = {k: merged[k] for k in ("city", "market", "zip", "county_fips", "ask", "dom", "sqft", "beds", "rehab", "agent_phone", "agent_name", "brokerage", "broker_name", "mls_id", "mls_number", "listing_id") if merged.get(k) is not None}
        ledger.upsert(street, state, now, **fields)
    d_cur = ledger.doc()["deals"].get(key)
    if not d_cur or d_cur.get("stage") in ("DEAD", "ASSIGNED_CLOSED"):
        return {"skipped": "closed_or_dead"}
    uw_value = None
    prev = na.parse_iso(d_cur.get("last_research"))
    if (not prev or now - prev >= timedelta(hours=6)) and ac.api_key():
        try:
            uw_value = deal_underwriting.refresh(d_cur, now)
        except Exception:  # noqa: BLE001
            uw_value = None
    contacts = registry()
    pitched = 0
    with desk_state.edit(ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"].get(key)
        if current:
            current.setdefault("agent_email", str(inb.sender or "").strip().lower())
            if uw_value:
                current["underwriting"] = uw_value
                current["last_research"] = now.isoformat()
            current["ev"] = ledger.score(current, now)
            pitched = pitch(current, contacts, now)
    # v6.2c item 10a: the pitches are staged here and SENT by the sender's tick (desk_dispatch.dispatch needs its mailboxes, caps and
    # state). The old call here (a limit keyword) matched no signature: its TypeError was swallowed and "dispatched" was always 0.
    return {"deal": key, "underwritten": bool(uw_value), "pitched": pitched, "dispatched": 0, "staged_for_sender": pitched}


def update_directives(deals):
    with pd._file_lock():
        rows = pd._load_strict()
        for d in deals:
            prior = next((r for r in rows if r.get("deal_id")==d["id"] and r.get("type")=="P0_DEAL_DISPO_BLITZ"),None)
            active = d.get("priority")==0 and d.get("stage") not in ("DEAD","ASSIGNED_CLOSED") and desk_dispatch.engaged(d)<3
            if prior is None and active:
                prior = {"type":"P0_DEAL_DISPO_BLITZ","deal_id":d["id"],"zip":d.get("zip"),"market":d.get("market")}
                rows.append(prior)
            if prior:
                prior.update(active=active,engaged=desk_dispatch.engaged(d),needed=3,ev=d.get("ev",0))
        pd._save(rows)


def refill_market(now):
    from engine import free_lead_sourcing as fls
    markets = [dict(m,key=k) for k,m in fls.policy()["markets"].items() if outreach_policy.seller_allowed(m.get("state"),now)]
    if not markets:
        return {"held":"no legal market"}
    selected = bandit.choose(markets,key=lambda m:str(m.get("city") or m["key"]).lower(),seed=now.isoformat()[:16])
    try:
        from engine import sourcing_waterfall
        context=sourcing_waterfall.evidence(selected,now)
        rows,cost,model = dispo_research.search("listings",context,now)
    except ac.ApiError as exc:
        return {"held":exc.kind}
    path = dispo_research.stage_listings(rows)
    return {"market":selected["key"],"staged":len(rows),"file":path.name if path else None,"cost":cost,"model":model}


# v7.0b: the freshness re-check never spends the listing provider's last PRUNE_PROVIDER_FLOOR calls of the rolling day: those are the
# refill's, which sources never-e-mailed leads (2026-12-10: the daily re-check of 1,360 queued items starved the refill: "no leads").
PRUNE_PROVIDER_FLOOR = int(os.getenv("PRUNE_PROVIDER_FLOOR", "100"))
# ... and re-checks only the next PRUNE_HORIZON_ITEMS queued items in send order (about one sending day), never the whole queue.
PRUNE_HORIZON_ITEMS = int(os.getenv("PRUNE_HORIZON_ITEMS", "300"))


def prune(now, limit=150):
    """Check the next batch. Hold unverified rows and checkpoint results during slow provider calls."""
    from engine import free_lead_sourcing as fls, sourcing_waterfall
    na = _na()
    today = now.astimezone(na.ET).date()
    queue = na.load_queue()
    if not queue:
        return {"checked": 0, "inactive": 0}
    keys = {ledger.identifier(r["street"], r.get("state") or "") for r in queue if r.get("street")}

    def save(results):
        with na.file_lock("queue"):
            data = desk_state.read(na.QUEUE_PATH, {})
            data["freshness_required_on"] = today.isoformat()
            supplemental = data.setdefault("document_freshness", {})
            for old in set(supplemental) - keys:
                del supplemental[old]
            remaining = dict(results)
            for row in data.get("items", []):
                key = ledger.identifier(row.get("street") or "", row.get("state") or "")
                if key in results:
                    row.update(results[key])
                    remaining.pop(key, None)
            supplemental.update(remaining)
            na.atomic_write_json(na.QUEUE_PATH, data)

    checked_count = inactive_count = 0
    results = {}
    if desk_state.read(na.QUEUE_PATH, {}).get("freshness_required_on") != today.isoformat():
        save({})
    recheck_after = timedelta(hours=max(0.0, float(getattr(na, "FRESHNESS_MAX_AGE_HOURS", 0)) - 24))
    ordered = na.rank_items(queue) if hasattr(na, "rank_items") else list(queue)   # v7.0b: the items that send next are checked first
    ordered = [r for r in ordered if not r.get("held") and r.get("street") and not r.get("listing_inactive")][:max(1, PRUNE_HORIZON_ITEMS)]
    for row in ordered:
        checked = na.parse_iso(row.get("freshness_checked"))
        if row.get("held") or not row.get("street"):
            continue
        if checked and (checked.astimezone(na.ET).date() == today or (recheck_after and now - checked < recheck_after)):
            continue                                                   # v7.0b: still inside the freshness window: no provider call
        if fls.provider_day_left() <= PRUNE_PROVIDER_FLOOR:
            break                                                      # v7.0b: the rest of the provider's day is the refill's (new leads)
        audit = fls.listing_lookup(row["street"], row.get("city"), row.get("state"), row.get("zip"))
        listing = (audit.get("audit") or {}).get("listing", {})
        status = " ".join(str(listing.get(k) or "").lower().replace("_", " ") for k in ("status", "mls_status")).strip()
        if not status:
            status = sourcing_waterfall.listing_status(row, now)
        provider_unavailable = not status and (fls.provider_blocked() or fls.provider_day_left() <= 0)
        if provider_unavailable:
            continue
        inactive = bool(re.search(r"pending|contingent|sold|off.market|withdrawn|under contract", status))
        active = not inactive and bool(re.search(r"\bactive\b|\bfor sale\b", status))
        report = {"freshness_hold": not active, "freshness_checked": now.isoformat(), "listing_inactive": inactive}
        if listing.get("list_price"):
            report["ask"] = listing["list_price"]
        if listing.get("days_on_market") is not None:
            report["dom"] = listing["days_on_market"]
        results[ledger.identifier(row["street"], row.get("state") or "")] = report
        inactive_count += inactive
        checked_count += 1
        if len(results) >= 8:
            save(results)
            results.clear()
        if checked_count >= limit:
            break
    if results:
        save(results)
    return {"checked": checked_count, "inactive": inactive_count}


def hydrate(deal, now):
    """Link seeded opportunities to an actual sent and inbound message before coordinating a showing."""
    from engine.auto_negotiator import GmailIO, Inbound
    na = _na()
    outbound = [r for r in na.load_state().get("sends",[]) if na.normalize_street(r.get("street"))==na.normalize_street(deal["street"])
                and r.get("state")==deal["state"] and r.get("track")!="partner" and r.get("message_id") and r.get("to") and r.get("status")=="sent"]
    if not outbound:
        return
    rec = max(outbound,key=lambda r:r.get("timestamp",""))
    mb = na.rec_account(rec)
    io = GmailIO()
    anchor = Inbound(mb,"sent",0,rec["message_id"],rec["to"],"",rec.get("subject",""),na.parse_iso(rec.get("timestamp")) or now,"",own=True)
    history = io.thread_messages(mb,anchor,keep_data=True)
    incoming = [m for m in history if m.human and m.sender==rec["to"].lower()]
    if not incoming:
        return
    from engine import desk_inbound
    last = max(incoming,key=lambda m:m.date)
    with desk_state.edit(ledger.path(),{"deals":{}}) as doc:
        d = doc["deals"][deal["id"]]
        d.setdefault("seller_thread",desk_inbound.envelope(last))
        d.setdefault("agent_email",last.sender)
        d.setdefault("attribution_root",rec["message_id"])
        for m in sorted(incoming,key=lambda m:m.date):
            from engine.auto_negotiator import core_text
            d["facts"].update(ledger.facts(core_text(m.text)))
        if ledger.HOSTILE.search(core_text(last.text)) or ledger.DEAD.search(core_text(last.text)):
            d.update(priority=9,stage="DEAD")


# -- v7.0 time boxes (2026-12-10: wholesale-disposition.service hit its 12-minute TimeoutStartSec on every run from 15:23 ET on, so no deal was
# ticked and no buyer was pitched for 8 hours; the deal that hung was never stamped, so it led the next run too) -----------------------------
TICK_BUDGET_SECONDS = float(os.getenv("DISPO_TICK_BUDGET_SECONDS", "540"))    # stays under the unit's 12-minute TimeoutStartSec
STEP_SECONDS = float(os.getenv("DISPO_STEP_SECONDS", "150"))
TIMEBOX = True                                                                  # tests may pin it off


class StepTimeout(Exception):
    """A tick step ran past its time box; it is abandoned (daemon thread) and the tick goes on."""


def _timeboxed(seconds, fn, *args, **kwargs):
    """Run fn under a hard wall-clock limit. On timeout raise StepTimeout; the worker is a daemon thread the process drops at exit."""
    if not TIMEBOX:
        return fn(*args, **kwargs)
    import threading
    box: dict[str, Any] = {}

    def run():
        try:
            box["value"] = fn(*args, **kwargs)
        except BaseException as exc:                                  # noqa: BLE001 - re-raised in the caller
            box["error"] = exc
    worker = threading.Thread(target=run, name=f"dispo-{getattr(fn, '__name__', 'step')}", daemon=True)
    worker.start()
    worker.join(max(1.0, seconds))
    if worker.is_alive():
        raise StepTimeout(getattr(fn, "__name__", "step"))
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _status_path() -> Path:
    return desk_state.directory() / "dispo_tick_status.json"


def _status(**fields) -> None:
    """The last step the tick reached (counts and codes only), so a run that dies names where it was."""
    try:
        path = _status_path()
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            doc = {}
        doc.update(fields)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, default=str))
        tmp.replace(path)
    except OSError:
        pass


def tick(now, *, dry=False, limit=3):
    import time as _time
    summary={"deals":len(ledger.doc()["deals"]),"pitches":0,"research":[],"holds":[]}
    if dry:
        return {**summary,"dry_run":True,"budget":ac.budget_report(now)}
    started = _time.monotonic()

    def left():
        return TICK_BUDGET_SECONDS - (_time.monotonic() - started)

    def box(step, deal_id, fn, *args, **kwargs):
        """One slow step: never past its own box nor the tick's budget; a timeout or error is a hold, never the end of the tick."""
        room = min(STEP_SECONDS, left())
        _status(step=step, deal=deal_id or "", at=datetime.now(timezone.utc).isoformat())
        if left() < 5:
            summary["holds"].append({"deal":deal_id,"step":step,"error":"tick_budget"})
            return None
        try:
            return _timeboxed(room, fn, *args, **kwargs)
        except StepTimeout:
            summary["holds"].append({"deal":deal_id,"step":step,"error":"Timeout"})
            LOGGER.warning("dispo tick: %s timed out after %.0f s", step, room)
        return None

    with desk_state.lock(desk_state.directory()/".deal-brain.lock",blocking=False) as mine:
        if not mine:
            return {"skipped":"running"}
        _status(started=now.isoformat(), finished=None, step="start", deal="")
        try:
            summary["metro_buyers_added"] = box("metro_buyers", "", refill_metro_buyers, now) or 0
        except Exception as exc:                                       # noqa: BLE001
            summary["holds"].append({"deal":"","step":"metro_buyers","error":type(exc).__name__})
            summary["metro_buyers_added"] = 0
        contacts = registry()
        na = _na()
        source = ledger.doc()["deals"]
        ordered = sorted(source.values(),key=lambda d:(not (d.get("buyers_first_at") and not ledger.best_buyer_number(d)),   # v5.6: buyers first
                                                    d.get("priority",9),d.get("last_tick") or "",-d.get("ev",0)))
        for deal in [d for d in ordered if d.get("stage") not in ("DEAD","ASSIGNED_CLOSED")][:limit]:
            key = deal["id"]
            if left() < 20:
                summary["holds"].append({"deal":key,"step":"deal","error":"tick_budget"})
                break
            with desk_state.edit(ledger.path(),{"deals":{}}) as doc:      # v7.0: stamped first, so a deal that hangs goes to the back next run
                if key in doc["deals"]:
                    doc["deals"][key]["last_tick"] = now.isoformat()
            if not deal.get("seller_thread"):
                try:
                    box("hydrate", key, hydrate, deal, now)
                except (ValueError,OSError,RuntimeError) as exc:
                    summary["holds"].append({"deal":key,"step":"hydrate","error":type(exc).__name__})
                deal = ledger.doc()["deals"][key]
                if deal.get("stage")=="DEAD":
                    continue
            prev = na.parse_iso(deal.get("last_research"))
            refresh = not prev or now - prev >= timedelta(hours=6)
            value = None
            if refresh and ac.api_key():
                if deal.get("facts",{}).get("price_floor"):
                    try:
                        value=box("comps", key, deal_underwriting.refresh, deal, now)
                    except (ac.ApiError,ValueError,OSError) as exc:
                        summary["holds"].append({"deal":key,"step":"comps","error":getattr(exc,"kind",type(exc).__name__)})
                if sum(local(c,deal) and c.get("email_verdict")=="SAFE_TO_EMAIL" for c in contacts)<30:
                    try:
                        found = box("buyers", key, discover, deal, now)
                        if found is not None:
                            summary["research"].append(found)
                        contacts=registry()
                    except (ac.ApiError,ValueError,OSError) as exc:
                        summary["holds"].append({"deal":key,"step":"buyers","error":getattr(exc,"kind",type(exc).__name__)})
            _status(step="pitch", deal=key)
            with desk_state.edit(ledger.path(),{"deals":{}}) as doc:
                current = doc["deals"][key]
                current["last_tick"] = now.isoformat()
                if refresh and ac.api_key():
                    current["last_research"] = now.isoformat()
                if value:
                    current["underwriting"]=value
                current["ev"]=ledger.score(current,now)
                summary["pitches"] += pitch(current,contacts,now)
            summary["pitches"] += dispatch_metro_buyer_blast(key, now)       # the one place a blast starts; the gate decides
            for buyer in current.get("buyers",{}).values():
                closing_packet.generate(current,buyer,now)
        update_directives(ledger.doc()["deals"].values())
        from engine import sms_transport
        if sms_transport.mode() == "copy_paste_queue":
            summary["sms"] = sms_transport.tick(now, limit=limit)
        try:
            summary["tier1_released"] = box("tier1_release", "", triage_and_release_tier1_approvals, now, st_main=na.load_state())
        except Exception as exc:  # noqa: BLE001
            summary["tier1_release_error"] = type(exc).__name__
        _status(step="done", deal="", finished=datetime.now(timezone.utc).isoformat(),
                seconds=round(_time.monotonic() - started), holds=len(summary["holds"]))
    return summary


def main(argv=None):
    from core.config import load_dotenv
    load_dotenv()
    ap=argparse.ArgumentParser()
    task=ap.add_mutually_exclusive_group()
    task.add_argument("--tick",action="store_true")
    task.add_argument("--overnight-refill",action="store_true")
    task.add_argument("--prune-stale",action="store_true")
    ap.add_argument("--dry-run",action="store_true")
    ap.add_argument("--json",action="store_true")
    ap.add_argument("--limit",type=int,default=3)
    args=ap.parse_args(argv)
    now=datetime.now(timezone.utc)
    if args.dry_run:
        result=tick(now,dry=True)
    elif args.prune_stale:
        result=prune(now,min(150,max(1,args.limit)))
    elif args.overnight_refill:
        from scripts import capacity_orchestrator as co
        result=co.tick(now)
    else:
        result=tick(now,limit=min(10,max(1,args.limit)))
    print(json.dumps(result,default=str,indent=2))
    return 0

if __name__=="__main__":
    raise SystemExit(main())
