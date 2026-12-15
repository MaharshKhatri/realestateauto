"""Build buyer packets with recipient-scoped release and sanitized photos."""
from __future__ import annotations

import concurrent.futures
import io
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from engine import anthropic_client as ac, desk_state, media_analyzer, outreach_policy

ROOT = Path(__file__).resolve().parents[1] / "state" / "packets"
SAFE_ROOMS = {"interior", "rear", "mechanical"}
HIDE_UNCONTRACTED_SPECS_V78 = True   # v7.8: never expose exact sqft + beds/baths + ZIP together before UNDER_CONTRACT
MAX_JPEG = 250_000
MAX_EDGE = 1280
NUMERIC = re.compile(r"\d{1,8}(?:\.\d{1,2})?")


def confirmed(deal, recipient):
    buyer = deal.get("buyers", {}).get(recipient.lower(), {})
    return bool(buyer.get("anti_circumvention_confirmed") and buyer.get("confirmation_message_id")
                and not buyer.get("withdrawn"))


def _classify(block, now):
    props = {"scene": {"type": "string", "enum": ["interior", "rear", "mechanical", "front", "other"]},
             "identifiers": {"type": "boolean"}, "bottom_watermark": {"type": "boolean"},
             "corner_watermark": {"type": "boolean"}}
    from engine import llm_router                                    # v6.4: photo route (Claude only)
    return llm_router.call(job="buyer_photo_privacy", group="disposition", legacy=(media_analyzer.vision_model(),), system=ac.SANDBOX_RULE +
                   "\nClassify this property photo. Front and street-facing photos are front. "
                   "Classify unknown views, collages, renderings and documents as other. Set identifiers true for any "
                   "house number, street sign, MLS watermark, agent or brokerage name, logo, contact detail or identifying overlay. "
                   "Flag bottom or corner watermarks only when visibly present in the outer six percent.",
                   messages=[{"role": "user", "content": [block]}],
                   schema={"type": "object", "properties": props, "required": list(props), "additionalProperties": False},
                   max_tokens=150, retries=0, timeout=8, now=now).data or {}


def _jpeg(img, max_bytes=MAX_JPEG):
    img.thumbnail((MAX_EDGE, MAX_EDGE))
    # A fresh RGB canvas carries no EXIF, GPS, ICC profile, XMP or comments from the source.
    from PIL import Image
    clean = Image.new("RGB", img.size)
    clean.paste(img)
    for scale in (1, .8, .65):
        size = (max(1, int(clean.width * scale)), max(1, int(clean.height * scale)))
        resized = clean if scale == 1 else clean.resize(size)
        for quality in (85, 72, 58, 44, 30):
            out = io.BytesIO()
            resized.save(out, "JPEG", quality=quality, optimize=True)
            if out.tell() < max_bytes:
                return out.getvalue()
    return None


def scrub(source, now, *, unlocked=False, classify=_classify):
    from PIL import Image, ImageOps
    if source.suffix.lower() == ".heic":
        from pillow_heif import register_heif_opener
        register_heif_opener()
    with Image.open(source) as original:
        if original.width * original.height > 40_000_000:
            return None
        img = ImageOps.exif_transpose(original).convert("RGB")
    raw = _jpeg(img)
    if raw is None:
        return None
    verdict = {}
    try:
        verdict = classify(media_analyzer._block("image", "image/jpeg", raw), now)
    except (ac.ApiError, OSError, ValueError):
        if not unlocked:
            return None
    if not unlocked and verdict.get("scene") not in SAFE_ROOMS:
        return None
    bottom = verdict.get("bottom_watermark") is True
    corner = verdict.get("corner_watermark") is True
    if bottom or corner:
        dx = max(1, round(img.width * .06)) if corner else 0
        dy = max(1, round(img.height * .06))
        img = img.crop((dx, dy if corner else 0, img.width - dx, img.height - dy))
        raw = _jpeg(img)
        if not unlocked and raw:
            check = classify(media_analyzer._block("image", "image/jpeg", raw), now)
            if check.get("scene") not in SAFE_ROOMS or any(check.get(k) is not False for k in
                   ("identifiers", "bottom_watermark", "corner_watermark")):
                return None
    elif not unlocked and verdict.get("identifiers") is not False:
        return None
    return raw


def market_label(deal):
    city = str(deal.get("city") or deal.get("market") or "").strip()
    state = str(deal.get("state") or "").strip().upper()
    if not re.fullmatch(r"[A-Za-z][A-Za-z .'-]{0,39}", city) or not re.fullmatch(r"[A-Z]{2}", state):
        return state if re.fullmatch(r"[A-Z]{2}", state) else "Local market"
    return city + ", " + state


def summary(deal):
    rows = [market_label(deal)]
    is_uc = deal.get("stage") == "UNDER_CONTRACT" or bool(deal.get("contract_executed"))
    if HIDE_UNCONTRACTED_SPECS_V78 and not is_uc:
        occupancy = str(deal.get("facts", {}).get("occupancy") or "").lower()
        if occupancy in ("vacant", "occupied", "tenant-occupied", "owner-occupied"):
            rows.append(occupancy.capitalize())
        return " · ".join(rows)
    for label, value in (("Beds", deal.get("beds")), ("Sq ft", deal.get("sqft"))):
        if NUMERIC.fullmatch(str(value or "")):
            rows.append(f"{label} {float(value):g}")
    occupancy = str(deal.get("facts", {}).get("occupancy") or "").lower()
    if occupancy in ("vacant", "occupied", "tenant-occupied", "owner-occupied"):
        rows.append(occupancy.capitalize())
    return " · ".join(rows)


def _sheet(path, deal, unlocked):
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    pdf = canvas.Canvas(out)
    title = "Buyer Deal Sheet" if unlocked else "Redacted Buyer Deal Sheet"
    pdf.setTitle(title)
    y = 760

    def write(line, font="Helvetica", size=11):
        nonlocal y
        for part in simpleSplit(str(line), font, size, 475):
            if y < 65:
                pdf.showPage()
                y = 760
            pdf.setFont(font, size)
            pdf.drawString(56, y, part)
            y -= size + 9

    write(title, "Helvetica-Bold", 20)
    write(summary(deal))
    for label, value in (("Listing ask", deal.get("ask")), ("Estimated ARV", deal.get("underwriting", {}).get("arv"))):
        if NUMERIC.fullmatch(str(value or "")):
            write(f"{label} ${float(value):,.0f}")
    if unlocked:
        write(str(deal.get("street") or "")[:160], "Helvetica-Bold")
        if cma := outreach_policy.buyer_cma(deal):
            write(cma)
        comps = deal.get("underwriting", {}).get("comps") or deal.get("comps") or []
        if comps:
            write("Comparable closed sales", "Helvetica-Bold")
        for row in comps[:12]:
            if not isinstance(row, dict):
                continue
            address = str(row.get("address") or row.get("street") or "")[:120]
            amount = row.get("sold_price") or row.get("price")
            if address and NUMERIC.fullmatch(str(amount or "")):
                write(f"{address} | ${float(amount):,.0f} | {str(row.get('sale_date') or '')[:10]}")
    pdf.save()
    desk_state.atomic(path, out.getvalue())


def _urls(deal):
    values = []
    audit = deal.get("audit") or {}
    for item in (deal, deal.get("listing") or {}, audit, audit.get("raw") or {}, deal.get("raw") or {}):
        for key in ("photo_urls", "photos", "images", "listing_url", "url", "href", "source_url", "primary_photo", "alt_photos"):
            value = item.get(key)
            for entry in value if isinstance(value, (list, tuple)) else [value]:
                url = entry.get("url") or entry.get("href") if isinstance(entry, dict) else entry
                if isinstance(url, str) and url.startswith("https://"):
                    values.append(url)
    return list(dict.fromkeys(values))


def _listing_media(deal):
    urls = _urls(deal)
    if not urls and deal.get("street") and importlib.util.find_spec("homeharvest"):
        # HomeHarvest has its own provider retries. Keep them outside the reply loop's time budget.
        lookup = (
            "import json, sys\n"
            "from engine.homeharvest_provider import active_listings\n"
            "from engine.photo_packer import _urls\n"
            "from scripts.national_autopilot import normalize_street\n"
            "street, location = sys.argv[1:3]\n"
            "matches = [row for row in active_listings(location) "
            "if normalize_street(row.get('address')) == normalize_street(street)]\n"
            "print(json.dumps([url for row in matches for url in _urls(row)]))"
        )
        location = ", ".join(str(deal[k]) for k in ("street", "city", "state", "zip") if deal.get(k))
        try:
            result = subprocess.run([sys.executable, "-c", lookup, deal["street"], location], cwd=ROOT.parents[1],
                                    capture_output=True, text=True, timeout=8, check=True)
            urls = json.loads(result.stdout.strip().splitlines()[-1])
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            pass
    paths = media_analyzer.download_links(deal["id"], urls, gallery=True, seconds=10)
    if paths:
        return paths
    # Firecrawl can supply public gallery URLs when the listing renders its gallery in JavaScript.
    key = os.getenv("FIRECRAWL_API_KEY")
    page = next((url for url in urls if media_analyzer._provider(url) and
                 Path(url.split("?", 1)[0]).suffix.lower() not in media_analyzer.IMAGES), None)
    if key and page:
        try:
            import requests
            response = requests.post("https://api.firecrawl.dev/v2/scrape", headers={"Authorization": f"Bearer {key}"},
                                     json={"url": page, "formats": ["images"], "timeout": 7000}, timeout=8)
            images = response.json().get("data", {}).get("images", [])
            paths = media_analyzer.download_links(deal["id"], [u for u in images if isinstance(u, str)],
                                                  gallery=True, seconds=8)
            if paths:
                return paths
        except (OSError, ValueError):
            pass
    actor = os.getenv("APIFY_LISTING_PHOTO_ACTOR")
    token = os.getenv("APIFY_TOKEN") or os.getenv("APIFY_API_TOKEN")
    if page and actor and token and re.fullmatch(r"[\w~-]+", actor):
        try:
            import requests
            response = requests.post(
                f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items",
                headers={"Authorization": f"Bearer {token}"}, params={"timeout": 8, "limit": 10},
                json={"startUrls": [{"url": page}]}, timeout=10)
            rows = response.json()
            if isinstance(rows, list):
                return media_analyzer.download_links(deal["id"], [u for row in rows if isinstance(row, dict)
                                                     for u in _urls(row)], gallery=True, seconds=8)
        except (OSError, ValueError):
            pass
    return []


def build(deal, recipient, now, *, photos=True):
    """Create generic-named attachments. Before confirmed NC only reviewed safe views are eligible."""
    from PIL import Image
    unlocked = confirmed(deal, recipient)
    base = media_analyzer.bucket(deal["id"])
    folder = ROOT / base.name / ("unlocked" if unlocked else "redacted")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    result = []
    sheet = folder / ("deal-sheet.pdf" if unlocked else "redacted-deal-sheet.pdf")
    if unlocked or not photos:
        _sheet(sheet, deal, unlocked)
        result.append(str(sheet))
    if not photos:
        return result
    if not unlocked and not ac.api_key():
        return result
    paths = [base / row["file"] for row in deal.get("media", {}).values() if isinstance(row, dict)
             and row.get("file") and Path(row["file"]).name == row["file"]]
    buyer_files = {row["file"] for messages in deal.get("buyer_media", {}).values() for rows in messages.values() for row in rows}
    paths += sorted(p for p in base.glob("*") if p.name not in buyer_files)
    candidates = [p for p in dict.fromkeys(paths) if p.is_file() and p.suffix.lower() in media_analyzer.IMAGES]
    max_photos = 24 if unlocked else 10

    def safe(path):
        try:
            return scrub(path, now, unlocked=unlocked)
        except (ac.ApiError, ImportError, OSError, ValueError, Image.DecompressionBombError):
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        selected = [data for data in pool.map(safe, candidates[:30]) if data][:max_photos]
        if len(selected) < (max_photos if unlocked else 6):
            more = (p for p in _listing_media(deal) if p not in candidates and p.suffix.lower() in media_analyzer.IMAGES)
            selected.extend(data for data in pool.map(safe, more) if data)
    if selected:
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas
        pack = folder / ("photo-pack.pdf" if unlocked else "redacted-photo-pack.pdf")
        out = io.BytesIO()
        pdf = canvas.Canvas(out)
        pdf.setTitle("Buyer Photo Pack" if unlocked else "Redacted Buyer Photo Pack")
        for data in selected[:max_photos]:
            if unlocked and len(data) > 90_000:
                with Image.open(io.BytesIO(data)) as image:
                    data = _jpeg(image, max_bytes=90_000)
            if data:
                image = ImageReader(io.BytesIO(data))
                pdf.drawImage(image, 36, 36, width=520, height=760, preserveAspectRatio=True, anchor="c")
                pdf.showPage()
        pdf.save()
        if out.tell() < 3_500_000:
            desk_state.atomic(pack, out.getvalue())
            result.append(str(pack))
    return result
