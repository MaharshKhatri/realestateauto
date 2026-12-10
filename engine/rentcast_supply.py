"""RentCast sale-listing top-up for the Dec 2026 pilot refill (engine/free_lead_sourcing.refill asks for it when a market runs thin or
while Realtor.com is paused): at most ONE paid call per pilot market per Eastern day, its rows mapped into exactly the candidate shape
free_lead_sourcing._candidate gives, so every later step (dedupe, enrichment, the seller block, underwriting, contact routing and the
sender's own gates) treats a RentCast listing like a Realtor.com one. Nothing here sends, queues or texts anything.

Why it is fenced so hard: RentCast bills overage automatically and has no hard cap, so the claims below are the only protection.
In this order:
  1. RENTCAST_API_KEY is set (the environment, after core.config.load_dotenv()), and the ACTIVE pilot policy's
     budgets.rentcast_listings_month is above 0 (engine.quant_pricing.pilot_knob). No active policy counts as 0: a paid source never
     runs on the shipped fallback numbers, and a source switched off this way returns nothing at all, not even a cached answer;
  2. today's answer first: when a pull of this market cached its rows today (the free_lead_sourcing ledger cache, key
     rentcast_sale:<market>:<Eastern date>), every call that day, live or dry, gets them back with no claim, no request and no write
     (reason from_cache), whatever steps 3 and 4 say now: they are paid for. A refill keeps only its room and the market's quota of a
     pull, so the rest go to the next refill that day instead of expiring at midnight and being bought again tomorrow. Each row is
     screened again before it leaves (screen_cached: today's market lists, policy and screen numbers; an exclusion added since, or an
     entry an older version cached, never brings a row back around them);
  3. no refusal RentCast gave earlier (401 / 402 / 403 / 429) still holds: one stops every claim for the rest of the process (a module
     flag) and, recorded in the state file, for every later process for STOP_HOURS (a dead key would otherwise burn the month's sub-cap
     one market at a time; clear_stop() lifts it once the key is fixed);
  4. the SHARED RentCast counter (engine.public_data_enricher.research_db_path(): table usage(provider, month, calls), row ("rentcast",
     UTC "YYYY-MM"), read through a read-only connection that never creates the file; unreadable = stop) shows fewer than
     rentcast_calls_month - rentcast_hot_reply_reserve calls (45 - 20 = 25): the hot replies' AVM calls always keep their reserve;
  5. this market was not pulled yet today (Eastern date: the day mark in <free_lead_sourcing.state_dir()>/rentcast_supply.json, mode
     600). A mark with nothing cached (the call failed, is still in flight in another process, or its rows could not be stored) is
     already_pulled_today: never paid for twice;
  6. a dry run stops here: no claim, no request, no write of this module's own;
  7. this module's own monthly sub-cap is claimed: free_lead_sourcing.claim("rentcast_listings", budgets.rentcast_listings_month);
  8. the shared counter is claimed: public_data_enricher.claim_rentcast(now) (it enforces the 45; False = stop).
Steps 5, 7 and 8 and the day's mark run under one file lock (step 2 is read again there first, for a pull another process finished
while this one waited, and steps 3 and 4 once more right before the claims), and the mark is written BEFORE the request: two processes
never both pay for one market, and a request that failed (timeout, 5xx) is not paid for again the same day. A sub-cap slot taken when
step 8 then refuses stays used (the shared counter is full at that point, so step 4 stops every later try before it claims anything).

The request: GET https://api.rentcast.io/v1/listings/sale with the X-Api-Key header, city + state of the market, status=Active,
price=<listing.price.min>:<listing.price.max>, propertyType=Single Family|Multi-Family (RentCast: Multi-Family is a 2-4 unit building,
Apartment 5+), limit=500 (the endpoint's maximum), no daysOld filter (the screen is 45+ days OR a price cut, so it is applied here),
30-second timeout, redirects NOT followed (requests would forward the X-Api-Key header to another host). A keyed API follows its API
terms, not robots.txt (engine/public_data_enricher.py's rule for RentCast, HUD and FRED). The key is never logged, never put in an
exception text, a cache key, the state file or a return value; an exception keeps only its class name.

Kept rows (screen_row): the market's state and ZIPs; never an exclude_zips / exclude_cities place of the market dict or of the policy's
market (case-insensitive), never one engine.quant_pricing.pilot_market_for leaves out, and never an Ohio point-of-sale-inspection
suburb (OH_POS_CITIES / OH_POS_ZIPS: the sniper's list, a floor the policy can only add to); single family or multi-family, active;
listingType "Standard" only, for the listing and for every entry of its current listing period (Foreclosure / Short Sale / New
Construction are refused and counted, an unknown or missing type too: the raw evidence built below would otherwise vouch for it);
an ask inside the policy's price screen; not new construction (a builder record or a house built this year or last); a stated unit
count inside listing.units; a street; no institutional seller or iBuyer in the agent / office name; 45+ days on the market OR a price
cut (listing.price_reduced_qualifies). Duplicates within the answer are dropped.

Mapping (to_candidate): street = engine.human_copy.street(addressLine1); dom = daysOnMarket (else the days since listedDate);
original_list_price and price_cut from history (price_history: a later listing event of the current listing period, or today's ask,
lower than the period's first price is a cut); units = 1 for a single family, else None unless the record states a count (a
Multi-Family with no count stays None with property_type "multi_family": the refill's 2-4-unit rule decides it); property_type uses the
Realtor.com words the refill compares against ("single_family" / "multi_family"); description "" (RentCast carries no remarks);
agent_* from listingAgent; office from listingOffice; broker {name: listingOffice.name}; county_fips / county from the market; url None;
listing_id = mlsNumber or the RentCast id. raw = {"source": "rentcast", "listing_type", "mls_number", "details", "tags", "flags",
"description"} with no photos: details is a LIST of {"category", "text": ["Key: Value", ...]} and flags a DICT, because the sender's
engine.presend_gate.reo_reasons iterates the one and calls .get on the other (build_deal_item copies both into audit.raw); the listing
type words are in both, so the REO / short-sale readers downstream (presend_gate, offer_math.pilot_block_reason's flags) see them too.

    python -m engine.rentcast_supply --status [--json]      # budgets, today's pulls and any stop (counts and codes only)
    python -m engine.rentcast_supply --dry cincinnati       # what a dry pull returns now (no claim, no request, no write)
    python -m engine.rentcast_supply --clear-stop           # lift a recorded RentCast refusal once the key is fixed

Printed output and the log carry counts and reason codes only, never a street, a name, an e-mail, a phone or the key.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import json
import logging
import math
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
URL = "https://api.rentcast.io/v1/listings/sale"
KEY_ENV = "RENTCAST_API_KEY"
SUBCAP_PROVIDER = "rentcast_listings"     # this module's monthly sub-cap: free_lead_sourcing's ledger, usage table
SHARED_PROVIDER = "rentcast"              # the one counter shared with the hot replies (engine/ceo_research_tools.py, public_data_enricher)
SHARED_CAP_FALLBACK = 45                  # public_data_enricher.RENTCAST_CAP, should it ever be renamed (the smaller of it and the policy wins)
REQUEST_TYPES = "Single Family|Multi-Family"
TYPE_CODES = {"single family": "single_family", "multi family": "multi_family"}   # RentCast's type -> the Realtor.com words the refill reads
REQUEST_LIMIT = 500                       # the endpoint's maximum page; one page per market and day, never more (each page is a paid call)
HTTP_TIMEOUT = 30
LOCK_TIMEOUT = 20.0
UA = "acq-opendata-research/1.0 (listing research)"
STATE_FILE = "rentcast_supply.json"
LOCK_FILE = ".rentcast_supply.lock"
CACHE_PREFIX = "rentcast_sale:"           # + "<market key>:<Eastern date>" in free_lead_sourcing's ledger cache (never the key)
# The cache key holds the Eastern date, so this age limit never serves another day's answer: it only has to outlast the longest Eastern
# day (25 hours, the November clock change), or a pull at 00:05 would be gone before that day's last refill.
CACHE_MAX_AGE_DAYS = 26 / 24
STOP_HOURS = {401: 24, 402: 24, 403: 24, 429: 1}    # a refusal, honored by this process and recorded for later ones this long
RELIST_GAP_DAYS = 90                      # a relisting this soon after the last listing ended is the same listing period (a delist / relist)
MAX_PERIOD_DAYS = 730                     # ... and a "period" never reaches back further than this (an old sale's listing is another period)
CUT_FLOOR = 0.5                           # a "cut" to under half the first price is a record error, never a cut (free_lead_sourcing.price_cut)
ORIGINAL_BAND = (0.5, 1.5)                # the period's first price is the original list price only while the ask is inside this share of it
REFUSED_TYPES = {"foreclosure": "foreclosure", "short sale": "short_sale", "new construction": "new_construction"}
LISTING_TYPE_CODES = ("foreclosure", "short_sale", "new_construction", "other", "unknown")
# The Ohio point-of-sale-inspection suburbs (scripts/bom_price_drop_sniper.OH_POS_SUBURB_BLOCK, the operator's list): never a candidate,
# whatever the market dict or the policy says. A floor the policy's exclude_zips / exclude_cities can only add to.
OH_POS_CITIES = frozenset({"east cleveland", "cleveland heights", "shaker heights", "euclid", "garfield heights", "maple heights", "bedford",
                           "university heights", "south euclid"})
OH_POS_ZIPS = frozenset({"44112"})
# Institutional sellers and iBuyers by the agent / office name: free_lead_sourcing._INSTITUTIONAL_NAME (the Realtor.com screen's) is
# checked too when it is there; this copy keeps the screen whole if that private name ever moves.
_INSTITUTIONAL = re.compile(
    r"(?i)\b(?:opendoor|offerpad|redfin\s*now|zillow\s+offers|invitation\s+homes|american\s+homes\s+4\s+rent|tricon|"
    r"progress\s+residential|first\s*key\s+homes|firstkey|main\s+street\s+renewal|amherst\s+(?:holdings|residential)|vinebrook|"
    r"pretium|home\s+partners\s+of\s+america|roofstock|auction\.com|hubzu|xome|fannie\s*mae|homepath|freddie\s*mac|homesteps|"
    r"land\s*bank|hud)\b")
# The candidate's keys: exactly free_lead_sourcing._candidate's (tests/test_rentcast_supply.py compares the two).
CANDIDATE_KEYS = ("street", "city", "state", "zip", "county_fips", "county", "ask", "dom", "price_cut", "beds", "baths", "sqft", "year_built",
                  "units", "property_type", "photo_count", "agent_name", "agent_email", "agent_phone", "office", "broker", "raw", "listing_id", "url",
                  "property_id", "lat", "lon", "estimated_value", "original_list_price", "description", "distress", "market",
                  "market_label", "last_sale_price", "last_sale_date")
DROP_CODES = ("bad_row", "state", "excluded_zip", "excluded_city", "excluded_policy", "zip_outside", "type", "status", "listing_type",
              "price", "new_construction", "units", "no_street", "institutional", "fresh", "duplicate")

_LOCK = threading.Lock()                  # the process's own report and stop flag
_STOP: dict[str, Any] = {}                # {"code": "http_401"} once RentCast refused us in this process
_REPORT: dict[str, Any] = {}


class StateUnreadable(RuntimeError):
    """The day-mark file exists but cannot be read: no mark can be trusted, so nothing is claimed this call."""


# =============================================================================================================================
# small pure helpers
# =============================================================================================================================
def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(ET)
    return now if now.tzinfo else now.replace(tzinfo=ET)


def eastern_day(now: datetime | None) -> str:
    return _aware(now).astimezone(ET).date().isoformat()


def utc_month(now: datetime | None) -> str:
    return _aware(now).astimezone(timezone.utc).strftime("%Y-%m")


def _num(v: Any) -> float | None:
    """A finite number from a number or a numeric string ("1,250", "$900"); None otherwise (a bool is not a number)."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        try:
            f = float(str(v).replace(",", "").replace("$", "").strip())
        except ValueError:
            return None
    return f if math.isfinite(f) else None


def _pos(v: Any) -> float | None:
    n = _num(v)
    return n if n is not None and n > 0 else None


def _whole(v: Any) -> int | None:
    n = _num(v)
    return int(n) if n is not None and n == int(n) else None


def _plain(v: Any, *, positive: bool = False) -> int | float | None:
    """A record's number as the Realtor.com rows carry it: an int when whole, a float otherwise, None when missing (or not above 0)."""
    n = _num(v)
    if n is None or n < 0 or (positive and n == 0):
        return None
    return int(n) if n == int(n) else n


def _day(v: Any) -> date | None:
    """'2026-10-01T00:00:00.000Z' / '2026-10-01' -> a date; None for anything else."""
    m = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", str(v or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _zip5(v: Any) -> str:
    digits = re.sub(r"\D", "", str(v or ""))
    return digits[:5] if len(digits) >= 5 else ""


def _city_key(text: Any) -> str:
    """'Shaker Heights,' / 'SHAKER  HEIGHTS' -> 'shaker heights' (engine.quant_pricing._city_key's rule)."""
    return " ".join(re.sub(r"[^a-z ]", " ", str(text or "").lower()).split())


def _items(v: Any) -> list[Any]:
    if isinstance(v, (list, tuple, set, frozenset)):
        return list(v)
    return [v] if isinstance(v, str) and v.strip() else []


def _code(text: Any, default: str = "topup") -> str:
    """A caller's reason as a short code (it is written to the state file and the log)."""
    c = re.sub(r"[^a-z0-9_]+", "_", str(text or "").strip().lower()).strip("_")[:32]
    return c or default


def city_name(text: Any) -> str:
    """The city RentCast is asked for (its city parameter is case-sensitive): 'cleveland' / 'CLEVELAND' -> 'Cleveland',
    'st_louis' -> 'St Louis'; a name already written in mixed case is kept as it is."""
    t = " ".join(re.sub(r"[^A-Za-z .'-]", " ", str(text or "").replace("_", " ")).split())
    if not t:
        return ""
    return t.title() if (t.islower() or t.isupper()) else t


def _lt_key(v: Any) -> str | None:
    """A listing type for comparison: 'Short-Sale' -> 'short sale'; None when missing."""
    t = " ".join(re.sub(r"[-_]+", " ", str(v or "")).lower().split())
    return t or None


# =============================================================================================================================
# lazily imported neighbours (free_lead_sourcing imports this module from refill; importing it back at load would be circular)
# =============================================================================================================================
def _fls() -> Any:
    from engine import free_lead_sourcing as fls
    return fls


def _pde() -> Any:
    from engine import public_data_enricher as pde
    return pde


def _qp() -> Any:
    from engine import quant_pricing as qp
    return qp


def _hc() -> Any:
    from engine import human_copy as hc
    return hc


def _load_env() -> None:
    from core.config import load_dotenv
    load_dotenv()


def _api_key() -> str:
    """RENTCAST_API_KEY from the environment (core.config.load_dotenv() first when it is not there). Used only in the request header."""
    if not (os.environ.get(KEY_ENV) or "").strip():
        with contextlib.suppress(Exception):
            _load_env()
    return (os.environ.get(KEY_ENV) or "").strip()


def _http(method: str, url: str, **kw: Any) -> Any:
    """The one outbound request (tests replace it). A timeout is always set and redirects are never followed."""
    kw.setdefault("timeout", HTTP_TIMEOUT)
    kw["allow_redirects"] = False
    return requests.request(method, url, **kw)


# =============================================================================================================================
# the policy's numbers
# =============================================================================================================================
def limits(pol: dict[str, Any]) -> dict[str, Any]:
    """The active pilot policy's budget and screen numbers (engine.quant_pricing.pilot_knob reads each). Caps are rounded down and the
    reserve up, so a fractional number can only make the guard stricter; the shared cap is never above public_data_enricher's own 45."""
    qp = _qp()

    def knob(name: str) -> float:
        return float(qp.pilot_knob(name, pol))
    shared_hard = _num(getattr(_pde(), "RENTCAST_CAP", SHARED_CAP_FALLBACK)) or SHARED_CAP_FALLBACK
    listing = pol.get("listing") if isinstance(pol.get("listing"), dict) else {}
    cut_ok = listing.get("price_reduced_qualifies", True)
    return {"sub_cap": max(0, math.floor(knob("budgets.rentcast_listings_month"))),
            "calls": max(0, math.floor(min(knob("budgets.rentcast_calls_month"), shared_hard))),
            "reserve": max(0, math.ceil(knob("budgets.rentcast_hot_reply_reserve"))),
            "price_min": knob("listing.price.min"), "price_max": knob("listing.price.max"), "min_dom": knob("listing.min_dom"),
            "units_min": int(knob("listing.units.min")), "units_max": int(knob("listing.units.max")),
            "cut_qualifies": cut_ok if isinstance(cut_ok, bool) else True}


def _active_policy() -> dict[str, Any]:
    pol = _qp().pilot_policy()
    return pol if isinstance(pol, dict) else {}


# =============================================================================================================================
# the shared counter (read-only) and this module's state file
# =============================================================================================================================
def shared_used(now: datetime | None = None) -> int | None:
    """This UTC month's calls on the shared RentCast counter, read-only (the file is never created by a read). 0 when the file or its
    table is not there yet; None when it cannot be read (the caller then claims nothing: fail closed)."""
    path = Path(_pde().research_db_path())
    if not path.exists():
        return 0
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return None
    try:
        row = con.execute("SELECT calls FROM usage WHERE provider=? AND month=?", (SHARED_PROVIDER, utc_month(now))).fetchone()
    except sqlite3.OperationalError as exc:
        return 0 if "no such table" in str(exc).lower() else None
    except sqlite3.Error:
        return None
    finally:
        con.close()
    if not row:
        return 0
    n = _whole(row[0])
    return n if n is not None and n >= 0 else None


def _state_path() -> Path:
    return Path(_fls().state_dir()) / STATE_FILE


def _fresh_state() -> dict[str, Any]:
    return {"version": 1, "pulls": {}}


def _valid_state(doc: Any) -> bool:
    return (isinstance(doc, dict) and isinstance(doc.get("pulls", {}), dict) and all(isinstance(v, dict) for v in doc.get("pulls", {}).values())
            and (doc.get("stop") is None or isinstance(doc.get("stop"), dict)))


def read_state() -> dict[str, Any] | None:
    """The state file, read-only: a fresh state when it is missing, None when it cannot be read."""
    try:
        doc = json.loads(_state_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _fresh_state()
    except (OSError, ValueError):
        return None
    if not _valid_state(doc):
        return None
    doc.setdefault("pulls", {})
    return doc


def _state_for_update() -> dict[str, Any]:
    """The state file for a read-modify-write under the lock. A damaged file is set aside (kept as <name>.corrupt-<time>, never deleted)
    and StateUnreadable is raised: this call claims nothing, the next one starts from a fresh file."""
    path = _state_path()
    doc = read_state()
    if doc is not None:
        return doc
    with contextlib.suppress(OSError):
        os.replace(path, path.with_name(f"{path.name}.corrupt-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"))
    raise StateUnreadable("the rentcast_supply state file is unreadable")


def _write_state(doc: dict[str, Any]) -> None:
    """Temp file in the same folder (mode 600 from mkstemp), fsync, os.replace: a crash never leaves a half-written file."""
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=1, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _locked(timeout: float | None = None) -> Iterator[None]:
    """An exclusive flock on <state_dir>/.rentcast_supply.lock (two processes, or two threads with their own descriptors, wait for each
    other). TimeoutError when another holder keeps it longer than `timeout` (LOCK_TIMEOUT, read at call time)."""
    path = Path(_fls().state_dir()) / LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + (LOCK_TIMEOUT if timeout is None else timeout)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError("the rentcast_supply lock is busy") from None
                time.sleep(0.02)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _cache_key(market_key: str, day: str) -> str:
    return f"{CACHE_PREFIX}{market_key}:{day}"


def _cached_rows(market_key: str, day: str, now: datetime) -> list[Any] | None:
    """Today's answer from an earlier pull, as it was stored (free_lead_sourcing's ledger cache, read-only; screen_cached judges each
    entry before it leaves), else None. An unreadable cache, or a value that is no list, is a miss."""
    try:
        rows = _fls()._cached(_cache_key(market_key, day), now, max_age_days=CACHE_MAX_AGE_DAYS)
    except Exception:                                           # noqa: BLE001 - an unreadable cache is a miss
        return None
    return list(rows) if isinstance(rows, list) else None


def _pulled_today(state: dict[str, Any] | None, market_key: str, day: str) -> bool:
    rec = (state or {}).get("pulls", {}).get(market_key)
    return isinstance(rec, dict) and rec.get("day") == day


def _stop_active(stop: Any, now: datetime) -> bool:
    """A recorded refusal that has not run out yet (an unreadable end is honored until clear_stop lifts it)."""
    if not (isinstance(stop, dict) and stop.get("code")):
        return False
    try:
        until = datetime.fromisoformat(str(stop.get("until")))
    except ValueError:
        return True
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return _aware(now) < until


def _stop_code(now: datetime, state: dict[str, Any] | None) -> str | None:
    """This process's stop flag, else a stop recorded by an earlier process that has not run out yet."""
    with _LOCK:
        if _STOP.get("code"):
            return str(_STOP["code"])
    stop = (state or {}).get("stop")
    return str(stop["code"]) if _stop_active(stop, now) else None


def _record_stop(status: int, now: datetime) -> None:
    code = f"http_{status}"
    with _LOCK:
        _STOP["code"] = code
    at = _aware(now).astimezone(timezone.utc)
    with contextlib.suppress(Exception):                        # the module flag already stops this process
        with _locked():
            doc = read_state() or _fresh_state()
            doc["stop"] = {"code": code, "at": at.isoformat(), "until": (at + timedelta(hours=STOP_HOURS.get(status, 24))).isoformat()}
            _write_state(doc)


def _record_outcome(market_key: str, day: str, rep: dict[str, Any]) -> None:
    """The day's mark gets the request's outcome (best effort: the mark itself was written before the request)."""
    with contextlib.suppress(Exception):
        with _locked():
            doc = read_state()
            rec = (doc or {}).get("pulls", {}).get(market_key)
            if doc is None or not isinstance(rec, dict) or rec.get("day") != day:
                return
            rec.update(result=rep["reason"], http=rep.get("http_status"), rows=rep.get("rows", 0), kept=rep.get("kept", 0))
            _write_state(doc)


# =============================================================================================================================
# the market and the screen
# =============================================================================================================================
def normalize_market(market: Any, pol: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """The market dict free_lead_sourcing.policy()["markets"][key] gives (key, label, state, county, county_fips, zips, tier,
    exclude_zips, exclude_cities; a raw policy market with "fips" works too) -> the fields used here, the exclusions of the market
    dict, of the policy's own entry for that key and the Ohio floor joined. None for a market that names no key, state, ZIP or city."""
    if not isinstance(market, dict):
        return None
    key = re.sub(r"[^a-z0-9]+", "_", str(market.get("key") or market.get("label") or market.get("city") or "").strip().lower()).strip("_")
    state = str(market.get("state") or "").strip().upper()
    zips = list(dict.fromkeys(z for z in (_zip5(x) for x in _items(market.get("zips"))) if z))
    city = city_name(market.get("city") or market.get("label") or key)
    if not key or not re.fullmatch(r"[A-Z]{2}", state) or not zips or not city:
        return None
    fips = re.sub(r"\D", "", str(market.get("county_fips") or market.get("fips") or ""))
    county = re.sub(r"(?i)\s+county$", "", str(market.get("county") or "").strip())
    ex_zips = {z for z in (_zip5(x) for x in _items(market.get("exclude_zips"))) if z}
    ex_cities = {_city_key(c) for c in _items(market.get("exclude_cities")) if _city_key(c)}
    pm = ((pol or {}).get("markets") or {}).get(key) if isinstance((pol or {}).get("markets"), dict) else None
    if isinstance(pm, dict):
        ex_zips |= {z for z in (_zip5(x) for x in _items(pm.get("exclude_zips"))) if z}
        ex_cities |= {_city_key(c) for c in _items(pm.get("exclude_cities")) if _city_key(c)}
    if state == "OH":
        ex_zips |= OH_POS_ZIPS
        ex_cities |= OH_POS_CITIES
    return {"key": key, "label": str(market.get("label") or market.get("city") or key).strip(), "city": city, "state": state,
            "county": county, "county_fips": fips if len(fips) == 5 else "", "zips": zips, "exclude_zips": ex_zips,
            "exclude_cities": ex_cities}


def request_params(m: dict[str, Any], lim: dict[str, Any]) -> dict[str, Any]:
    """The one request's query (RentCast: a range is "min:max", several values are joined by "|")."""
    return {"city": m["city"], "state": m["state"], "status": "Active", "price": f"{int(lim['price_min'])}:{int(lim['price_max'])}",
            "propertyType": REQUEST_TYPES, "limit": REQUEST_LIMIT}


def _history(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The record's sale-listing history entries, oldest first: {"listed", "removed", "price", "type"} (a rental listing is skipped)."""
    hist = row.get("history")
    out = []
    for k, v in (hist.items() if isinstance(hist, dict) else ()):
        if not isinstance(v, dict):
            continue
        event = str(v.get("event") or "").strip().lower()
        if event and "sale" not in event:
            continue
        listed = _day(v.get("listedDate")) or _day(k)
        if listed is None:
            continue
        out.append({"listed": listed, "removed": _day(v.get("removedDate")), "price": _pos(v.get("price")),
                    "type": str(v.get("listingType") or "").strip()})
    out.sort(key=lambda e: e["listed"])
    return out


def current_period(row: dict[str, Any]) -> list[dict[str, Any]]:
    """The current listing period, oldest entry first: the listing that is live now (the history entry of its listedDate; the record's
    own fields when the history lags) and every earlier listing it continues (each relisted within RELIST_GAP_DAYS of the previous one's
    end, the whole chain inside MAX_PERIOD_DAYS). A listing with no recorded end is taken to have ended when it started, so an old entry
    with a missing removedDate never stretches the period."""
    entries = _history(row)
    listed_now = _day(row.get("listedDate"))
    current = {"listed": listed_now, "removed": None, "price": _pos(row.get("price")), "type": str(row.get("listingType") or "").strip()}
    if listed_now is not None:
        entries = [e for e in entries if e["listed"] <= listed_now]
        if not entries or entries[-1]["listed"] != listed_now:
            entries.append(current)
    if not entries:
        return []
    chain = [entries[-1]]
    for prev in reversed(entries[:-1]):
        nxt = chain[0]
        ended = prev["removed"] or prev["listed"]
        if (nxt["listed"] - ended).days > RELIST_GAP_DAYS or (chain[-1]["listed"] - prev["listed"]).days > MAX_PERIOD_DAYS:
            break
        chain.insert(0, prev)
    return chain


def price_history(row: dict[str, Any]) -> dict[str, Any]:
    """{"original": the current period's first price (None when the ask is outside ORIGINAL_BAND of it: then it is no original list price
    of this ask), "cut": a later event of the period, or today's ask, lower than that first price (a "cut" to under CUT_FLOOR of it is a
    record error, never a cut), "events": entries in the period, "types": their listing types}."""
    chain = current_period(row)
    ask = _pos(row.get("price"))
    prices = [e["price"] for e in chain if e["price"]]
    first = prices[0] if prices else None
    later = prices[1:] + ([ask] if ask else [])
    cut = bool(first) and any(first * CUT_FLOOR <= p < first for p in later)
    original = first if first and ask and ORIGINAL_BAND[0] <= ask / first <= ORIGINAL_BAND[1] else None
    return {"original": original, "cut": cut, "events": len(chain), "types": [e["type"] for e in chain]}


def _type_code(listing_type: Any) -> str | None:
    """A listing's own type that keeps it out (a LISTING_TYPE_CODES code: a missing type is "unknown"), else None: only "Standard"."""
    k = _lt_key(listing_type)
    if k is None:
        return "unknown"
    return None if k == "standard" else REFUSED_TYPES.get(k, "other")


def listing_type_problem(row: dict[str, Any], hist: dict[str, Any] | None = None) -> str | None:
    """Why the listing type keeps the row out (a LISTING_TYPE_CODES code), else None: only "Standard" passes, for the listing itself and
    for every entry of its current listing period (a lender's listing relisted as Standard is still the lender's)."""
    cur = _type_code(row.get("listingType"))
    if cur:
        return cur
    for t in (hist or price_history(row))["types"]:
        k = _lt_key(t)
        if k and k != "standard":
            return REFUSED_TYPES.get(k, "other")
    return None


def _ptype(row: dict[str, Any]) -> str | None:
    return TYPE_CODES.get(" ".join(re.sub(r"[-_]+", " ", str(row.get("propertyType") or "")).lower().split()))


def stated_units(row: dict[str, Any], ptype: str | None) -> int | None:
    """1 for a single family; a count the record states (no documented field: units / unitCount / numberOfUnits / features.unitCount are
    read in case one appears); else None (a Multi-Family with no count: the refill's 2-4-unit rule decides it)."""
    feats = row.get("features") if isinstance(row.get("features"), dict) else {}
    for v in (row.get("units"), row.get("unitCount"), row.get("numberOfUnits"), feats.get("unitCount")):
        n = _whole(v)
        if n is not None and n >= 1:
            return n
    return 1 if ptype == "single_family" else None


def _dom(row: dict[str, Any], now: datetime) -> int | None:
    n = _whole(row.get("daysOnMarket"))
    if n is not None and n >= 0:
        return n
    listed = _day(row.get("listedDate"))
    if listed is None:
        return None
    days = (_aware(now).astimezone(ET).date() - listed).days
    return days if days >= 0 else None


def _street(row: dict[str, Any]) -> str:
    s = _hc().street(str(row.get("addressLine1") or row.get("formattedAddress") or ""))
    return s if re.search(r"\d", s) and re.search(r"[A-Za-z]", s) else ""


def _institutional(*names: Any) -> bool:
    text = " ".join(str(n or "") for n in names)
    if not text.strip():
        return False
    if _INSTITUTIONAL.search(text):
        return True
    with contextlib.suppress(Exception):                        # free_lead_sourcing's own list, when it has one: only ever stricter
        rx = getattr(_fls(), "_INSTITUTIONAL_NAME", None)
        if rx is not None and rx.search(text):
            return True
    return False


def _contact(row: dict[str, Any], key: str) -> dict[str, Any]:
    v = row.get(key)
    return v if isinstance(v, dict) else {}


def screen_row(row: Any, m: dict[str, Any], lim: dict[str, Any], now: datetime, *, pol: dict[str, Any] | None = None) -> str | None:
    """Why a RentCast row is not a candidate for market `m` (a DROP_CODES code, "listing_type" for a refused type), else None."""
    if not isinstance(row, dict):
        return "bad_row"
    if str(row.get("state") or "").strip().upper() != m["state"]:
        return "state"
    z = _zip5(row.get("zipCode"))
    city = _city_key(row.get("city"))
    if z in m["exclude_zips"]:
        return "excluded_zip"
    if city and city in m["exclude_cities"]:
        return "excluded_city"
    if z not in m["zips"]:
        return "zip_outside"
    if pol:
        where = _qp().pilot_market_for(zip_code=z, city=row.get("city"), state=m["state"], policy=pol)
        if isinstance(where, dict) and where.get("excluded"):
            return "excluded_policy"
    ptype = _ptype(row)
    if ptype is None:
        return "type"
    status = str(row.get("status") or "").strip().lower()
    if status and status != "active":
        return "status"
    hist = price_history(row)
    if listing_type_problem(row, hist):
        return "listing_type"
    ask = _pos(row.get("price"))
    if ask is None or ask < lim["price_min"] or ask > lim["price_max"]:
        return "price"
    year = _whole(row.get("yearBuilt"))
    if _contact(row, "builder") or (year is not None and year >= _aware(now).astimezone(ET).year - 1):
        return "new_construction"
    units = stated_units(row, ptype)
    if units is not None and not lim["units_min"] <= units <= lim["units_max"]:
        return "units"
    if not _street(row):
        return "no_street"
    if _institutional(_contact(row, "listingAgent").get("name"), _contact(row, "listingOffice").get("name")):
        return "institutional"
    dom = _dom(row, now)
    if (dom is None or dom < lim["min_dom"]) and not (hist["cut"] and lim["cut_qualifies"]):
        return "fresh"
    return None


def _phone(v: Any) -> str:
    """'5135550142' -> '(513) 555-0142' (the sniper's agent_of format); '' for anything that is not ten digits."""
    digits = re.sub(r"\D", "", str(v or ""))[-10:]
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}" if len(digits) == 10 else ""


def _raw(row: dict[str, Any], ptype_words: str, dom: int | None, cut: bool) -> dict[str, Any]:
    """The listing evidence the sender's pre-send gate reads (build_deal_item copies details / tags / flags / description into
    audit.raw): a LIST of {"category", "text": [...]} and a DICT of flags, the shapes engine.presend_gate.reo_reasons reads. No photos."""
    lt = str(row.get("listingType") or "").strip()
    key = _lt_key(lt)
    status = str(row.get("status") or "").strip()
    text = [f"Special Listing Conditions: {lt or 'Unknown'}", f"Property Type: {ptype_words}"]
    if status:
        text.append(f"Status: {status}")
    if dom is not None:
        text.append(f"Days on Market: {dom}")
    mls = str(row.get("mlsNumber") or "").strip()
    return {"source": "rentcast", "listing_type": lt or None, "mls_number": mls or None,
            "details": [{"category": "Listing Information", "text": text}],
            "tags": ["price_reduced"] if cut else [],
            "flags": {"is_foreclosure": key == "foreclosure", "is_short_sale": key == "short sale",
                      "is_new_construction": key == "new construction", "is_price_reduced": bool(cut)},
            "description": {"text": None}}


def to_candidate(row: dict[str, Any], m: dict[str, Any], now: datetime) -> dict[str, Any]:
    """A screened RentCast row -> the candidate shape free_lead_sourcing._candidate gives (CANDIDATE_KEYS, in that order)."""
    agent, office = _contact(row, "listingAgent"), _contact(row, "listingOffice")
    ptype = _ptype(row)
    hist = price_history(row)
    dom = _dom(row, now)
    rid = str(row.get("id") or "").strip()
    mls = str(row.get("mlsNumber") or "").strip()
    office_name = str(office.get("name") or "").strip()
    return {
        "street": _street(row), "city": str(row.get("city") or "").strip(), "state": str(row.get("state") or "").strip().upper(),
        "zip": _zip5(row.get("zipCode")), "county_fips": m["county_fips"], "county": m["county"],
        "ask": _pos(row.get("price")), "dom": dom, "price_cut": bool(hist["cut"]),
        "beds": _plain(row.get("bedrooms")), "baths": _plain(row.get("bathrooms")), "sqft": _plain(row.get("squareFootage"), positive=True),
        "year_built": _plain(row.get("yearBuilt"), positive=True), "units": stated_units(row, ptype), "property_type": ptype, "photo_count": len(row.get("photos") or []) if isinstance(row.get("photos"), list) else 0,
        "agent_name": str(agent.get("name") or "").strip(), "agent_email": str(agent.get("email") or "").strip().lower(),
        "agent_phone": _phone(agent.get("phone")),
        "office": {"name": office_name, "email": str(office.get("email") or "").strip().lower()}, "broker": {"name": office_name},
        "raw": _raw(row, str(row.get("propertyType") or "").strip(), dom, bool(hist["cut"])),
        "listing_id": mls or rid, "url": None, "property_id": rid, "lat": _num(row.get("latitude")), "lon": _num(row.get("longitude")),
        "estimated_value": None, "original_list_price": hist["original"], "description": "", "distress": [],
        "market": m["key"], "market_label": m["label"], "last_sale_price": None, "last_sale_date": None,
    }


def _rank_key(c: dict[str, Any]) -> tuple[Any, ...]:
    """free_lead_sourcing's order: a price cut first, then the longest on the market, then the lower ask. Every part is read as one type
    (a number, a string), so an odd entry in today's cache can never make the sort raise."""
    return (not c.get("price_cut"), -(int(_num(c.get("dom")) or 0)), _num(c.get("ask")) or 0, str(c.get("street") or ""))


def map_rows(data: list[Any], m: dict[str, Any], lim: dict[str, Any], now: datetime, rep: dict[str, Any], *,
             pol: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Screen and map one answer; counts go into rep["dropped"] / rep["listing_type"] / rep["price_cuts"]."""
    from core.text import normalize_street
    out: dict[str, dict[str, Any]] = {}
    for row in data:
        try:
            why = screen_row(row, m, lim, now, pol=pol)
        except Exception:                                       # noqa: BLE001 - one odd record never stops the rest
            why = "bad_row"
        if why == "listing_type":
            code = listing_type_problem(row) or "other"
            rep["listing_type"][code] = rep["listing_type"].get(code, 0) + 1
        if why:
            rep["dropped"][why] = rep["dropped"].get(why, 0) + 1
            continue
        try:
            c = to_candidate(row, m, now)
        except Exception:                                       # noqa: BLE001
            rep["dropped"]["bad_row"] += 1
            continue
        key = normalize_street(c["street"]) + "|" + c["zip"]
        if key in out:
            rep["dropped"]["duplicate"] += 1
            continue
        out[key] = c
    rows = sorted(out.values(), key=_rank_key)
    rep["price_cuts"] = sum(1 for c in rows if c["price_cut"])
    return rows


def _dict_of(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def screen_cached(c: Any, m: dict[str, Any], lim: dict[str, Any], now: datetime, *, pol: dict[str, Any] | None = None) -> str | None:
    """Why a candidate today's cache holds may not leave now (a DROP_CODES code, "listing_type" for a refused type), else None:
    screen_row's checks held again on the candidate's own fields, with TODAY's market lists, policy and screen numbers. The row passed
    the screen when it was bought, but an exclusion or a screen number may have changed since (an operator's edit at noon), and an entry
    an older version of this module cached proves nothing: the Ohio floor, the policy's places and the type, price, new-build, unit,
    institutional and 45-days-or-a-cut rules hold for every row that leaves, cached or not."""
    if not isinstance(c, dict) or c.get("market") != m["key"]:
        return "bad_row"                                        # a broken entry, or another market's row under this market's key
    if str(c.get("state") or "").strip().upper() != m["state"]:
        return "state"
    z = _zip5(c.get("zip"))
    city = _city_key(c.get("city"))
    if z in m["exclude_zips"]:
        return "excluded_zip"
    if city and city in m["exclude_cities"]:
        return "excluded_city"
    if z not in m["zips"]:
        return "zip_outside"
    if pol:
        where = _qp().pilot_market_for(zip_code=z, city=c.get("city"), state=m["state"], policy=pol)
        if isinstance(where, dict) and where.get("excluded"):
            return "excluded_policy"
    if c.get("property_type") not in TYPE_CODES.values():
        return "type"
    raw = _dict_of(c.get("raw"))
    if _type_code(raw.get("listing_type")):                    # the listing's own type (the period's types were read when it was bought)
        return "listing_type"
    ask = _pos(c.get("ask"))
    if ask is None or ask < lim["price_min"] or ask > lim["price_max"]:
        return "price"
    year = _whole(c.get("year_built"))
    if _dict_of(raw.get("flags")).get("is_new_construction") or (year is not None and year >= _aware(now).astimezone(ET).year - 1):
        return "new_construction"
    units = _whole(c.get("units"))
    if units is not None and not lim["units_min"] <= units <= lim["units_max"]:
        return "units"
    street = c.get("street")
    if not (isinstance(street, str) and street.strip()):
        return "no_street"
    if _institutional(c.get("agent_name"), _dict_of(c.get("office")).get("name"), _dict_of(c.get("broker")).get("name")):
        return "institutional"
    dom = _whole(c.get("dom"))
    if (dom is None or dom < lim["min_dom"]) and not (c.get("price_cut") is True and lim["cut_qualifies"]):
        return "fresh"
    return None


def screen_cached_rows(cached: list[Any], m: dict[str, Any], lim: dict[str, Any], now: datetime, rep: dict[str, Any], *,
                       pol: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Today's cached answer screened again (screen_cached) and deduplicated, best first; drops counted as map_rows counts them."""
    from core.text import normalize_street
    out: dict[str, dict[str, Any]] = {}
    for c in cached:
        key = ""
        try:
            why = screen_cached(c, m, lim, now, pol=pol)
            if not why:
                key = normalize_street(c["street"]) + "|" + _zip5(c.get("zip"))
        except Exception:                                       # noqa: BLE001 - one odd entry never stops the rest
            why = "bad_row"
        if why == "listing_type":
            code = _type_code(_dict_of(c.get("raw")).get("listing_type")) or "other"
            rep["listing_type"][code] = rep["listing_type"].get(code, 0) + 1
        if why:
            rep["dropped"][why] = rep["dropped"].get(why, 0) + 1
            continue
        if key in out:
            rep["dropped"]["duplicate"] += 1
            continue
        out[key] = c
    rows = sorted(out.values(), key=_rank_key)
    rep["price_cuts"] = sum(1 for c in rows if c.get("price_cut"))
    return rows


# =============================================================================================================================
# the pull
# =============================================================================================================================
def _new_report(market: Any, dry: bool, reason: Any) -> dict[str, Any]:
    key = market.get("key") if isinstance(market, dict) else None
    return {"market": _code(key, "unknown") if key else None, "asked": _code(reason), "dry": bool(dry), "reason": "started",
            "claimed": False, "requested": False, "would_request": False, "http_status": None, "from_cache": False, "rows": 0, "kept": 0,
            "price_cuts": 0,
            "shared_used": None, "dropped": dict.fromkeys(DROP_CODES, 0), "listing_type": dict.fromkeys(LISTING_TYPE_CODES, 0),
            "elapsed_s": 0.0}


def _refuse(rep: dict[str, Any], code: str) -> list[dict[str, Any]]:
    rep["reason"] = code
    return []


def _spend_refusal(now: datetime, state: dict[str, Any] | None, lim: dict[str, Any], rep: dict[str, Any]) -> str | None:
    """Why no call may be claimed now, else None: RentCast's own refusal still holding (this process's flag or a recorded one), a shared
    counter that cannot be read, or the hot replies' reserve reached (rentcast_calls_month - rentcast_hot_reply_reserve calls used)."""
    stop = _stop_code(now, state)
    if stop:
        return f"stopped_{stop}"
    used = shared_used(now)
    if used is None:
        return "shared_usage_unreadable"
    rep["shared_used"] = used
    if used >= lim["calls"] - lim["reserve"]:
        return "hot_reply_reserve"
    return None


def _from_cache(m: dict[str, Any], day: str, now: datetime, lim: dict[str, Any], pol: dict[str, Any],
                rep: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Today's answer for market `m` when a pull cached one: its rows screened again with today's lists (screen_cached_rows), reason
    from_cache. No claim, no request and no write (a read of the ledger cache only). None when nothing is cached for today."""
    cached = _cached_rows(m["key"], day, now)
    if cached is None:
        return None
    rep.update(reason="from_cache", from_cache=True, rows=len(cached))
    return screen_cached_rows(cached, m, lim, now, rep, pol=pol)


def pull_market(market: dict[str, Any], *, now: datetime, dry: bool = False, reason: str = "topup") -> list[dict[str, Any]]:
    """One market's RentCast top-up: the candidates (free_lead_sourcing._candidate's shape), best first; [] on any refusal or error.
    Never raises. In order: the key and a budget above 0; then today's answer, when a pull of this market cached one today (returned
    to every call that day, live or dry, screened again with today's lists, with no claim, no request and no write: reason from_cache);
    then, all before the request, RentCast's own refusal, the hot replies' reserve on the shared counter, today's mark for this market
    (a dry run stops here), the cache, the mark, the refusal and the reserve once more under the lock, the sub-cap claim and the shared
    claim. last_report() says what happened (counts and reason codes only)."""
    started = time.monotonic()
    rep = _new_report(market, dry, reason)
    try:
        rows = _pull(market, now=_aware(now), dry=bool(dry), rep=rep)
    except Exception as exc:                                    # noqa: BLE001 - never raises; only the class name is kept (no text)
        rep["reason"] = "error_" + type(exc).__name__
        rows = []
    rep["kept"] = len(rows)
    rep["elapsed_s"] = round(time.monotonic() - started, 3)
    with _LOCK:
        _REPORT.clear()
        _REPORT.update(copy.deepcopy(rep))
    log.info("rentcast_supply market=%s reason=%s dry=%s claimed=%s http=%s rows=%s kept=%s", rep["market"], rep["reason"], rep["dry"],
             rep["claimed"], rep["http_status"], rep["rows"], rep["kept"])
    return rows


def _pull(market: Any, *, now: datetime, dry: bool, rep: dict[str, Any]) -> list[dict[str, Any]]:
    # 1. a key and a budget above 0 (no active policy = no budget: a paid source never runs on the shipped fallback numbers)
    key = _api_key()
    if not key:
        return _refuse(rep, "no_key")
    pol = _active_policy()
    if not pol:
        return _refuse(rep, "policy_off")
    m = normalize_market(market, pol)
    if m is None:
        return _refuse(rep, "bad_market")
    rep["market"] = m["key"]
    lim = limits(pol)
    if lim["sub_cap"] <= 0:
        return _refuse(rep, "budget_zero")
    day = eastern_day(now)
    # 2. today's answer, paid for already: every call today gets it back (a refill keeps only its room and the market's quota of a
    # pull, so the rest go to the next refill instead of being bought again tomorrow), before the spend guards because it spends nothing
    cached = _from_cache(m, day, now, lim, pol, rep)
    if cached is not None:
        return cached
    state = read_state()
    # 3. RentCast's own refusal, then 4. the hot replies' reserve on the shared counter (read-only)
    why = _spend_refusal(now, state, lim, rep)
    if why:
        return _refuse(rep, why)
    if dry:
        # 5 + 6: a dry run claims, asks and writes nothing (nothing is cached for today, or step 2 had returned it)
        if state is None:
            rep["reason"] = "state_unreadable"
        else:
            rep["reason"] = "already_pulled_today" if _pulled_today(state, m["key"], day) else "dry_run"
        # what a live call would do next: claim and ask (a read of the sub-cap's count, never a claim)
        rep["would_request"] = rep["reason"] == "dry_run" and _fls().used(SUBCAP_PROVIDER, now) < lim["sub_cap"]
        return []
    # 5, 7, 8 and the day's mark under one lock: a second process waits here, then finds the first one's answer or its mark
    try:
        with _locked():
            cached = _from_cache(m, day, now, lim, pol, rep)    # 2. again, first: a pull another process finished while this one
            if cached is not None:                              # waited. Paid for and returned before the state file is even read
                return cached                                   # (as at step 2, an unreadable one never costs today's answer)
            state = _state_for_update()
            if _pulled_today(state, m["key"], day):           # today's call went out and left nothing cached (it failed, is still in
                return _refuse(rep, "already_pulled_today")    # flight, or its rows could not be stored): never paid for twice
            why = _spend_refusal(now, state, lim, rep)          # again under the lock, right before the claims: a refusal another
            if why:                                             # process just recorded, or hot replies that just took their calls
                return _refuse(rep, why)
            if not _fls().claim(SUBCAP_PROVIDER, lim["sub_cap"], now):               # 7. this module's own monthly sub-cap
                return _refuse(rep, "subcap_spent")
            if not _pde().claim_rentcast(now):                                         # 8. the shared counter (the 45)
                return _refuse(rep, "shared_cap_spent")
            rep["claimed"] = True
            if "stop" in state and not _stop_active(state.get("stop"), now):
                state.pop("stop")                               # a refusal that has run out: the file keeps only what still holds
            state.setdefault("pulls", {})[m["key"]] = {"day": day, "at": now.astimezone(timezone.utc).isoformat(), "asked": rep["asked"],
                                                       "result": "claimed", "http": None, "rows": 0, "kept": 0}
            _write_state(state)                                 # a mark that cannot be written: the error stops the call before the request
    except TimeoutError:
        return _refuse(rep, "busy")
    except StateUnreadable:
        return _refuse(rep, "state_unreadable")
    rows = _request(key, m, lim, now, rep, pol)
    rep["kept"] = len(rows)
    if rep["reason"] == "ok":
        with contextlib.suppress(Exception):                    # the rows are returned even if the cache cannot be written
            _fls()._store(_cache_key(m["key"], day), rows, now)
    _record_outcome(m["key"], day, rep)
    return rows


def _request(key: str, m: dict[str, Any], lim: dict[str, Any], now: datetime, rep: dict[str, Any],
             pol: dict[str, Any]) -> list[dict[str, Any]]:
    rep["requested"] = True
    try:
        resp = _http("GET", URL, params=request_params(m, lim), timeout=HTTP_TIMEOUT,
                     headers={"X-Api-Key": key, "Accept": "application/json", "User-Agent": UA})
    except Exception as exc:                                    # noqa: BLE001 - its text may carry the request: only the class name
        return _refuse(rep, "request_error_" + type(exc).__name__)
    status = _whole(getattr(resp, "status_code", None)) or 0
    rep["http_status"] = status
    if status in STOP_HOURS:
        _record_stop(status, now)
        return _refuse(rep, f"stopped_http_{status}")
    if status != 200:
        return _refuse(rep, f"http_{status}")
    try:
        data = resp.json()
    except Exception:                                           # noqa: BLE001 - an unreadable body is no answer
        data = None
    if not isinstance(data, list):
        return _refuse(rep, "bad_body")
    rep["rows"] = len(data)
    rows = map_rows(data, m, lim, now, rep, pol=pol)
    rep["reason"] = "ok"
    return rows


# =============================================================================================================================
# reports, budgets, process state
# =============================================================================================================================
def last_report() -> dict[str, Any]:
    """The last pull_market call's report in this process (counts and reason codes only): market, asked (the caller's reason), dry,
    reason ("ok"; "from_cache": today's paid answer again, nothing claimed or asked; or why nothing came: no_key, policy_off,
    bad_market, budget_zero, stopped_http_<n>, shared_usage_unreadable, hot_reply_reserve, already_pulled_today (today's call left
    nothing cached), dry_run, state_unreadable, busy, subcap_spent, shared_cap_spent, request_error_<Exc>, http_<n>, bad_body,
    error_<Exc>), claimed, requested, would_request (a dry run: a live call would claim and ask now), http_status, from_cache, rows (the
    answer's records: RentCast's, or the cached entries), kept, price_cuts, shared_used, dropped {DROP_CODES: n}, listing_type
    {LISTING_TYPE_CODES: n}, elapsed_s. {} before the first call."""
    with _LOCK:
        return copy.deepcopy(_REPORT)


def budget_status(now: datetime | None = None) -> dict[str, Any]:
    """This month's RentCast budgets and today's pulls, read-only (counts and codes only; never the key):
    {"key_set", "policy_active", "listings": {"used", "cap"}, "shared": {"used", "cap", "reserve", "sourcing_limit", "room"},
     "pulled_today": [market keys], "stopped": code | None, "would_pull": the spend guards pass now (a market not yet pulled today)}."""
    n = _aware(now)
    out: dict[str, Any] = {"key_set": False, "policy_active": False, "listings": {"used": None, "cap": 0},
                           "shared": {"used": None, "cap": 0, "reserve": 0, "sourcing_limit": 0, "room": 0}, "pulled_today": [],
                           "stopped": None, "would_pull": False}
    try:
        out["key_set"] = bool(_api_key())
        pol = _active_policy()
        out["policy_active"] = bool(pol)
        lim = limits(pol) if pol else {"sub_cap": 0, "calls": 0, "reserve": 0}
        sub_used = _fls().used(SUBCAP_PROVIDER, n)
        out["listings"] = {"used": sub_used, "cap": lim["sub_cap"]}
        used = shared_used(n)
        limit = max(0, lim["calls"] - lim["reserve"])
        out["shared"] = {"used": used, "cap": lim["calls"], "reserve": lim["reserve"], "sourcing_limit": limit,
                         "room": max(0, limit - used) if used is not None else 0}
        state = read_state()
        day = eastern_day(n)
        out["pulled_today"] = sorted(k for k, v in (state or {}).get("pulls", {}).items() if isinstance(v, dict) and v.get("day") == day)
        out["stopped"] = _stop_code(n, state)
        out["would_pull"] = bool(out["key_set"] and pol and lim["sub_cap"] > sub_used and out["shared"]["room"] > 0
                                 and not out["stopped"] and state is not None)
    except Exception as exc:                                    # noqa: BLE001 - a status read never raises
        out["error"] = type(exc).__name__
    return out


def reset_run_state() -> None:
    """Forget this process's report and stop flag (tests; a recorded stop stays until it runs out or clear_stop())."""
    with _LOCK:
        _STOP.clear()
        _REPORT.clear()


def clear_stop() -> bool:
    """Lift a recorded RentCast refusal (the operator fixed the key or the plan) and this process's flag. True when one was recorded."""
    with _LOCK:
        _STOP.clear()
    with _locked():
        doc = read_state()
        if doc is None or not doc.get("stop"):
            return False
        doc.pop("stop", None)
        _write_state(doc)
    return True


# =============================================================================================================================
# CLI (counts and codes only)
# =============================================================================================================================
def _cli_market(name: str) -> dict[str, Any] | None:
    markets = _fls().policy().get("markets") or {}
    k = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return markets.get(k)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RentCast sale-listing top-up (one paid call per pilot market and Eastern day)")
    ap.add_argument("--status", action="store_true", help="budgets, today's pulls and any recorded refusal")
    ap.add_argument("--dry", metavar="MARKET", help="what a dry pull of MARKET returns now (no claim, no request, no write)")
    ap.add_argument("--clear-stop", action="store_true", help="lift a recorded RentCast refusal (after fixing the key or the plan)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.clear_stop:
        print(json.dumps({"cleared": clear_stop()}))
        return 0
    if a.dry:
        market = _cli_market(a.dry)
        if market is None:
            print(json.dumps({"error": "unknown_market"}))
            return 2
        rows = pull_market(market, now=datetime.now(ET), dry=True, reason="cli_dry")
        rep = last_report()
        print(json.dumps({**{k: rep.get(k) for k in ("market", "reason", "from_cache", "rows", "kept")}, "candidates": len(rows)}))
        return 0
    st = budget_status()
    if a.json:
        print(json.dumps(st, sort_keys=True))
    else:
        sh, li = st["shared"], st["listings"]
        print(f"key_set={st['key_set']} policy_active={st['policy_active']} stopped={st['stopped'] or '-'} would_pull={st['would_pull']}")
        print(f"listings sub-cap {li['used']}/{li['cap']}  shared {sh['used']}/{sh['cap']} (reserve {sh['reserve']}, room {sh['room']})")
        print(f"pulled today: {len(st['pulled_today'])} market(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
