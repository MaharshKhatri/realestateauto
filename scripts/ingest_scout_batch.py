#!/usr/bin/env python3
"""Overnight scout-batch ingester: research drops in, a verified sealed-note file and an audit report out (2026-11-19).

A second Claude session (the overnight national scout) writes research JSON into ``data/overnight_drops/`` (git-ignored: it
holds negotiating numbers and business contacts). This script re-checks every item deterministically and writes

* ``note_overnight.json``: a JSON list of sealed-note items for the desk, the buyers' ``firm_target`` items first, then the
  deals' ``upsert_lead`` items (the exact shape ``engine/lead_seed.py::upsert_lead`` accepts), and
* ``ingest_report.md``: the audit report (also printed): counts, one row per item with a short label, PASS / FAIL, the exact
  reasons for every failure (ROI, spread and buyer_max included), warnings and what could not be checked.

    python scripts/ingest_scout_batch.py [--dir data/overnight_drops] [--out data/overnight_drops/note_overnight.json]
        [--report data/overnight_drops/ingest_report.md] [--dry-run] [--no-dns] [--db PATH | --no-db]

Nothing is sent, nothing is written to the database (it is opened read-only for the duplicate checks) and no network call is
made except the DNS lookups of ``cold_guard.dead_domain`` (skip them with ``--no-dns``). Exit code 0 always, except 2 when the
input directory is missing or a ``*.json`` file cannot be parsed. Running twice gives identical output (no timestamps; the
files are read in name order). Files named ``note_*`` / ``ingest_report*`` and the ``--out`` file itself are never read back.

Two schemas, told apart by file name (``deals_batch*.json`` / ``buyers_batch*.json``) or by content (a top-level list whose
items carry deal keys or buyer keys, or an object ``{"deals": [...]}`` / ``{"buyers": [...]}`` / both):

DEALS (``deals_batch1.json``). Required: address, city, state (or a ZIP that names it), zip (5 digits), county, ask, arv,
rehab, and max_offer or offer. Unknown keys are ignored with a warning; a missing required key rejects the item.

    {"deals": [{
      "address": "1234 Palm Ave", "city": "Tampa", "state": "FL", "zip": "33605", "county": "Hillsborough",
      "ask": 215000, "mls_number": "T3500001", "arv": 330000, "rehab": 45000,
      "max_offer": 150000, "offer": 170000, "fee": 20000,
      "sqft": 1450, "beds": 3, "baths": 2, "year_built": 1962, "taxes": 3800, "units": 1, "vacant": true, "dom": 95,
      "flood": 3, "agent_name": "Pat Example", "agent_email": "pat@brokerage.example", "agent_phone": "(813) 555-0100",
      "risk_flags": ["septic"], "source_url": "https://example.com/listing/1", "notes": "estate sale, as-is",
      "human_only": false, "comps": 4}]}

``max_offer`` is the price the operator would pay the seller; ``offer`` is the all-in price the end buyer pays (contract +
operator fee); ``fee`` is the CEILING of our fee (the waterfall never exceeds it). ``comps`` (a count or a list) is optional
and is needed when arv > 1.6 x ask.

FEE WATERFALL (operator 2026-11-19): the fee is the HIGHEST of $25,000 / $20,000 / $15,000 / $10,000 / $5,000 (never above
the deal's own ``fee``) at which the end buyer, paying ``max_offer`` + fee, still clears ROI >= 18% and the ARV-scaled profit
floor ($20K below $200K ARV, $25K below $300K, $35K below $500K, $45K above; config/state_profiles.yaml ``deal_floors``).
A deal where not even the minimum fee (``--min-spread``, default 5,000) clears is rejected as ``fee_below_floor``. The chosen
tier is written on the note line ("fee tier $X") of the sealed-note item, never into an e-mail.

CASH-SPEC TIER: a deal that clears every floor but rests on thin evidence (fewer than 3 comps, or no sqft; or the scout's
own gate_status says PASS_CASH_SPEC) is accepted as ``PASS_CASH_SPEC``: the item carries ``human_only: true``,
``skip_direct_offer: true`` and the risk flag ``cash_buyer_only`` (engine/offer_math.firm_offer refuses any number on it):
cash buyers only, never auto-offered.

BUYERS (``buyers_batch1.json``). Required: name, and an e-mail or a phone (a buyer with no usable e-mail needs an org).

    {"buyers": [{
      "name": "Jordan Example", "org": "Example Home Buyers LLC", "email": "jordan@examplehomebuyers.example",
      "phone": "(732) 555-0111", "state": "NJ", "county": "Middlesex", "counties": ["Union", "Essex"],
      "kind": "flipper", "price_band": "$250K-$600K", "source_url": "https://example.com/about", "notes": "cash, as-is"}]}

``kind`` is flipper (default), investor_agent or investor_friendly_broker. ``notes`` is accepted but not carried into the
note (the firm_target path has no notes field). Nothing is invented: no org, no e-mail, no state is made up for a buyer
(a missing state is NJ, the desk's home market, and says so as a warning).

DEAL RULES (every one is a rejection): ``engine.state_rules.verify_deal`` (ARV, rehab, carry, the end-buyer's ROI >= 18% and
ARV-scaled profit floor, the descending fee waterfall; a blocked or unsupported state auto-rejects); no agent contact at all (an agent
e-mail that passes the screen below, or a valid phone, is required); a duplicate of an earlier accepted item in the batch
(same normalized street + ZIP); a duplicate of a lead already in the database (``duplicate_of_existing``); an ask of zero or
above the market cap (``clone.max_ask`` in config/settings.yaml, 900,000, the same ceiling the desk's opener ranking uses); a
state outside the supported list, a state text that does not normalize, or a ZIP that maps to no state the desk operates in;
a rehab of zero or below (or missing: "rehab missing"); a risk flag CONTAINING do_not_contact, do_not_call, hard_pass or
no_contact. The duplicate key is the street WITH its unit ("100 Main St, Unit 4B"), so two units are two leads.

The report never repeats a string the scout wrote (reasons and warnings are fixed texts; the only echo is the short plain-
character item label) and scrubs any e-mail or phone shape from the whole text.

E-MAIL SCREEN (deals' agent e-mail and buyers' e-mail): a valid address; not a role / relay / retired-brand address
(``cold_guard.risky_address``: info@ office@ admin@ sales@ ..., *.leadrouter.com, aol.com, coldwellbankermoves.com, cbmoves.com
...); not a bounced address (``agent_outreach.bounced_emails``, with a database); a mail server in DNS
(``cold_guard.dead_domain``; "can't tell" never rejects); with a database, also the stop signals: a firm target that is
OPTED_OUT / LOST or flagged do_not_cold_email, a recent ``delivery_delayed`` address, a quarantined ``dead_domains`` domain and an
e-mail in ``mail_suppressions``. A fax-labelled agent phone is dropped. A failing deal e-mail is dropped and the item annotated: the deal
stays accepted when a valid phone remains. A failing buyer e-mail is dropped the same way; the buyer stays when a valid phone
and an org remain, else it is rejected.

THE DATABASE IS A COPY: the Mac's wholesaling.db is stale after the handoff to the cloud desk. The report prints the file's
modification time and age; a copy older than 2 days marks the live-lead duplicate check NOT performed and warns loudly.

human_only: EVERY accepted deal is ``human_only: true`` (no automatic send of any kind), whatever the batch says (2026-11-19:
the velocity-eligible exception is gone; an out-of-state deal is never automatic). A batch ``"human_only": false`` is ignored
with a warning. A deal in a state whose profile has ``outreach_cleared: false`` (everything but NJ and NY today: NC GA OH IN TX
FL PA) says so in its note text ("outreach_cleared false"); NC adds "market the contract only".
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_DIR = ROOT / "data" / "overnight_drops"
DEFAULT_DB = ROOT / "wholesaling.db"

# the overnight scout's second-sprint field names -> the names this script reads (2026-11-19)
DEAL_ALIASES = {"list_price": "ask", "est_rehab": "rehab", "max_seller_offer": "max_offer", "target_wholesale_fee": "fee",
                "annual_tax": "taxes"}
BUYER_ALIASES = {"company": "org"}


def _aliased(d: Any, aliases: dict[str, str]) -> Any:
    if not isinstance(d, dict):
        return d
    out = dict(d)
    for old, new in aliases.items():
        if old in out and out.get(new) in (None, ""):
            out[new] = out[old]
    return out


DEAL_KEYS = {"address", "city", "state", "zip", "county", "ask", "mls_number", "arv", "rehab", "max_offer", "offer", "fee",
             "sqft", "beds", "baths", "year_built", "taxes", "units", "vacant", "dom", "flood", "agent_name", "agent_email",
             "agent_phone", "risk_flags", "source_url", "notes", "human_only", "comps", "gate_status", "verified", "max_seller_offer",
             "source_observed_at", "source_updated_at", "source_type", "verification_method", "verification_status", *DEAL_ALIASES}
BUYER_KEYS = {"company", "name", "org", "email", "phone", "state", "county", "counties", "kind", "price_band", "source_url", "notes"}
DEAL_HINT_KEYS = {"address", "ask", "arv", "rehab", "mls_number", "max_offer", "list_price"}
BUYER_KINDS = ("flipper", "investor_agent", "investor_friendly_broker")
# active cash buyers the scout labels by business type: filed as flippers (2026-11-19, operator). buy_and_hold and landlord
# stay separate (they are not rehab buyers) and are still rejected as a kind.
KIND_MAP = {"we_buy_houses": "flipper", "builder": "flipper", "spec_builder": "flipper"}
# A risk flag blocks contact when any of these words is inside it ("do_not_contact_seller", "hard_pass_owner", ...), whether
# the scout wrote underscores, spaces or nothing at all ("donotcall").
BLOCKING_FLAG_WORDS = ("do_not_contact", "do_not_call", "hard_pass", "no_contact")
BLOCKING_FLAGS = set(BLOCKING_FLAG_WORDS)                # kept for older callers
STALE_DB_DAYS = 2.0                                      # a database copy older than this is a stale view of the desk
DELAY_DAYS = 14                                          # cold_guard.delayed: no cold follow-up for 14 days
# fixed reason texts: nothing the scout wrote is ever repeated in a reason or a warning
_US_STATES = {
    "AL": "ALABAMA", "AK": "ALASKA", "AZ": "ARIZONA", "AR": "ARKANSAS", "CA": "CALIFORNIA", "CO": "COLORADO",
    "CT": "CONNECTICUT", "DE": "DELAWARE", "DC": "DISTRICT OF COLUMBIA", "FL": "FLORIDA", "GA": "GEORGIA", "HI": "HAWAII",
    "ID": "IDAHO", "IL": "ILLINOIS", "IN": "INDIANA", "IA": "IOWA", "KS": "KANSAS", "KY": "KENTUCKY", "LA": "LOUISIANA",
    "ME": "MAINE", "MD": "MARYLAND", "MA": "MASSACHUSETTS", "MI": "MICHIGAN", "MN": "MINNESOTA", "MS": "MISSISSIPPI",
    "MO": "MISSOURI", "MT": "MONTANA", "NE": "NEBRASKA", "NV": "NEVADA", "NH": "NEW HAMPSHIRE", "NJ": "NEW JERSEY",
    "NM": "NEW MEXICO", "NY": "NEW YORK", "NC": "NORTH CAROLINA", "ND": "NORTH DAKOTA", "OH": "OHIO", "OK": "OKLAHOMA",
    "OR": "OREGON", "PA": "PENNSYLVANIA", "RI": "RHODE ISLAND", "SC": "SOUTH CAROLINA", "SD": "SOUTH DAKOTA",
    "TN": "TENNESSEE", "TX": "TEXAS", "UT": "UTAH", "VT": "VERMONT", "VA": "VIRGINIA", "WA": "WASHINGTON",
    "WV": "WEST VIRGINIA", "WI": "WISCONSIN", "WY": "WYOMING",
}
MIN_SPREAD: float | None = None        # set by --min-spread (operator-chosen; the CLI default is 5000); None = state_rules' floor
WHY_HAND = "HAND-HANDLED: a real US state the desk does not price (no profile); the operator decides whether to add one"


def us_state_code(value: str) -> str | None:
    v = (value or "").strip().upper().rstrip(".")
    if v in _US_STATES:
        return v
    for code, name in _US_STATES.items():
        if v == name:
            return code
    return None


WHY_STATE = "state is not a state the desk operates in"
WHY_ZIP = "ZIP does not belong to a state the desk operates in"
WHY_FLAG = "risk flag blocks contact (do not contact / do not call / hard pass / no contact): never contact"
WHY_REHAB = "rehab missing (a rehab estimate above zero is required)"
DEFAULT_ASK_CAP = 900000.0
DEFAULT_MIN_SPREAD = 1000.0
EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_SCRUB_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# any ten digits with at most separators / a parenthesis between the groups: "(813)555-0100", "813/555/0100", "813 5550100"
_SCRUB_PHONE = re.compile(r"(?<![\d])\(?\d{3}\)?[\s./-]*\d{3}[\s./-]*\d{4}(?![\d])")
_SKIP_NAMES = ("note_", "ingest_report")

DnsCheck = Callable[[str | None], "str | None"]


class IngestError(Exception):
    """The input directory is missing or a file cannot be parsed (exit code 2)."""


# -- known data (read-only) ------------------------------------------------------------------------------------------
_UNIT_TAIL = re.compile(r"\s(?:#|UNIT|APT|APARTMENT|STE|SUITE)\s*([A-Z0-9-]+)$")


def street_key(street: str | None) -> str:
    """Duplicate key of a street WITH its unit: "100 Main St, Unit 4B" / "100 MAIN ST #4B" / "100 Main Street Apt 4B" all
    give "100 MAIN ST UNIT 4B"; the building alone ("100 Main St") is a different key from any of its units."""
    from core.text import normalize_street
    return _UNIT_TAIL.sub(r" UNIT \1", normalize_street(street))


@dataclass
class Known:
    """What the repository already knows: lead streets, firm-target e-mails, bounced addresses and every stop signal."""
    streets: set[tuple[str, str]] = field(default_factory=set)       # (street key, ZIP) and (street key, CITY) when no ZIP
    target_emails: set[str] = field(default_factory=set)
    bounced: set[str] = field(default_factory=set)
    blocked: dict[str, str] = field(default_factory=dict)            # e-mail -> fixed reason (closed target, flag, delay, ...)
    blocked_domains: dict[str, str] = field(default_factory=dict)    # quarantined dead domains
    status: str = "no database: duplicates against live leads not checked"
    checked: bool = False
    age_note: str = ""
    stale: bool = False
    warnings: list[str] = field(default_factory=list)

    def has_street(self, street: str, zip5: str, city: str | None) -> bool:
        key = street_key(street)
        return (key, zip5) in self.streets or bool(city and (key, "CITY:" + city.strip().upper()) in self.streets)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def db_age(path: Path, now: datetime | None = None) -> tuple[str, float]:
    """("modified 2026-11-03 10:12 UTC, age 16.2 days", age in days) for a database file."""
    mtime = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    days = max(0.0, ((now or _utc_now()) - mtime).total_seconds() / 86400)
    return f"modified {mtime.strftime('%Y-%m-%d %H:%M')} UTC, age {days:.1f} days", days


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(r[1]).lower() for r in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _json_state(con: sqlite3.Connection, key: str) -> Any:
    try:
        row = con.execute("SELECT value_json FROM swarm_state WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None
    except (sqlite3.Error, ValueError, TypeError):
        return None


def _load_stop_signals(con: sqlite3.Connection, known: Known, now: datetime) -> None:
    """Closed / flagged firm targets, recent delivery delays, quarantined domains and suppressed e-mails: each address is
    kept with a FIXED reason (never the address itself)."""
    cols = _table_columns(con, "firm_targets")
    if "email" in cols:
        sel = "email" + (", stage" if "stage" in cols else ", NULL") + (", data_json" if "data_json" in cols else ", NULL")
        for email, stage, data_json in con.execute(f"SELECT {sel} FROM firm_targets WHERE email IS NOT NULL"):
            e = str(email).strip().lower()
            known.target_emails.add(e)
            if str(stage or "").upper() in ("OPTED_OUT", "LOST"):
                known.blocked.setdefault(e, "e-mail belongs to a firm target that opted out or was lost (stop signal)")
            try:
                data = json.loads(data_json) if isinstance(data_json, str) and data_json else {}
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("do_not_cold_email"):
                known.blocked.setdefault(e, "e-mail is flagged do_not_cold_email (stop signal)")
    delayed = _json_state(con, "delivery_delayed")
    if isinstance(delayed, dict):
        for addr, at in delayed.items():
            try:
                when = datetime.fromisoformat(str(at))
            except ValueError:
                continue
            when = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
            if now - when < timedelta(days=DELAY_DAYS):
                known.blocked.setdefault(str(addr).strip().lower(),
                                         f"e-mail had a delivery delay in the last {DELAY_DAYS} days (stop signal)")
    dead = _json_state(con, "dead_domains")
    if isinstance(dead, dict):
        for dom in dead:
            known.blocked_domains[str(dom).strip().lower().rstrip(".")] = "e-mail domain is quarantined as dead (stop signal)"
    cols = _table_columns(con, "mail_suppressions")
    for col in ("address_key", "address"):
        if col not in cols:
            continue
        for (value,) in con.execute(f"SELECT {col} FROM mail_suppressions"):
            v = str(value or "").strip().lower()
            if "@" in v and EMAIL_RE.match(v):
                known.blocked.setdefault(v, "e-mail is on the internal suppression list (mail_suppressions)")


def load_known(db_path: Path | str | None, now: datetime | None = None) -> Known:
    """Read the leads' streets, firm-target e-mails, bounced addresses and stop signals from a SQLite file, read-only. No
    file = no checks. The file's age is always reported; a copy older than STALE_DB_DAYS is a stale view of the desk (the
    Mac's copy is not updated after the handoff to the cloud desk), so the duplicate check against live leads is marked
    NOT performed and a loud warning is added."""
    if not db_path:
        return Known()
    path = Path(db_path)
    if not path.is_file():
        return Known(status=f"database not found ({path.name}): duplicates against live leads not checked")
    now = now or _utc_now()
    last: Exception | None = None
    for mode in ("mode=ro", "immutable=1"):
        try:
            con = sqlite3.connect(f"file:{path.resolve().as_posix()}?{mode}", uri=True, timeout=5)
            try:
                con.execute("PRAGMA temp_store=MEMORY")
                known = Known(checked=True)
                for street, zip_code, city in con.execute(
                        "SELECT p.street_address, p.zip_code, p.city FROM properties p JOIN leads l ON l.property_id = p.id "
                        "WHERE p.street_address IS NOT NULL"):
                    key = street_key(street)
                    z = re.sub(r"\D", "", str(zip_code or ""))[:5]
                    if z:
                        known.streets.add((key, z))
                    elif city:
                        known.streets.add((key, "CITY:" + str(city).strip().upper()))
                data = _json_state(con, "bounced_emails")
                if isinstance(data, dict):
                    known.bounced = {str(x).strip().lower() for x in (data.get("emails") or [])}
                try:
                    _load_stop_signals(con, known, now)
                except sqlite3.Error:
                    known.warnings.append("some stop-signal tables could not be read from the database copy")
                known.status = (f"database {path.name}: {len(known.streets)} lead streets, {len(known.target_emails)} firm "
                                f"targets, {len(known.bounced)} bounced addresses, {len(known.blocked)} stop-signal e-mails and "
                                f"{len(known.blocked_domains)} quarantined domains (read-only)")
                known.age_note, days = db_age(path, now)
                known.stale = days > STALE_DB_DAYS
                if known.stale:
                    known.checked = False
                    known.warnings.append(
                        f"WARNING: database file {path.name} is {days:.1f} days old ({known.age_note.split(', age')[0]}): the "
                        "live-lead duplicate check was NOT performed and bounces, opt-outs and suppressions recorded since "
                        "are missing. The Mac's copy is stale after the cloud handoff; unpack a fresh snapshot and pass --db.")
                    known.status += "; live-lead duplicate check NOT performed (stale copy)"
                if not known.target_emails:
                    known.warnings.append("0 firm targets in this database copy: the buyer duplicate and opt-out checks are "
                                          "not meaningful (the cloud desk holds the live list)")
                return known
            finally:
                con.close()
        except sqlite3.Error as exc:
            last = exc
    return Known(status=f"database unreadable ({type(last).__name__}): duplicates against live leads not checked")


# -- small helpers ---------------------------------------------------------------------------------------------------
def _s(v: Any) -> str:
    return " ".join(str(v).split()) if v is not None and not isinstance(v, (dict, list)) else ""


def _num(v: Any, name: str, problems: list[str]) -> float | None:
    """A number from 530000, "530,000", "$530K", "1.2m"; None when blank; a problem line when it is not a number."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, bool):
        problems.append(f"{name} is not a number")
        return None
    if isinstance(v, (int, float)):
        f = float(v)
    else:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([km])?", str(v).strip().lower().replace("$", "").replace(",", ""))
        if not m:
            problems.append(f"{name} is not a number")
            return None
        f = float(m.group(1)) * {"k": 1e3, "m": 1e6}.get(m.group(2) or "", 1.0)
    if not math.isfinite(f):
        problems.append(f"{name} is not a finite number")
        return None
    return f


def _money(f: float) -> int | float:
    return int(round(f)) if abs(f - round(f)) < 1e-9 else round(f, 2)


def _flags(v: Any) -> list[str]:
    raw = v if isinstance(v, (list, tuple, set)) else re.split(r"[;,]", str(v)) if v else []
    out = []
    for f in raw:
        t = re.sub(r"[\s-]+", "_", str(f).strip().lower())
        if t and t not in out:
            out.append(t)
    return out


def _truthy(v: Any) -> bool | None:
    if isinstance(v, bool):
        return v
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    s = str(v).strip().lower()
    if s in {"1", "true", "yes", "y"}:
        return True
    if s in {"0", "false", "no", "n"}:
        return False
    return None


def _zip5(v: Any) -> str | None:
    if isinstance(v, int) and not isinstance(v, bool):
        v = str(v).zfill(5)
    m = re.fullmatch(r"\s*(\d{5})(?:-\d{4})?\s*", str(v or ""))
    return m.group(1) if m else None


def is_fax_label(text: str) -> bool:
    from core.text import is_fax_label as _is_fax
    return _is_fax(text)


def _phone(v: Any) -> str | None:
    from core.text import normalize_phone
    return normalize_phone(_s(v)) if v else None


def screen_email(addr: Any, known: Known, dns_check: DnsCheck | None) -> tuple[str | None, str | None]:
    """(clean address, None) or (None, why it is dropped). Never repeats the address in the reason."""
    from engine import cold_guard
    e = _s(addr).lower()
    if e.startswith("mailto:"):
        e = e[7:]
    if not e:
        return None, None
    if not EMAIL_RE.match(e):
        return None, "e-mail is not a valid address"
    if cold_guard.risky_address(e):
        return None, "e-mail is a role, relay, retired-brand or blocked-domain address (cold_guard.risky_address)"
    if e in known.bounced:
        return None, "e-mail bounced before (agent_outreach.bounced_emails)"
    if e in known.blocked:
        return None, known.blocked[e]
    if e.rpartition("@")[2].rstrip(".") in known.blocked_domains:
        return None, known.blocked_domains[e.rpartition("@")[2].rstrip(".")]
    why = dns_check(e) if dns_check else None
    if why:
        return None, f"e-mail domain failed DNS ({why})"
    return e, None


_LABEL_OK = re.compile(r"[^A-Za-z0-9 .'#&-]")


def _label_text(text: str, limit: int = 24) -> str:
    """A short label made of plain characters only (the scrub still runs over the whole report)."""
    return " ".join(_LABEL_OK.sub("", text).split())[:limit].strip()


def label_for_deal(n: int, d: Any) -> str:
    addr = _s(d.get("address")) if isinstance(d, dict) else ""
    toks = addr.split()
    short = " ".join(toks[:2]) if toks and toks[0][:1].isdigit() else (toks[0] if toks else "?")
    return f"D{n} {_label_text(short) or '?'}"


def label_for_buyer(n: int, b: Any) -> str:
    org = _s(b.get("org")) if isinstance(b, dict) else ""
    first = _label_text(org.split()[0]) if org else ""
    return f"B{n} {first}" if first else f"B{n} (individual)"


def velocity_eligible(state: str) -> bool:
    """A live, supported state whose profile closes in 14 days or fewer (FL TX GA OH IN today; never NJ NY PA)."""
    from engine import state_rules as sr
    try:
        p = sr.profile(state)
    except ValueError:
        return False
    return bool(p.live and not p.blocked_regulatory and 0 < p.close_days_max <= 14)


# -- results ---------------------------------------------------------------------------------------------------------
@dataclass
class Result:
    label: str
    kind: str                      # "deal" / "buyer"
    file: str
    ok: bool = False
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    numbers: dict[str, Any] = field(default_factory=dict)
    item: dict[str, Any] | None = None
    state: str | None = None
    hand_handled: bool = False     # a real US state with no desk profile (not blocked): reported, never dropped silently
    fee_only: bool = False         # fails ONLY on our fee / spread floor (fee_below_floor)
    tier: str = ""                 # "PASS" / "PASS_CASH_SPEC" for an accepted deal
    fee_tier: int | None = None    # the waterfall's chosen fee


@dataclass
class Raw:
    kind: str                      # "deal" / "buyer"
    file: str
    data: Any


# -- deals -----------------------------------------------------------------------------------------------------------
_STOCK = {"ask": "ask is missing", "arv": "arv must be above zero", "rehab": "rehab is missing", "offer": "no offer or max_offer"}
_UNIT_PART = re.compile(r"^(?:#\s*[\w-]{1,6}|(?:unit|apt|apartment|ste|suite|bldg|building|lot|rm|room)\.?\s*#?\s*[\w-]{1,6}|"
                        r"(?:fl|floor)\.?\s*\d{1,2}(?:st|nd|rd|th)?)$", re.I)


def street_with_unit(address: str) -> str:
    """"100 Main St, Unit 4B, Tampa, FL 33605" -> "100 Main St Unit 4B": the street and its unit, never the city / state / ZIP."""
    parts = [p.strip() for p in address.split(",")]
    street = parts[0] if parts else ""
    for part in parts[1:]:
        if not _UNIT_PART.match(part):
            break
        street += " " + part
    return street.strip()


def blocking_flag(flags: list[str]) -> bool:
    """True when any normalized flag contains a blocking word, with or without its underscores ("donotcall")."""
    return any(w in f or w in f.replace("_", "") for f in flags for w in (*BLOCKING_FLAG_WORDS, *(x.replace("_", "")
                                                                                                    for x in BLOCKING_FLAG_WORDS)))


def check_deal(raw: Raw, n: int, known: Known, dns_check: DnsCheck | None, ask_cap: float) -> Result:
    from engine import state_rules as sr
    d = _aliased(raw.data, DEAL_ALIASES)
    res = Result(label=label_for_deal(n, d), kind="deal", file=raw.file)
    if not isinstance(d, dict):
        res.reasons.append("item is not a JSON object")
        return res
    unknown = sorted(set(d) - DEAL_KEYS)
    if unknown:
        res.warnings.append(f"{len(unknown)} unknown key(s) ignored")
    r = res.reasons
    problems: list[str] = []
    street = street_with_unit(_s(d.get("address")))
    city, county = _s(d.get("city")), _s(d.get("county")).title()
    raw_zip = d.get("zip")
    zip5 = _zip5(raw_zip)
    for key, val in (("address", street), ("city", city), ("county", county)):
        if not val:
            r.append(f"missing required key: {key}")
    if raw_zip in (None, ""):
        r.append("missing required key: zip")
    elif zip5 is None:
        r.append("zip must be 5 digits")
    # state: named, else from the ZIP. Both must be a state the desk operates in; the ZIP is the one independent check.
    raw_state = _s(d.get("state"))
    named = sr.normalize_state(raw_state) if raw_state else None
    by_zip = sr.state_for_zip(zip5) if zip5 else None
    state: str | None = named or by_zip
    hand = us_state_code(raw_state) if (raw_state and named is None) else None
    if hand and not sr.is_blocked(hand):
        res.hand_handled = True
        res.state = hand
        r.append(WHY_HAND + f" ({hand})")
        res.numbers["_key"] = None
        return res
    if raw_state and named is None:
        r.append(WHY_STATE)
    if zip5 and by_zip is None:
        r.append(WHY_ZIP)
    if not raw_state and by_zip:
        res.warnings.append(f"state missing: taken from the ZIP ({by_zip})")
    if state:
        ok_state, why = sr.check_state(state)
        if not ok_state:
            r.append(why)
    elif not raw_state and not zip5:
        r.append(sr.check_state(None)[1])
    res.state = state
    # numbers
    nums: dict[str, float | None] = {k: _num(d.get(k), k, problems) for k in ("ask", "arv", "rehab", "max_offer", "offer", "fee")}
    r.extend(problems)
    if nums["rehab"] is not None and nums["rehab"] <= 0:          # a 0 for "unknown" would inflate the buyer's ROI
        nums["rehab"] = None
    for k in ("sqft", "taxes", "dom", "flood", "units"):                # optional facts: a bad value is dropped, not fatal
        soft: list[str] = []
        nums[k] = _num(d.get(k), k, soft)
        if soft:
            res.warnings.append(f"{soft[0]}: ignored")
    missing_numeric = {k for k, v in (("ask", nums["ask"]), ("arv", nums["arv"]), ("rehab", nums["rehab"])) if v is None
                       and not any(p.startswith(k + " ") for p in problems)}
    if nums["max_offer"] is None and nums["offer"] is None and not any(p.startswith(("max_offer", "offer")) for p in problems):
        missing_numeric.add("offer")
    for k in sorted(missing_numeric):
        r.append(WHY_REHAB if k == "rehab" else "missing required key: " + ("max_offer or offer" if k == "offer" else k))
    ask = nums["ask"]
    if ask is not None and ask <= 0:
        r.append("ask is zero or below")
    elif ask is not None and ask > ask_cap:
        r.append(f"ask {ask:,.0f} is above the market cap {ask_cap:,.0f}")
    # the scout's own verification gate: a near miss (needs far more than 25% off the ask) or a blocked deal is never
    # ingested as a priced deal; it is an ask-first / no-price conversation for a person
    gate = _s(d.get("gate_status")).upper()
    if any(w in gate for w in ("NEAR_MISS", "ASK_FIRST", "BLOCK", "HOLD", "FAIL")):
        r.append("gate_status says ask-first / blocked: the scout's verified numbers need far more than the usual discount, "
                 "so it is not ingested as a priced deal")
    # risk flags
    flags = _flags(d.get("risk_flags"))
    if blocking_flag(flags):
        r.append(WHY_FLAG)
    # deterministic re-verification (pure: no network, no database)
    vin = {"state": state, "address": street, "city": city, "county": county, "zip": zip5 or "",
           "ask": ask, "arv": nums["arv"], "rehab": nums["rehab"], "offer": nums["offer"], "max_offer": nums["max_offer"],
           "fee": nums["fee"], "sqft": nums["sqft"] if (nums["sqft"] and 300 <= nums["sqft"] <= 15000) else None,
           "taxes": nums["taxes"], "units": nums["units"],
           "vacant": _truthy(d.get("vacant")), "dom": nums["dom"], "flood": nums["flood"], "comps": d.get("comps")}
    verdict = sr.verify_deal({k: v for k, v in vin.items() if v is not None}, min_spread=MIN_SPREAD)
    res.numbers = dict(verdict.numbers)
    stock = {_STOCK[k] for k in missing_numeric}
    if ask is not None:
        stock.add("ask is missing")
    for why in verdict.reasons:
        if why in stock or why in r or (state is None and why.startswith("no state given")):
            continue
        r.append(why)
    # contact
    email, drop = screen_email(d.get("agent_email"), known, dns_check)
    phone = _phone(d.get("agent_phone"))
    if d.get("agent_phone") and phone and is_fax_label(_s(d.get("agent_phone"))):
        phone = None
        res.warnings.append("agent phone is labelled as a fax line: dropped (a fax number is never callable)")
    elif d.get("agent_phone") and not phone:
        res.warnings.append("agent phone is not a valid 10-digit number: dropped")
    if not email and not phone:
        r.append("no usable agent contact" + (f" ({drop})" if drop else " (an agent e-mail or phone is required)"))
    elif drop:
        res.warnings.append(f"agent {drop}: dropped, phone kept")
    # duplicates (an earlier accepted item in the batch is checked by the caller)
    if street and zip5 and known.checked and known.has_street(street, zip5, city):
        r.append("duplicate_of_existing: the street is already a lead in the database")
    res.numbers["_key"] = (street_key(street), zip5 or "") if street and zip5 else None
    res.ok = not r
    if r and all(x.startswith("fee_below_floor") for x in r):
        res.fee_only = True                      # every other check passed: only no fee tier clears (operator may lower --min-spread)
    if not res.ok:
        return res
    # the sealed-note item
    assert state and zip5 and ask is not None and nums["arv"] is not None and nums["rehab"] is not None
    contract = verdict.numbers.get("contract_price")
    if contract is None:
        contract = (verdict.numbers.get("offer") or 0) - (verdict.numbers.get("fee") or 0)
    # 2026-11-19: EVERY accepted deal is human_only, whatever the batch says. The velocity-eligible exception that let a live
    # FL / TX / GA / OH / IN deal go automatic is gone: no state attorney has cleared automatic outreach outside NJ / NY.
    human_only = True
    if _truthy(d.get("human_only")) is False:
        res.warnings.append(f"human_only forced on: the batch asked for automatic outreach, but every ingested deal is "
                            f"human only ({state}: outreach_cleared {str(sr.profile(state).outreach_cleared).lower()})")
    res.fee_tier = verdict.numbers.get("fee_tier")
    res.tier = verdict.tier or "PASS"
    spec_why = list(verdict.numbers.get("cash_spec_reasons") or [])
    if "CASH_SPEC" in gate:
        spec_why.append("the scout labelled it PASS_CASH_SPEC")
    if spec_why:
        res.tier = "PASS_CASH_SPEC"
        res.warnings.append("PASS_CASH_SPEC (" + "; ".join(spec_why) + "): cash buyers only, human only, never auto-offered")
    facts = [f"{label} {_money(v)}" for label, v in (("beds", _num(d.get("beds"), "beds", [])), ("baths", _num(d.get("baths"), "baths", [])),
                                                       ("built", _num(d.get("year_built"), "year_built", [])),
                                                       ("taxes/yr", nums["taxes"]), ("units", nums["units"]),
                                                       ("DOM", nums["dom"]), ("flood", nums["flood"])) if v is not None]
    if _truthy(d.get("vacant")):
        facts.append("vacant")
    prof = sr.profile(state)
    # the mandatory words come first so the 500-character cap only ever trims the scout's own trailing text
    lead_words = ["scout batch", "CASH BUYER ONLY (spec): never auto-offered" if res.tier == "PASS_CASH_SPEC" else "",
                  f"fee tier ${res.fee_tier:,}" if res.fee_tier else "",
                  "" if prof.outreach_cleared else "outreach_cleared false",
                  "market the contract only (never the property)" if prof.market_contract_only else ""]
    note = "; ".join(x for x in [*lead_words, _s(d.get("source_url")), ", ".join(facts), _s(d.get("notes"))] if x)[:500]
    spec: dict[str, Any] = {"address": street, "city": city, "county": county, "state": state, "zip": zip5,
                            "list_price": _money(ask)}
    if _s(d.get("mls_number")):
        spec["mls_number"] = _s(d.get("mls_number"))
    # v8.2.19: the research record's own evidence rides into the queue spec instead of being dropped here. It is data, never a verdict:
    # routine_ingest decides freshness from source_observed_at and never upgrades verification from the presence of these fields.
    for key in ("source_observed_at", "source_updated_at", "source_url", "source_type", "verification_method", "verification_status"):
        if _s(d.get(key)):
            spec[key] = _s(d.get(key))
    spec.update({"arv": _money(nums["arv"]), "est_rehab": _money(nums["rehab"]), "max_seller_offer": _money(float(contract))})
    if _s(d.get("agent_name")):
        spec["agent_name"] = _s(d.get("agent_name"))
    if email:
        spec["agent_email"] = email
    if phone:
        spec["agent_phone"] = phone
    sf = nums["sqft"]
    if sf is not None and 300 <= sf <= 15000:
        spec["sqft"] = int(sf)
    elif sf is not None:
        res.warnings.append("sqft outside 300-15,000: left off")
    if res.tier == "PASS_CASH_SPEC":
        flags = [*flags, "cash_buyer_only"] if "cash_buyer_only" not in flags else flags
        spec["skip_direct_offer"] = True         # lead_seed keeps the lead human only; offer_math.firm_offer refuses cash_buyer_only
    if any("no_wholesaler" in f or "double_close_only" in f for f in flags):
        # the listing refuses wholesalers: direct purchase or double close only, never an assignment pitch
        flags = [*flags, "double_close_only"] if "double_close_only" not in flags else flags
        spec["no_assignment"] = True
        human_only = True
    if flags:
        spec["risk_flags"] = flags
    spec["human_only"] = human_only
    spec["notes"] = note
    res.item = {"upsert_lead": spec}
    if not prof.assignable:
        res.warnings.append(f"{state}: buy directly, never assign the contract (profile assignable=false)")
    if prof.double_close_default:
        res.warnings.append(f"{state}: same-day double close is the default structure")
    return res


# -- buyers ----------------------------------------------------------------------------------------------------------
def _counties(b: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for v in (b.get("county"), b.get("counties")):
        parts = v if isinstance(v, (list, tuple)) else re.split(r"[;,]", str(v)) if v else []
        for p in parts:
            c = _s(p).title()
            if c and c not in out:
                out.append(c)
    return out


def check_buyer(raw: Raw, n: int, known: Known, dns_check: DnsCheck | None) -> Result:
    from engine import state_rules as sr
    b = _aliased(raw.data, BUYER_ALIASES)
    res = Result(label=label_for_buyer(n, b), kind="buyer", file=raw.file)
    if not isinstance(b, dict):
        res.reasons.append("item is not a JSON object")
        return res
    unknown = sorted(set(b) - BUYER_KEYS)
    if unknown:
        res.warnings.append(f"{len(unknown)} unknown key(s) ignored")
    r = res.reasons
    name, org = _s(b.get("name")), _s(b.get("org"))
    if not name:
        r.append("missing required key: name")
    kind = re.sub(r"[\s-]+", "_", _s(b.get("kind")).lower()) or "flipper"
    kind = KIND_MAP.get(kind, kind)
    if kind not in BUYER_KINDS:
        r.append(f"kind is not a buyer kind ({', '.join(BUYER_KINDS)})")
    raw_state = _s(b.get("state"))
    if raw_state:
        state = sr.normalize_state(raw_state)
        if state is None:
            r.append(WHY_STATE)
        else:
            ok_state, why = sr.check_state(state)
            if not ok_state:
                r.append(why)
        state = state or "NJ"
    else:
        state = "NJ"
        res.warnings.append("state missing: NJ assumed (the desk's home market)")
    res.state = state
    counties = _counties(b)
    email, drop = screen_email(b.get("email"), known, dns_check)
    phone = _phone(b.get("phone"))
    if b.get("phone") and not phone:
        res.warnings.append("phone is not a valid 10-digit number: dropped")
    raw_email = _s(b.get("email")).lower()
    raw_email = raw_email[7:] if raw_email.startswith("mailto:") else raw_email
    if raw_email and raw_email in known.target_emails:
        r.append("duplicate_of_existing: already a firm target")
    if not email and not phone:
        r.append("no usable contact" + (f" ({drop})" if drop else " (an e-mail or a phone is required)"))
    elif not email and not org:
        r.append("no usable e-mail and no org: a firm target without an e-mail needs an org" + (f" ({drop})" if drop else ""))
    elif drop:
        res.warnings.append(f"{drop}: dropped, phone and org kept")
    res.numbers["_key"] = email or (f"{org.lower()}|{phone}" if phone else None)
    res.ok = not r
    if not res.ok:
        return res
    data: dict[str, Any] = {"state": state, "partner_ok": 1, "cash_buyer": 1}
    if counties:
        data["county"] = counties[0]
        if len(counties) > 1:
            data["counties"] = counties
    if _s(b.get("price_band")):
        data["price_band"] = _s(b.get("price_band"))
    target: dict[str, Any] = {"email": email, "name": name, "org": org or None, "phone": phone,
                              "county": counties[0] if counties else None, "kind": kind, "stream": "s1",
                              "source": _s(b.get("source_url")) or "scout batch", "data": data}
    res.item = {"firm_target": {k: v for k, v in target.items() if v is not None or k == "email"}}
    return res


# -- the pipeline ----------------------------------------------------------------------------------------------------
@dataclass
class Outcome:
    results: list[Result]
    items: list[dict[str, Any]]
    known: Known
    files: list[str]
    warnings: list[str]
    dns_checked: bool
    ask_cap: float


def ingest(raws: list[Raw], *, known: Known | None = None, dns_check: DnsCheck | None = None, ask_cap: float | None = None,
           files: list[str] | None = None, warnings: list[str] | None = None) -> Outcome:
    """Verify every item (pure apart from `dns_check`). Buyers' firm_target items first, then the deals' upsert_lead items."""
    known = known or Known()
    cap = float(ask_cap if ask_cap is not None else _default_cap())
    results: list[Result] = []
    seen_deals: dict[Any, str] = {}
    seen_buyers: dict[Any, str] = {}
    nd = nb = 0
    for raw in raws:
        if raw.kind == "deal":
            nd += 1
            res = check_deal(raw, nd, known, dns_check, cap)
            key = res.numbers.pop("_key", None)
            seen = seen_deals
        else:
            nb += 1
            res = check_buyer(raw, nb, known, dns_check)
            key = res.numbers.pop("_key", None)
            seen = seen_buyers
        if key is not None and key in seen:
            res.reasons.append(f"duplicate of {seen[key]} in this batch")
            res.ok, res.item = False, None
        elif key is not None and res.ok:
            seen[key] = res.label.split()[0]
        results.append(res)
    items = [x.item for x in results if x.kind == "buyer" and x.ok and x.item] + \
            [x.item for x in results if x.kind == "deal" and x.ok and x.item]
    return Outcome(results=results, items=items, known=known, files=list(files or []),
                   warnings=list(warnings or []) + list(known.warnings),
                   dns_checked=dns_check is not None, ask_cap=cap)


def _default_cap() -> float:
    try:
        from core.config import settings
        return float((settings().get("clone") or {}).get("max_ask") or DEFAULT_ASK_CAP)
    except Exception:                                   # noqa: BLE001 - config unreadable: the documented default
        return DEFAULT_ASK_CAP


# -- reading the drops -----------------------------------------------------------------------------------------------
def _sniff(item: Any) -> str:
    return "deal" if isinstance(item, dict) and (set(item) & DEAL_HINT_KEYS) else "buyer"


def read_dir(directory: Path, out: Path | None = None) -> tuple[list[Raw], list[str], list[str]]:
    """(raw items, file names read, warnings). IngestError when the directory is missing or a file does not parse."""
    if not directory.is_dir():
        raise IngestError(f"input directory not found: {directory}")
    raws: list[Raw] = []
    names: list[str] = []
    warns: list[str] = []
    for p in sorted(directory.glob("*.json"), key=lambda x: x.name):
        low = p.name.lower()
        if low.startswith(_SKIP_NAMES) or p.name.startswith((".", "_")) or (out is not None and p.resolve() == out.resolve()):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            where = f" at line {exc.lineno}" if isinstance(exc, json.JSONDecodeError) else ""
            raise IngestError(f"{p.name}: cannot be parsed ({type(exc).__name__}{where})") from None
        names.append(p.name)
        hint = "deal" if low.startswith("deals_batch") else "buyer" if low.startswith("buyers_batch") else None
        if isinstance(data, dict):
            found = False
            for key, kind in (("buyers", "buyer"), ("deals", "deal")):
                if key in data:
                    found = True
                    if isinstance(data[key], list):
                        raws.extend(Raw(kind, p.name, it) for it in data[key])
                    else:
                        warns.append(f"{p.name}: '{key}' is not a list: skipped")
            if not found:
                warns.append(f"{p.name}: an object with no 'deals' or 'buyers' list: skipped")
        elif isinstance(data, list):
            raws.extend(Raw(hint or _sniff(it), p.name, it) for it in data)
        else:
            warns.append(f"{p.name}: top level is neither a list nor an object: skipped")
    return raws, names, warns


# -- the report ------------------------------------------------------------------------------------------------------
def scrub(text: str) -> str:
    """No e-mail address and no phone number ever reaches the report."""
    return _SCRUB_PHONE.sub("[phone]", _SCRUB_EMAIL.sub("[e-mail]", text))


_CODE_RULES = (
    ("fee_below_floor", "fee_below_floor"), ("is blocked", "blocked_state"), ("HAND-HANDLED", "hand_handled"),
    ("no usable agent contact", "no_agent_contact"), ("duplicate", "duplicate"), ("market cap", "ask_cap"),
    ("gate_status", "scout_gate"), ("risk flag blocks", "do_not_contact_flag"), ("rehab missing", "rehab_missing"),
    ("fewer than", "arv_vs_ask_needs_comps"), ("buyer ROI", "buyer_roi"), ("buyer profit", "buyer_profit"),
    ("missing required key", "missing_key"), ("not a state", "state_unknown"), ("does not belong to a state", "zip_state"),
    ("disagree", "zip_state"), ("pricing failed", "pricing_failed"), ("no price an end buyer", "no_buyer_price"))


def reason_code(text: str) -> str:
    """A short stable code for a fixed rejection text (the report's reason histogram)."""
    for needle, code in _CODE_RULES:
        if needle in text:
            return code
    return "other"


def _fmt_numbers(n: dict[str, Any]) -> str:
    parts = []
    if n.get("roi_at_offer") is not None:
        parts.append(f"ROI {n['roi_at_offer']:.1%}")
    if n.get("spread") is not None:
        parts.append(f"spread {n['spread']:,.0f}")
    if n.get("buyer_max") is not None:
        parts.append(f"buyer_max {n['buyer_max']:,.0f}")
    if n.get("profit_at_offer") is not None:
        parts.append(f"buyer profit {n['profit_at_offer']:,.0f}")
    return ", ".join(parts)


def build_report(out: Outcome) -> str:
    from engine import state_rules as sr
    deals = [r for r in out.results if r.kind == "deal"]
    buyers = [r for r in out.results if r.kind == "buyer"]
    L: list[str] = ["# Overnight scout-batch ingest report", ""]
    L.append(f"Files read: {', '.join(out.files) if out.files else 'none'}")
    L.append("")
    L.append("## Counts")
    L.append("")
    L.append(f"- Items read: {len(out.results)}")
    for noun, rows in (("Deals", deals), ("Buyers", buyers)):
        acc = sum(1 for r in rows if r.ok)
        L.append(f"- {noun}: {len(rows)} read, {acc} accepted, {len(rows) - acc} rejected")
    L.append(f"- Hand-handled (real US state, no desk profile): {sum(1 for r in deals if r.hand_handled)}")
    L.append(f"- fee_below_floor (even the minimum fee does not clear; every other check passed): "
             f"{sum(1 for r in deals if r.fee_only)}")
    L.append(f"- PASS_CASH_SPEC (accepted as cash-buyer-only, human only): {sum(1 for r in deals if r.ok and r.tier == 'PASS_CASH_SPEC')}")
    L.append(f"- Sealed-note items written: {len(out.items)} ({sum(1 for r in buyers if r.ok)} firm_target, "
             f"{sum(1 for r in deals if r.ok)} upsert_lead)")
    L.append("")
    L.append("## By state and tier")
    L.append("")
    for noun, rows in (("Deals", deals), ("Buyers", buyers)):
        by: dict[str, list[int]] = {}
        for r in rows:
            c = by.setdefault(r.state or "?", [0, 0])
            c[0 if r.ok else 1] += 1
        L.append(f"- {noun} (accepted / rejected): " + (", ".join(f"{st} {a}/{b}" for st, (a, b) in sorted(by.items()))
                                                            or "none"))
    tiers: dict[str, int] = {}
    for r in deals:
        if r.ok:
            tiers[r.tier or "PASS"] = tiers.get(r.tier or "PASS", 0) + 1
    L.append("- Accepted deals by tier: " + (", ".join(f"{k} {v}" for k, v in sorted(tiers.items())) or "none"))
    hist: dict[int, int] = {}
    for r in deals:
        if r.ok and r.fee_tier:
            hist[r.fee_tier] = hist.get(r.fee_tier, 0) + 1
    L.append("- Fee tier histogram (accepted deals): " + (", ".join(f"${k:,} x {v}" for k, v in sorted(hist.items(), reverse=True))
                                                         or "none"))
    codes: dict[str, int] = {}
    for r in out.results:
        if r.ok or r.hand_handled:
            continue
        for code in {reason_code(x) for x in r.reasons}:
            codes[code] = codes.get(code, 0) + 1
    L.append("- Rejections by reason code (items carrying it; one item can carry several): " +
             (", ".join(f"{k} {v}" for k, v in sorted(codes.items(), key=lambda kv: (-kv[1], kv[0]))) or "none"))
    L.append("")
    L.append("## Items")
    L.append("")
    L.append("| Item | File | Result | Why |")
    L.append("|---|---|---|---|")
    for r in out.results:
        why = "; ".join(r.reasons) if r.reasons else ""
        if len(why) > 110:
            why = why[:107] + "..."
        verdict = ("PASS_CASH_SPEC" if r.tier == "PASS_CASH_SPEC" else "PASS") if r.ok else "FAIL"
        L.append(f"| {r.label} | {r.file} | {verdict} | {why.replace('|', '/')} |")
    for title, rows in (("Hand-handled: states the desk does not price (not in the note)",
                         [r for r in deals if r.hand_handled]),
                        ("fee_below_floor: only our fee fails (every other check passed)", [r for r in deals if r.fee_only])):
        L.append("")
        L.append(f"## {title}")
        L.append("")
        if not rows:
            L.append("None.")
        for r in rows:
            nums = _fmt_numbers(r.numbers)
            L.append(f"- {r.label} ({r.state or '?'})" + (f": {nums}" if nums and r.fee_only else ""))
    fails = [r for r in out.results if not r.ok and not r.hand_handled]
    L.append("")
    L.append("## Failures (exact reasons)")
    L.append("")
    if not fails:
        L.append("None.")
    for r in fails:
        L.append(f"- {r.label}")
        for why in r.reasons:
            L.append(f"  - {why}")
        nums = _fmt_numbers(r.numbers)
        if nums:
            L.append(f"  - numbers: {nums}")
    L.append("")
    L.append("## Warnings")
    L.append("")
    warned = False
    for w in out.warnings:
        L.append(f"- {w}")
        warned = True
    for r in out.results:
        for w in r.warnings:
            L.append(f"- {r.label}: {w}")
            warned = True
    if not warned:
        L.append("None.")
    L.append("")
    L.append("## Not checked")
    L.append("")
    L.append(f"- {out.known.status}.")
    if out.known.age_note:
        L.append(f"- Database file {out.known.age_note}" + (" (STALE: older than "
                 f"{STALE_DB_DAYS:g} days; the live-lead duplicate check was NOT performed)." if out.known.stale else "."))
    L.append("- DNS: " + ("e-mail domains were looked up (cold_guard.dead_domain; 'can't tell' never rejects)." if out.dns_checked
                          else "skipped (--no-dns): no e-mail domain was looked up."))
    L.append("- ask, ARV, rehab, taxes, sqft and the listing's status are the scout's claims: only the arithmetic and the "
             "rules above were re-checked. No listing page, source_url or comp was opened.")
    L.append("- Phone numbers were checked for format only: no DNC scrub, no carrier or line-type check.")
    L.append(f"- Ask cap {out.ask_cap:,.0f} is clone.max_ask from config/settings.yaml (one ceiling for every state).")
    states = sorted({r.state for r in deals if r.state and not sr.is_blocked(r.state) and r.state in sr.supported_states()},
                    key=lambda s: sr.supported_states().index(s))
    if states:
        L.append("- State items the profiles list as unconfirmed (config/state_profiles.yaml `verify:`), for the states in this batch:")
        for s in states:
            for line in sr.profile(s).verify_notes:
                L.append(f"  - {s}: {line}")
    L.append("")
    return scrub("\n".join(L))


# -- driver ----------------------------------------------------------------------------------------------------------
def real_dns(addr: str | None) -> str | None:
    from engine import cold_guard
    return cold_guard.dead_domain(addr)


def run(directory: Path, out_path: Path | None = None, report_path: Path | None = None, *, dry_run: bool = False,
        dns: bool = True, db_path: Path | str | None = None, dns_check: DnsCheck | None = None,
        ask_cap: float | None = None, echo: Callable[[str], None] | None = print, now: datetime | None = None) -> Outcome:
    """Read the drops, verify, write the note and the report (unless dry_run). Raises IngestError."""
    out_path = out_path or directory / "note_overnight.json"
    report_path = report_path or directory / "ingest_report.md"
    raws, names, warns = read_dir(directory, out_path)
    known = load_known(db_path, now)
    outcome = ingest(raws, known=known, dns_check=(dns_check if dns_check is not None else real_dns) if dns else None,
                     ask_cap=ask_cap, files=names, warnings=warns)
    report = build_report(outcome)
    if not dry_run:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(outcome.items, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report if report.endswith("\n") else report + "\n", encoding="utf-8")
    if echo:
        echo(report)
        echo(("dry run: nothing written" if dry_run else f"wrote {out_path.name} ({len(outcome.items)} items) and "
              f"{report_path.name}"))
    return outcome


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify the overnight scout drops and write a sealed-note file + audit report.")
    ap.add_argument("--dir", default=str(DEFAULT_DIR))
    ap.add_argument("--out", default=None)
    ap.add_argument("--report", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-dns", action="store_true")
    ap.add_argument("--db", default=None, help="SQLite file for the duplicate checks (default: ./wholesaling.db when present)")
    ap.add_argument("--no-db", action="store_true")
    ap.add_argument("--min-spread", type=float, default=DEFAULT_MIN_SPREAD,
                    help="the lowest fee the waterfall may take, in dollars (default 5000: the operator's 2026-11-19 ladder "
                         "$25K / $20K / $15K / $10K / $5K; raise it only on the operator's word)")
    a = ap.parse_args(argv)
    global MIN_SPREAD
    MIN_SPREAD = a.min_spread
    directory = Path(a.dir)
    db = None if a.no_db else (a.db or (str(DEFAULT_DB) if DEFAULT_DB.is_file() else None))
    try:
        run(directory, Path(a.out) if a.out else None, Path(a.report) if a.report else None, dry_run=a.dry_run,
            dns=not a.no_dns, db_path=db)
    except IngestError as exc:
        print(f"ingest_scout_batch: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
