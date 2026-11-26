"""Mandatory pre-send gate for the Mac-local national sender (operator 2026-11-23, after 329 Earl Rd NW bounced 550 5.4.1 and turned out
bank-owned). Ported from the research scratch file `premerge.py` (brokerage-domain match, structured REO / short-sale check, live site check)
and extended with the role-inbox and MX gates, so the daemon itself, not a merge script, refuses a bad item before any e-mail leaves.

  * Deals (`deal_gate`): role inbox / relay -> MX -> brokerage domain (a custom-domain agent e-mail must match the agent's CURRENT brokerage;
    free webmail can't be checked and passes) -> structured REO / bank-owned / short-sale evidence. An item that carries no brokerage or REO
    evidence at all is "unverified" and is refused too (fail closed), unless `require_verified=False` (tests).
  * Partners (`partner_gate`): role inbox / relay and MX only.
  * Every live check (DNS, the one-page site fetch) runs under a hard 30-second time box (`NET_TIMEOUT`, `run_timeboxed`), so a hung resolver
    or web server can never hang the daemon: a timeout is a "hold" (try again later), never a send and never a bounce.

No database, no network except DNS and the optional one-page site check; pure functions that take the queue item as data.
"""
from __future__ import annotations

import html as _html
import re
import threading
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from core import mail
from engine import cold_guard

NET_TIMEOUT = 30.0                      # seconds: the hard ceiling for every live check
USER_AGENT = "njw-deal-desk-domain-check/1.0 (one page, checks which brokerage a domain names)"

FREE = {"gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "icloud.com",
        "me.com", "mac.com", "aol.com", "comcast.net", "att.net", "sbcglobal.net", "bellsouth.net", "protonmail.com", "proton.me",
        "verizon.net"}
BRANDS = {  # brokerage brand words -> e-mail domain tokens that legitimately belong to that brand
    "keller williams": ["kw", "kellerwilliams", "kwrealty"], "re/max": ["remax"], "remax": ["remax"],
    "coldwell banker": ["coldwellbanker", "cbrealty", "cb", "kingthompson", "cbhomes"],
    "exp realty": ["exprealty", "exp"], "century 21": ["century21", "c21"], "berkshire hathaway": ["bhhs", "berkshirehathaway"],
    "howard hanna": ["howardhanna"], "sibcy cline": ["sibcycline"], "comey": ["comey"], "huff": ["huff"], "f.c. tucker": ["talktotucker", "tucker"],
    "realty one": ["realtyonegroup", "realtyone"], "redfin": ["redfin"], "compass": ["compass"], "homesmart": ["homesmart"], "epique": ["epique"],
    "real broker": ["joinreal", "therealbrokerage", "real"], "fathom": ["fathomrealty", "fathom"],
    "united real estate": ["unitedrealestate", "ure"], "better homes": ["bhgre", "bhg"], "era ": ["era"], "weichert": ["weichert"],
    "crye-leike": ["crye-leike", "crye", "cryeleike"], "exit realty": ["exitrealty", "exit"], "samson properties": ["samsonproperties"],
    "realty executives": ["realtyexecutives"], "carpenter": ["carpenter"], "encore": ["encore"],
}
STOP = {"realty", "real", "estate", "group", "the", "and", "llc", "inc", "company", "co", "properties", "property", "homes", "home", "team",
        "of", "realtors", "realtor", "associates", "brokerage", "broker", "office", "services", "partners", "premier", "elite", "select"}

REO_RE = re.compile(r"real\s*estate\s*owned|realestateowned|\breo\b|bank[- ]?owned|lender[- ]?owned|foreclos|auction|\bhud\b|short\s*sale|shortsale", re.I)
COMPLEX_RE = re.compile(r"third[- ]party approval|court approval|court confirmation|bankruptcy|probate court", re.I)
# "Short Sale - No", "not a short sale", "privately owned" are the opposite of a hit
NEG_RE = re.compile(r"short\s*sale\s*[-:]?\s*no\b|not\s+a\s+short\s*sale|no\s+short\s*sale|private(ly)?\s+owned|standard(\s*\(private\))?", re.I)
_PLAIN_VALUE = re.compile(r"\s*(no|none|standard|standard sale|n/?a|cash, conventional|cash|conventional|fha|va|.*\bconventional\b.*)\s*", re.I)


# -- the hard time box ---------------------------------------------------------------------------------------------------------------
def run_timeboxed(fn: Callable[[], Any], seconds: float = NET_TIMEOUT) -> Any:
    """Run `fn` and give up after `seconds`: raises TimeoutError. The worker is a daemon thread, so a hung lookup is abandoned, never waited
    for, and can't keep the process alive."""
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = fn()
        except BaseException as exc:                            # noqa: BLE001 - re-raised in the caller
            box["error"] = exc
    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError(f"timed out after {seconds:g} s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


# -- brokerage domain ----------------------------------------------------------------------------------------------------------------
def domain_of(value: str | None) -> str:
    s = (value or "").lower().strip()
    if "@" in s:
        s = s.split("@")[-1]
    s = re.sub(r"^https?://", "", s).split("/")[0]
    return re.sub(r"^www\.", "", s)


def brokerage_email(email: str | None, office: dict | None, broker: dict | None = None) -> tuple[bool, str]:
    """A custom-domain agent e-mail must match the agent's CURRENT brokerage on the listing (office name, office e-mail / web domain,
    broker name, or a known brand alias). Free webmail can't be checked and passes."""
    dom = domain_of(email)
    if not dom:
        return False, "no e-mail"
    if dom in FREE:
        return True, "free webmail (not checkable)"
    office, broker = office or {}, broker or {}
    names = " ".join(x for x in (office.get("name"), broker.get("name")) if x).lower()
    odoms = {domain_of(office.get("email")), domain_of(office.get("href"))} - {""}
    core = dom.rsplit(".", 1)[0]                                # "charles-realestate", "howardhanna", "kw"

    def base(d: str) -> str:
        return d.rsplit(".", 1)[0].split(".")[-1]
    if dom in odoms or any(base(d) == base(dom) for d in odoms):
        return True, "matches the office's own domain"
    for brand, toks in BRANDS.items():
        if re.search(r"(?<![a-z])" + re.escape(brand.strip()) + r"(?![a-z])", names) and any(
                t == core or core.startswith(t) or t in core.split("-") or (len(t) > 3 and t in core) for t in toks):
            return True, f"matches brand {brand.strip()}"
    words = [w for w in re.findall(r"[a-z0-9]+", names) if len(w) >= 4 and w not in STOP]
    squash = core.replace("-", "")
    if any(w in squash for w in words):
        return True, "domain carries the office name"
    return False, f"e-mail domain {dom} doesn't match current brokerage '{office.get('name') or broker.get('name') or '?'}'"


def fetch_page(dom: str, timeout: float = NET_TIMEOUT) -> str:
    """One page, the domain's home page, with an honest User-Agent, under the hard time box."""
    def go() -> str:
        req = urllib.request.Request(f"https://{dom}", headers={"User-Agent": USER_AGENT})
        # certifi's bundle (core.mail.ssl_context): the python.org macOS build has no CA store, so ssl.create_default_context() failed every site
        # with CERTIFICATE_VERIFY_FAILED and the gate then refused valid team / personal-domain agents as "stale brokerage" (2026-11-25).
        with urllib.request.urlopen(req, timeout=timeout, context=mail.ssl_context()) as resp:
            return resp.read(300_000).decode("utf-8", "replace")
    return run_timeboxed(go, timeout)


def verify_site(dom: str, office: dict | None, agent: str | None = None, fetch: Callable[[str], str] | None = None,
                timeout: float = NET_TIMEOUT) -> tuple[bool, str]:
    """A personal / team domain counts as current only when its own site names the listing's current brokerage."""
    try:
        page = (fetch or (lambda d: fetch_page(d, timeout)))(dom)
    except Exception as exc:                                    # noqa: BLE001 - unreadable = not confirmed
        return False, f"site unreadable ({type(exc).__name__})"
    text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", page or ""))).lower()
    if len(text) < 200:
        return False, "site empty / unreadable"
    names = ((office or {}).get("name") or "").lower()
    branded = [(b.strip(), bt) for b, bt in BRANDS.items() if re.search(r"(?<![a-z])" + re.escape(b.strip()) + r"(?![a-z])", names)]
    if branded:         # the office is a known brand: only the brand itself counts (city words prove nothing)
        toks = [x for b, bt in branded for x in (b, *[y for y in bt if len(y) > 3])]
    else:
        toks = [w for w in re.findall(r"[a-z0-9]+", names) if len(w) >= 5 and w not in STOP]
    hit = next((k for k in toks if re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", text)), None)
    return (True, f"site names '{hit}'") if hit else (False, "site doesn't name the current brokerage")


# -- REO / short sale ----------------------------------------------------------------------------------------------------------------
def reo_reasons(raw: dict) -> list[str]:
    """Structured special-conditions fields (details "Special Listing Conditions" / "Short Sale" values, tags, flags) plus remarks text; any
    REO / bank-owned / foreclosure / auction / HUD / short-sale hit is a reason. "Short Sale: No" and "Short Sale - No" are NOT hits."""
    out: list[str] = []
    for d in raw.get("details") or []:
        for t in d.get("text") or []:
            k, _, v = str(t).partition(":")
            if re.search(r"short\s*sale|bank[- ]?owned|foreclos|\breo\b", k, re.I) and re.fullmatch(r"\s*(yes|true|y)\s*", v, re.I):
                out.append(f"{k.strip()}: {v.strip()}")                  # "Short Sale: Yes" (the research script read only the value's words)
                continue
            if (re.search(r"special listing conditions|short sale|sale type|listing terms|ownership|bank owned|foreclosure|reo", k, re.I)
                    and v.strip() and not _PLAIN_VALUE.fullmatch(v) and REO_RE.search(NEG_RE.sub(" ", v))):
                out.append(f"{k.strip()}: {v.strip()[:60]}")
    tags = " ".join(raw.get("tags") or []).lower()
    if re.search(r"foreclos|bank_owned|reo|short_sale|auction", tags):
        out.append("tag: " + tags[:80])
    flags = raw.get("flags") or {}
    if flags.get("is_foreclosure") or flags.get("is_short_sale"):
        out.append("flag: foreclosure / short sale")
    text = NEG_RE.sub(" ", ((raw.get("description") or {}).get("text") or ""))
    m = REO_RE.search(text)
    if m:
        out.append(f"remarks: '{m.group(0)}'")
    return out


def complex_sale(raw: dict) -> list[str]:
    text = ((raw.get("description") or {}).get("text") or "") + " " + " ".join(str(t) for d in raw.get("details") or [] for t in d.get("text") or [])
    return [m.group(0) for m in COMPLEX_RE.finditer(text)][:2]


# -- what a queue item carries --------------------------------------------------------------------------------------------------------
def stored_brokerage(item: dict[str, Any], *, live: bool = False, fetch: Callable[[str], str] | None = None) -> tuple[str, str]:
    """("ok" | "stale" | "missing", why). Free webmail passes. With an `office` record on the item (audit.office / item.office) the match is computed
    (and, when it fails and `live`, the domain's own site is asked); otherwise the merge-time verdict string (`audit.brokerage_check`) is read."""
    audit = item.get("audit") or {}
    to = item.get("to") or ""
    dom = domain_of(to)
    if dom in FREE:
        return "ok", "free webmail (not checkable)"
    office = audit.get("office") or item.get("office")
    if isinstance(office, dict):
        ok, why = brokerage_email(to, office, audit.get("broker") or item.get("broker"))
        if ok:
            return "ok", why
        if live:
            ok2, why2 = verify_site(dom, office, item.get("agent_name"), fetch=fetch)
            if ok2:
                return "ok", f"{why}; {why2}"
            return "stale", f"{why}; {why2}"
        return "stale", why
    text = audit.get("brokerage_check")
    if isinstance(text, str) and text.strip():
        t = text.lower()
        if "-> site names" in t or t.startswith(("matches", "domain carries", "free webmail")):
            return "ok", text[:100]
        if "doesn't match" in t or "doesn’t match" in t or t.startswith(("stale", "mismatch", "fail")):
            return "stale", text[:140]
    return "missing", f"no brokerage verification on record for {dom}"


def stored_reo(item: dict[str, Any]) -> tuple[str, str]:
    """("ok" | "reo" | "missing", why) from the evidence on the item: a full `audit.raw` listing record, the merge-time `audit.reo_check` verdict,
    the screen's `verify.listing` flag and the quoted listing remark."""
    audit = item.get("audit") or {}
    reasons: list[str] = []
    known = False
    raw = audit.get("raw")
    if isinstance(raw, dict):
        reasons += reo_reasons(raw)
        known = True
    check = audit.get("reo_check")
    if isinstance(check, str) and check.strip():
        known = True
        if not check.lower().startswith("clean"):
            reasons.append(check[:80])
    listing = ((audit.get("verify") or {}).get("listing") or {})
    flag = listing.get("reo_auction_wholesale_firm_multiunit")
    if isinstance(flag, bool):
        known = True
        if flag:
            reasons.append("screen: REO / auction / wholesale-firm language in the listing")
    remark = audit.get("remark_fact")
    if isinstance(remark, str) and remark.strip():
        reasons += reo_reasons({"description": {"text": remark}})
    if reasons:
        return "reo", "; ".join(dict.fromkeys(reasons))[:140]
    return ("ok", "no REO / short-sale evidence") if known else ("missing", "no REO check on record")


# -- the gate ------------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Gate:
    ok: bool
    kind: str            # ok | role_inbox | dead_mx | mx_unavailable | stale_brokerage | unverified_brokerage | reo | unverified_reo
    reason: str

    @property
    def hold(self) -> bool:
        """A temporary condition (a time-out): try again later. Everything else that is not ok is refused until the item's evidence changes."""
        return self.kind == "mx_unavailable"

    def text(self) -> str:
        return f"pre-send gate [{self.kind}]: {self.reason}"


def mx_gate(to: str, *, live: bool, timeout: float = NET_TIMEOUT) -> Gate:
    why = cold_guard.risky_address(to)
    if why:
        return Gate(False, "role_inbox", why)
    if live:
        try:
            dead = run_timeboxed(lambda: cold_guard.dead_domain(to), timeout)
        except TimeoutError:
            return Gate(False, "mx_unavailable", f"DNS check timed out after {timeout:g} s; will retry")
        except Exception as exc:                                # noqa: BLE001 - no resolver / network down
            return Gate(False, "mx_unavailable", f"DNS lookup unavailable ({type(exc).__name__}); will retry")
        if dead:
            return Gate(False, "dead_mx", f"DNS: {dead}")
    return Gate(True, "ok", "role inbox and MX clear")


def partner_gate(item: dict[str, Any], *, live: bool = True, timeout: float = NET_TIMEOUT) -> Gate:
    """Partners: role inbox / relay and MX only."""
    return mx_gate(str(item.get("to") or ""), live=live, timeout=timeout)


def deal_gate(item: dict[str, Any], *, live: bool = True, require_verified: bool = True, timeout: float = NET_TIMEOUT,
              fetch: Callable[[str], str] | None = None) -> Gate:
    """Deals: role inbox -> MX -> current-brokerage domain -> REO / short sale. `require_verified` refuses an item with no brokerage or REO
    evidence on record (a custom domain nobody checked; a listing nobody screened)."""
    base = mx_gate(str(item.get("to") or ""), live=live, timeout=timeout)
    if not base.ok:
        return base
    state, why = stored_brokerage(item, live=live, fetch=fetch)
    if state == "stale":
        return Gate(False, "stale_brokerage", why)
    if state == "missing" and require_verified:
        return Gate(False, "unverified_brokerage", why)
    state, why2 = stored_reo(item)
    if state == "reo":
        if item.get("allow_reo_double_close") is True:          # an explicit, per-item operator decision: a high-spread REO we mean to double-close
            return Gate(True, "ok", f"REO allowed by allow_reo_double_close ({why2[:60]}); brokerage domain and MX clear")
        return Gate(False, "reo", why2)
    if state == "missing" and require_verified and item.get("allow_reo_double_close") is not True:
        return Gate(False, "unverified_reo", why2)
    return Gate(True, "ok", "brokerage domain and REO checks clear")


def followup_gate(item: dict[str, Any], *, live: bool = True, timeout: float = NET_TIMEOUT) -> Gate:
    """A bump to an address that already took our first e-mail without bouncing: role inbox and MX again, plus the evidence the item DOES carry
    (a stale brokerage domain or REO still stops it). Missing evidence passes: the first e-mail was delivered."""
    base = mx_gate(str(item.get("to") or ""), live=live, timeout=timeout)
    if not base.ok:
        return base
    state, why = stored_brokerage(item)
    if state == "stale":
        return Gate(False, "stale_brokerage", why)
    state, why = stored_reo(item)
    if state == "reo" and item.get("allow_reo_double_close") is not True:
        return Gate(False, "reo", why)
    return Gate(True, "ok", "follow-up gate clear")
