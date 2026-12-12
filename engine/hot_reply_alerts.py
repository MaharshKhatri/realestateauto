"""Reading a reply for urgency, and the crisp [CALL-NOW] alert that goes with it (2026-11-27).

An agent who answers is at their desk right then. The national sender reads every mailbox every few minutes (scripts/national_autopilot.py poll_inbox);
when a human reply is worth a call, this module turns it into ONE short e-mail to the operator's own inbox (and, on the Mac, a desktop notification):
who wrote, the number to call, the property or hub, the first three lines of what they said, and what to do right now. Out-of-office replies, bounces and
opt-outs never reach it (the poller filters them first). Pure functions, standard library only, no network and no mailbox access.
"""
from __future__ import annotations

import re
from typing import Any

# -- what a reply says about the house ---------------------------------------------------------------------------------------------------
_NOT_UNDER_CONTRACT = re.compile(r"(?i)back on (?:the )?market|fell (?:through|thru)|falls? (?:through|thru)|not (?:currently |officially |yet )?under contract|"
                                 r"no longer under contract|isn'?t under contract|if (?:it|the (?:deal|contract|sale)) (?:falls|fall)|came back")
_UNDER_CONTRACT = re.compile(r"(?i)(?:\b(?:is|are|went|got|currently|already|now|just)|['\u2019]s|\u2019re|'re)\s+(?:under contract|in contract|pending)\b|accepted (?:an? |the |our |another )?offer|"
                             r"have an accepted|contract (?:is |was |has been )?signed|(?:signed|executed) contract")
_SOLD = re.compile(r"(?i)\b(?:has|have|was|is|already|just)\s+(?:been\s+)?(?:sold|closed)\b(?!\s+as[- ]is)")
_DEAD = re.compile(r"(?i)not interested|no longer available|off (?:the )?market|taken off|withdrawn|expired|stop (?:e-?mailing|contacting)")


# Legal footers and wire-fraud notices ("... nor create a binding contract until and unless a written contract is signed by the parties")
# say nothing about the house; one of them read as "contract is signed" and marked a live listing under_contract (2026-11-28, Stoepel).
_BOILERPLATE = re.compile(r"(?i)[^.!?]*\b(?:binding contract|constitute acceptance|conducting transactions|intended solely for|confidential(?:ity)?\b|"
                          r"privileged|wiring instructions|wire money|do not (?:read|copy|disseminate)|if you (?:are not|have received))[^.!?]*[.!?]?")


def strip_boilerplate(text: str) -> str:
    """v6.2 step 3f: drop legal footers / wire-fraud / confidentiality sentences (one shared stripper for the thread ledger, the reply engine and the
    SMS path), keeping line breaks so the rest of the message reads the same."""
    return "\n".join(" ".join(_BOILERPLATE.sub(" ", ln).split()) for ln in str(text or "").splitlines()).strip()


# v7.4 (2026-12-12): "we can show it after we have an accepted offer" is a condition the agent sets, never a contract.
_CONDITIONAL_ACCEPT = re.compile(r"(?i)\b(?:after|once|until|till|when|whenever|if|before|unless|upon|pending)\s+(?:(?:we|you|they|i|the (?:seller|owner|buyer)s?)\s+)?"
                                 r"(?:have|has|get|gets|receive|receives|obtain|reach|there(?:'s| is))\s+(?:an? |the )?accepted offer\b|"
                                 r"\b(?:after|once|until|upon|with) (?:an? |the )?accepted offer\b")
CONDITIONAL_ACCEPT = True


def strip_conditional_accept(text: str) -> str:
    """Remove "after / once / if we have an accepted offer" clauses (a condition, not a contract) before any under-contract reading."""
    return _CONDITIONAL_ACCEPT.sub(" ", str(text or "")) if CONDITIONAL_ACCEPT else str(text or "")


def classify_thread_status(text: str) -> str | None:
    """What a reply plainly says about the house, or None. Conservative: any hint that the deal may fall through or is back on the market means None."""
    t = " ".join(strip_conditional_accept(strip_boilerplate(text)).split())
    if not t or _NOT_UNDER_CONTRACT.search(t):
        return None
    if _UNDER_CONTRACT.search(t):
        return "under_contract"
    if _SOLD.search(t):
        return "sold"
    from core import opt_out as _oo
    if _DEAD.search(_oo.scrub(t)):                                         # v6.7: not "not interested in discounting"
        return "dead"
    return None


# -- how urgent it is ----------------------------------------------------------------------------------------------------------------------
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?([2-9]\d{2})[\s.\-]?(\d{4})(?!\d)")
_HOT_CALL = re.compile(r"(?i)\b(?:call me|give me a call|call (?:him|her|us|my cell|the office)|please call|text me|reach me at|my (?:cell|direct|number) (?:is|:))")
_HOT_AVAIL = re.compile(r"(?i)\b(?:still available|is available|it is available|it'?s available|yes[,.!]?\s+(?:it|the|this)\b)")
_HOT_PRICE = re.compile(r"(?i)\b(?:offer|counter|bottom line|best price|net(?:s|ting)?\b|price|motivated|accept|buy box|numbers)")
_HOT_INTEREST = re.compile(r"(?i)\b(?:interested|send (?:me )?(?:the |your )?(?:details|numbers|photos|info)|tell me more|sounds good|let'?s talk)")
_NEG_AVAIL = re.compile(r"(?i)\b(?:no longer available|not available|unavailable|isn'?t available|is not available|already sold)\b")


# The operator's OWN numbers (Google Voice and cell): never a counterparty's callback number, however often they appear in a quoted signature or a relay header
# (operator P0, 2026-12-01). More can be added with OPERATOR_PHONES="9085550100,7325550101" in the environment / .env.
OPERATOR_PHONES = frozenset({"9087202505", "7326309417"})


def operator_phones() -> frozenset[str]:
    import os
    extra = {re.sub(r"\D", "", x)[-10:] for x in os.environ.get("OPERATOR_PHONES", "").split(",") if re.sub(r"\D", "", x)}
    return OPERATOR_PHONES | frozenset(extra)


def is_operator_phone(number: Any) -> bool:
    digits = re.sub(r"\D", "", str(number or ""))[-10:]
    return bool(digits) and digits in operator_phones()


def phones_in(text: str) -> list[str]:
    """US phone numbers written in a reply (the agent's own signature number), formatted (317) 555-0100, at most two. The operator's own numbers are never returned."""
    out: list[str] = []
    for m in _PHONE.finditer(text or ""):
        if is_operator_phone(f"{m.group(1)}{m.group(2)}{m.group(3)}"):
            continue
        num = f"({m.group(1)}) {m.group(2)}-{m.group(3)}"
        if num not in out:
            out.append(num)
    return out[:2]


# A signature block is not the message: it carries the broker's credentials ("Short Sales and Foreclosure Resource"), so the classifier must never read it. The block starts at the
# first line that is a labelled contact line (Office: / Cell: / Fax: / License #), a name + role line ("Shane Parker-Broker"), or a credential string (SFR(...), CRS, GRI ...).
_SIG_LINE = re.compile(
    r"(?i:^\W*(?:office|cell|mobile|direct|phone|tel|fax|e-?mail|website|web|lic(?:ense)?(?:\s*(?:no|number|#))?|dre|mls|nmls)\b\s*[:#.])"
    r"|(?i:^\W*(?:sent from my|get outlook|sent via)\b)"
    r"|^[A-Z][A-Za-z.'\u2019]+(?:\s+[A-Z][A-Za-z.'\u2019\-]+){0,3}\s*[-\u2013|,]\s*(?i:licensed\s+)?(?i:real\s+estate\s+)?(?i:broker|realtor|agent|associate|owner|principal|team\s+lead|sales)\b"
    r"|\b(?:SFR|CRS|ABR|GRI|RSPS|CBOR|EPRO|SRES|CDPE|CIPS)\b\s*[(\[,:]")


def strip_signature(text: str) -> str:
    """The message without its signature block (never the whole message: a signature-looking FIRST line is kept)."""
    lines = str(text or "").splitlines()
    for i, ln in enumerate(lines):
        if i > 0 and any(x.strip() for x in lines[:i]) and _SIG_LINE.search(ln.strip()):
            return "\n".join(lines[:i]).strip()
    return "\n".join(lines).strip()


def hot_signal(text: str) -> list[str]:
    """Why a reply is worth a call RIGHT NOW (empty = a normal reply): it says the house is available, talks price / an offer, asks for a call, or shows interest.
    Never for a reply that says it is sold / under contract / not available / not interested, and a phone number in a signature is not a reason by itself."""
    t = " ".join(str(text or "").split())
    if not t or classify_thread_status(t) in ("under_contract", "sold", "dead") or _NEG_AVAIL.search(t):
        return []
    reasons = []
    for label, pat in (("asked for a call", _HOT_CALL), ("says it is available", _HOT_AVAIL), ("talking price or an offer", _HOT_PRICE), ("interested", _HOT_INTEREST)):
        if pat.search(t):
            reasons.append(label)
    return reasons


def excerpt(text: str, lines: int = 3, width: int = 150) -> str:
    """The first `lines` non-empty lines of THEIR words (quoted history is already stripped by the poller), each cut at `width` characters."""
    out = []
    for ln in str(text or "").splitlines():
        ln = " ".join(ln.split())
        if ln:
            out.append(ln if len(ln) <= width else ln[:width - 1].rstrip() + "…")
        if len(out) == lines:
            break
    return "\n".join(out) or "(no text: open the thread in Gmail)"


def display_name(sender_header: str, fallback_address: str = "") -> str:
    """The person's name from a From header ("Jordan Agent <j@x>" -> Jordan Agent), else the address's local part made readable."""
    m = re.match(r'\s*"?([^"<]+?)"?\s*<', str(sender_header or ""))
    name = (m.group(1).strip() if m else "").strip()
    if name and "@" not in name:
        return name
    local = (fallback_address or str(sender_header or "")).split("@")[0].replace(".", " ").replace("_", " ").strip()
    return local.title() or "the sender"


def recommended_action(reasons: list[str], phones: list[str], partner: bool = False) -> str:
    """One sentence: what to do in the next five minutes."""
    who = "the buyer" if partner else "the agent"
    call = f"Call {who} now" + (f" at {phones[0]}" if phones else " (no number in the reply: it is in their signature or the listing)")
    if "asked for a call" in reasons:
        return f"{call}: they asked you to."
    if "talking price or an offer" in reasons:
        return f"{call} and ask what number gets it done; do not put a number in writing before the call."
    if "says it is available" in reasons:
        return f"{call}, confirm it is available, and ask what the seller needs to net."
    return f"{call} while they are at their desk, and answer in the same Gmail thread."


def build_call_now(*, street: str, sender_name: str, sender: str, reasons: list[str], text: str, mailbox: str, phones: list[str] | None = None,
                   listing_phone: str = "", hub: str = "", partner: bool = False) -> tuple[str, str]:
    """(subject, body) of the [CALL-NOW] alert. Phones read from the reply come first, then the listing record's. The body names the sender, the property
    or hub, the first three lines of the reply, the reasons it is hot and the action; it never contains more of the reply than those lines."""
    numbers = list(dict.fromkeys([*(phones or []), *([listing_phone] if listing_phone else [])]))
    place = street + (f" ({hub})" if hub and hub.lower() not in street.lower() else "")
    subject = f"[CALL-NOW] {place}: {sender_name}"[:150]
    tel = ", ".join(f"{n}  (tel:{re.sub(r'[^0-9]', '', n)})" for n in numbers[:2]) or "not in the reply: check their signature or the listing"
    body = (f"CALL NOW: {sender_name}\n"
            f"Phone: {tel}\n"
            f"Property: {place}\n"
            f"From: {sender} (to mailbox {mailbox or 'primary'})\n"
            f"Why: {'; '.join(reasons) or 'a human reply'}\n\n"
            f"Their words (first 3 lines):\n{excerpt(text)}\n\n"
            f"Do this: {recommended_action(reasons, numbers, partner)}\n"
            "Answer in the same Gmail thread afterward. The full summary follows in a separate e-mail; nothing was sent to them.")
    return subject, body


# -- v5.6: one [CALL-NOW] per (phone, house) per 6 hours ---------------------------------------------------------------------------------
# Dec 8: one text about one house raised five separate [CALL-NOW] alerts (and pushes). Now the first text in a 6-hour window is the
# alert; a later DIFFERENT text from the same phone about the same house is appended to it (a "Re:" note in the same thread: no new push
# or desktop pop-up), and an identical repeat (a relay copy, a second mailbox) is dropped.
CALL_NOW_WINDOW_HOURS = 6


def call_now_key(phone: str, house: str) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))[-10:]
    who = digits or str(phone or "").strip().lower() or "unknown"
    place = re.sub(r"[^a-z0-9]+", " ", str(house or "").lower()).strip() or "unattributed"
    return f"{who}|{place}"


def call_now_gate(store: dict, *, phone: str, house: str, text: str, subject: str, now) -> tuple[str, dict]:
    """("new" | "append" | "duplicate", the alert record). Mutates `store` (the caller saves it under a lock). Entries older than a day are pruned."""
    from datetime import datetime, timedelta, timezone

    def ts(value):
        try:
            when = datetime.fromisoformat(str(value))
            return when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        except ValueError:
            return None

    alerts = store.setdefault("alerts", {})
    for k in [k for k, v in alerts.items() if (ts(v.get("at")) or now) < now - timedelta(days=1)]:
        alerts.pop(k)
    key = call_now_key(phone, house)
    body = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    rec = alerts.get(key)
    if rec and (ts(rec.get("at")) or now) > now - timedelta(hours=CALL_NOW_WINDOW_HOURS):
        if body in rec.setdefault("texts", []):
            return "duplicate", rec
        rec["texts"].append(body)
        rec["appended"] = int(rec.get("appended") or 0) + 1
        return "append", rec
    rec = alerts[key] = {"at": now.isoformat(), "subject": subject, "texts": [body], "appended": 0}
    return "new", rec


def appended_call_now(rec: dict, *, sender_name: str, text: str, when_label: str) -> tuple[str, str]:
    """The "Re:" note that adds a later text to the open [CALL-NOW] alert (same subject, so Gmail keeps one thread)."""
    subject = "Re: " + str(rec.get("subject") or "[CALL-NOW]")
    return subject[:160], (f"Another message from {sender_name} at {when_label} (one call covers both; no new alert):\n\n{excerpt(text)}")
