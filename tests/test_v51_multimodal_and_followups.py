from datetime import timedelta
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from engine import deal_ledger, followup_scheduler as followups, media_analyzer, photo_packer
from test_ai_negotiator import D, MON_10, ai, llm_log, pending, run, setup
from test_auto_negotiator import FakeIO, hub, inb


@pytest.fixture(autouse=True)
def isolated_media(tmp_path, monkeypatch):
    monkeypatch.setenv("NATIONAL_AUTOPILOT_STATE_DIR", str(tmp_path / "desk"))
    monkeypatch.setattr(media_analyzer, "ROOT", tmp_path / "media")
    monkeypatch.setattr(photo_packer, "ROOT", tmp_path / "packets")


def opener(hub, *, age=49, kind="touch1", minutes=0):
    return {"timestamp": hub.na.utc_iso(MON_10 - timedelta(hours=age, minutes=minutes)),
            "to": "agent@example.com", "street": "71 Example St", "state": "OH",
            "message_id": "<open@example.com>", "status": "sent", "kind": kind,
            "account": "pool3", "subject": "71 Example St"}


def test_unanswered_lane_has_its_own_budget_and_enforces_spacing(hub, monkeypatch):
    na = hub.na
    account = FakeIO(hub).account("pool3")
    monkeypatch.setattr(na, "load_accounts", lambda: [account])
    monkeypatch.setattr(na, "inbound_messages", lambda *args, **kwargs: [])
    monkeypatch.setattr(na, "log_sends", lambda *args: [])
    monkeypatch.setattr(na.cold_guard, "dead_domain", lambda addr: None)        # no live DNS: example.com publishes a null MX
    original = opener(hub, age=47)
    state = {"sends": [original]}
    indexes = {account.id: na.SentIndex()}
    pick = lambda: followups.next_item(state, [], indexes, [account], MON_10)
    assert not pick()
    original.update(opener(hub, age=125))
    assert pick()[0]["kind"] == "touch2"
    stage2 = {**opener(hub, age=47, kind="touch2"), "message_id": "<bump@example.com>",
              "touch2_of": original["message_id"], "subject": "Re: 71 Example St"}
    state["sends"].append(stage2)
    assert not pick()
    stage2["timestamp"] = opener(hub, age=48)["timestamp"]
    assert pick()[0]["kind"] == "touch3"
    state["sends"].append({**stage2, "kind": "touch3", "message_id": "<bump3@example.com>"})
    assert not pick()

    state["sends"] += [{**stage2, "timestamp": na.utc_iso(MON_10 - timedelta(minutes=i)),
                        "to": f"lead{i}@example.com", "message_id": f"<b{i}@example.com>"} for i in range(15)]
    assert followups.used_today(state, MON_10, account.id) == na.UNANSWERED_FOLLOWUP_CAP_PER_ACCOUNT == 15
    assert na.sent_in_last(state, MON_10, account=account.id) == 0
    assert na.warm_followup_used(state, MON_10, account.id) == 0
    state["sends"].append(opener(hub, age=1))
    assert na.sent_in_last(state, MON_10, account=account.id) == 1


@pytest.mark.parametrize("reason", ["reply", "stop", "bounce", "under_contract", "manual"])
def test_unanswered_lane_checks_imap_and_suppressions(hub, monkeypatch, reason):
    na = hub.na
    account = FakeIO(hub).account("pool3")
    record = opener(hub)
    state = {"sends": [record]}
    index = na.SentIndex()
    inbox = []
    if reason == "reply":
        inbox = [{"from": "colleague@example.com", "thread": record["message_id"], "ts": MON_10, "subject": "Re: Listing"}]
    elif reason == "stop":
        monkeypatch.setattr(na, "suppression_reason", lambda *_: "STOP")
    elif reason == "bounce":
        inbox = [{"from": "postmaster@example.com", "thread": "", "ts": MON_10, "subject": "Undeliverable",
                  "failed_recipients": {record["to"]}}]
    elif reason == "under_contract":
        monkeypatch.setattr(na, "status_for", lambda _: {"status": "under_contract"})
    else:
        index.messages = [(MON_10 - timedelta(hours=4), {record["to"]}, "A manual note", "<other@x>")]
    monkeypatch.setattr(na, "inbound_messages", lambda *args, **kwargs: inbox)
    monkeypatch.setattr(na, "load_accounts", lambda: [account])
    monkeypatch.setattr(na, "log_sends", lambda *args: [])
    assert followups.next_item(state, [], {account.id: index}, [account], MON_10) is None


@pytest.mark.parametrize(("text", "expected"), [
    ("Mid-50's, vacant, combo 4712", "walkthrough"),
    ("Friday 2:30 PM walkthrough", "Friday 2:30 PM"),
    ("93K", "non-binding"),
    ("Mid-50's, vacant", "non-binding"),
])
def test_seller_floors_and_walkthroughs_send_without_verified_comps(ai, text, expected):
    ai.hub.an.set_llm_mode("priced_live")
    api, io = setup(ai, text, item={"arv_verified": False, "arv": None, "comps": [], "rehab_all_in": None})
    assert run(ai, io).get("ai_scheduled") == 1
    [reply] = pending(ai).values()
    assert expected in reply["body"]
    assert "4712" not in reply["body"] and not ai.hub.an.load_approvals()["items"]
    assert not api.calls
    assert run(ai, io, now=MON_10 + timedelta(minutes=2)).get("ai_sent") == 1


def test_probate_draft_falls_back_and_legal_threat_is_global_dnc(ai):
    _, io = setup(ai, "I have no clue what that means.", script=lambda *_: D(
        "ASK_FACTS", "Hi Pat,\n\nIs the property in probate?"))
    assert run(ai, io).get("ai_scheduled") == 1
    assert any(g["code"] == "GROUNDING" and not g["ok"] for g in llm_log(ai)[-1]["gates"])
    assert "probate" not in next(iter(pending(ai).values()))["body"].lower()
    assert not ai.hub.an.load_approvals()["items"]
    assert ai.mod.grounding("Is there fire damage?", ["Seller said fire damage."])[0]
    _, threatened = setup(ai, "I will sue you for performance.", uid=2)
    result = run(ai, threatened, now=MON_10 + timedelta(minutes=2))
    assert result["ai_stopped"] == 1
    assert ai.hub.na.suppression_reason("agent@brokerage.example.com", MON_10)
    assert not threatened.sent


def test_only_explicit_signature_or_wire_gets_contract_approval(ai):
    _, io = setup(ai, "Please sign the attached PSA.")
    assert run(ai, io).get("ai_escalated") == 1
    assert any(subject.startswith("[APPROVE-CONTRACT]") for subject, _ in io.selfmail)
    assert not pending(ai) and not io.sent


def test_buyer_requests_deals_and_unlocks_only_their_nc_packet(ai):
    street = "975 Example Ave"
    key = deal_ledger.upsert(street, "OH", MON_10, city="Columbus", beds=3, ask=83000,
                             agent_name="Do Not Share", mls_number="830071")
    _, io = setup(ai, "Too many questions, just show me what you have in Columbus.", track="partner",
                  state="OH", street=street, item={"city": "Columbus"})
    assert run(ai, io).get("ai_scheduled") == 1
    item = next(iter(pending(ai).values()))
    assert "Columbus" in item["body"] and "buy box" not in item["body"]
    assert item["subject"] == f"Re: {street}"
    [sheet] = item["attachments"]
    text = PdfReader(sheet).pages[0].extract_text()
    assert "Columbus" in text and street not in text and "Do Not Share" not in text and "830071" not in text
    assert run(ai, io, now=MON_10 + timedelta(minutes=2)).get("ai_sent") == 1
    box, message = io.sent[0]
    assert box == "pool3" and message["Subject"] == f"Re: {street}" and message.is_multipart()
    buyer = "agent@brokerage.example.com"
    assert not photo_packer.confirmed(deal_ledger.doc()["deals"][key], buyer)
    terms = message["Message-ID"]
    ack = inb(ai.hub, "Confirmed. We won't contact the seller or listing agent.", uid=2,
              in_reply_to=terms, subject=f"Re: {street}", when=MON_10 + timedelta(minutes=3))
    io.mail[("pool3", "inbox")].append(ack)
    assert run(ai, io, now=MON_10 + timedelta(minutes=4)).get("ai_scheduled") == 1
    [full] = next(iter(pending(ai).values()))["attachments"]
    assert street in PdfReader(full).pages[0].extract_text()
    refreshed = deal_ledger.doc()["deals"][key]
    assert photo_packer.confirmed(refreshed, buyer) and not photo_packer.confirmed(refreshed, "other@example.com")


def test_ingests_attachment_pdf_image_and_public_drive_into_ledger(hub, tmp_path, monkeypatch):
    from engine import desk_inbound
    pdf = tmp_path / "cma.pdf"
    canvas = Canvas(str(pdf))
    canvas.drawString(45, 720, "CMA for the subject house. ARV: $145,000. Rehab estimate: $22,000.")
    canvas.drawString(45, 690, "Closed comps were reviewed using recent sales in the area and all data supplied.")
    canvas.save()
    photo = tmp_path / "inside.jpg"
    Image.new("RGB", (120, 120), "tan").save(photo)
    monkeypatch.setattr(media_analyzer.ac, "api_key", lambda: "mock")
    monkeypatch.setattr(media_analyzer.ac, "call", lambda *args, **kwargs: type("Result", (), {"data": {
        "condition": "the interior finishes are worn", "arv_quote": "ARV: $145,000" if
        kwargs["messages"][0]["content"][0]["type"] == "text" else "",
        "rehab_quote": "Rehab estimate: $22,000" if kwargs["messages"][0]["content"][0]["type"] == "text" else "",
    }})())
    urls = []
    def fetch(url, _deadline):
        urls.append(url)
        return url, "image/jpeg", photo.read_bytes(), ""
    monkeypatch.setattr(media_analyzer, "_public_fetch", fetch)
    message = inb(hub, "Vacant. See https://drive.google.com/file/d/example/view",
                  attachments=[hub.an.Attachment("cma.pdf", "application/pdf", pdf.stat().st_size, data=pdf.read_bytes())])
    rec = {"street": "1 Example St", "state": "OH"}
    desk_inbound.observe(message, rec, [message], MON_10)
    deal = deal_ledger.doc()["deals"][deal_ledger.identifier(rec["street"], "OH")]
    assert urls == ["https://drive.google.com/uc?id=example&export=download"]
    assert deal["facts"]["media_arv"] == 145000 and deal["facts"]["media_rehab"] == 22000
    assert deal["facts"]["media_condition"] == "the interior finishes are worn"
    assert deal["facts"]["photos_available"] is True and len(deal["media"]) == 2


def test_photo_scrubber_removes_exif_crops_watermark_and_blocks_front(tmp_path):
    path = tmp_path / "123-Private-MLS.jpg"
    photo = Image.new("RGB", (1350, 900), "tan")
    ImageDraw.Draw(photo).rectangle((0, 850, 1350, 899), fill="black")
    exif = Image.Exif()
    exif[270] = "123 Private St"
    photo.save(path, exif=exif)
    tags = iter([
        {"scene": "interior", "identifiers": True, "bottom_watermark": True, "corner_watermark": False},
        {"scene": "interior", "identifiers": False, "bottom_watermark": False, "corner_watermark": False},
    ])
    data = photo_packer.scrub(path, MON_10, classify=lambda *_: next(tags))
    import io
    with Image.open(io.BytesIO(data)) as result:
        assert not result.getexif() and result.width <= 1280 and result.height < 850 and len(data) < 250000
        assert min(result.getpixel((100, result.height - 1))) > 50
    assert photo_packer.scrub(path, MON_10, classify=lambda *_: {"scene": "front", "identifiers": False}) is None


def test_native_smtp_multipart_uses_owned_mailbox_and_enforces_wire_size(hub, tmp_path, monkeypatch):
    from core import mail
    pdf = tmp_path / "redacted-deal-sheet.pdf"
    pdf.write_bytes(b"%PDF-example")
    jpg = tmp_path / "photo.jpg"
    Image.new("RGB", (16, 16)).save(jpg)
    account = FakeIO(hub).account("pool3")
    msg, mid = hub.na.build_message("buyer@example.com", "Re: Investment properties", "See attached.",
                                    cold=False, in_reply_to="<incoming@example.com>", account=account,
                                    attachments=[str(pdf), str(jpg)])
    parsed = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
    assert parsed["From"].addresses[0].addr_spec == account.user
    assert parsed["Message-ID"] == mid and parsed["In-Reply-To"] == "<incoming@example.com>"
    assert parsed.get_body().get_content().strip() == "See attached."
    assert [part.get_content_type() for part in parsed.iter_attachments()] == ["application/pdf", "image/jpeg"]
    monkeypatch.setattr(mail, "MAX_MIME_BYTES", 500)
    with pytest.raises(ValueError, match="15 MB"):
        hub.na.build_message("buyer@example.com", "Re: test", "See attached.", account=account, attachments=[str(jpg)])


def test_pdf_vision_handles_scanned_pages_with_a_bounded_token_estimate(tmp_path, monkeypatch):
    from engine import anthropic_client as ac
    path = tmp_path / "scan.pdf"
    scan = Image.effect_noise((600, 750), 150).convert("RGB")
    scan.save(path, "PDF")
    monkeypatch.setattr(ac, "api_key", lambda: "mock")

    def vision(*args, **kwargs):
        request = kwargs["messages"]
        assert request[0]["content"][0]["type"] == "document"
        assert ac.request_chars(request) < 25_000
        return type("Result", (), {"data": {"condition": "", "rehab_quote": "", "arv_quote": "ARV: $145,000"}})()

    monkeypatch.setattr(ac, "call", vision)
    assert media_analyzer.analyze(path, MON_10)["facts"]["media_arv"] == 145000


def test_buyer_photo_request_attaches_only_the_screened_photo_pack(ai, monkeypatch, tmp_path):
    street = "975 Example Ave"
    key = deal_ledger.upsert(street, "OH", MON_10, city="Columbus", beds=3)
    for name, color in (("interior.jpg", "tan"), ("front.jpg", "blue")):
        photo = tmp_path / name
        Image.new("RGB", (120, 140), color).save(photo)
        media_analyzer.store(key, name, photo.read_bytes())
    monkeypatch.setattr(photo_packer, "_listing_media", lambda deal: [])

    def vision(model, **kwargs):
        import base64
        import io

        block = kwargs["messages"][0]["content"][0]
        with Image.open(io.BytesIO(base64.b64decode(block["source"]["data"]))) as photo:
            color = photo.getpixel((0, 0))
        scene = "interior" if color[0] > color[2] else "front"
        return type("Result", (), {"data": {"scene": scene, "identifiers": False,
                        "bottom_watermark": False, "corner_watermark": False}})()

    monkeypatch.setattr(media_analyzer.ac, "call", vision)
    _, io = setup(ai, "Can you send photos of the Columbus property?", track="partner",
                  state="OH", street=street, item={"city": "Columbus"})
    assert run(ai, io).get("ai_scheduled") == 1
    pending_reply = next(iter(pending(ai).values()))
    [pack] = [path for path in pending_reply["attachments"] if path.endswith("photo-pack.pdf")]
    assert len(PdfReader(pack).pages) == 1 and Path(pack).name == "redacted-photo-pack.pdf"
    assert run(ai, io, now=MON_10 + timedelta(minutes=2)).get("ai_sent") == 1
    box, msg = io.sent[0]
    decoded = BytesParser(policy=policy.default).parsebytes(msg.as_bytes())
    assert box == "pool3" and decoded["Subject"] == f"Re: {street}"
    assert street not in decoded.get_body().get_content()
    assert {p.get_filename() for p in decoded.iter_attachments()} == {"redacted-deal-sheet.pdf", "redacted-photo-pack.pdf"}
