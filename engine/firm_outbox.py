"""The firm's one way out: every stream's proposed e-mail, deduplicated, checked, allocated and sent (2026-11-09).

Priorities (`research_firm.caps`, rolling 24 hours, counted from what this outbox actually sent):
1. replies in a live B2B thread: no cap of their own (Gmail's safety ceiling `outreach.reply_daily_limit` covers
   everything the account sends, agent e-mails included);
2. deal-desk pitches (flippers, flipper-connected agents) and warm follow-ups: `research_firm.caps.p2` (25);
3. specialty B2B (attorneys, contractors, lenders, CPAs, net sheets): `research_firm.caps.p3` (10).
Cold pitches go out only on weekdays inside `research_firm.business_hours` (9 AM-5 PM Eastern), at most `research_firm.per_run` (6) per
desk run, 8-20 s apart; replies inside `outreach.send_hours`.

Every message carries the operator's signature, postal address and "no more" opt-out (CAN-SPAM 15 U.S.C. 7704);
a commercial pitch also says it is a commercial message. Nothing goes to an address that opted out, bounced, sits on
a listing agent's stop list or belongs to a target marked OPTED_OUT / LOST. A target gets at most one cold pitch per
`research_firm.pitch_gap_days` (6) and `research_firm.max_touches` (2) cold touches in all; a reply ends cold touches.
"""
from __future__ import annotations

import base64
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.config import settings
from db.models import Contact, ContactType, FirmOutbox, FirmReply, FirmTarget, utcnow
from engine import throughput as tp
from engine.streams.base import PRIORITY_PITCH, PRIORITY_REPLY, PRIORITY_SPECIALTY, Outbound

log = logging.getLogger(__name__)

STAGES = ("NEW", "CONTACTED", "REPLIED", "INTERESTED", "TRIAL", "PAYING", "LOST", "OPTED_OUT")
CLOSED = ("LOST", "OPTED_OUT")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)


def cfg() -> dict[str, Any]:
    return dict(settings().get("research_firm") or {})


def _now(now: datetime | None) -> datetime:
    from engine.gmail_autopilot import now_eastern
    return now_eastern(now).replace(tzinfo=None)


# -- targets ------------------------------------------------------------------------------------------------------
def frozen() -> set[str]:
    """Streams whose cold pitches and nudges are paused (`research_firm.frozen_streams`, 2026-11-14: ~90 subscription
    pitches, 0 replies). Their replies, released samples and paid deliveries still go."""
    return {str(x) for x in (cfg().get("frozen_streams") or [])}


COLD_PITCH_KINDS = ("pitch", "followup")


def norm_email(email: str | None) -> str | None:
    e = (email or "").strip().lower()
    return e if _EMAIL.match(e) else None


def upsert_target(session: Session, *, kind: str, stream: str, email: str | None, org: str | None = None,
                  name: str | None = None, phone: str | None = None, website: str | None = None,
                  town: str | None = None, county: str | None = None, source: str | None = None,
                  score: float | None = None, data: dict[str, Any] | None = None) -> FirmTarget | None:
    """One row per e-mail address (a target without an e-mail is kept only when it has a website or phone)."""
    e = norm_email(email)
    row = session.scalar(select(FirmTarget).where(FirmTarget.email == e)) if e else None
    if row is None and not e:
        if not (website or phone) or not org:
            return None
        row = session.scalar(select(FirmTarget).where(FirmTarget.email.is_(None), FirmTarget.org == org,
                                                      FirmTarget.kind == kind))
    if row is None:
        row = FirmTarget(kind=kind, stream=stream, email=e, stage="NEW")
        session.add(row)
    for attr, val in (("org", org), ("name", name), ("phone", phone), ("website", website), ("town", town),
                      ("county", county), ("source", source)):
        if val:
            setattr(row, attr, str(val).strip()[:400])
    if score is not None:
        row.score = float(score)
    if data:
        row.data_json = {**(row.data_json or {}), **data}
    session.flush()
    return row


def _street_token(prop: Any) -> str:
    return ((getattr(prop, "street_address", "") or "").lower().split() or [""])[0]


def pitched_lead_ids(session: Session, t: FirmTarget, before: datetime | None = None) -> set[int]:
    """The houses this partner was told about: `data_json.pitched_leads` (every memo records its houses),
    `pitched_<street number / name>` flags a note set for a hand-sent pitch (operator 2026-11-18: `pitched_14`), and the
    lead-scoped memo rows we sent (`memo:<message>:<ids>`, only those sent before `before` when given)."""
    from db.models import Lead, Property
    d = t.data_json or {}
    ids = {int(x) for x in d.get("pitched_leads") or [] if str(x).isdigit()}
    for k, v in d.items():
        if v and k.startswith("pitched_") and k != "pitched_leads":
            token = k[len("pitched_"):].replace("_", " ")
            ids |= set(session.scalars(select(Lead.id).join(Property, Property.id == Lead.property_id).where(
                func.lower(Property.street_address).like(f"{token.lower()}%"))))
    q = select(FirmOutbox.key, FirmOutbox.sent_at).where(FirmOutbox.target_id == t.id, FirmOutbox.status == "sent",
                                                         FirmOutbox.key.like("memo:%"))
    for key, sent_at in session.execute(q):
        if before is not None and sent_at is not None and sent_at > before:
            continue
        tail = key.rsplit(":", 1)[-1]
        ids |= {int(x) for x in tail.split("-") if x.isdigit() and len(x) < 8}
    return ids


def _text_pass_leads(session: Session, t: FirmTarget) -> set[int]:
    """The houses a partner's own reply passed on: those pitched to them before their earliest reply that reads as a pass
    ("I have already been in it. I am going to pass." answers the pitch it came after, not every house we ever send)."""
    cut = None
    for body, at in session.execute(select(FirmReply.body_text, FirmReply.created_at).where(
            FirmReply.target_id == t.id, FirmReply.body_text.is_not(None)).order_by(FirmReply.id).limit(8)):
        if _NOT.search((body or "")[:600]):
            cut = at if cut is None or at < cut else cut
    return pitched_lead_ids(session, t, before=cut) if cut is not None else set()


def passed(session: Session | None, t: FirmTarget | None, lead_id: int | None = None, *,
           flags_only: bool = False) -> str | None:
    """Why this partner / buyer won't hear about this deal (None = they will). Per deal (operator 2026-11-18: Jon Sample
    passing on 14 Example Ave must not erase him for the next house; he got an automatic 14 memo 32 minutes after his
    pass): `data_json.passed_leads` {lead id: date}, a `passed_<street number>` flag (`passed_14`), or, unless
    `flags_only`, a reply of theirs that reads as a pass, for the houses pitched to them before it. Blanket (every deal,
    `lead_id` None or not): `data_json.passed` truthy or `disposition` pass. A note's firm_target data
    `{"passed_14": ""}` / `{"passed": 0}` clears a flag."""
    if t is None:
        return None
    d = t.data_json or {}
    if d.get("passed") or str(d.get("disposition") or "").lower() in ("pass", "passed"):
        return "passed on everything"
    if lead_id is None:
        return None
    if str(int(lead_id)) in (d.get("passed_leads") or {}):
        return "passed on this deal"
    tokens = {k[len("passed_"):].replace("_", " ").lower() for k, v in d.items()
              if v and k.startswith("passed_") and k != "passed_leads"}
    if tokens and session is not None:
        from db.models import Lead
        lead = session.get(Lead, int(lead_id))
        street = (getattr(getattr(lead, "property", None), "street_address", "") or "").lower()
        if lead is not None and any(street.startswith(tok) for tok in tokens if tok):
            return "passed on this deal"
    if not flags_only and session is not None and t.id and int(lead_id) in _text_pass_leads(session, t):
        return "their reply passes on this deal"
    return None


def stop_reason(session: Session, email: str, target: FirmTarget | None = None, *, human: bool = False,
                lead_id: int | None = None) -> str | None:
    """Why nothing may go to this address (None = it may). `human`: the operator's own answer in a thread: only the
    flagged passes and closed stages stop it, never a pass the desk merely read out of a reply. `lead_id`: the deal the
    e-mail is about, so a partner who passed on it hears nothing more about it (and about nothing else is affected)."""
    from engine import agent_outreach as ao
    e = norm_email(email)
    if not e:
        return "no valid e-mail"
    if e in ao.bounced_emails(session):
        return "bounced before"
    t = target or session.scalar(select(FirmTarget).where(FirmTarget.email == e))
    if t is not None and t.stage in CLOSED:
        return f"target {t.stage.lower()}"
    if t is not None and not human and (t.data_json or {}).get("do_not_cold_email"):
        return "do not cold e-mail: " + str((t.data_json or {}).get("do_not_cold_email_reason") or "flagged")
    why_passed = passed(session, t, lead_id, flags_only=human)
    if why_passed:
        return why_passed
    if session.scalar(select(Contact.id).where(func.lower(Contact.email) == e, Contact.dnc_status == "dnc").limit(1)):
        return "on a stop list"
    from engine.gmail_autopilot import credentials
    own = ((credentials() or ("", ""))[0] or "").lower()
    if own and e == own:
        return "own address"
    return None


# -- queueing -----------------------------------------------------------------------------------------------------
def _attachments(paths: list[Path]) -> list[dict[str, str]]:
    out = []
    for p in paths or []:
        p = Path(p)
        if p.exists() and p.stat().st_size <= 12_000_000:      # Gmail takes 25 MB per message (base64 ~1.37x)
            out.append({"name": p.name, "b64": base64.b64encode(p.read_bytes()).decode("ascii")})
    return out


SAMPLE_DEFAULT = ("Here's the 1-page sheet (attached): the first rows in full, the rest with the street hidden. The "
                  "full weekly version is a flat monthly research fee with no commission or per-deal pay; reply "
                  "\"start\" and I'll set it up.")


# ---- Partner address guard (operator 2026-11-14, after a co-buyer got two street addresses and prices in his first
# answer): a partner / buyer-note conversation never carries a street number + street name until that recipient agreed
# not to go around us (FirmTarget.data_json["nda_signed"] = 1: their one-sentence agreement, or a sealed note after a
# call). Town, property type, price band and rent / resale summaries are fine; the exact address waits.
PARTNER_KINDS = ("partner_note", "buyer_note")
_SUFFIX = (r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Ct|Court|Pl|Place|Blvd|Boulevard|Ter|Terr|Terrace|Way|"
           r"Pkwy|Parkway|Cir|Circle|Hwy|Highway|Plz|Plaza|Pike|Sq|Square|Trl|Trail|Row|Crescent|Cres|Aly|Alley)")
STREET = re.compile(rf"\b\d{{1,6}}(?:-\d{{1,6}})?[A-Za-z]?\s+(?:[NSEW]\.?\s+)?(?:(?:\d{{1,3}}(?:st|nd|rd|th)|[A-Za-z][A-Za-z'.]*)\s+){{1,4}}"
                    rf"{_SUFFIX}\b\.?", re.I)
NC_ASK = ("Reply \"I agree not to contact the listing agent or seller directly without Maharsh\" or give me a quick call "
          "at {phone}, and I'll send the exact addresses and agent threads right over.")
NC_ASK_EMAIL = ("Reply \"I agree not to contact the listing agent or seller directly without Maharsh\" and I'll send the "
                "exact addresses and numbers right over by email.")
_AGREE_RE = re.compile(r"\b(i|we)\s+(?:hereby\s+)?agree\b[^.?!]{0,80}\b(not|never|won'?t)\b[^.?!]{0,40}\b(contact|go around|"
                    r"circumvent|reach out|approach)"
                    # 2026-11-17 (Yara): "I will not contact either party and work with you" is the same promise
                    r"|\b(i|we)\s+(?:will\s+not|won'?t|will\s+never|shall\s+not|promise\s+not\s+to)\s+(?:directly\s+)?"
                    r"(?:contact|go around|circumvent|reach out to|approach)\s+(?:either\s+(?:party|of them)|both|the\s+"
                    r"(?:listing\s+agent|agent|seller|owner|sellers)|them)\b"
                    r"|\b(i|we)\s+(?:will\s+not|won'?t|will\s+never|shall\s+not)\s+(?:go around|circumvent|cut out)\s+"
                    r"(?:you|maharsh)\b"
                    # Prompt 4 item 4.3b (2026-11-18): a standalone "Agreed" / "Yes I agree" / "Ok agreed" answering
                    # our one-sentence request, and "I will not contact either party"
                    r"|^\W*(?:(?:yes|yep|ok(?:ay)?|sure|absolutely|definitely)[\s,.!]*)?(?:i\s+)?agree(?:d)?\s*(?:[.!,]|$)"
                    r"|\bi\s+will\s+not\s+contact\s+either\s+party\b", re.I | re.M)
# M-P1-10 (2026-11-19): "Agreed, the price is a bit high ..." answers something else. A match counts only when the sentence
# that holds it carries no clause that takes it back or qualifies it (price talk, but / however / if / unless ...).
_AGREE_BREAKS = re.compile(
    r"\b(?:but|however|although|though|unless|except|if|whereas|yet|provided|until)\b"
    r"|\bprice\b[^.?!\n]{0,40}\b(?:high|steep|too|low|off|much|more|less|lower|higher)\b"
    r"|\b(?:too|bit|little|pretty|quite|very|so)\s+(?:high|steep|expensive|much|low)\b"
    r"|\b(?:not\s+sure|don'?t\s+know|need\s+to\s+(?:think|talk|check|see|run)|think\s+about|get\s+back\s+to\s+you)\b",
    re.I)


class _AgreeMatcher:
    """`_AGREE.search(text)`: the agreement regex above, applied one sentence at a time (see `_AGREE_BREAKS`)."""

    @staticmethod
    def search(text: str | None) -> "re.Match[str] | None":
        body = text or ""
        for m in _AGREE_RE.finditer(body):
            starts = [body.rfind(c, 0, m.start()) for c in ".!?\n"]
            lo = max(starts) + 1 if max(starts) >= 0 else 0
            hi = m.end()
            if not m.group(0).rstrip().endswith((".", "!", "?")):          # the match stopped mid-sentence: read on
                tail = re.search(r"[.!?](?=\s|$)|\n", body[hi:])
                hi = hi + tail.start() if tail else len(body)
            if not _AGREE_BREAKS.search(body[lo:hi]):
                return m
        return None


_AGREE = _AgreeMatcher()

# "How are you getting paid?" / "How am I getting paid?" / "Are you wholesale?" (Prompt 4 item 4.1): answered inside
# the one memo, never as a second e-mail
_PAY_Q = re.compile(r"(?i)how\s+(?:are\s+you|am\s+i|do\s+you|does\s+this|is\s+this)\b[^.?!]{0,30}\b(?:paid|get\s+paid|"
                    r"make\s+money|compensat)|\bare\s+you\s+(?:a\s+)?wholesal|\bwhat(?:'s| is)\s+your\s+(?:fee|cut)\b")
# Prompt 4 item 4.1: the co-principal structure, in the memo's opening paragraph
CO_PRINCIPAL = ("I'm a principal investor negotiating directly with the seller / listing agent (as an unrepresented buyer, "
                "so there is no commission conflict with the listing broker). Once our number is accepted, you or your "
                "investor client can take 100% of the deal at closing at the Target All-In Acquisition Price shown below "
                "(which includes my co-principal JV release on the settlement statement, leaving 100% of the renovation "
                "and resale profit to your side), and if you represent a buyer client, you represent them on the "
                "purchase and get the renovated resale listing.")
# Prompt 4 item 4.4a: sub-market corridors (ranking after the partner's own county)
CORRIDORS: dict[str, tuple[str, ...]] = {
    "north_nj": ("Bergen", "Passaic", "Hudson", "Essex", "Union", "Morris"),
    "central_shore_nj": ("Middlesex", "Somerset", "Mercer", "Monmouth", "Ocean"),
    "south_nj": ("Atlantic", "Cape May", "Camden", "Burlington"),
    "lower_hudson_ny": ("Westchester", "Rockland", "Orange", "Putnam"),
    "long_island_ny": ("Nassau", "Suffolk"),
    "eastern_pa": ("Northampton", "Lehigh", "Monroe", "Bucks"),
}


def corridor(county: str | None) -> str | None:
    c = re.sub(r"(?i)\s+county$", "", (county or "").strip()).lower()
    return next((k for k, v in CORRIDORS.items() if c in {x.lower() for x in v}), None)


class AddressBlocked(ValueError):
    """A street address in a partner / buyer thread before the recipient's non-circumvention."""


def names_street(text: str | None) -> bool:
    """A street number + street name in the text (our own postal address in a footer doesn't count)."""
    from engine import human_copy as hc
    body = text or ""
    own = (hc.operator().get("postal") or "").split(",")[0].strip()
    if own:
        body = body.replace(own, " ")
    return bool(STREET.search(body))


def nda_signed(target: FirmTarget | None) -> bool:
    return bool(target is not None and (target.data_json or {}).get("nda_signed"))


def partner_thread(session: Session, target: FirmTarget | None, kind: str | None = None) -> bool:
    """The recipient got (or is getting) a partner / buyer note: our deals are on the table with them."""
    if kind in PARTNER_KINDS:
        return True
    if target is None:
        return False
    return bool(session.scalar(select(FirmOutbox.id).where(FirmOutbox.target_id == target.id,
                                                           FirmOutbox.kind.in_(PARTNER_KINDS)).limit(1)))


def address_block(session: Session, target: FirmTarget | None, kind: str | None, body: str | None) -> str | None:
    if names_street(body) and partner_thread(session, target, kind) and not nda_signed(target):
        return "street address before the partner's non-circumvention (nda_signed)"
    return None


def partner_info(session: Session, key: str) -> dict[str, Any]:
    """What a partner blast may say before the agreement (town, types, band, rent / resale summary)."""
    from db.models import SwarmState
    row = session.get(SwarmState, "partner_blasts")
    return dict(((row.value_json or {}) if row is not None else {}).get(key) or {})


def save_partner_info(session: Session, key: str, info: dict[str, Any]) -> None:
    from db.models import SwarmState
    clean = {k: str(v).strip() for k, v in info.items() if k in ("town", "summary", "lead_id", "state") and v}
    if any(names_street(v) for v in clean.values()):
        raise AddressBlocked("a partner summary must not name a street")
    row = session.get(SwarmState, "partner_blasts")
    if row is None:
        row = SwarmState(key="partner_blasts", value_json={})
        session.add(row)
    data = dict(row.value_json or {})
    data[key] = {**dict(data.get(key) or {}), **clean}
    row.value_json = data
    session.flush()


def nc_ask_text(session: Session, target: FirmTarget, blast_key: str | None) -> str:
    """The automatic answer to a partner's yes: what we may say now, then the one-sentence agreement or a call."""
    from engine import human_copy as hc
    from engine import partner_blast as _pb
    info = partner_info(session, blast_key) if blast_key else {}
    if blast_key and _pb.blast_refusal(session, blast_key):
        # 2026-11-19 (M-P0-2): never replay a saved blast summary (town, band, economics) for a deal that is not marketed
        # for a fee (Pennsylvania, a blocked state, no-assignment): the generic line only
        info = {}
    op = hc.operator()
    # the same person-name test as every other greeting (2026-11-15: a brokerage in the name field, "Keller ...",
    # had greeted Julia Park as "Hi Keller,"): a brokerage, a company or a lone token gets "Hello,"
    from engine.streams.s2_deal_desk_saas import greeting
    hello = greeting(target.name) if target.name and target.kind not in ("flipper",) else "Hello,"
    summary = info.get("summary") or (f"Both houses are in {info['town']}." if info.get("town") else
                                      "They're the houses from my note.")
    ask = NC_ASK_EMAIL if hc.email_only() else NC_ASK.format(phone=op.get("phone") or "my cell")
    return f"{hello} thanks for getting back to me. {summary} " + ask


# ---- The Investor Profit Waterfall Memo (operator 2026-11-17): once a partner signed the one-sentence
# non-circumvention, the answer is our warm deals in their county with the full math (never "I don't have one under
# contract today"). Allowed to carry street addresses only because nda_signed is set; every other partner rule holds.
def _money(x: float | None) -> str:
    return f"${float(x or 0):,.0f}"


def _target_counties(session: Session, target: FirmTarget) -> list[str]:
    """FirmTarget.county, else the county list in data_json, else where its own records place it (s1)."""
    def norm(c: Any) -> str:
        return re.sub(r"(?i)\s+county$", "", str(c or "").strip()).title()
    if (target.county or "").strip():
        return [norm(target.county)]
    data = target.data_json if isinstance(target.data_json, dict) else {}
    listed = data.get("counties")
    if isinstance(listed, str):
        listed = [x for x in re.split(r"[,;/]", listed)]
    if isinstance(listed, list) and [c for c in listed if str(c).strip()]:
        return [norm(c) for c in listed if str(c).strip()]
    try:
        from engine.streams import s1_acquisitions as s1
        return sorted({norm(c) for c in s1.target_counties(session, [target], utcnow()).get(target.id, set()) if c})
    except Exception:                                    # noqa: BLE001 - no area known: nearest by our live offers
        return []


def _other_contract(session: Session, lead: Any) -> bool:
    """The listing agent's newest reply says the house is under contract with someone else (a backup is still live)."""
    from db.models import InboundReply
    rep = session.scalar(select(InboundReply).where(InboundReply.lead_id == lead.id,
                                                    InboundReply.status.notin_(("bounce", "auto_reply")))
                         .order_by(InboundReply.created_at.desc()).limit(1))
    intents = set((rep.intents_json or []) if rep is not None else [])
    return "UNDER_CONTRACT" in intents and "BACKUP" not in intents


def _closed_deal(session: Session, lead: Any) -> bool:
    """The door is shut: a dead / hard-passed lead, or the listing agent's newest reply is a plain no (REJECT, e.g.
    "considerably higher offers have been rejected") that no backup / counter keeps alive. Never pitched to a partner
    (operator 2026-11-17: 21 Demo Rd went to a Westchester partner after its seller had turned us down)."""
    from db.models import InboundReply
    from engine import deal_locks as dl
    if dl.dead_reason(session, lead.id) or dl.tabled(session, lead.id):
        return True                        # dead, or tabled (2026-11-18: the seller's floor is above a partner's reach)
    rep = session.scalar(select(InboundReply).where(InboundReply.lead_id == lead.id,
                                                    InboundReply.status.notin_(("bounce", "auto_reply")))
                         .order_by(InboundReply.created_at.desc()).limit(1))
    intents = set((rep.intents_json or []) if rep is not None else [])
    return "REJECT" in intents and not intents & {"BACKUP", "COUNTER", "ACCEPT"}


STEP_BACK = re.compile(r"step back for now|can'?t get to \$|(?:do|does)(?: not|n'?t) reach \$|more than (?:i|the house) can pay",
                       re.I)


def _stepped_back(session: Session, lead: Any, basis: float | None = None) -> bool:
    """We already told the agent the number doesn't work ("step back for now", "can't get to $", "don't reach $") and
    the seller hasn't come down since: their newest stated number is not lower than the one we turned down, and not
    within the buyer basis a partner would be shown (operator 2026-11-17: 70-72 Mock Ave and 56 N Mock St went to a
    Passaic partner after their sellers held at $529,900 / $380,000)."""
    from db.models import InboundReply
    rows = session.scalars(select(InboundReply).where(
        InboundReply.lead_id == lead.id, InboundReply.status.notin_(("bounce", "auto_reply")))
        .order_by(InboundReply.created_at)).all()
    declined = None
    for i, r in enumerate(rows):
        text = str((r.analysis_json or {}).get("reply_text") or "")
        if STEP_BACK.search(text) and r.status in ("sent", "approved", "auto_sent", "dismissed", "answered"):
            declined = i
    if declined is not None:
        turned = rows[declined].counter_amount
        lower = [x for x in rows[declined + 1:] if x.counter_amount and turned and x.counter_amount < turned]
        if not lower:
            return True
    their = float(lead.last_counter_amount or 0)
    return bool(basis and their and their > basis)


def _target_state(session: Session, counties: list[str]) -> str | None:
    """The state (NJ / PA / NY) the partner's own counties sit in, from our parcels there; None when unknown."""
    if not counties:
        return None
    from sqlalchemy import func

    from core.states import property_state
    from db.models import Property
    seen: dict[str, int] = {}
    for c in counties:
        for prop in session.scalars(select(Property).where(func.lower(Property.county) == c.lower()).limit(5)):
            st = property_state(prop)
            seen[st] = seen.get(st, 0) + 1
    return max(seen, key=seen.get) if seen else None


def _offer_sent(session: Session, lead: Any) -> bool:
    from db.models import Interaction
    return bool(session.scalar(select(Interaction.id).where(Interaction.lead_id == lead.id,
                                                            Interaction.outcome == "OFFER_SENT_TO_AGENT").limit(1)))


def _top_comps(session: Session, v: Any, n: int = 3) -> list[str]:
    from engine.compliance import address_suppressed
    from core.text import postal_title
    comps = [c for c in (v.comps_json or []) if isinstance(c, dict) and c.get("address") and c.get("sold_price")]
    comps.sort(key=lambda c: (c.get("bucket") != "renovated", float(c.get("distance_mi") or 99),
                              -float(c.get("sold_price") or 0)))
    # Prompt 4 item 4.4c: no distressed comp under 70% of the top comp's $/sqft; title-cased streets; distance, not date
    psf = [float(c["sold_price"]) / float(c["sqft"]) for c in comps if float(c.get("sqft") or 0) > 0]
    top = max(psf) if psf else 0.0
    out = []
    for c in comps:
        if address_suppressed(session, str(c["address"])):
            continue
        if top and float(c.get("sqft") or 0) > 0 and float(c["sold_price"]) / float(c["sqft"]) < 0.7 * top:
            continue
        street = postal_title(str(c["address"]).split(",")[0].strip()) or str(c["address"])
        dist = f"{float(c['distance_mi']):.2f} mi" if c.get("distance_mi") not in (None, "") else ""
        out.append(f"{street} ({_money(c['sold_price'])}{', ' + dist if dist else ''})")
        if len(out) >= n:
            break
    return out


WATCH_KEY = "notify_on_price"


def watch_price(session: Session, lead_id: int, emails: list[str]) -> None:
    """Partners to tell once a house has our number in writing (operator 2026-11-18: 350 Elmwood Terr -> two
    partners who already agreed not to go around us). swarm_state `notify_on_price`: lead -> {emails, told}."""
    from db.models import SwarmState
    row = session.get(SwarmState, WATCH_KEY)
    if row is None:
        row = SwarmState(key=WATCH_KEY, value_json={})
        session.add(row)
    state = dict(row.value_json or {})
    cur = dict(state.get(str(int(lead_id))) or {})
    cur["emails"] = sorted({*(cur.get("emails") or []), *(norm_email(e) for e in emails if norm_email(e))})
    cur.setdefault("told", [])
    state[str(int(lead_id))] = cur
    row.value_json = state
    session.flush()


def unwatch_price(session: Session, lead_id: int, emails: list[str]) -> None:
    """Take partners off a house's price watch (2026-11-18: a partner who only wants deals with the seller's price
    agreed, or off-market)."""
    from db.models import SwarmState
    row = session.get(SwarmState, WATCH_KEY)
    if row is None:
        return
    state = dict(row.value_json or {})
    cur = dict(state.get(str(int(lead_id))) or {})
    drop = {norm_email(e) for e in emails}
    cur["emails"] = [e for e in cur.get("emails") or [] if e not in drop]
    state[str(int(lead_id))] = cur
    row.value_json = state
    session.flush()


def notify_priced(session: Session, now: datetime | None = None) -> int:
    """Each watched house that now passes the memo's own rules (our number in writing, live, not closed, the partner's
    state) goes to each watching partner who agreed not to go around us, once, as a one-house memo in their thread.
    Returns how many were queued."""
    from db.models import FirmReply, Lead, SwarmState
    row = session.get(SwarmState, WATCH_KEY)
    state = dict(row.value_json or {}) if row is not None else {}
    queued = 0
    for lid, cur in list(state.items()):
        lead = session.get(Lead, int(lid))
        if lead is None or not lead.offer_amount:
            continue
        told = set(cur.get("told") or [])
        for e in cur.get("emails") or []:
            if e in told:
                continue
            t = session.scalar(select(FirmTarget).where(FirmTarget.email == e))
            if t is None or not nda_signed(t):
                continue
            if lead.id not in {d.id for d in warm_deals(session, t, 10, now)}:
                continue
            last = session.scalar(select(FirmReply).where(FirmReply.target_id == t.id).order_by(FirmReply.id.desc())
                                  .limit(1))
            if last is None:
                continue
            if queue_memo(session, t, last.message_id, last.from_email or t.email, last.subject or "", now,
                          lead_ids={lead.id}, force=True):
                told.add(e)
                queued += 1
        cur["told"] = sorted(told)
        state[lid] = cur
    if row is not None:
        row.value_json = state
    session.flush()
    return queued


def warm_deals(session: Session, target: FirmTarget, limit: int = 3, now: datetime | None = None) -> list[Any]:
    """Our live offers a partner may hear about after the agreement: their county first, then the rest (newest
    contact first) in the partner's own state only; never closed (a no / polite close / hard pass), under contract with
    someone else, no-assignment, a direct buyer other than them, a
    non-assignable state, a suppressed address, or a house without the numbers."""
    from core.states import assignable, property_state
    from engine import deal_locks as dl
    from engine import partner_blast as pb
    from engine.streams import s1_acquisitions as s1
    from engine.streams.base import address_ok
    ref = now or utcnow()
    who = {pb.brokerage_key(x) for x in (target.org, target.name) if x}
    counties = _target_counties(session, target)
    state = _target_state(session, counties)
    deals = []
    signed_only = (target.data_json or {}).get("buyer_stage_pref") == "signed_contract_only"
    for lead in s1.live_offers(session, ref, days=21):
        p = lead.property
        stage = str(getattr(lead.status_stage, "value", lead.status_stage) or "")
        if stage in ("DEAD", "DO_NOT_CONTACT", "CLOSED") or p is None:
            continue
        # a "signed contract only" buyer hears only about deals whose seller contract is executed (contact_guard); every
        # other partner only about deals not yet under contract
        if signed_only != (stage in ("UNDER_CONTRACT", "ASSIGNED")):
            continue
        if (_other_contract(session, lead) and not signed_only) or dl.no_assignment(session, lead.id) \
                or not assignable(property_state(p)):
            continue
        if _closed_deal(session, lead):
            continue                                  # a no, a polite close or a hard pass: never pitched again
        if dl.status_check(session, lead.id):
            continue                                  # listing flagged pending / removed: not pitched until confirmed
        if passed(session, target, lead.id):
            continue                                  # this partner passed on this deal (and only this one)
        if state and property_state(p) != state:
            continue                                  # an NY partner hears about NY houses, an NJ partner about NJ
        buyer = dl.direct_buyer(session, lead.id)
        if buyer and pb.brokerage_key(buyer) not in who:
            continue
        econ = pb.deal_economics(lead)
        if not address_ok(session, p) or econ is None or econ["profit"] <= 0 or not pb.qualifies(econ):
            continue                                  # no address we may name, or under $45K / 15% (4.3): not offered
        if _stepped_back(session, lead, econ["basis"]):
            continue                                  # we stepped back and the seller still holds above our number
        deals.append(lead)
    local = {c.lower() for c in counties}
    lanes = {corridor(c) for c in counties} - {None}
    # 4.4a: the partner's own county, then their sub-market corridor, then the rest of their state; newest first
    deals.sort(key=lambda ld: (pb._county(ld.property.county).lower() not in local if local else False,
                               corridor(pb._county(ld.property.county)) not in lanes if lanes else False,
                               -(ld.last_contact_at or datetime.min).timestamp() if ld.last_contact_at else 0))
    return deals[:limit]


def _specs(p: Any, ask: float | None) -> str:
    bits = []
    units = int(p.dwellings or 1)
    if units > 1:
        bits.append(f"{units}-family")
    if p.beds:
        bits.append(f"{p.beds:g} bed")
    if p.baths:
        bits.append(f"{p.baths:g} bath")
    if p.sqft:
        bits.append(f"{int(p.sqft):,} sqft")
    if p.year_built:
        bits.append(f"built {p.year_built}")
    if p.annual_taxes:
        bits.append(f"taxes {_money(p.annual_taxes)}/yr")
    if ask:
        bits.append(f"asking {_money(ask)}")
    return ", ".join(bits)


def queue_memo(session: Session, t: FirmTarget, message_id: str, to: str, subject: str,
               now: datetime | None = None, lead_ids: set[int] | None = None, force: bool = False) -> bool:
    """Queue the waterfall memo in the partner's thread (once per message), True when it was queued. A partner who
    already got the numbers (`memo_sent`, set too when the operator sent them by hand: firm_target data) gets no second
    memo by itself, unless `force` (a watched house just got its price: `notify_priced`)."""
    if (t.data_json or {}).get("memo_sent") and not force:
        return False
    if passed(session, t):
        return False                        # they passed on everything: no memo, however it was triggered
    t._memo_leads = []
    memo = waterfall_memo(session, t, now=_now(now), lead_ids=lead_ids)     # passed deals are filtered inside (warm_deals)
    if not memo:
        return False
    subj = re.sub(r"(?i)^\s*(re|fwd?):\s*", "", subject or "").strip()
    sent = enqueue(session, Outbound(stream=t.stream or "s1", key=f"memo:{message_id}"[:200], to=to,
                                     subject=f"Re: {subj}"[:250], body=memo, priority=PRIORITY_REPLY, kind="reply",
                                     target_id=t.id, in_reply_to=message_id, commercial=False)
                   if not lead_ids else
                   Outbound(stream=t.stream or "s1", key=f"memo:{message_id}:{'-'.join(map(str, sorted(lead_ids)))}"[:200],
                            to=to, subject=f"Re: {subj}"[:250], body=memo, priority=PRIORITY_REPLY, kind="reply",
                            target_id=t.id, in_reply_to=message_id, commercial=False), now)
    if sent is None or sent.status != "queued":
        return False
    pitched = sorted({*((t.data_json or {}).get("pitched_leads") or []), *getattr(t, "_memo_leads", [])})
    t.data_json = {**(t.data_json or {}), "memo_sent": _now(now).isoformat(timespec="minutes"),
                   **({"pitched_leads": pitched} if pitched else {})}
    return True


def waterfall_memo(session: Session, target: FirmTarget, limit: int = 3, now: datetime | None = None,
                   lead_ids: set[int] | None = None) -> str | None:
    """The Investor Profit Waterfall Memo for a partner who signed the non-circumvention (`nda_signed`): the top 1-3
    warm deals in their county with the street, specs, a truthful status line, the waterfall (our price + the
    assignment fee = their basis, + rehab and carry = all-in, ARV estimate and resale net, projected profit) and three
    comparable sales. None when there is no warm deal or they haven't signed (nothing goes by itself)."""
    from engine import partner_blast as pb
    from engine.streams.s2_deal_desk_saas import greeting
    from engine.underwriter import asking_price
    if not nda_signed(target):
        return None
    deals = warm_deals(session, target, limit if not lead_ids else 50, now)
    if lead_ids:
        deals = [d for d in deals if d.id in lead_ids]
    if not deals:
        return None
    target._memo_leads = [d.id for d in deals]          # queue_memo records the houses this memo carried
    hello = greeting(target.name) if target.name and target.kind not in ("flipper",) else "Hello,"
    n = len(deals)
    lines = [f"{hello} thank you. {CO_PRINCIPAL} Here {'is the deal' if n == 1 else f'are the {n} deals'} I'm "
             "working on now, with the full numbers as I run them:"]
    for i, lead in enumerate(deals, 1):
        p = lead.property
        e = pb.deal_economics(lead, target.email)       # this partner's quoted fee, else the deal's default
        v = p.current_valuation
        town = (p.city or re.sub(r"(?i)\s+(city|twp|township|boro|borough|town)$", "", p.municipality or "")).strip()
        street = re.sub(r"\s+", " ", (p.street_address or "").strip()).title()
        try:
            from core.text import postal_title
            street = postal_title(p.street_address or "") or street
        except Exception:                                # noqa: BLE001 - plain title case is fine
            pass
        where = ", ".join(x for x in (street, town.title(), f"{pb._county(p.county)} County") if x)
        # 4.2 confidentiality shield (2026-11-18: a memo printed "my written offer of $370,000" and the itemized fee):
        # the seller-side contract price never appears, so a forwarded memo can't expose it
        if _offer_sent(session, lead):
            status = "Status: our cash offer is in with the listing agent."
        else:
            status = "Status: negotiating with the listing agent; nothing is in writing yet."
        soft = e["taxes_held"] + e["carry"] + e["capital"] + e["closing"]
        block = ["", f"{i}. {where}"]
        specs = _specs(p, asking_price(p))
        if specs:
            block.append(f"   {specs}")
        block += [
            f"   {status}",
            f"   Target All-In Buyer Acquisition Price: {_money(e['basis'])} cash, as-is (inclusive of co-principal JV "
            "release at closing, 100% of renovation and resale profit to Buyer)",
            f"   + Rehab estimate: {_money(e['rehab'] + e['contingency'])} (incl. {_money(e['contingency'])} "
            "contingency)",
            f"   + Taxes, insurance and utilities, cost of money and your closing over {e['months']} months: "
            f"{_money(soft)}",
            f"   = Total all-in: {_money(e['all_in'])}",
            f"   ARV estimate: {_money(e['arv'])}; resale net after commission and transfer costs: "
            f"{_money(e['resale_net'])}",
            f"   Projected net profit: {_money(e['profit'])} ({e['roi'] * 100:.1f}% on the all-in)",
        ]
        comps = _top_comps(session, v) if v is not None else []
        if comps:
            block.append("   Comparable sales: " + "; ".join(comps))
        lines += block
    signed = all(str(getattr(d.status_stage, "value", d.status_stage) or "") in ("UNDER_CONTRACT", "ASSIGNED")
                 for d in deals)
    lines += ["", (("It's under contract now. When attorney review ends" if n == 1 else
                    "These are under contract now. When attorney review ends") if signed else
                   "It isn't under contract yet. When it is and attorney review ends" if n == 1 else
                   "None of these is under contract yet. When one is and attorney review ends")
              + ", you (or your client) take it at the Target All-In Acquisition Price shown. The ARV and rehab are my "
              "estimates from "
              "public records and the listing, so please run your own numbers. "
              + ("Reply if it fits, with a redacted proof of funds." if n == 1 else
                 "Reply with which one fits and a redacted proof of funds.")]
    return "\n".join(lines)


def _drop(session: Session, row: FirmOutbox, status: str, reason: str | None) -> None:
    """Close a queued row as skipped / blocked and count it by short reason code (swarm_state `skip_counts`). A dropped row
    is not a send: it takes no per-run, pace, clock or daily-cap slot, and the caller goes on to the next row."""
    row.status, row.reason, row.attachments_json = status, reason, []
    tp.count_skip(session, tp.reason_code(reason))


def enqueue(session: Session, ob: Outbound, now: datetime | None = None) -> FirmOutbox | None:
    """Store one proposed e-mail under its key. Returns None when the key was already used (never twice).

    The 2-step funnel (2026-11-10): a cold pitch / follow-up never carries an attachment. Its PDFs become the held
    sample (the masked `sample_path` version when one was written), released in the prospect's thread by
    `handle_reply` when they answer yes."""
    if session.scalar(select(FirmOutbox.id).where(FirmOutbox.key == ob.key)):
        return None
    if ob.kind in ("pitch", "followup") and ob.attachments:
        from engine.streams.base import sample_path
        if not ob.sample_attachments:
            ob.sample_attachments = [sample_path(a) if sample_path(a).exists() else Path(a) for a in ob.attachments]
        ob.attachments = []
    target = session.get(FirmTarget, ob.target_id) if ob.target_id else None
    why = stop_reason(session, ob.to, target, human=bool(ob.human), lead_id=ob.lead_id)
    if why is None and (ob.kind in PARTNER_KINDS or str(ob.key).startswith(("memo:", "jvdoc:", "corridor:", "price:", "pricememo:"))):
        from engine import listing_agents                  # v6.2 step 3e: never a buyer / partner / JV note to an active deal's listing agent
        if listing_agents.is_listing_agent(ob.to):
            why = "listing agent on an active deal: no buyer, partner or JV note"
    if why is None and ob.commercial and ob.kind in COLD_PITCH_KINDS and ob.stream in frozen():
        why = "stream frozen: no cold pitches (research_firm.frozen_streams)"
    if why is None and ob.kind == "pitch" and target is not None:
        why = _pitch_block(session, target, now)
    blocked = address_block(session, target, ob.kind, f"{ob.subject}\n{ob.body}")
    if not blocked and not ob.human:
        from engine import deal_locks as dl
        if dl.human_only(session, lead_id=ob.lead_id, email=ob.to):
            blocked = "human-only deal: only the operator's own answers go to this address"
    if why is None and ob.kind == "followup" and target is not None and ob.commercial and \
            not ob.key.startswith("nudge:"):
        # one sequence per target: the outbox's own in-thread nudge and close-the-loop note (queue_nudges) are the
        # only follow-ups, whatever a stream proposes
        why = "the in-thread nudges follow up (one sequence per target)"
    row = FirmOutbox(key=ob.key[:200], stream=ob.stream, priority=int(ob.priority), kind=ob.kind,
                     target_id=ob.target_id, lead_id=ob.lead_id, to_email=(norm_email(ob.to) or ob.to)[:160],
                     subject=ob.subject[:250], body=ob.body, in_reply_to=ob.in_reply_to,
                     cc=", ".join(dict.fromkeys(c.strip().lower() for c in (ob.cc or []) if c and "@" in c)) or None,
                     attachments_json=_attachments(ob.attachments) if why is None else [],
                     status="skipped" if why else "queued", reason=why)
    if why is None and blocked:
        _drop(session, row, "blocked", blocked)
    if not ob.commercial and row.kind in ("pitch", "followup"):
        row.kind = "notice"                       # a non-commercial note (no ad line), still logged and gated
    session.add(row)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        return None
    if row.status == "skipped":
        tp.count_skip(session, tp.reason_code(row.reason))
    if row.status == "queued" and ob.sample_attachments and ob.target_id:
        files = _attachments(ob.sample_attachments)
        if files and not session.scalar(select(FirmOutbox.id).where(FirmOutbox.key == f"{ob.key}:sample")):
            subj = ob.subject if ob.subject.lower().startswith("re:") else f"Re: {ob.subject}"
            session.add(FirmOutbox(key=f"{ob.key}:sample"[:200], stream=ob.stream, priority=PRIORITY_REPLY,
                                   kind="sample", target_id=ob.target_id, lead_id=ob.lead_id, to_email=row.to_email,
                                   subject=subj[:250], body=(ob.sample_body or SAMPLE_DEFAULT).strip(),
                                   attachments_json=files, status="held", reason="waits for a yes"))
            session.flush()
    return row


def release_sample(session: Session, target: FirmTarget, reply_message_id: str | None,
                   reply_subject: str | None = None, stream: str | None = None) -> FirmOutbox | None:
    """A prospect said yes: their newest held sample (of the stream they answered, when known) goes out next in their
    own thread (priority 1). A yes to an s1 buy-box note releases nothing: there is no sample in that conversation."""
    q = select(FirmOutbox).where(FirmOutbox.target_id == target.id, FirmOutbox.kind == "sample",
                                 FirmOutbox.status == "held")
    if stream:
        q = q.where(FirmOutbox.stream == stream)
    row = session.scalar(q.order_by(FirmOutbox.id.desc()).limit(1))
    if row is None:
        return None
    from engine import deal_locks as dl
    if dl.human_only(session, email=target.email):
        return None                                 # human-only: the operator decides what they get
    row.status, row.reason = "queued", "they said yes"
    if reply_message_id:
        row.in_reply_to = reply_message_id
    if reply_subject:
        subj = re.sub(r"(?i)^\s*(re|fwd?):\s*", "", reply_subject).strip()
        row.subject = f"Re: {subj}"[:250]
    for older in session.scalars(select(FirmOutbox).where(FirmOutbox.target_id == target.id, FirmOutbox.kind == "sample",
                                                          FirmOutbox.status == "held", FirmOutbox.id != row.id)):
        older.status, older.reason, older.attachments_json = "skipped", "a newer sample went", []
    session.flush()
    return row


def sample_sent(session: Session, target: FirmTarget, stream: str | None = None) -> bool:
    q = select(FirmOutbox.id).where(FirmOutbox.target_id == target.id, FirmOutbox.kind == "sample",
                                    FirmOutbox.status.in_(("queued", "sent")))
    if stream:
        q = q.where(FirmOutbox.stream == stream)
    return bool(session.scalar(q.limit(1)))


def pitch_ok(target: FirmTarget, now: datetime | None = None) -> bool:
    """Streams pick their Touch-1 targets with this (the same rule `enqueue` enforces): never pitched, or a finished
    sequence that has rested `rest_days`."""
    return _sequence_block(target, now) is None


def _sequence_block(target: FirmTarget, now: datetime | None) -> str | None:
    c = cfg()
    if target.stage not in ("NEW", "CONTACTED"):
        return f"target {target.stage.lower()}: no more cold pitches"
    touches = int(target.touches or 0)
    if touches:
        rest = float(c.get("rest_days", 0) or 0)
        done = touches >= int(c.get("max_touches", 3))
        if not (done and rest and target.last_contact_at and target.last_contact_at <= _now(now) - timedelta(days=rest)):
            return "in a sequence: the in-thread nudges follow up" if not done else "sequence finished: resting"
    if target.last_contact_at and target.last_contact_at > _now(now) - timedelta(days=float(c.get("pitch_gap_days", 6))):
        return "pitched recently"
    return None


def _pitch_block(session: Session, target: FirmTarget, now: datetime | None) -> str | None:
    """A new Touch 1 only for a target that hasn't been pitched this round. The round is Touch 1 + the in-thread nudge
    (day 3-4) + close-the-loop (day 9-10) (`queue_nudges`, the B2B playbook 2026-11-10); after that the target rests
    `rest_days` (0 = never pitched again) before a new round with fresh data."""
    why = _sequence_block(target, now)
    if why:
        return why
    queued = session.scalar(select(func.count(FirmOutbox.id)).where(FirmOutbox.target_id == target.id,
                                                                   FirmOutbox.status == "queued"))
    if queued:
        return "a pitch is already queued"
    return None


# Cold kinds carry the solicitation line and List-Unsubscribe. A "buyer_note" (s1: the buy-box question to cash buyers
# while our offers are live) is its own conversation: it counts against the first-touch caps but never starts or uses
# up a target's data-product sequence (`touches`).
# A "partner_note" (engine/partner_blast.py, 2026-11-14) is the operator's own short note to a county's buyers and
# investor agents: cold like a buyer note, but it may go any day 8 AM-8 PM and 45-90 seconds apart.
FIRST_TOUCH_KINDS = ("pitch", "buyer_note", "partner_note")
COLD_KINDS = ("pitch", "followup", "buyer_note", "partner_note")


# -- the in-thread sequence ---------------------------------------------------------------------------------------
# What each stream's sample is called in a nudge ("want me to send ...?") and in the close-the-loop line ("if ... isn't
# useful"). Counts and facts stay in Touch 1; the nudges add nothing new to check.
SEQUENCE_WORDS = {
    "s2": ("this week's deal sheet for your towns", "a weekly deal sheet"),
    "s3": ("this week's county sheet", "the sheriff-sale case file"),
    "s4": ("this week's county list for your trade", "the weekly listing sheet"),
    "s5": ("the 1-page list", "the investor-company list"),
    "s6": ("the comparable-sales packet", "the Chapter 123 packet"),
    "s7": ("the net sheet", "the net sheet"),
    "s9": ("this week's county list", "the purchases list"),
    "s10": ("this week's docket sheet for your town", "the docket sheet"),
    "s11": ("this week's county bid sheet", "the weekly bid sheet"),
    "s12": ("this month's town report", "the monthly town report"),
    "s13": ("this week's teardown sheet", "the teardown sheet"),
}
PROFESSIONAL_KINDS = {"property_tax_appeal_attorney", "foreclosure_surplus_attorney", "real_estate_cpa",
                      "cost_segregation_firm", "qualified_intermediary_1031", "estate_attorney", "probate_attorney"}


def _greeting(target: FirmTarget) -> str:
    from engine.streams.s2_deal_desk_saas import first_name
    return first_name(target.name) if target.name else "there"


def nudge_body(target: FirmTarget, stream: str, step: int) -> str:
    noun, topic = SEQUENCE_WORDS.get(stream, ("the one-page sheet", "the sheet"))
    hi = f"Hi {_greeting(target)},"
    if step == 2:
        return f"{hi}\n\nQuick follow-up: want me to send {noun}? It's one page and free."
    return f"{hi}\n\nLast note from me. If {topic} isn't useful, no problem, and I won't follow up."


def queue_nudges(session: Session, now: datetime | None = None, limit: int = 40) -> int:
    """The rest of each cold sequence, in the prospect's own thread: a nudge `nudge_days` (3) days after Touch 1 and a
    close-the-loop note `close_days` (6) days after the nudge (day 9-10), each plain text with no attachment. A reply,
    an opt-out, a bounce or a stage change ends the sequence (stage is no longer CONTACTED). Weekdays only."""
    c = cfg()
    t = _now(now)
    if t.weekday() >= 5:
        return 0
    max_touches = int(c.get("max_touches", 3))
    if max_touches < 2:
        return 0
    waits = {2: float(c.get("nudge_days", 3)), 3: float(c.get("close_days", 6))}
    n = 0
    targets = session.scalars(select(FirmTarget).where(FirmTarget.stage == "CONTACTED",
                                                       FirmTarget.touches.between(1, max_touches - 1))
                              .order_by(FirmTarget.last_contact_at))
    for target in targets:
        if n >= limit:
            break
        step = int(target.touches or 0) + 1
        if not target.last_contact_at or target.last_contact_at > t - timedelta(days=waits.get(step, 6)):
            continue
        pitch = session.scalar(select(FirmOutbox).where(FirmOutbox.target_id == target.id, FirmOutbox.kind == "pitch",
                                                        FirmOutbox.status == "sent").order_by(FirmOutbox.sent_at.desc())
                               .limit(1))
        if pitch is not None and pitch.stream in frozen():
            continue                                  # a frozen stream's sequence ends at Touch 1
        if pitch is None or not pitch.message_id:
            continue
        key = f"nudge:{pitch.id}:{step}"
        if session.scalar(select(FirmOutbox.id).where(FirmOutbox.key == key)):
            continue
        subj = re.sub(r"(?i)^\s*(re|fwd?):\s*", "", pitch.subject).strip()
        ob = Outbound(stream=pitch.stream, key=key, to=pitch.to_email, subject=f"Re: {subj}",
                      body=nudge_body(target, pitch.stream, step), priority=pitch.priority, kind="followup",
                      target_id=target.id, in_reply_to=pitch.message_id)
        if enqueue(session, ob, now) is not None:
            n += 1
    return n


# -- sending ------------------------------------------------------------------------------------------------------
def sent_24h(session: Session, now: datetime | None = None, priority: int | None = None) -> int:
    since = utcnow() - timedelta(hours=24)
    q = select(func.count(FirmOutbox.id)).where(FirmOutbox.status == "sent", FirmOutbox.sent_at >= since,
                                                tp.firm_external_clause())      # a self-mail never counts
    if priority is not None:
        q = q.where(FirmOutbox.priority == priority)
    return int(session.scalar(q) or 0)


# Wording fixes applied to e-mails already waiting in the outbox (a stream's copy changed after it queued them):
# (pattern, replacement). The outbox never sends the old sentence.
COPY_FIXES: list[tuple[str, Any]] = [
    (r"and expect to have one under contract soon", "and may have one under contract soon"),
    # 2026-11-18 (Prompt 4 copy): a partner teaser queued before the change ("co-buy with me ... profit split on the
    # resale") is rewritten to the new ask before it goes (one went out to a Mercer buyer at 2:40 PM)
    (r"(?:Would|Could|Can|Do) you[^?.!\n]*?\bco-buy with me\b[^?!\n]*[?.!]", 'Would you (or a cash-buyer client you represent) want the full underwriting breakdown to take this down as-is with 100% of the renovation and resale upside?'),
    (r"[^.?!\n]*\bprofit split on the resale\b[^.?!\n]*[.?!]", 'Would you (or a cash-buyer client you represent) want the full underwriting breakdown to take this down as-is with 100% of the renovation and resale upside?'),
    # 2026-11-14: every cold first touch under 45 words (s1 buy-box note, s6 tax packet, s9 cost-seg / 1031 feed)
    (r" in the (\$\S+) range and may have one under contract soon\. (.+?) buy cash in those areas, and what's (.+?) "
     r"\(towns, price, rehab level\) so I can send you the first one once it's under contract\?",
     r", \1, and may have one under contract soon. \2 buy cash there, and what's \3 (towns, price, rehab level)?"),
    (r" paying over ([\d,]+) dollars a year in taxes,", r" taxed over \1 dollars a year,"),
    (r"similar recorded sales nearby on record, and ", "similar recorded sales nearby, and "),
    (r"Want the one-page comparable-sales packet for it", "Want the comparable-sales packet for it"),
    (r"purchases by business entities in ", "purchases by companies in "),
    (r"purchase by a business entity in ", "purchase by a company in "),
    (r" from public deed and tax records, ", " from public deeds, "),
    (r"commercial propert(?:y|ies) listed for sale in (.+?) whose last recorded sale was (\d+) or more years ago, "
     r"from public listings and tax records, ",
     lambda m: f"commercial listing{'s' if m.group(0).startswith('commercial properties') else ''} in {m.group(1)} "
               f"last sold {m.group(2)} or more years ago, "),
]


def rewrite_queued(session: Session) -> int:
    """Apply COPY_FIXES to every queued / held message body. Returns the number of rows changed."""
    n = 0
    for row in session.scalars(select(FirmOutbox).where(FirmOutbox.status.in_(("queued", "held")))):
        body = row.body or ""
        for pat, rep in COPY_FIXES:
            body = re.sub(pat, rep, body)
        if body != row.body:
            row.body = body
            n += 1
    if n:
        session.flush()
    return n


def pitches_24h(session: Session, priority: int) -> int:
    """First touches sent in the last 24 hours at that priority (nudges have their own `caps.nudges`)."""
    return int(session.scalar(select(func.count(FirmOutbox.id)).where(
        FirmOutbox.status == "sent", FirmOutbox.sent_at >= utcnow() - timedelta(hours=24), tp.firm_external_clause(),
        FirmOutbox.priority == priority, FirmOutbox.kind.in_(FIRST_TOUCH_KINDS))) or 0)


def note_share(session: Session, now: datetime | None = None) -> tuple[int, int, bool]:
    """(first touches sent today, today's first-touch ceiling, a partner / buyer note is waiting that may go now) for
    the drip's fair share of the shared cold clock (`cold_guard.yield_to_notes`)."""
    from engine import cold_guard
    t = _now(now)
    cap = caps()
    ceiling = cap[PRIORITY_PITCH] + cap[PRIORITY_SPECIALTY]
    allowed = int(cold_guard.first_touch_cap(session, ceiling, t.date()))
    midnight = cold_guard._utc(t.replace(hour=0, minute=0, second=0, microsecond=0))
    sent = int(session.scalar(select(func.count(FirmOutbox.id)).where(
        FirmOutbox.status == "sent", FirmOutbox.sent_at >= midnight, tp.firm_external_clause(),
        FirmOutbox.kind.in_(FIRST_TOUCH_KINDS))) or 0)
    kinds = ("partner_note", "buyer_note") if in_business_hours(now) else ("partner_note",)
    waiting = bool(session.scalar(select(FirmOutbox.id).where(
        FirmOutbox.status == "queued", FirmOutbox.kind.in_(kinds)).limit(1)))
    return sent, int(min(allowed, ceiling)), waiting


def pof_note_waiting(session: Session) -> bool:
    """A proof-of-funds partner note (partner_blast `pof-<lead>` blast) is queued: it takes the next cold slot."""
    return bool(session.scalar(select(FirmOutbox.id).where(
        FirmOutbox.status == "queued", FirmOutbox.key.like("partner:pof-%")).limit(1)))


def notes_report(session: Session, hours: int = 24) -> dict[str, int]:
    """Counts only (the run log is public): partner / buyer notes created in `hours` by status, and the blocked /
    skipped ones by a short reason code (letters only, no address or domain), e.g. notes_queued, notes_skip_target."""
    since = utcnow() - timedelta(hours=hours)
    out: dict[str, int] = {}
    for status, reason in session.execute(select(FirmOutbox.status, FirmOutbox.reason).where(
            FirmOutbox.kind.in_(("partner_note", "buyer_note")), FirmOutbox.created_at >= since)).all():
        out[f"notes_{status}"] = out.get(f"notes_{status}", 0) + 1
        if status in ("blocked", "skipped"):
            # the reason's first words, cut before any digit, colon or quote (no street, number or domain leaks)
            head = re.split(r"[\d:\"'(]", (reason or "none").lower())[0]
            word = "_".join(re.findall(r"[a-z]+", head)[:3])[:24] or "none"
            key = f"notes_{status[:5]}_{word}"
            out[key] = out.get(key, 0) + 1
    return out


def caps() -> dict[int, int]:
    c = dict(cfg().get("caps") or {})
    return {PRIORITY_REPLY: int(c.get("p1", 150)), PRIORITY_PITCH: int(c.get("p2", 25)),
            PRIORITY_SPECIALTY: int(c.get("p3", 10))}


def in_business_hours(now: datetime | None = None, *, any_day: bool = False) -> bool:
    t = _now(now)
    a, b = (int(x) for x in cfg().get("business_hours", [8, 20]))
    return (any_day or t.weekday() < 5) and a <= t.hour < b


def footer(op: dict[str, str], commercial: bool) -> str:
    from engine import human_copy as hc
    sig = hc.signature_lines(op)
    lines = ["", *sig, ""]
    if commercial:
        # CAN-SPAM 7704(a)(5)(A)(i): a cold commercial message identifies itself as a solicitation; the law leaves the
        # wording open, so it is one plain footer line (never "Ad:" in the subject)
        who = max((op.get("name") or "", op.get("company") or ""), key=len) or "the sender"
        lines.append(str(cfg().get("ad_line") or "A business solicitation from {who}.").format(who=who))
    if op.get("postal"):
        lines.append(f"Mail: {op['postal']}")
    lines.append(hc.OPT_OUT_LINE)
    return "\n".join(lines)


def compose(row: FirmOutbox, op: dict[str, str], message_id: str, user: str) -> EmailMessage:
    msg = EmailMessage()
    from core.mail import sender_address
    msg["From"], msg["To"], msg["Subject"], msg["Message-ID"] = sender_address(user), row.to_email, row.subject, message_id
    if row.in_reply_to:
        msg["In-Reply-To"] = row.in_reply_to
        msg["References"] = row.in_reply_to
    if getattr(row, "cc", None) and row.kind == "reply":
        msg["Cc"] = row.cc
    if row.kind in ("pitch", "followup", "sample", "buyer_note", "partner_note"):
        # one-click opt-out in the mail client (Gmail's sender rules; CAN-SPAM opt-out); an "unsubscribe" reply is
        # read as an opt-out by classify()
        msg["List-Unsubscribe"] = f"<mailto:{user}?subject=unsubscribe>"
    body = row.body.rstrip()
    first = (op.get("first") or "").strip()
    if first and body.splitlines() and body.splitlines()[-1].strip().lower() == first.lower():
        body = "\n".join(body.splitlines()[:-1]).rstrip()          # the signature carries the name
    lines = body.splitlines()
    if not (lines and re.fullmatch(r"(?i)(thanks|thank you|best|regards|best regards|sincerely|cheers)[,.!]?",
                                   lines[-1].strip())):
        body += "\n\nThanks,"                         # the house sign-off above the signature, as in agent e-mails
    from engine import human_copy as hc
    content = body + footer(op, row.kind in COLD_KINDS)
    if hc.MAILBOX_SIGNATURES and user:
        content = hc.apply_mailbox_signature(content, user, op, cold=row.kind in COLD_KINDS)
    msg.set_content(content)
    for a in row.attachments_json or []:
        try:
            msg.add_attachment(base64.b64decode(a["b64"]), maintype="application",
                               subtype="pdf" if a["name"].lower().endswith(".pdf") else "octet-stream",
                               filename=a["name"])
        except (KeyError, ValueError):
            continue
    return msg


def _ready() -> tuple[bool, str]:
    from engine import agent_outreach as ao
    from engine import human_copy as hc
    ok, why = ao.smtp_ready()
    if not ok:
        return False, why
    op = hc.operator()
    if not (op.get("name") and op.get("postal")):
        return False, "operator name / postal address missing (CAN-SPAM)"
    return True, ""


def send_due(session_factory: Any = None, *, now: datetime | None = None, smtp_factory: Any = None,
             limit: int | None = None, pace: bool = True, replies_only: bool = False,
             cold_only: bool = False) -> dict[str, Any]:
    """Send what the caps allow, best priority first. Returns counts (and the error name that stopped it, if any).
    `replies_only` (Lane 1 of every desk run, 2026-11-18): only answers in a thread (priority 1: a partner's waterfall
    memo, released samples), never a cold touch or a nudge, so live conversations go before the valuation work."""
    from core.mail import clean_app_password
    from db.database import session_scope
    from engine import agent_outreach as ao
    from engine import human_copy as hc
    from engine.gmail_autopilot import in_send_hours
    ok, why = _ready()
    out: dict[str, Any] = {"sent": 0}
    if not ok:
        out["blocked"] = why
        return out
    scope = session_factory or session_scope
    per_run = int(limit if limit is not None else cfg().get("per_run", 6))
    cap = caps()
    biz, replies_ok = in_business_hours(now), in_send_hours(now)
    biz_any = in_business_hours(now, any_day=True)
    pg = cfg().get("partner_gap_seconds", [45, 90])
    partner_gap = timedelta(seconds=random.uniform(float(pg[0]), float(pg[-1])))
    user = os.environ["SMTP_USER"].strip()
    password = clean_app_password(os.environ["SMTP_APP_PASSWORD"])
    op = hc.operator()
    gap = [float(x) for x in cfg().get("pace_seconds", [8, 20])]
    g = cfg().get("cold_gap_minutes", [8, 15])
    lo_gap, hi_gap = (float(g[0]), float(g[-1])) if isinstance(g, (list, tuple)) and g else (float(g or 12),) * 2
    cold_gap = timedelta(minutes=random.uniform(lo_gap, hi_gap))   # one draw per run: spacing varies 8-15 minutes
    nudge_cap = int(dict(cfg().get("caps") or {}).get("nudges", 20))
    t_now = _now(now)
    pro_ok = t_now.hour < int(cfg().get("professional_last_hour", 18)) and not (t_now.weekday() == 4 and t_now.hour >= 12)
    with scope() as s:
        expire_samples(s, now)
        rewrite_queued(s)                       # 1.3 (2026-11-18): old teaser copy never goes out, desk run or note
        from engine import cold_guard
        held = cold_guard.paused(s, now)
        # The weekly ramp (`ramp`): first touches a day this week, split between deal-desk and specialty pitches in
        # the same proportion as their caps.
        ceiling = cap[PRIORITY_PITCH] + cap[PRIORITY_SPECIALTY]
        allowed_total = cold_guard.first_touch_cap(s, ceiling, t_now.date())
        if allowed_total < ceiling and ceiling:
            p2 = round(cap[PRIORITY_PITCH] * allowed_total / ceiling)
            cap = {**cap, PRIORITY_PITCH: p2, PRIORITY_SPECIALTY: allowed_total - p2}
    if held:
        out["cold_paused"] = held
    threads_done: set[int] = set()                 # 4.1: one e-mail per partner thread per run
    deferred: set[int] = set()                     # rows held by quiet hours this run (they stay queued)
    max_skips = int(tp.cfg().get("max_skips_per_run", 300))
    scanned = 0
    while out["sent"] < per_run:
        scanned += 1
        if scanned > per_run + max_skips:            # skipped rows cost no slot; this only stops a runaway scan
            out["skip_scan_capped"] = 1
            break
        with scope() as s:
            used = {p: pitches_24h(s, p) for p in (PRIORITY_PITCH, PRIORITY_SPECIALTY)}
            used[PRIORITY_REPLY] = sent_24h(s, now, PRIORITY_REPLY)
            nudges_used = int(s.scalar(select(func.count(FirmOutbox.id)).where(
                FirmOutbox.status == "sent", FirmOutbox.sent_at >= utcnow() - timedelta(hours=24),
                tp.firm_external_clause(), FirmOutbox.kind.in_(("followup", "notice")))) or 0)
            total = sent_24h(s, now) + ao.sent_last_24h(s, now)
            if total >= tp.gmail_ceiling():
                out["blocked"] = "gmail ceiling"
                break
            # cold touches are spread out (one every 8-15 minutes, 2026-11-10: "spaced naturally"), so a run sends at
            # most one; replies and released samples are never held back by the gap or by a pause
            last_cold = s.scalar(select(func.max(FirmOutbox.sent_at)).where(
                FirmOutbox.status == "sent", FirmOutbox.priority > PRIORITY_REPLY, tp.firm_external_clause()))
            cold_ok = biz and not held and not (last_cold and utcnow() - last_cold < cold_gap)
            # the operator's partner notes: any day, 45-90 s apart, inside the day's first-touch ceiling
            last_partner = s.scalar(select(func.max(FirmOutbox.sent_at)).where(
                FirmOutbox.status == "sent", FirmOutbox.kind == "partner_note", tp.firm_external_clause()))
            partner_ok = (biz_any and not held and used[PRIORITY_PITCH] + used[PRIORITY_SPECIALTY]
                          < cap[PRIORITY_PITCH] + cap[PRIORITY_SPECIALTY]
                          and not (last_partner and utcnow() - last_partner < partner_gap * 0.9))
            first_ok = True
            if cold_guard.shared_clock():
                # 2026-11-14 scale-up: one clock for every cold e-mail (listing-agent openers included), 4.5-6.5
                # minutes apart, and the day's first touches spread evenly over 8 AM-8 PM (no morning burst)
                clock_ok = cold_guard.cold_gap_ok(s, now)
                midnight = cold_guard._utc(t_now.replace(hour=0, minute=0, second=0, microsecond=0))
                firsts_today = int(s.scalar(select(func.count(FirmOutbox.id)).where(
                    FirmOutbox.status == "sent", FirmOutbox.sent_at >= midnight, tp.firm_external_clause(),
                    FirmOutbox.kind.in_(FIRST_TOUCH_KINDS))) or 0)
                paced = cold_guard.on_pace(firsts_today, cap[PRIORITY_PITCH] + cap[PRIORITY_SPECIALTY], t_now)
                cold_ok = biz and not held and clock_ok
                partner_ok = (biz_any and not held and clock_ok and paced and used[PRIORITY_PITCH]
                              + used[PRIORITY_SPECIALTY] < cap[PRIORITY_PITCH] + cap[PRIORITY_SPECIALTY])
                first_ok = paced
            if replies_only or tp.cold_ceiling_reached(total):
                cold_ok = partner_ok = False          # cold mail keeps out of the reply headroom under Gmail's ceiling
            from engine import contact_guard as _cg_hours
            if _cg_hours.quiet(now) is not None:
                cold_ok = partner_ok = False          # 8:30 AM - 6:30 PM Eastern: cold notes and nudges wait (replies keep 8-8)
            conds = []
            if partner_ok:
                conds.append(FirmOutbox.kind == "partner_note")
            if replies_ok and not cold_only and used[PRIORITY_REPLY] < cap[PRIORITY_REPLY]:   # cold_only: the in-run cold drain
                conds.append(FirmOutbox.priority == PRIORITY_REPLY)
            if cold_ok:
                pitch_ps = [p for p in (PRIORITY_PITCH, PRIORITY_SPECIALTY) if used[p] < cap[p]]
                if pitch_ps and first_ok:
                    conds.append(FirmOutbox.kind.in_(FIRST_TOUCH_KINDS) & (FirmOutbox.kind != "partner_note")
                                 & FirmOutbox.priority.in_(pitch_ps))
                if nudges_used < nudge_cap:
                    conds.append(FirmOutbox.kind.in_(("followup", "notice")) & (FirmOutbox.priority > PRIORITY_REPLY))
            if not conds:
                break
            q = select(FirmOutbox).where(FirmOutbox.status == "queued", or_(*conds))
            if threads_done:
                q = q.where(or_(FirmOutbox.target_id.is_(None), FirmOutbox.target_id.not_in(threads_done),
                                FirmOutbox.priority != PRIORITY_REPLY))
            if deferred:
                q = q.where(FirmOutbox.id.not_in(deferred))
            if frozen():
                # rows queued before a stream was frozen wait too (its replies and samples still go)
                q = q.where(or_(FirmOutbox.stream.notin_(frozen()), FirmOutbox.kind.notin_(COLD_PITCH_KINDS)))
            if not pro_ok:
                # no attorney / CPA cold mail after 6 PM or on a Friday afternoon (the playbook's timing rule)
                pro_ids = select(FirmTarget.id).where(FirmTarget.kind.in_(PROFESSIONAL_KINDS))
                q = q.where(or_(FirmOutbox.priority == PRIORITY_REPLY, FirmOutbox.target_id.is_(None),
                                FirmOutbox.target_id.not_in(pro_ids)))
            # replies first, then proof-of-funds partner notes (needs_pof_priority), then nudges (they finish a
            # sequence already started), then first touches
            row = s.scalar(q.order_by(FirmOutbox.priority, case((FirmOutbox.key.like("partner:pof-%"), 0), else_=1),
                                      case((FirmOutbox.kind.in_(FIRST_TOUCH_KINDS), 1), else_=0),
                                      FirmOutbox.created_at).limit(1))
            if row is None:
                break
            target = s.get(FirmTarget, row.target_id) if row.target_id else None
            why = stop_reason(s, row.to_email, target, human=row.key.startswith("reply:"), lead_id=row.lead_id)
            if why is None and row.kind in COLD_KINDS and target is not None and \
                    target.stage not in ("NEW", "CONTACTED"):
                why = f"target {target.stage.lower()}"
            if why is None and not row.key.startswith("reply:"):
                from engine import deal_locks as dl
                if dl.human_only(s, lead_id=row.lead_id, email=row.to_email):
                    _drop(s, row, "blocked", "human-only deal")
                    continue
            if why is None and row.kind == "partner_note" and row.key.count(":") >= 2:
                # 2026-11-19 (M-P0-2): a queued partner note about a deal that is not marketed for a fee (a Pennsylvania
                # house, a blocked state, no-assignment) never goes, whoever queued it (operator-written blasts too)
                from engine import partner_blast as _pbs
                bad = _pbs.blast_refusal(s, row.key.split(":")[1])
                if bad:
                    _drop(s, row, "blocked", bad)
                    continue
            if why is None:
                blocked = address_block(s, target, row.kind, f"{row.subject}\n{row.body}")
                word = hc.personal_words(row.subject, row.body)
                if word and not blocked:
                    blocked = f'personal-schedule wording "{word}"'   # never "class" / "exam" in a business e-mail
                walk = hc.attendance_words(row.subject, row.body)
                if walk and not blocked:
                    blocked = (f'physical-attendance wording "{walk}": use the standard virtual wording (a local partner '
                               'investor or a third-party field inspector walks it, or a recorded video)')
                if blocked:
                    _drop(s, row, "blocked", blocked)
                    continue
            if why is None and row.priority > PRIORITY_REPLY:
                # 1.1 (2026-11-18: a pre-queued note drained to sales@newagainhouses.com): every row that isn't an
                # answer in someone's thread is re-checked here, whatever picked it: role inboxes, relays, retired domains
                from engine import cold_guard as _cg0
                bad = _cg0.risky_address(row.to_email)
                if bad:
                    _drop(s, row, "skipped", f"role_or_dead: {bad}")
                    continue
            if why is None and row.kind in COLD_KINDS:
                from engine import cold_guard as _cg
                why = _cg.risky_address(row.to_email) or (
                    "Gmail reported delivery delayed: no cold follow-up for 14 days"
                    if row.kind in ("followup", "notice") and _cg.delayed(s, row.to_email, now) else None)
            if why is None:
                wrong = thread_recipient_ok(s, row.in_reply_to, row.to_email)   # 4.6
                if wrong:
                    _drop(s, row, "blocked", wrong)
                    continue
            if why is None and target is not None:
                from db.models import Lead as _Lead
                from engine import contact_guard as cg
                dec = cg.can_contact(
                    s, target, s.get(_Lead, row.lead_id) if row.lead_id else None, "email", now,
                    is_reply=row.priority == PRIORITY_REPLY, human=row.key.startswith(("reply:", "jvdoc:")),
                    resolver=None if cfg().get("check_recipient_domain", True) else (lambda _e: None))
                if not dec.ok:
                    if dec.retry_at is not None:
                        deferred.add(row.id)           # quiet hours: stays queued, resumes at the window (not a skip:
                        continue                       # the same row would be counted again by every run)
                    if dec.reason and dec.reason.startswith("dead domain"):
                        ao.record_bounce(s, row.to_email, sent=False)     # kept off every list, never counted as a bounce
                    _drop(s, row, "skipped", dec.reason)
                    continue
            if why is None and cfg().get("check_recipient_domain", True):
                from engine.cold_guard import dead_domain
                dead = dead_domain(row.to_email)     # MX (or A) checked before every send: a dead domain can only bounce
                if dead:
                    ao.record_bounce(s, row.to_email, sent=False)
                    why = dead
            if why:
                _drop(s, row, "skipped", why)
                continue
            mid = ao.new_message_id()
            msg = compose(row, op, mid, user)
            from engine import sender_pool as sp      # multi-inbox pool: a no-op with one mailbox
            sp_kind = "reply" if row.priority == PRIORITY_REPLY else row.kind
            sp_thread = sp.thread_account(s, row.in_reply_to)
            acct = sp.pick_sender(s, sp_kind, thread_sender=sp_thread, now=now)
            if acct is None:                           # every mailbox paused or capped: cold mail waits, answers still go
                deferred.add(row.id)
                out["no_sender_capacity"] = int(out.get("no_sender_capacity", 0)) + 1
                continue
            sp.apply_headers(msg, acct)
            rid, sent_kind = row.id, row.kind
            if row.priority == PRIORITY_REPLY and row.target_id:
                threads_done.add(row.target_id)
        try:
            acct = sp.smtp_send(msg, acct, smtp_factory or ao.smtp_connection, scope=scope, kind=sp_kind,
                                thread_sender=sp_thread, now=now)
        except sp.NoSenderCapacity:                     # a pool mailbox's sign-in failed and no other is free: stays queued
            deferred.add(rid)
            out["no_sender_capacity"] = int(out.get("no_sender_capacity", 0)) + 1
            continue
        except Exception as exc:                        # noqa: BLE001 - recorded by name, the batch stops
            with scope() as s:
                r = s.get(FirmOutbox, rid)
                r.attempts = int(r.attempts or 0) + 1
                r.reason = type(exc).__name__
                if r.attempts >= int(cfg().get("max_attempts", 3)):
                    r.status, r.attachments_json = "failed", []
                from engine import cold_guard
                code = None if getattr(exc, "pool_handled", False) else cold_guard.note_error(s, exc, now)   # Gmail's spam / rate codes stop cold mail for 7 days (a pool mailbox's block code pauses that mailbox only)
            out["error"] = type(exc).__name__ + (f" {code}" if code else "")
            break                                       # one failure stops this run's batch; the next run retries
        with scope() as s:
            r = s.get(FirmOutbox, rid)
            r.status, r.message_id, r.sent_at, r.attachments_json = "sent", mid, utcnow(), []
            sp.record_send(s, acct.id, mid, to=r.to_email, now=now)
            if r.priority > PRIORITY_REPLY and cold_guard.shared_clock():
                # the next cold e-mail (opener or note) waits 4.5-6.5 min
                cold_guard.note_cold_send(s, now, who="note" if r.kind in FIRST_TOUCH_KINDS else "nudge")
            t = s.get(FirmTarget, r.target_id) if r.target_id else None
            if t is not None:
                t.last_contact_at = _now(now)
                if r.kind == "pitch":
                    t.touches = 1                       # Touch 1 of a (new) round
                elif r.kind == "followup":
                    t.touches = int(t.touches or 0) + 1
                if r.kind in COLD_KINDS and t.stage == "NEW":
                    t.stage = "CONTACTED"            # a buyer note (s1) leaves `touches` alone: no data sequence
        out["sent"] += 1
        if pace and out["sent"] < per_run:
            # a partner note waits its own 45-90 s inside the run, so a run can send the next one
            time.sleep(partner_gap.total_seconds() if sent_kind == "partner_note" else random.uniform(*gap))
    return out


def expire_samples(session: Session, now: datetime | None = None) -> int:
    """Held samples nobody asked for within `sample_hold_days` (30) are dropped (the data is stale by then)."""
    cutoff = utcnow() - timedelta(days=float(cfg().get("sample_hold_days", 30)))
    n = 0
    for row in session.scalars(select(FirmOutbox).where(FirmOutbox.status == "held", FirmOutbox.created_at < cutoff,
                                                        ~FirmOutbox.key.like("jvdoc:%"))):
        row.status, row.reason, row.attachments_json = "expired", "no yes within the hold", []
        n += 1
    return n


# -- replies from targets -----------------------------------------------------------------------------------------
_OPT_OUT = re.compile(r"(?:^\W*(?:stop|stopall|cancel|quit|end|revoke)\W*$)|rather you (?:not|didn'?t) (?:e-?mail|contact)|"
                      r"\b(no more|unsubscribe|remove me|take me off|stop (e-?mailing|sending|contacting)|"
                      r"do not (e-?mail|contact)|don't (e-?mail|contact) (me|us))\b", re.I)
_NOT = re.compile(r"\b(not interested|no thanks|no thank you|we'?re (all )?set|not at this time|not right now|"
                  r"pass on this|we('ll| will) pass|not for us|no need|"
                  # "I have already been in it. I am going to pass." (2026-11-18, Jon Sample)
                  r"(?:i|we)(?:'m| am|'re| are)? (?:going to|gonna) pass(?=\s*(?:[.,!;]|$|on\b|for now\b|at this time\b|right now\b|thanks?\b|thank\b))|"
                  r"i(?:'ll| will) pass(?=\s*(?:[.,!;]|$|on\b|for now\b|at this time\b|right now\b|thanks?\b|thank\b))|i'?m passing(?=\s*(?:[.,!;]|$|on\b|for now\b|at this time\b|right now\b))|"
                  r"i pass(?=\s*(?:[.,!;]|$|on\b|for now\b|at this time\b|right now\b)))", re.I)
_YES = re.compile(r"(^\s*(yes|yep|yeah|sure|absolutely|definitely|ok|okay|please)\b|"
                  r"\b(i'?m|we'?re|we are|i am) interested\b|\bplease send\b|\bsend (it |that |them |this )?over\b|"
                  r"\bgo ahead\b|\bwould (love|like) (to see|it|that|a copy)\b|\bplease do\b|\bshare it\b|"
                  r"\bi'?d (love|like) (to see|it|that|a copy)\b|\bsure thing\b|"
                  r"\binterested\b(?![^.?!]*\bnot\b)|\bsign (me|us) up\b|\bactivate\b|\bstart (the |a )?trial\b|"
                  r"\blet'?s (do it|try it|talk|set up)\b|\bsend (me |us )?(more|the next|it)\b|\btell me more\b|"
                  r"\bhow do (we|i) (start|sign up|get started)\b|\bsounds (good|great|interesting)\b)", re.I)


_START = re.compile(r"(^\s*(start|let'?s start|start it|sign (me|us) up|i'?m in|we'?re in|count (me|us) in)\b|"
                    r"\bset (it|me|us|that) up\b|"
                    r"\bstart (the |a |my |our )?(trial|subscription)\b|\bhow (do|can) (i|we) pay\b|"
                    r"\bsend (me |us )?(the |an )?(invoice|payment link|link to pay)\b|\bwe'?ll take it\b)", re.I)


# "If it's listed on the market I'm not interested" (operator 2026-11-17): a buyer who only buys off-market. Not a no:
# the target is flagged `off_market_only` and partner notes about MLS listings skip it (partner_blast.pick).
_OFF_MARKET_ONLY = re.compile(
    r"(\b(if|when|once)\s+(it'?s|it is|they'?re|they are|the (house|property|deal) is|its)\s+(already\s+)?"
    r"(listed|on the (mls|market))\b[^.?!]{0,40}\b(not interested|no interest|pass|not for (me|us))|"
    r"\b(only|strictly|just)\s+(buy|do|want|looking for|interested in|take)\s+(off[- ]market|pocket)|"
    r"\boff[- ]market (deals |properties |houses )?only\b|"
    r"\b(don'?t|do not|never|won'?t)\s+(buy|do|look at|want|touch)\s+(anything\s+)?(listed|mls|on[- ]market)\b|"
    r"\bno (mls|listed|on[- ]market) (deals|properties|houses|listings)\b)", re.I)


def off_market_only(text: str | None) -> bool:
    return bool(_OFF_MARKET_ONLY.search(text or ""))


def classify(text: str) -> str:
    from core import opt_out as _oo                                       # v6.7: "not interested in discounting" is not a no
    t = _oo.scrub(text or "").strip()
    if _OPT_OUT.search(t):
        return "opt_out"
    if off_market_only(t):
        return "off_market_only"
    if _NOT.search(t):
        return "not_interested"
    if _START.search(t):
        return "start"                            # they want to subscribe: payment step (warm action)
    if _YES.search(t):
        return "interested"
    return "question"


def payment_link(stream: str | None) -> str:
    """The operator's payment link for a stream's product (research_firm.payment_links.<stream>, else
    research_firm.payment_link); empty until the operator creates one (Stripe Payment Link / PayPal / Square)."""
    c = cfg()
    links = dict(c.get("payment_links") or {})
    return str(links.get(stream or "") or c.get("payment_link") or "").strip()


def price_line(stream: str | None) -> str:
    from engine.swarm_firm import stream_cfg
    sc = stream_cfg(stream or "") if stream else {}
    trial, monthly = sc.get("price_trial"), sc.get("price_monthly")
    tax = " plus NJ sales tax" if cfg().get("sales_tax_line", True) else ""
    if sc.get("price_text"):
        return f"{sc['price_text']}{tax}"           # a tiered product (s2: one county / all eleven / the full desk)
    if trial and monthly:
        return f"${float(trial):,.0f} for the first 30 days, then ${float(monthly):,.0f} a month{tax}"
    if monthly:
        return f"${float(monthly):,.0f} a month{tax}"
    return f"the flat monthly fee{tax}"


def start_reply_text(stream: str | None, link: str) -> str:
    return (f"Great, glad it's useful. Here's the link to start ({price_line(stream)}, flat, cancel any time by "
            f"replying \"stop\"): {link}\n\nThe first full report goes out as soon as it's through, then every week. "
            "It's research data only, with no commission or anything tied to a deal.")


def known(session: Session) -> tuple[dict[str, int], dict[str, int]]:
    """(our sent Message-ID -> target, target e-mail -> target) for matching replies."""
    thread = {mid: tid for mid, tid in session.execute(
        select(FirmOutbox.message_id, FirmOutbox.target_id).where(FirmOutbox.message_id.is_not(None),
                                                                  FirmOutbox.target_id.is_not(None)))}
    emails = {e: tid for e, tid in session.execute(
        select(FirmTarget.email, FirmTarget.id).where(FirmTarget.email.is_not(None),
                                                      or_(FirmTarget.touches > 0, FirmTarget.stage != "NEW")))}
    return thread, emails


def match(thread: dict[str, int], emails: dict[str, int], mail: Any) -> int | None:
    for mid in [getattr(mail, "in_reply_to", None), *reversed(getattr(mail, "references", []) or [])]:
        if mid and mid in thread:
            return thread[mid]
    return emails.get((getattr(mail, "from_email", "") or "").lower())


def handle_reply(session: Session, mail: Any, target_id: int, now: datetime | None = None) -> FirmReply | None:
    """Store a target's reply, set its stage, and stop cold touches. An opt-out closes the target at once."""
    if session.scalar(select(FirmReply.id).where(FirmReply.message_id == mail.message_id)):
        return None
    t = session.get(FirmTarget, target_id)
    text = (getattr(mail, "text", "") or "")[:4000]
    intent = "auto" if getattr(mail, "auto_reply", False) else classify(text)
    # The stream of the message they answered (an s1 buy-box note to an s2 target counts under s1), else the target's
    ids = [x for x in [getattr(mail, "in_reply_to", None), *(getattr(mail, "references", []) or [])] if x]
    thread_stream = session.scalar(select(FirmOutbox.stream).where(FirmOutbox.message_id.in_(ids),
                                                                   FirmOutbox.target_id == target_id)
                                   .order_by(FirmOutbox.id.desc()).limit(1)) if ids else None
    stream = thread_stream or (t.stream if t else None)
    row = FirmReply(message_id=mail.message_id, target_id=target_id, stream=stream,
                    from_email=getattr(mail, "from_email", None), subject=(getattr(mail, "subject", "") or "")[:250],
                    received_at=getattr(mail, "received", None), body_text=text, intent=intent,
                    references_json=[*(getattr(mail, "references", []) or []), mail.message_id],
                    status="closed" if intent in ("opt_out", "not_interested", "auto", "off_market_only") else "new")
    session.add(row)
    if t is not None and intent != "auto":
        first_yes = intent == "interested" and not sample_sent(session, t, stream)
        t.stage = {"opt_out": "OPTED_OUT", "not_interested": "LOST", "interested": "INTERESTED"}.get(intent, "REPLIED")
        if intent == "not_interested":
            # a partner's pass answers the houses we pitched, not every house we will ever send (2026-11-18): those
            # deals are recorded as passed, the contact stays open for the next one
            pitched = pitched_lead_ids(session, t)
            if pitched:
                today = _now(now).date().isoformat()
                t.data_json = {**(t.data_json or {}), "passed_leads": {
                    **((t.data_json or {}).get("passed_leads") or {}), **{str(i): today for i in pitched}}}
                t.stage = "REPLIED"
        t.next_touch_at = None
        if intent == "off_market_only":
            # not a no: an off-market-only buyer (partner notes about MLS listings skip it from now on)
            t.data_json = {**(t.data_json or {}), "off_market_only": 1}
        for q in session.scalars(select(FirmOutbox).where(FirmOutbox.target_id == t.id, FirmOutbox.status == "queued",
                                                          FirmOutbox.kind.in_(COLD_KINDS))):
            q.status, q.reason, q.attachments_json = "skipped", f"target replied ({intent})", []
        if intent in ("opt_out", "not_interested"):
            for q in session.scalars(select(FirmOutbox).where(FirmOutbox.target_id == t.id,
                                                              FirmOutbox.status == "held")):
                q.status, q.reason, q.attachments_json = "skipped", f"target replied ({intent})", []
        elif (t.data_json or {}).get("human_thread"):
            pass                                  # the operator answers this one by hand (manual_sent): nothing automatic
        elif nda_signed(t) and _DEAL_MATCH.search(text) and deal_match(session, t, row, mail, now):
            pass                                  # 4.5: a JV agreement waits for the operator's one-click release
        elif partner_thread(session, t) and _AGREE.search(text) and not nda_signed(t):
            # "I agree not to contact the listing agent or seller directly without Maharsh": the one-sentence
            # non-circumvention; the exact addresses may now go (the warm action stays for Claude / the operator)
            t.stage = "INTERESTED"
            t.data_json = {**(t.data_json or {}), "nda_signed": 1, "nda_at": _now(now).isoformat(timespec="minutes"),
                           "nda_via": "email"}
            if cfg().get("waterfall_memo") and getattr(mail, "from_email", None):
                # operator 2026-11-17 (a human had answered an agreement with "I don't have one under contract
                # today"): the agreement gets the Investor Profit Waterfall Memo on our warm deals in their county at
                # once, in their thread; no warm deal = nothing automatic, the reply waits for a person
                if queue_memo(session, t, mail.message_id, mail.from_email, getattr(mail, "subject", "") or "", now):
                    row.status = "memo_sent"
        elif intent in ("interested", "question") and not nda_signed(t) and \
                not (t.data_json or {}).get("nc_ask_sent") and getattr(mail, "from_email", None) and \
                session.scalar(select(FirmOutbox.id).where(FirmOutbox.target_id == t.id,
                                                           FirmOutbox.kind == "partner_note").limit(1)):
            # a partner note's yes (or question; not a buy-box answer to a buyer note, which stays a warm reply) is
            # answered at once, without any address: town, types, band, rent /
            # resale summary and the one-sentence agreement or a call (operator 2026-11-14)
            pkey = session.scalar(select(FirmOutbox.key).where(FirmOutbox.target_id == t.id,
                                                               FirmOutbox.kind == "partner_note")
                                  .order_by(FirmOutbox.id.desc()).limit(1))
            blast_key = pkey.split(":")[1] if pkey and pkey.count(":") >= 2 else None
            from engine import partner_blast as _pb2
            subj = re.sub(r"(?i)^\s*(re|fwd?):\s*", "", getattr(mail, "subject", "") or "").strip()
            sent = None if _pb2.blast_refusal(session, blast_key) else enqueue(session, Outbound(stream=t.stream or "s1", key=f"ncask:{mail.message_id}"[:200],
                                             to=mail.from_email, subject=f"Re: {subj}"[:250],
                                             body=nc_ask_text(session, t, blast_key), priority=PRIORITY_REPLY,
                                             kind="reply", target_id=t.id, in_reply_to=mail.message_id,
                                             commercial=False), now)
            if sent is not None and sent.status == "queued":
                t.data_json = {**(t.data_json or {}), "nc_ask_sent": _now(now).isoformat(timespec="minutes")}
                row.status = "nc_asked"
        elif first_yes and release_sample(session, t, mail.message_id, getattr(mail, "subject", None),
                                          stream=stream) is not None:
            # Touch 2: "yes, send it" gets the sample in their thread by itself; the next yes (to the price) is the
            # warm action for the operator
            row.status = "sample_sent"
        elif intent == "start":
            t.stage = "INTERESTED"
            t.data_json = {**(t.data_json or {}), "start_requested": _now(now).isoformat(timespec="minutes")}
            link = payment_link(t.stream)
            if link and getattr(mail, "from_email", None):
                # the payment step goes out by itself in their thread; the reply stays a warm action until the
                # operator confirms the payment (a sealed note sets the target TRIAL / PAYING, which starts delivery)
                subj = re.sub(r"(?i)^\s*(re|fwd?):\s*", "", getattr(mail, "subject", "") or "").strip()
                enqueue(session, Outbound(stream=t.stream or "s0", key=f"start:{mail.message_id}"[:200],
                                          to=mail.from_email, subject=f"Re: {subj}"[:250],
                                          body=start_reply_text(t.stream, link), priority=PRIORITY_REPLY,
                                          kind="reply", target_id=t.id, in_reply_to=mail.message_id,
                                          commercial=False), now)
                t.data_json = {**(t.data_json or {}), "payment_link_sent": True}
    session.flush()
    return row


# 4.5 (2026-11-18): a partner who signed the non-circumvention wants to walk / fund a pitched house, or sends a proof
# of funds: the Stage-6 bridge (the 1-page co-principal JV buyout agreement, held for the operator's release)
_DEAL_MATCH = re.compile(r"(?i)\b(?:walk(?:\s?through)?|see\s+(?:it|the\s+(?:house|property))|tour|view(?:ing)?|"
                         r"fund(?:ing)?|proof\s+of\s+funds|\bpof\b|attached|lock\s+(?:it|this)\s+(?:up|in)|"
                         r"send\s+(?:me\s+)?the\s+(?:contract|agreement)|i'?m\s+in\b|interested\s+in\s+\d)")


def _pitched_leads(session: Session, t: FirmTarget) -> list[Any]:
    """Houses this partner was told about: the memo rows' lead ids, data_json pitched_leads, else today's warm deals."""
    from db.models import Lead
    ids = {int(x) for x in (t.data_json or {}).get("pitched_leads") or [] if str(x).isdigit()}
    for key in session.scalars(select(FirmOutbox.key).where(FirmOutbox.target_id == t.id, FirmOutbox.status == "sent",
                                                            FirmOutbox.key.like("memo:%"))):
        tail = key.rsplit(":", 1)[-1]
        ids |= {int(x) for x in tail.split("-") if x.isdigit()}
    leads = [x for x in (session.get(Lead, i) for i in ids) if x is not None]
    return leads or warm_deals(session, t, 10)


def deal_match(session: Session, t: FirmTarget, row: FirmReply, mail: Any, now: datetime | None = None) -> bool:
    """Classify the reply `partner_deal_match`, write the JV buyout agreement for the house they named (NJ / NY only)
    and hold it in their thread (key jvdoc:<message>) for the operator's release; the [njw-hold] alert carries the PDF
    (`send_match_alerts`). False (nothing done) when no single pitched house fits."""
    from core.states import property_state
    from engine import contracts
    from engine import partner_blast as pb
    from engine import listing_agents                  # v6.2 step 3e: an active deal's listing agent never gets a JV agreement
    if listing_agents.is_listing_agent(getattr(mail, "from_email", "") or t.email):
        return False
    text = (row.body_text or "").lower()
    leads = _pitched_leads(session, t)
    named = [ld for ld in leads if ld.property is not None and " ".join(
        (ld.property.street_address or "").lower().split()[:2]) in text]
    pick = named[0] if len(named) == 1 else (leads[0] if len(leads) == 1 else None)
    if pick is None:
        return False
    p = pick.property
    state = property_state(p)
    # the fee THIS partner was quoted (its locked fee, else the deal's default for new buyers), so the
    # agreement prints the price they were told (2026-11-18: a locked partner's PDF showed the default price)
    e = pb.deal_economics(pick, norm_email(getattr(mail, "from_email", None)) or norm_email(t.email))
    if state not in ("NJ", "NY") or not e:
        return False
    from engine.human_copy import street as _st
    address = ", ".join(x for x in (_st(p.street_address), (p.city or "").title()) if x)
    try:
        pdf = contracts.generate_partner_buyout_agreement_pdf(address, pb._county(p.county), state,
                                                              t.name or t.org or t.email, t.org or None, e["offer"],
                                                              e["fee"], e["basis"])
    except Exception as exc:                          # noqa: BLE001 - a failed PDF leaves the reply for a person
        log.warning("JV agreement failed: %s", type(exc).__name__)
        return False
    row.intent, row.status = "partner_deal_match", "jv_held"
    subj = re.sub(r"(?i)^\s*(re|fwd?):\s*", "", getattr(mail, "subject", "") or "").strip()
    body = (f"Great. Attached is the 1-page co-principal JV agreement for {address}: the Target All-In Acquisition "
            f"Price of {_money(e['basis'])} and my release at the closing table, so nobody is exposed before attorney "
            "review ends. Once it's signed I'll confirm our walkthrough window with the listing agent. Let me know if you or "
            "your contractor can walk it on-site during that slot.")
    session.add(FirmOutbox(key=f"jvdoc:{mail.message_id}"[:200], stream=t.stream or "s1", priority=PRIORITY_REPLY,
                           kind="reply", to_email=mail.from_email, subject=f"Re: {subj}"[:250], body=body,
                           target_id=t.id, lead_id=pick.id, in_reply_to=mail.message_id, attachments_json=_attachments([pdf]),
                           status="held", reason="partner_deal_match: waits for the operator's release"))
    return True


def send_match_alerts(session: Session, now: datetime | None = None, smtp_factory: Any = None) -> int:
    """One "[njw-hold] JV agreement ready" e-mail per partner and house with held partner_deal_match rows, the (latest)
    agreement PDF attached, with the one sealed-note item per held row that sends it ({"release_held": <id>}). A burst of
    "I'll walk it" texts that held several rows for the same partner and house is one e-mail listing every held id, and
    a second e-mail for the same pair waits for the coalescing window (operator 2026-11-19)."""
    import os
    from engine import deal_locks as dl
    from engine.cloud_desk import _send_self_files
    user, pw = os.environ.get("SMTP_USER", "").strip(), os.environ.get("SMTP_APP_PASSWORD", "")
    n = 0
    groups: dict[tuple[Any, Any], list[FirmOutbox]] = {}
    for row in session.scalars(select(FirmOutbox).where(FirmOutbox.status == "held", FirmOutbox.key.like("jvdoc:%"),
                                                        FirmOutbox.reason.not_like("%alerted%")).order_by(FirmOutbox.id)):
        groups.setdefault((row.target_id, row.lead_id), []).append(row)
    for (tid, lid), rows in groups.items():
        gkey = f"jv:{tid}:{lid}"
        if dl.window_open(session, gkey, now):
            continue                                  # a card for this partner and house just went out: they leave together later
        import tempfile
        row = rows[-1]
        tmp = Path(tempfile.mkdtemp(prefix="njw-jv-"))
        files = []
        for att in row.attachments_json or []:
            try:
                f = tmp / att["name"]
                f.write_bytes(base64.b64decode(att["b64"]))
                files.append(f)
            except (KeyError, ValueError, OSError):
                continue
        ids = ", ".join(f"#{r.id}" for r in rows)
        releases = " / ".join(f"{{\"release_held\": {r.id}}}" for r in rows)
        text = (f"Partner {row.to_email} wants to walk / fund a house. The co-principal JV agreement is attached and "
                f"waits in their thread (held row{'s' if len(rows) > 1 else ''} {ids}).\n\nDraft reply:\n{row.body}\n\nTo send it: "
                f"sealed note {releases}" + (" (send only one: they are the same agreement)" if len(rows) > 1 else "") +
                ". Book the walkthrough / forward the proof of funds after it is signed.")
        if user and pw:
            try:
                _send_self_files(user, pw, f"[njw-hold] JV agreement ready: {row.subject[:80]}", text, files,
                                 smtp_factory)
            except Exception as exc:                  # noqa: BLE001 - retried next run
                log.warning("JV alert failed: %s", type(exc).__name__)
                continue
        for r in rows:
            r.reason = f"{r.reason}; alerted"
        dl.mark_alerted(session, gkey, now)
        n += 1
    return n


def release_held(session: Session, row_id: int) -> FirmOutbox:
    """The operator's one-click release of a held JV agreement (sealed note {"release_held": id})."""
    row = session.get(FirmOutbox, int(row_id))
    if row is None or row.status != "held":
        raise ValueError("no held row with that id")
    row.status, row.reason = "queued", "released by the operator"
    return row


def dispatch_corridor_memos(session: Session, now: datetime | None = None, limit: int = 5) -> int:
    """4.4b (2026-11-18): a partner who signed the non-circumvention hears about each NEW qualifying deal ($45K+, 15%+)
    in their sub-market corridor once it is priced (our offer on record after `research_firm.dispatch_since`), as a
    one-house memo in their thread; never a house already pitched to them; off-market-only partners only on a house
    under contract. At most one per partner per run, `limit` a run."""
    from db.models import Lead
    since_raw = str(cfg().get("dispatch_since") or "")
    if not since_raw:
        return 0
    since = datetime.fromisoformat(since_raw)
    queued = 0
    for t in session.scalars(select(FirmTarget).where(FirmTarget.stage.notin_(("OPTED_OUT", "LOST")))):
        if queued >= limit or not nda_signed(t):
            continue
        if passed(session, t) or (t.data_json or {}).get("human_thread"):
            continue                        # passed, or the operator handles this thread by hand
        lanes = {corridor(c) for c in _target_counties(session, t)} - {None}
        pitched = {ld.id for ld in _pitched_leads(session, t)} if (t.data_json or {}).get("pitched_leads") or \
            session.scalar(select(FirmOutbox.id).where(FirmOutbox.target_id == t.id, FirmOutbox.key.like("memo:%"))
                           .limit(1)) else set()
        last = session.scalar(select(FirmReply).where(FirmReply.target_id == t.id).order_by(FirmReply.id.desc()).limit(1))
        if last is None or not lanes:
            continue
        for lead in warm_deals(session, t, 10, now):
            from engine import partner_blast as pb
            if lead.id in pitched or corridor(pb._county(lead.property.county)) not in lanes:
                continue
            if (t.data_json or {}).get("off_market_only") and lead.status_stage != "UNDER_CONTRACT":
                continue
            if lead.last_contact_at is None or lead.last_contact_at < since:
                continue
            if queue_memo(session, t, last.message_id, last.from_email or t.email, last.subject or "", now,
                          lead_ids={lead.id}, force=True):
                t.data_json = {**(t.data_json or {}),
                               "pitched_leads": sorted({*((t.data_json or {}).get("pitched_leads") or []), lead.id})}
                queued += 1
                break
    session.flush()
    return queued


def thread_recipient_ok(session: Session, in_reply_to: str | None, to_email: str) -> str | None:
    """4.6 (2026-11-18): an e-mail in a thread goes only to someone in that thread. Returns why not, or None. A partner
    memo never lands in a listing agent's thread (an agent reply's Message-ID), and a thread answer goes to the person
    who wrote that message or one we wrote to in it."""
    if not in_reply_to:
        return None
    from db.models import InboundReply
    to = norm_email(to_email)
    agent = session.scalar(select(InboundReply).where(InboundReply.message_id == in_reply_to).limit(1))
    if agent is not None:
        return None if norm_email(agent.from_email) == to else "thread belongs to a listing agent's e-mail"
    rep = session.scalar(select(FirmReply).where(FirmReply.message_id == in_reply_to).limit(1))
    if rep is not None and norm_email(rep.from_email) == to:
        return None
    ours = session.scalar(select(FirmOutbox.to_email).where(FirmOutbox.message_id == in_reply_to).limit(1))
    if ours is not None and norm_email(ours) == to:
        return None
    if rep is None and ours is None:
        return None                                    # a thread we don't hold (Gmail's own): nothing to compare
    return "recipient is not in that thread"


def answer_reply(session: Session, reply_id: int, text: str, *, stage: str | None = None,
                 now: datetime | None = None, attachments: list[Path] | None = None, subject: str | None = None,
                 new_thread: bool = False, cc: list[str] | None = None) -> FirmOutbox | None:
    """A sealed note's {"firm_reply": id, "reply": "..."}: the answer goes in the target's own thread (priority 1)."""
    r = session.get(FirmReply, reply_id)
    if r is None:
        raise ValueError("no such firm reply")
    t = session.get(FirmTarget, r.target_id) if r.target_id else None
    if t is None or not r.from_email:
        raise ValueError("reply has no target")
    if t.stage == "OPTED_OUT":
        raise ValueError("target opted out")
    from engine import human_copy as hc
    word = hc.personal_words(text)
    if word:
        raise AddressBlocked(f'personal-schedule wording "{word}": say "tied up in meetings and property reviews"')
    walk = hc.attendance_words(text, subject)
    if walk:
        raise AddressBlocked(f'physical-attendance wording "{walk}": use the standard virtual wording (a local partner '
                             'investor or a third-party field inspector walks it, or a recorded video)')
    subj = r.subject or "Re:"
    if subject and subject.strip():
        # a sealed note's own subject (2026-11-16: "a brand-new e-mail, not buried in the 7-message thread")
        subj = subject.strip()
    elif not subj.lower().startswith("re:"):
        subj = f"Re: {subj}"
    if not new_thread and not attachments and not cc:
        # 4.1 (2026-11-18): never a second e-mail in a partner thread in one go; a memo still waiting for this reply
        # carries the answer too (one merged e-mail)
        memo = session.scalar(select(FirmOutbox).where(FirmOutbox.target_id == t.id, FirmOutbox.status == "queued",
                                                       FirmOutbox.in_reply_to == r.message_id,
                                                       FirmOutbox.key.like("memo:%")).limit(1))
        if memo is not None:
            memo.body = f"{text.strip()}\n\n{memo.body}"
            r.status = "answered"
            if stage:
                set_stage(session, t, stage)
            session.flush()
            return memo
    ob = Outbound(stream=t.stream, key=f"reply:{r.id}:{len(text)}:{len(subj)}", to=r.from_email,
                  priority=PRIORITY_REPLY, kind="reply", subject=subj, body=text.strip(),
                  target_id=t.id, in_reply_to=None if new_thread else r.message_id, commercial=False, human=True,
                  attachments=list(attachments or []), cc=[c for c in (cc or []) if c and "@" in c])
    row = enqueue(session, ob, now)
    if row is not None and row.status == "blocked":
        raise AddressBlocked(row.reason)
    r.status = "answered"
    if stage:
        set_stage(session, t, stage)
    return row


def set_stage(session: Session, target: FirmTarget, stage: str) -> None:
    st = stage.strip().upper()
    if st not in STAGES:
        raise ValueError("unknown stage")
    target.stage = st
    session.flush()


def warm(session: Session, limit: int = 5) -> list[FirmReply]:
    """Replies where someone said yes to a trial / the price ("start"), not yet settled by the operator."""
    return list(session.scalars(select(FirmReply).where(FirmReply.intent.in_(("interested", "start")),
                                                        FirmReply.status == "new")
                                .order_by(FirmReply.created_at).limit(limit)))


# -- delivery to subscribers ----------------------------------------------------------------------------------------
SUBSCRIBED = ("TRIAL", "PAYING")


def subscribers(session: Session, stream: str) -> list[FirmTarget]:
    """Targets in TRIAL / PAYING for this stream's product (their own stream, or listed in data_json["products"])."""
    out = []
    for t in session.scalars(select(FirmTarget).where(FirmTarget.stage.in_(SUBSCRIBED), FirmTarget.email.is_not(None))):
        products = (t.data_json or {}).get("products") if isinstance(t.data_json, dict) else None
        if t.stream == stream or (isinstance(products, list) and stream in products):
            out.append(t)
    return out


def delivery_files(out_dir: Path, county: str | None, limit: int = 3) -> list[Path]:
    """This run's full reports for a subscriber: the ones naming their county first, else the newest few (a statewide
    feed). Samples are never delivered to a paying client."""
    files = [p for p in sorted(Path(out_dir).glob("*.pdf"), key=lambda p: p.stat().st_mtime, reverse=True)
             if ".sample." not in p.name]
    if county:
        key = re.sub(r"[^a-z]+", "_", county.lower()).strip("_")
        mine = [p for p in files if key and key in p.name.lower()]
        if mine:
            return mine[:limit]
    return files[:limit]


def deliver(session: Session, stream: str, label: str, out_dir: Path, now: datetime | None = None) -> int:
    """Once a week per subscriber: this run's full report(s) in a plain note (priority 1: they asked for it)."""
    from engine.streams.base import week_of
    y, w, _ = _now(now).isocalendar()
    n = 0
    for t in subscribers(session, stream):
        files = delivery_files(out_dir, t.county)
        if not files:
            continue
        first = (t.name or "").split(" ")[0] if t.name and " " in (t.name or "") else ""
        body = (f"Hi {first or 'there'},\n\nHere's this week's {label} (week of {week_of(_now(now))}), attached. "
                "Reply with any questions or a county you'd like added.")
        row = enqueue(session, Outbound(stream=stream, key=f"deliver:{stream}:{t.id}:{y}-W{w:02d}", to=t.email,
                                        subject=f"{label}: week of {week_of(_now(now))}", body=body,
                                        priority=PRIORITY_REPLY, kind="delivery", attachments=files, target_id=t.id,
                                        commercial=False), now)
        n += int(row is not None)
    return n
