#!/usr/bin/env python3
"""Standalone, Mac-local national cold sender + reply / bounce poller (operator pivot 2026-11-20).

Zero GitHub Actions, zero cloud desk, zero NJ database: it needs only the Mac's `.env` (SMTP_USER / SMTP_APP_PASSWORD),
`core/mail.py`, `engine/cold_guard.py` and `engine/human_copy.py`. Everything it learns it keeps in git-ignored files under
`data/overnight_drops/`:

  national_send_queue.json   the ranked queue (built from SEND_WAVE4_AUDITED.md by `--build-queue`, or kept by hand)
  national_send_state.json   every send (written BEFORE the SMTP call as "sending", then "sent"), bounces, pauses, poll cursor
  chat3_send_log.json        the operator's send log; this script appends each send after SMTP accepts it (atomic rename)

Rules (all enforced in code, `tests/test_national_autopilot.py`):
  * Touch 1 only: a price-free availability / condition opener. A body with a price, a contract term, an assignment word,
    a lint problem (`human_copy.lint`) or no CAN-SPAM footer is refused, never sent.
  * 25 cold sends per rolling 24 h (week-1 warm-up of the personal Gmail; operator steps it to 35-40 after the first 50 sends stay under 2% bounces) (this script's own + the operator's log), NO New Jersey cold sends, window 8:30 AM - 6:30 PM
    Eastern every day, central-time states not before 9:30 AM ET, mountain 10:30, pacific 11:30 (8:30 local).
  * 8-12 minutes (random) between sends and never within 4 minutes of ANY message in Gmail Sent (a manual / warm send counts).
  * Duplicate guard: Gmail Sent is read first (read-only); an address or a normalized street already written to is skipped. If
    Gmail can't be read the tick sends nothing.
  * Per recipient, before every send: live DNS MX check, no role inbox / AOL / retired domain / lead-router relay
    (`cold_guard.risky_address`), nothing on the bounced or do-not-contact lists.
  * Auto-pause: Google's own 5.7.1 / 4.7.28 / 5.7.28 / 5.4.5 (an SMTP error or a bounce) pauses 7 days; more than 4% hard bounces
    over 20+ of THIS script's sends in 7 days, or 3 hard bounces in 24 h, pauses until `--resume`.
  * `--daemon`: every 5 minutes 8 AM - 9 PM ET read the INBOX read-only (BODY.PEEK) for replies to any sent national deal and
    for bounce notices, record bounces, and mail the operator "[DEAL-REPLY] <street>" for each new reply.

Two tracks, one clock, one cap (2026-11-21): Track 2 = high-spread deals (`national_send_queue.json`, every day) and Track 1 =
co-principal partner outreach (`partner_outreach_queue.json`, Monday-Saturday). Up to 8 of the 25 daily slots are reserved for
partners and 17 for deals; when one queue has nothing left that can ever go (empty, held, refused) the other takes all 25. Both go
through the same guards (live MX, Gmail Sent duplicates, 8-12 minute gaps, bounce brake) and the same poller: a reply to a deal
mails "[DEAL-REPLY] <street>", a reply to a partner note mails "[PARTNER-REPLY] <name>".

Watchdog: 8:00 AM ET `--health-check` (free disk under 3 GB trims rotated logs and old scratch files, never *.md / *.json / *.pdf or
signed packets; "[AUTOPILOT-WARN]" when the disk stays low or a queue holds fewer than 10 unsent items) and a 6:35 PM ET
"[AUTOPILOT-DAILY]" digest (partner sends, deal sends, bounces, replies, queue left, free disk).

Commands:  --build-queue [--skip TEXT]... [--alt TEXT]...   --dry-run [--now ISO]   --once   --daemon [--start-at ISO]
           --status   --resume   --dnc EMAIL   --hold TEXT / --release TEXT   --health-check   --daily-digest
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import email
import email.policy
import email.utils
import fcntl
import imaplib
import json
import os
import random
import re
import shutil
import smtplib
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import mail                                      # noqa: E402  (the Mac's Gmail helpers)
from engine import cold_guard                              # noqa: E402  (risky_address, dead_domain, block codes)
from engine import human_copy as hc                        # noqa: E402  (copy linter)

ET = ZoneInfo("America/New_York")
DROPS = Path(os.environ.get("NATIONAL_AUTOPILOT_DROPS") or ROOT / "data" / "overnight_drops")   # tests point this at a scratch folder
QUEUE_PATH = DROPS / "national_send_queue.json"
STATE_PATH = DROPS / "national_send_state.json"
LOG_PATH = DROPS / "chat3_send_log.json"
WAVE_DOC = DROPS / "SEND_WAVE4_AUDITED.md"
DNC_PATH = DROPS / "do_not_contact.json"
LOCK_PATH = DROPS / ".national_autopilot.lock"
PARTNER_QUEUE_PATH = DROPS / "partner_outreach_queue.json"         # Track 1: co-principal partner outreach
LOGS_DIR = Path(os.environ.get("NATIONAL_AUTOPILOT_LOGS") or ROOT / "logs")

# -- tunables (the operator's numbers) ---------------------------------------------------------------------------------------
DAILY_CAP = 25                          # cold national sends per rolling 24 h (was 45 until 2026-11-21: week-1 warm-up)
WINDOW_START = (8, 30)                  # ET, every day
WINDOW_END = (18, 30)
GAP_SECONDS = (480, 720)                # 8-12 minutes between this script's sends
MANUAL_GAP_SECONDS = 240                # never within 4 minutes of ANY message in Gmail Sent
POLL_EVERY = timedelta(minutes=5)
POLL_START = (8, 0)
POLL_END = (21, 0)
MIN_SENDS_FOR_RATE = 20
BOUNCE_RATE_LIMIT = 0.04                # more than 4% hard bounces over 20+ sends
EARLY_BRAKE = 3                         # or this many hard bounces inside 24 h
BLOCK_PAUSE_DAYS = 7
MAX_ATTEMPTS = 3
MIN_FREE_BYTES = 300 * 1024 * 1024      # ENOSPC guard: refuse to send / write below 300 MB free
NEVER_NJ = {"NJ"}
# earliest ET (hour, minute) for a recipient's state: 8:30 AM local
CENTRAL = {"TX", "OK", "IL", "MO", "AR", "LA", "MS", "AL", "WI", "MN", "IA", "KS", "NE", "SD", "ND", "TN"}
MOUNTAIN = {"CO", "NM", "UT", "WY", "MT", "ID", "AZ"}
PACIFIC = {"CA", "WA", "OR", "NV"}
SELF_TAG = "[DEAL-REPLY]"
PARTNER_TAG = "[PARTNER-REPLY]"
WARN_TAG = "[AUTOPILOT-WARN]"
DAILY_TAG = "[AUTOPILOT-DAILY]"
PARTNER_RESERVE = 8                     # of DAILY_CAP: Track 1 gets up to this many while Track 2 has deals left to send
PARTNER_DAYS_OFF = {6}                  # Sunday (datetime.weekday()): partner notes go Monday-Saturday
OVERFLOW_AFTER = (16, 30)               # from here a track with nothing sendable right now no longer holds back the other
HEALTH_AT = (8, 0)                      # the daemon runs the health check once a day from here (until the window closes)
DIGEST_AT = (18, 35)                    # ... and mails the daily digest from here (until 11:30 PM)
DIGEST_UNTIL = (23, 30)
LOW_DISK_BYTES = 3 * 1024 ** 3          # under 3 GB free: trim, then warn if it stays under
STUCK_AFTER = 3                         # consecutive failed cycles before the daemon mails "[AUTOPILOT-WARN] sender is stuck"
LOW_QUEUE = 10                          # a queue under this many unsent items = "time to refill"
SCRATCH_DAYS = 7
# never trimmed, whatever their age: the operator's documents and data (and anything under a signed / packet folder)
PROTECTED_SUFFIXES = {".md", ".json", ".pdf", ".docx", ".doc", ".xlsx", ".csv"}
PROTECTED_WORDS = ("signed", "packet")


# -- small utilities -------------------------------------------------------------------------------------------------------
def now_et() -> datetime:
    return datetime.now(ET)


def utc_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_et(text: str) -> datetime:
    """An ISO time typed by the operator (naive = Eastern)."""
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo else dt.replace(tzinfo=ET)


def log(msg: str) -> None:
    line = f"{datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S')} ET  {mail.redact(msg)}"
    print(line, flush=True)


def atomic_write_json(path: Path, data: Any) -> None:
    """Write a JSON file so a crash never leaves it half-written: temp file in the same folder, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def disk_ok(path: Path = DROPS) -> bool:
    try:
        probe = path if path.exists() else path.parent
        return shutil.disk_usage(probe).free >= MIN_FREE_BYTES
    except OSError:
        return True


# -- street normalisation ----------------------------------------------------------------------------------------------------
_SUFFIX = {"street": "st", "avenue": "ave", "road": "rd", "drive": "dr", "boulevard": "blvd", "lane": "ln", "court": "ct",
           "place": "pl", "terrace": "ter", "trail": "tr", "circle": "cir", "highway": "hwy", "parkway": "pkwy",
           "north": "n", "south": "s", "east": "e", "west": "w", "northeast": "ne", "northwest": "nw", "southeast": "se",
           "southwest": "sw"}


def normalize_street(text: str | None) -> str:
    """"7603 Cabot Street" / "7603 cabot st." -> "7603 cabot st" (lower case, abbreviated, no punctuation)."""
    toks = re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).split()
    return " ".join(_SUFFIX.get(t, t) for t in toks)


def street_in(text: str | None, street_key: str) -> bool:
    """Does `text` (a subject, say) name this normalized street? Whole-word match on the normalized forms."""
    return bool(street_key) and re.search(rf"(?<![a-z0-9]){re.escape(street_key)}(?![a-z0-9])", normalize_street(text)) is not None


def street_of_subject(subject: str | None) -> str:
    """A readable street from one of our subjects ("Re: 1701 N 12th St ($54,000 offer)" -> "1701 N 12th St")."""
    s = re.sub(r"^(?:re|fwd?):\s*", "", (subject or "").strip(), flags=re.I)
    s = re.split(r"[(,]| - ", s)[0].strip()
    return s or (subject or "")


# -- the wave document -> queue ----------------------------------------------------------------------------------------------
_HEADER = re.compile(r"^###\s+(A?\d+)\.\s+(.+?),\s*([^,]+?),\s*([A-Z]{2})\s+(\d{5})\s*$", re.M)
_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _money(pattern: str, text: str) -> float | None:
    m = re.search(pattern, text)
    return float(m.group(1).replace(",", "")) if m else None


def parse_wave_doc(text: str) -> list[dict[str, Any]]:
    """Every `### N. street, City, ST ZIP` block of a wave document -> a queue item (street, to, subject, body, audit numbers).
    Alternates are `### A1. ...` blocks (item["alternate"] is True)."""
    heads = list(_HEADER.finditer(text))
    items: list[dict[str, Any]] = []
    for i, m in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
        nxt = re.search(r"^## ", text[m.end():end], re.M)
        block = text[m.end():m.end() + nxt.start()] if nxt else text[m.end():end]
        to_line = re.search(r"\*\*To:\*\*\s*(.+)", block)
        to = _EMAIL.search(to_line.group(1)) if to_line else None
        subj = re.search(r"\*\*Subject:\*\*\s*(.+)", block)
        body = re.search(r"```[^\n]*\n(.*?)```", block, re.S)
        ask = _money(r"\bask\s+\$([\d,]+)", block)
        cbm = _money(r"cash-buyer max\s+\$([\d,]+)", block)
        chk = _money(r"70%-rule check\s+\$([\d,]+)", block)
        street = m.group(2).strip()
        items.append({
            "id": m.group(1), "alternate": m.group(1).startswith("A"), "street": street,
            "city": m.group(3).strip(), "state": m.group(4), "zip": m.group(5),
            "to": to.group(0).lower() if to else "", "subject": (subj.group(1).strip() if subj else street),
            "body": body.group(1).strip("\n") if body else "",
            "ask": ask, "cash_buyer_max": cbm, "check70": chk,
        })
    return items


def finish_item(it: dict[str, Any]) -> dict[str, Any]:
    ask, cbm, chk = it.get("ask"), it.get("cash_buyer_max"), it.get("check70")
    it["clears_70_rule"] = bool(ask is not None and chk is not None and chk >= ask)
    it["fee_at_ask"] = round(cbm - ask, 2) if (ask is not None and cbm is not None) else None
    it["street_key"] = normalize_street(it.get("street"))
    return it


def rank_items(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Likelihood first: items that clear the 70% rule, then the larger cash-buyer spread (max - ask), then the lower ask."""
    return sorted(items, key=lambda it: (not it.get("clears_70_rule"), -(it.get("fee_at_ask") if it.get("fee_at_ask") is not None
                                                                        else float("-inf")), it.get("ask") or 0, it.get("id", "")))


def build_queue(doc_text: str, skip: Iterable[str] = (), alternates: Iterable[str] = ()) -> dict[str, Any]:
    items = [finish_item(i) for i in parse_wave_doc(doc_text)]
    return {"generated_at": utc_iso(), "source": WAVE_DOC.name, "skip": list(skip), "use_alternates": list(alternates),
            "items": items}


def _matches(item: dict[str, Any], needles: Iterable[str]) -> bool:
    """An id matches exactly ("W5-1" never catches W5-10); anything else is a substring of the street or the address."""
    ident = str(item.get("id", "")).lower()
    hay = f"{item.get('street', '')} {item.get('to', '')}".lower()
    return any(n.lower() == ident or n.lower() in hay for n in needles if n)


def load_queue(queue_path: Path = QUEUE_PATH, doc_path: Path = WAVE_DOC) -> list[dict[str, Any]]:
    """The queue file's items plus every deal of the wave document the file doesn't have yet (auto-import), minus the skip list,
    minus alternates nobody asked for, in rank order. One item per recipient address and per street."""
    q = read_json(queue_path, {}) or {}
    skip, alts = list(q.get("skip") or []), list(q.get("use_alternates") or [])
    hold = list(q.get("hold") or [])                        # kept in the queue, never sent until released (`--release`)
    items = [finish_item(dict(i)) for i in (q.get("items") or [])]
    try:
        doc = [finish_item(i) for i in parse_wave_doc(doc_path.read_text(encoding="utf-8"))]
    except OSError:
        doc = []
    seen_to = {i["to"] for i in items if i.get("to")}
    seen_st = {i["street_key"] for i in items}
    for it in doc:
        if it["to"] in seen_to or it["street_key"] in seen_st:
            continue
        items.append(it)
    out: list[dict[str, Any]] = []
    to_seen: set[str] = set()
    st_seen: set[str] = set()
    for it in items:
        if _matches(it, skip):
            continue
        if it.get("alternate") and not _matches(it, alts):
            continue
        if it["to"] in to_seen or it["street_key"] in st_seen:
            continue
        to_seen.add(it["to"])
        st_seen.add(it["street_key"])
        it["held"] = _matches(it, hold)
        out.append(it)
    return rank_items(out)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:40]


def partner_file(path: Path | None = None) -> dict[str, Any]:
    """The partner file as {"items", "skip", "hold"}: the file may be that object or just a bare JSON list of items (Claude #2 writes the
    list form; 2026-11-22 a list crashed every tick for 16 hours because only the object form was read)."""
    raw = read_json(path or PARTNER_QUEUE_PATH, {})
    if isinstance(raw, list):
        return {"items": raw, "skip": [], "hold": []}
    if not isinstance(raw, dict):
        return {"items": [], "skip": [], "hold": []}
    return {**raw, "items": raw.get("items") if isinstance(raw.get("items"), list) else []}


def load_partner_queue(path: Path | None = None) -> list[dict[str, Any]]:
    """Track 1: the partner outreach file ({"items": [{"to", "subject", "body", optional "id", "name", "company", "state",
    "priority"}], "skip": [...], "hold": [...]}). File order = send order (a lower "priority" number first); one item per address.
    A missing or empty file is simply no partner track (all 25 slots go to deals)."""
    q = partner_file(path)
    skip, hold = list(q.get("skip") or []), list(q.get("hold") or [])
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for n, raw in enumerate(q.get("items") or []):
        if not isinstance(raw, dict):
            continue
        it = dict(raw)
        to = str(it.get("to") or "").strip().lower()
        if not to or to in seen:
            continue
        it["to"] = to
        it["id"] = str(it.get("id") or f"P-{_slug(to)}")
        it["track"] = "partner"
        it["street"] = str(it.get("name") or it.get("company") or to)          # the label in logs and alerts
        it.setdefault("agent_name", it.get("contact_name"))
        it["street_key"] = f"partner-{_slug(it['id'])}"                          # never matches a deal street
        it["state"] = str(it.get("state") or "").upper()
        it["clears_70_rule"], it["fee_at_ask"] = False, None
        it["_order"] = (float(it.get("priority", 100)), n)
        if _matches(it, skip):
            continue
        seen.add(to)
        it["held"] = _matches(it, hold)
        out.append(it)
    return sorted(out, key=lambda i: i["_order"])


# -- state --------------------------------------------------------------------------------------------------------------------
def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    st = read_json(path, {}) or {}
    st.setdefault("version", 1)
    for key, default in (("sends", []), ("bounced", {}), ("do_not_contact", []), ("paused", None), ("next_send_after", None),
                         ("attempts", {}), ("skipped", {}), ("idle_check_after", None), ("replies_seen", {}), ("poll", {}), ("bounce_events", []),
                         ("notified_pause", None), ("reply_events", []), ("health", {}), ("digest", {})):
        st.setdefault(key, default)
    return st


def save_state(st: dict[str, Any], path: Path = STATE_PATH) -> None:
    atomic_write_json(path, st)


def load_dnc() -> set[str]:
    raw = read_json(DNC_PATH, [])
    return {str(x).strip().lower() for x in (raw if isinstance(raw, list) else raw.get("emails", []))}


def log_sends(log_path: Path = LOG_PATH) -> list[dict[str, Any]]:
    raw = read_json(log_path, {})
    return list(raw.get("sends") or []) if isinstance(raw, dict) else []


def _is_sent_status(status: str) -> bool:
    return status in ("sent", "sent_by_other")


def all_sends(st: dict[str, Any], log_path: Path = LOG_PATH) -> list[dict[str, Any]]:
    """Every send we know of: this script's state + the operator's log (parsed timestamps, deduped by recipient + time)."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for rec in list(st.get("sends") or []) + log_sends(log_path):
        ts = parse_iso(rec.get("timestamp") or rec.get("ts"))
        key = ((rec.get("to") or "").lower(), (rec.get("subject") or "")[:60] + str(ts))
        if ts is None or key in seen:
            continue
        seen.add(key)
        out.append({**rec, "_ts": ts})
    return sorted(out, key=lambda r: r["_ts"])


WARM_WAVES = {"warm", "reply", "thread", "live", "followup"}


def is_warm(rec: dict[str, Any]) -> bool:
    """A reply or a live negotiation, never a cold first touch: a "Re:" / "Fwd:" subject, a warm wave / kind tag, or a `warm` flag.
    Warm sends never use a cold slot against DAILY_CAP, so live deals can't starve cold outreach (and the reverse)."""
    subject = str(rec.get("subject") or "").lstrip().lower()
    return (subject.startswith(("re:", "fwd:", "fw:")) or str(rec.get("wave") or "").lower() in WARM_WAVES
            or str(rec.get("kind") or "").lower() in WARM_WAVES or bool(rec.get("warm")))


def is_partner(rec: dict[str, Any]) -> bool:
    return rec.get("track") == "partner" or rec.get("wave") == "partner"


def sent_in_last(st: dict[str, Any], now: datetime, hours: float = 24.0, log_path: Path = LOG_PATH, track: str | None = None) -> int:
    """Cold sends in the rolling window: this script's + the operator's log, accepted by SMTP (the "sending" intent rows and
    bounced / failed ones are separate: a bounced message was still sent and still counts). `track` "partner" counts only Track 1
    notes, "deal" everything else (the operator's own cold sends are deals), None both."""
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    n = 0
    for r in all_sends(st, log_path):
        status = str(r.get("status") or "")
        if r["_ts"] >= since and (_is_sent_status(status) or status.startswith("bounced")) and not is_warm(r):
            if track is None or (track == "partner") == is_partner(r):
                n += 1
    return n


def known_recipients(st: dict[str, Any], queue: list[dict[str, Any]], log_path: Path = LOG_PATH) -> dict[str, dict[str, Any]]:
    """address -> {"subject", "street", "ts"} of everyone we ever sent a national deal e-mail to (the reply poller's address book)."""
    book: dict[str, dict[str, Any]] = {}
    for r in all_sends(st, log_path):
        to = (r.get("to") or "").lower()
        if to and (_is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced")):
            book[to] = {"subject": r.get("subject") or "", "street": r.get("street") or street_of_subject(r.get("subject")),
                        "ts": r.get("timestamp") or r.get("ts") or "", "track": "partner" if is_partner(r) else "deal"}
    return book


# -- Gmail: Sent index (read-only) ---------------------------------------------------------------------------------------------
@dataclass
class SentIndex:
    to: set[str] = field(default_factory=set)
    subjects: list[str] = field(default_factory=list)          # normalized
    latest: datetime | None = None                              # newest message in Sent (any sender, any kind)
    ids: set[str] = field(default_factory=set)                  # Message-IDs in Sent
    count_24h_external: int = 0


def imap_connect() -> tuple[imaplib.IMAP4_SSL, str]:
    from core.config import load_dotenv
    load_dotenv()
    user, password = mail.primary_credentials()
    if not user or not password:
        raise RuntimeError("SMTP_USER / SMTP_APP_PASSWORD are not set in .env")
    conn = imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=mail.ssl_context(), timeout=60)
    conn.login(user, password)
    return conn, user


def _sent_folder(conn: imaplib.IMAP4_SSL) -> str:
    typ, data = conn.list()
    for raw in data or []:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<flags>[^)]*)\)\s+"?(?P<sep>[^"\s]+)"?\s+(?P<name>.+)$', line)
        if m and "\\Sent" in m.group("flags"):
            return m.group("name").strip().strip('"')
    return "[Gmail]/Sent Mail"


def _header_message(blob: bytes) -> email.message.Message:
    return email.message_from_bytes(blob, policy=email.policy.default)


def _fetch_headers(conn: imaplib.IMAP4_SSL, ids: list[bytes], fields: str, uid: bool = False) -> list[tuple[bytes, email.message.Message]]:
    out: list[tuple[bytes, email.message.Message]] = []
    for i in range(0, len(ids), 100):
        chunk = b",".join(ids[i:i + 100]).decode()
        typ, data = (conn.uid("fetch", chunk, f"(UID BODY.PEEK[HEADER.FIELDS ({fields})])") if uid
                     else conn.fetch(chunk, f"(BODY.PEEK[HEADER.FIELDS ({fields})])"))
        if typ != "OK":
            continue
        for part in data or []:
            if isinstance(part, tuple) and len(part) >= 2:
                meta = part[0].decode("utf-8", "replace") if isinstance(part[0], bytes) else str(part[0])
                m = re.search(r"UID (\d+)", meta)
                out.append((m.group(1).encode() if m else b"", _header_message(part[1])))
    return out


def read_sent_index(days: int = 45, now: datetime | None = None) -> SentIndex:
    """Gmail Sent, headers only, BODY.PEEK, read-only: everyone and every subject we already wrote, and when we last sent."""
    now = now or datetime.now(timezone.utc)
    idx = SentIndex()
    conn, user = imap_connect()
    try:
        typ, _ = conn.select(f'"{_sent_folder(conn)}"', readonly=True)
        if typ != "OK":
            raise RuntimeError("could not open the Gmail Sent folder")
        since = (now - timedelta(days=days)).strftime("%d-%b-%Y")
        typ, data = conn.search(None, "SINCE", since)
        ids = (data[0].split() if typ == "OK" and data and data[0] else [])
        day_ago = now - timedelta(hours=24)
        for _uid, msg in _fetch_headers(conn, ids, "TO CC BCC SUBJECT DATE MESSAGE-ID"):
            try:
                when = email.utils.parsedate_to_datetime(str(msg.get("Date") or ""))
                when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                when = None
            # only the headers that exist: Python 3.12+ `getaddresses` (strict) returns NOTHING for the whole list when any
            # element is empty, which silently emptied this index on 2026-11-20 (6 of 509 recipients found)
            raw_to = [str(msg.get(h)) for h in ("To", "Cc", "Bcc") if msg.get(h)]
            addrs = {a.lower() for _n, a in email.utils.getaddresses(raw_to) if a}
            idx.to |= addrs
            idx.subjects.append(normalize_street(str(msg.get("Subject") or "")))
            mid = str(msg.get("Message-ID") or "").strip()
            if mid:
                idx.ids.add(mid)
            if when:
                if idx.latest is None or when > idx.latest:
                    idx.latest = when
                if when >= day_ago and any(a != user.lower() for a in addrs):
                    idx.count_24h_external += 1
    finally:
        with contextlib.suppress(Exception):
            conn.logout()
    return idx


def sent_has_message_id(message_id: str) -> bool:
    """After a connection drop mid-send: did Gmail keep the message? (read-only HEADER search of Sent)"""
    conn, _ = imap_connect()
    try:
        conn.select(f'"{_sent_folder(conn)}"', readonly=True)
        typ, data = conn.search(None, "HEADER", "Message-ID", message_id.strip("<>"))
        return typ == "OK" and bool(data and data[0].split())
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


# -- SMTP -----------------------------------------------------------------------------------------------------------------------
def build_message(to: str, subject: str, body: str, *, cold: bool = True, in_reply_to: str | None = None) -> tuple[Any, str]:
    from email.message import EmailMessage
    user, _pw = mail.primary_credentials()
    op = hc.operator()
    msg = EmailMessage()
    msg["From"] = mail.format_address(op.get("name"), user)
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = email.utils.format_datetime(datetime.now(timezone.utc))
    mid = email.utils.make_msgid(domain=(user.rpartition("@")[2] or "gmail.com"))
    msg["Message-ID"] = mid
    if cold:
        msg["List-Unsubscribe"] = f"<mailto:{user}?subject=no%20more>"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    msg.set_content(body)
    return msg, mid


def send_smtp(msg: Any) -> None:
    from core.config import load_dotenv
    load_dotenv()
    user, password = mail.primary_credentials()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=mail.ssl_context(), timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


# -- the per-item guards ----------------------------------------------------------------------------------------------------------
_PRICE = re.compile(r"\$\s?\d|\b\d{1,3},\d{3}\b|\b\d{2,3}\s?[kK]\b|\bper (?:month|sq)", re.I)
_TERMS = re.compile(r"\b(?:my offer|cash offer|offer of|assign\w*|earnest|deposit|closing costs?|purchase price|price of)\b", re.I)
_FOOTER_ADDRESS = re.compile(r"\b[A-Z]{2}\s+\d{5}\b")
_OPT_OUT = re.compile(r"\bno more\b", re.I)


def copy_problems(body: str) -> list[str]:
    """Why this body may not go out as an automated Touch 1 (empty = fine): price / contract terms, lint, CAN-SPAM footer."""
    problems: list[str] = []
    if not body.strip():
        problems.append("empty body")
        return problems
    if _PRICE.search(body):
        problems.append("a price or number that looks like one")
    if _TERMS.search(body):
        problems.append("contract / offer wording (Touch 1 is price-free)")
    problems.extend(hc.lint(body))
    if not _FOOTER_ADDRESS.search(body):
        problems.append("no postal address in the footer (CAN-SPAM)")
    if not _OPT_OUT.search(body):
        problems.append('no "no more" opt-out line')
    return problems


_STREET_ADDR = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9'.-]+\s+){1,3}"
                         r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|Ct|Court|Pl|Place|Way|Ter|Terrace|Cir|Circle|Hwy|Pkwy)\b\.?")


def partner_copy_problems(body: str, company: str = "") -> list[str]:
    """Track 1 notes: lint, the CAN-SPAM footer and the "no more" line like every cold note, no property street address (the exact
    address waits for the non-circumvention agreement) and no assignment wording; a rounded price band is fine."""
    problems: list[str] = []
    if not body.strip():
        return ["empty body"]
    if re.search(r"\bassign\w*", body, re.I):
        problems.append("assignment wording (partners buy directly)")
    above_footer = "\n".join(ln for ln in body.splitlines() if not _FOOTER_ADDRESS.search(ln))
    if _STREET_ADDR.search(above_footer):
        problems.append("a street address (held until the partner agrees not to go around us)")
    # a proper noun is not a stock phrase: "Synergy Group Properties" must not trip the linter's "synergy"
    problems.extend(hc.lint(body.replace(company, "COMPANY") if company.strip() else body))
    if not _FOOTER_ADDRESS.search(body):
        problems.append("no postal address in the footer (CAN-SPAM)")
    if not _OPT_OUT.search(body):
        problems.append('no "no more" opt-out line')
    return problems


def earliest_et(item: dict[str, Any], day: datetime) -> datetime:
    """The first moment (Eastern) this item may go out on `day`: the window start, or 8:30 AM in the recipient's time zone."""
    st = (item.get("state") or "").upper()
    h, mnt = WINDOW_START
    if st in CENTRAL:
        h, mnt = 9, 30
    elif st in MOUNTAIN:
        h, mnt = 10, 30
    elif st in PACIFIC:
        h, mnt = 11, 30
    return day.astimezone(ET).replace(hour=h, minute=mnt, second=0, microsecond=0)


def window_open(now: datetime) -> bool:
    n = now.astimezone(ET)
    start = n.replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0)
    end = n.replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    return start <= n < end


def next_window_start(now: datetime) -> datetime:
    n = now.astimezone(ET)
    start = n.replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0)
    if n < start:
        return start
    end = n.replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    return start if start <= n < end else start + timedelta(days=1)


@dataclass
class Context:
    st: dict[str, Any]
    sent: SentIndex
    log_path: Path = LOG_PATH
    check_dns: bool = True
    emails: set[str] = field(default_factory=set)               # addresses already written to (state + log + Gmail Sent)
    bounced: set[str] = field(default_factory=set)
    dnc: set[str] = field(default_factory=set)

    @classmethod
    def build(cls, st: dict[str, Any], sent: SentIndex, log_path: Path = LOG_PATH, check_dns: bool = True) -> "Context":
        emails = {s.lower() for s in sent.to}
        bounced = {e.lower() for e in (st.get("bounced") or {})}
        for rec in all_sends(st, log_path):
            to = (rec.get("to") or "").lower()
            if to:
                emails.add(to)
            if str(rec.get("status") or "").startswith("bounced") and to:
                bounced.add(to)
        dnc = {e.lower() for e in (st.get("do_not_contact") or [])} | load_dnc()
        return cls(st=st, sent=sent, log_path=log_path, check_dns=check_dns, emails=emails, bounced=bounced, dnc=dnc)

    def street_seen(self, item: dict[str, Any]) -> bool:
        key = item.get("street_key") or normalize_street(item.get("street"))
        if any(key and re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", s) for s in self.sent.subjects):
            return True
        return any(street_in(rec.get("subject"), key) or street_in(rec.get("street"), key)
                   for rec in all_sends(self.st, self.log_path)
                   if _is_sent_status(str(rec.get("status") or "")) or str(rec.get("status") or "").startswith("bounced"))


def refusal(item: dict[str, Any], ctx: Context, now: datetime) -> tuple[str, str] | None:
    """(kind, reason) when this item can't go now, else None. kind "permanent" = never (recorded as skipped), "hold" = later."""
    to = (item.get("to") or "").strip().lower()
    state = (item.get("state") or "").upper()
    if not to or "@" not in to:
        return "permanent", "no recipient address"
    if item.get("held"):
        return "hold", "held by the operator (--release to let it go)"
    partner = item.get("track") == "partner"
    if state in NEVER_NJ and not partner:
        return "permanent", "New Jersey cold sends are off"
    if to in ctx.dnc:
        return "permanent", "on the do-not-contact list"
    if to in ctx.bounced:
        return "permanent", "that address already bounced"
    if to in ctx.emails or ctx.street_seen(item):
        return "permanent", "already written to (address or street found in sent mail)"
    why = cold_guard.risky_address(to)
    if why:
        return "permanent", why
    problems = (partner_copy_problems(item.get("body") or "", str(item.get("company") or "")) if partner
                else copy_problems(item.get("body") or ""))
    if problems:
        return "permanent", "copy: " + "; ".join(problems[:3])
    if now.astimezone(ET) < earliest_et(item, now):
        return "hold", f"{state or 'this state'} recipients wait until {earliest_et(item, now).strftime('%-I:%M %p')} ET"
    if ctx.check_dns:
        dead = cold_guard.dead_domain(to)
        if dead:
            return "permanent", f"DNS: {dead}"
    return None


# -- pause rules --------------------------------------------------------------------------------------------------------------------
def pause_active(st: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    p = st.get("paused")
    if not p:
        return None
    until = parse_iso(p.get("until"))
    if until is None:                                          # manual pause: stays until --resume
        return p
    return p if now.astimezone(timezone.utc) < until else None


def set_pause(st: dict[str, Any], why: str, now: datetime, days: float | None) -> None:
    until = utc_iso(now + timedelta(days=days)) if days else None
    cur = st.get("paused") or {}
    if cur and cur.get("until") and until and str(cur["until"]) > until:
        return
    st["paused"] = {"until": until, "why": why[:140], "set": utc_iso(now)}


def own_sends(st: dict[str, Any], now: datetime, hours: float) -> list[dict[str, Any]]:
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    out = []
    for rec in st.get("sends") or []:
        ts = parse_iso(rec.get("timestamp"))
        if ts and ts >= since and (_is_sent_status(str(rec.get("status"))) or str(rec.get("status", "")).startswith("bounced")):
            out.append(rec)
    return out


def hard_bounces_in(st: dict[str, Any], now: datetime, hours: float) -> int:
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    return len({ev["email"] for ev in st.get("bounce_events") or []
                if ev.get("kind") == "hard" and (parse_iso(ev.get("ts")) or since) >= since})


def check_bounce_rules(st: dict[str, Any], now: datetime) -> str | None:
    """Pause rules on hard bounces among THIS script's sends: >4% over 20+ sends in 7 days, or 3 in 24 hours."""
    week = len(own_sends(st, now, 24 * 7))
    hard_week = hard_bounces_in(st, now, 24 * 7)
    if week >= MIN_SENDS_FOR_RATE and hard_week / week > BOUNCE_RATE_LIMIT:
        return f"hard bounces {hard_week}/{week} ({100 * hard_week / week:.1f}%) in 7 days is over {BOUNCE_RATE_LIMIT:.0%}"
    if hard_bounces_in(st, now, 24) >= EARLY_BRAKE:
        return f"{hard_bounces_in(st, now, 24)} hard bounces in 24 hours"
    return None


def record_bounce(st: dict[str, Any], email_addr: str, kind: str, now: datetime, code: str = "") -> None:
    """kind: hard (counts, address dead), block (Google's own: pauses), soft (full inbox / server down: address kept off, not counted)."""
    addr = (email_addr or "").strip().lower()
    if not addr:
        return
    if not any(ev["email"] == addr for ev in st["bounce_events"]):
        st["bounce_events"].append({"email": addr, "kind": kind, "ts": utc_iso(now), "code": code})
    st["bounce_events"] = st["bounce_events"][-300:]
    st["bounced"][addr] = utc_iso(now)
    for rec in st["sends"]:
        if (rec.get("to") or "").lower() == addr and rec.get("status") == "sent":
            rec["status"] = f"bounced_{kind}"
    if kind == "block":
        set_pause(st, f"Google block {code or ''}".strip(), now, BLOCK_PAUSE_DAYS)
    rule = check_bounce_rules(st, now) if kind in ("hard", "block") else None      # a full inbox / dead server never trips the brake
    if rule:
        set_pause(st, rule, now, None)


# -- choosing and sending ------------------------------------------------------------------------------------------------------------
def pick_next(queue: list[dict[str, Any]], ctx: Context, now: datetime,
              skipped: dict[str, str] | None = None) -> tuple[dict[str, Any] | None, list[tuple[dict[str, Any], str, str]]]:
    """The first rank-ordered item that may go now, plus every (item, kind, reason) refusal met on the way."""
    refused: list[tuple[dict[str, Any], str, str]] = []
    for it in queue:
        key = it.get("id") or it["street_key"]
        if (ctx.st.get("attempts") or {}).get(key, 0) >= MAX_ATTEMPTS:
            refused.append((it, "permanent", f"gave up after {MAX_ATTEMPTS} failed attempts"))
            continue
        why = refusal(it, ctx, now)
        if why:
            refused.append((it, why[0], why[1]))
            if why[0] == "permanent" and skipped is not None:
                skipped[key] = why[1]
            continue
        return it, refused
    return None, refused


def live_count(queue: list[dict[str, Any]], ctx: Context, now: datetime) -> int:
    """Items that could still go out some day: not held by the operator, not given up on, not refused for good (already written to,
    bounced, risky, bad copy). A timing hold (Texas before 9:30) still counts. DNS is not asked here: it is a cheap census."""
    cheap = dataclasses.replace(ctx, check_dns=False)
    attempts = ctx.st.get("attempts") or {}
    n = 0
    for it in queue:
        key = it.get("id") or it["street_key"]
        if it.get("held") or attempts.get(key, 0) >= MAX_ATTEMPTS:
            continue
        why = refusal(it, cheap, now)
        if why is None or why[0] == "hold":
            n += 1
    return n


def allocate(*, deal_live: int, partner_live: int, deal_ready: bool, partner_ready: bool, deal_used: int, partner_used: int,
             now: datetime) -> str | None:
    """Which track sends next: "deal", "partner" or None. Partners are reserved up to PARTNER_RESERVE of the 25 slots (Monday-Saturday)
    and deals the rest; a track with nothing left that could ever go gives ALL its slots to the other, and from OVERFLOW_AFTER a
    track with nothing sendable right now no longer holds back the other. The track further behind its share goes first."""
    n = now.astimezone(ET)
    partner_on = partner_live > 0 and n.weekday() not in PARTNER_DAYS_OFF
    deal_on = deal_live > 0
    partner_cap = PARTNER_RESERVE if deal_on else DAILY_CAP
    deal_cap = DAILY_CAP - PARTNER_RESERVE if partner_on else DAILY_CAP
    if (n.hour, n.minute) >= OVERFLOW_AFTER:
        if not (partner_on and partner_ready):
            deal_cap = DAILY_CAP
        if not (deal_on and deal_ready):
            partner_cap = DAILY_CAP
    options: list[tuple[float, int, str]] = []
    if deal_ready and deal_used < deal_cap:
        options.append((deal_used / deal_cap, 0, "deal"))
    if partner_on and partner_ready and partner_used < partner_cap:
        options.append((partner_used / partner_cap, 1, "partner"))
    return min(options)[2] if options else None


def choose(queue: list[dict[str, Any]], partner_queue: list[dict[str, Any]], ctx: Context, now: datetime, *, total_used: int,
           partner_used: int, skipped: dict[str, str] | None = None
           ) -> tuple[str | None, dict[str, Any] | None, list[tuple[dict[str, Any], str, str]]]:
    """(track, item, refusals met) for this moment: each track's first eligible item, then the slot allocation between them."""
    deal_pick, deal_refused = pick_next(queue, ctx, now, skipped)
    partner_pick, partner_refused = pick_next(partner_queue, ctx, now, skipped) if partner_queue else (None, [])
    refused = deal_refused + partner_refused
    if deal_pick is None and partner_pick is None:
        return None, None, refused
    track = allocate(deal_live=live_count(queue, ctx, now), partner_live=live_count(partner_queue, ctx, now),
                     deal_ready=deal_pick is not None, partner_ready=partner_pick is not None,
                     deal_used=max(0, total_used - partner_used), partner_used=partner_used, now=now)
    if track is None:                                           # something could go, but not in its track's share right now
        refused.append(({}, "hold", "each track's share of the 25 slots is used for now (the other has items waiting on their time)"))
    return track, (partner_pick if track == "partner" else deal_pick if track == "deal" else None), refused


def next_gap_seconds(rng: random.Random | None = None) -> float:
    return (rng or random).uniform(*GAP_SECONDS)


def tick_send(now: datetime, *, queue: list[dict[str, Any]] | None = None, st: dict[str, Any] | None = None,
              start_at: datetime | None = None, rng: random.Random | None = None,
              partner_queue: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One send decision. Returns {"action": ..., ...}; sends at most one e-mail. Every refusal is a reason, never a silent skip."""
    now = now.astimezone(ET)
    st = st if st is not None else load_state()
    if start_at and now < start_at.astimezone(ET):
        return {"action": "wait", "why": f"armed to start {start_at.astimezone(ET).strftime('%a %b %-d %-I:%M %p')} ET"}
    p = pause_active(st, now)
    if p:
        return {"action": "paused", "why": p.get("why", "")}
    if not window_open(now):
        return {"action": "wait", "why": f"outside the {WINDOW_START[0]}:{WINDOW_START[1]:02d} AM - 6:30 PM ET window"}
    if not disk_ok():
        return {"action": "wait", "why": "less than 300 MB free on the disk (ENOSPC guard)"}
    nxt = parse_iso(st.get("next_send_after"))
    if nxt and now.astimezone(timezone.utc) < nxt:
        return {"action": "wait", "why": f"gap: next send not before {nxt.astimezone(ET).strftime('%-I:%M:%S %p')} ET"}
    recheck = parse_iso(st.get("idle_check_after"))
    if recheck and now.astimezone(timezone.utc) < recheck:        # Gmail is not logged in to every 20 s while nothing can go
        return {"action": "wait", "why": f"nothing could go at the last look; next look {recheck.astimezone(ET).strftime('%-I:%M %p')} ET"}
    queue = queue if queue is not None else load_queue()
    partner_queue = partner_queue if partner_queue is not None else load_partner_queue()
    try:
        sent = read_sent_index(now=now)
    except Exception as exc:                                    # noqa: BLE001 - fail closed: no Gmail, no send
        st["idle_check_after"] = utc_iso(now + timedelta(minutes=2))
        save_state(st)
        return {"action": "wait", "why": f"Gmail Sent unreadable ({type(exc).__name__}); nothing sent this tick"}
    if sent.latest and (now.astimezone(timezone.utc) - sent.latest).total_seconds() < MANUAL_GAP_SECONDS:
        resume = sent.latest + timedelta(seconds=MANUAL_GAP_SECONDS)
        return {"action": "wait", "why": f"a message left Gmail at {sent.latest.astimezone(ET).strftime('%-I:%M %p')} ET: "
                                         f"4-minute gap until {resume.astimezone(ET).strftime('%-I:%M:%S %p')}"}
    if sent_in_last(st, now) >= DAILY_CAP:
        return {"action": "wait", "why": f"{DAILY_CAP} cold sends already in the rolling 24 hours"}
    ctx = Context.build(st, sent)
    track, item, refused = choose(queue, partner_queue, ctx, now, total_used=sent_in_last(st, now),
                                  partner_used=sent_in_last(st, now, track="partner"), skipped=st["skipped"])
    if item is None:
        st["idle_check_after"] = utc_iso(now + timedelta(minutes=5))
        save_state(st)
        holds = [r for _i, k, r in refused if k == "hold"]
        return {"action": "idle", "why": holds[0] if holds else "nothing eligible left in the queue", "refused": len(refused)}
    return send_item(item, st, now, rng=rng)


def send_item(item: dict[str, Any], st: dict[str, Any], now: datetime, rng: random.Random | None = None) -> dict[str, Any]:
    """Write the intent, send, then commit the result: a crash between SMTP and the commit leaves a "sending" row that the next
    start resolves against Gmail's Sent folder (`resolve_pending`), so an e-mail is never sent twice and never lost."""
    key = item.get("id") or item["street_key"]
    msg, mid = build_message(item["to"], item["subject"], item["body"])
    rec = {"timestamp": utc_iso(now), "to": item["to"], "subject": item["subject"], "street": item["street"],
           "state": item.get("state"), "item": key, "message_id": mid, "status": "sending",
           "track": "partner" if item.get("track") == "partner" else "deal"}
    st["sends"].append(rec)
    st["idle_check_after"] = None
    save_state(st)                                             # intent on disk BEFORE the network call
    try:
        send_smtp(msg)
    except Exception as exc:                                    # noqa: BLE001
        text = f"{type(exc).__name__}: {mail.redact(str(exc))}"
        if isinstance(exc, (smtplib.SMTPServerDisconnected, TimeoutError, ConnectionError)):
            with contextlib.suppress(Exception):
                if sent_has_message_id(mid):                    # the line dropped AFTER Gmail took it
                    return commit_sent(item, st, rec, now, rng)
        st["sends"].remove(rec)
        st["attempts"][key] = st["attempts"].get(key, 0) + 1
        code = cold_guard.google_block_code(text)
        if code:
            set_pause(st, f"Gmail {code} on send", now, BLOCK_PAUSE_DAYS)
        elif mail.sign_in_failed(exc):
            set_pause(st, "Gmail refused the sign-in: run `python manage.py set-gmail`", now, 1)
        elif isinstance(exc, smtplib.SMTPRecipientsRefused):
            record_bounce(st, item["to"], "hard", now, "refused")
        save_state(st)
        log(f"SEND FAILED {item['street']}: {mail.explain(exc, mail.primary_credentials()[0])[:200]}")
        return {"action": "failed", "street": item["street"], "why": text[:200]}
    return commit_sent(item, st, rec, now, rng)


def commit_sent(item: dict[str, Any], st: dict[str, Any], rec: dict[str, Any], now: datetime, rng: random.Random | None = None,
                log_path: Path = LOG_PATH) -> dict[str, Any]:
    rec["status"] = "sent"
    rec["timestamp"] = utc_iso(now)
    st["next_send_after"] = utc_iso(now + timedelta(seconds=next_gap_seconds(rng)))
    save_state(st)                                              # 1. the state file, atomically, right after SMTP accepts
    raw = read_json(log_path, {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    sends = list(raw.get("sends") or [])
    sends.append({"timestamp": rec["timestamp"], "sent_order": len(sends), "wave": "partner" if is_partner(rec) else "national",
                  "to": rec["to"], "subject": rec["subject"], "status": "sent", "message_id": rec["message_id"]})
    raw["sends"] = sends
    atomic_write_json(log_path, raw)                            # 2. the operator's log, atomically, keys preserved
    log(f"SENT {item['street']} ({item.get('state')}) -> {item['to']}")
    return {"action": "sent", "street": item["street"], "to": item["to"], "message_id": rec["message_id"]}


def resolve_pending(st: dict[str, Any], now: datetime, log_path: Path = LOG_PATH) -> int:
    """At start-up: a "sending" row left by a crash is checked against Gmail Sent by Message-ID. Found = sent; not found = a
    failed attempt (safe to try again). If Gmail can't be read the row stays and the item is NOT picked again (street guard)."""
    fixed = 0
    for rec in list(st["sends"]):
        if rec.get("status") != "sending":
            continue
        try:
            found = sent_has_message_id(rec["message_id"])
        except Exception:                                       # noqa: BLE001
            continue
        if found:
            rec["status"] = "sent"
            raw = read_json(log_path, {}) or {}
            sends = list((raw.get("sends") if isinstance(raw, dict) else None) or [])
            if not any(s.get("message_id") == rec["message_id"] for s in sends):
                sends.append({"timestamp": rec["timestamp"], "sent_order": len(sends), "wave": "partner" if is_partner(rec) else "national",
                              "to": rec["to"], "subject": rec["subject"], "status": "sent", "message_id": rec["message_id"]})
                raw = raw if isinstance(raw, dict) else {}
                raw["sends"] = sends
                atomic_write_json(log_path, raw)
        else:
            st["sends"].remove(rec)
        fixed += 1
    if fixed:
        save_state(st)
    return fixed


# -- the plan (dry run) ---------------------------------------------------------------------------------------------------------------
def plan(queue: list[dict[str, Any]], st: dict[str, Any], sent: SentIndex, start: datetime, *, check_dns: bool = True,
         mean_gap_minutes: float = 10.0, log_path: Path = LOG_PATH, partner_queue: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Simulate the next window with the same picker the daemon uses: one slot every ~10 minutes from the window start, the
    first rank-ordered eligible item taking each slot, holds (TX before 9:30) honored, the cap enforced. Sends nothing."""
    ctx = Context.build(st, sent, log_path=log_path, check_dns=check_dns)
    end = start.astimezone(ET).replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    t = start.astimezone(ET)
    already = sent_in_last(st, t, 24, log_path)
    partner_before = sent_in_last(st, t, 24, log_path, track="partner")
    partner_queue = partner_queue or []
    slots: list[tuple[datetime, dict[str, Any]]] = []
    taken: set[str] = set()
    refused_final: dict[str, str] = {}
    while t < end and already + len(slots) < DAILY_CAP:
        remaining = [i for i in queue if (i.get("id") or i["street_key"]) not in taken]
        p_remaining = [i for i in partner_queue if (i.get("id") or i["street_key"]) not in taken]
        partner_now = partner_before + sum(1 for _t, it in slots if it.get("track") == "partner")
        _track, item, refused = choose(remaining, p_remaining, ctx, t, total_used=already + len(slots), partner_used=partner_now)
        for it, kind, why in refused:
            if kind == "permanent":
                refused_final[it.get("id") or it["street_key"]] = why
        if item is None:
            nxt = None
            for it, kind, _why in refused:                       # jump to the first hold's release time
                if kind == "hold":
                    e = earliest_et(it, t)
                    nxt = e if nxt is None or e < nxt else nxt
            if nxt is None or nxt <= t:
                break
            t = nxt
            continue
        slots.append((t, item))
        taken.add(item.get("id") or item["street_key"])
        ctx.emails.add(item["to"])
        t = t + timedelta(minutes=mean_gap_minutes)
    refused_ids = {k: v for k, v in refused_final.items() if k not in taken}
    return {"slots": slots, "refused": refused_ids, "cap_used_before": already, "partner_used_before": partner_before}


def print_plan(result: dict[str, Any], queue: list[dict[str, Any]], st: dict[str, Any], start: datetime,
               partner_queue: list[dict[str, Any]] | None = None) -> None:
    queue = list(queue) + list(partner_queue or [])
    by_id = {(i.get("id") or i["street_key"]): i for i in queue}
    print(f"\nNational queue for {start.astimezone(ET).strftime('%A %b %-d, %Y')}, window opens {start.astimezone(ET).strftime('%-I:%M %p')} ET "
          f"(DRY RUN: nothing is sent)\n")
    print(f"{'#':>2}  {'ETA (ET)':<9} {'id':<4} {'st':<3} {'70%':<4} {'spread':>8}  {'street':<28} to")
    for n, (t, it) in enumerate(result["slots"], 1):
        spread = f"${it['fee_at_ask']:,.0f}" if it.get("fee_at_ask") is not None else ("partner" if it.get("track") == "partner" else "?")
        print(f"{n:>2}  {t.strftime('%-I:%M %p'):<9} {str(it.get('id', '')):<4} {it.get('state', ''):<3} "
              f"{'yes' if it.get('clears_70_rule') else 'no':<4} {spread:>8}  {it['street']:<28} {it['to']}")
    if result["refused"]:
        print("\nRefused (never sent):")
        for key, why in result["refused"].items():
            it = by_id.get(key, {})
            print(f"  - {it.get('street', key)} ({it.get('state', '?')}): {why}")
    left = [i for i in queue if (i.get("id") or i["street_key"]) not in {(s[1].get("id") or s[1]["street_key"]) for s in result["slots"]}
            and (i.get("id") or i["street_key"]) not in result["refused"]]
    if left:
        print("\nStill queued after tomorrow's slots: " + ", ".join(i["street"] for i in left))
    print(f"\nCold sends already in the rolling 24 h before the window: {result['cap_used_before']} of {DAILY_CAP} "
          f"({result.get('partner_used_before', 0)} partner).")
    p = pause_active(st, start)
    print(f"Pause: {p['why'] if p else 'none'}.\n")


# -- reply / bounce poller ---------------------------------------------------------------------------------------------------------------
_QUOTE_CUT = re.compile(r"(?im)^(?:>.*|on .{5,120} wrote:\s*|-{2,}\s*original message\s*-{2,}.*|from:\s.+|sent from my .*|"
                        r"get outlook for .*)$")
_AUTO = re.compile(r"(?i)\b(?:out of office|automatic reply|auto-?reply|autoreply|vacation|away from (?:my )?(?:desk|office))\b")
_REAL_BOUNCE_SENDER = re.compile(r"(?i)^(?:mailer-daemon|postmaster)@")
_SOFT = re.compile(r"\b4\.\d\.\d\b|\b5\.2\.2\b|did not accept our requests to connect|misconfigured|mailbox (?:is )?full|over quota", re.I)
_DELAY = re.compile(r"(?i)delivery status notification \(delay\)|delivery incomplete|action:\s*delayed|will retry")


def strip_quoted(text: str, limit: int = 1500) -> str:
    cut = _QUOTE_CUT.search(text or "")
    body = (text[:cut.start()] if cut else text or "").strip()
    return re.sub(r"\n{3,}", "\n\n", body)[:limit]


def classify_bounce(text: str, subject: str = "") -> tuple[str, str]:
    """(kind, code): "delay" (not a bounce), "block" (Google's own), "soft" (not counted), "hard" (counts)."""
    full = f"{subject}\n{text}"
    if _DELAY.search(full) and not re.search(r"(?i)action:\s*failed|wasn'?t delivered|undeliverable|failure", full):
        return "delay", ""
    code = cold_guard.google_block_code(full)
    if code:
        return "block", code
    if _SOFT.search(full) and not mail.hard_bounce_text(full):
        return "soft", ""
    return "hard", ""


def bounced_address(text: str, book: dict[str, Any]) -> str:
    """Which of our recipients a bounce notice is about: the DSN's Final-Recipient, else the first known recipient it names."""
    m = re.search(r"Final-Recipient:\s*rfc822;\s*([^\s<>]+@[^\s<>]+)", text, re.I)
    if m and m.group(1).lower() in book:
        return m.group(1).lower()
    for addr in _EMAIL.findall(text):
        if addr.lower() in book:
            return addr.lower()
    return m.group(1).lower() if m else ""


def _text_of(msg: email.message.Message) -> str:
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
        text = part.get_content() if part else ""
    except Exception:                                           # noqa: BLE001 - truncated MIME is fine
        text = ""
    if not text:
        for p in msg.walk():
            if p.get_content_maintype() == "text":
                with contextlib.suppress(Exception):
                    text += p.get_payload(decode=True).decode("utf-8", "replace")
    if "<html" in text.lower():
        text = re.sub(r"<[^>]+>", " ", text)
    return text


def deal_reply_body(street: str, sender: str, when: str, theirs: str, our_subject: str, sent_at: str,
                    tag: str = SELF_TAG) -> tuple[str, str]:
    subject = f"{tag} {street}"
    body = (f"New reply on {street}\n\nFrom: {sender}\nWhen: {when}\nOur note: \"{our_subject}\" (sent {sent_at or 'earlier'})\n\n"
            f"--- their words (quoted history removed) ---\n{theirs or '(no text; open the thread in Gmail)'}\n---\n\n"
            "Answer it in the same Gmail thread. This summary was written by the national autopilot; nothing was sent to them.")
    return subject, body


def poll_inbox(st: dict[str, Any], book: dict[str, dict[str, Any]], now: datetime,
               summarize: Callable[[str, str], None]) -> dict[str, int]:
    """One read-only pass over the INBOX (BODY.PEEK, UIDs above the last seen). Replies from anyone we wrote to -> `summarize`
    (subject, body) once per Message-ID; bounce notices -> recorded. The very first pass only sets the cursor (no back-fill)."""
    counts = {"checked": 0, "replies": 0, "bounces": 0, "hard": 0, "auto": 0}
    conn, user = imap_connect()
    try:
        typ, _ = conn.select("INBOX", readonly=True)
        if typ != "OK":
            raise RuntimeError("could not open INBOX read-only")
        validity = ""
        typ, resp = conn.response("UIDVALIDITY")
        if resp and resp[0]:
            validity = resp[0].decode() if isinstance(resp[0], bytes) else str(resp[0])
        cursor = st["poll"].get("last_uid")
        if st["poll"].get("validity") != validity or cursor is None:
            typ, data = conn.uid("search", None, "ALL")
            uids = [int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else [])]
            st["poll"].update({"validity": validity, "last_uid": max(uids) if uids else 0})
            return counts
        typ, data = conn.uid("search", None, f"UID {int(cursor) + 1}:*")
        uids = sorted(int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else []) if int(x) > int(cursor))
        if not uids:
            return counts
        heads = _fetch_headers(conn, [str(u).encode() for u in uids], "FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES AUTO-SUBMITTED", uid=True)
        keys = {u: next((m for k, m in heads if k == str(u).encode()), None) for u in uids}
        for uid in uids:
            hdr = keys.get(uid)
            st["poll"]["last_uid"] = max(int(st["poll"].get("last_uid") or 0), uid)
            if hdr is None:
                continue
            counts["checked"] += 1
            _name, sender = email.utils.parseaddr(str(hdr.get("From") or ""))
            sender = sender.lower()
            subject = str(hdr.get("Subject") or "")
            mid = str(hdr.get("Message-ID") or "").strip()
            if not sender or sender == user.lower() or (mid and mid in st["replies_seen"]):
                continue
            is_bounce = bool(_REAL_BOUNCE_SENDER.match(sender)) or bool(re.search(r"(?i)delivery status notification|undeliverable|mail delivery", subject))
            refs = f"{hdr.get('In-Reply-To') or ''} {hdr.get('References') or ''}"
            ours = any((r.get("message_id") or "") and (r.get("message_id") in refs) for r in st["sends"])
            from_known = sender in book
            street_hit = next((a for a, info in book.items()
                               if info.get("track") != "partner" and street_in(subject, normalize_street(info.get("street")))), None)
            if not (is_bounce or from_known or ours or street_hit):
                continue
            typ, blob = conn.uid("fetch", str(uid), "(BODY.PEEK[]<0.60000>)")
            raw = b""
            for part in blob or []:
                if isinstance(part, tuple):
                    raw = part[1]
            full = email.message_from_bytes(raw, policy=email.policy.default) if raw else hdr
            text = _text_of(full)
            if is_bounce:
                kind, code = classify_bounce(text, subject)
                who = bounced_address(text, book)
                counts["bounces"] += 1
                if kind != "delay" and who:
                    record_bounce(st, who, kind, now, code)
                    counts["hard"] += 1 if kind == "hard" else 0
                    log(f"BOUNCE {kind} {who}")
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                continue
            auto = _AUTO.search(subject) or str(hdr.get("Auto-Submitted") or "").lower().startswith("auto")
            if auto:
                counts["auto"] += 1
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                continue
            who = sender if from_known else (street_hit or sender)
            info = book.get(who) or book.get(sender) or {}
            street = info.get("street") or street_of_subject(subject)
            partner = info.get("track") == "partner"
            subj, body = deal_reply_body(street, sender, str(hdr.get("Date") or ""), strip_quoted(text), info.get("subject", ""),
                                         info.get("ts", ""), tag=PARTNER_TAG if partner else SELF_TAG)
            summarize(subj, body)
            counts["replies"] += 1
            counts["partner_replies"] = counts.get("partner_replies", 0) + (1 if partner else 0)
            st["reply_events"] = (st.get("reply_events") or [])[-299:] + [{"ts": utc_iso(now), "track": "partner" if partner else "deal"}]
            if mid:
                st["replies_seen"][mid] = utc_iso(now)
        st["replies_seen"] = dict(list(st["replies_seen"].items())[-1000:])
    finally:
        with contextlib.suppress(Exception):
            conn.logout()
    return counts


def mail_self(subject: str, body: str) -> None:
    user, _pw = mail.primary_credentials()
    msg, _mid = build_message(user, subject, body, cold=False)
    send_smtp(msg)


def poll_due(st: dict[str, Any], now: datetime) -> bool:
    n = now.astimezone(ET)
    lo = n.replace(hour=POLL_START[0], minute=POLL_START[1], second=0, microsecond=0)
    hi = n.replace(hour=POLL_END[0], minute=POLL_END[1], second=0, microsecond=0)
    if not (lo <= n < hi):
        return False
    last = parse_iso(st["poll"].get("last_poll"))
    return last is None or now.astimezone(timezone.utc) - last >= POLL_EVERY


def tick_poll(now: datetime, st: dict[str, Any] | None = None, queue: list[dict[str, Any]] | None = None) -> dict[str, int] | None:
    st = st if st is not None else load_state()
    if not poll_due(st, now):
        return None
    st["poll"]["last_poll"] = utc_iso(now)
    book = known_recipients(st, queue or [])
    try:
        counts = poll_inbox(st, book, now, mail_self)
    except Exception as exc:                                    # noqa: BLE001 - one bad poll never stops the daemon
        log(f"poll failed: {type(exc).__name__}: {mail.redact(str(exc))[:160]}")
        save_state(st)
        return {"error": 1}
    save_state(st)
    if counts["replies"] or counts["bounces"]:
        log(f"poll: {counts}")
    return counts


# -- watchdog: disk, queues, daily digest --------------------------------------------------------------------------------------
def free_bytes(path: Path | None = None) -> int:
    try:
        probe = path or ROOT
        return shutil.disk_usage(probe if probe.exists() else probe.parent).free
    except OSError:
        return 1 << 62


def gb(n: int | float) -> float:
    return round(n / 1024 ** 3, 1)


def _protected(path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() in PROTECTED_SUFFIXES or ".json" in name or ".md" in name or ".pdf" in name:
        return True
    return any(w in part.lower() for part in path.parts for w in PROTECTED_WORDS)


def trim_candidates(now: datetime, logs_dir: Path | None = None, drops: Path | None = None) -> list[Path]:
    """What a low disk may delete: rotated logs (name.log.1, .gz, .old) in logs/, and scratch files older than SCRATCH_DAYS under
    data/overnight_drops (temp / cache / compiled / log / text / image / zip files, never a .md / .json / .pdf / Word / Excel / CSV
    file and nothing under a folder named like a signed packet). Live logs and the queue / state / send-log files are never listed."""
    logs_dir, drops = logs_dir or LOGS_DIR, drops or DROPS
    out: list[Path] = []
    rotated = re.compile(r"\.(?:log|out)\.(?:\d+|gz|old|bak)$|\.gz$|\.old$", re.I)
    if logs_dir.is_dir():
        out.extend(p for p in logs_dir.iterdir() if p.is_file() and rotated.search(p.name) and not _protected(p))
    cutoff = now.timestamp() - SCRATCH_DAYS * 86400
    if drops.is_dir():
        for p in drops.rglob("*"):
            try:
                if (p.is_file() and not p.is_symlink() and p.stat().st_mtime < cutoff and not _protected(p)
                        and p.name not in (LOCK_PATH.name,) and not p.name.startswith("national_send_")):
                    out.append(p)
            except OSError:
                continue
    return out


def trim_disk(now: datetime, *, apply: bool = True, logs_dir: Path | None = None, drops: Path | None = None) -> dict[str, int]:
    files, freed = 0, 0
    for p in trim_candidates(now, logs_dir, drops):
        try:
            size = p.stat().st_size
            if apply:
                p.unlink()
            files += 1
            freed += size
        except OSError:
            continue
    return {"files": files, "bytes": freed}


def queue_status(queue: list[dict[str, Any]], st: dict[str, Any], sent: SentIndex, now: datetime) -> int:
    """Unsent items that could still go (not held, not refused for good, not written to). No DNS."""
    return live_count(queue, Context.build(st, sent, check_dns=False), now)


def health_check(now: datetime, st: dict[str, Any] | None = None, *, send_mail: bool = True, sent: SentIndex | None = None) -> dict[str, Any]:
    """The 8:00 AM watchdog: free disk (trim when under 3 GB), both queues; one "[AUTOPILOT-WARN]" line when something needs you."""
    st = st if st is not None else load_state()
    before = free_bytes()
    trimmed = {"files": 0, "bytes": 0}
    if before < LOW_DISK_BYTES:
        trimmed = trim_disk(now)
    after = free_bytes()
    if sent is None:
        try:
            sent = read_sent_index(now=now)
        except Exception:                                       # noqa: BLE001 - the state + log still tell the duplicates
            sent = SentIndex()
    deals, partners = queue_status(load_queue(), st, sent, now), queue_status(load_partner_queue(), st, sent, now)
    warns: list[str] = []
    if after < LOW_DISK_BYTES:
        warns.append(f"free disk {gb(after)} GB (under {gb(LOW_DISK_BYTES):.0f} GB after trimming {trimmed['files']} files)")
    if deals < LOW_QUEUE:
        warns.append(f"deal queue {deals} unsent (under {LOW_QUEUE})")
    if partners < LOW_QUEUE:
        warns.append(f"partner queue {partners} unsent (under {LOW_QUEUE})")
    result = {"free_gb": gb(after), "free_gb_before": gb(before), "trimmed_files": trimmed["files"], "trimmed_mb": round(trimmed["bytes"] / 1e6, 1),
              "deal_queue": deals, "partner_queue": partners, "warn": warns}
    if warns and send_mail:
        mail_self(f"{WARN_TAG} " + "; ".join(warns)[:150],
                  "; ".join(warns) + ".\nRun Claude #2 to refill the queue(s) and free some disk; sending continues meanwhile with what is left.")
    st["health"] = {"day": now.astimezone(ET).strftime("%Y-%m-%d"), "at": utc_iso(now), **{k: v for k, v in result.items() if k != "warn"}}
    return result


def health_due(st: dict[str, Any], now: datetime) -> bool:
    n = now.astimezone(ET)
    lo = n.replace(hour=HEALTH_AT[0], minute=HEALTH_AT[1], second=0, microsecond=0)
    hi = n.replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    return lo <= n < hi and (st.get("health") or {}).get("day") != n.strftime("%Y-%m-%d")


def _today(ts: str | None, now: datetime) -> bool:
    d = parse_iso(ts)
    return bool(d) and d.astimezone(ET).date() == now.astimezone(ET).date()


def daily_numbers(st: dict[str, Any], now: datetime, sent: SentIndex | None = None) -> dict[str, Any]:
    """Today's (Eastern calendar day) counts: partner sends, deal sends, bounces, replies found, queue left, free disk."""
    today = [r for r in (st.get("sends") or []) if _today(r.get("timestamp"), now)
             and (_is_sent_status(str(r.get("status"))) or str(r.get("status", "")).startswith("bounced"))]
    partner_sends = sum(1 for r in today if is_partner(r))
    bounces = sum(1 for ev in st.get("bounce_events") or [] if _today(ev.get("ts"), now))
    replies = [ev for ev in st.get("reply_events") or [] if _today(ev.get("ts"), now)]
    sent = sent or SentIndex()
    return {"partner_sends": partner_sends, "deal_sends": len(today) - partner_sends, "bounces": bounces,
            "replies": len(replies), "partner_replies": sum(1 for ev in replies if ev.get("track") == "partner"),
            "deal_queue": queue_status(load_queue(), st, sent, now), "partner_queue": queue_status(load_partner_queue(), st, sent, now),
            "free_gb": gb(free_bytes()), "paused": (pause_active(st, now) or {}).get("why")}


def digest_text(n: dict[str, Any], now: datetime) -> tuple[str, str]:
    subject = (f"{DAILY_TAG} {now.astimezone(ET).strftime('%a %b %-d')}: {n['partner_sends']} partner + {n['deal_sends']} deal sends, "
               f"{n['replies']} replies, {n['bounces']} bounces")
    body = (f"National autopilot, {now.astimezone(ET).strftime('%A %b %-d')} (Eastern day so far)\n\n"
            f"Partner sends today: {n['partner_sends']}\nDeal sends today:    {n['deal_sends']}\nBounces:            {n['bounces']}\n"
            f"Replies found:      {n['replies']} ({n['partner_replies']} from partners)\n"
            f"Queue remaining:    {n['deal_queue']} deals, {n['partner_queue']} partners\nFree disk:          {n['free_gb']} GB\n"
            f"Status:             {('PAUSED: ' + n['paused']) if n['paused'] else 'running'}\n")
    if n["deal_queue"] < LOW_QUEUE or n["partner_queue"] < LOW_QUEUE:
        body += f"\nA queue is under {LOW_QUEUE} unsent items: time to run Claude #2 to refill.\n"
    return subject, body


def digest_due(st: dict[str, Any], now: datetime) -> bool:
    n = now.astimezone(ET)
    lo = n.replace(hour=DIGEST_AT[0], minute=DIGEST_AT[1], second=0, microsecond=0)
    hi = n.replace(hour=DIGEST_UNTIL[0], minute=DIGEST_UNTIL[1], second=0, microsecond=0)
    return lo <= n < hi and (st.get("digest") or {}).get("day") != n.strftime("%Y-%m-%d")


def send_digest(now: datetime, st: dict[str, Any] | None = None, *, send_mail: bool = True) -> dict[str, Any]:
    st = st if st is not None else load_state()
    try:
        sent = read_sent_index(now=now)
    except Exception:                                           # noqa: BLE001
        sent = SentIndex()
    numbers = daily_numbers(st, now, sent)
    if send_mail:
        subject, body = digest_text(numbers, now)
        mail_self(subject, body)
    st["digest"] = {"day": now.astimezone(ET).strftime("%Y-%m-%d"), "at": utc_iso(now)}
    return numbers


def tick_watchdog(now: datetime, st: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Daemon hook: the health check once a day from 8:00 AM, the digest once a day from 6:35 PM. A failed mail is retried next
    cycle (the day is marked done only after the work ran); nothing here can stop the sender."""
    st = st if st is not None else load_state()
    out: dict[str, Any] = {}
    if health_due(st, now):
        try:
            out["health"] = health_check(now, st)
        except Exception as exc:                                # noqa: BLE001
            log(f"health check failed: {type(exc).__name__}: {mail.redact(str(exc))[:160]}")
            out["health_error"] = type(exc).__name__
        else:
            save_state(st)
            log(f"health: {out['health']}")
    if digest_due(st, now):
        try:
            out["digest"] = send_digest(now, st)
        except Exception as exc:                                # noqa: BLE001
            log(f"daily digest failed: {type(exc).__name__}: {mail.redact(str(exc))[:160]}")
            out["digest_error"] = type(exc).__name__
        else:
            save_state(st)
            log(f"digest sent: {out['digest']}")
    return out or None


# -- commands ----------------------------------------------------------------------------------------------------------------------------
def cmd_build_queue(args: argparse.Namespace) -> int:
    text = WAVE_DOC.read_text(encoding="utf-8")
    q = build_queue(text, skip=args.skip or [], alternates=args.alt or [])
    q["hold"] = list((read_json(QUEUE_PATH, {}) or {}).get("hold") or [])       # a rebuild never drops the holds
    atomic_write_json(QUEUE_PATH, q)
    items = load_queue()
    print(f"wrote {QUEUE_PATH}: {len(q['items'])} parsed, {len(items)} in the active queue "
          f"(skip {args.skip or []}, alternates {args.alt or []})")
    return 0


def cmd_dry_run(args: argparse.Namespace) -> int:
    now = parse_et(args.now) if args.now else now_et()
    start = next_window_start(now)
    st = load_state()
    queue, partners = load_queue(), load_partner_queue()
    try:
        sent = read_sent_index(now=now)
    except Exception as exc:                                    # noqa: BLE001
        print(f"Could not read Gmail Sent ({type(exc).__name__}): {mail.redact(str(exc))[:160]}. The daemon would send nothing until it can.")
        sent = SentIndex()
    result = plan(queue, st, sent, start, check_dns=not args.no_dns, partner_queue=partners)
    print_plan(result, queue, st, start, partner_queue=partners)
    return 0


def cmd_hold(args: argparse.Namespace) -> int:
    for path in (QUEUE_PATH, PARTNER_QUEUE_PATH):              # the needle is matched against the deal file and the partner file
        if path is PARTNER_QUEUE_PATH and not path.exists():
            continue
        q = partner_file(path) if path is PARTNER_QUEUE_PATH else (read_json(path, {}) or {})
        hold = list(q.get("hold") or [])
        for needle in args.hold or []:
            if needle not in hold:
                hold.append(needle)
        for needle in args.release or []:
            hold = [h for h in hold if h.lower() != needle.lower()]
        q["hold"] = hold
        atomic_write_json(path, q)
        print(f"{path.name} hold list: {hold}")
    print("held now: " + ", ".join(f"{i['id']} {i['street']}" for i in load_queue() + load_partner_queue() if i.get("held")))
    return 0


def cmd_watchdog(args: argparse.Namespace) -> int:
    now, st = now_et(), load_state()
    if args.health_check:
        res = health_check(now, st, send_mail=not args.no_mail)
        print(json.dumps(res, indent=1))
    if args.daily_digest:
        res = send_digest(now, st, send_mail=not args.no_mail)
        print(json.dumps(res, indent=1, default=str))
    if not args.no_mail:                                        # a --no-mail look never writes the state the daemon is using
        save_state(st)
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    st = load_state()
    now = now_et()
    p = pause_active(st, now)
    print(json.dumps({"now_et": now.strftime("%Y-%m-%d %H:%M"), "window_open": window_open(now), "paused": p,
                      "sent_24h": sent_in_last(st, now), "own_sends": len(st["sends"]), "bounced": len(st["bounced"]),
                      "next_send_after": st.get("next_send_after"), "last_poll": st["poll"].get("last_poll"),
                      "disk_ok": disk_ok(), "queue": len(load_queue()), "partner_queue": len(load_partner_queue()),
                      "partner_sent_24h": sent_in_last(st, now, track="partner"), "free_gb": gb(free_bytes()),
                      "last_health": st.get("health") or None}, indent=1))
    return 0


def cmd_resume(_args: argparse.Namespace) -> int:
    st = load_state()
    st["paused"] = None
    st["bounce_events"] = []
    save_state(st)
    print("pause cleared (the bounced addresses stay off the list; the bounce count starts again)")
    return 0


def cmd_dnc(args: argparse.Namespace) -> int:
    st = load_state()
    addr = args.dnc.strip().lower()
    if addr not in st["do_not_contact"]:
        st["do_not_contact"].append(addr)
    save_state(st)
    listed = sorted(load_dnc() | {addr})                       # also the plain file, which a running daemon never overwrites
    atomic_write_json(DNC_PATH, listed)
    print(f"{addr} added to the do-not-contact list")
    return 0


@contextlib.contextmanager
def single_instance():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise SystemExit("another national_autopilot is already running (lock held)")
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def one_cycle(start_at: datetime | None) -> dict[str, Any]:
    now = now_et()
    st = load_state()
    queue = load_queue()
    try:
        partners = load_partner_queue()
    except Exception as exc:                                    # noqa: BLE001 - a bad partner file never stops deals, polling or the watchdog
        partners = []
        log(f"partner queue unreadable ({type(exc).__name__}): partners skipped this cycle")
    out: dict[str, Any] = {}
    out["poll"] = tick_poll(now, st, queue + partners)
    st = load_state()                                           # the poll saved its own changes
    out["watchdog"] = tick_watchdog(now, st)
    out["send"] = tick_send(now, queue=queue, st=st, start_at=start_at, partner_queue=partners)
    p = pause_active(st, now)
    if p and st.get("notified_pause") != p.get("set"):
        with contextlib.suppress(Exception):
            mail_self("[NATIONAL-PAUSED] national autopilot paused", f"Paused: {p.get('why')}.\nUntil: {p.get('until') or 'you run --resume'}.\n"
                      "No cold e-mail goes out until then; replies and bounces are still read.")
        st["notified_pause"] = p.get("set")
        save_state(st)
    return out


def cmd_once(args: argparse.Namespace) -> int:
    start_at = parse_et(args.start_at) if args.start_at else None
    with single_instance():
        resolve_pending(load_state(), now_et())
        print(json.dumps(one_cycle(start_at), default=str, indent=1))
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    start_at = parse_et(args.start_at) if args.start_at else None
    with single_instance():
        log(f"national autopilot started (cap {DAILY_CAP}/24h, window 8:30 AM-6:30 PM ET, start_at={start_at})")
        with contextlib.suppress(Exception):
            n = resolve_pending(load_state(), now_et())
            if n:
                log(f"resolved {n} unfinished send(s) against Gmail Sent")
        failures = 0
        while True:
            try:
                out = one_cycle(start_at)
                failures = 0
                send = out.get("send") or {}
                if send.get("action") in ("sent", "failed", "paused"):
                    log(f"tick: {send}")
            except Exception as exc:                            # noqa: BLE001 - the daemon never dies on one bad tick
                failures += 1
                log(f"tick error #{failures}: {type(exc).__name__}: {mail.redact(str(exc))[:200]}")
                if failures == STUCK_AFTER:                     # a crash loop must reach the operator (2026-11-22: 16 hours of silence)
                    with contextlib.suppress(Exception):
                        mail_self(f"{WARN_TAG} sender is stuck: {type(exc).__name__} x{failures}",
                                  f"The national autopilot has failed {failures} cycles in a row ({type(exc).__name__}). Nothing is being sent or "
                                  "polled until it is fixed; see logs/national_autopilot.log.")
            time.sleep(min(300, 20 * (1 + failures)))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--build-queue", action="store_true", help="parse SEND_WAVE4_AUDITED.md into national_send_queue.json")
    ap.add_argument("--skip", action="append", help="with --build-queue: skip a deal (street / id / address text)")
    ap.add_argument("--alt", action="append", help="with --build-queue: use an alternate (A1 ...) in place of a skipped deal")
    ap.add_argument("--dry-run", action="store_true", help="print the ranked queue for the next window; send nothing")
    ap.add_argument("--no-dns", action="store_true", help="dry run without the live DNS check")
    ap.add_argument("--now", help="dry run as of this Eastern time (ISO)")
    ap.add_argument("--once", action="store_true", help="one poll + one send decision, then exit")
    ap.add_argument("--daemon", action="store_true", help="run forever: send inside the window, poll every 5 minutes")
    ap.add_argument("--start-at", help="never send before this Eastern time (ISO); polling is unaffected")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--resume", action="store_true", help="clear a pause (after you looked at why)")
    ap.add_argument("--hold", action="append", help="keep a queued deal out of sends (street / id / address text); repeatable")
    ap.add_argument("--release", action="append", help="release a held deal; repeatable")
    ap.add_argument("--dnc", help="add an e-mail address to the do-not-contact list")
    ap.add_argument("--health-check", action="store_true", help="disk + queue watchdog now (the daemon runs it at 8:00 AM ET); trims "
                                                                "scratch files only when under 3 GB free")
    ap.add_argument("--daily-digest", action="store_true", help="mail the [AUTOPILOT-DAILY] digest now (the daemon does at 6:35 PM ET)")
    ap.add_argument("--no-mail", action="store_true", help="with --health-check / --daily-digest: print, do not e-mail")
    args = ap.parse_args(argv)
    if args.hold or args.release:
        return cmd_hold(args)
    if args.health_check or args.daily_digest:
        return cmd_watchdog(args)
    if args.build_queue:
        return cmd_build_queue(args)
    if args.dry_run:
        return cmd_dry_run(args)
    if args.status:
        return cmd_status(args)
    if args.resume:
        return cmd_resume(args)
    if args.dnc:
        return cmd_dnc(args)
    if args.once:
        return cmd_once(args)
    if args.daemon:
        return cmd_daemon(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
