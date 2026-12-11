#!/usr/bin/env python3
"""Daily import of the "Duet Buyers" Google Sheet into the buyer registry (state/verified_buyers.json).

The operator has Claude Duet fill a sheet with columns name, company, email, phone, city, price range, tag. This reads it as CSV, from
`--csv FILE` or from the sheet's CSV export link (`--url`, else env DUET_BUYERS_CSV_URL in the git-ignored .env; only a
docs.google.com link is fetched, so the sheet must be shared "anyone with the link can view"). Each row is deduped against the registry
(e-mail, phone, then name + metro); a new one is appended UNVERIFIED (`email_verdict` empty: the verifier decides at send time) in its
metro, so it enters the normal buyer flow: buy-box question, teaser, "Confirmed" before any address. Rows on the global stop list, with
no e-mail and no phone, or with an e-mail that isn't an address are skipped. Dry by default; `--apply` writes under the registry lock.
Prints counts only (no names, e-mails or phones).

    python scripts/import_duet_buyers.py [--csv FILE | --url URL] [--apply] [--json]
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

REGISTRY = ROOT / "state" / "verified_buyers.json"
SOURCE = "duet_sheet"
ALLOWED_HOSTS = {"docs.google.com"}
EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
STATES = {"AL", "FL", "GA", "IN", "KS", "MI", "MO", "NC", "OH", "TN", "TX", "WI", "NY", "PA", "NJ", "IL", "KY", "SC"}
HEADERS = {"name": "name", "full name": "name", "contact": "name", "company": "company", "email": "email", "e-mail": "email",
           "phone": "phone", "phone number": "phone", "city": "city", "market": "city", "metro": "city", "price range": "price_range",
           "price": "price_range", "range": "price_range", "tag": "tag", "tags": "tag", "type": "tag", "buyer type": "tag", "state": "state", "st": "state",
           "source link": "source_url", "notes": "notes", "buy box": "buy_box", "buybox": "buy_box", "buy_box": "buy_box",
           "criteria": "buy_box", "zips": "zips", "zip codes": "zips"}


def digits10(value: Any) -> str:
    d = re.sub(r"\D", "", str(value or ""))
    return d[-10:] if len(d) >= 10 else ""


def name_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def parse_price_range(text: Any) -> tuple[int | None, int | None]:
    """"$40K-$90K", "40,000 - 90,000", "under 120k", "90k" -> (min, max) in dollars."""
    vals = []
    for num, k in re.findall(r"\$?\s*(\d+(?:[.,]\d+)*)\s*([kKmM]?)", str(text or "")):
        n = float(num.replace(",", ""))
        n *= 1000 if k.lower() == "k" else 1_000_000 if k.lower() == "m" else 1
        if n < 1000:                                                  # "40-90" with no unit = thousands
            n *= 1000
        vals.append(int(n))
    if not vals:
        return None, None
    if len(vals) == 1:
        return (None, vals[0]) if re.search(r"under|below|up to|max|<", str(text), re.I) else (vals[0], vals[0])
    return min(vals), max(vals)


def market_for(city: Any, known: list[str]) -> str:
    """Match a city (with or without its state) to a metro label the registry already uses ("Detroit, MI"); else "City, ST" as given."""
    raw = re.sub(r"\s+", " ", str(city or "")).strip().strip(",")
    if not raw:
        return ""
    head = raw.split(",")[0].strip().lower()
    state = ""
    m = re.search(r"[, ]\s*([A-Za-z]{2})$", raw)
    if m and m.group(1).upper() in STATES:
        state = m.group(1).upper()
        head = raw[: m.start()].strip(" ,").lower()
    for label in known:
        city_part, _, st = label.partition(",")
        if city_part.strip().lower() == head and (not state or st.strip().upper() == state):
            return label
    return f"{head.title()}, {state}" if state else raw.title()


def read_rows(text: str) -> list[dict[str, str]]:
    reader = csv.reader(io.StringIO(text.lstrip("﻿")))
    rows = list(reader)
    if not rows:
        return []
    cols = [HEADERS.get(h.strip().lower(), "") for h in rows[0]]
    out = []
    for r in rows[1:]:
        rec = {c: (r[i].strip() if i < len(r) else "") for i, c in enumerate(cols) if c}
        if any(rec.values()):
            out.append(rec)
    return out


def fetch(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_HOSTS:
        raise ValueError("only a https://docs.google.com sheet export link is read")
    import requests
    resp = requests.get(url, timeout=30, headers={"User-Agent": "khatri-buyer-import/1.0"})
    resp.raise_for_status()
    if "text/html" in resp.headers.get("content-type", ""):
        raise ValueError("the sheet answered with a web page: share it 'anyone with the link can view' and use the CSV export link")
    return resp.content.decode("utf-8", errors="replace")


def _suppressed(email: str, phone: str) -> bool:
    """The sender's one stop list. Unreadable = treat as stopped (fail closed)."""
    try:
        from engine import free_lead_sourcing as fls
        na = fls._na()
        st = na.load_state()
        if email and na.is_suppressed(st, email):
            return True
        stopped = {digits10(p) for p in (st.get("do_not_contact_phones") or [])}
        return bool(phone and phone in stopped)
    except Exception:                                                # noqa: BLE001
        return True


def plan(rows: list[dict[str, str]], registry: list[dict[str, Any]], now: datetime, *, suppressed=_suppressed) -> tuple[list[dict], dict]:
    emails = {str(r.get("email") or "").strip().lower() for r in registry} - {""}
    phones = {digits10(r.get("phone")) for r in registry} - {""}
    names = {(name_key(r.get("company") or r.get("name")), str(r.get("market") or "")) for r in registry}
    names |= {(name_key(r.get("name")), str(r.get("market") or "")) for r in registry}
    known = sorted({str(r.get("market")) for r in registry if r.get("market")})
    counts = {"rows": len(rows), "new": 0, "duplicate": 0, "no_contact": 0, "bad_email": 0, "stopped": 0, "unknown_market": 0}
    new = []
    for row in rows:
        email = row.get("email", "").strip().lower()
        if email and not EMAIL.match(email):
            counts["bad_email"] += 1
            email = ""
        phone = digits10(row.get("phone"))
        if not email and not phone:
            counts["no_contact"] += 1
            continue
        city = row.get("city", "")
        if row.get("state") and not re.search(r"[, ]\s*[A-Za-z]{2}$", city.strip()):
            city = f"{city}, {row['state'].strip().upper()}"
        market = market_for(city, known)
        key_name = name_key(row.get("company") or row.get("name"))
        if (email and email in emails) or (phone and phone in phones) or (key_name and (key_name, market) in names):
            counts["duplicate"] += 1
            continue
        if suppressed(email, phone):
            counts["stopped"] += 1
            continue
        if market not in known:
            counts["unknown_market"] += 1
        lo, hi = parse_price_range(row.get("price_range"))
        box = "; ".join(x for x in (row.get("buy_box", ""), row.get("tag", ""), row.get("price_range", ""),
                                    ("ZIPs " + row["zips"]) if row.get("zips") else "") if x)
        rec = {"name": row.get("name") or row.get("company") or "", "company": row.get("company", ""), "email": email,
               "phone": ("+1" + phone) if phone else "", "market": market, "box": box or "cash buyer",
               "role": "cash buyer (unverified, Duet research)", "channel": "email" if email else "sms",
               "outreach_class": "disposition", "email_verdict": "", "source": SOURCE, "tag": row.get("tag", ""),
               "source_url": row.get("source_url", ""), "notes": row.get("notes", ""), "buy_box": row.get("buy_box", ""),
               "added_at": now.isoformat()}
        if lo:
            rec["price_min"] = lo
        if hi:
            rec["price_max"] = rec["max_price"] = hi
        new.append(rec)
        counts["new"] += 1
        emails.add(email) if email else None
        phones.add(phone) if phone else None
        names.add((key_name, market))
    return new, counts


def apply(new: list[dict[str, Any]], path: Path = REGISTRY) -> int:
    """Append under the registry's own lock (re-read inside it, so a concurrent writer's rows are kept and re-deduped)."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with lock.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        doc = json.loads(path.read_text()) if path.exists() else {"buyers": []}
        rows = doc.setdefault("buyers", [])
        emails = {str(r.get("email") or "").lower() for r in rows} - {""}
        phones = {digits10(r.get("phone")) for r in rows} - {""}
        added = 0
        for rec in new:
            if (rec["email"] and rec["email"] in emails) or (rec["phone"] and digits10(rec["phone"]) in phones):
                continue
            rows.append(rec)
            added += 1
        doc["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(doc, indent=1))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    return added


def pitch_hunting_deals(markets: set[str], now: datetime) -> int:
    """New buyers in a metro with a deal under contract / accepted / hunting get that deal's teaser now (no address, a $25K band),
    through the normal metro blast and every dispatch gate. Returns how many pitches were staged."""
    staged = 0
    try:
        from engine import anthropic_dispo_brain as brain
        from engine import deal_ledger
        for key, deal in deal_ledger.doc()["deals"].items():
            hunting = deal.get("stage") == "UNDER_CONTRACT" or deal.get("accepted_at") or deal.get("status") == "BUYER_HUNT"
            label = f"{str(deal.get('city') or '').strip()}, {str(deal.get('state') or '').strip().upper()}"
            if hunting and label in markets:
                staged += int(brain.dispatch_metro_buyer_blast(key, now, accepted=True) or 0)
    except Exception:                                                # noqa: BLE001 - the import itself already succeeded
        return staged
    return staged


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import the Duet Buyers sheet into the buyer registry")
    ap.add_argument("--csv")
    ap.add_argument("--url")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        from core.config import load_dotenv
        load_dotenv()
    except Exception:                                                # noqa: BLE001
        pass
    url = a.url or os.environ.get("DUET_BUYERS_CSV_URL", "")
    if a.csv:
        text = Path(a.csv).read_text(encoding="utf-8", errors="replace")
    elif url:
        text = fetch(url)
    else:
        print(json.dumps({"status": "not_configured", "hint": "set DUET_BUYERS_CSV_URL in .env (the sheet's CSV export link)"}))
        return 0
    registry = json.loads(REGISTRY.read_text()).get("buyers", []) if REGISTRY.exists() else []
    new, counts = plan(read_rows(text), registry, datetime.now(timezone.utc))
    counts["added"] = apply(new) if a.apply and new else 0
    if counts["added"]:
        counts["pitched"] = pitch_hunting_deals({r["market"] for r in new}, datetime.now(timezone.utc))
    counts["applied"] = bool(a.apply)
    print(json.dumps(counts) if a.json else " ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
