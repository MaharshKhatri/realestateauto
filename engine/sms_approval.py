"""v8.2.14: automated texts wait for the operator's approval.

Operator directive of 2026-12-18: "Set automated email replies AND automated SMS replies to approval-only. Preserve all existing
suppression, STOP, operator-only and manual-takeover restrictions."

`SMSGateway.send_sms` asks `held(key)` after every existing refusal (stop list, human handoff, seller lock, operator-only) and
before the number screen and the reservation. A text whose key is not the operator's own (`op-` / `correction-`) is recorded here
as a draft and the gateway raises `SMSApprovalHeld`; nothing reaches Telnyx. One pending draft per phone: a newer draft for the
same number supersedes the older one (the redraft sweep re-drives a conversation), so the operator never sees a stack of stale
texts. Drafts hold the body (state/, never the repository) and the last 4 digits are all the CLI prints.

    python -m engine.sms_approval --list | --count | --show ID | --reject ID
    python -m engine.sms_approval --send ID [--dry-run]

`--send` re-checks the stop list and the verified-facts rule, then sends through scripts/sms_send.py (the operator's own path:
consent, quiet hours, duplicate guard, carrier brakes). The switch is env `SMS_APPROVAL_ONLY` (default on).
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from engine import desk_state

ENABLED = str(os.environ.get("SMS_APPROVAL_ONLY", "on")).strip().lower() not in {"0", "off", "false", "no"}
OPERATOR_KEYS = ("op-", "correction-")
FILE = "sms_approvals.json"


def path(state_dir=None) -> Path:
    return Path(state_dir or os.getenv("SMS_STATE_DIR") or desk_state.directory()) / FILE


def operator_key(key) -> bool:
    return str(key or "").startswith(OPERATOR_KEYS)


def held(key) -> bool:
    """True when a text with this key must wait for the operator."""
    return ENABLED and not operator_key(key)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record(phone, body, key, *, from_number="", reply_to=None, state_dir=None, now=None) -> str:
    """Store the draft (superseding an older pending one for the same phone) and return its id. Idempotent per key."""
    phone = str(phone or "")
    stamp = (now.isoformat(timespec="seconds") if now else _now())
    draft_id = hashlib.sha256(f"{key}|{phone}".encode()).hexdigest()[:10]
    with desk_state.edit(path(state_dir), {"drafts": {}}) as doc:
        drafts = doc.setdefault("drafts", {})
        old = drafts.get(draft_id)
        if old and old.get("status") == "pending":
            old["body"] = str(body or "")
            old["updated"] = stamp
            return draft_id
        if old and old.get("status") in {"sent", "rejected"}:
            return draft_id                                      # decided already: never re-opened by a retry worker
        for other_id, other in drafts.items():
            if other_id != draft_id and other.get("phone") == phone and other.get("status") == "pending":
                other["status"] = "superseded"
                other["superseded_by"] = draft_id
                other["decided"] = stamp
        drafts[draft_id] = {"key": str(key or ""), "phone": phone, "from_number": str(from_number or ""), "body": str(body or ""),
                            "reply": reply_to is not None, "created": stamp, "status": "pending"}
    _announce(draft_id, phone, body)
    return draft_id


def _announce(draft_id, phone, body) -> None:
    """One [APPROVE-REPLY] to the operator's own inbox for a NEW draft (throttled like other status alerts). Never raises."""
    try:
        from engine import desk_alerts
        desk_alerts.emit("SMS-APPROVAL", f"text to {_last4(phone)}",
                         "An automated text was drafted and HELD (approval-only mode). Nothing was sent.\n\n"
                         f"To: {_last4(phone)}\nDraft:\n{body}\n\n"
                         f"Send it:   python -m engine.sms_approval --send {draft_id}\n"
                         f"Reject it: python -m engine.sms_approval --reject {draft_id}\n")
    except Exception:                                            # noqa: BLE001 - the draft is stored; the watch reports the backlog
        pass


def drafts(state_dir=None, status="pending") -> dict:
    doc = desk_state.read(path(state_dir), {"drafts": {}})
    return {k: v for k, v in (doc.get("drafts") or {}).items() if status is None or v.get("status") == status}


def pending_phones(state_dir=None) -> set:
    """Numbers with a text waiting for the operator: the SLA watchdog and the redraft sweep leave them alone (the answer exists)."""
    try:
        return {str(v.get("phone") or "") for v in drafts(state_dir).values()}
    except (OSError, ValueError):
        return set()


def count(state_dir=None) -> int:
    return len(drafts(state_dir))


def decide(draft_id, status, state_dir=None, **extra) -> dict | None:
    with desk_state.edit(path(state_dir), {"drafts": {}}) as doc:
        item = (doc.get("drafts") or {}).get(draft_id)
        if not item:
            return None
        item.update(status=status, decided=_now(), **extra)
        return dict(item)


def _last4(phone) -> str:
    return "..." + "".join(c for c in str(phone) if c.isdigit())[-4:]


def send(draft_id, *, dry_run=False, state_dir=None) -> int:
    item = drafts(state_dir, status=None).get(draft_id)
    if not item:
        print("REFUSED no draft with that id")
        return 2
    if item.get("status") != "pending":
        print(f"REFUSED draft is {item.get('status')}, not pending")
        return 1
    from engine import send_lockdown, verified_copy
    try:                                                          # a lock added after the draft was made still wins
        why = send_lockdown.sms_block(item.get("phone"), item.get("key") or "auto")
    except Exception as exc:                                      # noqa: BLE001 - fail closed
        why = f"lock check failed ({type(exc).__name__})"
    if why:
        print("REFUSED " + why)
        return 1
    if why := verified_copy.text_block(item.get("body", "")):
        print("REFUSED " + why)
        return 1
    if dry_run:
        print(f"OK (dry run): would send draft {draft_id} to {_last4(item['phone'])}")
        return 0
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import sms_send                                              # the operator's own path: every gate but approval
    rc = sms_send.main(["--to", item["phone"], "--body", item.get("body", "")])
    if rc == 0:
        decide(draft_id, "sent", state_dir)
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Automated texts waiting for the operator's approval")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--list", action="store_true")
    g.add_argument("--count", action="store_true")
    g.add_argument("--show")
    g.add_argument("--send")
    g.add_argument("--reject")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if a.count:
        print(count())
        return 0
    if a.list:
        for draft_id, item in sorted(drafts().items(), key=lambda kv: kv[1].get("created", "")):
            print(f"{draft_id}  {_last4(item.get('phone'))}  {item.get('created')}  {len(item.get('body', ''))} chars")
        return 0
    if a.show:
        item = drafts(status=None).get(a.show)
        if not item:
            print("no draft with that id")
            return 2
        print(f"{a.show} {item.get('status')} to {_last4(item.get('phone'))}\n{item.get('body', '')}")
        return 0
    if a.reject:
        return 0 if decide(a.reject, "rejected") else 2
    return send(a.send, dry_run=a.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
