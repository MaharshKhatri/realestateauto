"""v7.4: one health ping per saved data API. Prints "<provider> ok" or "<provider> error" and nothing else (never a key, a body or a reason).

Free account / credit endpoints where the provider has one (ZeroBounce, MillionVerifier, Emailable, Hunter, HUD, Telnyx: no credit used);
one counted lookup of a public landmark address for the listing APIs (RealtyAPI, ZillAPI, RentCast, ATTOM: each claimed in its quota
first, so the ping can never push a plan past 85%). Keys come from the environment / .env.

    python scripts/api_health.py [--only zerobounce,realtyapi] [--free-only]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PING_ADDRESS = ("1600 Pennsylvania Ave NW", "Washington", "DC", "20500")       # a public landmark: no lead, no PII
TIMEOUT = 20
FREE = ("zerobounce", "millionverifier", "emailable", "hunter", "hud_fmr", "telnyx")
PAID = ("realtyapi", "zillapi", "rentcast", "attom")


def _key(*names: str) -> str:
    if not any(os.environ.get(n) for n in names):
        try:
            from core.config import load_dotenv
            load_dotenv()
        except Exception:                                            # noqa: BLE001
            pass
    for n in names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


def _get(url: str, params: dict[str, str] | None = None, headers: dict[str, str] | None = None) -> tuple[int, object]:
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "acq-health/1.0", **(headers or {})})
    try:
        from core.mail import ssl_context
        ctx = ssl_context()
    except Exception:                                                # noqa: BLE001
        ctx = None
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:   # noqa: S310 (fixed https hosts)
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        return exc.code, None
    try:
        return status, json.loads(raw.decode() or "null")
    except ValueError:
        return status, None


def _claim(provider: str) -> bool:
    now = datetime.now(timezone.utc)
    if provider == "rentcast":
        from engine import ceo_research_tools as crt
        from engine import listing_intel
        from engine import api_quota
        return crt.used("rentcast", now) < int(listing_intel.RENTCAST_PLAN * api_quota.SHARE) and crt.claim("rentcast", now)
    from engine import api_quota
    return api_quota.claim(provider, now)


def check(provider: str) -> bool:
    street, city, state, zipc = PING_ADDRESS
    full = f"{street}, {city}, {state} {zipc}"
    if provider == "zerobounce":
        k = _key("ZEROBOUNCE_API_KEY")
        s, b = _get("https://api.zerobounce.net/v2/getcredits", {"api_key": k}) if k else (0, None)
        return s == 200 and isinstance(b, dict) and float(b.get("Credits", -1)) >= 0
    if provider == "millionverifier":
        k = _key("MILLIONVERIFIER_API_KEY")
        s, b = _get("https://api.millionverifier.com/api/v3/credits", {"api": k}) if k else (0, None)
        return s == 200 and isinstance(b, dict) and "credits" in b and not b.get("error")
    if provider == "emailable":
        k = _key("EMAILABLE_API_KEY")
        s, _b = _get("https://api.emailable.com/v1/account", {"api_key": k}) if k else (0, None)
        return s == 200
    if provider == "hunter":
        k = _key("HUNTER_API_KEY")
        s, _b = _get("https://api.hunter.io/v2/account", {"api_key": k}) if k else (0, None)
        return s == 200
    if provider == "hud_fmr":
        k = _key("HUD_FMR_TOKEN", "HUD_USER_API_TOKEN")
        s, _b = _get("https://www.huduser.gov/hudapi/public/fmr/listStates", headers={"Authorization": f"Bearer {k}"}) if k else (0, None)
        return s == 200
    if provider == "telnyx":
        k = _key("TELNYX_API_KEY")
        s, _b = _get("https://api.telnyx.com/v2/balance", headers={"Authorization": f"Bearer {k}"}) if k else (0, None)
        return s == 200
    names = {"realtyapi": "REALTYAPI_KEY", "zillapi": "ZILLAPI_KEY", "rentcast": "RENTCAST_API_KEY", "attom": "ATTOM_API_KEY"}
    k = _key(names[provider])
    if not k or not _claim(provider):
        return False
    if provider == "realtyapi":
        s, _b = _get("https://zillow.realtyapi.io/pro/byaddress", {"propertyaddress": full}, {"x-realtyapi-key": k})
    elif provider == "zillapi":
        s, _b = _get("https://api.zillapi.com/v1/properties/by-address", {"address": full}, {"Authorization": f"Bearer {k}"})
    elif provider == "rentcast":
        s, _b = _get("https://api.rentcast.io/v1/avm/value", {"address": full}, {"X-Api-Key": k})
    else:
        s, _b = _get("https://api.gateway.attomdata.com/propertyapi/v1.0.0/property/detail",
                     {"address1": street, "address2": f"{city}, {state} {zipc}"}, {"apikey": k})
    return s in (200, 404)                       # 404 = authenticated, no record: the key works


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="One health ping per data API (provider ok|error only).")
    p.add_argument("--only", default="")
    p.add_argument("--free-only", action="store_true")
    a = p.parse_args(argv)
    names = [n for n in (FREE + ((), PAID)[not a.free_only]) if not a.only or n in a.only.split(",")]
    bad = 0
    for name in names:
        try:
            ok = check(name)
        except Exception:                                            # noqa: BLE001 - never print why (a reason can carry a key or a URL)
            ok = False
        bad += not ok
        print(f"{name} {'ok' if ok else 'error'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
