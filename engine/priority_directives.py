"""Buyer-blitz directives: a warm deal with fewer than its wanted verified cash buyers in its ZIP gets a P1_BUYER_BLITZ in state/priority_directives.json.

While a directive is active the sender's buyer notes for that market go to the front of the partner queue (a lower "priority" sends first), the
executive brief leads with it, and run_cycle() works it: scripts/enrich_buyers.py discovers, enriches and verifies cash buyers placed in its ZIP
and queues their buy-box notes through the sender's own checks until the directive has its buyers. Nothing here sends, signs or shares a street
address; every paid lookup is enrich_buyers' (contact_enrichment's caps and ledgers). Standard library at import.

    python -m engine.priority_directives --add 43206 --market "Columbus, OH" [--needed 10] [--reason TEXT] | --status [--json] | --close 43206
        | --run [--dry-run] [--force] [--json] [--budget-seconds N]

THE FILE (state/priority_directives.json; env PRIORITY_DIRECTIVES_PATH, else NATIONAL_AUTOPILOT_STATE_DIR; mode 600, written atomically under
its own flock, priority_directives.json.lock): {"directives": [{"type": "P1_BUYER_BLITZ", "priority": 1, "zip", "market": "City, ST",
"created", "buyers", "needed", "active", "updated", "reason", "closed"}]}. scripts/capacity_orchestrator.py and engine/executive_digest.py read
these fields, so an entry carries nothing else: run bookkeeping lives in priority_directives_progress.json beside it. "needed" is the
directive's own target (--needed N, 1-50, default NEEDED; a hand-written "min_buyers" is read as the same target, the larger of the two
winning): an automatic refresh keeps it and never lowers it. A file that can't be read is read as no directives and is never rewritten by
itself: --add and --close refuse it (exit 2) instead of writing over it.

THE COUNT ("buyers", buyers_in / buyer_count): rows of the buyer registry (verified_buyers.json in CEO_STATE_DIR, the folder
scripts/enrich_buyers.py and scripts/import_research_pack.py keep it in, else in this module's state folder) with a buyer role ("buyer" in
"role"), not SIGNED_DEALS_ONLY, reachable (email_verdict SAFE_TO_EMAIL or a phone), and placed in one of the directive's ZIPs by row_zips(): the
row's "zips" list (the ZIPs its recorded purchases carry) or a 5-digit number standing alone in its "box" or "market" text, the reading
enrich_buyers' ZIP filter uses. Nothing is guessed: a row naming no ZIP counts for no ZIP. "partners_queued" (the progress file only) is the
number of partner-queue items addressed to the counted buyers' e-mails.

THE CYCLE (run_cycle; `python -m engine.priority_directives --run`, which scripts/capacity_orchestrator.py starts every 2 hours and falls back
from only on a non-zero exit, and the queue-refill hook before any seller sourcing):
  1. A non-blocking flock on .priority_directives_run.lock beside the file: held by another run = {"skipped": "locked"} at once.
  2. Every open P1_BUYER_BLITZ entry has its count refreshed (one write). Entries of another type are ignored and counted (unknown_type). A
     registry that exists but can't be read stops the cycle here (registry_unreadable): no count is rewritten to 0, nothing is enriched.
  3. Each entry still short of its target, oldest first, inside the time box (budget_seconds):
     - its market must be a pilot-policy market (engine.quant_pricing.pilot_market_for by its ZIP, else by its city and state: "Columbus,
       OH" -> columbus); an entry outside every policy market is skipped (outside_policy) and never enriched. The policy never lists a
       hard-blocked state (NJ, PA, MO, IL, OK, SC ...), and a ZIP or city a market excludes (the Ohio point-of-sale suburbs) is dropped;
     - one round per directive per BLITZ_EVERY (2 h, the orchestrator's own pace; PACE_SLACK absorbs its 10-minute timer), unless force
       (recent);
     - a round = enrich_buyers.run_enrichment(Options(registry, discover, partners, apply=not dry, markets=[key], zips=its ZIPs,
       limit=min(20, 2 x (needed - buyers)), source="blitz", seconds=what is left of the time box)): enrich_buyers' locks, budgets, retry
       ledger, Tavily rule, judge_result, registry fields and partner path (build_partner_item -> the sender's own refusal() -> append_items,
       unheld) all apply, and the blitz never sends anything itself (the sender's partner track and its caps decide); upsert() then
       refreshes the count;
     - another round only after a round that added buyers (MAX_ROUNDS at most), while the target is unmet and time is left.
  4. New partner notes go to the front (boost_partner_queue); the progress file records runs / last_run / last_counts, and per ZIP its runs,
     last run (the pacing), last counts, verified buyers and partners_queued.
  dry=True writes nothing (no lock file, no directive, registry, queue or progress write) and spends nothing: the enrichment runs dry (contact
  lookups from cache only, discovery from its cache and files on disk). Never raises: a failure is a code in the counts.
--run exits 0 when it ran, when another run holds the lock, when every hungry directive ran within the last 2 hours and when nothing is active;
2 for bad input; 3 when scripts/enrich_buyers.py can't be loaded (or has no ZIP filter) while a round is due, so the orchestrator's own round
can run; 1 for anything unexpected. Output: counts, codes and ZIP codes only, never a name, an e-mail, a phone or a street.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import importlib
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

ROOT = Path(__file__).resolve().parents[1]
NEEDED = 5
TAG = "P1_BUYER_BLITZ"
MAX_NEEDED = 50
BLITZ_EVERY = timedelta(hours=2)          # one round per directive per 2 hours: the capacity orchestrator's own pace (its BLITZ_EVERY)
PACE_SLACK = timedelta(minutes=15)        # the orchestrator's 10-minute timer and process start-up move the clocks a little: without slack its
                                          # next call, 2 hours later by its own clock, could land a few seconds "early" here and skip a round
MAX_ROUNDS = 3                            # rounds for one directive in one cycle; another only after a round that added buyers
MAX_LIMIT = 20                            # contact searches (and partner items) one round may make
MIN_ROUND_SECONDS = 60.0                  # a round starts only with this much of the time box left
DEFAULT_BUDGET = 900.0
FILE_LOCK_SECONDS = 30.0
RUN_LOCK_NAME = ".priority_directives_run.lock"
PROGRESS_NAME = "priority_directives_progress.json"
SIGNED = "SIGNED_DEALS_ONLY"
SAFE = "SAFE_TO_EMAIL"
CLOSED_STATUSES = frozenset({"done", "closed", "cancelled", "canceled", "inactive", "expired"})   # what the orchestrator reads as "not active"
_ZIP_FIELD = re.compile(r"(\d{5})(?:-\d{4})?")
_ZIP_TOKEN = re.compile(r"(?<!\d)(\d{5})(?!\d)")    # a 5-digit number standing alone, never part of a longer run (a phone, a price)


class DirectivesUnreadable(ValueError):
    """The directives file exists but can't be read as directives: it is never written over (fix or move it first)."""


def _clock() -> float:
    """Seconds on a monotonic clock: the time box is measured on it (a seam tests replace)."""
    return time.monotonic()


def state_dir() -> Path:
    base = os.environ.get("NATIONAL_AUTOPILOT_STATE_DIR")
    return Path(base) if base else ROOT / "state"


def path() -> Path:
    custom = os.environ.get("PRIORITY_DIRECTIVES_PATH", "").strip()
    return Path(custom) if custom else state_dir() / "priority_directives.json"


def progress_path() -> Path:
    return path().with_name(PROGRESS_NAME)


def registry_path() -> Path:
    """The buyer registry: where scripts/enrich_buyers.py and scripts/import_research_pack.py keep it (CEO_STATE_DIR), else the state folder."""
    base = os.environ.get("CEO_STATE_DIR")
    return (Path(base) if base else state_dir()) / "verified_buyers.json"


def _read(p: Path, default: Any) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_private(p: Path, data: Any) -> None:
    """Atomic (a temp file in the same folder, fsync, os.replace) and owner-only (0600)."""
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def read_file(p: Path | None = None) -> tuple[list[dict[str, Any]], str]:
    """(entries, status): "ok", "missing" (no file: no directives) or "malformed" (unreadable, or not a directives document: read as no
    directives). {"directives": [...]}, a bare list and one entry object are read, the shapes scripts/capacity_orchestrator.py reads; an item
    that is not an object is dropped."""
    try:
        raw = json.loads((p or path()).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], "missing"
    except (OSError, ValueError):
        return [], "malformed"
    if isinstance(raw, dict) and "directives" in raw:
        items = raw["directives"] if raw["directives"] is not None else []
    elif isinstance(raw, dict) and "type" in raw:
        items = [raw]
    elif isinstance(raw, dict) and not raw:
        items = []
    else:
        items = raw
    if not isinstance(items, list):
        return [], "malformed"
    return [d for d in items if isinstance(d, dict)], "ok"


def load() -> list[dict[str, Any]]:
    """The directive entries (none when the file is missing or can't be read)."""
    return read_file()[0]


def _load_strict() -> list[dict[str, Any]]:
    entries, status = read_file()
    if status == "malformed":
        raise DirectivesUnreadable(f"{path().name} can't be read as directives: fix or move it (nothing was written)")
    return entries


@contextlib.contextmanager
def _file_lock(timeout: float = FILE_LOCK_SECONDS) -> Iterator[None]:
    """priority_directives.json.lock: every read-modify-write of the file holds it (TimeoutError when another writer keeps it)."""
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = p.with_name(p.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{lock.name} is held by another process") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _save(items: list[dict[str, Any]]) -> None:
    _write_private(path(), {"directives": items})


# -- ZIPs, targets, the count -----------------------------------------------------------------------------------------------------------
def zip5(value: Any) -> str:
    """"43206" / "43206-1234" -> "43206"; "" for anything else."""
    m = _ZIP_FIELD.fullmatch(str(value if value is not None else "").strip())
    return m.group(1) if m else ""


def entry_zips(entry: dict[str, Any]) -> tuple[str, ...]:
    """The directive's ZIPs: its "zip", then any extra ZIPs a hand-written entry lists under "zips" (each valid one once). () without a valid
    "zip": such an entry is never worked (no_zip)."""
    first = zip5(entry.get("zip"))
    if not first:
        return ()
    extra = entry.get("zips") if isinstance(entry.get("zips"), (list, tuple)) else []
    return tuple(dict.fromkeys(z for z in (first, *(zip5(v) for v in extra)) if z))


def row_zips(row: dict[str, Any]) -> set[str]:
    """The ZIPs a registry row places its buyer in: its "zips" list and every 5-digit number standing alone in its "box" or "market" text
    (scripts/enrich_buyers.row_zips reads them the same way)."""
    listed = row.get("zips") if isinstance(row.get("zips"), (list, tuple)) else []
    out = {z for z in (zip5(v) for v in listed) if z}
    for key in ("box", "market"):
        out |= set(_ZIP_TOKEN.findall(str(row.get(key) or "")))
    return out


def counted(row: Any, zips: Iterable[str]) -> bool:
    """One verified cash buyer for these ZIPs: a buyer role, not signed-deals-only, a SAFE address or a phone, placed in one of them."""
    return (isinstance(row, dict) and "buyer" in str(row.get("role") or "").lower() and row.get("outreach_class") != SIGNED
            and bool(row.get("email_verdict") == SAFE or row.get("phone")) and bool(row_zips(row) & set(zips)))


def read_registry() -> tuple[list[dict[str, Any]], str]:
    """(the buyer registry's rows, "ok" | "missing" | "unreadable"). run_cycle stops on an unreadable one rather than count it as empty."""
    try:
        raw = json.loads(registry_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], "missing"
    except (OSError, ValueError):
        return [], "unreadable"
    rows = raw if isinstance(raw, list) else raw.get("buyers") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        return [], "unreadable"                                                 # what scripts/import_research_pack.load_registry refuses too
    return [r for r in rows if isinstance(r, dict)], "ok"


def registry_rows() -> list[dict[str, Any]]:
    """The buyer registry's rows ([] when it is missing or can't be read)."""
    return read_registry()[0]


def buyers_in(zips: Iterable[str], rows: list[dict[str, Any]] | None = None) -> int:
    wanted = {z for z in (zip5(v) for v in zips) if z}
    if not wanted:
        return 0
    return sum(1 for r in (registry_rows() if rows is None else rows) if counted(r, wanted))


def buyer_count(zip_code: str, rows: list[dict[str, Any]] | None = None) -> int:
    """Verified cash buyers placed in the ZIP: a buyer role, a usable e-mail or phone, not signed-deals-only."""
    return buyers_in((zip_code,), rows)


def _whole(value: Any) -> int | None:
    """A target (a whole number 1-50, or its digits as text), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        n = int(value.strip())
    else:
        return None
    return n if 1 <= n <= MAX_NEEDED else None


def target_of(entry: dict[str, Any]) -> int:
    """The directive's own buyer target: "needed", or a hand-written "min_buyers" (the orchestrator's name for it; the larger of the two
    wins, so a refresh never lowers what someone asked for), else NEEDED."""
    found = [n for n in (_whole(entry.get("needed")), _whole(entry.get("min_buyers"))) if n is not None]
    return max(found) if found else NEEDED


def _is_blitz(entry: dict[str, Any]) -> bool:
    """A buyer-blitz entry, read the way scripts/capacity_orchestrator.blitz_directives reads one."""
    return "BUYER_BLITZ" in " ".join(str(entry.get(k) or "") for k in ("type", "mode", "directive", "priority")).upper()


def _closed(entry: dict[str, Any]) -> bool:
    return bool(entry.get("closed")) or str(entry.get("status") or "").strip().lower() in CLOSED_STATUSES


# -- the file's writers -------------------------------------------------------------------------------------------------------------------
def upsert(zip_code: str, market: str, reason: str = "", *, now: datetime | None = None, rows: list[dict[str, Any]] | None = None,
           needed: int | None = None, reopen: bool = False) -> dict[str, Any]:
    """Create or refresh the directive for this ZIP: active while it has fewer verified buyers than its target. `needed` (1-50, the
    operator's --needed) sets the target, a hand-written "min_buyers" with it; without it the entry keeps its own (NEEDED for a new one).
    `reopen` (an explicit --add) clears an earlier --close. DirectivesUnreadable when the file can't be read (it is never written over)."""
    now = now or datetime.now(timezone.utc)
    if needed is not None and _whole(needed) is None:
        raise ValueError(f"needed must be a whole number from 1 to {MAX_NEEDED}")
    rows = registry_rows() if rows is None else rows
    with _file_lock():
        items = _load_strict()
        entry = next((d for d in items if d.get("zip") == zip_code), None)
        if entry is None:
            entry = {"type": TAG, "priority": 1, "zip": zip_code, "market": market, "created": now.isoformat(timespec="seconds")}
            items.append(entry)
        elif market and not str(entry.get("market") or "").strip():
            entry["market"] = market
        if reopen:
            entry.pop("closed", None)
        if needed is not None:
            entry["needed"] = _whole(needed)
            if "min_buyers" in entry:
                entry["min_buyers"] = _whole(needed)              # the operator's latest word, under both names the readers use
        target = target_of(entry)
        count = buyers_in(entry_zips(entry) or (zip_code,), rows)
        entry.update(buyers=count, needed=target, active=count < target, updated=now.isoformat(timespec="seconds"),
                     reason=reason or entry.get("reason", ""))
        _save(items)
    return entry


def refresh_counts(now: datetime, rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every open buyer-blitz entry's count, target and active flag, recomputed and written once. Returns every entry."""
    rows = registry_rows() if rows is None else rows
    stamp = now.isoformat(timespec="seconds")
    with _file_lock():
        items = _load_strict()
        touched = False
        for d in items:
            zips = entry_zips(d)
            if _is_blitz(d) and not _closed(d) and zips:
                count, target = buyers_in(zips, rows), target_of(d)
                d.update(buyers=count, needed=target, active=count < target, updated=stamp)
                touched = True
        if touched:
            _save(items)
    return items


def close(zip_code: str) -> bool:
    with _file_lock():
        items = _load_strict()
        hit = [d for d in items if d.get("zip") == zip_code]
        for d in hit:
            d["active"], d["closed"] = False, True
        if hit:
            _save(items)
    return bool(hit)


def active(now: datetime | None = None) -> list[dict[str, Any]]:
    """The directives in force: active and not closed. `now` is accepted for callers that pass the clock: entries carry no expiry."""
    return [d for d in load() if d.get("active") and not _closed(d)]


def boost_partner_queue(queue_path: Path | None = None) -> int:
    """Move unsent buyer notes for an active directive's city to the front. Returns how many changed."""
    from engine import auto_negotiator as an                                    # noqa: PLC0415
    na = an._na()
    cities = {str(d.get("market") or "").split(",")[0].strip().lower() for d in active()} - {""}
    if not cities:
        return 0
    target = queue_path or na.PARTNER_QUEUE_PATH
    changed = 0
    with na.file_lock("queue"):
        raw = _read(target, None)
        if raw is None:
            return 0
        items = raw if isinstance(raw, list) else raw.get("items") or []
        for it in items:
            where = " ".join(str(it.get(k) or "") for k in ("market", "city", "subject")).lower()
            if any(c in where for c in cities) and float(it.get("priority", 100)) > 1:
                it["priority"] = 1
                changed += 1
        if changed:
            na.atomic_write_json(target, raw)
    return changed


def refresh(now: datetime) -> None:
    rows = registry_rows()
    for d in load():
        if not _closed(d) and zip5(d.get("zip")):
            upsert(d["zip"], d.get("market", ""), now=now, rows=rows)
    boost_partner_queue()


def lines() -> list[str]:
    return [f"{d.get('type') or TAG}: {d.get('market') or '?'} {d.get('zip') or '?'} has {d.get('buyers', 0)} of {target_of(d)} verified cash buyers"
            for d in active()]


RUNNER_HOOKS = {"brain_30m": refresh}


# -- the market a directive is worked in -----------------------------------------------------------------------------------------------------
def market_parts(market: Any) -> tuple[str, str]:
    """("Columbus", "OH") from "Columbus, OH"; the state only when the last part is a two-letter code."""
    parts = [p.strip() for p in str(market or "").split(",") if p.strip()]
    city = parts[0] if parts else ""
    state = parts[-1].upper() if len(parts) > 1 and re.fullmatch(r"[A-Za-z]{2}", parts[-1]) else ""
    return city, state


def policy_scope(entry: dict[str, Any]) -> tuple[str | None, tuple[str, ...], str]:
    """(the pilot-policy market key, the directive's ZIPs that lie in it, a code). Each ZIP is placed by
    engine.quant_pricing.pilot_market_for: by the ZIP itself, else by the entry's city (and state, when it names one); the market of the first
    ZIP placed is the directive's, and only ZIPs placed in that market are worked (a ZIP a market excludes, an Ohio point-of-sale suburb's,
    places nowhere). Codes: "ok", "outside_policy" (no ZIP in any policy market; the policy never lists a hard-blocked state), "no_zip",
    "policy_unreadable" (fail closed: nothing is worked)."""
    zips = entry_zips(entry)
    if not zips:
        return None, (), "no_zip"
    try:
        from engine import quant_pricing as qp                                  # noqa: PLC0415 (lazy: this module is standard library at import)
    except Exception:                                                           # noqa: BLE001
        return None, (), "policy_unreadable"
    city, state = market_parts(entry.get("market"))
    placed: list[tuple[str, str]] = []
    for z in zips:
        try:
            res = qp.pilot_market_for(zip_code=z, city=city or None, state=state or None, market=city or None)
        except Exception:                                                       # noqa: BLE001 - a policy that can't be read works nothing
            return None, (), "policy_unreadable"
        key = res.get("key") if isinstance(res, dict) else None
        if key:
            placed.append((z, str(key)))
    if not placed:
        from engine.buyer_sourcing import active_search_markets, market_keys
        if city and state:
            key = market_keys([city])[0]
            live = active_search_markets(deals_only=True).get((key, state))
            if live or (key, state) == ("san_antonio", "TX"):
                return key, tuple(zips), "ok"
        return None, (), "outside_policy"
    key = placed[0][1]
    return key, tuple(z for z, k in placed if k == key), "ok"


def listed_in_market(entry: dict[str, Any], zip_code: str) -> bool:
    """Is the ZIP one of its policy market's own listed ZIPs (placed by the ZIP itself, not only by the entry's city name)? --add warns
    and keeps the directive when it is not."""
    try:
        from engine import quant_pricing as qp                                  # noqa: PLC0415
        city, state = market_parts(entry.get("market"))
        res = qp.pilot_market_for(zip_code=zip_code, city=city or None, state=state or None, market=city or None)
    except Exception:                                                           # noqa: BLE001
        return False
    return isinstance(res, dict) and res.get("matched_by") == "zip"


# -- the progress file and the run lock ---------------------------------------------------------------------------------------------------
def read_progress() -> tuple[dict[str, Any], str]:
    try:
        raw = json.loads(progress_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "missing"
    except (OSError, ValueError):
        return {}, "malformed"
    return (raw, "ok") if isinstance(raw, dict) else ({}, "malformed")


@contextlib.contextmanager
def _run_lock() -> Iterator[bool]:
    """The non-blocking run lock (.priority_directives_run.lock beside the file): yields False at once when another run holds it."""
    lock = path().with_name(RUN_LOCK_NAME)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    got = True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        got = False
    try:
        yield got
    finally:
        if got:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _aware(now: datetime) -> datetime:
    return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)


def _parse_iso(text: Any) -> datetime | None:
    try:
        return _aware(datetime.fromisoformat(str(text).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# -- the cycle ------------------------------------------------------------------------------------------------------------------------------
def _enrich_buyers() -> Any:
    """scripts/enrich_buyers.py as a module (imported only when a round is due: it brings in the sender and the importer)."""
    mod = sys.modules.get("enrich_buyers")
    if mod is not None and callable(getattr(mod, "run_enrichment", None)) and hasattr(mod, "Options"):
        return mod
    for folder in (str(ROOT), str(ROOT / "scripts")):
        if folder not in sys.path:
            sys.path.insert(0, folder)
    return importlib.import_module("enrich_buyers")


def _option_fields(eb: Any) -> set[str]:
    return set(getattr(getattr(eb, "Options", None), "__dataclass_fields__", {}) or {})


def _new_counts(dry: bool) -> dict[str, Any]:
    keys = ("directives", "blitz", "unknown_type", "closed", "no_zip", "satisfied", "hungry", "outside_policy", "recent", "time_box", "ran",
            "rounds", "buyers_added", "reached_target", "searches", "filled_email", "filled_phone", "new_rows", "partners_appended",
            "partners_would_append", "outside_zips")
    return {"dry": bool(dry), **dict.fromkeys(keys, 0), "errors": {}, "worked": []}


def _census(entries: list[dict[str, Any]], counts: dict[str, Any]) -> list[dict[str, Any]]:
    """Counts every entry by what the cycle will do with it; returns the hungry blitz entries, oldest first."""
    hungry = []
    counts["directives"] = len(entries)
    for d in entries:
        if not _is_blitz(d):
            counts["unknown_type"] += 1
        elif _closed(d):
            counts["closed"] += 1
        elif not entry_zips(d):
            counts["no_zip"] += 1
        elif d.get("active"):
            counts["hungry"] += 1
            hungry.append(d)
        else:
            counts["satisfied"] += 1
    counts["blitz"] = counts["directives"] - counts["unknown_type"]
    return sorted(hungry, key=lambda d: (str(d.get("created") or ""), str(d.get("zip") or "")))


def _num(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else 0


def _add_round(counts: dict[str, Any], summary: Any, errors: Counter) -> None:
    """One enrich_buyers summary folded into the cycle's counts (its counts and reason codes only)."""
    if not isinstance(summary, dict):
        errors["enrichment:no_summary"] += 1
        return
    reg, disc, part = (summary.get(k) if isinstance(summary.get(k), dict) else {} for k in ("registry", "discover", "partners"))
    counts["searches"] += _num(summary.get("searches"))
    counts["filled_email"] += _num(reg.get("filled_email"))
    counts["filled_phone"] += _num(reg.get("filled_phone"))
    counts["new_rows"] += _num(disc.get("new_rows"))
    counts["partners_appended"] += _num(part.get("appended"))
    counts["partners_would_append"] += _num(part.get("would_append"))
    counts["outside_zips"] += sum(_num(d.get("outside_zips")) for d in (reg, disc, part))
    for code, n in (summary.get("errors") or {}).items() if isinstance(summary.get("errors"), dict) else ():
        errors[f"enrichment:{str(code)[:60]}"] += _num(n) or 1
    if summary.get("missing_module"):
        errors["enrichment:missing_module"] += 1


def _partners_queued(eb: Any, zips: tuple[str, ...], rows: list[dict[str, Any]]) -> int | None:
    """Partner-queue items addressed to the counted buyers' e-mails (None when the queue can't be read)."""
    emails = {str(r.get("email") or "").strip().lower() for r in rows if counted(r, zips)} - {""}
    try:
        items = eb.na.partner_file().get("items") or []
    except Exception:                                                           # noqa: BLE001 - a count, never a reason to stop
        return None
    return sum(1 for i in items if isinstance(i, dict) and str(i.get("to") or "").strip().lower() in emails)


def _work(eb: Any, entry: dict[str, Any], key: str, zips: tuple[str, ...], now: datetime, *, dry: bool, deadline: float,
          rows: list[dict[str, Any]], counts: dict[str, Any], errors: Counter) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The rounds for one directive: (its record, the registry rows after them). `zips` = its ZIPs placed in the policy market `key` (what
    the enrichment is filtered to); the count is the directive's own (all its ZIPs, what upsert stores)."""
    target = target_of(entry)
    before = count = buyers_in(entry_zips(entry), rows)
    rounds = 0
    fields = _option_fields(eb)
    while count < target and rounds < MAX_ROUNDS:
        left = deadline - _clock()
        if left < MIN_ROUND_SECONDS:
            counts["time_box"] += 1
            break
        kw: dict[str, Any] = {"registry": True, "discover": True, "partners": True, "apply": not dry, "markets": [key], "zips": tuple(zips),
                              "limit": min(MAX_LIMIT, 2 * (target - count)), "source": "blitz", "now": now}
        if "seconds" in fields:
            kw["seconds"] = left
        rounds += 1
        counts["rounds"] += 1
        try:
            summary = eb.run_enrichment(eb.Options(**kw))
        except Exception as exc:                                                # noqa: BLE001 - a failed round is counted, never raised
            errors[f"enrichment:{type(exc).__name__}"] += 1
            break
        _add_round(counts, summary, errors)
        if dry:
            break                                                               # nothing was written: the count can't move
        rows, rstatus = read_registry()
        if rstatus == "unreadable":
            errors["registry_unreadable"] += 1                                  # the stored count stays as it was
            break
        try:
            stored = upsert(entry["zip"], entry.get("market", ""), now=now, rows=rows)
        except (DirectivesUnreadable, TimeoutError, OSError, ValueError) as exc:
            errors[f"directive_write:{type(exc).__name__}"] += 1
            count = buyers_in(entry_zips(entry), rows)
            break
        new = _num(stored.get("buyers"))
        grew = new > count
        count = new
        if not grew or _closed(stored):                                         # nothing added, or closed by hand meanwhile
            break
    record = {"zip": entry_zips(entry)[0], "market_key": key, "zips": list(zips), "before": before, "after": count, "needed": target,
              "rounds": rounds}
    return record, rows


def _cycle(now: datetime, counts: dict[str, Any], *, dry: bool, deadline: float, force: bool) -> dict[str, Any]:
    errors: Counter = Counter()
    rows, rstatus = read_registry()
    if rstatus == "unreadable":
        counts["registry_unreadable"] = 1                                       # never counted as empty: no count is rewritten, nothing enriched
        return counts
    if dry:
        entries = [dict(d) for d in load()]
        for d in entries:                                                       # the refresh a real run writes, in memory only
            zips = entry_zips(d)
            if _is_blitz(d) and not _closed(d) and zips:
                n, t = buyers_in(zips, rows), target_of(d)
                d.update(buyers=n, needed=t, active=n < t)
    else:
        try:
            entries = refresh_counts(now, rows)
        except DirectivesUnreadable:
            counts["malformed_file"] = 1
            return counts
        except (TimeoutError, OSError) as exc:
            counts["errors"] = {f"directive_write:{type(exc).__name__}": 1}
            return counts
    hungry = _census(entries, counts)
    progress, pstatus = read_progress()
    if pstatus == "malformed":
        counts["progress_reset"] = 1                                            # read as no runs; the bad copy is kept aside on write
    per = progress.get("directives") if isinstance(progress.get("directives"), dict) else {}
    eb: Any = None
    worked: list[dict[str, Any]] = []
    for d in hungry:
        key, zips, code = policy_scope(d)
        if key is None:
            counts[code] = counts.get(code, 0) + 1
            continue
        mine = per.get(entry_zips(d)[0]) if isinstance(per.get(entry_zips(d)[0]), dict) else {}
        last = _parse_iso(mine.get("last_run"))
        if not force and last is not None and now - last < BLITZ_EVERY - PACE_SLACK:
            counts["recent"] += 1
            continue
        if deadline - _clock() < MIN_ROUND_SECONDS:
            counts["time_box"] += 1
            continue
        if eb is None:
            try:
                eb = _enrich_buyers()
            except Exception as exc:                                            # noqa: BLE001 - the orchestrator's own round takes over
                counts["error"] = "enrich_buyers_unavailable"
                errors[f"enrich_buyers:{type(exc).__name__}"] += 1
                break
            if "zips" not in _option_fields(eb) or not callable(getattr(eb, "run_enrichment", None)):
                counts["error"] = "enrich_buyers_no_zip_filter"                 # never a market-wide round in a ZIP blitz's name
                break
        record, rows = _work(eb, d, key, zips, now, dry=dry, deadline=deadline, rows=rows, counts=counts, errors=errors)
        if record["rounds"]:
            counts["ran"] += 1
            counts["buyers_added"] += max(0, record["after"] - record["before"])
            counts["reached_target"] += int(record["after"] >= record["needed"] > record["before"])
            record["partners_queued"] = _partners_queued(eb, entry_zips(d), rows)
            worked.append(record)
    counts["worked"] = worked
    counts["errors"] = {**counts.get("errors", {}), **dict(errors)}
    if dry:
        return counts
    if counts["partners_appended"]:
        try:
            counts["boosted"] = boost_partner_queue()
        except Exception as exc:                                                # noqa: BLE001 - the notes are queued; their order can wait
            counts["errors"][f"boost:{type(exc).__name__}"] = 1
    _record(now, counts, progress, pstatus, worked)
    return counts


def _record(now: datetime, counts: dict[str, Any], progress: dict[str, Any], pstatus: str, worked: list[dict[str, Any]]) -> None:
    """The progress file: this run's bookkeeping (never inside a directive entry). An unreadable copy is kept aside, never merged."""
    if pstatus == "malformed":
        with contextlib.suppress(OSError):
            progress_path().replace(progress_path().with_name(f"{PROGRESS_NAME}.unreadable-{now.astimezone(timezone.utc):%Y%m%dT%H%M%S}"))
        progress = {}
    per = dict(progress.get("directives") or {}) if isinstance(progress.get("directives"), dict) else {}
    stamp = _iso(now)
    for rec in worked:
        old = per.get(rec["zip"]) if isinstance(per.get(rec["zip"]), dict) else {}
        per[rec["zip"]] = {"runs": _num(old.get("runs")) + 1, "last_run": stamp, "market_key": rec["market_key"], "needed": rec["needed"],
                           "verified": rec["after"], "partners_queued": rec.get("partners_queued"),
                           "last_counts": {k: rec[k] for k in ("before", "after", "rounds")}}
    last = {k: v for k, v in counts.items() if k != "worked"}
    try:
        _write_private(progress_path(), {"runs": _num(progress.get("runs")) + 1, "last_run": stamp, "last_counts": last, "directives": per})
    except OSError as exc:
        counts["errors"][f"progress_write:{type(exc).__name__}"] = 1


def run_cycle(now: datetime, *, dry: bool = False, budget_seconds: float = DEFAULT_BUDGET, force: bool = False) -> dict[str, Any]:
    """Work every hungry buyer-blitz directive (the module docstring's THE CYCLE). Counts and codes only; never raises.
    {"skipped": "locked"} when another run holds the run lock."""
    started = _clock()
    try:
        stamp = _aware(now)
        budget = float(budget_seconds)
        if not math.isfinite(budget) or budget <= 0:
            return {"error": "bad_budget"}
        counts = _new_counts(dry)
        entries, status = read_file()
        if status == "malformed":
            counts["malformed_file"] = 1                                        # read as no directives; never rewritten by itself
            return counts
        if not any(_is_blitz(d) and not _closed(d) for d in entries):
            _census(entries, counts)
            return counts                                                       # nothing open: no lock file, no write
        deadline = started + budget
        if dry:
            return _cycle(stamp, counts, dry=True, deadline=deadline, force=force)
        with _run_lock() as mine:
            if not mine:
                return {"skipped": "locked"}
            return _cycle(stamp, counts, dry=False, deadline=deadline, force=force)
    except Exception as exc:                                                    # noqa: BLE001 - the contract: never raises
        return {"error": f"crash:{type(exc).__name__}"}


def exit_code(counts: dict[str, Any]) -> int:
    """--run's exit: 0 when it ran / was locked / had nothing due; 3 when enrich_buyers can't do the round; 1 for anything unexpected."""
    err = str(counts.get("error") or "")
    if err.startswith("enrich_buyers"):
        return 3
    return 1 if err else 0


def summary_line(counts: dict[str, Any]) -> str:
    """The run on one line: counts and codes only (the orchestrator keeps the last line of the output)."""
    if counts.get("skipped"):
        return f"buyer blitz: skipped ({counts['skipped']})"
    if counts.get("error"):
        return f"buyer blitz: error {counts['error']}"
    keys = ("directives", "hungry", "ran", "rounds", "buyers_added", "reached_target", "searches", "filled_email", "filled_phone", "new_rows",
            "partners_appended", "partners_would_append", "recent", "outside_policy", "policy_unreadable", "time_box", "unknown_type",
            "no_zip", "malformed_file", "registry_unreadable", "progress_reset")
    parts = [f"{k} {counts[k]}" for k in keys if counts.get(k)]
    errs = counts.get("errors") or {}
    if errs:
        parts.append("errors " + ", ".join(f"{k} {v}" for k, v in sorted(errs.items())))
    return "buyer blitz" + (" (dry run)" if counts.get("dry") else "") + ": " + (", ".join(parts) or "nothing to do")


def status_doc() -> dict[str, Any]:
    """--status --json: each directive's own fields (no free-text reason) and the progress file's numbers."""
    entries, status = read_file()
    progress, pstatus = read_progress()
    keep = ("type", "zip", "market", "created", "updated", "buyers", "needed", "active", "closed")
    per = progress.get("directives") if isinstance(progress.get("directives"), dict) else {}
    rows = []
    for d in entries:
        row = {k: d.get(k) for k in keep if k in d}
        row["needed"] = target_of(d)
        if _is_blitz(d) and entry_zips(d):
            row["market_key"] = policy_scope(d)[0]
            mine = per.get(entry_zips(d)[0])
            if isinstance(mine, dict):
                row["progress"] = {k: mine.get(k) for k in ("runs", "last_run", "verified", "partners_queued")}
        rows.append(row)
    return {"file": status, "directives": rows, "progress": {"file": pstatus, "runs": progress.get("runs"), "last_run": progress.get("last_run")}}


def _warn(code: str, text: str) -> None:
    print(f"priority_directives: warning {code}: {text}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--add", metavar="ZIP")
    ap.add_argument("--market", default="")
    ap.add_argument("--reason", default="")
    ap.add_argument("--needed", type=int, metavar="N", help=f"with --add: the buyers this directive wants (1-{MAX_NEEDED}; default {NEEDED})")
    ap.add_argument("--close", metavar="ZIP")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--run", action="store_true", help="work the hungry directives now (the capacity orchestrator's call)")
    ap.add_argument("--dry-run", action="store_true", help="with --run: no paid call, nothing written")
    ap.add_argument("--force", action="store_true", help="with --run: ignore the 2-hour pace")
    ap.add_argument("--budget-seconds", type=float, default=DEFAULT_BUDGET, metavar="N", help="with --run: the time box (%(default)s)")
    ap.add_argument("--json", action="store_true", help="--run / --status as JSON")
    args = ap.parse_args(argv)
    if args.needed is not None and not args.add:
        ap.error("--needed goes with --add")
    if args.needed is not None and _whole(args.needed) is None:
        ap.error(f"--needed takes a whole number from 1 to {MAX_NEEDED}")
    if args.add is not None and not re.fullmatch(r"\d{5}", args.add.strip()):
        ap.error("--add takes a 5-digit ZIP, e.g. 43206")
    if (args.dry_run or args.force) and not args.run:
        ap.error("--dry-run and --force go with --run")
    if not (math.isfinite(args.budget_seconds) and args.budget_seconds > 0):
        ap.error("--budget-seconds must be more than 0")
    try:
        if args.add:
            entry = upsert(args.add.strip(), args.market, args.reason, needed=args.needed, reopen=True)
            key, zips, code = policy_scope(entry)
            if key is None:
                _warn(code, "the blitz run skips this directive until its ZIP or city is in a pilot-policy market")
            elif args.add.strip() not in zips:
                _warn("zip_outside_market", f"the ZIP is not placed in the {key} market; only its placed ZIPs are worked")
            elif not listed_in_market(entry, args.add.strip()):
                _warn("zip_not_listed", f"the ZIP is not one of the {key} market's listed ZIPs; kept, and worked as part of {key} by its city")
            boost_partner_queue()
        if args.close:
            close(args.close)
    except (DirectivesUnreadable, TimeoutError) as exc:
        print(f"priority_directives: {exc}", file=sys.stderr)
        return 2
    if args.run:
        with contextlib.suppress(Exception):
            from core.config import load_dotenv                                 # noqa: PLC0415 (the providers' keys; the environment wins)
            load_dotenv()
        counts = run_cycle(datetime.now(timezone.utc), dry=args.dry_run, budget_seconds=args.budget_seconds, force=args.force)
        print(json.dumps(counts, sort_keys=True, default=str) if args.json else summary_line(counts))
        return exit_code(counts)
    if args.status and args.json:
        print(json.dumps(status_doc(), indent=1, sort_keys=True, default=str))
        return 0
    print("\n".join(lines()) or "no active directive")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    raise SystemExit(main())
