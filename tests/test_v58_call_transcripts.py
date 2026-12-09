"""v5.8 item 7: a [CALL] e-mail or pasted transcript -> house, price, agent, e-mail and phone; contacts fuzzy-matched to what we already know
(Gmail Sent / Inbox, queues, the deal ledger); the operator is asked only below 0.85."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from engine import call_transcripts as ct, deal_ledger as dl, desk_alerts

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
CALL = ("[CALL] Spoke with Quinn Example about 14 Example Ave. Seller wants 88k, roof is 20 years old. "
        "His email is quinn at sample racks dot com and cell 513 555 0199.")


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    alerts = []
    monkeypatch.setattr(desk_alerts, "emit", lambda kind, entity, body, **kw: alerts.append((kind, entity, body)) or True)
    return alerts


def test_parse_reads_the_house_price_agent_email_and_phone():
    p = ct.parse(CALL)
    assert p.house == "14 Example Ave" and p.price == 88_000 and p.agent == "Quinn Example"
    assert p.emails == ["quinn@sampleracks.com"] and p.phones == ["5135550199"]


def test_sampleracks_matches_the_existing_samplerex_address():
    assert ct.email_score("quinn@sampleracks.com", "quinn@samplerex.com") >= ct.THRESHOLD
    out = ct.resolve(ct.parse(CALL), {"quinn@samplerex.com", "pat@other.com"}, {"5135550199"})
    assert out["email"] == "quinn@samplerex.com" and out["phone"] == "+15135550199" and out["ask"] == []


@pytest.mark.parametrize("heard,known,ok", [("5135550199", "5135550198", True), ("5135550199", "5135550919", True),
                                            ("5135550199", "2125550100", False)])
def test_phone_matches(heard, known, ok):
    assert (ct.phone_score(heard, known) >= ct.THRESHOLD) is ok


def test_no_match_above_085_asks_the_operator_and_fills_nothing(desk):
    key = dl.upsert("14 Example Ave", "OH", NOW, city="Dayton")
    out = ct.process(CALL, NOW, known=({"someone@else.com"}, set()))
    assert out["email"] == "" and out["phone"] == "" and {a["kind"] for a in out["ask"]} == {"email", "phone"}
    d = dl.doc()["deals"][key]
    assert not d.get("agent_email") and not d.get("agent_phone")
    assert [a[0] for a in desk] == ["CALL-LOG"] and "NEED YOUR CHECK" in desk[0][2]


def test_a_match_fills_the_deal_and_mails_nothing(desk):
    key = dl.upsert("14 Example Ave", "OH", NOW, city="Dayton")
    out = ct.process(CALL, NOW, known=({"quinn@samplerex.com"}, {"5135550199"}))
    d = dl.doc()["deals"][key]
    assert out["deal"] == key and d["agent_email"] == "quinn@samplerex.com" and d["agent_phone"] == "+15135550199"
    assert d["agent_name"] == "Quinn Example" and d["call_notes"][0]["price"] == 88_000
    assert desk == []


def test_the_call_mail_cursor_moves_only_after_handling(desk, monkeypatch):
    dl.upsert("14 Example Ave", "OH", NOW, city="Dayton")
    monkeypatch.setattr(ct, "known_contacts", lambda now, live=True: ({"quinn@samplerex.com"}, {"5135550199"}))
    monkeypatch.setattr(ct, "FETCH", lambda now, after: [(7, CALL)] if after < 7 else [])
    assert ct.tick(NOW) == {"calls_logged": 1}
    assert ct.tick(NOW) == {"calls_logged": 0}
    monkeypatch.setattr(ct, "FETCH", lambda now, after: (_ for _ in ()).throw(OSError("imap down")))
    assert ct.tick(NOW) == {"call_mail_error": 1}


def test_voice_relay_addresses_are_never_candidates(desk, monkeypatch):
    dl.upsert("15 Example Ave", "OH", NOW, city="Dayton", agent_email="1.2.tok@txt.voice.google.com")
    emails, _ = ct.known_contacts(NOW, live=False)
    assert not any(e.endswith("txt.voice.google.com") for e in emails)
