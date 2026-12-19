"""v7.5: the contract blast (operator 2026-12-13, for Monday Dec 14 8:30 AM ET).

A deal we have SIGNED (stage UNDER_CONTRACT / ASSIGNED_CLOSED, contract_executed, or an escrow on file) has a closing date, so its buyer
outreach is no longer capped at the shortlist: every reachable local cash buyer and JV partner who has not heard about it gets one pitch,
e-mail first and a text when there is no e-mail route (or the e-mail went unanswered for 24 hours). Daily send priority:

    1. contract blasts (lane LANE, ahead of every other action; full mailbox caps; the conversation rule's per-property hunt cap instead of
       the cross-deal cold cap)
    2. warm seller / buyer replies (REPLY_RESERVE slots per mailbox are kept free of everything below until RESERVE_UNTIL_HOUR ET)
    3. BUYER_HUNT pitches (shortlist of buyer_shortlist.SHORTLIST_SIZE)
    4. cold seller outreach with what is left

Every existing guardrail stays: the per-mailbox caps and gaps, the Telnyx brand cap and pacing, the 48-hour SMS cooldown, one unprompted text
per 24 hours, the conversation store (annoyed, stopped, duplicate body, two buyer pitches a day, one channel a day), the stop lists, the
"Confirmed" non-circumvention gate (no street, ZIP, agent or exact price before it) and the state gate (buy-box only in MI / AL).

Urgency is stated only on a signed deal and only from facts the operator recorded on it (`deal["contract_urgency"]`: walk_start, walk_end,
closing_date as ISO dates); a past date is dropped. Copy never mentions cancelling the contract or any inspection / due-diligence window.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from engine import deal_ledger, desk_state, send_lockdown

LOGGER = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

ENABLED = True                      # tests written before v7.5 pin it off (tests/conftest.py `_pre_v75_defaults`)
SWEEP_EVERY = timedelta(minutes=15)
MATCH_EVERY = timedelta(hours=1)    # the heavier partner / registry match (anthropic_dispo_brain._matched_buyers)
MATCH_SECONDS = 90
LANE = -10.0                        # hunt pitches sit at -1 - points/1000; a contract pitch is always ahead of them
FRONT_LANE = 5.0                    # v8.2.3: buyers whose tag is in the deal's operator `front_tags` go this many lanes ahead
FRONT_TAGS = True
SECOND_CHANNEL_AFTER = timedelta(hours=24)
REPLY_RESERVE = 8                   # v7.6: keep 8 reply slots per mailbox until 6 PM ET (pre-v76 tests pin 2 / 16)
RESERVE_UNTIL_HOUR = 18
KEY_PREFIX = "contract-"            # an SMS idempotency key with this prefix is a buyer_hunt_pitch (engine/sms_gateway._convo_kind)
TRIGGER = "contract_blast"
CLOSED = {"DEAD", "ASSIGNED_CLOSED"}
PITCH_KINDS = {"pitch", "metro_pitch"}
DEAD_STATUSES = {"superseded", "expired"}
EMAIL_ROUTE_LIVE = {"pending", "reserved", "sent", "unknown", "held"}
REVIVE_SKIPS = frozenset({"conversation:cold_cap", "buy_box_mismatch", "conversation:daily_cap"})
# never in a contract pitch: contract cancellation or any inspection / due-diligence window (operator rule)
FORBIDDEN = re.compile(r"\b(?:cancel\w*|terminat\w*|back(?:ing)? out|walk(?:ing)? away|inspection\s+(?:period|deadline|contingency|"
                       r"window|cutoff|cut-off|ends?|expires?)|due diligence|contingenc\w*)\b", re.I)


BUYER_DEADLINE_SCRUB = True     # v8.2.2: buyer copy on a signed deal never names our inspection deadline (operator rule, Dec 17)
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")


def inspection_dates(deal: dict[str, Any], deal_id: str = "") -> list[str]:
    """The spellings of this deal's inspection deadline ("Dec 23", "December 23", "12/23"): from its escrow, else nothing."""
    try:
        from engine import emd_tracker
        rows = emd_tracker.load().get("active_escrows") or []
        key = deal_id or str(deal.get("id") or "")
        street = str(deal.get("street") or "").casefold()
        for e in rows:
            if not isinstance(e, dict) or not e.get("effective_date"):
                continue
            if (key and key in (str(e.get("id") or ""), str(e.get("deal") or ""))) or (street and street == str(e.get("street") or "").casefold()):
                end = emd_tracker.deadlines(e["effective_date"], emd_tracker.inspection_days(e))["end"]
                return [f"{end:%b} {end.day}", f"{end:%B} {end.day}", f"{end.month}/{end.day}"]
    except Exception:                                               # noqa: BLE001 - no escrow on file: the wording rule still applies
        LOGGER.debug("contract_blast: no inspection date for the scrub")
    return []


def scrub_buyer_deadline(text: str, deal: dict[str, Any], deal_id: str = "") -> str:
    """v8.2.2: drop every sentence of a buyer-facing message that names the inspection window / deadline, a cancellation, or the deal's
    inspection end date. Urgency to buyers is the closing cutoff and the offers deadline only (the deal's own disclosure lines)."""
    if not BUYER_DEADLINE_SCRUB or not text:
        return text
    try:
        from engine import send_lockdown
        if not send_lockdown.signed_deal(deal or {}):                # only a signed deal has an inspection deadline to protect
            return text
    except Exception:                                               # noqa: BLE001 - can't tell: scrub (removing a sentence is safe)
        pass
    dates = inspection_dates(deal or {}, deal_id)
    date_re = re.compile(r"\b(?:" + "|".join(re.escape(d) for d in dates) + r")\b", re.I) if dates else None
    out = []
    for line in str(text).split("\n"):
        kept = [s for s in _SENTENCE.findall(line)
                if not (FORBIDDEN.search(s) or re.search(r"\binspection\b[^.!?]*\b(?:deadline|ends?|by)\b", s, re.I)
                        or (date_re and date_re.search(s)))]
        new = "".join(kept).strip() if kept != _SENTENCE.findall(line) else line
        if line.strip() and not new:
            continue
        out.append(new)
    return "\n".join(out)


def _start() -> datetime:
    raw = os.environ.get("CONTRACT_BLAST_START", "2026-12-14T08:30")
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        when = datetime(2026, 12, 14, 8, 30)
    return when if when.tzinfo else when.replace(tzinfo=ET)


def started(now: datetime) -> bool:
    return now >= _start()


def _when(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    if when and when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def contract_deal(deal: dict[str, Any] | None) -> bool:
    """A deal we hold a signed seller contract on that we may market: not closed, not no-wholesaler / no-assignment, buyer marketing
    allowed (or buy-box only) in its state."""
    if not ENABLED or not deal or deal.get("stage") in CLOSED or deal.get("no_wholesalers") or deal.get("no_assignment"):
        return False
    from engine import buyer_shortlist, buyer_targets
    try:
        return bool(buyer_targets.signed(deal)) and buyer_shortlist.marketing(deal) != "none"
    except Exception:                                                # noqa: BLE001 - can't tell = not a contract blast
        return False


# -- urgency (signed deals only, recorded facts only) -------------------------------------------------------------------------------------
def _fmt(day: date, weekday: bool = True) -> str:
    text = f"{day:%b} {day.day}"
    return f"{day:%A} {text}" if weekday else text


def urgency(deal: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The recorded facts still ahead of us: {"walk": (start, end) | None, "closing": date | None}. Empty for anything not signed."""
    if not contract_deal(deal):
        return {"walk": None, "closing": None}
    facts = deal.get("contract_urgency") or {}
    today = now.astimezone(ET).date()
    start, end, closing = _day(facts.get("walk_start")), _day(facts.get("walk_end")), _day(facts.get("closing_date"))
    walk = None
    if start and end and end >= today and end >= start:
        walk = (max(start, today), end)
    return {"walk": walk, "closing": closing if closing and closing >= today else None}


# v8.2.16 (operator 2026-12-18: "We have not authorized a first-come-first-served commitment"): a verified-facts-only deal carries no
# urgency paragraph at all (no walk window, no "first signed assignment takes it"); its own verified lines name the closing.
GUARDED_NO_URGENCY = str(os.environ.get("GUARDED_NO_URGENCY", "on")).strip().lower() not in {"0", "off", "false", "no"}


def _guarded(deal: dict[str, Any]) -> tuple[bool, bool]:
    """v8.2.15: (guarded, closing already stated). A verified-facts-only deal states no deposit term, and no second closing line when its
    own verified lines already name the closing."""
    try:
        from engine import verified_copy
        if not verified_copy.guarded(deal):
            return False, False
        return True, any("closing" in line.lower() for line in verified_copy.marketing_lines(deal))
    except Exception:                                                # noqa: BLE001 - can't tell: treat as guarded, state no terms
        return True, False


def urgency_line(deal: dict[str, Any], now: datetime) -> str:
    """One short paragraph for an e-mail: the walkthrough window with the listing agent, the closing date, first signed assignment wins."""
    u = urgency(deal, now)
    guarded, closing_said = _guarded(deal)
    if guarded and GUARDED_NO_URGENCY:
        return ""                                                    # v8.2.16: verified lines only (no walk window, no first-come terms)
    if closing_said:
        u = {**u, "closing": None}
    parts = []
    if walk := u["walk"]:
        start, end = walk
        parts.append(f"Walkthroughs with the listing agent are {_fmt(start)} only." if start == end else
                     f"Walkthroughs with the listing agent run {_fmt(start)} through {_fmt(end)} only.")
    if u["closing"]:
        parts.append(f"Closing is set for {_fmt(u['closing'])}.")
    if parts:
        parts.append(("Right after the walkthroughs I send title the buyer's signed assignment, and the first buyer with a signed assignment "
                      "and deposit takes it.") if walk else "The first buyer with a signed assignment and deposit takes it.")
        if guarded:
            parts[-1] = parts[-1].replace(" and deposit takes it.", " takes it.")
    line = " ".join(parts)
    return "" if FORBIDDEN.search(line) else line


def urgency_short(deal: dict[str, Any], now: datetime) -> str:
    u = urgency(deal, now)
    guarded, closing_said = _guarded(deal)
    if guarded and GUARDED_NO_URGENCY:
        return ""
    if closing_said:
        u = {**u, "closing": None}
    parts = []
    if walk := u["walk"]:
        start, end = walk
        parts.append(f"Walkthroughs {start:%a} {_fmt(start, False)} only with the listing agent" if start == end else
                     f"Walkthroughs {start:%a} {_fmt(start, False)} to {end:%a} {_fmt(end, False)} with the listing agent")
    if u["closing"]:
        parts.append(f"closing {_fmt(u['closing'], False)}")
    if not parts:
        return ""
    line = ", ".join(parts) + (", and the first signed assignment takes it." if guarded else
                               ", and the first signed assignment with deposit takes it.")
    line = line[0].upper() + line[1:]
    return "" if FORBIDDEN.search(line) else line


# -- copy -----------------------------------------------------------------------------------------------------------------------------
def email_body(deal: dict[str, Any], price: float, now: datetime, *, footer: bool = True) -> str:
    from engine import anthropic_dispo_brain as brain
    from engine import buyer_shortlist
    deal = deal_ledger.apply_canonical_deal_facts(dict(deal or {}))
    if buyer_shortlist.marketing(deal) != "allowed":
        return buyer_shortlist.prewarm_body(deal)                    # MI / AL buy-box only: no urgency, no property facts
    urgent = urgency_line(deal, now)
    body = (f"Hi there,\n\nI have an as-is deal under contract in {brain.teaser_details(deal, price).rstrip('.')}."
            + (f" {urgent}" if urgent else "")
            + '\n\nReply "Confirmed" if you will work through Khatri Acquisitions and will not contact the seller or listing agent directly, '
              "and I'll send the address, photos and walkthrough details right away.")
    return body + ("\n\n" + brain.teaser_footer() if footer else "")


def email_subject(deal: dict[str, Any]) -> str:
    from engine import buyer_shortlist
    if buyer_shortlist.marketing(deal) != "allowed":
        return f"Still buying in {buyer_shortlist.deal_city(deal) or buyer_shortlist.deal_metro(deal)}?"
    from engine.photo_packer import market_label
    return f"As-is deal under contract in {market_label(deal)}"


def sms_body(deal: dict[str, Any], now: datetime) -> str:
    from engine import buyer_shortlist, sms_negotiator
    deal = deal_ledger.apply_canonical_deal_facts(dict(deal or {}))
    if buyer_shortlist.marketing(deal) != "allowed":
        return buyer_shortlist.prewarm_body(deal)
    urgent = urgency_short(deal, now)
    if _guarded(deal)[0]:                                            # v8.2.15: the verified lines only, never the v7.8 "asking $X" pitch
        from engine import anthropic_dispo_brain as brain
        return (f"Hi there, I have an as-is deal under contract in {brain.teaser_details(deal, 0).rstrip('.')}."
                + (f" {urgent}" if urgent else "") + f" {sms_negotiator.SMS_TERMS}")
    if getattr(sms_negotiator, "CONTRACT_COPY_V78", False):
        return sms_negotiator.under_contract_buyer_pitch(deal, urgent=urgent, terms=True)
    return (f"Hi there, I have an as-is deal under contract in {sms_negotiator._teaser(deal)}." + (f" {urgent}" if urgent else "")
            + f" {sms_negotiator.SMS_TERMS}")


def copy_ok(text: str, deal: dict[str, Any]) -> bool:
    """No cancel / inspection wording, no street / ZIP / agent / exact price, no attendance or live-walkthrough wording."""
    from engine import buyer_shortlist, walkthrough_policy
    if FORBIDDEN.search(text) or not buyer_shortlist.safe_for_buyer(text, deal):
        return False
    try:
        return not walkthrough_policy.problems(text)
    except Exception:                                                # noqa: BLE001 - the policy can't answer: nothing goes
        return False


# -- the sweep ------------------------------------------------------------------------------------------------------------------------
def _matched(deal_key: str, deal: dict[str, Any], price: float, now: datetime, *, dry_run: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """The partner queue + warm buyers + registry match, time boxed (it may ask the verifier), at most hourly per deal."""
    last = _when(deal.get("contract_match_at"))
    if last and now - last < MATCH_EVERY and not dry_run:
        return []
    box: dict[str, Any] = {}

    def work():
        try:
            from engine import anthropic_dispo_brain as brain
            box["rows"] = brain._matched_buyers(deal, deal_key, price, now)
        except Exception as exc:                                     # noqa: BLE001 - the shortlist pool still runs
            box["error"] = type(exc).__name__
    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(MATCH_SECONDS)
    if dry_run:
        return list(box.get("rows") or [])
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        if row := doc["deals"].get(deal_key):
            row["contract_match_at"] = now.isoformat()
    return list(box.get("rows") or [])


def _rekey(actions: dict[str, Any], aid: str) -> dict[str, Any]:
    a = actions.pop(aid)
    new = KEY_PREFIX + hashlib.sha256(aid.encode()).hexdigest()[:24]
    a["id"] = new
    actions[new] = a
    return a


def _listing_agent(contact: str) -> bool:
    try:
        from engine import listing_agents
        return bool(contact) and listing_agents.is_listing_agent(contact)
    except Exception:                                                # noqa: BLE001 - unreadable list: treat as an agent (fail closed)
        return True


def _candidates(deal_key: str, deal: dict[str, Any], price: float, now: datetime, *, dry_run: bool = False) -> list[tuple[int, dict[str, Any]]]:
    from engine import buyer_shortlist as bs
    deals = deal_ledger.doc()["deals"]
    everyone = bs.pool(deals, None, now)
    scored = {**deal, "id": deal_key, **({"buyer_price": price} if price else {})}
    by_id = {b["id"]: b for b in everyone}
    out = [(r["points"], {**by_id.get(r["id"], {}), **{k: v for k, v in r.items() if v not in (None, "")}})
           for r in bs.rank(scored, everyone, now, size=None, hunt=True)]
    seen = {str(b.get("email") or "").lower() for _, b in out} | {deal_ledger.digits(b.get("phone")) for _, b in out}
    for email, buyer in _matched(deal_key, deal, price, now, dry_run=dry_run):
        email = str(email or "").lower()
        if email and email not in seen:
            seen.add(email)
            out.append((0, {**buyer, "id": email, "email": email}))
    return out


def sweep(now: datetime, *, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Stage every uncontacted reachable buyer on every signed deal. Sends nothing (desk_dispatch and the SMS worker send under every gate).
    dry_run: count what would be staged, write nothing."""
    out: dict[str, Any] = {"contract_deals": 0, "email_staged": 0, "sms_staged": 0, "sms_routed": 0, "revived": 0, "rekeyed": 0}
    if not ENABLED or not deal_ledger.path().exists():
        return out
    if not started(now) and not dry_run:
        out["waiting_until"] = _start().isoformat()
        return out
    for key, deal in list(deal_ledger.doc()["deals"].items()):
        if not contract_deal(deal):
            continue
        out["contract_deals"] += 1
        last = _when(deal.get("contract_blast_at"))
        if not force and not dry_run and last and now - last < SWEEP_EVERY:
            continue
        try:
            for k, v in _sweep_deal(key, deal, now, dry_run=dry_run).items():
                out[k] = out.get(k, 0) + v
        except Exception as exc:                                     # noqa: BLE001 - one deal never stops the others or the sender
            LOGGER.warning("contract blast failed for %s (%s)", key, type(exc).__name__)
            out["errors"] = out.get("errors", 0) + 1
    return out


def _sweep_deal(key: str, deal: dict[str, Any], now: datetime, *, dry_run: bool = False) -> dict[str, int]:
    from engine import buyer_shortlist as bs
    counts = {"email_staged": 0, "sms_staged": 0, "sms_routed": 0, "revived": 0, "rekeyed": 0}
    price = bs._target_price(deal, now)
    copy = {"kind": "metro_pitch" if bs.marketing(deal) == "allowed" else "pitch", "body": email_body(deal, price, now),
            "subject": email_subject(deal), "text": sms_body(deal, now)}
    if not (copy_ok(email_body(deal, price, now, footer=False), deal) and copy_ok(copy["text"], deal)):
        LOGGER.warning("contract blast copy refused for %s", key)
        return counts
    cands = sorted(_candidates(key, deal, price, now, dry_run=dry_run), key=lambda c: -c[0])
    if dry_run:
        current = _copy(deal_ledger.doc()["deals"].get(key))
        if current and contract_deal(current):
            _stage(current, cands, copy, now, counts)
        return counts
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"].get(key)
        route = _stage(current, cands, copy, now, counts) if current and contract_deal(current) else []
        if current and contract_deal(current):
            current["contract_blast_at"] = now.isoformat()
            current["contract_blast_counts"] = {k: v for k, v in counts.items() if k != "sms_routed"}
            current["priority"] = 0
            if price and not current.get("buyer_price"):
                current["buyer_price"] = int(price)
        snapshot = _copy(current)
    if snapshot:
        try:
            from engine import dispo_launch
            dispo_launch.ensure_launch_pack(key, snapshot, now=now)
        except Exception:  # noqa: BLE001
            LOGGER.warning("dispo launch pack failed for %s", key)
    return _route(key, snapshot, route, now, counts) if snapshot else counts


def stage_for(key: str, cands: list[tuple[int, dict[str, Any]]], now: datetime) -> dict[str, int]:
    """v8.1 item 3: stage the given buyers on one signed deal with the contract blast's own copy and gates (engine.deal_routing)."""
    from engine import buyer_shortlist as bs
    counts = {"email_staged": 0, "sms_staged": 0, "sms_routed": 0, "revived": 0, "rekeyed": 0}
    deal = deal_ledger.doc()["deals"].get(key)
    if not ENABLED or not deal or not contract_deal(deal):
        return counts
    price = bs._target_price(deal, now)
    copy = {"kind": "metro_pitch" if bs.marketing(deal) == "allowed" else "pitch", "body": email_body(deal, price, now),
            "subject": email_subject(deal), "text": sms_body(deal, now)}
    if not (copy_ok(email_body(deal, price, now, footer=False), deal) and copy_ok(copy["text"], deal)):
        return counts
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"].get(key)
        route = _stage(current, cands, copy, now, counts) if current and contract_deal(current) else []
        snapshot = _copy(current)
    return _route(key, snapshot, route, now, counts) if snapshot else counts


def front_tagged(deal: dict[str, Any], buyer: dict[str, Any]) -> bool:
    """v8.2.3: the operator's per-deal `front_tags` (set only by scripts/pin_buyer_price.py --front-tag) put the buyers whose sheet tag
    names one of them at the very front of that deal's contract pitches. Ordering only: every send gate still decides."""
    if not FRONT_TAGS:
        return False
    tags = {str(t).strip().upper() for t in (deal.get("front_tags") or []) if str(t).strip()}
    have = {t.strip().upper() for t in re.split(r"[,;|/]", str(buyer.get("tag") or "")) if t.strip()}
    return bool(tags & have)


def _stage(current: dict[str, Any], cands: list[tuple[int, dict[str, Any]]], copy: dict[str, str], now: datetime,
           counts: dict[str, int]) -> list[dict[str, Any]]:
    """Stage the contract pitches on `current` (mutated in place). -> phone actions to route into the SMS queue."""
    from engine import buyer_shortlist as bs
    from engine import sms_transport
    route: list[dict[str, Any]] = []
    actions = current.setdefault("actions", {})
    buyers = current.setdefault("buyers", {})
    agent = {str(current.get("agent_email") or "").lower(), deal_ledger.digits(current.get("agent_phone"))} - {""}
    # revive pitches the cross-deal cold cap (or the strict price fit, or an earlier daily cap) held, once
    for a in actions.values():
        if (a.get("kind") in PITCH_KINDS and a.get("status") == "skipped" and not a.get("revived_contract")
                and a.get("last_skip") in REVIVE_SKIPS and str(a.get("to") or "").lower() not in agent):
            a.update(status="pending", revived_contract=now.isoformat(), updated=now.isoformat())
            counts["revived"] += 1
    # pending phone pitches staged before v7.5 take the contract key and copy (their SMS conversation kind becomes buyer_hunt_pitch)
    for aid in [aid for aid, a in actions.items() if a.get("kind") == "pitch" and a.get("status") == "pending"
                and "@" not in str(a.get("to") or "") and not aid.startswith(KEY_PREFIX)
                and deal_ledger.digits(a.get("to")) not in agent and not sms_transport.queued(aid)]:
        a = _rekey(actions, aid)
        a.update(body=deal_ledger.clean(copy["text"]), trigger=TRIGGER, lane=min(LANE, float(a.get("lane") or 0)))
        route.append(a)
        counts["rekeyed"] += 1
    email_live: dict[str, dict[str, Any]] = {}
    phones_done: set[str] = set()
    for a in actions.values():
        if a.get("kind") not in PITCH_KINDS or a.get("status") in DEAD_STATUSES:
            continue
        to = str(a.get("to") or "").lower()
        if "@" in to:
            if a.get("status") in EMAIL_ROUTE_LIVE and (to not in email_live or a.get("status") == "sent"):
                email_live[to] = a
        elif d := deal_ledger.digits(to):
            phones_done.add(d)
    for points, b in cands:
        email = str(b.get("email") or "").lower()
        phone = deal_ledger.digits(b.get("phone"))
        if b.get("suppressed") or b.get("do_not_contact") or (email and email in agent) or (phone and phone in agent):
            continue
        if (email and send_lockdown.hand_reason(email)) or (phone and send_lockdown.hand_reason(phone)):
            continue                                                  # v8.2.12: handled by hand on some deal, or operator-only
        row = buyers.get(email) or buyers.get(phone) or {}
        if (not isinstance(row, dict) or row.get("withdrawn") or row.get("passed") or row.get("terms_sent_id")
                or row.get("anti_circumvention_confirmed") or bs.passed({**b, **row}, current)):
            continue
        if _listing_agent(email) or _listing_agent(phone):
            continue
        front = front_tagged(current, b)
        lane = LANE - (FRONT_LANE if front else 0.0) - (points or 0) / 1000
        if front and email in email_live and email_live[email].get("status") == "pending":
            live = email_live[email]
            live["lane"] = min(float(live.get("lane") or 0), lane)     # already staged: move it to the front too
        verdict = str(b.get("email_verdict") or "").upper()
        if "@" in email and verdict not in ("INVALID", "UNDELIVERABLE", "RISKY") and email not in email_live:
            brow = buyers.setdefault(email, {"contact": email})
            brow.update(qualified=True, email=email, name=brow.get("name") or b.get("name"))
            for field in ("email_verdict", "signed_deals_only", "max_price", "excluded_zips", "allowed_zips", "multifamily_only",
                          "min_unit_beds", "phone"):
                if b.get(field) not in (None, "") and brow.get(field) in (None, ""):
                    brow[field] = b[field]
            if not deal_ledger.fits_buyer_hunt(current, brow):
                continue
            a = deal_ledger.enqueue(current, copy["kind"], email, copy["body"], TRIGGER, lane=lane, subject=copy["subject"])
            if a and a.get("status") == "pending":
                email_live[email] = a
                counts["email_staged"] += 1
            continue
        if not phone or phone in phones_done or bs._text_dead(phone):
            continue
        if via := (email_live.get(email) if email else None):           # e-mail first; a text only after 24 h of silence
            sent_at = _when(via.get("updated")) if via.get("status") == "sent" else None
            if not sent_at or now - sent_at < SECOND_CHANNEL_AFTER or (buyers.get(email) or {}).get("replied_at"):
                continue
        prow = buyers.setdefault(phone, {"contact": phone})
        prow.update(qualified=True, phone=phone, name=prow.get("name") or b.get("name"))
        for field in ("signed_deals_only", "max_price", "excluded_zips", "allowed_zips", "multifamily_only", "min_unit_beds"):
            if b.get(field) not in (None, "") and prow.get(field) in (None, ""):
                prow[field] = b[field]
        if not deal_ledger.fits_buyer_hunt(current, prow):
            continue
        a = deal_ledger.enqueue(current, "pitch", phone, copy["text"], TRIGGER, lane=lane)
        if a and a.get("status") == "pending" and not a["id"].startswith(KEY_PREFIX):
            a = _rekey(actions, a["id"])
        if a:
            phones_done.add(phone)
            route.append(a)
            counts["sms_staged"] += 1
    # every other pending buyer pitch on a signed deal moves into the contract lane (still behind the new wave's best points)
    for a in actions.values():
        if (a.get("kind") in PITCH_KINDS and a.get("status") == "pending" and str(a.get("to") or "").lower() not in agent
                and float(a.get("lane") or 0) > LANE):
            a["lane"] = LANE
    return route


def _copy(value: Any) -> Any:
    import copy
    return copy.deepcopy(value)


def _route(key: str, deal: dict[str, Any], route: list[dict[str, Any]], now: datetime, counts: dict[str, int]) -> dict[str, int]:
    """Phone pitches go straight into the SMS queue (the SMS worker sends them under the brand cap and every text gate), so a text never
    waits for an e-mail mailbox with room."""
    from engine import desk_dispatch, sms_transport
    for a in route:
        try:
            queued = sms_transport.enqueue_action(deal, a, now)
            if queued or sms_transport.queued(a["id"]):
                desk_dispatch.finish(key, a["id"], "routed_sms", "", "telnyx", now)
                counts["sms_routed"] += 1
        except Exception as exc:                                     # noqa: BLE001 - desk_dispatch routes it on its next pass
            LOGGER.info("contract text not routed (%s)", type(exc).__name__)
    return counts


def pending(deals: dict[str, Any] | None = None) -> int:
    """Contract pitches still waiting to go (e-mail: pending in the ledger)."""
    deals = deal_ledger.doc()["deals"] if deals is None else deals
    return sum(1 for d in deals.values() if contract_deal(d)
               for a in (d.get("actions") or {}).values() if a.get("kind") in PITCH_KINDS and a.get("status") == "pending")


# -- the reply reserve ----------------------------------------------------------------------------------------------------------------
def reserve_active(now: datetime) -> bool:
    return bool(REPLY_RESERVE) and now.astimezone(ET).hour < RESERVE_UNTIL_HOUR


def cap_for(account_id: str, caps: dict[str, int], now: datetime, *, contract: bool = False) -> int:
    """The cold cap a send of this priority may use: a contract pitch the whole cap; anything below warm replies leaves REPLY_RESERVE."""
    cap = int(caps.get(account_id, 0) or 0)
    return cap if contract or not reserve_active(now) else max(0, cap - REPLY_RESERVE)


def reserve_filter(accounts: list[Any], used: dict[str, int], caps: dict[str, int], now: datetime) -> list[Any]:
    """Mailboxes that may still take a cold seller e-mail or a partner note with the reply reserve held back."""
    return [a for a in accounts if used.get(a.id, 0) < cap_for(a.id, caps, now)]


# -- CLI --------------------------------------------------------------------------------------------------------------------------------
def report(now: datetime) -> dict[str, Any]:
    """Counts only: per signed deal, staged / pending / sent pitches by channel and what a sweep at `now` would add."""
    deals = deal_ledger.doc()["deals"]
    rows = {}
    for key, deal in deals.items():
        if not contract_deal(deal):
            continue
        c: dict[str, int] = {}
        for a in (deal.get("actions") or {}).values():
            if a.get("kind") not in PITCH_KINDS:
                continue
            ch = "email" if "@" in str(a.get("to") or "") else "sms"
            c[f"{ch}_{a.get('status')}"] = c.get(f"{ch}_{a.get('status')}", 0) + 1
        rows[key] = {"actions": c, "would_add": _sweep_deal(key, deal, now, dry_run=True)}
    return rows


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    p = argparse.ArgumentParser(description="v7.5 contract blast (counts only)")
    p.add_argument("--status", action="store_true")
    p.add_argument("--sweep", action="store_true", help="stage now (respects CONTRACT_BLAST_START)")
    p.add_argument("--now", help="ISO time (Eastern when naive) for --status")
    args = p.parse_args(argv)
    now = datetime.now(timezone.utc)
    if args.now:
        now = datetime.fromisoformat(args.now)
        now = now if now.tzinfo else now.replace(tzinfo=ET)
    if args.sweep:
        print(json.dumps(sweep(now, force=True)))
    else:
        print(json.dumps(report(now), indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
