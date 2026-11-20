"""Cold-mail safety rules for the operator's one personal Gmail (the B2B playbook, research 2026-11-10).

The real risk of cold B2B mail from a free Gmail account is Google, not the FTC: Gmail's program policies forbid
unsolicited commercial mail and an account can be disabled, which would also end every live deal thread. The
operator chose to stay on the personal Gmail at $0 (2026-11-10). These rules keep the volume where practitioners
report safe results and stop at the first sign of trouble:

- **Ramp** (`research_firm.ramp`): B2B first touches per weekday by week since the first B2B pitch went out, e.g.
  [20, 30]: 20 a day in week 1, 30 from week 2 (the configured p2 + p3 caps are the ceiling).
- **Recipient domains** (2026-11-10): before any e-mail goes out, its domain must have a mail server in DNS: an MX
  record, or an A / AAAA record (the implicit mail server of RFC 5321). A domain that doesn't exist (NXDOMAIN), has a
  null MX or has neither record is dead: the address is kept off every list and never counts as a bounce. Any DNS
  error, or a resolver that can't answer MX for gmail.com, means "can't tell" and the e-mail goes.
- **Bounces** (operator 2026-11-10, after the domain check went live): only 5+ delivery failures AND more than 8% of the
  window's cold sends, both inside `bounce_window_days` (7), pause every cold e-mail (B2B pitches, nudges,
  listing-agent openers) until the rule clears. Replies always go. `reset()` (a sealed note `{"cold_guard": "reset"}`)
  starts the count over; the bounced addresses stay off every list.
- **Block codes**: Google's own `550 5.7.1` ("Our system has detected ...", "Gmail has detected ...",
  support.google.com/mail), `421 4.7.28` (unusual rate), `550 5.7.28` or `550 5.4.5` (daily sending limit), on a send or
  in a bounce, pause cold mail for 7 days (`cold_pause` in swarm_state). A recipient's 5.7.1 filter ("spam",
  "reputation", Mimecast, Proofpoint) never does (`google_block_code`).
- **Quiet inbox**: no B2B reply in 5 business days with 25+ first touches out = probably the spam folder; the status
  says to send a seed test to friends' Gmail / Outlook addresses. Reported, not enforced.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from core.config import settings
from db.models import SwarmState, utcnow

PAUSE_KEY = "cold_pause"
BOUNCE_LOG_KEY = "bounce_log"
RESET_KEY = "cold_reset"
_HARD_BLOCK = re.compile(r"\b(4\.7\.28|5\.7\.28|5\.4\.5)\b")
_SPAM_5_7_1 = re.compile(r"\b5\.7\.1\b.{0,200}\b(unsolicited|spam|reputation|block ?list|black ?list|"
                         r"blocked|bulk|rate)\b", re.I | re.S)


def cfg() -> dict[str, Any]:
    return dict(settings().get("research_firm") or {})


def _utc(now: datetime | None) -> datetime:
    """One clock for the pause and the bounce log: naive UTC (an aware `now` is converted; None = the real time)."""
    if now is None:
        return utcnow()
    return now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now


def _state(session: Session, key: str) -> dict[str, Any]:
    row = session.get(SwarmState, key)
    return dict(row.value_json or {}) if row else {}


def _save(session: Session, key: str, value: dict[str, Any]) -> None:
    row = session.get(SwarmState, key)
    if row is None:
        row = SwarmState(key=key, value_json={})
        session.add(row)
    row.value_json = value
    session.flush()


# -- block codes ----------------------------------------------------------------------------------------------------
def block_code(text: str | None) -> str | None:
    """The Gmail code that means "stop cold mail", from an SMTP error or a bounce body (None = not one)."""
    t = text or ""
    m = _HARD_BLOCK.search(t)
    if m:
        return m.group(1)
    if _SPAM_5_7_1.search(t):
        return "5.7.1"
    return None


# Google's OWN wording (2026-11-19 audit): a recipient's filter says "spam", "reputation" or "likely unsolicited mail" too
# (Mimecast, Proofpoint, Microsoft), so those words alone never identify Google throttling the operator's account.
_GOOGLE_OWN = re.compile(r"(?:our system has detected|gmail has detected|support\.google\.com/mail)", re.I)


def google_block_code(text: str | None) -> str | None:
    """The code of Google's own account-level block in a bounce or an SMTP error, else None: 4.7.28 / 5.7.28 / 5.4.5, or
    a 5.7.1 that carries Google's own wording ("Our system has detected", "Gmail has detected", support.google.com/mail).
    A recipient's policy filter ("550 5.7.1 Rejected by Mimecast: spam content detected") is NOT Google throttling the
    operator's account and must not pause every cold e-mail for 7 days."""
    t = text or ""
    m = _HARD_BLOCK.search(t)
    if m:
        return m.group(1)
    if re.search(r"\b5\.7\.1\b", t) and _GOOGLE_OWN.search(t):
        return "5.7.1"
    return None


def google_own_block(text: str | None) -> bool:
    """True when the text carries Google's own account-level block (see `google_block_code`)."""
    return google_block_code(text) is not None


def pause(session: Session, days: float, why: str, now: datetime | None = None) -> None:
    until = _utc(now) + timedelta(days=days)
    cur = _state(session, PAUSE_KEY)
    if cur.get("until") and str(cur["until"]) > until.isoformat(timespec="seconds"):
        return                                        # a longer pause already stands
    _save(session, PAUSE_KEY, {"until": until.isoformat(timespec="seconds"), "why": why[:120],
                               "set": _utc(now).isoformat(timespec="seconds")})


def note_error(session: Session, exc_or_text: Any, now: datetime | None = None) -> str | None:
    """After a failed send or a bounce: Google's own block code pauses cold mail for 7 days (the same test as the bounce
    path in `gmail_autopilot.handle`: a recipient's "5.7.1 ... spam / reputation" filter never pauses). Returns the code."""
    text = exc_or_text if isinstance(exc_or_text, str) else f"{type(exc_or_text).__name__}: {exc_or_text}"
    code = google_block_code(text)
    if code:
        pause(session, float(cfg().get("block_pause_days", 7)), f"Gmail {code}", now)
    return code


# -- bounces --------------------------------------------------------------------------------------------------------
def log_bounce(session: Session, email: str, now: datetime | None = None) -> None:
    log = list(_state(session, BOUNCE_LOG_KEY).get("items") or [])
    log.append([(email or "").lower()[:160], _utc(now).isoformat(timespec="seconds")])
    _save(session, BOUNCE_LOG_KEY, {"items": log[-500:]})


def unlog_bounce(session: Session, email: str) -> int:
    """Take an address out of the bounce log (it was logged by mistake: a delay notice, not a bounce)."""
    addr = (email or "").strip().lower()
    items = list(_state(session, BOUNCE_LOG_KEY).get("items") or [])
    keep = [i for i in items if not (i and str(i[0]).lower() == addr)]
    if len(keep) != len(items):
        _save(session, BOUNCE_LOG_KEY, {"items": keep})
    return len(items) - len(keep)


def bounces_since(session: Session, since: datetime, *, strict: bool = False) -> list[str]:
    out = []
    for item in _state(session, BOUNCE_LOG_KEY).get("items") or []:
        try:
            at = datetime.fromisoformat(str(item[1]))
            if at > since or (at == since and not strict):
                out.append(str(item[0]))
        except (ValueError, IndexError):
            continue
    return out


def cold_sent_since(session: Session, since: datetime) -> int:
    """Cold e-mails since a naive-UTC time: B2B pitches / nudges, partner / buyer notes and listing-agent e-mails to agents
    who never wrote back (interactions are stored in Eastern time). External sends only (`throughput.is_external_send`:
    a self-mail never counts). Partner notes are in the count because their bounces are in the bounce log: leaving them
    out made the bounce RATE (bounces / sends) read high enough to pause every cold e-mail (2026-11-18)."""
    from db.models import FirmOutbox
    from engine import throughput
    from engine.gmail_autopilot import now_eastern
    firm = int(session.scalar(select(func.count(FirmOutbox.id)).where(
        FirmOutbox.status == "sent", FirmOutbox.sent_at >= since, throughput.firm_external_clause(),
        FirmOutbox.kind.in_(("pitch", "followup", "buyer_note", "partner_note")))) or 0)
    since_et = now_eastern(since.replace(tzinfo=timezone.utc)).replace(tzinfo=None)
    rows = throughput.external_interaction_rows(session, since_et)
    return firm + sum(1 for _i, d in rows if not d.get("engaged"))


# -- the gate -------------------------------------------------------------------------------------------------------
def paused(session: Session, now: datetime | None = None) -> str | None:
    """Why cold e-mail must wait right now (None = it may go). Replies are never held by this."""
    t = _utc(now)
    p = _state(session, PAUSE_KEY)
    if p.get("until"):
        try:
            if datetime.fromisoformat(str(p["until"])) > t:
                return f"cold e-mail paused until {str(p['until'])[:16]} ({p.get('why') or 'Gmail warning'})"
        except ValueError:
            pass
    c = cfg()
    days = float(c.get("bounce_window_days", 7))
    window, reset = t - timedelta(days=days), reset_at(session)
    since = max(window, reset) if reset else window
    bounced = bounces_since(session, since, strict=bool(reset and reset >= window))   # a reset drops its own second
    sent = cold_sent_since(session, since)
    need, rate = int(c.get("bounce_pause_count", 5)), float(c.get("bounce_pause_rate", 0.08))
    if len(bounced) >= need and len(bounced) / max(sent, 1) > rate:
        return (f"{len(bounced)} bounces to {sent} cold e-mails ({len(bounced) / max(sent, 1):.0%}) in "
                f"{days:g} days: cold e-mail waits until it drops (check the list)")
    return None


def pause_stats(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """The numbers behind the bounce pause, scalars only (the run log is public): bounces counted, cold sends, the rate, the
    window and the rule. 2026-11-19: "paused:bounces" alone could not say whether 5 bounces or 50 were counted."""
    t = _utc(now)
    c = cfg()
    days = float(c.get("bounce_window_days", 7))
    window, reset = t - timedelta(days=days), reset_at(session)
    since = max(window, reset) if reset else window
    bounced = bounces_since(session, since, strict=bool(reset and reset >= window))
    sent = cold_sent_since(session, since)
    p = _state(session, PAUSE_KEY)
    return {"pause_bounced": len(bounced), "pause_cold_sent": sent,
            "pause_rate_pct": round(100 * len(bounced) / max(sent, 1), 1),
            "pause_rule": f"{int(c.get('bounce_pause_count', 5))}+ and >{float(c.get('bounce_pause_rate', 0.08)):.0%}",
            "pause_window_days": days, "pause_reset": bool(reset),
            "pause_block_until": str(p.get("until") or "")[:16], "pause_block_why": str(p.get("why") or "")[:40]}


def reset_at(session: Session) -> datetime | None:
    try:
        return datetime.fromisoformat(str(_state(session, RESET_KEY).get("at")))
    except ValueError:
        return None


def reset(session: Session, now: datetime | None = None) -> str:
    """Start the bounce count over (a sealed note `{"cold_guard": "reset"}`). The bounced addresses stay off every
    list; a Gmail block-code pause is never cleared here (that is Google telling us to stop)."""
    _save(session, RESET_KEY, {"at": _utc(now).isoformat(timespec="seconds")})
    return "bounce count reset"


# -- ramp -----------------------------------------------------------------------------------------------------------
def first_b2b_day(session: Session) -> date | None:
    from db.models import FirmOutbox
    from engine import throughput
    first = session.scalar(select(func.min(FirmOutbox.sent_at)).where(
        FirmOutbox.status == "sent", FirmOutbox.kind == "pitch", throughput.firm_external_clause()))
    return first.date() if first else None


def first_touch_cap(session: Session, ceiling: int, today: date | None = None) -> int:
    """B2B first touches allowed per day this week (`ramp`, by week since the first B2B pitch), never above the
    configured caps."""
    ramp = [int(x) for x in (cfg().get("ramp") or [])]
    if not ramp:
        return ceiling
    start = first_b2b_day(session)
    today = today or utcnow().date()
    week = 0 if start is None else max(0, (today - start).days // 7)
    return min(ceiling, ramp[min(week, len(ramp) - 1)])


# -- spam-folder signal ---------------------------------------------------------------------------------------------
def quiet_inbox(session: Session, now: datetime | None = None) -> str | None:
    """No B2B reply in 5 business days with 25+ first touches out: likely the spam folder (a seed test tells)."""
    from db.models import FirmOutbox, FirmReply
    from engine import throughput
    t = _utc(now)
    since, d = t, 0
    while d < 5:
        since -= timedelta(days=1)
        if since.weekday() < 5:
            d += 1
    sent = int(session.scalar(select(func.count(FirmOutbox.id)).where(
        FirmOutbox.status == "sent", FirmOutbox.kind == "pitch", FirmOutbox.sent_at >= since,
        throughput.firm_external_clause())) or 0)
    first = first_b2b_day(session)
    if sent < 25 or first is None or first > since.date():
        return None
    replies = int(session.scalar(select(func.count(FirmReply.id)).where(FirmReply.created_at >= since)) or 0)
    if replies:
        return None
    return (f"0 B2B replies to {sent} first touches in 5 business days: probably the spam folder. Seed test: send one "
            "pitch to a friend's Gmail, Outlook and work address and see where it lands; rewrite the hook if it's spam.")


# -- recipient domains ----------------------------------------------------------------------------------------------
_RESERVED_TLDS = {"test", "example", "invalid", "localhost", "local"}
_DOMAIN_CACHE: dict[str, str | None] = {}
_PROBE: dict[str, bool] = {}


def _query(domain: str, rtype: str) -> tuple[str, list[str]]:
    """One DNS question: ("ok", answers) / ("nxdomain", []) / ("noanswer", []) / ("error", [])."""
    try:
        import dns.exception
        import dns.resolver
    except ImportError:                                   # no dnspython: the system resolver answers A only
        if rtype != "A":
            return "error", []
        import socket
        try:
            socket.getaddrinfo(domain, None)
            return "ok", [domain]
        except socket.gaierror as exc:
            return ("nxdomain" if exc.errno == socket.EAI_NONAME else
                    "noanswer" if exc.errno == getattr(socket, "EAI_NODATA", -5) else "error"), []
        except OSError:
            return "error", []
    res = dns.resolver.Resolver()
    res.lifetime = 4.0
    try:
        ans = res.resolve(domain, rtype)
        if rtype == "MX":
            return "ok", [str(r.exchange).rstrip(".") for r in ans]
        return "ok", [str(r) for r in ans]
    except dns.resolver.NXDOMAIN:
        return "nxdomain", []
    except dns.resolver.NoAnswer:
        return "noanswer", []
    except (dns.exception.DNSException, OSError):
        return "error", []


def _probe(rtype: str) -> bool:
    """Does this resolver answer the question at all? (A test proxy answers A but never MX.)"""
    if rtype not in _PROBE:
        _PROBE[rtype] = _query("gmail.com", rtype)[0] == "ok"
    return _PROBE[rtype]


RISKY_DOMAIN = re.compile(r"(?:^|\.)(?:[\w-]+\.)?leadrouter\.com$|(?:^|\.)cendant\.|(?:^|\.)rr\.com$|"
                          r"(?:^|\.)optonline\.net$|(?:^|\.)earthlink\.net$|"
                          # 2026-11-18: AOL mailboxes got two cold notes in a day; AOL's filters are strict and we have no
                          # reply history there. Cold only: a reply FROM an @aol.com address is always answered.
                          r"(?:^|\.)aol\.com$", re.I)
RISKY_LOCAL = re.compile(r"^(?:info|office|admin|support|leads?|noreply|no-reply|donotreply|sales|contact|hello|"
                         r"inquiries|enquiries|clientservices?|customerservices?|clientcare|marketing|operations)$|^[0-9]{4,}", re.I)
# Retired brokerage domains (2026-11-18: twanita.bragg@coldwellbankermoves.com bounced "550 5.1.1 Address not found";
# Coldwell Banker moved its agents off @coldwellbankermoves.com / @cbmoves.com). No cold e-mail; the address is never
# rewritten to a guessed new domain (a guessed pattern is how bounces start): find the agent's current address.
RETIRED_DOMAIN = re.compile(r"(?:^|\.)(?:coldwellbankermoves\.com|cbmoves\.com)$", re.I)
DELAY_KEY = "delivery_delayed"


def risky_address(addr: str | None) -> str | None:
    """Why a COLD e-mail never goes to this address (2026-11-18 deliverability shield), or None: lead-router relays
    (*.leadrouter.com), old Cendant relays, Spectrum (*.rr.com), Optimum (optonline.net) and EarthLink mailboxes (strict
    filters, frequent bounces), role inboxes (info@ / office@ / admin@ / support@ / leads@ / noreply@) and numeric-hash
    addresses (1234...@). Replies to someone who wrote to us are never held by this."""
    local, _, domain = (addr or "").strip().lower().rpartition("@")
    if not local or not domain:
        return None
    if RETIRED_DOMAIN.search(domain):
        return f"{domain} is a retired brokerage domain: find the agent's current address"
    if RISKY_DOMAIN.search(domain):
        return f"{domain} is a relay / strict-filter mailbox: no cold e-mail"
    if RISKY_LOCAL.search(local):
        return "a role or machine address: no cold e-mail"
    return None


def record_delayed(session: Session, addresses: list[str], now: datetime | None = None) -> None:
    """A "Delivery Status Notification (Delay)" names these addresses: no follow-up goes to them for 14 days."""
    state = dict(_state(session, DELAY_KEY))
    for a in addresses:
        if a:
            state[a.strip().lower()] = _utc(now).isoformat(timespec="seconds")
    _save(session, DELAY_KEY, state)


def delayed(session: Session, addr: str | None, now: datetime | None = None, days: float = 14) -> bool:
    at = _state(session, DELAY_KEY).get((addr or "").strip().lower())
    try:
        return bool(at) and _utc(now) - datetime.fromisoformat(str(at)) < timedelta(days=days)
    except ValueError:
        return False


def bounce_split(session: Session, now: datetime | None = None, days: float = 7) -> dict[str, str]:
    """7-day bounce rate for listing-agent openers and for partner / buyer notes, kept apart (run log, counts only).
    External sends only (`throughput.is_external_send`)."""
    from db.models import FirmOutbox
    from engine import throughput
    from engine.gmail_autopilot import now_eastern
    since = _utc(now) - timedelta(days=days)
    bounced = set(bounces_since(session, since))
    partner_kinds = ("partner_note", "buyer_note", "pitch", "followup")
    firm_rows = session.execute(select(FirmOutbox.to_email).where(
        FirmOutbox.status == "sent", FirmOutbox.sent_at >= since, throughput.firm_external_clause(),
        FirmOutbox.kind.in_(partner_kinds))).all()
    firm_to = {str(e or "").lower() for (e,) in firm_rows}
    since_et = now_eastern(since.replace(tzinfo=timezone.utc)).replace(tzinfo=None)
    openers = sum(1 for _i, d in throughput.external_interaction_rows(session, since_et) if not d.get("engaged"))
    b_partner = len([b for b in bounced if b in firm_to])
    b_open = len(bounced) - b_partner
    return {"openers": f"{b_open}/{openers}", "partners": f"{b_partner}/{len(firm_rows)}"}


def dead_domain(addr: str | None) -> str | None:
    """Why DNS says e-mail to this address can't be delivered, or None (it can, or we can't tell). One lookup per
    domain per process; the reserved test domains are never looked up."""
    domain = (addr or "").rpartition("@")[2].strip().lower().rstrip(".")
    if not domain or "." not in domain or domain.rsplit(".", 1)[-1] in _RESERVED_TLDS:
        return None
    if domain not in _DOMAIN_CACHE:
        _DOMAIN_CACHE[domain] = _dead_reason(domain)
    return _DOMAIN_CACHE[domain]


def _dead_reason(domain: str) -> str | None:
    status, hosts = _query(domain, "MX")
    if status == "ok":
        return "the domain accepts no e-mail (null MX)" if hosts and all(not h for h in hosts) else None
    if status == "nxdomain":
        return "the domain doesn't exist" if _probe("A") else None
    if status == "error" and _probe("MX"):
        return None                                       # a real DNS failure: can't tell, send
    for rtype in ("A", "AAAA"):                          # no MX: the A record is the implicit mail server
        status, _ = _query(domain, rtype)
        if status == "ok":
            return None
        if status == "nxdomain":
            return "the domain doesn't exist" if _probe("A") else None
        if status == "error":
            return None
    return "the domain has no mail server (no MX or A record)" if _probe("MX") else None


# -- one clock for every cold e-mail (operator 2026-11-14 scale-up: 110 a day, 4.5-6.5 minutes apart) ---------------
# Listing-agent openers (gmail_autopilot.drip_openers) and partner / buyer notes (firm_outbox.send_due) share one
# "next cold send not before" time, so the day's cold mail goes out one at a time at a person's pace instead of in
# bursts. Replies, approved answers and Day-3 / Day-7 nudges in an existing thread don't wait for it.
CLOCK_KEY = "cold_clock"


def gap_minutes() -> tuple[float, float]:
    """The shared clock's gap range in minutes: the configured range, shrunk by `throughput.gap_scale()` just enough that
    the 110 cold e-mails of the plan fit the cold window (the configured mean of 5.5 minutes caps a 10-hour window at ~109)."""
    from engine import throughput
    lo, hi = (float(x) for x in ((settings().get("outreach") or {}).get("cold_gap_minutes") or [4.5, 6.5])[:2])
    k = throughput.gap_scale()
    return lo * k, hi * k


def floor_minutes() -> float:
    """Never sooner than this after the last cold e-mail: the configured `cold_gap_floor_minutes` (3.5), NOT scaled with
    the gap (2026-11-19 review: scaling it by 0.79 let cold mail go every ~2.8 minutes, under the documented floor)."""
    out = settings().get("outreach") or {}
    return float(out.get("cold_gap_floor_minutes", (out.get("cold_gap_minutes") or [4.5])[0]))


def seconds_until_ok(session: Session, now: datetime | None = None) -> float:
    """Seconds until the clock's own random target (`next_ok`: the 4.5-6.5 minute gap, scaled by `gap_scale`) is reached,
    never sooner than `cold_gap_floor_minutes` (3.5) after the last cold e-mail (0 = now). Used by the in-run cold drain,
    which sleeps exactly as long as needed: it keeps the random spacing instead of subtracting the desk-run slack
    (`cold_gap_ok` opens up to 1.5 minutes early for a ~6-minute desk cycle that can't hit the target; a drain that waited
    only to that point sent every cold e-mail at the same ~3.5-minute interval, 2026-11-19 audit)."""
    st = _state(session, CLOCK_KEY)
    try:
        target = datetime.fromisoformat(st["next_ok"])
    except (KeyError, ValueError):
        return 0.0
    try:
        if st.get("last"):
            target = max(target, datetime.fromisoformat(st["last"]) + timedelta(minutes=floor_minutes()))
    except ValueError:
        pass
    return max(0.0, (target - _utc(now)).total_seconds())


def shared_clock() -> bool:
    return bool((settings().get("outreach") or {}).get("shared_cold_clock", False))


def cold_gap_ok(session: Session, now: datetime | None = None) -> bool:
    """True when the shared clock allows the next cold e-mail. The random 4.5-6.5 minute target is met by the desk run
    that falls within `cold_gap_slack_minutes` (1.5) of it, but never sooner than `cold_gap_floor_minutes` (3.5) after
    the last cold e-mail (2026-11-15: with ~6-minute desk runs, a target of 6.2 minutes missed the run at 5.9 and the
    next cold e-mail waited 12 minutes, so the day topped out near 60 of the 110 cold e-mails; then, with ~5.2-minute
    runs whose send step lands at a different minute each run, a 4.5-minute floor still skipped every other run and
    cold mail went every ~9 minutes, ~85 a day. The daily caps and `on_pace` hold the volume, not the floor)."""
    st = _state(session, CLOCK_KEY)
    nxt = st.get("next_ok")
    if not nxt:
        return True
    try:
        target = datetime.fromisoformat(nxt)
    except ValueError:
        return True
    out = settings().get("outreach") or {}
    slack = float(out.get("cold_gap_slack_minutes", 1.5))
    target -= timedelta(minutes=slack)
    floor_min = floor_minutes()
    try:
        floor = datetime.fromisoformat(st["last"]) + timedelta(minutes=floor_min) if st.get("last") else None
    except ValueError:
        floor = None
    if floor is not None and target < floor:
        target = floor
    return _utc(now) >= target


def note_cold_send(session: Session, now: datetime | None = None, rng: Any = None, who: str = "opener") -> datetime:
    """A cold e-mail just went: the next one waits a random 4.5-6.5 minutes (`outreach.cold_gap_minutes`). `who`
    ("opener" / "note" / "nudge") is remembered so the drip can tell whether a slot it gave up was used."""
    import random
    lo, hi = gap_minutes()
    nxt = _utc(now) + timedelta(minutes=(rng or random).uniform(lo, hi))
    st = _state(session, CLOCK_KEY)
    st.update({"next_ok": nxt.isoformat(timespec="seconds"), "last": _utc(now).isoformat(timespec="seconds"),
               f"last_{who}": _utc(now).isoformat(timespec="seconds")})
    _save(session, CLOCK_KEY, st)
    return nxt


def yield_to_notes(session: Session, now: datetime | None, *, opener_share: float, note_share: float,
                   notes_waiting: bool, retry_minutes: float = 30, priority: bool = False) -> bool:
    """The listing-agent drip gives this run's cold slot to a waiting partner / buyer note when the notes are further
    behind their daily cap than the openers are behind theirs, or always for a proof-of-funds partner note
    (`priority`, 2026-11-17: every other slot) (2026-11-15: the drip ran first in every desk run and the
    30 partner notes got no slot all day). A slot it gave up that no note used means the notes can't go right now
    (Sunday buyer notes, a held target): the drip doesn't give up another for `retry_minutes`."""
    if not notes_waiting or (note_share >= opener_share and not priority):
        return False
    st = _state(session, CLOCK_KEY)
    if priority and note_share >= opener_share:
        # a proof-of-funds note takes every OTHER slot, never all of them (2026-11-17: ten queued POF notes took every
        # cold slot from 8 AM and no listing-agent opener went for 2.5 hours): when the last cold e-mail was a note,
        # this slot is the opener's
        ln, lo = st.get("last_note") or "", st.get("last_opener") or ""
        if ln and ln >= lo:
            return False
    y, used = st.get("yielded"), st.get("last_note")
    try:
        if y and (not used or used < y) and _utc(now) - datetime.fromisoformat(y) < timedelta(minutes=retry_minutes):
            return False
    except ValueError:
        pass
    st["yielded"] = _utc(now).isoformat(timespec="seconds")
    _save(session, CLOCK_KEY, st)
    return True


def send_window() -> tuple[int, int]:
    """The cold-send window in Eastern hours (8 AM-8 PM), the same as the desk's send hours."""
    lo, hi = ((settings().get("gmail_autopilot") or {}).get("send_hours") or [8, 20])[:2]
    return int(lo), int(hi)


def on_pace(sent_today: int, daily_cap: int, t: datetime, slack: int = 1) -> bool:
    """Spread `daily_cap` evenly over the send window: by any hour no more than its share (+ `slack`) has gone out, so
    the day's sends never bunch up in the morning; whatever an earlier hour didn't use is made up later."""
    if daily_cap <= 0 or sent_today >= daily_cap:
        return False
    from engine import throughput
    start, end = throughput.pace_window()          # the cold window (8:30-6:30 with quiet hours), not 8-8
    hours = (t.hour + t.minute / 60) - start
    frac = min(1.0, max(0.0, hours / max(end - start, 1)))
    allowed = -(-daily_cap * frac // 1) + slack                # ceil(cap x elapsed share) + slack
    return sent_today < min(daily_cap, int(allowed))
