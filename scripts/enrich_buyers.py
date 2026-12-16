#!/usr/bin/env python3
"""Fill the buyer registry's missing contacts and add new repeat cash buyers from public records. Sends nothing, ever.

  --registry   Rows of state/verified_buyers.json (engine/ceo_negotiator.load_buyers reads it) with no SAFE e-mail, or no phone: one
               contact search each through engine/contact_enrichment (find_agent_email for a listing agent, find_company_contact for a
               company; a private person who is neither is never searched). A row takes an address only from a SAFE_TO_EMAIL answer with
               provenance "found" from an allowed source (hunter / serper / tavily / jina / firecrawl), never one on the stop list (an
               address, its @domain, a stopped phone), one that bounced, a role or relay inbox, another registry row's address, or evidence
               from a people-search site, a real-estate portal or a social network. A missing phone is filled only from that same kind of
               answer. The address a fill replaces is kept (email_catch_all, or email_unverified), a field the operator typed in (the
               importer's "operator_fields") is never written, and every fill keeps its provenance (email_source, email_evidence_url,
               phone_source, enriched_at). The channel follows the contact (sms -> email).
  --discover   engine/buyer_sourcing.discover_repeat_buyers -> companies only (never a person, a family trust or an estate; never a bank,
               land bank, government, iBuyer or institutional owner: offer_math.pilot_block_reason) that the registry does not hold ->
               find_company_contact -> a new registry row (role "Repeat cash buyer (public record)", the buy box from the recorded ZIPs
               and price band, source "public_record:<source>", outreach_class STANDARD) only with a SAFE e-mail or a found phone.
  --partners   Buyers this script made e-mailable (email_source set, SAFE_TO_EMAIL) -> free_lead_sourcing.build_partner_item -> the
               sender's own refusal() with an offline context (free_lead_sourcing.check_items) -> appended UNHELD
               (free_lead_sourcing.append_items) only when refusal() is None or a time-of-day hold (the pre-send gate then runs the
               way the research-pack importer runs it). SIGNED_DEALS_ONLY buyers never.

A found address the verifier could not confirm (UNVERIFIED_FAIL_CLOSED, never a catch-all or an invalid one) gets one patient second
check (engine.email_verifier.verify(patient=True), in the verifier cache contact_enrichment uses) before it is set aside.

ZIP filter (--zips, Options.zips: a P1_BUYER_BLITZ round from engine/priority_directives.run_cycle, Options source "blitz"): every pass
keeps only buyers placed in one of those ZIPs. A registry row is placed by row_zips(): its "zips" list (a discovered row's recorded ZIPs)
and every 5-digit number standing alone in its "box" or "market" text ("43206 fixers", "ZIPs 45205, 45211; ..."). A discovered company
is placed by the ZIPs its recorded purchases carry: buyer_sourcing is asked with zips= (it then skips a source that records no property
ZIP, Hamilton's, instead of guessing one) and its rows are filtered here again, so a buyer_sourcing without that keyword is filtered all
the same. A row the filter leaves out is counted under "outside_zips" and is never searched, added or pitched; no ZIP filter (the default)
changes nothing. Options.seconds (the blitz's time box) stops new contact searches once that many seconds have passed ("time_box"); the
registry write and the partner pass still run for what was found.

Every lookup here is buyer marketing (what it finds feeds a cold partner note), and Tavily's terms bar its use for unsolicited marketing.
So, unless CONTACT_ENRICHMENT_TAVILY_COMPANIES=on (the switch contact_enrichment reads for company lookups), Tavily is kept out of every
lookup, a listing agent's row included (contact_enrichment asks Tavily about any agent by default: a listing inquiry answers the agent's
own listing), dry runs included (its cached answers are Tavily's too), and a contact Tavily found is never stored: nor anything from a
lookup that paid for a Tavily search anyway (its "spent" says so, whatever its source; the report counts the guard's failure under
errors <function>_tavily_used_despite_guard, and no verifier credit is spent on it). A contact_enrichment that gives no way to keep Tavily
out of an agent lookup is not asked about an agent at all. A contact stored from Tavily while the switch was on (its email_source /
phone_source says so) is read again by --partners: once the switch is off, that address gets no partner note and that phone stays off the
item.

Dry run by default: the enrichment and the discovery get dry=True (no paid call), the patient check reads the verifier's cache only, and
nothing is written. --apply writes the registry (under the research-pack importer's lock and the registry file's own lock, re-read inside
them, atomic, mode 600), this script's retry ledger (state/enrich_buyers_ledger.json: hashed keys and outcome codes; a search that cost
something is not repeated for RETRY_DAYS unless --force) and the partner queue. Every --apply run started from the command line (Options
source "cli") records "manual_apply_at" (UTC) in that ledger: free_lead_sourcing's weekly hook (source "hook", which never sets it) waits
for it. After the registry write, every buyer that got a SAFE e-mail has its rows in the SMS queue marked upgraded
(free_lead_sourcing.sms_queue_mark_upgraded by phone, e-mail and name), so nobody is texted and e-mailed. --limit N caps the contact
searches (registry first, then discovery) and the partner items of one run. Output: counts and reason codes only, never a name, an
e-mail or a phone.

    .venv/bin/python scripts/enrich_buyers.py [--registry] [--discover] [--partners] [--apply] [--limit N] [--json] [--force]
        [--markets KEY ...] [--zips ZIP ...] [--since-days N] [--min-purchases N] [--now ISO]
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import inspect
import json
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))

import import_research_pack as irp  # noqa: E402  (the registry's lock, reader, atomic writer, sticky fields; the partner-item sanitizer)
import national_autopilot as na  # noqa: E402  (the stop list, bounces, state rules, the queue files)
from core import text as ctext  # noqa: E402
from engine import cold_guard  # noqa: E402
from engine import email_verifier as ev  # noqa: E402

ET = na.ET
SOURCE = "enrich_buyers"
LEDGER_NAME = "enrich_buyers_ledger.json"
SOURCES = frozenset({"hunter", "serper", "tavily", "jina", "firecrawl"})     # contract A legacy credit-counted sources
ACCEPTABLE_SOURCES = SOURCES | frozenset({"gemini_grounded", "gemini_paid", "direct_httpx"})
# Tavily's terms bar its use for unsolicited marketing, and every lookup here is buyer marketing (what it finds feeds a cold partner note):
# Tavily is let in only by the operator's switch, the one contact_enrichment reads for company lookups (tavily_guard, provenance_problem).
TAVILY_SWITCH = "CONTACT_ENRICHMENT_TAVILY_COMPANIES"
TAVILY_OFF = "tavily_off_buyer_marketing"           # the reason code: kept out of a lookup, or a Tavily-found contact refused
_SWITCH_ON = frozenset({"1", "on", "true", "yes"})  # contact_enrichment._tavily_for_companies's own reading of the switch
_TAVILY_LOCK = threading.RLock()                    # one lookup at a time changes contact_enrichment's Tavily switch (tavily_off)
DISCOVER_ROLE = "Repeat cash buyer (public record)"
DEFAULT_LIMIT = 20
DISCOVER_POOL = 200                     # discovered entities asked for (the searches are capped by --limit)
RETRY_DAYS = 14                         # a search that cost something is not repeated for this long (unless --force)
LOCK_TRIES = 60                         # the importer's run lock is non-blocking: tried this many times ...
LOCK_WAIT = 2.0                         # ... this many seconds apart
MAX_BOX_ZIPS = 8
USABLE = frozenset({ev.SAFE, irp.LIVE_REPLY})          # an address the registry may e-mail: verified safe, or the buyer wrote to us from it
_REASON = re.compile(r"[A-Za-z][A-Za-z0-9_:.-]{1,59}")  # a provider reason code is shown only in this shape (never free text)
MARKET_STATES = {**irp.MARKET_STATES, "cleveland": "OH", "akron": "OH", "dayton": "OH", "milwaukee": "WI", "detroit": "MI"}
FREE_MAIL = frozenset(na.FREE_MAIL) | frozenset(irp.pg.FREE)
_EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*\.[a-z]{2,}")
_AGENT_ROLE = re.compile(r"(?i)\b(?:agents?|brokers?|realtors?|listing)\b")
_PERSON = re.compile(r"[A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){1,3}")
_NOT_PERSON = re.compile(r"(?i)\b(?:homes?|buyers?|houses?|invest\w*|propert\w*|capital|holdings|realty|realtors?|group|team|llc|inc|corp|"
                         r"company|partners|ventures|solutions|enterprises)\b")
_FIRM_WORDS = re.compile(r"(?i)\b(?:realty|real estate|realtors?|properties|homes|group|team|brokerage|associates|partners|llc|inc|"
                         r"keller williams|re/?max|coldwell banker|century 21|exp|compass|berkshire hathaway|sotheby'?s|howard hanna|"
                         r"nexthome)\b")
# Discovery: a company form wins over the personal words ("SAMPLE TRUST HOMES LLC" is a company; "SAMPLE FAMILY REVOCABLE TRUST" is a
# person's), the rule engine/streams/s4_contractor_leads.company_like applies to names a product may carry.
_COMPANY_FORM = re.compile(r"\b(?:LLC|L\.L\.C|PLLC|INC|INCORPORATED|CORP|CORPORATION|COMPANY|CO|LP|L\.P|LLP|LTD|LIMITED)\b")
_PERSONAL = re.compile(r"\b(?:TRUSTS?|TRUSTEES?|TR|TRS|TTEE|REVOCABLE|LIVING|(?<!REAL )ESTATE|EST|EXECUTORS?|EXECUTRIX|ADMINISTRATORS?|"
                       r"HEIRS|DECEASED|C/O|ETAL|ET AL)\b")
_NOT_A_BUYER = re.compile(r"\b(?:ASSOCIATION|ASSOC|ASSN|CONDOMINIUM|CONDO|CHURCH|MINISTR(?:Y|IES)|SCHOOL|UNIVERSITY|COLLEGE|HOSPITAL|"
                          r"FOUNDATION)\b")
_ENTITY_NOISE = frozenset({"the", "llc", "l", "c", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "lp",
                           "llp", "pllc", "pc", "and"})
# Evidence is never taken from these hosts (or their subdomains): people-search sites and data brokers, real-estate portals, social networks.
DENIED_HOSTS = frozenset({
    "truepeoplesearch.com", "fastpeoplesearch.com", "cyberbackgroundchecks.com", "whitepages.com", "spokeo.com", "beenverified.com",
    "radaris.com", "peoplefinders.com", "intelius.com", "mylife.com", "thatsthem.com", "usphonebook.com", "peoplelooker.com",
    "instantcheckmate.com", "truthfinder.com", "clustrmaps.com", "nuwber.com", "searchpeoplefree.com", "fastbackgroundcheck.com",
    "zabasearch.com", "ussearch.com", "familytreenow.com", "peoplesearchnow.com", "smartbackgroundchecks.com", "idcrawl.com",
    "socialcatfish.com", "411.com", "anywho.com", "addresses.com", "advancedbackgroundchecks.com", "officialusa.com", "neighbor.report",
    "publicrecordsnow.com", "veripages.com", "checkpeople.com", "peoplebyname.com", "rocketreach.co", "zoominfo.com", "contactout.com",
    "signalhire.com", "lusha.com", "apollo.io",
    "zillow.com", "redfin.com", "trulia.com", "realtor.com", "homes.com", "hotpads.com", "streeteasy.com", "movoto.com", "homesnap.com",
    "linkedin.com", "facebook.com", "fb.com", "instagram.com", "x.com", "twitter.com", "tiktok.com", "threads.net", "youtube.com",
    "pinterest.com", "nextdoor.com", "reddit.com",
})


def _sleep(seconds: float) -> None:
    """The wait between tries of a busy lock (the one seam tests replace)."""
    time.sleep(seconds)


def _clock() -> float:
    """Seconds on a monotonic clock: what Options.seconds (the blitz's time box) is measured on (a seam tests replace)."""
    return time.monotonic()


class InputError(irp.InputError):
    """Bad command-line input: nothing was searched or changed."""


class LedgerError(irp.RegistryError):
    """This script's retry ledger exists but can't be read: it is never overwritten from a bad read (and nothing is searched)."""


# -- small pure helpers --------------------------------------------------------------------------------------------------------------------
def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        f = float(value)
    else:
        try:
            f = float(str(value).replace(",", "").replace("$", "").strip())
        except ValueError:
            return None
    return f if math.isfinite(f) else None


def phone_of(value: Any) -> str:
    """Ten US digits, or "" (the sender's own normalizer: a leading 1 dropped, an area code that can't start a number refused)."""
    return na.gv.norm_phone(value) or ""


def row_name(row: dict[str, Any]) -> str:
    """The row's label: "name" (the research-pack importer's rows), else "company" (the liquidity-pack rows), else the pack's own column."""
    for key in ("name", "company", "Contact_or_Company", "contact_name"):
        text = " ".join(str(row.get(key) or "").split())
        if text:
            return text
    return ""


def name_key(text: Any) -> str:
    """"Example Homes, L.L.C." / "EXAMPLE HOMES LLC" -> "example homes": the words that name a buyer, entity forms dropped."""
    words = re.findall(r"[a-z0-9]+", str(text or "").lower().replace("&", " and "))
    return " ".join(w for w in words if w not in _ENTITY_NOISE)


def market_parts(market: Any) -> tuple[str, str]:
    """("Cincinnati", "OH") from "Cincinnati, OH"; a known pilot / Tier 2 city with no state gets its state; ("", "") when there is none."""
    parts = [p.strip() for p in str(market or "").split(",") if p.strip()]
    city = parts[0] if parts else ""
    state = parts[-1].upper() if len(parts) > 1 and re.fullmatch(r"[A-Za-z]{2}", parts[-1]) else ""
    return city, state or MARKET_STATES.get(city.lower(), "")


def market_label(market: Any, state: Any) -> str:
    """A discovered row's market, written the way the registry writes it: "cincinnati" + "OH" -> "Cincinnati, OH"."""
    text = " ".join(str(market or "").replace("_", " ").split())
    city, st = market_parts(text)
    st = str(state or "").strip().upper() or st
    if city and not any(ch.isupper() for ch in city):
        city = city.title()
    return f"{city}, {st}" if city and st else city or st


def row_ident(row: dict[str, Any]) -> tuple[str, str]:
    """How a planned change finds its row again after the registry was re-read: the buyer's name and market."""
    city, state = market_parts(row.get("market"))
    return name_key(row_name(row)), f"{city.lower()}|{state}"


_ZIP_TOKEN = re.compile(r"(?<!\d)(\d{5})(?!\d)")            # a 5-digit number standing alone ("43206", "43206-1234"), never part of a longer run
_ZIP_FIELD = re.compile(r"(\d{5})(?:-\d{4})?")


def zip_set(zips: Any) -> frozenset[str]:
    """The valid 5-digit ZIPs a filter names ("43206", "43206-1234"; a list, or one string with commas or spaces between them). Anything else
    is dropped, so a filter that names no valid ZIP places nobody: it is never widened to the whole market."""
    items = re.split(r"[\s,;]+", zips) if isinstance(zips, str) else list(zips) if isinstance(zips, (list, tuple, set, frozenset)) else []
    return frozenset(m.group(1) for m in (_ZIP_FIELD.fullmatch(str(z).strip()) for z in items) if m)


def row_zips(row: dict[str, Any]) -> set[str]:
    """The ZIPs a registry row (or a discovered company) is placed in: its "zips" list (the ZIPs its recorded purchases carry) and every
    5-digit number standing alone in its "box" or "market" text. A longer run of digits (a phone, a price) is never read as a ZIP, and
    nothing is guessed: a row naming no ZIP is placed nowhere. engine/priority_directives.row_zips counts the blitz's buyers the same way."""
    listed = row.get("zips") if isinstance(row.get("zips"), (list, tuple)) else []
    out = {m.group(1) for m in (_ZIP_FIELD.fullmatch(str(z).strip()) for z in listed) if m}
    for key in ("box", "market"):
        out |= set(_ZIP_TOKEN.findall(str(row.get(key) or "")))
    return out


def in_zips(row: dict[str, Any], wanted: frozenset[str] | None) -> bool:
    """None (no ZIP filter) keeps every row; else the row must be placed in one of the wanted ZIPs (an empty filter keeps none)."""
    return wanted is None or bool(row_zips(row) & wanted)


def usable_email(row: dict[str, Any]) -> bool:
    """The row can be e-mailed: an address the verifier called SAFE_TO_EMAIL, or one the buyer wrote to us from (LIVE_REPLY)."""
    return bool(str(row.get("email") or "").strip()) and str(row.get("email_verdict") or "") in USABLE


def need_tier(row: dict[str, Any]) -> int | None:
    """0 = neither a usable e-mail nor a phone, 1 = no usable e-mail, 2 = only the phone is missing, None = nothing to fill."""
    no_email, no_phone = not usable_email(row), not phone_of(row.get("phone"))
    if no_email and no_phone:
        return 0
    if no_email:
        return 1
    return 2 if no_phone else None


def row_emails(row: dict[str, Any]) -> set[str]:
    """Every address a row carries (its e-mail, the ones a fill or a bounce moved aside, a liquidity row's list)."""
    out = {str(row.get(k) or "").strip().lower() for k in ("email", "email_catch_all", "email_unverified", "email_bounced")}
    for key in ("emails", "email_catch_all_more", "email_unverified_more"):
        if isinstance(row.get(key), list):
            out |= {str(e or "").strip().lower() for e in row[key]}
    return {e for e in out if "@" in e}


def row_phones(row: dict[str, Any]) -> set[str]:
    out = {phone_of(row.get("phone"))}
    if isinstance(row.get("phones"), list):
        out |= {phone_of(p) for p in row["phones"]}
    return out - {""}


def registry_contacts(rows: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """(every address, every phone) the registry already holds: a found contact on another row is another buyer's."""
    emails: set[str] = set()
    phones: set[str] = set()
    for r in rows:
        emails |= row_emails(r)
        phones |= row_phones(r)
    return emails, phones


def registry_name_keys(rows: list[dict[str, Any]]) -> set[str]:
    """The buyers the registry already names: each row's whole name and the company part of a "Person - Company" name."""
    keys: set[str] = set()
    for r in rows:
        name = row_name(r)
        keys.add(name_key(name))
        keys.add(name_key(irp.split_contact(name)[1]))
    return keys - {""}


def office_domain(row: dict[str, Any]) -> str:
    """The firm's own e-mail domain, from an address the row carries (never free webmail, never a bounced address's domain)."""
    for key in ("email", "email_catch_all", "email_unverified"):
        email = str(row.get(key) or "").strip().lower()
        domain = email.rpartition("@")[2]
        if "@" in email and "." in domain and domain not in FREE_MAIL:
            return domain
    return ""


def brokerage_from_role(role: Any) -> str:
    """"Flip listing agent, Example Realty" -> "Example Realty": the firm a role line names after its first comma, else ""."""
    text = str(role or "")
    if "," not in text:
        return ""
    tail = " ".join(text.split(",", 1)[1].split()).strip(" .;")
    return tail if tail and _FIRM_WORDS.search(tail) else ""


def firm_hint(text: Any) -> str:
    """The brokerage in a parenthetical such as "(Example Realty, 2 flips)": the first comma part with a firm word, else the first part."""
    parts = [p.strip(" ,;") for p in str(text or "").split(",") if p.strip(" ,;")]
    return next((p for p in parts if _FIRM_WORDS.search(p)), parts[0] if parts else "")


def split_agent(name: Any) -> tuple[str, str]:
    """(person, brokerage) from a listing agent's registry name: "Pat Example (Example Realty)", "Pat Example - Example Realty",
    "Pat Example, Example Realty" or "Pat Example Example Realty" (the first two words as the person only when a firm word follows).
    ("", "") when no full name can be read. A wrong split only finds nothing: contract A takes an address only when its local part
    spells the person's full name."""
    text = " ".join(str(name or "").split())
    base = re.sub(r"\([^()]*\)", " ", text)
    paren = firm_hint(next((p for p in re.findall(r"\(([^()]*)\)", text) if p.strip()), ""))
    person, company = irp.split_contact(text)
    if person and len(person.split()) >= 2 and not _NOT_PERSON.search(person):
        return person, company or paren
    head, _, tail = base.partition(",")
    if tail.strip(" ,;") and _PERSON.fullmatch(head.strip()) and not _NOT_PERSON.search(head) and _FIRM_WORDS.search(tail):
        return " ".join(head.split()), tail.strip(" ,;")
    words = base.replace(",", " ").split()
    if (len(words) >= 4 and _FIRM_WORDS.search(" ".join(words[2:])) and _PERSON.fullmatch(" ".join(words[:2]))
            and not _NOT_PERSON.search(" ".join(words[:2]))):
        return " ".join(words[:2]), " ".join(words[2:]).strip(" ,;")
    return "", ""


def search_plan(row: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """("agent", find_agent_email kwargs) for a listing agent named in full, ("company", find_company_contact kwargs) for a company, or
    None: a private person who is neither an agent nor named with a company is never searched (no people search, ever)."""
    name = row_name(row)
    if not name:
        return None
    role = str(row.get("role") or "")
    city, state = market_parts(row.get("market"))
    domain = office_domain(row) or None
    if _AGENT_ROLE.search(role):
        person, brokerage = split_agent(name)
        if person:
            phone = phone_of(row.get("phone"))
            return "agent", {"name": person, "brokerage": brokerage or brokerage_from_role(role) or None, "office_domain": domain,
                             "city": city or None, "state": state or None, "phone": na.gv.fmt_phone(phone) if phone else None}
    person, company = irp.split_contact(name)
    if person and not company:
        person, company = "", person                            # the whole name may still be a company's ("Example Home Buyer") ...
    if company and not (irp._COMPANY.search(company) or ctext.is_entity(company) or _NOT_PERSON.search(company)):
        company = ""                                            # ... but a private person's name, or a bare first name, is never searched
    if company:
        return "company", {"company": company, "person": person or None, "domain": domain, "city": city or None, "state": state or None}
    return None


def evidence_host(url: Any) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    try:
        return (urlsplit(text).hostname or "").lower().rstrip(".")
    except ValueError:
        return "?"


def denied_hosts() -> frozenset[str]:
    """DENIED_HOSTS plus engine.contact_enrichment's own DENIED_DOMAINS when that module is loaded: the two lists only ever add up."""
    mod = sys.modules.get("engine.contact_enrichment")
    extra = getattr(mod, "DENIED_DOMAINS", None) if mod is not None else None
    if isinstance(extra, (set, frozenset)):
        return DENIED_HOSTS | frozenset(str(d).strip().lower() for d in extra if str(d).strip())
    return DENIED_HOSTS


def denied_evidence(url: Any) -> bool:
    """Evidence from a people-search site, a data broker, a real-estate portal or a social network (or an unreadable URL) is never used."""
    host = evidence_host(url)
    if not host:
        return False
    return host == "?" or any(host == d or host.endswith("." + d) for d in denied_hosts())


def entity_problem(name: Any) -> str | None:
    """Why a discovered owner is not a buyer we add, or None: a natural person (or an unnamed mailing cluster), a family trust or an estate,
    a government body, a lender, an association / church / school, or a seller the pilot policy blocks (bank, land bank, institutional
    landlord, iBuyer ...: offer_math.pilot_block_reason, whose failure blocks too)."""
    text = " ".join(str(name or "").split())
    if not text:
        return "no_name"
    up = text.upper().replace(",", " ")
    if up.startswith("OWNER @"):
        return "natural_person"
    if _PERSONAL.search(up) and not _COMPANY_FORM.search(up):
        return "personal_trust_or_estate"
    if ctext.is_government(text):
        return "government"
    if ctext.is_lender(text):
        return "lender"
    if _NOT_A_BUYER.search(up):
        return "not_a_buyer"
    if not ctext.is_entity(text):
        return "natural_person"
    om = irp.engine_module("offer_math")
    fn = getattr(om, "pilot_block_reason", None) if om is not None else None
    if not callable(fn):
        return "pilot_check_failed"
    try:
        why = fn(owner_name=text)
    except Exception:                                           # noqa: BLE001 - a screen that can't run blocks (fail closed)
        return "pilot_check_failed"
    return "pilot_policy" if why else None


def price_band(lo: Any, hi: Any) -> str:
    """"$40K-$150K" (the low end rounded down, the high end up, to $1,000); "" when neither is known."""
    low, high = _num(lo), _num(hi)
    if not low and not high:
        return ""
    low, high = low or high, high or low
    low, high = min(low, high), max(low, high)
    return f"${int(low // 1000)}K-${int(-(-high // 1000))}K"


def box_text(zips: Any, lo: Any, hi: Any, purchases: Any, last: Any) -> str:
    """A discovered buyer's box: "ZIPs 45205, 45211; $40K-$150K; 3 recorded purchases (last 2026-11-02)"."""
    parts: list[str] = []
    found = [str(z) for z in (zips if isinstance(zips, (list, tuple)) else []) if re.fullmatch(r"\d{5}", str(z))]
    if found:
        parts.append("ZIPs " + ", ".join(list(dict.fromkeys(found))[:MAX_BOX_ZIPS]))
    band = price_band(lo, hi)
    if band:
        parts.append(band)
    n = int(_num(purchases) or 0)
    if n:
        day = str(last or "")[:10]
        parts.append(f"{n} recorded purchase{'s' if n != 1 else ''}" + (f" (last {day})" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else ""))
    return "; ".join(parts)


def partner_priority(row: dict[str, Any]) -> int:
    """The partner file's send order (a lower number first): 100, or less for a buyer with more recorded purchases (5 a purchase, floor 10)."""
    n = int(_num(row.get("purchases")) or 0)
    return max(10, 100 - 5 * n) if n > 0 else 100


def ledger_key(kind: str, *parts: Any) -> str:
    """The retry ledger's key: the identity hashed, so the ledger holds no name, e-mail or phone."""
    return hashlib.sha256(("eb-ledger:" + kind + "|" + "|".join(str(p or "").strip().lower() for p in parts)).encode()).hexdigest()[:16]


def paid(res: Any) -> bool:
    """Did this answer cost anything (a provider call or a verifier check)? Only those are remembered, so a miss caused by a spent budget
    is asked again next run instead of being written off for RETRY_DAYS."""
    if not isinstance(res, dict):
        return False
    spent = res.get("spent") if isinstance(res.get("spent"), dict) else {}
    return bool(sum(_num(v) or 0.0 for v in spent.values()) > 0 or (_num(res.get("checked")) or 0) > 0)


def numbers_only(obj: Any) -> Any:
    """A provider status reduced to its numbers (and the dict keys that hold them): nothing else ever reaches the output."""
    if isinstance(obj, dict):
        out = {str(k): numbers_only(v) for k, v in obj.items()}
        return {k: v for k, v in out.items() if v not in (None, {})}
    if isinstance(obj, bool) or not isinstance(obj, (int, float)):
        return None
    return obj if math.isfinite(float(obj)) else None


def source_status(report_fn: Any) -> dict[str, str]:
    """engine.buyer_sourcing.last_report() as {market: "<status>[:<reason>] <returned>"}: codes and counts only."""
    try:
        report = report_fn() if callable(report_fn) else {}
    except Exception:                                           # noqa: BLE001 - a report that can't be read is left out
        return {}
    out: dict[str, str] = {}
    for entry in (report.get("sources") if isinstance(report, dict) else None) or []:
        if not isinstance(entry, dict):
            continue
        market, status, reason = (str(entry.get(k) or "") for k in ("market", "status", "reason"))
        if not _REASON.fullmatch(market) or not _REASON.fullmatch(status or "x"):
            continue
        tail = f":{reason}" if reason and _REASON.fullmatch(reason) else ""
        out[market] = f"{status}{tail} {int(_num(entry.get('returned')) or 0)}"
    return out


def exhausted(budget: Any) -> bool:
    """Every one of the five search providers is spent this month (our cap reached, or the provider's own credits at 0), so a search
    could only come back empty. A provider the status does not name, or a status that can't be read, counts as "not known to be spent":
    contract A still claims each call against its own cap before making it."""
    if not isinstance(budget, dict):
        return False
    for name in SOURCES:
        entry = budget.get(name)
        if not isinstance(entry, dict):
            return False
        remaining, used, cap = (_num(entry.get(k)) for k in ("remaining", "used", "cap"))
        if not ((used is not None and cap is not None and used >= cap) or (remaining is not None and remaining <= 0)):
            return False
    return True


def supported(fn: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """The keyword arguments `fn` accepts: contract A's optional extras (exclude, want_phone) go only to a version that takes them."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in params}


def named_param(fn: Any, name: str) -> bool:
    """Does `fn` name this keyword parameter itself? (A **kwargs catch-all is no promise that the argument is honored.)"""
    try:
        param = inspect.signature(fn).parameters.get(name)
    except (TypeError, ValueError):
        return False
    return param is not None and param.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


def tavily_for_buyer_marketing(ce: Any = None) -> bool:
    """CONTACT_ENRICHMENT_TAVILY_COMPANIES=on: the operator's own switch, read the way contact_enrichment reads it. When that module reads
    it otherwise (or can't), off wins: the two only ever agree to keep Tavily out."""
    if os.environ.get(TAVILY_SWITCH, "").strip().lower() not in _SWITCH_ON:
        return False
    fn = getattr(ce, "_tavily_for_companies", None) if ce is not None else None
    if not callable(fn):
        return True
    try:
        return fn() is True
    except Exception:                                           # noqa: BLE001 - a switch that can't be read is off
        return False


def _tavily_refused(run: Any = None, *_args: Any, **_kwargs: Any) -> None:
    """contact_enrichment's Tavily step while a buyer-marketing lookup runs (tavily_off): no request, no cached answer, no credit claimed;
    the lookup's reasons say why, should the module ever reach the step with its own switch off."""
    note = getattr(run, "note", None)
    if callable(note):
        note(TAVILY_OFF)
    return None


@contextlib.contextmanager
def tavily_off(ce: Any) -> Iterator[None]:
    """One lookup with contact_enrichment's agent switch (TAVILY_FOR_AGENTS) off and its Tavily step (_tavily) replaced, both put back
    after, an error included. Under a lock, so two lookups in one process never put back each other's values; a listing inquiry another
    thread makes meanwhile goes without Tavily (the safe side). The weekly hook makes its listing inquiries before this script runs."""
    with _TAVILY_LOCK:
        flag, step = ce.TAVILY_FOR_AGENTS, ce._tavily
        ce.TAVILY_FOR_AGENTS, ce._tavily = False, _tavily_refused
        try:
            yield
        finally:
            ce.TAVILY_FOR_AGENTS, ce._tavily = flag, step


def tavily_guard(ce: Any, fn: Any, kind: str) -> tuple[dict[str, Any], contextlib.AbstractContextManager[Any]] | None:
    """How one lookup keeps Tavily out: (extra keyword arguments, the context to run it in), or None when it can't be kept out of an AGENT
    lookup (that lookup is then not made: fail closed). contact_enrichment keeps Tavily out of a company lookup by the operator's switch,
    but uses it for every agent lookup (a listing inquiry answers the agent's own listing), while an agent in the buyer registry is pitched
    as a buyer: so an agent lookup runs inside tavily_off, and a find_agent_email that takes allow_tavily is told so as well. A company
    lookup gets tavily_off too when the module allows it (it changes nothing while contact_enrichment's own switch holds), else rests on
    that switch. With the switch on: nothing is kept out."""
    if tavily_for_buyer_marketing(ce):
        return {}, contextlib.nullcontext()
    extra = {"allow_tavily": False} if named_param(fn, "allow_tavily") else {}
    patchable = isinstance(getattr(ce, "TAVILY_FOR_AGENTS", None), bool) and callable(getattr(ce, "_tavily", None))
    if kind == "agent" and not (extra or patchable):
        return None
    return extra, (tavily_off(ce) if patchable else contextlib.nullcontext())


def useless_contacts(row: dict[str, Any]) -> list[str]:
    """What a search for this row must not spend a verifier credit on again: its catch-all address(es) and their custom domains (a
    catch-all domain never verifies SAFE) and the address that bounced."""
    out: list[str] = []
    catch = [str(row.get("email_catch_all") or ""), *[str(x) for x in row.get("email_catch_all_more") or []]]
    if row.get("email_verdict") == ev.CATCH_ALL:
        catch.append(str(row.get("email") or ""))
    for email in (e.strip().lower() for e in catch):
        if "@" in email:
            out.append(email)
            domain = email.rpartition("@")[2]
            if domain not in FREE_MAIL:
                out.append(domain)
    bounced = str(row.get("email_bounced") or "").strip().lower()
    if "@" in bounced:
        out.append(bounced)
    return list(dict.fromkeys(out))


# -- the stop list -----------------------------------------------------------------------------------------------------------------------
@dataclass
class Stops:
    """The sender's one stop list (do_not_contact addresses and @domains, the hand-kept file, stopped phones) and its bounce list (a dead
    address is not a stopped buyer: the buyer may be reached anew)."""
    dnc: set[str] = field(default_factory=set)
    bounced: set[str] = field(default_factory=set)
    phones: set[str] = field(default_factory=set)

    @classmethod
    def load(cls) -> "Stops":
        st = na.load_state()
        dnc = {str(x).strip().lower() for x in st.get("do_not_contact") or []} | na.load_dnc()
        raw = st.get("bounced") or {}
        bounced = {str(x).strip().lower() for x in (raw.keys() if isinstance(raw, dict) else raw)}
        for rec in na.all_sends(st):                            # a send record that bounced (not a full inbox) is a dead address too
            status = str(rec.get("status") or "")
            if status.startswith("bounced") and status != "bounced_full":
                bounced.add(str(rec.get("to") or "").strip().lower())
        phones = {p for p in (phone_of(x) for x in st.get("do_not_contact_phones") or []) if p}
        return cls(dnc=dnc, bounced=bounced - {""}, phones=phones)

    def email_stopped(self, email: Any) -> bool:
        return bool(email) and na.dnc_hit(str(email).strip().lower(), self.dnc)

    def email_bounced(self, email: Any) -> bool:
        return bool(email) and str(email).strip().lower() in self.bounced

    def phone_stopped(self, phone: Any) -> bool:
        p = phone_of(phone)
        return bool(p) and p in self.phones

    def row_stopped(self, row: dict[str, Any]) -> bool:
        """A buyer on the TRUE stop list (any address the row carries, its @domain, or its phone): never enriched, never pitched."""
        return any(self.email_stopped(e) for e in row_emails(row)) or any(p in self.phones for p in row_phones(row))


# -- one answer from contract A, judged ----------------------------------------------------------------------------------------------------
@dataclass
class Found:
    """What may be stored from one contact search. `code` refuses the whole answer; email_code / phone_code refuse one part."""
    email: str = ""                     # SAFE_TO_EMAIL, found on a page, clear of every rule
    phone: str = ""                     # ten digits, found, clear of every rule
    unconfirmed: str = ""               # a found address the verifier could not confirm (kept on a new row, never e-mailed)
    verdict: str = ""
    source: str = ""                    # where the address was found (contract A's "source" / "evidence_url")
    evidence_url: str = ""
    phone_source: str = ""              # where the phone was found ("phone_source" / "phone_evidence_url", else the answer's own)
    phone_evidence_url: str = ""
    code: str = ""
    email_code: str = ""
    phone_code: str = ""


def verdict_code(verdict: str) -> str:
    return {ev.CATCH_ALL: "catch_all", ev.INVALID: "invalid"}.get(verdict, "unverified")


def email_problem(email: str, verdict: str, *, stops: Stops, taken: set[str]) -> str | None:
    if not _EMAIL.fullmatch(email):
        return "bad_address"
    if cold_guard.risky_address(email):
        return "risky_address"
    if stops.email_bounced(email):
        return "bounced"
    if email in taken:
        return "email_on_other_row"
    if verdict != ev.SAFE:
        return verdict_code(verdict)
    return None


def provenance_problem(source: str, url: str) -> str | None:
    """A found contact is kept only from one of the five sources, never with evidence on a denied host, and never from Tavily unless the
    operator's switch lets buyer marketing use it (the last line behind tavily_guard, whatever contact_enrichment did)."""
    if source not in ACCEPTABLE_SOURCES:
        return "source_not_allowed"
    if url and denied_evidence(url):
        return "denied_evidence"
    if source == "tavily" and not tavily_for_buyer_marketing(sys.modules.get("engine.contact_enrichment")):
        return TAVILY_OFF
    return None


def tavily_spent(res: dict[str, Any]) -> bool:
    """Did this lookup pay for a Tavily search (contract A's "spent")? Then the whole answer came by way of Tavily, whatever its source
    says: an address on a page Tavily surfaced and Jina read says "jina"."""
    spent = res.get("spent")
    return isinstance(spent, dict) and (_num(spent.get("tavily")) or 0) > 0


def stored_problem(row: dict[str, Any], key: str) -> str | None:
    """provenance_problem for a contact this script stored on an earlier run (`<key>_source`, `<key>_evidence_url`; key "email" or "phone"),
    read again before --partners pitches the row: an address or phone Tavily found while the operator's switch was on is used for buyer
    marketing only while the switch still is. A contact with no source of ours (typed by the operator, from a pack) is not judged: None."""
    source = str(row.get(f"{key}_source") or "").strip().lower()
    if source not in ACCEPTABLE_SOURCES:
        return None
    return provenance_problem(source, str(row.get(f"{key}_evidence_url") or "").strip())


def judge_result(res: Any, *, stops: Stops, taken_emails: set[str], taken_phones: set[str]) -> Found:
    """contact_enrichment's answer -> what may be stored. The whole answer is refused when the lookup paid for a Tavily search while the
    operator's switch is off, nothing came back, it was not found on a page, or any part of it is on the stop list (a stopped company or
    number gets nothing, not even a row). Each part is then kept only from an allowed source with allowed evidence (the address: "source" /
    "evidence_url"; the phone: "phone_source" / "phone_evidence_url" when given): the address only when SAFE and clear (not a role / relay
    inbox, not bounced, not another row's), the phone only when it is valid, not the operator's own and not another row's."""
    if not isinstance(res, dict):
        return Found(code="bad_result")
    if tavily_spent(res) and not tavily_for_buyer_marketing(sys.modules.get("engine.contact_enrichment")):
        return Found(code=TAVILY_OFF)                           # Tavily was asked in this lookup after all: nothing from it is kept
    email = str(res.get("email") or "").strip().lower()
    phone = phone_of(res.get("phone"))
    if not email and not phone:
        return Found(code="no_contact_found")
    if str(res.get("provenance") or "").strip().lower() != "found":
        return Found(code="not_found_on_a_page")
    if (email and stops.email_stopped(email)) or (phone and stops.phone_stopped(phone)):
        return Found(code="stop_list")
    source = str(res.get("source") or "").strip().lower()
    url = str(res.get("evidence_url") or "").strip()
    phone_source = str(res.get("phone_source") or "").strip().lower() or source
    phone_url = str(res.get("phone_evidence_url") or "").strip() if res.get("phone_source") else url
    out = Found(source=source, evidence_url=url, phone_source=phone_source, phone_evidence_url=phone_url, verdict=str(res.get("verdict") or ""))
    if email:
        why = provenance_problem(source, url) or email_problem(email, out.verdict, stops=stops, taken=taken_emails)
        if why is None:
            out.email = email
        else:
            out.email_code = why
            if why in ("catch_all", "unverified"):
                out.unconfirmed = email
    if phone:
        why = provenance_problem(phone_source, phone_url)
        if why:
            out.phone_code = why
        elif na.hra.is_operator_phone(phone):
            out.phone_code = "operator_phone"
        elif phone in taken_phones:
            out.phone_code = "phone_on_other_row"
        else:
            out.phone = phone
    return out


def keep_old(row: dict[str, Any], key: str, value: str) -> None:
    """Never delete information: the first replaced address in `key`, any later different one in `<key>_more`."""
    cur = row.get(key)
    if not cur:
        row[key] = value
    elif cur != value:
        more = [x for x in row.get(f"{key}_more") or [] if x]
        if value not in more:
            row[f"{key}_more"] = [*more, value]


def sync_liquidity(row: dict[str, Any]) -> None:
    """A row in the liquidity-pack shape keeps its own fields in step (channel_status, the address and phone lists)."""
    if "channel_status" in row:
        row["channel_status"] = "email_ready" if row.get("email") else "phone_only" if phone_of(row.get("phone")) else "needs_enrichment"
    for key, value in (("emails", row.get("email")), ("phones", row.get("phone"))):
        if isinstance(row.get(key), list) and value and value not in row[key]:
            row[key] = [*row[key], value]


def fill_row(row: dict[str, Any], found: Found, now_iso: str) -> list[str]:
    """Write one judged answer into a registry row; returns what changed ([] = nothing). Only a SAFE found answer fills anything: its
    address when the row has no usable one, its phone when the row has none. A field the operator typed in is never written; the address
    the fill replaces is kept (email_catch_all for a catch-all one, else email_unverified)."""
    if not found.email or found.code:
        return []
    sticky = set(row.get("operator_fields") or [])
    changed: list[str] = []
    if not usable_email(row) and "email" not in sticky:
        old = str(row.get("email") or "").strip().lower()
        if old and old != found.email:
            keep_old(row, "email_catch_all" if row.get("email_verdict") == ev.CATCH_ALL else "email_unverified", old)
        row.update(email=found.email, email_verdict=ev.SAFE, email_source=found.source, email_evidence_url=found.evidence_url or None)
        changed.append("email")
    if found.phone and not phone_of(row.get("phone")) and "phone" not in sticky:
        row.update(phone=na.gv.fmt_phone(found.phone), phone_source=found.phone_source, phone_evidence_url=found.phone_evidence_url or None)
        changed.append("phone")
    if changed:
        row["channel"] = irp.channel_of(row)
        sync_liquidity(row)
        row["enriched_at"] = now_iso
        row["updated_at"] = now_iso
    return changed


def discovered_row(d: dict[str, Any], found: Found, now_iso: str) -> dict[str, Any]:
    """A new registry row for a discovered company (a SAFE e-mail or a found phone, judged already)."""
    entity = " ".join(str(d.get("entity") or "").split())
    source = re.sub(r"[^a-z0-9_.:-]+", "_", str(d.get("source") or "unknown").strip().lower())[:40] or "unknown"
    zips = [str(z) for z in (d.get("zips") if isinstance(d.get("zips"), (list, tuple)) else []) if re.fullmatch(r"\d{5}", str(z))]
    row: dict[str, Any] = {
        "name": entity, "email": found.email, "market": market_label(d.get("market"), d.get("state")),
        "box": box_text(zips, d.get("price_min"), d.get("price_max"), d.get("purchases"), d.get("last_purchase")),
        "outreach_class": irp.STANDARD, "role": DISCOVER_ROLE, "phone": na.gv.fmt_phone(found.phone) if found.phone else "",
        "email_verdict": ev.SAFE if found.email else ev.CATCH_ALL, "source": f"public_record:{source}", "added_at": now_iso,
        "updated_at": now_iso, "enriched_at": now_iso, "zips": zips, "purchases": int(_num(d.get("purchases")) or 0),
        "price_min": _num(d.get("price_min")), "price_max": _num(d.get("price_max")), "last_purchase": str(d.get("last_purchase") or "")[:10],
        "record_evidence": str(d.get("evidence") or "")[:300],
    }
    if d.get("source") == "public_business_search":
        row.update(source="public_business_search", role=d.get("role") or "Local buyer")
    if found.email:
        row.update(email_source=found.source, email_evidence_url=found.evidence_url or None)
    elif found.unconfirmed:
        row["email_catch_all" if found.verdict == ev.CATCH_ALL else "email_unverified"] = found.unconfirmed
    if found.phone:
        row.update(phone_source=found.phone_source, phone_evidence_url=found.phone_evidence_url or None)
    row["channel"] = irp.channel_of(row)
    return row


def upgrade_keys(row: dict[str, Any], old_email: str) -> dict[str, str]:
    """What finds this buyer's rows in the SMS queue (free_lead_sourcing.sms_queue_mark_upgraded matches ANY of them): the phone, the
    address a text row carries (the one the fill replaced, else the new one) and the name (buyer rows only)."""
    return {"phone": phone_of(row.get("phone")), "email": old_email or str(row.get("email") or "").strip().lower(), "name": row_name(row)}


def apply_planned(rows: list[dict[str, Any]], fills: list[tuple[tuple[str, str], Any]], new_rows: list[dict[str, Any]], stops: Stops,
                  now_iso: str, upgraded: list[dict[str, str]] | None = None) -> Counter:
    """Apply the planned fills (each answer judged AGAIN against these rows and this stop list) and the new rows to `rows`, in place.
    `upgraded` (when given) collects upgrade_keys() of every row that got a SAFE e-mail here, for the SMS queue."""
    c: Counter = Counter()
    taken_e, taken_p = registry_contacts(rows)
    for ident, res in fills:
        hits = [r for r in rows if row_ident(r) == ident]
        if len(hits) != 1:
            c["row_gone" if not hits else "ambiguous_row"] += 1
            continue
        row = hits[0]
        if stops.row_stopped(row):
            c["stop_list"] += 1
            continue
        found = judge_result(res, stops=stops, taken_emails=taken_e - row_emails(row), taken_phones=taken_p - row_phones(row))
        if found.code or not found.email:
            c[found.code or found.email_code or "no_email_found"] += 1
            continue
        old_email = str(row.get("email") or "").strip().lower()
        changed = fill_row(row, found, now_iso)
        if not changed:
            c["nothing_new"] += 1
            continue
        for what in changed:
            c[f"filled_{what}"] += 1
        if "email" in changed and upgraded is not None:
            upgraded.append(upgrade_keys(row, old_email if old_email != found.email else ""))
        taken_e |= row_emails(row)
        taken_p |= row_phones(row)
    names = registry_name_keys(rows)
    for new in new_rows:
        phone = phone_of(new.get("phone"))
        if stops.phone_stopped(phone) or any(stops.email_stopped(e) or stops.email_bounced(e) for e in row_emails(new)):
            c["stop_list"] += 1
        elif name_key(new.get("name")) in names:
            c["already_in_registry"] += 1
        elif row_emails(new) & taken_e:
            c["email_on_other_row"] += 1
        elif phone and phone in taken_p:
            c["phone_on_other_row"] += 1
        else:
            rows.append(new)
            names.add(name_key(new.get("name")))
            taken_e |= row_emails(new)
            taken_p |= row_phones(new)
            c["added_rows"] += 1
            if upgraded is not None and new.get("email") and new.get("email_verdict") == ev.SAFE:
                upgraded.append(upgrade_keys(new, ""))
    return c


# -- the ledger and the locks --------------------------------------------------------------------------------------------------------------
def ledger_path() -> Path:
    return irp.state_dir() / LEDGER_NAME


def read_ledger_doc(path: Path) -> dict[str, Any]:
    """The whole ledger document: {"rows": {key: {"outcome", "at"}}, "updated_at", "manual_apply_at"} ({"rows": {}} when there is none).
    "manual_apply_at" (UTC ISO) is the last --apply run the operator started by hand (source "cli"): the refill hook's weekly run
    (free_lead_sourcing.weekly_buyer_enrichment) starts only once it is there."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"rows": {}}
    except (OSError, ValueError) as exc:
        raise LedgerError(f"can't read {path.name} ({type(exc).__name__}); fix or move it before enriching") from exc
    rows = raw.get("rows") if isinstance(raw, dict) else None
    if not isinstance(rows, dict):
        raise LedgerError(f"{path.name} is not this script's ledger")
    return {**raw, "rows": {str(k): v for k, v in rows.items() if isinstance(v, dict)}}


def read_ledger(path: Path) -> dict[str, dict[str, str]]:
    return read_ledger_doc(path)["rows"]


def patient_check(email: str, *, dry: bool) -> dict[str, Any]:
    """engine.email_verifier's patient check of one address (import_research_pack.patient_verify: Emailable's "try again" answers retried,
    a second opinion on an unknown / grey-listed one; a verifier without the keyword is asked the old way), in the cache contact_enrichment's
    checks use. dry: the cache only, nothing asked (a dry run spends nothing)."""
    cache = irp.verifier_cache_path()
    if dry:
        return irp.cache_verifier(cache)(email)
    return irp.patient_verify(email, cache)


def recent(rec: dict[str, str] | None, now: datetime, days: int = RETRY_DAYS) -> bool:
    try:
        at = datetime.strptime(str((rec or {}).get("at") or ""), "%Y-%m-%d").date()
    except ValueError:
        return False
    return now.astimezone(ET).date() - at < timedelta(days=days)


@contextlib.contextmanager
def _flock(path: Path, timeout: float) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"{path.name} is held by another process") from None
                _sleep(0.2)
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


@contextlib.contextmanager
def registry_lock(tries: int | None = None, wait: float | None = None) -> Iterator[None]:
    """The research-pack importer's own run lock (so an import and this write never interleave), then the registry file's lock (the
    buyer-liquidity importer's). The importer's lock is non-blocking, so it is tried `tries` times `wait` seconds apart; TimeoutError when
    it stays busy (nothing is written)."""
    tries = LOCK_TRIES if tries is None else tries
    wait = LOCK_WAIT if wait is None else wait
    with contextlib.ExitStack() as stack:
        for attempt in range(max(1, tries)):
            try:
                stack.enter_context(irp.run_lock(dry=False))
                break
            except TimeoutError:
                if attempt + 1 >= max(1, tries):
                    raise
                _sleep(wait)
        reg = irp.registry_path()
        stack.enter_context(_flock(reg.with_name(f"{reg.name}.lock"), timeout=max(1.0, tries * wait)))
        yield


# -- the run --------------------------------------------------------------------------------------------------------------------------------
@dataclass
class Options:
    registry: bool = False
    discover: bool = False
    partners: bool = False
    apply: bool = False
    limit: int = DEFAULT_LIMIT
    force: bool = False
    markets: list[str] | None = None
    since_days: int = 365
    min_purchases: int = 2
    now: datetime | None = None
    source: str = "cli"                 # "cli" (the operator, by hand), "hook" (free_lead_sourcing's weekly run) or "blitz"
                                        # (engine/priority_directives.run_cycle): only "cli" + --apply records "manual_apply_at", the
                                        # operator's go-ahead the hook waits for
    zips: tuple[str, ...] = ()          # a ZIP blitz: only registry rows and discovered companies placed in these ZIPs (row_zips);
                                        # () = no ZIP filter
    seconds: float | None = None        # the blitz's time box: no new contact search after this many seconds (None = no limit)


class Enricher:
    """One run: plan every search (network, no lock), then write the registry once (locks, re-read, re-judged), then the partner items."""

    def __init__(self, opts: Options) -> None:
        self.opts = opts
        self.dry = not opts.apply
        self.now = opts.now or na.now_et()
        self.now_iso = na.utc_iso(self.now)
        self.reg: Counter = Counter()
        self.disc: Counter = Counter()
        self.part: Counter = Counter()
        self.errors: Counter = Counter()
        self.spent: Counter = Counter()
        self.reasons: Counter = Counter()
        self.discover_sources: dict[str, str] = {}
        self.searches = 0
        self.marks: dict[str, dict[str, str]] = {}
        self.ledger: dict[str, dict[str, str]] = {}
        self.budget_before: Any = None
        self.budget_after: Any = None
        self.stops = Stops()
        self.ce: Any = None
        self.missing_module = False
        self.manual = (not self.dry) and str(opts.source or "").strip().lower() == "cli"     # the operator's own --apply run
        self.upgraded: list[dict[str, str]] = []                # buyers this run made e-mailable (their SMS-queue rows are marked)
        self.zips = zip_set(opts.zips) if opts.zips else None   # None = no ZIP filter; an empty set (no valid ZIP given) keeps nobody
        self.started = _clock()

    # -- shared --------------------------------------------------------------------------------------------------------------------------
    def module(self, name: str) -> Any | None:
        mod = irp.engine_module(name)
        if mod is None:
            self.errors[f"{name}_unavailable"] += 1
            self.missing_module = True
        return mod

    def budget(self) -> Any:
        fn = getattr(self.ce, "budget_status", None)
        if not callable(fn):
            return None
        try:
            return fn(now=self.now)
        except Exception as exc:                                # noqa: BLE001 - a status that can't be read is shown as missing
            self.errors[f"budget_status:{type(exc).__name__}"] += 1
            return None

    def can_search(self, counter: Counter, key: str) -> bool:
        """The retry ledger, the time box (Options.seconds), --limit and the providers' budgets, in that order (each skip counted under its
        code)."""
        if not self.opts.force and recent(self.ledger.get(key), self.now):
            counter["searched_recently"] += 1
            return False
        if self.opts.seconds is not None and _clock() - self.started >= max(0.0, float(self.opts.seconds)):
            counter["time_box"] += 1
            return False
        if self.searches >= self.opts.limit:
            counter["over_limit"] += 1
            return False
        if exhausted(self.budget_before):
            from engine import anthropic_client as ac
            has_gemini = (
                getattr(self.ce, "GEMINI_SEARCH_FALLBACK", False)
                and ac.gemini_paid_tier1()
                and bool(ac.env_setting("GEMINI_PAID_API_KEY") or ac.env_setting("GEMINI_API_KEY"))
                and ac.gemini_paid_room(self.now) > 0.05
            )
            if not has_gemini:
                counter["budget_exhausted"] += 1
                return False
        return True

    def search(self, kind: str, kwargs: dict[str, Any], counter: Counter) -> Any:
        """One contact search through contract A (dry=True on a dry run: no paid call). None on an error (counted)."""
        fn_name = "find_agent_email" if kind == "agent" else "find_company_contact"
        fn = getattr(self.ce, fn_name, None)
        self.searches += 1
        counter["searched"] += 1
        if not callable(fn):
            self.errors[f"{fn_name}_missing"] += 1
            return None
        args = dict(kwargs)
        first = args.pop("name") if kind == "agent" else args.pop("company")
        # Buyer marketing: Tavily only with the operator's switch, on a dry run too (contact_enrichment's cache holds Tavily's answers).
        guard = tavily_guard(self.ce, fn, kind)
        call = supported(fn, {**args, **(guard[0] if guard else {}), "dry": self.dry, "now": self.now})
        if self.dry and "dry" not in call:                      # a version with no dry mode is never called on a dry run (it could pay)
            self.errors[f"{fn_name}_has_no_dry_mode"] += 1
            counter["search_error"] += 1
            return None
        if guard is None:                                       # an agent lookup that could not be kept away from Tavily is not made
            self.errors[f"{fn_name}_tavily_unguarded"] += 1
            counter["search_error"] += 1
            return None
        try:
            with guard[1]:
                res = fn(first, **call)
        except Exception as exc:                                # noqa: BLE001 - one failed search never stops the run
            self.errors[f"{fn_name}:{type(exc).__name__}"] += 1
            counter["search_error"] += 1
            return None
        if isinstance(res, dict):
            if tavily_spent(res) and not tavily_for_buyer_marketing(self.ce):
                self.errors[f"{fn_name}_tavily_used_despite_guard"] += 1     # judge_result refuses the answer; this says the guard failed
            for provider, n in (res.get("spent") if isinstance(res.get("spent"), dict) else {}).items():
                value = _num(n)
                if value:
                    self.spent[str(provider)[:20]] += value
            for code in res.get("reasons") if isinstance(res.get("reasons"), list) else []:
                if isinstance(code, str) and _REASON.fullmatch(code):
                    self.reasons[code] += 1                     # contract A's own codes (provider caps, catch-all domain ...), counted
            self.patient_recheck(res, counter)
        return res

    def patient_recheck(self, res: dict[str, Any], counter: Counter) -> None:
        """A found address the verifier could NOT confirm (UNVERIFIED_FAIL_CLOSED: a time-out, Emailable's "try again", an unknown
        answer; never a catch-all or an invalid one) gets one patient second check before it is set aside. Its new verdict replaces the
        answer's (so the write, which judges the answer again, sees the same). A dry run reads the verifier's cache only."""
        email = str(res.get("email") or "").strip().lower()
        if not email or str(res.get("verdict") or "") != ev.FAIL_CLOSED or str(res.get("provenance") or "").strip().lower() != "found":
            return
        source, url = str(res.get("source") or "").strip().lower(), str(res.get("evidence_url") or "").strip()
        if provenance_problem(source, url) or (tavily_spent(res) and not tavily_for_buyer_marketing(self.ce)):
            return                                              # an answer that can't be kept (Tavily's, say) costs no verifier credit
        try:
            got = patient_check(email, dry=self.dry)
        except Exception as exc:                                # noqa: BLE001 - a failed check leaves the answer unconfirmed
            self.errors[f"patient_verify:{type(exc).__name__}"] += 1
            return
        counter["patient_rechecked"] += 1
        verdict = str((got or {}).get("verdict") or "")
        if verdict in (ev.SAFE, ev.CATCH_ALL, ev.INVALID):
            res["verdict"] = verdict
            res["verdict_patient"] = True
            if verdict == ev.SAFE:
                counter["patient_safe"] += 1

    def mark(self, key: str, outcome: str, res: Any) -> None:
        if paid(res) or outcome in ("filled", "added"):
            self.marks[key] = {"outcome": outcome, "at": self.now.astimezone(ET).strftime("%Y-%m-%d")}

    # -- --registry ----------------------------------------------------------------------------------------------------------------------
    def registry_pass(self, rows: list[dict[str, Any]]) -> list[tuple[tuple[str, str], Any]]:
        c = self.reg
        fills: list[tuple[tuple[str, str], Any]] = []
        taken_e, taken_p = registry_contacts(rows)
        idents = Counter(row_ident(r) for r in rows)
        cands = sorted(((t, i, r) for i, r in enumerate(rows) if (t := need_tier(r)) is not None), key=lambda x: (x[0], x[1]))
        if self.zips is not None:                               # a ZIP blitz: only the buyers placed in its ZIPs are searched
            kept = [x for x in cands if in_zips(x[2], self.zips)]
            if len(kept) < len(cands):
                c["outside_zips"] += len(cands) - len(kept)
            cands = kept
        c["candidates"] = len(cands)
        for _, _, row in cands:
            sticky = set(row.get("operator_fields") or [])
            no_email, no_phone = not usable_email(row), not phone_of(row.get("phone"))
            if irp.is_signed_only(row):
                c["signed_deals_only"] += 1
            elif (not no_email or "email" in sticky) and (not no_phone or "phone" in sticky):
                c["operator_field_kept"] += 1
            elif self.stops.row_stopped(row):
                c["stop_list"] += 1
            elif idents[row_ident(row)] > 1:
                c["ambiguous_row"] += 1
            else:
                plan = search_plan(row)
                if plan is None:
                    c["no_company_or_agent_name"] += 1
                    continue
                key = ledger_key("registry", *row_ident(row))
                if not self.can_search(c, key):
                    continue
                extras = {"exclude": useless_contacts(row), "want_phone": no_phone and "phone" not in sticky}
                res = self.search(plan[0], {**plan[1], **extras}, c)
                if res is None:
                    continue
                found = judge_result(res, stops=self.stops, taken_emails=taken_e - row_emails(row), taken_phones=taken_p - row_phones(row))
                if found.code or not found.email:
                    code = found.code or found.email_code or "no_email_found"
                    c[code] += 1
                    self.mark(key, code, res)
                    continue
                if not fill_row(copy.deepcopy(row), found, self.now_iso):
                    c["nothing_new"] += 1
                    self.mark(key, "nothing_new", res)
                    continue
                fills.append((row_ident(row), res))
                taken_e.add(found.email)
                if found.phone:
                    taken_p.add(found.phone)
                self.mark(key, "filled", res)
        return fills

    # -- --discover ----------------------------------------------------------------------------------------------------------------------
    def discover_pass(self, rows: list[dict[str, Any]], planned: list[tuple[tuple[str, str], Any]]) -> list[dict[str, Any]]:
        c = self.disc
        bs = self.module("buyer_sourcing")
        fn = getattr(bs, "discover_repeat_buyers", None) if bs is not None else None
        if not callable(fn):
            if bs is not None:
                self.errors["discover_repeat_buyers_missing"] += 1
                self.missing_module = True
            return []
        if self.zips is not None and not self.zips:
            c["no_valid_zip"] += 1                              # a ZIP filter naming no valid ZIP places nobody: no source is asked
            return []
        kwargs: dict[str, Any] = {"markets": self.opts.markets, "since_days": self.opts.since_days, "min_purchases": self.opts.min_purchases,
                                  "limit": DISCOVER_POOL, "dry": self.dry, "now": self.now}
        if named_param(fn, "web_fallback"):
            kwargs["web_fallback"] = True
        if self.zips is not None:
            if named_param(fn, "zips"):
                kwargs["zips"] = sorted(self.zips)              # buyer_sourcing places each purchase by its own recorded ZIP (never guessed)
            else:
                c["zip_filter_here_only"] += 1                  # an older buyer_sourcing: its rows are filtered below all the same
        try:
            found_rows = fn(**kwargs)
        except Exception as exc:                                # noqa: BLE001
            self.errors[f"discover_repeat_buyers:{type(exc).__name__}"] += 1
            return []
        self.discover_sources = source_status(getattr(bs, "last_report", None))
        found_rows = [d for d in (found_rows or []) if isinstance(d, dict)]
        c["discovered"] = len(found_rows)
        if self.zips is not None:                               # filtered here again: only a company placed in one of the ZIPs is kept
            kept = [d for d in found_rows if in_zips(d, self.zips)]
            if len(kept) < len(found_rows):
                c["outside_zips"] += len(found_rows) - len(kept)
            found_rows = kept
        names = registry_name_keys(rows)
        taken_e, taken_p = registry_contacts(rows)
        for _, res in planned:                                  # what the registry pass is about to add is taken too
            if isinstance(res, dict):
                taken_e.add(str(res.get("email") or "").strip().lower())
                taken_p.add(phone_of(res.get("phone")))
        taken_e.discard("")
        taken_p.discard("")
        rules = na.state_rules()
        seen: set[str] = set()
        new_rows: list[dict[str, Any]] = []
        order = sorted(found_rows, key=lambda d: str(d.get("last_purchase") or ""), reverse=True)      # most active first: purchases,
        order = sorted(order, key=lambda d: -int(_num(d.get("purchases")) or 0))                    # then the latest purchase
        for d in order:
            entity = " ".join(str(d.get("entity") or "").split())
            why = entity_problem(entity)
            if why:
                c[why] += 1
                continue
            city, mstate = market_parts(d.get("market"))
            state = str(d.get("state") or "").strip().upper() or mstate
            if not re.fullmatch(r"[A-Z]{2}", state):
                c["no_state"] += 1
                continue
            public_contact = d.get("source") == "public_business_search" and bool(d.get("evidence"))
            if state in na.NEVER_NJ or state in rules.blocked:
                if not public_contact or not city or (bs.market_keys([city])[0], state) not in bs.active_search_markets(deals_only=True):
                    c["blocked_state"] += 1
                    continue
            if not public_contact and int(_num(d.get("purchases")) or 0) < self.opts.min_purchases:
                c["too_few_purchases"] += 1
                continue
            key = name_key(entity)
            if key in names:
                c["already_in_registry"] += 1
                continue
            if key in seen:
                c["duplicate_entity"] += 1
                continue
            seen.add(key)
            lkey = ledger_key("discover", key, state)
            if not self.can_search(c, lkey):
                continue
            label = market_label(d.get("market"), state)
            res = self.search("company", {"company": entity, "person": None, "domain": None, "city": market_parts(label)[0] or None,
                                          "state": state}, c)
            if res is None:
                continue
            found = judge_result(res, stops=self.stops, taken_emails=taken_e, taken_phones=taken_p)
            if found.code or found.email_code == "bounced" or not (found.email or found.phone):
                code = found.code or found.email_code or found.phone_code or "no_contact_found"
                c[code] += 1                                    # a company whose found address bounced is not added, not even by phone
                self.mark(lkey, code, res)
                continue
            new_rows.append(discovered_row({**d, "entity": entity, "state": state}, found, self.now_iso))
            c["new_with_email" if found.email else "new_phone_only"] += 1
            taken_e |= {found.email, found.unconfirmed} - {""}
            if found.phone:
                taken_p.add(found.phone)
            self.mark(lkey, "added", res)
        return new_rows

    # -- --partners ----------------------------------------------------------------------------------------------------------------------
    def partners_pass(self, rows: list[dict[str, Any]]) -> None:
        c = self.part
        fls = self.module("free_lead_sourcing")
        if fls is None:
            return
        try:
            queued = {str(i.get("to") or "").strip().lower() for i in na.partner_file().get("items") or [] if isinstance(i, dict)}
        except Exception as exc:                                # noqa: BLE001 - an unreadable partner file: nothing is appended (fail closed)
            self.errors[f"partner_queue:{type(exc).__name__}"] += 1
            return
        rules = na.state_rules()
        cands = [r for r in rows if str(r.get("email_source") or "") in ACCEPTABLE_SOURCES and str(r.get("email_verdict") or "") == ev.SAFE
                 and str(r.get("email") or "").strip()]
        if self.zips is not None:                               # a ZIP blitz pitches only the buyers placed in its ZIPs
            kept = [r for r in cands if in_zips(r, self.zips)]
            if len(kept) < len(cands):
                c["outside_zips"] += len(cands) - len(kept)
            cands = kept
        cands.sort(key=partner_priority)
        c["candidates"] = len(cands)
        built: list[dict[str, Any]] = []
        for row in cands:
            email = str(row.get("email") or "").strip().lower()
            city, state = market_parts(row.get("market"))
            if irp.is_signed_only(row) or str(row.get("outreach_class") or "").strip().upper() == irp.SIGNED:
                c["signed_deals_only"] += 1
            elif self.stops.row_stopped(row):
                c["stop_list"] += 1
            elif self.stops.email_bounced(email):
                c["bounced"] += 1
            elif cold_guard.risky_address(email):
                c["risky_address"] += 1
            elif why := stored_problem(row, "email"):
                c[why] += 1                                     # e.g. an address Tavily found while the switch was on, now off
            elif email in queued:
                c["already_queued"] += 1
            elif not state:
                c["no_state"] += 1
            elif state in na.NEVER_NJ or state in rules.blocked:
                c["blocked_state"] += 1
            else:
                person, company = irp.split_contact(row_name(row))
                phone = phone_of(row.get("phone"))
                b = {"contact_name": person, "company": company or ("" if person else row_name(row)), "market": city, "state": state,
                     "to": email, "email": email, "email_verdict": ev.SAFE, "priority": partner_priority(row)}
                phone_why = stored_problem(row, "phone") if phone else None
                if phone_why:
                    c[f"phone_left_out:{phone_why}"] += 1       # the note still goes to the address; the number stays off the item
                elif phone:
                    b["phone"] = na.gv.fmt_phone(phone)
                try:
                    item = fls.build_partner_item(b, source=SOURCE, now=self.now)
                except Exception as exc:                        # noqa: BLE001
                    self.errors[f"build_partner_item:{type(exc).__name__}"] += 1
                    c["build_error"] += 1
                    continue
                item, problem = irp.clean_item(item, to=email, kind="partner")
                if problem:
                    c[problem] += 1
                    continue
                item["email_verdict"] = ev.SAFE
                queued.add(email)
                built.append(item)
        eligible: list[dict[str, Any]] = []
        for item, code in zip(built, self.judge(fls, built)):
            if code is None or code == "time_of_day":
                eligible.append(item)
            else:
                c[code] += 1
        if len(eligible) > self.opts.limit:
            c["over_limit"] += len(eligible) - self.opts.limit
            eligible = eligible[:self.opts.limit]
        c["eligible"] = len(eligible)
        if not eligible:
            return
        if self.dry:
            c["would_append"] = len(eligible)
            return
        try:
            res = fls.append_items(eligible, queue="partners", hold=False)
        except Exception as exc:                                # noqa: BLE001 - e.g. the queue lock timed out: the next run tries again
            self.errors[f"append_items:{type(exc).__name__}"] += 1
            return
        added = res.get("added") if isinstance(res, dict) else None
        c["appended"] += int(added if isinstance(added, (int, float)) else len(eligible))
        if isinstance(res, dict) and res.get("skipped_dupes"):
            c["already_queued"] += int(res["skipped_dupes"])

    def judge(self, fls: Any, items: list[dict[str, Any]]) -> list[str | None]:
        """The sender's own refusal() per item, offline (free_lead_sourcing.check_items): None = nothing refused, "time_of_day" = only the
        hour (the pre-send gate then runs here, the way the importer runs it), any other code = not appended."""
        if not items:
            return []
        try:
            results = list(fls.check_items(items, track="partner", live=False))
        except Exception as exc:                                # noqa: BLE001 - nothing is appended on a failed check
            self.errors[f"check_items:{type(exc).__name__}"] += 1
            return ["check_failed"] * len(items)
        if len(results) != len(items):
            self.errors["check_items:wrong_length"] += 1
            return ["check_failed"] * len(items)
        out: list[str | None] = []
        for item, res in zip(items, results):
            refusal = res[1] if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], dict) else res
            probe = {**item, "track": "partner"}
            code = irp.refusal_code(probe, refusal)
            if code == "time_of_day":
                code = irp.refusal_code(probe, irp.gate_after_time_hold(probe, partner=True, live=False)) or code
            out.append(code)
        return out

    # -- the write -------------------------------------------------------------------------------------------------------------------
    def commit(self, fills: list[tuple[tuple[str, str], Any]], new_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Under the locks: re-read the registry and the stop list, apply every planned change judged again, write once (atomic, mode 600),
        then the retry ledger. Returns the registry rows as written."""
        path = irp.registry_path()
        upgraded: list[dict[str, str]] = []
        with registry_lock():
            doc = irp.load_registry(path)
            rows = doc["buyers"]
            applied = apply_planned(rows, fills, new_rows, Stops.load(), self.now_iso, upgraded)
            self.count_applied(applied)
            if applied["filled_email"] or applied["filled_phone"] or applied["added_rows"]:
                irp.write_private_json(path, {**doc, "buyers": rows, "updated_at": self.now_iso})
                self.upgraded = upgraded                        # written: these buyers are e-mailable now
            if self.marks or self.manual:
                ledger = read_ledger_doc(ledger_path())
                ledger["rows"].update(self.marks)
                if self.manual:
                    ledger["manual_apply_at"] = self.now_iso     # the operator's own --apply run (the refill hook never sets it)
                irp.write_private_json(ledger_path(), {**ledger, "updated_at": self.now_iso})
        self.mark_sms_upgraded()                                # after the registry write and outside its lock
        return rows

    def mark_sms_upgraded(self) -> None:
        """Every buyer this run made e-mailable: free_lead_sourcing.sms_queue_mark_upgraded(phone, email, name), so the operator never
        texts a buyer who is about to get an e-mail."""
        if not self.upgraded:
            return
        fls = irp.engine_module("free_lead_sourcing")
        fn = getattr(fls, "sms_queue_mark_upgraded", None) if fls is not None else None
        if not callable(fn):
            self.errors["sms_queue_mark_upgraded_unavailable"] = 1
            return
        for keys in self.upgraded:
            call = supported(fn, {"phone": keys.get("phone") or None, "email": keys.get("email") or None, "name": keys.get("name") or None,
                                  "reason": "upgraded_to_email", "now": self.now})
            try:
                n = fn(**call)
            except Exception as exc:                            # noqa: BLE001 - the registry is written; the text is left to the operator
                self.errors[f"sms_queue_mark_upgraded:{type(exc).__name__}"] += 1
                continue
            self.reg["sms_rows_upgraded"] += int(n) if isinstance(n, int) and not isinstance(n, bool) else 0

    def count_applied(self, applied: Counter) -> None:
        for code, n in applied.items():
            if code in ("filled_email", "filled_phone"):
                self.reg[code] += n
            elif code == "added_rows":
                self.disc["new_rows"] += n
            else:
                self.reg[f"at_write:{code}"] += n

    def run(self) -> dict[str, Any]:
        opts = self.opts
        self.stops = Stops.load()
        path = irp.registry_path()
        rows = irp.load_registry(path)["buyers"]
        self.reg["rows"] = len(rows)
        self.reg["missing_email_before"] = sum(1 for r in rows if not usable_email(r))
        self.reg["missing_phone_before"] = sum(1 for r in rows if not phone_of(r.get("phone")))
        fills: list[tuple[tuple[str, str], Any]] = []
        new_rows: list[dict[str, Any]] = []
        if opts.registry or opts.discover:
            self.ledger = read_ledger(ledger_path())
            self.ce = self.module("contact_enrichment")
            if self.ce is not None:
                self.budget_before = self.budget()
                if opts.registry:
                    fills = self.registry_pass(rows)
                if opts.discover:
                    new_rows = self.discover_pass(rows, fills)
                self.budget_after = self.budget()
        if self.dry:
            after = copy.deepcopy(rows)
            self.count_applied(apply_planned(after, fills, new_rows, self.stops, self.now_iso))
        elif fills or new_rows or self.marks or self.manual:
            after = self.commit(fills, new_rows)
        else:
            after = rows
        self.reg["missing_email_after"] = sum(1 for r in after if not usable_email(r))
        self.reg["missing_phone_after"] = sum(1 for r in after if not phone_of(r.get("phone")))
        if opts.partners:
            self.partners_pass(after)
        return self.summary()

    def summary(self) -> dict[str, Any]:
        o = self.opts
        out = {"at": self.now.astimezone(ET).isoformat(timespec="seconds"), "dry_run": self.dry, "limit": o.limit, "force": o.force,
               "source": str(o.source or ""), "manual_apply_recorded": self.manual,
               "modes": [m for m, on in (("registry", o.registry), ("discover", o.discover), ("partners", o.partners)) if on],
               "registry": dict(self.reg), "discover": dict(self.disc), "partners": dict(self.part), "searches": self.searches,
               "spent": {k: round(v, 4) for k, v in self.spent.items()}, "provider_reasons": dict(self.reasons),
               "discover_sources": dict(self.discover_sources), "budget_before": numbers_only(self.budget_before) or {},
               "budget_after": numbers_only(self.budget_after) or {}, "errors": dict(self.errors)}
        if self.zips is not None:
            out["zips"] = sorted(self.zips)                     # ZIP codes only: the filter this run was asked for
        return out


def sync_detroit_leaderboard_buyers(
    now: datetime | None = None,
    *,
    limit: int = 30,
    refresh: bool = False,
    dry: bool = False,
    registry_path: Path | None = None,
    csv_path: Path | None = None,
) -> dict[str, Any]:
    """Read/run scripts/detroit_buyer_leaderboard.py ($0 open data) and merge repeat Detroit LLC cash buyers into verified_buyers.json."""
    now = now or datetime.now(ET)
    det_dir = ROOT / "data" / "detroit"
    found = sorted(det_dir.glob("buyer_leaderboard_*.csv")) if det_dir.is_dir() else []
    target_csv = Path(csv_path) if csv_path else (found[-1] if found else None)
    need_run = refresh or target_csv is None or (now.timestamp() - target_csv.stat().st_mtime > 7 * 86400)
    err = ""
    if need_run and not dry and csv_path is None:
        try:
            import detroit_buyer_leaderboard as lb
            lb.main(["--run", "--top", str(limit), *(["--refresh"] if refresh else [])])
            found = sorted(det_dir.glob("buyer_leaderboard_*.csv")) if det_dir.is_dir() else []
            target_csv = found[-1] if found else None
        except SystemExit:
            found = sorted(det_dir.glob("buyer_leaderboard_*.csv")) if det_dir.is_dir() else []
            target_csv = found[-1] if found else None
        except Exception as exc:  # noqa: BLE001
            err = f"leaderboard:{type(exc).__name__}"
    if target_csv is None or not target_csv.exists():
        return {"added": 0, "total_leaderboard": 0, "error": err or "no_leaderboard_csv"}
    import csv as _csv
    with target_csv.open(newline="", encoding="utf-8-sig") as fh:
        lb_rows = [dict(r) for r in _csv.DictReader(fh)]
    if not lb_rows:
        return {"added": 0, "total_leaderboard": 0, "csv_path": str(target_csv)}
    stops = Stops.load()
    reg_file = Path(registry_path) if registry_path else irp.registry_path()
    candidates: list[dict[str, Any]] = []
    for r in lb_rows[:max(limit, len(lb_rows))]:
        entity = " ".join(str(r.get("entity") or "").split())
        if entity_problem(entity):
            continue
        try:
            buys = int(float(r.get("buys") or 0))
        except (TypeError, ValueError):
            buys = 0
        if buys < 2:
            continue
        zips = []
        for part in str(r.get("top_zips") or "").split(";"):
            z = part.split(":", 1)[0].strip()
            if re.fullmatch(r"\d{5}", z) and z not in zips:
                zips.append(z)
        lo = _num(r.get("min"))
        hi = _num(r.get("max"))
        band = f" (${int(lo):,}-${int(hi):,})" if lo and hi else ""
        box = (f"Detroit ZIPs {', '.join(zips[:4])}{band}; {buys} recorded Detroit cash purchases"
               if zips else f"Detroit houses{band}; {buys} recorded Detroit cash purchases")
        candidates.append({
            "name": entity, "company": entity, "role": DISCOVER_ROLE, "market": "Detroit, MI",
            "zips": zips[:MAX_BOX_ZIPS], "box": box, "box_source": "public_record",
            "purchases": buys, "last_purchase": str(r.get("latest_buy") or ""),
            "price_min": lo, "price_max": hi, "email": "", "phone": "",
            "email_verdict": "", "source": "public_record:detroit_buyer_leaderboard",
            "outreach_class": irp.STANDARD, "added_at": now.astimezone(timezone.utc).isoformat()[:10],
        })
    if dry:
        return {"added": 0, "candidates": len(candidates), "total_leaderboard": len(lb_rows), "csv_path": str(target_csv)}
    added = 0
    with registry_lock():
        existing = irp.load_registry(reg_file)
        if not isinstance(existing, dict) or not isinstance(existing.get("buyers"), list):
            existing = {"buyers": []}
        rows = existing["buyers"]
        names = registry_name_keys(rows)
        for c in candidates:
            k = name_key(c["name"])
            if not k or k in names or stops.row_stopped(c):
                continue
            rows.append(c)
            names.add(k)
            added += 1
        if added:
            existing["updated_at"] = now.astimezone(timezone.utc).isoformat()
            irp.write_private_json(reg_file, existing)
    return {"added": added, "total_leaderboard": len(lb_rows), "csv_path": str(target_csv), **({"error": err} if err else {})}


def run_enrichment(opts: Options) -> dict[str, Any]:
    enricher = Enricher(opts)
    out = enricher.run()
    out["missing_module"] = enricher.missing_module
    return out


# -- the command line ----------------------------------------------------------------------------------------------------------------------
def options_from(args: argparse.Namespace) -> Options:
    """Every input checked before anything is searched or written."""
    if not (args.registry or args.discover or args.partners):
        raise InputError("pick at least one of --registry, --discover, --partners")
    if args.limit < 0:
        raise InputError("--limit must be 0 or more")
    if args.since_days < 1 or args.min_purchases < 1:
        raise InputError("--since-days and --min-purchases must be 1 or more")
    markets = [m.strip().lower() for m in args.markets or [] if m.strip()]
    if any(not re.fullmatch(r"[a-z][a-z0-9_ -]{1,40}", m) for m in markets):
        raise InputError("--markets takes market keys such as cincinnati or columbus")
    zips = [z.strip() for z in getattr(args, "zips", None) or [] if z.strip()]
    if any(not re.fullmatch(r"\d{5}", z) for z in zips):
        raise InputError("--zips takes 5-digit ZIP codes such as 43206 43205")
    return Options(registry=args.registry, discover=args.discover, partners=args.partners, apply=args.apply, limit=args.limit,
                   force=args.force, markets=markets or None, since_days=args.since_days, min_purchases=args.min_purchases,
                   now=irp._when(args.now), zips=tuple(dict.fromkeys(zips)))


def summary_lines(s: dict[str, Any]) -> list[str]:
    """The run as a short report: counts and reason codes only."""
    def codes(d: dict[str, Any], skip: tuple[str, ...] = ()) -> str:
        items = [(k, v) for k, v in d.items() if k not in skip]
        return ", ".join(f"{k} {v}" for k, v in sorted(items, key=lambda kv: (-kv[1], kv[0]))) or "none"

    mode = " (dry run: no paid call, nothing written)" if s["dry_run"] else ""
    reg, disc, part = s["registry"], s["discover"], s["partners"]
    lines = [f"Buyer enrichment {s['at'][:16].replace('T', ' ')} ET{mode}: {', '.join(s['modes'])}; limit {s['limit']}, searches {s['searches']}"
             + (f"; ZIPs {' '.join(s['zips']) or 'none valid'}" if "zips" in s else "")]
    if "registry" in s["modes"]:
        lines.append(f"  registry: {reg.get('rows', 0)} rows; missing a usable e-mail {reg.get('missing_email_before', 0)} -> "
                     f"{reg.get('missing_email_after', 0)}, missing a phone {reg.get('missing_phone_before', 0)} -> {reg.get('missing_phone_after', 0)}")
        lines.append("    " + codes(reg, ("rows", "missing_email_before", "missing_email_after", "missing_phone_before", "missing_phone_after")))
    if "discover" in s["modes"]:
        lines.append(f"  discover: {codes(disc)}")
        if s["discover_sources"]:
            lines.append("    sources: " + ", ".join(f"{k} {v}" for k, v in sorted(s["discover_sources"].items())))
    if "partners" in s["modes"]:
        lines.append(f"  partners: {codes(part)}")
    if s["spent"]:
        lines.append(f"  spent: {codes(s['spent'])}")
    if s["provider_reasons"]:
        lines.append(f"  provider reasons: {codes(s['provider_reasons'])}")
    if s["errors"]:
        lines.append(f"  errors: {codes(s['errors'])}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fill the buyer registry's missing contacts and add repeat cash buyers from public records (sends nothing)")
    ap.add_argument("--registry", action="store_true", help="search a SAFE e-mail / missing phone for registry rows that have none")
    ap.add_argument("--discover", action="store_true", help="add repeat cash-buyer companies from public records (SAFE e-mail or a phone)")
    ap.add_argument("--partners", action="store_true", help="queue newly SAFE buyers as partner notes (the sender's refusal() first)")
    ap.add_argument("--apply", action="store_true", help="write (the default is a dry run: no paid call, nothing written)")
    ap.add_argument("--limit", type=int, default=DEFAULT_LIMIT, metavar="N", help="contact searches and partner items at most (%(default)s)")
    ap.add_argument("--force", action="store_true", help=f"search again rows searched in the last {RETRY_DAYS} days")
    ap.add_argument("--markets", nargs="+", metavar="KEY", help="discovery: only these market keys (cincinnati columbus ...)")
    ap.add_argument("--zips", nargs="+", metavar="ZIP", help="every pass: only buyers placed in these 5-digit ZIPs (a buyer blitz)")
    ap.add_argument("--since-days", type=int, default=365, metavar="N", help="discovery: purchases recorded in the last N days (%(default)s)")
    ap.add_argument("--min-purchases", type=int, default=2, metavar="N", help="discovery: at least N recorded purchases (%(default)s)")
    ap.add_argument("--now", metavar="ISO", help="the run's clock (Eastern when no zone is given)")
    ap.add_argument("--json", action="store_true", help="print counts and reason codes as JSON")
    args = ap.parse_args(argv)
    from core.config import load_dotenv
    load_dotenv()                                               # the providers' keys (never printed); the environment wins
    try:
        summary = run_enrichment(options_from(args))
    except (irp.InputError, irp.RegistryError, TimeoutError) as exc:
        print(f"enrich_buyers: {exc}", file=sys.stderr)
        return 2
    missing = summary.pop("missing_module")
    print(json.dumps(summary, indent=1, sort_keys=True) if args.json else "\n".join(summary_lines(summary)))
    return 3 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
