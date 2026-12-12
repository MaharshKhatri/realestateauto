"""2026-12-12: a Telnyx line-type lookup before the first text to a number; landlines skipped and stopped; daily cost counted."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from engine import carrier_lookup, sms_transport

NOW = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)


class Ledger:
    def __init__(self, sent=(), texted=False):
        self.sent, self.texted, self.stopped = set(sent), texted, []

    def suppress(self, phone, *, reason, source, now=None):
        self.stopped.append((phone, reason))

    def _db(self):
        ledger = self

        class Con:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, args):
                if "FROM inbound" in sql:
                    return SimpleNamespace(fetchone=lambda: (1,) if ledger.texted else None)
                hit = any(a in ledger.sent for a in args)
                return SimpleNamespace(fetchone=lambda: (1,) if hit else None)
        return Con()


@pytest.fixture
def lookup(monkeypatch, tmp_path):
    calls = []
    answers = {}

    def fake(number):
        calls.append(number)
        if answers.get(number) == "boom":
            raise OSError("down")
        return answers.get(number, "mobile"), "Carrier"
    monkeypatch.setenv("SMS_CARRIER_LOOKUP", "on")
    monkeypatch.setattr(carrier_lookup, "FETCH", fake)
    return SimpleNamespace(calls=calls, answers=answers, dir=tmp_path)


def gw(tmp_path, **kw):
    return SimpleNamespace(ledger=Ledger(**kw), config=SimpleNamespace(state_dir=str(tmp_path)))


def test_a_landline_first_text_is_skipped_and_stopped(lookup):
    lookup.answers["+15135550100"] = "fixed line"
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550100", NOW) is True
    assert g.ledger.stopped == [("5135550100", "carrier lookup: landline")]


def test_mobile_and_voip_send(lookup):
    lookup.answers["+15135550101"] = "voip"
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550100", NOW) is False
    assert sms_transport.landline_first_text(g, "5135550101", NOW) is False
    assert g.ledger.stopped == []


def test_no_lookup_for_a_number_we_texted_or_that_texted_us(lookup):
    assert sms_transport.landline_first_text(gw(lookup.dir, sent={"+15135550100"}), "5135550100", NOW) is False
    assert sms_transport.landline_first_text(gw(lookup.dir, texted=True), "5135550102", NOW) is False
    assert lookup.calls == []


def test_one_paid_lookup_per_number_then_cache(lookup):
    g = gw(lookup.dir)
    for _ in range(3):
        sms_transport.landline_first_text(g, "5135550100", NOW)
    assert lookup.calls == ["+15135550100"]


def test_a_failed_lookup_fails_open_and_is_counted(lookup):
    lookup.answers["+15135550100"] = "boom"
    g = gw(lookup.dir)
    assert sms_transport.landline_first_text(g, "5135550100", NOW) is False
    rep = carrier_lookup.report(state_dir=lookup.dir, now=NOW)
    assert rep["lookups"] == 1 and rep["failed"] == 1


def test_daily_report_counts_cost(lookup, monkeypatch):
    monkeypatch.setenv("TELNYX_LOOKUP_PRICE_USD", "0.005")
    lookup.answers["+15135550103"] = "fixed line"
    g = gw(lookup.dir)
    for n in ("5135550100", "5135550101", "5135550103"):
        sms_transport.landline_first_text(g, n, NOW)
    rep = carrier_lookup.report(state_dir=lookup.dir, now=NOW)
    assert rep["lookups"] == 3 and rep["skipped"] == 1 and rep["cost_usd"] == 0.015


def test_daily_cap_stops_lookups(lookup, monkeypatch):
    monkeypatch.setenv("SMS_LOOKUP_DAILY_CAP", "1")
    g = gw(lookup.dir)
    sms_transport.landline_first_text(g, "5135550100", NOW)
    sms_transport.landline_first_text(g, "5135550101", NOW)
    assert lookup.calls == ["+15135550100"]


def test_switch_off_means_no_lookup(lookup, monkeypatch):
    monkeypatch.setenv("SMS_CARRIER_LOOKUP", "off")
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550100", NOW) is False
    assert lookup.calls == []


def test_voip_is_texted_by_default_and_skippable_by_setting(lookup, monkeypatch):
    lookup.answers["+15135550104"] = "voip"
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550104", NOW) is False
    monkeypatch.setenv("SMS_LOOKUP_SKIP_TYPES", "fixed line,voip")
    assert sms_transport.landline_first_text(gw(lookup.dir), "5135550104", NOW) is True
