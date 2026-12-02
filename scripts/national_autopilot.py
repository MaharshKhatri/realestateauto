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
import subprocess
import dataclasses
import email
import email.policy
import email.utils
import fcntl
import functools
import hashlib
import threading
import imaplib
import json
import os
import random
import re
import shutil
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass, field
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import mail                                      # noqa: E402  (the Mac's Gmail helpers)
from engine import cold_guard                              # noqa: E402  (risky_address, dead_domain, block codes)
from engine import human_copy as hc                        # noqa: E402  (copy linter)
from engine import gv_reply_matcher as gv                  # noqa: E402  (Google Voice texts / voicemails: who texted, Touch-2 suppression)
from engine import hot_reply_alerts as hra                 # noqa: E402  (reply urgency, thread status, the [CALL-NOW] alert)
from engine import presend_gate as pg                      # noqa: E402  (role inbox / MX / brokerage domain / REO gate, 30 s time box)
from engine import telemetry as tm                         # noqa: E402  (immutable event ledger; record() never raises)
from engine import send_state_gate as sg                   # noqa: E402  (blocked / not-cleared states, config/state_profiles.yaml `send_gate:`)

ET = ZoneInfo("America/New_York")
DROPS = Path(os.environ.get("NATIONAL_AUTOPILOT_DROPS") or ROOT / "data" / "overnight_drops")   # tests point this at a scratch folder
QUEUE_PATH = DROPS / "national_send_queue.json"
STATE_PATH = DROPS / "national_send_state.json"
LOG_PATH = DROPS / "chat3_send_log.json"
WAVE_DOC = DROPS / "SEND_WAVE4_AUDITED.md"
DNC_PATH = DROPS / "do_not_contact.json"
MAILBOX_HOLDS_PATH = DROPS / "mailbox_holds.json"                   # {"primary": "reason"}: a mailbox held off cold sends by the operator
LOCK_PATH = DROPS / ".national_autopilot.lock"
PARTNER_QUEUE_PATH = DROPS / "partner_outreach_queue.json"         # Track 1: co-principal partner outreach
LOGS_DIR = Path(os.environ.get("NATIONAL_AUTOPILOT_LOGS") or ROOT / "logs")

# -- tunables (the operator's numbers) ---------------------------------------------------------------------------------------
DAILY_CAP = 25                          # cold national sends per rolling 24 h (was 45 until 2026-11-21: week-1 warm-up)
WINDOW_START = (8, 30)                  # ET: the outer bounds (health check, digests); COLD_HOURS below decides when a COLD e-mail may go
WINDOW_END = (18, 30)
# Cold hours (operator 2026-11-29: protect the Gmail sender reputation): Monday-Friday 8:30 AM-5:30 PM ET, Saturday morning 8:30-11:30 AM, NEVER Sunday.
# datetime.weekday(): Mon=0 ... Sun=6; None = closed all day. This is for cold first touches, partner notes and Touch-2 bumps only.
COLD_HOURS: dict[int, tuple[tuple[int, int], tuple[int, int]] | None] = {0: ((8, 30), (17, 30)), 1: ((8, 30), (17, 30)), 2: ((8, 30), (17, 30)), 3: ((8, 30), (17, 30)),
                                                                        4: ((8, 30), (17, 30)), 5: ((8, 30), (11, 30)), 6: None}
# Replies to someone who wrote to us are not cold mail: the reply engine may answer 8 AM-8 PM ET on every day of the week, Sunday included.
REPLY_HOURS = ((8, 0), (20, 0))
SNIPER_RELEASE_DAYS = (1, 2, 3, 4, 5)   # the daily clean release runs Tuesday-Saturday; Monday's list is the operator's own timer
MAX_AUTO_RELEASE = 15                   # openers the daemon may release by itself in one day
GAP_SECONDS = (480, 720)                # 8-12 minutes between this script's sends
MANUAL_GAP_SECONDS = 240                # never within 4 minutes of ANY message in Gmail Sent
POLL_EVERY = timedelta(minutes=3)       # a reply is read within about 3 minutes (the operator wants to call an agent while they are still at the desk)
HOT_ALERTS = True                       # a reply that is available / price talk / a call request / interest is flagged [HOT] with the number to call (tests turn it off)
HOT_NOTIFY = True                       # ... and raises a macOS notification with a sound on this Mac (tests turn it off)
HOT_LOG_PATH = ROOT / "logs" / "hot_replies.log"
GV_PATH = DROPS / "gv_texts.json"                      # Google Voice: {"phones": {phone10: [agent...]}, "events": [...]}; numbers, street keys and Message-IDs only, never text
POLL_START = (8, 0)
POLL_END = (21, 0)
MIN_SENDS_FOR_RATE = 20
BOUNCE_RATE_LIMIT = 0.04                # more than 4% hard bounces over 20+ sends
EARLY_BRAKE = 3                         # or this many hard bounces inside 24 h
BLOCK_PAUSE_DAYS = 7
MAX_ATTEMPTS = 3
MIN_FREE_BYTES = 300 * 1024 * 1024      # ENOSPC guard: refuse to send / write below 300 MB free
NEVER_NJ = {"NJ"}


_RULES_CACHE: tuple[float, Any] | None = None


def state_rules() -> Any:
    """The send-time state rules (config/state_profiles.yaml), re-read when the file changes; the built-in minimum if it can't be read."""
    global _RULES_CACHE
    try:
        mtime = sg.CONFIG_PATH.stat().st_mtime
    except OSError:
        mtime = -1.0
    if _RULES_CACHE is None or _RULES_CACHE[0] != mtime:
        _RULES_CACHE = (mtime, sg.load_rules())
    return _RULES_CACHE[1]


def state_block(item: dict[str, Any], body: str | None = None) -> str | None:
    """Why this item's state forbids an automated e-mail of its kind (listing inquiry vs buyer marketing), or None. Fails closed. The body
    checked is the FINAL one: `body` when the caller already built it (send_item: after the footer and principal-line edits, exactly what
    reaches SMTP), else the queued body after clean_footer(). So a state's required disclosure (Indiana's sentence) is checked on the text
    that is really sent, never on a draft that a later edit could change."""
    text = body if body is not None else clean_footer(str(item.get("body") or ""))
    return sg.blocked_reason(item.get("state"), sg.kind_of(item), text, state_rules(), zip=str(item.get("zip") or ""), city=str(item.get("city") or ""),
                             property_class=str(item.get("property_class") or ""), item_cleared=item.get("attorney_cleared") is True)
# earliest ET (hour, minute) for a recipient's state: 8:30 AM local
CENTRAL = {"TX", "OK", "IL", "MO", "AR", "LA", "MS", "AL", "WI", "MN", "IA", "KS", "NE", "SD", "ND", "TN"}
MOUNTAIN = {"CO", "NM", "UT", "WY", "MT", "ID", "AZ"}
PACIFIC = {"CA", "WA", "OR", "NV"}
SELF_TAG = "[DEAL-REPLY]"
PARTNER_TAG = "[PARTNER-REPLY]"
WARN_TAG = "[AUTOPILOT-WARN]"
DAILY_TAG = "[AUTOPILOT-DAILY]"
PARTNER_RESERVE = 12                    # partner slots a day across all mailboxes (Mon-Sat) while Track 2 has deals left to send
PARTNER_PER_ACCOUNT = 5                 # ... and never more than this many partner notes a day from any ONE mailbox
POOL_MAX_SLOT = 10                      # POOL_SMTP_n_USER / POOL_SMTP_n_PASS in .env, n = 1..10, found dynamically; a half-filled pair is skipped
POOL_RAMP = ((3, 5), (6, 10), (10, 15))  # (last day of the account's life, sends / 24 h): day 1-3 -> 5, 4-6 -> 10, 7-10 -> 15
TOUCH2_ENABLED = True                   # the one-time in-thread bump of a deal e-mail nobody answered (tests turn it off)
TOUCH2_AFTER_HOURS = 72                 # ... after 72 hours AND 3 weekdays (a Friday e-mail is bumped on Wednesday, not Monday)
TOUCH2_MIN_WEEKDAYS = 3
TOUCH2_MAX_AGE_DAYS = 14                # an e-mail older than this is stale, not "buried"
TOUCH2_NOT_BEFORE_DEFAULT: str | None = "2026-11-30T08:30"   # ET. No Touch-2 bump before this moment (Black Friday, 2026-11-27: the Mac starts with
                                        # ~56 bumps due and none of them should land on a holiday weekend). Overridden by the control file below.
TOUCH2_CONTROL_PATH = DROPS / "touch2_control.json"   # {"paused": true} = until --resume-touch2; {"not_before": "<ET time>"}; {"not_before": null} = no pause
TOUCH2_SHARE = 0.30                     # at most this share of the day's slots (and never twice in a row while fresh deals wait)
INBOUND_CACHE_SECONDS = 300
TOUCH2_TEXT = ("Hi {first}, just floating this back to the top in case it got buried. Is {address} still available? Happy to review any "
               "interior photos or put an as-is offer together if the seller is motivated.")
AD_LINE = re.compile(r"(?im)^[ \t]*A business solicitation from .*$\n?")
GATE_REQUIRE_VERIFIED = True            # a deal with a custom-domain e-mail or listing nobody verified is refused (tests turn this off)
PARTNER_FIRST_SLOTS = {n.strip() for n in (os.environ.get("POOL_PARTNER_FIRST") or "2").split(",") if n.strip()}   # pool slots that serve partner notes first
OPTICS_WORDS = ("realestate", "realty")  # a mailbox whose address contains one of these carries the principal-not-agent line
PRINCIPAL_LINE = "Private investor / principal; not a licensed real estate agent or broker."
POOL_CAP_AFTER = 20                     # day 11 and on
POOL_EARLY_BRAKE = 2                    # a brand-new mailbox pauses on 2 hard bounces in 24 h (the primary: EARLY_BRAKE 3)
POOL_MIN_SENDS_FOR_RATE = 10            # ... and applies the 4% rule after 10 sends (the primary: 20)
GLOBAL_GAP_SECONDS = (60, 150)          # with several mailboxes: at least this long between ANY two sends (each mailbox keeps 8-12 min)
RETRY_WAITS = (3, 10)                   # seconds between tries of a transient network failure (DNS, timeout, dropped IMAP line); tests set ()
POLL_WARN_AFTER = 3                     # consecutive failed polls of one mailbox before one [AUTOPILOT-WARN] (5-minute polls: ~15 minutes)
SENT_WARN_AFTER_MINUTES = 15            # ... and how long a mailbox's Sent must stay unreadable before one
POLL_GIVE_UP = 3                        # a message that fails for a NON-network reason this many polls running is skipped, loudly
SENT_CACHE_SECONDS = 60                 # a mailbox's Sent index is re-read at most this often (tests set 0)
IN_CENTRAL_CITIES = {"gary", "hammond", "east chicago", "crown point", "merrillville", "evansville", "valparaiso", "portage",
                     "michigan city", "la porte", "laporte", "munster", "highland", "dyer", "schererville", "griffith", "lake station",
                     "hobart", "chesterton", "whiting", "newburgh", "boonville", "mount vernon", "lowell", "cedar lake", "st john", "saint john"}
FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "me.com", "live.com", "msn.com", "proton.me",
             "protonmail.com", "comcast.net", "att.net", "sbcglobal.net", "verizon.net", "mac.com", "ymail.com", "gmx.com"}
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
    """Likelihood first: a sniper boost (a house just back on the market or just cut 10%+: the agent is motivated NOW), then items that clear the 70%
    rule, then the larger cash-buyer spread (max - ask), then the lower ask."""
    return sorted(items, key=lambda it: (-(it.get("boost") or 0), not it.get("clears_70_rule"), -(it.get("fee_at_ask") if it.get("fee_at_ask") is not None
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
    shared = (read_json(QUEUE_PATH, {}) or {}) if path is None else {}
    skip = list(q.get("skip") or [])
    hold = list(q.get("hold") or []) + list(shared.get("hold") or [] if isinstance(shared, dict) else [])    # the one hold list `--hold` writes to both files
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
                         ("notified_pause", None), ("reply_events", []), ("health", {}), ("digest", {}), ("accounts", {})):
        st.setdefault(key, default)
    return st


_LOCKS = threading.local()


@contextlib.contextmanager
def file_lock(name: str, timeout: float = 20.0):
    """An exclusive lock on DROPS/.<name>.lock for a read-modify-write (a queue hold, a DNC entry, a --resume, a thread mark, a sniper staging). Re-entrant in
    one thread, blocks other threads and processes (the daemon, a CLI command, the sniper), raises TimeoutError after `timeout` seconds."""
    held = getattr(_LOCKS, "held", None)
    if held is None:
        held = _LOCKS.held = {}
    if name in held:
        held[name][1] += 1
        try:
            yield
        finally:
            held[name][1] -= 1
        return
    DROPS.mkdir(parents=True, exist_ok=True)
    fh = open(DROPS / f".{name}.lock", "a+")
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"the {name} lock is held by another process")
                time.sleep(0.02)
        held[name] = [fh, 1]
        try:
            yield
        finally:
            held.pop(name, None)
            with contextlib.suppress(Exception):
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def with_lock(name: str):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            with file_lock(name):
                return fn(*a, **k)
        return wrapper
    return deco


@with_lock("state")
def cmd_undnc(args: argparse.Namespace) -> int:
    """Take an address OFF the do-not-contact list (the state's list and the plain file). For a mistaken opt-out only: the running daemon's older copy is not allowed to
    write the address back (`dnc_removed` is honoured by the next save_state, then cleared)."""
    st = load_state()
    addr = args.undnc.strip().lower()
    was = addr in {str(e).strip().lower() for e in st["do_not_contact"]} or addr in load_dnc()
    st["do_not_contact"] = [e for e in st["do_not_contact"] if str(e).strip().lower() != addr]
    st["dnc_removed"] = sorted({*(st.get("dnc_removed") or []), addr})
    bump_epoch(st)
    save_state(st)
    atomic_write_json(DNC_PATH, sorted(load_dnc() - {addr}))
    print(f"{addr} " + ("taken off the do-not-contact list (the next daemon save keeps it off)" if was else "was not on the do-not-contact list"))
    return 0


CLI_OWNED = ("paused", "bounce_events")                   # keys a CLI command (--resume) changes and the daemon must not overwrite with its older copy


def bump_epoch(st: dict[str, Any]) -> None:
    st["cli_epoch"] = int(st.get("cli_epoch") or 0) + 1


def save_state(st: dict[str, Any], path: Path = STATE_PATH) -> None:
    """Write the state under the state lock. If a CLI command changed the file since this process loaded it (its `cli_epoch` is newer), that command's work is
    kept: the do-not-contact list is the UNION of both, and a pause the operator cleared with --resume stays cleared. Everything else is the caller's."""
    with file_lock("state"):
        disk = read_json(path, None) if path.exists() else None
        if isinstance(disk, dict) and int(disk.get("cli_epoch") or 0) > int(st.get("cli_epoch") or 0):
            removed = {str(x).strip().lower() for x in (disk.get("dnc_removed") or [])}        # an address the operator took OFF the list (--undnc): the running daemon's older copy must not put it back
            st["do_not_contact"] = [e for e in dict.fromkeys([*(disk.get("do_not_contact") or []), *(st.get("do_not_contact") or [])]) if str(e).strip().lower() not in removed]
            st["dnc_removed"] = []
            for key in CLI_OWNED:
                if key in disk:
                    st[key] = disk[key]
            for acct_id, a in (disk.get("accounts") or {}).items():
                st.setdefault("accounts", {}).setdefault(acct_id, {})["paused"] = (a or {}).get("paused")
            st["cli_epoch"] = disk["cli_epoch"]
        atomic_write_json(path, st)


FRANCHISE_DOMAINS = frozenset({"kw.com", "remax.net", "remax.com", "coldwellbanker.com", "cbrealty.com", "cbmoves.com", "exprealty.com", "compass.com", "century21.com", "era.com",
                               "bhhs.com", "berkshirehathawayhs.com", "sothebysrealty.com", "realtyonegroup.com", "howardhanna.com", "ebby.com", "fathom.com", "realbroker.com"})


def opt_out_domains(*addresses: str) -> list[str]:
    """The corporate domains an opt-out should also block ("no more" from one person means nobody else at that firm is written to). Free webmail and the big
    national franchises are excluded: blocking gmail.com or kw.com for one agent's "no more" would remove thousands of unrelated people."""
    out: list[str] = []
    for a in addresses:
        dom = str(a or "").strip().lower().rpartition("@")[2]
        if dom and "." in dom and dom not in pg.FREE and dom not in FRANCHISE_DOMAINS and dom not in out:
            out.append(dom)
    return out


def dnc_hit(to: str, dnc: Iterable[str]) -> bool:
    """True when the address, or its corporate domain ("@acme.com" entries), is on the do-not-contact list."""
    to = str(to or "").strip().lower()
    dom = to.rpartition("@")[2]
    listed = dnc if isinstance(dnc, (set, frozenset)) else set(dnc)
    return to in listed or (bool(dom) and f"@{dom}" in listed)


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
    if str(rec.get("kind") or "") == "touch2":                  # an in-thread bump of an unanswered cold e-mail is still a cold send
        return False
    subject = str(rec.get("subject") or "").lstrip().lower()
    return (subject.startswith(("re:", "fwd:", "fw:")) or str(rec.get("wave") or "").lower() in WARM_WAVES
            or str(rec.get("kind") or "").lower() in WARM_WAVES or bool(rec.get("warm")))


def is_partner(rec: dict[str, Any]) -> bool:
    return rec.get("track") == "partner" or rec.get("wave") == "partner"


def sent_in_last(st: dict[str, Any], now: datetime, hours: float = 24.0, log_path: Path = LOG_PATH, track: str | None = None,
                 account: str | None = None) -> int:
    """Cold sends in the rolling window: this script's + the operator's log, accepted by SMTP (the "sending" intent rows and
    bounced / failed ones are separate: a bounced message was still sent and still counts). `track` "partner" counts only Track 1
    notes, "deal" everything else (the operator's own cold sends are deals), None both."""
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    n = 0
    for r in all_sends(st, log_path):
        status = str(r.get("status") or "")
        if r["_ts"] >= since and (_is_sent_status(status) or status.startswith("bounced")) and not is_warm(r):
            if (track is None or (track == "partner") == is_partner(r)) and (account is None or rec_account(r) == account):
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
    for it in queue:                                            # the listing record's phone and the hub, for the [CALL-NOW] alert
        to = str(it.get("to") or "").lower()
        if to in book:
            book[to].setdefault("phone", str(it.get("phone") or (it.get("sniper") or {}).get("agent_phone") or ""))
            book[to].setdefault("hub", str(it.get("market") or it.get("city") or ""))
            book[to].setdefault("name", str(it.get("agent_name") or it.get("name") or ""))
    return book


# -- mailboxes (the primary + up to 3 pool accounts) ----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Account:
    id: str                                    # "primary", "pool1" .. "pool3"
    user: str
    password: str = field(default="", repr=False)
    primary: bool = False

    @property
    def label(self) -> str:
        return self.user.partition("@")[0]

    @property
    def optics(self) -> bool:
        """The address itself reads like a brokerage ("...realestate@", "...realty@"): every e-mail from it says it is a principal."""
        return any(w in self.user.lower() for w in OPTICS_WORDS)

    @property
    def partner_first(self) -> bool:
        """Serves partner notes first and takes deals last (POOL_PARTNER_FIRST, default pool slot 2; and any brokerage-sounding address)."""
        m = re.fullmatch(r"pool(\d+)", self.id)
        return self.optics or bool(m and m.group(1) in PARTNER_FIRST_SLOTS)


def with_principal_line(body: str, account: Account | None) -> str:
    """From a brokerage-sounding mailbox, put the principal-not-agent sentence above the opt-out line of the footer (once)."""
    if account is None or not account.optics or PRINCIPAL_LINE in body:
        return body
    lines = body.rstrip("\n").split("\n")
    at = next((i for i, ln in enumerate(lines) if _OPT_OUT.search(ln)), len(lines))
    return "\n".join(lines[:at] + [PRINCIPAL_LINE] + lines[at:])


def load_accounts() -> list[Account]:
    """The primary mailbox first (SMTP_USER / SMTP_APP_PASSWORD), then every pool slot whose user AND password are set in .env.
    Slots are discovered from the environment (POOL_SMTP_<n>_USER, n = 1..POOL_MAX_SLOT, in numeric order: 2 before 10). A slot that isn't
    filled in yet is skipped, so the daemon runs cleanly with one mailbox. Never two entries for one address."""
    from core.config import load_dotenv
    load_dotenv()
    user, password = mail.primary_credentials()
    out = [Account("primary", user, password, True)]
    seen = {user.lower()}
    slots = sorted({int(m.group(1)) for k in os.environ if (m := re.fullmatch(r"POOL_SMTP_(\d+)_USER", k))
                    if 1 <= int(m.group(1)) <= POOL_MAX_SLOT})
    for n in slots:
        u = (os.environ.get(f"POOL_SMTP_{n}_USER") or "").strip()
        pw = mail.clean_app_password(os.environ.get(f"POOL_SMTP_{n}_PASS"))
        if u and pw and "@" in u and u.lower() not in seen:
            seen.add(u.lower())
            out.append(Account(f"pool{n}", u, pw))
    return out


def account_by_id(account_id: str | None) -> Account | None:
    wanted = account_id or "primary"
    return next((a for a in load_accounts() if a.id == wanted), None)


def _kw(account: Account | None) -> dict[str, Any]:
    """The primary mailbox is the default everywhere, so only a pool mailbox is passed explicitly."""
    return {} if account is None or account.primary else {"account": account}


def acct_state(st: dict[str, Any], account_id: str) -> dict[str, Any]:
    return st.setdefault("accounts", {}).setdefault(account_id, {})


def rec_account(rec: dict[str, Any]) -> str:
    return str(rec.get("account") or "primary")           # the operator's log and every pre-pool record are the primary's


def account_day(st: dict[str, Any], account: Account, now: datetime) -> int:
    """Day of the mailbox's sending life, 1 on its first-send date (ET); 1 before it has sent anything."""
    first = acct_state(st, account.id).get("first_send")
    try:
        return max(1, (now.astimezone(ET).date() - datetime.fromisoformat(str(first)).date()).days + 1) if first else 1
    except ValueError:
        return 1


HEALTH_MIN_SENDS = 5                                    # a mailbox's 7-day record counts once it has this many sends
HEALTH_STEPS = ((0.02, 0.60),)                           # (7-day hard-bounce rate at or above, share of its normal cap it may use): the mild band, 2% up to the fragile line
FRAGILE_RATE = 0.025                                     # ABOVE this 7-day hard-bounce rate a mailbox is fragile: 3 sends a day (2 from 6%), free-mail recipients only
FRAGILE_CAPS = ((0.06, 2), (FRAGILE_RATE, 3))


def bounce_health_factor(st: dict[str, Any], account: Account, now: datetime) -> float:
    """1.0 for a healthy mailbox; a mailbox whose 7-day hard-bounce rate is 2% or more gets a smaller share of its cap until the rate falls back under 2%
    (2-4% -> 60%, 4-6% -> 35%, 6%+ -> 20%). Soft failures (full inbox, dead server) never count. The brake (pause) is separate and stricter; this keeps a
    fragile mailbox from collecting more bounces on the way there, and sends the volume to the healthy ones (`choose_mailbox` picks the mailbox furthest
    under its own cap)."""
    week = len(own_sends(st, now, 24 * 7, account.id))
    if week < HEALTH_MIN_SENDS:
        return 1.0
    rate = hard_bounces_in(st, now, 24 * 7, account.id) / week
    return next((factor for floor, factor in HEALTH_STEPS if rate >= floor), 1.0)


def fragile_cap(st: dict[str, Any], account: Account, now: datetime) -> int | None:
    """The ultra-safe daily cap (3, or 2 from a 6% rate) of a mailbox whose 7-day hard-bounce rate is above 2.5% (with at least HEALTH_MIN_SENDS sends), else None."""
    week = len(own_sends(st, now, 24 * 7, account.id))
    if week < HEALTH_MIN_SENDS:
        return None
    rate = hard_bounces_in(st, now, 24 * 7, account.id) / week
    return next((cap for floor, cap in FRAGILE_CAPS if (rate >= floor if floor >= 0.06 else rate > floor)), None)


def fragile_ids(st: dict[str, Any], accounts: Iterable[Account], now: datetime) -> frozenset[str]:
    return frozenset(a.id for a in accounts if fragile_cap(st, a, now) is not None)


def free_webmail(address: str) -> bool:
    return str(address or "").strip().lower().rpartition("@")[2] in pg.FREE


PRIMARY_RESERVE_PATH = DROPS / "primary_reserve.json"     # {"slots": 10, "until": "<ET time>"}: slots of the primary's cap kept for the operator's own manual sends


def primary_reserved(now: datetime) -> int:
    raw = read_json(PRIMARY_RESERVE_PATH, {})
    try:
        if isinstance(raw, dict) and int(raw.get("slots") or 0) > 0 and now.astimezone(timezone.utc) < parse_when(raw["until"]).astimezone(timezone.utc):
            return int(raw["slots"])
    except (KeyError, ValueError, TypeError):
        pass
    return 0


def account_cap(account: Account, st: dict[str, Any], now: datetime) -> int:
    """Cold sends per rolling 24 h: the primary DAILY_CAP; a pool mailbox ramps 5 -> 10 -> 15 -> 20 by days since its first send. A mailbox on bounce
    probation (`bounce_health_factor`) gets a share of that, at least one a day."""
    if account.primary:
        base = DAILY_CAP
    else:
        day = account_day(st, account, now)
        base = next((cap for last, cap in POOL_RAMP if day <= last), POOL_CAP_AFTER)
    fragile = fragile_cap(st, account, now)
    if fragile is not None:
        base = min(base, fragile)                       # ultra-safe until the old bounces age out of the 7-day window
    else:
        factor = bounce_health_factor(st, account, now)
        base = base if factor >= 1.0 else max(1, int(base * factor))
    return max(0, base - primary_reserved(now)) if account.primary else base


# -- Gmail: Sent index (read-only) ---------------------------------------------------------------------------------------------
@dataclass
class SentIndex:
    to: set[str] = field(default_factory=set)
    subjects: list[str] = field(default_factory=list)          # normalized
    latest: datetime | None = None                              # newest message in Sent (any sender, any kind)
    ids: set[str] = field(default_factory=set)                  # Message-IDs in Sent
    count_24h_external: int = 0
    messages: list[tuple] = field(default_factory=list)          # (time, every To / Cc / Bcc address, subject, Message-ID) of each message; older 3-tuples are tolerated


def imap_connect(account: Account | None = None) -> tuple[imaplib.IMAP4_SSL, str]:
    from core.config import load_dotenv
    load_dotenv()
    user, password = (account.user, account.password) if account else mail.primary_credentials()
    if not user or not password:
        raise RuntimeError("SMTP_USER / SMTP_APP_PASSWORD are not set in .env")
    conn = imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=mail.ssl_context(), timeout=60)
    conn.login(user, password)
    return conn, user


def _special_folder(conn: imaplib.IMAP4_SSL, flag: str, default: str) -> str:
    """The mailbox carrying an IMAP special-use flag (\\Sent, \\Junk ...): found by the flag, so any interface language works."""
    typ, data = conn.list()
    for raw in data or []:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<flags>[^)]*)\)\s+"?(?P<sep>[^"\s]+)"?\s+(?P<name>.+)$', line)
        if m and flag in m.group("flags"):
            return m.group("name").strip().strip('"')
    return default


def _sent_folder(conn: imaplib.IMAP4_SSL) -> str:
    return _special_folder(conn, "\\Sent", "[Gmail]/Sent Mail")


def _spam_folder(conn: imaplib.IMAP4_SSL) -> str:
    return _special_folder(conn, "\\Junk", "[Gmail]/Spam")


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


def read_sent_index(days: int = 45, now: datetime | None = None, account: Account | None = None) -> SentIndex:
    """Gmail Sent, headers only, BODY.PEEK, read-only: everyone and every subject we already wrote, and when we last sent."""
    now = now or datetime.now(timezone.utc)
    idx = SentIndex()
    conn, user = imap_connect(account) if account else imap_connect()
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
            if when is not None:
                idx.messages.append((when.astimezone(timezone.utc), frozenset(addrs), str(msg.get("Subject") or ""), str(msg.get("Message-ID") or "").strip()))
            mid = str(msg.get("Message-ID") or "").strip()
            if mid:
                idx.ids.add(mid)
            if when and any(a != user.lower() for a in addrs):             # a note to ourselves ([AUTOPILOT-*], [DEAL-REPLY]) is no "manual send"
                if idx.latest is None or when > idx.latest:
                    idx.latest = when
                if when >= day_ago:
                    idx.count_24h_external += 1
    finally:
        with contextlib.suppress(Exception):
            conn.logout()
    return idx


def sent_has_message_id(message_id: str, account: Account | None = None) -> bool:
    """After a connection drop mid-send: did Gmail keep the message? (read-only HEADER search of Sent)"""
    conn, _ = imap_connect(account) if account else imap_connect()
    try:
        conn.select(f'"{_sent_folder(conn)}"', readonly=True)
        typ, data = conn.search(None, "HEADER", "Message-ID", message_id.strip("<>"))
        return typ == "OK" and bool(data and data[0].split())
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


# -- SMTP -----------------------------------------------------------------------------------------------------------------------
def build_message(to: str, subject: str, body: str, *, cold: bool = True, in_reply_to: str | None = None,
                  account: Account | None = None, references: str | None = None) -> tuple[Any, str]:
    from email.message import EmailMessage
    user = account.user if account else mail.primary_credentials()[0]      # no Reply-To: every mailbox gets its own replies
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
        msg["References"] = references or in_reply_to
    msg.set_content(body)
    return msg, mid


def send_smtp(msg: Any, account: Account | None = None) -> None:
    from core.config import load_dotenv
    load_dotenv()
    user, password = (account.user, account.password) if account else mail.primary_credentials()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=mail.ssl_context(), timeout=60) as smtp:
        smtp.login(user, password)
        smtp.send_message(msg)


def is_transient(exc: BaseException) -> bool:
    """A network hiccup, not a logic error: DNS failure, timeout, dropped / desynced IMAP line, TLS reset."""
    return isinstance(exc, (OSError, EOFError, imaplib.IMAP4.abort, ssl.SSLError)) or type(exc).__name__ in ("NoResolverConfiguration", "LifetimeTimeout")


def with_retry(fn: Callable[[], Any]) -> Any:
    """Run `fn`, trying again after each of RETRY_WAITS on a transient network failure (a new connection each time)."""
    for n in range(len(RETRY_WAITS) + 1):
        try:
            return fn()
        except Exception as exc:                                # noqa: BLE001
            if not is_transient(exc) or n == len(RETRY_WAITS):
                raise
            time.sleep(RETRY_WAITS[n])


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
    first = day.astimezone(ET).replace(hour=h, minute=mnt, second=0, microsecond=0)
    # the item's own time zone (its 8:30 AM local, in Eastern) can only make it LATER; northwest / southwest Indiana is Central
    tz_name = "America/Chicago" if st == "IN" and str(item.get("city") or "").strip().lower() in IN_CENTRAL_CITIES else item.get("timezone")
    if tz_name:
        try:
            local = day.astimezone(ZoneInfo(str(tz_name))).replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0)
            first = max(first, local.astimezone(ET))
        except Exception:                                       # noqa: BLE001 - an unknown zone name falls back to the state rule
            pass
    return first


def cold_hours(day: datetime) -> tuple[datetime, datetime] | None:
    """(open, close) in Eastern for the weekday of `day` (COLD_HOURS), or None when cold mail is closed that day (Sunday)."""
    n = day.astimezone(ET)
    h = COLD_HOURS.get(n.weekday())
    if not h:
        return None
    return (n.replace(hour=h[0][0], minute=h[0][1], second=0, microsecond=0), n.replace(hour=h[1][0], minute=h[1][1], second=0, microsecond=0))


def window_open(now: datetime) -> bool:
    """May a COLD e-mail go now? (Mon-Fri 8:30 AM-5:30 PM ET, Saturday 8:30-11:30 AM, never Sunday.) Replies use `reply_window_open`."""
    n = now.astimezone(ET)
    w = cold_hours(n)
    return bool(w) and w[0] <= n < w[1]


def reply_window_open(now: datetime) -> bool:
    """May a REPLY to someone who wrote to us go now? 8 AM-8 PM ET, every day of the week."""
    n = now.astimezone(ET)
    lo = n.replace(hour=REPLY_HOURS[0][0], minute=REPLY_HOURS[0][1], second=0, microsecond=0)
    hi = n.replace(hour=REPLY_HOURS[1][0], minute=REPLY_HOURS[1][1], second=0, microsecond=0)
    return lo <= n < hi


def next_window_start(now: datetime) -> datetime:
    """The next moment cold mail may start: today's open when it is before it or inside it, else the next open day's start (Sunday is skipped)."""
    n = now.astimezone(ET)
    for add in range(8):
        w = cold_hours(n + timedelta(days=add))
        if w and (w[0] > n or w[0] <= n < w[1]):
            return w[0]
    return n.replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0) + timedelta(days=1)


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

    def company_seen(self, item: dict[str, Any]) -> bool:
        """A partner company is never written to twice, from any mailbox: another person at its own (non-free-mail) domain, or the
        same company name, already got a note."""
        dom = str(item.get("to") or "").rpartition("@")[2].lower()
        name = re.sub(r"[^a-z0-9]+", "", str(item.get("company") or "").lower())
        if dom and dom not in FREE_MAIL and any(e.rpartition("@")[2] == dom for e in self.emails if e != str(item.get("to") or "").lower()):
            return True
        return bool(name) and any(re.sub(r"[^a-z0-9]+", "", str(r.get("company") or "").lower()) == name
                                  for r in all_sends(self.st, self.log_path)
                                  if _is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced"))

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
    if item.get("hand_only"):                                  # a warm thread the operator answers by hand: `--release` never lets the sender send it
        return "hold", f"hand-only, the operator sends it: {str(item.get('hand_only'))[:80]}"
    partner = item.get("track") == "partner"
    if state in state_rules().blocked or state in NEVER_NJ:      # a blocked state is named first, whatever else is true of the item
        return "permanent", state_block(item) or "New Jersey cold sends are off"
    if dnc_hit(to, ctx.dnc):
        return "permanent", "on the do-not-contact list" + (" (their firm's domain asked not to be contacted)" if to not in ctx.dnc else "")
    if to in ctx.bounced:
        return "permanent", "that address already bounced"
    if to in ctx.emails or ctx.street_seen(item):
        return "permanent", "already written to (address or street found in sent mail)"
    if partner and ctx.company_seen(item):
        return "permanent", "already written to (the same company was e-mailed from some mailbox)"
    blocked = state_block(item)                                # an uncleared state (no buyer marketing) or a missing statutory disclosure: only for mail that could still go
    if blocked:
        return "permanent", blocked
    why = cold_guard.risky_address(to)
    if why:
        return "permanent", why
    problems = (partner_copy_problems(item.get("body") or "", str(item.get("company") or "")) if partner
                else copy_problems(item.get("body") or ""))
    if problems:
        return "permanent", "copy: " + "; ".join(problems[:3])
    if now.astimezone(ET) < earliest_et(item, now):
        return "hold", f"{state or 'this state'} recipients wait until {earliest_et(item, now).strftime('%-I:%M %p')} ET"
    gate = (pg.partner_gate(item, live=ctx.check_dns) if partner
            else pg.deal_gate(item, live=ctx.check_dns, require_verified=GATE_REQUIRE_VERIFIED))     # every live check under a 30 s time box
    if not gate.ok:
        return ("hold" if gate.hold else "permanent"), gate.text()
    return None


# -- pause rules --------------------------------------------------------------------------------------------------------------------
def _pause_get(st: dict[str, Any], account: str) -> dict[str, Any] | None:
    return st.get("paused") if account == "primary" else acct_state(st, account).get("paused")


def _pause_put(st: dict[str, Any], account: str, value: dict[str, Any] | None) -> None:
    if account == "primary":
        st["paused"] = value
    else:
        acct_state(st, account)["paused"] = value


def held_mailboxes() -> dict[str, str]:
    """Mailboxes the OPERATOR keeps off cold sends (`--hold-mailbox`). A separate file, so no state write can lose it, and `--resume` (which only
    clears a brake) never releases it: only `--release-mailbox` does."""
    raw = read_json(MAILBOX_HOLDS_PATH, {})
    return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {}


def pause_active(st: dict[str, Any], now: datetime, account: str = "primary") -> dict[str, Any] | None:
    hold = held_mailboxes().get(account)
    if hold is not None:
        return {"until": None, "why": f"held by the operator: {hold}"[:140], "set": "operator-hold"}
    p = _pause_get(st, account)
    if not p:
        return None
    until = parse_iso(p.get("until"))
    if until is None:                                          # manual pause: stays until --resume
        return p
    return p if now.astimezone(timezone.utc) < until else None


def set_pause(st: dict[str, Any], why: str, now: datetime, days: float | None, account: str = "primary") -> None:
    """Pause ONE mailbox (its own block code, bounce brake or refused sign-in); the others keep sending."""
    until = utc_iso(now + timedelta(days=days)) if days else None
    cur = _pause_get(st, account) or {}
    if cur and cur.get("until") and until and str(cur["until"]) > until:
        return
    _pause_put(st, account, {"until": until, "why": why[:140], "set": utc_iso(now)})


def own_sends(st: dict[str, Any], now: datetime, hours: float, account: str | None = None) -> list[dict[str, Any]]:
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    out = []
    for rec in st.get("sends") or []:
        ts = parse_iso(rec.get("timestamp"))
        if (ts and ts >= since and (_is_sent_status(str(rec.get("status"))) or str(rec.get("status", "")).startswith("bounced"))
                and (account is None or rec_account(rec) == account)):
            out.append(rec)
    return out


def hard_bounces_in(st: dict[str, Any], now: datetime, hours: float, account: str | None = None) -> int:
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    return len({ev["email"] for ev in st.get("bounce_events") or []
                if ev.get("kind") == "hard" and (parse_iso(ev.get("ts")) or since) >= since
                and (account is None or rec_account(ev) == account)})


def check_bounce_rules(st: dict[str, Any], now: datetime, account: str = "primary") -> str | None:
    """Pause rules on hard bounces among ONE mailbox's sends: >4% over 20+ sends in 7 days (a pool mailbox: 10+), or 3 in 24 hours (a
    pool mailbox: 2). Another mailbox's bounces never count against this one."""
    primary = account == "primary"
    week = len(own_sends(st, now, 24 * 7, account))
    hard_week = hard_bounces_in(st, now, 24 * 7, account)
    if week >= (MIN_SENDS_FOR_RATE if primary else POOL_MIN_SENDS_FOR_RATE) and hard_week / week > BOUNCE_RATE_LIMIT:
        return f"hard bounces {hard_week}/{week} ({100 * hard_week / week:.1f}%) in 7 days is over {BOUNCE_RATE_LIMIT:.0%}"
    early = hard_bounces_in(st, now, 24, account)
    if early >= (EARLY_BRAKE if primary else POOL_EARLY_BRAKE):
        return f"{early} hard bounces in 24 hours"
    return None


def record_bounce(st: dict[str, Any], email_addr: str, kind: str, now: datetime, code: str = "", account: str | None = None) -> None:
    """kind: hard (counts, address dead), block (Google's own: pauses), soft (full inbox / server down: address kept off, not counted).
    The bounce belongs to the mailbox that sent to that address (its send record), so only THAT mailbox can be paused by it."""
    addr = (email_addr or "").strip().lower()
    if not addr:
        return
    acct = account or next((rec_account(r) for r in reversed(st["sends"]) if (r.get("to") or "").lower() == addr), "primary")
    if not any(ev["email"] == addr for ev in st["bounce_events"]):
        st["bounce_events"].append({"email": addr, "kind": kind, "ts": utc_iso(now), "code": code, "account": acct})
        prior = next((r for r in reversed(st["sends"]) if (r.get("to") or "").lower() == addr), {})
        tm.record("bounce", event_ts=now, mailbox_id=acct, channel="email", smtp_code=code, detail=f"kind={kind}",
                  dedupe=f"bounce:{hashlib.sha1(addr.encode()).hexdigest()[:12]}:{kind}",
                  **tm.fields_from_item({"id": prior.get("item"), "state": prior.get("state"), "kind": prior.get("kind"), "track": prior.get("track")},
                                        normalized_street=normalize_street(prior.get("street_key") or prior.get("street"))))
    st["bounce_events"] = st["bounce_events"][-300:]
    st["bounced"][addr] = utc_iso(now)
    for rec in st["sends"]:
        if (rec.get("to") or "").lower() == addr and rec.get("status") == "sent":
            rec["status"] = f"bounced_{kind}"
    if kind == "block":
        set_pause(st, f"Google block {code or ''}".strip(), now, BLOCK_PAUSE_DAYS, acct)
    rule = check_bounce_rules(st, now, acct) if kind in ("hard", "block") else None      # a full inbox / dead server never trips the brake
    if rule:
        set_pause(st, rule, now, None, acct)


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
                if why[1].startswith("pre-send gate") and skipped.get(key) != why[1]:
                    log(f"SKIP {it.get('street')}: {why[1]}")            # a gate refusal is logged once, with its reason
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
        if it.get("held") or it.get("hand_only") or attempts.get(key, 0) >= MAX_ATTEMPTS:
            continue
        why = refusal(it, cheap, now)
        if why is None or why[0] == "hold":
            n += 1
    return n


def allocate(*, deal_live: int, partner_live: int, deal_ready: bool, partner_ready: bool, deal_used: int, partner_used: int,
             now: datetime, total_cap: int = DAILY_CAP, partner_ceiling: int | None = None) -> str | None:
    """Which track sends next: "deal", "partner" or None. Partners are reserved up to PARTNER_RESERVE of the day's slots (Monday-Saturday;
    never more than `partner_ceiling`, the sum of the mailboxes' own partner caps) and deals the rest; a track with nothing left that
    could ever go gives ALL its slots to the other, and from OVERFLOW_AFTER a track with nothing sendable right now no longer holds the
    other back. The track further behind its share goes first."""
    n = now.astimezone(ET)
    partner_on = partner_live > 0 and n.weekday() not in PARTNER_DAYS_OFF
    deal_on = deal_live > 0
    ceiling = total_cap if partner_ceiling is None else min(total_cap, partner_ceiling)
    reserve = min(PARTNER_RESERVE, ceiling)
    partner_cap = reserve if deal_on else ceiling
    deal_cap = total_cap - reserve if partner_on else total_cap
    if (n.hour, n.minute) >= OVERFLOW_AFTER:
        if not (partner_on and partner_ready):
            deal_cap = total_cap
        if not (deal_on and deal_ready):
            partner_cap = ceiling
    options: list[tuple[float, int, str]] = []
    if deal_ready and deal_cap > 0 and deal_used < deal_cap:
        options.append((deal_used / deal_cap, 0, "deal"))
    if partner_on and partner_ready and partner_cap > 0 and partner_used < partner_cap:
        options.append((partner_used / partner_cap, 1, "partner"))
    return min(options)[2] if options else None


def choose(queue: list[dict[str, Any]], partner_queue: list[dict[str, Any]], ctx: Context, now: datetime, *, total_used: int,
           partner_used: int, skipped: dict[str, str] | None = None, total_cap: int = DAILY_CAP, partner_ceiling: int | None = None,
           partner_possible: bool = True) -> tuple[str | None, dict[str, Any] | None, list[tuple[dict[str, Any], str, str]]]:
    """(track, item, refusals met) for this moment: each track's first eligible item, then the slot allocation between them.
    `partner_possible` False = no mailbox has partner room left right now (a partner item is then "not ready", not "empty")."""
    deal_pick, deal_refused = pick_next(queue, ctx, now, skipped)
    partner_pick, partner_refused = pick_next(partner_queue, ctx, now, skipped) if partner_queue and partner_possible else (None, [])
    refused = deal_refused + partner_refused
    if deal_pick is None and partner_pick is None:
        return None, None, refused
    track = allocate(deal_live=live_count(queue, ctx, now), partner_live=live_count(partner_queue, ctx, now),
                     deal_ready=deal_pick is not None, partner_ready=partner_pick is not None,
                     deal_used=max(0, total_used - partner_used), partner_used=partner_used, now=now,
                     total_cap=total_cap, partner_ceiling=partner_ceiling)
    if track is None:                                           # something could go, but not in its track's share right now
        refused.append(({}, "hold", "each track's share of the day's slots is used for now (the other has items waiting on their time)"))
    return track, (partner_pick if track == "partner" else deal_pick if track == "deal" else None), refused


def next_gap_seconds(rng: random.Random | None = None) -> float:
    return (rng or random).uniform(*GAP_SECONDS)


_SENT_CACHE: dict[str, tuple[float, SentIndex]] = {}


def sent_index_for(account: Account, now: datetime) -> SentIndex:
    """One mailbox's Sent index, re-read at most every SENT_CACHE_SECONDS (four IMAP logins every 20-second tick would be rude)."""
    hit = _SENT_CACHE.get(account.id)
    if SENT_CACHE_SECONDS > 0 and hit and time.monotonic() - hit[0] < SENT_CACHE_SECONDS:
        return hit[1]
    idx = read_sent_index(now=now, **_kw(account))
    _SENT_CACHE[account.id] = (time.monotonic(), idx)
    return idx


def merge_sent(indexes: Iterable[SentIndex]) -> SentIndex:
    """ONE dedupe index across every mailbox: an address or a street written to from any of them is written to."""
    out = SentIndex()
    for ix in indexes:
        out.to |= ix.to
        out.subjects += ix.subjects
        out.messages += ix.messages
        out.ids |= ix.ids
        out.count_24h_external += ix.count_24h_external
        if ix.latest and (out.latest is None or ix.latest > out.latest):
            out.latest = ix.latest
    return out


def warn_account(st: dict[str, Any], account: Account, text: str, now: datetime) -> None:
    """One [AUTOPILOT-WARN] a day per mailbox and reason (sent through the primary: the one inbox the operator reads)."""
    day = now.astimezone(ET).strftime("%Y-%m-%d")
    state = acct_state(st, account.id)
    warned = state.get("warned")
    warned = dict(warned) if isinstance(warned, dict) else {}
    kind = re.sub(r"\(.*?\)|\d+", "", text)[:40]                # "unreadable for 3 polls (TimeoutError)" and "5 polls (gaierror)" are one problem
    if warned.get(kind) == day:
        return
    try:
        mail_self(f"{WARN_TAG} mailbox {account.label}: {text}"[:150], f"Mailbox {account.user}: {text}. The other mailboxes keep sending.")
    except Exception:                                           # noqa: BLE001 - the network is down: the alert is tried again next time
        return
    warned[kind] = day
    state["warned"] = warned


def choose_mailbox(track: str | None, usable: list[Account], used: dict[str, int], caps: dict[str, int],
                partner_used_by: dict[str, int], hold_pools: bool = False, to: str = "", fragile: frozenset[str] = frozenset()) -> Account | None:
    """Which ready mailbox sends this item. A partner note goes out of a POOL mailbox first (so the personal Gmail stays clean) and only
    from one with partner room left (PARTNER_PER_ACCOUNT); a deal goes out of the primary first and spills to a pool mailbox only when
    the primary is full / paused, or when no partner notes are waiting for those slots (`hold_pools`: then a deal waits for the primary,
    or None). Inside each group the mailbox furthest under its own cap goes first."""
    cands = [a for a in usable if track != "partner" or partner_used_by[a.id] < PARTNER_PER_ACCOUNT] or usable
    if to and not free_webmail(to):                     # a fragile mailbox takes only free-mail recipients: a custom domain goes out of a healthy mailbox or waits
        cands = [a for a in cands if a.id not in fragile]
        if not cands:
            return None
    if track != "partner" and hold_pools:
        cands = [a for a in cands if a.primary]
        if not cands:
            return None
    if track == "partner":      # pool mailboxes first, the partner-first ones before the others, the personal Gmail last
        return min(cands, key=lambda a: (a.primary, not a.partner_first, used[a.id] / caps[a.id]))
    return min(cands, key=lambda a: (not a.primary, a.partner_first, used[a.id] / caps[a.id]))      # deals: primary first, partner-first mailboxes last


def tick_send(now: datetime, *, queue: list[dict[str, Any]] | None = None, st: dict[str, Any] | None = None,
              start_at: datetime | None = None, rng: random.Random | None = None,
              partner_queue: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One send decision. Returns {"action": ..., ...}; sends at most one e-mail, from the mailbox that is furthest under its own cap.
    Every refusal is a reason, never a silent skip."""
    now = now.astimezone(ET)
    st = st if st is not None else load_state()
    if start_at and now < start_at.astimezone(ET):
        return {"action": "wait", "why": f"armed to start {start_at.astimezone(ET).strftime('%a %b %-d %-I:%M %p')} ET"}
    accounts = load_accounts()
    unpaused = [a for a in accounts if not pause_active(st, now, a.id)]
    if not unpaused:
        return {"action": "paused", "why": "; ".join(f"{a.label}: {(pause_active(st, now, a.id) or {}).get('why', '')}" for a in accounts)
                if len(accounts) > 1 else (pause_active(st, now) or {}).get("why", "")}
    if not window_open(now):
        return {"action": "wait", "why": "outside the cold-send hours (Mon-Fri 8:30 AM-5:30 PM ET, Saturday 8:30-11:30 AM, never Sunday)"}
    if not disk_ok():
        return {"action": "wait", "why": "less than 300 MB free on the disk (ENOSPC guard)"}
    nxt = parse_iso(st.get("next_send_after"))
    if nxt and now.astimezone(timezone.utc) < nxt:
        return {"action": "wait", "why": f"gap: next send not before {nxt.astimezone(ET).strftime('%-I:%M:%S %p')} ET"}
    recheck = parse_iso(st.get("idle_check_after"))
    if recheck and now.astimezone(timezone.utc) < recheck:        # Gmail is not logged in to every 20 s while nothing can go
        return {"action": "wait", "why": f"nothing could go at the last look; next look {recheck.astimezone(ET).strftime('%-I:%M %p')} ET"}
    caps = {a.id: account_cap(a, st, now) for a in unpaused}
    used = {a.id: sent_in_last(st, now, account=a.id) for a in unpaused}
    partner_used_by = {a.id: sent_in_last(st, now, track="partner", account=a.id) for a in unpaused}
    gap_wait = {a.id: parse_iso(acct_state(st, a.id).get("next_send_after")) for a in unpaused}
    ready = [a for a in unpaused if used[a.id] < caps[a.id]
             and not (gap_wait[a.id] and now.astimezone(timezone.utc) < gap_wait[a.id])]
    if not ready:
        if all(used[a.id] >= caps[a.id] for a in unpaused):
            why = (f"{caps[unpaused[0].id]} cold sends already in the rolling 24 hours" if len(accounts) == 1
                   else "every mailbox is at its 24-hour cap (" + ", ".join(f"{a.label} {used[a.id]}/{caps[a.id]}" for a in unpaused) + ")")
        else:
            soon = min(g for g in gap_wait.values() if g)
            why = f"every mailbox with room is inside its 8-12 minute gap (next one ready {soon.astimezone(ET).strftime('%-I:%M:%S %p')} ET)"
        return {"action": "wait", "why": why}
    queue = queue if queue is not None else load_queue()
    partner_queue = partner_queue if partner_queue is not None else load_partner_queue()
    indexes: dict[str, SentIndex] = {}
    errors: dict[str, str] = {}
    for a in accounts:                                          # EVERY mailbox's Sent feeds the one dedupe index
        try:
            indexes[a.id] = sent_index_for(a, now)
        except Exception as exc:                                # noqa: BLE001 - fail closed per mailbox: no Gmail, no send from it
            errors[a.id] = type(exc).__name__
            astate = acct_state(st, a.id)
            since = parse_iso(astate.get("sent_fail_since")) or now.astimezone(timezone.utc)
            astate["sent_fail_since"] = utc_iso(since)
            if not a.primary and (now.astimezone(timezone.utc) - since).total_seconds() >= SENT_WARN_AFTER_MINUTES * 60:
                warn_account(st, a, f"could not read its Gmail for {SENT_WARN_AFTER_MINUTES}+ minutes ({type(exc).__name__}): check the app password and that IMAP is on", now)
        else:
            acct_state(st, a.id).pop("sent_fail_since", None)
    usable = [a for a in ready if a.id in indexes]
    if not usable:
        st["idle_check_after"] = utc_iso(now + timedelta(minutes=2))
        save_state(st)
        first = next(iter(errors.values()), "unknown")
        return {"action": "wait", "why": f"Gmail Sent unreadable ({first}); nothing sent this tick"}
    manual = [a for a in usable if indexes[a.id].latest and (now.astimezone(timezone.utc) - indexes[a.id].latest).total_seconds() < MANUAL_GAP_SECONDS]
    usable = [a for a in usable if a not in manual]
    if not usable:
        latest = max(indexes[a.id].latest for a in manual)
        resume = latest + timedelta(seconds=MANUAL_GAP_SECONDS)
        return {"action": "wait", "why": f"a message left Gmail at {latest.astimezone(ET).strftime('%-I:%M %p')} ET: "
                                         f"4-minute gap until {resume.astimezone(ET).strftime('%-I:%M:%S %p')}"}
    sent = merge_sent(indexes.values())
    ctx = Context.build(st, sent)
    total_cap = sum(caps.values())
    partner_room = any(partner_used_by[a.id] < PARTNER_PER_ACCOUNT for a in usable)
    track, item, refused = choose(queue, partner_queue, ctx, now, total_used=sum(used.values()), partner_used=sum(partner_used_by.values()),
                                  skipped=st["skipped"], total_cap=total_cap, partner_ceiling=PARTNER_PER_ACCOUNT * len(unpaused),
                                  partner_possible=partner_room)
    if TOUCH2_ENABLED and not touch2_paused(now) and (item is None or track == "deal") and touch2_turn(st, now, total_cap, fresh_waiting=item is not None):
        bump = pick_touch2(st, queue, ctx, usable, now)
        if bump is not None:
            return send_item(bump[0], st, now, rng=rng, account=bump[1])
    if item is None:
        st["idle_check_after"] = utc_iso(now + timedelta(minutes=5))
        save_state(st)
        holds = [r for _i, k, r in refused if k == "hold"]
        return {"action": "idle", "why": holds[0] if holds else "nothing eligible left in the queue", "refused": len(refused)}
    primary_resting = any(a.primary and used[a.id] < caps[a.id] and a not in usable for a in unpaused)       # in its gap, not full
    partner_hungry = (bool(partner_queue) and now.weekday() not in PARTNER_DAYS_OFF and partner_room
                      and sum(partner_used_by.values()) < min(PARTNER_RESERVE, PARTNER_PER_ACCOUNT * len(unpaused))
                      and live_count(partner_queue, ctx, now) > 0)
    fragile = fragile_ids(st, accounts, now)
    sender = choose_mailbox(track, usable, used, caps, partner_used_by, hold_pools=partner_hungry and primary_resting, to=str(item.get("to") or ""), fragile=fragile)
    if sender is None:
        if fragile and not free_webmail(str(item.get("to") or "")):
            return {"action": "wait", "why": f"every ready mailbox is on bounce probation ({', '.join(sorted(fragile))}); a custom-domain recipient waits for a healthy one"}
        return {"action": "wait", "why": "the pool mailboxes' slots are held for partner notes; this deal waits for the primary mailbox"}
    return send_item(item, st, now, rng=rng, account=sender)


def send_item(item: dict[str, Any], st: dict[str, Any], now: datetime, rng: random.Random | None = None,
              account: Account | None = None) -> dict[str, Any]:
    """Write the intent, send, then commit the result: a crash between SMTP and the commit leaves a "sending" row that the next
    start resolves against Gmail's Sent folder (`resolve_pending`), so an e-mail is never sent twice and never lost."""
    account = account or load_accounts()[0]
    key = item.get("id") or item["street_key"]
    body = with_principal_line(clean_footer(item["body"]), account)
    blocked = state_block(item, body)                           # the last line of defence, on the FINAL body: a blocked state, or a state whose required
    if blocked:                                                 # disclosure (Indiana's sentence + legal name) is missing, never reaches SMTP
        st["skipped"][key] = blocked
        save_state(st)
        log(f"REFUSED at the send step {item.get('street')}: {blocked}")
        return {"action": "refused", "street": item.get("street"), "why": blocked, "account": account.id}
    msg, mid = build_message(item["to"], item["subject"], body, in_reply_to=item.get("in_reply_to"), **_kw(account))
    rec = {"timestamp": utc_iso(now), "to": item["to"], "subject": item["subject"], "street": item["street"],
           "state": item.get("state"), "item": key, "message_id": mid, "status": "sending",
           "track": "partner" if item.get("track") == "partner" else "deal", "account": account.id}
    if item.get("company"):
        rec["company"] = item["company"]
    if item.get("kind"):
        rec["kind"] = item["kind"]
        rec["touch2_of"] = item.get("touch2_of")
        rec["street_key"] = item.get("street_key")
    st["sends"].append(rec)
    st["idle_check_after"] = None
    save_state(st)                                             # intent on disk BEFORE the network call
    try:
        send_smtp(msg, **_kw(account))
    except Exception as exc:                                    # noqa: BLE001
        text = f"{type(exc).__name__}: {mail.redact(str(exc))}"
        if isinstance(exc, (smtplib.SMTPServerDisconnected, TimeoutError, ConnectionError)):
            with contextlib.suppress(Exception):
                if sent_has_message_id(mid, **_kw(account)):    # the line dropped AFTER Gmail took it
                    return commit_sent(item, st, rec, now, rng)
        st["sends"].remove(rec)
        code = cold_guard.google_block_code(text)
        account_fault = bool(code) or mail.sign_in_failed(exc)
        if not (account_fault and not account.primary):         # a pool mailbox's own fault never burns the deal's three tries
            st["attempts"][key] = st["attempts"].get(key, 0) + 1
        if code:
            set_pause(st, f"Gmail {code} on send", now, BLOCK_PAUSE_DAYS, account.id)
        elif mail.sign_in_failed(exc):
            set_pause(st, "Gmail refused the sign-in: run `python manage.py set-gmail`" if account.primary
                      else "Gmail refused this mailbox's sign-in: check its app password in .env", now, 1, account.id)
        elif isinstance(exc, smtplib.SMTPRecipientsRefused):
            record_bounce(st, item["to"], "hard", now, "refused", account=account.id)
        save_state(st)
        log(f"SEND FAILED {item['street']} via {account.label}: {mail.explain(exc, account.user)[:200]}")
        return {"action": "failed", "street": item["street"], "why": text[:200], "account": account.id}
    return commit_sent(item, st, rec, now, rng)


def commit_sent(item: dict[str, Any], st: dict[str, Any], rec: dict[str, Any], now: datetime, rng: random.Random | None = None,
                log_path: Path = LOG_PATH) -> dict[str, Any]:
    rec["status"] = "sent"
    rec["timestamp"] = utc_iso(now)
    acct_id = rec_account(rec)
    gap = next_gap_seconds(rng)
    state = acct_state(st, acct_id)
    state["next_send_after"] = utc_iso(now + timedelta(seconds=gap))                  # this mailbox: 8-12 minutes
    state.setdefault("first_send", now.astimezone(ET).strftime("%Y-%m-%d"))          # the pool warm-up ramp counts days from here
    multi = len(load_accounts()) > 1
    st["next_send_after"] = utc_iso(now + timedelta(seconds=(rng or random).uniform(*GLOBAL_GAP_SECONDS) if multi else gap))
    if rec.get("kind") == "touch2":                             # this listing is never bumped again
        st.setdefault("touch2_sent", {})[rec.get("street_key") or normalize_street(rec.get("street"))] = rec["timestamp"]
        for orig in st["sends"]:
            if orig.get("message_id") == rec.get("touch2_of"):
                orig["touch2_sent_at"] = rec["timestamp"]
    save_state(st)                                              # 1. the state file, atomically, right after SMTP accepts
    with file_lock("log"):                                      # mail_hub.py / the reply engine append to this same file from other processes
        raw = read_json(log_path, {}) or {}
        if not isinstance(raw, dict):
            raw = {}
        sends = list(raw.get("sends") or [])
        sends.append({"timestamp": rec["timestamp"], "sent_order": len(sends), "wave": "partner" if is_partner(rec) else "national",
                      "to": rec["to"], "subject": rec["subject"], "status": "sent", "message_id": rec["message_id"], "account": acct_id,
                      **({"kind": "touch2"} if rec.get("kind") == "touch2" else {})})
        raw["sends"] = sends
        atomic_write_json(log_path, raw)                        # 2. the operator's log, atomically, keys preserved
    log(f"SENT {item['street']} ({item.get('state')}) -> {item['to']} via {acct_id}")
    tm.record("send", event_ts=now, mailbox_id=acct_id, channel="email", dedupe=f"send:{tm.mid_key(rec['message_id'])}",
              **tm.fields_from_item({**item, "state": item.get("state") or rec.get("state"), "track": rec.get("track"), "kind": item.get("kind")},
                                    normalized_street=normalize_street(item.get("street_key") or item.get("street"))))
    return {"action": "sent", "street": item["street"], "to": item["to"], "message_id": rec["message_id"], "account": acct_id}


def resolve_pending(st: dict[str, Any], now: datetime, log_path: Path = LOG_PATH) -> int:
    """At start-up: a "sending" row left by a crash is checked against Gmail Sent by Message-ID (in the mailbox that was sending). Found =
    sent; not found = a failed attempt (safe to try again). If Gmail can't be read the row stays and the item is NOT picked again."""
    fixed = 0
    for rec in list(st["sends"]):
        if rec.get("status") != "sending":
            continue
        acct = account_by_id(rec.get("account"))
        if acct is None:
            continue
        try:
            found = sent_has_message_id(rec["message_id"], **_kw(acct))
        except Exception:                                       # noqa: BLE001
            continue
        if found:
            rec["status"] = "sent"
            raw = read_json(log_path, {}) or {}
            sends = list((raw.get("sends") if isinstance(raw, dict) else None) or [])
            if not any(s.get("message_id") == rec["message_id"] for s in sends):
                sends.append({"timestamp": rec["timestamp"], "sent_order": len(sends), "wave": "partner" if is_partner(rec) else "national",
                              "to": rec["to"], "subject": rec["subject"], "status": "sent", "message_id": rec["message_id"],
                              "account": rec_account(rec)})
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
    day_hours = cold_hours(start)
    end = day_hours[1] if day_hours else start.astimezone(ET).replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    t = start.astimezone(ET)
    accts = [a for a in load_accounts() if not pause_active(st, t, a.id)] or load_accounts()[:1]
    total_cap = sum(account_cap(a, st, t) for a in accts)
    ceiling = PARTNER_PER_ACCOUNT * len(accts)
    already = sum(sent_in_last(st, t, 24, log_path, account=a.id) for a in accts)
    partner_before = sum(sent_in_last(st, t, 24, log_path, track="partner", account=a.id) for a in accts)
    partner_queue = partner_queue or []
    slots: list[tuple[datetime, dict[str, Any]]] = []
    taken: set[str] = set()
    refused_final: dict[str, str] = {}
    while t < end and already + len(slots) < total_cap:
        remaining = [i for i in queue if (i.get("id") or i["street_key"]) not in taken]
        p_remaining = [i for i in partner_queue if (i.get("id") or i["street_key"]) not in taken]
        partner_now = partner_before + sum(1 for _t, it in slots if it.get("track") == "partner")
        _track, item, refused = choose(remaining, p_remaining, ctx, t, total_used=already + len(slots), partner_used=partner_now,
                                       total_cap=total_cap, partner_ceiling=ceiling)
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
    return {"slots": slots, "refused": refused_ids, "cap_used_before": already, "partner_used_before": partner_before, "total_cap": total_cap}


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
    print(f"\nCold sends already in the rolling 24 h before the window: {result['cap_used_before']} of {result.get('total_cap', DAILY_CAP)} "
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


_OPT_OUT_REPLY = re.compile(r"(?i)^\W*(?:please\s+)?(?:no\s+more|unsubscribe|stop(?:\s+(?:e-?mailing|contacting|sending|writing))?|remove\s+me|"
                            r"take\s+me\s+off|do\s*n.?o?t\s+(?:contact|e-?mail|write)|don'?t\s+(?:contact|e-?mail|write))\b")


_OPT_OUT_LAST = re.compile(r"(?i)^\W*(?:please\s+)?(?:no\s+more|unsubscribe|stop(?:\s+(?:e-?mailing|contacting|texting|sending|writing|calling)(?:\s+me)?)?|remove\s+me(?:\s+from.*)?|"
                           r"take\s+me\s+off.*|do\s*n.?o?t\s+(?:contact|e-?mail|text|call|write)(?:\s+me)?)\W*$")


def is_opt_out(theirs: str) -> bool:
    """A reply whose NEWEST words are an opt-out: it begins with the words our footer asks for ("no more", "unsubscribe", "stop emailing me", "remove me"), or ends with a short
    line that is nothing but one ("Send it over.\nStop"): a later "stop" supersedes an earlier "send it". The text is the newest human segment (quoted history and signature
    already cut by the caller)."""
    t = (theirs or "").strip()
    if _OPT_OUT_REPLY.search(t[:200]):
        return True
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    return bool(lines) and len(lines[-1]) <= 60 and bool(_OPT_OUT_LAST.match(lines[-1]))


def is_suppressed(st: dict[str, Any], *addresses: str, domain: bool = True) -> bool:
    """On the global do-not-contact list (state + the hand-kept file), by address or by whole "@domain": the ONE list every mailbox and the Voice path read."""
    listed = {str(e).strip().lower() for e in (st.get("do_not_contact") or [])} | {str(e).strip().lower() for e in load_dnc()}
    for a in addresses:
        a = (a or "").strip().lower()
        if a and (a in listed or (domain and "@" in a and "@" + a.rsplit("@", 1)[1] in listed)):
            return True
    return False


def suppress_global(st: dict[str, Any], *, addresses: Any = (), domains: Any = (), phones: Any = (), reason: str, now: datetime, save: bool = True) -> int:
    """Record a stop request or a permanent bounce on the ONE global list (`do_not_contact`: by address and "@domain", read by all five mailboxes, the reply engine and the
    Voice path) and, when anything was new, SAVE the state before returning: every caller does this BEFORE it creates an alert, a queue row or a draft, so a later "send it" /
    a crash / a second process can never act on a suppressed contact. Phones go to `do_not_contact_phones` (the operator's own numbers never do). Returns how many entries
    were new."""
    new = 0
    dnc = st.setdefault("do_not_contact", [])
    have = {str(e).strip().lower() for e in dnc}
    for a in addresses:
        a = str(a or "").strip().lower()
        if a and "@" in a and a not in have:
            dnc.append(a)
            have.add(a)
            new += 1
    for d in domains:
        d = f"@{str(d).strip().lower().lstrip('@')}"
        if len(d) > 1 and d not in have:
            dnc.append(d)
            have.add(d)
            new += 1
    book = st.setdefault("do_not_contact_phones", [])
    for ph in phones:
        digits = gv.norm_phone(ph)
        if digits and not hra.is_operator_phone(digits) and digits not in book:
            book.append(digits)
            new += 1
    if new:
        log_ = st.setdefault("suppression_log", [])
        log_.append({"ts": utc_iso(now), "reason": reason, "new": new})            # counts and a reason code only
        st["suppression_log"] = log_[-200:]
        if save:
            save_state(st)
    return new


def notify_desktop(title: str, text: str) -> None:
    """A macOS notification with a sound, so a hot reply is seen while the agent is still at the desk. Best effort; never raises."""
    if not HOT_NOTIFY:
        return
    clean = " ".join(str(text).split())[:180]
    with contextlib.suppress(Exception):
        subprocess.run(["osascript", "-e", f"display notification {json.dumps(clean)} with title {json.dumps(title)} sound name \"Glass\""], timeout=10, capture_output=True)


def log_hot(label: str, street: str, who: str, reasons: list[str]) -> None:
    """One line per hot reply in logs/hot_replies.log: time, mailbox, street, reasons. Never the reply text."""
    with contextlib.suppress(Exception):
        HOT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with HOT_LOG_PATH.open("a") as fh:
            fh.write(f"{datetime.now(ET):%Y-%m-%d %H:%M:%S} ET  {label}  {street}  <{who}>  {'; '.join(reasons)}\n")


def deal_reply_body(street: str, sender: str, when: str, theirs: str, our_subject: str, sent_at: str,
                    tag: str = SELF_TAG, mailbox: str = "", opted_out: bool = False, hot: list[str] | None = None) -> tuple[str, str]:
    subject = ("[HOT] " if hot else "") + f"{tag} {street}" + (" (OPT-OUT)" if opted_out else "")
    phones = phones_in(theirs)
    call = (f"HOT REPLY ({'; '.join(hot)}). CALL NOW: " + (", ".join(f"{p} (tel:{re.sub(chr(92) + 'D', '', p)})" for p in phones) if phones
                                                            else "no number in the reply: it is in their signature or the listing") + "\n\n") if hot else ""
    body = (call + f"New reply on {street}\n\nFrom: {sender}\nTo mailbox: {mailbox or 'primary'}\nWhen: {when}\nOur note: \"{our_subject}\" (sent {sent_at or 'earlier'})\n\n"
            f"--- their words (quoted history removed) ---\n{theirs or '(no text; open the thread in Gmail)'}\n---\n\n"
            + ("They asked to stop: the address is on the do-not-contact list for EVERY mailbox. Nothing more will be sent to them.\n\n" if opted_out else "")
            + "Answer it in the same Gmail thread" + (f" ({mailbox})" if mailbox else "")
            + ". This summary was written by the national autopilot; nothing was sent to them.")
    return subject, body


def gv_events() -> list[dict[str, Any]]:
    return gv.load(GV_PATH)["events"]


def process_voice(hdr: Any, raw_text: str, st: dict[str, Any], book: dict[str, dict[str, Any]], now: datetime, summarize: Callable[[str, str], None], *,
                  mailbox: str = "", quiet: bool = False) -> dict[str, Any]:
    """One Google Voice relay message (a text or a voicemail) from the operator's own Gmail: who sent it, which house, and what that changes. Records the event
    (Touch 2 then skips that house), links the number when it was recognised by name or by what the text says, applies the sender's own words the way an e-mail
    reply is applied (under contract / sold / dead marks, a stop request), and sends ONE [CALL-NOW] alert (attributed or not). `quiet` = a back-fill: no alert."""
    sender = email.utils.parseaddr(str(hdr.get("From") or ""))[1].lower()
    subject = str(hdr.get("Subject") or "")
    mid = str(hdr.get("Message-ID") or "").strip()
    vk = gv.kind(sender, subject) or "text"
    phone = gv.relay_phone(sender, subject)
    if phone and hra.is_operator_phone(phone):                 # the operator's own Voice / cell number is never a counterparty: no record, no link, no alert
        return {"mid": mid, "kind": vk, "phone": None, "how": "operator", "matches": [], "new": False, "name": ""}
    theirs = gv.strip_voice(raw_text)
    name = gv.display_name(str(hdr.get("From") or ""))
    try:
        when = email.utils.parsedate_to_datetime(str(hdr.get("Date") or ""))
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        when = now
    alert_ok = True
    with file_lock("gv"):
        store = gv.load(GV_PATH)
        if gv.is_ignored(store, phone):                         # a number the operator marked personal: not read further, not recorded, not alerted
            return {"mid": mid, "kind": vk, "phone": phone, "how": "ignored", "matches": [], "new": False, "name": name, "ignored": True}
        att = gv.attribute(phone=phone, name=name, text=theirs, phone_book=gv.book_from(store, load_partner_queue()), recipients=book, normalize=normalize_street)
        deals = [m for m in att.matches if not m.get("partner")]
        if phone and att.how in ("name", "text"):
            for m in deals:
                gv.link(store, phone, street_key=m["street_key"], street=m["street"], to=m["to"], name=m.get("name", ""), src=att.how)
        new = gv.record(store, mid=mid, ts=when, phone=phone, kind_=vk, how=att.how or "none", matches=att.matches)
        if new and not quiet and not att.attributed:
            alert_ok = gv.alert_due(store, phone, now)          # one alert per unattributed number per 6 hours
        gv.save(GV_PATH, store)
    out = {"mid": mid, "kind": vk, "phone": phone, "how": att.how, "matches": att.matches, "new": new, "name": name}
    if not new:
        return out
    said = classify_thread_status(theirs)
    for m in deals:
        if said and m.get("street"):
            set_thread_status(m["street"], said, "their text says so", "reply")        # never overwrites what the operator marked
    stop_text = is_opt_out(theirs)                                  # "STOP" / "no more" by text, attributed or not: the same promise as by e-mail
    stop = bool(att.attributed and stop_text)
    out["stop"] = [m["to"] for m in att.matches if m.get("to") and "@" in m["to"]] if stop else []
    if quiet:                                                       # a back-fill: marks are applied, nothing is alerted, the state is not rewritten (the CLI says what to run)
        return out
    already = is_suppressed(st, *[m["to"] for m in att.matches if m.get("to")], domain=False) or bool(phone and phone in (st.get("do_not_contact_phones") or []))
    if stop_text:                                                   # recorded and SAVED before any alert exists: a later "stop" supersedes an earlier "send it"
        suppress_global(st, addresses=out["stop"], phones=[phone] if phone else [], reason="opt_out:text", now=now)
        log(f"OPT-OUT by text from {gv.fmt_phone(phone or '')}: {len(out['stop'])} address(es) and the number added to do-not-contact; no [CALL-NOW]")
        tm.record("opt_out", event_ts=now, channel="sms", mailbox_id=mailbox.partition("@")[0] if mailbox else None, dedupe=f"optout:{tm.mid_key(mid)}",
                  thread_key=tm.thread_key(normalize_street(next((m.get("street") for m in att.matches if m.get("street")), ""))))
    if HOT_ALERTS and alert_ok and not stop_text and not already:
        streets = [m["street"] for m in att.matches if m.get("street")]
        place = (streets[0] if len(streets) == 1 else f"{len(streets)} houses ({streets[0]} ...)") if streets else ("buyer text" if att.attributed else "unattributed text")
        who = name or next((m.get("name") for m in att.matches if m.get("name")), "") or gv.fmt_phone(phone or "") or "unknown number"
        reasons = (["left you a voicemail"] if vk == "voicemail" else ["texted you"]) + hot_signal(theirs)
        partner = bool(att.matches) and all(m.get("partner") for m in att.matches)
        subj, body = hra.build_call_now(street=place, sender_name=who, sender=f"{gv.fmt_phone(phone or '')} by Google Voice", reasons=reasons, text=theirs, mailbox=mailbox,
                                        phones=[gv.fmt_phone(phone)] if phone else [], hub=str((book.get(deals[0]["to"]) or {}).get("hub") or "") if deals else "", partner=partner)
        if not att.attributed:
            body += (f"\n\nNobody matched this number, name or text. If it is an agent we wrote to, link it so Touch 2 stays quiet and the next text is recognised:\n"
                     f"  python scripts/national_autopilot.py --gv-link \"{gv.fmt_phone(phone or '')}\" --street \"<their street>\"")
        elif att.how != "phone":
            body += f"\n\n(Matched by {'the contact name' if att.how == 'name' else 'what the text says'}; the number is now linked to it.)"
        summarize(subj, body)
        notify_desktop(f"CALL NOW: {place}", f"{who} {'; '.join(reasons)}" + (f". Call {gv.fmt_phone(phone)}" if phone else ""))
        log_hot("VOICE", place, mailbox.partition("@")[0], reasons)
    return out


def learn_agent_phones(book: dict[str, dict[str, Any]], who: str, theirs: str, street: str) -> None:
    """A phone number in the signature of an agent's e-mail reply is how that agent's later TEXT is recognised: remember it for that house."""
    if not street or not who:
        return
    nums = [gv.norm_phone(p) for p in phones_in(theirs)]
    nums = [n for n in nums if n]
    if not nums:
        return
    with file_lock("gv"):
        store = gv.load(GV_PATH)
        added = False
        for n in nums:
            added |= gv.link(store, n, street_key=normalize_street(street), street=street, to=who, name=str((book.get(who) or {}).get("name") or ""), src="reply signature")
        if added:
            gv.save(GV_PATH, store)


def poll_inbox(st: dict[str, Any], book: dict[str, dict[str, Any]], now: datetime,
               summarize: Callable[[str, str], None], account: Account | None = None) -> dict[str, int]:
    """One read-only pass over the INBOX (BODY.PEEK, UIDs above the last seen). Replies from anyone we wrote to -> `summarize`
    (subject, body) once per Message-ID; bounce notices -> recorded. The very first pass only sets the cursor (no back-fill)."""
    counts = {"checked": 0, "replies": 0, "bounces": 0, "hard": 0, "auto": 0}
    conn, user = imap_connect(account) if account else imap_connect()
    slot = st["poll"] if account is None or account.primary else acct_state(st, account.id).setdefault("poll", {})     # one cursor per mailbox
    primary_mailbox = account is None or account.primary
    own_addresses = {a.user.lower() for a in load_accounts()} | {user.lower()}
    try:
        typ, _ = conn.select("INBOX", readonly=True)
        if typ != "OK":
            raise RuntimeError("could not open INBOX read-only")
        validity = ""
        typ, resp = conn.response("UIDVALIDITY")
        if resp and resp[0]:
            validity = resp[0].decode() if isinstance(resp[0], bytes) else str(resp[0])
        cursor = slot.get("last_uid")
        if slot.get("validity") != validity or cursor is None:
            typ, data = conn.uid("search", None, "ALL")
            uids = [int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else [])]
            slot.update({"validity": validity, "last_uid": max(uids) if uids else 0})
            return counts
        typ, data = conn.uid("search", None, f"UID {int(cursor) + 1}:*")
        uids = sorted(int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else []) if int(x) > int(cursor))
        if not uids:
            return counts
        heads = _fetch_headers(conn, [str(u).encode() for u in uids], "FROM TO SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES AUTO-SUBMITTED", uid=True)
        keys = {u: next((m for k, m in heads if k == str(u).encode()), None) for u in uids}
        def handle(uid: int) -> None:
            hdr = keys.get(uid)
            if hdr is None:
                return
            counts["checked"] += 1
            _name, sender = email.utils.parseaddr(str(hdr.get("From") or ""))
            sender = sender.lower()
            subject = str(hdr.get("Subject") or "")
            mid = str(hdr.get("Message-ID") or "").strip()
            if not sender or sender in own_addresses or (mid and mid in st["replies_seen"]):
                return
            if gv.is_relay(sender):                             # a Google Voice text / voicemail on the operator's own phone: who sent it, which house
                vk = gv.kind(sender, subject)
                if vk in ("text", "voicemail") and gv.is_ignored(gv.load(GV_PATH), gv.relay_phone(sender, subject)):
                    vk = None                                   # a personal number: the body is never even fetched
                if vk in ("text", "voicemail"):
                    typ, blob = conn.uid("fetch", str(uid), "(BODY.PEEK[]<0.60000>)")
                    raw = b""
                    for part in blob or []:
                        if isinstance(part, tuple):
                            raw = part[1]
                    full = email.message_from_bytes(raw, policy=email.policy.default) if raw else hdr
                    res = process_voice(hdr, _text_of(full), st, book, now, summarize, mailbox=user)
                    if res["new"]:
                        counts["gv_texts"] = counts.get("gv_texts", 0) + 1
                        counts["gv_attributed" if res["matches"] else "gv_unattributed"] = counts.get("gv_attributed" if res["matches"] else "gv_unattributed", 0) + 1
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                return
            is_bounce = bool(_REAL_BOUNCE_SENDER.match(sender)) or bool(re.search(r"(?i)delivery status notification|undeliverable|mail delivery", subject))
            refs = f"{hdr.get('In-Reply-To') or ''} {hdr.get('References') or ''}"
            ours = any((r.get("message_id") or "") and (r.get("message_id") in refs) for r in st["sends"])
            from_known = sender in book
            street_hit = next((a for a, info in book.items()
                               if info.get("track") != "partner" and street_in(subject, normalize_street(info.get("street")))), None)
            if not (is_bounce or from_known or ours or street_hit):
                return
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
                    if kind in ("hard", "block"):               # a permanent failure is a global suppression (st["bounced"] is by address, read by every mailbox): saved NOW
                        save_state(st)
                    counts["hard"] += 1 if kind == "hard" else 0
                    log(f"BOUNCE {kind} {who}")
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                return
            auto = _AUTO.search(subject) or str(hdr.get("Auto-Submitted") or "").lower().startswith("auto")
            if auto:
                counts["auto"] += 1
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                return
            who = sender if from_known else (street_hit or sender)
            info = book.get(who) or book.get(sender) or {}
            street = info.get("street") or street_of_subject(subject)
            partner = info.get("track") == "partner"
            theirs = strip_quoted(text)
            if not partner:
                learn_agent_phones(book, who if who in book else sender, theirs, street)
            said = classify_thread_status(theirs)
            if said and street and not partner:
                set_thread_status(street, said, "their reply says so", "reply")     # never overwrites what the operator marked
                counts["marked_" + said] = counts.get("marked_" + said, 0) + 1
            opted_out = is_opt_out(theirs)
            was_suppressed = is_suppressed(st, sender, who, domain=False)     # stopped earlier (by e-mail, by text, on any mailbox): a later "send it" never raises a [CALL-NOW]
            if opted_out:                                       # CAN-SPAM: honored at once, for EVERY mailbox (the list is by address) and SAVED before any alert is built
                doms = opt_out_domains(sender, who)             # and their firm: nobody else at that company is written to either
                suppress_global(st, addresses={sender, who}, domains=doms, reason="opt_out:email", now=now)
                for dom in doms:
                    log(f"OPT-OUT domain @{dom}: added to do-not-contact (not a free-mail or national-franchise domain)")
                counts["opt_outs"] = counts.get("opt_outs", 0) + 1
                log(f"OPT-OUT {sender}: added to do-not-contact")
            hot = hot_signal(theirs) if HOT_ALERTS and not opted_out and not was_suppressed else []
            phones = phones_in(theirs)
            if hot:                                             # the operator should call while the agent is still at the desk: ONE crisp [CALL-NOW] first
                counts["hot"] = counts.get("hot", 0) + 1
                cn_subj, cn_body = hra.build_call_now(street=street, sender_name=hra.display_name(str(hdr.get("From") or ""), sender), sender=sender, reasons=hot, text=theirs,
                                                      mailbox=user, phones=phones, listing_phone=str(info.get("phone") or ""), hub=str(info.get("hub") or ""), partner=partner)
                summarize(cn_subj, cn_body)
                notify_desktop(f"CALL NOW: {street}", f"{'; '.join(hot)}" + (f". Call {phones[0]}" if phones else ""))
                log_hot("PARTNER" if partner else "DEAL", street, user.partition("@")[0], hot)
            subj, body = deal_reply_body(street, sender, str(hdr.get("Date") or ""), theirs, info.get("subject", ""),
                                         info.get("ts", ""), tag=PARTNER_TAG if partner else SELF_TAG, mailbox=user, opted_out=opted_out)
            if not primary_mailbox:
                subj = f"{subj} [via {user.partition('@')[0]}]"
            summarize(subj, body)
            counts["replies"] += 1
            tkey = tm.thread_key(normalize_street(street))
            tm.record("reply", event_ts=now, thread_key=tkey, mailbox_id=(account.id if account else "primary"), state=info.get("state"), channel="email",
                      distress_segment=("buyer" if partner else None), detail=("optout" if opted_out else None), dedupe=f"reply:{tm.mid_key(mid)}")
            if opted_out:
                tm.record("opt_out", event_ts=now, thread_key=tkey, mailbox_id=(account.id if account else "primary"), state=info.get("state"), channel="email",
                          dedupe=f"optout:{tm.mid_key(mid)}")
            counts["partner_replies"] = counts.get("partner_replies", 0) + (1 if partner else 0)
            st["reply_events"] = (st.get("reply_events") or [])[-299:] + [{"ts": utc_iso(now), "track": "partner" if partner else "deal"}]
            if mid:
                st["replies_seen"][mid] = utc_iso(now)

        for uid in uids:
            try:
                handle(uid)
            except Exception as exc:                            # noqa: BLE001
                # the cursor has NOT moved past this message: the next poll reads it again (2026-11-23: a read timeout on a reply's body
                # used to move the cursor first, so Sheila's second reply was never alerted)
                fails = slot.get("fail") if isinstance(slot.get("fail"), dict) else {}
                n = (fails.get("n", 0) + 1) if fails.get("uid") == uid else 1
                slot["fail"] = {"uid": uid, "n": n}
                if not is_transient(exc) and n >= POLL_GIVE_UP:
                    log(f"GAVE UP on message uid {uid} after {n} polls ({type(exc).__name__}); moving on")
                    counts["skipped"] = counts.get("skipped", 0) + 1
                    slot["last_uid"] = max(int(slot.get("last_uid") or 0), uid)
                    slot["fail"] = None
                    continue
                raise
            slot["last_uid"] = max(int(slot.get("last_uid") or 0), uid)
            slot["fail"] = None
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


READ_FAIL_RED = 2                       # consecutive failed authenticated reads of one mailbox before it is RED
READ_STALE_MINUTES = 25                 # inside the 8 AM-9 PM poll window, a mailbox whose last successful authenticated read is older than this is RED


def mailbox_read_health(st: dict[str, Any], now: datetime, accounts: list[Account] | None = None) -> dict[str, dict[str, Any]]:
    """Per mailbox: did its last AUTHENTICATED read succeed? `poll.last_poll` is stamped before the loop (an ATTEMPT), so a mailbox whose login was revoked still looked
    healthy; this reads the per-account checkpoint `tick_poll` writes only after a successful read (`last_auth_read_ok`) and the consecutive failure count."""
    out: dict[str, dict[str, Any]] = {}
    n = now.astimezone(ET)
    in_window = POLL_START <= (n.hour, n.minute) < POLL_END
    attempt = parse_iso((st.get("poll") or {}).get("last_poll"))
    for a in accounts if accounts is not None else load_accounts():
        astate = (st.get("accounts") or {}).get(a.id) or {}
        fails = int(astate.get("poll_fail") or 0)
        last_ok = parse_iso(astate.get("last_auth_read_ok"))
        why = None
        if fails >= READ_FAIL_RED:
            why = f"{fails} failed authenticated reads in a row ({astate.get('last_auth_error') or 'error'})"
        elif in_window and last_ok is not None and now - last_ok > timedelta(minutes=READ_STALE_MINUTES):
            why = f"last successful authenticated read {int((now - last_ok).total_seconds() // 60)} min ago"
        elif in_window and last_ok is None and attempt is not None and now - attempt > timedelta(minutes=READ_STALE_MINUTES):
            why = "no successful authenticated read on record"
        out[a.id] = {"healthy": why is None, "fails": fails, "last_auth_read_ok": astate.get("last_auth_read_ok"), "why": why}
    return out


def tick_poll(now: datetime, st: dict[str, Any] | None = None, queue: list[dict[str, Any]] | None = None) -> dict[str, int] | None:
    """Every configured mailbox's INBOX, read-only, each with its own cursor; a failing mailbox never stops the others. Alerts about a reply
    in any mailbox go to the primary (the one the operator reads) and say which mailbox got it."""
    st = st if st is not None else load_state()
    if not poll_due(st, now):
        return None
    st["poll"]["last_poll"] = utc_iso(now)
    book = known_recipients(st, queue or [])
    total: dict[str, int] = {}
    for acct in load_accounts():
        astate = acct_state(st, acct.id)
        try:
            counts = with_retry(lambda acct=acct: poll_inbox(st, book, now, mail_self, **_kw(acct)))
        except Exception as exc:                                # noqa: BLE001 - one bad poll never stops the daemon
            log(f"poll failed ({acct.label}): {type(exc).__name__}: {mail.redact(str(exc))[:160]}")
            total["error"] = total.get("error", 0) + 1
            astate["poll_fail"] = int(astate.get("poll_fail") or 0) + 1
            astate["last_auth_fail"] = utc_iso(now)
            astate["last_auth_error"] = type(exc).__name__                          # the class only: never the server's message
            if not acct.primary and astate["poll_fail"] >= POLL_WARN_AFTER:        # a one-off blip is not an alert
                warn_account(st, acct, f"inbox unreadable for {astate['poll_fail']} polls in a row ({type(exc).__name__})", now)
            continue
        astate["poll_fail"] = 0
        astate["last_auth_read_ok"] = utc_iso(now)                                  # the checkpoint: written ONLY after this mailbox's authenticated read succeeded
        astate.pop("last_auth_error", None)
        for k, v in counts.items():
            total[k] = total.get(k, 0) + v
        try:                                                    # the Spam folder (headers only): a reply Gmail hid is still a reply
            spam = with_retry(lambda acct=acct: poll_spam(st, book, now, mail_self, **_kw(acct)))
            astate["spam_fail"] = 0
            for k, v in spam.items():
                total[k] = total.get(k, 0) + v
        except Exception as exc:                                # noqa: BLE001 - a Spam-folder problem never stops the INBOX poll
            astate["spam_fail"] = int(astate.get("spam_fail") or 0) + 1
            log(f"spam poll failed ({acct.label}): {type(exc).__name__}: {mail.redact(str(exc))[:160]}")
            if astate["spam_fail"] >= POLL_WARN_AFTER:
                warn_account(st, acct, f"Spam folder unreadable for {astate['spam_fail']} polls in a row ({type(exc).__name__}): "
                                       "replies filed as spam can't be seen, and Touch-2 bumps wait", now)
    save_state(st)
    if total.get("replies") or total.get("bounces") or total.get("spam_replies"):
        log(f"poll: {total}")
    return total


# -- the INBOX as data (read-only) -------------------------------------------------------------------------------------------------
_INBOUND_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def inbound_messages(account: Account, now: datetime, days: int = 14) -> list[dict[str, Any]]:
    """Headers only (BODY.PEEK, read-only) of the last `days` of one mailbox's INBOX **and its Spam folder**: sender, subject, time, Message-ID, a
    kind ("bounce", "auto" = out of office, or "mail") and the folder ("inbox" / "spam"). A reply that Gmail filed as spam is still an answer:
    it must never be bumped as "unanswered". Cached for INBOUND_CACHE_SECONDS. Raises when EITHER folder can't be read (callers then do nothing:
    "can't tell whether they answered" is never "no")."""
    hit = _INBOUND_CACHE.get(account.id)
    if INBOUND_CACHE_SECONDS > 0 and hit and time.monotonic() - hit[0] < INBOUND_CACHE_SECONDS:
        return hit[1]
    conn, _user = imap_connect(account) if not account.primary else imap_connect()
    out: list[dict[str, Any]] = []
    try:
        for folder, label in (("INBOX", "inbox"), (None, "spam")):
            name = "INBOX" if folder else f'"{_spam_folder(conn)}"'
            typ, _ = conn.select(name, readonly=True)
            if typ != "OK":
                raise RuntimeError(f"could not open the {label} folder read-only")
            since = (now - timedelta(days=days)).strftime("%d-%b-%Y")
            typ, data = conn.search(None, "SINCE", since)
            ids = (data[0].split() if typ == "OK" and data and data[0] else [])[-1500:]
            for _uid, msg in _fetch_headers(conn, ids, "FROM SUBJECT DATE MESSAGE-ID AUTO-SUBMITTED IN-REPLY-TO REFERENCES"):
                sender = email.utils.parseaddr(str(msg.get("From") or ""))[1].lower()
                subject = str(msg.get("Subject") or "")
                try:
                    when = email.utils.parsedate_to_datetime(str(msg.get("Date") or ""))
                    when = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
                except (TypeError, ValueError):
                    continue
                bounce = bool(_REAL_BOUNCE_SENDER.match(sender)) or bool(re.search(r"(?i)delivery status notification|undeliverable|mail delivery", subject))
                auto = bool(_AUTO.search(subject)) or str(msg.get("Auto-Submitted") or "").lower().startswith("auto")
                out.append({"from": sender, "subject": subject, "ts": when, "mid": str(msg.get("Message-ID") or "").strip(),
                            "voice_phone": gv.relay_phone(sender, subject) if gv.kind(sender, subject) in ("text", "voicemail") else None,
                            "kind": "bounce" if bounce else "auto" if auto else "mail", "folder": label,
                            "thread": f"{msg.get('In-Reply-To') or ''} {msg.get('References') or ''}"})
    finally:
        with contextlib.suppress(Exception):
            conn.logout()
    _INBOUND_CACHE[account.id] = (time.monotonic(), out)
    return out


SPAM_FIRST_PASS_DAYS = 14               # the first look at a Spam folder reads this far back (known recipients only) ...
SPAM_FIRST_PASS_ALERTS = 15             # ... and mails at most this many "a reply is in Spam" alerts at once
SPAM_FIRST_PASS_SCAN = 400


def poll_spam(st: dict[str, Any], book: dict[str, dict[str, Any]], now: datetime, summarize: Callable[[str, str], None],
              account: Account | None = None) -> dict[str, int]:
    """One read-only pass over the Spam / Junk folder (found by its \\Junk flag): HEADERS ONLY (BODY.PEEK), UIDs above the cursor. A message from
    anyone we wrote to (or naming a street we wrote about) becomes ONE alert ("a reply is in your Spam folder: mark it Not spam and answer"),
    once per Message-ID. Nothing is moved, flagged or downloaded; the message text is never read. The first pass looks back
    SPAM_FIRST_PASS_DAYS for known senders only (replies already sitting there) and sets the cursor."""
    counts = {"spam_checked": 0, "spam_replies": 0}
    conn, user = imap_connect(account) if account else imap_connect()
    slot = st["poll"] if account is None or account.primary else acct_state(st, account.id).setdefault("poll", {})
    own_addresses = {a.user.lower() for a in load_accounts()} | {user.lower()}
    try:
        typ, _ = conn.select(f'"{_spam_folder(conn)}"', readonly=True)
        if typ != "OK":
            raise RuntimeError("could not open the Spam folder read-only")
        validity = ""
        typ, resp = conn.response("UIDVALIDITY")
        if resp and resp[0]:
            validity = resp[0].decode() if isinstance(resp[0], bytes) else str(resp[0])
        cursor = slot.get("spam_uid")
        first = slot.get("spam_validity") != validity or cursor is None
        crit = "ALL" if first else f"UID {int(cursor) + 1}:*"
        typ, data = conn.uid("search", None, crit)
        uids = sorted(int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else []) if first or int(x) > int(cursor))
        top = max(uids) if uids else (int(cursor) if cursor is not None and not first else 0)
        if first:
            uids = uids[-SPAM_FIRST_PASS_SCAN:]
        if uids:
            heads = _fetch_headers(conn, [str(u).encode() for u in uids], "FROM SUBJECT DATE MESSAGE-ID", uid=True)
            horizon = now.astimezone(timezone.utc) - timedelta(days=SPAM_FIRST_PASS_DAYS)
            alerts = 0
            for _k, hdr in heads:
                counts["spam_checked"] += 1
                sender = email.utils.parseaddr(str(hdr.get("From") or ""))[1].lower()
                subject = str(hdr.get("Subject") or "")
                mid = str(hdr.get("Message-ID") or "").strip()
                if not sender or sender in own_addresses or (mid and mid in st["replies_seen"]):
                    continue
                if first:
                    try:
                        when = email.utils.parsedate_to_datetime(str(hdr.get("Date") or ""))
                        if (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc) < horizon:
                            continue
                    except (TypeError, ValueError):
                        continue
                known = sender in book
                street_hit = next((info.get("street") for _a, info in book.items()
                                   if info.get("track") != "partner" and street_in(subject, normalize_street(info.get("street")))), None)
                if not (known or street_hit):
                    continue
                if first and alerts >= SPAM_FIRST_PASS_ALERTS:
                    continue
                info = book.get(sender) or {}
                street = info.get("street") or street_hit or street_of_subject(subject)
                partner = info.get("track") == "partner"
                tag = PARTNER_TAG if partner else SELF_TAG
                summarize(f"{tag} {street} (IN SPAM)",
                          f"A reply from {sender} about {street} is sitting in the SPAM folder of {user}.\n"
                          f"Subject: {subject[:120]}\nDate: {hdr.get('Date') or 'unknown'}\n\n"
                          "Open Gmail, go to Spam, open it, press \"Not spam\" and answer it. The sender will not get a follow-up bump while this is open.")
                counts["spam_replies"] += 1
                alerts += 1
                notify_desktop(f"Reply in SPAM: {street}", f"{sender} answered; open Gmail > Spam > Not spam")
                log_hot("SPAM", street, user.partition("@")[0], ["reply is in the spam folder"])
                st["spam_replies"] = {**(st.get("spam_replies") or {}), sender: utc_iso(now)}
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
        slot["spam_validity"] = validity
        slot["spam_uid"] = max(top, int(cursor) if cursor is not None and not first else 0)     # moved only after every header was handled
    finally:
        with contextlib.suppress(Exception):
            conn.logout()
    return counts


# -- Touch 2: ONE in-thread bump of a deal e-mail nobody answered ---------------------------------------------------------------------
def clean_footer(body: str) -> str:
    """Drop the stock "A business solicitation from <name>." line (it reads as boilerplate); the postal address and the opt-out line stay.
    Statutory text is NEVER dropped with it: when a state's required sentence (Indiana's "This solicitation is not from a licensed real estate
    professional.") or a "Solicitor:" / "Expected purchaser" line shares that line, only the stock phrase goes and the statutory text stays on its
    own line (2026-11-26: the old whole-line delete had silently removed Indiana's sentence from three notes that were sent)."""
    protected = sg.protected_texts(state_rules())

    def keep_statutory(m: re.Match[str]) -> str:
        line = m.group(0)
        at = min((line.find(t) for t in protected if t in line), default=-1)
        if at < 0:
            return ""                                           # only the stock phrase: gone, as before
        return line[at:] if line.endswith("\n") else line[at:] + "\n"

    return re.sub(r"\n{3,}", "\n\n", AD_LINE.sub(keep_statutory, body))


def ensure_state_disclosure(body: str, state: Any, kind: str = sg.LISTING_INQUIRY) -> str:
    """For a body the CODE writes (a Touch-2 bump): add the state's disclosure lines above the postal address when its law needs them and they
    are missing. Queued items are never edited: they are checked, and refused if they lack the lines."""
    rules = state_rules()
    if sg.disclosure_problem(state, kind, body, rules) is None:
        return body
    lines = body.rstrip("\n").split("\n")
    at = next((i for i, ln in enumerate(lines) if _FOOTER_ADDRESS.search(ln)), len(lines))
    return "\n".join(lines[:at] + sg.disclosure_lines(state, rules) + lines[at:])


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th `weekday` (Mon = 0) of a month; n = -1 is the last one."""
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def us_federal_holidays(year: int) -> dict[date, str]:
    """The days the federal government observes in `year` (5 U.S.C. 6103): a fixed-date holiday on a Saturday is observed the Friday before,
    on a Sunday the Monday after. Thanksgiving 2026 = Thursday Nov 26. (The day AFTER Thanksgiving is not a federal holiday.)"""
    out: dict[date, str] = {}
    for (m, d), name in {(1, 1): "New Year's Day", (6, 19): "Juneteenth", (7, 4): "Independence Day", (11, 11): "Veterans Day", (12, 25): "Christmas Day"}.items():
        day = date(year, m, d)
        out[day - timedelta(days=1) if day.weekday() == 5 else day + timedelta(days=1) if day.weekday() == 6 else day] = name
    out[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    out[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    out[_nth_weekday(year, 5, 0, -1)] = "Memorial Day"
    out[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    out[_nth_weekday(year, 10, 0, 2)] = "Columbus Day"
    out[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    return out


def is_business_day(d: date) -> bool:
    """Monday-Friday and not a federal holiday (next year's New Year's Day can be observed on Dec 31, so next year is checked too)."""
    return d.weekday() < 5 and d not in us_federal_holidays(d.year) and d not in us_federal_holidays(d.year + 1)


def weekdays_between(a: datetime, b: datetime) -> int:
    """Business days after `a`'s date up to and including `b`'s date: weekends and US federal holidays do not count (Touch 2's "3 weekdays")."""
    d, end, n = a.astimezone(ET).date(), b.astimezone(ET).date(), 0
    while d < end:
        d += timedelta(days=1)
        n += is_business_day(d)
    return n


def parse_when(text: str) -> datetime:
    """"2026-11-30" (08:30 ET), "2026-11-30 08:30" or "2026-11-30T14:00" -> an aware ET datetime; an offset in the text is honoured."""
    raw = str(text).strip().replace(" ", "T")
    when = datetime.fromisoformat(raw if "T" in raw else raw + "T08:30")
    return when if when.tzinfo else when.replace(tzinfo=ET)


_FAR_FUTURE = datetime(9999, 1, 1, tzinfo=timezone.utc)


def touch2_not_before() -> datetime | None:
    """No Touch-2 bump before this moment (None = none). The control file wins when it exists (so the pause can change with no code change and
    no restart); a missing OR unreadable file falls back to TOUCH2_NOT_BEFORE_DEFAULT, so a corrupt file never lifts the pause."""
    raw = read_json(TOUCH2_CONTROL_PATH, None) if TOUCH2_CONTROL_PATH.exists() else None
    if isinstance(raw, dict):
        if raw.get("paused"):
            return _FAR_FUTURE
        try:
            return parse_when(raw["not_before"]) if raw.get("not_before") else None
        except (ValueError, TypeError):
            pass                                                # a malformed time: fall through to the default pause
    try:
        return parse_when(TOUCH2_NOT_BEFORE_DEFAULT) if TOUCH2_NOT_BEFORE_DEFAULT else None
    except (ValueError, TypeError):
        return None


def touch2_paused(now: datetime) -> str | None:
    """The sentence that says why no bump may go right now, else None."""
    nb = touch2_not_before()
    if nb is None or now.astimezone(timezone.utc) >= nb.astimezone(timezone.utc):
        return None
    return "Touch 2 is paused until you run --resume-touch2" if nb == _FAR_FUTURE else f"Touch 2 is paused until {nb.astimezone(ET):%a %b %-d %-I:%M %p} ET"


def cmd_reserve(args: argparse.Namespace) -> int:
    now = now_et()
    if args.clear_reserve:
        atomic_write_json(PRIMARY_RESERVE_PATH, {"slots": 0})
        print("primary reserve cleared")
        return 0
    until = parse_when(args.until) if args.until else now + timedelta(hours=4)
    atomic_write_json(PRIMARY_RESERVE_PATH, {"slots": int(args.reserve_primary), "until": until.isoformat(), "set": utc_iso(now)})
    cap = account_cap(load_accounts()[0], load_state(), now)
    print(f"primary reserve: {args.reserve_primary} slot(s) until {until.astimezone(ET):%a %b %-d %-I:%M %p} ET; the primary may send {cap} cold e-mail(s) until then (your own Gmail sends still count against its rolling 24 h)")
    return 0


def cmd_thread(args: argparse.Namespace) -> int:
    book_all = load_thread_status()
    if args.list_threads or not args.thread:
        for key, v in sorted(book_all.items()):
            print(f"{key:<32} {v.get('status'):<15} {v.get('src', ''):<9} {v.get('note', '')}")
        print(f"{len(book_all)} marked thread(s)")
        return 0
    if not args.thread_status:
        print("add --thread-status under_contract | sold | dead | active")
        return 2
    needle = normalize_street(args.thread)
    st = load_state()
    streets = sorted({normalize_street(r.get("street")) for r in st["sends"] if not is_partner(r) and r.get("street")})
    hits = [k for k in streets if needle and needle in k]
    if len(hits) != 1:
        print(f"{args.thread!r} matches {len(hits)} sent houses" + (": " + ", ".join(hits[:6]) if hits else "") + ": use more of the street")
        return 2
    set_thread_status(hits[0], args.thread_status, args.thread_note or "set by the operator", "operator")
    print(f"{hits[0]}: marked {args.thread_status}; no Touch-2 bump will go to it")
    return 0


def cmd_touch2_control(args: argparse.Namespace) -> int:
    now = now_et()
    if args.resume_touch2:
        ctl = {"paused": False, "not_before": None}
    else:
        when = args.pause_touch2
        try:
            nb = None if when in ("", "indefinite", "forever") else parse_when(when)
        except ValueError:
            print(f"can't read {when!r}: use a date like 2026-11-30 or 2026-11-30 08:30 (Eastern)")
            return 2
        ctl = {"paused": nb is None, "not_before": nb.isoformat() if nb else None}
    ctl["set"] = utc_iso(now)
    atomic_write_json(TOUCH2_CONTROL_PATH, ctl)
    print(touch2_paused(now) or "Touch 2 is active (no pause)")
    return 0


def touch2_due(st: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """This script's own sent DEAL e-mails that are 72+ hours and 3+ weekdays old (and under TOUCH2_MAX_AGE_DAYS) and were never bumped: oldest first.
    A listing already bumped (`touch2_sent`, the send record's `touch2_sent_at`, or any Touch-2 record, even an unfinished "sending" one) never is again."""
    done_streets = set((st.get("touch2_sent") or {}).keys())
    done_ids = {r.get("touch2_of") for r in st["sends"] if r.get("kind") == "touch2"}
    done_streets |= {r.get("street_key") or normalize_street(r.get("street")) for r in st["sends"] if r.get("kind") == "touch2"}
    now_utc = now.astimezone(timezone.utc)
    out = []
    for r in st["sends"]:
        if r.get("kind") == "touch2" or is_partner(r) or r.get("status") != "sent":
            continue
        ts = parse_iso(r.get("timestamp"))
        if ts is None:
            continue
        age = now_utc - ts
        if age < timedelta(hours=TOUCH2_AFTER_HOURS) or age > timedelta(days=TOUCH2_MAX_AGE_DAYS) or weekdays_between(ts, now) < TOUCH2_MIN_WEEKDAYS:
            continue
        if r.get("touch2_sent_at") or r.get("message_id") in done_ids or normalize_street(r.get("street")) in done_streets:
            continue
        out.append(r)
    return sorted(out, key=lambda r: r["timestamp"])


def touch2_item(rec: dict[str, Any], qitem: dict[str, Any] | None) -> dict[str, Any]:
    """The bump as a queue-shaped item: "Re: <the original subject>", the original Message-ID as In-Reply-To / References, the original footer."""
    qitem = qitem or {}
    key = normalize_street(rec.get("street"))
    subject = str(rec.get("subject") or rec.get("street") or "")
    subject = subject if re.match(r"(?i)^\s*re:", subject) else f"Re: {subject}"
    m = re.search(r"\n[ \t]*\n(Thanks,\n.*)$", str(qitem.get("body") or ""), re.S)
    op = hc.operator()
    tail = m.group(1) if m else f"Thanks,\n{op.get('first') or 'Maharsh'}\n\n{op.get('name')}, {op.get('postal')}\nIf you'd rather not hear from me, reply \"no more\"."
    body = clean_footer(TOUCH2_TEXT.format(first=hc.first_name(qitem.get("agent_name")), address=rec.get("street")) + "\n\n" + tail)
    body = ensure_state_disclosure(body, rec.get("state") or qitem.get("state"), sg.LISTING_INQUIRY)       # Indiana: the statutory sentence + legal names
    return {"id": f"T2-{key}", "track": "deal", "kind": "touch2", "to": rec["to"], "subject": subject, "body": body, "street": rec.get("street"),
            "street_key": key, "state": rec.get("state") or qitem.get("state"), "city": qitem.get("city"), "timezone": qitem.get("timezone"),
            "in_reply_to": rec.get("message_id"), "touch2_of": rec.get("message_id")}


def responded(rec: dict[str, Any], inbound: list[dict[str, Any]], own: set[str]) -> bool:
    """Any message (reply, auto-reply or bounce) in `inbound` since the send that comes from that agent, names that street, or sits in the thread of OUR
    message (its In-Reply-To / References hold our Message-ID: a colleague or an alternate address answering the same e-mail)."""
    sent_at = parse_iso(rec.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc)
    key = normalize_street(rec.get("street"))
    to = str(rec.get("to") or "").lower()
    mid = str(rec.get("message_id") or "").strip()
    return any(m["ts"] >= sent_at - timedelta(minutes=1) and m["from"] not in own
               and (m["from"] == to or street_in(m["subject"], key) or bool(mid and mid in str(m.get("thread") or ""))) for m in inbound)


def touch2_turn(st: dict[str, Any], now: datetime, total_cap: int, *, fresh_waiting: bool) -> bool:
    """May the next free slot be a bump? Under TOUCH2_SHARE of the rolling day's slots, and never twice in a row while a fresh deal waits."""
    used = sum(1 for r in all_sends(st) if r.get("kind") == "touch2" and r["_ts"] >= now.astimezone(timezone.utc) - timedelta(hours=24)
               and (_is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced")))
    if used >= max(1, int(TOUCH2_SHARE * total_cap)):
        return False
    if fresh_waiting:
        cold = [r for r in all_sends(st) if not is_warm(r) and (_is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced"))]
        if cold and cold[-1].get("kind") == "touch2":
            return False
    return True


# -- thread status (the operator's word, or a reply that says so) and ONE answer to "is this conversation still live?" -----------------------------
classify_thread_status = hra.classify_thread_status
phones_in = hra.phones_in
hot_signal = hra.hot_signal
THREAD_STATUS_PATH = DROPS / "thread_status.json"        # {"<normalized street>": {"status", "note", "src", "set"}}: read on every tick, no restart
THREAD_STATUSES = ("under_contract", "sold", "dead", "active")


def load_thread_status() -> dict[str, dict[str, Any]]:
    raw = read_json(THREAD_STATUS_PATH, {})
    return raw if isinstance(raw, dict) else {}


def set_thread_status(street: str, status: str, note: str = "", src: str = "operator", *, keep_operator: bool = True) -> str:
    """Record a thread's status under its normalized street. A reply-derived status never overwrites one the operator set. Returns the key."""
    if status not in THREAD_STATUSES:
        raise ValueError(f"status must be one of {', '.join(THREAD_STATUSES)}")
    key = normalize_street(street)
    with file_lock("threads"):
        book = load_thread_status()
        if keep_operator and src != "operator" and (book.get(key) or {}).get("src") == "operator":
            return key
        book[key] = {"status": status, "note": note[:160], "src": src, "set": utc_iso(datetime.now(timezone.utc))}
        atomic_write_json(THREAD_STATUS_PATH, book)
    return key


def thread_status_of(key: str, book: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    book = load_thread_status() if book is None else book
    return book.get(key)


def our_message_ids(st: dict[str, Any]) -> set[str]:
    return {str(r.get("message_id") or "").strip() for r in st.get("sends") or [] if r.get("message_id")}


def operator_engaged(rec: dict[str, Any], sent: SentIndex | None, our_mids: set[str]) -> bool:
    """The operator wrote to this agent (or about this street) after our e-mail, in ANY form (a typed reply with or without "Re:", a phone-driven
    follow-up, a forward): a Gmail Sent message that is not one of our own sends (its Message-ID is not in our records) and is not a note to ourselves.
    Our own original and our own bump are excluded by Message-ID, never by timestamp: the Sent copy of an e-mail can be dated an hour after
    its record when the Mac slept mid-send (2026-11-23: three of our originals read as "operator replies" that way)."""
    if sent is None:
        return False
    sent_at = parse_iso(rec.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc)
    key = normalize_street(rec.get("street"))
    to = str(rec.get("to") or "").lower()
    own = {a.user.lower() for a in load_accounts()}
    for entry in sent.messages:
        when, addrs, subject = entry[0], entry[1], entry[2]
        mid = str(entry[3]).strip() if len(entry) > 3 else ""
        if when < sent_at + timedelta(minutes=1) or (mid and mid in our_mids) or not (set(addrs) - own):
            continue
        if to in addrs or street_in(subject, key):
            return True
    return False


@dataclass
class Touch2Plan:
    eligible: list[dict[str, Any]] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)        # street -> why it is not bumped (the conversation is live / stopped / marked)
    unreadable: dict[str, str] = field(default_factory=dict)     # mailbox id -> exception name


def touch2_skip_reason(rec: dict[str, Any], *, ctx: Context | None, queue: list[dict[str, Any]], inbound_by_acct: dict[str, list[dict[str, Any]]],
                       unreadable: dict[str, str], sent: SentIndex | None, own: set[str], our_mids: set[str], statuses: dict[str, dict[str, Any]]) -> str | None:
    """Why a due (or soon due) bump must NOT go out because the conversation is live, stopped or marked; None = nothing in the way. ONE function, used by
    the sender and by the pipeline board, so the board can never list a bump the sender would skip (or the reverse)."""
    to = str(rec["to"]).lower()
    key = normalize_street(rec.get("street"))
    if ctx is not None and (dnc_hit(to, ctx.dnc) or to in ctx.bounced):
        return "stopped address (do-not-contact or bounced)"
    qitem = next((i for i in queue if i.get("street_key") == key or i.get("to") == to), None)
    if qitem and (qitem.get("held") or qitem.get("hand_only")):
        return "held or hand-only"
    status = thread_status_of(key, statuses)
    if status:
        return f"marked {status['status']}" + (f" ({status['src']})" if status.get("src") else "")
    acct = rec_account(rec)
    if acct in unreadable:
        return f"cannot tell: the sending mailbox is unreadable ({unreadable[acct]})"
    if operator_engaged(rec, sent, our_mids):
        return "you already wrote to them after our e-mail"
    if ctx is not None and any(sub.startswith("re ") and street_in(sub, key) for sub in ctx.sent.subjects):
        return "a follow-up is already in Sent"
    for acct_id, msgs in inbound_by_acct.items():           # a reply to ANY of our mailboxes (INBOX or Spam) answers the thread
        if responded(rec, msgs, own):
            return "they replied" + ("" if acct_id == acct else f" (to {acct_id}, not the sending mailbox)")
    if gv_texted(rec, key, to, inbound_by_acct):
        return "they texted you (Google Voice)"
    return None


def gv_texted(rec: dict[str, Any], key: str, to: str, inbound_by_acct: dict[str, list[dict[str, Any]]]) -> bool:
    """A Google Voice text or voicemail from this agent after our e-mail: an event the poller / --gv-scan attributed to this house, or a relay message in any inbox
    whose number is one we know for this house (a text that arrived before the poller saw it)."""
    sent_at = parse_iso(rec.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc)
    store = gv.load(GV_PATH)
    if gv.responded(store["events"], street_key=key, to=to, since=sent_at):
        return True
    book = gv.book_from(store)
    for msgs in inbound_by_acct.values():
        for m in msgs:
            p = m.get("voice_phone")
            if p and m["ts"] >= sent_at - timedelta(minutes=1) and any((key and r.get("street_key") == key) or r.get("to") == to for r in book.get(p, [])):
                return True
    return False


def touch2_plan(st: dict[str, Any], queue: list[dict[str, Any]], ctx: Context | None, accounts: list[Account], now: datetime, *,
                due: list[dict[str, Any]] | None = None, sent: SentIndex | None = None,
                inbound_fn: Callable[[Account], list[dict[str, Any]]] | None = None) -> Touch2Plan:
    """Which due bumps survive the conversation checks, and why each other one doesn't. Reads every mailbox's INBOX + Spam once; the SENDING
    mailbox must be readable (otherwise "can't tell": no bump), the others are best effort."""
    plan = Touch2Plan()
    inbound_fn = inbound_fn or (lambda a: inbound_messages(a, now))
    inbound: dict[str, list[dict[str, Any]]] = {}
    for a in accounts:
        try:
            inbound[a.id] = inbound_fn(a)
        except Exception as exc:                                # noqa: BLE001
            plan.unreadable[a.id] = type(exc).__name__
    sent = sent if sent is not None else (ctx.sent if ctx is not None else None)
    own = {a.user.lower() for a in load_accounts()}
    statuses, mids = load_thread_status(), our_message_ids(st)
    for rec in (due if due is not None else touch2_due(st, now)):
        why = touch2_skip_reason(rec, ctx=ctx, queue=queue, inbound_by_acct=inbound, unreadable=plan.unreadable, sent=sent, own=own, our_mids=mids, statuses=statuses)
        if why:
            plan.skipped[str(rec.get("street"))] = why
        else:
            plan.eligible.append(rec)
    return plan


def pick_touch2(st: dict[str, Any], queue: list[dict[str, Any]], ctx: Context, usable: list[Account], now: datetime
                ) -> tuple[dict[str, Any], Account] | None:
    """The first due bump that passes every check: its own mailbox is ready, nobody answered (its inbox is read: unreadable = no bump), the
    address isn't stopped or bounced, nobody already followed up in Sent, the follow-up gate (MX, no stale domain, no REO) and the copy rules."""
    if touch2_paused(now):
        return None
    due = touch2_due(st, now)
    if not due:
        return None
    plan = touch2_plan(st, queue, ctx, load_accounts(), now, due=due)         # the same answer the pipeline board prints
    logged = st.setdefault("touch2_skips", {})
    st["touch2_plan"] = {"at": utc_iso(now), "due": len(due), "eligible": len(plan.eligible),
                         "skipped": {k: v for k, v in sorted(Counter(re.sub(r" \(.*", "", w) for w in plan.skipped.values()).items())}}
    for box, why in plan.unreadable.items():
        if logged.get(f"inbox:{box}") != utc_iso(now)[:13]:
            logged[f"inbox:{box}"] = utc_iso(now)[:13]
            log(f"touch 2 waits for {box}: mailbox unreadable ({why})")
    by_id = {a.id: a for a in usable}
    for rec in plan.eligible[:25]:
        acct = by_id.get(rec_account(rec))
        to = str(rec["to"]).lower()
        key = normalize_street(rec.get("street"))
        if acct is None or (acct.id in fragile_ids(st, load_accounts(), now) and not free_webmail(to)):
            continue                                    # (a bump leaves from the mailbox that sent the original: a fragile one takes free-mail recipients only)
        qitem = next((i for i in queue if i.get("street_key") == key or i.get("to") == to), None)
        gate = pg.followup_gate(qitem or {"to": to}, live=True)
        if not gate.ok:
            if not gate.hold and logged.get(key) != gate.reason:
                logged[key] = gate.reason
                log(f"SKIP touch 2 for {rec.get('street')}: {gate.text()}")
            continue
        item = touch2_item(rec, qitem)
        blocked = state_block(item)
        if blocked:
            if logged.get(key) != blocked:
                logged[key] = blocked
                log(f"SKIP touch 2 for {rec.get('street')}: {blocked}")
            continue
        problems = copy_problems(item["body"])
        if problems:
            log(f"SKIP touch 2 for {rec.get('street')}: copy: {'; '.join(problems[:2])}")
            continue
        if now.astimezone(ET) < earliest_et({**(qitem or {}), "state": item["state"], "city": item["city"], "timezone": item["timezone"]}, now):
            continue
        return item, acct
    return None


# -- the pipeline board (read-only) ---------------------------------------------------------------------------------------------------
CRM_PATH = DROPS / "pipeline_crm.md"
WARM_DAYS = 14                         # a thread whose last touch is older than this is cold, not "active"


def first_address(text: str | None) -> str:
    m = _EMAIL.search(text or "")
    return m.group(0).lower() if m else ""


def crm_snapshot(st: dict[str, Any], now: datetime, inbound: dict[str, Any], queue: list[dict[str, Any]], partners: list[dict[str, Any]],
                 log_path: Path = LOG_PATH, sent: SentIndex | None = None, sent_error: str | None = None) -> dict[str, Any]:
    """Everything the board shows, from the state, the operator's send log, each mailbox's INBOX + Spam headers (`inbound`: mailbox id -> list of
    `inbound_messages`, or an error string) and the Sent folders (`sent`: every message the operator typed in Gmail counts as OUR touch, so a
    reply answered by hand stops showing as "waiting on you"). Pure: reads nothing itself, writes nothing."""
    now_utc = now.astimezone(timezone.utc)
    accounts = load_accounts()
    own = {a.user.lower() for a in accounts}
    dnc = {e.lower() for e in (st.get("do_not_contact") or [])} | load_dnc()
    # every touch of ours: this script's sends and the operator's own log (warm replies typed in Gmail included)
    touches: list[dict[str, Any]] = []
    for r in all_sends(st, log_path):
        status = str(r.get("status") or "")
        if not (_is_sent_status(status) or status.startswith("bounced")):
            continue
        addr = first_address(r.get("to"))
        subj = str(r.get("subject") or "")
        touches.append({"addr": addr, "ts": r["_ts"], "subject": subj, "street": r.get("street") or street_of_subject(subj),
                        "partner": is_partner(r), "account": rec_account(r), "bounced": status.startswith("bounced"), "kind": r.get("kind") or ""})
    q_by_addr = {i["to"]: i for i in list(queue) + list(partners)}
    threads: dict[tuple[str, str], dict[str, Any]] = {}
    street_keys: dict[str, tuple[str, str]] = {}
    for t in touches:
        if not t["addr"]:
            continue
        key = ("partner", t["addr"]) if t["partner"] else ("deal", normalize_street(t["street"]))
        th = threads.setdefault(key, {"kind": key[0], "label": t["street"], "addr": t["addr"], "account": t["account"], "last_out": t["ts"], "last_in": None,
                                      "replies": 0, "bounced": False, "opted_out": t["addr"] in dnc})
        th["last_out"] = max(th["last_out"], t["ts"])
        th["bounced"] = th["bounced"] or t["bounced"]
        if key[0] == "deal":
            street_keys[key[1]] = key
    by_addr = {th["addr"]: k for k, th in threads.items()}
    for acct_id, msgs in inbound.items():
        if isinstance(msgs, str):
            continue
        for m in msgs:
            if m["from"] in own or m["kind"] != "mail":
                continue
            key = by_addr.get(m["from"]) or next((k for sk, k in street_keys.items() if street_in(m["subject"], sk)), None)
            if key is None:
                continue
            th = threads[key]
            th["replies"] += 1
            if th["last_in"] is None or m["ts"] > th["last_in"]:
                th["last_in"], th["last_from"], th["last_subject"] = m["ts"], m["from"], m["subject"]
                th["in_spam"] = m.get("folder") == "spam"
            th["opted_out"] = th["opted_out"] or m["from"] in dnc
    for tt in touches:                                          # the operator's own warm replies (typed in Gmail) are touches on the thread too
        if tt["addr"]:
            k = by_addr.get(tt["addr"]) or next((k for sk, k in street_keys.items() if street_in(tt["subject"], sk)), None)
            if k:
                threads[k]["last_out"] = max(threads[k]["last_out"], tt["ts"])
    for entry in (sent.messages if sent else []):                   # the Sent folders: replies typed straight into Gmail, which no log of ours has
        when, addrs, subject = entry[0], entry[1], entry[2]
        mine = {a for a in addrs if a not in own}
        if not mine:                                            # a note to ourselves is no touch on anyone
            continue
        k = next((by_addr[a] for a in mine if a in by_addr), None) or next((k for sk, k in street_keys.items() if street_in(subject, sk)), None)
        if k:
            threads[k]["last_out"] = max(threads[k]["last_out"], when)
    warm = []
    for th in threads.values():
        last = max(x for x in (th["last_out"], th["last_in"]) if x)
        th["hours_since_touch"] = round((now_utc - last).total_seconds() / 3600, 1)
        th["ball"] = "you" if th["last_in"] and th["last_in"] > th["last_out"] else "them"
        if th["replies"] and not th["bounced"] and not th["opted_out"] and th["hours_since_touch"] <= WARM_DAYS * 24:
            warm.append(th)
    sellers = sorted((t for t in warm if t["kind"] == "deal"), key=lambda t: (t["ball"] != "you", -t["hours_since_touch"]))
    buyers: dict[str, list[dict[str, Any]]] = {}
    for th in warm:
        if th["kind"] == "partner":
            qi = q_by_addr.get(th["addr"]) or {}
            buyers.setdefault(str(qi.get("market") or qi.get("state") or "unknown hub"), []).append(th)
    # Touch 2: the SAME plan the sender uses (replies in any mailbox, thread headers, Spam, your own Sent follow-ups, marked threads), so the board
    # never lists a bump the sender would skip (2026-11-26: 329 Stanley / 1028 N 45th / 433 Oakwood / 751 Sunbury read as "waiting" on the old board)
    inbound_ok = {k: v for k, v in inbound.items() if not isinstance(v, str)}
    due = touch2_due(st, now)
    accounts_all = load_accounts()
    queue_all = list(queue)
    plan = touch2_plan(st, queue_all, None, accounts_all, now, due=due, sent=sent,
                       inbound_fn=lambda a: inbound_ok[a.id] if a.id in inbound_ok else (_ for _ in ()).throw(RuntimeError(str(inbound.get(a.id) or "unreadable"))))
    eligible = plan.eligible
    nb = touch2_not_before()
    hold_until = nb.astimezone(timezone.utc) if nb and nb != _FAR_FUTURE else None
    statuses, mids, own_set = load_thread_status(), our_message_ids(st), {a.user.lower() for a in accounts_all}
    waiting, suppressed = [], dict(plan.skipped)
    for r in st["sends"]:
        if r.get("kind") == "touch2" or is_partner(r) or r.get("status") != "sent" or r.get("touch2_sent_at") or r in due:
            continue
        ts = parse_iso(r.get("timestamp"))
        if ts is None or now_utc - ts > timedelta(days=TOUCH2_MAX_AGE_DAYS) or normalize_street(r.get("street")) in (st.get("touch2_sent") or {}):
            continue
        why = touch2_skip_reason(r, ctx=None, queue=queue_all, inbound_by_acct=inbound_ok, unreadable=plan.unreadable, sent=sent, own=own_set, our_mids=mids, statuses=statuses)
        if why:                                                 # not yet due, but already answered / marked: never listed as waiting
            suppressed[str(r.get("street"))] = why
            continue
        eta = ts + timedelta(hours=TOUCH2_AFTER_HOURS)
        while weekdays_between(ts, eta) < TOUCH2_MIN_WEEKDAYS:
            eta += timedelta(days=1)
        if hold_until and hold_until > eta.astimezone(timezone.utc):
            eta = hold_until                                    # a paused Touch 2 cannot be "eligible" before the pause ends
        waiting.append({"street": r.get("street"), "eta": eta})
    # mailboxes
    boxes = []
    for a in accounts:
        used, cap = sent_in_last(st, now, account=a.id), account_cap(a, st, now)
        p = pause_active(st, now, a.id)
        events = [e for e in st.get("bounce_events") or [] if rec_account(e) == a.id]
        week = len(own_sends(st, now, 168, a.id))
        hard7 = hard_bounces_in(st, now, 168, a.id)
        recs = sorted([r for r in all_sends(st) if rec_account(r) == a.id and not is_warm(r) and r["_ts"] >= now_utc - timedelta(hours=24)
                       and (_is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced"))], key=lambda r: r["_ts"])
        nxt = (recs[len(recs) - cap]["_ts"] + timedelta(hours=24)) if len(recs) >= cap else None
        early = POOL_EARLY_BRAKE if not a.primary else EARLY_BRAKE
        boxes.append({"label": a.label, "primary": a.primary, "cap": cap, "used": used, "open": max(0, cap - used), "day": account_day(st, a, now),
                      "paused": (p or {}).get("why"), "hard24": hard_bounces_in(st, now, 24, a.id), "hard7": hard7, "throttle": bounce_health_factor(st, a, now), "fragile": fragile_cap(st, a, now),
                      "soft7": sum(1 for e in events if e.get("kind") == "soft"), "sends7": week, "next_open": nxt, "early": early,
                      "inbox_error": inbound.get(a.id) if isinstance(inbound.get(a.id), str) else None})
    ctx = Context.build(st, SentIndex(), log_path=log_path, check_dns=False)
    supply = {"deals": live_count(queue, ctx, now), "partners": live_count(partners, ctx, now)}
    return {"now": now, "sellers": sellers, "buyers": buyers, "touch2_eligible": eligible, "touch2_waiting": sorted(waiting, key=lambda w: w["eta"]),
            "boxes": boxes, "supply": supply, "touch2_pause": touch2_paused(now), "sent_error": sent_error,
            "touch2_suppressed": suppressed, "touch2_due_total": len(due)}


def crm_actions(snap: dict[str, Any]) -> list[str]:
    """The five-line top-priority list (the daily digest's first lines and the board's header)."""
    sellers, buyers, boxes = snap["sellers"], snap["buyers"], snap["boxes"]
    lines = []
    owed = [t for t in sellers if t["ball"] == "you"]
    caveat = (f" (Sent folders unreadable: {snap['sent_error']}; replies you typed in Gmail are not counted, so this may be too high)" if snap.get("sent_error") else "")
    spam = [t for t in owed if t.get("in_spam")]
    lines.append((f"1. Reply to {len(owed)} warm seller thread(s) waiting on YOU; longest {owed[0]['label']} ({owed[0]['hours_since_touch']:.0f} h)"
                  + (f"; {len(spam)} of them sit in SPAM: mark Not spam" if spam else "") + "." + caveat) if owed
                 else f"1. No seller thread is waiting on you ({len(sellers)} warm)." + caveat)
    bowed = [(hub, t) for hub, ts in buyers.items() for t in ts if t["ball"] == "you"]
    lines.append(f"2. {len(bowed)} warm buyer(s) waiting on you ({', '.join(sorted({h for h, _ in bowed}))})." if bowed
                 else f"2. No buyer is waiting on you ({sum(len(v) for v in buyers.values())} warm across {len(buyers)} hub(s)).")
    n2, w2 = len(snap["touch2_eligible"]), snap["touch2_waiting"]
    lines.append(f"3. Touch 2: {n2} unanswered deal e-mail(s) due for the one-time bump" + (f" ({snap['touch2_pause']})" if snap.get("touch2_pause") else "") + (f"; {len(snap['touch2_suppressed'])} more suppressed (replied / you wrote / marked)" if snap.get("touch2_suppressed") else "") + (f"; next {w2[0]['street']} on {w2[0]['eta'].astimezone(ET).strftime('%a %-I %p')}." if w2 else "."))
    bad = [b for b in boxes if b["paused"] or b["hard24"] >= b["early"] - 1 or b["inbox_error"]]
    lines.append("4. Mailbox watch: " + "; ".join(f"{b['label']} {('PAUSED: ' + b['paused'][:50]) if b['paused'] else ('inbox unreadable' if b['inbox_error'] else str(b['hard24']) + ' hard bounce(s) in 24 h, one from the brake')}"
                                                   for b in bad) + "." if bad else f"4. All {len(boxes)} mailboxes unpaused and clear of the brake ({sum(b['open'] for b in boxes)} slots open).")
    sup = snap["supply"]
    lines.append(f"5. Supply: {sup['deals']} deals and {sup['partners']} partners can still go" + (" (refill the queue)." if min(sup.values()) < LOW_QUEUE else "."))
    return lines


def crm_markdown(snap: dict[str, Any]) -> str:
    now = snap["now"].astimezone(ET)
    out = [f"# Pipeline board, {now.strftime('%A %b %-d, %-I:%M %p')} ET", "", "_Read-only: built from the sender's state, the operator's send log and each mailbox's INBOX, Spam and Sent headers. Nothing here sends mail._", "",
           "## Top priorities", *crm_actions(snap), "", "## (a) Active warm seller threads", ""]
    if snap["sellers"]:
        out += ["| Hours since last touch | Ball | Property | Agent | Mailbox | Replies |", "|---:|---|---|---|---|---:|"]
        out += [f"| {t['hours_since_touch']:.0f} | {('YOU (in SPAM)' if t.get('in_spam') else 'YOU') if t['ball'] == 'you' else 'them'} | {t['label']} | {t['addr']} | {t['account']} | {t['replies']} |" for t in snap["sellers"]]
    else:
        out.append("None yet.")
    out += ["", "## (b) Active warm buyers by hub", ""]
    if snap["buyers"]:
        for hub in sorted(snap["buyers"]):
            out.append(f"**{hub}**")
            out += [f"- {t['label']} ({t['addr']}): {t['hours_since_touch']:.0f} h since last touch, ball with {('YOU (reply is in SPAM)' if t.get('in_spam') else 'YOU') if t['ball'] == 'you' else 'them'}" for t in snap["buyers"][hub]]
    else:
        out.append("None yet.")
    out += ["", "## (c) Unanswered deals eligible for Touch 2", ""]
    if snap["touch2_eligible"]:
        out += [f"- {r.get('street')} to {r['to']} (sent {parse_iso(r['timestamp']).astimezone(ET).strftime('%a %-I:%M %p')}, from {rec_account(r)})" for r in snap["touch2_eligible"]]
    else:
        out.append("Nothing due right now.")
    sup = snap.get("touch2_suppressed") or {}
    if sup:
        out += ["", f"Suppressed, no bump will go (the conversation is live, stopped or marked): {len(sup)} of {snap.get('touch2_due_total', 0)} due or soon due"]
        out += [f"- {street}: {why}" for street, why in sorted(sup.items())[:40]]
    if snap["touch2_waiting"]:
        out += ["", "Waiting for the 72-hour / 3-weekday mark:"] + [f"- {w['street']}: eligible {w['eta'].astimezone(ET).strftime('%a %b %-d %-I %p')}" for w in snap["touch2_waiting"][:15]]
    out += ["", "## (d) Mailbox capacity and bounce health", "", "| Mailbox | Day | Used / cap | Open | Next slot | Hard 24 h | Hard / sends 7 d | Soft 7 d | Status |", "|---|---:|---:|---:|---|---:|---|---:|---|"]
    for b in snap["boxes"]:
        rate = f"{b['hard7']}/{b['sends7']}" + (f" ({100 * b['hard7'] / b['sends7']:.0f}%)" if b["sends7"] else "")
        status = ("PAUSED: " + b["paused"][:60]) if b["paused"] else ("inbox unreadable" if b["inbox_error"] else
                                                                      (f"bounce probation: fragile, {b['fragile']} a day, free mail only" if b.get("fragile") else
                                                                       f"bounce probation: {b['throttle']:.0%} of its cap" if b.get("throttle", 1) < 1 else "ok"))
        nxt = b["next_open"].astimezone(ET).strftime("%a %-I:%M %p") if b["next_open"] else "now"
        out.append(f"| {b['label']} | {b['day']} | {b['used']}/{b['cap']} | {b['open']} | {nxt if not b['open'] else 'now'} | {b['hard24']} | {rate} | {b['soft7']} | {status} |")
    return "\n".join(out) + "\n"


def export_crm(now: datetime | None = None, *, path: Path | None = None) -> dict[str, Any]:
    """Write the board. Each mailbox's INBOX, Spam and Sent folders are read headers-only and read-only; a mailbox that can't be read is shown as such, never fatal."""
    now = now or now_et()
    st = load_state()
    inbound: dict[str, Any] = {}
    for a in load_accounts():
        try:
            inbound[a.id] = inbound_messages(a, now)
        except Exception as exc:                                # noqa: BLE001
            inbound[a.id] = f"{type(exc).__name__}"
    sent: SentIndex | None = None
    sent_error: str | None = None
    try:                                                        # every mailbox's Sent folder: replies typed straight into Gmail are OUR touches too
        sent = merge_sent(sent_index_for(a, now) for a in load_accounts())
    except Exception as exc:                                    # noqa: BLE001 - the board still builds, and says its count may be too high
        sent_error = type(exc).__name__
    snap = crm_snapshot(st, now, inbound, load_queue(), load_partner_queue(), sent=sent, sent_error=sent_error)
    atomic_write_json_text(path or CRM_PATH, crm_markdown(snap))
    return snap


def atomic_write_json_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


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
    for a in load_accounts():
        if a.primary:
            continue
        try:
            conn, _u = imap_connect(a)
            with contextlib.suppress(Exception):
                conn.logout()
        except Exception as exc:                                # noqa: BLE001
            warns.append(f"mailbox {a.label} sign-in failed ({type(exc).__name__})")
    if after < LOW_DISK_BYTES:
        warns.append(f"free disk {gb(after)} GB (under {gb(LOW_DISK_BYTES):.0f} GB after trimming {trimmed['files']} files)")
    if deals < LOW_QUEUE:
        warns.append(f"deal queue {deals} unsent (under {LOW_QUEUE})")
    if partners < LOW_QUEUE:
        warns.append(f"partner queue {partners} unsent (under {LOW_QUEUE})")
    with contextlib.suppress(Exception):
        export_crm(now)                                         # the morning board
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
    boxes = {}
    for a in load_accounts():
        boxes[a.label] = {"sends": sum(1 for r in today if rec_account(r) == a.id), "cap": account_cap(a, st, now),
                          "day": account_day(st, a, now), "paused": (pause_active(st, now, a.id) or {}).get("why")}
    return {"mailboxes": boxes, "partner_sends": partner_sends, "deal_sends": len(today) - partner_sends, "bounces": bounces,
            "replies": len(replies), "partner_replies": sum(1 for ev in replies if ev.get("track") == "partner"),
            "deal_queue": queue_status(load_queue(), st, sent, now), "partner_queue": queue_status(load_partner_queue(), st, sent, now),
            "free_gb": gb(free_bytes()), "paused": (pause_active(st, now) or {}).get("why")}


def digest_text(n: dict[str, Any], now: datetime) -> tuple[str, str]:
    subject = (f"{DAILY_TAG} {now.astimezone(ET).strftime('%a %b %-d')}: {n['partner_sends']} partner + {n['deal_sends']} deal sends, "
               f"{n['replies']} replies, {n['bounces']} bounces")
    top = ("Top priorities\n" + "\n".join(n["actions"]) + "\n\n") if n.get("actions") else ""
    body = (top + f"National autopilot, {now.astimezone(ET).strftime('%A %b %-d')} (Eastern day so far)\n\n"
            f"Partner sends today: {n['partner_sends']}\nDeal sends today:    {n['deal_sends']}\nBounces:            {n['bounces']}\n"
            f"Replies found:      {n['replies']} ({n['partner_replies']} from partners)\n"
            f"Queue remaining:    {n['deal_queue']} deals, {n['partner_queue']} partners\nFree disk:          {n['free_gb']} GB\n"
            f"Status:             {('PAUSED: ' + n['paused']) if n['paused'] else 'running'}\n")
    if len(n.get("mailboxes") or {}) > 1:
        body += "\nMailboxes (sends today / 24-hour cap):\n" + "".join(
            f"  {label:<34} {b['sends']}/{b['cap']}" + (f"  PAUSED: {b['paused']}" if b["paused"] else "") + "\n" for label, b in n["mailboxes"].items())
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
    try:                                                        # the pipeline board is rebuilt with every digest; its top five lines head the e-mail
        numbers["actions"] = crm_actions(export_crm(now))
    except Exception as exc:                                    # noqa: BLE001 - the digest never depends on the board
        log(f"pipeline board failed: {type(exc).__name__}")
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


@with_lock("queue")
def cmd_hold(args: argparse.Namespace) -> int:
    """`--hold` / `--release` accept `A B C` or `--release A --release B`. Everything is verified and printed: what was released, what is STILL held
    (another hold entry covers it), and any id that is not in a hold list at all. `--dry-run` writes nothing."""
    dry = bool(getattr(args, "dry_run", False))
    want_hold, want_release = list(args.hold or []), list(args.release or [])
    listed: set[str] = set()
    after: dict[str, list[str]] = {}
    for path in (QUEUE_PATH, PARTNER_QUEUE_PATH):              # the needle is matched against the deal file and the partner file
        if path is PARTNER_QUEUE_PATH and not path.exists():
            continue
        q = partner_file(path) if path is PARTNER_QUEUE_PATH else (read_json(path, {}) or {})
        hold = list(q.get("hold") or [])
        for needle in want_hold:
            if needle not in hold:
                hold.append(needle)
        for needle in want_release:
            if any(h.lower() == needle.lower() for h in hold):
                listed.add(needle.lower())
            hold = [h for h in hold if h.lower() != needle.lower()]
        after[path.name] = hold
        q["hold"] = hold
        if not dry:
            atomic_write_json(path, q)
        print(f"{path.name} hold list{' (DRY RUN, nothing written)' if dry else ''}: {len(hold)} entries")
    every_needle = [h for lst in after.values() for h in lst]   # the partner loader also reads the deal file's list
    items = load_queue() + load_partner_queue()
    by_id = {str(i["id"]): i for i in items}
    for needle in want_release:
        item = by_id.get(needle)
        covering = [h for h in every_needle if item and _matches(item, [h])]
        if needle.lower() not in listed:
            print(f"  NOT IN ANY HOLD LIST: {needle}" + ("  (already sendable)" if item and not covering and not item.get("hand_only") else ""))
        elif item and item.get("hand_only"):
            print(f"  STILL HELD: {needle} (hand-only: the operator sends it)")
        elif covering:
            print(f"  STILL HELD: {needle} (also covered by hold entry: {', '.join(covering)})")
        else:
            print(f"  released: {needle}")
    if not dry:
        print("held now: " + ", ".join(f"{i['id']} {i['street']}" for i in items if i.get("held")))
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


def cmd_test_mailboxes(args: argparse.Namespace) -> int:
    """Sign in to every configured mailbox (IMAP read-only + SMTP login, no mail sent) and say which work. Never prints a password."""
    rc = 0
    for a in load_accounts():
        row = {"mailbox": a.user, "id": a.id}
        try:
            conn, _u = imap_connect(a)
            typ, _ = conn.select("INBOX", readonly=True)
            row["imap"] = "ok" if typ == "OK" else f"select {typ}"
            with contextlib.suppress(Exception):
                conn.logout()
        except Exception as exc:                                # noqa: BLE001
            row["imap"] = f"FAILED {type(exc).__name__}: {mail.explain(exc, a.user)[:120]}"
            rc = 1
        if getattr(args, "imap_only", False):
            print(json.dumps(row))
            continue
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=mail.ssl_context(), timeout=60) as smtp:
                smtp.login(a.user, a.password)
            row["smtp"] = "ok"
        except Exception as exc:                                # noqa: BLE001
            row["smtp"] = f"FAILED {type(exc).__name__}: {mail.explain(exc, a.user)[:120]}"
            rc = 1
        print(json.dumps(row))
    return rc


def cmd_presend_audit(args: argparse.Namespace) -> int:
    """Dry run of the whole current queue (deals + partners) through the pre-send gate, with live MX checks. Sends nothing, writes nothing."""
    now = now_et().replace(hour=14, minute=0, second=0, microsecond=0) + timedelta(days=1 if now_et().hour >= 14 else 0)
    st = load_state()
    try:
        sent = merge_sent(sent_index_for(a, now_et()) for a in load_accounts())
    except Exception as exc:                                    # noqa: BLE001
        print(f"(Gmail Sent unreadable: {type(exc).__name__}; using the state and the log only)")
        sent = SentIndex()
    ctx = Context.build(st, sent)
    report: dict[str, Any] = {}
    detail: list[dict[str, str]] = []
    for track, items in (("deals", load_queue()), ("partners", load_partner_queue())):
        buckets: dict[str, int] = {}
        for it in items:
            if it.get("held"):
                cat = "held"
            else:
                why = refusal(it, ctx, now)
                if why is None:
                    cat = "SENDABLE"
                elif why[1].startswith("pre-send gate"):
                    cat = re.match(r"pre-send gate \[(\w+)\]", why[1]).group(1)
                    detail.append({"track": track, "id": str(it.get("id")), "item": str(it.get("street"))[:40], "to": it["to"], "why": why[1][:150]})
                elif "role or machine address" in why[1] or "relay / strict-filter" in why[1] or "retired brokerage domain" in why[1]:
                    cat = "role_inbox"
                elif why[1].startswith("state gate"):
                    cat = "missing_state_disclosure" if "requires the" in why[1] else "state_blocked"
                elif why[1].startswith(("already written", "that address already bounced", "on the do-not-contact")):
                    cat = "already_sent_or_suppressed"
                else:
                    cat = "other: " + why[1][:50]
            buckets[cat] = buckets.get(cat, 0) + 1
        report[track] = {"total": len(items), **dict(sorted(buckets.items()))}
    print(json.dumps(report, indent=1))
    live_states = [it.get("state") for it in load_queue() + load_partner_queue() if not it.get("held")]
    rules = state_rules()
    print(f"state gate ({rules.source}): blocked {', '.join(sorted(rules.blocked))}; inquiry-only {', '.join(sorted(rules.not_cleared))}; "
          f"allowed {', '.join(sorted(c for c, e in rules.entries.items() if e.status == 'allowed' and c not in rules.blocked))}; every other state refused; "
          f"mailed with the attorney clearance still pending: {', '.join(sg.unreviewed(live_states, rules)) or 'none'}")
    if getattr(args, "verbose", False) or detail:
        for d in detail:
            print(f"  BLOCKED {d['track']:<8} {d['id']:<34} {d['item']:<40} {d['to']:<40} {d['why']}")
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
                      "mailboxes": {a.label: {"id": a.id, "sent_24h": sent_in_last(st, now, account=a.id), "cap": account_cap(a, st, now),
                                              "bounce_probation": (f"fragile: {fragile_cap(st, a, now)} a day, free-mail recipients only" if fragile_cap(st, a, now) is not None
                                                                   else (f"{bounce_health_factor(st, a, now):.0%} of normal" if bounce_health_factor(st, a, now) < 1 else None)),
                                              "day": account_day(st, a, now), "paused": (pause_active(st, now, a.id) or {}).get("why")}
                                    for a in load_accounts()},
                      "mailbox_reads": mailbox_read_health(st, now),
                      "health": ("RED: " + "; ".join(f"{k}: {v['why']}" for k, v in mailbox_read_health(st, now).items() if not v["healthy"])
                                 if not all(v["healthy"] for v in mailbox_read_health(st, now).values()) else "ok"),
                      "touch2": touch2_paused(now) or "active",
                      "google_voice": {"linked_numbers": len(gv.load(GV_PATH)["phones"]), "texts_recorded": len(gv.load(GV_PATH)["events"])},
                      "state_gate": {"blocked": sorted(state_rules().blocked), "no_buyer_marketing": sorted(state_rules().not_cleared)},
                      "last_health": st.get("health") or None}, indent=1))
    return 0


def cmd_gv(args: argparse.Namespace) -> int:
    """Google Voice texts: `--gv-link PHONE --street STREET` (or `--email`) tells the sender whose number it is; `--gv-scan [--gv-days N]` reads the last N days of
    Voice relay mail in every mailbox (read-only, BODY.PEEK), attributes each text / voicemail and records it (so Touch 2 skips that house); `--gv-list` shows what is
    recorded. Nothing is sent. The printout holds numbers, houses and how each was matched, never the text."""
    st = load_state()
    book = known_recipients(st, load_queue())
    if args.gv_link:
        phone = gv.norm_phone(args.gv_link)
        if not phone:
            print(f"{args.gv_link!r} is not a US phone number")
            return 2
        want = normalize_street(args.street or "")
        cands = ([(args.email.lower(), book.get(args.email.lower()) or {"street": args.street or ""})] if args.email
                 else [(to, info) for to, info in book.items() if want and normalize_street(info.get("street")).startswith(want)])
        streets_found = sorted({str(i.get("street")) for _t, i in cands})
        if not cands:
            print(f"no house we wrote about matches {args.street!r}: give the street as it appears in the e-mail subject, or --email")
            return 2
        if len({normalize_street(i.get("street")) for _t, i in cands}) > 1:
            print(f"more than one house matches {args.street or args.email!r}: " + "; ".join(streets_found[:8]) + " (be more specific)")
            return 2
        with file_lock("gv"):
            store = gv.load(GV_PATH)
            added = [gv.link(store, phone, street_key=normalize_street(i.get("street")), street=str(i.get("street") or ""), to=t, name=str(i.get("name") or ""))
                     for t, i in cands]
            gv.save(GV_PATH, store)
        print(f"{gv.fmt_phone(phone)} -> {', '.join(sorted({str(i.get('street')) for _t, i in cands}))} ({sum(added)} new link(s)); its texts now count as an answer and raise [CALL-NOW]")
        return 0
    if args.gv_ignore:
        try:
            with file_lock("gv"):
                store = gv.load(GV_PATH)
                added = gv.ignore(store, args.gv_ignore)
                gv.save(GV_PATH, store)
        except ValueError as exc:
            print(str(exc))
            return 2
        print(f"{gv.fmt_phone(gv.norm_phone(args.gv_ignore) or '')}: {'now ignored' if added else 'was already ignored'}: its texts are not read, recorded or alerted")
        return 0
    if args.gv_scan:
        days = max(1, int(args.gv_days or 14))
        since = (now_et() - timedelta(days=days)).strftime("%d-%b-%Y")
        rows, errors = [], []
        for acct in load_accounts():
            try:
                conn, user = imap_connect(acct) if not acct.primary else imap_connect()
            except Exception as exc:                            # noqa: BLE001
                errors.append(f"{acct.label}: {type(exc).__name__}")
                continue
            try:
                typ, _ = conn.select("INBOX", readonly=True)
                if typ != "OK":
                    errors.append(f"{acct.label}: INBOX not readable")
                    continue
                typ, data = conn.uid("search", None, "SINCE", since, "OR", "FROM", gv.RELAY_DOMAIN, "FROM", gv.VOICEMAIL_SENDER)
                ids = [x for x in (data[0].split() if typ == "OK" and data and data[0] else [])][-300:]
                for uid_b, hdr in _fetch_headers(conn, ids, "FROM SUBJECT DATE MESSAGE-ID", uid=True):
                    sender = email.utils.parseaddr(str(hdr.get("From") or ""))[1].lower()
                    if gv.kind(sender, str(hdr.get("Subject") or "")) not in ("text", "voicemail"):
                        continue
                    mid = str(hdr.get("Message-ID") or "").strip()
                    gstore = gv.load(GV_PATH)
                    if gv.is_ignored(gstore, gv.relay_phone(sender, str(hdr.get("Subject") or ""))) or (mid and any(e.get("mid") == mid for e in gstore["events"])):
                        continue
                    typ2, blob = conn.uid("fetch", uid_b.decode(), "(BODY.PEEK[]<0.60000>)")
                    raw = b"".join(part[1] for part in (blob or []) if isinstance(part, tuple))
                    text = _text_of(email.message_from_bytes(raw, policy=email.policy.default)) if raw else ""
                    res = process_voice(hdr, text, st, book, now_et(), lambda *_a: None, mailbox=user, quiet=True)
                    rows.append((acct.label, hdr.get("Date"), res))
            finally:
                with contextlib.suppress(Exception):
                    conn.logout()
        print(f"Google Voice back-fill, last {days} days: {len(rows)} new text / voicemail message(s)")
        for label, date_, r in rows:
            where = "; ".join(sorted({m['street'] or m['to'] for m in r['matches']})) or "UNATTRIBUTED"
            print(f"  {str(date_)[:25]:<26} {gv.fmt_phone(r['phone'] or ''):<15} {r['kind']:<9} via {r['how'] or 'none':<5} -> {where}  [{label}]")
        for _l, _d, r in rows:
            for addr in r.get("stop") or []:
                print(f"  STOP request by text from {gv.fmt_phone(r['phone'] or '')}: honor it with  python scripts/national_autopilot.py --dnc {addr}")
        unattributed = [r for _l, _d, r in rows if not r["matches"]]
        if unattributed:
            print(f"{len(unattributed)} unattributed: if one is an agent we wrote to, run  --gv-link \"<number>\" --street \"<their street>\"")
        for e in errors:
            print(f"  (could not read {e})")
        return 1 if errors and not rows else 0
    store = gv.load(GV_PATH)
    print(f"{len(store['phones'])} linked number(s), {len(store['events'])} recorded text / voicemail event(s), {len(store.get('ignored') or [])} ignored (personal) number(s)")
    for e in store["events"][-15:]:
        print(f"  {e.get('ts')}  {gv.fmt_phone(e.get('phone') or ''):<15} {e.get('kind'):<9} via {e.get('how'):<5} -> "
              + ("; ".join(sorted({m['street_key'] or m['to'] for m in e.get('matches') or []})) or "unattributed"))
    return 0


def cmd_hold_mailbox(args: argparse.Namespace) -> int:
    holds = held_mailboxes()
    wanted = (args.hold_mailbox or args.release_mailbox or "").strip().lower()
    acct = next((a for a in load_accounts() if wanted in (a.id, a.user.lower(), a.label.lower())), None)
    if acct is None:
        print(f"no such mailbox: {wanted!r} (known: {', '.join(a.id for a in load_accounts())})")
        return 2
    if args.hold_mailbox:
        holds[acct.id] = args.reason or "operator hold"
    else:
        holds.pop(acct.id, None)
    atomic_write_json(MAILBOX_HOLDS_PATH, holds)
    print(f"mailbox holds: {holds or 'none'}")
    return 0


@with_lock("state")
def cmd_resume(args: argparse.Namespace) -> int:
    """Clear the BRAKE pause of every mailbox that has one (or only `--resume ID`), and restart that mailbox's bounce count; another mailbox's
    count is untouched, an operator hold (`--hold-mailbox`) is never released here, and the bounced addresses stay off every list."""
    st = load_state()
    wanted = (getattr(args, "resume", None) or "all")
    wanted = None if wanted in ("all", True) else str(wanted).strip().lower()
    ids = []
    for a in load_accounts():
        if wanted and wanted not in (a.id, a.user.lower(), a.label.lower()):
            continue
        if _pause_get(st, a.id) or wanted:
            ids.append(a.id)
            _pause_put(st, a.id, None)
    if wanted and not ids:
        print(f"no such mailbox: {wanted!r}")
        return 2
    st["bounce_events"] = [ev for ev in st["bounce_events"] if rec_account(ev) not in ids] if ids else st["bounce_events"]
    bump_epoch(st)                                              # the daemon, mid-cycle, must not write its older pause back over this
    save_state(st)
    print(f"brake pause cleared for: {', '.join(ids) or 'none (nothing was braked)'} (their bounce count starts again; bounced addresses stay off the list)")
    return 0


@with_lock("state")
def cmd_dnc(args: argparse.Namespace) -> int:
    st = load_state()
    addr = args.dnc.strip().lower()
    if addr not in st["do_not_contact"]:
        st["do_not_contact"].append(addr)
    bump_epoch(st)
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


SNIPER_CONTROL_PATH = DROPS / "sniper_control.json"      # {"daily": true, "auto_release": 0, "auto_release_clean": false}: written by `bom_price_drop_sniper.py --daily on|off` / `--auto-release-clean on|off`
SNIPER_AT = (6, 30)                                       # the first daemon cycle after this time each day starts the sniper (late is better than never)
SNIPER_SCRIPT = ROOT / "scripts" / "bom_price_drop_sniper.py"


def sniper_settings() -> dict[str, Any]:
    raw = read_json(SNIPER_CONTROL_PATH, {})
    return raw if isinstance(raw, dict) else {}


def tick_sniper(now: datetime, st: dict[str, Any]) -> str | None:
    """Once a day, start the Back-on-Market / price-drop sniper in the background (it stages held, gated, price-free openers; it never sends).
    OFF until the operator turns it on (`python scripts/bom_price_drop_sniper.py --daily on`). Returns what it did, for the log."""
    ctl = sniper_settings()
    n = now.astimezone(ET)
    day = n.strftime("%Y-%m-%d")
    if not ctl.get("daily") or (n.hour, n.minute) < SNIPER_AT or st.get("sniper_day") == day:
        return None
    st["sniper_day"] = day                                      # claimed before it starts: a crash never starts it twice
    save_state(st)
    cmd = [sys.executable, str(SNIPER_SCRIPT), "--pull", "--stage-queue"]
    if ctl.get("auto_release_clean") is True and n.weekday() in SNIPER_RELEASE_DAYS:       # the clean release (only the clean, strong openers; the script re-checks every gate) runs Tuesday-Saturday; staging runs daily
        cmd += ["--auto-release-clean", "--limit", str(min(int(ctl.get("auto_release_limit") or MAX_AUTO_RELEASE), MAX_AUTO_RELEASE))]
    elif ctl.get("auto_release_clean") is not True and ctl.get("auto_release"):
        cmd += ["--auto-release", str(int(ctl["auto_release"]))]
    try:
        (ROOT / "logs").mkdir(exist_ok=True)
        with open(ROOT / "logs" / "sniper.log", "a") as out:
            subprocess.Popen(cmd, cwd=str(ROOT), stdout=out, stderr=out, start_new_session=True)
    except Exception as exc:                                    # noqa: BLE001 - the sniper never stops the sender
        log(f"sniper did not start: {type(exc).__name__}")
        return "failed"
    log("sniper started (back-on-market / price-drop scan; staged openers wait held for your release)")
    return "started"


AUTO_NEG_SCRIPT = ROOT / "scripts" / "mail_hub.py"
AUTO_NEG_ENABLED = True                                   # tests turn it off (a test must never start a real process)
AUTO_NEG_EVERY = timedelta(minutes=3)                     # the five-mailbox reply engine (engine/auto_negotiator.py) runs as its own short process this often


def tick_auto_negotiator(now: datetime, st: dict[str, Any]) -> str | None:
    """Start one pass of the reply engine (`mail_hub.py --auto-run`) in the background every few minutes, 8 AM-9 PM ET. It classifies replies in ALL five mailboxes and
    queues them for approval (default `shadow_approval`) or, only when the operator turned `--auto-qual on`, sends the one allow-listed first reply. A pass never blocks
    the sender, never starts twice (its own lock) and a crash is logged, not raised."""
    ctl = read_json(DROPS / "auto_negotiator_control.json", {})
    if not AUTO_NEG_ENABLED or (isinstance(ctl, dict) and ctl.get("enabled") is False):
        return None
    n = now.astimezone(ET)
    if not (POLL_START <= (n.hour, n.minute) < POLL_END):
        return None
    last = parse_iso(st.get("auto_neg_at"))
    if last and now.astimezone(timezone.utc) - last < AUTO_NEG_EVERY:
        return None
    st["auto_neg_at"] = utc_iso(now)
    save_state(st)
    try:
        LOGS_DIR.mkdir(exist_ok=True)
        with open(LOGS_DIR / "auto_negotiator.log", "a") as out:
            subprocess.Popen([sys.executable, str(AUTO_NEG_SCRIPT), "--auto-run"], cwd=str(ROOT), stdout=out, stderr=out, start_new_session=True)
    except Exception as exc:                                    # noqa: BLE001 - the reply engine never stops the sender
        log(f"reply engine did not start: {type(exc).__name__}")
        return "failed"
    return "started"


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
    out["sniper"] = tick_sniper(now, st)
    st = load_state()                                           # tick_sniper saved its own claim
    out["auto_negotiator"] = tick_auto_negotiator(now, st)
    out["poll"] = tick_poll(now, st, queue + partners)
    st = load_state()                                           # the poll saved its own changes
    out["watchdog"] = tick_watchdog(now, st)
    out["send"] = tick_send(now, queue=queue, st=st, start_at=start_at, partner_queue=partners)
    p = pause_active(st, now)
    if p and st.get("notified_pause") != p.get("set"):
        with contextlib.suppress(Exception):
            mail_self("[NATIONAL-PAUSED] national autopilot paused", f"Paused: {p.get('why')}.\nUntil: {p.get('until') or 'you run --resume'}.\n"
                      "No cold e-mail goes out from this mailbox until then; replies and bounces are still read.")
        st["notified_pause"] = p.get("set")
        save_state(st)
    for acct in load_accounts():                                # a pool mailbox's pause: ONE [AUTOPILOT-WARN], the others keep going
        if acct.primary:
            continue
        pp = pause_active(st, now, acct.id)
        state = acct_state(st, acct.id)
        if pp and state.get("notified_pause") != pp.get("set"):
            with contextlib.suppress(Exception):
                mail_self(f"{WARN_TAG} mailbox {acct.label} paused: {pp.get('why')}"[:150],
                          f"Mailbox {acct.user} is paused: {pp.get('why')}.\nUntil: {pp.get('until') or 'you run --resume'}.\n"
                          "Every other mailbox keeps sending; replies and bounces in this one are still read.")
            state["notified_pause"] = pp.get("set")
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
        log(f"national autopilot started (cap {DAILY_CAP}/24h, cold hours Mon-Fri 8:30-5:30 / Sat 8:30-11:30 ET, replies 8-8 daily, start_at={start_at})")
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
                if send.get("action") in ("sent", "failed", "paused", "refused"):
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
    ap.add_argument("--telemetry-report", action="store_true", help="print the event ledger report (reply / bounce / opt-out rates by state, script, segment, mailbox); read-only")
    ap.add_argument("--telemetry-days", type=int, default=30, help="window for --telemetry-report")
    ap.add_argument("--resume", nargs="?", const="all", metavar="MAILBOX",
                    help="clear a bounce-brake pause (after you looked at why): every braked mailbox, or just the one named; never an operator hold")
    ap.add_argument("--hold", nargs="+", action="extend", metavar="ID", help="keep queued items out of sends (id / street / address text): `--hold A B` or `--hold A --hold B`")
    ap.add_argument("--release", nargs="+", action="extend", metavar="ID", help="release held items by id: `--release A B` or `--release A --release B`; "
                                                                               "add --dry-run to see what would change and write nothing")
    ap.add_argument("--dnc", help="add an e-mail address to the do-not-contact list")
    ap.add_argument("--undnc", metavar="EMAIL", help="take an address OFF the do-not-contact list (a mistaken opt-out)")
    ap.add_argument("--pause-touch2", nargs="?", const="indefinite", metavar="WHEN",
                    help="no Touch-2 bump before WHEN (Eastern: 2026-11-30 or 2026-11-30 08:30); with no time, until --resume-touch2. Fresh deals and partner notes are not affected")
    ap.add_argument("--resume-touch2", action="store_true", help="lift the Touch-2 pause (the built-in default pause too)")
    ap.add_argument("--reserve-primary", type=int, metavar="N", help="keep N of the primary mailbox's daily slots for your own manual sends, until --until (default: 4 hours)")
    ap.add_argument("--until", metavar="WHEN", help="with --reserve-primary: Eastern time the reserve ends, e.g. '2026-11-27 11:00'")
    ap.add_argument("--clear-reserve", action="store_true", help="release the primary-mailbox reserve")
    ap.add_argument("--thread", metavar="STREET", help="with --thread-status: the sent house this applies to (a unique part of its street)")
    ap.add_argument("--thread-status", choices=THREAD_STATUSES, help="mark --thread under_contract / sold / dead / active: no Touch-2 bump ever goes to it")
    ap.add_argument("--thread-note", default="", help="with --thread-status: a short reason")
    ap.add_argument("--list-threads", action="store_true", help="show every thread marked with --thread-status and what Touch 2 will do on Monday")
    ap.add_argument("--gv-scan", action="store_true", help="read the last --gv-days of Google Voice text / voicemail mail in every mailbox (read-only), attribute each to a house, record it (Touch 2 then skips that house)")
    ap.add_argument("--gv-days", type=int, default=14, help="with --gv-scan: how many days back (default 14)")
    ap.add_argument("--gv-link", metavar="PHONE", help="tell the sender whose number this is: with --street STREET (a house we wrote about) or --email")
    ap.add_argument("--street", help="with --gv-link: the house, as in our e-mail subject (e.g. '1043 Seymour')")
    ap.add_argument("--email", help="with --gv-link: the agent's e-mail address")
    ap.add_argument("--gv-ignore", metavar="PHONE", help="a number that is NOT business (family, friends): its texts are never read, recorded or alerted")
    ap.add_argument("--gv-list", action="store_true", help="show the linked Google Voice numbers and the last recorded texts (numbers and houses, never text)")
    ap.add_argument("--health-check", action="store_true", help="disk + queue watchdog now (the daemon runs it at 8:00 AM ET); trims "
                                                                "scratch files only when under 3 GB free")
    ap.add_argument("--daily-digest", action="store_true", help="mail the [AUTOPILOT-DAILY] digest now (the daemon does at 6:35 PM ET)")
    ap.add_argument("--test-mailboxes", action="store_true", help="sign in to every configured mailbox (IMAP + SMTP login, nothing sent)")
    ap.add_argument("--imap-only", action="store_true", help="with --test-mailboxes: only the read-only IMAP login, no SMTP login")
    ap.add_argument("--hold-mailbox", metavar="ID", help="keep a mailbox (primary, pool1 ... or its address) off cold sends until --release-mailbox")
    ap.add_argument("--release-mailbox", metavar="ID", help="let a held mailbox send cold e-mail again")
    ap.add_argument("--reason", help="with --hold-mailbox: why (shown in the pause alert and the status)")
    ap.add_argument("--export-crm", action="store_true", help="write data/overnight_drops/pipeline_crm.md (warm threads, buyers by hub, Touch-2 queue, mailbox health); read-only")
    ap.add_argument("--presend-audit", action="store_true", help="dry-run the whole queue (deals + partners) through the pre-send gate; sends nothing")
    ap.add_argument("--no-mail", action="store_true", help="with --health-check / --daily-digest: print, do not e-mail")
    args = ap.parse_args(argv)
    if args.hold or args.release:
        return cmd_hold(args)
    if args.pause_touch2 is not None or args.resume_touch2:
        return cmd_touch2_control(args)
    if args.thread or args.thread_status or args.list_threads:
        return cmd_thread(args)
    if args.gv_scan or args.gv_link or args.gv_list or args.gv_ignore:
        return cmd_gv(args)
    if args.reserve_primary is not None or args.clear_reserve:
        return cmd_reserve(args)
    if args.export_crm:
        snap = export_crm()
        print(f"wrote {CRM_PATH}")
        print("\n".join(crm_actions(snap)))
        return 0
    if args.presend_audit:
        return cmd_presend_audit(args)
    if args.hold_mailbox or args.release_mailbox:
        return cmd_hold_mailbox(args)
    if args.test_mailboxes:
        return cmd_test_mailboxes(args)
    if args.health_check or args.daily_digest:
        return cmd_watchdog(args)
    if args.build_queue:
        return cmd_build_queue(args)
    if args.dry_run:
        return cmd_dry_run(args)
    if args.telemetry_report:
        print(tm.render_report(tm.report(args.telemetry_days)))
        return 0
    if args.status:
        return cmd_status(args)
    if args.resume:
        return cmd_resume(args)
    if args.dnc:
        return cmd_dnc(args)
    if args.undnc:
        return cmd_undnc(args)
    if args.once:
        return cmd_once(args)
    if args.daemon:
        return cmd_daemon(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
