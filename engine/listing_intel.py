"""v7.4 (operator 2026-12-12): listing status, online photos and value / rent evidence for WARM deals only.

The four saved listing APIs are asked in a waterfall, each one only for what the earlier ones left unknown:

    RealtyAPI (Zillow data, 250 a month) -> ZillAPI (100 a month) -> RentCast (/avm/value, the shared 45-a-month counter in
    state/research_usage.db, never past 85% of the 50 plan) -> ATTOM (/attomavm/detail, 30-day trial)

Every paid call is claimed first (engine/api_quota: at most 85% of each free plan, ledger data/brain/api_ledger.json; RentCast through
engine/ceo_research_tools.claim, the counter its other users share) and every answer is cached 3 days per address in the lead-sourcing
cache, so a deal is re-asked at most every RECHECK_HOURS. Free HUD Fair Market Rents (engine/public_data_enricher.hud_fmr, by ZIP and
bedrooms) are added on the same pass.

What it writes on the deal (deal ledger, under its lock): deal["listing_intel"] = {as_of, providers, status, active, photo_count, value,
rent, comps (at most 6, address-free: price / beds / baths / sqft / status)}, deal["photos_online"] = True once 3+ photos are online (so
no writer asks the agent for photos: engine/listing_media), and deal["hud_fmr"] = {year, level, beds, rent}. A listing that is now sold,
pending or off the market raises ONE "[LISTING-STATUS]" e-mail per status change (only on a deal we have not contracted). The values are
EVIDENCE: nothing here raises a ceiling, an offer or a buyer price, and nothing is sent to an agent, seller or buyer.

"Warm" = buyer_targets.negotiating (an offer, a counter, a seller number, a conversation past INQUIRY) or a deal that is accepted / under
contract / in a buyer hunt. Cold queue items are never looked up: the free plans hold a few hundred calls a month, the cold queue holds
thousands of listings.

Test seam: HTTP (fn(method, url, *, params, headers) -> (status, json)). Switch ENABLED / env LISTING_INTEL=off."""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)

ENABLED = os.getenv("LISTING_INTEL", "on").strip().lower() not in ("0", "off", "false", "no")
# v8.2.2 (Dec 17, RealtyAPI at 85% of its free plan): only deals under contract / accepted / buyer hunt get listing evidence; set
# LISTING_INTEL_SCOPE=warm to include every live negotiation again
ACTIVE_ONLY = os.getenv("LISTING_INTEL_SCOPE", "active").strip().lower() != "warm"
PER_RUN = 3                                        # deals looked up per hook run (business hours, hourly)
RECHECK_HOURS = 72
CACHE_DAYS = 3
TIMEOUT = 20
RENTCAST_PLAN = 50                                 # RentCast's free plan; 85% of it is the ceiling for every RentCast user here
KEYS = {"realtyapi": "REALTYAPI_KEY", "zillapi": "ZILLAPI_KEY", "rentcast": "RENTCAST_API_KEY", "attom": "ATTOM_API_KEY"}
ORDER = ("realtyapi", "zillapi", "rentcast", "attom")
GIVES = {"realtyapi": {"status", "photos", "value", "rent", "comps"}, "zillapi": {"status", "photos", "value", "rent"},
         "rentcast": {"value", "comps"}, "attom": {"value"}}
NEED = {"status", "photos", "value"}
ACTIVE_WORDS = ("FOR_SALE", "ACTIVE", "COMING_SOON", "FOR SALE")
GONE_WORDS = ("SOLD", "RECENTLY_SOLD", "PENDING", "CONTINGENT", "OFF_MARKET", "OTHER", "INACTIVE", "UNDER_CONTRACT")
HOT_STAGES = {"UNDER_CONTRACT", "FLOOR_CONFIRMED", "WALKTHROUGH_BOOKED", "BUYER_HUNT", "ACCEPTED"}
CLOSED = {"DEAD", "ASSIGNED_CLOSED", "ARCHIVED_DEAD"}

HTTP: Callable[..., tuple[int, Any]] | None = None


class ProviderError(Exception):
    """A provider answered with an error (auth, quota, 5xx) or not at all: the waterfall goes on to the next one."""


def _secret(name: str) -> str:
    from engine.public_data_enricher import _secret as secret
    return secret(name)


def _http(method: str, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    if HTTP is not None:
        return HTTP(method, url, params=params, headers=headers)
    import requests
    resp = requests.request(method, url, params=params, headers={"Accept": "application/json", **(headers or {})}, timeout=TIMEOUT)
    try:
        body = resp.json()
    except ValueError:
        body = None
    return resp.status_code, body


def address_line(deal: dict[str, Any]) -> str:
    street = str(deal.get("street") or "").strip()
    city, state, zipc = (str(deal.get(k) or "").strip() for k in ("city", "state", "zip"))
    if not street or not state:
        return ""
    tail = " ".join(x for x in (state, zipc[:5]) if x)
    return ", ".join(x for x in (street, city, tail) if x)


def _num(value: Any) -> float | None:
    try:
        n = float(str(value).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _photo_count(d: dict[str, Any]) -> int | None:
    for key in ("photoCount", "photo_count"):
        if isinstance(d.get(key), (int, float)):
            return int(d[key])
    best = None
    for key in ("photos", "originalPhotos", "responsivePhotos", "big_photos", "images"):
        if isinstance(d.get(key), list):
            best = max(best or 0, len(d[key]))
    return best


def _comp(row: dict[str, Any]) -> dict[str, Any]:
    """An address-free comp: what the evidence needs, never a street."""
    return {k: v for k, v in {"price": _num(row.get("price") or row.get("lastSoldPrice") or row.get("salePrice")),
                              "beds": row.get("bedrooms") or row.get("beds"), "baths": row.get("bathrooms") or row.get("baths"),
                              "sqft": _num(row.get("livingArea") or row.get("squareFootage") or row.get("sqft")),
                              "status": row.get("homeStatus") or row.get("status"),
                              "distance_mi": row.get("distance")}.items() if v not in (None, "")}


def _zillow_like(d: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    status = str(d.get("homeStatus") or d.get("status") or "").strip().upper()
    if status:
        out["status"] = status
    photos = _photo_count(d)
    if photos is not None:
        out["photo_count"] = photos
    for src, dst in (("zestimate", "value"), ("rentZestimate", "rent"), ("price", "list_price")):
        n = _num(d.get(src))
        if n:
            out[dst] = n
    comps = []
    for module in ((d.get("collections") or {}).get("modules") or []):
        if isinstance(module, dict):
            comps += [_comp(r) for r in (module.get("propertyDetails") or []) if isinstance(r, dict)]
    if comps:
        out["comps"] = [c for c in comps if c][:6]
    return out


def parse_realtyapi(body: Any) -> dict[str, Any]:
    d = (body or {}).get("propertyDetails") if isinstance(body, dict) else None
    return _zillow_like(d) if isinstance(d, dict) else {}


def parse_zillapi(body: Any) -> dict[str, Any]:
    d = (body or {}).get("data") if isinstance(body, dict) else None
    if isinstance(d, list):
        d = d[0] if d and isinstance(d[0], dict) else None
    return _zillow_like(d) if isinstance(d, dict) else {}


def parse_rentcast(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        return {}
    out: dict[str, Any] = {}
    value = _num(body.get("priceRangeLow")) or _num(body.get("price"))   # the LOW end: a screening figure, never an appraisal
    if value:
        out["value"] = value
    comps = [_comp(r) for r in (body.get("comparables") or []) if isinstance(r, dict)]
    if comps:
        out["comps"] = [c for c in comps if c][:6]
    return out


def parse_attom(body: Any) -> dict[str, Any]:
    props = (body or {}).get("property") if isinstance(body, dict) else None
    if not props or not isinstance(props[0], dict):
        return {}
    amount = ((props[0].get("avm") or {}).get("amount") or {})
    low = _num(amount.get("low")) or _num(amount.get("value"))
    return {"value": low} if low else {}


def _request(provider: str, deal: dict[str, Any]) -> dict[str, Any]:
    key = _secret(KEYS[provider])
    if not key:
        raise ProviderError("no_key")
    addr = address_line(deal)
    if provider == "realtyapi":
        status, body = _http("GET", "https://zillow.realtyapi.io/pro/byaddress", params={"propertyaddress": addr},
                             headers={"x-realtyapi-key": key})
        parse = parse_realtyapi
    elif provider == "zillapi":
        status, body = _http("GET", "https://api.zillapi.com/v1/properties/by-address", params={"address": addr},
                             headers={"Authorization": f"Bearer {key}"})
        parse = parse_zillapi
    elif provider == "rentcast":
        status, body = _http("GET", "https://api.rentcast.io/v1/avm/value", params={"address": addr, "compCount": 6},
                             headers={"X-Api-Key": key})
        parse = parse_rentcast
    else:
        street = str(deal.get("street") or "")
        rest = " ".join(str(deal.get(k) or "") for k in ("city", "state", "zip")).strip()
        status, body = _http("GET", "https://api.gateway.attomdata.com/propertyapi/v1.0.0/attomavm/detail",
                             params={"address1": street, "address2": rest}, headers={"apikey": key})
        parse = parse_attom
    if status == 404:
        return {}
    if status >= 400 or body is None:
        raise ProviderError(f"http_{status}")
    return parse(body)


def _claim(provider: str, now: datetime) -> bool:
    if provider == "rentcast":
        from engine import api_quota
        from engine import ceo_research_tools as crt
        try:
            return crt.used("rentcast", now) < int(RENTCAST_PLAN * api_quota.SHARE) and crt.claim("rentcast", now)
        except Exception:                                            # noqa: BLE001 - an unreadable counter spends nothing
            return False
    from engine import api_quota
    return api_quota.claim(provider, now)


def _cache_key(deal: dict[str, Any]) -> str:
    return "li:" + re.sub(r"\s+", " ", address_line(deal).lower())


def lookup(deal: dict[str, Any], now: datetime) -> dict[str, Any]:
    """The merged answer for one deal: {status, active, photo_count, value, rent, list_price, comps, providers, as_of}. Cached 3 days."""
    from engine import free_lead_sourcing as fls
    if not address_line(deal):
        return {}
    key = _cache_key(deal)
    hit = fls._cached(key, now, max_age_days=CACHE_DAYS)
    if isinstance(hit, dict):
        return hit
    merged: dict[str, Any] = {"providers": [], "errors": []}
    for provider in ORDER:
        have = {k for k in ("status", "value", "rent", "comps") if merged.get(k)} | ({"photos"} if merged.get("photo_count") is not None else set())
        if NEED <= have:
            break
        if not (GIVES[provider] - have) & NEED:
            continue
        if not _secret(KEYS[provider]):
            continue
        if not _claim(provider, now):
            merged["errors"].append(f"{provider}:quota")
            continue
        try:
            got = _request(provider, deal)
        except ProviderError as exc:
            merged["errors"].append(f"{provider}:{exc}")
            continue
        except Exception as exc:                                     # noqa: BLE001 - network trouble moves on to the next provider
            merged["errors"].append(f"{provider}:{type(exc).__name__}")
            continue
        merged["providers"].append(provider)
        for k, v in got.items():
            if merged.get(k) in (None, "", []):
                merged[k] = v
    status = str(merged.get("status") or "")
    merged["active"] = (True if any(w in status for w in ACTIVE_WORDS) else
                        False if any(w in status for w in GONE_WORDS) else None)
    merged["as_of"] = now.astimezone(timezone.utc).isoformat()
    if merged["providers"]:
        fls._store(key, merged, now)
    return merged


def fmr_for(deal: dict[str, Any]) -> dict[str, Any] | None:
    """HUD Fair Market Rent for the deal's ZIP and bedroom count (free). None without a county, ZIP or bedroom count."""
    beds = re.match(r"\d+", str(deal.get("beds") or ""))
    if not beds or not deal.get("zip"):
        return None
    from engine import public_data_enricher as public
    fips = deal.get("county_fips") or public.county_for(deal) or public.market_county_for(deal)
    if not fips:
        return None
    hud = public.hud_fmr(str(fips), str(deal.get("zip"))[:5])
    rents = (hud or {}).get("rents") or {}
    size = str(min(4, int(beds.group())))
    rent = _num(rents.get(size))
    return {"year": hud.get("year"), "level": hud.get("level"), "beds": int(beds.group()), "rent": rent} if rent else None


def warm(deal: dict[str, Any], now: datetime) -> bool:
    if deal.get("stage") in CLOSED or deal.get("no_wholesalers"):
        return False
    if deal.get("stage") in HOT_STAGES or deal.get("status") == "BUYER_HUNT" or deal.get("accepted_at"):
        return True
    if ACTIVE_ONLY:                                                  # v8.2.2: RealtyAPI at 85% of its plan: active deals only
        return False
    from engine import buyer_targets
    try:
        return bool(buyer_targets.negotiating(deal, now))
    except Exception:                                                # noqa: BLE001
        return False


def due(deal: dict[str, Any], now: datetime) -> bool:
    last = (deal.get("listing_intel") or {}).get("checked_at")
    try:
        return not last or now - datetime.fromisoformat(last) >= timedelta(hours=RECHECK_HOURS)
    except (TypeError, ValueError):
        return True


def _alert_status(deal: dict[str, Any], status: str) -> None:
    from engine import buyer_targets, desk_alerts
    if buyer_targets.under_contract(deal):
        return
    try:
        desk_alerts.emit("LISTING-STATUS", f"{deal.get('street')}: listing now {status.lower()}",
                         f"The listing for {deal.get('street')} ({deal.get('city') or deal.get('state')}) now reads {status} on the listing "
                         "API. Nothing was sent. Check it before the next offer or buyer note on this deal.")
    except Exception as exc:                                         # noqa: BLE001 - an alert failure never stops the pass
        LOGGER.warning("listing status alert failed: %s", type(exc).__name__)


def apply(key: str, intel: dict[str, Any], fmr: dict[str, Any] | None, now: datetime) -> None:
    from engine import deal_ledger, desk_state
    with desk_state.edit(deal_ledger.path(), {"deals": {}}) as data:
        deal = data["deals"].get(key)
        if deal is None:
            return
        old = deal.get("listing_intel") or {}
        record = {k: intel.get(k) for k in ("status", "active", "photo_count", "value", "rent", "list_price", "comps", "providers", "as_of")
                  if intel.get(k) not in (None, "", [])}
        record["checked_at"] = now.isoformat()
        deal["listing_intel"] = record
        if (intel.get("photo_count") or 0) >= 3:
            deal["photos_online"] = True
        if fmr:
            deal["hud_fmr"] = fmr
        changed = intel.get("active") is False and intel.get("status") and intel.get("status") != old.get("alerted_status")
        if changed:
            record["alerted_status"] = intel["status"]
        else:
            if old.get("alerted_status"):
                record["alerted_status"] = old["alerted_status"]
    if changed:
        _alert_status(deal, str(intel["status"]))


def tick(now: datetime, *, limit: int = PER_RUN) -> int:
    """Runner hook: the next `limit` warm deals whose evidence is older than RECHECK_HOURS, hottest first."""
    if not ENABLED:
        return 0
    from engine import deal_ledger
    deals = deal_ledger.doc().get("deals") or {}
    picks = [(k, d) for k, d in deals.items() if isinstance(d, dict) and address_line(d) and warm(d, now) and due(d, now)]
    picks.sort(key=lambda kd: (kd[1].get("stage") not in HOT_STAGES, -(float(kd[1].get("ev") or 0))))
    done = 0
    for key, deal in picks[:limit]:
        try:
            intel = lookup(deal, now)
            fmr = fmr_for(deal)
        except Exception as exc:                                     # noqa: BLE001 - one deal never stops the pass
            LOGGER.warning("listing intel for a deal failed: %s", type(exc).__name__)
            continue
        apply(key, intel, fmr, now)
        done += 1
    return done


RUNNER_HOOKS = {"listing_intel": tick}


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--run", action="store_true", help="one pass now (warm deals only)")
    p.add_argument("--status", action="store_true", help="which warm deals have evidence (counts only)")
    a = p.parse_args(argv)
    now = datetime.now(timezone.utc)
    if a.run:
        print(json.dumps({"looked_up": tick(now)}))
        return 0
    from engine import deal_ledger
    deals = [d for d in (deal_ledger.doc().get("deals") or {}).values() if isinstance(d, dict)]
    w = [d for d in deals if warm(d, now)]
    print(json.dumps({"warm": len(w), "with_intel": sum(1 for d in w if d.get("listing_intel")),
                      "photos_online": sum(1 for d in w if d.get("photos_online")), "with_fmr": sum(1 for d in w if d.get("hud_fmr"))}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
