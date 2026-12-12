"""Google Voice text-reply attribution for the standalone national sender.

The operator's Google Voice number forwards every text and voicemail to Gmail ("Forward messages to email"): a text arrives from
`<mine>.<theirs>.<token>@txt.voice.google.com` with the subject "New text message from (614) 555-0100" (or the contact's name when the operator saved one),
a voicemail from `voice-noreply@google.com` ("New voicemail from (614) 555-0100"). Before this module the sender could not tell WHO texted: the relay address is
not the agent's e-mail, so Touch 2 would still bump an agent who had just texted back, and no [CALL-NOW] alert fired.

This module is pure parsing and attribution plus a small JSON store; it opens no connection and sends nothing (the poller in scripts/national_autopilot.py
reads the relay mail, read-only, BODY.PEEK, exactly like every other message). The deal queue carries no agent phone numbers, so a text is attributed in order:

1. its number is in the PHONE BOOK: numbers linked by the operator (`--gv-link`), learned from the signature of an agent's e-mail reply, or listed on a partner;
2. the contact NAME Voice shows (the operator saved the agent in Voice) equals an agent we wrote to (a full-name match, never a first name alone);
3. the text NAMES a house we wrote about (house number + street word) or signs with a full agent name.

Several matches (an office line shared by two agents) are ALL returned: wrongly suppressing a bump costs a day, wrongly sending one to someone who just texted costs
the relationship. A text nobody matches is still alerted ("unattributed text") with the exact command that links the number. A match learned from the name or the
text links the number, so the next text from it is attributed by number alone.

Privacy: the text body is read only from Voice relay mail (the operator's own business phone), kept only as the first lines in the alert e-mail to the operator's own
inbox; the store holds numbers, street keys and Message-IDs, never message text.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from engine import safe_state

RELAY_DOMAIN = "txt.voice.google.com"
VOICEMAIL_SENDER = "voice-noreply@google.com"
KEEP_EVENTS = 600

_DIGITS = re.compile(r"\D+")
_SUBJECT_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?([2-9]\d{2})\)?[\s.\-]?([2-9]\d{2})[\s.\-]?(\d{4})(?!\d)")
_SUBJECT_KIND = re.compile(r"(?i)^\s*(?:re:\s*)?(new text message|new voicemail|missed call|new group message)\b")
_FOOTER = re.compile(r"(?im)^\s*(?:YOUR ACCOUNT|To respond to this text message|To listen to this message|To reply to this message|Play message|"
                     r"Google LLC|\d+ Amphitheatre|You received this (?:message|email)|This email was sent)\b")
_LINK_LINE = re.compile(r"(?i)voice\.google\.com|google\.com/voice|help center|support\.google\.com|^\s*<?https?://\S+>?\s*$")
_CONFIDENCE = re.compile(r"\s*\(\s*\d{1,3}\s*%\s*confidence\s*\)\s*$", re.I)
_NAME_TOKEN = re.compile(r"[a-z]+")


# -- parsing ----------------------------------------------------------------------------------------------------------------------------
def norm_phone(text: Any) -> str | None:
    """Ten US digits (a leading 1 dropped), or None when it isn't a phone number."""
    d = _DIGITS.sub("", str(text or ""))
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d if len(d) == 10 and d[0] in "23456789" else None


def fmt_phone(p: str) -> str:
    return f"({p[:3]}) {p[3:6]}-{p[6:]}" if p and len(p) == 10 else str(p or "")


def is_relay(sender: str) -> bool:
    s = str(sender or "").strip().lower()
    return s.endswith("@" + RELAY_DOMAIN) or s == VOICEMAIL_SENDER


def relay_numbers(sender: str) -> list[str]:
    """The phone numbers inside a relay address (`<mine>.<theirs>.<token>@txt.voice.google.com`), in order, ten digits each."""
    s = str(sender or "").strip().lower()
    if not s.endswith("@" + RELAY_DOMAIN):
        return []
    out = []
    for seg in s.split("@")[0].split("."):
        p = norm_phone(seg) if seg.isdigit() else None
        if p:
            out.append(p)
    return out


def subject_phone(subject: str) -> str | None:
    m = _SUBJECT_PHONE.search(str(subject or ""))
    return norm_phone("".join(m.groups())) if m else None


def kind(sender: str, subject: str) -> str | None:
    """"text", "voicemail", "missed_call" for Voice relay mail, else None (an ordinary message is never a Voice message)."""
    if not is_relay(sender):
        return None
    m = _SUBJECT_KIND.search(str(subject or ""))
    if m:
        w = m.group(1).lower()
        return "voicemail" if "voicemail" in w else "missed_call" if "missed" in w else "text"
    if str(sender).lower() == VOICEMAIL_SENDER:
        return None                                          # some other notice from Voice: not a message from anyone
    return "text"                                            # a relay address with a contact-name subject ("Joy Marshall") is still a text


def relay_phone(sender: str, subject: str) -> str | None:
    """The TEXTER's number. The address holds both numbers (the operator's and theirs): the one that matches the subject is theirs; with no subject number,
    the second (`<mine>.<theirs>.<token>`)."""
    nums = relay_numbers(sender)
    sp = subject_phone(subject)
    if sp and (not nums or sp in nums):
        return sp
    if len(nums) >= 2:
        return nums[1]
    return nums[0] if nums else sp


def display_name(sender_header: str) -> str:
    """The contact name Voice put in the From header ("Joy Marshall" when the operator saved her); "" when it is just a number."""
    m = re.match(r'\s*"?([^"<]*?)"?\s*<', str(sender_header or ""))
    name = (m.group(1) if m else "").strip()
    return "" if not name or norm_phone(name) or "@" in name or not re.search(r"[A-Za-z]{2}", name) else name


def strip_voice(text: str) -> str:
    """Their words only: the forwarding footer, Voice links and the transcript confidence note removed."""
    t = str(text or "")
    m = _FOOTER.search(t)
    if m:
        t = t[:m.start()]
    lines = [ln for ln in (x.rstrip() for x in t.splitlines()) if not _LINK_LINE.search(ln)]
    t = "\n".join(lines).strip()
    t = re.sub(r"(?is)^\s*transcript:\s*", "", t)
    return _CONFIDENCE.sub("", t).strip()


# -- attribution -----------------------------------------------------------------------------------------------------------------------
def _tokens(s: str) -> list[str]:
    return _NAME_TOKEN.findall(str(s or "").lower())


def full_name_match(a: str, b: str) -> bool:
    """Two names are the same person only when BOTH have at least a first and a last token and every token of the shorter set is in the longer ("Joy Marshall"
    and "Joy A. Marshall" yes; "Joy" and "Joy Marshall" never: a first name alone is not an identity)."""
    ta, tb = _tokens(a), _tokens(b)
    if len(ta) < 2 or len(tb) < 2:
        return False
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return all(t in long_ for t in short)


def street_mentioned(text: str, street: str) -> bool:
    """The text names that house: its number followed (within one word, a direction allowed) by the first word of the street name. "1043 Seymour", "1043 seymour ave"."""
    toks = _tokens_alnum(street)
    if len(toks) < 2 or not toks[0].isdigit():
        return False
    num, word = toks[0], next((t for t in toks[1:] if t not in {"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west"}), "")
    if not word:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(num)}\s+(?:[nsew]\.?\s+|north\s+|south\s+|east\s+|west\s+)?{re.escape(word)}(?![a-z0-9])", str(text or "").lower()) is not None


def _tokens_alnum(s: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", str(s or "").lower())


@dataclass
class Attribution:
    phone: str | None
    matches: list[dict[str, str]] = field(default_factory=list)       # [{"street_key", "street", "to", "name"}]
    how: str = ""                                                     # "phone" | "name" | "text" | ""

    @property
    def attributed(self) -> bool:
        return bool(self.matches)


def attribute(*, phone: str | None, name: str, text: str, phone_book: dict[str, list[dict[str, str]]], recipients: dict[str, dict[str, Any]],
              normalize: Any = None, fallbacks: Any = ()) -> Attribution:
    """Who texted. `phone_book` = {phone10: [{"street_key","street","to","name"}]}; `recipients` = {agent e-mail: {"street","name","track"}} for everyone we wrote to
    (`normalize` turns a street into its street key; defaults to the lower-cased words)."""
    normalize = normalize or (lambda s: " ".join(_tokens_alnum(s)))
    if phone and phone_book.get(phone):
        return Attribution(phone, [dict(m) for m in phone_book[phone]], "phone")
    found: list[dict[str, str]] = []
    if name:
        for to, info in recipients.items():
            if full_name_match(name, str(info.get("name") or "")):
                found.append({"street_key": normalize(info.get("street")), "street": str(info.get("street") or ""), "to": to, "name": str(info.get("name") or "")})
        if found:
            return Attribution(phone, _unique(found), "name")
    for to, info in recipients.items():
        street = str(info.get("street") or "")
        if street and info.get("track") != "partner" and street_mentioned(text, street):
            # v7.3: a street named in the text says which HOUSE, not who wrote it (Dec 12: the title officer's text about the house was
            # alerted as the listing agent's): via=street keeps the agent's name and address off the sender
            found.append({"street_key": normalize(street), "street": street, "to": to, "name": str(info.get("name") or ""), "via": "street"})
        elif info.get("name") and full_name_match(str(info.get("name")), _signature_name(text, str(info.get("name")))):
            found.append({"street_key": normalize(street), "street": street, "to": to, "name": str(info.get("name") or "")})
    if found or not phone:
        return Attribution(phone, _unique(found), "text" if found else "")
    # v5.6: a text that names no house. Before calling it unattributed: our own Voice texts to this number (Gmail Sent) and the agent phones on file
    # (listing record / e-mail signature). `fallbacks` = [(how, {phone10: [match]})] or a callable returning that; only evaluated here (it may read IMAP).
    for how, book in (fallbacks() if callable(fallbacks) else fallbacks):
        if book.get(phone):
            return Attribution(phone, _unique([dict(m) for m in book[phone]]), how)
    return Attribution(phone, [], "")


def sent_voice_book(sent: Iterable[tuple[str, str]], recipients: dict[str, dict[str, Any]], normalize: Any = None) -> dict[str, list[dict[str, str]]]:
    """v5.6: {phone10: [match]} from our OWN Voice texts in Gmail Sent: `sent` = [(the relay To address, the text we sent)]. A number is tied to the deal
    houses our own words named. Nothing is kept but numbers and street keys."""
    normalize = normalize or (lambda s: " ".join(_tokens_alnum(s)))
    out: dict[str, list[dict[str, str]]] = {}
    for to_addr, body in sent:
        nums = relay_numbers(to_addr)
        theirs = nums[1] if len(nums) >= 2 else (nums[0] if nums else None)
        if not theirs:
            continue
        for to, info in recipients.items():
            street = str(info.get("street") or "")
            if street and info.get("track") != "partner" and street_mentioned(body, street):
                out.setdefault(theirs, []).append({"street_key": normalize(street), "street": street, "to": to, "name": str(info.get("name") or "")})
    return {p: _unique(m) for p, m in out.items()}


def agent_phone_book(recipients: dict[str, dict[str, Any]], normalize: Any = None) -> dict[str, list[dict[str, str]]]:
    """v5.6: {phone10: [match]} from the agent phones on file for each deal recipient: the listing record's phone and phones read from their e-mail signature
    (`phone`, `phones`)."""
    normalize = normalize or (lambda s: " ".join(_tokens_alnum(s)))
    out: dict[str, list[dict[str, str]]] = {}
    for to, info in recipients.items():
        street = str(info.get("street") or "")
        if not street or info.get("track") == "partner":
            continue
        for raw in [info.get("phone"), *(info.get("phones") or [])]:
            p = norm_phone(raw)
            if p:
                out.setdefault(p, []).append({"street_key": normalize(street), "street": street, "to": to, "name": str(info.get("name") or "")})
    return {p: _unique(m) for p, m in out.items()}


def third_party(match: dict[str, Any]) -> bool:
    """v7.3: a match that knows the HOUSE but not the PERSON: a street named in the text, or a number linked that way earlier (src "text").
    Its agent name / e-mail never names the sender, never gets a stop request applied and is never linked to the number."""
    return match.get("via") == "street" or match.get("src") == "text"


def sender_matches(matches: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The matches that identify the sender (not third_party)."""
    return [m for m in matches if not third_party(m)]


def _signature_name(text: str, name: str) -> str:
    """The agent's full name if the text contains it as consecutive words ("this is Joy Marshall"), else ""."""
    toks = _tokens(name)
    if len(toks) < 2:
        return ""
    pat = r"(?<![a-z])" + r"\W+(?:[a-z]\.?\W+)?".join(re.escape(t) for t in (toks[0], toks[-1])) + r"(?![a-z])"
    return name if re.search(pat, str(text or "").lower()) else ""


def _unique(matches: list[dict[str, str]]) -> list[dict[str, str]]:
    seen, out = set(), []
    for m in matches:
        k = (m["street_key"], m["to"])
        if k not in seen:
            seen.add(k)
            out.append(m)
    return out


# -- the store (numbers, street keys and Message-IDs: never message text) ------------------------------------------------------------
def load(path: Path) -> dict[str, Any]:
    """The store; empty only when it was never written. A damaged one is restored from its checksummed backup or raises `safe_state.StateCorrupt`: reading it
    as empty would forget the personal numbers whose texts must never be read."""
    raw = safe_state.load_json(Path(path), {}, validate=lambda v: isinstance(v, dict), restore_missing=True)
    return {"phones": dict(raw.get("phones") or {}), "events": list(raw.get("events") or []), "ignored": [str(x) for x in (raw.get("ignored") or [])],
            "alerted": dict(raw.get("alerted") or {})}


def save(path: Path, store: dict[str, Any]) -> None:
    safe_state.write_json(Path(path), {"phones": store["phones"], "events": store["events"][-KEEP_EVENTS:], "ignored": sorted(set(store.get("ignored") or [])),
                                       "alerted": dict(list((store.get("alerted") or {}).items())[-300:])})


def book_from(store: dict[str, Any], partners: Iterable[dict[str, Any]] = ()) -> dict[str, list[dict[str, str]]]:
    """The phone book: the store's linked / learned numbers, plus every partner-queue phone (a text from a partner is still worth an alert)."""
    book: dict[str, list[dict[str, str]]] = {p: [dict(m) for m in v] for p, v in (store.get("phones") or {}).items()}
    for it in partners:
        p = norm_phone(it.get("phone"))
        if p:
            entry = {"street_key": "", "street": "", "to": str(it.get("to") or "").lower(), "name": str(it.get("name") or ""), "partner": "1"}
            if not any(m.get("to") == entry["to"] for m in book.setdefault(p, [])):
                book[p].append(entry)
    return book


ALERT_COOLDOWN = timedelta(hours=6)


def ignore(store: dict[str, Any], phone: str) -> bool:
    """A number the operator says is not business (family, friends): its texts are never read, recorded or alerted. Returns True when newly added."""
    p = norm_phone(phone)
    if not p:
        raise ValueError(f"{phone!r} is not a US phone number")
    if p in store.setdefault("ignored", []):
        return False
    store["ignored"].append(p)
    return True


def is_ignored(store: dict[str, Any], phone: str | None) -> bool:
    return bool(phone) and phone in (store.get("ignored") or [])


def alert_due(store: dict[str, Any], phone: str | None, now: datetime) -> bool:
    """An UNATTRIBUTED number raises at most one alert per ALERT_COOLDOWN (a number that sends fourteen texts is one alert, not fourteen); records the alert when due."""
    if not phone:
        return True
    last = (store.setdefault("alerted", {})).get(phone)
    if last:
        try:
            if now.astimezone(timezone.utc) - datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc) < ALERT_COOLDOWN:
                return False
        except ValueError:
            pass
    store["alerted"][phone] = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return True


def link(store: dict[str, Any], phone: str, *, street_key: str, street: str, to: str, name: str = "", src: str = "operator") -> bool:
    """Remember that this number belongs to this agent / house (returns True when something was added)."""
    p = norm_phone(phone)
    if not p:
        raise ValueError(f"{phone!r} is not a US phone number")
    rows = store["phones"].setdefault(p, [])
    if any(r.get("street_key") == street_key and r.get("to") == to for r in rows):
        return False
    rows.append({"street_key": street_key, "street": street, "to": to.lower(), "name": name, "src": src, "set": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
    return True


def record(store: dict[str, Any], *, mid: str, ts: datetime, phone: str | None, kind_: str, how: str, matches: list[dict[str, str]]) -> bool:
    """Add one event (once per Message-ID). Returns False when it was already recorded."""
    if mid and any(e.get("mid") == mid for e in store["events"]):
        return False
    store["events"].append({"mid": mid, "ts": ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "phone": phone or "", "kind": kind_, "how": how,
                            "matches": [{"street_key": m["street_key"], "to": m["to"]} for m in matches]})
    return True


def responded(events: Iterable[dict[str, Any]], *, street_key: str, to: str, since: datetime) -> bool:
    """Did an attributed text or voicemail about this house / from this agent arrive after `since`? (missed calls are not an answer.)"""
    floor = since.astimezone(timezone.utc) - timedelta(minutes=1)
    for e in events:
        if e.get("kind") not in ("text", "voicemail"):
            continue
        try:
            when = datetime.strptime(str(e.get("ts")), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if when >= floor and any((street_key and m.get("street_key") == street_key) or (to and m.get("to") == str(to).lower()) for m in e.get("matches") or []):
            return True
    return False
