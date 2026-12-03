"""Consent intake for the Cloudflare Pages A2P 10DLC website.

This module is a self-contained drop-in beside ``engine/sms_gateway.py``.  It
contains both the production implementation and a synthetic pytest suite.

Run the embedded suite with::

    pytest -q engine/consent_endpoint.py

Mount the module-level ``router`` and set ``app.state.consent_service``, or use
``install_consent_endpoint(app, ...)``.  The endpoint accepts the exact JSON
shape emitted by ``compliance_site/index.html``, records an append-only audit
event, and only updates program scopes that were affirmatively checked.  An
existing DNC/STOP hold is never lifted.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from engine.sms_gateway import ComplianceLedger

LOGGER = logging.getLogger(__name__)
MARKETING = "marketing"
TRANSACTIONAL = "transactional"
PROGRAMS = (MARKETING, TRANSACTIONAL)
DEFAULT_SOURCE = "compliance_site_property_inquiry"
E164_RE = re.compile(r"^\+[1-9][0-9]{7,14}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+$")


class ConsentConfigurationError(ValueError):
    """The consent endpoint configuration is unsafe or invalid."""


class RateLimitExceeded(RuntimeError):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Consent request rate limit exceeded")
        self.retry_after = max(1, int(retry_after))


class OriginNotAllowed(RuntimeError):
    pass


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Datetimes must be timezone-aware")
    return value.astimezone(UTC)


def normalize_e164(phone: str | None) -> str | None:
    if phone is None:
        return None
    normalized = str(phone).strip()
    if not normalized:
        return None
    if not E164_RE.fullmatch(normalized):
        raise ValueError("Phone must use E.164 format")
    return normalized


def _normalize_origin(origin: str) -> str:
    normalized = origin.strip().rstrip("/").lower()
    if not normalized or normalized == "*":
        raise ConsentConfigurationError("Wildcard or empty CORS origins are not allowed")
    parsed = urlsplit(normalized)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ConsentConfigurationError(f"Invalid CORS origin: {origin!r}")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"}:
        raise ConsentConfigurationError("Production CORS origins must use HTTPS")
    return normalized


@dataclass(frozen=True, slots=True)
class ConsentEndpointConfig:
    db_path: Path = Path("state/sms_compliance.db")
    allowed_origins: tuple[str, ...] = ()
    ip_per_10_minutes: int = 5
    ip_per_day: int = 20
    phone_per_hour: int = 3
    phone_per_day: int = 10
    trust_cloudflare_headers: bool = True
    trust_forwarded_for: bool = False
    ip_hash_key: str | None = None
    max_body_bytes: int = 32_768

    def __post_init__(self) -> None:
        object.__setattr__(self, "db_path", Path(self.db_path))
        raw_origins: Sequence[str]
        if self.allowed_origins is None:
            raw_origins = ()
        elif isinstance(self.allowed_origins, str):
            raw_origins = tuple(
                item.strip() for item in self.allowed_origins.split(",") if item.strip()
            )
        else:
            raw_origins = self.allowed_origins
        object.__setattr__(
            self,
            "allowed_origins",
            tuple(
                dict.fromkeys(
                    _normalize_origin(origin) for origin in raw_origins if origin and origin.strip()
                )
            ),
        )
        for name in (
            "ip_per_10_minutes",
            "ip_per_day",
            "phone_per_hour",
            "phone_per_day",
        ):
            value = int(getattr(self, name))
            if not 1 <= value <= 100_000:
                raise ConsentConfigurationError(f"{name} is outside the safe range")
            object.__setattr__(self, name, value)
        max_body_bytes = int(self.max_body_bytes)
        if not 1_024 <= max_body_bytes <= 1_048_576:
            raise ConsentConfigurationError("max_body_bytes must be 1 KiB–1 MiB")
        object.__setattr__(self, "max_body_bytes", max_body_bytes)

    @classmethod
    def from_env(cls) -> ConsentEndpointConfig:
        origins = tuple(
            item.strip()
            for item in os.environ.get("ALLOWED_CONSENT_ORIGINS", "").split(",")
            if item.strip()
        )
        db_path = Path(
            os.environ.get(
                "CONSENT_DB_PATH",
                str(Path(os.environ.get("SMS_STATE_DIR", "state")) / "sms_compliance.db"),
            )
        )
        return cls(
            db_path=db_path,
            allowed_origins=origins,
            ip_per_10_minutes=int(os.environ.get("CONSENT_IP_10M_LIMIT", "5")),
            ip_per_day=int(os.environ.get("CONSENT_IP_DAY_LIMIT", "20")),
            phone_per_hour=int(os.environ.get("CONSENT_PHONE_HOUR_LIMIT", "3")),
            phone_per_day=int(os.environ.get("CONSENT_PHONE_DAY_LIMIT", "10")),
            trust_cloudflare_headers=os.environ.get("CONSENT_TRUST_CLOUDFLARE", "true").lower()
            in {"1", "true", "yes"},
            trust_forwarded_for=os.environ.get("CONSENT_TRUST_FORWARDED_FOR", "false").lower()
            in {"1", "true", "yes"},
            ip_hash_key=os.environ.get("CONSENT_IP_HASH_KEY"),
            max_body_bytes=int(os.environ.get("CONSENT_MAX_BODY_BYTES", "32768")),
        )


class ConsentChoice(BaseModel):
    model_config = ConfigDict(extra="ignore")

    granted: bool = False
    disclosure: str | None = Field(default=None, max_length=4_000)

    @field_validator("disclosure")
    @classmethod
    def clean_disclosure(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class SmsConsentPayload(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    marketing: ConsentChoice = Field(default_factory=ConsentChoice)
    transactional: ConsentChoice = Field(default_factory=ConsentChoice)
    recorded_at: datetime | None = Field(default=None, alias="recordedAt")

    @field_validator("marketing", "transactional", mode="before")
    @classmethod
    def coerce_choice(cls, value: Any) -> Any:
        """Accept the site's object shape and a plain boolean for API clients."""

        if value is None:
            return {}
        if isinstance(value, bool):
            return {"granted": value}
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "yes", "1", "on"}:
                return {"granted": True}
            if normalized in {"false", "no", "0", "off", ""}:
                return {"granted": False}
        return value

    @field_validator("recorded_at")
    @classmethod
    def validate_recorded_at(cls, value: datetime | None) -> datetime | None:
        return _as_utc(value) if value is not None else None


class ConsentRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    phone: str | None = Field(default=None, max_length=16)
    role: Literal["Listing Agent", "Property Owner", "Cash Buyer"]
    inquiry: str = Field(min_length=1, max_length=4_000)
    sms_consent: SmsConsentPayload = Field(
        default_factory=SmsConsentPayload,
        alias="smsConsent",
    )
    submitted_at: datetime = Field(alias="submittedAt")
    source: str = Field(default=DEFAULT_SOURCE, min_length=1, max_length=120)

    @field_validator("name", "inquiry", "source")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be blank")
        return cleaned

    @field_validator("role", mode="before")
    @classmethod
    def strip_role(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if not EMAIL_RE.fullmatch(cleaned):
            raise ValueError("Invalid email address")
        return cleaned

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, value: str | None) -> str | None:
        return normalize_e164(value)

    @field_validator("submitted_at")
    @classmethod
    def validate_submitted_at(cls, value: datetime) -> datetime:
        return _as_utc(value)

    @field_validator("sms_consent", mode="before")
    @classmethod
    def default_sms_consent(cls, value: Any) -> Any:
        return {} if value is None else value

    @model_validator(mode="after")
    def consent_requires_phone(self) -> ConsentRequest:
        if (
            self.sms_consent.marketing.granted or self.sms_consent.transactional.granted
        ) and not self.phone:
            raise ValueError("A mobile phone is required for SMS consent")
        return self


class ConsentService:
    """Durable consent intake, program scopes, and velocity controls."""

    def __init__(
        self,
        config: ConsentEndpointConfig | None = None,
        ledger: ComplianceLedger | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config or ConsentEndpointConfig.from_env()
        self.ledger = ledger or ComplianceLedger(self.config.db_path)
        self.db_path = Path(self.ledger.path)
        self.clock = clock or (lambda: datetime.now(UTC))
        self._initialize()
        self._hash_key = self._load_hash_key()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=15000")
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
                CREATE TABLE IF NOT EXISTS consent_events (
                    event_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL,
                    submitted_at TEXT NOT NULL,
                    name TEXT NOT NULL,
                    email TEXT NOT NULL,
                    phone TEXT,
                    role TEXT NOT NULL,
                    inquiry TEXT NOT NULL,
                    marketing_granted INTEGER NOT NULL,
                    transactional_granted INTEGER NOT NULL,
                    marketing_effective INTEGER NOT NULL,
                    transactional_effective INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    origin TEXT,
                    client_ip_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_sha256 TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_consent_events_received
                    ON consent_events(received_at);
                CREATE TABLE IF NOT EXISTS consent_scopes (
                    phone TEXT NOT NULL,
                    program TEXT NOT NULL,
                    granted INTEGER NOT NULL,
                    effective INTEGER NOT NULL,
                    blocked_reason TEXT NOT NULL DEFAULT '',
                    disclosure TEXT,
                    source TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (phone, program)
                );
                CREATE TABLE IF NOT EXISTS consent_rate_events (
                    scope TEXT NOT NULL,
                    key_hash TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_consent_rate_lookup
                    ON consent_rate_events(scope, key_hash, created_at);
                CREATE TABLE IF NOT EXISTS consent_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS consent_events_no_update
                BEFORE UPDATE ON consent_events
                BEGIN
                    SELECT RAISE(ABORT, 'consent_events is append-only');
                END;
                CREATE TRIGGER IF NOT EXISTS consent_events_no_delete
                BEFORE DELETE ON consent_events
                BEGIN
                    SELECT RAISE(ABORT, 'consent_events is append-only');
                END;
                """
            )

    def _load_hash_key(self) -> bytes:
        if self.config.ip_hash_key:
            return self.config.ip_hash_key.encode("utf-8")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT value FROM consent_meta WHERE key='ip_hash_key'").fetchone()
            if row is None:
                value = secrets.token_hex(32)
                db.execute(
                    "INSERT INTO consent_meta(key, value) VALUES ('ip_hash_key', ?)",
                    (value,),
                )
            else:
                value = row["value"]
            db.execute("COMMIT")
        return value.encode("utf-8")

    def _hash_value(self, value: str) -> str:
        return hmac.new(
            self._hash_key,
            value.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _now(self) -> datetime:
        return _as_utc(self.clock())

    def _client_ip(self, request: Request) -> str:
        candidates: list[str] = []
        if self.config.trust_cloudflare_headers:
            cloudflare_ip = request.headers.get("cf-connecting-ip")
            if cloudflare_ip:
                candidates.append(cloudflare_ip)
        if self.config.trust_forwarded_for:
            forwarded = request.headers.get("x-forwarded-for", "")
            if forwarded:
                candidates.append(forwarded.split(",", 1)[0])
        if request.client and request.client.host:
            candidates.append(request.client.host)
        for candidate in candidates:
            try:
                return str(ipaddress.ip_address(candidate.strip()))
            except ValueError:
                continue
        return "unknown"

    def _validate_origin(self, request: Request) -> str | None:
        origin = request.headers.get("origin")
        if origin is None:
            return None
        origin = origin.strip().rstrip("/").lower()
        if origin not in self.config.allowed_origins:
            raise OriginNotAllowed(origin)
        return origin

    def _rate_limit(
        self,
        scope: str,
        key_hash: str,
        now: datetime,
        limits: Sequence[tuple[int, int]],
    ) -> None:
        now_timestamp = now.timestamp()
        max_window = max(window for _, window in limits)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                DELETE FROM consent_rate_events
                WHERE scope=? AND key_hash=? AND created_at<?
                """,
                (scope, key_hash, now_timestamp - max_window),
            )
            for limit, window in limits:
                cutoff = now_timestamp - window
                row = db.execute(
                    """
                    SELECT COUNT(*) AS count, MIN(created_at) AS oldest
                    FROM consent_rate_events
                    WHERE scope=? AND key_hash=? AND created_at>=?
                    """,
                    (scope, key_hash, cutoff),
                ).fetchone()
                if int(row["count"]) >= limit:
                    oldest = float(row["oldest"] or now_timestamp)
                    retry_after = max(1, int(oldest + window - now_timestamp) + 1)
                    db.execute("ROLLBACK")
                    raise RateLimitExceeded(retry_after)
            db.execute(
                """
                INSERT INTO consent_rate_events(scope, key_hash, created_at)
                VALUES (?, ?, ?)
                """,
                (scope, key_hash, now_timestamp),
            )
            db.execute("COMMIT")

    def _record(
        self,
        payload: ConsentRequest,
        *,
        origin: str | None,
        client_ip_hash: str,
    ) -> dict[str, Any]:
        now = self._now()
        event_id = str(uuid4())
        phone = payload.phone
        marketing_granted = payload.sms_consent.marketing.granted
        transactional_granted = payload.sms_consent.transactional.granted
        payload_dict = payload.model_dump(mode="json", by_alias=True)
        payload_json = json.dumps(
            payload_dict,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        payload_sha256 = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing_consent = None
            suppressed = False
            if phone:
                suppressed = (
                    db.execute(
                        "SELECT 1 FROM dnc WHERE phone=?",
                        (phone,),
                    ).fetchone()
                    is not None
                )
                existing_consent = db.execute(
                    """
                    SELECT sms_permitted, consent_source, timezone, business_line
                    FROM consent WHERE phone=?
                    """,
                    (phone,),
                ).fetchone()
                consent_source = (
                    str(existing_consent["consent_source"] or "")
                    if existing_consent is not None
                    else ""
                )
                # A STOP/suppression/opt-out marker remains authoritative
                # even if a legacy database is missing its matching dnc row.
                source_key = consent_source.strip().lower()
                suppressed = suppressed or source_key == "inbound_stop"
                suppressed = suppressed or source_key == "stop"
                suppressed = suppressed or source_key.startswith("suppressed:")
                suppressed = suppressed or "opt_out" in source_key
                suppressed = suppressed or "optout" in source_key

            marketing_effective = bool(phone and marketing_granted and not suppressed)
            transactional_effective = bool(phone and transactional_granted and not suppressed)

            db.execute(
                """
                INSERT INTO consent_events(
                    event_id, received_at, submitted_at, name, email, phone,
                    role, inquiry, marketing_granted, transactional_granted,
                    marketing_effective, transactional_effective, source,
                    origin, client_ip_hash, payload_json, payload_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    now.isoformat(),
                    payload.submitted_at.isoformat(),
                    payload.name,
                    payload.email,
                    phone,
                    payload.role,
                    payload.inquiry,
                    int(marketing_granted),
                    int(transactional_granted),
                    int(marketing_effective),
                    int(transactional_effective),
                    payload.source,
                    origin,
                    client_ip_hash,
                    payload_json,
                    payload_sha256,
                ),
            )

            if phone:
                for program, granted, effective in (
                    (MARKETING, marketing_granted, marketing_effective),
                    (TRANSACTIONAL, transactional_granted, transactional_effective),
                ):
                    if not granted:
                        continue
                    blocked_reason = "dnc" if suppressed else ""
                    db.execute(
                        """
                        INSERT INTO consent_scopes(
                            phone, program, granted, effective, blocked_reason,
                            disclosure, source, event_id, updated_at
                        ) VALUES (?, ?, 1, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(phone, program) DO UPDATE SET
                            granted=1,
                            effective=excluded.effective,
                            blocked_reason=excluded.blocked_reason,
                            disclosure=excluded.disclosure,
                            source=excluded.source,
                            event_id=excluded.event_id,
                            updated_at=excluded.updated_at
                        """,
                        (
                            phone,
                            program,
                            int(effective),
                            blocked_reason,
                            (
                                payload.sms_consent.marketing.disclosure
                                if program == MARKETING
                                else payload.sms_consent.transactional.disclosure
                            ),
                            payload.source,
                            event_id,
                            now.isoformat(),
                        ),
                    )

                if marketing_effective or transactional_effective:
                    timezone = existing_consent["timezone"] if existing_consent is not None else ""
                    business_line = (
                        existing_consent["business_line"] if existing_consent is not None else 0
                    )
                    checked_programs = "+".join(
                        program
                        for program, granted in (
                            (MARKETING, marketing_granted),
                            (TRANSACTIONAL, transactional_granted),
                        )
                        if granted
                    )
                    db.execute(
                        """
                        INSERT INTO consent(
                            phone, sms_permitted, consent_source, timezone,
                            business_line, updated_at
                        ) VALUES (?, 1, ?, ?, ?, ?)
                        ON CONFLICT(phone) DO UPDATE SET
                            sms_permitted=1,
                            consent_source=excluded.consent_source,
                            updated_at=excluded.updated_at
                        """,
                        (
                            phone,
                            f"compliance_site:{checked_programs}",
                            timezone,
                            business_line,
                            now.isoformat(),
                        ),
                    )
            db.execute("COMMIT")

        LOGGER.info(
            "Consent event recorded id=%s marketing_effective=%s transactional_effective=%s",
            event_id,
            marketing_effective,
            transactional_effective,
        )
        return {
            "status": "ok",
            "eventId": event_id,
            "receivedAt": now.isoformat(),
            "smsConsent": {
                "marketing": marketing_effective,
                "transactional": transactional_effective,
            },
            "message": "Inquiry received.",
        }

    async def _handle_inner(
        self,
        request: Request,
        origin: str | None,
    ) -> Response:
        client_ip = self._client_ip(request)
        now = self._now()
        self._rate_limit(
            "ip",
            self._hash_value(client_ip),
            now,
            (
                (self.config.ip_per_10_minutes, 600),
                (self.config.ip_per_day, 86_400),
            ),
        )

        content_length = request.headers.get("content-length")
        if content_length:
            try:
                too_large = int(content_length) > self.config.max_body_bytes
            except ValueError:
                too_large = True
            if too_large:
                return JSONResponse(
                    status_code=413,
                    content={"status": "error", "message": "Request is too large."},
                )
        raw = await request.body()
        if len(raw) > self.config.max_body_bytes:
            return JSONResponse(
                status_code=413,
                content={"status": "error", "message": "Request is too large."},
            )
        try:
            payload_data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse(
                status_code=400,
                content={"status": "error", "message": "Invalid JSON payload."},
            )
        try:
            payload = ConsentRequest.model_validate(payload_data)
        except ValidationError:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "invalid",
                    "message": "Please check the submitted fields.",
                },
            )

        if payload.phone:
            self._rate_limit(
                "phone",
                self._hash_value(payload.phone),
                now,
                (
                    (self.config.phone_per_hour, 3_600),
                    (self.config.phone_per_day, 86_400),
                ),
            )

        result = self._record(
            payload,
            origin=origin,
            client_ip_hash=self._hash_value(client_ip),
        )
        return JSONResponse(status_code=200, content=result)

    async def handle(self, request: Request) -> Response:
        origin: str | None = None
        try:
            origin = self._validate_origin(request)
            response = await self._handle_inner(request, origin)
        except OriginNotAllowed:
            response = JSONResponse(
                status_code=403,
                content={"status": "error", "message": "Origin not allowed."},
            )
        except RateLimitExceeded as exc:
            response = JSONResponse(
                status_code=429,
                content={
                    "status": "rate_limited",
                    "message": "Too many requests. Please try again later.",
                    "retryAfterSeconds": exc.retry_after,
                },
                headers={"Retry-After": str(exc.retry_after)},
            )
        except Exception as exc:  # noqa: BLE001 - return a safe, generic response
            LOGGER.error("Consent request failed: %s", type(exc).__name__)
            response = JSONResponse(
                status_code=500,
                content={
                    "status": "error",
                    "message": "Unable to process the request.",
                },
            )

        if origin is not None:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def handle_options(self, request: Request) -> Response:
        origin = request.headers.get("origin", "").strip().rstrip("/").lower()
        requested_method = request.headers.get("access-control-request-method", "")
        if (
            not origin
            or origin not in self.config.allowed_origins
            or requested_method.upper() != "POST"
        ):
            return JSONResponse(
                status_code=403,
                content={"status": "error", "message": "Preflight not allowed."},
            )
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": origin,
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
                "Cache-Control": "no-store",
            },
        )

    def submit(
        self,
        payload: ConsentRequest | dict[str, Any],
        origin: str | None = None,
        client_ip: str = "unknown",
        enforce_rate_limits: bool = True,
    ) -> dict[str, Any]:
        """Validate and record a consent payload outside the HTTP adapter."""

        if origin is not None:
            origin = origin.strip().rstrip("/").lower()
            if origin not in self.config.allowed_origins:
                raise OriginNotAllowed(origin)
        if not isinstance(payload, ConsentRequest):
            payload = ConsentRequest.model_validate(payload)
        now = self._now()
        if enforce_rate_limits:
            self._rate_limit(
                "ip",
                self._hash_value(client_ip),
                now,
                (
                    (self.config.ip_per_10_minutes, 600),
                    (self.config.ip_per_day, 86_400),
                ),
            )
            if payload.phone:
                self._rate_limit(
                    "phone",
                    self._hash_value(payload.phone),
                    now,
                    (
                        (self.config.phone_per_hour, 3_600),
                        (self.config.phone_per_day, 86_400),
                    ),
                )
        return self._record(
            payload,
            origin=origin,
            client_ip_hash=self._hash_value(client_ip),
        )

    @property
    def router(self) -> APIRouter:
        return create_consent_router(self)

    def has_consent(self, phone: str, program: str) -> bool:
        if program not in PROGRAMS:
            raise ValueError(f"Unknown SMS program: {program!r}")
        try:
            normalized = normalize_e164(phone)
        except ValueError:
            return False
        if normalized is None or self.ledger.is_suppressed(normalized):
            return False
        with self._db() as db:
            consent = db.execute(
                "SELECT sms_permitted FROM consent WHERE phone=?",
                (normalized,),
            ).fetchone()
            scope = db.execute(
                """
                SELECT granted, effective FROM consent_scopes
                WHERE phone=? AND program=?
                """,
                (normalized, program),
            ).fetchone()
        return bool(
            consent
            and consent["sms_permitted"]
            and scope
            and scope["granted"]
            and scope["effective"]
        )

    def get_scopes(self, phone: str) -> dict[str, dict[str, Any]]:
        try:
            normalized = normalize_e164(phone)
        except ValueError:
            return {}
        if normalized is None:
            return {}
        suppressed = self.ledger.is_suppressed(normalized)
        with self._db() as db:
            rows = db.execute(
                "SELECT * FROM consent_scopes WHERE phone=?",
                (normalized,),
            ).fetchall()
        scopes: dict[str, dict[str, Any]] = {}
        for row in rows:
            scopes[row["program"]] = {
                "granted": bool(row["granted"]),
                "effective": bool(row["effective"]) and not suppressed,
                "blocked_reason": "dnc" if suppressed else row["blocked_reason"],
                "disclosure": row["disclosure"],
                "source": row["source"],
                "event_id": row["event_id"],
                "updated_at": row["updated_at"],
            }
        return scopes

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM consent_events WHERE event_id=?",
                (event_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def event_count(self) -> int:
        with self._db() as db:
            return int(
                db.execute("SELECT COUNT(*) AS count FROM consent_events").fetchone()["count"]
            )


def create_consent_router(service: ConsentService) -> APIRouter:
    """Build a configured router for direct inclusion in a FastAPI app."""

    configured_router = APIRouter()

    async def consent_endpoint(request: Request) -> Response:
        return await service.handle(request)

    def consent_preflight(request: Request) -> Response:
        return service.handle_options(request)

    configured_router.add_api_route(
        "/v1/sms-consent",
        consent_endpoint,
        methods=["POST"],
        name="sms_consent",
    )
    configured_router.add_api_route(
        "/v1/sms-consent",
        consent_preflight,
        methods=["OPTIONS"],
        name="sms_consent_preflight",
    )
    return configured_router


router = APIRouter()


def _resolve_app_service(request: Request) -> ConsentService:
    service = getattr(request.app.state, "consent_service", None)
    if service is not None:
        return service

    ledger = getattr(request.app.state, "consent_ledger", None)
    if ledger is None:
        ledger = getattr(request.app.state, "ledger", None)
    if ledger is None:
        gateway = getattr(request.app.state, "gateway", None)
        ledger = getattr(gateway, "ledger", None)
    config = getattr(request.app.state, "consent_config", None)
    if config is None:
        config = ConsentEndpointConfig.from_env()
    service = ConsentService(config, ledger=ledger)
    request.app.state.consent_service = service
    return service


async def _consent_from_app_state(request: Request) -> Response:
    return await _resolve_app_service(request).handle(request)


def _preflight_from_app_state(request: Request) -> Response:
    return _resolve_app_service(request).handle_options(request)


router.add_api_route(
    "/v1/sms-consent",
    _consent_from_app_state,
    methods=["POST"],
    name="sms_consent",
)
router.add_api_route(
    "/v1/sms-consent",
    _preflight_from_app_state,
    methods=["OPTIONS"],
    name="sms_consent_preflight",
)


def configure_consent_cors(
    app: FastAPI,
    allowed_origins: Sequence[str],
) -> None:
    """Install strict app-level CORS in addition to the router's own checks."""

    normalized = ConsentEndpointConfig(allowed_origins=allowed_origins).allowed_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(normalized),
        allow_credentials=False,
        allow_methods=["POST", "OPTIONS"],
        allow_headers=["Content-Type"],
        max_age=600,
    )


def install_consent_endpoint(
    app: FastAPI,
    config: ConsentEndpointConfig | None = None,
    ledger: ComplianceLedger | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ConsentService:
    """Configure state, CORS, and routes on an existing FastAPI app."""

    service = ConsentService(config, ledger=ledger, clock=clock)
    app.state.consent_service = service
    app.include_router(router)
    configure_consent_cors(app, service.config.allowed_origins)
    return service


# Friendly aliases for integration code that prefers shorter names.
ConsentConfig = ConsentEndpointConfig
ConsentEndpoint = ConsentService
ConsentPayload = ConsentRequest
create_router = create_consent_router


# ---------------------------------------------------------------------------
# Synthetic pytest suite — no real people, domains, credentials, or messages.
# ---------------------------------------------------------------------------


def _synthetic_payload() -> dict[str, Any]:
    return {
        "name": "Synthetic Agent",
        "email": "agent@example.test",
        "phone": "+15551234567",
        "role": "Listing Agent",
        "inquiry": "Synthetic inquiry about a fictional property.",
        "smsConsent": {
            "marketing": {
                "granted": False,
                "disclosure": "Synthetic marketing disclosure.",
            },
            "transactional": {
                "granted": False,
                "disclosure": "Synthetic transactional disclosure.",
            },
            "recordedAt": "2026-12-03T12:00:00Z",
        },
        "submittedAt": "2026-12-03T12:00:00Z",
        "source": "compliance_site_property_inquiry",
    }


def _test_service(
    tmp_path: Path,
    **overrides: Any,
) -> tuple[ConsentService, ComplianceLedger]:
    ledger = ComplianceLedger(tmp_path / "sms_compliance.db")
    settings: dict[str, Any] = {
        "db_path": ledger.path,
        "allowed_origins": ("https://compliance.example",),
        "ip_per_10_minutes": 100,
        "ip_per_day": 1_000,
        "phone_per_hour": 100,
        "phone_per_day": 1_000,
    }
    settings.update(overrides)
    config = ConsentEndpointConfig(**settings)
    service = ConsentService(
        config,
        ledger=ledger,
        clock=lambda: datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
    )
    return service, ledger


def _test_client(service: ConsentService):
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(create_consent_router(service))
    return TestClient(app)


def _post_payload(
    client: Any,
    payload: dict[str, Any],
    *,
    origin: str | None = None,
) -> Any:
    headers = {"Origin": origin} if origin else {}
    return client.post("/v1/sms-consent", json=payload, headers=headers)


def test_inquiry_without_sms_consent_is_accepted(tmp_path):
    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    response = _post_payload(client, payload)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["smsConsent"] == {"marketing": False, "transactional": False}
    assert payload["email"] not in response.text
    assert payload["phone"] not in response.text
    assert service.event_count() == 1
    assert ledger.get_contact(payload["phone"]) is None
    assert service.get_scopes(payload["phone"]) == {}


def test_only_checked_program_scope_is_updated(tmp_path):
    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    payload["smsConsent"]["marketing"]["granted"] = True
    response = _post_payload(client, payload)
    assert response.status_code == 200
    assert response.json()["smsConsent"] == {
        "marketing": True,
        "transactional": False,
    }
    scopes = service.get_scopes(payload["phone"])
    assert set(scopes) == {"marketing"}
    assert scopes["marketing"]["effective"] is True
    contact = ledger.get_contact(payload["phone"])
    assert contact is not None and contact.sms_permitted is True


def test_unchecked_program_does_not_overwrite_existing_scope(tmp_path):
    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    payload["smsConsent"]["marketing"]["granted"] = True
    assert _post_payload(client, payload).status_code == 200

    no_consent = _synthetic_payload()
    assert _post_payload(client, no_consent).status_code == 200
    assert set(service.get_scopes(payload["phone"])) == {"marketing"}

    no_consent["smsConsent"]["transactional"]["granted"] = True
    assert _post_payload(client, no_consent).status_code == 200
    scopes = service.get_scopes(payload["phone"])
    assert set(scopes) == {"marketing", "transactional"}
    assert scopes["marketing"]["effective"] is True
    assert scopes["transactional"]["effective"] is True


def test_dnc_hold_is_never_lifted(tmp_path):
    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    ledger.suppress(
        payload["phone"],
        reason="STOP",
        source="inbound_STOP",
        now=datetime(2026, 12, 3, 11, 0, tzinfo=UTC),
    )
    payload["smsConsent"]["marketing"]["granted"] = True
    payload["smsConsent"]["transactional"]["granted"] = True
    response = _post_payload(client, payload)
    assert response.status_code == 200
    assert response.json()["smsConsent"] == {
        "marketing": False,
        "transactional": False,
    }
    assert ledger.is_suppressed(payload["phone"]) is True
    contact = ledger.get_contact(payload["phone"])
    assert contact is not None and contact.sms_permitted is False
    scopes = service.get_scopes(payload["phone"])
    assert set(scopes) == {"marketing", "transactional"}
    assert all(scope["granted"] for scope in scopes.values())
    assert all(not scope["effective"] for scope in scopes.values())
    assert all(scope["blocked_reason"] == "dnc" for scope in scopes.values())


def test_boolean_program_choices_are_accepted(tmp_path):
    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    payload["smsConsent"]["marketing"] = True
    payload["smsConsent"]["transactional"] = False
    response = _post_payload(client, payload)
    assert response.status_code == 200
    assert response.json()["smsConsent"] == {
        "marketing": True,
        "transactional": False,
    }
    assert set(service.get_scopes(payload["phone"])) == {"marketing"}


def test_existing_opt_out_source_is_not_lifted(tmp_path):
    from engine.sms_gateway import SMSContact

    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    ledger.upsert_contact(
        SMSContact(
            phone=payload["phone"],
            timezone="America/New_York",
            sms_permitted=False,
            consent_source="manual_opt_out",
        ),
        now=datetime(2026, 12, 3, 11, 0, tzinfo=UTC),
    )
    payload["smsConsent"]["marketing"]["granted"] = True
    response = _post_payload(client, payload)
    assert response.status_code == 200
    assert response.json()["smsConsent"]["marketing"] is False
    contact = ledger.get_contact(payload["phone"])
    assert contact is not None and contact.sms_permitted is False


def test_scope_view_reflects_an_external_stop(tmp_path):
    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    payload["smsConsent"]["marketing"]["granted"] = True
    assert _post_payload(client, payload).status_code == 200
    assert service.get_scopes(payload["phone"])["marketing"]["effective"] is True

    ledger.suppress(
        payload["phone"],
        reason="STOP",
        source="inbound_STOP",
        now=datetime(2026, 12, 3, 13, 0, tzinfo=UTC),
    )
    scope = service.get_scopes(payload["phone"])["marketing"]
    assert scope["effective"] is False
    assert scope["blocked_reason"] == "dnc"
    assert service.has_consent(payload["phone"], "marketing") is False


def test_null_sms_consent_is_an_inquiry_without_sms(tmp_path):
    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    payload["smsConsent"] = None
    response = _post_payload(client, payload)
    assert response.status_code == 200
    assert response.json()["smsConsent"] == {
        "marketing": False,
        "transactional": False,
    }
    assert ledger.get_contact(payload["phone"]) is None


def test_stop_marker_without_dnc_row_is_still_a_hold(tmp_path):
    import sqlite3

    service, ledger = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    ledger.suppress(
        payload["phone"],
        reason="STOP",
        source="inbound_STOP",
        now=datetime(2026, 12, 3, 11, 0, tzinfo=UTC),
    )
    with sqlite3.connect(ledger.path) as db:
        db.execute("DELETE FROM dnc WHERE phone=?", (payload["phone"],))
    payload["smsConsent"]["marketing"]["granted"] = True
    response = _post_payload(client, payload)
    assert response.status_code == 200
    assert response.json()["smsConsent"]["marketing"] is False
    contact = ledger.get_contact(payload["phone"])
    assert contact is not None and contact.sms_permitted is False


def test_invalid_or_missing_phone_for_sms_is_rejected(tmp_path):
    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    invalid = _synthetic_payload()
    invalid["phone"] = "+123"
    assert _post_payload(client, invalid).status_code == 422

    missing = _synthetic_payload()
    missing["phone"] = None
    missing["smsConsent"]["marketing"]["granted"] = True
    assert _post_payload(client, missing).status_code == 422
    assert service.event_count() == 0


def test_naive_submitted_at_is_rejected_without_echoing_pii(tmp_path):
    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    payload["submittedAt"] = "2026-12-03T12:00:00"
    response = _post_payload(client, payload)
    assert response.status_code == 422
    assert payload["email"] not in response.text
    assert payload["phone"] not in response.text


def test_cors_is_exact_and_preflight_is_supported(tmp_path):
    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()

    denied = _post_payload(client, payload, origin="https://evil.example")
    assert denied.status_code == 403
    assert "access-control-allow-origin" not in denied.headers

    allowed = _post_payload(
        client,
        payload,
        origin="https://compliance.example",
    )
    assert allowed.status_code == 200
    assert allowed.headers["access-control-allow-origin"] == "https://compliance.example"

    preflight = client.options(
        "/v1/sms-consent",
        headers={
            "Origin": "https://compliance.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert preflight.status_code == 204
    assert preflight.headers["access-control-allow-methods"] == "POST, OPTIONS"
    assert preflight.headers["access-control-allow-headers"] == "Content-Type"

    denied_preflight = client.options(
        "/v1/sms-consent",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert denied_preflight.status_code == 403


def test_ip_and_phone_velocity_limits(tmp_path):
    service, _ = _test_service(
        tmp_path,
        ip_per_10_minutes=2,
        ip_per_day=100,
        phone_per_hour=100,
        phone_per_day=1_000,
    )
    client = _test_client(service)
    payload = _synthetic_payload()
    assert _post_payload(client, payload).status_code == 200
    assert _post_payload(client, payload).status_code == 200
    limited = _post_payload(client, payload)
    assert limited.status_code == 429
    assert int(limited.headers["retry-after"]) >= 1

    phone_service, _ = _test_service(
        tmp_path / "phone-limit",
        ip_per_10_minutes=100,
        phone_per_hour=1,
        phone_per_day=100,
    )
    phone_client = _test_client(phone_service)
    assert _post_payload(phone_client, payload).status_code == 200
    assert _post_payload(phone_client, payload).status_code == 429


def test_consent_events_are_append_only(tmp_path):
    import sqlite3

    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    response = _post_payload(client, _synthetic_payload())
    event_id = response.json()["eventId"]
    with sqlite3.connect(service.db_path) as db:
        try:
            db.execute(
                "UPDATE consent_events SET name='Changed' WHERE event_id=?",
                (event_id,),
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("UPDATE should have been blocked")
        try:
            db.execute(
                "DELETE FROM consent_events WHERE event_id=?",
                (event_id,),
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("DELETE should have been blocked")


def test_payload_hash_and_no_pii_logs(tmp_path, caplog):
    import logging

    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    payload = _synthetic_payload()
    with caplog.at_level(logging.INFO, logger="engine.consent_endpoint"):
        response = _post_payload(client, payload)
    assert response.status_code == 200
    event = service.get_event(response.json()["eventId"])
    assert event is not None
    digest = hashlib.sha256(event["payload_json"].encode("utf-8")).hexdigest()
    assert digest == event["payload_sha256"]
    assert payload["email"] not in caplog.text
    assert payload["phone"] not in caplog.text


def test_malformed_json_returns_clean_error(tmp_path):
    service, _ = _test_service(tmp_path)
    client = _test_client(service)
    response = client.post(
        "/v1/sms-consent",
        content=b'{"name":',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert "Traceback" not in response.text
    assert response.json()["message"] == "Invalid JSON payload."


def test_env_origins_are_parsed(monkeypatch, tmp_path):
    monkeypatch.setenv("ALLOWED_CONSENT_ORIGINS", "https://one.example, https://two.example/")
    monkeypatch.setenv("CONSENT_DB_PATH", str(tmp_path / "consent.db"))
    config = ConsentEndpointConfig.from_env()
    assert config.allowed_origins == (
        "https://one.example",
        "https://two.example",
    )


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
