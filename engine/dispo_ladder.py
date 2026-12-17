"""v6.9: contract-to-assignment rescue: a deadline-aware buyer price ladder, a [DEAL-AT-RISK] alarm, and the free comps backfill.

Why (2026-12-11 audit): wholesale contracts mostly die in the inspection window because no buyer commits in time (practitioner sources put
fallout near 40%). Our dispo side priced every deal once (deal["buyer_price"]) and never moved it as the deadline came closer, and nothing
told the operator early that a contract was about to lapse with no buyer (a live Ohio contract in December: pitched once at contract + $10K, about a week of inspection left, no committed buyer).

1. Buyer price ladder (pure: `price_for`). Between the starting buyer price (contract + START_FEE, or the buyer price already set) and the
   floor (contract + FEE_FLOOR, never less than the contract plus our $5K floor), by business days left in the inspection period:
       >= 7 days  start
       5-6 days   start - 1/3 of the room
       3-4 days   start - 2/3 of the room
       <= 2 days  the floor
   The price only ever goes down (a buyer who saw a lower number never sees a higher one), rounded down to $500, never below the floor.
2. Price-update note: when the price steps down, every buyer who already confirmed non-circumvention on this deal ("Confirmed") and has not
   committed or withdrawn gets one plain note with the new number and the deadline (staged as a deal action; the sender's desk dispatch sends
   it through every existing gate). Never to a buyer who has not confirmed (no street or price before "Confirmed"), never in a buy-box-only
   or no-marketing state (MI / AL / PA / blocked).
3. [DEAL-AT-RISK]: at <= ALARM_DAYS business days left with no committed buyer: one alert per step with the numbers, who was contacted, who
   confirmed, and the exact choices (call list; the renegotiation is a DRAFT the operator sends; the cancellation runs through emd_tracker).
   It also opens a P1 buyer blitz for the deal's ZIP (engine/priority_directives) so sourcing and buyer notes go first.
4. Comps backfill: a warm deal (seller side replied in the last 7 days, a live stage, or under contract) whose ceiling is only an ask-share
   guess (engine/ceiling_evidence) gets the free comps-only underwrite (engine/written_offer.start, reason "backfill": no alert), at most
   BACKFILL_PER_RUN a run, so the guess is replaced by sold comps before a number goes out.

Nothing here signs, sends a contract, cancels a contract, or touches the seller-side number.
"""
from __future__ import annotations

import re

import logging
import math
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from engine import deal_ledger, desk_state

LOGGER = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
ENABLED = True                          # tests written before v6.9 pin it off (tests/conftest.py `_pre_v69_defaults`)
START_FEE = 10_000
FEE_FLOOR = deal_ledger.FEE_FLOOR       # $1,000 since v7.1: the least an assignment leaves us
ROUND = 500
ALARM_DAYS = 5
DEFAULT_INSPECTION_DAYS = 10
BACKFILL_PER_RUN = 3
WARM_DAYS = 7
CLOSED = {"DEAD", "ASSIGNED_CLOSED"}
LIVE = {"FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "BUYER_MATCHED", "WALKTHROUGH_BOOKED", "UNDER_CONTRACT", "CONDITION_KNOWN"}


def _amount(value: Any) -> float:
    return deal_ledger._amount(value)


def _when(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    if stamp and stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ET)
    return stamp


def under_contract(deal: dict[str, Any]) -> bool:
    return deal.get("stage") not in CLOSED and (deal.get("stage") == "UNDER_CONTRACT" or bool(deal.get("accepted_at")))


def contract_price(deal: dict[str, Any]) -> int:
    """Our seller-side contract price: the recorded contract / accepted price, else the seller's floor we accepted, else our last number."""
    for value in (deal.get("contract_price"), deal.get("accepted_price"), (deal.get("facts") or {}).get("contract_price")):
        if _amount(value) > 0:
            return int(_amount(value))
    if deal.get("accepted_at") or deal.get("stage") == "UNDER_CONTRACT":
        floor = _amount((deal.get("facts") or {}).get("price_floor"))
        offers = deal_ledger.offers_made(deal)
        if floor > 0:
            return int(floor)
        if offers:
            return int(max(offers))
    return 0


def _is_business_day(d: date) -> bool:
    try:
        from engine import emd_tracker
        return emd_tracker.is_business_day(d)
    except Exception:                                                # noqa: BLE001 - weekends only when the holiday calendar is unreadable
        return d.weekday() < 5


def business_days_between(start: date, end: date) -> int:
    n, d = 0, start
    while d < end:
        d += timedelta(days=1)
        n += _is_business_day(d)
    return n


def deadline(key: str, deal: dict[str, Any]) -> datetime | None:
    """The inspection deadline: the escrow on file (emd_tracker), else deal["inspection_deadline"], else accepted_at + 10 business days."""
    try:
        from engine import emd_tracker
        for e in emd_tracker.load().get("active_escrows", []):
            if str(e.get("deal") or e.get("id")) == key and e.get("effective_date"):
                return emd_tracker.deadlines(e["effective_date"], emd_tracker.inspection_days(e))["end"]
    except Exception:                                                # noqa: BLE001
        LOGGER.debug("dispo ladder: escrow ledger unreadable")
    if stamp := _when(deal.get("inspection_deadline")):
        return stamp
    if accepted := _when(deal.get("accepted_at")):
        d, n = accepted.astimezone(ET).date(), int(deal.get("inspection_days") or DEFAULT_INSPECTION_DAYS)
        while n > 0:
            d += timedelta(days=1)
            n -= _is_business_day(d)
        return datetime.combine(d, datetime.min.time(), ET).replace(hour=17)
    return None


def days_left(key: str, deal: dict[str, Any], now: datetime) -> int | None:
    end = deadline(key, deal)
    if end is None:
        return None
    if now >= end:
        return 0
    return business_days_between(now.astimezone(ET).date(), end.astimezone(ET).date())


def floor_to(value: float) -> int:
    return int(math.floor(value / ROUND) * ROUND)


def price_for(start: int, floor: int, days: int | None) -> int:
    """The buyer price for this many business days left (see the module docstring). Pure."""
    start, floor = int(start), int(floor)
    if start <= floor:
        return floor
    if days is None or days >= 7:
        return start
    room = start - floor
    if days >= 5:
        value = start - room / 3
    elif days >= 3:
        value = start - 2 * room / 3
    else:
        value = floor
    return max(floor, floor_to(value))


def confirmed_buyers(deal: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [(who, b) for who, b in (deal.get("buyers") or {}).items()
            if isinstance(b, dict) and b.get("anti_circumvention_confirmed") and not b.get("withdrawn") and not _amount(b.get("committed_price"))]


def unique_confirmed(deal: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """v8.2.2 (Dec 17 [DEAL-AT-RISK] listed one buyer three times: e-mail row, phone row, company row): one entry per person / company,
    by company key, any shared e-mail / phone, or the same person's name."""
    from engine import deal_routing
    out: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for who, b in confirmed_buyers(deal):
        row = {**b, "contact": who}
        keys = {deal_routing.buyer_key(row)} | deal_routing.contacts(row)
        name = re.sub(r"[^a-z]", "", str(b.get("name") or "").lower())
        if len(name) >= 4:
            keys.add("nm:" + name)
        keys.discard("")
        if keys & seen:
            seen |= keys
            continue
        seen |= keys
        out.append((who, b))
    return out


def committed(deal: dict[str, Any]) -> bool:
    return bool(deal_ledger.best_buyer_number(deal))


def _marketing(deal: dict[str, Any]) -> str:
    try:
        from engine import buyer_shortlist
        return buyer_shortlist.marketing(deal)
    except Exception:                                                # noqa: BLE001 - an unreadable gate markets nothing
        return "none"


def update_body(deal: dict[str, Any], name: Any, price: int, end: datetime | None) -> str:
    first = str(name or "").strip().split(" ")[0] if name else ""
    from engine import human_copy
    greet = f"Hi {first}," if first and not human_copy.greeting_problem(f"Hi {first},") else "Hi there,"
    when = f" My inspection window closes {end.astimezone(ET):%A %b %-d}, so I need to lock a buyer before then." if end else ""
    return (f"{greet}\n\nPrice update on {deal.get('street')}: it's now ${price:,} as-is.{when} "
            f"If it works for you, reply \"I'm in at ${price:,}\" and I'll send the assignment for your review.")


def at_risk_body(key: str, deal: dict[str, Any], *, contract: int, price: int, days: int, end: datetime | None) -> str:
    try:
        from engine import buyer_first
        cov = buyer_first.coverage(key, deal, datetime.now(timezone.utc))
    except Exception:                                                # noqa: BLE001
        cov = {}
    confirmed = unique_confirmed(deal)
    names = ", ".join(dict.fromkeys(str(b.get("name") or who) for who, b in confirmed[:6])) or "none yet"
    label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or key
    lines = [
        f"{label}: {days} business day(s) left in the inspection period"
        + (f" (ends {end.astimezone(ET):%a %b %-d, %-I %p} ET)" if end else "") + " and no buyer has committed a number.",
        "",
        f"Contract ${contract:,}. Buyer price now ${price:,} (fee ${price - contract:,}); it steps down automatically toward "
        f"${contract + FEE_FLOOR:,} as the deadline gets closer, and confirmed buyers get the new number by e-mail.",
        f"Buyers: {cov.get('real', '?')} real on the shortlist, {cov.get('contacted', '?')} contacted, {cov.get('replied', '?')} replied; "
        f"confirmed (have the address): {names}.",
        "",
        "Your choices, in order:",
        "1. Call the confirmed buyers above and the top 3 on the shortlist today; ask for a yes / no at the current number.",
        "2. If nobody commits by 2 business days out: ask the seller side for a price reduction backed by the inspection findings "
        "(draft it by hand; nothing is sent automatically), or",
        "3. Cancel inside the inspection period for the full EMD refund (emd_tracker stages the notice; it never goes out after the deadline).",
        "A P1 buyer blitz for this ZIP is open, so buyer sourcing and buyer notes go first until a buyer commits.",
    ]
    return "\n".join(lines)


def _blitz(deal: dict[str, Any], now: datetime) -> None:
    zipcode = str(deal.get("zip") or "")[:5]
    if not zipcode:
        return
    try:
        from engine import priority_directives
        market = ", ".join(str(deal.get(k)) for k in ("city", "state") if deal.get(k))
        priority_directives.upsert(zipcode, market, reason=f"deal at risk: {deal.get('street')}", now=now)
    except Exception:                                                # noqa: BLE001 - the alert still goes
        LOGGER.warning("dispo ladder: blitz directive failed for %s", zipcode)


def ladder_pass(now: datetime, *, send: bool = True) -> dict[str, int]:
    out = {"under_contract": 0, "stepped": 0, "updates_staged": 0, "at_risk": 0}
    deals = deal_ledger.doc()["deals"]
    for key, deal in list(deals.items()):
        if not under_contract(deal) or committed(deal):
            continue
        if deal_ledger.pinned_buyer_price(deal):                       # v8.2: a pinned buyer price never steps
            continue
        contract = contract_price(deal)
        if contract <= 0:
            continue
        out["under_contract"] += 1
        days = days_left(key, deal, now)
        end = deadline(key, deal)
        state = deal.get("dispo_ladder") or {}
        start = int(_amount(state.get("start")) or _amount(deal.get("buyer_price")) or contract + START_FEE)
        floor = contract + FEE_FLOOR
        start = max(start, floor)
        current = int(_amount(state.get("price")) or start)
        target = min(current, price_for(start, floor, days))
        stepped = target < current
        if stepped or not state:
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                row = doc["deals"].get(key)
                if row is None:
                    continue
                row.setdefault("id", key)
                row["dispo_ladder"] = {"start": start, "floor": floor, "price": target, "days_left": days, "at": now.isoformat()}
                row["buyer_price"] = target
                if stepped and _marketing(row) == "allowed":
                    sent_to: set[str] = set()
                    for who, b in confirmed_buyers(row):
                        if "@" not in str(who) and not b.get("email"):
                            continue
                        to = str(b.get("email") or who)
                        if to.strip().lower() in sent_to:           # v8.2.2: one price update per address
                            continue
                        sent_to.add(to.strip().lower())
                        deal_ledger.enqueue(row, "price_update", to, update_body(row, b.get("name"), target, end), f"dispo:{target}", lane=-1)
                        out["updates_staged"] += 1
            out["stepped"] += int(stepped)
        if days is not None and days <= ALARM_DAYS and send:
            step = f"{days}:{target}"
            if deal.get("at_risk_step") == step:
                continue
            from engine import desk_alerts
            label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or key
            desk_alerts.emit("DEAL-AT-RISK", f"{label}: {days} business days left, no buyer committed"[:140],
                             at_risk_body(key, deal, contract=contract, price=target, days=days, end=end))
            _blitz(deal, now)
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                if row := doc["deals"].get(key):
                    row["at_risk_step"] = step
            out["at_risk"] += 1
    return out


def warm(deal: dict[str, Any], now: datetime) -> bool:
    if deal.get("stage") in CLOSED:
        return False
    if under_contract(deal) or deal.get("stage") in LIVE:
        return True
    last = _when(deal.get("last_seller_at"))
    return bool(last and now - last <= timedelta(days=WARM_DAYS))


def backfill_pass(now: datetime, *, limit: int | None = None) -> int:
    """Start the free comps-only underwrite for warm deals whose ceiling is only an ask-share guess. -> jobs started."""
    from engine import ceiling_evidence, written_offer
    started = 0
    cap = BACKFILL_PER_RUN if limit is None else limit
    for key, deal in deal_ledger.doc()["deals"].items():
        if started >= cap:
            break
        if not warm(deal, now) or not ceiling_evidence.weak(deal):
            continue
        try:
            if written_offer.start({**deal, "id": deal.get("id") or key}, now, reason="backfill"):
                started += 1
        except Exception:                                            # noqa: BLE001 - one deal never stops the pass
            LOGGER.warning("comps backfill failed to start for %s", key)
    return started


def tick(now: datetime | None = None, *, send: bool = True) -> dict[str, int]:
    if not ENABLED or os.environ.get("DISPO_LADDER", "on").lower() == "off":
        return {}
    now = now or datetime.now(timezone.utc)
    out: dict[str, int] = {}
    try:
        out.update(ladder_pass(now, send=send))
    except Exception:                                                # noqa: BLE001 - each part is isolated
        LOGGER.warning("dispo ladder pass failed", exc_info=True)
    try:
        out["backfill_started"] = backfill_pass(now)
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("comps backfill pass failed", exc_info=True)
    return out


RUNNER_HOOKS = {"dispo_ladder": tick}


def status(now: datetime | None = None) -> list[dict[str, Any]]:
    now = now or datetime.now(timezone.utc)
    rows = []
    for key, deal in deal_ledger.doc()["deals"].items():
        if not under_contract(deal):
            continue
        contract = contract_price(deal)
        rows.append({"deal": key, "street": deal.get("street"), "contract": contract, "days_left": days_left(key, deal, now),
                     "buyer_price": (deal.get("dispo_ladder") or {}).get("price") or deal.get("buyer_price"), "committed": committed(deal),
                     "confirmed": len(confirmed_buyers(deal))})
    return rows


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    parser = argparse.ArgumentParser(description="Deadline-aware buyer price ladder + deal-at-risk alarm (v6.9)")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--run", action="store_true", help="one pass now (stages price updates, sends the alarm)")
    parser.add_argument("--dry-run", action="store_true", help="with --run: no [DEAL-AT-RISK] e-mail (price steps are still recorded)")
    args = parser.parse_args(argv)
    if args.run:
        print(json.dumps(tick(send=not args.dry_run)))
    else:
        print(json.dumps(status(), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
