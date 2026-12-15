"""Contact enrichment (2026-12-03): a verified business e-mail, and a phone printed on an allowed page, for a listing agent
(find_agent_email) or a cash-buyer company (find_company_contact). Nothing here sends, queues or texts: callers route the result
(engine.free_lead_sourcing.route_contact, scripts/enrich_buyers.py), and the sender re-checks every gate before any e-mail goes.

The waterfall stops as soon as it has what the caller asked for (a SAFE_TO_EMAIL address, and a phone when one is wanted):
  1. Hunter: the e-mail finder (the full name with the office's or company's own e-mail domain, else the brokerage / company name) and,
     for a known domain, the domain search. Only an address Hunter SAW on a public page is used (free_lead_sourcing.hunter_acceptable:
     provenance "found", a source, a score of 70+), and only when one of those pages is on an allowed domain. Never a pattern guess.
     No search by the brokerage's name when the caller excluded a domain carrying that name or brand ("brokerage_domain_excluded"):
     Hunter would resolve the name to that very domain and bill a find that can only be dropped.
  2. One Serper (Google) search: the result titles and snippets, from allowed domains only.
  3. One Tavily search, only when Serper's budget is spent, Serper is unavailable or it returned nothing usable at all. Listing agents
     only unless CONTACT_ENRICHMENT_TAVILY_COMPANIES=on: Tavily's terms (s. 3.2(xiv), as read by the 2026-12-03 research) bar using
     it for materials "used primarily for ... unsolicited marketing proposals", which a buyer pitch is; an inquiry about an agent's own
     public listing answers that listing.
  4. At most MAX_PAGES result pages on an allowed SITE (the listing office's or brokerage's own site, the agent's own site, the company's
     own site; for a company with a known domain and no result page on it, its home page), each one checked with
     engine.public_data_enricher.robots_ok (the strict policy) BEFORE Jina Reader, else Firecrawl, is asked to fetch it on our behalf.
     E-mails anywhere on the page; phones only near the person's or company's name, never a fax, toll-free or (for a person) office line.
  5. Every candidate goes through engine.email_verifier (four providers, 30-day cache). SAFE_TO_EMAIL wins; a catch-all / unverified /
     invalid candidate is returned with that verdict, never as SAFE, so the caller can text, wait or quarantine. A custom domain already
     seen accepting every address (in this lookup, the verifier's cache or Hunter's accept_all) is not verified again: catch-all is a
     property of the domain, and verifier credits are scarce. At most MAX_VERIFY verifications a lookup; while a page of step 4 may still
     be read, the last one is kept for it (a search snippet's candidate waits, and gets it after the pages if nothing better came), and
     once none is left no page is fetched for an e-mail alone (nothing on it could be verified: "verify_cap").

Whose address it is:
  * A person (an agent, or a named person of a company): the local part spells the FULL name (free_lead_sourcing.name_local_match) and
    the domain is free webmail, the listing office's own e-mail domain (office_domain_match), a domain carrying the brokerage's name or
    brand (engine.presend_gate.brokerage_email, the check the sender runs too), or the agent's own site when its page names the brokerage.
    A webmail address read from a search snippet counts only when that same result names the brokerage or the city (a namesake's
    address otherwise).
  * A company: an address on the company's own domain (given, or a search result whose host AND title carry the company's name, and its
    city / state when given), or free webmail printed on the company's own site. Names that don't read as an organization are refused
    without a domain: this is never a lookup of a private person.
  * Never a role inbox, relay or retired domain (engine.cold_guard.risky_address), and nothing from, or evidenced only on, a people-search
    site, a contact-data broker, a real-estate portal or a social network (DENIED_DOMAINS), not even a search snippet. The one carve-out is
    an address ON a portal that is also a brokerage (BROKERAGE_PORTALS: a Redfin agent's own @redfin.com address), and only when it was
    seen on an allowed page: that portal's own pages are still never read.

Money: every paid call is claimed BEFORE it is made in the shared ledger (free_lead_sourcing.claim, state/lead_sourcing_cache.db) under the
monthly caps of config/pilot_policy.yaml `budgets:` (DEFAULT_CAPS when a key is missing, never above HARD_CAPS); a provider's own
remaining-credit answer (Hunter /account, Tavily /usage, Firecrawl /team/credit-usage: free reads, kept one hour, less our own calls since)
stops a call the account can't pay for. Jina has no balance endpoint: its tokens are metered from each answer (ledger table `meter`).
Every query and page answer is cached 30 days (free_lead_sourcing._cached / _store; Hunter and Serper share discover_email's keys).
dry=True makes no network call, no claim and no write: cached answers only. No key ever reaches a return value, the cache or a log.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

import requests

from core.text import PHONE_RE, is_fax_label, normalize_phone
from engine import email_verifier as ev
from engine import free_lead_sourcing as fls

SAFE, CATCH_ALL, INVALID, FAIL_CLOSED = ev.SAFE, ev.CATCH_ALL, ev.INVALID, ev.FAIL_CLOSED
SOURCES: tuple[str, ...] = ("hunter", "serper", "tavily", "jina", "firecrawl")
KEY_ENV = {"hunter": "HUNTER_API_KEY", "serper": "SERPER_API_KEY", "tavily": "TAVILY_API_KEY", "jina": "JINA_API_KEY",
           "firecrawl": "FIRECRAWL_API_KEY"}

TAVILY_SEARCH = "https://api.tavily.com/search"
TAVILY_USAGE = "https://api.tavily.com/usage"
JINA_READER = "https://r.jina.ai/"
FIRECRAWL_SCRAPE = "https://api.firecrawl.dev/v2/scrape"
FIRECRAWL_CREDITS = "https://api.firecrawl.dev/v2/team/credit-usage"

DEFAULT_CAPS = {"tavily": 200, "jina": 300, "firecrawl": 200}     # calls a month when config/pilot_policy.yaml names none
HARD_CAPS = {"tavily": 900, "jina": 2_000, "firecrawl": 900}     # never more, whatever the file says (free tiers 1,000 / 10M tokens / 1,000)
JINA_TOKENS_DEFAULT = 2_000_000                                   # Jina tokens a month (the key's 10M tokens are a one-time grant)
JINA_TOKENS_HARD = 9_000_000
CREDIT_RESERVE = {"hunter": 0.0, "tavily": 5.0, "firecrawl": 5.0}  # credits left untouched (engine/ceo_research_tools.py shares the accounts)
CREDIT_TTL_DAYS = 1 / 24                                            # a provider's remaining-credit answer is reused for one hour
VERIFIER_CREDITS = ("emailable", "millionverifier")                # verifier balances budget_status reports (engine.email_verifier)
MAX_VERIFY = 3              # verifier calls per lookup
MAX_PAGES = 2               # pages Jina / Firecrawl are asked to fetch per lookup
MAX_ROBOTS = 4              # robots.txt checks per lookup (a refused page costs a check, never a fetch)
MAX_PAGE_CHARS = 60_000     # page text kept in the cache
# Firecrawl's default proxy ("auto") retries a failed fetch through its "enhanced" proxies, made "for scraping sites with advanced anti-bot
# solutions" (its v2 scrape reference, read 2026-12-04). A site that refuses automated reads is never fetched around (CLAUDE.md: pivot,
# never evade), so only the basic proxy is ever asked for. Jina Reader never circumvents anti-bot systems (its FAQ) and takes no proxy header.
FIRECRAWL_PROXY = "basic"
REFUSED_STATUSES = frozenset({401, 403, 429, 451})   # the SITE's answer to a reader: a refusal, never retried through the other reader
HOST_REFUSED_DAYS = 7       # a site that refused a reader is not asked again (by any lookup) for this long
NAME_WINDOW = 350           # characters either side of a name in which a phone counts as that person's / company's
CALL_SECONDS = 120.0        # one lookup's wall-clock budget
MIN_STEP_SECONDS = 4.0      # a network step needs this much of it left
TOLL_FREE = frozenset({"800", "833", "844", "855", "866", "877", "888"})
TAVILY_FOR_AGENTS = True
GEMINI_SEARCH_FALLBACK = os.environ.get("CONTACT_GEMINI_GROUNDING", "on").strip().lower() not in ("0", "off", "false", "no")
DIRECT_HTTPX_FALLBACK = os.environ.get("CONTACT_DIRECT_HTTPX", "on").strip().lower() not in ("0", "off", "false", "no")
CLOCK: Callable[[], float] = time.monotonic

# -- where nothing is read from ---------------------------------------------------------------------------------------------------------
PEOPLE_SEARCH = frozenset({
    "truepeoplesearch.com", "fastpeoplesearch.com", "cyberbackgroundchecks.com", "whitepages.com", "spokeo.com", "beenverified.com",
    "radaris.com", "peoplefinders.com", "intelius.com", "instantcheckmate.com", "truthfinder.com", "mylife.com", "peoplelooker.com",
    "thatsthem.com", "nuwber.com", "clustrmaps.com", "usphonebook.com", "searchpeoplefree.com", "fastbackgroundcheck.com",
    "advancedbackgroundchecks.com", "smartbackgroundchecks.com", "peoplesearchnow.com", "411.com", "addresses.com", "anywho.com",
    "zabasearch.com", "peekyou.com", "neighbor.report", "familytreenow.com", "ussearch.com", "checkpeople.com", "officialusa.com",
    "idcrawl.com", "voterrecords.com", "socialcatfish.com", "publicrecordsnow.com"})
DATA_BROKERS = frozenset({
    "zoominfo.com", "rocketreach.co", "apollo.io", "lusha.com", "signalhire.com", "contactout.com", "seamless.ai", "datanyze.com",
    "leadiq.com", "adapt.io", "kaspr.io", "uplead.com", "snov.io", "voilanorbert.com", "anymailfinder.com", "skrapp.io", "getprospect.com",
    "clearbit.com", "aeroleads.com", "salesintel.io"})
PORTALS = frozenset({
    "zillow.com", "zillowstatic.com", "trulia.com", "hotpads.com", "streeteasy.com", "redfin.com", "realtor.com", "move.com", "homes.com",
    "homesnap.com", "apartments.com", "loopnet.com", "crexi.com", "movoto.com", "estately.com", "rockethomes.com", "auction.com", "xome.com",
    "hubzu.com", "realtytrac.com", "foreclosure.com", "homefinder.com", "har.com", "fastexpert.com", "homelight.com", "opendoor.com",
    "offerpad.com", "point2homes.com", "landwatch.com", "land.com", "showingtime.com", "zumper.com", "rent.com", "rentals.com",
    "realtyhop.com", "propertyshark.com", "remine.com", "agentpronto.com", "upnest.com", "ratemyagent.com"})
SOCIAL = frozenset({
    "linkedin.com", "facebook.com", "fb.com", "instagram.com", "x.com", "twitter.com", "tiktok.com", "youtube.com", "pinterest.com",
    "threads.net", "nextdoor.com", "reddit.com", "tumblr.com", "snapchat.com", "bsky.app", "yelp.com"})
DENIED_DOMAINS: frozenset[str] = PEOPLE_SEARCH | DATA_BROKERS | PORTALS | SOCIAL
# A portal that is also a licensed brokerage: its pages are never read, but its own agents' addresses live on its domain (the sender's
# brand table, engine.presend_gate.BRANDS, accepts them). Such an address still needs its evidence on an allowed page.
BROKERAGE_PORTALS = frozenset({"redfin.com"})
QUERY_EXCLUDES = ("zillow.com", "realtor.com", "redfin.com", "homes.com", "trulia.com", "linkedin.com", "facebook.com", "instagram.com")
TAVILY_EXCLUDES: tuple[str, ...] = tuple(sorted(DENIED_DOMAINS))[:150]      # Tavily takes up to 150 excluded domains

_ACTION_LINK = re.compile(r"(?i)unsubscribe|opt-?out|/log-?in\b|/sign-?in\b|/register\b|/cart\b|/checkout\b|token=|/track|/click")
_PRIVATE_SUFFIX = (".local", ".internal", ".localhost", ".lan", ".intranet")
_FILE_TLDS = frozenset({"png", "jpg", "jpeg", "gif", "svg", "webp", "css", "js", "pdf", "ico"})
_LEGAL_WORDS = frozenset({"llc", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "limited", "lp", "llp", "lllp",
                          "pllc", "plc", "the", "and", "of"})
_GENERIC_WORDS = frozenset({"capital", "home", "homes", "house", "houses", "property", "properties", "investment", "investments", "investor",
                            "investors", "invest", "group", "holding", "holdings", "realty", "real", "estate", "partners", "partner",
                            "ventures", "venture", "enterprises", "enterprise", "solutions", "buyers", "buyer", "development", "developers",
                            "management", "rental", "rentals", "equity", "acquisitions", "acquisition", "cash", "fund", "funding", "assets",
                            "residential", "builders", "construction", "services", "trust", "us", "usa", "national", "american",
                            "renovations", "rehab", "global", "international"})
_ORG_WORDS = re.compile(r"(?i)\b(?:llc|l\.l\.c|inc|incorporated|corp|corporation|co|company|ltd|limited|lp|llp|lllp|pllc|plc|properties|"
                        r"property|holdings?|investments?|investors?|invest|realty|real estate|ventures?|enterprises?|partners|partnership|"
                        r"group|capital|homes|management|fund|funding|associates|development|developers?|acquisitions?|equity|rentals?|"
                        r"assets?|residential|builders?|construction|solutions|services|buyers|housing|renovations?|rehab)\b")
_MOBILE_BEFORE = re.compile(r"(?i)(?:\b(?:cell|mobile|mob|direct|text|sms)\b[^0-9]{0,6}|(?:^|[\s|(\[,;/])[mcd]\s*[:.)\]]\s*)$")
_OFFICE_BEFORE = re.compile(r"(?i)(?:\b(?:office|main|brokerage|front desk|reception|toll[- ]?free)\b[^0-9]{0,6}|(?:^|[\s|(\[,;/])o\s*[:.)\]]\s*)$")
_FAX_BEFORE = re.compile(r"(?i)(?:^|[\s|(\[,;/])f\s*[:.)\]]?\s*$")
_MOBILE_AFTER = re.compile(r"(?i)^\s*[(\[]\s*(?:c|m|cell|mobile|direct|text)\s*[)\]]")
_OFFICE_AFTER = re.compile(r"(?i)^\s*[(\[]\s*(?:o|office|main)\s*[)\]]")
# "555-0101 (fax)" / "555-0101 fax" label the number before them; "555-0100 Fax: 555-0101" labels the NEXT number, not this one
_FAX_AFTER = re.compile(r"(?i)^\s*(?:[(\[]\s*(?:fax|facsimile|f)\s*[)\]]|(?:fax|facsimile)\b(?!\s*[:#.]?\s*[\d(+]))")
_STATE_NAMES = {
    "AL": "alabama", "AK": "alaska", "AZ": "arizona", "AR": "arkansas", "CA": "california", "CO": "colorado", "CT": "connecticut",
    "DE": "delaware", "DC": "district of columbia", "FL": "florida", "GA": "georgia", "HI": "hawaii", "ID": "idaho", "IL": "illinois",
    "IN": "indiana", "IA": "iowa", "KS": "kansas", "KY": "kentucky", "LA": "louisiana", "ME": "maine", "MD": "maryland",
    "MA": "massachusetts", "MI": "michigan", "MN": "minnesota", "MS": "mississippi", "MO": "missouri", "MT": "montana", "NE": "nebraska",
    "NV": "nevada", "NH": "new hampshire", "NJ": "new jersey", "NM": "new mexico", "NY": "new york", "NC": "north carolina",
    "ND": "north dakota", "OH": "ohio", "OK": "oklahoma", "OR": "oregon", "PA": "pennsylvania", "RI": "rhode island",
    "SC": "south carolina", "SD": "south dakota", "TN": "tennessee", "TX": "texas", "UT": "utah", "VT": "vermont", "VA": "virginia",
    "WA": "washington", "WV": "west virginia", "WI": "wisconsin", "WY": "wyoming"}


# ======================================================================================================================================
# domains, URLs, addresses
# ======================================================================================================================================
def host_of(url: Any) -> str:
    try:
        host = urlsplit(str(url or "").strip()).hostname or ""
    except ValueError:
        return ""
    return host.lower().rstrip(".")


def denied_host(host: Any) -> bool:
    """Is this host (or e-mail domain) a people-search site, a contact-data broker, a real-estate portal or a social network?"""
    h = str(host or "").strip().lower().rstrip(".")
    h = h.rsplit("@", 1)[-1]
    return bool(h) and any(h == d or h.endswith("." + d) for d in DENIED_DOMAINS)


def denied_address_domain(domain: Any) -> bool:
    """May no address on this domain be used? Every denied domain except a brokerage's own (BROKERAGE_PORTALS)."""
    d = fls._clean_domain(domain)
    return denied_host(d) and not any(d == p or d.endswith("." + p) for p in BROKERAGE_PORTALS)


def url_problem(url: Any) -> str | None:
    """Why this URL is never fetched, nor read as evidence (None = it may be): not a public http(s) address, a raw IP, a private host, a
    denied domain, or a link that would act for us (unsubscribe, sign-in, tracking)."""
    text = str(url or "").strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return "unreadable"
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in ("http", "https") or "." not in host or parts.username or parts.password:
        return "not_public_web"
    try:
        ipaddress.ip_address(host)
        return "raw_ip"
    except ValueError:
        pass
    if host.endswith(_PRIVATE_SUFFIX):
        return "private_host"
    if denied_host(host):
        return "denied_domain"
    if _ACTION_LINK.search(text):
        return "action_link"
    return None


def base_domain(host: Any) -> str:
    """'www.agents.samplecrest.test' -> 'samplecrest.test' (the last two labels; three for a 'co.uk'-style ending)."""
    h = fls._clean_domain(host)
    parts = [p for p in h.split(".") if p]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "net", "org"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else h


def _label(host: Any) -> str:
    """The registrable label's letters and digits: 'www.quinn-sample-homes.test' -> 'quinnsamplehomes'."""
    return re.sub(r"[^a-z0-9]", "", base_domain(host).split(".")[0])


def _split(email: Any) -> tuple[str, str]:
    local, _, dom = str(email or "").strip().lower().rpartition("@")
    return local, dom


def _on(dom: str, domain: str) -> bool:
    return bool(domain) and (dom == domain or dom.endswith("." + domain))


def emails_in(text: Any) -> list[str]:
    """Addresses written in a text (a mailto: link included), lower-case, in order, without image / file names."""
    out: list[str] = []
    for m in fls._EMAIL_RE.finditer(str(text or "")):
        e = m.group(0).strip(".").lower()
        if e.rsplit(".", 1)[-1] in _FILE_TLDS or e in out:
            continue
        out.append(e)
    return out


def _syntax_problem(email: str) -> str | None:
    local, dom = _split(email)
    if not local or "." not in dom or dom.rsplit(".", 1)[-1] in _FILE_TLDS:
        return "syntax"
    from engine import cold_guard
    if cold_guard.risky_address(email):
        return "role_or_relay"
    if denied_address_domain(dom):
        return "denied_domain"
    return None


def brokerage_domain(dom: Any, brokerage: str | None, office_domain: str | None = None) -> bool:
    """Does this custom domain carry the brokerage's name or brand (or is it the office's own)? engine.presend_gate.brokerage_email, the
    same check the sender runs before a send; free webmail and denied address domains never count here."""
    d = fls._clean_domain(dom)
    if not d or not brokerage or d in fls._FREE_DOMAINS or denied_address_domain(d):
        return False
    from engine import presend_gate as pg
    return bool(pg.brokerage_email(f"x@{d}", {"name": str(brokerage), "email": fls._clean_domain(office_domain)})[0])


def person_email_problem(email: str, first: str, last: str, *, office_domain: str = "", brokerage: str = "", site_domain: str = "",
                         site_names_brokerage: bool = False) -> str | None:
    """Why this address is not the person's own (None = it is): the local part must spell the FULL name, and the domain must be free
    webmail, the office's own e-mail domain, a domain carrying the brokerage's name or brand, or the person's own site when that site's
    page names the brokerage. Role inboxes, relays and denied domains never."""
    why = _syntax_problem(email)
    if why:
        return why
    local, dom = _split(email)
    if not fls.name_local_match(local, first, last):
        return "not_their_name"
    if dom in fls._FREE_DOMAINS or fls.office_domain_match(dom, office_domain) or brokerage_domain(dom, brokerage, office_domain):
        return None
    if site_names_brokerage and _on(dom, site_domain):
        return None
    return "not_their_domain"


def company_email_problem(email: str, *, company_domain: str, on_company_site: bool = False) -> str | None:
    """Why this address is not the company's (None = it is): on the company's own domain, or free webmail the company's own site prints.
    Role inboxes, relays and denied domains never."""
    why = _syntax_problem(email)
    if why:
        return why
    _local, dom = _split(email)
    cdom = fls._clean_domain(company_domain)
    if cdom and cdom not in fls._FREE_DOMAINS and _on(dom, cdom):
        return None
    if dom in fls._FREE_DOMAINS and on_company_site:
        return None
    return "not_the_company"


def agent_site_kind(url: str, first: str, last: str, *, office_domain: str = "", brokerage: str = "") -> str | None:
    """'office' (the listing office's own domain), 'brokerage' (a domain carrying the brokerage's name or brand) or 'agent_site' (a domain
    spelling the agent's full name); None = not a site whose pages are fetched for this agent."""
    if url_problem(url):
        return None
    host = host_of(url)
    if base_domain(host) in fls._FREE_DOMAINS:
        return None
    if office_domain and fls.office_domain_match(host, office_domain):
        return "office"
    if brokerage_domain(base_domain(host), brokerage, office_domain):
        return "brokerage"
    f, l = fls._letters(first), fls._letters(last)
    label = _label(host)
    if len(f + l) >= 6 and (f + l in label or l + f in label):
        return "agent_site"
    return None


def domain_param(domain: Any) -> str:
    """A caller's office / company domain as one the waterfall may use ("" = none): never free webmail, a denied address domain or a
    non-public host. A brokerage portal's own domain (redfin.com) may name Hunter's search, though its pages are never read."""
    d = fls._clean_domain(domain)
    if not d or d in fls._FREE_DOMAINS or denied_address_domain(d):
        return ""
    return d if url_problem(f"https://{d}/") in (None, "denied_domain") else ""


def corroborated(text: Any, brokerage: str | None, city: str | None) -> bool:
    """Does a search result also name the agent's brokerage (one of its distinctive words) or city? A webmail address in a snippet is
    taken only then, so a namesake's address is not. True when neither is known."""
    from engine import presend_gate as pg
    words = [w for w in re.findall(r"[a-z0-9]+", str(brokerage or "").lower()) if len(w) >= 4 and w not in pg.STOP]
    if not words and not str(city or "").strip():
        return True
    t = " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) for w in words) or (
        bool(str(city or "").strip()) and names_place(t, city, None))


def company_tokens(company: Any) -> list[str]:
    """The company's name words without legal suffixes: 'Silvermoor Capital Partners, L.L.C.' -> ['silvermoor', 'capital', 'partners']."""
    text = re.sub(r"\bl\.?\s*l\.?\s*c\b\.?", " llc ", str(company or "").lower()).replace("&", " and ")
    return [w for w in re.findall(r"[a-z0-9]+", text) if w not in _LEGAL_WORDS and (len(w) >= 2 or w.isdigit())]


def looks_like_organization(name: Any) -> bool:
    """A corporate suffix or a business word (LLC, Inc, Properties, Capital, Homes, Buyers ...): a bare person's name is not one."""
    return bool(_ORG_WORDS.search(str(name or "")))


def name_shaped(company: Any) -> bool:
    """Could this company's name be a person's name with a legal suffix ("QUINN SAMPLE LLC": single-member LLCs are often named after their
    owner)? Two to four plain words once the legal words are dropped, none of them a business word or a number. Such a name is searched
    for, and its site recognized, only in its recorded legal form (formal_name_in): never as the bare name, which is a person's."""
    toks = company_tokens(company)
    return 2 <= len(toks) <= 4 and all(t.isalpha() and t not in _GENERIC_WORDS and not _ORG_WORDS.fullmatch(t) for t in toks)


_CANON_FORM = {"incorporated": "inc", "corporation": "corp", "company": "co", "limited": "ltd"}
_LEGAL_FORMS = frozenset({"llc", "inc", "corp", "co", "ltd", "lp", "llp", "lllp", "pllc", "plc"})


def formal_name(text: Any) -> str:
    """Lower-case words with each spelling of a legal form written one way and a leading "the" dropped: 'The Quinn & Sample, L.L.C.' ->
    'quinn and sample llc'."""
    t = re.sub(r"\bl\.?\s*l\.?\s*c\b\.?", " llc ", str(text or "").lower()).replace("&", " and ")
    words = [_CANON_FORM.get(w, w) for w in re.findall(r"[a-z0-9]+", t)]
    if words[:1] == ["the"]:
        words = words[1:]
    return " ".join(words)


def formal_name_in(text: Any, company: Any) -> bool:
    """Does the text name the company as recorded, legal form included ("Quinn Sample LLC", "Quinn Sample, L.L.C.")? A person's own site or a
    namesake's ("Quinn Sample Realty") never does."""
    want = formal_name(company)
    if not any(w in _LEGAL_FORMS for w in want.split()):
        return False
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(want)}(?![a-z0-9])", formal_name(text)))


def _formal_display(company: Any) -> str:
    """The recorded name for a search query, legal form included: 'QUINN SAMPLE, L.L.C.' -> 'Quinn Sample LLC'."""
    upper = {"llc", "lp", "llp", "lllp", "pllc", "plc"}
    return " ".join(w.upper() if w in upper else w if w == "and" else w.title() for w in formal_name(company).split())


def company_domain_match(host: Any, company: Any) -> bool:
    """Does the host's registrable label carry the company's name? All its words run together, or its leading words once the trailing
    generic ones (capital, partners, homes ...) are dropped, as long as 6+ letters and a distinctive word remain. A name of generic words
    only never matches (Capital Homes LLC could be anyone)."""
    toks = company_tokens(company)
    if not toks or all(t in _GENERIC_WORDS for t in toks):
        return False
    label = _label(host)
    full = "".join(toks)
    if len(full) >= 6 and full in label:
        return True
    core = list(toks)
    while len(core) > 1 and core[-1] in _GENERIC_WORDS:
        core.pop()
        cand = "".join(core)
        if len(cand) >= 6 and any(t not in _GENERIC_WORDS for t in core) and label.startswith(cand):
            return True
    return False


def _words(text: Any) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def names_place(text: Any, city: str | None, state: str | None) -> bool:
    """Does the text name the city (the whole name) or the state (its code or its name)? True when neither is given."""
    t = " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))
    c = " ".join(re.findall(r"[a-z0-9]+", str(city or "").lower()))
    code = str(state or "").strip().upper()
    wanted = [w for w in (c, code.lower(), _STATE_NAMES.get(code, "")) if w]
    return not wanted or any(re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", t) for w in wanted)


def discover_company_domain(hits: list[tuple[str, str, str]], company: str, *, city: str | None = None,
                            state: str | None = None) -> tuple[str, str] | None:
    """(domain, evidence URL) of the company's own site among search results: an allowed, non-webmail host whose label carries the name
    (company_domain_match), whose title names every word of it, and whose title or snippet names the city or state when one is given.
    A name that could be a person's (name_shaped: "QUINN SAMPLE LLC") also needs its title to name the company in its recorded legal form
    (formal_name_in): the site of someone who merely shares the name ("Quinn Sample Realty") is never taken for the LLC's."""
    toks = company_tokens(company)
    person_like = name_shaped(company)
    for url, title, text in hits:
        host = host_of(url)
        if url_problem(url) or not host or base_domain(host) in fls._FREE_DOMAINS or not company_domain_match(host, company):
            continue
        if not set(toks) <= _words(title) or not names_place(f"{title} {text}", city, state):
            continue
        if person_like and not formal_name_in(title, company):
            continue
        return base_domain(host), url
    return None


# ======================================================================================================================================
# phones
# ======================================================================================================================================
def _phone_class(before: str, after: str) -> str:
    """'fax' | 'mobile' | 'office' | 'other' from the words right before the number (since the line's start or the previous number) and
    right after it."""
    if is_fax_label(before[-24:]) or _FAX_BEFORE.search(before) or _FAX_AFTER.match(after):
        return "fax"
    if _MOBILE_BEFORE.search(before) or _MOBILE_AFTER.match(after):
        return "mobile"
    if _OFFICE_BEFORE.search(before) or _OFFICE_AFTER.match(after):
        return "office"
    return "other"


def phones_near(text: str, anchors: list[int], *, person: bool) -> list[tuple[int, int, str]]:
    """(rank, distance, ten digits) of the phones within NAME_WINDOW characters of an anchor (a name occurrence), best first: a mobile /
    cell / direct line, then an unlabelled one, then (a company only) an office line. Never a fax, never a toll-free number."""
    out: dict[str, tuple[int, int, str]] = {}
    pos = 0
    for line in str(text or "").splitlines(keepends=True):
        prev = 0
        for m in PHONE_RE.finditer(line):
            before, after = line[prev:m.start()], line[m.end():m.end() + 14]
            prev = m.end()
            digits = "".join(m.groups())
            dist = min((abs(pos + m.start() - a) for a in anchors), default=NAME_WINDOW + 1)
            if dist > NAME_WINDOW or digits[:3] in TOLL_FREE:
                continue
            cls = _phone_class(before, after)
            if cls == "fax" or (person and cls == "office"):
                continue
            cand = ({"mobile": 0, "other": 1, "office": 2}[cls], dist, digits)
            if digits not in out or cand < out[digits]:
                out[digits] = cand
        pos += len(line)
    return sorted(out.values())


def _person_anchor(first: str, last: str) -> re.Pattern[str]:
    f, l = re.escape(first), re.escape(last)
    return re.compile(rf"(?i)\b{f}\b[\s.]+(?:[a-z]{{1,15}}\.?\s+)?{l}\b|\b{l},\s*{f}\b")


def _company_anchor(toks: list[str]) -> re.Pattern[str]:
    return re.compile(r"(?i)\b" + r"[\s&,.'\-]+".join(re.escape(t) for t in toks) + r"\b")


def _anchors(text: str, patterns: list[re.Pattern[str]], phone: str | None = None) -> list[int]:
    spots = [m.start() for p in patterns for m in p.finditer(text)]
    if phone:
        spots += [m.start() for m in PHONE_RE.finditer(text) if "".join(m.groups()) == phone]
    return spots


# ======================================================================================================================================
# budgets, credits, caches
# ======================================================================================================================================
_BUDGET_ALIASES = {
    "tavily": ("tavily_searches_month", "tavily_credits_month", "tavily_calls_month", "tavily_queries_month", "tavily_month", "tavily"),
    "jina": ("jina_calls_month", "jina_requests_month", "jina_reads_month", "jina_pages_month", "jina_month", "jina"),
    "firecrawl": ("firecrawl_pages_month", "firecrawl_credits_month", "firecrawl_scrapes_month", "firecrawl_calls_month", "firecrawl_month",
                  "firecrawl"),
}
_TOKEN_ALIASES = ("jina_tokens_month", "jina_tokens")


def _raw_budgets() -> dict[str, Any]:
    """config/pilot_policy.yaml `budgets:` as written ({} when the policy is missing or invalid)."""
    try:
        from engine import quant_pricing as qp
        raw = qp.pilot_policy()
    except Exception:                                               # noqa: BLE001 - a broken policy file means the defaults
        return {}
    budgets = (raw.get("budgets") or raw.get("api_budgets")) if isinstance(raw, dict) else None
    return budgets if isinstance(budgets, dict) else {}


def _calls_budget(raw: dict[str, Any], provider: str) -> float | None:
    v = fls._budget_value(raw, *_BUDGET_ALIASES[provider])
    if v is not None:
        return v
    for k in sorted(map(str, raw)):                                 # any other "<provider>_..." count (never tokens or dollars)
        low = k.lower()
        if low.startswith(provider + "_") and not any(w in low for w in ("token", "usd", "arv")):
            v = fls._budget_value(raw, k)
            if v is not None:
                return v
    return None


def provider_caps() -> dict[str, int]:
    """This month's call caps per provider (+ jina_tokens): Hunter and Serper from free_lead_sourcing.provider_caps(), the rest from
    config/pilot_policy.yaml `budgets:` (DEFAULT_CAPS when absent), each held to HARD_CAPS."""
    caps = dict(fls.provider_caps())
    raw = _raw_budgets()
    for p in _BUDGET_ALIASES:
        v = _calls_budget(raw, p)
        caps[p] = int(min(v if v is not None else DEFAULT_CAPS[p], HARD_CAPS[p]))
    t = fls._budget_value(raw, *_TOKEN_ALIASES)
    caps["jina_tokens"] = int(min(t if t is not None else JINA_TOKENS_DEFAULT, JINA_TOKENS_HARD))
    return caps


def _meter(name: str, now: datetime | None = None) -> float:
    """This month's metered units (Jina tokens) on record, read-only."""
    return float(fls._ledger_value("SELECT units FROM meter WHERE name=? AND month=?", (name, fls._month(now))) or 0.0)


def _meter_add(name: str, units: float, now: datetime | None = None) -> None:
    con = fls._ledger()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS meter (name TEXT, month TEXT, units REAL, PRIMARY KEY (name, month))")
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT units FROM meter WHERE name=? AND month=?", (name, fls._month(now))).fetchone()
        con.execute("INSERT OR REPLACE INTO meter VALUES (?,?,?)", (name, fls._month(now), float(row[0] if row else 0.0) + float(units)))
        con.execute("COMMIT")
    finally:
        con.close()


def _verify_cache_rows(sql: str, args: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    """Rows of engine.email_verifier's cache (EMAIL_VERIFY_CACHE, else its default path), read-only; [] when it isn't there."""
    path = Path(os.environ.get("EMAIL_VERIFY_CACHE") or ev.CACHE_PATH)
    if not path.exists():
        return []
    try:
        con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _fresh(at: Any) -> bool:
    try:
        return time.time() - float(at) < ev.TTL_SECONDS
    except (TypeError, ValueError):
        return False


def cached_verdict(email: str) -> str | None:
    """The verifier's cached verdict for an address (inside its 30 days), else None. Read-only."""
    for verdict, at in _verify_cache_rows("SELECT verdict, checked_at FROM verified WHERE email=?", (str(email).strip().lower(),)):
        if _fresh(at):
            return str(verdict)
    return None


def cached_catch_all_domain(domain: str) -> bool:
    """Has the verifier called any address on this custom domain catch-all in the last 30 days? (Free webmail is never a catch-all domain.)"""
    d = fls._clean_domain(domain)
    if not d or d in fls._FREE_DOMAINS:
        return False
    like = "%@" + d.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = _verify_cache_rows("SELECT verdict, checked_at FROM verified WHERE email LIKE ? ESCAPE '\\'", (like,))
    return any(v == CATCH_ALL and _fresh(at) for v, at in rows)


def _num(v: Any) -> float | None:
    return fls._num(v)


def _tavily_remaining(data: Any) -> float | None:
    """The smaller of the key's and the plan's credits left (pay-as-you-go is never counted on)."""
    if not isinstance(data, dict):
        return None
    left = []
    key, acct = data.get("key") or {}, data.get("account") or {}
    if isinstance(key, dict) and _num(key.get("limit")) is not None and _num(key.get("usage")) is not None:
        left.append(_num(key["limit"]) - _num(key["usage"]))
    if isinstance(acct, dict) and _num(acct.get("plan_limit")) is not None and _num(acct.get("plan_usage")) is not None:
        left.append(_num(acct["plan_limit"]) - _num(acct["plan_usage"]))
    return min(left) if left else None


def _read_credits(provider: str, key: str, timeout: float) -> float | None:
    """The provider's own answer to "how many credits are left?" (free reads; only the number is kept: Hunter's account body also holds
    its owner's name and e-mail). None when it can't be read."""
    ua = {"User-Agent": fls.GENERIC_UA, "Accept": "application/json"}
    try:
        if provider == "hunter":
            resp = fls._http("GET", f"{fls.HUNTER_BASE}/account", headers={**ua, "X-API-KEY": key}, timeout=timeout)
            req = ((((resp.json() if resp.status_code == 200 else None) or {}).get("data") or {}).get("requests") or {})
            v = (req.get("credits") or {}).get("remaining")
            return _num(v if v is not None else (req.get("searches") or {}).get("remaining"))
        if provider == "firecrawl":
            resp = fls._http("GET", FIRECRAWL_CREDITS, headers={**ua, "Authorization": f"Bearer {key}"}, timeout=timeout)
            return _num((((resp.json() if resp.status_code == 200 else None) or {}).get("data") or {}).get("remainingCredits"))
        if provider == "tavily":
            resp = fls._http("GET", TAVILY_USAGE, headers={**ua, "Authorization": f"Bearer {key}"}, timeout=timeout)
            return _tavily_remaining(resp.json() if resp.status_code == 200 else None)
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return None
    return None


def _key(provider: str) -> str:
    return fls._env_key(KEY_ENV[provider])


# ======================================================================================================================================
# one lookup's state
# ======================================================================================================================================
@dataclass
class _Run:
    now: datetime
    dry: bool
    caps: dict[str, int]
    started: float = field(default_factory=lambda: CLOCK())
    spent: Counter = field(default_factory=Counter)
    reasons: list[str] = field(default_factory=list)
    checked: int = 0
    verified: int = 0
    pages: int = 0
    robots: int = 0
    refused: set[str] = field(default_factory=set)              # sites (registrable domains) that refused a reader in this lookup
    hunter_ok: bool = True                                      # v7.4: Hunter only for Columbus / Detroit LLC buyer domains (HUNTER_BUYERS_ONLY)
    verifier_down: bool = False                                 # the verifier is down (engine.free_lead_sourcing.verifier_down): nothing
                                                                # more found in this lookup could be verified, so no more paid steps

    def left(self) -> float:
        return CALL_SECONDS - (CLOCK() - self.started)

    def timeout(self, cap: float) -> float:
        return max(1.0, min(cap, self.left() - 1.0))

    def note(self, code: str) -> None:
        if code not in self.reasons:
            self.reasons.append(code)

    def can_spend(self) -> bool:
        if self.dry:
            return False
        if self.left() < MIN_STEP_SECONDS:
            self.note("out_of_time")
            return False
        return True


def _remaining(provider: str, run: _Run) -> float | None:
    """Credits the provider says are left, less the calls we booked since it said so; None = unknown (no endpoint, unreadable, dry)."""
    if provider not in CREDIT_RESERVE and provider not in VERIFIER_CREDITS:
        return None
    ck = f"ce:credits:{provider}"
    hit = fls._cached(ck, run.now, max_age_days=CREDIT_TTL_DAYS)
    if isinstance(hit, dict):
        r = _num(hit.get("remaining"))
        if r is None:
            return None
        since = fls.used(provider, run.now) - int(_num(hit.get("used_at")) or 0)      # our own booked calls (MillionVerifier's too)
        return r - max(0, since)
    if run.dry or run.left() < MIN_STEP_SECONDS:
        return None
    if provider in VERIFIER_CREDITS:
        r = ev.remaining_credits(provider)
    else:
        key = _key(provider)
        if not key:
            return None
        r = _read_credits(provider, key, run.timeout(fls.HTTP_TIMEOUT))
    fls._store(ck, {"remaining": r, "used_at": fls.used(provider, run.now)}, run.now)
    return r


def _credits_ok(provider: str, run: _Run) -> bool:
    left = _remaining(provider, run)
    if left is not None and left < 1 + CREDIT_RESERVE.get(provider, 0.0):
        run.note(f"{provider}_no_credits")
        return False
    return True


def _claim(provider: str, run: _Run) -> bool:
    """One call from this month's allowance, taken BEFORE the call."""
    if not fls.claim(provider, run.caps[provider], run.now):
        run.note(f"{provider}_cap")
        return False
    run.spent[provider] += 1
    return True


def _status(resp: Any) -> int:
    return int(getattr(resp, "status_code", 0) or 0)


def _stop(provider: str, status: int, run: _Run) -> None:
    """A refusal (bad key, no balance, rate limit) stops the provider for this process, here and in free_lead_sourcing."""
    fls._STOPPED[provider] = f"http_{status}"
    run.note(f"{provider}_stopped")


def _ready(provider: str, run: _Run) -> str | None:
    """The provider's key when a paid call may be made now (not dry, not stopped, time left), else None."""
    if not run.can_spend() or provider in fls._STOPPED:
        return None
    key = _key(provider)
    if not key:
        run.note(f"{provider}_no_key")
    return key or None


# ======================================================================================================================================
# providers (every request goes through free_lead_sourcing._http, the one seam tests replace)
# ======================================================================================================================================
# v7.4 (operator 2026-12-12: 28 Hunter credits left): Hunter's Domain Search / Email Finder only for LLC cash-buyer domains in the
# Columbus and Detroit metros, inside an 85% counter (engine/api_quota). Agent lookups use the free roster sites, Serper and Tavily.
HUNTER_BUYERS_ONLY = True
HUNTER_CITIES = frozenset({"columbus", "detroit", "dearborn", "dearborn heights", "warren", "redford", "southfield", "hamtramck",
                           "highland park", "inkster", "eastpointe", "harper woods", "grandview heights", "whitehall", "reynoldsburg",
                           "gahanna", "westerville", "hilliard", "grove city", "dublin", "bexley", "upper arlington"})


def hunter_market(city: str | None) -> bool:
    return str(city or "").split(",")[0].strip().casefold() in HUNTER_CITIES


def _hunter(run: _Run, path: str, params: dict[str, Any]) -> dict[str, Any] | None:
    ck = f"hunter:{path}:" + json.dumps(params, sort_keys=True).lower()       # free_lead_sourcing._hunter_get's key: one cache for both
    hit = fls._cached(ck, run.now)
    if hit is not None:
        return hit if isinstance(hit, dict) else None
    if HUNTER_BUYERS_ONLY and not run.hunter_ok:
        run.note("hunter_scoped")
        return None
    key = _ready("hunter", run)
    if not key or not _credits_ok("hunter", run):
        return None
    if HUNTER_BUYERS_ONLY:
        from engine import api_quota
        if not api_quota.claim("hunter", run.now):
            run.note("hunter_quota")
            return None
    if not _claim("hunter", run):
        return None
    try:
        resp = fls._http("GET", f"{fls.HUNTER_BASE}/{path}", params=params, timeout=run.timeout(fls.HTTP_TIMEOUT),
                         headers={"X-API-KEY": key, "User-Agent": fls.GENERIC_UA, "Accept": "application/json"})
    except requests.RequestException:
        run.note("hunter_error")
        return None
    status = _status(resp)
    if status in (401, 403, 429):
        _stop("hunter", status, run)
        return None
    if status in (400, 404, 422, 451):                                 # a definite "nothing" (451: the person opted out) is not paid for twice
        fls._store(ck, {"data": None}, run.now)
        return None
    try:
        data = resp.json() if status == 200 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        run.note("hunter_error")
        return None
    fls._store(ck, data, run.now)
    return data


def _serper(run: _Run, query: str) -> dict[str, Any] | None:
    ck = "serper:" + query.strip().lower()                              # free_lead_sourcing._serper_search's key
    hit = fls._cached(ck, run.now)
    if hit is not None:
        return hit if isinstance(hit, dict) else None
    key = _ready("serper", run)
    if not key or not _claim("serper", run):
        return None
    try:
        resp = fls._http("POST", fls.SERPER_URL, data=json.dumps({"q": query, "gl": "us", "hl": "en"}), timeout=run.timeout(fls.HTTP_TIMEOUT),
                         headers={"X-API-KEY": key, "Content-Type": "application/json", "User-Agent": fls.GENERIC_UA})
    except requests.RequestException:
        run.note("serper_error")
        return None
    status = _status(resp)
    if status in (401, 403, 429):
        _stop("serper", status, run)
        return None
    try:
        data = resp.json() if status == 200 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        run.note("serper_error")
        return None
    fls._store(ck, data, run.now)
    return data


def _tavily(run: _Run, query: str) -> dict[str, Any] | None:
    ck = "ce:tavily:" + query.strip().lower()
    hit = fls._cached(ck, run.now)
    if hit is not None:
        return hit if isinstance(hit, dict) else None
    key = _ready("tavily", run)
    if not key or not _credits_ok("tavily", run) or not _claim("tavily", run):
        return None
    body = {"query": query, "search_depth": "basic", "max_results": 5, "exclude_domains": list(TAVILY_EXCLUDES), "include_answer": False,
            "include_raw_content": False, "include_usage": True}
    try:
        resp = fls._http("POST", TAVILY_SEARCH, data=json.dumps(body), timeout=run.timeout(fls.HTTP_TIMEOUT),
                         headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": fls.GENERIC_UA})
    except requests.RequestException:
        run.note("tavily_error")
        return None
    status = _status(resp)
    if status in (401, 429, 432, 433, 434):
        _stop("tavily", status, run)
        return None
    try:
        data = resp.json() if status == 200 else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        run.note("tavily_error")
        return None
    fls._store(ck, data, run.now)
    return data


def _robots_ok(url: str) -> tuple[bool, str]:
    """engine.public_data_enricher's strict robots.txt policy for the TARGET page (Jina and Firecrawl fetch it on our behalf)."""
    from engine import public_data_enricher as pde
    try:
        return pde.robots_ok(url)
    except Exception:                                               # noqa: BLE001 - a failed check is a refusal
        return False, "robots check failed"


def _jina_tokens(resp: Any, body: Any) -> float:
    data = body.get("data") if isinstance(body, dict) else None
    for v in (((data or {}).get("usage") or {}).get("tokens") if isinstance(data, dict) else None,
              ((body.get("meta") or {}).get("usage") or {}).get("tokens") if isinstance(body, dict) else None,
              (getattr(resp, "headers", None) or {}).get("x-usage-tokens")):
        try:
            n = float(v) if v is not None and not isinstance(v, bool) else None
        except (TypeError, ValueError):
            n = None
        if n is not None and n >= 0:
            return n
    return 0.0


_TARGET_ERROR = re.compile(r"(?i)\btarget\s+url\s+returned\s+error\s+(\d{3})\b")


def _target_status(value: Any) -> int | None:
    """The page's own HTTP status a reader reported (Firecrawl's metadata.statusCode, Jina's "Target URL returned error 403" warning),
    else None."""
    if isinstance(value, str) and (m := _TARGET_ERROR.search(value)):
        return int(m.group(1))
    n = _num(value) if isinstance(value, (int, float, str)) and not isinstance(value, bool) else None
    return int(n) if n is not None and 100 <= n <= 599 else None


def _jina(run: _Run, url: str) -> tuple[str | None, int | None]:
    """(page text, None), or (None, the page's own error status) when the site answered Jina with one, or (None, None) when Jina failed."""
    key = _ready("jina", run)
    if not key:
        return None, None
    if _meter("jina_tokens", run.now) >= run.caps["jina_tokens"]:
        run.note("jina_token_cap")
        return None, None
    if not _claim("jina", run):
        return None, None
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", "X-Retain-Images": "none", "User-Agent": fls.GENERIC_UA}
    try:
        resp = fls._http("GET", JINA_READER + url, headers=headers, timeout=run.timeout(30.0))
    except requests.RequestException:
        run.note("jina_error")
        return None, None
    status = _status(resp)
    if status in (401, 402, 429):
        _stop("jina", status, run)
        return None, None
    try:
        body = resp.json() if status == 200 else None
    except ValueError:
        body = None
    tokens = _jina_tokens(resp, body)
    if tokens:
        _meter_add("jina_tokens", tokens, run.now)
        run.spent["jina_tokens"] += int(tokens)
    data = body.get("data") if isinstance(body, dict) else None
    target = _target_status(data.get("warning")) if isinstance(data, dict) else None
    if target is not None and target >= 400:
        return None, target                                         # the text is the site's error / block page, never the page
    text = data.get("content") if isinstance(data, dict) else None
    if not isinstance(text, str) or not text.strip():
        run.note("jina_refused" if status == 409 else "jina_error")
        return None, None
    return text, None


def _firecrawl(run: _Run, url: str) -> tuple[str | None, int | None]:
    """The same shape as _jina. Only the basic proxy (FIRECRAWL_PROXY): never Firecrawl's anti-bot ones."""
    key = _ready("firecrawl", run)
    if not key or not _credits_ok("firecrawl", run) or not _claim("firecrawl", run):
        return None, None
    body = {"url": url, "formats": ["markdown"], "onlyMainContent": False, "timeout": 30_000, "proxy": FIRECRAWL_PROXY}
    try:
        resp = fls._http("POST", FIRECRAWL_SCRAPE, data=json.dumps(body), timeout=run.timeout(45.0),
                         headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": fls.GENERIC_UA})
    except requests.RequestException:
        run.note("firecrawl_error")
        return None, None
    status = _status(resp)
    if status in (401, 402, 429):
        _stop("firecrawl", status, run)
        return None, None
    try:
        doc = resp.json() if status == 200 else None
    except ValueError:
        doc = None
    data = doc.get("data") if isinstance(doc, dict) and doc.get("success") else None
    md = data.get("markdown") if isinstance(data, dict) else None
    code = _target_status(((data or {}).get("metadata") or {}).get("statusCode")) if isinstance(data, dict) else None
    if code is not None and code >= 400:
        return None, code
    if not isinstance(md, str) or not md.strip():
        run.note("firecrawl_error")
        return None, None
    return md, None


def _site(url: str) -> str:
    """The registrable domain a refusal is remembered under: a site's bot protection covers all of it, not one page."""
    return base_domain(host_of(url))


def _site_refused(run: _Run, url: str) -> bool:
    """Did this site refuse a reader in this lookup, or in any lookup of the last HOST_REFUSED_DAYS? (Read-only.)"""
    site = _site(url)
    return bool(site) and (site in run.refused
                           or isinstance(fls._cached("ce:site_refused:" + site, run.now, max_age_days=HOST_REFUSED_DAYS), dict))


def _page(run: _Run, url: str, *, fresh: bool = False) -> tuple[str, str] | None:
    """(text, "jina" | "firecrawl") of one allowed page: the 30-day cache, else robots.txt first, then Jina Reader, else Firecrawl.
    A site that answered a reader with 401 / 403 / 429 / 451 refused us: the other reader is not sent, and nothing on that site is asked
    for again for HOST_REFUSED_DAYS ("page_blocked"). Another error status from the page itself ends the try too ("page_error": the other
    reader would get the same answer); only a reader's own failure hands the page to the next one."""
    if url_problem(url):
        run.note("page_not_allowed")                                 # a denied / private / acting link is never fetched, whoever asks
        return None
    ck = "ce:page:" + url
    hit = None if fresh else fls._cached(ck, run.now)
    if isinstance(hit, dict) and isinstance(hit.get("text"), str):
        return hit["text"], str(hit.get("via") or "jina")
    if _site_refused(run, url):
        run.note("page_blocked")
        return None
    if not run.can_spend():
        return None
    if run.pages >= MAX_PAGES or run.robots >= MAX_ROBOTS:
        run.note("page_cap")
        return None
    run.robots += 1
    ok, _why = _robots_ok(url)
    if not ok:
        run.note("robots_refused")
        return None
    run.pages += 1
    for via, fetch in (("jina", _jina), ("firecrawl", _firecrawl)):
        text, target = fetch(run, url)
        if text:
            text = text[:MAX_PAGE_CHARS]
            fls._store(ck, {"text": text, "via": via}, run.now)
            return text, via
        if target is not None and target in REFUSED_STATUSES:
            run.refused.add(_site(url))
            fls._store("ce:site_refused:" + _site(url), {"status": target}, run.now)
            run.note("page_blocked")
            return None
        if target is not None:
            run.note("page_error")
            return None
    run.note("page_unavailable")
    return None


# ======================================================================================================================================
# the candidate pool
# ======================================================================================================================================
class _Pool:
    """Candidates verified best-first; the best verdict so far (SAFE ends the search) and the best phone."""

    def __init__(self, run: _Run, exclude: Iterable[str]) -> None:
        self.run = run
        items = {str(x or "").strip().lower() for x in (exclude or ()) if str(x or "").strip()}
        self.ex_addr = {x for x in items if "@" in x}
        self.ex_dom = {fls._clean_domain(x) for x in items if "@" not in x}
        self.best: tuple[int, str, str, str, str] | None = None      # (rank, email, verdict, source, evidence)
        self.phone: tuple[int, int, str, str, str] | None = None     # (rank, distance, digits, source, evidence)
        self.tried: set[str] = set()
        self.catch_all: set[str] = set()
        self.waiting: list[tuple[str, str, str]] = []                # (email, source, evidence) held back for a reserved verification

    @property
    def safe(self) -> bool:
        return self.best is not None and self.best[2] == SAFE

    def done(self, want_email: bool, want_phone: bool) -> bool:
        return (not want_email or self.safe) and (not want_phone or self.phone is not None)

    def excluded(self, domain: str) -> bool:
        d = fls._clean_domain(domain)
        return bool(d) and any(_on(d, x) for x in self.ex_dom)

    def known_catch_all(self, domain: str) -> bool:
        d = fls._clean_domain(domain)
        return bool(d) and d not in fls._FREE_DOMAINS and (d in self.catch_all or cached_catch_all_domain(d))

    def mark_catch_all(self, domain: str) -> None:
        d = fls._clean_domain(domain)
        if d and d not in fls._FREE_DOMAINS:
            self.catch_all.add(d)

    def offer(self, cands: list[tuple[int, str, str]], source: str, *, reserve: int = 0) -> bool:
        """(preference, email, evidence URL) candidates, best preference first; True once one is SAFE_TO_EMAIL. The last `reserve`
        verifications of the lookup are kept for later, better evidence (the person's or company's own page): a candidate that would need
        one of them waits, and flush() offers it once the pages had their turn."""
        for _pref, email, evidence in sorted(cands, key=lambda c: c[0]):
            if self.safe:
                break
            self._one(email, source, evidence, reserve)
        return self.safe

    def flush(self) -> bool:
        """The candidates that waited for a reserved verification, in the order they came; True once one is SAFE_TO_EMAIL."""
        waiting, self.waiting = self.waiting, []
        for email, source, evidence in waiting:
            if self.safe:
                break
            self._one(email, source, evidence, 0)
        return self.safe

    def verifications_left(self) -> bool:
        """Could one more candidate still be verified in this lookup? (A dry run verifies nothing: it reads cached verdicts only.) Not once
        the verifier is down: every provider out of credit or unreachable, so a further candidate would fail closed too."""
        return self.run.dry or (self.run.verified < MAX_VERIFY and not self.run.verifier_down)

    def _one(self, email: str, source: str, evidence: str, reserve: int = 0) -> None:
        e = email.strip().lower()
        if e in self.tried:
            return
        _local, dom = _split(e)
        run = self.run
        if (reserve and not run.dry and e not in self.ex_addr and not self.excluded(dom) and not self.known_catch_all(dom)
                and MAX_VERIFY - reserve <= run.verified < MAX_VERIFY):
            if all(w[0] != e for w in self.waiting):
                self.waiting.append((e, source, evidence))           # not tried: it waits for the verification kept for the pages
            return
        self.tried.add(e)
        if e in self.ex_addr or self.excluded(dom):
            self.run.note("excluded")
            return
        if self.known_catch_all(dom):
            verdict = CATCH_ALL                                        # catch-all is the domain's: no verifier credit spent on it again
            run.note("catch_all_domain")
        elif run.dry:
            verdict = cached_verdict(e) or FAIL_CLOSED
            run.checked += verdict != FAIL_CLOSED
        elif run.verifier_down or _verifier_down():
            verdict = FAIL_CLOSED                                      # the verifier is down (engine.free_lead_sourcing.verifier_down): not asked
            _mark_verifier_down(run)
        elif run.verified >= MAX_VERIFY:
            verdict = FAIL_CLOSED
            run.note("verify_cap")
        else:
            verdict = _verify(e)
            run.verified += 1
            run.checked += 1
            if verdict == FAIL_CLOSED and _verifier_down():
                _mark_verifier_down(run)                               # this failure tripped the breaker: no more paid steps in this lookup
        if verdict == CATCH_ALL:
            self.mark_catch_all(dom)
        rank = fls._RANK.get(verdict, 2)
        if self.best is None or rank < self.best[0]:
            self.best = (rank, e, verdict, source, evidence)

    def offer_phones(self, found: list[tuple[int, int, str]], source: str, evidence: str) -> None:
        for rank, dist, digits in found:
            cand = (rank, dist, digits, source, evidence)
            if self.phone is None or cand[:2] < self.phone[:2]:
                self.phone = cand

    def result(self) -> dict[str, Any]:
        run = self.run
        out: dict[str, Any] = {"email": None, "verdict": None, "phone": None, "provenance": None, "source": None, "evidence_url": None,
                               "checked": run.checked, "spent": {k: int(v) for k, v in sorted(run.spent.items()) if v},
                               "reasons": list(run.reasons), "phone_source": None, "phone_evidence_url": None}
        if self.phone is not None:
            out.update(phone=self.phone[2], phone_source=self.phone[3], phone_evidence_url=self.phone[4], provenance="found",
                       source=self.phone[3], evidence_url=self.phone[4])
        if self.best is not None:
            out.update(email=self.best[1], verdict=self.best[2], source=self.best[3], evidence_url=self.best[4], provenance="found")
        return out


def _verifier_down() -> bool:
    """engine.free_lead_sourcing.verifier_down(): VERIFIER_DOWN_AFTER live verifications in a row failed closed in this process."""
    fn = getattr(fls, "verifier_down", None)
    try:
        return bool(fn()) if callable(fn) else False
    except Exception:                                               # noqa: BLE001 - an unreadable breaker is not a down verifier
        return False


def _mark_verifier_down(run: _Run) -> None:
    run.verifier_down = True
    run.note("verifier_unavailable")


def _verify(email: str) -> str:
    """engine.email_verifier's verdict (its 30-day cache; EMAIL_VERIFY_CACHE points it elsewhere for tests)."""
    return fls.verify_email(email)


# ======================================================================================================================================
# search results
# ======================================================================================================================================
def _direct_httpx_page(run: "_Run", url: str) -> tuple[str, str] | None:
    """v7.7 free lightweight direct httpx public brokerage/listing fetch when Jina/Firecrawl are exhausted.
    Strictly honors url_problem (DENIED_DOMAINS + robots.txt) and caches 30 days. Never evades 401/403/429."""
    if not DIRECT_HTTPX_FALLBACK or run.dry or not run.can_spend() or run.pages >= MAX_PAGES or url_problem(url):
        return None
    ck = "ce:httpx:" + url
    hit = fls._cached(ck, run.now)
    if isinstance(hit, dict):
        if isinstance(hit.get("text"), str) and hit["text"]:
            run.pages += 1
            return hit["text"], "direct_httpx"
        return None
    try:
        from engine import public_data_enricher as pde
        import httpx

        ok, why, _ = pde._robots_decision(url)
        if not ok:
            fls._store(ck, {"text": "", "code": f"robots:{why}"}, run.now)
            run.note("httpx_robots")
            return None
        ua = getattr(fls, "GENERIC_UA", None) or "khatri-acquisitions-desk/1.0"
        resp = httpx.get(url, headers={"User-Agent": ua}, timeout=run.timeout(10.0), follow_redirects=False)
        if resp.status_code in REFUSED_STATUSES:
            fls._store(ck, {"text": "", "code": f"http_{resp.status_code}"}, run.now)
            run.note(f"httpx_{resp.status_code}")
            return None
        if resp.status_code != 200:
            fls._store(ck, {"text": "", "code": f"http_{resp.status_code}"}, run.now)
            return None
        raw_html = str(resp.text or "")
        cleaned = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw_html)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        text = re.sub(r"\s+", " ", cleaned).strip()[:MAX_PAGE_CHARS]
        fls._store(ck, {"text": text}, run.now)
        if text:
            run.pages += 1
            run.note("direct_httpx")
            return text, "direct_httpx"
    except Exception as exc:                                       # noqa: BLE001
        run.note(f"httpx_err:{type(exc).__name__}")
    return None


def _resolve_grounded_uri(uri: str, title: str, timeout: float = 5.0) -> str:
    """Resolve Google grounding redirect URIs to their real public target URL cleanly."""
    u = str(uri or "").strip()
    if not u:
        return ""
    if "vertexaisearch.cloud.google.com/grounding-api-redirect" in u:
        try:
            import httpx
            ua = getattr(fls, "GENERIC_UA", None) or "khatri-acquisitions-desk/1.0"
            r = httpx.head(u, headers={"User-Agent": ua}, timeout=timeout, follow_redirects=False)
            loc = str(r.headers.get("location") or "").strip()
            if loc.startswith(("http://", "https://")):
                return loc
        except Exception:                                       # noqa: BLE001
            pass
        t = str(title or "").strip().lower()
        if re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", t):
            return f"https://{t}/"
        return ""
    return u


def _gemini_grounded_hits(run: "_Run", query: str, *, key_tag: str) -> tuple[list[tuple[str, str, str]], str]:
    """Call Paid Tier 1 Gemini Google Search Grounding (cached 30d) when Serper/Tavily/Hunter are exhausted."""
    if not GEMINI_SEARCH_FALLBACK or run.dry or not run.can_spend():
        return [], ""
    ck = "ce:gem:" + key_tag
    hit = fls._cached(ck, run.now)
    if isinstance(hit, dict) and "text" in hit:
        run.note("gemini_grounded_cache")
        return [tuple(h) for h in hit.get("hits") or [] if isinstance(h, (list, tuple)) and len(h) == 3], str(hit.get("text") or "")
    try:
        from engine import llm_router

        sys_p = ("Find the official brokerage, company, or agent directory page and any publicly listed business email or direct phone. "
                 "Return concise factual text with exact emails, phone numbers, and official URLs. Exclude social media or people-search sites.")
        res = llm_router.gemini_search_grounding(query, system=sys_p, now=run.now, group="enrichment", job="contact_grounding", max_tokens=700)
        text = str(res.get("text") or "")
        raw_hits: list[tuple[str, str, str]] = []
        for ch in res.get("chunks") or []:
            u = _resolve_grounded_uri(str(ch.get("uri") or ""), str(ch.get("title") or ""))
            if u and not url_problem(u):
                raw_hits.append((u, str(ch.get("title") or ""), text[:500]))
        for m in re.finditer(r"https?://[^\s)\"'>]+", text):
            u = m.group(0).rstrip(".,;:")
            if not url_problem(u) and all(h[0] != u for h in raw_hits):
                raw_hits.append((u, "", text[:500]))
        fls._store(ck, {"text": text, "hits": [list(h) for h in raw_hits]}, run.now)
        run.spent["gemini_paid"] = run.spent.get("gemini_paid", 0) + 1
        run.note("gemini_grounded")
        return raw_hits, text
    except Exception as exc:                                       # noqa: BLE001
        run.note(f"gemini_ground_err:{type(exc).__name__}")
        return [], ""


def _allow_domain_only(hits: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Allowed hits sorted with custom company/brokerage domains first."""
    return _allowed_hits(hits)


def _hits(data: Any, source: str) -> list[tuple[str, str, str]]:
    """(url, title, text) of a Serper / Tavily answer."""
    if not isinstance(data, dict):
        return []
    rows = data.get("organic") if source == "serper" else data.get("results")
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict):
            url = r.get("link") if source == "serper" else r.get("url")
            text = r.get("snippet") if source == "serper" else r.get("content")
            out.append((str(url or ""), str(r.get("title") or ""), str(text or "")))
    return out


def _allowed_hits(hits: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """Only results on an allowed domain: a denied site's words (even a snippet) are never read."""
    return [h for h in hits if not url_problem(h[0])]


def _exclusions() -> str:
    return " ".join(f"-site:{d}" for d in QUERY_EXCLUDES)


def _tavily_for_companies() -> bool:
    return os.environ.get("CONTACT_ENRICHMENT_TAVILY_COMPANIES", "").strip().lower() in {"1", "on", "true", "yes"}


def _hunter_entries(data: Any) -> tuple[list[dict[str, Any]], bool]:
    """(entries, accept_all) of a Hunter finder / domain-search answer."""
    d = (data or {}).get("data") if isinstance(data, dict) else None
    if not isinstance(d, dict):
        return [], False
    accept_all = d.get("accept_all") is True or str((d.get("verification") or {}).get("status") or "").lower() == "accept_all"
    if isinstance(d.get("emails"), list):
        return [e for e in d["emails"] if isinstance(e, dict)], accept_all
    return ([d] if d.get("email") else []), accept_all


def _hunter_evidence(entry: dict[str, Any]) -> str | None:
    """The first page Hunter saw the address on that is on an allowed domain (None = only denied pages: never used)."""
    for s in entry.get("sources") or []:
        if not isinstance(s, dict):
            continue
        uri = str(s.get("uri") or "")
        url = uri if uri.startswith(("http://", "https://")) else f"https://{fls._clean_domain(s.get('domain'))}/"
        if not url_problem(url):
            return url
    return None


def _hunter_candidates(data: Any, accept: Callable[[dict[str, Any], str], int | None], pool: _Pool, domain: str) -> list[tuple[int, str, str]]:
    """Hunter entries that were seen on an allowed public page and pass the caller's address rule, as (preference, email, evidence).
    Hunter's accept_all marks the domain (and each entry's own domain) catch-all, so no verifier credit is spent on it."""
    entries, accept_all = _hunter_entries(data)
    if accept_all:
        pool.mark_catch_all(domain)
    out = []
    for e in entries:
        email = str(e.get("email") or e.get("value") or "").strip().lower()
        if accept_all:
            pool.mark_catch_all(_split(email)[1])
        if not fls.hunter_acceptable(e):
            continue
        evidence = _hunter_evidence(e)
        pref = accept(e, email) if evidence else None
        if pref is not None:
            out.append((pref, email, evidence))
    return out


# ======================================================================================================================================
# a listing agent
# ======================================================================================================================================
def find_agent_email(name: str, *, brokerage: str | None = None, office_domain: str | None = None, city: str | None = None,
                     state: str | None = None, phone: str | None = None, dry: bool = False, now: datetime | None = None,
                     exclude: Iterable[str] = (), want_email: bool = True, want_phone: bool | None = None,
                     roster_domains: Iterable[str] = (), free_only: bool = False) -> dict[str, Any]:
    """{"email", "verdict", "phone", "provenance", "source", "evidence_url", "checked", "spent", "reasons", "phone_source",
    "phone_evidence_url"} for a listing agent (see the module docstring for the waterfall and the rules). `exclude` holds addresses and
    bare domains already known to be no use (the listing's own catch-all domain, an invalid, bounced or stopped address): they are never
    verified again. A team or office name ("The Sample Team") is refused: only a person is searched for.
    `want_phone` (default: when no `phone` is given) keeps looking for a mobile / direct number on the agent's pages after a SAFE address.
    `roster_domains` (v7.0c): more office sites the free roster step may read (the listing's own agent-address domain, an office domain
    learned from another listing of the same brokerage); `free_only` stops after the free roster step (no paid search: the refill's paid
    lookups for this run are used up). Never raises; an unexpected error is a reason code ("error:<Exception>")."""
    run = _Run(fls._aware(now), bool(dry), provider_caps())
    run.hunter_ok = False                                           # v7.4: Hunter is kept for buyer domains (HUNTER_BUYERS_ONLY)
    pool = _Pool(run, exclude)
    wants_phone = (normalize_phone(phone) is None) if want_phone is None else bool(want_phone)
    if not run.dry and want_email and not wants_phone and _verifier_down():
        _mark_verifier_down(run)                                    # nothing found now could be verified: no paid step is bought
        return pool.result()
    try:
        _agent(run, pool, name, brokerage=brokerage, office_domain=office_domain, city=city, state=state, phone=phone,
               want_email=want_email, want_phone=want_phone, roster_domains=tuple(roster_domains or ()), free_only=bool(free_only))
    except Exception as exc:                                        # noqa: BLE001 - a lookup never stops the caller
        run.note(f"error:{type(exc).__name__}")
    return pool.result()


# v7.0b (2026-12-11: Hunter / Serper / Tavily credits ran out): before any paid step, read the listing office's OWN site for the agent's
# address. A plain request (engine.public_data_enricher's strict robots.txt check, honest User-Agent, per-host pacing) to the site's home
# page and its usual roster paths; only an address whose local part spells the agent's full name on that office domain or free webmail
# counts (person_email_problem). Free: no reader, no search credit. Off with ROSTER_FREE=off.
ROSTER_FREE = os.environ.get("ROSTER_FREE", "on").strip().lower() not in ("0", "off", "false", "no")
ROSTER_PATHS = ("/agents", "/our-agents", "/team", "/our-team", "/roster", "/")
ROSTER_PAGES = 3            # pages read per lookup on the office's site
ROSTER_SECONDS = 25.0


ROSTER_SITES = 2            # v7.0c: office sites one lookup may read


def roster_sites(office: str, extra: Iterable[str] = ()) -> list[str]:
    """The office domains the free roster step reads, in order, at most ROSTER_SITES: never free webmail, a portal or a denied site."""
    out: list[str] = []
    for raw in (office, *tuple(extra or ())):
        dom = domain_param(raw) if raw else ""
        if not dom or dom in fls._FREE_DOMAINS or dom in out or url_problem(f"https://{dom}/"):
            continue
        out.append(dom)
        if len(out) >= ROSTER_SITES:
            break
    return out


def _roster_pages(run: "_Run", office: str):
    """(url, text) of up to ROSTER_PAGES allowed, readable pages on the office's own site (30-day cache)."""
    from engine import public_data_enricher as pde
    got = 0
    for path in ROSTER_PATHS:
        if got >= ROSTER_PAGES or (not run.dry and not run.can_spend()):
            return
        url = f"https://{office}{path}"
        if url_problem(url):
            return
        ck = "ce:roster:" + url
        hit = fls._cached(ck, run.now)
        if isinstance(hit, dict):
            if isinstance(hit.get("text"), str) and hit["text"]:
                got += 1
                yield url, hit["text"]
            continue
        if run.dry:
            continue
        try:
            with pde._scope(ROSTER_SECONDS):
                resp = pde._fetch("roster:" + office, "GET", url, timeout=10)
            text = str(getattr(resp, "text", "") or "")[:MAX_PAGE_CHARS]
        except pde.SourceError as exc:
            fls._store(ck, {"text": "", "code": exc.code}, run.now)
            if exc.code == "robots" or exc.code.startswith("http_4"):
                run.note("roster_refused")
            continue
        except Exception as exc:                                    # noqa: BLE001 - a free step never stops a lookup
            run.note(f"roster_error:{type(exc).__name__}")
            continue
        fls._store(ck, {"text": text}, run.now)
        if text:
            got += 1
            yield url, text


def _email_prob_agent(email: str, first: str, last: str, *, office: str = "", brk: str = "", site_url: str = "", text: str = "") -> str | None:
    return person_email_problem(
        email, first, last,
        office_domain=office or "",
        brokerage=brk or "",
        site_domain=host_of(site_url) if site_url else "",
        site_names_brokerage=_page_names(text, brk) if brk else False,
    )


def _agent(run: _Run, pool: _Pool, name: str, *, brokerage: str | None, office_domain: str | None, city: str | None, state: str | None,
           phone: str | None, want_email: bool, want_phone: bool | None, roster_domains: tuple[str, ...] = (),
           free_only: bool = False) -> None:
    person = re.split(r"\s+[-|/–—]\s+|,", str(name or ""))[0]       # "Quinn Sample, REALTOR" / "Quinn Sample - Samplecrest" -> the name
    if fls._TEAM_NAME.search(person):
        run.note("team_name")                                       # a team or office is no person: no paid search under its name
        return
    first, last = fls._name_parts(person)
    if not first or not last:
        run.note("no_full_name")                                    # nothing is ever guessed from a first name
        return
    brk = " ".join(str(brokerage or "").split())
    office = domain_param(office_domain)
    given = normalize_phone(phone)
    wants_phone = (given is None) if want_phone is None else bool(want_phone)
    anchor = [_person_anchor(first, last)]

    def done() -> bool:
        return pool.done(want_email, wants_phone) or (run.verifier_down and want_email and not wants_phone)

    def pref(email: str) -> int:
        return 0 if _split(email)[1] in fls._FREE_DOMAINS else 1      # webmail first: a brokerage domain is often catch-all

    def accept(entry: dict[str, Any], email: str) -> int | None:
        return pref(email) if person_email_problem(email, first, last, office_domain=office, brokerage=brk) is None else None

    # 0. free: the office's own roster pages (v7.0b); v7.0c: also the listing's own agent-address domain and an office domain learned
    # from another listing of the same brokerage, and on a domain we can't use (catch-all / excluded) only a webmail address there counts
    if ROSTER_FREE and want_email:
        for dom in roster_sites(office, roster_domains):
            blocked = pool.excluded(dom) or pool.known_catch_all(dom)
            for url, text in _roster_pages(run, dom):
                cands = [(pref(e), e, url) for e in emails_in(text)
                         if person_email_problem(e, first, last, office_domain=dom, brokerage=brk) is None
                         and not (blocked and _split(e)[1] not in fls._FREE_DOMAINS)]
                if cands:
                    run.note("roster_found")
                    pool.offer(cands, "roster")
                if done():
                    return
    if free_only:
        run.note("free_only")
        return
    # 1. Hunter: only for a domain that can still give a SAFE answer (Hunter never searches webmail). With no office domain the finder
    # searches by the brokerage's NAME, which Hunter resolves to the brokerage's own domain: when the caller excluded a domain carrying that
    # brokerage's name or brand (the listing's catch-all domain), a found address there could only be dropped, and Hunter bills a find.
    hunter_dom = office or ""
    brand_excluded = not office and bool(brk) and any(brokerage_domain(d, brk) for d in sorted(pool.ex_dom))
    if want_email and brand_excluded:
        run.note("brokerage_domain_excluded")
    if (want_email and (office or brk) and not brand_excluded and not run.verifier_down and not _verifier_down()
            and not (office and (pool.excluded(office) or pool.known_catch_all(office)))):
        params: dict[str, Any] = {"first_name": first, "last_name": last}
        params.update({"domain": office} if office else {"company": brk})
        cands = _hunter_candidates(_hunter(run, "email-finder", params), accept, pool, hunter_dom)
        if not cands and office:
            data = _hunter(run, "domain-search", {"domain": office, "limit": 10})
            cands = [c for c in _hunter_candidates(data, accept, pool, office)
                     if _hunter_name_ok(data, c[1], first, last)]
        pool.offer(cands, "hunter")
    if done():
        return

    # 2. Serper, 3. Tavily when Serper gave nothing usable
    words = " ".join(x for x in (f'"{first.title()} {last.title()}"', brk or "realtor", str(city or "").strip(), str(state or "").strip(),
                                 "email") if x)
    pages: list[tuple[int, str]] = []
    usable = False
    for source in ("serper", "tavily"):
        if done():
            return
        if source == "tavily" and (usable or not TAVILY_FOR_AGENTS):
            break
        data = _serper(run, f"{words} {_exclusions()}") if source == "serper" else _tavily(run, words)
        hits = _allowed_hits(_hits(data, source))
        cands, found_pages = _agent_hits(hits, first, last, office, brk, city, pref)
        usable = usable or bool(found_pages) or (want_email and bool(cands))
        pages += found_pages
        if want_email:
            pool.offer(cands, source, reserve=_page_reserve(run, bool(pages)))

    # 4. the agent's pages: the office's / brokerage's own site, the agent's own site
    for _rank, url in sorted(dict.fromkeys(pages)):
        if done() or run.pages >= MAX_PAGES:
            break
        if _nothing_to_verify(pool, want_email, wants_phone):
            break
        got = _page(run, url) or _direct_httpx_page(run, url)
        if not got:
            continue
        text, via = got
        own = agent_site_kind(url, first, last, office_domain=office, brokerage=brk) == "agent_site"
        names_brk = own and bool(brk) and _page_names(text, brk)
        if want_email:
            cands = [(pref(e), e, url) for e in emails_in(text)
                     if person_email_problem(e, first, last, office_domain=office, brokerage=brk,
                                             site_domain=base_domain(host_of(url)) if own else "", site_names_brokerage=names_brk) is None]
            pool.offer(cands, via)
        if wants_phone:
            pool.offer_phones(phones_near(text, _anchors(text, anchor, given), person=True), via, url)
    if GEMINI_SEARCH_FALLBACK and not done() and not pool.safe:
        gquery = " ".join(x for x in (f'"{person.strip()}"', f'"{brk}"' if brk else "", office or "", str(city or ""), str(state or ""), "real estate agent email") if x)
        ghits, gtext = _gemini_grounded_hits(run, gquery, key_tag=f"agent:{first}:{last}:{office or brk}:{city}:{state}")
        gcands, gpages_ranked = _agent_hits(ghits, first, last, office or "", brk or "", city, pref)
        gpages = [u for _, u in gpages_ranked]
        for url, title, snippet in ghits:
            if url not in gpages and ((office and _on(host_of(url), office)) or any(t in host_of(url) for t in (first, last)) or brokerage_domain(host_of(url), brk, office)):
                gpages.append(url)
        if not gcands and gtext and (brk or office) and (not brk or _page_names(gtext, brk) or (office and office in gtext.lower())):
            ev_url = gpages[0] if gpages else (f"https://{office}/" if office else "")
            if ev_url and not url_problem(ev_url):
                for e in emails_in(gtext):
                    if _email_prob_agent(e, first, last, office=office or "", brk=brk or "", site_url=ev_url, text=gtext) is None:
                        gcands.append((pref(e), e, ev_url))
        if want_email and gcands:
            pool.offer(gcands, "gemini_grounded", reserve=_page_reserve(run, bool(gpages)))
        for url in dict.fromkeys(gpages):
            if done() or run.pages >= MAX_PAGES:
                break
            if _nothing_to_verify(pool, want_email, wants_phone):
                break
            got = _page(run, url) or _direct_httpx_page(run, url)
            if not got:
                continue
            text, via = got
            own = agent_site_kind(url, first, last, office_domain=office, brokerage=brk) == "agent_site"
            names_brk = own and bool(brk) and _page_names(text, brk)
            if want_email:
                pool.offer([(pref(e), e, url) for e in emails_in(text)
                            if person_email_problem(e, first, last, office_domain=office, brokerage=brk,
                                                    site_domain=base_domain(host_of(url)) if own else "", site_names_brokerage=names_brk) is None], via)
            if wants_phone:
                pool.offer_phones(phones_near(text, _anchors(text, anchor, given), person=True), via, url)
    pool.flush()                                                    # the pages had their turn: what waited gets what is left
    if not pool.best and not pool.phone:
        run.note("no_candidates")


def _page_reserve(run: _Run, pages_known: bool) -> int:
    """Verifications a search result's candidates leave for the pages still to be read: one while a page of the person's / company's own
    site is known and may still be fetched (its address is the better evidence), else none (nothing waits when no page will be read)."""
    return 1 if pages_known and run.pages < MAX_PAGES else 0


def _nothing_to_verify(pool: _Pool, want_email: bool, want_phone: bool) -> bool:
    """True when a page could add nothing: only an e-mail is still wanted and no verification is left in this lookup, so whatever a page
    printed could not be verified (Jina / Firecrawl are not paid for it)."""
    if want_email and not want_phone and not pool.verifications_left():
        pool.run.note("verify_cap")
        return True
    return False


def _hunter_name_ok(data: Any, email: str, first: str, last: str) -> bool:
    """A domain-search entry counts only when Hunter names THIS person (and not as a generic inbox)."""
    for e in _hunter_entries(data)[0]:
        if str(e.get("value") or e.get("email") or "").strip().lower() == email:
            return (str(e.get("first_name") or "").strip().lower() == first and str(e.get("last_name") or "").strip().lower() == last
                    and str(e.get("type") or "personal").lower() != "generic")
    return False


def _page_names(text: str, brokerage: str) -> bool:
    """Does this page name the brokerage? (engine.presend_gate.verify_site on text already fetched: nothing more is requested.)"""
    from engine import presend_gate as pg
    return bool(pg.verify_site("page", {"name": brokerage}, fetch=lambda _d: text)[0])


def _agent_hits(hits: list[tuple[str, str, str]], first: str, last: str, office: str, brk: str, city: str | None,
                pref: Callable[[str], int]) -> tuple[list[tuple[int, str, str]], list[tuple[int, str]]]:
    """Candidates printed in allowed results (a webmail one only when the same result names the brokerage or the city), and the agent's
    pages among them (their own site first, then office / brokerage pages that name them)."""
    cands: list[tuple[int, str, str]] = []
    pages: list[tuple[int, str]] = []
    surname = fls._letters(last)
    for url, title, text in hits:
        for e in emails_in(f"{title} {text}"):
            if _split(e)[1] in fls._FREE_DOMAINS and not corroborated(f"{title} {text} {url}", brk, city):
                continue
            if person_email_problem(e, first, last, office_domain=office, brokerage=brk) is None:
                cands.append((pref(e), e, url))
        kind = agent_site_kind(url, first, last, office_domain=office, brokerage=brk)
        if kind and (kind == "agent_site" or surname in fls._letters(f"{title} {text} {urlsplit(url).path}")):
            pages.append(({"agent_site": 0, "office": 1, "brokerage": 2}[kind], url))
    return cands, pages


# ======================================================================================================================================
# a cash-buyer company
# ======================================================================================================================================
def find_company_contact(company: str, *, person: str | None = None, domain: str | None = None, city: str | None = None,
                         state: str | None = None, dry: bool = False, now: datetime | None = None, exclude: Iterable[str] = (),
                         want_email: bool = True, want_phone: bool = True) -> dict[str, Any]:
    """The same shape as find_agent_email for a company (an LLC buyer, an investor firm): an address on its own domain (`domain`, else
    one found as its own site among the search results), or webmail its own site prints; a named `person` of the company first. A name
    that doesn't read as an organization is refused unless `domain` is given. Tavily only with CONTACT_ENRICHMENT_TAVILY_COMPANIES=on.
    Never raises."""
    run = _Run(fls._aware(now), bool(dry), provider_caps())
    run.hunter_ok = hunter_market(city)                             # v7.4: Columbus / Detroit buyer domains only
    pool = _Pool(run, exclude)
    if not run.dry and want_email and not want_phone and _verifier_down():
        _mark_verifier_down(run)                                    # nothing found now could be verified: no paid step is bought
        return pool.result()
    try:
        _company(run, pool, company, person=person, domain=domain, city=city, state=state, want_email=want_email, want_phone=want_phone)
    except Exception as exc:                                        # noqa: BLE001 - a lookup never stops the caller
        run.note(f"error:{type(exc).__name__}")
    return pool.result()


def _company(run: _Run, pool: _Pool, company: str, *, person: str | None, domain: str | None, city: str | None, state: str | None,
             want_email: bool, want_phone: bool) -> None:
    name = " ".join(str(company or "").split())
    cdom = domain_param(domain)
    toks = company_tokens(name)
    if not toks or (not looks_like_organization(name) and not cdom):
        run.note("not_an_organization")
        return
    # A name that could be a person's ("QUINN SAMPLE LLC") is searched for only in its recorded legal form, and with no domain given its
    # site must name it that way (discover_company_domain): a namesake's site and the bare name, a private person's, are never used.
    person_like = name_shaped(name)
    pfirst, plast = fls._name_parts(person) if person else ("", "")
    anchors = [_company_anchor(toks)] + ([_person_anchor(pfirst, plast)] if pfirst else [])

    def done() -> bool:
        return pool.done(want_email, want_phone) or (run.verifier_down and want_email and not want_phone)

    def pref(email: str) -> int:
        local, dom = _split(email)
        if pfirst and fls.name_local_match(local, pfirst, plast):
            return 0
        return 2 if dom in fls._FREE_DOMAINS else 1

    def accept_for(d: str) -> Callable[[dict[str, Any], str], int | None]:
        def accept(entry: dict[str, Any], email: str) -> int | None:
            return pref(email) if company_email_problem(email, company_domain=d) is None else None
        return accept

    hunted: set[str] = set()

    def hunter(d: str) -> None:
        if not want_email or run.verifier_down or d in hunted or pool.excluded(d) or pool.known_catch_all(d):
            return                                                  # Hunter only yields e-mails: none could be verified once the verifier is down
        hunted.add(d)
        cands: list[tuple[int, str, str]] = []
        if pfirst:
            cands = _hunter_candidates(_hunter(run, "email-finder", {"first_name": pfirst, "last_name": plast, "domain": d}),
                                       accept_for(d), pool, d)
        if not cands:
            cands = _hunter_candidates(_hunter(run, "domain-search", {"domain": d, "limit": 10}), accept_for(d), pool, d)
        pool.offer(cands, "hunter")

    # 1. Hunter on a known domain
    if cdom:
        hunter(cdom)
    if done():
        return

    # 2. Serper (its results may name the company's own site), 3. Tavily when allowed and Serper gave nothing usable
    shown = _formal_display(name) if person_like else " ".join(t.title() for t in toks)
    words = " ".join(x for x in (f'"{shown}"', person.strip() if person and pfirst else "",
                                 str(city or "").strip(), str(state or "").strip(), "email") if x)
    pages: list[str] = []
    usable = False
    for source in ("serper", "tavily"):
        if done():
            return
        if source == "tavily" and (usable or not _tavily_for_companies()):
            break
        data = _serper(run, f"{words} {_exclusions()}") if source == "serper" else _tavily(run, words)
        hits = _allowed_hits(_hits(data, source))
        if not cdom:
            found = discover_company_domain(hits, name, city=city, state=state)
            if found:
                cdom = found[0]
                run.note("domain_discovered")
                hunter(cdom)
            elif person_like:
                run.note("personal_name_entity")                    # no site names the LLC as recorded: nothing is taken for it
        cands = []
        for url, title, text in hits:
            on_site = bool(cdom) and _on(host_of(url), cdom)
            for e in emails_in(f"{title} {text}"):
                if company_email_problem(e, company_domain=cdom, on_company_site=on_site) is None:
                    cands.append((pref(e), e, url))
            if on_site:
                pages.append(url)
        usable = usable or bool(pages or cdom) or (want_email and bool(cands))
        if want_email:
            pool.offer(cands, source, reserve=_page_reserve(run, bool(pages or cdom)))   # with a domain, its home page at least is read

    # 4. the company's own pages (its home page when no result points there)
    if cdom and not pages:
        pages.append(f"https://{cdom}/")
    for url in dict.fromkeys(pages):
        if done() or run.pages >= MAX_PAGES:
            break
        if _nothing_to_verify(pool, want_email, want_phone):
            break
        got = _page(run, url) or _direct_httpx_page(run, url)
        if not got:
            continue
        text, via = got
        if want_email:
            pool.offer([(pref(e), e, url) for e in emails_in(text)
                        if company_email_problem(e, company_domain=cdom, on_company_site=True) is None], via)
        if want_phone:
            pool.offer_phones(phones_near(text, _anchors(text, anchors), person=False), via, url)
    if GEMINI_SEARCH_FALLBACK and not done() and not pool.safe:
        gquery = " ".join(x for x in (f'"{shown}"', cdom or "", str(city or ""), str(state or ""), "official website contact email phone") if x)
        ghits, gtext = _gemini_grounded_hits(run, gquery, key_tag=f"co:{shown}:{cdom}:{city}:{state}")
        if not cdom:
            found = discover_company_domain(ghits, name, city=city, state=state)
            if found:
                cdom = found[0]
                run.note("domain_discovered")
        gcands: list[tuple[int, str, str]] = []
        gpages: list[str] = []
        for url, title, snippet in ghits:
            on_site = bool(cdom) and _on(host_of(url), cdom)
            for e in emails_in(f"{title} {snippet}"):
                if company_email_problem(e, company_domain=cdom, on_company_site=on_site) is None:
                    gcands.append((pref(e), e, url))
            if on_site:
                gpages.append(url)
        if not gcands and gtext and cdom:
            ev_url = f"https://{cdom}/"
            if not url_problem(ev_url):
                for e in emails_in(gtext):
                    if company_email_problem(e, company_domain=cdom, on_company_site=True) is None:
                        gcands.append((pref(e), e, ev_url))
        if cdom and not gpages:
            gpages.append(f"https://{cdom}/")
        if want_email and gcands:
            pool.offer(gcands, "gemini_grounded", reserve=1 if gpages else 0)
        for url in dict.fromkeys(gpages):
            if done() or run.pages >= MAX_PAGES:
                break
            got = _page(run, url) or _direct_httpx_page(run, url)
            if not got:
                continue
            text, via = got
            if want_email:
                pool.offer([(pref(e), e, url) for e in emails_in(text)
                            if company_email_problem(e, company_domain=cdom, on_company_site=True) is None], via)
            if want_phone:
                pool.offer_phones(phones_near(text, _anchors(text, anchors), person=False), via, url)
    pool.flush()                                                    # the pages had their turn: what waited gets what is left
    if not pool.best and not pool.phone:
        run.note("no_candidates")


# ======================================================================================================================================
# the budget, for the operator and the hooks
# ======================================================================================================================================
def budget_status(now: datetime | None = None, *, live: bool = False) -> dict[str, Any]:
    """Per provider: this month's calls on record ("used"), the cap, and the provider's own remaining credits when known ("remaining":
    from the one-hour cache; `live=True` reads the free balance endpoints when that cache is stale). Jina adds its metered tokens; the
    Emailable and MillionVerifier balances come from engine.email_verifier. Counts only: no key, no account e-mail."""
    run = _Run(fls._aware(now), not live, provider_caps())
    out: dict[str, Any] = {}
    for p in SOURCES:
        out[p] = {"used": fls.used(p, run.now), "cap": run.caps[p],
                  "remaining": _remaining(p, run) if p in CREDIT_RESERVE else None}
    out["jina"].update(tokens_used=int(_meter("jina_tokens", run.now)), token_cap=run.caps["jina_tokens"])
    for v in VERIFIER_CREDITS:
        out[v] = {"remaining": _remaining(v, run)}
    out["millionverifier"].update(used=fls.used("millionverifier", run.now), cap=ev.millionverifier_cap())
    return out
