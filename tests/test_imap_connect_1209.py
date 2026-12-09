"""Hotfix 2026-12-09: v5.8 put `channel.refuse_voice_relay(msg)` inside imap_connect, where `msg` does not exist, so every
authenticated inbox read on every mailbox raised NameError (11 of 11 RED). The shared fixtures stub imap_connect, so this file
drives the REAL function against a fake imaplib.IMAP4_SSL and a fake SMTP send."""
from __future__ import annotations

import importlib
import sys
from email.message import EmailMessage
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def na(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    mod = importlib.import_module("national_autopilot")
    return importlib.reload(mod)          # a fresh copy: other test modules replace imap_connect on the shared module


class FakeIMAP:
    instances: list["FakeIMAP"] = []

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.host, self.port, self.logged_in = host, port, None
        self.sock = type("Sock", (), {"settimeout": lambda self, t: None})()
        FakeIMAP.instances.append(self)

    def login(self, user, password):
        self.logged_in = (user, password)
        return "OK", [b"logged in"]

    def logout(self):
        return "BYE", []


def test_imap_connect_signs_in_without_a_name_error(na, monkeypatch):
    FakeIMAP.instances.clear()
    monkeypatch.setattr(na.imaplib, "IMAP4_SSL", FakeIMAP)
    acct = na.Account("pool1", "pool@example.com", "app-password")
    conn, user = na.imap_connect(acct)
    assert user == "pool@example.com"
    assert conn.logged_in == ("pool@example.com", "app-password")
    assert (conn.host, conn.port) == ("imap.gmail.com", 993)


def test_imap_connect_primary_path(na, monkeypatch):
    FakeIMAP.instances.clear()
    monkeypatch.setattr(na.imaplib, "IMAP4_SSL", FakeIMAP)
    monkeypatch.setattr(na.mail, "primary_credentials", lambda: ("operator@example.com", "pw"))
    conn, user = na.imap_connect()
    assert user == "operator@example.com" and conn.logged_in == ("operator@example.com", "pw")


def test_send_smtp_still_refuses_a_google_voice_relay(na):
    from engine import channel
    msg = EmailMessage()
    msg["To"] = "15551234567.15557654321.AbCdEf@txt.voice.google.com"
    msg["Subject"] = "x"
    msg.set_content("x")
    with pytest.raises(channel.VoiceSendRefused):
        na.send_smtp(msg, na.Account("primary", "operator@example.com", "pw", True))


def test_no_undefined_names_in_the_sender():
    pyflakes = pytest.importorskip("pyflakes.api")
    from pyflakes import reporter as rep
    import io
    out = io.StringIO()
    pyflakes.checkPath(str(ROOT / "scripts" / "national_autopilot.py"), rep.Reporter(out, out))
    undefined = [line for line in out.getvalue().splitlines() if "undefined name" in line]
    assert undefined == []
