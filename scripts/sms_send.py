#!/usr/bin/env python3
"""v6.0 item 15: the operator's one-line text correction through Telnyx, with every gate applied.

    python scripts/sms_send.py --to 5555550123 --body "Correction: the walkthrough is Thursday, not Wednesday." [--deal ID] [--dry-run]

Gates, in order: a valid, non-toll-free number; the global stop lists (internal, Daniel's Law, Telnyx opt-outs); the National DNC hold
for a listing agent's cell; copy (length / two segments, no em-dash or boilerplate, no claimed funds, partner, license or letter, no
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


def check(phone: str, body: str, *, deal: dict | None = None, now: datetime | None = None) -> str:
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
    if text_rules.IN_PERSON.search(body):
        return "proposes an in-person meeting or the operator attending"
    if text_rules.BOOKED_CLAIM.search(body) and not text_rules.walk_booked(deal, now):
        return "says a walkthrough is booked but none is in state"
    if deal:
        if (deal.get("agent_phone") and _digits(deal.get("agent_phone")) == ten and national_dnc.SCRUB
                and national_dnc.status(ten, now) != "clear"):
            return "listing agent's cell is not cleared by fresh National DNC data"
        if not outreach_policy.seller_allowed(deal.get("state"), now, attorney_cleared=deal.get("attorney_cleared") is True):
            return f"state gate: {deal.get('state') or 'unknown state'}"
        if problems := offer_ladder.self_audit(body, deal=deal, ack_check=False):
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
    if why := check(a.to, body, deal=deal, now=now):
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
    key = "op-" + hashlib.sha256(f"{phone}|{body}".encode()).hexdigest()[:24]
    status, number = sms_transport.send_operator_text(gateway, phone, body, key, now, zone)
    ok = status in {"sent", "queued", "accepted", "sending", "delivered"}
    print(("SENT " if ok else "REFUSED ") + status + (f" from ...{str(number)[-4:]}" if number else ""))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
