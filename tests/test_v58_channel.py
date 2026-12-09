"""v5.8 item 5: answer on the channel they last used; switch to a Telnyx text only after 48 h of silence with sms_permitted; nothing is ever
sent to a Google Voice relay address."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from engine import channel, deal_ledger as dl, gv_bridge

NOW = datetime(2026, 12, 9, 15, tzinfo=timezone.utc)
RELAY = "15135550100.13135550189.abcDEF@txt.voice.google.com"


def deal(**kw):
    return {"id": "d", "agent_email": "agent@example.com", "agent_phone": "+13135550189", "last_seller_at": NOW.isoformat(), **kw}


def test_email_answers_email_and_text_answers_text():
    assert channel.pick(deal(last_channel="email"), NOW + timedelta(hours=2), permitted=lambda p: True) == "email"
    assert channel.pick(deal(last_channel="sms"), NOW, permitted=lambda p: False) == "sms"


def test_after_48h_of_silence_a_text_only_with_permission():
    quiet = NOW + timedelta(hours=49)
    assert channel.pick(deal(last_channel="email"), quiet, permitted=lambda p: True) == "sms"
    assert channel.pick(deal(last_channel="email"), quiet, permitted=lambda p: False) == "email"
    assert channel.pick(deal(last_channel="email"), NOW + timedelta(hours=47), permitted=lambda p: True) == "email"
    sent = deal(last_channel="email", actions={"a": {"status": "sent", "updated": (NOW + timedelta(hours=40)).isoformat()}})
    assert channel.pick(sent, quiet, permitted=lambda p: True) == "email"               # our own e-mail restarts the 48 h


def test_the_ledger_records_the_channel_of_each_seller_message(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    key = dl.upsert("8 Example St", "OH", NOW, city="Dayton", agent_email="agent@example.com")
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="+13135550189", role="seller", text="It is vacant.", message_id="t1", now=NOW,
                         thread={"channel": "sms"})
    assert dl.doc()["deals"][key]["last_channel"] == "sms"
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.apply_message(doc["deals"][key], who="agent@example.com", role="seller", text="Roof is 10 years old.", message_id="<e1>",
                         now=NOW + timedelta(minutes=5), thread={"message_id": "<e1>"})
    assert dl.doc()["deals"][key]["last_channel"] == "email"


def test_no_smtp_message_reaches_a_voice_relay():
    msg = EmailMessage()
    msg["To"] = RELAY
    with pytest.raises(channel.VoiceSendRefused):
        channel.refuse_voice_relay(msg)
    msg = EmailMessage()
    msg["To"], msg["Cc"] = "agent@example.com", RELAY
    with pytest.raises(channel.VoiceSendRefused):
        channel.refuse_voice_relay(msg)
    ok = EmailMessage()
    ok["To"] = "agent@example.com"
    channel.refuse_voice_relay(ok)
    with pytest.raises(channel.VoiceSendRefused):
        gv_bridge.send_via_gmail(RELAY, {}, "Thanks!")


def test_the_sender_refuses_a_relay_before_signing_in(monkeypatch):
    from engine.auto_negotiator import _na
    na = _na()
    monkeypatch.setattr(na.smtplib, "SMTP_SSL", lambda *a, **k: pytest.fail("must not connect"))
    msg = EmailMessage()
    msg["To"] = RELAY
    with pytest.raises(channel.VoiceSendRefused):
        na.send_smtp(msg)


def test_the_desk_routes_a_texting_sellers_reply_to_telnyx(tmp_path, monkeypatch):
    monkeypatch.setenv("DESK_STATE_DIR", str(tmp_path))
    from engine import desk_dispatch, sms_transport
    routed = []
    monkeypatch.setattr(sms_transport, "enqueue_action", lambda d, a, now: routed.append(a["to"]) or True)
    d = deal(last_channel="sms", state="OH", street="9 Example St")
    assert channel.pick(d, NOW) == "sms"
    # the dispatcher's own branch: a seller e-mail action becomes a Telnyx queue row for the agent's phone
    key = dl.upsert("9 Example St", "OH", NOW, city="Dayton", agent_email="agent@example.com", agent_phone="+13135550189",
                    last_channel="sms")
    with dl.desk_state.edit(dl.path(), {"deals": {}}) as doc:
        dl.enqueue(doc["deals"][key], "reply", "agent@example.com", "Thanks, is it vacant?", "t", thread={"message_id": "<m>"})
    monkeypatch.setattr(desk_dispatch.outreach_policy, "open_now", lambda *a: True)
    desk_dispatch.dispatch(NOW, [], {"sends": []}, {}, {})
    assert routed == ["+13135550189"]
    assert any(a["status"] == "routed_sms" for a in dl.doc()["deals"][key]["actions"].values())
