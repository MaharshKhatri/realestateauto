"""Automatic inbound buyer intake on khatrimaharsh@gmail.com (Facebook & InvestorLift)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import random
import re
from typing import Any

from engine import contract_blast, deal_ledger, desk_alerts, desk_state, human_copy, outreach_policy, sms_negotiator, walkthroughs

PRIMARY_EMAIL = "khatrimaharsh@gmail.com"
LIVE_MIN_SECONDS = 60
LIVE_MAX_SECONDS = 120
OWN_PHONE_DIGITS = "7326309417"

_FB_RE = re.compile(r"(?i)\b(?:facebook(?:mail)?|fb\.com|marketplace)\b")
_IL_RE = re.compile(r"(?i)\b(?:investorlift(?:\.com)?)\b")
_NOISE_RE = re.compile(
    r"(?i)\b(?:confirmation code|login code|two[- ]?factor|2fa|password reset|verify your (?:email|account)|"
    r"security alert|sign[- ]?in attempt|new login|new device|unusual login|account shared|shared .* account|"
    r"receipt for|billing statement|invoice|terms of service|privacy policy|recovery email)\b"
)
_INQUIRY_RE = re.compile(
    r"(?i)\b(?:interested|available|walk[- ]?through|showing|tour|see (?:it|the property)|price|arv|repairs|"
    r"lockbox|contract|offer|cash buyer|investor|inquired|inquiry|message(?:d)? (?:you|about)|listing|details|"
    r"packet|send info|more about)\b"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_PLATFORM_HOSTS = ("facebookmail.com", "facebook.com", "fb.com", "investorlift.com")
_BAD_NAMES = re.compile(r"(?i)\b(?:facebook|marketplace|investorlift|notification|noreply|no-reply|support|team|alert|system)\b")


def _na():
    from scripts import national_autopilot as na
    return na


def _registry_path() -> Path:
    base = os.environ.get("CEO_STATE_DIR")
    return (Path(base) if base else desk_state.directory()) / "verified_buyers.json"


def is_primary_account(acct: Any) -> bool:
    """Only process Facebook / InvestorLift buyer intake on khatrimaharsh@gmail.com."""
    if acct is None:
        return False
    email = str(getattr(acct, "email", "") or "").strip().lower()
    if email:
        return email == PRIMARY_EMAIL
    return str(getattr(acct, "id", "") or "").strip().lower() in {"primary", "gmail"}


def is_candidate_header(info: dict[str, Any]) -> bool:
    """Allow Facebook / InvestorLift inquiry notifications past IMAP `bulk` pre-filtering."""
    sender = str(info.get("sender") or "").lower()
    subj = str(info.get("subject") or "")
    if _NOISE_RE.search(subj):
        return False
    return bool(_FB_RE.search(sender) or _IL_RE.search(sender) or _FB_RE.search(subj) or _IL_RE.search(subj))


def detect_source(inb: Any) -> str | None:
    """Return 'facebook' or 'investorlift' when inbound is a genuine buyer inquiry (never auth/security noise)."""
    subj = str(getattr(inb, "subject", "") or "")
    text = str(getattr(inb, "text", "") or "")
    sender = str(getattr(inb, "sender", "") or "")
    reply_to = str(getattr(inb, "reply_to", "") or "")
    if _NOISE_RE.search(subj) or _NOISE_RE.search(text[:350]):
        return None
    meta = f"{sender}\n{reply_to}\n{subj}\n{text[:800]}"
    if _IL_RE.search(meta):
        return "investorlift"
    if _FB_RE.search(meta) and _INQUIRY_RE.search(f"{subj}\n{text}"):
        return "facebook"
    return None


def _is_platform_or_noreply(addr: str) -> bool:
    low = addr.strip().lower()
    local, _, host = low.partition("@")
    if not host:
        return True
    if low == PRIMARY_EMAIL or any(host == h or host.endswith("." + h) for h in _PLATFORM_HOSTS):
        return True
    return bool(re.match(r"^(?:no[-_.]?reply|notifications?|mailer|bounce|support|updates?)\b", local))


def extract_buyer_contact(inb: Any, own_addresses: set[str] | None = None, *, deal: dict[str, Any] | None = None) -> dict[str, str]:
    """Extract buyer's direct email, mobile phone, and clean name (excluding Maharsh, platforms, and listing agent)."""
    own = {a.lower() for a in (own_addresses or set())} | {PRIMARY_EMAIL}
    agent_email = str((deal or {}).get("agent_email") or "").strip().lower()
    agent_phone = deal_ledger.digits((deal or {}).get("agent_phone"))
    sender = str(getattr(inb, "sender", "") or "").strip().lower()
    reply_to = str(getattr(inb, "reply_to", "") or "").strip().lower()
    text = str(getattr(inb, "text", "") or "")
    subj = str(getattr(inb, "subject", "") or "")

    email = ""
    candidates: list[str] = []
    for addr in (reply_to, sender):
        if addr:
            candidates.append(addr)
    for m in _EMAIL_RE.finditer(text):
        candidates.append(m.group(0).lower())
    for addr in candidates:
        if addr in own or addr == agent_email or _is_platform_or_noreply(addr):
            continue
        email = addr
        break

    phone = ""
    for m in _PHONE_RE.finditer(text):
        d = deal_ledger.digits(m.group(0))
        if d and len(d) == 10 and d != OWN_PHONE_DIGITS and d != agent_phone:
            phone = d
            break

    name = ""
    if m := re.search(r"(?im)^(?:buyer|name|from|lead)\s*:\s*([A-Za-z][A-Za-z .'-]{1,40})$", text):
        cand = " ".join(m.group(1).split())
        if not _BAD_NAMES.search(cand):
            name = cand
    if not name and sender == email:
        sn = " ".join(str(getattr(inb, "sender_name", "") or "").split())
        if sn and not _BAD_NAMES.search(sn):
            name = sn
    if not name:
        if m := re.search(r"(?i)^(?:new message from|message from|inquiry from|lead from)\s+([A-Za-z][A-Za-z .'-]{1,40})", subj):
            cand = " ".join(m.group(1).split())
            if not _BAD_NAMES.search(cand):
                name = cand

    return {"email": email, "phone": phone, "name": name}


def match_contract_deal(inb: Any, source: str) -> tuple[str, dict[str, Any]] | None:
    """Match inquiry against active UNDER_CONTRACT deals by street, city, or unambiguous contract deal."""
    na = _na()
    deals = deal_ledger.doc().get("deals") or {}
    active = [
        (k, d) for k, d in deals.items()
        if isinstance(d, dict) and d.get("stage") not in contract_blast.CLOSED
        and not d.get("no_wholesalers") and not d.get("no_assignment")
        and (d.get("stage") == "UNDER_CONTRACT" or contract_blast.contract_deal(d))
    ]
    if not active:
        return None
    haystack = f"{getattr(inb, 'subject', '')}\n{getattr(inb, 'text', '')}"
    for k, d in active:
        street = str(d.get("street") or "")
        if street and na.street_in(haystack, na.normalize_street(street)):
            return k, d
    low = haystack.lower()
    city_hits = []
    for k, d in active:
        city = str(d.get("city") or d.get("market") or "").split(",")[0].strip().lower()
        if city and re.search(rf"\b{re.escape(city)}\b", low):
            city_hits.append((k, d))
    if len(city_hits) == 1:
        return city_hits[0]
    if len(active) == 1 and _INQUIRY_RE.search(haystack):
        if source == "investorlift":
            return active[0]
    return None


def _upsert_verified_buyer(contact: dict[str, str], deal: dict[str, Any], source: str, now: datetime) -> None:
    """Record inbound buyer in state/verified_buyers.json with source tag under registry lock."""
    email = contact.get("email") or ""
    phone = contact.get("phone") or ""
    if not email and not phone:
        return
    vb_path = _registry_path()
    market = f"{deal.get('city') or ''}, {deal.get('state') or ''}".strip(", ")
    with desk_state.edit(vb_path, {"buyers": []}, lock_path=vb_path.with_name("verified_buyers.json.lock")) as doc:
        rows = doc.setdefault("buyers", [])
        match = None
        for r in rows:
            if not isinstance(r, dict):
                continue
            r_email = str(r.get("email") or "").strip().lower()
            r_phone = deal_ledger.digits(r.get("phone"))
            if (email and r_email == email) or (phone and r_phone == phone):
                match = r
                break
        if match is None:
            row: dict[str, Any] = {
                "name": contact.get("name") or email or phone,
                "email": email,
                "phone": phone,
                "market": market,
                "state": str(deal.get("state") or "").upper(),
                "source": source,
                "tags": ["inbound", source],
                "email_verdict": "SAFE_TO_EMAIL" if email else "",
                "created_at": now.isoformat(),
            }
            rows.append(row)
        else:
            tags = list(match.get("tags") or [])
            for tag in ("inbound", source):
                if tag not in tags:
                    tags.append(tag)
            match["tags"] = tags
            if not match.get("source"):
                match["source"] = source
            if not match.get("phone") and phone:
                match["phone"] = phone
            if not match.get("email") and email:
                match["email"] = email


def _walkthrough_window(deal_key: str, deal: dict[str, Any], now: datetime) -> str:
    row = walkthroughs.get(deal_key)
    raw = (row or {}).get("slot") or deal.get("sms_walkthrough_slot")
    if raw:
        try:
            dt = datetime.fromisoformat(str(raw))
            label = f"{dt:%A at %I:%M %p}".replace(" at 0", " at ").replace(":00 ", " ")
            return f"currently scheduled for {label}"
        except ValueError:
            pass
    return "available tomorrow afternoon between 2:00 PM and 4:00 PM or Wednesday morning"


def _coordinate_agent(deal_key: str, contact: dict[str, str], inquiry_text: str, now: datetime) -> None:
    """Coordinate confirmed or requested walkthrough slots with the deal's listing agent (e.g. Deirdra Corbett)."""
    deal_snapshot = deal_ledger.doc().get("deals", {}).get(deal_key, {})
    zone = deal_ledger.zone_for(deal_snapshot if isinstance(deal_snapshot, dict) else {})
    slot_dt = deal_ledger.slot(inquiry_text, now, zone)
    is_confirmed = bool(slot_dt and deal_ledger.confirmed_slot(inquiry_text, now, zone))
    buyer_key = contact.get("email") or contact.get("phone") or "buyer"
    buyer_label = contact.get("name") or contact.get("email") or contact.get("phone") or "a cash buyer partner"
    body_text = None
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"].get(deal_key)
        if not isinstance(deal, dict):
            return
        reqs = deal.setdefault("buyer_walkthrough_requests", [])
        if any(r.get("buyer") == buyer_key and r.get("slot") == (slot_dt.isoformat() if slot_dt else None) for r in reqs):
            return
        reqs.append({
            "buyer": buyer_key,
            "name": contact.get("name") or "",
            "source": contact.get("source") or "inbound",
            "slot": slot_dt.isoformat() if slot_dt else None,
            "confirmed": is_confirmed,
            "at": now.isoformat(),
        })
        agent_email = str(deal.get("agent_email") or "").strip().lower()
        agent_name = str(deal.get("agent_name") or "").split(",")[0].strip()
        first = human_copy.first_name(agent_name, fallback="") if agent_name else ""
        greeting = f"Hi {first}," if first else "Hi there,"
        if is_confirmed and slot_dt and agent_email:
            when = f"{slot_dt:%A at %I:%M %p}".replace(" at 0", " at ").replace(":00 ", " ")
            street = str(deal.get("street") or "the property")
            coord_body = (
                f"{greeting} our cash partner asked to confirm the walkthrough on {street} for {when}. "
                f"Does {when} work on your end for access?"
            )
            deal_ledger.enqueue(
                deal, "walkthrough_coord", agent_email, coord_body, f"buyer_slot:{buyer_key}:{slot_dt.isoformat()}",
                lane=1, subject=f"Re: {street} walkthrough ({when})",
            )
            body_text = coord_body
    if body_text:
        desk_alerts.record("BUYER-WALKTHROUGH", f"{deal_key}:{buyer_key}", now=now)


def compose_buyer_reply(deal_key: str, deal: dict[str, Any], contact: dict[str, str], account: Any, now: datetime) -> str:
    """Build 2-4 crisp human sentences with non-circumvention gate, redacted deal summary, walkthrough window, and one 5-sec Q."""
    confirmed = False
    buyer_row = (deal.get("buyers") or {}).get(contact.get("email") or contact.get("phone") or "")
    if isinstance(buyer_row, dict):
        confirmed = bool(buyer_row.get("anti_circumvention_confirmed"))
    first = human_copy.first_name(contact.get("name") or "", fallback="")
    greeting = f"Hi {first}," if first and not human_copy.greeting_problem(f"Hi {first},") else "Hi there,"
    teaser = sms_negotiator._teaser(deal)
    price = deal.get("buyer_price") or deal.get("asking_price")
    price_bit = f" at ${int(price):,} as-is" if isinstance(price, (int, float)) and price > 0 and confirmed else ""
    window = _walkthrough_window(deal_key, deal, now)
    if confirmed:
        core = (
            f"{greeting} thanks for confirming - {teaser} is still open{price_bit}. "
            f"We have a walkthrough window {window}. What time works best for you to walk it?"
        )
    else:
        core = (
            f"{greeting} thanks for reaching out, our off-market deal in {teaser} is under contract and available. "
            f"{sms_negotiator.SMS_TERMS} We have a walkthrough window {window}. "
            f"Reply Confirmed to unlock the full address packet and let me know which walkthrough window works for you?"
        )
    if human_copy.MAILBOX_SIGNATURES and account is not None:
        sender_email = str(getattr(account, "email", "") or getattr(account, "user", "") or PRIMARY_EMAIL)
        return human_copy.apply_mailbox_signature(core, sender_email, cold=False)
    return core


def process_inbound(inb: Any, *, acct: Any, st: dict[str, Any], st_main: dict[str, Any], io: Any, now: datetime,
                    out: dict[str, Any], rng: random.Random | None = None) -> bool:
    """Ingest a Facebook or InvestorLift buyer inquiry on khatrimaharsh@gmail.com. Returns True when handled."""
    if not is_primary_account(acct):
        return False
    source = detect_source(inb)
    if not source:
        return False
    seen = st.setdefault("buyer_intake_processed", [])
    mid = str(getattr(inb, "message_id", "") or "")
    if mid and mid in seen:
        out["already_processed"] = out.get("already_processed", 0) + 1
        return True
    matched = match_contract_deal(inb, source)
    if matched is None:
        return False
    deal_key, deal = matched
    own = set(io.own_addresses()) if hasattr(io, "own_addresses") else set()
    contact = extract_buyer_contact(inb, own_addresses=own, deal=deal)
    contact["source"] = source
    if not contact["email"] and not contact["phone"]:
        return False

    na = _na()
    buyer_email = contact["email"]
    buyer_phone = contact["phone"]
    if buyer_email and (na.dnc_hit(buyer_email, st_main) or buyer_email in set(st_main.get("bounced") or {})):
        return True

    _upsert_verified_buyer(contact, deal, source, now)
    buyer_key = buyer_email or buyer_phone
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        current = doc["deals"].get(deal_key)
        if not isinstance(current, dict):
            return False
        buyers = current.setdefault("buyers", {})
        brow = buyers.setdefault(buyer_key, {"contact": buyer_key})
        brow.update(
            qualified=True,
            source=source,
            inbound_at=now.isoformat(),
            **({"email": buyer_email} if buyer_email else {}),
            **({"phone": buyer_phone} if buyer_phone else {}),
            **({"name": contact["name"]} if contact["name"] and not brow.get("name") else {}),
        )
        fresh_deal = dict(current)

    _coordinate_agent(deal_key, contact, str(getattr(inb, "text", "") or ""), now)

    if buyer_email:
        body = compose_buyer_reply(deal_key, fresh_deal, contact, acct, now)
        b_rec = (fresh_deal.get("buyers") or {}).get(buyer_key) or {"contact": buyer_key}
        outreach_policy.anti_circumvention_guard(body, fresh_deal, b_rec)
        wait_s = int((rng or random.Random()).randint(LIVE_MIN_SECONDS, LIVE_MAX_SECONDS))
        sched = st.setdefault("scheduled", [])
        if not any(i.get("source_mid") == mid and i.get("from") == buyer_email for i in sched):
            sid = int(st.get("scheduled_next") or 1)
            subj = str(getattr(inb, "subject", "") or "")
            city = str(fresh_deal.get("city") or fresh_deal.get("market") or "").split(",")[0].strip()
            reply_subj = subj if sender_is_direct(inb, buyer_email) else f"Off-market {city} deal & walkthrough window"
            entry = {
                "id": sid,
                "mailbox": getattr(inb, "mailbox", "primary"),
                "folder": getattr(inb, "folder", "inbox"),
                "uid": int(getattr(inb, "uid", 0) or 0),
                "message_id": mid if sender_is_direct(inb, buyer_email) else "",
                "source_mid": mid,
                "from": buyer_email,
                "from_name": contact["name"] or buyer_email,
                "subject": reply_subj,
                "date": now.isoformat(),
                "references": list(getattr(inb, "references", ()) or ()) if sender_is_direct(inb, buyer_email) else [],
                "body": body,
                "not_before": na.utc_iso(now + timedelta(seconds=wait_s)),
                "tries": 0,
                "text": str(getattr(inb, "text", "") or "")[:400],
                "note": f"LIVE_BUYER_INTAKE:{source}",
                "auto": True,
                "price_ok": True,
                "capped": False,
                "unlocked": ["LIVE_SESSION"],
                "scenario": f"LIVE_BUYER_INTAKE_{source.upper()}",
                "rec": {
                    "track": "partner",
                    "street": str(fresh_deal.get("street") or ""),
                    "city": str(fresh_deal.get("city") or ""),
                    "state": str(fresh_deal.get("state") or ""),
                    "buyer_intake": True,
                    "source": source,
                },
            }
            st["scheduled_next"] = sid + 1
            sched.append(entry)
    desk_alerts.record(f"BUYER-INTAKE:{source.upper()}", f"{deal_key}:{buyer_key}", now=now)
    out["buyer_intake"] = out.get("buyer_intake", 0) + 1
    if mid:
        seen.append(mid)
        st["buyer_intake_processed"] = seen[-1000:]
    return True


def sender_is_direct(inb: Any, buyer_email: str) -> bool:
    return str(getattr(inb, "sender", "") or "").strip().lower() == buyer_email.strip().lower()
