"""v6.6 Part C: a text thread is never left undrafted.

Chat 1 (v6.2c-4) already sends the first price-free template that passes every gate (text_rules.fallback_texts) when every drafted text
was refused. This module adds the PERSON-AWARE rungs tried after those, built from the one conversation memory (engine/conversation.py):

    1. they named a price      -> a plain acknowledgment text, and a priced draft (the offer ladder's next rung) to the operator as
                                  [APPROVE-REPLY] (a number is never texted by itself from here)
    2. a fact still missing     -> the one question still worth asking (conversation.next_step: never a slot they answered, never a third ask)
    3. nothing left to ask      -> "running my numbers, will text you back here"

Every rung goes through the same rejection gates in sms_negotiator._choose (length, grounding, self-audit, re-ask, in-person, ...) and then
the gateway's reservation gates (DNC, sticky number, conversation.may_send). `python -m engine.sms_safe --resolve-stuck [--dry-run]` re-opens
every unanswered inbound text of the last 7 days so the worker drafts it again with the ladder.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from engine import conversation

LOGGER = logging.getLogger(__name__)
UTC = timezone.utc
ENABLED = True
AUTO_PRICED = True     # v6.8c (operator 2026-12-10: "you take all the decisions, send all offers"): the ladder's next rung goes out by itself

PRICE_ACK = "Thanks, I have the seller's number. I'm checking it against my repair estimate and will get back to you here shortly."
WRAP_UP = "Thanks, that helps. I'm running my numbers now and will text you back here."
_SMS_STEP = {                                     # conversation.NEXT_QUESTIONS, shortened for a text
    "Is it vacant or tenant-occupied right now?": "Is it vacant or tenant-occupied right now?",
    "Do you know the rough ages of the roof, furnace and water heater?": "Do you know the rough ages of the roof, furnace and water heater?",
    "Could the seller send a short recorded phone video of each room?": "Could the seller send a short recorded phone video of each room?",
    "What would the seller need to net on an as-is cash close?": "What would the seller need to net on an as-is cash close?",
    "What's driving the sale, and what timeline does the seller have in mind?": "What's driving the sale, and what's the seller's timeline?",
    ("Is there anything the listing doesn't show, like the age of the roof, furnace or water heater, or any foundation, plumbing or "
     "electrical issues?"): "Anything the listing doesn't show, like roof, furnace or water heater age, or foundation issues?",
}


def _street(deal: dict[str, Any]) -> str:
    return str(deal.get("street") or deal.get("address") or "")


def _phone(deal: dict[str, Any]) -> str:
    return str(deal.get("agent_phone") or deal.get("sms_seller_number") or "")


def priced_text(deal: dict[str, Any] | None) -> tuple[str, int]:
    """The ladder's next rung as a non-binding text, after the self-audit (never above the ceiling, never a number they turned down).
    ("", 0) when no rung is left or the audit refuses it."""
    from engine import offer_ladder
    try:
        rung = offer_ladder.next_rung(deal or {})
    except Exception:                                                     # noqa: BLE001 - no ceiling = no number
        rung = None
    if not rung:
        return "", 0
    text = (f"Thanks for the number. My non-binding as-is cash offer is ${int(rung):,}, subject to a written agreement and inspection. "
            "Would the seller consider it?")
    if offer_ladder.self_audit(text, deal=deal or {}, price_check=True, ack_check=False):
        return "", 0
    return text, int(rung)


def priced_draft(deal: dict[str, Any], inbound: str, now: datetime) -> str:
    """[APPROVE-REPLY] with the ladder's next rung for a text that named a price. '' when no rung is left (or no ceiling): then nothing priced."""
    from engine import offer_ladder
    try:
        rung = offer_ladder.next_rung(deal)
    except Exception:                                                     # noqa: BLE001 - no ceiling = no number
        rung = None
    if not rung:
        return ""
    text = (f"Thanks for the number. My non-binding as-is cash offer is ${int(rung):,}, subject to a written agreement and inspection. "
            "Would the seller consider it?")
    if offer_ladder.self_audit(text, deal=deal, price_check=True, ack_check=False):
        return ""
    phone = _phone(deal)
    body = (f"{_street(deal) or 'a text thread'}: they named a number by text. The safe acknowledgment went out (no number).\n\n"
            f"Their message:\n{inbound[:600]}\n\nPriced draft at the offer ladder's next rung (never above the ceiling):\n{text}\n\n"
            f'Send it with every gate applied:\npython scripts/sms_send.py --to {phone or "<their number>"} --body "{text}"')
    try:
        from engine import desk_alerts
        desk_alerts.emit("APPROVE-REPLY", f"{_street(deal) or phone} text {now.astimezone(UTC):%Y%m%d}", body)
    except Exception:                                                     # noqa: BLE001 - an alert never stops the brain
        LOGGER.warning("sms_safe: priced draft alert failed")
    return text


def ladder(deal: dict[str, Any] | None, inbound: str, now: datetime) -> list[str]:
    """The person-aware texts, in order (see the module docstring). Side effect: a priced draft to the operator when they named a price."""
    if not ENABLED:
        return []
    deal = deal or {}
    out: list[str] = []
    if conversation.dollar_amounts(inbound or ""):
        auto = priced_text(deal)[0] if AUTO_PRICED else ""
        if auto:
            out.append(auto)                                              # v6.8c: the number goes out itself (self-audited, at or under the ceiling)
        else:
            priced_draft(deal, inbound, now)
            out.append(PRICE_ACK)
    known = {slot for slot, keys in conversation.FACT_KEYS.items() if any((deal.get("facts") or {}).get(k) for k in keys)}
    from engine import listing_media                                     # v6.7: no photo / video ask when the listing shows photos
    step = conversation.next_step(_phone(deal), _street(deal), now, known=known,
                                  photos_online=listing_media.for_street(_street(deal), str(deal.get("state") or ""), deal))
    if step:
        out.append(f"Thanks. {_SMS_STEP.get(step, step)}")
    out.append(WRAP_UP)
    return list(dict.fromkeys(out))


def resolve_stuck(now: datetime | None = None, *, dry_run: bool = False, days: int = 7, ledger: Any = None) -> dict[str, Any]:
    """Every inbound text of the last `days` days with no text of ours after it (not STOP / START, not a binding request): re-opened so the
    worker drafts it again (the ladder now always finds an answer). Phones print as their last 4 digits."""
    from engine import deal_ledger, sms_gateway, sms_transport
    now = (now or datetime.now(UTC)).astimezone(UTC)
    ledger = ledger or sms_transport.ledger()
    rows = ledger.stuck_threads(now, min_age=timedelta(minutes=15), max_age=timedelta(days=days))
    picked = [r for r in rows if sms_gateway.classify_inbound_text(r["text"]) not in {"stop", "start"}
              and not deal_ledger.binding_request(r["text"] or "")]
    reopened = 0
    if not dry_run:
        reopened = sum(1 for r in picked if ledger.reopen_handoff(r["provider"], r["event_id"]))
        conversation.note("sms_stuck_resolved", reopened, now)
    return {"stuck": len(picked), "reopened": reopened, "dry_run": dry_run,
            "threads": [f"...{re.sub(r'[^0-9]', '', str(r['from_phone']))[-4:]} {str(r['received_at'])[:16]}" for r in picked]}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--resolve-stuck", action="store_true", help="re-open every unanswered inbound text of the last 7 days")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not args.resolve_stuck:
        ap.print_help()
        return 2
    print(json.dumps(resolve_stuck(dry_run=args.dry_run, days=args.days), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
