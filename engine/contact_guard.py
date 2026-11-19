"""One gate in front of every automated contact (operator 2026-11-18: `can_contact()`), used by the firm outbox, the partner
blasts, the listing-agent mailer and the Google Voice bridge.

It answers one question, "may the desk contact this person about this deal, on this channel, right now?", and says why not
and when to try again:

* **Quiet hours.** Automated sends and nudges go only 8:30 AM - 6:30 PM Eastern (9:00 AM - 5:00 PM for a contact who said
  "please contact me during the day": `data_json.daytime_only`); outside that they wait for 8:35 AM the next business day.
  A text is held to the window whoever started the thread; an e-mail ANSWER to someone who wrote to us keeps the older
  8 AM - 8 PM send hours (`gmail_autopilot.in_send_hours`).
* **Buyer stage.** `buyer_stage_pref`: `pre_contract_pof_partner` (default) hears about a deal as soon as we have an offer on
  it; `signed_contract_only` only once the seller's contract is executed (lead stage UNDER_CONTRACT / ASSIGNED).
* **Everything that already said no**: a dead address (bounced, or its domain quarantined by DNS), a pass on this deal or on
  everything, `do_not_cold_email`, a thread the operator handles by hand, a human-only deal, a closed target.
* **Live DNS** before a cold e-mail to an unverified domain: no MX (or A / AAAA) = the domain is quarantined as dead instead of
  bouncing against Gmail.

The operator's own sends (`human=True`) skip quiet hours, the stage preference and the hand-handled / human-only holds
(they are the human), never a dead address, a flagged pass or a closed target.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from core.config import settings

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
SIGNED_STAGES = ("UNDER_CONTRACT", "ASSIGNED")
DEAD_DOMAINS_KEY = "dead_domains"


@dataclass
class Decision:
    ok: bool
    reason: str | None = None
    retry_at: datetime | None = None          # when a quiet-hours hold ends (naive Eastern wall clock, 8:35 AM)

    def __bool__(self) -> bool:
        return self.ok


def _cfg() -> dict[str, Any]:
    return dict(settings().get("contact_guard") or {})


def _eastern(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(ET)
    return now.astimezone(ET) if now.tzinfo else now.replace(tzinfo=ET)


def _data(contact: Any) -> dict[str, Any]:
    for attr in ("data_json", "raw_json"):
        d = getattr(contact, attr, None)
        if isinstance(d, dict):
            return d
    return {}


def _stage(lead: Any) -> str:
    stage = getattr(lead, "status_stage", None)
    return str(getattr(stage, "value", stage) or "")


# -- quiet hours --------------------------------------------------------------------------------------------------------
def window(daytime_only: bool = False) -> tuple[time, time]:
    c = _cfg()
    if daytime_only:
        a, b = (c.get("daytime_window") or ["09:00", "17:00"])[:2]
    else:
        a, b = (c.get("quiet_window") or ["08:30", "18:30"])[:2]
    parse = lambda t: time(*(int(x) for x in str(t).split(":")[:2]))     # noqa: E731
    return parse(a), parse(b)


def next_open(now_et: datetime, daytime_only: bool = False) -> datetime:
    """The next 8:35 AM Eastern on a weekday (9:00 AM for a daytime-only contact), naive wall clock."""
    open_at = time(*(int(x) for x in str((_cfg().get("queue_at") or "08:35")).split(":")[:2]))
    start, _end = window(daytime_only)
    resume = max(open_at, start)
    t = now_et.replace(tzinfo=None)
    day = t.date()
    weekdays = bool(_cfg().get("weekdays_only", False))
    if (not weekdays or day.weekday() < 5) and t.time() < start:      # before the window opens today
        return datetime.combine(day, resume)
    day += timedelta(days=1)
    while weekdays and day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, resume)


def quiet(now: datetime | None, daytime_only: bool = False) -> datetime | None:
    """None inside the window; else when it reopens. Hours only by default: agents work weekends (operator 2026-11-14), so
    `contact_guard.weekdays_only` (false) turns weekend blocking on."""
    if not _cfg().get("quiet_hours", True):
        return None
    et = _eastern(now)
    start, end = window(daytime_only)
    if (et.weekday() < 5 or not _cfg().get("weekdays_only", False)) and start <= et.time() < end:
        return None
    return next_open(et, daytime_only)


# -- DNS quarantine -------------------------------------------------------------------------------------------------------
def _dead_domains(session: Session) -> dict[str, str]:
    from db.models import SwarmState
    row = session.get(SwarmState, DEAD_DOMAINS_KEY)
    return dict((row.value_json or {}) if row is not None else {})


def quarantine_domain(session: Session, domain: str, why: str, now: datetime | None = None) -> None:
    """Remember a domain with no mail server so no address at it is ever tried (never counted as a bounce)."""
    from db.models import SwarmState
    d = (domain or "").strip().lower().rstrip(".")
    if not d:
        return
    row = session.get(SwarmState, DEAD_DOMAINS_KEY)
    if row is None:
        row = SwarmState(key=DEAD_DOMAINS_KEY, value_json={})
        session.add(row)
    cur = dict(row.value_json or {})
    if d not in cur:
        cur[d] = {"why": why[:80], "at": _eastern(now).strftime("%Y-%m-%d")}
        row.value_json = cur
        session.flush()


def domain_dead(session: Session, email: str | None, *, resolver: Any = None) -> str | None:
    """Why an e-mail domain is dead: quarantined earlier, or DNS says it has no mail server now (then quarantined). The
    resolver is `cold_guard.dead_domain` (cached per process, MX then A / AAAA, "can't tell" never blocks); a test passes
    its own `resolver(email) -> reason | None`."""
    from engine import cold_guard
    domain = (email or "").rpartition("@")[2].strip().lower().rstrip(".")
    if not domain:
        return None
    known = _dead_domains(session).get(domain)
    if known:
        return f"{domain} is quarantined: {known.get('why') if isinstance(known, dict) else known}"
    why = (resolver or cold_guard.dead_domain)(email)
    if why:
        quarantine_domain(session, domain, why)
        return f"{domain}: {why}"
    return None


# -- the gate ---------------------------------------------------------------------------------------------------------------
def can_contact(session: Session, contact: Any, lead: Any = None, channel: str = "email", now_et: datetime | None = None,
                is_reply: bool = False, *, human: bool = False, resolver: Any = None) -> Decision:
    """May the desk contact `contact` (a FirmTarget or a lead's Contact) about `lead` on `channel` ("email" | "sms") now?"""
    from engine import agent_outreach as ao
    from engine import deal_locks as dl
    from engine import firm_outbox as fo
    data = _data(contact)
    email = (getattr(contact, "email", None) or "").strip().lower()
    phone = "".join(ch for ch in str(getattr(contact, "phone", "") or "") if ch.isdigit())[-10:]
    lead_id = getattr(lead, "id", None)
    if channel == "email" and email and email in ao.bounced_emails(session):
        return Decision(False, "dead address (bounced before)")
    if str(getattr(contact, "stage", "") or "") in fo.CLOSED:
        return Decision(False, f"target {str(contact.stage).lower()}")
    if fo.passed(session, contact if hasattr(contact, "data_json") else None, lead_id, flags_only=human):
        return Decision(False, "passed on this deal" if lead_id else "passed")
    if phone and channel == "sms":
        from engine import compliance
        if compliance.dnc_sources(session, phone):
            return Decision(False, "number is on a stop list")
    if human:
        return Decision(True)
    if data.get("do_not_cold_email") and not is_reply:
        return Decision(False, "do not cold e-mail: " + str(data.get("do_not_cold_email_reason") or "flagged"))
    if data.get("human_thread") or data.get("hand_handled"):
        return Decision(False, "the operator handles this contact by hand")
    if lead_id is not None and dl.human_only(session, lead_id=lead_id, email=email or None):
        return Decision(False, "human-only deal")
    if lead is not None and (data.get("buyer_stage_pref") == "signed_contract_only") and _stage(lead) not in SIGNED_STAGES:
        return Decision(False, "wants a signed contract only; this deal isn't under contract yet")
    # quiet hours: every text, and every e-mail that starts a conversation or nudges one
    if channel == "sms" or not is_reply:
        retry = quiet(now_et, bool(data.get("daytime_only")))
        if retry is not None:
            return Decision(False, "quiet hours (8:30 AM - 6:30 PM Eastern" + (", daytime only" if data.get("daytime_only") else "") + ")", retry)
    if channel == "email" and email and not is_reply:
        why = domain_dead(session, email, resolver=resolver)
        if why:
            return Decision(False, "dead domain: " + why)
    return Decision(True)
