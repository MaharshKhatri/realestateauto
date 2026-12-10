from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace

from fastapi.testclient import TestClient
from pypdf import PdfReader
import pytest

from engine import (
    anthropic_dispo_brain as brain, deal_ledger, desk_dispatch, desk_inbound, desk_state,
    media_analyzer, offer_letter, sms_copy, sms_negotiator,
)
from engine.auto_negotiator import GmailIO, imap_scoped_search
from engine.sms_gateway import create_app
from test_auto_negotiator import hub, inb
from test_v52_autonomous_sms import NOW, SELLER, live, seller_deal


@pytest.mark.parametrize("prompt,response", [
    ("Are you located in Detroit? Are you an investor?",
     "I'm an investor buying as a principal and I close through a local title company. Would Thursday at 2 PM work to walk it?"),
    ("Who are you with?", "I'm Maharsh Khatri with Khatri Acquisitions, a direct cash investor. Would Thursday at 2 PM work for a walkthrough?"),
    ("I will connect you with my business partner", "Sounds good. Could you loop your partner in here so we can set a walkthrough?"),
])
def test_sonnet_first_answers_without_local_drafts(monkeypatch, prompt, response):
    calls = []
    monkeypatch.setattr(sms_negotiator.ac, "api_key", lambda: "test")

    def mock(model, **kwargs):
        calls.append((model, kwargs))
        return SimpleNamespace(text=response)

    monkeypatch.setattr(sms_negotiator.ac, "call", mock)
    reply = sms_negotiator.Reply(("Could we walk it Friday?",))
    assert sms_negotiator._choose(reply, [{"direction": "in", "body": prompt}], {}, NOW, inbound=prompt,
                                  deal={"city": "Detroit", "ask": 100000}) == response
    model, req = calls[0]
    assert model == sms_negotiator.ac.SONNET and req["max_tokens"] == sms_negotiator.REDRAFT_MAX_TOKENS and req["timeout"] == 18
    assert "Could we walk it Friday?" not in req["messages"][0]["content"]
    assert sms_copy.gsm_length(response) <= 300


def test_haiku_fallback_and_explicit_guard_reason(monkeypatch, caplog):
    models = []
    monkeypatch.setattr(sms_negotiator.ac, "api_key", lambda: "test")

    def mock(model, **_):
        models.append(model)
        if model == sms_negotiator.ac.SONNET:
            raise sms_negotiator.ac.ApiError("unavailable", kind="timeout")
        return SimpleNamespace(text="🔥 Let's sign the purchase agreement.")

    monkeypatch.setattr(sms_negotiator.ac, "call", mock)
    reply = sms_negotiator.Reply(("Would Friday at 2 PM work to walk it?",))
    assert sms_negotiator._choose(reply, [], {}, NOW) == reply.options[0]
    assert models == [sms_negotiator.ac.SONNET, sms_negotiator.ac.HAIKU]
    assert "two-segment GSM-7 limit" in caplog.text


def test_off_market_and_reopening_are_live_cash_paths(live, monkeypatch):
    monkeypatch.setattr(brain, "registry", lambda: [])
    key = seller_deal()
    live.inbound("We're taking it off the market.")
    assert deal_ledger.doc()["deals"][key]["stage"] == "DEAD"          # v5.6 item 9: "off the market" is dead again
    assert "backup" in live.sent[-1]["text"]
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as doc:
        deal = doc["deals"][key]
        deal["stage"] = "DEAD"
        deal.pop("sms_counters", None)
    live.inbound("What is your offer? The roof was replaced.")
    row = deal_ledger.doc()["deals"][key]
    assert row["stage"] == "FLOOR_CONFIRMED" and row["priority"] == 0
    assert row["offer_engaged"]


def test_photo_id_and_walkthrough_confirm_once(live, monkeypatch):
    key = seller_deal()
    alerts = []
    monkeypatch.setattr(sms_negotiator.desk_alerts, "emit", lambda *args: alerts.append(args))
    live.inbound("Friday at 2:30 PM works for the walkthrough.")
    assert "confirmed for Friday at 2:30 PM" in live.sent[-1]["text"]
    live.inbound("Friday at 2:30 PM is good for the walkthrough.")
    assert len(live.sent) == 1
    live.inbound("Need a copy of your driver's license for lockbox.")
    assert not sms_negotiator._LICENSE.search("Need a copy of your driver's license")
    assert "photo ID" in live.sent[-1]["text"] and "backup" not in live.sent[-1]["text"]
    assert deal_ledger.doc()["deals"][key]["sms_walkthrough_confirmed"] is True
    assert any("Photo ID requested" in row[1] for row in alerts)
    assert sms_copy.street("8118 7th Avenue S 7th Ave") == "8118 7th Ave S"


@pytest.mark.parametrize(("state", "citation"), [("IN", "IC 32-21-16.5-4"), ("OH", "R.C. 5301.95"), ("TN", "equitable-interest")])
def test_offer_pdf_is_nonbinding_one_page(live, state, citation):
    deal = {"id": state, "street": "15 Edith St", "state": state, "city": "Example", "zip": "12345"}
    path = offer_letter.generate(deal, 49000, NOW)
    pdf = PdfReader(path)
    assert len(pdf.pages) == 1
    text = pdf.pages[0].extract_text()
    assert citation in text and "NON-BINDING CASH OFFER" in text and "$49,000" in text
    assert offer_letter.generate(deal, 49000, NOW + timedelta(hours=1)) == path


def test_sms_emailed_offer_before_receipt_and_dedupes(live, monkeypatch):
    monkeypatch.setenv("AUTO_LOI_ENABLED", "1")                     # v5.6 kill switch, default off
    key = seller_deal()
    na = sms_negotiator.ai_negotiator._na()
    monkeypatch.setattr(na, "load_accounts", lambda: [na.Account("primary", "operator@example.test", "test", True)])
    monkeypatch.setattr(na, "ownership_block", lambda: None)
    monkeypatch.setattr(na, "suppression_reason", lambda *_: "")
    monkeypatch.setattr(na, "load_state", lambda: {"sends": [], "accounts": {}})
    monkeypatch.setattr(na, "dispatch_guard", lambda *_: nullcontext())
    monkeypatch.setattr(na, "outbox_add", lambda **_: {"intent_id": "mock"})
    monkeypatch.setattr(na, "outbox_update", lambda *_, **__: None)
    monkeypatch.setattr(na, "_append_log", lambda *_, **__: None)
    monkeypatch.setattr(offer_letter.mailbox_pool, "ready", lambda *_: True)
    events = []

    def smtp(msg, **_):
        events.append(("email", msg["To"], [part.get_filename() for part in msg.walk() if part.get_filename()]))
        assert not live.sent

    monkeypatch.setattr(na, "send_smtp", smtp)
    live.inbound("Send your written offer to Realtoradamwalter@gmail.com.")
    assert events[0][1] == "realtoradamwalter@gmail.com" and events[0][2][0].endswith("_loi.pdf")
    assert "just emailed" in live.sent[-1]["text"]
    live.inbound("Please email the written offer to Realtoradamwalter@gmail.com.")
    assert len([e for e in events if e[1] == "realtoradamwalter@gmail.com"]) == 1     # v5.7 [SMS-REPLY] self-mails are not offers
    assert len(deal_ledger.doc()["deals"][key]["offer_letters_sent"]) == 1


def test_metro_blast_stages_every_match_and_unlocks(hub, live, monkeypatch):
    monkeypatch.setenv("METRO_BLAST_ENABLED", "1")                  # v5.6 kill switch, default off
    na = hub.na
    monkeypatch.setattr(na, "load_partner_queue", lambda: [])
    monkeypatch.setattr(na, "suppression_reason", lambda *_: "")
    people = [{"email": f"buyer{i}@example.test", "name": f"Cash Buyer {i}", "market": "Columbus OH",
               "max_price": 175000, "email_verdict": "SAFE_TO_EMAIL"} for i in range(6)]
    people += [{"email": "outsider@example.test", "market": "San Antonio TX", "email_verdict": "SAFE_TO_EMAIL"}]
    monkeypatch.setattr(brain, "registry", lambda: people)
    key = deal_ledger.upsert("751 Sunbury Rd", "OH", NOW, city="Columbus", zip="43219", ask=125000,
                             facts={"price_floor": 120000, "occupancy": "vacant"}, stage="FLOOR_CONFIRMED",
                             agent_email="agent@example.test", underwriting={"flip_max": 160000})
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 6
    assert brain.dispatch_metro_buyer_blast(key, NOW) == 0
    row = deal_ledger.doc()["deals"][key]
    pitches = list(row["actions"].values())
    assert row["priority"] == 0 and len(pitches) == 6
    assert all('Reply "Confirmed"' in p["body"] and "Sunbury" not in p["body"] and "agent@example.test" not in p["body"] for p in pitches)
    pitch = pitches[0]
    desk_dispatch.finish(key, pitch["id"], "sent", "<metro@example.test>", "pool3", NOW)
    incoming = inb(hub, "Confirmed", sender=pitch["to"], in_reply_to="<metro@example.test>")
    assert brain.confirm_packet_terms(incoming, "Confirmed") == [key]
    monkeypatch.setattr("engine.photo_packer.build", lambda *_a, **_k: ["/tmp/deal-sheet.pdf"])
    body, attachments, _, unlocked = brain.buyer_packet_reply(incoming, {}, {}, "Confirmed", NOW, "Buyer")
    assert "751 Sunbury Rd" in body and attachments and unlocked == [key]


def test_gmail_tail_and_fair_share(hub):
    calls = []

    class Gmail:
        host = "imap.gmail.com"

        def uid(self, action, charset, *criteria):
            calls.append(criteria)
            return ("NO", []) if criteria[0] == "X-GM-RAW" else ("OK", [b"844 845"])

        def response(self, key):
            assert key == "UIDNEXT"
            return "UIDNEXT", [b"1344"]

    assert imap_scoped_search(Gmail(), 3, "", tail=True)[0] == "OK"
    assert calls == [("X-GM-RAW", '"newer_than:3d"'), ("UID", "844:*")]
    accounts = [hub.na.Account("primary", "main@example.test", "test", True)]
    accounts += [hub.na.Account(f"pool{i}", f"pool{i}@example.test", "test") for i in range(1, 11)]
    used = {a.id: 0 for a in accounts}
    caps = {a.id: 28 if a.id != "pool2" else 2 for a in accounts}
    for _ in range(202):
        choice = hub.na.fair_share_mailbox(accounts, used, caps)
        used[choice.id] += 1
    assert max(n for a, n in used.items() if a != "pool2") - min(n for a, n in used.items() if a != "pool2") <= 1
    assert used["pool2"] <= 2


def test_portal_and_voice_are_attributed_to_the_property(hub, live, monkeypatch):
    key = seller_deal()
    message = inb(hub, "Photos: https://listing.rapattoni.com/example", sender="mlsemail@rapattoni.com",
                  subject="208 W Woodland Street pictures")
    monkeypatch.setattr(media_analyzer, "inspect", lambda *_: [{"file": "interior.jpg", "facts": {"media_condition": "updated kitchen"}}])
    assert desk_inbound.ingest_relay(message, NOW)
    row = deal_ledger.doc()["deals"][key]
    assert "interior.jpg" in row["media"]
    voice = hub.na.gv
    monkeypatch.setattr(voice, "kind", lambda *_: "text")
    monkeypatch.setattr(voice, "relay_phone", lambda *_: SELLER)
    monkeypatch.setattr(voice, "strip_voice", lambda text: text)
    message = inb(hub, "Seller needs $54,000.", sender="relay@txt.voice.google.com", uid=2)
    assert desk_inbound.ingest_relay(message, NOW)
    assert deal_ledger.doc()["deals"][key]["facts"]["price_floor"] == 54000


def test_desk_filters_admin_and_renders_operations(live, monkeypatch):
    deal_ledger.upsert("Quick template review for TX", "TX", NOW)
    seller_deal()
    path = brain.pd.registry_path()
    desk_state.atomic(path, '{"buyers":[{"full_name":"Helen Sample","email":"buyer@example.test","phone":"513-555-0123"}]}')
    monkeypatch.setenv("DESK_VIEW_TOKEN", "test-private")
    page = TestClient(create_app(live.gateway)).get("/desk?token=test-private")
    assert page.status_code == 200 and "Quick template review" not in page.text
    for label in ("Helen Sample", "buyer@example.test", "513-555-0123", "Needs Human Action",
                  "Written Offer Letters Sent", "Active Metro Buyer Blasts", "11-Mailbox Daily Utilization"):
        assert label in page.text
