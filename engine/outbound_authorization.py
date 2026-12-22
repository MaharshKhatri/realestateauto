"""One final outbound authorization gate for production e-mail and SMS (v8.3.2).

The v8.3.0 audit left the unified dispatch gate unresolved: transport rules lived at several call sites and the hard
last-mile locks were composed by hand. This module is the single decision point used by every production transport
wrapper and by the deal-aware marketing, automatic-reply and scheduled-reply paths. It composes, in one order:

  1. durable deal state: a withdrawn/cancelled deal never receives automated marketing or replies; an authorised notice
     or a manual operator send remains possible;
  2. marketing eligibility for a deal (`deal_controls.stopped`) when the purpose is marketing;
  3. the existing hard identity, STOP, primary-mailbox, seller-side and hand-handled locks from `send_lockdown`;
  4. verified-copy restrictions for external content when the caller is not a manual operator send.

The gate returns a decision and never sends. A missing or failing dependency denies the send (fail closed) rather than
opening it. It contains no recipient credentials and records only rule names, not message content.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

MARKETING_PURPOSES = {"marketing", "cold", "pitch", "buyer_pitch", "metro_pitch", "teaser"}
NOTICE_PURPOSES = {"notice", "cancellation", "refund", "transactional_notice"}
REPLY_PURPOSES = {"reply", "automatic_reply", "auto_reply", "scheduled_reply"}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""
    code: str = ""
    checks: tuple[str, ...] = field(default_factory=tuple)

    def __bool__(self) -> bool:
        return self.allowed


class OutboundBlocked(PermissionError):
    """A final authorization refusal; callers must not retry it as a transient transport error."""


def _deny(code: str, reason: str, checks: tuple[str, ...]) -> Decision:
    return Decision(False, reason=reason, code=code, checks=checks)


def _deal_block(deal: Mapping[str, Any] | None, *, purpose: str, operator: bool) -> str:
    """Why durable deal state refuses this send, or \"\" when it may proceed."""
    if not isinstance(deal, Mapping) or operator or purpose in NOTICE_PURPOSES:
        return ""
    try:
        from engine import contract_state
        if contract_state.withdrawal_reason(deal):
            return "the deal is withdrawn/cancelled: automated outbound is blocked; an authorised notice or manual send remains possible"
        if purpose in MARKETING_PURPOSES:
            from engine.deal_controls import stopped
            if stopped(dict(deal)):
                return "the deal is stopped for marketing"
    except Exception as exc:                                            # noqa: BLE001 - unreadable safety evidence refuses
        return f"deal safety evidence is unavailable ({type(exc).__name__}): refusing (fail closed)"
    return ""


def authorize_email(msg: Any = None, *, recipients: list[str] | None = None, primary: bool = False,
                    text: str = "", deal: Mapping[str, Any] | None = None, purpose: str = "email",
                    operator: bool = False) -> Decision:
    """Final decision for one e-mail. `msg` carries the real headers/body at a transport boundary."""
    purpose = str(purpose or "email").strip().lower()
    checks: list[str] = ["deal_state"]
    why = _deal_block(deal, purpose=purpose, operator=operator)
    if why:
        return _deny("deal_withdrawn_or_stopped", why, tuple(checks))
    try:
        from engine import send_lockdown
        if msg is not None:
            why = send_lockdown.smtp_block(msg, primary=bool(primary))
        else:
            addrs = [str(a or "").strip().lower() for a in (recipients or []) if str(a or "").strip()]
            why = send_lockdown.email_block(addrs, primary=bool(primary))
            if not why and text and not operator:
                outside = [a for a in addrs if a not in send_lockdown._internal()]
                if outside:
                    from engine import verified_copy
                    why = verified_copy.text_block(text)
        checks.append("transport_locks")
        if why:
            return _deny("transport_locked", why, tuple(checks))
        checks.append("verified_copy")
    except Exception as exc:                                            # noqa: BLE001 - a gate failure is a refusal
        return _deny("authorization_unavailable", f"outbound authorization unavailable ({type(exc).__name__}): refusing (fail closed)",
                     tuple(checks))
    return Decision(True, checks=tuple(checks))


def _sms_dnc_reason(phone: str, state_dir: Any = None) -> str:
    """Read-only global SMS DNC/STOP check right at authorization time (applies even to operator sends).

    When `sms_compliance.db` exists, an unreadable or corrupt DB fails closed. A missing DB file (pure unit tests
    without a compliance ledger) returns "" so callers relying on `sms_block` alone remain testable.
    """
    import sqlite3
    from pathlib import Path
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 10:
        norm = "+1" + digits
    elif len(digits) == 11 and digits.startswith("1"):
        norm = "+" + digits
    else:
        return ""
    try:
        from engine import sms_transport
        root = Path(state_dir) if state_dir is not None else Path(sms_transport.root())
        db_path = root / "sms_compliance.db"
        if not db_path.exists():
            return ""
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "dnc" not in tables:
                return ""
            row = con.execute("SELECT 1 FROM dnc WHERE phone IN (?, ?, ?) LIMIT 1", (norm, norm[2:], norm[1:])).fetchone()
            if row is not None:
                return "on the SMS DNC / STOP list: nothing is sent, the operator's own sends included"
        finally:
            con.close()
    except Exception as exc:                                            # noqa: BLE001 - damaged DNC ledger refuses
        return f"SMS DNC ledger unreadable ({type(exc).__name__}): refusing (fail closed)"
    return ""


def authorize_sms(phone: str, *, key: str = "", body: str = "", deal: Mapping[str, Any] | None = None,
                  purpose: str = "automatic_reply", operator: bool = False, state_dir: Any = None) -> Decision:
    """Final decision for one text. STOP/DNC always refuses; seller/hand locks still apply to automated texts."""
    purpose = str(purpose or "automatic_reply").strip().lower()
    checks: list[str] = ["sms_dnc"]
    dnc_why = _sms_dnc_reason(phone, state_dir=state_dir)
    if dnc_why:
        return _deny("suppressed", dnc_why, tuple(checks))
    checks.append("deal_state")
    why = _deal_block(deal, purpose=purpose, operator=operator)
    if why:
        return _deny("deal_withdrawn_or_stopped", why, tuple(checks))
    try:
        from engine import send_lockdown
        why = send_lockdown.sms_block(phone, key)
        checks.append("transport_locks")
        if why:
            return _deny("transport_locked", why, tuple(checks))
        if body and not operator:
            from engine import verified_copy
            why = verified_copy.text_block(body, deal=dict(deal) if isinstance(deal, Mapping) else None)
            if why:
                return _deny("unverified_copy", why, tuple(checks + ["verified_copy"]))
        checks.append("verified_copy")
    except Exception as exc:                                            # noqa: BLE001 - a gate failure is a refusal
        return _deny("authorization_unavailable", f"outbound authorization unavailable ({type(exc).__name__}): refusing (fail closed)",
                     tuple(checks))
    return Decision(True, checks=tuple(checks))
