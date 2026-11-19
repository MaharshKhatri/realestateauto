"""Deal locks (operator 2026-11-14, after the desk answered 27 Demo Ave's "Not interested ... client not interested
in assignment of contract" with the same ceiling e-mail and PDF it had sent two days earlier, assignment line and all).

Three per-deal switches, kept in swarm_state `deal_locks` and set by sealed-note items:

- **human_only** (`{"human_only": {"street" | "lead" | "email": ...}}`): nothing goes out to that lead's agent or that
  e-mail address by itself: no Touch 2, fact check, auto-approved answer, outbound batch card, 48-hour nudge, s8
  fallout note, released sample, payment link or partner agreement ask. A reply on it waits in Action Needed, and the
  operator gets a "[njw-hold] ..." e-mail with the agent's words and the drafted answer the same desk run. Answers go
  out only through the operator: a sealed-note reply, or task approve on that reply.
- **no_assignment** (set by itself when an agent writes "not interested in assignment of contract", or by a note):
  the lead is also human_only, and nothing automatic sends it a "may assign the contract" line again.
- **direct buyer** (`{"direct_buyer": {"street": ..., "entity": "<LLC>"}}`): the operator's money partner buys
  directly (no assignment). Every priced e-mail and LOI on that lead names the entity as the buyer and says the offer
  is not assignable, instead of "Maharsh Khatri and/or assigns" (CFA: each line true for the deal as structured).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

log = logging.getLogger(__name__)
KEY = "deal_locks"


def _state(session: Session) -> dict[str, Any]:
    from db.models import SwarmState
    row = session.get(SwarmState, KEY)
    data = dict(row.value_json or {}) if row is not None else {}
    data.setdefault("human_only_leads", [])
    data.setdefault("human_only_emails", [])
    data.setdefault("no_assignment", [])
    data.setdefault("direct_buyers", {})
    return data


def _save(session: Session, data: dict[str, Any]) -> None:
    from db.models import SwarmState
    row = session.get(SwarmState, KEY)
    if row is None:
        row = SwarmState(key=KEY, value_json={})
        session.add(row)
    row.value_json = data
    session.flush()


def _email(email: str | None) -> str:
    return (email or "").strip().lower()


def lead_emails(session: Session, lead_id: int) -> list[str]:
    """The lead's listing-agent e-mails (a held lead holds its agent too)."""
    from db.models import Lead
    from engine import agent_outreach as ao
    lead = session.get(Lead, lead_id)
    agent = ao.agent_contact(lead) if lead is not None else None
    return [_email(agent.email)] if agent is not None and agent.email else []


WARM_STAGES = {"OFFER_SENT_TO_AGENT", "OFFER_MADE", "NEGOTIATING", "UNDER_CONTRACT", "ASSIGNED"}


def warm_hold_on() -> bool:
    from core.config import settings
    return bool((settings().get("deal_locks", {}) or {}).get("warm_human_only", True))


def warm(session: Session, lead_id: int | None) -> bool:
    """A live negotiation (operator 2026-11-14: "no auto-send on offer sent / negotiating / warm / accepted threads"):
    a written offer on record, an offer-stage lead, or an offer logged to its agent. Nothing goes out on it by itself;
    the reply waits with its draft and the operator gets the [njw-hold] e-mail."""
    if lead_id is None or not warm_hold_on():
        return False
    from sqlalchemy import select

    from db.models import Interaction, Lead
    lead = session.get(Lead, int(lead_id))
    if lead is None:
        return False
    stage = getattr(lead, "status_stage", None)
    if lead.offer_amount or str(getattr(stage, "value", stage) or "") in WARM_STAGES:
        return True
    return bool(session.scalar(select(Interaction.id).where(Interaction.lead_id == lead.id,
                                                            Interaction.outcome == "OFFER_SENT_TO_AGENT").limit(1)))


def locked(session: Session, lead_id: int | None = None, email: str | None = None) -> bool:
    """An explicit human-only lock on the deal or the address (a sealed note, a no-assignment reply, a direct buyer)."""
    data = _state(session)
    if lead_id is not None and int(lead_id) in {int(x) for x in data["human_only_leads"]}:
        return True
    e = _email(email)
    return bool(e) and e in set(data["human_only_emails"])


def human_only(session: Session, lead_id: int | None = None, email: str | None = None) -> bool:
    """Nothing goes out by itself: an explicit lock, or a live negotiation on the lead (warm)."""
    return locked(session, lead_id=lead_id, email=email) or warm(session, lead_id)


# -- the ceiling goes out once per house (operator 2026-11-14, Rule C) ---------------------------------------------
# 27 Demo Ave got the same "$515,000 ceiling" e-mail twice, two days apart. A second ceiling / best-and-final /
# "my max" e-mail on one house is refused at agent_outreach.deliver, whoever drafted it.
CEILING = re.compile(r"\b(?:my ceiling (?:is|stays)|best and final|my (?:max|maximum)(?: on [^.?!\n]{1,60})? is)\b", re.I)


def ceiling_sent(session: Session, lead_id: int | None) -> bool:
    if lead_id is None:
        return False
    if int(lead_id) in {int(x) for x in _state(session).get("ceiling_sent", [])}:
        return True
    from sqlalchemy import select

    from db.models import InboundReply
    for an in session.scalars(select(InboundReply.analysis_json).where(
            InboundReply.lead_id == int(lead_id), InboundReply.status.in_(("auto_sent", "approved", "sent")))).all():
        if CEILING.search(str((an or {}).get("reply_text") or "")):
            return True
    return False


def record_ceiling(session: Session, lead_id: int | None) -> None:
    if lead_id is None:
        return
    data = _state(session)
    data.setdefault("ceiling_sent", [])
    if int(lead_id) not in data["ceiling_sent"]:
        data["ceiling_sent"].append(int(lead_id))
        _save(session, data)


def lock(session: Session, lead_id: int | None = None, email: str | None = None) -> None:
    data = _state(session)
    if lead_id is not None and int(lead_id) not in data["human_only_leads"]:
        data["human_only_leads"].append(int(lead_id))
        for e in lead_emails(session, int(lead_id)):
            if e not in data["human_only_emails"]:
                data["human_only_emails"].append(e)
    e = _email(email)
    if e and e not in data["human_only_emails"]:
        data["human_only_emails"].append(e)
    _save(session, data)


def unlock(session: Session, lead_id: int | None = None, email: str | None = None) -> None:
    data = _state(session)
    if lead_id is not None:
        data["human_only_leads"] = [x for x in data["human_only_leads"] if int(x) != int(lead_id)]
    e = _email(email)
    if e:
        data["human_only_emails"] = [x for x in data["human_only_emails"] if x != e]
    _save(session, data)


# -- dead leads (2026-11-17) -----------------------------------------------------------------------------------------
# A hard pass in writing (engine/reply_negotiator.py HARD_PASS: "Not interested ... wish you the best in your home
# search", "call other agents with nonsense", "we went thru this already") or a sealed note {"dead": "<reason>"} ends the
# deal: the lead is DEAD, its follow-up cleared, and it is human-only, so nothing automatic goes to that agent about that
# house again (Touch 2, auto-approved drafts, the outbound batch, the drip's nudges). agent_outreach.deliver refuses
# every e-mail on a dead or hard-passed lead, whoever drafted it.
DEAD_STAGES = {"DEAD", "DO_NOT_CONTACT"}


def walkthrough(session: Session | None, lead_id: int | None) -> dict[str, Any] | None:
    """A confirmed walkthrough kept on the deal (operator 2026-11-18, 14 Example Ave: Thursday 2:00 PM with Pat Example,
    confirmed by her at 4:22 PM): {"when", "with", "confirmed", "source"}. Shown in `[njw-brief]` and the hold alert;
    nothing automatic ever reschedules, cancels or re-asks it (a human-only deal sends nothing by itself)."""
    if session is None or lead_id is None:
        return None
    return (_state(session).get("walkthroughs") or {}).get(str(int(lead_id)))


def set_walkthrough(session: Session, lead_id: int, when: str, with_name: str, confirmed: str | None = None,
                    source: str = "operator") -> None:
    data = _state(session)
    rows = dict(data.get("walkthroughs") or {})
    rows[str(int(lead_id))] = {"when": str(when)[:32], "with": str(with_name)[:80], "confirmed": confirmed,
                               "source": source[:40]}
    data["walkthroughs"] = rows
    _save(session, data)


def status_check(session: Session | None, lead_id: int | None) -> dict[str, Any] | None:
    """A listing the operator flagged as unconfirmed (operator 2026-11-18: 63 Fixture Ave "Pending" since 11/14,
    19 Dummy Ave "removed" 11/4): {"status", "since", "source"} or None. While flagged the desk pitches it to no partner
    (memo, teaser, sweep), sends no cold e-mail about it and spends no live re-value on it; answers to an agent who
    wrote back still go. Cleared with a note's `{"status_check": false}` once the listing is confirmed live."""
    if session is None or lead_id is None:
        return None
    return (_state(session).get("status_checks") or {}).get(str(int(lead_id)))


def set_status_check(session: Session, lead_id: int, status: str, since: str | None = None,
                     source: str = "operator") -> None:
    data = _state(session)
    rows = dict(data.get("status_checks") or {})
    rows[str(int(lead_id))] = {"status": str(status)[:24], "since": since, "source": source[:40]}
    data["status_checks"] = rows
    _save(session, data)


def clear_status_check(session: Session, lead_id: int) -> None:
    data = _state(session)
    rows = dict(data.get("status_checks") or {})
    if rows.pop(str(int(lead_id)), None) is not None:
        data["status_checks"] = rows
        _save(session, data)


def locked_fee(session: Session | None, lead_id: int | None, email: str | None = None) -> float | None:
    """The buyout fee for this deal: the one already quoted to this partner (`partner_fees.locked`), else the deal's
    default for new partners (`partner_fees.default`, 2026-11-18: $20,000 on 14 Example Ave once the contract arrived),
    else the deal's locked fee (Prompt 4 item 4.2: {"locked_fee": N}). None = the profit tier decides."""
    if session is None or lead_id is None:
        return None
    st = _state(session)
    pf = (st.get("partner_fees") or {}).get(str(int(lead_id))) or {}
    mail = (email or "").strip().lower()
    if mail and (pf.get("locked") or {}).get(mail):
        return float(pf["locked"][mail])
    if pf.get("default"):
        return float(pf["default"])
    v = (st.get("locked_fees") or {}).get(str(int(lead_id)))
    return float(v) if v else None


def set_partner_fees(session: Session, lead_id: int, *, default: float | None = None,
                     locked: dict[str, float] | None = None, stretch: float | None = None) -> None:
    data = _state(session)
    rows = dict(data.get("partner_fees") or {})
    cur = dict(rows.get(str(int(lead_id))) or {})
    if default:
        cur["default"] = float(default)
    if stretch:
        cur["stretch"] = float(stretch)             # the validated stretch fee (partner_blast.buyer_tiers)
    if locked:
        cur["locked"] = {**(cur.get("locked") or {}), **{k.strip().lower(): float(v) for k, v in locked.items()}}
    rows[str(int(lead_id))] = cur
    data["partner_fees"] = rows
    _save(session, data)


def set_locked_fee(session: Session, lead_id: int, fee: float) -> None:
    data = _state(session)
    fees = dict(data.get("locked_fees") or {})
    fees[str(int(lead_id))] = float(fee)
    data["locked_fees"] = fees
    _save(session, data)


def tabled(session: Session | None, lead_id: int | None) -> dict[str, Any] | None:
    """The deal is tabled (operator 2026-11-18, a deal whose seller's floor is above anything a
    partner would pay): {"since", "seller_floor", "reason"} or None. No partner note, sweep or memo goes out on it."""
    if session is None or lead_id is None:
        return None
    return (_state(session).get("tabled") or {}).get(str(int(lead_id)))


def mark_tabled(session: Session, lead: Any, *, seller_floor: float | None = None, reason: str = "tabled",
                now: datetime | None = None) -> None:
    """Table a deal: the seller's floor goes on the lead (last_counter_amount) and it leaves every partner pitch."""
    data = _state(session)
    rows = dict(data.get("tabled") or {})
    rows[str(lead.id)] = {"since": f"{now or datetime.now():%Y-%m-%d}", "seller_floor": seller_floor,
                          "reason": reason[:80]}
    data["tabled"] = rows
    _save(session, data)
    if seller_floor:
        lead.last_counter_amount = float(seller_floor)
    from engine import human_copy as hc
    lead.notes = "\n".join(x for x in (lead.notes, f"{now or datetime.now():%Y-%m-%d}: tabled ({reason[:60]})"
                                       + (f", seller floor {hc.money(seller_floor)}" if seller_floor else "")) if x)


def untable(session: Session, lead_id: int) -> None:
    data = _state(session)
    rows = dict(data.get("tabled") or {})
    if rows.pop(str(int(lead_id)), None) is not None:
        data["tabled"] = rows
        _save(session, data)


def mark_dead(session: Session, lead: Any, reason: str, *, now: datetime | None = None,
              lock_email: bool = False) -> None:
    """DEAD, no follow-up, human-only (the lead; the agent's address too when `lock_email`), a dated note."""
    reason = " ".join(str(reason or "dead").split())[:80] or "dead"
    lead.status_stage = "DEAD"
    lead.next_followup_at = None
    stamp = f"{now or datetime.now():%Y-%m-%d}"
    line = f"{stamp}: dead: {reason}"
    if line not in (lead.notes or ""):
        lead.notes = f"{lead.notes or ''}\n{line}".strip()[-4000:]
    data = _state(session)
    if int(lead.id) not in {int(x) for x in data["human_only_leads"]}:
        data["human_only_leads"].append(int(lead.id))
    if lock_email:
        for e in lead_emails(session, int(lead.id)):
            if e not in data["human_only_emails"]:
                data["human_only_emails"].append(e)
    data.setdefault("dead", {})[str(int(lead.id))] = reason
    _save(session, data)


def hard_passed(session: Session, lead_id: int | None) -> bool:
    """Any inbound reply on the lead was a hard pass: stored that way, or read that way now (a row stored before the
    rule), wherever it sits in the thread (one of our e-mails may have gone out after it)."""
    if lead_id is None:
        return False
    from sqlalchemy import select

    from db.models import InboundReply
    from engine import reply_negotiator as rn
    rows = session.execute(select(InboundReply.intents_json, InboundReply.body_text, InboundReply.match_method).where(
        InboundReply.lead_id == int(lead_id), InboundReply.status.not_in(("bounce", "auto_reply")))).all()
    if any("HARD_PASS" in (intents or []) for intents, _, _ in rows):
        return True
    if not rn.hard_pass_on():
        return False
    from engine.gmail_autopilot import strip_quoted
    return any(body and (method or "") != "vip_pocket" and rn.hard_pass(strip_quoted(body)) for _, body, method in rows)


def dead_reason(session: Session, lead_id: int | None) -> str | None:
    """Why nothing may go to this lead's agent: "hard_pass: ..." / "dead: ...", or None."""
    if lead_id is None:
        return None
    from db.models import Lead
    lead = session.get(Lead, int(lead_id))
    if lead is None:
        return None
    if hard_passed(session, lead.id):
        return "hard_pass: the agent closed the door in writing; nothing more goes to them about this house"
    stage = str(getattr(lead.status_stage, "value", lead.status_stage) or "")
    if stage in DEAD_STAGES:
        why = (_state(session).get("dead") or {}).get(str(int(lead.id)))
        return f"dead: the lead is {stage.lower().replace('_', ' ')}" + (f" ({why})" if why else "")
    return None


def mark_no_assignment(session: Session, lead_id: int) -> None:
    data = _state(session)
    if int(lead_id) not in data["no_assignment"]:
        data["no_assignment"].append(int(lead_id))
    _save(session, data)
    lock(session, lead_id=lead_id)


def no_assignment(session: Session, lead_id: int | None) -> bool:
    return lead_id is not None and int(lead_id) in {int(x) for x in _state(session)["no_assignment"]}


def set_direct_buyer(session: Session, lead_id: int, entity: str) -> None:
    entity = " ".join(str(entity or "").split())
    if not entity:
        raise ValueError("direct buyer needs the entity's legal name")
    data = _state(session)
    data["direct_buyers"][str(int(lead_id))] = {"entity": entity[:120]}
    _save(session, data)
    lock(session, lead_id=lead_id)


def direct_buyer(session: Session | None, lead_id: int | None) -> str | None:
    if session is None or lead_id is None:
        return None
    return (_state(session)["direct_buyers"].get(str(int(lead_id))) or {}).get("entity")


def disclosure(session: Session | None, lead_id: int | None, company: str) -> str:
    """The "Who's buying" line for this lead: the direct buyer when one is set, else the investor / may-assign line."""
    from engine import human_copy as hc
    entity = direct_buyer(session, lead_id)
    if entity:
        return (f"Who's buying: {entity}, buying directly as a principal together with {company or 'me'} (neither a "
                f"licensed agent). This offer is not assignable: the buyer on the contract is {entity}.")
    if not _assignable(session, lead_id):
        return (f"Who's buying: {company or 'I'}, an investor buying directly as a principal, not a licensed agent; I "
                "close in my own name or in a joint-venture entity I'm a member of, and this offer is not assigned or "
                "sold to anyone for a fee.")
    return hc.investor_disclosure(company, hc.lead_state_of(session, lead_id))


def _assignable(session: Session | None, lead_id: int | None) -> bool:
    """Pennsylvania offers are never assignable (Act 52 of 2024 licenses wholesaling): core/states.py."""
    if session is None or lead_id is None:
        return True
    from core.states import assignable, lead_state
    from db.models import Lead
    return assignable(lead_state(session.get(Lead, lead_id)))


def short_disclosure(session: Session | None, lead_id: int | None, company: str = "") -> str:
    """The one who's-buying line under the signature of a priced reply in a live thread (human_copy.conversational)."""
    from engine import human_copy as hc
    entity = direct_buyer(session, lead_id)
    if entity:
        return f"Buyer: {entity}, buying directly as a principal; this offer is not assignable."
    if not _assignable(session, lead_id):
        return ("I'm an investor buying directly as a principal, cash and as-is, not a licensed agent; I close in my own "
                "name or a joint-venture entity I'm a member of, and the offer is not assigned.")
    return hc.conversational_disclosure(company, hc.lead_state_of(session, lead_id))


def buyer_name(session: Session | None, lead_id: int | None) -> str:
    """The buyer on an LOI / contract for this lead."""
    from engine.contracts import buyer_entity
    from core.config import settings
    if not _assignable(session, lead_id):            # Pennsylvania: no "and/or assigns" (Act 52 of 2024)
        return direct_buyer(session, lead_id) or str(settings().operator.get("company_name") or "Buyer")
    return direct_buyer(session, lead_id) or buyer_entity()


def alert(subject: str, text: str, now: datetime | None = None, smtp_factory: Any = None) -> bool:
    """An e-mail to the operator's own inbox (never to anyone else)."""
    from engine import ceo_audit
    try:
        return ceo_audit.mail(text, now or datetime.now(), smtp_factory, subject=subject[:150])
    except Exception as exc:                        # noqa: BLE001 - an alert never breaks the desk run
        log.warning("hold alert failed: %s", type(exc).__name__)
        return False


def send_alerts(session: Session, now: datetime | None = None, smtp_factory: Any = None) -> int:
    """One "[njw-hold] ..." e-mail per held reply not yet announced: the agent's words and the drafted answer."""
    from sqlalchemy import select

    from db.models import InboundReply, Lead
    sent = 0
    rows = session.scalars(select(InboundReply).where(InboundReply.status == "needs_approval",
                                                      InboundReply.lead_id.is_not(None))).all()
    for r in rows:
        an = dict(r.analysis_json or {})
        if an.get("hold_alerted") or not human_only(session, lead_id=r.lead_id, email=r.from_email):
            continue
        lead = session.get(Lead, r.lead_id)
        street = (lead.property.street_address or "").title() if lead is not None and lead.property else f"lead #{r.lead_id}"
        draft = (an.get("reply_text") or an.get("email_text") or an.get("draft") or "").strip()
        text = "\n".join([
            f"{street}: the agent replied and the desk is holding it for you (human-only deal or a live negotiation).", "",
            "Their words:", (r.body_text or "").strip()[:2000], "",
            f"The desk read it as: {r.headline or '-'}",
            f"What the desk would have done: {r.note or '-'}", "",
            "Drafted answer (NOT sent):", draft[:2000] or "(none)", "",
            "Tell Claude in the chat what to send (or YES to this draft); nothing goes out until you do."])
        if alert(f"[njw-hold] {street}: reply waiting for your YES", text, now, smtp_factory):
            r.analysis_json = {**an, "hold_alerted": True}
            sent += 1
    # a money partner / B2B prospect on hold (their firm reply waits for the operator)
    from db.models import FirmReply
    data = _state(session)
    done = set(data.get("alerted_firm") or [])
    for fr in session.scalars(select(FirmReply).where(FirmReply.status.in_(("new", "nc_asked")))).all():
        if fr.id in done or not human_only(session, email=fr.from_email):
            continue
        text = "\n".join([f"{fr.from_email} replied (human-only contact). Nothing went out by itself.", "",
                          "Their words:", (fr.body_text or "").strip()[:2000], "",
                          "Tell Claude in the chat what to send."])
        if alert(f"[njw-hold] {fr.from_email}: reply waiting for you", text, now, smtp_factory):
            done.add(fr.id)
            sent += 1
    data["alerted_firm"] = sorted(done)[-500:]
    _save(session, data)
    return sent
