"""Fail-closed e-mail verifier with a 30-day SQLite cache.

Providers (in order): MyEmailVerifier, Emailable, CampaignKit, MillionVerifier. A provider that
errors, times out or is out of quota falls through to the next one; if none
answers the result is UNVERIFIED_FAIL_CLOSED. Nothing but SAFE_TO_EMAIL may be
cold-mailed.

MillionVerifier (paid per check) is asked only while its own balance shows a credit and after one
check is claimed in the shared monthly ledger (budgets.millionverifier_checks_month). MyEmailVerifier,
Emailable and MillionVerifier carry their key in the URL, so every provider's network errors are
re-raised without their text: no key ever reaches an exception, a log or a result.

verify(email) is what the live sender calls at send time: the first provider that answers decides.
verify(email, patient=True) is for enrichment and refills (never the send path), where waiting is fine:
Emailable's HTTP 249 ("Try Again ... send your request again"; its docs say a retry within 5 minutes
does not count against usage) is asked again after about 15 s and 30 s, and a MyEmailVerifier
"unknown" / "grey-listed" answer (it could not tell, unlike a catch-all domain) goes to the next
providers before it can stand as a catch-all. The cache keeps each answer's raw status in a side
table (verified_raw), so a patient check re-asks a cached MyEmailVerifier "unknown" once; the
`verified` table itself keeps its four columns, because a sender still running older code writes it
by position.
"""
from __future__ import annotations

import os
import re
import hashlib
import contextlib
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple

import requests

from core.config import load_dotenv

SAFE = "SAFE_TO_EMAIL"
CATCH_ALL = "CATCH_ALL_OR_SMS_ONLY"
INVALID = "INVALID_BLOCKED"
FAIL_CLOSED = "UNVERIFIED_FAIL_CLOSED"

CACHE_PATH = Path(__file__).resolve().parent.parent / "state" / "email_verify_cache.db"
LOCAL_MX_FALLBACK = os.environ.get("EMAIL_LOCAL_MX_FALLBACK", "on").strip().lower() not in ("0", "off", "false", "no")
_RFC_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")
_ROLE_TRAP_LOCALS = frozenset({
    "abuse", "admin", "administrator", "auto", "automated", "billing", "bounce", "bounces", "compliance",
    "customerservice", "devnull", "do-not-reply", "donotreply", "feedback", "help", "helpdesk", "hostmaster",
    "legal", "listserv", "mail", "mailer-daemon", "marketing", "news", "newsletter", "no-reply", "nobody",
    "noreply", "notifications", "notify", "null", "postmaster", "privacy", "remove", "replies", "root",
    "security", "spam", "subscribe", "support", "sysadmin", "test", "unsubscribe", "webmaster",
})
_LOCAL_DISPOSABLE = frozenset({
    "10minutemail.com", "burnermail.io", "dispostable.com", "fakeinbox.com", "getairmail.com", "getnada.com",
    "guerrillamail.com", "guerrillamail.net", "maildrop.cc", "mailinator.com", "mailnesia.com", "mintemail.com",
    "mohmal.com", "mytemp.email", "sharklasers.com", "temp-mail.org", "tempmail.com", "throwaway.email",
    "trashmail.com", "yopmail.com",
})
_SINKHOLE_HOSTS = frozenset({"localhost", "localdomain", "invalid", "example.com", "example.net", "example.org"})
# v7.4 (operator): verdicts are kept for good (a bounce is recorded on its own lists); EMAIL_VERIFY_TTL_DAYS sets a finite age if wanted.
def _ttl() -> float:
    raw = os.environ.get("EMAIL_VERIFY_TTL_DAYS", "").strip()
    try:
        return float(raw) * 86400 if raw else float("inf")
    except ValueError:
        return float("inf")


TTL_SECONDS = _ttl()
TIMEOUT = 15

MEV = "myemailverifier"
UNSURE = frozenset({"unknown", "grey-listed", "greylisted"})   # raw statuses that mean "could not tell", not "the domain accepts all"
RECHECKED = " (rechecked)"           # added to a held MyEmailVerifier status once the other providers were asked: never re-asked again
PATIENT_WAITS: tuple[float, ...] = (15.0, 30.0)               # Emailable 249: asked again after ~15 s, then ~30 s, then the next provider
SLEEP: Callable[[float], None] = time.sleep                    # tests replace it


class Answer(NamedTuple):
    """One provider's verdict and its own status word (lower-case: "valid", "unknown", "accept_all" ...), kept in the cache."""
    verdict: str
    raw: str


def _is_truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "y"}
    return False


class ProviderError(Exception):
    pass


class OutOfCredits(ProviderError):
    """The provider explicitly reported an exhausted balance."""


def _balance_key(provider, key):
    return "verifier:balance:" + provider + ":" + hashlib.sha256(key.encode()).hexdigest()[:16]


def note_balance(provider, key, balance):
    from engine import free_lead_sourcing as fls
    if key and isinstance(balance, (int, float)) and not isinstance(balance, bool):
        try:
            fls._store(_balance_key(provider, key), float(balance))
        except (OSError, sqlite3.Error):
            pass  # The current request still skips this provider and can use the next one.


def zero_balance(provider, key):
    from engine import free_lead_sourcing as fls
    return fls._cached(_balance_key(provider, key), max_age_days=1/24) == 0


class StillVerifying(ProviderError):
    """Emailable's HTTP 249: the check is taking longer than normal; the same request, sent again within 5 minutes, gets the answer.
    A ProviderError, so a plain verify() falls through to the next provider exactly as it always did."""


def _send(name: str, method: str, url: str, **kw: Any) -> requests.Response:
    """One provider request. A requests error's text quotes the URL, and three providers carry their key in it: re-raised as a bare
    ProviderError (the provider's name only, no chained cause), the same fall-through to the next provider."""
    try:
        response = getattr(requests, method)(url, timeout=TIMEOUT, **kw)
        if name == "campaignkit":
            from engine.desk_alerts import provider_failure
            provider_failure("CampaignKit", response.status_code)
        return response
    except requests.RequestException:
        raise ProviderError(f"{name} network") from None


def _get_json(resp: requests.Response) -> dict:
    if resp.status_code == 402:
        raise OutOfCredits("provider reports no credits")
    if resp.status_code != 200:
        raise ProviderError(f"http {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as e:
        raise ProviderError("bad json") from e
    if not isinstance(data, dict):
        raise ProviderError("unexpected body")
    message = " ".join(str(data.get(k) or "") for k in ("error", "message", "Status", "status") if isinstance(data.get(k), str))
    if re.search(r"\b(?:insufficient|not\s+(?:have\s+)?enough|no|zero|out of) credits?\b|\bcredits? (?:exhausted|depleted)\b|\b(?:limit|quota) (?:reached|exceeded)\b", message, re.I):
        raise OutOfCredits("provider reports no credits")
    return data


def classify_mev(d: dict) -> str:
    status = str(d.get("Status", "")).strip().lower()
    catch_all = _is_truthy(d.get("catch_all"))
    disposable = _is_truthy(d.get("Disposable_Domain"))
    if status == "invalid" or disposable:
        return INVALID
    if catch_all or status in {"catch all", "catch-all", "unknown", "grey-listed", "greylisted"}:
        return CATCH_ALL
    if status == "valid":
        return SAFE
    raise ProviderError(f"unrecognised status {status!r}")  # quota / error text -> next provider


def classify_emailable(d: dict) -> str:
    state = d.get("state")
    if state == "undeliverable" or d.get("disposable") is True:
        return INVALID
    if d.get("accept_all") is True or state in {"risky", "unknown"}:
        return CATCH_ALL
    if state == "deliverable" and d.get("accept_all") is False and d.get("disposable") is False:
        return SAFE
    raise ProviderError(f"unrecognised state {state!r}")


def _campaignkit_row(d: dict) -> dict:
    row = d
    if isinstance(d.get("results"), list) and d["results"]:
        row = d["results"][0]
    elif isinstance(d.get("data"), list) and d["data"]:
        row = d["data"][0]
    elif isinstance(d.get("data"), dict):
        row = d["data"]
    if isinstance(row.get("result"), dict):                       # the live shape: results[0].result.{classifier, score, description}
        row = row["result"]
    return row


def _campaignkit_desc(row: dict) -> str:
    desc = row.get("description", "")
    return " ".join(map(str, desc)) if isinstance(desc, (list, tuple)) else str(desc)


def classify_campaignkit(d: dict) -> str:
    row = _campaignkit_row(d)
    classifier = str(row.get("classifier", "")).lower()
    desc = _campaignkit_desc(row)
    if classifier == "invalid":
        return INVALID
    if "catchAll" in desc or classifier == "risky":
        return CATCH_ALL
    if classifier == "valid" and row.get("score") == 10:
        return SAFE
    raise ProviderError(f"unrecognised classifier {classifier!r}")


# The raw status each answer is cached with: the provider's own word for what decided its verdict (a flag that made it a catch-all or
# INVALID wins over the status beside it), lower-case. Only MyEmailVerifier's unknown / grey-listed (UNSURE) changes what verify() does.
def mev_raw(d: dict) -> str:
    status = str(d.get("Status", "")).strip().lower()
    if status == "invalid":
        return status
    if _is_truthy(d.get("Disposable_Domain")):
        return "disposable"
    if _is_truthy(d.get("catch_all")):
        return "catch all"                                        # the domain accepts all: a real catch-all, whatever the status says
    return status


def emailable_raw(d: dict) -> str:
    state = str(d.get("state") or "").strip().lower()
    if state != "undeliverable" and d.get("disposable") is True:
        return "disposable"
    if state != "undeliverable" and d.get("accept_all") is True:
        return "accept_all"
    return state


def campaignkit_raw(d: dict) -> str:
    row = _campaignkit_row(d)
    classifier = str(row.get("classifier", "")).strip().lower()
    return "catchall" if classifier != "invalid" and "catchAll" in _campaignkit_desc(row) else classifier


def millionverifier_raw(d: dict) -> str:
    return str(d.get("result", "")).strip().lower()


def _mev(email: str, key: str) -> Answer:
    d = _get_json(_send(MEV, "get", "https://api.myemailverifier.com/api/validate_single.php", params={"apikey": key, "email": email}))
    return Answer(classify_mev(d), mev_raw(d))


def _emailable(email: str, key: str) -> Answer:
    r = _send("emailable", "get", "https://api.emailable.com/v1/verify", params={"email": email, "api_key": key})
    if r.status_code == 249:
        raise StillVerifying("emailable 249")
    d = _get_json(r)
    return Answer(classify_emailable(d), emailable_raw(d))


def _campaignkit(email: str, key: str) -> Answer:
    try:
        d = _get_json(_send("campaignkit", "post", "https://api.campaignkit.cc/v1/email/validate",
                            headers={"Authorization": f"Bearer {key}"}, json={"emails": [email]}))
    except OutOfCredits:
        from engine.desk_alerts import provider_failure
        provider_failure("CampaignKit", 402)
        raise
    return Answer(classify_campaignkit(d), campaignkit_raw(d))


def classify_millionverifier(d: dict) -> str:
    result = str(d.get("result", "")).strip().lower()
    if str(d.get("error") or "").strip():
        raise ProviderError("millionverifier error")                  # no credits / bad key -> next provider
    if result in {"invalid", "disposable"}:
        return INVALID
    if result in {"catch_all", "unknown"}:
        return CATCH_ALL
    if result == "ok":
        return SAFE
    raise ProviderError(f"unrecognised result {result!r}")


def _millionverifier(email: str, key: str) -> Answer:
    d = _get_json(_send("millionverifier", "get", "https://api.millionverifier.com/api/v3/", params={"api": key, "email": email, "timeout": 10}))
    return Answer(classify_millionverifier(d), millionverifier_raw(d))


# v7.4: ZeroBounce (US endpoint, 100 free a month) first in the operator's waterfall: ZeroBounce -> MillionVerifier -> Emailable.
ZB_URL = "https://api-us.zerobounce.net/v2/validate"
ZB_INVALID = {"invalid", "spamtrap", "abuse", "do_not_mail"}


def classify_zerobounce(d: dict) -> str:
    err = str(d.get("error") or "").strip()
    if err:
        if re.search(r"credit", err, re.I):
            raise OutOfCredits("zerobounce reports no credits")
        raise ProviderError("zerobounce error")
    status = str(d.get("status") or "").strip().lower()
    if status == "valid":
        return SAFE
    if status in ZB_INVALID:
        return INVALID
    if status in {"catch-all", "catch_all", "unknown"}:
        return CATCH_ALL
    raise ProviderError(f"unrecognised status {status!r}")


def zerobounce_raw(d: dict) -> str:
    status = str(d.get("status") or "").strip().lower()
    return "unknown" if status == "unknown" else status.replace("_", "-")


def _zerobounce(email: str, key: str) -> Answer:
    d = _get_json(_send("zerobounce", "get", ZB_URL, params={"api_key": key, "email": email, "ip_address": ""}))
    return Answer(classify_zerobounce(d), zerobounce_raw(d))


PROVIDERS: list[tuple[str, str, Callable[[str, str], Answer]]] = [
    ("zerobounce", "ZEROBOUNCE_API_KEY", _zerobounce),
    (MEV, "MEV_API_KEY", _mev),
    ("emailable", "EMAILABLE_API_KEY", _emailable),
    ("campaignkit", "CAMPAIGNKIT_API_KEY", _campaignkit),
    ("millionverifier", "MILLIONVERIFIER_API_KEY", _millionverifier),
]


# Free balance reads: the MillionVerifier allowance below and the budget report (engine/contact_enrichment.budget_status). Only the number
# is returned: Emailable's account answer also holds its owner's e-mail.
CREDIT_READS: dict[str, tuple[str, str, str]] = {
    "millionverifier": ("https://api.millionverifier.com/api/v3/credits", "api", "credits"),
    "emailable": ("https://api.emailable.com/v1/account", "api_key", "available_credits"),
}


def providers() -> list[tuple[str, str, Callable[[str, str], Answer]]]:
    """PROVIDERS, or in the order `EMAIL_VERIFY_ORDER` names them (comma list; the cache is always read first). Operator 2026-12-04:
    "myemailverifier,campaignkit,emailable,millionverifier". A provider not named keeps its place after the named ones."""
    load_dotenv()
    wanted = [n.strip().lower() for n in os.environ.get("EMAIL_VERIFY_ORDER", "").split(",") if n.strip()]
    if not wanted:
        return PROVIDERS
    return sorted(PROVIDERS, key=lambda p: wanted.index(p[0]) if p[0] in wanted else len(wanted) + PROVIDERS.index(p))


def remaining_credits(provider: str) -> float | None:
    """The provider's own count of credits left, or None (no balance endpoint, no key, an error). Never raises; never returns the key."""
    read = CREDIT_READS.get(provider)
    env = next((e for name, e, _fn in PROVIDERS if name == provider), None)
    if read is None or env is None:
        return None
    load_dotenv()
    key = os.environ.get(env, "").strip()
    if not key:
        return None
    url, param, field_name = read
    try:
        data = _get_json(requests.get(url, params={param: key}, timeout=TIMEOUT))
    except (requests.RequestException, ProviderError, ValueError):
        return None
    if str(data.get("error") or "").strip():
        return None
    value = data.get(field_name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


# MillionVerifier is paid per check (prepaid credits), so like every paid provider it is claimed BEFORE the call in the shared monthly
# ledger (engine/free_lead_sourcing.claim, state/lead_sourcing_cache.db) under config/pilot_policy.yaml budgets.millionverifier_checks_month,
# and skipped while its own balance (read at most hourly, less the checks booked since) shows none. The other three providers are unchanged.
MV_CAP_DEFAULT = 200                    # checks a month when the pilot policy names none
MV_BUDGET_KEYS = ("millionverifier_checks_month", "millionverifier_verifications_month", "millionverifier_credits_month")
MV_BALANCE_KEY = "ce:credits:millionverifier"           # the same cached balance engine/contact_enrichment.budget_status reports
MV_BALANCE_DAYS = 1 / 24


def millionverifier_cap() -> int:
    """This month's MillionVerifier checks: the pilot policy's budget, else MV_CAP_DEFAULT."""
    try:
        from engine import quant_pricing as qp
        budgets = (qp.pilot_policy() or {}).get("budgets") or {}
    except Exception:                                           # noqa: BLE001 - an unreadable policy means the default
        budgets = {}
    for name in MV_BUDGET_KEYS:
        v = budgets.get(name) if isinstance(budgets, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            return int(v)
    return MV_CAP_DEFAULT


def _millionverifier_allowed() -> bool:
    """May MillionVerifier be asked now? Its balance must show a credit (None = unreadable: the claim still caps the month), then one check
    is claimed from the month's allowance. A ledger that can't be read or written skips it: fail closed, the result is never "safe"."""
    try:
        from engine import free_lead_sourcing as fls
        hit = fls._cached(MV_BALANCE_KEY, max_age_days=MV_BALANCE_DAYS)
        if isinstance(hit, dict):
            left = hit.get("remaining")
            left = (float(left) - max(0, fls.used("millionverifier") - int(hit.get("used_at") or 0))
                    if isinstance(left, (int, float)) and not isinstance(left, bool) else None)
        else:
            left = remaining_credits("millionverifier")
            fls._store(MV_BALANCE_KEY, {"remaining": left, "used_at": fls.used("millionverifier")})
        if left is not None and left < 1:
            return False
        return fls.claim("millionverifier", millionverifier_cap())
    except Exception:                                           # noqa: BLE001 - no ledger, no paid call
        return False


def _quota(name: str) -> Callable[[], bool]:
    """v7.4: a free-plan provider is asked only while its 85% counter has room (engine/api_quota, claimed before the call)."""
    def allowed() -> bool:
        if not QUOTA_CAPS:
            return True
        from engine import api_quota
        return api_quota.claim(name)
    return allowed


QUOTA_CAPS = True                       # v7.4 (pinned off for older fixtures)


def _mv_allowed() -> bool:
    return _millionverifier_allowed() and _quota("millionverifier")()


ALLOWANCE: dict[str, Callable[[], bool]] = {"millionverifier": _mv_allowed, "zerobounce": _quota("zerobounce"),
                                            "emailable": _quota("emailable")}


# The cache file is shared with whatever else runs on the machine: a sender still running older code (between a code-only sync and its
# restart, or after a rollback) writes `verified` BY POSITION ("INSERT OR REPLACE INTO verified VALUES (?,?,?,?)"), and other modules read
# it. So `verified` keeps exactly its four columns and is never ALTERed; each answer's raw status lives beside it in `verified_raw`, read
# only when its provider and checked_at match the verdict row (a row an older writer replaced since reads as having no raw status).
_VERIFIED_SQL = "CREATE TABLE IF NOT EXISTS verified (email TEXT PRIMARY KEY, verdict TEXT, provider TEXT, checked_at REAL)"
_RAW_SQL = "CREATE TABLE IF NOT EXISTS verified_raw (email TEXT PRIMARY KEY, provider TEXT, checked_at REAL, raw_status TEXT)"


def _has_raw_table(con: sqlite3.Connection) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verified_raw'").fetchone() is not None


def _db(path: Path) -> sqlite3.Connection:
    """The cache: `verified` (email, verdict, provider, checked_at), created if missing and never altered, and `verified_raw` (email,
    provider, checked_at, raw_status) beside it. A cache where the side table can't be created (read-only) is still used without it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30)                     # v5.8: shared by the sender, the orchestrator and the SMS refill worker
    try:
        con.execute("PRAGMA busy_timeout=30000")
        with contextlib.suppress(sqlite3.Error):
            if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                con.execute("PRAGMA journal_mode=WAL")
        con.execute(_VERIFIED_SQL)
    except sqlite3.Error:
        con.close()
        raise
    try:
        con.execute(_RAW_SQL)
    except sqlite3.Error:
        pass                                                    # raw statuses aren't kept, answers still are: _read / _store check for it
    return con


def _read(con: sqlite3.Connection, email: str) -> tuple[Any, Any, float, str] | None:
    """(verdict, provider, checked_at, raw_status) of the cached answer, or None. raw_status is "" when none is on record for that very
    answer: a row written before raw statuses were kept, or one an older writer has replaced since. A cache that an earlier, uncommitted
    build of this module ALTERed (raw_status as a fifth column of `verified`) is read there too, and never altered back: a process
    running that build may still be writing the column by name."""
    cur = con.execute("SELECT * FROM verified WHERE email=?", (email,))
    names = [d[0] for d in cur.description or ()]
    hit = cur.fetchone()
    if hit is None:
        return None
    row = dict(zip(names, hit))
    raw: Any = None
    if _has_raw_table(con):
        side = con.execute("SELECT raw_status FROM verified_raw WHERE email=? AND provider=? AND checked_at=?",
                           (email, row.get("provider"), row.get("checked_at"))).fetchone()
        raw = side[0] if side else None
    if raw is None:
        raw = row.get("raw_status")
    return row.get("verdict"), row.get("provider"), float(row.get("checked_at") or 0), str(raw or "")


def _store(con: sqlite3.Connection, email: str, name: str, ans: Answer, at: float) -> bool:
    """Cache one answer in one transaction: the verdict row by column name (whatever else an older build left in the table) and its raw
    status beside it. False when the cache can't be written (read-only, locked, a full disk): the answer stands, uncached, and is asked
    again next time; nothing is raised after a provider (perhaps a paid one) has answered."""
    try:
        with con:
            con.execute("INSERT OR REPLACE INTO verified (email, verdict, provider, checked_at) VALUES (?,?,?,?)",
                        (email, ans.verdict, name, at))
            if _has_raw_table(con):
                con.execute("INSERT OR REPLACE INTO verified_raw (email, provider, checked_at, raw_status) VALUES (?,?,?,?)",
                            (email, name, at, ans.raw))
        return True
    except sqlite3.Error:
        return False


def _unsure(ans: Answer) -> bool:
    """A catch-all verdict that only means the provider could not tell (unknown / grey-listed), never a domain that accepts all."""
    return ans.verdict == CATCH_ALL and ans.raw in UNSURE


def _ask(fn: Callable[[str, str], Answer], email: str, key: str, patient: bool) -> Answer:
    """One provider's answer; patiently, an Emailable 249 is sent again after each of PATIENT_WAITS before it falls through."""
    waits = list(PATIENT_WAITS) if patient else []
    while True:
        try:
            return fn(email, key)
        except StillVerifying:
            if not waits:
                raise
            SLEEP(waits.pop(0))


def _settle(con: sqlite3.Connection | None, email: str, name: str, ans: Answer, at: float) -> dict:
    """Cache one answer (never UNVERIFIED_FAIL_CLOSED: that never reaches here) and return the result."""
    if con is not None:
        try:
            _store(con, email, name, ans, at)
        finally:
            con.close()
    return {"email": email, "verdict": ans.verdict, "provider": name, "cached": False}


# v7.0b (2026-12-11, Emailable down to ~91 credits): a free syntax + DNS look before any paid provider. A malformed address or a domain
# DNS says takes no mail (NXDOMAIN, null MX, no MX or A record: engine.cold_guard.dead_domain) is INVALID and cached with provider
# "precheck", so no credit is spent on it. "Can't tell" from DNS is never a verdict: the providers decide as before.
PRECHECK = os.environ.get("EMAIL_PRECHECK", "on").strip().lower() not in ("0", "off", "false", "no")
_SYNTAX = re.compile(r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def precheck(email: str) -> str | None:
    """Why the address can't be delivered without asking a paid provider, or None (ask them)."""
    if len(email) > 254 or not _SYNTAX.match(email):
        return "syntax"
    try:
        from engine import cold_guard
        why = cold_guard.dead_domain(email)
    except Exception:                                            # noqa: BLE001 - DNS trouble is "can't tell", never a verdict
        return None
    return f"dns: {why}" if why else None


def verify(email: str, cache_path: Path | None = None, *, patient: bool = False) -> dict:
    """Return {"email", "verdict", "provider", "cached"}. Never raises.

    patient=False (the default: the live sender, at send time): the first provider that answers decides, as it always has.
    patient=True (enrichment and refills, never the send path): an Emailable 249 is asked again after about 15 s and 30 s; and a
    MyEmailVerifier unknown / grey-listed answer goes to the next providers first. The first of them to answer SAFE, INVALID or a
    catch-all of its own (accept-all, risky ...) decides; another "could not tell" is no second opinion, and with none the answer stays
    CATCH_ALL. A cached MyEmailVerifier unknown is re-asked that way once: whatever the others say is cached, or, when one of them
    answered that it could not tell either, the row is marked "(rechecked)" so no later call asks again. A provider that errors, times out
    or is out of quota gave no answer: when nobody else answered, a fresh "could not tell" is cached unmarked and a cached one is left
    exactly as it was, so a later patient check asks again. UNVERIFIED_FAIL_CLOSED is never cached."""
    email = (email or "").strip().lower()
    if "@" not in email:
        return {"email": email, "verdict": INVALID, "provider": "syntax", "cached": False}
    path = cache_path or CACHE_PATH
    try:
        con = _db(path)
    except sqlite3.Error:
        con = None
    now = time.time()
    held: tuple[Answer, float] | None = None                   # a MyEmailVerifier "could not tell" waiting for a second opinion
    from_cache = False
    if con is not None:
        try:
            row = _read(con, email)
        except (sqlite3.Error, TypeError, ValueError):          # an unreadable row is a miss: asked again, never an exception
            row = None
        if row and now - row[2] < TTL_SECONDS:
            cached = Answer(row[0], row[3])
            if not (patient and row[1] == MEV and _unsure(cached)):
                con.close()
                return {"email": email, "verdict": row[0], "provider": row[1], "cached": True}
            held, from_cache = (cached, row[2]), True           # a cached "could not tell": a miss, once
    if PRECHECK and held is None:
        why = precheck(email)
        if why:
            return _settle(con, email, "precheck", Answer(INVALID, why), now)
    load_dotenv()
    second = False                                              # another provider ANSWERED about the held one (and could not tell either)
    for name, env, fn in providers():
        if from_cache and name == MEV:
            continue                                            # its answer is the one held
        key = os.environ.get(env, "").strip()
        if not key or zero_balance(name, key):
            continue
        allowed = ALLOWANCE.get(name)
        if allowed is not None and not allowed():
            continue
        try:
            ans = _ask(fn, email, key, patient)
        except OutOfCredits:
            note_balance(name, key, 0)
            continue
        except (requests.RequestException, ProviderError, ValueError, KeyError, TypeError):
            continue                                            # no answer, so no second opinion: an outage never marks a row
        if patient and _unsure(ans) and (held is not None or name == MEV):
            second = second or held is not None                 # a second provider answered, and it could not tell either
            held = held or (ans, now)                           # MEV could not tell (or a second one could not either): ask on
            continue
        return _settle(con, email, name, ans, now)
    if held is not None:
        ans, at = held
        if from_cache and not second:                           # nobody else answered: the row stays as it was, for a later try
            if con is not None:
                con.close()
            return {"email": email, "verdict": ans.verdict, "provider": MEV, "cached": True}
        return _settle(con, email, MEV, Answer(ans.verdict, ans.raw + RECHECKED) if second else ans, at)
    if LOCAL_MX_FALLBACK:
        local_ans = local_mx_verify(email)
        if local_ans is not None:
            return _settle(con, email, "local_mx", local_ans, now)
    if con is not None:
        con.close()
    return {"email": email, "verdict": FAIL_CLOSED, "provider": None, "cached": False}  # failures are never cached


def local_mx_verify(email: str) -> Answer | None:
    """v7.7 free strict local fallback verifier when paid verification providers have 0 credits/fail closed:
    enforces RFC syntax + role-trap/disposable block + domain-sanity + live DNS MX resolution.
    Returns Answer(INVALID, reason) or Answer(SAFE, 'local_mx_ok'), or None if DNS itself cannot resolve (transient outage)."""
    import ipaddress
    import socket

    e = str(email or "").strip().lower()
    if not e or len(e) > 254 or ".." in e or not _RFC_EMAIL_RE.fullmatch(e):
        return Answer(INVALID, "local_syntax")
    local, dom = e.rsplit("@", 1)
    if len(dom) > 253 or dom.startswith("-") or dom.endswith("-") or "." not in dom:
        return Answer(INVALID, "local_domain_sanity")
    tld = dom.rsplit(".", 1)[1]
    if len(tld) < 2 or not tld.isalpha():
        return Answer(INVALID, "local_tld_sanity")
    if local in _ROLE_TRAP_LOCALS or local.split("+", 1)[0] in _ROLE_TRAP_LOCALS:
        return Answer(INVALID, "local_role_trap")
    disposable_set = set(_LOCAL_DISPOSABLE)
    try:
        from engine import cold_guard
        disposable_set |= {str(x).lower() for x in (getattr(cold_guard, "DISPOSABLE_DOMAINS", ()) or ())}
        if cold_guard.risky_address(e):
            return Answer(INVALID, "local_risky_address")
    except Exception:                                           # noqa: BLE001
        pass
    if dom in disposable_set or any(dom.endswith("." + d) for d in disposable_set) or dom in _SINKHOLE_HOSTS:
        return Answer(INVALID, "local_disposable_or_sinkhole")
    mx_hosts: list[str] = []
    try:
        import dns.exception  # type: ignore[import-untyped]
        import dns.resolver  # type: ignore[import-untyped]

        resolver = dns.resolver.Resolver()
        resolver.lifetime = 4.0
        resolver.timeout = 2.0
        try:
            ans = resolver.resolve(dom, "MX")
            for rr in ans:
                ex = str(getattr(rr, "exchange", "") or "").rstrip(".").lower()
                if not ex:
                    return Answer(INVALID, "local_null_mx")
                mx_hosts.append(ex)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoNameservers):
            return Answer(INVALID, "local_nxdomain")
        except dns.resolver.NoAnswer:
            return Answer(INVALID, "local_no_mx")
        except dns.exception.DNSException:
            return None
    except ImportError:
        try:
            from engine import cold_guard
            why = cold_guard.dead_domain(e)
            return Answer(INVALID, f"local_{why}") if why else None
        except OSError:
            return None
    if not mx_hosts:
        return Answer(INVALID, "local_no_mx")
    for mx in mx_hosts:
        if mx in _SINKHOLE_HOSTS or mx.endswith(".localhost") or mx.endswith(".local"):
            return Answer(INVALID, "local_sinkhole_mx")
        with contextlib.suppress(OSError):
            ip_str = socket.gethostbyname(mx)
            ip_obj = ipaddress.ip_address(ip_str)
            if ip_obj.is_loopback or ip_obj.is_unspecified or ip_obj.is_private or ip_obj.is_reserved:
                return Answer(INVALID, "local_private_mx")
    return Answer(SAFE, "local_mx_ok")
