"""v8.2.2 send lockdown (operator 2026-12-17, after a $84K retrade e-mail went from the primary mailbox to the listing agent of a signed deal).

Two hard rules, checked in `national_autopilot.send_smtp` after the sign-in and right before DATA (so no caller can route around them), in the
reply engine's `check_reply` (so a refused reply lands in the approval queue instead of failing at SMTP) and at the SMS reservation point:

1. **The primary mailbox never sends anything automated to an outside address** (`PRIMARY_LOCK`, env `PRIMARY_AUTOMATED_LOCK`, default on).
   Mail to ourselves (the 11 mailboxes, OPS_MAIL_TO, OPERATOR_ALERT_EMAIL) still goes: alerts and digests are internal.
2. **Nobody on the seller side of a signed or accepted deal gets an automated e-mail or text** (`SELLER_LOCK`, env `SELLER_SIDE_LOCK`, default
   on): the listing agent, a co-listing agent, the seller and the title company of any deal that `deal_ledger.contracted()` says is signed or
   accepted (and not DEAD), plus the agent / title e-mails on every open escrow. The money and the contract on those deals are the operator's.

Only the operator's own actions pass: `mail_hub.py --reply`, a reply he scheduled with `--send-at`, an approval he sends from the queue, and
`scripts/sms_send.py` / operator-keyed texts (`op-` / `correction-`). They run inside `operator()`.

This cannot stop a Claude session that sends through a Gmail connector (the 10:01 AM e-mail was one): that rule lives in CLAUDE.md.
"""
from __future__ import annotations

import contextlib
import email.utils
import os
import re
import threading
import time
from typing import Any, Iterator

_LOCAL = threading.local()
_CACHE: dict[str, Any] = {"at": 0.0, "set": frozenset()}
TTL = 60.0

CONTACT_KEY = re.compile(r"^(?:agent|listing_agent|co_agent|co_listing_agent|colisting_agent|seller|title|title_company|escrow|closing)"
                         r"(?:_[a-z0-9]+)*_(?:email|phone)s?$")


def _on(name: str) -> bool:
    return str(os.environ.get(name, "on")).strip().lower() not in {"0", "off", "false", "no"}


def seller_lock() -> bool:
    return _on("SELLER_SIDE_LOCK")


def primary_lock() -> bool:
    return _on("PRIMARY_AUTOMATED_LOCK")


@contextlib.contextmanager
def operator() -> Iterator[None]:
    """The operator's own send (a reply he typed, scheduled or approved): the locks let it through."""
    depth = getattr(_LOCAL, "depth", 0)
    _LOCAL.depth = depth + 1
    try:
        yield
    finally:
        _LOCAL.depth = depth


def operator_active() -> bool:
    return getattr(_LOCAL, "depth", 0) > 0


def _digits(v: Any) -> str:
    d = re.sub(r"\D", "", str(v or ""))
    return d[-10:] if len(d) >= 10 else ""


def _add(out: set[str], value: Any) -> None:
    vals = value if isinstance(value, (list, tuple, set)) else [value]
    for v in vals:
        s = str(v or "").strip().lower()
        if not s:
            continue
        if "@" in s:
            out.update(a.lower() for _n, a in email.utils.getaddresses([s]) if "@" in a)
        elif p := _digits(s):
            out.add(p)


def signed_deal(deal: dict[str, Any]) -> bool:
    if str(deal.get("stage") or "").upper() == "DEAD":
        return False
    from engine import deal_ledger
    return deal_ledger.contracted(deal)


def deal_contacts(deal: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for k, v in deal.items():
        if CONTACT_KEY.match(str(k)):
            _add(out, v)
    return out


def seller_contacts(*, fresh: bool = False) -> frozenset[str]:
    """Lower-case e-mails and 10-digit phones on the seller side of every signed / accepted deal. An unreadable ledger keeps the last set."""
    if not fresh and time.monotonic() - _CACHE["at"] < TTL:
        return _CACHE["set"]
    out: set[str] = set()
    ok = False
    try:
        from engine import deal_ledger
        for d in (deal_ledger.doc().get("deals") or {}).values():
            if isinstance(d, dict) and signed_deal(d):
                out |= deal_contacts(d)
        ok = True
    except Exception:                                                  # noqa: BLE001 - never opens the gate wider than the last good read
        pass
    try:
        from engine import emd_tracker
        for e in emd_tracker.load().get("active_escrows") or []:
            _add(out, e.get("agent_email"))
            _add(out, e.get("title_email"))
    except Exception:                                                  # noqa: BLE001
        pass
    if not ok and _CACHE["set"]:
        out |= set(_CACHE["set"])
    _CACHE.update(at=time.monotonic(), set=frozenset(out))
    return _CACHE["set"]


def is_seller_side(contact: Any) -> bool:
    c = str(contact or "").strip().lower()
    if not c:
        return False
    found = seller_contacts()
    if "@" in c:
        return c in found
    return bool((p := _digits(c)) and p in found)


def _internal() -> set[str]:
    try:
        from engine.auto_negotiator import _na
        return set(_na()._internal_addresses())
    except Exception:                                                  # noqa: BLE001
        out: set[str] = set()
        for name in ("OPS_MAIL_TO", "OPERATOR_ALERT_EMAIL", "SMTP_USER"):
            out |= {x.strip().lower() for x in (os.environ.get(name) or "").split(",") if "@" in x}
        return out


def recipients(msg: Any) -> list[str]:
    heads: list[str] = []
    for h in ("To", "Cc", "Bcc"):
        heads += [str(v) for v in (msg.get_all(h) or []) if v]
    return [a.lower() for _n, a in email.utils.getaddresses(heads) if "@" in a]


def email_block(addrs: list[str], *, primary: bool) -> str:
    """The reason an automated e-mail to these addresses is refused, "" when it may go."""
    if operator_active():
        return ""
    outside = [a for a in addrs if a and a.lower() not in _internal()]
    if not outside:
        return ""
    if primary and primary_lock():
        return "primary mailbox: automated external sends are locked (operator only)"
    if seller_lock():
        hit = [a for a in outside if is_seller_side(a)]
        if hit:
            return "seller side of a signed deal: automated sends are locked (operator only)"
    return ""


def smtp_block(msg: Any, *, primary: bool) -> str:
    return email_block(recipients(msg), primary=primary)


def sms_block(phone: Any, key: str = "") -> str:
    """The reason an automated text to this number is refused, "" when it may go. Operator texts (`op-` / `correction-` keys) always go."""
    if operator_active() or not seller_lock():
        return ""
    if str(key or "").startswith(("op-", "correction-")):
        return ""
    return "seller side of a signed deal: automated texts are locked (operator only)" if is_seller_side(phone) else ""


def reset() -> None:
    _CACHE.update(at=0.0, set=frozenset())
