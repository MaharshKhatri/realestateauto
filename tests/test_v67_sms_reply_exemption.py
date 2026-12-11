"""v6.7 (operator yes, 2026-12-10): scripts/sms_send.py lifts the National DNC hold for a listing agent's cell only when the text is
a reply: the number texted us in the last 30 days, never sent STOP or any opt-out, and is not on the do-not-contact table."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
AGENT = "5555550123"
DEAL = {"id": "d1", "state": "OH", "agent_phone": "(555) 555-0123"}
BODY = "Hi Chris, a correction: nothing is booked yet. A short recorded phone video of the house is the best next step."


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    import scripts.sms_send as cli
    from engine import free_lead_sourcing as sourcing, national_dnc, outreach_policy
    monkeypatch.setenv("SMS_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(sourcing, "_stop_lists", lambda: (set(), set()))
    monkeypatch.setattr(national_dnc, "SCRUB", True)
    monkeypatch.setattr(national_dnc, "status", lambda phone, now=None: "unscrubbed")
    monkeypatch.setattr(outreach_policy, "seller_allowed", lambda *a, **k: True)
    con = sqlite3.connect(tmp_path / "sms_compliance.db")
    con.executescript("""CREATE TABLE inbound (from_phone TEXT, text TEXT, received_at TEXT);
                         CREATE TABLE dnc (phone TEXT PRIMARY KEY);""")
    con.commit()

    def add(text, days_ago=1, phone="+1" + AGENT):
        con.execute("INSERT INTO inbound VALUES (?,?,?)", (phone, text, (NOW - timedelta(days=days_ago)).isoformat()))
        con.commit()

    def dnc(phone="+1" + AGENT):
        con.execute("INSERT INTO dnc VALUES (?)", (phone,))
        con.commit()
    yield cli, add, dnc, tmp_path
    con.close()


def _check(cli, tmp_path):
    return cli.check(AGENT, BODY, deal=dict(DEAL), now=NOW, state_dir=tmp_path)


def test_no_inbound_keeps_the_dnc_hold(ledger):
    cli, add, dnc, tmp = ledger
    assert "National DNC" in _check(cli, tmp)


def test_a_recent_inbound_lifts_the_hold(ledger):
    cli, add, dnc, tmp = ledger
    add("sure, either is fine.")
    assert _check(cli, tmp) == ""


def test_an_inbound_older_than_30_days_keeps_the_hold(ledger):
    cli, add, dnc, tmp = ledger
    add("sure", days_ago=31)
    assert "National DNC" in _check(cli, tmp)


@pytest.mark.parametrize("stop", ["STOP", "Please don't text me", "remove me", "unsubscribe"])
def test_any_opt_out_ever_keeps_the_hold(ledger, stop):
    cli, add, dnc, tmp = ledger
    add(stop, days_ago=20)
    add("ok sounds good", days_ago=1)
    assert "National DNC" in _check(cli, tmp)


def test_the_dnc_table_keeps_the_hold(ledger):
    cli, add, dnc, tmp = ledger
    add("yes")
    dnc()
    assert "National DNC" in _check(cli, tmp)


def test_another_numbers_inbound_does_not_count(ledger):
    cli, add, dnc, tmp = ledger
    add("yes", phone="+15555550199")
    assert "National DNC" in _check(cli, tmp)


def test_an_unreadable_ledger_fails_closed(ledger, tmp_path):
    cli, add, dnc, tmp = ledger
    assert cli.replying_to_inbound(AGENT, NOW, tmp_path / "missing" / "nowhere") is False


def test_the_other_gates_still_apply_to_a_reply(ledger):
    cli, add, dnc, tmp = ledger
    add("yes")
    assert "in-person" in cli.check(AGENT, "Can I meet you in person Monday?", deal=dict(DEAL), now=NOW, state_dir=tmp)


def _invite(tmp, source="email_request:<abc@x>", permitted=1):
    con = sqlite3.connect(tmp / "sms_compliance.db")
    con.execute("CREATE TABLE IF NOT EXISTS consent (phone TEXT PRIMARY KEY, sms_permitted INTEGER, consent_source TEXT)")
    con.execute("INSERT OR REPLACE INTO consent VALUES (?,?,?)", ("+1" + AGENT, permitted, source))
    con.commit()
    con.close()


def test_a_written_email_invitation_lifts_the_hold(ledger):
    cli, add, dnc, tmp = ledger
    _invite(tmp)
    assert _check(cli, tmp) == ""


def test_other_consent_sources_keep_the_hold(ledger):
    cli, add, dnc, tmp = ledger
    _invite(tmp, source="b2b_operator")
    assert "National DNC" in _check(cli, tmp)


def test_an_invitation_never_beats_a_stop(ledger):
    cli, add, dnc, tmp = ledger
    _invite(tmp)
    add("STOP")
    assert "National DNC" in _check(cli, tmp)
    dnc()
    assert "National DNC" in _check(cli, tmp)
