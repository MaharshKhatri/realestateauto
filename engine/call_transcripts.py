"""v5.8 item 7: call transcripts.

A "[CALL] ..." e-mail the operator sends to their own inbox (or a pasted transcript, `python -m engine.call_transcripts --file t.txt`) is read
for the house, the price, the agent's name, e-mail and phone. Speech-to-text mangles contacts ("justin at icon racks dot com"), so every
e-mail and phone is fuzzy-matched against the addresses we already know: Gmail Sent and Inbox across every mailbox, the send queues and the
deal ledger. A match at 0.85 or better is used as stored ("sampleracks" -> the existing "samplerex.com"); anything weaker is never guessed: the
operator gets one [CALL-LOG] mail asking for it. A matched deal gets the agent's e-mail / phone (only where empty), the price as a note and
the call time. Nothing is sent to anyone else.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Iterable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

THRESHOLD = 0.85
SUBJECT = re.compile(r"^\s*\[CALL\]", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
SPOKEN_EMAIL = re.compile(
    r"\b([a-z0-9._-]+(?:\s+(?:dot|underscore)\s+[a-z0-9_-]+)*)\s+at\s+((?:[a-z0-9-]+\s+){0,3}?[a-z0-9-]+)\s+dot\s+(com|net|org|us|co|biz|realty|io)\b",
    re.I)
PHONE = re.compile(r"(?:\+?1[\s.-]?)?\(?\b(\d{3})\)?[\s.-]?(\d{3})[\s.-]?(\d{4})\b")
STREET = re.compile(r"\b(\d{1,6}[A-Za-z]?\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9']+\s+){0,3}?"
                    r"(?:st(?:reet)?|ave(?:nue)?|r(?:oa)?d|blvd|boulevard|dr(?:ive)?|lane|ln|ct|court|pl(?:ace)?|way|ter(?:race)?|cir(?:cle)?|pkwy|hwy))\b",
                    re.I)
PRICE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s*([kK])?|\b(\d{2,3}(?:\.\d)?)\s*(k|thousand|grand)\b|\b(\d{2,3},\d{3})\b", re.I)
AGENT = re.compile(r"\b(?i:agent|spoke (?:with|to)|talked (?:with|to)|call(?:ed)? with|her name is|his name is|this is)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)")


def _phonetic(text: str) -> str:
    t = re.sub(r"[^a-z0-9@.]", "", str(text).casefold())
    for a, b in (("cks", "x"), ("ks", "x"), ("cs", "x"), ("ph", "f"), ("ck", "k"), ("qu", "kw"), ("z", "s"), ("ee", "i"), ("ea", "i")):
        t = t.replace(a, b)
    return t


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, _phonetic(a), _phonetic(b)).ratio()


def _domain_name(domain: str) -> str:
    return domain.rsplit(".", 1)[0]


def email_score(heard: str, known: str) -> float:
    heard, known = heard.casefold(), known.casefold()
    if heard == known:
        return 1.0
    hl, _, hd = heard.partition("@")
    kl, _, kd = known.partition("@")
    full = _ratio(heard, known)
    if hd and kd:
        local, dom = _ratio(hl, kl), _ratio(_domain_name(hd), _domain_name(kd))
        full = max(full, 0.5 * local + 0.5 * dom if local >= 0.9 else 0.0, local if dom == 1.0 else 0.0)
    return round(full, 3)


def phone_score(heard: str, known: str) -> float:
    a, b = re.sub(r"\D", "", heard)[-10:], re.sub(r"\D", "", known)[-10:]
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) == len(b) == 10:
        diff = sum(x != y for x, y in zip(a, b))
        if diff == 1:
            return 0.9
        idx = [i for i in range(10) if a[i] != b[i]]
        if diff == 2 and idx[1] == idx[0] + 1 and a[idx[0]] == b[idx[1]] and a[idx[1]] == b[idx[0]]:
            return 0.88                                         # two neighbouring digits swapped
    return round(SequenceMatcher(None, a, b).ratio() * 0.8, 3)


def best(heard: str, known: Iterable[str], score: Callable[[str, str], float]) -> tuple[str, float]:
    top, val = "", 0.0
    for k in known:
        s = score(heard, k)
        if s > val:
            top, val = k, s
    return top, val


@dataclass
class Parsed:
    house: str = ""
    price: int = 0
    agent: str = ""
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)


def spoken_emails(text: str) -> list[str]:
    out = []
    for m in SPOKEN_EMAIL.finditer(text):
        local = re.sub(r"\s+dot\s+", ".", m[1], flags=re.I).replace(" underscore ", "_").replace(" ", "")
        domain = re.sub(r"\s+", "", m[2])
        out.append(f"{local}@{domain}.{m[3]}".casefold())
    return out


def parse(text: str) -> Parsed:
    text = str(text or "")
    p = Parsed()
    if m := STREET.search(text):
        p.house = " ".join(m[1].split())
    for m in PRICE.finditer(text):
        if m[1]:
            v = float(m[1].replace(",", "")) * (1000 if m[2] else 1)
        elif m[3]:
            v = float(m[3]) * 1000
        else:
            v = float(m[5].replace(",", ""))
        if 5_000 <= v <= 20_000_000:
            p.price = int(v)
            break
    if m := AGENT.search(text):
        p.agent = m[1]
    p.emails = list(dict.fromkeys([e.casefold() for e in EMAIL.findall(text)] + spoken_emails(text)))
    p.phones = list(dict.fromkeys("".join(m.groups()) for m in PHONE.finditer(text)))
    return p


# -- what we already know ------------------------------------------------------------------------------------------------------------------
def known_contacts(now: datetime, *, live: bool = True) -> tuple[set[str], set[str]]:
    """(emails, ten-digit phones) from the deal ledger, the send queues, and (live) Gmail Sent + Inbox in every mailbox."""
    emails: set[str] = set()
    phones: set[str] = set()
    from engine import deal_ledger
    for d in deal_ledger.doc()["deals"].values():
        if d.get("agent_email"):
            emails.add(str(d["agent_email"]).casefold())
        if p := deal_ledger.digits(d.get("agent_phone")):
            phones.add(p[-10:])
        for who, b in (d.get("buyers") or {}).items():
            if "@" in who:
                emails.add(who.casefold())
            if p := deal_ledger.digits(b.get("phone")):
                phones.add(p[-10:])
    try:
        from engine.auto_negotiator import _na
        na = _na()
        for item in [*na.load_queue(), *na.load_partner_queue()]:
            for k in ("to", "email", "agent_email"):
                if "@" in str(item.get(k) or ""):
                    emails.add(str(item[k]).casefold())
            for k in ("phone", "agent_phone"):
                if p := deal_ledger.digits(item.get(k)):
                    phones.add(p[-10:])
        if live:
            idx, _err = na.sent_index_all(now)
            emails |= {a.casefold() for a in idx.to if "@" in a}
            for account in na.load_accounts():
                try:
                    for m in na.inbound_messages(account, now, days=60):
                        if "@" in str(m.get("sender") or ""):
                            emails.add(str(m["sender"]).casefold())
                except Exception:                              # noqa: BLE001 - one unreadable inbox never stops the match
                    continue
    except Exception:                                          # noqa: BLE001
        pass
    return {e for e in emails if not e.endswith("@txt.voice.google.com")}, phones


def resolve(p: Parsed, emails: set[str], phones: set[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"house": p.house, "price": p.price, "agent": p.agent, "email": "", "phone": "", "ask": []}
    for heard in p.emails:
        match, score = best(heard, emails, email_score)
        if score >= THRESHOLD:
            out["email"] = match
            out.setdefault("matched", []).append({"heard": heard, "used": match, "score": score})
            break
        out["ask"].append({"heard": heard, "closest": match, "score": score, "kind": "email"})
    for heard in p.phones:
        match, score = best(heard, phones, phone_score)
        if score >= THRESHOLD:
            out["phone"] = "+1" + match
            out.setdefault("matched", []).append({"heard": heard, "used": match, "score": score})
            break
        out["ask"].append({"heard": heard, "closest": match, "score": score, "kind": "phone"})
    return out


def _deal_for(house: str) -> str:
    from engine import deal_ledger
    if not house:
        return ""
    num, _, rest = house.partition(" ")
    word = (rest.split() or [""])[0].casefold().strip(".")
    hits = [k for k, d in deal_ledger.doc()["deals"].items()
            if str(d.get("street") or "").split(" ")[0] == num and word and word in str(d.get("street") or "").casefold()]
    return hits[0] if len(hits) == 1 else ""


def process(text: str, now: datetime, *, known: tuple[set[str], set[str]] | None = None, live: bool = True,
            mail: bool = True) -> dict[str, Any]:
    from engine import deal_ledger, desk_alerts, desk_state
    p = parse(text)
    emails, phones = known if known is not None else known_contacts(now, live=live)
    out = resolve(p, emails, phones)
    key = _deal_for(p.house)
    out["deal"] = key
    if key:
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            d = doc["deals"][key]
            if out["email"] and not d.get("agent_email"):
                d["agent_email"] = out["email"]
            if out["phone"] and not d.get("agent_phone"):
                d["agent_phone"] = out["phone"]
            if out["agent"] and not d.get("agent_name"):
                d["agent_name"] = out["agent"]
            d.setdefault("call_notes", []).append({"at": now.isoformat(), "price": p.price, "agent": out["agent"]})
    if mail and (out["ask"] or not key):
        lines = [f"House: {p.house or 'not heard'}" + ("" if key else " (no unique deal matched)"),
                 f"Price: ${p.price:,}" if p.price else "Price: not heard", f"Agent: {p.agent or 'not heard'}"]
        lines += [f"Used {m['used']} for what sounded like {m['heard']} (match {m['score']:.2f})" for m in out.get("matched", [])]
        lines += [f"NEED YOUR CHECK: heard {a['kind']} '{a['heard']}'; closest on file '{a['closest'] or 'none'}' (match {a['score']:.2f}, "
                  f"under {THRESHOLD}). Reply with the right one." for a in out["ask"]]
        try:
            desk_alerts.emit("CALL-LOG", p.house or "call", "\n".join(lines))
        except Exception:                                      # noqa: BLE001
            pass
    return out


# -- the [CALL] e-mails -----------------------------------------------------------------------------------------------------------------------
def _cursor_path():
    from engine import desk_state
    return desk_state.directory() / "call_transcripts.json"


def fetch_call_mail(now: datetime, after_uid: int) -> list[tuple[int, str]]:
    """(uid, body) of "[CALL]" mail in the primary INBOX after `after_uid`, read-only (BODY.PEEK)."""
    import email
    from email import policy
    from engine.auto_negotiator import _na
    na = _na()
    imap, _who = na.imap_connect()
    try:
        imap.select("INBOX", readonly=True)
        typ, data = imap.uid("SEARCH", None, f"UID {after_uid + 1}:*", 'SUBJECT "[CALL]"')
        out = []
        for uid in (data[0].split() if typ == "OK" and data and data[0] else []):
            if int(uid) <= after_uid:
                continue
            typ, raw = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ != "OK" or not raw or not isinstance(raw[0], tuple):
                continue
            msg = email.message_from_bytes(raw[0][1], policy=policy.default)
            if not SUBJECT.match(str(msg["Subject"] or "")):
                continue
            part = msg.get_body(preferencelist=("plain",))
            out.append((int(uid), (str(msg["Subject"]) + "\n" + (part.get_content() if part else ""))[:20_000]))
        return out
    finally:
        try:
            imap.logout()
        except Exception:                                      # noqa: BLE001
            pass


FETCH = fetch_call_mail                                        # tests replace it


def tick(now: datetime, *, dry: bool = False) -> dict[str, int]:
    from engine import desk_state
    st = desk_state.read(_cursor_path(), {"uid": 0})
    try:
        rows = FETCH(now, int(st.get("uid") or 0))
    except Exception:                                          # noqa: BLE001 - next cycle tries again
        return {"call_mail_error": 1}
    done = 0
    for uid, body in rows:
        if not dry:
            process(body, now)
            st["uid"] = max(int(st.get("uid") or 0), uid)       # the cursor moves only after the call is handled
            desk_state.atomic(_cursor_path(), json.dumps(st))
        done += 1
    return {"calls_logged": done}


RUNNER_HOOKS = {"call_transcripts": tick, "call_transcripts_night": tick}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read a call transcript; match its contacts to what we already know")
    ap.add_argument("--file", required=True)
    ap.add_argument("--offline", action="store_true", help="the ledger and queues only (no Gmail)")
    a = ap.parse_args(argv)
    res = process(Path(a.file).read_text(encoding="utf-8"), datetime.now(timezone.utc), live=not a.offline)
    print(json.dumps({k: v for k, v in res.items()}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
