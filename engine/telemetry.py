"""Immutable event ledger: one row per send, bounce, opt-out, reply, seller net floor, written offer and escalation.

Why it exists (operator 2026-11-29): the weekly audit could not say "reply rate by state, script, segment" because the data lived in six
JSON files that were rewritten in place. This ledger is APPEND-ONLY SQLite (`data/telemetry.sqlite`, git-ignored, chmod 600): triggers
abort every UPDATE and DELETE, so a past event can never be edited by a bug in a later run. Reports and the brain read aggregates only.

Columns (the operator's list plus three bookkeeping columns):
    event_ts, event_type, deal_id, thread_key, mailbox_id, state, county, channel, script_variant, distress_segment, exit_track, smtp_code
    + detail (a short code, never text), source ("live" | "backfill"), dedupe_key (UNIQUE: the same event written twice is one row).

Privacy: no e-mail address, phone number, person's name, message text or price ever goes in. `thread_key` is a 12-character hash of the
normalised street (`thread_key()`), `detail` holds codes such as "ratio_to_ask=0.83". `deal_id` is the queue item id (it can contain a
street): the file is local, private and git-ignored, and `compact_summary()` (what the brain receives) carries no deal_id and no thread_key.

`record()` never raises and never blocks a send: a ledger failure is counted (`failures()`) and the caller carries on. Setting
WHOLESALE_TELEMETRY=off disables it; WHOLESALE_TELEMETRY_DB points the file somewhere else (tests do, so a test can never write the real ledger).

CLI:  python -m engine.telemetry --report [--days N] [--json] | --backfill [--dry-run] | --verify | --summary
NOT derivable offline: `county` (queue items carry city and ZIP, not county): it stays empty unless the caller's item has one.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
EVENT_TYPES = ("send", "bounce", "opt_out", "reply", "net_floor", "offer", "ready_to_sign", "escalation")
COLUMNS = ("event_ts", "event_type", "deal_id", "thread_key", "mailbox_id", "state", "county", "channel", "script_variant", "distress_segment", "exit_track",
           "smtp_code", "detail", "source", "dedupe_key")
FIELD_MAX = 120
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)")
_lock = threading.Lock()
_failures = {"n": 0, "last": ""}

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_ts TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('send','bounce','opt_out','reply','net_floor','offer','ready_to_sign','escalation')),
    deal_id TEXT, thread_key TEXT, mailbox_id TEXT, state TEXT, county TEXT, channel TEXT, script_variant TEXT, distress_segment TEXT,
    exit_track TEXT, smtp_code TEXT, detail TEXT,
    source TEXT NOT NULL DEFAULT 'live',
    dedupe_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_events_type_ts ON events (event_type, event_ts);
CREATE INDEX IF NOT EXISTS ix_events_thread ON events (thread_key);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'telemetry events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'telemetry events are immutable'); END;
CREATE TABLE IF NOT EXISTS buyer_match (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_ts TEXT NOT NULL,
    event TEXT NOT NULL CHECK (event IN ('shortlist_built','first_contacted','first_reply')),
    deal_id TEXT, shortlist_size INTEGER, contacted INTEGER, replied INTEGER,
    minutes_to_first_contact REAL, minutes_to_first_reply REAL,
    dedupe_key TEXT UNIQUE
);
CREATE TRIGGER IF NOT EXISTS buyer_match_no_update BEFORE UPDATE ON buyer_match BEGIN SELECT RAISE(ABORT, 'telemetry events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS buyer_match_no_delete BEFORE DELETE ON buyer_match BEGIN SELECT RAISE(ABORT, 'telemetry events are immutable'); END;
CREATE TABLE IF NOT EXISTS reply_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_ts TEXT NOT NULL,
    channel TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('ai','ai_redraft','template','human','none')),
    attempts INTEGER, reasons TEXT, deal_id TEXT,
    dedupe_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_reply_outcomes_ts ON reply_outcomes (event_ts);
CREATE TRIGGER IF NOT EXISTS reply_outcomes_no_update BEFORE UPDATE ON reply_outcomes BEGIN SELECT RAISE(ABORT, 'telemetry events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS reply_outcomes_no_delete BEFORE DELETE ON reply_outcomes BEGIN SELECT RAISE(ABORT, 'telemetry events are immutable'); END;
"""
BUYER_MATCH_EVENTS = ("shortlist_built", "first_contacted", "first_reply")
REPLY_SOURCES = ("ai", "ai_redraft", "template", "human", "none")   # v6.8 redraft: who answered an inbound (human = escalated, none = nothing)


# -- location, switch, connection ----------------------------------------------------------------------------------------------------
def db_path() -> Path:
    return Path(os.environ.get("WHOLESALE_TELEMETRY_DB") or ROOT / "data" / "telemetry.sqlite")


def enabled() -> bool:
    return os.environ.get("WHOLESALE_TELEMETRY", "on").strip().lower() not in ("0", "off", "false", "no")


def failures() -> dict[str, Any]:
    return dict(_failures)


def _open(p: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(p), timeout=30)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
    except sqlite3.DatabaseError:
        con.close()
        raise
    return con


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    new = not p.exists()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        con = _open(p)
    except sqlite3.OperationalError:                         # busy / permissions: not damage
        raise
    except sqlite3.DatabaseError as exc:                     # "file is not a database" / malformed: keep it aside, start a fresh ledger, say so loudly
        aside = p.with_name(f"{p.name}.corrupt.{datetime.now(timezone.utc):%Y%m%dT%H%M%S%f}")
        os.replace(p, aside)
        for tail in ("-wal", "-shm"):
            Path(str(p) + tail).unlink(missing_ok=True)
        print(f"telemetry: the ledger was damaged ({type(exc).__name__}); moved to {aside.name} and restarted", file=sys.stderr, flush=True)
        try:
            from engine import push_notify
            push_notify.red("telemetry-ledger", "The event ledger was damaged and has been set aside; a fresh one was started.", episode=aside.name)
        except Exception:                                    # noqa: BLE001 - the alert never stops the writer
            pass
        con = _open(p)
        new = True
    if new:
        try:
            p.chmod(0o600)
        except OSError:
            pass
    return con


def connect_ro(path: Path | None = None) -> sqlite3.Connection | None:
    """A read-only connection for reports and the brain (creates nothing); None when there is no ledger yet."""
    p = Path(path) if path else db_path()
    if not p.exists():
        return None
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return con


# -- canonical property identity (state | county | address | unit) -----------------------------------------------------------------------
# A street alone names different houses in different counties ("100 Main St" is in most of them). Every send stores its identity on the send record
# (`canonical_property_id`, plus parcel_id / geoid when the queue knows them), and every later writer reads it from there, so one deal keeps one key.
_UNIT = re.compile(r"(?i)(?:\s*,)?\s*(?:\b(?:unit|apt|apartment|suite|ste)\.?\s*#?|#)\s*([A-Za-z0-9-]{1,8})\s*$")
_ZIP5 = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")


def split_unit(street: str | None) -> tuple[str, str]:
    """("12 Oak St Unit 2B") -> ("12 Oak St", "2b")."""
    text = str(street or "").strip()
    m = _UNIT.search(text)
    return (text[:m.start()].strip(" ,"), m.group(1).lower()) if m and m.start() else (text, "")


def _word(value: Any) -> str:
    return " ".join(str(value or "").lower().split())


def locality_of(rec: dict[str, Any]) -> dict[str, str]:
    """The parts of a record that say WHERE the street is: county (FIPS or name), ZIP, city."""
    county = _word(rec.get("county_fips") or rec.get("county")).removesuffix(" county").strip()
    m = _ZIP5.match(str(rec.get("zip") or ""))
    return {"county": county, "zip": m.group(1) if m else "", "city": _word(rec.get("city"))}


def canonical_property_id(rec: dict[str, Any] | None, normalize: Any = None) -> str | None:
    """"state|locality|normalized address|unit", locality = county (FIPS or name), else zip:NNNNN, else city:name. None without a state and a street.
    `normalize` is the sender's `normalize_street` (passed in: this module imports nothing of the sender's)."""
    it = rec or {}
    state = _word(it.get("state"))
    street, unit = split_unit(it.get("street") or it.get("address"))
    address = normalize(street) if normalize else _word(street)
    if not re.fullmatch(r"[a-z]{2}", state) or state == "us" or not address:
        return None
    loc = locality_of(it)
    locality = loc["county"] or (f"zip:{loc['zip']}" if loc["zip"] else "") or (f"city:{loc['city']}" if loc["city"] else "")
    return f"{state}|{locality}|{address}|{_word(it.get('unit')) or unit}"


def different_property(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True only when two records that share a street are PROVABLY two different houses: another state, another ZIP, another county, another city or another
    unit, comparing only what both of them state. "Can't tell" is False, so a duplicate guard stays on the careful side."""
    sa, sb = _word(a.get("state")), _word(b.get("state"))
    if len(sa) == 2 and len(sb) == 2 and "us" not in (sa, sb) and sa != sb:
        return True
    ua = _word(a.get("unit")) or split_unit(a.get("street"))[1]
    ub = _word(b.get("unit")) or split_unit(b.get("street"))[1]
    if ua and ub and ua != ub:
        return True
    la, lb = locality_of(a), locality_of(b)
    for part in ("zip", "county", "city"):                   # the most precise part BOTH state decides
        if la[part] and lb[part]:
            return la[part] != lb[part]
    return False


# -- helpers for callers ---------------------------------------------------------------------------------------------------------------
def thread_key(normalized_street: str | None, canonical: str | None = None) -> str | None:
    """A stable, non-reversible handle for a house's thread. With a canonical property id (state|county|address|unit) the key names that house only; without
    one (records written before 2026-12-02) it is the street-only key those events already carry, so their sends and replies still join."""
    if canonical:
        return "c:" + hashlib.sha1(_word(canonical).encode("utf-8")).hexdigest()[:12]
    text = _word(normalized_street)
    return ("t:" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]) if text else None


def mid_key(message_id: str | None) -> str | None:
    text = str(message_id or "").strip().strip("<>").lower()
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16] if text else None


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    text = _PHONE.sub("<phone>", _EMAIL.sub("<email>", text))
    return text[:FIELD_MAX]


def _iso(ts: datetime | str | None) -> str:
    if isinstance(ts, str) and ts.strip():                     # any ISO form ("...Z", "...+00:00", naive = UTC) becomes one form, so string order is time order
        try:
            ts = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        except ValueError:
            return ts.strip()[:40]
    dt = ts if isinstance(ts, datetime) else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def segment_of(item: dict[str, Any] | None) -> str | None:
    """The distress segment of a queue item: the sniper's signals (BOM / DROP / STALE), else its source, else the buyer track."""
    it = item or {}
    sig = (it.get("sniper") or {}).get("signals") if isinstance(it.get("sniper"), dict) else None
    if sig:
        return "+".join(str(s) for s in sig)
    if it.get("track") == "partner":
        return "buyer"
    return _clean(it.get("distress_segment") or it.get("source"))


def variant_of(item: dict[str, Any] | None, default: str = "opener") -> str:
    it = item or {}
    if it.get("kind"):
        return str(it["kind"])
    return "partner_note" if it.get("track") == "partner" else default


def exit_of(item: dict[str, Any] | None) -> str | None:
    it = item or {}
    return _clean(it.get("exit_track") or it.get("exit_track_hint"))


def fields_from_item(item: dict[str, Any] | None, *, normalized_street: str | None = None) -> dict[str, Any]:
    """deal_id / thread_key / state / county / segment / variant / exit track of a queue item or send record, in one dict for `record(**...)`."""
    it = item or {}
    return {"deal_id": it.get("id") or it.get("item"),
            "thread_key": thread_key(normalized_street if normalized_street is not None else it.get("street_key") or it.get("street"), it.get("canonical_property_id")),
            "state": it.get("state"), "county": it.get("county"), "distress_segment": segment_of(it), "script_variant": variant_of(it), "exit_track": exit_of(it)}


# -- writing -----------------------------------------------------------------------------------------------------------------------------
def record(event_type: str, *, event_ts: datetime | str | None = None, deal_id: Any = None, thread_key: str | None = None, mailbox_id: Any = None, state: Any = None,
           county: Any = None, channel: Any = None, script_variant: Any = None, distress_segment: Any = None, exit_track: Any = None, smtp_code: Any = None,
           detail: Any = None, source: str = "live", dedupe: str | None = None, path: Path | None = None) -> int | None:
    """Append one event. Returns the row id, or None when it was a duplicate, disabled or failed. NEVER raises."""
    try:
        if not enabled() or event_type not in EVENT_TYPES:
            return None
        row = {"event_ts": _iso(event_ts), "event_type": event_type, "deal_id": _clean(deal_id), "thread_key": _clean(thread_key), "mailbox_id": _clean(mailbox_id),
               "state": (_clean(state) or "").upper() or None, "county": _clean(county), "channel": _clean(channel), "script_variant": _clean(script_variant),
               "distress_segment": _clean(distress_segment), "exit_track": _clean(exit_track), "smtp_code": _clean(smtp_code), "detail": _clean(detail),
               "source": "backfill" if source == "backfill" else "live", "dedupe_key": _clean(dedupe)}
        with _lock:
            con = connect(path)
            try:
                names = list(COLUMNS)
                cur = con.execute(f"INSERT OR IGNORE INTO events ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})", [row[n] for n in names])
                con.commit()
                return int(cur.lastrowid) if cur.rowcount else None
            finally:
                con.close()
    except Exception as exc:                                    # noqa: BLE001 - a ledger problem must never stop a send, a poll or a reply
        _failures["n"] += 1
        _failures["last"] = type(exc).__name__
        return None


def record_buyer_match(event: str, *, deal_id: Any, shortlist_size: int | None = None, contacted: int | None = None, replied: int | None = None,
                       minutes_to_first_contact: float | None = None, minutes_to_first_reply: float | None = None,
                       event_ts: datetime | str | None = None, dedupe: str | None = None, path: Path | None = None) -> int | None:
    """v6.5: one buyer-match event (counts and minutes only: no buyer name, e-mail, phone or address). NEVER raises."""
    try:
        if not enabled() or event not in BUYER_MATCH_EVENTS:
            return None
        num = lambda v: None if v is None else round(float(v), 1)          # noqa: E731
        row = (_iso(event_ts), event, _clean(deal_id), shortlist_size, contacted, replied, num(minutes_to_first_contact),
               num(minutes_to_first_reply), _clean(dedupe))
        with _lock:
            con = connect(path)
            try:
                cur = con.execute("INSERT OR IGNORE INTO buyer_match (event_ts, event, deal_id, shortlist_size, contacted, replied, "
                                  "minutes_to_first_contact, minutes_to_first_reply, dedupe_key) VALUES (?,?,?,?,?,?,?,?,?)", row)
                con.commit()
                return int(cur.lastrowid) if cur.rowcount else None
            finally:
                con.close()
    except Exception as exc:                                    # noqa: BLE001
        _failures["n"] += 1
        _failures["last"] = type(exc).__name__
        return None


def record_reply_outcome(channel: str, source: str, *, attempts: int = 0, reasons: Iterable[str] = (), deal_id: Any = None,
                         event_ts: datetime | str | None = None, dedupe: str | None = None, path: Path | None = None) -> int | None:
    """v6.8 redraft: how one inbound reply was answered (channel, source, redraft attempts, refusal reason CODES). No text. NEVER raises."""
    try:
        if not enabled() or source not in REPLY_SOURCES:
            return None
        codes = ",".join(sorted({re.sub(r"[^a-z0-9_]", "", str(r).lower())[:40] for r in reasons if r}))[:FIELD_MAX] or None
        row = (_iso(event_ts), _clean(channel) or "unknown", source, int(attempts or 0), codes, _clean(deal_id), _clean(dedupe))
        with _lock:
            con = connect(path)
            try:
                cur = con.execute("INSERT OR IGNORE INTO reply_outcomes (event_ts, channel, source, attempts, reasons, deal_id, dedupe_key) "
                                  "VALUES (?,?,?,?,?,?,?)", row)
                con.commit()
                return int(cur.lastrowid) if cur.rowcount else None
            finally:
                con.close()
    except Exception as exc:                                    # noqa: BLE001
        _failures["n"] += 1
        _failures["last"] = type(exc).__name__
        return None


def reply_outcomes_since(since: datetime, path: Path | None = None) -> list[dict[str, Any]]:
    """v6.8 redraft: reply outcome rows since `since` (read-only; [] when there is no ledger or no table yet)."""
    try:
        con = connect_ro(path)
    except sqlite3.Error:
        return []
    if con is None:
        return []
    try:
        return [dict(r) for r in con.execute("SELECT event_ts, channel, source, attempts, reasons, dedupe_key FROM reply_outcomes "
                                             "WHERE event_ts>=?", (_iso(since),))]
    except sqlite3.Error:
        return []
    finally:
        con.close()


ANSWERED_SOURCES = ("ai", "ai_redraft", "template")


def final_outcomes(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """v7.3 (Dec 12: stuck rate 13.5%, texts counted twice): one row per inbound message. A message recorded "human" / "none" on its first
    pass and answered on a later pass (redraft sweep, SLA re-drive) has one row per source; keep the answered one, else the latest. Rows with
    no message key are kept as they are."""
    best: dict[str, dict[str, Any]] = {}
    loose: list[dict[str, Any]] = []
    for row in rows:
        key = str(row.get("dedupe_key") or "")
        src = str(row.get("source") or "")
        if not key:
            loose.append(row)
            continue
        msg = key[:-(len(src) + 1)] if src and key.endswith(":" + src) else key
        have = best.get(msg)
        rank = (row.get("source") in ANSWERED_SOURCES, str(row.get("event_ts") or ""))
        if have is None or rank > (have.get("source") in ANSWERED_SOURCES, str(have.get("event_ts") or "")):
            best[msg] = row
    return [*best.values(), *loose]


# -- reading -----------------------------------------------------------------------------------------------------------------------------
def _since(days: int | None) -> str:
    return _iso(datetime.now(timezone.utc) - timedelta(days=days)) if days else "0000"


def _pct(n: int, d: int) -> float | None:
    return round(100.0 * n / d, 1) if d else None


def _rows(con: sqlite3.Connection, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
    return list(con.execute(sql, list(args)))


def _by_first_send(con: sqlite3.Connection, dim: str, since: str) -> list[dict[str, Any]]:
    """Per first-send dimension: threads written to, threads that replied, hard bounces, opt-outs, escalations and offers on those threads."""
    sql = f"""
    WITH first_send AS (
        SELECT * FROM (SELECT thread_key, {dim} AS dim, ROW_NUMBER() OVER (PARTITION BY thread_key ORDER BY event_ts, id) AS rn
                       FROM events WHERE event_type='send' AND thread_key IS NOT NULL AND event_ts >= ?) WHERE rn = 1),
    seen AS (SELECT thread_key,
                    MAX(event_type='reply') AS replied, MAX(event_type='bounce') AS bounced, MAX(event_type='opt_out') AS opted_out,
                    MAX(event_type='ready_to_sign') AS ready, MAX(event_type='offer') AS offered, MAX(event_type='net_floor') AS floor
             FROM events WHERE thread_key IS NOT NULL GROUP BY thread_key)
    SELECT COALESCE(f.dim, '(none)') AS dim, COUNT(*) AS threads, SUM(COALESCE(s.replied,0)) AS replied, SUM(COALESCE(s.bounced,0)) AS bounced,
           SUM(COALESCE(s.opted_out,0)) AS opted_out, SUM(COALESCE(s.ready,0)) AS ready_to_sign, SUM(COALESCE(s.offered,0)) AS offered, SUM(COALESCE(s.floor,0)) AS net_floor
    FROM first_send f LEFT JOIN seen s USING (thread_key) GROUP BY dim ORDER BY threads DESC, dim"""
    out = []
    for r in _rows(con, sql, [since]):
        d = dict(r)
        d["reply_pct"] = _pct(int(d["replied"] or 0), int(d["threads"] or 0))
        d["bounce_pct"] = _pct(int(d["bounced"] or 0), int(d["threads"] or 0))
        out.append(d)
    return out


def report(days: int | None = 30, path: Path | None = None) -> dict[str, Any]:
    """Aggregates only. Missing ledger = zeros (and nothing is created)."""
    con = connect_ro(path)
    if con is None:
        return {"days": days, "since": _since(days), "first_event": None, "last_event": None, "events_total": 0, "backfilled": 0, "totals": {}, "sends": 0, "by_mailbox": [],
                "bounce_codes": [], "dims": {d: [] for d in ("state", "script_variant", "distress_segment", "exit_track", "mailbox_id", "channel")}, "daily": [],
                "write_failures": failures()}
    try:
        since = _since(days)
        totals = {r["event_type"]: r["n"] for r in _rows(con, "SELECT event_type, COUNT(*) n FROM events WHERE event_ts >= ? GROUP BY event_type", [since])}
        span = _rows(con, "SELECT MIN(event_ts) a, MAX(event_ts) b, COUNT(*) n, SUM(source='backfill') bf FROM events")[0]
        daily = [dict(r) for r in _rows(con, "SELECT substr(event_ts,1,10) day, event_type, COUNT(*) n FROM events WHERE event_ts >= ? GROUP BY day, event_type ORDER BY day", [since])]
        codes = [dict(r) for r in _rows(con, "SELECT COALESCE(smtp_code,'(none)') code, COUNT(*) n FROM events WHERE event_type='bounce' AND event_ts >= ? GROUP BY code ORDER BY n DESC LIMIT 12", [since])]
        sends_by_mailbox = [dict(r) for r in _rows(con, "SELECT COALESCE(mailbox_id,'(none)') mailbox, COUNT(*) sends FROM events WHERE event_type='send' AND event_ts >= ? GROUP BY mailbox ORDER BY sends DESC", [since])]
        bounce_by_mailbox = {r["mailbox"]: r["n"] for r in _rows(con, "SELECT COALESCE(mailbox_id,'(none)') mailbox, COUNT(*) n FROM events WHERE event_type='bounce' AND event_ts >= ? GROUP BY mailbox", [since])}
        for r in sends_by_mailbox:
            r["bounces"] = int(bounce_by_mailbox.get(r["mailbox"], 0))
            r["bounce_pct"] = _pct(r["bounces"], r["sends"])
        dims = {d: _by_first_send(con, d, since) for d in ("state", "script_variant", "distress_segment", "exit_track", "mailbox_id", "channel")}
        sends = int(totals.get("send", 0))
        return {"days": days, "since": since, "first_event": span["a"], "last_event": span["b"], "events_total": int(span["n"] or 0), "backfilled": int(span["bf"] or 0),
                "totals": totals, "sends": sends, "by_mailbox": sends_by_mailbox, "bounce_codes": codes, "dims": dims, "daily": daily, "write_failures": failures()}
    finally:
        con.close()


def render_report(rep: dict[str, Any]) -> str:
    lines = [f"TELEMETRY REPORT  last {rep['days']} days  (ledger {rep['first_event'] or 'empty'} .. {rep['last_event'] or 'empty'}; {rep['events_total']} events, {rep['backfilled']} backfilled)", ""]
    lines.append("EVENTS: " + (", ".join(f"{k}={v}" for k, v in sorted(rep["totals"].items())) or "none"))
    lines.append("")
    head = f"{'':<22}{'threads':>8}{'replied':>8}{'reply%':>8}{'bounced':>8}{'opt-out':>8}{'floor':>6}{'offer':>6}{'r2sign':>7}"
    for name, rows in rep["dims"].items():
        lines += [f"BY FIRST-SEND {name.upper()}", head]
        for r in rows[:14]:
            lines.append(f"{str(r['dim'])[:21]:<22}{r['threads']:>8}{r['replied']:>8}{(r['reply_pct'] if r['reply_pct'] is not None else '-'):>8}{r['bounced']:>8}{r['opted_out']:>8}"
                         f"{r['net_floor']:>6}{r['offered']:>6}{r['ready_to_sign']:>7}")
        lines.append("")
    lines += ["SENDS AND BOUNCES BY MAILBOX", f"{'mailbox':<22}{'sends':>8}{'bounces':>8}{'bounce%':>8}"]
    lines += [f"{str(r['mailbox'])[:21]:<22}{r['sends']:>8}{r['bounces']:>8}{(r['bounce_pct'] if r['bounce_pct'] is not None else '-'):>8}" for r in rep["by_mailbox"]]
    lines += ["", "BOUNCE CODES: " + (", ".join(f"{r['code']}={r['n']}" for r in rep["bounce_codes"]) or "none")]
    per_day: dict[str, dict[str, int]] = {}
    for r in rep["daily"]:
        per_day.setdefault(r["day"], {})[r["event_type"]] = r["n"]
    lines += ["", "PER DAY (send / reply / bounce / opt_out)"]
    lines += [f"  {d}: {v.get('send', 0)} / {v.get('reply', 0)} / {v.get('bounce', 0)} / {v.get('opt_out', 0)}" for d, v in sorted(per_day.items())[-14:]]
    if rep["write_failures"]["n"]:
        lines.append(f"\nWRITE FAILURES this process: {rep['write_failures']['n']} ({rep['write_failures']['last']})")
    return "\n".join(lines)


def compact_summary(days: int = 7, path: Path | None = None, max_chars: int = 4500) -> dict[str, Any]:
    """What the weekly audit receives: counts and rates only (no deal_id, no thread_key, no codes beyond SMTP status codes), trimmed to `max_chars` of JSON."""
    rep = report(days, path)
    def slim(rows: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
        return [{"k": r["dim"], "n": r["threads"], "rep": r["replied"], "rep%": r["reply_pct"], "bnc": r["bounced"], "out": r["opted_out"], "floor": r["net_floor"], "offer": r["offered"],
                 "sign": r["ready_to_sign"]} for r in rows[:n]]
    out: dict[str, Any] = {"window_days": days, "events": rep["totals"], "ledger_first": rep["first_event"], "ledger_events": rep["events_total"], "backfilled_events": rep["backfilled"],
                           "by_state": slim(rep["dims"]["state"], 10), "by_script": slim(rep["dims"]["script_variant"], 8), "by_segment": slim(rep["dims"]["distress_segment"], 8),
                           "by_exit_track": slim(rep["dims"]["exit_track"], 5), "by_channel": slim(rep["dims"]["channel"], 4),
                           "by_mailbox": [{"k": r["mailbox"], "sends": r["sends"], "bnc": r["bounces"], "bnc%": r["bounce_pct"]} for r in rep["by_mailbox"][:6]],
                           "bounce_codes": {r["code"]: r["n"] for r in rep["bounce_codes"][:6]},
                           "note": "reply% = threads with a reply / threads first written to in the window; counts are threads not messages; county is not recorded"}
    text = json.dumps(out, separators=(",", ":"))
    lists = ("by_segment", "by_script", "by_state", "by_mailbox", "by_channel", "by_exit_track")
    while len(text) > max_chars:                              # shed the longest list first, then the optional keys: always valid JSON
        longest = max(lists, key=lambda k: len(out.get(k) or []))
        if out.get(longest):
            out[longest] = out[longest][:-1]
        else:
            for key in ("note", "bounce_codes", "ledger_first", "backfilled_events", "ledger_events"):
                if key in out:
                    del out[key]
                    break
            else:
                break
        text = json.dumps(out, separators=(",", ":"))
    return out


# -- the one-screen mailbox table (used by the sender's --status and the Mac watchdog's --status) ------------------------------------------
TABLE_COLUMNS = (("mailbox", "mailbox"), ("last_auth_read_ok", "last_auth_read_ok"), ("last_smtp_accept", "last_smtp_accept"), ("bounce7", "7d_hard_bounce_%"),
                 ("sent_cap", "sent/cap"), ("eligible", "eligible"), ("held", "held"), ("ambiguous", "ambiguous"), ("writer_host", "writer_host"), ("health", "health"))


def render_mailbox_table(rows: list[dict[str, Any]]) -> str:
    """One aligned line per mailbox. A value that is unknown prints as "-"."""
    def cell(row: dict[str, Any], key: str) -> str:
        value = row.get(key)
        return "-" if value is None or value == "" else str(value)

    widths = [max([len(title)] + [len(cell(r, key)) for r in rows]) for key, title in TABLE_COLUMNS]
    lines = [" | ".join(title.ljust(w) for (_k, title), w in zip(TABLE_COLUMNS, widths)),
             "-+-".join("-" * w for w in widths)]
    lines += [" | ".join(cell(r, key).ljust(w) for (key, _t), w in zip(TABLE_COLUMNS, widths)) for r in rows]
    return "\n".join(line.rstrip() for line in lines)


# -- backfill: only what the existing state files can honestly say -----------------------------------------------------------------------
def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def backfill(drops: Path | None = None, *, dry_run: bool = False, path: Path | None = None, normalize: Any = None) -> dict[str, int]:
    """Infer events from the sender's state (sends, bounce events, do-not-contact count), the send log (replies we sent), the approvals file (scenarios) and the reply
    engine's event log. Idempotent: every event has a dedupe key. `normalize` is `national_autopilot.normalize_street` (passed in to avoid an import cycle)."""
    drops = Path(drops or os.environ.get("NATIONAL_AUTOPILOT_DROPS") or ROOT / "data" / "overnight_drops")
    norm = normalize or (lambda s: " ".join(str(s or "").lower().split()))
    counts: dict[str, int] = {}

    def put(kind: str, **kw: Any) -> None:
        counts[kind] = counts.get(kind, 0) + 1
        if not dry_run:
            record(kind, source="backfill", path=path, **kw)

    state = _load(drops / "national_send_state.json") or {}
    queue = _load(drops / "national_send_queue.json") or {}
    pq = _load(drops / "partner_outreach_queue.json") or {}
    items: dict[str, dict[str, Any]] = {}
    for q in (queue, pq):
        for it in (q if isinstance(q, list) else (q.get("items") or q.get("queue") or [])):
            if isinstance(it, dict) and it.get("id"):
                items[str(it["id"])] = it
    for rec in state.get("sends") or []:
        if rec.get("status") not in ("sent", "bounced_hard", "bounced_block", "bounced_soft") and not str(rec.get("status", "")).startswith("bounced"):
            continue
        it = items.get(str(rec.get("item") or "")) or rec
        base = fields_from_item({**it, "state": rec.get("state") or it.get("state"), "id": rec.get("item") or it.get("id"), "kind": rec.get("kind") or it.get("kind"),
                                 "track": rec.get("track") or it.get("track"), "canonical_property_id": rec.get("canonical_property_id")},
                                normalized_street=norm(rec.get("street") or it.get("street")))
        put("send", event_ts=rec.get("timestamp"), mailbox_id=rec.get("account") or "primary", channel="email", dedupe=f"send:{mid_key(rec.get('message_id')) or rec.get('item')}", **base)
    for ev in state.get("bounce_events") or []:
        match = next((r for r in reversed(state.get("sends") or []) if str(r.get("to") or "").lower() == str(ev.get("email") or "").lower()), {})
        it = items.get(str(match.get("item") or "")) or match
        put("bounce", event_ts=ev.get("ts"), mailbox_id=ev.get("account") or match.get("account"), state=match.get("state") or it.get("state"), channel="email",
            thread_key=thread_key(norm(match.get("street") or it.get("street")), match.get("canonical_property_id")), deal_id=match.get("item"), smtp_code=ev.get("code"),
            detail=f"kind={ev.get('kind')}",
            script_variant=variant_of({**it, "kind": match.get("kind")}), distress_segment=segment_of(it), exit_track=exit_of(it),
            dedupe=f"bounce:{hashlib.sha1(str(ev.get('email')).encode()).hexdigest()[:12]}:{ev.get('kind')}")
    log_raw = _load(drops / "chat3_send_log.json") or {}
    for s in (log_raw.get("sends") or []) if isinstance(log_raw, dict) else []:
        if s.get("kind") == "reply" and s.get("message_id"):
            put("send", event_ts=s.get("timestamp"), mailbox_id=s.get("account"), state=s.get("state"), channel="email", script_variant=f"reply:{s.get('scenario') or 'manual'}",
                thread_key=thread_key(norm(s.get("street"))), distress_segment=("buyer" if s.get("track") == "partner" else None), dedupe=f"send:{mid_key(s.get('message_id'))}")
    appr = _load(drops / "pending_reply_approvals.json") or {}
    for a in (appr.get("items") if isinstance(appr, dict) else appr) or []:
        if not isinstance(a, dict):
            continue
        tk, mb, st_ = thread_key(norm(a.get("street"))), a.get("mailbox"), a.get("state")
        mk = mid_key(a.get("message_id")) or f"a{a.get('id')}"
        put("reply", event_ts=a.get("date"), thread_key=tk, mailbox_id=mb, state=st_, channel="email", detail=f"scenario={a.get('scenario')}", dedupe=f"reply:{mk}")
        if a.get("scenario") == "PRICE_FLOOR":
            put("net_floor", event_ts=a.get("date"), thread_key=tk, mailbox_id=mb, state=st_, channel="email", detail="scenario=PRICE_FLOOR", dedupe=f"floor:{mk}")
        if a.get("scenario") == "OPT_OUT":
            put("opt_out", event_ts=a.get("date"), thread_key=tk, mailbox_id=mb, state=st_, channel="email", detail="scenario=OPT_OUT", dedupe=f"optout:{mk}")
    neg = _load(drops / "auto_negotiator_state.json") or {}
    for i, e in enumerate(neg.get("ai_events") or []):
        tk, mb = thread_key(norm(e.get("street"))), e.get("mailbox")
        act = str(e.get("action") or "")
        kind = {"ready_to_sign": "ready_to_sign", "call_required": "escalation", "thin_deal": "escalation", "review": "escalation", "stopped": "opt_out"}.get(act)
        if kind is None and act == "sent" and e.get("numbers"):
            kind = "offer"
        if kind:
            put(kind, event_ts=e.get("ts"), thread_key=tk, mailbox_id=mb, channel="email", detail=f"ai:{act}:{e.get('intent')}"[:FIELD_MAX], dedupe=f"ai:{e.get('ts')}:{act}:{tk}")
    return counts


def verify_immutable(path: Path | None = None) -> dict[str, bool]:
    """Try to change and delete a row in a throwaway copy of the schema (never the real data) and report that both were refused."""
    con = sqlite3.connect(":memory:")
    con.executescript(SCHEMA)
    con.execute("INSERT INTO events (event_ts, event_type) VALUES ('2026-01-01T00:00:00Z','send')")
    res = {}
    for name, sql in (("update_refused", "UPDATE events SET state='NJ'"), ("delete_refused", "DELETE FROM events")):
        try:
            con.execute(sql)
            res[name] = False
        except sqlite3.DatabaseError:
            res[name] = True
    con.close()
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Immutable event ledger")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--summary", action="store_true", help="the compact JSON the weekly audit receives")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if args.verify:
        res = verify_immutable()
        print(json.dumps(res))
        return 0 if all(res.values()) else 1
    if args.backfill:
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import national_autopilot as na                      # noqa: PLC0415
            norm = na.normalize_street
        except Exception:                                        # noqa: BLE001
            norm = None
        counts = backfill(dry_run=args.dry_run, normalize=norm)
        print(("DRY RUN, nothing written: " if args.dry_run else "backfilled (idempotent): ") + json.dumps(counts))
    if args.summary:
        print(json.dumps(compact_summary(args.days), indent=1))
    if args.report or not (args.backfill or args.summary):
        rep = report(args.days)
        print(json.dumps(rep, indent=1) if args.json else render_report(rep))
    return 0


def evaluate_hourly_invariants(now: datetime | None = None, *, root: Path = ROOT, **kwargs: Any) -> list[tuple[str, str]]:
    """Leaf-safe wrapper around engine.watchdog_invariants.evaluate_hourly_invariants for watchdog processes."""
    import importlib
    mod = importlib.import_module("engine.watchdog_invariants")
    return mod.evaluate_hourly_invariants(now, root=root, **kwargs)


if __name__ == "__main__":
    raise SystemExit(main())
