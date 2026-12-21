"""v6.0 items 1-3 and 5: buyers first, always on.

    metro           a deal's city (or market) + state; ACTIVE when it has a live seller conversation, an offer or a contract
    target          10 verified cash buyers per active metro before a contract is signed, 15 once one is (accepted / under contract)
    under_target    the active metros below their target: the orchestrator sources and verifies buyers for them every cycle, buyer notes get
                    first claim on each mailbox's daily capacity and buyer texts go first (SMS-permitted buyers only)
    BUYER_HUNT      the moment a seller accepts, or counters within $10K of our ceiling, the deal's status becomes BUYER_HUNT: blasts,
                    texts and follow-ups go out every cycle (each under its own gates) until a buyer confirms, and cold seller e-mail in that
                    metro steps back behind every other metro's
    digest_header   the top of every digest: deals without a confirmed buyer, buyers per metro against target, inspection days left

A verified buyer = the buyer registry (state/verified_buyers.json, never a SIGNED_DEALS_ONLY row) with an e-mail, plus a deal's own qualified
buyers; matched to a metro by its market / buy box naming the metro's city or one of its deals' ZIPs. Nothing here sends anything.
"""
from __future__ import annotations

import os
import logging
import math
import re
from datetime import datetime, timedelta
from typing import Any

from engine import deal_ledger, desk_state

LOGGER = logging.getLogger(__name__)
TARGET_PRE_CONTRACT = 10
TARGET_UNDER_CONTRACT = 15
HUNT_WITHIN = 10_000
ACTIVE_DAYS = 21
CLOSED = {"DEAD", "ASSIGNED_CLOSED"}
LIVE_STAGES = {"FLOOR_CONFIRMED", "WALKTHROUGH_OPEN", "BUYER_MATCHED", "WALKTHROUGH_BOOKED", "UNDER_CONTRACT"}


METRO_BY_MARKET = True      # v7.0e: a deal in a pilot market's ZIPs (or naming its city) is grouped under that market ("Dayton"), not its suburb
NEGOTIATION_SIGNALS = True  # v7.0e: an open offer, counter, turned-down number or seller conversation past INQUIRY makes a deal active
NEGOTIATION_DAYS = 45       # v7.0e: a seller conversation past INQUIRY counts this long after their last message
APPROVAL_DEALS = True       # v7.0e: a seller reply waiting in the approval queue counts as a live negotiation even before the ledger has it
APPROVAL_DAYS = 14
_DEAD_SCENARIOS = {"OPT_OUT", "COURTESY_CLOSE", "SPAM_FOLDER", "STATE_HOLD"}


def market_label(zip_code: Any = None, city: Any = None, state: Any = None) -> str:
    """v7.0e: the pilot market a house is in, as the buyer search names it ("Dayton"); "" when the policy doesn't place it."""
    try:
        from engine import quant_pricing
        key = quant_pricing.pilot_market_for(zip_code=zip_code or None, city=city or None, state=state or None,
                                             market=(str(city).split(",")[0].strip() or None) if city else None).get("key")
    except Exception:                                                # noqa: BLE001 - an unreadable policy places nothing
        return ""
    if not key:
        return ""
    try:
        from engine import buyer_sourcing
        if key in buyer_sourcing.MARKETS:
            return buyer_sourcing.MARKETS[key].label
    except Exception:                                                # noqa: BLE001
        pass
    return str(key).replace("_", " ").title()


def metro_key(deal: dict[str, Any]) -> tuple[str, str]:
    city = re.split(r",", str(deal.get("city") or deal.get("market") or ""))[0].strip()
    state = str(deal.get("state") or "").strip().upper()
    if METRO_BY_MARKET:
        label = market_label(str(deal.get("zip") or "")[:5], city, state)
        if label:
            return label, state
    return city.title(), state


def _parse(stamp: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(stamp)) if stamp else None
    except ValueError:
        return None


def under_contract(deal: dict[str, Any]) -> bool:
    return bool(deal.get("accepted_at")) or deal.get("stage") == "UNDER_CONTRACT" or deal.get("status") == "BUYER_HUNT"


def signed(deal: dict[str, Any], escrows: Any = ()) -> bool:
    """v7.2 (Dec 11 digest: "2 of 2 accepted / under contract" counted 3709 Haverhill, a FLOOR_CONFIRMED deal in BUYER_HUNT): a seller
    contract really signed: stage UNDER_CONTRACT / ASSIGNED_CLOSED, contract_executed, or an escrow on file. A seller acceptance or a
    buyer hunt alone is not a contract (it still hunts buyers: under_contract() is unchanged)."""
    return bool(deal.get("stage") in ("UNDER_CONTRACT", "ASSIGNED_CLOSED") or deal.get("contract_executed")
                or str(deal.get("id") or "") in escrows)


def negotiating(deal: dict[str, Any], now: datetime) -> bool:
    """v7.0e: an open offer, a counter or a seller number, a number they turned down, a priced letter, or a seller conversation past
    INQUIRY inside NEGOTIATION_DAYS. Never a closed deal."""
    if deal.get("stage") in CLOSED:
        return False
    f = deal.get("facts") or {}
    if (deal_ledger.offers_made(deal) or deal.get("offer_engaged") or f.get("price_floor") or deal.get("rejected_offers")
            or deal.get("offer_letters_sent") or deal.get("last_counter_amount") or deal.get("accepted_at")):
        return True
    stage = str(deal.get("stage") or "INQUIRY")
    past_inquiry = stage in deal_ledger.STAGES and deal_ledger.STAGES.index(stage) > 0
    last = _parse(deal.get("last_seller_at"))
    if last and last.tzinfo is None and now.tzinfo is not None:
        last = last.replace(tzinfo=now.tzinfo)
    try:
        recent = bool(last and now - last <= timedelta(days=NEGOTIATION_DAYS))
    except TypeError:
        recent = False
    return past_inquiry and recent


def active(deal: dict[str, Any], now: datetime) -> bool:
    """A live seller conversation, an offer or a contract."""
    if deal.get("stage") in CLOSED:
        return False
    if under_contract(deal) or deal.get("stage") in LIVE_STAGES or deal.get("offer_engaged") or deal_ledger.offers_made(deal):
        return True
    if NEGOTIATION_SIGNALS and negotiating(deal, now):
        return True
    last = _parse(deal.get("last_seller_at"))
    return bool(last and now - last <= timedelta(days=ACTIVE_DAYS))


# v8.2.16 (operator 2026-12-18: "Hamilton must never display a secured buyer solely because someone confirmed a confidentiality or
# introduction condition"): a buyer counts only with a written price commitment on top of the non-circumvention "Confirmed". A
# confirmation alone (or the BUYER_MATCHED / WALKTHROUGH_BOOKED stage it can set) no longer ends the hunt or drops the deal from the
# digest's "without a confirmed buyer" list. CONFIRMED_NEEDS_COMMITMENT=off restores the old reading.
CONFIRMED_NEEDS_COMMITMENT = str(os.environ.get("CONFIRMED_NEEDS_COMMITMENT", "on")).strip().lower() not in {"0", "off", "false", "no"}


def confirmed_buyer(deal: dict[str, Any]) -> bool:
    """A buyer is committed to this deal: a non-withdrawn buyer who confirmed non-circumvention AND committed a price (v8.2.16), or the deal
    closed. Before v8.2.16: "Confirmed" alone, a committed number, or the stage past BUYER_MATCHED."""
    if CONFIRMED_NEEDS_COMMITMENT:
        if deal.get("stage") == "ASSIGNED_CLOSED":
            return True
        from engine import dispo_ladder
        return any(isinstance(b, dict) and not b.get("withdrawn") and b.get("anti_circumvention_confirmed")
                   and math.isfinite(price := dispo_ladder._amount(b.get("committed_price"))) and price > 0
                   for b in (deal.get("buyers") or {}).values())
    if deal.get("stage") in {"BUYER_MATCHED", "WALKTHROUGH_BOOKED", "ASSIGNED_CLOSED"}:
        return True
    return any(isinstance(b, dict) and not b.get("withdrawn") and (b.get("anti_circumvention_confirmed") or b.get("committed_price"))
               for b in (deal.get("buyers") or {}).values())


def registry() -> list[dict[str, Any]]:
    try:
        from engine import ceo_negotiator
        return [b for b in ceo_negotiator.load_buyers() if str(b.get("email_verdict") or "SAFE").upper().startswith("SAFE")]
    except Exception:                                                # noqa: BLE001 - an unreadable registry counts no buyers (fail toward sourcing)
        return []


def _matches(buyer: dict[str, Any], city: str, zips: set[str]) -> bool:
    text = f"{buyer.get('market') or ''} {buyer.get('box') or ''}".lower()
    return bool(city and city.lower() in text) or any(z and z in text for z in zips)


def metros(now: datetime, deals: dict[str, Any] | None = None, buyers: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every active metro with its target, verified buyers on hand, shortfall and deals."""
    live = deals is None
    deals = deal_ledger.doc()["deals"] if deals is None else deals
    buyers = registry() if buyers is None else buyers
    places = queue_places() if live else {}
    if live and APPROVAL_DEALS:
        deals = {**approval_deals(now, places), **deals}
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for key, deal in deals.items():
        if not active(deal, now):
            continue
        deal = with_place(deal, places)
        city, state = metro_key(deal)
        if not city:
            continue
        g = groups.setdefault((city, state), {"metro": city, "state": state, "deals": [], "zips": set(), "contract": False,
                                              "deal_buyers": set(), "hunting": [], "negotiating": []})
        g["deals"].append(key)
        if NEGOTIATION_SIGNALS and negotiating(deal, now):
            g["negotiating"].append(key)
        g["zips"].add(str(deal.get("zip") or "")[:5])
        g["contract"] |= under_contract(deal)
        if deal.get("status") == "BUYER_HUNT" and not confirmed_buyer(deal):
            g["hunting"].append(key)
        g["deal_buyers"] |= {who.lower() for who, b in (deal.get("buyers") or {}).items()
                             if "@" in who and isinstance(b, dict) and b.get("qualified") and not b.get("withdrawn")}
    out = []
    for g in groups.values():
        emails = {str(b.get("email") or "").lower() for b in buyers if b.get("email") and _matches(b, g["metro"], g["zips"])}
        have = len(emails | g["deal_buyers"])
        target = TARGET_UNDER_CONTRACT if g["contract"] else TARGET_PRE_CONTRACT
        out.append({"metro": g["metro"], "state": g["state"], "target": target, "have": have, "short": max(0, target - have),
                    "contract": g["contract"], "deals": sorted(g["deals"]), "hunting": sorted(g["hunting"]),
                    "negotiating": sorted(g["negotiating"]),
                    "zips": sorted(z for z in g["zips"] if z)})
    out.sort(key=lambda m: (-bool(m["hunting"]), -m["contract"], -m["short"], m["metro"]))
    return out


_MEMO: dict[str, Any] = {}


def under_target(now: datetime, *, fresh: bool = False) -> list[dict[str, Any]]:
    """The active metros below target (memoized 5 minutes per process; the sender asks every tick)."""
    hit = _MEMO.get("under")
    if not fresh and hit and abs((now - hit[0]).total_seconds()) < 300:
        return hit[1]
    try:
        rows = [m for m in metros(now) if m["short"] > 0 or m["hunting"]]
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("buyer targets unreadable", exc_info=True)
        rows = []
    _MEMO["under"] = (now, rows)
    return rows


PRIORITY_FLOOR = 10          # v7.0d: an active-deal metro with fewer contactable buyers than this is worked before anything else


def priority_metros(now: datetime, *, fresh: bool = False) -> list[dict[str, Any]]:
    """v7.0d / v7.0e: the metros with a live deal (an open offer, counter or negotiation, a hunt or a contract) and fewer than
    PRIORITY_FLOOR contactable buyers. Hunting / contract metros first, then open negotiations, then fewest buyers. [] when unreadable."""
    rows = [m for m in under_target(now, fresh=fresh) if m.get("deals") and int(m.get("have") or 0) < PRIORITY_FLOOR]
    return sorted(rows, key=lambda m: (-bool(m.get("hunting") or m.get("contract")), -bool(m.get("negotiating")),
                                       int(m.get("have") or 0), m["metro"]))


# -- v7.0e: where a deal's city comes from, and seller replies the ledger doesn't hold yet ---------------------------------------------
_PLACES: dict[str, Any] = {}


def _norm(street: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(street or "").lower()).strip()


def queue_places(now: datetime | None = None) -> dict[tuple[str, str], dict[str, str]]:
    """(normalized street, state) -> {"city", "zip", "market"} from the deal queue (memoized 5 minutes); {} when unreadable."""
    import time
    hit = _PLACES.get("map")
    if hit and time.monotonic() - hit[0] < 300:
        return hit[1]
    out: dict[tuple[str, str], dict[str, str]] = {}
    try:
        from core.script_loader import load
        for it in load("national_autopilot").load_queue():
            if str(it.get("track") or "") == "partner" or not it.get("street"):
                continue
            out.setdefault((_norm(it.get("street")), str(it.get("state") or "").upper()),
                           {k: str(it.get(k) or "") for k in ("city", "zip", "market")})
    except Exception:                                                # noqa: BLE001 - no queue = no extra places
        LOGGER.warning("buyer targets: deal queue unreadable", exc_info=True)
    _PLACES["map"] = (time.monotonic(), out)
    return out


def with_place(deal: dict[str, Any], places: dict[tuple[str, str], dict[str, str]]) -> dict[str, Any]:
    """The deal with its city / ZIP filled from the deal queue when the ledger row has none (a hand-seeded deal)."""
    if deal.get("city") and deal.get("zip"):
        return deal
    hit = places.get((_norm(deal.get("street")), str(deal.get("state") or "").upper()))
    if not hit:
        return deal
    return {**deal, **{k: v for k, v in hit.items() if v and not deal.get(k)}}


def approval_items() -> list[dict[str, Any]]:
    try:
        from core.script_loader import load
        return list(load("national_autopilot").read_json(_approvals_path(), {}).get("items") or [])
    except Exception:                                                # noqa: BLE001
        return []


def approval_deals(now: datetime, places: dict[tuple[str, str], dict[str, str]] | None = None,
                   items: list[dict[str, Any]] | None = None) -> dict[str, dict[str, Any]]:
    """Seller replies waiting in the approval queue (pending, seller track, last APPROVAL_DAYS days) as live negotiations, keyed like the
    ledger. {} when unreadable."""
    items = approval_items() if items is None else items
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict) or it.get("status") != "pending" or it.get("track") == "partner":
            continue
        if str(it.get("scenario") or "") in _DEAD_SCENARIOS or not it.get("street") or not it.get("state"):
            continue
        when = _parse(it.get("date"))
        try:
            if not when or now - when > timedelta(days=APPROVAL_DAYS):
                continue
        except TypeError:
            continue
        deal = with_place({"street": it["street"], "state": str(it["state"]).upper(), "stage": "CONDITION_KNOWN",
                           "last_seller_at": when.isoformat(), "offer_engaged": True, "source": "approval_queue"}, places or {})
        out[deal_ledger.identifier(it["street"], deal["state"])] = deal
    return out


def _approvals_path():
    from engine import auto_negotiator
    return auto_negotiator.approvals_path()


SELLER_SOURCING_DAYS = 14


def seller_sourcing_metros(now: datetime, *, buyers: list[dict[str, Any]] | None = None, exclude: set[str] | None = None,
                           queue: list[dict[str, Any]] | None = None, sends: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """v7.0e: the pilot markets we are pulling sellers in (unsent deal-queue items, or seller e-mails sent in SELLER_SOURCING_DAYS) with
    fewer than PRIORITY_FLOOR contactable buyers, most seller activity first; `exclude` = lower-case metros already worked. [] when
    unreadable."""
    try:
        if queue is None or sends is None:
            from core.script_loader import load
            na = load("national_autopilot")
            queue = na.load_queue() if queue is None else queue
            sends = na.load_state().get("sends", []) if sends is None else sends
        buyers = registry() if buyers is None else buyers
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("buyer targets: seller sourcing unreadable", exc_info=True)
        return []
    places = {(_norm(it.get("street")), str(it.get("state") or "").upper()): it for it in queue if it.get("street")}
    groups: dict[tuple[str, str], dict[str, Any]] = {}

    def add(item: dict[str, Any], kind: str) -> None:
        state = str(item.get("state") or "").upper()
        label = market_label(str(item.get("zip") or "")[:5], item.get("city") or item.get("market"), state)
        if not label:
            return
        g = groups.setdefault((label, state), {"metro": label, "state": state, "queued": 0, "sent": 0, "zips": set()})
        g[kind] += 1
        if item.get("zip"):
            g["zips"].add(str(item["zip"])[:5])

    for it in queue:
        if it.get("track") != "partner" and str(it.get("status") or "queued") == "queued":
            add(it, "queued")
    for rec in sends:
        if rec.get("track") == "partner" or rec.get("status") != "sent":
            continue
        when = _parse(rec.get("timestamp"))
        try:
            if not when or now - when > timedelta(days=SELLER_SOURCING_DAYS):
                continue
        except TypeError:
            continue
        add({**places.get((_norm(rec.get("street")), str(rec.get("state") or "").upper()), {}), **{k: v for k, v in rec.items() if v}}, "sent")
    skip = {x.lower() for x in exclude or set()}
    out = []
    for g in groups.values():
        if g["metro"].lower() in skip:
            continue
        have = len({str(b.get("email") or "").lower() for b in buyers if b.get("email") and _matches(b, g["metro"], g["zips"])})
        if have < PRIORITY_FLOOR:
            out.append({"metro": g["metro"], "state": g["state"], "have": have, "queued": g["queued"], "sent": g["sent"],
                        "zips": sorted(g["zips"])})
    return sorted(out, key=lambda m: (-(m["sent"] * 3 + m["queued"]), m["have"], m["metro"]))


def priority_metro_names(now: datetime) -> set[str]:
    """Lower-case city names of priority_metros (memoized with under_target)."""
    try:
        return {str(m["metro"]).strip().lower() for m in priority_metros(now)}
    except Exception:                                                # noqa: BLE001
        return set()


def hunting_metros(now: datetime) -> set[str]:
    return {m["metro"].lower() for m in under_target(now) if m["hunting"]}


def item_metro_text(item: dict[str, Any]) -> str:
    return f"{item.get('city') or ''} {item.get('market') or ''} {item.get('hub') or ''}".lower()


def prioritize_partners(queue: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Buyer / partner notes for a metro under target first (stable otherwise)."""
    hungry = [m["metro"].lower() for m in under_target(now)]
    if not hungry:
        return queue
    return sorted(queue, key=lambda it: not any(h in item_metro_text(it) for h in hungry))


def step_back_sellers(queue: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """A metro in BUYER_HUNT: its cold seller e-mails go behind every other metro's (they still go once the rest is sent)."""
    hunting = hunting_metros(now)
    if not hunting:
        return queue
    return sorted(queue, key=lambda it: any(h in item_metro_text(it) for h in hunting))


# -- item 3: BUYER_HUNT ---------------------------------------------------------------------------------------------------------------
def hunt_trigger(deal: dict[str, Any], text: str = "") -> str:
    """Why this deal goes to BUYER_HUNT ("" = not yet): the seller accepted, or their number is within $10K of our ceiling."""
    if deal.get("stage") in CLOSED or confirmed_buyer(deal):
        return ""
    if deal.get("accepted_at"):
        return "accepted"
    ceiling = 0
    try:
        from engine import offer_ladder
        lad = offer_ladder.compute(deal)
        ceiling = lad.ceiling if lad.ok else int(deal_ledger.ceiling(deal) or 0)
    except Exception:                                                # noqa: BLE001
        ceiling = int(deal_ledger.ceiling(deal) or 0)
    if ceiling and not deal.get("accepted_at"):
        from engine import deal_underwriting
        if deal_underwriting.COMPS_CLAMP_V78:
            ok_ceil, _why_ceil = deal_underwriting.verify_ceiling_outlier(deal, ceiling)
            if not ok_ceil:
                return ""
    counter = int(deal_ledger._amount((deal.get("facts") or {}).get("price_floor")) or 0)
    if ceiling and counter and counter <= ceiling + HUNT_WITHIN:
        return f"counter ${counter:,} within ${HUNT_WITHIN:,} of the ceiling ${ceiling:,}"
    return ""


def mark_hunt(deal: dict[str, Any], now: datetime, text: str = "") -> bool:
    """Mutates `deal` (inside a ledger edit). -> True when it just entered BUYER_HUNT."""
    # v8.3.1: a withdrawn deal can never enter a buyer hunt from a stale contract label.
    from engine import contract_state
    if contract_state.withdrawal_reason(deal):
        contract_state.reconcile_deal(deal, now)
        return False
    # Reconcile stale labels without re-entering BUYER_HUNT and scheduling a blast.
    if CONFIRMED_NEEDS_COMMITMENT and deal.get("status") in {"buyer_confirmed", "buyer_unconfirmed_review"}:
        if deal.get("stage") not in CLOSED:
            if confirmed_buyer(deal):
                if deal["status"] == "buyer_unconfirmed_review":
                    deal.update(status="buyer_confirmed", buyer_hunt_done_at=now.isoformat())
            else:
                deal.update(status="buyer_unconfirmed_review")
                deal.pop("buyer_hunt_done_at", None)
        return False
    if deal.get("buyer_hunt_at"):
        if confirmed_buyer(deal) and deal.get("status") == "BUYER_HUNT":
            deal.update(status="buyer_confirmed", buyer_hunt_done_at=now.isoformat())
        return False
    why = hunt_trigger(deal, text)
    if not why:
        return False
    deal.update(status="BUYER_HUNT", buyer_hunt_at=now.isoformat(), buyer_hunt_why=why, priority=0)
    return True


def tick(now: datetime, *, dry: bool = False) -> dict[str, int]:
    """Runner hook: puts deals into BUYER_HUNT, alerts once per deal, and runs the buyer blasts for every hunting deal (the metro blast's own
    gates and 24-hour re-blast decide; engine/acceptance_blast)."""
    counts = {"hunts": 0, "blasts": 0, "second_blasts": 0, "list_growth": 0, "under_target": 0}
    from engine import deal_underwriting, offer_ladder
    vision_decisions: dict[str, tuple[bool, str]] = {}
    if deal_underwriting.COMPS_CLAMP_V78 and not dry:
        for k, d in deal_ledger.doc()["deals"].items():
            if not isinstance(d, dict) or d.get("buyer_hunt_at") or d.get("accepted_at") or d.get("stage") in CLOSED or confirmed_buyer(d):
                continue
            uw = d.get("underwriting") if isinstance(d.get("underwriting"), dict) else {}
            if uw.get("vision_verified") is not None:
                continue
            ref = deal_underwriting.amount(d.get("ask") or (d.get("facts") or {}).get("price_floor"))
            if ref <= 0:
                continue
            lad = offer_ladder.compute(d)
            ceil = lad.ceiling if lad.ok else int(deal_ledger.ceiling(d) or 0)
            if ceil > deal_underwriting.VISION_SANITY_ASK_MULTIPLE * ref:
                vision_decisions[k] = deal_underwriting.verify_ceiling_outlier(d, ceil, now=now)
    entered: list[dict[str, Any]] = []
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        for k, deal in data["deals"].items():
            if k in vision_decisions and isinstance(deal, dict):
                uw = deal.setdefault("underwriting", {}) if isinstance(deal.get("underwriting"), dict) else {}
                uw["vision_verified"], uw["vision_reason"] = vision_decisions[k]
                deal["underwriting"] = uw
            if mark_hunt(deal, now):
                entered.append(dict(deal))
                counts["hunts"] += 1
    if not dry:
        from engine import acceptance_blast, desk_alerts
        for deal in entered:
            label = ", ".join(str(deal.get(k)) for k in ("street", "city", "state") if deal.get(k)) or deal.get("id")
            try:
                desk_alerts.emit("BUYER-HUNT", f"{label}: buyers first",
                                 f"{label}: {deal.get('buyer_hunt_why')}. The deal is in BUYER_HUNT: buyer blasts, texts and follow-ups go "
                                 "out every cycle until a buyer confirms, and cold seller e-mail in this metro steps back.")
            except Exception:                                        # noqa: BLE001
                pass
        for key, deal in deal_ledger.doc()["deals"].items():
            if deal.get("status") == "BUYER_HUNT" and not deal.get("accepted_at") and deal.get("buyer_hunt_at"):
                for name, value in acceptance_blast.blasts(key, {**deal, "accepted_at": deal["buyer_hunt_at"]}, now).items():
                    counts[name] = counts.get(name, 0) + value
    counts["under_target"] = len(under_target(now, fresh=True))
    return counts


RUNNER_HOOKS = {"buyer_targets": tick, "buyer_targets_night": tick}


# -- item 5: the digest header ------------------------------------------------------------------------------------------------------
def digest_header(now: datetime) -> str:
    """Deals without a confirmed buyer, buyers per metro against target, inspection days left (no street to anyone but the operator)."""
    lines = ["=== BUYERS FIRST ==="]
    deals = deal_ledger.doc()["deals"]
    days = _inspection_days_left(now)
    open_contracts = [(k, d) for k, d in deals.items() if under_contract(d) and d.get("stage") not in CLOSED]
    no_buyer = [(k, d) for k, d in open_contracts if not confirmed_buyer(d)]
    signed_n = sum(1 for k, d in open_contracts if signed({**d, "id": d.get("id") or k}, days))
    accepted_n = sum(1 for k, d in open_contracts if d.get("accepted_at") and not signed({**d, "id": d.get("id") or k}, days))
    hunt_n = len(open_contracts) - signed_n - accepted_n
    lines.append(("Deals without a committed buyer (price in writing; a \"Confirmed\" alone does not count)" if CONFIRMED_NEEDS_COMMITMENT
                  else "Deals without a confirmed buyer") + f": {len(no_buyer)} of {len(open_contracts)} hunting buyers "
                 f"({signed_n} signed, {accepted_n} seller-accepted not signed, {hunt_n} buyer hunt only)")
    for key, d in no_buyer[:10]:
        label = ", ".join(str(d.get(x)) for x in ("street", "city", "state") if d.get(x)) or key
        left = days.get(key)
        kind = ("signed" if signed({**d, "id": d.get("id") or key}, days) else "accepted, not signed" if d.get("accepted_at") else "buyer hunt")
        lines.append(f"  - {label} [{kind}]" + (f": {left} inspection business day(s) left" if left is not None
                                                 else ": inspection clock not on file" if kind == "signed" else ""))
    rows = metros(now, deals)
    if rows:
        lines.append("Buyers per metro (have / target):")
        for m in rows[:12]:
            flag = "  <- under target" if m["short"] else ""
            hunt = f", BUYER_HUNT x{len(m['hunting'])}" if m["hunting"] else ""
            lines.append(f"  - {m['metro']}, {m['state']}: {m['have']} / {m['target']}{hunt}{flag}")
    if days:
        soonest = sorted(days.items(), key=lambda kv: kv[1])[:5]
        lines.append("Inspection days left: " + ", ".join(f"{k[:10]} {v}" for k, v in soonest))
    return "\n".join(lines)


def _inspection_days_left(now: datetime) -> dict[str, int]:
    try:
        from engine import emd_tracker
        rows = emd_tracker.load().get("active_escrows", [])
        return {str(e.get("deal") or e.get("id")): emd_tracker.days_left(e, now) for e in rows if e.get("effective_date")}
    except Exception:                                                # noqa: BLE001
        return {}
