#!/usr/bin/env python3
"""Import a verified research pack into the live send queues, the buyer registry and the SMS queue. Sends nothing, ever.

Inputs: --pack PATH (repeatable). By default every one of data/dec2_verified_ready.json (written by scripts/verify_dec2_pack.py),
data/dec2_wave2_pack.md, data/dec2_wave2_partial.md and data/dec2_wave3_pack.md that exists (all git-ignored; a row two packs share is
taken once, from the first). A .md pack is parsed with verify_dec2_pack.parse_tables and its e-mails are checked with engine/email_verifier
(patient: Emailable's "try again" answers retried, a second opinion on an unknown one) the way verify_dec2_pack does it (each row takes the
best verdict among its addresses, same sections). A row the verifier could not confirm (UNVERIFIED_FAIL_CLOSED) gets one more patient check
per run and moves to the section its new verdict says. With --offline or --dry-run only the verifier's own cache is read (nothing is spent),
and an address it never checked is "needs verification", never guessed.

Markets: the pack's MARKET label ("Cincinnati", "Cleveland" ...) gets its state, county and FIPS from config/pilot_policy.yaml `markets:`
(engine.quant_pricing.pilot_policy(); tier 2 markets included; the three tier-1 cities are the fallback). The label is not always the postal
city (a Cincinnati-suburb house), so once the listing lookup matched the house its own city / state / ZIP are used from then on (the item,
the quarantine, the text, the public-data record). A house the policy leaves out (the Ohio point-of-sale-inspection suburbs:
quant_pricing.pilot_market_for's exclude_zips / exclude_cities, and the sniper's own list) is "excluded_area": final, never queued, never
texted.

What happens to each row:
  * SAFE_TO_EMAIL listings, net-new only: not in the deal queue by recipient or street, not on the stop list or bounced, not in the
    sender's send records or log, not marked in thread_status.json, not on the operator's warm list (scripts/export_sms_pack.py), and
    inside the sprint's listing screen (price band, days on market or a price cut, 1-4 units). One live listing lookup each
    (free_lead_sourcing.listing_lookup, else listing_audit; at most --max-lookups) supplies the office / broker / listing record the
    sender's pre-send gate needs, shows whether the house is still for sale with the same agent and gives the house's own city / state /
    ZIP. A lookup that failed ("error": a provider exception) is audit_error and tried again on the next run; "no_record" is
    no_listing_record. Public data (engine/public_data_enricher.enrich) and the Dec 2026 dual-exit numbers (offer_math.dec2026_dual_exit on
    the pack's conservative ARV low end, rehab from free_lead_sourcing.estimate_rehab) ride along. free_lead_sourcing.build_deal_item builds
    the item (ids "RP-...") with the closing-probability ranker's inputs from the pack (days on market, price cuts, units, living area,
    seller-signal words) and the run's buyer density (engine.close_probability.buyer_density_by_zip, once per run), and
    free_lead_sourcing.check_items judges it with the sender's own refusal(). No refusal, or only a time-of-day / DNS time-out hold,
    means eligible: appended UNHELD (the sender re-checks every gate before it sends). A refusal about the lead itself (stop list,
    bounce, role or relay inbox, dead domain, stale brokerage, bank-owned, a blocked state, an institutional owner) is quarantined with
    its reason and never appended. A listing the lookup can't confirm is "needs_verification".
  * The contact waterfall (--enrich-contacts N, default 20 tries a run; 0 turns it off): a listing whose own address can't be cold-mailed
    (CATCH_ALL or none, INVALID, still UNVERIFIED_FAIL_CLOSED after the patient check, a role / relay / strict-filter inbox, or a stale
    brokerage the sender's gate found) and whose agent is a person named in full with a brokerage or a city to go with the name gets one
    engine.contact_enrichment.find_agent_email try for an OFF-domain address of the same agent (the catch-all domain and the dead address are
    excluded, so no verifier credit is spent on them again). The house is confirmed first (the same listing lookup, still for sale, the same
    agent, the public-data and pilot screens), so nothing is spent on a house that can't be mailed. Only a SAFE_TO_EMAIL answer counts: it is
    added to the row's email_checks (source "contact_enrichment:<where it was found>") and the row goes down the normal deal path, where the
    sender's refusal() still decides. Only AFTER that deal item was appended are the agent's / the street's rows in the SMS queue marked
    upgraded (free_lead_sourcing.sms_queue_mark_upgraded), so nobody gets both a text and an e-mail. A catch-all, unverified or empty
    answer leaves the row where it was (a text). A row already queued for texting gets one try; the ledger records the date (enrich_tried)
    and the next try waits 14 days (a found address the deal path could not take yet is fetched again from the cache, for free). Under
    --dry-run or --offline the waterfall reads its cache only (dry=True: nothing is spent).
  * SAFE_TO_EMAIL, STANDARD buyers, net-new only: partner items (free_lead_sourcing.build_partner_item), judged and appended the same way.
    SIGNED_DEALS_ONLY buyers never enter the partner queue, the SMS queue or the registry: they hear about signed deals only.
  * Every CATCH_ALL_OR_SMS_ONLY listing (inside the same listing screen) and buyer: one text in the SMS queue
    (free_lead_sourcing.sms_queue_add), never to a phone on the stop list, sent by the operator by hand.
  * The buyer registry state/verified_buyers.json (what engine/ceo_negotiator.load_buyers reads), mode 600: every verified STANDARD buyer,
    upserted by e-mail (SMS-only buyers by phone, e-mail ""), plus buy-box replies the operator enters with --add-buyer / --buyers-file.
    A field the operator typed in is never overwritten by a pack; a buyer on the stop list (do-not-contact, its @domain, a stopped phone)
    is never kept. A bounce is not a stop: the buyer stays, the dead address moves to "email_bounced" (a phone makes it an SMS-only row).
    The read-modify-write runs under this importer's run lock and then the registry file's own lock (verified_buyers.json.lock, the lock
    scripts/enrich_buyers.py and scripts/import_buyer_liquidity_pack.py take, in the same order); a lock another writer keeps for
    REGISTRY_LOCK_SECONDS stops the run before anything else is written.

Stop list: --suppress-phone / --suppress-email (with --reason CODE) go through national_autopilot.suppress_global before anything else.

Re-running adds nothing new: the queues dedupe by id, recipient and street, and the ledger state/research_pack_import.json (hashed row
keys and outcome codes, no contact data) remembers what was appended, quarantined, excluded or queued for texting. --dry-run writes none
of the queues, the registry, the SMS queue, the quarantine, the stop list or the ledger and spends nothing (the free listing lookups still
run; the verifier and the contact waterfall read their caches only). Output is counts and reason codes only.

The external research inbox (engine/research_inbox.py, 2026-12-04): files the operator drops in data/external_research_inbox/ are normalized
into this importer's canonical .md pack (the dec2 columns) and imported through run_import with Options(intake="external_inbox"), every rule
above unchanged. The intake code rides on the deal / partner items ("intake"; "source" stays "research_pack", which the ranker reads), on
the SMS-queue and quarantine rows, on the registry rows ("source") and on this importer's ledger rows. The inbox holds run_lock for its whole
cycle; run_lock is re-entrant within the thread that holds it, so each run_import inside that cycle runs under the same lock.

    .venv/bin/python scripts/import_research_pack.py [--pack PATH ...] [--dry-run] [--offline | --live-check] [--no-enrich]
        [--max-lookups N] [--enrich-contacts N] [--add-buyer JSON ...] [--buyers-file PATH] [--suppress-phone PHONE ...]
        [--suppress-email ADDRESS ...] [--reason CODE] [--warm STREET ...] [--json]
"""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import fcntl
import hashlib
import importlib
import inspect
import json
import os
import re
import sqlite3
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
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
WAVE2_PARTIAL = ROOT / "data" / "dec2_wave2_partial.md"
WAVE3_PACK = ROOT / "data" / "dec2_wave3_pack.md"
DEFAULT_PACKS = (DEFAULT_PACK, WAVE2_PACK, WAVE2_PARTIAL, WAVE3_PACK)    # read in this order: the first pack that holds a row wins
ID_PREFIX = "RP"
SOURCE = "research_pack"
REGISTRY_NAME = "verified_buyers.json"
LEDGER_NAME = "research_pack_import.json"
LOCK_NAME = ".import_research_pack.lock"
REGISTRY_LOCK_SECONDS = 30.0            # how long the registry write waits for another writer's verified_buyers.json.lock
MAX_LOOKUPS = 30
ENRICH_CONTACTS = 20                    # contact-waterfall tries a run (engine.contact_enrichment.find_agent_email); 0 = off
ENRICH_RETRY_DAYS = 14                  # a row the waterfall tried is not tried again live for this long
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
# The sprint's three tier-1 markets: used only while config/pilot_policy.yaml can't be read (MARKET_STATES / PILOT_COUNTIES / PILOT_FIPS
# below are built from the policy's `markets:`, tier 2 included). Never widened here: an unreadable policy must not open new markets.
FALLBACK_MARKETS = {"cincinnati": ("OH", "Hamilton", "39061"), "columbus": ("OH", "Franklin", "39049"), "indianapolis": ("IN", "Marion", "18097")}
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
def patient_verify(email: str, cache_path: Path | None = None) -> dict[str, Any]:
    """engine.email_verifier.verify(..., patient=True): Emailable's HTTP 249 ("try again") retried, a second opinion on a MyEmailVerifier
    unknown / grey-listed answer. A verifier without the keyword (an older engine/email_verifier.py) is called the old way."""
    kwargs: dict[str, Any] = {"cache_path": cache_path} if cache_path is not None else {}
    try:
        return ev.verify(email, patient=True, **kwargs)
    except TypeError as exc:
        if "patient" not in str(exc):
            raise
        return ev.verify(email, **kwargs)


def online_verifier(pause: Callable[[float], None] = time.sleep) -> Callable[[str], dict[str, Any]]:
    """engine/email_verifier.verify (patient) with its 30-day cache, pausing after each uncached call as verify_dec2_pack does."""
    def check(email: str) -> dict[str, Any]:
        res = patient_verify(email, verifier_cache_path())
        if not res.get("cached"):
            pause(VERIFY_PAUSE)
        return res
    return check


def remembered(verify: Callable[[str], dict[str, Any]], memo: dict[str, dict[str, Any]]) -> Callable[[str], dict[str, Any]]:
    """`verify` asked at most once per address in a run (the answers kept in `memo`): the re-check of unconfirmed rows never pays twice."""
    def check(email: str) -> dict[str, Any]:
        key = str(email or "").strip().lower()
        if key not in memo:
            memo[key] = verify(email)
        return memo[key]
    return check


def cache_verifier(path: Path | None = None) -> Callable[[str], dict[str, Any]]:
    """Read-only: the verifier's cache and nothing else (offline). An address it never checked comes back UNVERIFIED_FAIL_CLOSED with
    provider "offline_cache_miss", so the row waits for a real check instead of being sent or texted on a guess."""
    def check(email: str) -> dict[str, Any]:
        email = (email or "").strip().lower()
        if "@" not in email:
            return {"email": email, "verdict": ev.INVALID, "provider": "syntax", "cached": False}
        db = Path(path or verifier_cache_path())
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


def market_key(text: Any) -> str:
    """"Cincinnati" / "cincinnati" / "Cincinnati, OH" -> "cincinnati": the key config/pilot_policy.yaml gives a market."""
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").split(",")[0].strip().lower()).strip("_")


def _qp() -> Any | None:
    """engine.quant_pricing (the pilot policy and pilot_market_for), or None when it can't be imported."""
    return engine_module("quant_pricing")


def policy_market_tables(policy: Any = None) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
    """({market key: state}, {market key: (county, FIPS)}) from config/pilot_policy.yaml `markets:` (tier 1 and tier 2), else the three
    FALLBACK_MARKETS. `policy` None = engine.quant_pricing.pilot_policy() (the raw policy, which keeps state, county and fips)."""
    if policy is None:
        qp = _qp()
        try:
            policy = qp.pilot_policy() if qp is not None else {}
        except Exception:                                       # noqa: BLE001 - an unreadable policy means the fallback markets
            policy = {}
    markets = policy.get("markets") if isinstance(policy, dict) and isinstance(policy.get("markets"), dict) else {}
    states: dict[str, str] = {}
    counties: dict[str, tuple[str, str]] = {}
    for key, m in markets.items():
        if not isinstance(m, dict):
            continue
        k, st = market_key(key), str(m.get("state") or "").strip().upper()
        fips = re.sub(r"\D", "", str(m.get("fips") or m.get("county_fips") or ""))
        county = re.sub(r"(?i)\s+county$", "", str(m.get("county") or "").strip())
        if not k or not re.fullmatch(r"[A-Z]{2}", st):
            continue
        states[k] = st
        if county and len(fips) == 5:
            counties[k] = (county, fips)
    if not states:
        states = {k: v[0] for k, v in FALLBACK_MARKETS.items()}
        counties = {k: (v[1], v[2]) for k, v in FALLBACK_MARKETS.items()}
    return states, counties


MARKET_STATES, PILOT_COUNTIES = policy_market_tables()
PILOT_FIPS = {fips: name for name, fips in PILOT_COUNTIES.values()}


def with_market_state(row: dict[str, Any]) -> dict[str, Any]:
    """Some packs write the market as "Columbus" with no state: a pilot market (tier 1 or 2) gets its state, so the state gate can judge
    the row (MARKET_STATES, from the pilot policy)."""
    market = " ".join(str(row.get("Market") or "").split())
    state = MARKET_STATES.get(market_key(market)) if "," not in market else None
    return {**row, "Market": f"{market}, {state}"} if state else row


def place_of(*, zip_code: Any, city: Any, state: Any, market: Any) -> dict[str, Any]:
    """engine.quant_pricing.pilot_market_for for one house: {"key", "tier", "state", "county", "fips", "matched_by", "excluded"}. When the
    policy places nothing (or can't be read), the market label alone gives the county from PILOT_COUNTIES (a same-state market only)."""
    out: dict[str, Any] = {"key": None, "tier": None, "state": None, "county": None, "fips": None, "matched_by": None, "excluded": None}
    qp = _qp()
    fn = getattr(qp, "pilot_market_for", None) if qp is not None else None
    if callable(fn):
        try:
            got = fn(zip_code=zip_code, city=city, state=state, market=market)
        except Exception:                                       # noqa: BLE001 - the label below still names the county
            got = None
        if isinstance(got, dict):
            out.update({k: got.get(k) for k in out})
        if out["key"] or out["excluded"]:
            return out
    k = market_key(market) or market_key(city)
    st = str(state or "").strip().upper()
    if k in PILOT_COUNTIES and (not st or MARKET_STATES.get(k) == st):
        out.update(key=k, state=MARKET_STATES.get(k), county=PILOT_COUNTIES[k][0], fips=PILOT_COUNTIES[k][1], matched_by="label")
    return out


def excluded_area(*, zip_code: Any, city: Any, state: Any, market: Any) -> str | None:
    """Why a house is left out of the pilot ("policy": quant_pricing.pilot_market_for puts its ZIP on a market's exclude_zips or its
    postal city on exclude_cities; "oh_pos_suburb": the sniper's own point-of-sale-suburb list, checked too so those suburbs stay out even
    while the policy is off), else None. An Ohio house neither check can read is left out (fail closed: "check_failed")."""
    qp = _qp()
    fn = getattr(qp, "pilot_market_for", None) if qp is not None else None
    policy_ok = False
    if callable(fn):
        try:
            got = fn(zip_code=zip_code, city=city, state=state, market=market)
            policy_ok = True
            if isinstance(got, dict) and got.get("excluded"):
                return "policy"
        except Exception:                                       # noqa: BLE001 - the sniper's list below still answers
            pass
    try:
        sniper = sys.modules.get("bom_price_drop_sniper") or importlib.import_module("bom_price_drop_sniper")
        if sniper.oh_pos_suburb_problem({"state": state, "city": city, "zip": zip_code}):
            return "oh_pos_suburb"
        return None
    except Exception:                                           # noqa: BLE001 - can't tell
        if not policy_ok and str(state or "").strip().upper() == "OH":
            return "check_failed"
        return None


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
    market: str = ""                    # the pack's MARKET label ("Cincinnati"): the pilot market, not always the postal city
    county_name: str | None = None      # from quant_pricing.pilot_market_for (place_of), refreshed once the lookup matched the house
    county_fips: str | None = None
    matched: bool = False               # city / state / ZIP are the listing record's own (the lookup matched the house)

    @property
    def county(self) -> tuple[str, str] | None:
        if self.county_name and self.county_fips:
            return self.county_name, self.county_fips
        for k in (market_key(self.market), market_key(self.city)):
            if k in PILOT_COUNTIES and MARKET_STATES.get(k) == self.state:      # Columbus, IN is not Columbus, OH
                return PILOT_COUNTIES[k]
        return None


def placed(lead: Lead) -> Lead:
    """The lead with its pilot county / FIPS read from its ZIP, city, state and market label (place_of)."""
    where = place_of(zip_code=lead.zip, city=lead.city, state=lead.state, market=lead.market)
    if where.get("county") and where.get("fips"):
        return dataclasses.replace(lead, county_name=str(where["county"]), county_fips=str(where["fips"]))
    return lead


def lead_from(row: dict[str, Any], to: str) -> Lead | None:
    """A listing row -> Lead with `to` as its address ("" while the contact waterfall still looks for one), or None when the row lacks a
    street with a house number, a state or a ZIP. Every field is read from the pack's own cells."""
    street, (city, state), zip_code = street_of(row.get("Address")), esp.market(row), esp.zip5(row)
    if not (street and state and zip_code):
        return None
    figures = money_all(row.get("Estimated_Conservative_ARV"))
    asks = money_all(row.get("AskingPrice"))
    beds, baths = beds_baths(row.get("Beds/Baths"))
    sqft, conflict = sqft_of(row.get("SqFt"))
    signal = str(row.get("SellerType_Signal") or "").strip()
    score, _ = esp.priority(row)
    return placed(Lead(row=row, street=street, city=city, state=state, zip=zip_code, to=to, agent_name=str(row.get("ListingAgent_Name") or "").strip(),
                       phone=esp.textable_phone(row.get("Agent_Phone"))[0], brokerage=str(row.get("Brokerage") or "").strip(),
                       url=str(row.get("Source_URL") or "").strip(), ask=asks[0] if asks else None, arv_low=min(figures) if figures else None,
                       arv_high=max(figures) if figures else None, beds=beds, baths=baths, sqft=sqft, sqft_conflict=conflict,
                       year_built=year_of(row.get("YearBuilt")), units=units_of(row.get("Beds/Baths"), signal), dom=days_listed(row.get("DOM")),
                       cuts=esp.first_int(row.get("PriceCutCount")), signal=signal, priority=score,
                       key=hashed("listing", esp.street_key(street), zip_code, to), market=city))


def parse_lead(row: dict[str, Any], *, email_col: str = "Agent_Verified_Email") -> Lead | None:
    """A listing row -> Lead, or None when the row lacks a street with a house number, a state, a ZIP or a SAFE address."""
    to = chosen_email(row, email_col)
    return lead_from(row, to) if to else None


def with_match(lead: Lead, matched: Any) -> Lead:
    """The lead moved to the listing record's own city / state / ZIP (the lookup's "matched"; the pack's MARKET label is not always the
    postal city), its county read again. The ledger key stays the pack's, so a rerun finds the row's earlier outcome."""
    if not isinstance(matched, dict):
        return lead
    city = " ".join(str(matched.get("city") or "").split())
    state = str(matched.get("state") or "").strip().upper()
    zip_code = re.sub(r"\D", "", str(matched.get("zip") or ""))[:5]
    changes: dict[str, Any] = {"matched": True}
    if city:
        changes["city"] = city
    if re.fullmatch(r"[A-Z]{2}", state):
        changes["state"] = state
    if len(zip_code) == 5:
        changes["zip"] = zip_code
    return placed(dataclasses.replace(lead, **changes, county_name=None, county_fips=None))


def with_found(row: dict[str, Any], found: dict[str, str]) -> dict[str, Any]:
    """The row with the contact waterfall's SAFE_TO_EMAIL address first in its email_checks ({email, verdict, provider, source
    "contact_enrichment:<where it was found>", evidence_url}), so chosen_email / parse_lead take it like any verified address. The
    pack's own checks stay after it (nothing is deleted)."""
    entry = {"email": found["email"], "verdict": ev.SAFE, "provider": found.get("provider") or "contact_enrichment",
             "source": f"contact_enrichment:{found.get('source') or 'unknown'}", "evidence_url": found.get("evidence_url") or None, "cached": True}
    checks = [c for c in row.get("email_checks") or [] if isinstance(c, dict)]
    return {**row, "email_checks": [entry, *checks], "email_verdict": ev.SAFE, "email_verdict_before": row.get("email_verdict")}


def county_from(geo: dict[str, Any], lead: Lead) -> str | None:
    """The pilot county's name ("Hamilton") from the geocoder's FIPS (5 digits, or state 2 + county 3), else the lead's own county."""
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
    """What earlier runs did with each row: hashed keys and outcome codes only. "appended", "quarantined", "excluded" and "sms_queued" are
    final; a "needs_verification" or "blocked" row is tried again on the next run. A row the contact waterfall tried also carries
    "enrich_tried" (the date) and "enrich_found" ("safe" when it found an address the deal path could not take yet, else "none"); a later
    mark keeps both. A run with an intake code (Options.intake: "external_inbox") writes it on every row it marks ("intake")."""
    FINAL = ("appended", "quarantined", "sms_queued", "excluded")
    ENRICH_FIELDS = ("enrich_tried", "enrich_found")

    def __init__(self, path: Path, intake: str = "") -> None:
        self.path = path
        self.intake = intake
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
        old = self.rows.get(key) if isinstance(self.rows.get(key), dict) else {}
        rec = {"outcome": outcome, "code": code, "at": now.astimezone(ET).strftime("%Y-%m-%d"),
               **{k: old[k] for k in self.ENRICH_FIELDS if old.get(k)}, **({"intake": self.intake} if self.intake else {})}
        if self.rows.get(key) != rec:
            self.rows[key] = rec
            self.changed = True

    def enrich_record(self, key: str) -> dict[str, str]:
        rec = self.rows.get(key)
        return rec if isinstance(rec, dict) else {}

    def note_enrich(self, key: str, found: bool, now: datetime) -> None:
        """The contact waterfall tried this row today (found = it returned a SAFE address). A row with no record yet gets a non-final one
        ("enrich"), so a row the waterfall tried but nothing else finished still waits ENRICH_RETRY_DAYS."""
        rec = dict(self.enrich_record(key)) or {"outcome": "enrich", "code": "contact_waterfall", "at": now.astimezone(ET).strftime("%Y-%m-%d")}
        rec.update(enrich_tried=now.astimezone(ET).strftime("%Y-%m-%d"), enrich_found="safe" if found else "none")
        if self.intake:
            rec["intake"] = self.intake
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
    enrich_contacts: int = ENRICH_CONTACTS
    now: datetime | None = None
    warm: list[str] = field(default_factory=list)
    add_buyers: list[dict[str, Any]] = field(default_factory=list)
    suppress_phones: list[str] = field(default_factory=list)
    suppress_emails: list[str] = field(default_factory=list)
    reason: str = ""
    verify: Callable[[str], dict[str, Any]] | None = None
    # Where the pack came from when it isn't one of data/'s research packs ("external_inbox": engine/research_inbox.py's canonical pack of
    # a file the operator dropped in data/external_research_inbox/). A short code (REASON_CODE) written on every deal / partner item
    # ("intake"), SMS-queue and quarantine row, registry row ("source") and ledger row this run writes. "" = a research pack, as before.
    intake: str = ""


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
    waterfall: Counter = field(default_factory=Counter)     # the contact waterfall: tries, what it found, what became of the rows
    errors: Counter = field(default_factory=Counter)

    def as_dict(self, opts: Options, now: datetime) -> dict[str, Any]:
        return {"at": now.astimezone(ET).isoformat(timespec="seconds"), "dry_run": opts.dry, "offline": opts.offline, "live_check": opts.live_check,
                "packs": self.packs, "rows": dict(self.rows), "contact_waterfall": dict(self.waterfall),
                "eligible_now": {"deals": self.eligible["deals"], "partners": self.eligible["partners"]},
                "appended": {"deals": self.appended["deals"], "partners": self.appended["partners"]},
                "sms_only": {"listings": self.sms["listings"], "buyers": self.sms["buyers"], "total": self.sms["listings"] + self.sms["buyers"]},
                "blocked": dict(self.blocked), "blocked_total": sum(self.blocked.values()),
                "needs_verification": dict(self.needs_verification), "needs_verification_total": sum(self.needs_verification.values()),
                "already_contacted": dict(self.already_contacted), "already_contacted_total": sum(self.already_contacted.values()),
                "quarantined": self.quarantined, "verified_buyers_loaded": self.verified_buyers_loaded,
                "signed_deals_only_excluded": len(self.signed_only), "registry": dict(self.registry), "stop_list_added": self.stop_list_added,
                "work": dict(self.work), "errors": dict(self.errors)}


# -- the contact waterfall --------------------------------------------------------------------------------------------------------------
WATERFALL_SOURCES = frozenset({"hunter", "serper", "tavily", "jina", "firecrawl"})   # where engine.contact_enrichment may find an address
LOOKUP_DEFINITIVE = frozenset({"no_listing_record", "no_listing_evidence"})          # a lookup that answered: the try is spent
HOUSE_STOPS = frozenset({"not_for_sale", "listing_agent_changed"})                  # a text would be wasted too: no text until the retry
HOLD_CODES = frozenset({"check_failed"})                                            # a judge that failed: the found address waits
_TEAM_WORDS = re.compile(r"(?i)\b(?:team|group|office|offices|realty|realtors?|properties|property|homes|associates|partners|llc|inc|"
                         r"brokerage|brokers?|agency|real\s+estate|company|the)\b")


def person_name(name: Any) -> str:
    """The agent's full personal name ("Pat Example, REALTOR" -> "Pat Example"), or "" for a team, an office, two people or a first name
    alone: the waterfall only ever searches one named person (never a guess from part of a name)."""
    raw = str(name or "")
    for chunk in re.split(r"\s+[-|/–—]\s+|,|\(|\s*&\s*|\s+\band\b\s+", raw, flags=re.IGNORECASE):
        base = " ".join(chunk.rstrip(")").split())
        toks = [t for t in re.findall(r"[A-Za-z][A-Za-z.'-]*", base) if len(t.strip(".")) > 1]
        if len(toks) >= 2 and not _TEAM_WORDS.search(base) and "&" not in base and not re.search(r"(?i)\band\b", base):
            return base
    return ""


def office_domain_of(audit: dict[str, Any] | None) -> str:
    """The listing office's own e-mail domain from the lookup (never free webmail): Hunter's best key for the agent's address there."""
    office = (audit or {}).get("office") if isinstance((audit or {}).get("office"), dict) else {}
    email = str(office.get("email") or "").strip().lower()
    domain = email.rpartition("@")[2]
    return domain if "@" in email and "." in domain and domain not in na.FREE_MAIL and domain not in pg.FREE else ""


def accepts(fn: Any, name: str) -> bool:
    """Does `fn` take the keyword `name` (or **kwargs)? An optional argument goes only to a version of the function that has it."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def supported_kwargs(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in kwargs.items() if accepts(fn, k)}


def verifier_cache_path() -> Path:
    """The verifier cache engine.contact_enrichment's checks land in (free_lead_sourcing.verify_email: env EMAIL_VERIFY_CACHE, else the
    verifier's own CACHE_PATH)."""
    return Path(os.environ.get("EMAIL_VERIFY_CACHE") or ev.CACHE_PATH)


@dataclass
class Stop:
    """Why a listing stopped on the deal path: bucket (needs_verification | blocked | quarantine | excluded), code, detail (a quarantine's
    reason text), mark (False = counted only, the ledger is not told: the build itself failed)."""
    bucket: str
    code: str
    detail: str = ""
    mark: bool = True


@dataclass
class Upgrade:
    """A listing whose own address can't be cold-mailed, tried once through the contact waterfall (engine.contact_enrichment)."""
    row: dict[str, Any]
    lead: Lead                 # `to` is "" (or the unusable address) until the waterfall found one
    kind: str                  # catch_all | no_email | unverified | invalid | risky_address | stale_brokerage
    key: str                   # the ledger key the try is recorded on (the text's key for an SMS-section or invalid row)
    exclude: list[str]         # what the waterfall must not verify again: the catch-all domain, the dead address
    old: str                   # the row's own address ("" when it has none)
    sms: bool                  # an SMS-section row: texts() handles it whenever the waterfall does not settle it
    mode: str                  # "live", or "cache": an address found earlier is fetched again from the cache (dry=True, free)


@dataclass
class Deal:
    """One listing on its way to the deal queue: the lead, the lookup's record, the public data, the built item, the waterfall try."""
    lead: Lead
    audit: dict[str, Any] | None = None
    public: dict[str, Any] | None = None
    item: dict[str, Any] | None = None
    up: Upgrade | None = None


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
        self.verified: dict[str, dict[str, Any]] = {}           # this run's verifier answers, by address (asked once each)
        self.registry_rows: list[dict[str, Any]] | None = None  # the registry as this run left it (buyer density reads it)
        self.density: dict[str, int] | None = None              # verified cash buyers per ZIP, computed once per run
        self.consumed: set[int] = set()                         # SMS-section rows the waterfall settled: texts() leaves them alone
        self.places: dict[int, tuple[str, str, str]] = {}       # a row's matched (city, state, ZIP), for its text when it falls back
        self.ce: Any = None                                     # engine.contact_enrichment, loaded on the first waterfall try
        self.tries = 0                                          # waterfall calls this run (--enrich-contacts caps them)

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
        if self.opts.intake and not REASON_CODE.fullmatch(self.opts.intake):
            raise InputError("the intake must be a short code (lowercase letters, digits, _ : . -)")
        extra_emails, extra_phones = self.stop_list()            # first: a stop request stands even if a pack then fails to load
        cache_only = self.opts.offline or self.opts.dry           # a dry run spends nothing: the verifier's cache only
        verify = remembered(self.opts.verify or (cache_verifier() if cache_only else online_verifier()), self.verified)
        sections, dupes = load_packs(self.opts.packs, verify=verify)
        self.reverify(sections, verify)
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
        self.ledger = Ledger(ledger_path(), intake=self.opts.intake)
        self.registry(sections)
        work = sections["safe_listings"] or sections["safe_buyers"] or sections["sms_only_listings"] or sections["sms_only_buyers"]
        self.fls = engine_module("free_lead_sourcing")
        self.screen = listing_screen(self.fls)
        if work and self.fls is None:
            self.fun.errors["free_lead_sourcing_unavailable"] += 1
            self.fun.blocked["invalid_email"] += len(sections["invalid_listings"])
        elif work or sections["invalid_listings"]:
            self.density = self.buyer_density()
            self.listings(sections)
            self.partners(sections)
            self.texts(sections)
        if not self.opts.dry:
            self.ledger.save(self.now)
        return self.fun.as_dict(self.opts, self.now)

    def reverify(self, sections: dict[str, list[dict[str, Any]]], verify: Callable[[str], dict[str, Any]]) -> None:
        """Rows the verifier could not confirm (UNVERIFIED_FAIL_CLOSED) get one more, patient, check of each address (an address already
        checked in this run is not asked again) and move to the section the new verdict says: SAFE to the safe rows, INVALID to the invalid
        ones, CATCH_ALL stays a text. Still unconfirmed, the row stays where it was (the contact waterfall may find another address)."""
        groups = (("sms_only_listings", "Agent_Verified_Email", "safe_listings", "invalid_listings"),
                  ("sms_only_buyers", "Verified_Email", "safe_buyers", "invalid_buyers"))
        for sec, col, safe_sec, invalid_sec in groups:
            keep: list[dict[str, Any]] = []
            for row in sections.get(sec) or []:
                found = vdp.emails_in(row.get(col, ""))
                if row.get("email_verdict") != ev.FAIL_CLOSED or not found or all(e in self.verified for e in found):
                    keep.append(row)                            # (an address asked already in this run would give the same answer)
                    continue
                try:
                    results = {e: verify(e) for e in found}
                except Exception as exc:                        # noqa: BLE001 - a verifier failure leaves the row unconfirmed
                    self.fun.errors[f"reverify:{type(exc).__name__}"] += 1
                    keep.append(row)
                    continue
                verdict, checks = row_verdict(row.get(col, ""), results)
                self.fun.work["reverified"] += 1
                if verdict == ev.FAIL_CLOSED:
                    keep.append(row)
                    continue
                label = {ev.SAFE: "safe", ev.CATCH_ALL: "catch_all", ev.INVALID: "invalid"}.get(verdict, "other")
                self.fun.work[f"reverified_{label}"] += 1
                moved = {**row, "email_verdict": verdict, "email_checks": checks, "reverified": True}
                target = {ev.SAFE: safe_sec, ev.INVALID: invalid_sec}.get(verdict)
                if target:
                    sections.setdefault(target, []).append(moved)
                else:
                    keep.append(moved)
            sections[sec] = keep

    def buyer_density(self) -> dict[str, int] | None:
        """engine.close_probability.buyer_density_by_zip on the registry as this run left it (one count a run, passed to every deal item the
        run builds). None when the module is missing or the count fails (the ranker then scores buyer density 0)."""
        cp = engine_module("close_probability")
        fn = getattr(cp, "buyer_density_by_zip", None) if cp is not None else None
        if not callable(fn):
            return None
        try:
            got = fn(registry=self.registry_rows) if self.registry_rows is not None else fn()
        except Exception as exc:                                # noqa: BLE001 - no density is not a reason to stop the import
            self.fun.errors[f"buyer_density:{type(exc).__name__}"] += 1
            return None
        if isinstance(got, dict):
            self.fun.work["buyer_density_zips"] = len(got)
            return got
        return None

    def earlier(self, key: str) -> bool:
        """A row an earlier run already finished (appended, quarantined or queued for texting): counted, never redone."""
        prior = self.ledger.final(key) if self.ledger is not None else None
        if prior is None:
            return False
        if prior["outcome"] in ("quarantined", "excluded"):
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

    def tagged(self, row: dict[str, Any]) -> dict[str, Any]:
        """`row` (an item, an SMS-queue or quarantine row) with this run's intake code on it, when the run has one."""
        if self.opts.intake:
            row["intake"] = self.opts.intake
        return row

    # -- the registry ---------------------------------------------------------------------------------------------------------------------
    def registry(self, sections: dict[str, list[dict[str, Any]]]) -> None:
        now_iso = na.utc_iso(self.now)
        incoming: list[tuple[dict[str, Any], str]] = []
        dead: set[str] = set()                                  # the bounced addresses this run kept out of the registry (a count only)
        source = self.opts.intake or "+".join(self.fun.packs) or SOURCE     # an inbox pack's temp file name says nothing: its intake code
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
        # The read-modify-write under the registry file's own lock (this run's lock is already held): enrich_buyers and the liquidity
        # importer write the same file. A dry run writes nothing, so it takes no lock (and creates no lock file).
        with contextlib.nullcontext() if self.opts.dry else registry_file_lock():
            doc = load_registry(path)
            rows = doc["buyers"]
            counts = upsert(rows, incoming, now_iso)
            # Only the true stop list removes a buyer (an address, its @domain or a phone; a dead address the row carries counts too).
            keep = [r for r in rows if not self.stopped([str(r.get("email") or ""), str(r.get("email_bounced") or "")], str(r.get("phone") or ""))]
            removed = len(rows) - len(keep)
            swept = 0
            for r in keep:                                       # a bounce never deletes a row (the operator's typed fields stay)
                email = str(r.get("email") or "").strip().lower()
                if self.bounced_email(email) and drop_bounced_email(r, now_iso):
                    dead.add(email)
                    swept += 1
            if not self.opts.dry and (counts["added"] or counts["updated"] or removed or swept):
                write_private_json(path, {**doc, "buyers": keep, "updated_at": now_iso})
        self.registry_rows = keep
        self.fun.registry.update({k: v for k, v in counts.items() if v})
        if removed:
            self.fun.registry["removed_stop_list"] = removed
        if dead:
            self.fun.registry["email_bounced"] = len(dead)
        self.fun.registry["rows"] = len(keep)
        self.fun.verified_buyers_loaded = sum(1 for r in keep if r.get("email") and str(r.get("outreach_class") or "") != SIGNED)

    # -- listings -> the deal queue -------------------------------------------------------------------------------------------------------
    def listings(self, sections: dict[str, list[dict[str, Any]]]) -> None:
        """SAFE rows down the deal path; rows whose own address can't be cold-mailed through the contact waterfall first (the house is
        confirmed before anything is spent); one judge (the sender's refusal()) for every built item. A stale brokerage the gate found
        is quarantined as before and gets its own waterfall try and one more judge."""
        seen_to: set[str] = set()
        ready: list[Deal] = []
        tries: list[Upgrade] = []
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
            if self.left_out(lead, lead.key):
                continue
            if lead.state == "NJ" or lead.state in na.state_rules().blocked:
                self.to_quarantine(lead, "blocked_state", "the state is closed to automated outreach")
            elif cold_guard.risky_address(lead.to):
                self.to_quarantine(lead, "risky_address", "a role, relay or retired address")
                up = self.candidate(row, dataclasses.replace(lead, to=""), "risky_address", key=lead.key, old=lead.to, sms=False, mode="live")
                if up is not None:
                    tries.append(up)
            else:
                ready.append(Deal(lead=lead))
        tries += self.waterfall_rows(sections)
        built = [deal for deal in ready if self.prepare(deal)]
        for up in sorted(tries, key=lambda u: -u.lead.priority):
            deal = self.upgrade(up, seen_to)
            if deal is not None:
                built.append(deal)
        eligible, stale = self.settle(built, retry_stale=True)
        again: list[Deal] = []
        for up, base in stale:
            deal = self.upgrade(up, seen_to, base=base)
            if deal is not None:
                again.append(deal)
        eligible += self.settle(again, retry_stale=False)[0]
        self.fun.eligible["deals"] += len(eligible)
        self.append_deals(eligible)
        self.flush_quarantine()

    def left_out(self, lead: Lead, key: str) -> bool:
        """A house the pilot leaves out (excluded_area: the Ohio point-of-sale suburbs) is counted and marked final: never queued, never
        texted."""
        why = excluded_area(zip_code=lead.zip, city=lead.city, state=lead.state, market=lead.market)
        if not why:
            return False
        self.fun.blocked["excluded_area"] += 1
        self.fun.work[f"excluded_area:{why}"] += 1
        self.mark(key, "excluded", "excluded_area")
        return True

    def prepare(self, deal: Deal) -> bool:
        """Lookup -> still for sale with the same agent, in the house's own place -> public data -> the pilot's seller screen -> numbers ->
        the item. False (counted, the ledger told) when the listing stops on the way."""
        stop = self.confirm(deal) or self.screen_deal(deal) or self.build(deal)
        if stop is None:
            return True
        lead = deal.lead
        if stop.bucket == "quarantine":
            self.to_quarantine(lead, stop.code, stop.detail)
        elif stop.bucket == "excluded":
            self.fun.blocked["excluded_area"] += 1
            self.mark(lead.key, "excluded", "excluded_area")
        else:
            self.count(stop.bucket, stop.code)
            if stop.mark:
                self.mark(lead.key, stop.bucket, stop.code)
        return False

    def confirm(self, deal: Deal) -> Stop | None:
        """The listing lookup: the house still for sale with the same agent, moved to the listing record's own city / state / ZIP, and
        that place checked again (a blocked state, an excluded suburb). Sets deal.lead / deal.audit."""
        audit, matched, why = self.audit(deal.lead)
        if why:
            return Stop("needs_verification", why)
        deal.lead = with_match(deal.lead, matched)
        deal.audit = audit
        if not_for_sale(audit):
            return Stop("blocked", "not_for_sale")
        if agent_changed(deal.lead, audit):
            return Stop("needs_verification", "listing_agent_changed")
        lead = deal.lead
        if lead.matched and (lead.state == "NJ" or lead.state in na.state_rules().blocked):
            return Stop("quarantine", "blocked_state", "the state is closed to automated outreach")
        if lead.matched and excluded_area(zip_code=lead.zip, city=lead.city, state=lead.state, market=lead.market):
            return Stop("excluded", "excluded_area")
        return None

    def screen_deal(self, deal: Deal) -> Stop | None:
        """Public data and the pilot's own seller screen (bank / REO, auction, receiver, land bank, institutional owners, iBuyers,
        government). Sets deal.public."""
        lead, audit = deal.lead, deal.audit
        public = self.enrich(lead)
        blocked_by_public = bool(public and public.get("block_reason"))
        pilot = None if blocked_by_public else self.pilot_block(lead, audit, public)
        if pilot == PILOT_CHECK_FAILED or ((blocked_by_public or pilot) and self.parcel_list_problem()):
            return Stop("blocked", PILOT_CHECK_FAILED)           # the screen itself failed: held back and retried, never quarantined
        if blocked_by_public:
            return Stop("quarantine", "public_data", str(public.get("block_reason"))[:80])
        if pilot:
            return Stop("quarantine", "pilot_policy", pilot[:80])
        deal.public = public
        return None

    def build(self, deal: Deal) -> Stop | None:
        """The numbers and the item (free_lead_sourcing.build_deal_item with the ranker's inputs and the run's buyer density), checked for
        the sender's loader. Sets deal.item."""
        lead, audit, public = deal.lead, deal.audit, deal.public
        uw = self.underwrite(lead, audit, public)
        facts = self.deal_facts(lead, audit)
        build = self.fls.build_deal_item
        kwargs: dict[str, Any] = {"source": SOURCE, "id_prefix": ID_PREFIX, "now": self.now, "public_data": public, "underwriting": uw}
        if self.density is not None and accepts(build, "buyer_density"):
            kwargs["buyer_density"] = self.density
        try:
            try:
                item = build(facts, **kwargs)
            except TypeError as exc:
                if "buyer_density" not in str(exc) or "buyer_density" not in kwargs:
                    raise
                kwargs.pop("buyer_density")                     # an older builder behind a **kwargs wrapper: built without the density
                item = build(facts, **kwargs)
        except Exception as exc:                                # noqa: BLE001 - one row's build failure never stops the import
            self.fun.errors[f"build_deal_item:{type(exc).__name__}"] += 1
            return Stop("blocked", "build_error", mark=False)
        item, problem = clean_item(item, to=lead.to, kind="deal")
        if problem:
            return Stop("blocked", problem, mark=False)
        self.tagged(item)
        aud = dict(item.get("audit") or {}) if isinstance(item.get("audit"), dict) else {}
        for k, v in evidence(audit).items():
            if not aud.get(k):
                aud[k] = v
            elif k == "office" and isinstance(aud[k], dict):    # keep the lookup's office fields the build left out (the gate matches the href too)
                aud[k] = {**v, **{f: x for f, x in aud[k].items() if str(x or "").strip()}}
        item["audit"] = aud
        item["email_verdict"] = ev.SAFE                        # the verifier called this address safe (chosen_email / the waterfall)
        added = False
        for k in ("dom", "price_cuts", "units", "sqft", "seller_signal", "distress"):
            if item.get(k) in (None, "", []) and facts.get(k) not in (None, "", [], 0):
                item[k] = facts[k]                              # the ranker's inputs ride along, so a later re-rank scores the same facts
                added = True
        if added and "close_score" in item:
            self.rescore(item)
        if deal.up is not None:
            item["email_source"] = str((lead.row.get("email_checks") or [{}])[0].get("source") or "contact_enrichment")
        deal.item = item
        return None

    def rescore(self, item: dict[str, Any]) -> None:
        """The builder scored the item before the pack's price-cut count and seller-signal words were on it (it copies a fixed set of
        inputs): score it again with the same ranker (engine.close_probability.score) and the same buyer density, setting only boost /
        close_score / close_reasons, as close_probability.rerank_queue would. Without this run's density the builder's score stands."""
        if self.density is None:
            return
        cp = engine_module("close_probability")
        fn = getattr(cp, "score", None) if cp is not None else None
        if not callable(fn):
            return
        try:
            got = fn(item, buyer_density=self.density, now=self.now)
        except Exception as exc:                                # noqa: BLE001 - the builder's own score stands
            self.fun.errors[f"close_probability:{type(exc).__name__}"] += 1
            return
        score = got.get("score") if isinstance(got, dict) else None
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            item.update(boost=int(got.get("boost", score)), close_score=int(score), close_reasons=list(got.get("reasons") or []))
            self.fun.work["rescored"] += 1

    def deal_facts(self, lead: Lead, audit: dict[str, Any] | None) -> dict[str, Any]:
        """What free_lead_sourcing.build_deal_item reads: the pack's facts (in the house's own place once the lookup matched it), the
        lookup's evidence at the top level (office / broker / raw), and what the closing-probability ranker reads
        (engine.close_probability.facts): days on market (the larger of the pack's and the live listing's), price cuts (the count),
        units, living area, the seller-signal words, the pack's market label (the market, when the postal city is a suburb)."""
        listing = (audit or {}).get("listing") if isinstance((audit or {}).get("listing"), dict) else {}
        live_dom = listing.get("days_on_market")
        doms = [d for d in (lead.dom, live_dom) if isinstance(d, (int, float)) and not isinstance(d, bool) and d >= 0]
        market = lead.market or lead.city
        c: dict[str, Any] = {
            "agent_name": lead.agent_name, "agent_email": lead.to, "to": lead.to, "email_verdict": ev.SAFE, "agent_phone": lead.phone,
            "street": lead.street, "city": lead.city, "state": lead.state, "zip": lead.zip, "market": market, "market_label": market,
            "ask": lead.ask, "dom": int(max(doms)) if doms else None, "price_cut": lead.cuts > 0, "price_cuts": lead.cuts,
            "distress": signal_words(lead.signal), "seller_signal": lead.signal, "units": lead.units, "beds": lead.beds,
            "baths": lead.baths, "sqft": lead.sqft, "year_built": lead.year_built,
            "description": " ".join(filter(None, (lead.signal, description_of(audit)))),
            "url": str(listing.get("url") or lead.url or ""), "listing_id": str(listing.get("listing_id") or ""),
        }
        if lead.county:
            c["county"], c["county_fips"] = lead.county
        c.update(evidence(audit))
        return c

    def audit(self, lead: Lead) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
        """One live listing lookup for the gate's evidence -> (record, matched {"city", "state", "zip"} or None, None), or (None, None,
        code). free_lead_sourcing.listing_lookup when it exists (it retries without the city, matches ordinals, and says "error" for a
        provider failure: audit_error, tried again next run), else listing_audit. Every reason it can't be had is a needs_verification code."""
        if self.opts.offline:
            return None, None, "offline"
        if self.provider_refused():
            return None, None, "provider_blocked"               # the listing source refused us: nothing more is asked this run
        if self.fun.work["listing_lookups"] >= self.opts.max_lookups:
            return None, None, "lookup_budget"
        self.fun.work["listing_lookups"] += 1
        lookup = getattr(self.fls, "listing_lookup", None)
        matched = None
        if callable(lookup):
            try:
                res = lookup(lead.street, lead.city, lead.state, lead.zip)
            except Exception as exc:                            # noqa: BLE001 - a lookup failure is "can't confirm", never a crash
                self.fun.errors[f"listing_lookup:{type(exc).__name__}"] += 1
                return None, None, "audit_error"
            status = str(res.get("status") or "") if isinstance(res, dict) else ""
            if status == "error":
                kind = str(res.get("error") or "").strip().lower()
                self.fun.errors[f"listing_lookup:{kind if REASON_CODE.fullmatch(kind) else 'error'}"] += 1   # a short code only, never text
                return None, None, "provider_blocked" if self.provider_refused() else "audit_error"     # both retried next run
            found = res.get("audit") if status == "ok" else None
            matched = res.get("matched") if status == "ok" and isinstance(res.get("matched"), dict) else None
        else:
            try:
                found = self.fls.listing_audit(lead.street, lead.city, lead.state, lead.zip)
            except Exception as exc:                            # noqa: BLE001
                self.fun.errors[f"listing_audit:{type(exc).__name__}"] += 1
                return None, None, "audit_error"
        if not isinstance(found, dict):
            return None, None, "provider_blocked" if self.provider_refused() else "no_listing_record"
        if not evidence(found):
            return None, None, "no_listing_evidence"
        return found, matched, None

    # -- the contact waterfall: which rows ------------------------------------------------------------------------------------------------
    def waterfall_mode(self, key: str) -> str | None:
        """"live" when the row was never tried or its last try is ENRICH_RETRY_DAYS old; "cache" when a try found a SAFE address the deal
        path could not take yet (fetched again from the cache, for free); None = wait."""
        rec = self.ledger.enrich_record(key) if self.ledger is not None else {}
        try:
            tried = datetime.strptime(str(rec.get("enrich_tried") or ""), "%Y-%m-%d").date()
        except ValueError:
            return "live"
        if self.now.astimezone(ET).date() - tried >= timedelta(days=ENRICH_RETRY_DAYS):
            return "live"
        return "cache" if rec.get("enrich_found") == "safe" else None

    def candidate(self, row: dict[str, Any], lead: Lead, kind: str, *, key: str, old: str, sms: bool, mode: str) -> Upgrade | None:
        """An Upgrade for a row the waterfall may try: --enrich-contacts on, an agent named in full with a brokerage or a city to go with
        the name (never a bare name: no people search), and the exclusions (the catch-all domain, the dead address)."""
        if self.opts.enrich_contacts <= 0:
            return None
        if not person_name(lead.agent_name):
            self.fun.waterfall["skipped:no_full_name"] += 1
            return None
        if not (lead.brokerage or lead.city):
            self.fun.waterfall["skipped:no_context"] += 1
            return None
        exclude: list[str] = []
        for address in vdp.emails_in(row.get("Agent_Verified_Email", "")) + ([old] if old else []):
            domain = address.rpartition("@")[2]
            exclude.append(address)
            if kind in ("catch_all", "stale_brokerage") and domain not in na.FREE_MAIL and domain not in pg.FREE:
                exclude.append(domain)                          # catch-all (or the old brokerage) is the domain's: never asked again
        return Upgrade(row=row, lead=lead, kind=kind, key=key, exclude=list(dict.fromkeys(exclude)), old=old, sms=sms, mode=mode)

    def waterfall_rows(self, sections: dict[str, list[dict[str, Any]]]) -> list[Upgrade]:
        """The SMS-section rows (CATCH_ALL or no address, still UNVERIFIED after the patient check) and the INVALID rows the waterfall may
        try. A row that is not tried stays where it was: texts() handles the SMS rows, an INVALID row is counted invalid_email."""
        out: list[Upgrade] = []
        for sec in ("sms_only_listings", "invalid_listings"):
            for row in sorted(sections.get(sec) or [], key=lambda r: -esp.priority(r)[0]):
                up = self.sms_candidate(row, invalid=sec == "invalid_listings")
                if up is not None:
                    out.append(up)
                elif sec == "invalid_listings" and id(row) not in self.consumed:
                    self.fun.blocked["invalid_email"] += 1
        return out

    def sms_candidate(self, row: dict[str, Any], *, invalid: bool) -> Upgrade | None:
        """One SMS-section / INVALID row -> an Upgrade, or None. The text's own screens run first (a row they stop is counted by
        texts(), as before); a row already queued for texting gets one try, the next after ENRICH_RETRY_DAYS."""
        verdict = str(row.get("email_verdict") or "")
        addresses = vdp.emails_in(row.get("Agent_Verified_Email", ""))
        if invalid or verdict == ev.INVALID:
            kind = "invalid"
        elif verdict == ev.CATCH_ALL:
            kind = "catch_all" if addresses else "no_email"
        elif verdict == ev.FAIL_CLOSED:
            kind = "unverified"
        else:
            return None
        lead = lead_from(row, "")
        if lead is None:
            return None
        digits = esp.textable_phone(row.get("Agent_Phone"))[1]
        key = hashed("sms-listing", esp.street_key(lead.street), lead.zip, digits)
        sms = kind != "invalid"
        final = self.ledger.final(key) if self.ledger is not None else None
        if final is not None and (final["outcome"] != "sms_queued" or not sms):
            if not sms:                                         # texts() never sees an INVALID row: it is counted here
                self.earlier(key)
                self.consumed.add(id(row))
            return None
        if self.opts.enrich_contacts <= 0 or esp.listing_check(row, self.rec, self.warm_keys) or screen_problem(row, self.screen):
            return None
        if digits and self.stopped([], digits):
            return None
        if not sms and self.left_out(lead, key):
            self.consumed.add(id(row))
            return None
        if sms and excluded_area(zip_code=lead.zip, city=lead.city, state=lead.state, market=lead.market):
            return None                                         # texts() marks it excluded
        mode = self.waterfall_mode(key)
        if mode is None:
            rec = self.ledger.enrich_record(key) if self.ledger is not None else {}
            if rec.get("outcome") in ("blocked", "needs_verification") and rec.get("code") in HOUSE_STOPS:
                self.consumed.add(id(row))                      # the last lookup said not for sale / another agent: no text yet
                self.count(str(rec["outcome"]), str(rec["code"]))
            return None
        return self.candidate(row, lead, kind, key=key, old=addresses[0] if addresses else "", sms=sms, mode=mode)

    # -- the contact waterfall: one try ---------------------------------------------------------------------------------------------------
    def upgrade(self, up: Upgrade, seen_to: set[str], base: Deal | None = None) -> Deal | None:
        """Confirm the house (unless `base` already did: a stale brokerage the judge found), try the waterfall, build the item with the
        address it found. None when the try ends here (settled, or the row falls back to what it was)."""
        if not self.can_try(up):
            return None
        deal = base if base is not None else Deal(lead=up.lead)
        deal.up = up
        if base is None:
            stop = self.confirm(deal) or self.screen_deal(deal)
            if stop is not None:
                self.house_stopped(up, deal, stop)
                return None
        if up.sms:
            self.places[id(up.row)] = (deal.lead.city, deal.lead.state, deal.lead.zip)
        found = self.waterfall(up, deal)
        if found is None:
            return None
        row = with_found(up.row, found)
        lead = dataclasses.replace(deal.lead, row=row, to=found["email"], key=hashed("listing", esp.street_key(deal.lead.street),
                                                                                       esp.zip5(up.row), found["email"]))
        prior = self.ledger.final(lead.key) if self.ledger is not None else None
        if prior is not None:
            code = str(prior.get("code") or "other")
            if prior["outcome"] == "quarantined" and quarantine_scope(code) == "address" and code != "stop_list":
                self.lost(up, f"refused_{code}")                # that address was refused before: the row falls back
                return None
            self.earlier(lead.key)                              # this agent + house was finished by an earlier run
            self.settled(up, found=True)
            return None
        hit = esp.email_agent_check({"Agent_Verified_Email": found["email"]}, self.rec)
        if hit:
            self.lost(up, f"already_contacted:{contact_skip(hit)[1]}")
            return None
        if found["email"] in seen_to:
            self.lost(up, "same_agent_in_pack")
            return None
        seen_to.add(found["email"])
        deal.lead = lead
        stop = self.build(deal)
        if stop is not None:
            self.hold(up, stop.bucket, stop.code)               # a SAFE address the build could not take yet: tried again from the cache
            return None
        return deal

    def waterfall(self, up: Upgrade, deal: Deal) -> dict[str, str] | None:
        """engine.contact_enrichment.find_agent_email for the agent (dry=True under --dry-run, --offline or a cache recall: nothing is
        spent). Returns {"email", "source", "evidence_url", "provider"} for a SAFE_TO_EMAIL address found on an allowed page that clears
        every rule here, else None (the outcome recorded)."""
        lead = deal.lead
        fn = self.finder()
        if fn is None:                                          # can_try checked it; kept so a module that vanished mid-run is safe
            self.lost(up, "unavailable", note=False)
            return None
        dry = bool(self.opts.dry or self.opts.offline or up.mode == "cache")
        office = office_domain_of(deal.audit)
        office_name = str(((deal.audit or {}).get("office") or {}).get("name") or "") if isinstance((deal.audit or {}).get("office"), dict) else ""
        call = supported_kwargs(fn, {"brokerage": lead.brokerage or office_name or None, "office_domain": office or None,
                                     "city": lead.city or None, "state": lead.state or None, "phone": lead.phone or None, "dry": dry,
                                     "now": self.now, "exclude": list(up.exclude), "want_email": True,
                                     "want_phone": not bool(lead.phone)})
        if dry and "dry" not in call:
            self.fun.errors["find_agent_email_has_no_dry_mode"] = 1      # a version with no dry mode is never called when nothing may be spent
            self.lost(up, "no_dry_mode", note=False)
            return None
        self.fun.waterfall["tried_cache_only" if dry else "tried"] += 1
        live = not dry
        try:
            res = fn(person_name(lead.agent_name), **call)
        except Exception as exc:                                # noqa: BLE001 - one failed try never stops the import
            self.fun.errors[f"find_agent_email:{type(exc).__name__}"] += 1
            self.lost(up, "error", note=live)
            return None
        if up.sms and not lead.phone and isinstance(res, dict) and res.get("phone"):
            p_disp, p_digits = esp.textable_phone(res.get("phone"))
            if p_digits and not self.stopped([], p_digits):
                up.row["Agent_Phone"] = p_disp or str(res.get("phone"))
                self.fun.waterfall["found_phone"] += 1
        for code in (res.get("reasons") if isinstance(res, dict) and isinstance(res.get("reasons"), list) else []):
            if isinstance(code, str) and REASON_CODE.fullmatch(code.lower()):
                self.fun.waterfall[f"reason:{code.lower()}"] += 1        # contract A's own codes (caps, a catch-all domain ...): codes only
        problem = self.found_problem(res, up)
        if problem is not None:
            self.fun.waterfall[f"found:{problem}"] += 1
            verifier_failed = problem == "unverified" or "verifier_unavailable" in (res.get("reasons") or [] if isinstance(res, dict) else [])
            if problem == "stop_list":
                self.dead_stop(up)                              # the agent's other address is on the stop list: no text either
            elif up.mode == "cache":
                self.lost(up, problem, note=True, keep_date=True)
            else:
                self.lost(up, problem, note=live and not verifier_failed)   # the verifier could not answer: not a real try, asked again soon
            return None
        self.fun.waterfall["found:safe"] += 1
        if live:
            self.ledger_note(up.key, found=True)
        email = str(res["email"]).strip().lower()
        source = str(res.get("source") or "").strip().lower()
        return {"email": email, "source": source, "evidence_url": str(res.get("evidence_url") or "").strip(),
                "provider": self.verifier_provider(email)}

    def finder(self) -> Callable[..., Any] | None:
        """engine.contact_enrichment.find_agent_email, loaded once (None, counted, when the module or the function is missing)."""
        if self.ce is None:
            self.ce = engine_module("contact_enrichment") or False
        fn = getattr(self.ce, "find_agent_email", None) if self.ce else None
        if not callable(fn):
            self.fun.errors["contact_enrichment_unavailable"] = 1
            return None
        return fn

    def can_try(self, up: Upgrade) -> bool:
        """One of this run's --enrich-contacts tries is left and the waterfall can run: checked BEFORE the listing lookup, so no lookup is
        spent on a row the waterfall can't try (the row then stays where it was, tried on a later run). Offline no house can be confirmed,
        so no try is used at all."""
        why = ("offline" if self.opts.offline else "budget" if self.tries >= self.opts.enrich_contacts
               else "unavailable" if self.finder() is None
               else "verifier_down" if not self.opts.dry and self.verifier_down() else "")
        if why:
            self.fun.waterfall[f"skipped:{why}"] += 1
            self.lost(up, why, note=False, count=False)
            return False
        self.tries += 1
        return True

    def verifier_down(self) -> bool:
        """engine.free_lead_sourcing.verifier_down(): the e-mail verifier failed closed several times in a row in this process (every
        provider out of credit or unreachable), so nothing a paid search found could be verified SAFE: no try is spent until it answers."""
        fn = getattr(self.fls, "verifier_down", None)
        try:
            return bool(fn()) if callable(fn) else False
        except Exception:                                       # noqa: BLE001 - an unreadable breaker is not a down verifier
            return False

    def found_problem(self, res: Any, up: Upgrade) -> str | None:
        """Why an answer can't be used, as a code (None = a SAFE_TO_EMAIL address found on an allowed page, clear of every rule)."""
        if not isinstance(res, dict):
            return "bad_result"
        email = str(res.get("email") or "").strip().lower()
        if not email:
            return "none"
        verdict = str(res.get("verdict") or "")
        if verdict != ev.SAFE:
            return {ev.CATCH_ALL: "catch_all", ev.INVALID: "invalid"}.get(verdict, "unverified")
        if str(res.get("provenance") or "").strip().lower() != "found":
            return "not_found_on_a_page"
        if str(res.get("source") or "").strip().lower() not in WATERFALL_SOURCES:
            return "source_not_allowed"
        if not re.fullmatch(vdp.EMAIL_RE, email):
            return "bad_address"
        domain = email.rpartition("@")[2]
        if email == up.old or email in up.exclude or domain in up.exclude:
            return "same_address"
        if self.stopped([email]):
            return "stop_list"
        if self.bounced_email(email):
            return "bounced"
        if cold_guard.risky_address(email):
            return "risky_address"
        url = str(res.get("evidence_url") or "").strip()
        host = re.sub(r"^www\.", "", re.sub(r"^[a-z][a-z0-9+.-]*://", "", url.lower()).split("/")[0].split(":")[0])
        denied = getattr(self.ce, "denied_host", None) if self.ce else None
        try:
            if host and callable(denied) and denied(host):
                return "denied_evidence"                        # a people-search site, a portal or a social network: never a source
        except Exception:                                       # noqa: BLE001 - a check that can't run refuses the answer
            return "denied_evidence"
        return None

    def verifier_provider(self, email: str) -> str:
        """Which verifier said SAFE (read from the verifier's cache, nothing asked), else "contact_enrichment"."""
        got = cache_verifier(verifier_cache_path())(email)
        return str(got.get("provider") or "contact_enrichment") if got.get("verdict") == ev.SAFE else "contact_enrichment"

    # -- the contact waterfall: what becomes of the row -----------------------------------------------------------------------------------
    def ledger_note(self, key: str, *, found: bool, keep_date: bool = False) -> None:
        if self.ledger is None:
            return
        if keep_date and self.ledger.enrich_record(key).get("enrich_tried"):
            rec = dict(self.ledger.enrich_record(key))
            rec["enrich_found"] = "safe" if found else "none"
            if self.ledger.rows.get(key) != rec:
                self.ledger.rows[key] = rec
                self.ledger.changed = True
            return
        self.ledger.note_enrich(key, found, self.now)

    def lost(self, up: Upgrade, why: str, *, note: bool = True, keep_date: bool = False, count: bool = True) -> None:
        """The try did not settle the row: it falls back to what it was (a text for an SMS-section row, invalid_email for an INVALID row;
        a risky / stale row stays quarantined under its old address). `note` records the try (enrich_tried) when one was really made;
        count=False: the reason is counted by the caller already."""
        if count:
            self.fun.waterfall[f"fell_back:{why.split(':')[0]}"] += 1
        if note:
            self.ledger_note(up.key, found=False, keep_date=keep_date)
        if up.kind == "invalid":
            self.fun.blocked["invalid_email"] += 1
            self.consumed.add(id(up.row))

    def settled(self, up: Upgrade, *, found: bool) -> None:
        """The row is done with: texts() leaves it alone."""
        self.consumed.add(id(up.row))
        if found:
            self.ledger_note(up.key, found=True, keep_date=True)

    def hold(self, up: Upgrade, bucket: str, code: str) -> None:
        """A SAFE address the deal path can't take yet (needs verification, a check that failed): no text this run, the ledger keeps
        "found", and the next run fetches the address again from the cache."""
        if up.kind in ("risky_address", "stale_brokerage"):
            self.fun.waterfall[f"lost_after_found:{code}"] += 1          # its old address stays quarantined: one try only
            return
        self.consumed.add(id(up.row))
        self.count(bucket if bucket in ("blocked", "needs_verification") else "needs_verification", code)
        self.mark(up.key, bucket if bucket in ("blocked", "needs_verification") else "needs_verification", code)
        self.ledger_note(up.key, found=True, keep_date=True)
        self.fun.waterfall["held"] += 1

    def dead_stop(self, up: Upgrade) -> None:
        """The agent's other address is on the stop list: the person asked us to stop, so the row is never e-mailed or texted."""
        self.fun.waterfall["stopped_agent"] += 1
        if up.kind in ("risky_address", "stale_brokerage"):
            return
        self.consumed.add(id(up.row))
        self.fun.blocked["stop_list"] += 1
        self.mark(up.key, "quarantined", "stop_list")

    def house_stopped(self, up: Upgrade, deal: Deal, stop: Stop) -> None:
        """The house stopped before the waterfall (nothing spent on it). A lookup that could not run leaves the row as it was (tried again
        next run); a lookup that answered spends the try; a house that can't be mailed (not for sale, another agent) gets no text either
        until the retry; a quarantined or excluded house is final."""
        lead = deal.lead
        if up.sms:
            self.places[id(up.row)] = (lead.city, lead.state, lead.zip)
        if up.kind in ("risky_address", "stale_brokerage"):
            self.fun.waterfall[f"house:{stop.code}"] += 1                # already counted (and quarantined) under its old address
            return
        if stop.bucket == "quarantine":
            self.consumed.add(id(up.row))
            self.to_quarantine(dataclasses.replace(lead, to=up.old), stop.code, stop.detail, key=up.key)
        elif stop.bucket == "excluded":
            self.consumed.add(id(up.row))
            self.fun.blocked["excluded_area"] += 1
            self.mark(up.key, "excluded", "excluded_area")
        elif stop.code in HOUSE_STOPS:
            self.consumed.add(id(up.row))
            self.count(stop.bucket, stop.code)
            self.mark(up.key, stop.bucket, stop.code)
            self.ledger_note(up.key, found=False)
        else:
            self.lost(up, f"house_{stop.code}", note=stop.code in LOOKUP_DEFINITIVE)

    def judged(self, deal: Deal, code: str | None, bucket: str) -> None:
        """What the sender's refusal() said about an item built with a waterfall address (eligible items are appended elsewhere)."""
        up, lead = deal.up, deal.lead
        assert up is not None
        code = code or "other"
        if bucket == "quarantine":
            if quarantine_scope(code) == "listing":             # the house itself (bank-owned, a blocked state): never mailed or texted
                again = up.kind in ("risky_address", "stale_brokerage")        # already counted under its old address
                self.to_quarantine(lead, code, "refused by the sender's gates", item_id=str((deal.item or {}).get("id") or ""), count=not again)
                if not again:
                    self.consumed.add(id(up.row))
                    self.pending_marks.append((up.key, "quarantined", code))
                return
            self.to_quarantine(lead, code, "refused by the sender's gates", item_id=str((deal.item or {}).get("id") or ""), count=False)
            if code == "stop_list":
                self.dead_stop(up)
            else:
                self.lost(up, f"refused_{code}")              # the found address is quarantined; the row falls back
            return
        if bucket == "needs_verification" or code in HOLD_CODES:
            self.hold(up, bucket, code)
            return
        self.lost(up, f"refused_{code}")

    def settle(self, built: list[Deal], *, retry_stale: bool) -> tuple[list[Deal], list[tuple[Upgrade, Deal]]]:
        """One judge for every built item -> (eligible deals, stale-brokerage deals that get a waterfall try)."""
        eligible: list[Deal] = []
        stale: list[tuple[Upgrade, Deal]] = []
        for deal, (code, bucket) in zip(built, self.judge([d.item or {} for d in built], partner=False)):
            if bucket == "eligible":
                eligible.append(deal)
            elif deal.up is not None:
                self.judged(deal, code, bucket)
            elif bucket == "quarantine":
                self.to_quarantine(deal.lead, code or "other", "refused by the sender's gates", item_id=str((deal.item or {}).get("id") or ""))
                if code == "stale_brokerage" and retry_stale:
                    up = self.candidate(deal.lead.row, deal.lead, "stale_brokerage", key=deal.lead.key, old=deal.lead.to, sms=False,
                                        mode="live")
                    if up is not None:
                        stale.append((up, deal))
            else:
                self.count(bucket, code or "other")
                if bucket in ("blocked", "needs_verification"):
                    self.mark(deal.lead.key, bucket, code or "other")
        return eligible, stale

    def append_deals(self, deals: list[Deal]) -> None:
        """Append the eligible items; then, only for a waterfall item that is now in the queue, mark the agent's / the street's SMS-queue
        rows upgraded (so nobody gets a text and an e-mail) and close the row's own ledger key."""
        written = self.append([d.item or {} for d in deals], "deals", [d.lead.key for d in deals])
        ups = [d for d in deals if d.up is not None]
        if not ups:
            return
        if self.opts.dry:
            for d in ups:
                self.consumed.add(id(d.up.row))
                self.fun.waterfall["would_upgrade"] += 1
            return
        queued = self.queued_deals() if written else set()
        for d in ups:
            up = d.up
            self.consumed.add(id(up.row))
            item = d.item or {}
            if not written or not ({str(item.get("id") or "")} | {f"{item.get('to')}|{na.normalize_street(item.get('street'))}"}) & queued:
                self.fun.waterfall["not_in_queue"] += 1           # nothing marked: the next run tries again (its answer is cached)
                continue
            if up.kind not in ("risky_address", "stale_brokerage"):
                self.mark(up.key, "appended", "deals_enriched")  # the text's key: never texted now (a risky / stale key stays quarantined)
            self.ledger_note(up.key, found=True, keep_date=True)
            self.fun.waterfall["upgraded"] += 1
            self.mark_sms_upgraded(d)

    def queued_deals(self) -> set[str]:
        """Every deal-queue item's id and "to|street", read back after the append."""
        try:
            doc = na.read_json(na.QUEUE_PATH, {}) or {}
        except Exception as exc:                                # noqa: BLE001 - can't read it back: nothing is marked upgraded
            self.fun.errors[f"queue_read:{type(exc).__name__}"] += 1
            return set()
        out: set[str] = set()
        for it in (doc.get("items") if isinstance(doc, dict) else doc) or []:
            if isinstance(it, dict):
                out.add(str(it.get("id") or ""))
                out.add(f"{str(it.get('to') or '').strip().lower()}|{na.normalize_street(it.get('street'))}")
        return out - {""}

    def mark_sms_upgraded(self, deal: Deal) -> None:
        """free_lead_sourcing.sms_queue_mark_upgraded for the agent (the phone, the old address) and the street: every pending text to that
        agent or about that house is marked upgraded (it matches ANY key given; a name only ever matches buyer rows, so none is passed)."""
        fn = getattr(self.fls, "sms_queue_mark_upgraded", None)
        if not callable(fn):
            self.fun.errors["sms_queue_mark_upgraded_unavailable"] = 1
            return
        lead, up = deal.lead, deal.up
        assert up is not None
        kwargs = supported_kwargs(fn, {"phone": lead.phone or None, "email": up.old or None, "street": lead.street,
                                       "zip_code": lead.zip or None, "city": lead.city or None, "state": lead.state or None,
                                       "reason": "upgraded_to_email", "now": self.now})     # the street only at this house's own place
        try:
            n = fn(**kwargs)
        except Exception as exc:                                # noqa: BLE001 - the e-mail is queued already; the text is left to the operator
            self.fun.errors[f"sms_queue_mark_upgraded:{type(exc).__name__}"] += 1
            return
        self.fun.waterfall["sms_rows_upgraded"] += int(n) if isinstance(n, int) and not isinstance(n, bool) else 0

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
            self.tagged(item)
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

    def append(self, items: list[dict[str, Any]], queue: str, keys: list[str]) -> bool:
        """free_lead_sourcing.append_items (UNHELD), the keys marked appended. True when the queue file was written."""
        if not items:
            return False
        if self.opts.dry:
            self.fun.appended[queue] += len(items)               # what a real run would append: nothing is written and nothing is marked
            return False
        try:
            res = self.fls.append_items(items, queue=queue, hold=False)
        except Exception as exc:                                # noqa: BLE001 - e.g. the queue lock timed out: nothing is marked, the next run retries
            self.fun.errors[f"append_items:{type(exc).__name__}"] += 1
            return False
        added = res.get("added") if isinstance(res, dict) else None
        self.fun.appended[queue] += int(added if isinstance(added, (int, float)) else len(items))
        if isinstance(res, dict) and res.get("skipped_dupes"):
            self.fun.work[f"{queue}_already_in_queue"] += int(res["skipped_dupes"])      # landed there between the check and the write
        for key in keys:
            self.mark(key, "appended", queue)
        return True

    def to_quarantine(self, lead: Lead, code: str, detail: str, *, item_id: str = "", key: str | None = None, count: bool = True) -> None:
        """A quarantine row (written by flush_quarantine) and the ledger key (`key`, else the lead's) marked once it is written. count=False:
        the row itself is counted elsewhere (an address the waterfall found and the gate refused, the row then falls back to a text)."""
        if count:
            self.fun.blocked[code] += 1
            self.fun.quarantined += 1
        else:
            self.fun.waterfall[f"quarantined_found:{code}"] += 1
        self.quarantine.append(self.tagged({"to": lead.to, "street": lead.street, "city": lead.city, "state": lead.state, "zip": lead.zip,
                                            "reason": f"{code}: {detail}"[:200], "scope": quarantine_scope(code), "source": SOURCE,
                                            "id": item_id or None, "agent_name": lead.agent_name}))
        self.pending_marks.append((key or lead.key, "quarantined", code))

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
            if id(row) in self.consumed:
                continue                                        # the contact waterfall settled it (counted there)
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
            key = hashed("sms-listing", esp.street_key(street), zip_code, digits)        # the pack's ZIP: the same key every run
            if self.earlier(key):
                continue
            outside = screen_problem(row, self.screen)
            if outside:
                self.count(*outside)
                continue
            market = city
            if id(row) in self.places:                          # the lookup matched the house: its own city / state / ZIP from here on
                city, state, zip_code = self.places[id(row)]
            why = excluded_area(zip_code=zip_code, city=city, state=state, market=market)
            if why:
                self.fun.blocked["excluded_area"] += 1
                self.fun.work[f"excluded_area:{why}"] += 1
                self.mark(key, "excluded", "excluded_area")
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
            out.append(("listings", key, self.tagged({
                "kind": "listing", "phone": display, "email": next(iter(vdp.emails_in(row.get("Agent_Verified_Email", ""))), ""),
                "street": street, "city": city, "state": state, "zip": zip_code, "agent_name": agent, "market": market,
                "url": str(row.get("Source_URL") or "").strip(), "text": text, "reason": "catch_all", "source": SOURCE, "priority": score, "why": why})))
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
            out.append(("buyers", key, self.tagged({
                "kind": "buyer", "phone": display, "email": next(iter(vdp.emails_in(row.get("Verified_Email", ""))), ""),
                "street": "", "name": " ".join(str(row.get("Contact_or_Company") or "").split()), "market": city,
                "state": state, "role": str(row.get("Role") or "").strip(), "box": str(row.get("Target_ZIPs_or_Box") or "").strip(),
                "text": text, "reason": "catch_all", "source": SOURCE})))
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
            if isinstance(res, dict) and res.get("skipped_emailed"):
                self.fun.already_contacted["sms_agent_being_emailed"] += int(res["skipped_emailed"])   # nobody gets a text AND an e-mail
            for key, _ in batch:
                self.mark(key, "sms_queued", "sms")


_RUN_LOCK: dict[str, Any] = {"owner": None, "depth": 0}    # the thread of this process that holds the run lock, and how deep it re-entered
_RUN_LOCK_GUARD = threading.Lock()


@contextlib.contextmanager
def run_lock(*, dry: bool) -> Iterator[None]:
    """One import at a time (a dry run takes no lock: it writes nothing). Non-blocking: TimeoutError while another run holds it.

    Re-entrant within the thread that holds it: engine/research_inbox.py holds it for a whole inbox cycle (two cycles never interleave) and
    calls run_import once per file inside it. Any other thread or process still meets the flock (a separate open file) and gets TimeoutError."""
    if dry:
        yield
        return
    me = threading.get_ident()
    with _RUN_LOCK_GUARD:
        nested = _RUN_LOCK["owner"] == me
        if nested:
            _RUN_LOCK["depth"] += 1
    if nested:
        try:
            yield
        finally:
            with _RUN_LOCK_GUARD:
                _RUN_LOCK["depth"] -= 1
        return
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    fh = open(folder / LOCK_NAME, "a+")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise TimeoutError("another research-pack import is running") from exc
        with _RUN_LOCK_GUARD:
            _RUN_LOCK.update(owner=me, depth=1)
        try:
            yield
        finally:
            with _RUN_LOCK_GUARD:
                _RUN_LOCK.update(owner=None, depth=0)
            with contextlib.suppress(Exception):
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def registry_lock_path() -> Path:
    """state/verified_buyers.json.lock: the lock every writer of the buyer registry takes (scripts/enrich_buyers.py,
    scripts/import_buyer_liquidity_pack.py and this importer)."""
    reg = registry_path()
    return reg.with_name(f"{reg.name}.lock")


def _pause(seconds: float) -> None:
    time.sleep(seconds)


@contextlib.contextmanager
def registry_file_lock(timeout: float | None = None) -> Iterator[None]:
    """The registry file's own lock (fcntl flock), taken AFTER this importer's run lock: the order scripts/enrich_buyers.py takes them in,
    so the two never wait on each other in a circle. Another writer holding it is waited for up to `timeout` seconds
    (REGISTRY_LOCK_SECONDS), then TimeoutError: the run stops before it writes the registry or anything after it."""
    wait = REGISTRY_LOCK_SECONDS if timeout is None else timeout
    path = registry_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{path.name} is held by another writer; nothing was written") from None
                _pause(0.2)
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
        packs = [p for p in DEFAULT_PACKS if p.exists()]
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
    if args.enrich_contacts < 0:
        raise InputError("--enrich-contacts must be 0 or more")
    return Options(packs=packs, dry=args.dry_run, offline=args.offline, live_check=args.live_check, enrich=not args.no_enrich,
                   max_lookups=args.max_lookups, enrich_contacts=args.enrich_contacts, now=now, warm=list(args.warm), add_buyers=buyers,
                   suppress_phones=phones, suppress_emails=emails, reason=args.reason or "")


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
        f"contact_waterfall: {codes(s.get('contact_waterfall') or {})}",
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
    ap.add_argument("--enrich-contacts", type=int, default=ENRICH_CONTACTS, metavar="N",
                    help="contact-waterfall tries for listings whose own address can't be mailed (%(default)s; 0 = off)")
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
