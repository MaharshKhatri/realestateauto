"""v6.6 Part E: the salvage job. Every thread with an inbound message in the last 45 days (11 mailboxes INBOX + Spam, Telnyx and Google Voice,
through the one conversation memory of engine/conversation.py), grouped by person and then by property, gets exactly ONE verdict:

    SALVAGE       score >= 60, the ball is with us: one short, specific apology + their own facts restated + the one useful next thing
    ALREADY_FINE  we answered their latest message well (no re-ask, no generic filler) and the ball is with them: nothing sent
    WATCH         35-59: nothing sent; they get the normal engine when they write
    HOPELESS      < 35, or a stop / hostile / sold / "no wholesalers" / pass / under contract with no backup interest: nothing sent, the
                  person stays quiet 60 days (conversation.may_send refuses every unprompted touch)
    NEEDS_YOU     a number, a contract or a legal answer is needed, or the state can't be cleared: one alert, nothing sent

Score 0-100 (each component is printed): +30 they gave a fact or a number, +20 the listing still reads live, +15 their last tone is neutral
or positive, +15 our ceiling is at or above their number (or no number yet), +10 they asked a question we never answered, +10 fewer than 3
of our messages in a row; -40 annoyed, -30 we re-asked a slot they had answered, -20 per unanswered bump beyond the first.

Sending: one salvage per person, ever, from the owner mailbox, in their thread, 3-8 minutes apart, at most 25 a day (the rest roll to the
next day in score order), through conversation.may_send(kind="salvage"), the state gate, the copy linter, the self-audit and every send gate
of the normal reply path (auto_negotiator.send_reply / the SMS gateway). No number from here: priced threads are NEEDS_YOU.

    python -m engine.salvage --scan [--json] [--no-backfill]
    python -m engine.salvage --send [--limit 25] [--dry-run]
    python -m engine.salvage --once            # the one-shot timer: scan, mail the [SALVAGE-PLAN], send, mail the [SALVAGE-REPORT]
"""
from __future__ import annotations

import argparse
import json
import os
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

from engine import conversation as cv

LOGGER = logging.getLogger(__name__)
UTC = timezone.utc
ET = ZoneInfo("America/New_York")

ENABLED = os.getenv("SALVAGE_ENABLED", "on").strip().lower() not in ("0", "off", "false", "no")   # conftest pins it off for older tests
SALVAGE_NEXT_STEP_V78 = True                                       # v7.8: guarantee next-step question, skip gv/DEAD/sold, clean first name
SCOPE_DAYS = 45
DAILY_LIMIT = 25
HOOK_MAX_SENDS = 10
HOOK_WALL_SECONDS = 120.0
GAP_SECONDS = (180, 480)
SALVAGE_MIN, WATCH_MIN = 60, 35
DEAD_STATUSES = ("sold", "dead", "pass", "no_wholesalers", "stop")
VERDICTS = ("SALVAGE", "ALREADY_FINE", "WATCH", "HOPELESS", "NEEDS_YOU")
SLOT_WORDS = {"available": "that it's still available", "occupancy": "the occupancy", "systems": "the roof and systems",
              "photos": "where the photos are", "condition": "the condition", "access": "how to get in", "timeline": "the timeline",
              "offer_open": "that the seller is open to an offer"}
_NEEDS_NUMBER = {"offer", "deposit", "pof", "close", "entity"}
ANSWERS = {                          # their open question -> the plain answer (each passes conversation.TOPICS' answer check)
    "license": "I'm not a licensed agent; I'm an investor buying as a principal.",
    "identity": "I'm Maharsh Khatri, an investor buying as a principal.",
    "showing": "A short recorded phone video of each room is the easiest way for me to see it.",
    "assignment": "I buy as a principal and close through a local title company.",
    "phone": "Email is the fastest way to reach me, and I check it all day.",
}
ONLINE_SHOWING = "I've already gone through the listing photos, so I don't need a showing to get started."   # v6.7: photos online


@dataclass
class Thread:
    person: str
    prop: str
    contact: str                     # "e:<email>" / "p:<digits>" of their latest message
    channel: str
    mailbox: str
    first_name: str
    events: list[dict[str, Any]]
    deal: dict[str, Any] = field(default_factory=dict)
    state: str = ""
    verdict: str = ""
    score: int = 0
    parts: list[str] = field(default_factory=list)
    reason: str = ""
    text: str = ""

    @property
    def street(self) -> str:
        return " ".join(w.upper() if len(w) <= 2 and w.isalpha() and w in ("n", "s", "e", "w", "ne", "nw", "se", "sw") else w.capitalize()
                        for w in self.prop.split()) or "the property"

    @property
    def inbound(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e["direction"] == "in"]

    @property
    def outbound(self) -> list[dict[str, Any]]:
        return [e for e in self.events if e["direction"] == "out"]

    @property
    def address(self) -> str:
        return self.contact.split(":", 1)[1] if ":" in self.contact else self.contact

    def row(self) -> dict[str, Any]:
        return {"person": cv.mask(self.contact), "property": self.street, "channel": self.channel, "mailbox": self.mailbox,
                "verdict": self.verdict, "score": self.score, "parts": self.parts, "reason": self.reason, "text": self.text}


# -- the threads --------------------------------------------------------------------------------------------------------------------------
def threads(now: datetime, *, days: int = SCOPE_DAYS, deals: dict[str, Any] | None = None) -> list[Thread]:
    since = (now - timedelta(days=days)).isoformat()
    deals = deals if deals is not None else _deals()
    by_prop = {cv.prop_key(d.get("street") or ""): d for d in deals.values() if isinstance(d, dict) and d.get("street")}
    states = _send_states()
    out: list[Thread] = []
    with cv.connect() as con:
        contacts = [r[0] for r in con.execute("SELECT DISTINCT contact FROM events WHERE direction='in' AND ts>=?", (since,))]
        seen: set[str] = set()
        for contact in contacts:
            ps = cv.person_state(contact, con=con)
            if not ps.person or ps.person in seen:
                continue
            seen.add(ps.person)
            props = sorted({e["property"] for e in ps.events if e["direction"] == "in" and e["ts"] >= since}) or [""]
            for prop in props:
                evs = [e for e in ps.events if e["property"] == prop or (not e["property"] and len(props) == 1)]
                ins = [e for e in evs if e["direction"] == "in"]
                if not ins:
                    continue
                last_in = ins[-1]
                outs = [e for e in evs if e["direction"] == "out"]
                mailbox = ps.owner_mailbox or next((e["mailbox"] for e in reversed(outs) if e["mailbox"]), "") or last_in["mailbox"]
                deal = by_prop.get(prop, {})
                out.append(Thread(ps.person, prop, last_in["contact"], last_in["channel"], mailbox, ps.first_name, evs, deal,
                                  str(deal.get("state") or states.get(prop) or "").upper()))
    return out


def _send_states() -> dict[str, str]:
    """property key -> the state our own send records (and the queues) give it."""
    out: dict[str, str] = {}
    try:
        from engine.auto_negotiator import _na
        na = _na()
        rows = [*na.all_sends(na.load_state()), *na.load_queue(), *na.load_partner_queue()]
    except Exception:                                                     # noqa: BLE001 - unknown state = NEEDS_YOU (fail closed)
        return out
    for r in rows:
        if r.get("street") and r.get("state"):
            out.setdefault(cv.prop_key(r["street"]), str(r["state"]).upper())
    return out


def _deals() -> dict[str, Any]:
    try:
        from engine import deal_ledger
        return deal_ledger.doc()["deals"] if deal_ledger.path().exists() else {}
    except Exception:                                                     # noqa: BLE001 - no ledger = no ceilings
        return {}


def _ceiling(deal: dict[str, Any]) -> int:
    if not deal:
        return 0
    try:
        from engine import offer_ladder
        lad = offer_ladder.compute(deal)
        return lad.ceiling if lad.ok else 0
    except Exception:                                                     # noqa: BLE001
        return 0


def _their_number(t: Thread) -> int:
    nums = [n for e in t.inbound for n in (e.get("numbers") or ()) if n >= 10000]
    return nums[-1] if nums else 0


# -- scoring ------------------------------------------------------------------------------------------------------------------------------
def score(t: Thread) -> tuple[int, list[str]]:
    parts: list[str] = []
    total = 0

    def add(points: int, why: str) -> None:
        nonlocal total
        total += points
        parts.append(f"{points:+d} {why}")

    if any(e["facts"] or e["numbers"] for e in t.inbound):
        add(30, "they gave a fact or a number")
    status = _status(t)
    if status not in (*DEAD_STATUSES, "under_contract"):
        add(20, "the listing still reads live")
    last = t.inbound[-1]
    if not last["annoyed"]:
        add(15, "their last tone is neutral or positive")
    theirs, ceiling = _their_number(t), _ceiling(t.deal)
    if not theirs or (ceiling and ceiling >= theirs):
        add(15, "no number yet" if not theirs else "our ceiling covers their number")
    after = [e for e in t.outbound if e["_ts"] > last["_ts"]]
    if last["questions"] and not after:
        add(10, "they asked a question we never answered")
    run = 0
    for e in reversed(t.events):
        if e["direction"] != "out":
            break
        run += 1
    if run < 3:
        add(10, "fewer than 3 of our messages in a row")
    if last["annoyed"]:
        add(-40, "annoyed")
    answered: set[str] = set()
    reasked = False
    for e in t.events:
        if e["direction"] == "in":
            answered |= set(e["facts"])
        elif set(e["asked"]) & answered:
            reasked = True
    if reasked:
        add(-30, "we re-asked a slot they had answered")
    bumps = [e for e in t.outbound if e["_ts"] > last["_ts"] and e["automated"] and e["kind"] in cv.UNPROMPTED_KINDS]
    if len(bumps) > 1:
        add(-20 * (len(bumps) - 1), f"{len(bumps) - 1} unanswered bump(s) beyond the first")
    return max(0, min(100, total)), parts


def _status(t: Thread) -> str:
    for e in reversed(t.inbound):
        if e["status"]:
            return e["status"]
    return str(t.deal.get("thread_status") or "")


def _backup_interest(t: Thread) -> bool:
    return any("backup" in str(e.get("kind") or "") for e in t.inbound) or t.deal.get("backup_ok") is True


def _suppressed(t: Thread, now: datetime) -> str:
    """On the one global stop list (e-mail) or the stop-listed phones; the send gates re-check at send time either way."""
    try:
        from engine.auto_negotiator import _na
        na = _na()
        if t.contact.startswith("e:"):
            return "on the stop list" if na.suppression_reason(t.address, now) else ""
        digits = {cv.norm_phone(p) for p in (na.load_state().get("do_not_contact_phones") or [])}
        return "on the stop list" if cv.norm_phone(t.address) in digits else ""
    except Exception:                                                     # noqa: BLE001 - can't tell here; the send gates re-check
        return ""


def classify(t: Thread, now: datetime) -> Thread:
    t.score, t.parts = score(t)
    status, last = _status(t), t.inbound[-1]
    deal_stage = str((t.deal or {}).get("stage") or "").upper()
    if SALVAGE_NEXT_STEP_V78 and deal_stage in ("DEAD", "UNDER_CONTRACT", "ASSIGNED_CLOSED"):
        t.verdict, t.reason = "HOPELESS", f"deal stage: {deal_stage}"
    elif SALVAGE_NEXT_STEP_V78 and t.channel == "gv":
        t.verdict, t.reason = "WATCH", "gv channel handled outside automated salvage"
    elif stop := _suppressed(t, now):
        t.verdict, t.reason = "HOPELESS", stop
    elif status in DEAD_STATUSES:
        t.verdict, t.reason = "HOPELESS", f"their words: {status}"
    elif status == "under_contract" and not _backup_interest(t):
        t.verdict, t.reason = "HOPELESS", "under contract, no backup interest"
    elif _fine(t):
        t.verdict, t.reason = "ALREADY_FINE", "we answered their latest message; the ball is with them"
    elif t.score < WATCH_MIN:
        t.verdict, t.reason = "HOPELESS", f"score {t.score} under {WATCH_MIN}"
    elif t.score < SALVAGE_MIN:
        t.verdict, t.reason = "WATCH", f"score {t.score}: they get the normal engine when they write"
    elif needs := _needs_you(t, last):
        t.verdict, t.reason = "NEEDS_YOU", needs
    else:
        t.text = compose(t, now)
        t.verdict, t.reason = ("SALVAGE", "reply drafted") if t.text else ("NEEDS_YOU", "no safe salvage text")
    return t


def _fine(t: Thread) -> bool:
    last = t.inbound[-1]
    after = [e for e in t.outbound if e["_ts"] > last["_ts"]]
    if not after or len(after) > 1:
        return False
    reply = after[0]
    answered = {s for e in t.inbound for s in e["facts"]}
    return reply["kind"] in ("reply", "auto", "salvage") and not (set(reply["asked"]) & answered)


def _needs_you(t: Thread, last: dict[str, Any]) -> str:
    if set(last["questions"]) & _NEEDS_NUMBER:
        return "they asked for a number / terms: " + ",".join(sorted(set(last["questions"]) & _NEEDS_NUMBER))
    theirs, ceiling = _their_number(t), _ceiling(t.deal)
    if theirs and ceiling and theirs <= ceiling:
        return "their number is inside our ceiling: call them ([CALL-NOW])"
    if not t.state:
        return "state unknown for this thread: the state gate can't clear it"
    try:
        from engine import send_state_gate as sg
        if why := sg.blocked_reason(t.state, sg.LISTING_INQUIRY, t.text or ""):
            return f"state gate: {why}"
    except Exception:                                                     # noqa: BLE001 - an unreadable gate fails closed
        return "state gate unreadable"
    return ""


# -- the reply ------------------------------------------------------------------------------------------------------------------------
def compose(t: Thread, now: datetime) -> str:
    """(1) a short, specific apology, (2) their own facts restated, (3) the one useful next thing, (4) one question or none. No number."""
    from engine import human_copy as hc
    first = hc.first_name(t.first_name or "", fallback="there") if SALVAGE_NEXT_STEP_V78 else (t.first_name or "there")
    what = "texts" if t.channel in ("sms", "gv") else "emails"
    apology = f"Sorry for the extra {what} on {t.street}, that's on me."
    slots = [s for s in dict.fromkeys(s for e in t.inbound for s in e["facts"]) if s in SLOT_WORDS]
    theirs = _their_number(t)
    told = [SLOT_WORDS[s] for s in slots[:3]]
    if theirs and any("price_floor" in e["facts"] for e in t.inbound):
        told.append(f"the seller's number of ${theirs:,}")
    heard = f"You already told me {_join(told)}, and I have it noted." if told else ""
    answered = set(slots) | ({"price_floor"} if theirs else set())
    open_qs = _open_questions(t)
    from engine import listing_media                                     # v6.7: never ask for photos the listing already shows
    online = listing_media.for_street(t.street, t.state, t.deal)
    if open_qs:
        if any(q not in ANSWERS for q in open_qs):
            return ""                                                     # a question only the operator can answer: NEEDS_YOU
        nxt = " ".join(ONLINE_SHOWING if q == "showing" and online else ANSWERS[q] for q in open_qs)
    else:
        nxt = (cv.next_step(t.contact, t.prop, now, known=answered, photos_online=online)
               or "I'm running the sold comps now and will send you a written number.")
    body = " ".join(x for x in (apology, heard, nxt) if x)
    if SALVAGE_NEXT_STEP_V78:
        from engine import offer_ladder
        ours = [str(e.get("text") or "") for e in t.outbound]
        theirs_txt = [str(e.get("text") or "") for e in t.inbound]
        if offer_ladder.bare_ack(body) or "?" not in body:
            candidates = []
            if "price_floor" not in answered and not any(offer_ladder.OFFER_INVITED.search(x) for x in theirs_txt):
                candidates.append("Could you share what the seller needs to net on an as-is cash close?")
            if "occupancy" not in answered:
                candidates.append("Is the property vacant or occupied right now?")
            candidates.append("What timeline works best for the seller to close as-is?")
            for q in candidates:
                if not offer_ladder.repeated_questions(q, ours):
                    body = f"{body} {q}".strip()
                    break
    if t.channel in ("sms", "gv"):
        return f"Hi {first}, {body}" if first != "there" else body
    return f"Hi {first},\n\n{body}"


def _open_questions(t: Thread) -> list[str]:
    """Question topics in their latest message no message of ours has answered since."""
    last = t.inbound[-1]
    return [] if any(e["_ts"] > last["_ts"] for e in t.outbound) else list(dict.fromkeys(last["questions"]))


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


# -- plan / send --------------------------------------------------------------------------------------------------------------------------
def scan(now: datetime | None = None, *, backfill: bool = True, days: int = SCOPE_DAYS) -> list[Thread]:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if backfill:
        try:
            cv.backfill(days=days, now=now)
        except Exception as exc:                                          # noqa: BLE001 - the memory we have is still scanned
            LOGGER.warning("salvage: backfill failed (%s)", type(exc).__name__)
    rows = [classify(t, now) for t in threads(now, days=days)]
    rows.sort(key=lambda t: (VERDICTS.index(t.verdict), -t.score, t.prop))
    for v in VERDICTS:                                                    # the [CONVO-QUALITY] line's "last plan" buckets
        cv.note(f"salvage_plan:{v}", sum(1 for t in rows if t.verdict == v), now)
    return rows


def plan_text(rows: list[Thread]) -> str:
    counts = {v: sum(1 for t in rows if t.verdict == v) for v in VERDICTS}
    lines = ["Salvage plan: " + ", ".join(f"{v} {n}" for v, n in counts.items()), ""]
    for t in rows:
        lines.append(f"[{t.verdict}] {t.street} ({t.channel}, {cv.mask(t.contact)}, {t.mailbox or '-'}) score {t.score}: {t.reason}")
        lines.extend(f"    {p}" for p in t.parts)
        if t.text:
            lines.append("    reply: " + t.text.replace("\n", " "))
    return "\n".join(lines)


def sent_today(now: datetime) -> int:
    day = now.astimezone(ET).date()
    with cv.connect() as con:
        rows = con.execute("SELECT ts FROM salvage WHERE verdict='SALVAGE'").fetchall()
    return sum(1 for (ts,) in rows if cv._parse(ts).astimezone(ET).date() == day)


def _build_email_ctx() -> dict[str, Any]:
    """Load national_autopilot state, send queues (23.6 MB), and ThreadIndex ONCE per salvage send() pass."""
    from engine import auto_negotiator as an
    na = an._na()
    st = na.load_state()
    return {
        "na": na,
        "st": st,
        "io": an.GmailIO(),
        "idx": an.build_index(st, na.load_queue(), na.load_partner_queue()),
    }


def _cached_email_blocked(t: Thread, email_ctx: dict[str, Any] | None) -> str:
    """Check cached stop lists and local state before touching live IMAP."""
    from engine import auto_negotiator as an
    clean_addr = re.sub(r"^(?:e:|mailto:)", "", str(t.address or "").strip(), flags=re.I)
    if email_ctx is not None:
        st = email_ctx.get("st") or {}
        if an.stopped(st, clean_addr):
            return "on cached stop list"
    try:
        from engine.auto_negotiator import _na
        na = (email_ctx or {}).get("na") or _na()
        if na.suppression_reason(clean_addr, datetime.now(UTC)):
            return "suppressed globally"
    except Exception:  # noqa: BLE001
        pass
    return ""


def send(rows: list[Thread], now: datetime | None = None, *, limit: int = DAILY_LIMIT, dry_run: bool = False,
         deliver: Callable[[Thread, datetime], str] | None = None, sleep: Callable[[float], None] = time.sleep,
         rng: random.Random | None = None, max_seconds: float | None = None) -> dict[str, Any]:
    """One salvage per person, in score order, at most `limit` a day (and inside `max_seconds` when set). HOPELESS persons are marked quiet."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    started = time.monotonic()
    rng = rng or random.Random()
    deliver_fn = deliver or _deliver
    report: dict[str, Any] = {"sent": [], "refused": [], "rolled": 0, "quiet": 0}
    for t in rows:
        if t.verdict == "HOPELESS" and not dry_run:
            cv.mark_salvaged(t.contact, "HOPELESS", t.prop, now)
            report["quiet"] += 1
        elif t.verdict == "NEEDS_YOU" and not dry_run:
            _alert(t)
    room = max(0, min(limit, DAILY_LIMIT) - sent_today(now))
    done: set[str] = set()
    email_ctx: dict[str, Any] | None = None
    for t in sorted((t for t in rows if t.verdict == "SALVAGE"), key=lambda t: -t.score):
        if t.person in done:
            continue
        if max_seconds is not None and (time.monotonic() - started) >= max_seconds:
            report["rolled"] += 1
            continue
        if room <= 0:
            report["rolled"] += 1
            continue
        if not (d := cv.may_send(t.contact, "email" if t.channel == "email" else "sms", "salvage", t.text, t.prop, now, mailbox=t.mailbox)):
            report["refused"].append((t.street, d.reason))
            continue
        if t.channel == "email" and deliver is None and not dry_run:
            if email_ctx is None:
                email_ctx = _build_email_ctx()
            if cached_why := _cached_email_blocked(t, email_ctx):
                report["refused"].append((t.street, cached_why))
                continue
        if dry_run:
            report["sent"].append((t.street, t.mailbox, "dry-run"))
            done.add(t.person)
            room -= 1
            continue
        if t.channel == "email" and deliver is None:
            why = _deliver(t, now, email_ctx=email_ctx)
        else:
            why = deliver_fn(t, now)
        if why:
            report["refused"].append((t.street, why))
            continue
        cv.mark_salvaged(t.contact, "SALVAGE", t.prop, now)
        report["sent"].append((t.street, t.mailbox, t.channel))
        done.add(t.person)
        room -= 1
        if room > 0:
            gap = rng.uniform(*GAP_SECONDS)
            if max_seconds is not None and (time.monotonic() - started) + gap >= max_seconds:
                continue
            sleep(gap)
            now = datetime.now(UTC) if sleep is time.sleep else now
    return report


def _deliver(t: Thread, now: datetime, *, email_ctx: dict[str, Any] | None = None) -> str:
    """'' = sent. E-mail through auto_negotiator.send_reply (reusing cached ThreadIndex when provided)."""
    if t.channel == "email":
        from engine import auto_negotiator as an
        last = t.inbound[-1]
        clean_addr = re.sub(r"^(?:e:|mailto:)", "", str(t.address or "").strip(), flags=re.I)
        inb = an.Inbound(mailbox=t.mailbox or last["mailbox"], folder="inbox", uid=0, message_id=last["message_id"] or "", sender=clean_addr,
                         sender_name=t.first_name, subject=f"Re: {t.street}", date=last["_ts"], text="",
                         in_reply_to=last["message_id"] or "", references=[last["message_id"]] if last["message_id"] else [])
        ctx = email_ctx if email_ctx is not None else _build_email_ctx()
        res = an.send_reply(inb, t.text, io=ctx["io"], st=ctx["st"], idx=ctx["idx"], now=now, auto=True, scenario="SALVAGE", state=t.state)
        return "" if res.ok and not getattr(res, "ambiguous", False) else "; ".join(res.problems[:2]) or "not sent"
    from engine import outreach_policy, sms_transport
    from engine.sms_gateway import SMSGateway, normalize_phone
    import dataclasses
    import hashlib
    from pathlib import Path
    gateway = SMSGateway.from_env()
    gateway.config = dataclasses.replace(gateway.config, state_dir=sms_transport.root())
    gateway.ledger = type(gateway.ledger)(Path(gateway.config.state_dir) / "sms_compliance.db")
    phone = normalize_phone(t.address)
    zone = str(outreach_policy.zone_for(t.deal or {}) or "America/New_York")
    key = "salvage-" + hashlib.sha256(f"{phone}|{t.text}".encode()).hexdigest()[:24]
    status, _num = sms_transport.send_operator_text(gateway, phone, t.text, key, now, zone)
    return "" if status in {"sent", "queued", "accepted", "sending", "delivered"} else status


def _alert(t: Thread) -> None:
    try:
        from engine import desk_alerts
        desk_alerts.emit("CALL-NOW" if "ceiling" in t.reason else "APPROVE-REPLY", f"salvage {t.prop}",
                         f"{t.street} ({t.channel}, {cv.mask(t.contact)}): {t.reason}\nScore {t.score}: " + "; ".join(t.parts))
    except Exception:                                                     # noqa: BLE001 - an alert never stops the job
        LOGGER.warning("salvage: NEEDS_YOU alert failed")


def _mail(subject: str, body: str) -> bool:
    try:
        from engine.auto_negotiator import _na
        _na().mail_self(subject, body)
        return True
    except Exception:                                                     # noqa: BLE001
        LOGGER.warning("salvage: %s mail failed", subject.split("]")[0])
        return False


def report_text(report: dict[str, Any]) -> str:
    per: dict[str, int] = {}
    for _street, mailbox, _ch in report["sent"]:
        per[mailbox or "-"] = per.get(mailbox or "-", 0) + 1
    lines = [f"Salvage sent {len(report['sent'])}, refused {len(report['refused'])}, rolled to tomorrow {report['rolled']}, "
             f"quiet 60 days {report['quiet']}", "", "Per mailbox: " + (", ".join(f"{k} {v}" for k, v in sorted(per.items())) or "none")]
    lines += [f"  sent: {s} via {m} ({c})" for s, m, c in report["sent"]]
    lines += [f"  refused: {s}: {why}" for s, why in report["refused"]]
    return "\n".join(lines)


def run_once(now: datetime | None = None, *, limit: int = DAILY_LIMIT, backfill: bool = True, max_seconds: float | None = None) -> dict[str, Any]:
    """The one-shot timer and the daily 9:30 hook: scan, [SALVAGE-PLAN], send, [SALVAGE-REPORT]."""
    if not ENABLED:
        return {"skipped": "SALVAGE_ENABLED off"}
    now = (now or datetime.now(UTC)).astimezone(UTC)
    rows = scan(now, backfill=backfill)
    _mail(f"[SALVAGE-PLAN] {now.astimezone(ET):%Y-%m-%d}", plan_text(rows))
    report = send(rows, now, limit=limit, max_seconds=max_seconds)
    _mail(f"[SALVAGE-REPORT] {now.astimezone(ET):%Y-%m-%d}", report_text(report))
    return {"threads": len(rows), "sent": len(report["sent"]), "rolled": report["rolled"]}


RUNNER_HOOKS = {"salvage": lambda now: run_once(now, limit=HOOK_MAX_SENDS, max_seconds=HOOK_WALL_SECONDS)}


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--limit", type=int, default=DAILY_LIMIT)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-backfill", action="store_true")
    args = ap.parse_args(list(argv) if argv is not None else None)
    from core.config import load_dotenv
    load_dotenv()
    if args.once:
        print(json.dumps(run_once(limit=args.limit, backfill=not args.no_backfill)))
        return 0
    if not (args.scan or args.send):
        ap.print_help()
        return 2
    rows = scan(backfill=not args.no_backfill)
    if args.scan:
        print(json.dumps([t.row() for t in rows], indent=2) if args.json else plan_text(rows))
    if args.send:
        print(report_text(send(rows, limit=args.limit, dry_run=args.dry_run)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
