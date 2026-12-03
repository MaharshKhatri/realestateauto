#!/usr/bin/env python3
"""Import a verified research pack into the live send queues, the buyer registry and the SMS queue. Sends nothing, ever.

Inputs: --pack PATH (repeatable). By default data/dec2_verified_ready.json (written by scripts/verify_dec2_pack.py) and, when it exists,
data/dec2_wave2_pack.md. A .md pack is parsed with verify_dec2_pack.parse_tables and its e-mails are checked with engine/email_verifier the
way verify_dec2_pack does it (each row takes the best verdict among its addresses, same sections). With --offline only the verifier's own
cache is read, and an address it never checked is "needs verification", never guessed.

What happens to each row:
  * SAFE_TO_EMAIL listings, net-new only: not in the deal queue by recipient or street, not on the stop list or bounced, not in the
    sender's send records or log, not marked in thread_status.json, not on the operator's warm list (scripts/export_sms_pack.py), and
    inside the sprint's listing screen (price band, days on market or a price cut, 1-4 units). One live listing lookup each
    (free_lead_sourcing.listing_audit, at most --max-lookups) supplies the office / broker / listing record the sender's pre-send gate
    needs and shows whether the house is still for sale with the same agent. Public data (engine/public_data_enricher.enrich) and the
    Dec 2026 dual-exit numbers (offer_math.dec2026_dual_exit on the pack's conservative ARV low end, rehab from
    free_lead_sourcing.estimate_rehab) ride along. free_lead_sourcing.build_deal_item builds the item (ids "RP-...") and
    free_lead_sourcing.check_items judges it with the sender's own refusal(). No refusal, or only a time-of-day / DNS time-out hold,
    means eligible: appended UNHELD (the sender re-checks every gate before it sends). A refusal about the lead itself (stop list,
    bounce, role or relay inbox, dead domain, stale brokerage, bank-owned, a blocked state, an institutional owner) is quarantined with
    its reason and never appended. A listing the lookup can't confirm is "needs_verification".
  * SAFE_TO_EMAIL, STANDARD buyers, net-new only: partner items (free_lead_sourcing.build_partner_item), judged and appended the same way.
    SIGNED_DEALS_ONLY buyers never enter the partner queue, the SMS queue or the registry: they hear about signed deals only.
  * Every CATCH_ALL_OR_SMS_ONLY listing (inside the same listing screen) and buyer: one text in the SMS queue
    (free_lead_sourcing.sms_queue_add), never to a phone on the stop list, sent by the operator by hand.
  * The buyer registry state/verified_buyers.json (what engine/ceo_negotiator.load_buyers reads), mode 600: every verified STANDARD buyer,
    upserted by e-mail (SMS-only buyers by phone, e-mail ""), plus buy-box replies the operator enters with --add-buyer / --buyers-file.
    A field the operator typed in is never overwritten by a pack; a buyer on the stop list (do-not-contact, its @domain, a stopped phone)
    is never kept. A bounce is not a stop: the buyer stays, the dead address moves to "email_bounced" (a phone makes it an SMS-only row).

Stop list: --suppress-phone / --suppress-email (with --reason CODE) go through national_autopilot.suppress_global before anything else.

Re-running adds nothing new: the queues dedupe by id, recipient and street, and the ledger state/research_pack_import.json (hashed row
keys and outcome codes, no contact data) remembers what was appended, quarantined or queued for texting. --dry-run writes none of the
queues, the registry, the SMS queue, the quarantine, the stop list or the ledger (lookups and e-mail checks still run). Output is counts
and reason codes only.

    .venv/bin/python scripts/import_research_pack.py [--pack PATH ...] [--dry-run] [--offline | --live-check] [--no-enrich]
        [--max-lookups N] [--add-buyer JSON ...] [--buyers-file PATH] [--suppress-phone PHONE ...] [--suppress-email ADDRESS ...]
        [--reason CODE] [--warm STREET ...] [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import export_sms_pack as esp  # noqa: E402  (prior-contact records, the warm list, cell parsers, the row priority)
import national_autopilot as na  # noqa: E402  (queue folder, stop list, state gate, refusal wording)
import verify_dec2_pack as vdp  # noqa: E402  (the pack's table parser, its e-mail pattern, the signed-deals-only names)
from engine import cold_guard  # noqa: E402
from engine import email_verifier as ev  # noqa: E402
from engine import gv_reply_matcher as gv  # noqa: E402
from engine import presend_gate as pg  # noqa: E402
from engine import send_state_gate as sg  # noqa: E402

ET = na.ET
DEFAULT_PACK = ROOT / "data" / "dec2_verified_ready.json"
WAVE2_PACK = ROOT / "data" / "dec2_wave2_pack.md"
ID_PREFIX = "RP"
SOURCE = "research_pack"
REGISTRY_NAME = "verified_buyers.json"
LEDGER_NAME = "research_pack_import.json"
LOCK_NAME = ".import_research_pack.lock"
MAX_LOOKUPS = 30
ENRICH_SECONDS = 60.0
VERIFY_PAUSE = 0.25                     # seconds after each uncached verifier call, as scripts/verify_dec2_pack.py waits
DEAL_TRACK, PARTNER_TRACK = "deal", "partner"
SIGNED = "SIGNED_DEALS_ONLY"
STANDARD = "STANDARD"
LIVE_REPLY = "LIVE_REPLY"               # an operator-entered buyer who wrote to us: the address is live by their own reply, not a provider verdict
BOUNCED = "BOUNCED"                     # a registry row whose e-mail hard-bounced: the address moved to "email_bounced", the buyer stays
OFFLINE_MISS = "offline_cache_miss"     # the provider on a check that never ran (offline): the row waits for a real check
SECTIONS = ("safe_listings", "sms_only_listings", "invalid_listings", "safe_buyers", "sms_only_buyers", "invalid_buyers", "title_rails")
LISTING_SECTIONS = SECTIONS[:3]
BUYER_SECTIONS = SECTIONS[3:6]
COMPLIANCE_FLAGS = {"OH": "OH_ORC_5301_95_12PT_PRECONTRACT", "IN": "IN_IC_32_21_16_5_VERBATIM_LEAD"}     # as verify_dec2_pack writes them
PILOT_COUNTIES = {"cincinnati": ("Hamilton", "39061"), "columbus": ("Franklin", "39049"), "indianapolis": ("Marion", "18097")}
PILOT_FIPS = {fips: name for name, fips in PILOT_COUNTIES.values()}
REQUIRED_ITEM_KEYS = ("id", "to", "street", "subject", "body", "state")      # a deal: the loader keys on to + street, send_item on subject
REQUIRED_PARTNER_KEYS = ("id", "to", "subject", "body", "state")            # a partner has no street: the loader labels it by name / company / to
NUMERIC_KEYS = ("ask", "cash_buyer_max", "check70", "boost", "priority")
BAD_STATUS = ("pending", "contingent", "sold", "off_market", "coming_soon")
NOT_FOR_SALE = re.compile(r"(?i)\b(?:pending|contingen\w*|under\s+contract|sold|closed|withdrawn|cancel+ed|expired|off[_ -]?market|temp\w*)\b")
REASON_CODE = re.compile(r"[a-z0-9][a-z0-9_:.-]{2,59}")
OPERATOR_KEYS = {
    "name": ("name", "Contact_or_Company", "company", "contact_name"), "email": ("email", "Verified_Email"), "phone": ("phone", "Phone"),
    "market": ("market", "Market"), "box": ("box", "Target_ZIPs_or_Box", "buy_box"), "role": ("role", "Role"),
    "outreach_class": ("outreach_class",), "email_verdict": ("email_verdict",), "source": ("source",),
}
INFO_FIELDS = ("name", "market", "box", "role", "outreach_class")
CONTACT_FIELDS = ("email", "phone", "email_verdict")
STICKY_FIELDS = ("name", "market", "box", "role", "email", "phone")        # what an operator types in; a pack never overwrites these
_PHOTO_KEYS = ("photo", "image", "img", "thumbnail", "media")
# The sprint's listing screen (config/pilot_policy.yaml through free_lead_sourcing.policy()); these are the published numbers it
# ships with, used only while neither can be read.
SCREEN_FALLBACK = {"price_min": 60000, "price_max": 230000, "min_dom": 45, "units_max": 4}

# -- what a refusal means here ------------------------------------------------------------------------------------------------------------
# Codes for national_autopilot.refusal()'s wording, matched in this order. The state gate and the risky-address rule are recognised by
# recomputing them for the item, so the reason text (it can name a domain) never reaches the output.
_REFUSAL_CODES = (
    ("company_emailed", re.compile(r"^already written to \(the same company")),       # partners: the sender's company_seen (domain / name)
    ("already_written", re.compile(r"^already written to")),
    ("stop_list", re.compile(r"do-not-contact")),
    ("bounced", re.compile(r"already bounced")),
    ("mailbox_full", re.compile(r"mailbox is full")),
    ("unconfirmed_send", re.compile(r"unconfirmed")),
    ("held", re.compile(r"^held by the operator")),
    ("hand_only", re.compile(r"^hand-only")),
    ("email_not_safe", re.compile(r"not verified safe to e-mail")),
    ("copy", re.compile(r"^copy: ")),
    ("time_of_day", re.compile(r"recipients wait until")),
    ("no_recipient", re.compile(r"^no recipient address")),
    ("skip_list", re.compile(r"skip list")),
)
_GATE_KIND = re.compile(r"^pre-send gate \[(\w+)\]")
# engine.presend_gate.verify_site's wording when the agent's own site could not be read (a fetch error, an empty page): the brokerage
# check then says "stale" without having seen the site, which is a network blip, not a verdict about the address.
_SITE_UNREAD = re.compile(r"\bsite (?:unreadable|empty / unreadable)\b")
SITE_UNVERIFIED = "site_unverified"            # a stale-brokerage verdict whose site was never read: retried next run, never quarantined
PILOT_CHECK_FAILED = "pilot_check_failed"      # offer_math.pilot_block_reason raised: no verdict, so the row is retried, never quarantined
ELIGIBLE_CODES = frozenset({"time_of_day", "mx_unavailable"})                 # holds that only mean "later today"
VERIFY_CODES = frozenset({"unverified_brokerage", "unverified_reo", SITE_UNVERIFIED})   # the gate wants evidence the lookup did not supply
QUARANTINE_CODES = frozenset({"stop_list", "bounced", "risky_address", "role_inbox", "dead_mx", "stale_brokerage", "reo", "blocked_state",
                              "no_recipient", "public_data", "pilot_policy"})  # about the lead itself, so it never comes back
# The quarantine codes about the ADDRESS (every listing of that agent would meet them); the rest are about this one listing (bank-owned,
# a blocked state, the owner). Each quarantine row carries it as "scope", the field free_lead_sourcing's refill reads: only an "address"
# row keeps the agent's other listings out of the refill (a row with no scope is read as "address"). A stale brokerage whose site was
# never read (SITE_UNVERIFIED) is not among them: it is never quarantined at all.
ADDRESS_QUARANTINE_CODES = frozenset({"stop_list", "bounced", "risky_address", "role_inbox", "dead_mx", "stale_brokerage", "no_recipient"})


class InputError(ValueError):
    """Bad command-line input or an unreadable pack: nothing was changed."""


class RegistryError(ValueError):
    """The buyer registry (or this importer's ledger) exists but can't be read: it is never overwritten from a bad read."""


# -- small helpers --------------------------------------------------------------------------------------------------------------------------
def state_dir() -> Path:
    """The folder engine/ceo_negotiator.load_buyers reads the registry from: env CEO_STATE_DIR (tests), else <repo>/state (git-ignored)."""
    return Path(os.environ.get("CEO_STATE_DIR") or ROOT / "state")


def registry_path() -> Path:
    return state_dir() / REGISTRY_NAME


def ledger_path() -> Path:
    return state_dir() / LEDGER_NAME


def write_private_json(path: Path, data: Any) -> None:
    """Atomic (a temp file in the same folder, fsync, os.replace) and owner-only (0600): the registry holds buyers' contacts."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    os.chmod(path, 0o600)


def engine_module(name: str) -> Any | None:
    """engine.<name>, imported only when a step needs it: those modules are written by other sessions, and one that fails to import
    (or is missing) turns its step off without stopping the rest of the run."""
    try:
        return importlib.import_module(f"engine.{name}")
    except Exception:                                           # noqa: BLE001 - any import failure means "that step is unavailable"
        return None


def hashed(*parts: Any) -> str:
    """A ledger key: the row's identity hashed, so the ledger holds no street, name, e-mail or phone."""
    return hashlib.sha256(("rp-ledger:" + "|".join(str(p or "").strip().lower() for p in parts)).encode()).hexdigest()[:16]


def phone10(value: Any) -> str:
    return esp.phone10(value) if value else ""


def no_photos(obj: Any) -> Any:
    """Drop every photo / image field and image-host URL, recursively (the same hygiene the sniper applies): nothing here is ever fetched."""
    if isinstance(obj, dict):
        return {k: no_photos(v) for k, v in obj.items() if not any(w in str(k).lower() for w in _PHOTO_KEYS)}
    if isinstance(obj, list):
        return [no_photos(v) for v in obj if not (isinstance(v, str) and "rdcpix" in v)]
    return None if isinstance(obj, str) and "rdcpix" in obj else obj


def money_all(cell: Any) -> list[int]:
    """Every dollar figure in a cell: "$150,000-$175,000" -> [150000, 175000], "$95.9K" -> [95900]."""
    out = []
    for num, unit in re.findall(r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*([kKmM]?)", str(cell or "")):
        value = int(float(num.replace(",", "")) * {"k": 1e3, "m": 1e6}.get(unit.lower(), 1))
        if value:
            out.append(value)
    return out


def sqft_of(cell: Any) -> tuple[int | None, bool]:
    """(living area, conflicting): the larger figure of a range, so the rehab estimate errs high; True when the pack gave a range."""
    nums = [int(x.replace(",", "")) for x in re.findall(r"\d[\d,]*", str(cell or ""))]
    nums = [n for n in nums if 300 <= n <= 20_000]
    return (max(nums), len(set(nums)) > 1) if nums else (None, False)


def year_of(cell: Any) -> int | None:
    m = re.search(r"\b(1[89]\d\d|20[0-2]\d)\b", str(cell or ""))
    return int(m.group(1)) if m else None


def beds_baths(cell: Any) -> tuple[int | None, float | None]:
    m = re.match(r"\s*(\d+)\s*/\s*(\d+(?:\.\d+)?)", str(cell or ""))
    return (int(m.group(1)), float(m.group(2))) if m else (None, None)


def days_listed(cell: Any) -> int | None:
    """The largest day count the DOM cell states ("44-45" -> 45, "120+" -> 120, "310 cum. (110 Zillow)" -> 310); None when it states none."""
    nums = [int(x) for x in re.findall(r"\d+", str(cell or ""))]
    return max(nums) if nums else None


def units_of(*texts: Any) -> int:
    """Dwelling units from the pack's own words: a stated count of 5 or more ("6-unit", "8 units", "12 family") as stated, so the
    1-4 unit screen can refuse it; duplex / triplex / 4-unit as 2-4; 1 when nothing says otherwise."""
    text = " ".join(str(t or "") for t in texts).lower()
    many = re.search(r"\b([5-9]|[1-9]\d)[- ]?(?:units?|family|plex)\b(?!\s+rooms?)", text)
    if many:
        return int(many.group(1))
    for n, pattern in ((4, r"four[- ]?plex|quad(?:ru)?plex|\b4[- ]?(?:units?|family|plex)\b(?!\s+rooms?)|\bfour[- ](?:units?|family)\b"),
                       (3, r"tri[- ]?plex|\b3[- ]?(?:units?|family|plex)\b(?!\s+rooms?)|\bthree[- ](?:units?|family)\b"),
                       (2, r"duplex|\b2[- ]?(?:units?|family|plex)\b(?!\s+rooms?)|\btwo[- ](?:units?|family)\b")):
        if re.search(pattern, text):
            return n
    return 1


def street_of(cell: Any) -> str:
    """The street line ("123 Example St"), without a city after a comma or a trailing period; "" unless it starts with a house number."""
    street = str(cell or "").split(",")[0].strip().rstrip(".").strip()
    return street if street[:1].isdigit() else ""


def signal_words(text: Any) -> list[str]:
    """The motivation labels export_sms_pack reads in the seller-type column (vacant, as-is / rehab, tired landlord, ...)."""
    low = str(text or "").lower()
    return [label for label, _, pattern in esp.SIGNALS if re.search(pattern, low)]


_COMPANY = re.compile(r"(?i)\b(?:llc|l\.l\.c|inc|corp|company|co|group|team|realty|real estate|properties|property|homes|homebuyers|buyers|"
                      r"investments?|investors?|capital|holdings|partners|ventures|solutions|enterprises|acquisitions|management|development|"
                      r"builders|construction|rentals|equity|funding|lending|associates|brokerage)\b")


def split_contact(cell: Any) -> tuple[str, str]:
    """(person, company) from a "Contact_or_Company" cell such as "Pat Example - Example Homes LLC"; either may be ""."""
    text = re.sub(r"\(.*?\)", " ", str(cell or ""))
    parts = [p.strip(" ,;") for p in re.split(r"\s+[—–-]\s+", text) if p.strip(" ,;")]
    company = next((p for p in parts if _COMPANY.search(p)), "")
    person = next((p for p in parts if p != company and re.fullmatch(r"[A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){1,3}", p)), "")
    if not company and not person and parts:
        company = parts[0]
    return person, company


def is_signed_only(row: dict[str, Any]) -> bool:
    """SIGNED_DEALS_ONLY by the pack's own column, or by verify_dec2_pack's name list (a wave-2 row is screened the same way)."""
    name = str(row.get("Contact_or_Company") or row.get("name") or "").lower()
    return str(row.get("outreach_class") or "").strip().upper() == SIGNED or any(s in name for s in vdp.SIGNED_ONLY)


def chosen_email(row: dict[str, Any], col: str) -> str:
    """The row's address the verifier called SAFE_TO_EMAIL. A hand-made row with no per-address checks counts only when it has one address."""
    checks = [c for c in row.get("email_checks") or [] if isinstance(c, dict)]
    safe = [str(c.get("email") or "").strip().lower() for c in checks if c.get("verdict") == ev.SAFE and c.get("email")]
    if safe:
        return safe[0]
    if not checks and row.get("email_verdict") == ev.SAFE:
        found = vdp.emails_in(row.get(col, ""))
        return found[0] if len(found) == 1 else ""
    return ""


def row_identity(group: str, row: dict[str, Any]) -> str:
    if group == "listings":
        return f"{esp.street_key(row.get('Address'))}|{esp.zip5(row)}"
    emails = vdp.emails_in(row.get("Verified_Email", ""))
    return emails[0] if emails else (esp.textable_phone(row.get("Phone"))[1] or str(row.get("Contact_or_Company") or "").strip().lower())


# -- the packs ------------------------------------------------------------------------------------------------------------------------------
def online_verifier(pause: Callable[[float], None] = time.sleep) -> Callable[[str], dict[str, Any]]:
    """engine/email_verifier.verify with its 30-day cache, pausing after each uncached call as verify_dec2_pack does."""
    def check(email: str) -> dict[str, Any]:
        res = ev.verify(email)
        if not res.get("cached"):
            pause(VERIFY_PAUSE)
        return res
    return check


def cache_verifier(path: Path | None = None) -> Callable[[str], dict[str, Any]]:
    """Read-only: the verifier's cache and nothing else (offline). An address it never checked comes back UNVERIFIED_FAIL_CLOSED with
    provider "offline_cache_miss", so the row waits for a real check instead of being sent or texted on a guess."""
    def check(email: str) -> dict[str, Any]:
        email = (email or "").strip().lower()
        if "@" not in email:
            return {"email": email, "verdict": ev.INVALID, "provider": "syntax", "cached": False}
        db = Path(path or ev.CACHE_PATH)
        row = None
        if db.exists():
            try:
                con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
                try:
                    row = con.execute("SELECT verdict, provider, checked_at FROM verified WHERE email=?", (email,)).fetchone()
                finally:
                    con.close()
            except sqlite3.Error:
                row = None
        if row and time.time() - float(row[2] or 0) < ev.TTL_SECONDS:
            return {"email": email, "verdict": row[0], "provider": row[1], "cached": True}
        return {"email": email, "verdict": ev.FAIL_CLOSED, "provider": OFFLINE_MISS, "cached": False}
    return check


def _table(tables: list[list[dict[str, str]]], cols: tuple[str, ...]) -> list[dict[str, str]]:
    return next((t for t in tables if t and all(c in t[0] for c in cols)), [])


def row_verdict(cell: str, results: dict[str, dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """The best verdict among the cell's addresses (SAFE > CATCH_ALL > INVALID > FAIL_CLOSED); no address = CATCH_ALL (SMS only)."""
    found = vdp.emails_in(cell)
    if not found:
        return ev.CATCH_ALL, []
    checks = [results[e] for e in found]
    for verdict in (ev.SAFE, ev.CATCH_ALL, ev.INVALID, ev.FAIL_CLOSED):
        if any(x.get("verdict") == verdict for x in checks):
            return verdict, checks
    return ev.FAIL_CLOSED, checks


MARKET_STATES = {"cincinnati": "OH", "columbus": "OH", "indianapolis": "IN"}


def with_market_state(row: dict[str, Any]) -> dict[str, Any]:
    """Some packs write the market as "Columbus" with no state: the pilot cities get theirs, so the state gate can judge the row."""
    market = " ".join(str(row.get("Market") or "").split())
    state = MARKET_STATES.get(market.lower())
    return {**row, "Market": f"{market}, {state}"} if state else row


def sections_from_markdown(text: str, *, verify: Callable[[str], dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """A research pack in markdown (the dec2 seed-pack layout: listings, buyers, title companies) -> the same sections verify_dec2_pack
    writes. Tables are found by their columns, so a pack that lists them in another order still parses."""
    tables = vdp.parse_tables(text)
    listings = [with_market_state(r) for r in _table(tables, ("Address", "Agent_Verified_Email"))]
    buyers = [with_market_state(r) for r in _table(tables, ("Contact_or_Company", "Verified_Email"))]
    title = _table(tables, ("TitleCompany", "Email"))
    if not listings and not buyers:
        raise InputError("the markdown pack has no listing table (Address, Agent_Verified_Email) and no buyer table (Contact_or_Company, Verified_Email)")
    unique = sorted({e for rows, col in ((listings, "Agent_Verified_Email"), (buyers, "Verified_Email"), (title, "Email"))
                     for r in rows for e in vdp.emails_in(r.get(col, ""))})
    results = {e: verify(e) for e in unique}
    out: dict[str, list[dict[str, Any]]] = {k: [] for k in SECTIONS}
    for r in listings:
        verdict, checks = row_verdict(r.get("Agent_Verified_Email", ""), results)
        flag = COMPLIANCE_FLAGS.get(str(r.get("Market") or "").split(",")[-1].strip())
        out[{ev.SAFE: "safe_listings", ev.INVALID: "invalid_listings"}.get(verdict, "sms_only_listings")].append(
            {**r, "compliance_flag": flag, "email_verdict": verdict, "email_checks": checks})
    for r in buyers:
        verdict, checks = row_verdict(r.get("Verified_Email", ""), results)
        signed = any(s in str(r.get("Contact_or_Company") or "").lower() for s in vdp.SIGNED_ONLY)
        out[{ev.SAFE: "safe_buyers", ev.INVALID: "invalid_buyers"}.get(verdict, "sms_only_buyers")].append(
            {**r, "email_verdict": verdict, "email_checks": checks, "outreach_class": SIGNED if signed else STANDARD})
    for r in title:
        verdict, checks = row_verdict(r.get("Email", ""), results)
        out["title_rails"].append({**r, "email_verdict": verdict, "email_checks": checks})
    return out


def load_pack(path: Path, *, verify: Callable[[str], dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InputError(f"can't read the pack {path.name} ({type(exc).__name__})") from exc
    if path.suffix.lower() == ".md":
        return sections_from_markdown(text, verify=verify)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise InputError(f"{path.name} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise InputError(f"{path.name} is not verify_dec2_pack's JSON object")
    return {k: [r for r in data.get(k) or [] if isinstance(r, dict)] for k in SECTIONS}


def load_packs(paths: list[Path], *, verify: Callable[[str], dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], Counter]:
    """Every pack's sections, one row per listing (street + ZIP) and per buyer (e-mail, else phone, else name): the first pack wins."""
    merged: dict[str, list[dict[str, Any]]] = {k: [] for k in SECTIONS}
    seen: dict[str, set[str]] = {"listings": set(), "buyers": set()}
    dupes: Counter = Counter()
    for path in paths:
        sections = load_pack(path, verify=verify)
        for sec in SECTIONS:
            group = "listings" if sec in LISTING_SECTIONS else "buyers" if sec in BUYER_SECTIONS else ""
            for row in sections.get(sec) or []:
                key = row_identity(group, row) if group else ""
                if key and key in seen[group]:
                    dupes[group] += 1
                    continue
                if key:
                    seen[group].add(key)
                merged[sec].append(row)
    return merged, dupes


# -- one listing, parsed ------------------------------------------------------------------------------------------------------------------
@dataclass
class Lead:
    """One pack listing, every field read from the pack's own cells (nothing invented; a cell that doesn't parse is None)."""
    row: dict[str, Any]
    street: str
    city: str
    state: str
    zip: str
    to: str
    agent_name: str
    phone: str
    brokerage: str
    url: str
    ask: int | None
    arv_low: int | None
    arv_high: int | None
    beds: int | None
    baths: float | None
    sqft: int | None
    sqft_conflict: bool
    year_built: int | None
    units: int
    dom: int | None
    cuts: int
    signal: str
    priority: int
    key: str

    @property
    def county(self) -> tuple[str, str] | None:
        return PILOT_COUNTIES.get(self.city.strip().lower())


def parse_lead(row: dict[str, Any], *, email_col: str = "Agent_Verified_Email") -> Lead | None:
    """A listing row -> Lead, or None when the row lacks a street with a house number, a state, a ZIP or a SAFE address."""
    street, (city, state), zip_code = street_of(row.get("Address")), esp.market(row), esp.zip5(row)
    to = chosen_email(row, email_col)
    if not (street and state and zip_code and to):
        return None
    figures = money_all(row.get("Estimated_Conservative_ARV"))
    asks = money_all(row.get("AskingPrice"))
    beds, baths = beds_baths(row.get("Beds/Baths"))
    sqft, conflict = sqft_of(row.get("SqFt"))
    signal = str(row.get("SellerType_Signal") or "").strip()
    score, _ = esp.priority(row)
    return Lead(row=row, street=street, city=city, state=state, zip=zip_code, to=to, agent_name=str(row.get("ListingAgent_Name") or "").strip(),
                phone=esp.textable_phone(row.get("Agent_Phone"))[0], brokerage=str(row.get("Brokerage") or "").strip(),
                url=str(row.get("Source_URL") or "").strip(), ask=asks[0] if asks else None, arv_low=min(figures) if figures else None,
                arv_high=max(figures) if figures else None, beds=beds, baths=baths, sqft=sqft, sqft_conflict=conflict,
                year_built=year_of(row.get("YearBuilt")), units=units_of(row.get("Beds/Baths"), signal), dom=days_listed(row.get("DOM")),
                cuts=esp.first_int(row.get("PriceCutCount")), signal=signal, priority=score, key=hashed("listing", esp.street_key(street), zip_code, to))


def county_from(geo: dict[str, Any], lead: Lead) -> str | None:
    """The pilot county's name ("Hamilton") from the geocoder's FIPS (5 digits, or state 2 + county 3), else from the market city."""
    raw = str(geo.get("county_fips") or "")
    fips = raw if len(raw) == 5 else f"{geo.get('state_fips') or ''}{raw}"
    return PILOT_FIPS.get(fips) or (lead.county[0] if lead.county else None)


def listing_screen(fls: Any | None) -> dict[str, Any]:
    """The sprint's listing screen: free_lead_sourcing.policy() (config/pilot_policy.yaml, normalized the way the refill reads it:
    price_min / price_max / min_dom / units_max), else that module's MAX_UNITS, else SCREEN_FALLBACK. The unit cap never goes past 4
    (the policy is non-institutional residential 1-4 units)."""
    screen = dict(SCREEN_FALLBACK)
    try:
        pol = fls.policy() if fls is not None and hasattr(fls, "policy") else {}
    except Exception:                                           # noqa: BLE001 - an unreadable policy means the shipped numbers
        pol = {}
    pol = pol if isinstance(pol, dict) else {}
    for key in ("price_min", "price_max", "min_dom"):
        value = pol.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            screen[key] = value
    units = pol.get("units_max")
    if units is None and fls is not None:
        units = getattr(fls, "MAX_UNITS", None)
    if isinstance(units, int) and not isinstance(units, bool) and 1 <= units <= SCREEN_FALLBACK["units_max"]:
        screen["units_max"] = units
    return screen


def screen_problem(row: dict[str, Any], screen: dict[str, Any]) -> tuple[str, str] | None:
    """(bucket, code) when a pack listing is outside the sprint's listing screen, else None: the ask outside the price band, fewer days on
    market than the minimum with no price cut, more units than allowed. A row that doesn't state its ask (or its days on market, when it
    shows no price cut) can't be screened: needs_verification."""
    asks = money_all(row.get("AskingPrice"))
    if not asks:
        return "needs_verification", "no_ask"
    if not screen["price_min"] <= asks[0] <= screen["price_max"]:
        return "blocked", "policy_price"
    dom = days_listed(row.get("DOM"))
    cut = esp.first_int(row.get("PriceCutCount")) > 0
    if not cut and dom is None:
        return "needs_verification", "no_dom"
    if not cut and dom < screen["min_dom"]:
        return "blocked", "policy_dom"
    if units_of(row.get("Beds/Baths"), row.get("SellerType_Signal")) > screen["units_max"]:
        return "blocked", "policy_units"
    return None


def evidence(audit: dict[str, Any] | None) -> dict[str, Any]:
    """The listing lookup's office / broker / listing record, in the shapes the sender's pre-send gate reads (audit.office, audit.broker,
    audit.raw), photo fields dropped. Empty when the lookup returned nothing usable."""
    if not isinstance(audit, dict):
        return {}
    office, broker, raw = audit.get("office"), audit.get("broker"), audit.get("raw")
    office = {"name": office} if isinstance(office, str) else office
    broker = {"name": broker} if isinstance(broker, str) else broker
    out: dict[str, Any] = {}
    if isinstance(office, dict) and any(str(office.get(k) or "").strip() for k in ("name", "email", "href")):
        out["office"] = {k: str(office.get(k) or "").strip() for k in ("name", "email", "href") if str(office.get(k) or "").strip()}
    if isinstance(broker, dict) and str(broker.get("name") or "").strip():
        out["broker"] = {"name": str(broker["name"]).strip()}
    if isinstance(raw, dict) and raw:
        out["raw"] = no_photos(raw)
    return out


def _bad_mls() -> re.Pattern[str]:
    """The sniper's MLS-status pattern (Active Under Contract, Contingent, Kick Out, Hold ...), the one free_lead_sourcing screens with."""
    try:
        sniper = sys.modules.get("bom_price_drop_sniper") or importlib.import_module("bom_price_drop_sniper")
        return sniper.BAD_MLS
    except Exception:                                           # noqa: BLE001 - this module's own pattern stands in
        return NOT_FOR_SALE


def not_for_sale(audit: dict[str, Any]) -> bool:
    """The lookup shows the house pending, contingent, sold, coming soon or off the market: no cold opener (it would only waste a slot)."""
    listing = audit.get("listing") if isinstance(audit.get("listing"), dict) else {}
    raw = audit.get("raw") if isinstance(audit.get("raw"), dict) else {}
    flags = raw.get("flags") if isinstance(raw.get("flags"), dict) else {}
    if str(listing.get("status") or "").strip().lower() in BAD_STATUS or any(flags.get(k) for k in ("is_pending", "is_contingent", "is_coming_soon")):
        return True
    mls = str(listing.get("mls_status") or "")
    return bool(mls and _bad_mls().search(mls))


def agent_changed(lead: Lead, audit: dict[str, Any]) -> bool:
    """The live listing names another agent than the pack (a different address AND no shared name word): the pack's contact is stale."""
    listing = audit.get("listing") if isinstance(audit.get("listing"), dict) else {}
    email = str(listing.get("agent_email") or "").strip().lower()
    theirs = set(re.findall(r"[a-z]{2,}", str(listing.get("agent_name") or "").lower()))
    if not email or email == lead.to or not theirs:
        return False
    return not (theirs & set(re.findall(r"[a-z]{2,}", lead.agent_name.lower())))


def description_of(audit: dict[str, Any] | None) -> str:
    raw = (audit or {}).get("raw") if isinstance((audit or {}).get("raw"), dict) else {}
    desc = raw.get("description") if isinstance(raw, dict) else None
    return str((desc or {}).get("text") or "") if isinstance(desc, dict) else str(desc or "")


# -- refusals -------------------------------------------------------------------------------------------------------------------------------
def refusal_code(item: dict[str, Any], refusal: Any) -> str | None:
    """A short code for a national_autopilot.refusal() result (None = no refusal)."""
    if refusal is None:
        return None
    if isinstance(refusal, (tuple, list)):
        reason = str(refusal[1] if len(refusal) > 1 else refusal[0] if refusal else "")
    else:
        reason = str(refusal)
    gate = _GATE_KIND.match(reason)
    if gate:
        if gate.group(1) == "stale_brokerage" and _SITE_UNREAD.search(reason):
            return SITE_UNVERIFIED                              # the site was never read: needs_verification, asked again next run
        return gate.group(1)
    for code, pattern in _REFUSAL_CODES:
        if pattern.search(reason):
            return code
    state = str(item.get("state") or "").upper()
    if state == "NJ" or state in na.state_rules().blocked:
        return "blocked_state"
    if reason == cold_guard.risky_address(str(item.get("to") or "")):
        return "risky_address"
    if reason == na.state_block(item):
        return "state_gate"
    return "other"


def bucket_of(code: str | None, *, live: bool) -> str:
    """eligible | already_contacted | needs_verification | quarantine | blocked. Offline the gate can't open the agent's site, so a
    brokerage mismatch found offline waits for --live-check instead of being quarantined; live, a mismatch whose site could not be read
    (site_unverified: a time-out, an empty page) waits for the next run the same way, so one network blip never closes the address."""
    if code is None or code in ELIGIBLE_CODES:
        return "eligible"
    if code in ("already_written", "company_emailed"):
        return "already_contacted"
    if code in VERIFY_CODES or (code == "stale_brokerage" and not live):
        return "needs_verification"
    return "quarantine" if code in QUARANTINE_CODES else "blocked"


def quarantine_scope(code: str) -> str:
    """"address" for a quarantine about the recipient (stop list, bounce, role / relay inbox, dead domain, stale brokerage), else "listing"
    (bank-owned, a blocked state, the owner): free_lead_sourcing's refill skips the agent's other listings only for an "address" row."""
    return "address" if code in ADDRESS_QUARANTINE_CODES else "listing"


def gate_after_time_hold(item: dict[str, Any], *, partner: bool, live: bool) -> tuple[str, str] | None:
    """refusal() returns a time-of-day hold before its pre-send gate runs, so for such an item the gate is run here (the same call, the
    same 30-second time box): an import at 6 AM must not treat a stale-brokerage or bank-owned listing as eligible."""
    gate = pg.partner_gate(item, live=live) if partner else pg.deal_gate(item, live=live, require_verified=na.GATE_REQUIRE_VERIFIED)
    return None if gate.ok else (("hold" if gate.hold else "permanent"), gate.text())


def contact_skip(hit: tuple[str, str]) -> tuple[str, str]:
    """(bucket, code) for one of export_sms_pack's prior-contact skips."""
    flag, why = hit
    if flag == esp.SKIP_STOP:
        return "blocked", "stop_list"
    if flag == esp.SIGNED_ONLY:
        return "signed", "signed_deals_only"
    if flag == esp.SKIP_QUEUED:
        return "already_contacted", "already_queued"
    if flag == esp.SKIP_EMAILED:
        return "already_contacted", "company_emailed" if "domain" in why else "already_emailed"
    if flag == esp.SKIP_ACTIVE:
        if why.startswith("operator's warm list"):
            return "already_contacted", "warm_list"
        if why.startswith("thread ledger"):
            return "already_contacted", "thread_marked"
        return "already_contacted", "street_emailed"
    return "blocked", "other"


def with_disclosure(text: str, state: str, kind: str) -> str:
    """A text whose state needs statutory lines (Indiana) gets them first, word for word, as export_sms_pack writes its texts."""
    rules = na.state_rules()
    if sg.disclosure_problem(state, kind, text, rules) is None:
        return text
    return " ".join(sg.disclosure_lines(state, rules) + [text])


def clean_item(item: Any, *, to: str, kind: str) -> tuple[dict[str, Any] | None, str | None]:
    """The built item checked for the sender's sake: the fields the loader needs, numbers that sort, a cold (never warm) shape, and the
    state's statutory lines on the body. (None, code) when it can't be a cold first touch."""
    if not isinstance(item, dict):
        return None, "build_incomplete"
    item = dict(item)
    item["to"] = str(item.get("to") or to).strip().lower()
    for k in NUMERIC_KEYS:
        if k not in item:
            continue
        value = item[k]
        if value is None:
            if k == "priority":
                item.pop(k)                                     # the partner loader runs float(priority): None would drop the whole track
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            try:
                value = float(str(value).replace(",", "").replace("$", ""))
            except ValueError:
                value = None
        if value is None or value != value or value in (float("inf"), float("-inf")):
            item.pop(k)                                         # a number the sender can't sort on is dropped (it has a default for each)
        else:
            item[k] = value
    if kind == "partner":
        item["track"] = "partner"
    elif item.get("track") == "partner":
        return None, "build_invalid"
    if na.is_warm(item) or item.get("in_reply_to") or item.get("alternate") or str(item.get("kind") or "") == "touch2":
        return None, "build_invalid"
    need = REQUIRED_PARTNER_KEYS if kind == "partner" else REQUIRED_ITEM_KEYS
    if any(not str(item.get(k) or "").strip() for k in need) or "@" not in item["to"]:
        return None, "build_incomplete"
    item["state"] = str(item["state"]).strip().upper()
    item["body"] = na.ensure_state_disclosure(str(item["body"]), item["state"], sg.BUYER_MARKETING if kind == "partner" else sg.LISTING_INQUIRY)
    return item, None


# -- the buyer registry ---------------------------------------------------------------------------------------------------------------------
def load_registry(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"buyers": []}
    except (OSError, ValueError) as exc:
        raise RegistryError(f"can't read {path.name} ({type(exc).__name__}); fix or move it before importing") from exc
    rows = raw if isinstance(raw, list) else raw.get("buyers") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise RegistryError(f"{path.name} is not a buyer list")
    return {**(raw if isinstance(raw, dict) else {}), "buyers": [r for r in rows if isinstance(r, dict)]}


def registry_entry(row: dict[str, Any], *, source: str, now_iso: str) -> dict[str, Any] | None:
    """A pack buyer -> a registry row: SAFE buyers keep their e-mail, SMS-only buyers carry e-mail "" and their phone. None = no way to reach them."""
    verdict = str(row.get("email_verdict") or "")
    email = chosen_email(row, "Verified_Email") if verdict == ev.SAFE else ""
    display, digits = esp.textable_phone(row.get("Phone"))
    if not email and not digits:
        return None
    return {"name": " ".join(str(row.get("Contact_or_Company") or "").split()), "email": email, "market": str(row.get("Market") or "").strip(),
            "box": str(row.get("Target_ZIPs_or_Box") or "").strip(), "outreach_class": STANDARD, "role": str(row.get("Role") or "").strip(),
            "phone": display, "channel": "email" if email else "sms", "email_verdict": verdict or ev.CATCH_ALL, "source": source,
            "added_at": now_iso, "updated_at": now_iso}


def operator_entry(raw: Any, *, now_iso: str) -> dict[str, Any]:
    """A buy-box reply the operator typed in (--add-buyer / --buyers-file) -> a registry row. Raises InputError on a row that can't be used.
    An address the buyer wrote to us from is live by their own reply (LIVE_REPLY); a catch-all or unverified one is never kept for e-mail."""
    if not isinstance(raw, dict):
        raise InputError("each --add-buyer / --buyers-file entry must be a JSON object")
    got = {k: next((str(raw[a]).strip() for a in aliases if raw.get(a) not in (None, "")), "") for k, aliases in OPERATOR_KEYS.items()}
    if not got["name"]:
        raise InputError("an operator buyer needs a name (name / company)")
    email = got["email"].lower()
    if email and not re.fullmatch(vdp.EMAIL_RE, email):
        raise InputError("an operator buyer's e-mail is not an address")
    display, digits = esp.textable_phone(got["phone"])
    if got["phone"] and not digits:
        raise InputError("an operator buyer's phone is not a phone number")
    verdict = got["email_verdict"].upper() or (LIVE_REPLY if email else ev.CATCH_ALL)
    if verdict not in (ev.SAFE, ev.CATCH_ALL, ev.INVALID, ev.FAIL_CLOSED, LIVE_REPLY):
        raise InputError("email_verdict must be one of the verifier's verdicts or LIVE_REPLY")
    if verdict == ev.INVALID:
        raise InputError("an operator buyer marked INVALID_BLOCKED can't be added")
    if verdict not in (ev.SAFE, LIVE_REPLY):
        email = ""
    if not email and not digits:
        raise InputError("an operator buyer needs an e-mail or a phone")
    return {"name": got["name"], "email": email, "market": got["market"], "box": got["box"], "outreach_class": (got["outreach_class"] or STANDARD).upper(),
            "role": got["role"], "phone": display, "channel": "email" if email else "sms", "email_verdict": verdict,
            "source": got["source"] or "operator", "added_at": now_iso, "updated_at": now_iso}


def channel_of(row: dict[str, Any]) -> str:
    """"email" while the row has an address, else "sms" with a phone, else "none" (a buyer kept only for what the operator knows)."""
    return "email" if row.get("email") else "sms" if phone10(row.get("phone")) else "none"


def drop_bounced_email(row: dict[str, Any], now_iso: str) -> bool:
    """A hard bounce kills the ADDRESS, not the buyer: the address moves to "email_bounced", "email" is blanked (so nothing pitches the
    dead address: engine/ceo_negotiator.load_buyers reads only rows with an e-mail), the verdict says BOUNCED and the channel follows
    what is left (sms with a phone). Every other field, the operator's typed ones included, stays. True when the row changed."""
    email = str(row.get("email") or "").strip().lower()
    if not email:
        return False
    row.update(email="", email_bounced=email, email_verdict=BOUNCED, updated_at=now_iso)
    row["channel"] = channel_of(row)
    return True


def find_row(rows: list[dict[str, Any]], new: dict[str, Any]) -> dict[str, Any] | None:
    """The same buyer: by e-mail, else (an SMS row, or an e-mail row upgrading an SMS row) by phone, else (an entry whose e-mail bounced)
    by that dead address, whether a row still carries it or already moved it to "email_bounced"."""
    email, phone = str(new.get("email") or "").lower(), phone10(new.get("phone"))
    if email:
        hit = next((r for r in rows if str(r.get("email") or "").lower() == email), None)
        if hit is not None or not phone:
            return hit
        return next((r for r in rows if not r.get("email") and phone10(r.get("phone")) == phone), None)
    hit = next((r for r in rows if phone and phone10(r.get("phone")) == phone), None)
    dead = str(new.get("email_bounced") or "").strip().lower()
    if hit is not None or not dead:
        return hit
    return next((r for r in rows if dead in (str(r.get("email") or "").strip().lower(), str(r.get("email_bounced") or "").strip().lower())), None)


def merge_row(old: dict[str, Any], new: dict[str, Any], origin: str, now_iso: str) -> bool:
    """New non-empty values win, except: a pack never overwrites a field the operator typed in, and an SMS-only sighting never takes the
    e-mail off a buyer we can e-mail (it only refreshes the buy box and fills a missing phone). The channel always follows the e-mail.
    True when anything changed."""
    sticky = set(old.get("operator_fields") or [])
    fields = list(INFO_FIELDS)
    if not (new.get("channel") == "sms" and old.get("email")):
        fields += list(CONTACT_FIELDS)
    elif new.get("phone") and not old.get("phone"):
        fields.append("phone")
    changed = False
    for k in fields:
        value = new.get(k)
        if value in (None, "") or (origin == "pack" and k in sticky) or old.get(k) == value:
            continue
        old[k] = value
        changed = True
        if origin == "operator" and k in STICKY_FIELDS:
            sticky.add(k)
    channel = channel_of(old)
    if old.get("channel") != channel:
        old["channel"] = channel
        changed = True
    if origin == "operator" and sorted(sticky) != sorted(old.get("operator_fields") or []):
        old["operator_fields"] = sorted(sticky)
        changed = True
    if changed:
        old["updated_at"] = now_iso
    return changed


def upsert(rows: list[dict[str, Any]], incoming: list[tuple[dict[str, Any], str]], now_iso: str) -> Counter:
    """Add or update each incoming buyer in `rows` (in place). Counts added / updated / unchanged."""
    counts: Counter = Counter()
    for new, origin in incoming:
        old = find_row(rows, new)
        if old is None:
            if origin == "operator":
                new["operator_fields"] = sorted(k for k in STICKY_FIELDS if new.get(k))
            rows.append(new)
            counts["added"] += 1
        else:
            counts["updated" if merge_row(old, new, origin, now_iso) else "unchanged"] += 1
    return counts


# -- the ledger -----------------------------------------------------------------------------------------------------------------------------
class Ledger:
    """What earlier runs did with each row: hashed keys and outcome codes only. "appended", "quarantined" and "sms_queued" are final; a
    "needs_verification" or "blocked" row is tried again on the next run."""
    FINAL = ("appended", "quarantined", "sms_queued")

    def __init__(self, path: Path) -> None:
        self.path = path
        self.changed = False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.rows: dict[str, dict[str, str]] = dict(raw.get("rows") or {}) if isinstance(raw, dict) else {}
        except FileNotFoundError:
            self.rows = {}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise RegistryError(f"can't read {path.name} ({type(exc).__name__}); fix or move it before importing") from exc

    def final(self, key: str) -> dict[str, str] | None:
        rec = self.rows.get(key)
        return rec if isinstance(rec, dict) and rec.get("outcome") in self.FINAL else None

    def mark(self, key: str, outcome: str, code: str, now: datetime) -> None:
        rec = {"outcome": outcome, "code": code, "at": now.astimezone(ET).strftime("%Y-%m-%d")}
        if self.rows.get(key) != rec:
            self.rows[key] = rec
            self.changed = True

    def save(self, now: datetime) -> None:
        if self.changed:
            write_private_json(self.path, {"rows": self.rows, "updated_at": na.utc_iso(now)})


# -- the run --------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Options:
    packs: list[Path]
    dry: bool = False
    offline: bool = False
    live_check: bool = False
    enrich: bool = True
    max_lookups: int = MAX_LOOKUPS
    now: datetime | None = None
    warm: list[str] = field(default_factory=list)
    add_buyers: list[dict[str, Any]] = field(default_factory=list)
    suppress_phones: list[str] = field(default_factory=list)
    suppress_emails: list[str] = field(default_factory=list)
    reason: str = ""
    verify: Callable[[str], dict[str, Any]] | None = None


@dataclass
class Funnel:
    """Every count the run prints. Codes only: no street, name, e-mail or phone ever lands here."""
    packs: list[str] = field(default_factory=list)
    rows: Counter = field(default_factory=Counter)
    eligible: Counter = field(default_factory=Counter)
    appended: Counter = field(default_factory=Counter)
    sms: Counter = field(default_factory=Counter)
    blocked: Counter = field(default_factory=Counter)
    needs_verification: Counter = field(default_factory=Counter)
    already_contacted: Counter = field(default_factory=Counter)
    quarantined: int = 0
    signed_only: set[str] = field(default_factory=set)
    registry: Counter = field(default_factory=Counter)
    verified_buyers_loaded: int = 0
    stop_list_added: int = 0
    work: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)

    def as_dict(self, opts: Options, now: datetime) -> dict[str, Any]:
        return {"at": now.astimezone(ET).isoformat(timespec="seconds"), "dry_run": opts.dry, "offline": opts.offline, "live_check": opts.live_check,
                "packs": self.packs, "rows": dict(self.rows),
                "eligible_now": {"deals": self.eligible["deals"], "partners": self.eligible["partners"]},
                "appended": {"deals": self.appended["deals"], "partners": self.appended["partners"]},
                "sms_only": {"listings": self.sms["listings"], "buyers": self.sms["buyers"], "total": self.sms["listings"] + self.sms["buyers"]},
                "blocked": dict(self.blocked), "blocked_total": sum(self.blocked.values()),
                "needs_verification": dict(self.needs_verification), "needs_verification_total": sum(self.needs_verification.values()),
                "already_contacted": dict(self.already_contacted), "already_contacted_total": sum(self.already_contacted.values()),
                "quarantined": self.quarantined, "verified_buyers_loaded": self.verified_buyers_loaded,
                "signed_deals_only_excluded": len(self.signed_only), "registry": dict(self.registry), "stop_list_added": self.stop_list_added,
                "work": dict(self.work), "errors": dict(self.errors)}


class Importer:
    """One import run: the stop list, the registry, then listings, buyers and texts, each row counted under exactly one outcome."""

    def __init__(self, opts: Options) -> None:
        self.opts = opts
        self.now = opts.now or na.now_et()
        self.live = bool(opts.live_check) and not opts.offline
        self.fun = Funnel()
        self.fls: Any | None = None
        self.rec: Any = None
        self.ledger: Ledger | None = None
        self.warm_keys: set[str] = set()
        self.screen: dict[str, Any] = dict(SCREEN_FALLBACK)
        self.quarantine: list[dict[str, Any]] = []
        self.pending_marks: list[tuple[str, str, str]] = []
        self.dnc: set[str] = set()                              # the true stop list: addresses and @domains (never the bounce list)
        self.bounced: set[str] = set()                          # addresses that hard-bounced: dead addresses, not stopped buyers

    # -- setup ----------------------------------------------------------------------------------------------------------------------------
    def stop_list(self) -> tuple[set[str], set[str]]:
        """Apply --suppress-email / --suppress-phone through the sender's one stop-list writer, before any row is looked at."""
        emails = [e.strip().lower() for e in self.opts.suppress_emails if e.strip()]
        phones = [p for p in (gv.norm_phone(x) or "" for x in self.opts.suppress_phones) if p]
        if not emails and not phones:
            return set(), set()
        if not self.opts.dry:
            self.fun.stop_list_added = na.suppress_global(na.load_state(), addresses=[e for e in emails if not e.startswith("@")],
                                                          domains=[e[1:] for e in emails if e.startswith("@")], phones=phones,
                                                          reason=self.opts.reason, now=self.now)
        return set(emails), set(phones)

    def run(self) -> dict[str, Any]:
        extra_emails, extra_phones = self.stop_list()            # first: a stop request stands even if a pack then fails to load
        verify = self.opts.verify or (cache_verifier() if self.opts.offline else online_verifier())
        sections, dupes = load_packs(self.opts.packs, verify=verify)
        self.fun.packs = [p.name for p in self.opts.packs]
        self.fun.rows.update({k: len(sections[k]) for k in SECTIONS})
        if dupes:
            self.fun.work.update({f"duplicate_{k}_across_packs": n for k, n in dupes.items()})
        self.rec = esp.Records(na.DROPS)
        self.rec.stopped |= extra_emails                         # a dry run shows the effect of a stop it did not write
        self.rec.stopped_phones |= extra_phones
        # Records.stopped folds the bounce list into the stop list (right for cold e-mail: a bounced address gets nothing). The buyer
        # registry keeps them apart: a stop request removes the buyer, a bounce only removes the dead address (registry()).
        st = na.load_state()
        self.dnc = {str(x).strip().lower() for x in st.get("do_not_contact") or []} | na.load_dnc() | extra_emails
        bounced = st.get("bounced") or {}
        self.bounced = {str(x).strip().lower() for x in (bounced.keys() if isinstance(bounced, dict) else bounced)} - {""}
        warm = esp.read_json(na.DROPS / esp.WARM_FILE, {}) or {}  # export_sms_pack's {"streets": [...]}; a bare list is read the same way
        extra = list(self.opts.warm) + list((warm.get("streets") if isinstance(warm, dict) else warm if isinstance(warm, list) else None) or [])
        self.warm_keys = {esp.street_key(s) for s in extra} - {""}
        self.ledger = Ledger(ledger_path())
        self.registry(sections)
        work = sections["safe_listings"] or sections["safe_buyers"] or sections["sms_only_listings"] or sections["sms_only_buyers"]
        self.fls = engine_module("free_lead_sourcing")
        self.screen = listing_screen(self.fls)
        if work and self.fls is None:
            self.fun.errors["free_lead_sourcing_unavailable"] += 1
        elif work:
            self.listings(sections)
            self.partners(sections)
            self.texts(sections)
        if sections["invalid_listings"]:
            self.fun.blocked["invalid_email"] += len(sections["invalid_listings"])
        if not self.opts.dry:
            self.ledger.save(self.now)
        return self.fun.as_dict(self.opts, self.now)

    def earlier(self, key: str) -> bool:
        """A row an earlier run already finished (appended, quarantined or queued for texting): counted, never redone."""
        prior = self.ledger.final(key) if self.ledger is not None else None
        if prior is None:
            return False
        if prior["outcome"] == "quarantined":
            self.fun.blocked[prior.get("code") or "other"] += 1
        elif prior["outcome"] == "sms_queued":
            self.fun.already_contacted["sms_queued_earlier"] += 1
        else:
            self.fun.already_contacted["imported_earlier"] += 1
        return True

    def stopped(self, emails: list[str], phone: str = "") -> bool:
        """On the TRUE stop list: an address (or its @domain) on do_not_contact / the hand-kept file / this run's --suppress-email, or a
        stopped phone. A bounce is not a stop (bounced_email): the buyer behind a dead address may still be texted or written to anew."""
        return any(e and na.dnc_hit(e, self.dnc) for e in emails) or bool(phone and phone10(phone) in self.rec.stopped_phones)

    def bounced_email(self, email: Any) -> bool:
        return bool(email) and str(email).strip().lower() in self.bounced

    def mark(self, key: str, outcome: str, code: str) -> None:
        if self.ledger is not None:
            self.ledger.mark(key, outcome, code, self.now)

    def count(self, bucket: str, code: str) -> None:
        {"blocked": self.fun.blocked, "already_contacted": self.fun.already_contacted,
         "needs_verification": self.fun.needs_verification}.get(bucket, self.fun.blocked)[code] += 1

    # -- the registry ---------------------------------------------------------------------------------------------------------------------
    def registry(self, sections: dict[str, list[dict[str, Any]]]) -> None:
        now_iso = na.utc_iso(self.now)
        incoming: list[tuple[dict[str, Any], str]] = []
        dead: set[str] = set()                                  # the bounced addresses this run kept out of the registry (a count only)
        source = "+".join(self.fun.packs) or SOURCE
        for sec in BUYER_SECTIONS:
            for row in sections[sec]:
                if is_signed_only(row):
                    self.fun.signed_only.add(row_identity("buyers", row))
                    continue
                if sec == "invalid_buyers" or row.get("email_verdict") == ev.INVALID:
                    self.fun.registry["skipped_invalid"] += 1
                    continue
                entry = registry_entry(row, source=source, now_iso=now_iso)
                if entry is None:
                    self.fun.registry["skipped_no_contact"] += 1
                elif self.stopped(vdp.emails_in(row.get("Verified_Email", "")) + [entry["email"]], entry["phone"]):
                    self.fun.registry["skipped_stop_list"] += 1
                elif self.bounced_email(entry["email"]):
                    dead.add(str(entry["email"]).strip().lower())
                    if phone10(entry["phone"]):
                        drop_bounced_email(entry, now_iso)      # the address is dead, the phone is not: an SMS-only buyer
                        incoming.append((entry, "pack"))
                    else:
                        self.fun.registry["skipped_bounced"] += 1     # a pack row whose only way in bounced: nothing to add
                else:
                    incoming.append((entry, "pack"))
        for raw in self.opts.add_buyers:
            entry = operator_entry(raw, now_iso=now_iso)
            if entry["outreach_class"] == SIGNED or is_signed_only(entry):
                self.fun.signed_only.add(entry["email"] or phone10(entry["phone"]) or entry["name"].lower())
            elif self.stopped([entry["email"]], entry["phone"]):
                self.fun.registry["skipped_stop_list"] += 1
            else:
                if self.bounced_email(entry["email"]):          # what the operator typed is kept; only the dead address is not
                    dead.add(str(entry["email"]).strip().lower())
                    drop_bounced_email(entry, now_iso)
                incoming.append((entry, "operator"))
        path = registry_path()
        doc = load_registry(path)
        rows = doc["buyers"]
        counts = upsert(rows, incoming, now_iso)
        # Only the true stop list removes a buyer (an address, its @domain or a phone; a dead address the row carries counts too).
        keep = [r for r in rows if not self.stopped([str(r.get("email") or ""), str(r.get("email_bounced") or "")], str(r.get("phone") or ""))]
        removed = len(rows) - len(keep)
        swept = 0
        for r in keep:                                           # a bounce never deletes a row (the operator's typed fields stay)
            email = str(r.get("email") or "").strip().lower()
            if self.bounced_email(email) and drop_bounced_email(r, now_iso):
                dead.add(email)
                swept += 1
        self.fun.registry.update({k: v for k, v in counts.items() if v})
        if removed:
            self.fun.registry["removed_stop_list"] = removed
        if dead:
            self.fun.registry["email_bounced"] = len(dead)
        self.fun.registry["rows"] = len(keep)
        self.fun.verified_buyers_loaded = sum(1 for r in keep if r.get("email") and str(r.get("outreach_class") or "") != SIGNED)
        if not self.opts.dry and (counts["added"] or counts["updated"] or removed or swept):
            write_private_json(path, {**doc, "buyers": keep, "updated_at": now_iso})

    # -- listings -> the deal queue -------------------------------------------------------------------------------------------------------
    def listings(self, sections: dict[str, list[dict[str, Any]]]) -> None:
        seen_to: set[str] = set()
        ready: list[Lead] = []
        for row in sorted(sections["safe_listings"], key=lambda r: -esp.priority(r)[0]):
            lead = parse_lead(row)
            if lead is None:
                self.fun.blocked["unreadable_row"] += 1
                continue
            hit = esp.listing_check(row, self.rec, self.warm_keys) or esp.email_agent_check(row, self.rec)
            if hit:
                self.count(*contact_skip(hit))
                continue
            if self.earlier(lead.key):
                continue
            outside = screen_problem(row, self.screen)
            if outside:
                self.count(*outside)
                continue
            if lead.to in seen_to:
                self.fun.blocked["same_agent_in_pack"] += 1
                continue
            seen_to.add(lead.to)
            if lead.state == "NJ" or lead.state in na.state_rules().blocked:
                self.to_quarantine(lead, "blocked_state", "the state is closed to automated outreach")
            elif cold_guard.risky_address(lead.to):
                self.to_quarantine(lead, "risky_address", "a role, relay or retired address")
            else:
                ready.append(lead)
        built: list[tuple[Lead, dict[str, Any]]] = []
        for lead in ready:
            item = self.prepare(lead)
            if item is not None:
                built.append((lead, item))
        eligible: list[tuple[Lead, dict[str, Any]]] = []
        for (lead, item), (code, bucket) in zip(built, self.judge([it for _, it in built], partner=False)):
            if bucket == "eligible":
                eligible.append((lead, item))
            elif bucket == "quarantine":
                self.to_quarantine(lead, code or "other", "refused by the sender's gates", item_id=str(item.get("id") or ""))
            else:
                self.count(bucket, code or "other")
                if bucket in ("blocked", "needs_verification"):
                    self.mark(lead.key, bucket, code or "other")
        self.fun.eligible["deals"] += len(eligible)
        self.append([it for _, it in eligible], "deals", [lead.key for lead, _ in eligible])
        self.flush_quarantine()

    def prepare(self, lead: Lead) -> dict[str, Any] | None:
        """Lookup -> still for sale with the same agent -> public data -> the pilot's seller screen -> numbers -> the item. None (counted)
        when the listing stops on the way."""
        audit, why = self.audit(lead)
        if why:
            self.fun.needs_verification[why] += 1
            self.mark(lead.key, "needs_verification", why)
            return None
        if not_for_sale(audit):
            self.fun.blocked["not_for_sale"] += 1
            self.mark(lead.key, "blocked", "not_for_sale")
            return None
        if agent_changed(lead, audit):
            self.fun.needs_verification["listing_agent_changed"] += 1
            self.mark(lead.key, "needs_verification", "listing_agent_changed")
            return None
        public = self.enrich(lead)
        blocked_by_public = bool(public and public.get("block_reason"))
        pilot = None if blocked_by_public else self.pilot_block(lead, audit, public)
        if pilot == PILOT_CHECK_FAILED or ((blocked_by_public or pilot) and self.parcel_list_problem()):
            self.fun.blocked[PILOT_CHECK_FAILED] += 1            # the screen itself failed: held back and retried, never quarantined
            self.mark(lead.key, "blocked", PILOT_CHECK_FAILED)
            return None
        if blocked_by_public:
            self.to_quarantine(lead, "public_data", str(public.get("block_reason"))[:80])
            return None
        if pilot:
            self.to_quarantine(lead, "pilot_policy", pilot[:80])
            return None
        uw = self.underwrite(lead, audit, public)
        try:
            item = self.fls.build_deal_item(self.deal_facts(lead, audit), source=SOURCE, id_prefix=ID_PREFIX, now=self.now, public_data=public,
                                            underwriting=uw)
        except Exception as exc:                                # noqa: BLE001 - one row's build failure never stops the import
            self.fun.blocked["build_error"] += 1
            self.fun.errors[f"build_deal_item:{type(exc).__name__}"] += 1
            return None
        item, problem = clean_item(item, to=lead.to, kind="deal")
        if problem:
            self.fun.blocked[problem] += 1
            return None
        aud = dict(item.get("audit") or {}) if isinstance(item.get("audit"), dict) else {}
        for k, v in evidence(audit).items():
            if not aud.get(k):
                aud[k] = v
            elif k == "office" and isinstance(aud[k], dict):    # keep the lookup's office fields the build left out (the gate matches the href too)
                aud[k] = {**v, **{f: x for f, x in aud[k].items() if str(x or "").strip()}}
        item["audit"] = aud
        item["email_verdict"] = ev.SAFE                        # the pack's verifier called this address safe (chosen_email)
        return item

    def deal_facts(self, lead: Lead, audit: dict[str, Any] | None) -> dict[str, Any]:
        """What free_lead_sourcing.build_deal_item reads: the pack's facts, the lookup's evidence at the top level (office / broker / raw),
        and what ranks the opener (price cut, days on market, the seller-signal words, units)."""
        listing = (audit or {}).get("listing") if isinstance((audit or {}).get("listing"), dict) else {}
        c: dict[str, Any] = {
            "agent_name": lead.agent_name, "agent_email": lead.to, "to": lead.to, "email_verdict": ev.SAFE, "agent_phone": lead.phone,
            "street": lead.street, "city": lead.city, "state": lead.state, "zip": lead.zip, "market": lead.city, "ask": lead.ask,
            "dom": lead.dom, "price_cut": lead.cuts > 0, "distress": signal_words(lead.signal), "units": lead.units, "beds": lead.beds,
            "baths": lead.baths, "sqft": lead.sqft, "year_built": lead.year_built, "description": " ".join(filter(None, (lead.signal, description_of(audit)))),
            "url": str(listing.get("url") or lead.url or ""), "listing_id": str(listing.get("listing_id") or ""),
        }
        if lead.county:
            c["county"], c["county_fips"] = lead.county
        c.update(evidence(audit))
        return c

    def audit(self, lead: Lead) -> tuple[dict[str, Any] | None, str | None]:
        """One live listing lookup for the gate's evidence. Every reason it can't be had is a needs_verification code."""
        if self.opts.offline:
            return None, "offline"
        if self.provider_refused():
            return None, "provider_blocked"                     # the listing source refused us: nothing more is asked this run
        if self.fun.work["listing_lookups"] >= self.opts.max_lookups:
            return None, "lookup_budget"
        self.fun.work["listing_lookups"] += 1
        try:
            found = self.fls.listing_audit(lead.street, lead.city, lead.state, lead.zip)
        except Exception as exc:                                # noqa: BLE001 - a lookup failure is "can't confirm", never a crash
            self.fun.errors[f"listing_audit:{type(exc).__name__}"] += 1
            return None, "audit_error"
        if not isinstance(found, dict):
            return None, "provider_blocked" if self.provider_refused() else "no_listing_record"
        if not evidence(found):
            return None, "no_listing_evidence"
        return found, None

    def provider_refused(self) -> bool:
        """free_lead_sourcing.provider_blocked(): the listing provider refused us (or robots.txt does not allow the lookup), so every
        later lookup would come back empty. Counted as provider_blocked, never as "no listing record"."""
        fn = getattr(self.fls, "provider_blocked", None)
        try:
            return bool(fn()) if callable(fn) else False
        except Exception:                                       # noqa: BLE001 - an unreadable flag is not a refusal
            return False

    def enrich(self, lead: Lead) -> dict[str, Any] | None:
        if self.opts.offline or not self.opts.enrich:
            return None
        mod = engine_module("public_data_enricher")
        if mod is None or not hasattr(mod, "enrich"):
            self.fun.errors["public_data_enricher_unavailable"] = 1
            return None
        record = {"street": lead.street, "city": lead.city, "state": lead.state, "zip": lead.zip, "beds": lead.beds, "units": lead.units}
        if lead.county:
            record["county_fips"] = lead.county[1]
        try:
            res = mod.enrich(record, budget_seconds=ENRICH_SECONDS)
        except Exception as exc:                                # noqa: BLE001 - enrichment is optional: the row goes on without it
            self.fun.errors[f"enrich:{type(exc).__name__}"] += 1
            return None
        if not isinstance(res, dict):
            return None
        self.fun.work["enriched"] += 1
        return res["public_data"] if isinstance(res.get("public_data"), dict) else res

    def pilot_block(self, lead: Lead, audit: dict[str, Any] | None, public: dict[str, Any] | None) -> str | None:
        """The Dec 2026 pilot policy's own seller screen (offer_math.pilot_block_reason: bank / REO, auction, receiver, land bank,
        institutional owners and iBuyers, government), on the owner the public record names and the listing's own words."""
        om = engine_module("offer_math")
        fn = getattr(om, "pilot_block_reason", None) if om else None
        if fn is None:
            return None
        parcel = (public or {}).get("parcel") if isinstance((public or {}).get("parcel"), dict) else {}
        raw = (audit or {}).get("raw") if isinstance((audit or {}).get("raw"), dict) else {}
        try:
            why = fn(owner_name=parcel.get("owner_entity"), owner_kind=parcel.get("owner_kind"), listing_text=" ".join(filter(None, (lead.signal, description_of(audit)))),
                     flags=raw.get("flags") if isinstance(raw.get("flags"), dict) else None, parcel_id=parcel.get("parcel_id"))
        except Exception as exc:                                # noqa: BLE001 - a broken screen holds the row back (blocked, retried next run)
            self.fun.errors[f"pilot_block_reason:{type(exc).__name__}"] += 1
            return PILOT_CHECK_FAILED
        return str(why) if why else None

    def parcel_list_problem(self) -> bool:
        """offer_math.pilot_blocked_parcels_problem(): while the operator's never-pursue list can't be read, the policy (and the enricher,
        which asks it) blocks EVERY parcel, so a block seen then is not a verdict about this house: the row is held back
        (pilot_check_failed) and tried again on the next run, never quarantined. No such function (an older offer_math) = no problem."""
        om = engine_module("offer_math")
        fn = getattr(om, "pilot_blocked_parcels_problem", None) if om else None
        if not callable(fn):
            return False
        try:
            return bool(fn())
        except Exception as exc:                                # noqa: BLE001 - can't tell: hold the row back (never a final block)
            self.fun.errors[f"pilot_blocked_parcels_problem:{type(exc).__name__}"] += 1
            return True

    def underwrite(self, lead: Lead, audit: dict[str, Any] | None, public: dict[str, Any] | None) -> dict[str, Any] | None:
        """offer_math.dec2026_dual_exit on the pack's conservative ARV (its low end), with rehab from free_lead_sourcing.estimate_rehab (the
        listing's condition words priced on the Midwest scopes, never under medium), the way the refill underwrites. Informational for
        Touch 1 (it is price-free); it rides on the item for the negotiator and ranks it (cash_buyer_max / check70)."""
        if not lead.arv_low or not lead.ask:
            self.fun.work["no_arv"] += 1
            return None
        om = engine_module("offer_math")
        fn = getattr(om, "dec2026_dual_exit", None) if om else None
        helper = getattr(self.fls, "estimate_rehab", None)
        if fn is None or helper is None:
            self.fun.errors["underwriter_unavailable"] = 1
            return None
        public = public or {}
        parcel = public.get("parcel") if isinstance(public.get("parcel"), dict) else {}
        fmr = public.get("fmr") if isinstance(public.get("fmr"), dict) else {}
        velocity = public.get("velocity") if isinstance(public.get("velocity"), dict) else {}
        try:
            rehab = helper(lead.sqft, " ".join(filter(None, (lead.signal, description_of(audit)))), units=lead.units)
            res = fn(arv=float(lead.arv_low), rehab=float(rehab["rehab"]), ask=float(lead.ask), state=lead.state,
                     county=county_from(public.get("geo") if isinstance(public.get("geo"), dict) else {}, lead), units=lead.units,
                     beds=lead.beds, fmr_rents=fmr.get("rents") if isinstance(fmr.get("rents"), dict) else None,
                     annual_taxes=parcel.get("annual_taxes"), flood=public.get("flood") if isinstance(public.get("flood"), dict) else None,
                     velocity_haircut_pct=float(velocity.get("haircut_pct") or 0.0))
        except Exception as exc:                                # noqa: BLE001 - no numbers is not a reason to drop a price-free opener
            self.fun.errors[f"underwrite:{type(exc).__name__}"] += 1
            return None
        if not isinstance(res, dict):
            return None
        self.fun.work["underwritten"] += 1
        self.fun.work["viable" if res.get("viable") else "not_viable"] += 1
        return {**res, "arv": float(lead.arv_low), "arv_source": "research_pack_conservative_low", "rehab": rehab["rehab"],
                "rehab_scope": rehab.get("scope"), "rehab_basis": rehab.get("basis"), "sqft_assumed": rehab.get("sqft_assumed")}

    # -- buyers -> the partner queue ------------------------------------------------------------------------------------------------------
    def partners(self, sections: dict[str, list[dict[str, Any]]]) -> None:
        seen_to: set[str] = set()
        seen_domains: set[str] = set()
        built: list[tuple[str, dict[str, Any]]] = []
        for row in sections["safe_buyers"]:
            if is_signed_only(row):
                self.fun.signed_only.add(row_identity("buyers", row))
                continue
            hit = esp.buyer_check(row, self.rec)
            if hit:
                bucket, code = contact_skip(hit)
                if bucket != "signed":
                    self.count(bucket, code)
                continue
            to = chosen_email(row, "Verified_Email")
            if not to:
                self.fun.needs_verification["no_safe_address"] += 1
                continue
            if self.stopped([], esp.textable_phone(row.get("Phone"))[1]):
                self.fun.blocked["stop_list"] += 1                # a buyer who texted STOP gets no e-mail either
                continue
            key = hashed("buyer", to)
            if self.earlier(key):
                continue
            domain = to.rsplit("@", 1)[1]
            if to in seen_to or (domain not in na.FREE_MAIL and domain in seen_domains):
                self.fun.blocked["same_company_in_pack"] += 1
                continue
            seen_to.add(to)
            seen_domains.add(domain)
            if cold_guard.risky_address(to):
                self.fun.blocked["risky_address"] += 1
                self.mark(key, "blocked", "risky_address")
                continue
            person, company = split_contact(row.get("Contact_or_Company"))
            city, st = esp.market(row)
            b = {"contact_name": person, "company": company, "market": city, "state": st, "to": to, "email": to, "email_verdict": ev.SAFE,
                 "phone": esp.textable_phone(row.get("Phone"))[0]}
            try:
                item = self.fls.build_partner_item(b, source=SOURCE, now=self.now)
            except Exception as exc:                            # noqa: BLE001
                self.fun.blocked["build_error"] += 1
                self.fun.errors[f"build_partner_item:{type(exc).__name__}"] += 1
                continue
            item, problem = clean_item(item, to=to, kind="partner")
            if problem:
                self.fun.blocked[problem] += 1
                continue
            item["email_verdict"] = ev.SAFE
            built.append((key, item))
        eligible: list[tuple[str, dict[str, Any]]] = []
        for (key, item), (code, bucket) in zip(built, self.judge([it for _, it in built], partner=True)):
            if bucket == "eligible":
                eligible.append((key, item))
                continue
            shown = "blocked" if bucket == "quarantine" else bucket          # buyers are never quarantined: the refill only screens listings
            self.count(shown, code or "other")
            if shown != "already_contacted":
                self.mark(key, shown, code or "other")
        self.fun.eligible["partners"] += len(eligible)
        self.append([it for _, it in eligible], "partners", [k for k, _ in eligible])

    # -- shared: judge, append, quarantine -------------------------------------------------------------------------------------------------
    def judge(self, items: list[dict[str, Any]], *, partner: bool) -> list[tuple[str | None, str]]:
        """free_lead_sourcing.check_items (the sender's own refusal() per item) -> (code, bucket) per item, in order."""
        if not items:
            return []
        try:
            results = list(self.fls.check_items(items, track=PARTNER_TRACK if partner else DEAL_TRACK, live=self.live))
        except Exception as exc:                                # noqa: BLE001 - nothing is appended on a failed check
            self.fun.errors[f"check_items:{type(exc).__name__}"] += 1
            return [("check_failed", "blocked")] * len(items)
        if len(results) != len(items):
            self.fun.errors["check_items:wrong_length"] += 1
            return [("check_failed", "blocked")] * len(items)
        out: list[tuple[str | None, str]] = []
        for item, res in zip(items, results):
            refusal = res[1] if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], dict) else res
            probe = {**item, **({"track": "partner"} if partner else {})}
            code = refusal_code(probe, refusal)
            if code == "time_of_day":
                code = refusal_code(probe, gate_after_time_hold(probe, partner=partner, live=self.live)) or code
            out.append((code, bucket_of(code, live=self.live)))
        return out

    def append(self, items: list[dict[str, Any]], queue: str, keys: list[str]) -> None:
        if not items:
            return
        if self.opts.dry:
            self.fun.appended[queue] += len(items)               # what a real run would append: nothing is written and nothing is marked
            return
        try:
            res = self.fls.append_items(items, queue=queue, hold=False)
        except Exception as exc:                                # noqa: BLE001 - e.g. the queue lock timed out: nothing is marked, the next run retries
            self.fun.errors[f"append_items:{type(exc).__name__}"] += 1
            return
        added = res.get("added") if isinstance(res, dict) else None
        self.fun.appended[queue] += int(added if isinstance(added, (int, float)) else len(items))
        if isinstance(res, dict) and res.get("skipped_dupes"):
            self.fun.work[f"{queue}_already_in_queue"] += int(res["skipped_dupes"])      # landed there between the check and the write
        for key in keys:
            self.mark(key, "appended", queue)

    def to_quarantine(self, lead: Lead, code: str, detail: str, *, item_id: str = "") -> None:
        self.fun.blocked[code] += 1
        self.fun.quarantined += 1
        self.quarantine.append({"to": lead.to, "street": lead.street, "city": lead.city, "state": lead.state, "zip": lead.zip,
                                "reason": f"{code}: {detail}"[:200], "scope": quarantine_scope(code), "source": SOURCE, "id": item_id or None,
                                "agent_name": lead.agent_name})
        self.pending_marks.append((lead.key, "quarantined", code))

    def flush_quarantine(self) -> None:
        rows, marks = self.quarantine, self.pending_marks
        self.quarantine, self.pending_marks = [], []
        if not rows or self.opts.dry:
            return
        try:
            self.fls.quarantine_add(rows)
        except Exception as exc:                                # noqa: BLE001 - not marked: the next run quarantines them again
            self.fun.errors[f"quarantine_add:{type(exc).__name__}"] += 1
            return
        for key, outcome, code in marks:
            self.mark(key, outcome, code)

    # -- CATCH_ALL rows -> the SMS queue --------------------------------------------------------------------------------------------------
    def texts(self, sections: dict[str, list[dict[str, Any]]]) -> None:
        rules = na.state_rules()
        out: list[tuple[str, str, dict[str, Any]]] = []
        seen_phones: set[str] = set()

        for row in sorted(sections["sms_only_listings"], key=lambda r: -esp.priority(r)[0]):
            if row.get("email_verdict") != ev.CATCH_ALL:
                self.fun.needs_verification["email_unverified"] += 1
                continue
            hit = esp.listing_check(row, self.rec, self.warm_keys)
            if hit:
                self.count(*contact_skip(hit))
                continue
            display, digits = esp.textable_phone(row.get("Agent_Phone"))
            street, (city, state), zip_code = street_of(row.get("Address")), esp.market(row), esp.zip5(row)
            if not digits or not street:
                self.fun.blocked["no_textable_phone" if not digits else "unreadable_row"] += 1
                continue
            if self.stopped([], digits):
                self.fun.blocked["stop_list"] += 1
                continue
            key = hashed("sms-listing", esp.street_key(street), zip_code, digits)
            if self.earlier(key):
                continue
            outside = screen_problem(row, self.screen)
            if outside:
                self.count(*outside)
                continue
            if digits in seen_phones:
                self.fun.blocked["same_phone_in_pack"] += 1
                continue
            agent = str(row.get("ListingAgent_Name") or "").strip()
            try:
                text = self.fls.sms_listing_text({"agent_name": agent, "street": street, "city": city, "state": state, "zip": zip_code})
            except Exception as exc:                            # noqa: BLE001
                self.fun.blocked["sms_text_error"] += 1
                self.fun.errors[f"sms_listing_text:{type(exc).__name__}"] += 1
                continue
            text = with_disclosure(str(text or ""), state, sg.LISTING_INQUIRY)
            if not text.strip() or sg.blocked_reason(state, sg.LISTING_INQUIRY, text, rules, zip=zip_code, city=city):
                self.fun.blocked["state_gate" if text.strip() else "sms_text_error"] += 1
                continue
            score, why = esp.priority(row)
            seen_phones.add(digits)
            out.append(("listings", key, {"kind": "listing", "phone": display, "email": next(iter(vdp.emails_in(row.get("Agent_Verified_Email", ""))), ""),
                                          "street": street, "city": city, "state": state, "zip": zip_code, "agent_name": agent, "market": city,
                                          "url": str(row.get("Source_URL") or "").strip(), "text": text, "reason": "catch_all", "source": SOURCE,
                                          "priority": score, "why": why}))
        for row in sections["sms_only_buyers"]:
            if is_signed_only(row):
                self.fun.signed_only.add(row_identity("buyers", row))
                continue
            if row.get("email_verdict") != ev.CATCH_ALL:
                self.fun.needs_verification["email_unverified"] += 1
                continue
            hit = esp.buyer_check(row, self.rec)
            if hit:
                bucket, code = contact_skip(hit)
                if bucket != "signed":
                    self.count(bucket, code)
                continue
            display, digits = esp.textable_phone(row.get("Phone"))
            if not digits:
                self.fun.blocked["no_textable_phone"] += 1
                continue
            if self.stopped([], digits):
                self.fun.blocked["stop_list"] += 1
                continue
            key = hashed("sms-buyer", digits)
            if self.earlier(key):
                continue
            if digits in seen_phones:
                self.fun.blocked["same_phone_in_pack"] += 1
                continue
            person, company = split_contact(row.get("Contact_or_Company"))
            city, state = esp.market(row)
            b = {"market": city, "state": state, **({"contact_name": person} if person else {}), **({"company": company} if company else {})}
            try:
                text = self.fls.sms_buyer_text(b)
            except Exception as exc:                            # noqa: BLE001
                self.fun.blocked["sms_text_error"] += 1
                self.fun.errors[f"sms_buyer_text:{type(exc).__name__}"] += 1
                continue
            text = with_disclosure(str(text or ""), state, sg.BUYER_MARKETING)
            if not text.strip() or sg.blocked_reason(state, sg.BUYER_MARKETING, text, rules):
                self.fun.blocked["state_gate" if text.strip() else "sms_text_error"] += 1
                continue
            seen_phones.add(digits)
            out.append(("buyers", key, {"kind": "buyer", "phone": display, "email": next(iter(vdp.emails_in(row.get("Verified_Email", ""))), ""),
                                        "street": "", "name": " ".join(str(row.get("Contact_or_Company") or "").split()), "market": city,
                                        "state": state, "role": str(row.get("Role") or "").strip(), "box": str(row.get("Target_ZIPs_or_Box") or "").strip(),
                                        "text": text, "reason": "catch_all", "source": SOURCE}))
        for kind in ("listings", "buyers"):
            batch = [(key, row) for k, key, row in out if k == kind]
            if not batch:
                continue
            if self.opts.dry:
                self.fun.sms[kind] += len(batch)
                continue
            try:
                res = self.fls.sms_queue_add([row for _, row in batch])
            except Exception as exc:                            # noqa: BLE001 - not marked: the next run offers them again
                self.fun.errors[f"sms_queue_add:{type(exc).__name__}"] += 1
                continue
            added = res.get("added") if isinstance(res, dict) else None
            self.fun.sms[kind] += int(added if isinstance(added, (int, float)) else len(batch))
            if isinstance(res, dict) and res.get("skipped_dupes"):
                self.fun.already_contacted["sms_already_queued"] += int(res["skipped_dupes"])
            if isinstance(res, dict) and res.get("skipped_stop"):
                self.fun.blocked["stop_list"] += int(res["skipped_stop"])
            for key, _ in batch:
                self.mark(key, "sms_queued", "sms")


@contextlib.contextmanager
def run_lock(*, dry: bool) -> Iterator[None]:
    """One import at a time (a dry run takes no lock: it writes nothing)."""
    if dry:
        yield
        return
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    fh = open(folder / LOCK_NAME, "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TimeoutError("another research-pack import is running") from exc
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def run_import(opts: Options) -> dict[str, Any]:
    """The whole import under the single-instance lock. Returns the funnel (counts and codes only)."""
    with run_lock(dry=opts.dry):
        return Importer(opts).run()


# -- the command line ----------------------------------------------------------------------------------------------------------------------
def _when(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InputError("--now must be an ISO date-time") from exc
    return when if when.tzinfo else when.replace(tzinfo=ET)


def options_from(args: argparse.Namespace) -> Options:
    """Parse and check every input before anything is written (a bad buyer entry or stop-list value changes nothing)."""
    packs = list(args.pack or [])
    for p in packs:
        if not p.exists():
            raise InputError(f"no such pack: {p.name}")
    if not packs:
        packs = [p for p in (DEFAULT_PACK, WAVE2_PACK) if p.exists()]
    buyers: list[Any] = []
    for text in args.add_buyer:
        try:
            buyers.append(json.loads(text))
        except ValueError as exc:
            raise InputError("--add-buyer takes one JSON object") from exc
    if args.buyers_file:
        try:
            raw = json.loads(Path(args.buyers_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InputError(f"can't read --buyers-file ({type(exc).__name__})") from exc
        listed = raw if isinstance(raw, list) else raw.get("buyers") if isinstance(raw, dict) else None
        if not isinstance(listed, list):
            raise InputError("--buyers-file must hold a JSON list of buyers, or {\"buyers\": [...]}")
        buyers += listed
    now = _when(args.now)
    stamp = na.utc_iso(now or na.now_et())
    for b in buyers:
        operator_entry(b, now_iso=stamp)                       # validates every entry before anything is written
    phones = [p for p in args.suppress_phone if p.strip()]
    if any(not gv.norm_phone(p) for p in phones):
        raise InputError("--suppress-phone takes a 10-digit US number")
    emails = [e.strip().lower() for e in args.suppress_email if e.strip()]
    if any(not (re.fullmatch(vdp.EMAIL_RE, e) or re.fullmatch(r"@[\w-]+(?:\.[\w-]+)+", e)) for e in emails):
        raise InputError("--suppress-email takes an address or an @domain")
    if (phones or emails) and not REASON_CODE.fullmatch(args.reason or ""):
        raise InputError("a stop-list entry needs --reason CODE (lowercase letters, digits, _ : . -)")
    if not packs and not (buyers or phones or emails):
        raise InputError("no research pack found: pass --pack PATH")
    if args.max_lookups < 0:
        raise InputError("--max-lookups must be 0 or more")
    return Options(packs=packs, dry=args.dry_run, offline=args.offline, live_check=args.live_check, enrich=not args.no_enrich,
                   max_lookups=args.max_lookups, now=now, warm=list(args.warm), add_buyers=buyers, suppress_phones=phones,
                   suppress_emails=emails, reason=args.reason or "")


def summary_lines(s: dict[str, Any]) -> list[str]:
    """The funnel as a short report: counts and reason codes only."""
    def codes(d: dict[str, int]) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))) or "none"

    rows = s["rows"]
    mode = " (dry run: nothing written)" if s["dry_run"] else ""
    mode += ", offline" if s["offline"] else ", live check" if s["live_check"] else ""
    verb = "would append" if s["dry_run"] else "appended"
    reg = s["registry"]
    return [
        f"Research pack import {s['at'][:16].replace('T', ' ')} ET{mode}: {', '.join(s['packs']) or 'no pack'}",
        f"  rows: {rows.get('safe_listings', 0)} safe listings, {rows.get('sms_only_listings', 0)} SMS-only listings, {rows.get('invalid_listings', 0)} invalid "
        f"listings, {rows.get('safe_buyers', 0)} safe buyers, {rows.get('sms_only_buyers', 0)} SMS-only buyers, {rows.get('invalid_buyers', 0)} invalid buyers",
        f"eligible_now: deals {s['eligible_now']['deals']}, partners {s['eligible_now']['partners']}",
        f"{verb}: deals {s['appended']['deals']}, partners {s['appended']['partners']}",
        f"sms_only: {s['sms_only']['total']} (listings {s['sms_only']['listings']}, buyers {s['sms_only']['buyers']})",
        f"blocked: {s['blocked_total']} ({codes(s['blocked'])}); quarantined {s['quarantined']}",
        f"needs_verification: {s['needs_verification_total']} ({codes(s['needs_verification'])})",
        f"already_contacted: {s['already_contacted_total']} ({codes(s['already_contacted'])})",
        f"verified_buyers_loaded: {s['verified_buyers_loaded']} (registry rows {reg.get('rows', 0)}; added {reg.get('added', 0)}, updated "
        f"{reg.get('updated', 0)}, removed by the stop list {reg.get('removed_stop_list', 0)}, bounced addresses dropped "
        f"{reg.get('email_bounced', 0)})",
        f"signed_deals_only_excluded: {s['signed_deals_only_excluded']}",
        f"work: {codes(s['work'])}; stop list +{s['stop_list_added']}",
    ] + ([f"errors: {codes(s['errors'])}"] if s["errors"] else [])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import a verified research pack into the send queues, the buyer registry and the SMS queue (sends nothing)")
    ap.add_argument("--pack", action="append", type=Path, metavar="PATH", help="a verified pack: verify_dec2_pack's .json or a .md pack (repeatable)")
    ap.add_argument("--dry-run", action="store_true", help="write nothing; print what would happen")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true", help="no network: no lookups, no enrichment, offline eligibility, verifier cache only")
    mode.add_argument("--live-check", action="store_true", help="judge eligibility with every mailbox's Gmail Sent and live DNS")
    ap.add_argument("--no-enrich", action="store_true", help="skip the public-data enrichment")
    ap.add_argument("--max-lookups", type=int, default=MAX_LOOKUPS, metavar="N", help="live listing lookups at most (%(default)s)")
    ap.add_argument("--add-buyer", action="append", default=[], metavar="JSON", help="a buy-box reply to add to the registry (repeatable)")
    ap.add_argument("--buyers-file", type=Path, metavar="PATH", help="a JSON list (or {\"buyers\": [...]}) of buy-box replies")
    ap.add_argument("--suppress-phone", action="append", default=[], metavar="PHONE", help="put a phone on the stop list (needs --reason)")
    ap.add_argument("--suppress-email", action="append", default=[], metavar="ADDRESS", help="put an address or @domain on the stop list (needs --reason)")
    ap.add_argument("--reason", default="", metavar="CODE", help="the stop-list reason code")
    ap.add_argument("--warm", action="append", default=[], metavar="STREET", help="another already-active listing, as export_sms_pack takes it")
    ap.add_argument("--now", metavar="ISO", help="the run's clock (Eastern when no zone is given)")
    ap.add_argument("--json", action="store_true", help="print the funnel as JSON")
    args = ap.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()                                               # the verifier's and the enricher's keys; the environment wins
    try:
        summary = run_import(options_from(args))
    except (InputError, RegistryError, TimeoutError) as exc:
        print(f"import_research_pack: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=1, sort_keys=True) if args.json else "\n".join(summary_lines(summary)))
    return 3 if summary["errors"].get("free_lead_sourcing_unavailable") else 0


if __name__ == "__main__":
    raise SystemExit(main())
