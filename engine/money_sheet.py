"""v5.6 item 20: the daily money call sheet, 8:15 AM ET, to the operator's own inbox (and the same list on /desk).

Every warm thread (a seller or listing agent who wrote back by e-mail, text or Google Voice in the last WARM_DAYS) ranked by
(our ceiling - the seller's floor) x the odds of the stage it is in, with the agent's name and phone, the house, the last thing they said and one
spoken line for the call. Phones are printed in full only in this self-mail; /desk shows the last four digits. Calls stay human: nothing here is
sent to a counterparty.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from engine import deal_ledger

ET = ZoneInfo("America/New_York")
WARM_DAYS = 21
TAG = "[MONEY-SHEET]"
STAGE_ODDS = {"INQUIRY": 0.05, "CONDITION_KNOWN": 0.10, "FLOOR_CONFIRMED": 0.25, "WALKTHROUGH_OPEN": 0.35, "BUYER_MATCHED": 0.50,
              "WALKTHROUGH_BOOKED": 0.60, "UNDER_CONTRACT": 0.80}


def _ts(value) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def money(value: float) -> str:
    return f"${int(value):,}"


admin_thread = deal_ledger.admin_thread        # v7.2: kept here too (the money sheet was the first reader)
contracted = deal_ledger.contracted


def greeting_name(name) -> str:
    """The spoken first name, never an article or a team word (Dec 11 #8 "The Young Team" -> "Hi The")."""
    words = str(name or "").replace(",", " ").split()
    first = words[0] if words else ""
    if not first or first.casefold() in {"the", "team", "group", "office"} or (words and words[-1].casefold() in {"team", "group", "office"}):
        return "there"
    return first


def script(deal: dict) -> str:
    """One spoken line for this call."""
    first = greeting_name(deal.get("agent_name"))
    street = str(deal.get("street") or "the house")
    hello = f'"Hi {first}, Maharsh Khatri about {street}.'
    floor = int(deal_ledger._amount((deal.get("facts") or {}).get("price_floor") or deal.get("seller_floor")))
    ceiling = int(deal_ledger.ceiling(deal) or 0)
    if deal.get("competing_offer_at"):
        return f'{hello} What does the seller need to see to pick ours, and what\'s the deadline?"'
    if deal.get("short_sale") and not deal.get("short_sale_approval"):
        return f'{hello} What\'s the lowest number the lender has approved?"'
    if floor and ceiling and floor <= ceiling:
        return f'{hello} I can do {money(floor)} cash as-is with a 14-21 day close. Can we lock it in today?"'
    if floor:
        return f'{hello} Is the seller still at {money(floor)}, or is there any room for an as-is cash close?"'
    return f'{hello} What does the seller need to net on an as-is cash close?"'


def rows(now: datetime, doc: dict | None = None) -> list[dict]:
    """Warm threads ranked by (ceiling - seller floor) x stage odds; a thread with no floor yet ranks by its stage odds alone, after them."""
    deals = (doc or deal_ledger.doc()).get("deals") or {}
    since = now.astimezone(timezone.utc) - timedelta(days=WARM_DAYS)
    out = []
    for deal in deals.values():
        stage = deal.get("stage") or "INQUIRY"
        last = _ts(deal.get("last_seller_at"))
        if stage in ("DEAD", "ASSIGNED_CLOSED") or not last or last < since or deal.get("sms_suppressed_at"):
            continue
        if admin_thread(deal) or contracted(deal) or deal.get("no_wholesalers"):
            continue
        if deal.get("emd_hold") or deal.get("buyer_pitch_hold"):
            continue                    # 2026-12-12: 12375 E Outer Dr ranked #1 "lock $80,000" while on hold (no deposit until a buyer confirms)
        floor = int(deal_ledger._amount((deal.get("facts") or {}).get("price_floor") or deal.get("seller_floor")))
        ceiling = int(deal_ledger.ceiling(deal) or 0)
        odds = STAGE_ODDS.get(stage, 0.05) * (1.5 if deal.get("competing_offer_at") else 1.0)
        spread = ceiling - floor if floor and ceiling else 0
        out.append({"id": deal.get("id"), "house": f"{deal.get('street') or ''}, {deal.get('state') or ''}".strip(", "),
                    "name": deal.get("agent_name") or "listing agent", "phone": str(deal.get("agent_phone") or ""),
                    "stage": stage, "floor": floor, "ceiling": ceiling, "spread": spread, "odds": round(odds, 2),
                    "score": round(spread * odds, 2) if spread > 0 else 0.0, "last_said": deal.get("last_said") or "",
                    "last_at": last.isoformat(), "script": script(deal)})
    out.sort(key=lambda r: (-r["score"], -r["odds"], r["last_at"]))
    return out


def fmt_phone(phone: str) -> str:
    d = re.sub(r"\D", "", phone)[-10:]
    return f"({d[:3]}) {d[3:6]}-{d[6:]}" if len(d) == 10 else (phone or "see the listing")


def body(sheet: list[dict], now: datetime) -> str:
    if not sheet:
        return f"No warm threads this morning ({now.astimezone(ET):%a %b %-d}). Nothing to call."
    lines = [f"{len(sheet)} warm thread(s), best money first: (our ceiling - their floor) x the odds of the stage.", ""]
    for i, r in enumerate(sheet, 1):
        money_line = (f"spread {money(r['spread'])} x {r['odds']:.0%} = {money(r['score'])}" if r["spread"] > 0
                      else ("their net is above our ceiling" if r["floor"] else "net not known yet"))
        lines += [f"{i}. {r['house']}  [{r['stage']}]  {money_line}",
                  f"   {r['name']}  {fmt_phone(r['phone'])}",
                  f"   Last said: {r['last_said'] or '(see the thread)'}",
                  f"   Say: {r['script']}", ""]
    lines.append("Calls stay yours: nothing on this sheet was sent to anyone.")
    return "\n".join(lines)


def run(now: datetime | None = None) -> int:
    """The 8:15 AM hook: mail the sheet to the operator's own inbox. Returns how many threads were on it."""
    now = now or datetime.now(ET)
    sheet = rows(now)
    from engine import desk_alerts
    desk_alerts.emit("MONEY-SHEET", f"{now.astimezone(ET):%a %b %-d}: {len(sheet)} call(s)", body(sheet, now))
    return len(sheet)


RUNNER_HOOKS = {"money_sheet": run}
