from email.message import EmailMessage

from engine.attachment_filter import SMALL_IMAGE_BYTES, classify_attachments, iter_surfaced_parts


def build_message() -> EmailMessage:
    message = EmailMessage()
    message["From"] = "agent@example.test"
    message["To"] = "acquisitions@example.test"
    message["Subject"] = "Synthetic property file"
    message.set_content("Attached are the synthetic diligence files.")
    message.add_alternative(
        """<html><body>
        <p>Photos and documents are attached.</p>
        <img src="cid:outlook-logo@synthetic" width="120">
        <img src="cid:social-linkedin@synthetic" width="24">
        </body></html>""",
        subtype="html",
    )
    html_part = message.get_payload()[-1]
    html_part.add_related(
        b"\x89PNG\r\n\x1a\n" + b"L" * (12 * 1024),
        maintype="image",
        subtype="png",
        cid="<outlook-logo@synthetic>",
        disposition="inline",
        filename="image001.png",
    )
    html_part.add_related(
        b"\x89PNG\r\n\x1a\n" + b"S" * (8 * 1024),
        maintype="image",
        subtype="png",
        cid="<social-linkedin@synthetic>",
        disposition="inline",
        filename="linkedin.png",
    )
    message.add_attachment(
        b"%PDF-1.7\n" + b"D" * 4096,
        maintype="application",
        subtype="pdf",
        filename="seller-disclosure.pdf",
    )
    message.add_attachment(
        b"\xff\xd8\xff" + b"P" * (18 * 1024),
        maintype="image",
        subtype="jpeg",
        filename="kitchen-before.jpg",
    )
    message.add_attachment(
        b"\x00\x00\x00\x18ftypmp42" + b"V" * 8192,
        maintype="video",
        subtype="mp4",
        filename="walkthrough.mp4",
    )
    return message


def test_signature_assets_are_suppressed_and_real_diligence_surfaces():
    result = classify_attachments(build_message())
    surfaced = {item.filename for item in result.surfaced}
    ignored = {item.filename for item in result.ignored}
    assert surfaced == {
        "seller-disclosure.pdf",
        "kitchen-before.jpg",
        "walkthrough.mp4",
    }
    assert ignored == {"image001.png", "linkedin.png"}
    assert result.should_emit_attachment_event is True


def test_large_substantive_inline_photo_is_not_discarded():
    message = EmailMessage()
    message.set_content("Inline photo follows.")
    message.add_alternative(
        '<img src="cid:kitchen-photo@synthetic">', subtype="html"
    )
    html_part = message.get_payload()[-1]
    html_part.add_related(
        b"\xff\xd8\xff" + b"K" * (SMALL_IMAGE_BYTES + 5000),
        maintype="image",
        subtype="jpeg",
        cid="<kitchen-photo@synthetic>",
        disposition="inline",
        filename="kitchen-photo.jpg",
    )
    result = classify_attachments(message)
    assert [item.filename for item in result.surfaced] == ["kitchen-photo.jpg"]
    assert result.ignored == ()


def test_signature_only_message_emits_no_attachment_event():
    message = EmailMessage()
    message.set_content("Thanks.")
    message.add_alternative(
        '<img src="cid:logo@synthetic">', subtype="html"
    )
    html_part = message.get_payload()[-1]
    html_part.add_related(
        b"GIF89a" + b"x" * 2048,
        maintype="image",
        subtype="gif",
        cid="<logo@synthetic>",
        disposition="inline",
        filename="outlook-signature.gif",
    )
    result = classify_attachments(message)
    assert result.surfaced == ()
    assert len(result.ignored) == 1
    assert result.should_emit_attachment_event is False


def test_iter_surfaced_parts_uses_same_decision():
    message = build_message()
    names = [meta.filename for _, meta in iter_surfaced_parts(message)]
    assert names == [
        "seller-disclosure.pdf",
        "kitchen-before.jpg",
        "walkthrough.mp4",
    ]


def test_small_inline_heic_photo_uses_image_rules_not_document_rules():
    message = EmailMessage()
    message.set_content("Inline HEIC signature-like asset.")
    message.add_alternative('<img src="cid:heic-logo@synthetic">', subtype="html")
    html_part = message.get_payload()[-1]
    html_part.add_related(
        b"heic" + b"x" * 2048,
        maintype="image",
        subtype="heic",
        cid="<heic-logo@synthetic>",
        disposition="inline",
        filename="image001.heic",
    )
    result = classify_attachments(message)
    assert result.surfaced == ()
    assert [item.filename for item in result.ignored] == ["image001.heic"]


def test_store_surfaced_attachments_writes_only_real_parts(tmp_path):
    from scripts.autonomy_hooks import store_surfaced_attachments

    first = store_surfaced_attachments(
        build_message(), tmp_path, "synthetic-deal-001"
    )
    second = store_surfaced_attachments(
        build_message(), tmp_path, "synthetic-deal-001"
    )
    assert {item["filename"] for item in first} == {
        "seller-disclosure.pdf",
        "kitchen-before.jpg",
        "walkthrough.mp4",
    }
    assert {item["status"] for item in first} == {"stored"}
    assert {item["status"] for item in second} == {"duplicate"}
    for item in first:
        assert "image001.png" not in item["path"]
        assert "linkedin.png" not in item["path"]


def test_dispositionless_tracking_pixel_does_not_create_attachment_event():
    message = EmailMessage()
    message.set_content("Routine reply with a tiny embedded pixel.")
    message.add_alternative(
        '<img src="cid:pixel@synthetic" width="1" height="1">', subtype="html"
    )
    html_part = message.get_payload()[-1]
    html_part.add_related(
        b"GIF89a" + b"p" * 43,
        maintype="image",
        subtype="gif",
        cid="<pixel@synthetic>",
        disposition="inline",
        filename="pixel.gif",
    )
    result = classify_attachments(message)
    assert result.surfaced == ()
    assert [item.filename for item in result.ignored] == ["pixel.gif"]


def test_canonical_outlook_name_is_suppressed_even_as_large_attachment():
    message = EmailMessage()
    message.set_content("Synthetic Outlook signature.")
    message.add_attachment(
        b"\x89PNG\r\n\x1a\n" + b"O" * (40 * 1024),
        maintype="image",
        subtype="png",
        filename="image001.png",
    )
    result = classify_attachments(message)
    assert result.surfaced == ()
    assert [item.filename for item in result.ignored] == ["image001.png"]
