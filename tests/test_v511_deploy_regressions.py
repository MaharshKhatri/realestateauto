from datetime import timedelta
from email.message import EmailMessage
from types import SimpleNamespace

import pytest
from reportlab.pdfgen.canvas import Canvas

from engine import ceo_research_tools as research, deal_ledger, listing_waterfall as waterfall, media_analyzer
from test_ai_negotiator import D, MON_10, ai, llm_log, pending, run, setup
from test_auto_negotiator import hub, inb


@pytest.mark.parametrize(("response", "expected"), [
    ({"success": True, "data": {"markdown": "Property details", "metadata": {"statusCode": 200}}}, "Property details"),
    ({"success": False, "data": {"markdown": "API error page"}}, None),
    ({"success": True, "data": {"markdown": "Blocked target", "metadata": {"statusCode": "403"}}}, None),
    ({"success": True, "data": {"markdown": {"invalid": "shape"}}}, None),
])
def test_remaining_firecrawl_callers_use_v2_and_parse_the_v2_envelope(monkeypatch, response, expected):
    target = "https://listing.example.com/property"
    endpoint = "https://api.firecrawl.dev/v2/scrape"

    def research_request(provider, _cache, method, url, _now, **kwargs):
        if provider == "jina":
            return None
        assert provider == "firecrawl" and (method, url) == ("POST", endpoint)
        assert kwargs["json"] == {"url": target, "formats": ["markdown"]}
        return response

    def waterfall_request(method, url, **kwargs):
        assert (method, url) == ("POST", endpoint)
        assert kwargs["json"] == {"url": target, "formats": ["markdown"]}
        return SimpleNamespace(status_code=200, json=lambda: response)

    monkeypatch.setattr(research, "_request", research_request)
    monkeypatch.setattr(waterfall, "circuit_open", lambda _provider: False)
    monkeypatch.setattr(waterfall, "_robots_allowed", lambda _url: True)
    monkeypatch.setattr(waterfall, "record_provider_success", lambda _provider: None)
    monkeypatch.setattr(waterfall.fls, "_env_key", lambda _key: "mock")
    monkeypatch.setattr(waterfall.fls, "_raw_policy", lambda: {})
    monkeypatch.setattr(waterfall.fls, "claim", lambda *_: True)
    monkeypatch.setattr(waterfall.fls, "_http", waterfall_request)
    assert research.fetch_markdown(target, MON_10) == expected
    assert waterfall._scrape_markdown_firecrawl(target, now=MON_10, dry=False) == expected


@pytest.mark.parametrize("subject", ["61 Example St — seller’s update 🏠\u00a0ready", "物件の資料🏠"])
def test_imap_thread_search_keeps_unicode_subject_matches_and_uses_ascii_queries(hub, monkeypatch, subject):
    buyer = "agent@brokerage.example.com"
    operator = "operator@example.com"

    def raw(mid, sender, recipient, title):
        msg = EmailMessage()
        msg["Message-ID"] = mid
        msg["From"], msg["To"], msg["Subject"] = sender, recipient, title
        msg["Date"] = MON_10
        msg.set_content("Message body")
        return msg.as_bytes()

    folders = {
        "INBOX": raw("<inbox@example.com>", buyer, operator, subject),
        "Sent": raw("<sent@example.com>", operator, buyer, subject),
        "Spam": raw("<spam@example.com>", buyer, operator, subject),
    }
    unrelated = raw("<other@example.com>", buyer, operator, subject + " (other deal)")
    queries = []

    class AsciiIMAP:
        def select(self, folder, *, readonly):
            assert readonly
            self.folder = folder.strip('"')
            return "OK", [b""]

        def uid(self, operation, *args):
            if operation == "search":
                for arg in args:
                    if isinstance(arg, str):
                        arg.encode("ascii")
                # v8.2.5: the subject search may be ANDed with the counterparty (HEADER Subject X HEADER From Y): record each pair
                pairs = [(args[i + 1], args[i + 2]) for i, a in enumerate(args[:-2]) if a == "HEADER"]
                for header, token in pairs:
                    queries.append((self.folder, header, token))
                return "OK", [b"1 2"] if pairs and pairs[0][0] in ("Subject", "From", "To") else [b""]
            uid = args[0]
            return "OK", [(b"meta", folders[self.folder] if uid == b"1" else unrelated)]

        def logout(self):
            return "OK", []

    monkeypatch.setattr(hub.na, "imap_connect", lambda _acct: (AsciiIMAP(), operator))
    monkeypatch.setattr(hub.na, "_sent_folder", lambda _conn: "Sent")
    monkeypatch.setattr(hub.na, "_spam_folder", lambda _conn: "Spam")
    io = hub.an.GmailIO()
    incoming = inb(hub, "Thanks", subject=f"Re: {subject}", mailbox="primary", in_reply_to="<référence@example.com>")
    history = io.thread_messages("primary", incoming)
    assert {m.message_id for m in history} == {incoming.message_id, "<inbox@example.com>", "<sent@example.com>", "<spam@example.com>"}
    if subject.startswith("61"):
        assert len([q for q in queries if q[1:] == ("Subject", '"61 Example St"')]) == 3
    else:
        assert {q[1] for q in queries} >= {"From", "To"}


@pytest.fixture
def broker_pdf(tmp_path):
    path = tmp_path / "document.pdf"
    pdf = Canvas(str(path))
    pdf.drawString(42, 720, "Information About Brokerage Services")
    pdf.drawString(42, 700, "Texas Real Estate Commission")
    pdf.save()
    return path.read_bytes()


@pytest.mark.parametrize("text", ["That’s good to know. Thank you", "Sounds good. Appreciate it.", "Hi Alex,\n\nNo problem."])
def test_sweep_closes_polite_ack_after_our_pass_even_with_an_iabs_pdf(ai, text, broker_pdf):
    street = "61 Example St"
    heard = text + "\n\nTexas IABS\nhttps://drive.google.com/file/d/example/view"
    api, io = setup(ai, heard, state="TX", street=street)
    incoming = io.mail[("pool3", "inbox")][0]
    incoming.attachments.append(ai.hub.an.Attachment("document.pdf", "application/pdf", len(broker_pdf), data=broker_pdf))
    our_pass = inb(ai.hub, "My numbers do not reach where the seller needs to be, so I will step back.",
                  subject=incoming.subject, folder="sent", when=incoming.date - timedelta(hours=1),
                  own=True, recipients=[incoming.sender])
    io.thread_messages = lambda *_: [our_pass, incoming]
    st = ai.hub.an.load_state()
    st["processed"] = [incoming.message_id]  # A sweep can see the original acknowledgment again.
    st["ai_pending"] = {ai.hub.na.normalize_street(street): {"mailbox": incoming.mailbox, "from": incoming.sender,
        "date": incoming.date.isoformat(), "message_id": incoming.message_id, "body": "Thanks for sending the property materials."}}
    ai.hub.an.save_state(st)

    out = ai.hub.an.run_once(MON_10, io=io, st_main=ai.hub.na.load_state(), queue=[io.item], days=14, sweep=True)
    assert out["ai_courtesy"] == 1 and not api.calls and not io.sent and not pending(ai)
    assert ai.hub.an.load_state()["closed_courtesy"][ai.hub.an.conv_key(incoming, street)] == incoming.message_id
    assert not ai.hub.an.load_approvals()["items"]


def test_new_counter_after_a_pass_can_be_answered(ai):
    api, io = setup(ai, "Thanks. The seller will take $93,000.", street="61 Example St")
    incoming = io.mail[("pool3", "inbox")][0]
    io.thread_messages = lambda *_: [inb(ai.hub, "I'll pass at that price.", folder="sent",
        when=incoming.date - timedelta(hours=1), own=True, recipients=[incoming.sender]), incoming]
    assert run(ai, io).get("ai_scheduled") == 1
    assert "number" in next(iter(pending(ai).values()))["body"] and not api.calls


def test_current_broker_boilerplate_and_older_media_do_not_ground_a_receipt(ai, monkeypatch, broker_pdf, tmp_path):
    street = "61 Example St"
    monkeypatch.setattr(media_analyzer, "ROOT", tmp_path / "media")
    key = deal_ledger.upsert(street, "MI", MON_10, media={"old": {"message_id": "<old@x>", "facts": {"media_arv": 120000}}})
    _, io = setup(ai, "The seller is still deciding.", street=street, script=lambda *_: D(
        "SEND_PRICE_FREE_REPLY", "Hi Pat,\n\nThanks for sending the property materials."))
    incoming = io.mail[("pool3", "inbox")][0]
    incoming.attachments += [
        ai.hub.an.Attachment("document.pdf", "application/pdf", len(broker_pdf), data=broker_pdf),
        ai.hub.an.Attachment("IABS-1.pdf", "application/pdf", 120_000),
        ai.hub.an.Attachment("broker-logo.png", "image/png", 70_000, inline=True),
    ]
    assert run(ai, io).get("ai_scheduled") == 1
    assert "MEDIA_RECEIPT" in {g["code"] for g in llm_log(ai)[-1]["gates"] if not g["ok"]}
    assert "property materials" not in next(iter(pending(ai).values()))["body"]
    assert set(deal_ledger.doc()["deals"][key]["media"]) == {"old"}
    assert not (media_analyzer.ROOT / key).exists()


@pytest.mark.parametrize("source", ["attachment", "link"])
def test_latest_property_materials_still_get_acknowledged(ai, monkeypatch, source, tmp_path):
    monkeypatch.setattr(media_analyzer, "ROOT", tmp_path / "media")
    monkeypatch.setattr(media_analyzer, "download_links", lambda *_args, **_kw: [])
    text = "Please take a look at https://www.redfin.com/OH/Sample/home/123" if source == "link" else "Attached is the CMA."
    api, io = setup(ai, text)
    if source == "attachment":
        io.mail[("pool3", "inbox")][0].attachments.append(ai.hub.an.Attachment("CMA.pdf", "application/pdf", 10_000))
    assert run(ai, io).get("ai_scheduled") == 1
    assert "Thanks for sending the property materials." in next(iter(pending(ai).values()))["body"] and not api.calls


def test_pre_upgrade_iabs_acknowledgment_is_dropped_before_smtp(ai, broker_pdf):
    api, io = setup(ai, "Thank you.")
    incoming = io.mail[("pool3", "inbox")][0]
    incoming.attachments.append(ai.hub.an.Attachment("document.pdf", "application/pdf", len(broker_pdf), data=broker_pdf))
    state = ai.hub.an.load_state()
    state["processed"] = [incoming.message_id]
    draft = "Hi Pat,\n\nThanks for sending the property materials."
    state["ai_pending"] = {ai.hub.na.normalize_street(io.item["street"]): {
        "mailbox": incoming.mailbox, "folder": incoming.folder, "uid": incoming.uid,
        "from": incoming.sender, "subject": incoming.subject, "references": incoming.references,
        "date": incoming.date.isoformat(), "message_id": incoming.message_id,
        "send_after": MON_10.isoformat(), "text": incoming.text, "body": draft, "raw_body": draft,
    }}
    ai.hub.an.save_state(state)
    run(ai, io)
    assert not io.sent and not pending(ai) and not api.calls
