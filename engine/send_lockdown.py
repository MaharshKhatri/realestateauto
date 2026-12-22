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

3. **Nobody the operator handles by hand gets an automated e-mail or text** (`HAND_LOCK`, env `HAND_HANDLED_LOCK`, default on; v8.2.12): a
   buyer row on ANY deal (any stage) flagged hand_handled / human_thread / operator_only / hand_only stops that person on every deal, and
   so does an entry in the operator-only list (`operator_only.json` in the desk state folder, env `WHOLESALE_OPERATOR_ONLY`; the same file
   and format as the v8.2.8 safeguards). A damaged list refuses every automated send (fail closed).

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
_CACHE: dict[str, Any] = {"at": 0.0, "set": frozenset(), "degraded": False}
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


def hand_lock() -> bool:
    return _on("HAND_HANDLED_LOCK")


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
    emd_ok = False
    try:
        from engine import emd_tracker
        for e in emd_tracker.load().get("active_escrows") or []:
            _add(out, e.get("agent_email"))
            _add(out, e.get("title_email"))
        emd_ok = True
    except Exception:                                                  # noqa: BLE001
        pass
    all_ok = ok and emd_ok
    if not all_ok and _CACHE["set"]:
        out |= set(_CACHE["set"])
    # v8.3.3: an unreadable deal or escrow ledger is not an empty seller list.  The cached set is still used, but the gate also
    # marks the lookup degraded so a cold cache cannot silently turn a seller into a stranger and let an automated send through.
    _CACHE.update(at=time.monotonic(), set=frozenset(out), degraded=not all_ok)
    return _CACHE["set"]


def seller_side_unreadable() -> bool:
    """True when the seller-side ledger could not be read (fail closed, never "no sellers")."""
    seller_contacts()
    return bool(_CACHE.get("degraded"))


def is_seller_side(contact: Any) -> bool:
    c = str(contact or "").strip().lower()
    if not c:
        return False
    found = seller_contacts()
    if _CACHE.get("degraded"):
        return True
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


# v8.2.14 (operator 2026-12-18: "Check STOP immediately before every potential send. Missing or damaged suppression records must fail
# closed."): every outside recipient of every e-mail, the operator's own sends included, is checked against the global do-not-contact list
# (state + the hand-kept file, @domain entries, Gmail dot / +tag spellings) read fresh from disk right before SMTP. A damaged list refuses.
STOP_AT_DISPATCH = _on("STOP_AT_DISPATCH")


def stop_reason(addrs: list[str]) -> str:
    """Why an e-mail to these outside addresses may not go because of a stop request ("" = none). Fail closed."""
    if not STOP_AT_DISPATCH:
        return ""
    addrs = [str(a).strip().lower() for a in addrs if a and "@" in str(a)]
    if not addrs:
        return ""
    try:
        from engine.auto_negotiator import _na
        na = _na()
        disk = na.load_state()
        listed = {str(e).strip().lower() for e in disk.get("do_not_contact") or []} | na.load_dnc()
    except Exception as exc:                                           # noqa: BLE001 - an unreadable stop list is a refusal
        return f"stop list unreadable ({type(exc).__name__}): refusing (fail closed)"
    if any(na.dnc_hit(a, listed) for a in addrs):
        return "on the do-not-contact list (stop request): nothing is sent, the operator's own sends included"
    return ""


def email_block(addrs: list[str], *, primary: bool) -> str:
    """The reason an automated e-mail to these addresses is refused, "" when it may go. v8.2.14: a stop request refuses every e-mail,
    the operator's own included."""
    outside = [a for a in addrs if a and a.lower() not in _internal()]
    if not outside:
        return ""
    if why := stop_reason(outside):
        return why
    if operator_active():
        return ""
    if primary and primary_lock():
        return "primary mailbox: automated external sends are locked (operator only)"
    if seller_lock():
        if seller_side_unreadable():
            return "seller-side list unreadable: refusing automated send (fail closed)"
        hit = [a for a in outside if is_seller_side(a)]
        if hit:
            return "seller side of a signed deal: automated sends are locked (operator only)"
    for a in outside:
        if why := hand_reason(a):
            return why
    return ""


def message_text(msg: Any) -> str:
    """The subject and every text/plain part of an e-mail (attachments ignored)."""
    out = [str(msg.get("Subject") or "")]
    with contextlib.suppress(Exception):
        for part in (msg.walk() if msg.is_multipart() else [msg]):
            if part.get_content_type() in ("text/plain", "text/html") and not part.get_filename():
                import html
                import re
                value = str(part.get_content())
                if part.get_content_type() == "text/html":
                    value = html.unescape(re.sub(r"<[^>]+>", " ", value))
                out.append(value)
    return "\n".join(out)


def smtp_block(msg: Any, *, primary: bool) -> str:
    addrs = recipients(msg)
    if why := email_block(addrs, primary=primary):
        return why
    if operator_active() or not [a for a in addrs if a and a.lower() not in _internal()]:
        return ""
    from engine import verified_copy                           # v8.2.14: a verified-facts-only deal's copy carries no unsupported claim
    return verified_copy.text_block(message_text(msg))


def sms_block(phone: Any, key: str = "") -> str:
    """The reason an automated text to this number is refused, "" when it may go. Operator texts (`op-` / `correction-` keys) always go."""
    if operator_active() or str(key or "").startswith(("op-", "correction-")):
        return ""
    if seller_lock():
        if seller_side_unreadable():
            return "seller-side list unreadable: refusing automated text (fail closed)"
        if is_seller_side(phone):
            return "seller side of a signed deal: automated texts are locked (operator only)"
    return hand_reason(phone)


# -- 3. contacts the operator handles by hand (v8.2.12) ------------------------------------------------------------------------------------
HAND_FLAGS = ("hand_handled", "human_thread", "operator_only", "hand_only")
_HAND: dict[str, Any] = {"at": 0.0, "set": frozenset()}


class OperatorOnlyUnreadable(Exception):
    """The operator-only list exists but can't be read: every automated send is refused until it is fixed."""


def operator_only_path() -> Any:
    from pathlib import Path
    if p := os.environ.get("WHOLESALE_OPERATOR_ONLY"):
        return Path(p)
    from engine import desk_state
    return Path(desk_state.directory()) / "operator_only.json"


MISSING_FAILS_CLOSED = True     # v8.2.13: once the list has existed, a missing file refuses every automated send


def _seen_marker(path: Any) -> Any:
    return path.with_name(path.name + ".seen")


def _list_existed(path: Any) -> bool:
    """The list was read or edited here before: its marker, or the lock file edit_operator_only leaves behind."""
    return _seen_marker(path).exists() or path.with_name(path.name + ".lock").exists()


def _mark_existed(path: Any) -> None:
    marker = _seen_marker(path)
    if not marker.exists():
        try:
            marker.touch(mode=0o600)
        except OSError:                                               # a read-only folder: the lock file still marks it
            pass


def load_operator_only() -> dict[str, set[str]]:
    """{"emails", "phones" (10 digits), "domains"}. A file that never existed is empty; a damaged one, or one that existed and
    is now missing, raises OperatorOnlyUnreadable."""
    import json
    path = operator_only_path()
    found = False
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        found = True
    except FileNotFoundError:
        if MISSING_FAILS_CLOSED and _list_existed(path):
            # v8.2.13: a list that existed and is gone (deleted, moved, a bad copy) protects nobody: refuse instead.
            # To empty the list on purpose, write {} to it.
            raise OperatorOnlyUnreadable("operator-only list is missing but existed before (write {} to empty it)") from None
        raw = {}
    except (OSError, ValueError) as exc:
        raise OperatorOnlyUnreadable(f"operator-only list unreadable ({type(exc).__name__})") from exc
    if not isinstance(raw, dict):
        raise OperatorOnlyUnreadable("operator-only list is not an object")
    if found:
        _mark_existed(path)                                           # only a file really read marks the list as existing
    return {"emails": {str(x).strip().lower() for x in raw.get("emails") or [] if "@" in str(x)},
            "phones": {p for x in raw.get("phones") or [] if (p := _digits(x))},
            "domains": {str(x).strip().lower().lstrip("@") for x in raw.get("domains") or [] if str(x).strip()}}


def ledger_hand_contacts(*, fresh: bool = False) -> frozenset[str]:
    """E-mails and 10-digit phones of every buyer row, on any deal and any stage, that the operator handles by hand."""
    if not fresh and time.monotonic() - _HAND["at"] < TTL:
        return _HAND["set"]
    out: set[str] = set()
    try:
        from engine import deal_ledger, deal_routing
        for d in (deal_ledger.doc().get("deals") or {}).values():
            for key, row in ((d.get("buyers") if isinstance(d, dict) else None) or {}).items():
                if isinstance(row, dict) and any(row.get(f) for f in HAND_FLAGS):
                    out |= deal_routing.contacts(row)
                    _add(out, key)
    except Exception:                                                  # noqa: BLE001 - an unreadable ledger keeps the last good set
        out |= set(_HAND["set"])
    _HAND.update(at=time.monotonic(), set=frozenset(out))
    return _HAND["set"]


def hand_reason(contact: Any) -> str:
    """Why an automated send to this contact is refused because the operator handles the person ("" = it may go). Fail closed."""
    if not hand_lock():
        return ""
    c = str(contact or "").strip().lower()
    if not c:
        return ""
    key = c if "@" in c else _digits(c)
    if not key:
        return ""
    try:
        doc = load_operator_only()
    except OperatorOnlyUnreadable as exc:
        return f"{exc}: automated sends refused (fail closed)"
    if key in doc["emails"] or key in doc["phones"] or ("@" in key and key.rpartition("@")[2] in doc["domains"]):
        return "operator-only contact: the operator handles this person by hand"
    if key in ledger_hand_contacts():
        return "handled by hand on a deal: automated sends are locked (operator only)"
    return ""


def edit_operator_only(action: str, value: str) -> dict[str, list[str]]:
    """add / remove one e-mail, 10-digit phone or @domain, under a file lock, written atomically (mode 600)."""
    import fcntl
    import json
    path = operator_only_path()
    v = str(value or "").strip().lower()
    if v.startswith("@"):
        field, item = "domains", v.lstrip("@")
    elif "@" in v:
        field, item = "emails", v
    elif p := _digits(v):
        field, item = "phones", p
    else:
        raise ValueError("an e-mail, a 10-digit phone or an @domain")
    if action not in ("add", "remove"):
        raise ValueError("add or remove")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError) as exc:
            raise OperatorOnlyUnreadable(f"{path.name} is unreadable: fix or move it first ({type(exc).__name__})") from exc
        raw = {"emails": [], "phones": [], "domains": [], **(raw if isinstance(raw, dict) else {})}
        vals = [x for x in raw[field] if str(x).strip().lower() != item and _digits(x) != item]
        if action == "add":
            vals.append(item)
        raw[field] = sorted(set(vals))
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(raw, indent=1, sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    _mark_existed(path)
    return raw


def reset() -> None:
    _CACHE.update(at=0.0, set=frozenset(), degraded=False)
    _HAND.update(at=0.0, set=frozenset())


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="operator-only contacts: no automated e-mail or text (counts only, never the contacts)")
    p.add_argument("action", choices=("add", "remove", "count"))
    p.add_argument("value", nargs="?", default="")
    a = p.parse_args(argv)
    if a.action == "count":
        doc = load_operator_only()
        print(f"operator_only emails={len(doc['emails'])} phones={len(doc['phones'])} domains={len(doc['domains'])} "
              f"ledger_hand_contacts={len(ledger_hand_contacts(fresh=True))}")
        return 0
    raw = edit_operator_only(a.action, a.value)
    print(f"{a.action} ok: emails={len(raw['emails'])} phones={len(raw['phones'])} domains={len(raw['domains'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
