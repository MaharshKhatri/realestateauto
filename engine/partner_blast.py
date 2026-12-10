"""Operator-approved partner notes (2026-11-14, the operator: "send a 42-word note to the top 15 Monmouth County
investor-agents and buyers at 9:00 AM today").

A sealed note item `{"partner_blast": {...}}` (engine/cloud_desk.py) picks the best cash buyers and investor agents in
one county and queues ONE short, operator-written note to each through the firm outbox (`kind="partner_note"`):

- who: firm targets that buy or list in the county (cash buyers / flippers first, then investor agents and brokers,
  `s1.target_counties`), then the listing agents closest to the flippers there (`deal_desk.flipper_agents`);
- never: a stopped, bounced, opted-out or closed address (`firm_outbox.stop_reason`), an agent we are negotiating a
  house with (`s2.in_deal_talks`), the listing agents of our live offers or anyone at their brokerage's own domain
  (they would learn we are looking for a partner), anyone with an open reply waiting on us, anyone e-mailed in the last
  `recent_days`, or anyone this note (its `key`) already went to;
- what: the operator's own words (`agent_body` / `buyer_body`), greeted by first name when the target is a person,
  signed with the operator's first name; the outbox adds the solicitation line, signature, postal address, "no more"
  opt-out and List-Unsubscribe (CAN-SPAM) and checks the domain in DNS before it goes;
- when: any day 8 AM-8 PM Eastern (the operator's call: the deposit answer is due Tuesday), 45-90 seconds apart, inside
  the day's first-touch ceiling; a cold-mail pause holds it like every other cold e-mail;
- a target that gets it has its other queued first touches set aside (one cold note a week), and a reply comes back as
  an s1 firm reply for a person (nothing is released or answered by itself).

`preview: true` queues nothing and mails the list (who, why, the e-mail each would get) to the operator's own inbox
as "[njw-blast] <date> <county> preview", so Claude can check it in Gmail before the real run. The public run log
carries counts only.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from db.models import FirmOutbox, FirmReply, FirmTarget, utcnow

log = logging.getLogger(__name__)

FREE_MAIL = {"gmail.com", "yahoo.com", "aol.com", "hotmail.com", "outlook.com", "icloud.com", "me.com", "msn.com",
             "comcast.net", "verizon.net", "optonline.net", "live.com", "protonmail.com", "att.net", "ymail.com"}
BUYER_KINDS = ("flipper", "sheriff_bidder")
# Verified builders / developers (`data_json.partner_ok`, set by the operator's note for the researched ones) hear about a
# heavy-rehab / high-ARV deal in their county or corridor (operator 2026-11-18: 14 Example Ave, ARV $800K): they rebuild and
# resell like a flipper. Never about a cosmetic deal, never past the cold / passed / dead / human-only gates.
BUILDER_KIND = "builder_developer"
AGENT_KINDS = ("investor_agent", "investor_friendly_broker")


@dataclass
class Candidate:
    email: str
    kind: str                       # flipper / sheriff_bidder / investor_agent / investor_friendly_broker
    audience: str                   # "buyer" or "agent" (which body they get)
    name: str = ""
    org: str = ""
    why: str = ""
    target_id: int | None = None
    score: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def _domain(email: str) -> str:
    return email.rsplit("@", 1)[-1].lower() if "@" in email else ""


def _county(v: str | None) -> str:
    return re.sub(r"(?i)\s+county$", "", (v or "").strip()).title()


def brokerage_key(name: str | None) -> str:
    """"RE/MAX Gateway - Broker" and "RE/MAX GATEWAY" are one office."""
    n = re.sub(r"(?i)\s*-\s*broker\s*$", "", (name or "").strip())
    return re.sub(r"[^a-z0-9]+", "", n.lower())


_KEY_LEAD = re.compile(r"^(?:auto|pof|sweep)-(\d+)")


def lead_of_key(key: str | None) -> int | None:
    """The deal an automatic blast key names (`auto-<lead>`, `pof-<lead>`, `sweep-<lead>-<day>`)."""
    m = _KEY_LEAD.match(key or "")
    return int(m.group(1)) if m else None


def state_refusal(state: str | None) -> str | None:
    """Why a deal in this state is never marketed to buyers for a fee, or None (2026-11-19, M-P0-2): a blocked or unknown
    state (IL OK SC) and any state whose profile says assignable false (Pennsylvania, Act 52 of 2024: a fee for an
    equitable interest is licensed activity). An unset state is not decided here (callers pass what they know)."""
    st = (state or "").strip().upper()
    if not st:
        return None
    from core.states import assignable
    from engine import state_rules
    ok, why = state_rules.check_state(st)
    if not ok:
        return why
    if not assignable(st):
        return f"{st}: no partner / buyer marketing for a fee (a fee for an equitable interest is licensed activity there)"
    return None


def blast_refusal(session: Session, key: str | None) -> str | None:
    """Why the blast under this key may not be sent / answered: the deal it names (`auto-<lead>` / `pof-<lead>` /
    `sweep-<lead>-<day>` keys, or the lead id / state an operator-written blast saved with its summary) sits in a state
    where it is never marketed for a fee, or the seller will not take an assignment. None = fine."""
    if not key:
        return None
    from engine import deal_locks as dl
    from engine import firm_outbox as fo
    info = fo.partner_info(session, key)
    lid = lead_of_key(key)
    if lid is None and str(info.get("lead_id") or "").isdigit():
        lid = int(info["lead_id"])
    state = str(info.get("state") or "").strip().upper() or None
    if lid is not None:
        from db.models import Lead
        lead = session.get(Lead, lid)
        if lead is not None and lead.property is not None:
            from core.states import property_state
            state = property_state(lead.property)
        if dl.no_assignment(session, lid):
            return "the seller will not take an assignment (no_assignment)"
    return state_refusal(state)


def blocked(session: Session, county: str, now: datetime, recent_days: float, key: str,
            partner_gap_days: float = 0, lead_id: int | None = None) -> tuple[set[str], set[str], set[str]]:
    """(addresses, domains, brokerages) this note never goes to: our live-offer agents' own office is out by its
    domain AND by its name (an agent there may write from a gmail.com address)."""
    from engine.streams import s1_acquisitions as s1
    from engine.streams.s2_deal_desk_saas import in_deal_talks
    emails = set(in_deal_talks(session, now))
    from engine import listing_agents                  # v6.2 step 3e: a listing agent on any active deal never gets a buyer / partner note
    emails |= {c for c in listing_agents.contacts() if "@" in c}
    domains: set[str] = set()
    offices: set[str] = set()
    for lead in s1.live_offers(session, now):
        for c in lead.contacts:
            if c.company and brokerage_key(c.company):
                offices.add(brokerage_key(c.company))
            if c.email:
                emails.add(c.email.lower())
                if _domain(c.email) not in FREE_MAIL:
                    domains.add(_domain(c.email))
    emails |= {(e or "").lower() for (e,) in session.execute(select(FirmReply.from_email).where(
        FirmReply.status == "new", FirmReply.from_email.is_not(None)))}
    # a buyer or agent who passed never hears about that deal again (2026-11-18); one who passed on everything hears
    # nothing. A pass on one house leaves them open for the next.
    from engine import firm_outbox as _fo
    lead_id = lead_id if lead_id is not None else lead_of_key(key)
    replied = set(session.scalars(select(FirmReply.target_id).where(FirmReply.target_id.is_not(None)).distinct()))
    for t in session.scalars(select(FirmTarget).where(FirmTarget.email.is_not(None))):
        if (t.data_json or t.id in replied) and _fo.passed(session, t, lead_id):
            emails.add((t.email or "").lower())
    # already in a conversation with us (they replied, said yes, are on a trial / paying): never a cold note
    emails |= {(e or "").lower() for (e,) in session.execute(select(FirmTarget.email).where(
        FirmTarget.email.is_not(None), FirmTarget.stage.notin_(("NEW", "CONTACTED"))))}
    since = utcnow() - timedelta(days=recent_days)
    emails |= {(e or "").lower() for (e,) in session.execute(select(FirmOutbox.to_email).where(
        FirmOutbox.status == "sent", FirmOutbox.sent_at >= since))}
    emails |= {(e or "").lower() for (e,) in session.execute(select(FirmOutbox.to_email).where(
        FirmOutbox.key.like(f"partner:{key}:%")))}
    if partner_gap_days:
        # one partner note per address per `recipient_gap_days`, whatever the house (automatic blasts)
        emails |= {(e or "").lower() for (e,) in session.execute(select(FirmOutbox.to_email).where(
            FirmOutbox.kind == "partner_note", FirmOutbox.status.in_(("queued", "sent")),
            FirmOutbox.created_at >= utcnow() - timedelta(days=partner_gap_days)))}
    return {e for e in emails if e}, domains, offices


def off_market_only_emails(session: Session) -> set[str]:
    """Addresses of buyers who said a listed house doesn't interest them (a firm_target note's "off_market_only", or
    their reply, `firm_outbox.off_market_only`)."""
    out: set[str] = set()
    for email, data in session.execute(select(FirmTarget.email, FirmTarget.data_json).where(
            FirmTarget.email.is_not(None))):
        if isinstance(data, dict) and data.get("off_market_only"):
            out.add(email.lower())
    return out


def pick(session: Session, county: str, limit: int, *, now: datetime | None = None, recent_days: float = 3,
         key: str = "blast", exclude: list[str] | None = None, buyer_share: float = 0.5,
         include: list[str] | None = None, partner_gap_days: float = 0,
         off_market: bool = False, state: str | None = None, lead_id: int | None = None,
         builders: bool = False) -> list[Candidate]:
    """The best `limit` buyers and investor agents in the county, buyers first (about `buyer_share` of the list).
    `include` (addresses Claude researched for this note) go first when they pass every rule below. A buyer who told us
    they buy off-market only (`FirmTarget.data_json["off_market_only"]`) hears only about an off-market house
    (`off_market=True`); every automatic note today is about an MLS listing."""
    from engine import deal_desk as dd
    from engine import firm_outbox as fo
    from engine import state_rules
    from engine.streams import s1_acquisitions as s1
    if state and not state_rules.check_state(state)[0]:
        return []                          # 2026-11-19: a blocked (IL OK SC) or unknown state is never pitched
    if state_refusal(state):
        return []                          # 2026-11-19 (M-P0-2): PA never (Act 52 of 2024): no marketing for a fee
    if lead_id:
        from db.models import Lead as _L0
        _l0 = session.get(_L0, int(lead_id))
        if _l0 is not None and _l0.property is not None:
            from core.states import property_state as _ps0
            if state_refusal(_ps0(_l0.property)):
                return []                  # the deal's own state decides, whatever state the caller passed
    now = now or utcnow()
    county = _county(county)
    no_mail, no_domain, no_office = blocked(session, county, now, recent_days, key, partner_gap_days, lead_id)
    no_mail |= {(e or "").strip().lower() for e in exclude or [] if e}
    if not off_market:
        no_mail |= off_market_only_emails(session)

    def ok(email: str | None, target: FirmTarget | None = None, office: str | None = None) -> str | None:
        e = fo.norm_email(email)
        if not e or e in no_mail or _domain(e) in no_domain:
            return None
        if office and brokerage_key(office) in no_office:
            return None
        if fo.stop_reason(session, e, target):
            return None
        from engine import cold_guard
        if cold_guard.risky_address(e):            # relay / strict-filter / role address (2026-11-18 shield)
            return None
        return e

    buyers: list[Candidate] = []
    agents: list[Candidate] = []
    rows = session.scalars(select(FirmTarget).where(
        FirmTarget.kind.in_(BUYER_KINDS + AGENT_KINDS + ((BUILDER_KIND,) if builders else ())),
        FirmTarget.email.is_not(None), FirmTarget.stage.in_(("NEW", "CONTACTED")))).all()
    rows = [t for t in rows if t.kind != BUILDER_KIND or (t.data_json or {}).get("partner_ok")]
    # the operator handles a hand-started thread by hand; a "signed contract only" buyer hears nothing until the seller's
    # contract is executed (engine/contact_guard.py)
    from db.models import Lead as _LeadRow
    _lead = session.get(_LeadRow, int(lead_id)) if lead_id else None
    _signed = _lead is not None and str(getattr(_lead.status_stage, "value", _lead.status_stage) or "") in (
        "UNDER_CONTRACT", "ASSIGNED")
    rows = [t for t in rows if not (t.data_json or {}).get("human_thread") and not (
        (t.data_json or {}).get("buyer_stage_pref") == "signed_contract_only" and not _signed)]
    areas = s1.target_counties(session, list(rows), now) if rows else {}
    want_state = (state or "").strip().upper() or None
    for t in rows:
        here = county in {_county(c) for c in areas.get(t.id, set())} or _county(t.county) == county
        if t.kind == BUILDER_KIND:
            here = here or (fo.corridor(t.county) is not None and fo.corridor(t.county) == fo.corridor(county))
        if not here:
            continue
        t_state = str((t.data_json or {}).get("state") or "").strip().upper() if isinstance(t.data_json, dict) else ""
        if want_state and t_state and t_state != want_state:
            continue            # 2026-11-18: same-named counties (Orange, Middlesex, Union, Mercer) in NJ / NY / PA
        e = ok(t.email, t, t.org)
        if not e:
            continue
        cand = Candidate(email=e, kind=t.kind,
                         audience="buyer" if t.kind in BUYER_KINDS + (BUILDER_KIND,) else "agent",
                         name=t.name or "", org=t.org or "", target_id=t.id, score=float(t.score or 0),
                         why=f"{t.kind.replace('_', ' ')} active in {county} ({t.source or 'our records'})")
        (buyers if cand.audience == "buyer" else agents).append(cand)
    seen = {c.email for c in buyers + agents}
    for a in dd.flipper_agents(session, limit=5000, today=now.date()):
        if county not in {_county(c) for c in a.get("counties") or []}:
            continue
        e = ok(a["email"], office=a.get("company"))
        if not e or e in seen:
            continue
        seen.add(e)
        agents.append(Candidate(email=e, kind="investor_agent", audience="agent", name=a.get("name") or "",
                                org=a.get("company") or "", score=float(a.get("score") or 0),
                                why=(f"listing agent, {a.get('listings', 0)} live listings ({a.get('towns') or county}),"
                                     f" {a.get('resales', 0)} flip resales, {a.get('fixers', 0)} fixers"),
                                extra={"phone": a.get("phone") or ""}))
    buyers.sort(key=lambda c: (-c.score, c.email))
    agents.sort(key=lambda c: (-c.score, c.email))
    wanted = [e for e in (fo.norm_email(x) for x in include or []) if e]
    first = [c for e in wanted for c in buyers + agents if c.email == e][:limit]
    buyers = [c for c in buyers if c not in first]
    agents = [c for c in agents if c not in first]
    room = limit - len(first)
    n_buy = min(len(buyers), max(0, round(room * buyer_share)))
    picked = first + buyers[:n_buy] + agents[:room - n_buy]
    if len(picked) < limit:                      # fewer agents than their share: fill with the next buyers
        picked += buyers[n_buy:n_buy + limit - len(picked)]
    return picked[:limit]


def greeting(c: Candidate) -> str:
    from engine.streams.s2_deal_desk_saas import first_name
    first = first_name(c.name) if c.name else "there"
    return f"Hi {first}," if first != "there" else "Hello,"


def body_for(c: Candidate, spec: dict[str, Any], op_first: str, lead_line: str = "") -> str:
    text = str(spec.get(f"{c.audience}_body") or spec.get("body") or "").strip()
    text = re.sub(r"^(Hi|Hello)\s*(\{first\}|[A-Z][a-z]+)?,\s*", "", text)     # the greeting is ours
    if lead_line:
        text = f"{lead_line} {text}".strip()
    return "\n\n".join(x for x in (greeting(c), text, op_first) if x).strip()


def ai_line(session: Session, email: str) -> str:
    """The first sentence of the partner opener Claude wrote from this person's own listings or purchases
    (engine/ai_batch.py job D: town / type / count only, no street, no price), re-checked against the copy rules; ''
    when there is none."""
    from core.config import settings
    if not (settings().get("ai_batch") or {}).get("use_partner_openers", True):
        return ""
    try:
        from db.models import PartnerAIProfile
        from engine.ai_jobs import valid_partner_opener
        prof = session.scalar(select(PartnerAIProfile).where(PartnerAIProfile.email == email.lower()))
    except Exception:                                    # noqa: BLE001 - no profile table yet
        return ""
    text = valid_partner_opener(prof.opener if prof is not None else None)
    if not text:
        return ""
    first = re.split(r"(?<=[.?])\s+(?=[A-Z])", text)[0].strip()
    return first if first.endswith(".") else ""


def preview_text(cands: list[Candidate], spec: dict[str, Any], op_first: str) -> str:
    lines = [f"Partner note preview: {len(cands)} recipients in {_county(spec.get('county'))} County "
             f"(nothing was sent). Subject: {spec.get('subject')}", ""]
    for i, c in enumerate(cands, 1):
        who = " / ".join(x for x in (c.name, c.org) if x) or c.email
        lines += [f"{i}. {who} <{c.email}> [{c.kind}, {c.audience} text]", f"   why: {c.why}"]
    if cands:
        lines += ["", "--- buyer text ---", body_for(Candidate("x@y", "flipper", "buyer", name="Pat Sample"), spec,
                                                     op_first),
                  "", "--- agent text ---", body_for(Candidate("x@y", "investor_agent", "agent", name="Pat Sample"),
                                                     spec, op_first)]
    return "\n".join(lines)


def queue(session: Session, spec: dict[str, Any], now: datetime | None = None) -> dict[str, int]:
    """Queue the note for each picked recipient (or, with `preview`, only return the list). Returns counts."""
    from engine import firm_outbox as fo
    from engine import human_copy as hc
    from engine.streams.base import Outbound
    from engine.firm_outbox import PRIORITY_PITCH
    from engine.gmail_autopilot import now_eastern
    now = now_eastern(now).replace(tzinfo=None)          # naive Eastern, like the streams (swarm_firm.tick)
    county = _county(spec.get("county"))
    key = re.sub(r"[^a-z0-9_-]+", "-", str(spec.get("key") or f"{county.lower()}-{now:%Y%m%d}").lower())[:60]
    subject = str(spec.get("subject") or "").strip()
    if not county or not subject or not (spec.get("body") or spec.get("buyer_body") or spec.get("agent_body")):
        raise ValueError("partner_blast needs county, subject and a body")
    if any(fo.names_street(str(spec.get(k) or "")) for k in ("subject", "body", "buyer_body", "agent_body")):
        # never a street address in a partner note (operator 2026-11-14): town, type and a band only
        raise fo.AddressBlocked("a partner note must not name a street")
    lid = spec.get("lead_id") or spec.get("lead")
    builders = False
    deal_state = str(spec.get("state") or "").strip().upper() or None
    if lid:
        from db.models import Lead as _Lead
        _l = session.get(_Lead, int(lid))
        builders = bool(_l is not None and builder_deal(_l))
        if _l is not None and _l.property is not None:
            from core.states import property_state as _ps1
            deal_state = _ps1(_l.property)         # the deal's own state decides, not whatever the note said
        why = state_refusal(deal_state)
        if why is None and _l is not None:
            from engine import deal_locks as _dl0
            if _dl0.no_assignment(session, _l.id):
                why = "the seller will not take an assignment (no_assignment)"
        if why:
            raise ValueError(f"partner_blast: {why}")
    if lid and auto_cfg().get("economics_gate", True):
        # 2.4 (2026-11-18): a note's blast about a named deal is held to the same rules as the automatic ones
        from db.models import Lead
        from engine import deal_locks as dl
        lead = session.get(Lead, int(lid))
        if lead is None:
            raise ValueError("partner_blast: no such lead")
        if dl.tabled(session, lead.id):
            raise ValueError("partner_blast: that deal is tabled")
        e = deal_economics(lead)
        if not qualifies(e):
            raise ValueError("partner_blast: the deal is under the $45,000 / 15% partner gate")
    if (spec.get("summary") or spec.get("town") or lid) and not spec.get("preview"):
        # what the automatic answer to a "yes" may say before the one-sentence agreement (firm_outbox.nc_ask_text); the
        # deal's lead id and state travel with it, so the answer's own checks see them (operator-written blasts too)
        fo.save_partner_info(session, key, {"town": spec.get("town"), "summary": spec.get("summary"),
                                            "lead_id": lid, "state": deal_state})
    cands = pick(session, county, int(spec.get("limit") or 15), now=now, key=key,
                 recent_days=float(spec.get("recent_days", 3)), exclude=list(spec.get("exclude") or []),
                 buyer_share=float(spec.get("buyer_share", 0.5)), include=list(spec.get("include") or []),
                 partner_gap_days=float(spec.get("partner_gap_days", 0) or 0),
                 off_market=bool(spec.get("off_market")), state=deal_state or spec.get("state"),
                 lead_id=int(spec["lead_id"]) if spec.get("lead_id") else None, builders=builders)
    op_first = hc.operator().get("first") or ""
    out = {"blast_picked": len(cands), "blast_buyers": sum(c.audience == "buyer" for c in cands),
           "blast_agents": sum(c.audience == "agent" for c in cands), "blast_queued": 0}
    if spec.get("preview"):
        out["preview_text"] = preview_text(cands, spec, op_first)        # mailed to the operator, never logged
        return out
    for c in cands:
        t = session.get(FirmTarget, c.target_id) if c.target_id else None
        if t is None:
            t = fo.upsert_target(session, kind=c.kind, stream="s1", email=c.email, org=c.org or None,
                                 name=c.name or None, phone=(c.extra or {}).get("phone") or None, county=county,
                                 source="our listing records (listing agent)", score=c.score)
        if t is None:
            continue
        row = fo.enqueue(session, Outbound(stream="s1", key=f"partner:{key}:{c.email}"[:200], to=c.email,
                                           subject=subject, body=body_for(
                                               c, spec, op_first, ai_line(session, c.email) if spec.get("ai_openers")
                                               else ""), target_id=t.id,
                                           kind="partner_note", priority=PRIORITY_PITCH, commercial=True), now)
        if row is None or row.status != "queued":
            continue
        out["blast_queued"] += 1
        # one cold note a week: this target's other first touches waiting in the outbox step aside
        for other in session.scalars(select(FirmOutbox).where(
                FirmOutbox.target_id == t.id, FirmOutbox.status == "queued", FirmOutbox.id != row.id,
                FirmOutbox.kind.in_(fo.FIRST_TOUCH_KINDS))):
            other.status, other.reason = "skipped", "partner note sent instead"
    session.flush()
    return out


def mail_preview(text: str, county: str, now: datetime, smtp_factory: Any = None) -> bool:
    """The preview goes to the operator's own inbox (it names people and addresses: never into the public log)."""
    import os

    from engine.cloud_desk import _send_self_files
    user, pw = os.environ.get("SMTP_USER", "").strip(), os.environ.get("SMTP_APP_PASSWORD", "")
    if not user or not pw:
        return False
    try:
        _send_self_files(user, pw, f"[njw-blast] {now:%Y-%m-%d} {_county(county)} preview", text, [], smtp_factory)
    except Exception:                                    # noqa: BLE001 - a preview never stops the run
        log.exception("partner blast preview not mailed")
        return False
    return True


def count_open(session: Session) -> int:
    return int(session.scalar(select(func.count(FirmOutbox.id)).where(
        FirmOutbox.kind == "partner_note", FirmOutbox.status == "queued")) or 0)


# -- the automatic trigger (2026-11-14, the operator's CEO directive) ---------------------------------------------
AUTO_KEY = "partner_auto"
POF_KEY = "needs_pof_priority"        # swarm_state: lead id -> {"since", "county"} (operator 2026-11-17)


def pof_priority(session: Session) -> dict[str, Any]:
    """Deals whose listing agent asked for proof of funds after our written offer (`needs_pof_priority`)."""
    from db.models import SwarmState
    row = session.get(SwarmState, POF_KEY)
    return dict(row.value_json or {}) if row is not None else {}


def tag_pof(session: Session, lead: Any, county: str, today: str) -> bool:
    """Tag a deal `needs_pof_priority` (once). True when the tag is new."""
    from db.models import SwarmState
    row = session.get(SwarmState, POF_KEY)
    if row is None:
        row = SwarmState(key=POF_KEY, value_json={})
        session.add(row)
    tags = dict(row.value_json or {})
    if str(lead.id) in tags:
        return False
    tags[str(lead.id)] = {"since": today, "county": county}
    row.value_json = tags
    return True
PRODUCT = {1: "single-family", 2: "2-family", 3: "3-family", 4: "4-family"}


def auto_cfg() -> dict[str, Any]:
    from core.config import settings
    return dict(settings().get("partner_auto") or {})


def band(x: float, step: int = 25_000) -> str:
    """A rounded band around one number, at least $50K wide, never the number itself."""
    lo = int((x - step) // step) * step
    hi = -int(-(x + step) // step) * step
    return f"${lo // 1000}K-${hi // 1000}K" if lo < 1_000_000 else f"${lo / 1e6:.2f}M-${hi / 1e6:.2f}M"


def deal_economics(lead: Any, partner_email: str | None = None) -> dict[str, Any] | None:
    """The end buyer's P&L at the buyer basis (our offer + the target assignment fee), from the stored valuation
    (assumptions_json["quant"]: ARV, repairs, taxes used) and the house's state cost profile. None without a
    valuation, an ARV or our offer."""
    from core.states import property_state
    from engine import offer_math as om
    from engine import quant_pricing as qp
    p = getattr(lead, "property", None)
    v = p.current_valuation if p is not None else None
    offer = float(getattr(lead, "offer_amount", 0) or 0)
    if v is None or not offer:
        return None
    q = (v.assumptions_json or {}).get("quant") or {}
    arv = float(q.get("arv") or v.arv_estimate or 0)
    repairs = float(q.get("repairs") if q.get("repairs") is not None else (v.est_repair_cost or 0))
    if arv <= 0:
        return None
    taxes = float(q.get("annual_taxes_used") or p.annual_taxes or 0) or None
    _, fee = om.fees()
    try:
        cfg = qp.costs_for(property_state(p), city=p.city or p.municipality, county=p.county)
        if auto_cfg().get("dynamic_fee", True):
            # Prompt 4 item 4.2 (2026-11-18): the buyout fee scales with the pre-fee profit (offer_math.buyout_fee),
            # a fee already quoted to a partner stays (deal_locks.locked_fee)
            from sqlalchemy.orm import object_session
            from engine import deal_locks as dl
            gross = qp.buyer_economics(offer, arv=arv, repairs=repairs, annual_taxes=taxes, cfg=cfg)
            fee = om.buyout_fee(gross.profit, lambda f: qp.buyer_economics(
                offer + f, arv=arv, repairs=repairs, annual_taxes=taxes, cfg=cfg), arv=arv,
                locked=dl.locked_fee(object_session(lead), getattr(lead, "id", None), partner_email))
        basis = offer + fee
        econ = qp.buyer_economics(basis, arv=arv, repairs=repairs, annual_taxes=taxes, cfg=cfg)
        resale = qp.resale_costs(arv, cfg)
    except Exception:                                    # noqa: BLE001 - no numbers = the plain note
        log.exception("partner economics failed")
        return None
    carry = econ.taxes_held + econ.carry + econ.capital_cost + econ.buyer_closing
    return {"offer": offer, "fee": fee, "basis": basis, "arv": arv, "rehab": repairs,
            "contingency": econ.rehab_contingency, "taxes_held": econ.taxes_held, "carry": econ.carry,
            "capital": econ.capital_cost, "closing": econ.buyer_closing, "soft_costs": round(carry, 2),
            "all_in": econ.total_investment, "resale_net": econ.resale_net, "resale_costs": resale.total,
            "profit": econ.profit, "roi": econ.roi, "months": econ.holding_months,
            "state": property_state(p)}


def builder_deal(lead: Any) -> bool:
    """A deal a builder / developer is shown (`partner_auto.builder_min_arv` $600,000, or `builder_min_rehab` $120,000 of
    rehab: a heavy-rehab / tear-down profile)."""
    e = deal_economics(lead)
    if not e:
        return False
    c = auto_cfg()
    return float(e.get("arv") or 0) >= float(c.get("builder_min_arv", 600_000)) or \
        float(e.get("rehab") or 0) >= float(c.get("builder_min_rehab", 120_000))


def buyer_tiers(lead: Any, partner_email: str | None = None) -> dict[str, Any] | None:
    """The buyer-price ladder for one deal (operator 2026-11-18, replacing a paid chat tool's spread math): what a partner
    already quoted pays (`deal_locks.locked_fee`), the default for a new partner (the deal's `partner_fees.default`, else
    the profit tier of `offer_math.buyout_fee`) and the stretch for a deal competing buyers bid up
    (`offer_math.stretch_fee`), each with the end buyer's profit and ROI. None without numbers."""
    from sqlalchemy.orm import object_session
    from core.states import property_state
    from engine import deal_locks as dl
    from engine import offer_math as om
    from engine import quant_pricing as qp
    p = getattr(lead, "property", None)
    v = p.current_valuation if p is not None else None
    offer = float(getattr(lead, "offer_amount", 0) or 0)
    if v is None or not offer:
        return None
    q = (v.assumptions_json or {}).get("quant") or {}
    arv = float(q.get("arv") or v.arv_estimate or 0)
    repairs = float(q.get("repairs") if q.get("repairs") is not None else (v.est_repair_cost or 0))
    if arv <= 0:
        return None
    taxes = float(q.get("annual_taxes_used") or p.annual_taxes or 0) or None
    cfg = qp.costs_for(property_state(p), city=p.city or p.municipality, county=p.county)

    def econ(fee: float) -> Any:
        return qp.buyer_economics(offer + fee, arv=arv, repairs=repairs, annual_taxes=taxes, cfg=cfg)

    s = object_session(lead)
    lid = getattr(lead, "id", None)
    gross = qp.buyer_economics(offer, arv=arv, repairs=repairs, annual_taxes=taxes, cfg=cfg)
    pf = ((dl._state(s).get("partner_fees") or {}).get(str(int(lid))) or {}) if s is not None and lid else {}
    default = float(pf.get("default") or om.buyout_fee(gross.profit, lambda f: econ(f), arv=arv))
    stretch = om.stretch_fee(default, lambda f: (econ(f).roi, econ(f).profit))
    mine = (pf.get("locked") or {}).get((partner_email or "").strip().lower()) if partner_email else None   # quoted to them

    def row(fee: float) -> dict[str, Any]:
        e = econ(fee)
        return {"fee": fee, "price": round(offer + fee), "profit": round(e.profit), "roi": round(e.roi, 4)}

    return {"locked": row(mine) if mine else None, "default": row(default), "stretch": row(stretch),
            "stretch_available": stretch > default}


def qualifies(e: dict[str, Any] | None) -> bool:
    """Prompt 4 item 4.3 (2026-11-18, 350 Elmwood Terr went to a partner at 13.4%): a partner hears about a deal only
    when the end buyer clears `partner_auto.min_profit` ($45,000) AND `min_roi` (15%) at the buyer basis."""
    if not auto_cfg().get("economics_gate", True):
        return bool(e) and float(e.get("profit") or 0) > 0
    c = auto_cfg()
    return bool(e) and float(e["profit"]) >= float(c.get("min_profit", 45000)) and \
        float(e["roi"]) >= float(c.get("min_roi", 0.15))


def _round_to(x: float, step: int) -> int:
    return int(round(float(x) / step) * step)


def teaser_line(lead: Any) -> str:
    """Rounded deal economics for a cold partner note (operator 2026-11-17: "show the deal economics"): the buyer
    basis, rehab and ARV to the nearest $10K, the profit to the nearest $5K. '' when the numbers aren't there or show
    no profit (the plain note goes instead). Never the address."""
    e = deal_economics(lead)
    if not e or e["profit"] <= 0 or e["all_in"] <= 0 or not qualifies(e):
        return ""
    return (f"Target purchase ~${_round_to(e['basis'], 10_000):,}, est. rehab ~${_round_to(e['rehab'], 10_000):,}, "
            f"ARV ~${_round_to(e['arv'], 10_000):,} (nearby renovated sales), projected net investor profit "
            f"~${_round_to(e['profit'], 5_000):,} (~{round(e['roi'] * 100)}% net return after rehab, taxes and closing).")


def auto_spec(lead: Any, stage: str) -> dict[str, Any] | None:
    """The note for one warm house: county, product and a rounded band only (never the address); with
    `partner_auto.teaser_economics` also the rounded buyer basis, rehab, ARV and projected profit (`teaser_line`)."""
    p = lead.property
    county = _county(p.county if p is not None else None)
    price = float(lead.offer_amount or 0)
    if not county or not price:
        return None
    if p is not None:
        from core.states import property_state
        from engine import state_rules
        if not state_rules.check_state(property_state(p))[0]:
            return None                    # 2026-11-19: no automatic partner note on a blocked / unknown state
        from core.states import assignable
        if not assignable(property_state(p)):
            return None                    # PA: a fee for the equitable interest is licensed activity (Act 52 of 2024)
    from sqlalchemy.orm import object_session as _os0
    _s0 = _os0(lead)
    if _s0 is not None:
        from engine import deal_locks as _dl1
        if _dl1.no_assignment(_s0, lead.id):
            return None                    # the seller will not take an assignment: nothing to market to a buyer
    if auto_cfg().get("economics_gate", True):
        # 4.3: never a generic note on a deal with blank or sub-threshold economics, a tabled deal, or one we stepped
        # back from at the seller's floor
        from sqlalchemy.orm import object_session
        from engine import deal_locks as dl
        from engine import firm_outbox as fo
        e = deal_economics(lead)
        s = object_session(lead)
        if not qualifies(e) or (s is not None and (dl.tabled(s, lead.id) or dl.status_check(s, lead.id)
                                                   or fo._stepped_back(s, lead, e["basis"]))):
            return None
    product = PRODUCT.get(int(p.dwellings or 1), "multi-family")
    where = {"accepted": "with the seller's yes on price", "close": "where the seller is close on price",
             "pof": "that I'm negotiating now"}[stage]
    # 4.1 (2026-11-18): no "profit split" wording; the partner takes the deal down with all of the upside
    ask = ("Would you (or a cash-buyer client you represent) want the full underwriting breakdown to take this down "
           "as-is with 100% of the renovation and resale upside?")
    head = f"I have an as-is {product} in {county} County in the {band(price)} range {where}."
    numbers = teaser_line(lead) if auto_cfg().get("teaser_economics") else ""
    if numbers:
        head = f"{head} {numbers}"
    town = (p.city or re.sub(r"(?i)\s+(city|twp|township|boro|borough|town)$", "", p.municipality or "")).strip().title()
    summary = f"It's an as-is {product} in {town or county + ' County'}, in the {band(price)} range {where}."
    if numbers:
        summary = f"{summary} {numbers}"
    from core.states import property_state
    return {"county": county, "state": property_state(p), "limit": int(auto_cfg().get("limit", 10)),
            "key": f"auto-{lead.id}", "lead_id": lead.id,
            "town": town or f"{county} County",
            "summary": summary,
            "subject": f"As-is {product} in {county} County", "buyer_body": f"{head} {ask}",
            "agent_body": f"{head} {ask}",
            "partner_gap_days": float(auto_cfg().get("recipient_gap_days", 14)), "ai_openers": True}


# -- deal velocity (2026-11-19): fast-close deals rise in the day's send queue ---------------------------------
def velocity_facts(lead: Any) -> dict[str, Any]:
    """The facts `offer_math.velocity_score` reads, from a lead: its state, vacancy, days on market, the end buyer's profit
    at our price (the spread over the $45,000 floor) and a flood score when the property record carries one. Never raises:
    a lead with missing facts scores on what it has."""
    from sqlalchemy.orm import object_session

    from core.states import property_state
    out: dict[str, Any] = {"state": None, "vacant": None, "dom": None, "flood": None, "spread": None}
    p = getattr(lead, "property", None) if lead is not None else None
    if p is None:
        return out
    out["state"] = property_state(p)
    try:
        sig = {str(getattr(s.signal_type, "value", s.signal_type)) for s in p.active_signals}
        out["vacant"] = "VACANT" in sig or str(getattr(lead, "occupancy_status", "") or "").upper() == "VACANT"
        from engine import offer_math as om
        lst = om.listing_for(object_session(lead), lead)
        out["dom"] = getattr(lst, "days_on_market", None) if lst is not None else None
        raw = getattr(p, "raw_json", None) or {}
        out["flood"] = raw.get("flood_score") if isinstance(raw, dict) else None
        e = deal_economics(lead)
        out["spread"] = e["profit"] if e else None
    except Exception:                                      # noqa: BLE001 - ranking facts are best effort
        log.exception("velocity facts failed")
    return out


def velocity_rank(items: Any, facts_of: Any = None) -> list[Any]:
    """Re-order candidates (deals, replies, leads), fastest-closing first. STABLE: equal scores keep their input order, so
    NJ-only data with equal facts is untouched. It only re-orders: nothing is dropped and nothing is admitted, so every
    existing gate (economics, blocked state, human-only, passed) still decides who goes. `facts_of(item)` returns the facts
    dict (or the item itself is one); `partner_auto.velocity_rank: false` turns the re-ordering off."""
    from engine import offer_math as om
    seq = list(items)
    if not auto_cfg().get("velocity_rank", True) or len(seq) < 2:
        return seq
    scored = []
    for i, it in enumerate(seq):
        try:
            facts = facts_of(it) if facts_of else it
            scored.append((-om.velocity_score(facts), i, it))
        except Exception:                                  # noqa: BLE001 - an unscorable item keeps its place at score 0
            scored.append((0.0, i, it))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in scored]


def warm_stage(session: Session, lead: Any, reply: Any) -> str | None:
    """accepted / close (their number within `counter_within` of our final) / pof, on a house we can price."""
    from engine import offer_math as om
    intents = set(reply.intents_json or [])
    try:
        f = om.firm_offer(lead, session)
    except Exception:                                    # noqa: BLE001 - an unpriceable house gets no blast
        return None
    if f.tier == "skip" or not lead.offer_amount:
        return None
    if "ACCEPT" in intents and "UNDER_CONTRACT" not in intents:
        return "accepted"
    if reply.counter_amount and f.final and float(reply.counter_amount) <= float(f.final) + float(
            auto_cfg().get("counter_within", 25000)):
        return "close"
    if "POF_REQUEST" in intents:
        return "pof"
    return None


def _county_recent(session: Session, county: str, days: int) -> bool:
    """A partner note went to that county inside `days` (queued counts: the outbox may still be sending it)."""
    return bool(session.scalar(select(FirmOutbox.id).join(FirmTarget, FirmTarget.id == FirmOutbox.target_id).where(
        FirmOutbox.kind == "partner_note", FirmOutbox.created_at >= utcnow() - timedelta(days=days),
        FirmTarget.county == county).limit(1)))


def auto_run(session: Session, now: datetime | None = None) -> dict[str, int]:
    """Queue partner notes for houses that just turned warm (one blast per house, `max_per_day` a day, no county
    blasted in the last 7 days). Counts only."""
    from db.models import InboundReply, Lead, SwarmState
    c = auto_cfg()
    if not c.get("enabled"):
        return {}
    from engine.gmail_autopilot import now_eastern
    today = now_eastern(now).date().isoformat()
    row = session.get(SwarmState, AUTO_KEY)
    state = dict(row.value_json or {}) if row is not None else {}
    done = dict(state.get("leads") or {})
    used_today = sum(1 for d in done.values() if d == today)
    out = {"auto_blasts": 0, "auto_queued": 0}
    # the windows follow the run's own clock (naive UTC like created_at), so a replayed or tested run sees its own day
    if now is not None:
        from datetime import timezone as _tz
        ref = now.astimezone(_tz.utc).replace(tzinfo=None) if now.tzinfo else now
    else:
        ref = utcnow()
    since = ref - timedelta(days=2)
    replies = session.scalars(select(InboundReply).where(
        InboundReply.created_at >= since, InboundReply.lead_id.is_not(None),
        InboundReply.status.notin_(("bounce", "auto_reply"))).order_by(InboundReply.created_at.desc())).all()
    replies = velocity_rank(replies, lambda rep: velocity_facts(session.get(Lead, rep.lead_id)))
    pof_today = 0
    pof_tags = pof_priority(session)
    for rep in replies:
        pof_on = bool(c.get("pof_priority", True)) and str(rep.lead_id) not in pof_tags
        if str(rep.lead_id) in done and not pof_on:
            continue
        lead = session.get(Lead, rep.lead_id)
        from engine import deal_locks as _dl
        if lead is not None and _dl.tabled(session, lead.id):
            continue                       # tabled (2026-11-18, 33 Fixture Ln): no more partner notes on it
        stage = warm_stage(session, lead, rep) if lead is not None else None
        if str(rep.lead_id) in done and stage != "pof":
            continue                                      # decided once per house; only a new POF tag reopens it
        spec = auto_spec(lead, stage) if stage else None
        if spec is None:
            continue
        if stage == "pof" and pof_on:
            # operator 2026-11-17 (25 Specimen Ln): the agent won't present our written offer without proof of
            # funds -> tag the deal and blast that county's top 5-10 money partners now, ahead of every other cold
            # note; the county / daily blast gaps don't apply (own cap `pof_max_per_day`)
            if pof_today >= int(c.get("pof_max_per_day", 4)):
                continue
            tag_pof(session, lead, spec["county"], today)
            pof_tags[str(lead.id)] = {"since": today}
            done[str(rep.lead_id)] = today
            res = queue(session, {**spec, "key": f"pof-{lead.id}", "limit": int(c.get("pof_limit", 10)),
                                  "partner_gap_days": float(c.get("pof_recipient_gap_days", 3))}, now)
            out["pof_blasts"] = out.get("pof_blasts", 0) + 1
            out["auto_queued"] += int(res.get("blast_queued", 0))
            pof_today += 1
            continue
        if used_today >= int(c.get("max_per_day", 2)):
            continue
        done[str(rep.lead_id)] = today                    # decided once per house, blasted or not
        if _county_recent(session, spec["county"], int(c.get("county_gap_days", 7))):
            continue                                      # that county heard from us recently
        res = queue(session, spec, now)
        out["auto_blasts"] += 1
        out["auto_queued"] += int(res.get("blast_queued", 0))
        used_today += 1
    if c.get("daily_sweep"):
        # 2026-11-14 scale-up (30 partner / buyer notes a day): every county with a live offer (our number on the
        # table, the agent in touch inside `live_days`) gets its co-buyer note again every `house_gap_days`, not only
        # the day a reply turns warm; county + product + band only, never the address or our number
        from db.models import Lead as _Lead
        from engine.scoring import listing_off_market
        live = ref - timedelta(days=int(c.get("live_days", 21)))
        for lead in velocity_rank(session.scalars(select(_Lead).where(
                _Lead.offer_amount.is_not(None), _Lead.last_contact_at >= live,
                _Lead.status_stage.notin_(("DEAD", "DO_NOT_CONTACT", "CLOSED", "ASSIGNED")))).all(), velocity_facts):
            if used_today >= int(c.get("max_per_day", 2)):
                break
            last = done.get(str(lead.id))
            if last and (date.fromisoformat(last) + timedelta(days=int(c.get("house_gap_days", 7)))).isoformat() > today:
                continue
            if lead.property is None or listing_off_market(lead.property):
                continue
            from engine import deal_locks as _dl2
            if _dl2.tabled(session, lead.id):
                continue
            spec = auto_spec(lead, "accepted" if str(lead.status_stage) == "UNDER_CONTRACT" else "pof")
            if spec is None or _county_recent(session, spec["county"], int(c.get("county_gap_days", 7))):
                continue
            done[str(lead.id)] = today
            res = queue(session, {**spec, "key": f"sweep-{lead.id}-{today}"}, now)
            out["auto_blasts"] += 1
            out["auto_queued"] += int(res.get("blast_queued", 0))
            used_today += 1
    if row is None:
        row = SwarmState(key=AUTO_KEY, value_json={})
        session.add(row)
    row.value_json = {"leads": done}
    session.flush()
    return out
