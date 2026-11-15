"""Deal locks (operator 2026-11-14, after the desk answered 1534 Asbury Ave's "Not interested ... client not interested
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
# 1534 Asbury Ave got the same "$511,800 ceiling" e-mail twice, two days apart. A second ceiling / best-and-final /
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
    return hc.investor_disclosure(company)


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
    return hc.conversational_disclosure(company)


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
