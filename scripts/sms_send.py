#!/usr/bin/env python3
"""v6.0 item 15: the operator's one-line text correction through Telnyx, with every gate applied.

    python scripts/sms_send.py --to 5555550123 --body "Correction: the walkthrough is Thursday, not Wednesday." [--deal ID] [--dry-run]

Gates, in order: a valid, non-toll-free number; the global stop lists (internal, Daniel's Law, Telnyx opt-outs); the National DNC hold
for a listing agent's cell (not for a reply: they texted us in 30 days, never opted out, not on the DNC table); copy (length / two segments, no em-dash or boilerplate, no claimed funds, partner, license or letter, no
in-person meeting, no booked walkthrough that isn't in state); with --deal: the state send gate and the v5.9 self-audit (no number above
the ceiling or one they turned down). Then the program's own sending path: consent (a recorded opt-in or SMS_DIRECT_B2B), the brand cap,
the 0.25-per-second throttle, the carrier brake and the recipient's quiet hours. Prints one line: SENT / REFUSED <reason>.
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _digits(phone: str) -> str:
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return d[-10:] if len(d) in (10, 11) and (len(d) == 10 or d.startswith("1")) else ""


REPLY_WINDOW_DAYS = 30


def written_invitation(ten: str, state_dir=None) -> bool:
    """v7.0f (2026-12-11): the agent asked us IN WRITING to text this number (an e-mail "text me at ...", recorded by
    routine_replies.record_sms_consent with consent_source "email_request:<message id>", sms_permitted, not on the do-not-contact
    table). An invited text is a reply, not cold outreach, so the National DNC hold does not apply. Unreadable = False (fail closed)."""
    from engine import sms_transport
    try:
        with sms_transport.db(state_dir) as con:
            rows = con.execute("SELECT phone, consent_source FROM consent WHERE sms_permitted=1").fetchall()
    except Exception:
        return False
    return any(_digits(p) == ten and str(src or "").startswith("email_request:") for p, src in rows)


def replying_to_inbound(ten: str, now: datetime, state_dir=None) -> bool:
    """v6.7 (operator yes, 2026-12-10): True when this text answers a live conversation: the number texted us in the last 30 days,
    never sent STOP or any opt-out, and is not on the gateway's do-not-contact table. Only then does the National DNC hold (a
    cold-outreach rule, like the transport's cold-only scrub) not apply; the text still leaves from the number they texted
    (sticky sender). An unreadable ledger keeps the hold (fail closed)."""
    from datetime import timedelta
    from engine import sms_transport
    from engine.sms_gateway import classify_inbound_text
    if not ten:
        return False
    try:
        with sms_transport.db(state_dir) as con:
            rows = con.execute("SELECT from_phone, text, received_at FROM inbound").fetchall()
            dnc = [r[0] for r in con.execute("SELECT phone FROM dnc").fetchall()]
    except Exception:
        return False
    if any(_digits(p) == ten for p in dnc):
        return False
    if written_invitation(ten, state_dir) and not any(_digits(frm) == ten and classify_inbound_text(str(text or "")) == "stop"
                                                      for frm, text, _ in rows):
        return True
    cutoff = now - timedelta(days=REPLY_WINDOW_DAYS)
    recent = False
    for frm, text, at in rows:
        if _digits(frm) != ten:
            continue
        if classify_inbound_text(str(text or "")) == "stop":
            return False
        try:
            when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
        except ValueError:
            continue
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        recent = recent or cutoff <= when <= now
    return recent


def _registry() -> list[dict]:
    try:
        from engine import anthropic_dispo_brain
        return list(anthropic_dispo_brain.registry())
    except Exception:                                                 # noqa: BLE001 - an unreadable registry: the deal's own buyer list decides
        return []


def check(phone: str, body: str, *, deal: dict | None = None, now: datetime | None = None, state_dir=None, side: str = "auto") -> str:
    """The reason this text may not go; "" = it may."""
    from engine import free_lead_sourcing as sourcing, national_dnc, offer_ladder, outreach_policy, sms_copy, text_rules
    from engine.human_copy import sanitize_greeting
    now = now or datetime.now(timezone.utc)
    ten = _digits(phone)
    if not ten:
        return "not a 10-digit US number"
    if sourcing.sms_toll_free(ten):
        return "toll-free number"
    _emails, stopped = sourcing._stop_lists()
    if ten in stopped:
        return "on the global stop list"
    body = sanitize_greeting(" ".join(str(body or "").split()))
    length = sms_copy.gsm_length(body)
    if not body or length is None or sms_copy.segments(body) > 2:
        return "empty, non-GSM characters or longer than two segments"
    if outreach_policy.copy_error(body) or "—" in body:
        return "prohibited copy (em-dash, boilerplate, link or stock phrase)"
    if offer_ladder.FUNDS_CLAIM.search(body):
        return "claims funds, a funding partner or a letter we don't have"
    if text_rules.in_person_match(body):
        return "proposes an in-person meeting or the operator attending"
    if text_rules.BOOKED_CLAIM.search(body) and not text_rules.walk_booked(deal, now):
        return "says a walkthrough is booked but none is in state"
    if deal:
        # v7.3: a text to a BUYER on this deal (Hamilton: $103K to the assignee on a $95K contract) is checked against our contract price,
        # never against the seller-side ceiling
        buyer = side == "buyer" or side == "auto" and offer_ladder.buyer_side(deal, ten, registry=_registry())
        if buyer:
            if not outreach_policy.seller_allowed(deal.get("state"), now, attorney_cleared=deal.get("attorney_cleared") is True):
                return f"state gate: {deal.get('state') or 'unknown state'}"
            if problems := offer_ladder.buyer_audit(body, deal=deal):
                return "buyer audit: " + problems[0]
            return ""
        if (deal.get("agent_phone") and _digits(deal.get("agent_phone")) == ten and national_dnc.SCRUB
                and national_dnc.status(ten, now) != "clear" and not replying_to_inbound(ten, now, state_dir)):
            return "listing agent's cell is not cleared by fresh National DNC data"
        if not outreach_policy.seller_allowed(deal.get("state"), now, attorney_cleared=deal.get("attorney_cleared") is True):
            return f"state gate: {deal.get('state') or 'unknown state'}"
        if problems := offer_ladder.self_audit(body, deal=deal, ack_check=False, record=False):
            return "self-audit: " + problems[0]
    elif offer_ladder.stated_prices(body):
        return "a price needs --deal (the ceiling and the numbers they turned down are checked against it)"
    return ""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--to", required=True)
    ap.add_argument("--body", required=True)
    ap.add_argument("--deal", default="", help="the deal id (deal_ledger) this text is about")
    ap.add_argument("--tz", default="", help="the recipient's IANA time zone (default: the deal's state, else Eastern)")
    ap.add_argument("--correction", action="store_true",
                    help="corrects a false statement we sent: one per person per 7 days past the cadence rules; every other gate applies")
    ap.add_argument("--side", choices=("auto", "buyer", "seller"), default="auto",
                    help="who the text goes to: auto = a buyer on the deal (or in the buyer registry) gets the buyer-side price check")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()
    from engine import deal_ledger, outreach_policy, sms_transport
    from engine.human_copy import sanitize_greeting
    from engine.sms_gateway import SMSGateway, normalize_phone
    now = datetime.now(timezone.utc)
    deal = deal_ledger.doc()["deals"].get(a.deal) if a.deal else None
    if a.deal and deal is None:
        print("REFUSED no deal with that id")
        return 2
    body = sanitize_greeting(" ".join(a.body.split()))
    if why := check(a.to, body, deal=deal, now=now, side=a.side):
        print("REFUSED " + why)
        return 1
    zone = a.tz or str(outreach_policy.zone_for(deal or {}) or "America/New_York")
    if a.dry_run:
        print(f"OK (dry run): would send {len(body)} characters to ...{_digits(a.to)[-4:]} at {zone}")
        return 0
    import dataclasses
    gateway = SMSGateway.from_env()
    gateway.config = dataclasses.replace(gateway.config, state_dir=sms_transport.root())   # the program's own ledger and number pool
    gateway.ledger = type(gateway.ledger)(Path(gateway.config.state_dir) / "sms_compliance.db")
    phone = normalize_phone(a.to)
    key = ("correction-" if a.correction else "op-") + hashlib.sha256(f"{phone}|{body}".encode()).hexdigest()[:24]
    status, number = sms_transport.send_operator_text(gateway, phone, body, key, now, zone)
    ok = status in {"sent", "queued", "accepted", "sending", "delivered"}
    print(("SENT " if ok else "REFUSED ") + status + (f" from ...{str(number)[-4:]}" if number else ""))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
