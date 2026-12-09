import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from nacl.signing import SigningKey

from engine.sms_gateway import (
    InboundMessage,
    ProviderResult,
    QuietHoursError,
    SMSContact,
    SMSGateway,
    SMSGatewayConfig,
    SMSInFlight,
    SMSSuppressed,
    TelnyxProvider,
    TwilioProvider,
    create_app,
    verify_telnyx_signature,
    verify_twilio_signature,
)

NOW = datetime(2026, 12, 3, 14, 0, tzinfo=UTC)  # 09:00 ET
FROM = "+16145550100"
TO = "+16145550101"


class FakeProvider:
    def __init__(self, name="fake", fail_accepted=None):
        self.name = name
        self.calls = []
        self.fail_accepted = fail_accepted

    def send_sms(self, *, to, from_number, body, idempotency_key):
        self.calls.append(
            {
                "to": to,
                "from_number": from_number,
                "body": body,
                "idempotency_key": idempotency_key,
            }
        )
        if self.fail_accepted is not None:
            from engine.sms_gateway import ProviderError

            raise ProviderError(
                self.name,
                "synthetic failure",
                accepted=self.fail_accepted,
                status_code=400,
            )
        return ProviderResult(
            provider=self.name,
            message_id=f"{self.name}-message-001",
            status="queued",
            raw={},
        )


class FakeNegotiator:
    def __init__(self):
        self.messages = []

    async def handle_inbound(self, message):
        self.messages.append(dict(message))


def config_for(tmp_path, **overrides):
    values = {
        "state_dir": tmp_path,
        "default_from_number": FROM,
        "recipient_daily_cap": 3,
        "sender_daily_cap": 500,
    }
    values.update(overrides)
    return SMSGatewayConfig(**values)


def permitted_contact(**overrides):
    values = {
        "phone": TO,
        "timezone": "America/New_York",
        "sms_permitted": True,
        "consent_source": "synthetic_written_opt_in",
        "business_line": True,
    }
    values.update(overrides)
    return SMSContact(**values)


def test_telnyx_ed25519_signature_and_replay_window():
    signing_key = SigningKey(b"\x07" * 32)
    public_key = base64.b64encode(signing_key.verify_key.encode()).decode()
    body = b'{"data":{"event_type":"message.received"}}'
    timestamp = str(int(NOW.timestamp()))
    signature = base64.b64encode(
        signing_key.sign(timestamp.encode() + b"|" + body).signature
    ).decode()
    assert verify_telnyx_signature(
        raw_body=body,
        signature_b64=signature,
        timestamp=timestamp,
        public_key_b64=public_key,
        now=NOW,
    )
    assert not verify_telnyx_signature(
        raw_body=body + b" ",
        signature_b64=signature,
        timestamp=timestamp,
        public_key_b64=public_key,
        now=NOW,
    )
    assert not verify_telnyx_signature(
        raw_body=body,
        signature_b64=signature,
        timestamp=timestamp,
        public_key_b64=public_key,
        now=NOW + timedelta(minutes=6),
    )


def test_twilio_hmac_sha1_signature():
    token = "synthetic-auth-token"
    url = "https://sms.example.test/webhooks/sms/twilio"
    params = {"Body": "Hello", "From": TO, "To": FROM, "MessageSid": "SM123"}
    payload = url + "".join(key + params[key] for key in sorted(params))
    signature = base64.b64encode(
        hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()
    ).decode()
    assert verify_twilio_signature(
        auth_token=token, signature=signature, url=url, params=params
    )
    assert not verify_twilio_signature(
        auth_token=token,
        signature=signature,
        url=url,
        params={**params, "Body": "Tampered"},
    )


def test_send_requires_permission_and_writes_idempotency(tmp_path):
    provider = FakeProvider()
    gateway = SMSGateway(config_for(tmp_path), primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Synthetic scheduling message",
        idempotency_key="synthetic-send-001",
        now=NOW,
    )
    assert result.status == "sent"
    assert result.provider == "fake"
    assert provider.calls[0]["to"] == TO
    replay = gateway.send_sms(
        contact=permitted_contact(),
        body="Synthetic scheduling message",
        idempotency_key="synthetic-send-001",
        now=NOW,
    )
    assert replay.status == "sent"
    assert len(provider.calls) == 1


def test_stop_is_written_before_any_handoff_and_blocks_future_send(tmp_path):
    provider = FakeProvider()
    gateway = SMSGateway(config_for(tmp_path), primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    inbound = InboundMessage(
        provider="telnyx",
        event_id="evt-stop-1",
        message_id="msg-stop-1",
        from_phone=TO,
        to_phone=FROM,
        text="STOP",
        received_at=NOW,
    )
    result = gateway.receive_inbound(inbound, now=NOW)
    assert result.action == "stop"
    assert result.suppressed is True
    assert gateway.ledger.is_suppressed(TO)
    with pytest.raises(SMSSuppressed):
        gateway.send_sms(
            contact=permitted_contact(), body="Should not send", now=NOW
        )
    assert provider.calls == []


def test_quiet_hours_queues_for_0800_recipient_local(tmp_path):
    provider = FakeProvider()
    gateway = SMSGateway(config_for(tmp_path), primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    evening = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)  # 20:30 ET
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Queued until morning",
        idempotency_key="quiet-001",
        now=evening,
    )
    assert result.status == "queued"
    assert result.send_after == datetime(2026, 12, 4, 13, 0, tzinfo=UTC)
    assert provider.calls == []
    with pytest.raises(QuietHoursError):
        gateway.send_sms(
            contact=permitted_contact(),
            body="No queue requested",
            now=evening,
            queue_if_unavailable=False,
        )


def test_recipient_daily_cap_queues_next_day(tmp_path):
    provider = FakeProvider()
    config = config_for(tmp_path, recipient_daily_cap=1)
    gateway = SMSGateway(config, primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    first = gateway.send_sms(
        contact=permitted_contact(), body="First", idempotency_key="cap-1", now=NOW
    )
    second = gateway.send_sms(
        contact=permitted_contact(),
        body="Second",
        idempotency_key="cap-2",
        now=NOW + timedelta(hours=1),
    )
    assert first.status == "sent"
    assert second.status == "queued"
    assert second.send_after == datetime(2026, 12, 4, 13, 0, tzinfo=UTC)
    assert len(provider.calls) == 1


def test_telnyx_4xx_fails_over_to_twilio_before_acceptance(tmp_path):
    primary = FakeProvider("telnyx", fail_accepted=False)
    fallback = FakeProvider("twilio")
    gateway = SMSGateway(
        config_for(tmp_path), primary=primary, fallback=fallback, clock=lambda: NOW
    )
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Fallback test",
        idempotency_key="fallback-001",
        now=NOW,
    )
    assert result.status == "sent"
    assert result.provider == "twilio"
    assert len(primary.calls) == 1
    assert len(fallback.calls) == 1


def test_unknown_provider_outcome_does_not_blindly_fail_over(tmp_path):
    from engine.sms_gateway import ProviderError

    class UnknownOutcomeProvider(FakeProvider):
        def send_sms(self, *, to, from_number, body, idempotency_key):
            self.calls.append({"to": to, "body": body})
            raise ProviderError("telnyx", "read timeout", accepted=None)

    primary = UnknownOutcomeProvider("telnyx")
    fallback = FakeProvider("twilio")
    gateway = SMSGateway(
        config_for(tmp_path), primary=primary, fallback=fallback, clock=lambda: NOW
    )
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Unknown outcome",
        idempotency_key="unknown-001",
        now=NOW,
    )
    assert result.status == "unknown"
    assert fallback.calls == []


def test_telnyx_and_twilio_rest_adapters_with_mock_transport():
    def telnyx_handler(request):
        assert request.headers["authorization"] == "Bearer synthetic-key"
        payload = json.loads(request.content)
        assert payload["to"] == TO
        return httpx.Response(
            200, json={"data": {"id": "telnyx-123", "to": [{"status": "queued"}]}}
        )

    telnyx = TelnyxProvider(
        api_key="synthetic-key", transport=httpx.MockTransport(telnyx_handler)
    )
    result = telnyx.send_sms(
        to=TO, from_number=FROM, body="Synthetic", idempotency_key="id-1"
    )
    assert result.message_id == "telnyx-123"

    def twilio_handler(request):
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(201, json={"sid": "SM123", "status": "queued"})

    twilio = TwilioProvider(
        account_sid="ACsynthetic",
        auth_token="synthetic-token",
        transport=httpx.MockTransport(twilio_handler),
    )
    result = twilio.send_sms(
        to=TO, from_number=FROM, body="Synthetic", idempotency_key="id-2"
    )
    assert result.message_id == "SM123"


def test_signed_telnyx_stop_webhook_suppresses_before_response(tmp_path):
    signing_key = SigningKey(b"\x09" * 32)
    public_key = base64.b64encode(signing_key.verify_key.encode()).decode()
    config = config_for(tmp_path, telnyx_public_key=public_key)
    gateway = SMSGateway(config, primary=FakeProvider(), clock=lambda: NOW)
    negotiator = FakeNegotiator()
    app = create_app(gateway, negotiator)
    event = {
        "data": {
            "event_type": "message.received",
            "id": "evt-webhook-stop",
            "occurred_at": NOW.isoformat(),
            "payload": {
                "id": "msg-webhook-stop",
                "from": {"phone_number": TO},
                "to": [{"phone_number": FROM}],
                "text": "UNSUBSCRIBE",
                "media": [],
                "received_at": NOW.isoformat(),
            },
        }
    }
    raw = json.dumps(event, separators=(",", ":")).encode()
    timestamp = str(int(NOW.timestamp()))
    signature = base64.b64encode(
        signing_key.sign(timestamp.encode() + b"|" + raw).signature
    ).decode()
    with TestClient(app) as client:
        response = client.post(
            "/webhooks/sms/telnyx",
            content=raw,
            headers={
                "content-type": "application/json",
                "telnyx-signature-ed25519": signature,
                "telnyx-timestamp": timestamp,
            },
        )
    assert response.status_code == 200
    assert response.json()["action"] == "stop"
    assert gateway.ledger.is_suppressed(TO)
    assert negotiator.messages == []


def test_pending_handoff_is_persisted_for_normal_inbound(tmp_path):
    gateway = SMSGateway(config_for(tmp_path), primary=FakeProvider(), clock=lambda: NOW)
    inbound = InboundMessage(
        provider="twilio",
        event_id="SM-inbound-1",
        message_id="SM-inbound-1",
        from_phone=TO,
        to_phone=FROM,
        text="Can you send the inspection terms?",
        received_at=NOW,
    )
    gateway.receive_inbound(inbound, now=NOW)
    pending = gateway.ledger.pending_handoffs()
    assert len(pending) == 1
    assert pending[0]["handoff_status"] == "pending"


def test_stop_cancels_already_queued_outbox(tmp_path):
    gateway = SMSGateway(config_for(tmp_path), primary=FakeProvider(), clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    evening = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)
    queued = gateway.send_sms(
        contact=permitted_contact(),
        body="Queued then revoked",
        idempotency_key="queued-stop-001",
        now=evening,
    )
    assert queued.status == "queued"
    gateway.receive_inbound(
        InboundMessage(
            provider="telnyx",
            event_id="evt-stop-queued",
            message_id="msg-stop-queued",
            from_phone=TO,
            to_phone=FROM,
            text="STOP",
            received_at=evening,
        ),
        now=evening,
    )
    assert gateway.ledger.due_outbox(evening + timedelta(days=1)) == []


def test_explicit_nonacceptance_uses_fallback(tmp_path):
    from engine.sms_gateway import ProviderError

    class UnavailableProvider(FakeProvider):
        def send_sms(self, *, to, from_number, body, idempotency_key):
            self.calls.append({"to": to, "body": body})
            raise ProviderError(
                "telnyx", "HTTP 503", accepted=False, status_code=503
            )

    primary = UnavailableProvider("telnyx")
    fallback = FakeProvider("twilio")
    gateway = SMSGateway(
        config_for(tmp_path), primary=primary, fallback=fallback, clock=lambda: NOW
    )
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Failover after explicit 503",
        idempotency_key="fallback-503",
        now=NOW,
    )
    assert result.status == "sent"
    assert result.provider == "twilio"


def test_opt_out_classifier_does_not_suppress_normal_use_of_stop_or_end():
    from engine.sms_gateway import classify_inbound_text

    assert classify_inbound_text("STOP") == "stop"
    assert classify_inbound_text("Please stop.") == "stop"
    assert classify_inbound_text("Unsubscribe me") == "stop"
    assert classify_inbound_text("Do not text me") == "stop"
    assert classify_inbound_text("Can we stop by the property at the end of the day?") == "message"
    assert classify_inbound_text("Please cancel the Tuesday showing") == "message"
    assert classify_inbound_text("START") == "start"
    assert classify_inbound_text("HELP") == "help"


def test_signature_verifiers_accept_positional_arguments():
    from engine.sms_gateway import verify_telnyx_signature

    signing_key = SigningKey(b"\x03" * 32)
    public_key = base64.b64encode(signing_key.verify_key.encode()).decode()
    body = b'{"synthetic":true}'
    timestamp = str(int(NOW.timestamp()))
    signature = base64.b64encode(
        signing_key.sign(timestamp.encode() + b"|" + body).signature
    ).decode()
    assert verify_telnyx_signature(body, signature, timestamp, public_key, NOW)


def test_telnyx_ambiguous_500_is_unknown_and_never_blindly_fails_over(tmp_path):
    def unavailable(request):
        return httpx.Response(500, json={"errors": [{"title": "internal"}]})

    primary = TelnyxProvider(
        api_key="synthetic-key",
        transport=httpx.MockTransport(unavailable),
    )
    fallback = FakeProvider("twilio")
    gateway = SMSGateway(
        config_for(tmp_path), primary=primary, fallback=fallback, clock=lambda: NOW
    )
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Synthetic provider failure",
        idempotency_key="telnyx-500-unknown",
        now=NOW,
    )
    assert result.status == "unknown"
    assert fallback.calls == []
    row = gateway.ledger.outbound_status("telnyx-500-unknown")
    assert row["status"] == "unknown"


@pytest.mark.parametrize("status_code", [422, 503])
def test_telnyx_definitive_rejection_fails_over_to_twilio(
    tmp_path, status_code
):
    def rejected(request):
        return httpx.Response(
            status_code, json={"errors": [{"title": "rejected"}]}
        )

    primary = TelnyxProvider(
        api_key="synthetic-key",
        transport=httpx.MockTransport(rejected),
    )
    fallback = FakeProvider("twilio")
    gateway = SMSGateway(
        config_for(tmp_path), primary=primary, fallback=fallback, clock=lambda: NOW
    )
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Synthetic provider rejection",
        idempotency_key=f"telnyx-rejection-{status_code}",
        now=NOW,
    )
    assert result.status == "sent"
    assert result.provider == "twilio"
    assert len(fallback.calls) == 1


def test_idempotent_replay_is_returned_even_during_quiet_hours(tmp_path):
    provider = FakeProvider()
    gateway = SMSGateway(config_for(tmp_path), primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    first = gateway.send_sms(
        contact=permitted_contact(),
        body="Idempotent body",
        idempotency_key="replay-quiet",
        now=NOW,
    )
    evening = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)
    replay = gateway.send_sms(
        contact=permitted_contact(),
        body="Idempotent body",
        idempotency_key="replay-quiet",
        now=evening,
    )
    assert first.status == replay.status == "sent"
    assert len(provider.calls) == 1
    assert gateway.ledger.due_outbox(evening) == []


def test_idempotency_key_cannot_be_reused_for_a_different_body(tmp_path):
    provider = FakeProvider()
    gateway = SMSGateway(config_for(tmp_path), primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    gateway.send_sms(
        contact=permitted_contact(),
        body="Original body",
        idempotency_key="bound-key",
        now=NOW,
    )
    with pytest.raises(SMSInFlight):
        gateway.send_sms(
            contact=permitted_contact(),
            body="Different body",
            idempotency_key="bound-key",
            now=NOW,
        )
    assert len(provider.calls) == 1


def test_twilio_can_be_used_when_it_is_the_only_configured_provider(tmp_path):
    fallback = FakeProvider("twilio")
    gateway = SMSGateway(
        config_for(tmp_path), primary=None, fallback=fallback, clock=lambda: NOW
    )
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    result = gateway.send_sms(
        contact=permitted_contact(),
        body="Fallback-only provider",
        idempotency_key="fallback-only",
        now=NOW,
    )
    assert result.status == "sent"
    assert result.provider == "twilio"
    assert len(fallback.calls) == 1


def test_handoff_claim_prevents_duplicate_negotiator_execution(tmp_path):
    gateway = SMSGateway(config_for(tmp_path), primary=FakeProvider(), clock=lambda: NOW)
    message = InboundMessage(
        provider="telnyx",
        event_id="evt-claim-1",
        message_id="msg-claim-1",
        from_phone=TO,
        to_phone=FROM,
        text="Please revise the offer",
        received_at=NOW,
    )
    gateway.receive_inbound(message, now=NOW)
    assert gateway.ledger.begin_handoff("telnyx", "evt-claim-1", now=NOW)
    assert not gateway.ledger.begin_handoff(
        "telnyx",
        "evt-claim-1",
        now=NOW + timedelta(minutes=1),
    )
    assert gateway.ledger.begin_handoff(
        "telnyx",
        "evt-claim-1",
        now=NOW + timedelta(minutes=11),
    )
    gateway.ledger.mark_handoff("telnyx", "evt-claim-1", error=None)
    assert not gateway.ledger.begin_handoff(
        "telnyx",
        "evt-claim-1",
        now=NOW + timedelta(minutes=30),
    )


def test_no_text_carries_the_opt_out_notice_not_even_the_first(tmp_path):
    """v5.9 (operator 2026-12-09): no carrier STOP notice on any outbound text; an old queued body loses it at send time."""
    provider = FakeProvider()
    gateway = SMSGateway(config_for(tmp_path), primary=provider, clock=lambda: NOW)
    gateway.ledger.upsert_contact(permitted_contact(), now=NOW)
    gateway.send_sms(
        contact=permitted_contact(),
        body="The inspection terms are attached in the thread.",
        idempotency_key="opt-out-append",
        now=NOW,
    )
    assert provider.calls[0]["body"] == "The inspection terms are attached in the thread."
    gateway.send_sms(contact=permitted_contact(), body="Following up on the inspection terms. Reply STOP to opt out.",
                     idempotency_key="second-text", now=NOW)
    assert provider.calls[1]["body"] == "Following up on the inspection terms."
