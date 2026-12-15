"""Public-data enrichment for one house: geocode, parcel owner class, code / tax distress, flood, HUD rents and market velocity ($0).

`enrich(record)` returns the "public_data" block a queued deal carries (engine/free_lead_sourcing.py builds new items with it; the runner's
off-hours `enrich` hook fills it in on queued Hamilton / Franklin OH and Marion IN deals, and on deals in the pilot policy's other market
counties (config/pilot_policy.yaml `markets:`, Tier 2: Cuyahoga, Summit and Montgomery OH, Milwaukee WI, Wayne MI today), where only the
geocode, HUD rents and FRED velocity exist: no parcel layer is read there, so owner, distress and boosts stay empty and errors say
"unsupported_county" for "parcel" and "distress"):

  geo           US Census geocoder: the point (lat = y, lon = x) and the 15-digit block GEOID, read from whichever geographies key ends in
                "Census Blocks" (never a hard-coded vintage). county_fips is the 5-digit state + county code; tract and block are the
                6- and 4-digit parts of the GEOID.
  parcel        the county's own parcel record, reduced to facts: owner KIND (individual / entity / institutional / ibuyer / bank /
                land_bank / government / receiver / unknown), an entity's name (never an individual's), years held, absentee and
                out-of-state owner, class, last sale, delinquency / foreclosure / homestead / rental / flood flags, building facts, value,
                taxes. Hamilton OH: CAGIS Cadastral layer 0. Franklin OH: Auditor Parcel_Features layer 0. Marion IN: MapIndyProperty
                layer 10, plus the landlord registry (layer 27) for "rental".
  distress      code enforcement (Cincinnati Socrata cncm-znd6; Columbus BuildingZoning layer 23), the Indianapolis tax-sale layer and
                the City's abandoned / vacant list, the last 24 months (tax sales: the last 4 tax years).
  flood         the parcel's own flood flag; otherwise "unknown", never "clear" without evidence. FEMA's hazards.fema.gov disallows /arcgis
                and every query URL in its robots.txt, so it is never requested. The Esri Living Atlas copy (services.arcgis.com, whose
                robots.txt answers 403) is read only for a host the operator adds to LENIENT_403_OPT_IN, which ships empty.
  fmr           HUD Fair Market Rents: the ZIP's Small Area row when HUD publishes one, else the metro row.
  velocity      FRED (Realtor.com) county series: median days on market and the share of listings with a price cut, year over year, and
                the resale haircut they imply.
  block_reason  engine.offer_math.pilot_block_reason (institutional, bank / REO, land bank, government and receiver owners), else this
                module's owner-kind rule; parcels the operator lists in the git-ignored state/blocked_parcels.json ({"parcels": [...]}).
                While that list can't be read the policy blocks every parcel; the hook never turns that answer into a hold and reads
                the house again on its next run (errors["blocked_parcels"]).
  block_waived  present only on a queued deal the operator marked allow_reo_double_close: true (the boolean; the pre-send gate's per-item
                REO decision) whose ONLY block is the listing's own REO / short-sale wording: "allow_reo_double_close". block_reason
                still says what the screen found; the hook adds no hold for it. Any other block (auction, receivership, land bank
                covenants, an owner, a flag, the never-pursue list) holds as always.
  boosts        long_held (10+ years), absentee, out_of_state, tax_delinquent, code_violation_open, tax_sale, plus foreclosure,
                condemned, vacant and estate where the record says so.

ACCESS (operator ruling 2026-11-30, strict robots): `robots_ok(url)` reads a host's robots.txt once per process before its first request
and runs only on an HTTP 200 that allows the path (Crawl-delay honored). 401 / 403 / 5xx / no answer refuse. Five public-records hosts
that publish no robots.txt (LENIENT_404_HOSTS, named in the operator's 2026-12-02 brief) may run on a 404 / 410 only. Keyed APIs (HUD,
FRED, RentCast, Hunter, Serper, Apify) follow their API terms instead. A 401 / 403 / 429 on a data request stops that source for the run,
never retried around. Generic User-Agent, one request at a time per host, 20-second timeouts, one retry on a 5xx or a timeout, and a
deadline on every call: no public function raises for a network or parse problem; it returns None / [] and records a short error code.

PRIVACY: owner names are read only in memory, to classify the owner. The cache, the queue and every output carry the owner KIND and, for an
entity, its name. Mailing addresses become absentee / out-of-state booleans. Hook output is counts only.

CACHE: state/public_data_cache.db (git-ignored, mode 600; PUBLIC_DATA_CACHE_DB overrides). An answer lives 14 days (HUD 30, FRED 7,
RentCast 30), a "not found" 3 days, an error never.

RENTCAST: `enrich_hot_reply_avm(address, stage="hot_reply")` spends one call of the 45-a-month allowance shared with
engine/ceo_research_tools.py (state/research_usage.db, RESEARCH_USAGE_DB overrides), claimed before the request. enrich() and the hook
never call it.

    python -m engine.public_data_enricher --enrich --street "123 Example St" --city Cincinnati --state OH --zip 45202
    python -m engine.public_data_enricher --fmr 39061 --zip 45202
    python -m engine.public_data_enricher --hook          # the runner's `enrich` hook, now
"""
from __future__ import annotations

import argparse
import contextlib
import contextvars
import csv
import fcntl
import functools
import io
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
GENERIC_UA = "acq-opendata-research/1.0 (public records research)"
ROBOTS_AGENT = "acq-opendata-research"                # the product token matched against robots.txt groups

# -- endpoints (verified live 2026-12-02; field lists below are explicit, never "*") ------------------------------------------------------
CENSUS_ONELINE = "https://geocoding.geo.census.gov/geocoder/geographies/onelineaddress"
CENSUS_BATCH = "https://geocoding.geo.census.gov/geocoder/geographies/addressbatch"
CAGIS_PARCELS = "https://cagisonline.hamilton-co.org/arcgis/rest/services/HCE/Cadastral/MapServer/0/query"
FRANKLIN_PARCELS = "https://gis.franklincountyohio.gov/hosting/rest/services/ParcelFeatures/Parcel_Features/MapServer/0/query"
INDY_BASE = "https://gis.indy.gov/server/rest/services"
INDY_PARCELS = f"{INDY_BASE}/MapIndy/MapIndyProperty/MapServer/10/query"
INDY_VACANT = f"{INDY_BASE}/MapIndy/MapIndyProperty/MapServer/16/query"
INDY_LANDLORDS = f"{INDY_BASE}/MapIndy/MapIndyProperty/MapServer/27/query"
INDY_TAXSALE = f"{INDY_BASE}/TaxSaleViewer/TaxSaleParcels_BuildingBlocks/MapServer/0/query"
CINCY_CODE = "https://data.cincinnati-oh.gov/resource/cncm-znd6.json"
COLUMBUS_CODE = "https://maps2.columbus.gov/arcgis/rest/services/Schemas/BuildingZoning/MapServer/23/query"
LIVING_ATLAS_FLOOD = ("https://services.arcgis.com/P3ePLMYs2RVChkJx/arcgis/rest/services/USA_Flood_Hazard_Reduced_Set_gdb/FeatureServer/0/"
                      "query")
HUD_FMR = "https://www.huduser.gov/hudapi/public/fmr/data/{entity}"
FRED_OBS = "https://api.stlouisfed.org/fred/series/observations"
RENTCAST_VALUE = "https://api.rentcast.io/v1/avm/value"

# -- source names (the keys of public_data["errors"] and every row's "source") ---------------------------------------------------------
SRC_CENSUS = "census_geocoder"
SRC_CAGIS = "hamilton_cagis"
SRC_FRANKLIN = "franklin_auditor"
SRC_INDY = "indy_parcels"
SRC_INDY_LANDLORD = "indy_landlords"
SRC_INDY_TAX = "indy_taxsale"
SRC_INDY_VACANT = "indy_vacant"
SRC_CINCY = "cincinnati_code"
SRC_COLUMBUS = "columbus_code"
SRC_FLOOD = "living_atlas_flood"
SRC_HUD = "hud_fmr"
SRC_FRED = "fred"
SRC_RENTCAST = "rentcast"

# -- the robots policy ---------------------------------------------------------------------------------------------------------------------
LENIENT_404_HOSTS: frozenset[str] = frozenset({"geocoding.geo.census.gov", "cagisonline.hamilton-co.org", "gis.franklincountyohio.gov",
                                               "maps2.columbus.gov", "gis.indy.gov"})
API_HOSTS: frozenset[str] = frozenset({"www.huduser.gov", "api.stlouisfed.org", "api.rentcast.io", "api.hunter.io", "google.serper.dev",
                                       "api.apify.com"})
REFUSED_HOSTS: frozenset[str] = frozenset({"hazards.fema.gov"})          # robots.txt: Disallow /arcgis and /*?*; never automated
LIVING_ATLAS_HOST = "services.arcgis.com"
LENIENT_403_OPT_IN: frozenset[str] = frozenset()                        # an operator opt-in only; it ships empty

# -- pacing, time limits, cache lifetimes --------------------------------------------------------------------------------------------------
TIMEOUT = 20.0                       # seconds per request
BATCH_TIMEOUT = 300.0                # the Census batch upload (up to 10,000 rows)
RETRY_WAIT = 2.0                     # before the one retry on a 5xx or a timeout
MIN_INTERVAL = 1.0                   # seconds between two requests to one host (Crawl-delay and API limits raise it)
HOST_INTERVAL = {"api.stlouisfed.org": 2.0, "www.huduser.gov": 1.0, "api.rentcast.io": 0.5}
ROBOTS_RETRY_SECONDS = 300.0         # an unreachable robots.txt refuses the host for 5 minutes, then it is read again
ROBOTS_MIN_SECONDS = 2.0             # a robots.txt read needs this much of the caller's time: the read, the host's interval, the request
ROBOTS_MAX_CHARS = 1 << 19
CALL_SECONDS = 45.0                  # a direct call's own deadline
BATCH_CALL_SECONDS = 900.0
STEP_SECONDS = {"geo": 25.0, "parcel": 45.0, "distress": 45.0, "flood": 20.0, "fmr": 25.0, "velocity": 30.0}
MIN_STEP_SECONDS = 1.0
JOIN_GRACE = 1.0
TTL_DAYS = 14.0
NOT_FOUND_DAYS = 3.0
SOURCE_TTL_DAYS = {SRC_HUD: 30.0, SRC_FRED: 7.0, SRC_RENTCAST: 30.0}
DISTRESS_DAYS = 730                  # code cases opened in the last 24 months
TAX_SALE_YEARS = 4                   # tax-sale records for the last 4 tax years
MAX_DISTRESS = 25
BATCH_MAX = 10000                    # Census: "an upper limit of 10,000 records per batch file"
RENTCAST_CAP = 45                    # calls per UTC calendar month, shared with engine/ceo_research_tools.py
LONG_HELD_YEARS = 10.0

# -- the runner hook -----------------------------------------------------------------------------------------------------------------------
HOOK_BUDGET_SECONDS = 20 * 60
HOOK_MAX_ITEMS = 40
HOOK_WRITE_EVERY = 10
HOOK_MIN_LEFT = 20.0
ENRICH_SECONDS = 60.0
REFRESH_DAYS = 14                    # a house is enriched again only when its public_data is missing or older than this

# -- seams (tests replace these; production never does) ------------------------------------------------------------------------------------
SLEEP: Callable[[float], None] = time.sleep
CLOCK: Callable[[], float] = time.monotonic
WALL: Callable[[], float] = time.time
TODAY: Callable[[], date] = date.today


def _requests_transport(method: str, url: str, **kw: Any) -> Any:
    return requests.request(method, url, **kw)


TRANSPORT: Callable[..., Any] = _requests_transport


# ======================================================================================================================================
# paths
# ======================================================================================================================================
def state_dir() -> Path:
    """The git-ignored state folder (PUBLIC_DATA_STATE_DIR overrides it for tests)."""
    return Path(os.environ.get("PUBLIC_DATA_STATE_DIR") or ROOT / "state")


def cache_path() -> Path:
    return Path(os.environ.get("PUBLIC_DATA_CACHE_DB") or state_dir() / "public_data_cache.db")


def research_db_path() -> Path:
    """The monthly call ledger shared with engine/ceo_research_tools.py (same table, same file)."""
    return Path(os.environ.get("RESEARCH_USAGE_DB") or ROOT / "state" / "research_usage.db")


def blocked_parcels_path() -> Path:
    """The operator's never-pursue list: env PILOT_BLOCKED_PARCELS when set (the override engine/offer_math.pilot_block_reason reads too, so
    the hook's unreadable-list check and the policy's block always look at the same file), else blocked_parcels.json in the state folder."""
    env = os.environ.get("PILOT_BLOCKED_PARCELS", "").strip()
    return Path(env) if env else state_dir() / "blocked_parcels.json"


def _private_file(path: Path) -> None:
    """Create `path` empty with mode 600 if it is missing (so a new SQLite file is never readable by others, not even for a moment)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with contextlib.suppress(FileExistsError):
            os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    with contextlib.suppress(OSError):
        if path.stat().st_mode & 0o777 != 0o600:
            os.chmod(path, 0o600)


# ======================================================================================================================================
# errors, deadlines and the per-call run context
# ======================================================================================================================================
class SourceError(Exception):
    """A source could not answer (network, HTTP status, robots, parse, deadline). `code` is the short code recorded in errors."""

    def __init__(self, source: str, code: str):
        super().__init__(f"{source}: {code}")
        self.source = source
        self.code = code


class _NotFound(Exception):
    """The source answered, and the answer is "no such record" (cached for NOT_FOUND_DAYS)."""

    def __init__(self, code: str = "not_found"):
        super().__init__(code)
        self.code = code


@dataclass
class _Run:
    deadline: float
    errors: dict[str, str]


_RUN: contextvars.ContextVar[_Run | None] = contextvars.ContextVar("public_data_run", default=None)
LAST_ERRORS: dict[str, str] = {}                 # the error codes of the last direct call (enrich() returns its own)
_STOPPED: dict[str, str] = {}                    # source -> why it is stopped for this run (401 / 403 / 429 / robots)
_NEXT_SLOT: dict[str, float] = {}                # host -> the earliest CLOCK() for its next request
_LOCK = threading.Lock()


def reset_run(*, robots: bool = False) -> None:
    """Forget stopped sources and pacing (a new run). `robots=True` also forgets every robots.txt verdict."""
    with _LOCK:
        _STOPPED.clear()
        _NEXT_SLOT.clear()
        if robots:
            _ROBOTS.clear()
    LAST_ERRORS.clear()


def last_errors() -> dict[str, str]:
    return dict(LAST_ERRORS)


def _note(source: str, code: str) -> None:
    run = _RUN.get()
    (run.errors if run is not None else LAST_ERRORS)[source] = code


def _remaining() -> float:
    run = _RUN.get()
    return (run.deadline if run is not None else CLOCK() + CALL_SECONDS) - CLOCK()


@contextlib.contextmanager
def _scope(seconds: float):
    """A call's deadline: nested inside enrich() it only tightens the step's deadline and keeps its error dict; a direct call gets its own."""
    cur = _RUN.get()
    if cur is None:
        LAST_ERRORS.clear()
        run = _Run(CLOCK() + seconds, LAST_ERRORS)
    else:
        run = _Run(min(cur.deadline, CLOCK() + seconds), cur.errors)
    token = _RUN.set(run)
    try:
        yield run
    finally:
        _RUN.reset(token)


def _code_for(exc: BaseException) -> str:
    if isinstance(exc, (ValueError, KeyError, TypeError, IndexError, AttributeError)):
        return "parse"
    if isinstance(exc, sqlite3.Error):
        return "cache"
    if isinstance(exc, requests.RequestException):
        return "network"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "error"


def _guarded(source: str, default: Any, fn: Callable[[], Any], *, seconds: float = CALL_SECONDS) -> Any:
    """Run `fn` inside a deadline; any failure becomes an error code and `default` (a callable default builds a fresh value)."""
    with _scope(seconds) as run:
        try:
            return fn()
        except SourceError as exc:
            run.errors[exc.source] = exc.code
        except _NotFound as exc:
            run.errors[source] = exc.code
        except Exception as exc:                                   # noqa: BLE001 - a public function never raises for data problems
            run.errors[source] = _code_for(exc)
    return default() if callable(default) else default


# ======================================================================================================================================
# robots.txt (RFC 9309)
# ======================================================================================================================================
@functools.lru_cache(maxsize=512)
def _robots_regex(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    return re.compile("".join(".*" if ch == "*" else re.escape(ch) for ch in body) + ("$" if anchored else ""), re.DOTALL)


@dataclass(frozen=True)
class RobotsRules:
    """The rules of the groups that apply to us. Longest match wins; on a tie Allow wins; no match = allowed."""
    rules: tuple[tuple[bool, str], ...] = ()
    crawl_delay: float | None = None

    def allows(self, path: str) -> bool:
        best: tuple[int, bool] | None = None
        for allow, pattern in self.rules:
            if _robots_regex(pattern).match(path):
                size = len(pattern)
                if best is None or size > best[0] or (size == best[0] and allow and not best[1]):
                    best = (size, allow)
        return True if best is None else best[1]


def parse_robots(text: str, agent: str = ROBOTS_AGENT) -> RobotsRules:
    """The groups naming our product token apply, else the '*' groups (RFC 9309). `*` and `$` patterns are supported; an empty Disallow
    is no rule. Crawl-delay (not in the RFC, honored anyway) is the largest found in the chosen groups."""
    groups: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    after_agent = False
    for raw in str(text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if cur is None or not after_agent:
                cur = {"agents": [], "rules": [], "delay": None}
                groups.append(cur)
            cur["agents"].append(value.lower())
            after_agent = True
            continue
        after_agent = False
        if cur is None:
            continue
        if key in ("allow", "disallow") and value:
            cur["rules"].append((key == "allow", value))
        elif key == "crawl-delay":
            with contextlib.suppress(ValueError):
                cur["delay"] = max(0.0, float(value))
    token = agent.lower()
    mine = [g for g in groups if any(a not in ("", "*") and (a == token or (len(a) >= 3 and a in token)) for a in g["agents"])]
    chosen = mine or [g for g in groups if "*" in g["agents"]]
    delays = [g["delay"] for g in chosen if g["delay"] is not None]
    return RobotsRules(tuple(r for g in chosen for r in g["rules"]), max(delays) if delays else None)


@dataclass(frozen=True)
class _Verdict:
    ok: bool
    note: str
    rules: RobotsRules
    expires: float
    no_time: bool = False            # not read: the caller's deadline left no time (a timeout for that source, never remembered)


_ROBOTS: dict[str, _Verdict] = {}


def _refused_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in REFUSED_HOSTS)


class _NoTime(Exception):
    """No time left in the caller's deadline to read robots.txt (a refusal that is never remembered)."""


def _fetch_robots(scheme: str, host: str) -> tuple[int | None, str]:
    url = f"{scheme}://{host}/robots.txt"
    try:
        _pace(host, "robots")
    except SourceError:
        raise _NoTime() from None
    try:
        resp = TRANSPORT("GET", url, headers={"User-Agent": GENERIC_UA}, timeout=max(1.0, min(TIMEOUT, _remaining())))
        status = int(getattr(resp, "status_code", 0) or 0)
        return status, (str(getattr(resp, "text", "") or "")[:ROBOTS_MAX_CHARS] if status == 200 else "")
    except Exception:                                              # noqa: BLE001 - no answer = refuse (fail closed)
        return None, ""


def _robots_verdict(scheme: str, host: str) -> _Verdict:
    with _LOCK:
        cached = _ROBOTS.get(host)
    if cached is not None and CLOCK() < cached.expires:
        return cached
    no_time = _Verdict(False, "no time left to read robots.txt", RobotsRules(), 0.0, no_time=True)          # never remembered
    if _remaining() < ROBOTS_MIN_SECONDS:
        return no_time
    try:
        status, text = _fetch_robots(scheme, host)
    except _NoTime:
        return no_time
    if status == 200:
        verdict = _Verdict(True, "robots.txt read (HTTP 200)", parse_robots(text), math.inf)
    elif status in (404, 410) and host in LENIENT_404_HOSTS:
        verdict = _Verdict(True, f"no robots.txt (HTTP {status}) on an allowlisted public-records host", RobotsRules(), math.inf)
    elif status == 403 and host in LENIENT_403_OPT_IN:
        verdict = _Verdict(True, "robots.txt answers 403 on a host the operator opted in", RobotsRules(), math.inf)
    elif status is None:
        verdict = _Verdict(False, "robots.txt unreachable; failing closed", RobotsRules(), CLOCK() + ROBOTS_RETRY_SECONDS)
    else:
        verdict = _Verdict(False, f"robots.txt answered HTTP {status}; failing closed", RobotsRules(), math.inf)
    with _LOCK:
        _ROBOTS[host] = verdict
    return verdict


def _robots_decision(url: str) -> tuple[bool, str, bool]:
    """(allowed, why, out_of_time) for one URL, path and query both matched against the rules. out_of_time means robots.txt was not
    read because the caller's deadline left no time for it: the source timed out, nothing refused it, and nothing is remembered."""
    try:
        parts = urlsplit(str(url))
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return False, "unreadable URL", False
    if parts.scheme not in ("http", "https") or not host:
        return False, "not a web address", False
    if _refused_host(host):
        return False, f"{host}: robots.txt disallows its data paths; never automated", False
    if host in API_HOSTS:
        return True, "keyed API: its API terms govern (robots.txt not consulted)", False
    if (parts.path or "/") == "/robots.txt":
        return True, "robots.txt itself", False
    verdict = _robots_verdict(parts.scheme, host)
    if not verdict.ok:
        return False, verdict.note, verdict.no_time
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if not verdict.rules.allows(target):
        return False, f"robots.txt disallows {parts.path or '/'}", False
    return True, verdict.note, False


def robots_ok(url: str) -> tuple[bool, str]:
    """(allowed, why) for one URL under the strict policy (see the module docstring). Reads the host's robots.txt at most once per process.
    The rules are matched against the path and its query string, so pass the URL as it will be requested."""
    ok, why, _out_of_time = _robots_decision(url)
    return ok, why


def _with_query(url: str, params: dict[str, Any] | None) -> str:
    """The URL exactly as requests sends it (robots.txt rules match the path and the query, e.g. FEMA's "Disallow: /*?*")."""
    if not params:
        return url
    prepared = requests.models.PreparedRequest()
    prepared.prepare_url(url, params)
    return str(prepared.url)


def host_interval(host: str) -> float:
    """Seconds between two requests to `host`: at least MIN_INTERVAL, the API's own limit, and the robots.txt Crawl-delay."""
    h = host.lower()
    with _LOCK:
        verdict = _ROBOTS.get(h)
    delay = verdict.rules.crawl_delay if verdict is not None and verdict.rules.crawl_delay else 0.0
    return max(MIN_INTERVAL, HOST_INTERVAL.get(h, 0.0), delay)


# ======================================================================================================================================
# HTTP: pacing, one retry, stop-the-source, deadlines
# ======================================================================================================================================
def _pace(host: str, source: str) -> None:
    interval = host_interval(host)
    with _LOCK:
        now = CLOCK()
        slot = max(now, _NEXT_SLOT.get(host, 0.0))
        _NEXT_SLOT[host] = slot + interval
    wait = slot - now
    if wait > 0:
        if wait > _remaining() - 0.5:
            raise SourceError(source, "timeout")                   # the source's own time limit ends before its turn at this host
        SLEEP(wait)


def _fetch(source: str, method: str, url: str, *, params: dict[str, Any] | None = None, data: Any = None, files: Any = None,
           headers: dict[str, str] | None = None, timeout: float = TIMEOUT) -> Any:
    """One request under the access policy. Returns the response (2xx) or raises SourceError with a short code: "robots" (refused),
    "timeout" (the server, or this source's own time limit, ran out), "stopped", "http_<status>", "http_5xx" or "network"."""
    if _STOPPED.get(source):
        raise SourceError(source, "stopped")
    host = (urlsplit(url).hostname or "").lower()
    ok, _why, out_of_time = _robots_decision(url if host in API_HOSTS else _with_query(url, params))
    if not ok:                                                     # the verdict is remembered per host, so a refusal costs nothing next time
        raise SourceError(source, "timeout" if out_of_time else "robots")
    hdrs = {"User-Agent": GENERIC_UA, **(headers or {})}
    code = "error"
    for attempt in (0, 1):
        _pace(host, source)
        left = _remaining()
        if left < 1.0:
            raise SourceError(source, "timeout")
        try:
            resp = TRANSPORT(method, url, params=params, data=data, files=files, headers=hdrs, timeout=min(timeout, left))
        except requests.Timeout:
            code = "timeout"
        except requests.ConnectionError:
            code = "network"
        except requests.RequestException:
            raise SourceError(source, "network") from None
        else:
            status = int(getattr(resp, "status_code", 0) or 0)
            if 200 <= status < 300:
                return resp
            if status in (401, 403, 429):
                _STOPPED[source] = f"http_{status}"
                raise SourceError(source, f"http_{status}")
            if status < 500:
                raise SourceError(source, f"http_{status}")
            code = "http_5xx"
        if attempt == 0 and _remaining() > RETRY_WAIT + 1.0:
            SLEEP(RETRY_WAIT)
            continue
        break
    raise SourceError(source, code)


def _json(resp: Any, source: str) -> Any:
    try:
        return resp.json()
    except ValueError:
        raise SourceError(source, "parse") from None


def _arcgis(source: str, url: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """An ArcGIS REST query (GET, f=json, no geometry) -> attribute dicts. An ArcGIS error body is an error code, not data."""
    resp = _fetch(source, "GET", url, params={"returnGeometry": "false", "f": "json", **params})
    data = _json(resp, source)
    if not isinstance(data, dict):
        raise SourceError(source, "parse")
    err = data.get("error")
    if err:
        if isinstance(err, dict) and err.get("code") in (401, 403, 498, 499):
            _STOPPED[source] = "auth"
            raise SourceError(source, "auth")
        raise SourceError(source, "arcgis_error")
    return [f.get("attributes") or {} for f in data.get("features") or [] if isinstance(f, dict)]


def _socrata(source: str, url: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    data = _json(_fetch(source, "GET", url, params=params), source)
    if not isinstance(data, list):
        raise SourceError(source, "parse")
    return [r for r in data if isinstance(r, dict)]


def _sq(text: Any) -> str:
    """A SQL string literal (single quotes doubled)."""
    return "'" + str(text).replace("'", "''") + "'"


def _has_point(lat: Any, lon: Any) -> bool:
    return isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and not isinstance(lat, bool) and not isinstance(lon, bool)


def _envelope(lat: float, lon: float, dlat: float = 0.0015, dlon: float = 0.002) -> dict[str, str]:
    """About 170 m around the point (the geocoder interpolates on the street centre line, not the parcel)."""
    return {"geometry": f"{lon - dlon:.6f},{lat - dlat:.6f},{lon + dlon:.6f},{lat + dlat:.6f}", "geometryType": "esriGeometryEnvelope",
            "inSR": "4326", "spatialRel": "esriSpatialRelIntersects"}


def _near(lat: float, lon: float, feet: int = 50) -> dict[str, str]:
    """Parcels within `feet` of the point (a centre-line point usually sits in the right-of-way, outside every parcel)."""
    return {"geometry": f"{lon:.6f},{lat:.6f}", "geometryType": "esriGeometryPoint", "inSR": "4326", "spatialRel": "esriSpatialRelIntersects",
            "distance": str(feet), "units": "esriSRUnit_Foot"}


# ======================================================================================================================================
# cache
# ======================================================================================================================================
@dataclass(frozen=True)
class CacheHit:
    found: bool
    value: Any
    code: str | None


def _db() -> sqlite3.Connection:
    path = cache_path()
    _private_file(path)
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    con.execute("PRAGMA busy_timeout=30000")                    # v5.8: shared across processes
    with contextlib.suppress(sqlite3.Error):
        if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS cache (source TEXT NOT NULL, key TEXT NOT NULL, fetched_at REAL NOT NULL, found INTEGER NOT NULL, "
                "code TEXT, payload TEXT, PRIMARY KEY (source, key))")
    return con


def cache_ttl_days(source: str, found: bool) -> float:
    return SOURCE_TTL_DAYS.get(source, TTL_DAYS) if found else NOT_FOUND_DAYS


def cache_get(source: str, key: str, *, now_ts: float | None = None) -> CacheHit | None:
    """A live cache entry, or None (missing, expired or unreadable)."""
    try:
        con = _db()
        try:
            row = con.execute("SELECT fetched_at, found, code, payload FROM cache WHERE source=? AND key=?", (source, key)).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return None
    if not row:
        return None
    fetched_at, found, code, payload = row
    if (WALL() if now_ts is None else now_ts) - float(fetched_at) > cache_ttl_days(source, bool(found)) * 86400:
        return None
    try:
        value = json.loads(payload) if payload is not None else None
    except ValueError:
        return None
    return CacheHit(bool(found), value, code)


def cache_put(source: str, key: str, value: Any = None, *, found: bool = True, code: str | None = None, at: float | None = None) -> None:
    """Store an answer (found) or a "no such record" (found=False, with its code). Errors are never stored. Never raises."""
    try:
        con = _db()
        try:
            con.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?,?,?,?)",
                        (source, key, WALL() if at is None else at, 1 if found else 0, code, json.dumps(value) if found else None))
        finally:
            con.close()
    except (sqlite3.Error, OSError, TypeError, ValueError):
        pass


def _addr_key(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", " ", str(text or "").upper()).strip()


# ======================================================================================================================================
# addresses
# ======================================================================================================================================
SUFFIXES = {"STREET": "ST", "ST": "ST", "STR": "ST", "AVENUE": "AVE", "AVE": "AVE", "AV": "AVE", "ROAD": "RD", "RD": "RD", "DRIVE": "DR",
            "DR": "DR", "LANE": "LN", "LN": "LN", "COURT": "CT", "CT": "CT", "PLACE": "PL", "PL": "PL", "BOULEVARD": "BLVD", "BLVD": "BLVD",
            "BV": "BLVD", "CIRCLE": "CIR", "CIR": "CIR", "TERRACE": "TER", "TER": "TER", "TERR": "TER", "PARKWAY": "PKWY", "PKWY": "PKWY",
            "PKY": "PKWY", "HIGHWAY": "HWY", "HWY": "HWY", "WAY": "WAY", "WY": "WAY", "TRAIL": "TRL", "TRL": "TRL", "PIKE": "PIKE",
            "ALLEY": "ALY", "ALY": "ALY", "SQUARE": "SQ", "SQ": "SQ", "CROSSING": "XING", "XING": "XING", "HEIGHTS": "HTS", "HTS": "HTS",
            "POINT": "PT", "PT": "PT", "RIDGE": "RDG", "RDG": "RDG", "GROVE": "GRV", "GRV": "GRV", "COVE": "CV", "CV": "CV", "LOOP": "LOOP",
            "CRESCENT": "CRES", "CRES": "CRES", "PLAZA": "PLZ", "PLZ": "PLZ", "ROW": "ROW", "RUN": "RUN", "PATH": "PATH"}
DIRECTIONS = {"N": "N", "S": "S", "E": "E", "W": "W", "NE": "NE", "NW": "NW", "SE": "SE", "SW": "SW", "NORTH": "N", "SOUTH": "S",
              "EAST": "E", "WEST": "W", "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW"}
UNIT_WORDS = {"APT", "APARTMENT", "UNIT", "STE", "SUITE", "BLDG", "BUILDING", "FL", "FLOOR", "RM", "ROOM", "LOT", "TRLR", "SPC"}
CAGIS_SUFFIX = {"AVE": "AV", "BLVD": "BV", "PKWY": "PY", "TER": "TE", "CIR": "CI", "PIKE": "PK", "HWY": "HY", "WAY": "WY", "TRL": "TR"}
_NAME_WORDS = {"FIRST": "1ST", "SECOND": "2ND", "THIRD": "3RD", "FOURTH": "4TH", "FIFTH": "5TH", "SIXTH": "6TH", "SEVENTH": "7TH",
               "EIGHTH": "8TH", "NINTH": "9TH", "TENTH": "10TH", "ELEVENTH": "11TH", "TWELFTH": "12TH", "SAINT": "ST", "MOUNT": "MT",
               "FORT": "FT"}


@dataclass(frozen=True)
class Street:
    """A parsed street line: '123 N Example St' -> number 123, predir N, name EXAMPLE, suffix ST."""
    number: str
    predir: str
    name: str
    suffix: str
    postdir: str

    @property
    def line(self) -> str:
        return " ".join(p for p in (self.number, self.predir, self.name, self.suffix, self.postdir) if p)


def parse_street(text: Any) -> Street | None:
    """The street part of an address (before the first comma; a unit and a trailing state / ZIP are cut off), or None when it doesn't start
    with a house number."""
    raw = str(text or "").split(",")[0].upper().replace("'", "").replace("’", "")
    raw = re.sub(r"\s+\d{5}(?:-\d{4})?\s*$", "", raw)
    toks: list[str] = []
    for tok in re.sub(r"[^A-Z0-9#/ -]", " ", raw).split():
        if tok.startswith("#") or tok in UNIT_WORDS:
            break
        toks.append(tok)
    if len(toks) > 2 and toks[-1] in STATE_FIPS and toks[-1] not in SUFFIXES and toks[-1] not in DIRECTIONS:
        toks = toks[:-1]                                           # "123 Example St OH 45202" written without commas
    if len(toks) < 2:
        return None
    m = re.fullmatch(r"(\d+)[A-Z]?(?:-\d+[A-Z]?)?", toks[0])
    if not m:
        return None
    rest = toks[1:]
    if rest and re.fullmatch(r"\d+/\d+", rest[0]):
        rest = rest[1:]                                            # "123 1/2 Example St"
    predir = postdir = suffix = ""
    if len(rest) >= 2 and rest[0] in DIRECTIONS and not (len(rest) == 2 and rest[1] in SUFFIXES):
        predir, rest = DIRECTIONS[rest[0]], rest[1:]               # "North St" keeps NORTH as the name
    if len(rest) >= 2 and rest[-1] in DIRECTIONS and (rest[-2] in SUFFIXES or len(rest) >= 3):
        postdir, rest = DIRECTIONS[rest[-1]], rest[:-1]
    if len(rest) >= 2 and rest[-1] in SUFFIXES:
        suffix, rest = SUFFIXES[rest[-1]], rest[:-1]
    name = " ".join(rest).strip(" -")
    return Street(m.group(1), predir, name, suffix, postdir) if name else None


def _name_key(name: str) -> str:
    return "".join(_NAME_WORDS.get(t, t) for t in str(name or "").upper().split())


def same_street(a: Street | None, b: Street | None) -> bool:
    """Same house number and street name; a direction or suffix that both sides state must agree."""
    if a is None or b is None or a.number != b.number or _name_key(a.name) != _name_key(b.name):
        return False
    if a.predir and b.predir and a.predir != b.predir:
        return False
    return not (a.suffix and b.suffix and a.suffix != b.suffix)


def _addr_matches(text: Any, street: Street | None) -> bool:
    return same_street(parse_street(text), street)


def mail_is_property(site: Street | None, mail: Street | None) -> bool:
    """Is the owner's mailing line the property itself? Same number and direction, and the mailing name starts with the property's street
    name word for word (a mailing line can run on into its city: '90 W EXAMPLE ST COLUMBUS OH')."""
    if site is None or mail is None or site.number != mail.number or (site.predir and mail.predir and site.predir != mail.predir):
        return False
    a = [_NAME_WORDS.get(t, t) for t in site.name.split()]
    b = [_NAME_WORDS.get(t, t) for t in mail.name.split()]
    return b[:len(a)] == a or "".join(a) == "".join(b)


def _zip5(value: Any) -> str | None:
    m = re.match(r"\s*(\d{5})", str(value or ""))
    return m.group(1) if m else None


def _zip_in(address: Any) -> str | None:
    m = re.search(r"\b(\d{5})(?:-\d{4})?\s*$", str(address or ""))
    return m.group(1) if m else None


def _fips5(value: Any) -> str | None:
    s = re.sub(r"\D", "", str(value or ""))
    return s.zfill(5) if 4 <= len(s) <= 5 else None


def one_line(street: Any, city: Any, state: Any, zip_code: Any) -> str:
    st = parse_street(street)
    line = st.line if st else re.sub(r"\s+", " ", str(street or "")).strip()
    tail = " ".join(x for x in (str(state or "").strip().upper(), _zip5(zip_code) or "") if x)
    return ", ".join(x for x in (line, re.sub(r"\s+", " ", str(city or "")).strip(), tail) if x)


def _is_po_box(text: Any) -> bool:
    return bool(re.search(r"\bP\s*\.?\s*O\.?\s*BOX\b|\bPOST OFFICE BOX\b|\bBOX \d+", str(text or "").upper()))


# ======================================================================================================================================
# owner classification (names are read here, in memory, and never leave the module)
# ======================================================================================================================================
OWNER_KINDS = ("individual", "entity", "institutional", "ibuyer", "bank", "land_bank", "government", "receiver", "unknown")
_RANK = {"receiver": 0, "land_bank": 1, "government": 2, "bank": 3, "ibuyer": 4, "institutional": 5, "entity": 6, "individual": 7}
_RECEIVER = re.compile(r"\bRECEIVER(?:SHIP)?\b")
_LAND_BANK = re.compile(r"\bLAND ?BANK\b|\bLAND REUTILIZATION\b|\bPORT OF GREATER CINCINNATI\b|\bGREATER CINCINNATI (?:PORT|DEVELOPMENT) AUTHORITY\b|"
                        r"\bPORT AUTHORITY\b|^THE PORT\b|\bCENTRAL OHIO COMMUNITY IMPROVEMENT\b|\bCOCIC\b|\bRENEW INDIANAPOLIS\b|\bCUYAHOGA LAND\b")
_GOVERNMENT = re.compile(r"\bCITY OF\b|\bCOUNTY OF\b|\bSTATE OF\b|\bVILLAGE OF\b|\bTOWN OF\b|\bTOWNSHIP OF\b|\bTOWNSHIP TRUSTEES\b|"
                         r"\bBOARD OF (?:COUNTY )?COMMISSIONERS\b|\bCOUNTY COMMISSIONERS\b|\bHOUSING AUTHORITY\b|\bMETROPOLITAN HOUSING\b|"
                         r"\bBOARD OF EDUCATION\b|\bSCHOOL DISTRICT\b|\bPUBLIC SCHOOLS\b|\bUNITED STATES\b|\bDEPARTMENT OF\b|\bDEPT OF\b|"
                         r"\bREDEVELOPMENT COMMISSION\b|\bMETROPOLITAN DEVELOPMENT\b|\bCITY OF INDIANAPOLIS\b")
_BANK = re.compile(r"\bBANK\b|\bBANCORP\b|\bBANC\b|\bNATIONAL ASSOCIATION\b|\bNATL ASSN\b|\bNATIONAL ASSN\b|\bMORTGAGE\b|\bMTG\b|"
                   r"\bFEDERAL NATIONAL\b|\bFANNIE MAE\b|\bFNMA\b|\bFREDDIE MAC\b|\bFHLMC\b|\bFEDERAL HOME LOAN\b|\bSECRETARY OF HOUSING\b|"
                   r"\bHOUSING (?:AND|&) URBAN DEVELOPMENT\b|\bHUD\b|\bVETERANS AFFAIRS\b|\bTRUST CO(?:MPANY)?\b|"
                   r"\bWILMINGTON (?:SAVINGS|TRUST)\b|\bCHRISTIANA TRUST\b|\bDEUTSCHE BANK\b|\bU ?S BANK\b|\bKEYBANK\b|\bCITIBANK\b|"
                   r"\bCITIMORTGAGE\b|\bSAVINGS (?:&|AND) LOAN\b|\bCREDIT UNION\b|\bSERVICING\b|\bCERTIFICATE ?HOLDERS?\b|\bASSET BACKED\b|"
                   r"\bMORTGAGE BACKED\b|\bREO\b|\bFSB\b")
_BANK_NA = re.compile(r"\b(?:TRUST|FINANCIAL|NATIONAL|SAVINGS|[A-Z]*BANK[A-Z]*)\b.*\bN A$")   # "N.A." after a bank word (CITIBANK N A)
# "AS TRUSTEE" / "TRUSTEE FOR" (the spec's trustee marker) make an ORGANIZATION a bank / REO trustee; a person named as trustee of a family
# trust is a trust owner (an entity with no printable name), never a bank and never named.
_TRUSTEE_ROLE = re.compile(r"\bAS TRUSTEE\b|\bTRUSTEE FOR\b")
_WEAK_ORG = re.compile(r"\b(?:HUD|REO|MTG|FSB|BANC)\b")             # short tokens a person's name can hold: they never make a name printable
_IBUYER = re.compile(r"\bOPENDOOR\b|\bOFFERPAD\b|\bREDFIN ?NOW\b|\bZILLOW (?:HOMES|OFFERS)\b|\bKNOCK HOMES\b")
_INSTITUTIONAL = re.compile(r"\bINVITATION HOMES\b|\bIH[2-9] PROPERTY\b|\bTHR PROPERTY\b|\bPROGRESS RESIDENTIAL\b|\bPRETIUM\b|"
                            r"\bAMERICAN HOMES 4 RENT\b|\bAH4R\b|\bTRICON\b|\bMAIN STREET RENEWAL\b|\bFIRSTKEY\b|\bFIRST KEY HOMES\b|\bCERBERUS\b|"
                            r"\bVINEBROOK\b|\bHOME PARTNERS OF AMERICA\b|\bROOFSTOCK\b|\bSYLVAN HOMES\b|\bSTARWOOD WAYPOINT\b|"
                            r"\bCOLONY (?:STARWOOD|AMERICAN)\b|\bHAVENBROOK\b|\bRESICAP\b|\bAMHERST (?:RESIDENTIAL|HOLDINGS|SFR)\b")
_INSTITUTIONAL_WEAK = re.compile(r"\bAMH\b|\bAMHERST\b|\bMYND\b|\bSYLVAN\b|\bHPA\b|\bFKH\b|\bSFR\b|\bBORROWER\b")    # only with a corporate suffix
_CORP = re.compile(r"\b(?:LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|L P|LLP|LLLP|PLLC|COMPANY|CO(?! TRUSTEES?\b| TRS?\b| OWNERS?\b))\b")
_ENTITY_WORDS = re.compile(r"\b(?:PROPERTIES|PROPERTY|HOLDINGS?|INVESTMENTS?|INVESTORS?|REALTY|REAL ESTATE|VENTURES?|ENTERPRISES?|PARTNERS|"
                           r"PARTNERSHIP|GROUP|CAPITAL|HOMES|MANAGEMENT|FUND|ASSOCIATES|DEVELOPMENT|ACQUISITIONS?|EQUITY|RENTALS?|ASSETS?|"
                           r"RESIDENTIAL|BUILDERS?|CONSTRUCTION|SOLUTIONS|SERVICES|CHURCH|MINISTRIES|ASSOCIATION|FOUNDATION|UNIVERSITY|HOSPITAL|"
                           r"COOPERATIVE|CONDOMINIUM)\b")
_TRUST = re.compile(r"\b(?:TRUSTS?|TRUSTEES?|TRS?|REVOCABLE|IRREVOCABLE)\b")
_ESTATE = re.compile(r"(?<!REAL )(?<!LIFE )\bESTATE\b|\bHEIRS?\b|\bDECEASED\b|\bDECD\b|\bDEC D\b")
_SUFFIX_ONLY = re.compile(r"(?:LLC|L L C|INC|INCORPORATED|CORP|CORPORATION|LTD|LP|LLP|LLLP|PLLC|CO|N A)")
_CARE_OF = re.compile(r"^(?:C O|ATTN|ATTENTION)\b")


@dataclass(frozen=True)
class OwnerClass:
    kind: str
    entity: str | None
    estate: bool = False


def _squash(text: Any) -> str:
    t = str(text or "").upper().replace("&", " & ")
    t = re.sub(r"[^A-Z0-9& ]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _kind_of(text: str) -> str:
    t = _squash(text)
    if not t:
        return "individual"
    corp = bool(_CORP.search(t))
    if _RECEIVER.search(t):
        return "receiver"
    if _LAND_BANK.search(t):
        return "land_bank"
    if _GOVERNMENT.search(t) or (not corp and re.search(r"\bTOWNSHIP\b", t)):
        return "government"
    if _BANK.search(t) or _BANK_NA.search(t):
        return "bank"
    if _TRUSTEE_ROLE.search(t) and (corp or _ENTITY_WORDS.search(_TRUSTEE_ROLE.sub(" ", t))):
        return "bank"                                              # an organization acting as trustee
    if _IBUYER.search(t):
        return "ibuyer"
    if _INSTITUTIONAL.search(t) or (corp and _INSTITUTIONAL_WEAK.search(t)):
        return "institutional"
    if corp or _ENTITY_WORDS.search(t) or _TRUST.search(t):
        return "entity"
    return "individual"


def _owner_parts(lines: Iterable[str]) -> tuple[list[str], str]:
    """Owner lines -> (segments, the kept text). Commas split (a bare 'LLC' part joins the one before it) and '&' / ' AND ' split; care-of
    parts ('C/O ...', '% ...', 'ATTN ...') are dropped from both, so a bank named only as the mail drop never makes the owner a bank."""
    pieces: list[str] = []
    kept: list[str] = []
    for line in lines:
        merged: list[str] = []
        for part in str(line).split(","):
            raw = part.strip()
            flat = _squash(raw)
            if not flat or raw.startswith("%") or _CARE_OF.match(flat):
                continue
            if merged and _SUFFIX_ONLY.fullmatch(flat):
                merged[-1] = f"{merged[-1]} {flat}"
            else:
                merged.append(flat)
        kept.extend(merged)
        for seg in merged:
            pieces.extend(p.strip(" &") for p in re.split(r"\s+(?:&|AND)\s+", seg) if p.strip(" &"))
    return pieces, " ".join(kept)


_INSTITUTION_KINDS = ("land_bank", "government", "bank", "ibuyer", "institutional")


def _labelled(seg: str, kind: str) -> bool:
    """May this segment be printed as the owner's name? Only an organization's own name: a corporate suffix or an entity word, or, for an
    institutional kind, an institutional name that is more than a short token a person's name can hold (HUD, REO, ...). Never a person,
    a personal trust or an individual receiver."""
    if _CORP.search(seg) or _ENTITY_WORDS.search(seg):
        return True
    if kind not in _INSTITUTION_KINDS:
        return False
    rest = _WEAK_ORG.sub(" ", seg)
    return any(p.search(rest) for p in (_LAND_BANK, _GOVERNMENT, _BANK, _BANK_NA, _IBUYER, _INSTITUTIONAL))


def classify_owner(names: Iterable[Any]) -> OwnerClass:
    """Owner kind from the recorded owner lines, plus the entity's name when there is one (an individual's name is never returned)."""
    lines = [str(n) for n in names if n is not None and str(n).strip()]
    segs, kept = _owner_parts(lines)
    if not segs:
        return OwnerClass("unknown", None)
    kinds = [(_kind_of(s), s) for s in segs]
    kind = min([_kind_of(kept)] + [k for k, _ in kinds], key=lambda k: _RANK[k])
    estate = any(_ESTATE.search(s) and not _CORP.search(s) for s in segs)
    if kind == "individual":
        return OwnerClass("individual", None, estate)
    label = next((s for k, s in kinds if k == kind and _labelled(s, k)), None)
    if label is None and kind in _INSTITUTION_KINDS and all(k != "individual" for k, _ in kinds) and _labelled(kept, kind):
        label = kept
    return OwnerClass(kind, label[:100] if label else None, estate)


# ======================================================================================================================================
# small value helpers
# ======================================================================================================================================
def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    text = re.sub(r"[$,\s]", "", str(value))
    try:
        out = float(text)
    except ValueError:
        return None
    return out if math.isfinite(out) else None


def _int_pos(value: Any) -> int | None:
    n = _num(value)
    return int(n) if n is not None and n > 0 else None


def _whole(value: float | None) -> int | float | None:
    if value is None:
        return None
    return int(value) if float(value).is_integer() else round(float(value), 2)


def _flag(value: Any) -> bool | None:
    s = str(value or "").strip().upper()
    if s in ("Y", "YES", "T", "TRUE", "1"):
        return True
    if s in ("N", "NO", "F", "FALSE", "0"):
        return False
    return None


def _ms_date(value: Any) -> date | None:
    """An ArcGIS date (epoch milliseconds, UTC; negative before 1970) -> a date between 1900 and tomorrow, else None."""
    ms = _num(value)
    if ms is None:
        return None
    try:
        d = (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)).date()
    except (OverflowError, ValueError):
        return None
    return d if date(1900, 1, 1) <= d <= TODAY() + timedelta(days=1) else None


def _iso_day(value: Any) -> str | None:
    m = re.match(r"\s*(\d{4}-\d{2}-\d{2})", str(value or ""))
    return m.group(1) if m else None


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(text or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _state_in(text: Any) -> str | None:
    m = re.search(r"\b([A-Z]{2})\s+\d{5}(?:-?\d{4})?\s*$", str(text or "").upper())
    return m.group(1) if m else None


def _secret(name: str) -> str:
    """An API key from the environment, after .env (existing environment wins). Never printed, logged or stored."""
    if not os.environ.get(name):
        with contextlib.suppress(Exception):
            from core.config import load_dotenv
            load_dotenv()
    return (os.environ.get(name) or "").strip()


STATE_FIPS = {"AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09", "DE": "10", "DC": "11", "FL": "12",
              "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18", "IA": "19", "KS": "20", "KY": "21", "LA": "22", "ME": "23",
              "MD": "24", "MA": "25", "MI": "26", "MN": "27", "MS": "28", "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33",
              "NJ": "34", "NM": "35", "NY": "36", "NC": "37", "ND": "38", "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44",
              "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53", "WV": "54", "WI": "55",
              "WY": "56"}


# ======================================================================================================================================
# Census geocoder
# ======================================================================================================================================
def _geo_dict(matched: str | None, lat: float, lon: float, geoid: str | None, county: str | None = None) -> dict[str, Any]:
    good = geoid if geoid and re.fullmatch(r"\d{15}", geoid) else None
    return {"matched_address": matched or None, "lat": round(lat, 7), "lon": round(lon, 7),
            "state_fips": good[:2] if good else (county[:2] if county else None), "county_fips": good[:5] if good else county,
            "tract": good[5:11] if good else None, "block": good[11:15] if good else None, "geoid": good}


def parse_census(data: Any) -> dict[str, Any] | None:
    """A Census geographies/onelineaddress answer -> the geo dict (None when nothing matched)."""
    matches = (((data or {}).get("result") or {}).get("addressMatches")) if isinstance(data, dict) else None
    if matches is None:
        raise ValueError("no result.addressMatches")
    if not matches:
        return None
    m = matches[0]
    coords = m.get("coordinates") or {}
    lon, lat = float(coords["x"]), float(coords["y"])
    geos = m.get("geographies") or {}
    block = next((v[0] for k, v in geos.items() if re.search(r"Census Blocks$", str(k)) and isinstance(v, list) and v), {}) or {}
    geoid = str(block.get("GEOID") or "").strip()
    if not re.fullmatch(r"\d{15}", geoid):
        geoid = "".join(str(block.get(k) or "") for k in ("STATE", "COUNTY", "TRACT", "BLOCK"))
    counties = geos.get("Counties") or []
    county = str(counties[0].get("GEOID") or "") if counties and isinstance(counties[0], dict) else ""
    return _geo_dict(m.get("matchedAddress"), lat, lon, geoid, county if re.fullmatch(r"\d{5}", county) else None)


def parse_census_batch(text: str) -> dict[str, dict[str, Any] | None]:
    """A batch geographies CSV -> {id: geo dict or None (No_Match / Tie)}. Rows the parser can't read are left out (never cached)."""
    out: dict[str, dict[str, Any] | None] = {}
    for row in csv.reader(io.StringIO(text or "")):
        if len(row) < 3 or not row[0].strip():
            continue
        rid, flag = row[0].strip(), row[2].strip().lower()
        if flag in ("no_match", "tie"):
            out[rid] = None
            continue
        if flag != "match" or len(row) < 6:
            continue
        try:
            lon_s, lat_s = row[5].split(",")[:2]
            lon, lat = float(lon_s), float(lat_s)
        except ValueError:
            continue
        codes = [c.strip() for c in row[8:12]] if len(row) >= 12 else []
        geoid = "".join(codes) if len(codes) == 4 and all(c.isdigit() for c in codes) else None
        out[rid] = _geo_dict(row[4].strip(), lat, lon, geoid, (codes[0] + codes[1]) if geoid else None)
    return out


def _geocode(address: str) -> dict[str, Any] | None:
    text = re.sub(r"\s+", " ", str(address or "")).strip()
    if not text:
        raise SourceError(SRC_CENSUS, "bad_input")
    key = _addr_key(text)
    hit = cache_get(SRC_CENSUS, key)
    if hit is not None:
        if not hit.found:
            _note(SRC_CENSUS, hit.code or "not_found")
            return None
        return hit.value
    resp = _fetch(SRC_CENSUS, "GET", CENSUS_ONELINE, params={"address": text, "benchmark": "Public_AR_Current", "vintage": "Current_Current",
                                                              "format": "json"})
    geo = parse_census(_json(resp, SRC_CENSUS))
    if geo is None:
        cache_put(SRC_CENSUS, key, found=False, code="not_found")
        _note(SRC_CENSUS, "not_found")
        return None
    cache_put(SRC_CENSUS, key, geo)
    return geo


def geocode(address: str) -> dict[str, Any] | None:
    """One address -> {"matched_address","lat","lon","state_fips","county_fips","tract","block","geoid"} (None when unmatched or on error)."""
    return _guarded(SRC_CENSUS, None, lambda: _geocode(address))


def _batch_fields(row: Any) -> tuple[str, str, str, str, str]:
    if isinstance(row, dict):
        vals = [row.get("id"), row.get("street"), row.get("city"), row.get("state"), row.get("zip")]
    else:
        vals = list(row)[:5] + [""] * max(0, 5 - len(list(row)))
    rid, street, city, state, zip_code = (re.sub(r"\s+", " ", str(v or "")).strip() for v in vals)
    return rid, street, city, state.upper(), _zip5(zip_code) or ""


def _geocode_batch(rows: list[Any]) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    todo: list[tuple[str, str, str, str, str, str]] = []
    for row in rows:
        rid, street, city, state, zip_code = _batch_fields(row)
        if not rid or not street:
            continue
        line = one_line(street, city, state, zip_code)
        hit = cache_get(SRC_CENSUS, _addr_key(line))
        if hit is not None:
            out[rid] = hit.value if hit.found else None
            continue
        todo.append((rid, street, city, state, zip_code, line))
    for start in range(0, len(todo), BATCH_MAX):
        chunk = todo[start:start + BATCH_MAX]
        buf = io.StringIO()
        writer = csv.writer(buf)
        for rid, street, city, state, zip_code, _line in chunk:
            writer.writerow([rid, street, city, state, zip_code])
        resp = _fetch(SRC_CENSUS, "POST", CENSUS_BATCH, data={"benchmark": "Public_AR_Current", "vintage": "Current_Current"},
                      files={"addressFile": ("addresses.csv", buf.getvalue().encode("utf-8"), "text/csv")}, timeout=BATCH_TIMEOUT)
        parsed = parse_census_batch(str(getattr(resp, "text", "") or ""))
        for rid, *_rest, line in chunk:
            if rid not in parsed:
                out.setdefault(rid, None)                           # unreadable row: reported as unmatched, never cached
                continue
            geo = parsed[rid]
            out[rid] = geo
            if geo is None:
                cache_put(SRC_CENSUS, _addr_key(line), found=False, code="not_found")
            else:
                cache_put(SRC_CENSUS, _addr_key(line), geo)
    return out


def geocode_batch(rows: Iterable[Any]) -> dict[str, dict[str, Any] | None]:
    """Many addresses through the Census batch endpoint (up to 10,000 a file; cached answers are not re-sent).
    rows: dicts {"id","street","city","state","zip"} or (id, street, city, state, zip) tuples -> {id: geo dict or None}."""
    return _guarded(SRC_CENSUS, dict, lambda: _geocode_batch(list(rows)), seconds=BATCH_CALL_SECONDS)


# ======================================================================================================================================
# counties: parcels
# ======================================================================================================================================
HAMILTON, FRANKLIN, MARION = "39061", "39049", "18097"


@dataclass(frozen=True)
class County:
    fips: str
    state: str
    name: str
    parcel_source: str
    distress_source: str


COUNTIES: dict[str, County] = {                 # the parcel layers: Tier 1 only (every other county gets geo, HUD and FRED alone)
    HAMILTON: County(HAMILTON, "OH", "Hamilton", SRC_CAGIS, SRC_CINCY),
    FRANKLIN: County(FRANKLIN, "OH", "Franklin", SRC_FRANKLIN, SRC_COLUMBUS),
    MARION: County(MARION, "IN", "Marion", SRC_INDY, SRC_INDY_TAX),
}
UNSUPPORTED = "unsupported_county"               # the "parcel" / "distress" code for a county without a layer: a coverage fact, not a failure
PARCEL_KEYS = ("source", "parcel_id", "owner_kind", "owner_entity", "owner_years", "absentee", "out_of_state", "class_code", "land_use",
               "sale_date", "sale_price", "delinquent", "foreclosure_flag", "homestead", "rental", "flood_flag", "beds", "baths", "sqft",
               "year_built", "market_value", "annual_taxes")
CAGIS_FIELDS = ("PARCELID,ADDRNO,ADDRST,ADDRSF,LOC_ST_DIR,OWNNM1,OWNNM2,OWNAD1,OWNAD2,OWNADCITY,OWNADSTATE,OWNADZIP,CLASS,EXLUCODE,SALDAT,"
                "SALAMT,NUMPCL,DELQ_TAXES,FORECL_FLAG,HMSD_FLAG,RED_25_FLAG,RENT_REG_FLAG,MKT_TOTAL_VAL,ANNUAL_TAXES,PAR_DELETED")
FRANKLIN_FIELDS = ("PARCELID,SITEADDRESS,ZIPCD,OWNERNME1,OWNERNME2,OWNERNME3,MAILNME1,MAILNME2,CLASSCD,CLASSDSCRP,SALEDATE,SALEPRICE,"
                   "OWNEROCCUPIED,HOMSTD,RENTAL,FLOOD,RESFLRAREA,RESYRBLT,BEDRMS,BATHS,HBATHS,TOTVALUEBASE,TOTCNTTXOD")
INDY_FIELDS = ("PARCEL_I,STATEPARCELNUMBER,STNUMBER,PRE_DIR,FULL_STNAME,CITY,ZIPCODE,FULLOWNERNAME,OWNERADDRESS,OWNERCITY,OWNERSTATE,"
               "OWNERZIP,OWNERFOREIGNSTATE,OWNERFOREIGNCOUNTRY,PROPERTY_CLASS,PROPERTY_SUB_CLASS,PROPERTY_SUB_CLASS_DESCRIPTION,"
               "ASSESSORYEAR_TOTALAV")
_SFHA = re.compile(r"^(?:A|AE|AH|AO|AR|A99|V|VE|A\d{1,2}|V\d{1,2})$")
_SITE: dict[tuple[str, str], str] = {}           # (county, parcel id) -> the county's own site address, for the code-case join


def _join(*parts: Any) -> str:
    return " ".join(str(p).strip() for p in parts if p is not None and str(p).strip())


def _choose(source: str, rows: list[dict[str, Any]], want: Street, zip5: str | None, *, site: Callable[[dict[str, Any]], Any],
            zip_of: Callable[[dict[str, Any]], Any], pid: Callable[[dict[str, Any]], Any], loose: bool = False) -> dict[str, Any] | None:
    """The one parcel that is this address. `loose` (a point query) needs only the house number. Two equally good parcels = ambiguous:
    no owner is ever attached on a guess."""
    found: dict[str, tuple[int, dict[str, Any]]] = {}
    for a in rows:
        p = str(pid(a) or "").strip()
        s = parse_street(site(a))
        if not p or s is None or s.number != want.number:
            continue
        exact = same_street(s, want)
        if not exact and not loose:
            continue
        z = _zip5(zip_of(a))
        if zip5 and z and z != zip5:
            continue
        score = (4 if exact else 0) + (2 if s.predir == want.predir else 0) + (1 if s.suffix == want.suffix else 0)
        if p not in found or score > found[p][0]:
            found[p] = (score, a)
    if not found:
        return None
    ranked = sorted(found.values(), key=lambda t: -t[0])
    if len(ranked) == 1 or ranked[0][0] > ranked[1][0]:
        return ranked[0][1]
    raise SourceError(source, "ambiguous")


def _occupancy_absentee(site: Street | None, mail_line: Any, *, occupied: bool, not_occupied: bool, out_of_state: bool | None) -> bool | None:
    """Absentee = the owner's own mailing address is not the property. An out-of-state mailing address is absentee; an owner-occupancy
    credit / homestead says the owner lives there; with no mailing address an explicit "not owner-occupied" flag decides; else unknown."""
    if out_of_state:
        return True
    if occupied:
        return False
    line = str(mail_line or "").strip()
    if line:
        mail = parse_street(line)
        if mail is None:
            return True if _is_po_box(line) else None
        return None if site is None else not mail_is_property(site, mail)
    return True if not_occupied else None


def _out_of_state(mail_state: Any, prop_state: str, foreign: Any = None) -> bool | None:
    if str(foreign or "").strip():
        return True
    s = str(mail_state or "").strip().upper()
    if not s:
        return None
    return s != prop_state if re.fullmatch(r"[A-Z]{2}", s) else None


def _years(sale: date | None) -> float | None:
    return round((TODAY() - sale).days / 365.25, 1) if sale else None


def _record(source: str, parcel_id: Any, owner: OwnerClass, **facts: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {k: None for k in PARCEL_KEYS}
    rec.update(source=source, parcel_id=str(parcel_id).strip() if parcel_id is not None else None, owner_kind=owner.kind, owner_entity=owner.entity)
    rec.update({k: v for k, v in facts.items() if k in PARCEL_KEYS})
    rec["_estate"] = owner.estate
    return rec


def _hamilton_site(a: dict[str, Any]) -> str:
    return _join(a.get("ADDRNO"), a.get("LOC_ST_DIR"), a.get("ADDRST"), a.get("ADDRSF"))


def _hamilton_record(a: dict[str, Any]) -> dict[str, Any]:
    owner = classify_owner([a.get("OWNNM1"), a.get("OWNNM2")])
    site = parse_street(_hamilton_site(a))
    mail_state = a.get("OWNADSTATE") or _state_in(a.get("OWNAD2"))
    oos = _out_of_state(mail_state, "OH")
    sale = _ms_date(a.get("SALDAT"))
    occupied = bool(_flag(a.get("RED_25_FLAG")) or _flag(a.get("HMSD_FLAG")))
    rec = _record(SRC_CAGIS, a.get("PARCELID"), owner, owner_years=_years(sale), out_of_state=oos,
                  absentee=_occupancy_absentee(site, a.get("OWNAD1"), occupied=occupied, not_occupied=_flag(a.get("RED_25_FLAG")) is False,
                                               out_of_state=oos),
                  class_code=str(a.get("CLASS")).strip() if a.get("CLASS") is not None else None,
                  land_use=str(a.get("EXLUCODE") or "").strip() or None, sale_date=sale.isoformat() if sale else None,
                  sale_price=_whole(_num(a.get("SALAMT"))), delinquent=(_num(a.get("DELQ_TAXES")) or 0) > 0 if a.get("DELQ_TAXES") is not None else None,
                  foreclosure_flag=_flag(a.get("FORECL_FLAG")), homestead=_flag(a.get("HMSD_FLAG")), rental=_flag(a.get("RENT_REG_FLAG")),
                  market_value=_whole(_num(a.get("MKT_TOTAL_VAL"))), annual_taxes=_whole(_num(a.get("ANNUAL_TAXES"))))
    rec["_site"] = _hamilton_site(a) or None
    return rec


def _hamilton_parcel(street: Street, zip5: str | None, lat: Any, lon: Any) -> dict[str, Any]:
    base = {"outFields": CAGIS_FIELDS, "resultRecordCount": "50"}
    params = {**base, "where": f"ADDRNO={_sq(street.number)} AND ADDRST={_sq(street.name)}"}
    if _has_point(lat, lon):
        params.update(_envelope(lat, lon))
    rows = [r for r in _arcgis(SRC_CAGIS, CAGIS_PARCELS, params) if not _flag(r.get("PAR_DELETED"))]
    pick = dict(site=_hamilton_site, zip_of=lambda a: None, pid=lambda a: a.get("PARCELID"))
    attrs = _choose(SRC_CAGIS, rows, street, zip5, **pick)
    if attrs is None and _has_point(lat, lon):
        rows = [r for r in _arcgis(SRC_CAGIS, CAGIS_PARCELS, {**base, "where": "1=1", **_near(lat, lon)}) if not _flag(r.get("PAR_DELETED"))]
        attrs = _choose(SRC_CAGIS, rows, street, zip5, loose=True, **pick)
    if attrs is None:
        raise _NotFound()
    return _hamilton_record(attrs)


def _franklin_record(a: dict[str, Any]) -> dict[str, Any]:
    owner = classify_owner([a.get("OWNERNME1"), a.get("OWNERNME2"), a.get("OWNERNME3")])
    site = parse_street(a.get("SITEADDRESS"))
    mail1, mail2 = a.get("MAILNME1"), a.get("MAILNME2")              # the OWNER's address lines (the tax-bill lines can be a servicer)
    mail_line = next((m for m in (mail1, mail2) if parse_street(m) or _is_po_box(m)), None)
    oos = _out_of_state(_state_in(mail2) or _state_in(mail1), "OH")
    sale = _ms_date(a.get("SALEDATE"))
    flood = str(a.get("FLOOD") or "").strip().upper()
    flood_flag = _flag(flood) if _flag(flood) is not None else (bool(_SFHA.match(flood)) if re.fullmatch(r"[A-Z]{1,2}\d{0,2}", flood) else None)
    baths = _num(a.get("BATHS"))
    half = _num(a.get("HBATHS")) or 0.0
    rec = _record(SRC_FRANKLIN, a.get("PARCELID"), owner, owner_years=_years(sale), out_of_state=oos,
                  absentee=_occupancy_absentee(site, mail_line, occupied=bool(_flag(a.get("OWNEROCCUPIED")) or _flag(a.get("HOMSTD"))),
                                               not_occupied=_flag(a.get("OWNEROCCUPIED")) is False, out_of_state=oos),
                  class_code=str(a.get("CLASSCD") or "").strip() or None, land_use=str(a.get("CLASSDSCRP") or "").strip() or None,
                  sale_date=sale.isoformat() if sale else None, sale_price=_whole(_num(a.get("SALEPRICE"))),
                  homestead=_flag(a.get("HOMSTD")), rental=_flag(a.get("RENTAL")), flood_flag=flood_flag, beds=_int_pos(a.get("BEDRMS")),
                  baths=_whole(baths + 0.5 * half) if baths else None, sqft=_int_pos(a.get("RESFLRAREA")), year_built=_int_pos(a.get("RESYRBLT")),
                  market_value=_whole(_num(a.get("TOTVALUEBASE"))), annual_taxes=_whole(_num(a.get("TOTCNTTXOD"))))
    rec["_site"] = str(a.get("SITEADDRESS") or "").strip() or None
    return rec


def _franklin_parcel(street: Street, zip5: str | None, lat: Any, lon: Any) -> dict[str, Any]:
    base = {"outFields": FRANKLIN_FIELDS, "resultRecordCount": "50"}
    if _has_point(lat, lon):
        params = {**base, "where": f"SITEADDRESS LIKE {_sq(street.number + ' %')}", **_envelope(lat, lon)}
    else:
        params = {**base, "where": f"SITEADDRESS LIKE {_sq(street.number + ' %' + street.name + '%')}"}
    pick = dict(site=lambda a: a.get("SITEADDRESS"), zip_of=lambda a: a.get("ZIPCD"), pid=lambda a: a.get("PARCELID"))
    attrs = _choose(SRC_FRANKLIN, _arcgis(SRC_FRANKLIN, FRANKLIN_PARCELS, params), street, zip5, **pick)
    if attrs is None and _has_point(lat, lon):
        attrs = _choose(SRC_FRANKLIN, _arcgis(SRC_FRANKLIN, FRANKLIN_PARCELS, {**base, "where": "1=1", **_near(lat, lon)}), street, zip5,
                        loose=True, **pick)
    if attrs is None:
        raise _NotFound()
    return _franklin_record(attrs)


def _marion_site(a: dict[str, Any]) -> str:
    return _join(a.get("STNUMBER"), a.get("PRE_DIR"), a.get("FULL_STNAME"))


def _marion_record(a: dict[str, Any]) -> dict[str, Any]:
    owner = classify_owner([a.get("FULLOWNERNAME")])
    site = parse_street(_marion_site(a))
    foreign = a.get("OWNERFOREIGNSTATE") or a.get("OWNERFOREIGNCOUNTRY")
    oos = _out_of_state(a.get("OWNERSTATE"), "IN", foreign)
    sub = a.get("PROPERTY_SUB_CLASS")
    rec = _record(SRC_INDY, a.get("PARCEL_I"), owner, out_of_state=oos,
                  absentee=_occupancy_absentee(site, a.get("OWNERADDRESS"), occupied=False, not_occupied=False, out_of_state=oos),
                  class_code=str(sub).strip() if sub is not None else None,
                  land_use=str(a.get("PROPERTY_SUB_CLASS_DESCRIPTION") or a.get("PROPERTY_CLASS") or "").strip() or None,
                  market_value=_whole(_num(a.get("ASSESSORYEAR_TOTALAV"))))
    rec["_site"] = _marion_site(a) or None
    return rec


def _marion_parcel(street: Street, zip5: str | None, lat: Any, lon: Any) -> dict[str, Any]:
    base = {"outFields": INDY_FIELDS, "resultRecordCount": "50"}
    params = {**base, "where": f"STNUMBER={_sq(street.number)} AND FULL_STNAME LIKE {_sq(street.name + '%')}"}
    if _has_point(lat, lon):
        params.update(_envelope(lat, lon))
    pick = dict(site=_marion_site, zip_of=lambda a: a.get("ZIPCODE"), pid=lambda a: a.get("PARCEL_I"))
    attrs = _choose(SRC_INDY, _arcgis(SRC_INDY, INDY_PARCELS, params), street, zip5, **pick)
    if attrs is None and _has_point(lat, lon):
        attrs = _choose(SRC_INDY, _arcgis(SRC_INDY, INDY_PARCELS, {**base, "where": "1=1", **_near(lat, lon)}), street, zip5, loose=True, **pick)
    if attrs is None:
        raise _NotFound()
    rec = _marion_record(attrs)
    try:                                                           # the City's landlord registry decides "rental" (PARCEL_C = PARCEL_I as text)
        hits = _arcgis(SRC_INDY_LANDLORD, INDY_LANDLORDS, {"where": f"PARCEL_C={_sq(rec['parcel_id'])}", "outFields": "PARCEL_C",
                                                           "resultRecordCount": "1"})
        rec["rental"] = bool(hits)
    except SourceError as exc:
        _note(exc.source, exc.code)
        rec["_partial"] = True
    return rec


PARCEL_FNS: dict[str, Callable[[Street, str | None, Any, Any], dict[str, Any]]] = {
    HAMILTON: _hamilton_parcel, FRANKLIN: _franklin_parcel, MARION: _marion_parcel}


def _remember_site(fips: str, rec: dict[str, Any] | None) -> None:
    if rec and rec.get("parcel_id") and rec.get("_site"):
        with _LOCK:
            _SITE[(fips, str(rec["parcel_id"]))] = str(rec["_site"])


def _parcel_internal(state: Any, county_fips: Any, *, address: Any, lat: Any = None, lon: Any = None) -> dict[str, Any] | None:
    """The parcel record with its internal fields (site address, estate flag), from the cache or the county."""
    fips = _fips5(county_fips)
    spec = COUNTIES.get(fips or "")
    if spec is None:
        _note("parcel", UNSUPPORTED)
        return None
    if state and str(state).strip().upper() != spec.state:
        raise SourceError(spec.parcel_source, "state_mismatch")
    street = parse_street(address)
    if street is None:
        raise SourceError(spec.parcel_source, "bad_address")
    zip5 = _zip_in(address)
    key = f"{spec.fips}|{street.line}|{zip5 or ''}|{'pt' if _has_point(lat, lon) else 'nopt'}"
    hit = cache_get(spec.parcel_source, key)
    if hit is not None:
        if not hit.found:
            _note(spec.parcel_source, hit.code or "not_found")
            return None
        _remember_site(spec.fips, hit.value)
        return hit.value
    try:
        rec = PARCEL_FNS[spec.fips](street, zip5, lat, lon)
    except _NotFound as exc:
        cache_put(spec.parcel_source, key, found=False, code=exc.code)
        _note(spec.parcel_source, exc.code)
        return None
    except SourceError as exc:
        if exc.code == "ambiguous":                                # a stable answer: two parcels fit equally
            cache_put(spec.parcel_source, key, found=False, code="ambiguous")
        raise
    if not rec.pop("_partial", False):
        cache_put(spec.parcel_source, key, rec)
    _remember_site(spec.fips, rec)
    return rec


def public_parcel(rec: dict[str, Any] | None) -> dict[str, Any] | None:
    """The contract view of a parcel record (internal fields dropped)."""
    return {k: rec.get(k) for k in PARCEL_KEYS} if rec else None


def parcel_lookup(state: str, county_fips: str, *, address: str, lat: float | None = None, lon: float | None = None) -> dict[str, Any] | None:
    """Hamilton OH (39061), Franklin OH (39049) or Marion IN (18097) parcel facts for one street address (see PARCEL_KEYS; missing facts are
    None). owner_entity is an entity's name only, never an individual's. None when the address can't be matched to exactly one parcel."""
    return _guarded("parcel", None, lambda: public_parcel(_parcel_internal(state, county_fips, address=address, lat=lat, lon=lon)))


# ======================================================================================================================================
# counties: distress
# ======================================================================================================================================
CINCY_SELECT = "number_key,work_subtype,comp_type_desc,entered_date,data_status,data_status_display,status_class,full_address"
CINCY_OPEN = {"OPEN", "ACTV", "NEW"}
CINCY_KINDS = {"VACATED AND CONDEMNED BUILDINGS": "condemnation", "DEMOLITION PROGRAM": "demolition", "ABANDONED VEHICLES": None}
COLUMBUS_FIELDS = "B1_ALT_ID,B1_PER_TYPE,B1_PER_SUB_TYPE,B1_PARCEL_NBR,SITE_ADDRESS,B1_FILE_DD,B1_APPL_STATUS"
COLUMBUS_KINDS = {"EMERGENCY ORDER": "condemnation", "VACANT STRUCTURE INSPECTION": "vacant", "COMMUNITY NOISE": None,
                  "PUBLIC RIGHT OF WAY INSPECTION": None}
_COLUMBUS_CLOSED = re.compile(r"CLOSED|VOID|WITHDRAWN|CANCEL|COMPLETE|FINALED")
ACTIVE_TAX_STATUSES = ("On List", "Pending", "Not Sold", "Sold", "Sold Lien", "Payment Plan", "Bankruptcy", "County Lien", "Court Order")
TAXSALE_FIELDS = "PARCEL_I,TAXYEAR,STATUSNAME,STATUSDATE,MINIMUMBID,STNUMBER,PRE_DIR,STREET_NAME,SUFFIX,ZIPCODE"


def _row(source: str, kind: str, status: Any, day: str | None, is_open: bool, detail: Any = None, **extra: Any) -> dict[str, Any]:
    out = {"source": source, "kind": kind, "status": str(status).strip()[:60] if status not in (None, "") else None, "date": day,
           "open": bool(is_open), "detail": str(detail).strip()[:80] if detail not in (None, "") else None}
    out.update(extra)
    return out


def _cincy_variants(street: Street, site: str | None) -> list[str]:
    """full_address spellings to try: the CAGIS parcel's own site line first, then CAGIS-style and USPS suffixes, with and without the direction."""
    out: list[str] = []
    if site:
        out.append(re.sub(r"\s+", " ", site.upper()).strip())
    for d in dict.fromkeys([street.predir, ""]):
        for sfx in dict.fromkeys([CAGIS_SUFFIX.get(street.suffix, street.suffix), street.suffix]):
            out.append(_join(street.number, d, street.name, sfx, street.postdir))
    return list(dict.fromkeys(v for v in out if v))[:6]


def cincy_row(r: dict[str, Any]) -> dict[str, Any] | None:
    """One Cincinnati code-enforcement case -> a distress row (None for a type that is not about the building, e.g. an abandoned car)."""
    sub = str(r.get("work_subtype") or "").strip()
    kind = CINCY_KINDS.get(sub.upper(), "code_violation")
    if kind is None:
        return None
    cls = str(r.get("status_class") or "").strip().upper()
    return _row(SRC_CINCY, kind, r.get("data_status_display") or r.get("data_status") or cls, _iso_day(r.get("entered_date")),
                cls in CINCY_OPEN, r.get("comp_type_desc") or sub, case=str(r.get("number_key") or "").strip() or None)


def _hamilton_distress(street: Street | None, zip5: str | None, parcel_id: str | None, site: str | None, lat: Any,
                       lon: Any) -> tuple[list[dict[str, Any]], bool]:
    if street is None:
        return [], True
    since = f"{(TODAY() - timedelta(days=DISTRESS_DAYS)).isoformat()}T00:00:00"
    where = f"full_address in ({', '.join(_sq(v) for v in _cincy_variants(street, site))}) AND entered_date >= {_sq(since)}"
    rows = _socrata(SRC_CINCY, CINCY_CODE, {"$select": CINCY_SELECT, "$where": where, "$order": "entered_date DESC", "$limit": "50"})
    if not rows and _has_point(lat, lon):
        box = (f"latitude between {lat - 0.003:.6f} and {lat + 0.003:.6f} AND longitude between {lon - 0.004:.6f} and {lon + 0.004:.6f}")
        where = f"{box} AND starts_with(full_address, {_sq(street.number + ' ')}) AND entered_date >= {_sq(since)}"
        rows = [r for r in _socrata(SRC_CINCY, CINCY_CODE, {"$select": CINCY_SELECT, "$where": where, "$order": "entered_date DESC",
                                                            "$limit": "50"}) if _addr_matches(r.get("full_address"), street)]
    return [x for x in (cincy_row(r) for r in rows) if x], True


def columbus_open(status: Any) -> bool:
    s = str(status or "").strip().upper()
    return bool(s) and not _COLUMBUS_CLOSED.search(s)


def columbus_row(r: dict[str, Any]) -> dict[str, Any] | None:
    ptype = str(r.get("B1_PER_TYPE") or "").strip()
    kind = COLUMBUS_KINDS.get(ptype.upper(), "code_violation")
    if kind is None:
        return None
    filed = _ms_date(r.get("B1_FILE_DD"))
    return _row(SRC_COLUMBUS, kind, r.get("B1_APPL_STATUS"), filed.isoformat() if filed else None, columbus_open(r.get("B1_APPL_STATUS")),
                _join(ptype, r.get("B1_PER_SUB_TYPE")), case=str(r.get("B1_ALT_ID") or "").strip() or None)


def _franklin_distress(street: Street | None, zip5: str | None, parcel_id: str | None, site: str | None, lat: Any,
                       lon: Any) -> tuple[list[dict[str, Any]], bool]:
    since = (TODAY() - timedelta(days=DISTRESS_DAYS)).isoformat()
    base = {"outFields": COLUMBUS_FIELDS, "orderByFields": "B1_FILE_DD DESC", "resultRecordCount": "50"}
    pid = re.sub(r"\D", "", str(parcel_id or ""))
    if pid:                                                        # Columbus B1_PARCEL_NBR = the Franklin PARCELID without the dash
        rows = _arcgis(SRC_COLUMBUS, COLUMBUS_CODE, {**base, "where": f"B1_PARCEL_NBR={_sq(pid)} AND B1_FILE_DD >= DATE {_sq(since)}"})
    elif street is not None:
        like = _sq(street.number + " %" + street.name + "%")
        rows = [r for r in _arcgis(SRC_COLUMBUS, COLUMBUS_CODE, {**base, "where": f"SITE_ADDRESS LIKE {like} AND B1_FILE_DD >= DATE {_sq(since)}"})
                if _addr_matches(r.get("SITE_ADDRESS"), street)]
    else:
        rows = []
    return [x for x in (columbus_row(r) for r in rows) if x], True


def _tax_year(label: Any) -> int | None:
    m = re.match(r"\s*(\d{4})", str(label or ""))
    return int(m.group(1)) if m else None


def taxsale_row(r: dict[str, Any]) -> dict[str, Any]:
    status = str(r.get("STATUSNAME") or "").strip()
    when = _ms_date(r.get("STATUSDATE"))
    return _row(SRC_INDY_TAX, "tax_sale", status, when.isoformat() if when else None, status in ACTIVE_TAX_STATUSES, r.get("TAXYEAR"),
                amount=_whole(_num(r.get("MINIMUMBID"))))


def _indy_row_matches(r: dict[str, Any], street: Street, zip5: str | None) -> bool:
    if zip5 and _zip5(r.get("ZIPCODE")) not in (None, zip5):
        return False
    return _addr_matches(_join(r.get("STNUMBER"), r.get("PRE_DIR"), r.get("STREET_NAME"), r.get("SUFFIX")), street)


def _marion_distress(street: Street | None, zip5: str | None, parcel_id: str | None, site: str | None, lat: Any,
                     lon: Any) -> tuple[list[dict[str, Any]], bool]:
    pid = str(parcel_id or "").strip()
    if pid.isdigit():
        where, by_address = f"PARCEL_I={int(pid)}", False
    elif street is not None:
        where, by_address = f"STNUMBER={_sq(street.number)} AND STREET_NAME={_sq(street.name)}", True
    else:
        return [], True
    out: list[dict[str, Any]] = []
    complete = True
    first_year = TODAY().year - TAX_SALE_YEARS
    try:
        rows = _arcgis(SRC_INDY_TAX, INDY_TAXSALE, {"where": where, "outFields": TAXSALE_FIELDS, "orderByFields": "STATUSDATE DESC",
                                                    "resultRecordCount": "50"})
        for r in rows:
            year = _tax_year(r.get("TAXYEAR"))
            if (by_address and not _indy_row_matches(r, street, zip5)) or (year is not None and year < first_year):
                continue
            out.append(taxsale_row(r))
    except SourceError as exc:
        _note(exc.source, exc.code)
        complete = False
    try:
        rows = _arcgis(SRC_INDY_VACANT, INDY_VACANT, {"where": where, "outFields": "PARCEL_I,STNUMBER,PRE_DIR,STREET_NAME,SUFFIX,ZIPCODE,STATUS",
                                                      "resultRecordCount": "10"})
        for r in rows:
            if by_address and not _indy_row_matches(r, street, zip5):
                continue
            out.append(_row(SRC_INDY_VACANT, "vacant", str(r.get("STATUS") or "").strip().title() or "Listed", None, True, "City list"))
    except SourceError as exc:
        _note(exc.source, exc.code)
        complete = False
    return out, complete


DISTRESS_FNS: dict[str, Callable[..., tuple[list[dict[str, Any]], bool]]] = {
    HAMILTON: _hamilton_distress, FRANKLIN: _franklin_distress, MARION: _marion_distress}


def _distress_internal(state: Any, county_fips: Any, *, address: Any, parcel_id: Any = None, site: str | None = None, lat: Any = None,
                       lon: Any = None) -> list[dict[str, Any]]:
    fips = _fips5(county_fips)
    spec = COUNTIES.get(fips or "")
    if spec is None:
        _note("distress", UNSUPPORTED)
        return []
    if state and str(state).strip().upper() != spec.state:
        raise SourceError(spec.distress_source, "state_mismatch")
    pid = str(parcel_id).strip() if parcel_id not in (None, "") else None
    if site is None and pid:
        with _LOCK:
            site = _SITE.get((spec.fips, pid))
    street = parse_street(address) or parse_street(site)
    if street is None and not pid:
        raise SourceError(spec.distress_source, "bad_address")
    key = f"{spec.fips}|{street.line if street else ''}|{pid or ''}"
    hit = cache_get(spec.distress_source, key)
    if hit is not None:
        return [dict(r) for r in hit.value or []] if hit.found else []
    rows, complete = DISTRESS_FNS[spec.fips](street, _zip_in(address), pid, site, lat, lon)
    rows = sorted(rows, key=lambda r: (r.get("open") is True, r.get("date") or ""), reverse=True)[:MAX_DISTRESS]
    if complete:                                                   # a sub-source that failed is retried next time, never cached
        cache_put(spec.distress_source, key, rows, found=bool(rows))
    return rows


def distress_signals(state: str, county_fips: str, *, address: str, parcel_id: str | None = None, lat: float | None = None,
                     lon: float | None = None) -> list[dict[str, Any]]:
    """Code cases, condemnations, tax-sale and vacant-list records for one house:
    [{"source","kind" (code_violation | condemnation | demolition | vacant | tax_sale),"status","date","open","detail", ...}], open first."""
    return _guarded("distress", list, lambda: _distress_internal(state, county_fips, address=address, parcel_id=parcel_id, lat=lat, lon=lon))


# ======================================================================================================================================
# flood
# ======================================================================================================================================
UNKNOWN_FLOOD = {"status": "unknown", "zone": None, "sfha": None, "source": None}


FLOOD_LIVING_ATLAS_ENABLED = os.environ.get("PUBLIC_DATA_LIVING_ATLAS", "on").strip().lower() not in ("0", "off", "false", "no")


def _flood(lat: Any, lon: Any, parcel: dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(parcel, dict) and parcel.get("flood_flag") is not None:
        flagged = bool(parcel["flood_flag"])
        return {"status": "flagged" if flagged else "clear", "zone": None, "sfha": flagged, "source": parcel.get("source") or "parcel"}
    living_ok = LIVING_ATLAS_HOST in LENIENT_403_OPT_IN or FLOOD_LIVING_ATLAS_ENABLED
    if not _has_point(lat, lon) or not living_ok:
        return dict(UNKNOWN_FLOOD)                                 # FEMA hazards.fema.gov is never automated; Living Atlas only when opted in
    key = f"{float(lat):.5f},{float(lon):.5f}"
    hit = cache_get(SRC_FLOOD, key)
    if hit is not None:
        return dict(hit.value) if hit.found else dict(UNKNOWN_FLOOD)
    rows = _arcgis(SRC_FLOOD, LIVING_ATLAS_FLOOD, {"geometry": f"{float(lon):.6f},{float(lat):.6f}", "geometryType": "esriGeometryPoint",
                                                   "inSR": "4326", "spatialRel": "esriSpatialRelIntersects",
                                                   "outFields": "FLD_ZONE,ZONE_SUBTY,SFHA_TF,DFIRM_ID"})
    zone = str((rows[0] if rows else {}).get("FLD_ZONE") or "").strip().upper()
    if not zone:                                                   # no polygon here may simply be unmapped: unknown, never clear
        cache_put(SRC_FLOOD, key, found=False, code="not_found")
        return dict(UNKNOWN_FLOOD)
    sfha = str(rows[0].get("SFHA_TF") or "").strip().upper() == "T" or bool(_SFHA.match(zone))
    out = {"status": "flagged" if sfha else "clear", "zone": zone, "sfha": sfha, "source": SRC_FLOOD}
    cache_put(SRC_FLOOD, key, out)
    return out


def flood_zone(lat: float | None, lon: float | None, *, parcel: dict[str, Any] | None = None) -> dict[str, Any]:
    """{"status": "flagged" | "clear" | "unknown", "zone", "sfha", "source"}. SFHA zones A, AE, AH, AO, AR, A99, V, VE (or SFHA_TF "T") are
    flagged. Without evidence the answer is "unknown"."""
    return _guarded(SRC_FLOOD, lambda: dict(UNKNOWN_FLOOD), lambda: _flood(lat, lon, parcel))


# ======================================================================================================================================
# HUD Fair Market Rents
# ======================================================================================================================================
HUD_BEDROOMS = (("0", "Efficiency"), ("1", "One-Bedroom"), ("2", "Two-Bedroom"), ("3", "Three-Bedroom"), ("4", "Four-Bedroom"))
SAFMR_MIN, SAFMR_MAX = 300, 6000                 # engine/rental_yield.load_safmr rejects rents outside this band


def _hud_rents(row: dict[str, Any]) -> dict[str, int] | None:
    out: dict[str, int] = {}
    for key, label in HUD_BEDROOMS:
        v = _num(row.get(label))
        if v is None or v <= 0:
            return None
        out[key] = int(round(v))
    return out


def parse_hud(data: Any) -> dict[str, Any] | None:
    """The HUD FMR answer -> {"year","area","small_area","msa": rents | None,"zips": {zip: rents}} (rents keyed "0".."4")."""
    d = data.get("data") if isinstance(data, dict) else None
    if not isinstance(d, dict):
        raise ValueError("no data block")
    basic = d.get("basicdata")
    rows = basic if isinstance(basic, list) else [basic] if isinstance(basic, dict) else []
    msa: dict[str, int] | None = None
    zips: dict[str, dict[str, int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        rents = _hud_rents(row)
        if rents is None:
            continue
        z = str(row.get("zip_code") or "").strip()
        if re.fullmatch(r"\d{5}", z):
            zips.setdefault(z, rents)
        elif msa is None:
            msa = rents                                            # the "MSA level" row, or a county's single row
    if msa is None and not zips:
        return None
    return {"year": str(d.get("year") or "").strip() or None, "area": str(d.get("area_name") or d.get("metro_name") or "").strip() or None,
            "small_area": str(d.get("smallarea_status") or "").strip() == "1", "msa": msa, "zips": zips}


def _hud_county(county_fips: Any) -> dict[str, Any] | None:
    fips = _fips5(county_fips)
    if not fips:
        raise SourceError(SRC_HUD, "bad_input")
    hit = cache_get(SRC_HUD, fips)
    if hit is not None:
        if not hit.found:
            _note(SRC_HUD, hit.code or "not_found")
            return None
        return hit.value
    token = _secret("HUD_FMR_TOKEN") or _secret("HUD_USER_API_TOKEN")   # v7.4: the SMS service env names it HUD_USER_API_TOKEN
    if not token:
        raise SourceError(SRC_HUD, "no_key")
    resp = _fetch(SRC_HUD, "GET", HUD_FMR.format(entity=f"{fips}99999"), headers={"Authorization": f"Bearer {token}"})
    payload = parse_hud(_json(resp, SRC_HUD))
    if payload is None:
        cache_put(SRC_HUD, fips, found=False, code="not_found")
        _note(SRC_HUD, "not_found")
        return None
    cache_put(SRC_HUD, fips, payload)
    return payload


def _local_safmr_fallback(zip_code: Any) -> dict[str, Any] | None:
    """Offline HUD SAFMR CSV fallback from WHOLESALING_SAFMR_PATH, data/hud/, or state/hud/ when HUD API is unavailable or unkeyed."""
    z = _zip5(zip_code)
    if not z:
        return None
    try:
        from engine import rental_yield
        table, _probs = rental_yield.cached_safmr(None)
        if z in table:
            rents = {str(k): int(v) for k, v in table[z].items()}
            return {"year": "2027", "level": "zip", "area": f"ZIP {z} SAFMR", "rents": rents, "source": "local_safmr"}
        hud_state = state_dir() / "hud"
        if hud_state.is_dir():
            for p in sorted(hud_state.glob("safmr*.csv"), reverse=True):
                table, _probs = rental_yield.cached_safmr(p)
                if z in table:
                    rents = {str(k): int(v) for k, v in table[z].items()}
                    return {"year": "2027", "level": "zip", "area": f"ZIP {z} SAFMR", "rents": rents, "source": "local_safmr"}
    except Exception:                                           # noqa: BLE001
        return None
    return None


def _hud_fmr(county_fips: Any, zip_code: Any) -> dict[str, Any] | None:
    try:
        p = _hud_county(county_fips)
    except SourceError:
        fb = _local_safmr_fallback(zip_code)
        if fb is not None:
            return fb
        raise
    if p is None:
        fb = _local_safmr_fallback(zip_code)
        if fb is not None:
            return fb
        return None
    z = _zip5(zip_code)
    if z and z in (p.get("zips") or {}):
        return {"year": p.get("year"), "level": "zip", "area": p.get("area"), "rents": dict(p["zips"][z])}
    fb = _local_safmr_fallback(zip_code)
    if fb is not None:
        return fb
    if p.get("msa"):
        return {"year": p.get("year"), "level": "msa", "area": p.get("area"), "rents": dict(p["msa"])}
    _note(SRC_HUD, "zip_not_found")
    return None


def hud_fmr(county_fips: str, zip_code: str | None = None) -> dict[str, Any] | None:
    """{"year","level": "zip" | "msa","area","rents": {"0".."4": monthly dollars}}: the ZIP's Small Area row when HUD lists it, else local SAFMR / metro row."""
    res = _guarded(SRC_HUD, None, lambda: _hud_fmr(county_fips, zip_code))
    if res is None and zip_code:
        return _local_safmr_fallback(zip_code)
    return res


def safmr_path_allowed(path: str | Path) -> bool:
    """May a SAFMR table be written at `path`? Only inside the git-ignored state/ folder (or the state folder PUBLIC_DATA_STATE_DIR points
    a test at, when that is outside the repository) or inside the system temp folder. Nothing else in the repository qualifies: data/hud/,
    rental_yield's default folder, is tracked."""
    target = Path(path).expanduser().resolve()
    repo_state = (ROOT / "state").resolve()
    if ROOT.resolve() in target.parents:
        return repo_state in target.parents
    allowed = (repo_state, state_dir().resolve(), Path(tempfile.gettempdir()).resolve())
    return any(folder in target.parents for folder in allowed)


def _safmr_target(path: Any, fips_list: list[str], year: str | None) -> Path:
    if path is None:
        return state_dir() / "hud" / f"safmr_{'_'.join(fips_list)}{('_fy' + year) if year else ''}.csv"
    return Path(path).expanduser().resolve()


def write_safmr_csv(county_fips: str | Iterable[str], path: str | Path | None = None) -> dict[str, Any] | None:
    """Write the HUD Small Area FMR rows of one county (or several) in the layout engine/rental_yield.load_safmr reads: zip_code,0BR..4BR,
    no "MSA level" row, rents inside $300-$6,000, a ZIP listed with two different rents dropped. Atomic, mode 600, under state/hud/ unless
    `path` names another allowed place (safmr_path_allowed). A path anywhere else raises ValueError before any request is made.
    -> {"path","rows","dropped","year","areas"} or None when HUD gave nothing."""
    probe = Path(path) if path is not None else state_dir() / "hud" / "safmr.csv"
    if not safmr_path_allowed(probe):
        raise ValueError("write the SAFMR table under state/ (git-ignored) or the system temp folder; data/hud/ is tracked")
    fips_list = list(dict.fromkeys(f for f in (_fips5(x) for x in ([county_fips] if isinstance(county_fips, str) else list(county_fips))) if f))
    payloads: list[dict[str, Any]] = []
    with _scope(CALL_SECONDS * max(1, len(fips_list))) as run:
        for fips in fips_list:
            try:
                p = _hud_county(fips)
            except SourceError as exc:
                run.errors[exc.source] = exc.code
                continue
            except Exception as exc:                               # noqa: BLE001
                run.errors[SRC_HUD] = _code_for(exc)
                continue
            if p:
                payloads.append(p)
    if not payloads:
        return None
    rows: dict[str, dict[str, int]] = {}
    conflict: set[str] = set()
    dropped = 0
    for p in payloads:
        for z, rents in (p.get("zips") or {}).items():
            if not all(SAFMR_MIN <= rents[k] <= SAFMR_MAX for k, _ in HUD_BEDROOMS):
                dropped += 1
                continue
            if z in rows and rows[z] != rents:
                conflict.add(z)
            rows.setdefault(z, rents)
    for z in conflict:
        rows.pop(z, None)
    dropped += len(conflict)
    year = next((p.get("year") for p in payloads if p.get("year")), None)
    target = _safmr_target(path, fips_list, year)
    target.parent.mkdir(parents=True, exist_ok=True)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["zip_code", "0BR", "1BR", "2BR", "3BR", "4BR"])
    for z in sorted(rows):
        writer.writerow([z] + [rows[z][k] for k, _ in HUD_BEDROOMS])
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(buf.getvalue())
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, target)
    os.chmod(target, 0o600)
    return {"path": str(target), "rows": len(rows), "dropped": dropped, "year": year, "areas": sorted({p.get("area") or "" for p in payloads} - {""})}


# ======================================================================================================================================
# FRED market velocity
# ======================================================================================================================================
VELOCITY_DEFAULTS = {"dom_threshold": 0.10, "dom_slope": 0.10, "dom_cap": 0.04, "reduced_threshold_pts": 5.0, "reduced_slope": 0.002,
                     "reduced_cap": 0.02, "max_haircut": 0.05}
VELOCITY_ALIASES = {"dom_free_yoy": "dom_threshold", "reduced_free_pts": "reduced_threshold_pts", "total_cap": "max_haircut",   # pilot_policy.yaml
                    "dom_yoy_threshold": "dom_threshold", "dom_trigger": "dom_threshold", "dom_rate": "dom_slope", "dom_max": "dom_cap",
                    "reduced_pts_threshold": "reduced_threshold_pts", "reduced_threshold": "reduced_threshold_pts",
                    "reduced_trigger_pts": "reduced_threshold_pts", "reduced_rate": "reduced_slope", "reduced_max": "reduced_cap",
                    "cap": "max_haircut", "max": "max_haircut", "haircut_cap": "max_haircut"}


def velocity_params() -> dict[str, float]:
    """The haircut parameters, with overrides from the pilot policy's "velocity" block when engine.quant_pricing.pilot_policy() has one."""
    params = dict(VELOCITY_DEFAULTS)
    try:
        from engine import quant_pricing as qp
        policy = qp.pilot_policy() if callable(getattr(qp, "pilot_policy", None)) else {}
        over = (policy or {}).get("velocity") if isinstance(policy, dict) else None
    except Exception:                                              # noqa: BLE001 - a broken policy file keeps the defaults
        over = None
    for k, v in (over or {}).items() if isinstance(over, dict) else ():
        key = VELOCITY_ALIASES.get(str(k), str(k))
        if key in params and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) >= 0:
            params[key] = float(v)
    return params


def velocity_haircut(dom_yoy_pct: float | None, reduced_share_yoy_pts: float | None, params: dict[str, float] | None = None) -> float:
    """min(max, min(dom_cap, max(0, dom_yoy - 0.10) * 0.10) + min(reduced_cap, max(0, pts - 5) * 0.002)) with the default parameters.
    dom_yoy_pct is a fraction (0.25 = 25% more days on market than a year ago); the price-cut share change is in percentage points."""
    p = {**VELOCITY_DEFAULTS, **(params or {})}
    dom_part = min(p["dom_cap"], max(0.0, (dom_yoy_pct or 0.0) - p["dom_threshold"]) * p["dom_slope"])
    cut_part = min(p["reduced_cap"], max(0.0, (reduced_share_yoy_pts or 0.0) - p["reduced_threshold_pts"]) * p["reduced_slope"])
    return round(min(p["max_haircut"], dom_part + cut_part), 4)


def parse_fred(data: Any) -> dict[str, float]:
    """FRED observations -> {date: value}; "." (missing) and unreadable values are left out."""
    if not isinstance(data, dict) or not isinstance(data.get("observations"), list):
        raise ValueError("no observations")
    out: dict[str, float] = {}
    for ob in data["observations"]:
        if isinstance(ob, dict) and _iso_day(ob.get("date")):
            v = _num(ob.get("value"))
            if v is not None:
                out[_iso_day(ob.get("date")) or ""] = v
    return out


def _year_before(day: str) -> str:
    return f"{int(day[:4]) - 1:04d}{day[4:]}"


def velocity_from_series(dom: dict[str, float], reduced: dict[str, float], active: dict[str, float],
                         params: dict[str, float] | None = None) -> dict[str, Any] | None:
    """The velocity dict from three monthly series (median days on market, price-reduced count, active listing count)."""
    if not dom:
        return None
    as_of = max(dom)
    latest = dom[as_of]
    prior = dom.get(_year_before(as_of))
    dom_yoy = (latest / prior - 1.0) if prior else None
    share = share_prior = None
    common = sorted(set(reduced) & set(active), reverse=True)
    if common:
        d0 = common[0]
        share = reduced[d0] / active[d0] if active[d0] > 0 else None
        d1 = _year_before(d0)
        if d1 in reduced and d1 in active and active[d1] > 0:
            share_prior = reduced[d1] / active[d1]
    pts = (share - share_prior) * 100.0 if share is not None and share_prior is not None else None
    return {"as_of": as_of, "median_dom": _whole(latest), "dom_yoy_pct": None if dom_yoy is None else round(dom_yoy, 4),
            "reduced_share": None if share is None else round(share, 4), "reduced_share_yoy_pts": None if pts is None else round(pts, 2),
            "haircut_pct": velocity_haircut(dom_yoy, pts, params)}


def _fred_series(series_id: str) -> dict[str, float]:
    hit = cache_get(SRC_FRED, series_id)
    if hit is not None:
        return dict(hit.value or {}) if hit.found else {}
    key = _secret("FRED_API_KEY")
    if not key:
        raise SourceError(SRC_FRED, "no_key")
    resp = _fetch(SRC_FRED, "GET", FRED_OBS, params={"series_id": series_id, "api_key": key, "file_type": "json", "sort_order": "desc",
                                                     "limit": "13"})
    obs = parse_fred(_json(resp, SRC_FRED))
    cache_put(SRC_FRED, series_id, obs, found=bool(obs), code=None if obs else "not_found")
    return obs


def _fred_velocity(county_fips: Any) -> dict[str, Any] | None:
    fips = _fips5(county_fips)
    if not fips:
        raise SourceError(SRC_FRED, "bad_input")
    dom = _fred_series(f"MEDDAYONMAR{fips}")
    if not dom:
        _note(SRC_FRED, "not_found")
        return None
    try:
        reduced, active = _fred_series(f"PRIREDCOU{fips}"), _fred_series(f"ACTLISCOU{fips}")
    except SourceError as exc:                                     # days on market alone still gives the DOM half of the haircut
        _note(exc.source, exc.code)
        reduced, active = {}, {}
    return velocity_from_series(dom, reduced, active, velocity_params())


def fred_velocity(county_fips: str) -> dict[str, Any] | None:
    """{"as_of","median_dom","dom_yoy_pct","reduced_share","reduced_share_yoy_pts","haircut_pct"} from the county's Realtor.com series on FRED."""
    return _guarded(SRC_FRED, None, lambda: _fred_velocity(county_fips))


# ======================================================================================================================================
# RentCast (hot replies only; never from enrich() or the hook)
# ======================================================================================================================================
def claim_rentcast(now: datetime | None = None) -> bool:
    """Take one RentCast call from this UTC month's 45, atomically (BEGIN IMMEDIATE), BEFORE the request. False when spent."""
    month = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
    path = research_db_path()
    _private_file(path)
    con = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    con.execute("PRAGMA busy_timeout=30000")                    # v5.8: shared across processes
    with contextlib.suppress(sqlite3.Error):
        if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
            con.execute("PRAGMA journal_mode=WAL")
    try:
        con.execute("CREATE TABLE IF NOT EXISTS usage (provider TEXT, month TEXT, calls INTEGER, PRIMARY KEY (provider, month))")
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT calls FROM usage WHERE provider=? AND month=?", ("rentcast", month)).fetchone()
        calls = int(row[0]) if row else 0
        if calls >= RENTCAST_CAP:
            con.execute("ROLLBACK")
            return False
        con.execute("INSERT OR REPLACE INTO usage VALUES (?,?,?)", ("rentcast", month, calls + 1))
        con.execute("COMMIT")
        return True
    finally:
        con.close()


def parse_rentcast(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        raise ValueError("not an object")
    price = _num(data.get("price"))
    if not price:
        return None
    comps = []
    for c in (data.get("comparables") or [])[:8]:
        if isinstance(c, dict):
            comps.append({"address": c.get("formattedAddress"), "price": _whole(_num(c.get("price"))), "sqft": _int_pos(c.get("squareFootage")),
                          "beds": _whole(_num(c.get("bedrooms"))), "baths": _whole(_num(c.get("bathrooms"))),
                          "year_built": _int_pos(c.get("yearBuilt")), "distance_mi": _whole(_num(c.get("distance"))),
                          "days_on_market": _int_pos(c.get("daysOnMarket")), "status": c.get("status"), "listing_type": c.get("listingType"),
                          "correlation": _whole(_num(c.get("correlation")))})
    return {"price": _whole(price), "low": _whole(_num(data.get("priceRangeLow"))), "high": _whole(_num(data.get("priceRangeHigh"))),
            "comps": comps, "source": "rentcast"}


def _rentcast_avm(address: Any, now: datetime | None = None) -> dict[str, Any] | None:
    text = re.sub(r"\s+", " ", str(address or "")).strip()
    if not text:
        raise SourceError(SRC_RENTCAST, "bad_input")
    key = _addr_key(text)
    hit = cache_get(SRC_RENTCAST, key)
    if hit is not None:
        if not hit.found:
            _note(SRC_RENTCAST, hit.code or "not_found")
            return None
        return hit.value
    api_key = _secret("RENTCAST_API_KEY")
    if not api_key:
        raise SourceError(SRC_RENTCAST, "no_key")
    if not claim_rentcast(now):
        raise SourceError(SRC_RENTCAST, "cap")
    resp = _fetch(SRC_RENTCAST, "GET", RENTCAST_VALUE, params={"address": text, "compCount": 8}, headers={"X-Api-Key": api_key})
    value = parse_rentcast(_json(resp, SRC_RENTCAST))
    if value is None:
        cache_put(SRC_RENTCAST, key, found=False, code="not_found")
        _note(SRC_RENTCAST, "not_found")
        return None
    cache_put(SRC_RENTCAST, key, value)
    return value


def enrich_hot_reply_avm(address: str, *, stage: str, now: datetime | None = None) -> dict[str, Any] | None:
    """RentCast AVM {"price","low","high","comps","source"} for a deal whose agent just replied (stage "hot_reply" only: anything else
    raises ValueError). One call of the shared 45 a month, claimed before the request; cached 30 days per address."""
    if stage != "hot_reply":
        raise ValueError("RentCast is spent only on a hot reply: stage must be 'hot_reply'")
    return _guarded(SRC_RENTCAST, None, lambda: _rentcast_avm(address, now))


# ======================================================================================================================================
# block reason and boosts
# ======================================================================================================================================
OWN_BLOCKS = {"institutional": "institutional_owner", "ibuyer": "ibuyer_owner", "bank": "bank_reo_owner", "land_bank": "land_bank_owner",
              "government": "government_owner", "receiver": "receiver_owner"}
# The operator's per-item REO decision (scripts/queue_ops.py set <id> allow_reo_double_close true --json): engine/presend_gate.deal_gate
# lets that REO through, so the hook must not hold it again for the same wording. It waives only these listing-text kinds of the pilot
# screen (offer_math's "reo" and "short_sale" categories); every other kind and every owner / flag / list block still holds.
REO_OVERRIDE = "allow_reo_double_close"
REO_WAIVABLE = frozenset({"reo", "short_sale"})


def _pid_key(value: Any) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def blocked_parcels() -> set[str]:
    """Parcel ids the operator listed in the git-ignored state/blocked_parcels.json ({"parcels": [...]}); never kept in code."""
    try:
        data = json.loads(blocked_parcels_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    items = data.get("parcels") if isinstance(data, dict) else data if isinstance(data, list) else None
    return {_pid_key(p) for p in items or [] if _pid_key(p)}


def blocked_parcels_problem() -> str | None:
    """"unreadable" when the never-pursue list exists but is not a JSON list or object (the shapes offer_math.pilot_block_reason reads),
    else None (a readable list, or no list at all). The policy then blocks every parcel, so the hook skips its run instead of holding
    every deal it reads until the file is fixed."""
    try:
        data = json.loads(blocked_parcels_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "unreadable"
    return None if isinstance(data, (dict, list)) else "unreadable"


def _pilot_block_fn() -> Callable[..., Any] | None:
    try:
        from engine import offer_math
    except Exception:                                              # noqa: BLE001 - the owner-kind rule below stands in
        return None
    fn = getattr(offer_math, "pilot_block_reason", None)
    return fn if callable(fn) else None


def block_reason_for(parcel: dict[str, Any] | None, *, listing_text: str | None = None) -> str | None:
    """Why this house must not be pursued (None = no block): an operator-listed parcel, else engine.offer_math.pilot_block_reason, else the
    owner-kind rule (institutional, iBuyer, bank / REO / trustee, land bank, government, receiver)."""
    rec = parcel or {}
    pid = rec.get("parcel_id")
    if pid and _pid_key(pid) in blocked_parcels():
        return "blocked_parcel"
    kind = rec.get("owner_kind")
    fn = _pilot_block_fn()
    if fn is not None:
        flags = {k: rec.get(k) for k in ("absentee", "out_of_state", "delinquent", "foreclosure_flag", "homestead", "rental", "class_code",
                                         "land_use", "owner_years")}
        flags.update(estate=bool(rec.get("_estate")), owner_kind=kind)
        try:
            reason = fn(owner_name=rec.get("owner_entity") if kind not in ("individual", "unknown", None) else None, owner_kind=kind,
                        listing_text=listing_text, flags=flags, parcel_id=pid)
            return str(reason).strip()[:200] or None if reason else None
        except Exception:                                          # noqa: BLE001 - a failing policy function falls back to the rule below
            pass
    return OWN_BLOCKS.get(str(kind or ""))


def listing_block_kinds(listing_text: Any) -> frozenset[str] | None:
    """Every listing-text category the pilot screen finds in this text ("reo", "short_sale", "auction", "receivership",
    "land_bank_covenant" and any the policy adds), read after the screen's own negations with the very rules
    offer_math.pilot_block_reason applies (its built-in minimum plus config/pilot_policy.yaml blocks.listing_patterns). The screen itself
    names only the FIRST category it meets ("Land Bank owned" reads as REO there, never as the land bank sale it also is), so a waiver
    needs all of them. None when those rules can't be read (no waiver then)."""
    try:
        from engine import offer_math
        from engine import quant_pricing as qp
        rules = offer_math._block_rules(qp.pilot_policy())
        text = " ".join(str(listing_text or "").split())
        for neg in rules["negations"]:
            text = neg.sub(" ", text)
        return frozenset(str(cat) for cat, pats in rules["listing"] if any(p.search(text) for p in pats))
    except Exception:                                              # noqa: BLE001 - a screen we can't re-read waives nothing
        return None


def reo_override_waives(parcel: dict[str, Any] | None, listing_text: Any) -> bool:
    """May the operator's allow_reo_double_close skip the hold on this house? Only when the screen in use is offer_math.pilot_block_reason
    itself (its rules are what listing_block_kinds re-reads), nothing but the listing text blocks (the house screened again WITHOUT it:
    no owner, flag, operator-listed or unreadable-list block), and every category the listing text matches is REO or short sale.
    Anything that can't be read means no: the hold stands."""
    fn = _pilot_block_fn()
    try:
        from engine import offer_math
    except Exception:                                              # noqa: BLE001
        return False
    if fn is None or fn is not getattr(offer_math, "pilot_block_reason", None):
        return False
    if block_reason_for(parcel, listing_text=None) is not None:
        return False
    kinds = listing_block_kinds(listing_text)
    return bool(kinds) and kinds <= REO_WAIVABLE


def boosts_for(parcel: dict[str, Any] | None, distress: Iterable[dict[str, Any]]) -> list[str]:
    """The explainable motivation signals, in a fixed order."""
    rec = parcel or {}
    rows = [d for d in distress or [] if isinstance(d, dict)]
    have = {
        "long_held": (rec.get("owner_years") or 0) >= LONG_HELD_YEARS,
        "absentee": rec.get("absentee") is True,
        "out_of_state": rec.get("out_of_state") is True,
        "tax_delinquent": rec.get("delinquent") is True,
        "code_violation_open": any(d.get("kind") == "code_violation" and d.get("open") for d in rows),
        "tax_sale": any(d.get("kind") == "tax_sale" and d.get("open") for d in rows),
        "foreclosure": rec.get("foreclosure_flag") is True,
        "condemned": any(d.get("kind") in ("condemnation", "demolition") and d.get("open") for d in rows),
        "vacant": any(d.get("kind") == "vacant" and d.get("open") for d in rows),
        "estate": bool(rec.get("_estate")),
    }
    return [k for k, v in have.items() if v]


# ======================================================================================================================================
# enrich(): one house
# ======================================================================================================================================
def _step(source: str, seconds: float, fn: Callable[[], Any]) -> Any:
    """Run one source inside its own time limit and the overall budget; its failure is an error code, never an exception. The worker
    writes its codes into its own dict, merged only when it finishes in time: a worker abandoned at its limit can never change (or race
    with the saving of) the errors enrich() already returned."""
    run = _RUN.get()
    if run is None:
        return _guarded(source, None, fn, seconds=seconds)
    left = run.deadline - CLOCK()
    if left < MIN_STEP_SECONDS:
        run.errors.setdefault(source, "budget")
        return None
    limit = min(seconds, left)
    mine: dict[str, str] = {}
    token = _RUN.set(_Run(CLOCK() + limit, mine))
    try:
        ctx = contextvars.copy_context()
    finally:
        _RUN.reset(token)
    box: dict[str, Any] = {}

    def work() -> None:
        try:
            box["value"] = ctx.run(fn)
        except SourceError as exc:
            mine[exc.source] = exc.code
        except _NotFound as exc:
            mine[source] = exc.code
        except Exception as exc:                                   # noqa: BLE001
            mine[source] = _code_for(exc)

    worker = threading.Thread(target=work, daemon=True, name=f"public-data-{source}")
    worker.start()
    worker.join(limit + JOIN_GRACE)
    if worker.is_alive():                                          # abandoned: it can start no new request after its deadline
        run.errors[source] = "timeout"
        return None
    run.errors.update(mine)
    return box.get("value")


def _clean_record(record: dict[str, Any]) -> dict[str, Any]:
    r = record if isinstance(record, dict) else {}
    text = r.get("listing_text")
    return {"street": re.sub(r"\s+", " ", str(r.get("street") or "")).strip(), "city": re.sub(r"\s+", " ", str(r.get("city") or "")).strip(),
            "state": str(r.get("state") or "").strip().upper()[:2], "zip": _zip5(r.get("zip")) or "", "county_fips": _fips5(r.get("county_fips")),
            "listing_text": str(text)[:4000] if text else None, "reo_override": r.get(REO_OVERRIDE) is True}


def enrich(record: dict[str, Any], *, budget_seconds: float = 60.0) -> dict[str, Any]:
    """Every public fact about one house within `budget_seconds` (see the module docstring). record: {"street","city","state","zip"} and
    optionally "county_fips", "beds", "units", "listing_text" (read only by the block rule). Each source has its own time limit; a source
    that fails leaves its key empty and a short code in "errors". Never calls RentCast."""
    rec = _clean_record(record)
    errors: dict[str, str] = {}
    out: dict[str, Any] = {"enriched_at": _utc_iso(), "geo": None, "parcel": None, "block_reason": None, "boosts": [], "distress": [],
                           "flood": dict(UNKNOWN_FLOOD), "fmr": None, "velocity": None, "errors": errors}
    if not rec["street"]:
        errors["record"] = "bad_input"
        return out
    token = _RUN.set(_Run(CLOCK() + max(MIN_STEP_SECONDS, float(budget_seconds or 0)), errors))
    try:
        geo = _step(SRC_CENSUS, STEP_SECONDS["geo"], lambda: _geocode(one_line(rec["street"], rec["city"], rec["state"], rec["zip"])))
        if geo and rec["state"] in STATE_FIPS and geo.get("state_fips") and geo["state_fips"] != STATE_FIPS[rec["state"]]:
            errors[SRC_CENSUS] = "state_mismatch"                  # matched a same-named street in another state: not this house
            geo = None
        out["geo"] = geo
        fips = (geo or {}).get("county_fips") or rec["county_fips"]
        if geo and rec["county_fips"] and geo.get("county_fips") and geo["county_fips"] != rec["county_fips"]:
            errors["county"] = "mismatch"
        lat, lon = (geo or {}).get("lat"), (geo or {}).get("lon")
        internal: dict[str, Any] | None = None
        spec = COUNTIES.get(fips or "")
        if spec is not None:
            street_zip = f"{rec['street']}, {rec['zip']}" if rec["zip"] else rec["street"]
            internal = _step(spec.parcel_source, STEP_SECONDS["parcel"],
                             lambda: _parcel_internal(rec["state"] or spec.state, spec.fips, address=street_zip, lat=lat, lon=lon))
            out["parcel"] = public_parcel(internal)
            site = (internal or {}).get("_site")
            pid = (internal or {}).get("parcel_id")
            out["distress"] = _step(spec.distress_source, STEP_SECONDS["distress"],
                                    lambda: _distress_internal(rec["state"] or spec.state, spec.fips, address=street_zip, parcel_id=pid,
                                                               site=site, lat=lat, lon=lon)) or []
        elif fips:                                                 # a county with no parcel layer (the policy's Tier 2 and beyond): no
            errors.setdefault("parcel", UNSUPPORTED)               # owner, distress or boosts can exist, and the codes say so (the same
            errors.setdefault("distress", UNSUPPORTED)             # answer parcel_lookup / distress_signals give); HUD and FRED still run
        out["flood"] = _step(SRC_FLOOD, STEP_SECONDS["flood"], lambda: _flood(lat, lon, out["parcel"])) or dict(UNKNOWN_FLOOD)
        if fips:
            out["fmr"] = _step(SRC_HUD, STEP_SECONDS["fmr"], lambda: _hud_fmr(fips, rec["zip"] or None))
            out["velocity"] = _step(SRC_FRED, STEP_SECONDS["velocity"], lambda: _fred_velocity(fips))
        else:
            errors.setdefault("county", "unknown")
        out["block_reason"] = block_reason_for(internal, listing_text=rec["listing_text"])
        if out["block_reason"] and rec["reo_override"] and reo_override_waives(internal, rec["listing_text"]):
            out["block_waived"] = REO_OVERRIDE                     # only the hook passes the flag (free_lead_sourcing / imports never do)
        out["boosts"] = boosts_for(internal, out["distress"])
    finally:
        _RUN.reset(token)
    return out


# ======================================================================================================================================
# the runner hook: enrich queued Hamilton / Franklin / Marion deals, and HUD / FRED for the policy's other market counties (off-hours, every
# 240 minutes)
# ======================================================================================================================================
HAMILTON_CITIES = frozenset({"CINCINNATI", "NORWOOD", "CHEVIOT", "BLUE ASH", "MONTGOMERY", "MADEIRA", "MARIEMONT", "READING", "SHARONVILLE",
                             "SPRINGDALE", "FOREST PARK", "WYOMING", "LOCKLAND", "ELMWOOD PLACE", "SAINT BERNARD", "ST BERNARD", "DEER PARK",
                             "SILVERTON", "GOLF MANOR", "ARLINGTON HEIGHTS", "LINCOLN HEIGHTS", "WOODLAWN", "EVENDALE", "GLENDALE",
                             "GREENHILLS", "NORTH COLLEGE HILL", "MOUNT HEALTHY", "MT HEALTHY", "ADDYSTON", "CLEVES", "NORTH BEND",
                             "TERRACE PARK", "INDIAN HILL", "AMBERLEY", "FAIRFAX", "NEWTOWN"})
FRANKLIN_CITIES = frozenset({"COLUMBUS", "BEXLEY", "WHITEHALL", "UPPER ARLINGTON", "GRANDVIEW HEIGHTS", "GAHANNA", "REYNOLDSBURG", "WESTERVILLE",
                             "WORTHINGTON", "HILLIARD", "GROVE CITY", "GROVEPORT", "OBETZ", "CANAL WINCHESTER", "NEW ALBANY", "MINERVA PARK",
                             "MARBLE CLIFF", "URBANCREST", "LOCKBOURNE", "VALLEYVIEW", "RIVERLEA", "BLACKLICK", "GALLOWAY", "BRICE"})
MARION_CITIES = frozenset({"INDIANAPOLIS", "BEECH GROVE", "LAWRENCE", "SPEEDWAY", "SOUTHPORT", "CUMBERLAND", "WARREN PARK", "MERIDIAN HILLS",
                           "WILLIAMS CREEK", "CROWS NEST", "ROCKY RIPPLE", "SPRING HILL", "HOMECROFT", "WYNNEDALE"})
_COUNTY_NAMES = {("OH", "HAMILTON"): HAMILTON, ("OH", "FRANKLIN"): FRANKLIN, ("IN", "MARION"): MARION}


def county_for(item: dict[str, Any]) -> str | None:
    """The county whose public data the hook fills in for a queue item (the geocoder confirms it when the house is enriched):
    Hamilton / Franklin / Marion (the parcel layers, Tier 1) by its county_fips, county name, ZIP prefix or city, exactly as before;
    else a county of the pilot policy's other markets (market_county_for: HUD rents and FRED velocity only); else None."""
    state = str(item.get("state") or "").strip().upper()
    fips = _fips5(item.get("county_fips"))
    if fips in COUNTIES and COUNTIES[fips].state == state:
        return fips
    county = re.sub(r"\s+COUNTY$", "", str(item.get("county") or "").strip().upper())
    if (state, county) in _COUNTY_NAMES:
        return _COUNTY_NAMES[(state, county)]
    z = _zip5(item.get("zip")) or ""
    city = re.sub(r"[^A-Z ]", "", str(item.get("city") or "").upper()).strip()
    if state == "OH":
        if z.startswith("452") or city in HAMILTON_CITIES:
            return HAMILTON
        if z.startswith("432") or city in FRANKLIN_CITIES:
            return FRANKLIN
    if state == "IN" and (z.startswith("462") or city in MARION_CITIES):
        return MARION
    return market_county_for(item)


def _county_name(text: Any) -> str:
    """'Cuyahoga County' / 'cuyahoga' / 'Wayne Co., MI' -> 'CUYAHOGA' / 'CUYAHOGA' / 'WAYNE' (letters only, the word county dropped)."""
    head = str(text or "").split(",")[0].upper()
    return re.sub(r"\s+(?:COUNTY|CNTY|CO)$", "", " ".join(re.sub(r"[^A-Z ]", " ", head).split()))


def _policy_markets() -> dict[str, dict[str, Any]]:
    """The active pilot policy's markets (engine.quant_pricing.pilot_policy()["markets"]: state, county, fips, zips, exclude_zips,
    exclude_cities); {} when no policy is active or it can't be read, and the hook then covers the three parcel counties only."""
    try:
        from engine import quant_pricing as qp
        policy = qp.pilot_policy()
    except Exception:                                              # noqa: BLE001 - a broken policy: Tier 1 only, never a crash
        return {}
    markets = policy.get("markets") if isinstance(policy, dict) else None
    return {str(k): m for k, m in markets.items() if isinstance(m, dict)} if isinstance(markets, dict) else {}


def _texts(value: Any) -> list[str]:
    """The strings of a policy list (anything else: none), so a hand-made entry can never make a membership test misread."""
    return [x.strip() for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _market_key(text: Any) -> str:
    """'Detroit' -> 'detroit': engine.quant_pricing's rule for a market key, so a city that names its market ("Detroit") matches."""
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")


def _city_key(text: Any) -> str:
    """'Shaker Heights,' -> 'shaker heights' (how engine.quant_pricing compares a city with a market's exclude_cities)."""
    return " ".join(re.sub(r"[^a-z ]", " ", str(text or "").lower()).split())


def market_county_for(item: dict[str, Any], markets: dict[str, dict[str, Any]] | None = None) -> str | None:
    """A pilot-policy market's county FIPS for a queue item (default: the active policy's markets), for HUD rents and FRED velocity, always
    inside the market's own state. A county the item states decides: its county_fips, else its county name, is a market's county or no
    market at all (never overruled by a ZIP or a city). Without one: its ZIP (a market's zips), else its city naming the market
    ("Detroit"). The policy's exclusions hold here too (engine.quant_pricing.pilot_market_for's rule): a ZIP a market leaves out
    (exclude_zips) and a city on the matched market's exclude_cities (the Ohio point-of-sale suburbs) are no market. A state alone never
    picks a county: a Michigan house outside Wayne County must never carry Detroit's rents."""
    markets = _policy_markets() if markets is None else markets
    state = str(item.get("state") or "").strip().upper()
    if not isinstance(markets, dict) or not state:
        return None
    mine = [(str(k), m) for k, m in markets.items()
            if isinstance(m, dict) and str(m.get("state") or "").strip().upper() == state and _fips5(m.get("fips"))]
    if not mine:
        return None
    fips = _fips5(item.get("county_fips"))
    county = _county_name(item.get("county"))
    z = _zip5(item.get("zip")) or ""
    city = item.get("city")
    if fips:
        routes: tuple[Callable[[str, dict[str, Any]], bool], ...] = (lambda k, m: _fips5(m.get("fips")) == fips,)
    elif county:
        routes = (lambda k, m: _county_name(m.get("county")) == county,)
    else:
        routes = (lambda k, m: bool(z) and z in _texts(m.get("zips")),
                  lambda k, m: bool(_market_key(city)) and _market_key(city) == _market_key(k))
    found = next((m for route in routes for k, m in mine if route(k, m)), None)
    if found is None:
        return None
    if z and not any(z in _texts(m.get("zips")) for _k, m in mine) and \
            any(z in _texts(m.get("exclude_zips")) for m in markets.values() if isinstance(m, dict)):
        return None                                                # a ZIP a market leaves out stays out, whatever else the item says
    if _city_key(city) and _city_key(city) in {_city_key(c) for c in _texts(found.get("exclude_cities"))}:
        return None
    return _fips5(found.get("fips"))


def needs_enrichment(public_data: Any, now: datetime) -> bool:
    """Missing, unreadable, or older than 14 days (REFRESH_DAYS). Anything younger waits, errors or not, with one exception: a block
    that could not be judged because the never-pursue list was unreadable (errors["blocked_parcels"], set by _write_back) is read again
    on the next run, so the house gets its real verdict (and its hold, if any) as soon as the list reads."""
    if not isinstance(public_data, dict):
        return True
    if isinstance(public_data.get("errors"), dict) and public_data["errors"].get(LIST_RECHECK):
        return True
    at = _parse_iso(public_data.get("enriched_at"))
    if at is None:
        return True
    age = (now if now.tzinfo else now.replace(tzinfo=timezone.utc)) - at
    return age > timedelta(days=REFRESH_DAYS)


def _held(item: dict[str, Any], hold: Iterable[Any]) -> bool:
    """The sender's rule: an id needle matches exactly; any other needle is a substring of "street to"."""
    ident = str(item.get("id", "")).lower()
    hay = f"{item.get('street', '')} {item.get('to', '')}".lower()
    return any(str(n).lower() == ident or str(n).lower() in hay for n in hold if n)


def _street_norm(text: Any) -> str:
    st = parse_street(text)
    return st.line if st else re.sub(r"\s+", " ", str(text or "").upper()).strip()


def hook_candidates(items: list[dict[str, Any]], hold: list[Any], now: datetime, *,
                    written: tuple[set[str], set[str]] = (set(), set())) -> list[tuple[dict[str, Any], str]]:
    """Queued items in a county county_for places (the three parcel counties, then the policy's other market counties) whose public_data is
    missing or older than 14 days: never enriched first, then the oldest; inside each, the parcel counties before the HUD / FRED-only
    ones (an owner block can hold a deal there), then houses not yet written to before ones already e-mailed, and released before held.
    The hook takes the first HOOK_MAX_ITEMS (40)."""
    sent_to, sent_streets = written
    picks: list[tuple[dict[str, Any], str]] = []
    for it in items:
        if not isinstance(it, dict) or not str(it.get("id") or "").strip():
            continue
        if str(it.get("status") or "").strip().lower() not in ("", "queued"):
            continue
        fips = county_for(it)
        if fips is None or not needs_enrichment(it.get("public_data"), now):
            continue
        picks.append((it, fips))

    def order(pair: tuple[dict[str, Any], str]) -> tuple[Any, ...]:
        it, fips = pair
        pd = it.get("public_data") if isinstance(it.get("public_data"), dict) else None
        sent = str(it.get("to") or "").strip().lower() in sent_to or _street_norm(it.get("street")) in sent_streets
        return (pd is not None, fips not in COUNTIES, str((pd or {}).get("enriched_at") or ""), sent, _held(it, hold), str(it.get("id")))
    return sorted(picks, key=order)


def failures(errors: Any) -> dict[str, str]:
    """The error codes that are failures: everything but the "unsupported_county" coverage codes a house outside the parcel counties
    always carries (counting those would make every Tier-2 house look broken in the hook's with_errors)."""
    return {str(k): v for k, v in errors.items() if v != UNSUPPORTED} if isinstance(errors, dict) else {}


def _listing_text(item: dict[str, Any]) -> str | None:
    raw = ((item.get("audit") or {}).get("raw") or {}) if isinstance(item.get("audit"), dict) else {}
    desc = raw.get("description") if isinstance(raw, dict) else None
    text = desc.get("text") if isinstance(desc, dict) else None
    return str(text)[:4000] if text else None


def _record_for(item: dict[str, Any], fips: str) -> dict[str, Any]:
    return {"street": item.get("street"), "city": item.get("city"), "state": item.get("state"), "zip": item.get("zip"), "county_fips": fips,
            "listing_text": _listing_text(item), REO_OVERRIDE: item.get(REO_OVERRIDE) is True}


# offer_math.pilot_block_reason blocks EVERY parcel while the operator's never-pursue list can't be read ("the blocked-parcel list is
# unreadable (...): no parcel is pursued until it is fixed"): such a reason says nothing about the house.
_LIST_WORDS = re.compile(r"(?i)\b(?:blocked-parcel|blocked parcel|never-pursue|never pursue)\b")
_LIST_UNREADABLE = re.compile(r"(?i)\bunreadable\b|can'?t be read|cannot be read|not readable")
LIST_RECHECK = "blocked_parcels"          # errors key on a public_data whose block could not be judged: enriched again on the next run


def list_artifact(reason: Any) -> bool:
    """Is this block the unreadable-list answer (every parcel blocked while state/blocked_parcels.json can't be read), not a verdict?"""
    text = str(reason or "")
    return bool(_LIST_WORDS.search(text) and _LIST_UNREADABLE.search(text))


def hard_block(reason: Any) -> bool:
    """A block reason that holds the item: anything not marked soft / caution / warn, and never the unreadable-list artifact (a hold
    then would sit on every house the hook read after the list broke, and the hook never lifts a hold)."""
    return bool(reason) and not re.match(r"(?i)\s*(?:soft|caution|warn)", str(reason)) and not list_artifact(reason)


def _na() -> Any:
    """The live sender module, imported lazily (its folder on sys.path) so this module never depends on it at import time."""
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import national_autopilot as na                                # noqa: E402
    return na


def _written_keys(na: Any) -> tuple[set[str], set[str]]:
    """Addresses and streets the sender already wrote to (read-only, plain JSON: this module never writes or restores the state file)."""
    try:
        st = json.loads(Path(na.STATE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError, AttributeError):
        return set(), set()
    to, streets = set(), set()
    for s in (st.get("sends") if isinstance(st, dict) else None) or []:
        if isinstance(s, dict):
            if s.get("to"):
                to.add(str(s["to"]).strip().lower())
            if s.get("street"):
                streets.add(_street_norm(s["street"]))
    return to, streets


def _list_suspect(reason: Any, list_broken: bool) -> bool:
    """A block that can't be trusted as a verdict: the unreadable-list artifact, or (while the list is unreadable right now) any reason
    that rests on the never-pursue list. Owner, listing and flag blocks stand either way."""
    return list_artifact(reason) or (list_broken and bool(_LIST_WORDS.search(str(reason or ""))))


def _reo_waived(item: dict[str, Any], pd: dict[str, Any], list_broken: bool) -> bool:
    """The operator's allow_reo_double_close covers this block: enrich() found the listing's REO / short-sale wording to be its only block
    (block_waived) AND the item, read again under the lock, still carries the boolean true (the operator may have taken it back since).
    Never while the never-pursue list can't be read: then the block can't be judged against it and the hold stands."""
    return not list_broken and pd.get("block_waived") == REO_OVERRIDE and item.get(REO_OVERRIDE) is True


def _write_back(na: Any, results: dict[str, dict[str, Any]], now: datetime) -> tuple[int, int, int]:
    """Under the queue lock, on a fresh read: set ONLY "public_data" on these items, and add a hold needle (their id) plus one holds_log
    entry for each hard block not already held. Nothing is ever released, and "skip" and every other field stay as they are.
    The never-pursue list is checked again inside the lock (it can break mid-run): a block that rests on it while it can't be read
    adds no hold, and its public_data carries errors["blocked_parcels"] = "unreadable" so the next run enriches that house again.
    A block the operator's allow_reo_double_close covers (_reo_waived) adds no hold either. Returns (written, newly held, waived)."""
    with na.file_lock("queue"):
        doc = na.read_json(na.QUEUE_PATH, {}) or {}
        if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
            return 0, 0, 0
        list_broken = bool(blocked_parcels_problem())
        by_id = {str(i.get("id")).strip(): i for i in doc["items"] if isinstance(i, dict) and i.get("id") is not None}
        hold = list(doc.get("hold") or [])
        held = {str(h).lower() for h in hold}
        written, waived, newly, reasons = 0, 0, [], []
        for iid, pd in results.items():
            item = by_id.get(iid)
            if item is None:
                continue
            suspect = _list_suspect(pd.get("block_reason"), list_broken)
            if suspect:
                errors = dict(pd.get("errors")) if isinstance(pd.get("errors"), dict) else {}
                pd = {**pd, "errors": {**errors, LIST_RECHECK: "unreadable"}}
            if pd.get("block_waived") is not None and not _reo_waived(item, pd, list_broken):
                pd = {k: v for k, v in pd.items() if k != "block_waived"}          # it didn't count: the record never says it did
            item["public_data"] = pd
            written += 1
            if not suspect and hard_block(pd.get("block_reason")) and iid.lower() not in held:
                if _reo_waived(item, pd, list_broken):
                    waived += 1
                    continue
                hold.append(iid)
                held.add(iid.lower())
                newly.append(iid)
                reasons.append(str(pd.get("block_reason"))[:80])
        if not written:
            return 0, 0, 0
        if newly:
            doc["hold"] = hold
            entry = {"at": _utc_iso(now), "held": newly, "why": "public data block: " + "; ".join(dict.fromkeys(reasons))[:300],
                     "by": "public_data_enricher"}
            if doc.get("holds_log") is None:
                doc["holds_log"] = [entry]
            elif isinstance(doc.get("holds_log"), list):
                doc["holds_log"].append(entry)
        na.atomic_write_json(na.QUEUE_PATH, doc)
        return written, len(newly), waived


def _flush(na: Any, pending: dict[str, dict[str, Any]], now: datetime, stats: dict[str, Any]) -> None:
    if not pending:
        return
    try:
        written, newly, waived = _write_back(na, pending, now)
    except Exception:                                              # noqa: BLE001 - a busy lock or a damaged file: keep the results for the next try
        stats["write_failed"] = stats.get("write_failed", 0) + 1
        return
    stats["written"] += written
    stats["newly_held"] += newly
    stats["reo_override"] += waived                                # blocks the operator's allow_reo_double_close covered: no hold
    pending.clear()


def _try_lock(path: Path) -> Any:
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = os.fdopen(os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600), "r+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def _run_hook(now: datetime, deadline: float) -> dict[str, Any]:
    reset_run()
    na = _na()
    try:
        doc = na.read_json(na.QUEUE_PATH, {}) or {}
    except Exception as exc:                                       # noqa: BLE001
        return {"queue": f"unreadable_{type(exc).__name__}"}
    if not isinstance(doc, dict):
        return {"queue": "not_an_object"}
    items = [i for i in doc.get("items") or [] if isinstance(i, dict)]
    problem = blocked_parcels_problem()
    if problem:                                                    # every parcel would read as blocked: hold nothing until it is fixed
        return {"queue": len(items), "skipped": f"blocked_parcels_{problem}"}
    picks = hook_candidates(items, list(doc.get("hold") or []), now, written=_written_keys(na))
    stats: dict[str, Any] = {"queue": len(items), "eligible": len(picks), "picked": 0, "enriched": 0, "blocked": 0, "newly_held": 0,
                             "written": 0, "with_errors": 0, "tier2": 0, "reo_override": 0}
    pending: dict[str, dict[str, Any]] = {}
    for item, fips in picks[:HOOK_MAX_ITEMS]:
        left = deadline - CLOCK()
        if left < HOOK_MIN_LEFT:
            break
        stats["picked"] += 1
        stats["tier2"] += fips not in COUNTIES                     # HUD rents and FRED velocity only: no parcel layer there
        pd = enrich(_record_for(item, fips), budget_seconds=min(ENRICH_SECONDS, left - 5.0))
        stats["enriched"] += 1
        stats["with_errors"] += bool(failures(pd.get("errors")))
        stats["blocked"] += hard_block(pd.get("block_reason"))
        if list_artifact(pd.get("block_reason")):                  # the never-pursue list broke mid-run: no hold, read again next run
            stats["list_unreadable"] = stats.get("list_unreadable", 0) + 1
        pending[str(item["id"]).strip()] = pd
        if len(pending) >= HOOK_WRITE_EVERY:
            _flush(na, pending, now, stats)
    _flush(na, pending, now, stats)
    return stats


def run_enrich_hook(now: datetime) -> None:
    """The runner's `enrich` hook (off-hours, every 240 minutes): up to 40 queued deals whose public_data is missing or older than 14 days,
    in Hamilton / Franklin / Marion (every source) or another county of the pilot policy's markets (geo, HUD and FRED; "tier2" counts
    them), inside 20 minutes, written back under the queue lock (public_data only, plus a hold for a hard block, except a listing REO /
    short-sale block on a deal the operator marked allow_reo_double_close: "reo_override" counts those). Its own non-blocking lock means a
    second run (a daemon restart) does nothing. Prints one line of counts."""
    started = CLOCK()
    with contextlib.suppress(Exception):
        from core.config import load_dotenv
        load_dotenv()
    fh = _try_lock(state_dir() / ".enrich_hook.lock")
    if fh is None:
        print("enrich: skipped (another enrich run holds its lock)", flush=True)
        return
    try:
        stats = _run_hook(now, started + HOOK_BUDGET_SECONDS)
    except Exception as exc:                                       # noqa: BLE001 - one line of codes, never a traceback with data in it
        stats = {"failed": type(exc).__name__}
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
    stats["seconds"] = round(CLOCK() - started)
    print("enrich: " + " ".join(f"{k}={v}" for k, v in stats.items()), flush=True)


RUNNER_HOOKS = {"enrich": run_enrich_hook}


# ======================================================================================================================================
# command line (read-only lookups; with no flags it prints help and touches no network)
# ======================================================================================================================================
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m engine.public_data_enricher", description=__doc__.split("\n\n")[0])
    ap.add_argument("--enrich", action="store_true", help="enrich one house (needs --street, --city, --state, --zip)")
    ap.add_argument("--street")
    ap.add_argument("--city")
    ap.add_argument("--state")
    ap.add_argument("--zip")
    ap.add_argument("--county-fips")
    ap.add_argument("--fmr", metavar="FIPS", help="HUD Fair Market Rents for a 5-digit county FIPS (with --zip for the Small Area row)")
    ap.add_argument("--safmr", metavar="FIPS", nargs="+", help="write the Small Area FMR CSV for these counties under state/hud/")
    ap.add_argument("--velocity", metavar="FIPS", help="FRED market velocity for a county")
    ap.add_argument("--robots", metavar="URL", help="what the robots policy says about one URL")
    ap.add_argument("--hook", action="store_true", help="run the enrich hook now")
    args = ap.parse_args(argv)
    if not any((args.enrich, args.fmr, args.safmr, args.velocity, args.robots, args.hook)):
        ap.print_help()
        return 0
    with contextlib.suppress(Exception):
        from core.config import load_dotenv
        load_dotenv()
    if args.hook:
        run_enrich_hook(datetime.now(timezone.utc))
        return 0
    if args.robots:
        ok, why = robots_ok(args.robots)
        print(json.dumps({"allowed": ok, "why": why}))
        return 0
    if args.enrich:
        rec = {"street": args.street, "city": args.city, "state": args.state, "zip": args.zip, "county_fips": args.county_fips}
        print(json.dumps(enrich(rec), indent=1))
        return 0
    if args.fmr:
        print(json.dumps({"fmr": hud_fmr(args.fmr, args.zip), "errors": last_errors()}, indent=1))
        return 0
    if args.safmr:
        print(json.dumps({"safmr": write_safmr_csv(args.safmr), "errors": last_errors()}, indent=1))
        return 0
    print(json.dumps({"velocity": fred_velocity(args.velocity), "errors": last_errors()}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
