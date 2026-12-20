"""Deterministic, test-only network isolation.

The production code paths in this repository really do open Gmail SMTP, Gmail
IMAP, Telnyx and paid model API connections.  A test that accidentally reaches
one of them used to hang for a minute per attempt (the production timeouts) and
could, in the worst case, touch a live account from CI.

This module installs process-local guards for the duration of a single test:

* ``socket.getaddrinfo``/``connect``/``connect_ex``/``create_connection`` refuse
  every non-loopback address with :class:`ExternalNetworkBlocked`, so SMTP,
  IMAP, HTTP and any library built on sockets fail immediately with the host and
  port in the message instead of timing out.
* ``smtplib.SMTP``/``smtplib.SMTP_SSL`` are replaced by a stub that refuses to
  connect (unless a test installs the recording transport below).

Nothing here changes production behaviour: the patches only exist while a test
runs, and they are undone by ``monkeypatch`` at teardown.

Two fixtures use this module (defined in ``tests/conftest.py``):

``external_network``
    The :class:`NetworkGuard` itself.  ``guard.attempts`` records every blocked
    boundary so a test can assert that production code *tried* to reach the
    network without letting it succeed.

``smtp_outbox``
    Installs :class:`RecordingSMTP` for ``smtplib.SMTP`` and
    ``smtplib.SMTP_SSL``.  The send path runs to completion deterministically
    and every message lands in ``outbox.messages`` with its envelope, subject
    and body intact, which keeps assertions about what *would* have been sent.
"""
from __future__ import annotations

import smtplib
import socket
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.message import EmailMessage, Message
from typing import Any, Iterable


class ExternalNetworkBlocked(ConnectionRefusedError):
    """A test tried to reach a real external service.

    A ``ConnectionRefusedError`` on purpose: that is what the same code sees on
    an offline CI machine, so every production failure path (model API
    fallbacks, a refused SMTP connect, the ambiguous-send classifier) behaves
    exactly as it does there.  The message still names the boundary and target,
    and the guard records the attempt for assertions.
    """

    def __init__(self, boundary: str, target: str):
        self.boundary = boundary
        self.target = target
        super().__init__(
            f"Blocked a real external {boundary} connection to {target!r} during tests. "
            "Automated tests must never touch production services. Mock the boundary "
            "instead (see tests/conftest.py: the smtp_outbox fixture records mail, and "
            "external_network records blocked attempts), or catch ExternalNetworkBlocked "
            "in a deliberate failure-path test."
        )


@dataclass(frozen=True)
class Attempt:
    """One blocked external connection attempt."""

    boundary: str
    target: str

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return f"{self.boundary} {self.target}"


# Hosts that may still be used: loopback and wildcard binds.  Everything else is
# external, including a bare machine name that would resolve off-box.
_LOCAL_HOSTS = frozenset(
    {"", "localhost", "localhost.localdomain", "127.0.0.1", "::1", "0.0.0.0", "::", "ip6-localhost"}
)


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def is_local_host(host: Any) -> bool:
    """True for loopback/wildcard names and 127.0.0.0/8 addresses."""
    if host is None:
        return True
    name = _text(host).strip().strip("[]").lower()
    if name in _LOCAL_HOSTS:
        return True
    return name.startswith("127.")


def _host_port(address: Any) -> tuple[str | None, int | None]:
    """Best-effort ``(host, port)`` from a socket address (tuple, str or bytes)."""
    if isinstance(address, (tuple, list)) and len(address) >= 2:
        return _text(address[0]), address[1] if isinstance(address[1], int) else None
    if isinstance(address, (str, bytes)):
        # AF_UNIX path: local by definition.
        return None, None
    return None, None


@dataclass
class NetworkGuard:
    """Records and refuses real external connections for one test."""

    attempts: list[Attempt] = field(default_factory=list)

    def block(self, boundary: str, target: str) -> None:
        self.attempts.append(Attempt(boundary, target))
        raise ExternalNetworkBlocked(boundary, target)

    def targets(self, boundary: str | None = None) -> list[str]:
        return [a.target for a in self.attempts if boundary is None or a.boundary == boundary]

    def assert_no_attempts(self) -> None:
        assert not self.attempts, f"unexpected external network attempts: {self.attempts}"


def _blocked_smtp_class(guard: NetworkGuard, boundary: str) -> type:
    """A stand-in for ``smtplib.SMTP``/``SMTP_SSL`` that refuses to connect."""

    class BlockedSMTP:
        def __init__(self, host: str = "", port: int = 0, *args: Any, **kwargs: Any):
            self._host = host
            self._port = port
            # A host passed to the constructor is an immediate connection in
            # smtplib; refuse it now so the traceback points at the caller.
            if host and not is_local_host(host):
                guard.block(boundary, f"{host}:{port or _default_port(boundary)}")

        # -- connection -----------------------------------------------------
        def connect(self, host: str = "", port: int = 0, *args: Any, **kwargs: Any):
            guard.block(boundary, f"{host or self._host}:{port or self._port or _default_port(boundary)}")

        def _refuse(self, *args: Any, **kwargs: Any):
            guard.block(boundary, f"{self._host or 'localhost'}:{self._port or _default_port(boundary)}")

        # Any of these means the caller believes it has a live session.
        login = _refuse
        sendmail = _refuse
        send_message = _refuse
        starttls = _refuse
        ehlo = _refuse
        helo = _refuse
        rset = _refuse
        docmd = _refuse
        quit = _refuse
        close = _refuse

        def noop(self, *args: Any, **kwargs: Any):
            self._refuse()

        def set_debuglevel(self, *args: Any, **kwargs: Any) -> None:
            return None

        def has_extn(self, *args: Any, **kwargs: Any) -> bool:
            return False

        def __enter__(self):
            return self

        def __exit__(self, *exc: Any):
            return False

    BlockedSMTP.__name__ = f"Blocked{boundary.replace(' ', '')}"
    return BlockedSMTP


def _default_port(boundary: str) -> int:
    return 465 if "SSL" in boundary else 25


def _install_socket_guard(monkeypatch: Any, guard: NetworkGuard) -> None:
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create_connection = socket.create_connection

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any):
        if is_local_host(host):
            return real_getaddrinfo(host, port, *args, **kwargs)
        guard.block("DNS", f"{_text(host)}:{port}")

    def connect(sock: Any, address: Any):
        host, port = _host_port(address)
        if host is None or is_local_host(host):
            return real_connect(sock, address)
        guard.block("socket", f"{host}:{port}")

    def connect_ex(sock: Any, address: Any):
        host, port = _host_port(address)
        if host is None or is_local_host(host):
            return real_connect_ex(sock, address)
        guard.block("socket", f"{host}:{port}")

    def create_connection(address: Any, *args: Any, **kwargs: Any):
        host, port = _host_port(address)
        if host is None or is_local_host(host):
            return real_create_connection(address, *args, **kwargs)
        guard.block("socket", f"{host}:{port}")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "create_connection", create_connection)


def install(monkeypatch: Any) -> NetworkGuard:
    """Install the network guard; ``monkeypatch`` undoes it at teardown."""
    guard = NetworkGuard()
    _install_socket_guard(monkeypatch, guard)
    monkeypatch.setattr(smtplib, "SMTP", _blocked_smtp_class(guard, "SMTP"))
    monkeypatch.setattr(smtplib, "SMTP_SSL", _blocked_smtp_class(guard, "SMTP_SSL"))
    return guard


# --------------------------------------------------------------------------- #
# Deterministic recording transport
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class SentEmail:
    """One message that a test's production code handed to SMTP."""

    from_addr: str | None
    to_addrs: tuple[str, ...]
    raw: bytes
    message: Message

    @property
    def subject(self) -> str:
        value = self.message.get("Subject")
        if value is None:
            return ""
        try:
            return str(make_header(decode_header(str(value))))
        except Exception:  # noqa: BLE001 - a malformed header is still worth showing
            return str(value)

    @property
    def body(self) -> str:
        if isinstance(self.message, EmailMessage):
            try:
                part = self.message.get_body(preferencelist=("plain", "html"))
                if part is not None:
                    return part.get_content()
            except Exception:  # noqa: BLE001
                pass
        payload = self.message.get_payload(decode=True)
        if isinstance(payload, bytes):
            charset = self.message.get_content_charset() or "utf-8"
            return payload.decode(charset, "replace")
        if isinstance(payload, str):
            return payload
        return ""


@dataclass
class Outbox:
    """Everything the recording SMTP received, in send order."""

    messages: list[SentEmail] = field(default_factory=list)
    instances: list[Any] = field(default_factory=list)

    def to(self, address: str) -> list[SentEmail]:
        wanted = address.lower()
        return [m for m in self.messages if wanted in {a.lower() for a in m.to_addrs}]

    def subjects(self) -> list[str]:
        return [m.subject for m in self.messages]

    def raw(self) -> list[bytes]:
        return [m.raw for m in self.messages]

    def assert_sent_to(self, address: str) -> SentEmail:
        found = self.to(address)
        assert found, f"no message sent to {address!r}; outbox: {[(m.to_addrs, m.subject) for m in self.messages]}"
        return found[-1]


def _coerce_message(raw: Any) -> tuple[bytes, Message]:
    if isinstance(raw, EmailMessage):
        raw = raw.as_bytes()
    elif isinstance(raw, str):
        raw = raw.encode("utf-8", "surrogateescape")
    data = bytes(raw)
    try:
        parsed = message_from_bytes(data, policy=policy.default)
    except Exception:  # noqa: BLE001 - keep the raw bytes even if parsing fails
        parsed = message_from_bytes(data)
    return data, parsed


def _recipients(to_addrs: Any) -> tuple[str, ...]:
    if to_addrs is None:
        return ()
    if isinstance(to_addrs, (str, bytes)):
        return (_text(to_addrs),)
    return tuple(_text(a) for a in to_addrs)


def _recording_smtp_class(outbox: Outbox, guard: NetworkGuard, boundary: str) -> type:
    """A deterministic in-memory SMTP that accepts every message."""

    class RecordingSMTP:
        def __init__(self, host: str = "localhost", port: int = 0, *args: Any, **kwargs: Any):
            # No socket is ever opened, so a production host name is fine: the
            # recorder is exactly how a test keeps the real smtp.gmail.com send
            # path while staying offline.
            self.host = host
            self.port = port
            self.sent: list[SentEmail] = []
            outbox.instances.append(self)

        # -- session --------------------------------------------------------
        def login(self, *args: Any, **kwargs: Any):
            return 235, b"2.7.0 accepted (test recorder)"

        def ehlo(self, *args: Any, **kwargs: Any):
            return 250, b"ok (test recorder)"

        def helo(self, *args: Any, **kwargs: Any):
            return 250, b"ok (test recorder)"

        def starttls(self, *args: Any, **kwargs: Any):
            return 220, b"ready (test recorder)"

        def has_extn(self, *args: Any, **kwargs: Any) -> bool:
            return True

        def set_debuglevel(self, *args: Any, **kwargs: Any) -> None:
            return None

        def noop(self, *args: Any, **kwargs: Any):
            return 250, b"ok"

        def rset(self, *args: Any, **kwargs: Any):
            return 250, b"ok"

        def docmd(self, *args: Any, **kwargs: Any):
            return 250, b"ok"

        # -- sending --------------------------------------------------------
        def sendmail(self, from_addr: Any, to_addrs: Any, msg: Any, *args: Any, **kwargs: Any):
            raw, parsed = _coerce_message(msg)
            item = SentEmail(
                from_addr=_text(from_addr) if from_addr else None,
                to_addrs=_recipients(to_addrs),
                raw=raw,
                message=parsed,
            )
            self.sent.append(item)
            outbox.messages.append(item)
            return {}

        def send_message(self, msg: Any, from_addr: Any = None, to_addrs: Any = None, *args: Any, **kwargs: Any):
            recipients = _recipients(to_addrs) if to_addrs is not None else ()
            if not recipients:
                headers: Iterable[str] = ("To", "Cc", "Bcc")
                collected: list[str] = []
                for header in headers:
                    for value in msg.get_all(header, []) if hasattr(msg, "get_all") else []:
                        collected.extend(part.strip() for part in str(value).split(",") if part.strip())
                recipients = tuple(collected)
            raw = msg.as_bytes() if hasattr(msg, "as_bytes") else bytes(msg)
            _, parsed = _coerce_message(raw)
            if not from_addr:
                from_addr = parsed.get("From")
            item = SentEmail(
                from_addr=_text(from_addr) if from_addr else None,
                to_addrs=recipients,
                raw=raw,
                message=parsed,
            )
            self.sent.append(item)
            outbox.messages.append(item)
            return {}

        def quit(self, *args: Any, **kwargs: Any):
            return 221, b"bye"

        def close(self, *args: Any, **kwargs: Any) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *exc: Any):
            return False

    RecordingSMTP.__name__ = f"Recording{boundary.replace(' ', '')}"
    return RecordingSMTP


def install_smtp_recorder(monkeypatch: Any, guard: NetworkGuard | None = None) -> Outbox:
    """Record SMTP sends instead of connecting.

    The recorder is installed on the ``smtplib`` module itself, which is what
    every production sender calls (``smtplib.SMTP_SSL(...)``). A test that
    patches its own sender module still wins, because it patches after fixtures.
    """
    guard = guard or NetworkGuard()
    outbox = Outbox()
    monkeypatch.setattr(smtplib, "SMTP", _recording_smtp_class(outbox, guard, "SMTP"))
    monkeypatch.setattr(smtplib, "SMTP_SSL", _recording_smtp_class(outbox, guard, "SMTP_SSL"))
    return outbox
