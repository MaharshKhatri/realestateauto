"""Deterministic MIME attachment triage for the acquisitions mail hub.

Only *surfaced* parts are allowed to create an ``[ATTACHMENT]`` event.  The
filter is intentionally conservative for documents and video: PDFs, office
files, disclosures, contracts, and walkthrough videos always surface.  Image
suppression is limited to signature-like inline/CID assets and small inline
images; a real photo sent as a named MIME attachment is retained even when it
is smaller than 25 KiB.

No message content, filename, or header is executed or written to disk here.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from email.message import Message
from email.utils import collapse_rfc2231_value
from html import unescape
from pathlib import PurePath
from urllib.parse import unquote

SMALL_IMAGE_BYTES = 25 * 1024
_IMAGE_MAIN_TYPE = "image"
_DOCUMENT_EXTENSIONS = {
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".csv",
    ".txt",
    ".rtf",
    ".odt",
    ".ods",
    ".ppt",
    ".pptx",
    ".zip",
    ".7z",
}
_VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".3gp"}
_IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".svg",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
}

# Canonical Outlook/social asset names are not useful property evidence even
# when a mail client labels them "attachment".  Generic logo/icon/signature
# names need a second signal (inline, CID-backed, or small) so a large,
# explicitly attached property-branded photo is not discarded by name alone.
_CANONICAL_SIGNATURE_NAME_RE = re.compile(
    r"""^(?:
        image\d{0,3}
      | outlook[-_.a-z0-9]*
      | (?:social[-_]?)?(?:facebook|fb|linkedin|instagram|twitter|x|youtube|yt|
          tiktok|pinterest|threads|whatsapp|snapchat|google[-_]?plus|gplus|yelp|
          zillow|realtor)(?:[-_]?(?:icon|logo|social))?
      | (?:facebook|linkedin|instagram|twitter|youtube|tiktok|pinterest)
        [-_](?:icon|logo|social)
    )\.(?:png|jpe?g|gif|webp|bmp|svg|tiff?)$""",
    re.IGNORECASE | re.VERBOSE,
)
_LOGO_ICON_NAME_RE = re.compile(
    r"""^(?:logo|icon|sig(?:nature)?|banner)[-_.a-z0-9]*
        \.(?:png|jpe?g|gif|webp|bmp|svg|tiff?)$""",
    re.IGNORECASE | re.VERBOSE,
)
_CID_RE = re.compile(r"""cid:([^\s\"'<>)]+)""", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class AttachmentMeta:
    """Serializable metadata about one non-body MIME part."""

    filename: str
    content_type: str
    disposition: str
    size_bytes: int
    content_id: str
    cid_referenced: bool
    reasons: tuple[str, ...]

    @property
    def size_kib(self) -> float:
        return round(self.size_bytes / 1024.0, 2)

    def to_dict(self) -> dict[str, object]:
        return {
            "filename": self.filename,
            "content_type": self.content_type,
            "disposition": self.disposition,
            "size_bytes": self.size_bytes,
            "size_kib": self.size_kib,
            "content_id": self.content_id,
            "cid_referenced": self.cid_referenced,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class AttachmentFilterResult:
    """The two deterministic buckets used by ``mail_hub.py``."""

    surfaced: tuple[AttachmentMeta, ...]
    ignored: tuple[AttachmentMeta, ...]

    @property
    def has_surfaced(self) -> bool:
        return bool(self.surfaced)

    @property
    def should_emit_attachment_event(self) -> bool:
        """Compatibility name for the old mail-hub boolean."""

        return self.has_surfaced

    def to_dict(self) -> dict[str, object]:
        return {
            "has_surfaced": self.has_surfaced,
            "surfaced": [item.to_dict() for item in self.surfaced],
            "ignored": [item.to_dict() for item in self.ignored],
        }


# Short alias used by the integration hooks and tests.
AttachmentResult = AttachmentFilterResult


def _normalise_content_id(value: str | None) -> str:
    if not value:
        return ""
    value = value.strip()
    value = value.removeprefix("cid:")
    value = value.strip().strip("<>").strip()
    return unquote(unescape(value)).lower()


def _safe_filename(part: Message, index: int) -> str:
    raw = part.get_filename()
    if raw:
        try:
            raw = collapse_rfc2231_value(raw)
        except (TypeError, ValueError, LookupError):
            raw = str(raw)
        # MIME filenames are metadata, never paths.  Keep only the basename so
        # a malicious sender cannot influence a later extraction path.
        name = PurePath(str(raw).replace("\\", "/")).name.strip()
        if name:
            return name
    subtype = part.get_content_subtype() or "bin"
    return f"inline-{index}.{subtype.replace('/', '-')}"


def _html_referenced_cids(message: Message) -> set[str]:
    found: set[str] = set()
    for part in message.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_content_type() != "text/html":
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            raw = part.get_payload()
            if not isinstance(raw, str):
                continue
            text = raw
        else:
            charset = part.get_content_charset() or "utf-8"
            try:
                text = payload.decode(charset, errors="replace")
            except LookupError:
                text = payload.decode("utf-8", errors="replace")
        for match in _CID_RE.finditer(text):
            cid = _normalise_content_id(match.group(1))
            if cid:
                found.add(cid)
    return found


def _is_signature_name(filename: str) -> bool:
    name = PurePath(filename).name
    return bool(
        _CANONICAL_SIGNATURE_NAME_RE.match(name)
        or _LOGO_ICON_NAME_RE.match(name)
    )


def _classify_part(
    part: Message,
    *,
    index: int,
    referenced_cids: set[str],
) -> tuple[AttachmentMeta, bool]:
    filename = _safe_filename(part, index)
    content_type = part.get_content_type().lower()
    disposition = (part.get_content_disposition() or "").lower()
    content_id = _normalise_content_id(part.get("Content-ID"))
    cid_referenced = bool(content_id and content_id in referenced_cids)
    payload = part.get_payload(decode=True)
    size_bytes = len(payload) if payload is not None else 0
    extension = PurePath(filename).suffix.lower()
    is_image = content_type.startswith("image/") or extension in _IMAGE_EXTENSIONS
    is_video = content_type.startswith("video/") or extension in _VIDEO_EXTENSIONS
    is_document = extension in _DOCUMENT_EXTENSIONS or (
        not is_image
        and not is_video
        and part.get_content_maintype() not in {"text", "multipart"}
    )
    basename = PurePath(filename).name
    canonical_signature = bool(
        _CANONICAL_SIGNATURE_NAME_RE.match(basename)
    )
    conditional_signature = bool(_LOGO_ICON_NAME_RE.match(basename))
    inline = disposition == "inline"
    explicit_attachment = disposition == "attachment"

    reasons: list[str] = []
    surfaced = True

    if is_video:
        reasons.append("video_retained")
    elif is_document:
        reasons.append("document_retained")
    elif is_image:
        if canonical_signature:
            surfaced = False
            reasons.append("canonical_signature_filename")
        elif conditional_signature and (
            inline or cid_referenced or size_bytes < SMALL_IMAGE_BYTES
        ):
            surfaced = False
            reasons.append("signature_filename")
        if not explicit_attachment and size_bytes < SMALL_IMAGE_BYTES:
            surfaced = False
            reasons.append("non_attachment_image_under_25_kib")
        if inline and size_bytes < SMALL_IMAGE_BYTES:
            reasons.append("inline_image_under_25_kib")
        if cid_referenced and size_bytes < SMALL_IMAGE_BYTES:
            reasons.append("cid_image_under_25_kib")
        if not surfaced:
            reasons.append("signature_asset_suppressed")
        elif explicit_attachment:
            reasons.append("explicit_image_attachment_retained")
        elif inline or cid_referenced:
            reasons.append("substantive_inline_image_retained")
        else:
            reasons.append("image_retained")
    else:
        # Unknown binary/text attachments are retained.  A false negative on a
        # seller disclosure is more expensive than an extra digest line.
        reasons.append("unclassified_attachment_retained")

    if explicit_attachment and surfaced:
        reasons.append("content_disposition_attachment")
    if cid_referenced:
        reasons.append("referenced_by_html_cid")

    meta = AttachmentMeta(
        filename=filename,
        content_type=content_type,
        disposition=disposition or "unspecified",
        size_bytes=size_bytes,
        content_id=content_id,
        cid_referenced=cid_referenced,
        reasons=tuple(dict.fromkeys(reasons)),
    )
    return meta, surfaced


def iter_attachment_parts(message: Message) -> Iterator[tuple[int, Message]]:
    """Yield candidate non-body parts with stable walk indexes."""

    for index, part in enumerate(message.walk()):
        if part.get_content_maintype() == "multipart":
            continue
        disposition = (part.get_content_disposition() or "").lower()
        filename = part.get_filename()
        content_type = part.get_content_type().lower()
        if not filename and disposition != "attachment":
            # Ordinary body parts are not attachments.  Inline images remain
            # candidates so they can be explicitly classified and suppressed.
            if content_type in {"text/plain", "text/html"}:
                continue
            if part.get_content_maintype() == "text":
                continue
        yield index, part


def classify_attachments(message: Message) -> AttachmentFilterResult:
    """Classify all candidate MIME parts without mutating ``message``.

    The function is deterministic for a given byte-identical MIME message.
    """

    referenced_cids = _html_referenced_cids(message)
    surfaced: list[AttachmentMeta] = []
    ignored: list[AttachmentMeta] = []
    for index, part in iter_attachment_parts(message):
        meta, keep = _classify_part(
            part, index=index, referenced_cids=referenced_cids
        )
        (surfaced if keep else ignored).append(meta)
    return AttachmentFilterResult(tuple(surfaced), tuple(ignored))


def iter_surfaced_parts(message: Message) -> Iterator[tuple[Message, AttachmentMeta]]:
    """Yield ``(mime_part, metadata)`` only for parts safe to surface."""

    referenced_cids = _html_referenced_cids(message)
    for index, part in iter_attachment_parts(message):
        meta, keep = _classify_part(
            part, index=index, referenced_cids=referenced_cids
        )
        if keep:
            yield part, meta


# Backwards-friendly verb for callers that prefer a function name.
filter_attachments = classify_attachments


__all__ = [
    "SMALL_IMAGE_BYTES",
    "AttachmentFilterResult",
    "AttachmentMeta",
    "AttachmentResult",
    "classify_attachments",
    "filter_attachments",
    "iter_attachment_parts",
    "iter_surfaced_parts",
]
