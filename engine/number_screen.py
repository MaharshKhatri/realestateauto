"""v8.1.1 (2026-12-17): one number screen in front of Telnyx for EVERY text.

Dec 16: 54 texts came back 40021 ("Destination is not a mobile phone. Mobile-only setting is active"), 52 of them operator texts from
scripts/sms_send.py. Only the program paths ran the carrier screen; send_operator_text ran none, a number we had texted before was never
looked up, and an unknown line type always went. Each refusal cost a segment and one counted as a carrier strike.

Now `check()` runs before the number reservation in every transport path and again inside SMSGateway.send_sms (the one place every
text passes), whatever the key:
  1. the number itself: not 10 digits, toll-free (800 833 844 855 866 877 888), premium 900, an area code or exchange starting with
     0 / 1, or an N11 code -> never texted;
  2. a cached line type that is not mobile -> never texted;
  3. no cached type -> one Telnyx lookup (carrier_lookup, 180-day cache, its daily cap); not mobile -> never texted; a lookup that can't
     answer holds a first / cold / operator text ("line_type_unknown", retried later) and lets a reply to someone who texted us go.
A number refused for its line or its digits is marked e-mail-only on every deal that holds it (buyer rows, the listing agent) and its
pending text pitches are skipped; it goes on the stop list only when it never texted us (a texter's messages must still reach the
operator).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

from engine import carrier_lookup

LOGGER = logging.getLogger(__name__)

SCREEN = True
FAIL_CLOSED_UNKNOWN = True
TOLL_FREE = frozenset({"800", "833", "844", "855", "866", "877", "888"})
NON_MOBILE_TYPES = frozenset({"voip", "fixed line", "fixed_line", "landline", "fixed", "toll_free", "toll free", "fixed line or mobile"})


def _ten(phone) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def structural_problem(phone) -> str:
    """Why these digits can never take a text ("" = they can)."""
    digits = _ten(phone)
    if len(digits) != 10:
        return "invalid_length"
    npa, nxx = digits[:3], digits[3:6]
    if npa in TOLL_FREE:
        return "toll_free"
    if npa == "900":
        return "premium_900"
    if npa[0] in "01" or nxx[0] in "01" or npa[1:] == "11" or nxx[1:] == "11":
        return "invalid_number"
    return ""


def non_mobile(kind) -> bool:
    """With the mobile-only profile (SMS_MOBILE_ONLY, default on) anything but a mobile line; otherwise the fixed / toll-free types."""
    kind = str(kind or "").strip().lower()
    if not kind:
        return False
    if carrier_lookup.mobile_only():
        return kind not in carrier_lookup.MOBILE_TYPES
    return kind in NON_MOBILE_TYPES or carrier_lookup.is_landline(kind)


def cached_problem(phone, now: datetime, state_dir=None) -> str:
    """The digits or a cached non-mobile line type: no paid lookup."""
    if why := structural_problem(phone):
        return why
    kind = str(carrier_lookup.cached(phone, now, state_dir) or "").strip().lower()
    return f"non_mobile:{kind}" if non_mobile(kind) else ""


def screen(phone, now: datetime, *, state_dir=None, reply: bool = False) -> str:
    """"" = the number can take a text. Otherwise a reason code: invalid_length / toll_free / premium_900 / invalid_number /
    non_mobile:<type> / line_type_unknown (a cold or operator text while the lookup can't answer)."""
    if not SCREEN:
        return ""
    if why := cached_problem(phone, now, state_dir):
        return why
    kind = str(carrier_lookup.cached(phone, now, state_dir) or "").strip().lower()
    if kind:
        return ""                                                   # cached and mobile
    if not carrier_lookup.enabled():
        return ""                                                   # no lookup configured: the digits were the whole screen
    kind = str(carrier_lookup.line_type(phone, now, state_dir) or "").strip().lower()
    if non_mobile(kind):
        return f"non_mobile:{kind}"
    if not kind and FAIL_CLOSED_UNKNOWN and not reply and carrier_lookup.mobile_only():
        return "line_type_unknown"
    return ""


def permanent(reason: str) -> bool:
    return bool(reason) and reason != "line_type_unknown"


def mark_email_only(phone, reason: str, now: datetime) -> int:
    """Mark the number e-mail-only on every deal row that holds it; its pending text pitches are skipped. -> rows changed."""
    from engine import deal_ledger, desk_state
    digits = deal_ledger.digits(phone)
    if not digits or not deal_ledger.path().exists():
        return 0
    changed = 0
    try:
        with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
            for deal in (doc.get("deals") or {}).values():
                if not isinstance(deal, dict):
                    continue
                for contact, row in (deal.get("buyers") or {}).items():
                    if isinstance(row, dict) and digits in {deal_ledger.digits(contact), deal_ledger.digits(row.get("phone"))} \
                            and not row.get("sms_email_only"):
                        row.update(sms_email_only=reason, sms_email_only_at=now.isoformat(), sms_ineligible=True)
                        changed += 1
                if deal_ledger.digits(deal.get("agent_phone")) == digits and not deal.get("agent_sms_email_only"):
                    deal.update(agent_sms_email_only=reason, agent_sms_email_only_at=now.isoformat(), agent_sms_ineligible=True)
                    changed += 1
    except Exception:                                                # noqa: BLE001 - marking never blocks the refusal itself
        LOGGER.warning("number screen: could not mark a number e-mail-only")
    try:
        from engine import sms_transport
        changed += sms_transport._mark_ledger_voip_skipped(phone, now, reason="screen_" + reason.replace(":", "_"))
    except Exception:                                                # noqa: BLE001
        pass
    return changed


def _counts_path(state_dir=None):
    from pathlib import Path
    from engine import desk_state
    return (Path(state_dir) if state_dir else desk_state.directory()) / "number_screen_counts.json"


def count_refusal(why: str, now: datetime, state_dir=None) -> None:
    """v8.2: refusals before Telnyx per Eastern day and reason (the morning scoreboard's "40021 pre-screen rejections"). Counts only."""
    try:
        from zoneinfo import ZoneInfo
        from engine import desk_state
        day = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
        code = str(why).split(":")[0] if not str(why).startswith("non_mobile") else str(why)
        with desk_state.edit(_counts_path(state_dir), {}) as doc:
            row = doc.setdefault(day, {})
            row[code] = int(row.get(code, 0)) + 1
            for old in sorted(doc)[:-14]:
                doc.pop(old, None)
    except Exception:                                                # noqa: BLE001 - a count never blocks the refusal
        LOGGER.debug("number screen count failed", exc_info=True)


def counts(day: str | None = None, state_dir=None) -> dict:
    try:
        from engine import desk_state
        doc = desk_state.read(_counts_path(state_dir), {})
    except Exception:                                                # noqa: BLE001
        return {}
    return dict(doc.get(day, {})) if day else dict(doc)


def check(gateway, phone, now: datetime, *, reply: bool = False) -> str:
    """The screen plus its bookkeeping. -> "" (send) or the reason the text must not reach Telnyx."""
    if not SCREEN:
        return ""
    state_dir = getattr(getattr(gateway, "config", None), "state_dir", None)
    why = screen(phone, now, state_dir=state_dir, reply=reply)
    if not permanent(why):
        return why
    mark_email_only(phone, why, now)
    count_refusal(why, now, state_dir)
    try:
        from engine import sms_transport
        if structural_problem(phone) in ("invalid_length",):
            pass                                                     # the stop list stores E.164 numbers only: nothing to suppress
        elif not sms_transport.texted_us(gateway, phone) and not gateway.ledger.is_suppressed(phone):
            gateway.ledger.suppress(phone, reason=f"number screen: {why}", source="number_screen", now=now)
    except Exception:                                                # noqa: BLE001
        LOGGER.warning("number screen: could not record a stop for a non-textable number")
    LOGGER.info("number screen: ...%s refused before Telnyx (%s)", str(phone)[-4:], why)
    return why
