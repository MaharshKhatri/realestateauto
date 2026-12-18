"""v6.8 buyer-first disposition: buyers are lined up the moment a seller deal is READY, not after a contract.

A deal is READY when the seller side is close enough that a buyer is the next thing it needs:
  - under contract / accepted / BUYER_HUNT (the old triggers), or
  - the seller's floor is known and sits at or within READY_WITHIN of our ceiling, or
  - our number is in writing on a deal past INQUIRY, or the agent said "make an offer" and we have a ceiling.

What happens (runner hook every 5 minutes in business hours, `tick`), each step behind every existing gate:
  1. `buyer_ready_at` is stamped once; buyer_shortlist.trigger_at() reads it, so the shortlist's top 10 are staged ahead of every
     other action that same cycle (desk_dispatch drains them as a hunt: pool mailboxes, every cold-mail gate, per-mailbox caps).
  2. Two price-free follow-ups to shortlisted buyers who were pitched and never answered (48 h, then 5 days), only while READY.
  3. The coverage alarm: 24 h after READY, fewer than REAL_BUYERS_MIN real cash buyers contacted (verified purchases / stated buy box /
     replied before; never a listing agent or an untagged brokerage) -> ONE [BUYER-COVERAGE] with why the rest were not reached,
     plus automatic metro buyer sourcing (metro_discovery_due = now) and a P1_BUYER_BLITZ directive for the ZIP.
  4. A buyer who replied "Confirmed" -> ONE [BUYER-CONFIRMED] (the address release itself stays in deal_ledger's buyer branch).
  5. An accepted deal with no escrow on file -> ONE [INSPECTION-CLOCK] a day with the exact command that starts the clock.

Nothing here names a street, ZIP or exact price to a buyer: every message to a buyer is built by buyer_shortlist / the dispo brain and
passes their buyer guards. Alerts go to the operator only."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from engine import deal_ledger, desk_state

LOGGER = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

ENABLED = True                         # tests written before v6.8 pin it off (tests/conftest.py `_pre_v68_defaults`)
READY_WITHIN = 10_000                  # a seller floor up to $10K over our ceiling is still worth lining buyers up for
REAL_BUYERS_MIN = 5
COVERAGE_WINDOW = timedelta(hours=24)
FOLLOWUPS = (timedelta(hours=48), timedelta(days=5))
CLOSED = {"DEAD", "ASSIGNED_CLOSED"}
_STAGES = list(getattr(deal_ledger, "STAGES", []))


def _when(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        out = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return out if out.tzinfo else out.replace(tzinfo=timezone.utc)


def _amount(value: Any) -> float:
    try:
        return float(str(value).replace("$", "").replace(",", "")) if value not in (None, "") else 0.
    except ValueError:
        return 0.


def _ceiling(deal: dict[str, Any]) -> float:
    try:
        from engine import anthropic_dispo_brain
        return _amount(anthropic_dispo_brain.our_ceiling(deal))
    except Exception:                                                # noqa: BLE001
        return _amount(deal_ledger.ceiling(deal))


def _stage_at_least(deal: dict[str, Any], stage: str) -> bool:
    current = deal.get("stage") or "INQUIRY"
    if current not in _STAGES or stage not in _STAGES:
        return False
    return _STAGES.index(current) >= _STAGES.index(stage)


REVERSE_READY = True          # v7.1: deal["reverse"]["lined_up"] (engine/reverse_wholesale) makes a deal buyer-ready


def ready_reason(deal: dict[str, Any]) -> str:
    """Why this deal needs buyers now ("" = not yet). Pure: reads the deal record only."""
    from engine import buyer_shortlist, buyer_targets
    if not deal or deal.get("stage") in CLOSED or not deal_ledger.property_record(deal):
        return ""
    if deal.get("no_wholesalers") or deal.get("no_assignment"):
        return ""
    if buyer_shortlist.marketing(deal) == "none":
        return ""
    if deal.get("stage") == "UNDER_CONTRACT":
        return "under_contract"
    if deal.get("accepted_at"):
        return "accepted"
    if deal.get("status") == "BUYER_HUNT":
        return "buyer_hunt"
    floor = _amount((deal.get("facts") or {}).get("price_floor"))
    ceiling = _ceiling(deal)
    counter = _amount(deal.get("last_counter_amount"))
    if DECLINE_AWARE and counter and (not ceiling or counter > ceiling + READY_WITHIN):
        return ""                                                     # v8.2.13: their latest number is out of reach
    if floor:
        if ceiling and floor <= ceiling + READY_WITHIN:
            return "seller_floor_within_reach"
        return ""                                                     # a floor above our reach (or no ceiling to judge it): not yet
    if REVERSE_READY and ceiling and isinstance(deal.get("reverse"), dict) and deal["reverse"].get("lined_up"):
        return "buyer_lined_up"                                       # v7.1: a tier A / B buyer's locked buy box already fits this house
    if deal_ledger.offers_made(deal) and _stage_at_least(deal, "CONDITION_KNOWN") and (not DECLINE_AWARE or _offer_still_open(deal)):
        return "offer_in_writing"
    if ceiling and deal.get("make_an_offer"):
        return "make_an_offer"
    if ceiling and deal.get("stage") in buyer_targets.LIVE_STAGES:
        return "live_stage"
    return ""


# v8.2.13 (2026-12-18): a declined offer no longer keeps a deal buyer-ready. Dec 18: a seller declined our number and the deal kept hunting
# buyers because "offer_in_writing" only asked whether we had ever made an offer, and buyer_ready_at was never cleared once set.
DECLINE_AWARE = True
UNMARK_STALE = True


def _offer_still_open(deal: dict[str, Any]) -> bool:
    """An offer we made that the seller side has not turned down (a number at or under one they rejected is dead too)."""
    rejected = deal_ledger.rejected_prices(deal)
    top = max(rejected, default=0)
    return any(offer > top + max(500, 0.01 * offer) for offer in deal_ledger.offers_made(deal))


def _contracted(deal: dict[str, Any]) -> bool:
    from engine import buyer_targets
    return bool(deal.get("stage") == "UNDER_CONTRACT" or deal.get("contract_executed") or buyer_targets.signed(deal))


def ready(deal: dict[str, Any]) -> bool:
    return bool(ENABLED and ready_reason(deal))


# -- 1. stamp READY ------------------------------------------------------------------------------------------------------------------
def mark_ready(now: datetime) -> int:
    marked = 0
    deals = deal_ledger.doc()["deals"]
    for key, deal in deals.items():
        reason = ready_reason(deal)
        if not reason and UNMARK_STALE and deal.get("buyer_ready_at") and not _contracted(deal):
            unmark(key, now)
            continue
        if not reason or deal.get("buyer_ready_at"):
            continue
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            row = doc["deals"].get(key)
            if not row or row.get("buyer_ready_at"):
                continue
            row["buyer_ready_at"] = now.isoformat()
            row["buyer_ready_reason"] = reason
            row.setdefault("metro_discovery_due", now.isoformat())     # sourcing starts at once for a thin metro
        marked += 1
        try:
            from engine import telemetry
            telemetry.record_buyer_match("buyer_ready", deal_id=key, event_ts=now, dedupe=f"ready:{key}")
        except Exception:                                            # noqa: BLE001
            pass
    return marked


def unmark(key: str, now: datetime) -> bool:
    """v8.2.13: a deal that is no longer buyer-ready loses its stamp, and its pending hunt pitches are skipped (not_ready)."""
    from engine import desk_dispatch
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        row = doc["deals"].get(key)
        if not row or not row.get("buyer_ready_at") or ready_reason(row) or _contracted(row):
            return False
        row["buyer_ready_cleared_at"] = now.isoformat()
        row["buyer_ready_cleared_from"] = row.pop("buyer_ready_at")
        row["buyer_ready_cleared_reason"] = row.pop("buyer_ready_reason", "")
        for action in (row.get("actions") or {}).values():
            if action.get("status") == "pending" and action.get("kind") in desk_dispatch.HUNT_PITCH_KINDS:
                action.update(status="skipped", last_skip="not_ready", last_skip_at=now.isoformat(), updated=now.isoformat())
    return True


# -- who counts as a real buyer --------------------------------------------------------------------------------------------------------
def real_buyer(buyer: dict[str, Any]) -> bool:
    """A cash buyer we can stand behind: recorded purchases, a stated buy box or replied before; never a listing agent or brokerage."""
    from engine import buyer_shortlist, listing_agents
    email = str(buyer.get("email") or buyer.get("id") or "").lower()
    phone = deal_ledger.digits(buyer.get("phone"))
    try:
        if any(listing_agents.is_listing_agent(c) for c in (email, phone) if c):
            return False
    except Exception:                                                # noqa: BLE001 - an unreadable list never makes a buyer fake
        pass
    if buyer_shortlist.brokerage_like(buyer) and not buyer_shortlist.tagged_buyer(buyer):
        return False
    return bool(buyer_shortlist.buyer_evidence(buyer) or buyer.get("replied_before") or buyer.get("buy_box")
                or buyer.get("box") or buyer.get("last_purchase"))


_METRO_MEMO: dict[tuple[str, str, str], tuple[float, frozenset[str]]] = {}
METRO_MEMO_SECONDS = 300


def metro_real_buyers(deal: dict[str, Any]) -> int:
    """v6.9: real cash buyers on file for the deal's metro (registry rows matching its city or ZIP that pass `real_buyer`, plus buyers
    qualified on this deal). Memoized 5 minutes per metro (the negotiators ask on every draft)."""
    import time
    from engine import buyer_targets
    city, state = buyer_targets.metro_key(deal or {})
    zipcode = str((deal or {}).get("zip") or "")[:5]
    key = (city.lower(), state, zipcode)
    hit = _METRO_MEMO.get(key)
    if hit and time.monotonic() - hit[0] < METRO_MEMO_SECONDS:
        seen = set(hit[1])
    else:
        zips = {zipcode} if zipcode else set()
        seen = set()
        for buyer in buyer_targets.registry():
            email = str(buyer.get("email") or buyer.get("id") or "").lower()
            if not email or email in seen or not buyer_targets._matches(buyer, city, zips):
                continue
            if real_buyer(buyer):
                seen.add(email)
        _METRO_MEMO[key] = (time.monotonic(), frozenset(seen))
    own = {str(who).lower() for who, b in ((deal or {}).get("buyers") or {}).items()
           if isinstance(b, dict) and b.get("qualified") and not b.get("withdrawn") and "@" in str(who)}
    return len(seen | own)


def coverage(deal_key: str, deal: dict[str, Any], now: datetime) -> dict[str, Any]:
    """How many shortlisted REAL buyers were actually contacted on this deal, and why the rest were not."""
    from engine import buyer_shortlist
    everyone = buyer_shortlist._buyers_by_id(deal_key, now)
    prog = buyer_shortlist.progress(deal)
    entries = (deal.get("shortlist") or {}).get("buyers") or []
    sent = set()
    skips: dict[str, int] = {}
    for a in (deal.get("actions") or {}).values():
        if a.get("kind") not in {"pitch", "metro_pitch"}:
            continue
        who = str(a.get("to") or "").lower()
        if a.get("status") == "sent":
            sent.add(who)
        elif a.get("last_skip"):
            skips[a["last_skip"]] = skips.get(a["last_skip"], 0) + 1
    for field in ("prewarmed", "texted"):
        sent.update(str(k).lower() for k in ((deal.get("shortlist") or {}).get(field) or {}))
    real = [e["id"] for e in entries if real_buyer(everyone.get(e["id"]) or {"id": e["id"]})]
    contacted_real = [i for i in real if i.lower() in sent]
    return {"shortlist": len(entries), "real": len(real), "contacted": prog["contacted"], "contacted_real": len(contacted_real),
            "replied": prog["replied"], "skips": dict(sorted(skips.items(), key=lambda kv: -kv[1])[:5])}


# -- 2. follow-ups --------------------------------------------------------------------------------------------------------------------
def followup_body(deal: dict[str, Any], name: Any = "", step: int = 1, now: datetime | None = None) -> str:
    from engine import buyer_shortlist
    hi = buyer_shortlist._hi(name)
    where = buyer_shortlist.deal_city(deal) or buyer_shortlist.deal_metro(deal) or "this market"
    if step == 1:
        line = (f"The as-is deal in {where} I mentioned is still open. If it fits your buy box, reply \"Confirmed\" "
                "(you'll work it through me, not the seller or listing agent) and I'll send the address and photos.")
    else:
        line = (f"Last note on the {where} deal: I'm picking a buyer for it this week. Reply \"Confirmed\" for the address and photos, "
                "or tell me your price range and I'll only send what fits.")
    try:                                                    # v7.5: walkthrough window / closing date / first signed assignment, signed deals only
        from engine import contract_blast
        if urgent := contract_blast.urgency_line(deal, now or datetime.now(timezone.utc)):
            line += " " + urgent
    except Exception:                                       # noqa: BLE001 - a follow-up without the urgency line is still true
        pass
    return f"{hi}\n\n{line}"


def followups(now: datetime) -> int:
    """Stage at most two price-free follow-ups per shortlisted buyer per READY deal (e-mail; desk_dispatch sends under every gate)."""
    from engine import buyer_shortlist
    staged = 0
    for key, deal in list(deal_ledger.doc()["deals"].items()):
        if not ready(deal) or not deal.get("buyer_ready_at"):
            continue
        everyone = buyer_shortlist._buyers_by_id(key, now)
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            current = doc["deals"].get(key)
            if not current or current.get("stage") in CLOSED:
                continue
            actions = current.setdefault("actions", {})
            done = current.setdefault("buyer_followups", {})
            for a in list(actions.values()):
                if a.get("kind") not in {"pitch", "metro_pitch"} or a.get("status") != "sent" or str(a.get("trigger") or "").startswith("buyer_followup"):
                    continue
                who = str(a.get("to") or "").lower()
                b = (current.get("buyers") or {}).get(who) or {}
                if (b.get("replied_at") or b.get("interested") or b.get("withdrawn") or b.get("anti_circumvention_confirmed")
                        or b.get("passed")):
                    continue
                sent_at = _when(a.get("updated"))
                step = len(done.get(who) or []) + 1
                if not sent_at or step > len(FOLLOWUPS) or now - sent_at < FOLLOWUPS[step - 1]:
                    continue
                if any(x.get("to") == who and x.get("status") == "pending" for x in actions.values()):
                    continue
                buyer = everyone.get(who) or {}
                body = followup_body(current, b.get("name") or buyer.get("name"), step, now)
                if not buyer_shortlist.safe_for_buyer(body, current, b):
                    continue
                deal_ledger.enqueue(current, "pitch", who, body, f"buyer_followup:{step}", lane=-1,
                                    subject=str(a.get("subject") or "As-is deal")[:120])
                done.setdefault(who, []).append(now.isoformat())
                staged += 1
    return staged


# -- 3. the coverage alarm -------------------------------------------------------------------------------------------------------------
def coverage_alarm(now: datetime) -> int:
    from engine import buyer_shortlist, desk_alerts
    fired = 0
    for key, deal in list(deal_ledger.doc()["deals"].items()):
        at = _when(deal.get("buyer_ready_at"))
        if not ready(deal) or not at or now - at < COVERAGE_WINDOW or deal.get("buyer_coverage_alarm_at"):
            continue
        cov = coverage(key, deal, now)
        if cov["contacted_real"] >= REAL_BUYERS_MIN:
            continue
        name = buyer_shortlist.label(key, deal)
        why = ", ".join(f"{k} x{v}" for k, v in cov["skips"].items()) or "no send attempt recorded"
        body = (f"{name}: ready for buyers since {at.astimezone(ET):%a %b %d %I:%M %p} ET ({deal.get('buyer_ready_reason')}), "
                f"but only {cov['contacted_real']} real cash buyer(s) were reached (target {REAL_BUYERS_MIN}).\n"
                f"Shortlist {cov['shortlist']} (real buyers {cov['real']}), contacted {cov['contacted']}, replied {cov['replied']}.\n"
                f"Top reasons pitches did not go: {why}.\n\n"
                "Done automatically: metro buyer sourcing runs now and the ZIP is a P1 buyer blitz (buyer notes first in every mailbox).\n"
                f"See the list: python -m engine.buyer_shortlist --deal {key}")
        desk_alerts.emit("BUYER-COVERAGE", f"{name}: {cov['contacted_real']} real buyers reached in 24 h"[:140], body)
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            if row := doc["deals"].get(key):
                row["buyer_coverage_alarm_at"] = now.isoformat()
                row["metro_discovery_due"] = now.isoformat()
        zip_code = str(deal.get("zip") or "")[:5]
        if zip_code:
            try:
                from engine import priority_directives
                priority_directives.upsert(zip_code, buyer_shortlist.deal_city(deal) or str(deal.get("city") or ""),
                                           "buyer coverage under target on a ready deal", now=now)
            except Exception:                                        # noqa: BLE001 - an unreadable directives file never stops the alarm
                LOGGER.warning("buyer blitz directive failed for %s", key, exc_info=True)
        fired += 1
    return fired


# -- 4. confirmed buyers -----------------------------------------------------------------------------------------------------------------
def confirmed_alerts(now: datetime) -> int:
    from engine import buyer_shortlist, desk_alerts
    fired = 0
    for key, deal in list(deal_ledger.doc()["deals"].items()):
        if deal.get("stage") in CLOSED:
            continue
        for who, b in (deal.get("buyers") or {}).items():
            if not isinstance(b, dict) or not b.get("anti_circumvention_confirmed") or b.get("confirmed_alert_at"):
                continue
            name = buyer_shortlist.label(key, deal)
            body = (f"{name}: buyer {b.get('name') or who} replied \"Confirmed\". The address and walkthrough window go to them by "
                    "themselves (deal ledger). Next: get their written price and non-refundable deposit commitment, then the "
                    "assignment goes to you as [APPROVE-CONTRACT].")
            desk_alerts.emit("BUYER-CONFIRMED", f"{name}: a buyer confirmed"[:140], body)
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                row = (doc["deals"].get(key) or {}).get("buyers", {}).get(who)
                if row is not None:
                    row["confirmed_alert_at"] = now.isoformat()
            fired += 1
    return fired


# -- 5. the inspection clock ---------------------------------------------------------------------------------------------------------
def _packet_emd(deal: dict) -> int:
    """The EMD written into the deal's generated contract packet (state/packets/<id>/manifest.json facts.emd), matched by deal id or by
    the house number + first street word in the folder name."""
    import json
    street = str(deal.get("street") or "").lower().split()
    want = {str(deal.get("id") or "").lower()}
    slug = "-".join(street[:2]) if len(street) >= 2 else ""
    for root in (Path("state") / "packets", Path("contracts")):
        if not root.is_dir():
            continue
        for manifest in sorted(root.glob("*/manifest.json")):
            folder = manifest.parent.name.lower()
            if folder not in want and not (slug and slug in folder):
                continue
            try:
                facts = json.loads(manifest.read_text(encoding="utf-8")).get("facts") or {}
                value = int(float(facts.get("emd") or 0))
            except (OSError, ValueError, TypeError):
                continue
            if value > 0:
                return value
    return 0


def deal_emd(key: str, deal: dict) -> tuple[int, str]:
    """v7.2 (Dec 11: the Hamilton hint said --amount 250; the signed contract and the title receipt say $500): the deposit actually agreed:
    the deal's own facts, else the generated contract packet, else the policy amount for the accepted price."""
    f = deal.get("facts") or {}
    for field in ("emd_amount", "emd_paid", "earnest_money"):
        value = int(_amount(f.get(field) or deal.get(field)) or 0)
        if value > 0:
            return value, f"the deal record ({field})"
    if value := _packet_emd({**deal, "id": deal.get("id") or key}):
        return value, "the signed contract packet"
    try:
        from engine import money_safety
        price = _amount(deal.get("accepted_price") or f.get("price_floor"))
        return int(money_safety.emd_for(price) if price else money_safety.EARNEST_UNDER), "the policy default (no amount on file)"
    except Exception:                                                   # noqa: BLE001
        return 250, "the policy default (no amount on file)"



def inspection_clock(now: datetime) -> int:
    from engine import buyer_shortlist, buyer_targets, desk_alerts
    on_file = buyer_targets._inspection_days_left(now)
    fired = 0
    today = now.astimezone(ET).date().isoformat()
    for key, deal in list(deal_ledger.doc()["deals"].items()):
        if deal.get("stage") in CLOSED or key in on_file:
            continue
        if not (deal.get("accepted_at") or deal.get("stage") == "UNDER_CONTRACT"):
            continue
        if deal.get("inspection_clock_alert_day") == today:
            continue
        name = buyer_shortlist.label(key, deal)
        accepted = _when(deal.get("accepted_at"))
        est = ""
        if accepted:
            days = sum(1 for i in range(1, (now - accepted).days + 1)
                       if (accepted + timedelta(days=i)).astimezone(ET).weekday() < 5)
            est = f" Estimated from the acceptance date: about {max(0, 10 - days)} of 10 inspection business days left."
        short = "".join(ch for ch in key if ch.isalnum() or ch in "-_")[:24]
        emd, emd_src = deal_emd(key, deal)
        body = (f"{name}: the seller side is accepted / under contract but no escrow is on file, so the inspection deadline, the "
                f"Day-8 cancel notice and the EMD cap are not running.{est}\n\n"
                "Start the clock (effective date = the day the fully signed agreement was delivered):\n"
                f"  python -m engine.emd_tracker --open {short} --amount {emd} --effective YYYY-MM-DD\n"
                f"(EMD ${emd:,} from {emd_src}; check it against the title company's EMD receipt before you run it.)\n")
        desk_alerts.emit("INSPECTION-CLOCK", f"{name}: inspection clock not on file ({today})"[:140], body)
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            if row := doc["deals"].get(key):
                row["inspection_clock_alert_day"] = today
        fired += 1
    return fired


def tick(now: datetime, *, send: bool = True) -> dict[str, int]:
    """One pass. Each step is isolated: one failure never stops the others."""
    out = {"ready_marked": 0, "followups": 0, "coverage_alarms": 0, "confirmed": 0, "inspection_clock": 0}
    if not ENABLED or not deal_ledger.path().exists():
        return out
    steps = [("ready_marked", mark_ready)]
    if send:
        steps += [("followups", followups), ("coverage_alarms", coverage_alarm), ("confirmed", confirmed_alerts),
                  ("inspection_clock", inspection_clock)]
    for name, fn in steps:
        try:
            out[name] = fn(now)
        except Exception:                                            # noqa: BLE001
            LOGGER.warning("buyer_first %s failed", name, exc_info=True)
    return out


def status(now: datetime) -> list[dict[str, Any]]:
    rows = []
    for key, deal in deal_ledger.doc()["deals"].items():
        if reason := ready_reason(deal):
            rows.append({"deal": key, "reason": reason, "ready_at": deal.get("buyer_ready_at"), **coverage(key, deal, now)})
    return rows


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(prog="python -m engine.buyer_first")
    parser.add_argument("--status", action="store_true", help="every READY deal with its buyer coverage (read-only)")
    parser.add_argument("--tick", action="store_true", help="run one pass now (stages follow-ups, may e-mail alerts)")
    args = parser.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()
    now = datetime.now(timezone.utc)
    if args.tick:
        print(json.dumps(tick(now)))
        return 0
    print(json.dumps(status(now), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
