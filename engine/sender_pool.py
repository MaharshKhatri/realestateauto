"""Multi-inbox sender pool (2026-11-19): 3-5 extra Google Workspace mailboxes take the cold e-mail so one inbox is never
throttled for volume. Settings and the operator's how-to are in config/sender_accounts.yaml.

Rules (all enforced here):

* **One mailbox = the old behaviour.** With no usable pool mailbox `pick_sender` returns the primary (SMTP_USER /
  SMTP_APP_PASSWORD), `apply_headers`, `record_send`, `thread_account` and `on_error` do nothing, and no state is read or
  written, so every e-mail is byte-for-byte what it was.
* **Round-robin with per-inbox caps.** Cold kinds rotate over the enabled, untripped mailboxes that are under their own
  `daily_cap` (external sends per Eastern day, swarm_state `sender_pool`).
* **Threads stay put.** A reply or nudge inside an existing thread leaves from the mailbox that started it
  (`thread_account`: message_id -> mailbox, swarm_state `sender_pool_threads`), unless that mailbox is tripped. A thread the
  map doesn't know (started before the pool, or by hand) belongs to the primary. An answer to a person who wrote to us
  leaves from the primary even when it is tripped: the desk reads that one inbox and the person wrote to it.
* **Reply-To = the primary.** The desk polls one inbox over IMAP (the primary), so every pool mailbox sends
  `From: <display name> <pool mailbox>` with `Reply-To: <primary>`.
* **Circuit breaker per mailbox**, in addition to cold_guard's account-wide bounce pause (which is untouched): a 7-day
  hard-bounce rate (invalid address only) >= `trip_rate` (2.0%) with >= `min_sends` (20) sends trips the mailbox until the
  rate is under `recover_rate` (1.5%) or `reset()`; a Gmail block code trips only the mailbox that received it for
  `block_pause_days`; a refused sign-in trips only that pool mailbox for `auth_pause_hours` and the e-mail is tried once
  more from the next mailbox.
* **No capacity** (`pick_sender` returns None): every cold-capable mailbox is tripped or capped and the primary may not
  overflow. Cold sends wait; answers to people who wrote to us still go from the primary.
* Passwords come only from the environment variable each entry names and are never stored, logged or returned.
"""
from __future__ import annotations

import copy
import logging
import os
import re
import smtplib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, NamedTuple
from zoneinfo import ZoneInfo

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from core import mail as cmail
from core.config import CONFIG_DIR, settings

log = logging.getLogger(__name__)

SENDER_FILE = CONFIG_DIR / "sender_accounts.yaml"
STATE_KEY = "sender_pool"
THREADS_KEY = "sender_pool_threads"
TZ = ZoneInfo("America/New_York")
PRIMARY = "primary"
# kinds that answer someone / deliver to someone who already engaged: never cold, never held by a mailbox's cap
REPLY_KINDS = frozenset({"reply", "delivery", "sample", "jvdoc", "memo", "self"})
DEFAULT_BREAKER: dict[str, Any] = {"trip_rate": 0.02, "recover_rate": 0.015, "min_sends": 20, "window_days": 7,
                                   "block_pause_days": 7, "auth_pause_hours": 24}
MAP_LIMIT = 20_000                                   # message ids remembered (about 40 days at 500 a day)
BOUNCED_LIMIT = 3_000
_EPS = 1e-9
_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")


# -- accounts -------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Account:
    """One sending mailbox. The password is never a field: it is read from the environment variable `password_env`
    at the moment of use, so repr() / logs / state never contain it."""
    id: str
    email: str
    display_name: str = ""
    password_env: str = ""
    daily_cap: int = 0
    enabled: bool = True
    role: str = "pool"                                # primary | pool

    @property
    def is_pool(self) -> bool:
        return self.role != "primary"

    @property
    def user(self) -> str:
        return self.email

    @property
    def password(self) -> str:
        return cmail.clean_app_password(os.environ.get(self.password_env) if self.password_env else "")

    @property
    def has_password(self) -> bool:
        return bool(self.password)

    @property
    def usable(self) -> bool:
        return bool(self.email and self.has_password)

    def from_header(self) -> str:
        return cmail.sender_address(self.email)


def _entries(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, dict):                         # {id: {...}} is accepted next to the list form
        return [{**dict(v or {}), "id": str(k)} for k, v in raw.items()]
    return [dict(x) for x in (raw or []) if isinstance(x, dict)]


def _raw() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """(entries, breaker settings, other settings): the file, then the `sender_accounts:` block of settings.local.yaml
    merged over it by account id (field by field). Order: the file's order, then new ids as they appear."""
    try:
        data = yaml.safe_load(SENDER_FILE.read_text()) or {} if SENDER_FILE.exists() else {}
    except (OSError, yaml.YAMLError) as exc:
        log.warning("sender_accounts.yaml unreadable (%s): the primary mailbox only", type(exc).__name__)
        data = {}
    local = dict(settings().get("sender_accounts") or {})
    merged: dict[str, dict[str, Any]] = {}
    for e in [*_entries(data.get("accounts")), *_entries(local.get("accounts"))]:
        key = str(e.get("id") or "").strip()
        if key:
            merged[key] = {**merged.get(key, {}), **e, "id": key}
    breaker = {**DEFAULT_BREAKER, **dict(data.get("breaker") or {}), **dict(local.get("breaker") or {})}
    other = {k: v for k, v in {**data, **local}.items() if k not in ("accounts", "breaker")}
    return list(merged.values()), breaker, other


def password_env_names() -> list[str]:
    """The environment variable NAMES the entries point at (so a password can be scrubbed from text)."""
    try:
        return [str(e["password_env"]) for e in _raw()[0] if e.get("password_env")]
    except Exception:                                 # noqa: BLE001
        return []


def _num(value: Any, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def load_accounts() -> list[Account]:
    """Every configured account, primary first. The primary's address and password are always SMTP_USER and (unless its
    entry names another variable) SMTP_APP_PASSWORD: that is the mailbox the desk reads. Exactly one primary exists; a
    second `role: primary` entry is treated as a pool mailbox."""
    entries, _, _ = _raw()
    primary_user = (os.environ.get("SMTP_USER") or "").strip()
    out: list[Account] = []
    prim: Account | None = None
    for e in entries:
        ident = str(e["id"])
        if not _ID.fullmatch(ident):
            log.warning("sender_accounts: id %r skipped (letters, digits, - and _ only)", ident[:40])
            continue
        role = "primary" if (str(e.get("role") or "pool").lower() == "primary" and prim is None) else "pool"
        email = (primary_user or str(e.get("email") or "").strip()) if role == "primary" else str(e.get("email") or "").strip()
        acct = Account(id=ident, email=email.lower() if role == "pool" else email,
                       display_name=str(e.get("display_name") or "").strip(),
                       password_env=str(e.get("password_env") or ("SMTP_APP_PASSWORD" if role == "primary" else "")).strip(),
                       daily_cap=_num(e.get("daily_cap"), 110 if role == "primary" else 100),
                       enabled=bool(e.get("enabled", True)), role=role)
        if any(a.id == acct.id for a in out) or (role == "pool" and acct.email and
                                                  acct.email.lower() in {a.email.lower() for a in out}):
            continue
        if role == "primary":
            prim = acct
        out.append(acct)
    if prim is None:
        prim = Account(id=PRIMARY, email=primary_user, password_env="SMTP_APP_PASSWORD", daily_cap=110, role="primary")
        out.insert(0, prim)
    out.sort(key=lambda a: a.role != "primary")       # the primary first, the rest in the file's order
    return out


def primary_account(accounts: list[Account] | None = None) -> Account:
    return next(a for a in (accounts or load_accounts()) if a.role == "primary")


def pool_active(accounts: list[Account] | None = None) -> bool:
    """True when at least one pool mailbox is enabled and has its password set. False = the one-account behaviour."""
    return any(a.is_pool and a.enabled and a.usable for a in (accounts or load_accounts()))


# -- state ----------------------------------------------------------------------------------------------------------
def _load(session: Session, key: str) -> dict[str, Any]:
    from db.models import SwarmState
    row = session.get(SwarmState, key)
    return copy.deepcopy(row.value_json or {}) if row is not None else {}


def _save(session: Session, key: str, value: dict[str, Any]) -> None:
    from db.models import SwarmState
    row = session.get(SwarmState, key)
    if row is None:
        row = SwarmState(key=key, value_json={})
        session.add(row)
    row.value_json = value
    session.flush()


def _eastern(now: datetime | None) -> datetime:
    """Naive times are Eastern (the desk's convention); aware ones are converted."""
    if now is None:
        return datetime.now(TZ).replace(tzinfo=None)
    return now.astimezone(TZ).replace(tzinfo=None) if now.tzinfo else now


def _day(now: datetime | None) -> str:
    return _eastern(now).date().isoformat()


def _iso(now: datetime | None) -> str:
    return _eastern(now).isoformat(timespec="seconds")


def _window(state: dict[str, Any], acct_id: str, now: datetime | None, days: int) -> tuple[int, int]:
    """(external sends, hard bounces) of one mailbox over the last `days` Eastern days including today."""
    today = _eastern(now).date()
    sent = hard = 0
    for i in range(days):
        row = ((state.get("days") or {}).get((today - timedelta(days=i)).isoformat()) or {}).get(acct_id) or {}
        sent, hard = sent + int(row.get("sent", 0)), hard + int(row.get("hard", 0))
    return sent, hard


def _sent_today(state: dict[str, Any], acct_id: str, now: datetime | None) -> int:
    return int((((state.get("days") or {}).get(_day(now)) or {}).get(acct_id) or {}).get("sent", 0))


def _bump(state: dict[str, Any], acct_id: str, field: str, now: datetime | None, n: int = 1) -> None:
    row = state.setdefault("days", {}).setdefault(_day(now), {}).setdefault(acct_id, {"sent": 0, "hard": 0})
    row[field] = int(row.get(field, 0)) + n
    keep = {(_eastern(now).date() - timedelta(days=i)).isoformat() for i in range(10)}
    for d in [d for d in state["days"] if d not in keep]:
        del state["days"][d]


def _trip_info(state: dict[str, Any], acct_id: str, now: datetime | None) -> dict[str, Any] | None:
    """The live trip of a mailbox (a timed one that has run out does not count), else None."""
    cur = (state.get("tripped") or {}).get(acct_id)
    if not cur:
        return None
    until = cur.get("until")
    if until and str(until) <= _iso(now):
        return None
    return cur


def _refresh(state: dict[str, Any], accts: Iterable[Account], breaker: dict[str, Any], now: datetime | None) -> bool:
    """Apply the breaker rules to the stored counts. Returns True when the state changed."""
    changed = False
    trip, recover = float(breaker["trip_rate"]), float(breaker["recover_rate"])
    min_sends, window = int(breaker["min_sends"]), int(breaker["window_days"])
    tripped = state.setdefault("tripped", {})
    for a in accts:
        cur = tripped.get(a.id)
        if cur and cur.get("until") and str(cur["until"]) <= _iso(now):
            del tripped[a.id]
            changed, cur = True, None
        sent, hard = _window(state, a.id, now, window)
        if cur and cur.get("why") == "bounce_rate":
            if sent < min_sends or hard < recover * sent - _EPS:     # strictly under 1.5% (or the window emptied out)
                del tripped[a.id]
                changed = True
        elif not cur and sent >= min_sends and hard >= trip * sent - _EPS:
            tripped[a.id] = {"why": "bounce_rate", "at": _iso(now), "until": None}
            changed = True
    return changed


def _trip(state: dict[str, Any], acct_id: str, why: str, now: datetime | None, *, hours: float) -> None:
    until = (_eastern(now) + timedelta(hours=hours)).isoformat(timespec="seconds")
    cur = (state.get("tripped") or {}).get(acct_id)
    if cur and cur.get("until") is None and cur.get("why") == "bounce_rate":
        return                                        # a rate trip lasts until the rate recovers: longer than any pause
    if cur and cur.get("until") and str(cur["until"]) > until:
        return
    state.setdefault("tripped", {})[acct_id] = {"why": why[:40], "at": _iso(now), "until": until}


def trip(session: Session, account_id: str, why: str, *, hours: float | None = None, days: float | None = None,
         now: datetime | None = None) -> None:
    """Pause one mailbox (default: `block_pause_days`)."""
    _, breaker, _ = _raw()
    span = hours if hours is not None else 24.0 * (days if days is not None else float(breaker["block_pause_days"]))
    state = _load(session, STATE_KEY)
    _trip(state, account_id, why, now, hours=span)
    _save(session, STATE_KEY, state)


# -- picking --------------------------------------------------------------------------------------------------------
def pick_sender(session: Session, kind: str, thread_sender: str | None = None, now: datetime | None = None, *,
                exclude: Iterable[str] = ()) -> Account | None:
    """The mailbox this e-mail leaves from, or None (no capacity: cold e-mail waits).

    kind: "reply" (and delivery / sample / jvdoc / memo / self) = an answer to someone who engaged; anything else is
    cold (opener, nudge, partner / buyer note, pitch). thread_sender: the id `thread_account` found for the thread.
    exclude: mailbox ids already tried for this e-mail (the sign-in failover)."""
    accts = load_accounts()
    primary = primary_account(accts)
    skip = set(exclude)
    if not pool_active(accts):
        return None if primary.id in skip else primary             # one mailbox: today's behaviour, no state touched
    _, breaker, other = _raw()
    state = _load(session, STATE_KEY)
    changed = _refresh(state, accts, breaker, now)
    chosen = _choose(state, accts, primary, kind, thread_sender, now, skip, bool(other.get("primary_overflow", True)))
    if chosen is not None and kind not in REPLY_KINDS and not (thread_sender and chosen.id == thread_sender):
        if state.get("rr") != chosen.id:
            state["rr"], changed = chosen.id, True
    if changed:
        _save(session, STATE_KEY, state)
    return chosen


def _choose(state: dict[str, Any], accts: list[Account], primary: Account, kind: str, thread_sender: str | None,
            now: datetime | None, skip: set[str], overflow: bool) -> Account | None:
    by_id = {a.id: a for a in accts}
    ok = lambda a: a.usable and a.id not in skip and _trip_info(state, a.id, now) is None   # noqa: E731
    ts = by_id.get(thread_sender or "")
    if ts is not None and ok(ts):
        return ts                                                  # the thread stays in the mailbox that started it
    if kind in REPLY_KINDS:
        # an answer to someone who wrote to us: the primary (the desk's inbox), even when it is tripped
        return primary if primary.id not in skip else next((a for a in accts if a.is_pool and a.enabled and ok(a)), None)
    eligible = {a.id for a in accts if a.enabled and ok(a) and _sent_today(state, a.id, now) < a.daily_cap}
    order = [a.id for a in accts]
    start = order.index(state["rr"]) + 1 if state.get("rr") in order else 0
    for i in range(len(order)):
        cand = order[(start + i) % len(order)]
        if cand in eligible:
            return by_id[cand]
    if overflow and primary.enabled and ok(primary):
        return primary                                             # every mailbox is capped: the primary, if healthy
    return None


# -- threads --------------------------------------------------------------------------------------------------------
def _mid(value: str | None) -> str:
    return (value or "").strip().strip("<>").strip()


def thread_account(session: Session, in_reply_to: str | None, references: Iterable[str] | None = None) -> str | None:
    """The mailbox that started the thread an e-mail joins, for `pick_sender(thread_sender=...)`.

    None = not a thread (or the pool is off). The primary's id = a thread the map doesn't know: it started before the
    pool existed, or from the desk's own inbox. A reply from an agent carries our Message-ID in its References (or in
    the stored inbound row), which is how a thread started from a pool mailbox is found."""
    ids = [m for m in dict.fromkeys(_mid(x) for x in [*(references or []), in_reply_to]) if m]
    if not ids:
        return None
    accts = load_accounts()
    if not pool_active(accts):
        return None
    threads = _load(session, THREADS_KEY).get("msgs") or {}
    for i in ids:
        if i in threads:
            return str(threads[i])
    from db.models import FirmReply, InboundReply
    forms = ids + [f"<{i}>" for i in ids]
    chain: list[str] = []
    for row in session.scalars(select(InboundReply).where(InboundReply.message_id.in_(forms))):
        chain += [row.in_reply_to or "", *(row.references_json or [])]
    for row in session.scalars(select(FirmReply).where(FirmReply.message_id.in_(forms))):
        chain += list(row.references_json or [])
    for i in dict.fromkeys(_mid(x) for x in chain):
        if i and i in threads:
            return str(threads[i])
    return primary_account(accts).id


# -- recording ------------------------------------------------------------------------------------------------------
def _remember(session: Session, account_id: str, message_id: str | None, to: str | None) -> None:
    mid = _mid(message_id)
    addr = (to or "").strip().lower()
    if not (mid or addr):
        return
    t = _load(session, THREADS_KEY)
    msgs, rcpts = t.setdefault("msgs", {}), t.setdefault("rcpts", {})
    if mid:
        msgs.pop(mid, None)
        msgs[mid] = account_id
    if addr:
        rcpts.pop(addr, None)
        rcpts[addr] = account_id
    for m in (msgs, rcpts):
        for k in list(m)[:max(0, len(m) - MAP_LIMIT)]:
            del m[k]
    _save(session, THREADS_KEY, t)


def record_send(session: Session, account_id: str, message_id: str | None, external: bool = True, *,
                to: str | None = None, now: datetime | None = None) -> None:
    """One e-mail left from `account_id`. external=False (a note to the operator's own inbox) is remembered for threads
    but counts toward neither the cap nor the bounce rate. A no-op while the pool is off."""
    accts = load_accounts()
    if not pool_active(accts):
        return
    state = _load(session, STATE_KEY)
    if external:
        _bump(state, account_id, "sent", now)
    _refresh(state, accts, _raw()[1], now)
    _save(session, STATE_KEY, state)
    _remember(session, account_id, message_id, to)


def record_bounce(session: Session, message_id_or_address: str, *, hard: bool = True, now: datetime | None = None,
                  block_code: str | None = None) -> str | None:
    """A bounce came back for a message (its Message-ID) or an address (the last mailbox that wrote to it). Only a hard
    bounce (an invalid address) counts toward the mailbox's rate; `hard=False` (delay, 4.4.x, full inbox) counts
    nothing. A `block_code` trips that mailbox alone. Each message id counts once. Returns the mailbox charged."""
    if not hard and not block_code:
        return None                                   # a delay / 4.4.x / full inbox is not the mailbox's fault
    accts = load_accounts()
    if not pool_active(accts):
        return None
    key = (message_id_or_address or "").strip()
    t = _load(session, THREADS_KEY)
    by_mid = (t.get("msgs") or {}).get(_mid(key))
    owner = by_mid or (t.get("rcpts") or {}).get(key.lower())
    if owner is None or owner not in {a.id for a in accts}:
        return None
    state = _load(session, STATE_KEY)
    _, breaker, _ = _raw()
    if block_code:
        _trip(state, owner, f"gmail_block {block_code}", now, hours=24.0 * float(breaker["block_pause_days"]))
    if hard:
        seen = state.setdefault("bounced", [])
        token = f"m:{_mid(key)}" if by_mid else f"a:{key.lower()}"
        if token in seen:
            _save(session, STATE_KEY, state)
            return owner
        seen.append(token)
        del seen[:max(0, len(seen) - BOUNCED_LIMIT)]
        _bump(state, owner, "hard", now)
    _refresh(state, accts, breaker, now)
    _save(session, STATE_KEY, state)
    return owner


class Failover(NamedTuple):
    next: Account | None            # a pool mailbox's sign-in failed: send this e-mail from this one instead (once)
    handled: bool                   # a Gmail block code was charged to ONE pool mailbox: skip cold_guard's account-wide pause


def on_error(session: Session, acct: Account, exc: BaseException, *, kind: str, thread_sender: str | None = None,
             now: datetime | None = None, tried: set[str] | None = None, can_retry: bool = True) -> Failover:
    """Charge a failed send to the mailbox that made it. Refused sign-in on a pool mailbox: trip it, name the next
    mailbox (once per e-mail). Gmail block code: trip that mailbox (only) for `block_pause_days`. A refused invalid
    address (5.1.x): one hard bounce on its rate. Nothing happens while the pool is off. Never stores error text."""
    accts = load_accounts()
    tried = tried if tried is not None else set()
    tried.add(acct.id)
    if not pool_active(accts):
        return Failover(None, False)
    _, breaker, _ = _raw()
    text = cmail.redact(f"{type(exc).__name__}: {exc}")
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        text += " " + cmail.redact(" ".join(str(v) for v in (getattr(exc, "recipients", None) or {}).values()))
    state = _load(session, STATE_KEY)
    handled, nxt = False, None
    from engine import cold_guard
    code = cold_guard.block_code(text)
    if code:
        _trip(state, acct.id, f"gmail_block {code}", now, hours=24.0 * float(breaker["block_pause_days"]))
        handled = acct.is_pool
    elif cmail.sign_in_failed(exc) and acct.is_pool:
        _trip(state, acct.id, "sign_in", now, hours=float(breaker["auth_pause_hours"]))
        log.warning("sender pool: sign-in refused for mailbox %s; it is paused", acct.id)
    elif isinstance(exc, smtplib.SMTPRecipientsRefused) and cmail.hard_bounce_text(text):
        _bump(state, acct.id, "sent", now)            # refused at send time: an attempt that bounced
        _bump(state, acct.id, "hard", now)
    _refresh(state, accts, breaker, now)
    _save(session, STATE_KEY, state)
    if cmail.sign_in_failed(exc) and acct.is_pool and can_retry and len(tried) < 2:
        nxt = pick_sender(session, kind, thread_sender, now, exclude=tried)
    return Failover(nxt, handled)


class NoSenderCapacity(RuntimeError):
    """Every mailbox that could send this e-mail is paused or capped: leave it queued, do not stop the batch."""


def smtp_send(msg: Any, acct: Account, connect: Any, *, session: Session | None = None, scope: Any = None, kind: str,
              thread_sender: str | None = None, now: datetime | None = None) -> Account:
    """login + send_message from `acct` over `connect()`; when a pool mailbox's sign-in is refused it is paused and the
    e-mail goes once from the next mailbox (headers re-applied). Returns the mailbox that sent. A refused primary or any
    other failure propagates unchanged (a Gmail block code charged to a pool mailbox sets `exc.pool_handled`). A pool
    sign-in failure with no other mailbox raises NoSenderCapacity: the e-mail stays queued and the batch goes on."""
    tried: set[str] = set()
    while True:
        from engine import outbound_authorization
        decision = outbound_authorization.authorize_email(
            msg, primary=bool(getattr(acct, "primary", False)), purpose="legacy")
        if not decision.allowed:
            raise outbound_authorization.OutboundBlocked(decision.reason)
        try:
            with connect() as smtp:
                smtp.login(acct.user, acct.password)
                # A STOP can land while the mailbox is signing in. The same final gate must run again against the
                # message at the provider boundary, not only before the connection was opened.
                decision = outbound_authorization.authorize_email(
                    msg, primary=bool(getattr(acct, "primary", False)), purpose="legacy")
                if not decision.allowed:
                    raise outbound_authorization.OutboundBlocked(decision.reason)
                smtp.send_message(msg)
            return acct
        except outbound_authorization.OutboundBlocked:
            raise                                                 # a final refusal is not a transport failover
        except Exception as exc:                                  # noqa: BLE001 - classified below, then re-raised
            def charge(s: Session) -> Failover:
                return on_error(s, acct, exc, kind=kind, thread_sender=thread_sender, now=now, tried=tried)
            if session is not None:
                fo = charge(session)
            else:
                with scope() as s:
                    fo = charge(s)
            if fo.next is not None:
                acct = fo.next
                apply_headers(msg, acct)
                continue
            if cmail.sign_in_failed(exc) and acct.is_pool:
                raise NoSenderCapacity(f"sign-in refused for mailbox {acct.id}; no other mailbox free") from exc
            if fo.handled:
                exc.pool_handled = True                           # type: ignore[attr-defined]
            raise


# -- headers --------------------------------------------------------------------------------------------------------
def _set(msg: Any, name: str, value: str) -> None:
    if msg[name] is not None:
        msg.replace_header(name, value)
    else:
        msg[name] = value


def apply_headers(msg: Any, acct: Account) -> None:
    """Keep the sending identity on every retry and route legacy pool replies to the primary."""
    _set(msg, "From", acct.from_header())
    if acct.is_pool:
        _set(msg, "Reply-To", primary_account().email)
    elif msg["Reply-To"] is not None:
        del msg["Reply-To"]



# -- reporting ------------------------------------------------------------------------------------------------------
def status(session: Session, now: datetime | None = None, *, detail: bool = False) -> dict[str, Any]:
    """Counts per mailbox for the desk's status line: sent today / 7 days, hard bounces, rate, trip. Addresses only with
    detail=True (the public run log carries ids and counts, never an address). No password, ever."""
    accts = load_accounts()
    _, breaker, _ = _raw()
    active = pool_active(accts)
    state = _load(session, STATE_KEY) if active else {}
    rows: list[dict[str, Any]] = []
    left = 0
    for a in accts:
        sent7, hard7 = _window(state, a.id, now, int(breaker["window_days"]))
        today = _sent_today(state, a.id, now)
        t = _trip_info(state, a.id, now)
        row: dict[str, Any] = {"id": a.id, "role": a.role, "enabled": a.enabled, "usable": a.usable,
                               "cap": a.daily_cap, "sent_today": today, "sent_7d": sent7, "hard_7d": hard7,
                               "rate_7d": round(hard7 / sent7, 4) if sent7 else 0.0,
                               "tripped": t["why"] if t else None, "until": t.get("until") if t else None}
        if detail:
            row["email"] = a.email
        rows.append(row)
        if active and a.enabled and a.usable and not t:
            left += max(0, a.daily_cap - today)
    return {"active": active, "accounts": rows, "capacity_left": left if active else None,
            "tripped": [r["id"] for r in rows if r["tripped"]]}


def reset(session: Session, account_id: str | None = None, now: datetime | None = None) -> list[str]:
    """The operator's reset (a sealed-note style one): lift a mailbox's trip and zero its hard-bounce count in the window
    (its send counts stay, so today's cap is still right). account_id None = every mailbox. Returns the ids reset."""
    state = _load(session, STATE_KEY)
    ids = [account_id] if account_id else sorted({*(state.get("tripped") or {}), *(
        a for d in (state.get("days") or {}).values() for a in d)})
    for i in ids:
        (state.get("tripped") or {}).pop(i, None)
        for d in (state.get("days") or {}).values():
            if i in d:
                d[i]["hard"] = 0
    _save(session, STATE_KEY, state)
    return ids
