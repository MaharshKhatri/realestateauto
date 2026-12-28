"""Provider-agnostic two-way SMS with a compliance-first send path.

* Telnyx v2 REST is primary; Twilio is used only when the primary fails before
  accepting a message.  A read timeout is an *unknown* outcome and is never
  blindly retried through the fallback (that could duplicate a text).
* Telnyx webhooks use Ed25519 over ``timestamp|raw_body`` with a five-minute
  replay window.  Twilio form webhooks use HMAC-SHA1 over the exact public URL
  and sorted form parameters.
* STOP/UNSUBSCRIBE writes the global DNC ledger in the same SQLite transaction
  that records the inbound webhook, before any negotiator handoff.
* No outbound text is sent without an explicit permission record or an active
  24-hour inbound-session window.  A published business line or an email reply
  is not, by itself, treated as SMS consent.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import importlib
import inspect
import json
import logging
import math
import os
import random
import re
import sqlite3
import unicodedata
from collections.abc import Mapping
import contextlib
import threading
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qsl
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from .call_queue import normalize_phone, parse_datetime, utc_now
from .deal_ledger import HOSTILE

LOGGER = logging.getLogger(__name__)
TELNYX_MESSAGES_URL = "https://api.telnyx.com/v2/messages"
TWILIO_MESSAGES_URL = "https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
OPT_OUT_TEXT = "Reply STOP to opt out."
APPEND_OPT_OUT = False                # v5.9 (operator 2026-12-09): no carrier STOP line is appended; inbound STOP is still honored
BUYER_OPTIN_V78 = True                 # v7.8: upgrade inbound buyer 'send all deals' texts to sms_permitted=1
_STOP_LINE = re.compile(r"[ \t]*\b(?:Reply|Text) STOP\b[^.\n]*\.?", re.I)


def strip_opt_out(body):
    """Any carrier STOP-notice sentence out of an outbound text (one written or queued before v5.9)."""
    cleaned = _STOP_LINE.sub("", str(body or ""))
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip() or str(body or "")
STOP_WORDS = frozenset({"STOP", "STOPALL", "UNSUBSCRIBE", "CANCEL", "END", "QUIT", "REVOKE"})
START_WORDS = frozenset({"START", "UNSTOP"})
HELP_WORDS = frozenset({"HELP", "INFO"})


class SMSError(Exception):
    """Base class for expected SMS failures."""


class SMSSuppressed(SMSError):
    pass


class SMSPermissionError(SMSError):
    pass


class SMSConfigurationError(SMSError):
    pass


class SMSInFlight(SMSError):
    pass


class SMSNonMobile(SMSPermissionError):
    """v8.1.1: the number can't take a text (its digits, or a non-mobile line on our mobile-only Telnyx profile): refused before Telnyx."""

    def __init__(self, reason: str):
        super().__init__(f"number screen: {reason}")
        self.reason = reason


class SMSHumanHandoff(SMSPermissionError):
    """v8.1.1: the texter asked for a person: only the operator's own texts go to this number until it is released."""


class SMSSellerLocked(SMSPermissionError):
    """v8.2.2: the listing agent, seller or title company of a signed / accepted deal: only the operator's own texts go."""


class SMSApprovalHeld(SMSPermissionError):
    """v8.2.14: an automated text is held as a draft for the operator (python -m engine.sms_approval --send ID)."""

    def __init__(self, draft_id: str):
        super().__init__(f"held for approval: draft {draft_id}")
        self.draft_id = draft_id


class SMSUnverifiedCopy(SMSPermissionError):
    """v8.2.14: an automated text about a verified-facts-only deal carries a claim the deal record does not support."""


class SMSDuplicate(SMSError):
    """v6.2 step 3a: the same body to the same number inside 24 h, or a second unprompted text to one number inside 24 h."""


DUPLICATE_WINDOW = timedelta(hours=24)
LEDGER_BUSY_MS = 30000
SHUTDOWN_GRACE_SECONDS = 15                    # v6.2 step 4: the workers get this long to settle the text in flight on SIGTERM
DUPLICATE_GUARD = True                         # tests written before v6.2 (several texts to one number on purpose) pin it off


def _norm_body(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip().lower()


def repeat_problem(db, phone: str, body: str, now: datetime, *, allow_24h_buyer: bool = False) -> str:
    """Why this text must not go (empty = fine): an identical body to this number in 24 h, or (no inbound from them since our last text)
    a second unprompted text to this number in 24 h. Failed sends don't count. Active-deal buyers skip the 24h unprompted cap (v7.6)."""
    since = (now - DUPLICATE_WINDOW).astimezone(UTC).isoformat()
    outs = db.execute(
        """SELECT h.body, h.at FROM sms_history h LEFT JOIN outbound o ON o.idempotency_key=h.id
           WHERE h.phone=? AND h.at>=? AND COALESCE(h.direction,'out')='out' AND COALESCE(o.status,'sent') NOT IN ('failed','cancelled')
           ORDER BY h.at""", (phone, since)).fetchall()
    if not outs:
        return ""
    want = _norm_body(body)
    if any(_norm_body(r["body"]) == want for r in outs):
        return "the same text already went to this number in the last 24 hours"
    if allow_24h_buyer:
        return ""
    last = outs[-1]["at"]
    replied = db.execute("SELECT 1 FROM inbound WHERE from_phone=? AND received_at>? LIMIT 1", (phone, last)).fetchone()
    if not replied:
        replied = db.execute("SELECT 1 FROM sms_history WHERE phone=? AND direction='in' AND at>? LIMIT 1", (phone, last)).fetchone()
    if not replied:
        return "a text already went to this number in the last 24 hours and they haven't answered (one unprompted text per 24 hours)"
    return ""


STICKY_SENDER = True                           # v6.5: one of our numbers per contact; tests written before v6.5 pin it off
_LIVE_OUT = ("failed", "cancelled", "rejected")


def _ts(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return parse_datetime(str(value)).timestamp()
    except Exception:                                                # noqa: BLE001 - an unreadable stamp never decides
        return 0.0


def sticky_number(db, phone: str) -> str:
    """v6.5: the pool number this contact texts with: the latest of the number they last texted (inbound.to_phone) and the number we
    last texted them from (a live outbound row). Empty = no history yet."""
    best: tuple[float, str] = (0.0, "")
    queries = (
        ("SELECT to_phone n, received_at t FROM inbound WHERE from_phone=? ORDER BY received_at DESC LIMIT 1", (phone,)),
        ("SELECT from_phone n, created_at t FROM outbound WHERE to_phone=? AND status NOT IN (?,?,?) ORDER BY created_at DESC LIMIT 1",
         (phone, *_LIVE_OUT)),
    )
    for sql, args in queries:
        try:
            row = db.execute(sql, args).fetchone()
        except sqlite3.OperationalError:
            continue
        if row and row["n"] and _ts(row["t"]) >= best[0]:
            best = (_ts(row["t"]), row["n"])
    return best[1]


def sticky_problem(db, phone: str, sender: str) -> str:
    """Why `sender` must not text `phone` (empty = fine): the contact already texts with another of our numbers."""
    if not STICKY_SENDER:
        return ""
    mine = sticky_number(db, phone)
    if mine and sender and mine != sender:
        return f"sticky sender: this contact texts with ...{mine[-4:]}, never a second number"
    return ""


class QuietHoursError(SMSError):
    def __init__(self, retry_after: datetime) -> None:
        super().__init__(f"Recipient quiet hours; retry after {retry_after.isoformat()}")
        self.retry_after = retry_after


class SMSRateLimitError(SMSError):
    def __init__(self, scope: str, retry_after: datetime) -> None:
        super().__init__(f"{scope} daily SMS cap reached")
        self.scope = scope
        self.retry_after = retry_after


class ProviderError(SMSError):
    def __init__(
        self,
        provider: str,
        detail: str,
        *,
        accepted: bool | None,
        status_code: int | None = None,
        codes: tuple[str, ...] = (),
    ) -> None:
        super().__init__(f"{provider}: {detail}")
        self.provider = provider
        self.detail = detail
        # True = provider accepted; False = definitively not accepted;
        # None = outcome unknown, so a blind fallback is unsafe.
        self.accepted = accepted
        self.status_code = status_code
        self.codes = codes


@dataclass(frozen=True, slots=True)
class ProviderResult:
    provider: str
    message_id: str
    status: str
    raw: Mapping[str, Any] = field(default_factory=dict)


class SMSProvider(Protocol):
    name: str

    def send_sms(
        self,
        *,
        to: str,
        from_number: str,
        body: str,
        idempotency_key: str,
    ) -> ProviderResult:
        ...


@dataclass(frozen=True, slots=True)
class SMSContact:
    phone: str
    timezone: str
    sms_permitted: bool = False
    consent_source: str = ""
    business_line: bool = False

    def normalized(self) -> SMSContact:
        return SMSContact(
            phone=normalize_phone(self.phone),
            timezone=self.timezone.strip(),
            sms_permitted=self.sms_permitted,
            consent_source=self.consent_source.strip(),
            business_line=self.business_line,
        )


@dataclass(frozen=True, slots=True)
class InboundMessage:
    provider: str
    event_id: str
    message_id: str
    from_phone: str
    to_phone: str
    text: str
    received_at: datetime
    media_urls: tuple[str, ...] = ()
    raw: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": "sms",
            "provider": self.provider,
            "event_id": self.event_id,
            "message_id": self.message_id,
            "from_phone": self.from_phone,
            "to_phone": self.to_phone,
            "text": self.text,
            "received_at": self.received_at.isoformat(),
            "media_urls": list(self.media_urls),
            "raw": dict(self.raw),
        }


@dataclass(frozen=True, slots=True)
class InboundResult:
    action: str
    duplicate: bool
    suppressed: bool
    message: InboundMessage


@dataclass(frozen=True, slots=True)
class SendResult:
    status: str
    idempotency_key: str
    provider: str | None = None
    message_id: str | None = None
    send_after: datetime | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "provider": self.provider,
            "message_id": self.message_id,
            "send_after": None if self.send_after is None else self.send_after.isoformat(),
            "detail": self.detail,
        }


# 2026-12-12: a handoff that keeps failing (Dec 11: "SMS reply budget slot temporarily busy" after the draft was written) was retried
# forever, re-drafting with the model each time: 526 redraft calls in one day, $1.96. A text is handed off at most this many times; after
# that it stays failed for the [UNANSWERED] / [SLA-MISS] path (the re-draft sweep reopens it once more).
MAX_HANDOFF_ATTEMPTS = 4


def _convo_kind(key, reply_to=None) -> str:
    """The conversation kind of a text: "salvage-" keys are the one salvage, "correction-" keys the operator's correction of a false
    statement we sent (2026-12-11, owner-instructed; engine/conversation.py allows one per person per 7 days), replies, else auto."""
    key = str(key or "")
    if reply_to is None and key.startswith("contract-"):           # v7.5: a signed deal's buyer pitch (engine/contract_blast): the per-property
        return "buyer_hunt_pitch"                                  # hunt cap, the daily cap and every body rule; not the cross-deal cold cap
    return ("salvage" if key.startswith("salvage-") else "correction" if key.startswith("correction-")
            else "reply" if reply_to is not None else "auto")


@dataclass(frozen=True, slots=True)
class SMSGatewayConfig:
    state_dir: Path = Path("state")
    telnyx_api_key: str | None = None
    telnyx_public_key: str | None = None
    telnyx_messaging_profile_id: str | None = None
    telnyx_webhook_url: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_messaging_service_sid: str | None = None
    default_from_number: str | None = None
    public_webhook_base_url: str | None = None
    recipient_daily_cap: int = 3
    sender_daily_cap: int = 1000
    quiet_start_hour: int = 8
    quiet_end_hour: int = 20
    telnyx_replay_tolerance_seconds: int = 300

    def __post_init__(self) -> None:
        if not 1 <= self.recipient_daily_cap <= 20:
            raise ValueError("recipient_daily_cap must be between 1 and 20")
        if not 1 <= self.sender_daily_cap <= 100_000:
            raise ValueError("sender_daily_cap is outside the safe range")
        if not 0 <= self.quiet_start_hour < self.quiet_end_hour <= 23:
            raise ValueError("Quiet hours must be a same-day 00:00–23:00 window")
        if self.default_from_number:
            normalize_phone(self.default_from_number)

    @classmethod
    def from_env(cls) -> SMSGatewayConfig:
        def integer(name: str, default: int) -> int:
            return int(os.environ.get(name, str(default)))

        return cls(
            state_dir=Path(os.environ.get("SMS_STATE_DIR", "state")),
            telnyx_api_key=os.environ.get("TELNYX_API_KEY"),
            telnyx_public_key=os.environ.get("TELNYX_PUBLIC_KEY"),
            telnyx_messaging_profile_id=os.environ.get("TELNYX_MESSAGING_PROFILE_ID"),
            telnyx_webhook_url=os.environ.get("TELNYX_WEBHOOK_URL"),
            twilio_account_sid=os.environ.get("TWILIO_ACCOUNT_SID"),
            twilio_auth_token=os.environ.get("TWILIO_AUTH_TOKEN"),
            twilio_messaging_service_sid=os.environ.get("TWILIO_MESSAGING_SERVICE_SID"),
            default_from_number=os.environ.get("SMS_FROM_NUMBER"),
            public_webhook_base_url=os.environ.get("PUBLIC_WEBHOOK_BASE_URL"),
            recipient_daily_cap=integer("SMS_RECIPIENT_DAILY_CAP", 3),
            sender_daily_cap=integer("SMS_SENDER_DAILY_CAP", 1000),
            quiet_start_hour=integer("SMS_QUIET_START_HOUR", 8),
            quiet_end_hour=integer("SMS_QUIET_END_HOUR", 20),
            telnyx_replay_tolerance_seconds=integer(
                "TELNYX_REPLAY_TOLERANCE_SECONDS", 300
            ),
        )


class TelnyxProvider:
    name = "telnyx"

    def __init__(
        self,
        *,
        api_key: str,
        messaging_profile_id: str | None = None,
        webhook_url: str | None = None,
        timeout_seconds: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.messaging_profile_id = messaging_profile_id
        self.webhook_url = webhook_url
        self.client = httpx.Client(timeout=timeout_seconds, transport=transport)

    def send_sms(
        self,
        *,
        to: str,
        from_number: str,
        body: str,
        idempotency_key: str,
    ) -> ProviderResult:
        payload: dict[str, Any] = {"from": from_number, "to": to, "text": body}
        if self.messaging_profile_id:
            payload["messaging_profile_id"] = self.messaging_profile_id
        if self.webhook_url:
            payload["webhook_url"] = self.webhook_url
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Harmless to providers that ignore it and useful for log
            # correlation where supported.
            "X-Request-Id": idempotency_key,
        }
        try:
            response = self.client.post(
                TELNYX_MESSAGES_URL, json=payload, headers=headers
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderError("telnyx", str(exc), accepted=False) from exc
        except httpx.ReadTimeout as exc:
            raise ProviderError("telnyx", str(exc), accepted=None) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("telnyx", str(exc), accepted=None) from exc
        if 200 <= response.status_code < 300:
            try:
                data = response.json()
                message = data.get("data", {})
                if not isinstance(message, dict):
                    raise TypeError("Telnyx data payload is not an object")
            except (ValueError, TypeError, AttributeError) as exc:
                raise ProviderError(
                    "telnyx",
                    "Provider returned an unreadable success response",
                    accepted=None,
                    status_code=response.status_code,
                ) from exc
            recipients = message.get("to")
            provider_status = (
                str(recipients[0].get("status", "queued"))
                if isinstance(recipients, list)
                and recipients
                and isinstance(recipients[0], dict)
                else "queued"
            )
            return ProviderResult(
                provider=self.name,
                message_id=str(message.get("id", "")),
                status=provider_status,
                raw=data,
            )
        # 4xx responses other than timeout/conflict/rate-limit responses are
        # definitive rejections.  A 5xx can be emitted after a provider has
        # accepted work, so its outcome is unknown and blind failover could
        # duplicate a message.
        accepted: bool | None = (
            False
            if response.status_code == 503
            or (
                400 <= response.status_code < 500
                and response.status_code not in {408, 409, 425, 429}
            )
            else None
        )
        try:
            errors = response.json().get("errors") or []
            codes = tuple(str(e["code"]) for e in errors if isinstance(e, dict) and "code" in e)
        except (ValueError, AttributeError, TypeError):
            codes = ()
        raise ProviderError(
            "telnyx",
            f"HTTP {response.status_code}: {response.text[:300]}",
            accepted=accepted,
            status_code=response.status_code,
            codes=codes,
        )


class TwilioProvider:
    name = "twilio"

    def __init__(
        self,
        *,
        account_sid: str,
        auth_token: str,
        messaging_service_sid: str | None = None,
        status_callback_url: str | None = None,
        timeout_seconds: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.messaging_service_sid = messaging_service_sid
        self.status_callback_url = status_callback_url
        self.client = httpx.Client(timeout=timeout_seconds, transport=transport)

    def send_sms(
        self,
        *,
        to: str,
        from_number: str,
        body: str,
        idempotency_key: str,
    ) -> ProviderResult:
        del idempotency_key  # Twilio's Messages resource has no idempotency key.
        form: dict[str, str] = {"To": to, "Body": body}
        if self.messaging_service_sid:
            form["MessagingServiceSid"] = self.messaging_service_sid
        else:
            form["From"] = from_number
        if self.status_callback_url:
            form["StatusCallback"] = self.status_callback_url
        url = TWILIO_MESSAGES_URL.format(account_sid=self.account_sid)
        try:
            response = self.client.post(
                url,
                data=form,
                auth=(self.account_sid, self.auth_token),
                headers={"Accept": "application/json"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ProviderError("twilio", str(exc), accepted=False) from exc
        except httpx.ReadTimeout as exc:
            raise ProviderError("twilio", str(exc), accepted=None) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("twilio", str(exc), accepted=None) from exc
        if 200 <= response.status_code < 300:
            try:
                data = response.json()
                if not isinstance(data, dict):
                    raise TypeError("Twilio response is not an object")
            except (ValueError, TypeError) as exc:
                raise ProviderError(
                    "twilio",
                    "Provider returned an unreadable success response",
                    accepted=None,
                    status_code=response.status_code,
                ) from exc
            return ProviderResult(
                provider=self.name,
                message_id=str(data.get("sid", "")),
                status=str(data.get("status", "queued")),
                raw=data,
            )
        accepted = (
            False
            if response.status_code == 503
            or (
                400 <= response.status_code < 500
                and response.status_code not in {408, 409, 425, 429}
            )
            else None
        )
        raise ProviderError(
            "twilio",
            f"HTTP {response.status_code}: {response.text[:300]}",
            accepted=accepted,
            status_code=response.status_code,
        )


def verify_telnyx_signature(
    raw_body: bytes,
    signature_b64: str,
    timestamp: str,
    public_key_b64: str,
    now: datetime | None = None,
    tolerance_seconds: int = 300,
) -> bool:
    """Verify Telnyx API v2's Ed25519 signature and replay window."""

    try:
        timestamp_int = int(timestamp)
        now_ts = int((now or utc_now()).timestamp())
        if abs(now_ts - timestamp_int) > tolerance_seconds:
            return False
        signature = base64.b64decode(signature_b64, validate=True)
        public_key = base64.b64decode(public_key_b64, validate=True)
        if len(signature) != 64 or len(public_key) != 32:
            return False
        signed_payload = timestamp.encode("ascii") + b"|" + raw_body
        VerifyKey(public_key).verify(signed_payload, signature)
        return True
    except (
        ValueError,
        TypeError,
        UnicodeEncodeError,
        binascii.Error,
        BadSignatureError,
    ):
        return False


def verify_twilio_signature(
    auth_token: str,
    signature: str,
    url: str,
    params: Mapping[str, Any],
) -> bool:
    """Verify Twilio's default HMAC-SHA1 form-webhook signature."""

    if not auth_token or not signature or not url:
        return False
    pieces = [url]
    for key in sorted(params):
        value = params[key]
        if isinstance(value, (list, tuple)):
            for entry in value:
                pieces.append(str(key) + str(entry))
        else:
            pieces.append(str(key) + str(value))
    digest = hmac.new(
        auth_token.encode("utf-8"),
        "".join(pieces).encode("utf-8"),
        hashlib.sha1,
    ).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature)


def classify_inbound_text(text: str) -> str:
    tokens = re.findall(r"[A-Z]+", text.upper())
    compact = re.sub(r"[^A-Z]", "", text.upper())
    if compact in STOP_WORDS or compact in {
        "DONTTEXTME",
        "DONOTTEXTME",
        "REMOVEME",
        "OPTOUT",
    }:
        return "stop"
    if HOSTILE.search(text) or re.search(
        r"\b(?:wrong number|(?:do not|don['’]?t|never|quit) (?:text|message|contact)(?: me| us| this number)?|"
        r"(?:remove|delete|erase|drop)\s+(?:me|us|(?:(?:this|my|the)\s+)?(?:phone\s+)?number|my\s+contact)(?:\s+from\s+(?:the|your|this)\s+(?:list|system|database))?|"
        r"remove\s+from\s+(?:the|your|this)\s+(?:list|text\s+list)|"
        r"(?:take|get|pull)\s+(?:me|us|(?:(?:this|my|the)\s+)?(?:phone\s+)?number)\s+off(?:\s+(?:the|your|this)\s+(?:list|text\s+list))?|"
        r"no (?:more )?(?:texts?|messages?)(?: please)?|opt[ -]out|"
        r"(?:file|filing|start|pursue) a lawsuit|you(?:'re| are) (?:getting |being )?sued)\b",
        text, re.I,
    ):
        return "stop"
    if "UNSUBSCRIBE" in tokens:
        return "stop"
    if tokens and tokens[0] in STOP_WORDS and len(tokens) <= 5:
        return "stop"
    if len(tokens) <= 3 and "STOP" in tokens:
        return "stop"
    if "STOP" in tokens and set(tokens).intersection(
        {"TEXT", "TEXTS", "SMS", "MESSAGE", "MESSAGES", "UPDATES", "ALERTS"}
    ):
        return "stop"
    if compact in START_WORDS:
        return "start"
    if compact in HELP_WORDS:
        return "help"
    return "message"


def _next_allowed_local(
    now_utc: datetime,
    zone_name: str,
    *,
    start_hour: int,
    end_hour: int,
) -> tuple[datetime, str, bool]:
    try:
        zone = ZoneInfo(zone_name)
    except ZoneInfoNotFoundError as exc:
        raise SMSConfigurationError(f"Unknown recipient timezone: {zone_name!r}") from exc
    local = now_utc.astimezone(zone)
    local_date = local.date().isoformat()
    current = local.time()
    if time(start_hour, 0) <= current < time(end_hour, 0):
        return now_utc, local_date, True
    target_date = local.date()
    if current >= time(end_hour, 0):
        target_date += timedelta(days=1)
    target_local = datetime.combine(
        target_date, time(start_hour, 0), tzinfo=zone
    )
    return target_local.astimezone(UTC), local_date, False


def assigned_ok(state_dir: Path | str, number: str) -> bool:
    """v6.5: False only when the campaign gate lists its assigned numbers and `number` is not one of them (no file / no list = no gate)."""
    try:
        gate = json.loads((Path(state_dir) / "telnyx_campaign.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    assigned = {normalize_phone(n) for n in gate.get("assigned_numbers") or () if n}
    return not assigned or normalize_phone(number) in assigned


def campaign_open(state_dir: Path | str) -> bool:
    """False only while the activation checker's gate file says the campaign is not provisioned (no file = no gate)."""
    try:
        gate = json.loads((Path(state_dir) / "telnyx_campaign.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    return bool(gate.get("provisioned"))


def checkpoint_ledger(ledger) -> bool:
    """v7.3: on SIGTERM, after the workers settled, PRAGMA wal_checkpoint(TRUNCATE) so the ledger file is whole on disk. Never raises."""
    try:
        with ledger._db() as con:
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True
    except Exception:                                                # noqa: BLE001 - a busy / missing ledger: the WAL stays valid
        return False


class ComplianceLedger:
    """SQLite-backed DNC, consent, rate, idempotency, and outbox ledger."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        from engine import sqlite_safe
        sqlite_safe.ensure_private(self.path)                        # v7.3: os.close() on the ledger dropped other threads' locks
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path, timeout=30.0, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        # v7.3 (ledger malformed twice Dec 11-12): every connection WAL, 30 s busy wait, synchronous=NORMAL (durable against a process kill in
        # WAL mode); journal_mode is only switched when it isn't WAL yet (the switch itself needs the write lock)
        connection.execute(f"PRAGMA busy_timeout={LEDGER_BUSY_MS}")
        if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    @contextmanager
    def _db(self):
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._db() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS dnc (
                    phone TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,
                    source TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS consent (
                    phone TEXT PRIMARY KEY,
                    sms_permitted INTEGER NOT NULL DEFAULT 0,
                    consent_source TEXT NOT NULL DEFAULT '',
                    timezone TEXT NOT NULL DEFAULT '',
                    business_line INTEGER NOT NULL DEFAULT 0,
                    session_until TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS inbound (
                    provider TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    from_phone TEXT NOT NULL,
                    to_phone TEXT NOT NULL,
                    text TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    media_json TEXT NOT NULL,
                    handoff_status TEXT NOT NULL DEFAULT 'pending',
                    handoff_error TEXT,
                    handoff_started_at TEXT,
                    created_at TEXT NOT NULL,
                    reply_due TEXT,
                    burst_event TEXT,
                    PRIMARY KEY (provider, event_id)
                );
                CREATE TABLE IF NOT EXISTS outbound (
                    idempotency_key TEXT PRIMARY KEY,
                    to_phone TEXT NOT NULL,
                    from_phone TEXT NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    provider TEXT,
                    provider_message_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS rate_counters (
                    scope TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    PRIMARY KEY (scope, phone, local_date)
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    id TEXT PRIMARY KEY,
                    to_phone TEXT NOT NULL,
                    from_phone TEXT NOT NULL,
                    body TEXT NOT NULL,
                    contact_json TEXT NOT NULL,
                    send_after_utc TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sms_history (
                    id TEXT PRIMARY KEY, phone TEXT NOT NULL, sender TEXT NOT NULL,
                    body TEXT NOT NULL, at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_sms_history_thread ON sms_history(phone, sender, at);
                CREATE INDEX IF NOT EXISTS idx_sms_inbound_thread ON inbound(from_phone, to_phone, received_at);
                CREATE INDEX IF NOT EXISTS idx_outbox_due
                    ON outbox(status, send_after_utc);
                CREATE INDEX IF NOT EXISTS idx_inbound_handoff
                    ON inbound(handoff_status, created_at);
                """
            )
            columns = {
                row["name"] for row in db.execute("PRAGMA table_info(inbound)")
            }
            if "handoff_started_at" not in columns:
                db.execute(
                    "ALTER TABLE inbound ADD COLUMN handoff_started_at TEXT"
                )
            for column in ("reply_due", "burst_event", "handoff_attempts"):
                if column not in columns:
                    db.execute(f"ALTER TABLE inbound ADD COLUMN {column} TEXT")
            history_columns = {row["name"] for row in db.execute("PRAGMA table_info(sms_history)")}
            if "direction" not in history_columns:                 # v5.7: inbound bodies are kept beside ours
                db.execute("ALTER TABLE sms_history ADD COLUMN direction TEXT NOT NULL DEFAULT 'out'")
            db.execute("CREATE INDEX IF NOT EXISTS idx_inbound_contact_created ON inbound(from_phone, created_at)")

    def suppress(
        self,
        phone: str,
        *,
        reason: str,
        source: str,
        now: datetime | None = None,
    ) -> None:
        phone = normalize_phone(phone)
        now_text = (now or utc_now()).astimezone(UTC).isoformat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                INSERT INTO dnc(phone, reason, source, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    reason=excluded.reason,
                    source=excluded.source,
                    created_at=excluded.created_at
                """,
                (phone, reason, source, now_text),
            )
            db.execute(
                """
                INSERT INTO consent(phone, sms_permitted, consent_source, updated_at)
                VALUES (?, 0, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    sms_permitted=0,
                    session_until=NULL,
                    updated_at=excluded.updated_at
                """,
                (phone, f"suppressed:{reason}", now_text),
            )
            db.execute(
                """
                UPDATE outbox SET status='cancelled', updated_at=?
                WHERE to_phone=? AND status='queued'
                """,
                (now_text, phone),
            )
            db.execute("COMMIT")

    def remove_suppression(
        self, phone: str, *, source: str, now: datetime | None = None
    ) -> None:
        del source  # retained in the audit-friendly method signature
        phone = normalize_phone(phone)
        now_text = (now or utc_now()).astimezone(UTC).isoformat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM dnc WHERE phone=?", (phone,))
            db.execute(
                """
                INSERT INTO consent(phone, sms_permitted, consent_source, updated_at)
                VALUES (?, 1, 'inbound_START', ?)
                ON CONFLICT(phone) DO UPDATE SET
                    sms_permitted=1,
                    consent_source='inbound_START',
                    updated_at=excluded.updated_at
                """,
                (phone, now_text),
            )
            db.execute("COMMIT")

    def is_suppressed(self, phone: str) -> bool:
        phone = normalize_phone(phone)
        with self._db() as db:
            row = db.execute(
                "SELECT 1 FROM dnc WHERE phone=?", (phone,)
            ).fetchone()
            if row is not None:
                return True
            from . import dnc                                   # v8.2: stored texts re-read with today's classifier + the national stop book
            reason = dnc.extra_reason(db, phone)
        if reason:
            self.suppress(phone, reason=reason, source="v82_dnc_selfheal")      # self-heal: every later reader sees the row
            return True
        return False

    def upsert_contact(
        self, contact: SMSContact, *, now: datetime | None = None
    ) -> None:
        contact = contact.normalized()
        if contact.timezone:
            try:
                ZoneInfo(contact.timezone)
            except ZoneInfoNotFoundError as exc:
                raise SMSConfigurationError(
                    f"Unknown recipient timezone: {contact.timezone!r}"
                ) from exc
        now_text = (now or utc_now()).astimezone(UTC).isoformat()
        with self._db() as db:
            db.execute(
                """
                INSERT INTO consent(
                    phone, sms_permitted, consent_source, timezone,
                    business_line, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(phone) DO UPDATE SET
                    sms_permitted=excluded.sms_permitted,
                    consent_source=excluded.consent_source,
                    timezone=excluded.timezone,
                    business_line=excluded.business_line,
                    updated_at=excluded.updated_at
                """,
                (
                    contact.phone,
                    int(contact.sms_permitted),
                    contact.consent_source,
                    contact.timezone,
                    int(contact.business_line),
                    now_text,
                ),
            )

    def program_contacts(self):
        with self._db() as db:
            return {row[0]: row[1] for row in db.execute(
                "SELECT phone,timezone FROM consent WHERE sms_permitted=1 AND consent_source<>'' "
                "AND phone NOT IN (SELECT phone FROM dnc)"
            )}

    def suppressed_phones(self):
        with self._db() as db:
            return {row[0] for row in db.execute("SELECT phone FROM dnc")}

    def sticky_number(self, phone: str) -> str:
        """v6.5: the pool number this contact texts with ("" = none yet)."""
        with self._db() as db:
            return sticky_number(db, normalize_phone(phone))

    def get_contact(self, phone: str) -> SMSContact | None:
        phone = normalize_phone(phone)
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM consent WHERE phone=?", (phone,)
            ).fetchone()
        if row is None:
            return None
        return SMSContact(
            phone=phone,
            timezone=row["timezone"],
            sms_permitted=bool(row["sms_permitted"]),
            consent_source=row["consent_source"],
            business_line=bool(row["business_line"]),
        )

    def _session_active(self, db: sqlite3.Connection, phone: str, now: datetime) -> bool:
        row = db.execute(
            "SELECT session_until FROM consent WHERE phone=?", (phone,)
        ).fetchone()
        if row is None or not row["session_until"]:
            return False
        try:
            return parse_datetime(row["session_until"]) > now
        except ValueError:
            return False

    def needs_opt_out_notice(self, phone: str, *, now: datetime, idempotency_key: str) -> bool:
        """True for a first program-initiated text: no live inbound conversation and nothing sent to this number before."""
        with self._db() as db:
            if self._session_active(db, phone, now):
                return False
            sent = db.execute("SELECT 1 FROM outbound WHERE to_phone=? AND idempotency_key<>? AND status='sent' LIMIT 1",
                              (phone, idempotency_key)).fetchone()
        return sent is None

    def record_inbound(
        self, message: InboundMessage, *, now: datetime | None = None, debounce: float = 0
    ) -> InboundResult:
        now = (now or utc_now()).astimezone(UTC)
        now_text = now.isoformat()
        action = classify_inbound_text(message.text)
        normalized = " ".join(unicodedata.normalize("NFKC", message.text).casefold().split())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if action in {"message", "help"}:
                recent = db.execute(
                    "SELECT text, media_json FROM inbound WHERE from_phone=? AND created_at>=? AND created_at<=?",
                    (message.from_phone, (now - timedelta(minutes=5)).isoformat(), now_text),
                )
                if any(" ".join(unicodedata.normalize("NFKC", row["text"]).casefold().split()) == normalized
                       and tuple(json.loads(row["media_json"])) == message.media_urls for row in recent):
                    db.execute("ROLLBACK")
                    return InboundResult(action, True, self.is_suppressed(message.from_phone), message)
            if message.message_id and db.execute(                       # v5.7: one Telnyx message = one inbound, whatever the event id
                    "SELECT 1 FROM inbound WHERE provider=? AND message_id=? AND event_id<>?",
                    (message.provider, message.message_id, message.event_id)).fetchone():
                db.execute("ROLLBACK")
                return InboundResult(action, True, self.is_suppressed(message.from_phone), message)
            cursor = db.execute(
                """
                INSERT OR IGNORE INTO inbound(
                    provider, event_id, message_id, from_phone, to_phone,
                    text, received_at, media_json, handoff_status, created_at, reply_due
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    message.provider,
                    message.event_id,
                    message.message_id,
                    message.from_phone,
                    message.to_phone,
                    message.text,
                    message.received_at.astimezone(UTC).isoformat(),
                    json.dumps(list(message.media_urls)),
                    now_text,
                    (now + timedelta(seconds=debounce)).isoformat() if action in {"message", "help"} else None,
                ),
            )
            duplicate = cursor.rowcount == 0
            if duplicate:
                db.execute("COMMIT")
                return InboundResult(action, True, self.is_suppressed(message.from_phone), message)
            db.execute("INSERT OR IGNORE INTO sms_history(id, phone, sender, body, at, direction) VALUES (?,?,?,?,?,'in')",
                       ("in-" + message.event_id, message.from_phone, message.to_phone, message.text,
                        message.received_at.astimezone(UTC).isoformat()))      # v5.7: every inbound body, beside our replies
            from engine import conversation
            conversation.sms_event(message.from_phone, message.text, direction="in", now=message.received_at,
                                   message_id=message.message_id or message.event_id)

            if action == "stop":
                db.execute(
                    """
                    INSERT INTO dnc(phone, reason, source, created_at)
                    VALUES (?, 'recipient_opt_out', ?, ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        reason='recipient_opt_out',
                        source=excluded.source,
                        created_at=excluded.created_at
                    """,
                    (message.from_phone, message.provider, now_text),
                )
                db.execute(
                    """
                    INSERT INTO consent(phone, sms_permitted, consent_source, updated_at)
                    VALUES (?, 0, 'inbound_STOP', ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        sms_permitted=0,
                        consent_source='inbound_STOP',
                        session_until=NULL,
                        updated_at=excluded.updated_at
                    """,
                    (message.from_phone, now_text),
                )
                db.execute(
                    """
                    UPDATE outbox SET status='cancelled', updated_at=?
                    WHERE to_phone=? AND status='queued'
                    """,
                    (now_text, message.from_phone),
                )
            elif action == "start" and os.getenv("SMS_TRANSPORT_MODE") != "a2p_live":
                db.execute("DELETE FROM dnc WHERE phone=?", (message.from_phone,))
                db.execute(
                    """
                    INSERT INTO consent(phone, sms_permitted, consent_source, updated_at)
                    VALUES (?, 1, 'inbound_START', ?)
                    ON CONFLICT(phone) DO UPDATE SET
                        sms_permitted=1,
                        consent_source='inbound_START',
                        updated_at=excluded.updated_at
                    """,
                    (message.from_phone, now_text),
                )
            else:
                buy_opt = bool(
                    globals().get("BUYER_OPTIN_V78", True)
                    and re.search(
                        r"(?i)\b(?:just\s+(?:send|text|show)\s+(?:me\s+|us\s+)?(?:all\s+)?deals|"
                        r"send\s+(?:me|us)\s+(?:all|any|more|your)?\s*(?:deals|properties|listings)|"
                        r"add\s+(?:me|us)\s+to\s+(?:your\s+)?(?:buyer'?s?\s+)?list|yes\b)\b",
                        str(message.text or ""),
                    )
                )
                session_until = (now + timedelta(hours=24)).isoformat()
                if buy_opt:
                    db.execute(
                        """
                        INSERT INTO consent(
                            phone, sms_permitted, consent_source,
                            session_until, updated_at
                        ) VALUES (?, 1, 'inbound_buyer_request', ?, ?)
                        ON CONFLICT(phone) DO UPDATE SET
                            sms_permitted=1,
                            consent_source=CASE
                                WHEN consent.sms_permitted=0 OR consent.consent_source IN ('', 'inbound_session', 'inbound_STOP') THEN 'inbound_buyer_request'
                                ELSE consent.consent_source
                            END,
                            session_until=excluded.session_until,
                            updated_at=excluded.updated_at
                        """,
                        (message.from_phone, session_until, now_text),
                    )
                else:
                    db.execute(
                        """
                        INSERT INTO consent(
                            phone, sms_permitted, consent_source,
                            session_until, updated_at
                        ) VALUES (?, 0, 'inbound_session', ?, ?)
                        ON CONFLICT(phone) DO UPDATE SET
                            session_until=excluded.session_until,
                            updated_at=excluded.updated_at
                        """,
                        (message.from_phone, session_until, now_text),
                    )
            db.execute("COMMIT")
        return InboundResult(
            action=action,
            duplicate=False,
            suppressed=action == "stop" or self.is_suppressed(message.from_phone),
            message=message,
        )

    def begin_handoff(
        self,
        provider: str,
        event_id: str,
        *,
        now: datetime | None = None,
        stale_after: timedelta = timedelta(minutes=10),
    ) -> bool:
        """Claim one handoff so webhook and retry workers cannot run it twice."""

        now = (now or utc_now()).astimezone(UTC)
        now_text = now.isoformat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """
                SELECT handoff_status, handoff_started_at
                FROM inbound WHERE provider=? AND event_id=?
                """,
                (provider, event_id),
            ).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                return False
            status = row["handoff_status"]
            stale = False
            if status == "processing":
                try:
                    stale = parse_datetime(row["handoff_started_at"]) <= (
                        now - stale_after
                    )
                except (TypeError, ValueError):
                    stale = True
            if status not in {"pending", "failed", "processing"} or (
                status == "processing" and not stale
            ):
                db.execute("ROLLBACK")
                return False
            db.execute(
                """
                UPDATE inbound
                SET handoff_status='processing',
                    handoff_started_at=?,
                    handoff_error=NULL,
                    handoff_attempts=COALESCE(CAST(handoff_attempts AS INTEGER), 0) + 1
                WHERE provider=? AND event_id=?
                """,
                (now_text, provider, event_id),
            )
            db.execute("COMMIT")
            return True

    def claim_burst(self, message: InboundMessage, now: datetime) -> InboundMessage | None:
        """Atomically freeze one reply window on a Telnyx conversation."""
        stamp = now.astimezone(UTC).isoformat()
        stale = (now - timedelta(minutes=10)).astimezone(UTC).isoformat()
        scope = (message.provider, message.from_phone, message.to_phone)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT handoff_status FROM inbound WHERE provider=? AND event_id=?",
                                 (message.provider, message.event_id)).fetchone()
            if not current or current["handoff_status"] in {"complete", "coalesced"}:
                return None
            lead = db.execute(
                """SELECT * FROM inbound WHERE provider=? AND from_phone=? AND to_phone=?
                   AND (reply_due IS NOT NULL OR event_id=?)
                   AND handoff_status IN ('pending', 'failed', 'processing')
                   ORDER BY created_at, rowid LIMIT 1""", (*scope, message.event_id),
            ).fetchone()
            if (not lead or (lead["reply_due"] or lead["created_at"]) > stamp
                    or lead["handoff_status"] == "processing" and (lead["handoff_started_at"] or "") > stale):
                return None
            key = lead["event_id"]
            if lead["burst_event"] is None:
                db.execute(
                    """UPDATE inbound SET burst_event=?, handoff_status='coalesced'
                       WHERE provider=? AND from_phone=? AND to_phone=? AND handoff_status='pending'
                       AND reply_due IS NOT NULL AND created_at<=? AND event_id<>?""",
                    (key, *scope, lead["reply_due"] or lead["created_at"], key),
                )
            db.execute(
                """UPDATE inbound SET burst_event=event_id, handoff_status='processing',
                   handoff_started_at=?, handoff_error=NULL,
                   handoff_attempts=COALESCE(CAST(handoff_attempts AS INTEGER), 0) + 1 WHERE provider=? AND event_id=?""",
                (stamp, message.provider, key),
            )
            rows = db.execute(
                "SELECT * FROM inbound WHERE provider=? AND burst_event=? ORDER BY received_at, created_at, rowid",
                (message.provider, key),
            ).fetchall()
            db.execute("COMMIT")
        return InboundMessage(
            message.provider, key, lead["message_id"], message.from_phone, message.to_phone,
            "\n".join(row["text"] for row in rows if row["text"]),
            parse_datetime(rows[-1]["received_at"]),
            tuple(dict.fromkeys(url for row in rows for url in json.loads(row["media_json"]))),
        )

    def stuck_threads(self, now: datetime, *, min_age: timedelta = timedelta(minutes=15),
                      max_age: timedelta = timedelta(hours=23)) -> list[dict[str, Any]]:
        """v6.2c-4: the latest inbound text per conversation whose handoff finished (complete) with no text of ours to that number after it,
        received between max_age and min_age ago, from a number not on the stop list. The worker re-opens each once."""
        now = now.astimezone(UTC)
        with self._db() as db:
            rows = db.execute(
                """SELECT i.* FROM inbound i
                   WHERE i.handoff_status='complete' AND i.received_at<=? AND i.received_at>=?
                     AND NOT EXISTS (SELECT 1 FROM inbound j WHERE j.provider=i.provider AND j.from_phone=i.from_phone
                                     AND j.to_phone=i.to_phone AND j.received_at>i.received_at)
                     AND NOT EXISTS (SELECT 1 FROM sms_history h JOIN outbound o ON o.idempotency_key=h.id
                                     WHERE h.phone=i.from_phone AND h.at>i.received_at
                                     AND o.status IN ('sent','sending','unknown','queued','accepted','delivered'))
                   ORDER BY i.received_at""",
                ((now - min_age).isoformat(), (now - max_age).isoformat()),
            ).fetchall()
        from engine import text_rules                                  # v7.3: a tapback / emoji-only text is never "stuck" (nothing to answer); v8.0: non-RE spam too
        return [
            dict(r) for r in rows
            if not self.is_suppressed(r["from_phone"])
            and not text_rules.is_reaction(r["text"] or "")
            and not text_rules.is_non_re_spam(r["text"] or "")
            and not text_rules.polite_pass(r["text"] or "")                 # v8.1: a polite pass has nothing to answer
            and not text_rules.checkback_ack(r["text"] or "", self._last_out_body(r["from_phone"], r["received_at"]))  # v8.2.5
        ]

    def _last_out_body(self, phone: str, before: Any) -> str:
        """The body of our last text to this phone before `before` (v8.2.5: a yes to our check-back ask is not stuck)."""
        try:
            with self._db() as db:
                row = db.execute("SELECT body FROM sms_history WHERE phone=? AND COALESCE(direction,'out')='out' AND at<=? "
                                 "ORDER BY at DESC LIMIT 1", (phone, str(before))).fetchone()
        except sqlite3.Error:
            return ""
        return str(row["body"] or "") if row else ""

    def reopen_handoff(self, provider: str, event_id: str) -> bool:
        with self._db() as db:
            cur = db.execute(f"UPDATE inbound SET handoff_status='pending', handoff_error='redraft', handoff_attempts='{MAX_HANDOFF_ATTEMPTS - 1}' "
                             "WHERE provider=? AND event_id=? AND handoff_status='complete'", (provider, event_id))
            return bool(cur.rowcount)

    def mark_handoff(self, provider: str, event_id: str, *, error: str | None) -> None:
        with self._db() as db:
            db.execute(
                """
                UPDATE inbound
                SET handoff_status=?, handoff_error=?
                WHERE provider=? AND event_id=?
                """,
                ("failed" if error else "complete", error, provider, event_id),
            )

    def inbound_message(self, event_id, *, provider="telnyx"):
        with self._db() as db:
            row = db.execute("SELECT * FROM inbound WHERE provider=? AND event_id=?", (provider, event_id)).fetchone()
        if row:
            return InboundMessage(provider, event_id, row["message_id"], row["from_phone"], row["to_phone"],
                                  row["text"], parse_datetime(row["received_at"]), tuple(json.loads(row["media_json"])))

    def sent_body(self, key):
        with self._db() as db:
            row = db.execute(
                "SELECT h.body FROM sms_history h JOIN outbound o ON o.idempotency_key=h.id "
                "WHERE h.id=? AND o.status='sent'", (key,),
            ).fetchone()
        return row["body"] if row else None

    def history(self, phone, sender, *, through, outbound_through=None):
        with self._db() as db:
            rows = db.execute(
                """SELECT 'in' direction, text body, received_at at FROM inbound
                   WHERE from_phone=? AND to_phone=? AND received_at<=?
                   UNION ALL
                   SELECT 'out', h.body, h.at FROM sms_history h JOIN outbound o ON o.idempotency_key=h.id
                   WHERE h.phone=? AND h.sender=? AND h.at<=? AND o.status IN ('sent','sending','unknown')
                   ORDER BY at""",
                (phone, sender, through.astimezone(UTC).isoformat(),
                 phone, sender, (outbound_through or through).astimezone(UTC).isoformat()),
            )
            return [dict(row) for row in rows]

    def reserve_outbound(
        self,
        *,
        idempotency_key: str,
        contact: SMSContact,
        from_number: str,
        body: str,
        now: datetime,
        config: SMSGatewayConfig,
        reply_to: InboundMessage | None = None,
        program: bool = False,
    ) -> str:
        contact = contact.normalized()
        from_number = normalize_phone(from_number)
        body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """
                SELECT status, provider, provider_message_id,
                       to_phone, from_phone, body_sha256
                FROM outbound WHERE idempotency_key=?
                """,
                (idempotency_key,),
            ).fetchone()
            if existing:
                db.execute("ROLLBACK")
                if (
                    existing["to_phone"] != contact.phone
                    or existing["from_phone"] != from_number
                    or existing["body_sha256"] != body_hash
                ):
                    raise SMSInFlight(
                        "Idempotency key was already used for a different message"
                    )
                if existing["status"] == "sent":
                    return "already_sent"
                raise SMSInFlight(
                    f"Idempotency key is already {existing['status']}; reconcile before retry"
                )

            suppressed = db.execute(
                "SELECT 1 FROM dnc WHERE phone=?", (contact.phone,)
            ).fetchone()
            if suppressed:
                db.execute("ROLLBACK")
                raise SMSSuppressed(f"{contact.phone} is on the global DNC ledger")
            from engine import human_copy
            if greet := human_copy.greeting_problem(body):                 # v6.2 step 3b: never "Hi my buying partner,"
                db.execute("ROLLBACK")
                raise SMSPermissionError(greet)
            from engine import walkthrough_policy
            if live := walkthrough_policy.problems(body, phone=contact.phone, now=now):   # v6.2c-2 live / FaceTime; v6.8 booked claims
                db.execute("ROLLBACK")
                raise SMSPermissionError(live[0])
            if DUPLICATE_GUARD and (why := repeat_problem(
                    db, contact.phone, body, now,
                    allow_24h_buyer=_convo_kind(idempotency_key, reply_to) == "buyer_hunt_pitch")):       # v6.2 step 3a; v7.6 active-deal buyers exempt from 24h cold hold
                db.execute("ROLLBACK")
                raise SMSDuplicate(why)
            if why := sticky_problem(db, contact.phone, from_number):   # v6.5: a contact never gets texts from two of our numbers
                db.execute("ROLLBACK")
                raise SMSPermissionError(why)
            from engine import conversation                            # v6.6: the person's whole history, every channel and mailbox
            if convo := conversation.refused(conversation.may_send(contact.phone, "sms", _convo_kind(idempotency_key, reply_to), body, now=now)):
                db.execute("ROLLBACK")
                raise SMSDuplicate(convo)

            consent = db.execute(
                "SELECT * FROM consent WHERE phone=?", (contact.phone,)
            ).fetchone()
            from engine.deal_controls import sms_permission
            session_active = self._session_active(db, contact.phone, now)
            if not sms_permission(consent, program=program, reply=reply_to is not None, active=session_active):
                db.execute("ROLLBACK")
                raise SMSPermissionError(
                    "No express SMS permission or active inbound-session window"
                )

            if reply_to is not None:
                inbound = db.execute(
                    "SELECT from_phone,to_phone,text,received_at FROM inbound WHERE provider=? AND event_id=?",
                    (reply_to.provider, reply_to.event_id),
                ).fetchone()
                if (not inbound or inbound["from_phone"] != contact.phone or inbound["to_phone"] != from_number
                        or not session_active or now - parse_datetime(inbound["received_at"]) >= timedelta(hours=24)
                        or classify_inbound_text(inbound["text"]) not in {"message", "help"}):
                    raise SMSPermissionError("No corresponding live SMS conversation")
                self._write_reservation(db, idempotency_key, contact.phone, from_number, body_hash, body, now)
                db.execute("COMMIT")
                return "reserved"

            # The verified CRM/consent record is authoritative if present;
            # a caller cannot shorten quiet hours by passing another zone.
            zone_name = (
                consent["timezone"]
                if consent and consent["timezone"]
                else contact.timezone
            )
            if not zone_name:
                db.execute("ROLLBACK")
                raise SMSConfigurationError(
                    "Recipient IANA timezone is required for quiet-hours enforcement"
                )
            try:
                _, recipient_local_date, allowed_now = _next_allowed_local(
                    now,
                    zone_name,
                    start_hour=config.quiet_start_hour,
                    end_hour=max(config.quiet_end_hour, 21) if program else config.quiet_end_hour,
                )
            except SMSConfigurationError:
                db.execute("ROLLBACK")
                raise
            if not allowed_now:
                retry_after, _, _ = _next_allowed_local(
                    now,
                    zone_name,
                    start_hour=config.quiet_start_hour,
                    end_hour=config.quiet_end_hour,
                )
                db.execute("ROLLBACK")
                raise QuietHoursError(retry_after)

            recipient_count = db.execute(
                """
                SELECT count FROM rate_counters
                WHERE scope='recipient' AND phone=? AND local_date=?
                """,
                (contact.phone, recipient_local_date),
            ).fetchone()
            if recipient_count and recipient_count["count"] >= config.recipient_daily_cap:
                retry_local = datetime.combine(
                    now.astimezone(ZoneInfo(zone_name)).date() + timedelta(days=1),
                    time(config.quiet_start_hour, 0),
                    tzinfo=ZoneInfo(zone_name),
                )
                db.execute("ROLLBACK")
                raise SMSRateLimitError("recipient", retry_local.astimezone(UTC))

            sender_local_date = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
            sender_count = db.execute(
                """
                SELECT count FROM rate_counters
                WHERE scope='sender' AND phone=? AND local_date=?
                """,
                (from_number, sender_local_date),
            ).fetchone()
            if sender_count and sender_count["count"] >= config.sender_daily_cap:
                retry_local = datetime.combine(
                    now.astimezone(ZoneInfo("America/New_York")).date()
                    + timedelta(days=1),
                    time(config.quiet_start_hour, 0),
                    tzinfo=ZoneInfo("America/New_York"),
                )
                db.execute("ROLLBACK")
                raise SMSRateLimitError("sender", retry_local.astimezone(UTC))

            self._write_reservation(db, idempotency_key, contact.phone, from_number, body_hash, body, now)
            for scope, phone, local_date in (
                ("recipient", contact.phone, recipient_local_date),
                ("sender", from_number, sender_local_date),
            ):
                db.execute(
                    """
                    INSERT INTO rate_counters(scope, phone, local_date, count)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT(scope, phone, local_date) DO UPDATE SET
                        count=count+1
                    """,
                    (scope, phone, local_date),
                )
            db.execute("COMMIT")
            return "reserved"

    @staticmethod
    def _write_reservation(db, key, phone, sender, digest, body, now):
        at = now.isoformat()
        db.execute(
            """INSERT INTO outbound (idempotency_key,to_phone,from_phone,body_sha256,status,created_at,updated_at)
               VALUES (?,?,?,?,'reserved',?,?)""",
            (key, phone, sender, digest, at, at),
        )
        db.execute("INSERT INTO sms_history(id, phone, sender, body, at, direction) VALUES (?,?,?,?,?,'out')", (key, phone, sender, body, at))

    def mark_outbound(
        self,
        idempotency_key: str,
        *,
        status: str,
        provider: str | None = None,
        provider_message_id: str | None = None,
        error: str | None = None,
        now: datetime | None = None,
    ) -> None:
        with self._db() as db:
            db.execute(
                """
                UPDATE outbound SET
                    status=?, provider=?, provider_message_id=?,
                    error=?, updated_at=?
                WHERE idempotency_key=?
                """,
                (
                    status,
                    provider,
                    provider_message_id,
                    error,
                    (now or utc_now()).astimezone(UTC).isoformat(),
                    idempotency_key,
                ),
            )

    def outbound_status(self, idempotency_key: str) -> Mapping[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM outbound WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        return None if row is None else dict(row)

    def queue_outbox(
        self,
        *,
        outbox_id: str,
        contact: SMSContact,
        from_number: str,
        body: str,
        send_after: datetime,
        now: datetime,
        last_error: str = "",
    ) -> None:
        if os.environ.get("OUTREACH_OPERATOR_CONFIG"):
            raise SMSPermissionError("managed SMS must enter the screened application queue")
        contact = contact.normalized()
        with self._db() as db:
            db.execute(
                """
                INSERT INTO outbox(
                    id, to_phone, from_phone, body, contact_json,
                    send_after_utc, status, attempts, last_error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    send_after_utc=excluded.send_after_utc,
                    status='queued',
                    last_error=excluded.last_error,
                    updated_at=excluded.updated_at
                """,
                (
                    outbox_id,
                    contact.phone,
                    normalize_phone(from_number),
                    body,
                    json.dumps(
                        {
                            "phone": contact.phone,
                            "timezone": contact.timezone,
                            "sms_permitted": contact.sms_permitted,
                            "consent_source": contact.consent_source,
                            "business_line": contact.business_line,
                        }
                    ),
                    send_after.astimezone(UTC).isoformat(),
                    last_error,
                    now.astimezone(UTC).isoformat(),
                    now.astimezone(UTC).isoformat(),
                ),
            )

    def due_outbox(self, now: datetime, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                """
                SELECT * FROM outbox
                WHERE status='queued' AND send_after_utc<=?
                ORDER BY send_after_utc, created_at
                LIMIT ?
                """,
                (now.astimezone(UTC).isoformat(), limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_outbox(
        self,
        outbox_id: str,
        *,
        status: str,
        attempts: int,
        last_error: str = "",
        now: datetime | None = None,
    ) -> None:
        with self._db() as db:
            db.execute(
                """
                UPDATE outbox SET status=?, attempts=?, last_error=?, updated_at=?
                WHERE id=?
                """,
                (
                    status,
                    attempts,
                    last_error,
                    (now or utc_now()).astimezone(UTC).isoformat(),
                    outbox_id,
                ),
            )

    def pending_handoffs(
        self,
        *,
        limit: int = 100,
        now: datetime | None = None,
        stale_after: timedelta = timedelta(minutes=10),
    ) -> list[dict[str, Any]]:
        now = (now or utc_now()).astimezone(UTC)
        stale_before = (now - stale_after).isoformat()
        with self._db() as db:
            rows = db.execute(
                """
                SELECT * FROM inbound
                WHERE (handoff_status IN ('pending', 'failed')
                   OR (
                       handoff_status='processing'
                       AND (
                           handoff_started_at IS NULL
                           OR handoff_started_at<=?
                       )
                   ))
                   AND COALESCE(CAST(handoff_attempts AS INTEGER), 0) < ?
                ORDER BY created_at
                LIMIT ?
                """,
                (stale_before, MAX_HANDOFF_ATTEMPTS, limit),
            ).fetchall()
        return [dict(row) for row in rows]


def redraft_stuck(ledger: Any, now: datetime, *, state_path: Path | None = None, min_age: timedelta | None = None) -> int:
    """v6.2c-4: re-open (once per event) every finished inbound text that got no answer, so the next handoff retry drafts it again with
    the template fallback (engine.sms_negotiator: a stuck draft now sends a template text). STOP and binding-contract texts are left
    alone. -> rows re-opened."""
    from engine import deal_ledger, desk_state, text_rules
    path = state_path or Path(desk_state.directory()) / "sms_redraft.json"
    done = desk_state.read(path, {})
    if not isinstance(done, dict):
        done = {}
    reopened = 0
    from engine import sms_approval
    waiting = sms_approval.pending_phones(Path(ledger.path).parent if getattr(ledger, "path", None) else None)
    for row in (ledger.stuck_threads(now) if min_age is None else ledger.stuck_threads(now, min_age=min_age)):
        key = f"{row['provider']}:{row['event_id']}"
        if row["from_phone"] in waiting:                       # v8.2.14: answered, waiting for the operator's approval
            continue
        if (key in done or classify_inbound_text(row["text"]) in {"stop", "start"} or deal_ledger.binding_request(row["text"] or "")
                or text_rules.is_reaction(row["text"] or "") or text_rules.is_non_re_spam(row["text"] or "")
                or text_rules.polite_pass(row["text"] or "")):
            continue
        if ledger.reopen_handoff(row["provider"], row["event_id"]):
            reopened += 1
        done[key] = now.isoformat()
    if reopened or done:
        cutoff = (now - timedelta(days=3)).isoformat()
        with desk_state.edit(path, {}) as doc:
            doc.update(done)
            for k in [k for k, v in doc.items() if str(v) < cutoff]:
                doc.pop(k, None)
    return reopened


def _is_live_sms_session(ledger, phone: str, received_at: datetime, *, window_minutes: int = 15) -> bool:
    """True when the counterparty texted back within `window_minutes` of our last outbound SMS on that number."""
    with ledger._db() as db:
        row = db.execute(
            "SELECT at FROM sms_history WHERE phone=? AND COALESCE(direction,'out')='out' AND at<=? ORDER BY at DESC LIMIT 1",
            (phone, received_at.astimezone(UTC).isoformat()),
        ).fetchone()
    if not row or not row["at"]:
        return False
    try:
        last_out = parse_datetime(str(row["at"]))
    except Exception:  # noqa: BLE001
        return False
    delta = (received_at.astimezone(UTC) - last_out.astimezone(UTC)).total_seconds()
    return 0 <= delta <= window_minutes * 60


def _reply_delay(*, live_session: bool = False):
    min_key = "SMS_LIVE_DEBOUNCE_MIN_SEC" if live_session else "SMS_REPLY_DEBOUNCE_MIN_SEC"
    max_key = "SMS_LIVE_DEBOUNCE_MAX_SEC" if live_session else "SMS_REPLY_DEBOUNCE_MAX_SEC"
    default_min, default_max = ("60", "75") if live_session else ("90", "100")
    try:
        low = float(os.getenv(min_key, os.getenv("SMS_REPLY_DEBOUNCE_MIN_SEC", default_min)))
        high = float(os.getenv(max_key, os.getenv("SMS_REPLY_DEBOUNCE_MAX_SEC", default_max)))
    except ValueError:
        low, high = float(default_min), float(default_max)
    if not (math.isfinite(low) and math.isfinite(high)):
        low, high = float(default_min), float(default_max)
    low = max(0, low)
    return random.uniform(low, max(low, high))


class SMSGateway:
    def __init__(
        self,
        config: SMSGatewayConfig,
        *,
        primary: SMSProvider | None = None,
        fallback: SMSProvider | None = None,
        clock: Any = utc_now,
        reply_delay: Any = None,
        reply_sleep: Any = asyncio.sleep,
    ) -> None:
        self.reply_delay = reply_delay if reply_delay is not None else _reply_delay
        self.reply_sleep = reply_sleep
        self.config = config
        self.ledger = ComplianceLedger(
            Path(config.state_dir) / "sms_compliance.db"
        )
        self.primary = primary
        self.fallback = fallback
        self.clock = clock

    @classmethod
    def from_env(cls) -> SMSGateway:
        config = SMSGatewayConfig.from_env()
        primary = (
            TelnyxProvider(
                api_key=config.telnyx_api_key,
                messaging_profile_id=config.telnyx_messaging_profile_id,
                webhook_url=config.telnyx_webhook_url,
            )
            if config.telnyx_api_key
            else None
        )
        fallback = (
            TwilioProvider(
                account_sid=config.twilio_account_sid,
                auth_token=config.twilio_auth_token,
                messaging_service_sid=config.twilio_messaging_service_sid,
            )
            if config.twilio_account_sid and config.twilio_auth_token
            else None
        )
        return cls(config, primary=primary, fallback=fallback)

    def send_sms(
        self,
        contact: SMSContact | str | None = None,
        body: str = "",
        from_number: str | None = None,
        idempotency_key: str | None = None,
        now: datetime | None = None,
        queue_if_unavailable: bool = True,
        *,
        to: str | None = None,
        timezone_name: str | None = None,
        reply_to: InboundMessage | None = None,
        program: bool = False,
        deal: dict[str, Any] | None = None,
    ) -> SendResult:
        """Send through the compliance path.

        Preferred production form: ``send_sms(contact=..., body=...)``.
        Convenience forms for the negotiator: ``send_sms(to=..., body=...)``
        or ``send_sms("+15551234567", "body")``.  The consent/timezone record
        still has to exist; the convenience form never invents permission.
        """

        now = (now or self.clock()).astimezone(UTC)
        if isinstance(contact, str):
            to = contact
            contact = None
        if contact is None:
            if not to:
                raise SMSConfigurationError("A contact or destination number is required")
            contact = self.ledger.get_contact(to)
            if contact is None:
                contact = SMSContact(phone=to, timezone=timezone_name or "")
            elif timezone_name and not contact.timezone:
                contact = SMSContact(
                    phone=contact.phone,
                    timezone=timezone_name,
                    sms_permitted=contact.sms_permitted,
                    consent_source=contact.consent_source,
                    business_line=contact.business_line,
                )
        contact = contact.normalized()
        sticky = "" if from_number else (STICKY_SENDER and self.ledger.sticky_number(contact.phone)) or ""
        if sticky and not assigned_ok(self.config.state_dir, sticky):     # v6.5: never switch numbers silently, never an unassigned one
            raise SMSPermissionError(f"sticky sender ...{sticky[-4:]} is no longer on the campaign; the text is held")
        sender_raw = from_number or sticky or self.config.default_from_number
        if not sender_raw:
            raise SMSConfigurationError("A from_number or SMS_FROM_NUMBER is required")
        sender = normalize_phone(sender_raw)
        body = body.strip()
        if not body:
            raise SMSConfigurationError("SMS body cannot be empty")
        key = idempotency_key or f"sms-{uuid4().hex}"
        if os.environ.get("OUTREACH_OPERATOR_CONFIG"):
            from outreach.dispatch import verify_claim
            verify_claim(contact.phone, sender, key)
            queue_if_unavailable = False
        if not campaign_open(self.config.state_dir):
            # 10DLC gate: the carriers have not provisioned the campaign yet. Keep the text; scripts/telnyx_campaign_check.py
            # links the number and flushes the outbox once they do.
            if not queue_if_unavailable:
                raise QuietHoursError(now + timedelta(minutes=30))
            self.ledger.queue_outbox(outbox_id=key, contact=contact, from_number=sender, body=body,
                                     send_after=now + timedelta(minutes=10), now=now, last_error="10DLC campaign pending")
            return SendResult(status="queued", idempotency_key=key, send_after=now + timedelta(minutes=10), detail="10DLC campaign pending")
        # v5.9: a body queued before the change loses the carrier STOP line here; inbound STOP is still honored.
        body = strip_opt_out(body)
        from engine.human_copy import sanitize_greeting           # v6.0 item 11: never "Hi <<<,"
        body = sanitize_greeting(body)
        if (
            reply_to is None
            and APPEND_OPT_OUT
            and OPT_OUT_TEXT not in body
            and self.ledger.needs_opt_out_notice(contact.phone, now=now, idempotency_key=key)
        ):
            body = f"{body} {OPT_OUT_TEXT}"
        if len(body) > 1600:
            raise SMSConfigurationError("SMS body exceeds 1600 characters")
        from engine import sms_handoff                             # v8.1.1: a texter who asked for a person gets only the operator's texts
        if sms_handoff.ENABLED and not sms_handoff.operator_key(key) and sms_handoff.halted(contact.phone):
            raise SMSHumanHandoff("human handoff: automated texts to this number are halted")
        from engine import outbound_authorization, send_lockdown, sms_approval   # v8.3.2: one final gate
        manual = bool(send_lockdown.operator_active() or sms_approval.operator_key(key))
        decision = outbound_authorization.authorize_sms(
            contact.phone, key=key, body=body, deal=deal,
            purpose="notice" if manual else "automatic_reply", operator=manual,
            state_dir=self.config.state_dir)
        if not decision.allowed:
            if decision.code == "suppressed":
                raise SMSSuppressed(decision.reason)
            if decision.code == "unverified_copy":
                raise SMSUnverifiedCopy(decision.reason)
            raise SMSSellerLocked(decision.reason)
        if sms_approval.held(key):
            draft = sms_approval.record(contact.phone, body, key, from_number=sender, reply_to=reply_to,
                                        state_dir=self.config.state_dir, now=now)
            raise SMSApprovalHeld(draft)
        from engine import number_screen                           # v8.1.1: no text reaches Telnyx for a number it would refuse (40021)
        if number_screen.SCREEN and (why := number_screen.check(self, contact.phone, now, reply=reply_to is not None)):
            raise SMSNonMobile(why)

        def require_provider_authorization() -> None:
            """Re-decide immediately before a provider call, including STOP written while another attempt was running."""
            if os.environ.get("OUTREACH_OPERATOR_CONFIG"):
                from outreach.dispatch import verify_claim
                verify_claim(contact.phone, sender, key)
            try:
                if self.ledger.is_suppressed(contact.phone):
                    raise SMSSuppressed("Recipient is on the global DNC ledger")
                final = outbound_authorization.authorize_sms(
                    contact.phone, key=key, body=body, deal=deal,
                    purpose="notice" if manual else "automatic_reply", operator=manual,
                    state_dir=self.config.state_dir)
                if not final.allowed:
                    if final.code == "suppressed":
                        raise SMSSuppressed(final.reason)
                    if final.code == "unverified_copy":
                        raise SMSUnverifiedCopy(final.reason)
                    raise SMSSellerLocked(final.reason)
            except (SMSSuppressed, SMSUnverifiedCopy, SMSSellerLocked) as exc:
                self.ledger.mark_outbound(key, status="failed", error=str(exc), now=now)
                raise

        try:
            reservation = self.ledger.reserve_outbound(
                idempotency_key=key,
                contact=contact,
                from_number=sender,
                body=body,
                now=now,
                config=self.config,
                reply_to=reply_to,
                program=program,
            )
        except (QuietHoursError, SMSRateLimitError) as exc:
            if not queue_if_unavailable:
                raise
            self.ledger.queue_outbox(
                outbox_id=key,
                contact=contact,
                from_number=sender,
                body=body,
                send_after=exc.retry_after,
                now=now,
                last_error=str(exc),
            )
            return SendResult(
                status="queued",
                idempotency_key=key,
                send_after=exc.retry_after,
                detail=str(exc),
            )
        if reservation == "already_sent":
            row = self.ledger.outbound_status(key)
            return SendResult(
                status="sent",
                idempotency_key=key,
                provider=row.get("provider") if row else None,
                message_id=row.get("provider_message_id") if row else None,
                detail="idempotent replay of an already-sent message",
            )

        if self.primary is None and self.fallback is None:
            self.ledger.mark_outbound(
                key, status="failed", error="No SMS provider configured", now=now
            )
            raise SMSConfigurationError("No SMS provider configured")

        if self.ledger.is_suppressed(contact.phone):
            self.ledger.mark_outbound(key, status="failed", error="Recipient suppressed", now=now)
            raise SMSSuppressed("Recipient is on the global DNC ledger")
        try:
            if self.primary is not None:
                require_provider_authorization()
                result = self.primary.send_sms(
                    to=contact.phone,
                    from_number=sender,
                    body=body,
                    idempotency_key=key,
                )
            else:
                assert self.fallback is not None
                require_provider_authorization()
                result = self.fallback.send_sms(
                    to=contact.phone,
                    from_number=sender,
                    body=body,
                    idempotency_key=key,
                )
        except ProviderError as primary_error:
            if primary_error.accepted is None:
                self.ledger.mark_outbound(
                    key,
                    status="unknown",
                    provider=primary_error.provider,
                    error=primary_error.detail,
                    now=now,
                )
                return SendResult(
                    status="unknown",
                    idempotency_key=key,
                    provider=primary_error.provider,
                    detail="Provider outcome unknown; reconcile before any retry",
                )
            if reply_to is not None or program or self.fallback is None or self.primary is None:
                self.ledger.mark_outbound(
                    key,
                    status="failed",
                    provider=primary_error.provider,
                    error=primary_error.detail,
                    now=now,
                )
                raise
            try:
                require_provider_authorization()
                result = self.fallback.send_sms(
                    to=contact.phone,
                    from_number=sender,
                    body=body,
                    idempotency_key=key,
                )
            except ProviderError as fallback_error:
                status = "unknown" if fallback_error.accepted is None else "failed"
                self.ledger.mark_outbound(
                    key,
                    status=status,
                    provider=fallback_error.provider,
                    error=fallback_error.detail,
                    now=now,
                )
                if fallback_error.accepted is None:
                    return SendResult(
                        status="unknown",
                        idempotency_key=key,
                        provider=fallback_error.provider,
                        detail="Fallback outcome unknown; reconcile before any retry",
                    )
                raise

        self.ledger.mark_outbound(
            key,
            status="sent",
            provider=result.provider,
            provider_message_id=result.message_id,
            now=now,
        )
        from engine import conversation
        conversation.sms_event(contact.phone, body, direction="out", now=now, message_id=result.message_id or key,
                               kind=_convo_kind(key, reply_to))
        return SendResult(
            status="sent",
            idempotency_key=key,
            provider=result.provider,
            message_id=result.message_id,
            detail=result.status,
        )

    def send_text(
        self,
        to: str,
        body: str,
        *,
        timezone_name: str | None = None,
        from_number: str | None = None,
        idempotency_key: str | None = None,
        now: datetime | None = None,
        queue_if_unavailable: bool = True,
    ) -> SendResult:
        return self.send_sms(
            to=to,
            body=body,
            timezone_name=timezone_name,
            from_number=from_number,
            idempotency_key=idempotency_key,
            now=now,
            queue_if_unavailable=queue_if_unavailable,
        )

    def send(
        self,
        to: str,
        body: str,
        **kwargs: Any,
    ) -> SendResult:
        return self.send_text(to, body, **kwargs)

    def process_due_outbox(
        self, *, now: datetime | None = None, limit: int = 100
    ) -> list[SendResult]:
        now = (now or self.clock()).astimezone(UTC)
        results: list[SendResult] = []
        for row in self.ledger.due_outbox(now, limit=limit):
            attempts = int(row["attempts"]) + 1
            try:
                contact_data = json.loads(row["contact_json"])
                contact = SMSContact(**contact_data)
                result = self.send_sms(
                    contact=contact,
                    body=row["body"],
                    from_number=row["from_phone"],
                    idempotency_key=row["id"],
                    now=now,
                    queue_if_unavailable=False,
                )
                self.ledger.mark_outbox(
                    row["id"],
                    status="sent" if result.status == "sent" else result.status,
                    attempts=attempts,
                    now=now,
                )
                results.append(result)
            except (QuietHoursError, SMSRateLimitError) as exc:
                self.ledger.queue_outbox(
                    outbox_id=row["id"],
                    contact=SMSContact(**json.loads(row["contact_json"])),
                    from_number=row["from_phone"],
                    body=row["body"],
                    send_after=exc.retry_after,
                    now=now,
                    last_error=str(exc),
                )
                self.ledger.mark_outbox(
                    row["id"],
                    status="queued",
                    attempts=attempts,
                    last_error=str(exc),
                    now=now,
                )
            except SMSApprovalHeld as exc:                       # v8.2.14: the text is a draft for the operator now
                self.ledger.mark_outbox(
                    row["id"],
                    status="held_approval",
                    attempts=attempts,
                    last_error=str(exc),
                    now=now,
                )
            except Exception as exc:
                self.ledger.mark_outbox(
                    row["id"],
                    status="failed",
                    attempts=attempts,
                    last_error=str(exc),
                    now=now,
                )
                LOGGER.exception("SMS outbox item %s failed", row["id"])
        return results

    def receive_inbound(
        self, message: InboundMessage, *, now: datetime | None = None
    ) -> InboundResult:
        autonomous = message.provider == "telnyx" and os.getenv("SMS_TRANSPORT_MODE") == "a2p_live"
        delay = self.reply_delay() if autonomous and classify_inbound_text(message.text) in {"message", "help"} else 0
        return self.ledger.record_inbound(message, now=now or self.clock(), debounce=delay)

    async def retry_pending_handoffs(
        self,
        negotiator: NegotiatorHandoff,
        *,
        limit: int = 100,
    ) -> int:
        """Retry persisted handoffs after a worker restart.

        STOP rows are never handed to the negotiator.  The query returns only
        pending/failed rows, and each success is marked complete in SQLite.
        """

        rows = self.ledger.pending_handoffs(limit=limit, now=self.clock())
        # v5.6: STOP rows first, each on its own: no exception (a half-imported module, a locked file) on one row or on any
        # other handoff can keep a stop from being recorded. The SMS ledger already holds it from the webhook.
        rows = sorted(rows, key=lambda r: classify_inbound_text(r["text"]) != "stop")
        attempted = 0
        for row in rows:
            action = classify_inbound_text(row["text"])
            if action == "stop":
                try:
                    if isinstance(negotiator, CeoNegotiatorHandoff):
                        from engine import sms_transport
                        await asyncio.to_thread(sms_transport.suppress, row["from_phone"], parse_datetime(row["received_at"]),
                                                book=self.ledger)
                except Exception as exc:                    # noqa: BLE001 - retried next cycle; the local stop is already saved
                    LOGGER.exception("STOP handoff for event %s failed; it will retry", row["event_id"])
                    self.ledger.mark_handoff(row["provider"], row["event_id"], error=type(exc).__name__)
                    continue
                self.ledger.mark_handoff(row["provider"], row["event_id"], error=None)
                continue
            if action == "start" or self.ledger.is_suppressed(row["from_phone"]):
                self.ledger.mark_handoff(row["provider"], row["event_id"], error=None)
                continue
            message = InboundMessage(
                provider=row["provider"],
                event_id=row["event_id"],
                message_id=row["message_id"],
                from_phone=row["from_phone"],
                to_phone=row["to_phone"],
                text=row["text"],
                received_at=parse_datetime(row["received_at"]),
                media_urls=tuple(json.loads(row["media_json"])),
                raw={},
            )
            if _debounces(negotiator, message) and row["reply_due"] and parse_datetime(row["reply_due"]) > self.clock():
                continue
            attempted += 1
            await _run_handoff(self, negotiator, message, wait=False)
        return attempted


class NegotiatorHandoff(Protocol):
    async def handle_inbound(self, message: Mapping[str, Any]) -> None:
        ...


class CeoNegotiatorHandoff:
    """Route Telnyx conversations to the deal desk and retain the manual handoff."""

    def __init__(self, function_name: str = "handle_sms_inbound", *, gateway=None) -> None:
        self.function_name = function_name
        self.gateway = gateway

    async def handle_inbound(self, message: Mapping[str, Any]) -> None:
        if self.gateway and message["provider"] == "telnyx" and os.getenv("SMS_TRANSPORT_MODE") == "a2p_live":
            from engine import sms_negotiator
            await asyncio.to_thread(sms_negotiator.handle, self.gateway, message)
            return
        module = importlib.import_module("engine.ceo_negotiator")
        function = getattr(module, self.function_name, None)
        if function is None:
            raise RuntimeError(
                f"engine.ceo_negotiator.{self.function_name} is not installed"
            )
        result = function(dict(message))
        if inspect.isawaitable(result):
            await result


def _debounces(negotiator, message):
    return (isinstance(negotiator, CeoNegotiatorHandoff) and negotiator.gateway
            and message.provider == "telnyx" and os.getenv("SMS_TRANSPORT_MODE") == "a2p_live")


async def _run_handoff(
    gateway: SMSGateway,
    negotiator: NegotiatorHandoff,
    message: InboundMessage,
    *, wait: bool = True,
) -> None:
    if _debounces(negotiator, message):
        if wait:
            with gateway.ledger._db() as db:
                row = db.execute("SELECT reply_due FROM inbound WHERE provider=? AND event_id=?",
                                 (message.provider, message.event_id)).fetchone()
            if row and row["reply_due"]:
                due = parse_datetime(row["reply_due"])
                if _is_live_sms_session(gateway.ledger, message.from_phone, message.received_at):
                    capped = message.received_at + timedelta(seconds=_reply_delay(live_session=True))
                    if capped < due:
                        due = capped
                delay = (due - gateway.clock()).total_seconds()
                if delay > 0:
                    await gateway.reply_sleep(delay)
        message = gateway.ledger.claim_burst(message, gateway.clock())
        if message is None:
            return
    elif not gateway.ledger.begin_handoff(message.provider, message.event_id, now=gateway.clock()):
        return
    try:
        await negotiator.handle_inbound(message.to_dict())
    except Exception as exc:
        gateway.ledger.mark_handoff(
            message.provider, message.event_id, error=str(exc)[:1000]
        )
        LOGGER.exception(
            "Negotiator handoff failed for %s event %s",
            message.provider,
            message.event_id,
        )
    else:
        gateway.ledger.mark_handoff(message.provider, message.event_id, error=None)


def _telnyx_inbound(event: Mapping[str, Any], *, now: datetime) -> InboundMessage | None:
    data = event.get("data") or {}
    if data.get("event_type") != "message.received":
        return None
    payload = data.get("payload") or {}
    sender = (payload.get("from") or {}).get("phone_number")
    recipients = payload.get("to") or []
    recipient = recipients[0].get("phone_number") if recipients else None
    if not sender or not recipient:
        return None
    media = tuple(
        str(item.get("url"))
        for item in (payload.get("media") or ())
        if isinstance(item, Mapping) and item.get("url")
    )
    received_raw = payload.get("received_at") or data.get("occurred_at")
    received_at = parse_datetime(received_raw) if received_raw else now
    try:
        normalize_phone(sender), normalize_phone(recipient)
    except ValueError:
        # v8.2.2 (Dec 17 12:16 PM: a text from short code 61678 made the webhook answer 500): a short code / malformed number is a
        # carrier or vendor notice, never a person to answer. Acknowledge it and drop it.
        LOGGER.info("SMS inbound from a non-dialable sender (%s chars): ignored", len(str(sender)))
        return None
    return InboundMessage(
        provider="telnyx",
        event_id=str(data.get("id") or payload.get("id") or ""),
        message_id=str(payload.get("id") or ""),
        from_phone=normalize_phone(sender),
        to_phone=normalize_phone(recipient),
        text=str(payload.get("text") or ""),
        received_at=received_at,
        media_urls=media,
        raw=event,
    )


def _twilio_inbound(
    params: Mapping[str, Any], *, now: datetime
) -> InboundMessage | None:
    sender = params.get("From")
    recipient = params.get("To")
    message_id = params.get("MessageSid") or params.get("SmsSid")
    if not sender or not recipient or not message_id:
        return None
    try:
        media_count = int(params.get("NumMedia", "0"))
    except ValueError:
        media_count = 0
    media = tuple(
        str(params[f"MediaUrl{index}"])
        for index in range(media_count)
        if params.get(f"MediaUrl{index}")
    )
    return InboundMessage(
        provider="twilio",
        event_id=str(message_id),
        message_id=str(message_id),
        from_phone=normalize_phone(str(sender)),
        to_phone=normalize_phone(str(recipient)),
        text=str(params.get("Body") or ""),
        received_at=now,
        media_urls=media,
        raw=dict(params),
    )


LOCK_RETRIES = 3                 # v5.8: a "database is locked" cycle is retried this many times before it waits for its interval
LOCK_RETRY_SECONDS = 15
ALERT_AFTER = 3                  # one failed cycle is noise; the alert goes on the 3rd in a row (then every 12th)


def is_lock_error(exc: BaseException) -> bool:
    """A SQLite lock or busy error (another process holds the database for a moment)."""
    return isinstance(exc, sqlite3.OperationalError) and any(w in str(exc).lower() for w in ("locked", "busy"))


MALFORMED_ONCE_A_DAY = True      # v6.8: a corrupt database raises ONE [SYSTEM-CRITICAL] a day naming the repair (fixtures before v6.8 pin it off)
REPAIR_COMMAND = "python -m engine.sms_transport --integrity   then   python -m engine.sms_transport --repair"


def is_malformed(exc: BaseException) -> bool:
    """SQLite's own words for a damaged file ("database disk image is malformed", "file is not a database")."""
    return isinstance(exc, sqlite3.DatabaseError) and bool(
        re.search(r"malformed|not a database|disk image|database corrupt", str(exc), re.I))


def _malformed_alert_due(now: datetime | None = None) -> bool:
    """True once per UTC day across every worker and restart (marker file next to the SMS ledger); unreadable marker = due."""
    from engine import sms_transport
    day = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%d")
    marker = Path(sms_transport.root()) / "sms_malformed_alert.json"
    try:
        if json.loads(marker.read_text()).get("day") == day:
            return False
    except (OSError, ValueError, AttributeError):
        pass
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        tmp = marker.with_suffix(".tmp")
        tmp.write_text(json.dumps({"day": day}))
        os.replace(tmp, marker)
    except OSError:
        LOGGER.warning("sms: could not write the malformed-alert marker")
    return True


def worker_failure_alert(name: str, exc: BaseException, streak: int) -> str:
    """The SYSTEM-CRITICAL text for a failed worker cycle, or "" while it is still under ALERT_AFTER failures in a row. A SQLite error
    names its own message (e.g. "database is locked": SQLite's words, never a row); anything else only its type.
    v6.8: a malformed database is reported ONCE per UTC day (whatever the worker or streak), naming the repair command."""
    if MALFORMED_ONCE_A_DAY and is_malformed(exc):
        if not _malformed_alert_due():
            return ""
        return (f"The SMS database is damaged ({re.sub(r'[^a-z0-9 _:.-]', '', str(exc).lower())[:80]}); worker {name} cannot run. "
                f"Inbound texts are still logged when the file allows it. Repair it on the VM: {REPAIR_COMMAND} "
                "(the repair keeps every stop / DNC row, keeps a .corrupt copy, and refuses while autonomous-sms runs unless --force: "
                "sudo systemctl stop autonomous-sms first). This alert repeats at most once a day.")
    if streak < ALERT_AFTER or (streak - ALERT_AFTER) % 12:
        return ""
    detail = type(exc).__name__
    if isinstance(exc, sqlite3.Error):
        detail += ": " + re.sub(r"[^a-z0-9 _:.-]", "", str(exc).lower())[:80]
    return f"Worker {name} failed {streak} cycles in a row ({detail}). It keeps retrying; inbound STOP and replies are not affected."


def create_app(
    gateway: SMSGateway,
    negotiator: NegotiatorHandoff | None = None,
    *, run_workers: bool = False,
) -> FastAPI:
    """Build the minimal FastAPI webhook surface.

    The inbound row is committed before the response is sent.  The negotiator
    runs as a background handoff; failed handoffs remain queryable through
    ``ComplianceLedger.pending_handoffs`` for a retry worker.
    """

    handoff = negotiator or CeoNegotiatorHandoff(gateway=gateway)

    @asynccontextmanager
    async def lifespan(_app):
        from engine import sms_transport
        sms_transport.SHUTDOWN.clear()

        async def in_daemon_thread(fn, *args):
            """v6.2 step 4: long work (refill, walkthroughs) that must never hold the process at SIGTERM; its writes are atomic + locked."""
            loop = asyncio.get_running_loop()
            fut = loop.create_future()

            def finish(setter, value):
                if not fut.done():
                    setter(value)

            def run():
                try:
                    value = fn(*args)
                except BaseException as exc:                   # noqa: BLE001 - handed back to the awaiting task
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(finish, fut.set_exception, exc)
                else:
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(finish, fut.set_result, value)
            threading.Thread(target=run, daemon=True, name=f"sms-{getattr(fn, '__name__', 'work')}").start()
            return await fut

        async def repeat(work, interval):
            streak = 0
            while not sms_transport.SHUTDOWN.is_set():
                start = asyncio.get_running_loop().time()
                try:
                    await work()
                    streak = 0
                except Exception as exc:
                    streak += 1
                    LOGGER.exception("SMS worker failed")
                    alert = worker_failure_alert(work.__name__, exc, streak)
                    if alert:
                        from engine.desk_alerts import emit
                        from contextlib import suppress
                        with suppress(Exception):
                            subject = ("SMS database damaged" if MALFORMED_ONCE_A_DAY and is_malformed(exc) else f"SMS worker {work.__name__}")
                            await asyncio.to_thread(emit, "SYSTEM-CRITICAL", subject, alert)
                    if is_lock_error(exc) and streak < LOCK_RETRIES:      # a lock clears in seconds: try again soon, not in 10 minutes
                        await asyncio.sleep(LOCK_RETRY_SECONDS)
                        continue
                await asyncio.sleep(max(1, interval - (asyncio.get_running_loop().time() - start)))

        async def cold():
            if not sms_transport.SHUTDOWN.is_set():
                await asyncio.to_thread(sms_transport._live_tick, gateway.clock(), gateway, 12)

        async def retry():
            await gateway.retry_pending_handoffs(handoff, limit=12)

        async def refill():
            from scripts.capacity_orchestrator import refill_sms
            if not sms_transport.SHUTDOWN.is_set():
                await in_daemon_thread(refill_sms, gateway.clock())

        async def walkthroughs():                                # v5.7: walkthrough rescue (backfill, buyer fill, the T-20h text)
            from engine import walkthroughs as wt
            def work():
                now = gateway.clock()
                wt.backfill(now)
                return wt.tick(gateway, now)
            if not sms_transport.SHUTDOWN.is_set():
                await in_daemon_thread(work)

        async def redraft():                                     # v6.2c-4: a thread answered with nothing is drafted again, once
            if not sms_transport.SHUTDOWN.is_set():
                await asyncio.to_thread(redraft_stuck, gateway.ledger, gateway.clock())

        async def reply_digest():                                # v6.8: the 30-minute [SMS-REPLY] digest
            if not sms_transport.SHUTDOWN.is_set():
                from engine import sms_reply_digest
                await asyncio.to_thread(sms_reply_digest.flush)

        tasks = []
        if run_workers and sms_transport.mode() == "a2p_live":
            tasks = [asyncio.create_task(repeat(work, seconds))
                     for work, seconds in ((cold, 60), (retry, 20), (refill, 600), (walkthroughs, 300), (redraft, 300),
                                             (reply_digest, 300))]
        try:
            yield
        finally:
            if tasks:
                sms_transport.SHUTDOWN.set()                     # v6.2 step 4: worker threads stop picking work and wake from their waits
                for task in tasks:
                    task.cancel()
                _done, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_GRACE_SECONDS)
                checkpoint_ledger(gateway.ledger)              # v7.3: fold the WAL back into the file before the process goes
                if not pending:
                    sms_transport.SHUTDOWN.clear()               # everything settled: a later app in this process starts clean

    app = FastAPI(title="Autonomous SMS Gateway", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.gateway = gateway
    app.state.negotiator = handoff
    from engine import desk_viewer
    desk_viewer.install(app, gateway)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/sms/telnyx")
    async def telnyx_webhook(
        request: Request, background_tasks: BackgroundTasks
    ) -> dict[str, Any]:
        config = gateway.config
        if not config.telnyx_public_key:
            raise HTTPException(status_code=503, detail="Telnyx public key not configured")
        raw = await request.body()
        signature = request.headers.get("telnyx-signature-ed25519", "")
        timestamp = request.headers.get("telnyx-timestamp", "")
        if not verify_telnyx_signature(
            raw_body=raw,
            signature_b64=signature,
            timestamp=timestamp,
            public_key_b64=config.telnyx_public_key,
            now=gateway.clock(),
            tolerance_seconds=config.telnyx_replay_tolerance_seconds,
        ):
            raise HTTPException(status_code=403, detail="Invalid Telnyx signature")
        try:
            event = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON") from exc
        from engine import sms_transport
        if sms_transport.delivery(event, gateway):
            return {"status":"ok"}
        message = _telnyx_inbound(event, now=gateway.clock())
        if message is None:
            return {"status": "ignored"}
        if not message.event_id:
            raise HTTPException(status_code=400, detail="Missing Telnyx event id")
        result = gateway.receive_inbound(message)
        if result.duplicate:
            return {"status": "duplicate"}
        if result.action == "stop" and isinstance(handoff, CeoNegotiatorHandoff):
            # The compliance transaction has already stopped delivery; mirror the decision to the shared desk.
            await asyncio.to_thread(sms_transport.suppress, message.from_phone, message.received_at, book=gateway.ledger)
            gateway.ledger.mark_handoff(message.provider, message.event_id, error=None)
        elif isinstance(handoff, CeoNegotiatorHandoff) and sms_transport.mode() != "a2p_live":
            sms_transport.ingest(message.from_phone, message.text, message.event_id, message.received_at)
        if result.action == "start" or result.suppressed:
            gateway.ledger.mark_handoff(message.provider, message.event_id, error=None)
        elif result.action in {"message", "help"}:
            background_tasks.add_task(
                _run_handoff, gateway, app.state.negotiator, message
            )
        return {"status": "ok", "action": result.action}

    @app.post("/webhooks/sms/twilio")
    async def twilio_webhook(
        request: Request, background_tasks: BackgroundTasks
    ) -> Response:
        config = gateway.config
        if not config.twilio_auth_token:
            raise HTTPException(status_code=503, detail="Twilio auth token not configured")
        if not config.public_webhook_base_url:
            raise HTTPException(status_code=503, detail="PUBLIC_WEBHOOK_BASE_URL not configured")
        raw = await request.body()
        params = dict(parse_qsl(raw.decode("utf-8"), keep_blank_values=True))
        signature = request.headers.get("x-twilio-signature", "")
        url = config.public_webhook_base_url.rstrip("/") + "/webhooks/sms/twilio"
        if not verify_twilio_signature(
            auth_token=config.twilio_auth_token,
            signature=signature,
            url=url,
            params=params,
        ):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")
        if config.twilio_account_sid and params.get("AccountSid") not in {
            None,
            config.twilio_account_sid,
        }:
            raise HTTPException(status_code=403, detail="Twilio AccountSid mismatch")
        message = _twilio_inbound(params, now=gateway.clock())
        if message is None:
            raise HTTPException(status_code=400, detail="Missing Twilio message fields")
        result = gateway.receive_inbound(message)
        if not result.duplicate and result.action in {"message", "help"} and not result.suppressed:
            background_tasks.add_task(
                _run_handoff, gateway, app.state.negotiator, message
            )
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?><Response></Response>',
            media_type="application/xml",
        )

    return app


def create_app_from_env() -> FastAPI:
    from core.config import load_dotenv
    load_dotenv()
    return create_app(SMSGateway.from_env(), run_workers=True)


__all__ = [
    "OPT_OUT_TEXT",
    "CeoNegotiatorHandoff",
    "ComplianceLedger",
    "InboundMessage",
    "InboundResult",
    "ProviderError",
    "ProviderResult",
    "QuietHoursError",
    "SMSConfigurationError",
    "SMSContact",
    "SMSError",
    "SMSGateway",
    "SMSGatewayConfig",
    "SMSInFlight",
    "SMSPermissionError",
    "SMSProvider",
    "SMSRateLimitError",
    "SMSDuplicate",
    "SMSApprovalHeld",
    "SMSUnverifiedCopy",
    "SMSSuppressed",
    "SendResult",
    "TelnyxProvider",
    "TwilioProvider",
    "classify_inbound_text",
    "create_app",
    "create_app_from_env",
    "verify_telnyx_signature",
    "verify_twilio_signature",
]
