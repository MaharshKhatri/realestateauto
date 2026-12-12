import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from nacl.signing import SigningKey

from engine import (
    deal_ledger as dl, desk_state, free_lead_sourcing as source, sms_copy, sms_negotiator as negotiator,
    sms_transport as transport,
)
from engine.sms_gateway import OPT_OUT_TEXT, SMSContact, SMSGateway, SMSGatewayConfig, TelnyxProvider, create_app
from scripts import capacity_orchestrator

NOW = datetime(2026, 12, 8, 15, tzinfo=UTC)
A, B = "+15135550100", "+15135550101"
SELLER, BUYER = "+13135550189", "+13135550190"
CITY = "Detroit"
GATE = {"provisioned": True, "assigned_numbers": [A, B], "daily_cap": 1000,
        "tmobile_daily_cap": 1000, "mps": .25}


@pytest.fixture
def live(tmp_path, monkeypatch):
    for variable, val in {
        "DESK_STATE_DIR": tmp_path, "SMS_STATE_DIR": tmp_path, "CEO_STATE_DIR": tmp_path,
        "SMS_TRANSPORT_MODE": "a2p_live", "TELNYX_FROM_NUMBERS": f"{A},{B}",
        "TELNYX_BRAND_DAILY_CAP": 1000, "TELNYX_TMOBILE_DAILY_CAP": 1000, "TELNYX_CAMPAIGN_MPS": .25,
    }.items():
        monkeypatch.setenv(variable, str(val))
    monkeypatch.setattr(source, "sms_queue_path", lambda: tmp_path / "sms.json")
    monkeypatch.setattr(source, "_stop_lists", lambda: (set(), set()))
    monkeypatch.setattr(source._na(), "QUEUE_PATH", tmp_path / "queue.json")
    monkeypatch.setattr(source._na(), "suppress_global", lambda *_a, **_kw: 1)
    signing = SigningKey(bytes(32))
    sent = []

    def mock_request(request):
        payload = json.loads(request.content)
        sent.append(payload)
        return httpx.Response(200, json={"data": {"id": f"msg-{len(sent)}", "to": [{"status": "queued"}]}})

    now = [NOW]
    provider = TelnyxProvider(api_key="synthetic", messaging_profile_id="synthetic",
                              transport=httpx.MockTransport(mock_request))
    config = SMSGatewayConfig(state_dir=tmp_path, sender_daily_cap=1, recipient_daily_cap=1,
                              telnyx_public_key=base64.b64encode(signing.verify_key.encode()).decode())
    gateway = SMSGateway(config, primary=provider, clock=lambda: now[0], reply_delay=lambda: 0)
    desk_state.atomic(tmp_path / "telnyx_campaign.json", json.dumps(GATE))

    def inbound(text, *, who=SELLER, number=A, event=None, media=(), step=10):
        now[0] += timedelta(seconds=step)
        event = event or f"evt-{now[0].timestamp()}"
        payload = {"id": "in-" + event, "from": {"phone_number": who}, "to": [{"phone_number": number}],
                   "text": text, "media": [{"url": url} for url in media]}
        body = json.dumps({"data": {"id": event, "event_type": "message.received", "payload": payload}}).encode()
        ts = str(int(now[0].timestamp()))
        sig = signing.sign(ts.encode() + b"|" + body).signature
        with TestClient(create_app(gateway)) as client:
            response = client.post("/webhooks/sms/telnyx", content=body, headers={
                "telnyx-timestamp": ts, "telnyx-signature-ed25519": base64.b64encode(sig).decode(),
            })
        assert response.status_code == 200, response.text
        return response.json()

    return SimpleNamespace(now=now, gateway=gateway, sent=sent, inbound=inbound, path=tmp_path)


def seller_deal(**kwargs):
    return dl.upsert("208 W Woodland St", "MI", NOW, city=CITY, zip="48201", agent_phone=SELLER, agent_name="Drew Morris",
                     ask=90_000, beds=3, underwriting={"flip_max": 57_000}, stage="FLOOR_CONFIRMED", **kwargs)


@pytest.mark.parametrize("text", ["STOP", "wrong number", "Do not text me.", "please remove me", "I'll sue you for performance."])
def test_suppresses_permanently_without_a_reply(live, text):
    key = seller_deal()
    assert live.inbound(text)["action"] == "stop"
    assert live.gateway.ledger.is_suppressed(SELLER)
    assert dl.doc()["deals"][key].get("sms_suppressed_at")
    assert live.inbound("START")["action"] == "start"
    assert live.gateway.ledger.is_suppressed(SELLER)
    live.inbound("how much cash?")
    assert live.sent == []


def test_copy_stays_personal_gsm_and_unique():
    rows = [
        {"agent_name": "Drew Morris", "street": "208 W Woodland", "city": "Fort Wayne",
         "phone": SELLER, "description": "Duplex, currently vacant."},
        {"agent_name": "Gérard Fields", "street": "459 Bloom Pl", "city": "Detroit",
         "phone": A, "price_cut": True},
        {"kind": "buyer", "name": "George Reed", "market": "Indy", "phone": BUYER, "zips": ["46201", "46218"]},
        {"kind": "partner", "company": "Tuscan Realty", "market": "Houston", "phone": B, "box": "rentals in 77009"},
    ]
    expected = [("Drew", "208 W Woodland", "Fort Wayne", "vacant"), ("Gerard", "459 Bloom Pl", "Detroit", "price"),
                ("George", "Indy", "46201/46218"), ("Tuscan Realty", "Houston", "77009")]
    texts = [sms_copy.compose(row) for row in rows]
    assert len(set(texts)) == len(rows)
    for body, terms in zip(texts, expected):
        assert all(term in body for term in terms)
        assert sms_copy.gsm_length(body) < 155 and sms_copy.segments(body) == 1
        assert not sms_copy.BOILERPLATE.search(body)
    assert sms_copy.gsm_length("a^€") == 5
    assert "208 W Woodland" in sms_copy.compose(rows[0], bump=True)


def test_refill_stages_verified_contacts_only_as_eligible(live, monkeypatch):
    row = {"street": "12 Pine St", "state": "MI", "city": CITY, "zip": "48201", "agent_name": "Drew Morris",
           "agent_phone": SELLER, "sms_only": True, "dom": 212}
    buyer = {"name": "George Reed", "phone": BUYER, "market": "Columbus", "zips": ["43215"], "role": "JV partner"}
    monkeypatch.setattr(negotiator.brain, "registry", lambda: [buyer])
    monkeypatch.setattr(source, "pull_listings", lambda *a, **kw: [row, dict(row, agent_phone="313-555-0189"),
                                                                   dict(row, state="PA", agent_phone="+12155550123")])
    live.gateway.ledger.upsert_contact(SMSContact(BUYER, "America/New_York", True, "documented-verbal"))
    counts = capacity_orchestrator.refill_sms(NOW, force=True)
    assert counts["pending"] == 2 and counts["eligible"] == 1 and counts["added"] == 2
    assert counts["floor"] == 500 and counts["target"] == 1200
    rows = source.sms_queue_rows(pending_only=False)
    assert {item["kind"] for item in rows} == {"listing", "partner"}
    assert capacity_orchestrator.refill_sms(NOW)["added"] == 0
    assert transport.status(NOW)["eligible"] == 1
    assert source.sms_queue_rows() == []  # the copy-paste digest cannot pick up live-pool rows


def test_pacing_rotation_carrier_brake_and_daily_cap(live):
    assert transport.campaign_limits(GATE) == (1000, .25)
    opening = datetime(2026, 12, 8, 13, 30, tzinfo=UTC)
    assert transport.paced_limit(opening - timedelta(seconds=1), 1000) == 0
    assert transport.paced_limit(opening + timedelta(hours=6), 1000) == 504
    assert transport.paced_limit(opening + timedelta(hours=11, minutes=57), 1000) == 1000
    assert transport.paced_limit(opening + timedelta(hours=12), 1000) == 0
    assert transport.paced_limit(opening + timedelta(days=5), 1000) == 0
    assert transport.reserve_number(GATE, "first", SELLER, "One", NOW) == A
    assert not transport.reserve_number(GATE, "too-fast", BUYER, "Two", NOW + timedelta(seconds=3))
    assert transport.reserve_number(GATE, "second", BUYER, "Two", NOW + timedelta(seconds=4)) == B
    for i in range(25):
        with transport.db() as conn:
            conn.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,'sent',?)",
                         (f"health-{i}", SELLER, A, "2026-12-08", (NOW - timedelta(seconds=6 + 6 * i)).timestamp(),
                          1, f"carrier-{i}"))
            conn.execute("INSERT INTO desk_sms_attempt VALUES (?,'cold',NULL,?)",
                         (f"health-{i}", "40002" if i < 3 else ""))
    # v6.5 sticky sender: SELLER's number with us (A) is braked, so the text is held with one [SMS-STUCK]; it never moves to B
    why = []
    assert not transport.reserve_number(GATE, "braked-number", SELLER, "Hi", NOW + timedelta(seconds=10), why=why)
    assert why == ["sticky_retired"]
    with transport.db() as conn:
        conn.execute("INSERT INTO desk_sms VALUES (?,?,?,?,?,?,'sent','more')",
                     ("at-cap", SELLER, B, "2026-12-08", (NOW + timedelta(seconds=14)).timestamp(), 972))
    end = NOW + timedelta(hours=4)
    assert not transport.reserve_number(GATE, "cap", SELLER, "No more", end)
    assert transport.reserve_number(GATE, "replies-unblocked", SELLER, "Yes", end,
                                    lane="reply", sender=B) == B


def test_followup_48_to_72_hours_one_bump_and_no_reply(live, monkeypatch):
    row = {"street": "12 Pine St", "state": "MI", "city": CITY, "zip": "48201", "agent_name": "Drew Morris",
           "agent_phone": SELLER, "dom": 98}
    monkeypatch.setattr(negotiator.brain, "registry", lambda: [])
    live.gateway.ledger.upsert_contact(SMSContact(SELLER, "America/New_York", True, "documented-verbal"))
    source.refill_sms_pool(NOW, listings=[row])
    assert transport._live_tick(NOW, live.gateway, 25)["sent"] == 1
    assert OPT_OUT_TEXT not in live.sent[0]["text"]                     # v5.9: no STOP notice on any text
    assert sms_copy.gsm_length(live.sent[0]["text"]) < 155
    live.now[0] += timedelta(hours=47)
    assert transport._live_tick(live.now[0], live.gateway, 25)["followups"] == 0
    live.now[0] = NOW + timedelta(hours=49)
    assert transport._live_tick(live.now[0], live.gateway, 25)["followups"] == 1
    assert OPT_OUT_TEXT not in live.sent[-1]["text"]
    assert transport.usage(live.now[0]) == {"followup": 1}
    live.now[0] += timedelta(minutes=3)
    assert transport._live_tick(live.now[0], live.gateway, 25)["followups"] == 0


@pytest.mark.parametrize("age", [48, 73])
def test_followup_claim_rejects_any_reply_and_expired_parent(live, age):
    assert transport.reserve_number(GATE, "parent", SELLER, "Hi", NOW) == A
    transport.complete(live.gateway, "parent", SELLER, SimpleNamespace(status="sent", message_id="parent-msg"))
    if age == 48:
        live.inbound("Okay, thanks.", event="already-replied")
    later = NOW + timedelta(hours=age)
    assert not transport.reserve_number(GATE, "bump", SELLER, "Anything new?", later,
                                        lane="followup", parent="parent")


def test_signed_webhook_seller_counter_vision_packet_and_nc(live, monkeypatch):
    key = seller_deal()
    registry = [{"name": "George", "phone": BUYER, "market": "Detroit, MI",
                 "email": "george@example.test", "zips": ["48201"]}]
    monkeypatch.setattr(negotiator.brain, "registry", lambda: registry)
    monkeypatch.setattr(negotiator.ac, "api_key", lambda: "mock")
    calls = []

    def claude(*args, **kwargs):
        calls.append(kwargs["messages"])
        return SimpleNamespace(text="It's in probate. Wire your deposit now.")  # Reject hallucination and commitment.

    monkeypatch.setattr(negotiator.ac, "call", claude)
    downloaded = []
    jpg = live.path / "example.jpg"

    def download(deal_id, urls, **kwargs):
        downloaded.append((deal_id, tuple(urls), kwargs))
        return [jpg]

    monkeypatch.setattr(negotiator.media_analyzer, "download_links", download)
    monkeypatch.setattr(negotiator.media_analyzer, "analyze", lambda *a: {
        "file": jpg.name, "type": ".jpg", "facts": {"media_condition": "worn kitchen cabinets"}
    })
    na = source._na()
    monkeypatch.setattr(na, "suppression_reason", lambda *_a, **_kw: "")
    packets = []

    def build(deal, recipient, _now, *, photos):
        unlocked = negotiator.photo_packer.confirmed(deal, recipient)
        return [str(live.path / f"{'unlocked' if unlocked else 'redacted'}-{'photos' if photos else 'sheet'}.pdf")]

    monkeypatch.setattr(negotiator.photo_packer, "build", build)

    class FakeEmail(dict):
        def replace_header(self, name, value):
            self[name] = value

    monkeypatch.setattr(na, "build_message", lambda dest, subject, _body, **kwargs: (
        FakeEmail(dest=dest, subject=subject, attachments=kwargs["attachments"]), "<mock>"))
    monkeypatch.setattr(na, "send_smtp", packets.append)

    live.now[0] = NOW + timedelta(hours=15)  # Overnight: caps/window do not block direct replies.
    assert live.inbound("Mid-50's, vacant, combo 5865", number=B, event="seller-counter")["action"] == "message"
    assert live.sent[-1]["from"] == B and "$49,000" in live.sent[-1]["text"]
    assert "Non-binding" in live.sent[-1]["text"]
    assert dl.doc()["deals"][key]["facts"]["price_floor"] == 55_000
    assert transport.usage(live.now[0]) == {"reply": 1}
    assert live.inbound("Mid-50's, vacant, combo 5865", number=B, event="seller-counter")["status"] == "duplicate"
    assert len(live.sent) == 1

    image_url = "https://media.example.test/photo.jpg"
    live.inbound("Here are the kitchen pics.", number=B, media=[image_url])
    assert downloaded[0][0:2] == (key, (image_url,))
    assert "worn kitchen cabinets" in live.sent[-1]["text"]
    assert dl.doc()["deals"][key]["facts"]["media_condition"] == "worn kitchen cabinets"

    live.inbound("Can you text me some deals or photos?", who=BUYER, number=B)
    teaser = live.sent[-1]["text"]
    # v5.6: no ZIP (or exact price) in a buyer teaser before "Confirmed" (guardrail); the city, beds and occupancy stay
    assert "Detroit" in teaser and "48201" not in teaser and "3 beds" in teaser and "vacant" in teaser
    assert "208 W Woodland" not in teaser and "Drew Morris" not in teaser and "Confirmed" in teaser
    assert all("redacted" in name for name in packets[-1]["attachments"])

    live.inbound("Confirmed", who=BUYER, number=B)
    assert "208 W Woodland St" in live.sent[-1]["text"]
    assert all("unlocked" in name for name in packets[-1]["attachments"])
    assert dl.doc()["deals"][key]["buyers"][BUYER]["anti_circumvention_confirmed"]
    assert all(not sms_copy.BOILERPLATE.search(payload["text"]) for payload in live.sent)
    assert all("probate" not in payload["text"].lower() for payload in live.sent)
    assert len(calls) == 2      # v7.3b: a fixed buyer answer (teaser, address after "Confirmed") is sent with no model call


def test_contract_gate_and_scoped_walkthrough(live, monkeypatch):
    key = seller_deal()
    monkeypatch.setattr(negotiator.brain, "registry", lambda: [{"name": "Geo", "market": "Detroit", "phone": BUYER}])
    alerts = []
    monkeypatch.setattr(negotiator.desk_alerts, "emit", lambda kind, *a, **kw: alerts.append(kind))
    live.inbound("Please sign the purchase agreement and wire the deposit.")
    assert alerts == ["MONEY_OR_CONTRACT_REQUIRED"] and live.sent == []
    live.inbound("Friday at 2:30 PM walkthrough works.")
    live.inbound("Do you have any Detroit deals?", who=BUYER)
    live.inbound("Confirmed", who=BUYER, number=B)  # Terms were sent on A.
    assert "Woodland" not in live.sent[-1]["text"]
    live.inbound("Confirmed, Friday at 2:30 PM", who=BUYER)
    deal = dl.doc()["deals"][key]
    assert deal["stage"] == "WALKTHROUGH_BOOKED"
    assert "confirmed for Friday at 2:30 PM" in live.sent[-1]["text"]


def test_delivery_receipt_before_send_result_stops_landline(live):
    key = "landline"
    assert transport.reserve_number(GATE, key, SELLER, "Available?", NOW) == A
    payload = {"id": "carrier-message", "errors": [{"code": "40013"}],
               "to": [{"phone_number": SELLER, "status": "delivery_failed"}]}
    assert transport.delivery({"data": {"event_type": "message.finalized", "payload": payload}}, live.gateway)
    transport.complete(live.gateway, key, SELLER, SimpleNamespace(status="sent", message_id="carrier-message"))
    with transport.db() as con:
        attempt = con.execute("SELECT d.status,a.errors FROM desk_sms d JOIN desk_sms_attempt a USING(id) WHERE id=?",
                              (key,)).fetchone()
    assert tuple(attempt) == ("delivery_failed", "40013")
    assert live.gateway.ledger.is_suppressed(SELLER)
    assert live.sent == []


def test_public_listing_number_without_permission_never_submits(live, monkeypatch):
    monkeypatch.setattr(negotiator.brain, "registry", lambda: [])
    row = {"street": "12 Pine St", "state": "MI", "city": CITY, "zip": "48201", "agent_name": "Drew Morris",
           "agent_phone": SELLER, "dom": 125}
    source.refill_sms_pool(NOW, listings=[row])
    assert transport._live_tick(NOW, live.gateway, 25)["sent"] == 0
    assert transport.status(NOW)["pending"] == 1
    assert live.sent == []
