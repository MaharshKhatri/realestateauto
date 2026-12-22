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
import logging
import logging.handlers
import os
import random
import re
import shlex
import shutil
import signal
import smtplib
import socket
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
from engine import followup_scheduler as followups
from engine import conversation                              # noqa: E402  (v6.6: one memory per person, the may_send gate)
from engine import telemetry as tm                         # noqa: E402  (immutable event ledger; record() never raises)
from engine import send_state_gate as sg                   # noqa: E402  (blocked / not-cleared states, config/state_profiles.yaml `send_gate:`)
from engine import safe_state                                # noqa: E402  (checksummed state files; a damaged one is never read as empty)
from engine import push_notify                               # noqa: E402  (ntfy pushes and the Healthchecks dead-man's switch)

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
OUTBOX_PATH = DROPS / "outbox.json"                                # one durable intent per message handed to SMTP (never sent twice on doubt)
# the writer lock (git-ignored state/); a scratch drops folder (tests) keeps its own, so a test can never touch the real one
STATE_DIR = Path(os.environ.get("NATIONAL_AUTOPILOT_STATE_DIR") or (DROPS / "state" if os.environ.get("NATIONAL_AUTOPILOT_DROPS") else ROOT / "state"))
OWNER_DIR = Path(os.environ.get("NATIONAL_AUTOPILOT_OWNER_DIR") or ROOT / "data")   # data/CLOUD_ACTIVE / data/MAC_ACTIVE: which machine owns the queue

# -- tunables (the operator's numbers) ---------------------------------------------------------------------------------------
DAILY_CAP = 28                          # cold sends per rolling 24 h from an established Gmail mailbox (v5.0 warmed Gmail: 28/day)
WINDOW_START = (8, 0)                   # ET: the outer bounds (health check, digests); COLD_HOURS below decides when a COLD e-mail may go
WINDOW_END = (21, 0)
# Cold hours (v5.0): Monday-Saturday 8:00 AM-9:00 PM ET, NEVER Sunday.
# datetime.weekday(): Mon=0 ... Sun=6; None = closed all day. This is for cold first touches, partner notes and Touch-2 bumps only.
COLD_HOURS: dict[int, tuple[tuple[int, int], tuple[int, int]] | None] = {0: ((8, 0), (21, 0)), 1: ((8, 0), (21, 0)), 2: ((8, 0), (21, 0)), 3: ((8, 0), (21, 0)),
                                                                        4: ((8, 0), (21, 0)), 5: ((8, 0), (21, 0)), 6: None}
# Replies to someone who wrote to us are not cold mail: the reply engine answers 24/7 across all mailboxes, every day of the week.
REPLY_HOURS = ((0, 0), (24, 0))
SNIPER_RELEASE_DAYS = (1, 2, 3, 4, 5)   # the daily clean release runs Tuesday-Saturday; Monday's list is the operator's own timer
MAX_AUTO_RELEASE = 15                   # openers the daemon may release by itself in one day
GAP_SECONDS = (480, 720)                # 8-12 minutes between this script's sends
MANUAL_GAP_SECONDS = 240                # never within 4 minutes of ANY message in Gmail Sent
# Two regimes, 24/7 (v5.0). Business: Mon-Sat 8:00 AM-9:00 PM ET (poll every 2 minutes; cold mail only inside COLD_HOURS).
# Off-hours: nights and Sundays (zero cold SMTP; poll every 3 minutes; replies, triage and enrichment run 24/7).
BUSINESS_HOURS = ((8, 0), (21, 0))
POLL_EVERY = timedelta(seconds=max(30, int(os.environ.get("POLL_EVERY_SECONDS", "120") or 120)))       # business hours (v8.2.17: env, VM 60 s)
POLL_EVERY_OFF = timedelta(seconds=max(30, int(os.environ.get("POLL_EVERY_OFF_SECONDS", "180") or 180)))  # nights and Sundays (VM 60 s: 24/7)
HOT_MAX_AGE_HOURS = 72                  # an older reply (a first read after a long gap or a takeover) is summarized, never alerted as "call now"
HOT_ALERTS = True                       # a reply that is available / price talk / a call request / interest is flagged [HOT] with the number to call (tests turn it off)
HOT_NOTIFY = True                       # ... and raises a macOS notification with a sound on this Mac (tests turn it off)
HOT_LOG_PATH = ROOT / "logs" / "hot_replies.log"
GV_PATH = DROPS / "gv_texts.json"                      # Google Voice: {"phones": {phone10: [agent...]}, "events": [...]}; numbers, street keys and Message-IDs only, never text
POLL_START = (8, 0)
POLL_END = (21, 0)
MIN_SENDS_FOR_RATE = 10
BOUNCE_RATE_LIMIT = 0.02                # more than 2% hard bounces over 10+ sends in 7 days pauses that mailbox (operator 2026-12-03)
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


def state_block(item: dict[str, Any], body: str | None = None, *, now: datetime | None = None) -> str | None:
    """Why this item's state forbids an automated e-mail of its kind (listing inquiry vs buyer marketing), or None. Fails closed. The body
    checked is the FINAL one: `body` when the caller already built it (send_item: after the footer and principal-line edits, exactly what
    reaches SMTP), else the queued body after clean_footer(). So a state's required disclosure (Indiana's sentence) is checked on the text
    that is really sent, never on a draft that a later edit could change."""
    text = body if body is not None else clean_footer(str(item.get("body") or ""))
    from engine.outreach_policy import zone_for
    local_day = now.astimezone(zone_for(item) or ET).date() if now else None
    return sg.blocked_reason(item.get("state"), sg.kind_of(item), text, state_rules(), zip=str(item.get("zip") or ""), city=str(item.get("city") or ""),
                             property_class=str(item.get("property_class") or ""), item_cleared=item.get("attorney_cleared") is True, today=local_day)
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
POOL_RAMP = ((3, 8), (6, 15), (10, 22), (13, 25))  # (last day of the account's life, sends / 24 h): ramps cleanly to 28 at day 14+
TOUCH2_ENABLED = True                   # the one-time in-thread bump of a deal e-mail nobody answered (tests turn it off)
TOUCH2_AFTER_HOURS = 72                 # ... after 72 hours AND 3 weekdays (a Friday e-mail is bumped on Wednesday, not Monday)
TOUCH2_MIN_WEEKDAYS = 3
TOUCH2_MAX_AGE_DAYS = 14                # an e-mail older than this is stale, not "buried"
TOUCH2_NOT_BEFORE_DEFAULT: str | None = "2026-11-30T08:30"   # ET. No Touch-2 bump before this moment (Black Friday, 2026-11-27: the Mac starts with
                                        # ~56 bumps due and none of them should land on a holiday weekend). Overridden by the control file below.
TOUCH2_CONTROL_PATH = DROPS / "touch2_control.json"   # {"paused": true} = until --resume-touch2; {"not_before": "<ET time>"}; {"not_before": null} = no pause
TOUCH2_SHARE = 0.30                     # at most this share of the day's slots (and never twice in a row while fresh deals wait)
INBOUND_CACHE_SECONDS = 300
TOUCH2_TEXT = ("Hi {first}, just floating this back to the top in case it got buried. Is {address} still available? Happy to "
               "put an as-is offer together if the seller is motivated.")   # v6.7: no photo request (the listing already shows them)
TOUCH3_CONVERSION_V78 = os.environ.get("TOUCH3_CONVERSION_V78", "on").strip().lower() not in {"0", "off", "false", "no"}
TOUCH3_TEXT = ("Hi {first},\n\nFollowing up once more on {address}. If a deep cash discount doesn't work, we can look at a fast "
               "14-day all-cash close as-is or a flexible terms or retail novation option much closer to the seller's asking price. "
               "Would the seller be open to comparing how those two options net out?")
AD_LINE = re.compile(r"(?im)^[ \t]*A business solicitation from .*$\n?")
GATE_REQUIRE_VERIFIED = True            # a deal with a custom-domain e-mail or listing nobody verified is refused (tests turn this off)
PARTNER_FIRST_SLOTS = {n.strip() for n in (os.environ.get("POOL_PARTNER_FIRST") or "2").split(",") if n.strip()}   # pool slots that serve partner notes first
OPTICS_WORDS = ("realestate", "realty")  # a mailbox whose address contains one of these carries the principal-not-agent line
PRINCIPAL_LINE = "Private investor / principal; not a licensed real estate agent or broker."
POOL_CAP_AFTER = 28                     # day 14 and on (warmed Gmail pool cap)
# The Google Workspace seats on the operator's own domains (2026-12-03). Cap by SENDING day (a day with no send doesn't age a seat):
# days 1-3: 8-10, days 4-7: 18-22, day 8 on: 30-35. POOL_WORKSPACE_DOMAINS (comma separated) overrides the list.
WORKSPACE_DOMAINS = frozenset(d.strip().lower() for d in (os.environ.get("POOL_WORKSPACE_DOMAINS")
                              or "khatriacquisitions.com,khatriinvestments.com,khatrimidwest.com").split(",") if d.strip())
WORKSPACE_RAMP = (8, 9, 10, 18, 19, 20, 22, 30, 31, 32, 33, 34, 35, 35)
# A bounce brake lifts by itself: 48 hours the first time, 5 days the second inside two weeks; a third stays until --resume. After it
# lifts, the bounce count starts again, and the fragile-mailbox cap still throttles it while old bounces are inside 7 days.
BRAKE_COOLDOWN_HOURS = (48, 120)
BRAKE_HISTORY_DAYS = 14
POOL_EARLY_BRAKE = 2                    # a brand-new mailbox pauses on 2 hard bounces in 24 h (the primary: EARLY_BRAKE 3)
POOL_MIN_SENDS_FOR_RATE = 10            # ... and applies the 4% rule after 10 sends (the primary: 20)
def _env_gap(name: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        lo, hi = (int(x) for x in os.environ[name].split(","))
        return (lo, hi) if 15 <= lo <= hi else default
    except (KeyError, ValueError):
        return default


# v6.7 (2026-12-10, operator: "send the maximum"): 45-100 s left the 11 mailboxes far under their caps by 5:30 PM. Each mailbox keeps its own
# 8-12 minute gap and cap; only the spacing between two DIFFERENT mailboxes' sends is shorter. FLEET_GAP_SECONDS="lo,hi" overrides (lo >= 15).
GLOBAL_GAP_SECONDS = _env_gap("FLEET_GAP_SECONDS", (30, 60))   # with several mailboxes: at least this long between ANY two sends
RETRY_WAITS = (3, 10)                   # seconds between tries of a transient network failure (DNS, timeout, dropped IMAP line); tests set ()
POLL_WARN_AFTER = 3                     # consecutive failed polls of one mailbox before one [AUTOPILOT-WARN] (5-minute polls: ~15 minutes)
SENT_WARN_AFTER_MINUTES = 15            # ... and how long a mailbox's Sent must stay unreadable before one
POLL_GIVE_UP = 3                        # a message that fails for a NON-network reason this many polls running is skipped, loudly
SENT_CACHE_SECONDS = 60                 # a mailbox's Sent index is re-read at most this often (tests set 0)
# v8.3.7: the 45-day Sent read is the expensive part of an inbound pass (2,100+ headers in the primary, ~66 s). After one full read the
# index is kept on disk with the mailbox's UIDVALIDITY and highest UID, and later reads fetch only headers newer than that cursor: one cheap
# UID SEARCH plus a handful of headers. UIDVALIDITY changes, a missing/corrupt cache, or an index older than SENT_SYNC_MAX_AGE_HOURS fall
# back to the full read (read-message and UIDVALIDITY recovery stay intact). SENT_INCREMENTAL_SYNC=0 restores the old full read.
SENT_INCREMENTAL_SYNC = os.environ.get("SENT_INCREMENTAL_SYNC", "1") != "0"
SENT_SYNC_MAX_AGE_HOURS = max(1.0, float(os.environ.get("SENT_SYNC_MAX_AGE_HOURS", "168") or 168))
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


_FILE_LOGGER: logging.Logger | None = None


def setup_file_logging(path: Path, max_bytes: int = 5 * 1024 * 1024, backups: int = 5) -> logging.Logger:
    """Structured (one JSON object per line), size-rotated log for the 24/7 runner (logs/mac_runner.log)."""
    global _FILE_LOGGER
    path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("wholesale.runner")
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    _FILE_LOGGER = logger
    return logger


def log(msg: str, level: str = "info") -> None:
    now = datetime.now(ET)
    text = mail.redact(msg)
    if _FILE_LOGGER is not None:
        _FILE_LOGGER.info(json.dumps({"ts": now.isoformat(timespec="seconds"), "level": level, "pid": os.getpid(), "msg": text}, ensure_ascii=False))
        return
    print(f"{now.strftime('%Y-%m-%d %H:%M:%S')} ET  {text}", flush=True)


def atomic_write_json(path: Path, data: Any) -> None:
    """Write a JSON file so a crash never leaves it half-written (temp file, fsync, rename), with a checksummed backup next to it."""
    safe_state.write_json(path, data)


_DNC_BLOCK = re.compile(r'"do_not_contact"\s*:\s*\[(.*?)\]', re.S)
_ANY_STOP = re.compile(r'"(@?[A-Za-z0-9._%+\'-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"')


def _salvage_dnc_list(damaged: str, restored: Any) -> Any:
    """Every address in a damaged hand-kept stop list is kept (one too many only blocks mail; one too few breaks a promise)."""
    found = [a.lower() for a in _ANY_STOP.findall(damaged)] + [a.lower() for a in re.findall(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", damaged)]
    base = restored if isinstance(restored, list) else list((restored or {}).get("emails") or []) if isinstance(restored, dict) else []
    merged = sorted({str(a).strip().lower() for a in [*base, *found] if a})
    return merged if merged else restored


def _salvage_state(damaged: str, restored: Any) -> Any:
    """From a damaged sender state, only the do-not-contact entries are salvaged (never anything that could allow a send)."""
    block = _DNC_BLOCK.search(damaged)
    if not block or not isinstance(restored, dict):
        return restored
    found = [a.lower() for a in _ANY_STOP.findall(block.group(1))]
    restored["do_not_contact"] = list(dict.fromkeys([*(restored.get("do_not_contact") or []), *found]))
    return restored


def _is_dict(value: Any) -> bool:
    return isinstance(value, dict)


def _loader_for(path: Path) -> dict[str, Any]:
    name = path.name
    if name == STATE_PATH.name:
        return {"validate": _is_dict, "restore_missing": True, "salvage": _salvage_state}
    if name in (LOG_PATH.name, OUTBOX_PATH.name):
        return {"validate": _is_dict, "restore_missing": True}
    if name in (THREAD_STATUS_PATH.name, MAILBOX_HOLDS_PATH.name):      # a wrong shape here would silently lift a "never bump" mark or a mailbox hold
        return {"validate": _is_dict}
    if name == DNC_PATH.name:
        return {"validate": lambda v: isinstance(v, (list, dict)), "restore_missing": True, "salvage": _salvage_dnc_list}
    return {}


def read_json(path: Path, default: Any) -> Any:
    """Missing = `default`. Damaged = quarantined and restored from the checksummed backup, or `safe_state.StateCorrupt` (never an empty default)."""
    return safe_state.load_json(path, default, **_loader_for(path))


RESTORE_HOLD_MINUTES = 30                       # after a file was restored from backup, cold mail waits and the inboxes are re-read first


def _on_corrupt(path: Path, what: str) -> None:
    """A damaged state file is always loud: a log line, a RED push, and (for the send records) a pause of cold mail while it is looked at."""
    log(f"STATE FILE {path.name} {what}", "error")
    push_notify.red(f"state-file:{path.name}", f"{path.name} {what}.", episode=datetime.now(ET).strftime("%Y%m%d%H"))
    if path.name in (STATE_PATH.name, LOG_PATH.name, OUTBOX_PATH.name, DNC_PATH.name, QUEUE_PATH.name, PARTNER_QUEUE_PATH.name, THREAD_STATUS_PATH.name):
        with contextlib.suppress(OSError):
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            marks = {**_restored_marks(), path.name: utc_iso()}
            (STATE_DIR / "restored.json").write_text(json.dumps(marks), encoding="utf-8")


safe_state.on_corrupt(_on_corrupt)


def _restored_marks() -> dict[str, str]:
    """{file name: when it was last found damaged}. An unreadable note counts as "just now" for everything (careful side)."""
    try:
        raw = json.loads((STATE_DIR / "restored.json").read_text(encoding="utf-8"))
        return {str(k): str(v) for k, v in raw.items()} if isinstance(raw, dict) else {"a state file": utc_iso()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {"a state file": utc_iso()}


def _recently_restored(now: datetime, name: str) -> bool:
    at = parse_iso(_restored_marks().get(name))
    return bool(at) and now.astimezone(timezone.utc) - at < timedelta(minutes=RESTORE_HOLD_MINUTES)


def restore_hold(now: datetime) -> str | None:
    """Why NO cold mail may go: a file every send depends on was just restored from its backup. (A restored partner file holds only the partner notes.)"""
    name = next((n for n in _restored_marks() if n != PARTNER_QUEUE_PATH.name and _recently_restored(now, n)), None)
    if name:
        return f"{name} was restored from backup: cold mail waits {RESTORE_HOLD_MINUTES} minutes while the inboxes are re-read"
    return None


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


FRESHNESS_MAX_AGE_HOURS = float(os.getenv("FRESHNESS_MAX_AGE_HOURS", "72"))   # v7.0b: 0 = the old "checked today" rule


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
        from engine.deal_ledger import identifier
        key = identifier(it["street"], it.get("state") or "")
        it.update(q.get("document_freshness", {}).get(key, {}))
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
        if required_day := q.get("freshness_required_on"):
            checked = parse_iso(it.get("freshness_checked"))
            if FRESHNESS_MAX_AGE_HOURS > 0:
                # v7.0b: an active listing checked within the window stays sendable (a price-free Touch 1 itself asks "still available?").
                # The old rule held EVERY item not re-checked TODAY: the daily re-check of the whole queue spent the listing provider's
                # day (1,200 calls) before the refill could source new leads, and 551 items sat held ("no leads").
                if not checked or datetime.now(timezone.utc) - checked > timedelta(hours=FRESHNESS_MAX_AGE_HOURS):
                    it["freshness_hold"] = True
            elif not checked or checked.astimezone(ET).date().isoformat() < required_day:
                it["freshness_hold"] = True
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


# -- the high-water mark --------------------------------------------------------------------------------------------------------
# 2026-12-03: a file copy from the Mac overwrote the VM's history with a five-day-old one: 37 sends and a stop request vanished and
# nothing noticed. The mark lives OUTSIDE the repository folder (a copy of the project can't carry it along). It keeps how far the
# send history got and every suppression, so a history that went backwards stops cold mail and no stop request is ever forgotten.
HIGHWATER_ENV = "NATIONAL_AUTOPILOT_HIGHWATER"
ROLLBACK_SLACK = 0            # confirmed sends the history may be behind the mark before cold mail stops


def highwater_path() -> Path:
    env = os.environ.get(HIGHWATER_ENV)
    if env:
        return Path(env)
    if DROPS == ROOT / "data" / "overnight_drops":
        return Path.home() / ".wholesale_highwater.json"
    return DROPS / ".highwater.json"                              # a scratch queue folder keeps its own mark


def _mark() -> dict[str, Any]:
    if os.environ.get(HIGHWATER_ENV) == "off":
        return {}
    try:
        data = json.loads(highwater_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _history(st: dict[str, Any]) -> tuple[int, str]:
    # every record but an unconfirmed one: a later bounce changes a record's status and must not read as a lost send
    stamps = [str(r.get("timestamp") or "") for r in st.get("sends") or [] if str(r.get("status")) != "sending"]
    latest = max((parse_iso(s) for s in stamps if parse_iso(s)), default=None)
    return len(stamps), utc_iso(latest) if latest else ""


def write_mark(st: dict[str, Any], *, reset: bool = False) -> None:
    """Move the mark forward (never back, unless `reset`: the operator's --accept-state)."""
    if os.environ.get(HIGHWATER_ENV) == "off":
        return
    old = {} if reset else _mark()
    count, latest = _history(st)
    removed = {str(x).strip().lower() for x in st.get("dnc_removed") or []}
    mark = {"sends": max(int(old.get("sends") or 0), count), "latest_send": max(str(old.get("latest_send") or ""), latest),
            "do_not_contact": [e for e in _union(old.get("do_not_contact"), st.get("do_not_contact")) if str(e).strip().lower() not in removed],
            "do_not_contact_phones": _union(old.get("do_not_contact_phones"), st.get("do_not_contact_phones")),
            "bounced": {**(old.get("bounced") or {}), **(st.get("bounced") or {})}}
    try:
        path = highwater_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(mark), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:                                        # the mark is a second line of defence: it never breaks a save
        log(f"could not write the high-water mark ({type(exc).__name__})")


def history_rolled_back(st: dict[str, Any]) -> str | None:
    """Why the send history looks older than what this machine has already done (None = fine)."""
    mark = _mark()
    if not mark:
        return None
    count, latest = _history(st)
    if int(mark.get("sends") or 0) - count > ROLLBACK_SLACK and str(mark.get("latest_send") or "") > latest:
        return (f"the send history went backwards ({count} confirmed sends on file, {mark['sends']} recorded before): a file was overwritten or "
                "restored. Cold mail is stopped; recover the history, or accept it with --accept-state")
    return None


def restore_suppressions(st: dict[str, Any]) -> None:
    """Every stop request and dead address in the mark is put back (an --undnc takes its address out of the mark first)."""
    mark = _mark()
    removed = {str(x).strip().lower() for x in st.get("dnc_removed") or []}
    st["do_not_contact"] = [e for e in _union(st.get("do_not_contact"), mark.get("do_not_contact")) if str(e).strip().lower() not in removed]
    if mark.get("do_not_contact_phones"):
        st["do_not_contact_phones"] = _union(st.get("do_not_contact_phones"), mark["do_not_contact_phones"])
    st["bounced"] = {**(mark.get("bounced") or {}), **(st.get("bounced") or {})}


# -- state --------------------------------------------------------------------------------------------------------------------
def load_state(path: Path = STATE_PATH) -> dict[str, Any]:
    st = read_json(path, {}) or {}
    st.setdefault("version", 1)
    for key, default in (("sends", []), ("bounced", {}), ("do_not_contact", []), ("paused", None), ("next_send_after", None),
                         ("attempts", {}), ("skipped", {}), ("idle_check_after", None), ("replies_seen", {}), ("poll", {}), ("bounce_events", []),
                         ("notified_pause", None), ("reply_events", []), ("health", {}), ("digest", {}), ("accounts", {}), ("backoff", {})):
        st.setdefault(key, default)
    if path == STATE_PATH:
        restore_suppressions(st)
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
    st["dnc_removed"] = sorted({*(st.get("dnc_removed") or []), addr})        # save_state filters it out of every merge
    bump_epoch(st)
    mark = _mark()
    if mark:                                                      # the operator's own removal: out of the mark too
        mark["do_not_contact"] = [e for e in mark.get("do_not_contact") or [] if str(e).strip().lower() != addr]
        highwater_path().write_text(json.dumps(mark), encoding="utf-8")
    save_state(st)
    atomic_write_json(DNC_PATH, sorted(load_dnc() - {addr}))
    print(f"{addr} " + ("taken off the do-not-contact list (the next daemon save keeps it off)" if was else "was not on the do-not-contact list"))
    return 0


CLI_OWNED = ("paused", "bounce_events")                   # keys a CLI command (--resume) changes and the daemon must not overwrite with its older copy


def bump_epoch(st: dict[str, Any]) -> None:
    st["cli_epoch"] = int(st.get("cli_epoch") or 0) + 1


def _union(a: Iterable[Any] | None, b: Iterable[Any] | None) -> list[Any]:
    return list(dict.fromkeys([*(a or []), *(b or [])]))


def save_state(st: dict[str, Any], path: Path = STATE_PATH) -> None:
    """Write the state under the state lock. Suppressions only ever grow here: the do-not-contact addresses and numbers, the bounced addresses, the temporary
    backoffs and each mailbox's last accepted send are MERGED with what is on disk, so a process holding an older copy (the daemon, the reply engine) can
    never drop a stop request another process recorded. If a CLI command changed the file since this process loaded it (`cli_epoch` newer), its pause changes
    and its --undnc removals win."""
    with file_lock("state"):
        disk = read_json(path, None) if path.exists() else None
        if isinstance(disk, dict):
            newer_cli = int(disk.get("cli_epoch") or 0) > int(st.get("cli_epoch") or 0)
            removed = {str(x).strip().lower() for x in [*(st.get("dnc_removed") or []), *((disk.get("dnc_removed") or []) if newer_cli else [])]}
            merged = _union(disk.get("do_not_contact"), st.get("do_not_contact"))
            st["do_not_contact"] = [e for e in merged if str(e).strip().lower() not in removed]
            st["do_not_contact_phones"] = _union(disk.get("do_not_contact_phones"), st.get("do_not_contact_phones"))
            st["bounced"] = {**(disk.get("bounced") or {}), **(st.get("bounced") or {})}
            backoff = dict(disk.get("backoff") or {})
            for k, v in (st.get("backoff") or {}).items():
                backoff[k] = max(str(backoff.get(k) or ""), str(v))
            st["backoff"] = backoff
            for acct_id, a in (disk.get("accounts") or {}).items():
                accept = (a or {}).get("last_smtp_accept")
                mine = st.setdefault("accounts", {}).setdefault(acct_id, {})
                if accept and str(accept) > str(mine.get("last_smtp_accept") or ""):
                    mine["last_smtp_accept"] = accept
            if newer_cli:
                st["dnc_removed"] = []
                for key in CLI_OWNED:
                    if key in disk:
                        st[key] = disk[key]
                for acct_id, a in (disk.get("accounts") or {}).items():
                    st.setdefault("accounts", {}).setdefault(acct_id, {})["paused"] = (a or {}).get("paused")
                st["cli_epoch"] = disk["cli_epoch"]
        atomic_write_json(path, st)
        if path == STATE_PATH:
            write_mark(st)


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


def normalize_counterparty(address: str | None) -> str:
    """One mailbox, one spelling: lower case; Gmail ignores dots and +tags ("a.b+x@googlemail.com" is "ab@gmail.com")."""
    a = str(address or "").strip().lower()
    local, _, dom = a.partition("@")
    if dom in ("gmail.com", "googlemail.com") and local:
        local, dom = local.split("+")[0].replace(".", ""), "gmail.com"
    return f"{local}@{dom}" if dom else a


def dnc_hit(to: str, dnc: Iterable[str]) -> bool:
    """True when the address, or its corporate domain ("@acme.com" entries), is on the do-not-contact list."""
    to = str(to or "").strip().lower()
    dom = to.rpartition("@")[2]
    listed = dnc if isinstance(dnc, (set, frozenset)) else set(dnc)
    if to in listed or (bool(dom) and f"@{dom}" in listed):
        return True
    norm = normalize_counterparty(to)
    return norm.endswith("@gmail.com") and any(normalize_counterparty(e) == norm for e in listed if e.endswith(("gmail.com", "googlemail.com")))


def load_dnc() -> set[str]:
    raw = read_json(DNC_PATH, [])
    return {str(x).strip().lower() for x in (raw if isinstance(raw, list) else raw.get("emails", []))}


def backoff_until(st: dict[str, Any], address: str, now: datetime) -> datetime | None:
    """A full mailbox (5.2.2): nothing goes to it before this moment (7 days), and it never counts toward a bounce pause."""
    until = parse_iso((st.get("backoff") or {}).get(str(address or "").strip().lower()))
    return until if until and until > now.astimezone(timezone.utc) else None


def suppression_reason(address: str, now: datetime | None = None) -> str | None:
    """Why this address may not get anything RIGHT NOW, read fresh from disk (the one ledger all five mailboxes, the reply engine and Google Voice write):
    the do-not-contact list (state and the hand-kept file), a hard bounce, or a full-mailbox backoff."""
    to = str(address or "").strip().lower()
    disk = load_state()
    if dnc_hit(to, {str(e).strip().lower() for e in disk.get("do_not_contact") or []} | load_dnc()):
        return "on the do-not-contact list"
    if to in {str(e).strip().lower() for e in (disk.get("bounced") or {})}:
        return "that address already bounced"
    if backoff_until(disk, to, now or datetime.now(timezone.utc)):
        return "their mailbox is full: backing off"
    return None


def property_fields(item: dict[str, Any]) -> dict[str, Any]:
    """The identity fields a send record keeps, so every later reader (replies, bounces, telemetry) names the same house. Partner notes have no house."""
    if item.get("track") == "partner":
        return {}
    out = {k: item.get(k) for k in ("county", "county_fips", "zip", "city", "parcel_id", "geoid") if item.get(k)}
    canonical = item.get("canonical_property_id") if item.get("kind") in followups.STAGES else tm.canonical_property_id(item, normalize_street)
    if canonical:
        out["canonical_property_id"] = canonical
    return out


def property_key(rec: dict[str, Any]) -> str:
    """The key a one-per-house rule uses: the canonical identity when the record has one, else the street (records before 2026-12-02)."""
    return str(rec.get("canonical_property_id") or "") or normalize_street(rec.get("street"))


def log_sends(log_path: Path = LOG_PATH) -> list[dict[str, Any]]:
    raw = read_json(log_path, {})
    return list(raw.get("sends") or []) if isinstance(raw, dict) else []


def _is_sent_status(status: str) -> bool:
    return status in ("sent", "sent_by_other", "ambiguous")          # an unconfirmed send counts as sent for every cap and duplicate rule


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


WARM_WAVES = {"warm", "reply", "thread", "live", "followup", "warm_followup"}
UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT = followups.UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT
WARM_FOLLOWUP_CAP_PER_ACCOUNT = int(os.environ.get("WARM_FOLLOWUP_CAP_PER_ACCOUNT") or 8)
WARM_FOLLOWUP_MIN_HOURS = 48
WARM_FOLLOWUP_MAX_HOURS = 72
WARM_FOLLOWUP_MAX_BUMPS = 3


def is_warm(rec: dict[str, Any]) -> bool:
    """A reply or a live negotiation, never a cold first touch: a "Re:" / "Fwd:" subject, a warm wave / kind tag, or a `warm` flag.
    Warm sends never use a cold slot against DAILY_CAP, so live deals can't starve cold outreach (and the reverse)."""
    if rec.get("kind") in followups.STAGES:                     # an unanswered cold thread stays cold through its last follow-up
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
        if r["_ts"] >= since and (_is_sent_status(status) or status.startswith("bounced")) and not is_warm(r) and r.get("kind") not in followups.STAGES:
            if (track is None or (track == "partner") == is_partner(r)) and (account is None or rec_account(r) == account):
                n += 1
    return n


def mailbox_sends_24h(st: dict[str, Any], now: datetime, account: str, hours: float = 24.0, log_path: Path = LOG_PATH) -> int:
    """v5.6: EVERY external e-mail this mailbox sent in the rolling window, whatever path sent it: cold first touches, Touch-2,
    priority-desk replies, metro buyer pitches, offer letters, AI / scheduled replies. One ledger per mailbox (state + the log;
    unconfirmed sends count), so no path can take the mailbox past account_cap (Dec 8: the primary sent 37 against 28)."""
    since = now.astimezone(timezone.utc) - timedelta(hours=hours)
    own = {a.user.lower() for a in load_accounts() if a.user}
    n = 0
    for r in all_sends(st, log_path):
        status = str(r.get("status") or "")
        if (r["_ts"] >= since and rec_account(r) == account and str(r.get("to") or "").lower() not in own
                and (_is_sent_status(status) or status.startswith("bounced") or status == "sending")):
            n += 1
    return n


def daily_cap_block(account: Account, st: dict[str, Any], now: datetime, *, gmail_external: int = 0, thread_reply: bool = False) -> str:
    """"" when this mailbox may send one more external e-mail now; else why not. `gmail_external` = the external messages its Gmail
    Sent shows for the last 24 h (the operator's own hand-sent mail is in the same Gmail budget). v8.1: `thread_reply` (an answer to someone
    who wrote to this mailbox, in their thread) is outside PRIMARY_DESK_CAP: a reply must leave from the thread's own mailbox, and an
    unanswered agent costs more than one primary send; the mailbox's own 24-hour cap still holds."""
    used = max(mailbox_sends_24h(st, now, account.id), int(gmail_external or 0))
    cap = account_cap(account, st, now, desk_cap=False) if thread_reply else account_cap(account, st, now)
    return f"{account.id} 24-hour cap reached ({used}/{cap} sends of every kind)" if used >= cap else ""


def known_recipients(st: dict[str, Any], queue: list[dict[str, Any]], log_path: Path = LOG_PATH) -> dict[str, dict[str, Any]]:
    """address -> {"subject", "street", "ts"} of everyone we ever sent a national deal e-mail to (the reply poller's address book)."""
    book: dict[str, dict[str, Any]] = {}
    for r in all_sends(st, log_path):
        to = (r.get("to") or "").lower()
        if to and (_is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced")):
            book[to] = {"subject": r.get("subject") or "", "street": r.get("street") or street_of_subject(r.get("subject")),
                        "ts": r.get("timestamp") or r.get("ts") or "", "track": "partner" if is_partner(r) else "deal",
                        **{k: r[k] for k in ("state", "zip", "city", "county", "county_fips", "canonical_property_id") if r.get(k)}}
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
    Slots are discovered from the environment (POOL_SMTP_<n>_USER, positive numeric slots, in numeric order: 2 before 10). A slot that isn't
    filled in yet is skipped, so the daemon runs cleanly with one mailbox. Never two entries for one address."""
    from core.config import load_dotenv
    load_dotenv()
    user, password = mail.primary_credentials()
    out = [Account("primary", user, password, True)]
    seen = {user.lower()}
    from engine import mailbox_pool
    slots = mailbox_pool.slots(os.environ)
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


def mailbox_display(account: Account) -> str:
    """Unique human-readable identifier for digests and status tables (never collapses local-part aliases)."""
    return f"{account.id} ({account.user})"


def _kw(account: Account | None) -> dict[str, Any]:
    """The primary mailbox is the default everywhere, so only a pool mailbox is passed explicitly."""
    return {} if account is None or account.primary else {"account": account}


def pool_sender(now: datetime | None = None) -> Account | None:
    """v8.2.2: a pool mailbox (never the primary) for an automated e-mail that has no thread of its own, e.g. a buyer packet: the healthy
    one that sent the least in 24 h. None = no pool mailbox can send now (the message waits; it never falls back to the primary)."""
    now = now or datetime.now(timezone.utc)
    try:
        st = load_state()
        pool = [a for a in load_accounts() if not a.primary and not pause_active(st, now, a.id)]
    except Exception:  # noqa: BLE001
        return None
    if not pool:
        return None
    def sent(a: Account) -> int:
        try:
            return mailbox_sends_24h(st, now, a.id)
        except Exception:  # noqa: BLE001
            return 0
    return min(pool, key=lambda a: (sent(a), a.id))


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


def is_workspace(account: Account) -> bool:
    domain = str(account.user).rpartition("@")[2].strip().lower()
    return domain in WORKSPACE_DOMAINS or bool(domain and domain not in FREE_MAIL)


def sending_day(st: dict[str, Any], account: Account, now: datetime) -> int:
    """1 on the mailbox's first day with a send; it grows by one for each later day that had a send."""
    today = now.astimezone(ET).date()
    days = set()
    for rec in st.get("sends") or []:
        ts = parse_iso(rec.get("timestamp"))
        if ts and rec_account(rec) == account.id and str(rec.get("status")) != "sending":
            days.add(ts.astimezone(ET).date())
    return len({d for d in days if d < today}) + 1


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


FRAGILE_PAUSE_RATE = 0.05                                # v6.1 item 5: ABOVE this 7-day hard-bounce rate a mailbox sends no cold mail at all


def bounce_rate_7d(st: dict[str, Any], account: Account, now: datetime) -> float | None:
    week = len(own_sends(st, now, 24 * 7, account.id))
    return None if week < HEALTH_MIN_SENDS else hard_bounces_in(st, now, 24 * 7, account.id) / week


def fragile_paused(st: dict[str, Any], account: Account, now: datetime) -> str:
    """v6.1 item 5 (maharshkhatrirealestate at 11.1%): above 5% hard bounces in 7 days (5+ sends) a mailbox sends no cold mail until the rate
    falls back; its share goes to the healthy mailboxes (they are picked by how far each is behind its own cap). Replies in its own threads
    still go. -> the reason, or ""."""
    rate = bounce_rate_7d(st, account, now)
    return f"{rate:.1%} hard bounces in 7 days (over {FRAGILE_PAUSE_RATE:.0%}): cold mail paused" if rate is not None and rate > FRAGILE_PAUSE_RATE else ""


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


# v8.1 (2026-12-16): the primary Gmail (the operator's own inbox) sent a duplicate offer letter at 2:07 PM ET while the
# operator was typing in it. The operator: "STOP sending from primary ... route 100% of remaining emails through pool1-pool10". The desk's
# automated cap on the primary is PRIMARY_DESK_CAP (env, default 0): cold mail, buyer pitches, offer letters and automated replies all leave
# from the pool. The operator's own Gmail typing is unaffected. Set PRIMARY_DESK_CAP=28 (or "off") to restore the old cap.
def _primary_desk_cap() -> int | None:
    raw = str(os.environ.get("PRIMARY_DESK_CAP", "0")).strip().lower()
    if raw in ("off", "none", ""):
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


PRIMARY_DESK_CAP: int | None = _primary_desk_cap()

# v8.1: cold seller e-mail only where buyers are ready (>= 15 verified buyers): the operator's hard whitelist. Other metros keep their
# queued items (held, not dropped) until they are added here. Env COLD_METRO_WHITELIST="Columbus,Detroit,..." ("off" = every metro).
def _cold_whitelist() -> tuple[str, ...]:
    raw = str(os.environ.get("COLD_METRO_WHITELIST", "Columbus,Detroit,Memphis,Birmingham")).strip()
    if raw.lower() in ("off", "none", "all", ""):
        return ()
    return tuple(x.strip().casefold() for x in raw.split(",") if x.strip())


COLD_METRO_WHITELIST: tuple[str, ...] = _cold_whitelist()


def cold_metro_block(item: dict[str, Any]) -> str:
    """"" when a cold seller e-mail about this house may go; else why it waits (the metro isn't on the cold whitelist)."""
    if not COLD_METRO_WHITELIST:
        return ""
    try:
        from engine import buyer_targets
        label = buyer_targets.market_label(str(item.get("zip") or "")[:5] or None, item.get("city") or item.get("market"),
                                           item.get("state"))
    except Exception:                                                 # noqa: BLE001 - can't place it = not on the whitelist
        label = ""
    if label and label.casefold() in COLD_METRO_WHITELIST:
        return ""
    return (f"cold seller e-mail is limited to the buyer-ready metros ({', '.join(m.title() for m in COLD_METRO_WHITELIST)}); "
            f"{label or 'this area'} waits")


def account_cap(account: Account, st: dict[str, Any], now: datetime, *, desk_cap: bool = True) -> int:
    """Cold sends per rolling 24 h: warmed Gmail accounts (primary + pool >=14d) reach 28/day; Workspace accounts run 24/day
    under 10 days old and auto-ramp to 26/day at age >=10d. Any single mailbox with a 7-day hard bounce drops to 15/day
    (with fragile_cap still throttling further if rate >2.5%) without slowing the other mailboxes."""
    if is_workspace(account):
        age = max(account_day(st, account, now), sending_day(st, account, now))
        env_cap = os.environ.get(f"{account.id.upper()}_DAILY_CAP") or os.environ.get("WORKSPACE_DAILY_CAP")
        if env_cap:
            from engine.mailbox_pool import warmup
            base = warmup(age, account.id)
        else:
            base = 12 if age <= 3 else (24 if age < 10 else 26)
    elif account.primary:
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
        if hard_bounces_in(st, now, 24 * 7, account.id) >= 1:
            base = min(base, 15)                        # per-mailbox safety brake on any hard bounce; leaves other 10 unaffected
    if account.primary and PRIMARY_DESK_CAP is not None and desk_cap:
        base = min(base, PRIMARY_DESK_CAP)
    if account.primary:
        from engine import send_lockdown                     # v8.2.2: nothing automated leaves from the primary, thread replies included
        if send_lockdown.primary_lock():
            return 0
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
    subject_mids: list[tuple[str, str]] = field(default_factory=list)      # (normalized subject, Message-ID) of EVERY message
    external_24h: list[tuple[str, str]] = field(default_factory=list)      # (Message-ID, raw subject) of external sends in last 24h


def imap_connect(account: Account | None = None, *, retries: int = 1) -> tuple[imaplib.IMAP4_SSL, str]:
    from core.config import load_dotenv
    load_dotenv()
    user, password = (account.user, account.password) if account else mail.primary_credentials()
    if not user or not password:
        raise RuntimeError("SMTP_USER / SMTP_APP_PASSWORD are not set in .env")
    last_exc: Exception | None = None
    for attempt in range(max(1, retries + 1)):
        conn = None
        try:
            conn = imaplib.IMAP4_SSL("imap.gmail.com", 993, ssl_context=mail.ssl_context(), timeout=30)
            conn.login(user, password)
            conn.sock.settimeout(30)
            return conn, user
        except (TimeoutError, OSError, imaplib.IMAP4.abort, ssl.SSLError) as exc:
            last_exc = exc
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.logout()
            if attempt < retries:
                time.sleep(0.5)
                continue
            raise
    assert last_exc is not None
    raise last_exc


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


def _fetch_headers(conn: imaplib.IMAP4_SSL, ids: list[bytes], fields: str, uid: bool = False, *, strict: bool = False) -> list[tuple[bytes, email.message.Message]]:
    out: list[tuple[bytes, email.message.Message]] = []
    for i in range(0, len(ids), 100):
        chunk = b",".join(ids[i:i + 100]).decode()
        typ, data = (conn.uid("fetch", chunk, f"(UID BODY.PEEK[HEADER.FIELDS ({fields})])") if uid
                     else conn.fetch(chunk, f"({'UID ' if strict else ''}BODY.PEEK[HEADER.FIELDS ({fields})])"))
        if typ != "OK":
            if strict:
                raise OSError("incomplete IMAP header fetch")
            continue
        for part in data or []:
            if isinstance(part, tuple) and len(part) >= 2:
                meta = part[0].decode("utf-8", "replace") if isinstance(part[0], bytes) else str(part[0])
                m = re.search(r"UID (\d+)", meta)
                out.append((m.group(1).encode() if m else b"", _header_message(part[1])))
    if strict and len(out) != len(ids):
        raise OSError("incomplete IMAP header fetch")
    return out


def _sent_disk_cache_path() -> Path:
    return STATE_DIR / "sent_mailbox_cache.json"


_SENT_CACHE_THREAD_LOCK = threading.Lock()


@contextlib.contextmanager
def _sent_cache_lock() -> Iterator[None]:
    """Serialize concurrent thread and process writers to sent_mailbox_cache.json (prevents lost mailbox cursors)."""
    lock_path = _sent_disk_cache_path().with_suffix(".lock")
    with _SENT_CACHE_THREAD_LOCK:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                with contextlib.suppress(Exception):
                    fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()


def _recompute_external_24h(idx: SentIndex, account_id: str, now: datetime) -> None:
    """Recompute rolling 24h external counters strictly from idx.messages so multi-day incremental caches never drift."""
    day_ago = now.astimezone(timezone.utc) - timedelta(hours=24)
    me = _own_address(account_id)
    ext: list[tuple[str, str]] = []
    for entry in idx.messages:
        if not entry or entry[0] is None:
            continue
        when_u = entry[0].astimezone(timezone.utc)
        addrs = entry[1]
        subj = str(entry[2] or "")
        mid = str(entry[3] if len(entry) > 3 else "")
        if when_u >= day_ago and counts_external(addrs, subj, me):
            ext.append((mid, subj))
    idx.external_24h = ext
    idx.count_24h_external = len(ext)


def _save_sent_cache(account_id: str, idx: SentIndex, now: datetime, *, uidvalidity: str = "", last_uid: int = 0,
                     days: int = 45) -> None:
    try:
        path = _sent_disk_cache_path()
        if not path.parent.exists():
            return
        now_u = now.astimezone(timezone.utc)
        cutoff = now_u - timedelta(days=max(int(days), 14))
        recent_msgs = []
        for entry in idx.messages:
            when = entry[0]
            if when >= cutoff:
                recent_msgs.append([when.isoformat(), sorted(entry[1]), str(entry[2] or ""), str(entry[3] if len(entry) > 3 else ""), list(entry[4]) if len(entry) > 4 else []])
        with _sent_cache_lock():
            doc = read_json(path, {}) or {}
            if not isinstance(doc, dict):
                doc = {}
            doc[account_id] = {
                "saved_at": utc_iso(now),
                "window_days": int(days),
                "to": sorted(idx.to),
                "subjects": list(idx.subjects[-500:]),
                "subject_mids": [list(p) for p in idx.subject_mids[-500:]],
                "ids": sorted(list(idx.ids)[-500:]),
                "latest": idx.latest.astimezone(timezone.utc).isoformat() if idx.latest else None,
                "external_24h": [list(p) for p in idx.external_24h],
                "messages": recent_msgs,
                "uidvalidity": str(uidvalidity or ""),
                "last_uid": int(last_uid or 0),
            }
            atomic_write_json(path, doc)
    except Exception:  # noqa: BLE001
        pass


def _own_address(account_id: str) -> str:
    """This mailbox's own address (lower case), "" when unknown: mail to it is a note to ourselves, never an external send."""
    try:
        return next((a.user.lower() for a in load_accounts() if a.id == account_id and a.user), "")
    except Exception:  # noqa: BLE001 - no accounts configured: nothing is excluded
        return ""


_ALERT_SUBJECT = re.compile(r"^\s*(?:re:\s*|fwd?:\s*)*\[[A-Z0-9][A-Z0-9 _-]{1,40}\]")


def _internal_addresses() -> set[str]:
    """v7.2: every address that is us: the 11 mailboxes, the alert inbox and OPS_MAIL_TO."""
    out: set[str] = set()
    try:
        out |= {a.user.lower() for a in load_accounts() if a.user}
    except Exception:  # noqa: BLE001
        pass
    for name in ("OPS_MAIL_TO", "OPERATOR_ALERT_EMAIL"):
        out |= {x.strip().lower() for x in (os.environ.get(name) or "").split(",") if "@" in x}
    return out


def counts_external(addrs: Any, subject: str, me: str) -> bool:
    """v7.2 (Dec 11: primary showed 51 / 28): a message counts against a mailbox's cold cap only when it went to someone who isn't us. Mail
    to ourselves, to another of our mailboxes or to the alert inbox, and the desk's own tagged alerts ("[UNANSWERED] ...", "[CALL-NOW] ...")
    are internal: they never cost a cold slot or sender reputation."""
    internal = _internal_addresses() | ({me} if me else set())
    outside = [a for a in addrs if a and a.lower() not in internal]
    if not outside:
        return False
    return not _ALERT_SUBJECT.match(str(subject or ""))


def _load_sent_cache(account_id: str, now: datetime, *, st: dict[str, Any] | None = None, max_age_hours: float = 12.0) -> SentIndex | None:
    try:
        doc = read_json(_sent_disk_cache_path(), None)
        entry = (doc or {}).get(account_id) if isinstance(doc, dict) else None
        if not isinstance(entry, dict):
            return None
        saved_at = parse_iso(entry.get("saved_at"))
        if saved_at is None or (now.astimezone(timezone.utc) - saved_at.astimezone(timezone.utc)).total_seconds() > max_age_hours * 3600.0:
            return None
        idx = SentIndex(
            to=set(entry.get("to") or ()),
            subjects=list(entry.get("subjects") or ()),
            subject_mids=[tuple(p) for p in (entry.get("subject_mids") or ()) if isinstance(p, list) and len(p) == 2],
            ids=set(entry.get("ids") or ()),
            latest=parse_iso(entry.get("latest")),
            external_24h=[tuple(p) for p in (entry.get("external_24h") or ()) if isinstance(p, list) and len(p) == 2],
        )
        day_ago = now.astimezone(timezone.utc) - timedelta(hours=24)
        me = _own_address(account_id)
        for row in entry.get("messages") or ():
            if not isinstance(row, list) or len(row) < 3:
                continue
            when = parse_iso(row[0])
            if when is not None:
                when_u = when.astimezone(timezone.utc)
                addrs = frozenset(str(a).lower() for a in (row[1] or ()))
                idx.messages.append((when_u, addrs, str(row[2] or ""), str(row[3] if len(row) > 3 else ""), tuple(row[4]) if len(row) > 4 else ()))
                # 2026-12-10: the live read counts only mail to someone else; the cache counted every message, so the primary's
                # 100+ self-mailed digests and alerts made it look full (no cold send) whenever its Sent folder was read from cache
                if when_u >= day_ago and counts_external(addrs, str(row[2] or ""), me):
                    idx.count_24h_external += 1
        _recompute_external_24h(idx, account_id, now)
        # Merge any local state sends since the cache was saved
        for r in (st.get("sends") if isinstance(st, dict) else ()) or ():
            if rec_account(r) != account_id or not _is_sent_status(str(r.get("status") or "")):
                continue
            ts = parse_iso(r.get("timestamp"))
            to_a = first_address(r.get("to"))
            if to_a:
                idx.to.add(to_a)
            if ts is not None and ts.astimezone(timezone.utc) > saved_at.astimezone(timezone.utc):
                ts_u = ts.astimezone(timezone.utc)
                subj = str(r.get("subject") or "")
                mid = str(r.get("message_id") or "")
                idx.messages.append((ts_u, frozenset({to_a} if to_a else ()), subj, mid))
                idx.subjects.append(normalize_street(subj))
                if mid:
                    idx.ids.add(mid)
                if idx.latest is None or ts_u > idx.latest:
                    idx.latest = ts_u
                if ts_u >= day_ago and to_a:
                    idx.count_24h_external += 1
                    idx.external_24h.append((mid, subj))
        return idx
    except Exception:  # noqa: BLE001
        return None


def _sent_uidvalidity(conn: imaplib.IMAP4_SSL) -> str:
    """The selected folder's UIDVALIDITY ("" when the server will not say): a change means every cached UID is meaningless."""
    try:
        value = conn.response("UIDVALIDITY")[1]
        return str(value[0].decode() if isinstance(value[0], bytes) else value[0]) if value else ""
    except Exception:                                           # noqa: BLE001 - an unknown UIDVALIDITY only costs a full read later
        return ""


def _uid_int(value: Any) -> int:
    """A UID from imaplib arrives as bytes; str(b"4").isdigit() is False, so decode before trusting it (v8.3.7)."""
    try:
        return int(value.decode() if isinstance(value, (bytes, bytearray)) else value)
    except (TypeError, ValueError, AttributeError):
        return 0


def _absorb_sent_header(idx: SentIndex, msg: email.message.Message, user: str, now: datetime) -> None:
    """Add one Sent header to the index exactly as the full read always has (idempotent by Message-ID)."""
    mid = str(msg.get("Message-ID") or "").strip()
    if mid and mid in idx.ids:
        return
    try:
        when = email.utils.parsedate_to_datetime(str(msg.get("Date") or ""))
        when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        when = None
    day_ago = now.astimezone(timezone.utc) - timedelta(hours=24)
    raw_to = [str(msg.get(h)) for h in ("To", "Cc", "Bcc") if msg.get(h)]
    addrs = {a.lower() for _n, a in email.utils.getaddresses(raw_to) if a}
    idx.to |= addrs
    subject = normalize_street(str(msg.get("Subject") or ""))
    idx.subjects.append(subject)
    idx.subject_mids.append((subject, mid))
    if when is not None:
        lineage = tuple(re.findall(r"<[^>]+>", f"{msg.get('In-Reply-To') or ''} {msg.get('References') or ''}"))
        idx.messages.append((when.astimezone(timezone.utc), frozenset(addrs), str(msg.get("Subject") or ""), mid, lineage))
    if mid:
        idx.ids.add(mid)
    if when and any(a != user.lower() for a in addrs):
        if idx.latest is None or when > idx.latest:
            idx.latest = when
        if when >= day_ago and counts_external(addrs, str(msg.get("Subject") or ""), user.lower()):
            idx.count_24h_external += 1
            idx.external_24h.append((mid, str(msg.get("Subject") or "")))


def _incremental_sent_index(now: datetime, account: Account | None, days: int) -> SentIndex | None:
    """Read only Sent headers newer than the saved cursor. None means "no usable cursor": the caller does the full read.

    Preserves every guarantee of the full read: window_days must cover `days`, a UIDVALIDITY change discards the cursor,
    missing fetched headers or any corrupt/stale cache forces a full read, and rolling 24h external counts are recomputed
    from idx.messages against `now`. Concurrent writers serialize on `_sent_cache_lock()`.
    """
    if not SENT_INCREMENTAL_SYNC or days < 30:
        return None
    acct_id = account.id if account is not None else "primary"
    try:
        doc = read_json(_sent_disk_cache_path(), {}) or {}
        entry = doc.get(acct_id) if isinstance(doc, dict) else None
    except Exception:                                           # noqa: BLE001 - an unreadable cache means a full read
        return None
    if not isinstance(entry, dict) or not entry.get("uidvalidity") or not int(entry.get("last_uid") or 0):
        return None
    if int(entry.get("window_days") or 0) and int(entry.get("window_days") or 0) < int(days):
        return None                                             # cached window is narrower than requested
    try:
        saved = parse_iso(entry.get("saved_at"))
        if saved is not None and (now.astimezone(timezone.utc) - saved.astimezone(timezone.utc)).total_seconds() > SENT_SYNC_MAX_AGE_HOURS * 3600:
            return None                                         # bounded recovery: one full read a week keeps the window honest
        idx = _load_sent_cache(acct_id, now, max_age_hours=SENT_SYNC_MAX_AGE_HOURS)
    except Exception:                                           # noqa: BLE001 - a corrupt/incompatible cache means a full read
        return None
    if idx is None:
        return None
    conn, user = imap_connect(account) if account else imap_connect()
    try:
        typ, _ = conn.select(f'"{_sent_folder(conn)}"', readonly=True)
        if typ != "OK":
            return None
        validity = _sent_uidvalidity(conn)
        if not validity or validity != str(entry.get("uidvalidity")):
            return None                                         # UIDVALIDITY changed: no cached UID can be trusted
        last_uid = int(entry.get("last_uid") or 0)
        typ, data = conn.uid("SEARCH", None, "UID", f"{last_uid + 1}:*")   # UID SEARCH is standard IMAP, Gmail or not
        if typ != "OK":
            return None
        ids = [u for u in (data[0].split() if data and data[0] else []) if _uid_int(u) > last_uid]
        cutoff = now.astimezone(timezone.utc) - timedelta(days=days)
        if not ids:
            idx.messages = [row for row in idx.messages if not row or row[0] >= cutoff]
            _recompute_external_24h(idx, acct_id, now)
            _save_sent_cache(acct_id, idx, now, uidvalidity=validity, last_uid=last_uid, days=days)
            return idx
        highest = last_uid
        fetched = 0
        for uid, msg in _fetch_headers(conn, ids, "TO CC BCC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES", uid=True, strict=True):
            fetched += 1
            _absorb_sent_header(idx, msg, user, now)
            if _uid_int(uid):
                highest = max(highest, _uid_int(uid))
        if fetched == 0:
            return None                                         # server listed new UIDs but returned zero headers: full read
        idx.messages = [row for row in idx.messages if not row or row[0] >= cutoff]
        _recompute_external_24h(idx, acct_id, now)
        _save_sent_cache(acct_id, idx, now, uidvalidity=validity, last_uid=highest, days=days)
        return idx
    finally:
        with contextlib.suppress(Exception):
            conn.logout()


def read_sent_index(days: int = 45, now: datetime | None = None, account: Account | None = None) -> SentIndex:
    """Gmail Sent, headers only, BODY.PEEK, read-only: everyone and every subject we already wrote, and when we last sent."""
    now = now or datetime.now(timezone.utc)
    acct_id = account.id if account is not None else "primary"
    if days >= 30:
        try:
            incremental = _incremental_sent_index(now, account, days)
        except (TimeoutError, OSError, imaplib.IMAP4.abort, ssl.SSLError):
            incremental = None                                  # the incremental read failed: the full read below is the recovery
        if incremental is not None:
            return incremental
    last_exc: Exception | None = None
    for attempt in range(2):
        idx = SentIndex()
        conn, user = imap_connect(account) if account else imap_connect()
        try:
            typ, _ = conn.select(f'"{_sent_folder(conn)}"', readonly=True)
            if typ != "OK":
                raise RuntimeError("could not open the Gmail Sent folder")
            since = (now - timedelta(days=days)).strftime("%d-%b-%Y")
            from engine.auto_negotiator import gmail_imap, imap_scoped_search
            gmail = gmail_imap(conn)
            typ, data = imap_scoped_search(conn, days, since, uid=gmail, tail=gmail, force_tail=bool(attempt))
            if typ != "OK":
                raise OSError("IMAP Sent search failed")
            ids = data[0].split() if data and data[0] else []
            validity = _sent_uidvalidity(conn)
            highest = 0
            for uid, msg in _fetch_headers(conn, ids, "TO CC BCC SUBJECT DATE MESSAGE-ID IN-REPLY-TO REFERENCES", uid=gmail, strict=True):
                _absorb_sent_header(idx, msg, user, now)
                if _uid_int(uid):
                    highest = max(highest, _uid_int(uid))
            if days >= 30:
                _save_sent_cache(acct_id, idx, now, uidvalidity=validity, last_uid=highest, days=days)
            return idx
        except (TimeoutError, OSError, imaplib.IMAP4.abort, ssl.SSLError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.5)
                continue
            raise
        finally:
            with contextlib.suppress(Exception):
                conn.logout()
    assert last_exc is not None
    raise last_exc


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
                  account: Account | None = None, references: str | None = None, attachments: list[str] | None = None) -> tuple[Any, str]:
    from email.message import EmailMessage
    user = account.user if account else mail.primary_credentials()[0]      # no Reply-To: every mailbox gets its own replies
    if hc.MAILBOX_SIGNATURES and user and not str(subject or "").lstrip().startswith("["):
        body = hc.apply_mailbox_signature(body, user, hc.operator(), cold=cold)
    msg = EmailMessage()
    msg["From"] = mail.sender_address(user)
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
    return mail.attach_files(msg, attachments or []), mid


class DispatchBlocked(RuntimeError):
    """The last check before DATA refused this message (stop request, bounce, writer lock): nothing was submitted."""


_PRE_DISPATCH = threading.local()
ACTIVE_WRITER: "WriterLock | None" = None                    # set by the daemon / --once: every send re-verifies it still owns the queue


@contextlib.contextmanager
def dispatch_guard(recipient: str, now: datetime | None = None):
    """Check suppression (read fresh from disk) and the writer lock now, and again inside `send_smtp` after the login, right before the message goes."""
    def check() -> None:
        if recipient:
            why = suppression_reason(recipient, now)
            if why:
                raise DispatchBlocked(why)
        if ACTIVE_WRITER is not None and not ACTIVE_WRITER.verify():
            raise DispatchBlocked("this process no longer holds the writer lock")
    check()
    _PRE_DISPATCH.check = check
    try:
        yield
    finally:
        _PRE_DISPATCH.check = None


# v6.2 step 4 (journal: "State 'final-sigterm' timed out. Killing."): SIGTERM sets STOP. With no SMTP in flight the daemon leaves at once; with one in
# flight it finishes (the outbox row is settled by the caller) and the loop leaves at its next checkpoint. Every loop sleep is STOP.wait.
STOP = threading.Event()
_IN_FLIGHT = threading.local()


def stopping() -> bool:
    return STOP.is_set()


def in_flight() -> bool:
    return bool(getattr(_IN_FLIGHT, "n", 0))


@contextlib.contextmanager
def _sending():
    """v6.2 step 4: counts the SMTP send in flight, so a SIGTERM lets it settle before the daemon exits."""
    _IN_FLIGHT.n = getattr(_IN_FLIGHT, "n", 0) + 1
    try:
        yield
    finally:
        _IN_FLIGHT.n -= 1


def send_smtp(msg: Any, account: Account | None = None) -> None:
    """One message. A failure while connecting or signing in is marked `smtp_phase = "connect"` (nothing was submitted). After Gmail accepted the message,
    a problem while saying goodbye is not a failure."""
    with _sending():
        from core.config import load_dotenv
        from engine import channel
        channel.refuse_voice_relay(msg)                            # v5.8: texts go through Telnyx only, never a Google Voice relay
        load_dotenv()
        from engine import outbound_authorization, send_lockdown   # v8.3.2: one final authorization gate at the transport
        operator = send_lockdown.operator_active()
        primary = account is None or bool(getattr(account, "primary", False))
        purpose = "notice" if operator else "email"
        decision = outbound_authorization.authorize_email(
            msg, primary=primary, purpose=purpose, operator=operator)
        if not decision.allowed:
            exc = DispatchBlocked(decision.reason)
            exc.smtp_phase = "connect"                             # type: ignore[attr-defined]
            raise exc
        user, password = (account.user, account.password) if account else mail.primary_credentials()
        smtp = None
        try:
            try:
                smtp = smtplib.SMTP_SSL("smtp.gmail.com", 465, context=mail.ssl_context(), timeout=60)
                smtp.login(user, password)
            except Exception as exc:
                with contextlib.suppress(Exception):
                    exc.smtp_phase = "connect"                     # type: ignore[attr-defined]
                raise
            check = getattr(_PRE_DISPATCH, "check", None)
            if check:
                check()
            # Sign-in can take long enough for a STOP to arrive. Re-run the same final authorization at the provider
            # boundary; a decision made before login is not evidence that the recipient may still be contacted.
            decision = outbound_authorization.authorize_email(
                msg, primary=primary, purpose=purpose, operator=operator)
            if not decision.allowed:
                exc = DispatchBlocked(decision.reason)
                exc.smtp_phase = "connect"                         # type: ignore[attr-defined]
                raise exc
            smtp.send_message(msg)
        finally:
            if smtp is not None:
                try:
                    smtp.quit()
                except Exception:                                   # noqa: BLE001 - the message's fate was decided before QUIT
                    with contextlib.suppress(Exception):
                        smtp.close()


def classify_send_failure(exc: BaseException) -> str:
    """"failed" = Gmail certainly did not take the message (never connected, refused the sign-in, answered with an error code). Anything else is
    "ambiguous": the line dropped or timed out while the message was going out, and it may well be in Sent."""
    if getattr(exc, "smtp_phase", None) == "connect" or isinstance(exc, DispatchBlocked):
        return "failed"
    if isinstance(exc, (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPHeloError,
                        smtplib.SMTPNotSupportedError, socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError, UnicodeError)):
        return "failed"
    code = getattr(exc, "smtp_code", None)
    if isinstance(code, int) and 400 <= code < 600:            # an explicit refusal from the server (SMTPDataError, SMTPResponseException)
        return "failed"
    return "ambiguous"


# -- the outbox: the intent is on disk before SMTP, and doubt is settled against Gmail Sent --------------------------------------
UNRESOLVED = ("PENDING_SEND", "AMBIGUOUS_PENDING")
RECONCILE_BACKOFF = (60, 300, 900, 1800, 3600)        # seconds between looks at Sent
RECONCILE_MIN_CHECKS = 4                              # successful "not there" looks ...
RECONCILE_MIN_AGE = timedelta(hours=2)                # ... spread over at least this long before it counts as never sent
PENDING_STALE = timedelta(minutes=5)                  # a PENDING_SEND this old belongs to a process that died mid-send
UNREADABLE_ALERT_AFTER = timedelta(hours=6)
OUTBOX_KEEP = 300


def outbox_load() -> dict[str, Any]:
    data = read_json(OUTBOX_PATH, {"intents": []}) or {}
    data.setdefault("intents", [])
    return data


def _outbox_save(data: dict[str, Any]) -> None:
    done = [i for i in data["intents"] if i.get("status") not in UNRESOLVED]
    if len(done) > OUTBOX_KEEP:
        drop = {i["intent_id"] for i in done[:-OUTBOX_KEEP]}
        data["intents"] = [i for i in data["intents"] if i["intent_id"] not in drop]
    atomic_write_json(OUTBOX_PATH, data)


def outbox_unresolved(account: str | None = None) -> list[dict[str, Any]]:
    return [i for i in outbox_load()["intents"] if i.get("status") in UNRESOLVED and (account is None or i.get("mailbox") == account)]


def outbox_add(*, message_id: str, mailbox: str, recipient: str, kind: str, now: datetime, canonical_property_id: str | None = None,
               subject: str = "", item: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Persist PENDING_SEND before SMTP is touched. Raises DispatchBlocked when an unresolved intent already exists for this recipient from any mailbox, or
    about this house: two sends can never be in doubt at once, and a doubt is never "solved" by sending again from another mailbox."""
    with file_lock("outbox"):
        data = outbox_load()
        to = normalize_counterparty(recipient)
        follow = (extra or {}).get("followup")
        if follow:
            current = load_state()
            history = followups.FollowupHistory(current, data["intents"])
            issue = history.hold_reason(follow, now, followups.STAGES[follow["kind"]])
            if (status_for(follow) or {}).get("status") in ("pending", "under_contract", "sold", "dead", "off_market", "replied"):
                issue = "the listing is no longer eligible for an unanswered follow-up"
            if issue:
                raise DispatchBlocked(issue)
        for i in data["intents"]:
            if i.get("status") not in UNRESOLVED:
                continue
            if normalize_counterparty(i.get("recipient")) == to or (canonical_property_id and kind == "cold" and i.get("canonical_property_id") == canonical_property_id):
                raise DispatchBlocked("an earlier send to them or about this house is still unconfirmed")
        intent = {"intent_id": hashlib.sha1(f"{message_id}|{to}|{utc_iso(now)}".encode()).hexdigest()[:20], "rfc_message_id": message_id,
                  "mailbox": mailbox, "recipient": str(recipient).strip().lower(), "canonical_property_id": canonical_property_id, "subject": subject,
                  "item": item, "kind": kind, "status": "PENDING_SEND", "created_at_utc": utc_iso(now), "updated_at_utc": utc_iso(now), "checks": 0,
                  **(extra or {})}
        data["intents"].append(intent)
        _outbox_save(data)
    return intent


def outbox_update(intent_id: str, now: datetime | None = None, **changes: Any) -> dict[str, Any] | None:
    with file_lock("outbox"):
        data = outbox_load()
        for i in data["intents"]:
            if i.get("intent_id") == intent_id:
                i.update(changes, updated_at_utc=utc_iso(now))
                _outbox_save(data)
                return i
    return None


def outbox_by_message_id(message_id: str) -> dict[str, Any] | None:
    return next((i for i in outbox_load()["intents"] if i.get("rfc_message_id") == message_id), None)


def touch_account(account_id: str, **values: Any) -> None:
    """A small read-modify-write of one mailbox's entry in the state on disk (safe from any process)."""
    with file_lock("state"):
        disk = load_state()
        disk.setdefault("accounts", {}).setdefault(account_id, {}).update(values)
        atomic_write_json(STATE_PATH, disk)


def _append_log(entry: dict[str, Any], log_path: Path = LOG_PATH) -> None:
    with file_lock("log"):                                      # mail_hub.py / the reply engine append to this same file from other processes
        raw = read_json(log_path, {}) or {}
        if not isinstance(raw, dict):
            raw = {}
        sends = list(raw.get("sends") or [])
        if entry.get("message_id") and any(s.get("message_id") == entry["message_id"] for s in sends):
            return
        sends.append({**entry, "sent_order": len(sends)})
        raw["sends"] = sends
        atomic_write_json(log_path, raw)                        # atomically, other keys preserved


def _log_entry(rec: dict[str, Any]) -> dict[str, Any]:
    return {"timestamp": rec["timestamp"], "wave": "partner" if is_partner(rec) else "national", "to": rec["to"], "subject": rec["subject"], "status": "sent",
            "message_id": rec["message_id"], "account": rec_account(rec), **({k: rec[k] for k in ("kind", "touch2_of", "street", "state", "canonical_property_id") if rec.get(k)} if rec.get("kind") in followups.STAGES else {})}


def _mark_touch2(st: dict[str, Any], rec: dict[str, Any]) -> None:
    if rec.get("kind") != "touch2":                             # this listing is never bumped again
        return
    st.setdefault("touch2_sent", {})[property_key(rec) if rec.get("canonical_property_id") else rec.get("street_key") or normalize_street(rec.get("street"))] = rec["timestamp"]
    for orig in st["sends"]:
        if orig.get("message_id") == rec.get("touch2_of"):
            orig["touch2_sent_at"] = rec["timestamp"]


def _alert_self(subject: str, body: str) -> None:
    try:
        mail_self(subject[:150], body)
    except Exception as exc:                                    # noqa: BLE001 - the alert never changes the outcome
        log(f"alert mail failed ({type(exc).__name__}): {subject[:60]}", "warning")


def reconcile_outbox(now: datetime, st: dict[str, Any] | None = None, *, startup: bool = False, log_path: Path = LOG_PATH) -> int:
    """Settle unconfirmed sends by their exact Message-ID in the ORIGINAL mailbox's Gmail Sent. Found = CONFIRMED_SENT (recorded as any send). Not found
    after several looks spread over hours = CONFIRMED_FAILED. Sent unreadable = nothing changes. Nothing is ever re-sent from here, and never from
    another mailbox. `startup` (a new process): every PENDING_SEND belongs to a dead process. Returns how many were settled."""
    st = st if st is not None else load_state()
    known = {i.get("rfc_message_id") for i in outbox_load()["intents"]}
    for rec in st.get("sends") or []:                          # a "sending" row without an intent (written before the outbox existed)
        if rec.get("status") == "sending" and rec.get("message_id") not in known:
            try:
                outbox_add(message_id=rec["message_id"], mailbox=rec_account(rec), recipient=rec["to"], kind="cold", now=parse_iso(rec.get("timestamp")) or now,
                           canonical_property_id=None, subject=str(rec.get("subject") or ""), item=str(rec.get("item") or ""))
            except DispatchBlocked:
                pass
    settled = 0
    changed = False
    for intent in outbox_unresolved():
        created = parse_iso(intent.get("created_at_utc")) or now
        if intent["status"] == "PENDING_SEND":
            if not (startup and intent.get("kind") != "reply") and now.astimezone(timezone.utc) - created < PENDING_STALE:
                continue                                        # someone may still be inside SMTP with it
            outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING")
            for rec in st.get("sends") or []:
                if rec.get("message_id") == intent["rfc_message_id"] and rec.get("status") == "sending":
                    rec["status"] = "ambiguous"
                    changed = True
        due = parse_iso(intent.get("next_check_at"))
        if due and now.astimezone(timezone.utc) < due:
            continue
        acct = account_by_id(intent.get("mailbox"))
        rec = next((r for r in st.get("sends") or [] if r.get("message_id") == intent["rfc_message_id"]), None)
        found: bool | None = None
        error = "that mailbox is not configured"
        if acct is not None:
            try:
                found = sent_has_message_id(intent["rfc_message_id"], **_kw(acct))
            except Exception as exc:                            # noqa: BLE001 - "can't tell" is not "not sent"
                error = type(exc).__name__
        if found is None:
            if now.astimezone(timezone.utc) - created >= UNREADABLE_ALERT_AFTER and not intent.get("alerted"):
                push_notify.red("outbox-unreadable", "A send has been unconfirmed for hours and Gmail Sent cannot be read.", episode=intent["intent_id"])
                _alert_self(f"{WARN_TAG} unconfirmed send cannot be checked ({error})",
                            f"A message from mailbox {intent.get('mailbox')} on {intent.get('created_at_utc')} is still unconfirmed and its Sent folder could not "
                            "be read. Nothing is re-sent. Check the mailbox's sign-in.")
                outbox_update(intent["intent_id"], now, alerted=True)
            outbox_update(intent["intent_id"], now, last_error=error, next_check_at=utc_iso(now + timedelta(seconds=RECONCILE_BACKOFF[1])))
            continue
        if found:
            outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=utc_iso(now))
            settled += 1
            if rec is not None and rec.get("status") in ("sending", "ambiguous"):
                rec["status"] = "sent"
                _mark_touch2(st, rec)
                changed = True
                _append_log(_log_entry(rec), log_path)
                tm.record("send", event_ts=parse_iso(rec.get("timestamp")) or now, mailbox_id=rec_account(rec), channel="email", dedupe=f"send:{tm.mid_key(rec['message_id'])}",
                          **tm.fields_from_item({**rec, "id": rec.get("item")}, normalized_street=normalize_street(rec.get("street"))))
            elif intent.get("log_entry"):                       # a reply: record it as sent now
                _append_log(intent["log_entry"], log_path)
            if acct is not None:
                accept = intent.get("created_at_utc")
                state = acct_state(st, acct.id)
                if str(accept) > str(state.get("last_smtp_accept") or ""):
                    state["last_smtp_accept"] = accept
                    changed = True
            log(f"outbox: confirmed in Sent, {intent.get('kind')} from {intent.get('mailbox')}")
            continue
        checks = int(intent.get("checks") or 0) + 1
        if checks >= RECONCILE_MIN_CHECKS and now.astimezone(timezone.utc) - created >= RECONCILE_MIN_AGE:
            outbox_update(intent["intent_id"], now, status="CONFIRMED_FAILED", checks=checks, resolved_at_utc=utc_iso(now))
            settled += 1
            if rec is not None and rec.get("status") in ("sending", "ambiguous"):
                st["sends"].remove(rec)
                key = str(rec.get("item") or "")
                if key:
                    st.setdefault("attempts", {})[key] = int(st["attempts"].get(key) or 0) + 1
                changed = True
            log(f"outbox: not in Sent after {checks} checks, {intent.get('kind')} from {intent.get('mailbox')} did not go", "warning")
            if intent.get("kind") == "reply":
                _alert_self(f"{WARN_TAG} a reply did not go out ({intent.get('mailbox')})",
                            f"A reply to {intent.get('recipient')} ({intent.get('subject')}) from {intent.get('mailbox')} is not in Gmail Sent: it did not go. "
                            "Send it again by hand if it is still wanted.")
        else:
            wait = RECONCILE_BACKOFF[min(checks, len(RECONCILE_BACKOFF) - 1)]
            outbox_update(intent["intent_id"], now, checks=checks, next_check_at=utc_iso(now + timedelta(seconds=wait)), last_error=None)
    if changed:
        save_state(st)
    return settled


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
_OPT_OUT = re.compile(r"\bno more\b|rather I not e-?mail you again", re.I)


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
        problems.append("no opt-out line (CAN-SPAM)")
    return problems


_STREET_ADDR = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9'.-]+\s+){1,3}"
                         r"(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|Ct|Court|Pl|Place|Way|Ter|Terrace|Cir|Circle|Hwy|Pkwy)\b\.?")


def partner_copy_problems(body: str, company: str = "", cold: bool = True) -> list[str]:
    """Track 1 notes: lint, no property street address (the exact address waits for the non-circumvention agreement) and no
    assignment wording; a rounded price band is fine. A cold note also needs the CAN-SPAM footer and opt-out line; a reply in a
    live thread (cold=False) carries neither."""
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
    if cold and not _FOOTER_ADDRESS.search(body):
        problems.append("no postal address in the footer (CAN-SPAM)")
    if cold and not _OPT_OUT.search(body):
        problems.append("no opt-out line (CAN-SPAM)")
    return problems


# v8.2.17 (the operator, 2026-12-19: "Recipient-local 6 AM-10 PM outbound email scheduling within existing applicable restrictions"):
# COLD_WINDOW_MODE=recipient_local opens cold mail 6:00 AM-10:00 PM in the RECIPIENT's own time zone (state rule, else the item's own
# `timezone`; Indiana's Central cities), inside an Eastern envelope of 6:00 AM-10:00 PM, Monday-Saturday. Sunday stays closed, and every
# other restriction (caps, gaps, bounce brakes, state gate, verification, suppression) is unchanged. Unset = the old ET windows.
COLD_WINDOW_MODE = (os.environ.get("COLD_WINDOW_MODE") or "").strip().lower()
LOCAL_COLD_HOURS = ((6, 0), (22, 0))


def recipient_local() -> bool:
    return COLD_WINDOW_MODE == "recipient_local"


def recipient_zone(item: dict[str, Any]) -> Any:
    """The recipient's time zone: Indiana's Central cities, the item's own `timezone`, else the state rule, else Eastern."""
    st = (item.get("state") or "").upper()
    if st == "IN" and str(item.get("city") or "").strip().lower() in IN_CENTRAL_CITIES:
        return ZoneInfo("America/Chicago")
    if item.get("timezone"):
        try:
            return ZoneInfo(str(item["timezone"]))
        except Exception:                                       # noqa: BLE001 - an unknown zone name falls back to the state rule
            pass
    if st in CENTRAL:
        return ZoneInfo("America/Chicago")
    if st in MOUNTAIN:
        return ZoneInfo("America/Phoenix" if st == "AZ" else "America/Denver")
    if st in PACIFIC:
        return ZoneInfo("America/Los_Angeles")
    return ET


def latest_et(item: dict[str, Any], day: datetime) -> datetime | None:
    """recipient_local mode: the moment (Eastern) this item's local 10 PM falls on `day`, never after 10 PM Eastern. None otherwise."""
    if not recipient_local():
        return None
    n = day.astimezone(ET)
    local = n.astimezone(recipient_zone(item))
    end = local.replace(hour=LOCAL_COLD_HOURS[1][0], minute=LOCAL_COLD_HOURS[1][1], second=0, microsecond=0).astimezone(ET)
    return min(end, n.replace(hour=LOCAL_COLD_HOURS[1][0], minute=LOCAL_COLD_HOURS[1][1], second=0, microsecond=0))


def earliest_et(item: dict[str, Any], day: datetime) -> datetime:
    """The first moment (Eastern) this item may go out on `day`: the window start, or 8:30 AM in the recipient's time zone.
    recipient_local mode: 6:00 AM in the recipient's own time zone (never before 6:00 AM Eastern)."""
    if recipient_local():
        n = day.astimezone(ET)
        local = n.astimezone(recipient_zone(item)).replace(hour=LOCAL_COLD_HOURS[0][0], minute=LOCAL_COLD_HOURS[0][1], second=0,
                                                            microsecond=0)
        return max(local.astimezone(ET), n.replace(hour=LOCAL_COLD_HOURS[0][0], minute=LOCAL_COLD_HOURS[0][1], second=0, microsecond=0))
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
    if recipient_local():
        h = LOCAL_COLD_HOURS
    return (n.replace(hour=h[0][0], minute=h[0][1], second=0, microsecond=0), n.replace(hour=h[1][0], minute=h[1][1], second=0, microsecond=0))


def window_open(now: datetime) -> bool:
    """Is `now` inside COLD_HOURS for its weekday (Mon-Sat 8 AM-9 PM ET, never Sunday)? A fleet of 10+ mailboxes is narrower:
    `cold_window` is the rule the sender applies. Replies use `reply_window_open`."""
    n = now.astimezone(ET)
    w = cold_hours(n)
    return bool(w) and w[0] <= n < w[1]


def _hm(h: tuple[int, int]) -> str:
    return datetime(2000, 1, 1, h[0], h[1]).strftime("%-I:%M %p").replace(":00 ", " ")


def cold_window(now: datetime, fleet: int | None = None) -> tuple[bool, str]:
    """v6.2: the ONE cold-send window rule, used by tick_send and by --status (they disagreed: the 6:01 PM status said "open" while the
    11-mailbox fleet stops at 5:30 PM). Returns (open, the rule that decided it)."""
    n = now.astimezone(ET)
    fleet = len(load_accounts()) if fleet is None else fleet
    h = COLD_HOURS.get(n.weekday())
    if not h:
        return False, "closed: COLD_HOURS Mon-Sat, never Sunday"
    if recipient_local():
        lo, hi = LOCAL_COLD_HOURS
        if not window_open(n):
            return False, f"closed: recipient-local {_hm(lo)}-{_hm(hi)} (Eastern envelope), Mon-Sat only, never Sunday"
        return True, f"open: recipient-local {_hm(lo)}-{_hm(hi)}, each item checked in its own time zone, Mon-Sat"
    if not window_open(n):
        return False, f"closed: COLD_HOURS {_hm(h[0])}-{_hm(h[1])} ET today, Mon-Sat only, never Sunday"
    if fleet >= 10:
        lo, hi = FLEET_COLD_WINDOW
        if not lo <= (n.hour, n.minute) < hi:
            return False, f"closed: fleet window {_hm(lo)}-{_hm(hi)} ET ({fleet} mailboxes)"
        return True, f"open: fleet window {_hm(lo)}-{_hm(hi)} ET ({fleet} mailboxes)"
    return True, f"open: COLD_HOURS {_hm(h[0])}-{_hm(h[1])} ET Mon-Sat"


def reply_window_open(now: datetime) -> bool:
    """May a REPLY to someone who wrote to us go now? Respects REPLY_HOURS (default 24/7: ((0, 0), (24, 0)))."""
    if REPLY_HOURS == ((0, 0), (24, 0)):
        return True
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
    unresolved: list[dict[str, Any]] = field(default_factory=list)       # outbox intents not yet confirmed either way
    need_safe: bool = False                                      # only a Workspace seat can send: only a verified address may be picked

    @classmethod
    def build(cls, st: dict[str, Any], sent: SentIndex, log_path: Path = LOG_PATH, check_dns: bool = True) -> "Context":
        emails = {s.lower() for s in sent.to}
        bounced = {e.lower() for e in (st.get("bounced") or {})}
        for rec in all_sends(st, log_path):
            to = (rec.get("to") or "").lower()
            if to:
                emails.add(to)
            if str(rec.get("status") or "").startswith("bounced") and rec.get("status") != "bounced_full" and to:   # a full inbox is a backoff, not dead
                bounced.add(to)
        dnc = {e.lower() for e in (st.get("do_not_contact") or [])} | load_dnc()
        return cls(st=st, sent=sent, log_path=log_path, check_dns=check_dns, emails=emails, bounced=bounced, dnc=dnc, unresolved=outbox_unresolved())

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
        """Was THIS house already written about? The same street in another state / county / ZIP / city / unit is another house. Our own sends are judged by
        their records (which know where they were); any other Sent message naming the street counts, since nothing says which house it meant."""
        key = item.get("street_key") or normalize_street(item.get("street"))
        if not key:
            return False
        records = [rec for rec in all_sends(self.st, self.log_path)
                   if _is_sent_status(str(rec.get("status") or "")) or str(rec.get("status") or "").startswith("bounced")]
        ours = {str(r.get("message_id") or "").strip() for r in records if r.get("state")} - {""}
        if self.sent.subject_mids:
            subjects = [s for s, mid in self.sent.subject_mids if not (mid and mid in ours)]
        else:
            subjects = self.sent.subjects
        if any(re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", s) for s in subjects):
            return True
        return any((street_in(rec.get("subject"), key) or street_in(rec.get("street"), key)) and not tm.different_property(rec, item) for rec in records)

    def unconfirmed(self, item: dict[str, Any]) -> bool:
        """An earlier send to this recipient, or about this house, is still unconfirmed: nothing new until Gmail Sent settles it."""
        to = normalize_counterparty(item.get("to"))
        canonical = tm.canonical_property_id(item, normalize_street) if item.get("track") != "partner" else None
        return any(normalize_counterparty(i.get("recipient")) == to or (canonical and i.get("canonical_property_id") == canonical) for i in self.unresolved)


def refusal(item: dict[str, Any], ctx: Context, now: datetime) -> tuple[str, str] | None:
    """(kind, reason) when this item can't go now, else None. kind "permanent" = never (recorded as skipped), "hold" = later."""
    to = (item.get("to") or "").strip().lower()
    state = (item.get("state") or "").upper()
    skipped = recipient_skip(ctx.st, item.get("id") or item.get("street_key"))
    if skipped:
        return "permanent", skipped
    if not to or "@" not in to:
        return "permanent", "no recipient address"
    if item.get("freshness_hold"):
        return "hold", "listing availability requires a fresh active record"
    if item.get("held"):
        return "hold", "held by the operator (--release to let it go)"
    if item.get("hand_only"):                                  # a warm thread the operator answers by hand: `--release` never lets the sender send it
        return "hold", f"hand-only, the operator sends it: {str(item.get('hand_only'))[:80]}"
    partner = item.get("track") == "partner"
    if state in state_rules().blocked or state in NEVER_NJ:      # a blocked state is named first, whatever else is true of the item
        return "permanent", state_block(item, now=now) or "New Jersey cold sends are off"
    if dnc_hit(to, ctx.dnc):
        return "permanent", "on the do-not-contact list" + (" (their firm's domain asked not to be contacted)" if to not in ctx.dnc else "")
    if to in ctx.bounced:
        return "permanent", "that address already bounced"
    until = backoff_until(ctx.st, to, now)
    if until:
        return "hold", f"their mailbox is full: nothing before {until.astimezone(ET):%a %b %-d}"
    if ctx.unconfirmed(item):                                  # before the duplicate rule: it may yet turn out never to have been sent
        return "hold", "an earlier send to them or about this house is unconfirmed (checking Gmail Sent)"
    if to in ctx.emails or ctx.street_seen(item):
        return "permanent", "already written to (address or street found in sent mail)"
    if partner and ctx.company_seen(item):
        return "permanent", "already written to (the same company was e-mailed from some mailbox)"
    if not partner and (why := cold_metro_block(item)):
        return "hold", why
    if partner:
        from engine import listing_agents                  # v6.2 step 3e: an active deal's listing agent never gets a partner / buyer note
        if listing_agents.is_listing_agent(to):
            return "permanent", "listing agent on an active deal: no partner or buyer note"
    blocked = state_block(item, now=now)                                # an uncleared state (no buyer marketing) or a missing statutory disclosure: only for mail that could still go
    if blocked:
        return "permanent", blocked
    why = cold_guard.risky_address(to)
    if why:
        return "permanent", why
    verdict = str(item.get("email_verdict") or "")             # engine/email_verifier.py: nothing but SAFE_TO_EMAIL may be cold-mailed (unless explicit priority allow_catch_all on catch-all)
    if verdict and verdict != "SAFE_TO_EMAIL" and not (verdict == "CATCH_ALL_OR_SMS_ONLY" and item.get("allow_catch_all") is True):
        return "hold", f"the address is not verified safe to e-mail ({verdict[:40]})"
    problems = (partner_copy_problems(item.get("body") or "", str(item.get("company") or "")) if partner
                else copy_problems(item.get("body") or ""))
    if problems:
        return "permanent", "copy: " + "; ".join(problems[:3])
    from engine.outreach_policy import seller_allowed
    if not partner and not seller_allowed(state, now, attorney_cleared=item.get("attorney_cleared")):
        return "permanent", "blocked state for seller acquisition"
    if now.astimezone(ET) < earliest_et(item, now):
        return "hold", f"{state or 'this state'} recipients wait until {earliest_et(item, now).strftime('%-I:%M %p')} ET"
    if (last := latest_et(item, now)) is not None and now.astimezone(ET) >= last:
        return "hold", f"past 10 PM for the recipient ({state or 'this state'}): waits for tomorrow's window"
    gate = (pg.partner_gate(item, live=ctx.check_dns) if partner
            else pg.deal_gate(item, live=ctx.check_dns, require_verified=GATE_REQUIRE_VERIFIED))     # every live check under a 30 s time box
    if not gate.ok:
        return ("hold" if gate.hold else "permanent"), gate.text()
    if convo := conversation.refused(conversation.gate_item(item, now=now, record_refusal=False)):      # v6.6: the person's whole history, every mailbox and channel
        return "hold", convo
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
    if "hard bounce" in str(p.get("why","")).lower() and p.get("set") and (started := parse_iso(p["set"])):
        return p if now < started + timedelta(hours=24) else None
    if until is None:
        set_at = parse_iso(p.get("set"))
        if set_at and BRAKE_COOLDOWN_HOURS and "hard bounce" in str(p.get("why", "")).lower() and not p.get("manual"):
            until = set_at + timedelta(hours=BRAKE_COOLDOWN_HOURS[0])     # a brake recorded before cooldowns existed
        else:
            return p                                           # manual pause: stays until --resume
    return p if now.astimezone(timezone.utc) < until else None


def set_pause(st: dict[str, Any], why: str, now: datetime, days: float | None, account: str = "primary") -> None:
    """Pause ONE mailbox (its own block code, bounce brake or refused sign-in); the others keep sending."""
    until = utc_iso(now + timedelta(days=days)) if days else None
    cur = _pause_get(st, account) or {}
    if cur and cur.get("until") and until and str(cur["until"]) > until:
        return
    _pause_put(st, account, {"until": until, "why": why[:140], "set": utc_iso(now)})


def set_brake(st: dict[str, Any], why: str, now: datetime, account: str = "primary") -> None:
    """A bounce brake with its own end (BRAKE_COOLDOWN_HOURS); the third inside BRAKE_HISTORY_DAYS stays until --resume."""
    state = acct_state(st, account)
    recent = [t for t in state.get("brake_history") or []
              if (parse_iso(t) or now) > now.astimezone(timezone.utc) - timedelta(days=BRAKE_HISTORY_DAYS)]
    if _pause_get(st, account) and pause_active(st, now, account):
        return                                                 # already braked: one history entry per brake
    recent.append(utc_iso(now))
    hours = 24
    set_pause(st, why, now, 1, account)
    state["brake_history"] = recent
    state["brake_since"] = utc_iso(now + timedelta(hours=hours)) if hours else None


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
    span = 24.0 * 7
    since = parse_iso(acct_state(st, account).get("brake_since"))
    if since:
        span = max(0, min(span, (now - since).total_seconds() / 3600))
    week = len(own_sends(st, now, span, account))
    hard = hard_bounces_in(st, now, span, account)
    from engine.mailbox_pool import trips
    return f"hard bounces {hard}/{week} in 7 days" if trips(hard, week) else None


def record_bounce(st: dict[str, Any], email_addr: str, kind: str, now: datetime, code: str = "", account: str | None = None) -> None:
    """kind: hard (counts, address dead for every mailbox), block (Google's own: pauses), soft (server down / misconfigured: address kept off, not counted),
    full (mailbox full: a 7-day backoff only, not counted, not "bounced"). The bounce belongs to the mailbox that sent to that address (its send record),
    so only THAT mailbox can be paused by it."""
    addr = (email_addr or "").strip().lower()
    if not addr:
        return
    acct = account or next((rec_account(r) for r in reversed(st["sends"]) if (r.get("to") or "").lower() == addr), "primary")
    if not any(ev["email"] == addr and ev.get("kind") == kind for ev in st["bounce_events"]):      # a full inbox that later dies still counts once as hard
        st["bounce_events"].append({"email": addr, "kind": kind, "ts": utc_iso(now), "code": code, "account": acct})
        prior = next((r for r in reversed(st["sends"]) if (r.get("to") or "").lower() == addr), {})
        tm.record("bounce", event_ts=now, mailbox_id=acct, channel="email", smtp_code=code, detail=f"kind={kind}",
                  dedupe=f"bounce:{hashlib.sha1(addr.encode()).hexdigest()[:12]}:{kind}",
                  **tm.fields_from_item({"id": prior.get("item"), "state": prior.get("state"), "kind": prior.get("kind"), "track": prior.get("track"),
                                         "canonical_property_id": prior.get("canonical_property_id")},
                                        normalized_street=normalize_street(prior.get("street_key") or prior.get("street"))))
    st["bounce_events"] = st["bounce_events"][-300:]
    if kind == "full":
        st.setdefault("backoff", {})[addr] = utc_iso(now + timedelta(days=FULL_BACKOFF_DAYS))
    else:
        st["bounced"][addr] = utc_iso(now)
    for rec in st["sends"]:
        if (rec.get("to") or "").lower() == addr and rec.get("status") in ("sent", "ambiguous"):       # a bounce also proves an unconfirmed one left
            rec["status"] = f"bounced_{kind}"
    if kind == "block":
        set_pause(st, f"Google block {code or ''}".strip(), now, BLOCK_PAUSE_DAYS, acct)
    if kind == "hard":
        from engine import priority_directives
        from scripts import import_research_pack
        path = priority_directives.registry_path()
        if path.exists():
            with import_research_pack.registry_file_lock():
                data = import_research_pack.load_registry(path)
                valid = [r for r in data["buyers"] if str(r.get("email") or "").lower()!=addr]
                if len(valid)!=len(data["buyers"]):
                    data["buyers"]=valid
                    import_research_pack.write_private_json(path,data)
    rule = check_bounce_rules(st, now, acct) if kind in ("hard", "block") else None      # a full inbox / dead server never trips the brake
    if rule:
        set_brake(st, rule, now, acct)


# -- choosing and sending ------------------------------------------------------------------------------------------------------------
# Cold outreach from every mailbox requires an affirmative deliverability verdict.
RECIPIENT_SKIP = "recipient verdict "
VERIFY_AT_SEND = os.environ.get("NATIONAL_AUTOPILOT_VERIFY") != "off"
VERDICT_SAFE = "SAFE_TO_EMAIL"                              # engine/email_verifier.SAFE / INVALID (imported only when an address is checked:
VERDICT_INVALID = "INVALID_BLOCKED"                         # it needs `requests`, which the sender must not need just to start)


def recipient_skip(st: dict[str, Any], key: str | None) -> str | None:
    reason = (st.get("skipped") or {}).get(key)
    return reason if isinstance(reason, str) and reason.startswith(RECIPIENT_SKIP) else None


def followup_recipient_skipped(st: dict[str, Any], original: dict[str, Any]) -> bool:
    mid = original.get("message_id")
    keys = [original.get("item"), f"T2-{normalize_street(original.get('street'))}"]
    keys.extend(f"touch{stage}-{mid}" for stage in followups.STAGES.values())
    return any(recipient_skip(st, key) for key in keys)


def recipient_verdict(item: dict[str, Any]) -> str:
    """engine/email_verifier's verdict for this recipient (cached 30 days; four providers; never raises)."""
    if not VERIFY_AT_SEND:
        return str(item.get("email_verdict") or item.get("verdict") or "UNCERTAIN")
    from engine import email_verifier
    return email_verifier.verify(str(item.get("to") or ""))["verdict"]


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
        verdict = recipient_verdict(it)
        if verdict != VERDICT_SAFE:
            reason = f"{RECIPIENT_SKIP}{verdict}"
            if skipped is not None:
                skipped[key] = reason
            refused.append((it, "permanent", reason))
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
        if (it.get("held") or it.get("hand_only") or attempts.get(key, 0) >= MAX_ATTEMPTS
                or it.get("email_verdict") not in (None, "", VERDICT_SAFE)):
            continue
        why = refusal(it, cheap, now)
        if why is None or why[0] == "hold":
            n += 1
    return n


def _share_env() -> float:
    try:
        return min(1.0, max(0.0, float(os.getenv("BUYERS_FIRST_SHARE", "0.5"))))
    except ValueError:
        return 0.5


BUYERS_FIRST_SHARE = _share_env()     # v7.1: buyer notes jump the line only while they are under this share of what was SENT today and
                                      # seller Touch 1s are ready (1.0 = the old unlimited first claim; env BUYERS_FIRST_SHARE). Past it the
                                      # normal shares decide (the track further behind goes). Measured on sends, not on mailbox caps: the
                                      # fleet sends about half its summed caps, so a cap-based share would never bind.


def buyers_first_ok(partner_used: int, deal_used: int) -> bool:
    """True while buyer notes may still go first: under PARTNER_RESERVE, or under BUYERS_FIRST_SHARE of today's sends."""
    if BUYERS_FIRST_SHARE >= 1.0 or partner_used < PARTNER_RESERVE:
        return True
    if BUYERS_FIRST_SHARE <= 0.0:
        return False
    return partner_used < (BUYERS_FIRST_SHARE / (1.0 - BUYERS_FIRST_SHARE)) * max(0, deal_used)


def allocate(*, deal_live: int, partner_live: int, deal_ready: bool, partner_ready: bool, deal_used: int, partner_used: int,
             now: datetime, total_cap: int = DAILY_CAP, partner_ceiling: int | None = None, buyers_first: bool = False) -> str | None:
    """Which track sends next: "deal", "partner" or None. Partners are reserved up to PARTNER_RESERVE of the day's slots (Monday-Saturday;
    never more than `partner_ceiling`, the sum of the mailboxes' own partner caps) and deals the rest; a track with nothing left that
    could ever go gives ALL its slots to the other, and from OVERFLOW_AFTER a track with nothing sendable right now no longer holds the
    other back. The track further behind its share goes first."""
    n = now.astimezone(ET)
    partner_on = partner_live > 0 and n.weekday() not in PARTNER_DAYS_OFF
    deal_on = deal_live > 0
    if (buyers_first and partner_on and partner_ready and (partner_ceiling is None or partner_used < partner_ceiling)
            and (not (deal_on and deal_ready) or buyers_first_ok(partner_used, deal_used))):
        return "partner"            # v6.0 item 2: a metro under its buyer target: buyer notes get first claim on the day's capacity
        # v7.1: ... but only up to BUYERS_FIRST_SHARE of it while seller Touch 1s wait (2026-12-10: 128 of 129 cold sends were buyer notes,
        # so no new listing agent heard from us and the offer pipeline that feeds contracts dried up)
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
           partner_possible: bool = True, buyers_first: bool = False) -> tuple[str | None, dict[str, Any] | None, list[tuple[dict[str, Any], str, str]]]:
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
                     total_cap=total_cap, partner_ceiling=partner_ceiling, buyers_first=buyers_first)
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
        out.subject_mids += ix.subject_mids or [(s, "") for s in ix.subjects]
        out.messages += ix.messages
        out.ids |= ix.ids
        out.count_24h_external += ix.count_24h_external
        out.external_24h += ix.external_24h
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
    if not usable:
        return None
    cands = [a for a in usable if track != "partner" or partner_used_by[a.id] < PARTNER_PER_ACCOUNT] or usable
    if to and not free_webmail(to):                     # a fragile mailbox takes only free-mail recipients: a custom domain goes out of a healthy mailbox or waits
        cands = [a for a in cands if a.id not in fragile]
        if not cands:
            return None
    if track != "partner" and hold_pools:
        cands = [a for a in cands if a.primary]
        if not cands:
            return None
    owner = conversation.owner_mailbox(to) if to and conversation.ENABLED else ""      # v6.6 rule 7: a person hears from one mailbox
    if owner and (mine := [a for a in cands if a.id == owner]):
        return mine[0]
    if track == "partner":      # pool mailboxes first, the partner-first ones before the others, the personal Gmail last
        return min(cands, key=lambda a: (a.primary, not a.partner_first, used[a.id] / caps[a.id]))
    return min(cands, key=lambda a: (not a.primary, a.partner_first, used[a.id] / caps[a.id]))      # deals: primary first, partner-first mailboxes last


MAX_PICKS_PER_TICK = 6                   # v6.1 item 1: items tried in one tick before it gives up (a refused pick no longer ends the tick)
MAX_SENDERS_PER_ITEM = 3                 # ... and mailboxes tried for one item when the refusal belongs to the mailbox
PARTNER_PER_ACCOUNT_HUNGRY = 12          # v6.0 item 2: partner / buyer notes per mailbox a day while a metro is under its buyer target
_MAILBOX_SPECIFIC = re.compile(r"(?i)domain limit|domain authentication|workspace|bounce probation|fragile mailbox|"
                               r"sending mailbox|local hours or domain")


def mailbox_specific(why: Any) -> bool:
    """A refusal that belongs to the chosen mailbox rather than the item: another mailbox may still send it."""
    return bool(_MAILBOX_SPECIFIC.search(str(why or "")))


def ranked_senders(track: str | None, usable: list[Account], used: dict[str, int], caps: dict[str, int],
                   partner_used_by: dict[str, int], *, per_account: int, fragile: frozenset[str] | set[str], to: str,
                   st: dict[str, Any], now: datetime, fleet: int) -> list[Account]:
    """Every ready mailbox for this item, best first: furthest behind the pace that fills its own cap by the window's close (fill_urgency),
    then the lowest share of its cap used. A partner note prefers pool mailboxes (the partner-first ones first), a deal the primary; nobody
    waits for the primary while a pool mailbox has room (v6.1 item 1)."""
    end = cold_window_end(now, fleet)
    out = [a for a in usable if caps.get(a.id, 0) > used.get(a.id, 0)
           and (track != "partner" or partner_used_by.get(a.id, 0) < per_account)
           and (not to or a.id not in fragile or free_webmail(to))]
    if track == "partner":
        key = lambda a: (-round(fill_urgency(caps[a.id] - used.get(a.id, 0), now, end), 2), a.primary, not a.partner_first,  # noqa: E731
                         used.get(a.id, 0) / caps[a.id], a.id)
    else:
        key = lambda a: (-round(fill_urgency(caps[a.id] - used.get(a.id, 0), now, end), 2), used.get(a.id, 0) / caps[a.id],  # noqa: E731
                         not a.primary, a.partner_first, a.id)
    return sorted(out, key=key)


def gmail_sent_external_24h(account: Account, st: dict[str, Any], now: datetime) -> int | None:
    """What this mailbox's Gmail Sent shows for the rolling 24 hours (mail to anyone but itself), WITHOUT a network call: the sender's
    in-process Sent index when fresh, else the disk cache the sender writes after every full read. None when neither is available."""
    hit = _SENT_CACHE.get(account.id)
    if hit and SENT_CACHE_SECONDS > 0 and time.monotonic() - hit[0] < SENT_CACHE_SECONDS:
        return int(hit[1].count_24h_external)
    idx = _load_sent_cache(account.id, now, st=st)
    return None if idx is None else int(idx.count_24h_external)


def mailbox_capacity(st: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """v6.1 item 1: each mailbox's sends in the rolling 24 hours against its own cap, and whether it is healthy (not paused or on bounce
    probation). Read by every digest.

    2026-12-10: `used` is the number the sender itself compares with the cap (tick_send): the larger of the desk's own ledger and the
    external messages in that mailbox's Gmail Sent. The digest had printed the ledger alone ("primary 12/28 <- under 50%") while the
    primary was full: replies and notes typed in Gmail (or sent through the Gmail connector) use the same 24-hour budget. `desk` is the
    ledger, `other` what Gmail Sent holds beyond it, `today` the desk's sends since midnight Eastern."""
    accounts = load_accounts()
    fragile = fragile_ids(st, accounts, now)
    midnight = now.astimezone(ET).replace(hour=0, minute=0, second=0, microsecond=0)
    since_midnight = max(0.0, (now.astimezone(timezone.utc) - midnight.astimezone(timezone.utc)).total_seconds() / 3600)
    rows = []
    for a in accounts:
        cap = account_cap(a, st, now)
        desk = max(sent_in_last(st, now, account=a.id), mailbox_sends_24h(st, now, a.id))
        gmail = gmail_sent_external_24h(a, st, now)
        used = max(desk, gmail or 0)
        today = mailbox_sends_24h(st, now, a.id, hours=since_midnight) if since_midnight > 0 else 0
        paused = (pause_active(st, now, a.id) or {}).get("why") or fragile_paused(st, a, now)
        rows.append({"id": a.id, "label": mailbox_display(a), "used": used, "cap": cap, "desk": desk, "gmail": gmail,
                     "other": max(0, (gmail or 0) - desk), "today": today,
                     "healthy": not paused and a.id not in fragile, "why": paused or ("bounce probation" if a.id in fragile else "")})
    return rows


def capacity_lines(st: dict[str, Any], now: datetime) -> list[str]:
    rows = mailbox_capacity(st, now)
    total_u, total_c = sum(r["used"] for r in rows), sum(r["cap"] for r in rows)
    total_today = sum(r.get("today", 0) for r in rows)
    out = [f"Mailboxes (sent in 24 h / cap): {total_u}/{total_c}; sent by the desk since midnight ET: {total_today}"]
    for r in rows:
        share = r["used"] / r["cap"] if r["cap"] else 1
        flag = "" if r["healthy"] else f"  ({r['why']})"
        warn = "  <- under 50%" if r["healthy"] and r["cap"] and share < 0.5 else ""
        other = (f"  ({r['desk']} by the desk + {r['other']} typed in Gmail / other)" if r.get("other") else "")
        out.append(f"  {r['label']:<40} {r['used']}/{r['cap']}  today {r.get('today', 0)}{other}{flag}{warn}")
    return out


# v8.2.17 (the operator, 2026-12-19): an administrative maximum of 400 eligible external e-mails a day across every mailbox. Each mailbox's
# own cap, gap, warm-up and bounce brake are stricter and still apply (their sum is far below this); 0 = no fleet ceiling.
FLEET_DAILY_MAX = max(0, int(os.environ.get("FLEET_DAILY_MAX", "400") or 400))
FLEET_COLD_WINDOW = ((8, 30), (17, 30))   # a fleet of 10+ mailboxes sends cold mail only inside this (tick_send)


def cold_window_end(now: datetime, fleet: int) -> datetime | None:
    """When today's cold window closes (Eastern), or None when it is closed all day."""
    hours = cold_hours(now)
    if hours is None:
        return None
    end = hours[1]
    if fleet >= 10 and not recipient_local():
        end = min(end, now.astimezone(ET).replace(hour=FLEET_COLD_WINDOW[1][0], minute=FLEET_COLD_WINDOW[1][1], second=0, microsecond=0))
    return end


def fill_urgency(room: int, now: datetime | None, end: datetime | None) -> float:
    """v5.8 item 9: how far a mailbox is behind the pace that fills its OWN cap before the cold window closes: its room ÷ the sends its
    8-12 minute gap still allows (at the average 10 minutes). >= 1 means it must send at every gap from now on or it ends under its cap."""
    if room <= 0:
        return 0.0
    if now is None or end is None:
        return 0.0
    minutes = (end - now.astimezone(ET)).total_seconds() / 60
    slots = max(1, int(minutes // (sum(GAP_SECONDS) / 2 / 60)) + 1)
    return room / slots


def fair_share_mailbox(usable, used, caps, *, fragile=(), to="", last_sent=None, now=None, end=None):
    """The mailbox furthest behind the pace that fills its own cap by the window's close (fill_urgency, v5.8), then the lowest ratio of
    actual sends to current capacity; ties by oldest send. No cap or gap changes: only which ready mailbox goes first."""
    last_sent = last_sent or {}
    candidates = [a for a in usable if caps.get(a.id, 0) > used.get(a.id, 0)
                  and (not to or a.id not in fragile or free_webmail(to))]
    return min(candidates, default=None,
               key=lambda a: (-round(fill_urgency(caps[a.id] - used.get(a.id, 0), now, end), 3),
                              used.get(a.id, 0) / caps[a.id], last_sent.get(a.id) or "", not a.primary, a.id))


def tick_send(now: datetime, *, queue: list[dict[str, Any]] | None = None, st: dict[str, Any] | None = None,
              start_at: datetime | None = None, rng: random.Random | None = None,
              partner_queue: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """One send decision. Returns {"action": ..., ...}; sends at most one e-mail, from the mailbox that is furthest under its own cap.
    Every refusal is a reason, never a silent skip."""
    now = now.astimezone(ET)
    st = st if st is not None else load_state()
    elsewhere = ownership_block()
    if elsewhere:
        return {"action": "wait", "why": elsewhere}
    behind = history_rolled_back(st)
    if behind:
        push_notify.red("history-rolled-back", "The send history went backwards. Cold mail is stopped.", episode=now.strftime("%Y%m%d"))
        return {"action": "wait", "why": behind}
    woke = wake_hold(st, now) or restore_hold(now)
    if woke:
        return {"action": "wait", "why": woke}
    if start_at and now < start_at.astimezone(ET):
        return {"action": "wait", "why": f"armed to start {start_at.astimezone(ET).strftime('%a %b %-d %-I:%M %p')} ET"}
    accounts = load_accounts()
    unpaused = [a for a in accounts if not pause_active(st, now, a.id)]
    if not unpaused:
        return {"action": "paused", "why": "; ".join(f"{a.label}: {(pause_active(st, now, a.id) or {}).get('why', '')}" for a in accounts)
                if len(accounts) > 1 else (pause_active(st, now) or {}).get("why", "")}
    is_open, rule = cold_window(now, len(accounts))
    if not is_open:
        return {"action": "wait", "why": f"outside the cold-send hours ({rule})"}
    if not disk_ok():
        return {"action": "wait", "why": "less than 300 MB free on the disk (ENOSPC guard)"}
    nxt = parse_iso(st.get("next_send_after"))
    if nxt and now.astimezone(timezone.utc) < nxt:
        return {"action": "wait", "why": f"gap: next send not before {nxt.astimezone(ET).strftime('%-I:%M:%S %p')} ET"}
    recheck = parse_iso(st.get("idle_check_after"))
    if recheck and now.astimezone(timezone.utc) < recheck:        # Gmail is not logged in to every 20 s while nothing can go
        return {"action": "wait", "why": f"nothing could go at the last look; next look {recheck.astimezone(ET).strftime('%-I:%M %p')} ET"}
    from engine import mailbox_pool
    unpaused = [a for a in unpaused if mailbox_pool.ready(a, st, now)]
    if not unpaused:
        return {"action": "wait", "why": "no authenticated sending domain is available"}
    for a in [a for a in unpaused if fragile_paused(st, a, now)]:            # v6.1 item 5: over 5% bounces: no cold mail from it
        warn_account(st, a, fragile_paused(st, a, now) + "; its share goes to the healthy mailboxes", now)
        unpaused.remove(a)
    if not unpaused:
        return {"action": "wait", "why": "every mailbox is over 5% hard bounces in 7 days"}
    caps = {a.id: account_cap(a, st, now) for a in unpaused}
    used = {a.id: max(sent_in_last(st, now, account=a.id), mailbox_sends_24h(st, now, a.id)) for a in unpaused}   # v5.6: one ledger
    partner_used_by = {a.id: sent_in_last(st, now, track="partner", account=a.id) for a in unpaused}
    if FLEET_DAILY_MAX > 0:                                     # v8.2.17: the administrative ceiling across ALL mailboxes (stricter caps still bind)
        fleet_used = sum(max(sent_in_last(st, now, account=a.id), mailbox_sends_24h(st, now, a.id)) for a in accounts)
        if fleet_used >= FLEET_DAILY_MAX:
            return {"action": "wait", "why": f"fleet daily maximum reached ({fleet_used}/{FLEET_DAILY_MAX} external e-mails in 24 h)"}
    gap_wait = {a.id: parse_iso(acct_state(st, a.id).get("next_send_after")) for a in unpaused}
    unread = {a.id for a in unpaused if not read_since_wake(st, a.id, now)}
    ready = [a for a in unpaused if used[a.id] < caps[a.id] and a.id not in unread
             and not (gap_wait[a.id] and now.astimezone(timezone.utc) < gap_wait[a.id])]
    if not ready:
        if unread and all(a.id in unread or used[a.id] >= caps[a.id] for a in unpaused):
            return {"action": "wait", "why": f"the Mac just woke: each inbox is read before it sends again (waiting on {', '.join(sorted(unread))})"}
        if all(used[a.id] >= caps[a.id] for a in unpaused):
            why = (f"{caps[unpaused[0].id]} cold sends already in the rolling 24 hours" if len(accounts) == 1
                   else "every mailbox is at its 24-hour cap (" + ", ".join(f"{a.label} {used[a.id]}/{caps[a.id]}" for a in unpaused) + ")")
        else:
            soon = min((g for g in gap_wait.values() if g), default=now.astimezone(timezone.utc))
            why = f"every mailbox with room is inside its 8-12 minute gap (next one ready {soon.astimezone(ET).strftime('%-I:%M:%S %p')} ET)"
            return {"action": "wait", "why": why, "ready_at": utc_iso(soon)}             # v5.8: the drain may wait for it
        return {"action": "wait", "why": why}
    queue = queue if queue is not None else load_queue()
    partner_queue = partner_queue if partner_queue is not None else load_partner_queue()
    if _recently_restored(now, PARTNER_QUEUE_PATH.name):        # an older copy might have lost a hold: partner notes wait, deals carry on
        partner_queue = []
    indexes: dict[str, SentIndex] = {}
    errors: dict[str, str] = {}
    for a in accounts:                                          # EVERY mailbox's Sent feeds the one dedupe index
        try:
            indexes[a.id] = sent_index_for(a, now)
        except Exception as exc:                                # noqa: BLE001 - retry succeeded or failed: try cached Sent before skipping mailbox
            cached_idx = _load_sent_cache(a.id, now, st=st)
            if cached_idx is not None:
                indexes[a.id] = cached_idx
                log(f"{a.label}: Gmail Sent unreadable ({type(exc).__name__}); using cached Sent history")
                continue
            errors[a.id] = type(exc).__name__
            astate = acct_state(st, a.id)
            since = parse_iso(astate.get("sent_fail_since")) or now.astimezone(timezone.utc)
            astate["sent_fail_since"] = utc_iso(since)
            if not a.primary and (now.astimezone(timezone.utc) - since).total_seconds() >= SENT_WARN_AFTER_MINUTES * 60:
                warn_account(st, a, f"could not read its Gmail for {SENT_WARN_AFTER_MINUTES}+ minutes ({type(exc).__name__}): check the app password and that IMAP is on", now)
        else:
            acct_state(st, a.id).pop("sent_fail_since", None)
    usable = [a for a in ready if a.id in indexes]
    cold_bump_mids = {r.get("message_id") for r in (st.get("sends") or []) if r.get("kind") in followups.STAGES and r.get("message_id")}
    for a in usable:
        ix = indexes[a.id]
        if ix.external_24h:
            ext_cold = sum(
                1 for mid, subj in ix.external_24h
                if mid not in cold_bump_mids and not subj.lstrip().lower().startswith(("re:", "fwd:", "fw:"))
            )
        else:
            ext_cold = ix.count_24h_external
        used[a.id] = max(used[a.id], ext_cold, ix.count_24h_external)        # v5.6: replies and hand sends use the same 24 h cap
    usable = [a for a in usable if used[a.id] < caps[a.id]]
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
    from engine import bandit_optimizer
    queue = bandit_optimizer.prioritize(queue,now)
    from engine import desk_dispatch
    # v6.7 (Dec 10: 10 seller e-mails all day while every cycle's cold slot went to a buyer pitch): buyer pitches leave from
    # tick_priority_desk only; here the desk sends its replies / terms / follow-ups and the cold slot stays the sellers'
    active = desk_dispatch.dispatch(now, usable, st, used, caps, no_buyer_pitches=PITCHES_IN_PRIORITY_ONLY)
    if active:
        return active
    try:                                                    # v7.5: cold sellers and partner notes leave the warm-reply reserve until 4 PM ET
        from engine import contract_blast
        usable = contract_blast.reserve_filter(usable, used, caps, now)
    except Exception as exc:                                # noqa: BLE001 - the reserve never stops the sender
        log(f"reply reserve unavailable ({type(exc).__name__})")
    if not usable:
        return {"action": "wait", "why": "every mailbox is at its cold cap less the warm-reply reserve (released at 4 PM ET)"}
    source_counts, recipient_counts = mailbox_pool.domain_counts(
        (row for row in st.get("sends", ()) if row.get("kind") not in followups.STAGES), now)
    usable = [a for a in usable if mailbox_pool.sender_room(a.user, source_counts)]
    if not usable:
        return {"action": "wait", "why": "all sending domains reached their daily ceiling"}
    queue = [row for row in queue if mailbox_pool.recipient_room(row.get("to", ""), recipient_counts)]
    partner_queue = [row for row in partner_queue if mailbox_pool.recipient_room(row.get("to", ""), recipient_counts)]
    total_cap = sum(caps.values())
    buyers_first = False
    try:                                                    # v6.0 items 2-3: buyer notes first while a metro is under its buyer target;
        from engine import buyer_targets                     # cold seller e-mail in a BUYER_HUNT metro steps back
        hungry = buyer_targets.under_target(now)
        if hungry:
            buyers_first = True
            partner_queue = buyer_targets.prioritize_partners(partner_queue, now)
            queue = buyer_targets.step_back_sellers(queue, now)
    except Exception as exc:                                # noqa: BLE001 - buyer targets never stop the sender
        log(f"buyer targets unavailable ({type(exc).__name__})")
    if hold := seller_hold(now, usable, used, caps):          # v8.2 P4: live-deal buyer pitches before cold sellers
        queue = []
        st["seller_hold"] = {"at": utc_iso(now), "why": hold}
    per_account = PARTNER_PER_ACCOUNT_HUNGRY if buyers_first else PARTNER_PER_ACCOUNT
    partner_room = any(partner_used_by[a.id] < per_account for a in usable)
    fragile = fragile_ids(st, accounts, now)
    # v6.1 item 1 (Dec 8: the primary sent 23 of 28, nine other mailboxes 2-3 of 24-28 with 1,221 deals queued): one refused pick no longer
    # costs the whole tick. A refusal that belongs to one mailbox (its domain room, its authentication, a recipient a Workspace seat may not
    # write to) tries the next mailbox; a refusal of the item tries the next item; a deal never idles a pool mailbox to wait for the primary.
    tried: set[str] = set()
    result: dict[str, Any] = {"action": "idle", "why": "nothing eligible left in the queue"}
    for _attempt in range(MAX_PICKS_PER_TICK):
        q = [it for it in queue if (it.get("id") or it.get("street_key")) not in tried]
        pq = [it for it in partner_queue if (it.get("id") or it.get("street_key")) not in tried]
        track, item, refused = choose(q, pq, ctx, now, total_used=sum(used.values()), partner_used=sum(partner_used_by.values()),
                                      skipped=st["skipped"], total_cap=total_cap, partner_ceiling=per_account * len(unpaused),
                                      partner_possible=partner_room, buyers_first=buyers_first)
        if item is None:
            if not tried:
                st["idle_check_after"] = utc_iso(now + timedelta(minutes=5))
                save_state(st)
                holds = [r for _i, k, r in refused if k == "hold"]
                return {"action": "idle", "why": holds[0] if holds else "nothing eligible left in the queue", "refused": len(refused)}
            return result
        tried.add(item.get("id") or item.get("street_key") or str(id(item)))
        senders = ranked_senders(track, usable, used, caps, partner_used_by, per_account=per_account, fragile=fragile,
                                 to=str(item.get("to") or ""), st=st, now=now, fleet=len(accounts))
        if not senders:
            if fragile and not free_webmail(str(item.get("to") or "")):
                result = {"action": "wait", "why": f"every ready mailbox is on bounce probation ({', '.join(sorted(fragile))}); a custom-domain recipient waits for a healthy one"}
            continue
        for sender in senders[:MAX_SENDERS_PER_ITEM]:
            result = send_item(item, st, now, rng=rng, account=sender)
            if result.get("action") not in ("refused", "wait") or not mailbox_specific(result.get("why")):
                break
        if result.get("action") in ("sent", "ambiguous", "failed"):
            return result
    return result


def unanswered_followup_hours(now):
    local = now.astimezone(ET)
    opened = local.replace(hour=8, minute=0, second=0, microsecond=0)
    closes = opened.replace(hour=21)
    return (opened, closes) if local.weekday() < 6 and opened <= local < closes else None


# v8.2 (operator 2026-12-17, P4): cold seller e-mail (fresh Touch 1 and the Touch 2 / 3 bumps) waits while a live deal's buyer pitch waits
# for a mailbox. Before SELLER_HOLD_UNTIL_HOUR (ET) sellers wait outright; after it they may use only the pool capacity left beyond the
# waiting pitches. Warm replies and buyer / partner notes are never held. Off = v8.1.
BUYER_PITCHES_HOLD_SELLERS = True
SELLER_HOLD_UNTIL_HOUR = 14


def seller_hold(now, accounts, used, caps, *, morning_only=False):
    """'' = sellers may go; else the reason they wait. morning_only: only the before-cutoff hold (the Touch 2 / 3 bumps)."""
    if not BUYER_PITCHES_HOLD_SELLERS:
        return ""
    try:
        from engine import desk_dispatch
        waiting = desk_dispatch.buyer_pitches_waiting(now)
    except Exception:                                       # noqa: BLE001 - an unreadable ledger never stops the sender
        return ""
    if waiting <= 0:
        return ""
    if now.astimezone(ET).hour < SELLER_HOLD_UNTIL_HOUR:
        return f"{waiting} live-deal buyer pitches waiting: cold sellers wait until {SELLER_HOLD_UNTIL_HOUR % 12 or 12} PM ET"
    if morning_only:
        return ""
    spare = sum(max(0, int(caps.get(a.id, 0)) - int(used.get(a.id, 0))) for a in accounts if a.id != "primary")
    if spare <= waiting:
        return f"{waiting} live-deal buyer pitches waiting and {spare} pool sends left today: cold sellers wait"
    return ""


def tick_unanswered_followups(now, *, st, queue, start_at=None, rng=None):
    """One follow-up dispatch without consuming the fresh cold counter or its pacing state."""
    from engine import mailbox_pool
    hours = unanswered_followup_hours(now)
    if (not TOUCH2_ENABLED or not hours or start_at and now < start_at or touch2_paused(now)
            or ownership_block() or history_rolled_back(st) or wake_hold(st, now) or restore_hold(now) or not disk_ok()):
        return None
    if seller_hold(now, [], {}, {}, morning_only=True):         # v8.2 P4: seller bumps wait for the live-deal buyer pitches
        return None
    accounts = load_accounts()
    fragile = fragile_ids(st, accounts, now)
    opened, closes = hours
    spacing = (closes - opened) / UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT
    ready = []
    for account in accounts:
        if account.id in fragile or pause_active(st, now, account.id) or not read_since_wake(st, account.id, now):
            continue
        used = followups.used_today(st, now, account.id)
        last = parse_iso(acct_state(st, account.id).get("last_smtp_accept"))
        if (used >= UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT or now < opened + used * spacing
                or last and now - last < timedelta(seconds=90) or not mailbox_pool.ready(account, st, now)):
            continue
        recent = [r["_ts"] for r in all_sends(st) if rec_account(r) == account.id and r.get("kind") in followups.STAGES
                  and (_is_sent_status(str(r.get("status") or "")) or r.get("status") in ("sending", "ambiguous")
                       or str(r.get("status") or "").startswith("bounced"))]
        if recent and now - max(recent) < spacing - timedelta(minutes=2):
            continue
        ready.append(account)
    if not ready:
        return None
    from concurrent.futures import ThreadPoolExecutor

    def sent_for(account):
        try:
            return account.id, sent_index_for(account, now)
        except Exception:
            return account.id, _load_sent_cache(account.id, now, st=st)

    with ThreadPoolExecutor(max_workers=min(11, len(accounts))) as pool:
        indexes = {aid: index for aid, index in pool.map(sent_for, accounts) if index is not None}
    picked = followups.next_item(st, queue, indexes, ready, now)
    if picked:
        item, account = picked
        return send_item(item, st, now, account=account, rng=rng)
    return None


def send_item(item: dict[str, Any], st: dict[str, Any], now: datetime, rng: random.Random | None = None,
              account: Account | None = None) -> dict[str, Any]:
    """Check, write the intent, send, commit. A crash or a dropped line between SMTP and the commit leaves an unconfirmed intent that `reconcile_outbox`
    settles against Gmail Sent, so an e-mail is never sent twice and never lost."""
    account = account or load_accounts()[0]
    key = item.get("id") or item["street_key"]
    from engine import outreach_policy as policy, mailbox_pool
    from engine import bandit_optimizer
    stage = followups.STAGES.get(item.get("kind"))
    if stage:
        issue = followups.FollowupHistory(st).hold_reason(item, now, stage)
        if issue:
            return {"action": "wait", "why": issue, "account": account.id}
    item = bandit_optimizer.subject_for(item, now)
    copy = item["body"]
    if not is_warm(item) and item.get("track") != "partner":
        raw = (item.get("audit") or {}).get("raw") or {}
        description = item.get("description") or raw.get("description") or ""
        if isinstance(description, dict):
            description = description.get("text") or ""
        copy = policy.listing_copy(copy, description)
    body = with_principal_line(clean_footer(hc.sanitize_greeting(policy.clean(copy))), account)
    if is_warm(item) or item.get("in_reply_to"):                         # v7.0: a known name is never greeted "Hi there," (nor a brokerage)
        body = conversation.repair_greeting(str(item.get("to") or ""), body, stored=str(item.get("agent_name") or item.get("recipient_first_name") or ""),
                                            extra_contacts=[item.get("agent_phone") or ""])
    if item.get("track") != "partner" and not state_block(item, body, now=now):
        body = policy.seller_copy(body, item.get("state"), touch_one=item.get("kind") in followups.OPENERS and not item.get("in_reply_to"))
    healthy = [a.id for a in load_accounts() if not pause_active(st, now, a.id)]
    if convo := conversation.refused(conversation.gate_item(item, body, now, mailbox=account.id, healthy_mailboxes=healthy)):
        return {"action": "wait", "why": convo, "account": account.id}
    from engine.deal_controls import cold_prospect_hold
    if item.get("track") != "partner" and (reason := cold_prospect_hold(item["subject"], body)):
        return {"action": "refused", "why": reason, "account": account.id}
    issue = policy.cold_error(item["subject"],body)
    if item.get("track") != "partner" and not policy.seller_allowed(item.get("state"), now, attorney_cleared=item.get("attorney_cleared")):
        issue = state_block(item, body, now=now) or "blocked state for seller acquisition"
    if issue:
        st["skipped"][key] = issue
        save_state(st)
        log(f"REFUSED at the send step {item.get('street')}: {issue}")
        return {"action":"refused","why":issue,"account":account.id}
    lane_rows = (row for row in st.get("sends", ()) if (row.get("kind") in followups.STAGES) == bool(stage))
    if not (unanswered_followup_hours(now) if stage else policy.open_now(item, now)) or not mailbox_pool.domain_room(account.user, item["to"], lane_rows, now):
        return {"action": "refused", "why": issue or "local hours or domain limit", "account": account.id}
    verdict = recipient_verdict(item)
    if verdict == VERDICT_SAFE and VERIFY_AT_SEND and fragile_cap(st, account, now) is not None:
        from engine import email_verifier                 # v6.1 item 5: a fragile mailbox writes only to an address verified patiently now
        try:
            fresh = email_verifier.verify(str(item.get("to") or ""), patient=True)["verdict"]
        except Exception:                                # noqa: BLE001 - can't tell = not verified
            fresh = "UNVERIFIED"
        if fresh != VERDICT_SAFE:
            return {"action": "refused", "street": item.get("street"), "account": account.id,
                    "why": f"fragile mailbox: address not verified now ({fresh}); a healthy mailbox may send it"}
    if verdict != VERDICT_SAFE:
        reason = f"{RECIPIENT_SKIP}{verdict}"
        st.setdefault("skipped", {})[key] = reason
        save_state(st)
        log(f"SKIP {item.get('street')} via {account.id}: {reason}")
        return {"action": "refused", "street": item.get("street"), "why": reason, "account": account.id}
    if not mailbox_pool.ready(account, st, now):
        acct_state(st, account.id)["next_send_after"] = utc_iso(now + timedelta(minutes=5))
        save_state(st)
        return {"action": "wait", "why": "sending mailbox domain authentication", "account": account.id}
    blocked = state_block(item, body, now=now)                           # the last line of defence, on the FINAL body: a blocked state, or a state whose required
    if blocked:                                                 # disclosure (Indiana's sentence + legal name) is missing, never reaches SMTP
        st["skipped"][key] = blocked
        save_state(st)
        log(f"REFUSED at the send step {item.get('street')}: {blocked}")
        return {"action": "refused", "street": item.get("street"), "why": blocked, "account": account.id}
    msg, mid = build_message(item["to"], item["subject"], body, in_reply_to=item.get("in_reply_to"), **_kw(account))
    identity = property_fields(item)
    rec = {"timestamp": utc_iso(now), "to": item["to"], "subject": item["subject"], "street": item["street"],
           "state": item.get("state"), "item": key, "message_id": mid, "status": "sending",
           "track": "partner" if item.get("track") == "partner" else "deal", "account": account.id, **identity}
    rec["sender_domain"] = account.user.rpartition("@")[2].lower()
    for field in ("lead_id", "thread_id"):
        if item.get(field):
            rec[field] = item[field]
    if rec["track"] == "deal" and (first := recipient_first_name(item)):
        rec["recipient_first_name"] = first
    if item.get("company"):
        rec["company"] = item["company"]
    if item.get("kind"):
        rec["kind"] = item["kind"]
        rec["touch2_of"] = item.get("touch2_of") or item.get("in_reply_to")
        rec["street_key"] = item.get("street_key")
    try:
        why = suppression_reason(item["to"], now)               # a stop request that arrived after this item was picked
        if why:
            raise DispatchBlocked(why)
        intent = outbox_add(message_id=mid, mailbox=account.id, recipient=item["to"], kind="cold", now=now, canonical_property_id=identity.get("canonical_property_id"),
                            subject=item["subject"], item=key,
                            extra={"followup": {k: rec[k] for k in ("kind", "touch2_of", "lead_id", "thread_id", "street", "state", "city", "zip", "canonical_property_id") if rec.get(k)}} if stage else None)
    except DispatchBlocked as exc:
        log(f"REFUSED at the send step {item.get('street')}: {exc}")
        return {"action": "refused", "street": item.get("street"), "why": str(exc), "account": account.id}
    st["sends"].append(rec)
    st["idle_check_after"] = None
    save_state(st)                                             # intent and record on disk BEFORE the network call
    try:
        with dispatch_guard(item["to"], now):
            send_smtp(msg, **_kw(account))
    except DispatchBlocked as exc:
        st["sends"].remove(rec)
        outbox_update(intent["intent_id"], now, status="CONFIRMED_FAILED", last_error=str(exc)[:120])
        save_state(st)
        log(f"REFUSED at the last check {item.get('street')}: {exc}")
        return {"action": "refused", "street": item.get("street"), "why": str(exc), "account": account.id}
    except Exception as exc:                                    # noqa: BLE001
        text = f"{type(exc).__name__}: {mail.redact(str(exc))}"
        if classify_send_failure(exc) == "ambiguous":
            if isinstance(exc, (smtplib.SMTPServerDisconnected, TimeoutError, ConnectionError)):
                with contextlib.suppress(Exception):
                    if sent_has_message_id(mid, **_kw(account)):    # the line dropped AFTER Gmail took it
                        return commit_sent(item, st, rec, now, rng, intent=intent)
            rec["status"] = "ambiguous"
            outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING", last_error=type(exc).__name__,
                          next_check_at=utc_iso(now + timedelta(seconds=RECONCILE_BACKOFF[0])))
            if not stage:
                _pace(st, rec_account(rec), now, rng)
            acct_state(st, account.id)["last_smtp_accept"] = utc_iso(now)
            save_state(st)
            log(f"SEND UNCONFIRMED {item['street']} via {account.label}: {type(exc).__name__}; checking Gmail Sent, never re-sending", "warning")
            return {"action": "ambiguous", "street": item["street"], "why": text[:200], "account": account.id}
        st["sends"].remove(rec)
        outbox_update(intent["intent_id"], now, status="CONFIRMED_FAILED", last_error=type(exc).__name__)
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
    return commit_sent(item, st, rec, now, rng, intent=intent)


def _pace(st: dict[str, Any], acct_id: str, now: datetime, rng: random.Random | None) -> None:
    """The random 8-12 minute gap of this mailbox (and the short global gap between any two sends)."""
    gap = next_gap_seconds(rng)
    state = acct_state(st, acct_id)
    state["next_send_after"] = utc_iso(now + timedelta(seconds=gap))                  # this mailbox: 8-12 minutes
    state.setdefault("first_send", now.astimezone(ET).strftime("%Y-%m-%d"))          # the pool warm-up ramp counts days from here
    multi = len(load_accounts()) > 1
    st["next_send_after"] = utc_iso(now + timedelta(seconds=(rng or random).uniform(*GLOBAL_GAP_SECONDS) if multi else gap))


def commit_sent(item: dict[str, Any], st: dict[str, Any], rec: dict[str, Any], now: datetime, rng: random.Random | None = None,
                log_path: Path = LOG_PATH, intent: dict[str, Any] | None = None) -> dict[str, Any]:
    rec["status"] = "sent"
    rec["timestamp"] = utc_iso(now)
    acct_id = rec_account(rec)
    if rec.get("kind") not in followups.STAGES:
        _pace(st, acct_id, now, rng)
    acct_state(st, acct_id)["last_smtp_accept"] = rec["timestamp"]
    _mark_touch2(st, rec)
    save_state(st)                                              # 1. the state file, atomically, right after SMTP accepts
    if intent:
        outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=utc_iso(now))
    _append_log(_log_entry(rec), log_path)                      # 2. the operator's log
    conversation.outbound_email(item["to"], item.get("body") or "", kind=conversation.item_kind(item), mailbox=acct_id, street=item.get("street") or "",
                                canonical=rec.get("canonical_property_id") or "", message_id=rec["message_id"], now=now,
                                name=recipient_first_name(item), phone=item.get("agent_phone") or "")
    log(f"SENT {item['street']} ({item.get('state')}) -> {item['to']} via {acct_id}")
    tm.record("send", event_ts=now, mailbox_id=acct_id, channel="email", dedupe=f"send:{tm.mid_key(rec['message_id'])}",
              **tm.fields_from_item({**item, "state": item.get("state") or rec.get("state"), "track": rec.get("track"), "kind": item.get("kind"),
                                     "canonical_property_id": rec.get("canonical_property_id")},
                                    normalized_street=normalize_street(item.get("street_key") or item.get("street"))))
    from engine import bandit_optimizer
    bandit_optimizer.log("sent", item, rec.get("touch2_of") or rec["message_id"], rec["message_id"], now)
    return {"action": "sent", "street": item["street"], "to": item["to"], "message_id": rec["message_id"], "account": acct_id}


def resolve_pending(st: dict[str, Any], now: datetime, log_path: Path = LOG_PATH) -> int:
    """At start-up: every send a dead process left unfinished becomes an unconfirmed intent and is looked up in Gmail Sent. Returns how many were settled."""
    return reconcile_outbox(now, st, startup=True, log_path=log_path)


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
_SOFT = re.compile(r"\b4\.\d\.\d\b|did not accept our requests to connect|misconfigured", re.I)
# a full inbox (552 5.2.2 / 452 4.2.2 / over quota) is temporary: 7 days of backoff, never counted toward a bounce pause
_FULL = re.compile(r"\b[45]\.2\.2\b|mailbox (?:is )?full|inbox (?:is )?full|over quota|quota exceeded", re.I)
FULL_BACKOFF_DAYS = 7
_DELAY = re.compile(r"(?i)delivery status notification \(delay\)|delivery incomplete|action:\s*delayed|will retry")


def strip_quoted(text: str, limit: int = 1500) -> str:
    cut = _QUOTE_CUT.search(text or "")
    body = (text[:cut.start()] if cut else text or "").strip()
    return re.sub(r"\n{3,}", "\n\n", body)[:limit]


def classify_bounce(text: str, subject: str = "") -> tuple[str, str]:
    """(kind, code): "delay" (not a bounce), "block" (Google's own), "full" (mailbox full: 7-day backoff), "soft" (not counted), "hard" (counts; permanent)."""
    full = f"{subject}\n{text}"
    if _DELAY.search(full) and not re.search(r"(?i)action:\s*failed|wasn'?t delivered|undeliverable|failure", full):
        return "delay", ""
    code = cold_guard.google_block_code(full)
    if code:
        return "block", code
    if _FULL.search(full) and not mail.hard_bounce_text(full):
        return "full", "5.2.2" if "5.2.2" in full else "4.2.2" if "4.2.2" in full else ""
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


# Silent stop requests (no footer asks for these words): STOP / UNSUBSCRIBE / CANCEL / QUIT, and natural answers to our opt-out sentence
_OPT_OUT_PHRASE = re.compile(r"(?i)^\W*(?:stopall|cancel|quit|end|revoke|opt[- ]?out)\W*$|\b(?:i(?:'d| would) rather you (?:not|didn'?t) (?:e-?mail|contact|text|write)|"
                             r"(?:please\s+)?(?:do\s*not|don'?t) (?:e-?mail|text) (?:me|us)\b|stop (?:e-?mailing|texting|contacting) (?:me|us)\b)|"
                             r"^\W*(?:yes\W+)?please\s+(?:do\s*n.?o?t|stop)\W*$")
_OPT_OUT_REPLY = re.compile(r"(?i)^\W*(?:please\s+)?(?:no\s+more|unsubscribe|stop(?=[.!?]|\s*$|[ \t]*\n)|"
                            r"stop\s+(?:e-?mailing|contacting|sending|writing|texting|calling)|remove\s+me|"
                            r"take\s+me\s+off|do\s*n.?o?t\s+(?:contact|e-?mail|write)(?!\s+(?:the|my|our|her|his|their)\b)|don'?t\s+(?:contact|e-?mail|write)(?!\s+(?:the|my|our|her|his|their)\b))\b")


_OPT_OUT_LAST = re.compile(r"(?i)^\W*(?:please\s+)?(?:no\s+more|unsubscribe|stop(?:\s+(?:e-?mailing|contacting|texting|sending|writing|calling)(?:\s+me)?)?|remove\s+me(?:\s+from.*)?|"
                           r"take\s+me\s+off.*|do\s*n.?o?t\s+(?:contact|e-?mail|text|call|write)(?:\s+me)?)\W*$")


def is_opt_out(theirs: str) -> bool:
    """A reply whose NEWEST words are an opt-out: it begins with a stop request ("no more", "unsubscribe", "stop emailing me", "remove me", a bare "cancel" / "quit"), or ends with a short
    line that is nothing but one ("Send it over.\nStop"): a later "stop" supersedes an earlier "send it". The text is the newest human segment (quoted history and signature
    already cut by the caller)."""
    t = (theirs or "").strip()
    if _OPT_OUT_REPLY.search(t[:200]) or _OPT_OUT_PHRASE.search(t[:200]):
        return True
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    return bool(lines) and len(lines[-1]) <= 60 and bool(_OPT_OUT_LAST.match(lines[-1]))


# v5.6: a seller / listing-agent reply that ends the conversation. "stop wasting my time" and "not interested" count only when the message asks nothing
# and sets no condition ("Not interested at that price, what else do you have?" is a negotiation, not a stop).
_HARD_STOP_WORDS = re.compile(r"(?i)\bstop wasting (?:my|our) time\b|\bnot interested\b")     # "no more" / "remove me": is_opt_out (leading or last line)
_HARD_STOP_CONDITION = re.compile(r"(?i)\b(?:unless|if|but|except|at (?:that|this|your|the) (?:price|number|amount)|for (?:that|this) (?:price|number))\b")


_UNSUB_SUBJECT = re.compile(r"(?i)^\s*(?:re:\s*)?(?:no\s*more|unsubscribe(?:\s+me)?|remove\s+me|opt[\s-]*out|stop)\s*[.!]*\s*$")
_UNSUB_BODY = re.compile(r"(?i)automatically generated by (?:mail(?:\.app)?|apple mail|gmail|outlook)[^\n]{0,80}unsubscribe"
                         r"|this message was (?:automatically )?(?:generated|sent) to unsubscribe|^\s*unsubscribe\s*$", re.M)


def is_unsubscribe_request(subject: str, body: str = "") -> bool:
    """v6.0 item 13: a List-Unsubscribe request (our mailto carries the subject "no more"; Apple Mail / Gmail one-click send "unsubscribe" with a
    generated body and often an Auto-Submitted header, which the auto-reply filter used to drop). Read from the subject alone, or the
    generated body; honored for that sender at once, globally."""
    return bool(_UNSUB_SUBJECT.match(subject or "")) or bool(_UNSUB_BODY.search((body or "")[:600]))


def is_hard_stop(theirs: str) -> bool:
    """An explicit opt-out (is_opt_out), or "stop wasting my time" / "no more" / "remove me" / "not interested" with no question and no condition."""
    from core import opt_out as _oo                                       # v6.7: "not interested in discounting" is a negotiation, not a stop
    t = _oo.scrub(theirs or "").strip()
    if is_opt_out(t):
        return True
    return bool(_HARD_STOP_WORDS.search(t)) and "?" not in t and not _HARD_STOP_CONDITION.search(t)


def mark_deal_dead(*, sender: str = "", street: str = "", canonical: str | None = None, reason: str, now: datetime) -> int:
    """v5.6: the deal ledger (stage DEAD, pending actions superseded) and the thread-status ledger ("dead") for the house this person wrote about.
    Matched by the agent's address (Gmail dots / +tags ignored) or the street. Returns how many deals were marked."""
    from engine import deal_ledger, desk_state
    who = normalize_counterparty(sender) if sender else ""
    key = normalize_street(street) if street else ""
    marked = 0
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        for deal in data["deals"].values():
            if not ((who and normalize_counterparty(deal.get("agent_email")) == who) or (key and normalize_street(deal.get("street")) == key)):
                continue
            if deal.get("stage") != "DEAD":
                marked += 1
            deal.update(stage="DEAD", priority=9, dead_reason=reason, dead_at=now.isoformat())
            for action in (deal.get("actions") or {}).values():
                if action.get("status") == "pending":
                    action["status"] = "superseded"
    if street:
        set_thread_status(street, "dead", reason, "reply", canonical=canonical)
    return marked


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
    entries = [a for a in (str(a or "").strip().lower() for a in addresses) if a and "@" in a]
    entries += [d for d in (f"@{str(d).strip().lower().lstrip('@')}" for d in domains) if len(d) > 1]
    numbers = [n for n in (gv.norm_phone(p) for p in phones) if n and not hra.is_operator_phone(n)]

    def apply(target: dict[str, Any]) -> int:
        added = 0
        dnc = target.setdefault("do_not_contact", [])
        have = {str(e).strip().lower() for e in dnc}
        for e in entries:
            if e not in have:
                dnc.append(e)
                have.add(e)
                added += 1
        book = target.setdefault("do_not_contact_phones", [])
        for n in numbers:
            if n not in book:
                book.append(n)
                added += 1
        if target.get("dnc_removed"):                           # a new stop request beats an earlier --undnc of the same address
            target["dnc_removed"] = [e for e in target["dnc_removed"] if str(e).strip().lower() not in set(entries)]
        if added:
            target.setdefault("suppression_log", []).append({"ts": utc_iso(now), "reason": reason, "new": added})      # counts and a reason code only
            target["suppression_log"] = target["suppression_log"][-200:]
        return added

    if not save:
        return apply(st)
    with file_lock("state"):                                    # the ledger on disk first (another process may be mid-cycle), then this caller's copy
        disk = load_state()
        on_disk = apply(disk)
        if on_disk:
            atomic_write_json(STATE_PATH, disk)
        in_memory = apply(st)
    return max(on_disk, in_memory)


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


VOICE_SENT_FILE = "gv_sent_voice.json"           # v5.6: {phone10: [street matches]} built from our own Voice texts in Gmail Sent (no text kept)
VOICE_SENT_REFRESH_MINUTES = 60
VOICE_SENT_DAYS = 60
VOICE_SENT_MAX = 150                              # newest Voice texts read per mailbox


def read_voice_sent(account: Account | None = None, days: int = VOICE_SENT_DAYS) -> list[tuple[str, str]]:
    """Our own Google Voice texts in one mailbox's Gmail Sent (read-only, BODY.PEEK): [(relay To address, the first 2,000 characters we wrote)]. Only the
    caller's street match is kept; the words are never stored."""
    conn, _user = imap_connect(account) if account else imap_connect()
    out: list[tuple[str, str]] = []
    try:
        typ, _ = conn.select(f'"{_sent_folder(conn)}"', readonly=True)
        if typ != "OK":
            return out
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
        typ, data = conn.search(None, "SINCE", since, "TO", gv.RELAY_DOMAIN)
        ids = (data[0].split() if typ == "OK" and data and data[0] else [])[-VOICE_SENT_MAX:]
        for mid in ids:
            typ, parts = conn.fetch(mid, "(BODY.PEEK[HEADER.FIELDS (TO)] BODY.PEEK[TEXT]<0.2000>)")
            if typ != "OK":
                continue
            blobs = [p[1] for p in parts or [] if isinstance(p, tuple) and len(p) >= 2]
            if len(blobs) < 2:
                continue
            to = email.utils.parseaddr(str(_header_message(blobs[0]).get("To") or ""))[1].lower()
            if to.endswith("@" + gv.RELAY_DOMAIN):
                out.append((to, blobs[1].decode("utf-8", "replace")))
    finally:
        try:
            conn.logout()
        except Exception:                                      # noqa: BLE001 - a logout failure changes nothing
            pass
    return out


def voice_sent_book(book: dict[str, dict[str, Any]], now: datetime, *, refresh: bool = True) -> dict[str, list[dict[str, str]]]:
    """{phone10: [match]} from our own Voice texts in every mailbox's Sent, rebuilt at most hourly (`gv_sent_voice.json`: numbers and street keys only).
    A mailbox that can't be read adds nothing; a failed rebuild keeps the last good copy."""
    path = DROPS / VOICE_SENT_FILE
    cached = read_json(path, {})
    cached = cached if isinstance(cached, dict) else {}
    built = parse_iso(cached.get("built_at"))
    if not refresh or (built and now - built < timedelta(minutes=VOICE_SENT_REFRESH_MINUTES)):
        return dict(cached.get("phones") or {})
    sent: list[tuple[str, str]] = []
    read_any = False
    for account in load_accounts():
        try:
            sent += read_voice_sent(account)
            read_any = True
        except Exception as exc:                               # noqa: BLE001 - a mailbox we can't read adds nothing
            log(f"voice sent history: {account.id} unreadable ({type(exc).__name__})")
    if not read_any:
        return dict(cached.get("phones") or {})
    phones = gv.sent_voice_book(sent, book, normalize=normalize_street)
    atomic_write_json(path, {"built_at": utc_iso(now), "phones": phones})
    return phones


def voice_fallbacks(book: dict[str, dict[str, Any]], now: datetime, *, refresh: bool = False) -> list[tuple[str, dict[str, list[dict[str, str]]]]]:
    """v5.6: where a text that names no house is looked up before it is called unattributed: our sent Voice history, then agent phones on file.
    `refresh=False` (inside the gv lock) reads only the cached Sent history; process_voice refreshes it before taking the lock."""
    return [("sent_voice", voice_sent_book(book, now, refresh=refresh)), ("agent_phone", gv.agent_phone_book(book, normalize=normalize_street))]


CALL_NOW_FILE = "call_now_alerts.json"            # v5.6: (phone, house) -> the open [CALL-NOW] alert of the last 6 hours


def call_now_gate(*, phone: str, house: str, text: str, subject: str, now: datetime) -> tuple[str, dict[str, Any]]:
    """"new" (send the alert), "append" (a later text: a Re: note in the same thread, no push) or "duplicate" (the same text again: nothing)."""
    path = DROPS / CALL_NOW_FILE
    with file_lock("call_now"):
        store = read_json(path, {})
        store = store if isinstance(store, dict) else {}
        verdict, rec = hra.call_now_gate(store, phone=phone, house=house, text=text, subject=subject, now=now)
        atomic_write_json(path, store)
    return verdict, rec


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
    if phone and not quiet:                                    # v5.6: an unknown number -> refresh our Voice Sent history now, outside the gv lock (IMAP)
        try:
            pre = gv.load(GV_PATH)
            if not gv.is_ignored(pre, phone) and not gv.book_from(pre, load_partner_queue()).get(phone):
                voice_sent_book(book, now)
        except Exception as exc:                               # noqa: BLE001 - a lookup failure leaves the text unattributed, as before
            log(f"voice sent history: refresh failed ({type(exc).__name__})")
    with file_lock("gv"):
        store = gv.load(GV_PATH)
        if gv.is_ignored(store, phone):                         # a number the operator marked personal: not read further, not recorded, not alerted
            return {"mid": mid, "kind": vk, "phone": phone, "how": "ignored", "matches": [], "new": False, "name": name, "ignored": True}
        if phone and mid and vk == "text":
            from engine import sms_transport
            sms_transport.ingest(phone,theirs,mid,when)
        att = gv.attribute(phone=phone, name=name, text=theirs, phone_book=gv.book_from(store, load_partner_queue()), recipients=book, normalize=normalize_street,
                           fallbacks=lambda: voice_fallbacks(book, now))
        deals = [m for m in att.matches if not m.get("partner")]
        if phone and att.how in ("name", "text", "sent_voice", "agent_phone"):
            for m in deals:                                     # v7.3: a street-only match links the HOUSE to the number, never the agent
                tp = gv.third_party(m)
                gv.link(store, phone, street_key=m["street_key"], street=m["street"], to="" if tp else m["to"], name="" if tp else m.get("name", ""),
                        src="text" if tp else att.how)
        new = gv.record(store, mid=mid, ts=when, phone=phone, kind_=vk, how=att.how or "none", matches=att.matches)
        if phone:                                                   # v6.6: a Voice text / voicemail is part of the person's one conversation
            conversation.record(phone, channel="gv", direction="in", text=theirs, message_id=mid, ts=when,
                                street=(att.matches[0].get("street") if len(att.matches) == 1 else "") or "",
                                link_to=[m["to"] for m in gv.sender_matches(att.matches) if m.get("to")] if len(att.matches) == 1 else [])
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
    out["stop"] = [m["to"] for m in gv.sender_matches(att.matches) if m.get("to") and "@" in m["to"]] if stop else []
    if quiet:                                                       # a back-fill: marks are applied, nothing is alerted, the state is not rewritten (the CLI says what to run)
        return out
    already = is_suppressed(st, *[m["to"] for m in gv.sender_matches(att.matches) if m.get("to")], domain=False) or bool(
        phone and phone in (st.get("do_not_contact_phones") or []))
    if stop_text:                                                   # recorded and SAVED before any alert exists: a later "stop" supersedes an earlier "send it"
        suppress_global(st, addresses=out["stop"], phones=[phone] if phone else [], reason="opt_out:text", now=now)
        log(f"OPT-OUT by text from {gv.fmt_phone(phone or '')}: {len(out['stop'])} address(es) and the number added to do-not-contact; no [CALL-NOW]")
        tm.record("opt_out", event_ts=now, channel="sms", mailbox_id=mailbox.partition("@")[0] if mailbox else None, dedupe=f"optout:{tm.mid_key(mid)}",
                  thread_key=tm.thread_key(normalize_street(next((m.get("street") for m in att.matches if m.get("street")), ""))))
    if HOT_ALERTS and alert_ok and not stop_text and not already:
        streets = [m["street"] for m in att.matches if m.get("street")]
        place = (streets[0] if len(streets) == 1 else f"{len(streets)} houses ({streets[0]} ...)") if streets else ("buyer text" if att.attributed else "unattributed text")
        who = name or next((m.get("name") for m in gv.sender_matches(att.matches) if m.get("name")), "") or gv.fmt_phone(phone or "") or "unknown number"
        reasons = (["left you a voicemail"] if vk == "voicemail" else ["texted you"]) + hot_signal(theirs)
        partner = bool(att.matches) and all(m.get("partner") for m in att.matches)
        subj, body = hra.build_call_now(street=place, sender_name=who, sender=f"{gv.fmt_phone(phone or '')} by Google Voice", reasons=reasons, text=theirs, mailbox=mailbox,
                                        phones=[gv.fmt_phone(phone)] if phone else [], hub=str((book.get(deals[0]["to"]) or {}).get("hub") or "") if deals else "", partner=partner)
        if not att.attributed:
            body += (f"\n\nNobody matched this number, name or text. If it is an agent we wrote to, link it so Touch 2 stays quiet and the next text is recognised:\n"
                     f"  python scripts/national_autopilot.py --gv-link \"{gv.fmt_phone(phone or '')}\" --street \"<their street>\"")
        if att.matches and not gv.sender_matches(att.matches):
            body += ("\n\nThis number is NOT the listing agent on file: the text names the house, so it is someone else on the deal (title, the "
                     "seller, a co-agent or a buyer). Check the number before you call.")
        elif att.how != "phone":
            how_words = {"name": "the contact name", "text": "what the text says", "sent_voice": "our own earlier Voice text to this number",
                         "agent_phone": "the agent's phone on file (listing / e-mail signature)"}.get(att.how, att.how)
            body += f"\n\n(Matched by {how_words}; the number is now linked to it.)"
        verdict, rec = call_now_gate(phone=phone or who, house=", ".join(streets) or place, text=theirs, subject=subj, now=now)
        out["call_now"] = verdict
        if verdict != "new":                                   # v5.6: one alert per (phone, house) per 6 h; a new text joins it
            if verdict == "append":
                summarize(*hra.appended_call_now(rec, sender_name=who, text=theirs, when_label=when.astimezone(ET).strftime("%-I:%M %p ET")))
            return out
        summarize(subj, body)
        notify_desktop(f"CALL NOW: {place}", f"{who} {'; '.join(reasons)}" + (f". Call {gv.fmt_phone(phone)}" if phone else ""))
        log_hot("VOICE", place, mailbox.partition("@")[0], reasons)
        if competing_deadline(theirs):
            reasons = [*reasons, "competing-offer deadline"]
        push_hot(mid=mid, mailbox=mailbox or "primary", partner=partner, state="", reasons=reasons)
    return out


def match_inbound(st: dict[str, Any], book: dict[str, dict[str, Any]], sender: str, refs: str, subject: str, text: str = "",
                  log_path: Path = LOG_PATH) -> dict[str, Any] | None:
    """Which send is this message an answer to? {"who": recipient address, "info": record facts, "candidates": [streets] when it can't be told}, or None
    when it is not ours. Order: the RFC thread headers (our exact Message-ID in In-Reply-To / References); then the one house this sender was written
    about (Gmail dots and +tags ignored), narrowed by a street in the subject or their words; then a street in the subject. Two houses that stay possible
    are never guessed between."""
    records = [r for r in all_sends(st, log_path) if r.get("to") and (_is_sent_status(str(r.get("status") or "")) or str(r.get("status") or "").startswith("bounced"))]
    by_mid = {str(r.get("message_id") or "").strip(): r for r in records if r.get("message_id")}
    sender_norm = normalize_counterparty(sender)

    def info_of(rec: dict[str, Any]) -> dict[str, Any]:
        to = str(rec.get("to") or "").lower()
        base = dict(book.get(to) or {})
        base.update({"subject": rec.get("subject") or base.get("subject") or "", "street": rec.get("street") or street_of_subject(rec.get("subject")),
                     "ts": rec.get("timestamp") or rec.get("ts") or "", "track": "partner" if is_partner(rec) else "deal"})
        for k in ("state", "zip", "city", "county", "canonical_property_id"):
            if rec.get(k):
                base[k] = rec[k]
            elif k == "canonical_property_id":
                base.pop(k, None)
        return base

    def house(rec: dict[str, Any]) -> str:
        return property_key({**rec, "street": rec.get("street") or street_of_subject(rec.get("subject"))})

    def pick(cands: list[dict[str, Any]], who_default: str) -> dict[str, Any] | None:
        houses: dict[str, dict[str, Any]] = {}
        for r in cands:
            houses[house(r)] = r                                # the latest record of each house
        # records of the same street where one has no canonical id are the same house
        for key in [k for k in houses if "|" not in k]:
            if any("|" in other and other.split("|")[2] == key for other in houses):
                houses.pop(key)
        if len(houses) > 1:
            for words in (subject, text):
                named = [r for r in houses.values() if street_in(words, normalize_street(r.get("street") or street_of_subject(r.get("subject"))))]
                if len(named) == 1:
                    houses = {house(named[0]): named[0]}
                    break
        if len(houses) == 1:
            rec = next(iter(houses.values()))
            who = sender if sender in book else str(rec.get("to") or "").lower()
            return {"who": who, "info": info_of(rec), "candidates": []}
        if houses:
            streets = sorted({str(r.get("street") or street_of_subject(r.get("subject"))) for r in houses.values()})
            latest = list(houses.values())[-1]
            info = info_of(latest)
            info.pop("canonical_property_id", None)
            info["street"] = ""
            return {"who": who_default, "info": info, "candidates": streets}
        return None

    tokens = re.findall(r"<[^<>\s]+>", refs or "")
    tokens = tokens[:1] + tokens[:0:-1]                          # In-Reply-To (given first), then References from the newest back
    for mid in tokens:                                           # In-Reply-To is given first, then References: take the most specific that is ours
        rec = by_mid.get(mid)
        if rec is not None:
            who = sender if sender in book else str(rec.get("to") or "").lower()
            return {"who": who, "info": info_of(rec), "candidates": []}
    from engine.auto_negotiator import subject_key
    mine = [r for r in records if normalize_counterparty(r.get("to")) == sender_norm]
    exact = [r for r in mine if subject_key(r.get("subject")) and subject_key(r.get("subject")) == subject_key(subject)]
    if exact:
        return pick(exact, sender)
    named_mine = [r for r in mine if not is_partner(r) and street_in(subject, normalize_street(r.get("street")))]
    if named_mine:
        return pick(named_mine, sender)
    if sender in book and subject_key(book[sender].get("subject")) == subject_key(subject) and subject_key(subject):
        return {"who": sender, "info": dict(book[sender]), "candidates": []}
    named = [r for r in records if not is_partner(r) and street_in(subject, normalize_street(r.get("street") or street_of_subject(r.get("subject"))))]
    if named:
        return pick(named, sender)
    for addr, info in book.items():
        if info.get("track") != "partner" and street_in(subject, normalize_street(info.get("street"))):
            return {"who": addr, "info": dict(info), "candidates": []}
    return None


# A competing-offer deadline is the one reply that cannot wait for the evening: the agent is collecting offers now.
_COMPETING = re.compile(r"(?i)highest (?:and|&) best|best (?:and|&) final|multiple offers|competing offer|other offers? (?:on the table|coming|in)|"
                        r"offers? (?:are |is )?due|offer deadline|deadline (?:for|to submit) (?:all )?offers|all offers (?:must be )?(?:in|submitted) by")


def competing_deadline(text: str) -> bool:
    return bool(_COMPETING.search(" ".join(str(text or "").split())))


def push_hot(*, mid: str, mailbox: str, partner: bool, state: str, reasons: list[str]) -> None:
    """One phone push per hot reply. No name, address or number: those stay in the [CALL-NOW] e-mail."""
    deadline = "competing-offer deadline" in reasons
    who = "buyer" if partner else f"{state} seller-side".strip()
    push_notify.send_push("Competing-offer deadline" if deadline else "Hot reply: call now",
                          f"A {who} reply is in mailbox {mailbox.partition('@')[0] or 'primary'}: {'; '.join(reasons)}. Details are in your [CALL-NOW] e-mail.",
                          priority="urgent" if deadline else "high", dedup_key=f"hot:{hashlib.sha1((mid or mailbox + '|'.join(reasons)).encode()).hexdigest()[:20]}",
                          click_url=push_notify.gmail_search("CALL-NOW"), tags=["telephone_receiver"])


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
        from engine.auto_negotiator import gmail_imap, imap_scoped_search
        since = (now - timedelta(days=3)).strftime("%d-%b-%Y")
        if cursor is None:
            typ, data = (imap_scoped_search(conn, 3, since, tail=True) if gmail_imap(conn)
                         else conn.uid("search", None, "ALL"))
            if typ != "OK":
                raise OSError("IMAP inbox search failed")
            uids = [int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else [])]
            slot.update({"validity": validity, "last_uid": max(uids) if uids else 0})
            return counts
        if slot.get("validity") != validity:
            # v8.3.1: a UIDVALIDITY change (Gmail rebuild / mailbox recreation) used to reset the cursor to the newest UID,
            # silently skipping every reply already sitting in the mailbox. Process the bounded 3-day window instead.
            typ, data = (imap_scoped_search(conn, 3, since, tail=True) if gmail_imap(conn)
                         else conn.uid("search", None, "ALL"))
            if typ != "OK":
                raise OSError("IMAP inbox search failed")
            recovered = sorted(int(x) for x in (data[0].split() if typ == "OK" and data and data[0] else []))
            slot["validity"] = validity
            slot["last_uid"] = max(0, recovered[0] - 1) if recovered else 0
            slot["recovered_uids"] = len(recovered)
            cursor = slot["last_uid"]
        uid = f"{int(cursor) + 1}:*"
        typ, data = (imap_scoped_search(conn, 3, since, "UID", uid, tail=True) if gmail_imap(conn)
                     else conn.uid("search", None, f"UID {uid}"))
        if typ != "OK":
            raise OSError("IMAP inbox search failed")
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
            found = None if is_bounce else match_inbound(st, book, sender, refs, subject)
            if not is_bounce and is_unsubscribe_request(subject):     # v6.0 item 13: suppress at once, before the auto-reply filter, body unread
                who = (found or {}).get("who") or ""
                suppress_global(st, addresses={a for a in (sender, who) if a}, domains=(), reason="opt_out:list_unsubscribe", now=now)
                ustreet = ((found or {}).get("info") or {}).get("street") or ""
                if found and ustreet and ((found or {}).get("info") or {}).get("track") != "partner":
                    mark_deal_dead(sender=who or sender, street=ustreet, canonical=found["info"].get("canonical_property_id"),
                                   reason="opt_out:list_unsubscribe", now=now)
                counts["opt_outs"] = counts.get("opt_outs", 0) + 1
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                log(f"OPT-OUT {sender}: list-unsubscribe request, added to do-not-contact")
                return
            if not (is_bounce or found):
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
                    if kind in ("hard", "block", "full"):       # a global quarantine / backoff (read by every mailbox): saved NOW
                        save_state(st)
                    counts["hard"] += 1 if kind == "hard" else 0
                    log(f"BOUNCE {kind} {who}")
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                return
            auto = _AUTO.search(subject) or str(hdr.get("Auto-Submitted") or "").lower().startswith("auto")
            if auto and is_unsubscribe_request("", _text_of(full)):      # v6.0 item 13: a generated unsubscribe is an opt-out, not an auto-reply
                auto = False
                text = "no more"
            if auto:
                counts["auto"] += 1
                if mid:
                    st["replies_seen"][mid] = utc_iso(now)
                return
            theirs = strip_quoted(text)
            found = match_inbound(st, book, sender, refs, subject, theirs) or found
            who, info, candidates = found["who"], found["info"], found["candidates"]
            street = info.get("street") or ("" if candidates else street_of_subject(subject))
            label = street or (f"one of {len(candidates)} houses: {'; '.join(candidates[:4])}" if candidates else street_of_subject(subject))
            partner = info.get("track") == "partner"
            if not partner and street:
                learn_agent_phones(book, who if who in book else sender, theirs, street)
            said = classify_thread_status(theirs)
            if said and street and not partner:
                set_thread_status(street, said, "their reply says so", "reply", canonical=info.get("canonical_property_id"))   # never overwrites the operator's mark
                counts["marked_" + said] = counts.get("marked_" + said, 0) + 1
            hard_stop = not partner and not is_opt_out(theirs) and is_hard_stop(theirs)   # v5.6: "stop wasting my time" / "not interested" on a deal thread
            opted_out = is_opt_out(theirs) or hard_stop
            was_suppressed = is_suppressed(st, sender, who, domain=False) or is_suppressed(load_state(), sender, who, domain=False)   # fresh: another process too
            if opted_out:                                       # CAN-SPAM: honored at once, for EVERY mailbox (the list is by address) and SAVED before any alert is built
                doms = () if hard_stop else opt_out_domains(sender, who)     # and their firm: nobody else at that company is written to either (explicit opt-outs only)
                suppress_global(st, addresses={sender, who}, domains=doms, reason="hard_stop:email" if hard_stop else "opt_out:email", now=now)
                if not partner:                                 # v5.6: the deal is DEAD too, before any alert
                    mark_deal_dead(sender=who or sender, street=street, canonical=info.get("canonical_property_id"),
                                   reason="hard_stop:email" if hard_stop else "opt_out:email", now=now)
                for dom in doms:
                    log(f"OPT-OUT domain @{dom}: added to do-not-contact (not a free-mail or national-franchise domain)")
                counts["opt_outs"] = counts.get("opt_outs", 0) + 1
                log(f"OPT-OUT {sender}: added to do-not-contact")
            try:
                sent_at = email.utils.parsedate_to_datetime(str(hdr.get("Date") or ""))
                sent_at = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                sent_at = now
            fresh = now.astimezone(timezone.utc) - sent_at.astimezone(timezone.utc) <= timedelta(hours=HOT_MAX_AGE_HOURS)
            hot = hot_signal(theirs) if HOT_ALERTS and fresh and not opted_out and not was_suppressed else []
            if HOT_ALERTS and fresh and not opted_out and not was_suppressed and competing_deadline(theirs):
                hot = [*hot, "competing-offer deadline"]
            phones = phones_in(theirs)
            verdict = "new"
            if hot:                                             # the operator should call while the agent is still at the desk: ONE crisp [CALL-NOW] first
                counts["hot"] = counts.get("hot", 0) + 1
                cn_subj, cn_body = hra.build_call_now(street=label, sender_name=hra.display_name(str(hdr.get("From") or ""), sender), sender=sender, reasons=hot, text=theirs,
                                                      mailbox=user, phones=phones, listing_phone=str(info.get("phone") or ""), hub=str(info.get("hub") or ""), partner=partner)
                verdict, cn_rec = call_now_gate(phone=(phones[0] if phones else str(info.get("phone") or "") or sender), house=label, text=theirs,
                                                subject=cn_subj, now=now)            # v5.6: one per (phone, house) per 6 h
                if verdict == "append":
                    summarize(*hra.appended_call_now(cn_rec, sender_name=hra.display_name(str(hdr.get("From") or ""), sender), text=theirs,
                                                     when_label=now.astimezone(ET).strftime("%-I:%M %p ET")))
                hot = hot if verdict == "new" else []
            if hot:
                summarize(cn_subj, cn_body)
                notify_desktop(f"CALL NOW: {label}", f"{'; '.join(hot)}" + (f". Call {phones[0]}" if phones else ""))
                log_hot("PARTNER" if partner else "DEAL", label, user.partition("@")[0], hot)
                push_hot(mid=mid, mailbox=user, partner=partner, state=str(info.get("state") or ""), reasons=hot)
            subj, body = deal_reply_body(label, sender, str(hdr.get("Date") or ""), theirs, info.get("subject", ""),
                                         info.get("ts", ""), tag=PARTNER_TAG if partner else SELF_TAG, mailbox=user, opted_out=opted_out)
            if not primary_mailbox:
                subj = f"{subj} [via {user.partition('@')[0]}]"
            summarize(subj, body)
            counts["replies"] += 1
            tkey = tm.thread_key(normalize_street(street), info.get("canonical_property_id"))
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


def ops_address() -> str:
    """`OPS_MAIL_TO`: legacy env var; operator alerts route to `operator_alert_email()`."""
    from core.config import load_dotenv
    load_dotenv()
    return (os.environ.get("OPS_MAIL_TO") or "").strip()


def operator_alert_email() -> str:
    """Primary inbox for all operator alerts ([APPROVE-REPLY], [CALL-NOW], [OPS], [AUTOPILOT-DAILY])."""
    from core.config import load_dotenv
    load_dotenv()
    return (os.environ.get("OPERATOR_ALERT_EMAIL") or "khatrimaharsh@gmail.com").strip()


def mail_self(subject: str, body: str) -> None:
    from engine.desk_alerts import route
    if not route(subject, body):
        return
    to = operator_alert_email()
    if not to or "@" not in to:
        return
    accounts = load_accounts()
    primary = next((a for a in accounts if a.primary), accounts[0] if accounts else None)
    msg, _mid = build_message(to, subject[:150], body, cold=False, **_kw(primary))
    send_smtp(msg, **_kw(primary))


def regime(now: datetime) -> str:
    """"business" (Monday-Saturday 8:30 AM-6:00 PM ET) or "off" (evenings, nights, Sundays)."""
    n = now.astimezone(ET)
    lo = n.replace(hour=BUSINESS_HOURS[0][0], minute=BUSINESS_HOURS[0][1], second=0, microsecond=0)
    hi = n.replace(hour=BUSINESS_HOURS[1][0], minute=BUSINESS_HOURS[1][1], second=0, microsecond=0)
    return "business" if n.weekday() < 6 and lo <= n < hi else "off"


def poll_due(st: dict[str, Any], now: datetime) -> bool:
    """Every inbox, around the clock: every 5 minutes in business hours, every 15 minutes at night and on Sundays."""
    last = parse_iso(st["poll"].get("last_poll"))
    every = POLL_EVERY if regime(now) == "business" else POLL_EVERY_OFF
    return last is None or now.astimezone(timezone.utc) - last >= every


READ_FAIL_RED = 2                       # consecutive failed authenticated reads of one mailbox before it is RED
READ_STALE_MINUTES = 25                 # inside the 8 AM-9 PM poll window, a mailbox whose last successful authenticated read is older than this is RED


def mailbox_read_health(st: dict[str, Any], now: datetime, accounts: list[Account] | None = None) -> dict[str, dict[str, Any]]:
    """Per mailbox: did its last AUTHENTICATED read succeed? `poll.last_poll` is stamped before the loop (an ATTEMPT), so a mailbox whose login was revoked still looked
    healthy; this reads the per-account checkpoint `tick_poll` writes only after a successful read (`last_auth_read_ok`) and the consecutive failure count."""
    out: dict[str, dict[str, Any]] = {}
    n = now.astimezone(ET)
    continuous = (st.get("runner") or {}).get("mode") == "continuous"     # the 24/7 runner reads at night too
    in_window = continuous or POLL_START <= (n.hour, n.minute) < POLL_END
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


def inbound_messages(account: Account, now: datetime, days: int = 14, *, fresh: bool = False) -> list[dict[str, Any]]:
    """Headers only (BODY.PEEK, read-only) of the last `days` of one mailbox's INBOX **and its Spam folder**: sender, subject, time, Message-ID, a
    kind ("bounce", "auto" = out of office, or "mail") and the folder ("inbox" / "spam"). A reply that Gmail filed as spam is still an answer:
    it must never be bumped as "unanswered". Cached for INBOUND_CACHE_SECONDS. Raises when EITHER folder can't be read (callers then do nothing:
    "can't tell whether they answered" is never "no")."""
    hit = _INBOUND_CACHE.get(account.id)
    if not fresh and INBOUND_CACHE_SECONDS > 0 and hit and time.monotonic() - hit[0] < INBOUND_CACHE_SECONDS:
        return hit[1]
    last_exc: Exception | None = None
    for attempt in range(2):
        conn, _user = imap_connect(account) if not account.primary else imap_connect()
        out: list[dict[str, Any]] = []
        try:
            for folder, label in (("INBOX", "inbox"), (None, "spam")):
                name = "INBOX" if folder else f'"{_spam_folder(conn)}"'
                typ, _ = conn.select(name, readonly=True)
                if typ != "OK":
                    raise RuntimeError(f"could not open the {label} folder read-only")
                since = (now - timedelta(days=days)).strftime("%d-%b-%Y")
                from engine.auto_negotiator import imap_scoped_search
                typ, data = imap_scoped_search(conn, days, since, uid=False)
                if typ != "OK":
                    raise OSError("IMAP inbox search failed")
                ids = data[0].split() if data and data[0] else []
                fields = "FROM SUBJECT DATE MESSAGE-ID AUTO-SUBMITTED IN-REPLY-TO REFERENCES X-FAILED-RECIPIENTS"
                headers = _fetch_headers(conn, ids, fields, strict=True) if fresh else _fetch_headers(conn, ids[-1500:], fields)
                for uid, msg in headers:
                    sender = email.utils.parseaddr(str(msg.get("From") or ""))[1].lower()
                    subject = str(msg.get("Subject") or "")
                    try:
                        when = email.utils.parsedate_to_datetime(str(msg.get("Date") or ""))
                        when = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
                    except (TypeError, ValueError):
                        continue
                    bounce = bool(_REAL_BOUNCE_SENDER.match(sender)) or bool(re.search(r"(?i)delivery status notification|undeliverable|mail delivery", subject))
                    failed = {addr.lower() for _, addr in email.utils.getaddresses(msg.get_all("X-Failed-Recipients", [])) if addr}
                    thread_refs = f"{msg.get('In-Reply-To') or ''} {msg.get('References') or ''}"
                    if fresh and bounce and not failed and not thread_refs.strip():
                        typ, parts = conn.uid("fetch", uid, "(BODY.PEEK[])")
                        if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                            raise OSError("could not verify delivery failure")
                        dsn = email.message_from_bytes(parts[0][1])
                        for payload in dsn.walk():
                            for field in ("Final-Recipient", "Original-Recipient", "X-Failed-Recipients"):
                                failed.update(a.lower() for a in re.findall(r"[\w.+-]+@[\w.-]+", str(payload.get(field) or "")))
                            if payload.get_content_type() in ("text/plain", "text/rfc822-headers") and not failed:
                                payload_text = (payload.get_payload(decode=True) or b"").decode("utf-8", "replace")[:16000]
                                failed.update(a.lower() for a in re.findall(r"[\w.+-]+@[\w.-]+", payload_text))
                            if payload.get("Message-ID") and payload is not dsn:
                                thread_refs += " " + str(payload["Message-ID"])
                    auto = bool(_AUTO.search(subject)) or str(msg.get("Auto-Submitted") or "").lower().startswith("auto")
                    out.append({"from": sender, "subject": subject, "ts": when, "mid": str(msg.get("Message-ID") or "").strip(),
                                "voice_phone": gv.relay_phone(sender, subject) if gv.kind(sender, subject) in ("text", "voicemail") else None,
                                "kind": "bounce" if bounce else "auto" if auto else "mail", "folder": label,
                                "thread": thread_refs, "failed_recipients": failed})
            _INBOUND_CACHE[account.id] = (time.monotonic(), out)
            return out
        except (TimeoutError, OSError, imaplib.IMAP4.abort, ssl.SSLError) as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(0.5)
                continue
            raise
        finally:
            with contextlib.suppress(Exception):
                conn.logout()
    assert last_exc is not None
    raise last_exc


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
    """Drop the stock "A business solicitation from <name>." line (it reads as boilerplate) and rewrite an older robotic opt-out line as
    the plain sentence; the postal address and the opt-out stay, and the trade name goes under the first name.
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

    return hc.configured_footer(hc.branded(hc.plain_opt_out(re.sub(r"\n{3,}", "\n\n", AD_LINE.sub(keep_statutory, body)))))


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
    try:
        raw = read_json(TOUCH2_CONTROL_PATH, None) if TOUCH2_CONTROL_PATH.exists() else None
    except safe_state.StateCorrupt:
        raw = None                                              # fail closed: the default pause below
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
    """First follow-up candidates in the current 48-hour to 14-day window, oldest first.
    A listing already bumped (`touch2_sent`, the send record's `touch2_sent_at`, or any Touch-2 record, even an unfinished "sending" one) never is again."""
    history = followups.FollowupHistory(st)
    now_utc = now.astimezone(timezone.utc)
    out = []
    for r in st["sends"]:
        if r.get("kind") not in followups.OPENERS or is_partner(r) or r.get("status") != "sent":
            continue
        ts = parse_iso(r.get("timestamp"))
        if ts is None:
            continue
        age = now_utc - ts
        if age < followups.MIN_SPACING or age > followups.LOOKBACK:
            continue
        if not followup_recipient_skipped(st, r) and not history.hold_reason(r, now, 2):
            out.append(r)
    return sorted(out, key=lambda r: r["timestamp"])


def recipient_first_name(*records: dict[str, Any]) -> str:
    """Use the lead's contact fields or a saved personal greeting from its opener."""
    for row in records:
        for field in ("recipient_first_name", "first_name", "agent_name", "contact_name"):
            first = hc.first_name(str(row.get(field) or ""), fallback="")
            if first and first.casefold() != "there" and not hc.greeting_problem(f"Hi {first},"):
                return first
    for row in records:
        greeting = re.search(r"(?im)^(?:hi|hello|dear) +([^,\n!?]+),", str(row.get("body") or ""))
        if greeting:
            first = hc.first_name(greeting[1], fallback="")
            if first and first.casefold() != "there" and not hc.greeting_problem(f"Hi {first},"):
                return first
    return ""


def touch2_item(rec: dict[str, Any], qitem: dict[str, Any] | None, *, stage: int = 2) -> dict[str, Any]:
    """The bump as a queue-shaped item: "Re: <the original subject>", the original Message-ID as In-Reply-To / References, the original footer."""
    qitem = qitem or {}
    key = normalize_street(rec.get("street"))
    subject = str(rec.get("subject") or rec.get("street") or "")
    subject = subject if re.match(r"(?i)^\s*re:", subject) else f"Re: {subject}"
    m = re.search(r"\n[ \t]*\n(Thanks,\n.*)$", str(qitem.get("body") or ""), re.S)
    op = hc.operator()
    tail = m.group(1) if m else f"Thanks,\n{op.get('first') or 'Maharsh'}\n\n{op.get('name')}, {op.get('postal')}\n{hc.OPT_OUT_LINE}"
    contact_matches = not qitem.get("to") or normalize_counterparty(qitem["to"]) == normalize_counterparty(rec["to"])
    first = recipient_first_name(rec, qitem if contact_matches else {})
    greeting = first if first and not hc.greeting_problem(f"Hi {first},") else "there"     # v6.2 step 3b: a role word is never a name
    if is_partner(rec):
        text = f"Hi {greeting},\n\nAre you still open to seeing deals in this market?"
    elif stage == 2 and rec.get("street"):
        text = TOUCH2_TEXT.format(first=greeting, address=rec.get("street"))
    elif TOUCH3_CONVERSION_V78 and stage == 3 and rec.get("street"):
        text = TOUCH3_TEXT.format(first=greeting, address=rec.get("street"))
    else:
        question = ("Is the seller still considering an as-is sale?" if stage == 3 else
                    "I'll close my file for now. If the seller's plans change, you're welcome to reply here.")
        text = f"Hi {greeting},\n\n{question}"
    body = clean_footer(text + "\n\n" + tail)
    if not is_partner(rec):
        body = ensure_state_disclosure(body, rec.get("state") or qitem.get("state"), sg.LISTING_INQUIRY)       # Indiana: the statutory sentence + legal names
    return {"id": f"T{stage}-{key}", "track": "partner" if is_partner(rec) else "deal", "kind": f"touch{stage}", "to": rec["to"], "subject": subject, "body": body, "street": rec.get("street"),
            "street_key": key, "state": rec.get("state") or qitem.get("state"), "city": rec.get("city") or qitem.get("city"), "timezone": qitem.get("timezone"),
            "zip": rec.get("zip") or qitem.get("zip"), "county": rec.get("county"), "canonical_property_id": rec.get("canonical_property_id"),
            **{k: rec[k] for k in ("lead_id", "thread_id") if rec.get(k)},
            "recipient_first_name": first, "in_reply_to": rec.get("message_id"), "touch2_of": rec.get("message_id")}


def responded(rec: dict[str, Any], inbound: list[dict[str, Any]], own: set[str]) -> bool:
    """Any message (reply, auto-reply or bounce) in `inbound` since the send that comes from that agent, names that street, or sits in the thread of OUR
    message (its In-Reply-To / References hold our Message-ID: a colleague or an alternate address answering the same e-mail)."""
    sent_at = parse_iso(rec.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc)
    key = normalize_street(rec.get("street"))
    to = str(rec.get("to") or "").lower()
    mids = {rec.get("message_id"), *rec.get("related_message_ids", ())} - {None, ""}
    return any(m["ts"] >= sent_at - timedelta(minutes=1) and m["from"] not in own
               and (m["from"] == to or street_in(m["subject"], key) or to in m.get("failed_recipients", ())
                    or any(mid in str(m.get("thread") or "") for mid in mids)) for m in inbound)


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


def set_thread_status(street: str, status: str, note: str = "", src: str = "operator", *, keep_operator: bool = True, canonical: str | None = None) -> str:
    """Record a thread's status: under the house's canonical identity when it is known (the same street elsewhere is not touched), else under the
    normalized street. A reply-derived status never overwrites one the operator set (by street or by house). Returns the key."""
    if status not in THREAD_STATUSES:
        raise ValueError(f"status must be one of {', '.join(THREAD_STATUSES)}")
    street_key = normalize_street(street)
    key = canonical or street_key
    with file_lock("threads"):
        book = load_thread_status()
        if keep_operator and src != "operator" and any((book.get(k) or {}).get("src") == "operator" for k in (key, street_key)):
            return key
        book[key] = {"status": status, "note": note[:160], "src": src, "set": utc_iso(datetime.now(timezone.utc))}
        atomic_write_json(THREAD_STATUS_PATH, book)
    return key


def thread_status_of(key: str, book: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    book = load_thread_status() if book is None else book
    return book.get(key)


def status_for(rec: dict[str, Any] | None, book: dict[str, dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The status of THIS house: its own canonical entry, else a street entry (what the operator marks, and older reply marks)."""
    book = load_thread_status() if book is None else book
    it = rec or {}
    canonical = it.get("canonical_property_id")
    if canonical and canonical in book:
        return book[canonical]
    return book.get(normalize_street(it.get("street"))) if it.get("street") else None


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
                       unreadable: dict[str, str], sent: SentIndex | None, own: set[str], our_mids: set[str], statuses: dict[str, dict[str, Any]],
                       now: datetime | None = None) -> str | None:
    """Why a due (or soon due) bump must NOT go out because the conversation is live, stopped or marked; None = nothing in the way. ONE function, used by
    the sender and by the pipeline board, so the board can never list a bump the sender would skip (or the reverse)."""
    to = str(rec["to"]).lower()
    key = normalize_street(rec.get("street"))
    if ctx is not None and (dnc_hit(to, ctx.dnc) or to in ctx.bounced):
        return "stopped address (do-not-contact or bounced)"
    qitem = next((i for i in queue if i.get("street_key") == key or i.get("to") == to), None)
    if qitem and (qitem.get("held") or qitem.get("hand_only")):
        return "held or hand-only"
    status = status_for(rec, statuses)
    if status:
        return f"marked {status['status']}" + (f" ({status['src']})" if status.get("src") else "")
    if why := cold_metro_block({**(qitem or {}), **{k: rec[k] for k in ("state", "zip", "city") if rec.get(k)}}):
        return why                                          # v8.1: a bump is cold seller mail too
    acct = rec_account(rec)
    if acct in unreadable:
        return f"cannot tell: the sending mailbox is unreadable ({unreadable[acct]})"
    if unreadable and conversation.ENABLED:                 # v6.6 Part F: a reply may sit in ANY mailbox; one we can't read = can't tell = no bump
        box = sorted(unreadable)[0]
        return f"cannot tell: mailbox {box} is unreadable ({unreadable[box]})"
    if convo := conversation.touch2_block(rec, now):        # v6.6: a reply on any channel (Telnyx, Voice, another mailbox) or the person's gate
        return convo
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
        why = touch2_skip_reason(rec, ctx=ctx, queue=queue, inbound_by_acct=inbound, unreadable=plan.unreadable, sent=sent, own=own, our_mids=mids, statuses=statuses,
                                 now=now)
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
    from engine import mailbox_pool
    _, recipient_counts = mailbox_pool.domain_counts(st.get("sends", []), now)
    for rec in plan.eligible:
        acct = by_id.get(rec_account(rec))
        to = str(rec["to"]).lower()
        key = normalize_street(rec.get("street"))
        if acct is None or not mailbox_pool.recipient_room(to, recipient_counts) or (acct.id in fragile_ids(st, load_accounts(), now) and not free_webmail(to)):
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
        if conversation.refused(conversation.gate_item(item, now=now, mailbox=acct.id)):
            continue
        _where = {**(qitem or {}), "state": item["state"], "city": item["city"], "timezone": item["timezone"]}
        if now.astimezone(ET) < earliest_et(_where, now):
            continue
        if (last := latest_et(_where, now)) is not None and now.astimezone(ET) >= last:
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
    q_by_addr = {i["to"]: i for i in list(queue) + list(partners) if i.get("to")}
    partner_addrs = {str(p.get("to") or "").strip().lower() for p in partners if p.get("to")}
    vb_path = STATE_DIR / "verified_buyers.json"
    if vb_path.exists():
        vb_doc = read_json(vb_path, None)
        vb_rows = vb_doc.get("buyers") if isinstance(vb_doc, dict) else vb_doc
        for b in vb_rows or ():
            if isinstance(b, dict) and b.get("email"):
                partner_addrs.add(str(b["email"]).strip().lower())
    _cobuy_re = re.compile(r"^\s*(?:(?:re|fwd?|fw)\s*:\s*)*co-?buying\b", re.I)
    for t in touches:
        if t["partner"] or t["kind"] == "buyer_or_warm" or _cobuy_re.match(t["subject"]):
            if t["addr"]:
                partner_addrs.add(t["addr"])
    threads: dict[tuple[str, str], dict[str, Any]] = {}
    street_keys: dict[str, tuple[str, str]] = {}
    for t in touches:
        if not t["addr"]:
            continue
        is_p = t["partner"] or t["addr"] in partner_addrs or bool(_cobuy_re.match(t["subject"]))
        key = ("partner", t["addr"]) if is_p else ("deal", normalize_street(t["street"]))
        th = threads.setdefault(key, {"kind": key[0], "label": t["street"] or t["subject"], "addr": t["addr"], "account": t["account"], "last_out": t["ts"], "last_in": None,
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
                if m["from"]:
                    by_addr.setdefault(m["from"], key)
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
        th["ball"] = "you" if (th["last_in"] and (th["last_out"] is None or th["last_in"] > th["last_out"])) else "them"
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
        if ts is None or now_utc - ts > timedelta(days=TOUCH2_MAX_AGE_DAYS) or {normalize_street(r.get("street")), r.get("canonical_property_id")} & set(st.get("touch2_sent") or {}):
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
        label_key = a.label if sum(1 for x in accounts if x.label == a.label) == 1 else mailbox_display(a)
        boxes.append({"label": label_key, "id": a.id, "email": a.user, "display": mailbox_display(a), "primary": a.primary, "cap": cap, "used": used, "open": max(0, cap - used), "day": account_day(st, a, now),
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


def sent_index_all(now: datetime, st: dict[str, Any] | None = None) -> tuple[SentIndex, str | None]:
    """Read Sent across every mailbox with cached-Sent fallback so one transient IMAP timeout never blinds the board or digest."""
    per_acct: list[SentIndex] = []
    errs: list[str] = []
    for a in load_accounts():
        try:
            per_acct.append(sent_index_for(a, now))
        except Exception as exc:  # noqa: BLE001
            cached_idx = _load_sent_cache(a.id, now, st=st)
            if cached_idx is not None:
                per_acct.append(cached_idx)
            else:
                errs.append(type(exc).__name__)
    merged = merge_sent(per_acct) if per_acct else SentIndex()
    return merged, (errs[0] if errs and not per_acct else None)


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
    sent, sent_error = sent_index_all(now, st=st)
    snap = crm_snapshot(st, now, inbound, load_queue(), load_partner_queue(), sent=sent, sent_error=sent_error)
    atomic_write_json_text(path or CRM_PATH, crm_markdown(snap))
    return snap


def atomic_write_json_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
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
    accounts = load_accounts()
    label_counts: dict[str, int] = {}
    for a in accounts:
        label_counts[a.label] = label_counts.get(a.label, 0) + 1
    for a in accounts:
        box_key = a.label if label_counts.get(a.label, 0) <= 1 else mailbox_display(a)
        boxes[box_key] = {"id": a.id, "email": a.user, "display": mailbox_display(a),
                          "sends": sum(1 for r in today if rec_account(r) == a.id), "cap": account_cap(a, st, now),
                          "day": account_day(st, a, now), "paused": (pause_active(st, now, a.id) or {}).get("why")}
    return {"mailboxes": boxes, "partner_sends": partner_sends, "deal_sends": len(today) - partner_sends, "bounces": bounces,
            "replies": len(replies), "partner_replies": sum(1 for ev in replies if ev.get("track") == "partner"),
            "deal_queue": queue_status(load_queue(), st, sent, now), "partner_queue": queue_status(load_partner_queue(), st, sent, now),
            "free_gb": gb(free_bytes()), "paused": (pause_active(st, now) or {}).get("why")}


FLEET_STATUS = True   # v8.1.1: the digest's Status line is the fleet's, never the primary's hold alone


def fleet_status(n: dict[str, Any]) -> str:
    """v8.1.1 (Dec 16: "Status: PAUSED: held by the operator" while pool1-pool10 sent 18-22 each): the digest's one status line. With one
    mailbox it is that mailbox's pause; with more, the count still sending and each paused mailbox with its reason."""
    boxes = n.get("mailboxes") or {}
    if not FLEET_STATUS or len(boxes) <= 1:
        return ("PAUSED: " + n["paused"]) if n.get("paused") else "running"
    paused = [(str(b.get("id") or key), str(b["paused"])) for key, b in boxes.items() if b.get("paused")]
    if not paused:
        return "running"
    if len(paused) == len(boxes):
        return "PAUSED: " + "; ".join(f"{ident} {why}" for ident, why in paused)
    return (f"running: {len(boxes) - len(paused)} of {len(boxes)} mailboxes sending (paused: "
            + "; ".join(f"{ident} {why}" for ident, why in paused) + ")")


def digest_text(n: dict[str, Any], now: datetime) -> tuple[str, str]:
    subject = (f"{DAILY_TAG} {now.astimezone(ET).strftime('%a %b %-d')}: {n['partner_sends']} partner + {n['deal_sends']} deal sends, "
               f"{n['replies']} replies, {n['bounces']} bounces")
    top = ("Top priorities\n" + "\n".join(n["actions"]) + "\n\n") if n.get("actions") else ""
    body = (top + f"National autopilot, {now.astimezone(ET).strftime('%A %b %-d')} (Eastern day so far)\n\n"
            f"Partner sends today: {n['partner_sends']}\nDeal sends today:    {n['deal_sends']}\nBounces:            {n['bounces']}\n"
            f"Replies found:      {n['replies']} ({n['partner_replies']} from partners)\n"
            f"Queue remaining:    {n['deal_queue']} deals, {n['partner_queue']} partners\nFree disk:          {n['free_gb']} GB\n"
            f"Status:             {fleet_status(n)}\n")
    if routine := n.get("routine_alerts"):
        body += "\nRoutine inbox activity: " + ", ".join(f"{kind} {count}" for kind, count in sorted(routine.items())) + "\n"
    if len(n.get("mailboxes") or {}) > 1:
        body += "\nMailboxes (sends today / 24-hour cap):\n" + "".join(
            f"  {str(b.get('display') or label):<44} {b['sends']}/{b['cap']}" + (f"  PAUSED: {b['paused']}" if b["paused"] else "") + "\n"
            for label, b in n["mailboxes"].items())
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
    sent, _sent_err = sent_index_all(now, st=st)
    from engine.desk_alerts import daily_totals
    numbers = daily_numbers(st, now, sent)
    numbers["routine_alerts"] = daily_totals(now)
    try:                                                        # the pipeline board is rebuilt with every digest; its top five lines head the e-mail
        numbers["actions"] = crm_actions(export_crm(now))
    except Exception as exc:                                    # noqa: BLE001 - the digest never depends on the board
        log(f"pipeline board failed: {type(exc).__name__}")
    if send_mail:
        subject, body = digest_text(numbers, now)
        try:                                                    # v6.1: buyers / mailbox used-cap / text failures / calls owed on top
            from engine import digest_header
            body = digest_header.prepend(body, now)
        except Exception as exc:                                # noqa: BLE001 - the digest never depends on the header
            log(f"digest header failed: {type(exc).__name__}")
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


# -- the 24/7 runtime: one owner, wake-up safety, hooks, the dead-man's switch ------------------------------------------------------
def ownership_block() -> str | None:
    """Why THIS machine must not send at all: the other one holds the queue (data/CLOUD_ACTIVE on the Mac, data/MAC_ACTIVE on the VM)."""
    if sys.platform == "darwin" and (OWNER_DIR / "CLOUD_ACTIVE").exists():
        return "the cloud VM owns the send queue (data/CLOUD_ACTIVE): bring its state back with deploy/sync_to_cloud.sh --rollback, or deploy/install_mac_runner.sh install --adopt-local-state"
    if sys.platform.startswith("linux") and (OWNER_DIR / "MAC_ACTIVE").exists():
        return "the Mac owns the send queue (data/MAC_ACTIVE)"
    return None


WRITER_STALE = timedelta(minutes=15)


class WriterBusy(RuntimeError):
    """Another live runner owns the queue."""


class WriterLost(RuntimeError):
    """The lock no longer names this process: stop at once."""


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pid_command(pid: int) -> str:
    try:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:                                           # noqa: BLE001 - can't tell: the caller treats a live pid as a live runner
        return "national_autopilot"


def machine_id() -> str:
    """A stable id of this computer (the macOS hostname changes with the network, so it is never used to decide)."""
    raw = ""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True, text=True, timeout=10).stdout
            m = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
            raw = m.group(1) if m else ""
        else:
            raw = Path("/etc/machine-id").read_text().strip()
    except Exception:                                           # noqa: BLE001
        raw = ""
    return hashlib.sha1((raw or socket.gethostname()).encode()).hexdigest()[:16]


def git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(ROOT), capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:                                           # noqa: BLE001
        return "unknown"


class WriterLock:
    """state/writer.lock = {host, machine, pid, git_sha, started_at_utc, heartbeat_utc, token}: who owns the send queue. Taking it, and every check, happens
    under an flock, so two processes can never both win. A lock whose process is alive and is a runner is NEVER taken, whatever its heartbeat says (a hung
    runner must be killed, not doubled). A dead pid, a pid reused by another program, or another machine's lock with a stale heartbeat is taken over."""

    def __init__(self, directory: Path | None = None, *, pid: int | None = None, alive: Callable[[int], bool] = _pid_alive,
                 command: Callable[[int], str] = _pid_command, machine: str | None = None):
        self.dir = Path(directory or STATE_DIR)
        self.path = self.dir / "writer.lock"
        self.pid = pid or os.getpid()
        self.alive, self.command = alive, command
        self.machine = machine or machine_id()
        self.token = hashlib.sha1(f"{self.pid}|{time.time_ns()}|{random.random()}".encode()).hexdigest()[:16]

    @contextlib.contextmanager
    def _guard(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".writer.guard", "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def read(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {"damaged": True}
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"damaged": True}

    def _write(self, info: dict[str, Any]) -> None:
        tmp = self.path.with_name(f"writer.lock.{self.pid}.tmp")
        tmp.write_text(json.dumps(info), encoding="utf-8")
        os.replace(tmp, self.path)

    def holder_is_live(self, info: dict[str, Any], now: datetime) -> bool:
        if info.get("damaged"):                                 # unreadable: assume someone holds it until it has been untouched for a while
            try:
                return now.timestamp() - self.path.stat().st_mtime < WRITER_STALE.total_seconds()
            except OSError:
                return False
        pid = int(info.get("pid") or 0)
        if info.get("machine") == self.machine:
            return pid != self.pid and pid > 0 and self.alive(pid) and "national_autopilot" in self.command(pid)
        beat = parse_iso(info.get("heartbeat_utc"))
        return bool(beat) and now.astimezone(timezone.utc) - beat < WRITER_STALE

    def acquire(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        with self._guard():
            info = self.read()
            if info is not None and self.holder_is_live(info, now):
                raise WriterBusy(f"held by pid {info.get('pid')} on {info.get('host')} since {info.get('started_at_utc')}"
                                 if not info.get("damaged") else "the lock file is unreadable and was written minutes ago")
            if info is not None:
                log(f"taking over a stale writer lock (pid {info.get('pid')} on {info.get('host')}, last heartbeat {info.get('heartbeat_utc')})", "warning")
            mine = {"host": socket.gethostname(), "machine": self.machine, "pid": self.pid, "git_sha": git_sha(), "started_at_utc": utc_iso(now),
                    "heartbeat_utc": utc_iso(now), "token": self.token}
            self._write(mine)
        return mine

    def verify(self) -> bool:
        info = self.read() or {}
        return info.get("token") == self.token and int(info.get("pid") or 0) == self.pid and info.get("machine") == self.machine

    def heartbeat(self, now: datetime | None = None) -> None:
        with self._guard():
            if not self.verify():
                raise WriterLost("the writer lock now names someone else")
            self._write({**(self.read() or {}), "heartbeat_utc": utc_iso(now)})

    def release(self) -> None:
        with self._guard():
            if self.verify():
                self.path.unlink(missing_ok=True)


# Sleep and wake: after the lid was closed, nothing is sent until the inboxes have been read again (an opt-out may be waiting) and a settling pause has passed.
WAKE_SKEW_SECONDS = 90                  # wall clock ran this much further than the process clock: the Mac slept
WAKE_GAP_SECONDS = 600                  # ... or a cycle came back this much later than expected
WAKE_SETTLE_SECONDS = (180, 600)        # no cold mail for 3-10 minutes after waking; then the normal random spacing


class WakeClock:
    def __init__(self, wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self.wall, self.mono = wall, mono
        self.last: tuple[float, float] | None = None
        self.slow = 0.0                                         # seconds the last cycle ran past the expected one (not a sleep)

    def tick(self, expected: float) -> float:
        """Seconds slept since the last tick (0.0 = no jump). v5.6: only a real sleep counts: the wall clock ran on while the process clock
        (time.monotonic, which stops during a suspend on macOS and Linux) did not. A slow cycle, where both clocks ran, is not a sleep: on Dec 8
        the VM logged 11 such "woke after 10-16 minutes asleep" and each one held every mailbox for a 3-10 minute settle."""
        w, m = self.wall(), self.mono()
        prev, self.last = self.last, (w, m)
        if prev is None:
            return 0.0
        wall_gap, mono_gap = w - prev[0], m - prev[1]
        self.slow = max(0.0, mono_gap - expected) if mono_gap > expected + WAKE_GAP_SECONDS else 0.0
        return wall_gap if wall_gap - mono_gap > WAKE_SKEW_SECONDS else 0.0


def note_wake(st: dict[str, Any], now: datetime, slept_seconds: float, rng: random.Random | None = None) -> None:
    """Backlogged sends never burst out: every mailbox waits out a random settling pause, then keeps its normal spacing; each inbox must be read first."""
    hold = utc_iso(now + timedelta(seconds=(rng or random).uniform(*WAKE_SETTLE_SECONDS)))
    st["wake"] = {"at": utc_iso(now), "hold_until": hold, "slept_minutes": round(slept_seconds / 60)}
    st["next_send_after"] = max(str(st.get("next_send_after") or ""), hold)
    for a in load_accounts():
        state = acct_state(st, a.id)
        state["next_send_after"] = max(str(state.get("next_send_after") or ""), hold)
    st["idle_check_after"] = None
    st["poll"]["last_poll"] = None                              # read every inbox on this very cycle


def wake_hold(st: dict[str, Any], now: datetime) -> str | None:
    wake = st.get("wake") or {}
    until = parse_iso(wake.get("hold_until"))
    if until and now.astimezone(timezone.utc) < until:
        why = f"waking from sleep ({wake.get('slept_minutes')} minutes)" if wake.get("slept_minutes") else "waking from sleep or a restart"
        return f"{why}: settling until {until.astimezone(ET):%-I:%M %p} ET"
    return None


def woke_recently(st: dict[str, Any], now: datetime, within: timedelta = timedelta(hours=1)) -> bool:
    at = parse_iso((st.get("wake") or {}).get("at"))
    return bool(at) and now.astimezone(timezone.utc) - at < within


def read_since_wake(st: dict[str, Any], account_id: str, now: datetime) -> bool:
    at = parse_iso((st.get("wake") or {}).get("at"))
    if not at or now.astimezone(timezone.utc) - at > timedelta(hours=24):
        return True
    last = parse_iso(((st.get("accounts") or {}).get(account_id) or {}).get("last_auth_read_ok"))
    return bool(last) and last >= at


CAFFEINE_ENABLED = True                  # tests turn it off (a test must never start a real caffeinate)


class Caffeine:
    """`caffeinate -i -s -w <our pid>` while on AC power; released on battery (a closed lid still sleeps the Mac: keep it open and plugged in)."""

    def __init__(self, run: Callable[..., Any] = subprocess.run, popen: Callable[..., Any] = subprocess.Popen):
        self.run, self.popen = run, popen
        self.proc: Any = None
        self.checked = 0.0

    def on_ac(self) -> bool:
        try:
            return "'AC Power'" in self.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=10).stdout
        except Exception:                                       # noqa: BLE001
            return False

    def update(self, *, force: bool = False) -> None:
        if not CAFFEINE_ENABLED or sys.platform != "darwin" or (not force and time.monotonic() - self.checked < 60):
            return
        self.checked = time.monotonic()
        alive = self.proc is not None and self.proc.poll() is None
        if self.on_ac():
            if not alive:
                with contextlib.suppress(Exception):
                    self.proc = self.popen(["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())])
                    log("on AC power: caffeinate holds the Mac awake")
        elif alive:
            self.stop()
            log("on battery: caffeinate released (the Mac may idle-sleep; sends pause and resume safely)", "warning")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.terminate()
        self.proc = None


# Optional hooks: other modules (the CEO brain, public-data enrichment, queue refill, the EMD tracker) plug in without this file naming their functions.
# A module takes part by defining  RUNNER_HOOKS = {"brain_30m": fn, ...}  with fn(now: datetime) -> None, or an operator sets RUNNER_HOOK_<KIND> in .env to a
# command (`RUNNER_HOOK_BRAIN_30M=scripts/autonomous_brain.py --tick`). Each hook runs as its own process: a crash or a hang never touches the sender.
HOOK_MODULES = ("engine/ceo_negotiator.py", "engine/ceo_research_tools.py", "engine/emd_tracker.py", "engine/executive_digest.py",
                "engine/public_data_enricher.py", "engine/free_lead_sourcing.py", "scripts/sms_followups.py", "engine/priority_directives.py",
                "engine/money_sheet.py", "engine/desk_digest.py", "engine/money_safety.py", "engine/call_transcripts.py",
                "engine/buyer_targets.py", "engine/unsent_drafts.py", "engine/unanswered.py",
                "engine/routine_ingest.py", "engine/reply_teasers.py", "engine/buyer_shortlist.py", "engine/salvage.py",
                "engine/dispo_ladder.py", "engine/reverse_wholesale.py", "engine/listing_intel.py", "engine/caller_name.py",
                "engine/agent_network.py", "engine/ceo_actions.py", "engine/contract_state.py",
                "engine/supply_continuity.py", "engine/business_watchdogs.py")
HOOKS: dict[str, dict[str, Any]] = {
    "ceo_actions": {"regime": "any", "every": 15},
    "brain_30m": {"regime": "business", "every": 30},
    "emd_check": {"regime": "business", "every": 60},
    "enrich": {"regime": "off", "every": 240},
    "queue_refill": {"regime": "off", "every": 240},
    "brain_strategy": {"at": ((22, 0), (5, 30))},               # the overnight strategy cycle
    "money_sheet": {"at": ((8, 15),)},                          # v5.6: the daily money call sheet
    "desk_digest": {"regime": "business", "every": 60},         # v5.7: the hourly [DESK-DIGEST] (mailed only when something came in)
    "desk_digest_night": {"regime": "off", "every": 60},
    "money_safety": {"regime": "business", "every": 10},        # v5.8: EMD cap, double-close flags, acceptance blasts
    "money_safety_night": {"regime": "off", "every": 30},
    "call_transcripts": {"regime": "business", "every": 5},     # v5.8: [CALL] e-mails -> matched contacts on the deal
    "call_transcripts_night": {"regime": "off", "every": 15},
    "buyer_targets": {"regime": "business", "every": 10},       # v6.0: buyer hunt + metro targets
    "buyer_targets_night": {"regime": "off", "every": 30},
    "unsent_drafts": {"regime": "business", "every": 10},       # v6.1: [UNSENT-DRAFT] after 30 minutes
    "unanswered": {"regime": "any", "every": 10},               # v6.2: [UNANSWERED] (the hook itself keeps to reply hours, 8 AM-8 PM every day)
    "routine_ingest": {"regime": "any", "every": 15},           # v6.2 step 8: [ROUTINE-LEADS] / [ROUTINE-BUYERS] self-mails, appended HELD
    "reply_teasers": {"regime": "any", "every": 10},            # v6.2c-2: an agent replied -> no-address teaser to the top 10 buyers, once
    "buyer_shortlist": {"regime": "business", "every": 5},      # v6.5: warm-deal shortlists, pre-warm, acceptance first wave, [BUYER-SLA]
    "salvage": {"at": ((9, 30),)},
    "reverse_wholesale": {"regime": "any", "every": 15},       # v7.1: buy boxes -> registry, locked demand, reverse markets, deal["reverse"]
    "listing_intel": {"regime": "business", "every": 60},       # v7.4: warm deals: listing status, online photos, value / rent evidence, HUD FMR
    "caller_name": {"regime": "business", "every": 60},         # v7.4: Telnyx caller name for confirmed buyer phones with no name
    "dispo_ladder": {"regime": "any", "every": 30},             # v6.9: deadline-aware buyer price ladder, [DEAL-AT-RISK], comps backfill                              # v6.6 Part E: the daily salvage pass (any day, inside reply hours)
    "agent_network": {"regime": "business", "every": 60},       # v7.8: 21-day pocket-listing check-ins for responsive dead/passed agents
    "reply_sla_tiers": {"regime": "any", "every": 1},           # v8.2.17: 5 / 8 / 10-minute reply SLA tiers, 24/7 (reports to the operator only)
    "supply_continuity": {"regime": "business", "every": 15},   # v8.3.1: measured inventory + authorized refill
    "supply_continuity_night": {"regime": "off", "every": 30},  # v8.3.1: overnight replenishment without a 4-hour gap
    "business_watchdogs": {"regime": "any", "every": 15},       # v8.3.1: outcome alarms, independent of process liveness
}
STRATEGY_WINDOW = timedelta(minutes=90)
HOOKS_ENABLED = True                    # tests turn it off
_HOOK_PROCS: dict[str, Any] = {}


def send_agent_network_checkins(now: datetime | None = None, *, dry: bool = False) -> dict[str, int]:
    """Send due 21-day AGENT_NETWORK pocket-listing check-ins under suppression, conversation, & state gates."""
    from engine import agent_network, conversation as cv
    now_dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if not agent_network.ENABLED:
        return {"checked": 0, "sent": 0, "skipped": 0}
    due = agent_network.due_checkins(now_dt)
    out = {"checked": len(due), "sent": 0, "skipped": 0}
    if dry or not due:
        return out
    st = load_state()
    accts = [a for a in load_accounts() if not pause_active(st, now_dt, a.id) and not a.primary]   # v8.2.2: never from the primary
    if not accts:
        return {**out, "skipped": len(due)}
    acct = accts[0]
    for row in due:
        email_to = str(row.get("email") or "").strip().lower()
        state_code = str(row.get("state") or "").strip().upper()
        if not email_to or not state_code or suppression_reason(email_to, now_dt):
            out["skipped"] += 1
            continue
        body = agent_network.compose_checkin(row)
        item = {"state": state_code, "city": row.get("city") or "", "track": "deal", "body": body}
        if state_block(item, body, now=now_dt) or hc.lint(body):
            out["skipped"] += 1
            continue
        prop_ref = str(row.get("last_street") or row.get("city") or "checkin").strip()
        if not cv.may_send(email_to, "email", "cold", body, prop_ref, now_dt, mailbox=acct.id):
            out["skipped"] += 1
            continue
        subj = f"Quick check-in - {row.get('city') or row.get('last_street') or 'upcoming listings'}"
        msg, mid = build_message(email_to, subj, body, cold=False, account=acct)
        send_smtp(msg, acct)
        with contextlib.suppress(Exception):
            cv.record(email_to, "email", "out", body, prop_ref, kind="agent_network_checkin", mailbox=acct.id, message_id=mid, ts=now_dt)
        st.setdefault("sends", []).append({
            "id": f"agent-net:{row['key']}", "email": email_to, "to": email_to,
            "street": row.get("last_street") or "", "state": state_code,
            "kind": "agent_network_checkin", "account": acct.id, "mailbox": acct.user,
            "message_id": mid, "timestamp": now_dt.isoformat(), "status": "sent",
        })
        save_state(st)
        agent_network.mark_checked_in(row["key"], now_dt)
        out["sent"] += 1
    return out


def hook_modules() -> list[str]:
    out = []
    for rel in HOOK_MODULES:
        with contextlib.suppress(OSError):
            if "RUNNER_HOOKS" in (ROOT / rel).read_text(encoding="utf-8"):
                out.append(rel)
    return out


def hook_argv(kind: str) -> list[str] | None:
    command = (os.environ.get(f"RUNNER_HOOK_{kind.upper()}") or "").strip()
    if command:
        parts = shlex.split(command)
        if parts and (ROOT / parts[0]).exists():
            return [sys.executable, str(ROOT / parts[0]), *parts[1:]]
        return None
    return [sys.executable, str(Path(__file__).resolve()), "--run-hook", kind] if hook_modules() else None


def hook_slot(kind: str, now: datetime, ran: str | None) -> str | None:
    """The key of the run that is due now (None = nothing due)."""
    spec = HOOKS[kind]
    n = now.astimezone(ET)
    if "at" in spec:
        for h, m in spec["at"]:
            for day in (n, n - timedelta(days=1)):
                at = day.replace(hour=h, minute=m, second=0, microsecond=0)
                key = f"{at:%Y-%m-%dT%H:%M}"
                if at <= n < at + STRATEGY_WINDOW and ran != key:
                    return key
        return None
    if spec["regime"] != "any" and regime(now) != spec["regime"]:
        return None
    last = parse_iso(ran)
    return utc_iso(now) if last is None or now.astimezone(timezone.utc) - last >= timedelta(minutes=spec["every"]) else None


def warm_followup_used(st: dict[str, Any], now: datetime, account: str | None = None, log_path: Path = LOG_PATH) -> int:
    """Separate per-mailbox 24h counter for warm-thread follow-ups (never counts against cold cap)."""
    since = now.astimezone(timezone.utc) - timedelta(hours=24)
    n = 0
    for r in all_sends(st, log_path):
        if r.get("kind") != "warm_followup" or str(r.get("status") or "") == "failed":
            continue
        if r["_ts"] >= since and (account is None or rec_account(r) == account):
            n += 1
    return n


def _warm_thread_id(rec: dict[str, Any]) -> str:
    to = str(rec.get("to") or "").strip().lower()
    st_key = normalize_street(rec.get("street")) or str(rec.get("street_key") or "").strip().lower()
    if rec.get("track") == "partner" or is_partner(rec):
        return f"partner|{to}"
    return f"deal|{to}|{st_key}"


def _warm_second_bump(street: str, facts: dict[str, Any], history=()) -> str:
    """v6.2c item 9: the second warm bump. The cash-backup line goes ONLY when their latest message says the house is under contract or pending
    (Dec 9: seven backup notes went to threads that were open, one with no reply at all). A thread with the seller's number on record gets the
    one fact we still need, never a check-in; anything else gets a plain availability question."""
    from engine import hot_reply_alerts as hra
    latest = ""
    for row in reversed(list(history)):
        latest = hra.strip_signature(str(row.get("text") or row.get("body") or ""))
        if latest.strip():
            break
    if latest and hra.classify_thread_status(latest) == "under_contract":
        return f"Please keep me in mind as a cash backup for {street} if the current contract falls through."
    if facts.get("price_floor"):
        if facts.get("photos_external") or facts.get("video_received"):
            return f"I'm still working through my numbers on {street} at the seller's price. What are the ages of the roof, furnace and water heater?"
        return (f"I'm still working through my numbers on {street} at the seller's price. A short phone video of each room plus the roof, "
                f"furnace, water heater and basement would let me firm up my offer.")
    return f"Is {street} still available? If so, what would the seller need to net as-is?"


def _warm_followup_body(rec: dict[str, Any], bump_num: int, state: str, account: Account | None,
                        *, now: datetime | None = None, history=()) -> str:
    from engine import deal_ledger

    from engine import reply_brain
    signed = reply_brain.thread_first_name([str(row.get("text") or row.get("body") or "") for row in history])   # v6.2c / v7.0: the name they sign with
    first = (signed or recipient_first_name(rec)
             or reply_brain.clean_name(conversation.best_first_name(str(rec.get("to") or ""))) or "there")
    partner = is_partner(rec)
    if partner:
        step = ("Reply if you'd like first look at the next deal in your target market." if bump_num == 1
                else "Reply with the best channel for the next deal sheet.")
    else:
        street = str(rec.get("street") or "the property").strip()
        deal = deal_ledger.doc()["deals"].get(deal_ledger.identifier(street, state), {})
        facts = {**(deal.get("facts") or {})}
        for row in history:
            facts.update(deal_ledger.facts(str(row.get("text") or row.get("body") or "")))
        lead = f"I can move quickly on {street} with an as-is cash close."
        if facts.get("price_floor"):
            lead = f"I've noted the seller's price on {street} and can move quickly if the numbers work."
        if bump_num == 1:
            from engine import walkthrough_policy                     # v6.2c-2: no time proposed with nobody to walk it, never live video
            step = f"{lead} {walkthrough_policy.line({**rec, **deal, 'state': state})}"
        else:
            step = _warm_second_bump(street, facts, history)
    text = f"Hi {first},\n\n{step}"
    body = hc.strip_reply_footer(text)
    op = hc.operator()
    body = f"{body}\n\nThanks,\n{op.get('first') or 'Maharsh'}"
    if not partner:
        body = ensure_state_disclosure(body, state, sg.LISTING_INQUIRY)
    return with_principal_line(body, account)


WARM_LEDGER_CHECK = True


def _ledger_dead_streets() -> set[str]:
    """Normalized streets of every DEAD deal in the deal ledger (v7.4). An unreadable ledger blocks nothing here (the other gates still run)."""
    try:
        from engine import deal_ledger
        deals = (deal_ledger.doc() or {}).get("deals") or {}
    except Exception:  # noqa: BLE001
        return set()
    return {normalize_street(d.get("street")) for d in deals.values()
            if isinstance(d, dict) and str(d.get("stage") or "").upper() == "DEAD" and normalize_street(d.get("street"))}


def pick_warm_followup(
    st: dict[str, Any],
    queue: list[dict[str, Any]],
    partner_queue: list[dict[str, Any]],
    now: datetime,
    *,
    accounts: list[Account] | None = None,
    inbound_by_acct: dict[str, list[dict[str, Any]]] | None = None,
    sent_by_acct: dict[str, list[tuple]] | None = None,
    log_path: Path = LOG_PATH,
) -> tuple[dict[str, Any], Account] | None:
    """Select one active seller or buyer warm thread silent 48-72h+ after our last reply (max 2 warm bumps, 48h spacing)."""
    if not reply_window_open(now):
        return None
    accounts = accounts if accounts is not None else load_accounts()
    by_id = {a.id: a for a in accounts if not pause_active(st, now, a.id)}
    if not by_id:
        return None
    now_utc = now.astimezone(timezone.utc)
    min_wait = timedelta(hours=WARM_FOLLOWUP_MIN_HOURS)
    max_age = timedelta(days=14)
    threads: dict[str, list[dict[str, Any]]] = {}
    for r in all_sends(st, log_path):
        if not (is_warm(r) or r.get("kind") in ("reply", "warm_followup")):
            continue
        if str(r.get("status") or "") not in ("sent", "sent_by_other", "sending", "ambiguous"):
            continue
        to = str(r.get("to") or "").strip().lower()
        if not to or "@" not in to:
            continue
        threads.setdefault(_warm_thread_id(r), []).append(r)
    statuses = load_thread_status()
    try:
        from engine import auto_negotiator as an
        an_st = an.load_state()
        human_only = set((an_st.get("ai_human_only") or {}).keys())
    except Exception:  # noqa: BLE001
        human_only = set()
    dead_streets = _ledger_dead_streets() if WARM_LEDGER_CHECK else set()
    candidates: list[tuple[float, dict[str, Any], Account]] = []
    for tkey, recs in threads.items():
        recs_sorted = sorted(recs, key=lambda x: x["_ts"])
        last = recs_sorted[-1]
        if str(last.get("status") or "") in ("sending", "ambiguous"):
            continue
        if WARM_LEDGER_CHECK and (any(r.get("stepped_back") for r in recs_sorted)
                                  or (normalize_street(last.get("street")) and normalize_street(last.get("street")) in dead_streets)):
            continue                                                       # v7.4: we stepped back, or the deal ledger says DEAD
        age = now_utc - last["_ts"]
        if age < min_wait or age > max_age:
            continue
        bumps = sum(1 for r in recs_sorted if r.get("kind") == "warm_followup")
        if bumps >= WARM_FOLLOWUP_MAX_BUMPS:
            continue
        acct_id = rec_account(last)
        acct = by_id.get(acct_id)
        if acct is None or warm_followup_used(st, now, account=acct_id, log_path=log_path) >= WARM_FOLLOWUP_CAP_PER_ACCOUNT:
            continue
        to = str(last.get("to") or "").strip().lower()
        if suppression_reason(to, now) or to in (st.get("bounced") or {}):
            continue
        if backoff_until(st, to, now):
            continue
        partner = is_partner(last)
        street = str(last.get("street") or "").strip()
        if not partner:
            th_status = (status_for(last, statuses) or {}).get("status")
            if th_status in ("under_contract", "sold", "dead"):
                continue
            qitem = next((q for q in queue if normalize_street(q.get("street")) == normalize_street(street) or str(q.get("to") or "").lower() == to), {})
            if qitem.get("hand_only"):
                continue
            if f"{acct_id}|{to}|{normalize_street(street)}" in human_only:
                continue
        else:
            qitem = next((q for q in partner_queue if str(q.get("to") or "").lower() == to), {})
            if qitem.get("hand_only"):
                continue
        state = str(last.get("state") or qitem.get("state") or "").upper()
        if not partner and state and state in state_rules().blocked:
            continue
        if inbound_by_acct is not None:
            msgs = inbound_by_acct.get(acct_id)
            if msgs is None or any(m.get("from") == to and m.get("ts") and m["ts"] > last["_ts"] for m in msgs):
                continue
        if sent_by_acct is not None:
            s_msgs = sent_by_acct.get(acct_id)
            if s_msgs is None or any(to in {str(r).strip().lower() for r in (m[1] or ())} and (now_utc - m[0].astimezone(timezone.utc)) < min_wait for m in s_msgs if getattr(m[0], "astimezone", None)):
                continue
        subj = str(last.get("subject") or street or "Following up").strip()
        if not re.match(r"(?i)^\s*re:", subj):
            subj = f"Re: {subj}"
        thread_ids = {str(row.get("message_id") or "") for row in recs}
        inbound_history = [m for m in (inbound_by_acct or {}).get(acct_id, ())
                           if m.get("from") == to and set(str(m.get("thread") or "").split()) & thread_ids]
        body = _warm_followup_body(last, bumps + 1, state, acct, now=now, history=inbound_history)
        from engine import outreach_policy as _op
        if _op.copy_error(body) or state_block({"state": state, "track": "partner" if partner else "deal", "body": body}, body, now=now):
            continue
        item = {
            "id": f"WF-{bumps + 1}-{hashlib.sha1(tkey.encode()).hexdigest()[:10]}",
            "track": "partner" if partner else "deal",
            "kind": "warm_followup",
            "wave": "warm",
            "warm": True,
            "to": to,
            "subject": subj,
            "body": body,
            "street": street,
            "street_key": normalize_street(street),
            "state": state,
            "in_reply_to": last.get("message_id"),
            "recipient_first_name": recipient_first_name(last),
        }
        if conversation.refused(conversation.gate_item(item, now=now, mailbox=acct.id)):      # v6.6: cadence, no re-ask, no filler, one live thread
            continue
        in_sweet_spot = 0 if age <= timedelta(hours=WARM_FOLLOWUP_MAX_HOURS) else 1
        candidates.append((in_sweet_spot * 1000.0 - age.total_seconds(), item, acct))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1], candidates[0][2]


def tick_warm_followups(
    now: datetime,
    *,
    st: dict[str, Any] | None = None,
    queue: list[dict[str, Any]] | None = None,
    partner_queue: list[dict[str, Any]] | None = None,
    check_inbound: bool = True,
) -> dict[str, Any] | None:
    """Send at most one due warm-thread follow-up bump per cycle using the separate WARM_FOLLOWUP_CAP_PER_ACCOUNT."""
    if not reply_window_open(now):
        return None
    st = st if st is not None else load_state()
    queue = queue if queue is not None else load_queue()
    partner_queue = partner_queue if partner_queue is not None else load_partner_queue()
    accounts = load_accounts()
    inbound_by_acct: dict[str, list[dict[str, Any]]] | None = None
    sent_by_acct: dict[str, list[tuple]] | None = None
    if check_inbound:
        inbound_by_acct = {}
        sent_by_acct = {}
        for a in accounts:
            if pause_active(st, now, a.id) or warm_followup_used(st, now, account=a.id) >= WARM_FOLLOWUP_CAP_PER_ACCOUNT:
                continue
            try:
                inbound_by_acct[a.id] = inbound_messages(a, now, days=14)
            except Exception:  # noqa: BLE001
                inbound_by_acct[a.id] = None
            try:
                sent_by_acct[a.id] = list(read_sent_index(days=3, account=a).messages)
            except Exception:  # noqa: BLE001
                sent_by_acct[a.id] = None
    picked = pick_warm_followup(st, queue, partner_queue, now, accounts=accounts, inbound_by_acct=inbound_by_acct, sent_by_acct=sent_by_acct)
    if not picked:
        return None
    item, acct = picked
    msg, mid = build_message(item["to"], item["subject"], item["body"], cold=False, in_reply_to=item.get("in_reply_to"), **_kw(acct))
    rec = {
        "timestamp": utc_iso(now),
        "to": item["to"],
        "subject": item["subject"],
        "street": item.get("street") or "",
        "state": item.get("state") or "",
        "item": item["id"],
        "message_id": mid,
        "status": "sending",
        "track": item["track"],
        "account": acct.id,
        "kind": "warm_followup",
        "wave": "warm",
        "warm": True,
        "in_reply_to": item.get("in_reply_to"),
    }
    try:
        intent = outbox_add(message_id=mid, mailbox=acct.id, recipient=item["to"], kind="reply", now=now, subject=item["subject"], item=item["id"])
    except DispatchBlocked as exc:
        return {"action": "refused", "why": str(exc), "account": acct.id}
    st.setdefault("sends", []).append(rec)
    save_state(st)
    try:
        with dispatch_guard(item["to"], now):
            send_smtp(msg, **_kw(acct))
    except Exception as exc:  # noqa: BLE001
        if classify_send_failure(exc) == "ambiguous":
            rec["status"] = "ambiguous"
            outbox_update(intent["intent_id"], now, status="AMBIGUOUS_PENDING", last_error=type(exc).__name__)
        else:
            st["sends"].remove(rec)
            outbox_update(intent["intent_id"], now, status="CONFIRMED_FAILED", last_error=type(exc).__name__)
        save_state(st)
        return {"action": "failed", "why": type(exc).__name__, "account": acct.id}
    rec["status"] = "sent"
    outbox_update(intent["intent_id"], now, status="CONFIRMED_SENT", resolved_at_utc=utc_iso(now))
    save_state(st)
    log(f"WARM-FOLLOWUP {item.get('street') or item['track']} -> {item['to']} via {acct.id}")
    conversation.outbound_email(item["to"], item["body"], kind="warm_followup", mailbox=acct.id, street=item.get("street") or "", message_id=mid, now=now)
    return {"action": "warm_followup_sent", "to": item["to"], "account": acct.id, "message_id": mid}


def tick_hooks(now: datetime, st: dict[str, Any]) -> dict[str, str] | None:
    if not HOOKS_ENABLED:
        return None
    from core.config import load_dotenv
    load_dotenv()
    started: dict[str, str] = {}
    ran = st.setdefault("hooks", {})
    changed = False
    for kind in HOOKS:
        key = hook_slot(kind, now, ran.get(kind))
        if key is None:
            continue
        running = _HOOK_PROCS.get(kind)
        if running is not None and running.poll() is None:
            continue
        argv = hook_argv(kind)
        ran[kind] = key
        changed = True
        if argv is None:
            continue                                            # not merged / not configured: nothing to do, quietly
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            target = LOGS_DIR / "hooks.log"
            if target.exists() and target.stat().st_size > 5 * 1024 * 1024:
                os.replace(target, target.with_name("hooks.log.1"))
            with open(target, "a") as out:
                _HOOK_PROCS[kind] = subprocess.Popen(argv, cwd=str(ROOT), stdout=out, stderr=out, start_new_session=True)
            started[kind] = "started"
            log(f"hook {kind} started")
        except Exception as exc:                                # noqa: BLE001 - a hook never stops the sender
            log(f"hook {kind} did not start: {type(exc).__name__}", "warning")
            started[kind] = "failed"
    if changed:
        save_state(st)
    return started or None


def run_hook(kind: str) -> int:
    """`--run-hook KIND` (its own process): call every module's RUNNER_HOOKS[KIND]. One failing module never skips the next."""
    import importlib
    rc = 0
    for rel in hook_modules():
        name = rel[:-3].replace("/", ".")
        try:
            fn = getattr(importlib.import_module(name), "RUNNER_HOOKS", {}).get(kind)
            if fn:
                fn(now_et())
                log(f"hook {kind}: {name} done")
        except Exception as exc:                                # noqa: BLE001
            log(f"hook {kind}: {name} failed ({type(exc).__name__}: {mail.redact(str(exc))[:160]})", "error")
            rc = 1
    return rc


PING_EVERY = timedelta(minutes=5)
_PINGED: dict[str, datetime] = {}


def heartbeat_ping(now: datetime, *, ok: bool, why: str = "") -> bool:
    """The external dead-man's switch: `ok` every few minutes while healthy (a silent Mac trips it), `/fail` on a critical failure."""
    status = "ok" if ok else "fail"
    last = _PINGED.get(status)
    if last and now - last < PING_EVERY:
        return False
    if not push_notify.ping_healthcheck(status, why or f"runner ok, {regime(now)} regime"):
        return False
    _PINGED[status] = now
    _PINGED.pop("fail" if ok else "ok", None)                   # a change of state is reported at once next time
    return True


def pass_health(st: dict[str, Any], now: datetime) -> tuple[bool, str]:
    red = {k: v for k, v in mailbox_read_health(st, now).items() if not v["healthy"]}
    return (False, "mailbox reads failing: " + ", ".join(red)) if red else (True, "")


# -- the one-screen health table -----------------------------------------------------------------------------------------------------
SNAPSHOT_EVERY = timedelta(minutes=15)


def _short_et(ts: str | None) -> str | None:
    dt = parse_iso(ts)
    return f"{dt.astimezone(ET):%a %H:%M}" if dt else None


def status_rows(st: dict[str, Any], now: datetime, *, queue: list[dict[str, Any]] | None = None,
                partner_queue: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """mailbox | last authenticated read | last accepted send | 7-day hard bounces | sent/cap | items it could send now | held | unconfirmed | writer | health.
    Reads files only (no network, no DNS)."""
    queue = load_queue() if queue is None else queue
    partner_queue = load_partner_queue() if partner_queue is None else partner_queue
    ctx = Context.build(st, SentIndex(), check_dns=False)
    attempts = st.get("attempts") or {}

    def sendable(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [i for i in items if attempts.get(i.get("id") or i["street_key"], 0) < MAX_ATTEMPTS and refusal(i, ctx, now) is None]

    deals, partners = sendable(queue), sendable(partner_queue)
    reasons = item_skip_reasons(queue + partner_queue, st, ctx, now)
    is_open, rule = cold_window(now)
    reads = mailbox_read_health(st, now)
    holder = WriterLock().read() or {}
    rows = []
    for a in load_accounts():
        cap = account_cap(a, st, now)
        # 2026-12-10: the number tick_send compares with the cap (replies and Gmail-typed mail included), not cold sends alone, so the
        # 2 PM under-capacity alarm and --fill-report never call a full mailbox "under 50%"
        used = max(sent_in_last(st, now, account=a.id), mailbox_sends_24h(st, now, a.id), gmail_sent_external_24h(a, st, now) or 0)
        week, hard = len(own_sends(st, now, 168, a.id)), hard_bounces_in(st, now, 168, a.id)
        paused = pause_active(st, now, a.id)
        mine = deals + (partners if sent_in_last(st, now, track="partner", account=a.id) < PARTNER_PER_ACCOUNT else [])
        if fragile_cap(st, a, now) is not None:
            mine = [i for i in mine if free_webmail(str(i.get("to") or ""))]
        ambiguous = len(outbox_unresolved(a.id))
        state = (st.get("accounts") or {}).get(a.id) or {}
        if not reads[a.id]["healthy"]:
            health = "RED: " + str(reads[a.id]["why"])[:44]
        elif paused:
            health = "PAUSED: " + str(paused.get("why"))[:40]
        elif fp := fragile_paused(st, a, now):                          # v6.1 item 5: over 5% bounces: no cold mail
            health = "PAUSED: " + fp[:40]
        elif fragile_cap(st, a, now) is not None:
            health = "fragile (bounces)"
        else:
            health = "ok" if not ambiguous else "ok (confirming a send)"
        blockers = mailbox_blockers(a, st, now, cap, used, is_open, rule)
        rows.append({"mailbox": a.label, "id": a.id, "last_auth_read_ok": _short_et(state.get("last_auth_read_ok")),
                     "last_smtp_accept": _short_et(state.get("last_smtp_accept")), "bounce7": f"{100 * hard / week:.1f}" if week else "-",
                     "sent_cap": f"{used}/{cap}",
                     "unanswered_followups_today": followups.used_today(st, now, a.id),
                     "unanswered_followup_cap": UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT,
                     "eligible": 0 if paused or used >= cap else len(mine), "queue_eligible": len(deals) + len(partners),
                     # v6.2: per mailbox and never blocking: queue items this mailbox can't take that another one could (fragile: free
                     # webmail only; partner share used). Operator holds are a queue fact, printed once under the table.
                     "held": max(0, len(deals) + len(partners) - len(mine)), "ambiguous": ambiguous,
                     "skips": (blockers + reasons)[:3],
                     "writer_host": str(holder.get("host") or "none").split(".")[0], "health": health})
    return rows


def item_skip_reasons(items: list[dict[str, Any]], st: dict[str, Any], ctx: "Context", now: datetime, top: int = 3) -> list[str]:
    """The most common reasons unsent queue items can't go now ("reason (count)"), shortened to the part before a colon / parenthesis."""
    attempts = st.get("attempts") or {}
    counts: dict[str, int] = {}
    for i in items:
        if i.get("status") == "sent":
            continue
        if attempts.get(i.get("id") or i.get("street_key"), 0) >= MAX_ATTEMPTS:
            why = "gave up after repeated failures"
        else:
            r = refusal(i, ctx, now)
            if r is None:
                continue
            why = re.split(r"[:(;]", str(r[1]), maxsplit=1)[0].strip()[:60] or r[0]
        counts[why] = counts.get(why, 0) + 1
    return [f"{k} ({v})" for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top]]


def mailbox_blockers(a: Any, st: dict[str, Any], now: datetime, cap: int, used: int, is_open: bool, rule: str) -> list[str]:
    """What stops THIS mailbox from sending now, before any queue item is looked at."""
    out = []
    if not is_open:
        out.append(f"cold window {rule}")
    if p := pause_active(st, now, a.id):
        out.append("paused: " + str(p.get("why") or "")[:50])
    if fp := fragile_paused(st, a, now):
        out.append(fp[:60])
    elif fragile_cap(st, a, now) is not None:
        out.append("fragile: free webmail only")
    if used >= cap:
        out.append(f"cap reached ({used}/{cap})")
    nxt = parse_iso(acct_state(st, a.id).get("next_send_after"))
    if nxt and now.astimezone(timezone.utc) < nxt:
        out.append(f"gap until {nxt.astimezone(ET).strftime('%-I:%M %p')} ET")
    if not read_since_wake(st, a.id, now):
        out.append("inbox not read since waking")
    return out


def fill_report(st: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    """Per mailbox: cap, sends in 24 h, items it could send now and the top 3 reasons it isn't sending more."""
    return [{"mailbox": r["mailbox"], "id": r["id"], "cap": int(str(r["sent_cap"]).split("/")[1]), "sent_24h": int(str(r["sent_cap"]).split("/")[0]),
             "eligible": r["eligible"], "health": r["health"], "skips": r.get("skips") or []} for r in status_rows(st, now)]


def fill_report_text(rows: list[dict[str, Any]], now: datetime) -> str:
    is_open, rule = cold_window(now)
    lines = [f"FILL REPORT  {now.astimezone(ET):%Y-%m-%d %H:%M} ET  cold window {rule}"]
    w = max([len(r["mailbox"]) for r in rows] + [7])
    lines.append(f"{'mailbox'.ljust(w)} | sent/cap | eligible | top reasons it isn't sending more")
    for r in rows:
        lines.append(f"{r['mailbox'].ljust(w)} | {str(r['sent_24h']) + '/' + str(r['cap']):>8} | {r['eligible']:>8} | "
                     + ("; ".join(r["skips"]) or "-"))
    return "\n".join(lines)


def cmd_fill_report(args: argparse.Namespace) -> int:
    st = load_state()
    now = parse_et(args.now) if getattr(args, "now", None) else now_et()
    rows = fill_report(st, now)
    print(json.dumps(rows, indent=1) if getattr(args, "json", False) else fill_report_text(rows, now))
    return 0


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


def status_report(st: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Every figure of --status at one instant `now` (the clock is passed in, so the report and the pipeline board can never disagree about the time)."""
    p = pause_active(st, now)
    reads = mailbox_read_health(st, now)
    return {"now_et": now.astimezone(ET).strftime("%Y-%m-%d %H:%M"), "regime": regime(now), "operator_held": sum(1 for i in [*load_queue(), *load_partner_queue()] if i.get("held") or i.get("hand_only")),
            "window_open": cold_window(now)[0], "window_rule": cold_window(now)[1], "paused": p,
            "owner": ownership_block() or "this machine", "wake": wake_hold(st, now), "writer": WriterLock().read(),
            "sent_24h": sent_in_last(st, now), "own_sends": len(st["sends"]), "bounced": len(st["bounced"]),
            "unconfirmed_sends": len(outbox_unresolved()), "next_send_after": st.get("next_send_after"), "last_poll": st["poll"].get("last_poll"),
            "disk_ok": disk_ok(), "queue": len(load_queue()), "partner_queue": len(load_partner_queue()),
            "partner_sent_24h": sent_in_last(st, now, track="partner"), "free_gb": gb(free_bytes()),
            # v7.3 (Dec 12): keyed by the mailbox id ("primary", "pool5" ...): the six Workspace seats share two local parts
            # (maharsh@ / acquisitions@ on three domains), and keying by the label collapsed them into 2 entries
            "mailboxes": {a.id: {"id": a.id, "label": a.label, "sent_24h": sent_in_last(st, now, account=a.id), "cap": account_cap(a, st, now),
                                    "bounce_probation": (f"fragile: {fragile_cap(st, a, now)} a day, free-mail recipients only" if fragile_cap(st, a, now) is not None
                                                         else (f"{bounce_health_factor(st, a, now):.0%} of normal" if bounce_health_factor(st, a, now) < 1 else None)),
                                    "day": account_day(st, a, now), "paused": (pause_active(st, now, a.id) or {}).get("why")}
                          for a in load_accounts()},
            "mailbox_reads": reads,
            "health": ("RED: " + "; ".join(f"{k}: {v['why']}" for k, v in reads.items() if not v["healthy"])
                       if not all(v["healthy"] for v in reads.values()) else "ok"),
            "touch2": touch2_paused(now) or "active",
            "alerts": push_notify.configured(),
            "google_voice": {"linked_numbers": len(gv.load(GV_PATH)["phones"]), "texts_recorded": len(gv.load(GV_PATH)["events"])},
            "state_gate": {"blocked": sorted(state_rules().blocked), "no_buyer_marketing": sorted(state_rules().not_cleared)},
            "last_health": st.get("health") or None}


def status_text(st: dict[str, Any], now: datetime) -> str:
    r = status_report(st, now)
    writer = r["writer"] or {}
    lines = [f"WHOLESALE RUNNER  {r['now_et']} ET  {r['regime']} regime  cold window {r['window_rule']}",
             tm.render_mailbox_table(status_rows(st, now)),
             f"queue holds (operator): {r['operator_held']} items (they never block a mailbox; the held column is per mailbox)", "",
             f"owner: {r['owner']}",
             f"writer: " + (f"pid {writer.get('pid')} on {writer.get('host')} ({writer.get('git_sha')}), heartbeat {_short_et(writer.get('heartbeat_utc'))} ET" if writer else "no runner holds the lock"),
             f"cold sends in 24 h: {r['sent_24h']} (partner {r['partner_sent_24h']}); unconfirmed sends: {r['unconfirmed_sends']}; queue: {r['queue']} deals, {r['partner_queue']} partners",
             f"Touch 2: {r['touch2']}; free disk {r['free_gb']} GB; phone alerts: ntfy {'on' if r['alerts']['ntfy'] else 'NOT SET'}, healthchecks {'on' if r['alerts']['healthchecks'] else 'NOT SET'}",
             f"health: {r['health']}" + (f"; paused: {r['paused'].get('why')}" if r["paused"] else "") + (f"; {r['wake']}" if r["wake"] else "")]
    return "\n".join(lines)


def cmd_status(args: argparse.Namespace) -> int:
    st = load_state()
    now = parse_et(args.now) if getattr(args, "now", None) else now_et()
    if getattr(args, "json", False):
        print(json.dumps({**status_report(st, now), "table": status_rows(st, now)}, indent=1))
    else:
        print(status_text(st, now))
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
    st["dnc_removed"] = [e for e in st.get("dnc_removed") or [] if str(e).strip().lower() != addr]     # a new stop beats an earlier --undnc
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
    try:
        raw = read_json(SNIPER_CONTROL_PATH, {})
    except safe_state.StateCorrupt:
        return {}                                               # fail closed: no daily sniper until it is fixed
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
AUTO_NEG_EVERY = timedelta(seconds=int(os.environ.get("AUTO_NEG_EVERY_SECONDS", "60") or 60))   # v7.6: 60s Live Conversation polling


def tick_auto_negotiator(now: datetime, st: dict[str, Any]) -> str | None:
    """Start one pass of the reply engine (`mail_hub.py --auto-run`) in the background every 2 minutes, 24/7 across all 11 mailboxes.
    Per-mailbox isolation ensures one slow mailbox never delays the other 10."""
    try:
        ctl = read_json(DROPS / "auto_negotiator_control.json", {})
    except safe_state.StateCorrupt:
        return None                                             # fail closed: no reply engine until it is fixed
    if not AUTO_NEG_ENABLED or (isinstance(ctl, dict) and ctl.get("enabled") is False):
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


def tick_priority_desk(now, st):
    from engine import deal_ledger, desk_dispatch, mailbox_pool, offer_letter
    if not deal_ledger.path().exists() or ownership_block():
        return {}
    result = {"offers": offer_letter.send_pending(now, limit=11)}
    desk_dispatch.reconcile_metro(now)
    try:                                                        # v6.5: an acceptance's shortlist is staged now, so the metro dispatch
        from engine import buyer_shortlist                     # below sends its first buyer in this same cycle
        if (staged := buyer_shortlist.blast_due(now)).get("shortlist_staged"):
            result["shortlist"] = staged
    except Exception as exc:                                    # noqa: BLE001 - never stops the sender
        log(f"buyer shortlist blast failed ({type(exc).__name__})")
    contract_waiting = 0
    try:                                                        # v7.5: a signed deal stages every uncontacted local buyer (e-mail, then text)
        from engine import contract_blast
        swept = contract_blast.sweep(now)
        if swept.get("email_staged") or swept.get("sms_staged") or swept.get("revived") or swept.get("rekeyed"):
            result["contract_blast"] = {k: v for k, v in swept.items() if isinstance(v, int)}
        contract_waiting = contract_blast.pending()
    except Exception as exc:                                    # noqa: BLE001 - never stops the sender
        log(f"contract blast failed ({type(exc).__name__})")
    local = now.astimezone(ET)
    hunt_only = False
    if local.weekday() >= 6 or not (8, 30) <= (local.hour, local.minute) < (17, 30):
        # v6.2c-2 item 2: an UNDER_CONTRACT / BUYER_HUNT deal's buyer pitches keep draining 8 AM-8 PM every day (each deal's local hours are
        # checked again in dispatch); the per-mailbox caps, the mailbox gap and the fleet gap are unchanged
        if not (8 <= local.hour < 21 and desk_dispatch.pending_hunt_pitches()):
            return result
        hunt_only = True
    if wake_hold(st, now) or restore_hold(now) or history_rolled_back(st) or not disk_ok():
        return result
    st = load_state()
    if (due := parse_iso(st.get("next_send_after"))) and due > now:
        return result
    accounts = load_accounts()
    fragile = fragile_ids(st, accounts, now)
    reads = mailbox_read_health(st, now, accounts)
    caps = {a.id: account_cap(a, st, now) for a in accounts}
    used = {a.id: max(sent_in_last(st, now, account=a.id), mailbox_sends_24h(st, now, a.id)) for a in accounts}   # v5.6: one ledger
    choices = [a for a in accounts if a.id not in fragile and used[a.id] < caps[a.id]
               and reads[a.id]["healthy"] and not pause_active(st, now, a.id) and mailbox_pool.ready(a, st, now)
               and read_since_wake(st, a.id, now)
               and (parse_iso(acct_state(st, a.id).get("next_send_after")) or now) <= now]
    checkins_due = bool(choices) and not hunt_only and RELATIONSHIP_SLOT and _checkins_due(now)
    if choices and (hunt_only or checkins_due or desk_dispatch.pending_hunt_pitches() or any(a.get("kind") == "metro_pitch" and a.get("status") == "pending"
                       for d in deal_ledger.doc()["deals"].values() for a in d.get("actions", {}).values())):
        verified = []
        for account in choices:
            try:
                sent = sent_index_for(account, now)
            except (OSError, RuntimeError, imaplib.IMAP4.error):
                continue
            if sent.latest and (now - sent.latest).total_seconds() < MANUAL_GAP_SECONDS:
                continue
            used[account.id] = max(used[account.id], sent.count_24h_external)          # v5.6: every external send counts
            if used[account.id] < caps[account.id]:
                verified.append(account)
        sent_list = []
        for _ in range(PITCHES_PER_CYCLE):             # v6.7: up to N buyer pitches a cycle, each from a different mailbox under its cap and gap
            if not verified or STOP.is_set():
                break
            out = None
            if PREWARM_SLOT and len(sent_list) == 1 and not hunt_only and not contract_waiting:  # v6.7: 2nd slot = a teaser (v7.5: not
                                                                                                # while a signed deal's pitches wait)
                out = desk_dispatch.dispatch(now, verified, st, used, caps, metro_only=True, prewarm=True)
            if not out or out.get("action") != "sent":
                out = desk_dispatch.dispatch(now, verified, st, used, caps, metro_only=True, hunting_only=hunt_only)
            if (PREWARM_FALLBACK and PREWARM_SLOT and not hunt_only and len(sent_list) != 1 and not contract_waiting
                    and (not out or out.get("action") != "sent")):          # v6.8 (Dec 10: 57 Woodrow / 41 Northlawn / 40 Ohio St teasers
                out = desk_dispatch.dispatch(now, verified, st, used, caps, metro_only=True, prewarm=True)   # never tried): a slot the
            if not out or out.get("action") != "sent":                    # hunt or the metro share left empty pre-warms another deal
                break
            sent_list.append(out)
            used[out["account"]] = used.get(out["account"], 0) + 1
            verified = [a for a in verified if a.id != out["account"]]      # that mailbox now waits its own 8-12 minute gap
            st = load_state()
        if sent_list:
            result["metro"] = sent_list[0]
            result["metro_sent"] = len(sent_list)
        if checkins_due and verified and not STOP.is_set():         # v7.1: one buyer relationship check-in a cycle, from a mailbox the
            try:                                                    # pitches left free, through the pitch gates (engine/buyer_relationships)
                from engine import buyer_relationships
                if (out := buyer_relationships.dispatch_one(now, verified, load_state(), used, caps)):
                    result["checkin"] = out
            except Exception as exc:                                # noqa: BLE001 - never stops the sender
                log(f"buyer check-in failed ({type(exc).__name__})")
    return result


RELATIONSHIP_SLOT = True      # v7.1: tick_priority_desk sends one buyer relationship check-in a cycle (tests turn it off)


def _checkins_due(now):
    try:
        from engine import buyer_relationships
        return buyer_relationships.has_due(now)
    except Exception:                                               # noqa: BLE001
        return False


def cmd_sms_brake_report(args: argparse.Namespace, now: datetime | None = None) -> int:
    """v5.6: what the SMS carrier brake counted. Only spam / policy codes (40002 40300 40008 40012 40003) are strikes; 3+ strikes in a
    number's latest 25 attempts throttle it. Prints codes and counts only (no recipient numbers)."""
    from engine import sms_transport
    report = sms_transport.brake_report(now or now_et())
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    if not report:
        print("no SMS sent in the last 24 hours")
        return 0
    for sender, r in sorted(report.items()):
        print(f"...{str(sender)[-4:]}: {'THROTTLED' if r['throttled'] else 'ok'} | strikes {r['strikes']}/{r['attempts']} in the latest "
              f"{sms_transport.BRAKE_WINDOW} | strike codes {r['strike_codes'] or '-'} | not strikes {r['not_strikes'] or '-'} | "
              f"24 h: {r['sent_last_hours']} sent, codes {r['codes_last_hours'] or '-'}")
    if undocumented := sorted({c for r in report.values() for c in (r.get("codes_last_hours") or {})} & sms_transport.UNDOCUMENTED):
        print(f"undocumented Telnyx codes in 24 h: {', '.join(undocumented)} (on no published Telnyx error page: no strike, the number gets "
              f"no cold text for 7 days; ask Telnyx support what it means)")
    return 0


# v6.1 item 1: the reply pass starts every 2 minutes and used to stop every cold send while it ran (most of the business day on Dec 8).
# Replies and cold mail keep their own gaps, caps and outbox records, so cold sends go on beside it.
REPLY_PASS_BLOCKS_SEND = os.environ.get("REPLY_PASS_BLOCKS_SEND", "").strip().lower() in ("1", "true", "yes", "on")


def reply_pass_busy():
    if not AUTO_NEG_ENABLED:
        return False
    try:
        with file_lock("auto_negotiator", timeout=0):
            return False
    except TimeoutError:
        return True


SEND_DRAIN_SECONDS = 270               # v5.6 (v5.8: 150 -> 270, just under the 5-minute poll): after a send, keep sending in this cycle ...
PITCHES_IN_PRIORITY_ONLY = os.environ.get("PITCHES_IN_PRIORITY_ONLY", "on").lower() not in {"0", "off", "false", "no"}
PREWARM_FALLBACK = True   # v6.8: an empty pitch slot pre-warms a non-hunting deal
PREWARM_SLOT = os.environ.get("PREWARM_SLOT", "on").lower() not in {"0", "off", "false", "no"}
PITCHES_PER_CYCLE = max(1, int(os.environ.get("PITCHES_PER_CYCLE", "25") or 25))   # v6.7/v7.8: clear 25+ buyer pitches per cycle across healthy mailboxes
SEND_DRAIN_MAX = 6                     # ... at most this many more, each after the fleet-wide gap (45-100 s), until the next poll is due
BUYER_PRIORITY_V78 = True              # v7.8: prioritize active UC/BUYER_HUNT buyer pitches across 50%+ healthy mailboxes & clear inside 24h
BUYER_CAPACITY_SHARE = 0.50
_drain_sleep: Callable[[float], None] = lambda seconds: STOP.wait(seconds)   # v6.2 step 4: interruptible


def _has_active_buyer_shortlists() -> bool:
    """True when any active UNDER_CONTRACT or BUYER_HUNT deal still has pending/unpitched buyers."""
    try:
        from engine import buyer_shortlist, deal_ledger
        deals = (deal_ledger.doc() or {}).get("deals") or {}
    except Exception:  # noqa: BLE001
        return False
    for deal in deals.values():
        if not isinstance(deal, dict) or deal.get("stage") in {"DEAD", "ASSIGNED_CLOSED"}:
            continue
        is_uc = deal.get("stage") == "UNDER_CONTRACT" or bool(deal.get("contract_executed"))
        is_hunt = deal.get("status") == "BUYER_HUNT"
        if not (is_uc or is_hunt):
            continue
        pending_pitches = any(
            a.get("kind") in {"pitch", "metro_pitch"} and a.get("status") == "pending"
            for a in (deal.get("actions") or {}).values()
        )
        if pending_pitches or buyer_shortlist._unpitched_shortlist_ids(deal):
            return True
    return False


def _seller_cold_held_for_buyers(st: dict[str, Any], now: datetime) -> bool:
    """While UNDER_CONTRACT / BUYER_HUNT shortlists remain, reserve 50% of healthy mailbox capacity for buyer blasts."""
    if not BUYER_PRIORITY_V78 or not _has_active_buyer_shortlists():
        return False
    from engine import buyer_shortlist
    try:
        accts = [a for a in load_accounts() if not pause_active(st, now, a.id)]
    except Exception:  # noqa: BLE001
        return False
    total_cap = sum(account_cap(a, st, now) for a in accts)
    if total_cap <= 0:
        return False
    seller_cap = max(1, int(total_cap * (1.0 - BUYER_CAPACITY_SHARE)))
    day_ago = now.astimezone(timezone.utc) - timedelta(hours=24)
    seller_24h = sum(
        1 for r in st.get("sends") or ()
        if not is_warm(r) and not is_partner(r) and r.get("kind") not in followups.STAGES
        and _is_sent_status(str(r.get("status") or ""))
        and (ts := parse_iso(r.get("timestamp"))) is not None and ts.astimezone(timezone.utc) >= day_ago
    )
    # Only enforce when no cold-buyer emails remain or once seller sends reach 50% of healthy capacity
    return seller_24h >= seller_cap and bool(buyer_shortlist)


# 2026-12-12: the 11-mailbox poll takes longer than POLL_EVERY, so poll_due() was already True when the drain started and the drain never
# sent anything ("tick (drain)" absent from the log for days): one cold send per 8-11 minute cycle, ~60 a day against ~270 of caps. The
# drain is bounded by its own budget (SEND_DRAIN_SECONDS, so the next poll is at most ~4.5 minutes late); a due poll stops it only when
# it is an hour overdue (a hung poll). Measured live: one cycle (poll + reply pass + hooks) takes 12-14 minutes.
DRAIN_POLL_GRACE_SECONDS = 3600


def _poll_blocks_drain(st: dict[str, Any], now: datetime) -> bool:
    return poll_due(st, now - timedelta(seconds=DRAIN_POLL_GRACE_SECONDS))


def drain_sends(queue: list[dict[str, Any]], partners: list[dict[str, Any]], start_at: datetime | None) -> list[dict[str, Any]]:
    """v5.6 item 23: on Dec 8 one send per 6-10 minute cycle left the 11 mailboxes at 108 of ~282. After a send this waits out the fleet-wide
    gap (st["next_send_after"]) and asks tick_send again: the same caps, per-mailbox 8-12 minute gaps, cold window and gates decide. It stops at
    the first non-send, when the next inbox poll is due, or after SEND_DRAIN_SECONDS. No cap is raised."""
    sent: list[dict[str, Any]] = []
    deadline = time.monotonic() + SEND_DRAIN_SECONDS
    for _ in range(SEND_DRAIN_MAX):
        if STOP.is_set():                                       # v6.2 step 4: no new work once a stop was asked for
            break
        st = load_state()
        now = now_et()
        if _poll_blocks_drain(st, now) or regime(now) != "business":
            break
        nxt = parse_iso(st.get("next_send_after"))
        wait = max(0.0, (nxt - now.astimezone(timezone.utc)).total_seconds()) if nxt else 0.0
        if time.monotonic() + wait > deadline:
            break
        if wait:
            _drain_sleep(wait + 1)
            if poll_due(load_state(), now_et()):
                break
        if STOP.is_set():
            break
        if BUYER_PRIORITY_V78 and _has_active_buyer_shortlists():
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                p_res = tick_priority_desk(now_et(), load_state())
                if p_res and (p_res.get("metro") or p_res.get("contract_blast") or p_res.get("shortlist_blasts")):
                    sent.append({"action": "priority_desk", **p_res})
        st_cur = load_state()
        if _seller_cold_held_for_buyers(st_cur, now_et()):
            break
        res = tick_send(now_et(), queue=queue, st=st_cur, start_at=start_at, partner_queue=partners)
        ready_at = parse_iso((res or {}).get("ready_at"))
        if (res or {}).get("action") == "wait" and ready_at:   # v5.8: only a per-mailbox gap stands in the way: wait it out if it fits
            gap = max(0.0, (ready_at - now_et().astimezone(timezone.utc)).total_seconds())
            if time.monotonic() + gap + 1 <= deadline and not poll_due(load_state(), now_et() + timedelta(seconds=gap + 1)):
                _drain_sleep(gap + 1)
                res = tick_send(now_et(), queue=queue, st=load_state(), start_at=start_at, partner_queue=partners)
        if (res or {}).get("action") != "sent":
            break
        log(f"tick (drain): {res}")
        sent.append(res)
    return sent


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
    now = now_et()
    out["auto_negotiator"] = tick_auto_negotiator(now, load_state())
    out["sniper"] = tick_sniper(now, load_state())
    now, st = now_et(), load_state()
    out["watchdog"] = tick_watchdog(now, st)
    settled = reconcile_outbox(now, st)
    if settled:
        out["outbox"] = settled
    if STOP.is_set():                                           # v6.2 step 4: a stop was asked for: pick no new work
        out["send"] = {"action": "wait", "why": "stopping"}
    elif REPLY_PASS_BLOCKS_SEND and (out["auto_negotiator"] == "started" or reply_pass_busy()):
        out["send"] = {"action": "wait", "why": "the inbound reply pass is running"}
    else:
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            priority = tick_priority_desk(now, st)
            if priority:
                out["priority_desk"] = priority
        if reply_window_open(now):
            with contextlib.suppress(Exception):
                wf = tick_warm_followups(now, st=load_state(), queue=queue, partner_queue=partners)
                if wf:
                    out["warm_followup"] = wf
        if regime(now) == "business":
            try:
                bump = tick_unanswered_followups(now, st=load_state(), queue=queue + partners, start_at=start_at)
                if bump:
                    out["unanswered_followup"] = bump
            except Exception as exc:
                log(f"unanswered follow-up pass failed ({type(exc).__name__})")
            pitched = (out.get("priority_desk") or {}).get("metro")
            if pitched:
                out["pitch"] = pitched
            # v6.7: a buyer pitch no longer takes the cycle's cold send: cold mail goes from the other mailboxes in the same cycle
            st_now = load_state()
            if _seller_cold_held_for_buyers(st_now, now):
                out["send"] = {"action": "wait", "why": "buyer_shortlist_priority"}
            else:
                out["send"] = tick_send(now, queue=queue, st=st_now, start_at=start_at, partner_queue=partners)
            if (pitched or (out["send"] or {}).get("action") == "sent") and SEND_DRAIN_SECONDS:
                more = drain_sends(queue, partners, start_at)          # v5.6: more than one send per cycle, every gate unchanged
                if more:
                    out["drained"] = more
            if pitched and (out["send"] or {}).get("action") != "sent":
                out["send"] = pitched
        else:
            out["send"] = {"action": "off_hours", "why": "evenings, nights and Sundays: no cold mail; replies and opt-outs are still read"}
    st = load_state()
    hooks = tick_hooks(now, st)
    if hooks:
        out["hooks"] = hooks
    snap = parse_iso((st.get("status_snapshot") or {}).get("at"))
    if snap is None or now.astimezone(timezone.utc) - snap >= SNAPSHOT_EVERY:      # the independent watchdog's --status reads this
        with contextlib.suppress(Exception):
            st["status_snapshot"] = {"at": utc_iso(now), "rows": status_rows(st, now, queue=queue, partner_queue=partners)}
            save_state(st)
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


REFUSE_SLEEP_SECONDS = 300          # a runner that may not run waits before exiting, so launchd's KeepAlive does not spin
MARK_EVERY = timedelta(seconds=60)


def _refused(why: str, *, wait: bool) -> int:
    log(f"NOT RUNNING: {why}", "error")
    push_notify.red("runner-refused", "The sender refused to start: " + why.split(":")[0], episode=now_et().strftime("%Y%m%d"))
    if wait:
        time.sleep(REFUSE_SLEEP_SECONDS)
    return 3


@contextlib.contextmanager
def owning_the_queue():
    """The writer lock for as long as this block runs; every send inside re-verifies it."""
    global ACTIVE_WRITER
    writer = WriterLock()
    writer.acquire()
    ACTIVE_WRITER = writer
    try:
        yield writer
    finally:
        ACTIVE_WRITER = None
        writer.release()


def cmd_once(args: argparse.Namespace) -> int:
    start_at = parse_et(args.start_at) if args.start_at else None
    elsewhere = ownership_block()
    if elsewhere:
        print(f"not running: {elsewhere}")
        return 3
    with single_instance():
        try:
            with owning_the_queue():
                resolve_pending(load_state(), now_et())
                print(json.dumps(one_cycle(start_at), default=str, indent=1))
        except WriterBusy as exc:
            print(f"not running: another runner owns the queue ({exc})")
            return 3
    return 0


def mark_runner(now: datetime, writer: "WriterLock") -> None:
    st = load_state()
    st["runner"] = {"mode": "continuous", "last_tick": utc_iso(now), "host": socket.gethostname(), "pid": writer.pid, "git_sha": git_sha()}
    save_state(st)


def run_forever(start_at: datetime | None, writer: "WriterLock", *, clock: WakeClock | None = None, caffeine: Caffeine | None = None,
                sleep: Callable[[float], None] | None = None, cycles: int | None = None) -> int:
    """The loop: wake check, lock heartbeat, caffeinate, one cycle, the dead-man's ping. `cycles` bounds it for tests."""
    clock = clock or WakeClock()
    caffeine = caffeine or Caffeine()
    sleep = sleep or (lambda seconds: STOP.wait(seconds))       # v6.2 step 4: a stop request wakes the loop at once
    now = now_et()
    st = load_state()
    last = parse_iso((st.get("runner") or {}).get("last_tick"))
    away = (now.astimezone(timezone.utc) - last).total_seconds() if last else None
    if away is None or away > WAKE_GAP_SECONDS:                 # first start, or off / asleep before this one: the same care as after a sleep
        note_wake(st, now, away or 0)
        save_state(st)
        log(("first start" if away is None else f"back after {away / 60:.0f} minutes away") + ": inboxes first, sends after a settling pause", "warning")
    failures, expected, done, marked = 0, 20.0, 0, None
    clock.tick(expected)
    try:
        while (cycles is None or done < cycles) and not STOP.is_set():
            done += 1
            slept = clock.tick(expected)
            now = now_et()
            if slept:
                with contextlib.suppress(Exception):
                    st = load_state()
                    note_wake(st, now, slept)
                    save_state(st)
                    log(f"woke after {slept / 60:.0f} minutes asleep: inboxes first, sends after a settling pause", "warning")
            elif getattr(clock, "slow", 0.0):
                log(f"slow cycle: {clock.slow / 60:.0f} minutes past the expected one (not a sleep: no settling pause)")
            try:
                writer.heartbeat(now)
            except WriterLost as exc:
                log(f"STOPPING: {exc}", "error")
                push_notify.red("writer-lock-lost", "The sender lost its writer lock and stopped.", episode=utc_iso(now))
                heartbeat_ping(now, ok=False, why="writer lock lost")
                return 4
            caffeine.update()
            try:
                out = one_cycle(start_at)
                failures = 0
                send = out.get("send") or {}
                if send.get("action") in ("sent", "failed", "paused", "refused", "ambiguous"):
                    log(f"tick: {send}")
                if marked is None or now - marked >= MARK_EVERY:
                    mark_runner(now, writer)
                    marked = now
                ok, why = pass_health(load_state(), now)
                heartbeat_ping(now, ok=ok, why=why)
            except Exception as exc:                            # noqa: BLE001 - the daemon never dies on one bad tick
                failures += 1
                log(f"tick error #{failures}: {type(exc).__name__}: {mail.redact(str(exc))[:200]}", "error")
                if isinstance(exc, safe_state.StateCorrupt):
                    heartbeat_ping(now, ok=False, why="a state file is damaged with no verified backup")
                if failures == STUCK_AFTER:                     # a crash loop must reach the operator (2026-11-22: 16 hours of silence)
                    push_notify.red("sender-stuck", f"The sender failed {failures} cycles in a row ({type(exc).__name__}). Nothing is sent or read.", episode=utc_iso(now))
                    with contextlib.suppress(Exception):
                        mail_self(f"{WARN_TAG} sender is stuck: {type(exc).__name__} x{failures}",
                                  f"The national autopilot has failed {failures} cycles in a row ({type(exc).__name__}). Nothing is being sent or "
                                  "polled until it is fixed; see logs/mac_runner.log.")
                if failures >= STUCK_AFTER:
                    heartbeat_ping(now, ok=False, why=f"{failures} failed cycles ({type(exc).__name__})")
            expected = float(min(300, 20 * (1 + failures)))
            if (cycles is None or done < cycles) and not STOP.is_set():
                sleep(expected)
    finally:
        caffeine.stop()
    if STOP.is_set():
        log("stopped cleanly: no send in flight, writer lock released")
    return 0


def _on_stop(_signum: int, _frame: Any) -> None:                # launchctl bootout / systemctl stop: leave cleanly, releasing the lock
    STOP.set()
    if in_flight():                                             # never cut an SMTP DATA in half: the loop leaves after it is settled
        log("stop signal: finishing the send in flight, then stopping")
        return
    log("stop signal: releasing the writer lock")
    raise SystemExit(0)


def install_stop_handler() -> Any:
    """v6.2 step 4: SIGTERM (and SIGINT) set STOP; with no SMTP in flight the process leaves at once. Returns the previous SIGTERM handler."""
    previous = signal.signal(signal.SIGTERM, _on_stop)
    with contextlib.suppress(ValueError):
        signal.signal(signal.SIGINT, _on_stop)
    return previous


def cmd_daemon(args: argparse.Namespace) -> int:
    start_at = parse_et(args.start_at) if args.start_at else None
    if args.log_file:
        setup_file_logging(Path(args.log_file))
    elsewhere = ownership_block()
    if elsewhere:
        return _refused(elsewhere, wait=True)

    previous = install_stop_handler()
    try:
        with single_instance():
            with owning_the_queue() as writer:
                log(f"national autopilot started (cap {DAILY_CAP}/24h, cold hours Mon-Fri 8:30-5:30 / Sat 8:30-11:30 ET, polls 24/7, replies 8-8 daily, start_at={start_at})")
                with contextlib.suppress(Exception):
                    n = resolve_pending(load_state(), now_et())
                    if n:
                        log(f"resolved {n} unfinished send(s) against Gmail Sent")
                return run_forever(start_at, writer)
    except WriterBusy as exc:
        return _refused(f"another runner owns the queue: {exc}", wait=True)
    except SystemExit as exc:
        if isinstance(exc.code, str):                           # single_instance: another daemon of this checkout holds the lock
            return _refused(exc.code, wait=True)
        raise
    finally:
        signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--build-queue", action="store_true", help="parse SEND_WAVE4_AUDITED.md into national_send_queue.json")
    ap.add_argument("--skip", action="append", help="with --build-queue: skip a deal (street / id / address text)")
    ap.add_argument("--alt", action="append", help="with --build-queue: use an alternate (A1 ...) in place of a skipped deal")
    ap.add_argument("--dry-run", action="store_true", help="print the ranked queue for the next window; send nothing")
    ap.add_argument("--no-dns", action="store_true", help="dry run without the live DNS check")
    ap.add_argument("--now", help="dry run / --status / --export-crm as of this Eastern time (ISO)")
    ap.add_argument("--once", action="store_true", help="one poll + one send decision, then exit")
    ap.add_argument("--daemon", action="store_true", help="run forever: send inside the window, poll every 5 minutes")
    ap.add_argument("--start-at", help="never send before this Eastern time (ISO); polling is unaffected")
    ap.add_argument("--status", action="store_true", help="the one-screen health table (--json for every figure; --now to see it as of a given time)")
    ap.add_argument("--json", action="store_true", help="with --status / --fill-report: machine-readable")
    ap.add_argument("--fill-report", action="store_true", help="per mailbox: cap, sends in 24 h, items it could send now, the top 3 reasons it isn't sending more")
    ap.add_argument("--log-file", help="with --daemon: write structured, rotating JSON-line logs there instead of stdout")
    ap.add_argument("--run-hook", choices=tuple(HOOKS), help="run the registered hooks of one kind (the daemon starts this as its own process)")
    ap.add_argument("--telemetry-report", action="store_true", help="print the event ledger report (reply / bounce / opt-out rates by state, script, segment, mailbox); read-only")
    ap.add_argument("--telemetry-days", type=int, default=30, help="window for --telemetry-report")
    ap.add_argument("--sms-brake-report", action="store_true",
                    help="v5.6: the SMS carrier brake per sending number: latest-25 window, strikes (spam / policy codes 40002 40300 "
                         "40008 40012 40003 only) and every other Telnyx code seen (--json for machine output)")
    ap.add_argument("--resume", nargs="?", const="all", metavar="MAILBOX",
                    help="clear a bounce-brake pause (after you looked at why): every braked mailbox, or just the one named; never an operator hold")
    ap.add_argument("--hold", nargs="+", action="extend", metavar="ID", help="keep queued items out of sends (id / street / address text): `--hold A B` or `--hold A --hold B`")
    ap.add_argument("--release", nargs="+", action="extend", metavar="ID", help="release held items by id: `--release A B` or `--release A --release B`; "
                                                                               "add --dry-run to see what would change and write nothing")
    ap.add_argument("--dnc", help="add an e-mail address to the do-not-contact list")
    ap.add_argument("--undnc", metavar="EMAIL", help="take an address OFF the do-not-contact list (a mistaken opt-out)")
    ap.add_argument("--accept-state", action="store_true", help="accept the current send history as the true one (after a rollback stop)")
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
    ap.add_argument("--street", help="with --gv-link: the house, as in our e-mail subject (e.g. 'a second deal')")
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
    if args.run_hook:
        return run_hook(args.run_hook)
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
        snap = export_crm(parse_et(args.now) if args.now else None)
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
    if args.sms_brake_report:
        return cmd_sms_brake_report(args)
    if args.status:
        return cmd_status(args)
    if getattr(args, "fill_report", False):
        return cmd_fill_report(args)
    if args.resume:
        return cmd_resume(args)
    if args.dnc:
        return cmd_dnc(args)
    if args.undnc:
        return cmd_undnc(args)
    if args.accept_state:
        st = load_state()
        write_mark(st, reset=True)
        count, latest = _history(st)
        print(f"accepted: {count} confirmed sends on file, latest {latest or 'none'}")
        return 0
    if args.once:
        return cmd_once(args)
    if args.daemon:
        return cmd_daemon(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
