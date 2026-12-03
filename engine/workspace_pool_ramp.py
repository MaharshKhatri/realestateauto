"""Ten-inbox Gmail/Workspace routing, commissioning, and reputation controls.

This module is a self-contained drop-in beside ``engine/sms_gateway.py``.  It
contains both the production implementation and a synthetic pytest suite.

Run the embedded suite with::

    pytest -q engine/workspace_pool_ramp.py

Production imports do not require pytest.  The default mailbox addresses use
reserved ``.example`` domains and contain no real people, credentials, or PII.
Replace them with deployment configuration before enabling live outreach.
"""

from __future__ import annotations

import random
import re
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

COMMISSIONING_LADDER: tuple[int, ...] = (
    5,
    6,
    8,
    10,
    12,
    14,
    16,
    20,
    23,
    25,
    28,
    30,
    33,
    36,
    40,
)
DAILY_LADDER = COMMISSIONING_LADDER
DAILY_SEND_LADDER = COMMISSIONING_LADDER
RAMP_LADDER = COMMISSIONING_LADDER
LADDER = COMMISSIONING_LADDER
BUSINESS_START = time(9, 0)
BUSINESS_END = time(17, 0)
MIN_JITTER_SECONDS = 8 * 60
MAX_JITTER_SECONDS = 14 * 60
PRIMARY_POOL_ID = "primary"
DOMAIN_A = "domain-a.example"
DOMAIN_B = "domain-b.example"
DOMAIN_C = "domain-c.example"
EXISTING_GMAIL_DOMAIN = "gmail-existing.example"
PRIMARY_DOMAIN = "live-negotiations.example"
COUNTED_CATEGORIES = frozenset({"sent", "soft_bounce", "hard_bounce", "complaint"})


class Market(str, Enum):
    CINCINNATI = "cincinnati"
    INDIANAPOLIS = "indianapolis"
    COLUMBUS = "columbus"


MARKET_TIMEZONES = {
    Market.CINCINNATI: "America/New_York",
    Market.INDIANAPOLIS: "America/Indiana/Indianapolis",
    Market.COLUMBUS: "America/New_York",
}
MARKET_DOMAIN_GROUP = {
    Market.CINCINNATI: "A",
    Market.INDIANAPOLIS: "B",
    Market.COLUMBUS: "C",
}
DOMAIN_GROUP_MARKET = {
    "A": Market.CINCINNATI,
    "B": Market.INDIANAPOLIS,
    "C": Market.COLUMBUS,
}


class PoolConfigurationError(ValueError):
    """The mailbox pool configuration is unsafe or inconsistent."""


class UnknownPoolError(KeyError):
    """The requested pool is not present in the registry."""


class RecipientSuppressed(RuntimeError):
    """The recipient has a durable hard-bounce or complaint suppression."""


def _as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise TypeError("now must be a datetime")
    if value.tzinfo is None:
        raise ValueError("Datetimes must be timezone-aware")
    return value.astimezone(UTC)


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Stored datetimes must be timezone-aware")
    return parsed.astimezone(UTC)


def _is_business_day(value: date) -> bool:
    return value.weekday() < 5


def _next_business_day(value: date) -> date:
    while not _is_business_day(value):
        value += timedelta(days=1)
    return value


def _business_days_inclusive(start: date, end: date) -> int:
    """Count Monday–Friday dates in the closed interval [start, end]."""

    if end < start:
        return 0
    total_days = (end - start).days + 1
    weeks, remainder = divmod(total_days, 7)
    count = weeks * 5
    for offset in range(remainder):
        if _is_business_day(start + timedelta(days=weeks * 7 + offset)):
            count += 1
    return count


def _business_days_after(start: date, end: date) -> int:
    """Count business days in (start, end]."""

    if end <= start:
        return 0
    return _business_days_inclusive(start + timedelta(days=1), end)


def normalize_market(market: Market | str) -> Market:
    if isinstance(market, Market):
        return market
    key = re.sub(r"[^a-z]+", "_", str(market).strip().lower()).strip("_")
    aliases = {
        "cincinnati": Market.CINCINNATI,
        "cincinnati_oh": Market.CINCINNATI,
        "cincy": Market.CINCINNATI,
        "indianapolis": Market.INDIANAPOLIS,
        "indianapolis_in": Market.INDIANAPOLIS,
        "indy": Market.INDIANAPOLIS,
        "columbus": Market.COLUMBUS,
        "columbus_oh": Market.COLUMBUS,
    }
    try:
        return aliases[key]
    except KeyError as exc:
        raise ValueError(f"Unknown market: {market!r}") from exc


def normalize_recipient(recipient: str | None) -> str:
    return str(recipient or "").strip().lower()


def classify_outcome(status: str, bounce_type: str | None = None) -> str:
    """Map provider-specific outcomes to the reputation ledger vocabulary."""

    status_key = re.sub(r"[\s-]+", "_", str(status or "").strip().lower())
    bounce_key = re.sub(r"[\s-]+", "_", str(bounce_type or "").strip().lower())

    if bounce_key in {"spam", "complaint", "abuse", "fbl", "feedback_loop"} or status_key in {
        "spam",
        "spam_complaint",
        "complaint",
        "complained",
        "abuse",
        "feedback_loop",
    }:
        return "complaint"
    if (
        bounce_key in {"hard", "permanent", "permanent_failure"}
        or status_key
        in {
            "hard",
            "hard_bounce",
            "hard_bounced",
            "permanent_bounce",
            "permanent_failure",
            "bounced_hard",
        }
        or (status_key in {"bounce", "bounced"} and bounce_key != "soft")
    ):
        return "hard_bounce"
    if bounce_key in {"soft", "temporary", "transient", "deferred"} or status_key in {
        "soft",
        "soft_bounce",
        "soft_bounced",
        "temporary_bounce",
        "temporary_failure",
        "deferred",
    }:
        return "soft_bounce"
    if status_key in {
        "accepted",
        "delivered",
        "ok",
        "queued",
        "sent",
        "submitted",
        "success",
    }:
        return "sent"
    if status_key in {"cancelled", "canceled", "failed", "failure", "not_sent"}:
        return "failed"
    return "other"


@dataclass(frozen=True, slots=True)
class MailboxConfig:
    pool_id: str
    address: str
    domain: str
    provider: str
    workspace: bool = False
    domain_group: str | None = None
    market_affinity: Market | str | None = None
    timezone: str = "America/New_York"
    commissioned_on: date | None = None
    daily_cap: int = 40
    active: bool = True
    reserved: bool = False

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", self.pool_id):
            raise PoolConfigurationError(f"Invalid pool_id: {self.pool_id!r}")
        if "@" not in self.address or self.address.startswith("@"):
            raise PoolConfigurationError(f"Invalid mailbox address for {self.pool_id}")
        if not self.domain or "/" in self.domain or " " in self.domain:
            raise PoolConfigurationError(f"Invalid domain for {self.pool_id}")
        if self.provider not in {"gmail", "google_workspace"}:
            raise PoolConfigurationError(f"Invalid provider for {self.pool_id}")
        if self.workspace and self.provider != "google_workspace":
            raise PoolConfigurationError("Workspace mailboxes must use google_workspace")
        if self.domain_group not in {None, "A", "B", "C"}:
            raise PoolConfigurationError("domain_group must be A, B, C, or None")
        if self.workspace and self.domain_group is None:
            raise PoolConfigurationError("Workspace mailboxes require a domain group")
        if self.workspace and self.commissioned_on is None:
            raise PoolConfigurationError("Workspace mailboxes require commissioned_on")
        if isinstance(self.commissioned_on, datetime):
            object.__setattr__(self, "commissioned_on", self.commissioned_on.date())
        elif isinstance(self.commissioned_on, str):
            object.__setattr__(self, "commissioned_on", date.fromisoformat(self.commissioned_on))
        if self.market_affinity is not None:
            object.__setattr__(self, "market_affinity", normalize_market(self.market_affinity))
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise PoolConfigurationError(
                f"Unknown IANA timezone for {self.pool_id}: {self.timezone!r}"
            ) from exc
        if self.daily_cap < 0:
            raise PoolConfigurationError("daily_cap cannot be negative")
        if self.reserved and self.pool_id != PRIMARY_POOL_ID:
            raise PoolConfigurationError("Only the primary pool can be reserved")


@dataclass(frozen=True, slots=True, eq=False)
class MailboxSelection:
    pool_id: str
    address: str
    domain: str
    market: Market
    recipient: str | None
    recipient_timezone: str
    live_reply: bool
    ladder_step: int | None
    daily_cap: int
    sent_today: int
    not_before: datetime
    routing: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pool_id": self.pool_id,
            "address": self.address,
            "domain": self.domain,
            "market": self.market.value,
            "recipient": self.recipient,
            "recipient_timezone": self.recipient_timezone,
            "live_reply": self.live_reply,
            "ladder_step": self.ladder_step,
            "daily_cap": self.daily_cap,
            "sent_today": self.sent_today,
            "not_before": self.not_before.isoformat(),
            "routing": self.routing,
        }

    def __str__(self) -> str:
        return self.pool_id

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.pool_id == other
        if isinstance(other, MailboxSelection):
            return self.to_dict() == other.to_dict()
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.pool_id)

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def __iter__(self):
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def keys(self):
        return self.to_dict().keys()

    def values(self):
        return self.to_dict().values()

    def items(self):
        return self.to_dict().items()


def default_mailbox_configs() -> tuple[MailboxConfig, ...]:
    """Return the ten outreach inboxes plus the reserved primary mailbox."""

    commissioned = date(2026, 12, 1)
    configs: list[MailboxConfig] = [
        MailboxConfig(
            pool_id=f"pool{index}",
            address=f"pool{index}@{EXISTING_GMAIL_DOMAIN}",
            domain=EXISTING_GMAIL_DOMAIN,
            provider="gmail",
            daily_cap=40,
        )
        for index in range(1, 5)
    ]
    configs.extend(
        [
            MailboxConfig(
                pool_id="pool5",
                address=f"cincinnati-1@{DOMAIN_A}",
                domain=DOMAIN_A,
                provider="google_workspace",
                workspace=True,
                domain_group="A",
                market_affinity=Market.CINCINNATI,
                timezone=MARKET_TIMEZONES[Market.CINCINNATI],
                commissioned_on=commissioned,
            ),
            MailboxConfig(
                pool_id="pool6",
                address=f"cincinnati-2@{DOMAIN_A}",
                domain=DOMAIN_A,
                provider="google_workspace",
                workspace=True,
                domain_group="A",
                market_affinity=Market.CINCINNATI,
                timezone=MARKET_TIMEZONES[Market.CINCINNATI],
                commissioned_on=commissioned,
            ),
            MailboxConfig(
                pool_id="pool7",
                address=f"indianapolis-1@{DOMAIN_B}",
                domain=DOMAIN_B,
                provider="google_workspace",
                workspace=True,
                domain_group="B",
                market_affinity=Market.INDIANAPOLIS,
                timezone=MARKET_TIMEZONES[Market.INDIANAPOLIS],
                commissioned_on=commissioned,
            ),
            MailboxConfig(
                pool_id="pool8",
                address=f"indianapolis-2@{DOMAIN_B}",
                domain=DOMAIN_B,
                provider="google_workspace",
                workspace=True,
                domain_group="B",
                market_affinity=Market.INDIANAPOLIS,
                timezone=MARKET_TIMEZONES[Market.INDIANAPOLIS],
                commissioned_on=commissioned,
            ),
            MailboxConfig(
                pool_id="pool9",
                address=f"columbus-1@{DOMAIN_C}",
                domain=DOMAIN_C,
                provider="google_workspace",
                workspace=True,
                domain_group="C",
                market_affinity=Market.COLUMBUS,
                timezone=MARKET_TIMEZONES[Market.COLUMBUS],
                commissioned_on=commissioned,
            ),
            MailboxConfig(
                pool_id="pool10",
                address=f"columbus-2@{DOMAIN_C}",
                domain=DOMAIN_C,
                provider="google_workspace",
                workspace=True,
                domain_group="C",
                market_affinity=Market.COLUMBUS,
                timezone=MARKET_TIMEZONES[Market.COLUMBUS],
                commissioned_on=commissioned,
            ),
            MailboxConfig(
                pool_id=PRIMARY_POOL_ID,
                address=f"primary@{PRIMARY_DOMAIN}",
                domain=PRIMARY_DOMAIN,
                provider="gmail",
                daily_cap=0,
                active=True,
                reserved=True,
            ),
        ]
    )
    return tuple(configs)


class WorkspacePoolRamp:
    """SQLite-backed ten-inbox router and reputation governor."""

    def __init__(
        self,
        db_path: str | Path,
        mailboxes: Sequence[MailboxConfig] | None = None,
        clock: Callable[[], datetime] | None = None,
        rng: random.Random | None = None,
        commissioned_on: date | str | None = None,
        start_date: date | str | None = None,
    ) -> None:
        if commissioned_on is not None and start_date is not None:
            raise PoolConfigurationError("Provide only one of commissioned_on or start_date")
        ladder_start = commissioned_on if commissioned_on is not None else start_date
        if isinstance(ladder_start, datetime):
            ladder_start = ladder_start.date()
        elif isinstance(ladder_start, str):
            ladder_start = date.fromisoformat(ladder_start)
        configs = tuple(mailboxes) if mailboxes is not None else default_mailbox_configs()
        if ladder_start is not None:
            configs = tuple(
                replace(mailbox, commissioned_on=ladder_start) if mailbox.workspace else mailbox
                for mailbox in configs
            )
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.mailboxes = configs
        self.clock = clock or (lambda: datetime.now(UTC))
        self.rng = rng or random.SystemRandom()
        self._by_id: dict[str, MailboxConfig] = {}
        for mailbox in self.mailboxes:
            if mailbox.pool_id in self._by_id:
                raise PoolConfigurationError(f"Duplicate pool_id: {mailbox.pool_id}")
            self._by_id[mailbox.pool_id] = mailbox
        if PRIMARY_POOL_ID not in self._by_id:
            raise PoolConfigurationError("The reserved primary mailbox is required")
        self._initialize()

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
                CREATE TABLE IF NOT EXISTS mailbox_state (
                    pool_id TEXT PRIMARY KEY,
                    next_send_at TEXT,
                    last_recipient TEXT NOT NULL DEFAULT '',
                    last_selected_at TEXT,
                    paused INTEGER NOT NULL DEFAULT 0,
                    pause_reason TEXT NOT NULL DEFAULT '',
                    paused_at TEXT,
                    prior_step INTEGER,
                    resume_step INTEGER,
                    resume_date TEXT,
                    domain_prior_step INTEGER,
                    domain_paused_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS domain_state (
                    domain TEXT PRIMARY KEY,
                    paused INTEGER NOT NULL DEFAULT 0,
                    pause_reason TEXT NOT NULL DEFAULT '',
                    paused_at TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS send_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pool_id TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    recipient TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL,
                    status TEXT NOT NULL,
                    bounce_type TEXT NOT NULL DEFAULT '',
                    message_id TEXT,
                    occurred_at TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    live_reply INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_send_events_pool_id
                    ON send_events(pool_id, id);
                CREATE INDEX IF NOT EXISTS idx_send_events_domain_id
                    ON send_events(domain, id);
                CREATE INDEX IF NOT EXISTS idx_send_events_message_id
                    ON send_events(message_id);
                CREATE TABLE IF NOT EXISTS daily_mailbox_metrics (
                    pool_id TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    sends INTEGER NOT NULL DEFAULT 0,
                    new_outreach_sends INTEGER NOT NULL DEFAULT 0,
                    hard_bounces INTEGER NOT NULL DEFAULT 0,
                    complaints INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (pool_id, local_date)
                );
                CREATE TABLE IF NOT EXISTS daily_domain_metrics (
                    domain TEXT NOT NULL,
                    local_date TEXT NOT NULL,
                    sends INTEGER NOT NULL DEFAULT 0,
                    new_outreach_sends INTEGER NOT NULL DEFAULT 0,
                    hard_bounces INTEGER NOT NULL DEFAULT 0,
                    complaints INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (domain, local_date)
                );
                CREATE TABLE IF NOT EXISTS suppressed_recipients (
                    recipient TEXT PRIMARY KEY,
                    reason TEXT NOT NULL,
                    source_pool TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pause_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    scope_type TEXT NOT NULL,
                    scope_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    paused_at TEXT NOT NULL,
                    prior_step INTEGER,
                    resumed_at TEXT
                );
                """
            )
            self._migrate_schema(db)

    @staticmethod
    def _migrate_schema(db: sqlite3.Connection) -> None:
        """Add columns introduced after the first drop-in release."""

        send_columns = {row["name"] for row in db.execute("PRAGMA table_info(send_events)")}
        if "live_reply" not in send_columns:
            db.execute("ALTER TABLE send_events ADD COLUMN live_reply INTEGER NOT NULL DEFAULT 0")
        for table in ("daily_mailbox_metrics", "daily_domain_metrics"):
            columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            if "new_outreach_sends" not in columns:
                db.execute(
                    f"ALTER TABLE {table} ADD COLUMN new_outreach_sends INTEGER NOT NULL DEFAULT 0"
                )
                db.execute(f"UPDATE {table} SET new_outreach_sends=sends")

    def _now(self) -> datetime:
        return _as_utc(self.clock())

    def _mailbox(self, pool_id: str) -> MailboxConfig:
        try:
            return self._by_id[pool_id]
        except KeyError as exc:
            raise UnknownPoolError(f"Unknown pool_id: {pool_id!r}") from exc

    def _local_date(self, mailbox: MailboxConfig, now: datetime) -> date:
        return now.astimezone(ZoneInfo(mailbox.timezone)).date()

    def _ensure_mailbox_state(self, db: sqlite3.Connection, pool_id: str, now: datetime) -> None:
        db.execute(
            """
            INSERT OR IGNORE INTO mailbox_state(pool_id, updated_at)
            VALUES (?, ?)
            """,
            (pool_id, now.isoformat()),
        )

    def _ensure_domain_state(self, db: sqlite3.Connection, domain: str, now: datetime) -> None:
        db.execute(
            """
            INSERT OR IGNORE INTO domain_state(domain, updated_at)
            VALUES (?, ?)
            """,
            (domain, now.isoformat()),
        )

    def _mailbox_state(self, pool_id: str, now: datetime | None = None) -> dict[str, Any]:
        now = now or self._now()
        with self._db() as db:
            self._ensure_mailbox_state(db, pool_id, now)
            row = db.execute("SELECT * FROM mailbox_state WHERE pool_id=?", (pool_id,)).fetchone()
        return dict(row)

    def _domain_state(self, domain: str, now: datetime | None = None) -> dict[str, Any]:
        now = now or self._now()
        with self._db() as db:
            self._ensure_domain_state(db, domain, now)
            row = db.execute("SELECT * FROM domain_state WHERE domain=?", (domain,)).fetchone()
        return dict(row)

    def ladder_step(self, pool_id: str, now: datetime) -> int | None:
        """Return the 1–15 commissioning step; 0 means no new outreach today."""

        mailbox = self._mailbox(pool_id)
        if not mailbox.workspace:
            return None
        now = _as_utc(now)
        local_date = self._local_date(mailbox, now)
        if not _is_business_day(local_date):
            return 0

        state = self._mailbox_state(pool_id, now)
        if state["resume_step"] is not None and state["resume_date"]:
            resume_date = date.fromisoformat(state["resume_date"])
            if local_date < resume_date:
                return 0
            return min(
                len(COMMISSIONING_LADDER),
                int(state["resume_step"]) + _business_days_after(resume_date, local_date),
            )

        start = mailbox.commissioned_on
        if start is None or local_date < start:
            return 0
        first_business_day = _next_business_day(start)
        if local_date < first_business_day:
            return 0
        return min(
            len(COMMISSIONING_LADDER),
            _business_days_inclusive(first_business_day, local_date),
        )

    def current_daily_cap(self, pool_id: str, now: datetime) -> int:
        """Return today's effective cap for newly initiated outreach."""

        mailbox = self._mailbox(pool_id)
        now = _as_utc(now)
        if mailbox.reserved:
            return 0
        if not _is_business_day(self._local_date(mailbox, now)):
            return 0
        state = self._mailbox_state(pool_id, now)
        if state["paused"]:
            return 0
        if self._domain_state(mailbox.domain, now)["paused"]:
            return 0
        if not mailbox.workspace:
            return mailbox.daily_cap
        step = self.ladder_step(pool_id, now)
        if not step:
            return 0
        return COMMISSIONING_LADDER[step - 1]

    def sent_today(self, pool_id: str, now: datetime) -> int:
        """Count newly initiated sends; live replies never consume the ramp."""

        mailbox = self._mailbox(pool_id)
        now = _as_utc(now)
        local_date = self._local_date(mailbox, now).isoformat()
        with self._db() as db:
            row = db.execute(
                """
                SELECT new_outreach_sends FROM daily_mailbox_metrics
                WHERE pool_id=? AND local_date=?
                """,
                (pool_id, local_date),
            ).fetchone()
        return int(row["new_outreach_sends"]) if row else 0

    def is_recipient_suppressed(self, recipient: str) -> bool:
        normalized = normalize_recipient(recipient)
        if not normalized:
            return False
        with self._db() as db:
            row = db.execute(
                "SELECT 1 FROM suppressed_recipients WHERE recipient=?",
                (normalized,),
            ).fetchone()
        return row is not None

    def suppress_recipient(
        self,
        recipient: str,
        reason: str,
        source_pool: str,
        now: datetime | None = None,
    ) -> None:
        normalized = normalize_recipient(recipient)
        if not normalized:
            raise ValueError("A recipient is required for suppression")
        now = _as_utc(now or self._now())
        with self._db() as db:
            db.execute(
                """
                INSERT INTO suppressed_recipients(recipient, reason, source_pool, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(recipient) DO UPDATE SET
                    reason=excluded.reason,
                    source_pool=excluded.source_pool,
                    created_at=excluded.created_at
                """,
                (normalized, reason, source_pool, now.isoformat()),
            )

    def _candidate_groups(
        self, market: Market
    ) -> tuple[tuple[str, tuple[MailboxConfig, ...]], ...]:
        affinity_group = MARKET_DOMAIN_GROUP[market]
        workspace = [
            mailbox
            for mailbox in self.mailboxes
            if mailbox.workspace and mailbox.active and not mailbox.reserved
        ]
        existing = [
            mailbox
            for mailbox in self.mailboxes
            if not mailbox.workspace and mailbox.active and not mailbox.reserved
        ]
        return (
            (
                "affinity",
                tuple(
                    sorted(
                        (
                            mailbox
                            for mailbox in workspace
                            if mailbox.domain_group == affinity_group
                        ),
                        key=lambda mailbox: mailbox.pool_id,
                    )
                ),
            ),
            (
                "workspace_spillover",
                tuple(
                    sorted(
                        (
                            mailbox
                            for mailbox in workspace
                            if mailbox.domain_group != affinity_group
                        ),
                        key=lambda mailbox: mailbox.pool_id,
                    )
                ),
            ),
            (
                "existing_gmail_fallback",
                tuple(sorted(existing, key=lambda mailbox: mailbox.pool_id)),
            ),
        )

    def select_next_mailbox(
        self,
        market: Market | str,
        now: datetime,
        recipient_timezone: str | None = None,
        recipient: str | None = None,
        live_reply: bool = False,
    ) -> MailboxSelection | None:
        """Select a healthy mailbox, or return None when no send is permitted.

        New outreach is limited to 09:00–17:00 recipient-local time on business
        days.  Live replies bypass commissioning, weekend, business-hour,
        jitter, and pause restrictions, but never a recipient suppression.
        """

        now = _as_utc(now)
        normalized_market = normalize_market(market)
        if isinstance(recipient_timezone, ZoneInfo):
            zone = recipient_timezone
            zone_name = str(recipient_timezone)
        else:
            # Accept the recipient as the third positional argument as a
            # convenience while keeping recipient_timezone keyword-compatible.
            if recipient_timezone and "@" in recipient_timezone:
                if recipient is None:
                    recipient, recipient_timezone = recipient_timezone, None
                elif "@" not in recipient:
                    recipient, recipient_timezone = recipient_timezone, recipient
            zone_name = recipient_timezone or MARKET_TIMEZONES[normalized_market]
            try:
                zone = ZoneInfo(zone_name)
            except ZoneInfoNotFoundError as exc:
                raise ValueError(f"Unknown recipient IANA timezone: {zone_name!r}") from exc

        normalized_recipient = normalize_recipient(recipient)
        if normalized_recipient and self.is_recipient_suppressed(normalized_recipient):
            return None

        self.auto_resume(now)
        local_now = now.astimezone(zone)
        if not live_reply:
            if not _is_business_day(local_now.date()):
                return None
            if not BUSINESS_START <= local_now.time() < BUSINESS_END:
                return None

        for routing, candidates in self._candidate_groups(normalized_market):
            eligible: list[tuple[int, datetime, str, MailboxConfig, dict[str, Any]]] = []
            for mailbox in candidates:
                state = self._mailbox_state(mailbox.pool_id, now)
                domain_state = self._domain_state(mailbox.domain, now)
                next_send_at = (
                    _parse_datetime(state["next_send_at"])
                    if state["next_send_at"]
                    else datetime.min.replace(tzinfo=UTC)
                )
                cap = self.current_daily_cap(mailbox.pool_id, now)
                sent = self.sent_today(mailbox.pool_id, now)
                if not live_reply:
                    if state["paused"] or domain_state["paused"]:
                        continue
                    if next_send_at > now:
                        continue
                    if cap <= 0 or sent >= cap:
                        continue
                eligible.append((sent, next_send_at, mailbox.pool_id, mailbox, state))

            if not eligible:
                continue
            eligible.sort(key=lambda item: (item[0], item[1], item[2]))
            _, next_send_at, _, mailbox, _ = eligible[0]
            cap = self.current_daily_cap(mailbox.pool_id, now)
            sent = self.sent_today(mailbox.pool_id, now)
            dispatch_not_before = max(now, next_send_at)
            with self._db() as db:
                self._ensure_mailbox_state(db, mailbox.pool_id, now)
                if live_reply:
                    db.execute(
                        """
                        UPDATE mailbox_state
                        SET last_recipient=?, last_selected_at=?, updated_at=?
                        WHERE pool_id=?
                        """,
                        (
                            normalized_recipient,
                            now.isoformat(),
                            now.isoformat(),
                            mailbox.pool_id,
                        ),
                    )
                else:
                    # Reserve the mailbox's next dispatch slot now so two
                    # callers cannot select the same inbox inside its jitter
                    # window, even before an outcome has been recorded.
                    reserved_until = now + timedelta(
                        seconds=self.rng.uniform(MIN_JITTER_SECONDS, MAX_JITTER_SECONDS)
                    )
                    db.execute(
                        """
                        UPDATE mailbox_state
                        SET last_recipient=?, last_selected_at=?,
                            next_send_at=?, updated_at=?
                        WHERE pool_id=?
                        """,
                        (
                            normalized_recipient,
                            now.isoformat(),
                            reserved_until.isoformat(),
                            now.isoformat(),
                            mailbox.pool_id,
                        ),
                    )
            return MailboxSelection(
                pool_id=mailbox.pool_id,
                address=mailbox.address,
                domain=mailbox.domain,
                market=normalized_market,
                recipient=normalized_recipient or None,
                recipient_timezone=zone_name,
                live_reply=live_reply,
                ladder_step=self.ladder_step(mailbox.pool_id, now),
                daily_cap=cap,
                sent_today=sent,
                not_before=now if live_reply else dispatch_not_before,
                routing="live_reply" if live_reply else routing,
            )
        return None

    def _rolling_metrics(
        self,
        pool_id: str | None = None,
        domain: str | None = None,
        limit: int = 50,
    ) -> dict[str, int | float]:
        if (pool_id is None) == (domain is None):
            raise ValueError("Provide exactly one of pool_id or domain")
        if not 1 <= limit <= 10_000:
            raise ValueError("limit is outside the safe range")
        column = "pool_id" if pool_id is not None else "domain"
        value = pool_id if pool_id is not None else domain
        placeholders = ",".join("?" for _ in COUNTED_CATEGORIES)
        with self._db() as db:
            rows = db.execute(
                f"""
                SELECT category, COUNT(*) AS count
                FROM (
                    SELECT category FROM send_events
                    WHERE {column}=? AND category IN ({placeholders})
                    ORDER BY id DESC
                    LIMIT ?
                )
                GROUP BY category
                """,
                (value, *sorted(COUNTED_CATEGORIES), limit),
            ).fetchall()
        counts = {row["category"]: int(row["count"]) for row in rows}
        sends = sum(counts.values())
        hard = counts.get("hard_bounce", 0)
        complaints = counts.get("complaint", 0)
        return {
            "sends": sends,
            "hard_bounces": hard,
            "complaints": complaints,
            "hard_bounce_rate": (hard / sends) if sends else 0.0,
        }

    def rolling_metrics(
        self,
        pool_id: str | None = None,
        domain: str | None = None,
        limit: int = 50,
    ) -> dict[str, int | float]:
        return self._rolling_metrics(pool_id=pool_id, domain=domain, limit=limit)

    def _step_for_pause(self, pool_id: str, now: datetime) -> int | None:
        """Use Friday's healthy step when a weekend live reply causes a pause."""

        mailbox = self._mailbox(pool_id)
        if not mailbox.workspace:
            return None
        local_date = self._local_date(mailbox, now)
        while not _is_business_day(local_date):
            local_date -= timedelta(days=1)
        reference = datetime.combine(
            local_date,
            time(12, 0),
            tzinfo=ZoneInfo(mailbox.timezone),
        ).astimezone(UTC)
        return self.ladder_step(pool_id, reference)

    def _pause_mailbox(
        self,
        pool_id: str,
        *,
        reason: str,
        now: datetime,
    ) -> bool:
        mailbox = self._mailbox(pool_id)
        if mailbox.reserved:
            return False
        state = self._mailbox_state(pool_id, now)
        if state["paused"]:
            return False
        prior_step = self._step_for_pause(pool_id, now)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._ensure_mailbox_state(db, pool_id, now)
            db.execute(
                """
                UPDATE mailbox_state
                SET paused=1, pause_reason=?, paused_at=?, prior_step=?, updated_at=?
                WHERE pool_id=? AND paused=0
                """,
                (reason, now.isoformat(), prior_step, now.isoformat(), pool_id),
            )
            db.execute(
                """
                INSERT INTO pause_history(
                    scope_type, scope_id, reason, paused_at, prior_step
                ) VALUES ('mailbox', ?, ?, ?, ?)
                """,
                (pool_id, reason, now.isoformat(), prior_step),
            )
            db.execute("COMMIT")
        return True

    def pause_mailbox(
        self,
        pool_id: str,
        reason: str,
        now: datetime | None = None,
    ) -> bool:
        return self._pause_mailbox(
            pool_id,
            reason=reason,
            now=_as_utc(now or self._now()),
        )

    def _pause_domain(
        self,
        domain: str,
        *,
        reason: str,
        now: datetime,
    ) -> bool:
        state = self._domain_state(domain, now)
        if state["paused"]:
            return False
        members = [mailbox for mailbox in self.mailboxes if mailbox.domain == domain]
        member_steps = {
            mailbox.pool_id: self._step_for_pause(mailbox.pool_id, now) for mailbox in members
        }
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._ensure_domain_state(db, domain, now)
            db.execute(
                """
                UPDATE domain_state
                SET paused=1, pause_reason=?, paused_at=?, updated_at=?
                WHERE domain=? AND paused=0
                """,
                (reason, now.isoformat(), now.isoformat(), domain),
            )
            for mailbox in members:
                self._ensure_mailbox_state(db, mailbox.pool_id, now)
                db.execute(
                    """
                    UPDATE mailbox_state
                    SET domain_prior_step=?, domain_paused_at=?, updated_at=?
                    WHERE pool_id=?
                    """,
                    (
                        member_steps[mailbox.pool_id],
                        now.isoformat(),
                        now.isoformat(),
                        mailbox.pool_id,
                    ),
                )
            db.execute(
                """
                INSERT INTO pause_history(
                    scope_type, scope_id, reason, paused_at, prior_step
                ) VALUES ('domain', ?, ?, ?, NULL)
                """,
                (domain, reason, now.isoformat()),
            )
            db.execute("COMMIT")
        return True

    def pause_domain(
        self,
        domain: str,
        reason: str,
        now: datetime | None = None,
    ) -> bool:
        return self._pause_domain(
            domain,
            reason=reason,
            now=_as_utc(now or self._now()),
        )

    def _resume_date_for(self, mailbox: MailboxConfig, now: datetime) -> str:
        local_date = self._local_date(mailbox, now)
        return _next_business_day(local_date).isoformat()

    def auto_resume(self, now: datetime | None = None) -> list[str]:
        """Resume scopes with two clean active days after their pause date."""

        now = _as_utc(now or self._now())
        resumed: list[str] = []
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            paused_mailboxes = db.execute("SELECT * FROM mailbox_state WHERE paused=1").fetchall()
            for row in paused_mailboxes:
                mailbox = self._by_id.get(row["pool_id"])
                if mailbox is None or not row["paused_at"]:
                    continue
                pause_local_date = self._local_date(
                    mailbox, _parse_datetime(row["paused_at"])
                ).isoformat()
                clean_days = db.execute(
                    """
                    SELECT COUNT(*) AS count FROM daily_mailbox_metrics
                    WHERE pool_id=? AND local_date>? AND sends>0
                      AND hard_bounces=0 AND complaints=0
                    """,
                    (row["pool_id"], pause_local_date),
                ).fetchone()["count"]
                if clean_days < 2:
                    continue
                resume_date = self._resume_date_for(mailbox, now)
                prior_step = row["prior_step"]
                db.execute(
                    """
                    UPDATE mailbox_state
                    SET paused=0, pause_reason='', paused_at=NULL,
                        resume_step=?, resume_date=?, updated_at=?
                    WHERE pool_id=?
                    """,
                    (
                        int(prior_step) if prior_step is not None else None,
                        resume_date,
                        now.isoformat(),
                        row["pool_id"],
                    ),
                )
                db.execute(
                    """
                    UPDATE pause_history SET resumed_at=?
                    WHERE scope_type='mailbox' AND scope_id=?
                      AND resumed_at IS NULL
                    """,
                    (now.isoformat(), row["pool_id"]),
                )
                resumed.append(row["pool_id"])

            paused_domains = db.execute("SELECT * FROM domain_state WHERE paused=1").fetchall()
            for domain_row in paused_domains:
                domain = domain_row["domain"]
                members = [mailbox for mailbox in self.mailboxes if mailbox.domain == domain]
                if not members or not domain_row["paused_at"]:
                    continue
                reference_mailbox = members[0]
                pause_local_date = self._local_date(
                    reference_mailbox, _parse_datetime(domain_row["paused_at"])
                ).isoformat()
                clean_days = db.execute(
                    """
                    SELECT COUNT(*) AS count FROM daily_domain_metrics
                    WHERE domain=? AND local_date>? AND sends>0
                      AND hard_bounces=0 AND complaints=0
                    """,
                    (domain, pause_local_date),
                ).fetchone()["count"]
                if clean_days < 2:
                    continue
                for mailbox in members:
                    state = db.execute(
                        "SELECT * FROM mailbox_state WHERE pool_id=?",
                        (mailbox.pool_id,),
                    ).fetchone()
                    self._ensure_mailbox_state(db, mailbox.pool_id, now)
                    if state is not None and state["paused"]:
                        db.execute(
                            """
                            UPDATE mailbox_state
                            SET domain_prior_step=NULL, domain_paused_at=NULL,
                                updated_at=?
                            WHERE pool_id=?
                            """,
                            (now.isoformat(), mailbox.pool_id),
                        )
                        continue
                    prior_step = (
                        int(state["domain_prior_step"])
                        if state is not None and state["domain_prior_step"] is not None
                        else None
                    )
                    resume_date = self._resume_date_for(mailbox, now)
                    db.execute(
                        """
                        UPDATE mailbox_state
                        SET resume_step=?, resume_date=?, domain_prior_step=NULL,
                            domain_paused_at=NULL, updated_at=?
                        WHERE pool_id=?
                        """,
                        (
                            prior_step,
                            resume_date,
                            now.isoformat(),
                            mailbox.pool_id,
                        ),
                    )
                db.execute(
                    """
                    UPDATE domain_state
                    SET paused=0, pause_reason='', paused_at=NULL, updated_at=?
                    WHERE domain=?
                    """,
                    (now.isoformat(), domain),
                )
                db.execute(
                    """
                    UPDATE pause_history SET resumed_at=?
                    WHERE scope_type='domain' AND scope_id=?
                      AND resumed_at IS NULL
                    """,
                    (now.isoformat(), domain),
                )
                resumed.append(f"domain:{domain}")
            db.execute("COMMIT")
        return resumed

    def record_send_outcome(
        self,
        pool_id: str,
        status: str,
        bounce_type: str | None = None,
        recipient: str | None = None,
        occurred_at: datetime | None = None,
        message_id: str | None = None,
        live_reply: bool = False,
    ) -> dict[str, Any]:
        """Record one send outcome and apply suppression/reputation policy."""

        mailbox = self._mailbox(pool_id)
        now = _as_utc(occurred_at or self._now())
        category = classify_outcome(status, bounce_type)
        normalized_recipient = normalize_recipient(recipient)
        state = self._mailbox_state(pool_id, now)
        if not normalized_recipient:
            normalized_recipient = normalize_recipient(state["last_recipient"])

        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if message_id:
                existing = db.execute(
                    "SELECT category FROM send_events WHERE message_id=? LIMIT 1",
                    (message_id,),
                ).fetchone()
                if existing is not None:
                    db.execute("COMMIT")
                    return {
                        "status": "duplicate",
                        "category": existing["category"],
                        "pool_id": pool_id,
                    }

            local_date = self._local_date(mailbox, now).isoformat()
            db.execute(
                """
                INSERT INTO send_events(
                    pool_id, domain, recipient, category, status, bounce_type,
                    message_id, occurred_at, local_date, live_reply
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pool_id,
                    mailbox.domain,
                    normalized_recipient,
                    category,
                    str(status),
                    str(bounce_type or ""),
                    message_id,
                    now.isoformat(),
                    local_date,
                    int(live_reply),
                ),
            )
            counted = category in COUNTED_CATEGORIES
            if counted:
                hard_increment = int(category == "hard_bounce")
                complaint_increment = int(category == "complaint")
                outreach_increment = int(not live_reply)
                db.execute(
                    """
                    INSERT INTO daily_mailbox_metrics(
                        pool_id, local_date, sends, new_outreach_sends,
                        hard_bounces, complaints
                    ) VALUES (?, ?, 1, ?, ?, ?)
                    ON CONFLICT(pool_id, local_date) DO UPDATE SET
                        sends=sends+1,
                        new_outreach_sends=(
                            new_outreach_sends+excluded.new_outreach_sends
                        ),
                        hard_bounces=hard_bounces+excluded.hard_bounces,
                        complaints=complaints+excluded.complaints
                    """,
                    (
                        pool_id,
                        local_date,
                        outreach_increment,
                        hard_increment,
                        complaint_increment,
                    ),
                )
                db.execute(
                    """
                    INSERT INTO daily_domain_metrics(
                        domain, local_date, sends, new_outreach_sends,
                        hard_bounces, complaints
                    ) VALUES (?, ?, 1, ?, ?, ?)
                    ON CONFLICT(domain, local_date) DO UPDATE SET
                        sends=sends+1,
                        new_outreach_sends=(
                            new_outreach_sends+excluded.new_outreach_sends
                        ),
                        hard_bounces=hard_bounces+excluded.hard_bounces,
                        complaints=complaints+excluded.complaints
                    """,
                    (
                        mailbox.domain,
                        local_date,
                        outreach_increment,
                        hard_increment,
                        complaint_increment,
                    ),
                )
                jitter_seconds = self.rng.uniform(MIN_JITTER_SECONDS, MAX_JITTER_SECONDS)
                reserved_next = (
                    _parse_datetime(state["next_send_at"])
                    if state["next_send_at"]
                    else datetime.min.replace(tzinfo=UTC)
                )
                next_send_at = max(now + timedelta(seconds=jitter_seconds), reserved_next)
                self._ensure_mailbox_state(db, pool_id, now)
                db.execute(
                    """
                    UPDATE mailbox_state
                    SET next_send_at=?, updated_at=? WHERE pool_id=?
                    """,
                    (next_send_at.isoformat(), now.isoformat(), pool_id),
                )
            else:
                next_send_at = None

            if normalized_recipient and category in {"hard_bounce", "complaint"}:
                reason = "hard_bounce" if category == "hard_bounce" else "spam_complaint"
                db.execute(
                    """
                    INSERT INTO suppressed_recipients(
                        recipient, reason, source_pool, created_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(recipient) DO UPDATE SET
                        reason=excluded.reason,
                        source_pool=excluded.source_pool,
                        created_at=excluded.created_at
                    """,
                    (normalized_recipient, reason, pool_id, now.isoformat()),
                )
            db.execute("COMMIT")

        paused: list[str] = []
        if not mailbox.reserved:
            if counted:
                mailbox_50 = self._rolling_metrics(pool_id=pool_id, limit=50)
                domain_50 = self._rolling_metrics(domain=mailbox.domain, limit=50)
                if mailbox_50["hard_bounces"] >= 2 and self._pause_mailbox(
                    pool_id, reason="two_hard_bounces_trailing_50", now=now
                ):
                    paused.append(pool_id)
                if domain_50["hard_bounces"] >= 2 and self._pause_domain(
                    mailbox.domain,
                    reason="two_hard_bounces_trailing_50",
                    now=now,
                ):
                    paused.append(f"domain:{mailbox.domain}")

                mailbox_100 = self._rolling_metrics(pool_id=pool_id, limit=100)
                domain_100 = self._rolling_metrics(domain=mailbox.domain, limit=100)
                if (
                    mailbox_100["sends"] >= 100
                    and float(mailbox_100["hard_bounce_rate"]) >= 0.02
                    and self._pause_mailbox(
                        pool_id, reason="hard_bounce_rate_at_least_2pct_100", now=now
                    )
                ):
                    paused.append(pool_id)
                if (
                    domain_100["sends"] >= 100
                    and float(domain_100["hard_bounce_rate"]) >= 0.02
                    and self._pause_domain(
                        mailbox.domain,
                        reason="hard_bounce_rate_at_least_2pct_100",
                        now=now,
                    )
                ):
                    paused.append(f"domain:{mailbox.domain}")

            if category == "complaint":
                if self._pause_mailbox(pool_id, reason="spam_complaint", now=now):
                    paused.append(pool_id)
                if self._pause_domain(mailbox.domain, reason="spam_complaint", now=now):
                    paused.append(f"domain:{mailbox.domain}")

        resumed = self.auto_resume(now)
        return {
            "status": "recorded",
            "pool_id": pool_id,
            "category": category,
            "recipient_suppressed": bool(
                normalized_recipient and category in {"hard_bounce", "complaint"}
            ),
            "paused": paused,
            "resumed": resumed,
            "next_send_at": next_send_at.isoformat() if next_send_at else None,
            "live_reply": live_reply,
        }

    @property
    def pool_ids(self) -> tuple[str, ...]:
        return tuple(mailbox.pool_id for mailbox in self.mailboxes)

    @property
    def outreach_pool_ids(self) -> tuple[str, ...]:
        return tuple(
            mailbox.pool_id for mailbox in self.mailboxes if not mailbox.reserved and mailbox.active
        )

    @property
    def domains(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(mailbox.domain for mailbox in self.mailboxes))

    def is_suppressed(self, recipient: str) -> bool:
        return self.is_recipient_suppressed(recipient)

    def get_daily_cap(self, pool_id: str, now: datetime) -> int:
        return self.current_daily_cap(pool_id, now)

    def get_ladder_step(self, pool_id: str, now: datetime) -> int | None:
        return self.ladder_step(pool_id, now)

    def mailbox_status(self, pool_id: str, now: datetime) -> dict[str, Any]:
        mailbox = self._mailbox(pool_id)
        now = _as_utc(now)
        self.auto_resume(now)
        state = self._mailbox_state(pool_id, now)
        domain_state = self._domain_state(mailbox.domain, now)
        return {
            "pool_id": pool_id,
            "address": mailbox.address,
            "domain": mailbox.domain,
            "provider": mailbox.provider,
            "workspace": mailbox.workspace,
            "market_affinity": (mailbox.market_affinity.value if mailbox.market_affinity else None),
            "reserved": mailbox.reserved,
            "paused": bool(state["paused"]),
            "pause_reason": state["pause_reason"],
            "domain_paused": bool(domain_state["paused"]),
            "domain_pause_reason": domain_state["pause_reason"],
            "ladder_step": self.ladder_step(pool_id, now),
            "daily_cap": self.current_daily_cap(pool_id, now),
            "sent_today": self.sent_today(pool_id, now),
            "next_send_at": state["next_send_at"],
        }

    def domain_status(self, domain: str, now: datetime) -> dict[str, Any]:
        now = _as_utc(now)
        self.auto_resume(now)
        state = self._domain_state(domain, now)
        return {
            "domain": domain,
            "paused": bool(state["paused"]),
            "pause_reason": state["pause_reason"],
            "paused_at": state["paused_at"],
            "pool_ids": [mailbox.pool_id for mailbox in self.mailboxes if mailbox.domain == domain],
        }


# Friendly aliases for integration code that prefers shorter names.
PoolRamp = WorkspacePoolRamp
WorkspaceRamp = WorkspacePoolRamp


# ---------------------------------------------------------------------------
# Synthetic pytest suite — no real people, domains, credentials, or messages.
# ---------------------------------------------------------------------------


def _test_configs(start: date) -> tuple[MailboxConfig, ...]:
    from dataclasses import replace

    return tuple(
        replace(mailbox, commissioned_on=start) if mailbox.workspace else mailbox
        for mailbox in default_mailbox_configs()
    )


def _test_ramp(tmp_path: Path, start: date = date(2026, 12, 7)) -> WorkspacePoolRamp:
    return WorkspacePoolRamp(
        tmp_path / "pool.db",
        mailboxes=_test_configs(start),
        clock=lambda: datetime(2026, 12, 7, 15, 0, tzinfo=UTC),
        rng=random.Random(7),
    )


def _at_et(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(
        day.year,
        day.month,
        day.day,
        hour,
        minute,
        tzinfo=ZoneInfo("America/New_York"),
    ).astimezone(UTC)


def test_default_pool_topology_and_primary_reservation(tmp_path):
    ramp = _test_ramp(tmp_path)
    outreach = [mailbox for mailbox in ramp.mailboxes if not mailbox.reserved]
    assert len(outreach) == 10
    assert {f"pool{i}" for i in range(1, 11)} == {mailbox.pool_id for mailbox in outreach}
    assert [mailbox.pool_id for mailbox in outreach if mailbox.workspace] == [
        f"pool{i}" for i in range(5, 11)
    ]
    for domain in (DOMAIN_A, DOMAIN_B, DOMAIN_C):
        assert len([mailbox for mailbox in outreach if mailbox.domain == domain]) == 2
    selection = ramp.select_next_mailbox("Cincinnati", datetime(2026, 12, 7, 15, 0, tzinfo=UTC))
    assert selection is not None
    assert selection.pool_id != PRIMARY_POOL_ID


def test_exact_21_day_ladder_and_weekends(tmp_path):
    ramp = _test_ramp(tmp_path)
    start = date(2026, 12, 7)
    business_days: list[date] = []
    cursor = start
    while len(business_days) < 16:
        if cursor.weekday() < 5:
            business_days.append(cursor)
        cursor += timedelta(days=1)

    observed = [ramp.current_daily_cap("pool5", _at_et(day, 12)) for day in business_days[:15]]
    assert tuple(observed) == COMMISSIONING_LADDER
    assert ramp.current_daily_cap("pool5", _at_et(business_days[15], 12)) == 40
    assert ramp.current_daily_cap("pool5", _at_et(date(2026, 12, 12), 12)) == 0
    assert ramp.current_daily_cap("pool5", _at_et(date(2026, 12, 13), 12)) == 0


def test_recipient_business_hours_iana_and_live_reply_exception(tmp_path):
    ramp = _test_ramp(tmp_path)
    monday = date(2026, 12, 7)
    assert ramp.select_next_mailbox("Cincinnati", _at_et(monday, 8, 59)) is None
    assert ramp.select_next_mailbox("Cincinnati", _at_et(monday, 9, 0)) is not None
    assert ramp.select_next_mailbox("Cincinnati", _at_et(monday, 16, 59)) is not None
    assert ramp.select_next_mailbox("Cincinnati", _at_et(monday, 17, 0)) is None
    saturday = date(2026, 12, 12)
    assert ramp.select_next_mailbox("Cincinnati", _at_et(saturday, 12)) is None
    live = ramp.select_next_mailbox(
        "Cincinnati",
        _at_et(saturday, 12),
        live_reply=True,
    )
    assert live is not None
    assert live.live_reply is True

    try:
        ramp.select_next_mailbox(
            "Cincinnati",
            _at_et(monday, 12),
            recipient_timezone="Not/A_Real_Zone",
        )
    except ValueError:
        pass
    else:
        raise AssertionError("Unknown IANA zones must be rejected")


def test_jitter_is_eight_to_fourteen_minutes(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    selection = ramp.select_next_mailbox("Cincinnati", now, recipient="person@example.test")
    assert selection is not None
    ramp.record_send_outcome(
        selection.pool_id,
        "delivered",
        recipient="person@example.test",
        occurred_at=now,
    )
    status = ramp.mailbox_status(selection.pool_id, now)
    next_send_at = _parse_datetime(status["next_send_at"])
    assert timedelta(minutes=8) <= next_send_at - now <= timedelta(minutes=14)


def test_affinity_spillover_and_existing_gmail_fallback(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 28), 10)
    affinity = ramp.select_next_mailbox("Cincinnati", now)
    assert affinity is not None
    assert affinity.routing == "affinity"
    assert affinity.pool_id in {"pool5", "pool6"}

    ramp.pause_domain(DOMAIN_A, "synthetic test", now)
    spillover = ramp.select_next_mailbox("Cincinnati", now)
    assert spillover is not None
    assert spillover.routing == "workspace_spillover"
    assert spillover.pool_id in {"pool7", "pool8", "pool9", "pool10"}

    ramp.pause_domain(DOMAIN_B, "synthetic test", now)
    ramp.pause_domain(DOMAIN_C, "synthetic test", now)
    fallback = ramp.select_next_mailbox("Cincinnati", now)
    assert fallback is not None
    assert fallback.routing == "existing_gmail_fallback"
    assert fallback.pool_id in {"pool1", "pool2", "pool3", "pool4"}


def test_hard_bounce_suppression_and_mailbox_domain_pause(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    ramp.record_send_outcome(
        "pool5",
        "hard_bounce",
        "hard",
        recipient="first@example.test",
        occurred_at=now,
    )
    assert ramp.is_recipient_suppressed("first@example.test")
    assert ramp.select_next_mailbox("Cincinnati", now, recipient="first@example.test") is None
    assert ramp.mailbox_status("pool5", now)["paused"] is False

    ramp.record_send_outcome(
        "pool5",
        "bounced",
        "hard",
        recipient="second@example.test",
        occurred_at=now,
    )
    assert ramp.mailbox_status("pool5", now)["paused"] is True
    assert ramp.domain_status(DOMAIN_A, now)["paused"] is True


def test_two_percent_rate_after_100_sends_pauses(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    ramp.record_send_outcome(
        "pool5", "hard_bounce", "hard", recipient="one@example.test", occurred_at=now
    )
    for index in range(2, 100):
        ramp.record_send_outcome(
            "pool5",
            "delivered",
            recipient=f"person{index}@example.test",
            occurred_at=now,
        )
    assert ramp.mailbox_status("pool5", now)["paused"] is False
    ramp.record_send_outcome(
        "pool5",
        "hard_bounce",
        "hard",
        recipient="hundred@example.test",
        occurred_at=now,
    )
    metrics = ramp.rolling_metrics(pool_id="pool5", limit=100)
    assert metrics["sends"] == 100
    assert metrics["hard_bounce_rate"] == 0.02
    assert ramp.mailbox_status("pool5", now)["paused"] is True


def test_spam_complaint_immediately_pauses_and_suppresses(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    ramp.record_send_outcome(
        "pool7",
        "spam_complaint",
        recipient="complainer@example.test",
        occurred_at=now,
    )
    assert ramp.mailbox_status("pool7", now)["paused"] is True
    assert ramp.domain_status(DOMAIN_B, now)["paused"] is True
    assert ramp.is_recipient_suppressed("complainer@example.test") is True


def test_two_clean_active_days_resume_at_prior_step(tmp_path):
    ramp = _test_ramp(tmp_path)
    wednesday = date(2026, 12, 9)
    pause_time = _at_et(wednesday, 10)
    assert ramp.current_daily_cap("pool5", pause_time) == 8
    ramp.pause_mailbox("pool5", "synthetic pause", pause_time)

    ramp.record_send_outcome(
        "pool5",
        "delivered",
        recipient="clean1@example.test",
        occurred_at=_at_et(date(2026, 12, 10), 10),
        live_reply=True,
    )
    assert ramp.mailbox_status("pool5", pause_time)["paused"] is True
    ramp.record_send_outcome(
        "pool5",
        "delivered",
        recipient="clean2@example.test",
        occurred_at=_at_et(date(2026, 12, 11), 10),
        live_reply=True,
    )
    friday = _at_et(date(2026, 12, 11), 12)
    status = ramp.mailbox_status("pool5", friday)
    assert status["paused"] is False
    assert status["ladder_step"] == 3
    assert status["daily_cap"] == 8


def test_selection_reserves_jitter_and_live_replies_skip_ramp_quota(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    first = ramp.select_next_mailbox("Cincinnati", now, recipient="first@example.test")
    assert first is not None
    second = ramp.select_next_mailbox("Cincinnati", now, recipient="second@example.test")
    assert second is not None
    assert second.pool_id != first.pool_id

    ramp.record_send_outcome(
        first.pool_id,
        "delivered",
        recipient="first@example.test",
        occurred_at=now,
        live_reply=True,
    )
    assert ramp.sent_today(first.pool_id, now) == 0


def test_weekend_and_paused_caps_are_zero_for_existing_gmail(tmp_path):
    ramp = _test_ramp(tmp_path)
    monday = _at_et(date(2026, 12, 7), 12)
    saturday = _at_et(date(2026, 12, 12), 12)
    assert ramp.current_daily_cap("pool1", monday) == 40
    assert ramp.current_daily_cap("pool1", saturday) == 0
    ramp.pause_mailbox("pool1", "synthetic pause", monday)
    assert ramp.current_daily_cap("pool1", monday) == 0


def test_rate_threshold_is_evaluated_on_the_100th_delivered_send(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    ramp.record_send_outcome(
        "pool5",
        "hard_bounce",
        "hard",
        recipient="one@example.test",
        occurred_at=now,
    )
    for index in range(2, 60):
        ramp.record_send_outcome(
            "pool5",
            "delivered",
            recipient=f"person{index}@example.test",
            occurred_at=now,
        )
    ramp.record_send_outcome(
        "pool5",
        "hard_bounce",
        "hard",
        recipient="sixty@example.test",
        occurred_at=now,
    )
    for index in range(61, 101):
        ramp.record_send_outcome(
            "pool5",
            "delivered",
            recipient=f"person{index}@example.test",
            occurred_at=now,
        )
    status = ramp.mailbox_status("pool5", now)
    assert status["paused"] is True
    assert status["pause_reason"] == "hard_bounce_rate_at_least_2pct_100"


def test_constructor_accepts_ladder_start(tmp_path):
    ramp = WorkspacePoolRamp(
        tmp_path / "ladder.db",
        commissioned_on=date(2026, 12, 7),
    )
    assert ramp.current_daily_cap("pool5", _at_et(date(2026, 12, 7), 12)) == 5
    assert ramp.current_daily_cap("pool5", _at_et(date(2026, 12, 8), 12)) == 6


def test_live_reply_remains_available_while_paused(tmp_path):
    ramp = _test_ramp(tmp_path)
    now = _at_et(date(2026, 12, 7), 10)
    ramp.pause_mailbox("pool5", "synthetic pause", now)
    ramp.pause_domain(DOMAIN_A, "synthetic pause", now)
    ramp.pause_domain(DOMAIN_B, "synthetic pause", now)
    ramp.pause_domain(DOMAIN_C, "synthetic pause", now)
    ramp.pause_domain(EXISTING_GMAIL_DOMAIN, "synthetic pause", now)
    assert ramp.select_next_mailbox("Cincinnati", now) is None
    live = ramp.select_next_mailbox(
        "Cincinnati",
        now,
        recipient="engaged@example.test",
        live_reply=True,
    )
    assert live is not None
    assert live.live_reply is True


if __name__ == "__main__":
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
