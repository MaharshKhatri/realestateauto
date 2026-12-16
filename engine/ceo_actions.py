"""Mandatory operator actions only. Preview with python -m engine.ceo_actions --dry-run."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from engine import (auto_negotiator as mail, buyer_first, buyer_targets, calls_owed, deal_ledger, desk_state, dispo_ladder,
                    emd_tracker, money_safety, offer_ladder, offer_letter, outreach_policy)
from engine import ceo_events as evidence
from engine.ceo_events import Event, stamp

ET = ZoneInfo("America/New_York")
DB = "ceo_actions.db"
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_key TEXT PRIMARY KEY, deal_id TEXT NOT NULL, status TEXT NOT NULL,
    last_sent_at TEXT, due_at TEXT, kind TEXT NOT NULL, event TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schedule (name TEXT PRIMARY KEY, slot TEXT NOT NULL);
"""
DISCLOSURE = {
    "OH": "OH SB 155 / ORC § 5301.95 requires a separate wholesaler disclosure in at least 12-pt boldface. "
          "Have both parties sign and date it before any binding agreement.",
    "TN": "TN SB 909 / Tenn. Code Ann. § 66-4-403 applies. Use the reviewed written disclosure of "
          "equitable interest and intent to assign for profit before signing or assigning.",
}
KILL = re.compile(r"(?i)\b(?:(?<!not )(?:under|in) contract|"
                  r"firm (?:on |at )?(?:retail|list|asking)|(?:retail|list|asking)(?: price)? (?:is )?firm|"
                  r"full price only|no wholesalers|do not (?:call|text|contact))\b")
DAILY = {"offer", "call", "text", "nudge"}


@dataclass(frozen=True)
class Action:
    deal_id: str
    event: Event
    address: str
    title: str
    why: str
    steps: tuple[str, str, str]
    copy: str
    due: datetime | None = None

    @property
    def key(self):
        e = self.event
        identity = e.ref or e.at.isoformat()
        if e.kind in ("signature", "account"):
            identity = (e.platform, e.subject.lower())
        elif e.kind == "bid":
            identity = (e.contact, e.detail)
        elif e.kind == "wire":
            identity = "deposit"
        else:
            identity = (e.contact, identity)
        raw = (self.deal_id, e.kind, identity)
        return hashlib.sha256(repr(raw).encode()).hexdigest()

    def render(self, number):
        lines = [f"ACTION #{number} — {self.title}", f"Why: {self.why}", "Exact Steps"]
        lines.extend(f"{i}. {step}" for i, step in enumerate(self.steps, 1))
        return "\n".join([*lines, "Copy-Paste Script / Email", self.copy])


def _disclosure(d):
    return DISCLOSURE.get(d.get("state"), "Verify the state disclosure with closing counsel before signing.")


def _go(d):
    """Compute a positive spread using the same exit, fee and operator caps as the sender."""
    ladder = offer_ladder.compute(d)
    floor = int(deal_ledger._amount((d.get("facts") or {}).get("price_floor") or d.get("accepted_price")))
    if not ladder.ok or not 0 < floor < ladder.ceiling:
        return None
    target = max(floor, *deal_ledger.offers_made(d), offer_ladder.MIN_PRICE)
    if target > ladder.ceiling or target in deal_ledger.rejected_prices(d):
        return None
    if deal_ledger.buyer_first_block(d, target) or target < max(deal_ledger.rejected_prices(d), default=0):
        return None
    return target, ladder.ceiling


def _seller(key, d, now, call, sent_mail):
    address = d["street"]
    words = offer_letter.own_words(d.get("last_said"))
    letters = d.get("offer_letters_sent") or {}
    sent = max(letters.values(), key=lambda row: row.get("sent_at") or "", default={})
    submitted = stamp(sent.get("sent_at") or d.get("written_offer_sent_at"))
    recipient = str(d.get("agent_email") or "").strip().lower()
    # Manual offers sent using the copy below have no automatic offer-letter row.
    for item in sent_mail.get(recipient, []):
        if ((not submitted or item.at > submitted) and
                re.match(r"(?i)^written offer and proof of funds\b", item.subject)
                and mail._na().street_in(item.subject, mail._na().normalize_street(address))):
            submitted, sent = item.at, {"recipient": recipient, "message_id": item.ref}
    last = stamp(d.get("last_seller_at"))
    text_only = bool(last and re.search(r"(?i)\b(?:please text me|text me (?:your|the) offer|by text only)\b", words))
    request = stamp(d.get("written_offer_requested_at") or d.get("pof_requested_at"))
    if last and offer_letter.FORMAL.search(words) and re.search(r"(?i)\b(?:please|send|submit|need|require\w*|must|provide|put|email)\b", words):
        request = last
    if not (call or request or submitted or text_only) or (d.get("accepted_at") and not request):
        return
    if request and last and last > request and not offer_letter.FORMAL.search(words):
        request = None
    if (d.get("no_assignment") or d.get("already_contracted") or (d.get("facts") or {}).get("title_issues")
            or deal_ledger.DEAD.search(words) or deal_ledger.HOSTILE.search(words)
            or not outreach_policy.seller_allowed(d.get("state"), now, attorney_cleared=d.get("attorney_cleared") is True)):
        return
    prices = _go(d)
    if not prices:
        return
    target, ceiling = prices
    if submitted and (not last or last <= submitted) and (not request or request <= submitted):
        to = sent.get("recipient") or recipient
        if (offer_letter.EMAIL.fullmatch(to) and dispo_ladder.business_days_between(
                submitted.astimezone(ET).date(), now.astimezone(ET).date()) > 3):
            yield Action(key, Event("nudge", submitted, to, sent.get("message_id", "")), address,
                         f"Follow up on the written offer for {address}", "More than three business days have passed without an answer.",
                         (f"Open the offer sent to {to} on {submitted.astimezone(ET):%B %d}.",
                          "Reply in that thread.", "Send the line below once."),
                         f"Has the seller had a chance to review our written offer on {address}?")
        return
    if request and request <= now and (not submitted or request > submitted) and offer_letter.EMAIL.fullmatch(recipient):
        if (any(r.get("status") in {"pending", "reply_queued", "unknown"} for r in (d.get("offer_letters") or {}).values())
                or re.search(r"(?i)\b(?:do not|don't|no need|already received|declined|rejected)\b", words)):
            return
        deposit = money_safety.emd_for(target)
        timing = ("at the end of inspection or by the assignee at assignment" if not emd_tracker.ledger_path().exists()
                  or money_safety.would_exceed(target, exclude=key)
                  else "within three business days of signing")
        terms = (f"${target:,} cash, as is, subject to clear title and a signed agreement. "
                 f"We propose ${deposit:,.0f} refundable earnest money to title {timing} and a closing in 10–14 days.\n"
                 f"{offer_letter.offer_terms_text(d)}")
        yield Action(key, Event("offer", request, recipient), address, f"Send the written offer and proof of funds for {address}",
                     "The seller's representative requested written terms or proof of funds.",
                     (f"Prepare the offer at ${target:,}. {_disclosure(d)}",
                      "Request a property-specific proof of funds letter from FundSmart, DoubleClose.com or Axelrad. Verify the amount, date and permission to share.",
                      f"Attach the approved offer and valid letter in Gmail to {recipient}. Send only after checking both attachments."),
                     f"Subject: Written offer and proof of funds — {address}\n\nHello,\n\nAttached are our written offer and proof of funds for {address}. "
                     f"We propose {terms} We may assign our contractual interest for profit. "
                     "Please confirm receipt and let me know the seller's response.\n\nThank you.")
    asked = last if text_only else stamp(call.get("asked_at"))
    phone = deal_ledger.digits(call.get("phone") or d.get("agent_phone"))
    name = " ".join(str(call.get("who") or d.get("agent_name") or "").split())
    if text_only and asked <= now and phone and name:
        yield Action(key, Event("text", asked, phone), address, f"Text {name} about {address} (2 minutes)",
                     "The listing contact requested a text.",
                     (f"Open the conversation with {name} at {phone}.", f"Target ${target:,}. Do not exceed ${ceiling:,}.",
                      "Reply with the two sentences below."),
                     f"Hi {name.split()[0]}, I'm following up by text about {address}. "
                     f"Would the seller consider ${target:,} cash as is, subject to inspection?")
    elif not text_only and asked and asked <= now and phone and name and not call.get("done_at") and not calls_owed._done_by_log(d, call["asked_at"]):
        yield Action(key, Event("call", asked, phone), address, f"Call {name} about {address} (2 minutes)",
                     "The listing contact asked to speak directly.",
                     (f"Call {name} at {phone}.", f"Target ${target:,}. Do not exceed ${ceiling:,}.",
                      "Record their response in the call notes."),
                     f"Hi {name.split()[0]}, I'm returning your call about {address}. "
                     f"Would the seller consider ${target:,} cash as is, subject to inspection?")


def _closing(d, escrow, now):
    if escrow.get("cancellation_sent_at"):
        return
    if d.get("emd_wire_required") or escrow.get("emd_wire_required") or d.get("emd_wire_bottleneck"):
        yield Event("wire", stamp(d.get("accepted_at")) or now, "")
    if not emd_tracker.protected(escrow):
        end = stamp(d.get("inspection_deadline"))
        if escrow.get("effective_date"):
            end = emd_tracker.deadlines(escrow["effective_date"], emd_tracker.inspection_days(escrow))["end"]
        elif end and len(str(d["inspection_deadline"])) == 10:
            end = datetime.combine(end.date(), datetime.min.time(), ET).replace(hour=17)
        if end and now <= end and dispo_ladder.business_days_between(now.astimezone(ET).date(), end.astimezone(ET).date()) <= 3:
            yield Event("inspection", end, "", end.isoformat())
    for who, b in (d.get("buyers") or {}).items():
        if b.get("withdrawn"):
            continue
        contact = b.get("contact") or who
        if not offer_letter.EMAIL.fullmatch(contact) and not deal_ledger.digits(contact):
            contact = b.get("email") or deal_ledger.digits(b.get("phone"))
            if not contact:
                continue
        at = stamp(b.get("committed_at") or b.get("replied_at"))
        slot = stamp(b.get("booked_slot"))
        if slot and slot >= now:
            yield Event("booking", at or now, contact, slot.isoformat(), detail=slot.strftime("%b %d at %I:%M %p %Z"))
        price = deal_ledger._amount(b.get("committed_price"))
        if price and at and now - timedelta(days=3) <= at <= now:
            yield Event("bid", at, contact, f"{who}:{price}:{at}", detail=f"${price:,.0f}")


def _urgent(key, d, e, now):
    a = d.get("street", "")
    if e.kind == "account":
        if e.platform in {"Dotloop", "DocuSign"}:
            site = "https://www.dotloop.com/" if e.platform == "Dotloop" else "https://www.docusign.com/"
            return Action("", e, "", f"Renew the {e.platform} account", f"The account notice says “{e.subject}”.",
                          (f"Sign in directly at {site}.", "Check the expiration date in account settings.",
                           "Complete the required verification and save the confirmation."),
                          "Please confirm the account is active and signing access will continue.")
        return Action("", e, "", "Confirm the FTC Do Not Call account", f"The registry sent a deadline notice, “{e.subject}”.",
                      ("Open https://telemarketing.donotcall.gov/ directly.", "Check the deadline and confirm the registration in the account.",
                       "Save the confirmation receipt."), "Please confirm my registration is active and no further steps are due.")
    if e.kind == "signature":
        site = "https://www.dotloop.com/" if e.platform == "Dotloop" else "https://www.docusign.com/"
        return Action(key, e, a, f"Review and sign {e.subject}", f"{e.platform} requests your signature for {a}.",
                      (f"Sign in to {e.platform} at {site} and open “{e.subject}”.", _disclosure(d),
                       "Verify the terms and parties, sign only if correct, and save the signed copy."),
                      f"Please confirm receipt of the signed {e.subject} for {a}.")
    if e.kind == "title":
        return Action(key, e, a, f"Respond to title for {a}", f"{e.contact} requests action on “{e.subject}”.",
                      (f"Open “{e.subject}” in Gmail.", "Check the request against the signed agreement. Verify any payment instructions by a known phone number.",
                       f"Reply to {e.contact} through the verified thread."),
                      f"I received your request on {a}. Please confirm the secure delivery method and deadline for any outstanding documents.")
    if not buyer_targets.signed(d):
        return
    if e.kind == "wire":
        return Action(key, e, a, f"Verify the earnest money deposit for {a}", "A deposit request needs your authorization.",
                      ("Check the amount and deadline against the signed agreement.", "Call escrow at an independently verified number. Never rely on emailed wire instructions.",
                       "Only after verification and budget approval, arrange payment and obtain a receipt."),
                      f"I'm calling to verify the deposit for {a}. Please confirm the amount, beneficiary and deadline.")
    if e.kind == "inspection":
        end = e.at.astimezone(ET)
        price = dispo_ladder.contract_price(d)
        days = dispo_ladder.business_days_between(now.astimezone(ET).date(), end.date())
        floor = price + dispo_ladder.FEE_FLOOR
        start = int(deal_ledger._amount(d.get("buyer_price")))
        if price and start > floor and not dispo_ladder.committed(d):
            reduced = dispo_ladder.price_for(start, floor, days)
            step = f"Offer confirmed buyers the reduced assignment price of ${reduced:,}."
            script = f"We can reduce the total price to ${reduced:,}. Can you confirm in writing today and fund the deposit?"
        else:
            step = "Request a written inspection extension from the seller before the deadline."
            script = f"Can we extend the inspection period for {a} by three business days in a signed amendment today?"
        return Action(key, e, a, f"Protect the inspection contingency for {a}", f"Inspection ends {end:%b %d at %I:%M %p %Z}.",
                      ("Verify the notice deadline in the signed contract.", step,
                       "Confirm funding or preserve cancellation rights with counsel before the deadline."), script, end)
    if e.kind in {"bid", "booking", "inquiry"}:
        why, script = {
            "bid": (f"A buyer offered {e.detail}.", "Please send your signed offer, proof of funds and proposed closing date today."),
            "booking": (f"A walkthrough was confirmed for {e.detail}." if e.detail else "A walkthrough was confirmed.",
                        "Please confirm the walkthrough time and who will attend. I'll coordinate access with the listing contact."),
            "inquiry": (f"A buyer contacted you through {e.platform}.", "Are you ready to submit a cash offer or schedule a walkthrough? Please send your price and availability.")
        }[e.kind]
        return Action(key, e, a, f"Reply to the buyer for {a}", why,
                      (f"Open the {e.platform or 'buyer'} conversation with {e.contact}.",
                       "Verify buyer identity and assignment terms before sharing access.", "Reply in the same thread and save the confirmation."), script)


def _complete(e, events, sent, d, call, escrow):
    if e.kind == "call" and (call.get("done_at") or calls_owed._done_by_log(d, e.at.isoformat())):
        return True
    if e.kind == "nudge" and (stamp(d.get("last_seller_at")) or e.at) > e.at:
        return True
    if e.kind == "offer":
        dates = [d.get("written_offer_sent_at"), *(r.get("sent_at") for r in (d.get("offer_letters_sent") or {}).values())]
        if any((stamp(date) or e.at) > e.at for date in dates):
            return True
    if e.kind == "wire":
        return bool(d.get("emd_wired") or escrow.get("emd_wired") or any(x.kind == "funded" and x.at > e.at for x in events))
    if e.kind == "inspection":
        return emd_tracker.protected(escrow) or bool(escrow.get("cancellation_sent_at"))
    for later in events:
        if later.at <= e.at:
            continue
        if e.kind == "account" and later.kind == "confirmed" and later.platform == e.platform:
            return True
        if (e.kind == "signature" and later.kind == "signed" and later.platform == e.platform
                and later.subject.casefold() == e.subject.casefold()):
            return True
        if e.kind == "nudge" and later.kind == "answer":
            return True
        if later.kind == "texted" and e.kind in {"call", "text", "bid", "booking", "inquiry", "nudge"}:
            phone = (d.get("agent_phone") if e.kind == "nudge" else
                     ((d.get("buyers") or {}).get(e.contact) or {}).get("phone") or e.contact)
            if later.contact == deal_ledger.digits(phone):
                if e.kind != "call" or re.search(r"(?i)\b(?:call|spoke|talked|returning)\b", later.detail):
                    return True
    if e.kind in {"call", "signature", "account"}:
        return False
    na = mail._na()
    for later in sent.get(e.contact.lower(), []):
        if later.at <= e.at or later.subject.startswith("["):
            continue
        thread = e.ref and e.ref in later.detail.split()
        if not thread and not na.street_in(later.subject, na.normalize_street(d.get("street"))):
            continue
        if e.kind == "offer" and not re.search(r"(?i)\b(?:offer|loi|proof of funds|pof)\b", later.subject):
            continue
        return True
    return False


def collect(now, messages=None, previous=()):
    """Return candidates plus positive completion evidence. Unknown markets fail closed."""
    deals = {key: dict(d, id=key) for key, d in deal_ledger.doc()["deals"].items()
             if isinstance(d, dict) and d.get("street") and not deal_ledger.admin_thread(d)}
    calls = calls_owed.doc().get("calls", {})
    escrows = {e.get("deal") or e["id"]: e for e in desk_state.read(emd_tracker.ledger_path(), {}).get("active_escrows", [])}
    history = defaultdict(list)
    sent = defaultdict(list)
    for row in evidence.sent_events():
        if row.at <= now:
            sent[row.contact].append(row)
    if messages is None:
        messages = evidence.inbox(deals)
    for key, event in evidence.mail_events(messages, deals, now):
        history[key].append(event)
    for key, event in evidence.sms_events(deals, now):
        history[key].append(event)
    for key, event in evidence.bookings(now):
        history[key].append(event)

    def done(key, event):
        return _complete(event, history[key], sent, deals.get(key, {}), calls.get(key, {}), escrows.get(key, {}))

    # Reconcile archived requests too. Missing inputs alone cannot prove completion.
    completed = set()
    for row in previous:
        data = json.loads(row["event"])
        data["at"] = stamp(data["at"])
        if done(row["deal_id"], Event(**data)):
            completed.add(row["task_key"])
    candidates = []
    places = buyer_targets.queue_places()
    statuses = mail._na().load_thread_status()
    for key, d in deals.items():
        if (d.get("stage") in buyer_targets.CLOSED or d.get("status") in buyer_targets.CLOSED
                or d.get("retail_firm") or d.get("no_wholesalers") or d.get("already_contracted")
                or d.get("cancelled_at") or d.get("retail") and not deal_ledger.best_buyer_number(d)):
            continue
        d = buyer_targets.with_place(d, places)
        escrow = escrows.get(key, {})
        if escrow.get("cancellation_sent_at"):
            continue
        if buyer_targets.signed(d, escrows):
            d["contract_executed"] = True
            history[key].extend(_closing(d, escrow, now))
            seller = []
        else:
            status = statuses.get(mail._na().normalize_street(d["street"]), {}).get("status")
            if (status in {"under_contract", "dead", "sold"} or (d.get("listing_intel") or {}).get("active") is False
                    or KILL.search(str(d.get("last_said") or ""))):
                continue
            seller = list(_seller(key, d, now, calls.get(key) or {}, sent))
        events = history[key]
        if not seller and not any(e.kind in {"signature", "title", "wire", "bid", "booking", "inquiry", "inspection"} for e in events):
            continue
        floor = deal_ledger._amount((d.get("facts") or {}).get("price_floor"))
        if floor and not seller:
            ladder = offer_ladder.compute(d)
            if ladder.buyer_max and floor > ladder.ceiling and max(
                    deal_ledger.best_buyer_number(d), deal_ledger._amount(d.get("buyer_price"))) <= floor:
                continue
        if buyer_first.metro_real_buyers(d) < 10:
            continue
        candidates.extend(seller)
        # The same reply may appear in the ledger and the inbox. Prefer the latest
        # evidence per buyer, retaining separate signature documents.
        seen = set()
        for e in sorted(events, key=lambda item: item.at, reverse=True):
            group = (e.kind, e.contact, e.subject, e.detail if e.kind == "bid" else "")
            if group in seen:
                continue
            seen.add(group)
            if action := _urgent(key, d, e, now):
                candidates.append(action)
    for e in history[""]:
        if action := _urgent("", {}, e, now):
            candidates.append(action)
    completed.update(a.key for a in candidates if done(a.deal_id, a.event))
    return candidates, completed


def _batches(actions, now):
    brief = []
    urgent = defaultdict(list)
    for a in actions:
        if a.event.kind in DAILY:
            brief.append(a)
        else:
            urgent[a.address or a.title].append(a)
    if brief:
        yield f"[CEO-ACTION] Today's Mandatory Steps ({now.astimezone(ET):%Y-%m-%d})", brief
    for label, group in urgent.items():
        yield f"[CEO-ACTION] URGENT: {label}", group


def _send(subject, body):
    na = mail._na()
    if not offer_letter.EMAIL.fullmatch(na.operator_alert_email()):
        raise ValueError("Missing operator address")
    na.mail_self(subject, body)


def _dispatch(db, now, *, dry_run, messages, send):
    local = now.astimezone(ET)
    slot = local.replace(minute=local.minute // 15 * 15, second=0, microsecond=0).isoformat()
    brief = local.hour == 8 and 30 <= local.minute < 45
    if not dry_run and db.execute("SELECT 1 FROM schedule WHERE name='tick' AND slot=?", (slot,)).fetchone():
        return []
    pending = {row["task_key"]: row for row in db.execute("SELECT * FROM tasks WHERE status!='DONE'")}
    due = {}
    candidates, completed = collect(now, messages, pending.values())
    for a in candidates:
        kind = a.event.kind
        db.execute("INSERT OR IGNORE INTO tasks(task_key,deal_id,status,due_at,kind,event) VALUES(?,?,?,?,?,?)",
                   (a.key, a.deal_id, "OPEN", (a.due or now).isoformat(), kind, json.dumps(asdict(a.event), default=str)))
        pending.pop(a.key, None)
        if a.key in completed:
            continue
        row = db.execute("SELECT * FROM tasks WHERE task_key=?", (a.key,)).fetchone()
        if row["status"] == "DONE" or (kind in DAILY and not (brief or dry_run)):
            continue
        if (last := stamp(row["last_sent_at"])) and now - last < timedelta(hours=24):
            continue
        due[a.key] = a
    db.executemany("UPDATE tasks SET status='INACTIVE' WHERE task_key=? AND status!='INACTIVE'", [(key,) for key in pending])
    db.executemany("UPDATE tasks SET status='DONE' WHERE task_key=?", [(key,) for key in completed])
    db.commit()
    previews = []
    for subject, group in _batches(sorted(due.values(), key=lambda a: (a.address, a.title, a.key)), now):
        body = "\n\n".join(a.render(i) for i, a in enumerate(group, 1))
        previews.append((subject, body))
        if dry_run:
            continue
        # Commit a reservation before SMTP. A timeout after DATA cannot create
        # a second copy on a concurrent timer tick or after a process restart.
        db.executemany("UPDATE tasks SET status='SENDING', last_sent_at=? WHERE task_key=?",
                       [(now.isoformat(), a.key) for a in group])
        db.commit()
        try:
            send(subject, body)
        except Exception as exc:
            if mail._na().classify_send_failure(exc) == "failed":
                db.executemany("UPDATE tasks SET status='OPEN', last_sent_at=NULL WHERE task_key=?", [(a.key,) for a in group])
                db.commit()
            raise
        db.executemany("UPDATE tasks SET status='SENT' WHERE task_key=?", [(a.key,) for a in group])
        db.commit()
    db.execute("INSERT OR REPLACE INTO schedule VALUES('tick', ?)", (slot,))
    return previews


def run(now=None, *, dry_run=True, messages=None, send=_send):
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    local = now.astimezone(ET)
    path = desk_state.directory() / DB
    if dry_run:
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            if path.exists():
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                    source.backup(db)
            db.executescript(SCHEMA)
            return _dispatch(db, now, dry_run=True, messages=messages, send=send)
    if not 8 * 60 <= local.hour * 60 + local.minute <= 20 * 60:
        return []
    with desk_state.lock(path.with_suffix(".lock"), blocking=False) as acquired:
        if not acquired:
            return []
        with desk_state.database(DB, SCHEMA) as db:
            return _dispatch(db, now, dry_run=False, messages=messages, send=send)


def scheduled(now):
    from scripts.autonomy_hooks import run_ceo_actions
    run_ceo_actions(now)


RUNNER_HOOKS = {"ceo_actions": scheduled}


def main(argv=None):
    from core.config import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Preview pending mail without a clock restriction or state changes")
    mode.add_argument("--run", action="store_true", help="Process the current Eastern time slot")
    args = parser.parse_args(argv)
    for subject, body in run(dry_run=args.dry_run):
        if args.dry_run:
            print(f"Subject: {subject}\n\n{body}\n")


if __name__ == "__main__":
    main()
