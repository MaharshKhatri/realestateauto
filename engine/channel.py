"""v5.8 item 5: answer each person on the channel they last used, and send every text through Telnyx.

- `note(deal, thread)` (deal_ledger.apply_message): a seller message that came by text (the Telnyx desk, or a Google Voice notification) sets
  last_channel "sms"; anything else "email".
- `pick(deal, now)`: their last channel. An e-mail thread switches to a Telnyx text only after 48 hours of silence (no message from them and
  nothing from us), and only when their number is sms_permitted in the SMS consent ledger.
- desk_dispatch routes a seller action that `pick` says is a text into the Telnyx queue (sms_transport.enqueue_action: consent, quiet
  hours, brakes, the stop list), never to a Google Voice relay address.
- Google Voice is read (its notification e-mails) but never sent through: `refuse_voice_relay` stops any SMTP message addressed to
  ...@txt.voice.google.com (national_autopilot.send_smtp, gv_bridge.send_via_gmail).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

VOICE_RELAY = "txt.voice.google.com"
SILENCE = timedelta(hours=48)


class VoiceSendRefused(RuntimeError):
    """A message addressed to a Google Voice relay address: texts go through Telnyx only."""


def is_voice_relay(address: str) -> bool:
    return str(address or "").strip().casefold().rstrip(">").rpartition("@")[2] == VOICE_RELAY


def refuse_voice_relay(msg: Any) -> None:
    from email.utils import getaddresses
    for header in ("To", "Cc", "Bcc"):
        for _name, addr in getaddresses([v for v in (msg.get_all(header) or []) if v]):
            if is_voice_relay(addr):
                raise VoiceSendRefused("Google Voice sending is removed: texts go through Telnyx (engine/sms_gateway.py)")


def note(deal: dict[str, Any], thread: dict[str, Any] | None, now: datetime, *, sender: str = "") -> None:
    channel = "sms" if (thread or {}).get("channel") in {"sms", "voice"} or is_voice_relay(sender) else "email"
    deal.update(last_channel=channel, last_channel_at=now.isoformat())


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def last_touch(deal: dict[str, Any]) -> datetime | None:
    """The newest message either way: theirs, or one of ours that went out."""
    times = [_parse(deal.get("last_seller_at")), _parse(deal.get("last_channel_at"))]
    times += [_parse(a.get("updated")) for a in (deal.get("actions") or {}).values() if a.get("status") == "sent"]
    times = [t for t in times if t]
    return max(times) if times else None


def sms_permitted(phone: str) -> bool:
    from engine import sms_transport
    try:
        contact = sms_transport.ledger().get_contact(phone)
        return bool(contact and contact.sms_permitted and not sms_transport.ledger().is_suppressed(phone))
    except Exception:                                                  # noqa: BLE001 - unreadable consent = no permission
        return False


def pick(deal: dict[str, Any], now: datetime, *, permitted=sms_permitted) -> str:
    """"email" or "sms" for the next message to the seller side."""
    from engine import deal_ledger
    phone = deal_ledger.digits(deal.get("agent_phone"))
    last = deal.get("last_channel") or ("sms" if (deal.get("seller_thread") or {}).get("channel") == "sms" else "email")
    if last == "sms":
        return "sms" if phone else "email"
    if not deal.get("agent_email"):
        return "sms" if phone and permitted(phone) else "email"
    touched = last_touch(deal)
    if phone and touched and now - touched >= SILENCE and permitted(phone):
        return "sms"
    return "email"
