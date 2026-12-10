"""Walkthrough rescue (v5.7 item 1).

The operator works from a laptop and a phone and never walks a house. On 2026-12-09 the SMS desk offered "Thursday at 2 PM" to about 26
listing agents with no one lined up to walk; several agreed. This module keeps one row per deal in `walkthroughs.db` (the SMS state dir,
git-ignored) and runs the rescue:

1. backfill(): every in-person slot we offered or an agent agreed to, read from the SMS history (our texts and their replies) and the deal
   ledger, becomes a row: proposed (we offered, no yes yet) or confirmed (they said yes, or named their own time).
2. tick(): before T-20h each open slot is offered to matched buyers in that metro (a redacted teaser behind the "Confirmed" gate, asking
   them to walk it at that slot). A buyer who books the slot becomes the walker (set_walker) and the agent gets the buyer's first name and
   arrival window. With no walker at T-20h, ONE text to the agent asks for a recorded video or the same time Monday (RESCUE). One
   reschedule per house: a second miss asks for the recorded video only (VIDEO_ONLY).
3. on_agent_reply(): their answer to the rescue text: "video" closes it as a recorded video; "Monday" moves the slot and the buyer fill starts
   again.
4. walk_ask(): what every SMS / e-mail answer says instead of proposing an in-person slot with no walker: the recorded video by default, and
   "my cash buyer can walk it on the lockbox" only when a buyer in that metro is on file.

Nothing here signs or binds anything. Texts go through sms_transport.send_reply (the agent's own live thread: every gate, debounce and
brake) and buyer e-mails through the deal ledger's action queue (desk_dispatch: the cold-mail gates).
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

RULE = True                         # tests written before v5.7 pin this off (tests/conftest.py)
RESCUE_HOURS = 20
ARRIVAL_MINUTES = 15
# v6.2c-2 (operator 2026-12-10): never a live walkthrough, FaceTime included: a RECORDED video, or our cash buyer on the lockbox.
from engine.walkthrough_policy import VIDEO_ONLY_LINE as VIDEO_ASK, VIDEO_OR_BUYER_LINE as BUYER_ASK, VIDEO_THANKS  # noqa: E402,F401
# v6.8 (2026-12-10): no invented excuse ("Something came up on my side") and nobody "can't make it": say what is true.
RESCUE = ("Before {day}, could the seller send a short recorded phone video of each room plus the roof, furnace, water heater and "
          "basement? If a showing is still needed, could it move to Monday at the same time?")
VIDEO_ONLY = ("Could you send a short recorded phone video of each room plus the roof, furnace, water heater and basement? "
              "That lets me firm up my numbers without a showing.")
WALKER_TEXT = "My buying partner{first} will walk it {when}, arriving between {start} and {end}. Thanks for setting it up."
MONDAY_THANKS = "Thanks for holding Monday at {time}. A short recorded phone video sent here before then works too."
STRICT = True                       # v6.8: no row from our own offer unless they agreed; declines drop it (fixtures before v6.8 pin it off)

_SLOT_OUT = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|tomorrow)\s+at\s+(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(am|pm)\b", re.I)
_AGREE = re.compile(r"^\s*(?:yes|yep|yeah|sure|ok(?:ay)?|sounds good|works|that works|confirmed|perfect|great)\b|"
                    r"\b(?:all set|see you|meet you|i can meet|i'?ll meet|open it up|i can show|works for me|that works|we can schedule|"
                    r"can have someone there)\b", re.I)
_DECLINE = re.compile(r"\b(?:no|not available|can'?t|cannot|won'?t work|doesn'?t work|not (?:a )?good)\b", re.I)
_ALT_TIME = re.compile(r"\b(1[0-2]|0?[1-9])(?::?([0-5]\d))?\s*(am|pm)?\b", re.I)
_VIDEO_YES = re.compile(r"\b(?:video|facetime|face time|zoom|duo|whatsapp)\b", re.I)
_MONDAY = re.compile(r"\bmonday\b|\bmon\b", re.I)
_WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()


# -- storage --------------------------------------------------------------------------------------------------------------------------------
def path() -> Path:
    from engine import sms_transport
    return Path(sms_transport.root()) / "walkthroughs.db"


@contextmanager
def _db(p: Path | None = None):
    p = p or path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS walkthroughs(
            deal_id TEXT PRIMARY KEY, agent_phone TEXT, agent_email TEXT, slot TEXT, walker TEXT, walker_name TEXT,
            status TEXT NOT NULL, reschedules INTEGER NOT NULL DEFAULT 0, rescue_sent_at TEXT, pitched TEXT NOT NULL DEFAULT '[]',
            agent_told_at TEXT, source TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        yield con
        con.commit()
    finally:
        con.close()


def rows(status: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    with _db() as con:
        found = [dict(r) for r in con.execute("SELECT * FROM walkthroughs ORDER BY slot")]
    return [r for r in found if status is None or r["status"] in status]


def get(deal_id: str) -> dict[str, Any] | None:
    with _db() as con:
        r = con.execute("SELECT * FROM walkthroughs WHERE deal_id=?", (deal_id,)).fetchone()
    return dict(r) if r else None


def upsert(deal_id: str, now: datetime, **fields: Any) -> dict[str, Any]:
    """Insert or update one row. A row that is done (video / walked) is never reopened by a backfill."""
    with _db() as con:
        r = con.execute("SELECT * FROM walkthroughs WHERE deal_id=?", (deal_id,)).fetchone()
        if r is None:
            row = {"deal_id": deal_id, "agent_phone": "", "agent_email": "", "slot": "", "walker": "", "walker_name": "",
                   "status": "proposed", "reschedules": 0, "rescue_sent_at": None, "pitched": "[]", "agent_told_at": None,
                   "source": "", "created_at": now.isoformat(), "updated_at": now.isoformat()}
            row.update({k: v for k, v in fields.items() if v is not None})
            con.execute(f"INSERT INTO walkthroughs({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
            return row
        row = dict(r)
        row.update({k: v for k, v in fields.items() if v is not None}, updated_at=now.isoformat())
        con.execute(f"UPDATE walkthroughs SET {','.join(f'{k}=?' for k in row if k != 'deal_id')} WHERE deal_id=?",
                    [v for k, v in row.items() if k != "deal_id"] + [deal_id])
        return row


# -- what to say instead of a slot ----------------------------------------------------------------------------------------------------------
def has_metro_buyer(deal: dict[str, Any]) -> bool:
    try:
        return bool(metro_buyers(deal))
    except Exception:                                           # noqa: BLE001 - an unreadable registry never claims a buyer
        return False


def walk_ask(deal: dict[str, Any], now: datetime) -> str:
    """The walkthrough question for a thread: a booked walker's slot, else the video walk (plus "my buyer can walk it" only when a buyer
    in that metro is on file). Never an in-person time with nobody to walk it."""
    row = get(str(deal.get("id") or "")) if deal.get("id") else None
    if row and row.get("walker") and row.get("slot"):
        when = datetime.fromisoformat(row["slot"])
        if when > now:
            return f"My buying partner can walk it {_when(when)}. Does that still work?"
    from engine import walkthrough_policy                         # v6.7: the listing already shows photos: no video ask (listing_media)
    known = {k for k, v in (deal.get("facts") or {}).items() if v}
    return walkthrough_policy.line(deal, has_buyer=has_metro_buyer(deal), known=known)


# -- backfill --------------------------------------------------------------------------------------------------------------------------------
def _zone(deal):
    from engine import outreach_policy
    return outreach_policy.zone_for(deal)


def _slot_from_out(text: str, at: datetime, zone) -> datetime | None:
    m = _SLOT_OUT.search(text or "")
    if not m or not zone:
        return None
    local = at.astimezone(zone)
    word = m[1].lower()
    days = 1 if word == "tomorrow" else (_WEEKDAYS.index(word) - local.weekday()) % 7
    hour = int(m[2]) % 12 + (12 if m[4].lower() == "pm" else 0)
    when = datetime.combine(local.date() + timedelta(days=days), datetime.min.time(), zone).replace(hour=hour, minute=int(m[3] or 0))
    return when if when > at else when + timedelta(days=7)


def _when_named_day(text: str) -> bool:
    """Their message names a day (weekday, date, ordinal): a time in it belongs to THAT day, never to the day we proposed."""
    from engine import deal_ledger
    return bool(deal_ledger._DAY_WORD.search(text) or deal_ledger._ISO_DATE.search(text) or deal_ledger._MONTH_DAY.search(text)
                or deal_ledger._SLASH_DATE.search(text) or deal_ledger._ORDINAL.search(text))


def _alt_time(text: str, slot: datetime) -> datetime | None:
    """An agent's "1 or 130", "at 2:30?", "130 Thursday", "1pm" read against our proposed day: the first afternoon-ish clock time."""
    for m in _ALT_TIME.finditer(text or ""):
        raw_h, raw_m, ampm = m[1], m[2], (m[3] or "").lower()
        if not raw_m and not ampm and len(m[0]) < 3 and not re.search(r"\bat\s*$|\bor\s*$", text[:m.start()], re.I) and not re.search(r"^\s*(?:or|pm|am)", text[m.end():], re.I):
            if not re.fullmatch(r"\s*\d{1,2}\s*", text or ""):
                continue
        hour = int(raw_h)
        if ampm == "pm" or (not ampm and 1 <= hour <= 6):
            hour = hour % 12 + 12
        elif ampm == "am":
            hour = hour % 12
        if not 8 <= hour <= 18:
            continue
        return slot.replace(hour=hour, minute=int(raw_m or 0))
    return None


def _when_stored(value: Any) -> datetime | None:
    """A stored timestamp as an aware datetime: ISO text (a trailing Z, a naive value read as UTC), epoch seconds or milliseconds
    (int / float / digit text). NULL or anything unreadable -> None, so the caller skips that row (2026-12-09 on the VM: a numeric
    sms_history.at raised "fromisoformat: argument must be str" inside sms_gateway.work and took the SMS worker down)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and re.fullmatch(r"\s*\d{9,13}(?:\.\d+)?\s*", value)):
            number = float(value)
            if number > 1e11:                                   # milliseconds
                number /= 1000.0
            return datetime.fromtimestamp(number, timezone.utc)
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if not isinstance(value, str) or not value.strip():
            return None
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def backfill(now: datetime, *, sms_db: Path | None = None) -> dict[str, int]:
    """Every in-person slot we offered (or an agent agreed to) on a live deal becomes a row. Re-running adds nothing and never reopens a
    row that is done. -> counts only."""
    from engine import deal_ledger, sms_transport, text_rules
    deals = deal_ledger.doc()["deals"]
    by_phone: dict[str, list[dict[str, Any]]] = {}
    for d in deals.values():
        p = deal_ledger.digits(d.get("agent_phone"))
        if p:
            by_phone.setdefault(p[-10:], []).append(d)
    p = sms_db or Path(sms_transport.root()) / "sms_compliance.db"
    events: dict[str, list[tuple[datetime, str, str]]] = {}
    if p.exists():
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(sms_history)")}
            where = " WHERE direction='out'" if "direction" in cols else ""
            for phone, body, at in con.execute("SELECT phone, body, at FROM sms_history" + where):
                if (when := _when_stored(at)) is not None and phone:
                    events.setdefault(deal_ledger.digits(phone)[-10:], []).append((when, "out", body or ""))
            for phone, body, at in con.execute("SELECT from_phone, text, received_at FROM inbound"):
                if (when := _when_stored(at)) is not None and phone:
                    events.setdefault(deal_ledger.digits(phone)[-10:], []).append((when, "in", body or ""))
        finally:
            con.close()
    counts = {"proposed": 0, "confirmed": 0, "skipped": 0}
    agreed: dict[str, str] = {}
    answered_deals: set[str] = set()
    for phone, items in events.items():
        candidates = by_phone.get(phone) or []
        if len(candidates) != 1:
            counts["skipped"] += bool(candidates)
            continue
        deal = candidates[0]
        if deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED", "UNDER_CONTRACT"}:
            continue
        zone = _zone(deal)
        slot, status, source = None, "", ""
        answered = False                                        # v6.2c-3: our own offer of a time is never a row until the agent answers it
        for at, direction, body in sorted(items, key=lambda t: t[0]):
            if direction == "out":
                s = _slot_from_out(body, at, zone)
                if s:
                    slot, status, source = s, status or "proposed", "sms_out"
                    answered = False
                continue
            if slot is None:
                continue
            if STRICT and source == "sms_out" and status == "proposed":
                # v6.8: our offered time becomes a row only when they AGREED to it (a bare "No sorry" or an unrelated question is not)
                if text_rules.WALK_DECLINE.search(body) and not deal_ledger.slot(body, at, zone):
                    slot, status, source, answered = None, "", "", False
                    continue
                if not ((_AGREE.search(body) and not text_rules.WALK_DECLINE.search(body)) or deal_ledger.slot(body, at, zone)
                        or (re.search(r"\b(?:could we make it|how about|at)\b", body, re.I) and _alt_time(body, slot))):
                    continue
            answered = True
            # v6.2 step 3c: confirmed only when they wrote a day and a time AND said yes; their own day + time without a yes is a proposal;
            # a time with no day is read against our day only as a proposal; a weekday that disagrees with the date keeps the date (flagged)
            explicit = deal_ledger.slot(body, at, zone)
            _when, flag = deal_ledger.parse_day_time(body, at, zone)
            if explicit and deal_ledger.confirmed_slot(body, at, zone):
                slot, status, source = explicit, "confirmed", "sms_in" + (f":{flag}" if flag else "")
            elif explicit:
                slot, status, source = explicit, "proposed", "sms_in" + (f":{flag}" if flag else "")
            elif re.search(r"\b(?:could we make it|how about|at)\b", body, re.I) and (alt := _alt_time(body, slot)) and not _when_named_day(body):
                slot, status = alt, "proposed"
        if slot and source == "sms_out" and not answered:
            slot = None                                         # we offered a time and they never wrote back: nothing to rescue
        if (deal.get("sms_walkthrough_slot") and not slot and (stored := _when_stored(deal["sms_walkthrough_slot"])) is not None
                and (not STRICT or (deal.get("sms_walkthrough_confirmed") and deal.get("sms_walkthrough_confirmed_by")))):
            # v6.8: a slot on the ledger with no agent message behind it (a bare flag) is not a walkthrough anyone agreed to
            slot, status, source = stored, "confirmed" if deal.get("sms_walkthrough_confirmed") else "proposed", "ledger"
        if slot:
            answered_deals.add(deal["id"])
        if not slot or slot <= now:
            continue
        current = get(deal["id"])
        if current and current["status"] in {"done", "video", "walker_booked", "rescheduled"}:
            continue
        upsert(deal["id"], now, agent_phone=phone, agent_email=str(deal.get("agent_email") or ""), slot=slot.isoformat(),
               status=status, source=source)
        counts[status] += 1
        if status == "confirmed" and (not STRICT or source != "ledger"):
            agreed[deal["id"]] = slot.isoformat()
    # v6.2c-3: rows an earlier backfill made from our own unanswered text are retired, so no rescue text goes about them
    counts["dropped"] = 0
    for row in rows(("proposed",) + (("confirmed",) if STRICT else ())):
        d = deals.get(row["deal_id"]) or {}
        stale = row.get("source") in ({"sms_out", "ledger"} if STRICT else {"sms_out"}) and row["deal_id"] not in answered_deals
        if STRICT and row["status"] == "confirmed":
            stale = row.get("source") == "ledger" and not d.get("sms_walkthrough_confirmed_by")
        if STRICT and (d.get("stage") == "DEAD" or d.get("walk_declined_at")):
            stale = True                                        # v6.8: a dead deal or a declined walkthrough gets no rescue text
        if stale:
            upsert(row["deal_id"], now, status="dropped")
            counts["dropped"] += 1
    if agreed:                                                  # the buyer flow books against the deal's own slot
        from engine import desk_state
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for deal_id, when in agreed.items():
                if deal_id in doc["deals"]:
                    doc["deals"][deal_id].update(sms_walkthrough_slot=when, sms_walkthrough_confirmed=True,
                                                 **({"sms_walkthrough_confirmed_by": doc["deals"][deal_id].get(
                                                     "sms_walkthrough_confirmed_by") or "backfill:sms_in"} if STRICT else {}))
    return counts


# -- buyers ----------------------------------------------------------------------------------------------------------------------------------
def walker_file() -> Path:
    from engine import sms_transport
    return Path(sms_transport.root()) / "walkthrough_walkers.json"


def metro_buyers(deal: dict[str, Any]) -> list[dict[str, Any]]:
    """Buyers on file for this deal's metro: the operator's own list first (state/walkthrough_walkers.json, {"Fort Wayne, IN": [contact,
    ...]}: a contact is an e-mail or phone in the buyer registry), then the registry's local buyers. Never a withdrawn or stopped one."""
    from engine import anthropic_dispo_brain as brain, deal_ledger
    registry = [r for r in brain.registry() if not r.get("do_not_contact")]
    chosen: list[dict[str, Any]] = []
    try:
        wanted = json.loads(walker_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        wanted = {}
    city = str(deal.get("city") or "").strip().casefold()
    state = str(deal.get("state") or "").strip().casefold()
    for metro, contacts in (wanted or {}).items():
        m_city, _, m_state = str(metro).partition(",")
        if m_city.strip().casefold() != city or (m_state.strip() and m_state.strip().casefold() != state):
            continue
        for contact in contacts or []:
            key = str(contact).strip().casefold()
            for r in registry:
                if key and key in {str(r.get("email") or "").casefold(), deal_ledger.digits(r.get("phone"))[-10:]}:
                    chosen.append(r)
    for r in registry:
        if r not in chosen and brain.local(r, deal) and str(r.get("state") or deal.get("state") or "").upper()[:2] in ("", str(deal.get("state") or "").upper()):
            chosen.append(r)
    return chosen


def _first(name: Any) -> str:
    """A person's first name, or "" (a company, a role, an empty name): callers greet "Hi there," and never print a role as a name (v6.2 step 3b)."""
    from engine import human_copy
    raw = str(name or "").strip()
    if not raw or re.search(r"\b(?:llc|inc|group|homes|properties|capital|partners?|buyers?|investments?|realty|holdings|ventures)\b", raw, re.I):
        return ""
    got = human_copy.first_name(raw, fallback="")
    return got if got and not human_copy.greeting_problem(f"Hi {got},") and not got.endswith(" Team") else ""


def _hi(name: Any) -> str:
    first = _first(name)
    return f"Hi {first}," if first else "Hi there,"


def _when(slot: datetime) -> str:
    return f"{slot:%A at %I:%M %p}".replace(" at 0", " at ").replace(":00 ", " ")


PITCH_LIMIT = 5                     # buyers asked per slot (the operator's own list first)


def pitch_buyers(row: dict[str, Any], now: datetime, gateway=None) -> int:
    """Ask the metro's buyers (redacted: city, beds, no street, ZIP, agent or exact price) to walk it at the slot, behind the Confirmed
    gate. E-mail when the buyer has a verified address (desk_dispatch sends it through the cold-mail gates); a phone-only buyer gets a
    program text (sms_transport.send_program_text: SMS_DIRECT_B2B consent, quiet hours, brakes), else the hand-send list."""
    from engine import desk_state, deal_ledger, outreach_policy, sms_negotiator, sms_transport
    slot = datetime.fromisoformat(row["slot"])
    pitched = set(json.loads(row.get("pitched") or "[]"))
    texts: list[tuple[str, str, str]] = []
    sent = 0
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"].get(row["deal_id"])
        if not deal:
            return 0
        teaser = sms_negotiator._teaser(deal)
        zone = _zone(deal)
        for buyer in metro_buyers(deal):
            if len(pitched) >= PITCH_LIMIT:
                break
            email = str(buyer.get("email") or "").strip().lower()
            phone = deal_ledger.digits(buyer.get("phone"))
            dest = email if email and buyer.get("email_verdict", "SAFE_TO_EMAIL") == "SAFE_TO_EMAIL" else phone
            if not dest or dest in pitched or dest == deal.get("agent_email") or phone and phone == deal_ledger.digits(deal.get("agent_phone")):
                continue
            b = deal.setdefault("buyers", {}).setdefault(dest, {"contact": dest, "name": buyer.get("name")})
            if b.get("withdrawn"):
                continue
            body = (f"{_hi(buyer.get('name'))} I have an early lead in {teaser}. Could you walk it {_when(slot)} with the "
                    f"listing agent? {sms_negotiator.SMS_TERMS}")
            outreach_policy.anti_circumvention_guard(body, deal, b)
            if dest == email:
                deal_ledger.enqueue(deal, "pitch", dest, body, f"walk:{row['slot']}", lane=1,
                                    subject=f"Walk an as-is house in {deal.get('city') or deal.get('market')}?")
            elif gateway is not None and zone:
                texts.append((phone, body, f"walk-pitch-{row['deal_id']}-{phone[-10:]}-{row['slot']}"))
            else:
                action = deal_ledger.enqueue(deal, "pitch", dest, body, f"walk:{row['slot']}", lane=1)
                if action:
                    sms_transport.enqueue_action(deal, action, now)
            pitched.add(dest)
            sent += 1
    for phone, body, key in texts:
        status, number = sms_transport.send_program_text(gateway, phone, body, key, now, zone)
        if status in {"sent", "queued", "accepted", "delivered"}:
            sms_transport.bind(phone, row["deal_id"], "buyer", phone)
            with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
                b = doc["deals"][row["deal_id"]].setdefault("buyers", {}).setdefault(phone, {"contact": phone})
                b.update(sms_terms_id=key, sms_terms_from=number)           # a bare "Confirmed" back refers to these terms
        elif status in {"deferred", "rejected", "no_consent"}:
            pitched.discard(phone)
    upsert(row["deal_id"], now, pitched=json.dumps(sorted(pitched)))
    return sent


def buyer_said_yes(deal_id: str, contact: str, name: str, text: str, now: datetime, *, confirmed: bool) -> bool:
    """A buyer who agreed to our terms (Confirmed) and says yes to walking it at the open slot becomes the walker."""
    row = get(deal_id)
    if not (confirmed and row and row["status"] in {"confirmed", "rescheduled", "proposed"} and row.get("slot")):
        return False
    if row.get("walker") or not _AGREE.search(text) or (_DECLINE.search(text) and not re.search(r"\bno problem\b", text, re.I)):
        return False
    slot = datetime.fromisoformat(row["slot"])
    if slot <= now:
        return False
    set_walker(deal_id, contact, name, slot, now)
    return True


def set_walker(deal_id: str, buyer_contact: str, buyer_name: str, slot: datetime, now: datetime) -> dict[str, Any] | None:
    """A buyer booked the slot: they walk it. The agent text (tell_agent) goes on the next tick."""
    row = get(deal_id)
    if not row:
        return None
    if row.get("slot"):
        slot = slot.astimezone(datetime.fromisoformat(row["slot"]).tzinfo)       # keep the house's local time
    return upsert(deal_id, now, walker=buyer_contact, walker_name=_first(buyer_name), slot=slot.isoformat(), status="walker_booked")


# -- texts to the agent ----------------------------------------------------------------------------------------------------------------------
def _anchor(gateway, phone: str):
    """The agent's latest inbound text (send_reply answers in that live thread)."""
    with gateway.ledger._db() as db:
        r = db.execute("SELECT event_id FROM inbound WHERE from_phone LIKE ? ORDER BY received_at DESC LIMIT 1", ("%" + phone[-10:],)).fetchone()
    return gateway.ledger.inbound_message(r["event_id"]) if r else None


def _text_agent(gateway, row: dict[str, Any], body: str, key: str, now: datetime) -> str:
    from engine import sms_transport
    anchor = _anchor(gateway, row["agent_phone"])
    if anchor is None or now - anchor.received_at >= timedelta(hours=24):
        return "no_live_thread"
    if sms_transport.recent_outbound(gateway, anchor.from_phone, now):      # v5.7: one unprompted text per thread per 10 minutes
        return "busy"
    try:
        status, _ = sms_transport.send_reply(gateway, anchor, body, key=key)
    except RuntimeError:                                        # the reply budget / campaign slot is busy: the next tick tries again
        return "busy"
    return status


def tick(gateway, now: datetime) -> dict[str, int]:
    """Buyer fill before T-20h, the walker's name to the agent, the one rescue text at T-20h. -> counts only."""
    counts = {"pitched": 0, "agent_told": 0, "rescued": 0, "video_only": 0, "no_live_thread": 0}
    for row in rows(("proposed", "confirmed", "rescheduled", "walker_booked")):
        slot = datetime.fromisoformat(row["slot"]) if row.get("slot") else None
        if not slot or slot <= now:
            if row["status"] == "walker_booked" and slot:
                upsert(row["deal_id"], now, status="done")
            continue
        left = slot - now
        if STRICT and row["status"] != "walker_booked":
            d = _deal(row)
            if d.get("stage") == "DEAD" or d.get("walk_declined_at"):
                upsert(row["deal_id"], now, status="dropped")      # v6.8: never chase a walkthrough they declined or a dead deal
                continue
        if row["status"] == "walker_booked":
            if not row.get("agent_told_at"):
                end = slot + timedelta(minutes=ARRIVAL_MINUTES)
                body = WALKER_TEXT.format(first=(" " + _first(row.get("walker_name"))) if _first(row.get("walker_name")) else "", when=_when(slot),
                                          start=f"{slot:%I:%M %p}".lstrip("0"), end=f"{end:%I:%M %p}".lstrip("0"))
                status = _text_agent(gateway, row, body, f"walk-told-{row['deal_id']}-{row['slot']}", now)
                if status in {"sent", "duplicate"}:
                    upsert(row["deal_id"], now, agent_told_at=now.isoformat())
                    counts["agent_told"] += 1
                elif status == "no_live_thread":
                    counts["no_live_thread"] += 1
            continue
        if left > timedelta(hours=RESCUE_HOURS):
            if row["status"] in {"confirmed", "rescheduled"}:          # an agent's yes is filled with a buyer first; an unanswered offer is not
                counts["pitched"] += pitch_buyers(row, now, gateway)
            continue
        if not row.get("rescue_sent_at"):
            second = int(row.get("reschedules") or 0) >= 1          # one reschedule per house: a second miss = the video walk only
            body = VIDEO_ONLY if second else RESCUE.format(day=f"{slot:%A}")
            status = _text_agent(gateway, row, body, f"walk-rescue-{row['deal_id']}-{row['slot']}", now)
            if status in {"sent", "duplicate"}:
                upsert(row["deal_id"], now, rescue_sent_at=now.isoformat(), status="video_offered" if second else "rescue_sent")
                counts["video_only" if second else "rescued"] += 1
            elif status == "no_live_thread" and not row.get("agent_told_at"):
                counts["no_live_thread"] += 1
                _alert_no_thread(row, now)
                upsert(row["deal_id"], now, agent_told_at="alerted")
    return counts


def _deal(row: dict[str, Any]) -> dict[str, Any]:
    from engine import deal_ledger
    return deal_ledger.doc()["deals"].get(row["deal_id"]) or {}


def _alert_no_thread(row: dict[str, Any], now: datetime) -> None:
    """An agent whose last text is more than 24 hours old can't be texted by software: the operator gets the exact text to send."""
    from engine import desk_alerts
    deal = _deal(row)
    slot = datetime.fromisoformat(row["slot"])
    with _suppress():
        desk_alerts.emit("CALL-NOW", f"walk-rescue {row['deal_id']}",
                         f"Walkthrough {_when(slot)} at {deal.get('street')} has no walker and the agent's text thread is older than 24 hours.\n"
                         f"Text the agent at ...{row['agent_phone'][-4:]} (full number on the deal): "
                         + RESCUE.format(day=f"{slot:%A}"))


@contextmanager
def _suppress():
    try:
        yield
    except (OSError, ValueError, RuntimeError):
        pass


# -- the agent's answer ----------------------------------------------------------------------------------------------------------------------
def on_agent_reply(deal_id: str, text: str, now: datetime) -> str | None:
    """After our rescue text: "video" -> the video walk (done); "Monday" -> the same time Monday, one reschedule, the buyer fill starts
    again. Returns the reply to send, or None when the message is not an answer to it."""
    row = get(deal_id)
    if not row or row["status"] not in {"rescue_sent", "video_offered"}:
        return None
    slot = datetime.fromisoformat(row["slot"])
    if _VIDEO_YES.search(text) or (row["status"] == "video_offered" and _AGREE.search(text)):
        upsert(deal_id, now, status="video")
        return VIDEO_THANKS
    if _MONDAY.search(text) and row["status"] == "rescue_sent":
        monday = slot + timedelta(days=(7 - slot.weekday()) % 7 or 7)
        upsert(deal_id, now, slot=monday.isoformat(), status="rescheduled", reschedules=int(row.get("reschedules") or 0) + 1,
               pitched="[]", rescue_sent_at="", agent_told_at="")
        return MONDAY_THANKS.format(time=f"{monday:%I:%M %p}".lstrip("0").replace(":00 ", " "))
    return None


def report(now: datetime) -> list[dict[str, Any]]:
    out = []
    for r in rows():
        d = _deal(r)
        out.append({"deal": r["deal_id"][:10], "city": d.get("city"), "state": d.get("state"), "slot": r["slot"], "status": r["status"],
                    "walker": bool(r.get("walker")), "pitched": len(json.loads(r.get("pitched") or "[]")),
                    "reschedules": r["reschedules"], "rescue_sent": bool(r.get("rescue_sent_at"))})
    return out


def _hook(now: datetime) -> dict[str, int]:
    """One manual pass (`--tick`): the SMS service runs the same work every 5 minutes (sms_gateway lifespan worker)."""
    from core.config import load_dotenv
    from engine import sms_gateway
    load_dotenv()
    gateway = sms_gateway.SMSGateway.from_env()
    return {**backfill(now), **tick(gateway, now)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--tick", action="store_true")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    if a.backfill:
        print(json.dumps(backfill(now)))
    if a.tick:
        print(json.dumps(_hook(now)))
    if a.report or not (a.backfill or a.tick):
        print(json.dumps(report(now), indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
