"""The external research inbox (2026-12-04): deep-research output the operator drops in data/external_research_inbox/ -> the research-pack
importer. Sends nothing, texts nothing, queues nothing by itself.

The operator runs deep-research prompts in Gemini Deep Research, Antigravity and Arena AI (Detroit, Cleveland / Cuyahoga, hyper-local cash-buyer
lists our own code may not fetch) and saves each answer as a .md or .csv file in the inbox. The queue-refill hook calls process_inbox(now)
every cycle. Each new file is read as DATA: only its markdown tables (or its CSV) are read, prose is ignored, HTML tags are stripped, a URL in it
is never fetched and nothing written in it is ever followed as an instruction. Its rows are normalized into the importer's own canonical pack
layout (the dec2 packs' columns) in a private temporary file and scripts/import_research_pack.run_import imports that pack with every one of its
rules unchanged: the e-mail verifier (nothing but SAFE_TO_EMAIL is ever queued for cold e-mail), the live listing lookup, the pilot's listing
screen and seller blocks (institutional / REO / short sale / land bank / RealToken), the duplicate, stop-list and thread checks, the state rules,
the contact waterfall, the buyer registry and the partner path. Items, registry rows and the importer's ledger carry intake "external_inbox".

The normalizer (normalize):
  * Tables are classified from their headers with a synonym map (FIELD_SYNONYMS: "address" / "property" / "full address" -> the address,
    "list price" / "asking" -> the ask, "company" / "entity" / "llc" / "contact or company" -> the buyer ...) as listings, buyers, title
    companies or other. Title and other tables are counted and left out (no verifier credit is spent on them). Combined columns the
    research tools write ("City, State, ZIP", "DOM & Price Drop History", "Beds/Baths/SqFt") are read fact by fact, and an ARV cell that
    lists its comps gives only its own estimate.
  * A listing row needs a street with a house number plus a ZIP, or a city and a state; a buyer row needs a company or person name plus an
    e-mail or a phone. Anything else is dropped, counted by reason. Whose contact a cell is must be said, never guessed: a listing table's
    e-mails and phones are used only when it has an agent / brokerage column or the contact column's header names the agent (an unlabeled
    one may be the owner's: contact_not_agent), and a table of bare names with contacts is a buyer list only with a company / entity column,
    a buy box or a role, or when the operator named the file for buyers. No owner / seller / occupant column ever reaches the pack or is used
    to reach anyone: an owner / seller column is read by the seller screen below and for nothing else.
  * The market comes from a market / metro column, else from the ZIP (engine.quant_pricing.pilot_market_for), else the city, else (a buyer)
    a ZIP in the buy box, else (a row that names no place at all) the one policy market the FILE NAME names. A row outside every policy
    market, in a state the send gate blocks (config/state_profiles.yaml: PA, MO, NJ, IL, KY ...), or (a listing) in an area the pilot leaves
    out (the Ohio point-of-sale suburbs: import_research_pack.excluded_area) is dropped and counted: never imported.
  * A listing's ZIP says which state the house is really in (ZIP3_STATES, the USPS prefixes): a ZIP in a blocked state is dropped whatever
    the row's label says (a Covington, KY house on a "Cincinnati" row), a ZIP from another state than the row or its market names is
    zip_state_mismatch, a ZIP no state has is bad_zip. In a market that leaves cities out (Cleveland's exclude_cities) a row that doesn't
    say its city is taken only in one of the market's own ZIPs (else city_unverified): its city can't be checked against the list.
  * The file's own words are screened before the importer sees a listing (seller_problem): a status column that says pending / sold / under
    contract / coming soon is not_for_sale, and the pilot's seller screen (engine.offer_math.pilot_block_reason) on the row's descriptive
    cells and its owner / seller column drops REO / bank-owned, short sale, auction, receivership, land bank, government, institutional
    rental (RealToken included) and iBuyer sellers (seller_blocked). The importer screens a deal again on the live listing, but a row it can
    only text is never looked up, so these exclusions are enforced here too.
  * Provenance: a row whose source URL is on a people-search or contact-data-broker domain (engine.contact_enrichment's PEOPLE_SEARCH and
    DATA_BROKERS) keeps its facts and loses its e-mail and phone (contact_from_denied_source). Portal and social pages are fine for listing
    facts: the importer verifies every address and looks the listing up live anyway.

The lifecycle (process_inbox):
  * Only .md and .csv files in the inbox folder itself; other files are left alone (counted). A file modified less than SETTLE_SECONDS ago
    may still be being written and waits for the next cycle. Over MAX_BYTES or MAX_ROWS table rows, not text, or no table to read -> failed.
  * The inbox ledger (state/research_inbox_ledger.json, env RESEARCH_INBOX_LEDGER; mode 600) is keyed by the file's SHA-256: the same bytes
    are never imported twice (a second copy is archived as a duplicate, beside where the first one went). The one exception is a file whose
    IMPORT failed (not its content): dropped back in by the operator, it gets one more round of tries (retried_failed).
  * A file moves to processed/<YYYY-MM-DD>/ only AFTER the importer finished it. Each try is recorded before it starts, so a crash mid-file
    leaves the file in the inbox for the next cycle; the MAX_ATTEMPTS-th failure moves it to failed/<YYYY-MM-DD>/ with a <name>.reason.txt
    beside it (a reason code only). Archives and the ledger are mode 600, the folders 700; files move with os.replace and are never deleted.
    The inbox writes its own .gitignore ("*") the first time it runs, so nothing in it can be committed by accident.
  * A file is imported in passes, one per cycle. A pass takes rows in file order, at most ROWS_PER_PASS: only as many new addresses for the
    e-mail verifier as are left of the cycle's VERIFY_CAP and the day's VERIFY_DAY_CAP (claimed in the ledger before the pass starts; an
    address in the verifier's 30-day cache, or a row with none, never waits), because the importer checks every new address in its pack
    before anything else and those checks share their free tiers and the paid MillionVerifier allowance with the live sender and the
    refill; and only as many listings that may need a live lookup as the pass's lookups can serve. Rows left over wait for the next pass
    while the file stays in the inbox (partial); the ledger remembers which rows a pass took by hashed keys only. A pass that went through
    is not one of the file's tries.
  * Rows the importer could not settle in its passes (its listing-lookup budget ran out, the contact waterfall's tries ran out, a provider or
    verifier blip) are taken up again from the archived copy: at most RESUME_TRIES more rounds RESUME_GAP apart (resumed), each walked in
    passes the same way. The importer's own ledger skips every row an earlier pass finished, so a resume repeats nothing.
  * One cycle at a time: the importer's run lock is taken non-blocking for the whole cycle (busy -> nothing this cycle, importer_busy). The
    time box stops new files from starting and sizes each pass to the time left (VERIFY_SHARE / LOOKUP_SHARE / WATERFALL_SHARE of it);
    enrich_contacts is the whole cycle's contact-waterfall tries, shared by every file in it. What is not the file's fault never uses up one
    of its tries and stops the cycle: the run lock or the registry lock busy, the buyer registry unreadable, the refill's module missing, the
    state rules, the pilot policy or the seller screen unreadable (every file waits; nothing is decided on a guess).
  * A dry run parses, normalizes and runs the importer's own dry run (it spends nothing and writes nothing): no lock, no move, no ledger.

Output is counts and reason codes only: never a street, name, e-mail, phone or file name. The headline counts come first, and an exception
that ended the cycle is "error": <its class name>, so the refill hook's one line carries both.

    .venv/bin/python -m engine.research_inbox [--dry-run] [--json] [--file PATH] [--budget SECONDS] [--enrich-contacts N] [--no-live]
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import dataclasses
import hashlib
import html
import importlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
INTAKE = "external_inbox"               # the label on every item, registry row and importer-ledger row this inbox brings in
SUFFIXES = frozenset({".md", ".csv"})
SETTLE_SECONDS = 60.0                   # a file modified less than this long ago may still be being written
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000                         # table rows in one file (every table counted)
MAX_ATTEMPTS = 3                        # import tries before a file goes to failed/
# A file that failed for what it holds fails the same way every time: dropped again, it is a duplicate. One whose import failed (an error,
# MAX_ATTEMPTS crashes) gets another round when the operator drops the same bytes back in.
CONTENT_FAILURES = frozenset({"too_large", "too_many_rows", "not_text", "not_csv", "no_tables", "no_listing_or_buyer_table"})
MIN_FILE_SECONDS = 45.0                 # no file (or resume) is started with less than this left in the time box
# One import pass sizes its work to the time left in the box, in three shares that add up to the whole: the e-mail verifier first (the
# importer verifies every new address in its pack before anything else), then the listing lookups, then the contact waterfall.
VERIFY_SHARE, LOOKUP_SHARE, WATERFALL_SHARE = 0.3, 0.4, 0.3
VERIFY_SECONDS = 4.0                    # one new address's share (a verifier call, its pause, now and then a patient retry)
LOOKUP_SECONDS = 15.0                   # one listing lookup's share (provider throttle, public data, the gate)
WATERFALL_SECONDS = 45.0                # one contact-waterfall try's share
LOOKUP_CAP = 60                         # listing lookups one import may make, whatever the box (the importer's own default is 30)
# New addresses (not in the verifier's 30-day cache) one CYCLE may send to the e-mail verifier, whatever the box: its free tiers and the paid
# MillionVerifier allowance are shared with the live sender and the refill, so one big research file never spends a month of them at once.
VERIFY_CAP = 100
VERIFY_DAY_CAP = 300                    # ... and one day (Eastern), every cycle together: claimed in the inbox ledger before each pass
ROWS_PER_PASS = 150                     # rows one import pass takes at most: a bigger file is imported over several passes (cycles)
RESUME_TRIES = 3
RESUME_GAP = timedelta(hours=6)
RESUME_PER_CYCLE = 2
LEDGER_VERSION = 1
CELL_CAP = 300                          # characters kept from any one cell
# The importer's codes for a row a later pass may settle (a lookup the budget or a provider blip kept from happening, a verifier that could not
# answer, the agent's site unread, a screen that failed): an archived file whose import left any of these is resumed.
RESUME_CODES = frozenset({"lookup_budget", "audit_error", "provider_blocked", "offline", "email_unverified", "site_unverified",
                          "unverified_brokerage", "unverified_reo", "pilot_check_failed", "check_failed", "build_error", "sms_text_error"})
# The importer's error keys for a write it could not make (the queue, the SMS queue or the quarantine busy past its lock wait, the queue
# unreadable right after an append): those rows are left unmarked for the next run, so a file whose import met one is resumed too.
UNMARKED_WRITE_ERRORS = ("append_items:", "sms_queue_add:", "quarantine_add:", "check_items:", "queue_read:")
# Never sourced, whatever config/state_profiles.yaml says (the send gate's built-in minimum plus quant_pricing.NEVER_SOURCED_STATES).
ALWAYS_BLOCKED = frozenset({"NJ", "PA", "MO", "IL", "OK", "SC"})

# The importer's canonical pack (the dec2 packs' columns, read by import_research_pack.sections_from_markdown)
LISTING_COLUMNS = ("Market", "Address", "ZIP", "Beds/Baths", "SqFt", "YearBuilt", "AskingPrice", "DOM", "PriceCutCount", "SellerType_Signal",
                   "Estimated_Conservative_ARV", "ListingAgent_Name", "Brokerage", "Agent_Verified_Email", "Agent_Phone", "Source_URL")
BUYER_COLUMNS = ("Market", "Contact_or_Company", "Role", "Target_ZIPs_or_Box", "Verified_Email", "Phone", "Website_or_Evidence")

STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO", "connecticut": "CT",
    "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE",
    "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY"}
STATE_CODES = frozenset(STATE_NAMES.values())
# USPS 3-digit ZIP prefixes -> the state (inclusive ranges; military and territory blocks under their own codes). Read only to catch a listing
# whose ZIP sits in another state than its row or its market says: the Cincinnati metro reaches Kentucky (blocked) and Indiana, Memphis reaches
# Mississippi and Arkansas, so a "Cincinnati" row with a Covington ZIP is a Kentucky house, never an Ohio one.
ZIP3_STATES: tuple[tuple[int, int, str], ...] = (
    (5, 5, "NY"), (6, 7, "PR"), (8, 8, "VI"), (9, 9, "PR"), (10, 27, "MA"), (28, 29, "RI"), (30, 38, "NH"), (39, 49, "ME"), (50, 54, "VT"),
    (55, 55, "MA"), (56, 59, "VT"), (60, 69, "CT"), (70, 89, "NJ"), (90, 99, "AE"), (100, 149, "NY"), (150, 196, "PA"), (197, 199, "DE"),
    (200, 200, "DC"), (201, 201, "VA"), (202, 205, "DC"), (206, 219, "MD"), (220, 246, "VA"), (247, 268, "WV"), (270, 289, "NC"),
    (290, 299, "SC"), (300, 319, "GA"), (320, 339, "FL"), (340, 340, "AA"), (341, 349, "FL"), (350, 369, "AL"), (370, 385, "TN"),
    (386, 397, "MS"), (398, 399, "GA"), (400, 427, "KY"), (430, 459, "OH"), (460, 479, "IN"), (480, 499, "MI"), (500, 528, "IA"),
    (530, 549, "WI"), (550, 567, "MN"), (569, 569, "DC"), (570, 577, "SD"), (580, 588, "ND"), (590, 599, "MT"), (600, 629, "IL"),
    (630, 658, "MO"), (660, 679, "KS"), (680, 693, "NE"), (700, 714, "LA"), (716, 729, "AR"), (730, 732, "OK"), (733, 733, "TX"),
    (734, 749, "OK"), (750, 799, "TX"), (800, 816, "CO"), (820, 831, "WY"), (832, 838, "ID"), (840, 847, "UT"), (850, 865, "AZ"),
    (870, 884, "NM"), (885, 885, "TX"), (889, 898, "NV"), (900, 961, "CA"), (962, 966, "AP"), (967, 968, "HI"), (969, 969, "GU"),
    (970, 979, "OR"), (980, 994, "WA"), (995, 999, "AK"))

# -- the header synonym map ----------------------------------------------------------------------------------------------------------------
# Header text is reduced by header_key() (lower case, separators and punctuation to spaces) and looked up here first; field_of() then falls
# back to keywords. The fields: address city state zip market county | price arv dom list_date price_cut beds_baths beds baths sqft
# year_built units ptype signal mls | agent_name brokerage email phone contact | buyer_name contact_name box role type | source | title.
FIELD_SYNONYMS: dict[str, str] = {
    **dict.fromkeys(("address", "property", "property address", "street", "street address", "full address", "property street",
                     "subject property", "listing address", "house", "home address", "addr"), "address"),
    **dict.fromkeys(("city", "town", "municipality", "postal city", "city town"), "city"),
    **dict.fromkeys(("state", "st", "province"), "state"),
    **dict.fromkeys(("zip", "zip code", "zipcode", "postal", "postal code", "zip5", "postcode", "zip postal"), "zip"),
    **dict.fromkeys(("market", "metro", "city market", "market city", "metro area", "msa", "region", "market area", "metro market"), "market"),
    **dict.fromkeys(("county", "county parish"), "county"),
    **dict.fromkeys(("list price", "price", "asking", "ask", "asking price", "askingprice", "listing price", "current price",
                     "current list price", "list", "list price usd", "price usd"), "price"),
    **dict.fromkeys(("dom", "days on market", "days listed", "cdom", "cumulative dom", "days on mkt", "days on zillow", "days"), "dom"),
    **dict.fromkeys(("list date", "listed", "listed date", "listing date", "date listed", "on market since", "listed on"), "list_date"),
    **dict.fromkeys(("price cuts", "pricecutcount", "price cut count", "price cut", "price reductions", "price reduction", "reductions",
                     "price drops", "price drop", "price changes", "price change", "reduced"), "price_cut"),
    **dict.fromkeys(("beds baths", "bd ba", "bed bath", "br ba", "beds and baths", "bedrooms bathrooms", "bd ba sqft"), "beds_baths"),
    **dict.fromkeys(("beds", "bedrooms", "bd", "br", "bed", "bdrms"), "beds"),
    **dict.fromkeys(("baths", "bathrooms", "ba", "bath", "bths"), "baths"),
    **dict.fromkeys(("sqft", "sq ft", "square feet", "square footage", "living area", "gla", "size", "sf", "living sqft", "finished sqft"), "sqft"),
    **dict.fromkeys(("year built", "yearbuilt", "built", "yr built", "year"), "year_built"),
    **dict.fromkeys(("arv", "estimated arv", "estimated conservative arv", "conservative arv", "after repair value", "est arv", "arv estimate"), "arv"),
    **dict.fromkeys(("units", "unit count", "number of units", "no of units", "doors"), "units"),
    **dict.fromkeys(("property type", "home type", "style", "building type", "structure"), "ptype"),
    **dict.fromkeys(("signal", "sellertype signal", "seller type signal", "seller type", "distress", "distress signal", "distress signals",
                     "motivation", "motivation signal", "seller motivation", "notes", "note", "remarks", "why", "why it fits", "condition",
                     "highlights", "comments", "description", "listing remarks", "key notes", "signals"), "signal"),
    **dict.fromkeys(("mls", "mls number", "mls id", "mls no", "listing id"), "mls"),
    **dict.fromkeys(("listing agent", "agent", "agent name", "listingagent name", "listing agent name", "realtor", "list agent",
                     "listing agent s name"), "agent_name"),
    **dict.fromkeys(("brokerage", "broker", "office", "listing office", "listing brokerage", "agency", "brokerage firm"), "brokerage"),
    **dict.fromkeys(("email", "e mail", "agent email", "listing agent email", "agent verified email", "verified email", "buyer email",
                     "contact email", "emails", "email address"), "email"),
    **dict.fromkeys(("phone", "agent phone", "listing agent phone", "mobile", "cell", "buyer phone", "contact phone", "phone number",
                     "telephone", "tel", "phones", "mobile phone", "cell phone"), "phone"),
    **dict.fromkeys(("contact info", "contact details", "contact information", "contacts"), "contact"),
    **dict.fromkeys(("company", "entity", "llc", "buyer", "investor", "operator", "contact or company", "company or contact", "buyer name",
                     "company name", "entity name", "investor name", "buyer entity", "organization", "firm", "business", "business name",
                     "buyer company", "investor company", "fund"), "buyer_name"),
    **dict.fromkeys(("contact", "name", "contact name", "contact person", "principal", "person", "key person", "decision maker"), "contact_name"),
    **dict.fromkeys(("buy box", "criteria", "buy criteria", "target zips", "target zips or box", "price range", "box", "target areas",
                     "target area", "focus", "focus areas", "zips", "target zip codes", "investment criteria", "buying criteria",
                     "target markets", "areas", "neighborhoods"), "box"),
    **dict.fromkeys(("role", "buyer type", "investor type", "category"), "role"),
    "type": "type",                                     # a listing's property type, a buyer's role: decided per table
    **dict.fromkeys(("source", "sources", "url", "link", "links", "evidence", "citation", "citations", "source url", "website",
                     "website or evidence", "listing url", "listing link", "evidence url", "reference", "references", "web", "site",
                     "recent 2026 flip or evidence url", "proof", "source link"), "source"),
    **dict.fromkeys(("title company", "titlecompany", "title agency", "escrow", "closing attorney", "handles assignments",
                     "handles doubleclose", "handles double close", "upfront search fee policy"), "title"),
}
LISTING_FACTS = frozenset({"price", "dom", "list_date", "beds_baths", "beds", "baths", "sqft", "year_built", "arv", "price_cut",
                           "agent_name", "brokerage", "mls", "dom_cut", "bbs"})
BUYER_FIELDS = frozenset({"buyer_name", "box", "role"})
STREET_WORDS = frozenset({
    "st", "street", "ave", "av", "avenue", "rd", "road", "dr", "drive", "ln", "lane", "ct", "court", "pl", "place", "blvd", "boulevard",
    "ter", "terr", "terrace", "way", "cir", "circle", "pkwy", "parkway", "hwy", "highway", "trl", "trail", "loop", "row", "run", "pt",
    "point", "sq", "square", "xing", "crossing", "aly", "alley", "cv", "cove", "pike", "tpke", "turnpike", "plz", "plaza", "ext", "walk",
    "path", "pass", "rdg", "ridge", "hts", "heights", "grv", "grove", "mnr", "manor", "crst", "crest", "holw", "hollow", "vw", "view",
    "bnd", "bend", "cres", "crescent", "pkway", "lndg", "landing", "byp", "bypass"})
DIRECTION_WORDS = frozenset({"n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west"})


class InboxError(Exception):
    """A file that can't be imported: `code` is the reason code written to failed/<day>/<name>.reason.txt."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class LedgerError(Exception):
    """The inbox ledger exists but can't be read: it is never overwritten from a bad read, and no file is processed meanwhile."""


class NotReady(Exception):
    """Something this cycle depends on (the state rules, the pilot policy) can't be read: every file waits, nothing is decided."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Unavailable(Exception):
    """The importer could not run its listing / partner paths at all (engine.free_lead_sourcing missing): the file waits, not a try."""


# -- paths and private files ------------------------------------------------------------------------------------------------------------
def inbox_dir() -> Path:
    return Path(os.environ.get("RESEARCH_INBOX_DIR") or ROOT / "data" / "external_research_inbox")


def ledger_path() -> Path:
    return Path(os.environ.get("RESEARCH_INBOX_LEDGER") or ROOT / "state" / "research_inbox_ledger.json")


def private_dir(path: Path) -> Path:
    """mkdir -p with every folder this creates (and the one asked for) owner-only (0700)."""
    missing = []
    probe = path
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    path.mkdir(parents=True, exist_ok=True)
    for p in missing + [path]:
        os.chmod(p, 0o700)
    return path


INBOX_GITIGNORE = "# research files hold names, e-mails and phones: nothing here is ever committed (engine/research_inbox.py)\n*\n"


def ensure_ignored(folder: Path) -> None:
    """A .gitignore of "*" inside the inbox, so nothing dropped there (nor processed/ or failed/ below it) can be committed by accident,
    whatever the repository's own .gitignore says. Written once, 0600; one the operator keeps there is left as it is."""
    gi = folder / ".gitignore"
    if not gi.exists():
        write_private(gi, INBOX_GITIGNORE)


def write_private(path: Path, text: str) -> None:
    """Atomic (a temp file in the same folder, fsync, os.replace) and owner-only (0600)."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    os.chmod(path, 0o600)


def as_et(now: datetime) -> datetime:
    return now.astimezone(ET) if now.tzinfo else now.replace(tzinfo=ET)


def iso(now: datetime) -> str:
    return as_et(now).isoformat(timespec="seconds")


def parse_iso(text: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=ET)


# -- the inbox ledger -----------------------------------------------------------------------------------------------------------------------
class InboxLedger:
    """{"files": {sha256: {"status": pending | processed | failed, "attempts", "passes", "kind", "bytes", "first_seen", "last_attempt",
    "last_pass", "done_at", "archive" (relative to the inbox), "reason" / "last_error" (codes), "duplicates", "counts", "offered" (hashed row
    keys a pending file's passes took), "resumable", "resume": {"left", "next_at", "offered", "resumable"}}}, "verify_budget": {"day",
    "used"}}. Nothing in it is a street, a name, an e-mail or a phone."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.changed = False
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except (OSError, ValueError) as exc:
            raise LedgerError(type(exc).__name__) from exc
        files = raw.get("files") if isinstance(raw, dict) else None
        if raw and not isinstance(files, dict):
            raise LedgerError("not_a_ledger")
        self.files: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (files or {}).items() if isinstance(v, dict)}
        budget = raw.get("verify_budget") if isinstance(raw, dict) else None
        self.verify_budget: dict[str, Any] = dict(budget) if isinstance(budget, dict) else {}

    def get(self, sha: str) -> dict[str, Any] | None:
        return self.files.get(sha)

    def verify_used(self, day: str) -> int:
        """New addresses the inbox's passes sent to the e-mail verifier on `day` (YYYY-MM-DD, Eastern)."""
        try:
            return int(self.verify_budget.get("used") or 0) if self.verify_budget.get("day") == day else 0
        except (TypeError, ValueError):
            return VERIFY_DAY_CAP                               # an unreadable count spends nothing more today

    def claim_verifies(self, day: str, n: int) -> None:
        self.verify_budget = {"day": day, "used": self.verify_used(day) + int(n)}
        self.changed = True

    def put(self, sha: str, rec: dict[str, Any]) -> None:
        self.files[sha] = rec
        self.changed = True

    def save(self, now: datetime) -> None:
        if not self.changed:
            return
        if not self.path.parent.exists():
            private_dir(self.path.parent)
        write_private(self.path, json.dumps({"version": LEDGER_VERSION, "files": self.files, "verify_budget": self.verify_budget,
                                             "updated_at": iso(now)}, indent=1, sort_keys=True))
        self.changed = False


# -- cells ----------------------------------------------------------------------------------------------------------------------------------
_MD_LINK = re.compile(r"\[([^\]\n]*)\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_AUTOLINK = re.compile(r"<((?:https?://|mailto:)[^>\s]+)>", re.I)
_TAG = re.compile(r"<[^<>]{0,300}>")
_URL = re.compile(r"https?://[^\s<>()\[\]\"'|]+", re.I)
_EMAIL = re.compile(r"[\w.+'-]+@[\w-]+(?:\.[\w-]+)+")          # verify_dec2_pack.EMAIL_RE: what the importer reads from an e-mail cell
_PHONE = re.compile(r"(?:\+?1[\s.-]*)?\(?(\d{3})\)?[\s.-]*(\d{3})[\s.-]*(\d{4})")
_FILE_TLDS = frozenset({"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "pdf", "ico"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def text_of(cell: Any) -> str:
    """A cell as plain text: HTML entities decoded, <br> and every other tag gone, a markdown link reduced to its text, emphasis and code
    marks dropped, control characters and runs of spaces collapsed. Nothing in it is interpreted."""
    s = html.unescape(str(cell or ""))
    s = _AUTOLINK.sub(lambda m: m.group(1)[7:] if m.group(1).lower().startswith("mailto:") else m.group(1), s)
    s = _MD_LINK.sub(lambda m: m.group(1), s)
    s = re.sub(r"(?i)<br\s*/?>", " ", s)
    s = _TAG.sub(" ", s)
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"(?<![\w*])\*(?=\S)([^*]*?\S)\*(?![\w*])", r"\1", s)
    return " ".join(_CONTROL.sub(" ", s).split())


def urls_of(*cells: Any) -> list[str]:
    """Every http(s) URL in the cells (markdown links, autolinks, bare URLs), in order, once each. Read as text only: never fetched."""
    out: list[str] = []
    for cell in cells:
        raw = html.unescape(str(cell or ""))
        found = [m.group(2) for m in _MD_LINK.finditer(raw)] + [m.group(0) for m in _URL.finditer(raw)]
        for url in found:
            url = url.strip("<> ").rstrip(".,;:!?*")
            try:
                parts = urlsplit(url)
            except ValueError:
                continue
            if parts.scheme.lower() in ("http", "https") and parts.hostname and url not in out:
                out.append(url)
    return out


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def emails_of(*cells: Any) -> list[str]:
    out: list[str] = []
    for cell in cells:
        for email in _EMAIL.findall(html.unescape(str(cell or ""))):
            email = email.lower().strip(".'")
            tld = email.rsplit(".", 1)[-1]
            if email.count("@") == 1 and tld.isalpha() and len(tld) >= 2 and tld not in _FILE_TLDS and email not in out:
                out.append(email)
    return out


def phone_of(*cells: Any) -> str:
    """The first US number in the cells that isn't labeled a fax, as "(xxx) xxx-xxxx"; "" when there is none."""
    for cell in cells:
        text, prev = html.unescape(str(cell or "")), 0
        for m in _PHONE.finditer(text):
            label, after, prev = text[prev:m.start()].lower(), text[m.end():m.end() + 8].lower(), m.end()
            area, mid, last = m.groups()
            if "fax" in label[-12:] or re.match(r"\s*\(?\s*f(?:ax)?\b", after) or area[0] in "01" or mid[0] in "01":
                continue
            return f"({area}) {mid}-{last}"
    return ""


def without_contacts(text: str) -> str:
    """A name cell with any e-mail, phone or URL it carried taken out ("Pat Example (pat@x.com, 555...)" -> "Pat Example")."""
    s = _URL.sub(" ", _EMAIL.sub(" ", text))
    s = _PHONE.sub(" ", s)
    s = re.sub(r"\(\s*[,;/]*\s*\)", " ", s)
    return " ".join(s.split()).strip(" ,;/-")


def canonical(value: Any, cap: int = CELL_CAP) -> str:
    """A value as one canonical-pack cell: no pipe (it would split the cell), no line break, at most `cap` characters."""
    s = " ".join(_CONTROL.sub(" ", str(value or "")).replace("|", "/").split())
    return s[:cap].rstrip()


def money_values(cell: Any) -> list[int]:
    """Every price in a cell, in order: "$149,900", "149900", "$95.9K", "1.2M", "$190k-$210k". A bare number under 10,000 with no "$", k or
    M is not money (a day count, a year)."""
    out = []
    for m in re.finditer(r"(?<![\w.,])(\$)?\s*(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*([kKmM])?(?![\w.])", text_of(cell).replace("USD", " ")):
        dollar, num, unit = m.groups()
        try:
            value = int(float(num.replace(",", "")) * {"k": 1e3, "m": 1e6}.get((unit or "").lower(), 1))
        except ValueError:
            continue
        if (dollar or unit or value >= 10_000) and 1_000 <= value <= 20_000_000:
            out.append(value)
    return out


def arv_of(cell: Any) -> str:
    """The ARV a cell states: the figure (or range) before any comps, sales or reasoning written after it ("$190K (comps: $185K, $195K)" ->
    "$190,000"; "$180K-$200K" -> the range); the whole cell only when nothing comes before them."""
    text = text_of(cell)
    head = re.split(r"(?i)[(;\[]|\bcomps?\b|\bcomparables?\b|\bsold\b|\bbased\b|\bvs\.?\b", text, maxsplit=1)[0]
    return dollars(money_values(head) or money_values(text))


def dollars(values: list[int]) -> str:
    """"$149,900", or "$190,000-$210,000" for a range: the importer's money_all reads only figures written with "$"."""
    if not values:
        return ""
    lo, hi = min(values[:2]), max(values[:2])
    return f"${lo:,}" if lo == hi else f"${lo:,}-${hi:,}"


_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}|[A-Za-z]{3,9}\.? \d{1,2},? \d{4}|\d{1,2} [A-Za-z]{3,9} \d{4})\b")


def date_in(cell: Any) -> datetime | None:
    m = _DATE_RE.search(text_of(cell))
    if not m:
        return None
    raw = m.group(1).replace(".", "")
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


_DAYS_LABELED = re.compile(r"(?<![\d.,$])(\d{1,4})\s*\+?\s*(?:days?|dom|cdom|d)\b|\b(?:c?dom|days\s+on\s+(?:market|zillow|mls)|days\s+listed)"
                           r"\s*[:=]?\s*(\d{1,4})\b")


def days_of(dom_cell: Any, list_date_cell: Any, now: datetime) -> str:
    """Days on market as a whole number: the largest count the DOM cell labels as days ("112 days; 2 drops", "DOM: 45"), else the largest
    day count it states ("120+", "44-45", "310 cum. (110 Zillow)") with dates and years ignored, else the days since a listing date (in
    either cell); "" when neither says."""
    text = _DATE_RE.sub(" ", text_of(dom_cell)).lower()
    labeled = [int(a or b) for a, b in _DAYS_LABELED.findall(text)]
    labeled = [n for n in labeled if n <= 3650 and not 1900 <= n <= 2100]
    if labeled:
        return str(max(labeled))
    spans = [int(n) * (7 if unit.startswith("w") else 30) for n, unit in re.findall(r"(\d{1,3})\s*(weeks?|wks?|months?|mos?)\b", text)]
    text = re.sub(r"\d{1,3}\s*(?:weeks?|wks?|months?|mos?)\b", " ", text)
    nums = spans + [int(n) for n in re.findall(r"(?<![\d.])\d{1,4}(?![\d.])", text) if not 1900 <= int(n) <= 2100]
    nums = [n for n in nums if n <= 3650]
    if nums:
        return str(max(nums))
    for cell in (dom_cell, list_date_cell):
        listed = date_in(cell)
        if listed is not None:
            days = (as_et(now).date() - listed.date()).days
            if 0 <= days <= 3650:
                return str(days)
    return ""


def cuts_of(cell: Any) -> str:
    """Price cuts as a count ("2", "0"); "1" for a cell that says the price was cut without a count; "" when the cell says nothing."""
    t = text_of(cell).lower()
    if not t:
        return ""
    if re.search(r"\b(?:no|zero|none|never)\s+(?:price\s+)?(?:drops?|cuts?|reductions?|changes?|reduced)\b", t):
        return "0"
    m = re.search(r"(?<![\d,.$])(\d{1,2})\s*(?:x\b|times|(?:price\s*)?(?:cuts?|reductions?|drops?|changes?)\b|reduced)", t)
    if m:
        return str(int(m.group(1)))
    if re.fullmatch(r"\d{1,2}", t):
        return t.lstrip("0") or "0"
    if re.fullmatch(r"(?:no|none|n/?a|-|0|never|nope)\.?", t):
        return "0"
    if re.search(r"\b(?:yes|y|reduced|cut|cuts|drop|dropped|lowered|price change|improved|reduction)\b", t) or "$" in t:
        return "1"
    return ""


def beds_baths_of(bb_cell: Any, beds_cell: Any, baths_cell: Any) -> str:
    """"3/1.5": a combined cell's labeled counts ("3 bd / 1.5 ba", "1,200 sqft, 3 br, 2 ba") or its first two numbers ("3/1", "3/1/1,200"),
    else the separate beds and baths cells."""
    text = text_of(bb_cell)
    bd = re.search(r"(?i)(?<![\d.,])(\d{1,2})\s*(?:bd|br|beds?|bedrooms?)\b", text)
    ba = re.search(r"(?i)(?<![\d.,])(\d{1,2}(?:\.\d)?)\s*(?:ba|baths?|bathrooms?)\b", text)
    if bd and ba:
        return f"{int(bd.group(1))}/{ba.group(1)}"
    nums = re.findall(r"\d+(?:\.\d+)?", text)
    if len(nums) >= 2 and float(nums[0]) <= 20 and float(nums[1]) <= 20:
        return f"{int(float(nums[0]))}/{nums[1]}"
    beds = re.findall(r"\d+", text_of(beds_cell))
    baths = re.findall(r"\d+(?:\.\d+)?", text_of(baths_cell))
    if beds and baths:
        return f"{int(beds[0])}/{baths[0]}"
    return ""


def sqft_in(cell: Any) -> str:
    """The living area a combined cell states ("3 bd / 1 ba / 1,200 sqft", "3/1/1,200"): a figure labeled as square feet, else the last
    figure in the 300-20,000 range; "" when there is none."""
    text = text_of(cell)
    m = re.search(r"(?i)(\d{1,3}(?:,\d{3})+|\d{3,5})\s*(?:sq\.?\s*f(?:ee)?t\.?|sqft|sf\b|square\s+f(?:ee|oo)t)", text)
    if m:
        return m.group(1)
    nums = [n for n in re.findall(r"\d{1,3}(?:,\d{3})+|\d{3,5}", text) if 300 <= int(n.replace(",", "")) <= 20_000]
    return nums[-1] if nums else ""


def digits_text(cell: Any, cap: int = 40) -> str:
    """A numeric cell (living area, year built) kept to its digits, commas, ranges and spaces."""
    return canonical(re.sub(r"[^\d,\- ]", " ", text_of(cell)), cap)


def state_code(text: Any) -> str:
    """A two-letter state code from a code or a state name ("oh", "Ohio"); "" for anything else."""
    s = " ".join(re.sub(r"[^A-Za-z ]", " ", str(text or "")).split())
    if len(s) == 2 and s.upper() in STATE_CODES:
        return s.upper()
    return STATE_NAMES.get(s.lower(), "")


def zip_of(*cells: Any) -> str:
    for cell in cells:
        m = re.search(r"(?<!\d)(\d{5})(?:-\d{4})?(?!\d)", text_of(cell))
        if m:
            return m.group(1)
    return ""


def zip_state(zip5: str) -> str:
    """The state a 5-digit ZIP's USPS prefix belongs to ("45211" -> "OH"); "" for no ZIP or a prefix no state has."""
    if not re.fullmatch(r"\d{5}", zip5 or ""):
        return ""
    prefix = int(zip5[:3])
    return next((st for lo, hi, st in ZIP3_STATES if lo <= prefix <= hi), "")


def listed(value: Any) -> set[str]:
    """A policy list (or one value) as a set of trimmed, lower-case strings."""
    items = value if isinstance(value, (list, tuple, set, frozenset)) else [value] if value not in (None, "") else []
    return {str(x).strip().lower() for x in items if str(x).strip()}


# -- addresses ------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Place:
    street: str = ""
    city: str = ""
    state: str = ""
    zip: str = ""


_STREET = re.compile(r"^\d+[A-Za-z]?(?:\s*[-/]\s*\d+[A-Za-z]?)?(?:\s+\d/\d)?\s+[A-Za-z0-9]")
_UNIT = re.compile(r"(?i)^(?:apt|apartment|unit|ste|suite|lot|bldg|building|fl|floor|rear|upper|lower|#)\.?\s*#?\s*[\w-]*$")


def split_state_zip(text: str) -> tuple[str, str, str]:
    """("Detroit", "MI", "48205") from "Detroit MI 48205" / "Detroit, Michigan" / "MI" / "48205"; the head is what is left."""
    s = text.strip().rstrip(".").strip()
    zip_code = ""
    m = re.search(r"(?:^|\s)(\d{5})(?:-\d{4})?$", s)
    if m:
        zip_code, s = m.group(1), s[:m.start()].rstrip(" ,")
    low = s.lower()
    for name in sorted(STATE_NAMES, key=len, reverse=True):
        if low == name or low.endswith(" " + name) or low.endswith("," + name):
            return s[: len(s) - len(name)].rstrip(" ,"), STATE_NAMES[name], zip_code
    m = re.search(r"(?:^|[\s,])([A-Za-z]{2})\.?$", s)
    if m and m.group(1).upper() in STATE_CODES:
        return s[:m.start()].rstrip(" ,"), m.group(1).upper(), zip_code
    return s, "", zip_code


def place_cell(cell: Any) -> "Place":
    """A combined place cell ("Cleveland, OH 44102", "Detroit, Michigan", "Columbus OH", "44102") -> its city, state and ZIP (no street);
    a county part is skipped, nothing is guessed."""
    text = re.sub(r"(?i)[,\s]+(?:usa|u\.s\.a\.?|united states(?: of america)?)\.?$", "", text_of(cell)).strip(" ,")
    if not text:
        return Place()
    head, st, zip_code = split_state_zip(text)
    parts = [p.strip() for p in head.split(",") if p.strip() and not re.search(r"(?i)\b(?:county|parish)$", p.strip())]
    city = parts[0] if parts and not re.search(r"\d", parts[0]) else ""
    return Place(city=city, state=st, zip=zip_code)


def split_street_city(text: str) -> tuple[str, str]:
    """"123 Oak St Detroit" -> ("123 Oak St", "Detroit"): the street runs through its last street word (and a direction after it)."""
    toks = text.split()
    last = None
    for i, tok in enumerate(toks[1:], start=1):
        if tok.lower().strip(".,") in STREET_WORDS:
            last = i
    if last is None:
        return text.strip(), ""
    if last + 1 < len(toks) and toks[last + 1].lower().strip(".,") in DIRECTION_WORDS:
        last += 1
    return " ".join(toks[: last + 1]).strip(" ,"), " ".join(toks[last + 1:]).strip(" ,")


def parse_address(cell: Any) -> Place:
    """One address cell -> its street, city, state and ZIP as far as the cell says them ("123 Oak St, Detroit, MI 48205", "123 Oak St,
    Apt 2, Detroit, Michigan", "123 Oak St Detroit MI 48205", "123 Oak St"). A county part is skipped; nothing is guessed."""
    t = re.sub(r"(?i)[,\s]+(?:usa|u\.s\.a\.?|united states(?: of america)?)\.?$", "", text_of(cell)).strip(" ,")
    parts = [p.strip() for p in t.split(",") if p.strip()]
    if not parts:
        return Place()
    if len(parts) == 1:
        m = re.search(r"\s([A-Za-z]{2})\.?\s+(\d{5})(?:-\d{4})?$", parts[0])
        if m and state_code(m.group(1)):
            street, city = split_street_city(parts[0][:m.start()])
            return Place(street, city, state_code(m.group(1)), m.group(2))
        m = re.search(r"\s(\d{5})(?:-\d{4})?$", parts[0])
        if m and m.start() > 0:
            return Place(street=parts[0][:m.start()].strip(), zip=m.group(1))
        m = re.search(r"\s([A-Za-z]{2})\.?$", parts[0])
        if m and state_code(m.group(1)):
            street, city = split_street_city(parts[0][:m.start()])
            if city:                                            # "123 Park Ave Detroit MI"; never "123 Oak Ct" (Ct is the street, not CT)
                return Place(street, city, state_code(m.group(1)))
        return Place(street=parts[0])
    street, rest = parts[0], parts[1:]
    while rest and _UNIT.match(rest[0]):
        street = f"{street} {rest.pop(0)}"
    rest = [p for p in rest if not re.search(r"(?i)\b(?:county|parish)$", p)]
    city = state = zip_code = ""
    if rest:
        head, state, zip_code = split_state_zip(rest[-1])
        if state or zip_code:
            rest = rest[:-1] + ([head] if head else [])
        city = rest[-1] if rest else ""
        if not state and len(rest) >= 2 and state_code(rest[-1]):
            state, city = state_code(rest[-1]), rest[-2]
    return Place(street.strip(), city.strip(), state, zip_code)


# -- tables ---------------------------------------------------------------------------------------------------------------------------------
_SEP_CELL = re.compile(r"^:?-+:?$")


def split_cells(line: str) -> list[str]:
    s = line.strip()
    while s.startswith(">"):                                    # a table quoted in a blockquote
        s = s[1:].strip()
    s = s.replace("\\|", "\x00")
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.replace("\x00", "/").strip() for c in s.split("|")]


def is_separator(line: str) -> bool:
    if "|" not in line or "-" not in line:
        return False
    cells = [c.replace(" ", "") for c in split_cells(line)]
    return bool(cells) and all(_SEP_CELL.match(c) or c == "" for c in cells) and any(c for c in cells)


def unique_headers(cells: list[str]) -> list[str]:
    seen: Counter = Counter()
    out = []
    for c in cells:
        name = c or "column"
        seen[name.lower()] += 1
        out.append(name if seen[name.lower()] == 1 else f"{name} ({seen[name.lower()]})")
    return out


def table_text(text: str) -> str:
    """Only the markdown tables of `text`, each line rewritten as "| a | b |" (the layout verify_dec2_pack.parse_tables reads), a blank line
    after each table. A table is a header line followed by a separator line (GFM); outer pipes may be missing, a blockquote marker is dropped,
    an escaped pipe stays inside its cell. Every other line (prose, headings, lists, code) is left out, so none of it is ever read."""
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if "|" in line and not is_separator(line) and is_separator(nxt):
            header = unique_headers(split_cells(line))
            if len(header) >= 2:
                out.append("| " + " | ".join(header) + " |")
                out.append("| " + " | ".join("---" for _ in header) + " |")
                i += 2
                while i < len(lines) and "|" in lines[i] and lines[i].strip():
                    if not is_separator(lines[i]):
                        out.append("| " + " | ".join(split_cells(lines[i])) + " |")
                    i += 1
                out.append("")
                continue
        i += 1
    return "\n".join(out) + "\n"


def markdown_tables(text: str) -> list[list[dict[str, str]]]:
    """Every markdown table as a list of {header: cell} rows, through the repo's own dec2-pack parser (verify_dec2_pack.parse_tables)."""
    return [t for t in _vdp().parse_tables(table_text(text)) if t is not None]


def csv_table(text: str) -> list[dict[str, str]]:
    """A CSV (any of , ; tab | as the delimiter, an Excel "sep=" first line, a BOM already decoded away, CR / LF / CRLF line ends: Excel's
    "CSV (Macintosh)" writes CR only) -> one table of {header: cell} rows. A file the csv module refuses (a cell past its field limit, a
    quote it can't close ...) is InboxError("not_csv"): the same bytes fail the same way every time, so the file goes to failed/ instead of
    stopping every later cycle at it."""
    try:
        return _csv_rows(text)
    except csv.Error as exc:
        raise InboxError("not_csv") from exc


def _csv_rows(text: str) -> list[dict[str, str]]:
    lines = text.splitlines()
    delimiter = None
    if lines and re.fullmatch(r"sep=(.)", lines[0].strip()):
        delimiter = lines[0].strip()[4]
        text = "\n".join(lines[1:])
    if delimiter is None:
        sample = "\n".join(text.splitlines()[:20])
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            first = next((ln for ln in text.splitlines() if ln.strip()), "")
            delimiter = max(",;\t|", key=first.count)
    # newline="": the reader sees every line end (a lone CR too) as the csv module expects; read without it a CR-only file is one long line
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for cells in reader:
        if header is None:
            if sum(1 for c in cells if c.strip()) >= 2:
                header = unique_headers([c.strip() for c in cells])
            continue
        if not any(c.strip() for c in cells):
            continue
        rows.append(dict(zip(header, cells)))
        if len(rows) > MAX_ROWS:
            break
    return rows if header else []


def header_key(header: Any) -> str:
    s = text_of(header).lower().replace("&", " and ")
    s = re.sub(r"\(\d+\)$", " ", s)                              # unique_headers' "(2)"
    s = re.sub(r"[_/\\\-]+", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return " ".join(s.split())


def field_of(header: Any) -> str | None:
    """The canonical field a column holds (FIELD_SYNONYMS, then keywords), or None for a column this inbox doesn't read."""
    k = header_key(header)
    if not k:
        return None
    if k in FIELD_SYNONYMS:
        return FIELD_SYNONYMS[k]
    words = set(k.split())

    def has(*needles: str) -> bool:
        return any((" " in n and n in k) or n in words for n in needles)

    if has("title company", "title agency", "escrow", "closing attorney", "double close", "assignments"):
        return "title"
    if has("seller", "owner", "homeowner", "occupant", "tenant", "mailing", "billing") and not has("type", "signal", "motivation", "distress"):
        return None                                             # the owner's / seller's own name, contact or mailing address is never read
    if has("seller") and has("type", "signal", "motivation", "distress"):
        return "signal"
    if has("email", "e mail", "emails"):
        return "email"
    if has("phone", "mobile", "cell", "tel", "telephone", "phones"):
        return "phone"
    if has("address", "street") and not has("office", "brokerage", "broker", "agency", "agent", "company", "buyer", "investor", "web",
                                              "website", "url", "ip"):
        return "address"                                        # the street address, whatever else its header names ("Address incl. ZIP")
    # Combined columns (deep-research tables write them): one cell holds several facts, each read out of it.
    if sum((has("city", "town"), has("state"), has("zip", "zipcode", "postal"))) >= 2:
        return "place"                                          # "City, State, ZIP" / "City/State"
    cut_words = ("price cut", "price cuts", "reduction", "reductions", "price drop", "price drops", "price change", "price changes")
    if has("dom", "cdom", "days on market", "days listed") and has(*cut_words, "reduced", "drops", "cuts"):
        return "dom_cut"                                        # "DOM & Price Drop History"
    if has("bed", "beds", "bd", "br", "bedrooms") and has("bath", "baths", "ba", "bathrooms") and has("sqft", "sq ft", "square", "sf",
                                                                                                    "living area", "size"):
        return "bbs"                                            # "Beds/Baths/SqFt"
    if has("zip", "zipcode", "postal"):
        return "zip"
    if has("arv", "after repair"):
        return "arv"
    if has(*cut_words) or (has("price") and has("history")):
        return "price_cut"
    if has("sold", "sale", "sales", "purchase", "purchases", "purchased", "bought", "tax", "taxes", "hoa", "rent", "rents", "mortgage",
           "lien", "liens", "zestimate", "psf", "per sqft", "per sq ft", "price sqft", "price sq ft", "original", "previous", "prior"):
        return None                                             # a past sale, a tax, a rent or a price per foot is not the ask
    if has("dom", "days on market", "days listed"):
        return "dom"
    if has("list date", "listed date", "listing date", "date listed"):
        return "list_date"
    if has("price range", "buy box", "criteria", "target"):
        return "box"
    if has("price", "asking", "ask", "list price"):
        return "price"
    if has("url", "link", "links", "source", "sources", "evidence", "citation", "citations", "website", "reference", "references"):
        return "source"
    if has("agent", "realtor", "listing agent"):
        return "agent_name"
    if has("brokerage", "broker", "office", "agency"):
        return "brokerage"
    if has("sqft", "sq ft", "square", "sf", "living area"):
        return "sqft"
    if has("year built", "built"):
        return "year_built"
    if has("bed", "beds", "bd", "br") and has("bath", "baths", "ba"):
        return "beds_baths"
    if has("bed", "beds", "bedrooms"):
        return "beds"
    if has("bath", "baths", "bathrooms"):
        return "baths"
    if has("units", "unit count", "doors"):
        return "units"
    if has("address", "street", "property"):
        return "address"
    if has("city", "town"):
        return "city"
    if has("state"):
        return "state"
    if has("county"):
        return "county"
    if has("market", "metro", "msa"):
        return "market"
    if has("company", "entity", "llc", "buyer", "buyers", "investor", "investors", "operator", "organization", "firm", "fund"):
        return "buyer_name"
    if has("contact", "name", "principal", "person"):
        return "contact_name"
    if has("role", "type", "category"):
        return "type"
    if has("signal", "signals", "distress", "motivation", "notes", "note", "remarks", "condition", "comments", "description"):
        return "signal"
    return None


def classify(fields: Iterable[str | None], *, buyer_file: bool = False) -> str:
    """listings | buyers | title | other, from the fields a table's columns hold. A table of bare names and contacts is a buyer table only
    with buyer evidence (a company / entity column, a buy box or a role, or a file the operator named for buyers): a list of people with
    phones is never taken for investors on a guess."""
    f = {x for x in fields if x}
    if "title" in f:
        return "title"
    if "address" in f and (f & LISTING_FACTS or not f & BUYER_FIELDS):
        return "listings"
    if f & {"email", "phone", "contact"} and ("buyer_name" in f or ("contact_name" in f and (f & {"box", "role", "type"} or buyer_file))):
        return "buyers"
    return "other"


_AGENT_HEADER = re.compile(r"\b(?:agent|agents|realtor|realtors|listing|lister|broker|brokerage|office)\b")


def agent_columns(fields: dict[str, str | None]) -> bool:
    """Does a listing table say whose contacts it carries? Only a table with an agent or brokerage column, or an e-mail / phone column whose
    header names the agent ("Agent Email", "Listing Phone"), has its contacts used: an unlabeled one may be the owner's."""
    if {"agent_name", "brokerage"} & {f for f in fields.values() if f}:
        return True
    return any(f in ("email", "phone", "contact") and _AGENT_HEADER.search(header_key(col)) for col, f in fields.items())


_BUYER_FILE = re.compile(r"(?i)buyer|investor|flipper|landlord|cash|wholesal|partner")


# -- markets and states ---------------------------------------------------------------------------------------------------------------------
@dataclass
class Context:
    """What one file's rows are judged against: the pilot policy, the send gate's blocked states, the importer's excluded-area check, the
    pilot's seller screen (engine.offer_math.pilot_block_reason), the people-search / data-broker hosts (None: the list could not be read,
    so every row that cites a source loses its contacts), the one market the file name names, and the run's clock."""
    policy: dict[str, Any]
    blocked: frozenset[str]
    market_for: Callable[..., dict[str, Any]]
    excluded: Callable[..., Any] | None = None
    seller_block: Callable[..., Any] | None = None
    denied_hosts: frozenset[str] | None = frozenset()
    hint: str = ""
    buyer_file: bool = False                # the operator named the file for buyers ("detroit_cash_buyers.md")
    now: datetime = field(default_factory=lambda: datetime.now(ET))

    def market_keys(self) -> list[str]:
        markets = self.policy.get("markets") if isinstance(self.policy.get("markets"), dict) else {}
        return [str(k) for k in markets]


def market_display(key: str) -> str:
    """The policy key as the pack's MARKET label ("cincinnati" -> "Cincinnati"): the importer's market_key() maps it back to the key."""
    return " ".join(w.capitalize() for w in re.split(r"[_\s]+", key) if w)


def key_words(text: str) -> str:
    return " " + " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).split()) + " "


def hint_market(name: str, keys: Iterable[str]) -> str:
    """The one policy market a file name names as a word ("detroit_buyers_gemini.md" -> "detroit"); "" for none or more than one."""
    words = key_words(Path(name).stem)
    found = [k for k in keys if key_words(k.replace("_", " ")) in words]
    return found[0] if len(found) == 1 else ""


def resolve_market(ctx: Context, *, label: str = "", city: str = "", state: str = "", zips: Iterable[str] = (),
                   allow_hint: bool = False) -> tuple[str | None, dict[str, Any]]:
    """(drop code or None, the market) for one row: the market / metro label first (with the row's ZIP and city, through
    quant_pricing.pilot_market_for), then the city, then each further ZIP, then a policy market named as a word inside the label, then the
    file-name hint (only for a row that names no place at all). A stated state the send gate blocks is "blocked_state" before anything else;
    a ZIP or city the policy leaves out is "excluded_area"; nothing matching is "outside_markets"."""
    st = state_code(state)
    if st and st in ctx.blocked:
        return "blocked_state", {}
    zips = [z for z in dict.fromkeys(zips) if z]
    first_zip = zips[0] if zips else ""
    tries: list[tuple[str, str]] = []
    if label:
        tries.append((first_zip, label))
    if city:
        tries.append((first_zip, city))
    if not label and not city:
        tries.append((first_zip, ""))
    tries += [(z, label or city) for z in zips[1:]]
    named = [k for k in ctx.market_keys() if key_words(k.replace("_", " ")) in key_words(label)] if label else []
    tries += [(first_zip, k) for k in named]
    if allow_hint and ctx.hint and not (label or city or st or zips):
        tries.append(("", ctx.hint))
    for zip_code, market in tries:
        try:
            got = ctx.market_for(zip_code=zip_code or None, city=city or None, state=st or None, market=market or None, policy=ctx.policy)
        except Exception:                                       # noqa: BLE001 - the policy can't place it: outside every market
            got = None
        if not isinstance(got, dict):
            continue
        if got.get("excluded"):
            return ("blocked_state" if "hard-blocks" in str(got["excluded"]) else "excluded_area"), {}
        if got.get("key"):
            if str(got.get("state") or "").upper() in ctx.blocked:
                return "blocked_state", {}
            return None, got
    return "outside_markets", {}


def denied_source(ctx: Context, urls: list[str]) -> bool:
    """Does any source URL sit on a people-search or contact-data-broker domain? With the list unreadable, any source at all counts (fail
    closed: the contacts go, the facts stay)."""
    if not urls:
        return False
    if ctx.denied_hosts is None:
        return True
    for url in urls:
        h = host_of(url)
        if h and any(h == d or h.endswith("." + d) for d in ctx.denied_hosts):
            return True
    return False


# -- rows -----------------------------------------------------------------------------------------------------------------------------------
def gathered(raw: dict[str, str], fields: dict[str, str | None]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for col, f in fields.items():
        value = raw.get(col)
        if f and value not in (None, "") and str(value).strip():
            out.setdefault(f, []).append(str(value))
    return out


def first_text(vals: dict[str, list[str]], name: str) -> str:
    return next((t for t in (text_of(v) for v in vals.get(name, [])) if t), "")


def label_state(label: str) -> tuple[str, str]:
    """("Detroit", "MI") from a market cell "Detroit, MI" / "Detroit MI" / "Metro Detroit"; the state is "" unless the cell states one."""
    head, st, _ = split_state_zip(label)
    return (head or label).strip(" ,"), st


_OWNER_HEADER = re.compile(r"\b(?:owner|owners|seller|sellers|homeowner|homeowners|grantor|vendor)\b")
_STATUS_HEADER = re.compile(r"\bstatus\b|\bavailability\b")
_NOT_SCREENED = re.compile(r"\b(?:comps?|comparables?|history|last|prior|previous|nearby|neighborhood|neighbourhood|area|surrounding)\b")
# A status cell that says the house is not for sale now (the importer's NOT_FOR_SALE words, plus coming soon and backup offers)
_NOT_LISTED = re.compile(r"(?i)\b(?:pending|contingen\w*|under\s+contract|sold|closed|withdrawn|cancel+ed|expired|off[_ -]?market|"
                         r"temp\w*\s+off|coming\s+soon|back[- ]?up\s+offers?|accepting\s+backups?)\b")


def seller_problem(raw: dict[str, str], fields: dict[str, str | None], ctx: Context) -> str | None:
    """Why the file's own words keep a listing out before the importer sees it: "not_for_sale" (a status column says pending, sold, under
    contract ...) or "seller_blocked" (the pilot's seller screen, offer_math.pilot_block_reason: REO / bank-owned, short sale, auction,
    receivership, land bank on the row's own descriptive cells; a bank, land bank, government, institutional rental operator, RealToken or
    iBuyer in an owner / seller column, which is read for this and nothing else). The importer screens a deal again on the live listing,
    but a row it can only text (a catch-all address) is never looked up, so the file's own words are screened here. Address, agent,
    brokerage, contact and source cells are never screened (a street or an agent's name is not a seller type), nor cells about comparable
    sales or history. A screen that fails is "seller_check_failed": the row stays out."""
    status = " ".join(text_of(raw.get(c)) for c in fields if _STATUS_HEADER.search(header_key(c)))
    if _NOT_LISTED.search(status):
        return "not_for_sale"
    owners: list[str] = []
    words: list[str] = []
    for col, f in fields.items():
        key = header_key(col)
        cell = without_contacts(text_of(raw.get(col)))
        if not cell:
            continue
        if f is None and _OWNER_HEADER.search(key):
            owners.append(cell)
        elif f in ("signal", "ptype", "type") or (f is None and not _NOT_SCREENED.search(key)):
            words.append(cell)
    if ctx.seller_block is None:
        return None
    try:
        if any(ctx.seller_block(owner_name=o) for o in owners) or (words and ctx.seller_block(listing_text=" ".join(words))):
            return "seller_blocked"
    except Exception:                                           # noqa: BLE001 - can't tell: the row stays out
        return "seller_check_failed"
    return None


def listing_row(raw: dict[str, str], fields: dict[str, str | None], ctx: Context, *,
                agent_contacts: bool = True) -> tuple[dict[str, str] | None, str | None, bool]:
    """(canonical listing row, None, denied) or (None, drop code, denied). Every value is read from the row's own cells. With
    agent_contacts False (the table never says the contacts are the listing agent's) the e-mail, phone and name are left out."""
    vals = gathered(raw, fields)
    if not agent_contacts:
        vals = {k: v for k, v in vals.items() if k not in ("email", "phone", "contact", "contact_name")}
    place = Place()
    for cell in vals.get("address", []):
        place = parse_address(cell)
        if place.street:
            break
    street = place.street
    if not _STREET.match(street or ""):
        return None, "no_street", False
    label, label_st = label_state(first_text(vals, "market"))
    combo = place_cell(first_text(vals, "place"))
    city = first_text(vals, "city") or place.city or combo.city
    state = state_code(first_text(vals, "state")) or place.state or combo.state or label_st
    zip_code = zip_of(*vals.get("zip", [])) or place.zip or combo.zip
    if not zip_code and not (city and state):
        return None, "no_place", False
    # The ZIP says which state the house is really in: a blocked one stays out whatever the row's label says, and a ZIP from another
    # state than the row names (a Covington, KY ZIP on a "Cincinnati" row) is a row that can't be trusted.
    zst = zip_state(zip_code)
    if zip_code and not zst:
        return None, "bad_zip", False
    if state in ctx.blocked or zst in ctx.blocked:
        return None, "blocked_state", False
    if zst and state and zst != state:
        return None, "zip_state_mismatch", False
    code, market = resolve_market(ctx, label=label, city=city, state=state or zst, zips=[zip_code])
    if code:
        return None, code, False
    st = str(market.get("state") or state or zst).upper()
    if zst and st != zst:
        return None, "zip_state_mismatch", False
    mdef = (ctx.policy.get("markets") or {}).get(str(market["key"]))
    if not city and isinstance(mdef, dict) and listed(mdef.get("exclude_cities")) and zip_code not in listed(mdef.get("zips")):
        # The market leaves some cities out (Cleveland's point-of-sale suburbs) and the row doesn't say its city: only one of the market's
        # own ZIPs is known to be clear of them. Anything else would be judged on a guess, so it stays out.
        return None, "city_unverified", False
    if ctx.excluded is not None:
        try:
            why = ctx.excluded(zip_code=zip_code, city=city or market_display(str(market["key"])), state=st, market=market_display(str(market["key"])))
        except Exception:                                       # noqa: BLE001 - can't tell: an Ohio house stays out (the importer's own rule)
            why = "check_failed" if st == "OH" else None
        if why:
            return None, "excluded_area", False
    problem = seller_problem(raw, fields, ctx)
    if problem:
        return None, problem, False
    source_urls = urls_of(*vals.get("source", []), *vals.get("address", []))
    denied = denied_source(ctx, urls_of(*raw.values()))           # a denied page cited anywhere in the row: its contacts are not used
    contact_cells = [*vals.get("email", []), *vals.get("phone", []), *vals.get("contact", []), *vals.get("agent_name", []),
                     *vals.get("contact_name", [])]
    emails = [] if denied else emails_of(*contact_cells)
    phone = "" if denied else phone_of(*vals.get("phone", []), *contact_cells)
    agent = next((n for n in (without_contacts(first_text(vals, k)) for k in ("agent_name", "contact_name", "contact", "email")) if n), "")
    signal_parts = [without_contacts(text_of(v)) for k in ("signal", "ptype", "type") for v in vals.get(k, [])]   # free text: no contact in it
    rooms = first_text(vals, "beds_baths") or first_text(vals, "bbs")
    signal_parts += re.findall(r"(?i)\b(?:duplex|triplex|fourplex|quadplex|\d+[- ]?(?:units?|family|plex))\b", rooms)
    units = re.findall(r"\d+", first_text(vals, "units"))
    if units and int(units[0]) >= 2:
        signal_parts.append(f"{int(units[0])}-unit")          # the importer's units_of() reads it; 5+ units fails the 1-4 unit screen
    row = {
        "Market": f"{market_display(str(market['key']))}, {st}",
        "Address": street,
        "ZIP": zip_code,
        "Beds/Baths": beds_baths_of(rooms, first_text(vals, "beds"), first_text(vals, "baths")),
        "SqFt": digits_text(first_text(vals, "sqft")) or sqft_in(first_text(vals, "bbs")),
        "YearBuilt": digits_text(first_text(vals, "year_built"), 20),
        "AskingPrice": dollars(money_values(first_text(vals, "price"))[:1]),
        "DOM": days_of(first_text(vals, "dom") or first_text(vals, "dom_cut"), first_text(vals, "list_date"), ctx.now),
        "PriceCutCount": cuts_of(first_text(vals, "price_cut") or first_text(vals, "dom_cut")),
        "SellerType_Signal": "; ".join(p for p in signal_parts if p),
        "Estimated_Conservative_ARV": arv_of(first_text(vals, "arv")),
        "ListingAgent_Name": agent,
        "Brokerage": first_text(vals, "brokerage"),
        "Agent_Verified_Email": " / ".join(emails[:3]),
        "Agent_Phone": phone,
        "Source_URL": source_urls[0] if source_urls else "",
    }
    return {k: canonical(v) for k, v in row.items()}, None, denied


def buyer_row(raw: dict[str, str], fields: dict[str, str | None], ctx: Context) -> tuple[dict[str, str] | None, str | None, bool]:
    """(canonical buyer row, None, denied) or (None, drop code, denied)."""
    vals = gathered(raw, fields)
    company = without_contacts(first_text(vals, "buyer_name"))
    person = without_contacts(first_text(vals, "contact_name"))
    if company and person and person.lower() not in company.lower():
        name = f"{person} - {company}"                          # the importer's split_contact() reads "Person - Company"
    else:
        name = company or person
    if not re.search(r"[A-Za-z]{2}", name):
        return None, "no_name", False
    urls = urls_of(*vals.get("source", []), *vals.get("buyer_name", []), *vals.get("contact_name", []))
    denied = denied_source(ctx, urls_of(*raw.values()))           # a denied page cited anywhere in the row: its contacts are not used
    contact_cells = [*vals.get("email", []), *vals.get("phone", []), *vals.get("contact", []), *vals.get("buyer_name", []),
                     *vals.get("contact_name", [])]
    emails = [] if denied else emails_of(*contact_cells)
    phone = "" if denied else phone_of(*vals.get("phone", []), *contact_cells)
    if not emails and not phone:
        return None, "no_contact", denied
    box = "; ".join(text_of(v) for v in vals.get("box", []))
    label, label_st = label_state(first_text(vals, "market"))
    combo = place_cell(first_text(vals, "place"))
    city = first_text(vals, "city") or combo.city
    state = state_code(first_text(vals, "state")) or combo.state or label_st
    zips = [zip_of(v) for v in vals.get("zip", [])] + [combo.zip] + re.findall(r"(?<!\d)\d{5}(?!\d)", box)
    code, market = resolve_market(ctx, label=label, city=city, state=state, zips=zips, allow_hint=True)
    if code:
        return None, code, denied
    row = {
        "Market": f"{market_display(str(market['key']))}, {str(market.get('state') or state).upper()}",
        "Contact_or_Company": name,
        "Role": first_text(vals, "role") or first_text(vals, "type"),
        "Target_ZIPs_or_Box": box,
        "Verified_Email": " / ".join(emails[:3]),
        "Phone": phone,
        "Website_or_Evidence": urls[0] if urls else "",
    }
    return {k: canonical(v, 200 if k == "Target_ZIPs_or_Box" else CELL_CAP) for k, v in row.items()}, None, denied


ROW_ID = "_id"                          # a canonical row's own key: never rendered into the pack, only remembered (hashed) between passes


def row_id(kind: str, key: str) -> str:
    """"L" / "B" + a short hash of the row's in-file key (street + ZIP, or the buyer's e-mail / phone / name): the inbox ledger remembers
    which rows a pass already took without holding a street, a name, an e-mail or a phone."""
    return kind + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


@dataclass
class Normalized:
    listings: list[dict[str, str]] = field(default_factory=list)
    buyers: list[dict[str, str]] = field(default_factory=list)
    counts: Counter = field(default_factory=Counter)
    tables: int = 0
    rows: int = 0

    def all_rows(self) -> list[dict[str, str]]:
        return [*self.listings, *self.buyers]


def read_tables(text: str, suffix: str) -> list[list[dict[str, str]]]:
    if suffix == ".csv":
        table = csv_table(text)
        return [table] if table else []
    return markdown_tables(text)


def normalize(text: str, suffix: str, ctx: Context) -> Normalized:
    """A file's text -> canonical listing and buyer rows (deduplicated within the file) with counts. Raises InboxError for a file that can't
    be imported at all (no table, too many rows, no listing or buyer table)."""
    tables = read_tables(text, suffix)
    out = Normalized(tables=len(tables), rows=sum(len(t) for t in tables))
    if not tables:
        raise InboxError("no_tables")
    if out.rows > MAX_ROWS:
        raise InboxError("too_many_rows")
    seen_listings: set[str] = set()
    seen_buyers: set[str] = set()
    classified = 0
    for table in tables:
        if not table:
            continue
        fields = {col: field_of(col) for col in dict.fromkeys(k for r in table for k in r)}     # every column, even past a short first row
        kind = classify(fields.values(), buyer_file=ctx.buyer_file)
        out.counts[f"tables_{kind}"] += 1
        out.counts[f"rows_{kind}"] += len(table)
        if kind not in ("listings", "buyers"):
            continue
        classified += 1
        agents = True
        if kind == "listings":
            fields = {c: ("ptype" if f == "type" else f) for c, f in fields.items()}
            agents = agent_columns(fields)
        else:
            fields = {c: ("role" if f == "type" else f) for c, f in fields.items()}
        contact_cols = [c for c, f in fields.items() if f in ("email", "phone", "contact", "contact_name")]
        for raw in table:
            if kind == "listings":
                if not agents and any(emails_of(raw.get(c)) or phone_of(raw.get(c)) for c in contact_cols):
                    out.counts["contact_not_agent"] += 1          # whose contact it is the table never says: left out
                row, drop, denied = listing_row(raw, fields, ctx, agent_contacts=agents)
            else:
                row, drop, denied = buyer_row(raw, fields, ctx)
            if denied:
                out.counts["contact_from_denied_source"] += 1
            if row is None:
                out.counts[f"dropped_{drop}"] += 1
                continue
            if kind == "listings":
                key = f"{street_key(row['Address'])}|{row['ZIP'] or row['Market'].lower()}"
                if key in seen_listings:
                    out.counts["dropped_duplicate_row"] += 1
                    continue
                seen_listings.add(key)
                if not row["ZIP"]:
                    out.counts["listings_without_zip"] += 1     # the importer needs a ZIP to place a house: it counts these unreadable_row
                out.listings.append({**row, ROW_ID: row_id("L", key)})
            else:
                emails = emails_of(row["Verified_Email"])
                key = emails[0] if emails else re.sub(r"\D", "", row["Phone"]) or row["Contact_or_Company"].lower()
                if key in seen_buyers:
                    out.counts["dropped_duplicate_row"] += 1
                    continue
                seen_buyers.add(key)
                out.buyers.append({**row, ROW_ID: row_id("B", key)})
    if not classified:
        raise InboxError("no_listing_or_buyer_table")
    out.counts["listings_kept"] = len(out.listings)
    out.counts["buyers_kept"] = len(out.buyers)
    return out


def street_key(street: str) -> str:
    """"123 N Oak St" -> "123 oak": the house number and the first street word (no direction), the way the importer keys a listing."""
    toks = re.sub(r"[^a-z0-9 ]+", " ", street.lower()).split()
    words = [t for t in toks[1:] if t not in DIRECTION_WORDS and not t.isdigit()]
    return f"{toks[0]} {words[0]}" if toks and words else (toks[0] if toks else "")


def render_pack(listings: list[dict[str, str]], buyers: list[dict[str, str]]) -> str:
    """The canonical pack as markdown: one listing table and one buyer table in the dec2 packs' columns (what the importer parses)."""
    parts = []
    for columns, rows in ((LISTING_COLUMNS, listings), (BUYER_COLUMNS, buyers)):
        if not rows:
            continue
        lines = ["| " + " | ".join(columns) + " |", "| " + " | ".join("---" for _ in columns) + " |"]
        lines += ["| " + " | ".join(canonical(r.get(c, "")) for c in columns) + " |" for r in rows]
        parts.append("\n".join(lines))
    return "\n\n".join(parts) + "\n"


# -- the modules this one leans on, imported only when a cycle needs them -----------------------------------------------------------------
def _scripts_module(name: str) -> Any:
    from core.script_loader import load                         # thread-safe (v5.6)
    scripts = str(ROOT / "scripts")
    if scripts not in sys.path:                                 # as before: these modules import their siblings later, by name
        sys.path.insert(0, scripts)
    return load(name)


def _vdp() -> Any:
    return _scripts_module("verify_dec2_pack")


def importer() -> Any:
    """scripts/import_research_pack.py (the same module object its CLI, scripts/enrich_buyers.py and the tests use)."""
    return _scripts_module("import_research_pack")


def denied_hosts() -> frozenset[str] | None:
    """engine.contact_enrichment's PEOPLE_SEARCH | DATA_BROKERS; None when they can't be read (rows that cite a source then lose contacts)."""
    try:
        ce = importlib.import_module("engine.contact_enrichment")
        people, brokers = getattr(ce, "PEOPLE_SEARCH", None), getattr(ce, "DATA_BROKERS", None)
    except Exception:                                           # noqa: BLE001 - unreadable: fail closed
        return None
    if not isinstance(people, (set, frozenset)) or not isinstance(brokers, (set, frozenset)):
        return None
    return frozenset(str(h).lower() for h in people | brokers)


def blocked_states() -> frozenset[str]:
    """Every state the send gate blocks (config/state_profiles.yaml) plus quant_pricing.NEVER_SOURCED_STATES and ALWAYS_BLOCKED. NotReady
    when the gate's rules can't be read: no row is judged on a guess."""
    sg = importlib.import_module("engine.send_state_gate")
    rules = sg.load_rules()
    if not getattr(rules, "readable", False):
        raise NotReady("state_rules_unreadable")
    out = set(rules.blocked) | ALWAYS_BLOCKED
    try:
        out |= set(importlib.import_module("engine.quant_pricing").NEVER_SOURCED_STATES)
    except Exception:                                           # noqa: BLE001 - the built-in minimum still stands
        pass
    return frozenset(str(s).upper() for s in out)


def seller_screen() -> Callable[..., Any]:
    """engine.offer_math.pilot_block_reason, the pilot's own seller screen. NotReady when it can't be loaded: no row is judged without it."""
    try:
        fn = getattr(importlib.import_module("engine.offer_math"), "pilot_block_reason", None)
    except Exception as exc:                                    # noqa: BLE001 - can't screen: every file waits
        raise NotReady("seller_screen_unavailable") from exc
    if not callable(fn):
        raise NotReady("seller_screen_unavailable")
    return fn


def make_context(now: datetime, *, name: str = "", irp: Any = None) -> Context:
    """The judges for one file. NotReady when the pilot policy names no market, the state rules can't be read or the seller screen can't
    be loaded."""
    qp = importlib.import_module("engine.quant_pricing")
    policy = qp.pilot_policy()
    markets = policy.get("markets") if isinstance(policy, dict) else None
    if not isinstance(markets, dict) or not markets:
        raise NotReady("policy_unavailable")
    ctx = Context(policy=policy, blocked=blocked_states(), market_for=qp.pilot_market_for,
                  excluded=getattr(irp, "excluded_area", None) if irp is not None else None, seller_block=seller_screen(),
                  denied_hosts=denied_hosts(), now=now)
    ctx.hint = hint_market(name, ctx.market_keys()) if name else ""
    ctx.buyer_file = bool(name and _BUYER_FILE.search(Path(name).stem))
    return ctx


# -- one cycle ------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Candidate:
    path: Path
    size: int
    mtime: float


def scan(folder: Path, now: datetime, counts: Counter, *, only: Path | None = None) -> list[Candidate]:
    """The inbox's .md / .csv files that are ready (oldest first). Other entries are counted and left alone."""
    out: list[Candidate] = []
    try:
        entries = [only] if only is not None else sorted(folder.iterdir(), key=lambda p: p.name)
    except FileNotFoundError:
        return []
    for p in entries:
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue
        if (p.is_dir() and not p.is_symlink()) or p.name == ".gitignore":
            continue                                            # processed/, failed/, any folder the operator made, our own .gitignore
        if p.name.startswith((".", "~$")):
            counts["skipped_hidden"] += 1                        # .DS_Store, editor swap files, macOS "._" forks, Office lock files
            continue
        counts["files_seen"] += 1
        if p.is_symlink() or not p.is_file():
            counts["skipped_not_regular"] += 1                   # a link is never followed
            continue
        if p.suffix.lower() not in SUFFIXES:
            counts["skipped_other_type"] += 1
            continue
        if only is None and as_et(now).timestamp() - st.st_mtime < SETTLE_SECONDS:
            counts["skipped_recent"] += 1                        # may still be being written
            continue
        out.append(Candidate(p, st.st_size, st.st_mtime))
    return sorted(out, key=lambda c: (c.mtime, c.path.name))


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):                   # a UTF-16 export (Excel's "Unicode text")
        try:
            data = data.decode("utf-16").encode("utf-8")
        except UnicodeDecodeError as exc:
            raise InboxError("not_text") from exc
    if b"\x00" in data:
        raise InboxError("not_text")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def unique_dest(folder: Path, name: str, sha: str) -> Path:
    """A name in `folder` that neither an archived file nor an earlier reason file uses (nothing there is ever overwritten)."""
    def free(dest: Path) -> bool:
        return not dest.exists() and not (folder / f"{dest.name}.reason.txt").exists()

    dest = folder / name
    if free(dest):
        return dest
    stem, suffix = Path(name).stem, Path(name).suffix
    for n in range(0, 1000):
        dest = folder / (f"{stem}-{sha[:8]}{suffix}" if n == 0 else f"{stem}-{sha[:8]}-{n}{suffix}")
        if free(dest):
            return dest
    raise FileExistsError("no free archive name")


def archive(inbox: Path, path: Path, where: str, day: str, sha: str, reason: str | None = None) -> str:
    """Move `path` to <inbox>/<where>/<day>/ (os.replace: never a copy and a delete), 0600, with <name>.reason.txt beside it when a reason is
    given. Returns the archived path relative to the inbox."""
    folder = private_dir(inbox / where / day)
    dest = unique_dest(folder, path.name, sha)
    os.replace(path, dest)
    os.chmod(dest, 0o600)
    if reason:
        write_private(folder / f"{dest.name}.reason.txt", reason + "\n")
    return str(dest.relative_to(inbox))


def time_left(deadline: float) -> float:
    return deadline - time.monotonic()


@dataclass(frozen=True)
class Allowance:
    """What one import pass may spend: new addresses for the e-mail verifier, listing lookups, contact-waterfall tries."""
    verifies: int
    lookups: int
    tries: int


def allowances(remaining: float, *, verify_left: int, tries_left: int) -> Allowance:
    """One pass's allowance from the time left in the box (VERIFY_SHARE / LOOKUP_SHARE / WATERFALL_SHARE of it) and what is left of the
    cycle's verifier and waterfall budgets. At least one lookup, so a pass always moves."""
    remaining = max(0.0, float(remaining))
    return Allowance(verifies=max(0, min(int(verify_left), int(remaining * VERIFY_SHARE // VERIFY_SECONDS))),
                     lookups=max(1, min(LOOKUP_CAP, int(remaining * LOOKUP_SHARE // LOOKUP_SECONDS))),
                     tries=max(0, min(int(tries_left), int(remaining * WATERFALL_SHARE // WATERFALL_SECONDS))))


def resumable(summary: dict[str, Any]) -> bool:
    """Did the import leave rows a later pass may settle: RESUME_CODES among its needs-verification / blocked codes, rows the contact
    waterfall skipped only because the pass's tries ran out, or a write the importer could not make (UNMARKED_WRITE_ERRORS: the deal or
    partner queue, the SMS queue or the quarantine was busy past its lock wait, so those rows were left unmarked for the next run)?"""
    codes = set((summary.get("needs_verification") or {}).keys()) | set((summary.get("blocked") or {}).keys())
    errors = summary.get("errors") if isinstance(summary.get("errors"), dict) else {}
    unwritten = any(str(k).startswith(UNMARKED_WRITE_ERRORS) and v for k, v in errors.items())
    return bool(codes & RESUME_CODES) or bool((summary.get("contact_waterfall") or {}).get("skipped:budget")) or unwritten


def waterfall_tries(summary: dict[str, Any]) -> int:
    """The contact-waterfall calls an import made (live or from the cache): what it used of the cycle's tries."""
    wf = summary.get("contact_waterfall") or {}
    return sum(int(wf.get(k) or 0) for k in ("tried", "tried_cache_only") if isinstance(wf.get(k), int) and not isinstance(wf.get(k), bool))


_FUNNEL_TOTALS = (("needs_verification", "needs_verification_total"), ("blocked", "blocked_total"), ("already_contacted", "already_contacted_total"))


def add_funnel(totals: Counter, codes: dict[str, Counter], s: dict[str, Any]) -> None:
    """The importer's funnel summed into this cycle's counts (counts and codes only, as the importer reports them)."""
    totals["imports"] += 1
    for track in ("deals", "partners"):
        totals[f"appended_{track}"] += int((s.get("appended") or {}).get(track) or 0)
        totals[f"eligible_{track}"] += int((s.get("eligible_now") or {}).get(track) or 0)
    sms = s.get("sms_only") or {}
    totals["sms_only"] += int(sms.get("total") or 0)
    totals["sms_only_listings"] += int(sms.get("listings") or 0)
    totals["sms_only_buyers"] += int(sms.get("buyers") or 0)
    totals["quarantined"] += int(s.get("quarantined") or 0)
    totals["signed_deals_only_excluded"] += int(s.get("signed_deals_only_excluded") or 0)
    totals["stop_list_added"] += int(s.get("stop_list_added") or 0)
    for key, total in _FUNNEL_TOTALS:
        got = s.get(key) or {}
        totals[key] += int(s.get(total) or sum(int(v or 0) for v in got.values()))
        codes.setdefault(key, Counter()).update({str(k): int(v or 0) for k, v in got.items()})
    for key in ("registry", "contact_waterfall", "work", "errors", "rows"):
        got = s.get(key) or {}
        bucket = codes.setdefault(key, Counter())
        for k, v in got.items():
            if k == "rows" and key == "registry":
                totals["registry_rows"] = int(v or 0)           # a snapshot of the registry, not a count to add
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                bucket[str(k)] += int(v)
    if isinstance(s.get("verified_buyers_loaded"), int):
        totals["verified_buyers_loaded"] = s["verified_buyers_loaded"]


_DROP = object()                        # Cycle.record(): remove this key from the file's ledger record
_LOCK_BUSY = "another research-pack import is running"      # import_research_pack.run_lock's TimeoutError: another run holds the lock


def lock_busy(exc: BaseException) -> bool:
    """Is this the importer's run lock saying another run holds it (not a network timeout inside the import)?"""
    return isinstance(exc, TimeoutError) and _LOCK_BUSY in str(exc)


def row_emails(row: dict[str, str]) -> list[str]:
    """The addresses the importer sends to the e-mail verifier for one canonical row (verify_dec2_pack.emails_in, as the importer reads them)."""
    cell = row.get("Agent_Verified_Email") if "Agent_Verified_Email" in row else row.get("Verified_Email")
    return list(dict.fromkeys(_vdp().emails_in(str(cell or ""))))


def file_counts(summary: dict[str, Any] | None) -> dict[str, int]:
    """One import's outcome for the inbox ledger: counts only."""
    if not summary:
        return {}
    return {"appended_deals": int((summary.get("appended") or {}).get("deals") or 0),
            "appended_partners": int((summary.get("appended") or {}).get("partners") or 0),
            "sms_only": int((summary.get("sms_only") or {}).get("total") or 0),
            "needs_verification": int(summary.get("needs_verification_total") or 0),
            "blocked": int(summary.get("blocked_total") or 0)}


def add_file_counts(prior: Any, summary: dict[str, Any] | None) -> dict[str, int]:
    """A file's counts over every pass so far."""
    out: Counter = Counter({str(k): int(v) for k, v in (prior or {}).items() if isinstance(v, int) and not isinstance(v, bool)}
                           if isinstance(prior, dict) else {})
    out.update(file_counts(summary))
    return dict(out)


SUMMARY_HEAD = ("files_seen", "processed", "partial", "failed", "duplicate", "busy", "importer_busy", "rows_listings", "rows_buyers",
                "appended_deals", "appended_partners", "sms_only", "needs_verification", "blocked", "quarantined", "resumed", "rows_waiting",
                "skipped_recent", "skipped_other_type")


class Cycle:
    """One process_inbox call: the counts, the ledger, the time box, and the cycle's two spending budgets (new addresses for the e-mail
    verifier, contact-waterfall tries), shared by every file and resume in it."""

    def __init__(self, now: datetime, *, dry: bool, live: bool, budget_seconds: float, enrich_contacts: int) -> None:
        self.now = as_et(now)
        self.dry = dry
        self.live = live
        self.deadline = time.monotonic() + max(0.0, float(budget_seconds))
        self.tries_left = max(0, int(enrich_contacts))          # contact-waterfall tries the whole cycle may make
        self.verify_left = VERIFY_CAP                           # new addresses the whole cycle may send to the verifier
        self.inbox = inbox_dir()
        self.day = self.now.strftime("%Y-%m-%d")
        self.counts: Counter = Counter()
        self.codes: dict[str, Counter] = {}
        self.ledger: InboxLedger | None = None
        self.irp: Any = None
        self.seen: set[str] = set()                             # file hashes met in this cycle (a second copy is a duplicate)
        self.stop = False
        self.error = ""                                         # the class name of the exception that ended the cycle, if one did
        self._cache: Any = None                                 # import_research_pack.cache_verifier(): the verifier's cache, read-only
        self._cached: dict[str, bool] = {}

    # -- the ledger -------------------------------------------------------------------------------------------------------------------------
    def save(self) -> None:
        if self.ledger is not None and not self.dry:
            self.ledger.save(self.now)

    def record(self, sha: str, **changes: Any) -> dict[str, Any]:
        rec = dict(self.ledger.get(sha) or {}) if self.ledger is not None else {}
        for k, v in changes.items():
            if v is _DROP:
                rec.pop(k, None)
            else:
                rec[k] = v
        if self.ledger is not None and not self.dry:
            self.ledger.put(sha, rec)
        return rec

    # -- what a pass may spend --------------------------------------------------------------------------------------------------------------
    def cached_verdict(self, email: str) -> str | None:
        """The verdict the verifier's 30-day cache holds for the address (the importer's check of it then costs nothing), or None when it
        holds none or can't be read (the address then counts as new)."""
        if email not in self._cached:
            if self._cache is None:
                fn = getattr(self.irp, "cache_verifier", None)
                try:
                    self._cache = fn() if callable(fn) else False
                except Exception:                               # noqa: BLE001 - no cache reader: every address counts as new
                    self._cache = False
            try:
                got = self._cache(email) if self._cache else None
                self._cached[email] = str(got.get("verdict") or "") if isinstance(got, dict) and got.get("cached") is True else None
            except Exception:                                   # noqa: BLE001
                self._cached[email] = None
        return self._cached[email]

    def allowance(self) -> Allowance:
        return allowances(time_left(self.deadline), verify_left=self.verify_left, tries_left=self.tries_left)

    def select(self, rows: list[dict[str, str]], allow: Allowance) -> tuple[list[dict[str, str]], list[dict[str, str]], int]:
        """(this pass's rows, the rows left for a later pass, how many new addresses the pass sends to the verifier). Rows go in file order,
        at most ROWS_PER_PASS of them. A row waits when its new addresses would take the pass past allow.verifies (a row with no address,
        or only cached ones, never does), or when it is a listing that may need a live lookup (an address not yet checked, or one the cache
        holds SAFE) and the pass already has as many as its lookups can serve (allow.lookups, less the contact waterfall's tries, which look
        houses up too): a row the lookups can't reach would only come back as lookup_budget. A dry run takes every row: the importer's dry
        run reads the verifier's cache only and spends nothing."""
        if self.dry:
            return list(rows), [], 0
        ev_safe = str(getattr(getattr(self.irp, "ev", None), "SAFE", "SAFE_TO_EMAIL"))
        lookup_room = max(1, allow.lookups - allow.tries)
        chunk: list[dict[str, str]] = []
        rest: list[dict[str, str]] = []
        fresh: set[str] = set()
        lookups = 0
        for row in rows:
            addresses = row_emails(row)
            verdicts = {e: self.cached_verdict(e) for e in addresses}
            new = {e for e, v in verdicts.items() if v is None and e not in fresh}
            needs_lookup = row[ROW_ID].startswith("L") and any(v is None or v == ev_safe for v in verdicts.values())
            if (len(chunk) >= ROWS_PER_PASS or (new and len(fresh) + len(new) > allow.verifies)
                    or (needs_lookup and lookups >= lookup_room)):
                rest.append(row)
                continue
            fresh |= new
            lookups += needs_lookup
            chunk.append(row)
        return chunk, rest, len(fresh)

    # -- one file ---------------------------------------------------------------------------------------------------------------------------
    def fail(self, cand: Candidate, sha: str, code: str) -> None:
        """failed/<day>/ with the reason code (a dry run only counts it)."""
        self.counts["failed"] += 1
        self.counts[f"failed_{code.split(':')[0]}"] += 1
        if self.dry:
            return
        rel = archive(self.inbox, cand.path, "failed", self.day, sha, code)
        rec = self.ledger.get(sha) if self.ledger is not None else None
        self.record(sha, status="failed", reason=code, archive=rel, done_at=iso(self.now), kind=cand.path.suffix.lower().lstrip("."),
                    bytes=cand.size, attempts=int((rec or {}).get("attempts") or 0), first_seen=(rec or {}).get("first_seen") or iso(self.now),
                    offered=_DROP)
        self.save()

    def duplicate(self, cand: Candidate, sha: str, original: dict[str, Any] | None) -> None:
        self.counts["duplicate"] += 1
        if self.dry:
            return
        where = "failed" if (original or {}).get("status") == "failed" else "processed"
        archive(self.inbox, cand.path, where, self.day, sha, "duplicate")
        if original is not None:
            self.record(sha, duplicates=int(original.get("duplicates") or 0) + 1)
            self.save()

    def handle(self, cand: Candidate) -> None:
        too_large = cand.size > MAX_BYTES                       # hashed (streamed), never read into memory or parsed
        data = None if too_large else cand.path.read_bytes()
        sha = file_sha(cand.path) if data is None else hashlib.sha256(data).hexdigest()
        rec = self.ledger.get(sha) if self.ledger is not None else None
        if rec and rec.get("status") == "failed" and sha not in self.seen and str(rec.get("reason") or "").split(":")[0] not in CONTENT_FAILURES:
            # The import (not the file) failed and the operator dropped the same file back in: one more round of tries. A file that failed
            # for what it holds (too large, no table ...) would only fail the same way: that one stays a duplicate.
            rec = self.record(sha, status="pending", attempts=0, last_error=None, retried_at=iso(self.now))
            self.counts["retried_failed"] += 1
        if sha in self.seen or (rec and rec.get("status") in ("processed", "failed")):
            self.duplicate(cand, sha, rec)
            return
        self.seen.add(sha)
        if data is None:
            self.fail(cand, sha, "too_large")
            return
        attempts = int((rec or {}).get("attempts") or 0)
        if attempts >= MAX_ATTEMPTS:
            self.fail(cand, sha, str((rec or {}).get("last_error") or "max_attempts"))
            return
        base = {"status": "pending", "kind": cand.path.suffix.lower().lstrip("."), "bytes": cand.size,
                "first_seen": (rec or {}).get("first_seen") or iso(self.now)}
        try:
            norm = normalize(decode(data), cand.path.suffix.lower(), make_context(self.now, name=cand.path.name, irp=self.irp))
        except InboxError as exc:
            self.fail(cand, sha, exc.code)
            return
        except NotReady:
            raise                                               # the rules can't be read: every file waits, none spends a try
        except Exception as exc:                                # noqa: BLE001 - a shape the reader can't handle: one of the file's tries
            # Counted as a try (never the whole cycle's end): the file is oldest-first in every scan, so an error that escaped here would
            # stop every later file behind it, cycle after cycle. MAX_ATTEMPTS of them move it to failed/ with the error's class name.
            code = f"normalize_error:{type(exc).__name__}"
            self.counts["normalize_errors"] += 1
            self.record(sha, **base, attempts=attempts + 1, last_attempt=iso(self.now), last_error=code)
            self.save()
            if attempts + 1 >= MAX_ATTEMPTS:
                self.fail(cand, sha, code)
            else:
                self.counts["retry_later"] += 1
            return
        self.add_counts(norm.counts)
        self.counts["rows_table"] += norm.rows
        offered = set((rec or {}).get("offered") or [])
        todo = [r for r in norm.all_rows() if r[ROW_ID] not in offered]
        if not todo:
            # Nothing to import (every row was dropped), or every row already went through a pass (the process stopped between the last
            # pass and the move): the file is done.
            self.finish(cand, sha, base, rec, nothing=not offered)
            return
        allow = self.allowance()
        chunk, rest, fresh = self.select(todo, allow)
        if not chunk:
            self.counts["skipped_verify_budget"] += 1           # every row left needs new addresses checked: the next cycle's budget
            self.counts["rows_waiting"] += len(rest)
            return
        self.record(sha, **base, attempts=attempts + 1, last_attempt=iso(self.now))
        self.save()                                             # the try is on record before it starts: a crash still counts
        try:
            summary = self.run_import(chunk, allow, fresh)
        except Unavailable:
            self.record(sha, attempts=attempts)                 # the refill's module is missing: not this file's fault, not a try
            self.save()
            self.counts["importer_unavailable"] += 1
            self.counts["busy"] += 1
            self.stop = True
            return
        except Exception as exc:                                # noqa: BLE001 - this file's import failed: tried again next cycle
            if lock_busy(exc) or isinstance(exc, getattr(self.irp, "RegistryError", ())):
                # Another run holds the importer's lock, or the buyer registry / the importer's ledger can't be read: not this file's fault,
                # so not one of its tries; nothing more runs this cycle.
                self.record(sha, attempts=attempts)
                self.save()
                self.counts["importer_busy" if lock_busy(exc) else "registry_unreadable"] += 1
                self.counts["busy"] += 1
                self.stop = True
                return
            code = f"import_error:{type(exc).__name__}"
            self.counts["import_errors"] += 1
            self.record(sha, last_error=code)
            self.save()
            if attempts + 1 >= MAX_ATTEMPTS:
                self.fail(cand, sha, code)
            else:
                self.counts["retry_later"] += 1
            return
        passes = int((rec or {}).get("passes") or 0) + 1
        carried = bool((rec or {}).get("resumable")) or resumable(summary)
        counts = add_file_counts((rec or {}).get("counts"), summary)
        if rest:
            # Rows wait for the next pass: the file stays in the inbox (the importer hasn't finished it), the rows this pass took are
            # remembered by their hashed keys, and a pass that went through is not a failed try.
            self.counts["partial"] += 1
            self.counts["rows_waiting"] += len(rest)
            self.record(sha, **base, attempts=attempts, passes=passes, offered=sorted(offered | {r[ROW_ID] for r in chunk}), resumable=carried,
                        counts=counts, last_pass=iso(self.now))
            self.save()
            return
        self.finish(cand, sha, base, {**(rec or {}), "attempts": attempts, "passes": passes, "resumable": carried, "counts": counts})

    def finish(self, cand: Candidate, sha: str, base: dict[str, Any], rec: dict[str, Any] | None, *, nothing: bool = False) -> None:
        """The importer finished the file (every row went through a pass), or there was nothing to import: processed/<day>/, the ledger
        told, a resume round booked when a pass left rows a later pass may settle."""
        self.counts["processed"] += 1
        if nothing:
            self.counts["processed_no_rows"] += 1
        if self.dry:
            return
        prior = rec or {}
        rel = archive(self.inbox, cand.path, "processed", self.day, sha)
        out = {**base, "status": "processed", "attempts": int(prior.get("attempts") or 0), "passes": int(prior.get("passes") or 0),
               "archive": rel, "done_at": iso(self.now), "counts": prior.get("counts") or {}, "offered": _DROP, "resumable": _DROP,
               "reason": _DROP}
        if prior.get("resumable"):
            out["resume"] = {"left": RESUME_TRIES, "next_at": iso(self.now + RESUME_GAP), "offered": [], "resumable": False}
        self.record(sha, **out)
        self.save()

    def add_counts(self, counts: Counter) -> None:
        for k, v in counts.items():
            self.counts[k] += v

    def run_import(self, rows: list[dict[str, str]], allow: Allowance, fresh: int) -> dict[str, Any]:
        """The pass's rows as the importer's canonical pack in a private temporary folder (0700 / 0600), imported, the folder removed (it
        holds contacts). The pass's new addresses are claimed against the day's verifier budget before the import starts; the waterfall
        tries it made come off the cycle's tries whatever its outcome (all of the pass's allowance when it failed)."""
        listings = [r for r in rows if r[ROW_ID].startswith("L")]
        buyers = [r for r in rows if r[ROW_ID].startswith("B")]
        if fresh and not self.dry:
            # The pass's new addresses are claimed (and saved) before the importer can ask the verifier about any of them, so a crash
            # mid-import never hands the same budget out twice.
            self.verify_left = max(0, self.verify_left - fresh)
            if self.ledger is not None:
                self.ledger.claim_verifies(self.day, fresh)
                self.save()
        folder = Path(tempfile.mkdtemp(prefix="research_inbox_"))
        os.chmod(folder, 0o700)
        summary: Any = None
        try:
            pack = folder / f"{INTAKE}.md"
            write_private(pack, render_pack(listings, buyers))
            wanted = {"packs": [pack], "dry": self.dry, "live_check": self.live, "enrich_contacts": allow.tries, "max_lookups": allow.lookups,
                      "now": self.now, "intake": INTAKE}
            have = {f.name for f in dataclasses.fields(self.irp.Options)}
            summary = self.irp.run_import(self.irp.Options(**{k: v for k, v in wanted.items() if k in have}))
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            self.tries_left = max(0, self.tries_left - (waterfall_tries(summary) if isinstance(summary, dict) else allow.tries))
        if not isinstance(summary, dict):
            raise TypeError("the importer returned no summary")
        if (summary.get("errors") or {}).get("free_lead_sourcing_unavailable"):
            raise Unavailable("free_lead_sourcing_unavailable")
        add_funnel(self.counts, self.codes, summary)
        return summary

    # -- resumes ----------------------------------------------------------------------------------------------------------------------------
    def resumes_due(self) -> list[tuple[str, dict[str, Any]]]:
        if self.ledger is None or self.dry:
            return []
        due = []
        for sha, rec in self.ledger.files.items():
            r = rec.get("resume") if isinstance(rec.get("resume"), dict) else None
            when = parse_iso((r or {}).get("next_at"))
            if rec.get("status") == "processed" and r and int(r.get("left") or 0) > 0 and when is not None and when <= self.now:
                due.append((sha, rec))
        return sorted(due, key=lambda x: str(x[1]["resume"]["next_at"]))[:RESUME_PER_CYCLE]

    def resume(self, sha: str, rec: dict[str, Any]) -> None:
        """One pass of a resume round over an archived file whose import left rows to settle. A round walks every row in passes like the
        first one (the importer skips every row an earlier pass finished, so a resume repeats nothing); RESUME_TRIES rounds at most,
        RESUME_GAP apart."""
        path = self.inbox / str(rec.get("archive") or "")
        r = dict(rec["resume"])
        left = int(r.get("left") or 0)
        try:
            data = path.read_bytes() if rec.get("archive") else None
        except OSError:
            data = None
        if data is None or hashlib.sha256(data).hexdigest() != sha:
            self.record(sha, resume=None)
            self.counts["resume_archive_missing"] += 1
            self.save()
            return
        try:
            norm = normalize(decode(data), path.suffix.lower(), make_context(self.now, name=path.name, irp=self.irp))
        except InboxError:
            norm = None
        except NotReady:
            raise
        except Exception as exc:                                # noqa: BLE001 - this round is spent; the cycle goes on to the next resume
            self.counts["resume_errors"] += 1
            self.codes.setdefault("errors", Counter())[f"resume:normalize:{type(exc).__name__}"] += 1
            nxt = {"left": left - 1, "next_at": iso(self.now + RESUME_GAP), "offered": [], "resumable": False} if left - 1 > 0 else None
            self.record(sha, resume=nxt, last_resume=iso(self.now))
            self.save()
            return
        offered = set(r.get("offered") or [])
        todo = [row for row in (norm.all_rows() if norm is not None else []) if row[ROW_ID] not in offered]
        if not todo:
            self.record(sha, resume=None)                       # nothing in it the rules take now: no more passes
            self.counts["resume_nothing_left"] += 1
            self.save()
            return
        allow = self.allowance()
        chunk, rest, fresh = self.select(todo, allow)
        if not chunk:
            self.counts["skipped_verify_budget"] += 1
            return
        try:
            summary: dict[str, Any] | None = self.run_import(chunk, allow, fresh)
        except Unavailable:
            self.counts["busy"] += 1                            # nothing ran: the pass is not spent
            self.stop = True
            return
        except Exception as exc:                                # noqa: BLE001 - counted; the round moves on and the next one tries again
            if lock_busy(exc) or isinstance(exc, getattr(self.irp, "RegistryError", ())):
                self.counts["importer_busy" if lock_busy(exc) else "registry_unreadable"] += 1
                self.counts["busy"] += 1
                self.stop = True
                return
            self.counts["resume_errors"] += 1
            self.codes.setdefault("errors", Counter())[f"resume:{type(exc).__name__}"] += 1
            summary = None
        self.counts["resumed"] += 1
        more = bool(r.get("resumable")) or summary is None or resumable(summary)
        offered |= {row[ROW_ID] for row in chunk}
        if rest:
            nxt: dict[str, Any] | None = {"left": left, "next_at": iso(self.now), "offered": sorted(offered), "resumable": more}
            self.counts["resume_partial"] += 1
            self.counts["rows_waiting"] += len(rest)
        elif left - 1 > 0 and more:
            nxt = {"left": left - 1, "next_at": iso(self.now + RESUME_GAP), "offered": [], "resumable": False}
        else:
            nxt = None
        self.record(sha, resume=nxt, last_resume=iso(self.now), **({"counts": add_file_counts(rec.get("counts"), summary)} if summary else {}))
        self.save()

    # -- the cycle --------------------------------------------------------------------------------------------------------------------------
    def run(self, only: Path | None) -> None:
        if only is not None and not self.dry and only.resolve().parent != self.inbox.resolve():
            self.counts["file_not_in_inbox"] += 1               # a live run only ever moves files out of the inbox itself
            return
        if not self.dry:
            private_dir(self.inbox)
            ensure_ignored(self.inbox)
        folder = only.parent if only is not None else self.inbox
        if not self.load_ledger():
            return
        look: Counter = Counter()                               # a first look, to know whether the lock is worth taking at all
        cands = scan(folder, self.now, look, only=only)
        due = self.resumes_due() if only is None else []
        if not cands and not due:
            self.add_counts(look)
            return
        self.irp = importer()
        with contextlib.ExitStack() as stack:
            try:
                stack.enter_context(self.irp.run_lock(dry=self.dry))     # non-blocking: another import holds it -> this cycle waits
            except TimeoutError:
                self.add_counts(look)
                self.counts["importer_busy"] += 1
                self.counts["busy"] += len(cands) + len(due)
                return
            # Under the lock, the ledger and the inbox are read again: a cycle that held the lock a moment ago may have archived files and
            # saved records since the first look, and none of that may be redone or overwritten from a stale copy.
            if not self.load_ledger():
                return
            if self.ledger is not None:                         # what is left of today's new-address budget, as the ledger says now
                self.verify_left = max(0, min(VERIFY_CAP, VERIFY_DAY_CAP - self.ledger.verify_used(self.day)))
            cands = scan(folder, self.now, self.counts, only=only)
            due = self.resumes_due() if only is None else []
            self.work(cands, due)

    def load_ledger(self) -> bool:
        """The inbox ledger, read now. False (counted) when it exists but can't be read: it is never overwritten from a bad read, and a
        live cycle then does nothing (every file waits). A dry run goes on without it."""
        try:
            self.ledger = InboxLedger(ledger_path())
        except LedgerError:
            self.ledger = None
            if self.counts["ledger_unreadable"] == 0:
                self.counts["ledger_unreadable"] += 1
            return self.dry
        return True

    def work(self, cands: list[Candidate], due: list[tuple[str, dict[str, Any]]]) -> None:
        for i, cand in enumerate(cands):
            if self.stop:
                self.counts["busy"] += len(cands) - i
                return
            if time_left(self.deadline) < MIN_FILE_SECONDS:
                self.counts["skipped_time_box"] += len(cands) - i
                return
            try:
                self.handle(cand)
            except NotReady as exc:
                self.counts[exc.code] += 1
                self.counts["skipped_not_ready"] += len(cands) - i
                return
            except FileNotFoundError:
                self.counts["vanished"] += 1                    # moved away while we looked (another reader, the operator)
            except OSError as exc:                              # a file we can't read, or an archive move the disk refused
                self.counts["file_errors"] += 1
                self.codes.setdefault("errors", Counter())[f"file:{type(exc).__name__}"] += 1
        for sha, rec in due:
            if self.stop or time_left(self.deadline) < MIN_FILE_SECONDS:
                return
            try:
                self.resume(sha, rec)
            except NotReady as exc:
                self.counts[exc.code] += 1
                return

    def summary(self) -> dict[str, Any]:
        """Counts and reason codes only. The headline counts come first (the refill hook's one line keeps the first ones it can read)."""
        out: dict[str, Any] = {"error": self.error} if self.error else {}
        for key in SUMMARY_HEAD:
            out[key] = int(self.counts.get(key, 0))
        out.update({"dry_run": self.dry, "live": self.live, "at": iso(self.now)})
        out.update({k: int(v) for k, v in sorted(self.counts.items()) if v and k not in out})
        for key, bucket in sorted(self.codes.items()):
            clean = {k: int(v) for k, v in sorted(bucket.items()) if v}
            if clean:
                out[f"{key}_codes"] = clean
        return out


def file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def process_inbox(now: datetime, *, dry: bool = False, live: bool = True, budget_seconds: float = 900, enrich_contacts: int = 10,
                  only: str | Path | None = None) -> dict[str, Any]:
    """One inbox cycle (contract C1). Returns counts and reason codes only; never raises (a failure is a code in "error")."""
    cyc = Cycle(now, dry=dry, live=live, budget_seconds=budget_seconds, enrich_contacts=enrich_contacts)
    try:
        cyc.run(Path(only) if only is not None else None)
    except NotReady as exc:
        cyc.counts[exc.code] += 1
    except Exception as exc:                                    # noqa: BLE001 - the hook must never crash on the inbox
        if lock_busy(exc):
            cyc.counts["importer_busy"] += 1                    # the importer's run lock is held by another run: next cycle
            cyc.counts["busy"] += 1
        else:
            cyc.error = type(exc).__name__                      # the class name only, never the message (it may quote a cell)
            cyc.counts["errors"] += 1
    finally:
        try:
            cyc.save()
        except Exception as exc:                                # noqa: BLE001
            cyc.error = cyc.error or f"ledger_save:{type(exc).__name__}"
            cyc.counts["errors"] += 1
    return cyc.summary()


# -- the command line -----------------------------------------------------------------------------------------------------------------------
def summary_lines(s: dict[str, Any]) -> list[str]:
    def codes(d: dict[str, int] | None) -> str:
        return ", ".join(f"{k} {v}" for k, v in sorted((d or {}).items(), key=lambda kv: (-kv[1], kv[0]))) or "none"

    dropped = {k[len("dropped_"):]: v for k, v in s.items() if k.startswith("dropped_") and isinstance(v, int)}
    skipped = {k[len("skipped_"):]: v for k, v in s.items() if k.startswith("skipped_") and isinstance(v, int) and v}
    mode = " (dry run: nothing written or moved)" if s.get("dry_run") else ""
    lines = [
        f"Research inbox {str(s.get('at', ''))[:16].replace('T', ' ')} ET{mode}: files seen {s.get('files_seen', 0)}, processed "
        f"{s.get('processed', 0)}, partial {s.get('partial', 0)}, failed {s.get('failed', 0)}, duplicate {s.get('duplicate', 0)}, busy "
        f"{s.get('busy', 0)}, resumed {s.get('resumed', 0)}",
        f"  skipped: {codes(skipped)}",
        f"  rows: listings {s.get('rows_listings', 0)} (kept {s.get('listings_kept', 0)}), buyers {s.get('rows_buyers', 0)} (kept "
        f"{s.get('buyers_kept', 0)}), waiting for a later pass {s.get('rows_waiting', 0)}; contacts blanked (denied source) "
        f"{s.get('contact_from_denied_source', 0)}",
        f"  dropped: {codes(dropped)}",
        f"  import: deals {s.get('appended_deals', 0)}, partners {s.get('appended_partners', 0)}, sms_only {s.get('sms_only', 0)}, quarantined "
        f"{s.get('quarantined', 0)}, needs_verification {s.get('needs_verification', 0)} ({codes(s.get('needs_verification_codes'))}), "
        f"blocked {s.get('blocked', 0)} ({codes(s.get('blocked_codes'))})",
    ]
    errors = {k: v for k, v in s.items() if k.endswith("_errors") and isinstance(v, int) and v}
    if s.get("error"):
        errors[str(s["error"])] = int(s.get("errors") or 1)
    if errors or s.get("errors_codes"):
        lines.append(f"  errors: {codes({**errors, **(s.get('errors_codes') or {})})}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import the research packs dropped in data/external_research_inbox/ (sends nothing)")
    ap.add_argument("--dry-run", action="store_true", help="parse, normalize and run the importer's dry run: nothing written, moved or spent")
    ap.add_argument("--json", action="store_true", help="print the counts as JSON")
    ap.add_argument("--file", metavar="PATH", help="only this file (it must be in the inbox unless --dry-run; no settle wait)")
    ap.add_argument("--budget", type=float, default=900.0, metavar="SECONDS", help="the time box (%(default)s)")
    ap.add_argument("--enrich-contacts", type=int, default=10, metavar="N", help="contact-waterfall tries this cycle at most (%(default)s)")
    ap.add_argument("--no-live", action="store_true", help="judge eligibility without the live Gmail Sent / DNS checks")
    args = ap.parse_args(argv)
    try:
        from core.config import load_dotenv
        load_dotenv()                                           # the verifier's and the waterfall's keys; the environment wins
    except Exception:                                           # noqa: BLE001 - no .env: the keys may already be in the environment
        pass
    only = Path(args.file).expanduser() if args.file else None
    if only is not None and not only.is_file():
        print("research_inbox: --file is not a readable file", file=sys.stderr)
        return 2
    s = process_inbox(datetime.now(ET), dry=args.dry_run, live=not args.no_live, budget_seconds=args.budget,
                      enrich_contacts=args.enrich_contacts, only=only)
    print(json.dumps(s, indent=1, sort_keys=True) if args.json else "\n".join(summary_lines(s)))
    return 1 if s.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
