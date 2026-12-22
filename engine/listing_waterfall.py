"""Resilient multi-source listing and sold-comp fallback waterfall.

Activated when HomeHarvest (Realtor.com) is rate-limited, blocked, hits its
rolling-24h cap, or returns thin supply for a market. Chains configured
sources with per-provider circuit breakers and strict quality/compliance
filtering (no barred states, no DLBA/demolition shells, no retail traps):

  1. RentCast sale listings (when enabled & funded)
  2. Redfin public ZIP search + property detail (Firecrawl -> Apify fallback)
  3. Tavily / Serper public listing search + page extract
  4. Redfin public 6-month sold comps + free US Census batch geocoding

Every network response is cached in free_lead_sourcing's SQLite ledger so
repeated orchestrator ticks never hammer upstream providers or burn credits.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import time
from datetime import date, datetime, timezone
from typing import Any

from engine import free_lead_sourcing as fls
from engine.ceo_research_tools import FIRECRAWL_SCRAPE, firecrawl_markdown

BARRED_STATES: frozenset[str] = frozenset({
    "OR", "CT", "DE", "PA", "IL", "VA", "SC", "OK", "IA", "KY", "NE", "RI", "MO", "NJ",
})

_GARBAGE_TEXT = re.compile(
    r"(?i)\b(?:"
    r"dlba|detroit\s+land\s+bank|land\s+bank\s+authority|"
    r"scheduled\s+for\s+demolition|demolition\s+(?:list|order|candidate)|demo\s+list|"
    r"condemned|uninhabitable|tear[- ]?down|burn(?:ed|t)[- ]out\s+shell|"
    r"lot\s+only|vacant\s+lot|land\s+only|buildable\s+lot|"
    r"auction\.com|hubzu|xome|hud\s+home|fannie\s+mae|freddie\s+mac"
    r")\b"
)

_REDFIN_LISTING_CACHE_KEY = "waterfall:redfin_sale:v1:"
_REDFIN_DETAIL_CACHE_KEY = "waterfall:redfin_detail:v1:"
_REDFIN_SOLD_CACHE_KEY = "waterfall:redfin_sold:v1:"
_SEARCH_LISTING_CACHE_KEY = "waterfall:search_sale:v1:"

_CIRCUIT_FAILS: dict[str, int] = {}
_CIRCUIT_OPEN_UNTIL: dict[str, float] = {}
_CIRCUIT_REASON: dict[str, str] = {}

CIRCUIT_FAIL_THRESHOLD = 3
CIRCUIT_SOFT_COOLDOWN_S = 1800.0     # 30 min after 3 consecutive network/5xx errors
CIRCUIT_429_COOLDOWN_S = 7200.0      # 2 hours after 429 rate-limit
CIRCUIT_BILLING_COOLDOWN_S = 43200.0 # 12 hours after 401/402/403 billing/auth error

_REDFIN_PROP_LINK_RE = re.compile(
    r"\[([^\]]+?,\s*[A-Za-z .'-]+,\s*[A-Z]{2}\s+\d{5})\]\((https://www\.redfin\.com/[^)\s]+/home/\d+)\)"
)
_PRICE_RE = re.compile(r"\$\s*([\d,]{4,9})")
_BEDS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*beds?", re.I)
_BATHS_RE = re.compile(r"(\d+(?:\.\d+)?)\s*baths?", re.I)
_SQFT_RE = re.compile(r"([\d,]{3,6})\s*sq\.?\s*ft", re.I)
_YEAR_BUILT_RE = re.compile(r"\bBuilt\s+(?:in\s+)?((?:18|19|20)\d{2})\b", re.I)
_DOM_RE = re.compile(r"(?:Listed|On\s+Redfin)\s+(\d{1,4})\s+days?\b|\b(\d{1,4})\s+days?\s+on\s+Redfin\b", re.I)
_SOLD_DATE_RE = re.compile(r"SOLD\s+([A-Z]{3}\s+\d{1,2},\s+\d{4})", re.I)
_PRICE_REDUCED_RE = re.compile(r"(?i)\b(?:price\s+(?:cut|drop|reduced)|reduced\s+by|price\s+reduction)\b")
_AGENT_LINE_RE = re.compile(r"(?im)Listed\s+by\s+([^\n•|]+?)(?:[•|]\s*([^\n]+))?$")
_AGENT_ALT_RE = re.compile(r"(?im)Listing\s+agent\s*:\s*([^\n(]+)")
_BROKER_ALT_RE = re.compile(r"(?im)Listing\s+provided\s+courtesy\s+of\s*:\s*([^\n(]+)")
_EMAIL_IN_LINE_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PHONE_IN_TEXT_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)")

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def reset_circuits() -> None:
    """Clear in-memory circuit breakers (for tests)."""
    _CIRCUIT_FAILS.clear()
    _CIRCUIT_OPEN_UNTIL.clear()
    _CIRCUIT_REASON.clear()


def circuit_open(provider: str, now_ts: float | None = None) -> str | None:
    """Return open reason if provider's circuit breaker is tripped, else None."""
    now_ts = time.time() if now_ts is None else now_ts
    until = _CIRCUIT_OPEN_UNTIL.get(provider, 0.0)
    if now_ts < until:
        return _CIRCUIT_REASON.get(provider) or "open"
    return None


def record_provider_success(provider: str) -> None:
    _CIRCUIT_FAILS[provider] = 0
    _CIRCUIT_OPEN_UNTIL.pop(provider, None)
    _CIRCUIT_REASON.pop(provider, None)


def record_provider_failure(provider: str, status_code: int | None = None, reason: str = "") -> None:
    now_ts = time.time()
    if status_code in (401, 402, 403):
        _CIRCUIT_OPEN_UNTIL[provider] = now_ts + CIRCUIT_BILLING_COOLDOWN_S
        _CIRCUIT_REASON[provider] = f"http_{status_code}"
        return
    if status_code == 429:
        _CIRCUIT_OPEN_UNTIL[provider] = now_ts + CIRCUIT_429_COOLDOWN_S
        _CIRCUIT_REASON[provider] = "rate_limited"
        return
    fails = _CIRCUIT_FAILS.get(provider, 0) + 1
    _CIRCUIT_FAILS[provider] = fails
    if fails >= CIRCUIT_FAIL_THRESHOLD:
        _CIRCUIT_OPEN_UNTIL[provider] = now_ts + CIRCUIT_SOFT_COOLDOWN_S
        _CIRCUIT_REASON[provider] = reason or f"failures_{fails}"


def is_barred_or_garbage(candidate: dict[str, Any], now: datetime | None = None) -> str | None:
    """Return block code if candidate is in a barred state or is DLBA/demolition/garbage."""
    st = str(candidate.get("state") or "").strip().upper()
    if st in BARRED_STATES:
        return f"barred_state:{st}"
    try:
        from engine import outreach_policy
        if st and not outreach_policy.seller_allowed(st, fls._aware(now)):
            return f"state_not_allowed:{st}"
    except Exception:  # noqa: BLE001
        pass
    office = candidate.get("office") if isinstance(candidate.get("office"), dict) else {}
    broker = candidate.get("broker") if isinstance(candidate.get("broker"), dict) else {}
    blob = " ".join(str(x or "") for x in (
        candidate.get("description"),
        candidate.get("agent_name"),
        office.get("name"),
        broker.get("name"),
        candidate.get("street"),
    ))
    if _GARBAGE_TEXT.search(blob):
        return "dlba_or_demolition_or_land"
    return None


def _robots_allowed(url: str) -> bool:
    try:
        from engine import public_data_enricher as pde
        ok, _why = pde.robots_ok(url)
        return bool(ok)
    except Exception:  # noqa: BLE001
        return False


def _scrape_markdown_firecrawl(url: str, *, now: datetime, dry: bool) -> str | None:
    if dry or circuit_open("firecrawl"):
        return None
    key = fls._env_key("FIRECRAWL_API_KEY")
    if not key:
        return None
    if not _robots_allowed(url):
        return None
    cap = int(fls._budget_value(fls._raw_policy().get("budgets") or {}, "firecrawl_pages_month") or 300)
    if not fls.claim("firecrawl", cap, now):
        record_provider_failure("firecrawl", 402, "monthly_cap")
        return None
    try:
        resp = fls._http(
            "POST",
            FIRECRAWL_SCRAPE,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": fls.GENERIC_UA},
            json={"url": url, "formats": ["markdown"]},
            timeout=35,
        )
    except Exception as exc:  # noqa: BLE001
        record_provider_failure("firecrawl", reason=type(exc).__name__)
        return None
    code = getattr(resp, "status_code", 0)
    if code in (401, 402, 403, 429):
        from engine.desk_alerts import provider_failure
        provider_failure("Firecrawl", code)
        record_provider_failure("firecrawl", code)
        return None
    if code != 200:
        record_provider_failure("firecrawl", code)
        return None
    try:
        md = firecrawl_markdown(resp.json())
    except Exception:  # noqa: BLE001
        record_provider_failure("firecrawl", reason="bad_json")
        return None
    if md:
        record_provider_success("firecrawl")
    return md or None


def _scrape_markdown_apify(url: str, *, dry: bool) -> str | None:
    if dry or circuit_open("apify"):
        return None
    token = fls._env_key("APIFY_API_TOKEN")
    if not token or not _robots_allowed(url):
        return None
    got = fls.apify_run(
        "apify/website-content-crawler",
        {
            "startUrls": [{"url": url}],
            "maxCrawlDepth": 0,
            "maxCrawlPages": 1,
            "respectRobotsTxtFile": True,
            "crawlerType": "cheerio",
            "saveMarkdown": True,
        },
        max_charge_usd=0.04,
        timeout_s=35,
        memory_mb=512,
    )
    if not got.get("ok"):
        reason = str(got.get("reason") or "")
        if reason in ("over_budget", "no_token"):
            record_provider_failure("apify", 402, reason)
        else:
            record_provider_failure("apify", reason=reason)
        return None
    dataset = (got.get("run") or {}).get("defaultDatasetId") or ""
    if not re.fullmatch(r"[A-Za-z0-9]+", str(dataset)):
        return None
    try:
        resp = fls._http(
            "GET",
            f"{fls.APIFY_BASE}/datasets/{dataset}/items",
            params={"limit": 1},
            headers={"Authorization": f"Bearer {token}", "User-Agent": fls.GENERIC_UA},
            timeout=25,
        )
        rows = resp.json() if getattr(resp, "status_code", 0) == 200 else []
    except Exception:  # noqa: BLE001
        return None
    if rows and isinstance(rows[0], dict):
        record_provider_success("apify")
        return str(rows[0].get("markdown") or rows[0].get("text") or "") or None
    return None


def _fetch_markdown(url: str, *, now: datetime, dry: bool) -> str | None:
    md = _scrape_markdown_firecrawl(url, now=now, dry=dry)
    if md:
        return md
    return _scrape_markdown_apify(url, dry=dry)


def _split_address_label(label: str) -> tuple[str, str, str, str]:
    parts = [p.strip() for p in str(label or "").split(",")]
    if len(parts) < 3:
        return "", "", "", ""
    street = parts[0]
    city = parts[-2]
    st_zip = parts[-1].split()
    state = st_zip[0].upper() if st_zip else ""
    zip5 = re.sub(r"\D", "", st_zip[1])[:5] if len(st_zip) > 1 else ""
    return street, city, state, zip5


def _parse_redfin_search_markdown(md: str, market: dict[str, Any], *, min_dom: int) -> list[dict[str, Any]]:
    """Extract normalized active candidate dicts from a Redfin ZIP search markdown page."""
    if not md:
        return []
    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    matches = list(_REDFIN_PROP_LINK_RE.finditer(md))
    for i, m in enumerate(matches):
        label, url = m.group(1), m.group(2)
        if url in seen_urls:
            continue
        seen_urls.add(url)
        street, city, state, zip5 = _split_address_label(label)
        if not street or len(zip5) != 5 or state != market.get("state"):
            continue
        if zip5 not in set(market.get("zips") or []):
            continue
        start = max(0, m.start() - 1200)
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(md), m.end() + 400)
        chunk = md[start:end]
        price_m = list(_PRICE_RE.finditer(chunk[:m.start() - start + 80]))
        if not price_m:
            continue
        ask = fls._num(price_m[-1].group(1))
        if not ask:
            continue
        beds_m = _BEDS_RE.search(chunk)
        baths_m = _BATHS_RE.search(chunk)
        sqft_m = _SQFT_RE.search(chunk)
        dom_m = _DOM_RE.search(chunk)
        dom = int(dom_m.group(1) or dom_m.group(2)) if dom_m else int(min_dom)
        desc_lines = [
            ln.strip()
            for ln in chunk.splitlines()
            if len(ln.strip()) > 60 and not ln.strip().startswith(("-", "!", "["))
        ]
        description = " ".join(desc_lines[:3])[:1200]
        ptype = "multi_family" if re.search(r"(?i)\b(?:duplex|triplex|fourplex|multi[- ]?family|2[- ]family|3[- ]family)\b", description) else "single_family"
        cand = {
            "street": fls._hc().street(street) or street,
            "city": city,
            "state": state,
            "zip": zip5,
            "county_fips": market.get("county_fips") or "",
            "county": market.get("county") or "",
            "ask": ask,
            "dom": dom,
            "price_cut": bool(_PRICE_REDUCED_RE.search(chunk)),
            "beds": fls._num(beds_m.group(1)) if beds_m else None,
            "baths": fls._num(baths_m.group(1)) if baths_m else None,
            "sqft": fls._num(sqft_m.group(1)) if sqft_m else None,
            "year_built": None,
            "units": 2 if ptype == "multi_family" else 1,
            "property_type": ptype,
            "agent_name": "",
            "agent_email": "",
            "agent_phone": "",
            "office": {"name": "", "email": ""},
            "broker": {"name": ""},
            "raw": {"source": "redfin_waterfall", "details": [], "tags": ["price_reduced"] if _PRICE_REDUCED_RE.search(chunk) else [], "flags": {}, "description": {"text": description}},
            "listing_id": url.rstrip("/").rpartition("/")[2],
            "url": url,
            "property_id": url.rstrip("/").rpartition("/")[2],
            "lat": None,
            "lon": None,
            "estimated_value": None,
            "original_list_price": None,
            "description": description,
            "distress": [],
            "market": market.get("key"),
            "market_label": market.get("label"),
            "last_sale_price": None,
            "last_sale_date": None,
        }
        if not is_barred_or_garbage(cand):
            out.append(cand)
    return out


def _enrich_redfin_detail(cand: dict[str, Any], *, now: datetime, dry: bool) -> dict[str, Any]:
    """Fetch a single Redfin property detail page (cached 24h) to populate agent, brokerage, DOM, year_built, and email."""
    url = str(cand.get("url") or "")
    if not url or "redfin.com/" not in url:
        return cand
    ck = _REDFIN_DETAIL_CACHE_KEY + url.rstrip("/").rpartition("/")[2]
    hit = fls._cached(ck, now, max_age_days=1.0)
    if not isinstance(hit, dict):
        md = _fetch_markdown(url, now=now, dry=dry)
        if not md:
            return cand
        hit = _parse_redfin_detail_markdown(md)
        if not dry:
            with contextlib.suppress(Exception):
                fls._store(ck, hit, now)
    out = dict(cand)
    for k in ("agent_name", "agent_email", "agent_phone", "year_built", "dom"):
        if hit.get(k) and not out.get(k):
            out[k] = hit[k]
    if hit.get("broker_name"):
        out["broker"] = {"name": hit["broker_name"]}
        out["office"] = {"name": hit["broker_name"], "email": str(hit.get("broker_email") or "")}
    if hit.get("price_cut"):
        out["price_cut"] = True
    if hit.get("description") and len(str(hit["description"])) > len(str(out.get("description") or "")):
        out["description"] = hit["description"]
        raw = dict(out.get("raw") or {})
        raw["description"] = {"text": hit["description"]}
        out["raw"] = raw
    return out


def _parse_redfin_detail_markdown(md: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not md:
        return out
    m_agent = _AGENT_LINE_RE.search(md)
    if m_agent:
        out["agent_name"] = m_agent.group(1).strip()
        if m_agent.group(2):
            out["broker_name"] = m_agent.group(2).strip()
    if not out.get("agent_name") and (m2 := _AGENT_ALT_RE.search(md)):
        out["agent_name"] = m2.group(1).strip()
    if not out.get("broker_name") and (m3 := _BROKER_ALT_RE.search(md)):
        out["broker_name"] = m3.group(1).strip()
    for ln in md.splitlines():
        low = ln.lower()
        if ("(agent)" in low or "listed by" in low or "listing agent" in low) and (em := _EMAIL_IN_LINE_RE.search(ln)):
            addr = em.group(0).strip().lower()
            if "redfin.com" not in addr:
                out.setdefault("agent_email", addr)
        if "(broker)" in low and (em := _EMAIL_IN_LINE_RE.search(ln)):
            addr = em.group(0).strip().lower()
            if "redfin.com" not in addr:
                out.setdefault("broker_email", addr)
        if "listing agent" in low and (ph := _PHONE_IN_TEXT_RE.search(ln)):
            out.setdefault("agent_phone", ph.group(0))
    if yb := _YEAR_BUILT_RE.search(md):
        out["year_built"] = int(yb.group(1))
    if dm := _DOM_RE.search(md):
        out["dom"] = int(dm.group(1) or dm.group(2))
    out["price_cut"] = bool(_PRICE_REDUCED_RE.search(md))
    return out


def _attach_geocode(cands: list[dict[str, Any]]) -> list[dict[str, Any]]:
    need = [c for c in cands if fls._num(c.get("lat")) is None or fls._num(c.get("lon")) is None]
    if not need:
        return cands
    try:
        from engine import public_data_enricher as pde
        # Active listings use "street", sold comps use "address": pass whichever is populated.
        rows = [(i, c.get("street") or c.get("address") or "", c.get("city", ""), c.get("state", ""), c.get("zip", "")) for i, c in enumerate(need)]
        res = pde.geocode_batch(rows)
        for i, c in enumerate(need):
            g = res.get(str(i)) or res.get(i)
            if isinstance(g, dict) and g.get("lat") is not None and g.get("lon") is not None:
                c["lat"], c["lon"] = float(g["lat"]), float(g["lon"])
    except Exception:  # noqa: BLE001 - best-effort geocoding
        pass
    return cands


def _parse_sold_date(text: str) -> str | None:
    m = re.match(r"([A-Z]{3})\s+(\d{1,2}),\s+(\d{4})", str(text or "").strip().upper())
    if not m:
        return None
    mon = _MONTHS.get(m.group(1))
    if not mon:
        return None
    try:
        return date(int(m.group(3)), mon, int(m.group(2))).isoformat()
    except ValueError:
        return None


def _parse_redfin_sold_markdown(md: str, zip_code: str) -> list[dict[str, Any]]:
    """Parse Redfin 6-month sold search markdown into _slim_sold-compatible dicts."""
    if not md:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    matches = list(_REDFIN_PROP_LINK_RE.finditer(md))
    for i, m in enumerate(matches):
        label, url = m.group(1), m.group(2)
        if url in seen:
            continue
        seen.add(url)
        street, city, state, zip5 = _split_address_label(label)
        if not street or zip5 != zip_code:
            continue
        # Redfin search cards put sold date, price, and sqft BEFORE the address link; slice from the previous link.
        start = matches[i - 1].end() if i > 0 else max(0, m.start() - 1000)
        end = min(len(md), m.end() + 80)
        chunk = md[start:end]
        before_link = chunk[:m.start() - start]
        sold_m = list(_SOLD_DATE_RE.finditer(before_link))
        sold_date = _parse_sold_date(sold_m[-1].group(1)) if sold_m else None
        price_m = list(_PRICE_RE.finditer(before_link))
        price = fls._num(price_m[-1].group(1)) if price_m else None
        sqft_m = list(_SQFT_RE.finditer(before_link))
        sqft = fls._num(sqft_m[-1].group(1)) if sqft_m else None
        if not (sold_date and price and sqft):
            continue
        ptype = "multi_family" if re.search(r"(?i)\b(?:duplex|triplex|fourplex|multi[- ]?family|2[- ]family)\b", chunk) else "single_family"
        ev = fls.finished_wording(chunk) or ""
        out.append({
            "address": fls._hc().street(street) or street,
            "city": city,
            "zip": zip5,
            "state": state,
            "lat": None,
            "lon": None,
            "property_type": ptype,
            "units": 2 if ptype == "multi_family" else 1,
            "sqft": sqft,
            "year_built": None,
            "sold_price": price,
            "sold_date": sold_date,
            "mls": True,
            "property_id": url.rstrip("/").rpartition("/")[2],
            "evidence": ev,
            "lot": bool(fls._LOT_SOLD.search(chunk)),
            "new_build": bool(fls._NEW_BUILD.search(chunk) or fls._NEW_BUILD_SOLD.search(chunk)),
        })
    return out


def pull_fallback_sold_comps(zip_code: str, *, now: datetime, dry: bool = False) -> list[dict[str, Any]]:
    """Fallback sold comps for a ZIP from Redfin public sold-6mo search + Census batch geocoding."""
    z = fls._zip5(zip_code)
    if len(z) != 5:
        return []
    ck = _REDFIN_SOLD_CACHE_KEY + z
    hit = fls._cached(ck, now, max_age_days=fls.SOLD_CACHE_DAYS)
    if isinstance(hit, list) and hit:
        return hit
    if dry:
        return []
    url = f"https://www.redfin.com/zipcode/{z}/filter/include=sold-6mo,min-price=40k"
    md = _fetch_markdown(url, now=now, dry=dry)
    if not md:
        return []
    rows = _parse_redfin_sold_markdown(md, z)
    rows = _attach_geocode(rows)
    kept = [r for r in rows if fls._num(r.get("lat")) is not None and fls._num(r.get("lon")) is not None]
    if kept:
        with contextlib.suppress(Exception):
            fls._store(ck, kept, now)
    return kept


def _search_listing_urls(market: dict[str, Any], zip_code: str, *, now: datetime, dry: bool) -> list[str]:
    if dry:
        return []
    ck = _SEARCH_LISTING_CACHE_KEY + zip_code
    hit = fls._cached(ck, now, max_age_days=0.25)
    if isinstance(hit, list):
        return hit
    city = str(market.get("label") or market.get("key") or "")
    state = str(market.get("state") or "")
    query = f'{city} {state} {zip_code} "price reduced" OR "as-is" OR "days on" site:redfin.com/OH/ OR site:redfin.com/{state}/'
    urls: list[str] = []
    if not circuit_open("tavily") and fls._env_key("TAVILY_API_KEY"):
        cap = int(fls._budget_value(fls._raw_policy().get("budgets") or {}, "tavily_searches_month") or 300)
        if fls.claim("tavily", cap, now):
            try:
                resp = fls._http(
                    "POST",
                    "https://api.tavily.com/search",
                    json={"api_key": fls._env_key("TAVILY_API_KEY"), "query": query, "max_results": 8},
                    timeout=20,
                )
                if getattr(resp, "status_code", 0) == 200:
                    record_provider_success("tavily")
                    for item in (resp.json() or {}).get("results") or []:
                        u = str((item or {}).get("url") or "")
                        if "/home/" in u and _robots_allowed(u):
                            urls.append(u)
                else:
                    record_provider_failure("tavily", getattr(resp, "status_code", 0))
            except Exception as exc:  # noqa: BLE001
                record_provider_failure("tavily", reason=type(exc).__name__)
    if not urls and not circuit_open("serper") and fls._env_key("SERPER_API_KEY"):
        data = fls._serper_search(query, now)
        for item in (data or {}).get("organic") or []:
            u = str((item or {}).get("link") or "")
            if "/home/" in u and _robots_allowed(u):
                urls.append(u)
    urls = list(dict.fromkeys(urls))[:6]
    if urls:
        with contextlib.suppress(Exception):
            fls._store(ck, urls, now)
    return urls


def pull_fallback_listings(
    market: dict[str, Any],
    pol: dict[str, Any],
    *,
    now: datetime,
    limit: int = 20,
    dry: bool = False,
    stats: dict[str, Any] | None = None,
    detail_cap: int = 8,
    include_rentcast: bool = True,
) -> list[dict[str, Any]]:
    """Pull screened active candidates from fallback providers (RentCast -> Redfin Firecrawl/Apify -> Tavily/Serper)."""
    if str(market.get("state") or "").upper() in BARRED_STATES:
        return []
    lo, hi, dom = fls.screen_numbers(pol, market)
    lo_k, hi_k = max(10, int(lo // 1000)), max(20, int(hi // 1000))
    out: dict[str, dict[str, Any]] = {}

    def consider(c: dict[str, Any], source_tag: str) -> None:
        if is_barred_or_garbage(c, now):
            return
        if fls.screen_candidate(c, pol, now=now, market=market) is not None:
            return
        k = fls._addr_key(c.get("street"), c.get("zip"))
        if k and k not in out:
            c["units"] = fls.candidate_units(c)
            out[k] = c
            if stats is not None:
                stats[source_tag] = stats.get(source_tag, 0) + 1

    # 1. RentCast (when active & allowed by policy; never spillover)
    if include_rentcast and not fls.spillover(market) and not circuit_open("rentcast"):
        try:
            extra = fls.rentcast_topup(market, now=now, dry=dry, reason="waterfall")
            for c in extra:
                consider(c, "rentcast_candidates")
        except Exception as exc:  # noqa: BLE001
            record_provider_failure("rentcast", reason=type(exc).__name__)

    # 2. Redfin public ZIP pages via Firecrawl / Apify
    zips = fls._zip_order(market)
    scraped_zips = 0
    for z in zips:
        if len(out) >= limit or scraped_zips >= 3:
            break
        ck = f"{_REDFIN_LISTING_CACHE_KEY}{z}:{lo_k}-{hi_k}:{dom}"
        hit = fls._cached(ck, now, max_age_days=fls.FOR_SALE_CACHE_HOURS / 24.0)
        if isinstance(hit, list):
            for c in hit:
                if isinstance(c, dict):
                    consider(c, "waterfall_redfin_cache_hits")
            continue
        if dry:
            continue
        url = f"https://www.redfin.com/zipcode/{z}/filter/min-days-on-market={dom},min-price={lo_k}k,max-price={hi_k}k"
        md = _fetch_markdown(url, now=now, dry=dry)
        scraped_zips += 1
        if not md:
            continue
        parsed = _parse_redfin_search_markdown(md, market, min_dom=dom)
        if parsed and not dry:
            with contextlib.suppress(Exception):
                fls._store(ck, parsed, now)
        for c in parsed:
            consider(c, "waterfall_redfin_candidates")

    # 3. Search engine discovery (Tavily -> Serper) if still thin
    if len(out) < min(4, limit) and zips and not dry:
        urls = _search_listing_urls(market, zips[0], now=now, dry=dry)
        for u in urls[:3]:
            if len(out) >= limit:
                break
            md = _fetch_markdown(u, now=now, dry=dry)
            if not md:
                continue
            detail = _parse_redfin_detail_markdown(md)
            m_addr = re.search(r"(\d+\s+[^,\n]+),\s*([^,\n]+),\s*([A-Z]{2})\s+(\d{5})", md)
            p_m = _PRICE_RE.search(md)
            if not (m_addr and p_m):
                continue
            cand = {
                "street": fls._hc().street(m_addr.group(1)) or m_addr.group(1),
                "city": m_addr.group(2).strip(),
                "state": m_addr.group(3).strip().upper(),
                "zip": m_addr.group(4),
                "county_fips": market.get("county_fips") or "",
                "county": market.get("county") or "",
                "ask": fls._num(p_m.group(1)),
                "dom": detail.get("dom") or dom,
                "price_cut": bool(detail.get("price_cut")),
                "beds": None,
                "baths": None,
                "sqft": fls._num(_SQFT_RE.search(md).group(1)) if _SQFT_RE.search(md) else None,
                "year_built": detail.get("year_built"),
                "units": 1,
                "property_type": "single_family",
                "agent_name": detail.get("agent_name") or "",
                "agent_email": detail.get("agent_email") or "",
                "agent_phone": detail.get("agent_phone") or "",
                "office": {"name": detail.get("broker_name") or "", "email": detail.get("broker_email") or ""},
                "broker": {"name": detail.get("broker_name") or ""},
                "raw": {"source": "search_waterfall", "details": [], "tags": [], "flags": {}, "description": {"text": ""}},
                "listing_id": u.rstrip("/").rpartition("/")[2],
                "url": u,
                "property_id": u.rstrip("/").rpartition("/")[2],
                "lat": None,
                "lon": None,
                "estimated_value": None,
                "original_list_price": None,
                "description": "",
                "distress": [],
                "market": market.get("key"),
                "market_label": market.get("label"),
                "last_sale_price": None,
                "last_sale_date": None,
            }
            consider(cand, "waterfall_search_candidates")

    # 4. Paid Tier 1 Gemini Search Grounding (upstream discovery when Realtor/Tavily/Serper are blocked or exhausted)
    if len(out) < min(6, limit) and not dry:
        gem_cands = gemini_grounded_listings(
            market,
            pol,
            zip_code=zips[0] if zips else "",
            now=now,
            limit=max(4, limit - len(out)),
            dry=dry,
            stats=stats,
        )
        for cand in gem_cands:
            consider(cand, "waterfall_gemini_candidates")

    # Enrich top candidates missing agent contact / year_built and attach Census geocode
    ranked = sorted(out.values(), key=fls._rank_key)[:limit]
    enriched: list[dict[str, Any]] = []
    details_used = 0
    for c in ranked:
        if not dry and details_used < detail_cap and (not c.get("agent_email") or not c.get("agent_name")):
            c = _enrich_redfin_detail(c, now=now, dry=dry)
            details_used += 1
        if is_barred_or_garbage(c, now):
            continue
        if fls.screen_candidate(c, pol, now=now, market=market) is None:
            enriched.append(c)
    return _attach_geocode(enriched)


_GEMINI_LISTING_CACHE_KEY = "waterfall:gemini_listings:v1:"


def gemini_grounded_listings(
    market: dict[str, Any],
    pol: dict[str, Any],
    *,
    zip_code: str = "",
    now: datetime,
    limit: int = 8,
    dry: bool = False,
    stats: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Paid Tier 1 Gemini Search Grounding upstream listing discovery inside the $9/mo cap."""
    st = str(market.get("state") or "").strip().upper()
    if dry or st in BARRED_STATES:
        return []
    mkey = str(market.get("key") or market.get("label") or st).lower()
    ck = f"{_GEMINI_LISTING_CACHE_KEY}{mkey}:{zip_code or 'all'}"
    hit = fls._cached(ck, now, max_age_days=0.5)
    if isinstance(hit, list):
        if stats is not None:
            stats["waterfall_gemini_cache_hits"] = stats.get("waterfall_gemini_cache_hits", 0) + len(hit)
        return [c for c in hit if isinstance(c, dict)][:limit]
    from engine import anthropic_client as ac, llm_router
    if not (ac.gemini_paid_tier1() or os.environ.get("LLM_GEMINI_PAID", "").strip().lower() in ("1", "true", "yes", "on")):
        return []
    if not (llm_router._env_key("GEMINI_PAID_API_KEY") or llm_router._env_key("GEMINI_API_KEY")):
        return []
    if ac.gemini_paid_room(now) <= 0.15:
        return []
    lo, hi, dom = fls.screen_numbers(pol, market)
    city = str(market.get("label") or market.get("key") or "").split(",")[0].strip()
    area = f"{city}, {st}" + (f" (focus ZIP {zip_code})" if zip_code else "")
    prompt = (
        f"Find {min(limit, 8)} currently active for-sale 1-3 family distressed, fixer-upper, price-reduced, or stale ({dom}+ DOM) "
        f"residential listings in {area} priced between ${int(lo):,} and ${int(hi):,}. Exclude auctions, land bank / DLBA shells, "
        f"demolition lots, and turnkey remodels.\n"
        "Return ONLY a JSON array of objects with keys: street, city, state, zip, ask, beds, baths, sqft, year_built, dom, "
        "price_cut, url, agent_name, agent_email, agent_phone, brokerage, description."
    )
    sys_p = "Real estate research assistant. Return strictly factual currently active listings found via Google Search in valid JSON array format."
    try:
        res = llm_router.gemini_search_grounding(
            prompt, system=sys_p, now=now, group="sourcing", job="waterfall_gemini_discovery", max_tokens=1100, timeout=25.0
        )
    except Exception as exc:  # noqa: BLE001
        if stats is not None:
            stats["waterfall_gemini_error"] = type(exc).__name__
        return []
    text = str(res.get("text") or "").strip()
    raw_list: list[dict[str, Any]] = []
    if m_json := re.search(r"\[[\s\S]*\]", text):
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(m_json.group(0))
            if isinstance(parsed, list):
                raw_list = [r for r in parsed if isinstance(r, dict)]
    out: list[dict[str, Any]] = []
    for r in raw_list:
        street = str(r.get("street") or "").strip()
        r_city = str(r.get("city") or city).strip()
        r_state = str(r.get("state") or st).strip().upper()
        r_zip = re.sub(r"\D", "", str(r.get("zip") or zip_code or ""))[:5]
        ask = fls._num(r.get("ask"))
        if not street or not r_state or r_state in BARRED_STATES or len(r_zip) != 5 or not ask:
            continue
        url = str(r.get("url") or "").strip()
        out.append({
            "street": fls._hc().street(street) or street,
            "city": r_city,
            "state": r_state,
            "zip": r_zip,
            "county_fips": market.get("county_fips") or "",
            "county": market.get("county") or "",
            "ask": ask,
            "dom": int(fls._num(r.get("dom")) or dom),
            "price_cut": bool(r.get("price_cut")),
            "beds": fls._num(r.get("beds")),
            "baths": fls._num(r.get("baths")),
            "sqft": fls._num(r.get("sqft")),
            "year_built": int(fls._num(r.get("year_built"))) if fls._num(r.get("year_built")) else None,
            "units": 1,
            "property_type": "single_family",
            "agent_name": str(r.get("agent_name") or "").strip(),
            "agent_email": str(r.get("agent_email") or "").strip().lower(),
            "agent_phone": str(r.get("agent_phone") or "").strip(),
            "office": {"name": str(r.get("brokerage") or "").strip(), "email": ""},
            "broker": {"name": str(r.get("brokerage") or "").strip()},
            "raw": {"source": "gemini_grounded_waterfall", "details": [], "tags": [], "flags": {}, "description": {"text": str(r.get("description") or "")}},
            "listing_id": hashlib.sha1(f"{street}|{r_zip}".encode()).hexdigest()[:16] if "hashlib" in globals() else url.rstrip("/").rpartition("/")[2],
            "url": url,
            "property_id": "",
            "lat": None,
            "lon": None,
            "estimated_value": None,
            "original_list_price": None,
            "description": str(r.get("description") or "").strip(),
            "distress": ["price_drop"] if r.get("price_cut") else [],
            "market": market.get("key"),
            "market_label": market.get("label"),
            "last_sale_price": None,
            "last_sale_date": None,
        })
    if out:
        with contextlib.suppress(Exception):
            fls._store(ck, out, now)
        if stats is not None:
            stats["waterfall_gemini_raw"] = stats.get("waterfall_gemini_raw", 0) + len(out)
    return out[:limit]
