import asyncio
import sys
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from engine import (
    anthropic_dispo_brain as brain, deal_ledger, desk_state, free_lead_sourcing as sourcing,
    media_analyzer, outreach_policy, sms_copy, sms_negotiator, sms_transport,
)
from engine.auto_negotiator import Attachment, GmailIO, imap_scoped_search
from engine.sms_gateway import CeoNegotiatorHandoff, InboundMessage, ProviderError, _run_handoff, create_app
from test_ai_negotiator import MON_10, ai, pending, run, setup
from test_auto_negotiator import hub, inb
from test_v52_autonomous_sms import A, B, BUYER, GATE, NOW, SELLER, live, seller_deal


def test_dunbar_files_advance_to_an_offer(ai, monkeypatch):
    ai.hub.an.set_llm_mode("priced_live")
    _, io = setup(ai, "Vacant. The roof needs repair. See attached.", street="21 W Dunbar Rd",
                  item={"ask": 150000, "arv": 225000, "rehab_all_in": 25000})
    incoming = io.mail[("pool3", "inbox")][0]
    incoming.attachments.append(Attachment("job-files (7).zip", "application/zip", 2000, data=b"PK"))
    monkeypatch.setattr(media_analyzer, "inspect", lambda *_: [{
        "file": "roof.jpg", "type": ".jpg", "text": "", "facts": {"media_rehab": 25000, "media_arv": 225000},
    }])
    assert run(ai, io).get("ai_scheduled") == 1
    reply, = pending(ai).values()
    assert reply["numbers"]
    assert "cash as-is" in reply["body"] and "10-14 day close" in reply["body"]
    assert "present that number" in reply["body"] and reply["body"].count("?") == 1


def test_clifton_receives_two_redacted_metro_pitches(hub, monkeypatch):
    monkeypatch.setattr(brain, "registry", lambda: [])
    monkeypatch.setattr(brain.pd, "registry_path", lambda: hub.na.DROPS / "verified_buyers.json")
    monkeypatch.setattr(brain.packs, "registry_lock_path", lambda: hub.na.DROPS / "verified_buyers.json.lock")
    monkeypatch.setattr("engine.photo_packer.build", lambda *_, **__: [])
    keys = [deal_ledger.upsert(street, "OH", MON_10, city="Columbus", zip=zip_code, ask=ask,
                               rehab=25000, underwriting={"arv": arv}, stage="CONDITION_KNOWN")
            for street, zip_code, ask, arv in [
                ("751 Sunbury Rd", "43219", 125000, 260000),
                ("97 S Oakley Ave", "43204", 100000, 250000),
                ("250 E Woodrow Ave", "43207", 190000, 270000),
            ]]
    text = "I'm buying in Columbus 43206. All-in under $200K, $250K+ ARV."
    message = inb(hub, text, sender="clifton@example.test")
    body, _, terms, unlocked = brain.buyer_packet_reply(message, {}, {}, text, MON_10, "Clifton")
    assert set(terms) == set(keys[:2]) and not unlocked
    assert 'Reply "Confirmed"' in body and "Columbus" in body
    assert "Sunbury" not in body and "Oakley" not in body and "under contract" not in body


def test_ali_floor_and_listing_photos_are_not_reasked(ai):
    text = "The seller needs to net $120,000. Pictures are on Zillow. Tenant pays $1,200. Lease ends 3-1-27."
    known = deal_ledger.facts(text)
    assert known["price_floor"] == 120000 and known["photos_external"] and known["lease_end"] == "3-1-27"
    proposed = ("Hi Ali,\n\nWhat does the seller need to net? Could you send the pictures? "
                "When does the lease end? How much rent is paid? Would Friday at 2 PM work for a walkthrough?")
    assert ai.mod.distinct_questions(proposed, [], known) == "Hi Ali,\n\nWould Friday at 2 PM work for a walkthrough?"
    body = ai.hub.na._warm_followup_body({"street": "21 W Dunbar Rd", "agent_name": "Ali Sweazy"},
                                         1, "OH", None, now=MON_10, history=[{"text": text}])
    assert "seller's price" in body and "recorded phone video" in body and "walkthrough?" not in body   # v6.2c-2: never a live time
    assert "net?" not in body and "pictures?" not in body


@pytest.mark.parametrize(("message", "needle"), [
    ("Can you book through ShowingTime?", "ShowingTime"),
    ("Are you working with an agent?", "unrepresented principal buyer"),
    ("Is he a licensed agent?", "I'm not a licensed agent; I'm buying for myself or an investment partner."),   # v5.6 item 7
    ("What offer do you have in mind?", "$49,000"),
    ("It's already under contract.", "backup"),
    ("Have them call me.", "call"),
])
def test_claude_seller_replies_have_context_and_grounded_fallback(live, monkeypatch, message, needle):
    seller_deal()
    monkeypatch.setattr(sms_negotiator.ac, "api_key", lambda: "test")
    mock = []

    def respond(*args, **kwargs):
        mock.append(kwargs["messages"][0]["content"])
        return SimpleNamespace(text="I am a licensed agent with guaranteed funding. Wire a deposit now.")

    monkeypatch.setattr(sms_negotiator.ac, "call", respond)
    monkeypatch.setattr(sms_negotiator.desk_alerts, "emit", lambda *_args, **_kwargs: True)
    live.inbound(message)
    body, = (entry["text"] for entry in live.sent)
    assert needle in body
    assert sms_copy.gsm_length(body) <= 240
    assert message in mock[0] and "offer_range" in mock[0]
    assert "I am a licensed agent" not in body and "deposit" not in body


def test_claude_can_compose_new_sms_and_cannot_repeat(live, monkeypatch):
    seller_deal()
    monkeypatch.setattr(sms_negotiator.ac, "api_key", lambda: "test")
    candidate = "I can buy as an unrepresented principal. Could we walk it Wednesday at 2 PM?"
    monkeypatch.setattr(sms_negotiator.ac, "call", lambda *_, **__: SimpleNamespace(text=candidate))
    live.inbound("Do you have an agent?")
    assert live.sent[-1]["text"] == candidate
    live.inbound("Are you working with an agent?")
    assert sum(row["text"] == candidate for row in live.sent) == 1
    history = [{"body": candidate, "direction": "out"}]
    assert sms_negotiator._repeated(candidate.replace("walk it", "walk it together"), history)


def test_debounce_coalesces_and_carrier_duplicates_are_ignored(live, monkeypatch):
    gateway = live.gateway
    gateway.reply_delay = lambda: 40
    received = []
    monkeypatch.setattr(sms_negotiator, "handle", lambda _gateway, envelope: received.append(envelope))
    handoff = CeoNegotiatorHandoff(gateway=gateway)

    def record(event, body, second):
        live.now[0] = NOW + timedelta(seconds=second)
        message = InboundMessage("telnyx", event, event, SELLER, A, body, live.now[0])
        return message, gateway.receive_inbound(message)

    first, result = record("first", "Vacant", 0)
    assert not result.duplicate
    assert record("carrier-copy", "  VACANT  ", 1)[1].duplicate
    second, result = record("second", "Actually rented for $1,200 per month", 12)
    assert not result.duplicate
    asyncio.run(_run_handoff(gateway, handoff, first, wait=False))
    assert received == []
    live.now[0] = NOW + timedelta(seconds=40)

    async def dispatch():
        await asyncio.gather(_run_handoff(gateway, handoff, first, wait=False),
                             _run_handoff(gateway, handoff, second, wait=False))

    asyncio.run(dispatch())
    assert len(received) == 1
    assert received[0]["text"] == "Vacant\nActually rented for $1,200 per month"
    assert deal_ledger.facts(received[0]["text"])["occupancy"] == "rented"
    assert not gateway.ledger.pending_handoffs(now=live.now[0])
    assert record("after-window", "Vacant", 301)[1].duplicate is False


@pytest.mark.parametrize("area", ("800", "833", "844", "855", "866", "877", "888"))
def test_toll_free_never_queued_or_dispatched(live, monkeypatch, area):
    monkeypatch.setenv("SMS_DIRECT_B2B", "1")
    phone = "+1" + area + "6609202"
    row = {"phone": phone, "street": "123 Oak St", "city": "Detroit", "state": "MI", "kind": "listing",
           "id": "legacy", "deal_id": "fixture", "agent_name": "Pat", "pool": True}
    assert sourcing.sms_queue_add([row])["added"] == 0
    monkeypatch.setattr(sourcing, "sms_queue_rows", lambda **_: [row])
    assert sms_transport._program_rows(NOW, live.gateway, intent_only=True) == ([], [])


def test_only_true_filter_rejections_strike_sender(live):
    with sms_transport.db(live.path) as con:
        for n in range(25):
            con.execute("INSERT INTO desk_sms VALUES(?,?,?,?,?,?,'sent','')",
                        (f"attempt-{n}", SELLER, A, "2026-12-08", NOW.timestamp() - n, 1))
            con.execute("INSERT INTO desk_sms_attempt(id,lane) VALUES(?,'cold')", (f"attempt-{n}",))
    for n, code in enumerate(("30006", "21614", "40013", "40302", "40305", "40002", "40300", "40003")):
        phone = f"+1313555020{n}"
        sms_transport.complete(live.gateway, f"attempt-{n}", phone,
                               error=ProviderError("telnyx", "rejected", codes=(code,), accepted=False))
        assert live.gateway.ledger.is_suppressed(phone) == (n < 5 or code == "40300")   # v6.1: 40300 = the recipient's STOP: dead
        with sms_transport.db(live.path) as con:
            brake = sms_transport.carrier_brake(con, A, NOW)
            assert brake["strikes"] == max(0, n - 4)
            assert brake["throttled"] == (n == 7)
    assert sms_transport.reserve_number(GATE, "new", BUYER, "Test", NOW + timedelta(seconds=10), state_dir=live.path) == B


def test_zip_for_email_and_drive_blocks_traversal_and_expansion(tmp_path, monkeypatch):
    monkeypatch.setattr(media_analyzer, "ROOT", tmp_path / "media")
    bundle = BytesIO()
    with ZipFile(bundle, "w") as archive:
        archive.writestr("interior/kitchen.jpg", b"photo")
        archive.writestr("numbers.pdf", b"pdf")
        archive.writestr("../outside.jpg", b"no")
        archive.writestr(r"C:\escape.pdf", b"no")
    data = bundle.getvalue()
    part = Attachment("job-files (7).zip", "application/octet-stream", len(data), data=data)
    monkeypatch.setattr(media_analyzer, "analyze", lambda path, _: path.suffix)
    inbound = SimpleNamespace(property_attachments=media_analyzer.property_attachments([part]), text="")
    assert set(media_analyzer.inspect("att", inbound, NOW)) == {".jpg", ".pdf"}
    monkeypatch.setattr(media_analyzer, "_public_fetch", lambda url, _: (
        url, "application/octet-stream", data, 'attachment; filename="job-files (7).zip"'))
    found = media_analyzer.download_links("drive", ["https://drive.google.com/file/d/test123/view"])
    assert {path.suffix for path in found} == {".jpg", ".pdf"}
    assert not (tmp_path / "outside.jpg").exists()
    monkeypatch.setattr(media_analyzer, "MAX_ARCHIVE_FILES", 2)
    assert media_analyzer.unpack("too-many", data) == []


def test_gmail_raw_scope_fallback_and_folder_reconnect(hub, monkeypatch):
    log = []

    class Conn:
        host = "imap.gmail.com"

        def select(self, folder, **_):
            self.folder = folder
            return "OK", []

        def uid(self, action, charset, *args):
            log.append((self.folder, args))
            if self.folder == "INBOX" and len(log) == 1:
                raise TimeoutError("reconnect")
            return ("NO" if self.folder == '"Spam"' and args[0] == "X-GM-RAW" else "OK"), [b""]

        def shutdown(self):
            pass

    monkeypatch.setattr(sys.modules[GmailIO.__module__], "THREAD_ID_SEARCH", False)   # v8.2.6: the needle-search fallback path
    io = GmailIO()
    monkeypatch.setattr(io.na, "imap_connect", lambda _acct: (Conn(), "test@example.test"))
    monkeypatch.setattr(io.na, "_sent_folder", lambda _: "Sent")
    monkeypatch.setattr(io.na, "_spam_folder", lambda _: "Spam")
    msg = inb(hub, "Vacant.", mailbox="primary")
    assert io.thread_messages("primary", msg) == [msg] and not io.thread_errors
    assert log[0] == log[1] and log[0][1][:2] == ("X-GM-RAW", '"newer_than:60d"')
    assert any(folder == '"Spam"' and args[0] == "SINCE" for folder, args in log)
    conn = Conn()
    conn.select("INBOX")
    imap_scoped_search(conn, 7, "01-Dec-2026")
    assert log[-1][1] == ("X-GM-RAW", '"newer_than:7d"')


def test_old_cold_copy_is_cleaned_and_templates_are_generic():
    generic = "Is it vacant, tenant-occupied, or an estate / probate?"
    assert "probate" not in outreach_policy.listing_copy(generic)
    assert "probate" in outreach_policy.listing_copy(generic, "Estate sale. Subject to probate.")
    assert "or an estate/probate" not in Path("outreach_copy/templates.json").read_text()


def test_viewer_requires_token_and_reads_live_sms_and_deals(live, monkeypatch):
    key = seller_deal()
    sms_transport.bind(SELLER, key, "seller", "agent@example.test")
    live.inbound("Vacant. Can you make an offer? <b>listing</b>")
    monkeypatch.setenv("DESK_TOKEN", "legacy-token")
    monkeypatch.delenv("DESK_VIEW_TOKEN", raising=False)
    client = TestClient(create_app(live.gateway))
    for path in ("/desk", "/desk/api/status"):
        assert client.get(path + "?token=legacy-token").status_code == 404
    monkeypatch.setenv("DESK_VIEW_TOKEN", "private-token")
    assert client.get("/desk?token=wrong").status_code == 404
    assert client.post("/desk?token=private-token").status_code == 405
    page = client.get("/desk?token=private-token")
    assert page.status_code == 200 and "208 W Woodland St" in page.text
    assert "&lt;b&gt;listing&lt;/b&gt;" in page.text and "private-token" not in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    response = client.get("/desk/api/status", headers={"Authorization": "Bearer private-token"})
    assert response.status_code == 200
    payload = response.json()
    [thread] = payload["sms"]["threads"]
    assert [entry["direction"] for entry in thread["messages"]] == ["in", "out"]
    assert thread["deals"][0]["ask"] == 90000 and payload["sms"]["segments_today"]["reply"] > 0
    assert "no-store" in response.headers["cache-control"]
