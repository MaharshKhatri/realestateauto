"""Outbound throughput accounting (2026-11-19): what counts as an external send, what a skip costs, and the daily report.

The plan is 110 external cold-plus-partner e-mails a day (80 listing-agent openers + 30 partner / buyer notes, Day-3 /
Day-7 nudges and replies on top). On 2026-11-18 about 55 external threads went out, none before ~1:40 PM Eastern. This
module is the one place that decides:

* **What is an external send** (`is_external_send`, `firm_external_clause`, `external_interaction_rows`): a message to
  the operator's own address, or any "[njw-...]" subject (bundles, holds, briefs, launchpad, sms, audit, digest, s10,
  blast, agents, gv), never counts against the daily cap, the rolling-24h limits, the per-run limit, the cold clock or
  the pace. Every counter in `agent_outreach`, `cold_guard`, `firm_outbox`, `gmail_autopilot` and `outreach_stats` goes
  through these helpers.
* **What a skip costs** (`precheck`, `count_skip`, `remember_skip`): nothing. A row or card the desk refuses (role inbox,
  dead address or domain, passed buyer, quiet hours, unconfirmed listing, human-only, stop list, duplicate target,
  same-agent gap) never consumes a send slot, a per-run count, a pace slot or the day's quota; the same run goes on to the
  next clean candidate. Skips are counted per Eastern day by short code (swarm_state `skip_counts`, never an address).
* **The limits that were set below the 110 plan** (`cold_limit`, `gmail_ceiling`, `gap_scale`, `followups_per_run`,
  `pace_window`), each a small change documented where it is used and switched off by `throughput.enabled: false`.
* **The in-run cold drain** (`cold_drain`): a desk run that has time left keeps sending one cold e-mail each time the
  shared cold clock opens, instead of one e-mail per run.
* **The daily report** (`throughput_report`, `render_lines`, `flat`): counts and codes only (the run log is public).

Safety rules are untouched: the bounce / Gmail-block pause, the DNS check, `risky_address`, quiet hours, human-only locks
and the per-address gaps are exactly as strict as before; only the accounting around them changed.
"""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import and_, func, not_, select
from sqlalchemy.orm import Session

from core.config import settings
from db.models import Contact, FirmOutbox, Interaction, SwarmState, utcnow

SKIP_KEY = "skip_counts"
SKIP_LEADS_KEY = "drip_skipped"
CLEAN_KEY = "throughput_clean"
INTERNAL_SUBJECT = re.compile(r"^\s*(?:re:\s*|fwd?:\s*)*\[njw-", re.I)
SMS_RELAY = "txt.voice.google.com"
SEND_CHANNELS = ("email_smtp", "email_gmail")      # what the caps, pace and bounce rate have always counted
EMAIL_CHANNELS = SEND_CHANNELS + ("email",)         # + a mailto the operator sent by hand (the funnel report counts those)
KEEP_DAYS = 7

MIN_GAP_SCALE = 0.75              # the shared cold gap is never shrunk below 75% of the configured range

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "drain_seconds": 270,          # a desk run keeps sending cold e-mail this long after its own slots (about one cycle)
    "followups_per_run": 6,        # Day-3 / Day-7 nudges + Touch 2 cards a drip run may add (was 3)
    "nudge_room": 100,             # cold-24h limit = DAILY_OPENERS + this, when the configured limit is lower
    "gmail_ceiling_max": 450,      # never above this (Gmail's consumer limit is ~500 a day)
    "gmail_ceiling_margin": 60,    # replies / answers on top of cold, notes and nudges
    "reply_reserve": 70,           # cold e-mail stops this far below the Gmail ceiling: the rest is for answers
    "backfill_attempts": 6,        # opener candidates one drip run may try before it gives up
    "pace_util": 0.8,              # share of the cold window the daily cold sends are spread over (gap_scale)
    "pick_cache_minutes": 20,      # the drip reuses its deck picks inside a desk run (the deck takes ~2.5 minutes)
    "max_skips_per_run": 300,      # safety stop for the outbox's skip-and-continue loop
}


def cfg() -> dict[str, Any]:
    return {**DEFAULTS, **dict(settings().get("throughput") or {})}


def enabled() -> bool:
    return bool(cfg().get("enabled", True))


def _eastern(now: datetime | None) -> datetime:
    """Naive America/New_York (the convention interactions are stored in)."""
    from engine import agent_outreach as ao
    return ao._eastern(now)


def _utc(now: datetime | None) -> datetime:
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


# -- 1. what is an external send --------------------------------------------------------------------------------------
def operator_addresses() -> set[str]:
    """The operator's own addresses: self-mails (reports, holds, bundles) go here and are never external."""
    out = {str(os.environ.get("SMTP_USER") or "").strip().lower()}
    try:
        out.add(str(settings().operator.get("email") or "").strip().lower())
    except Exception:                                # noqa: BLE001 - settings without an operator block
        pass
    out |= {str(a).strip().lower() for a in (settings().get("throughput") or {}).get("internal_addresses") or []}
    return {a for a in out if a}


def internal_subject(subject: str | None) -> bool:
    return bool(INTERNAL_SUBJECT.match(subject or ""))


def is_external_send(row: Any) -> bool:
    """False for a self-mail ([njw-...] subject, or addressed to the operator's own address). Works on a FirmOutbox row,
    an Interaction (recipient from its contact, subject from its notes), a dict {to, subject} or a (to, subject) pair."""
    to, subject = "", ""
    if isinstance(row, (tuple, list)):
        to, subject = (list(row) + ["", ""])[:2]
    elif isinstance(row, dict):
        to, subject = row.get("to") or row.get("to_email") or "", row.get("subject") or row.get("notes") or ""
    else:
        to = getattr(row, "to_email", None) or getattr(row, "to", None) or ""
        subject = getattr(row, "subject", None) or getattr(row, "notes", None) or ""
        if not to:
            contact = getattr(row, "contact", None)
            to = getattr(contact, "email", None) or ""
    to = str(to or "").strip().lower()
    if to and to in operator_addresses():
        return False
    return not internal_subject(str(subject or ""))


def firm_external_clause() -> Any:
    """SQL form of `is_external_send` for FirmOutbox rows."""
    addrs = sorted(operator_addresses())
    parts = [not_(FirmOutbox.subject.like("[njw-%")), not_(FirmOutbox.subject.like("Re: [njw-%"))]
    if addrs:
        parts.append(func.lower(FirmOutbox.to_email).notin_(addrs))
    return and_(*parts)


def external_interaction_rows(session: Session, since_et: datetime,
                              channels: tuple[str, ...] = SEND_CHANNELS) -> list[tuple[int, dict[str, Any]]]:
    """(id, debrief) of e-mail interactions since a naive-Eastern time that are external sends. `channels` defaults to the
    SMTP / Gmail channels every cap counted before 2026-11-19 (a hand-sent mailto is not counted against a cap)."""
    rows = session.execute(select(Interaction.id, Interaction.debrief_json, Interaction.notes, Contact.email)
                           .outerjoin(Contact, Contact.id == Interaction.contact_id)
                           .where(Interaction.channel.in_(channels), Interaction.occurred_at >= since_et)).all()
    return [(i, dict(d or {})) for i, d, notes, email in rows if is_external_send((email, notes))]


# -- 2. skips cost nothing, and are counted ---------------------------------------------------------------------------
_CODES = (
    ("quiet", "quiet hours"), ("gmail_block", "gmail safety ceiling"), ("cap_24h", "daily limit"),
    ("paused", "paused"), ("role_inbox", "role or machine"), ("role_inbox", "role_or_dead"),
    ("risky_domain", "relay / strict-filter"), ("retired_domain", "retired brokerage"),
    ("bounced", "bounced"), ("delayed", "delayed"), ("dead_domain", "no mail server"), ("dead_domain", "dead domain"),
    ("dead_domain", "quarantined"), ("unconfirmed", "flagged"), ("cold_hold", "philadelphia"), ("cold_hold", "cold hold"),
    ("passed", "passed"), ("human_only", "human-only"), ("human_only", "operator handles"),
    ("dead_lead", "hard pass"), ("dead_lead", "dead"), ("stop_list", "stop"), ("stop_list", "opted"),
    ("stop_list", "do not cold"), ("closed_target", "target "), ("duplicate", "duplicate"),
    ("duplicate", "already went out"), ("agent_gap", "this agent already"), ("agent_gap", "last 3 days"),
    ("frozen", "frozen"), ("personal_words", "personal-schedule"), ("sequence", "sequence"),
    ("noemail", "no e-mail"), ("noemail", "no listing agent"), ("preflight", "pre-flight"),
    ("shortsale", "short sale"), ("thread", "thread"), ("address_guard", "address"),
)


TRANSIENT_CODES = frozenset({"cap_24h", "gmail_block", "paused", "quiet"})   # not about the card: never remembered


def reason_code(text: str | None) -> str:
    """A refusal sentence as a short code (letters and underscores only: no street, address, name or number)."""
    t = (text or "").lower()
    for code, words in _CODES:
        if words in t:
            return code
    return "other"


def count_skip(session: Session, code: str, n: int = 1, now: datetime | None = None) -> None:
    """Add to today's (Eastern) skip counter for a short reason code. Kept for `KEEP_DAYS` days."""
    code = re.sub(r"[^a-z0-9_]", "", (code or "other").lower())[:24] or "other"
    day = _eastern(now).date().isoformat()
    st = _state(session, SKIP_KEY)
    st[day] = {**dict(st.get(day) or {}), code: int((st.get(day) or {}).get(code, 0)) + int(n)}
    keep = sorted(st)[-KEEP_DAYS:]
    _save(session, SKIP_KEY, {d: st[d] for d in keep})


def skip_counts(session: Session, now: datetime | None = None) -> dict[str, int]:
    return {k: int(v) for k, v in (_state(session, SKIP_KEY).get(_eastern(now).date().isoformat()) or {}).items()}


def remember_skip(session: Session, lead_id: int, now: datetime | None = None, code: str = "other") -> None:
    """A card the drip refused stays out of today's picks (it would otherwise head the deck on every run)."""
    day = _eastern(now).date().isoformat()
    st = _state(session, SKIP_LEADS_KEY)
    ids = list(st.get("ids") or []) if st.get("date") == day else []
    if lead_id not in ids:
        ids.append(int(lead_id))
    _save(session, SKIP_LEADS_KEY, {"date": day, "ids": ids[-2000:], "last_code": code})


def skipped_leads(session: Session, now: datetime | None = None) -> set[int]:
    st = _state(session, SKIP_LEADS_KEY)
    return {int(i) for i in st.get("ids") or []} if st.get("date") == _eastern(now).date().isoformat() else set()


def precheck(session: Session, item: dict[str, Any], now: datetime | None = None) -> str | None:
    """The cold-only refusals `agent_outreach.deliver` would raise, evaluated BEFORE a drip slot is spent on the card.
    Returns a short code, or None when the card is clean. Mirrors deliver (role / relay / retired domain, a bounced or
    delayed address, a dead domain, an unconfirmed listing, a cold-hold ZIP, a dead lead); never loosens it."""
    from core.states import cold_hold
    from engine import agent_outreach as ao
    from engine import cold_guard
    from engine import deal_locks as dl
    from db.models import Lead
    if "email" not in item:                          # a card built outside pick_cards: nothing to check here
        return None
    email = str(item.get("email") or "").strip().lower()
    if not email:
        return "noemail"
    if cold_guard.risky_address(email):
        return reason_code(cold_guard.risky_address(email))
    if email in ao.bounced_emails(session):
        return "bounced"
    if dl.locked(session, email=email):              # an address the operator holds is held on every lead (deliver's rule)
        return "human_only"
    if cold_guard.delayed(session, email, now):
        return "delayed"
    lead_id = item.get("lead_id")
    if lead_id:
        lead = session.get(Lead, lead_id)
        if lead is not None and cold_hold(lead.property):
            return "cold_hold"
        if dl.status_check(session, lead_id):
            return "unconfirmed"
        if dl.dead_reason(session, lead_id):
            return "dead_lead"
    if ao._cfg().get("check_recipient_domain", True):
        if cold_guard.dead_domain(email):
            ao.record_bounce(session, email, sent=False)       # kept off every list, never a bounce (as deliver does)
            return "dead_domain"
    return None


# -- 3. limits that were set below the 110 plan -----------------------------------------------------------------------
def daily_openers() -> int:
    """The day's listing-agent opener cap, read as the live desk does (desk.yml DAILY_OPENERS, default 30)."""
    try:
        return max(0, int(os.environ.get("DAILY_OPENERS", "30")))
    except ValueError:
        return 30


def partner_cap(session: Session | None = None, today: Any = None) -> int:
    """The day's partner / buyer-note ceiling: the p2 + p3 caps cut by the weekly ramp, as firm_outbox.send_due applies it."""
    from engine import cold_guard
    from engine import firm_outbox as fo
    c = fo.caps()
    ceiling = c[fo.PRIORITY_PITCH] + c[fo.PRIORITY_SPECIALTY]
    if session is not None:
        return int(cold_guard.first_touch_cap(session, ceiling, today))
    ramp = [int(x) for x in (cold_guard.cfg().get("ramp") or [])]
    return min(ceiling, max(ramp)) if ramp else ceiling


def daily_cap(session: Session | None = None, now: datetime | None = None) -> dict[str, int]:
    o = daily_openers()
    p = partner_cap(session, _eastern(now).date() if now is not None else None)
    return {"openers": o, "partners": p, "total": o + p}


def pace_window() -> tuple[float, float]:
    """The hours (Eastern, decimal) the daily cold caps are spread over. It is the cold-send window: the desk's send hours
    (8 AM-8 PM) narrowed to contact_guard's quiet window (8:30 AM-6:30 PM) when quiet hours are on, so the cap is reachable
    by the time cold mail stops (2026-11-18: pacing over 12 hours while cold mail stopped after 10 allowed only ~88% of the
    cap by 6:30 PM)."""
    from engine import cold_guard
    lo, hi = cold_guard.send_window()
    start, end = float(lo), float(hi)
    if enabled() and (settings().get("contact_guard") or {}).get("quiet_hours", True):
        from engine import contact_guard
        a, b = contact_guard.window(False)
        start, end = max(start, a.hour + a.minute / 60), min(end, b.hour + b.minute / 60)
    return (start, end) if end > start else (float(lo), float(hi))


def gap_scale() -> float:
    """<= 1. The shared cold clock's configured gap (4.5-6.5 minutes, mean 5.5) can send at most window / 5.5 = ~109 cold
    e-mails in the 10-hour window even when every slot is used, below the 110 plan. This shrinks the gap just enough that
    the day's cold e-mails use `pace_util` (80%) of the window."""
    if not enabled():
        return 1.0
    from engine import cold_guard
    out = settings().get("outreach") or {}
    lo, hi = (float(x) for x in (out.get("cold_gap_minutes") or [4.5, 6.5])[:2])
    mean = (lo + hi) / 2
    total = daily_cap()["total"]
    start, end = pace_window()
    if total <= 0 or mean <= 0:
        return 1.0
    need = (end - start) * 60 * float(cfg().get("pace_util", 0.8)) / total
    return max(MIN_GAP_SCALE, min(1.0, need / mean))


def cold_limit() -> int:
    """The rolling-24h cap on cold interactions (openers + Day-3 / Day-7 nudges). Configured 140 = the 80 openers plus 60
    nudges, but at 80 openers a day the nudge demand alone is ~90 a day, so the limit squeezed the openers out. When
    enabled, the limit is never below DAILY_OPENERS + `nudge_room` (100)."""
    configured = int((settings().get("outreach") or {}).get("daily_email_limit", 25))
    if not enabled():
        return configured
    return max(configured, daily_openers() + int(cfg().get("nudge_room", 100)))


def gmail_ceiling() -> int:
    """The all-kinds rolling-24h ceiling (replies included). 250 sat below the plan (110 first touches + ~90 nudges + the
    replies on top); when enabled it is cold limit + partner-note ceiling + a margin, never above 450 (Gmail ~500)."""
    configured = int((settings().get("outreach") or {}).get("reply_daily_limit", 150))
    if not enabled():
        return configured
    want = cold_limit() + partner_cap() + int(cfg().get("gmail_ceiling_margin", 60))
    return min(int(cfg().get("gmail_ceiling_max", 450)), max(configured, want))


def reply_reserve() -> int:
    """Headroom under `gmail_ceiling()` that cold e-mail may not use (answers, Touch 2, fact checks, partner memos and
    thread replies keep going when cold mail has stopped). Default 70 (`throughput.reply_reserve`)."""
    try:
        return max(0, int(cfg().get("reply_reserve", 70)))
    except (TypeError, ValueError):
        return 70


def cold_ceiling_reached(sent_all_24h: int) -> bool:
    """True when the all-kinds rolling-24h count has eaten the reply headroom: no COLD send, replies still go."""
    return enabled() and int(sent_all_24h) >= gmail_ceiling() - reply_reserve()


def followups_per_run() -> int:
    configured = int((settings().get("outreach") or {}).get("drip_followups_per_run", 3))
    return max(configured, int(cfg().get("followups_per_run", 6))) if enabled() else configured


# -- 4. the report ---------------------------------------------------------------------------------------------------
def note_clean(session: Session, openers_clean: int, now: datetime | None = None) -> None:
    """The drip's last deck snapshot: how many opener cards passed every check (read by the report)."""
    _save(session, CLEAN_KEY, {"date": _eastern(now).date().isoformat(), "openers": int(openers_clean),
                               "at": _eastern(now).isoformat(timespec="seconds")})


def _clean_firm_rows(session: Session, now: datetime | None, limit: int = 600) -> int:
    from engine import cold_guard
    from engine import firm_outbox as fo
    n = 0
    frozen = fo.frozen()
    rows = session.scalars(select(FirmOutbox).where(FirmOutbox.status == "queued", firm_external_clause())
                           .order_by(FirmOutbox.priority, FirmOutbox.created_at).limit(limit))
    for row in rows:
        if row.kind in fo.COLD_PITCH_KINDS and row.stream in frozen:
            continue
        target = session.get(fo.FirmTarget, row.target_id) if row.target_id else None
        if fo.stop_reason(session, row.to_email, target, human=row.key.startswith("reply:"), lead_id=row.lead_id):
            continue
        if row.priority > fo.PRIORITY_REPLY and cold_guard.risky_address(row.to_email):
            continue
        if target is not None and row.kind in fo.COLD_KINDS and target.stage not in ("NEW", "CONTACTED"):
            continue
        if not row.key.startswith("reply:"):
            from engine import deal_locks as dl
            if dl.human_only(session, lead_id=row.lead_id, email=row.to_email):
                continue                                 # send_due drops these as "human-only deal"
        n += 1
    return n


def pool_counts(session: Session, now: datetime | None = None) -> dict[str, Any] | None:
    """Per-mailbox counts of the sender pool (engine/sender_pool.py) when it is active, else None. Counts and flags only:
    the mailbox id, today's sends against its cap, the 7-day hard bounces and whether its breaker is tripped. No address,
    no trip reason, no password."""
    try:
        from engine import sender_pool
        st = sender_pool.status(session, now)
    except Exception:                                   # noqa: BLE001 - telemetry never breaks a send
        return None
    if not st.get("active"):
        return None
    rows = [{"id": str(r["id"]), "sent_today": int(r.get("sent_today") or 0), "cap": int(r.get("cap") or 0),
             "hard_7d": int(r.get("hard_7d") or 0), "tripped": bool(r.get("tripped"))} for r in st.get("accounts") or []]
    return {"mailboxes": rows, "capacity_left": int(st.get("capacity_left") or 0),
            "tripped": [str(i) for i in st.get("tripped") or []]}


def throughput_report(session: Session, now: datetime | None = None) -> dict[str, Any]:
    """Today's (Eastern) outbound picture. Counts and short codes only: no address, name or street."""
    from engine import cold_guard
    from engine import firm_outbox as fo
    t = _eastern(now)
    midnight_et = datetime.combine(t.date(), datetime.min.time())
    # ET midnight as naive UTC: shift by the current offset between the two clocks
    midnight_utc = midnight_et + (_utc(now) - t)
    b = {"agent_openers": 0, "partner_teasers": 0, "followups": 0, "sms_replies": 0, "other": 0}
    for _id, d in external_interaction_rows(session, midnight_et):
        kind = ((d.get("packet") or {}).get("kind") or "")
        if d.get("engaged") or kind == "followup":
            b["followups"] += 1
        else:
            b["agent_openers"] += 1
    for kind, to in session.execute(select(FirmOutbox.kind, FirmOutbox.to_email).where(
            FirmOutbox.status == "sent", FirmOutbox.sent_at >= midnight_utc, firm_external_clause())).all():
        if str(to or "").lower().endswith("@" + SMS_RELAY):
            b["sms_replies"] += 1
        elif kind in fo.PARTNER_KINDS:
            b["partner_teasers"] += 1
        elif kind in ("followup", "notice", "reply", "sample", "memo"):
            b["followups"] += 1
        else:
            b["other"] += 1
    cap = daily_cap(session, now)
    clean = _state(session, CLEAN_KEY)
    openers_left, clean_at = 0, ""
    if clean.get("date") == t.date().isoformat():
        openers_left = int(clean.get("openers") or 0)
        clean_at = str(clean.get("at") or "")[11:16]
    firm_left = _clean_firm_rows(session, now)
    since = _utc(now) - timedelta(days=float(cold_guard.cfg().get("bounce_window_days", 7)))
    bounced = len(set(cold_guard.bounces_since(session, since)))
    sent7 = cold_guard.cold_sent_since(session, since)
    why = cold_guard.paused(session, now)
    return {
        "sender_pool": pool_counts(session, now),
        # first touches (openers + partner teasers) are what the daily cap covers; follow-ups, replies and texts are on top
        "first_touch_sent": b["agent_openers"] + b["partner_teasers"],
        "other_sent": b["followups"] + b["sms_replies"] + b["other"],
        "external_sent_today": sum(b.values()), "daily_cap": cap["total"], "opener_cap": cap["openers"],
        "partner_cap": cap["partners"], "breakdown": b,
        "skipped_counts_by_reason": skip_counts(session, now),
        "remaining_clean_queue": openers_left + firm_left, "remaining_clean_openers": openers_left,
        "remaining_clean_firm_rows": firm_left, "remaining_clean_at": clean_at,
        "hard_bounce_rate_7d": round(bounced / sent7, 4) if sent7 else 0.0, "bounced_7d": bounced, "cold_sent_7d": sent7,
        "cold_paused": (None if not why else "bounces" if "bounces to" in why else "gmail_block"),
    }


def render_lines(report: dict[str, Any]) -> list[str]:
    """The "Daily throughput and deliverability" block for an e-mail to the operator (counts and codes only)."""
    b = report.get("breakdown") or {}
    skips = report.get("skipped_counts_by_reason") or {}
    lines = [
        "Daily throughput and deliverability",
        f"First touches sent today: {report.get('first_touch_sent', 0)} of {report.get('daily_cap', 0)} "
        f"({report.get('opener_cap', 0)} openers + {report.get('partner_cap', 0)} partner notes)",
        f"  agent openers {b.get('agent_openers', 0)}, partner teasers {b.get('partner_teasers', 0)}",
        f"Follow-ups, replies and texts (on top of the cap): {report.get('other_sent', 0)} "
        f"(follow-ups {b.get('followups', 0)}, texts {b.get('sms_replies', 0)}, other {b.get('other', 0)})",
        "Skipped today (never counted against the day's quota): "
        + (", ".join(f"{k}={v}" for k, v in sorted(skips.items(), key=lambda kv: -kv[1])) or "none"),
        f"Clean candidates left (a lower bound; deck snapshot {report.get('remaining_clean_at') or 'not taken yet'}): "
        f"{report.get('remaining_clean_queue', 0)} "
        f"({report.get('remaining_clean_openers', 0)} openers, {report.get('remaining_clean_firm_rows', 0)} queued notes)",
        f"Hard bounces, 7 days: {report.get('bounced_7d', 0)} of {report.get('cold_sent_7d', 0)} cold sends "
        f"({100 * float(report.get('hard_bounce_rate_7d') or 0):.1f}%)",
        f"Cold e-mail paused: {report.get('cold_paused') or 'no'}",
    ]
    pool = report.get("sender_pool")
    if pool:
        lines.append("Sending mailboxes (today / cap, 7-day hard bounces): " + ", ".join(
            f"{m['id']} {m['sent_today']}/{m['cap']} hb{m['hard_7d']}" + (" TRIPPED" if m["tripped"] else "")
            for m in pool.get("mailboxes") or []))
    return lines


def flat(report: dict[str, Any]) -> dict[str, Any]:
    """Scalars for the one-line public run log (counts and short codes only)."""
    b = report.get("breakdown") or {}
    out: dict[str, Any] = {
        "thr_sent": report.get("first_touch_sent", 0), "thr_all": report.get("external_sent_today", 0), "thr_cap": report.get("daily_cap", 0),
        "thr_openers": b.get("agent_openers", 0), "thr_partners": b.get("partner_teasers", 0),
        "thr_followups": b.get("followups", 0), "thr_sms": b.get("sms_replies", 0), "thr_other": b.get("other", 0),
        "thr_clean": report.get("remaining_clean_queue", 0),
        "thr_bounce7_pct": round(100 * float(report.get("hard_bounce_rate_7d") or 0), 1),
    }
    if report.get("cold_paused"):
        out["thr_paused"] = report["cold_paused"]
    for k, v in (report.get("skipped_counts_by_reason") or {}).items():
        out[f"thr_skip_{k}"] = v
    pool = report.get("sender_pool")
    if pool:
        out["thr_pool_sent"] = sum(m["sent_today"] for m in pool.get("mailboxes") or [])
        out["thr_pool_tripped"] = len(pool.get("tripped") or [])
    return out


def report_block(session: Session, now: datetime | None = None) -> str:
    """The e-mail text block (an empty string if the report can't be built: a mail never fails on it)."""
    try:
        return "\n".join(render_lines(throughput_report(session, now)))
    except Exception:                                   # noqa: BLE001 - telemetry never breaks a send
        return ""


# -- 5. the in-run cold drain -----------------------------------------------------------------------------------------
def cold_drain(out: dict[str, Any], *, smtp_factory: Any = None, now_fn: Callable[[], datetime | None] | None = None,
               sleep: Callable[[float], Any] = time.sleep, clock: Callable[[], float] = time.monotonic,
               budget: float | None = None, drip: Callable[..., Any] | None = None,
               send_notes: Callable[..., Any] | None = None, wait_for: Callable[[], float] | None = None) -> dict[str, int]:
    """Keep sending one cold e-mail each time the shared cold clock opens, for up to `drain_seconds` (a desk run used to
    send one or two cold e-mails and then spend the rest of its ~19-minute cycle on other work: ~6 an hour against the 11
    an hour the plan needs). The same gates decide every e-mail (pace, clock, fair share, pause, quiet hours, caps); an
    opener goes first unless a partner note is further behind its cap. Stops when nothing is due, on pace, or the clock's
    next opening is past the budget. Returns counts."""
    from db.database import session_scope
    from engine import cold_guard
    from engine import firm_outbox as fo
    from engine import gmail_autopilot as gm
    budget = float(budget if budget is not None else os.environ.get("COLD_DRAIN_SECONDS", cfg().get("drain_seconds", 270)))
    got = {"openers": 0, "notes": 0, "nudges": 0, "waits": 0}
    if budget <= 0 or not enabled():
        return got
    if not cold_guard.shared_clock():          # no shared clock = no gap between sends: never loop on it
        return got
    start = clock()
    limit = daily_openers()
    # the drain sends clock-gated openers and notes only: Day-3 / Day-7 nudges and Touch 2 cards ride on the run's own
    # drip and slot 2 (follow_cap=0), so the drain can't multiply them (2026-11-19 review)
    drip = drip or (lambda: gm.drip_openers(limit, smtp_factory=smtp_factory, follow_cap=0))
    # cold_only: the drain's send_due(limit=1) calls each start a fresh run, so they would otherwise drain thread answers
    # (priority 1: a partner's memo or released sample) with no one-e-mail-per-thread rule between calls; those go through
    # Lane 1's send_due(replies_only=True) and nothing else (2026-11-19 audit). The cold clock spaces the rest.
    # FIRM=off is the firm kill switch: no partner note, nudge or queued firm row goes from the drain either
    firm_off = os.environ.get("FIRM", "on").strip().lower() == "off"
    notes = (lambda: {}) if firm_off else (send_notes or (lambda: fo.send_due(smtp_factory=smtp_factory, limit=1, cold_only=True)))

    def secs_to_open() -> float:
        if wait_for is not None:
            return wait_for()
        with session_scope() as s:
            return cold_guard.seconds_until_ok(s, now_fn() if now_fn else None)

    stop = ""
    while clock() - start < budget:
        wait = secs_to_open()
        if wait > 0:
            if wait > budget - (clock() - start):
                stop = "clock"
                break
            got["waits"] += 1
            sleep(wait + 1)
            continue
        progressed = False
        d = drip()
        if d:
            got["openers"] += int(d.get("openers") or 0)
            got["nudges"] += int(d.get("followups") or 0)
            progressed = bool(d.get("openers"))
        if not progressed:
            box = notes() or {}
            if int(box.get("sent") or 0):
                got["notes"] += int(box["sent"])
                progressed = True
        if not progressed:
            stop = (gm.last_drip_skip or "idle").split(" ")[0]
            break
    out["drain"] = f"o{got['openers']} n{got['notes']} f{got['nudges']} w{got['waits']}" + (f" stop={stop[:20]}" if stop else "")
    return got
