"""Generate and dispatch unsigned, non-binding cash offer letters."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from io import BytesIO
import logging
import re

from engine import conversation
from engine import deal_ledger, desk_state, kill_switches, mailbox_pool, outreach_policy

LOGGER = logging.getLogger(__name__)
EMAIL = re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}")
WRITTEN = re.compile(
    r"\b(?:written (?:cash |non-binding )?offer|offer letter|letter of intent|formal (?:cash |written )?offer|offer in writing|"
    r"(?:put|get) (?:it|that|an offer|your offer|the offer) in writing|"
    r"(?:send|email|submit)(?:\W+\w+){0,5}\W+(?:offer|loi)|"
    r"offers? (?:that are )?(?:properly )?submitted (?:via|by) email)\b", re.I
)
# v6.8b (2026-12-10): an iMessage / RCS reaction forwarded as text ("Loved “...”", "Liked \"...\"") quotes OUR words back: it is never the
# agent asking for anything (8118-style false [APPROVE-CONTRACT]: the reaction quoted our own "will come back with a written offer")
TAPBACK = re.compile(r"(?im)^\s*(?:loved|liked|disliked|laughed at|emphasi[sz]ed|questioned|reacted\s+\S+\s+to)\s+[\"“”'‘’].*$")


def _restatable(deal: dict, price: int) -> bool:
    """v8.2.2 (803 Cavalier, Dec 17): the written LOI the agent asked for may restate the number we already texted or e-mailed, never one
    they turned down (deal_ledger.rejected_prices) and never above it (offer_ladder.self_audit still checks every letter)."""
    try:
        rejected = deal_ledger.rejected_prices(deal)
    except Exception:                                               # noqa: BLE001 - unreadable: no exemption
        return False
    return int(price) not in rejected and not any(int(price) <= r for r in rejected)


def own_words(text) -> str:
    """The message without reaction lines (a message that is only a reaction becomes "")."""
    return TAPBACK.sub("", str(text or "")).strip()


DISCLOSURES = {
    "IN": outreach_policy.HEADER + " (IC 32-21-16.5-4)",
    "OH": ("Ohio R.C. 5301.95: Khatri Acquisitions may act as a wholesaler and transfer its contractual "
           "interest for profit. Any required separate disclosure must be reviewed, signed and dated before a binding agreement."),
    "TN": ("Tennessee equitable-interest disclosure: If a purchase agreement is later executed, Khatri Acquisitions "
           "may assign its contractual interest for profit. This letter conveys no legal title or equitable interest."),
}


def eligible(deal, text, price=None):
    """v5.6: a written offer goes only when the agent asked for one in writing (WRITTEN), the price is at or under our ceiling,
    and the seller side has not already rejected that number. Condition facts alone never trigger a letter."""
    return not ineligible_reason(deal, text, price)


def ineligible_reason(deal, text, price=None):
    if not WRITTEN.search(own_words(text)):
        return "not_asked_in_writing"
    from engine import money_safety
    if deal.get("no_assignment") or money_safety.forbids_assignment(text):    # v5.8: double close only, by hand
        return "assignment_forbidden_double_close_only"
    price = int(deal_ledger._amount(price))
    if not price:
        return "no_price"
    ceiling = deal_ledger.ceiling(deal)
    if not ceiling or price > ceiling:
        return "price_above_ceiling"
    if price in deal_ledger.rejected_prices(deal):
        return "price_already_rejected"
    if (out := written_offer_out(deal, emails=EMAIL.findall(own_words(text)))) and (not out.get("price") or price <= out["price"]):
        return "written_offer_already_sent"                     # v8.1b: never a second letter at (or under) the number already in writing
    from engine import deal_signals
    if reason := deal_signals.price_block(deal, price):        # v5.6: a short sale: never under the lender's approved figure
        return reason
    if reason := deal_ledger.buyer_first_block(deal, price):   # v5.6: a confirmed buyer number, less our $5K fee floor, backs every written offer
        return reason
    from engine import offer_ladder                             # v5.9: the computed ceiling (buyer max less the $5K fee floor)
    if (ladder := offer_ladder.compute(deal)).ok and price > ladder.ceiling:
        return "price_above_ceiling"
    return ""


FORMAL = re.compile(
    r"\b(?:written (?:cash |non-binding |formal )?offer|offer letter|letter of intent|loi|formal (?:cash |written )?offer|offer in writing|"
    r"(?:put|get|have) (?:it|that|this|an offer|your offer|the offer|everything) in writing|in writing\b[^.?!\n]{0,30}\boffer|"
    r"(?:signed|official) offer|offer (?:on|in) (?:a |the )?(?:form|contract|purchase agreement))\b", re.I)


UNDERWRITE_ON_REQUEST = True                                          # v6.2c-3 (b); tests of the older alert-only path pin it off


def route_written(deal, text, price, now, *, enqueued=""):
    """v6.0 item 9: a request for a formal / written offer goes to the offer-letter path (`enqueued` = its id) or, when no letter can go
    (AUTO_LOI off, no price, above the ceiling, double close only ...), to one [APPROVE-CONTRACT] alert for the operator. Never a fact
    question. -> "" (not a written request), "letter", "underwriting" (no ceiling: comps-only underwriting started, see
    engine.written_offer) or the reason the operator was alerted."""
    if not FORMAL.search(own_words(text)):
        return ""
    if str((deal or {}).get("stage") or "").upper() == "DEAD":
        return ""                                                    # v6.8b: a deal that died (or we passed on) raises no [APPROVE-CONTRACT]
    if deal_ledger.alert_quiet(deal or {}):
        return ""                                                    # v7.2: no wholesalers / title-paperwork thread / already signed: no alert
    if not enqueued and written_offer_out(deal or {}, emails=EMAIL.findall(own_words(text)), now=now):
        return "already_sent"                                        # v8.1b: it is already in their inbox: no alert, no underwrite
    if enqueued:
        return "letter"
    from engine import offer_ladder, written_offer
    if UNDERWRITE_ON_REQUEST and deal.get("id") and not offer_ladder.compute(deal).ok:
        # v6.2c-3 (b): no ceiling yet: comps-only underwriting starts now (its own [APPROVE-CONTRACT] carries the ceiling when it is done)
        # and the agent gets the price-free "photos / video first, the written offer follows" answer
        written_offer.start(deal, now)
        return "underwriting"
    reason = ("AUTO_LOI_ENABLED is off" if not kill_switches.enabled("AUTO_LOI_ENABLED") else
              ineligible_reason(deal, text, price) or "letter not queued")
    label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or str(deal.get("id") or "deal")
    from engine import desk_alerts, offer_ladder
    lad = offer_ladder.compute(deal)
    numbers = (f"Buyer max ${lad.buyer_max:,}, ceiling ${lad.ceiling:,}, next rung ${offer_ladder.next_rung(deal) or 0:,}."
               if lad.ok else "No computed ceiling yet: underwrite before any number goes out.")
    try:
        desk_alerts.emit("APPROVE-CONTRACT", f"{label}: written offer requested",
                         f"{label}: the agent asked for a formal / written offer. No letter went out by itself ({reason}).\n\n"
                         f"Their words:\n{str(text or '')[:600]}\n\n{numbers}\n\nReply with the written offer at or under the ceiling "
                         "(Buyer: Maharsh Khatri and/or assigns; 10-business-day inspection with a full refund), or tell them when it is coming.")
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("written-offer alert failed for %s", label)
    return reason


def generate(deal, price, now):
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen.canvas import Canvas

    from engine import money_safety

    if not re.fullmatch(r"[\w-]{1,64}", deal["id"], re.ASCII) or not isinstance(price, int) or not 5_000 <= price <= 20_000_000:
        raise ValueError("invalid offer identity or price")
    path = desk_state.directory() / "offers" / f"{deal['id']}_{price}_loi.pdf"
    if path.is_file():
        return path
    buf = BytesIO()
    pdf = Canvas(buf, pagesize=(612, 792), invariant=True)
    pdf.setTitle("Non-Binding Cash Offer Letter")
    y = 738

    def write(text, *, bold=False, size=11):
        nonlocal y
        font = "Helvetica-Bold" if bold else "Helvetica"
        pdf.setFont(font, size)
        for line in simpleSplit(" ".join(str(text).split()), font, size, 508):
            pdf.drawString(52, y, line)
            y -= size + 5
        y -= 9

    write("Khatri Acquisitions | Maharsh Khatri", bold=True, size=17)
    write(now.astimezone(outreach_policy.zone_for(deal) or now.tzinfo).strftime("%B %d, %Y"))
    write(", ".join(str(deal[k])[:160] for k in ("street", "city", "state", "zip") if deal.get(k)))
    write("NON-BINDING CASH OFFER / LETTER OF INTENT", bold=True, size=15)
    write("SUBJECT TO WALKTHROUGH & FORMAL PURCHASE AGREEMENT", bold=True)
    write(f"Proposed purchase price: ${price:,}", bold=True, size=14)
    write("100% cash, as-is. The seller would make no repairs and provide no cleanout.")
    write("Target closing: 10-14 days after execution, subject to clear title and coordination through a licensed local title company.")
    write("Earnest money: to be agreed and deposited only upon execution of a formal purchase agreement.")
    write("Maharsh Khatri is the direct, unrepresented principal buyer. No buyer-agent commission is required.")
    write(money_safety.ASSIGNS_LINE)                                 # v5.8: every priced offer
    write(money_safety.INSPECTION_LINE)
    write("This letter is an indication of interest only. It creates no obligation to buy, sell, fund or execute any agreement.")
    for disclosure in dict.fromkeys(filter(None, (DISCLOSURES.get(deal.get("state")),
                      outreach_policy.matrix().get("written_disclosures", {}).get(deal.get("state"))))):
        write(disclosure)
    pdf.showPage()
    pdf.save()
    desk_state.atomic(path, buf.getvalue())
    return path


def offer_terms_text(deal):
    """The protective terms every written offer carries (also printed on the letter)."""
    from engine import money_safety
    return money_safety.ASSIGNS_LINE + "\n" + money_safety.INSPECTION_LINE


def enqueue(key, recipient, price, now, *, thread=None, via_reply=False):
    if not kill_switches.allow("AUTO_LOI_ENABLED", f"offer letter for deal {key}", LOGGER):
        return ""
    recipient = str(recipient or "").strip().casefold()
    if not EMAIL.fullmatch(recipient) or not isinstance(price, int) or price < 5000:
        return ""
    digest = hashlib.sha256(f"{key}|{recipient}|{price}".encode()).hexdigest()[:28]
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"].get(key)
        if (not deal or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"} or
                not outreach_policy.seller_allowed(deal.get("state"), now, attorney_cleared=deal.get("attorney_cleared") is True)
                or (deal.get("facts") or {}).get("title_issues")):
            return ""
        if DUPLICATE_GUARD and digest not in (deal.get("offer_letters") or {}) and duplicate_letter(deal, digest, {}, now):
            return ""                                                # v8.1: a written offer already went on this deal in 24 h
        deal.setdefault("offer_letters", {}).setdefault(digest, {
            "id": digest, "recipient": recipient, "price": price,
            "created_at": now.isoformat(), "status": "reply_queued" if via_reply else "pending", "thread": thread or {},
        })
    return digest


def _update(key, ident, **fields):
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][key]
        row = deal["offer_letters"][ident]
        row.update(fields)
        if row["status"] == "sent":
            deal.setdefault("offer_letters_sent", {})[ident] = {k: row[k] for k in (
                "recipient", "price", "sent_at", "mailbox", "message_id")}
            deal.update(priority=0, offer_engaged=True)


def record_reply(key, ident, result, mailbox, now):
    if result.ok or result.ambiguous:
        _update(key, ident, status="sent" if result.ok else "unknown", message_id=result.message_id,
                mailbox=mailbox, sent_at=now.isoformat())


# v8.1 (2026-12-16): the same written offer went to the same listing agent twice (2:07 PM ET): letters are keyed by
# recipient AND price, so a second row (another price rung, the agent's other address, a re-routed reply) was a new letter. One written
# offer per deal per 24 hours: a pending letter is held as a duplicate when any other letter on the deal was sent, reserved or left
# unconfirmed in that window. A higher number later still needs the ladder's rules (a seller counter) and a new day.
DUPLICATE_GUARD = True
DUPLICATE_WINDOW = timedelta(hours=24)


def duplicate_letter(deal, ident, row, now):
    """The id of another offer letter on this deal that already went (or may have) in the last 24 hours; "" if none."""
    for other_id, other in (deal.get("offer_letters") or {}).items():
        if other_id == ident or not isinstance(other, dict):
            continue
        if other.get("status") not in ("sent", "reserved", "unknown"):
            continue
        when = other.get("sent_at") or other.get("created_at")
        try:
            at = datetime.fromisoformat(str(when))
        except ValueError:
            return other_id                                          # can't tell when: treat it as recent
        if at.tzinfo is None and now.tzinfo is not None:
            at = at.replace(tzinfo=now.tzinfo)
        if now - at < DUPLICATE_WINDOW:
            return other_id
    for other_id, sent in (deal.get("offer_letters_sent") or {}).items():
        if other_id == ident:
            continue
        try:
            at = datetime.fromisoformat(str(sent.get("sent_at")))
        except ValueError:
            continue
        if at.tzinfo is None and now.tzinfo is not None:
            at = at.replace(tzinfo=now.tzinfo)
        if now - at < DUPLICATE_WINDOW:
            return other_id
    return ""


def dispatch(key, ident, now):
    """Use the shared SMTP outbox, recovering uncertain delivery through Gmail Sent."""
    if not kill_switches.allow("AUTO_LOI_ENABLED", f"offer letter {ident} for deal {key}", LOGGER):
        return "disabled"
    from engine.auto_negotiator import _na
    na = _na()
    lock = desk_state.directory() / "offers" / f".{ident}.lock"
    with desk_state.lock(lock.parent / ".dispatch.lock", blocking=False) as waiting, desk_state.lock(lock, blocking=False) as acquired:
        if not waiting or not acquired:
            return "pending"
        deal = deal_ledger.doc()["deals"][key]
        row = deal["offer_letters"][ident]
        if row["status"] == "sent":
            return "already_sent"
        if STRICT_STATUS and row["status"] not in RETRYABLE:        # v8.2.3: an operator hold / unknown status is never sent
            return "held"
        if (deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"} or
                not outreach_policy.seller_allowed(deal.get("state"), now, attorney_cleared=deal.get("attorney_cleared") is True)
                or (deal.get("facts") or {}).get("title_issues") or na.suppression_reason(row["recipient"], now)):
            return "held"
        if DUPLICATE_GUARD and (dup := duplicate_letter(deal, ident, row, now)):
            _update(key, ident, status="duplicate", duplicate_of=dup)
            LOGGER.warning("LOI for deal %s held as a duplicate of %s", key, dup)
            return "duplicate"
        if row.get("message_id"):
            intent = next((i for i in na.outbox_load()["intents"] if i["rfc_message_id"] == row["message_id"]), None)
            if intent and intent["status"] == "CONFIRMED_SENT":
                _update(key, ident, status="sent", sent_at=intent.get("resolved_at_utc") or now.isoformat())
                return "sent"
            if intent and intent["status"] in na.UNRESOLVED:
                return "pending"
        if na.ownership_block() or not na.reply_window_open(now):
            return "pending"
        st = na.load_state()
        thread = row.get("thread") or {}
        preferred = thread.get("mailbox") or (deal.get("seller_thread") or {}).get("mailbox")
        health = na.mailbox_read_health(st, now)
        choices = [a for a in na.load_accounts() if a.user and a.password and not na.pause_active(st, now, a.id)
                   and health.get(a.id, {}).get("healthy", True) and mailbox_pool.ready(a, st, now)
                   and not na.daily_cap_block(a, st, now)]                    # v5.6: an offer letter uses the mailbox's 24 h cap
        if not choices:
            return "pending"
        account = min(choices, key=lambda a: (a.id != preferred, na.sent_in_last(st, now, account=a.id) /
                      max(1, na.account_cap(a, st, now)), not a.primary, a.id))
        same_thread = account.id == thread.get("mailbox") and thread.get("sender", "").casefold() == row["recipient"]
        subject = f"Non-binding cash offer for {deal['street']}"
        if same_thread and thread.get("subject"):
            from engine.auto_negotiator import reply_subject
            subject = reply_subject(thread["subject"])
        price = row["price"]
        path = generate(deal, price, now)
        first = conversation.best_first_name(row["recipient"]) or "there"          # v6.6 rule 10: their name when we know it
        body = (f"Hi {first},\n\nMy non-binding offer for {deal['street']} is ${price:,} cash, as-is.\n"
                "The seller can skip repairs and cleanout, with a target close in 10-14 days after execution.\n"
                "I'm buying directly, so there's no buyer-agent commission required.\n"
                "Would you present the attached letter to the seller?\n\nMaharsh Khatri")
        body = outreach_policy.seller_copy(body, deal["state"])
        from engine import money_safety
        if deal.get("no_assignment"):                                # v5.8: a seller form forbids assignment: never auto-sent
            return "held"
        if money_safety.terms_problem(offer_terms_text(deal)):        # v5.8: the letter must carry both protections
            return "held"
        if conversation.refused(conversation.may_send(row["recipient"], "email", "reply", body, deal["street"], now, mailbox=account.id,
                                                      restate_written=_restatable(deal, price))):
            return "held"                                             # v6.6: the person's whole history (a number they turned down, a re-ask)
        msg, mid = na.build_message(row["recipient"], subject, body, cold=False, account=account,
                                    in_reply_to=thread.get("message_id") if same_thread else None, attachments=[path])
        _update(key, ident, status="reserved", message_id=mid, mailbox=account.id)
        extra = {"log_entry": {"message_id": mid, "item": ident, "deal_id": key, "account": account.id,
                               "to": row["recipient"], "subject": subject, "street": deal["street"], "state": deal["state"],
                               "kind": "reply", "status": "sent", "timestamp": na.utc_iso(now),
                               "in_reply_to": thread.get("message_id") if same_thread else None}}
        try:
            intent = na.outbox_add(message_id=mid, mailbox=account.id, recipient=row["recipient"], kind="reply",
                                   now=now, subject=subject, item=ident, extra=extra)
        except na.DispatchBlocked:
            _update(key, ident, status="pending", message_id="")
            return "pending"
        try:
            with na.dispatch_guard(row["recipient"], now):
                na.send_smtp(msg, **na._kw(account))
        except Exception as exc:
            ambiguous = na.classify_send_failure(exc) == "ambiguous"
            na.outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING" if ambiguous else "CONFIRMED_FAILED",
                             last_error=type(exc).__name__)
            _update(key, ident, status="unknown" if ambiguous else "pending")
            LOGGER.warning("LOI dispatch %s for %s: %s", "unconfirmed" if ambiguous else "deferred", key, type(exc).__name__)
            return "pending"
        na.outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=na.utc_iso(now))
        _update(key, ident, status="sent", sent_at=now.isoformat())
        conversation.outbound_email(row["recipient"], body, kind="reply", mailbox=account.id, street=deal["street"], message_id=mid, now=now)
        na._append_log(extra["log_entry"], na.LOG_PATH)
        return "sent"


# v8.2.3 (Dec 17, 1:29 PM: a letter row ops parked as "held_ops" was sent the moment the sender restarted, because the pass retried every
# status but "sent" / "duplicate"): only the statuses this module writes for an unfinished letter are ever retried. Any other status, an
# operator hold included, is held and never sent by software.
RETRYABLE = frozenset({"pending", "reply_queued", "reserved", "unknown"})
STRICT_STATUS = True


def retryable(row) -> bool:
    status = str((row or {}).get("status") or "")
    return status in RETRYABLE if STRICT_STATUS else status not in ("sent", "duplicate")


def send_pending(now, *, limit=25):
    from engine.auto_negotiator import load_state as reply_state
    counts = {"sent": 0, "pending": 0, "errors": 0}
    if not kill_switches.allow("AUTO_LOI_ENABLED", "offer letter dispatch pass", LOGGER):
        return {**counts, "disabled": True}
    reply_queue = set()
    if deal_ledger.path().exists():
        reply_queue = {tuple(item["offer_letter"]) for item in reply_state().get("ai_pending", {}).values()
                       if item.get("offer_letter")}
    jobs = [(row.get("created_at", ""), deal_id, key)
            for deal_id, deal in deal_ledger.doc()["deals"].items()
            for key, row in (deal.get("offer_letters") or {}).items()
            if retryable(row) and (row["status"] != "reply_queued" or
                ((deal_id, key) not in reply_queue and now - datetime.fromisoformat(row["created_at"]) >= timedelta(minutes=20)))]
    for _, deal_id, key in sorted(jobs)[:limit]:
        try:
            status = dispatch(deal_id, key, now)
            counts["sent" if status == "sent" else "pending"] += 1
        except (OSError, ValueError, KeyError):
            counts["errors"] += 1
            LOGGER.exception("Could not dispatch LOI for deal %s", deal_id)
    return counts


# v8.1b (2026-12-16): the SMS desk told a listing agent twice that the written offer "will follow" (and that none had gone to the address
# they texted) while two offer e-mails typed in Gmail were already in their inbox: the desk only knew about letters it had sent itself.
# Before any answer about a written offer, the desk now reads every place an offer can be on record: the deal ledger's
# `written_offer_sent` / `written_offer_sent_at` (set by the operator or a note), the desk's own sent letters, and the Gmail Sent header
# cache of all mailboxes (`sent_mailbox_cache.json`: a message to the agent, or the address they gave, whose subject names an offer / LOI /
# proof of funds and the house). When one is out: no "the written offer will follow", no second letter at the same number, no
# [APPROVE-CONTRACT] / comps underwrite for it; the agent hears that the written offer is already in their inbox.
WRITTEN_OFFER_OUT = True
_OFFER_SUBJECT = re.compile(r"(?i)\b(?:offer|loi|letter of intent|proof of funds|pof)\b")
_STREET_SKIP = {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west", "st", "street", "ave", "avenue", "rd",
                "road", "dr", "drive", "ln", "lane", "ct", "court", "blvd", "pl", "place", "way", "ter", "terrace", "cir", "circle",
                "pkwy", "hwy", "the", "old"}
NOT_SENT_CLAIM = re.compile(
    r"(?i)\b(?:written offer|offer letter|loi|letter of intent|offer)\b[^.?!\n]{0,60}?\b(?:will follow|to follow|is coming|"
    r"coming (?:shortly|soon|over|later)|on (?:its|the) way|(?:has|have)n'?t|(?:has|have) not|"
    r"not (?:yet )?(?:been )?(?:sent|emailed|gone|submitted))\b|"
    r"\b(?:have|has)n'?t\b[^.?!\n]{0,30}\b(?:sent|emailed|submitted)\b[^.?!\n]{0,40}\b(?:offer|loi)\b|"
    r"\b(?:have|has) not\b[^.?!\n]{0,30}\b(?:sent|emailed|submitted)\b[^.?!\n]{0,40}\b(?:offer|loi)\b|"
    r"\b(?:didn'?t|did not|not yet)\b[^.?!\n]{0,30}\b(?:send|sent|email|emailed|submit|submitted)\b[^.?!\n]{0,40}\b(?:offer|loi)\b|"
    r"\bno (?:written )?(?:offer|loi)\b[^.?!\n]{0,40}\b(?:went|was sent|has gone|has been sent|was emailed)\b|"
    r"\b(?:I'?ll|I will|will|going to) (?:email|send|submit|get) (?:you )?(?:the |our |my |a )?(?:written |formal )?(?:offer|loi)\b")


def _when(value):
    try:
        at = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        from datetime import timezone
        at = at.replace(tzinfo=timezone.utc)
    return at


def _street_keys(street):
    m = re.match(r"\s*(\d+[A-Za-z]?)\s+(.+)", str(street or ""))
    if not m:
        return None
    words = [w for w in re.findall(r"[A-Za-z0-9]+", m.group(2).lower()) if w not in _STREET_SKIP]
    return (m.group(1).lower(), words[0]) if words else None


def _names_street(subject, street):
    keys = _street_keys(street)
    if not keys:
        return False
    low = str(subject or "").lower()
    return bool(re.search(rf"\b{re.escape(keys[0])}\b", low) and re.search(rf"\b{re.escape(keys[1])}", low))


def written_offer_out(deal, *, emails=(), now=None):
    """The latest written offer already on record for this deal ({} when none): {"at", "to", "price", "source"}. Sources: the ledger
    flag ("ledger"), the desk's own sent letters ("letter"), Gmail Sent of any mailbox ("gmail_sent")."""
    if not WRITTEN_OFFER_OUT or not deal:
        return {}
    found = []
    if deal.get("written_offer_sent") or deal.get("written_offer_sent_at"):
        found.append({"at": _when(deal.get("written_offer_sent_at")), "to": str(deal.get("written_offer_to") or deal.get("agent_email") or ""),
                      "price": int(deal_ledger._amount(deal.get("written_offer_price")) or 0) or None, "source": "ledger"})
    letters = [*(deal.get("offer_letters_sent") or {}).values(),
               *(r for r in (deal.get("offer_letters") or {}).values() if isinstance(r, dict) and r.get("status") == "sent")]
    for row in letters:
        if isinstance(row, dict):
            found.append({"at": _when(row.get("sent_at")), "to": str(row.get("recipient") or ""),
                          "price": int(deal_ledger._amount(row.get("price")) or 0) or None, "source": "letter"})
    targets = {str(e or "").strip().casefold() for e in (deal.get("agent_email"), deal.get("written_offer_to"),
                                                         (deal.get("seller_thread") or {}).get("sender"), *emails)}
    targets = {t for t in targets if EMAIL.fullmatch(t)}
    if targets and deal.get("street"):
        try:
            cache = desk_state.read(desk_state.directory() / "sent_mailbox_cache.json", {})
        except Exception:                                            # noqa: BLE001 - an unreadable cache is "no evidence", never a crash
            cache = {}
        for mailbox in (cache.values() if isinstance(cache, dict) else ()):
            for row in (mailbox.get("messages", []) if isinstance(mailbox, dict) else ()):
                if not isinstance(row, (list, tuple)) or len(row) < 3:
                    continue
                subject = str(row[2] or "")
                if subject.startswith("[") or not _OFFER_SUBJECT.search(subject) or not _names_street(subject, deal["street"]):
                    continue
                to = next((str(t).casefold() for t in (row[1] or ()) if str(t).casefold() in targets), "")
                at = _when(row[0])
                if to and at and not (now and at > now):
                    found.append({"at": at, "to": to, "price": None, "source": "gmail_sent"})
    if not found:
        return {}
    from datetime import timezone
    best = dict(max(found, key=lambda r: r["at"] or datetime.min.replace(tzinfo=timezone.utc)))
    if not best["price"]:
        priced = [r for r in found if r["price"]]
        best["price"] = (max(priced, key=lambda r: r["at"] or datetime.min.replace(tzinfo=timezone.utc))["price"] if priced
                         else int(deal_ledger._amount(deal.get("last_cash_offer")) or 0) or None)
    return best


def already_out_sms(out):
    """The one SMS line for a written offer that is already in their inbox (no number when none is on record)."""
    price = f"${out['price']:,} " if out.get("price") else ""
    to = f" at {out['to']}" if out.get("to") else ""
    at = out.get("at")
    when = f", sent {at:%b} {at.day}" if at else ""
    return f"The written {price}cash offer is already in your inbox{to}{when}. Let me know what the seller thinks."


def already_out_email(first, street=""):
    """The price-free e-mail answer to "send the written offer" when one already went."""
    where = f" on {street}" if street else ""
    return (f"Hi {(first or '').strip() or 'there'},\n\nMy written offer{where} is already in your inbox from earlier, so you have it "
            "in writing. Has the seller had a chance to review it?")
