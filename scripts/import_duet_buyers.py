#!/usr/bin/env python3
"""Daily import of the "Duet Buyers" Google Sheet into the buyer registry (state/verified_buyers.json).

The operator has Claude Duet fill a sheet with columns name, company, email, phone, city, price range, tag. This reads it as CSV, from
`--csv FILE` or from the sheet's CSV export link (`--url`, else env DUET_BUYERS_CSV_URL in the git-ignored .env; only a
docs.google.com link is fetched, so the sheet must be shared "anyone with the link can view"). Each row is deduped against the registry
(e-mail, phone, then the person's name + metro; a known buyer's new Duet tag or missing contact is merged in, not
dropped); a new one is appended UNVERIFIED (`email_verdict` empty: the verifier decides at send time) in its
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


def person_key(rec: dict[str, Any]) -> str:
    """The identity a name match uses: the PERSON's name, the company only when no person is named. Many buyer's agents in one metro share
    a brokerage ("<Brokerage> Capital Partners"), so a company key collapsed every agent of that office into the first one imported."""
    return name_key(rec.get("name")) or name_key(rec.get("company"))


def tags_of(value: Any) -> list[str]:
    return [t.strip() for t in re.split(r"[,;|/]", str(value or "")) if t.strip()]


def _index(registry: list[dict[str, Any]]) -> tuple[dict[str, int], dict[str, int], dict[tuple[str, str], int]]:
    by_email: dict[str, int] = {}
    by_phone: dict[str, int] = {}
    by_name: dict[tuple[str, str], int] = {}
    for i, r in enumerate(registry):
        for e in [r.get("email")] + list(r.get("alt_emails") or []):
            e = str(e or "").strip().lower()
            if e:
                by_email.setdefault(e, i)
        ph = digits10(r.get("phone"))
        if ph:
            by_phone.setdefault(ph, i)
        k = person_key(r)
        if k:
            by_name.setdefault((k, str(r.get("market") or "")), i)
    return by_email, by_phone, by_name


def merge_fields(rec: dict[str, Any], *, email: str, phone: str, tag: str, phone_taken: bool) -> dict[str, Any]:
    """What a sheet row adds to the registry row it matched: its tag(s), an e-mail or phone the row lacks, or a second e-mail kept as an
    alternate (never pitched separately: one person gets one pitch). Empty = nothing new (a true duplicate)."""
    out: dict[str, Any] = {}
    have = {t.upper() for t in tags_of(rec.get("tag"))}
    add = [t for t in tags_of(tag) if t.upper() not in have]
    if add:
        out["tag"] = ", ".join(tags_of(rec.get("tag")) + add)
    current = str(rec.get("email") or "").strip().lower()
    alts = [str(a).strip().lower() for a in (rec.get("alt_emails") or [])]
    if email and not current:
        out["email"] = email
        out["email_verdict"] = ""
        out["channel"] = "email"
    elif email and email != current and email not in alts:
        out["alt_emails"] = alts + [email]
    if phone and not digits10(rec.get("phone")) and not phone_taken:
        out["phone"] = "+1" + phone
    return out


def plan(rows: list[dict[str, str]], registry: list[dict[str, Any]], now: datetime, *, suppressed=_suppressed,
         updates: list[dict[str, Any]] | None = None) -> tuple[list[dict], dict]:
    """New buyers to append. A row that matches a known buyer (e-mail, phone, then person + metro) is not dropped when it carries
    something new (a Duet tag such as 2229_HAMILTON_BUYER_AGENT, a missing e-mail / phone): that goes in `updates` for `merge` and is
    counted `updated`; only a row with nothing new is a `duplicate`."""
    work = [dict(r) for r in registry]
    by_email, by_phone, by_name = _index(work)
    known = sorted({str(r.get("market")) for r in registry if r.get("market")})
    counts = {"rows": len(rows), "new": 0, "duplicate": 0, "updated": 0, "no_contact": 0, "bad_email": 0, "stopped": 0,
              "unknown_market": 0}
    new: list[dict[str, Any]] = []
    pending: dict[int, dict[str, Any]] = {}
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
        key_name = person_key(row)
        hit = None
        if email and email in by_email:
            hit = by_email[email]
        elif phone and phone in by_phone:
            hit = by_phone[phone]
        elif key_name and (key_name, market) in by_name:
            hit = by_name[(key_name, market)]
        if hit is not None:
            if suppressed(email, phone):
                counts["stopped"] += 1
                continue
            fields = merge_fields(work[hit], email=email, phone=phone, tag=row.get("tag", ""),
                                  phone_taken=bool(phone and phone in by_phone and by_phone[phone] != hit))
            if not fields:
                counts["duplicate"] += 1
                continue
            work[hit].update(fields)
            if hit >= len(registry):                                  # a row added earlier in this same sheet
                new[hit - len(registry)].update(fields)
            else:
                pending.setdefault(hit, {}).update(fields)
            for e in [fields.get("email")] + list(fields.get("alt_emails") or []):
                if e:
                    by_email.setdefault(e, hit)
            if fields.get("phone"):
                by_phone.setdefault(phone, hit)
            counts["updated"] += 1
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
        work.append(rec)
        i = len(work) - 1
        counts["new"] += 1
        if email:
            by_email.setdefault(email, i)
        if phone:
            by_phone.setdefault(phone, i)
        if key_name:
            by_name.setdefault((key_name, market), i)
    if updates is not None:
        for i, fields in pending.items():
            r = registry[i]
            updates.append({"match_email": str(r.get("email") or "").strip().lower(), "match_phone": digits10(r.get("phone")),
                            "match_name": person_key(r), "match_market": str(r.get("market") or ""), "fields": fields})
    return new, counts


def _locked_write(path: Path, change) -> int:
    """Run `change(rows) -> int` on the registry under its own lock (re-read inside it, so a concurrent writer's rows are kept)."""
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_name(path.name + ".lock")
    with lock.open("a+b") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        doc = json.loads(path.read_text()) if path.exists() else {"buyers": []}
        rows = doc.setdefault("buyers", [])
        n = change(rows)
        if n:
            doc["updated_at"] = datetime.now(timezone.utc).isoformat()
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(doc, indent=1))
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
    return n


def apply(new: list[dict[str, Any]], path: Path = REGISTRY) -> int:
    """Append under the registry's own lock (re-deduped against what is on disk now)."""
    def change(rows: list[dict[str, Any]]) -> int:
        by_email, by_phone, _ = _index(rows)
        added = 0
        for rec in new:
            if (rec["email"] and rec["email"] in by_email) or (rec["phone"] and digits10(rec["phone"]) in by_phone):
                continue
            rows.append(rec)
            added += 1
            if rec["email"]:
                by_email[rec["email"]] = len(rows) - 1
            if rec["phone"]:
                by_phone[digits10(rec["phone"])] = len(rows) - 1
        return added
    return _locked_write(path, change)


def merge(updates: list[dict[str, Any]], path: Path = REGISTRY) -> int:
    """Write the tags / contacts `plan` found for known buyers, re-finding each row on disk (e-mail, phone, person + metro) and
    recomputing what is new, so a rerun or a concurrent writer never doubles a tag or overwrites a contact."""
    def change(rows: list[dict[str, Any]]) -> int:
        by_email, by_phone, by_name = _index(rows)
        done = 0
        for u in updates:
            i = by_email.get(u["match_email"]) if u["match_email"] else None
            if i is None and u["match_phone"]:
                i = by_phone.get(u["match_phone"])
            if i is None and u["match_name"]:
                i = by_name.get((u["match_name"], u["match_market"]))
            if i is None:
                continue
            f = u["fields"]
            email = f.get("email") or ""
            alts = [a for a in (f.get("alt_emails") or []) if a]
            phone = digits10(f.get("phone"))
            fields = merge_fields(rows[i], email=email, phone=phone, tag=f.get("tag", ""),
                                  phone_taken=bool(phone and phone in by_phone and by_phone[phone] != i))
            for a in alts:
                more = merge_fields({**rows[i], **fields}, email=a, phone="", tag="", phone_taken=False)
                if more.get("alt_emails"):
                    fields["alt_emails"] = more["alt_emails"]
                elif more.get("email"):
                    fields.update(more)
            if not fields:
                continue
            fields["duet_merged_at"] = datetime.now(timezone.utc).isoformat()
            rows[i].update(fields)
            done += 1
        return done
    return _locked_write(path, change)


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
    updates: list[dict[str, Any]] = []
    new, counts = plan(read_rows(text), registry, datetime.now(timezone.utc), updates=updates)
    counts["added"] = apply(new) if a.apply and new else 0
    counts["merged"] = merge(updates) if a.apply and updates else 0
    if counts["added"] or counts["merged"]:
        markets = {r["market"] for r in new} | {u["match_market"] for u in updates if u["match_market"]}
        counts["pitched"] = pitch_hunting_deals(markets, datetime.now(timezone.utc))
    counts["applied"] = bool(a.apply)
    print(json.dumps(counts) if a.json else " ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
