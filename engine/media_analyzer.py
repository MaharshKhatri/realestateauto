"""Ingest bounded public media and extract attributed, deal-local evidence."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from html import unescape
import http.client
import io
import ipaddress
import os
import re
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import zipfile
from datetime import timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit, urlunsplit

from core.mail import ssl_context
from engine import anthropic_client as ac

ROOT = Path(__file__).resolve().parents[1] / "state" / "media"
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
VIDEO = {".mov", ".mp4"}
TYPES = IMAGES | VIDEO | {".pdf", ".docx"}
SAVED_TYPES = TYPES | {".txt"}
MAX_BYTES = 50_000_000
MAX_ARCHIVE_FILES = 40
ZIP_TYPES = {"application/zip", "application/x-zip-compressed"}
LISTING_PHOTOS = re.compile(
    r"\b(?:photos?|pictures?|pics?)\b[^.!?\n]{0,65}\b(?:zillow|realtor(?:\.com)?)\b|"
    r"\b(?:zillow|realtor(?:\.com)?)\b[^.!?\n]{0,65}\b(?:photos?|pictures?|pics?)\b", re.I
)


def vision_model():
    model = os.getenv("ANTHROPIC_VISION_MODEL", ac.SONNET)
    return model if model in ac.PRICES else ac.SONNET

URL = re.compile(r"https://[^\s<>\"']+", re.I)
MLS_PORTALS = ("rapattoni.com", "paragonrels.com", "paragonconnect.com", "matrix.com",
               "matrixmls.com", "mlsmatrix.com", "flexmls.com", "onehome.com")
PROVIDERS = MLS_PORTALS + ("drive.google.com", "docs.google.com", "dropbox.com", "dropboxusercontent.com",
             "redfin.com", "realtor.com", "zillow.com", "aryeo.com")
CONTENT_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/heic": ".heic",
               "application/pdf": ".pdf", "video/quicktime": ".mov", "video/mp4": ".mp4",
               "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx"}


BROKER_NOTICE = re.compile(
    r"\b(?:IABS(?:[ -]?1)?|information (?:about|on) brokerage services|"
    r"consumer protection notice|brokerage services disclosure)\b", re.I
)
_SIGNATURE_IMAGE = re.compile(r"(?i)(?:logo|signature|pixel|social[-_ ]?icon)")


def _broker_pdf(attachment):
    if not attachment.data or attachment.size > MAX_BYTES:
        return False
    try:
        from pypdf import PdfReader
        pdf = PdfReader(io.BytesIO(attachment.data))
        text = pdf.pages[0].extract_text() if pdf.pages else ""
    except Exception:   # Optional parser, encrypted and damaged PDFs still use the filename check.
        return False
    return bool(BROKER_NOTICE.search(" ".join((text or "").split())[:350]))


def property_attachments(parts):
    result = []
    for part in parts:
        ext = Path(part.filename).suffix.lower()
        if ext not in TYPES | {".zip"}:
            kind = part.ctype.lower().split(";")[0]
            ext = ".zip" if kind in ZIP_TYPES else CONTENT_EXT.get(kind)
        name = re.sub(r"[_-]+", " ", Path(part.filename).stem)
        if not ext or not part.size or BROKER_NOTICE.search(name):
            continue
        if ext in IMAGES and (_SIGNATURE_IMAGE.search(name) or part.inline and part.size < 25_000):
            continue
        if ext == ".pdf" and _broker_pdf(part):
            continue
        result.append(part)
    return result


def property_links(text):
    urls = []
    for line in unescape(text).splitlines():
        if BROKER_NOTICE.search(line):
            continue
        for raw in URL.findall(line):
            url = raw.rstrip(".,);]")
            if _provider(url) and not BROKER_NOTICE.search(re.sub(r"[_/-]+", " ", unquote(url))):
                urls.append(url)
    return urls


def bucket(deal_id):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", deal_id):
        raise ValueError("invalid deal identifier")
    return ROOT / deal_id


def prune(now):
    cutoff = (now - timedelta(days=30)).timestamp()
    for folder in ROOT.glob("*"):
        if not folder.is_dir() or folder.is_symlink():
            continue
        for path in folder.iterdir():
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
        try:
            folder.rmdir()
        except OSError:
            pass


def store(deal_id, name, data, *, content_type=""):
    ext = Path(name).suffix.lower()
    if ext not in SAVED_TYPES:
        ext = CONTENT_EXT.get(content_type.split(";")[0].lower(), "")
    if ext not in SAVED_TYPES or not data or len(data) > MAX_BYTES:
        return None
    folder = bucket(deal_id)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / (hashlib.sha256(data).hexdigest()[:24] + ext)
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write(data)
                tmp.flush()
                temp.replace(target)
            finally:
                temp.unlink(missing_ok=True)
    return target


def unpack(deal_id, data, *, limit=16):
    """Store regular media members by content hash within a fixed archive budget."""
    if not data or len(data) > MAX_BYTES or limit <= 0:
        return []
    found = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_ARCHIVE_FILES or sum(item.file_size for item in members) > MAX_BYTES:
                return []
            for item in members:
                name = item.filename.replace(chr(92), "/")
                mode = stat.S_IFMT(item.external_attr >> 16)
                if (item.is_dir() or name.startswith("/") or ":" in name or ".." in name.split("/")
                        or mode not in (0, stat.S_IFREG) or Path(name).suffix.lower() not in TYPES
                        or item.flag_bits & 1 or not item.file_size):
                    continue
                with archive.open(item) as stream:
                    member = stream.read(item.file_size + 1)
                if len(member) != item.file_size:
                    continue
                if (path := store(deal_id, name, member)) and path not in found:
                    found.append(path)
                if len(found) == limit:
                    break
    except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile):
        pass
    return found


def media_paths(deal_id, name, data, *, content_type="", limit=16):
    kind = content_type.split(";")[0].lower()
    suffix = Path(name).suffix.lower()
    if suffix == ".zip" or kind in ZIP_TYPES or (
        data and data.startswith(b"PK\x03\x04") and suffix != ".docx"
        and CONTENT_EXT.get(kind) != ".docx"
    ):
        return unpack(deal_id, data, limit=limit)
    path = store(deal_id, name, data, content_type=kind)
    return [path] if path else []


def _public_fetch(url, deadline):
    """Pin the connection to a public IP and keep TLS verification on the original host."""
    for _ in range(4):
        parsed = urlsplit(url)
        host = parsed.hostname
        if parsed.scheme != "https" or not host or parsed.username or parsed.password or parsed.port not in (None, 443):
            raise ValueError("unsupported media URL")
        ips = {row[4][0] for row in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
        if not ips or any(not ipaddress.ip_address(ip).is_global for ip in ips):
            raise ValueError("media host must resolve to a public address")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("media download deadline")
        timeout = min(6, remaining)
        conn = http.client.HTTPSConnection(host, timeout=timeout, context=ssl_context())
        conn._create_connection = lambda _address, *args, **kwargs: socket.create_connection(
            (sorted(ips)[0], 443), timeout)
        try:
            destination = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
            conn.request("GET", destination, headers={"Accept": "*/*", "User-Agent": "Mozilla/5.0"})
            response = conn.getresponse()
            if 300 <= response.status < 400 and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200:
                raise OSError(f"media fetch HTTP {response.status}")
            kind = response.getheader("Content-Type", "").split(";")[0].lower()
            limit = 2_000_000 if kind == "text/html" else MAX_BYTES
            size = response.getheader("Content-Length")
            if size and int(size) > limit:
                raise ValueError("media exceeded size limit")
            chunks = bytearray()
            while len(chunks) <= limit:
                if time.monotonic() >= deadline:
                    raise TimeoutError("media download deadline")
                chunk = response.read1(65536)
                if not chunk:
                    return url, kind, bytes(chunks), response.getheader("Content-Disposition", "")
                chunks.extend(chunk)
        finally:
            conn.close()
        raise ValueError("media exceeded size limit")
    raise ValueError("too many media redirects")


class Gallery(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []
        self.description = ""

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "meta" and attr.get("property") in ("og:image", "og:image:secure_url"):
            self.urls.append(attr.get("content", ""))
        if tag == "meta" and (attr.get("name") == "description" or attr.get("property") == "og:description"):
            self.description = attr.get("content", "") or self.description
        if tag == "img":
            self.urls.append(attr.get("data-src") or attr.get("src", ""))
        if tag == "a":
            self.urls.append(attr.get("href", ""))


def _download_url(url):
    p = urlsplit(url)
    if p.hostname == "drive.google.com":
        match = re.search(r"/file/d/([\w-]+)", p.path)
        token = match[1] if match else next(iter(parse_qs(p.query).get("id", ())), "")
        if token:
            query = {"id": token, "export": "download"}
            if keys := parse_qs(p.query).get("resourcekey"):
                query["resourcekey"] = keys[0]
            return "https://drive.google.com/uc?" + urlencode(query)
    if p.hostname == "docs.google.com":
        match = re.match(r"/(?:document|spreadsheets|presentation)/d/[\w-]+", p.path)
        if match:
            return "https://docs.google.com" + match[0] + "/export?format=pdf"
    if p.hostname and (p.hostname == "dropbox.com" or p.hostname.endswith((".dropbox.com", ".dropboxusercontent.com"))):
        query = {**parse_qs(p.query), "dl": ["1"]}
        query.pop("raw", None)
        return urlunsplit(p._replace(query=urlencode(query, doseq=True)))
    return url


def _provider(url):
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in PROVIDERS)


def download_links(deal_id, urls, *, gallery=False, seconds=14):
    deadline = time.monotonic() + seconds
    pending = [(u, 0) for u in dict.fromkeys(urls) if gallery or _provider(u)]
    found, seen = [], set()
    while pending and len(seen) < 24 and len(found) < 16 and time.monotonic() < deadline:
        url, depth = pending.pop(0)
        try:
            url = _download_url(url)
            if url in seen:
                continue
            seen.add(url)
            final, kind, data, disposition = _public_fetch(url, deadline)
            if kind == "text/html" and depth < 2:
                markup = data.decode("utf-8", "replace")
                page = Gallery()
                page.feed(markup)
                children = [urljoin(final, u) for u in page.urls if u]
                # Drive's public folder grid can expose file IDs in attributes instead of links.
                if urlsplit(final).hostname == "drive.google.com":
                    children += [f"https://drive.google.com/file/d/{token}/view"
                                 for token in re.findall(r'data-id="([\w-]{16,})"', markup)]
                provider_page = urlsplit(final).hostname or ""
                if not gallery and depth == 0 and page.description and any(provider_page == h or provider_page.endswith("." + h)
                     for h in ("redfin.com", "realtor.com", "zillow.com", "aryeo.com")):
                    record = store(deal_id, "listing.txt", page.description[:8000].encode())
                    if record and record not in found:
                        found.append(record)
                documents = ("drive.google.com", "docs.google.com", "dropbox.com", "dropboxusercontent.com")
                children = [u for u in children if Path(urlsplit(u).path).suffix.lower() in TYPES or
                            any((host := urlsplit(u).hostname or "") == h or host.endswith("." + h) for h in documents)]
                children += re.findall(r'https://[^"\s<>\\]+\.(?:jpg|jpeg|png|webp)(?:\?[^"\s<>\\]*)?', markup, re.I)
                pending.extend((u, depth + 1) for u in dict.fromkeys(children)
                               if _provider(u) or Path(urlsplit(u).path).suffix.lower() in TYPES)
            elif kind != "text/html":
                name = re.search(r'filename="?([^";]+)', disposition, re.I)
                paths = media_paths(deal_id, name[1] if name else urlsplit(final).path, data,
                                    content_type=kind, limit=16 - len(found))
                found.extend(path for path in paths if path not in found)
        except (OSError, ValueError, RuntimeError, http.client.HTTPException, zipfile.BadZipFile):
            continue
    return found


def image_block(path):
    from PIL import Image, ImageOps
    if path.suffix.lower() == ".heic":
        from pillow_heif import register_heif_opener
        register_heif_opener()
    with Image.open(path) as src:
        if src.width * src.height > 40_000_000:
            raise ValueError("image exceeds pixel limit")
        src.thumbnail((1600, 1600))
        img = ImageOps.exif_transpose(src).convert("RGB")
        out = io.BytesIO()
        img.save(out, "JPEG", quality=82)
    return _block("image", "image/jpeg", out.getvalue())


def _block(kind, content_type, data):
    return {"type": kind, "source": {"type": "base64", "media_type": content_type,
                                      "data": base64.b64encode(data).decode("ascii")}}


def _read(path):
    ext = path.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader, PdfWriter
        pdf = PdfReader(path)
        text = "\n".join(page.extract_text(extraction_mode="layout") or "" for page in pdf.pages[:12])[:16_000]
        if len(text.strip()) >= 100:
            return text, []
        out, writer = io.BytesIO(), PdfWriter()
        for page in pdf.pages[:8]:
            writer.add_page(page)
        writer.write(out)
        return text, [_block("document", "application/pdf", out.getvalue())] if out.tell() <= 5_000_000 else []
    if ext == ".txt":
        return path.read_text(errors="replace")[:8000], []
    if ext == ".docx":
        from docx import Document
        with zipfile.ZipFile(path) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 25_000_000:
                raise ValueError("expanded document exceeds size limit")
        doc = Document(path)
        tables = [" | ".join(cell.text for cell in row.cells) for table in doc.tables for row in table.rows]
        return "\n".join([*(p.text for p in doc.paragraphs), *tables])[:16_000], []
    if ext in IMAGES:
        return "", [image_block(path)]
    if ext in VIDEO and (ffmpeg := shutil.which("ffmpeg")):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run([ffmpeg, "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
                            "-threads", "1", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0",
                            "-i", str(path), "-vf",
                            r"select=isnan(prev_selected_t)+gte(t-prev_selected_t\,8),scale=1280:720:force_original_aspect_ratio=decrease",
                            "-vsync", "vfr", "-frames:v", "4", str(Path(tmp) / "%02d.png")],
                           check=True, timeout=12, capture_output=True)
            return "", [image_block(frame) for frame in sorted(Path(tmp).glob("*.png"))]
    return "", []


def analyze(path, now):
    text, blocks = _read(path)
    facts = {}
    if text or blocks:
        from engine import deal_ledger
        facts.update(deal_ledger.facts(text))
    if (text or blocks) and ac.api_key():
        fields = {"condition": {"type": "string"}, "rehab_quote": {"type": "string"},
                  "arv_quote": {"type": "string"}}
        from engine import llm_router                             # v6.4: photo route (Claude only: a person sent these), Haiku under lean
        result = llm_router.call(job="inbound_media", group="disposition", legacy=(vision_model(),), system=ac.SANDBOX_RULE +
                         "\nGive a short concrete condition observation supported by the media. Quote the exact labeled rehab estimate "
                         "or after-repair value if visible. Never calculate or infer prices or give title conclusions. Empty string if absent.",
                         messages=[{"role": "user", "content": [*blocks, {"type": "text", "text": ac.untrusted("seller-supplied document text", text)}]}],
                         schema={"type": "object", "properties": fields, "additionalProperties": False,
                                 "required": list(fields)},
                         max_tokens=350, retries=0, timeout=10, now=now)
        data = result.data or {}
        if isinstance(data.get("condition"), str) and data["condition"].strip():
            facts["media_condition"] = data["condition"].strip()[:400]
        for name in ("rehab", "arv"):
            quote = data.get(f"{name}_quote")
            if not isinstance(quote, str) or not quote or (text and quote not in text) or not (text or blocks):
                continue
            number = re.search(r"\$\s*([0-9][0-9,]*(?:\.\d+)?)\s*([kKmM])?", quote)
            label = r"rehab|repair" if name == "rehab" else r"\bARV\b|after.repair"
            if number and re.search(label, quote, re.I):
                value = float(number[1].replace(",", "")) * {"k": 1000, "m": 1_000_000}.get((number[2] or "").lower(), 1)
                if 0 < value <= 20_000_000:
                    facts[f"media_{name}"] = value
                    facts[f"media_{name}_evidence"] = quote[:300]
    return {"file": path.name, "type": path.suffix.lower(), "text": text[:8000], "facts": facts}


def inspect(deal_id, inbound, now):
    paths = []
    for attachment in inbound.property_attachments[:16]:
        paths.extend(media_paths(deal_id, attachment.filename, attachment.data, content_type=attachment.ctype,
                                 limit=16 - len(paths)))
        if len(paths) >= 16:
            break
    from engine.auto_negotiator import core_text
    paths += download_links(deal_id, property_links(core_text(inbound.text))[:8])
    def extract(path):
        try:
            return analyze(path, now)
        except Exception:
            return {"file": path.name, "type": path.suffix.lower(), "facts": {}}
    with ThreadPoolExecutor(max_workers=4) as executor:
        return list(executor.map(extract, list(dict.fromkeys(paths))[:12]))
