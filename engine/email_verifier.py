"""Fail-closed e-mail verifier with a 30-day SQLite cache.

Providers (in order): MyEmailVerifier, Emailable, CampaignKit, MillionVerifier. A provider that
errors, times out or is out of quota falls through to the next one; if none
answers the result is UNVERIFIED_FAIL_CLOSED. Nothing but SAFE_TO_EMAIL may be
cold-mailed.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

import requests

from core.config import load_dotenv

SAFE = "SAFE_TO_EMAIL"
CATCH_ALL = "CATCH_ALL_OR_SMS_ONLY"
INVALID = "INVALID_BLOCKED"
FAIL_CLOSED = "UNVERIFIED_FAIL_CLOSED"

CACHE_PATH = Path(__file__).resolve().parent.parent / "state" / "email_verify_cache.db"
TTL_SECONDS = 30 * 86400
TIMEOUT = 15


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


def _get_json(resp: requests.Response) -> dict:
    if resp.status_code != 200:
        raise ProviderError(f"http {resp.status_code}")
    try:
        data = resp.json()
    except ValueError as e:
        raise ProviderError("bad json") from e
    if not isinstance(data, dict):
        raise ProviderError("unexpected body")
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


def classify_campaignkit(d: dict) -> str:
    row = d
    if isinstance(d.get("results"), list) and d["results"]:
        row = d["results"][0]
    elif isinstance(d.get("data"), list) and d["data"]:
        row = d["data"][0]
    elif isinstance(d.get("data"), dict):
        row = d["data"]
    if isinstance(row.get("result"), dict):                       # the live shape: results[0].result.{classifier, score, description}
        row = row["result"]
    classifier = str(row.get("classifier", "")).lower()
    desc = row.get("description", "")
    desc = " ".join(map(str, desc)) if isinstance(desc, (list, tuple)) else str(desc)
    if classifier == "invalid":
        return INVALID
    if "catchAll" in desc or classifier == "risky":
        return CATCH_ALL
    if classifier == "valid" and row.get("score") == 10:
        return SAFE
    raise ProviderError(f"unrecognised classifier {classifier!r}")


def _mev(email: str, key: str) -> str:
    r = requests.get("https://api.myemailverifier.com/api/validate_single.php",
                     params={"apikey": key, "email": email}, timeout=TIMEOUT)
    return classify_mev(_get_json(r))


def _emailable(email: str, key: str) -> str:
    r = requests.get("https://api.emailable.com/v1/verify",
                     params={"email": email, "api_key": key}, timeout=TIMEOUT)
    return classify_emailable(_get_json(r))


def _campaignkit(email: str, key: str) -> str:
    r = requests.post("https://api.campaignkit.cc/v1/email/validate",
                      headers={"Authorization": f"Bearer {key}"},
                      json={"emails": [email]}, timeout=TIMEOUT)
    return classify_campaignkit(_get_json(r))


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


def _millionverifier(email: str, key: str) -> str:
    r = requests.get("https://api.millionverifier.com/api/v3/", params={"api": key, "email": email, "timeout": 10}, timeout=TIMEOUT)
    return classify_millionverifier(_get_json(r))


PROVIDERS: list[tuple[str, str, Callable[[str, str], str]]] = [
    ("myemailverifier", "MEV_API_KEY", _mev),
    ("emailable", "EMAILABLE_API_KEY", _emailable),
    ("campaignkit", "CAMPAIGNKIT_API_KEY", _campaignkit),
    ("millionverifier", "MILLIONVERIFIER_API_KEY", _millionverifier),
]


def _db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE IF NOT EXISTS verified (email TEXT PRIMARY KEY, verdict TEXT, "
                "provider TEXT, checked_at REAL)")
    return con


def verify(email: str, cache_path: Path | None = None) -> dict:
    """Return {"email", "verdict", "provider", "cached"}. Never raises."""
    email = (email or "").strip().lower()
    if "@" not in email:
        return {"email": email, "verdict": INVALID, "provider": "syntax", "cached": False}
    path = cache_path or CACHE_PATH
    try:
        con = _db(path)
    except sqlite3.Error:
        con = None
    now = time.time()
    if con is not None:
        row = con.execute("SELECT verdict, provider, checked_at FROM verified WHERE email=?", (email,)).fetchone()
        if row and now - row[2] < TTL_SECONDS:
            con.close()
            return {"email": email, "verdict": row[0], "provider": row[1], "cached": True}
    load_dotenv()
    for name, env, fn in PROVIDERS:
        key = os.environ.get(env, "").strip()
        if not key:
            continue
        try:
            verdict = fn(email, key)
        except (requests.RequestException, ProviderError, ValueError, KeyError, TypeError):
            continue
        if con is not None:
            con.execute("INSERT OR REPLACE INTO verified VALUES (?,?,?,?)", (email, verdict, name, now))
            con.commit()
            con.close()
        return {"email": email, "verdict": verdict, "provider": name, "cached": False}
    if con is not None:
        con.close()
    return {"email": email, "verdict": FAIL_CLOSED, "provider": None, "cached": False}  # failures are never cached
