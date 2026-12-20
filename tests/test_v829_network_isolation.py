"""v8.2.17: deterministic test-only network isolation.

Before this, a test that reached `engine.desk_alerts.emit` or
`national_autopilot.send_smtp` opened a real `smtp.gmail.com:465` connection and
hung for the production timeout (60 s per attempt; 36 timeouts in one partial
suite run). These tests pin the guarantees of `tests/net_isolation.py`:

* every non-loopback boundary fails at once, naming the host and port;
* loopback and local fixtures still work;
* the recording SMTP captures what *would* have been sent, envelope and content.
"""
from __future__ import annotations

import smtplib
import socket
import time
from datetime import datetime, timezone
from email.message import EmailMessage

import pytest

from net_isolation import ExternalNetworkBlocked


NOW = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def test_a_real_gmail_smtp_connection_is_refused_at_once_with_the_target():
    started = time.monotonic()
    with pytest.raises(ExternalNetworkBlocked) as excinfo:
        smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60)
    assert "smtp.gmail.com:465" in str(excinfo.value)
    assert time.monotonic() - started < 2, "the guard must fail fast, not wait for a timeout"


def test_an_imap_or_generic_socket_connection_is_refused_at_once():
    with pytest.raises(ExternalNetworkBlocked) as excinfo:
        socket.create_connection(("imap.gmail.com", 993), timeout=60)
    assert "imap.gmail.com:993" in str(excinfo.value)


def test_dns_for_a_paid_model_api_is_refused_before_any_packet():
    with pytest.raises(ExternalNetworkBlocked) as excinfo:
        socket.getaddrinfo("api.anthropic.com", 443)
    assert "api.anthropic.com:443" in str(excinfo.value)


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://api.telnyx.com/v2/messages", "api.telnyx.com:443"),          # SMS provider
        ("https://api.openai.com/v1/models", "api.openai.com:443"),            # paid model API
        ("https://oauth2.googleapis.com/token", "oauth2.googleapis.com:443"),  # Gmail/Calendar auth
    ],
)
def test_http_clients_cannot_reach_a_production_service(url, host):
    httpx = pytest.importorskip("httpx")
    started = time.monotonic()
    with pytest.raises(Exception) as excinfo:                 # httpx wraps the refusal in ConnectError
        httpx.get(url, timeout=30)
    assert _mentions(excinfo.value, host)
    assert time.monotonic() - started < 5


def _mentions(exc: BaseException, text: str) -> bool:
    """True when the exception or its cause chain names `text`."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if text in str(exc):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def test_a_blocked_attempt_is_recorded_for_assertions(external_network):
    with pytest.raises(ExternalNetworkBlocked):
        socket.create_connection(("smtp.gmail.com", 465), timeout=60)
    assert external_network.targets("socket") == ["smtp.gmail.com:465"]


def test_loopback_is_still_allowed_for_local_fixtures():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        client = socket.create_connection(server.getsockname(), timeout=5)
        try:
            peer, _ = server.accept()
            peer.close()
        finally:
            client.close()
    finally:
        server.close()


def test_the_recording_outbox_keeps_the_envelope_subject_and_body(smtp_outbox):
    message = EmailMessage()
    message["To"] = "seller@example.com"
    message["From"] = "desk@example.com"
    message["Subject"] = "Your Columbus property"
    message.set_content("Hi Pat,\n\nIs the property still available?\n")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.login("desk@example.com", "app-password")
        smtp.send_message(message)
    sent = smtp_outbox.assert_sent_to("seller@example.com")
    assert sent.subject == "Your Columbus property"
    assert "still available" in sent.body
    assert sent.from_addr == "desk@example.com"
    assert b"seller@example.com" in sent.raw


def test_sendmail_string_messages_are_captured_too(smtp_outbox):
    raw = "To: buyer@example.com\nFrom: desk@example.com\nSubject: Confirmed\n\nCash buyer confirmed.\n"
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=60) as smtp:
        smtp.sendmail("desk@example.com", ["buyer@example.com"], raw)
    assert smtp_outbox.subjects() == ["Confirmed"]
    assert smtp_outbox.messages[0].to_addrs == ("buyer@example.com",)
    assert "Cash buyer confirmed" in smtp_outbox.messages[0].body


def test_no_send_is_ever_really_sent_when_the_outbox_is_installed(smtp_outbox):
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
        smtp.sendmail("desk@example.com", ["seller@example.com"], "Subject: x\n\nbody")
    assert smtp_outbox.messages and smtp_outbox.instances[-1].host == "smtp.gmail.com"
