"""Phone pushes (ntfy.sh) and the external dead-man's switch (Healthchecks.io).

    send_push(title, message, priority="default", click_url=None, dedup_key=None, tags=None) -> bool
    ping_healthcheck(status="ok" | "fail", log_body="") -> bool
    emd_kill_switch(deal_ref, business_day) -> bool          (Business Day 7 / 8; the contract for engine/emd_tracker.py)

Settings come from .env: NTFY_TOPIC (an "https://ntfy.sh/" or "ntfy.sh/" prefix is stripped) and HEALTHCHECKS_PING_URL. Without them each call returns False and
does nothing. WHOLESALE_PUSH=off disables both.

Rules:
  * Only genuine high-signal events are pushed: a RED failure (watchdog, mailbox, daemon, damaged state), a hot seller reply or competing-offer deadline, a binding
    offer waiting for the operator's approval, and an earnest-money kill-switch day.
  * Nothing personal leaves the machine. ntfy.sh is a public relay (anyone who knows the topic can read it), so every title and message is scrubbed of e-mail
    addresses, phone numbers, street addresses and dollar amounts here, whatever the caller passed. The details stay in the operator's own inbox.
  * One event is pushed once. A SQLite ledger (state/push_ledger.sqlite, git-ignored) claims the dedup key before the request, and releases the claim only when the
    request failed, so a later call can try again.
  * The topic and the ping URL are secrets: they are never logged.

Standard library plus core.mail (certifi TLS context) and core.config (.env), so the independent watchdogs can use it.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
NTFY_URL = "https://ntfy.sh/"
TIMEOUT = 5                                                  # seconds, both services: an alert never stalls the sender
PRIORITIES = {"min": 1, "low": 2, "default": 3, "high": 4, "urgent": 5, "max": 5}
GMAIL_SEARCH = "https://mail.google.com/mail/u/0/#search/"
_TOPIC = re.compile(r"[A-Za-z0-9_-]{1,64}")

_EMAIL = re.compile(r"[\w.+'-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_STREET = re.compile(r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?(?:[A-Za-z0-9'.-]+\s+){0,3}?(?:St|Street|Ave|Avenue|Rd|Road|Dr|Drive|Ln|Lane|Blvd|Boulevard|Ct|Court|Pl|Place|Way|"
                     r"Ter|Terrace|Cir|Circle|Hwy|Pkwy|Parkway|Trl|Trail)\b\.?(?:\s*(?:#|apt|unit)\s*\w+)?", re.I)
_MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?\s?[kKmM]?\b")

Transport = Callable[[str, bytes, dict[str, str]], int]      # (url, body, headers) -> HTTP status


def enabled() -> bool:
    return os.environ.get("WHOLESALE_PUSH", "on").strip().lower() not in ("0", "off", "false", "no")


def _env(name: str) -> str:
    if not os.environ.get(name):
        try:
            from core.config import load_dotenv
            load_dotenv()
        except Exception:                                    # noqa: BLE001 - a missing .env is simply "not configured"
            pass
    return (os.environ.get(name) or "").strip().strip('"').strip("'")


def topic() -> str:
    """NTFY_TOPIC without any accidental URL prefix; "" when unset or not a valid ntfy topic."""
    raw = _env("NTFY_TOPIC")
    raw = re.sub(r"(?i)^\s*(?:https?://)?(?:www\.)?ntfy\.sh/", "", raw).strip().strip("/")
    return raw if _TOPIC.fullmatch(raw) else ""


def healthcheck_url() -> str:
    url = _env("HEALTHCHECKS_PING_URL").rstrip("/")
    url = url[: -len("/fail")] if url.endswith("/fail") else url
    return url if url.startswith("https://") else ""


def configured() -> dict[str, bool]:
    return {"ntfy": bool(topic()), "healthchecks": bool(healthcheck_url())}


def scrub(text: Any, limit: int = 300) -> str:
    """No e-mail address, phone number, street address or dollar amount leaves the machine."""
    t = str(text or "")
    for pattern, label in ((_EMAIL, "[e-mail]"), (_PHONE, "[phone]"), (_STREET, "[address]"), (_MONEY, "[amount]")):
        t = pattern.sub(label, t)
    return t.strip()[:limit]


def gmail_search(subject_tag: str) -> str:
    """A link that opens the operator's own Gmail on the alert e-mails (a fixed tag, never a name or a street)."""
    return GMAIL_SEARCH + urllib.request.quote(f"subject:{subject_tag}", safe="")


# -- the ledger -----------------------------------------------------------------------------------------------------------------------
def ledger_path() -> Path:
    explicit = os.environ.get("WHOLESALE_PUSH_LEDGER")
    if explicit:
        return Path(explicit)
    base = os.environ.get("NATIONAL_AUTOPILOT_STATE_DIR")
    if not base and os.environ.get("NATIONAL_AUTOPILOT_DROPS"):
        base = str(Path(os.environ["NATIONAL_AUTOPILOT_DROPS"]) / "state")
    return Path(base or ROOT / "state") / "push_ledger.sqlite"


def _connect() -> sqlite3.Connection:
    path = ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    def open_() -> sqlite3.Connection:
        con = sqlite3.connect(str(path), timeout=10)
        try:
            con.execute("CREATE TABLE IF NOT EXISTS pushed (dedup_key TEXT PRIMARY KEY, at TEXT NOT NULL, status TEXT NOT NULL)")
            con.commit()
        except sqlite3.DatabaseError:
            con.close()
            raise
        return con

    try:
        return open_()
    except sqlite3.OperationalError:
        raise
    except sqlite3.DatabaseError:                            # a damaged ledger: kept aside, a fresh one started (silencing every alert would be worse)
        os.replace(path, path.with_name(f"{path.name}.corrupt.{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}"))
        _log("push ledger was damaged: moved aside and restarted")
        return open_()


def _claim(key: str) -> bool:
    con = _connect()
    try:
        cur = con.execute("INSERT OR IGNORE INTO pushed (dedup_key, at, status) VALUES (?, ?, 'sending')", (key, datetime.now(timezone.utc).isoformat()))
        con.commit()
        return bool(cur.rowcount)
    finally:
        con.close()


def _settle(key: str, ok: bool) -> None:
    con = _connect()
    try:
        if ok:
            con.execute("UPDATE pushed SET status = 'sent' WHERE dedup_key = ?", (key,))
        else:
            con.execute("DELETE FROM pushed WHERE dedup_key = ?", (key,))        # not delivered: the next call may try again
        con.commit()
    finally:
        con.close()


def _log(text: str) -> None:
    print(f"push: {text}", file=sys.stderr, flush=True)


def _post(url: str, body: bytes, headers: dict[str, str]) -> int:
    from core import mail                                    # certifi: the python.org macOS build has no CA store
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=mail.ssl_context()) as resp:      # noqa: S310 - fixed https hosts only
        return int(resp.status)


TRANSPORT: Transport = _post                                 # tests replace it


# -- the two services ------------------------------------------------------------------------------------------------------------------
def allowed(category: str | None) -> bool:
    """`WHOLESALE_PUSH_ONLY` (comma list) limits phone pushes to those categories (operator 2026-12-04: ready_to_sign, call_required,
    10dlc); everything else stays in e-mail and logs. Unset = every push."""
    only = {c.strip() for c in os.environ.get("WHOLESALE_PUSH_ONLY", "").split(",") if c.strip()}
    return not only or (category or "") in only


def send_push(title: str, message: str, priority: str = "default", click_url: str | None = None, dedup_key: str | None = None,
              tags: list[str] | None = None, category: str | None = None) -> bool:
    """True when the push was accepted now. False when off, unconfigured, already sent, filtered, or the request failed. Never raises."""
    try:
        if not enabled() or not allowed(category):
            return False
        name = topic()
        if not name:
            return False
        title_s, message_s = scrub(title, 120), scrub(message)
        key = dedup_key or "auto:" + hashlib.sha256(f"{title_s}\n{message_s}".encode("utf-8")).hexdigest()[:32]
        if not _claim(key):
            return False
        payload: dict[str, Any] = {"topic": name, "title": title_s, "message": message_s or title_s, "priority": PRIORITIES.get(priority, 3)}
        if tags:
            payload["tags"] = [scrub(t, 30) for t in tags][:5]
        if click_url and click_url.startswith("https://"):
            payload["click"] = click_url
        ok = False
        try:
            ok = 200 <= TRANSPORT(NTFY_URL, json.dumps(payload).encode("utf-8"), {"Content-Type": "application/json"}) < 300
        except Exception as exc:                             # noqa: BLE001 - the class only: an HTTP error text can echo the request
            _log(f"ntfy request failed ({type(exc).__name__})")
        _settle(key, ok)
        return ok
    except Exception as exc:                                 # noqa: BLE001 - an alert problem never stops a send or a poll
        _log(f"push failed ({type(exc).__name__})")
        return False


def ping_healthcheck(status: str = "ok", log_body: str = "") -> bool:
    """POST to HEALTHCHECKS_PING_URL (or .../fail) with a 5-second timeout. Never raises."""
    try:
        if not enabled():
            return False
        url = healthcheck_url()
        if not url:
            return False
        if status == "fail":
            url += "/fail"
        elif status != "ok":
            raise ValueError("status must be ok or fail")
        code = TRANSPORT(url, scrub(log_body, 1000).encode("utf-8"), {"Content-Type": "text/plain; charset=utf-8"})
        if not 200 <= code < 300:
            _log(f"healthcheck ping answered HTTP {code}")
        return 200 <= code < 300
    except Exception as exc:                                 # noqa: BLE001
        _log(f"healthcheck ping failed ({type(exc).__name__})")
        return False


def red(problem_key: str, message: str, *, episode: str) -> bool:
    """A RED system failure: one push per problem per episode."""
    return send_push(f"RED: {problem_key}", message, priority="urgent", dedup_key=f"red:{problem_key}:{episode}", tags=["rotating_light"],
                     click_url=gmail_search("AUTOPILOT"))


def emd_kill_switch(deal_ref: str, business_day: int) -> bool:
    """The earnest-money kill switch: on Business Day 7 (decide) and Business Day 8 (terminate in writing today). One push per deal per day number.
    `deal_ref` is an opaque deal id; a street would be scrubbed."""
    if business_day not in (7, 8):
        return False
    action = "Decide today: keep or cancel." if business_day == 7 else "Send the written termination TODAY or the deposit is at risk."
    ref = hashlib.sha256(str(deal_ref).encode("utf-8")).hexdigest()[:8]
    return send_push(f"EMD KILL SWITCH: business day {business_day}", f"Deal {scrub(deal_ref, 24)} ({ref}). {action}", priority="urgent",
                     dedup_key=f"emd:{ref}:{business_day}", tags=["hourglass"], click_url=gmail_search("EMD"), category="ready_to_sign")
