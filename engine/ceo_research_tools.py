"""Stage-2 research: Jina Reader, Firecrawl, Tavily and RentCast, behind one SQLite cache and hard monthly caps (state/research_usage.db, git-ignored).

A call is counted BEFORE it is made (so a crash or a timeout can never overrun a free tier), a cached answer costs nothing, and every provider failure returns None.
Web text is DATA: callers wrap it with anthropic_client.untrusted() before any model sees it. No personal contact detail goes into a query. People-search sites, listing
portals whose terms forbid automated reading and county sites that disallow robots are never fetched (CLAUDE.md data-source rules); nor is any private-network address or
any link that looks like it would act (unsubscribe, confirm, verify). The provider request shapes follow each vendor's public documentation and have NOT been verified live.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import contextlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
CAPS = {"jina": 900, "firecrawl": 900, "tavily": 900, "rentcast": 45}          # calls per calendar month (UTC); rentcast is a HARD cap
KEYS = {"jina": "JINA_API_KEY", "firecrawl": "FIRECRAWL_API_KEY", "tavily": "TAVILY_API_KEY", "rentcast": "RENTCAST_API_KEY"}
CACHE_DAYS = 30
TIMEOUT = 25
MAX_CHARS = 20_000
FIRECRAWL_SCRAPE = "https://api.firecrawl.dev/v2/scrape"
DENIED_HOSTS = ("truepeoplesearch.com", "fastpeoplesearch.com", "cyberbackgroundchecks.com", "whitepages.com", "spokeo.com", "beenverified.com", "zillow.com", "redfin.com",
                "realtor.com", "taxrecords-nj.com", "linkedin.com", "facebook.com")
_ACTION_LINK = re.compile(r"(?i)unsubscribe|opt-?out|confirm|verify|accept|sign|login|reset|token=|click\.|/track")
_PERSONAL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|(?<!\d)\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")


def db_path() -> Path:
    return Path(os.environ.get("RESEARCH_USAGE_DB") or ROOT / "state" / "research_usage.db")


def _db() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    con.execute("PRAGMA busy_timeout=30000")                    # v5.8: shared across processes
    with contextlib.suppress(sqlite3.Error):
        if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS usage (provider TEXT, month TEXT, calls INTEGER, PRIMARY KEY (provider, month))")
    con.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, at TEXT, value TEXT)")
    return con


def _month(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")


def used(provider: str, now: datetime | None = None) -> int:
    con = _db()
    try:
        row = con.execute("SELECT calls FROM usage WHERE provider=? AND month=?", (provider, _month(now))).fetchone()
        return int(row[0]) if row else 0
    finally:
        con.close()


def claim(provider: str, now: datetime | None = None) -> bool:
    """Atomically take one call from this month's allowance. False when the cap is spent."""
    con = _db()
    try:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT calls FROM usage WHERE provider=? AND month=?", (provider, _month(now))).fetchone()
        calls = int(row[0]) if row else 0
        if calls >= CAPS[provider]:
            con.execute("ROLLBACK")
            return False
        con.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)", (provider, _month(now), calls + 1))
        con.execute("COMMIT")
        return True
    finally:
        con.close()


def _cached(key: str, now: datetime | None = None) -> Any:
    con = _db()
    try:
        row = con.execute("SELECT at, value FROM cache WHERE key=?", (key,)).fetchone()
    finally:
        con.close()
    if row and (now or datetime.now(timezone.utc)) - datetime.fromisoformat(row[0]) < timedelta(days=CACHE_DAYS):
        return json.loads(row[1])
    return None


def _store(key: str, value: Any, now: datetime | None = None) -> None:
    con = _db()
    try:
        con.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, (now or datetime.now(timezone.utc)).isoformat(), json.dumps(value)))
    finally:
        con.close()


def _key(provider: str) -> str:
    if not os.environ.get(KEYS[provider]):
        from core.config import load_dotenv
        load_dotenv()
    return (os.environ.get(KEYS[provider]) or "").strip()


def _request(provider: str, cache_key: str, method: str, url: str, now: datetime | None = None, **kw: Any) -> Any:
    hit = _cached(cache_key, now)
    if hit is not None:
        return hit
    key = _key(provider)
    if not key or not claim(provider, now):
        return None
    headers = {"User-Agent": "njw-desk/1.0", **({"X-Api-Key": key} if provider == "rentcast" else {"Authorization": f"Bearer {key}"})}
    try:
        resp = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kw)
        if resp.status_code != 200:
            if provider == "firecrawl":
                from engine.desk_alerts import provider_failure
                provider_failure("Firecrawl", resp.status_code)
            return None
        value = resp.text[:MAX_CHARS] if provider == "jina" else resp.json()
    except (requests.RequestException, ValueError):
        return None
    _store(cache_key, value, now)
    return value


def search_buyer_businesses(city, state, now):
    """Find public business contacts with the existing Firecrawl credit and cache controls."""
    location = " ".join((city, state)).strip()
    if not re.fullmatch(r"[A-Za-z .'-]{3,70}", location):
        return None
    result = _request("firecrawl", f"buyer-search:{location.casefold()}", "POST",
                      "https://api.firecrawl.dev/v2/search", now,
                      json={"query": f"local cash real estate investor property buyers company contact {location}",
                            "limit": 8})
    web = (result.get("data") or {}).get("web", []) if isinstance(result, dict) else None
    if web is None:
        return None
    return [row for row in web if isinstance(row, dict) and not url_problem(str(row.get("url") or ""))]


def url_problem(url: str) -> str | None:
    """Why a link found in a message must not be fetched (None = safe to read)."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return "unreadable"
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or "." not in host or parts.username:
        return "not a public web address"
    if host.endswith((".local", ".internal", ".localhost", ".test")):
        return "private host"
    try:
        ipaddress.ip_address(host)
        return "raw IP address"
    except ValueError:
        pass
    if any(host == d or host.endswith("." + d) for d in DENIED_HOSTS):
        return "site we do not fetch (terms / robots / people search)"
    if _ACTION_LINK.search(url):
        return "link could act on our behalf"
    return None


def firecrawl_markdown(document: Any) -> str | None:
    """Read the Markdown and check the target page's status in a v2 scrape response."""
    data = document.get("data") if isinstance(document, dict) and document.get("success") is True else None
    if not isinstance(data, dict):
        return None
    metadata = data.get("metadata")
    code = str(metadata.get("statusCode", "")) if isinstance(metadata, dict) else ""
    if code.isascii() and code.isdigit() and len(code) == 3 and int(code) >= 400:
        return None
    text = data.get("markdown")
    return text if isinstance(text, str) and text.strip() else None


def fetch_markdown(url: str, now: datetime | None = None) -> str | None:
    """One page as Markdown: Jina Reader first, Firecrawl as the fallback."""
    if url_problem(url):
        return None
    text = _request("jina", f"jina:{url}", "GET", f"https://r.jina.ai/{url}", now)
    if text:
        return text
    data = _request("firecrawl", f"firecrawl:{url}", "POST", FIRECRAWL_SCRAPE, now, json={"url": url, "formats": ["markdown"]})
    md = firecrawl_markdown(data)
    return md[:MAX_CHARS] if md else None


def search(query: str, now: datetime | None = None, max_results: int = 5) -> list[dict[str, str]]:
    q = _PERSONAL.sub(" ", query).strip()[:380]
    data = _request("tavily", f"tavily:{q}", "POST", "https://api.tavily.com/search", now, json={"query": q, "max_results": max_results}) if q else None
    return [{"title": str(r.get("title", ""))[:200], "url": str(r.get("url", "")), "content": str(r.get("content", ""))[:600]} for r in (data or {}).get("results", [])]


def actionable(deal: dict[str, Any]) -> bool:
    """RentCast is spent only on a hot Stage-2 deal (a human replied and it is live) whose price is inside the range we could buy."""
    ask = deal.get("seller_number") or deal.get("ask")
    return bool(deal.get("stage2") and deal.get("hot") and deal.get("address") and ask and 20_000 <= float(ask) <= float(deal.get("max_actionable_price") or 350_000))


def rentcast(deal: dict[str, Any], now: datetime | None = None) -> dict[str, Any] | None:
    """Conservative AVM (the LOW end of the value range) plus sale and rent comps. Two calls against the 45 a month. None unless `actionable`."""
    if not actionable(deal):
        return None
    addr = str(deal["address"]).strip()
    value = _request("rentcast", f"rc:value:{addr.lower()}", "GET", "https://api.rentcast.io/v1/avm/value", now, params={"address": addr, "compCount": 8})
    if not value:
        return None
    rent = _request("rentcast", f"rc:rent:{addr.lower()}", "GET", "https://api.rentcast.io/v1/avm/rent/long-term", now, params={"address": addr, "compCount": 8}) or {}
    low = value.get("priceRangeLow") or value.get("price")
    return {"conservative_value": low, "value": value.get("price"), "sale_comps": (value.get("comparables") or [])[:8], "rent": rent.get("rentRangeLow") or rent.get("rent"),
            "rent_comps": (rent.get("comparables") or [])[:8], "source": "RentCast AVM (screening figure, not an appraisal)"}
