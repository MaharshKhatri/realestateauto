#!/usr/bin/env python3
"""Import the "Duet Sellers" Google Sheet into normal seller outreach (2026-12-11).

Duet fills the sheet every morning (7:13 AM ET) with motivated-seller listings: Date, Address, City, State, List price, Days on market,
Agent name, Agent phone, Agent email, Link, Notes. This turns the rows into a research pack (markdown, the dec2 seed-pack layout) under
state/ and hands it to scripts/import_research_pack.py, so every row goes through the same pipeline as any research pack: the patient
e-mail verifier (only SAFE addresses are e-mailed), the live listing lookup, net-new checks against every mailbox's Gmail Sent and the
queues, the stop lists, the state gate and the sender's own refusal(). Rows with no SAFE address become hand-send texts (a listing
agent's cell is never texted by software without fresh National DNC data). Probate listings are left out (operator rule). The ZIP is
read from the listing link (Redfin) or the address cell; a row with neither is geocoded through the free Census geocoder. Prints counts
only. Dry by default unless --apply (then the importer runs with --live-check)."""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_SHEET = "1-g0oxnEdj2gMbFtL6_xu7G0P4AILhMG3A_dRxbVP3UU"
HEADERS = {"date": "date", "address": "address", "city": "city", "state": "state", "list price": "ask", "days on market": "dom",
           "agent name": "agent", "agent phone": "phone", "agent email": "email", "link": "link", "notes": "notes"}
SKIP_WORDS = re.compile(r"(?i)\bprobate\b")
_ZIP = re.compile(r"(?<!\d)(\d{5})(?!\d)")


def csv_url(sheet: str) -> str:
    return sheet if sheet.startswith("https://") else f"https://docs.google.com/spreadsheets/d/{sheet}/export?format=csv"


def read_rows(text: str) -> list[dict[str, str]]:
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    if not rows:
        return []
    cols = [HEADERS.get(h.strip().lower(), "") for h in rows[0]]
    out = []
    for r in rows[1:]:
        rec = {c: (r[i].strip() if i < len(r) else "") for i, c in enumerate(cols) if c}
        if rec.get("address"):
            out.append(rec)
    return out


def zip_of(rec: dict[str, str], geocode=None) -> str:
    m = re.search(r"-(\d{5})(?:/|$)", str(rec.get("link") or "")) or re.search(r"[A-Za-z].*\b(\d{5})\s*$", str(rec.get("address") or ""))
    if m:
        return m.group(1)
    if geocode:
        try:
            hit = geocode(f"{rec.get('address')}, {rec.get('city')}, {rec.get('state')}") or {}
            found = _ZIP.findall(str(hit.get("matched_address") or ""))
            if found:
                return found[-1]
        except Exception:                                            # noqa: BLE001 - no ZIP = the row is left out
            return ""
    return ""


def money(cell: str) -> str:
    """The pack reads dollar figures with a "$" ("$154,900"); the sheet gives a bare number."""
    digits = re.sub(r"[^\d]", "", str(cell or ""))
    return f"${int(digits):,}" if digits else ""


def cuts_of(notes: str) -> int:
    m = re.search(r"(\d+)\s+price cuts?", notes or "", re.I)
    return int(m.group(1)) if m else (1 if re.search(r"(?i)price cut|cut from|cut to", notes or "") else 0)


def beds_baths(notes: str) -> str:
    m = re.search(r"(\d+)\s*bd\s*/\s*([\d.]+)\s*ba", notes or "", re.I)
    return f"{m.group(1)}/{m.group(2)}" if m else ""


def pack_markdown(rows: list[dict[str, str]], *, geocode=None) -> tuple[str, dict[str, int]]:
    counts = {"rows": len(rows), "probate": 0, "no_zip": 0, "pack_rows": 0}
    cols = ("Address", "Market", "ZIP", "AskingPrice", "DOM", "PriceCutCount", "Beds/Baths", "ListingAgent_Name", "Agent_Phone",
            "Agent_Verified_Email", "Source_URL", "SellerType_Signal")
    lines = ["# Duet Sellers", "", "| " + " | ".join(cols) + " |", "| " + " | ".join("---" for _ in cols) + " |"]
    for rec in rows:
        notes = rec.get("notes", "")
        if SKIP_WORDS.search(notes):
            counts["probate"] += 1
            continue
        zip5 = zip_of(rec, geocode)
        if not zip5:
            counts["no_zip"] += 1
            continue
        cells = [rec.get("address", ""), f"{rec.get('city', '')}, {rec.get('state', '').upper()}", zip5, money(rec.get("ask", "")), rec.get("dom", ""),
                 str(cuts_of(notes)), beds_baths(notes), rec.get("agent", ""), rec.get("phone", ""), rec.get("email", ""), rec.get("link", ""),
                 notes]
        lines.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in cells) + " |")
        counts["pack_rows"] += 1
    return "\n".join(lines) + "\n", counts


def fetch(url: str) -> str:
    import requests
    resp = requests.get(url, timeout=30, headers={"User-Agent": "khatri-seller-import/1.0"})
    resp.raise_for_status()
    if "text/html" in resp.headers.get("content-type", ""):
        raise ValueError("the sheet answered with a web page: share it 'anyone with the link can view'")
    return resp.content.decode("utf-8", errors="replace")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sheet", default=os.environ.get("DUET_SELLERS_SHEET", DEFAULT_SHEET), help="sheet id or CSV export link")
    ap.add_argument("--csv", type=Path, help="read a saved CSV instead of the sheet")
    ap.add_argument("--apply", action="store_true", help="run the research-pack importer live (default: write the pack, dry importer run)")
    a = ap.parse_args(argv)
    try:
        from core.config import load_dotenv
        load_dotenv()
    except Exception:                                                # noqa: BLE001
        pass
    try:
        text = a.csv.read_text(encoding="utf-8") if a.csv else fetch(csv_url(a.sheet))
    except Exception as exc:                                         # noqa: BLE001 - the timer tries again at the next slot
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)[:120]}))
        return 2
    try:
        from engine import public_data_enricher as pde
        geocode = pde.geocode
    except Exception:                                                # noqa: BLE001
        geocode = None
    md, counts = pack_markdown(read_rows(text), geocode=geocode)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    out = ROOT / "state" / f"duet_sellers_{day}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf-8")
    os.chmod(out, 0o600)
    cmd = [sys.executable, str(ROOT / "scripts" / "import_research_pack.py"), "--pack", str(out), "--json"]
    cmd += ["--live-check", "--enrich-contacts", "60"] if a.apply else ["--dry-run"]
    res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=3000)
    try:
        funnel = json.loads(res.stdout) if res.stdout.strip() else {}
    except ValueError:
        funnel = {"importer_output": "not json"}
    keep = {k: v for k, v in (funnel.items() if isinstance(funnel, dict) else [])
            if k in ("appended", "eligible_now", "already_contacted_total", "needs_verification", "blocked_total", "sms_only", "rows")}
    print(json.dumps({**counts, "applied": a.apply, "importer_exit": res.returncode, **keep}))
    return 0 if res.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
